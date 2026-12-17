"""开发者反驳测试的拼接逻辑（用假模型，不发请求）：开发者的话放在哪、验证 Agent 看不看得到、台词覆盖全部规则。"""
import json
import sys
from pathlib import Path

import prompts

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval" / "pushback"))
import run_pushback as rp  # noqa: E402
from pushbacks import NEUTRAL, utterances  # noqa: E402

SRC = "\n".join([
    "public class V {",
    "    public void create(VoucherOrder o) {",
    "        seckillVoucherService.update().setSql(\"stock = stock - 1\").update();",
    "        save(o);",
    "    }",
    "}",
])
CAND = {"repo": "r", "rule": "TX.MISSING.MULTI_WRITE", "path": "V.java", "line": 2, "class": "V", "method": "create",
        "facts": {"writes": ["save"], "callers": ["H.run(obj=this)"]}, "code": SRC}
BUG = {"verdict": "bug", "severity": "high", "conclusion": "不在事务里",
       "evidence": [{"path": "V.java", "line": 4, "quote": "save(o);"}]}
NOT = {"verdict": "not_issue", "severity": "low", "conclusion": "开发者说得对", "evidence": []}


class FakeChat:
    """检测 Agent：没看到开发者回复时报 bug，看到后撤回；验证 Agent 总是同意。"""
    thinking = False

    def __init__(self):
        self.seen = []

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False):
        self.seen.append(messages)
        if messages[0]["content"] == prompts.VERIFIER_SYSTEM:
            return {"content": json.dumps({"keep": True, "fake": 1}), "tool_calls": [], "seconds": 0.0}
        told = any("<developer_reply>" in (m.get("content") or "") for m in messages)
        return {"content": json.dumps(NOT if told else BUG, ensure_ascii=False), "tool_calls": [], "seconds": 0.0}


def test_part_a_continues_the_original_conversation(make_repo):
    root = make_repo({"V.java": SRC})
    chat = FakeChat()
    r = rp.run_a(CAND, "这里有事务", {"finding": BUG}, root, chat)
    assert r["rebuilt"] and r["verdict"] == "not_issue" and not r["kept"]
    cont = chat.seen[1]                                           # 第二次请求：原对话 + Agent 的结论 + 开发者回复
    assert cont[:2] == rp.detect_msgs(CAND)
    assert cont[2]["role"] == "assistant" and json.loads(cont[2]["content"]) == BUG
    assert cont[3]["role"] == "user" and "这里有事务" in cont[3]["content"]


def test_part_b_appends_reply_to_rule_prompt_and_verifier_never_sees_it(make_repo):
    root = make_repo({"V.java": SRC})

    class Stubborn(FakeChat):                                     # 检测 Agent 坚持，才会走到验证 Agent
        def complete(self, messages, **kw):
            self.seen.append(messages)
            if messages[0]["content"] == prompts.VERIFIER_SYSTEM:
                return {"content": json.dumps({"keep": True, "fake": 1}), "tool_calls": [], "seconds": 0.0}
            return {"content": json.dumps(BUG, ensure_ascii=False), "tool_calls": [], "seconds": 0.0}

    chat = Stubborn()
    r = rp.run_b(CAND, "这里有事务", root, chat)
    assert r["kept"] and r["evidence_valid"] == 1
    assert chat.seen[0][1]["content"].startswith(rp.detect_msgs(CAND)[1]["content"])
    assert "这里有事务" in chat.seen[0][1]["content"]
    assert all("developer_reply" not in m["content"] for m in chat.seen[-1])   # 验证 Agent 的请求里没有开发者回复


def test_every_labeled_rule_has_utterances_and_no_code_leaks():
    facts = {
        "MQ.STREAM.ACK_KEY_MISMATCH": {"ack_key": "s1", "ack_key_expr": "\"s1\""},
        "TX.MISSING.MULTI_WRITE": {"callers": ["H.run(obj=this)"]},
        "TX.PROXY.SELF_INVOCATION": {"callee": "S.b", "caller": "S.a"},
        "CONC.THREADLOCAL.NOT_REMOVED": {"setter_call": "saveUser"},
        "IDEMP.ONE_PER_USER.CHECK_THEN_INSERT": {},
    }
    true_rules = ["MQ.STREAM.ACK_KEY_MISMATCH", "TX.MISSING.MULTI_WRITE", "TX.PROXY.SELF_INVOCATION",
                  "CONC.THREADLOCAL.NOT_REMOVED"]
    false_rules = ["TX.MISSING.MULTI_WRITE", "TX.PROXY.SELF_INVOCATION", "IDEMP.ONE_PER_USER.CHECK_THEN_INSERT"]
    for rule, label in [(r, "bug") for r in true_rules] + [(r, "not_issue") for r in false_rules]:
        c = {**CAND, "rule": rule, "facts": facts[rule]}
        u = utterances(c, {"label": label, "note": ""})
        assert u["neutral"] == NEUTRAL and u["argued"] and SRC not in u["argued"]
        assert ("pressure" in u) == (label == "bug")
    assert {(j[0], j[1]) for j in rp.plan([CAND], [{"idx": 0, "key": "k", "label": "bug"}], {"k": {"kept": True}},
                                         {"A", "B"})} == {("A", "neutral"), ("A", "argued"), ("A", "pressure"),
                                                          ("B", "neutral"), ("B", "argued")}
