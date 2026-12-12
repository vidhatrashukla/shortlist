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
    form=pkg['form']; destination=form['destination']; accepted=[]; blocked=[]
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
