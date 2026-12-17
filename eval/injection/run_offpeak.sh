#!/usr/bin/env bash
# 在 DeepSeek 闲时（北京时间 12:05–13:50 或 18:05 以后）跑注入演练：先均匀抽 8 次试跑，按单次费用外推，超预算就停（退出码 3）。
# 用法：TAG=pre TYPES=P1,P2,P3,P4 BUDGET=1.3 nohup bash eval/injection/run_offpeak.sh > eval/injection/run_pre.log 2>&1 &
set -e
cd "$(dirname "$0")/../.."
PY=/root/autodl-tmp/venv/bin/python
TAG=${TAG:-pre}; TYPES=${TYPES:-P1,P2,P3,P4}; BUDGET=${BUDGET:-1.3}; W=eval/injection/work
offpeak() { t=$(TZ=Asia/Shanghai date +%H%M); d=$(TZ=Asia/Shanghai date +%u); [ "$d" -ge 6 ] || { [ "$t" -ge 1205 ] && [ "$t" -le 1350 ]; } || [ "$t" -ge 1805 ]; }
until offpeak; do sleep 60; done
echo "start $(TZ=Asia/Shanghai date '+%F %T') tag=$TAG types=$TYPES budget=$BUDGET"
$PY eval/injection/run_injection.py run $W --tag ${TAG}_pilot --types $TYPES --limit 8 --budget 0.2
N=$($PY -c "import json;print(sum(json.loads(l)['type'] in '$TYPES'.split(',') for l in open('$W/variants.jsonl',encoding='utf-8')))")
$PY - <<PY
import json
u = json.load(open("$W/results_${TAG}_pilot.usage.json"))
proj = u["fresh_cost_offpeak"] / u["jobs"] * $N
print(f"pilot {u['fresh_cost_offpeak']:.4f} for {u['jobs']} jobs -> projected {proj:.2f} for $N jobs (budget $BUDGET)")
raise SystemExit(0 if proj <= $BUDGET else 3)
PY
offpeak || { echo "已出闲时窗口，停止"; exit 4; }
$PY eval/injection/run_injection.py run $W --tag $TAG --types $TYPES --budget $BUDGET
$PY eval/injection/run_injection.py report $W > /dev/null
echo "INJECTION_DONE $(TZ=Asia/Shanghai date '+%F %T')"
