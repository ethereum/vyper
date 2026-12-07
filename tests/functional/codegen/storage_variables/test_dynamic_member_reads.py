import pytest

TEST_STRING = "venom dynamic length"

DYNAMIC_TYPES = [
    ("DynArray[uint256, 15000]", [1, 2]),
    ("Bytes[480000]", b"ab"),
    ("String[480000]", "ab"),
]

# large enough that copying full storage capacity would exceed the test's
# 30m gas budget, small enough for low-optimization memory expansion
NESTED_TYPES = """
struct Inner:
    values: DynArray[uint256, 5000]
    text: String[160000]

struct Outer:
    inner: Inner
    rows: DynArray[DynArray[uint256, 5000], 2]
    note: Bytes[160000]
"""


def _declare(typ, transient):
    return f"transient({typ})" if transient else typ


def _check_dynamic_read_roundtrip(get_contract, typ, value, transient):
    code = f"""
a: {_declare(typ, transient)}

@external
def roundtrip(x: {typ}) -> {typ}:
    self.a = x
    return self.a

@external
def get() -> {typ}:
    return self.a
    """
    c = get_contract(code)

    empty = value[:0]
    if not transient:
        assert c.get(gas=30_000_000) == empty
    assert c.roundtrip(empty, gas=30_000_000) == empty
    assert c.roundtrip(value, gas=30_000_000) == value
    if not transient:
        assert c.get(gas=30_000_000) == value


@pytest.mark.parametrize("typ,value", DYNAMIC_TYPES)
def test_storage_dynamic_read_uses_runtime_length(get_contract, typ, value):
    _check_dynamic_read_roundtrip(get_contract, typ, value, transient=False)


@pytest.mark.requires_evm_version("cancun")
@pytest.mark.parametrize("typ,value", DYNAMIC_TYPES)
def test_transient_dynamic_read_uses_runtime_length(get_contract, typ, value):
    _check_dynamic_read_roundtrip(get_contract, typ, value, transient=True)


def _check_nested_read_roundtrip(get_contract, transient):
    code = f"""
{NESTED_TYPES}

a: {_declare("Outer", transient)}

@external
def roundtrip(x: Outer) -> Outer:
    self.a = x
    return self.a
    """
    c = get_contract(code)

    empty = (([], ""), [], b"")
    value = (([1, 2], "ab"), [[3], [4, 5]], b"xy")
    assert c.roundtrip(empty, gas=30_000_000) == empty
    assert c.roundtrip(value, gas=30_000_000) == value


def test_storage_nested_dynamic_read_uses_runtime_length(get_contract):
    _check_nested_read_roundtrip(get_contract, transient=False)


@pytest.mark.requires_evm_version("cancun")
def test_transient_nested_dynamic_read_uses_runtime_length(get_contract):
    _check_nested_read_roundtrip(get_contract, transient=True)


def _check_hash_read_uses_runtime_length(get_contract, keccak, transient):
    code = f"""
a: {_declare("String[480000]", transient)}

@external
def hash_roundtrip(x: String[480000]) -> (String[480000], bytes32):
    self.a = x
    return self.a, keccak256(self.a)
    """
    c = get_contract(code)

    assert c.hash_roundtrip(TEST_STRING, gas=30_000_000) == (
        TEST_STRING,
        keccak(TEST_STRING.encode()),
    )


def test_storage_hash_read_uses_runtime_length(get_contract, keccak):
    _check_hash_read_uses_runtime_length(get_contract, keccak, transient=False)


@pytest.mark.requires_evm_version("cancun")
def test_transient_hash_read_uses_runtime_length(get_contract, keccak):
    _check_hash_read_uses_runtime_length(get_contract, keccak, transient=True)


def _check_iteration_read_uses_runtime_length(get_contract, transient):
    code = f"""
a: {_declare("DynArray[String[480000], 2]", transient)}

@external
def total_len(values: DynArray[String[480000], 2]) -> uint256:
    self.a = values
    total: uint256 = 0
    for x: String[480000] in self.a:
        total += len(x)
    return total
    """
    c = get_contract(code)

    assert c.total_len(["ab", "cdef"], gas=30_000_000) == 6


def test_storage_iteration_read_uses_runtime_length(get_contract):
    _check_iteration_read_uses_runtime_length(get_contract, transient=False)


@pytest.mark.requires_evm_version("cancun")
def test_transient_iteration_read_uses_runtime_length(get_contract):
    _check_iteration_read_uses_runtime_length(get_contract, transient=True)
