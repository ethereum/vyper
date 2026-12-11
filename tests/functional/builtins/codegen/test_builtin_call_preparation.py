import pytest
import rlp
from eth_utils import keccak, to_checksum_address

from tests.evm_backends.base_env import ExecutionReverted
from vyper import compile_code
from vyper.compiler.settings import Settings

DATA_VIEW_USES = {
    "keccak256": "x: bytes32 = keccak256(__VIEW__)",
    "sha256": "x: bytes32 = sha256(__VIEW__)",
    "extract32": "x: bytes32 = extract32(__VIEW__, 0)",
    "raw_revert": "raw_revert(__VIEW__)",
    "abi_decode": "x: uint256 = abi_decode(__VIEW__, uint256)",
    "create_from_blueprint": "x: address = create_from_blueprint("
    "a, __VIEW__, raw_args=True, revert_on_failure=False)",
}

CANCUN = pytest.mark.requires_evm_version("cancun")


@pytest.mark.parametrize("view", ["msg.data", "self.code", "a.code"])
@pytest.mark.parametrize("use", DATA_VIEW_USES.values(), ids=DATA_VIEW_USES.keys())
def test_unbounded_data_views_compile(view, use):
    source = f"""
@external
def foo(a: address):
    {use.replace("__VIEW__", view)}
"""
    compile_code(source, output_formats=["bytecode"], settings=Settings(experimental_codegen=True))


def _runtime_opcodes(source):
    output = compile_code(
        source, output_formats=["opcodes_runtime"], settings=Settings(experimental_codegen=True)
    )
    return output["opcodes_runtime"].split()


@CANCUN
def test_abi_encode_keeps_owned_buffer():
    source = """
@external
def foo(x: Bytes[INF]) -> bytes32:
    y: Bytes[INF] = abi_encode(x)
    return keccak256(y)
"""
    # Encoding copies the input once. Binding the fresh output to y can reuse it.
    assert _runtime_opcodes(source).count("MCOPY") == 1


def _runtime_ir_lines(source, evm_version=None):
    settings = Settings(experimental_codegen=True, evm_version=evm_version)
    output = compile_code(source, output_formats=["ir_runtime"], settings=settings)
    return str(output["ir_runtime"]).splitlines()


def _assert_ir_operation_before(lines, earlier, later):
    earlier = earlier.lower()
    later = later.lower()
    earlier_indices = [i for i, line in enumerate(lines) if f" = {earlier}" in line]
    later_indices = [i for i, line in enumerate(lines) if f" = {later}" in line]

    assert earlier_indices, f"missing {earlier}"
    assert later_indices, f"missing {later}"
    message = f"expected every {earlier} before {later}; got {earlier_indices=}, {later_indices=}"
    assert max(earlier_indices) < min(later_indices), message


@pytest.mark.parametrize(
    "declaration, load_opcode",
    [
        ("amount: uint256", "SLOAD"),
        pytest.param("amount: transient(uint256)", "TLOAD", marks=CANCUN),
    ],
)
def test_positional_primitive_is_loaded_before_explicit_gas_kwarg(
    declaration, load_opcode, evm_version
):
    source = f"""
{declaration}

@external
def foo(to: address):
    send(to, self.amount, gas=msg.gas)
"""

    _assert_ir_operation_before(_runtime_ir_lines(source, evm_version), load_opcode, "GAS")


@pytest.mark.parametrize(
    "declaration, load_opcode",
    [
        ("payload: Bytes[32]", "SLOAD"),
        pytest.param("payload: transient(Bytes[32])", "TLOAD", marks=CANCUN),
    ],
)
def test_positional_bytes_are_loaded_before_default_gas(declaration, load_opcode, evm_version):
    source = f"""
{declaration}

@external
def foo(to: address):
    raw_call(to, self.payload)
"""

    _assert_ir_operation_before(_runtime_ir_lines(source, evm_version), load_opcode, "GAS")


@pytest.mark.parametrize(
    "declaration, load_opcode",
    [
        ("initcode: Bytes[32]", "SLOAD"),
        pytest.param("initcode: transient(Bytes[32])", "TLOAD", marks=CANCUN),
    ],
)
def test_positional_initcode_is_loaded_before_gas_sensitive_value(
    declaration, load_opcode, evm_version
):
    source = f"""
{declaration}

@external
def foo() -> address:
    return raw_create(self.initcode, value=msg.gas, revert_on_failure=False)
"""

    _assert_ir_operation_before(_runtime_ir_lines(source, evm_version), load_opcode, "GAS")


@pytest.mark.parametrize(
    "salt, create_opcode", [("", "CREATE"), (", salt=0x" + "00" * 32, "CREATE2")]
)
def test_absent_salt_and_explicit_zero_select_different_create_opcodes(salt, create_opcode):
    source = f"""
@external
def foo() -> address:
    return raw_create(b"x"{salt}, revert_on_failure=False)
"""

    opcodes = _runtime_opcodes(source)
    other_opcode = "CREATE2" if create_opcode == "CREATE" else "CREATE"
    assert create_opcode in opcodes
    assert other_opcode not in opcodes


def test_external_code_source_precedes_slice_bounds(
    get_contract, env, experimental_codegen, request
):
    if not experimental_codegen:
        request.node.add_marker(
            pytest.mark.xfail(
                raises=ExecutionReverted,
                reason="legacy evaluates slice bounds before the code source",
            )
        )
    target = get_contract("""
@external
def foo() -> uint256:
    return 1
""")
    caller = get_contract("""
target: address
order: uint256

@internal
def source() -> address:
    self.order = self.order * 10 + 1
    return self.target

@internal
def start() -> uint256:
    self.order = self.order * 10 + 2
    self.target = empty(address)
    return 0

@external
def foo(a: address) -> (Bytes[1], uint256):
    self.target = a
    self.order = 0
    result: Bytes[1] = slice(self.source().code, self.start(), 1)
    return result, self.order
""")
    assert caller.foo(target.address) == (env.get_code(target.address)[:1], 12)


def test_external_code_created_by_slice_bounds(get_contract, env, experimental_codegen, request):
    if not experimental_codegen:
        request.node.add_marker(
            pytest.mark.xfail(reason="legacy reads the code length after slice bounds")
        )
    caller = get_contract(r"""
@internal
def start() -> uint256:
    # Deploy one byte of runtime code at this contract's next CREATE address.
    created: address = raw_create(b"\x60\x01\x60\x00\x53\x60\x01\x60\x00\xf3")
    return 0

@external
def foo(a: address) -> Bytes[1]:
    return slice(a.code, self.start(), 1)
""")
    target = to_checksum_address(keccak(rlp.encode([bytes.fromhex(caller.address[2:]), 1]))[-20:])
    assert env.get_code(target) == b""
    with pytest.raises(ExecutionReverted):
        caller.foo(target)
