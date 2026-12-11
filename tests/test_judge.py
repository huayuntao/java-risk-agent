"""判定流水线里的确定性部分：证据校验、JSON 解析、只读工具的边界，以及“检测 → 校验 → 复核”的串联逻辑（用假模型）。"""
import json

import judge
import prompts
from judge import judge_candidate, parse_json, validate_evidence
from repo_tools import call_tool

SRC = "\n".join([
    "public class V {",
    "    public void create(VoucherOrder o) {",
    "        seckillVoucherService.update().setSql(\"stock = stock - 1\").update();",
    "        save(o);",
    "    }",
    "}",
])


def test_validate_evidence_accepts_quotes_near_the_cited_line(make_repo):
    root = make_repo({"V.java": SRC})
    ok = validate_evidence({"evidence": [
        {"path": "V.java", "line": 4, "quote": "save(o);"},
        {"path": "V.java", "line": 3, "quote": "save( o );"},            # 空白不敏感，±3 行窗口
        {"path": "V.java", "line": 1, "quote": "deleteAll();"},          # 编造的原文
        {"path": "../outside.java", "line": 1, "quote": "x"},           # 路径穿越
        {"path": "V.java", "line": "abc", "quote": "save(o);"},        # 行号不合法
    ]}, root)
    assert [e["line"] for e in ok] == [4, 3]


def test_parse_json_tolerates_prose_around_the_object():
    assert parse_json('结论如下：\n```json\n{"verdict": "bug"}\n```') == {"verdict": "bug"}
    assert parse_json("no json here") is None
    assert parse_json("{broken") is None


def test_repo_tools_stay_inside_the_repository(make_repo, tmp_path):
    (tmp_path / "secret.txt").write_text("TOKEN", encoding="utf-8")
    root = make_repo({"V.java": SRC, "src/test/java/T.java": "class T { void save(){} }"})
    assert "工具出错" in call_tool(root, "read_file", {"path": "../secret.txt"})
    out = call_tool(root, "read_file", {"path": "V.java", "start_line": 3, "end_line": 4})
    assert out.startswith("<untrusted_repo_content>") and "save(o);" in out and "public class V" not in out
    hits = call_tool(root, "search_code", {"pattern": r"save\("})
    assert "V.java:4" in hits and "T.java" not in hits                 # 测试目录不搜
    assert "未知工具" in call_tool(root, "rm_rf", {})


def test_get_table_ddl_finds_unique_index(make_repo):
    root = make_repo({"db/init.sql": "CREATE TABLE `tb_voucher_order` (`id` bigint) ENGINE=InnoDB;\n"
                                     "ALTER TABLE tb_voucher_order ADD UNIQUE KEY uk (user_id, voucher_id);\n"})
    out = call_tool(root, "get_table_ddl", {"table": "tb_voucher_order"})
    assert "CREATE TABLE" in out and "UNIQUE KEY uk" in out


class FakeChat:
    """按脚本返回的假模型：检测 Agent 先调一次工具再给结论，验证 Agent 返回固定结论。"""

    def __init__(self, finding, verdict):
        self.thinking = False
        self.finding, self.verdict = finding, verdict
        self.calls = []

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False):
        self.calls.append(messages[0]["content"][:20])
        if messages[0]["content"] == prompts.VERIFIER_SYSTEM:
            return {"content": json.dumps(self.verdict), "tool_calls": [], "seconds": 0.0}
        if not any(m["role"] == "tool" for m in messages):
            return {"content": "", "tool_calls": [{"id": "t1", "name": "read_file",
                                                   "arguments": json.dumps({"path": "V.java"})}], "seconds": 0.0}
        return {"content": json.dumps(self.finding, ensure_ascii=False), "tool_calls": [], "seconds": 0.0}


CAND = {"repo": "r", "rule": "TX.MISSING.MULTI_WRITE", "path": "V.java", "line": 2, "class": "V", "method": "create",
        "facts": {"writes": ["save"]}, "code": SRC}


def _finding(quote):
    return {"verdict": "bug", "severity": "high", "conclusion": "扣库存和写订单不在同一事务",
            "evidence": [{"path": "V.java", "line": 4, "quote": quote}]}


def test_pipeline_keeps_verified_finding(make_repo):
    root = make_repo({"V.java": SRC})
    chat = FakeChat(_finding("save(o);"), {"keep": True, "fake": 1, "nitpick": 1, "critical": 5})
    r = judge_candidate(CAND, root, chat)
    assert r["kept"] and r["evidence_valid"] == 1
    assert [t["tool"] for t in r["tool_trace"]] == ["read_file"] and r["rounds"] == 2


def test_pipeline_drops_finding_with_fabricated_evidence_without_calling_verifier(make_repo):
    root = make_repo({"V.java": SRC})
    chat = FakeChat(_finding("orderMapper.deleteAll();"), {"keep": True, "fake": 1})
    r = judge_candidate(CAND, root, chat)
    assert not r["kept"] and r["evidence_valid"] == 0 and r["verifier"] is None
    assert not any(c == prompts.VERIFIER_SYSTEM[:20] for c in chat.calls)


def test_pipeline_respects_verifier_veto(make_repo):
    root = make_repo({"V.java": SRC})
    r = judge_candidate(CAND, root, FakeChat(_finding("save(o);"), {"keep": False, "fake": 7}))
    assert not r["kept"]
    r = judge_candidate(CAND, root, FakeChat(_finding("save(o);"), {"keep": True, "fake": 6}))
    assert not r["kept"]                                                 # keep 但“与代码不符”打分过高也不保留


def test_no_tools_mode_answers_directly(make_repo, monkeypatch):
    root = make_repo({"V.java": SRC})
    seen = {}

    def fake_detect(c, root, chat, max_tool_rounds=3):
        seen["rounds"] = max_tool_rounds
        return {"finding": {"verdict": "not_issue"}, "trace": [], "rounds": 1}

    monkeypatch.setattr(judge, "detect", fake_detect)
    r = judge_candidate(CAND, root, FakeChat({}, {}), max_tool_rounds=0)
    assert seen["rounds"] == 0 and not r["kept"] and r["verifier"] is None
