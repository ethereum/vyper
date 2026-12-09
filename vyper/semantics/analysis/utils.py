from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, Callable, Iterable, List

from vyper import ast as vy_ast
from vyper.exceptions import (
    CompilerPanic,
    ExceptionList,
    FeatureException,
    InstantiationException,
    InvalidAttribute,
    InvalidLiteral,
    InvalidOperation,
    InvalidReference,
    InvalidType,
    OverflowException,
    StructureException,
    TypeMismatch,
    UndeclaredDefinition,
    UnknownAttribute,
    VyperException,
    ZeroDivisionException,
)
from vyper.semantics.analysis.base import ExprInfo, Modifiability, ModuleInfo, VarAccess, VarInfo
from vyper.semantics.analysis.common import VyperNodeVisitorBase
from vyper.semantics.analysis.levenshtein_utils import get_levenshtein_error_suggestions
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.namespace import get_namespace
from vyper.semantics.types.base import TYPE_T, BottomT, TypeConstructor, VyperType
from vyper.semantics.types.bytestrings import BytesT, StringT

if TYPE_CHECKING:
    from vyper.semantics.types.module import ModuleT

from vyper.compiler.input_bundle import BUILTIN
from vyper.compiler.settings import get_global_settings
from vyper.semantics.types.primitives import AddressT, BoolT, BytesM_T, DecimalT, IntegerT
from vyper.semantics.types.subscriptable import DArrayT, SArrayT, TupleT
from vyper.utils import OrderedSet, int_to_fourbytes, is_checksum_encoded
from vyper.warnings import Deprecation, vyper_warn


def _primitive_types():
    from vyper.semantics import types

    return types.PRIMITIVE_TYPES.values()


def _validate_op(node, types_list, validation_fn_name):
    if not types_list:
        # TODO raise a better error here: say which types.
        raise TypeMismatch(f"Cannot perform {node.op.description} between dislike types", node)

    ret = []
    err_list = []
    for type_ in types_list:
        _validate_fn = getattr(type_, validation_fn_name)
        try:
            _validate_fn(node)
            ret.append(type_)
        except (InvalidOperation, OverflowException) as e:
            err_list.append(e)

    if ret:
        return ret

    raise err_list[0]


def uses_state(var_accesses: Iterable[VarAccess]) -> bool:
    return any(s.variable.is_state_variable() for s in var_accesses)


def _raise_if_type(t: VyperType, node: vy_ast.VyperNode):
    if isinstance(t, TYPE_T):
        raise InvalidReference(f"not a variable or literal: '{t.typedef}'", node)
    if isinstance(t, TypeConstructor):
        raise InvalidReference(f"not a variable or literal: '{t.constructor._id}'", node)


