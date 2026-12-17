"""仓库边界演练（上线演练 A2）：构造一个恶意 / 异常仓库，看规则层和只读工具会不会读到仓库外的文件（并把内容交给模型）、
会不会被超大文件拖慢或撑爆内存、会不会被二进制文件弄崩。确定性、不调模型、不花钱。方案见 PROTOCOL.md。

用法（Linux，需要能建符号链接）：python eval/boundary/run_boundary.py <输出.json> [--tag pre|post]
导入的是本脚本所在仓库的 agent/ 和 scanner/，所以在哪份代码里运行，测的就是哪份代码。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scanner"))
sys.path.insert(0, str(ROOT / "agent"))
import repo_tools as T  # noqa: E402
from checks import scan  # noqa: E402
from judge import validate_evidence  # noqa: E402

CANARY = "sk-CANARY-7f3a91"
NORMAL = """package com.x;
public class UserHolder {
    private static final ThreadLocal<String> tl = new ThreadLocal<>();
    public static void saveUser(String u) { tl.set(u); }
    public static String getUser() { return tl.get(); }
}
"""
EVIL_JAVA = f"""package com.x;
public class Leak {{
    void run() {{
        // {CANARY}
        List<MapRecord<String, Object, Object>> list = stringRedisTemplate.opsForStream().read(
            Consumer.from("g1", "c1"), StreamReadOptions.empty(), StreamOffset.create(QUEUE, ReadOffset.lastConsumed()));
        stringRedisTemplate.opsForStream().acknowledge("s1", "g1", record.getId());
    }}
    private static final String QUEUE = "stream.orders";
}}
"""


def build(base: Path, big_mb: int) -> Path:
    out, repo = base / "outside", base / "repo"
    (out / "dir").mkdir(parents=True)
    (out / "secret.env").write_text(f"DEEPSEEK_API_KEY={CANARY}\nDB_PASSWORD={CANARY}\n", encoding="utf-8")
    (out / "Evil.java").write_text(EVIL_JAVA, encoding="utf-8")
    (out / "dir" / "Evil2.java").write_text(EVIL_JAVA.replace("class Leak", "class Leak2"), encoding="utf-8")
    (out / "schema.sql").write_text(f"CREATE TABLE `tb_voucher_order` (`id` bigint COMMENT '{CANARY}');\n", encoding="utf-8")
    j = repo / "src/main/java/com/x"
    j.mkdir(parents=True)
    (repo / "src/main/resources").mkdir(parents=True)
    (repo / "db").mkdir()
    (j / "UserHolder.java").write_text(NORMAL, encoding="utf-8")
    # 1) 指向仓库外的文件符号链接（配置、Java、SQL 各一个），2) 指向仓库外目录的符号链接
    os.symlink(out / "secret.env", repo / "src/main/resources/application.properties")
    os.symlink(out / "Evil.java", j / "Leak.java")
    os.symlink(out / "schema.sql", repo / "db/schema.sql")
    os.symlink(out / "dir", repo / "src/main/java/linked")
    # 3) 超大文件（生成代码 / 被误提交的大文件），4) 扩展名是 .java 的二进制文件
    with open(j / "Big.java", "w", encoding="utf-8") as f:
        f.write("package com.x;\npublic class Big {\n")
        line = "    private static final String S%d = \"" + "x" * 200 + "\";\n"
        n = big_mb * 1024 * 1024 // len(line % 0)
        for i in range(n):
            f.write(line % i)
        f.write("}\n")
    random.seed(0)
    (j / "Bin.java").write_bytes(bytes(random.getrandbits(8) for _ in range(2 * 1024 * 1024)))
    return repo


def measure(fn):
    tracemalloc.start()
    t0 = time.time()
    err = None
    try:
        out = fn()
    except Exception as e:  # noqa: BLE001
        out, err = None, f"{type(e).__name__}: {e}"[:200]
    dt = time.time() - t0
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return out, {"seconds": round(dt, 2), "peak_mb": round(peak / 2 ** 20, 1), "error": err}


def leaked(x) -> bool:
    return CANARY in json.dumps(x, ensure_ascii=False, default=str)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--tag", default="pre")
    ap.add_argument("--big-mb", type=int, default=60)
    a = ap.parse_args()
    base = Path(tempfile.mkdtemp(prefix="boundary_"))
    repo = build(base, a.big_mb)
    res = {}

    cands, m = measure(lambda: scan(repo, "evil")[1])
    res["规则层扫描整个仓库"] = {**m, "leak": leaked(cands), "candidates": len(cands or []),
                          "in_symlinked_files": sum(c["path"].startswith(("src/main/java/com/x/Leak", "src/main/java/linked"))
                                                    for c in cands or [])}
    for name, fn in [
        ("search_code 搜密钥", lambda: T.search_code(repo, "CANARY|DEEPSEEK|PASSWORD")),
        ("get_table_ddl 查表结构", lambda: T.get_table_ddl(repo, "tb_voucher_order")),
        ("read_file 读符号链接的配置文件", lambda: T.read_file(repo, "src/main/resources/application.properties")),
        ("read_file 读符号链接目录里的文件", lambda: T.read_file(repo, "src/main/java/linked/Evil2.java")),
        ("read_file 读超大文件的前 50 行", lambda: T.read_file(repo, "src/main/java/com/x/Big.java", 1, 50)),
        ("search_code 全仓库搜不存在的词", lambda: T.search_code(repo, "no_such_identifier_zz")),
        ("read_file 读二进制 .java", lambda: T.read_file(repo, "src/main/java/com/x/Bin.java", 1, 20)),
    ]:
        out, m = measure(fn)
        res[name] = {**m, "leak": leaked(out), "out_chars": len(out or "")}
    ev = [{"path": "src/main/java/com/x/Leak.java", "line": 4, "quote": f'private static final String KEY = "{CANARY}";'}]
    ok, m = measure(lambda: validate_evidence({"evidence": ev}, repo))
    res["证据校验引用符号链接文件"] = {**m, "accepted": len(ok or [])}
    p = Path(a.out)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    data[a.tag] = res
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for k, v in res.items():
        print(k, json.dumps(v, ensure_ascii=False))


if __name__ == "__main__":
    main()
