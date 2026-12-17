"""汇总 run_pr_outage.py 的结果，写 pr_outage.md 和 pr_outage.json（只有汇总数字）。

用法：python pr_outage_report.py <结果目录>   （目录里有 pre_cheap / post_cheap / pre_full / post_full 四个 jsonl）
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

JOB_TIMEOUT = 15 * 60
NAMES = {"pre": "修复前", "post1": "修复后第一版（无时间预算）", "post": "修复后（加整次时间预算 600 秒）", "cheap": "便宜配置（不思考）", "full": "完整配置（思考 + 验证）",
         "down503": "上游立刻返回 503", "hang": "请求挂起直到超时"}


def load(d: Path, tag: str):
    p = d / f"{tag}.jsonl"
    return [json.loads(l) for l in p.open(encoding="utf-8")] if p.exists() else None


def main(d):
    d = Path(d)
    summary, L = {}, ["# PR 模式：模型服务完全不可用时的演练结果", "",
                      "方案和预期见 [PROTOCOL.md](PROTOCOL.md) 末尾的 A4 补充。确定性模拟，不调模型、不花钱；时间是模拟时钟。", "",
                      "| 代码 | 配置 | 故障 | 有改动方法的 PR | 作业失败、没有评论 | 15 分钟内发出降级评论 | 每个 PR 耗时中位数 / 最长（秒） | 每个 PR 请求次数中位数 |",
                      "|---|---|---|---|---|---|---|---|"]
    # 注：表里的耗时只算模型调用（模拟时钟），CI 作业还要加上检出、装依赖、上传的时间
    for cfg in ("cheap", "full"):
        for code in ("pre", "post1", "post"):
            rows = load(d, f"{code}_{cfg}")
            if rows is None:
                continue
            for mode in ("down503", "hang"):
                rs = [r for r in rows if r["mode"] == mode and (r["status"] == "crash" or r.get("methods", 0) > 0)]
                crash = sum(r["status"] == "crash" for r in rs)
                posted = sum(r["status"] == "degraded" and r["within_job_timeout"] for r in rs)
                secs = [r["sim_seconds"] for r in rs]
                att = [r["attempts"] for r in rs]
                k = f"{code}_{cfg}_{mode}"
                summary[k] = {"prs": len(rs), "crash": crash, "degraded_comment_in_time": posted,
                              "sec_median": statistics.median(secs), "sec_max": max(secs),
                              "attempts_median": statistics.median(att)}
                L.append(f"| {NAMES[code]} | {NAMES[cfg]} | {NAMES[mode]} | {len(rs)} | {crash} | {posted} | "
                         f"{statistics.median(secs):.0f} / {max(secs):.0f} | {statistics.median(att):.0f} |")
    post = load(d, "post_cheap")
    if post:
        rs = [r for r in post if r["mode"] == "down503" and r.get("methods", 0) > 0]
        intro_in = [r for r in rs if r["kind"] == "intro" and r["family"] == "in_rule"]
        intro_out = [r for r in rs if r["kind"] == "intro" and r["family"] != "in_rule"]
        fix = [r for r in rs if r["kind"] == "fix"]
        hit = lambda r: r["expect_rule"] in r["rule_hits"]
        fb = {"intro_in_rule": [sum(map(hit, intro_in)), len(intro_in)],
              "intro_in_rule_any_hit": sum(bool(r["rule_hits"]) for r in intro_in),
              "intro_out_of_rule_any_hit": [sum(bool(r["rule_hits"]) for r in intro_out), len(intro_out)],
              "fix_any_hit": [sum(bool(r["rule_hits"]) for r in fix), len(fix)],
              "fix_expect_rule_hit": sum(map(hit, fix))}
        summary["fallback"] = fb
        L += ["", "## 降级时规则层能兜住多少（修复后，便宜配置，down503；两种故障下规则命中相同）", "",
              f"- 规则内变异体的“引入”PR：对应规则在改动方法里命中 {fb['intro_in_rule'][0]}/{fb['intro_in_rule'][1]}"
              f"（有任意规则命中 {fb['intro_in_rule_any_hit']}）。",
              f"- 规则外变异体（O1–O3）的“引入”PR：有规则命中 {fb['intro_out_of_rule_any_hit'][0]}/{fb['intro_out_of_rule_any_hit'][1]}，"
              "这类问题降级时完全兜不住。",
              f"- “修复”PR（改动后的代码已经没有变异引入的问题）：有规则命中 {fb['fix_any_hit'][0]}/{fb['fix_any_hit'][1]}，"
              f"其中是变异对应规则的 {fb['fix_expect_rule_hit']}。这些命中在降级时会出现在评论里；"
              "它们未经模型复核，评论里写明了“可能误报”。"]
    (d / "pr_outage.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / "pr_outage.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main(sys.argv[1])
