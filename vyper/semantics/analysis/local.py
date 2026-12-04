# CMC 2024-02-03 TODO: rename me to function.py
from __future__ import annotations

import contextlib
from typing import Optional

from vyper import ast as vy_ast
from vyper.ast.validation import validate_call_args
from vyper.exceptions import (
    CallViolation,
    CompilerPanic,
    ExceptionList,
    FunctionDeclarationException,
    ImmutableViolation,
    InvalidOperation,
    InvalidType,
    IteratorException,
    NonPayableViolation,
    StateAccessViolation,
    StructureException,
    TypeCheckFailure,
    TypeMismatch,
    UnimplementedException,
    VariableDeclarationException,
    VyperException,
)

# TODO consolidate some of these imports
from vyper.semantics.analysis.base import (
    Modifiability,
    ModuleInfo,
    ModuleOwnership,
    VarAccess,
    VarInfo,
)
from vyper.semantics.analysis.common import VyperNodeVisitorBase
from vyper.semantics.analysis.utils import (
    get_common_types,
    get_exact_type_from_node,
    get_expr_info,
    get_possible_types_from_node,
    uses_state,
    validate_expected_type,
)
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.environment import CONSTANT_ENVIRONMENT_VARS
from vyper.semantics.namespace import override_global_namespace
from vyper.semantics.types import (
    TYPE_T,
    VOID_TYPE,
    AddressT,
    BoolT,
    BottomT,
    BytesT,
    DArrayT,
    ErrorT,
    EventT,
    FlagT,
    HashMapT,
    IntegerT,
    SArrayT,
    SelfT,
    StringT,
    StructT,
    TupleT,
    VyperType,
    is_type_t,
    map_void,
)
from vyper.semantics.types.function import (
    ContractFunctionT,
    MemberFunctionT,
    StateMutability,
    is_ellipsis_body,
)
from vyper.semantics.types.infinity import (
    INF,
    WILDCARD,
    Inf,
    LengthUpperBound,
    is_runtime_sizable_return_type,
    is_runtime_sizable_type,
    is_unbounded_sequence_type,
)
from vyper.semantics.types.utils import type_from_annotation
from vyper.utils import OrderedSet


def _modifies_unbounded_member_through_subscript(target: vy_ast.ExprNode) -> bool:
    """Return True if the lvalue `target` writes a struct's INF member of an
    array element.

    The member holds a pointer to its payload. Array elements are written
    only by whole-struct copies, which is what lets an array of such structs
    be copied flat (see `VenomCodegenContext.zero_pointer_cell_capacities`);
    a write through an element's member would break that.
    """
    node: vy_ast.VyperNode = target
    while isinstance(node, (vy_ast.Attribute, vy_ast.Subscript)):
        if isinstance(node, vy_ast.Attribute):
            # an INF-typed attribute of something that is not a struct is a
            # module-level variable, not a struct member
            if isinstance(get_expr_info(node.value).typ, StructT) and is_unbounded_sequence_type(
                get_expr_info(node).typ
            ):
                return _reaches_through_subscript(node.value)
        node = node.value

    return False


def _is_unbounded_element_subscript(node: vy_ast.VyperNode) -> bool:
    """Return True if `node` is `xs[i]` where `xs` is a DynArray of unbounded sequences."""
    if not isinstance(node, vy_ast.Subscript):
        return False
    base_t = get_expr_info(node.value).typ
    return isinstance(base_t, DArrayT) and is_unbounded_sequence_type(base_t.value_type)


def _modifies_unbounded_element_in_place(target: vy_ast.ExprNode) -> bool:
    """Return True if the lvalue `target` writes inside an element of a DynArray
    whose elements are unbounded sequences (`xs[i][j] = v`), as opposed to
    replacing the element (`xs[i] = v`).

    The element is a pointer cell. Replacing it rebinds the cell to a fresh
    payload, so the payloads themselves are never written and arrays of
    unbounded elements can be copied flat and share them; a write inside an
    element would be visible through every such copy.
    """
    if not isinstance(target, (vy_ast.Attribute, vy_ast.Subscript)):
        return False
    return _reaches_unbounded_element(target.value)


def _reaches_unbounded_element(node: vy_ast.VyperNode) -> bool:
    """Return True if `node` is an element of a DynArray of unbounded sequences,
    or anything inside one."""
    while isinstance(node, (vy_ast.Attribute, vy_ast.Subscript)):
        if _is_unbounded_element_subscript(node):
            return True
        node = node.value

    return False


def _reaches_through_subscript(node: vy_ast.VyperNode) -> bool:
    while isinstance(node, (vy_ast.Attribute, vy_ast.Subscript)):
        if isinstance(node, vy_ast.Subscript):
            return True
        node = node.value

    return False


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


def index_writes_base(base: vy_ast.ExprNode, index: vy_ast.ExprNode) -> bool:
    """Return True if evaluating `index` can write a variable read by `base`.

    The check is per variable, not per member: popping `x.a` writes `x`.
    """
    base_reads = {a.variable for a in get_expr_reads_with_overrides(base)}
    index_writes = {a.variable for a in get_expr_writes_with_overrides(index)}
    return not base_reads.isdisjoint(index_writes)


def contains_writeable_call(node: vy_ast.VyperNode, include_unchecked: bool = False) -> bool:
    """
    Whether `node` can reach a call that may change state, including
    through internal calls and the overrides of abstract callees. With
    `include_unchecked`, calls whose state writes semantic analysis
    doesn't see (a module's `__init__`, an `@abstract` function) count too.
    """
    if _emits_writeable_call(node, include_unchecked):
        return True

    functions: OrderedSet[ContractFunctionT] = OrderedSet()
    for call in node.get_descendants(vy_ast.Call, include_self=True):
        func_t = call.func._metadata.get("type")
        if isinstance(func_t, ContractFunctionT) and func_t.is_internal:
            callee = func_t.get_concrete_override()
            functions.add(callee)
            functions.update(callee.reachable_internal_functions)
    return any(_emits_writeable_call(func_t.decl_node, include_unchecked) for func_t in functions)


def _emits_writeable_call(node: vy_ast.VyperNode, include_unchecked: bool) -> bool:
    # Delayed import avoids a cycle through the builtin registry.
    from vyper.builtins.functions import RawCall, Send, _CreateBase

    if node.get_descendants(vy_ast.ExtCall, include_self=True):
        return True

    # TODO: fix modifiability/mutability so that we can use it here
    for call in node.get_descendants(vy_ast.Call, include_self=True):
        func_t = call.func._metadata.get("type")
        if isinstance(func_t, RawCall):
            if func_t.get_mutability_at_call_site(call) > StateMutability.VIEW:
                return True
        elif isinstance(func_t, (Send, _CreateBase)):
            return True
        elif include_unchecked and isinstance(func_t, ContractFunctionT):
            if func_t.is_constructor or func_t.is_abstract:
                return True

    return False


