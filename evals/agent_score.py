"""Score agent_compare.py results.

Step 1 (automatic): an answer is correct if its dataset_id, URL, Socrata id or data.gov slug matches the answer key.
Step 2 (judge): answers that don't match automatically (mostly the web condition, which lands on agency sites)
  can be judged by a Claude Code call that compares the answer to the expected datasets. Use --judge.
  Spot-check some judge verdicts yourself; the judge can be wrong.

Usage:
  python evals/agent_score.py evals/agent_results.jsonl            # automatic matching only
  python evals/agent_score.py evals/agent_results.jsonl --judge    # also judge the unmatched answers
"""
import argparse, collections, json, os, re, shutil, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))

JUDGE = """You are grading whether an AI agent found the right public dataset.

Question: "{q}"
Acceptable answers (any one is correct; the same dataset hosted elsewhere, e.g. on the agency's own site, also counts):
{exp}

Agent's answer:
{ans}

Reply with ONLY one word: CORRECT, PARTIAL (a related but clearly weaker dataset, e.g. wrong geography level or an older copy), or WRONG."""


def norm(u):
    return re.sub(r'^https?://(www\.)?', '', str(u or '').lower()).rstrip('/')


def auto_match(r, q):
    a = r.get('answer') or {}
    if q['category'] == 'no_answer':
        return 'CORRECT' if a and a.get('found') is False else None
    if not a or a.get('found') is False:
        return 'WRONG'
    blob = ' '.join(norm(a.get(k)) for k in ('url', 'dataset_id', 'title'))
    for e in q['expected']:
        if a.get('dataset_id') and a['dataset_id'] == e['id']:
            return 'CORRECT'
        for key in ('url', 'socrata_id', 'slug'):
            v = norm(e.get(key))
            if v and len(v) > 6 and v in blob:
                return 'CORRECT'
        if e.get('census_table') and e['census_table'].lower() in blob:
            return 'CORRECT'
    return None


def judge(claude, q, r):
    exp = '\n'.join('- %s (%s) %s' % (e['title'], e['publisher'], e.get('url') or '') for e in q['expected'][:8]) or '- none: no such dataset exists'
    p = subprocess.run([claude, '-p', JUDGE.format(q=q['question'], exp=exp, ans=json.dumps(r.get('answer') or r.get('raw_final'))),
                        '--tools', '', '--strict-mcp-config', '--no-session-persistence', '--model', 'sonnet'],
                       capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180)
    w = (p.stdout or '').strip().upper()
    return next((x for x in ('CORRECT', 'PARTIAL', 'WRONG') if x in w), 'WRONG')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('results')
    ap.add_argument('--questions', default=os.path.join(HERE, 'questions_draft.json'))
    ap.add_argument('--judge', action='store_true')
    a = ap.parse_args()
    Q = {q['qid']: q for q in json.load(open(a.questions, encoding='utf-8'))}
    rows = [json.loads(l) for l in open(a.results, encoding='utf-8')]
    cache_path = a.results + '.judged.json'
    cache = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
    claude = shutil.which('claude') or shutil.which('claude.cmd') or shutil.which('claude.exe')
    for r in rows:
        key = '%s|%s|%s' % (r['qid'], r['condition'], r['model'])
        v = auto_match(r, Q[r['qid']])
        if v is None and a.judge and claude:
            v = cache.get(key) or judge(claude, Q[r['qid']], r)
            cache[key] = v
            r['judged'] = True
        r['verdict'] = v or 'UNSCORED'
    json.dump(cache, open(cache_path, 'w'), indent=1)
    by = collections.defaultdict(list)
    for r in rows:
        by[r['condition']].append(r)
    print('%-9s %4s %8s %8s %7s %9s %10s %8s %9s' % ('condition', 'n', 'correct', 'partial', 'wrong', 'unscored', 'tools/q', 'sec/q', 'tokens/q'))
    for c, rs in by.items():
        n = len(rs); v = collections.Counter(r['verdict'] for r in rs)
        avg = lambda k: sum((r.get(k) or 0) for r in rs) / max(n, 1)
        print('%-9s %4d %8d %8d %7d %9d %10.1f %8.0f %9.0f' % (c, n, v['CORRECT'], v['PARTIAL'], v['WRONG'], v['UNSCORED'],
                                                         avg('tool_calls'), avg('seconds'), avg('input_tokens') + avg('output_tokens')))
    print('\nPer question (C=correct, p=partial, .=wrong, ?=unscored):')
    conds = list(by)
    print('      ' + '  '.join('%-7s' % c for c in conds))
    for qid in sorted({r['qid'] for r in rows}):
        cells = []
        for c in conds:
            r = next((x for x in by[c] if x['qid'] == qid), None)
            cells.append('%-7s' % ({'CORRECT': 'C', 'PARTIAL': 'p', 'WRONG': '.', 'UNSCORED': '?'}[r['verdict']] if r else '-'))
        print('%s  %s  %s' % (qid, '  '.join(cells), Q[qid]['question'][:50]))
    if not a.judge and any(r['verdict'] == 'UNSCORED' for r in rows):
        print('\nSome answers could not be matched automatically. Run again with --judge to grade them.')


if __name__ == '__main__':
    main()
