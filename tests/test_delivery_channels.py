import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from demo import fixture, review_fixture
from shortlist.common import Blocked, digest, now
from shortlist.delivery import validate_manifest, email_fingerprint, with_attachment
from shortlist.models import validate
from shortlist.sandbox import submit_fixture, submit_email_fixture, submit_google_fixture
from shortlist.store import Store
from shortlist.workflow import Workflow

ROOT = Path(__file__).resolve().parents[1]


def inputs(kind):
    profile, job, draft = fixture('profile'), fixture('job'), fixture('draft')
    manifest = fixture('email' if kind == 'email' else 'google-form')
    if kind == 'email':
        job['text'] += '\nApply by email to careers@northstar.example.test.'
        draft['answers'] += [{'question':'Email subject','answer':manifest['subject'],'source_ids':['exp2']},
                             {'question':'Email body','answer':manifest['body'],'source_ids':['exp2']}]
    else:
        job['aliases'].append(manifest['destination'])
    return profile, job, draft, manifest


def prepare_channel(root, kind):
    profile, job, draft, manifest = inputs(kind)
    Store.init(root)
    workflow = Workflow(root)
    draft['bank_hash'] = workflow.profile(profile)['bank_hash']
    result = workflow.job(job)
    draft['job_hash'] = result['job_hash']
    package = workflow.prepare(result['job_key'], draft, manifest)
    assert package['content_gate']['pass'] and package['pdf_gate']['pass'], package
    return workflow, result['job_key'], package['package_hash']


