import pytest

from vyper import compile_code
from vyper.exceptions import OverflowException, TypeMismatch


def test_state_accessor(get_contract):
    state_accessor = """
y: HashMap[int128, int128]

@external
def oo():
    self.y[3] = 5

@external
def foo() -> int128:
    return self.y[3]

    """

    c = get_contract(state_accessor)
    c.oo()
    assert c.foo() == 5


def test_getter_code(get_contract):
    getter_code = """
interface V:
    def foo(): nonpayable

struct W:
    a: uint256
    b: int128[7]
    c: Bytes[100]
    e: int128[3][3]
    f: uint256
    g: uint256
x: public(uint256)
y: public(int128[5])
z: public(Bytes[100])
w: public(HashMap[int128, W])
a: public(uint256[10][10])
b: public(HashMap[uint256, HashMap[address, uint256[4]]])
c: public(constant(uint256)) = 1
d: public(immutable(uint256))
e: public(immutable(uint256[2]))
f: public(constant(uint256[2])) = [3, 7]
g: public(constant(V)) = V(0xFFfFfFffFFfffFFfFFfFFFFFffFFFffffFfFFFfF)

@deploy
def __init__():
    self.x = as_wei_value(7, "wei")
    self.y[1] = 9
    self.z = b"cow"
    self.w[1].a = 11
    self.w[1].b[2] = 13
    self.w[1].c = b"horse"
    self.w[2].e[1][2] = 17
    self.w[3].f = 750
    self.w[3].g = 751
    self.a[1][4] = 666
    self.b[42][self] = [5,6,7,8]
    self.d = 1729
    self.e = [2, 3]
    """

    c = get_contract(getter_code)
    assert c.x() == 7
    assert c.y(1) == 9
    assert c.z() == b"cow"
    assert c.w(1)[0] == 11  # W.a
    assert c.w(1)[1][2] == 13  # W.b[2]
    assert c.w(1)[2] == b"horse"  # W.c
    assert c.w(2)[3][1][2] == 17  # W.e[1][2]
    assert c.w(3)[4] == 750  # W.f
    assert c.w(3)[5] == 751  # W.g
    assert c.a(1, 4) == 666
    assert c.b(42, c.address, 2) == 7
    assert c.c() == 1
    assert c.d() == 1729
    assert c.e(0) == 2
    assert [c.f(i) for i in range(2)] == [3, 7]
    assert c.g() == "0xFFfFfFffFFfffFFfFFfFFFFFffFFFffffFfFFFfF"


def test_getter_mutability(get_contract):
    code = """
foo: public(uint256)
goo: public(String[69])
bar: public(uint256[4][5])
baz: public(HashMap[address, Bytes[100]])
potatoes: public(HashMap[uint256, HashMap[bytes32, uint256[4]]])
nyoro: public(constant(uint256)) = 2
kune: public(immutable(uint256))

@deploy
def __init__():
    self.kune = 2
"""

    contract = get_contract(code)

    for item in contract.abi:
        if item["type"] == "constructor":
            continue
        assert item["stateMutability"] == "view"


@pytest.mark.parametrize(
    "typ,index,expected_error",
    [
        ("uint256", "-1", TypeMismatch),
        ("uint256", "0-1", TypeMismatch),
        ("uint256", "0-1+1", TypeMismatch),
        ("uint256", "2**256", OverflowException),
        ("uint256", "2**256 // 2", OverflowException),
        ("uint256", "2 * 2**255", OverflowException),
        ("int256", "-2**255", TypeMismatch),
        ("int256", "-2**256", OverflowException),
        ("int256", "2**255", TypeMismatch),
        ("int256", "2**256 - 5", OverflowException),
        ("int256", "2 * 2**254", TypeMismatch),
        ("int8", "*".join(["2"] * 7), TypeMismatch),
    ],
)
def test_hashmap_index_checks(typ, index, expected_error):
    code = f"""
m: HashMap[{typ}, uint256]

@external
def foo():
    self.m[{index}] = 2
    """
    with pytest.raises(expected_error):
        compile_code(code)


def test_public_constant_comparison(get_contract):
    # the value of a public constant is a comparison
    code = """
C: public(constant(bool)) = 1 < 2
D: public(constant(bool)) = 3 in [1, 2]
    """
    c = get_contract(code)

    assert c.C() is True
    assert c.D() is False


STRUCT = """
struct P:
    a: uint256
"""

