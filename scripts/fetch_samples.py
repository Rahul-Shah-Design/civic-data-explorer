"""Fetch 3 sample rows for each Socrata dataset (one small API request each).

Sample values let build_columns.py recognize join keys by their values (a column called LocationID holding
5-digit codes is a county FIPS code), and show people and agents what the data actually looks like.
Resumable. Usage: python3 -I scripts/fetch_samples.py index/enriched.jsonl raw/socrata_samples.jsonl
"""
import json, os, sys, urllib.request, concurrent.futures as cf
src, dst = sys.argv[1], sys.argv[2]
done = set()
if os.path.exists(dst):
    done = {json.loads(l)['socrata_id'] for l in open(dst)}
jobs = []
for line in open(src):
    r = json.loads(line)
    if r.get('socrata_id') and r.get('socrata_domain') and r['socrata_id'] not in done:
        jobs.append((r['socrata_domain'], r['socrata_id']))
print('to fetch', len(jobs), flush=True)

def get(job):
    dom, sid = job
    try:
        with urllib.request.urlopen('https://%s/resource/%s.json?$limit=3' % (dom, sid), timeout=30) as resp:
            rows = json.load(resp)
        rows = [{k: (v if isinstance(v, (str, int, float)) else json.dumps(v)[:120]) for k, v in r.items() if not k.startswith(':@')} for r in rows[:3]]
        return {'socrata_id': sid, 'rows': rows}
    except Exception as e:
        return {'socrata_id': sid, 'error': type(e).__name__}

ok = 0
with open(dst, 'a') as f, cf.ThreadPoolExecutor(16) as ex:
    for res in ex.map(get, jobs):
        f.write(json.dumps(res) + '\n'); ok += 'rows' in res
print('fetched', ok)
