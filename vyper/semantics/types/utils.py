from vyper import ast as vy_ast
from vyper.compiler.input_bundle import BUILTIN
from vyper.compiler.settings import get_global_settings
from vyper.exceptions import (
    ArrayIndexException,
    CompilerPanic,
    FeatureException,
    InstantiationException,
    InvalidReference,
    InvalidType,
    StructureException,
    UndeclaredDefinition,
    UnknownType,
    VyperException,
)
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.namespace import get_namespace
from vyper.semantics.types.base import TYPE_T, BottomT, TypeConstructor, VyperType
from vyper.semantics.types.infinity import (
    INF,
    WILDCARD,
    LengthUpperBound,
    is_unbounded_sequence_type,
)
from vyper.utils import POINTER_CELL_SIZE

# TODO maybe this should be merged with .types/base.py


def member_slot_size(typ: VyperType) -> int:
    """Return the bytes a struct member or array element occupies inline in
    its container: a pointer cell for an unbounded sequence, otherwise the
    value.
    """
    if is_unbounded_sequence_type(typ):
        return POINTER_CELL_SIZE
    return typ.size_in_bytes


def type_from_abi(abi_type: dict) -> VyperType:
    """
    Return a type object from an ABI type definition.

    Arguments
    ---------
    abi_type : dict
       A type definition taken from the `input` or `output` field of an ABI.

    Returns
    -------
    BaseTypeDefinition
        Type definition object.
    """
    type_string = abi_type["type"]
    if type_string == "int168" and abi_type.get("internalType") == "decimal":
        type_string = "decimal"
    if type_string in ("string", "bytes"):
        type_string = type_string.capitalize()

    namespace = get_namespace()

    if "[" in type_string:
        # handle dynarrays, static arrays
        value_type_string, length_str = type_string.rsplit("[", maxsplit=1)
        try:
            length = int(length_str.rstrip("]"))
        except ValueError:
            raise UnknownType(f"ABI type has an invalid length: {type_string}") from None
        try:
            value_type = type_from_abi({"type": value_type_string})
        except UnknownType:
            raise UnknownType(f"ABI contains unknown type: {type_string}") from None
        try:
            from vyper.semantics.types.subscriptable import SArrayT

            return SArrayT(value_type, length)
        except InvalidType:
            raise UnknownType(f"ABI contains unknown type: {type_string}") from None

    else:
        try:
            t = namespace[type_string]
            if type_string in ("Bytes", "String"):
                # special handling for bytes, string, since
                # the type ctor is in the namespace instead of a concrete type.
                return t(WILDCARD)
            return t
        except KeyError:
            raise UnknownType(f"ABI contains unknown type: {type_string}") from None


def _check_annotation_shape(node: vy_ast.VyperNode) -> bool:
    """
    Check the shape of the node is "type-like"

    For example `a + b` can never be a type, no matter what `a` and `b` are
    Allows us to provide a better error message
    """
    # cursed import cycle
    from vyper.semantics.analysis.utils import get_exact_type_from_node

    if isinstance(node, vy_ast.Tuple):
        return all(_check_annotation_shape(element) for element in node.elements)

    elif isinstance(node, vy_ast.Subscript):
        return _check_annotation_shape(node.value)

    elif isinstance(node, vy_ast.Attribute):
        try:
            base_t = get_exact_type_from_node(node.value, allow_type_exprs=True)
        except (UndeclaredDefinition, InvalidReference):
            # not even a valid reference
            return False

        # unwrap interfaces
        if isinstance(base_t, TYPE_T):
            base_t = base_t.typedef

        return base_t._attribute_in_annotation

    elif isinstance(node, vy_ast.Name):
        return True

    else:
        return False


