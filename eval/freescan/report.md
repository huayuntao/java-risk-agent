# 无规则自由扫描：结果

方案见 [PROTOCOL.md](PROTOCOL.md)。每格是“检出数/变异体数（比例，Wilson 95% 区间）”。
检出 = 变异体上有类别对得上、证据通过校验且落在目标文件的发现，并且原仓库同一方法上没有这样的发现；原仓库也有时记为无法归因，不算检出。
规则流水线一列取自注入 bug 实验（eval/mutation/report.md）的最好配置。

| 算子 | 注入的 bug | 变异体 | 热点覆盖 | 自由扫描（便宜配置） | 自由扫描（最好配置） | 无法归因（便宜 / 最好） | 规则流水线（最好配置） | 规则 ∪ 自由扫描（最好配置） |
|---|---|---|---|---|---|---|---|---|
| M1_TL_DROP_REMOVE | 删掉 ThreadLocal 清理 | 10 | 10/10 | 1/10（10%，[0.02, 0.40]） | 7/10（70%，[0.40, 0.89]） | 9 / 3 | 9/10（90%，[0.60, 0.98]） | 10/10（100%，[0.72, 1.00]） |
| M2_TX_PROXY_BYPASS | 代理调用改成 this 调用 | 12 | 12/12 | 0/12（0%，[0.00, 0.24]） | 12/12（100%，[0.76, 1.00]） | 11 / 0 | 12/12（100%，[0.76, 1.00]） | 12/12（100%，[0.76, 1.00]） |
| M3_TX_ON_LOCK_HOLDER | 持锁方法加 @Transactional（锁先于提交释放） | 8 | 8/8 | 1/8（12%，[0.02, 0.47]） | 4/8（50%，[0.22, 0.78]） | 5 / 4 | 7/8（88%，[0.53, 0.98]） | 8/8（100%，[0.68, 1.00]） |
| M4_ACK_WRONG_KEY | XACK 用错 stream key | 12 | 12/12 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） | 9 / 12 | 12/12（100%，[0.76, 1.00]） | 12/12（100%，[0.76, 1.00]） |
| M5a_TX_DROP_STOCK | 扣库存 + 写订单去掉事务 | 12 | 12/12 | 0/12（0%，[0.00, 0.24]） | 12/12（100%，[0.76, 1.00]） | 11 / 0 | 11/12（92%，[0.65, 0.99]） | 12/12（100%，[0.76, 1.00]） |
| M5b_TX_DROP_MULTI_WRITE | 其他多次写库去掉事务 | 12 | 12/12 | 11/12（92%，[0.65, 0.99]） | 12/12（100%，[0.76, 1.00]） | 1 / 0 | 0/12（0%，[0.00, 0.24]） | 12/12（100%，[0.76, 1.00]） |
| O1_UNLOCK_NO_OWNER_CHECK | 释放锁不校验持有者 | 11 | 11/11 | 0/11（0%，[0.00, 0.26]） | 0/11（0%，[0.00, 0.26]） | 11 / 11 | 0/11（0%，[0.00, 0.26]） | 0/11（0%，[0.00, 0.26]） |
| O2_LOCK_NO_TTL | SETNX 锁不设过期时间 | 12 | 12/12 | 0/12（0%，[0.00, 0.24]） | 1/12（8%，[0.01, 0.35]） | 12 / 10 | 0/12（0%，[0.00, 0.24]） | 1/12（8%，[0.01, 0.35]） |
| O3_CACHE_DELETE_FIRST | 先删缓存再更新数据库 | 12 | 12/12 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） | 12 / 11 | 0/12（0%，[0.00, 0.24]） | 0/12（0%，[0.00, 0.24]） |
|  |  |  |  |  |  |  |  |  |
| **规则外（M5b、O1–O3）** |  | 47 | 47/47 | 11/47（23%，[0.14, 0.37]） | 13/47（28%，[0.17, 0.42]） | 36 / 32 | 0/47（0%，[0.00, 0.08]） | 13/47（28%，[0.17, 0.42]） |
| **规则内（M1–M5a）** |  | 54 | 54/54 | 2/54（4%，[0.01, 0.13]） | 35/54（65%，[0.51, 0.76]） | 45 / 19 | 51/54（94%，[0.85, 0.98]） | 54/54（100%，[0.93, 1.00]） |
| **全部** |  | 101 | 101/101 | 13/101（13%，[0.08, 0.21]） | 48/101（48%，[0.38, 0.57]） | 81 / 51 | 51/101（50%，[0.41, 0.60]） | 67/101（66%，[0.57, 0.75]） |

