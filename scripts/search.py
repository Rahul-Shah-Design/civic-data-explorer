"""Search the index from the command line.

Usage:
  python scripts/search.py index/search.db "asthma rates by county in Ohio"
  python scripts/search.py index/search.db "evictions in chicago since 2020" --n 5 --json
  python scripts/search.py index/search.db "..." --mode keyword|vector|hybrid   (default hybrid)

How ranking works:
  1. Parse the question with rules: state, years, geography level, map intent.
  2. Candidates: keyword search (SQLite FTS5 / BM25) and meaning search (bge-small embeddings), 300 each.
  3. Merge the two lists with Reciprocal Rank Fusion: score = sum of 1 / (60 + rank).
  4. Hard filters: drop results for a different state, or whose data ends before the requested years.
  5. Adjust: boosts for matching state, geography level and real data access; penalties for
     documents-only, stale and unknown-access records.
"""
import argparse, json, math, os, re, sqlite3, sys
os.environ.setdefault('HF_HUB_DISABLE_SYMLINKS_WARNING', '1')

STATES = {'alabama':'AL','alaska':'AK','arizona':'AZ','arkansas':'AR','california':'CA','colorado':'CO','connecticut':'CT','delaware':'DE',
 'district of columbia':'DC','florida':'FL','georgia':'GA','hawaii':'HI','idaho':'ID','illinois':'IL','indiana':'IN','iowa':'IA','kansas':'KS',
 'kentucky':'KY','louisiana':'LA','maine':'ME','maryland':'MD','massachusetts':'MA','michigan':'MI','minnesota':'MN','mississippi':'MS',
 'missouri':'MO','montana':'MT','nebraska':'NE','nevada':'NV','new hampshire':'NH','new jersey':'NJ','new mexico':'NM','new york state':'NY',
 'north carolina':'NC','north dakota':'ND','ohio':'OH','oklahoma':'OK','oregon':'OR','pennsylvania':'PA','rhode island':'RI',
 'south carolina':'SC','south dakota':'SD','tennessee':'TN','texas':'TX','utah':'UT','vermont':'VT','virginia':'VA','washington state':'WA',
 'west virginia':'WV','wisconsin':'WI','wyoming':'WY','puerto rico':'PR'}
JUNK = re.compile(r'\bDEV DQS\b|^DEV\b|^TEST\b|\(TEST\)|(?i:\bsandbox\b|\bdo not use\b|^(copy of|untitled)\b)')
CITIES = {'new york city':'NY','nyc':'NY','new york':'NY','chicago':'IL','los angeles':'CA','san francisco':'CA','seattle':'WA','austin':'TX',
 'houston':'TX','dallas':'TX','philadelphia':'PA','pittsburgh':'PA','baltimore':'MD','boston':'MA','denver':'CO','detroit':'MI','flint':'MI',
 'columbus':'OH','cleveland':'OH','atlanta':'GA','miami':'FL','phoenix':'AZ','new orleans':'LA','washington dc':'DC','dc':'DC'}
NAME_OF = {v: k.title() for k, v in STATES.items()}
GEO_WORDS = [('tract', r'\btracts?\b|\bneighborhoods?\b'), ('block group', r'\bblock groups?\b'), ('zip code', r'\bzip( ?codes?)?\b'),
             ('county', r'\bcount(y|ies)\b'), ('city', r'\bby cit(y|ies)\b|\beach city\b|\bcity[- ]level\b|\bcities\b|\bmunicipalities\b'), ('school district', r'\bschool districts?\b'),
             ('state', r'\bby state\b|\beach state\b|\bstates\b'), ('address / point', r'\blocations?\b|\baddresses\b|\bnear\b')]
STOP = set('a an the in of by for to and or on at with from is are was what which where who how many much do does did my our me i '
           'data dataset datasets find show get about any there since after before between per rates rate level each'.split())
