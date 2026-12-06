"""Load filter codes (Measure label -> MeasureId code, value types) into search.db.

Usage: python scripts/index_filters.py index/search.db [data/filter_codes.jsonl]
Built by scripts/fetch_codes.py. Used by get_dataset and connect_variables to give exact filters.
"""
import json, sqlite3, sys

db_path = sys.argv[1]
src = sys.argv[2] if len(sys.argv) > 2 else 'data/filter_codes.jsonl'
db = sqlite3.connect(db_path)
rec_of = {}
for rowid, doc in db.execute("SELECT rowid, doc FROM records WHERE doc LIKE '%socrata_id%'"):
    sid = json.loads(doc).get('socrata_id')
    if sid:
        rec_of.setdefault(sid, []).append(rowid)
db.executescript('''DROP TABLE IF EXISTS filters;
CREATE TABLE filters (rec INTEGER, col TEXT, code_col TEXT, label TEXT, code TEXT, value_type INTEGER);
CREATE INDEX filters_rec ON filters(rec);''')
n = 0
for line in open(src, encoding='utf-8'):
    d = json.loads(line)
    for rec in rec_of.get(d['socrata_id'], []):
        for f in d['filters']:
            for label, code in f['pairs']:
                db.execute('INSERT INTO filters VALUES (?,?,?,?,?,?)', (rec, f['column'], f['code_column'], label, code, 1 if f.get('value_type') or 'type' in f['column'].lower() else 0))
                n += 1
db.commit()
print('filter values loaded:', n, '| datasets:', db.execute('SELECT count(DISTINCT rec) FROM filters').fetchone()[0])