# type, number of getter arguments, value as vyper source, value. some list in
# each of the literals could also be typed as a static array.
LIST_CONSTANTS = [
    ("DynArray[uint256, 3]", 1, "[1, 2]", [1, 2]),
    ("DynArray[uint256, 2][2]", 2, "[[1, 2], [3, 4]]", [[1, 2], [3, 4]]),
    ("DynArray[uint256, 5][2]", 2, "[[1, 2], [3, 4]]", [[1, 2], [3, 4]]),
    ("DynArray[uint256, 2][2][1]", 3, "[[[1, 2], [3, 4]]]", [[[1, 2], [3, 4]]]),
    ("DynArray[String[3], 2][1]", 2, '[["abc", ""]]', [["abc", ""]]),
    ("DynArray[DynArray[uint256, 2], 2]", 2, "[[1, 2], [3, 4]]", [[1, 2], [3, 4]]),
    # the value is an element of a list literal
    ("DynArray[uint256, 2][2]", 2, "[[[1, 2], [3, 4]]][0]", [[1, 2], [3, 4]]),
    # a ternary of list literals gets its type from the declaration. a getter
    # which types the value on its own does not compile (`Ambiguous type`)
    ("DynArray[uint256, 3][2]", 2, "[[1, 2], [3]] if True else [[4], [5]]", [[1, 2], [3]]),
    # a struct constructor is not folded to a literal, so every use of these
    # constants reads the list of the declaration. next to the getter, a use
    # failed even for a list which is not nested (`assigning P[2] to
    # DynArray[P, 2]`), where a list of literals worked.
    ("DynArray[P, 2]", 1, "[P(a=1), P(a=2)]", [(1,), (2,)]),
    ("DynArray[P, 5]", 1, "[P(a=1), P(a=2)]", [(1,), (2,)]),
    ("DynArray[P, 2][1]", 2, "[[P(a=1), P(a=2)]]", [[(1,), (2,)]]),
]

# constants of an unbounded type. they are left out where the constant is
# stored or ABI-encoded into a buffer, which both need a bound.
UNBOUNDED_LIST_CONSTANTS = [
    ("DynArray[P, INF]", 1, "[P(a=1), P(a=2)]", [(1,), (2,)]),
    ("DynArray[DynArray[uint256, 2], INF]", 2, "[[1, 2], [3, 4]]", [[1, 2], [3, 4]]),
]


def check_getter(tx_failed, getter, n_args, value, *index):
    if len(index) == n_args:
        assert getter(*index) == value
        return

    for i, item in enumerate(value):
        check_getter(tx_failed, getter, n_args, item, *index, i)

    # the index is checked against the actual length, not against the bound
    padding = [0] * (n_args - len(index) - 1)
    with tx_failed():
        getter(*index, len(value), *padding)


@pytest.mark.parametrize("typ,n_args,source,value", LIST_CONSTANTS + UNBOUNDED_LIST_CONSTANTS)
def test_public_list_constant_getter(
    get_contract, tx_failed, experimental_codegen, typ, n_args, source, value
):
    if "INF" in typ and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")

    # the getter returns every element and checks the index against the
    # length, in a contract which also uses the constant
    code = f"""
{STRUCT}

C: public(constant({typ})) = {source}

@external
def foo() -> {typ}:
    return C
    """
    c = get_contract(code)

    assert c.foo() == value
    check_getter(tx_failed, c.C, n_args, value)


@pytest.mark.parametrize("typ,n_args,source,value", LIST_CONSTANTS + UNBOUNDED_LIST_CONSTANTS)
def test_public_list_constant_return(
    get_contract, experimental_codegen, typ, n_args, source, value
):
    if "INF" in typ and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")

    code = f"""
{STRUCT}

struct S:
    a: uint256
    b: {typ}

C: public(constant({typ})) = {source}

@external
def foo() -> {typ}:
    return C

@external
def foo_tuple() -> (uint256, {typ}):
    return 7, C

@external
def foo_struct() -> S:
    return S(a=7, b=C)
    """
    c = get_contract(code)

    assert c.foo() == value
    assert c.foo_tuple() == (7, value)
    assert c.foo_struct() == (7, value)


@pytest.mark.parametrize("typ,n_args,source,value", LIST_CONSTANTS + UNBOUNDED_LIST_CONSTANTS)
def test_public_list_constant_log(
    get_contract, get_logs, experimental_codegen, typ, n_args, source, value
):
    if "INF" in typ and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")

    code = f"""
{STRUCT}

event E:
    a: uint256
    b: {typ}

C: public(constant({typ})) = {source}

@external
def foo():
    log E(a=7, b=C)
    """
    c = get_contract(code)

    c.foo()
    (event,) = get_logs(c, "E")
    assert event.args.a == 7
    assert event.args.b == value


