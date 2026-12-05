"""Build the column index and join keys inside search.db (no embeddings, about a minute).

Usage: python scripts/build_columns.py index/search.db

Creates:
  cols       one row per column of every dataset: field, plain name, description, type, label source,
             and key_type when the column is a join key (county FIPS, ZIP, census tract, school ID...)
  cols_fts   keyword index over column names and descriptions ("which datasets have a column for rent?")
  keys       one row per (dataset, key type): the column to join on, how sure we are, and format notes

Key detection uses the column name and, where we peeked inside the file, the actual sample values.
Census tables have no key columns of their own; they get keys from the geography levels the Census API
returns (state, county, tract...), joined on the FIPS / GEOID codes the API adds to every response.
"""
import json, re, sqlite3, sys

# key_type: (label shown to people, what to join on)
KEY_TYPES = {
    'state_fips': ('State FIPS code', '2-digit state code, e.g. 39 = Ohio'),
    'state_abbr': ('State abbreviation', '2-letter postal code, e.g. OH'),
    'state_name': ('State name', 'Full state name, e.g. Ohio'),
    'county_fips': ('County FIPS code', '5-digit state+county code, e.g. 39049 = Franklin County, OH'),
    'county_name': ('County name', 'County name as text; needs the state too'),
    'tract': ('Census tract (GEOID)', '11-digit state+county+tract code'),
    'block_group': ('Census block group (GEOID)', '12-digit code'),
    'zip': ('ZIP code', '5-digit ZIP code'),
    'place': ('City / place', 'City or place name, or 7-digit place FIPS'),
    'latlon': ('Latitude / longitude', 'Point coordinates; join by spatial match, not by value'),
    'school_id': ('School or district ID (NCES)', 'NCES school (12-digit) or district (7-digit) ID'),
    'hospital_id': ('Hospital / provider ID (CMS CCN)', '6-character CMS Certification Number'),
    'npi': ('Clinician ID (NPI)', '10-digit National Provider Identifier'),
    'year': ('Year', 'Calendar or fiscal year; a time key, usually combined with a place key'),
}

STATE_NAMES = set('alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois indiana iowa kansas '
                  'kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska nevada ohio oklahoma oregon '
                  'pennsylvania tennessee texas utah vermont virginia washington wisconsin wyoming'.split()) | {
                  'new hampshire', 'new jersey', 'new mexico', 'new york', 'north carolina', 'north dakota', 'rhode island', 'south carolina',
                  'south dakota', 'west virginia', 'district of columbia', 'puerto rico'}
ABBR = set('AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR GU VI AS MP US'.split())

N = lambda s: re.sub(r'[^a-z0-9]+', '_', (s or '').lower()).strip('_')
CENSUS_LEVEL_KEYS = {'state': 'state_fips', 'county': 'county_fips', 'tract': 'tract', 'block group': 'block_group', 'zip code': 'zip', 'city': 'place'}


def values_of(field, samples):
    return [str(r.get(field)).strip() for r in samples if r.get(field) not in (None, '')]


