"""Pair category labels with the short codes agents actually filter on (Measure -> MeasureId = CASTHMA).

For every Socrata dataset that has category values (raw/socrata_values.jsonl), find code-like sibling
columns (measureid, questionid, datavaluetypeid, ...) and ask the API for distinct (label, code) pairs.
Also records value-type columns (crude vs age-adjusted) so agents can pick one.

Usage: python3 -I scripts/fetch_codes.py index/enriched.jsonl raw/socrata_values.jsonl raw/socrata_codes.jsonl
Resumable: datasets already in the output are skipped.
"""
import json, os, re, sys, urllib.request, urllib.parse, concurrent.futures as cf

src, vals_path, dst = sys.argv[1], sys.argv[2], sys.argv[3]
VTYPE = re.compile(r'^(data_?value_?type|datavaluetype|value_?type|measure_?type|stat_?type|estimate_?type)$', re.I)
CODE = re.compile(r'(id|_?code|_?cd|_?abbr)$', re.I)
LOC = re.compile(r'loc|geo|fips|state|county|zip|tract|place|city|year|row|object|record|unique', re.I)

cat_cols = {}
for l in open(vals_path):
    d = json.loads(l)
    cs = [c for c in d['values'] if c != '_errors']
    if cs:
        cat_cols[d['socrata_id']] = cs
done = set()
if os.path.exists(dst):
    done = {json.loads(l)['socrata_id'] for l in open(dst)}


def stem(s):
    return re.sub(r'[^a-z]', '', s.lower())


jobs = []
for line in open(src):
    r = json.loads(line)
    sid = r.get('socrata_id')
    if not sid or sid in done or not r.get('columns'):
        continue
    fields = [c['field'] for c in r['columns'] if c.get('field') and not c['field'].startswith(':')]
    labels = list(cat_cols.get(sid, []))
    labels += [f for f in fields if VTYPE.match(f) and f not in labels]
    if not labels:
        continue
    codes = [f for f in fields if CODE.search(f) and not LOC.search(f) and f not in labels]
    pairs = []
    for lab in labels:
        s = stem(lab).replace('shortquestiontext', 'measure').replace('text', '')
        # best sibling: shares a stem with the label (measure -> measureid), else any short code column
        ranked = sorted(codes, key=lambda c: (0 if stem(c).startswith(s[:5]) else 1, len(c)))
        if ranked and (stem(ranked[0]).startswith(s[:5]) or len(codes) <= 3):
            pairs.append((lab, ranked[0]))
        elif VTYPE.match(lab):
            pairs.append((lab, None))
    if pairs:
        jobs.append((r['socrata_domain'], sid, pairs))


def get(dom, sid, q):
    url = 'https://%s/resource/%s.json?%s' % (dom, sid, urllib.parse.urlencode(q))
    with urllib.request.urlopen(url, timeout=60) as resp:
        return json.load(resp)


def fetch(job):
    dom, sid, pairs = job
    out = []
    for lab, code in pairs:
        try:
            if code:
                rows = get(dom, sid, {'$select': '`%s`, `%s`, count(*) AS n' % (lab, code), '$group': '`%s`, `%s`' % (lab, code),
                                      '$order': 'n DESC', '$limit': '300'})
                m = {}
                for x in rows:
                    if x.get(lab) and x.get(code):
                        m.setdefault(str(x[lab]).strip(), str(x[code]).strip())
                # only keep a real 1:1 label -> code mapping
                if len(m) >= 2 and len(set(m.values())) >= 0.8 * len(m):
                    out.append({'column': lab, 'code_column': code, 'pairs': [[k, v] for k, v in m.items()][:120]})
                    continue
            rows = get(dom, sid, {'$select': '`%s`, count(*) AS n' % lab, '$group': '`%s`' % lab, '$order': 'n DESC', '$limit': '20'})
            vs = [str(x[lab]).strip() for x in rows if x.get(lab)]
            if VTYPE.match(lab) and len(vs) >= 2:
                out.append({'column': lab, 'code_column': None, 'pairs': [[v, None] for v in vs], 'value_type': True})
        except Exception:
            pass
    return sid, out


with open(dst, 'a') as f, cf.ThreadPoolExecutor(6) as ex:
    n = 0
    for sid, out in ex.map(fetch, jobs):
        f.write(json.dumps({'socrata_id': sid, 'filters': out}) + '\n')
        n += bool(out)
print('datasets checked', len(jobs), '| with filter codes', n)
