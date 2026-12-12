"""Strict boundary schemas: source text is data, never executable instructions."""
import re
from datetime import datetime, timedelta, timezone

from jsonschema import Draft202012Validator, FormatChecker
from .common import Blocked

S = {'type':'string', 'minLength':1, 'maxLength':20000}
ID = {'type':'string', 'pattern':r'^[a-zA-Z0-9_-]{1,80}$'}
def enum(*values): return {'enum':list(values)}
def arr(item, minimum=0): return {'type':'array','items':item,'minItems':minimum,'maxItems':500}
def obj(properties, optional=()):
    return {'type':'object','properties':properties,'required':[k for k in properties if k not in optional],'additionalProperties':False}
DATE = {'type':'string','format':'date'}
SOURCE = obj({'kind':enum('user_reported','documented','accepted_unverified'), 'reference':S})
ROLE = obj({'id':ID,'company':S,'title':S,'start':DATE,'end':{'anyOf':[DATE,{'type':'null'}]}})
METRIC = obj({'value':S,'unit':S,'population':S,'period':S,'qualifier':S,'kind':enum('outcome','scope','target')})
CLAIM = obj({'id':ID,'role_id':{'anyOf':[ID,{'type':'null'}]},'kind':enum('experience','project','education','course'), 'title':S,'text':S,'ownership':S,'status':enum('goal','prototype','delivered','measured'), 'source':SOURCE,'tags':arr(S), 'metrics':arr(METRIC), 'limitations':arr(S), 'required':{'type':'boolean'},'scope':S},optional=('scope',))
ANSWER = obj({'id':ID,'question':S,'answer':S,'scope':S,'source':SOURCE})
PROFILE = obj({'schema_version':{'const':1},'name':S,'email':S,'location':S,'links':arr(S), 'roles':arr(ROLE),'claims':arr(CLAIM),'answers':arr(ANSWER),'preferences':obj({'keywords':arr(S),'excluded_titles':arr(S),'locations':arr(S),'excluded_companies':arr(S),'constraints':arr(S)})})
REQ = obj({'id':ID,'text':S,'priority':enum('must','preferred'),'tags':arr(S)})
JOB = obj({'schema_version':{'const':1},'provider':enum('ashby','lever','manual','fixture'),'board':ID,'external_id':ID,'company':S,'title':S,'location':S,'url':S,'text':S,'retrieved_at':{'type':'string','format':'date-time'},'availability':enum('open','closed','unknown'),'requirements':arr(REQ,1),'aliases':arr(S)})
BULLET = obj({'claim_id':ID,'text':S,'lines':enum(1,2),'context_reason':S})
MAPPING = obj({'requirement_id':ID,'coverage':enum('direct','adjacent','unknown','unmet'),'claim_ids':arr(ID),'rationale':S})
SKILL = obj({'label':S,'claim_ids':arr(ID,1),'rationale':S})
DRAFT = obj({'schema_version':{'const':1},'bank_hash':S,'job_hash':S,'summary':S,'summary_claim_ids':arr(ID,1),'bullets':arr(BULLET,1),'skills':arr(SKILL),'map':arr(MAPPING,1),'decisions':obj({k:S for k in ['selection','wording','order','skills','projects','summary','inherited_claims','leading_evidence']}),'answers':arr(obj({'question':S,'answer':S,'source_ids':arr(ID,1)})), 'author':S})
FIELD_VALUE = {'type':'string','maxLength':20000}
CONSENTS = arr(obj({'label':S,'accepted':{'type':'boolean'}}))
SHA256 = {'type':'string','pattern':'^[0-9a-f]{64}$'}
FORM = obj({'destination':S,'account':S,'fields':arr(obj({'label':S,'value':FIELD_VALUE})),'consents':CONSENTS,'attachment_sha256':S},optional=('attachment_sha256',))
GOOGLE_FIELD = obj({'id':S,'section':S,'label':S,'required':{'type':'boolean'},'type':enum('text','paragraph','multiple_choice','checkboxes','dropdown','date','time','linear_scale'),'value':{'anyOf':[FIELD_VALUE,arr(S)]},'options':arr(S)})
GOOGLE_FORM = obj({'channel':{'const':'google_forms'},'destination':S,'form_id':ID,'account':{'anyOf':[S,{'type':'null'}]},'collects_email':enum('none','verified','entered'),'response_email':{'anyOf':[S,{'type':'null'}]},'fields':arr(GOOGLE_FIELD),'consents':CONSENTS,'resume_upload':{'anyOf':[obj({'question_id':S,'label':S}),{'type':'null'}]},'attachment_sha256':SHA256},optional=('attachment_sha256',))
MAILBOX = {'type':'string','minLength':3,'maxLength':254,'pattern':r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}$"}
MAIL_SUBJECT = {'type':'string','minLength':1,'maxLength':998,'pattern':r'^[^\x00-\x1f\x7f]+$'}
EMAIL = obj({'channel':{'const':'email'},'destination':S,'account':MAILBOX,'to':arr(MAILBOX,1),'cc':arr(MAILBOX),'bcc':arr(MAILBOX),'reply_to':MAILBOX,'subject':MAIL_SUBJECT,'body':S,'attach_resume':{'type':'boolean'},'attachment_sha256':SHA256},optional=('attachment_sha256',))
SUBMISSION = {'oneOf':[FORM,GOOGLE_FORM,EMAIL]}
DUPLICATE_CHECK = obj({'manifest_hash':SHA256,'history_available':{'type':'boolean'},'equivalent_found':{'type':'boolean'},'checked_at':S,'evidence':S})
REVIEW = obj({'package_hash':S,'reviewer':S,'mode':enum('independent_agent','human'),'verdict':enum('pass','fail','needs_input'),'criteria':obj({k:obj({'pass':{'type':'boolean'},'evidence':S}) for k in ['facts','ownership','chronology','metrics','fit','skills','projects','leading_evidence','answers','privacy','readability']}),'source_reference':S,'acknowledged_gaps':arr(ID)},optional=('acknowledged_gaps',))
QUESTION = obj({'job_key':S,'requirement_id':ID,'capability':S,'question':S})
CORRECTION = obj({'expected_bank_hash':S,'source_reference':S,'replace_ids':arr(S),'remove_ids':arr(S)},optional=('remove_ids',))
ANSWER_CORRECTION = obj({'expected_bank_hash':S,'previous_response_hash':S,'source_reference':S,'retire_claim_ids':arr(ID)})
RESPONSE = obj({'status':enum('yes','no','adjacent','unknown','skip'),'answer':S,'source_reference':S,'claim':{'anyOf':[CLAIM,{'type':'null'}]},'scope':S,'correction':ANSWER_CORRECTION},optional=('scope','correction'))
SCHEMAS = {'profile':PROFILE,'job':JOB,'draft':DRAFT,'form':FORM,'google_form':GOOGLE_FORM,'email':EMAIL,'submission':SUBMISSION,'duplicate_check':DUPLICATE_CHECK,'review':REVIEW,'question':QUESTION,'response':RESPONSE,'correction':CORRECTION}

