import pytest

from tests.venom_utils import parse_from_basic_block
from vyper.compiler.settings import OptimizationLevel, VenomOptimizationFlags
from vyper.venom import run_passes_on
from vyper.venom.check_venom import (
    BasicBlockNotTerminated,
    LogArityError,
    OpcodeArityError,
    UnsupportedInstruction,
    VarNotDefined,
    find_semantic_errors,
)


def test_venom_parser():
    code = """
    main:
        %1 = 1
        ret %1
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert len(errors) == 0


def test_venom_parser_not_terminated():
    """
    Test if the venom check finds the unterminated
    basic blocks
    """
    code = """
    bb0:
        %1 = 1
    bb1:
        jmp @bb0
    bb2:
        stop
    bb3:
        sstore 10, 20
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert all(isinstance(err, BasicBlockNotTerminated) for err in errors)
    assert len(errors) == 2
    assert list(e.basicblock.label.name for e in errors) == ["bb0", "bb3"]


def test_venom_parser_nonexistent_var():
    """
    Test use of undefined variable
    """
    code = """
    main:
        ret %1
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert all(isinstance(err, VarNotDefined) for err in errors)
    assert len(errors) == 1
    assert [err.var.name for err in errors] == ["%1"]


def test_venom_parser_nonexistent_var2():
    """
    Test variable is not defined in all input bbs
    """
    code = """
    main:
        %par = source
        %1 = 1
        jnz %par, @br1, @br2
    br1:
        %2 = 2
        jmp @join
    br2:
        %3 = 3
        jmp @join
    join:
        ; %2 and %3 are not defined in all input bbs(!)
        ret %1, %2, %3
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert all(isinstance(err, VarNotDefined) for err in errors)
    assert len(errors) == 2
    assert [err.var.name for err in errors] == ["%3", "%2"]
    assert [err.inst.parent.label.name for err in errors] == ["join", "join"]


def test_venom_parser_nonexistant_var_loop():
    """
    Test detecting usage of variable in loop
    body outside of loop body
    """
    code = """
    main:
        %par = source
        jmp @cond
    cond:
        %iter = phi @main, %par, @loop_body, %iter:1
        %condition = lt %iter, 100
        jnz %condition, @after, @loop_body
    loop_body:
        %var = mload %par
        %iter:1 = add 1, %iter
        jmp @cond
    after:
        sink %condition, %var
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert all(isinstance(err, VarNotDefined) for err in errors)

    assert len(errors) == 1

    assert [err.var.name for err in errors] == ["%var"]
    assert [err.inst.parent.label.name for err in errors] == ["after"]


def test_venom_parser_nonexistant_var_loop_incorrect_phi():
    """
    Test detecting incorrect phi var usage.
    The variable that is taken from main is
    not defined in main
    """
    code = """
    main:
        %par = source
        jmp @cond
    cond:
        ; incorrect phi (var is not main)
        %iter = phi @main, %var, @loop_body, %iter:1
        %condition = lt %iter, 100
        jnz %condition, @after, @loop_body
    loop_body:
        %var = mload %par
        %iter:1 = add 1, %iter
        jmp @cond
    after:
        sink %condition, %var
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert all(isinstance(err, VarNotDefined) for err in errors)

    assert len(errors) == 2

    assert [err.var.name for err in errors] == ["%var", "%var"]
    assert [err.inst.parent.label.name for err in errors] == ["cond", "after"]


