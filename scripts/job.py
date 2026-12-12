#!/usr/bin/env python3
"""Machine-readable skill interface. Read SKILL.md before live use."""
import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from shortlist.common import Blocked, canonical, require
from shortlist.store import Store
from shortlist.workflow import Workflow
from shortlist.telemetry import Telemetry

STAGE={'handoff':'workflow','bank':'intake','response':'questions','profile-correct':'intake','reconcile':'submission','base':'intake','init':'intake','profile':'intake','job':'discovery','discover':'discovery','task':'tailoring','question':'questions','answer':'questions','prepare':'tailoring','review':'content_gate','approve':'approval','begin':'submission','finish':'submission','sandbox-submit':'submission','export-bank':'intake','status':'workflow','telemetry':'workflow','schema':'workflow'}

def submission_arg(payload, current, legacy):
    require(not (current in payload and legacy in payload), 'validation', 'Use only one submission argument')
    return payload.get(current, payload.get(legacy))

def write_output(output,path=None):
    text=json.dumps(output,indent=2,ensure_ascii=False)+'\n'
    if path is None:
        print(text,end='')
        return
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.job-output-',dir=path.parent) as directory:
        temporary=Path(directory)/'result.json'
        temporary.write_text(text,encoding='utf-8')
        os.replace(temporary,path)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace',type=Path,required=True)
    p.add_argument('action',choices=STAGE)
    p.add_argument('--input',type=Path,help='Structured JSON input; never put secrets in command arguments')
    p.add_argument('--output',type=Path,help='Write result to a local file')
    args=p.parse_args()
    start=time.monotonic(); run=str(uuid.uuid4()); t=None; warnings=[]
    try:
        payload=json.loads(args.input.read_text()) if args.input else {}
        if args.action=='init': Store.init(args.workspace,payload.get('mode','sandbox'),payload.get('telemetry',True))
        s=Store(args.workspace); w=Workflow(args.workspace)
        t=w.telemetry
        enabled=t.enabled and args.action!='telemetry'
        def event(stage,outcome,**kw):
            if enabled and not t.event(stage,outcome,run_id=run,**kw): warnings.append('telemetry_write_failed')
        event('workflow','start')
        a=args.action
        if a=='init': result={'initialized':True,'mode':s.config('mode')}
        elif a=='base': result=w.set_base(payload['job_key'],payload['package_hash'])
        elif a=='profile-correct':
            from shortlist.models import validate
            validate('correction',payload['correction'])
            result=w.profile(payload['profile'],payload['correction'])
        elif a=='reconcile': result=w.reconcile(payload['job_key'],payload['attempt_id'],payload['evidence'],payload['source_reference'])
        elif a=='bank': result=w.bank()
        elif a=='response': result=w.response(payload['question_id'])
        elif a=='profile': result=w.profile(payload)
        elif a=='job': result=w.job(payload)
        elif a=='task': result=w.task(payload['job_key'])
        elif a=='question': result=w.question(payload)
        elif a=='answer': result=w.answer(payload['question_id'],payload['response'])
        elif a=='prepare':
            result=w.prepare(payload['job_key'],payload['draft'],submission_arg(payload,'submission','form'))
        elif a=='handoff': result=w.handoff(payload['job_key'],payload['package_hash'])
        elif a=='review': result=w.review(payload['job_key'],payload['review'])
        elif a=='approve': result=w.approve(payload['job_key'],payload['package_hash'],payload['source_reference'])
        elif a=='begin':
            require(s.config('mode')=='live','unsupported','Real submission begin is disabled in sandbox; use sandbox-submit')
            result=w.begin(payload['job_key'],payload['package_hash'],submission_arg(payload,'observed_submission','observed_form'),payload['job_open'],payload['observed_at'],payload.get('duplicate_check'))
        elif a=='finish': result=w.finish(payload['job_key'],payload['attempt_id'],payload['outcome'],payload['evidence'])
        elif a=='sandbox-submit':
            from shortlist.sandbox import submit_fixture
            result=submit_fixture(w,payload['job_key'],payload.get('lose_receipt',False))
        elif a=='discover':
            require(s.config('mode')=='live','unsupported','Sandbox discovery uses saved feed fixtures; no network')
            from shortlist.discovery import fetch
            jobs,raw=fetch(payload['provider'],payload['board']); raw_hash=s.put('feed',raw)
            imported=[]
            for index,j in enumerate(jobs):
                try: imported.append({'index':index,'ok':True,**w.job(j)})
                except (Blocked,KeyError,ValueError,TypeError): imported.append({'index':index,'ok':False,'reason':'validation'})
            result={'feed_hash':raw_hash,'jobs':imported,'imported':sum(j['ok'] for j in imported),'failed':sum(not j['ok'] for j in imported)}
        elif a=='export-bank': result={'markdown':w.export_bank()}
        elif a=='status': result=w.status()
        elif a=='schema':
            from shortlist.models import SCHEMAS
            result=SCHEMAS
        elif a=='telemetry':
            if 'enabled' in payload:
                require(type(payload['enabled']) is bool,'validation','enabled must be boolean')
                with s.connect() as c: c.execute("UPDATE config SET value=? WHERE key='telemetry'",(str(payload['enabled']),))
            result=t.report()
        event('workflow','pass',reason='success')
        event('workflow','end',duration_ms=round((time.monotonic()-start)*1000))
        if w.telemetry.failure_count: warnings.append('telemetry_write_failed')
        output={'ok':True,'result':result,'telemetry_warnings':sorted(set(warnings))}
        try: write_output(output,args.output)
        except OSError:
            write_output({'ok':False,'reason':'io_error','operation_completed':True,'result':result,
                          'detail':'Operation completed, but the output file could not be written. Use this result or status; do not repeat a mutation blindly.'})
            return 2
        return 0
    except Exception as e:
        reason=e.reason if isinstance(e,Blocked) else ('validation' if isinstance(e,(KeyError,ValueError)) else 'io_error' if isinstance(e,OSError) else 'unknown')
        if t and t.enabled and args.action!='telemetry':
            t.event('workflow','blocked',run_id=run,reason=reason)
            t.event('workflow','end',run_id=run,duration_ms=round((time.monotonic()-start)*1000))
        output={'ok':False,'reason':reason,'detail':str(e) if isinstance(e,Blocked) else 'Command failed ('+type(e).__name__+'); check input, runtime and persisted application state before retrying.'}
        try: write_output(output,args.output)
        except OSError: write_output(output)
        return 2

if __name__=='__main__': sys.exit(main())