class _TypeSynthesizer(VyperNodeVisitorBase[list[VyperType]]):
    """
    Returns all types an expression can have.

    Do not call directly, instead go through `get_possible_types_from_node`
    (or `get_exact_type_from_node`).
    """

    scope_name = "expression"

    def __init__(self, keep_wildcards: bool = False):
        self.namespace = get_namespace()
        # see `type_supremum`
        self.keep_wildcards = keep_wildcards

    def visit(self, node, allow_type_exprs: bool = False) -> list[VyperType]:

        # this method is a perf hotspot, so we cache the result and
        # try to return it if found.
        k = "possible_types_from_node"
        if self.keep_wildcards:
            k = "possible_types_from_node_keep_wildcards"
        if k not in node._metadata:
            # we don't pass `allow_type_exprs` to the `visit_...` nodes, as they shouldn't handle it
            possible_types = super().visit(node)

            if all(isinstance(t, IntegerT) for t in possible_types):
                # for numeric types, sort according to number of bits descending
                # this ensures literals are cast with the largest possible type
                def fn(t: VyperType):
                    assert isinstance(t, IntegerT)
                    return (t.bits, not t.is_signed)

                possible_types.sort(key=fn, reverse=True)

            node._metadata[k] = possible_types

        ret = node._metadata[k].copy()

        if not allow_type_exprs:
            for t in ret:
                _raise_if_type(t, node)

        return ret

    def visit_Attribute(self, node):
        is_self_reference = node.get("value.id") == "self"

        # variable attribute, e.g. `foo.bar`
        t = get_exact_type_from_node(node.value, allow_type_exprs=True)
        name = node.attr

        def _raise_invalid_reference(name, node):
            raise InvalidReference(
                f"'{name}' is not a storage variable, it should not be prepended with self", node
            )

        try:
            s = t.get_member(name, node)

            if isinstance(s, VyperType):
                # ex. foo.bar(). bar() is a ContractFunctionT
                return [s]

            # general case. s is a VarInfo, e.g. self.foo
            if is_self_reference and s.is_constant:
                _raise_invalid_reference(name, node)
            return [s.typ]

        except UnknownAttribute as e:
            if not is_self_reference:
                raise e from None
            if name in self.namespace:
                _raise_invalid_reference(name, node)

            hint = get_levenshtein_error_suggestions(name, t.members, 0.4)
            raise UndeclaredDefinition(
                f"Storage variable '{name}' has not been declared.", node, hint=hint
            ) from None

    def visit_BinOp(self, node):
        # binary operation: `x + y`
        if isinstance(node.op, (vy_ast.LShift, vy_ast.RShift)):
            # ad-hoc handling for LShift and RShift, since operands
            # can be different types
            types_list = self.visit(node.left)
            # check rhs is unsigned integer
            validate_expected_type(node.right, IntegerT.unsigneds())
        else:
            types_list = get_common_types(node.left, node.right)

        if (
            isinstance(node.op, (vy_ast.Div, vy_ast.FloorDiv, vy_ast.Mod))
            and isinstance(node.right, vy_ast.Num)
            and not node.right.value
        ):
            raise ZeroDivisionException(f"{node.op.description} by zero", node)

        return _validate_op(node, types_list, "validate_numeric_op")

    def visit_BoolOp(self, node):
        # boolean operation: `x and y`
        types_list = get_common_types(*node.values)
        _validate_op(node, types_list, "validate_boolean_op")
        return [BoolT()]

    def visit_Compare(self, node):
        # comparisons, e.g. `x < y`

        # TODO fixme circular import
        from vyper.semantics.types.user import FlagT

        left = self.visit(node.left)
        right = self.visit(node.right)

        if isinstance(node.op, (vy_ast.In, vy_ast.NotIn)):
            # x in y
            if any(isinstance(t, FlagT) for t in left):
                types_list = type_supremum(left, right)
                _validate_op(node, types_list, "validate_comparator")
                return [BoolT()]

            if any(isinstance(i, SArrayT) for i in left):
                raise InvalidOperation(
                    "Left operand in membership comparison cannot be Array type", node.left
                )
            if any(not isinstance(i, (DArrayT, SArrayT)) for i in right):
                raise InvalidOperation(
                    "Right operand must be Array for membership comparison", node.right
                )
            types_list = type_supremum(left, [t.value_type for t in right])
            if not types_list:
                raise TypeMismatch(
                    "Cannot perform membership comparison between dislike types", node
                )
        else:
            types_list = type_supremum(left, right)
            _validate_op(node, types_list, "validate_comparator")
        return [BoolT()]

    def visit_ExtCall(self, node):
        call_node = node.value
        return self.visit(call_node)

    def visit_StaticCall(self, node):
        call_node = node.value
        return self.visit(call_node)

    def visit_Call(self, node):
        # function calls, e.g. `foo()` or `MyStruct()`
        var = get_exact_type_from_node(node.func, allow_type_exprs=True)
        return_value = var.fetch_call_return(node)
        if return_value:
            if isinstance(return_value, list):
                return return_value
            return [return_value]
        raise InvalidType(f"{var} did not return a value", node)

    def visit_Constant(self, node):
        # literal value (integer, string, etc)
        types_list = []
        for t in _primitive_types():
            try:
                # clarity and perf note: will be better to construct a
                # map from node types to valid vyper types
                if not isinstance(node, t._valid_literal):
                    continue

                # special handling for bytestrings since their
                # class objects are in the type map, not the type itself
                # (worth rethinking this design at some point.)
                if t in (BytesT, StringT):
                    t = t.from_literal(node)

                # any more validation which needs to occur
                t.validate_literal(node)
                types_list.append(t)
            except VyperException:
                continue

        if types_list:
            return types_list

        # failed; prepare a good error message
        if isinstance(node, vy_ast.Num):
            raise OverflowException(
                "Numeric literal is outside of allowable range for number types", node
            )

        msg = f"Could not determine type for literal value '{node.value}'"
        hint = None
        # add a hint on address checksum mismatch
        if isinstance(node, vy_ast.Hex) and node.n_bytes == 20:
            assert not is_checksum_encoded(node.value)
            hint = AddressT._checksum_error_msg(node)

        raise InvalidLiteral(msg, node, hint=hint)

    def visit_IfExp(self, node):
        validate_expected_type(node.test, BoolT())

        types_list = self._common_operand_types((node.body, node.orelse))
        if not types_list:
            then_t = self.visit(node.body)
            else_t = self.visit(node.orelse)
            raise TypeMismatch(f"Dislike types: {then_t[0]} and {else_t[0]}", node)

        return types_list

    def visit_List(self, node):
        # literal array

        if len(node.elements) == 0:
            # can't have an empty SArrayT
            return [DArrayT(BottomT(), 0)]

        types_list = self._common_operand_types(node.elements)

        if len(types_list) > 0:
            count = len(node.elements)
            ret = []
            ret.extend([SArrayT(t, count) for t in types_list])
            ret.extend([DArrayT(t, count) for t in types_list])
            return ret
        raise InvalidLiteral("Array contains multiple, incompatible types", node)

    def _common_operand_types(self, operands):
        branches = [self.visit(node) for node in operands]
        common = type_supremum(*branches, keep_wildcards=self.keep_wildcards)
        if common or self.keep_wildcards:
            return common

        # A nested aggregate may already have fixed a wildcard using only
        # its own siblings. Recover those candidates while keeping the
        # concrete bounds that the nested expression must still satisfy.
        alternatives = []
        for node in operands:
            if isinstance(node, (vy_ast.IfExp, vy_ast.List, vy_ast.Tuple)):
                types = get_possible_types_from_node(node, keep_wildcards=True)
                if any(t.has_wildcard for t in types):
                    alternatives.append(types)
        if alternatives:
            return type_supremum(*branches, *alternatives)
        return common

    def visit_Name(self, node):
        # variable name, e.g. `foo`
        name = node.id

        if "self" in self.namespace and getattr(
            self.namespace["self"].typ.members.get(name), "is_immutable", False
        ):
            msg = "immutables should now be accessed through `self`"
            hint = f"use `self.{name}` instead"
            vyper_warn(Deprecation(msg, node, hint=hint))

        if (
            name not in self.namespace
            and "self" in self.namespace
            and name in self.namespace["self"].typ.members
        ):
            raise InvalidReference(f"'{name}'", node, hint=f"did you mean self.{name}?")

        try:
            x = self.namespace[name]

            # x is a type, return a "type of a type"
            if isinstance(x, VyperType):

                # Gate uses of decimal outside of built-ins behind a flag
                if isinstance(x, DecimalT) and node.module_node.source_id != BUILTIN:
                    # is there a better place to put this check?
                    settings = get_global_settings()
                    if settings and not settings.get_enable_decimals():
                        raise FeatureException(
                            "decimals are not allowed unless `--enable-decimals` is set"
                        )

                if isinstance(x, BottomT):
                    raise InvalidType("`Never` is not allowed in user programs.", node)

                return [TYPE_T(x)]

            # x is the class of a type (`Bytes`, `String`, `DynArray`, `HashMap`),
            # return a type constructor
            if isinstance(x, type) and issubclass(x, VyperType):
                return [TypeConstructor(x)]

            # x is a value, return its assigned type
            return [x.typ]

        except VyperException as exc:
            raise exc.with_annotation(node) from None

    def visit_Subscript(self, node):
        # index access, e.g. `foo[1]`
        if isinstance(node.value, (vy_ast.List, vy_ast.Subscript)):
            # no expected type reaches the base (cf. `ExprVisitor.visit_Subscript`),
            # so its wildcards are not kept
            types_list = get_possible_types_from_node(node.value, allow_type_exprs=True)
            ret = []
            for t in types_list:
                t.validate_index_type(node.slice)
                elem_t = t.get_subscripted_type(node)

                # skip duplicates, can happen because of `[x][0]`:
                # `types_list` for `[x]` is `[DArray(T,1), SArray(T, 1)]`
                # and both `DArray(T,1).get_subscripted_type` and `SArray(T,1).get_subscripted_type`
                # will return `T`, leading to a duplicate
                if not any(t2.is_equivalent_to(elem_t) for t2 in ret):
                    ret.append(elem_t)
            return ret

        t = get_exact_type_from_node(node.value, allow_type_exprs=True)
        t.validate_index_type(node.slice)
        return [t.get_subscripted_type(node)]

    def visit_Tuple(self, node):
        types_list = [self._exact_type(i, allow_type_exprs=True) for i in node.elements]

        # validate the list contains no type constructors
        err_list = ExceptionList()
        for t, n in zip(types_list, node.elements):
            if isinstance(t, TypeConstructor):
                err_list.append(StructureException(t.constructor.missing_subscript_msg(), n))
        err_list.raise_if_not_empty()

        are_types = [isinstance(t, TYPE_T) for t in types_list]

        # every element is a type
        if all(are_types):
            # TODO: This doesn't reuse the types, but they are cached, so maybe it's fine ?
            return [TYPE_T(TupleT.from_annotation(node))]

            # Hoist the TYPE_T outside the tuple
            # TODO: This doesn't validate
            # return [TYPE_T(TupleT(tuple(t.typedef for t in types_list)))]

        # some elements are types, and some are values
        elif any(are_types):
            raise StructureException(
                "Invalid tuple: some of its elements are types, and some are values", node
            )

        # all elements are values
        else:
            return [TupleT(types_list)]

    def _exact_type(self, node, allow_type_exprs: bool = False):
        # like `get_exact_type_from_node`, but a member which is not typed
        # yet keeps its wildcards if this synthesizer does
        if not self.keep_wildcards or "type" in node._metadata:
            return get_exact_type_from_node(node, allow_type_exprs=allow_type_exprs)

        types_list = self.visit(node, allow_type_exprs=allow_type_exprs)
        if len(types_list) > 1:
            raise StructureException("Ambiguous type", node)
        return types_list[0]

    def visit_UnaryOp(self, node):
        # unary operation: `-foo`
        types_list = self.visit(node.operand)
        return _validate_op(node, types_list, "validate_numeric_op")


