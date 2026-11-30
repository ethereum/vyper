from functools import cached_property
from typing import Iterator, Optional

from vyper import ast as vy_ast
from vyper.abi_types import ABI_GIntM, ABI_Tuple, ABIType
from vyper.ast.identifiers import validate_identifier
from vyper.ast.validation import validate_call_args
from vyper.exceptions import (
    EventDeclarationException,
    FlagDeclarationException,
    InstantiationException,
    InvalidType,
    NamespaceCollision,
    StructureException,
    UnfoldableNode,
    VariableDeclarationException,
)
from vyper.semantics.analysis.utils import validate_expected_type, validate_kwargs
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.types.base import BottomT, VyperType
from vyper.semantics.types.infinity import is_runtime_sizable_type
from vyper.semantics.types.subscriptable import HashMapT
from vyper.semantics.types.utils import member_slot_size, type_from_abi, type_from_annotation
from vyper.utils import keccak256, method_id_int
from vyper.warnings import Deprecation, vyper_warn


# user defined type
class _UserType(VyperType):
    def __init__(self, members=None):
        super().__init__(members=members)
        if members is not None:
            for mt in members.values():
                if not mt.is_valid_member_type:
                    raise StructureException(f"not a valid {self.typeclass} member: {mt}")

    def __eq__(self, other):
        return self is other

    def compare_type(self, other):
        # object exact comparison is a bit tricky here since we have
        # to be careful to construct any given user type exactly
        # only one time. however, the alternative requires reasoning
        # about both the name and source (module or json abi) of
        # the type.
        if isinstance(other, BottomT):
            return True
        return self is other

    def __hash__(self):
        return hash(id(self))


def _has_empty_user_type_body(base_node: vy_ast.EventDef | vy_ast.ErrorDef) -> bool:
    return len(base_node.body) == 1 and isinstance(base_node.body[0], vy_ast.Pass)


def _iter_user_type_members(
    base_node: vy_ast.EventDef | vy_ast.ErrorDef, type_label: str
) -> Iterator[tuple[str, vy_ast.AnnAssign]]:
    seen: set[str] = set()

    if _has_empty_user_type_body(base_node):
        return

    for node in base_node.body:
        _validate_user_type_member_node(node, type_label)
        member_name = _get_user_type_member_name(node, seen, type_label)
        seen.add(member_name)
        yield member_name, node


def _add_user_type_member(
    members: dict[str, VyperType], name: str, node: vy_ast.AnnAssign, typ: VyperType
) -> None:
    members[name] = typ
    node.target._metadata["type"] = typ


def _validate_user_type_member_node(node: vy_ast.VyperNode, type_label: str) -> None:
    type_name = type_label.lower()
    if not isinstance(node, vy_ast.AnnAssign):
        raise StructureException(f"{type_label}s can only contain variable definitions", node)
    if node.value is not None:
        raise StructureException(
            f"Cannot assign a value during {type_name} declaration", node.value
        )
    if not isinstance(node.target, vy_ast.Name):
        raise StructureException(f"Invalid syntax for {type_name} member name", node.target)


def _get_user_type_member_name(node: vy_ast.AnnAssign, seen: set[str], type_label: str) -> str:
    member_name = node.target.id
    if member_name in seen:
        raise NamespaceCollision(
            f"{type_label} member '{member_name}' has already been declared", node.target
        )
    return member_name


def _abi_input_name(item: dict, index: int, members: dict[str, VyperType]) -> str:
    name = item.get("name") or f"_arg{index}"
    try:
        validate_identifier(name)
    except StructureException:
        name = f"_arg{index}"

    if name not in members:
        return name

    name = f"_arg{index}"
    suffix = 1
    while name in members:
        name = f"_arg{index}_{suffix}"
        suffix += 1
    return name


