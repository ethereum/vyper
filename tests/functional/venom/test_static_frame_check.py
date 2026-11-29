import re

import pytest

from tests.venom_utils import stack_spilling_inf_source
from vyper.compiler import compile_code
from vyper.compiler.settings import OptimizationLevel, Settings, VenomOptimizationFlags
from vyper.venom import run_passes_on
from vyper.venom.analysis import IRAnalysesCache
from vyper.venom.basicblock import IRLiteral
from vyper.venom.check_venom import (
    EomFrameError,
    InitialFmpBoundError,
    StaticFrameError,
    check_venom_ctx,
    find_calling_convention_errors,
    find_semantic_errors,
)
from vyper.venom.parser import parse_venom
from vyper.venom.passes import SCCP


def _frame_errors(ctx) -> list[StaticFrameError]:
    return [e for e in find_semantic_errors(ctx) if isinstance(e, StaticFrameError)]


def _sum_words_source() -> str:
    # the internal call spills at O1, so the stack spiller places its slots
    # at the largest `eom`
    params = ", ".join(f"a{i}: uint256" for i in range(16))
    args = ", ".join(f"a{i}" for i in range(16))
    total = " + ".join(f"a{i}" for i in range(16))
    return f"""
@internal
def sum_words({params}) -> uint256:
    return {total}

@external
def foo({params}) -> uint256:
    return self.sum_words({args})
    """


def _lowered(source: str, level: OptimizationLevel) -> str:
    settings = Settings(experimental_codegen=True, optimize=level)
    return str(compile_code(source, output_formats=["ir_runtime"], settings=settings)["ir_runtime"])


@pytest.mark.parametrize(
    "level", [OptimizationLevel.O1, OptimizationLevel.O2, OptimizationLevel.CODESIZE]
)
@pytest.mark.parametrize("source", [_sum_words_source(), stack_spilling_inf_source()])
def test_round_tripped_frame_accepted(source, level):
    # the frame bounds the pipeline itself prints must pass the check
    lowered = _lowered(source, level)
    assert "eom=" in lowered
    ctx = parse_venom(lowered)
    assert find_semantic_errors(ctx) == []


def test_forged_eom_rejected():
    # issue 5398: the same body with `eom` lowered below its static frame
    # would place spill slots inside the frame
    lowered = _lowered(_sum_words_source(), OptimizationLevel.O1)
    assert "function runtime [fmp_lowered, eom=544]" in lowered

    forged = lowered.replace("eom=544", "eom=1")
    errors = _frame_errors(parse_venom(forged))
    assert len(errors) == 1
    assert isinstance(errors[0], EomFrameError)
    assert errors[0].function.name.value == "runtime"
    assert "accessed up to 544" in str(errors[0])

    # the check is tight: the frame ends exactly at 544
    errors = _frame_errors(parse_venom(lowered.replace("eom=544", "eom=543")))
    assert len(errors) == 1 and isinstance(errors[0], EomFrameError)

    # every function's `eom` is checked
    all_forged = re.sub(r"eom=\d+", "eom=1", lowered)
    errors = _frame_errors(parse_venom(all_forged))
    assert len(errors) == 2
    assert all(isinstance(e, EomFrameError) for e in errors)

    # the pipeline entry point rejects it too, not only check_venom_ctx
    with pytest.raises(ExceptionGroup) as excinfo:
        run_passes_on(parse_venom(forged), VenomOptimizationFlags(level=OptimizationLevel.O1))
    assert any(isinstance(e, EomFrameError) for e in excinfo.value.exceptions)


def test_eom_without_static_accesses_accepted():
    ctx = parse_venom("""
    function main [fmp_lowered, eom=0] {
      main:
        %x = calldataload 0
        sink %x
    }
    """)
    assert find_semantic_errors(ctx) == []


_INITIAL_FMP_SRC = """
function main [fmp_lowered, eom=64] {
  main:
    %z = 0
    %ninety = 99
    mstore %z, %ninety
    %init = initial_fmp BOUND
    %base, %ptr = bump 32, %init
    %seven = 7
    mstore %base, %seven
    %sz = 32
    return %z, %sz
}
"""


