import json

import prompts
from javaindex import Repo
from pr_review import changed_files, changed_methods, merged, parse_diff, reverse_diff, review_pr, to_markdown, to_sarif

HEAD_SRC = """package a;
public class VoucherService {
    public void addSeckillVoucher(Voucher v) {
        save(v);
        seckillService.save(v.toSeckill());
    }
    @Transactional
    public void other() {
        save(null);
    }
}
"""

# 原版本在 addSeckillVoucher 上有 @Transactional，这个 PR 把它删了；同一个 diff 里还改了另一个文件。
DIFF = """diff --git a/src/VoucherService.java b/src/VoucherService.java
--- a/src/VoucherService.java
+++ b/src/VoucherService.java
@@ -1,4 +1,3 @@
 package a;
 public class VoucherService {
-    @Transactional
     public void addSeckillVoucher(Voucher v) {
diff --git a/src/Other.java b/src/Other.java
--- a/src/Other.java
+++ b/src/Other.java
@@ -10,2 +10,3 @@
 a();
+b();
 c();
"""


def test_parse_diff_maps_deletions_and_does_not_eat_next_file_header():
    hs = parse_diff(DIFF)
    assert [(h.path, h.changed) for h in hs] == [("src/VoucherService.java", [3]), ("src/Other.java", [11])]
    assert hs[0].text[-1].startswith(" ") and "--- a/src/Other.java" not in hs[0].text


def test_reverse_diff_swaps_sides():
    r = reverse_diff(DIFF)
    assert "@@ -1,3 +1,4 @@" in r and "+    @Transactional" in r and "-b();" in r
    assert [h.changed for h in parse_diff(r)] == [[3], [11]]


def test_changed_methods_picks_the_method_whose_annotation_was_removed(make_repo):
    root = make_repo({"src/VoucherService.java": HEAD_SRC})
    got = changed_methods(Repo(root), parse_diff(DIFF))
    assert [m.name for m, _ in got] == ["addSeckillVoucher"]


class FakeChat:
    def __init__(self, findings, verdict):
        self.thinking = False
        self.findings, self.verdict, self.seen = findings, verdict, []
        self.usage = {}

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False):
        self.seen.append(messages)
        if messages[0]["content"] == prompts.VERIFIER_SYSTEM:
            return {"content": json.dumps(self.verdict), "tool_calls": [], "seconds": 0.0}
        return {"content": json.dumps({"findings": self.findings}, ensure_ascii=False), "tool_calls": [], "seconds": 0.0}


FINDING = {"category": "transaction", "verdict": "bug", "severity": "high", "title": "两次写库不在同一事务",
           "evidence": [{"path": "src/VoucherService.java", "line": 4, "quote": "save(v);"}],
           "explanation": "第二次写失败会留下半条数据", "fix": "加回 @Transactional"}


def test_review_pr_sends_diff_and_outputs_sarif_and_markdown(make_repo):
    root = make_repo({"src/VoucherService.java": HEAD_SRC})
    chat = FakeChat([FINDING], {"keep": True, "fake": 1})
    pr = review_pr(root, DIFF, chat, verify=True)
    user = chat.seen[0][1]["content"]
    assert chat.seen[0][0]["content"] == prompts.PR_SYSTEM and "-    @Transactional" in user
    assert "改动前就已经存在" in chat.seen[1][1]["content"]          # 验证 Agent 也要判断是不是这次改动引入的
    sarif = to_sarif(pr)
    res = sarif["runs"][0]["results"]
    assert sarif["version"] == "2.1.0" and len(res) == 1 and res[0]["level"] == "error"
    assert res[0]["locations"][0]["physicalLocation"]["region"]["startLine"] == 4
    assert "发现 1 个" in to_markdown(pr)


def test_review_pr_respects_verifier_and_reports_nothing_when_rejected(make_repo):
    root = make_repo({"src/VoucherService.java": HEAD_SRC})
    pr = review_pr(root, DIFF, FakeChat([FINDING], {"keep": False, "fake": 6}), verify=True)
    assert to_sarif(pr)["runs"][0]["results"] == [] and "发现 0 个" in to_markdown(pr)


def test_sarif_fingerprint_ignores_wording_and_line_numbers(make_repo):
    root = make_repo({"src/VoucherService.java": HEAD_SRC})
    f2 = dict(FINDING, title="换了一种说法", evidence=[{"path": "src/VoucherService.java", "line": 5,
                                                     "quote": "seckillService.save(v.toSeckill());"}])
    fps = []
    for f in (FINDING, f2):
        pr = review_pr(root, DIFF, FakeChat([f], {}), verify=False)
        fps.append(to_sarif(pr)["runs"][0]["results"][0]["partialFingerprints"]["javaRiskAgent/v1"])
    assert fps[0] == fps[1] and len(fps[0]) == 32


