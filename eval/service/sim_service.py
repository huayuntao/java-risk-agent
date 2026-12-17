"""PR 评审服务的容量、成本与幂等仿真（上线演练 A4，方案见 PROTOCOL.md）。确定性、不调模型、不花钱。

合成一天的 GitHub webhook 流量（参数见 WORKLOAD，全部是假设，报告里如实写），分别交给两种实现处理：
  naive：来一个 webhook 就做一次完整评审，不去重、不限并发、不限配额（最直接的第一版写法）；
  gate ：agent/review_gate.py 的准入层（幂等、只评审最新提交、去抖、按租户配额、限并发和队列、满了降级成只跑规则层）。
完整评审的耗时和单价取 PR 模式实测（eval/prmode/out/report.md，完整配置：中位数 17.3 s、p95 58.8 s、每个 PR ¥0.0286）。

用法：python eval/service/sim_service.py <输出.json>
"""
from __future__ import annotations

import bisect
import heapq
import json
import math
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agent"))
from review_gate import ReviewGate  # noqa: E402

WORKLOAD = {"tenants": 200, "pr_per_day_median": 2.0, "pr_sigma": 1.0, "push_p_more": 0.55, "burst_gap_s": 90,
            "burst_prob": 0.7, "later_gap_s": 7200, "redeliver_rate": 0.03, "same_sha_event_rate": 0.05,
            "bot_pushes": 600, "seed": 20261217}
FULL_MEDIAN, FULL_P95, FULL_COST, RULE_SECONDS = 17.3, 58.8, 0.0286, 0.3
HOURS = [1, 1, 1, 1, 1, 1, 2, 3, 5, 8, 10, 10, 6, 7, 10, 10, 10, 9, 6, 7, 9, 9, 6, 3]   # 一天里各小时的相对活跃度（假设）


def workload(w=WORKLOAD):
    rng = random.Random(w["seed"])
    ev = []   # (时间, delivery, 租户, pr, sha, 类型 push / redeliver / same_sha)
    k = 0
    for t in range(w["tenants"]):
        n_pr = min(40, int(rng.lognormvariate(math.log(w["pr_per_day_median"]), w["pr_sigma"])))
        for j in range(n_pr):
            h = rng.choices(range(24), HOURS)[0]
            ts = h * 3600 + rng.random() * 3600
            pr = f"t{t}/r#{j}"
            n = 0
            while ts < 86400:
                sha = f"{pr}@{n}"
                k += 1
                ev.append((ts, f"d{k}", f"t{t}", pr, sha, "push"))
                if rng.random() < w["redeliver_rate"]:                     # 同一个 delivery 被重发
                    ev.append((ts + rng.uniform(10, 120), f"d{k}", f"t{t}", pr, sha, "redeliver"))
                if rng.random() < w["same_sha_event_rate"]:                # 同一提交的另一个事件（reopened / edited）
                    k += 1
                    ev.append((ts + rng.uniform(1, 600), f"d{k}", f"t{t}", pr, sha, "same_sha"))
                n += 1
                if rng.random() > w["push_p_more"]:
                    break
                ts += rng.expovariate(1 / w["burst_gap_s"]) if rng.random() < w["burst_prob"] else rng.expovariate(1 / w["later_gap_s"])
    for i in range(w["bot_pushes"]):                                       # 一个机器人每 2 分钟往同一个 PR 推一次
        k += 1
        ev.append((3600 + i * 120.0, f"d{k}", "bot", "bot/r#0", f"bot/r#0@{i}", "push"))
    ev.sort()
    return ev


def deadline_burst(ev, n=400, start=23 * 3600 + 50 * 60, span=600, seed=7):
    """作业截止前 10 分钟：n 个学生（新租户）各推 1～3 次（假设）。"""
    rng = random.Random(seed)
    out = list(ev)
    for s in range(n):
        ts = start + rng.random() * span
        for m in range(1 + int(rng.random() < 0.4) + int(rng.random() < 0.2)):
            out.append((ts, f"dl{s}_{m}", f"stu{s}", f"stu{s}/hw#1", f"stu{s}/hw#1@{m}", "push"))
            ts += rng.expovariate(1 / 60)
    return sorted(out)


def dur(rng):
    sigma = math.log(FULL_P95 / FULL_MEDIAN) / 1.645
    return rng.lognormvariate(math.log(FULL_MEDIAN), sigma)