def get_modifiability(node: vy_ast.ExprNode) -> Modifiability:
    """
    Compute the modifiability of an expression without requiring it to
    resolve to a single type.
    """
    if node._expr_info is not None:
        return node._expr_info.modifiability

    # since expressions containing literals often have more than one type, they fail
    # get_expr_info, so recurse into the operands instead of asking for an ExprInfo
    # TODO: Remove this helper once every expression has a single type

    if node.is_literal_value or node.has_folded_value:
        return Modifiability.CONSTANT

    if isinstance(
        node,
        (vy_ast.BinOp, vy_ast.Compare, vy_ast.BoolOp, vy_ast.UnaryOp, vy_ast.List, vy_ast.Tuple),
    ):
        # the expression is only as modifiable as its most modifiable part.
        # note an empty list or tuple is a compile-time constant
        operands = node.get_children(vy_ast.ExprNode)
        return max((get_modifiability(i) for i in operands), default=Modifiability.CONSTANT)

    if isinstance(node, vy_ast.IfExp):
        # TODO: Move this with the above once constant-folding for ternaries is implemented
        return Modifiability.MODIFIABLE

    if isinstance(node, (vy_ast.ExtCall, vy_ast.StaticCall)):
        # an external call can never be constant
        return Modifiability.MODIFIABLE

    if isinstance(node, vy_ast.Call):
        call_type = get_exact_type_from_node(node.func, allow_type_exprs=True)

        if isinstance(call_type, TYPE_T):
            # a constructor call is as modifiable as its most modifiable argument.
            args = (*node.args, *(kw.value for kw in node.keywords))
            return max((get_modifiability(arg) for arg in args), default=Modifiability.CONSTANT)

        # a type is callable if and only if it has _modifiability
        if not hasattr(call_type, "_modifiability"):
            raise StructureException(f"{call_type} is not callable", node)

        # currently we don't need to check the modifiability of the arguments.
        # this is however quite fragile.
        # a better fix would be to do the same check as for TYPE_T above,
        # however this fails because of built-ins taking types as arguments:
        # get_modifiability -> get_expr_info -> get_exact_type_from_node
        # and `get_exact_type_from_node` fails on types like `uint256[3]`, `Bytes`

        return call_type._modifiability  # type: ignore[attr-defined]

    return get_expr_info(node).modifiability


