import pytest

from vyper.evm.opcodes import version_check
from vyper.exceptions import ImmutableViolation, InvalidType, StructureException, TypeMismatch


def test_augassign(get_contract):
    augassign_test = """
@external
def augadd(x: int128, y: int128) -> int128:
    z: int128 = x
    z += y
    return z

@external
def augmul(x: int128, y: int128) -> int128:
    z: int128 = x
    z *= y
    return z

@external
def augsub(x: int128, y: int128) -> int128:
    z: int128 = x
    z -= y
    return z

@external
def augmod(x: int128, y: int128) -> int128:
    z: int128 = x
    z %= y
    return z
    """

    c = get_contract(augassign_test)

    assert c.augadd(5, 12) == 17
    assert c.augmul(5, 12) == 60
    assert c.augsub(5, 12) == -7
    assert c.augmod(5, 12) == 5
    print("Passed aug-assignment test")


_WRITE_MSG = "Right-hand side writes a variable that the target is in"
_CALL_MSG = "Right-hand side makes an external call, which may modify the target"
_HINT = "evaluate the right-hand side into a local variable first"


@pytest.mark.parametrize(
    "source,msg",
    [
        (
            """
@external
def poc():
    a: DynArray[uint256, 2] = [1, 2]
    a[1] += a.pop()
    """,
            _WRITE_MSG,
        ),
        (
            """
a: DynArray[uint256, 2]

def side_effect() -> uint256:
    return self.a.pop()

@external
def poc():
    self.a = [1, 2]
    self.a[1] += self.side_effect()
    """,
            _WRITE_MSG,
        ),
        (
            """
a: DynArray[uint256, 2]

def side_effect() -> uint256:
    self.a = [1]
    return 1

@external
def poc():
    self.a = [1, 2]
    self.a[1] += self.side_effect()
    """,
            _WRITE_MSG,
        ),
        (
            """
a: DynArray[uint256, 2]

interface Foo:
    def foo() -> uint256: nonpayable

@external
def foo() -> uint256:
    return self.a.pop()

@external
def poc():
    self.a = [1, 2]
    self.a[1] += extcall Foo(self).foo()
    """,
            _CALL_MSG,
        ),
    ],
)
def test_augassign_oob(get_contract, source, msg):
    with pytest.raises(StructureException) as e:
        get_contract(source)
    assert e.value.message == msg
    assert e.value.hint == _HINT


def test_augassign_oob_abstract_override(get_contract, make_input_bundle):
    # the RHS calls an abstract function whose override shrinks the target
    m = """
a: DynArray[uint256, 2]

@abstract
def side_effect() -> uint256: ...

def poc():
    self.a = [1, 2]
    self.a[1] += self.side_effect()
    """
    code = """
import m
initializes: m

@override(m)
def side_effect() -> uint256:
    return m.a.pop()

@external
def poc():
    m.poc()
    """
    with pytest.raises(StructureException) as e:
        get_contract(code, input_bundle=make_input_bundle({"m.vy": m}))
    assert e.value.message == _WRITE_MSG
    assert e.value.hint == _HINT


@pytest.mark.parametrize("push", ["append(self.f())", "extend([self.f()])"])
def test_push_abstract_override_shrinks_target(get_contract, make_input_bundle, tx_failed, push):
    # the argument calls an abstract function whose override removes the target row
    m = f"""
rows: DynArray[DynArray[uint256, 2], 2]

@abstract
def f() -> uint256: ...

def go():
    self.rows[1].{push}
    """
    code = """
import m
initializes: m

@override(m)
def f() -> uint256:
    m.rows.pop()
    return 7

@external
def run(rows: DynArray[DynArray[uint256, 2], 2]):
    m.rows = rows
    m.go()
    """
    c = get_contract(code, input_bundle=make_input_bundle({"m.vy": m}))
    with tx_failed():
        c.run([[1], [2]])


