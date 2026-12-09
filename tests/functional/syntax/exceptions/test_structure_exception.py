import pytest

from vyper import compiler
from vyper.exceptions import InvalidType, StructureException, VyperException

fail_list = [
    """
x[5] = 4
    """,
    """
send(0x1234567890123456789012345678901234567890, 5)
    """,
    """
send(0x1234567890123456789012345678901234567890, 5)
    """,
    """
x: [bar, baz]
    """,
    """
x: [bar(int128), baz(baffle)]
    """,
    """
x: int128
@external
@view(123)
def foo() -> int128:
    pass
    """,
    """
@external
def foo():
    throe
    """,
    """
@external
def foo() -> int128:
    x: address = 0x1234567890123456789012345678901234567890
    return x.balance()
    """,
    """
@external
def foo() -> int128:
    x: address = 0x1234567890123456789012345678901234567890
    return x.codesize()
    """,
    """
struct X:
    int128[5]: int128[7]
    """,
    """
@external
def foo():
    true: int128 = 3
    """,
    """
n: HashMap[uint256, bool][3]
    """,
    """
a: constant(uint256) = 3
n: public(HashMap[uint256, uint256][a])
    """,
    """
a: immutable(uint256)
n: public(HashMap[uint256, bool][a])

@deploy
def __init__():
    self.a = 3
    """,
    """
n: HashMap[uint256, bool][3][3]
    """,
    """
m1: HashMap[uint8, uint8]
m2: HashMap[uint8, uint8]

@deploy
def __init__():
    self.m1 = self.m2
    """,
    """
m1: HashMap[uint8, uint8]

@deploy
def __init__():
    self.m1 = 234
    """,
]


@pytest.mark.parametrize("bad_code", fail_list)
def test_invalid_type_exception(bad_code):
    with pytest.raises((StructureException, InvalidType)):
        compiler.compile_code(bad_code)


del_fail_list = [
    """
x: int128(address)
    """,
    """
x: int128(2 ** 2)
    """,
    """
# invalid interface declaration (pass)
interface Bar:
    def set_lucky(arg1: int128): pass
    """,
    """
interface Bar:
# invalid interface declaration (assignment)
    def set_lucky(arg1: int128):
        arg1 = 1
        arg1 = 3
    """,
]

BYTES_MSG = "Cannot declare Bytes type without a maximum length, e.g. Bytes[5]"

DYNARRAY_MSG = "DynArray must be defined with base type and max length, e.g. DynArray[bool, 5]"

HASHMAP_MSG = (
    "HashMap must be defined with a key type and a value type, e.g. my_hashmap: HashMap[k, v]"
)


@pytest.mark.parametrize(
    "bad_type,expected",
    [
        ("Bytes", BYTES_MSG),
        ("DynArray", DYNARRAY_MSG),
        ("DynArray[uint256]", DYNARRAY_MSG),
        ("DynArray[4]", DYNARRAY_MSG),
        ("DynArray[uint256, 4, 5]", DYNARRAY_MSG),
        ("HashMap", HASHMAP_MSG),
        ("HashMap[uint256]", HASHMAP_MSG),
        ("HashMap[uint256, uint256, uint256]", HASHMAP_MSG),
        ("(uint256, Bytes)", BYTES_MSG),
    ],
)
@pytest.mark.parametrize(
    "wrapper",
    [
        lambda t: t,
        lambda t: f"(uint256, {t})",
        lambda t: f"({t}, uint256)",
        lambda t: f"DynArray[{t}, 42]",
        lambda t: f"HashMap[{t}, uint256]",
        lambda t: f"HashMap[uint256, {t}]",
    ],
)
def test_unparameterized_type_annotation(bad_type, expected, wrapper):
    code = f"x: {wrapper(bad_type)}"
    with pytest.raises(StructureException) as excinfo:
        compiler.compile_code(code)

    assert excinfo.value.message == expected


def test_tuple_mixing_types_and_values():
    code = """
y: constant(uint256) = 4

x: (uint256, y)
    """
    with pytest.raises(StructureException) as excinfo:
        compiler.compile_code(code)
    expected_msg = "Invalid tuple: some of its elements are types, and some are values"
    assert excinfo.value.message == expected_msg


def test_tuple_multiple_type_constructors():
    code = """
x: (Bytes, DynArray)
    """
    with pytest.raises(VyperException) as excinfo:
        compiler.compile_code(code)

    assert type(excinfo.value) is VyperException

    expected = f"""
Compilation failed with the following errors:

StructureException: {DYNARRAY_MSG}

  line 2:11 
       1
  ---> 2 x: (Bytes, DynArray)
  ------------------^
       3


StructureException: {BYTES_MSG}

  line 2:4 
       1
  ---> 2 x: (Bytes, DynArray)
  -----------^
       3
"""[1:]  # noqa: W291

    assert excinfo.value.message == expected
