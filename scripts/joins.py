"""Column search and join finding over the tables built by build_columns.py.

Used by the web UI, the JSON API and the MCP server.
"""
import json, math, re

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
    from search import nice_title
    return {'id': row[0], 'title': nice_title(d), 'publisher': row[2], 'covers': row[3], 'freshness': row[4], 'access': row[5],
            'years': None if not cy[0] else ('%s' % cy[0] if cy[0] == cy[1] else '%s-%s' % (cy[0], cy[1])),
            'source': d.get('source'), 'research_like': bool(d.get('research_like')), 'popularity': row[6] or 0,
            'data_years': _data_years(d), 'census_kind': (d.get('census') or {}).get('kind'), 'census_src': _census(d)}


def _census(d):
    from search import census_info
    return census_info(d)


def _data_years(d):
    from search import data_years
    ys = data_years(d)
    return None if not ys else ('%d' % ys[0] if len(ys) == 1 else '%d-%d' % (ys[0], ys[-1]))


def _filters(db, rec):
    """{label column: (code column, {label: code}), ...} plus value-type options, from the filters table."""
    if not db.execute("SELECT count(*) FROM sqlite_master WHERE name='filters'").fetchone()[0]:
        return {}, []
    cats, vtypes = {}, []
    for col, code_col, label, code, vt in db.execute('SELECT col, code_col, label, code, value_type FROM filters WHERE rec = ?', (rec,)):
        if vt:
            vtypes.append((code_col or col, code or label, label))
        else:
            cats.setdefault(col, (code_col, {}))[1][label] = code
    return cats, vtypes


def _state_col(db, rec):
    row = db.execute("SELECT field FROM keys WHERE rec = ? AND key_type IN ('state_abbr', 'state_fips', 'state_name') ORDER BY key_type LIMIT 1", (rec,)).fetchone()
    return row[0] if row else None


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


# ---------------- Variables: pick measures from different datasets and find what connects them ----------------
# Key types grouped into "levels" a join can happen at. A finer level can roll up to a coarser one.
LEVEL_OF = {'block_group': 'block group', 'tract': 'census tract', 'county_fips': 'county', 'county_name': 'county (by name)',
            'state_fips': 'state', 'state_abbr': 'state', 'state_name': 'state', 'zip': 'ZIP code', 'place': 'city / place',
            'school_id': 'school or district', 'hospital_id': 'hospital', 'npi': 'clinician'}
ROLLS_UP = {'block group': ['census tract', 'county', 'state'], 'census tract': ['county', 'state'], 'county': ['state'],
            'county (by name)': ['state'], 'city / place': ['state'], 'ZIP code': [], 'school or district': [], 'hospital': [], 'clinician': []}
LEVEL_ORDER = ['block group', 'census tract', 'ZIP code', 'school or district', 'hospital', 'clinician', 'city / place', 'county', 'county (by name)', 'state']


def _rec_keys(db, rec):
    out = {}
    for kt, field, conf, note, via in db.execute('SELECT key_type, field, confidence, note, via FROM keys WHERE rec = ?', (rec,)):
        lvl = LEVEL_OF.get(kt)
        if lvl and lvl not in out:
            out[lvl] = {'key_type': kt, 'column': field, 'confidence': conf, 'note': note, 'via': via}
    has_year = db.execute("SELECT 1 FROM keys WHERE rec = ? AND key_type = 'year'", (rec,)).fetchone() is not None
    return out, has_year


def _reachable(levels):
    r = set(levels)
    for l in levels:
        r |= set(ROLLS_UP.get(l, []))
    return r


