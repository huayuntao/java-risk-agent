# 项目② 判定流水线评测

- 标注候选（按规范逐条看代码标注） 63 条：真问题 41 条（bug 26，risk 15），规则误报 22 条。标注规范见 eval/LABELING.md
- 精确率/召回率以“是否真问题”计；三分类准确率要求 bug/risk/not_issue 完全一致；误报过滤率 = 被正确排除的规则误报 / 规则误报总数

| 配置 | 精确率 | 召回率 | 误报过滤率 | 三分类准确率 | FP | FN | 平均耗时/条 | 输入 token（缓存命中） | 输出 token（其中推理） | 成本（空闲/高峰） |
|---|---|---|---|---|---|---|---|---|---|---|
| 只用规则 | 0.651 | 1.000 | 0% | — | 22 | 0 | — | — | — | — |
| 无工具：规则 + 检测 | 0.911 | 1.000 | 82% | 0.873 | 4 | 0 | 3.7s |  |  |  |
| 无工具：规则 + 检测 + 验证 | 0.911 | 1.000 | 82% |  | 4 | 0 | 3.7s | 107,760（31,872） | 34,627（0） | ¥0.22 / ¥0.43 |
| 带工具：规则 + 检测 | 0.953 | 1.000 | 91% | 0.921 | 2 | 0 | 6.6s |  |  |  |
| 带工具：规则 + 检测 + 验证 | 0.953 | 1.000 | 91% |  | 2 | 0 | 6.6s | 461,562（270,079） | 64,921（0） | ¥0.46 / ¥0.91 |
| 带工具+思考：规则 + 检测 | 0.976 | 1.000 | 95% | 0.968 | 1 | 0 | 18.3s |  |  |  |
| 带工具+思考：规则 + 检测 + 验证 | 1.000 | 1.000 | 100% |  | 0 | 0 | 18.3s | 811,245（393,594） | 191,898（107,138） | ¥1.19 / ¥2.39 |

- 无工具：最终输出需要修复 0 条，修复后仍无法解析 0 条（按“不是问题”计）；平均每条调用工具 0.0 次
- 带工具：最终输出需要修复 0 条，修复后仍无法解析 0 条（按“不是问题”计）；平均每条调用工具 3.3 次
- 带工具+思考：最终输出需要修复 1 条，修复后仍无法解析 0 条（按“不是问题”计）；平均每条调用工具 5.2 次

注：耗时为每条候选各步 API 耗时之和（检测各轮 + 验证）；token 和成本按每一步的实际用量累计，乘以 DeepSeek 官方单价。API 结果按内容缓存，重复运行不再计费，但报告里的用量和耗时取首次调用的原始值。

## 按规则拆分（规则 + 检测 + 验证）

| 配置 | 规则 | 候选 | 真问题 | 规则误报 | 保留下来的误报 | 漏掉的真问题 |
|---|---|---|---|---|---|---|
| 无工具 | CONC.THREADLOCAL.NOT_REMOVED | 15 | 15 | 0 | 0 | 0 |
| 无工具 | IDEMP.ONE_PER_USER.CHECK_THEN_INSERT | 15 | 0 | 15 | 4 | 0 |
| 无工具 | MQ.STREAM.ACK_KEY_MISMATCH | 13 | 13 | 0 | 0 | 0 |
| 无工具 | TX.MISSING.MULTI_WRITE | 12 | 9 | 3 | 0 | 0 |
| 无工具 | TX.PROXY.SELF_INVOCATION | 8 | 4 | 4 | 0 | 0 |
| 带工具 | CONC.THREADLOCAL.NOT_REMOVED | 15 | 15 | 0 | 0 | 0 |
| 带工具 | IDEMP.ONE_PER_USER.CHECK_THEN_INSERT | 15 | 0 | 15 | 2 | 0 |
| 带工具 | MQ.STREAM.ACK_KEY_MISMATCH | 13 | 13 | 0 | 0 | 0 |
| 带工具 | TX.MISSING.MULTI_WRITE | 12 | 9 | 3 | 0 | 0 |
| 带工具 | TX.PROXY.SELF_INVOCATION | 8 | 4 | 4 | 0 | 0 |
| 带工具+思考 | CONC.THREADLOCAL.NOT_REMOVED | 15 | 15 | 0 | 0 | 0 |
| 带工具+思考 | IDEMP.ONE_PER_USER.CHECK_THEN_INSERT | 15 | 0 | 15 | 0 | 0 |
| 带工具+思考 | MQ.STREAM.ACK_KEY_MISMATCH | 13 | 13 | 0 | 0 | 0 |
| 带工具+思考 | TX.MISSING.MULTI_WRITE | 12 | 9 | 3 | 0 | 0 |
| 带工具+思考 | TX.PROXY.SELF_INVOCATION | 8 | 4 | 4 | 0 | 0 |