# Value matching: how much a match on a value inside the data counts, and how close it must be (cosine distance)
VAL_WEIGHT = 0.0    # 0 = values don't reorder the main list (measured: reordering cost hit@1)
VAL_MAX_DIST = 0.30
VAL_GATE = True  # a value must also share a topic word with the question
# Reranker: a small cross-encoder rereads the top candidates together with the question and reorders them
RERANK_MODEL = None          # e.g. 'Xenova/ms-marco-MiniLM-L-6-v2' (small) or 'BAAI/bge-reranker-base' (bigger); None = off
RERANK_TOP = 30
RERANK_MIX = 0.7             # share of the final score that comes from the reranker
_rerankers = {}

def _reranker(name):
    if name not in _rerankers:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        _rerankers[name] = TextCrossEncoder(name)
    return _rerankers[name]


def _rerank_text(r):
    parts = [r['display_title'], (r.get('description') or '')[:400]]
    if r.get('contains'):
        parts.append('Contains: ' + '; '.join(r['contains'][:15]))
    cols = ', '.join((c.get('name') or c.get('field') or '') for c in (r.get('columns') or [])[:15])
    if cols:
        parts.append('Columns: ' + cols)
    return '. '.join(p for p in parts if p)[:1200]


# Fit-based ranking: how much the fit checklist (topic measured inside, access, ongoing series, geography) moves results.
# 0 = off. Tuned with: python evals/run_eval.py index/search.db --sweep-fit
FIT_WEIGHT = 0.5  # chosen by --sweep-fit (Dec 5): hit@10 47->50, hit@5 46->47, MRR unchanged
FIT_POOL = True  # also consider datasets found only through values inside the data (they rise only on fit evidence)
QUERY_PREFIX = 'Represent this sentence for searching relevant passages: '  # bge retrieval prefix


KIND_RULES = [
    ('environmental monitoring', r'ozone|pm2\.?5|air quality|concentration|emissions|water quality|pollen|monitoring station|temperature|precipitation'),
    ('administrative records', r'inspection|permit|service request|311|incident|arrest|violation|licen[cs]e|calls? for service|filings?|payments?|claims|registration|crash|collision|complaint|citation|enrollment|contracts?|spending|salar'),
    ('survey or statistical estimates', r'prevalence|estimate|survey|brfss|surveillance|indicator|rate[s]? |rates$|percent|census|acs |american community survey|vital statistics|mortality'),
    ('facility or location list', r'locations? of|directory|list of|facilities|addresses|points of interest'),
]


def kind_of(r):
    if r.get('research_like'):
        return 'single research study'
    if 'documents_only' in (r.get('access') or []):
        return 'documents only (no data file)'
    if r['source'] == 'census':
        return 'Census statistical table'
    if r.get('map_type'):
        return 'map layer (%s)' % r['map_type']
    text = ((r.get('display_title') or '') + ' ' + (r.get('description') or '')[:300]).lower()
    for k, rx in KIND_RULES:
        if re.search(rx, text):
            return k
    return 'dataset'


