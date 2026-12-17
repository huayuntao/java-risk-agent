"""PR 评审服务准入层（上线演练 A4，方案见 eval/service/PROTOCOL.md）：幂等、过时事件、只评审最新提交、去抖、配额、背压。"""
from review_gate import ReviewGate


def test_redelivery_and_same_sha_are_deduplicated():
    g = ReviewGate(debounce=0)
    assert g.admit("d1", "t", "r#1", "a", 0) == "queued"
    assert g.admit("d1", "t", "r#1", "a", 5) == "dup_delivery"          # GitHub 重发同一个 delivery
    assert g.admit("d2", "t", "r#1", "a", 6) == "dup_sha"               # 同一提交的另一个事件
    j = g.next_job(10)
    assert g.finish(j) == "posted"
    assert g.admit("d3", "t", "r#1", "a", 20) == "dup_sha"              # 评审过的提交不再评审


def test_new_commit_replaces_queued_and_cancels_running():
    g = ReviewGate(debounce=30)
    g.admit("d1", "t", "r#1", "a", 0)
    assert g.admit("d2", "t", "r#1", "b", 10) == "superseded"           # 排队中：直接换成新提交
    assert g.next_job(35) is None                                       # 去抖：最后一次推送后 30 秒才开始
    j = g.next_job(40)
    assert j.sha == "b"
    assert g.admit("d3", "t", "r#1", "c", 45) == "queued"               # 跑的时候又推了：旧的跑完不发评论
    assert g.next_job(80) is None                                       # 同一个 PR 不并行跑
    assert g.finish(j) == "stale_dropped"
    assert g.next_job(80).sha == "c"


def test_late_event_for_old_commit_is_ignored():
    g = ReviewGate(debounce=30)
    g.admit("d1", "t", "r#1", "a", 0)
    g.admit("d2", "t", "r#1", "b", 10)                                  # a 被替换，从没跑过
    assert g.admit("d3", "t", "r#1", "a", 300) == "outdated"            # 迟到的旧事件不能把 a 重新排进来
    assert [j.sha for j in g.queue.values()] == ["b"]


def test_quota_and_backpressure_degrade_to_rule_only():
    g = ReviewGate(daily_quota=2, max_queue=3, debounce=0)
    assert [g.admit(f"d{i}", "t", f"r#{i}", "x", i) for i in range(3)] == ["queued", "queued", "rule_only_quota"]
    assert g.admit("e1", "t", "r#9", "x", 86400 + 1) == "queued"        # 第二天配额重置
    g2 = ReviewGate(max_queue=2, debounce=0)
    assert [g2.admit(f"d{i}", f"t{i}", f"r#{i}", "x", 0) for i in range(3)] == ["queued", "queued", "rule_only_busy"]


def test_workers_limit_concurrency():
    g = ReviewGate(workers=2, debounce=0)
    for i in range(4):
        g.admit(f"d{i}", f"t{i}", f"r#{i}", "x", 0)
    a, b = g.next_job(1), g.next_job(1)
    assert a and b and g.next_job(1) is None
    g.finish(a)
    assert g.next_job(2) is not None