@pytest.mark.parametrize("typ,n_args,source,value", LIST_CONSTANTS)
def test_public_list_constant_abi_encode(get_contract, typ, n_args, source, value):
    code = f"""
{STRUCT}

C: public(constant({typ})) = {source}

@external
def encode_arg(x: {typ}) -> Bytes[1024]:
    return abi_encode(x)

@external
def encode() -> Bytes[1024]:
    return abi_encode(C)

@external
def encoded_length() -> uint256:
    return len(abi_encode(C))

@external
def same_hash(x: {typ}) -> bool:
    return keccak256(abi_encode(x)) == keccak256(abi_encode(C))
    """
    c = get_contract(code)

    expected = c.encode_arg(value)
    assert c.encode() == expected
    assert c.encoded_length() == len(expected)
    assert c.same_hash(value) is True


@pytest.mark.parametrize("typ,n_args,source,value", LIST_CONSTANTS)
def test_public_list_constant_variable(get_contract, typ, n_args, source, value):
    code = f"""
{STRUCT}

C: public(constant({typ})) = {source}

x: {typ}

@external
def foo() -> {typ}:
    x: {typ} = C
    return x

@external
def bar() -> {typ}:
    self.x = C
    return self.x
    """
    c = get_contract(code)

    assert c.foo() == value
    stored = c.bar()
    assert stored == value


@pytest.mark.parametrize("exports", ("lib1.C", "lib1.__interface__"))
def test_public_list_constant_exported(get_contract, make_input_bundle, tx_failed, exports):
    lib1 = """
C: public(constant(DynArray[uint256, 2][2])) = [[1, 2], [3, 4]]
    """
    main = f"""
import lib1

exports: {exports}

@external
def foo() -> DynArray[uint256, 2][2]:
    return lib1.C

@external
def bar(x: DynArray[uint256, 2][2]) -> bool:
    return keccak256(abi_encode(x)) == keccak256(abi_encode(lib1.C))
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})
    c = get_contract(main, input_bundle=input_bundle)

    value = [[1, 2], [3, 4]]
    assert c.foo() == value
    assert c.bar(value) is True
    check_getter(tx_failed, c.C, 2, value)


def test_public_list_constant_in_public_constant(get_contract, tx_failed):
    # `A` is an element of `D`, which declares a wider bound for the inner
    # lists. neither getter may change the type of the list of `A` for the
    # other one, or the contract does not compile (e.g. `assigning
    # DynArray[uint256, 5] to DynArray[uint256, 2]`)
    code = """
A: public(constant(DynArray[uint256, 2][2])) = [[1, 2], [3, 4]]
D: public(constant(DynArray[uint256, 5][2][1])) = [A]
    """
    c = get_contract(code)

    check_getter(tx_failed, c.A, 2, [[1, 2], [3, 4]])
    check_getter(tx_failed, c.D, 3, [[[1, 2], [3, 4]]])


def test_public_list_constant_of_used_constant(get_contract, tx_failed):
    # like above, but `A` is read by a function instead of a getter
    code = """
A: constant(DynArray[uint256, 2][2]) = [[1, 2], [3, 4]]
D: public(constant(DynArray[uint256, 5][2][1])) = [A]

@external
def foo() -> DynArray[uint256, 2][2]:
    x: DynArray[uint256, 2][2] = A
    return x
    """
    c = get_contract(code)

    assert c.foo() == [[1, 2], [3, 4]]
    check_getter(tx_failed, c.D, 3, [[[1, 2], [3, 4]]])


def test_public_list_constant_of_constant_element(get_contract, tx_failed):
    # `C` is an element of `ROWS` and declares a wider bound for its inner
    # lists. `empty(uint256)` keeps `ROWS` from being folded to a literal.
    # the getter must not read the inner lists of `ROWS` with the bound of
    # `C`, which returns 0, 2, 0, 2
    code = """
ROWS: constant(DynArray[uint256, 2][2][1]) = [[[empty(uint256), 2], [3, 4]]]
C: public(constant(DynArray[uint256, 5][2])) = ROWS[0]
    """
    c = get_contract(code)

    check_getter(tx_failed, c.C, 2, [[0, 2], [3, 4]])


def test_public_list_constant_getter_gas(env, get_contract):
    # the getter reads one element. it does not pay for the capacity which
    # the declaration reserves for the inner lists
    code = """
C: public(constant(DynArray[uint256, {bound}][2])) = [[11], [12]]
    """
    gas = {}
    for bound in (1, 10000):
        c = get_contract(code.format(bound=bound))
        assert c.C(1, 0) == 12
        gas[bound] = env.last_result.gas_used
    assert gas[10000] == gas[1]