@pytest.mark.parametrize(
    "source",
    [
        """
@external
def entry() -> DynArray[uint256, 2]:
    a: DynArray[uint256, 2] = [1, 1]
    a[1] += a[1]
    return a
    """,
        """
@external
def entry() -> DynArray[uint256, 2]:
    a: uint256 = 1
    a += a
    b: DynArray[uint256, 2] = [a, a]
    b[0] -= b[0]
    b[0] += b[1] // 2
    return b
    """,
        """
a: DynArray[uint256, 2]

def read() -> uint256:
    return self.a[1]

@external
def entry() -> DynArray[uint256, 2]:
    self.a = [1, 1]
    self.a[1] += self.read()
    return self.a
    """,
        """
interface Foo:
    def foo() -> uint256: nonpayable

@external
def foo() -> uint256:
    return 1

@external
def entry() -> DynArray[uint256, 2]:
    # memory variable, can't be overwritten by extcall, so there
    # is no panic
    a: DynArray[uint256, 2] = [1, 1]
    a[1] += extcall Foo(self).foo()
    return a
    """,
        """
interface Foo:
    def foo() -> uint256: nonpayable

def get_foo() -> uint256:
    return extcall Foo(self).foo()

@external
def foo() -> uint256:
    return 1

@external
def entry() -> DynArray[uint256, 2]:
    # memory variable, can't be overwritten by extcall, so there
    # is no panic
    a: DynArray[uint256, 2] = [1, 1]
    # extcall hidden inside internal function
    a[1] += self.get_foo()
    return a
    """,
        """
a: public(DynArray[uint256, 2])

interface Foo:
    def foo() -> uint256: view

@external
def foo() -> uint256:
    return self.a[1]

@external
def entry() -> DynArray[uint256, 2]:
    self.a = [1, 1]
    self.a[1] += staticcall Foo(self).foo()
    return self.a
    """,
    ],
)
def test_augassign_rhs_references_lhs2(get_contract, source):
    c = get_contract(source)
    assert c.entry() == [1, 2]


@pytest.mark.requires_evm_version("cancun")
def test_augassign_rhs_references_lhs_transient(get_contract):
    source = """
x: transient(DynArray[uint256, 2])

def read() -> uint256:
    return self.x[0]

@external
def entry() -> DynArray[uint256, 2]:
    self.x = [1, 1]
    # test augassign with state read hidden behind function call
    self.x[0] += self.read()
    # augassign with direct state read
    self.x[1] += self.x[0]
    return self.x
    """
    c = get_contract(source)

    assert c.entry() == [2, 3]


@pytest.mark.parametrize(
    "source",
    [
        """
x: transient(DynArray[uint256, 2])

def write() -> uint256:
    return self.x.pop()

@external
def entry() -> DynArray[uint256, 2]:
    self.x = [1, 1]
    # hide state write behind function call
    self.x[1] += self.write()
    return self.x
    """,
        """
x: transient(DynArray[uint256, 2])

@external
def entry() -> DynArray[uint256, 2]:
    self.x = [1, 1]
    # direct state write
    self.x[1] += self.x.pop()
    return self.x
    """,
    ],
)
def test_augassign_rhs_references_lhs_transient2(get_contract, source):
    if not version_check(begin="cancun"):
        # no transient available before cancun
        pytest.skip()

    with pytest.raises(StructureException) as e:
        get_contract(source)
    assert e.value.message == _WRITE_MSG
    assert e.value.hint == _HINT


@pytest.mark.parametrize(
    "typ,in_val,out_val",
    [
        ("uint256", 77, 123),
        ("uint256[3]", [1, 2, 3], [4, 5, 6]),
        ("DynArray[uint256, 3]", [1, 2, 3], [4, 5, 6]),
        ("Bytes[5]", b"vyper", b"conda"),
    ],
)
def test_internal_assign(get_contract, typ, in_val, out_val):
    code = f"""
@internal
def foo(x: {typ}) -> {typ}:
    x = {out_val}
    return x

@external
def bar(x: {typ}) -> {typ}:
    return self.foo(x)
    """
    c = get_contract(code)

    assert c.bar(in_val) == out_val


