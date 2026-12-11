# 注入 bug 实验：方案（在运行任何判定之前定稿，2026-12-10）

## 要回答的问题

README 里的“召回 1.000”只是在规则已经召回的 63 条候选上算的，规则漏掉的 bug 根本不在分母里。这里换一种方式估计真实召回：在原本写对的代码上注入已知 bug，看整条流水线（规则层 → 检测 Agent → 证据校验 → 验证 Agent）能找回多少。

## 变异算子

选点条件按“语义上属于这类 bug”来定，故意比规则宽。规则只认特定写法，规则没覆盖到的写法会如实算成漏报。

| 算子 | 注入的 bug | 对应规则 | 选点条件（原代码是对的） |
|---|---|---|---|
| M1_TL_DROP_REMOVE | 删掉拦截器 / 过滤器里清理 ThreadLocal 的调用 | CONC.THREADLOCAL.NOT_REMOVED | 持有者是项目里声明了 ThreadLocal 的类或字段；入口方法里有 set，afterCompletion / doFilter 里有 remove/clear。该持有者的清理调用全部删掉 |
| M2_TX_PROXY_BYPASS | 本来通过 AopContext 代理调用本类的 @Transactional 方法，改成 this 调用（内部类里改成直接调用） | TX.PROXY.SELF_INVOCATION | 调用方本身没有事务；代理变量不再使用时，把获取代理那一行也删掉 |
| M3_TX_ON_LOCK_HOLDER | 给“持锁并写库”的方法加 @Transactional：锁在 finally 里释放时外层事务还没提交 | TX.LOCK.RELEASE_BEFORE_COMMIT | 方法里有 synchronized，或调用了 lock / tryLock / setIfAbsent / acquire；会写库或调用本类的事务方法；被别的类通过对象调用（加上的注解确实经过代理生效） |
| M4_ACK_WRONG_KEY | XACK 的 stream key 改成另一个 key（复制示例代码留下的 "s1"） | MQ.STREAM.ACK_KEY_MISMATCH | 原来 ack 的 key 与读取的 key 文本相同或解析后相同 |
| M5a_TX_DROP_STOCK | 去掉“扣库存 + 写订单”方法上的 @Transactional | TX.MISSING.MULTI_WRITE | 方法级 @Transactional；至少 2 条写库语句，其中有扣库存和 save/insert；调用方都没有事务，也没有被 this 调用 |
| M5b_TX_DROP_MULTI_WRITE | 去掉其他多次写库方法上的 @Transactional（例如保存菜品和口味） | TX.MISSING.MULTI_WRITE（规则只写了扣库存场景） | 同 M5a，但不涉及扣库存 |
| O1_UNLOCK_NO_OWNER_CHECK | 自己实现的 Redis 锁 unlock 改成直接删 key，不校验锁是不是自己的 | 无 | tryLock 用 setIfAbsent；unlock 原来有 equals 校验或 Lua 脚本 |
| O2_LOCK_NO_TTL | setIfAbsent 加锁去掉过期时间 | 无 | 方法名或 key 里带 lock |
| O3_CACHE_DELETE_FIRST | “先更新数据库再删缓存”改成“先删缓存再更新数据库” | 无 | 相邻两条语句：更新数据库，紧接着删 Redis key |

调查后去掉的算子：O4（synchronized 锁的字符串去掉 intern()）。注释以外的活代码里只有 1 处，不单独统计。

注入时把被删语句上方紧挨着的注释一起删掉，交换语句时去掉两条语句上方的注释，避免留下“注释说要清理、代码却没有”这类提示。

## 抽样

- 每个算子先找出 98 个仓库里全部可注入的点。
- 按“被改动方法的原文（去掉注释和空白）”去重：不同学生照抄的同一份教程代码只留一份。
- 用固定种子 `random.Random(20261210)` 打乱后，每个算子最多取 12 个。
- 生成脚本：`build_mutants.py`；变异体清单和 diff：`mutants.jsonl`。
- 101 个变异体的 diff 已经逐个看过，确认注入的都是真 bug。M3 里有 1 个（hm-dianping__014）有唯一索引兜底，按规则知识卡算 risk。

## 指标

1. **规则层召回**：变异体里，在目标方法（路径 + 类 + 方法名）上出现了对应规则的候选。规则外的算子算任意规则的候选。
2. **端到端召回**，两种配置：
   - 便宜配置：带工具、不开思考，检测结论为 bug 或 risk，且证据校验通过。
   - 最好配置：带工具 + 思考 + 验证 Agent，最终保留。
3. **归因检查**：同一位置在原仓库里如果已经有同一条规则的候选，就也判一遍原仓库。只有“变异体报出、原仓库没报”的才算找回。
4. 每个算子报告命中数和 Wilson 95% 区间；规则内、规则外各汇总一次。

## 约定

- 模型、提示词、规则、判定流水线都用当前版本，不为这个实验做任何修改。
- 如果之后根据结果改规则，改后的数字单独报告，并注明“在同一批变异体上调过”。
- 每个变异体是原仓库文本文件的拷贝，只读，不编译、不运行。
