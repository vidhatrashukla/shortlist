"""Synthetic end-to-end replay. Never run against a live workspace."""
import argparse
import json
from pathlib import Path
from shortlist.store import Store
from shortlist.workflow import Workflow
from shortlist.sandbox import submit_fixture
from shortlist.models import REVIEW
from shortlist.common import write_json, require

ROOT=Path(__file__).resolve().parents[1]
def fixture(name): return json.loads((ROOT/'fixtures'/f'{name}.json').read_text())
def prepare(root):
    Store.init(root,'sandbox'); w=Workflow(root)
    bh=w.profile(fixture('profile'))['bank_hash']; j=w.job(fixture('job'))
    d=fixture('draft'); d.update(bank_hash=bh,job_hash=j['job_hash'])
    p=w.prepare(j['job_key'],d,fixture('form'))
    return w,j['job_key'],p

def review_fixture(w,key,ph):
    # This is a canned synthetic test result, never a real independent assessment.
    review={'package_hash':ph,'reviewer':'fixture-reviewer','mode':'independent_agent','verdict':'pass','criteria':{k:{'pass':True,'evidence':'Synthetic control fixture only.'} for k in REVIEW['properties']['criteria']['properties']},'source_reference':'fixture-test-review'}
    return w.review(key,review)

def main():
    p=argparse.ArgumentParser(); p.add_argument('workspace',type=Path); a=p.parse_args()
    w,key,result=prepare(a.workspace)
    require(result['pdf_gate']['pass'] and result['content_gate']['pass'],'validation',str(result))
    review_fixture(w,key,result['package_hash'])
    w.approve(key,result['package_hash'],'synthetic-user-approval')
    submitted=submit_fixture(w,key)
    result={'preparation':result,'submission':submitted,'notice':'Synthetic pipeline test; canned review is not a content-quality score.'}
    write_json(a.workspace/'demo-result.json',result); print(json.dumps(result,indent=2))
if __name__=='__main__': main()
