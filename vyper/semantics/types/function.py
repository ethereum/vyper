from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Dict, List, NoReturn, Optional, Tuple

from vyper import ast as vy_ast
from vyper.ast.validation import validate_call_args
from vyper.compiler.settings import Settings
from vyper.exceptions import (
    ArgumentException,
    CallViolation,
    CompilerPanic,
    FunctionDeclarationException,
    InvalidLiteral,
    InvalidType,
    StateAccessViolation,
    StructureException,
    TypeMismatch,
    UnfoldableNode,
)
from vyper.semantics.analysis.base import (
    FunctionVisibility,
    Modifiability,
    ModuleInfo,
    StateMutability,
    VarAccess,
    VarOffset,
)
from vyper.semantics.analysis.utils import (
    get_exact_type_from_node,
    get_modifiability,
    uses_state,
    validate_expected_type,
)
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.types import base
from vyper.semantics.types.base import KwargSettings, VyperType
from vyper.semantics.types.bytestrings import BytesT
from vyper.semantics.types.infinity import is_runtime_sizable_return_type, is_runtime_sizable_type
from vyper.semantics.types.primitives import BoolT
from vyper.semantics.types.shortcuts import UINT256_T
from vyper.semantics.types.subscriptable import TupleT
from vyper.semantics.types.user import ErrorT, EventT
from vyper.semantics.types.utils import type_from_abi, type_from_annotation
from vyper.utils import OrderedSet, keccak256
from vyper.warnings import Deprecation, vyper_warn

# TODO: Forbid `self`/`Self`/... everywhere, would be a breaking change
RESERVED_PARAM_NAMES = ("self",)
KWARG_PARAM_NAMES = ("gas", "value", "skip_contract_check", "default_return_value")


@dataclass
class _FunctionArg:
    name: str
    typ: VyperType
    ast_source: Optional[vy_ast.VyperNode] = None


@dataclass
class PositionalArg(_FunctionArg):
    pass


@dataclass(kw_only=True)
class KeywordArg(_FunctionArg):
    default_value: vy_ast.ExprNode