# note: flag behaves a lot like uint256, or uints in general.
class FlagT(_UserType):
    typeclass = "flag"

    # this is a carveout because currently we allow dynamic arrays of
    # flags, but not static arrays of flags
    _as_darray = True
    _is_prim_word = True
    _as_hashmap_key = True

    def __init__(
        self, name: str, members: dict, decl_node: Optional[vy_ast.VyperNode] = None
    ) -> None:
        if len(members.keys()) > 256:
            raise FlagDeclarationException("Flags are limited to 256 members!")

        super().__init__(members=None)

        self._id = name

        self._flag_members = members

        # use a VyperType for convenient access to the `get_member` function
        # also conveniently checks well-formedness of the members namespace
        self._helper = VyperType(members)

        # set the name for exception handling in `get_member`
        self._helper._id = name

        self.decl_node = decl_node

    def get_type_member(self, key: str, node: vy_ast.VyperNode) -> "VyperType":
        self._helper.get_member(key, node)
        return self

    def __str__(self):
        return f"{self.name}"

    def __repr__(self):
        arg_types = ",".join(repr(a) for a in self._flag_members)
        return f"flag {self.name}({arg_types})"

    @property
    def abi_type(self):
        # note: not compatible with solidity enums - those have
        # ABI type uint8.
        return ABI_GIntM(m_bits=256, signed=False)

    @property
    def name(self):
        return f"{self._id}"

    def validate_numeric_op(self, node):
        allowed_ops = (vy_ast.BitOr, vy_ast.BitAnd, vy_ast.Invert, vy_ast.BitXor)
        if isinstance(node.op, allowed_ops):
            return
        # fallback to parent class error message
        super().validate_numeric_op(node)

    def validate_comparator(self, node):
        if isinstance(node.op, (vy_ast.Eq, vy_ast.NotEq, vy_ast.In, vy_ast.NotIn)):
            return
        # fallback to parent class error message
        super().validate_comparator(node)

    # @property
    # def signature(self):
    #    return f"{self.name}({','.join(v.canonical_abi_type for v in self.arguments)})"

    @classmethod
    def from_FlagDef(cls, base_node: vy_ast.FlagDef) -> "FlagT":
        """
        Generate an `Flag` object from a Vyper ast node.

        Arguments
        ---------
        base_node : FlagDef
            Vyper ast node defining the flag
        Returns
        -------
        Flag
        """
        members: dict = {}

        if len(base_node.body) == 1 and isinstance(base_node.body[0], vy_ast.Pass):
            raise FlagDeclarationException("Flag must have members", base_node)

        for i, node in enumerate(base_node.body):
            if not isinstance(node, vy_ast.Expr) or not isinstance(node.value, vy_ast.Name):
                raise FlagDeclarationException("Invalid syntax for flag member", node)

            member_name = node.value.id
            if member_name in members:
                raise FlagDeclarationException(
                    f"Flag member '{member_name}' has already been declared", node.value
                )

            members[member_name] = i

        return cls(base_node.name, members, decl_node=base_node)

    def fetch_call_return(self, node: vy_ast.Call) -> Optional[VyperType]:
        # TODO
        return None

    def to_toplevel_abi_dict(self) -> list[dict]:
        # TODO
        return []


