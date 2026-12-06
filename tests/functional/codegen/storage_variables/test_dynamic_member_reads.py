import pytest


@pytest.mark.parametrize(
    "typ,value",
    [("DynArray[uint256, 15000]", [1, 2]), ("Bytes[480000]", b"ab"), ("String[480000]", "ab")],
)
def test_storage_dynamic_read_uses_runtime_length(get_contract, typ, value):
    code = f"""
a: {typ}

@external
def set(x: {typ}):
    self.a = x

@external
def get() -> {typ}:
    return self.a
    """
    c = get_contract(code)

    empty = value[:0]
    assert c.get(gas=30_000_000) == empty

    c.set(value)
    assert c.get(gas=30_000_000) == value
