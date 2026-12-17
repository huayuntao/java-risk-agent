"""模型服务故障时的行为（上线演练 A3，方案见 eval/faults/PROTOCOL.md）：重试与退避、熔断、坏回复不进缓存、
降级为“未经 Agent 复核”而不是丢弃、单条隔离。全部用假客户端，不发请求、不真的等待。"""
import json
from types import SimpleNamespace

import httpx
import openai
import pytest

import judge
import make_report
import run_judge
from judge import Chat, LLMUnavailable, judge_candidate

REQ = httpx.Request("POST", "https://api.example.com/chat/completions")
SRC = "\n".join([
    "public class V {",
    "    public void create(VoucherOrder o) {",
    "        seckillVoucherService.update().setSql(\"stock = stock - 1\").update();",
    "        save(o);",
    "    }",
    "}",
])
CAND = {"repo": "r", "rule": "TX.MISSING.MULTI_WRITE", "path": "V.java", "line": 2, "class": "V", "method": "create",
        "facts": {"writes": ["save"]}, "code": SRC}
BUG = json.dumps({"verdict": "bug", "severity": "high", "conclusion": "不在事务里",
                  "evidence": [{"path": "V.java", "line": 4, "quote": "save(o);"}]})
KEEP = json.dumps({"nitpick": 1, "fake": 1, "critical": 6, "keep": True, "reason": "成立"})


def resp(content="", finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None),
                                                    finish_reason=finish)],
                           usage=SimpleNamespace(model_dump=lambda: {"prompt_tokens": 10, "completion_tokens": 5}))


def rate_limited(retry_after="3"):
    return openai.RateLimitError("rate limited", response=httpx.Response(429, request=REQ, headers={"retry-after": retry_after}),
                                 body=None)


class Script:
    """按顺序吐出预设的结果；元素是异常就抛出。记录调用次数和每次请求的 messages。"""

    def __init__(self, *items):
        self.items, self.calls = list(items), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, model, messages, max_tokens, **kw):
        self.calls.append(json.loads(json.dumps(messages)))
        x = self.items.pop(0)
        if isinstance(x, Exception):
            raise x
        return x


def make_chat(tmp_path, client, **kw):
    c = Chat(tmp_path / "cache", client=client, **kw)
    c.sleeps = []
    c.sleep = c.sleeps.append
    return c


MSG = [{"role": "user", "content": "hi"}]


def test_retries_retriable_errors_and_honours_retry_after(tmp_path):
    cl = Script(rate_limited("3"), openai.APITimeoutError(request=REQ), resp('{"a": 1}'))
    chat = make_chat(tmp_path, cl)
    assert chat.complete(MSG)["content"] == '{"a": 1}'
    assert len(cl.calls) == 3
    assert chat.sleeps[0] == 3.0                       # 按 retry-after
    assert 1.0 <= chat.sleeps[1] <= 2.0                # 指数退避 2^1 × [0.5, 1]
    assert chat.complete(MSG)["content"] == '{"a": 1}' and len(cl.calls) == 3  # 成功结果进缓存


def test_gives_up_after_retries_and_opens_the_circuit(tmp_path):
    t = [0.0]
    cl = Script(*[openai.APITimeoutError(request=REQ)] * 9)
    chat = make_chat(tmp_path, cl)
    chat.breaker.now = lambda: t[0]
    for i in range(3):
        with pytest.raises(LLMUnavailable):
            chat.complete([{"role": "user", "content": f"q{i}"}])
    assert len(cl.calls) == 9                          # 每个请求 1 次 + 重试 2 次
    with pytest.raises(LLMUnavailable, match="circuit open"):
        chat.complete([{"role": "user", "content": "q3"}])
    assert len(cl.calls) == 9                          # 熔断期间不再发请求、不等超时
    t[0] = 61.0
    cl.items = [resp("{}")]
    assert chat.complete([{"role": "user", "content": "q4"}])["content"] == "{}"  # 冷却后探测成功，熔断关闭
    assert chat.breaker.allow()


def test_non_retriable_error_fails_fast(tmp_path):
    bad = openai.BadRequestError("context too long", response=httpx.Response(400, request=REQ), body=None)
    cl = Script(bad)
    chat = make_chat(tmp_path, cl)
    with pytest.raises(LLMUnavailable, match="BadRequestError"):
        chat.complete(MSG)
    assert len(cl.calls) == 1


def test_blank_or_truncated_output_is_retried_and_never_cached(tmp_path):
    cl = Script(resp(""), resp('{"verdict": "b', finish="length"), resp('{"ok": true}'))
    chat = make_chat(tmp_path, cl)
    assert chat.complete(MSG)["content"] == '{"ok": true}'
    assert len(list((tmp_path / "cache").glob("*.json"))) == 1   # 只缓存了好结果

    cl2 = Script(resp(""), resp(""), resp(""))
    chat2 = make_chat(tmp_path / "b", cl2)
    assert chat2.complete(MSG)["content"] == ""                 # 一直坏：返回给上层处理，不抛异常
    assert not list((tmp_path / "b" / "cache").glob("*.json"))  # 也不缓存
    assert chat2.breaker.fails == 0                             # 服务是通的，不算熔断失败