class EventT(_UserType):
    """
    Event type.

    Attributes
    ----------
    arguments : dict
        Event arguments.
    event_id : int
        Keccak of the event signature, converted to an integer. Used as the
        first topic when the event is emitted.
    indexed : list
        A list of booleans indicating if each argument within the event is
        indexed.
    is_anonymous : bool
        Whether this is an anonymous event (note that no backend exists for them)
    name : str
        Name of the event.
    """

    typeclass = "event"

    _invalid_locations = tuple(iter(DataLocation))  # not instantiable in any location

    def __init__(
        self,
        name: str,
        arguments: dict,
        indexed: list,
        is_anonymous: bool,
        decl_node: Optional[vy_ast.VyperNode] = None,
    ) -> None:
        super().__init__(members=arguments)
        self.name = name
        self.indexed = indexed
        self.is_anonymous = is_anonymous
        assert len(self.arguments) == len(self.indexed)

        indexed_count = self.indexed.count(True)

        if is_anonymous and indexed_count > 4:
            raise EventDeclarationException(
                "Anonymous event cannot have more than four indexed arguments", decl_node
            )
        if not is_anonymous and indexed_count > 3:
            raise EventDeclarationException(
                "Event cannot have more than three indexed arguments", decl_node
            )

        self.event_id = int(keccak256(self.signature.encode()).hex(), 16)

        self.decl_node = decl_node

    @property
    def _id(self):
        return self.name

    # backward compatible
    @property
    def arguments(self):
        return self.members

    def __repr__(self):
        args = []
        for is_indexed, (_, argtype) in zip(self.indexed, self.arguments.items(), strict=True):
            argtype_str = repr(argtype)
            if is_indexed:
                argtype_str = f"indexed({argtype_str})"
            args.append(f"{argtype_str}")
        return f"event {self.name}({','.join(args)})"

    # TODO rename to abi_signature
    @property
    def signature(self):
        return f"{self.name}({','.join(v.canonical_abi_type for v in self.arguments.values())})"

    @classmethod
    def from_abi(cls, abi: dict) -> "EventT":
        """
        Generate an `Event` object from an ABI interface.

        Arguments
        ---------
        abi : dict
            An object from a JSON ABI interface, representing an event.

        Returns
        -------
        Event object.
        """
        members: dict = {}
        inputs = abi.get("inputs", [])
        indexed: list = [i.get("indexed", False) for i in inputs]
        for i, item in enumerate(inputs):
            name = _abi_input_name(item, i, members)
            members[name] = type_from_abi(item)
        return cls(abi["name"], members, indexed, is_anonymous=abi.get("anonymous", False))

    @classmethod
    def from_EventDef(cls, base_node: vy_ast.EventDef) -> "EventT":
        """
        Generate an `Event` object from a Vyper ast node.

        Arguments
        ---------
        base_node : EventDef
            Vyper ast node defining the event
        Returns
        -------
        Event
        """
        members: dict[str, VyperType] = {}
        indexed: list = []

        for member_name, node in _iter_user_type_members(base_node, "Event"):
            annotation = node.annotation
            if isinstance(annotation, vy_ast.Call) and annotation.get("func.id") == "indexed":
                validate_call_args(annotation, 1)
                indexed.append(True)
                annotation = annotation.args[0]
            else:
                indexed.append(False)

            member_type = type_from_annotation(annotation)
            if not is_runtime_sizable_type(member_type):
                raise StructureException(
                    "Event members cannot contain unbounded sequence types inside aggregate types",
                    annotation,
                )
            _add_user_type_member(members, member_name, node, member_type)

        res = cls(base_node.name, members, indexed, is_anonymous=False, decl_node=base_node)

        # check at declaration-site for vyper events
        res._validate_index_types(base_node)

        return res

    def _validate_index_types(self, pos: vy_ast.VyperNode) -> None:
        # in vyper we only allow primitive words and bytestrings as indexed events
        # the former are left as-is, and the latter keccak256-hashed
        for is_indexed, typ in zip(self.indexed, self.arguments.values(), strict=True):
            if is_indexed and not typ._as_event_index:
                raise StructureException("Event indexes may only be value types", pos)

    def _ctor_call_return(self, node: vy_ast.Call) -> None:

        # check at call-site to report un-callable json EventTs lazily
        # if/when we allow everything solidity allows, move this to declaration-site
        self._validate_index_types(node)

        # validate keyword arguments if provided
        if len(node.keywords) > 0:
            if len(node.args) > 0:
                raise InstantiationException(
                    "Event instantiation requires either all keyword arguments "
                    "or all positional arguments",
                    node,
                )

            validate_kwargs(node, self.arguments, self.typeclass)
            return

        # warn about positional argument deprecation
        if len(node.args) != 0:
            rec0 = ", ".join(
                f"{argname}={val.node_source_code}"
                for argname, val in zip(self.arguments.keys(), node.args)
            )
            recommendation = f"log {node.func.node_source_code}({rec0})"
            msg = "Instantiating events with positional arguments is"
            msg += " deprecated as of v0.4.1 and will be disallowed"
            msg += " in a future release. Use kwargs instead e.g.:"
            msg += f"\n```\n{recommendation}\n```"

            vyper_warn(Deprecation(msg, node))

        validate_call_args(node, len(self.arguments))
        for arg, expected in zip(node.args, self.arguments.values()):
            validate_expected_type(arg, expected)

    def to_toplevel_abi_dict(self) -> list[dict]:
        return [
            {
                "name": self.name,
                "inputs": [
                    dict(**typ.to_abi_arg(name=k), **{"indexed": idx})
                    for (k, typ), idx in zip(self.arguments.items(), self.indexed)
                ],
                "anonymous": False,
                "type": "event",
            }
        ]


