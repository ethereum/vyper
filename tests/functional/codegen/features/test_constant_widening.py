import pytest
from eth.codecs import abi

from vyper.exceptions import CodegenPanic

# a constant can be declared with wider bounds than its value, e.g. a
# `DynArray[DynArray[uint256, 5], 3]` constant set to a
# `DynArray[DynArray[uint256, 2], 2]` value. the two types have different
# memory layouts (6 words per element instead of 3), and the constant is
# read with the layout of its value.

STRUCT_MEMBER_CONSTANT = """
struct S:
    xs: DynArray[{narrow}, 2]

NARROW: constant(S) = S(xs={values})
WIDE: constant(DynArray[{wide}, {bound}]) = NARROW.xs
"""

ROWS = [[1, 2], [3, 4]]

ELEMENT_TYPES = [
    ("DynArray[uint256, 2]", "DynArray[uint256, 5]", ROWS),
    ("String[5]", "String[40]", ["ab", "cd"]),
]
ABI_TYPES = {"DynArray[uint256, 5]": "uint256[][]", "String[40]": "string[]"}


@pytest.mark.parametrize("narrow,wide,values", ELEMENT_TYPES)
@pytest.mark.parametrize("bound", ["3", "INF"])
def test_constant_from_struct_member(
    get_contract, experimental_codegen, narrow, wide, values, bound
):
    if bound == "INF" and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")
    code = f"""
{STRUCT_MEMBER_CONSTANT.format(narrow=narrow, wide=wide, values=values, bound=bound)}

@external
def element(i: uint256) -> {wide}:
    return WIDE[i]

@external
def iterate() -> DynArray[{wide}, 2]:
    ret: DynArray[{wide}, 2] = []
    for x: {wide} in WIDE:
        ret.append(x)
    return ret
    """
    c = get_contract(code)
    assert [c.element(i) for i in range(2)] == values
    assert c.iterate() == values


@pytest.mark.parametrize("narrow,wide,values", ELEMENT_TYPES)
@pytest.mark.parametrize("bound", ["3", "INF"])
def test_abi_encode_constant(
    get_contract, request, experimental_codegen, narrow, wide, values, bound
):
    if bound == "INF" and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")
    if not experimental_codegen:
        reason = "legacy codegen panics on abi_encode of a value narrower than its type"
        request.applymarker(pytest.mark.xfail(raises=CodegenPanic, reason=reason))
    encoded_t = "Bytes[INF]" if bound == "INF" else "Bytes[1024]"
    code = f"""
{STRUCT_MEMBER_CONSTANT.format(narrow=narrow, wide=wide, values=values, bound=bound)}

@external
def encode() -> {encoded_t}:
    return abi_encode(WIDE, ensure_tuple=False)
    """
    c = get_contract(code)
    assert c.encode() == abi.encode(ABI_TYPES[wide], values)


def test_constant_alias(get_contract):
    code = """
struct P:
    a: uint256

NARROW: constant(DynArray[P, 2][2][2]) = [
    [[P(a=1), P(a=2)], [P(a=3), P(a=4)]],
    [[P(a=5), P(a=6)], [P(a=7), P(a=8)]],
]
WIDE: public(constant(DynArray[P, 5][2][2])) = NARROW

@external
def element(i: uint256, j: uint256, k: uint256) -> uint256:
    return WIDE[i][j][k].a

@external
def iterate(i: uint256) -> DynArray[uint256, 4]:
    ret: DynArray[uint256, 4] = []
    for row: DynArray[P, 5] in WIDE[i]:
        for p: P in row:
            ret.append(p.a)
    return ret
    """
    c = get_contract(code)
    values = [[[1, 2], [3, 4]], [[5, 6], [7, 8]]]
    for i in range(2):
        for j in range(2):
            for k in range(2):
                assert c.element(i, j, k) == values[i][j][k]
                assert c.WIDE(i, j, k) == (values[i][j][k],)
        assert c.iterate(i) == values[i][0] + values[i][1]


def test_tuple_constant_member(get_contract):
    code = """
struct P:
    a: uint256

NARROW: constant((uint256, DynArray[P, 2][2])) = (7, [[P(a=1), P(a=2)], [P(a=3), P(a=4)]])
WIDE: constant((uint256, DynArray[P, 5][2])) = NARROW

@external
def element(i: uint256, j: uint256) -> uint256:
    return WIDE[1][i][j].a

@external
def iterate() -> DynArray[uint256, 4]:
    ret: DynArray[uint256, 4] = []
    for row: DynArray[P, 5] in WIDE[1]:
        for p: P in row:
            ret.append(p.a)
    return ret
    """
    c = get_contract(code)
    assert [[c.element(i, j) for j in range(2)] for i in range(2)] == ROWS
    assert c.iterate() == [1, 2, 3, 4]


def test_module_constant(get_contract, make_input_bundle):
    lib = """
struct S:
    rows: DynArray[uint256, 2][2]

NARROW: constant(S) = S(rows=[[1, 2], [3, 4]])
WIDE: constant(DynArray[uint256, 5][2]) = NARROW.rows
    """
    code = """
import lib

@external
def element(i: uint256, j: uint256) -> uint256:
    return lib.WIDE[i][j]

@external
def iterate() -> DynArray[uint256, 4]:
    ret: DynArray[uint256, 4] = []
    for row: DynArray[uint256, 5] in lib.WIDE:
        for x: uint256 in row:
            ret.append(x)
    return ret
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    c = get_contract(code, input_bundle=input_bundle)
    assert [[c.element(i, j) for j in range(2)] for i in range(2)] == ROWS
    assert c.iterate() == [1, 2, 3, 4]