# TODO: refactor this into FunctionT (from an ast) and ABIFunctionT (from json)
class ContractFunctionT(VyperType):
    """
    Contract function type.

    Functions compare false against all types and so cannot be assigned without
    being called. Calls are validated by `fetch_call_return`, check the call
    arguments against `positional_args` and `keyword_arg`, and return `return_type`.

    Attributes
    ----------
    name : str
        The name of the function.
    positional_args: list[PositionalArg]
        Positional args for this function
    keyword_args: list[KeywordArg]
        Keyword args for this function
    return_type: Optional[VyperType]
        Type of return value
    function_visibility : FunctionVisibility
        enum indicating the external visibility of a function.
    state_mutability : StateMutability
        enum indicating the authority a function has to mutate it's own state.
    is_abstract : bool
        Whether this function is abstract
    nonreentrant : bool
        Whether this function is marked `@nonreentrant` or not
    """

    typeclass = "contract_function"

    _is_callable = True

    # the return value is only known at runtime
    _modifiability = Modifiability.MODIFIABLE

    def __init__(
        self,
        name: str,
        positional_args: list[PositionalArg],
        keyword_args: list[KeywordArg],
        return_type: Optional[VyperType],
        function_visibility: FunctionVisibility,
        state_mutability: StateMutability,
        is_abstract: bool,
        from_interface: bool = False,
        nonreentrant: bool = False,
        do_raw_return: bool = False,
        ast_def: vy_ast.FunctionDef | vy_ast.VariableDecl | None = None,
        override_nodes: list[vy_ast.Name] | None = None,
    ) -> None:
        super().__init__()

        self.name = name
        self.positional_args = positional_args
        self.keyword_args = keyword_args
        self.return_type = return_type
        self.visibility = function_visibility
        self.mutability = state_mutability

        self.is_abstract = is_abstract

        self.nonreentrant = nonreentrant
        self.do_raw_return = do_raw_return
        self.from_interface = from_interface

        # sanity check, nonreentrant used to be Optional[str]
        assert isinstance(self.nonreentrant, bool)

        self.ast_def = ast_def

        self.override_nodes: list[vy_ast.Name] = override_nodes or []

        self._overridden_by: ContractFunctionT | None = None

        self._analysed = False

        # a list of internal functions this function calls.
        # to be populated during module analysis.
        # The with_overrides variant replaces called abstract functions by their override.
        self.called_functions: OrderedSet[ContractFunctionT] = OrderedSet()

        # recursively reachable from this function
        # to be populated during module analysis.
        # The with_overrides variant replaces called abstract functions by their override,
        # which might in turn reach more functions.
        self.reachable_internal_functions: OrderedSet[ContractFunctionT] = OrderedSet()

        # writes to variables from this function
        self._variable_writes: OrderedSet[VarAccess] = OrderedSet()

        # reads of variables from this function
        self._variable_reads: OrderedSet[VarAccess] = OrderedSet()

        # list of modules used (accessed state) by this function
        self._used_modules: OrderedSet[ModuleInfo] = OrderedSet()

        # events emitted by this function (populated during analysis)
        self._emitted_events: OrderedSet[EventT] = OrderedSet()

        # errors raised by this function (populated during analysis)
        self._raised_errors: OrderedSet[ErrorT] = OrderedSet()

        # to be populated during codegen
        self._ir_info: Any = None
        self._function_id: Optional[int] = None

    def _addl_dict_fields(self):
        ret = {}
        ret["argument_types"] = [t.to_dict() for t in self.argument_types]
        if self.return_type is not None:
            ret["return_type"] = self.return_type.to_dict()
        else:
            ret["return_type"] = None
        return ret

    @property
    # API compatibility
    def decl_node(self):
        return self.ast_def

    @property
    def _id(self):
        return self.name

    def mark_analysed(self):
        assert not self._analysed
        self._analysed = True

    @property
    def analysed(self):
        return self._analysed

    def get_variable_reads(self):
        return self._variable_reads

    def get_variable_writes(self):
        return self._variable_writes

    def get_variable_accesses(self):
        return self._variable_reads | self._variable_writes

    def get_concrete_override(self):
        """
        Returns the non-abstract method which overrides this method, or itself if it is not abstract
        """
        # By the fact there can be no import cycles on modules, we know this can never enter in an
        # infinite loop, if it somehow did, python would raise a RecursionError
        if self.is_abstract:
            # get_concrete_override must be called once overrides have been resolved
            assert self.overridden_by is not None
            return self.overridden_by.get_concrete_override()
        else:
            return self

    def uses_state(self):
        return (
            self.nonreentrant
            or uses_state(self.get_variable_accesses())
            or any(f.nonreentrant for f in self.reachable_internal_functions)
        )

    def get_used_modules(self):
        # _used_modules is populated during analysis
        return self._used_modules

    def mark_used_module(self, module_info):
        self._used_modules.add(module_info)

    def get_emitted_events(self):
        return self._emitted_events

    def mark_emitted_event(self, event: EventT):
        self._emitted_events.add(event)

    def get_raised_errors(self):
        return self._raised_errors

    def mark_raised_error(self, error: ErrorT):
        self._raised_errors.add(error)

    def mark_variable_writes(self, var_infos):
        self._variable_writes.update(var_infos)

    def mark_variable_reads(self, var_infos):
        self._variable_reads.update(var_infos)

    @cached_property
    def call_site_kwargs(self):
        # special kwargs that are allowed in call site
        return {
            "gas": KwargSettings(UINT256_T, "gas"),
            "value": KwargSettings(UINT256_T, 0),
            "skip_contract_check": KwargSettings(BoolT(), False, require_literal=True),
            "default_return_value": KwargSettings(self.return_type, None),
        }

    def __repr__(self):
        arg_types = ",".join(repr(a) for a in self.argument_types)
        return f"contract function {self.name}({arg_types})"

    def __str__(self):
        ret_sig = "" if not self.return_type else f" -> {self.return_type}"
        args_sig = ",".join([str(t) for t in self.argument_types])
        return f"def {self.name}({args_sig}){ret_sig}:"

    @cached_property
    def _pp_signature(self):
        ret = ",".join(repr(arg.typ) for arg in self.arguments)
        return f"{self.name}({ret})"

    # override parent implementation. function type equality does not
    # make too much sense.
    def __eq__(self, other):
        return self is other

    def __hash__(self):
        return hash(id(self))

    @classmethod
    def from_abi(cls, abi: dict) -> "ContractFunctionT":
        """
        Generate a `ContractFunctionT` object from an ABI interface.

        Arguments
        ---------
        abi : dict
            An object from a JSON ABI interface, representing a function.

        Returns
        -------
        ContractFunctionT object.
        """
        positional_args = []
        for item in abi.get("inputs", []):
            positional_args.append(PositionalArg(item["name"], type_from_abi(item)))
        return_type = None
        outputs = abi.get("outputs", [])
        if len(outputs) == 1:
            return_type = type_from_abi(outputs[0])
        elif len(outputs) > 1:
            return_type = TupleT(tuple(type_from_abi(i) for i in outputs))
        return cls(
            abi["name"],
            positional_args,
            [],
            return_type,
            is_abstract=False,
            from_interface=True,
            function_visibility=FunctionVisibility.EXTERNAL,
            state_mutability=StateMutability.from_abi(abi),
        )

    @classmethod
    def from_InterfaceDef(cls, funcdef: vy_ast.FunctionDef) -> "ContractFunctionT":
        """
        Generate a `ContractFunctionT` object from a `FunctionDef` inside
        of an `InterfaceDef`

        Arguments
        ---------
        funcdef: FunctionDef
            Vyper ast node to generate the function definition from.

        Returns
        -------
        ContractFunctionT
        """
        # FunctionDef with stateMutability in body (Interface definitions)
        body = funcdef.body
        if (
            len(body) == 1
            and isinstance(body[0], vy_ast.Expr)
            and isinstance(body[0].value, vy_ast.Name)
            and StateMutability.is_valid_value(body[0].value.id)
        ):
            # Interfaces are always public
            function_visibility = FunctionVisibility.EXTERNAL
            state_mutability = StateMutability(body[0].value.id)
        # handle errors
        elif len(body) == 1 and body[0].get("value.id") in ("constant", "modifying"):
            if body[0].value.id == "constant":
                expected = "view or pure"
            else:
                expected = "payable or nonpayable"
            raise StructureException(f"State mutability should be set to {expected}", body[0])
        else:
            raise StructureException("Body must only contain state mutability label", body[0])

        if funcdef.name == "__init__":
            raise FunctionDeclarationException("Constructors cannot appear in interfaces", funcdef)

        if funcdef.name == "__default__":
            raise FunctionDeclarationException(
                "Default functions cannot appear in interfaces", funcdef
            )

        positional_args, keyword_args = _parse_args(
            funcdef, FunctionVisibility.EXTERNAL, is_interface=True
        )

        return_type = _parse_return_type(funcdef)

        return cls(
            funcdef.name,
            positional_args,
            keyword_args,
            return_type,
            function_visibility,
            state_mutability,
            is_abstract=False,
            from_interface=True,
            nonreentrant=False,
            ast_def=funcdef,
        )

    @classmethod
    def from_vyi(cls, funcdef: vy_ast.FunctionDef) -> "ContractFunctionT":
        """
        Generate a `ContractFunctionT` object from a `FunctionDef` inside
        of an interface (`.vyi`) file

        Arguments
        ---------
        funcdef: FunctionDef
            Vyper ast node to generate the function definition from.

        Returns
        -------
        ContractFunctionT
        """
        decorators = _parse_decorators(funcdef)

        if decorators.nonreentrant_node is not None:
            raise FunctionDeclarationException(
                "`@nonreentrant` not allowed in interfaces", decorators.nonreentrant_node
            )

        # guaranteed by parse_decorators and disallowing nonreentrant pragma
        assert decorators.reentrant_node is None  # sanity check

        if decorators.raw_return_node is not None:
            raise FunctionDeclarationException(
                "`@raw_return` not allowed in interfaces", decorators.raw_return_node
            )

        if decorators.is_abstract:
            raise FunctionDeclarationException(
                "`@abstract` decorator not allowed in interfaces", decorators.abstract_node
            )

        if decorators.override_nodes:
            raise FunctionDeclarationException(
                "`@override` decorator not allowed in interfaces", *decorators.override_nodes
            )

        # it's redundant to specify visibility in vyi - always should be external
        function_visibility = decorators.visibility
        if function_visibility is None:
            function_visibility = FunctionVisibility.EXTERNAL

        if function_visibility != FunctionVisibility.EXTERNAL:
            raise FunctionDeclarationException(
                "Interface functions can only be marked as `@external`", decorators.visibility_node
            )

        if funcdef.name == "__init__":
            raise FunctionDeclarationException("Constructors cannot appear in interfaces", funcdef)

        if funcdef.name == "__default__":
            raise FunctionDeclarationException(
                "Default functions cannot appear in interfaces", funcdef
            )

        positional_args, keyword_args = _parse_args(
            funcdef, FunctionVisibility.EXTERNAL, is_interface=True
        )

        return_type = _parse_return_type(funcdef)

        if not is_ellipsis_body(funcdef.body):
            raise FunctionDeclarationException(
                "function body in an interface can only be `...`!", funcdef
            )

        return cls(
            funcdef.name,
            positional_args,
            keyword_args,
            return_type,
            function_visibility,
            decorators.state_mutability,
            is_abstract=False,
            from_interface=True,
            nonreentrant=False,
            ast_def=funcdef,
        )

    @classmethod
    def from_FunctionDef(cls, funcdef: vy_ast.FunctionDef) -> "ContractFunctionT":
        """
        Generate a `ContractFunctionT` object from a `FunctionDef` node.

        Arguments
        ---------
        funcdef: FunctionDef
            Vyper ast node to generate the function definition from.

        Returns
        -------
        ContractFunctionT
        """
        decorators = _parse_decorators(funcdef)

        # it's redundant to specify internal visibility - it's implied by not being external
        function_visibility = decorators.visibility
        if function_visibility is None:
            function_visibility = FunctionVisibility.INTERNAL

        is_abstract = decorators.is_abstract

        if function_visibility != FunctionVisibility.INTERNAL:
            if is_abstract:
                raise FunctionDeclarationException(
                    f"@abstract decorator is not allowed on {function_visibility.value} functions",
                    decorators.abstract_node,
                )

            if decorators.override_nodes:
                raise FunctionDeclarationException(
                    f"@override decorator is not allowed on {function_visibility.value} functions",
                    *decorators.override_nodes,
                )

        positional_args, keyword_args = _parse_args(
            funcdef, function_visibility, is_abstract=is_abstract
        )

        return_type = _parse_return_type(funcdef)

        # validate default and init functions
        if funcdef.name == "__default__":
            if function_visibility != FunctionVisibility.EXTERNAL:
                raise FunctionDeclarationException(
                    "Default function must be marked as `@external`", funcdef
                )
            if funcdef.args.args:
                raise FunctionDeclarationException(
                    "Default function may not receive any arguments", funcdef.args.args[0]
                )

        if function_visibility == FunctionVisibility.DEPLOY and funcdef.name != "__init__":
            raise FunctionDeclarationException(
                "Only constructors can be marked as `@deploy`!", funcdef
            )
        if funcdef.name == "__init__":
            if decorators.state_mutability in (StateMutability.PURE, StateMutability.VIEW):
                raise FunctionDeclarationException(
                    "Constructor cannot be marked as `@pure` or `@view`", funcdef
                )
            if function_visibility != FunctionVisibility.DEPLOY:
                raise FunctionDeclarationException(
                    "Constructor must be marked as `@deploy`", funcdef
                )
            if return_type is not None:
                raise FunctionDeclarationException(
                    "Constructor may not have a return type", funcdef.returns
                )

            # call arguments
            if funcdef.args.defaults:
                raise FunctionDeclarationException(
                    "Constructor may not use default arguments", funcdef.args.defaults[0]
                )
            if decorators.nonreentrant_node is not None:
                msg = "`@nonreentrant` decorator disallowed on `__init__`"
                raise FunctionDeclarationException(msg, decorators.nonreentrant_node)

        if decorators.raw_return:
            if function_visibility != FunctionVisibility.EXTERNAL:
                raise StructureException(
                    "@raw_return is only allowed on external functions!", decorators.raw_return_node
                )
            if not isinstance(return_type, BytesT):
                raise StructureException(
                    "@raw_return is only allowed in conjunction with `Bytes[...]` return type!",
                    decorators.raw_return_node,
                )

        # compute nonreentrancy
        settings = funcdef.module_node.settings
        nonreentrant: bool
        is_external = function_visibility == FunctionVisibility.EXTERNAL
        is_pure = decorators.state_mutability == StateMutability.PURE

        if is_pure:
            # pure functions are always nonreentrant
            nonreentrant = False
        elif settings.nonreentrancy_by_default:
            if not is_external:
                # default, internal functions default to reentrant even if
                # the pragma is set
                nonreentrant = decorators.nonreentrant_node is not None
            else:
                # validation -- cannot use `@nonreentrant` on external
                # functions if nonreentrant pragma is set
                if decorators.nonreentrant_node is not None:
                    raise StructureException(
                        "used @nonreentrant decorator, but `#pragma nonreentrancy` is set"
                    )
                nonreentrant = decorators.reentrant_node is None
        else:
            nonreentrant = decorators.nonreentrant_node is not None

        return cls(
            funcdef.name,
            positional_args,
            keyword_args,
            return_type,
            function_visibility,
            decorators.state_mutability,
            is_abstract=is_abstract,
            from_interface=False,
            nonreentrant=nonreentrant,
            do_raw_return=decorators.raw_return,
            ast_def=funcdef,
            override_nodes=decorators.override_nodes,
        )

    def set_reentrancy_key_position(self, position: VarOffset) -> None:
        if hasattr(self, "reentrancy_key_position"):
            raise CompilerPanic("Position was already assigned")
        if not self.nonreentrant:
            raise CompilerPanic(f"Not nonreentrant {self}", self.ast_def)

        self.reentrancy_key_position = position

    def set_overridden_by(self, func_t: ContractFunctionT) -> None:
        assert self._overridden_by is None
        self._overridden_by = func_t

    @property
    def overridden_by(self) -> ContractFunctionT:
        if self._overridden_by is None:
            raise FunctionDeclarationException("Abstract function was not overridden", self.ast_def)
        return self._overridden_by

    @classmethod
    def getter_from_VariableDecl(cls, node: vy_ast.VariableDecl) -> "ContractFunctionT":
        """
        Generate a `ContractFunctionT` object from an `VariableDecl` node.

        Used to create getter functions for public variables.

        Arguments
        ---------
        node : VariableDecl
            Vyper ast node to generate the function definition from.

        Returns
        -------
        ContractFunctionT
        """
        if not node.is_public:
            raise CompilerPanic("getter generated for non-public function")

        # calculated by caller (ModuleAnalyzer.visit_VariableDecl)
        type_ = node.target._metadata["varinfo"].typ

        arguments, return_type = type_.getter_signature
        args = []
        for i, item in enumerate(arguments):
            args.append(PositionalArg(f"arg{i}", item))

        return cls(
            node.target.id,
            args,
            [],
            return_type,
            is_abstract=False,
            from_interface=False,
            function_visibility=FunctionVisibility.EXTERNAL,
            state_mutability=StateMutability.VIEW,
            ast_def=node,
        )

    @property
    # convenience property for compare_signature, as it would
    # appear in a public interface
    def _iface_sig(self) -> Tuple[Tuple, Optional[VyperType]]:
        return tuple(self.argument_types), self.return_type

    def implements(self, other: "ContractFunctionT") -> bool:
        """
        Checks if this function implements the signature of another
        function.

        Used when determining if an interface has been implemented. This method
        should not be directly implemented by any inherited classes.
        """
        if not self.is_external:  # pragma: nocover
            raise CompilerPanic("unreachable!")

        assert self.visibility == other.visibility

        arguments, return_t = self._iface_sig
        other_arguments, other_return_t = other._iface_sig

        if len(arguments) != len(other_arguments):
            return False
        for atyp, btyp in zip(arguments, other_arguments):
            # argument checking is contravariant
            if not btyp.is_subtype_of(atyp):
                return False

        if (return_t is None) != (other_return_t is None):
            return False

        # return type checking is covariant
        if return_t is not None:
            assert other_return_t is not None  # help mypy
            if not return_t.is_subtype_of(other_return_t):
                return False

        return self.mutability == other.mutability

    @cached_property
    def default_values(self) -> dict[str, vy_ast.VyperNode]:
        return {arg.name: arg.default_value for arg in self.keyword_args}

    # for backwards compatibility
    @cached_property
    def arguments(self) -> list[_FunctionArg]:
        return self.positional_args + self.keyword_args  # type: ignore

    @cached_property
    def argument_types(self) -> list[VyperType]:
        return [arg.typ for arg in self.arguments]

    @property
    def n_positional_args(self) -> int:
        return len(self.positional_args)

    @property
    def n_keyword_args(self) -> int:
        return len(self.keyword_args)

    @cached_property
    def n_total_args(self) -> int:
        return self.n_positional_args + self.n_keyword_args

    @property
    def is_external(self) -> bool:
        return self.visibility == FunctionVisibility.EXTERNAL

    @property
    def is_internal(self) -> bool:
        return self.visibility == FunctionVisibility.INTERNAL

    @property
    def is_deploy(self) -> bool:
        return self.visibility == FunctionVisibility.DEPLOY

    @property
    def is_constructor(self) -> bool:
        return self.name == "__init__"

    @property
    def is_modifying(self) -> bool:
        return self.mutability > StateMutability.VIEW

    @property
    def is_payable(self) -> bool:
        return self.mutability == StateMutability.PAYABLE

    @property
    def is_fallback(self) -> bool:
        return self.name == "__default__"

    @property
    def method_ids(self) -> Dict[str, int]:
        """
        Dict of `{signature: four byte selector}` for this function.

        * For functions without default arguments the dict contains one item.
        * For functions with default arguments, there is one key for each
          function signature.
        """
        arg_types = [i.canonical_abi_type for i in self.argument_types]

        if self.n_keyword_args == 0:
            return _generate_method_id(self.name, arg_types)

        method_ids = {}
        for i in range(self.n_positional_args, self.n_total_args + 1):
            method_ids.update(_generate_method_id(self.name, arg_types[:i]))
        return method_ids

    # add more information to type exceptions generated inside calls
    def _enhance_call_exception(self, e, ast_node=None):
        if ast_node is not None:
            e.append_annotation(ast_node)
        elif e.hint is None:
            # try really hard to give the user a signature
            e.hint = self._pp_signature
        return e

    def fetch_call_return(self, node: vy_ast.Call) -> Optional[VyperType]:
        # mypy hint - right now, the only way a ContractFunctionT can be
        # called is via `Attribute`, e.x. self.foo() or library.bar()
        assert isinstance(node.func, vy_ast.Attribute)
        parent_t = get_exact_type_from_node(node.func.value)
        if not parent_t._supports_external_calls and self.visibility == FunctionVisibility.EXTERNAL:
            raise CallViolation("Cannot call external functions via 'self' or via library", node)

        kwarg_keys = []
        # for external calls, include gas and value as optional kwargs
        if not self.is_internal:
            kwarg_keys += list(self.call_site_kwargs.keys())
        try:
            validate_call_args(node, (self.n_positional_args, self.n_total_args), kwarg_keys)
        except ArgumentException as e:
            raise self._enhance_call_exception(e, self.ast_def)

        if self.mutability < StateMutability.PAYABLE:
            kwarg_node = next((k for k in node.keywords if k.arg == "value"), None)
            if kwarg_node is not None:
                raise CallViolation("Cannot send ether to nonpayable function", kwarg_node)

        for arg, expected in zip(node.args, self.arguments):
            try:
                validate_expected_type(arg, expected.typ)
            except TypeMismatch as e:
                raise self._enhance_call_exception(e, expected.ast_source or self.ast_def)

        # TODO this should be moved to validate_call_args
        for kwarg in node.keywords:
            if kwarg.arg in self.call_site_kwargs:
                kwarg_settings = self.call_site_kwargs[kwarg.arg]
                if kwarg.arg == "default_return_value" and self.return_type is None:
                    raise ArgumentException(
                        f"`{kwarg.arg}=` specified but {self.name}() does not return anything",
                        kwarg.value,
                    )
                validate_expected_type(kwarg.value, kwarg_settings.typ)
                if kwarg_settings.require_literal:
                    if not isinstance(kwarg.value, vy_ast.Constant):
                        raise InvalidType(
                            f"{kwarg.arg} must be literal {kwarg_settings.typ}", kwarg.value
                        )
            else:
                # Generate the modified source code string with the kwarg removed
                # as a suggestion to the user.
                kwarg_pattern = rf"{kwarg.arg}\s*=\s*{re.escape(kwarg.value.node_source_code)}"
                modified_line = re.sub(
                    kwarg_pattern, kwarg.value.node_source_code, node.node_source_code
                )

                msg = "Usage of kwarg in Vyper is restricted to "
                msg += ", ".join([f"{k}=" for k in self.call_site_kwargs.keys()])

                hint = None
                if modified_line != node.node_source_code:
                    hint = f"Try removing the kwarg: `{modified_line}`"
                raise ArgumentException(msg, kwarg, hint=hint)

        return self.return_type

    def to_toplevel_abi_dict(self):
        abi_dict: Dict = {"stateMutability": self.mutability.value}

        if self.is_fallback:
            abi_dict["type"] = "fallback"
            return [abi_dict]

        if self.is_constructor:
            abi_dict["type"] = "constructor"
        else:
            abi_dict["type"] = "function"
            abi_dict["name"] = self.name

        abi_dict["inputs"] = [arg.typ.to_abi_arg(name=arg.name) for arg in self.arguments]

        typ = self.return_type
        if typ is None:
            abi_dict["outputs"] = []
        elif isinstance(typ, TupleT) and len(typ.member_types) > 1:
            abi_dict["outputs"] = [t.to_abi_arg() for t in typ.member_types]
        else:
            abi_dict["outputs"] = [typ.to_abi_arg()]

        if self.n_keyword_args > 0:
            # for functions with default args, return a dict for each possible arg count
            result = []
            for i in range(self.n_positional_args, self.n_total_args + 1):
                result.append(abi_dict.copy())
                result[-1]["inputs"] = result[-1]["inputs"][:i]
            return result
        else:
            return [abi_dict]

    # calculate the abi signature for a given set of kwargs
    def abi_signature_for_kwargs(self, kwargs: list[KeywordArg]) -> str:
        args = self.positional_args + kwargs
        return self.name + "(" + ",".join([arg.typ.abi_type.selector_name() for arg in args]) + ")"