def _var_from_id(db, vid):
    kind, rec, rest = vid.split(':', 2)
    rec = int(rec)
    if kind == 'col':
        row = db.execute('SELECT field, name, description, example FROM cols WHERE rec = ? AND field = ?', (rec, rest)).fetchone()
        if not row:
            return None
        label = row[1] if row[1] and row[1] != row[0] else row[0]
        return {'id': vid, 'rec': rec, 'kind': 'column', 'column': row[0], 'label': label, 'description': row[2], 'example': row[3]}
    if kind == 'val':
        row = db.execute('SELECT text FROM vals WHERE vid = ?', (int(rest),)).fetchone()
        if not row:
            return None
        return {'id': vid, 'rec': rec, 'kind': 'value', 'column': None, 'label': row[0],
                'description': 'Rows where a category column equals this value (long-format data: filter first, then use the value column)'}
    return None


def _var_card(db, v, keys=None, has_year=None):
    s = _rec_summary(db, v['rec'])
    if keys is None:
        keys, has_year = _rec_keys(db, v['rec'])
    return {**{k: v[k] for k in ('id', 'kind', 'label', 'column', 'description') if k in v}, 'example': v.get('example'),
            'dataset': {**{k: s[k] for k in ('id', 'title', 'publisher', 'covers', 'years', 'freshness')},
                        **({'data_years': s['data_years'], 'years_note': 'title year is the release year; data collected %s' % s['data_years']} if s['data_years'] else {}),
                        **({'census_source': s['census_src']} if s['census_src'] else {})},
            'levels': sorted(keys, key=lambda l: LEVEL_ORDER.index(l) if l in LEVEL_ORDER else 99), 'has_year_column': has_year}