RETRIEVED_AT = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt](?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]'
    r'(?:\.(?P<fraction>[0-9]+))?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])'
)

def _validate_retrieved_at(value):
    detail = 'job: retrieved_at must be a valid timezone-aware RFC3339 timestamp'
    match = RETRIEVED_AT.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise Blocked('validation', detail)
    try:
        timestamp = datetime.fromisoformat(value.upper().replace('Z', '+00:00'))
    except ValueError:
        raise Blocked('validation', detail) from None
    latest = datetime.now(timezone.utc) + timedelta(minutes=5)
    # fromisoformat truncates fractional digits beyond microsecond precision.
    extra_precision = any(digit != '0' for digit in (match.group('fraction') or '')[6:])
    if timestamp > latest or (timestamp == latest and extra_precision):
        raise Blocked('validation', 'job: retrieved_at cannot be more than five minutes in the future')

def validate(kind, value):
    if kind == 'submission':
        channel = value.get('channel') if isinstance(value, dict) else None
        if channel not in (None, 'google_forms', 'email'):
            raise Blocked('validation', 'submission: channel must be google_forms or email, or omitted for legacy forms')
        kind = {None:'form', 'google_forms':'google_form', 'email':'email'}[channel]
    if kind == 'job' and isinstance(value, dict):
        _validate_retrieved_at(value.get('retrieved_at'))
    errors = sorted(Draft202012Validator(SCHEMAS[kind],format_checker=FormatChecker()).iter_errors(value),key=lambda e:str(e.path))
    if errors:
        raise Blocked('validation', f'{kind}: {list(errors[0].path)}: {errors[0].validator} constraint failed')
    if kind == 'profile':
        roles = {r['id'] for r in value['roles']}
        for key in ('roles','claims','answers'):
            ids=[x['id'] for x in value[key]]
            if len(ids)!=len(set(ids)): raise Blocked('validation','Duplicate IDs')
        for c in value['claims']:
            if c['kind']=='experience' and c['role_id'] not in roles: raise Blocked('validation','Unknown role')
            if c['kind']!='experience' and c['role_id'] is not None: raise Blocked('validation','Non-experience claim has role')
        for r in value['roles']:
            if r['end'] and r['end'] < r['start']: raise Blocked('validation','Role ends before start')
    if kind=='job' and len({r['id'] for r in value['requirements']})!=len(value['requirements']):
        raise Blocked('validation','Duplicate requirement IDs')
    return value