def is_ellipsis_body(body: list[vy_ast.VyperNode]) -> bool:
    # Despite appearances, this does allow a docstring preceding the ellipsis
    # Docstrings are parsed specially, and do not show up as string literals
    return (
        len(body) == 1
        and isinstance(body[0], vy_ast.Expr)
        and isinstance(body[0].value, vy_ast.Ellipsis)
    )


def _parse_return_type(funcdef: vy_ast.FunctionDef) -> Optional[VyperType]:
    # return types
    if funcdef.returns is None:
        return None
    # note: consider, for cleanliness, adding DataLocation.RETURN_VALUE
    ret = type_from_annotation(funcdef.returns, DataLocation.MEMORY)
    if not is_runtime_sizable_return_type(ret):
        raise StructureException(
            "Function returns cannot contain unbounded sequence types inside aggregate types",
            funcdef.returns,
        )
    return ret


@dataclass
class _ParsedDecorators:
    funcdef: vy_ast.FunctionDef
    override_nodes: list[vy_ast.Name] = field(default_factory=list)
    visibility_node: Optional[vy_ast.Name] = None
    state_mutability_node: Optional[vy_ast.Name] = None
    nonreentrant_node: Optional[vy_ast.Name] = None
    raw_return_node: Optional[vy_ast.Name] = None
    reentrant_node: Optional[vy_ast.Name] = None
    abstract_node: Optional[vy_ast.Name] = None

    def set_visibility(self, decorator_node: vy_ast.Name):
        assert FunctionVisibility.is_valid_value(decorator_node.id), "unreachable"
        if self.visibility_node is not None:
            raise FunctionDeclarationException(
                f"Visibility is already set to: {self.visibility}",
                self.visibility_node,
                decorator_node,
                hint="only one visibility decorator is allowed per function",
            )
        self.visibility_node = decorator_node

    @property
    def visibility(self) -> Optional[FunctionVisibility]:
        if self.visibility_node is None:
            return None
        return FunctionVisibility(self.visibility_node.id)

    def set_state_mutability(self, decorator_node: vy_ast.Name):
        assert StateMutability.is_valid_value(decorator_node.id), "unreachable"
        self._check_none(self.state_mutability_node, decorator_node)
        self.state_mutability_node = decorator_node

    def set_abstract(self, decorator_node: vy_ast.Name):
        if self.abstract_node is not None:
            raise StructureException(
                "abstract decorator is already set", self.abstract_node, decorator_node
            )
        self.abstract_node = decorator_node

    @property
    def is_abstract(self) -> bool:
        return self.abstract_node is not None

    def add_override(self, decorator_node: vy_ast.Name | vy_ast.Call):
        # TODO: Add a smart hint that takes into account
        # which modules are initialized with a method of the same name
        def raise_missing_parameter() -> NoReturn:
            raise StructureException(
                "@override takes an argument (the module containing the method to override)",
                decorator_node,
            )

        if isinstance(decorator_node, vy_ast.Name):
            raise_missing_parameter()

        num_args = len(decorator_node.args)

        if num_args == 0:
            raise_missing_parameter()

        if num_args > 1:
            # TODO: Add a smart hint that shows multiple consecutive decorators
            raise StructureException(
                f"@override takes a single argument ({num_args} given)", decorator_node
            )

        assert num_args == 1
        arg = decorator_node.args[0]
        if not isinstance(arg, vy_ast.Name):
            raise StructureException("@override argument must be a module identifier", arg)

        self.override_nodes.append(arg)

    @property
    def state_mutability(self) -> StateMutability:
        if self.state_mutability_node is None:
            return StateMutability.NONPAYABLE  # default
        return StateMutability(self.state_mutability_node.id)

    def get_file_settings(self) -> Settings:
        return self.funcdef.module_node.settings

    def _check_none(self, node_a, node_b):
        if node_a is not None:
            name_a = node_a.id
            name_b = node_b.id
            raise FunctionDeclarationException(
                f"tried to set {name_b}, but {name_a} is already set", node_a, node_b
            )

    def set_nonreentrant(self, decorator_node: vy_ast.Name):
        self._check_none(self.nonreentrant_node, decorator_node)
        self._check_none(self.reentrant_node, decorator_node)

        self.nonreentrant_node = decorator_node

    def set_reentrant(self, decorator_node: vy_ast.Name):
        self._check_none(self.nonreentrant_node, decorator_node)
        self._check_none(self.reentrant_node, decorator_node)

        settings = self.get_file_settings()

        if not settings.nonreentrancy_by_default:
            raise StructureException(
                "used @reentrant decorator, but `#pragma nonreentrancy` is not set"
            )

        self.reentrant_node = decorator_node

    def set_raw_return(self, decorator_node: vy_ast.Name):
        if self.raw_return_node is not None:
            raise StructureException(
                "raw_return decorator is already set", self.raw_return_node, decorator_node
            )

        self.raw_return_node = decorator_node

    @property
    def raw_return(self) -> bool:
        return self.raw_return_node is not None


