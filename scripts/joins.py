"""Column search and join finding over the tables built by build_columns.py.

Used by the web UI, the JSON API and the MCP server.
"""
import json, re

# Keys that make a real row-by-row join, best first. Names (county name, city) and years are weaker.
STRONG = ['tract', 'block_group', 'county_fips', 'zip', 'school_id', 'hospital_id', 'npi', 'state_fips', 'state_abbr']
WEAK = ['county_name', 'place', 'state_name', 'latlon', 'year']
# Keys that describe the same thing in different codes: joinable with a lookup table
EQUIV = {'state_fips': ['state_abbr', 'state_name'], 'state_abbr': ['state_fips', 'state_name'], 'state_name': ['state_fips', 'state_abbr'],
         'county_fips': ['county_name'], 'county_name': ['county_fips']}
ROLLUP = {'tract': ['county_fips', 'state_fips'], 'block_group': ['tract', 'county_fips'], 'county_fips': ['state_fips']}


def has_tables(db):
    return db.execute("SELECT count(*) FROM sqlite_master WHERE name='keys'").fetchone()[0] > 0


def key_types(db):
    return {k: {'label': l, 'joins_on': j} for k, l, j in db.execute('SELECT key_type, label, joins_on FROM key_types')}


def _rec_summary(db, rec):
    row = db.execute('SELECT id, display_title, publisher, states, freshness, access, popularity, doc FROM records WHERE rowid = ?', (rec,)).fetchone()
    if not row:
        return None
    d = json.loads(row[7])
    cy = d.get('coverage_years') or [None, None]
    return {'id': row[0], 'title': row[1], 'publisher': row[2], 'covers': row[3], 'freshness': row[4], 'access': row[5],
            'years': None if not cy[0] else ('%s' % cy[0] if cy[0] == cy[1] else '%s-%s' % (cy[0], cy[1])),
            'source': d.get('source'), 'research_like': bool(d.get('research_like')), 'popularity': row[6] or 0}


def dataset_keys(db, dataset_id):
    rec = db.execute('SELECT rowid FROM records WHERE id = ?', (dataset_id,)).fetchone()
    if not rec:
        return None, []
    rec = rec[0]
    kt = key_types(db)
    out = []
    for k, field, conf, note, via in db.execute('SELECT key_type, field, confidence, note, via FROM keys WHERE rec = ?', (rec,)):
        ex = db.execute('SELECT example FROM cols WHERE rec = ? AND field = ?', (rec, field)).fetchone()
        out.append({'key_type': k, 'label': kt.get(k, {}).get('label', k), 'column': field, 'confidence': conf,
                    'example': ex[0] if ex else None, 'note': note, 'via': via})
    order = {k: i for i, k in enumerate(STRONG + WEAK)}
    out.sort(key=lambda x: order.get(x['key_type'], 99))
    return rec, out


