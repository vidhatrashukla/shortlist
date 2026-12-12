"""Provider-neutral manifests and unsent email artifacts. No network or credentials."""
import json
import re
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from email.parser import BytesParser
from urllib.parse import urlsplit

from .common import Blocked, digest, require
from .discovery import canonical_url
from .models import MAILBOX, validate


def channel(manifest):
    return manifest.get('channel', 'web_form')


def attaches_resume(manifest):
    kind = channel(manifest)
    if kind == 'email':
        return manifest['attach_resume']
    if kind == 'google_forms':
        return manifest['resume_upload'] is not None
    return True


def answer_text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def validate_manifest(manifest, profile, job, draft):
    validate('submission', manifest)
    require(canonical_url(manifest['destination']) in {job['url'], *job['aliases']},
            'validation', 'Destination is not a saved application URL')
    kind = channel(manifest)
    known = {profile['name'], profile['email'], profile['location'], *profile['links']}
    sourced = {(a['question'], a['answer']) for a in draft['answers']}
    if kind == 'email':
        require(manifest['account'] == profile['email'] and manifest['reply_to'] == profile['email'],
                'validation', 'Sender and reply-to must match this person workspace')
        validate_email_encoding(manifest)
        recipients = manifest['to'] + manifest['cc'] + manifest['bcc']
        require(all(re.fullmatch(MAILBOX['pattern'], x) for x in [manifest['account'],manifest['reply_to'],*recipients]),
                'validation', 'Use plain mailbox addresses without whitespace or header controls')
        require(not any(ord(x) < 32 or ord(x) == 127 for x in manifest['subject']) and '\r' not in manifest['body'],
                'validation', 'Subject cannot contain control characters; use LF line endings in the body')
        require(len(recipients) <= 10 and len(set(x.casefold() for x in recipients)) == len(recipients),
                'validation', 'Use distinct recipients for one application, at most ten')
        # Only addresses explicitly present in the saved posting, plus a self-copy.
        pattern = MAILBOX['pattern'][1:-1]
        scope = f"job:{job['provider']}:{job['board']}:{job['external_id']}"
        contacts = [a['answer'] for a in profile['answers'] if a['scope'] == scope
                    and a['question'] == 'Application email recipients'
                    and a['source']['kind'] in ('user_reported','documented')]
        listed = {x.casefold() for x in re.findall(pattern, '\n'.join([job['text'],*contacts]))} | {profile['email'].casefold()}
        require(all(x.casefold() in listed for x in recipients), 'missing_evidence',
                'Recipients need saved job text or a confirmed job-specific contact answer; self-copy is allowed')
        require(('Email subject', manifest['subject']) in sourced and ('Email body', manifest['body']) in sourced,
                'missing_evidence', 'Email subject and body need exact sourced draft answers')
    else:
        if kind == 'google_forms':
            url = urlsplit(manifest['destination'])
            match = re.fullmatch(r'/forms/(?:u/[0-9]+/)?d/(?:e/)?([A-Za-z0-9_-]+)/viewform/?', url.path)
            require(url.scheme == 'https' and url.netloc == 'docs.google.com' and match is not None
                    and match.group(1) == manifest['form_id'], 'validation',
                    'Use the resolved Google viewform URL and its exact form ID')
            require(manifest['account'] in (None, profile['email']), 'validation', 'Wrong Google account')
            if manifest['collects_email'] == 'none':
                require(manifest['response_email'] is None, 'validation', 'No collected email expected')
            else:
                require(manifest['response_email'] == profile['email'], 'validation', 'Collected email differs')
            if manifest['collects_email'] == 'verified' or manifest['resume_upload'] is not None:
                require(manifest['account'] == profile['email'], 'validation', 'Verified email/uploads need the correct signed-in account')
            ids = [field['id'] for field in manifest['fields']]
            if manifest['resume_upload'] is not None:
                ids.append(manifest['resume_upload']['question_id'])
            require(len(ids) == len(set(ids)), 'validation', 'Duplicate Google question IDs')
            for field in manifest['fields']:
                value, options = field['value'], field['options']
                require(not field['required'] or bool(value.strip() if isinstance(value, str) else value), 'missing_evidence', 'Required Google question is unanswered')
                require(isinstance(value, list) == (field['type'] == 'checkboxes'), 'validation', 'Question value has wrong shape')
                if isinstance(value, list):
                    require(len(value) == len(set(value)) and value == [option for option in options if option in value], 'validation', 'Invalid checkbox choices')
                elif field['type'] in ('multiple_choice', 'dropdown', 'linear_scale'):
                    require(not value or value in options, 'validation', 'Choice is absent from observed options')
        else:
            require(manifest['account'] == profile['email'], 'validation', 'Account must match this person workspace')
            require(len({f['label'] for f in manifest['fields']}) == len(manifest['fields']), 'validation', 'Duplicate form labels')
        if kind == 'google_forms':
            require(len({c['label'] for c in manifest['consents']}) == len(manifest['consents']), 'validation', 'Duplicate consent labels')
        for field in manifest['fields']:
            value = answer_text(field['value'])
            # Empty answers remain explicit; non-contact answers must be sourced.
            require(not field['value'] or value in known or (field['label'], value) in sourced,
                    'missing_evidence', 'Every non-contact form answer needs a sourced draft answer')
    require('attachment_sha256' not in manifest or attaches_resume(manifest),
            'validation', 'Unexpected resume attachment')


