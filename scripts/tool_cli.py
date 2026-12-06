"""Call the MCP tools from the command line (same code as the MCP server). Useful for agents without MCP support.

Usage:
  python scripts/tool_cli.py DB search "asthma rates by county in Ohio" [--state OH] [--level county] [--limit 5]
  python scripts/tool_cli.py DB get <dataset_id>
  python scripts/tool_cli.py DB columns "median rent"
  python scripts/tool_cli.py DB joinable <dataset_id> [--topic income]
  python scripts/tool_cli.py DB variables "asthma" [--picked id1,id2]
  python scripts/tool_cli.py DB connect id1,id2
"""
import argparse, json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument('db'); ap.add_argument('tool'); ap.add_argument('arg')
ap.add_argument('--state'); ap.add_argument('--level'); ap.add_argument('--topic'); ap.add_argument('--picked')
ap.add_argument('--limit', type=int, default=5)
ap.add_argument('--detail', action='store_true')
a = ap.parse_args()
sys.argv = [sys.argv[0], a.db]
sys.path.insert(0, HERE)
import mcp_server as M
if a.tool == 'search':
    out = M.search_datasets(a.arg, a.state, a.level, None, None, a.limit, a.detail)
elif a.tool == 'get':
    out = M.get_dataset(a.arg, a.detail)
elif a.tool == 'columns':
    out = M.search_columns(a.arg, None, a.limit)
elif a.tool == 'joinable':
    out = M.find_joinable(a.arg, None, a.topic, a.limit)
elif a.tool == 'variables':
    out = M.find_variables(a.arg, a.picked.split(',') if a.picked else [], a.limit)
elif a.tool == 'connect':
    out = M.connect_variables(a.arg.split(','))
else:
    sys.exit('unknown tool ' + a.tool)
print(json.dumps(json.loads(out), ensure_ascii=False, separators=(',', ':'))[:12000])
