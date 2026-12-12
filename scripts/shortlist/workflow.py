import difflib
from functools import wraps
from .telemetry import Telemetry
import json
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit, unquote
from .common import Blocked, canonical, digest, filehash, now, require, write_json
from .store import Store
from .models import validate
from .discovery import canonical_url, screen
from .content import checks, packet
from .delivery import (channel, validate_manifest, with_attachment, write_email, recent,
                       validate_duplicate_check, email_fingerprint, handoff as delivery_handoff)

TERMINAL={'attempting','submission_unknown','submitted_confirmed','submitted_user_reported'}

def instrument(stage):
    def decorate(fn):
        @wraps(fn)
        def run(self,*args,**kwargs):
            with self.telemetry.operation(stage) as op:
                result=fn(self,*args,**kwargs)
                if fn.__name__=='profile': op.count('claims',result['claims'])
                if fn.__name__=='job': op.count('jobs',1)
                if fn.__name__=='question': op.count('questions',0 if result['existing'] else 1)
                if fn.__name__=='answer':
                    op.count('resolved',int(result['claim_recorded'] or result['status']=='no'))
                    if result['status'] in ('unknown','skip'): op.result('skip','missing_evidence')
                if fn.__name__=='begin' and result.get('retry'): op.count('retries',1)
                if fn.__name__=='prepare' and not (result['pdf_gate']['pass'] and result['content_gate']['pass']): op.result('blocked','validation')
                if fn.__name__=='review' and result['state']=='needs_input': op.result('blocked','missing_evidence')
                if fn.__name__=='finish' and result['state']=='submission_unknown': op.result('blocked','unknown')
                return result
        return run
    return decorate

