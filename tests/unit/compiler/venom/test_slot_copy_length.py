import pytest

from vyper.codegen_venom.module import generate_venom_runtime
from vyper.compiler.phases import CompilerData
from vyper.compiler.settings import OptimizationLevel, Settings, anchor_settings
from vyper.venom.basicblock import IRLiteral, IRVariable


def _runtime_venom(code: str):
    # the IR straight out of codegen, before any pass. cancun supports
    # transient storage whatever evm version the test run targets
    settings = Settings(
        experimental_codegen=True, optimize=OptimizationLevel.NONE, evm_version="cancun"
    )
    compiler_data = CompilerData(code, settings=settings)
    with anchor_settings(compiler_data.settings):
        return generate_venom_runtime(compiler_data.global_ctx, compiler_data.settings)


@pytest.mark.parametrize(
    "transient,load_op,prefix", [(False, "sload", "s2m"), (True, "tload", "t2m")]
)
def test_dynamic_array_slot_copy_uses_live_length(transient, load_op, prefix):
    typ = "DynArray[uint256[2], 3]"
    declaration = f"transient({typ})" if transient else typ
    code = f"""
a: {declaration}

@external
def get() -> {typ}:
    return self.a
    """
    ctx = _runtime_venom(code)
    instructions = [
        (bb, inst)
        for fn in ctx.functions.values()
        for bb in fn.get_basic_blocks()
        for inst in bb.instructions
    ]

    length_loads = [
        inst
        for _, inst in instructions
        if inst.opcode == load_op
        and len(inst.operands) == 1
        and isinstance(inst.operands[0], IRLiteral)
    ]
    assert len(length_loads) == 1
    length = length_loads[0].output

    # each element is two storage words; copying `length` elements must derive
    # the iteration count from the length load, not the declared bound of 3
    copy_counts = [
        inst
        for _, inst in instructions
        if inst.opcode == "mul"
        and length in inst.operands
        and any(isinstance(op, IRLiteral) and op.value == 2 for op in inst.operands)
    ]
    assert len(copy_counts) == 1
    copy_count = copy_counts[0].output

    cond_insts = [
        inst
        for bb, inst in instructions
        if str(bb.label).endswith(f"_{prefix}_cond") and inst.opcode == "eq"
    ]
    bounds_checks = [inst for inst in cond_insts if copy_count in inst.operands]
    assert len(bounds_checks) == 1
    assert all(not isinstance(op, IRLiteral) for op in bounds_checks[0].operands)

    body_insts = [
        inst
        for bb, inst in instructions
        if str(bb.label).endswith(f"_{prefix}_body") and inst.opcode == load_op
    ]
    assert any(isinstance(inst.operands[0], IRVariable) for inst in body_insts)