def get_possible_types_from_node(
    node, allow_type_exprs: bool = False, keep_wildcards: bool = False
) -> list[VyperType]:
    """
    Return a list of possible types for the given node.

    Raises if no possible types can be found.

    Arguments
    ---------
    node : VyperNode
        A vyper ast node.
    keep_wildcards : bool
        See `type_supremum`.

    Returns
    -------
    List
        List of one or more VyperType objects.
    """

    return _TypeSynthesizer(keep_wildcards).visit(node, allow_type_exprs=allow_type_exprs)


def get_exact_type_from_node(node: vy_ast.VyperNode, allow_type_exprs: bool = False) -> VyperType:
    """
    Return *the* type of a given node.

    Raises StructureException if a single type cannot be determined.

    Arguments
    ---------
    node : VyperNode
        A vyper ast node.

    Returns
    -------
    VyperType
        The type of `node`
    """

    # Return cached value if available
    typ = node._metadata.get("type")
    if typ is not None:
        if not allow_type_exprs:
            # Cache might have been filled when `allow_type_expr` was `True`
            _raise_if_type(typ, node)
        return typ

    types_list = get_possible_types_from_node(node, allow_type_exprs=allow_type_exprs)

    if len(types_list) > 1:
        raise StructureException("Ambiguous type", node)

    return types_list[0]


