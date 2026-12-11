# 注入 bug 实验结果

方案见 [PROTOCOL.md](PROTOCOL.md)。每格是“找回数/变异体数（比例，Wilson 95% 区间）”。
规则层召回 = 目标位置上出现了对应规则的候选；便宜配置 = 带工具、不开思考，检测结论为 bug/risk 且证据校验通过；最好配置 = 带工具 + 思考 + 验证 Agent 最终保留。

| 算子 | 注入的 bug | 对应规则 | 变异体 | 规则层召回 | 端到端召回（便宜配置） | 端到端召回（最好配置） |
|---|---|---|---|---|---|---|
| M1_TL_DROP_REMOVE | 删掉 ThreadLocal 清理 | CONC.THREADLOCAL.NOT_REMOVED | 10 | 10/10（100%，[0.72, 1.00]） | 10/10（100%，[0.72, 1.00]） | 9/10（90%，[0.60, 0.98]） |
| M2_TX_PROXY_BYPASS | 代理调用改成 this 调用 | TX.PROXY.SELF_INVOCATION | 12 | 12/12（100%，[0.76, 1.00]） | 12/12（100%，[0.76, 1.00]） | 12/12（100%，[0.76, 1.00]） |
| M3_TX_ON_LOCK_HOLDER | 持锁方法加 @Transactional（锁先于提交释放） | TX.LOCK.RELEASE_BEFORE_COMMIT | 8 | 7/8（88%，[0.53, 0.98]） | 5/8（62%，[0.31, 0.86]） | 7/8（88%，[0.53, 0.98]） |
| M4_ACK_WRONG_KEY | XACK 用错 stream key | MQ.STREAM.ACK_KEY_MISMATCH | 12 | 12/12（100%，[0.76, 1.00]） | 12/12（100%，[0.76, 1.00]） | 12/12（100%，[0.76, 1.00]） |
| M5a_TX_DROP_STOCK | 扣库存 + 写订单去掉事务 | TX.MISSING.MULTI_WRITE | 12 | 12/12（100%，[0.76, 1.00]） | 10/12（83%，[0.55, 0.95]） | 11/12（92%，[0.65, 0.99]） |
| M5b_TX_DROP_MULTI_WRITE | 其他多次写库去掉事务 | TX.MISSING.MULTI_WRITE | 12 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） |
| O1_UNLOCK_NO_OWNER_CHECK | 释放锁不校验持有者 | 无 | 11 | 0/11（0%，[0.00, 0.26]） | 0/11（0%，[0.00, 0.26]） | 0/11（0%，[0.00, 0.26]） |
| O2_LOCK_NO_TTL | SETNX 锁不设过期时间 | 无 | 12 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） |
| O3_CACHE_DELETE_FIRST | 先删缓存再更新数据库 | 无 | 12 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） |
|  |  |  |  |  |  |  |
| **规则内（M1–M5a，规则声称覆盖的写法）** |  |  | 54 | 53/54（98%，[0.90, 1.00]） | 49/54（91%，[0.80, 0.96]） | 51/54（94%，[0.85, 0.98]） |
| **M5b（规则只写了扣库存场景）** |  |  | 12 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） |
| **规则外（O1–O3）** |  |  | 35 | 0/35（0%，[0.00, 0.10]） | 0/35（0%，[0.00, 0.10]） | 0/35（0%，[0.00, 0.10]） |

归因检查：0 个变异体在原仓库的同一位置已经有同一条规则的候选，已经对原仓库也做了判定，只有“变异体报出、原仓库没报出”才算找回。

## 漏报明细

### 规则层没有产生候选（规则内算子）

- `M3_TX_ON_LOCK_HOLDER__hm-dianping__019__028`：给持锁并写库的 SeckillDeadLetterServiceImpl.replay 加 @Transactional：锁在 finally 里释放时外层事务还没提交
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__079__054`：去掉 ShoppingCartServiceImpl.setItemQuantity 上的 @Transactional（方法里有 3 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__011__055`：去掉 VoucherServiceImpl.addSeckillVoucher 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__084__056`：去掉 DishServiceImpl.saveWithFlavor 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__019__057`：去掉 VoucherServiceImpl.addSeckillVoucher 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__071__058`：去掉 DishServiceImpl.batchDeleteDishByIds 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__076__059`：去掉 DishServiceImpl.saveDish 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__072__060`：去掉 SetmealServiceImpl.saveSetmeal 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__021__061`：去掉 VoucherServiceImpl.addSeckillVoucher 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__086__062`：去掉 DishServiceImpl.startOrStop 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__016__063`：去掉 VoucherServiceImpl.addSeckillVoucher 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__083__064`：去掉 SetmealServiceImpl.saveWithDish 上的 @Transactional（方法里有 2 条写库语句）
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__072__065`：去掉 DishServiceImpl.updateWithFlavor 上的 @Transactional（方法里有 3 条写库语句）

### 规则层有候选，但判定流水线没有保留（最好配置）

- `M1_TL_DROP_REMOVE__sky-take-out__063__007`：CONC.THREADLOCAL.NOT_REMOVED → bug（keep=False）：AuthInterceptor 在 preHandle 把 admin 身份（含 token）放进 AgentContext 这个 ThreadLocal，但 afterCompletion 没清空；Tomcat 复用线程后，其他不经过该拦
- `M5a_TX_DROP_STOCK__hm-dianping__047__048`：TX.MISSING.MULTI_WRITE → bug（keep=False）：createVoucherOrder 先扣库存再 save 订单，方法上没有 @Transactional、调用链上也没有编程式事务，两条写操作不在同一事务中，会出现库存已扣但订单不存在的脏数据。

## 成本

- 便宜配置 ¥0.58，最好配置 ¥1.45（闲时价，按每一步的原始用量累计，包括原仓库对照）。
- 输入 token 1,447,896（缓存命中 660,992），输出 token 309,246。
