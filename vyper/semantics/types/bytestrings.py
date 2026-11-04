from vyper import ast as vy_ast
from vyper.abi_types import ABI_Bytes, ABI_String, ABIType
from vyper.exceptions import (
    CodegenPanic,
    InvalidType,
    StructureException,
    UnexpectedNodeType,
    UnexpectedValue,
)
from vyper.semantics.types.base import BottomT, VyperType
from vyper.semantics.types.infinity import INF, WILDCARD, LengthUpperBound, length_to_json
from vyper.semantics.types.utils import get_index_value
from vyper.utils import ceil32


class _BytestringT(VyperType):
    """
    Private base class for single-value types which occupy multiple memory slots
    and where a maximum length must be given via a subscript (string, bytes).

    Attributes
    ----------
    _length : LengthUpperBound
        The maximum allowable length of the data within the type, where INF represents infinity
        and WILDCARD provides a loophole for interfaces.
    """

    # this is a carveout because currently we allow dynamic arrays of
    # bytestrings, but not static arrays of bytestrings
    _as_darray = True
    _as_hashmap_key = True
    _equality_attrs = ("_length",)
    _is_bytestring: bool = True

    def __init__(self, length: LengthUpperBound) -> None:
        super().__init__()

        self._length = length

    def __repr__(self):
        return f"{self._id}[{self.length}]"

    def _addl_dict_fields(self):
        return {"length": length_to_json(self.length)}

    @property
    def length(self) -> LengthUpperBound:
        """
        Property method used to check the length of a type.
        """
        return self._length

    @property
    def maxlen(self):
        """
        Alias for backwards compatibility.
        """
        return self.length

    def validate_literal(self, node: vy_ast.Constant) -> None:
        super().validate_literal(node)

        # incorrect length
        assert len(node.value) == self.length

    @property
    def size_in_bytes(self):
        # the first slot (32 bytes) stores the actual length, and then we reserve
        # enough additional slots to store the data if it uses the max available length
        # because this data type is single-bytes, we make it so it takes the max 32 byte
        # boundary as it's size, instead of giving it a size that is not cleanly divisible by 32

        if self.length is INF:
            raise CodegenPanic("Bytes[INF] and String[INF] don't have a size!")

        return 32 + ceil32(self.length)

    @property
    def has_wildcard(self):
        return self.length is WILDCARD

    def resolve_wildcard(self):
        if self.length is WILDCARD:
            return type(self)(INF)
        return self

    def compare_type(self, other):
        if isinstance(other, BottomT):
            return True

        if not super().compare_type(other):
            return False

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

        return self._length >= other._length

    def _merge_wildcards(self, other, keep_wildcards):
        assert isinstance(other, type(self))
        if keep_wildcards:
            return other if other.has_wildcard else self
        return other if self.has_wildcard else self

    @classmethod
    def from_annotation(cls, node: vy_ast.VyperNode) -> "_BytestringT":
        if not isinstance(node, vy_ast.Subscript):
            raise StructureException(
                f"Cannot declare {cls._id} type without a maximum length, e.g. {cls._id}[5]", node
            )

        if node.get("value.id") != cls._id:
            raise UnexpectedValue("Node id does not match type name")

        return cls.from_subscript(node.slice)

    @classmethod
    def from_subscript(cls, node: vy_ast.VyperNode) -> "_BytestringT":
        """
        Note: `node` should be the slice of a Subscript node !
        """

        length = get_index_value(node)

        if length == 0:
            raise InvalidType(f"{cls._id} cannot have length of 0", node)

        return cls(length)

    @classmethod
    def from_literal(cls, node: vy_ast.Constant) -> "_BytestringT":
        if not isinstance(node, cls._valid_literal):
            raise UnexpectedNodeType(f"Not a {cls._id}: {node}")
        return cls(len(node.value))


class BytesT(_BytestringT):
    typeclass = "bytes"

    _id = "Bytes"
    _valid_literal = (vy_ast.Bytes, vy_ast.HexBytes)

    @property
    def abi_type(self) -> ABIType:
        return ABI_Bytes(self.length)


class StringT(_BytestringT):
    typeclass = "string"

    _id = "String"
    _valid_literal = (vy_ast.Str,)

    @property
    def abi_type(self) -> ABIType:
        return ABI_String(self.length)