def _parse_decorators(funcdef: vy_ast.FunctionDef) -> _ParsedDecorators:
    ret = _ParsedDecorators(funcdef)

    for decorator in funcdef.decorator_list:
        # order of precedence for error checking

        def fail_unknown_decorator(name: str) -> NoReturn:
            raise FunctionDeclarationException(
                f"Unknown decorator: {name}", decorator  # noqa: B023
            )

        def fail_bad_decorator(decorator) -> NoReturn:
            raise StructureException("Bad decorator syntax", decorator)

        # Decorators without argument clause: `@something`
        if isinstance(decorator, vy_ast.Name):
            if decorator.id == "nonreentrant":
                ret.set_nonreentrant(decorator)
            elif decorator.id == "reentrant":
                ret.set_reentrant(decorator)
            elif decorator.id == "raw_return":
                ret.set_raw_return(decorator)
            elif decorator.id == "abstract":
                ret.set_abstract(decorator)
            elif decorator.id == "override":
                # Delegate error reporting to add_override
                ret.add_override(decorator)
            elif FunctionVisibility.is_valid_value(decorator.id):
                ret.set_visibility(decorator)
            elif StateMutability.is_valid_value(decorator.id):
                ret.set_state_mutability(decorator)
            else:
                fail_unknown_decorator(decorator.id)

        # Decorators with argument clause: `@something()`
        elif isinstance(decorator, vy_ast.Call):
            decorators_without_parameters = (
                ["reentrant", "nonreentrant", "raw_return", "abstract"]
                + FunctionVisibility.values()
                + StateMutability.values()
            )

            # Things like @foo.bar()
            if not isinstance(decorator.func, vy_ast.Name):
                fail_bad_decorator(decorator)

            if decorator.func.id == "override":
                ret.add_override(decorator)

            elif decorator.func.id in decorators_without_parameters:
                msg = "Decorator does not take parameters"

                hint = f"use `@{decorator.func.id}` with no arguments."
                if decorator.func.id == "nonreentrant":
                    hint += "the `@nonreentrant` decorator does not accept any "
                    hint += "arguments since vyper 0.4.0."
                raise StructureException(msg, decorator, hint=hint)
            else:
                fail_unknown_decorator(decorator.func.id)

        else:
            fail_bad_decorator(decorator)

    if ret.state_mutability == StateMutability.PURE and ret.nonreentrant_node is not None:
        raise StructureException(
            "Cannot use reentrancy guard on pure functions", ret.nonreentrant_node
        )

    return ret


