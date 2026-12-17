"""PR 评审服务的准入层（上线演练 A4，方案见 eval/service/PROTOCOL.md）。

GitHub webhook 进来先过这里，再决定：排队做完整评审（规则层 + Agent，要花钱、十几秒到一分钟），
降级成只跑规则层（毫秒级、不花钱），还是直接丢弃。要解决的是上线后一定会遇到的几件事：

1. 重复投递：GitHub 在超时等情况下会重发同一个 delivery；同一个提交也可能来自不同事件（opened / synchronize / reopened）。
   幂等键：delivery id，以及 (仓库, PR, 提交 sha)。
   迟到的旧事件（重发的旧 synchronize、带旧提交的 edited）不能把已经被替换掉的旧提交重新排进队列：
   每个 PR 记住见过的提交和最新提交，见过但不是最新的一律判为 outdated（仿真里发现的 bug，见 eval/service/report.md）。
2. 连续推送：开发者几分钟内连推好几个修补提交。只评审最新的提交：队列里旧提交的任务直接替换；
   正在跑的旧提交跑完后不发评论（结果已经过时）。另外等 debounce 秒没有新推送再开始，把一串推送合成一次评审。
3. 成本：我们出 API 费用、不让用户填 key，所以每个安装（租户）每天的完整评审次数有上限，超过的降级成只跑规则层。
4. 背压：完整评审的并发和队列长度都有上限，队列满时新任务降级成只跑规则层，而不是无限堆积。

线上幂等键和计数要放在 Redis / 数据库里（多实例共享、重启不丢）；这里用内存实现同样的逻辑，便于测试和仿真。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field


@dataclass
class Job:
    tenant: str
    pr: str                 # 仓库#PR 号
    sha: str
    ready_at: float         # 最后一次推送时间 + debounce
    enqueued_at: float
    stale: bool = False


@dataclass
class ReviewGate:
    workers: int = 8
    max_queue: int = 200
    daily_quota: int = 30
    debounce: float = 30.0
    seen_deliveries: set = field(default_factory=set)
    done: set = field(default_factory=set)             # 已经完整评审过的 (pr, sha)
    queue: "OrderedDict[str, Job]" = field(default_factory=OrderedDict)   # pr -> 等待中的任务（每个 PR 最多一个）
    running: dict = field(default_factory=dict)        # pr -> 正在跑的任务
    used: dict = field(default_factory=dict)           # (tenant, 日期) -> 当天已用的完整评审次数
    shas: dict = field(default_factory=dict)           # pr -> 见过的提交
    latest: dict = field(default_factory=dict)         # pr -> 最新提交

    def admit(self, delivery: str, tenant: str, pr: str, sha: str, now: float) -> str:
        """处理一次 webhook。返回 dup_delivery / outdated / dup_sha / queued / superseded / rule_only_quota / rule_only_busy。"""
        if delivery in self.seen_deliveries:
            return "dup_delivery"
        self.seen_deliveries.add(delivery)
        seen = self.shas.setdefault(pr, set())
        if sha in seen and self.latest.get(pr) != sha:
            return "outdated"
        if sha not in seen:
            seen.add(sha)
            self.latest[pr] = sha
        if (pr, sha) in self.done or (pr in self.running and self.running[pr].sha == sha) or \
                (pr in self.queue and self.queue[pr].sha == sha):
            return "dup_sha"
        if pr in self.running:
            self.running[pr].stale = True                  # 旧提交还在跑：跑完不发评论
        day = int(now // 86400)
        if pr in self.queue:                               # 替换排队中的旧提交（保留排队位置），不额外占配额和队列
            self.queue[pr] = Job(tenant, pr, sha, now + self.debounce, self.queue[pr].enqueued_at)
            return "superseded"
        if self.used.get((tenant, day), 0) >= self.daily_quota:
            return "rule_only_quota"
        if len(self.queue) >= self.max_queue:
            return "rule_only_busy"
        self.used[(tenant, day)] = self.used.get((tenant, day), 0) + 1   # 入队即占配额（被替换的任务沿用同一份）
        self.queue[pr] = Job(tenant, pr, sha, now + self.debounce, now)
        return "queued"

    def next_job(self, now: float) -> Job | None:
        """取一个可以开始的任务：有空闲 worker、去抖时间已到、同一 PR 没有在跑的任务。按入队先后。"""
        if len(self.running) >= self.workers:
            return None
        for pr, j in self.queue.items():
            if j.ready_at <= now and pr not in self.running:
                del self.queue[pr]
                self.running[pr] = j
                return j
        return None

    def next_ready_time(self) -> float | None:
        cands = [j.ready_at for pr, j in self.queue.items() if pr not in self.running]
        return min(cands) if cands else None

    def finish(self, job: Job) -> str:
        """任务做完：最新提交 → posted；中途有新提交 → stale_dropped（不发评论）。"""
        self.running.pop(job.pr, None)
        self.done.add((job.pr, job.sha))
        return "stale_dropped" if job.stale else "posted"
