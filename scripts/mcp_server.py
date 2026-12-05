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
    if p.get('geo'):
        fit['geography'] = ['yes', '%s level' % p['geo']] if p['geo'] in lv else (['no', 'has %s level, not %s' % (', '.join(lv[:3]), p['geo'])] if lv else ['unknown', 'level not stated'])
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


def _compact(r, why, query='', p=None):
    cy = r.get('coverage_years') or [None, None]
    out = {
        'id': r['id'],
        'title': r['display_title'],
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
        stems = {w[:5] for w in re.findall(r'[a-z]+', query.lower()) if len(w) >= 4}
        hit = [v for v in r['contains'] if stems & {w[:5] for w in re.findall(r'[a-z]+', v.lower()) if len(w) >= 4}]
        rest = [v for v in r['contains'] if v not in hit and len(v) > 3 and not re.fullmatch(r'(yes|no|excellent|good|fair|poor|other|unknown)', v.lower())]
        out['contains'] = (hit + rest)[:8]
    if r.get('research_like'):
        out['note'] = 'Looks like data from a single research study, not an ongoing data series.'
    out['kind'] = kind_of(r)
    if p is not None:
        out['fit'] = fit_check(r, query, p)
    return out


@server.tool()
def search_datasets(query: str, state: str | None = None, level: str | None = None,
                    year_from: int | None = None, year_to: int | None = None, limit: int = 5) -> str:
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

    Returns JSON: what the query was understood as, how many results filters removed, and ranked results
    with coverage, freshness, access type, why each matched, a 'kind' (survey estimates, administrative records,
    environmental monitoring, research study...) and a 'fit' checklist (topic, geography, place, time, access) to compare results. 'found_inside_data' lists extra datasets whose
    titles don't mention the topic but whose contents do (e.g. a health survey with an asthma measure): check them too.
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
        'hidden_by_filters': hidden,
        'results': [_compact(h['record'], h['why'], query, p) for h in hits],
    }
    if inside:
        res['found_inside_data'] = [_compact(h['record'], h['why'], query, p) for h in inside]
    if not hits:
        res['note'] = 'No matching datasets. Try broader words, drop a filter, or tell the user none was found.'
    return json.dumps(res, ensure_ascii=False)


@server.tool()
def get_dataset(id: str) -> str:
    """Full details for one dataset from search_datasets: description, coverage, columns, links and caveats.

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
        'title': r['display_title'],
        'original_title': r['title'] if r['title'] != r['display_title'] else None,
        'publisher': r.get('publisher'),
        'source': r['source'],
        'description': (r.get('description') or '')[:1500],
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
        'census_table': (r.get('census') or {}).get('table'),
        'census_universe': (r.get('census') or {}).get('universe'),
        'census_products': (r.get('census') or {}).get('products'),
        'provenance': r.get('derived'),
        'caveats': [c for c in [
            'Documents only (PDF or web page); may not contain downloadable data.' if 'documents_only' in (r.get('access') or []) else None,
            'Not updated in 3+ years.' if r.get('freshness') == 'stale' else None,
            'Census API: data values are fetched per variable from the API.' if r['source'] == 'census' else None,
        ] if c] or None,
    }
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


if __name__ == '__main__':
    server.run('stdio')