def type_from_annotation(
    node: vy_ast.VyperNode, location: DataLocation = DataLocation.UNSET
) -> VyperType:
    """
    Return a type object for the given AST node after validating its location.

    Arguments
    ---------
    node: VyperNode
        Vyper ast node from the `annotation` member of a `VariableDecl` or `AnnAssign` node.

    Returns
    -------
    VyperType
        Type definition object.
    """

    # Cursed import cycle
    from vyper.semantics.analysis.utils import get_exact_type_from_node

    err_msg = f"'{node.node_source_code}' is not a type!"

    valid_shape = _check_annotation_shape(node)

    # get a better error message by checking if it could even be a type
    if not valid_shape:
        raise InvalidType(err_msg, node)

    _typ = get_exact_type_from_node(node, allow_type_exprs=True)

    if isinstance(_typ, TypeConstructor):
        _cls = _typ.constructor

        # cursed dependency cycle
        from vyper.semantics.types.bytestrings import _BytestringT
        from vyper.semantics.types.subscriptable import DArrayT, HashMapT

        # TODO: This code being here probably makes the code over there dead, investigate and remove

        if issubclass(_cls, _BytestringT):
            raise StructureException(
                f"Cannot declare {_cls._id} type without a maximum length, e.g. {_cls._id}[5]", node
            )

        if issubclass(_cls, HashMapT):
            raise StructureException(
                (
                    "HashMap must be defined with a key type and a value type, "
                    "e.g. my_hashmap: HashMap[k, v]"
                ),
                node,
            )

        if issubclass(_cls, DArrayT):
            raise StructureException(
                "DynArray must be defined with base type and max length, e.g. DynArray[bool, 5]",
                node,
            )

        raise CompilerPanic("unreachable")  # pragma: nocover

    # cursed dependency cycle
    from vyper.semantics.types.module import ModuleT

    if isinstance(_typ, ModuleT):
        typ = _typ
    elif isinstance(_typ, TYPE_T):
        typ = _typ.typedef
    else:
        raise InvalidType(err_msg, node)

    if location in typ._invalid_locations:
        location_str = "" if location is DataLocation.UNSET else f"in {location.name.lower()}"
        raise InstantiationException(f"{typ} is not instantiable {location_str}", node)

    # TODO: cursed import cycle!
    from vyper.semantics.types.primitives import DecimalT

    # Gate uses of decimal outside of built-ins behind a flag
    if isinstance(typ, DecimalT) and node.module_node.source_id != BUILTIN:
        # is there a better place to put this check?
        settings = get_global_settings()
        if settings and not settings.get_enable_decimals():
            raise FeatureException("decimals are not allowed unless `--enable-decimals` is set")

    if isinstance(typ, BottomT):
        raise InvalidType("`Never` is not allowed in user programs.", node)

    return typ


def get_index_value(node: vy_ast.VyperNode) -> LengthUpperBound:
    """
    Return the literal value for a `Subscript` index.

    Arguments
    ---------
    node: vy_ast.VyperNode
        Vyper ast node from the `slice` member of a Subscript node.

    Returns
    -------
    LengthUpperBound
        Either an integer, INF or Wildcard (for `...`)
    """
    # this is imported to improve error messages
    # TODO: revisit this!
    from vyper.semantics.analysis.utils import get_possible_types_from_node

    if isinstance(node, vy_ast.Ellipsis):
        # module_node gives the module for the file, we need to check for inline interfaces as well
        in_interface = node.module_node.is_interface or node.get_ancestor(vy_ast.InterfaceDef)
        if not in_interface:
            raise InvalidType("Wildcard length is only allowed in interfaces", node)
        return WILDCARD

    size_expr = node
    node = node.reduced()

    # TODO: Maybe instead check that get_possible_types_from_node(node) is _Inf ?
    if isinstance(node, vy_ast.Name) and node.id == "INF":
        return INF

    if not isinstance(node, vy_ast.Int):
        # even though the subscript is an invalid type, first check if it's a valid _something_
        # this gives a more accurate error in case of e.g. a typo in a constant variable name
        try:
            get_possible_types_from_node(node)
        except (StructureException, InvalidReference):
            # StructureException is a very broad error, better to raise InvalidType in this case.
            # InvalidReference is raised for a parameterized type name (e.g. `Bytes[String]`),
            # which is the same user mistake as `Bytes[uint256]` and wants the same message.
            pass
        raise InvalidType("Subscript must be a literal integer", node)

    if node.value < 0:
        raise ArrayIndexException("Subscript must be at least 0", node)

    try:
        check_size_expr(size_expr)
    except UndeclaredDefinition:
        # the size folded, so every name in it exists, but a module
        # constant declared later in the module is not in the namespace
        # until the module's declarations are loaded; the module analyzer
        # checks the expression then.
        deferred = size_expr.module_node._metadata.get("deferred_size_exprs")
        if deferred is None:
            raise
        deferred.append(size_expr)

    return node.value


def check_size_expr(node: vy_ast.VyperNode) -> None:
    """
    Type-check the size expression of a type annotation: it must type-check
    as the value of an integer constant of some type. Constant folding works
    on unbounded integers, so the folded size alone can hide an overflow in
    an intermediate value (e.g. `(1 << 256) >> 255`).
    """
    from vyper.semantics.analysis.local import ExprVisitor
    from vyper.semantics.analysis.utils import get_possible_types_from_node

    # typed constants and builtins have only their own type; literals can
    # have any integer type, e.g. `(1 - 2) + 3` checks as int256 only
    errors = []
    for typ in get_possible_types_from_node(node):
        try:
            ExprVisitor().visit(node, typ)
            return
        except VyperException as e:
            errors.append(e)
    raise errors[0]