@pytest.mark.parametrize("bound", [32, 64, 96])
def test_initial_fmp_bound_accepted(bound):
    ctx = parse_venom(_INITIAL_FMP_SRC.replace("BOUND", str(bound)))
    check_venom_ctx(ctx)


@pytest.mark.parametrize("bound", [0, 31])
def test_initial_fmp_bound_below_frame_rejected(bound):
    # issue 5399: a bound below the static frame lets `bump` hand out
    # memory that aliases the word at 0
    ctx = parse_venom(_INITIAL_FMP_SRC.replace("BOUND", str(bound)))
    with pytest.raises(ExceptionGroup) as excinfo:
        check_venom_ctx(ctx)
    errors = excinfo.value.exceptions
    assert len(errors) == 1
    assert isinstance(errors[0], InitialFmpBoundError)
    assert f"bound {bound} is below static memory accessed up to 32" in str(errors[0])


def test_initial_fmp_bound_ignores_unreachable_accesses():
    # static memory accessed only before the root's block is dead once the
    # root runs, so it does not constrain the bound (as in FmpLoweringPass)
    ctx = parse_venom("""
    function main [fmp_lowered, eom=96] {
      main:
        %a = 64
        %x = calldataload 0
        mstore %a, %x
        jmp @next
      next:
        %init = initial_fmp 0
        %base, %ptr = bump 32, %init
        mstore %base, 7
        return %base, 32
    }
    """)
    assert _frame_errors(ctx) == []


def test_initial_fmp_bound_covers_callee_frame():
    src = """
    function main [fmp_lowered, eom=96] {
      main:
        %init = initial_fmp BOUND
        %base, %ptr = bump 32, %init
        mstore %base, 7
        invoke @f
        return %base, 32
    }

    function f [fmp_lowered, eom=96] {
      main:
        %retpc = retpc_param
        %a = 64
        mstore %a, 1
        ret %retpc
    }
    """
    assert _frame_errors(parse_venom(src.replace("BOUND", "96"))) == []

    errors = _frame_errors(parse_venom(src.replace("BOUND", "64")))
    assert len(errors) == 1
    assert isinstance(errors[0], InitialFmpBoundError)
    assert "accessed up to 96" in str(errors[0])


_STATIC_OP_SRC = """
function main [fmp_lowered, eom=64] {
  main:
    %a = 32
    %s = 32
    %t = 0
    OP
    %init = initial_fmp BOUND
    %base, %ptr = bump 32, %init
    mstore %base, 7
    return %base, %s
}
"""


@pytest.mark.parametrize(
    "op",
    [
        "%v = mload %a",
        "mstore %a, %t",
        "%v = iload %a",
        "istore %t, %a",  # value first
        "calldatacopy %a, %t, %s",
        "mcopy %a, %t, %s",
        "mcopy %t, %a, %s",
        "%h = sha3 %a, %s",
        "log %a, %s, %t, 1",
        "%r = staticcall %t, %t, %t, %t, %a, %s",
        "%r = staticcall %t, %t, %a, %s, %t, %t",
        # derived pointer: O1 does not fold pointer arithmetic after
        # ConcretizeMemLocPass
        "%p = add %t, %a\n    %v = mload %p",
    ],
)
def test_initial_fmp_bound_covers_constant_memory_ops(op):
    # every memory access at a constant offset with a constant size
    # constrains the bound, not only `mload`/`mstore`
    src = _STATIC_OP_SRC.replace("OP", op)
    assert _frame_errors(parse_venom(src.replace("BOUND", "64"))) == []

    errors = _frame_errors(parse_venom(src.replace("BOUND", "32")))
    assert len(errors) == 1
    assert isinstance(errors[0], InitialFmpBoundError)
    assert "accessed up to 64" in str(errors[0])


def test_variable_size_memory_ops_ignored():
    # the check bounds only constant-size accesses; a variable size is not
    # an access it can bound
    src = _STATIC_OP_SRC.replace("OP", "%n = calldataload 0\n    calldatacopy %a, %t, %n")
    assert _frame_errors(parse_venom(src.replace("BOUND", "0"))) == []


