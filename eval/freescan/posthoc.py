"""事后分析（不在 PROTOCOL.md 里，看过结果后才加的，报告时单独标注）：细粒度归因。

预先定的归因只看“类别 + 文件”：原仓库同一方法上有同类发现就算无法归因。看结果发现这太粗了：
对正确的锁代码，Agent 也会报“锁标识用线程 id”“没有续期”这类同属 lock 类别的问题，于是几乎所有变异体都无法归因。
这里改成看发现的文字有没有描述注入的那个缺陷本身（每个算子一组固定的关键词），原仓库同一方法上没有这样的发现才算检出。
位置约束不变：证据要通过校验并落在目标文件里。

用法：python posthoc.py <mutants.jsonl> <results.jsonl> [--show 算子前缀]
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mutation"))
from run_freescan import OUT_OF_RULE, norm_path  # noqa: E402
from run_mutation import fmt  # noqa: E402

NEG = r"(未|没有|没|不|从不|缺少|缺失|忘记|漏)"
# 第二版（看过第一版的误匹配后改的）：第一版用“否定词 + 25 字内出现事务”，会把“Redis 写入在事务提交前执行”
# “缓存清理没有放到事务提交之后”这类说提交时机的发现也算进去。现在只认“缺少事务注解 / 不在同一个事务里”。
TX_MISSING = re.compile(r"(没有|未|缺少|缺失|忘记|漏|无)(加|标注|添加|使用|声明|开启|在|被|放在|包在|纳入)?.{0,6}"
                        r"(@?Transactional|事务注解|事务(?!.{0,3}(提交|同步|回调|之后|后)))"
                        r"|不在(同一个?|一个)事务|非事务|各自(独立)?(自动)?提交", re.I)
DESCRIBES = {  # 算子 → 描述注入缺陷本身的说法
    "M1_TL_DROP_REMOVE": re.compile(NEG + r".{0,15}(remove|清理|清除|清空|移除|回收)", re.I),
    "M2_TX_PROXY_BYPASS": re.compile(r"(this|自调用|内部调用|同类调用|自身调用|本类.{0,4}调用|直接调用).{0,40}(事务|Transactional|代理)"
                                     r"|(绕过|不经过|没有经过|未经过).{0,6}代理", re.I),
    "M3_TX_ON_LOCK_HOLDER": re.compile(r"(锁|unlock|解锁).{0,25}(事务提交前|提交之前|先于.{0,6}提交|事务.{0,6}(未|没有)提交)"
                                       r"|事务.{0,12}(提交前|未提交|还没提交).{0,15}(释放|解锁|unlock)", re.I),
    "M4_ACK_WRONG_KEY": re.compile(r"(ack|确认).{0,40}(不一致|错误|不同|用错|写错|不匹配|错)"
                                   r"|(不一致|用错|写错|不匹配).{0,40}(ack|确认)", re.I),
    "M5a_TX_DROP_STOCK": TX_MISSING,
    "M5b_TX_DROP_MULTI_WRITE": TX_MISSING,
    "O1_UNLOCK_NO_OWNER_CHECK": re.compile(NEG + r".{0,4}(校验|检查|判断|验证|核对|比对).{0,20}(持有|归属|owner|自己|当前线程|标识)"
                                           r"|直接.{0,8}(delete|删除|del).{0,30}(误删|他人|别人|其他)", re.I),
    "O2_LOCK_NO_TTL": re.compile(NEG + r".{0,8}(设置|设|加|指定|带).{0,10}(过期|TTL|超时|expire)|永久(残留|持有|存在|不释放)", re.I),
    "O3_CACHE_DELETE_FIRST": re.compile(r"先.{0,4}删.{0,8}缓存.{0,12}(再|后|然后).{0,8}(更新|写|改|修改)"
                                        r"|删除?缓存.{0,12}(早于|先于|在.{0,6}之前).{0,12}(更新|写|数据库)", re.I),
}


def describes(f: dict, op: str, paths: set[str]) -> bool:
    if not f.get("reported") or not any(norm_path(e.get("path")) in paths for e in f.get("evidence_valid") or []):
        return False
    return bool(DESCRIBES[op].search(f"{f.get('title') or ''} {f.get('explanation') or ''}"))


def main(mutants, results, show=""):
    muts = [json.loads(l) for l in open(mutants, encoding="utf-8") if l.strip()]
    res = [json.loads(l) for l in open(results, encoding="utf-8") if l.strip()]
    by = collections.defaultdict(list)
    for r in res:
        if r["kind"] in ("mutant", "original"):
            by[(r["cfg"], r["kind"], r["mid"])].append(r)
    cfgs = [c for c in ("cheap", "full") if not any(r["cfg"] == c and "error" in r for r in res)]
    stat = collections.defaultdict(lambda: collections.defaultdict(int))
    for m in muts:
        paths = {norm_path(t["path"]) for t in m["targets"]}
        s = stat[m["op"]]
        s["n"] += 1
        for cfg in cfgs:
            mh = [f for r in by[(cfg, "mutant", m["id"])] for f in r["findings"] if describes(f, m["op"], paths)]
            oh = [f for r in by[(cfg, "original", m["id"])] for f in r["findings"] if describes(f, m["op"], paths)]
            s[f"{cfg}_det"] += bool(mh) and not oh
            s[f"{cfg}_both"] += bool(mh) and bool(oh)
            if show and m["op"].startswith(show):
                print(f"[{cfg}] {m['id']} 检出={bool(mh) and not oh} 变异体:{[f['title'][:50] for f in mh][:2]} 原仓库:{[f['title'][:50] for f in oh][:2]}")
    print("| 算子 | 变异体 | " + " | ".join(f"{c} 检出 | {c} 原仓库也报" for c in cfgs) + " |")
    print("|---|---|" + "---|---|" * len(cfgs))

    def row(name, ops):
        t = collections.defaultdict(int)
        for op in ops:
            for k, v in stat[op].items():
                t[k] += v
        print(f"| {name} | {t['n']} | " + " | ".join(f"{fmt(t[f'{c}_det'], t['n'])} | {t[f'{c}_both']}" for c in cfgs) + " |")

    for op in DESCRIBES:
        if stat[op]["n"]:
            row(op, [op])
    row("**规则外（M5b、O1–O3）**", [o for o in DESCRIBES if o in OUT_OF_RULE])
    row("**规则内（M1–M5a）**", [o for o in DESCRIBES if o not in OUT_OF_RULE])
    row("**全部**", list(DESCRIBES))


if __name__ == "__main__":
    args = sys.argv[1:]
    show = args[args.index("--show") + 1] if "--show" in args else ""
    main(args[0], args[1], show)
