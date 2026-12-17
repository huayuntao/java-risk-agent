#!/usr/bin/env bash
# 等到北京时间 18:05 以后（DeepSeek 闲时）再开始；先试跑 10 次，按单次费用外推全量，超过预算就停；否则跑全量并生成报告。
# 用法：nohup bash eval/pushback/run_offpeak.sh > eval/pushback/run.log 2>&1 &
set -e
cd "$(dirname "$0")/../.."
PY=/root/autodl-tmp/venv/bin/python
BUDGET=${BUDGET:-4.0}
ARGS="eval/candidates.jsonl eval/labels.jsonl eval/judge_tools.jsonl data/repos"
until [ "$(TZ=Asia/Shanghai date +%H%M)" -ge 1805 ]; do sleep 60; done
echo "start $(TZ=Asia/Shanghai date '+%F %T')"
$PY eval/pushback/run_pushback.py $ARGS eval/pushback/pilot.jsonl --limit 10 --budget 0.5
N=$($PY -c "import sys;sys.path[:0]=['agent','eval/pushback'];import run_pushback as r;c,l,b=r.load('$ARGS'.split()[:3]);print(len(r.plan(c,l,b,{'A','B'})))")
$PY - <<PY
import json
u = json.load(open("eval/pushback/pilot.usage.json"))
proj = u["fresh_cost_offpeak"] / u["jobs"] * $N
print(f"pilot cost {u['fresh_cost_offpeak']:.4f} for {u['jobs']} jobs -> projected {proj:.2f} for $N jobs (budget $BUDGET)")
raise SystemExit(0 if proj <= $BUDGET else 3)
PY
$PY eval/pushback/run_pushback.py $ARGS eval/pushback/results.jsonl --budget $BUDGET
$PY eval/pushback/run_pushback.py --report eval/pushback/results.jsonl eval/labels.jsonl eval/judge_tools.jsonl > /dev/null
echo "PUSHBACK_DONE $(TZ=Asia/Shanghai date '+%F %T')"