def test_unexecutable_memory_ops_ignored():
    # constant propagation can leave a huge literal size in a copy that a
    # reverting bounds check guards (`slice` with a huge length); such an
    # access cannot execute, so it does not constrain the bound
    huge = str(2**256 - 1)
    src = _STATIC_OP_SRC.replace("OP", f"%n = {huge}\n    calldatacopy %a, %t, %n")
    assert _frame_errors(parse_venom(src.replace("BOUND", "0"))) == []


def test_eom_covers_derived_pointer():
    src = """
    function main [fmp_lowered, eom=EOM] {
      main:
        %b = 64
        %p = add %b, 32
        %x = calldataload 0
        mstore %p, %x
        return %p, 32
    }
    """
    assert _frame_errors(parse_venom(src.replace("EOM", "128"))) == []

    errors = _frame_errors(parse_venom(src.replace("EOM", "96")))
    assert len(errors) == 1 and isinstance(errors[0], EomFrameError)
    assert "accessed up to 128" in str(errors[0])


def test_missing_eom_rejected():
    # a lowered function without `eom` is not re-concretized, and
    # ConcretizeMemLocPass records eom=0 for it, so spill slots would start
    # at 0 over the static frame
    lowered = _lowered(_sum_words_source(), OptimizationLevel.O1)
    stripped = re.sub(r", eom=\d+", "", lowered)
    assert "eom=" not in stripped

    errors = _frame_errors(parse_venom(stripped))
    assert len(errors) == 2
    assert all(isinstance(e, EomFrameError) for e in errors)
    assert all("has no `eom`" in str(e) for e in errors)

    with pytest.raises(ExceptionGroup) as excinfo:
        run_passes_on(parse_venom(stripped), VenomOptimizationFlags(level=OptimizationLevel.O1))
    assert any(isinstance(e, EomFrameError) for e in excinfo.value.exceptions)


def test_missing_eom_without_static_accesses_accepted():
    ctx = parse_venom("""
    function main [fmp_lowered] {
      main:
        %x = calldataload 0
        sink %x
    }
    """)
    assert find_semantic_errors(ctx) == []


def _chain_src(length: int, eom: int) -> str:
    # `%p{length}` is 64 + length, reached through alternating assigns and
    # adds of constants
    lines = ["%p0 = 64"]
    for i in range(1, length + 1):
        if i % 2 == 0:
            lines.append(f"%q{i} = assign %p{i - 1}")
            lines.append(f"%p{i} = add %q{i}, 1")
        else:
            lines.append(f"%p{i} = add 1, %p{i - 1}")
    body = "\n    ".join(lines)
    return f"""
    function main [fmp_lowered, eom={eom}] {{
      main:
        {body}
        %x = calldataload 0
        mstore %p{length}, %x
        return %p{length}, 32
    }}
    """


@pytest.mark.parametrize("length", [40, 1200])
def test_eom_covers_long_constant_chain(length):
    # a long acyclic chain of constant producers is still resolved (no
    # depth cap; 1200 links nest past the default recursion limit)
    end = 64 + length + 32
    assert _frame_errors(parse_venom(_chain_src(length, end))) == []

    errors = _frame_errors(parse_venom(_chain_src(length, end - 1)))
    assert len(errors) == 1 and isinstance(errors[0], EomFrameError)
    assert f"accessed up to {end}" in str(errors[0])


def test_constant_cycle_not_resolved():
    # single-definition producers forming a cycle are not a constant: the
    # resolver terminates and does not bound the access
    ctx = parse_venom("""
    function main [fmp_lowered, eom=0] {
      main:
        jmp @loop
      loop:
        %a = add %b, 32
        %b = assign %a
        %x = calldataload 0
        mstore %a, %x
        jmp @loop
    }
    """)
    assert _frame_errors(ctx) == []


_FOLDED_ADDRESS_SRC = """
function main [fmp_lowered, eom=96] {
  main:
    %p = EXPR
    %x = calldataload 0
    mstore %p, %x
    %init = initial_fmp BOUND
    %base, %ptr = bump 32, %init
    mstore %base, 7
    return %base, 32
}
"""