def test_bad_output_already_in_cache_is_not_reused(tmp_path):
    chat = make_chat(tmp_path, Script(resp('{"fresh": 1}')))
    key_file = None
    chat.complete(MSG)
    key_file = next((tmp_path / "cache").glob("*.json"))
    key_file.write_text(json.dumps({"content": "", "tool_calls": [], "usage": {}}), encoding="utf-8")  # 模拟修复前缓存的空白回复
    chat.client = Script(resp('{"fresh": 2}'))
    assert chat.complete(MSG)["content"] == '{"fresh": 2}'


def test_detector_unavailable_degrades_instead_of_dropping(tmp_path, make_repo):
    root = make_repo({"V.java": SRC})
    chat = make_chat(tmp_path, Script(*[openai.InternalServerError("boom", response=httpx.Response(503, request=REQ), body=None)] * 3))
    r = judge_candidate(CAND, root, chat)
    assert r["status"] == "llm_unavailable" and r["needs_review"] and not r["kept"]


def test_verifier_prose_gets_one_follow_up(tmp_path, make_repo):
    root = make_repo({"V.java": SRC})
    cl = Script(resp(BUG), resp("我认为结论基本成立。"), resp(KEEP))
    r = judge_candidate(CAND, root, make_chat(tmp_path, cl), max_tool_rounds=0)
    assert r["status"] == "ok" and r["kept"]
    assert "不是合法 JSON" in cl.calls[-1][-1]["content"]


def test_verifier_garbage_is_flagged_not_silently_dropped(tmp_path, make_repo):
    root = make_repo({"V.java": SRC})
    cl = Script(resp(BUG), resp("嗯"), resp("还是不行"))
    r = judge_candidate(CAND, root, make_chat(tmp_path, cl), max_tool_rounds=0)
    assert r["status"] == "verifier_bad_output" and r["needs_review"] and not r["kept"]


def test_one_bad_candidate_does_not_abort_the_batch(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise KeyError("rule card missing")
    monkeypatch.setattr(run_judge, "judge_candidate", boom)
    r = run_judge.judge_one(CAND, tmp_path, chat=None)
    assert r["status"] == "error" and r["needs_review"] and r["key"] == "r|TX.MISSING.MULTI_WRITE|V.java|2"


def test_report_lists_unreviewed_hits_separately():
    pending = {"rule": "TX.MISSING.MULTI_WRITE", "path": "V.java", "line": 2, "status": "llm_unavailable"}
    md = make_report.render_repo("r", [], [pending])
    assert "需要人工确认" in md and "`V.java:2`" in md and "llm_unavailable" in md
    assert "需要人工确认" not in make_report.render_repo("r", [])


# ---------------------------------------------------------------- 整次运行的时间预算（A4 补充：CI 作业有总超时）
class Recorder:
    def __init__(self, *items):
        self.items, self.kws = list(items), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, model, messages, max_tokens, **kw):
        self.kws.append(kw)
        x = self.items.pop(0)
        if isinstance(x, Exception):
            raise x
        return x


def test_deadline_caps_request_timeout_and_stops_before_sending(tmp_path):
    t = [0.0]
    cl = Recorder(resp('{"a": 1}'))
    chat = make_chat(tmp_path, cl)
    chat.now = lambda: t[0]
    chat.deadline = 12.0
    assert chat.complete(MSG)["content"] == '{"a": 1}'
    assert cl.kws[0]["timeout"] == 12.0                       # 单次超时不超过剩余时间（默认 30 秒）
    t[0] = 8.0                                                 # 只剩 4 秒，不够一次请求
    with pytest.raises(LLMUnavailable, match="deadline"):
        chat.complete([{"role": "user", "content": "q2"}])
    assert len(cl.kws) == 1 and chat.breaker.fails == 0        # 没发请求，也不算上游故障
    assert chat.complete(MSG)["content"] == '{"a": 1}'         # 缓存命中照常返回


def test_deadline_stops_retrying_a_hanging_upstream(tmp_path):
    t = [0.0]

    class Hang(Recorder):
        def create(self, model, messages, max_tokens, **kw):
            self.kws.append(kw)
            t[0] += kw["timeout"]
            raise openai.APITimeoutError(request=REQ)
    cl = Hang()
    chat = make_chat(tmp_path, cl)
    chat.now = lambda: t[0]
    chat.sleep = lambda s: t.__setitem__(0, t[0] + s)
    chat.deadline = 50.0
    with pytest.raises(LLMUnavailable, match="deadline"):
        chat.complete(MSG)
    assert [k["timeout"] for k in cl.kws][0] == 30.0 and len(cl.kws) == 2   # 第二次只给剩下的时间，之后不再重试
    assert t[0] <= 50.0 and chat.breaker.fails == 0