def _parse_args(
    funcdef: vy_ast.FunctionDef,
    visibility: FunctionVisibility,
    is_interface: bool = False,
    is_abstract: bool = False,
) -> tuple[list[PositionalArg], list[KeywordArg]]:
    argnames = set()  # for checking uniqueness
    n_total_args = len(funcdef.args.args)
    n_positional_args = n_total_args - len(funcdef.args.defaults)

    positional_args = []
    keyword_args = []

    # internal function args live in memory, everything else comes from calldata
    if visibility == FunctionVisibility.INTERNAL:
        location = DataLocation.MEMORY
    else:
        location = DataLocation.CALLDATA

    for i, arg in enumerate(funcdef.args.args):
        argname = arg.arg
        if argname in RESERVED_PARAM_NAMES or argname in KWARG_PARAM_NAMES:
            raise ArgumentException(f"Cannot use '{argname}' as a parameter name", arg)
        if argname in argnames:
            raise ArgumentException(f"Function contains multiple parameters named {argname}", arg)

        if arg.annotation is None:
            raise ArgumentException(f"Function parameter '{argname}' is missing a type", arg)

        type_ = type_from_annotation(arg.annotation, location)
        if not is_runtime_sizable_type(type_):
            msg = "Function parameters cannot contain unbounded sequence types"
            msg += " inside aggregate types"
            raise StructureException(msg, arg.annotation)

        if i < n_positional_args:
            positional_args.append(PositionalArg(argname, type_, ast_source=arg))
        else:
            value = funcdef.args.defaults[i - n_positional_args]
            if is_interface and not isinstance(value, vy_ast.Ellipsis):
                # TODO: for 0.5.0 we should just raise
                vyper_warn(
                    Deprecation(
                        "Please use `...` as default value. (Values "
                        "for default parameters in interfaces have always been ignored.)",
                        value,
                    )
                )

            if isinstance(value, vy_ast.Ellipsis) and not (is_interface or is_abstract):
                raise InvalidLiteral(
                    "`...` is only allowed as a default value in interfaces"
                    " and for abstract methods.",
                    value,
                )

            if get_modifiability(value) > Modifiability.RUNTIME_CONSTANT:
                raise StateAccessViolation("Value must be immutable or constant", value)

            if not isinstance(value, vy_ast.Ellipsis):
                validate_expected_type(value, type_)
            keyword_args.append(KeywordArg(argname, type_, ast_source=arg, default_value=value))

        argnames.add(argname)

    return positional_args, keyword_args


