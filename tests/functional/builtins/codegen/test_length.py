import pytest


def test_test_length(get_contract):
    test_length = """
y: Bytes[10]

@external
def foo(inp: Bytes[10]) -> uint256:
    x: Bytes[5] = slice(inp,1, 5)
    self.y = slice(inp, 2, 4)
    return len(inp) * 100 + len(x) * 10 + len(self.y)
    """

    c = get_contract(test_length)
    assert c.foo(b"badminton") == 954, c.foo(b"badminton")
    print("Passed length test")


@pytest.mark.parametrize("typ", ["DynArray[uint256, 50]", "Bytes[50]", "String[50]"])
def test_zero_length(get_contract, typ):
    code = f"""
@external
def boo() -> uint256:
    e: uint256 = len(empty({typ}))
    return e
    """

    c = get_contract(code)
    assert c.boo() == 0


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("len(LIST)", 2),
        ("len(PUBLIC_LIST)", 2),
        ("len(LIST_ALIAS)", 2),
        ("len(NESTED[0]) * 10 + len(NESTED[1])", 13),
        ("len([1, 2])", 2),
        ("len([x, y])", 2),
        ("len([x, 5, y])", 3),
        ("len(LIST) + 40", 42),
        ("1 if len(LIST) == 2 else 0", 1),
        ("len(BYTES_LIST)", 3),
        ('len([b"a", b"bc"])', 2),
        ("len(FOO.xs)", 2),
        ("len(Foo(xs=[x, y]).xs)", 2),
    ],
)
def test_len_of_list_literal_or_constant(get_contract, expr, expected):
    code = f"""
struct Foo:
    xs: DynArray[uint256, 3]

LIST: constant(DynArray[uint256, 3]) = [1, 2]
PUBLIC_LIST: public(constant(DynArray[uint256, 3])) = [1, 2]
LIST_ALIAS: constant(DynArray[uint256, 3]) = LIST
NESTED: constant(DynArray[DynArray[uint256, 3], 3]) = [[1], [1, 2, 3]]
BYTES_LIST: constant(DynArray[Bytes[3], 3]) = [b"a", b"bc", b"def"]
FOO: constant(Foo) = Foo(xs=[1, 2])

@external
def foo(x: uint256, y: uint256) -> uint256:
    return {expr}
    """

    c = get_contract(code)
    assert c.foo(7, 8) == expected


def test_len_of_list_literal_evaluates_elements(get_contract):
    code = """
counter: uint256

@internal
def bump() -> uint256:
    self.counter += 1
    return self.counter

@external
def foo() -> (uint256, uint256):
    n: uint256 = len([self.bump(), self.bump()])
    return n, self.counter
    """

    c = get_contract(code)
    assert c.foo() == (2, 2)


def test_len_of_imported_list_constant(get_contract, make_input_bundle):
    lib = """
LIST: constant(DynArray[uint256, 3]) = [1, 2]
    """
    code = """
import lib

@external
def foo() -> uint256:
    return len(lib.LIST)
    """

    input_bundle = make_input_bundle({"lib.vy": lib})
    c = get_contract(code, input_bundle=input_bundle)
    assert c.foo() == 2


def test_len_of_list_constant_as_range_end(get_contract):
    code = """
LIST: constant(DynArray[uint256, 3]) = [1, 2]

@external
def foo() -> uint256:
    s: uint256 = 0
    for i: uint256 in range(len(LIST), bound=3):
        s += 1
    return s
    """

    c = get_contract(code)
    assert c.foo() == 2