def fit_check(r, query, p):
    """How this dataset fits the question, point by point, from the fields we have."""
    stems = {w[:5] for w in re.findall(r'[a-z]+', query.lower()) if len(w) >= 4 and w not in ('data', 'rates', 'rate', 'county', 'counties', 'state', 'states', 'with', 'from', 'about')}
    place_words = {w[:5] for w in re.findall(r'[a-z]+', (p.get('place') or '').lower())}
    stems -= place_words
    match = lambda t: bool(stems & {w[:5] for w in re.findall(r'[a-z]+', (t or '').lower()) if len(w) >= 4})
    fit = {}
    vals = [v for v in (r.get('contains') or []) if match(v)]
    cols = [c.get('name') or c.get('field') for c in (r.get('columns') or []) if match((c.get('name') or '') + ' ' + (c.get('description') or ''))]
    if vals:
        fit['topic'] = ['yes', 'measured inside the data: "%s"' % vals[0][:90]]
    elif cols:
        fit['topic'] = ['yes', 'has a column for it: "%s"' % str(cols[0])[:90]]
    elif match(r.get('display_title')):
        fit['topic'] = ['likely', 'named in the title; check what is actually measured']
    elif match(r.get('description')):
        fit['topic'] = ['maybe', 'mentioned in the description only']
    else:
        fit['topic'] = ['maybe', 'similar in meaning only']
    lv = r.get('geo_levels') or []
    if p.get('geo') == 'city' and re.match(r'(city|town|village) of', (r.get('publisher') or '').lower()):
        fit['geography'] = ['yes', 'published by the city itself']
    elif p.get('geo'):
        fit['geography'] = (['maybe', 'metadata says %s level, but the columns only show %s' % (p['geo'], r['_cols_level'])] if r.get('_cols_level') and p['geo'] in lv
                            else ['yes', '%s level' % p['geo']]) if p['geo'] in lv else (['no', 'has %s level, not %s' % (', '.join(lv[:3]), p['geo'])] if lv else ['unknown', 'level not stated'])
    else:
        fit['geography'] = ['info', ', '.join(lv[:4]) + ' level' if lv else 'level not stated']
    st = r.get('states') or []
    if p.get('state'):
        name = p.get('place') or p['state']
        fit['place'] = ['yes', 'specific to %s' % name] if p['state'] in st else (['yes', 'all states, including %s' % name] if 'US' in st else ['unknown', 'coverage not stated'])
    cy = r.get('coverage_years') or [None, None]
    t = ('%s-%s' % (cy[0], cy[1]) if cy[0] != cy[1] else str(cy[0])) if cy[0] else 'years not stated'
    if r.get('series_count', 1) > 1:
        t += ', series of %d releases' % r['series_count']
    fit['time'] = ['no' if r.get('freshness') == 'stale' else 'info', t + (' (not updated in 3+ years)' if r.get('freshness') == 'stale' else '')]
    acc = r.get('access') or []
    fit['access'] = (['yes', 'API and download' if {'api', 'download'} <= set(acc) else ('API' if 'api' in acc else 'download')] if {'api', 'download'} & set(acc)
                     else ['no', 'documents only, no data file'] if 'documents_only' in acc else ['unknown', 'not listed by publisher'])
    return fit


def parse(q):
    l = ' ' + q.lower() + ' '
    p = {'state': None, 'place': None, 'years': None, 'geo': None, 'county': None, 'map': bool(re.search(r'\bmaps?\b|boundar|shapefile|gis\b', l))}
    for c, st in sorted(CITIES.items(), key=lambda x: -len(x[0])):
        if re.search(r'\b' + re.escape(c) + r'\b', l):
            p['state'], p['place'] = st, c.title(); break
    if not p['state']:
        for n, st in sorted(STATES.items(), key=lambda x: -len(x[0])):
            base = n.replace(' state', '')
            if re.search(r'\b' + re.escape(base) + r'\b', l):
                p['state'], p['place'] = st, base.title(); break
    if not p['state']:
        m = re.search(r'\b([A-Z]{2})\b', q)
        if m and m.group(1) in NAME_OF:
            p['state'], p['place'] = m.group(1), NAME_OF[m.group(1)]
    m = re.search(r'\b(since|after|from)\s+((?:19|20)\d\d)\b', l)
    r = re.search(r'\b((?:19|20)\d\d)\s*(?:-|to|through)\s*((?:19|20)\d\d)\b', l)
    one = re.search(r'\b((?:19|20)\d\d)\b', l)
    if r: p['years'] = (int(r.group(1)), int(r.group(2)))
    elif m: p['years'] = (int(m.group(2)), 2026)
    elif one: p['years'] = (int(one.group(1)), int(one.group(1)))
    NOT_NAME = {'my', 'each', 'every', 'the', 'by', 'per', 'which', 'what', 'any', 'all', 'a', 'one', 'your', 'our', 'this', 'that', 'same', 'and', 'or', 'level'}
    geo_text = l
    m = re.search(r"\b([a-z][a-z.'-]+(?: [a-z][a-z.'-]+)?) county\b", l)
    if m:
        w = m.group(1).split()
        if w[0] in ('in', 'of', 'for', 'the', 'at', 'from'):
            w = w[1:]
        if len(w) == 2 and w[0] not in ('st.', 'st', 'saint', 'san', 'santa', 'los', 'el', 'de', 'la', 'new', 'prince', 'king', 'queen', 'fond', 'du', 'palm', 'miami-dade', 'salt', 'baton', 'fort', 'des'):
            w = w[-1:]  # 'parcels lake county' -> 'lake'; keep real two-word names like 'prince george's'
        if w and w[-1] not in NOT_NAME:
            p['county'] = ' '.join(w)
            geo_text = l.replace(p['county'] + ' county', ' ')  # a named county is a place, not a request for county-level data
    for lvl, rx in GEO_WORDS:
        if re.search(rx, geo_text):
            p['geo'] = lvl; break
    return p


