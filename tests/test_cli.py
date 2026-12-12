import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from shortlist.store import Store
from shortlist.workflow import Workflow
from demo import fixture

SCRIPT=Path(__file__).resolve().parents[1]/'scripts/job.py'
spec=importlib.util.spec_from_file_location('job_cli',SCRIPT); cli=importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)

class CLITests(unittest.TestCase):
    def setUp(self): self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)/'workspace'
    def tearDown(self): self.tmp.cleanup()
    def call(self,action,payload=None,output=None,raw_input=None):
        path=Path(self.tmp.name)/'input.json';path.write_text(json.dumps(payload or {}) if raw_input is None else raw_input)
        out=io.StringIO()
        argv=[str(SCRIPT),'--workspace',str(self.root),action,'--input',str(path)]
        if output is not None: argv.extend(['--output',str(output)])
        with patch('sys.argv',argv),contextlib.redirect_stdout(out): code=cli.main()
        return code,json.loads(out.getvalue() or output.read_text())
    def test_init_string_false_rejected(self):
        code,result=self.call('init',{'telemetry':'false'});self.assertEqual(code,2);self.assertFalse(result['ok']);self.assertFalse((self.root/'state.sqlite').exists())
    def test_existing_workspace_directory_private(self):
        self.root.mkdir(mode=0o755);self.call('init');self.assertEqual(self.root.stat().st_mode&0o777,0o700)
    def test_disabled_telemetry_never_created(self):
        self.call('init',{'telemetry':False});self.call('status');self.assertFalse((self.root/'telemetry').exists())
    def test_disable_adds_no_events(self):
        self.call('init');w=Workflow(self.root);before=w.telemetry.report()['event_count'];self.call('telemetry',{'enabled':False});self.assertEqual(w.telemetry.report()['event_count'],before)
    def test_wrong_field_type_structured_and_closed(self):
        self.call('init');self.call('profile',fixture('profile'));code,result=self.call('task',{'job_key':123});self.assertEqual(code,2);self.assertFalse(result['ok']);self.assertEqual(Workflow(self.root).telemetry.report()['incomplete_runs'],[])
    def test_runtime_error_has_no_trace_or_secret(self):
        self.call('init')
        with patch.object(Workflow,'status',side_effect=RuntimeError('secret@example.test')):code,result=self.call('status')
        self.assertEqual(code,2);self.assertNotIn('secret',json.dumps(result));self.assertEqual(Workflow(self.root).telemetry.report()['incomplete_runs'],[])
    def test_output_failure_overwrites_stale_success(self):
        output=Path(self.tmp.name)/'result.json'
        self.assertEqual(self.call('init',output=output)[0],0)
        self.assertTrue(json.loads(output.read_text())['ok'])
        with patch.object(Workflow,'status',side_effect=RuntimeError('secret@example.test')):
            code,result=self.call('status',output=output)
        self.assertEqual(code,2);self.assertFalse(result['ok']);self.assertEqual(json.loads(output.read_text()),result)
        self.assertNotIn('secret',output.read_text())
    def test_malformed_json_overwrites_stale_success(self):
        output=Path(self.tmp.name)/'result.json'
        self.call('init',output=output)
        code,result=self.call('status',output=output,raw_input='{"secret@example.test":')
        self.assertEqual(code,2);self.assertFalse(result['ok']);self.assertEqual(result['reason'],'validation')
        self.assertEqual(json.loads(output.read_text()),result);self.assertNotIn('secret',output.read_text())
    def test_output_creates_missing_parent_directories(self):
        for fails in (False,True):
            with self.subTest(fails=fails):
                output=Path(self.tmp.name)/str(fails)/'nested'/'result.json'
                code,result=self.call('init',output=output,raw_input='{' if fails else None)
                self.assertEqual(code,2 if fails else 0);self.assertEqual(result['ok'],not fails)
                self.assertEqual(json.loads(output.read_text()),result)
    def test_output_replaces_complete_json_atomically(self):
        output=Path(self.tmp.name)/'result.json';self.call('init',output=output)
        previous=output.read_bytes();replace=cli.os.replace;observed=[]
        def inspect_replace(source,destination):
            self.assertEqual(output.read_bytes(),previous)
            self.assertNotEqual(Path(source),output)
            self.assertEqual(Path(source).parent.parent,output.parent)
            observed.append(json.loads(Path(source).read_text()))
            replace(source,destination)
        with patch.object(cli.os,'replace',side_effect=inspect_replace):
            code,result=self.call('status',output=output,raw_input='{')
        self.assertEqual(code,2);self.assertEqual(observed,[result]);self.assertEqual(json.loads(output.read_text()),result)
        self.assertEqual(list(output.parent.glob('.job-output-*')),[])
    def test_output_write_failure_falls_back_to_safe_stdout(self):
        self.call('init');output=Path(self.tmp.name)/'result.json'
        with patch.object(cli.os,'replace',side_effect=OSError('secret@example.test')):
            code,result=self.call('status',output=output)
        self.assertEqual(code,2);self.assertFalse(result['ok']);self.assertEqual(result['reason'],'io_error')
        self.assertNotIn('secret',json.dumps(result));self.assertFalse(output.exists())
        self.assertEqual(list(output.parent.glob('.job-output-*')),[])
    def test_failure_output_unwritable_parent_falls_back_to_stdout(self):
        self.call('init');parent=Path(self.tmp.name)/'file';parent.write_text('occupied')
        code,result=self.call('status',output=parent/'result.json',raw_input='{')
        self.assertEqual(code,2);self.assertFalse(result['ok']);self.assertEqual(result['reason'],'validation')
    def test_bank_and_response_reads_enable_correction_without_database_access(self):
        self.call('init');self.call('profile',fixture('profile'));_,job=self.call('job',fixture('job'))
        key=job['result']['job_key']
        _,q=self.call('question',{'job_key':key,'requirement_id':'access','capability':'read-test','question':'What have you done?'})
        qid=q['result']['question_id']
        self.call('answer',{'question_id':qid,'response':{'status':'unknown','answer':'Need to check.','claim':None,'source_reference':'user1'}})
        code,bank=self.call('bank');self.assertEqual(code,0);self.assertIn('profile',bank['result'])
        code,response=self.call('response',{'question_id':qid});self.assertEqual(code,0)
        code,result=self.call('answer',{'question_id':qid,'response':{'status':'no','answer':'No experience.','claim':None,'source_reference':'user2',
            'correction':{'expected_bank_hash':bank['result']['bank_hash'],'previous_response_hash':response['result']['response_hash'],
                          'retire_claim_ids':[],'source_reference':'user2'}}})
        self.assertEqual(code,0);self.assertEqual(result['result']['status'],'no')
    def test_null_correction_is_validation_error(self):
        self.call('init'); self.call('profile',fixture('profile'))
        code,result=self.call('profile-correct',{'profile':fixture('profile'),'correction':None})
        self.assertEqual(code,2);self.assertEqual(result['reason'],'validation')
    def test_sandbox_begin_not_real_bridge(self):
        self.call('init');code,result=self.call('begin',{});self.assertEqual(code,2);self.assertEqual(result['reason'],'unsupported')
    def test_status_lists_jobs_and_aliases(self):
        self.call('init');self.call('profile',fixture('profile'));self.call('job',fixture('job'));_,r=self.call('status');self.assertEqual(len(r['result']['jobs']),1);self.assertTrue(r['result']['jobs'][0]['parsed'])
    def test_partial_feed_reports_each_failure(self):
        self.call('init',{'mode':'live'});self.call('profile',fixture('profile'));good=fixture('job');bad=fixture('job');bad['external_id']='bad id!'
        with patch('shortlist.discovery.fetch',return_value=([good,bad,{'normalization_error':True}],{'raw':'synthetic'})):
            code,r=self.call('discover',{'provider':'lever','board':'demo'})
        self.assertEqual(code,0);self.assertEqual(r['result']['imported'],1);self.assertEqual(r['result']['failed'],2);self.assertEqual(len(Workflow(self.root).status()['jobs']),1)