class ErrorT(_UserType):
    typeclass = "error"

    _invalid_locations = tuple(iter(DataLocation))

    def __init__(self, name: str, arguments: dict, decl_node: Optional[vy_ast.VyperNode] = None):
        super().__init__(members=arguments)
        self.name = name
        self.decl_node = decl_node
        self.selector = method_id_int(self.signature)

    @property
    def _id(self):
        return self.name

    @property
    def arguments(self):
        return self.members

    def __repr__(self):
        args = ",".join(repr(argtype) for argtype in self.arguments.values())
        return f"error {self.name}({args})"

    @property
    def signature(self):
        return f"{self.name}({','.join(v.canonical_abi_type for v in self.arguments.values())})"

    @classmethod
    def from_abi(cls, abi: dict) -> "ErrorT":
        members: dict[str, VyperType] = {}
        for i, item in enumerate(abi["inputs"]):
            name = _abi_input_name(item, i, members)
            members[name] = type_from_abi(item)
        return cls(abi["name"], members)

    @classmethod
    def from_ErrorDef(cls, base_node: vy_ast.ErrorDef) -> "ErrorT":
        members: dict[str, VyperType] = {}

        for member_name, node in _iter_user_type_members(base_node, "Error"):
            member_type = type_from_annotation(node.annotation)
            if not is_runtime_sizable_type(member_type):
                raise StructureException(
                    "Custom error members cannot contain unbounded sequence types "
                    "inside aggregate types",
                    node.annotation,
                )
            _add_user_type_member(members, member_name, node, member_type)

        return cls(base_node.name, members, base_node)

    def _ctor_call_return(self, node: vy_ast.Call) -> "ErrorT":
        if len(node.args) > 0:
            if len(node.keywords) == 0 and len(node.args) == len(self.arguments):
                # There are only positional arguments, and there is the correct number
                # Assume the user put them in the right order
                correct_kwargs = ", ".join(
                    f"{argname}={val.node_source_code}"
                    for argname, val in zip(self.arguments.keys(), node.args)
                )
                hint = f"did you mean `{node.func.node_source_code}({correct_kwargs})` ?"
            else:
                # Don't try to guess what the user meant
                hint = None

            msg = "Instantiating errors with positional arguments is not allowed"
            raise InstantiationException(msg, node, self.decl_node, hint=hint)

        validate_kwargs(node, self.arguments, self.typeclass)

        return self

    def _ctor_arg_types(self, node):
        if len(node.keywords) > 0:
            validate_kwargs(node, self.arguments, self.typeclass)
            return list(self.arguments.values())

        validate_call_args(node, len(self.arguments))
        return list(self.arguments.values())

    def _ctor_kwarg_types(self, node):
        return self.arguments

    def to_toplevel_abi_dict(self) -> list[dict]:
        return [
            {
                "name": self.name,
                "inputs": [typ.to_abi_arg(name=k) for k, typ in self.arguments.items()],
                "type": "error",
            }
        ]