def test_internal_assign_struct(get_contract):
    code = """
flag Bar:
    BAD
    BAK
    BAZ

struct Foo:
    a: uint256
    b: DynArray[Bar, 3]
    c: String[5]

@internal
def foo(x: Foo) -> Foo:
    x = Foo(a=789, b=[Bar.BAZ, Bar.BAK, Bar.BAD], c=\"conda\")
    return x

@external
def bar(x: Foo) -> Foo:
    return self.foo(x)
    """
    c = get_contract(code)

    assert c.bar((123, [1, 2, 4], "vyper")) == (789, [4, 2, 1], "conda")


def test_internal_assign_struct_member(get_contract):
    code = """
flag Bar:
    BAD
    BAK
    BAZ

struct Foo:
    a: uint256
    b: DynArray[Bar, 3]
    c: String[5]

@internal
def foo(x: Foo) -> Foo:
    x.a = 789
    x.b.pop()
    return x

@external
def bar(x: Foo) -> Foo:
    return self.foo(x)
    """
    c = get_contract(code)

    assert c.bar((123, [1, 2, 4], "vyper")) == (789, [1, 2], "vyper")


def test_internal_augassign(get_contract):
    code = """
@internal
def foo(x: int128) -> int128:
    x += 77
    return x

@external
def bar(x: int128) -> int128:
    return self.foo(x)
    """
    c = get_contract(code)

    assert c.bar(123) == 200


@pytest.mark.parametrize("typ", ["DynArray[uint256, 3]", "uint256[3]"])
def test_internal_augassign_arrays(get_contract, typ):
    code = f"""
@internal
def foo(x: {typ}) -> {typ}:
    x[1] += 77
    return x

@external
def bar(x: {typ}) -> {typ}:
    return self.foo(x)
    """
    c = get_contract(code)

    assert c.bar([1, 2, 3]) == [1, 79, 3]


def test_invalid_external_assign(assert_compile_failed, get_contract):
    code = """
@external
def foo(x: int128):
    x = 5
"""
    assert_compile_failed(lambda: get_contract(code), ImmutableViolation)


def test_invalid_external_augassign(assert_compile_failed, get_contract):
    code = """
@external
def foo(x: int128):
    x += 5
"""
    assert_compile_failed(lambda: get_contract(code), ImmutableViolation)


def test_read_addr_balance_still_works(get_contract):
    code = """
addr: address

@external
def f() -> uint256:
    return self.addr.balance
"""
    c = get_contract(code)
    assert c.f() == 0


def test_assign_with_multi_type_index(get_contract):
    # indices which do not resolve to a single type (like int literal
    # ternaries) are valid write targets
    code = """
h: HashMap[uint256, uint256]

@external
def f(c: bool) -> (uint256[3], uint256):
    x: uint256[3] = [1, 2, 3]
    x[1 if c else 2] = 5
    x[1 if c else 2] += 1
    self.h[1 if c else 2] = 7
    return x, self.h[1 if c else 2]
"""
    c = get_contract(code)
    assert c.f(True) == ([1, 6, 3], 7)
    assert c.f(False) == ([1, 2, 6], 7)


def test_valid_literal_increment(get_contract):
    code = """
storx: uint256

@external
def foo1() -> int128:
    x: int128 = 122
    x += 1
    return x

@external
def foo2() -> uint256:
    x: uint256 = 122
    x += 1
    return x

@external
def foo3(y: uint256) -> uint256:
    self.storx = y
    self.storx += 1
    return self.storx
"""
    c = get_contract(code)

    assert c.foo1() == 123
    assert c.foo2() == 123
    assert c.foo3(11) == 12


def test_invalid_uint256_assignment(assert_compile_failed, get_contract):
    code = """
storx: uint256

@external
def foo2() -> uint256:
    x: uint256 = -1
    x += 1
    return x
"""
    assert_compile_failed(lambda: get_contract(code), TypeMismatch)


def test_invalid_uint256_assignment_calculate_literals(get_contract):
    code = """
storx: uint256

@external
def foo2() -> uint256:
    x: uint256 = 0
    x = 3 * 4 // 2 + 1 - 2
    return x
"""
    c = get_contract(code)

    assert c.foo2() == 5