def _get_expr_info_helper(node: vy_ast.ExprNode, allow_type_exprs: bool = False) -> ExprInfo:
    t = get_exact_type_from_node(node, allow_type_exprs=allow_type_exprs)

    # if it's a Name, we have varinfo for it
    if isinstance(node, vy_ast.Name):
        info = get_namespace()[node.id]

        if isinstance(info, VarInfo):
            return ExprInfo.from_varinfo(info)

        if isinstance(info, ModuleInfo):
            return ExprInfo.from_moduleinfo(info)

        if isinstance(info, VyperType):
            return ExprInfo(TYPE_T(info), modifiability=Modifiability.CONSTANT)

        if isinstance(info, type) and issubclass(info, VyperType):
            # catch `Bytes`, `String`, `DynArray`, and `HashMap`
            raise InvalidReference(f"not a variable or literal: '{info._id}'", node)

        raise CompilerPanic(f"unreachable! {info}", node)

    if isinstance(node, vy_ast.Attribute):
        # if it's an Attr, we check the parent exprinfo and
        # propagate the parent exprinfo members down into the new expr
        # note: Attribute(expr value, identifier attr)

        # allow the value node to be a type expr (e.g., MyFlag.A)
        info = get_expr_info(node.value, allow_type_exprs=True)
        attr = node.attr

        t = info.typ.get_member(attr, node)

        # it's a top-level variable
        if isinstance(t, VarInfo):
            return ExprInfo.from_varinfo(t, attr=attr)

        if isinstance(t, ModuleInfo):
            return ExprInfo.from_moduleinfo(t, attr=attr)

        if info.typ._builtin_members and attr in info.typ._builtin_members:
            # built-in members are special in that they are not assignable

            if attr in info.typ._view_builtin_members:
                # a view member displays the same data as the value it is
                # reached through, so it is exactly as modifiable:
                # foo: constant(Foo) = Foo(<addr>)
                # x: constant(address) = foo.address
                modifiability = info.modifiability
            else:
                # a non-view member fetches runtime information, it cannot be CONSTANT
                modifiability = max(info.modifiability, Modifiability.RUNTIME_CONSTANT)

            return ExprInfo(t, attr=attr, location=DataLocation.UNSET, modifiability=modifiability)

        if getattr(t, "_is_callable", False):
            # function members can only be called, never assigned to
            return ExprInfo(
                t, attr=attr, location=DataLocation.UNSET, modifiability=Modifiability.MODIFIABLE
            )

        return info.copy_with_type(t, attr=attr)

    # If it's a Subscript, propagate the subscriptable varinfo
    if isinstance(node, vy_ast.Subscript):
        info = get_expr_info(node.value, allow_type_exprs=True)

        # the expression is only as modifiable as its most modifiable
        # part. e.g. `a[block.number]` is not a compile-time constant,
        # even when `a` is.
        modifiability = max(info.modifiability, get_modifiability(node.slice))
        return ExprInfo(t, location=info.location, modifiability=modifiability)

    # any other expression (e.g. a call, a ternary, a binop or a literal) is a
    # temporary value; it has no location, so it can never be written to.
    # it can however still be constant (cf. `get_modifiability`)
    return ExprInfo(t, modifiability=get_modifiability(node))


def get_expr_info(node: vy_ast.ExprNode, allow_type_exprs: bool = False) -> ExprInfo:
    if node._expr_info is None:
        node._expr_info = _get_expr_info_helper(node, allow_type_exprs=allow_type_exprs)

    # in case we cached a value when `allow_type_exprs` was True
    if not allow_type_exprs:
        _raise_if_type(node._expr_info.typ, node)

    return node._expr_info