## 判错的条目

- 无工具 · [14] `hm-dianping__010|IDEMP.ONE_PER_USER.CHECK_THEN_INSERT|src/main/java/com/hmdp/service/impl/VoucherOrderServiceImpl.java|96`：人工 not_issue，模型 bug（验证 Agent keep=True）。模型结论：一人一单只靠“先查后插”，没有唯一索引、没有 Lua 原子去重、方法内也没有锁，并发下同一用户会重复下单。
- 无工具 · [15] `hm-dianping__011|IDEMP.ONE_PER_USER.CHECK_THEN_INSERT|src/main/java/com/hmdp/service/impl/VoucherOrderServiceImpl.java|106`：人工 not_issue，模型 bug（验证 Agent keep=True）。模型结论：createVoucherOrder 只靠“先查后插”实现一人一单，没有唯一索引、Lua 去重或分布式锁兜底，并发下会重复下单。
- 无工具 · [24] `hm-dianping__020|IDEMP.ONE_PER_USER.CHECK_THEN_INSERT|src/main/java/com/hmdp/service/impl/VoucherOrderServiceImpl.java|82`：人工 not_issue，模型 bug（验证 Agent keep=True）。模型结论：createVoucherOrder 只靠“先查后插”实现一人一单，没有唯一索引、Lua 去重或分布式锁兜底，并发下会重复下单。
- 无工具 · [68] `hm-dianping__050|IDEMP.ONE_PER_USER.CHECK_THEN_INSERT|src/main/java/com/hmdp/service/impl/VoucherOrderServiceImpl.java|162`：人工 not_issue，模型 risk（验证 Agent keep=True）。模型结论：createVoucherOrder 用 Redisson 锁按 userId 串行化“先查后插”，但方法本身没有事务，锁在 save 之后立即释放，且订单表无唯一索引，存在并发重复下单与扣库存/写订单不一致的隐患。
- 带工具 · [15] `hm-dianping__011|IDEMP.ONE_PER_USER.CHECK_THEN_INSERT|src/main/java/com/hmdp/service/impl/VoucherOrderServiceImpl.java|106`：人工 not_issue，模型 bug（验证 Agent keep=True）。模型结论：锁在事务提交前就被释放，因此“先查后插”的一人一单校验在并发下仍会重复下单，且订单表没有 (user_id, voucher_id) 唯一索引兜底。
- 带工具 · [24] `hm-dianping__020|IDEMP.ONE_PER_USER.CHECK_THEN_INSERT|src/main/java/com/hmdp/service/impl/VoucherOrderServiceImpl.java|82`：人工 not_issue，模型 risk（验证 Agent keep=True）。模型结论：“先查后插”本身不是原子操作，但调用方按 userId 加了 Redis 分布式锁，并通过 AopContext 代理调用事务方法，锁在事务提交后才释放，因此当前单实例部署下不会重复下单；不过锁实现类 SimpleRedisLock 在仓库中找不到，锁的可靠性无法核实，且数据库没有唯一索引兜底，属于隐患。
