from vyper import ast as vy_ast
from vyper.semantics.types.function import ContractFunctionT, StateMutability


def contains_writeable_call(node: vy_ast.VyperNode) -> bool:
    if _emits_writeable_call(node):
        return True

    functions = set()
    for func_t in _called_internal_functions(node):
        functions.add(func_t)
        functions.update(func_t.reachable_internal_functions)
    return any(_emits_writeable_call(func_t.decl_node) for func_t in functions)


def _called_internal_functions(node: vy_ast.VyperNode) -> set:
    ret = set()
    for call in node.get_descendants(vy_ast.Call, include_self=True):
        func_t = call.func._metadata.get("type")
        if isinstance(func_t, ContractFunctionT) and func_t.is_internal:
            ret.add(func_t.get_concrete_override())
    return ret


def _emits_writeable_call(node: vy_ast.VyperNode) -> bool:
    # Delayed import avoids a cycle through the builtin registry.
    from vyper.builtins.functions import RawCall, Send, _CreateBase

    if node.get_descendants(vy_ast.ExtCall, include_self=True):
        return True

    for call in node.get_descendants(vy_ast.Call, include_self=True):
        func_t = call.func._metadata.get("type")
        if isinstance(func_t, RawCall):
            if func_t.get_mutability_at_call_site(call) > StateMutability.VIEW:
                return True
        elif isinstance(func_t, (Send, _CreateBase)):
            return True
        elif isinstance(func_t, ContractFunctionT) and func_t.is_constructor:
            # a module's `__init__` can write the module's state directly
            return True

    return False