def metrics(ev, posts, full, rule_only, peak, maxq, starts_by_tenant):
    """posts：(发评论时间, pr, sha, 类型 full/rule)。"""
    head_at = defaultdict(list)                                            # pr -> [(推送时间, sha)]，只看真正的推送
    for t, _, _, pr, sha, kind in ev:
        if kind == "push":
            head_at[pr].append((t, sha))
    for pr in head_at:
        head_at[pr].sort()

    times = {pr: [ts for ts, _ in v] for pr, v in head_at.items()}

    def head(pr, t):                                                       # t 时刻这个 PR 最新推送的提交
        k = bisect.bisect_right(times[pr], t)
        return head_at[pr][k - 1][1] if k else None
    cnt = Counter((pr, sha) for _, pr, sha, kind in posts if kind == "full")
    final = {pr: v[-1] for pr, v in head_at.items()}
    lat, covered_full, covered_any = [], 0, 0
    first_post = {}
    for t, pr, sha, kind in posts:
        first_post.setdefault((pr, sha), (t, kind))
    for pr, (t0, sha) in final.items():
        if (pr, sha) in first_post:
            covered_any += 1
            covered_full += first_post[(pr, sha)][1] == "full"
            lat.append(first_post[(pr, sha)][0] - t0)
    lat.sort()
    q = lambda p: round(lat[min(len(lat) - 1, int(p * len(lat)))], 1) if lat else None
    cost = full * FULL_COST
    return {"webhooks": len(ev), "prs": len(final), "full_reviews": full, "cost_yuan": round(cost, 2),
            "bot_cost_share": round(starts_by_tenant.get("bot", 0) / max(full, 1), 3),
            "rule_only": dict(rule_only), "comments_posted": len(posts),
            "duplicate_full_comments": sum(c - 1 for c in cnt.values() if c > 1),
            "stale_comments": sum(head(pr, t) != sha for t, pr, sha, _ in posts),
            "final_head_full_reviewed": f"{covered_full}/{len(final)}", "final_head_any_review": f"{covered_any}/{len(final)}",
            "final_head_latency_p50_s": q(0.5), "final_head_latency_p95_s": q(0.95),
            "peak_concurrent_full": peak, "max_queue": maxq}


def run_naive(ev):
    rng = random.Random(1)
    posts, running, peak, by_t = [], [], 0, Counter()
    for t, _, tenant, pr, sha, _ in ev:
        while running and running[0] <= t:
            heapq.heappop(running)
        d = dur(rng)
        heapq.heappush(running, t + d)
        peak = max(peak, len(running))
        by_t[tenant] += 1
        posts.append((t + d, pr, sha, "full"))
    posts.sort()
    return metrics(ev, posts, len(ev), Counter(), peak, 0, by_t)


def run_gate(ev, **kw):
    rng = random.Random(1)
    g = ReviewGate(**kw)
    posts, fin, rule_only, by_t = [], [], Counter(), Counter()
    peak = maxq = full = 0
    i, now = 0, 0.0
    while i < len(ev) or fin or g.queue:
        rt = g.next_ready_time()
        rt = rt if rt is not None and rt > now and len(g.running) < g.workers else None   # 已到点但没有空闲 worker 的，等完成事件
        nxt = [x for x in (ev[i][0] if i < len(ev) else None, fin[0][0] if fin else None, rt) if x is not None]
        if not nxt:
            break
        now = max(now, min(nxt))
        while fin and fin[0][0] <= now:                                    # 先收完成
            t, _, job = heapq.heappop(fin)
            if g.finish(job) == "posted":
                posts.append((t, job.pr, job.sha, "full"))
        while i < len(ev) and ev[i][0] <= now:                             # 再收 webhook
            t, dlv, tenant, pr, sha, _ = ev[i]
            r = g.admit(dlv, tenant, pr, sha, t)
            if r.startswith("rule_only"):
                rule_only[r] += 1
                posts.append((t + RULE_SECONDS, pr, sha, "rule"))
            i += 1
        while True:                                                        # 能开始的都开始
            j = g.next_job(now)
            if j is None:
                break
            full += 1
            by_t[j.tenant] += 1
            heapq.heappush(fin, (now + dur(rng), id(j), j))
        peak, maxq = max(peak, len(g.running)), max(maxq, len(g.queue))
    posts.sort()
    return metrics(ev, posts, full, rule_only, peak, maxq, by_t)


def main(out):
    ev = workload()
    ev2 = deadline_burst(ev)
    res = {"workload": WORKLOAD, "naive": run_naive(ev), "gate": run_gate(ev),
           "gate_no_debounce": run_gate(ev, debounce=0.0),
           "deadline_naive": run_naive(ev2), "deadline_gate": run_gate(ev2),
           "deadline_gate_q50": run_gate(ev2, max_queue=50), "deadline_gate_w16": run_gate(ev2, workers=16)}
    Path(out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k, v in res.items():
        print(k, json.dumps(v, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1])
