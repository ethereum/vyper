from . import primitives, subscriptable, user
from .base import INF_T, TYPE_T, VOID_TYPE, BottomT, KwargSettings, VyperType, is_type_t, map_void
from .bytestrings import BytesT, StringT, _BytestringT
from .function import BuiltinFunctionT, ContractFunctionT, MemberFunctionT
from .infinity import (
    INF,
    WILDCARD,
    LengthUpperBound,
    is_bounded_length,
    is_pointer_cell_struct_type,
    is_runtime_sizable_type,
    is_supported_unbounded_tuple_type,
    is_unbounded_bytestring_type,
    is_unbounded_dynarray_type,
    is_unbounded_sequence_type,
    type_contains_unbounded_sequence,
)
from .module import InterfaceT, ModuleT
from .primitives import AddressT, BoolT, BytesM_T, DecimalT, IntegerT, SelfT
from .subscriptable import DArrayT, HashMapT, SArrayT, TupleT
from .user import ErrorT, EventT, FlagT, StructT


def _get_primitive_types():
    res = [BoolT(), DecimalT(), BottomT()]

    res.extend(IntegerT.all())
    res.extend(BytesM_T.all())

    # order of the types matters!
    # parsing of literal hex: prefer address over bytes20
    res.append(AddressT())

    # note: since bytestrings are parametrizable, the *class* objects
    # are in the namespace instead of concrete type objects.
    res.extend([BytesT, StringT])

    ret = {t._id: t for t in res}
    ret.update(_get_sequence_types())

    return ret


def _get_sequence_types():
    # since these guys are parametrizable, the *class* objects
    # are in the namespace instead of concrete type objects.

    res = [HashMapT, DArrayT]

    ret = {t._id: t for t in res}

    # (static) arrays and tuples are special types which don't show up
    # in the type annotation itself.
    # since we don't have special handling of annotations in the parser,
    # break a dependency cycle by injecting these into the namespace with
    # mangled names (that no user can create).
    ret["$SArrayT"] = SArrayT
    ret["$TupleT"] = TupleT

    return ret


# TODO: Rename this, since it also contains sequence types, so smth like "BUILTIN_TYPES"
# note: it might be good to make this a frozen dict of some sort
PRIMITIVE_TYPES = _get_primitive_types()
