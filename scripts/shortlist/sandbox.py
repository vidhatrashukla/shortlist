"""Synthetic browser submission. All requests are intercepted; none reaches a network."""
import html
import json
from playwright.sync_api import sync_playwright
from .common import now, require

FILE_HASH = """async () => {const file=document.querySelector('[type=file]').files[0];
const hash=await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
return [...new Uint8Array(hash)].map(b=>b.toString(16).padStart(2,'0')).join('');}"""

def submit_fixture(workflow,key,lose_receipt=False,file_override=None,probe_external=False):
    s=workflow.s
    require(s.config('mode')=='sandbox','unsupported','Fixture executor requires a sandbox workspace')
    app,pkg=workflow.current(key)
    if pkg['form'].get('channel')=='email': return submit_email_fixture(workflow,key,lose_receipt)
    if pkg['form'].get('channel')=='google_forms': return submit_google_fixture(workflow,key,lose_receipt)
    form=pkg['form']
    require('channel' not in form,'unsupported','This browser fixture only executes the legacy web form; use channel-specific synthetic tests')
    destination=form['destination']; accepted=[]; blocked=[]
    fields=''.join(f'<label>{html.escape(f["label"])}<input id="f{i}"></label>' for i,f in enumerate(form['fields']))
    consents=''.join(f'<label>{html.escape(c["label"])}<input type="checkbox" id="c{i}"></label>' for i,c in enumerate(form['consents']))
    page_html=f'''<html><body><p id="account">{html.escape(form['account'])}</p><form>{fields}{consents}<input type="file" id="resume"><button type="submit">Submit application</button></form><p id="receipt"></p>
    <script>const fileHash={FILE_HASH};document.querySelector('form').onsubmit=async e=>{{e.preventDefault();try{{let r=await fetch('/submit',{{method:'POST',body:JSON.stringify({{fields:[...document.querySelectorAll('input:not([type])')].map(e=>e.value),consents:[...document.querySelectorAll('[type=checkbox]')].map(e=>e.checked),file:document.querySelector('[type=file]').files[0].name,attachment_sha256:await fileHash()}})}});if(r.ok)document.querySelector('#receipt').textContent='Application received: fixture-001';}}finally{{window.attemptFinished=true;}}}};</script></body></html>'''
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            page=browser.new_page()
            def route(r):
                if r.request.url==destination and r.request.method=='GET': r.fulfill(content_type='text/html',body=page_html)
                elif r.request.url.rsplit('/',1)[-1]=='submit' and r.request.method=='POST' and r.request.url.startswith(destination.split('/')[0]+'//'+destination.split('/')[2]+'/'):
                    payload=json.loads(r.request.post_data)
                    if payload['attachment_sha256']!=pkg['pdf_report']['pdf_hash']: r.fulfill(status=422,body='wrong attachment'); return
                    accepted.append(payload)
                    if lose_receipt: r.abort()
                    else: r.fulfill(content_type='application/json',body='{"accepted":true}')
                else: blocked.append(r.request.url); r.abort()
            page.route('**/*',route)
            page.goto(destination)
            if probe_external: page.evaluate("fetch('https://blocked.example.test/never-sent').catch(()=>null)")
            for i,f in enumerate(form['fields']): page.locator(f'#f{i}').fill(f['value'])
            for i,c in enumerate(form['consents']): page.locator(f'#c{i}').set_checked(c['accepted'])
            pdf=file_override or s.root/'artifacts'/pkg['artifact_dir']/'resume.pdf'
            page.locator('#resume').set_input_files(pdf)
            observed={'destination':page.url,'account':page.locator('#account').inner_text(),'fields':[{'label':f['label'],'value':page.locator(f'#f{i}').input_value()} for i,f in enumerate(form['fields'])], 'attachment_sha256':page.evaluate(FILE_HASH), 'consents':[{'label':c['label'],'accepted':page.locator(f'#c{i}').is_checked()} for i,c in enumerate(form['consents'])]}
            attempt=workflow.begin(key,app['package_hash'],observed,True,now())
            try:
                page.get_by_role('button',name='Submit application',exact=True).click()
                page.wait_for_function('window.attemptFinished===true',timeout=5000)
                if lose_receipt: outcome=workflow.finish(key,attempt['attempt_id'],'unknown','fixture receipt lost after request')
                else:
                    page.locator('#receipt').filter(has_text='Application received').wait_for(timeout=5000)
                    outcome=workflow.finish(key,attempt['attempt_id'],'confirmed','fixture-001')
            except Exception:
                workflow.finish(key,attempt['attempt_id'],'unknown','fixture browser interruption'); raise
        finally: browser.close()
    return {**outcome,'requests_accepted':len(accepted),'external_requests_blocked':len(blocked),'submitted_payload':accepted,'fixture_only':True}


