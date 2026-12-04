import pytest

# a constant is folded into every expression which uses it, and every use is
# type checked on its own. a use can give the value a wider type than the
# declaration does, e.g. `DynArray[DynArray[uint256, 4], 4]` for a constant
# declared as `DynArray[DynArray[uint256, 2], 2]`. in these tests the use
# with the wider type is type checked last (functions are type checked in
# source order).

NESTED_T = "DynArray[DynArray[uint256, 2], 2]"
NESTED = [[1], [2, 3]]

# (declared type, value, a wider type the constant can also be used with)
TWO_BOUNDS = [
    (NESTED_T, NESTED, "DynArray[DynArray[uint256, 4], 4]"),
    (NESTED_T, NESTED, "DynArray[DynArray[uint256, INF], INF]"),
    (NESTED_T, [[], [2, 3]], "DynArray[DynArray[uint256, 4], 2]"),
    (
        "DynArray[DynArray[DynArray[uint256, 2], 2], 2]",
        [[[1], [2, 3]], [[4]]],
        "DynArray[DynArray[DynArray[uint256, 4], 3], 2]",
    ),
    (
        "DynArray[DynArray[DynArray[uint256, 2], 2], 2]",
        [[[1], [2, 3]], [[4]]],
        "DynArray[DynArray[DynArray[uint256, INF], INF], INF]",
    ),
    ("DynArray[uint256, 2][2]", NESTED, "DynArray[uint256, 4][2]"),
    (
        "DynArray[DynArray[Bytes[5], 2], 2]",
        [[b"a"], [b"bc", b"d"]],
        "DynArray[DynArray[Bytes[8], 3], 2]",
    ),
]


def _skip_unbounded_on_legacy(typ, experimental_codegen):
    if "INF" in typ and not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")


def test_constant_returned_with_two_bounds(get_contract):
    # GH 5458
    code = """
C: constant(DynArray[DynArray[uint256, 2], 2]) = [[1]]

@external
def f() -> DynArray[DynArray[uint256, 2], 2]:
    return C

@external
def g() -> DynArray[DynArray[uint256, 9], 2]:
    return C
    """
    c = get_contract(code)
    assert c.f() == [[1]]
    assert c.g() == [[1]]


@pytest.mark.parametrize("typ,value,wide_typ", TWO_BOUNDS)
def test_constant_used_with_two_bounds(get_contract, experimental_codegen, typ, value, wide_typ):
    _skip_unbounded_on_legacy(wide_typ, experimental_codegen)

    code = f"""
C: constant({typ}) = {value}

@external
def narrow() -> {typ}:
    x: {typ} = C
    return x

@external
def wide() -> {wide_typ}:
    x: {wide_typ} = C
    return x
    """
    c = get_contract(code)
    assert c.narrow() == value
    assert c.wide() == value


def test_tuple_constant_used_with_two_bounds(get_contract):
    code = """
C: constant((DynArray[uint256, 2], uint256)) = ([1, 2], 3)

@external
def narrow() -> (DynArray[uint256, 2], uint256):
    return C

@external
def wide() -> (DynArray[uint256, 4], uint256):
    return C
    """
    c = get_contract(code)
    assert c.narrow() == ([1, 2], 3)
    assert c.wide() == ([1, 2], 3)


def test_constant_copy_grows_to_wider_bound(get_contract):
    code = f"""
C: constant({NESTED_T}) = {NESTED}

@external
def narrow() -> {NESTED_T}:
    return C

@external
def wide() -> DynArray[DynArray[uint256, 4], 4]:
    x: DynArray[DynArray[uint256, 4], 4] = C
    x[0].append(7)
    x[0].append(8)
    x[0].append(9)
    x.append([10, 11, 12, 13])
    return x
    """
    c = get_contract(code)
    assert c.narrow() == NESTED
    assert c.wide() == [[1, 7, 8, 9], [2, 3], [10, 11, 12, 13]]


NARROW_USES = {
    "return_value": f"""
@external
def narrow() -> {NESTED_T}:
    return C
    """,
    "internal_argument": f"""
@internal
def _identity(xs: {NESTED_T}) -> {NESTED_T}:
    return xs

@external
def narrow() -> {NESTED_T}:
    return self._identity(C)
    """,
    "default_argument": f"""
@external
def narrow(xs: {NESTED_T} = C) -> {NESTED_T}:
    return xs
    """,
    "storage": f"""
s: {NESTED_T}

@external
def narrow() -> {NESTED_T}:
    self.s = C
    return self.s
    """,
    "struct_member": f"""
struct S:
    xs: {NESTED_T}

@external
def narrow() -> {NESTED_T}:
    s: S = S(xs=C)
    return s.xs
    """,
    "ternary_arm": f"""
@external
def narrow() -> {NESTED_T}:
    xs: {NESTED_T} = [[5]]
    return C if len(xs) == 1 else xs
    """,
    "subscript": f"""
@external
def narrow() -> {NESTED_T}:
    i: uint256 = 1
    return [C[0], C[i]]
    """,
}


@pytest.mark.parametrize("narrow_use", NARROW_USES)
@pytest.mark.parametrize("wide_bound", ("4", "INF"))
def test_constant_narrow_use_before_wider_use(
    get_contract, experimental_codegen, narrow_use, wide_bound
):
    wide_typ = f"DynArray[DynArray[uint256, {wide_bound}], {wide_bound}]"
    _skip_unbounded_on_legacy(wide_typ, experimental_codegen)

    code = f"""
C: constant({NESTED_T}) = {NESTED}
{NARROW_USES[narrow_use]}
@external
def wide() -> {wide_typ}:
    return C
    """
    c = get_contract(code)
    assert c.narrow() == NESTED
    assert c.wide() == NESTED