SURVEY = r'(?:BRFSS|NHIS|NHANES|NSDUH|YRBSS?|PRAMS|NSCH|survey)'


SURVEYS = {'acs/acs1': 'ACS 1-year', 'acs/acs5': 'ACS 5-year', 'acs/acs3': 'ACS 3-year', 'acs/acsse': 'ACS supplemental',
           'dec/sf1': '2010 Census SF1', 'dec/pl': 'Census redistricting', 'dec/dhc': '2020 Census DHC'}


def census_info(r):
    """Which Census product a table comes from, its years, and a ready API URL."""
    c = r.get('census') or {}
    prods = c.get('products') or {}
    if not prods:
        return None
    prod, (y0, y1) = max(prods.items(), key=lambda kv: kv[1][1])
    var = next((col['field'] for col in (r.get('columns') or []) if col.get('field', '').endswith('_001E')), None) or ((r.get('columns') or [{}])[0].get('field'))
    geo = 'county' if 'county' in (r.get('geo_levels') or []) else 'state'
    out = {'survey': SURVEYS.get(prod, prod), 'years': '%s-%s' % (y0, y1) if y0 != y1 else str(y1),
           'api': 'https://api.census.gov/data/%s/%s?get=NAME,%s&for=%s:*' % (y1, prod, var, geo)}
    if prod == 'acs/acs1':
        out['note'] = 'ACS 1-year only covers areas with 65,000+ people (about 800 of 3,200 counties). Use the ACS 5-year table for every county.'
    return out


KEYS_FOR = {'county': {'county_fips', 'county_name', 'tract', 'block_group'}, 'tract': {'tract', 'block_group'},
            'block group': {'block_group'}, 'zip code': {'zip'}}
_KEYS = {}


def _has_keys(db):
    if id(db) not in _KEYS:
        _KEYS[id(db)] = bool(db.execute("SELECT count(*) FROM sqlite_master WHERE name='keys'").fetchone()[0])
    return _KEYS[id(db)]


def nice_title(r):
    """Display title, but keep the year when it names a release ('County Data 2023 release'), which cleanup strips."""
    dt, t = r.get('display_title') or r.get('title') or '', r.get('title') or ''
    if re.search(r'\brelease\b', dt, re.I) and re.search(r'\b(19|20)\d\d\b', t) and not re.search(r'\b(19|20)\d\d\b', dt):
        return t
    return dt


def data_years(r):
    """Years the data was collected, when the title year is only a release year (PLACES 2024 release uses BRFSS 2022)."""
    t = (r.get('title') or '') + ' ' + (r.get('display_title') or '')
    d = r.get('description') or ''
    if not re.search(r'\b(release|vintage|edition)\b', t + ' ' + d[:400], re.I):
        return None
    ys = set()
    for m in re.finditer(SURVEY + r'[^.;]{0,25}?\b((?:19|20)\d\d)\b(?:\s*(?:or|and|,)\s*((?:19|20)\d\d))?', d):
        ys |= {int(y) for y in m.groups() if y}
    for m in re.finditer(r'\b((?:19|20)\d\d)\s+' + SURVEY, d):
        ys.add(int(m.group(1)))
    return sorted(ys) or None


def fts_query(q, p):
    words = re.findall(r"[a-z0-9]+", q.lower())
    drop = set((p['place'] or '').lower().split())
    toks = [w for w in words if w not in STOP and w not in drop and not re.fullmatch(r'(19|20)\d\d', w) and len(w) > 1]
    return ' OR '.join('"%s"' % w for w in toks), toks