def search_variables(db, query, picked=(), limit=25):
    """Variables (columns, or values inside long-format data) matching the query. If variables are already picked,
    only variables that can connect to ALL of them are returned, with the level they would join at."""
    words = [w for w in re.findall(r'[a-z0-9]+', query.lower()) if len(w) > 1]
    if not words:
        return {'results': []}
    picked_vars = [v for v in (_var_from_id(db, x) for x in picked) if v]
    shared = None
    picked_states = None
    picked_national = False
    for v in picked_vars:
        picked_national = picked_national or 'US' in (_rec_summary(db, v['rec'])['covers'] or '')
        k, _ = _rec_keys(db, v['rec'])
        shared = _reachable(k) if shared is None else shared & _reachable(k)
        st = set((_rec_summary(db, v['rec'])['covers'] or '').split(',')) - {''}
        if st and 'US' not in st:
            picked_states = st if picked_states is None else picked_states & st
    cands, per_rec = [], {}
    q = ' AND '.join('"%s"' % w for w in words)
    for cid, rec, field, name, desc, kt, ex in db.execute(
            '''SELECT c.cid, c.rec, c.field, c.name, c.description, c.key_type, c.example FROM cols_fts f JOIN cols c ON c.cid = f.rowid
               WHERE cols_fts MATCH ? AND c.key_type IS NULL ORDER BY bm25(cols_fts, 2.0, 3.0, 1.0, 0.5) LIMIT 3000''', (q,)):
        if field in ('NAME', 'GEO_ID', 'ucgid'):
            continue
        per_rec[rec] = per_rec.get(rec, 0) + 1
        if per_rec[rec] > 3:
            continue  # at most 3 columns per dataset, so one wide table doesn't fill the list
        cands.append({'id': 'col:%d:%s' % (rec, field), 'rec': rec, 'kind': 'column', 'column': field,
                      'label': name if name and name != field else field, 'description': desc, 'example': ex})
    if db.execute("SELECT count(*) FROM sqlite_master WHERE name='vals'").fetchone()[0]:
        like = [('%' + w + '%') for w in words]
        sql = 'SELECT vid, text, rowids FROM vals WHERE ' + ' AND '.join(['lower(text) LIKE ?'] * len(like)) + ' LIMIT 200'
        for vid, text, rowids in db.execute(sql, like):
            for rec in json.loads(rowids)[:5]:
                cands.append({'id': 'val:%d:%d' % (rec, vid), 'rec': rec, 'kind': 'value', 'column': None, 'label': text,
                              'description': 'A category value inside the data: filter rows to it, then use the value column'})
    out, seen, hidden = [], set(), 0
    for v in cands:
        if v['id'] in seen or v['id'] in picked:
            continue
        seen.add(v['id'])
        s = _rec_summary(db, v['rec'])
        if s['research_like']:
            continue
        keys, has_year = _rec_keys(db, v['rec'])
        card = _var_card(db, v, keys, has_year)
        if shared is not None:
            common = _reachable(keys) & shared
            st = set((s['covers'] or '').split(',')) - {''}
            if not common or (picked_states and st and 'US' not in st and not (st & picked_states)):
                hidden += 1
                continue
            card['joins_at'] = sorted(common, key=lambda l: LEVEL_ORDER.index(l) if l in LEVEL_ORDER else 99)
        elif not keys:
            card['note'] = 'No join keys detected; this variable cannot be connected to others yet.'
        lab = (v['label'] or '').lower()
        label_fit = sum(1 for w in words if w in lab) / len(words) + (0.4 if lab.startswith(' '.join(words)) else 0) - 0.02 * max(0, len(lab.split()) - 8)  # on-topic, short labels first
        card['_score'] = ((2 if keys else 0) + (1 if v['kind'] == 'value' else 0) + 0.15 * math.log1p(s['popularity'])
                          + (1.0 if 'US' in (s['covers'] or '') else 0) + (1.6 if s['source'] == 'census' else 0) + 1.5 * label_fit
                          + (0.3 if s['freshness'] == 'current' else -0.3 if s['freshness'] == 'stale' else 0)
                          - (1.0 if picked_national and 'US' not in (s['covers'] or '') else 0)
                          - (0.8 if s['source'] == 'census' and re.search(r'\bby\b', s['title'] or '', re.I) else 0)  # cross-tab, e.g. Mortgage Status by Income
                          - (0.6 if s['census_kind'] in ('race_iteration', 'imputation') else 0)
                          + (0.4 if (s['census_src'] or {}).get('survey') == 'ACS 5-year' else 0)  # covers every county and tract
                          - (0.8 if s['source'] == 'census' and 'county' not in keys else 0))  # nationwide picks pair best with nationwide data
        out.append(card)
    out.sort(key=lambda c: -c['_score'])
    for c in out:
        c.pop('_score')
    return {'query': query, 'picked': len(picked_vars), 'shared_levels': sorted(shared, key=lambda l: LEVEL_ORDER.index(l) if l in LEVEL_ORDER else 99) if shared is not None else None,
            'hidden_not_connectable': hidden, 'results': out[:limit]}


