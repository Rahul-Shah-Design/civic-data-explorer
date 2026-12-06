"""MCP server: lets AI agents (Claude Desktop, Claude Code, etc.) search the civic data index.

Run (Claude Desktop starts it for you; see README):
  python scripts/mcp_server.py index/search.db

Tools:
  search_datasets  find public datasets for a plain-language question, with optional filters
  get_dataset      full details for one result: description, columns, coverage, access links, caveats
"""
import json, os, re, sys
os.environ.setdefault('HF_HUB_DISABLE_SYMLINKS_WARNING', '1')
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import search as S
import joins as J
from mcp.server.mcpserver import MCPServer

DB_PATH = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith('--') else os.path.join(HERE, '..', 'index', 'search.db')
# --keyword-only: plain keyword search over the same catalog (a stand-in for a basic catalog MCP, used in evals)
MODE = 'keyword' if '--keyword-only' in sys.argv else 'hybrid'
db = S.open_db(DB_PATH)
_model = None


def model():
    global _model
    has_vec = db.execute('SELECT count(*) FROM vec').fetchone()[0] > 0
    if _model is None and has_vec:
        from fastembed import TextEmbedding
        _model = TextEmbedding(db.execute("SELECT v FROM meta WHERE k='model'").fetchone()[0])
    return _model


INSTRUCTIONS = """Search index of ~108,000 US public datasets (data.gov federal/state/city records, Census API tables,
city and state open data portals). Use it to FIND the right dataset; it does not return the data values themselves.
Typical flow: search_datasets (or search_columns to find a specific column) -> get_dataset for columns and links ->
find_joinable to combine it with other datasets on county FIPS, ZIP, tract and other keys -> fetch the data.
Results carry provenance: fields marked rule:* were inferred by rules, not stated by the publisher.
If nothing fits, say so plainly. Never invent dataset names or URLs."""

server = MCPServer(name='civic-data-explorer', instructions=INSTRUCTIONS)

LEVELS = ['national', 'state', 'county', 'city', 'tract', 'block group', 'zip code', 'school district',
          'congressional district', 'metro area', 'neighborhood / ward', 'address / point']


kind_of, fit_check = S.kind_of, S.fit_check


def _compact(r, why, query='', p=None):
    cy = r.get('coverage_years') or [None, None]
    out = {
        'id': r['id'],
        'title': S.nice_title(r),
        'publisher': r.get('publisher'),
        'covers': 'all states' if r.get('states') == ['US'] else (', '.join(r.get('states') or []) or 'unknown'),
        'levels': r.get('geo_levels') or [],
        'years': 'not listed by publisher' if not cy[0] else (str(cy[0]) if cy[0] == cy[1] else '%s-%s' % (cy[0], cy[1])),
        'freshness': r.get('freshness'),
        'access': ['not listed by publisher'] if r.get('access') == ['unknown'] else r.get('access'),
        'why': why,
    }
    if r.get('series_count', 1) > 1:
        out['grouped_files'] = r['series_count']
    if r.get('map_type'):
        out['map_data'] = r['map_type']
    if r.get('columns'):
        out['column_count'] = len(r['columns'])
    if r.get('contains'):
        # values that match the question first (e.g. 'Current asthma among adults'), then the rest
        stems = {w[:5] for w in re.findall(r'[a-z]+', query.lower()) if len(w) >= 4 and w not in GENERIC}
        hit = [v for v in r['contains'] if stems & {w[:5] for w in re.findall(r'[a-z]+', v.lower()) if len(w) >= 4}]
        rest = [v for v in r['contains'] if v not in hit and len(v) > 3 and not re.fullmatch(r'(yes|no|excellent|good|fair|poor|other|unknown)', v.lower())]
        out['contains'] = (hit + rest)[:8]
        out['contains_match'] = hit[:3]
    if r.get('research_like'):
        out['note'] = 'Looks like data from a single research study, not an ongoing data series.'
    out['kind'] = kind_of(r)
    ci = S.census_info(r)
    if ci:
        out['census'] = '%s %s' % (ci['survey'], ci['years'])
    dy = S.data_years(r)
    if dy:
        out['data_years'] = '%d-%d' % (dy[0], dy[-1]) if len(dy) > 1 else str(dy[0])
    nr = _newer_release(r)
    if nr:
        out['newer_release'] = nr
    if p is not None:
        out['fit'] = fit_check(r, query, p)
    return out