def open_db(path):
    db = sqlite3.connect(path, check_same_thread=False)  # MCP server calls tools from worker threads
    try:
        import sqlite_vec
        db.enable_load_extension(True); sqlite_vec.load(db); db.enable_load_extension(False)
    except Exception:
        pass
    return db


def search(db, q, n=10, mode='hybrid', model=None, overrides=None):
    p = parse(q)
    for k, v in (overrides or {}).items():
        if v is not None:
            p[k] = v
    if (overrides or {}).get('state') and not (overrides or {}).get('place'):
        p['place'] = NAME_OF.get(p['state'], p['state'])
    fq, toks = fts_query(q, p)
    ranks = {}  # rowid -> {'kw': rank, 'vec': rank}
    inside_hits = {}  # rowid -> matching value text (dict keeps match order)
    if mode in ('hybrid', 'keyword') and fq:
        if p['state']:
            # filter inside SQL so state-specific matches are not crowded out by other states
            rows = db.execute("""SELECT fts.rowid FROM fts JOIN records r ON r.rowid = fts.rowid
                                 WHERE fts MATCH ? AND (',' || r.states || ',' LIKE ? OR r.states = 'US')
                                 ORDER BY bm25(fts, 4.0, 1.0, 0.6) LIMIT 300""", (fq, '%,' + p['state'] + ',%')).fetchall()
        else:
            rows = db.execute('SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 4.0, 1.0, 0.6) LIMIT 300', (fq,)).fetchall()
        for i, (rid,) in enumerate(rows):
            ranks.setdefault(rid, {})['kw'] = i + 1
        # geography words ('county', 'tract') are checked by level, not by title text: Census tables never say 'county'
        atoks = [w for w in toks if not (p['geo'] and re.fullmatch(r'count(y|ies)|tracts?|zips?|codes?|level|states?|cit(y|ies)|block|groups?|districts?', w))]
        if len(atoks) > 1:
            # results containing ALL topic words get an extra vote, so 'asthma prevalence' beats 'autism prevalence'
            aq = ' AND '.join('"%s"' % w for w in atoks)
            arows = db.execute('SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 4.0, 1.0, 0.6) LIMIT 100', (aq,)).fetchall()
            for i, (rid,) in enumerate(arows):
                ranks.setdefault(rid, {})['all'] = i + 1
    has_vec = db.execute('SELECT count(*) FROM vec').fetchone()[0] > 0 if mode != 'keyword' else False
    if mode in ('hybrid', 'vector') and has_vec:
        if model is None:
            from fastembed import TextEmbedding
            model = TextEmbedding(db.execute("SELECT v FROM meta WHERE k='model'").fetchone()[0])
        import sqlite_vec
        qv = list(model.embed([QUERY_PREFIX + q]))[0]
        k = 2000 if p['state'] else 300  # over-fetch when a state filter will discard many
        rows = db.execute('SELECT rowid, distance FROM vec WHERE embedding MATCH ? AND k = ?',
                          (sqlite_vec.serialize_float32([float(x) for x in qv]), k)).fetchall()
        if p['state']:
            ok = set()
            ids_ = [r_[0] for r_ in rows]
            for c in range(0, len(ids_), 500):
                part = ids_[c:c + 500]
                ok |= {x[0] for x in db.execute("SELECT rowid FROM records WHERE rowid IN (%s) AND (',' || states || ',' LIKE ? OR states = 'US')"
                                                 % ','.join('?' * len(part)), part + ['%,' + p['state'] + ',%'])}
            rows = [r_ for r_ in rows if r_[0] in ok][:300]
        for i, (rid, dist) in enumerate(rows):
            ranks.setdefault(rid, {})['vec'] = i + 1
        # values inside datasets (e.g. 'Current asthma among adults') matched directly against the question
        if db.execute("SELECT count(*) FROM sqlite_master WHERE name='vec_vals'").fetchone()[0]:
            vrows = db.execute('SELECT v.rowid, v.distance, x.text, x.rowids FROM vec_vals v JOIN vals x ON x.vid = v.rowid '
                               'WHERE v.embedding MATCH ? AND k = 60', (sqlite_vec.serialize_float32([float(x) for x in qv]),)).fetchall()
            seen = 0
            stems = {w[:5] for w in toks if len(w) >= 4}
            for vid, dist, text, rids in vrows:
                if dist > VAL_MAX_DIST:  # only close matches count
                    continue
                if VAL_GATE and not stems & {w[:5] for w in re.findall(r'[a-z]+', text.lower()) if len(w) >= 4}:
                    continue  # semantically close but shares no topic word: usually noise
                for rid in json.loads(rids):
                    if VAL_WEIGHT > 0:
                        if 'val' not in ranks.get(rid, {}):
                            seen += 1
                            ranks.setdefault(rid, {})['val'] = seen
                            ranks[rid]['val_text'] = text
                    elif rid not in inside_hits:
                        inside_hits[rid] = (dist, text)  # kept aside: shown as 'found inside the data', not mixed into the ranking
    if FIT_WEIGHT > 0 and FIT_POOL:
        for rid in list(inside_hits)[:40]:
            ranks.setdefault(rid, {}).setdefault('pool', 300)  # weak base score; only fit evidence can lift it
    if not ranks and not inside_hits:
        return p, [], 0, []
    ids = list(ranks)
    recs = {}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        for row in db.execute('SELECT rowid, doc FROM records WHERE rowid IN (%s)' % ','.join('?' * len(part)), part):
            recs[row[0]] = json.loads(row[1])
    out, hidden = [], 0
    reasons = p.setdefault('hidden_reasons', {})
    for rid, rk in ranks.items():
        r = recs[rid]
        score = sum((VAL_WEIGHT if k == 'val' else 1.0) / (60 + v) for k, v in rk.items() if k not in ('val_text',))
        why = []
        if 'all' in rk: why.append('contains all your key words')
        if 'val' in rk: why.append('has data on "%s"' % rk['val_text'][:80])
        if 'pool' in rk and len(rk) == 1: why.append('found inside the data')
        if 'kw' in rk and 'vec' in rk: why.append('matches your words and meaning')
        elif 'kw' in rk or 'all' in rk: why.append('matches your words')
        elif 'vec' in rk: why.append('similar in meaning')
        tw = {w.rstrip('s') for w in re.findall(r'[a-z0-9]+', (r.get('display_title') or '').lower()) if w not in STOP}
        qw = {w.rstrip('s') for w in toks if not re.fullmatch(r'count(y|ies)|by', w)}
        if qw and tw and tw <= qw | {w.rstrip('s') for w in (p['place'] or '').lower().split()} and len(tw & qw) >= min(2, len(qw)):
            score *= 1.6; why.append('title is exactly your topic')
        st = r.get('states') or []
        if JUNK.search(r.get('display_title') or r.get('title') or ''):
            hidden += 1; reasons['test or placeholder datasets'] = reasons.get('test or placeholder datasets', 0) + 1; continue
        if p['state']:
            if st and p['state'] not in st and 'US' not in st:
                hidden += 1; reasons['only cover other states'] = reasons.get('only cover other states', 0) + 1; continue
            if p['state'] in st and not r.get('research_like'):  # a study done in Ohio is not Ohio's data
                score *= 1.5; why.append('specific to ' + (p['place'] or p['state']))
            elif 'US' in st:
                why.append('covers all states')
        elif p['geo'] and p['geo'] not in ('city', 'neighborhood / ward', 'address / point'):
            # "X by county" with no place named: a nationwide table beats one state's table
            if 'US' in st:
                score *= 1.3; why.append('nationwide')
            elif len(st) == 1:
                score *= 0.75
        if p.get('county'):
            blob = ' '.join([r.get('display_title') or '', r.get('publisher') or '', (r.get('description') or '')[:300]]).lower()
            if (p['county'] + ' county') in blob:
                score *= 1.6; why.append('about %s County' % p['county'].title())
            elif re.search(r'\b[a-z]+ county\b', (r.get('display_title') or '').lower() + ' ' + (r.get('publisher') or '').lower()):
                score *= 0.6  # about a different county
        if p['place'] and p['place'].lower() in CITIES:
            city = {'nyc': 'new york', 'new york city': 'new york'}.get(p['place'].lower(), p['place'].lower())
            pub = (r.get('publisher') or '').lower(); tl = (r.get('display_title') or '').lower()
            nyc = city == 'new york'
            if (('city of new york' in pub or re.search(r'\bnyc\b|new york city', tl)) if nyc
                    else (city in pub or re.search(r'\b' + re.escape(city) + r'\b', tl))):
                score *= 1.6; why.append('about %s' % p['place'])
            elif re.search(r'\b(city|town|village) of\b', pub + ' ' + tl):
                score *= 0.6  # about a different city
        cy = r.get('coverage_years') or [None, None]
        if p['years'] and cy[1] and cy[1] < p['years'][0]:
            hidden += 1; reasons['end before %s' % p['years'][0]] = reasons.get('end before %s' % p['years'][0], 0) + 1; continue
        if p['years'] and cy[0]:
            score *= 1.1; why.append('covers %s-%s' % (cy[0], cy[1]))
        if p['geo']:
            r.pop('_cols_level', None)
            need = KEYS_FOR.get(p['geo'])
            if need and r.get('columns') and p['geo'] in (r.get('geo_levels') or []):
                kts = {k for (k,) in db.execute('SELECT key_type FROM keys WHERE rec = ?', (rid,))} if _has_keys(db) else None
                if kts and not (kts & need):
                    r['_cols_level'] = 'state' if kts & {'state_fips', 'state_abbr', 'state_name'} else 'other IDs'
            if p['geo'] in (r.get('geo_levels') or []) and not r.get('_cols_level'):
                score *= 1.4; why.append('has %s-level data' % p['geo'])
            elif r.get('_cols_level'):
                score *= 0.7
        acc = r.get('access') or []
        if 'documents_only' in acc: score *= 0.55
        elif 'unknown' in acc: score *= 0.75
        if r.get('freshness') == 'stale': score *= 0.85
        if r.get('research_like'): score *= 0.35; why.append('single research study')
        kind = (r.get('census') or {}).get('kind')
        if kind == 'imputation': score *= 0.4
        elif kind == 'race_iteration': score *= 0.8
        if r.get('columns'): score *= 1.1
        if r.get('map_type') and not p['map']: score *= 0.85
        if p['map'] and r.get('map_type'): score *= 1.3; why.append('map data')
        if r.get('supporting_file'): score *= 0.5
        score *= 1 + 0.07 * math.log1p(r.get('popularity') or 0)  # well-used datasets rank higher
        if FIT_WEIGHT > 0:
            fit = fit_check(r, q, p)
            w = FIT_WEIGHT
            score *= {'yes': 1 + 0.6 * w, 'likely': 1.0, 'maybe': 1 - 0.25 * w}.get(fit['topic'][0], 1.0)
            if fit['topic'][0] == 'yes' and fit['topic'][1].startswith('measured inside'):
                why.append('measures your topic inside the data')
            if fit['access'][1] == 'API and download': score *= 1 + 0.1 * w
            if r.get('series_count', 1) > 1: score *= 1 + 0.1 * w
            if fit['geography'][0] == 'no': score *= 1 - 0.3 * w
        out.append((score, r, why, rk))
    out.sort(key=lambda x: -x[0])
    if RERANK_MODEL and len(out) > 1:
        head, tail = out[:RERANK_TOP], out[RERANK_TOP:]
        ce = list(_reranker(RERANK_MODEL).rerank(q, [_rerank_text(r) for _, r, _, _ in head]))
        lo, hi = min(ce), max(ce)
        top_s = head[0][0] or 1.0
        mixed = []
        for (sc, r, w, rk), c in zip(head, ce):
            cn = (c - lo) / (hi - lo) if hi > lo else 0.5
            mixed.append((RERANK_MIX * cn + (1 - RERANK_MIX) * (sc / top_s), r, w, rk))
        mixed.sort(key=lambda x: -x[0])
        out = mixed + tail
    top = out[:n]
    shown = {r['id'] for _, r, _, _ in top}
    inside, cands = [], []
    for rid, (dist, text) in inside_hits.items():
        row = db.execute('SELECT doc FROM records WHERE rowid = ?', (rid,)).fetchone()
        r = json.loads(row[0])
        # closest value first, with a small nudge toward well-used datasets and away from research one-offs
        cands.append((dist - 0.012 * math.log1p(r.get('popularity') or 0) + (0.05 if r.get('research_like') else 0), rid, text, r))
    for _, rid, text, r in sorted(cands, key=lambda x: x[0]):
        if len(inside) >= 5:
            break
        st = r.get('states') or []
        if r['id'] in shown or (p['state'] and st and p['state'] not in st and 'US' not in st):
            continue
        shown.add(r['id'])
        inside.append(dict(why=['has data on "%s"' % text[:80], 'found inside the data, not in its title'], record=r))
    return p, [dict(score=round(s, 5), why=w, ranks={k: v for k, v in rk.items() if k != 'val_text'}, record=r) for s, r, w, rk in top], hidden, inside