# See #838. Confirm that nested keys and structs work properly.
def test_nested_map_key_works(get_contract):
    code = """
struct X:
    a: int128
    b: int128
struct Y:
    c: int128
    d: int128
test_map1: HashMap[int128, X]
test_map2: HashMap[int128, Y]

@external
def set():
    self.test_map1[1].a = 333
    self.test_map2[333].c = 111


@external
def get(i: int128) -> int128:
    idx: int128 = self.test_map1[i].a
    return self.test_map2[idx].c
    """
    c = get_contract(code)
    c.set()
    assert c.get(1) == 111


def test_nested_map_key_problem(get_contract):
    code = """
struct X:
    a: int128
    b: int128
struct Y:
    c: int128
    d: int128
test_map1: HashMap[int128, X]
test_map2: HashMap[int128, Y]

@external
def set():
    self.test_map1[1].a = 333
    self.test_map2[333].c = 111


@external
def get() -> int128:
    return self.test_map2[self.test_map1[1].a].c
    """
    c = get_contract(code)
    c.set()
    assert c.get() == 111


@pytest.mark.parametrize(
    "contract",
    [
        """
@external
def foo():
    y: int128 = 1
    z: decimal = y
    """,
        """
@external
def foo():
    y: int128 = 1
    z: decimal = 0.0
    z = y
    """,
        """
@external
def foo():
    y: bool = False
    z: decimal = y
    """,
        """
@external
def foo():
    y: bool = False
    z: decimal = 0.0
    z = y
    """,
        """
@external
def foo():
    y: uint256 = 1
    z: int128 = y
    """,
        """
@external
def foo():
    y: uint256 = 1
    z: int128 = 0
    z = y
    """,
        """
@external
def foo():
    y: int128 = 1
    z: bytes32 = y
    """,
        """
@external
def foo():
    y: int128 = 1
    z: bytes32 = empty(bytes32)
    z = y
    """,
        """
@external
def foo():
    y: uint256 = 1
    z: bytes32 = y
    """,
        """
@external
def foo():
    y: uint256 = 1
    z: bytes32 = empty(bytes32)
    z = y
    """,
    ],
)
def test_invalid_implicit_conversions(contract, assert_compile_failed, get_contract):
    assert_compile_failed(lambda: get_contract(contract), TypeMismatch)


def test_invalid_nonetype_assignment(assert_compile_failed, get_contract):
    code = """
@internal
def bar():
    pass

@external
def foo():
    ret : bool = self.bar()
"""
    assert_compile_failed(lambda: get_contract(code), InvalidType)

    # GH issue 2418


overlap_codes = [
    """
@external
def bug(xs: uint256[2]) -> uint256[2]:
    # Initial value
    ys: uint256[2] = xs
    ys = [ys[1], ys[0]]
    return ys
    """,
    """
foo: uint256[2]
@external
def bug(xs: uint256[2]) -> uint256[2]:
    # Initial value
    self.foo = xs
    self.foo = [self.foo[1], self.foo[0]]
    return self.foo
    """,
    # TODO add transient tests when it's available
]


@pytest.mark.parametrize("code", overlap_codes)
def test_assign_rhs_lhs_overlap(get_contract, code):
    c = get_contract(code)

    assert c.bug([1, 2]) == [2, 1]


def test_assign_rhs_lhs_partial_overlap(get_contract):
    # GH issue 2418, generalize when lhs is not only dependency of rhs.
    code = """
@external
def bug(xs: uint256[2]) -> uint256[2]:
    # Initial value
    ys: uint256[2] = xs
    ys = [xs[1], ys[0]]
    return ys
    """
    c = get_contract(code)

    assert c.bug([1, 2]) == [2, 1]


def test_assign_rhs_lhs_overlap_dynarray(get_contract):
    # GH issue 2418, generalize to dynarrays
    code = """
@external
def bug(xs: DynArray[uint256, 2]) -> DynArray[uint256, 2]:
    ys: DynArray[uint256, 2] = xs
    ys = [ys[1], ys[0]]
    return ys
    """
    c = get_contract(code)
    assert c.bug([1, 2]) == [2, 1]


