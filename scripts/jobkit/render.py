import base64
import html
import io
import json
import platform
import re
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from pypdf import PdfReader, PdfWriter
from .common import filehash, require, write_json, digest

ROOT=Path(__file__).resolve().parents[2]

def safe_link(url):
    require(urlsplit(url).scheme in ('https','mailto'),'validation','Resume link must use https or mailto')
    return html.escape(url,quote=True)

def source_html(profile,draft):
    esc=html.escape
    font=base64.b64encode((ROOT/'assets/NotoSans.ttf').read_bytes()).decode()
    bold=base64.b64encode((ROOT/'assets/NotoSans-Bold.ttf').read_bytes()).decode()
    css=(ROOT/'assets/resume.css').read_text()
    parts=[f'<html><head><meta charset="utf-8"><style>@font-face {{font-family:Resume;src:url(data:font/ttf;base64,{font});}}@font-face {{font-family:Resume;font-weight:700;src:url(data:font/ttf;base64,{bold});}}{css}</style></head><body>']
    expected=[]; links=[]
    def row(tag,text,attrs=''):
        parts.append(f'<{tag} data-text="1" {attrs}>{esc(text)}</{tag}>'); expected.append(text)
    row('h1',profile['name']); row('p',profile['location']+' | '+profile['email'],'class="meta"')
    for link in profile['links']:
        parts.append(f'<p data-text="1"><a href="{safe_link(link)}">{esc(link)}</a></p>'); expected.append(link); links.append(link)
    row('h2','Profile'); row('p',draft['summary'])
    claims={c['id']:c for c in profile['claims']}; selected={b['claim_id']:b for b in draft['bullets']}
    row('h2','Experience')
    bullet_plan=[]
    def bullet(c):
        b=selected[c['id']]
        row('li',b['text'],f'data-claim="{c["id"]}"')
        bullet_plan.append({'id':c['id'],'lines':b['lines']})
    for role in sorted(profile['roles'],key=lambda r:r['start'],reverse=True):
        bullets=[claims[b['claim_id']] for b in draft['bullets'] if claims[b['claim_id']]['role_id']==role['id']]
        if not bullets: continue
        row('h3',f'{role["title"]} | {role["company"]} | {role["start"]} – {role["end"] or "Present"}')
        parts.append('<ul>')
        for c in bullets: bullet(c)
        parts.append('</ul>')
    for kind,heading in [('project','Projects'),('education','Education'),('course','Courses')]:
        rows=[claims[b['claim_id']] for b in draft['bullets'] if claims[b['claim_id']]['kind']==kind]
        if rows:
            row('h2',heading)
            for c in rows:
                row('h3',c['title']); parts.append('<ul>'); bullet(c); parts.append('</ul>')
    if draft['skills']:
        row('h2','Skills'); row('p',' · '.join(s['label'] for s in draft['skills']))
    parts.append('</body></html>')
    return ''.join(parts),expected,links,bullet_plan

def normalized(text):
    return re.sub(r'\s+',' ',text.replace('•','')).strip()

def pdf_checks(pdf,expected,links):
    reader=PdfReader(pdf)
    text='\n'.join(p.extract_text(extraction_mode='plain') for p in reader.pages)
    errors=[]
    if len(reader.pages)!=1: errors.append('page_count')
    if any(ch in text for ch in ('\u00a0','\u00ad','\ufffd')): errors.append('bad_unicode')
    if normalized(text)!=normalized(' '.join(expected)): errors.append('text_or_reading_order')
    actual=[]
    for page in reader.pages:
        if tuple(float(v) for v in page.mediabox)!= (0.,0.,612.,792.): errors.append('page_size')
        for a in page.get('/Annots',[]):
            action=a.get_object().get('/A',{})
            if action.get('/URI'): actual.append(action['/URI'])
        for fontref in page['/Resources'].get('/Font',{}).values():
            font=fontref.get_object()
            if '/ToUnicode' not in font: errors.append('font_unicode')
            if 'NotoSans' not in str(font.get('/BaseFont',font.get('/FontDescriptor',{}))): errors.append('font_family')
            descendant=font.get('/DescendantFonts',[font])[0].get_object()
            descriptor=descendant.get('/FontDescriptor',{}).get_object() if '/FontDescriptor' in descendant else {}
            if not any(x in descriptor for x in ('/FontFile','/FontFile2','/FontFile3')): errors.append('font_not_embedded')
    if sorted(actual)!=sorted(links): errors.append('links')
    return {'pass':not errors,'errors':sorted(set(errors)),'text':text,'pages':len(reader.pages)}

def build(profile,draft,out):
    out=Path(out); out.mkdir(parents=True,exist_ok=False)
    source,expected,links,plan=source_html(profile,draft)
    (out/'resume.html').write_text(source)
    with sync_playwright() as p:
        browser=p.chromium.launch()
        page=browser.new_page(viewport={'width':720,'height':960},device_scale_factor=1)
        page.route('**/*',lambda r:r.abort()) # no network, including embedded user URLs
        page.set_content(source)
        page.evaluate('document.fonts.ready')
        layout=page.locator('[data-text]').evaluate_all('''els=>els.map(e=>{let r=e.getBoundingClientRect(); let s=getComputedStyle(e);return {text:e.textContent,claim:e.dataset.claim||null,x:r.x,y:r.y,right:r.right,bottom:r.bottom,height:r.height,lineHeight:parseFloat(s.lineHeight),fontSize:parseFloat(s.fontSize),letterSpacing:s.letterSpacing};})''')
        page.pdf(path=str(out/'resume.raw.pdf'),format='Letter',print_background=True)
        page.screenshot(path=str(out/'preview.png'),full_page=True)
        browser_version=browser.version; browser.close()
    # Remove wall-clock metadata for exact replay on the same pinned renderer.
    reader=PdfReader(out/'resume.raw.pdf'); writer=PdfWriter(clone_from=reader)
    writer.add_metadata({'/Title':profile['name']+' - Resume','/CreationDate':'D:20000101000000Z','/ModDate':'D:20000101000000Z'})
    with (out/'resume.pdf').open('wb') as f: writer.write(f)
    (out/'resume.raw.pdf').unlink()
    report=pdf_checks(out/'resume.pdf',expected,links)
    max_height=720*96/72
    errors=report['errors']
    if any(r['x'] < -0.1 or r['right']>720.1 or r['bottom']>max_height+0.5 for r in layout): errors.append('overflow')
    if any(r['fontSize']<11.9 or r['letterSpacing'] not in ('normal','0px') for r in layout): errors.append('typography')
    if any(a['bottom']>b['y']+0.5 for a,b in zip(layout,layout[1:])): errors.append('overlap')
    actual={r['claim']:round(r['height']/r['lineHeight']) for r in layout if r['claim']}
    if any(actual.get(b['id'])!=b['lines'] for b in plan): errors.append('line_plan')
    report.update({'version':'pdf-1','pass':not errors,'pdf_hash':filehash(out/'resume.pdf'),'html_hash':filehash(out/'resume.html'),'layout':layout,'line_counts':actual,'expected':expected,'links':links,'runtime':{'python':platform.python_version(),'platform':platform.platform(),'browser':browser_version}})
    (out/'extracted.txt').write_text(report.pop('text'))
    write_json(out/'pdf-report.json',report)
    return report