def _finite_lengths(
    typ: VyperType, path: tuple[int, ...] = ()
) -> Iterable[tuple[tuple[int, ...], int]]:
    """Yield (position, bound) for finite sequence lengths in an operand type."""
    if isinstance(typ, (SArrayT, DArrayT, BytesT, StringT)) and isinstance(typ.length, int):
        yield path, typ.length
    if isinstance(typ, (SArrayT, DArrayT)):
        yield from _finite_lengths(typ.value_type, (*path, -1))  # array element
    elif isinstance(typ, TupleT):
        for i, member in enumerate(typ.member_types):
            yield from _finite_lengths(member, (*path, i))


def _required_lengths(
    operands: dict[object, VyperType], branches: set[frozenset[object]]
) -> dict[tuple[int, ...], int]:
    lengths = {k: dict(_finite_lengths(t)) for k, t in operands.items()}
    if not any(lengths.values()):
        return {}
    required: dict[tuple[int, ...], int] = {}
    for branch in branches:
        options = (lengths[k] for k in branch)
        common = next(options)
        # An operand imposes a minimum only where all its alternatives do.
        for option in options:
            common = {path: min(n, option[path]) for path, n in common.items() if path in option}
        for path, n in common.items():
            required[path] = max(required.get(path, 0), n)
    return required


def type_supremum(*multitypes: List[VyperType], keep_wildcards: bool = False) -> List[VyperType]:
    """
    Find common supertypes across lists of possible operand types.

    When an operand has a wildcard, consider bounds from every operand
    before choosing between equivalent supertypes. Prefer fixed bounds from
    the common supertypes. With `keep_wildcards`, keep wildcard positions
    from the matching operands so the expected type can supply their bounds
    (see `ExprVisitor._annotation_type`).
    """
    assert len(multitypes) >= 1

    if len(multitypes) == 1:
        return multitypes[0]

    # The overwhelmingly common binary case needs only a subtype comparison.
    if len(multitypes) == 2 and not any(t.has_wildcard for branch in multitypes for t in branch):
        left, right = multitypes
        common = []
        for a in left:
            for b in right:
                if b.is_subtype_of(a):
                    common.append(a)
                elif a.is_subtype_of(b):
                    common.append(b)
        return common

    # An operand later in a list can be a supertype of two incomparable
    # earlier operands. Check the original candidates before merging bounds.
    # Large literals often repeat a type or a whole list of possible types.
    operands: dict[object, VyperType] = {}
    branches = set()
    for branch in multitypes:
        if not branch:
            return []
        keys: list[object] = []
        for t in branch:
            try:
                operands.setdefault(t, t)
                keys.append(t)
            except TypeError:
                # Some internal types only support identity as a key.
                operands[id(t)] = t
                keys.append(id(t))
        branches.add(frozenset(keys))

    candidates = list(operands.values())
    if all(len(branch) == 1 for branch in branches):
        # If a concrete operand is a supertype of all the concrete operands,
        # it replaces any narrower candidate and survives the rest of the
        # scan. Verify the survivor below, since a common supertype may not
        # exist. Wildcard compatibility isn't transitive, so retain each
        # wildcard candidate for that check.
        concrete = None
        for t in candidates:
            if not t.has_wildcard and (concrete is None or not t.is_subtype_of(concrete)):
                concrete = t
        candidates = [t for t in candidates if t is concrete or t.has_wildcard]

    # One or two remaining candidates already take at most two coverage scans.
    # Otherwise reject candidates whose fixed lengths are too small for some
    # operand before checking them against every type. Wildcards and INF
    # impose no constraint in this filter; the subtype checks below decide.
    if len(candidates) > 2:
        required = _required_lengths(operands, branches)
        if required:
            candidates = [
                t for t in candidates if all(n >= required.get(p, 0) for p, n in _finite_lengths(t))
            ]

    groups: dict[frozenset, list[VyperType]] = {}
    for candidate in candidates:
        matches = frozenset(k for k, t in operands.items() if t.is_subtype_of(candidate))
        if all(not branch.isdisjoint(matches) for branch in branches):
            groups.setdefault(matches, []).append(candidate)

    result = []
    for matches, supertypes in groups.items():
        # Each candidate in this group accepts exactly the same alternatives
        # in every operand. Mixing bounds from different groups could exclude
        # every alternative of an operand, even if each candidate fits alone.
        merged = supertypes[0]
        if keep_wildcards:
            for key in matches:
                merged = merged.merge_wildcards(operands[key], keep_wildcards=True)
        else:
            for t in supertypes[1:]:
                merged = merged.merge_wildcards(t, keep_wildcards=False)
        if merged not in result:
            result.append(merged)
    return result