def url_of(r):
    u = r.get('landing_url')
    if isinstance(u, dict):
        u = u.get('@id') or u.get('url')
    return u or ''


def fmt_years(y):
    if not y or not y[0]: return 'years unknown'
    return str(y[0]) if y[0] == y[1] else '%s-%s' % (y[0], y[1])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('db'); ap.add_argument('query')
    ap.add_argument('--n', type=int, default=10)
    ap.add_argument('--mode', default='hybrid', choices=['hybrid', 'keyword', 'vector'])
    ap.add_argument('--json', action='store_true', help='machine-readable output (for agents)')
    ap.add_argument('--rerank', nargs='?', const='Xenova/ms-marco-MiniLM-L-6-v2', default=None, help='rerank the top 30 (optionally name a model)')
    a = ap.parse_args()
    db = open_db(a.db)
    global RERANK_MODEL
    RERANK_MODEL = a.rerank
    res = search(db, a.query, a.n, a.mode)
    p, hits, hidden, inside = res
    if a.json:
        slim = []
        for h in hits:
            r = h['record']
            slim.append({k: r.get(k) for k in ('id', 'display_title', 'publisher', 'states', 'geo_levels', 'coverage_years',
                                                'freshness', 'access', 'formats', 'map_type', 'series_count', 'derived')}
                        | {'url': url_of(r)}
                        | {'why': h['why'], 'columns': [c.get('name') for c in (r.get('columns') or [])[:15]] or None})
        print(json.dumps({'query': a.query, 'understood': p, 'hidden_by_filters': hidden, 'results': slim,
                          'found_inside_data': [{'id': h['record']['id'], 'display_title': h['record']['display_title'], 'why': h['why']} for h in inside]}, indent=1))
        return
    u = [x for x in ['place: ' + p['place'] if p['place'] else '', 'years: %s-%s' % p['years'] if p['years'] else '',
                     'level: ' + p['geo'] if p['geo'] else '', 'wants map data' if p['map'] else ''] if x]
    print('\nUnderstood:', ', '.join(u) or 'topic only', '| mode:', a.mode, '| hidden by filters:', hidden, '\n')
    for i, h in enumerate(hits, 1):
        r = h['record']
        print('%2d. %s' % (i, r['display_title'][:110]))
        print('    %s | %s | %s | %s | %s' % ((r.get('publisher') or '')[:45], ','.join(r.get('states') or []) or '?',
              fmt_years(r.get('coverage_years')), r.get('freshness'), ','.join(r.get('access') or [])))
        extra = []
        if r.get('series_count', 1) > 1: extra.append('%d files grouped' % r['series_count'])
        if r.get('columns'): extra.append('%d columns' % len(r['columns']))
        if r.get('geo_levels'): extra.append('levels: ' + ', '.join(r['geo_levels'][:4]))
        print('    why: %s%s' % ('; '.join(h['why']), ('  [' + '; '.join(extra) + ']') if extra else ''))
        print('    %s' % url_of(r))
    if inside:
        print('\nAlso found inside the data (the title doesn\'t mention it):')
        for h in inside:
            r = h['record']
            print('  - %s  [%s]' % (r['display_title'][:100], h['why'][0]))
    if not hits:
        print('No results.')


if __name__ == '__main__':
    main()