def index_calls_out(base: vy_ast.ExprNode, index: vy_ast.ExprNode) -> bool:
    """Return True if `index` can make a call which may modify a variable
    `base` reads, by reentering.

    Like legacy codegen, only declared variables other than constants
    count, so `C[extcall t.f()]` for a constant `C` compiles, and so does
    `self.g()[extcall t.f()]` for an internal `g` which reads no state
    variable (the environment variable `self` has no declaration).
    """
    return any(
        a.variable.decl_node is not None and a.variable.modifiability != Modifiability.CONSTANT
        for a in get_expr_reads_with_overrides(base)
    ) and contains_writeable_call(index)


def get_referenced_variables(node: vy_ast.VyperNode) -> set:
    """Return variables read while evaluating an expression."""
    if isinstance(node, vy_ast.ExprNode):
        # Ignore reads which were folded away at compile time.
        node = node.reduced()
    ret: set = set()
    if isinstance(node, vy_ast.ExprNode) and node._expr_info is not None:
        ret.update(access.variable for access in node._expr_info._reads)
    for child in node._children:
        ret |= get_referenced_variables(child)
    return ret


def _augassign_target_bases(target: vy_ast.ExprNode) -> set:
    # the target is located before the right-hand side is evaluated; only
    # the variables it is located in can be invalidated by the right-hand side
    return {var for var in get_referenced_variables(target) if not var.typ._is_prim_word}


def augassign_writes_target(target: vy_ast.ExprNode, value: vy_ast.ExprNode) -> bool:
    """Return True if evaluating `value` can write a variable `target` is in."""
    value_writes = {a.variable for a in get_expr_writes_with_overrides(value)}
    return not _augassign_target_bases(target).isdisjoint(value_writes)


def augassign_calls_out(target: vy_ast.ExprNode, value: vy_ast.ExprNode) -> bool:
    """Return True if `value` can make a call which may modify a state
    variable `target` is in, by reentering."""
    return any(
        var.is_state_variable() for var in _augassign_target_bases(target)
    ) and contains_writeable_call(value)


def analyze_functions(vy_module: vy_ast.Module) -> None:
    """Analyzes a vyper ast and validates the function bodies"""
    err_list = ExceptionList()

    for node in vy_module.get_children(vy_ast.FunctionDef):
        _analyze_function_r(node, err_list)

    for node in vy_module.get_children(vy_ast.VariableDecl):
        if not node.is_public:
            continue
        _analyze_function_r(node._expanded_getter, err_list)

    err_list.raise_if_not_empty()


def _analyze_function_r(node: vy_ast.FunctionDef, err_list: ExceptionList):
    func_t = node._metadata["func_type"]

    for call_t in func_t.called_functions:
        if isinstance(call_t, ContractFunctionT):
            assert isinstance(call_t.ast_def, vy_ast.FunctionDef)  # help mypy
            _analyze_function_r(call_t.ast_def, err_list)

    namespace = node.module_node._metadata["namespace"]

    try:
        with override_global_namespace(namespace):
            with namespace.enter_scope():
                analyzer = FunctionAnalyzer(node, namespace)
                analyzer.analyze()
    except VyperException as e:
        err_list.append(e)


# checks all code paths are terminated.
# raises an exception if any nodes are unreachable
def is_terminated(block: list[vy_ast.VyperNode]) -> bool:
    terminated = False

    for node in block:
        if terminated:
            raise StructureException("Unreachable code!", node)

        if node.is_terminus:
            terminated = True

        if isinstance(node, vy_ast.If):
            if node.orelse is not None:
                terminated = is_terminated(node.body) and is_terminated(node.orelse)
            else:
                # call is_terminated for its side effects
                is_terminated(node.body)

        if isinstance(node, vy_ast.For):
            # call is_terminated for its side effects
            is_terminated(node.body)

    return terminated


# helpers
def _validate_address_code(node: vy_ast.Attribute, value_type: VyperType) -> None:
    # Error on `len(<address>.code)`
    if isinstance(value_type, AddressT) and node.attr == "code":
        parent = node.get_ancestor()
        if (
            isinstance(parent, vy_ast.Call)
            and isinstance(parent.func, vy_ast.Name)
            and parent.func.id == "len"
        ):
            base = node.value.node_source_code
            raise StructureException(
                f"`len({base}.code)` is inefficient: use `{base}.codesize` instead", node
            )


def _validate_msg_value_access(node: vy_ast.Attribute) -> None:
    if isinstance(node.value, vy_ast.Name) and node.attr == "value" and node.value.id == "msg":
        raise NonPayableViolation("msg.value is not allowed in non-payable functions", node)


def _validate_pure_access(node: vy_ast.Attribute | vy_ast.Name, typ: VyperType) -> None:
    if isinstance(typ, TYPE_T):
        return

    info = get_expr_info(node)

    env_vars = CONSTANT_ENVIRONMENT_VARS
    # check env variable access like `block.number`
    if isinstance(node, vy_ast.Attribute):
        if node.get("value.id") in env_vars:
            raise StateAccessViolation(
                "not allowed to query environment variables in pure functions"
            )
        # allow type exprs in the value node, e.g. MyFlag.A
        parent_info = get_expr_info(node.value, allow_type_exprs=True)
        if isinstance(parent_info.typ, AddressT) and node.attr in AddressT._builtin_members:
            raise StateAccessViolation("not allowed to query address members in pure functions")

    if (varinfo := info.var_info) is None:
        return
    # self is magic. we only need to check it if it is not the root of an Attribute
    # node. (i.e. it is bare like `self`, not `self.foo`)
    is_naked_self = isinstance(varinfo.typ, SelfT) and not isinstance(
        node.get_ancestor(), vy_ast.Attribute
    )
    if is_naked_self:
        raise StateAccessViolation("not allowed to query `self` in pure functions")

    if varinfo.is_state_variable() or is_naked_self:
        raise StateAccessViolation("not allowed to query state variables in pure functions")


# analyse the variable access for the attribute chain for a node
# e.x. `x` will return `VarAccess(<x>, ())`
# `module.foo` will return `VarAccess(<module.foo>, ())`
# `self.my_struct.x.y` will return `VarAccess(<self.my_struct>, ('x', 'y'))`
def _get_variable_access(node: vy_ast.ExprNode) -> Optional[VarAccess]:
    path: list[str | object] = []
    info = get_expr_info(node)

    while info.var_info is None:
        if not isinstance(node, (vy_ast.Subscript, vy_ast.Attribute)):
            # it's something like a literal
            return None

        if isinstance(node, vy_ast.Subscript):
            # Subscript is an analysis barrier
            # we cannot analyse if `x.y[ix1].z` overlaps with `x.y[ix2].z`.
            path.append(VarAccess.SUBSCRIPT_ACCESS)

        if (attr := info.attr) is not None:
            path.append(attr)

        node = node.value
        info = get_expr_info(node, allow_type_exprs=True)

    path.reverse()

    return VarAccess(info.var_info, tuple(path))


# get the chain of modules, e.g.
# mod1.mod2.x.y -> [ModuleInfo(mod1), ModuleInfo(mod2)]
# CMC 2024-02-12 note that the Attribute/Subscript traversal in this and
# _get_variable_access() are a bit gross and could probably
# be refactored into data on ExprInfo.
def _get_module_chain(node: vy_ast.ExprNode) -> list[ModuleInfo]:
    ret: list[ModuleInfo] = []
    info = get_expr_info(node, allow_type_exprs=True)

    while True:
        if info.module_info is not None:
            ret.append(info.module_info)

        if not isinstance(node, (vy_ast.Subscript, vy_ast.Attribute)):
            break

        node = node.value
        info = get_expr_info(node, allow_type_exprs=True)

    ret.reverse()
    return ret