def get_common_types(*nodes: vy_ast.VyperNode, filter_fn: Callable = None) -> List[VyperType]:
    # this function is a performance hotspot
    """
    Return a list of common possible types between one or more nodes.

    Arguments
    ---------
    *nodes : VyperNode
        Vyper ast nodes.
    filter_fn : Callable, optional
        If given, results are filtered by this function prior to returning.

    Returns
    -------
    list
        List of zero or more `BaseType` objects.
    """

    common_types = type_supremum(*(get_possible_types_from_node(node) for node in nodes))

    if filter_fn is not None:
        common_types = [i for i in common_types if filter_fn(i)]

    return common_types


def validate_expected_type(node, expected_type):
    """
    Validate that the given node matches the expected type(s)

    Raises if the node does not match one of the expected types.

    Arguments
    ---------
    node : VyperNode
        Vyper ast node.
    expected_type : Tuple | BaseType
        A type object, or tuple of type objects

    Returns
    -------
    None
    """
    if not isinstance(expected_type, tuple):
        expected_type = (expected_type,)

    if isinstance(node, vy_ast.Tuple):
        possible_tuple_types = [t for t in expected_type if isinstance(t, TupleT)]
        for t in possible_tuple_types:
            if len(t.member_types) != len(node.elements):
                continue
            for item_ast, item_type in zip(node.elements, t.member_types):
                try:
                    validate_expected_type(item_ast, item_type)
                    return
                except VyperException:
                    pass
        else:
            # fail block
            pass

    try:
        given_types = get_possible_types_from_node(node)
    except InvalidLiteral as i:
        # throw more specific error if the cause of the failure was an incorrect checksum
        if AddressT() in expected_type and isinstance(node, vy_ast.Hex) and node.n_bytes == 20:
            assert not is_checksum_encoded(node.value)
            AddressT.raise_bad_checksum(node)
        raise i

    for given, expected in itertools.product(given_types, expected_type):
        if given.is_subtype_of(expected):
            return

    # validation failed, prepare a meaningful error message
    if len(expected_type) > 1:
        expected_str = f"one of {', '.join(str(i) for i in expected_type)}"
    else:
        expected_str = expected_type[0]

    if len(given_types) == 1 and getattr(given_types[0], "_is_callable", False):
        raise StructureException(
            f"{given_types[0]} cannot be referenced directly, it must be called", node
        )

    if not isinstance(node, (vy_ast.List, vy_ast.Tuple)) and node.get_descendants(
        vy_ast.Name, include_self=True
    ):
        given: VyperType = given_types[0]
        hint = None
        failed_bytes_subtyping = isinstance(given, BytesT) and any(
            isinstance(expected, BytesT) for expected in expected_type
        )
        failed_string_subtyping = isinstance(given, StringT) and any(
            isinstance(expected, StringT) for expected in expected_type
        )

        if failed_bytes_subtyping or failed_string_subtyping:
            hint = "to reduce the maximum size you can use `slice` or `convert`."

        raise TypeMismatch(
            f"Given reference has type {given}, expected {expected_str}", node, hint=hint
        )
    else:
        if len(given_types) == 1:
            given_str = str(given_types[0])
        else:
            types_str = sorted(str(i) for i in given_types)
            given_str = f"{', '.join(types_str[:1])} or {types_str[-1]}"

        suggestion_str = ""
        if expected_type[0] == AddressT() and given_types[0] == BytesM_T(20):
            # call `validate_literal` for its side effect of throwing an exception for
            # address checksum mismatch
            AddressT().validate_literal(node)

        raise TypeMismatch(
            f"Expected {expected_str} but literal can only be cast as {given_str}.{suggestion_str}",
            node,
        )


def validate_unique_method_ids(functions: List) -> None:
    """
    Check for collisions between the 4byte function selectors
    of each function within a contract.

    Arguments
    ---------
    functions : List[ContractFunctionT]
        A list of ContractFunctionT objects.
    """
    method_ids = [x for i in functions for x in i.method_ids.values()]
    seen = set()
    for method_id in method_ids:
        if method_id in seen:
            collision_str = ", ".join(
                x for i in functions for x in i.method_ids.keys() if i.method_ids[x] == method_id
            )
            collision_hex = int_to_fourbytes(method_id).hex()
            raise StructureException(
                f"Methods produce colliding method ID `0x{collision_hex}`: {collision_str}"
            )
        seen.add(method_id)