def clean_desc(t, n):
    """Strip HTML and cut at a sentence end instead of mid-word."""
    import html
    t = html.unescape(re.sub(r'<[^>]+>', ' ', t or ''))
    t = re.sub(r'\s+', ' ', t).strip()
    if len(t) <= n:
        return t
    cut = t[:n]
    end = max(cut.rfind('. '), cut.rfind('.\n'))
    return (cut[:end + 1] if end > n * 0.5 else cut.rsplit(' ', 1)[0] + '...')


GENERIC = {'adult', 'adults', 'rate', 'rates', 'county', 'counties', 'state', 'states', 'data', 'among', 'years', 'people', 'total',
           'number', 'percent', 'level', 'city', 'cities', 'with', 'from', 'by', 'level'}


def _key_notes(id):
    """Join-key caveats found while indexing columns (mixed geographic levels, 3-digit county codes...)."""
    try:
        return sorted({'%s: %s' % (f, n) for f, n in db.execute(
            'SELECT k.field, k.note FROM keys k JOIN records r ON r.rowid = k.rec WHERE r.id = ? AND k.note IS NOT NULL', (id,))})
    except Exception:
        return []


def _filter_block(id):
    """Exact filter values with their codes, e.g. measureid: CASTHMA = Current Asthma."""
    if not db.execute("SELECT count(*) FROM sqlite_master WHERE name='filters'").fetchone()[0]:
        return None
    out = {}
    for col, code_col, label, code in db.execute('SELECT f.col, f.code_col, f.label, f.code FROM filters f JOIN records r ON r.rowid = f.rec WHERE r.id = ?', (id,)):
        key = '%s (label in %s)' % (code_col, col) if code_col else col
        out.setdefault(key, []).append('%s = %s' % (code, label[:70]) if code else label[:70])
    return {k: v[:60] for k, v in out.items()} or None


def _newer_release(r):
    """Same series, newer release ('County Data 2024 release' when this is 2023): {id, title} of the newest."""
    t = S.nice_title(r)
    m = re.search(r'\b((?:19|20)\d\d)\s+release\b', t, re.I)
    if not m:
        return None
    best = None
    for rid, doc in db.execute('SELECT id, doc FROM records WHERE display_title = ? AND publisher = ? AND id != ?',
                               (r.get('display_title'), r.get('publisher'), r['id'])):
        o = json.loads(doc)
        m2 = re.search(r'\b((?:19|20)\d\d)\s+release\b', o.get('title') or '', re.I)
        if m2 and int(m2.group(1)) > int(m.group(1)) and (not best or int(m2.group(1)) > best[0]):
            best = (int(m2.group(1)), rid, o.get('title'))
    for ex in r.get('series_examples') or []:  # releases grouped into this record
        m2 = re.search(r'\b((?:19|20)\d\d)\s+release\b', ex, re.I)
        if m2 and int(m2.group(1)) > int(m.group(1)) and (not best or int(m2.group(1)) > best[0]):
            best = (int(m2.group(1)), None, ex)
    if not best:
        return None
    return {'id': best[1], 'title': best[2]} if best[1] else {'title': best[2], 'note': 'grouped under this id; the publisher page lists every release'}