def pair_variables(db, ids):
    """How a set of picked variables connects: the best common level, which column to join on in each dataset,
    roll-ups needed, years overlap, and warnings."""
    vars_ = [v for v in (_var_from_id(db, x) for x in ids) if v]
    if len(vars_) < 2:
        return {'error': 'pick at least two variables'}
    info = []
    shared = None
    for v in vars_:
        keys, has_year = _rec_keys(db, v['rec'])
        info.append((v, keys, has_year))
        shared = _reachable(keys) if shared is None else shared & _reachable(keys)
    if not shared:
        return {'variables': [_var_card(db, v, k, y) for v, k, y in info], 'bridge': None,
                'message': 'These variables share no geography or ID that we can detect, so they cannot be joined directly.'}
    ordered = sorted(shared, key=lambda l: LEVEL_ORDER.index(l) if l in LEVEL_ORDER else 99)
    best = ordered[0]
    rows, warnings = [], []
    yrs, geo_ids, fips = [], [], []
    for i, (v, keys, has_year) in enumerate(info):
        card = _var_card(db, v, keys, has_year)
        if best in keys:
            k = keys[best]
            how = {'join_column': k['column'], 'confidence': k['confidence'], 'rollup': None}
            if k.get('note'):
                warnings.append('%s: %s' % (card['dataset']['title'][:60], k['note']))
            if k.get('via') and k['confidence'] == 'Census API':
                how['join_column'] = 'GEO_ID (Census API, request &for=%s:*)' % best.replace('census ', '')
        else:
            finer = next((l for l in LEVEL_ORDER if l in keys and best in ROLLS_UP.get(l, [])), None)
            k = keys.get(finer, {})
            how = {'join_column': k.get('column'), 'confidence': k.get('confidence'),
                   'rollup': 'Aggregate from %s to %s first (sum counts; for rates, weight by population)' % (finer, best)}
        cats, vtypes = _filters(db, v['rec'])
        if v['kind'] == 'value':
            exact = next(((col, cc, m[v['label']]) for col, (cc, m) in cats.items() if v['label'] in m), None)
            if exact and exact[1] and exact[2]:
                how['filter'] = "%s = '%s'  (the row label is \"%s\" in %s)" % (exact[1], exact[2], v['label'][:80], exact[0])
            elif exact:
                how['filter'] = "%s = '%s'" % (exact[0], v['label'][:80])
            else:
                how['filter'] = 'Keep only rows where the category is "%s"' % v['label'][:80]
            d = json.loads(db.execute('SELECT doc FROM records WHERE rowid = ?', (v['rec'],)).fetchone()[0])
            vals = ' '.join(d.get('contains') or []).lower()
            if vtypes:
                how['also_filter'] = 'pick ONE value type or each place appears twice: ' + ' or '.join("%s = '%s' (%s)" % t for t in vtypes[:4])
            elif 'crude' in vals and 'age-adjusted' in vals:
                how['also_filter'] = 'pick ONE value type (age-adjusted is better for comparing places, or crude), or each place appears twice'
        sc = _state_col(db, v['rec'])
        if sc:
            how['state_column'] = sc
        if (how.get('join_column') or '').startswith('GEO_ID'):
            geo_ids.append(i)
        elif how.get('join_column'):
            fips.append(i)
        card['how'] = how
        y = card['dataset'].get('data_years') or card['dataset']['years'] or ''  # collection years beat release years
        m = re.findall(r'\d{4}', y)
        if m:
            yrs.append((int(m[0]), int(m[-1])))
        rows.append(card)
    if len(yrs) == len(rows):
        lo, hi = max(a for a, _ in yrs), min(b for _, b in yrs)
        year_note = 'Years overlap: %d-%d' % (lo, hi) if lo <= hi else 'No overlapping years (%s): compare different years with care' % ', '.join('%d-%d' % p for p in yrs)
    else:
        year_note = 'Some datasets do not state their years; check before comparing.'
    if geo_ids and fips:
        n = {'county': 5, 'census tract': 11, 'state': 2, 'block group': 12, 'ZIP code': 5}.get(best)
        warnings.append('Census GEO_ID looks like 0500000US01001, not 01001: keep the part after "US"%s before joining to plain codes.'
                        % (' (last %d digits)' % n if n else ''))
    if any(c['dataset'].get('data_years') for c in rows):
        warnings.append('Some titles carry a release year, not the data year; years above use the data years where known.')
    if best in ('census tract', 'block group'):
        warnings.append('Census tract boundaries changed in 2020; use matching vintages or a Census crosswalk.')
    if best in ('county', 'census tract', 'ZIP code', 'state'):
        warnings.append('Keep geographic codes as text so leading zeros survive (01001, not 1001).')
    if best == 'county (by name)':
        warnings.append('Joining on county names: match on state + name and expect spelling differences.')
    if all(y for _, _, y in info):
        warnings.append('Every dataset has a year column: join on year too, or pick one year from each.')
    return {'variables': rows, 'bridge': {'level': best, 'other_levels': ordered[1:]}, 'years': year_note, 'warnings': warnings,
            'caution': 'Linked values show areas side by side. A relationship between area averages does not show cause, or that it holds for individuals.'}
