#!/usr/bin/env bash
# 三组判定实验：带工具 / 不带工具（消融）/ 带工具 + 思考模式，然后对照人工标注出报告。
set -e
cd /root/autodl-tmp/jobprep/java-risk-agent
PY="${PY:-/root/autodl-tmp/venv/bin/python}"
C=eval/candidates.jsonl; R=data/repos; L=eval/labels.jsonl
$PY agent/run_judge.py $C $R eval/judge_tools.jsonl --only $L --workers 8
$PY agent/run_judge.py $C $R eval/judge_notools.jsonl --only $L --workers 8 --no-tools
$PY agent/run_judge.py $C $R eval/judge_tools_thinking.jsonl --only $L --workers 8 --thinking
$PY agent/eval_judge.py $L eval/judge_report.md \
  eval/judge_notools.jsonl=无工具 eval/judge_tools.jsonl=带工具 eval/judge_tools_thinking.jsonl=带工具+思考
echo ALL_DONE