def test_venom_parser_unrechable():
    """ """
    code = """
    main:
        %par = source
        jmp @after
    unreachable:
        sink %par
    after:
        sink %par
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert all(isinstance(err, VarNotDefined) for err in errors)

    assert len(errors) == 1

    assert [err.var.name for err in errors] == ["%par"]
    assert [err.inst.parent.label.name for err in errors] == ["unreachable"]


def test_venom_parser_rejects_removed_memtop():
    code = """
    main:
        %ptr = memtop
        stop
    """

    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert len(errors) == 1
    assert isinstance(errors[0], UnsupportedInstruction)


def _log_code(topics: list[str], count: str) -> str:
    # text operand order is `log offset, size, topic0, ..., topic_count`
    operands = ", ".join(["%off", "%sz", *topics, count])
    return f"""
    main:
        %off = source
        %sz = 32
        %t0 = 0xaa
        %t1 = 0xbb
        %t2 = 0xcc
        %t3 = 0xdd
        %t4 = 0xee
        %c = source
        log {operands}
        sink %off, %sz, %t0, %t1, %t2, %t3, %t4, %c
    """


_TOPICS = ["%t0", "%t1", "%t2", "%t3", "%t4"]


@pytest.mark.parametrize("n", range(5))
def test_venom_log_arity_ok(n):
    ctx = parse_from_basic_block(_log_code(_TOPICS[:n], str(n)))
    assert find_semantic_errors(ctx) == []


# GH issue 5402: the assembler trusts the topic count to pick LOG0..LOG4, so
# a count that does not match the topic operands must be rejected
@pytest.mark.parametrize(
    "n_topics,count",
    [
        (1, "2"),  # too few topics (the issue's example)
        (0, "1"),
        (3, "4"),
        (1, "0"),  # too many topics
        (2, "1"),
        (4, "3"),
        (5, "4"),
        (5, "5"),  # count out of range
    ],
)
def test_venom_log_arity_mismatch(n_topics, count):
    ctx = parse_from_basic_block(_log_code(_TOPICS[:n_topics], count))
    errors = find_semantic_errors(ctx)

    assert len(errors) == 1
    assert isinstance(errors[0], LogArityError)


@pytest.mark.parametrize(
    "log_inst",
    [
        "log %off, %sz, %t0, %c",  # non-literal count
        "log",
        "log 0",  # count only, no size/offset
        "log %off, -1",  # negative count (2 operands == -1 + 3)
        "%x = log %off, %sz, 0",  # log has no output
    ],
)
def test_venom_log_malformed(log_inst):
    code = _log_code([], "0").replace("log %off, %sz, 0", log_inst)
    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert len(errors) == 1
    assert isinstance(errors[0], LogArityError)

    # run_passes_on must report the arity error, not crash in memory
    # inspection on a short operand list
    flags = VenomOptimizationFlags(level=OptimizationLevel.default())
    with pytest.raises(ExceptionGroup) as excinfo:
        run_passes_on(ctx, flags)
    errors = excinfo.value.exceptions
    assert len(errors) == 1
    assert isinstance(errors[0], LogArityError)


# memory inspection and later passes read these opcodes' operands at fixed
# positions, so a wrong operand count must be reported rather than crash
@pytest.mark.parametrize(
    "inst",
    [
        "%x = mload",
        "mstore %a",
        "mcopy %a, %a",
        "calldatacopy %a, %a",
        "codecopy %a, %a",
        "returndatacopy %a, %a",
        "extcodecopy %a, %a, %a",
        "%x = call %a, %a, %a, %a, %a, %a",
        "%x = delegatecall %a, %a, %a, %a, %a",
        "%x = staticcall %a, %a, %a, %a, %a",
        "%x = create %a, %a",
        "%x = create2 %a, %a, %a",
        "%x = sha3 %a",
        "return %a",
        "revert %a",
        "%x = iload",
        "istore %a",
        "%x = dload",
        "dloadbytes %a, %a",
        "assert",
        "assert_unreachable",
        "mcopy %a, %a, %a, %a",  # too many operands
        "%x = add %a",  # not a memory op, but crashes alias analysis
        "%x = mstore %a, %a",  # mstore has no output
        "add %a, %a",  # add has one output
    ],
)
def test_venom_opcode_arity_mismatch(inst):
    terminator = "" if inst.split()[0] in ("return", "revert") else "stop"
    code = f"""
    main:
        %a = source
        {inst}
        {terminator}
    """
    ctx = parse_from_basic_block(code)
    errors = find_semantic_errors(ctx)

    assert len(errors) == 1
    assert isinstance(errors[0], OpcodeArityError)

    flags = VenomOptimizationFlags(level=OptimizationLevel.default())
    with pytest.raises(ExceptionGroup) as excinfo:
        run_passes_on(ctx, flags)
    errors = excinfo.value.exceptions
    assert len(errors) == 1
    assert isinstance(errors[0], OpcodeArityError)