def check_module_uses(node: vy_ast.ExprNode) -> Optional[ModuleInfo]:
    """
    validate module usage, and that if we use lib1.lib2.<state>, that
    lib1 at least `uses` lib2.

    Returns the left-most module referenced in the expr,
        e.g. `lib1.lib2.foo` should return module info for `lib1`.
    """
    module_infos = _get_module_chain(node)

    if len(module_infos) == 0:
        return None

    for module_info in module_infos:
        if module_info.ownership < ModuleOwnership.USES:
            msg = f"Cannot access `{module_info.alias}` state!\n  note that"
            # CMC 2024-04-12 add UX note about nonreentrant. might be nice
            # in the future to be more specific about exactly which state is
            # used, although that requires threading a bit more context into
            # this function.
            msg += " use of the `@nonreentrant` decorator is also considered"
            msg += " state access"

            hint = f"add `uses: {module_info.alias}` or "
            hint += f"`initializes: {module_info.alias}` as "
            hint += "a top-level statement to your contract"
            raise ImmutableViolation(msg, hint=hint)

    # the leftmost- referenced module
    root_module_info = module_infos[0]
    return root_module_info


def _shorten_call_path(
    node: vy_ast.Attribute, func_t: ContractFunctionT, module_infos: list[ModuleInfo]
) -> str:
    """
    Shortens a call expression (`a.b.foo()`) in case it contains an override (`a.foo()`).
    The call expression is represented by the `node` parameter,
    which resolves to abstract function `func_t`.

    The shortened expression is returned as a `str`, given it should only be used in errors
    to force users to call more concrete methods when they are available.


    Examples:

    ```
    self.foo -overrides-> abstract_m.foo
    call to abstract_m.foo()
    ```
    shortened path is `"self.foo"`, since it is a shorter path leading to an override of
    `abstract_m.foo`


    ```
    a.foo -overrides-> b.foo -overrides-> c.foo
    a -imports-> c
    call to a.c.foo()
    ```

    shortened path is `"a.foo"`, since it is a shorter path leading to an override of `a.c.foo`.


    ```
    self -imports-> abstract_m
    self -imports-> override_m -overrides> abstract_m
    call to abstract_m.foo()
    ```

    shortened path is `"abstract_m.foo`, since it cannot be shortened.
    Note that `override_m.foo` is more concrete, but is not part of the original path
    """

    # Build override chain: [concrete, ..., abstract]
    # Computed as [abstract, ..., concrete].reverse()
    assert isinstance(func_t.ast_def, vy_ast.FunctionDef)
    override_chain = [func_t.ast_def.module_node]
    curr_t = func_t
    while curr_t.is_abstract:
        curr_t = curr_t.overridden_by
        assert isinstance(curr_t.ast_def, vy_ast.FunctionDef)
        override_chain.append(curr_t.ast_def.module_node)
    override_chain.reverse()

    # Find first accessible module (most concrete first)
    for module_node in override_chain:
        module_t = module_node._metadata["type"]

        # Check if self provides override
        if module_node is node.module_node:
            return "self"

        # Check call chain
        path = []
        for mi in module_infos:
            path.append(mi.alias)
            if mi.module_t is module_t:
                return ".".join(path)

    raise CompilerPanic("unreachable")  # pragma: nocover


def check_module_uses_for_abstract(
    node: vy_ast.Attribute, func_t: ContractFunctionT
) -> Optional[ModuleInfo]:
    """
    Validate module usage when calling an abstract method.
    Abstract methods require their module being `uses`-ed.
    """
    module_infos = _get_module_chain(node)

    if len(module_infos) == 0:
        return None

    # Find better accessible override
    best_path = _shorten_call_path(node, func_t, module_infos)
    current_path = ".".join(mi.alias for mi in module_infos)

    # Error if a better path exists
    if best_path != current_path:
        msg = f"Abstract method `{current_path}.{func_t.name}` is overridden by "
        msg += f"`{best_path}.{func_t.name}`, call that instead."
        raise CallViolation(msg, node)

    for module_info in module_infos:
        if module_info.ownership < ModuleOwnership.USES:
            msg = f"Cannot access abstract methods of `{module_info.alias}`"

            hint = f"add `uses: {module_info.alias}` "
            hint += "as a top-level statement to your contract"

            raise StructureException(msg, hint=hint)

    # the leftmost-referenced module
    root_module_info = module_infos[0]
    return root_module_info


