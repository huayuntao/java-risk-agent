"""注入 bug 实验的变异算子：注入位置、删除语句的格式处理、选点条件（原代码必须是对的）。"""
from build_mutants import apply, delete_span, op_tl_drop_remove, op_tx_drop
from javaindex import Repo


def test_delete_span_removes_whole_line_with_comment_above():
    src = b"a();\n    // clean up\n    UserHolder.removeUser(); // done\n    b();\n"
    s = src.index(b"UserHolder")
    e = src.index(b";", s) + 1
    ls, le = delete_span(src, s, e)
    assert apply(src, [(ls, le, b"")]) == b"a();\n    b();\n"


def test_delete_span_keeps_other_code_on_the_same_line():
    src = b"x(); y();\n"
    s = src.index(b"y")
    assert delete_span(src, s, s + 4) == (s, s + 4)


def test_apply_multiple_edits_from_the_end():
    assert apply(b"abcdef", [(0, 1, b"X"), (4, 6, b"")]) == b"Xbcd"


INTERCEPTOR = """
public class AuthFilter extends OncePerRequestFilter {
    protected void doFilterInternal(HttpServletRequest req, HttpServletResponse resp, FilterChain chain) {
        MDC.put("rid", "1");
        UserHolder.saveUser("u");
        try { chain.doFilter(req, resp); } finally {
            MDC.remove("rid");
            UserHolder.removeUser();
        }
    }
}
"""

HOLDER = """
public class UserHolder {
    private static final ThreadLocal<String> tl = new ThreadLocal<>();
    public static void saveUser(String u) { tl.set(u); }
    public static void removeUser() { tl.remove(); }
}
"""


def test_threadlocal_operator_ignores_logging_mdc(make_repo):
    repo = Repo(make_repo({"AuthFilter.java": INTERCEPTOR, "UserHolder.java": HOLDER}))
    sites = op_tl_drop_remove(repo)
    assert len(sites) == 1 and "UserHolder" in sites[0]["note"]
    src = repo.files[[f.rel for f in repo.files].index("AuthFilter.java")].src
    out = apply(src, sites[0]["edits"]["AuthFilter.java"]).decode()
    assert "UserHolder.removeUser" not in out and 'MDC.remove("rid")' in out


SERVICE = """
public class DishServiceImpl {
    %s
    @Transactional
    public void saveWithFlavor(Dish d) {
        dishMapper.insert(d);
        flavorMapper.insertBatch(d.getFlavors());
    }
}
"""

CONTROLLER = """
public class DishController {
    public void save(Dish d) { dishService.saveWithFlavor(d); }
}
"""


def test_tx_drop_operator(make_repo):
    repo = Repo(make_repo({"DishServiceImpl.java": SERVICE % "", "DishController.java": CONTROLLER}, "a"))
    sites = op_tx_drop(repo)
    assert [s["op"] for s in sites] == ["M5b_TX_DROP_MULTI_WRITE"]
    jf = next(f for f in repo.files if f.rel == "DishServiceImpl.java")
    assert "@Transactional" not in apply(jf.src, sites[0]["edits"]["DishServiceImpl.java"]).decode()


def test_tx_drop_operator_skips_when_caller_is_transactional(make_repo):
    outer = """
public class OrderFacade {
    @Transactional
    public void all(Dish d) { dishService.saveWithFlavor(d); }
}"""
    repo = Repo(make_repo({"DishServiceImpl.java": SERVICE % "", "OrderFacade.java": outer}, "b"))
    assert op_tx_drop(repo) == []                                         # 去掉注解也还在外层事务里，不是 bug
