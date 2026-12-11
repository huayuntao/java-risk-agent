# 标注复核记录（2026-12-10）

## 做法

对 63 条标注逐条复核，流程是先判定、后比对：

1. 为每类规则写一个只读脚本，从仓库里抽取判定所需的代码事实。脚本放在仓库之外，用 `python -I` 运行，不编译、不执行仓库代码。抽取的内容包括：
   - Stream：ack 行、读取的 stream、消费线程的启动点、Lua 里的 XADD。
   - 事务：方法源码、调用方及其注解、TransactionTemplate、AopContext。
   - 一人一单：调用方前后的加锁、代理调用、释放锁，Lua 去重，唯一索引。
   - ThreadLocal：拦截器注册和排除路径、preHandle 逻辑、所有读取 holder 的位置、支付回调路径。
2. 看着这些事实，按 [LABELING.md](LABELING.md) 的规范独立判定。判定时不看原标签。
3. 判完再和原标签比对，分歧逐条回到代码里核实。

**局限**：复核者和初稿标注者是同一个人（Claude），所以复核能纠正疏漏，但不能替代独立的第二标注者，也算不出标注者一致性。另外，复核前已经知道模型在 [15]、[24] 上和标注不一致，这两条的复核不是完全盲的。

## 结果

63 条的标签全部维持不变，其中 2 条标为有歧义（`labels.jsonl` 里 `ambiguous: true`）：

| 条目 | 原标签 | 歧义在哪里 | 影响 |
|---|---|---|---|
| [23] hm-dianping__019 压测对照接口 | risk | 撞唯一索引时会回补库存，但数据库超时等其他异常不补偿。按本规则的要点可判 bug，按 risk 的定义可判 risk | 只影响三分类准确率，不影响“是否真问题” |
| [24] hm-dianping__020 一人一单 | not_issue | 调用方按用户加锁并通过代理调用，但 SimpleRedisLock 的实现没有提交，是否分布式锁无法从代码核实 | 影响二分类：判成 risk 也说得通 |

逐类核实的要点：

- **Stream ack（13 条 bug）**：每个仓库的消费线程都由 `@PostConstruct` 提交启动，Lua 都 XADD 到被读取的 `stream.orders`，ack 行都不在注释里。[20] 的正常路径 ack 写对了，只有 pending 处理写成了 `"s1"`：出过一次异常后才会陷入死循环，触发条件明确，维持 bug。
- **事务缺失**：
  - 8 条 bug 都是 private 或无注解方法，由内部线程用 this 调用，先扣库存再写订单。
  - 3 条 not_issue 都用 TransactionTemplate 包住了全部写操作。
- **同类自调用**：
  - 4 条 bug 都是内部线程直接调用 `@Transactional` 方法，事务不生效。
  - 4 条 not_issue 的调用方本身是 `@Transactional`，被调方用默认 REQUIRED 传播，在同一个事务里。
- **一人一单（15 条 not_issue）**：
  - [5] 有 `uk_user_voucher` 唯一索引。
  - [6] 只经 Lua 去重后发 Kafka。
  - 其余由调用方按用户加 Redisson 锁或 SimpleRedisLock，并通过代理调用，锁在事务提交后释放。[27] 的 `self` 是注入的代理。
  - [15] 已核实 SimpleRedisLock 是 Redis SETNX 实现，维持 not_issue。
- **ThreadLocal**：
  - [22] 全路径拦截器在 token 无效时也放行，并且不清空 holder，维持 bug。
  - [50] 和苍穹外卖的 13 条：读取 holder 的位置全部在拦截路径内；登录、店铺状态、支付回调等不拦截的路径都不读 holder（支付回调的 `paySuccess` 按订单号查询），维持 risk。

## 敏感性分析

见 [sensitivity.md](sensitivity.md)，由 `eval/sensitivity.py` 从已有结果计算，不调用模型。

- 去掉 2 条歧义后，带工具（不开思考）的精确率从 0.953 变为 0.976。
- 去重后只剩 45 条：同一文件的多处 ack 只算一处；不同仓库里一字不差的教程代码只算一份。这时规则层精确率是 0.556，最好配置的精确率仍是 1.000，但 95% 区间下界从 0.91 降到 0.87。
- 结论不变：工具和验证 Agent 都在减少误报。但样本量决定了只能说“在这两个课程项目上有效”。
