"""A4 补充：模型服务完全不可用时，PR 模式在 CI 里会怎样（确定性演练，不调模型、不花钱，方案见 PROTOCOL.md 末尾）。

用 PR 模式评测的 202 个 PR（101 个变异体 × 引入 / 修复），换上“所有请求都失败”的假客户端，模拟时钟：
  down503：上游立刻返回 503；
  hang   ：请求一直挂起，直到客户端超时。
修复前的代码靠 SDK 自带重试（timeout=180 s、max_retries=3），这里在假客户端里按 SDK 的规则模拟（退避 0.5·2^n 秒、最多 8 秒，取抖动中值）；
修复后的代码 SDK 不重试，由 Chat 自己重试和熔断，熔断器用模拟时钟。每个 PR 用新的 Chat（CI 里每次运行都是新进程）、空缓存。

用法：python run_pr_outage.py <代码目录> <mutants.jsonl> <变异体目录> <原仓库目录> <输出.json> [--thinking]
  代码目录：修复前（只有 agent/）或修复后的一份代码；scanner 统一用本文件所在仓库的。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai

JOB_TIMEOUT = 15 * 60          # examples/pr-risk-scan.yml 的 timeout-minutes
REQ = httpx.Request("POST", "https://api.example.com/chat/completions")


class Clock:
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t


class DownClient:
    def __init__(self, clock, mode, timeout, sdk_retries):
        self.clock, self.mode, self.timeout, self.sdk_retries = clock, mode, timeout, sdk_retries
        self.attempts = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kw):
        timeout = kw.get("timeout", self.timeout)      # 修复后：单次超时不超过剩余预算
        for i in range(self.sdk_retries + 1):
            self.attempts += 1
            self.clock.t += timeout if self.mode == "hang" else 0.2
            if i < self.sdk_retries:
                self.clock.t += min(0.5 * 2 ** i, 8.0) * 0.875
        if self.mode == "hang":
            raise openai.APITimeoutError(request=REQ)
        raise openai.InternalServerError("503", response=httpx.Response(503, request=REQ), body=None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("code")
    ap.add_argument("mutants")
    ap.add_argument("mutant_repos")
    ap.add_argument("orig_repos")
    ap.add_argument("out")
    ap.add_argument("--thinking", action="store_true")
    a = ap.parse_args()
    code = Path(a.code).resolve()
    sys.path[:0] = [str(code / "agent"), str(Path(__file__).resolve().parents[2] / "scanner")]
    import judge
    import pr_review as P
    post = hasattr(judge, "Breaker")
    muts = [json.loads(l) for l in open(a.mutants, encoding="utf-8")]
    rows = []
    for mode in ("down503", "hang"):
        for mu in muts:
            for kind, root, diff in (("intro", Path(a.mutant_repos) / mu["id"], mu["diff"]),
                                     ("fix", Path(a.orig_repos) / mu["repo"], P.reverse_diff(mu["diff"]))):
                clock = Clock()
                with tempfile.TemporaryDirectory() as tmp:
                    if post:
                        cl = DownClient(clock, mode, judge.Chat.TIMEOUT[a.thinking], 0)
                        chat = judge.Chat(tmp, thinking=a.thinking, client=cl)
                        chat.sleep = clock.sleep
                        chat.now = clock.now                    # 时间预算也用模拟时钟（没有 now 属性的旧版本忽略）
                        chat.breaker = judge.Breaker(now=clock.now)
                    else:                                           # 修复前：Chat 自己建 OpenAI 客户端，换成假的
                        cl = DownClient(clock, mode, 180.0, 3)
                        judge.OpenAI = lambda **kw: cl
                        chat = judge.Chat(tmp, thinking=a.thinking)
                    r = {"mutant": mu["id"], "family": mu["family"], "expect_rule": mu["expect_rule"], "kind": kind, "mode": mode}
                    try:
                        pr = P.review_pr(root, diff, chat, verify=a.thinking)
                        md = P.to_markdown(pr)
                        r.update(status=pr.get("status", "ok"), methods=len(pr["methods"]),
                                 down=sum(m.get("status") == "llm_unavailable" for m in pr["methods"]),
                                 rule_hits=[h["rule"] for h in pr.get("rule_hits", [])], md_chars=len(md),
                                 errors=[(m.get("error") or "")[:40] for m in pr["methods"] if m.get("status") != "ok"])
                    except Exception as e:                          # noqa: BLE001  修复前：异常直接冒出去，CI 作业失败
                        r.update(status="crash", error=f"{type(e).__name__}", where=traceback.extract_tb(e.__traceback__)[-1].name)
                    r.update(sim_seconds=round(clock.t, 1), attempts=cl.attempts,
                             within_job_timeout=clock.t <= JOB_TIMEOUT)
                    rows.append(r)
        print(mode, "done", flush=True)
    Path(a.out).write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