class MemberFunctionT(VyperType):
    """
    Member function type definition.

    This class has no corresponding primitive.

    (examples for (x <DynArray[int128, 3]>).append(1))

    Arguments:
        underlying_type: the type this method is attached to. ex. DynArray[int128, 3]
        name: the name of this method. ex. "append"
        arg_types: the argument types this method accepts. ex. [int128]
        return_type: the return type of this method. ex. None
    """

    typeclass = "member_function"
    _is_callable = True

    # the return value is only known at runtime
    _modifiability = Modifiability.MODIFIABLE

    # keep LGTM linter happy
    def __eq__(self, other):
        return super().__eq__(other)

    def __init__(
        self,
        underlying_type: VyperType,
        name: str,
        arg_types: List[VyperType],
        return_type: Optional[VyperType],
        is_modifying: bool,
    ) -> None:
        super().__init__()

        self.underlying_type = underlying_type
        self.name = name
        self.arg_types = arg_types
        self.return_type = return_type
        self.is_modifying = is_modifying

    @property
    def _id(self):
        return self.name

    def __repr__(self):
        return f"{self.underlying_type} member function '{self.name}'"

    def fetch_call_return(self, node: vy_ast.Call) -> Optional[VyperType]:
        validate_call_args(node, len(self.arg_types))

        assert len(node.args) == len(self.arg_types)  # validate_call_args postcondition
        for arg, expected_type in zip(node.args, self.arg_types):
            # CMC 2022-04-01 this should probably be in the validation module
            validate_expected_type(arg, expected_type)

        return self.return_type