def with_attachment(manifest, pdf_hash):
    result = dict(manifest)
    if attaches_resume(result):
        result['attachment_sha256'] = pdf_hash
    return result


def email_message(manifest):
    message = EmailMessage(policy=SMTP)
    for header, key in [('From', 'account'), ('Reply-To', 'reply_to'), ('Subject', 'subject')]:
        message[header] = manifest[key]
    for header, key in [('To', 'to'), ('Cc', 'cc'), ('Bcc', 'bcc')]:
        if manifest[key]:
            message[header] = ', '.join(manifest[key])
    message.set_content(manifest['body'])
    return message


def validate_email_encoding(manifest):
    try:
        manifest['body'].encode('utf-8')
        subject = manifest['subject']
        require(subject == subject.strip() and len(subject.splitlines()) == 1,
                'validation', 'Email subject cannot have edge whitespace or line separators')
        message = email_message(manifest)
        parsed = BytesParser(policy=SMTP).parsebytes(message.as_bytes())
        require(str(parsed['Subject']) == subject, 'validation', 'Email subject changes under MIME folding; shorten or rephrase it')
    except Blocked:
        raise
    except (UnicodeError, ValueError):
        require(False, 'validation', 'Email text cannot be represented safely; use plain Unicode text and a single-line subject')


def write_email(manifest, directory):
    message = email_message(manifest)
    if manifest['attach_resume']:
        message.add_attachment((directory / 'resume.pdf').read_bytes(), maintype='application',
                               subtype='pdf', filename='resume.pdf')
    (directory / 'email.eml').write_bytes(message.as_bytes())


def recent(value):
    try:
        at = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return at.tzinfo is not None and timedelta(0) <= datetime.now(timezone.utc) - at < timedelta(minutes=15)
    except (ValueError, TypeError, AttributeError):
        return False


def validate_duplicate_check(manifest, evidence):
    validate('duplicate_check', evidence)
    require(evidence['manifest_hash'] == digest(manifest), 'stale', 'History check belongs to another email')
    require(evidence['history_available'] and bool(evidence['evidence'].strip()), 'missing_evidence',
            'Read Sent mail and the relevant recipient thread immediately before sending')
    require(not evidence['equivalent_found'], 'duplicate', 'An equivalent application email already exists')
    require(recent(evidence['checked_at']), 'stale', 'Email history check must be recent')


def email_fingerprint(manifest):
    # Destination/source URL is not part of message identity.
    return digest({'account':manifest['account'].casefold(),
                   'recipients':sorted(x.casefold() for key in ('to', 'cc', 'bcc') for x in manifest[key]),
                   'subject':manifest['subject'], 'body':manifest['body'],
                   'attachment':manifest.get('attachment_sha256')})


def handoff(package, package_hash, root, state):
    manifest = package['form']
    kind = channel(manifest)
    directory = root / 'artifacts' / package['artifact_dir']
    actions = (['Read Sent mail and the recipient thread; check semantic duplicates.',
                'Create or open one unsent draft in the approved account.',
                'Read back every recipient, subject, body and actual attachment; do not send yet.']
               if kind == 'email' else
               ['Open the saved form in the authorized account.',
                'Fill visible questions by section and ID/label; traverse conditional pages.',
                'Read back all answers, email collection, consents and actual uploads; do not submit yet.'])
    return {'package_hash':package_hash, 'state':state, 'channel':kind,
            'expected_submission':manifest, 'manifest_hash':digest(manifest),
            'artifacts':{name:{'path':str(directory/name), 'sha256':h} for name,h in package['files'].items()
                         if name in ('email.eml','form.json') or (name == 'resume.pdf' and attaches_resume(manifest))},
            'steps':actions, 'external_action_authorized':False,
            'next':'Use an actual fresh observation with begin after exact per-application approval. Only its attempt ID permits one external action.'}
