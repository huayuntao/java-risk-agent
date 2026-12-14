import json

import prompts
from free_scan import scan_unit, unit_of
from hotspots import hotspots
from javaindex import Repo

LOCK_SRC = """package a;
public class SimpleRedisLock {
    private StringRedisTemplate stringRedisTemplate;
    public boolean tryLock(long sec) {
        return Boolean.TRUE.equals(stringRedisTemplate.opsForValue().setIfAbsent("lock:" + name, "1"));
    }
    public void unlock() {
        stringRedisTemplate.delete("lock:" + name);
    }
    public String getName() { return name; }
    public int add(int x, int y) { synchronized (this) { return x + y; } }
}
interface Api { @Transactional void save(); }
"""


def test_hotspots_pick_methods_with_side_effects_only(make_repo):
    repo = Repo(make_repo({"src/SimpleRedisLock.java": LOCK_SRC}))
    got = {m.name: rs for m, rs in hotspots(repo)}
    assert "redis" in got["tryLock"] and "redis" in got["unlock"]
    assert "lock" in got["add"]                       # synchronized 块
    assert "getName" not in got                       # 没有副作用
    assert "save" not in got                          # 接口方法没有方法体


class FakeChat:
    """自由扫描先调一次工具再给出发现列表；验证 Agent 返回固定结论。"""

    def __init__(self, findings, verdict):
        self.thinking = False
        self.findings, self.verdict = findings, verdict

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False):
        if messages[0]["content"] == prompts.VERIFIER_SYSTEM:
            return {"content": json.dumps(self.verdict), "tool_calls": [], "seconds": 0.0}
        if not any(m["role"] == "tool" for m in messages):
            return {"content": "", "tool_calls": [{"id": "t1", "name": "search_code",
                                                   "arguments": json.dumps({"pattern": "unlock"})}], "seconds": 0.0}
        return {"content": json.dumps({"findings": self.findings}, ensure_ascii=False), "tool_calls": [], "seconds": 0.0}


def _unit(root):
    m = next(m for m in Repo(root).methods() if m.name == "unlock")
    return unit_of(m)


def _f(quote, category="lock"):
    return {"category": category, "verdict": "bug", "severity": "high", "title": "释放锁不校验持有者",
            "evidence": [{"path": "src/SimpleRedisLock.java", "line": 8, "quote": quote}]}


def test_free_scan_reports_finding_with_valid_evidence(make_repo):
    root = make_repo({"src/SimpleRedisLock.java": LOCK_SRC})
    r = scan_unit(_unit(root), root, FakeChat([_f('stringRedisTemplate.delete("lock:" + name);')], {}))
    assert r["rounds"] == 2 and [t["tool"] for t in r["tool_trace"]] == ["search_code"]
    assert len(r["findings"]) == 1 and r["findings"][0]["reported"]


def test_free_scan_drops_fabricated_evidence_and_respects_verifier(make_repo):
    root = make_repo({"src/SimpleRedisLock.java": LOCK_SRC})
    r = scan_unit(_unit(root), root, FakeChat([_f("redisTemplate.unlinkAll();")], {"keep": True, "fake": 1}), verify=True)
    assert not r["findings"][0]["reported"] and "verifier" not in r["findings"][0]   # 证据是编的，不进验证 Agent
    ok = _f('stringRedisTemplate.delete("lock:" + name);')
    assert scan_unit(_unit(root), root, FakeChat([ok], {"keep": True, "fake": 2}), verify=True)["findings"][0]["reported"]
    assert not scan_unit(_unit(root), root, FakeChat([ok], {"keep": False, "fake": 6}), verify=True)["findings"][0]["reported"]


def test_free_scan_handles_empty_and_malformed_output(make_repo):
    root = make_repo({"src/SimpleRedisLock.java": LOCK_SRC})
    assert scan_unit(_unit(root), root, FakeChat([], {}))["findings"] == []
    r = scan_unit(_unit(root), root, FakeChat(["不是对象", _f("x;")], {}))
    assert len(r["findings"]) == 1 and not r["findings"][0]["reported"]
