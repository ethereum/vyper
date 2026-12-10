import pytest

from vyper import compile_code
from vyper.exceptions import ImmutableViolation, StateAccessViolation, TypeMismatch

good_list = [
    # basic test
    """
@external
def foo(a: uint256, b: uint256) -> uint256:
    return a if a > b else b
    """,
    """
@external
def foo():
    a: bool = (True if True else True) or True
    """,
    # different locations:
    """
b: uint256

@external
def foo(x: uint256) -> uint256:
    return x if x > self.b else self.b
    """,
    # different kinds of test exprs
    """
@external
def foo(x: uint256, t: bool) -> uint256:
    return x if t else 1
    """,
    """
@external
def foo(x: uint256) -> uint256:
    return x if True else 1
    """,
    """
@external
def foo(x: uint256) -> uint256:
    return x if False else 1
    """,
    # more complex types
    """
@external
def foo(t: bool) -> DynArray[uint256, 1]:
    return [2] if t else [1]
    """,
    # TODO: get this working, depends #3377
    #    """
    # @external
    # def foo(t: bool) -> DynArray[uint256, 1]:
    #    return [] if t else [1]
    #    """,
    """
@external
def foo(t: bool) -> (uint256, uint256):
    a: uint256 = 0
    b: uint256 = 1
    return (a, b) if t else (b, a)
    """,
]


@pytest.mark.parametrize("code", good_list)
def test_ternary_good(code):
    assert compile_code(code) is not None


fail_list = [
    (  # bad test type
        """
@external
def foo() -> uint256:
    return 1 if 1 else 2
    """,
        TypeMismatch,
    ),
    (  # bad test type: constant
        """
TEST: constant(uint256) = 1
@external
def foo() -> uint256:
    return 1 if TEST else 2
    """,
        TypeMismatch,
    ),
    (  # bad test type: variable
        """
TEST: constant(uint256) = 1
@external
def foo(t: uint256) -> uint256:
    return 1 if t else 2
    """,
        TypeMismatch,
    ),
    (  # mismatched body and orelse: literal
        """
@external
def foo() -> uint256:
    return 1 if True else 2.0
    """,
        TypeMismatch,
    ),
    (  # mismatched body and orelse: literal and known type
        """
T: constant(uint256) = 1
@external
def foo() -> uint256:
    return T if True else 2.0
    """,
        TypeMismatch,
    ),
    (  # mismatched body and orelse: both variable
        """
@external
def foo(x: uint256, y: uint8) -> uint256:
    return x if True else y
    """,
        TypeMismatch,
    ),
    (  # mismatched tuple types
        """
@external
def foo(a: uint256, b: uint256, c: uint256) -> (uint256, uint256):
    return (a, b) if True else (a, b, c)
    """,
        TypeMismatch,
    ),
    (  # mismatched tuple types - other direction
        """
@external
def foo(a: uint256, b: uint256, c: uint256) -> (uint256, uint256):
    return (a, b, c) if True else (a, b)
    """,
        TypeMismatch,
    ),
]


@pytest.mark.parametrize("code,exc", fail_list)
def test_functions_call_fail(code, exc):
    with pytest.raises(exc):
        compile_code(code)


def test_ternary_folds_in_constant(get_contract):
    code = """
A: constant(bool) = True
B: constant(bool) = not A
S: constant(String[8]) = "foo" if A else "bar"
T: constant(String[8]) = "foo" if B else "bar"
N: constant(uint256) = 2 if A else 3
L: constant(uint256[N]) = [7, 8]

@external
def foo() -> (String[8], String[8], uint256, uint256):
    return S, T, N, L[N - 1]
    """
    c = get_contract(code)
    assert c.foo() == ("foo", "bar", 2, 8)


fail_constant_list = [
    (  # the branch that is not taken must still be a constant
        """
A: constant(bool) = True
S: constant(uint256) = 1 if A else block.number
    """,
        StateAccessViolation,
    ),
    (  # the test must be a constant
        """
S: constant(uint256) = 1 if block.number > 0 else 2
    """,
        StateAccessViolation,
    ),
    (  # the branch that is not taken must still type check
        """
A: constant(bool) = True
FOO: constant(uint256) = 2 if A else "bar"
    """,
        TypeMismatch,
    ),
    (  # the branch that is not taken must still type check: other direction
        """
A: constant(bool) = False
FOO: constant(uint256) = "bar" if A else 2
    """,
        TypeMismatch,
    ),
]


@pytest.mark.parametrize("code,exc", fail_constant_list)
def test_ternary_in_constant_fail(code, exc):
    with pytest.raises(exc):
        compile_code(code)


# the branch that is not taken must still type check
def test_ternary_in_annotation_fail():
    code = """
A: constant(bool) = True
x: uint256[2 if A else "bad"]
    """
    with pytest.raises(TypeMismatch):
        compile_code(code)


# a loop over a ternary iterates over one of its branches, so neither
# branch may be modified in the loop body (GH 5471)
loop_over_ternary_modified = [
    (
        """
a: uint256[2]

@external
def foo():
    for x: uint256 in (self.a if True else self.a):
        self.a[1] = 1
    """,
        "Cannot modify loop variable `a`",
    ),
    (
        """
a: uint256[2]
b: uint256[2]

@external
def foo(c: bool):
    for x: uint256 in (self.a if c else self.b):
        self.b[0] = 1
    """,
        "Cannot modify loop variable `b`",
    ),
    (
        """
a: DynArray[uint256, 3]
b: DynArray[uint256, 3]
d: DynArray[uint256, 3]

@external
def foo(c: bool, e: bool):
    for x: uint256 in (self.a if c else (self.b if e else self.d)):
        self.d.append(1)
    """,
        "Cannot modify loop variable `d`",
    ),
    (
        """
@external
def foo(c: bool):
    a: uint256[2] = [1, 2]
    b: uint256[2] = [3, 4]
    for x: uint256 in (a if c else b):
        b[0] = 1
    """,
        "Cannot modify loop variable `b`",
    ),
    (
        """
a: uint256[2][2]
b: uint256[2][2]

@external
def foo(c: bool):
    for x: uint256 in (self.a if c else self.b)[0]:
        self.b[0][1] = 1
    """,
        "Cannot modify loop variable `b`",
    ),
    (
        """
struct S:
    arr: uint256[2]
    n: uint256

s: S
t: S

@external
def foo(c: bool):
    for x: uint256 in (self.s if c else self.t).arr:
        self.t.arr[1] = 1
    """,
        "Cannot modify loop variable `t`",
    ),
]


@pytest.mark.parametrize("code,msg", loop_over_ternary_modified)
def test_loop_over_ternary_modified(code, msg):
    with pytest.raises(ImmutableViolation) as e:
        compile_code(code)

    assert e.value.message == msg


def test_loop_over_ternary_not_modified():
    code = """
a: uint256[2]
b: uint256[2]
s: uint256

@external
def foo(c: bool):
    for x: uint256 in (self.a if c else self.b):
        self.s += x
    for x: uint256 in (self.a if c else [1, 2]):
        self.s += x
    """
    compile_code(code)


def test_loop_over_ternary_member_other_member_modified():
    # like `for x in self.s.arr: self.s.n += x`, only the iterated
    # member is protected
    code = """
struct S:
    arr: uint256[2]
    n: uint256

s: S
t: S

@external
def foo(c: bool):
    for x: uint256 in (self.s if c else self.t).arr:
        self.t.n += x
    """
    compile_code(code)