def _slim(c):
    """Short form of a result for agents: everything needed to choose, nothing else."""
    fit = c.get('fit') or {}
    marks = {'yes': 'yes', 'no': 'NO', 'likely': 'likely', 'maybe': '?', 'unknown': '?', 'info': ''}
    fit_s = '; '.join('%s: %s%s' % (k, (marks.get(v[0], '') + ' ') if marks.get(v[0]) else '', v[1]) for k, v in fit.items())
    out = {'id': c['id'], 'title': c['title'], 'publisher': c.get('publisher'), 'kind': c.get('kind'), 'fit': fit_s}
    inside = [v for v in (c.get('contains_match') or []) if len(v) <= 60][:3]  # only values that match the question
    if inside:
        out['inside'] = inside
    for k in ('census', 'data_years', 'newer_release', 'note'):
        if c.get(k):
            out[k] = c[k]
    return out


def _dedupe(hits):
    """One result per underlying download (the same ArcGIS item is often listed under 2-3 titles)."""
    seen, out = set(), []
    for h in hits:
        u = (S.url_of(h['record']) or '').split('?')[0].rstrip('/').lower()
        m = re.search(r'[0-9a-f]{32}', u)  # ArcGIS item id: /maps/<id> and /datasets/<id>_0 are the same data
        u = m.group(0) if m else None  # other URLs are often shared landing pages, not the data itself
        if u and u in seen:
            continue
        seen.add(u); out.append(h)
    return out


@server.tool()
def search_datasets(query: str, state: str | None = None, level: str | None = None,
                    year_from: int | None = None, year_to: int | None = None, limit: int = 5, detail: bool = False) -> str:
    """Find US public datasets that can answer a question, in plain language.

    Args:
        query: What the data should be about, in everyday words, e.g. "asthma rates", "evictions",
            "restaurant inspections". Place, years and level can be in the query or in the filters.
        state: Two-letter state code to restrict results, e.g. "OH". National datasets that cover all
            states are still included.
        level: Geographic detail needed: national, state, county, city, tract, block group, zip code,
            school district, congressional district, metro area, neighborhood / ward, address / point.
        year_from: Earliest year the data should cover.
        year_to: Latest year the data should cover.
        limit: Number of results, 1 to 20 (default 5).
        detail: false (default) returns a short form per result: id, title, publisher, kind, a one-line fit
            summary (topic, geography, place, time, access) and up to 3 values found inside the data.
            true adds levels, years, freshness, access lists and match reasons.

    Returns JSON: what the query was understood as, how many results filters removed, and ranked results
    with coverage, freshness, access type, why each matched, a 'kind' (survey estimates, administrative records,
    environmental monitoring, research study...) and a 'fit' checklist (topic, geography, place, time, access) to compare results. 'found_inside_data' lists extra datasets whose
    titles don't mention the topic but whose contents do (e.g. a health survey with an asthma measure); only with detail=true.
    Use get_dataset(id) for details.
    """
    if level and level not in LEVELS:
        return json.dumps({'error': 'unknown level %r' % level, 'valid_levels': LEVELS})
    years = (year_from or 1900, year_to or 2026) if (year_from or year_to) else None
    ov = {'state': state.upper() if state else None, 'geo': level, 'years': years}
    p, hits, hidden, inside = S.search(db, query, max(1, min(limit, 20)), MODE, model() if MODE != 'keyword' else None, ov)
    if MODE == 'keyword':
        inside = []
    res = {
        'understood': {k: v for k, v in {'state': p['state'], 'level': p['geo'], 'years': p['years'],
                                          'wants_map_data': p['map'] or None}.items() if v},
        'hidden_by_filters': ({'count': hidden, 'because': p.get('hidden_reasons')} if hidden else 0),
        'results': [_compact(h['record'], h['why'], query, p) for h in _dedupe(hits)],
    }
    if inside:
        res['found_inside_data'] = [_compact(h['record'], h['why'], query, p) for h in inside]
    if not detail:
        res['results'] = [_slim(c) for c in res['results']]
        if res.get('found_inside_data'):
            n = len(res.pop('found_inside_data'))
            res['more'] = '%d more datasets mention this topic only inside their values; call again with detail=true to see them' % n
        if not res['hidden_by_filters']:
            res.pop('hidden_by_filters')
    if not hits:
        res['note'] = 'No matching datasets. Try broader words, drop a filter, or tell the user none was found.'
    return json.dumps(res, ensure_ascii=False)


