import random

import pytest

import vyper


@pytest.fixture
def huge_bytestring():
    r = random.Random(b"vyper")

    return bytes([r.getrandbits(8) for _ in range(0x6001)])


def test_contract_size_exceeded(huge_bytestring):
    code = f"""
@external
def a() -> Bytes[24577]:
    q: Bytes[24577] = {huge_bytestring}
    return q
"""
    with pytest.warns(vyper.warnings.ContractSizeLimit):
        vyper.compile_code(code, output_formats=["bytecode_runtime"])


def test_contract_size_exceeded_with_immutables():
    # GH 3923: the deployed code includes the immutables section, which
    # is appended to the runtime bytecode at deploy time.
    elems = ", ".join(str(i) for i in range(766))
    code = f"""
t: public(immutable(uint256[766]))

@external
def info() -> uint256:
    return self.codesize

@deploy
def __init__():
    self.t = [{elems}]
"""
    with pytest.warns(vyper.warnings.ContractSizeLimit):
        vyper.compile_code(code, output_formats=["bytecode_runtime"])