def test_scope3_reports_aggravated_as_note_and_drops_preexisting(make_repo):
    """三分类验证（--scope3）：“加重已有问题”按 note 报出并在摘要里标出，“改动前就有”不报，缺 scope 按“这次引入”。"""
    root = make_repo({"src/VoucherService.java": HEAD_SRC})
    levels = {}
    for scope in ("introduced", "aggravated", "preexisting", None):
        v = {"keep": True, "fake": 1, **({"scope": scope} if scope else {})}
        chat = FakeChat([FINDING], v)
        pr = review_pr(root, DIFF, chat, verify=True, scope3=True)
        assert '"scope"' in chat.seen[1][1]["content"]                  # 用的是三分类提示词
        res = to_sarif(pr)["runs"][0]["results"]
        levels[scope] = res[0]["level"] if res else None
        if scope == "aggravated":
            assert "加重已有问题" in to_markdown(pr)
    assert levels == {"introduced": "error", "aggravated": "note", "preexisting": None, None: "error"}


# ---------------------------------------------------------------- 模型服务不可用时降级（上线演练 A4 补充）
ORDER_SRC = """package a;
public class VoucherOrderService {
    public void create(VoucherOrder o) {
        seckillVoucherService.update().setSql("stock = stock - 1").eq("voucher_id", o.getVoucherId()).update();
        save(o);
    }
    public void other() {
        save(null);
    }
}
"""
ORDER_DIFF = """diff --git a/src/VoucherOrderService.java b/src/VoucherOrderService.java
--- a/src/VoucherOrderService.java
+++ b/src/VoucherOrderService.java
@@ -1,4 +1,3 @@
 package a;
 public class VoucherOrderService {
-    @Transactional
     public void create(VoucherOrder o) {
@@ -7,3 +6,3 @@
     public void other() {
-        save(1);
+        save(null);
     }
"""


class DownChat(FakeChat):
    """前 ok 次调用正常，之后模型服务不可用。"""

    def __init__(self, ok=0):
        super().__init__([FINDING], {})
        self.ok = ok

    def complete(self, messages, **kw):
        from judge import LLMUnavailable
        if self.ok <= 0:
            raise LLMUnavailable("circuit open")
        self.ok -= 1
        return super().complete(messages, **kw)


def test_outage_degrades_to_rule_hits_instead_of_crashing(make_repo, tmp_path, monkeypatch):
    import pr_review
    root = make_repo({"src/VoucherOrderService.java": ORDER_SRC})
    pr = review_pr(root, ORDER_DIFF, DownChat(), verify=False)
    assert pr["status"] == "degraded"
    assert [m["status"] for m in pr["methods"]] == ["llm_unavailable", "llm_unavailable"]
    assert [(h["rule"], h["method"]) for h in pr["rule_hits"]] == [("TX.MISSING.MULTI_WRITE", "create")]
    md = to_markdown(pr)
    assert "模型服务暂时不可用" in md and "TX.MISSING.MULTI_WRITE" in md and "未经模型复核" in md
    # 命令行：降级时不写 SARIF，并告诉 GitHub Actions 跳过上传
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(pr_review, "git_diff", lambda repo, base: ORDER_DIFF)
    monkeypatch.setattr(pr_review, "Chat", lambda *a, **k: DownChat())
    monkeypatch.setattr("sys.argv", ["pr_review.py", str(root), "--base", "x", "--sarif", str(tmp_path / "r.sarif"),
                                     "--md", str(tmp_path / "r.md"), "--cache", str(tmp_path / "c")])
    pr_review.main()
    assert not (tmp_path / "r.sarif").exists() and "规则命中" in (tmp_path / "r.md").read_text(encoding="utf-8")
    assert out.read_text(encoding="utf-8") == "degraded=true\n"


def test_partial_outage_keeps_reviewed_methods_and_falls_back_only_for_the_rest(make_repo):
    root = make_repo({"src/VoucherOrderService.java": ORDER_SRC})
    pr = review_pr(root, ORDER_DIFF, DownChat(ok=1), verify=False)   # 第一个方法审完，第二个时服务挂了
    assert [m["status"] for m in pr["methods"]] == ["ok", "llm_unavailable"]
    assert pr["methods"][0]["findings"] and pr["rule_hits"] == []      # 规则只看没审完的方法（other 上没有命中）
    assert "1 个没有完成审查" in to_markdown(pr)


def test_normal_run_has_no_rule_hits_and_writes_sarif(make_repo, tmp_path, monkeypatch):
    import pr_review
    root = make_repo({"src/VoucherOrderService.java": ORDER_SRC})
    pr = review_pr(root, ORDER_DIFF, FakeChat([], {}), verify=False)
    assert pr["status"] == "ok" and pr["rule_hits"] == []
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(pr_review, "git_diff", lambda repo, base: ORDER_DIFF)
    monkeypatch.setattr(pr_review, "Chat", lambda *a, **k: FakeChat([], {}))
    monkeypatch.setattr("sys.argv", ["pr_review.py", str(root), "--base", "x", "--sarif", str(tmp_path / "r.sarif"),
                                     "--cache", str(tmp_path / "c")])
    pr_review.main()
    assert (tmp_path / "r.sarif").exists() and out.read_text(encoding="utf-8") == "degraded=false\n"