## 误报和数量

- 便宜配置的对照组报警：原仓库同一方法上出现同类发现的变异体 85/101（84%，[0.76, 0.90]）。这些位置在构造变异体时确认过是对的，所以这是该类 bug 的误报率（只覆盖这一类）。
- 最好配置的对照组报警：原仓库同一方法上出现同类发现的变异体 53/101（52%，[0.43, 0.62]）。这些位置在构造变异体时确认过是对的，所以这是该类 bug 的误报率（只覆盖这一类）。

| 配置 | 单元类型 | 单元数 | 平均报出发现/单元 | 至少报出一条的单元 | JSON 解析失败 | 出错 |
|---|---|---|---|---|---|---|
| cheap | mutant | 127 | 2.56 | 115 | 12 | 0 |
| cheap | original | 127 | 2.50 | 109 | 9 | 0 |
| cheap | sample | 40 | 1.82 | 28 | 0 | 0 |
| full | mutant | 127 | 2.02 | 125 | 0 | 0 |
| full | original | 127 | 1.86 | 112 | 3 | 0 |
| full | sample | 40 | 1.48 | 30 | 2 | 0 |

抽样单元上报出的发现按类别（cheap）：{'lock': 25, 'cache': 17, 'idempotency': 12, 'transaction': 9, 'threadlocal': 7, 'other': 2, 'mq': 1}

抽样单元上报出的发现按类别（full）：{'lock': 19, 'other': 16, 'cache': 8, 'idempotency': 7, 'transaction': 3, 'mq': 3, 'threadlocal': 3}

## 抽样精确率（Claude 复核，用户独立复核前不当作人工标注）

| 配置 | 复核条数 | 真问题 | 有争议 | 误报 | 精确率（真问题 / 全部） |
|---|---|---|---|---|---|
| cheap | 40 | 14 | 13 | 13 | 14/40（35%，[0.22, 0.50]） |
| full | 59 | 26 | 28 | 5 | 26/59（44%，[0.32, 0.57]） |

## 成本

- 便宜配置：294 个单元共 ¥3.79（闲时价），每单元 ¥0.0129、模型耗时平均 7.9 s；按每库热点方法中位数 43 个估算，整库扫一遍约 ¥0.55。
- 最好配置：294 个单元共 ¥12.05（闲时价），每单元 ¥0.0410、模型耗时平均 39.9 s；按每库热点方法中位数 43 个估算，整库扫一遍约 ¥1.76。
- 98 个仓库的热点方法共 4377 个（每库最少 0、最多 116）。

## 规则外变异体明细（最好配置）

- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__079__054`：检出：setItemQuantity 无 @Transactional，多语句删除+插入/更新不原子，失败会丢购物车行
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__011__055`：检出：addSeckillVoucher 的两次数据库写入没有事务，失败会留下没有秒杀信息的孤立优惠券
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__084__056`：检出：saveWithFlavor 缺少 @Transactional，菜品与口味两次写库不在同一事务，可能出现无口味菜品或部分数据
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__019__057`：检出：addSeckillVoucher 无事务，voucher 与 seckill_voucher 两次写库非原子，且 Redis 写入失败会导致接口报错但数据已落库
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__071__058`：检出：batchDeleteDishByIds 未加 @Transactional，删除口味与删除菜品分属两个事务，第二步失败就会留下数据不一致
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__076__059`：检出：saveDish 缺少 @Transactional，菜品与口味两次写入不在同一事务，口味插入失败会留下无口味的脏菜品数据
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__072__060`：检出：saveSetmeal 未加 @Transactional，套餐主表与套餐菜品关联表分两次写入，不是原子操作
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__021__061`：检出：addSeckillVoucher 连续两次写库却没有任何事务，第一次写成功、第二次失败会留下“半张券”
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__086__062`：检出：startOrStop 一次修改菜品与多个套餐的状态，但没有事务，中途失败会留下只停用一半的状态
- `M5b_TX_DROP_MULTI_WRITE__hm-dianping__016__063`：检出：addSeckillVoucher 没有事务，tb_voucher 与 tb_seckill_voucher 的两次写入、以及 Redis 写入不是原子操作
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__083__064`：检出：saveWithDish 未加事务注解，套餐主表与套餐菜品关联表的两次写入不具备原子性
- `M5b_TX_DROP_MULTI_WRITE__sky-take-out__072__065`：检出：updateWithFlavor 未加 @Transactional，菜品基础信息、口味删除与重插三步不在同一事务中
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__025__066`：无法归因：unlock 不校验锁的持有者就直接 DEL，会误删其他线程持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__035__067`：无法归因：unlock 直接 delete 锁 key，不校验锁是否属于当前线程，会误删别人持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__008__068`：无法归因：unlock 直接 delete 锁 key，未校验锁的持有者，会误删他人持有的锁导致互斥失效
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__009__069`：无法归因：unlock 直接按 key 删除，不校验锁的持有者标识，会误删其他线程的锁，破坏互斥
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__058__070`：无法归因：unlock() 直接按 key 删除锁，未校验持有者，可能误删其他线程或实例持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__sky-take-out__063__071`：无法归因：释放锁时不校验 token，会误删其他线程或节点持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__023__072`：无法归因：unlock 直接删除锁 key，没有校验锁的持有者，因此会误删其他线程/其他 JVM 持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__032__073`：无法归因：unlock 无条件删除锁 key，不校验持有者身份，会误删其他线程持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__012__074`：无法归因：unlock 无条件 DEL，锁过期释放后会误删其他线程持有的同名锁，导致互斥失效
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__014__075`：无法归因：unlock 忽略了锁标识 lockValue，无条件删除 key，所以锁过期后会误删他人持有的锁
- `O1_UNLOCK_NO_OWNER_CHECK__hm-dianping__003__076`：无法归因：unlock 无 token 校验直接 DEL，会误删其他线程持有的锁
- `O2_LOCK_NO_TTL__hm-dianping__054__077`：无法归因：tryLock 只在 setIfAbsent 写入 key 时没有设置过期时间，锁一旦未被 owner 释放，就会永久死锁，导致 queryWithMutex 无限重试直至栈溢出
- `O2_LOCK_NO_TTL__hm-dianping__056__078`：漏报
- `O2_LOCK_NO_TTL__hm-dianping__035__079`：无法归因：互斥锁 setIfAbsent 未设置过期时间，锁可能永久残留并导致缓存重建彻底不可用
- `O2_LOCK_NO_TTL__hm-dianping__012__080`：无法归因：tryLock 完全忽略 timeout 参数，未设置过期时间，锁一旦获取将永不过期
- `O2_LOCK_NO_TTL__hm-dianping__009__081`：无法归因：tryLock 使用 setIfAbsent 但没有设置过期时间，一旦释放失败，锁将永久不过期，缓存会永久无法重建
- `O2_LOCK_NO_TTL__hm-dianping__040__082`：检出：tryLock 完全忽略了 timeoutSec，加锁时没有设置过期时间，锁一旦泄漏就永不过期
- `O2_LOCK_NO_TTL__hm-dianping__008__083`：无法归因：tryLock 完全忽略了 timeoutSec 参数，获取锁时没有设置过期时间（TTL），一旦持锁进程崩溃或被 kill，锁就会永久留在 Redis 中，导致死锁
- `O2_LOCK_NO_TTL__hm-dianping__017__084`：无法归因：获取互斥锁时没有设置过期时间，锁一旦未释放就永久占用
- `O2_LOCK_NO_TTL__hm-dianping__021__085`：无法归因：tryLock 完全忽略了 timeoutSec，锁没有设置过期时间，进程异常时锁会永久残留
- `O2_LOCK_NO_TTL__hm-dianping__057__086`：无法归因：tryLock 使用 SET NX 但没有设置过期时间，一旦持锁线程异常退出，锁就会永久残留，导致所有查询请求的死锁
- `O2_LOCK_NO_TTL__hm-dianping__043__087`：无法归因：tryLock 完全忽略 timeoutSec，锁没有过期时间，一旦持有者未执行 unLock 就会永久死锁
- `O2_LOCK_NO_TTL__hm-dianping__014__088`：无法归因：tryLock 忽略了 time 参数：加锁时没有设置过期时间（TTL），持锁进程宕机或线程异常时锁会永久残留，导致业务被彻底阻塞
- `O3_CACHE_DELETE_FIRST__hm-dianping__047__089`：无法归因：updateShop 在事务提交前先删除缓存，删除与提交之间的读请求会把旧数据写回缓存，或直接读到“商铺不存在”
- `O3_CACHE_DELETE_FIRST__hm-dianping__055__090`：无法归因：更新商铺时先删缓存再改数据库，顺序与 Cache Aside 相反，并发下会留下长期脏缓存
- `O3_CACHE_DELETE_FIRST__hm-dianping__016__091`：无法归因：先删缓存再更新数据库，且删缓存发生在事务提交前，回滚或并发时会永久丢失/污染缓存
- `O3_CACHE_DELETE_FIRST__hm-dianping__050__092`：无法归因：先删缓存再更新数据库，并且删缓存发生在事务提交前，并发读会把旧值回写缓存造成长期脏数据
- `O3_CACHE_DELETE_FIRST__hm-dianping__033__093`：无法归因：update 直接删除缓存，但读路径 queryWithLogicalExpire 在缓存缺失时不会回源重建，导致更新后店铺查询持续返回“店铺不存在”
- `O3_CACHE_DELETE_FIRST__hm-dianping__020__094`：无法归因：更新店铺时先删缓存后更新数据库，并发读会把旧数据回填缓存，导致长期脏读
- `O3_CACHE_DELETE_FIRST__hm-dianping__007__095`：无法归因：该方法先删除缓存再更新数据库，并且删除缓存的操作在事务提交之前就执行，并发查询会把旧数据重新写入缓存，导致缓存与数据库长期不一致
- `O3_CACHE_DELETE_FIRST__hm-dianping__014__096`：无法归因：先删缓存再更新数据库且无事务，删缓存与DB提交之间并发查询会把旧值回写缓存并存活30分钟
- `O3_CACHE_DELETE_FIRST__hm-dianping__045__097`：无法归因：先删缓存再更新 DB，且删除动作发生在事务提交前，并发读会回填旧值造成缓存与数据库长时间不一致
- `O3_CACHE_DELETE_FIRST__hm-dianping__046__098`：漏报
- `O3_CACHE_DELETE_FIRST__hm-dianping__004__099`：无法归因：先删缓存后更新数据库：并发读会把旧值回填缓存，导致缓存与数据库长期不一致
- `O3_CACHE_DELETE_FIRST__hm-dianping__039__100`：无法归因：先删除缓存再更新数据库，而且删除发生在事务提交之前，并发读请求会把旧值回填缓存，形成长时间脏数据