class ManifestTests(unittest.TestCase):
    def test_google_identity_and_account_are_validated(self):
        p,j,d,m = inputs('google_forms')
        cases = [('destination','https://forms.gle/synthetic'),('form_id','different'),
                 ('account','other@example.test'),('response_email','other@example.test')]
        for key,value in cases:
            with self.subTest(key=key):
                changed = copy.deepcopy(m); changed[key] = value
                with self.assertRaises(Blocked): validate_manifest(changed,p,j,d)

    def test_anonymous_google_form_without_upload(self):
        p,j,d,m = inputs('google_forms')
        m.update(account=None,collects_email='none',response_email=None,resume_upload=None)
        validate_manifest(m,p,j,d)
        m['attachment_sha256'] = 'a'*64
        with self.assertRaises(Blocked): validate_manifest(m,p,j,d)

    def test_google_duplicate_ids_and_bad_options(self):
        p,j,d,m = inputs('google_forms')
        for change in ('duplicate','option','shape','upload'):
            with self.subTest(change=change):
                changed=copy.deepcopy(m)
                if change=='duplicate': changed['fields'][1]['id']=changed['fields'][0]['id']
                if change=='option': changed['fields'][1]['value']='yesterday'
                if change=='shape': changed['fields'][0]['value']=['Alex Example']
                if change=='upload': changed['resume_upload']['question_id']=changed['fields'][0]['id']
                with self.assertRaises(Blocked): validate_manifest(changed,p,j,d)

    def test_google_checkbox_answers_need_sources(self):
        p,j,d,m = inputs('google_forms')
        m['fields'].append({'id':'areas','section':'Skills','label':'Areas','required':False,'type':'checkboxes',
                            'value':['Operations','Product'],'options':['Operations','Product']})
        with self.assertRaises(Blocked): validate_manifest(m,p,j,d)
        d['answers'].append({'question':'Areas','answer':'["Operations", "Product"]','source_ids':['exp2']})
        validate_manifest(m,p,j,d)

    def test_email_addresses_and_header_injection(self):
        p,j,d,m = inputs('email')
        for field,value in [('subject','Hello\r\nBcc: thief@example.test'),('account','alex@example.test\n'),
                            ('to',['Recruiter <careers@northstar.example.test>'])]:
            with self.subTest(field=field):
                changed=copy.deepcopy(m);changed[field]=value
                with self.assertRaises(Blocked): validate_manifest(changed,p,j,d)

    def test_email_recipients_and_content_require_evidence(self):
        p,j,d,m = inputs('email')
        for field,value in [('to',['unknown@example.test']),('cc',['unknown@example.test']),
                            ('bcc',['unknown@example.test']),('body','Invented experience'),
                            ('subject','Invented subject'),('reply_to','other@example.test')]:
            with self.subTest(field=field):
                changed=copy.deepcopy(m);changed[field]=value
                with self.assertRaises(Blocked): validate_manifest(changed,p,j,d)

    def test_job_specific_confirmed_recipient(self):
        p,j,d,m = inputs('email');m['to']=['referrer@example.test']
        answer={'id':'contact','question':'Application email recipients','answer':'referrer@example.test',
                'scope':'global','source':{'kind':'user_reported','reference':'synthetic user confirmation'}}
        p['answers'].append(answer)
        with self.assertRaises(Blocked):validate_manifest(m,p,j,d)
        answer['scope']=f"job:{j['provider']}:{j['board']}:{j['external_id']}"
        validate_manifest(m,p,j,d)

    def test_required_google_question_cannot_be_empty(self):
        for value in ('', '   '):
            p,j,d,m = inputs('google_forms');m['fields'][0]['value']=value
            with self.assertRaises(Blocked):validate_manifest(m,p,j,d)

    def test_email_duplicate_recipients_blocked(self):
        p,j,d,m = inputs('email');m['cc']=list(m['to'])
        with self.assertRaises(Blocked):validate_manifest(m,p,j,d)

    def test_submission_validation_names_the_invalid_field(self):
        for kind in ('email','google_forms','legacy'):
            m=fixture('form') if kind=='legacy' else inputs(kind)[3]
            m['account']=123
            with self.assertRaisesRegex(Blocked, "account.*(?:type|anyOf) constraint failed"):
                validate('submission',m)

    def test_legacy_consent_labels_remain_compatible(self):
        p,j,d=fixture('profile'),fixture('job'),fixture('draft');m=fixture('form')
        m['consents']=[{'label':'Consent','accepted':True},{'label':'Consent','accepted':False}]
        validate_manifest(m,p,j,d)

    def test_attachment_hash_is_always_derived_from_new_pdf(self):
        for kind in ('email','google_forms','legacy'):
            m=fixture('form') if kind=='legacy' else inputs(kind)[3]
            m['attachment_sha256']='a'*64
            self.assertEqual(with_attachment(m,'b'*64)['attachment_sha256'],'b'*64)
            self.assertEqual(m['attachment_sha256'],'a'*64)

    def test_email_mime_edge_cases_fail_before_render(self):
        for field,value in [('subject','a\u2028b'),('subject','a\x85b'),('subject',' leading'),
                            ('subject','=?utf-8?q?hello?='),('body','bad\ud800')]:
            p,j,d,m=inputs('email');m[field]=value
            for answer in d['answers']:
                if answer['question']=='Email '+field:answer['answer']=value
            with self.subTest(field=field,value=repr(value)), self.assertRaises(Blocked) as error:
                validate_manifest(m,p,j,d)
            self.assertEqual(error.exception.reason,'validation')

    def test_email_subject_diagnostic_preserves_specific_reason(self):
        p,j,d,m=inputs('email');m['subject']='=?utf-8?q?hello?='
        with self.assertRaisesRegex(Blocked,'MIME folding; shorten or rephrase'):
            validate_manifest(m,p,j,d)

    def test_checkbox_values_must_follow_option_order(self):
        p,j,d,m=inputs('google_forms')
        m['fields'].append({'id':'areas','section':'Skills','label':'Areas','required':False,
            'type':'checkboxes','value':['Product','Operations'],'options':['Operations','Product']})
        d['answers'].append({'question':'Areas','answer':'["Product", "Operations"]','source_ids':['exp2']})
        with self.assertRaises(Blocked):validate_manifest(m,p,j,d)


class ChannelLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base=tempfile.TemporaryDirectory();cls.packages={}
        for kind in ('email','google_forms'):
            root=Path(cls.base.name)/kind
            _,key,ph=prepare_channel(root,kind);cls.packages[kind]=(root,key,ph)
    @classmethod
    def tearDownClass(cls): cls.base.cleanup()
    def setUp(self): self.tmp=tempfile.TemporaryDirectory()
    def tearDown(self): self.tmp.cleanup()
    def load(self,kind='email',suffix='work'):
        base,self.key,self.ph=self.packages[kind]
        self.root=Path(self.tmp.name)/suffix;shutil.copytree(base,self.root)
        self.w=Workflow(self.root)
        self.observed=copy.deepcopy(self.w.s.get(self.ph)['form'])
    def approve(self):
        review_fixture(self.w,self.key,self.ph);self.w.approve(self.key,self.ph,'synthetic per-application approval')
    def history(self):
        return {'manifest_hash':digest(self.observed),'history_available':True,'equivalent_found':False,
                'checked_at':now(),'evidence':'Synthetic sent folder and recipient conversation inspected'}
    def begin(self,history=None):
        return self.w.begin(self.key,self.ph,self.observed,True,now(),history)

    def test_handoff_is_read_only_and_unsent(self):
        for kind in ('email','google_forms'):
            self.load(kind,kind)
            result=self.w.handoff(self.key,self.ph)
            self.assertFalse(result['external_action_authorized'])
            self.assertEqual(result['expected_submission'],self.observed)
            self.assertEqual(self.w.s.app(self.key)['state'],'draft')
            self.assertEqual('email.eml' in result['artifacts'],kind=='email')

    def test_email_requires_review_approval_and_history(self):
        self.load()
        with self.assertRaises(Blocked):self.begin(self.history())
        self.approve()
        with self.assertRaises(Blocked):self.begin()
        for field,value in [('history_available',False),('equivalent_found',True),('manifest_hash','a'*64),
                            ('checked_at','2020-01-01T00:00:00+00:00'),('evidence',' '),
                            ('checked_at',(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())]:
            with self.subTest(field=field):
                check=self.history();check[field]=value
                with self.assertRaises(Blocked):self.begin(check)
                self.assertEqual(self.w.s.app(self.key)['state'],'approved')

    def test_email_mutations_block_before_attempt(self):
        self.load();self.approve();original=copy.deepcopy(self.observed)
        for field,value in [('account','other@example.test'),('to',['other@example.test']),
                            ('cc',['alex@example.test']),('bcc',['alex@example.test']),
                            ('reply_to','other@example.test'),('subject','Changed'),('body','Changed'),
                            ('attach_resume',False),('attachment_sha256','a'*64),
                            ('destination','https://example.test/elsewhere')]:
            with self.subTest(field=field):
                self.observed=copy.deepcopy(original);self.observed[field]=value
                with self.assertRaises(Blocked):self.begin(self.history())
                self.assertEqual(self.w.s.app(self.key)['state'],'approved')

    def test_google_mutations_block_before_attempt(self):
        self.load('google_forms');self.approve();original=copy.deepcopy(self.observed)
        for field,value in [('form_id','different'),('account','other@example.test'),
                            ('response_email','other@example.test'),('collects_email','entered'),
                            ('attachment_sha256','a'*64),('resume_upload',None),
                            ('consents',[]),('destination','https://docs.google.com/forms/d/e/other/viewform')]:
            with self.subTest(field=field):
                self.observed=copy.deepcopy(original);self.observed[field]=value
                with self.assertRaises(Blocked):self.begin()
        for field,value in [('id','new-question'),('value','60 days'),('options',['30 days']),('section','Changed')]:
            self.observed=copy.deepcopy(original);self.observed['fields'][1][field]=value
            with self.assertRaises(Blocked):self.begin()

    def test_email_mime_integrity_is_bound_to_approval(self):
        self.load();self.approve();pkg=self.w.s.get(self.ph)
        (self.root/'artifacts'/pkg['artifact_dir']/'email.eml').write_text('Changed')
        with self.assertRaises(Blocked):self.begin(self.history())

    def test_parallel_email_attempts_only_one_wins(self):
        self.load();self.approve()
        def attempt(_):
            try:return self.begin(self.history())['state']
            except Blocked:return 'blocked'
        with ThreadPoolExecutor(max_workers=2) as pool:states=list(pool.map(attempt,range(2)))
        self.assertCountEqual(states,['attempting','blocked'])

    def test_exact_email_reused_for_another_job_blocks(self):
        self.load();pkg=self.w.s.get(self.ph)
        manifest=copy.deepcopy(pkg['form']);manifest.pop('attachment_sha256');manifest['attach_resume']=False
        package=self.w.prepare(self.key,pkg['draft'],manifest);self.ph=package['package_hash'];self.observed=self.w.s.get(self.ph)['form']
        self.approve();self.begin(self.history())
        pkg=self.w.s.get(self.ph);job=self.w.s.get(pkg['job_hash']);job.update(external_id='pm-102',url='https://jobs.example.test/pm-102')
        imported=self.w.job(job);draft=copy.deepcopy(pkg['draft']);draft['job_hash']=imported['job_hash']
        manifest=copy.deepcopy(pkg['form']);manifest['destination']=job['url']
        package=self.w.prepare(imported['job_key'],draft,manifest)
        review_fixture(self.w,imported['job_key'],package['package_hash'])
        self.w.approve(imported['job_key'],package['package_hash'],'second explicit approval')
        second=self.w.s.get(package['package_hash'])['form']
        self.assertEqual(email_fingerprint(second),email_fingerprint(self.observed))
        check=self.history();check['manifest_hash']=digest(second)
        with self.assertRaises(Blocked):self.w.begin(imported['job_key'],package['package_hash'],second,True,now(),check)

    def test_email_recovery_requires_new_package_and_approval(self):
        self.load();self.approve();attempt=self.begin(self.history())
        self.w.finish(self.key,attempt['attempt_id'],'unknown','Synthetic transport interrupted before send')
        self.w.reconcile(self.key,attempt['attempt_id'],'Synthetic connector confirms no send took place','user recovery confirmed')
        with self.assertRaises(Blocked):self.begin(self.history())
        pkg=self.w.s.get(self.ph);manifest=copy.deepcopy(pkg['form'])
        result=self.w.prepare(self.key,pkg['draft'],manifest);self.ph=result['package_hash'];self.observed=self.w.s.get(self.ph)['form']
        review_fixture(self.w,self.key,self.ph)
        with self.assertRaises(Blocked):self.w.approve(self.key,self.ph,'synthetic per-application approval')
        self.w.approve(self.key,self.ph,'new explicit approval after recovery')
        self.assertEqual(self.begin(self.history())['state'],'attempting')

    def test_reconciled_email_is_not_blocked_by_a_later_different_send(self):
        self.load();pkg=self.w.s.get(self.ph)
        manifest=copy.deepcopy(pkg['form']);manifest.pop('attachment_sha256');manifest['attach_resume']=False
        self.ph=self.w.prepare(self.key,pkg['draft'],manifest)['package_hash']
        self.observed=self.w.s.get(self.ph)['form'];original=copy.deepcopy(self.observed)
        self.approve();attempt=self.begin(self.history())
        self.w.reconcile(self.key,attempt['attempt_id'],'Verified no email left the synthetic outbox','recovery approved')
        draft=copy.deepcopy(pkg['draft']);manifest['subject']='Revised application'
        for answer in draft['answers']:
            if answer['question']=='Email subject':answer['answer']=manifest['subject']
        self.ph=self.w.prepare(self.key,draft,manifest)['package_hash'];self.observed=self.w.s.get(self.ph)['form']
        review_fixture(self.w,self.key,self.ph);self.w.approve(self.key,self.ph,'approval for revised email')
        attempt=self.begin(self.history());self.w.finish(self.key,attempt['attempt_id'],'confirmed','synthetic sent message 123')
        job=self.w.s.get(pkg['job_hash']);job.update(external_id='pm-103',url='https://jobs.example.test/pm-103')
        imported=self.w.job(job);draft=copy.deepcopy(pkg['draft']);draft['job_hash']=imported['job_hash']
        original['destination']=job['url'];self.key=imported['job_key']
        self.ph=self.w.prepare(self.key,draft,original)['package_hash'];self.observed=self.w.s.get(self.ph)['form']
        review_fixture(self.w,self.key,self.ph);self.w.approve(self.key,self.ph,'approval for second job')
        self.assertEqual(self.begin(self.history())['state'],'attempting')

    def test_offline_email_delivery_and_lost_receipt(self):
        for lost in (False,True):
            self.load(suffix=str(lost));self.approve()
            with patch('socket.create_connection',side_effect=AssertionError('No network in fake outbox')):
                result=submit_fixture(self.w,self.key,lose_receipt=lost)
            self.assertEqual(result['messages_accepted'],1);self.assertEqual(result['external_requests'],0)
            self.assertEqual(result['state'],'submission_unknown' if lost else 'submitted_confirmed')
            with self.assertRaises(Blocked):submit_fixture(self.w,self.key)

    def test_offline_google_multisection_submission(self):
        for lost in (False,True):
            self.load('google_forms',str(lost));self.approve()
            result=submit_fixture(self.w,self.key,lose_receipt=lost)
            self.assertEqual(result['requests_accepted'],1);self.assertEqual(result['external_requests'],0)
            self.assertEqual(result['state'],'submission_unknown' if lost else 'submitted_confirmed')
            with self.assertRaises(Blocked):self.begin()

    def test_real_cli_begin_disabled_in_sandbox_for_both_channels(self):
        for kind in ('email','google_forms'):
            self.load(kind,kind);self.approve()
            payload={'job_key':self.key,'package_hash':self.ph,'observed_submission':self.observed,'job_open':True,'observed_at':now()}
            if kind=='email':payload['duplicate_check']=self.history()
            path=self.root/'observation.json';path.write_text(json.dumps(payload))
            q=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/job.py'),'--workspace',str(self.root),'begin','--input',str(path)],capture_output=True,text=True)
            self.assertEqual(q.returncode,2,q.stdout+q.stderr)
            self.assertEqual(json.loads(q.stdout)['reason'],'unsupported')
            self.assertEqual(self.w.s.app(self.key)['state'],'approved')

    def test_live_cli_new_manifest_and_handoff(self):
        for kind in ('email','google_forms'):
            self.load(kind,kind);self.approve()
            with self.w.s.connect() as c:c.execute("UPDATE config SET value='live' WHERE key='mode'")
            payload={'job_key':self.key,'package_hash':self.ph}
            path=self.root/'input.json';path.write_text(json.dumps(payload))
            command=[sys.executable,'-B',str(ROOT/'scripts/job.py'),'--workspace',str(self.root)]
            handoff=subprocess.run([*command,'handoff','--input',str(path)],capture_output=True,text=True)
            self.assertEqual(handoff.returncode,0,handoff.stdout+handoff.stderr)
            self.assertEqual(json.loads(handoff.stdout)['result']['channel'],kind)
            payload.update(observed_submission=self.observed,job_open=True,observed_at=now())
            if kind=='email':payload['duplicate_check']=self.history()
            path.write_text(json.dumps(payload))
            result=subprocess.run([*command,'begin','--input',str(path)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertEqual(json.loads(result.stdout)['result']['state'],'attempting')
            self.assertEqual(self.w.s.app(self.key)['state'],'attempting')

    def test_cli_rejects_conflicting_manifest_arguments(self):
        self.load();pkg=self.w.s.get(self.ph)
        payload={'job_key':self.key,'draft':pkg['draft'],'submission':self.observed,'form':self.observed}
        path=self.root/'input.json';path.write_text(json.dumps(payload))
        result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/job.py'),'--workspace',str(self.root),'prepare','--input',str(path)],capture_output=True,text=True)
        self.assertEqual(result.returncode,2,result.stdout+result.stderr)
        self.assertEqual(json.loads(result.stdout)['reason'],'validation')
        self.assertEqual(self.w.s.app(self.key)['package_hash'],self.ph)

    def test_fixture_executor_rejects_live_workspace(self):
        for kind,executor in [('email',submit_email_fixture),('google_forms',submit_google_fixture)]:
            self.load(kind,kind)
            with self.w.s.connect() as c:c.execute("UPDATE config SET value='live' WHERE key='mode'")
            with self.assertRaises(Blocked):executor(self.w,self.key)

    def test_prepare_without_attachment_for_each_channel(self):
        for kind in ('email','google_forms'):
            self.load(kind,kind);pkg=self.w.s.get(self.ph);manifest=copy.deepcopy(pkg['form']);manifest.pop('attachment_sha256')
            if kind=='email':manifest['attach_resume']=False
            else:manifest.update(resume_upload=None,account=None,collects_email='none',response_email=None)
            result=self.w.prepare(self.key,pkg['draft'],manifest)
            self.ph=result['package_hash'];self.observed=self.w.s.get(self.ph)['form'];self.approve()
            self.assertNotIn('attachment_sha256',self.observed)
            result=submit_fixture(self.w,self.key)
            self.assertEqual(result['state'],'submitted_confirmed')


if __name__ == '__main__': unittest.main()