# ---- 真实提交上的噪声（上线演练 A6，方案见 eval/prnoise/PROTOCOL.md）
ASPECT_DIFF = """diff --git a/src/VoucherService.java b/src/VoucherService.java
--- a/src/VoucherService.java
+++ b/src/VoucherService.java
@@ -3,3 +3,3 @@
     public void addSeckillVoucher(Voucher v) {
-        v.setCreateTime(now());
+        // v.setCreateTime(now());
         save(v);
diff --git a/src/AutoFillAspect.java b/src/AutoFillAspect.java
new file mode 100644
--- /dev/null
+++ b/src/AutoFillAspect.java
@@ -0,0 +1,2 @@
+class AutoFillAspect {
+}
"""


def test_prompt_lists_other_changed_files_only_when_there_are_several(make_repo):
    assert changed_files(ASPECT_DIFF) == [("M", "src/VoucherService.java"), ("A", "src/AutoFillAspect.java")]
    root = make_repo({"src/VoucherService.java": HEAD_SRC})
    chat = FakeChat([], {})
    review_pr(root, ASPECT_DIFF, chat, verify=False)
    assert "A src/AutoFillAspect.java" in chat.seen[0][1]["content"]
    one = DIFF.split("diff --git a/src/Other.java")[0]
    chat = FakeChat([], {})
    review_pr(root, one, chat, verify=False)
    assert "一共改了这些" not in chat.seen[0][1]["content"]


def test_methods_with_only_comment_changes_are_not_reviewed(make_repo):
    root = make_repo({"src/VoucherService.java": HEAD_SRC.replace("        save(v);", "        // 先存券\n        save(v);")})
    d = ("--- a/src/VoucherService.java\n+++ b/src/VoucherService.java\n@@ -3,2 +3,3 @@\n"
         "     public void addSeckillVoucher(Voucher v) {\n+        // 先存券\n         save(v);\n")
    chat = FakeChat([FINDING], {})
    assert review_pr(root, d, chat, verify=False)["methods"] == [] and chat.seen == []
    chat = FakeChat([], {})                                   # 把代码注释掉不算“只改注释”
    review_pr(root, ASPECT_DIFF, chat, verify=False)
    assert len(chat.seen) == 1


def _f(title, *lines, verdict="bug", severity="high", category="cache"):
    return {"category": category, "verdict": verdict, "severity": severity, "title": title, "explanation": "", "fix": "",
            "evidence_valid": [{"path": "S.java", "line": n} for n in lines], "reported": True}


def _m(name, start, end, *fs):
    return {"path": "S.java", "class": "S", "method": name, "start": start, "end": end, "findings": list(fs), "status": "ok"}


def test_same_issue_reported_from_several_methods_is_merged():
    key = "读取缓存时把 key 写死成字符串，缓存永远不命中"
    pr = {"methods": [_m("caller", 1, 9, _f("queryWithMutex " + key, 22, 24)),
                      _m("queryWithMutex", 20, 40, _f("queryWithMutex " + key + "、都走数据库", 24), _f("正常数据误用空值缓存的 TTL", 39, severity="medium")),
                      _m("unlock", 50, 52, _f("queryWithMutex " + key, 24, 39))],
          "skipped": [], "status": "ok"}
    got = merged(pr)
    assert [(x["f"]["evidence_valid"][0]["line"], x["n"]) for x in got] == [(24, 3), (39, 1)]   # 共享第 39 行但标题不同，不合并
    assert got[0]["r"]["method"] == "queryWithMutex"          # 代表条目取证据就在自己方法里的那条
    assert len(to_sarif(pr)["runs"][0]["results"]) == 2


def test_summary_comment_is_capped_and_sorted_by_importance():
    words = ["事务未提交就删除缓存", "越权修改他人订单状态", "死循环耗尽内存", "空指针风险", "锁没有校验持有者", "时间戳单位错误", "消息没有确认"]
    fs = [_f(w, 10 + i, verdict="risk" if i < 3 else "bug", severity="low" if i < 3 else "high") for i, w in enumerate(words)]
    md = to_markdown({"methods": [_m("a", 1, 99, *fs)], "skipped": [], "status": "ok"})
    assert "发现 7 个" in md and md.count("| `S.java:") == 5 and "另有 2 个" in md
    assert md.index("空指针风险") < md.index("事务未提交就删除缓存")   # bug/high 排在 risk/low 前面
