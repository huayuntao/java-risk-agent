# 项目② 人工标注规范与标注集说明

## 标注集怎么来的

- 规则层在 98 个学生仓库（hm-dianping 59 个，sky-take-out 39 个）上扫出 129 条候选。
- 全部标注：Stream ack 13 条，事务缺失 12 条，同类自调用 8 条。
- 随机抽样标注（`random.seed(42)`，每条规则各抽 15 条）：一人一单 48 条中的 15 条，ThreadLocal 48 条中的 15 条。
- 共 63 条，见 `labels.jsonl`。字段：`idx` 是候选在 `candidates.jsonl` 里的行号（从 0 开始），`key` 是 `仓库|规则|路径|行号`，`label`，`note` 是判定依据。
- 标注规范在调用任何 LLM 之前定稿，与 `agent/prompts.py` 的规则知识卡一致。之后没有根据模型输出修改过标注。

## 三种标签

| 标签 | 含义 |
|---|---|
| bug | 能说出具体的错误后果和触发条件（并发、异常、线程复用……），按现有代码就会发生 |
| risk | 有隐患，但当前有别的防线，或只在特定部署、后续改动下才出错；值得提醒 |
| not_issue | 误报：有兜底，或者规则理解错了代码 |

统计精确率时，bug 和 risk 都算“真问题”。

## 各规则的判定要点

**MQ.STREAM.ACK_KEY_MISMATCH**（XACK 的 key 与读取的 stream 不一致）
- 先确认三点：消费线程确实会启动（`@PostConstruct` 提交任务）；Lua 脚本确实 XADD 到被读取的 stream；ack 那一行不在注释里。
- 满足 → bug。后果：消息永远不被确认；一旦异常进入 `handlePendingList`，从 0 读到的始终是同一条未确认消息，死循环，消费线程卡死。

**TX.MISSING.MULTI_WRITE**（扣库存与写订单不在一个事务里）
- 方法没有事务（private 方法、没有注解、内部线程用 this 调用）→ bug。
- 用 TransactionTemplate 包住了全部写操作 → not_issue。

**TX.PROXY.SELF_INVOCATION**（同类调用 @Transactional 方法）
- 调用方本身不在事务里，用 this 或内部类直接调用 → bug（事务不生效）。
- 调用方是 @Transactional，被调方法用默认的 REQUIRED 传播行为 → not_issue（本来就是同一个事务）。

**IDEMP.ONE_PER_USER.CHECK_THEN_INSERT**（一人一单先查后插）
- 按顺序看兜底：
  1. 有 (user_id, voucher_id) 唯一索引 → not_issue。
  2. 只在 Lua SISMEMBER/SADD 原子去重之后才会调用 → not_issue。
  3. 调用方按用户加分布式锁，并通过代理调用事务方法，锁在提交后才释放 → not_issue。
  4. 只有单机锁 → risk。
  5. 锁在提交前释放，或完全没有防线 → bug。
- 抽到的 15 条全部是 not_issue：其中 1 条有唯一索引，11 条是 Lua 去重加分布式锁，3 条是同步版本的分布式锁正确包住了事务。这条规则在语法层面判断不了“调用方有没有锁”“是不是只从 Lua 路径进来”，必须跨方法看代码。这正是检测 Agent 需要工具的原因。

**CONC.THREADLOCAL.NOT_REMOVED**（拦截器写了 ThreadLocal 不清理）
- 全项目没有任何 remove 调用时：
  - 存在“全路径拦截器没带 token 直接放行、不清空，登录拦截器只判断 holder 是否为空”的组合，或者有不经过拦截器的路径读取 holder → bug。hm-dianping__018 属于这种：未登录请求会继承同一线程上一个用户的身份。
  - 否则 → risk。sky-take-out 的 13 条全部属于这种：JWT 拦截器 `setCurrentId` 后从不 `removeCurrentId`。

## 复核

2026-12-10 已逐条复核：标签全部维持，[23]、[24] 标为有歧义（`ambiguous: true`）。过程和敏感性分析见 [LABEL_REVIEW.md](LABEL_REVIEW.md)。

## 抽查建议（约 30 分钟）

每条规则挑 2～3 条，打开 `note` 对应的代码核对。重点看这几条：hm-dianping__018（越权）、hm-dianping__026 的两条自调用、hm-dianping__019 的压测对照接口（标为 risk，有争议）。如果你不同意某条标注，直接改 `labels.jsonl` 后重跑 `agent/eval_judge.py`。模型结果有缓存，重跑不花钱。
