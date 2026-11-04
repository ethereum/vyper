from typing import Any, Dict, Optional, Tuple

from vyper import ast as vy_ast
from vyper.abi_types import ABI_DynamicArray, ABI_StaticArray, ABI_Tuple, ABIType
from vyper.exceptions import (
    ArrayIndexException,
    CodegenPanic,
    InvalidType,
    MemoryAllocationException,
    StructureException,
    UnknownAttribute,
)
from vyper.semantics.analysis.levenshtein_utils import get_levenshtein_error_suggestions
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.types.base import BottomT, VyperType
from vyper.semantics.types.infinity import (
    INF,
    WILDCARD,
    LengthUpperBound,
    is_bounded_length,
    is_runtime_sizable_type,
    length_to_json,
    type_contains_unbounded_sequence,
)
from vyper.semantics.types.primitives import IntegerT
from vyper.semantics.types.shortcuts import UINT256_T
from vyper.semantics.types.utils import get_index_value, member_slot_size, type_from_annotation
from vyper.warnings import VyperWarning, vyper_warn


class _SubscriptableT(VyperType):
    """
    Base class for subscriptable types such as arrays and mappings.

    Attributes
    ----------
    key_type: VyperType
        Type representing the index for this object.
    value_type : VyperType
        Type representing the value(s) contained in this object.
    """

    def __init__(self, key_type: VyperType, value_type: VyperType) -> None:
        super().__init__()
        self.key_type = key_type
        self.value_type = value_type

    @property
    def getter_signature(self) -> Tuple[Tuple, Optional[VyperType]]:
        child_keys, return_type = self.value_type.getter_signature
        return (self.key_type,) + child_keys, return_type

    def validate_index_type(self, node):
        # TODO: break this cycle
        from vyper.semantics.analysis.utils import validate_expected_type

        validate_expected_type(node, self.key_type)


class HashMapT(_SubscriptableT):
    typeclass = "hashmap"
    _id = "HashMap"  # CMC 2024-03-03 maybe this would be better as repr(self)

    _equality_attrs = ("key_type", "value_type")

    # disallow everything but storage or transient
    _invalid_locations = (
        DataLocation.UNSET,
        DataLocation.CALLDATA,
        DataLocation.CODE,
        DataLocation.MEMORY,
    )

    def __repr__(self):
        return f"HashMap[{self.key_type}, {self.value_type}]"

    # TODO not sure this is used?
    def compare_type(self, other):
        if isinstance(other, BottomT):
            return True
        return (
            super().compare_type(other)
            and self.key_type == other.key_type
            and self.value_type == other.value_type
        )

    def get_subscripted_type(self, node):
        return self.value_type

    @classmethod
    def from_annotation(cls, node: vy_ast.Subscript) -> "HashMapT":
        if (
            not isinstance(node, vy_ast.Subscript)
        ):
            raise StructureException(
                (
                    "HashMap must be defined with a key type and a value type, "
                    "e.g. my_hashmap: HashMap[k, v]"
                ),
                node,
            )

        return cls.from_subscript(node.slice)

    @classmethod
    def from_subscript(cls, node: vy_ast.VyperNode) -> "HashMapT":
        """
        Note: `node` should be the slice of a Subscript node !
        """
        if (
            not isinstance(node, vy_ast.Tuple)
            or len(node.elements) != 2
        ):
            raise StructureException(
                (
                    "HashMap must be defined with a key type and a value type, "
                    "e.g. my_hashmap: HashMap[k, v]"
                ),
                node,
            )

        k_ast, v_ast = node.elements
        key_type = type_from_annotation(k_ast)
        if not key_type._as_hashmap_key:
            raise InvalidType("can only use primitive types as HashMap key!", k_ast)

        # TODO: thread through actual location - might also be TRANSIENT
        value_type = type_from_annotation(v_ast, DataLocation.STORAGE)

        return cls(key_type, value_type)


class _SequenceT(_SubscriptableT):
    """
    Private base class for sequence types (i.e., index is an int)

    Arguments
    ---------
    length : int
        Number of items in the type.
    """

    _equality_attrs: tuple = ("value_type", "length")

    _is_array_type: bool = True

    def __init__(self, value_type: VyperType, length: LengthUpperBound):
        if is_bounded_length(length):
            if not 0 <= length < 2**256:
                raise InvalidType("Array length is invalid")

            if length >= 2**64:
                vyper_warn(VyperWarning("Use of large arrays can be unsafe!"))

        super().__init__(UINT256_T, value_type)
        self.length = length

    @property
    def count(self):
        """
        Alias for API compatibility
        """
        return self.length

    def validate_index_type(self, node):
        # TODO break this cycle
        from vyper.semantics.analysis.utils import validate_expected_type

        node = node.reduced()

        if isinstance(node, vy_ast.Int):
            if node.value < 0:
                raise ArrayIndexException("Vyper does not support negative indexing", node)
            if is_bounded_length(self.length) and node.value >= self.length:
                raise ArrayIndexException("Index out of range", node)

        validate_expected_type(node, IntegerT.any())

    def get_subscripted_type(self, node):
        return self.value_type