def _generate_method_id(name: str, canonical_abi_types: List[str]) -> Dict[str, int]:
    function_sig = f"{name}({','.join(canonical_abi_types)})"
    selector = keccak256(function_sig.encode())[:4].hex()
    return {function_sig: int(selector, 16)}


class BuiltinFunctionT(VyperType):
    typeclass = "builtin_function"

    _has_varargs = False
    _inputs: list[tuple[str, Any]] = []
    _kwargs: dict[str, KwargSettings] = {}
    _modifiability: Modifiability = Modifiability.MODIFIABLE
    _return_type: Optional[VyperType] = None
    _equality_attrs = ("_id",)
    _is_terminus = False
    _can_reenter_and_write: bool = False
    mutability: StateMutability = StateMutability.PURE

    @property
    def is_modifying(self) -> bool:
        return self.mutability > StateMutability.VIEW

    def get_mutability_at_call_site(self, node: vy_ast.Call) -> StateMutability:
        return self.mutability

    def can_reenter_and_write(self, node: vy_ast.Call) -> bool:
        return self._can_reenter_and_write

    # helper function to deal with TYPE_Ts
    def _validate_single(self, arg: vy_ast.VyperNode, expected_type: VyperType) -> None:
        if base.TYPE_T.any().compare_type(expected_type):
            # try to parse the type - call type_from_annotation
            # for its side effects (will throw if is not a type)
            type_from_annotation(arg)
        else:
            validate_expected_type(arg, expected_type)

    def _validate_arg_types(self, node: vy_ast.Call) -> None:
        num_args = len(self._inputs)  # the number of args the signature indicates

        expect_num_args: Any = num_args
        if self._has_varargs:
            # note special meaning for -1 in validate_call_args API
            expect_num_args = (num_args, -1)

        validate_call_args(node, expect_num_args, list(self._kwargs.keys()))

        for arg, (_, expected) in zip(node.args, self._inputs):
            # `expected` is sometimes not a VyperType
            # This violates the contract of _validate_single, but it still works
            self._validate_single(arg, expected)

        for kwarg in node.keywords:
            kwarg_settings = self._kwargs[kwarg.arg]
            if (
                kwarg_settings.require_literal
                and get_modifiability(kwarg.value) > Modifiability.CONSTANT
            ):
                raise TypeMismatch("Value must be a literal", kwarg.value)
            # `kwarg_settings.typ` is sometimes not a VyperType
            # This violates the contract of _validate_single, but it still works
            self._validate_single(kwarg.value, kwarg_settings.typ)

        # typecheck varargs. we don't have type info from the signature,
        # so ensure that the types of the args can be inferred exactly.
        varargs = node.args[num_args:]
        if len(varargs) > 0:
            assert self._has_varargs  # double check validate_call_args
        for arg in varargs:
            # call get_exact_type_from_node for its side effects -
            # ensures the type can be inferred exactly.
            get_exact_type_from_node(arg)

    def fetch_call_return(self, node: vy_ast.Call) -> Optional[VyperType]:
        self._validate_arg_types(node)

        return self._return_type

    def infer_arg_types(self, node: vy_ast.Call, expected_return_typ=None) -> list[VyperType]:
        self._validate_arg_types(node)
        ret = [expected for (_, expected) in self._inputs]

        # handle varargs.
        n_known_args = len(self._inputs)
        varargs = node.args[n_known_args:]
        if len(varargs) > 0:
            assert self._has_varargs
        # varargs have no declared type, so a wildcard call return has no
        # bound to resolve against and its wildcards resolve to INF
        ret.extend(get_exact_type_from_node(arg).resolve_wildcard() for arg in varargs)
        return ret

    def infer_kwarg_types(self, node: vy_ast.Call) -> dict[str, VyperType]:
        return {i.arg: self._kwargs[i.arg].typ for i in node.keywords}

    def __repr__(self):
        return f"(builtin) {self._id}"

    def _try_fold(self, node):
        raise UnfoldableNode(f"not foldable: {self}", node)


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
