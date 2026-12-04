from vyper import ast as vy_ast
from vyper.semantics.analysis.base import VarAccess
from vyper.semantics.types.function import ContractFunctionT
from vyper.utils import OrderedSet

# not in `local.py`: legacy codegen imports these, and `local.py` imports
# the builtins, which import legacy codegen


def get_expr_writes_with_overrides(node: vy_ast.VyperNode) -> OrderedSet[VarAccess]:
    return _get_expr_accesses_with_overrides(node, "writes")


def get_expr_reads_with_overrides(node: vy_ast.VyperNode) -> OrderedSet[VarAccess]:
    return _get_expr_accesses_with_overrides(node, "reads")


def _get_expr_accesses_with_overrides(node: vy_ast.VyperNode, kind: str) -> OrderedSet[VarAccess]:
    key = f"{kind}_with_overrides"
    if key in node._metadata:
        return node._metadata[key]
    ret: OrderedSet[VarAccess] = OrderedSet()
    # type expressions, e.g. `S` in `S(a=1)`, have no expr info
    if isinstance(node, vy_ast.ExprNode) and node._expr_info is not None:
        ret |= getattr(node._expr_info, f"_{kind}")
    if isinstance(node, vy_ast.Call):
        func_t = node.func._metadata.get("type")
        if isinstance(func_t, ContractFunctionT) and func_t.is_internal:
            # overrides are resolved, and the functions a call can reach
            # analysed, before any function body is analysed
            callee = func_t.get_concrete_override()
            for fn_t in (callee, *callee.reachable_internal_functions):
                for s in getattr(fn_t, f"get_variable_{kind}")():
                    # all calls to a function share its locals: keeping them
                    # would reject e.g. `self.f()[self.f()[0]]`
                    if s.variable.is_state_variable():
                        ret.add(s)
    for c in node._children:
        ret |= _get_expr_accesses_with_overrides(c, kind)
    node._metadata[key] = ret
    return ret