# (declarations, expression with the declared bounds, expression used with wider bounds)
DERIVED = {
    "wider_alias": (
        f"""
C: constant({NESTED_T}) = {NESTED}
D: constant(DynArray[DynArray[uint256, 4], 4]) = C
        """,
        "C",
        "D",
    ),
    "element_of_constant": (
        f"""
A: constant(DynArray[uint256, 2]) = [1]
C: constant({NESTED_T}) = [A, [2, 3]]
        """,
        "C",
        "C",
    ),
    "subscript_of_constant": (
        f"""
C: constant(DynArray[{NESTED_T}, 2]) = [{NESTED}, [[4]]]
        """,
        "C[0]",
        "C[0]",
    ),
    "ternary_of_constants": (
        f"""
A: constant({NESTED_T}) = {NESTED}
B: constant({NESTED_T}) = [[4]]
C: constant({NESTED_T}) = A if True else B
        """,
        "C",
        "C",
    ),
}


@pytest.mark.parametrize("derived", DERIVED)
def test_constant_built_from_constant_used_with_two_bounds(get_contract, derived):
    declarations, narrow_expr, wide_expr = DERIVED[derived]
    code = f"""
{declarations}
@external
def narrow() -> {NESTED_T}:
    x: {NESTED_T} = {narrow_expr}
    return x

@external
def wide() -> DynArray[DynArray[uint256, 4], 4]:
    return {wide_expr}
    """
    c = get_contract(code)
    assert c.narrow() == NESTED
    assert c.wide() == NESTED


# the inner lists have the same length, so the literal alone could also be
# typed as an array of static arrays
SQUARE = [[1, 2], [3, 4]]


@pytest.mark.parametrize(
    "annotation", ("constant(DynArray[uint256, 2][2])", "public(constant(DynArray[uint256, 2][2]))")
)
def test_constant_element_of_wider_constant(get_contract, annotation):
    code = f"""
C: {annotation} = {SQUARE}
D: constant(DynArray[uint256, 5][2][1]) = [C]

@external
def c_ij(i: uint256, j: uint256) -> uint256:
    return C[i][j]

@external
def d_ij(i: uint256, j: uint256) -> uint256:
    return D[0][i][j]
    """
    c = get_contract(code)
    for i in range(2):
        for j in range(2):
            assert c.c_ij(i, j) == SQUARE[i][j]
            assert c.d_ij(i, j) == SQUARE[i][j]


# where the use with the declared bounds is: (function of the library, expression in the importer)
IMPORTED_NARROW_USES = {
    "in_library": (
        f"""
@internal
def narrow() -> {NESTED_T}:
    x: {NESTED_T} = C
    return x
        """,
        "lib.narrow()",
    ),
    "in_importer": ("", "lib.C"),
}


@pytest.mark.parametrize("narrow_use", IMPORTED_NARROW_USES)
def test_imported_constant_used_with_two_bounds(get_contract, make_input_bundle, narrow_use):
    lib_function, narrow_expr = IMPORTED_NARROW_USES[narrow_use]
    lib = f"""
C: constant({NESTED_T}) = {NESTED}
{lib_function}
    """
    main = f"""
import lib

@external
def narrow() -> {NESTED_T}:
    return {narrow_expr}

@external
def wide() -> DynArray[DynArray[uint256, 4], 4]:
    return lib.C
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    c = get_contract(main, input_bundle=input_bundle)
    assert c.narrow() == NESTED
    assert c.wide() == NESTED


@pytest.mark.parametrize("typ", ("DynArray[DynArray[uint256, 2], 2]", "DynArray[uint256, 2][2]"))
def test_public_constant_used_in_function(get_contract, typ):
    code = f"""
C: public(constant({typ})) = {SQUARE}

@external
def get() -> {typ}:
    return C
    """
    c = get_contract(code)
    assert c.get() == SQUARE
    for i in range(2):
        for j in range(2):
            assert c.C(i, j) == SQUARE[i][j]


@pytest.mark.parametrize("exports", ("lib.C", "lib.__interface__"))
def test_exported_constant_returned_with_wider_bound(get_contract, make_input_bundle, exports):
    lib = f"""
C: public(constant(DynArray[uint256, 2][2])) = {SQUARE}
    """
    main = f"""
import lib

exports: {exports}

@external
def wide() -> DynArray[uint256, 5][2]:
    return lib.C
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    c = get_contract(main, input_bundle=input_bundle)
    assert c.wide() == SQUARE
    for i in range(2):
        for j in range(2):
            assert c.C(i, j) == SQUARE[i][j]


def test_exported_constant_stored_with_wider_bound(get_contract, make_input_bundle):
    lib = f"""
C: public(constant(DynArray[uint256, 2][2])) = {SQUARE}

def narrow() -> DynArray[uint256, 2][2]:
    return C
    """
    main = """
import lib

exports: lib.C

x: DynArray[uint256, 3][2]

@external
def wide() -> DynArray[uint256, 3][2]:
    self.x = lib.C
    return self.x

@external
def narrow() -> DynArray[uint256, 2][2]:
    return lib.narrow()
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    c = get_contract(main, input_bundle=input_bundle)
    assert c.wide() == SQUARE
    assert c.narrow() == SQUARE
    for i in range(2):
        for j in range(2):
            assert c.C(i, j) == SQUARE[i][j]
