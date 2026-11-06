import pytest

from vyper.builtins.functions import BUILTIN_FUNCTIONS
from vyper.compiler import compile_code
from vyper.exceptions import InvalidReference, InvalidType, UndeclaredDefinition
from vyper.semantics.environment import CONSTANT_ENVIRONMENT_VARS, MUTABLE_ENVIRONMENT_VARS

fail_list = [
    (
        """
x: bat
    """,
        UndeclaredDefinition,
    ),
    (
        """
x: HashMap[int, int128]
    """,
        UndeclaredDefinition,
    ),
    (
        """
struct A:
    b: B
    """,
        UndeclaredDefinition,
    ),
    (
        """
v: uint256
x: v # bad reference because to refer to `v` it would be `self.v` (also invalid)
    """,
        InvalidReference,
    ),
]


@pytest.mark.parametrize("bad_code,exc", fail_list)
def test_unknown_type_exception(bad_code, exc, get_contract):
    with pytest.raises(exc):
        get_contract(bad_code)


invalid_list = [
    # Must be a literal string.
    """
@external
def mint(_to: address, _value: uint256):
    assert msg.sender == self,msg.sender
    """,
    # Raise reason must be string
    """
@external
def mint(_to: address, _value: uint256):
    raise 1
    """,
    """
x: int128[3.5]
    """,
    # Key of mapping must be a base type
    """
b: HashMap[(int128, decimal), int128]
    """,
    """
x: String <= 33
    """,
    """
x: Bytes <= wei
    """,
    """
x: 5
    """,
    """
v: constant(uint256) = 0
x: v
    """,
    """
v: uint256

def foo():
    x: self.v = 0
    """,
    # environment variables and builtin functions used as types should be invalid
    *[f"x: {name}" for name in CONSTANT_ENVIRONMENT_VARS],
    *[f"x: {name}" for name in MUTABLE_ENVIRONMENT_VARS],
    *[f"x: {name}" for name in BUILTIN_FUNCTIONS],
]


@pytest.mark.parametrize("bad_code", invalid_list)
def test_invalid_type_exception(bad_code, get_contract, assert_compile_failed):
    assert_compile_failed(lambda: get_contract(bad_code), InvalidType)


def test_constant_name_not_a_type_function_param():
    code = """
N: constant(uint256) = 1

@external
def foo(x: N):
    pass
    """
    with pytest.raises(InvalidType, match="is not a type"):
        compile_code(code)


def test_constant_name_not_a_type_return_type():
    code = """
N: constant(uint256) = 1

@external
def foo() -> N:
    pass
    """
    with pytest.raises(InvalidType, match="is not a type"):
        compile_code(code)


def test_constant_name_not_a_type_state_variable():
    code = """
N: constant(uint256) = 1
x: N
    """
    with pytest.raises(InvalidType, match="is not a type"):
        compile_code(code)


def test_constant_name_not_a_type_convert():
    code = """
N: constant(uint256) = 1

@external
def foo():
    y: uint8 = 1
    x: uint256 = convert(y, N)
    """
    with pytest.raises(InvalidType, match="is not a type"):
        compile_code(code)


def test_constant_name_not_a_type_static_array():
    code = """
N: constant(uint8[3]) = [1, 2, 3]
x: N
    """
    with pytest.raises(InvalidType, match="is not a type"):
        compile_code(code)


def test_constant_name_not_a_type_dynamic_array():
    code = """
bar: DynArray[uint8, 3]

@external
def foo():
    x: DynArray[uint8, 3] = empty(self.bar)
    """
    with pytest.raises(InvalidType, match="is not a type"):
        compile_code(code)


def test_parameterized_type_as_subscript():
    # a parameterized type name as a subscript is the same user mistake as any
    # other non-integer subscript, so it gets the same message
    code = """
@external
def foo():
    x: Bytes[String] = b""
    """
    with pytest.raises(InvalidType, match="Subscript must be a literal integer"):
        compile_code(code)