def _long_format_warning(r):
    """Long-format health data often repeats each row per value type (crude vs age-adjusted, percent vs count)."""
    cols = {(c.get('field') or '').lower() for c in (r.get('columns') or [])}
    vals = ' '.join(r.get('contains') or []).lower()
    typecol = next((c for c in cols if re.fullmatch(r'data_?value_?type(id)?|datavaluetype(id)?|value_?type|measure_?type|stat_?type|estimate_?type', c)), None)
    if typecol or ('crude' in vals and 'age-adjusted' in vals):
        return ('Rows repeat for each value type (e.g. crude vs age-adjusted%s). Filter on %s before joining or summing, '
                'or every place appears more than once.' % (', percent vs count' if 'number' in vals or 'count' in vals else '', ('`%s`' % typecol) if typecol else 'the value-type column'))
    return None


@server.tool()
def get_dataset(id: str, detail: bool = False) -> str:
    """Details for one dataset from search_datasets: description, coverage, columns, links and caveats.
    detail=false (default) trims to the first 25 columns and 2 sample rows; detail=true returns everything.

    Args:
        id: The id from a search_datasets result, e.g. "dg:places-local-data-for-better-health-county-data".
    """
    row = db.execute('SELECT doc FROM records WHERE id = ?', (id,)).fetchone()
    if not row:
        return json.dumps({'error': 'no dataset with id %r; use an id from search_datasets' % id})
    r = json.loads(row[0])
    cy = r.get('coverage_years') or [None, None]
    cols = r.get('columns') or []
    out = {
        'id': r['id'],
        'title': S.nice_title(r),
        'original_title': r['title'] if r['title'] != r['display_title'] else None,
        'publisher': r.get('publisher'),
        'source': r['source'],
        'description': clean_desc(r.get('description'), 1500),
        'covers': r.get('states'),
        'levels': r.get('geo_levels'),
        'years': cy if cy[0] else None,
        'last_updated_year': r.get('last_modified_year'),
        'freshness': r.get('freshness'),
        'access': r.get('access'),
        'formats': r.get('formats'),
        'url': S.url_of(r),
        'map_data': r.get('map_type'),
        'grouped_files': r.get('series_count') if r.get('series_count', 1) > 1 else None,
        'example_files': r.get('series_examples') or None,
        'columns': [{k: v for k, v in {'field': c.get('field'), 'name': c.get('name'), 'description': c.get('description'),
                                        'type': c.get('type')}.items() if v} for c in cols[:60]] or None,
        'more_columns': max(0, len(cols) - 60) or None,
        'socrata_api': ('https://%s/resource/%s.json' % (r['socrata_domain'], r['socrata_id'])) if r.get('socrata_id') else None,
        'contains': (r.get('contains') or [])[:40] or None,
        'sample_rows': r.get('sample_rows'),
        'data_years': S.data_years(r),
        'census_source': S.census_info(r),
        'newer_release': _newer_release(r),
        'filters': _filter_block(id),
        'census_table': (r.get('census') or {}).get('table'),
        'census_universe': (r.get('census') or {}).get('universe'),
        'census_products': (r.get('census') or {}).get('products'),
        'provenance': r.get('derived'),
        'caveats': [c for c in [
            'Documents only (PDF or web page); may not contain downloadable data.' if 'documents_only' in (r.get('access') or []) else None,
            'Not updated in 3+ years.' if r.get('freshness') == 'stale' else None,
            'Census API: data values are fetched per variable from the API.' if r['source'] == 'census' else None,
            _long_format_warning(r),
            'Title year is the release year; data collected %s.' % '-'.join(map(str, sorted({S.data_years(r)[0], S.data_years(r)[-1]}))) if S.data_years(r) else None,
            *_key_notes(r['id']),
        ] if c] or None,
    }
    if not detail:
        out['description'] = clean_desc(r.get('description'), 600)
        out['columns'] = [{'field': c.get('field'), **({'name': c['name']} if c.get('name') and c.get('name') != c.get('field') else {}),
                           **({'about': c['description'][:90]} if c.get('description') else {})} for c in (out.get('columns') or [])[:25]] or None
        out['more_columns'] = max(0, len(r.get('columns') or []) - 25) or None
        out['sample_rows'] = [{k: (str(v)[:40]) for k, v in list(row.items())[:12]} for row in (out.get('sample_rows') or [])[:2]] or None
        out['contains'] = None if out.get('filters') else ((out.get('contains') or [])[:12] or None)  # filters already list the values
        for k in ('provenance', 'census_products', 'example_files'):
            out.pop(k, None)
    return json.dumps({k: v for k, v in out.items() if v not in (None, [], {})}, ensure_ascii=False)