def find_joinable(db, dataset_id, key_type=None, topic=None, limit=20):
    """Datasets that share a join key with this one. Ranked: strong keys, same place coverage, well-used, real data."""
    rec, keys = dataset_keys(db, dataset_id)
    if rec is None:
        return {'error': 'no dataset with id %r' % dataset_id}
    me = _rec_summary(db, rec)
    my_states = set((me['covers'] or '').split(',')) - {''}
    kt = key_types(db)
    topic_ids = None
    if topic:
        words = [w for w in re.findall(r'[a-z0-9]+', topic.lower()) if len(w) > 2]
        if words:
            q = ' OR '.join('"%s"' % w for w in words)
            topic_ids = {r[0] for r in db.execute('SELECT rowid FROM fts WHERE fts MATCH ? LIMIT 3000', (q,))}
    groups = []
    for k in keys:
        if key_type and k['key_type'] != key_type:
            continue
        if k['key_type'] == 'year':
            continue  # year alone never makes a useful join
        cands = db.execute('''SELECT k.rec, k.field, k.confidence, k.note, k.via, r.popularity, r.states, r.freshness, r.access
                              FROM keys k JOIN records r ON r.rowid = k.rec WHERE k.key_type = ? AND k.rec != ?''', (k['key_type'], rec)).fetchall()
        scored = []
        for crec, field, conf, note, via, pop, states, fresh, access in cands:
            if topic_ids is not None and crec not in topic_ids:
                continue
            st = set((states or '').split(',')) - {''}
            if my_states and st and 'US' not in st and 'US' not in my_states and not (st & my_states):
                continue  # different state: shares the key type but no rows would match
            s = 1.0 + 0.1 * (pop or 0) ** 0.5
            if my_states and st & my_states and 'US' not in my_states:
                s *= 2.0  # same state as the starting dataset
            if 'US' in my_states:
                s *= 3.0 if 'US' in st else 0.3  # a nationwide dataset pairs best with other nationwide data
            if conf in ('name and values', 'Census API', 'name and type'):
                s *= 1.5
            if fresh == 'stale':
                s *= 0.7
            if 'documents_only' in (access or ''):
                s *= 0.3
            scored.append((s, crec, field, conf, note, via))
        scored.sort(key=lambda x: -x[0])
        items, census = [], []
        n_census = sum(1 for x in scored if x[3] == 'Census API')
        for s, crec, field, conf, note, via in scored:
            if len(items) >= limit and len(census) >= 5:
                break
            summ = _rec_summary(db, crec)
            if summ['research_like']:
                continue
            if conf == 'Census API':  # thousands of Census tables share every geography key: keep a few, report the count
                if len(census) < 5:
                    census.append({'id': summ['id'], 'title': summ['title'], 'years': summ['years']})
                continue
            if len(items) >= limit:
                continue
            items.append({**{k2: summ[k2] for k2 in ('id', 'title', 'publisher', 'covers', 'years', 'freshness')},
                          'their_column': field, 'confidence': conf, 'note': note, 'via': via})
        warnings = []
        if k['note']:
            warnings.append('Your column: ' + k['note'])
        if k['key_type'] == 'zip':
            warnings.append('Postal ZIP codes and Census ZCTAs are close but not identical; expect some unmatched rows.')
        if k['key_type'] in ('tract', 'block_group'):
            warnings.append('Census tract boundaries changed in 2020; match 2010-era data to 2010 tracts, or use a Census crosswalk.')
        if k['key_type'] in ('county_fips', 'tract', 'zip', 'state_fips'):
            warnings.append('Store codes as text, not numbers, or leading zeros disappear (01001 becomes 1001).')
        if k['key_type'] == 'latlon':
            warnings.append('Coordinates join by location (point in polygon), not by matching values.')
        groups.append({'key_type': k['key_type'], 'label': k['label'], 'your_column': k['column'], 'confidence': k['confidence'],
                       'example': k['example'], 'joins_on': kt.get(k['key_type'], {}).get('joins_on'), 'total_candidates': len(scored),
                       'datasets': items, 'census_tables': {'count': n_census, 'examples': census} if n_census else None, 'warnings': warnings,
                       'also_via_lookup': [kt[e]['label'] for e in EQUIV.get(k['key_type'], []) if e in kt],
                       'rolls_up_to': [kt[e]['label'] for e in ROLLUP.get(k['key_type'], []) if e in kt]})
    return {'dataset': me, 'keys': keys, 'joins': groups,
            'note': None if keys else 'No join key columns detected for this dataset (or its columns are not listed by the publisher).'}


def search_columns(db, query, limit=20, key_type=None):
    """Columns whose name or description matches, grouped by dataset."""
    words = [w for w in re.findall(r'[a-z0-9]+', query.lower()) if len(w) > 1]
    if not words:
        return {'results': []}
    q = ' AND '.join('"%s"' % w for w in words)
    sql = '''SELECT c.cid, c.rec, c.field, c.name, c.description, c.type, c.label_source, c.key_type, c.example
             FROM cols_fts f JOIN cols c ON c.cid = f.rowid WHERE cols_fts MATCH ? %s
             ORDER BY bm25(cols_fts, 2.0, 3.0, 1.0, 0.5) LIMIT 400'''
    params = [q]
    extra = ''
    if key_type:
        extra = 'AND c.key_type = ?'; params.append(key_type)
    rows = db.execute(sql % extra, params).fetchall()
    if not rows and len(words) > 1:
        rows = db.execute(sql % extra, [' OR '.join('"%s"' % w for w in words)] + params[1:]).fetchall()
    by = {}
    for cid, rec, field, name, desc, ctype, src, kt, ex in rows:
        b = by.setdefault(rec, [])
        if len(b) < 5:
            b.append({'column': field, 'name': name if name != field else None, 'description': (desc or '')[:200] or None,
                      'type': ctype, 'label_source': src, 'key_type': kt, 'example': ex})
    out = []
    for rec, cols in by.items():
        s = _rec_summary(db, rec)
        if s['research_like']:
            continue
        nkeys = [r[0] for r in db.execute('SELECT DISTINCT key_type FROM keys WHERE rec = ? AND key_type != "year"', (rec,))]
        out.append({**{k: s[k] for k in ('id', 'title', 'publisher', 'covers', 'years', 'freshness')}, 'matching_columns': cols,
                    'join_keys': nkeys, '_pop': s['popularity']})
    out.sort(key=lambda x: -(len(x['matching_columns']) + 0.2 * (x['_pop'] ** 0.5) + (1 if x['join_keys'] else 0)))
    for o in out:
        o.pop('_pop')
    return {'query': query, 'results': out[:limit]}


def key_overview(db):
    kt = key_types(db)
    rows = db.execute('SELECT key_type, count(DISTINCT rec) FROM keys GROUP BY key_type ORDER BY 2 DESC').fetchall()
    return [{'key_type': k, 'label': kt.get(k, {}).get('label', k), 'joins_on': kt.get(k, {}).get('joins_on'), 'datasets': n} for k, n in rows]