def submit_email_fixture(workflow, key, lose_receipt=False):
    """Deliver to a local fake outbox, reading the MIME bytes rather than copying expected values."""
    from email.parser import BytesParser
    from email.policy import default
    from email.utils import getaddresses
    from hashlib import sha256
    from .delivery import email_fingerprint
    from .common import digest
    s = workflow.s
    require(s.config('mode') == 'sandbox', 'unsupported', 'Fake outbox requires sandbox')
    app, pkg = workflow.current(key)
    expected = pkg['form']
    require(expected.get('channel') == 'email', 'unsupported', 'Expected an email package')
    raw = (s.root / 'artifacts' / pkg['artifact_dir'] / 'email.eml').read_bytes()
    msg = BytesParser(policy=default).parsebytes(raw)
    observed = dict(expected)
    for field, header in [('account','From'), ('reply_to','Reply-To')]:
        observed[field] = getaddresses(msg.get_all(header, []))[0][1]
    for field, header in [('to','To'), ('cc','Cc'), ('bcc','Bcc')]:
        observed[field] = [address for _, address in getaddresses(msg.get_all(header, []))]
    observed['subject'] = str(msg['Subject'])
    body = msg.get_body(preferencelist=('plain',)).get_content().replace('\r\n','\n')
    # set_content appends one newline; preserve user-provided trailing newlines.
    observed['body'] = body[:-1] if not expected['body'].endswith('\n') else body
    attachments = list(msg.iter_attachments())
    require(len(attachments) == int(expected['attach_resume']), 'stale', 'Unexpected MIME attachment count')
    if attachments:
        require(attachments[0].get_filename() == 'resume.pdf', 'stale', 'Unexpected attachment filename')
        observed['attachment_sha256'] = sha256(attachments[0].get_payload(decode=True)).hexdigest()
    outbox = s.root / 'fixture-outbox.json'
    history = json.loads(outbox.read_text()) if outbox.exists() else []
    check = {'manifest_hash':digest(observed),'history_available':True,
             'equivalent_found':any(item['fingerprint'] == email_fingerprint(observed) for item in history),
             'checked_at':now(),'evidence':'Synthetic local outbox checked, including all prior messages'}
    attempt = workflow.begin(key,app['package_hash'],observed,True,now(),check)
    history.append({'fingerprint':email_fingerprint(observed),'mime_sha256':sha256(raw).hexdigest()})
    outbox.write_text(json.dumps(history))
    result = workflow.finish(key,attempt['attempt_id'],'unknown' if lose_receipt else 'confirmed',
                             'Synthetic send receipt lost' if lose_receipt else 'Synthetic outbox message accepted')
    return {**result,'messages_accepted':1,'external_requests':0,'fixture_only':True}