def classify(field, name, ctype, samples, title=''):
    """Return (key_type, confidence, note) or None."""
    f, n = N(field), N(name)
    if (field or '').startswith(':@'):
        return None  # Socrata's internal computed columns
    both = f + ' ' + n
    t = (ctype or '').lower()
    v = values_of(field, samples)
    digits = [x for x in v if re.fullmatch(r'\d+(\.0)?', x)]
    lens = {len(x.split('.')[0]) for x in digits}
    has_vals = bool(v)

    def conf(ok_by_values):
        if not has_vals:
            return 'name only'
        return 'name and values' if ok_by_values else None

    state_codes = {'%02d' % i for i in list(range(1, 57)) + [60, 66, 69, 72, 78]}
    if digits and len(digits) == len(v) and not re.search(r'zip|postal|zcta|phone|account|permit|case|license', f) and re.search(r'(^|_)(id|code|fips|geoid|geo_id|loc|location_?id|locationid|geocode|geo)($|_)|fips|geoid', f):
        padded = [x.split('.')[0] for x in digits]
        if all(len(x) == 5 and x[:2] in state_codes for x in padded):
            return 'county_fips', 'values', 'Recognized from its values (5-digit state+county codes), not its name.'
        if all(len(x) == 11 and x[:2] in state_codes for x in padded):
            return 'tract', 'values', 'Recognized from its values (11-digit tract GEOIDs), not its name.'
        if all(len(x) == 2 and x in state_codes for x in padded) and re.search(r'state|st_|fips', f):
            return 'state_fips', 'values', None
    if re.fullmatch(r'(location_?id|locationid|geo_?id|geoid|fips_?code|geo_?code|area_?code|fips)', f):
        padded = [x.split('.')[0] for x in digits]
        if any(len(x) == 11 and x[:2] in state_codes for x in padded):
            return 'tract', 'values', 'Mixed geographic levels in this column: filter to tract rows before joining.' if len(set(map(len, padded))) > 1 else None
        if any(len(x) == 5 and x[:2] in state_codes for x in padded):
            return 'county_fips', 'values', 'Mixed geographic levels in this column (e.g. national, state and county rows): filter to county rows before joining.' if len(set(map(len, padded))) > 1 else None
        if not has_vals and 'county' in (title or '').lower():
            return 'county_fips', 'name only', 'Probably county FIPS codes (dataset is county-level); check the values.'
    if t in ('point', 'location') or re.search(r'(^|_)(lat|latitude)($|_)', f) or re.search(r'(^|_)(lon|lng|long|longitude)($|_)', f) or f in ('the_geom', 'geocoded_column', 'location_1'):
        return 'latlon', 'name and type' if t in ('point', 'location') else 'name only', None
    if re.search(r'(^|_)npi($|_)', both):
        c = conf(all(len(x) == 10 for x in digits) and digits)
        return ('npi', c, None) if c else None
    if re.search(r'(^|_)(ccn|cms_certification|provider_(id|number)|facility_id|medicare_provider)', both) and 'hospital' in both or re.search(r'(^|_)ccn($|_)', f):
        return 'hospital_id', conf(True), None
    if re.search(r'nces|(^|_)(ncessch|leaid|st_?leaid|school_?id)($|_)', both) and not re.search(r'allowance|circumstance', both):
        return 'school_id', conf(True), None
    if re.search(r'block_?group|(^|_)bg_?geoid', both):
        return 'block_group', conf(lens <= {12} and digits), None
    if re.search(r'(^|_)(census_?)?tract(_?(id|code|geoid|fips|number|no))?($|_)|(^|_)geoid(10|20)?($|_)', both):
        if digits and lens <= {11}:
            return 'tract', 'name and values', None
        if digits and lens <= {10}:
            return 'tract', 'name and values', 'Codes look 10 digits long: the leading zero was probably dropped; pad to 11.'
        if digits and lens <= {5} and 'geoid' in f:
            return 'county_fips', 'name and values', None
        if digits and max(lens) <= 7:
            return 'tract', 'name and values', 'Tract number only (not a full GEOID); needs state and county codes to join.'
        return ('tract', 'name only', None) if not has_vals else None
    if re.search(r'zip|zcta|postal', both):
        if not has_vals or (digits and lens <= {5, 9, 10}) or all(re.fullmatch(r'\d{5}(-\d{4})?', x) for x in v):
            note = 'ZCTAs (Census ZIP areas) are close to, but not the same as, postal ZIP codes.' if 'zcta' in both else None
            if digits and 4 in lens:
                note = 'Some codes are 4 digits: leading zeros were dropped; pad to 5.'
            return 'zip', conf(True), note
        return None
    if re.search(r'state_?fips|statefp|(^|_)st_?fips', both):
        return 'state_fips', conf(not digits or lens <= {1, 2}), ('Some codes are 1 digit: pad to 2.' if 1 in lens else None)
    if re.search(r'(county|cnty|co)_?fips|fips_?(county|cnty|code)?$|^fips$|countyfips|stcofips|county_?code', both):
        if not has_vals or (digits and lens <= {4, 5}):
            note = 'Some codes are 4 digits: the leading zero was dropped; pad to 5.' if 4 in lens else None
            return 'county_fips', conf(True), note
        if digits and lens <= {1, 2, 3}:
            return 'county_fips', 'name and values', '3-digit county code only; combine with the state FIPS code to join.'
    if re.fullmatch(r'(\w+_)?(state|st|stateabbr|state_abbr|state_code|locationabbr|state_abbreviation|state_name)', f) and not re.search(r'district|house|senate|agency|license|status|statement|street', f):
        if has_vals and all(x.upper() in ABBR for x in v):
            return 'state_abbr', 'name and values', None
        if has_vals and all(x.lower() in STATE_NAMES for x in v):
            return 'state_name', 'name and values', None
        if has_vals and digits and lens <= {1, 2} and all(1 <= int(float(x)) <= 78 for x in digits):
            return 'state_fips', 'name and values', ('Some codes are 1 digit: pad to 2.' if 1 in lens else None)
        if not has_vals:
            return 'state_abbr', 'name only', 'Could be a state name or abbreviation; check the values.'
        return None
    location_like = 'location' in f
    if f in ('locationname', 'location_name') and 'county' in (title or '').lower():
        return 'county_name', 'name only', 'County names (dataset title says county-level); join together with the state.'
    if re.fullmatch(r'(\w+_)?(county|county_name|countyname|cnty_name|county_desc|locationname|location_name)', f) and (
            not location_like or any(re.search(r'county|parish', x, re.I) for x in v)):
        if has_vals and digits and lens <= {4, 5}:
            return 'county_fips', 'name and values', ('Some codes are 4 digits: pad to 5.' if 4 in lens else None)
        return 'county_name', conf(not digits), 'Names vary ("St. Louis" vs "Saint Louis"); join together with the state.'
    if re.fullmatch(r'(\w+_)?(city|municipality|place_name|town|city_name|placename)', f):
        return 'place', conf(not digits or lens <= {7}), 'City names vary in spelling; join together with the state.'
    if re.fullmatch(r'(year|yr|fiscal_year|fy|data_year|survey_year|report_year|calendar_year|reporting_year|school_year|tax_year)', f):
        if not has_vals or (digits and lens <= {4}):
            return 'year', conf(True), None
    return None