# override value at `k` with `val`, but inserting it before other keys
# for formatting reasons. besides insertion order, equivalent to
# `{k: val, **xs}`
def _set_first_key(xs: Dict[str, Any], k: str, val: Any) -> dict:
    xs.pop(k, None)
    return {k: val, **xs}


class SArrayT(_SequenceT):
    """
    Static array type
    """

    typeclass = "static_array"

    _id = "$SArray"

    length: int  # narrows type from parent

    def __init__(self, value_type: VyperType, length: int) -> None:
        if length == 0:
            raise InvalidType("Array length is invalid")

        super().__init__(value_type, length)

    def __repr__(self):
        return f"{self.value_type}[{self.length}]"

    @property
    def is_valid_element_type(self):
        # a static array is a valid array element if its value_type is.
        return self.value_type.is_valid_element_type

    @property
    def abi_type(self) -> ABIType:
        return ABI_StaticArray(self.value_type.abi_type, self.length)

    def to_abi_arg(self, name: str = "") -> Dict[str, Any]:
        ret = self.value_type.to_abi_arg()
        # modify the child name in place
        ret["type"] += f"[{self.length}]"
        return _set_first_key(ret, "name", name)

    # TODO rename to `memory_bytes_required`
    @property
    def size_in_bytes(self):
        return self.value_type.size_in_bytes * self.length

    @property
    def subtype(self):
        """
        Alias for API compatibility with codegen
        """
        return self.value_type

    def get_subscripted_type(self, node):
        return self.value_type

    @property
    def has_wildcard(self):
        return self.value_type.has_wildcard

    def resolve_wildcard(self):
        resolved_value = self.value_type.resolve_wildcard()
        if resolved_value is not self.value_type:
            return SArrayT(resolved_value, self.length)
        return self

    def _merge_wildcards(self, other, keep_wildcards):
        assert isinstance(other, SArrayT)
        value_type = self.value_type.merge_wildcards(other.value_type, keep_wildcards)
        return SArrayT(value_type, self.length)

    def compare_type(self, other):
        if isinstance(other, BottomT):
            return True

        if not isinstance(self, type(other)):
            return False
        if self.length != other.length:
            return False
        return self.value_type.compare_type(other.value_type)

    @classmethod
    def from_annotation(cls, node: vy_ast.Subscript) -> "SArrayT":
        if not isinstance(node, vy_ast.Subscript):
            raise StructureException(
                "Arrays must be defined with base type and length, e.g. bool[5]", node
            )

        value_type = type_from_annotation(node.value)

        if not value_type.is_valid_element_type:
            raise StructureException(f"arrays of {value_type} are not allowed!")

        if type_contains_unbounded_sequence(value_type):
            raise StructureException(
                "Static arrays of unbounded sequence types are not supported", node
            )

        # note: validates index
        length = get_index_value(node.slice)

        if length == 0:
            raise InvalidType("Static arrays cannot have a length of 0", node.slice)

        if not is_bounded_length(length):
            raise InvalidType("Static arrays cannot have unbounded length", node.slice)

        return cls(value_type, length)


