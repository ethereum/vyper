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
        djmp %t, @fallback, @bucket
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
    }
    """
    ctx = parse_venom(code)
    fn = ctx.functions[IRLabel("main")]
    CFGNormalization(IRAnalysesCache(fn), fn).run_pass()

    djmp = fn.get_basic_block("dispatch").instructions[-1]
    assert djmp.opcode == "djmp"
    djmp_labels = list(djmp.get_label_operands())

    table = [item.data for item in ctx.data_segment[0].data_items]
    assert table == [IRLabel("dispatch_split_fallback"), IRLabel("bucket")]
    assert all(label in djmp_labels for label in table)
