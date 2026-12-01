import pytest

from vyper.compiler.phases import CompilerData
from vyper.compiler.settings import OptimizationLevel, Settings, anchor_settings
from vyper.exceptions import CompilerPanic
from vyper.venom.analysis import IRAnalysesCache
from vyper.venom.basicblock import IRLabel
from vyper.venom.parser import parse_venom
from vyper.venom.passes import CFGNormalization


def test_split_djmp_edge_updates_jump_table():
    """
    Splitting an edge out of a djmp must also update the djmp's jump
    table in the data segment, so that the table only holds labels the
    djmp lists.
    """
    code = """
    function main {
    main:
        %c = source
        jnz %c, @dispatch, @fallback
    dispatch:
        %t = source
        djmp %t, @fallback, @bucket, @fallback
    bucket:
        %d = source
        jnz %d, @fallback, @match
    match:
        stop
    fallback:
        stop
    }

    data readonly {
        dbsection jumptable:
            db @fallback
            db @bucket
            db @fallback
    }
    """
    ctx = parse_venom(code)
    fn = ctx.functions[IRLabel("main")]
    CFGNormalization(IRAnalysesCache(fn), fn).run_pass()

    djmp = fn.get_basic_block("dispatch").instructions[-1]
    assert djmp.opcode == "djmp"
    djmp_labels = list(djmp.get_label_operands())

    table = [item.data for item in ctx.data_segment[0].data_items]
    split = IRLabel("dispatch_split_fallback")
    assert table == [split, IRLabel("bucket"), split]
    assert all(label in djmp_labels for label in table)


def test_split_edge_of_two_djmps_to_same_block_panics():
    # the tables cannot be told apart, so splitting would point both
    # tables at the split block of one of the djmps
    code = """
    function main {
    main:
        %c = source
        jnz %c, @d1, @d2
    d1:
        %t1 = source
        djmp %t1, @fallback, @b1
    d2:
        %t2 = source
        djmp %t2, @fallback, @b2
    b1:
        stop
    b2:
        stop
    fallback:
        stop
    }

    data readonly {
        dbsection t1:
            db @fallback
            db @b1
        dbsection t2:
            db @fallback
            db @b2
    }
    """
    ctx = parse_venom(code)
    fn = ctx.functions[IRLabel("main")]
    with pytest.raises(CompilerPanic, match="multiple djmps target"):
        CFGNormalization(IRAnalysesCache(fn), fn).run_pass()


def test_sparse_selector_jump_table_matches_djmp():
    # more functions than buckets fill, so the sparse selector has empty
    # buckets, whose table entries go to the fallback block
    fns = "".join(f"""
@external
def fn_{i}(a: uint256) -> uint256:
    return a + {i}
""" for i in range(8))
    code = f"""
x: uint256
{fns}
@external
def __default__():
    for i: uint256 in range(10):
        self.x += i
    """
    settings = Settings(
        experimental_codegen=True, optimize=OptimizationLevel.GAS, evm_version="cancun"
    )
    compiler_data = CompilerData(code, settings=settings)
    with anchor_settings(compiler_data.settings):
        ctx = compiler_data.venom_runtime

    (fn,) = ctx.functions.values()
    djmp_labels = {
        label
        for bb in fn.get_basic_blocks()
        if bb.instructions[-1].opcode == "djmp"
        for label in bb.instructions[-1].get_label_operands()
    }
    (table,) = [s for s in ctx.data_segment if s.label.value == "selector_buckets"]
    table_labels = [item.data for item in table.data_items]
    assert all(label in djmp_labels for label in table_labels)
    # an empty bucket's entry was split away from the fallback block
    assert any("split" in label.value for label in table_labels)