class DArrayT(_SequenceT):
    """
    Dynamic array type
    """

    typeclass = "dynamic_array"

    _valid_literal = (vy_ast.List,)
    is_valid_element_type = True

    _id = "DynArray"  # CMC 2024-03-03 maybe this would be better as repr(self)

    def __init__(self, value_type: VyperType, length: LengthUpperBound) -> None:
        super().__init__(value_type, length)

        if length is INF and not value_type.has_wildcard:
            self._validate_unbounded_element_size(value_type)

        from vyper.semantics.types.function import MemberFunctionT

        self.add_member("append", MemberFunctionT(self, "append", [self.value_type], None, True))
        self.add_member("pop", MemberFunctionT(self, "pop", [], self.value_type, True))
        # `extend` requires a concrete destination length, so it is resolved
        # lazily in `get_member()` below: bounded receivers get the member
        # type, unbounded receivers a targeted error.

    def get_member(self, key: str, node: vy_ast.VyperNode) -> VyperType:
        if key == "extend":
            if not is_bounded_length(self.length):
                # `extend` needs a concrete destination capacity to check
                # against; an unbounded receiver (e.g. a wildcard-length
                # interface return) must be buffered to a concrete-length
                # variable first.
                assert isinstance(node, vy_ast.Attribute)  # mypy hint
                raise UnknownAttribute(
                    f"{self} has no member 'extend' because its length is unbounded; "
                    f"assign '{node.value.node_source_code}' to a variable with a "
                    "concrete length first",
                    node,
                )

            from vyper.semantics.types.function import MemberFunctionT

            # `extend` accepts a DynArray of any length for the same value type
            any_length = DArrayT(self.value_type, INF)
            return MemberFunctionT(self, "extend", [any_length], None, True)

        if key not in self.members and is_bounded_length(self.length):
            namespace = {**self.members, "extend": None}
            hint = get_levenshtein_error_suggestions(key, namespace, 0.3)
            raise UnknownAttribute(f"{repr(self)} has no member '{key}'.", node, hint=hint)

        return super().get_member(key, node)

    def __repr__(self):
        return f"DynArray[{self.value_type}, {self.length}]"

    @property
    def subtype(self):
        """
        Alias for backwards compatibility.
        """
        return self.value_type

    @property
    def count(self):
        """
        Alias for backwards compatibility.
        """
        return self.length

    @property
    def abi_type(self) -> ABIType:
        return ABI_DynamicArray(self.value_type.abi_type, self.length)

    def to_abi_arg(self, name: str = "") -> Dict[str, Any]:
        ret = self.value_type.to_abi_arg()
        # modify the child name in place.
        ret["type"] += "[]"
        return _set_first_key(ret, "name", name)

    def _addl_dict_fields(self):
        ret = super()._addl_dict_fields()
        ret["length"] = length_to_json(self.length)
        return ret

    # TODO rename me to memory_bytes_required
    @property
    def size_in_bytes(self):
        if self.length is INF:
            raise CodegenPanic("DynArray[..., INF] don't have a size!")
        # one length word + size of the array items; an unbounded element
        # has a fixed inline size, see `member_slot_size`
        return 32 + member_slot_size(self.value_type) * self.length

    @property
    def has_wildcard(self):
        return self.length is WILDCARD or self.value_type.has_wildcard

    @staticmethod
    def _validate_element_has_inline_size(value_type, node=None):
        # an unbounded element has a fixed inline size (see `member_slot_size`); a
        # tuple or static array holding INF has none. `_as_darray` and
        # `SArrayT.from_annotation` reject such annotations, but a wildcard
        # static array element (`DynArray[uint256, ...][2]`) only becomes one
        # when the wildcard resolves to INF
        if type_contains_unbounded_sequence(value_type) and not is_runtime_sizable_type(value_type):
            raise StructureException(
                "DynArray elements cannot contain unbounded sequence types inside aggregate types",
                node,
            )

    @staticmethod
    def _validate_unbounded_element_size(value_type):
        # the memory and ABI sizes of an INF array are computed at runtime as
        # its length times the element's size, and the free memory pointer
        # is bumped by them without an overflow check. capping the element
        # at the limit for static memory keeps those sizes far from 2**256
        # for any length the input can claim.
        size = member_slot_size(value_type)
        if not type_contains_unbounded_sequence(value_type):
            # an element holding INF has a runtime ABI size; the INF
            # sequences inside it are checked when they are constructed
            size = max(size, value_type.abi_type.size_bound())
        limit = 2**64
        if size >= limit:
            raise MemoryAllocationException(
                f"Element type of DynArray[..., INF] takes {size} bytes! "
                f"(limit is {limit} (2**64) bytes)"
            )

    def resolve_wildcard(self):
        resolved_value = self.value_type.resolve_wildcard()
        resolved_length = INF if self.length is WILDCARD else self.length
        self._validate_element_has_inline_size(resolved_value)
        if resolved_value is not self.value_type or resolved_length is not self.length:
            return DArrayT(resolved_value, resolved_length)
        return self

    def _merge_wildcards(self, other, keep_wildcards):
        assert isinstance(other, DArrayT)
        value_type = self.value_type.merge_wildcards(other.value_type, keep_wildcards)
        if keep_wildcards and other.length is WILDCARD:
            return DArrayT(value_type, WILDCARD)
        if not keep_wildcards and self.length is WILDCARD:
            return DArrayT(value_type, other.length)
        return DArrayT(value_type, self.length)

    def _compare_length(self, other):

        # Wildcard matches any length (bidirectional)
        if self.length is WILDCARD or other.length is WILDCARD:
            return True

        if self.length is INF:
            # INF >= INF
            # INF >= n
            return True

        if other.length is INF:
            # n < INF
            return False

        return self.length >= other.length

    def compare_type(self, other):
        if isinstance(other, BottomT):
            return True
        # TODO allow static array to be assigned to dyn array?
        # if not isinstance(other, (DArrayT, SArrayT)):
        if not isinstance(self, type(other)):
            return False

        return self._compare_length(other) and self.value_type.compare_type(other.value_type)

    @classmethod
    def from_annotation(cls, node: vy_ast.Subscript) -> "DArrayT":
        # common error message, different ast locations
        err_msg = "DynArray must be defined with base type and max length, e.g. DynArray[bool, 5]"

        if not isinstance(node, vy_ast.Subscript):
            raise StructureException(err_msg, node)

        return cls.from_subscript(node.slice)

    @classmethod
    def from_subscript(cls, node: vy_ast.VyperNode) -> "HashMapT":
        """
        Note: `node` should be the slice of a Subscript node !
        """

        if not isinstance(node, vy_ast.Tuple) or len(node.elements) != 2:
            raise StructureException(err_msg, node)

        length = get_index_value(node.elements[1])

        value_node = node.elements[0]
        value_type = type_from_annotation(value_node)
        if not value_type._as_darray:
            raise StructureException(f"Arrays of {value_type} are not allowed", value_node)

        # a tuple or static array holding INF is rejected by its own annotation
        assert not type_contains_unbounded_sequence(value_type) or is_runtime_sizable_type(
            value_type
        )

        return cls(value_type, length)