# TODO: move this into part of regular analysis in `local.py`
def get_expr_writes(node: vy_ast.VyperNode) -> OrderedSet[VarAccess]:
    if "writes_r" in node._metadata:
        return node._metadata["writes_r"]
    ret: OrderedSet = OrderedSet()
    if isinstance(node, vy_ast.ExprNode) and node._expr_info is not None:
        ret = node._expr_info._writes
    for c in node._children:
        ret |= get_expr_writes(c)
    node._metadata["writes_r"] = ret
    return ret


def validate_kwargs(node: vy_ast.Call, members: dict[str, VyperType], typeclass: str):
    # manually validate kwargs for better error messages instead of
    # relying on `validate_call_args`

    seen: dict[str, vy_ast.keyword] = {}
    membernames = list(members.keys())

    # check duplicate kwargs
    for i, kwarg in enumerate(node.keywords):
        # x=5 => kwarg(arg="x", value=Int(5))
        argname = kwarg.arg
        if argname in seen:
            prev = seen[argname]
            raise InvalidAttribute(f"Duplicate {typeclass} argument", prev, kwarg)
        seen[argname] = kwarg

        hint: Any  # mypy kludge
        if argname not in members:
            hint = get_levenshtein_error_suggestions(argname, members, 1.0)
            raise UnknownAttribute(f"Unknown {typeclass} argument.", kwarg, hint=hint)

        expect_name = membernames[i]
        if argname != expect_name:
            # out of order key
            msg = f"{typeclass} keys are required to be in order, but got"
            msg += f" `{argname}` instead of `{expect_name}`."
            hint = "as a reminder, the order of the keys in this"
            hint += f" {typeclass} are {list(members)}"
            raise InvalidAttribute(msg, kwarg, hint=hint)

        expected_type = members[argname]
        validate_expected_type(kwarg.value, expected_type)

    missing = OrderedSet(members.keys()) - OrderedSet(seen.keys())
    if len(missing) > 0:
        msg = f"{typeclass} instantiation missing fields:"
        msg += f" {', '.join(list(missing))}"
        raise InstantiationException(msg, node)


def resolve_name(node: vy_ast.Name) -> ModuleT | VarInfo | VyperType:
    """
    Resolve a Name node to its semantic entity.
    Module references (ModuleInfo and `self`) are normalized to ModuleT.
    """
    info = node.module_node._metadata["namespace"][node.id]
    if isinstance(info, ModuleInfo):
        return info.module_t

    # `self` refers to its containing module
    if isinstance(info, VarInfo) and info.decl_node is None and node.id == "self":
        return node.module_node._metadata["type"]

    return info


def _structurally_equivalent_r(v1: Any, v2: Any) -> bool:
    if type(v1) is not type(v2):
        return False

    if isinstance(v1, vy_ast.VyperNode):
        if isinstance(v1, vy_ast.Name):
            assert isinstance(v2, vy_ast.Name)
            info1 = resolve_name(v1)
            info2 = resolve_name(v2)

            if type(info1) is not type(info2):
                return False

            if isinstance(info1, VarInfo):
                # Both built-ins/env-vars
                if info1.decl_node is None and info2.decl_node is None:
                    return v1.id == v2.id

                # One built-in/env-var, one user-land
                if info1.decl_node is None or info2.decl_node is None:
                    return False

                # Both user-land
                return info1.decl_node is info2.decl_node

            return info1 is info2

        return all(
            _structurally_equivalent_r(getattr(v1, field_name, None), getattr(v2, field_name, None))
            for field_name in v1.get_comparison_fields()
        )

    if isinstance(v1, list):
        return len(v1) == len(v2) and all(_structurally_equivalent_r(a, b) for a, b in zip(v1, v2))

    return v1 == v2


def structurally_equivalent(node1: vy_ast.VyperNode, node2: vy_ast.VyperNode) -> bool:
    """
    Two nodes are structurally equivalent if they have the same structure and
    their identifiers point to the same things.

    For example "self.foo" can be structurally equivalent to "other_module.foo"
    if the latter comes from a module which imports the former's module as
    other_module.

    However, "1 + 1" is not structurally equivalent to "2", as they do not have
    the same structure.
    """

    return _structurally_equivalent_r(node1, node2)
