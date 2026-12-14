#!/usr/bin/env bash
# 只在 DeepSeek 空闲时段跑：工作日北京时间 9:00–12:00、14:00–18:00 是高峰（价格 ×2），其余时间和周末是空闲时段
# （2026 年的规则；法定节假日也算空闲，这里不判断，按工作日处理）。先查账户余额，不够就不跑。
# 已经成功的单元有缓存，不会重复计费；之前因余额不足出错的单元会重试。
# 用法：nohup setsid bash eval/freescan/run_offpeak.sh > eval/freescan/offpeak.log 2>&1 < /dev/null &
set -e
cd "$(dirname "$0")/../.."
PY=/root/autodl-tmp/venv/bin/python
MIN_BALANCE=${MIN_BALANCE:-8}

# 现在是高峰就等到这一段高峰结束
dow=$(date +%u); hm=$(date +%H%M)
if [ "$dow" -le 5 ] && { [ "$hm" -ge 0900 ] && [ "$hm" -lt 1200 ] || [ "$hm" -ge 1400 ] && [ "$hm" -lt 1800 ]; }; then
  if [ "$hm" -lt 1200 ]; then target=$(date -d "today 12:00" +%s); else target=$(date -d "today 18:00" +%s); fi
  echo "$(date '+%F %T') 高峰时段，等到 $(date -d @"$target" '+%F %T') 再开始"
  sleep $(( target - $(date +%s) ))
fi

# 查余额（只打印余额，不打印 Key）
bal=$($PY - <<'EOF'
import json, os, sys, urllib.request
sys.path.insert(0, "agent")
from judge import load_env
load_env()
key = os.environ.get("LLM_API_KEY") or os.environ["DEEPSEEK_API_KEY"]
req = urllib.request.Request("https://api.deepseek.com/user/balance", headers={"Authorization": f"Bearer {key}"})
d = json.load(urllib.request.urlopen(req, timeout=20))
print(sum(float(b["total_balance"]) for b in d.get("balance_infos", []) if b.get("currency") == "CNY"))
EOF
)
echo "$(date '+%F %T') 账户余额 ¥$bal"
if ! $PY -c "import sys; sys.exit(0 if float('$bal') >= $MIN_BALANCE else 1)"; then
  echo "余额低于 ¥$MIN_BALANCE，不跑。充值后重新运行本脚本。"
  exit 0
fi

$PY eval/freescan/run_freescan.py eval/mutation/mutants.jsonl eval/mutation/repos data/repos eval/freescan --workers 4
$PY eval/freescan/posthoc.py eval/mutation/mutants.jsonl eval/freescan/results.jsonl > eval/freescan/posthoc.md
echo "$(date '+%F %T') OFFPEAK_DONE"