class TupleT(VyperType):
    """
    Tuple type definition.

    This class is used to represent multiple return values from functions.
    """

    typeclass = "tuple"

    _equality_attrs = ("member_types",)
    _id = "$Tuple"

    # note: docs say that tuples are not instantiable but they
    # are in fact instantiable and the codegen works. if we
    # wanted to be stricter in the typechecker, we could
    # add _invalid_locations = everything but UNSET and RETURN_VALUE.
    # (we would need to add a DataLocation.RETURN_VALUE in order for
    # tuples to be instantiable as return values but not in memory).
    # _invalid_locations = ...

    def __init__(self, member_types: Tuple[VyperType, ...]) -> None:
        super().__init__()
        for mt in member_types:
            if not mt.is_valid_member_type:
                raise StructureException(f"not a valid tuple member: {mt}")
        self.member_types = tuple(member_types)
        self.key_type = UINT256_T  # API Compatibility

    def __repr__(self):
        if len(self.member_types) == 1:
            (t,) = self.member_types
            return f"({t},)"
        return "(" + ", ".join(f"{t}" for t in self.member_types) + ")"

    def _addl_dict_fields(self):
        ret = {}
        ret["member_types"] = [t.to_dict() for t in self.member_types]
        return ret

    @property
    def length(self):
        return len(self.member_types)

    def tuple_members(self):
        return [v for (_k, v) in self.tuple_items()]

    def tuple_keys(self):
        return [k for (k, _v) in self.tuple_items()]

    def tuple_items(self):
        return list(enumerate(self.member_types))

    @classmethod
    def from_annotation(cls, node: vy_ast.Tuple) -> "TupleT":
        values = node.elements
        types = tuple(type_from_annotation(v) for v in values)
        return cls(types)

    @property
    def abi_type(self) -> ABIType:
        return ABI_Tuple([t.abi_type for t in self.member_types])

    def to_abi_arg(self, name: str = "") -> dict:
        components = [t.to_abi_arg() for t in self.member_types]
        return {"name": name, "type": "tuple", "components": components}

    @property
    def has_wildcard(self):
        return any(m.has_wildcard for m in self.member_types)

    def resolve_wildcard(self):
        resolved = tuple(m.resolve_wildcard() for m in self.member_types)
        if resolved != self.member_types:
            return TupleT(resolved)
        return self

    def _merge_wildcards(self, other, keep_wildcards):
        assert isinstance(other, TupleT)
        member_types = zip(self.member_types, other.member_types, strict=True)
        return TupleT(tuple(x.merge_wildcards(y, keep_wildcards) for x, y in member_types))

    @property
    def size_in_bytes(self):
        return sum(i.size_in_bytes for i in self.member_types)

    def validate_index_type(self, node):
        node = node.reduced()

        if not isinstance(node, vy_ast.Int):
            raise InvalidType("Tuple indexes must be literals", node)
        if node.value < 0:
            raise ArrayIndexException("Vyper does not support negative indexing", node)
        if node.value >= self.length:
            raise ArrayIndexException("Index out of range", node)

    def get_subscripted_type(self, node):
        node = node.reduced()
        return self.member_types[node.value]

    def compare_type(self, other):
        if isinstance(other, BottomT):
            return True
        if not isinstance(self, type(other)):
            return False
        if self.length != other.length:
            return False
        return all(a.compare_type(b) for (a, b) in zip(self.member_types, other.member_types))