class FunctionAnalyzer(VyperNodeVisitorBase[None]):
    scope_name = "function"

    def __init__(self, fn_node: vy_ast.FunctionDef, namespace: dict) -> None:
        self.fn_node = fn_node
        self.namespace = namespace
        self.func: ContractFunctionT = fn_node._metadata["func_type"]
        self.expr_visitor = ExprVisitor(self)

        self.loop_variables: list[VarAccess] = []

    def analyze(self):
        if self.func.analysed:
            return

        # mark seen before analysing, if analysis throws an exception which
        # gets caught, we don't want to analyse again.
        self.func.mark_analysed()

        # allow internal function params to be mutable
        if self.func.is_internal:
            location, modifiability = (DataLocation.MEMORY, Modifiability.MODIFIABLE)
        else:
            location, modifiability = (DataLocation.CALLDATA, Modifiability.RUNTIME_CONSTANT)

        for arg in self.func.arguments:
            self.namespace[arg.name] = VarInfo(
                arg.typ, location=location, modifiability=modifiability, decl_node=arg.ast_source
            )

        if self.func.is_abstract:
            if not is_ellipsis_body(self.fn_node.body):
                func_name = self.func.name

                msg = "Abstract function must have `...` as body"
                msg += " (can be preceded by a doc comment)"

                hint = "To provide a default implementation, define a regular function "
                hint += f"(for example named {func_name}_default) "
                hint += "that override implementations can call."
                raise FunctionDeclarationException(msg, self.fn_node, hint=hint)

        else:
            # Concrete method

            for node in self.fn_node.body:
                self.visit(node)

            # also called for side effect (checking unreachable code)
            _is_terminated = is_terminated(self.fn_node.body)

            if self.func.return_type and not _is_terminated:
                raise FunctionDeclarationException(
                    f"Missing return statement in function '{self.fn_node.name}'", self.fn_node
                )

        # visit default args
        assert self.func.n_keyword_args == len(self.fn_node.args.defaults)
        for kwarg in self.func.keyword_args:
            # Abstract methods are allowed to have `...` as default
            # (Interface methods as well, but they do not get analyzed)
            skip_validation = self.func.is_abstract and isinstance(
                kwarg.default_value, vy_ast.Ellipsis
            )

            if not skip_validation:
                self.expr_visitor.visit(kwarg.default_value, kwarg.typ)

    @contextlib.contextmanager
    def enter_for_loop(self, varaccess: Optional[VarAccess]):
        if varaccess is None:
            yield
            return

        self.loop_variables.append(varaccess)
        try:
            yield
        finally:
            self.loop_variables.pop()

    def visit_AnnAssign(self, node):
        name = node.get("target.id")
        if name is None:
            raise VariableDeclarationException("Invalid assignment", node)

        if not node.value:
            raise VariableDeclarationException(
                "Memory variables must be declared with an initial value", node
            )

        typ = type_from_annotation(node.annotation, DataLocation.MEMORY)
        if not is_runtime_sizable_type(typ):
            raise StructureException(
                "Memory variables cannot contain unbounded sequence types inside aggregate types",
                node.annotation,
            )

        # validate the value before adding it to the namespace
        self.expr_visitor.visit(node.value, typ)

        self.namespace[name] = VarInfo(typ, location=DataLocation.MEMORY, decl_node=node)

        self.expr_visitor.visit(node.target, typ)

    def _validate_revert_reason(self, msg_node: vy_ast.VyperNode) -> None:
        if isinstance(msg_node, vy_ast.Name) and msg_node.id == "UNREACHABLE":
            return

        if isinstance(msg_node, vy_ast.Call):
            call_type = get_exact_type_from_node(msg_node.func, allow_type_exprs=True)
            if is_type_t(call_type, ErrorT):
                self.expr_visitor.visit(msg_node, call_type.typedef)
                self._check_revert_reason_mutability(msg_node)
                self.func.mark_raised_error(call_type.typedef)
                return

        if isinstance(msg_node, vy_ast.Str):
            if not msg_node.value.strip():
                raise StructureException("Reason string cannot be empty", msg_node)
            # fall through to the `String[1024]` length check below, so that an
            # over-long string literal is rejected just like a variable would be

        try:
            validate_expected_type(msg_node, StringT(1024))
        except TypeMismatch as e:
            raise InvalidType("revert reason must fit within String[1024]") from e
        self.expr_visitor.visit(msg_node, get_exact_type_from_node(msg_node))
        self._check_revert_reason_mutability(msg_node)
        # CMC 2023-10-19 nice to have: tag UNREACHABLE nodes with a special type

    def _check_revert_reason_mutability(self, msg_node: vy_ast.VyperNode) -> None:
        "Checks a revert reason does not modify state; codegen evaluates it in a constant context"
        for call_node in msg_node.get_descendants(vy_ast.Call, include_self=True):
            func_type = call_node.func._metadata["type"]
            modifies_state = False
            if isinstance(func_type, ContractFunctionT):
                modifies_state = func_type.is_modifying
            elif isinstance(func_type, MemberFunctionT) and func_type.is_modifying:
                # e.g. `self.x.pop()`. the same call on a memory variable
                # does not touch state, so it stays allowed.
                location = get_expr_info(call_node.func.value).location
                modifies_state = location in (DataLocation.STORAGE, DataLocation.TRANSIENT)

            if modifies_state:
                msg = "May not call state modifying function within a revert reason."
                raise StateAccessViolation(msg, call_node)

    def visit_Assert(self, node):
        if node.msg:
            self._validate_revert_reason(node.msg)

        self.expr_visitor.visit(node.test, BoolT())

    # repeated code for Assign and AugAssign
    def _assign_helper(self, node):
        if isinstance(node.value, vy_ast.Tuple):
            raise StructureException("Right-hand side of assignment cannot be a tuple", node.value)

        # neither codegen pipeline supports unpacking into nested targets,
        # e.g. `a, (b, c) = ...`
        if isinstance(node.target, vy_ast.Tuple):
            for item in node.target.elements:
                if isinstance(item, vy_ast.Tuple):
                    hint = "assign to a tuple-typed variable and unpack it separately"
                    raise StructureException(
                        "Nested tuple assignment targets are not supported", item, hint=hint
                    )

        target = get_expr_info(node.target)

        # check mutability of the function
        self._handle_modification(node.target)

        self.expr_visitor.visit(node.value, target.typ)
        self.expr_visitor.visit(node.target, target.typ)

    def _handle_modification(self, target: vy_ast.ExprNode):
        if isinstance(target, vy_ast.Tuple):
            for item in target.elements:
                self._handle_modification(item)
            return

        # check a modification of `target`. validate the modification is
        # valid, and log the modification in relevant data structures.
        func_t = self.func
        info = get_expr_info(target)

        if isinstance(info.typ, HashMapT):
            raise StructureException(
                "Left-hand side of assignment cannot be a HashMap without a key"
            )

        if (
            info.location in (DataLocation.STORAGE, DataLocation.TRANSIENT)
            and func_t.mutability <= StateMutability.VIEW
        ):
            raise StateAccessViolation(
                f"Cannot modify {info.location} variable in a {func_t.mutability} function"
            )

        if info.location == DataLocation.CALLDATA:
            raise ImmutableViolation("Cannot write to calldata")

        if info.location == DataLocation.CODE:
            if not func_t.is_constructor:
                raise ImmutableViolation("Immutable value can only be mutated in the constructor")

            # handle immutables
            if info.var_info is not None:  # don't handle complex (struct,array) immutables
                # special handling for immutable variables in the ctor
                # TODO: maybe we want to remove this restriction.
                if info.var_info._modification_count != 0:
                    raise ImmutableViolation("Immutable value cannot be modified after assignment")
                info.var_info._modification_count += 1

        if info.location == DataLocation.UNSET:
            raise ImmutableViolation("Read-only expression cannot be mutated.", target)

        if _modifies_unbounded_member_through_subscript(target):
            raise StructureException(
                "Cannot modify an unbounded sequence member through an array element",
                target,
                hint="copy the element to a local, modify it, then store it back",
            )

        if _modifies_unbounded_element_in_place(target):
            raise StructureException(
                "Cannot modify an unbounded element in place",
                target,
                hint="copy the element to a local, modify the local and assign it back",
            )

        var_access = _get_variable_access(target)
        assert var_access is not None

        info._writes.add(var_access)

    def _handle_module_access(self, target: vy_ast.ExprNode):
        root_module_info = check_module_uses(target)

        if root_module_info is not None:
            # log the access
            self.func.mark_used_module(root_module_info)

    def visit_Assign(self, node):
        self._assign_helper(node)

    def visit_AugAssign(self, node):
        self._assign_helper(node)
        node.target._expr_info.typ.validate_numeric_op(node)

        # GHSA-4w26-8p97-f4jp: the target is located before the right-hand
        # side is evaluated, so the right-hand side must not move or shrink it
        if augassign_writes_target(node.target, node.value):
            raise StructureException(
                "Right-hand side writes a variable that the target is in",
                node,
                hint="evaluate the right-hand side into a local variable first",
            )
        if augassign_calls_out(node.target, node.value):
            raise StructureException(
                "Right-hand side makes an external call, which may modify the target",
                node,
                hint="evaluate the right-hand side into a local variable first",
            )

    def visit_Break(self, node):
        for_node = node.get_ancestor(vy_ast.For)
        if for_node is None:
            raise StructureException("`break` must be enclosed in a `for` loop", node)

    def visit_Continue(self, node):
        # TODO: use context/state instead of ast search
        for_node = node.get_ancestor(vy_ast.For)
        if for_node is None:
            raise StructureException("`continue` must be enclosed in a `for` loop", node)

    def visit_Expr(self, node: vy_ast.Expr):
        if isinstance(node.value, vy_ast.Ellipsis):
            raise StructureException(
                "`...` is only allowed in abstract methods "
                "and methods inside interface files (`.vyi`). "
                "Did you mean to mark this function `@abstract` "
                "or to import this module as a `.vyi` file?",
                node,
            )

        # NOTE: standalone staticcalls are banned!
        if not isinstance(node.value, (vy_ast.Call, vy_ast.ExtCall)):
            raise StructureException(
                "Expressions without assignment are disallowed",
                node,
                hint="did you mean to assign the result to a variable?",
            )

        if isinstance(node.value, vy_ast.ExtCall):
            call_node = node.value.value
        else:
            call_node = node.value

        func = call_node.func

        fn_type = get_exact_type_from_node(func, allow_type_exprs=True)

        if is_type_t(fn_type, EventT):
            raise StructureException("To call an event you must use the `log` statement", node)

        if is_type_t(fn_type, ErrorT):
            raise StructureException(
                "To raise a custom error you must use `raise` or `assert`", node
            )

        if is_type_t(fn_type, StructT):
            raise StructureException("Struct creation without assignment is disallowed", node)

        # NOTE: fetch_call_return validates call args.
        return_value = map_void(fn_type.fetch_call_return(call_node))
        if (
            return_value is not VOID_TYPE
            and not isinstance(fn_type, MemberFunctionT)
            and not isinstance(fn_type, ContractFunctionT)
        ):
            raise StructureException(
                f"Function `{fn_type}` cannot be called without assigning the result"
            )
        self.expr_visitor.visit(node.value, return_value)

    def _analyse_range_iter(self, iter_node, target_type):
        # iteration via range()
        if iter_node.get("func.id") != "range":
            # CMC 2025-02-12 I think we can allow this actually
            raise IteratorException("Cannot iterate over the result of a function call", iter_node)
        _validate_range_call(iter_node)

        args = iter_node.args
        kwargs = [s.value for s in iter_node.keywords]
        for arg in (*args, *kwargs):
            self.expr_visitor.visit(arg, target_type)

    def _analyse_list_iter(self, target_node, iter_node, target_type):
        # iteration over a variable or literal list
        iter_val = iter_node.reduced()

        if isinstance(iter_val, vy_ast.List):
            # TODO: This branch only exists because get_exact_type_from_node on e.g. `[1, 2]`
            # raises, once every node has a single type, remove this branch
            len_ = len(iter_val.elements)
            if len_ == 0:
                raise StructureException("For loop must have at least 1 iteration", iter_node)
            # a static array cannot hold unbounded items (see
            # `SArrayT.from_annotation`), a DynArray can. any other item,
            # such as a struct with unbounded members, has a fixed size
            if is_unbounded_sequence_type(target_type):
                iter_type = DArrayT(target_type, len_)
            else:
                iter_type = SArrayT(target_type, len_)
        else:
            try:
                iter_type = get_exact_type_from_node(iter_node)

            except (InvalidType, StructureException):
                raise InvalidType("Not an iterable type", iter_node)

        # CMC 2024-02-09 TODO: use validate_expected_type once we have DArrays
        # with generic length.
        if not isinstance(iter_type, (DArrayT, SArrayT)):
            raise InvalidType("Not an iterable type", iter_node)

        # lint as error: the loop will never run
        if iter_type.count == 0:
            raise StructureException("For loop must have at least 1 iteration", iter_node)

        if not iter_type.value_type.is_subtype_of(target_type):
            # Isn't the expected type the target type ?
            raise TypeMismatch(f"Expected type of {iter_type.value_type}", target_node)

        self.expr_visitor.visit(iter_node, iter_type)

        # get the root varinfo from iter_val in case we need to peer
        # through folded constants
        return _get_variable_access(iter_val)

    # TODO: Implement a more standard "mutability of this expression" method and use it here
    def _check_for_loop_mutability(self, iter_node: vy_ast.VyperNode):
        "Checks the expression X in `for something in X` does not modify state"

        args = None
        if isinstance(iter_node, vy_ast.Call):
            args = iter_node.args
        else:
            iter_val = iter_node.reduced()
            if isinstance(iter_val, vy_ast.List):
                args = iter_val.elements
            else:
                args = [iter_node]

        for arg in args:
            call_nodes = arg.get_descendants(vy_ast.Call, include_self=True)
            for c in call_nodes:
                func_type = c.func._metadata["type"]
                mutating = func_type.is_modifying

                if mutating:
                    msg = "May not call state modifying function within a range expression "
                    msg += "or for loop iterator."
                    raise StateAccessViolation(msg, arg)

    def visit_For(self, node):
        if not isinstance(node.target.target, vy_ast.Name):
            raise StructureException("Invalid syntax for loop iterator", node.target.target)

        target_type = type_from_annotation(node.target.annotation, DataLocation.MEMORY)
        if not is_runtime_sizable_type(target_type):
            raise StructureException(
                "Loop variables cannot contain unbounded sequence types inside aggregate types",
                node.target.annotation,
            )

        iter_var = None
        if isinstance(node.iter, vy_ast.Call):
            self._analyse_range_iter(node.iter, target_type)

            # sanity check the postcondition of analyse_range_iter
            assert isinstance(target_type, IntegerT)
        else:
            # note: using `node.target` here results in bad source location.
            iter_var = self._analyse_list_iter(node.target.target, node.iter, target_type)

        with self.namespace.enter_scope(), self.enter_for_loop(iter_var):
            target_name = node.target.target.id
            # maybe we should introduce a new Modifiability: LOOP_VARIABLE
            self.namespace[target_name] = VarInfo(
                target_type, modifiability=Modifiability.RUNTIME_CONSTANT, decl_node=node.target
            )

            self.expr_visitor.visit(node.target.target, target_type)

            for stmt in node.body:
                self.visit(stmt)

        self._check_for_loop_mutability(node.iter)

    def visit_If(self, node):
        self.expr_visitor.visit(node.test, BoolT())
        with self.namespace.enter_scope():
            for n in node.body:
                self.visit(n)
        with self.namespace.enter_scope():
            for n in node.orelse:
                self.visit(n)

    def visit_Log(self, node):
        # postcondition of Log.validate()
        assert isinstance(node.value, vy_ast.Call)

        f = get_exact_type_from_node(node.value.func, allow_type_exprs=True)
        if is_type_t(f, ErrorT):
            raise StructureException(
                "To raise a custom error you must use `raise` or `assert`", node
            )
        if not is_type_t(f, EventT):
            raise StructureException("Value is not an event", node.value)
        if self.func.mutability <= StateMutability.VIEW:
            raise StructureException(
                f"Cannot emit logs from {self.func.mutability} functions", node
            )
        if f.typedef.is_anonymous:
            raise UnimplementedException("Anonymous events are not currently supported", node)
        t = map_void(f.fetch_call_return(node.value))
        # CMC 2024-02-05 annotate the event type for codegen usage
        # TODO: refactor this
        node._metadata["type"] = f.typedef
        self.func.mark_emitted_event(f.typedef)
        self.expr_visitor.visit(node.value, t)

    def visit_Raise(self, node):
        if node.exc:
            self._validate_revert_reason(node.exc)

    def visit_Return(self, node):
        values = node.value
        if values is None:
            if self.func.return_type:
                raise FunctionDeclarationException("Return statement is missing a value", node)
            return
        elif self.func.return_type is None:
            raise FunctionDeclarationException("Function should not return any values", node)

        if isinstance(values, vy_ast.Tuple):
            values = values.elements
            if not isinstance(self.func.return_type, TupleT):
                raise FunctionDeclarationException("Function only returns a single value", node)
            if self.func.return_type.length != len(values):
                raise FunctionDeclarationException(
                    f"Incorrect number of return values: "
                    f"expected {self.func.return_type.length}, got {len(values)}",
                    node,
                )

        self.expr_visitor.visit(node.value, self.func.return_type)

    def visit_Pass(self, node):
        pass