def main():
    db = sqlite3.connect(sys.argv[1])
    db.executescript('''
    DROP TABLE IF EXISTS cols; DROP TABLE IF EXISTS cols_fts; DROP TABLE IF EXISTS keys; DROP TABLE IF EXISTS key_types;
    CREATE TABLE cols (cid INTEGER PRIMARY KEY, rec INTEGER, field TEXT, name TEXT, description TEXT, type TEXT, label_source TEXT,
                       key_type TEXT, key_confidence TEXT, key_note TEXT, example TEXT);
    CREATE VIRTUAL TABLE cols_fts USING fts5(field, name, description, dataset, content='', tokenize='porter unicode61');
    CREATE TABLE keys (rec INTEGER, key_type TEXT, field TEXT, confidence TEXT, note TEXT, via TEXT, PRIMARY KEY (rec, key_type, field));
    CREATE INDEX keys_type ON keys(key_type);
    CREATE TABLE key_types (key_type TEXT PRIMARY KEY, label TEXT, joins_on TEXT);
    ''')
    db.executemany('INSERT INTO key_types VALUES (?,?,?)', [(k, a, b) for k, (a, b) in KEY_TYPES.items()])
    n_cols = n_keys = 0
    rows = db.execute('SELECT rowid, doc FROM records').fetchall()
    for rec, doc in rows:
        r = json.loads(doc)
        samples = r.get('sample_rows') or []
        cols = r.get('columns') or []
        title = r.get('display_title') or ''
        if r.get('source') == 'census':
            for lvl in r.get('geo_levels') or []:
                k = CENSUS_LEVEL_KEYS.get(lvl)
                if k:
                    db.execute('INSERT OR IGNORE INTO keys VALUES (?,?,?,?,?,?)', (rec, k, 'GEO_ID', 'Census API', None,
                               'Census API adds geography codes (state, county, tract...) to every response; request &for=%s:*' % lvl.replace(' ', '%20')))
                    n_keys += 1
        for c in cols[:400]:
            field, name = c.get('field') or c.get('name') or '', c.get('name') or c.get('field') or ''
            if not field:
                continue
            k = None if r.get('source') == 'census' else classify(field, name, c.get('type'), samples, title)
            ex = next(iter(values_of(field, samples)), None)
            db.execute('INSERT INTO cols (rec, field, name, description, type, label_source, key_type, key_confidence, key_note, example) VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (rec, field, name, c.get('description'), c.get('type'), c.get('label_source'), k and k[0], k and k[1], k and k[2], ex))
            cid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
            if r.get('source') != 'census' or len(cols) < 60:  # skip indexing thousands of Census count variables by name
                db.execute('INSERT INTO cols_fts(rowid, field, name, description, dataset) VALUES (?,?,?,?,?)',
                           (cid, field, name, (c.get('description') or '')[:400], title))
            n_cols += 1
            if k:
                db.execute('INSERT OR IGNORE INTO keys VALUES (?,?,?,?,?,?)', (rec, k[0], field, k[1], k[2], 'column'))
                n_keys += 1
    db.commit()
    print('columns', n_cols, '| key links', n_keys)
    for kt, cnt in db.execute('SELECT key_type, count(DISTINCT rec) FROM keys GROUP BY key_type ORDER BY 2 DESC'):
        print('  %-12s %6d datasets' % (kt, cnt))


if __name__ == '__main__':
    main()