@server.tool()
def search_columns(query: str, key_type: str | None = None, limit: int = 15) -> str:
    """Find datasets that have a column about something, e.g. "median rent", "asthma", "eviction date".

    Searches column names and descriptions (official dictionaries, Census variable labels, file headers),
    not dataset titles. Returns datasets with their matching columns, an example value, and the join keys
    each dataset has (county FIPS, ZIP, census tract...).

    Args:
        query: Words describing the column you need.
        key_type: Optional: only columns that are this kind of join key (county_fips, zip, tract, state_fips,
            state_abbr, school_id, hospital_id, npi, latlon, place, county_name, year).
        limit: Number of datasets, 1 to 30.
    """
    if not J.has_tables(db):
        return json.dumps({'error': 'column index not built; run scripts/build_columns.py'})
    return json.dumps(J.search_columns(db, query, max(1, min(limit, 30)), key_type), ensure_ascii=False)


@server.tool()
def find_joinable(id: str, key_type: str | None = None, topic: str | None = None, limit: int = 10) -> str:
    """Find datasets you can join with this one, through shared key columns (county FIPS, ZIP, tract, IDs...).

    For each join key in the dataset: which column to join on, an example value, datasets that have the same
    kind of key (and their column), how many Census tables also join on it, and warnings (leading zeros,
    ZIP vs ZCTA, tract vintages, mixed geographic levels).

    Args:
        id: Dataset id from search_datasets or search_columns.
        key_type: Optional: only this key (e.g. county_fips).
        topic: Optional: only partner datasets about this, e.g. "income", "air quality".
        limit: Partner datasets per key, 1 to 30.
    """
    if not J.has_tables(db):
        return json.dumps({'error': 'column index not built; run scripts/build_columns.py'})
    return json.dumps(J.find_joinable(db, id, key_type, topic, max(1, min(limit, 30))), ensure_ascii=False)


@server.tool()
def find_variables(query: str, picked: list[str] | None = None, limit: int = 15) -> str:
    """Find variables (a column, or a measure stored as a value inside long-format data such as CDC PLACES'
    "Current asthma among adults") across all datasets. Pass the ids of variables already picked to get only
    variables that can be joined with ALL of them, and the geographic level they would join at.

    Args:
        query: What the variable measures, e.g. "asthma", "median household income", "eviction filings".
        picked: Variable ids already chosen (from earlier find_variables results).
        limit: 1 to 30.
    """
    if not J.has_tables(db):
        return json.dumps({'error': 'column index not built; run scripts/build_columns.py'})
    return json.dumps(J.search_variables(db, query, picked or [], max(1, min(limit, 30))), ensure_ascii=False)


@server.tool()
def connect_variables(ids: list[str]) -> str:
    """Explain how two or more variables (ids from find_variables) can be joined: the finest shared level
    (tract, county, state, ZIP...), the column to join on in each dataset, filters for long-format data,
    roll-ups needed, overlapping years, and format warnings.

    Args:
        ids: Two or more variable ids.
    """
    if not J.has_tables(db):
        return json.dumps({'error': 'column index not built; run scripts/build_columns.py'})
    return json.dumps(J.pair_variables(db, ids), ensure_ascii=False)


if __name__ == '__main__':
    server.run('stdio')
