"""规则层：每条规则一个正例、一个反例。"""
from checks import scan

HOLDER = """
public class UserHolder {
    private static final ThreadLocal<String> tl = new ThreadLocal<>();
    public static void saveUser(String u) { tl.set(u); }
    public static String getUser() { return tl.get(); }
    public static void removeUser() { tl.remove(); }
}
"""

INTERCEPTOR = """
public class LoginInterceptor implements HandlerInterceptor {
    public boolean preHandle(HttpServletRequest req, HttpServletResponse resp, Object h) {
        UserHolder.saveUser(req.getHeader("u"));
        return true;
    }
    %s
}
"""


def rules(root):
    return [c["rule"] for c in scan(root, "r")[1]]


def test_threadlocal_not_removed(make_repo):
    bad = make_repo({"UserHolder.java": HOLDER, "LoginInterceptor.java": INTERCEPTOR % ""}, "bad")
    good = make_repo({"UserHolder.java": HOLDER, "LoginInterceptor.java": INTERCEPTOR % """
    public void afterCompletion(HttpServletRequest req, HttpServletResponse resp, Object h, Exception e) {
        UserHolder.removeUser();
    }"""}, "good")
    cands = scan(bad, "r")[1]
    assert [c["rule"] for c in cands] == ["CONC.THREADLOCAL.NOT_REMOVED"]
    assert cands[0]["class"] == "LoginInterceptor" and cands[0]["method"] == "preHandle"
    assert rules(good) == []


SELF_CALL = """
public class OrderService {
    public void place(long id) { %s }
    @Transactional
    public void createOrder(long id) { save(id); }
    void save(long id) {}
}
"""


def test_transactional_self_invocation(make_repo):
    assert rules(make_repo({"OrderService.java": SELF_CALL % "createOrder(id);"}, "a")) == ["TX.PROXY.SELF_INVOCATION"]
    assert rules(make_repo({"OrderService.java": SELF_CALL % "this.createOrder(id);"}, "b")) == ["TX.PROXY.SELF_INVOCATION"]
    assert rules(make_repo({"OrderService.java": SELF_CALL % "proxy.createOrder(id);"}, "c")) == []


def test_lock_released_inside_transaction(make_repo):
    src = """
public class S {
    @Transactional
    public void buy(long uid) { lock.lock(); try { save(); } finally { lock.unlock(); } }
}"""
    assert rules(make_repo({"S.java": src})) == ["TX.LOCK.RELEASE_BEFORE_COMMIT"]


STREAM = """
public class Handler {
    void run() {
        List<MapRecord<String, Object, Object>> list = stringRedisTemplate.opsForStream().read(
            Consumer.from("g1", "c1"), StreamReadOptions.empty(), StreamOffset.create(QUEUE, ReadOffset.lastConsumed()));
        stringRedisTemplate.opsForStream().acknowledge(%s, "g1", record.getId());
    }
    private static final String QUEUE = "stream.orders";
}
"""


def test_stream_ack_key_mismatch_resolves_constants(make_repo):
    bad = scan(make_repo({"Handler.java": STREAM % '"s1"'}, "bad"), "r")[1]
    assert [c["rule"] for c in bad] == ["MQ.STREAM.ACK_KEY_MISMATCH"]
    assert bad[0]["facts"]["read_keys"] == ["stream.orders"] and bad[0]["facts"]["ack_key"] == "s1"
    assert rules(make_repo({"Handler.java": STREAM % "QUEUE"}, "good")) == []
    assert rules(make_repo({"Handler.java": STREAM % '"stream.orders"'}, "good2")) == []


MULTI_WRITE = """
public class VoucherOrderService {
    %s
    public void create(VoucherOrder o) {
        seckillVoucherService.update().setSql("stock = stock - 1").eq("voucher_id", o.getVoucherId()).update();
        save(o);
    }
}
"""


def test_missing_transaction_on_stock_and_order(make_repo):
    assert rules(make_repo({"V.java": MULTI_WRITE % ""}, "bad")) == ["TX.MISSING.MULTI_WRITE"]
    assert rules(make_repo({"V.java": MULTI_WRITE % "@Transactional"}, "good")) == []


ONE_PER_USER = """
public class VoucherOrderService {
    @Transactional
    public void create(Long userId, Long voucherId) {
        int count = query().eq("user_id", userId).eq("voucher_id", voucherId).count();
        if (count > 0) { return; }
        save(new VoucherOrder());
    }
}
"""

DDL = """CREATE TABLE `tb_voucher_order` (
  `id` bigint NOT NULL, `user_id` bigint, `voucher_id` bigint,
  PRIMARY KEY (`id`), UNIQUE KEY `uk_user_voucher` (`user_id`, `voucher_id`)
) ENGINE=InnoDB;
"""


def test_one_per_user_collects_unique_index_fact(make_repo):
    c1 = scan(make_repo({"V.java": ONE_PER_USER}, "a"), "r")[1]
    c2 = scan(make_repo({"V.java": ONE_PER_USER, "db/schema.sql": DDL}, "b"), "r")[1]
    assert [c["rule"] for c in c1] == [c["rule"] for c in c2] == ["IDEMP.ONE_PER_USER.CHECK_THEN_INSERT"]
    assert c1[0]["facts"]["unique_index_on_user_voucher"] is False
    assert c2[0]["facts"]["unique_index_on_user_voucher"] is True


def test_code_in_comments_is_ignored(make_repo):
    src = """
public class S {
    @Transactional
    public void buy(long uid) {
        // lock.lock(); try { save(); } finally { lock.unlock(); }
        /* synchronized (this) { save(); } */
        save();
    }
}"""
    assert rules(make_repo({"S.java": src})) == []


def test_test_directories_are_skipped(make_repo):
    assert rules(make_repo({"src/test/java/OrderServiceTest.java": SELF_CALL % "createOrder(id);"})) == []
