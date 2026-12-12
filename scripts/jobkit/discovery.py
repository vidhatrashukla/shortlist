"""Public GET-only feeds. No applicant POST or employer credentials."""
import json
import re
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit, urlencode
from .common import now, require

class Text(HTMLParser):
    def __init__(self): super().__init__(); self.parts=[]
    def handle_data(self,data): self.parts.append(data)

def plain(html):
    p=Text(); p.feed(html); return ' '.join(p.parts)

def canonical_url(url):
    u=urlsplit(url)
    require(u.scheme in ('https','http') and u.hostname and not u.username and not u.password,'validation','Invalid URL')
    # Job query identifiers can matter: keep non-tracking parameters.
    from urllib.parse import parse_qsl
    query=[(k,v) for k,v in parse_qsl(u.query) if not k.lower().startswith(('utm_','tracking'))]
    return urlunsplit((u.scheme,u.netloc.lower(),u.path.rstrip('/'),urlencode(sorted(query)),''))

def fetch(provider,board):
    require(bool(re.fullmatch(r'[A-Za-z0-9_-]{1,80}',board)),'validation','Invalid board identifier')
    urls={'lever':f'https://api.lever.co/v0/postings/{board}?mode=json','ashby':f'https://api.ashbyhq.com/posting-api/job-board/{board}'}
    require(provider in urls,'unsupported','Use manual import for this source')
    req=urllib.request.Request(urls[provider],headers={'User-Agent':'LocalJobApplications/0.1'})
    with urllib.request.urlopen(req,timeout=30) as response:
        data=response.read(5_000_001)
    require(len(data)<=5_000_000,'validation','Job feed exceeds size limit')
    raw=json.loads(data)
    return normalize(provider,board,raw),raw

def normalize(provider,board,raw):
    items=raw if provider=='lever' else raw['jobs']
    require(isinstance(items,list) and len(items)<=10000,'validation','Invalid or oversized job collection')
    result=[]
    for index,x in enumerate(items):
        try:
            if provider=='lever':
                text=plain(x.get('description',''))+'\n'+'\n'.join(plain(a.get('text','')+' '+a.get('content','')) for a in x.get('lists',[]))+'\n'+plain(x.get('additional',''))
                title=x['text']; location=x.get('categories',{}).get('location','Unspecified'); url=x['hostedUrl']; identity=x['id']
            else:
                text=x.get('descriptionPlain') or plain(x.get('descriptionHtml',''))
                title=x['title']; location=x.get('location','Unspecified'); url=x['jobUrl']; identity=x['id']
            result.append({'schema_version':1,'provider':provider,'board':board,'external_id':identity,'company':board,'title':title,'location':location,'url':url,'text':text,'retrieved_at':now(),'availability':'open','requirements':[{'id':'unparsed','text':'Agent must extract and verify the requirements from the saved JD.','priority':'must','tags':[]}],'aliases':[]})
        except (KeyError,TypeError,ValueError,AttributeError):
            result.append({'normalization_error':True,'feed_index':index})
    return result

def screen(job,preferences):
    title=job['title'].casefold(); text=(title+' '+job['text']).casefold()
    reasons=[]
    if any(x.casefold() in title for x in preferences['excluded_titles']): reasons.append('excluded_title')
    if job['company'].casefold() in [x.casefold() for x in preferences['excluded_companies']]: reasons.append('excluded_company')
    if preferences['locations'] and not any(x.casefold() in job['location'].casefold() for x in preferences['locations']): reasons.append('location_unmatched')
    matches=[x for x in preferences['keywords'] if x.casefold() in text]
    return {'eligible_for_review':not reasons,'keyword_matches':matches,'exclusions':reasons,'assessment':'heuristic_only'}
