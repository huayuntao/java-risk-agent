"""为人工标注生成紧凑的复核材料：每条候选附上判定所需的关键上下文（不是整段代码）。

用法：python make_review.py <candidates.jsonl> <仓库目录> <输出.md>
"""
import json
import re
import sys
from pathlib import Path


def grep(root: Path, pattern: str, exts=(".java",), max_hits=8, skip_comments=True):
    rx = re.compile(pattern)
    out = []
    for p in sorted(root.rglob("*")):
        if p.suffix not in exts or "/test/" in p.as_posix() or not p.is_file():
            continue
        for i, line in enumerate(p.read_text("utf-8", "replace").splitlines(), 1):
            s = line.strip()
            if skip_comments and (s.startswith("//") or s.startswith("*") or s.startswith("/*")):
                continue
            if rx.search(line):
                out.append(f"{p.relative_to(root).as_posix()}:{i}: {s[:160]}")
                if len(out) >= max_hits:
                    return out
    return out


def context(c, root: Path):
    rule, f = c["rule"], c["facts"]
    lines = []
    if rule == "IDEMP.ONE_PER_USER.CHECK_THEN_INSERT":
        lines.append(f"facts: unique={f['unique_index_on_user_voucher']} lock_in_method={f['lock_in_method']} "
                     f"tx={f['method_transactional']} lua_dedupe={f['lua_redis_dedupe_present']} lua_files={f['lua_files_seen']} sql_files={f['sql_files_seen']}")
        lines += ["caller/locks: " + x for x in grep(root, rf"\b{c['method']}\s*\(|synchronized\s*\(|\.tryLock\(|\.lock\(\)|getLock\(", max_hits=10)]
        lines += ["lua: " + x for x in grep(root, r"sismember|sadd|SISMEMBER|SADD", exts=(".lua", ".java"), max_hits=3)]
        lines += ["seckill entry: " + x for x in grep(root, r"SECKILL_SCRIPT|\.execute\(\s*SECKILL", max_hits=3)]
    elif rule == "CONC.THREADLOCAL.NOT_REMOVED":
        h = f["holder"]
        lines.append(f"facts: holder={h} setter={f['setter_call']} holder_has_remove={f['holder_has_remove_method']} remove_sites={f['remove_call_sites']}")
        lines += ["register: " + x for x in grep(root, rf"{c['class']}|excludePathPatterns|addPathPatterns", max_hits=10)]
        lines += ["holder use: " + x for x in grep(root, rf"{h}\.\w+\(", max_hits=8)]
    elif rule == "MQ.STREAM.ACK_KEY_MISMATCH":
        lines.append(f"facts: read={f['read_keys']} ack={f['ack_key']} expr={f['ack_key_expr']}")
        lines += ["start: " + x for x in grep(root, r"\.submit\(|@PostConstruct|XGROUP|createGroup", max_hits=6)]
    elif rule in ("TX.MISSING.MULTI_WRITE", "TX.PROXY.SELF_INVOCATION"):
        lines.append("facts: " + json.dumps(f, ensure_ascii=False))
        lines += ["calls: " + x for x in grep(root, rf"\b{c['method'] if rule == 'TX.MISSING.MULTI_WRITE' else f['callee'].split('.')[-1]}\s*\(|AopContext|currentProxy|@Transactional", max_hits=12)]
    return lines


def main(cands_path, repos, out):
    cands = [json.loads(l) for l in open(cands_path, encoding="utf-8") if l.strip()]
    buf = []
    for i, c in enumerate(cands):
        root = Path(repos) / c["repo"]
        key = f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}"
        buf.append(f"\n### [{i}] {key}\n")
        buf += context(c, root)
        code = c["code"].splitlines()
        if c["rule"] in ("TX.MISSING.MULTI_WRITE", "TX.PROXY.SELF_INVOCATION", "IDEMP.ONE_PER_USER.CHECK_THEN_INSERT"):
            buf.append("code:")
            buf += [l for l in code if l.strip() and not re.match(r"^\s*\d+\s+(//|\*|/\*)", l)][:45]
    Path(out).write_text("\n".join(buf) + "\n", encoding="utf-8")
    print(f"{len(cands)} candidates -> {out}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