class Workflow:
    def __init__(self, root):
        self.s=Store(root)
        self.telemetry=Telemetry(self.s.root,enabled=self.s.config('telemetry')=='True')

    @instrument('intake')
    def profile(self,value,correction=None):
        validate('profile',value)
        if correction is not None: validate('correction',correction)
        value=json.loads(canonical(value))
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            prior=c.execute("SELECT hash FROM heads WHERE key='profile'").fetchone()
            if prior:
                old=self.s.get(prior[0]); allowed=set(); removed=set()
                if correction is not None:
                    require(correction['expected_bank_hash']==prior[0] and bool(correction['source_reference'].strip()),'stale','Explicit correction needs current bank hash and user reference')
                    allowed=set(correction['replace_ids']); removed=set(correction.get('remove_ids',[]))
                    old_ids={group+':'+item['id'] for group in ('roles','claims','answers') for item in old[group]}
                    new_ids={group+':'+item['id'] for group in ('roles','claims','answers') for item in value[group]}
                    require(removed<=old_ids and not removed.intersection(allowed|new_ids),'validation','Remove IDs must exist and be absent from the replacement profile')
                    require(old_ids-new_ids==removed,'validation','Correction omissions must be explicit remove_ids; provide the complete current bank')
                    require(allowed<=new_ids,'validation','Replacement IDs must be present')
                incoming_answers={item['id']:item for item in value['answers']}
                incoming_claims={item['id']:item for item in value['claims']}
                for row in c.execute('SELECT id,data,response FROM questions WHERE response IS NOT NULL'):
                    answer_id='cap_'+digest(row['id'])[:16]
                    response=json.loads(row['response']); question=json.loads(row['data'])
                    expected={'id':answer_id,'question':question['question'],'answer':response['status']+': '+response['answer'],
                              'scope':response['scope'],'source':{'kind':'user_reported','reference':response['source_reference']}}
                    require(answer_id not in incoming_answers or incoming_answers[answer_id]==expected,'validation','Use answer correction to edit a question-linked FAQ')
                    linked=response.get('claim')
                    if linked and linked['id'] in incoming_claims:
                        require(incoming_claims[linked['id']]==linked,'validation','Use answer correction to edit its linked claim')
                    if linked and 'answers:'+answer_id in removed and linked['id'] in {x['id'] for x in old['claims']}:
                        require('claims:'+linked['id'] in removed,'validation','Retire the linked claim too, or use answer correction')
                    if linked and 'claims:'+linked['id'] in removed:
                        require('answers:'+answer_id in removed or answer_id not in {x['id'] for x in old['answers']},'validation','Retire the linked FAQ too, or use answer correction to retract its claim')
                for group in ('roles','claims','answers'):
                    merged={item['id']:item for item in old[group] if group+':'+item['id'] not in removed}
                    for item in value[group]:
                        identity=group+':'+item['id']
                        retired=c.execute('SELECT hash FROM heads WHERE key=?',('retired:'+identity,)).fetchone()
                        require(retired is None or identity in allowed,'duplicate','Retired ID needs an explicit correction to restore')
                        previous=merged.get(item['id'])
                        require(previous is None or previous==item or identity in allowed,'duplicate','Conflicting existing ID; use profile-correct with explicit replacements')
                        merged[item['id']]=item
                        if retired: c.execute('DELETE FROM heads WHERE key=?',('retired:'+identity,))
                    value[group]=list(merged.values())
                for identity in removed:
                    self.s.put_in(c,'retirement',{'identity':identity,'bank_hash':prior[0],'source_reference':correction['source_reference'],'at':now()},'retired:'+identity)
            validate('profile',value)
            h=self.s.put_in(c,'profile',value,'profile')
            c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),'profile_import',canonical({'hash':h,'correction':correction})))
        return {'bank_hash':h,'claims':len(value['claims'])}

    @instrument('discovery')
    def job(self,value):
        validate('job',value)
        value=json.loads(canonical(value)); value['url']=canonical_url(value['url'])
        value['aliases']=[canonical_url(u) for u in value['aliases']]
        key=f'{value["provider"]}:{value["board"]}:{value["external_id"]}'
        urls=set([value['url']]+value['aliases']); existing=None
        pref=self.s.get(self.s.head('profile'))['preferences']
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            rows=c.execute("SELECT key,hash FROM heads WHERE key LIKE 'job:%'").fetchall()
            direct=next((r for r in rows if r['key']=='job:'+key),None)
            if direct: existing=self.s.get(direct['hash'])
            else:
                matches=[]
                for row in rows:
                    candidate=self.s.get(row['hash'])
                    shared=urls.intersection([candidate['url']]+candidate['aliases'])
                    explicit=bool(shared.intersection(value['aliases']+candidate['aliases']))
                    specific=any(candidate['external_id'] in unquote(urlsplit(u).path).split('/') for u in shared)
                    if (shared and (explicit or specific or candidate['external_id']==value['external_id']) and
                        candidate['title'].strip().casefold()==value['title'].strip().casefold() and
                        (candidate['company'].strip().casefold()==value['company'].strip().casefold() or candidate['external_id']==value['external_id'])): matches.append((row,candidate))
                require(len(matches)<=1,'duplicate','Ambiguous URL alias; resolve canonical job identity')
                if matches: direct,existing=matches[0]; key=direct['key'][4:]
            pending=c.execute('SELECT hash FROM heads WHERE key=?',('pending_job:'+key,)).fetchone()
            seen=c.execute('SELECT hash FROM heads WHERE key=?',('seen:'+key,)).fetchone()
            observed_at=datetime.fromisoformat(value['retrieved_at'].upper().replace('Z','+00:00'))
            raw_hash=self.s.put_in(c,'job_observation',value)
            unparsed=any(r['id']=='unparsed' for r in value['requirements'])
            same_source=lambda left,right: all(left[k]==right[k] for k in ('text','title','location','availability'))
            pending_value=self.s.get(pending[0]) if pending else None
            matches_pending=pending_value is not None and same_source(value,pending_value)
            older=seen and observed_at < datetime.fromisoformat(self.s.get(seen[0])['retrieved_at'].upper().replace('Z','+00:00'))
            if older and not (matches_pending and not unparsed):
                if not same_source(value,existing) and not matches_pending:
                    # Arrival order and source timestamps can disagree. Novel evidence
                    # must block approval even when its timestamp is older.
                    # A newer pending revision stays the reconciliation target.
                    newer_pending=pending_value is not None and datetime.fromisoformat(pending_value['retrieved_at'].upper().replace('Z','+00:00'))>observed_at
                    if not newer_pending: self.s.put_in(c,'job_observation',value,'pending_job:'+key)
                    return {'job_key':key,'job_hash':direct['hash'],'observation_hash':raw_hash,'applied':False,'ignored_older':newer_pending,'jd_changed':True,'screen':screen(value,pref)}
                require(unparsed,'stale','Older parsed revision was not applied; reconcile the pending source or fetch current evidence')
                return {'job_key':key,'job_hash':direct['hash'],'observation_hash':raw_hash,'applied':False,'ignored_older':True,'jd_changed':bool(pending),'screen':screen(existing,pref)}
            if pending and not unparsed:
                require(matches_pending,'stale','Parsed revision must reconcile the pending source JD')
            if not older: self.s.put_in(c,'job_observation',value,'seen:'+key)
            if existing:
                for field in ('provider','board','external_id'): value[field]=existing[field]
                value['aliases']=sorted(set(value['aliases']+existing['aliases']+[value['url']])-{existing['url']})
                value['url']=existing['url']
                same_source=all(value[k]==existing[k] for k in ('text','title','location','availability'))
                if unparsed and (not same_source or pending):
                    self.s.put_in(c,'job_observation',value,'pending_job:'+key)
                    return {'job_key':key,'job_hash':direct['hash'],'observation_hash':raw_hash,'applied':False,'jd_changed':True,'screen':screen(value,pref)}
                if unparsed:
                    value['requirements']=existing['requirements']; value['company']=existing['company']
                # Only timestamp-only refreshes retain the semantic revision time.
                if same_source and value['requirements']==existing['requirements']:
                    value['retrieved_at']=existing['retrieved_at']
            h=self.s.put_in(c,'job',value,'job:'+key)
            c.execute('DELETE FROM heads WHERE key=?',('pending_job:'+key,))
            c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),'job_import',canonical({'key':key,'hash':h,'observation':raw_hash})))
        return {'job_key':key,'job_hash':h,'observation_hash':raw_hash,'applied':True,'jd_changed':False,'screen':screen(value,pref)}

    def bank(self):
        h=self.s.head('profile')
        return {'bank_hash':h,'profile':self.s.get(h)}

    def _response_view(self,c,row,profile):
        qid=row['id']; answer_id='cap_'+digest(qid)[:16]
        faq=next((a for a in profile['answers'] if a['id']==answer_id),None)
        saved=json.loads(row['response']) if row['response'] else None
        retired=c.execute('SELECT hash FROM heads WHERE key=?',('retired:answers:'+answer_id,)).fetchone() is not None
        ref=c.execute('SELECT hash FROM heads WHERE key=?',('response:'+qid,)).fetchone()
        active=saved if faq is not None and not retired else None
        if active and active.get('claim') and active['claim']['id'] not in {x['id'] for x in profile['claims']}:
            active=dict(active,claim=None)
        return {'question_id':qid,'question':json.loads(row['data']),'answer_id':answer_id,
                'response':active,'response_hash':ref[0] if ref else None,'retired':retired}

    def response(self,qid):
        with self.s.connect() as c:
            c.execute('BEGIN')
            h=c.execute("SELECT hash FROM heads WHERE key='profile'").fetchone()[0]
            row=c.execute('SELECT * FROM questions WHERE id=?',(qid,)).fetchone()
            require(row is not None,'validation','Unknown question')
            return {'bank_hash':h,**self._response_view(c,row,self.s.get(h))}

    @instrument('tailoring')
    def task(self,key):
        bh=self.s.head('profile'); jh=self.s.head('job:'+key)
        profile=self.s.get(bh)
        for group in ('claims','answers'):
            profile[group]=[x for x in profile[group] if x.get('scope','global') in ('global','job:'+key)]
        result=packet(profile,self.s.get(jh),bh,jh)
        result['profile_view']='Scoped to this job; bank_hash identifies the complete immutable bank.'
        with self.s.connect() as c:
            history=[self._response_view(c,r,profile) for r in c.execute('SELECT * FROM questions')]
            pending=c.execute('SELECT hash FROM heads WHERE key=?',('pending_job:'+key,)).fetchone()
            result['pending_job']=self.s.get(pending[0]) if pending else None
        result['prior_questions']=[r for r in history if not r['retired'] and (r['question']['job_key']==key or (r['response'] and r['response'].get('scope')=='global'))]
        answered={r['question']['requirement_id'] for r in result['prior_questions'] if r['response'] and r['question']['job_key']==key}
        result['next_question']=next((r for r in result['tag_gaps'] if r['id'] not in answered),None)
        return result

    @instrument('questions')
    def question(self,value):
        validate('question',value)
        job=self.s.get(self.s.head('job:'+value['job_key']))
        require(value['requirement_id'] in {r['id'] for r in job['requirements']},'validation','Unknown requirement')
        cap=value['capability'].strip().casefold()
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            profile=self.s.get(c.execute("SELECT hash FROM heads WHERE key='profile'").fetchone()[0])
            for old in c.execute('SELECT * FROM questions WHERE capability=?',(cap,)):
                view=self._response_view(c,old,profile)
                if view['retired']: continue
                response=view['response']
                if view['question']['job_key']==value['job_key'] or (response and response.get('scope')=='global'):
                    return {**view,'existing':True}
            qid=str(uuid.uuid4()); c.execute('INSERT INTO questions VALUES (?,?,?,NULL)',(qid,cap,canonical(value)))
        return {'question_id':qid,'existing':False,'question':value['question']}

    @instrument('questions')
    def answer(self,qid,value):
        validate('response',value); value=json.loads(canonical(value))
        require(value['status'] in ('yes','adjacent') or value['claim'] is None,'validation','Negative or skipped response cannot create a claim')
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT * FROM questions WHERE id=?',(qid,)).fetchone()
            require(row is not None,'validation','Unknown question')
            answer_id='cap_'+digest(qid)[:16]
            retired=c.execute('SELECT hash FROM heads WHERE key=?',('retired:answers:'+answer_id,)).fetchone()
            require(retired is None,'duplicate','This response was retired; ask a new question or explicitly restore the original FAQ first')
            question=json.loads(row['data']); scope=value.get('scope','job:'+question['job_key'])
            require(scope in ('global','job:'+question['job_key']),'validation','Answer scope must be global or this job')
            value['scope']=scope
            ph=c.execute("SELECT hash FROM heads WHERE key='profile'").fetchone()[0]
            profile=self.s.get(ph)
            previous=json.loads(row['response']) if row['response'] else None
            correction=value.pop('correction',None)
            prior_hash=c.execute('SELECT hash FROM heads WHERE key=?',('response:'+qid,)).fetchone()
            if previous:
                previous={k:v for k,v in previous.items() if k!='correction'}
                require(correction is not None,'needs_human','Changing a recorded answer requires an explicit correction')
                require(correction['expected_bank_hash']==ph and prior_hash and correction['previous_response_hash']==prior_hash[0],'stale','Correction must reference the current bank and prior answer')
                require(bool(correction['source_reference'].strip()),'needs_human','Record the user correction reference')
                old_claim=previous.get('claim')
                expected={old_claim['id']} if old_claim else set()
                require(set(correction['retire_claim_ids'])==expected,'validation','Explicitly retire the earlier answer claim before replacing this response')
                profile['claims']=[x for x in profile['claims'] if x['id'] not in expected]
                for identity in expected:
                    self.s.put_in(c,'retirement',{'identity':'claims:'+identity,'bank_hash':ph,'source_reference':correction['source_reference'],'at':now()},'retired:claims:'+identity)
            else:
                require(correction is None,'validation','No earlier answer to correct')
            if value['claim']:
                require(len(value['answer'].split())>=8,'missing_evidence','A bare yes cannot establish an achievement')
                require(value['claim']['source']['kind']=='user_reported' and value['claim']['source']['reference']==value['source_reference'],'validation','New claim must preserve user provenance')
                require(value['claim'].get('scope',scope)==scope,'validation','Claim scope must match the answer')
                value['claim']['scope']=scope
                require(value['claim']['id'] not in {x['id'] for x in profile['claims']},'duplicate','Existing claim cannot be replaced by an answer; use profile-correct')
                retired=c.execute('SELECT hash FROM heads WHERE key=?',('retired:claims:'+value['claim']['id'],)).fetchone()
                require(retired is None,'duplicate','Use a new claim ID for corrected answer evidence')
                profile['claims'].append(value['claim'])
            answer_id='cap_'+digest(qid)[:16]
            profile['answers']=[a for a in profile['answers'] if a['id']!=answer_id]+[{'id':answer_id,'question':question['question'],'answer':value['status']+': '+value['answer'],'scope':scope,'source':{'kind':'user_reported','reference':value['source_reference']}}]
            validate('profile',profile)
            response_hash=self.s.put_in(c,'question_response',{'question_id':qid,'response':value,'correction':correction,'at':now()},'response:'+qid)
            self.s.put_in(c,'profile',profile,'profile')
            c.execute('UPDATE questions SET response=? WHERE id=?',(canonical(value),qid))
            c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),'question_answered',canonical({'id':qid,'response_hash':response_hash})))
        return {'status':value['status'],'claim_recorded':bool(value['claim']),'needs_detail':value['status']=='yes' and not value['claim'],'scope':scope,'answer_id':answer_id,'response_hash':response_hash}

    @instrument('tailoring')
    def prepare(self,key,draft,form=None):
        validate('draft',draft)
        missing_form=form is None
        if not missing_form: validate('submission',form)
        bh=self.s.head('profile'); jh=self.s.head('job:'+key)
        require((bh,jh)==(draft['bank_hash'],draft['job_hash']),'stale','Draft must use current bank and saved JD')
        job=self.s.get(jh); profile=self.s.get(bh)
        if missing_form: form={'destination':job['url'],'account':profile['email'],'fields':[],'consents':[]}
        with self.s.connect() as c:
            old=c.execute('SELECT * FROM applications WHERE job_key=?',(key,)).fetchone()
        require(not old or old['state'] not in TERMINAL,'duplicate','Existing submission/uncertain attempt must be reconciled first')
        with self.telemetry.operation('content_gate') as gate:
            result=checks(profile,job,draft)
            if missing_form:
                result['errors'].append('missing_form'); result['pass']=False
            for code in result['errors']: gate.check(code,False)
            gate.count('failed_checks',len(result['errors']))
            gate.result('pass' if result['pass'] else 'fail','success' if result['pass'] else 'validation')
        # Invalid structural references cannot be rendered. Content failures remain previewable.
        require(all(b['claim_id'] in {c['id'] for c in profile['claims']} for b in draft['bullets']),'validation','Unknown claim')
        validate_manifest(form,profile,job,draft)
        from .render import build, ROOT
        revision=str(uuid.uuid4()); out=self.s.root/'artifacts'/revision
        with self.telemetry.operation('render'):
            pdf=build(profile,draft,out)
        with self.telemetry.operation('pdf_gate') as gate:
            for code in pdf['errors']: gate.check(code,False)
            gate.count('failed_checks',len(pdf['errors']))
            gate.result('pass' if pdf['pass'] else 'fail','success' if pdf['pass'] else 'validation')
        form=with_attachment(form,pdf['pdf_hash'])
        if channel(form)=='email': write_email(form,out)
        selected={b['claim_id'] for b in draft['bullets']}
        oldtext='\n'.join(c['text'] for c in profile['claims'])
        newtext='\n'.join(b['text'] for b in draft['bullets'])
        record={'diff_basis':'bank claims to selected draft bullets; no prior resume base', 'before_summary':None,'after_summary':draft['summary'],'after_skills':draft['skills'],'selected':sorted(selected),'omitted':[c['id'] for c in profile['claims'] if c['id'] not in selected],
                'actual_diff':list(difflib.unified_diff(oldtext.splitlines(),newtext.splitlines(),fromfile='bank',tofile='draft',lineterm='')),'decisions':draft['decisions']}
        try:
            base=self.s.get(self.s.head('resume_base'))
        except Blocked as exc:
            if exc.reason!='missing_evidence': raise
            base=None
        if base:
            record.update(diff_basis='actual prior base PDF extraction to actual new PDF extraction',base_package_hash=base['package_hash'],before_summary=base['draft']['summary'],before_skills=base['draft']['skills'])
            record['actual_diff']=list(difflib.unified_diff(base['extracted_text'].splitlines(),(out/'extracted.txt').read_text().splitlines(),fromfile='base-pdf',tofile='new-pdf',lineterm=''))
        write_json(out/'change-record.json',record); write_json(out/'content-report.json',result)
        write_json(out/'draft.json',draft); write_json(out/'form.json',form)
        value={'job_key':key,'bank_hash':bh,'job_hash':jh,'draft':draft,'form':form,'content_report':result,'pdf_report':pdf,
               'artifact_dir':revision,'files':{f.name:filehash(f) for f in out.iterdir()},'template_hash':digest({'css':filehash(ROOT/'assets/resume.css'),'font':filehash(ROOT/'assets/NotoSans.ttf'),'bold_font':filehash(ROOT/'assets/NotoSans-Bold.ttf'),'renderer':filehash(ROOT/'scripts/shortlist/render.py')}),'schema_version':1}
        ph=self.s.put('package',value)
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            current=c.execute('SELECT state FROM applications WHERE job_key=?',(key,)).fetchone()
            require(not current or current[0] not in TERMINAL,'duplicate','Application changed during preparation')
            c.execute('INSERT INTO applications VALUES (?,?,?,NULL,NULL,NULL) ON CONFLICT(job_key) DO UPDATE SET package_hash=excluded.package_hash,state=excluded.state,approval=NULL,attempt=NULL,receipt=NULL',(key,ph,'draft'))
        self.s.log('prepared',{'job_key':key,'package_hash':ph})
        return {'package_hash':ph,'artifacts':str(out),'content_gate':result,'pdf_gate':{'pass':pdf['pass'],'errors':pdf['errors']},'state':'draft'}

    def current(self,key,ph=None):
        app=self.s.app(key)
        require(app['state']!='recovery_required','stale','Recovery requires a newly prepared package')
        if ph: require(ph==app['package_hash'],'stale','Package was replaced')
        pkg=self.s.get(app['package_hash'])
        with self.s.connect() as c: pending=c.execute('SELECT hash FROM heads WHERE key=?',('pending_job:'+key,)).fetchone()
        require(pending is None,'stale','New source JD needs parsing and reconciliation')
        require(pkg['bank_hash']==self.s.head('profile') and pkg['job_hash']==self.s.head('job:'+key),'stale','Bank or JD changed; prepare and review again')
        folder=self.s.root/'artifacts'/pkg['artifact_dir']
        for name,h in pkg['files'].items(): require((folder/name).is_file() and filehash(folder/name)==h,'stale','Artifact integrity changed')
        require(screen(self.s.get(pkg['job_hash']),self.s.get(pkg['bank_hash'])['preferences'])['eligible_for_review'],'validation','Job conflicts with saved preferences; resolve explicitly before approval')
        require(self.s.get(pkg['job_hash'])['availability']=='open','stale','Saved job is not open')
        require(pkg['pdf_report']['pass'] and pkg['content_report']['pass'],'validation','PDF/content gates failed')
        return app,pkg

    @instrument('content_gate')
    def review(self,key,value):
        validate('review',value)
        app,pkg=self.current(key,value['package_hash'])
        require(app['state'] not in TERMINAL,'duplicate','Cannot review a submitted/uncertain application')
        require(value['reviewer'].strip().casefold()!=pkg['draft']['author'].strip().casefold() or value['mode']=='human','validation','Author cannot claim independent review')
        gaps=set(pkg['content_report'].get('disclosed_unmet_requirements',[]))
        require(gaps<=set(value.get('acknowledged_gaps',[])),'missing_evidence','Reviewer must explicitly acknowledge disclosed unmet requirements')
        passed=value['verdict']=='pass' and all(x['pass'] for x in value['criteria'].values())
        rh=self.s.put('review',value)
        with self.s.connect() as c:
            changed=c.execute("UPDATE applications SET state=?,approval=NULL WHERE job_key=? AND package_hash=? AND state IN ('draft','needs_input','reviewed','approved')",('reviewed' if passed else 'needs_input',key,value['package_hash'])).rowcount
            require(changed==1,'stale','Application changed during review')
        self.s.put('review_link',{'hash':rh},'review:'+app['package_hash'])
        self.s.log('review',{'package_hash':app['package_hash'],'review_hash':rh})
        return {'state':'reviewed' if passed else 'needs_input','review_hash':rh}

    @instrument('approval')
    def approve(self,key,ph,source_reference):
        app,pkg=self.current(key,ph)
        require(app['state']=='reviewed','needs_human','Independent or explicit human content review must pass first')
        require(bool(source_reference.strip()),'needs_human','Record the explicit user approval message reference')
        approval={'package_hash':ph,'form_hash':digest(pkg['form']),'source_reference':source_reference,'at':now()}
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            for row in c.execute("SELECT data FROM audit WHERE event='approved'"):
                earlier=json.loads(row[0])
                if earlier['source_reference'].strip()==source_reference.strip():
                    require(self.s.get(earlier['package_hash'])['job_key']!=key,'needs_human','A new application approval reference is required; prior approval cannot be replayed')
            changed=c.execute("UPDATE applications SET state=?,approval=? WHERE job_key=? AND package_hash=? AND state='reviewed'",('approved',canonical(approval),key,ph)).rowcount
            require(changed==1,'stale','Application changed during approval')
            c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),'approved',canonical(approval)))
        return {'state':'approved','package_hash':ph,'form_hash':approval['form_hash']}

    @instrument('submission')
    def begin(self,key,ph,observed_form,job_open,observation_time,duplicate_check=None):
        validate('submission',observed_form)
        app,pkg=self.current(key,ph)
        require(app['state']=='approved','needs_human','Current package needs per-application approval')
        require(job_open is True,'stale','Live job availability must be checked')
        require(recent(observation_time),'stale','Submission/job observation must be recent')
        require(digest(observed_form)==digest(pkg['form']),'stale','Observed form, account or consent differs from approved package')
        is_email=channel(pkg['form'])=='email'
        if is_email: validate_duplicate_check(pkg['form'],duplicate_check)
        else: require(duplicate_check is None,'validation','Email history check is only valid for email')
        fingerprint=email_fingerprint(pkg['form']) if is_email else None
        approval=json.loads(app['approval'])
        require(approval['package_hash']==ph,'stale','Approval does not match')
        attempt=str(uuid.uuid4())
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            heads=dict(c.execute('SELECT key,hash FROM heads'))
            require('pending_job:'+key not in heads,'stale','New source JD needs reconciliation')
            require(heads['profile']==pkg['bank_hash'] and heads['job:'+key]==pkg['job_hash'],'stale','Evidence changed during submit check')
            if is_email:
                reconciled = {json.loads(row[0])['attempt'] for row in c.execute("SELECT data FROM audit WHERE event='reconciled'")}
                for row in c.execute("SELECT data FROM audit WHERE event='attempt_started'"):
                    earlier=json.loads(row[0])
                    if earlier.get('email_fingerprint')==fingerprint and earlier['attempt'] not in reconciled:
                        previous_app=c.execute('SELECT state FROM applications WHERE job_key=?',(earlier['job_key'],)).fetchone()
                        require(not previous_app or previous_app[0] not in TERMINAL,'duplicate','Equivalent email has an unresolved or submitted local attempt')
            changed=c.execute("UPDATE applications SET state='attempting',attempt=? WHERE job_key=? AND state='approved' AND package_hash=?",(attempt,key,ph)).rowcount
            require(changed==1,'duplicate','Concurrent attempt already started')
            previous=sum(json.loads(r[0]).get('job_key')==key for r in c.execute("SELECT data FROM audit WHERE event='attempt_started'"))
            c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),'attempt_started',canonical({'job_key':key,'attempt':attempt,'package_hash':ph,**({'email_fingerprint':fingerprint,'duplicate_check':duplicate_check} if is_email else {})})))
        return {'retry':previous>0,'attempt_id':attempt,'state':'attempting','channel':channel(pkg['form']),'action':'One send action only. If uncertain, record unknown and reconcile; never retry automatically.' if is_email else 'One submit action only. If uncertain, record unknown and reconcile; never retry automatically.'}

    def handoff(self,key,ph):
        app,pkg=self.current(key,ph)
        require(app['state'] not in TERMINAL,'duplicate','Application is already submitted or uncertain')
        return delivery_handoff(pkg,ph,self.s.root,app['state'])

    @instrument('submission')
    def finish(self,key,attempt,outcome,evidence):
        require(outcome in ('confirmed','unknown','user_reported'),'validation','Invalid submission outcome')
        require(bool(evidence.strip()),'missing_evidence','Receipt or user-message reference required')
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            app=c.execute('SELECT * FROM applications WHERE job_key=?',(key,)).fetchone()
            require(app and app['attempt']==attempt and app['state'] in ('attempting','submission_unknown'),'duplicate','No matching open attempt')
            state={'confirmed':'submitted_confirmed','unknown':'submission_unknown','user_reported':'submitted_user_reported'}[outcome]
            receipt={'outcome':outcome,'reference':evidence,'at':now()}
            c.execute('UPDATE applications SET state=?,receipt=? WHERE job_key=?',(state,canonical(receipt),key))
        self.s.log('attempt_result',{'attempt':attempt,**receipt})
        return {'state':state}

    @instrument('submission')
    def reconcile(self,key,attempt,evidence,source_reference):
        require(isinstance(evidence,str) and len(evidence.strip())>=12 and isinstance(source_reference,str) and bool(source_reference.strip()),'missing_evidence','Non-submission evidence and explicit user recovery reference required')
        with self.s.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            app=c.execute('SELECT * FROM applications WHERE job_key=?',(key,)).fetchone()
            require(app and app['attempt']==attempt and app['state'] in ('attempting','submission_unknown'),'duplicate','Only an unresolved matching attempt can be reconciled as not submitted')
            record={'job_key':key,'attempt':attempt,'package_hash':app['package_hash'],'outcome':'not_submitted','evidence':evidence,'source_reference':source_reference,'at':now()}
            self.s.put_in(c,'reconciliation',record)
            c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),'reconciled',canonical(record)))
            c.execute("UPDATE applications SET state='recovery_required',approval=NULL,attempt=NULL,receipt=NULL WHERE job_key=?",(key,))
        return {'state':'recovery_required','next':'Prepare a new package, obtain a fresh review and a new explicit approval reference before another attempt.'}

    def status(self):
        with self.s.connect() as c:
            heads=dict(c.execute('SELECT key,hash FROM heads'))
            apps=[dict(r) for r in c.execute('SELECT job_key,package_hash,state,attempt AS attempt_id,receipt FROM applications')]
        jobs=[]
        for key,h in heads.items():
            if key.startswith('job:'):
                job=self.s.get(h); k=key[4:]
                jobs.append({'job_key':k,'job_hash':h,'url':job['url'],'aliases':job['aliases'],'availability':job['availability'],'parsed':not any(r['id']=='unparsed' for r in job['requirements']),'pending_change':'pending_job:'+k in heads,'last_seen':self.s.get(heads['seen:'+k])['retrieved_at'] if 'seen:'+k in heads else job['retrieved_at']})
        return {'applications':apps,'jobs':jobs}

    @instrument('intake')
    def set_base(self,key,ph):
        app,pkg=self.current(key,ph)
        require(app['state'] in ('reviewed','approved','submitted_confirmed','submitted_user_reported'),'needs_human','Review the resume before promoting it as a reusable base')
        text=(self.s.root/'artifacts'/pkg['artifact_dir']/'extracted.txt').read_text()
        h=self.s.put('resume_base',{'package_hash':ph,'bank_hash':pkg['bank_hash'],'draft':pkg['draft'],'extracted_text':text},'resume_base')
        return {'base_hash':h,'package_hash':ph}

    def export_bank(self):
        p=self.s.get(self.s.head('profile'))
        lines=['# Portable knowledge bank','',p['name'],'']
        for c in p['claims']:
            lines += [f'## {c["id"]}: {c["title"]}',c['text'],f'Ownership: {c["ownership"]}. Status: {c["status"]}. Evidence: {c["source"]["kind"]}. Scope: {c.get("scope","global")}.', 'Limitations: '+'; '.join(c['limitations']), '']
        # Export current FAQ entries, including imported ones, with their reuse boundaries.
        # Private source references deliberately absent. This remains personal data.
        for answer in p['answers']:
            lines += [f'## Answer {answer["id"]}',answer['question'],answer['answer'],
                      f'Scope: {answer["scope"]}. Evidence: {answer["source"]["kind"]}.','']
        return '\n'.join(lines)
