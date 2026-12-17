# 学生后端项目风险体检：匿名汇总

- 扫描仓库 98 个：hm-dianping 59 个，sky-take-out 39 个
- 规则层候选 129 条 → 流水线确认 76 条（缺陷 29，隐患 47），涉及 44 个仓库（hm-dianping 18/59，sky-take-out 26/39）
- 判定配置：deepseek-flash 思考模式，检测 Agent 带只读工具（最多 3 轮），证据行号校验，验证 Agent 复核
- 准确性：63 条标注（按规范逐条看代码标注）上的精确率和召回率见 eval/judge_report.md；未标注部分抽查 4 条，3 条成立，1 条论证有夸大

| 规则 | 问题 | 规则候选 | 确认 | 其中缺陷 | 涉及仓库 |
|---|---|---|---|---|---|
| `CONC.THREADLOCAL.NOT_REMOVED` | 拦截器往 ThreadLocal 放了用户信息却不清理 | 48 | 48 | 3 | 30 |
| `MQ.STREAM.ACK_KEY_MISMATCH` | Redis Stream 确认消息时用错了 key | 13 | 13 | 13 | 7 |
| `TX.MISSING.MULTI_WRITE` | 扣库存和写订单不在同一个事务里 | 12 | 9 | 9 | 9 |
| `TX.PROXY.SELF_INVOCATION` | 同类内部直接调用 @Transactional 方法，事务不生效 | 8 | 4 | 4 | 2 |
| `IDEMP.ONE_PER_USER.CHECK_THEN_INSERT` | 一人一单只靠“先查后插” | 48 | 2 | 0 | 2 |
