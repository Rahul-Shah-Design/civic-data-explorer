"""Agent comparison: does our MCP tool beat Claude finding datasets on its own?

Runs each eval question through Claude Code in headless mode under three conditions:
  web       Claude with web search and web fetch only (no MCP)
  catalog   Claude with our MCP server in keyword-only mode (a stand-in for a basic catalog search MCP)
  ours      Claude with our MCP server (hybrid search, enrichment, values found inside the data)

Records the answer, number of tool calls, turns, tokens, cost estimate and time for every run.
Resumable: rerun the same command and it skips runs already in the results file.

Usage (from the repo folder, with Claude Code installed and signed in):
  python evals/agent_compare.py index/search.db                      # all questions, all conditions
  python evals/agent_compare.py index/search.db --limit 5            # quick trial: first 5 questions
  python evals/agent_compare.py index/search.db --conditions ours,web --model sonnet
Then score it:
  python evals/agent_score.py evals/agent_results.jsonl
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..'))

PROMPT = """Find the best publicly available US government dataset for this need:

"{q}"

Use the tools you have. When you are done, reply with ONLY a JSON object, no other text:
{{"title": "dataset name", "publisher": "who publishes it", "url": "link to the dataset page or API", "dataset_id": "the id from the search tool if you used one, else null", "found": true or false, "why": "one sentence"}}
If no suitable dataset exists, set "found" to false. Do not invent names or links."""

CONDITIONS = {
    'web': {'tools': 'WebSearch,WebFetch', 'mcp': None},
    'catalog': {'tools': '', 'mcp': ['--keyword-only']},
    'ours': {'tools': '', 'mcp': []},
}


def mcp_config(db, extra):
    cfg = {'mcpServers': {'civic-data-explorer': {
        'command': sys.executable,
        'args': [os.path.join(ROOT, 'scripts', 'mcp_server.py'), os.path.abspath(db)] + extra}}}
    f = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
    json.dump(cfg, f); f.close()
    return f.name


def run_one(claude, q, cond, db, model, max_turns, timeout):
    c = CONDITIONS[cond]
    cmd = [claude, '-p', PROMPT.format(q=q['question']), '--output-format', 'stream-json', '--verbose',
           '--max-turns', str(max_turns), '--no-session-persistence', '--strict-mcp-config', '--tools', c['tools']]
    allowed = ['WebSearch', 'WebFetch'] if cond == 'web' else ['mcp__civic-data-explorer']
    cmd += ['--allowedTools', ','.join(allowed)]
    cfg = None
    if c['mcp'] is not None:
        cfg = mcp_config(db, c['mcp'])
        cmd += ['--mcp-config', cfg]
    if model:
        cmd += ['--model', model]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, cwd=tempfile.gettempdir())
        lines = proc.stdout.splitlines()
    except subprocess.TimeoutExpired:
        lines = []
    finally:
        if cfg:
            os.unlink(cfg)
    tools, final, result = [], None, {}
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get('type') == 'assistant':
            for block in (ev.get('message') or {}).get('content') or []:
                if block.get('type') == 'tool_use':
                    tools.append({'name': block.get('name'), 'input': block.get('input')})
        if ev.get('type') == 'result':
            result = ev
            final = ev.get('result')
    answer = None
    if final:
        txt = final.strip()
        s, e = txt.find('{'), txt.rfind('}')
        if s >= 0 and e > s:
            try:
                answer = json.loads(txt[s:e + 1])
            except Exception:
                answer = None
    usage = result.get('usage') or {}
    return {
        'qid': q['qid'], 'question': q['question'], 'category': q['category'], 'condition': cond, 'model': model,
        'answer': answer, 'raw_final': (final or '')[:2000], 'tool_calls': len(tools),
        'tools': [t['name'] for t in tools], 'num_turns': result.get('num_turns'),
        'input_tokens': (usage.get('input_tokens') or 0) + (usage.get('cache_read_input_tokens') or 0) + (usage.get('cache_creation_input_tokens') or 0),
        'output_tokens': usage.get('output_tokens'), 'cost_usd_estimate': result.get('total_cost_usd'),
        'seconds': round(time.time() - t0, 1), 'error': None if result else 'no result (timeout or crash)',
        'is_error': result.get('is_error'),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('db')
    ap.add_argument('--questions', default=os.path.join(HERE, 'questions_draft.json'))
    ap.add_argument('--out', default=os.path.join(HERE, 'agent_results.jsonl'))
    ap.add_argument('--conditions', default='web,catalog,ours')
    ap.add_argument('--model', default='sonnet')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--max-turns', type=int, default=20)
    ap.add_argument('--timeout', type=int, default=420)
    a = ap.parse_args()
    claude = shutil.which('claude') or shutil.which('claude.cmd') or shutil.which('claude.exe')
    if not claude:
        sys.exit('Claude Code CLI not found. Install it and sign in first: https://code.claude.com/docs')
    Q = json.load(open(a.questions, encoding='utf-8'))
    if a.limit:
        Q = Q[:a.limit]
    done = set()
    if os.path.exists(a.out):
        for line in open(a.out, encoding='utf-8'):
            r = json.loads(line)
            done.add((r['qid'], r['condition'], r['model']))
    conds = a.conditions.split(',')
    total = len(Q) * len(conds)
    i = 0
    with open(a.out, 'a', encoding='utf-8') as f:
        for q in Q:
            for cond in conds:  # interleave conditions so a stopped run still compares fairly
                i += 1
                if (q['qid'], cond, a.model) in done:
                    continue
                r = run_one(claude, q, cond, a.db, a.model, a.max_turns, a.timeout)
                f.write(json.dumps(r) + '\n'); f.flush()
                ans = (r['answer'] or {}).get('title') if r['answer'] else (r['error'] or 'no JSON answer')
                print(f'[{i}/{total}] {q["qid"]} {cond:8s} {r["tool_calls"]:2d} tools {r["seconds"]:6.1f}s  -> {str(ans)[:70]}', flush=True)


if __name__ == '__main__':
    main()