def submit_google_fixture(workflow, key, lose_receipt=False):
    """Offline multi-section fixture; not certification against Google's production UI."""
    from .delivery import attaches_resume
    from .common import canonical
    s = workflow.s
    require(s.config('mode') == 'sandbox', 'unsupported', 'Google fixture requires sandbox')
    app, pkg = workflow.current(key)
    form = pkg['form']
    require(form.get('channel') == 'google_forms', 'unsupported', 'Expected Google Forms package')
    blocks = []
    for i, field in enumerate(form['fields']):
        options = ''.join(f'<option value="{html.escape(v,quote=True)}">{html.escape(v)}</option>' for v in field['options'])
        if field['type'] == 'checkboxes':
            control = ''.join(f'<label><input type="checkbox" value="{html.escape(v,quote=True)}">{html.escape(v)}</label>' for v in field['options'])
        elif field['type'] in ('dropdown','multiple_choice','linear_scale'):
            control = '<select><option value=""></option>'+options+'</select>'
        else:
            control = '<textarea></textarea>'
        blocks.append(f'<section id="q{i}" data-section="{html.escape(field["section"],quote=True)}"><label>{html.escape(field["label"])}</label>{control}</section>')
    consents = ''.join(f'<label>{html.escape(c["label"])}<input id="c{i}" type="checkbox"></label>' for i,c in enumerate(form['consents']))
    upload = '<input type="file" id="resume">' if attaches_resume(form) else ''
    markup = '<html><body>'+''.join(blocks)+consents+upload+'<button id="next">Next</button><button id="submit">Submit</button><p id="receipt"></p></body></html>'
    accepted = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            def route(request):
                if request.request.url == form['destination'] and request.request.method == 'GET':
                    request.fulfill(content_type='text/html',body=markup)
                else:
                    request.abort()
            page.route('**/*', route)
            page.goto(form['destination'])
            page.evaluate("""() => {
                const sections=[...new Set([...document.querySelectorAll('section')].map(x=>x.dataset.section))];
                let current=0;
                const show=()=>{document.querySelectorAll('section').forEach(x=>x.hidden=x.dataset.section!==sections[current]);document.querySelector('#next').hidden=current>=sections.length-1;document.querySelector('#submit').hidden=current<sections.length-1;};
                document.querySelector('#next').onclick=()=>{current++;show();};
                document.querySelector('#submit').onclick=()=>{window.fixtureAccepted=true;document.querySelector('#receipt').textContent='Synthetic Google response received';};
                show();
            }""")
            sections = list(dict.fromkeys(field['section'] for field in form['fields']))
            for section_index, section in enumerate(sections):
                for i, field in enumerate(form['fields']):
                    if field['section'] != section: continue
                    block = page.locator(f'#q{i}')
                    if field['type'] == 'checkboxes':
                        for j, value in enumerate(field['options']): block.locator('input').nth(j).set_checked(value in field['value'])
                    elif field['type'] in ('dropdown','multiple_choice','linear_scale'):
                        block.locator('select').select_option(field['value'])
                    else: block.locator('textarea').fill(field['value'])
                if section_index+1 < len(sections): page.locator('#next').click()
            for i, consent in enumerate(form['consents']): page.locator(f'#c{i}').set_checked(consent['accepted'])
            if attaches_resume(form): page.locator('#resume').set_input_files(s.root/'artifacts'/pkg['artifact_dir']/'resume.pdf')
            observed = json.loads(canonical(form))
            for i, field in enumerate(observed['fields']):
                block = page.locator(f'#q{i}')
                if field['type'] == 'checkboxes': field['value'] = block.locator('input:checked').evaluate_all('(xs)=>xs.map(x=>x.value)')
                elif field['type'] in ('dropdown','multiple_choice','linear_scale'): field['value'] = block.locator('select').input_value()
                else: field['value'] = block.locator('textarea').input_value()
            for i, consent in enumerate(observed['consents']): consent['accepted'] = page.locator(f'#c{i}').is_checked()
            if attaches_resume(form): observed['attachment_sha256'] = page.evaluate(FILE_HASH)
            attempt = workflow.begin(key,app['package_hash'],observed,True,now())
            page.locator('#submit').click()
            page.wait_for_function('window.fixtureAccepted === true')
            accepted.append(observed)
            result = workflow.finish(key,attempt['attempt_id'],'unknown' if lose_receipt else 'confirmed',
                                     'Synthetic Google receipt lost' if lose_receipt else 'Synthetic Google form accepted')
        finally: browser.close()
    return {**result,'requests_accepted':len(accepted),'external_requests':0,'fixture_only':True}
