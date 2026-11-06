import re

import pytest

from vyper import compiler
from vyper.exceptions import (
    ArgumentException,
    StateAccessViolation,
    StructureException,
    SyntaxException,
    TypeMismatch,
    UndeclaredDefinition,
)

fail_list = [
    (
        """
@external
def foo():
    for a[1]: uint256 in range(10):
        pass
    """,
        StructureException,
        "Invalid syntax for loop iterator",
        None,
        "a[1]",
    ),
    (
        """
@external
def bar():
    for i: uint256 in range(1,2,bound=0):
        pass
    """,
        StructureException,
        "Bound must be at least 1",
        None,
        "0",
    ),
    (
        """
@external
def foo():
    x: uint256 = 100
    for _: uint256 in range(10, bound=x):
        pass
    """,
        StructureException,
        "Bound must be a literal integer",
        None,
        "x",
    ),
    (
        """
@external
def foo():
    for _: uint256 in range(10, 20, bound=5):
        pass
    """,
        StructureException,
        "Please remove the `bound=` kwarg when using range with constants",
        None,
        "5",
    ),
    (
        """
@external
def foo():
    for _: uint256 in range(10, 20, bound=0):
        pass
    """,
        StructureException,
        "Bound must be at least 1",
        None,
        "0",
    ),
    (
        """
@external
def bar():
    x:uint256 = 1
    for i: uint256 in range(x,x+1,bound=2,extra=3):
        pass
    """,
        ArgumentException,
        "Invalid keyword argument 'extra'",
        None,
        "extra=3",
    ),
    (
        """
@external
def bar():
    for i: uint256 in range(0):
        pass
    """,
        StructureException,
        "End must be greater than start",
        None,
        "0",
    ),
    (
        """
@external
def bar():
    x:uint256 = 1
    for i: uint256 in range(x):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x",
    ),
    (
        """
@external
def bar():
    x:uint256 = 1
    for i: uint256 in range(0, x):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x",
    ),
    (
        """
@external
def repeat(n: uint256) -> uint256:
    for i: uint256 in range(0, n * 10):
        pass
    return n
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "n * 10",
    ),
    (
        """
@external
def bar():
    x:uint256 = 1
    for i: uint256 in range(0, x + 1):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x + 1",
    ),
    (
        """
@external
def bar():
    for i: uint256 in range(2, 1):
        pass
    """,
        StructureException,
        "End must be greater than start",
        None,
        "1",
    ),
    (
        """
@external
def bar():
    x:uint256 = 1
    for i: uint256 in range(x, x):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x",
    ),
    (
        """
@external
def foo():
    x: int128 = 5
    for i: int128 in range(x, x + 10):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x",
    ),
    (
        """
@external
def repeat(n: uint256) -> uint256:
    for i: uint256 in range(n, 6):
        pass
    return x
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "n",
    ),
    (
        """
@external
def foo(x: int128):
    y: int128 = 7
    for i: int128 in range(x, x + y):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x",
    ),
    (
        """
@external
def bar(x: uint256):
    for i: uint256 in range(3, x):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "x",
    ),
    (
        """
FOO: constant(int128) = 3
BAR: constant(uint256) = 7

@external
def foo():
    for i: uint256 in range(FOO, BAR):
        pass
    """,
        TypeMismatch,
        "Given reference has type int128, expected uint256",
        None,
        "FOO",
    ),
    (
        """
FOO: constant(int128) = -1

@external
def foo():
    for i: int128 in range(10, bound=FOO):
        pass
        """,
        StructureException,
        "Bound must be at least 1",
        None,
        "FOO",
    ),
    (
        """
@external
def foo():
    for i: DynArra[uint256, 3] in [1, 2, 3]:
        pass
    """,
        UndeclaredDefinition,
        "No 'DynArra' in scope",
        "Did you mean 'DynArray'?",
        "DynArra",
    ),
    (
        # test for loop target broken into multiple lines
        """
@external
def foo():
    for i: \\
      \\
        \\
        \\
        \\
        \\
        uint9 in [1,2,3]:
        pass
    """,
        UndeclaredDefinition,
        "No 'uint9' in scope",
        "Did you mean 'uint96', or maybe 'uint8'?",
        "uint9",
    ),
    (
        # test an even more deranged example
        """
@external
def foo():
    for i: \\
        \\
          DynArray[\\
        uint9, 3\\
        ] in [1,2,3]:
        pass
    """,
        UndeclaredDefinition,
        "No 'uint9' in scope",
        "Did you mean 'uint96', or maybe 'uint8'?",
        "uint9",
    ),
    (
        """
@external
def foo():
    for i:decimal in range(1.1, 2.2):
        pass
    """,
        StructureException,
        "Value must be a literal integer, unless a bound is specified",
        None,
        "1.1",
    ),
    (
        """
@external
def foo():
    x:decimal = 1.1
    for i:decimal in range(x, x + 2.0, bound=10.1):
        pass
    """,
        StructureException,
        "Bound must be a literal integer",
        None,
        "10.1",
    ),
    (
        """
interface I:
    def bar() -> uint256: payable

@external
def bar(t: address):
    for i: uint256 in range(extcall I(t).bar(), bound=10):
        pass
    """,
        StateAccessViolation,
        "May not call state modifying function within a range expression or for loop iterator.",
        None,
        "extcall I(t).bar()",
    ),
    (
        """
a: DynArray[uint256, 3]

@internal
def foo() -> uint256:
    return self.a.pop()


@external
def bar():
    for i: uint256 in range(2, self.foo(), bound=5):
        pass
    """,
        StateAccessViolation,
        "May not call state modifying function within a range expression or for loop iterator.",
        None,
        "self.foo()",
    ),
    (
        """
interface I:
    def bar() -> DynArray[uint256, 10]: nonpayable

@external
def bar(t: address):
    for i: uint256 in extcall I(t).bar():
        pass
    """,
        StateAccessViolation,
        "May not call state modifying function within a range expression or for loop iterator.",
        None,
        "extcall I(t).bar()",
    ),
    # Cannot call `pop()` in for range because it modifies state
    (
        """
arr: DynArray[uint256, 10]
@external
def test()-> (DynArray[uint256, 6], DynArray[uint256, 10]):
    b: DynArray[uint256, 6] = []
    self.arr = [1,0]
    for i: uint256 in range(self.arr.pop(), 20, bound=12):
        b.append(i)
    return b, self.arr
    """,
        StateAccessViolation,
        "May not call state modifying function within a range expression or for loop iterator.",
        None,
        "self.arr.pop()",
    ),
    (
        """
arr: DynArray[uint256, 10]
@external
def test()-> (DynArray[uint256, 6], DynArray[uint256, 10]):
    b: DynArray[uint256, 6] = []
    self.arr = [1,0]
    for i: uint256 in range(5, self.arr.pop() + 2, bound=12):
        b.append(i)
    return b, self.arr
    """,
        StateAccessViolation,
        "May not call state modifying function within a range expression or for loop iterator.",
        None,
        "self.arr.pop() + 2",
    ),
    # Cannot call `pop()` in iterator because it modifies state
    (
        """
a: DynArray[uint256, 3]

@external
def foo():
    for i: uint256 in [1, 2, self.a.pop()]:
        pass
    """,
        StateAccessViolation,
        "May not call state modifying function within a range expression or for loop iterator.",
        None,
        "self.a.pop()",
    ),
]

for_code_regex = re.compile(r"for .+ in (.*):", re.DOTALL)
fail_test_names = [
    (
        f"{i:02d}: {for_code_regex.search(code).group(1)}"  # type: ignore[union-attr]
        f" raises {type(err).__name__}"
    )
    for i, (code, err, msg, hint, src) in enumerate(fail_list)
]


@pytest.mark.parametrize(
    "bad_code,error_type,message,hint,source_code", fail_list, ids=fail_test_names
)
def test_range_fail(bad_code, error_type, message, hint, source_code):
    with pytest.raises(error_type) as exc_info:
        compiler.compile_code(bad_code)
    assert message == exc_info.value._message
    assert hint == exc_info.value.hint
    assert source_code == exc_info.value.annotations[0].get_original_node().node_source_code


@pytest.mark.parametrize(
    "code,error_message",
    [
        (
            """
@external
def bar():
    for i: uint256 = 5 in range(0, 1):
        pass
    """,
            "invalid type annotation",
        ),
        (
            """
@external
def bar():
    for i: uint256, j: uint256  in range(0, 1):
        pass
    """,
            "for loop parse error",
        ),
        (
            """
@external
def bar():
    for i: uint256 =  in range(0, 1):
        pass
    """,
            "invalid type annotation",
        ),
        (
            """
@external
def bar():
    # Tuple targets are invalid Vyper syntax, but should raise SyntaxException.
    for i, j in [(1, 2)]:
        pass
    """,
            "invalid for loop syntax: not a name",
        ),
        (
            """
@external
def bar():
    for i: in range(0, 1):
        pass
    """,
            "missing type annotation",
        ),
    ],
)
def test_for_annotation_syntax_exceptions(code, error_message):
    with pytest.raises(SyntaxException, match=error_message):
        compiler.compile_code(code)


valid_list = [
    """
@external
def foo():
    for i: uint256 in range(10):
        pass
    """,
    """
@external
def foo():
    for i: uint256 in range(10, 20):
        pass
    """,
    """
@external
def foo():
    x: int128 = 5
    for i: int128 in range(1, x, bound=4):
        pass
    """,
    """
@external
def foo():
    x: int128 = 4
    for i: int128 in range(x, bound=4):
        pass
    """,
    """
@external
def foo():
    x: int128 = 4
    for i: int128 in range(0, x, bound=4):
        pass
    """,
    """
interface Foo:
    def kick(): nonpayable
foos: Foo[3]
@external
def kick_foos():
    for foo: Foo in self.foos:
        extcall foo.kick()
    """,
]

valid_test_names = [
    f"{i} {for_code_regex.search(code).group(1)}"  # type: ignore[union-attr]
    for i, code in enumerate(valid_list)
]


@pytest.mark.parametrize("good_code", valid_list, ids=valid_test_names)
def test_range_success(good_code):
    assert compiler.compile_code(good_code) is not None
