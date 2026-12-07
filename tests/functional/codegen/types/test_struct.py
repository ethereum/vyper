import pytest


def test_nested_struct(get_contract):
    code = """
struct Animal:
    location: address
    fur: String[32]

struct Human:
    location: address
    animal: Animal

@external
def modify_nested_struct(_human: Human) -> Human:
    human: Human = _human

    # do stuff, edit the structs
    # (13 is the length of the result)
    human.animal.fur = slice(concat(human.animal.fur, " is great"), 0, 13)

    return human
    """
    c = get_contract(code)
    addr1 = "0x1234567890123456789012345678901234567890"
    addr2 = "0x1234567890123456789012345678900000000000"
    # assert c.modify_nested_tuple([addr1, 123], [addr2, 456]) == ([addr1, 124], [addr2, 457])
    assert c.modify_nested_struct((addr1, (addr2, "wool"))) == (addr1, (addr2, "wool is great"))


def test_nested_single_struct(get_contract):
    code = """
struct Animal:
    fur: String[32]

struct Human:
    animal: Animal

@external
def modify_nested_single_struct(_human: Human) -> Human:
    human: Human = _human

    # do stuff, edit the structs
    # (13 is the length of the result)
    human.animal.fur = slice(concat(human.animal.fur, " is great"), 0, 13)

    return human
    """
    c = get_contract(code)

    assert c.modify_nested_single_struct((("wool",),)) == (("wool is great",),)


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("S(a=5, b=self.bump()).a", (5, 1)),
        ("S(a=self.bump(), b=5).b", (5, 1)),
        ("S(a=self.bump(), b=self.bump()).b", (2, 2)),
        ("T(s=S(a=self.bump(), b=self.bump()), c=7).c", (7, 2)),
        ("T(s=S(a=self.bump(), b=6), c=self.bump()).s.b", (6, 2)),
    ],
)
def test_struct_literal_member_evaluates_other_members(get_contract, expr, expected):
    code = f"""
struct S:
    a: uint256
    b: uint256

struct T:
    s: S
    c: uint256

counter: uint256

@internal
def bump() -> uint256:
    self.counter += 1
    return self.counter

@external
def foo() -> (uint256, uint256):
    x: uint256 = {expr}
    return x, self.counter
    """
    c = get_contract(code)
    assert c.foo() == expected


def test_struct_literal_member_in_constructor(get_contract):
    code = """
struct S:
    a: uint256
    b: uint256

counter: public(uint256)
X: public(immutable(uint256))

@internal
def bump() -> uint256:
    self.counter += 1
    return self.counter

@deploy
def __init__():
    self.X = S(a=self.bump(), b=self.bump()).a
    """
    c = get_contract(code)
    assert c.X() == 1
    assert c.counter() == 2


def test_struct_literal_member_reverts_in_other_member(get_contract, tx_failed):
    code = """
struct S:
    a: uint256
    b: uint256

@external
def foo(x: uint256) -> uint256:
    return S(a=1, b=10 // x).a
    """
    c = get_contract(code)
    assert c.foo(2) == 1
    with tx_failed():
        c.foo(0)


def test_struct_constant_member(get_contract):
    code = """
struct S:
    a: uint256
    b: DynArray[uint256, 3]

FOO: constant(S) = S(a=3, b=[4, 5])

@external
def foo() -> (uint256, DynArray[uint256, 3]):
    return FOO.a, FOO.b
    """
    c = get_contract(code)
    assert c.foo() == (3, [4, 5])


def test_struct_literal_member_in_list_literal_reads_before_write(get_contract):
    # the other members of the struct literal must read `x` before `x` is
    # overwritten by the assignment
    code = """
struct S:
    a: uint256
    b: uint256

rec: public(uint256)

@internal
def r(v: uint256) -> uint256:
    self.rec = v
    return 0

@external
def foo() -> uint256[2]:
    x: uint256[2] = [1, 1]
    x = [S(a=7, b=0).a, S(a=8, b=self.r(x[0])).a]
    return x
    """
    c = get_contract(code)
    assert c.foo() == [7, 8]
    assert c.rec() == 1