class StructT(_UserType):
    typeclass = "struct"
    is_valid_element_type = True

    def __init__(self, _id, members, decl_node=None):
        super().__init__(members)

        self._id = _id

        self.decl_node = decl_node

    @cached_property
    def name(self) -> str:
        # Alias for API compatibility with codegen
        return self._id

    # duplicated code in TupleT
    def tuple_members(self):
        return [v for (_k, v) in self.tuple_items()]

    # duplicated code in TupleT
    def tuple_keys(self):
        return [k for (k, _v) in self.tuple_items()]

    def tuple_items(self):
        return list(self.members.items())

    @cached_property
    def member_types(self):
        """
        Alias to match TupleT API without shadowing `members` on TupleT
        """
        return self.members

    @classmethod
    def from_StructDef(cls, base_node: vy_ast.StructDef) -> "StructT":
        """
        Generate a `StructT` object from a Vyper ast node.

        Arguments
        ---------
        node : StructDef
            Vyper ast node defining the struct
        Returns
        -------
        StructT
            Struct type
        """

        struct_name = base_node.name
        members: dict[str, VyperType] = {}
        for node in base_node.body:
            if not isinstance(node, vy_ast.AnnAssign):
                raise StructureException(
                    "Struct declarations can only contain variable definitions", node
                )
            if node.value is not None:
                raise StructureException("Cannot assign a value during struct declaration", node)
            if not isinstance(node.target, vy_ast.Name):
                raise StructureException("Invalid syntax for struct member name", node.target)
            member_name = node.target.id

            if member_name in members:
                # TODO: add prev_decl
                raise NamespaceCollision(
                    f"struct member '{member_name}' has already been declared", node.value
                )

            member_type = type_from_annotation(node.annotation)
            if member_type.has_wildcard:
                raise InvalidType(
                    "Wildcard length is not allowed in struct members", node.annotation
                )
            if not is_runtime_sizable_type(member_type):
                raise StructureException(
                    "Struct members cannot contain unbounded sequence types "
                    "inside aggregate types",
                    node.annotation,
                )
            members[member_name] = member_type
            node.target._metadata["type"] = member_type

        return cls(struct_name, members, decl_node=base_node)

    def __str__(self):
        return f"{self._id}"

    def __repr__(self):
        return f"{self._id} {self.members}"

    def _try_fold(self, node):
        if len(node.args) != 1:
            raise UnfoldableNode("wrong number of args", node.args)
        args = [arg.get_folded_value() for arg in node.args]
        if not isinstance(args[0], vy_ast.Dict):
            raise UnfoldableNode("not a dict")

        # it can't be reduced, but this lets upstream code know it's constant
        return node

    def def_source_str(self):
        ret = f"struct {self._id}:\n"
        for k, v in self.member_types.items():
            ret += f"    {k}: {v}\n"
        return ret

    @property
    def size_in_bytes(self):
        # an INF member occupies a pointer cell rather than an inline payload,
        # so a struct always has a compile-time size (see `member_slot_size`)
        return sum(member_slot_size(t) for t in self.member_types.values())

    @property
    def abi_type(self) -> ABIType:
        return ABI_Tuple([t.abi_type for t in self.member_types.values()])

    def to_abi_arg(self, name: str = "") -> dict:
        components = [t.to_abi_arg(name=k) for k, t in self.member_types.items()]
        return {"name": name, "type": "tuple", "components": components}

    def _ctor_call_return(self, node: vy_ast.Call) -> "StructT":
        if len(node.args) > 0:
            raise VariableDeclarationException(
                "Struct values must be declared as kwargs e.g. Foo(a=1, b=2)", node.args[0]
            )
        if next((i for i in self.member_types.values() if isinstance(i, HashMapT)), False):
            raise VariableDeclarationException(
                "Struct contains a mapping and so cannot be declared as a literal", node
            )

        validate_kwargs(node, self.member_types, self.typeclass)

        return self
