"""模型版本漂移（上线演练 A5）：模型名是别名，供应商会在不改名的情况下换版本；缓存和门禁都要认版本。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval" / "gate"))
from release_gate import gate  # noqa: E402
from test_llm_faults import MSG, Script, make_chat, resp  # noqa: E402


def versioned(content, fp):
    r = resp(content)
    r.system_fingerprint = fp
    return r


def test_pinned_version_ignores_cache_from_other_versions(tmp_path):
    old = make_chat(tmp_path, Script(versioned('{"v": "old"}', "fp-old")))
    assert old.complete(MSG)["content"] == '{"v": "old"}'
    assert old.fingerprints == {"fp-old": 1}

    # 不固定版本：供应商升级以后仍然命中旧缓存（这正是会让门禁假通过的行为）
    stale = make_chat(tmp_path, Script())
    assert stale.complete(MSG)["content"] == '{"v": "old"}' and stale.fingerprints == {"fp-old": 1}

    # 固定版本：旧缓存不用，重新请求；旧缓存文件不被覆盖
    new = make_chat(tmp_path, Script(versioned("ok", "fp-new"), versioned('{"v": "new"}', "fp-new")))
    assert new.pin_version() == "fp-new"
    assert new.complete(MSG)["content"] == '{"v": "new"}'
    assert new.complete(MSG)["content"] == '{"v": "new"}'      # 同版本的缓存可以复用
    assert new.fingerprints == {"fp-new": 2}
    assert make_chat(tmp_path, Script()).complete(MSG)["content"] == '{"v": "old"}'


def test_cache_without_fingerprint_counts_as_unknown(tmp_path):
    c = make_chat(tmp_path, Script(resp('{"a": 1}')))          # 回复里没有指纹
    c.complete(MSG)
    assert c.fingerprints == {"unknown": 1}


def test_gate_rejects_results_without_a_single_known_version():
    labels = {"a": {"label": "bug"}, "b": {"label": "not_issue"}}
    rs = {"a": {"kept": True}, "b": {"kept": False}}
    assert gate(labels, rs, rs, fingerprints={"fp": 5})["verdict"] == "PASS"
    for fps in ({}, {"unknown": 5}, {"fp": 4, "unknown": 1}, {"fp1": 3, "fp2": 2}):
        assert gate(labels, rs, rs, fingerprints=fps)["verdict"] == "FAIL", json.dumps(fps)


def test_gate_warns_when_cost_shifts_but_verdicts_do_not():
    labels = {"a": {"label": "bug"}, "b": {"label": "not_issue"}}
    rs = {"a": {"kept": True}, "b": {"kept": False}}
    use = lambda prompt: {"candidates": 2, "prompt": prompt}  # noqa: E731
    assert gate(labels, rs, rs, fingerprints={"fp": 1}, usage=[use(1000), use(1100)])["verdict"] == "PASS"
    res = gate(labels, rs, rs, fingerprints={"fp": 1}, usage=[use(1000), use(1300)])
    assert res["verdict"] == "WARN" and round(res["cost"]["change"], 2) == 0.30
    assert gate(labels, rs, rs, fingerprints={"fp": 1}, usage=[None, use(1300)])["verdict"] == "PASS"   # 没有用量记录就不检查