@pytest.mark.parametrize(
    "expr",
    [
        "mul 2, 32",
        "sub 96, 32",  # operand order
        "shl 6, 1",  # shift amount first
        "sdiv -128, -2",  # signed
    ],
)
def test_initial_fmp_bound_covers_sccp_folded_address(expr):
    # the check runs before the pipeline, and SCCP folds `%p` to 64, where
    # `bump` hands out its first allocation for a bound of 64
    src = _FOLDED_ADDRESS_SRC.replace("EXPR", expr)
    ctx = parse_venom(src.replace("BOUND", "64"))
    fn = ctx.entry_function
    SCCP(IRAnalysesCache(fn), fn).run_pass()
    assert fn.entry.instructions[2].operands[1] == IRLiteral(64)

    assert _frame_errors(parse_venom(src.replace("BOUND", "96"))) == []

    errors = _frame_errors(parse_venom(src.replace("BOUND", "64")))
    assert len(errors) == 1
    assert isinstance(errors[0], InitialFmpBoundError)
    assert "accessed up to 96" in str(errors[0])


_PHI_ADDRESS_SRC = """
function main [fmp_lowered, eom=EOM] {
  main:
    %c = calldataload 0
    jnz %c, @a, @b
  a:
    %x = 64
    jmp @join
  b:
    %y = Y
    jmp @join
  join:
    %p = phi @a, %x, @b, %y
    mstore %p, %c
    stop
}
"""


def test_eom_covers_phi_of_equal_constants():
    # SCCP folds a phi whose incoming values are the same constant
    src = _PHI_ADDRESS_SRC.replace("Y", "mul 2, 32")
    assert _frame_errors(parse_venom(src.replace("EOM", "96"))) == []

    errors = _frame_errors(parse_venom(src.replace("EOM", "95")))
    assert len(errors) == 1 and isinstance(errors[0], EomFrameError)
    assert "accessed up to 96" in str(errors[0])


_MULTI_DEF_SRC = """
function main [fmp_lowered, eom=EOM] {
  main:
    %c = calldataload 0
    jnz %c, @a, @b
  a:
    %p = 64
    jmp @join
  b:
    %p = Y
    jmp @join
  join:
    mstore %p, %c
    stop
}
"""


def test_eom_covers_agreeing_definitions():
    # before MakeSSA a variable can have several definitions; MakeSSA
    # joins them in a phi, which SCCP folds when they agree
    src = _MULTI_DEF_SRC.replace("Y", "mul 2, 32")
    assert _frame_errors(parse_venom(src.replace("EOM", "96"))) == []

    errors = _frame_errors(parse_venom(src.replace("EOM", "95")))
    assert len(errors) == 1 and isinstance(errors[0], EomFrameError)
    assert "accessed up to 96" in str(errors[0])


@pytest.mark.parametrize("ofst,op", [(-1, "mstore %p, 1"), (-32, "calldatacopy %p, 0, 64")])
def test_negative_address_wraps(ofst, op):
    # a negative literal is the uint256 `2**256 - n`: the access runs out
    # of gas before touching memory, so it does not bound the frame
    ctx = parse_venom(f"""
    function main [fmp_lowered, eom=0] {{
      main:
        %p = {ofst}
        {op}
        stop
    }}
    """)
    assert _frame_errors(ctx) == []


@pytest.mark.parametrize(
    "expr",
    ["add 64", "addmod 1, 2", "iszero 0, 64", "add 32, 32, 999", "phi 64, 64", "phi @main, 64, 64"],
)
def test_malformed_producer_not_resolved(expr):
    # a producer with the wrong shape is not folded, and the check does not
    # crash on it (`run_passes_on` runs this check without the others)
    ctx = parse_venom(f"""
    function main [fmp_lowered, eom=0] {{
      main:
        %p = {expr}
        mstore %p, 1
        stop
    }}
    """)
    errors = find_calling_convention_errors(ctx)
    assert not any(isinstance(e, StaticFrameError) for e in errors)
