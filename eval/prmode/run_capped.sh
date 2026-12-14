#!/bin/bash
# 跑 PR 模式评测；余额比开跑时少了 CAP 元就停下（结果按内容缓存，停下后重跑不重复计费）。
cd /root/autodl-tmp/jobprep/java-risk-agent
set -a; . ../.env; set +a
PY=/root/autodl-tmp/venv/bin/python
CAP=${CAP:-14}
bal() { curl -s -H "Authorization: Bearer $DEEPSEEK_API_KEY" https://api.deepseek.com/user/balance | $PY -I -c "import json,sys; print([b for b in json.load(sys.stdin)[\"balance_infos\"] if b[\"currency\"]==\"CNY\"][0][\"total_balance\"])"; }
B0=$(bal); echo "开跑余额 $B0，上限 $CAP"
$PY -I eval/prmode/run_prmode.py eval/mutation/mutants.jsonl eval/mutation/repos data/repos eval/prmode/out --workers 4 > eval/prmode/run.log 2>&1 &
P=$!
while kill -0 $P 2>/dev/null; do
  sleep 60
  B=$(bal); used=$($PY -I -c "print(round($B0-$B,2))")
  echo "$(date +%H:%M) 余额 $B 已花 $used"
  if $PY -I -c "import sys; sys.exit(0 if $B0-$B >= $CAP else 1)"; then kill $P; echo "CAP_HIT"; exit 1; fi
done
wait $P; echo "PRMODE_DONE rc=$? 已花 $($PY -I -c "print(round($B0-$(bal),2))")"
