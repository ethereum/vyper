import math

import pytest

from vyper.compiler import compile_code
from vyper.exceptions import InvalidType, OverflowException

VALID_BITS = list(range(8, 257, 8))


@pytest.mark.parametrize("bits", VALID_BITS)
def test_mkstr(get_contract, bits):
    n_digits = math.ceil(bits * math.log(2) / math.log(10))
    code = f"""
@external
def foo(inp: uint{bits}) -> String[{n_digits}]:
    return uint2str(inp)
    """

    c = get_contract(code)
    for i in [1, 2, 2**bits - 1, 0]:
        assert c.foo(i) == str(i), (i, c.foo(i))


# test for buffer overflow
@pytest.mark.parametrize("bits", VALID_BITS)
def test_mkstr_buffer(get_contract, bits):
    n_digits = math.ceil(bits * math.log(2) / math.log(10))
    code = f"""
some_string: String[{n_digits}]
@internal
def _foo(x: uint{bits}):
    self.some_string = uint2str(x)

@external
def foo(x: uint{bits}) -> uint256:
    y: uint256 = 0
    self._foo(x)
    return y
    """
    c = get_contract(code)
    assert c.foo(2**bits - 1) == 0, bits


def test_bignum_throws():
    code = """
@external
def test():
    a: String[78] = uint2str(2**256)
    pass
    """
    with pytest.raises(OverflowException):
        compile_code(code)


def test_int_fails():
    code = """
@external
def test():
    a: String[78] = uint2str(-1)
    pass
    """
    with pytest.raises(InvalidType):
        compile_code(code)


# GH 5461: arguments which legacy codegen does not cache in a variable
# (`calldatasize`, `callvalue`, literals) must still compile
@pytest.mark.parametrize(
    "expr,value,expected",
    [
        ("len(msg.data)", 0, "4"),
        ("msg.value", 0, "0"),
        ("msg.value", 123, "123"),
        ("convert(5, uint256)", 0, "5"),
        ("convert(0, uint256)", 0, "0"),
    ],
)
def test_uint2str_uncached_arg(get_contract, env, expr, value, expected):
    code = f"""
@external
@payable
def foo() -> String[78]:
    return uint2str({expr})
    """
    c = get_contract(code)
    env.set_balance(env.deployer, value)
    assert c.foo(value=value) == expected
