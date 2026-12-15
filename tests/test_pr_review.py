import json

import prompts
from javaindex import Repo
from pr_review import changed_methods, parse_diff, reverse_diff, review_pr, to_markdown, to_sarif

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