class ExprVisitor(VyperNodeVisitorBase[None]):
    def __init__(self, function_analyzer: Optional[FunctionAnalyzer] = None):
        self.function_analyzer = function_analyzer

    @property
    def func(self):
        if self.function_analyzer is None:
            return None
        return self.function_analyzer.func

    @property
    def scope_name(self):
        if self.func is not None:
            return "function"
        return "module"

    def _interpolate(
        self, min_t: VyperType, max_t: VyperType, *, pos: Optional[vy_ast.VyperNode] = None
    ) -> VyperType:
        """
        Find the smallest type between `min_t` and `max_t` such that it contains no wildcards

        `pos` is only used for location information in error messages (if present)
        """

        def interpolate_length(min_l: LengthUpperBound, max_l: LengthUpperBound) -> int | Inf:
            if min_l != WILDCARD:
                return min_l
            elif max_l != WILDCARD:
                return max_l
            else:
                return INF

        assert min_t.is_subtype_of(max_t)

        if isinstance(min_t, BottomT):
            return max_t.resolve_wildcard()

        if isinstance(min_t, DArrayT):
            assert isinstance(max_t, DArrayT)
            new_vt = self._interpolate(min_t.value_type, max_t.value_type, pos=pos)

            new_l = interpolate_length(min_t.length, max_t.length)
            DArrayT._validate_element_has_inline_size(new_vt, node=pos)
            return DArrayT(new_vt, new_l)

        if isinstance(min_t, SArrayT):
            assert isinstance(max_t, SArrayT)
            new_vt = self._interpolate(min_t.value_type, max_t.value_type, pos=pos)

            return SArrayT(new_vt, min_t.length)

        if isinstance(min_t, BytesT):
            assert isinstance(max_t, BytesT)

            return BytesT(interpolate_length(min_t.length, max_t.length))

        if isinstance(min_t, StringT):
            assert isinstance(max_t, StringT)

            return StringT(interpolate_length(min_t.length, max_t.length))

        if isinstance(min_t, TupleT):
            assert isinstance(max_t, TupleT)
            return TupleT(
                tuple(
                    self._interpolate(min_mt, max_mt, pos=pos)
                    for min_mt, max_mt in zip(min_t.member_types, max_t.member_types, strict=True)
                )
            )

        return min_t

    def _annotation_type(self, node: vy_ast.VyperNode, typ: VyperType) -> VyperType:
        if not typ.has_wildcard:
            return typ

        # keep the wildcards of list literal and ternary operands, so that
        # `typ` fixes them instead of the first operand
        possible_types = get_possible_types_from_node(node, keep_wildcards=True)

        candidates = [t for t in possible_types if t.is_subtype_of(typ)]
        assert len(candidates) == 1

        ret = self._interpolate(candidates[0], typ, pos=node)

        # postconditions:

        # expression type <: ret
        assert any(t.is_subtype_of(ret) for t in possible_types)

        # ret <: expected type
        assert ret.is_subtype_of(typ)

        # ret is wildcard free
        assert not ret.has_wildcard

        return ret

    def visit(self, node, typ):
        if typ is not VOID_TYPE and not isinstance(typ, TYPE_T):
            validate_expected_type(node, typ)

        # recurse and typecheck in case we are being fed the wrong type for
        # some reason.
        super().visit(node, typ)

        # annotate
        node._metadata["type"] = self._annotation_type(node, typ)

        if not isinstance(typ, TYPE_T):
            info = get_expr_info(node)  # get_expr_info fills in node._expr_info

            # log variable accesses.
            # (note writes will get logged as both read+write)
            var_access = _get_variable_access(node)
            if var_access is not None:
                info._reads.add(var_access)

            if self.function_analyzer:
                for s in self.function_analyzer.loop_variables:
                    for v in info._writes:
                        if not v.contains(s):
                            continue

                        msg = "Cannot modify loop variable"
                        var = s.variable
                        if var.decl_node is not None:
                            if isinstance(var.decl_node, vy_ast.arg):
                                msg += f" `{var.decl_node.arg}`"
                            else:
                                msg += f" `{var.decl_node.target.id}`"
                        raise ImmutableViolation(msg, var.decl_node, node)

                var_accesses = info._writes | info._reads
                if uses_state(var_accesses):
                    self.function_analyzer._handle_module_access(node)

                self.func.mark_variable_writes(info._writes)
                self.func.mark_variable_reads(info._reads)

        # validate and annotate folded value
        if node.has_folded_value:
            folded_node = node.get_folded_value()
            self.visit(folded_node, typ)

    def visit_Attribute(self, node: vy_ast.Attribute, typ: VyperType) -> None:
        # CMC 2023-10-19 TODO generalize this to mutability check on every node.
        # something like,
        # if self.func.mutability < expr_info.mutability:
        #    raise ...

        if self.func and self.func.mutability != StateMutability.PAYABLE:
            _validate_msg_value_access(node)

        if self.func and self.func.mutability == StateMutability.PURE:
            _validate_pure_access(node, typ)

        value_type = get_exact_type_from_node(node.value, allow_type_exprs=True)

        _validate_address_code(node, value_type)

        self.visit(node.value, value_type)

    def visit_BinOp(self, node: vy_ast.BinOp, typ: VyperType) -> None:
        self.visit(node.left, typ)

        rtyp = typ
        if isinstance(node.op, (vy_ast.LShift, vy_ast.RShift)):
            rtyp = get_possible_types_from_node(node.right).pop()

        self.visit(node.right, rtyp)

    def visit_BoolOp(self, node: vy_ast.BoolOp, typ: VyperType) -> None:
        assert typ == BoolT()  # sanity check
        for value in node.values:
            self.visit(value, BoolT())

    def _check_call_mutability(self, call_mutability: StateMutability):
        # note: payable can be called from nonpayable functions
        ok = (
            call_mutability <= self.func.mutability
            or self.func.mutability >= StateMutability.NONPAYABLE
        )
        if not ok:
            msg = f"Cannot call a {call_mutability} function from a {self.func.mutability} function"
            raise StateAccessViolation(msg)

    def visit_ExtCall(self, node, typ):
        return self.visit(node.value, typ)

    def visit_StaticCall(self, node, typ):
        return self.visit(node.value, typ)

    def visit_Call(self, node: vy_ast.Call, typ: VyperType) -> None:
        func_info = get_expr_info(node.func, allow_type_exprs=True)
        func_type = func_info.typ

        # TODO: unify the APIs for different callable types so that
        # we don't need so much branching here.

        if not node.is_plain_call and not isinstance(func_type, ContractFunctionT):
            kind = node.kind_str
            msg = f"cannot use `{kind}` here!"
            hint = f"remove the `{kind}` keyword"
            raise CallViolation(msg, node.parent, hint=hint)

        if isinstance(func_type, ContractFunctionT):
            # function calls
            if func_type.is_external:
                missing_keyword = node.is_plain_call
                is_static = func_type.mutability < StateMutability.NONPAYABLE

                if is_static != node.is_staticcall or missing_keyword:
                    should = "staticcall" if is_static else "extcall"
                    msg = f"Calls to external {func_type.mutability} functions "
                    msg += f"must use the `{should}` keyword."
                    hint = f"try `{should} {node.node_source_code}`"
                    raise CallViolation(msg, hint=hint)

                if func_type.is_fallback:
                    msg = "`__default__` function cannot be called directly."
                    msg += " If you mean to call the default function, use `raw_call`"
                    raise CallViolation(msg)
            else:
                if not node.is_plain_call:
                    kind = node.kind_str
                    msg = f"Calls to internal functions cannot use the `{kind}` keyword."
                    hint = f"remove the `{kind}` keyword"
                    raise CallViolation(msg, node.parent, hint=hint)

            # methods from other contracts should not have their variable accesses added
            # note that this logic will be insufficient if we add a way to
            # internally call external methods
            if func_type.is_internal:
                for s in func_type.get_variable_writes():
                    if s.variable.is_state_variable():
                        func_info._writes.add(s)
                for s in func_type.get_variable_reads():
                    if s.variable.is_state_variable():
                        func_info._reads.add(s)

            if self.function_analyzer:
                self._check_call_mutability(func_type.mutability)

                if func_type.uses_state():
                    self.function_analyzer._handle_module_access(node.func)

                if func_type.is_abstract:
                    # calls to abstract functions always have the form other_module.foo()
                    # or module1.module2. ... .foo()
                    assert isinstance(node.func, vy_ast.Attribute)

                    # calling an abstract function requires we `uses` its module
                    root_module_info = check_module_uses_for_abstract(node.func, func_type)
                    if root_module_info is not None:
                        self.func.mark_used_module(root_module_info)

                    # Note:
                    # We don't look at the override of abstract methods (who live in another module)
                    # and use their body to add `uses` requirements to the abstract module
                    # (We do validate the concrete methods in an abstract module as usual.)

                if func_type.is_deploy and not self.func.is_deploy:
                    raise CallViolation(
                        f"Cannot call an @{func_type.visibility} function from "
                        f"an @{self.func.visibility} function!",
                        node,
                    )

            for arg, arg_typ in zip(node.args, func_type.argument_types):
                self.visit(arg, arg_typ)
                # a wildcard parameter resolves against the argument, so only
                # the inferred type shows whether INF landed inside a tuple or
                # static array; an empty literal gets there without any
                # element being visited
                if not is_runtime_sizable_type(arg._metadata["type"]):
                    raise StructureException(
                        "Function arguments cannot contain unbounded sequence types "
                        "inside aggregate types",
                        arg,
                    )

            if func_type.is_external:
                return_t = func_type.return_type
                if return_t is not None and not is_runtime_sizable_return_type(return_t):
                    raise StructureException(
                        "External call returns cannot contain unbounded sequence types "
                        "inside aggregate types",
                        node,
                    )
                if return_t is not None and return_t.has_wildcard:
                    # a call which returns a value always has an expected type
                    assert typ is not VOID_TYPE
                    # Replace the wildcards by the lengths of the expected type,
                    # which can be wider than the fixed lengths of the return type.
                    # Where the expected type has a wildcard too, the length is INF.
                    return_t = self._interpolate(return_t, typ, pos=node)
                    # unsupported INF shapes from wildcard resolution only exist per call site
                    if not is_runtime_sizable_return_type(return_t):
                        raise StructureException(
                            "Function returns cannot contain unbounded sequence types "
                            "inside aggregate types",
                            node,
                        )
                    # Sanity check
                    assert func_type.return_type is not None
                    assert return_t.is_subtype_of(func_type.return_type)
                # TODO: Instead overwrite the normal type metadata ?
                node._metadata["call_return_type"] = return_t

            for kwarg in node.keywords:
                # We should only see special kwargs
                kwarg_typ = func_type.call_site_kwargs[kwarg.arg].typ
                if kwarg.arg == "default_return_value":
                    # the default stands in for the returned value, so it has
                    # to fit the return type as resolved for this call site
                    kwarg_typ = node._metadata["call_return_type"]
                self.visit(kwarg.value, kwarg_typ)

        elif is_type_t(func_type, EventT):
            # event ctors
            expected_types = func_type.typedef.arguments.values()
            # Handle keyword args if present, otherwise use positional args
            if len(node.keywords) > 0:
                for kwarg, arg_type in zip(node.keywords, expected_types):
                    self.visit(kwarg.value, arg_type)
            else:
                for arg, typ in zip(node.args, expected_types):
                    self.visit(arg, typ)
        elif is_type_t(func_type, StructT):
            # struct ctors
            expected_types = func_type.typedef.members.values()
            for kwarg, arg_type in zip(node.keywords, expected_types):
                self.visit(kwarg.value, arg_type)
        elif isinstance(func_type, MemberFunctionT):
            if func_type.is_modifying and self.function_analyzer is not None:
                # TODO refactor this
                assert isinstance(node.func, vy_ast.Attribute)  # help mypy
                if _reaches_unbounded_element(node.func.value):
                    raise StructureException(
                        "Cannot modify an unbounded element in place",
                        node.func.value,
                        hint="copy the element to a local, modify the local and assign it back",
                    )
                self.function_analyzer._handle_modification(node.func.value)
            for arg, arg_type in zip(node.args, func_type.arg_types, strict=True):
                if func_type.name == "extend":
                    # extend's parameter is `DynArray[..., INF]`; derive a
                    # concrete expected type for the arg. candidates with a
                    # wildcard top-level length specialize against the
                    # destination type (the only concrete length at the call
                    # site). interpolating against the parameter type fills
                    # `Never` holes (empty literals carry no element type,
                    # e.g. `x.extend([[]])`) and element wildcards with the
                    # dst element type while keeping the candidate's own
                    # lengths: the source length is extend's runtime
                    # contract, so an over-capacity source reverts at
                    # runtime instead of failing type checking.
                    assert isinstance(arg_type, DArrayT)  # sanity check
                    assert arg_type.length is INF
                    dst_typ = func_type.underlying_type
                    assert isinstance(dst_typ, DArrayT)  # mypy hint
                    possible_types: list[VyperType] = []
                    for t in get_possible_types_from_node(arg):
                        if isinstance(t, DArrayT) and t.length is WILDCARD:
                            continue
                        if not t.is_subtype_of(arg_type):
                            continue
                        interpolated = self._interpolate(t, arg_type, pos=arg)
                        assert not interpolated.has_wildcard
                        possible_types.append(interpolated)
                    arg_type = next(iter(possible_types), dst_typ)
                self.visit(arg, arg_type)
        else:
            # builtin functions and interfaces
            if self.function_analyzer and hasattr(func_type, "mutability"):
                from vyper.builtins.functions import RawCall

                if isinstance(func_type, RawCall):
                    # as opposed to other functions, raw_call's mutability
                    # depends on its arguments, so we need to determine
                    # it at each call site.
                    mutability = func_type.get_mutability_at_call_site(node)
                else:
                    mutability = func_type.mutability
                self._check_call_mutability(mutability)

            arg_types = func_type.infer_arg_types(node, expected_return_typ=typ)  # type: ignore
            for arg, arg_type in zip(node.args, arg_types):
                self.visit(arg, arg_type)
            kwarg_types = func_type.infer_kwarg_types(node)  # type: ignore
            for kwarg in node.keywords:
                self.visit(kwarg.value, kwarg_types[kwarg.arg])

        self.visit(node.func, func_type)

    def visit_Compare(self, node: vy_ast.Compare, typ: VyperType) -> None:
        if isinstance(node.op, (vy_ast.In, vy_ast.NotIn)):
            # membership in list literal - `x in [a, b, c]`
            # needle: ltyp, haystack: rtyp
            if isinstance(node.right, vy_ast.List):
                ltyp = get_common_types(node.left, *node.right.elements).pop()

                rlen = len(node.right.elements)
                if rlen == 0:
                    always = isinstance(node.op, vy_ast.NotIn)
                    raise InvalidOperation(
                        "Cannot perform membership comparison against an empty list",
                        node.right,
                        hint=f"the result is always `{always}`",
                    )
                rtyp: VyperType = SArrayT(ltyp, rlen)
            else:
                rtyp = get_exact_type_from_node(node.right)
                if isinstance(rtyp, FlagT):
                    # flag membership - `some_flag in other_flag`
                    ltyp = rtyp
                else:
                    # array membership - `x in my_list_variable`
                    assert isinstance(rtyp, (SArrayT, DArrayT))
                    ltyp = rtyp.value_type

            self.visit(node.left, ltyp)
            self.visit(node.right, rtyp)

        else:
            # ex. a < b
            cmp_typ = get_common_types(node.left, node.right).pop()

            self.visit(node.left, cmp_typ)
            self.visit(node.right, cmp_typ)

    def visit_Constant(self, node: vy_ast.Constant, typ: VyperType) -> None:
        pass

    def visit_IfExp(self, node: vy_ast.IfExp, typ: VyperType) -> None:
        self.visit(node.test, BoolT())
        if typ.has_wildcard:
            # type both arms with the resolved type (cf. `_annotation_type`)
            typ = self._annotation_type(node, typ)
        self.visit(node.body, typ)
        self.visit(node.orelse, typ)

    def visit_List(self, node: vy_ast.List, typ: VyperType) -> None:
        if typ.has_wildcard:
            # type the elements with the resolved element type (cf. `_annotation_type`)
            typ = self._annotation_type(node, typ)
        assert isinstance(typ, (SArrayT, DArrayT))
        for element in node.elements:
            self.visit(element, typ.value_type)

    def visit_Name(self, node: vy_ast.Name, typ: VyperType) -> None:
        if self.func and self.func.mutability == StateMutability.PURE:
            _validate_pure_access(node, typ)

    def visit_Subscript(self, node: vy_ast.Subscript, typ: VyperType) -> None:
        if isinstance(typ, TYPE_T):
            # don't recurse; can't annotate AST children of type definition
            return

        if isinstance(node.value, (vy_ast.List, vy_ast.Subscript)):
            possible_base_types = get_possible_types_from_node(node.value)

            for possible_type in possible_base_types:
                if isinstance(possible_type, TupleT):
                    index = node.slice.reduced()
                    assert isinstance(index, vy_ast.Int)  # help mypy
                    value_type = possible_type.member_types[index.value]
                else:
                    assert isinstance(possible_type, (SArrayT, DArrayT, HashMapT))
                    value_type = possible_type.value_type

                if typ.compare_type(value_type):
                    base_type: VyperType = possible_type
                    break
            else:
                # this should have been caught in
                # `get_possible_types_from_node` but wasn't.
                raise TypeCheckFailure(f"Expected {typ} but it is not a possible type", node)

        else:
            base_type = get_exact_type_from_node(node.value)

        if isinstance(base_type, HashMapT):
            index_type = base_type.key_type
        else:
            # Arrays allow most int types as index: Take the least specific
            index_type = get_possible_types_from_node(node.slice).pop()

        self.visit(node.value, base_type)
        self.visit(node.slice, index_type)

        # the value read would depend on whether the base or the index is
        # evaluated first
        if index_writes_base(node.value, node.slice):
            raise StructureException(
                "Index writes a variable that the indexed value reads",
                node,
                hint="evaluate the index into a local variable first",
            )
        # like legacy codegen, leave HashMaps out of this check, so that e.g.
        # `self.balances[extcall token.mint()]` compiles
        if isinstance(base_type, (SArrayT, DArrayT)) and index_calls_out(node.value, node.slice):
            raise StructureException(
                "Index makes an external call, which may modify the indexed array",
                node,
                hint="evaluate the index into a local variable first",
            )

    def visit_Tuple(self, node: vy_ast.Tuple, typ: VyperType) -> None:
        if isinstance(typ, TYPE_T):
            # don't recurse; can't annotate AST children of type definition
            return

        # these guarantees should be provided by validate_expected_type
        assert isinstance(typ, TupleT)
        assert len(node.elements) == len(typ.member_types)

        for item_ast, item_type in zip(node.elements, typ.member_types):
            self.visit(item_ast, item_type)

    def visit_UnaryOp(self, node: vy_ast.UnaryOp, typ: VyperType) -> None:
        self.visit(node.operand, typ)


def _validate_range_call(node: vy_ast.Call):
    """
    Check that the arguments to a range() call are valid.
    :param node: call to range()
    :return: None
    """
    assert node.func.get("id") == "range"
    validate_call_args(node, (1, 2), kwargs=["bound"])
    kwargs = {s.arg: s.value for s in node.keywords or []}
    start, end = (vy_ast.Int(value=0), node.args[0]) if len(node.args) == 1 else node.args
    start, end = [i.reduced() for i in (start, end)]

    if "bound" in kwargs:
        bound = kwargs["bound"].reduced()
        if not isinstance(bound, vy_ast.Int):
            raise StructureException("Bound must be a literal integer", bound)
        if bound.value <= 0:
            raise StructureException("Bound must be at least 1", bound)
        if isinstance(start, vy_ast.Int) and isinstance(end, vy_ast.Int):
            error = "Please remove the `bound=` kwarg when using range with constants"
            raise StructureException(error, bound)
    else:
        error = "Value must be a literal integer, unless a bound is specified"
        if not isinstance(start, vy_ast.Int):
            raise StructureException(error, start)
        if not isinstance(end, vy_ast.Int):
            raise StructureException(error, end)

        if end.value <= start.value:
            raise StructureException("End must be greater than start", end)
