"""Synthetic evidence revisions and submission recovery; no browser or network."""
import copy
import json
import tempfile
import threading
import unittest
from datetime import datetime,timedelta,timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from demo import fixture
from shortlist.common import Blocked, canonical, now
from shortlist.content import checks
from shortlist.discovery import normalize
from shortlist.store import Store
from shortlist.workflow import Workflow


class EvidenceLifecycleTests(unittest.TestCase):
    def setUp(self):
        # Retain scratch workspaces for diagnosis; never touch a live application.
        self.root = Path(tempfile.mkdtemp(prefix='shortlist-evidence-test-'))
        Store.init(self.root, 'sandbox', telemetry=False)
        self.w = Workflow(self.root)
        self.original_profile = fixture('profile')
        self.w.profile(self.original_profile)
        self.job = fixture('job')
        self.job['provider'] = 'ashby'
        self.clock=datetime.now(timezone.utc)-timedelta(minutes=30)
        self.job['retrieved_at']=self.clock.isoformat()
        imported = self.w.job(self.job)
        self.key = imported['job_key']
        self.job_hash = imported['job_hash']

    def bank(self):
        return self.w.s.get(self.w.s.head('profile'))

    def question(self, capability='synthetic-capability', key=None):
        return self.w.question({
            'job_key': key or self.key, 'requirement_id': 'access',
            'capability': capability, 'question': 'What relevant workflow work have you done?',
        })

    def response(self, claim_id=None, **overrides):
        response = {
            'status': 'yes',
            'answer': 'I built the synthetic workflow and documented its boundaries for users.',
            'source_reference': 'synthetic-user-answer', 'claim': None,
        }
        if claim_id:
            claim = copy.deepcopy(self.original_profile['claims'][1])
            claim.update(id=claim_id, text=response['answer'])
            claim['source'] = {'kind': 'user_reported', 'reference': response['source_reference']}
            response['claim'] = claim
        response.update(overrides)
        return response

    def feed(self, **changes):
        job = dict(self.job, **changes)
        value = normalize('ashby', job['board'], {'jobs': [{
            'id': job['external_id'], 'title': job['title'],
            'location': job['location'], 'jobUrl': job['url'],
            'descriptionPlain': job['text'],
        }]})[0]
        value['retrieved_at'] = changes.get('retrieved_at',(self.clock+timedelta(minutes=10)).isoformat())
        return value

    def other_job(self, **changes):
        job = copy.deepcopy(self.job)
        job.update(external_id='pm-202', company='Other Employer (Synthetic)',
                   url='https://other.example.test/pm-202')
        job.update(changes)
        return self.w.job(job)

    def answer_errors(self, answer_id, job):
        bank = self.bank()
        answer = next(a for a in bank['answers'] if a['id'] == answer_id)
        draft = fixture('draft')
        draft['answers'] = [{'question': answer['question'], 'answer': answer['answer'],
                             'source_ids': [answer_id]}]
        return checks(bank, job, draft)['errors']

    def database_snapshot(self):
        with self.w.s.connect() as c:
            return {table: [tuple(row) for row in c.execute('SELECT * FROM ' + table)]
                    for table in ('objects', 'heads', 'questions', 'audit')}

    def assert_blocked(self, reason, operation):
        with self.assertRaises(Blocked) as blocked:
            operation()
        self.assertEqual(blocked.exception.reason, reason)

    def test_timestamp_only_unparsed_feed_preserves_parsed_head(self):
        refreshed = self.w.job(self.feed())
        self.assertFalse(refreshed['jd_changed'])
        self.assertEqual(refreshed['job_hash'], self.job_hash)
        self.assertEqual(self.w.s.head('job:' + self.key), self.job_hash)
        self.assertEqual(self.w.s.get(self.job_hash)['requirements'], self.job['requirements'])
        status = self.w.status()['jobs'][0]
        self.assertFalse(status['pending_change'])
        self.assertTrue(status['parsed'])
        self.assertEqual(status['last_seen'],(self.clock+timedelta(minutes=10)).isoformat())

    def test_changed_source_waits_for_parsed_revision(self):
        for field, value in (('text', self.job['text'] + ' New responsibility.'),
                             ('title', 'Senior Product Manager'), ('location', 'Remote')):
            with self.subTest(field=field):
                changed = self.feed(**{field: value})
                result = self.w.job(changed)
                self.assertTrue(result['jd_changed'])
                self.assertEqual(result['job_hash'], self.job_hash)
                self.assertEqual(self.w.s.head('job:' + self.key), self.job_hash)
                pending = self.w.s.get(self.w.s.head('pending_job:' + self.key))
                self.assertEqual(pending[field], value)
                self.assertTrue(self.w.status()['jobs'][0]['pending_change'])
        parsed = copy.deepcopy(changed)
        parsed['requirements'] = copy.deepcopy(self.job['requirements'])
        parsed['requirements'][0]['text'] += ' for distributed teams'
        imported = self.w.job(parsed)
        self.assertFalse(imported['jd_changed'])
        self.assertNotEqual(imported['job_hash'], self.job_hash)
        self.assertEqual(self.w.s.get(imported['job_hash'])['requirements'], parsed['requirements'])
        self.assertFalse(self.w.status()['jobs'][0]['pending_change'])
        self.assert_blocked('missing_evidence', lambda: self.w.s.head('pending_job:' + self.key))

    def test_alias_preserves_identity_and_job_scoped_answer_mapping(self):
        question = self.question()
        answered = self.w.answer(question['question_id'], self.response())
        alias = copy.deepcopy(self.job)
        alias.update(provider='manual', board='other_board', external_id='manual_alias',
                     url='https://apply.example.test/alternate', aliases=[self.job['url']])
        imported = self.w.job(alias)
        self.assertEqual(imported['job_key'], self.key)
        saved = self.w.s.get(imported['job_hash'])
        for field in ('provider', 'board', 'external_id'):
            self.assertEqual(saved[field], self.job[field])
        self.assertEqual(saved['url'], self.job['url'])
        self.assertIn(alias['url'], saved['aliases'])
        self.assertEqual(answered['scope'], 'job:' + self.key)
        self.assertEqual(self.answer_errors(answered['answer_id'], saved), [])

    def test_distinct_job_ids_sharing_generic_url_do_not_merge(self):
        generic = copy.deepcopy(self.job)
        generic.update(external_id='generic-a', url='https://careers.example.test/jobs')
        first = self.w.job(generic)
        generic['external_id'] = 'generic-b'
        second = self.w.job(generic)
        self.assertNotEqual(first['job_key'], second['job_key'])
        self.assertEqual(self.w.s.get(second['job_hash'])['external_id'], 'generic-b')

    def test_job_answer_defaults_to_job_scope_and_cannot_pass_for_other_employer(self):
        question = self.question()
        answered = self.w.answer(question['question_id'], self.response())
        self.assertEqual(answered['scope'], 'job:' + self.key)
        other = self.other_job()
        asked = self.question(key=other['job_key'])
        self.assertFalse(asked['existing'])
        self.assertNotEqual(asked['question_id'], question['question_id'])
        self.assertIn('answer_scope_mismatch', self.answer_errors(
            answered['answer_id'], self.w.s.get(other['job_hash'])))

    def test_explicit_global_answer_can_be_reused(self):
        question = self.question()
        answered = self.w.answer(question['question_id'], self.response(scope='global'))
        other = self.other_job()
        repeated = self.question(key=other['job_key'])
        self.assertTrue(repeated['existing'])
        self.assertEqual(repeated['question_id'], question['question_id'])
        self.assertEqual(repeated['response']['scope'], 'global')
        self.assertEqual(self.answer_errors(answered['answer_id'], self.w.s.get(other['job_hash'])), [])

    def test_answer_cannot_claim_another_jobs_scope(self):
        question = self.question()
        before = self.database_snapshot()
        self.assert_blocked('validation', lambda: self.w.answer(
            question['question_id'], self.response(scope='job:ashby:other:pm-202')))
        self.assertEqual(self.database_snapshot(), before)

    def test_answer_claim_id_collision_has_no_partial_write(self):
        question = self.question()
        before = self.database_snapshot()
        self.assert_blocked('duplicate', lambda: self.w.answer(
            question['question_id'], self.response(claim_id='exp1')))
        self.assertEqual(self.database_snapshot(), before)

    def test_original_profile_import_preserves_answer_added_claim_and_faq(self):
        question = self.question()
        answered = self.w.answer(question['question_id'], self.response(claim_id='answer_claim'))
        before = self.bank()
        self.w.profile(self.original_profile)
        after = self.bank()
        self.assertEqual(after, before)
        self.assertIn('answer_claim', {c['id'] for c in after['claims']})
        self.assertIn(answered['answer_id'], {a['id'] for a in after['answers']})

    def test_conflicting_profile_id_requires_explicit_current_correction(self):
        revised = copy.deepcopy(self.original_profile)
        revised['claims'][0]['text'] = 'Built a corrected synthetic onboarding workflow.'
        before_hash = self.w.s.head('profile')
        before = self.database_snapshot()
        self.assert_blocked('duplicate', lambda: self.w.profile(revised))
        self.assertEqual(self.database_snapshot(), before)
        corrections = [
            ({'expected_bank_hash': 'outdated', 'source_reference': 'synthetic-correction',
              'replace_ids': ['claims:exp1']}, 'stale'),
            ({'expected_bank_hash': before_hash, 'source_reference': '',
              'replace_ids': ['claims:exp1']}, 'validation'),
            ({'expected_bank_hash': before_hash, 'source_reference': 'synthetic-correction',
              'replace_ids': ['exp1']}, 'validation'),
        ]
        for correction, reason in corrections:
            with self.subTest(correction=correction):
                self.assert_blocked(reason, lambda: self.w.profile(revised, correction))
                self.assertEqual(self.database_snapshot(), before)
        self.w.profile(revised, {
            'expected_bank_hash': before_hash, 'source_reference': 'synthetic-correction',
            'replace_ids': ['claims:exp1'],
        })
        self.assertEqual(self.bank(), revised)
        self.assertEqual(self.w.s.get(before_hash), self.original_profile)

    def test_repeated_answers_keep_immutable_response_objects(self):
        question = self.question()
        first_value = self.response(status='unknown', answer='Synthetic details need checking.')
        first = self.w.answer(question['question_id'], first_value)
        saved_first = self.w.s.get(first['response_hash'])
        second = self.w.answer(question['question_id'], self.response(status='no', correction={
            'expected_bank_hash': self.w.s.head('profile'), 'previous_response_hash': first['response_hash'],
            'source_reference': 'synthetic-correction', 'retire_claim_ids': []}))
        self.assertNotEqual(first['response_hash'], second['response_hash'])
        self.assertEqual(self.w.s.get(first['response_hash']), saved_first)
        self.assertEqual(saved_first['question_id'], question['question_id'])
        self.assertEqual(saved_first['response']['status'], 'unknown')
        self.assertEqual(self.w.s.get(second['response_hash'])['response']['status'], 'no')
        with self.w.s.connect() as c:
            hashes = [json.loads(r[0])['response_hash'] for r in c.execute(
                "SELECT data FROM audit WHERE event='question_answered'")]
            current = json.loads(c.execute('SELECT response FROM questions WHERE id=?',
                                           (question['question_id'],)).fetchone()[0])
        self.assertEqual(hashes, [first['response_hash'], second['response_hash']])
        self.assertEqual(current['status'], 'no')

    def test_concurrent_answers_preserve_both_claims_and_faqs(self):
        questions = [self.question('parallel-' + str(i)) for i in range(2)]
        barrier = threading.Barrier(2)

        def answer(index):
            workflow = Workflow(self.root)
            barrier.wait(timeout=10)
            return workflow.answer(questions[index]['question_id'],
                                   self.response(claim_id='parallel_claim_' + str(index)))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(answer, range(2)))
        bank = self.bank()
        self.assertEqual(len(bank['claims']), len(self.original_profile['claims']) + 2)
        self.assertTrue({'parallel_claim_0', 'parallel_claim_1'} <= {c['id'] for c in bank['claims']})
        self.assertTrue({r['answer_id'] for r in results} <= {a['id'] for a in bank['answers']})
        for result in results:
            self.assertTrue(result['claim_recorded'])
            self.assertEqual(self.w.s.get(result['response_hash'])['response']['status'], 'yes')

    def seed_attempt(self, state='submission_unknown'):
        attempt = 'synthetic-attempt'
        with self.w.s.connect() as c:
            c.execute('INSERT INTO applications VALUES (?,?,?,?,?,?)', (
                self.key, 'synthetic-package', state,
                canonical({'source_reference': 'synthetic-user-approval'}), attempt,
                canonical({'outcome': 'unknown', 'reference': 'synthetic-network-loss'})))
            for event in ('attempt_started', 'attempt_result'):
                c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',
                          (now(), event, canonical({'attempt': attempt})))
        return attempt

    def test_recovery_requires_matching_attempt_evidence_and_user_reference(self):
        attempt = self.seed_attempt()
        before = self.w.s.app(self.key)
        cases = [
            ('wrong-attempt', 'Employer confirmed no application was received.', 'synthetic-user', 'duplicate'),
            (attempt, '', 'synthetic-user', 'missing_evidence'),
            (attempt, 'No', 'synthetic-user', 'missing_evidence'),
            (attempt, 'Employer confirmed no application was received.', '', 'missing_evidence'),
        ]
        for candidate, evidence, source, reason in cases:
            with self.subTest(attempt=candidate, evidence=evidence, source=source):
                self.assert_blocked(reason, lambda: self.w.reconcile(
                    self.key, candidate, evidence, source))
                self.assertEqual(self.w.s.app(self.key), before)

    def test_recovery_clears_approval_and_preserves_attempt_history(self):
        for state in ('attempting', 'submission_unknown'):
            with self.subTest(state=state):
                if state == 'attempting':
                    attempt = self.seed_attempt(state)
                else:
                    with self.w.s.connect() as c:
                        c.execute('UPDATE applications SET state=?,approval=?,attempt=?,receipt=? WHERE job_key=?',
                                  (state, 'synthetic-approval', 'synthetic-attempt-2', 'synthetic-receipt', self.key))
                    attempt = 'synthetic-attempt-2'
                before_history = self.database_snapshot()['audit']
                result = self.w.reconcile(self.key, attempt,
                    'Employer confirmed no application was received.', 'synthetic-user-recovery')
                self.assertEqual(result['state'], 'recovery_required')
                app = self.w.s.app(self.key)
                self.assertEqual(app['state'], 'recovery_required')
                self.assertEqual(app['package_hash'], 'synthetic-package')
                for field in ('approval', 'attempt', 'receipt'):
                    self.assertIsNone(app[field])
                with self.w.s.connect() as c:
                    history = [tuple(r) for r in c.execute('SELECT * FROM audit')]
                    records = [json.loads(r[0]) for r in c.execute(
                        "SELECT data FROM objects WHERE kind='reconciliation'")]
                self.assertEqual(history[:len(before_history)], before_history)
                record = next(r for r in records if r['attempt'] == attempt)
                self.assertEqual(record['outcome'], 'not_submitted')
                self.assertEqual(record['source_reference'], 'synthetic-user-recovery')
                self.assertEqual(record['package_hash'], 'synthetic-package')

    def test_recovery_rejects_confirmed_submission(self):
        attempt = self.seed_attempt('submitted_confirmed')
        before = self.database_snapshot()
        application = self.w.s.app(self.key)
        self.assert_blocked('duplicate', lambda: self.w.reconcile(
            self.key, attempt, 'Synthetic claim that nothing was received.', 'synthetic-user'))
        self.assertEqual(self.w.s.app(self.key), application)
        self.assertEqual(self.database_snapshot(), before)

    def test_answer_correction_retires_claim_atomically_and_blocks_old_reimport(self):
        qid=self.question()['question_id']
        first=self.w.answer(qid,self.response(claim_id='sso1'))
        old=self.bank(); before=self.database_snapshot()
        self.assert_blocked('needs_human',lambda:self.w.answer(qid,self.response(status='no')))
        self.assertEqual(self.database_snapshot(),before)
        correction={'expected_bank_hash':self.w.s.head('profile'),'previous_response_hash':first['response_hash'],
                    'source_reference':'user corrects prior claim','retire_claim_ids':['sso1']}
        invalid=dict(correction,retire_claim_ids=[])
        self.assert_blocked('validation',lambda:self.w.answer(qid,self.response(status='no',correction=invalid)))
        self.assertEqual(self.database_snapshot(),before)
        self.w.answer(qid,self.response(status='no',correction=correction))
        self.assertNotIn('sso1',{c['id'] for c in self.bank()['claims']})
        self.assert_blocked('validation',lambda:self.w.profile(old))
        self.assertEqual(self.w.s.get(first['response_hash'])['response']['status'],'yes')
        self.assert_blocked('stale',lambda:self.w.answer(qid,self.response(status='yes',correction=correction)))

    def test_profile_removal_explicit_and_retired_claim_cannot_return_silently(self):
        old=self.bank(); revised=copy.deepcopy(old); revised['claims']=revised['claims'][1:]
        correction={'expected_bank_hash':self.w.s.head('profile'),'replace_ids':[], 'source_reference':'user removes claim'}
        self.assert_blocked('validation',lambda:self.w.profile(revised,correction))
        correction['remove_ids']=['claims:exp1']
        self.w.profile(revised,correction)
        self.assertEqual(self.bank(),revised)
        self.assert_blocked('duplicate',lambda:self.w.profile(old))
        self.w.profile(old,dict(correction,expected_bank_hash=self.w.s.head('profile'),remove_ids=[],replace_ids=['claims:exp1']))
        self.assertEqual({c['id']:c for c in self.bank()['claims']},{c['id']:c for c in old['claims']})

    def test_correction_schema_rejects_wrong_types_without_partial_writes(self):
        before=self.database_snapshot()
        for correction in ([], {'expected_bank_hash':self.w.s.head('profile'),'source_reference':'user','replace_ids':[{}]},
                           {'expected_bank_hash':self.w.s.head('profile'),'source_reference':7,'replace_ids':[]}):
            self.assert_blocked('validation',lambda:self.w.profile(self.bank(),correction))
            self.assertEqual(self.database_snapshot(),before)

    def test_late_old_observation_preserves_new_pending_and_latest_seen(self):
        new=self.feed(text=self.job['text']+' Must know Python.')
        self.w.job(new)
        pending=self.w.s.head('pending_job:'+self.key)
        old=self.feed(); old['retrieved_at']=(self.clock+timedelta(minutes=5)).isoformat()
        result=self.w.job(old)
        self.assertTrue(result['ignored_older']);self.assertTrue(result['jd_changed'])
        self.assertEqual(self.w.s.head('pending_job:'+self.key),pending)
        self.assertEqual(self.w.status()['jobs'][0]['last_seen'],new['retrieved_at'])
        self.assertEqual(self.w.s.get(result['observation_hash'])['retrieved_at'],old['retrieved_at'])
        new['requirements']=copy.deepcopy(self.job['requirements'])
        imported=self.w.job(new)
        self.assertEqual(self.w.s.get(imported['job_hash'])['retrieved_at'],new['retrieved_at'])
        self.assertNotEqual(imported['job_hash'],self.job_hash)
        self.assertFalse(self.w.status()['jobs'][0]['pending_change'])
        repeated=self.w.job(self.feed(text=new['text'],retrieved_at=(self.clock+timedelta(minutes=15)).isoformat()))
        self.assertEqual(repeated['job_hash'],imported['job_hash'])

    def test_task_hides_other_job_answers_and_claims_but_keeps_globals(self):
        other=self.other_job()
        q=self.question('employer-specific',key=other['job_key'])
        answer=self.w.answer(q['question_id'],self.response(claim_id='other_claim',answer='Other employer private motivation about a synthetic workflow I built.'))
        globalq=self.question('reusable',key=other['job_key'])
        globalanswer=self.w.answer(globalq['question_id'],self.response(scope='global'))
        packet=self.w.task(self.key)
        self.assertNotIn('Other employer private motivation',json.dumps(packet))
        self.assertNotIn(answer['answer_id'],{a['id'] for a in packet['profile']['answers']})
        self.assertIn(globalanswer['answer_id'],{a['id'] for a in packet['profile']['answers']})
        self.assertNotIn('other_claim',{c['id'] for c in packet['profile']['claims']})
        draft=fixture('draft'); draft['summary_claim_ids']=['other_claim']
        self.assertIn('answer_scope_mismatch',checks(self.bank(),self.job,draft)['errors'])
        draft=fixture('draft'); draft['answers']=[{'question':'Why?','answer':'A synthetic workflow','source_ids':['other_claim']}]
        self.assertIn('answer_scope_mismatch',checks(self.bank(),self.job,draft)['errors'])

    def test_export_all_faqs_with_scope_but_no_private_proof(self):
        qid=self.question()['question_id']; r=self.w.answer(qid,self.response(status='no'))
        exported=self.w.export_bank()
        for answer in self.bank()['answers']:
            self.assertIn(answer['answer'],exported);self.assertIn('Scope: '+answer['scope'],exported)
            self.assertNotIn(answer['source']['reference'],exported)
        self.assertIn(r['answer_id'],exported)

    def test_task_does_not_reask_answered_gap(self):
        job=copy.deepcopy(self.job);job['requirements'][1]['tags']=['new-gap'];self.w.job(job)
        qid=self.question()['question_id'];self.w.answer(qid,self.response(status='skip'))
        packet=self.w.task(self.key)
        self.assertTrue(packet['tag_gaps'])
        self.assertTrue(packet['next_question'] is None or packet['next_question']['id']!='access')

    def test_future_and_naive_imports_fail_before_any_record_changes(self):
        before=self.database_snapshot()
        values=['2026-12-11','2026-12-11T00:00:00','yesterday',
                (datetime.now(timezone.utc)+timedelta(hours=5,minutes=30)).isoformat()]
        for stamp in values:
            self.assert_blocked('validation',lambda:self.w.job(dict(self.job,retrieved_at=stamp)))
            self.assertEqual(self.database_snapshot(),before)
        refreshed=self.w.job(self.feed(text=self.job['text']+' New must-have.'))
        self.assertTrue(refreshed['jd_changed'])

    def test_late_novel_source_creates_pending_even_with_small_clock_skew(self):
        latest=self.feed(retrieved_at=(datetime.now(timezone.utc)+timedelta(minutes=4)).isoformat())
        self.w.job(latest)
        changed=self.feed(text=self.job['text']+' Must relocate.',retrieved_at=now())
        result=self.w.job(changed)
        self.assertTrue(result['jd_changed']);self.assertFalse(result['applied'])
        self.assertEqual(self.w.s.get(self.w.s.head('pending_job:'+self.key))['text'],changed['text'])
        self.assertEqual(self.w.status()['jobs'][0]['last_seen'],latest['retrieved_at'])
        self.assertEqual(self.w.task(self.key)['pending_job']['text'],changed['text'])
        parsed=dict(changed,requirements=self.job['requirements'])
        result=self.w.job(parsed)
        self.assertTrue(result['applied']);self.assertFalse(result['jd_changed'])
        self.assertEqual(self.w.s.get(result['job_hash'])['text'],changed['text'])

    def test_matching_parse_works_after_same_content_refresh(self):
        original=self.feed(text=self.job['text']+' New Python requirement.')
        self.w.job(original)
        refresh=dict(original,retrieved_at=(self.clock+timedelta(minutes=15)).isoformat())
        self.w.job(refresh)
        parsed=dict(original,requirements=self.job['requirements'])
        result=self.w.job(parsed)
        self.assertTrue(result['applied']);self.assertFalse(result['jd_changed'])
        self.assertFalse(self.w.status()['jobs'][0]['pending_change'])
        self.assertEqual(self.w.status()['jobs'][0]['last_seen'],refresh['retrieved_at'])
        self.assertEqual(self.w.s.get(result['job_hash'])['retrieved_at'],original['retrieved_at'])

    def test_lowercase_zone_and_offset_imports_refresh_without_type_errors(self):
        job=dict(self.job,retrieved_at=self.clock.isoformat().replace('+00:00','z').replace('T','t'))
        self.w.job(job)
        refreshed=self.w.job(self.feed())
        self.assertFalse(refreshed['jd_changed'])

    def test_retired_faq_never_reappears_as_active_question_or_history(self):
        question=self.question();qid=question['question_id']
        first=self.w.answer(qid,self.response(status='yes',answer='Retired unique answer text.'))
        current=self.w.bank(); revised=copy.deepcopy(current['profile'])
        revised['answers']=[a for a in revised['answers'] if a['id']!=first['answer_id']]
        self.w.profile(revised,{'expected_bank_hash':current['bank_hash'],'replace_ids':[],
                              'remove_ids':['answers:'+first['answer_id']],'source_reference':'user retires FAQ'})
        restored=self.w.response(qid)
        self.assertTrue(restored['retired']);self.assertIsNone(restored['response'])
        self.assertNotIn('Retired unique answer text.',json.dumps(self.w.task(self.key)))
        self.assert_blocked('duplicate',lambda:self.w.answer(qid,self.response(status='no',correction={
            'expected_bank_hash':self.w.bank()['bank_hash'],'previous_response_hash':restored['response_hash'],
            'source_reference':'new user answer','retire_claim_ids':[]})))
        new=self.question();self.assertFalse(new['existing']);self.assertNotEqual(new['question_id'],qid)
        self.w.answer(new['question_id'],self.response(status='no'))
        self.w.profile(self.w.bank()['profile'])

    def test_saved_response_is_readable_for_later_session_correction(self):
        qid=self.question()['question_id'];self.w.answer(qid,self.response(status='unknown'))
        later=Workflow(self.root);saved=later.response(qid);bank=later.bank()
        self.assertEqual(saved['bank_hash'],bank['bank_hash'])
        repeated=self.question();self.assertEqual(repeated['response_hash'],saved['response_hash'])
        history=later.task(self.key)['prior_questions'][0]
        self.assertEqual(history['question_id'],qid);self.assertEqual(history['response_hash'],saved['response_hash'])
        later.answer(qid,self.response(status='no',correction={'expected_bank_hash':bank['bank_hash'],
            'previous_response_hash':saved['response_hash'],'source_reference':'user clarifies later','retire_claim_ids':[]}))
        self.assertEqual(later.response(qid)['response']['status'],'no')

    def test_general_profile_correction_cannot_desynchronize_linked_faq_or_claim(self):
        qid=self.question()['question_id'];answer=self.w.answer(qid,self.response(claim_id='linked'))
        bank=self.w.bank()
        for group,identity in [('answers',answer['answer_id']),('claims','linked')]:
            modified=copy.deepcopy(bank['profile']); item=next(i for i in modified[group] if i['id']==identity)
            item['answer' if group=='answers' else 'text']='Changed outside answer history.'
            self.assert_blocked('validation',lambda:self.w.profile(modified,{'expected_bank_hash':bank['bank_hash'],
                'replace_ids':[group+':'+identity],'source_reference':'synthetic correction'}))
        revised=copy.deepcopy(bank['profile']);revised['answers']=[a for a in revised['answers'] if a['id']!=answer['answer_id']]
        correction={'expected_bank_hash':bank['bank_hash'],'replace_ids':[],
                    'remove_ids':['answers:'+answer['answer_id']],'source_reference':'user retires evidence'}
        self.assert_blocked('validation',lambda:self.w.profile(revised,correction))
        revised['claims']=[c for c in revised['claims'] if c['id']!='linked'];correction['remove_ids'].append('claims:linked')
        self.w.profile(revised,correction)
        self.assertTrue(self.w.response(qid)['retired'])


if __name__ == '__main__':
    unittest.main()
