"""热点选择：选出“有副作用”的方法，作为无规则自由扫描的审查单元（方案见 eval/freescan/PROTOCOL.md）。

条件故意写得宽，而且不针对任何具体 bug：只看方法会不会动事务、数据库、Redis、锁、消息，或者是不是拦截器的入口。
"""
from __future__ import annotations

import re

from javaindex import Method, Repo, text, walk_no_nested_class

WRITE_PREFIX = re.compile(r"^(save|insert|update|delete|remove)")
REDIS_CALLS = {"opsForValue", "opsForHash", "opsForList", "opsForSet", "opsForZSet", "opsForStream", "opsForGeo",
               "opsForHyperLogLog", "setIfAbsent", "expire", "execute"}
LOCK_CALLS = {"lock", "tryLock", "lockInterruptibly", "unlock", "acquire", "release"}
MQ_CALLS = {"convertAndSend", "send", "acknowledge", "basicAck", "basicNack"}
ENTRY_METHODS = {"preHandle", "postHandle", "afterCompletion", "doFilter", "doFilterInternal"}


def reasons(m: Method) -> set[str]:
    """方法被选为热点的原因；空集合表示不是热点。没有方法体（接口、抽象方法）的不算。"""
    b = m.body
    if b is None:
        return set()
    r = set()
    if m.is_transactional():
        r.add("transactional")
    if m.name in ENTRY_METHODS:
        r.add("interceptor")
    if "synchronized" in m.modifiers:
        r.add("lock")
    for n in walk_no_nested_class(b):
        if n.type == "synchronized_statement":
            r.add("lock")
        elif n.type == "method_invocation":
            name = text(n.child_by_field_name("name"))
            obj = text(n.child_by_field_name("object"))
            if WRITE_PREFIX.match(name):
                r.add("db_write")
            if name in REDIS_CALLS or "redis" in obj.lower():
                r.add("redis")
            if name in LOCK_CALLS:
                r.add("lock")
            if name in MQ_CALLS:
                r.add("mq")
    return r


def hotspots(repo: Repo) -> list[tuple[Method, set[str]]]:
    out = []
    for m in repo.methods():
        rs = reasons(m)
        if rs:
            out.append((m, rs))
    return out
