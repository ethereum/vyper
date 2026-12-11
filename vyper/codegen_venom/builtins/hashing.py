"""
Hashing built-in functions.

- keccak256(data) - native EVM SHA3 opcode
- sha256(data) - SHA256 via precompile at address 0x2
"""

from __future__ import annotations

from vyper.codegen_venom.builtins._call import BuiltinCall
from vyper.codegen_venom.constants import SHA256_PRECOMPILE
from vyper.semantics.types import BytesM_T, _BytestringT
from vyper.venom.basicblock import IRLiteral, IROperand, IRVariable


def _prepare_hash_input(call: BuiltinCall) -> tuple[IROperand, IROperand]:
    """Normalize hash input to memory and return (data_ptr, length)."""
    node = call.node
    ctx = call.ctx

    b = ctx.builder
    arg_node = node.args[0]
    arg_t = arg_node._metadata["type"]

    if isinstance(arg_t, _BytestringT):
        arg_vv = call.value(arg_node)
        arg_mem = ctx.ensure_bytestring_in_memory(arg_vv)
        return ctx.bytes_data_ptr(arg_mem), ctx.bytestring_length(arg_mem)

    # Fixed-size word values are hashed from a temporary 32-byte buffer.
    arg_val = call.operand(arg_node)
    buf = ctx.allocate_buffer(32)
    b.mstore(buf._ptr, arg_val)

    if isinstance(arg_t, BytesM_T):
        return buf._ptr, IRLiteral(arg_t.m)
    return buf._ptr, IRLiteral(32)


def lower_keccak256(call: BuiltinCall) -> IROperand:
    """
    keccak256(data) -> bytes32

    Computes Keccak-256 hash using native SHA3 opcode.
    Handles both variable-length bytes/string and fixed bytes32.
    """
    ctx = call.ctx
    b = ctx.builder
    data_ptr, length = _prepare_hash_input(call)
    return b.sha3(data_ptr, length)


def lower_sha256(call: BuiltinCall) -> IROperand:
    """
    sha256(data) -> bytes32

    Computes SHA-256 hash via precompile at address 0x2.
    """
    ctx = call.ctx
    b = ctx.builder
    data_ptr, length = _prepare_hash_input(call)
    assert isinstance(data_ptr, IRVariable)

    # Allocate output buffer (32 bytes for hash result)
    out_buf = ctx.allocate_buffer(32)

    # Call SHA256 precompile: staticcall(gas, 0x2, in_ptr, in_len, out_ptr, 32)
    success = b.staticcall(
        b.gas(), IRLiteral(SHA256_PRECOMPILE), data_ptr, length, out_buf._ptr, IRLiteral(32)
    )

    # Assert success (precompile should always succeed with valid input)
    b.assert_(success)

    return b.mload(out_buf._ptr)


# Export handlers
HANDLERS = {"keccak256": lower_keccak256, "sha256": lower_sha256}