def test_assign_rhs_lhs_overlap_struct(get_contract):
    # GH issue 2418, generalize to structs
    code = """
struct Point:
    x: uint256
    y: uint256

@external
def bug(p: Point) -> Point:
    t: Point = p
    t = Point(x=t.y, y=t.x)
    return t
    """
    c = get_contract(code)
    assert c.bug((1, 2)) == (2, 1)


mload_merge_codes = [
    (
        """
@external
def foo() -> uint256[4]:
    # copy "backwards"
    xs: uint256[4] = [1, 2, 3, 4]

# dst < src
    xs[0] = xs[1]
    xs[1] = xs[2]
    xs[2] = xs[3]

    return xs
    """,
        [2, 3, 4, 4],
    ),
    (
        """
@external
def foo() -> uint256[4]:
    # copy "forwards"
    xs: uint256[4] = [1, 2, 3, 4]

# src < dst
    xs[1] = xs[0]
    xs[2] = xs[1]
    xs[3] = xs[2]

    return xs
    """,
        [1, 1, 1, 1],
    ),
    (
        """
@external
def foo() -> uint256[5]:
    # partial "forward" copy
    xs: uint256[5] = [1, 2, 3, 4, 5]

# src < dst
    xs[2] = xs[0]
    xs[3] = xs[1]
    xs[4] = xs[2]

    return xs
    """,
        [1, 2, 1, 2, 1],
    ),
]


# functional test that mload merging does not occur when source and dest
# buffers overlap. (note: mload merging only applies after cancun)
@pytest.mark.parametrize("code,expected_result", mload_merge_codes)
def test_mcopy_overlap(get_contract, code, expected_result):
    c = get_contract(code)
    assert c.foo() == expected_result


@pytest.mark.parametrize("bound", ["3", "INF"])
@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize(
    "source,selected,unselected",
    [
        ("b.rows[0].pair", ([1, 2], 7), ([1, 2], 7)),
        ("b.rows[0].pair if flag else other", ([1, 2], 7), ([9], 8)),
        ("other if flag else b.rows[0].pair", ([9], 8), ([1, 2], 7)),
        ("(b.rows[0].pair, other)[0]", ([1, 2], 7), ([1, 2], 7)),
    ],
)
def test_tuple_unpack_source_frozen_before_target(
    get_contract, experimental_codegen, bound, owned, source, selected, unselected
):
    if bound == "INF" and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")

    # Leave the values unchanged while acquiring ownership of an INF payload.
    prepare = "b.rows[0].pair[0].append(9)\n    b.rows[0].pair[0].pop()" if owned else "pass"
    code = f"""
struct Row:
    pair: (DynArray[uint256, 4], uint256)

struct S:
    rows: DynArray[Row, {bound}]

@external
def f(flag: bool) -> (DynArray[uint256, 4], uint256, DynArray[uint256, 4]):
    b: S = S(rows=[Row(pair=([1, 2], 7))])
    other: (DynArray[uint256, 4], uint256) = ([9], 8)
    out: DynArray[DynArray[uint256, 4], 2] = [[]]
    z: uint256 = 0
    {prepare}
    out[b.rows[0].pair[0].pop() - 2], z = {source}
    return out[0], z, b.rows[0].pair[0]
"""
    c = get_contract(code)
    assert c.f(True) == (*selected, [1])
    assert c.f(False) == (*unselected, [1])


@pytest.mark.parametrize("source", ["a", "a if flag else other"])
def test_tuple_unpack_source_survives_first_store(get_contract, source):
    code = f"""
@external
def f(flag: bool) -> (DynArray[uint256, 2], DynArray[uint256, 2]):
    a: (DynArray[uint256, 2], DynArray[uint256, 2]) = ([1], [2])
    other: (DynArray[uint256, 2], DynArray[uint256, 2]) = ([3], [4])
    a[1], a[0] = {source}
    return a
"""
    c = get_contract(code)
    assert c.f(True) == ([2], [1])
    assert c.f(False) == (([4], [3]) if "flag" in source else ([2], [1]))
