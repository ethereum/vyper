import json

import pytest

from vyper import ast as vy_ast
from vyper import compiler
from vyper.compiler.settings import Settings
from vyper.exceptions import (
    InvalidType,
    StateAccessViolation,
    StructureException,
    TypeMismatch,
    UndeclaredDefinition,
)
from vyper.semantics.types import (
    INF,
    AddressT,
    BoolT,
    BytesT,
    DArrayT,
    SArrayT,
    StringT,
    StructT,
    TupleT,
)
from vyper.semantics.types.infinity import (
    WILDCARD,
    Inf,
    Wildcard,
    is_runtime_sizable_return_type,
    is_runtime_sizable_type,
    is_supported_unbounded_tuple_type,
)
from vyper.semantics.types.shortcuts import UINT256_T
from vyper.semantics.types.utils import type_from_annotation


def test_inf_singleton():
    assert INF is Inf.INF


def test_inf_repr():
    assert repr(INF) == "INF"
    assert repr(BytesT(INF)) == "Bytes[INF]"
    assert repr(StringT(INF)) == "String[INF]"


def test_dynarray_inf_repr():
    assert repr(DArrayT(UINT256_T, INF)) == "DynArray[uint256, INF]"


def test_valid_subtyping():
    # INF >= n (unbounded accepts bounded)
    assert BytesT(INF).compare_type(BytesT(10))
    assert StringT(INF).compare_type(StringT(10))
    # INF >= INF
    assert BytesT(INF).compare_type(BytesT(INF))
    assert StringT(INF).compare_type(StringT(INF))


def test_dynarray_valid_subtyping():
    # INF >= n (unbounded accepts bounded)
    assert DArrayT(UINT256_T, INF).compare_type(DArrayT(UINT256_T, 10))
    # INF >= INF
    assert DArrayT(UINT256_T, INF).compare_type(DArrayT(UINT256_T, INF))


def test_invalid_subtyping():
    # n < INF (bounded doesn't accept unbounded)
    assert not BytesT(10).compare_type(BytesT(INF))
    assert not StringT(10).compare_type(StringT(INF))


def test_dynarray_invalid_subtyping():
    # n < INF (bounded doesn't accept unbounded)
    assert not DArrayT(UINT256_T, 10).compare_type(DArrayT(UINT256_T, INF))


def test_from_annotation_inf(build_node):
    node = build_node("Bytes[INF]")
    t = type_from_annotation(node)
    assert t.length is INF
    assert isinstance(t, BytesT)

    node = build_node("String[INF]")
    t = type_from_annotation(node)
    assert t.length is INF
    assert isinstance(t, StringT)


def test_dynarray_from_annotation_inf(build_node):
    node = build_node("DynArray[uint256, INF]")
    t = type_from_annotation(node)
    assert t.length is INF
    assert isinstance(t, DArrayT)
    assert t.value_type == UINT256_T


def test_runtime_sizable_predicates():
    batch = StructT("Batch", {"owner": AddressT(), "values": DArrayT(UINT256_T, INF)})
    outer = StructT("Outer", {"tag": UINT256_T, "inner": batch})
    holder = StructT("Holder", {"batches": DArrayT(batch, 5)})

    assert is_runtime_sizable_type(UINT256_T)
    assert is_runtime_sizable_type(BytesT(INF))
    assert is_runtime_sizable_type(DArrayT(BytesT(512), INF))
    assert is_runtime_sizable_type(batch)
    assert is_runtime_sizable_type(outer)
    # the elements keep a compile-time stride; the array is sized element by element
    assert is_runtime_sizable_type(DArrayT(batch, 3))
    assert is_runtime_sizable_type(DArrayT(batch, INF))
    assert is_runtime_sizable_type(holder)
    assert is_runtime_sizable_type(DArrayT(holder, 2))
    # unbounded elements, under a bounded or unbounded array, and nested
    assert is_runtime_sizable_type(DArrayT(BytesT(INF), 3))
    assert is_runtime_sizable_type(DArrayT(BytesT(INF), INF))
    assert is_runtime_sizable_type(DArrayT(DArrayT(BytesT(INF), INF), INF))
    # a tuple frame exists only as a return value
    assert not is_runtime_sizable_type(TupleT((BytesT(INF), UINT256_T)))
    assert is_runtime_sizable_return_type(TupleT((BytesT(INF), UINT256_T)))
    assert not is_runtime_sizable_return_type(TupleT((batch, UINT256_T)))
    assert not is_runtime_sizable_return_type(TupleT((DArrayT(batch, INF), UINT256_T)))
    assert is_runtime_sizable_return_type(DArrayT(batch, INF))

    # a frame slot holds one payload pointer
    assert is_supported_unbounded_tuple_type(TupleT((DArrayT(UINT256_T, INF),)))
    assert is_supported_unbounded_tuple_type(TupleT((DArrayT(BytesT(512), INF),)))
    assert not is_supported_unbounded_tuple_type(TupleT((DArrayT(batch, INF),)))
    assert not is_supported_unbounded_tuple_type(TupleT((batch,)))

    # a static array holding INF has no memory layout
    assert not is_runtime_sizable_type(SArrayT(BytesT(INF), 2))
    assert not is_runtime_sizable_return_type(SArrayT(BytesT(INF), 2))


def test_wildcard_singleton():
    assert WILDCARD is Wildcard.WILDCARD


def test_wildcard_repr():
    assert repr(WILDCARD) == "..."
    assert repr(BytesT(WILDCARD)) == "Bytes[...]"
    assert repr(StringT(WILDCARD)) == "String[...]"
    assert repr(DArrayT(UINT256_T, WILDCARD)) == "DynArray[uint256, ...]"


def test_wildcard_from_annotation(build_node):
    node = build_node("Bytes[...]", is_interface=True)
    t = type_from_annotation(node)
    assert t.length is WILDCARD
    assert isinstance(t, BytesT)

    node = build_node("String[...]", is_interface=True)
    t = type_from_annotation(node)
    assert t.length is WILDCARD
    assert isinstance(t, StringT)


def test_dynarray_wildcard_from_annotation(build_node):
    node = build_node("DynArray[uint256, ...]", is_interface=True)
    t = type_from_annotation(node)
    assert t.length is WILDCARD
    assert isinstance(t, DArrayT)
    assert t.value_type == UINT256_T


def test_wildcard_rejected_outside_interface(build_node):
    with pytest.raises(InvalidType) as e:
        type_from_annotation(build_node("Bytes[...]"))
    assert e.value.message == "Wildcard length is only allowed in interfaces"

    with pytest.raises(InvalidType) as e:
        type_from_annotation(build_node("String[...]"))
    assert e.value.message == "Wildcard length is only allowed in interfaces"

    with pytest.raises(InvalidType) as e:
        type_from_annotation(build_node("DynArray[uint256, ...]"))
    assert e.value.message == "Wildcard length is only allowed in interfaces"


@pytest.mark.parametrize(
    "member_type",
    [
        "Bytes[...]",
        "String[...]",
        "DynArray[uint256, ...]",
        "DynArray[Bytes[...], 5]",
        "DynArray[Bytes[...], ...]",
        "DynArray[DynArray[uint256, ...], 5]",
        "DynArray[uint256, ...][2]",
        "(uint256, Bytes[...])",
    ],
)
def test_interface_struct_rejects_wildcard_member(make_input_bundle, member_type):
    interface = f"""
struct S:
    xs: {member_type}
    """
    input_bundle = make_input_bundle({"IW.vyi": interface})

    # Reject the declaration even when the struct is never instantiated.
    with pytest.raises(InvalidType) as e:
        compiler.compile_code("import IW", input_bundle=input_bundle)
    assert e.value.message == "Wildcard length is not allowed in struct members"
    assert e.value.annotations[0].node_source_code == member_type


def test_interface_wildcard_of_struct_allowed(make_input_bundle):
    # the wildcard wraps the struct, so it is not in a struct member
    interface = """
struct S:
    x: uint256

@external
def foo(xs: DynArray[S, ...]): ...
    """
    code = """
import IW

@external
def f(a: address):
    extcall IW(a).foo([IW.S(x=1)])
    """
    input_bundle = make_input_bundle({"IW.vyi": interface})
    compiler.compile_code(code, input_bundle=input_bundle)


def test_wildcard_subtyping():
    # Wildcard matches anything bidirectionally
    assert BytesT(WILDCARD).compare_type(BytesT(10))
    assert BytesT(10).compare_type(BytesT(WILDCARD))
    assert BytesT(WILDCARD).compare_type(BytesT(INF))
    assert BytesT(INF).compare_type(BytesT(WILDCARD))
    assert BytesT(WILDCARD).compare_type(BytesT(WILDCARD))

    assert StringT(WILDCARD).compare_type(StringT(10))
    assert StringT(10).compare_type(StringT(WILDCARD))


def test_dynarray_wildcard_subtyping():
    assert DArrayT(UINT256_T, WILDCARD).compare_type(DArrayT(UINT256_T, 10))
    assert DArrayT(UINT256_T, 10).compare_type(DArrayT(UINT256_T, WILDCARD))
    assert DArrayT(UINT256_T, WILDCARD).compare_type(DArrayT(UINT256_T, INF))
    assert DArrayT(UINT256_T, INF).compare_type(DArrayT(UINT256_T, WILDCARD))


def test_wildcard_not_equal_to_inf():
    # WILDCARD and INF are distinct
    assert BytesT(WILDCARD) != BytesT(INF)
    assert StringT(WILDCARD) != StringT(INF)
    assert DArrayT(UINT256_T, WILDCARD) != DArrayT(UINT256_T, INF)


fail_list = [
    # lowercase inf is not recognized (INF is the correct identifier)
    (
        """
@external
def foo(x: Bytes[inf]):
    pass
    """,
        UndeclaredDefinition,
    ),
    # lowercase inf in DynArray
    (
        """
@external
def foo(x: DynArray[uint256, inf]):
    pass
    """,
        UndeclaredDefinition,
    ),
    # INF in arithmetic (invalid) - TypeMismatch for arithmetic operations
    (
        """
@external
def foo(x: Bytes[INF + 1]):
    pass
    """,
        TypeMismatch,
    ),
    # INF subtraction (invalid)
    (
        """
@external
def foo(x: Bytes[INF - 1]):
    pass
    """,
        TypeMismatch,
    ),
    # DynArray INF addition (invalid)
    (
        """
@external
def foo(x: DynArray[uint256, INF + 1]):
    pass
    """,
        TypeMismatch,
    ),
    # DynArray INF subtraction (invalid)
    (
        """
@external
def foo(x: DynArray[uint256, INF - 1]):
    pass
    """,
        TypeMismatch,
    ),
    # INF as a value expression
    (
        """
@external
def foo():
    x: uint256 = INF
    """,
        TypeMismatch,
    ),
    # INF in a return statement
    (
        """
@external
def foo() -> uint256:
    return INF
    """,
        TypeMismatch,
    ),
    # INF as a constant value
    (
        """
X: constant(uint256) = INF
    """,
        TypeMismatch,
    ),
    # INF as a function argument
    (
        """
@internal
def bar(x: uint256):
    pass

@external
def foo():
    self.bar(INF)
    """,
        TypeMismatch,
    ),
    # INF as a default parameter value
    (
        """
@external
def foo(x: uint256 = INF):
    pass
    """,
        TypeMismatch,
    ),
    # INF cannot be used as a static array length
    (
        """
@external
def foo(x: uint256[INF]):
    pass
    """,
        InvalidType,
    ),
    # Ellipsis cannot be used as a static array length
    (
        """
@external
def foo(x: uint256[...]):
    pass
    """,
        InvalidType,
    ),
    # Ellipsis is only allowed in interfaces, not in regular functions
    (
        """
@external
def foo(x: Bytes[...]):
    pass
    """,
        InvalidType,
    ),
    # Ellipsis return type not allowed outside interfaces
    (
        """
@external
def foo() -> Bytes[...]:
    return b""
    """,
        InvalidType,
    ),
    # Ellipsis in state variable not allowed
    (
        """
x: Bytes[...]
    """,
        InvalidType,
    ),
    # A struct member may be an unbounded sequence, but not contain one
    (
        """
struct S:
    x: (Bytes[INF], uint256)
    """,
        StructureException,
    ),
    # Unbounded sequence types are not supported inside static arrays
    (
        """
@external
def foo(x: DynArray[uint256, INF][2]):
    pass
    """,
        StructureException,
    ),
    (
        """
@external
def foo(x: Bytes[INF][3]):
    pass
    """,
        StructureException,
    ),
    # Unbounded sequence types are not supported in HashMap keys
    (
        """
a: HashMap[Bytes[INF], uint256]
    """,
        StructureException,
    ),
    (
        """
a: HashMap[String[INF], uint256]
    """,
        StructureException,
    ),
    (
        """
a: HashMap[uint256, HashMap[Bytes[INF], uint256]]
    """,
        StructureException,
    ),
    # Unbounded sequence types are not supported in HashMap values
    (
        """
a: HashMap[uint256, Bytes[INF]]
    """,
        StructureException,
    ),
    # Nested unbounded sequence types are not supported inside tuples.
    (
        """
@external
def foo(x: (Bytes[INF], uint256)) -> uint256:
    return x[1]
    """,
        StructureException,
    ),
    (
        """
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    y: (Bytes[INF], uint256) = (x, 1)
    return y[0]
    """,
        StructureException,
    ),
    (
        """
@external
def foo(x: Bytes[INF]) -> ((Bytes[INF],), uint256):
    return (x,), 1
    """,
        StructureException,
    ),
    (
        """
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return abi_encode((x,))
    """,
        StructureException,
    ),
    (
        """
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return abi_decode(x, (Bytes[INF],), unwrap_tuple=False)[0]
    """,
        StructureException,
    ),
    (
        """
C: constant(((Bytes[INF],), uint256)) = ((b"abc",), 1)

@external
def foo() -> Bytes[INF]:
    return C[0][0]
    """,
        StructureException,
    ),
    (
        """
interface I:
    def foo(x: (Bytes[INF], uint256)) -> uint256: view
    """,
        StructureException,
    ),
    (
        """
interface I:
    def foo() -> ((Bytes[INF],), uint256): view
    """,
        StructureException,
    ),
]


@pytest.mark.parametrize("bad_code,exc", fail_list)
def test_inf_fail(bad_code, exc):
    with pytest.raises(exc):
        compiler.compile_code(bad_code)


# events and custom errors are only ever ABI-encoded into a buffer, like
# external INF returns, so their top-level members may be unbounded
@pytest.mark.parametrize(
    "code",
    [
        """
event E:
    x: Bytes[INF]
    """,
        """
event E:
    x: String[INF]
    """,
        """
event E:
    x: indexed(Bytes[INF])
    """,
        """
event E:
    x: indexed(String[INF])
    """,
        """
event E:
    x: DynArray[uint256, INF]
    """,
        """
error E:
    x: Bytes[INF]
    """,
        """
error E:
    x: DynArray[uint256, INF]
    """,
    ],
)
def test_inf_event_and_error_members(compile_inf_code, code):
    compile_inf_code(code)


@pytest.mark.parametrize(
    "code",
    [
        """
event E:
    x: Bytes[10]

@external
def emit(x: Bytes[INF]):
    log E(x=x)
    """,
        """
error E:
    x: Bytes[10]

@external
def boom(x: Bytes[INF]):
    raise E(x=x)
    """,
    ],
)
def test_bounded_event_and_error_members_reject_inf_arg(code):
    with pytest.raises(TypeMismatch) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    assert e.value.message == "Given reference has type Bytes[INF], expected Bytes[10]"


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            """
event E:
    x: (Bytes[INF], uint256)
            """,
            "Event members cannot contain unbounded sequence types inside aggregate types",
        ),
        (
            """
error Oops:
    x: (Bytes[INF], uint256)
            """,
            "Custom error members cannot contain unbounded sequence types inside aggregate types",
        ),
    ],
)
def test_event_and_error_members_reject_nested_inf(code, message):
    # tuples are the only aggregate whose INF members survive type
    # construction; static and dynamic arrays reject them earlier
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code)
    assert e.value.message == message


def test_event_rejects_nested_inf_list_arg():
    code = """
event E:
    xs: DynArray[Bytes[10], 3]

@external
def emit(x: Bytes[INF]):
    log E(xs=[x])
    """
    with pytest.raises(TypeMismatch) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    assert e.value.message == (
        "Expected DynArray[Bytes[10], 3] but literal can only be cast as "
        "Bytes[INF][1] or DynArray[Bytes[INF], 1]."
    )


@pytest.mark.parametrize(
    "code",
    [
        "a: Bytes[INF]",
        "a: String[INF]",
        "a: DynArray[uint256, INF]",
        "a: transient(Bytes[INF])",
        "a: transient(String[INF])",
        "a: transient(DynArray[uint256, INF])",
        """
a: immutable(Bytes[INF])

@deploy
def __init__():
    a = b""
        """,
        """
a: immutable(String[INF])

@deploy
def __init__():
    a = ""
        """,
        """
a: immutable(DynArray[uint256, INF])

@deploy
def __init__():
    a = []
        """,
    ],
)
def test_inf_module_variable_locations_rejected(code):
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    assert e.value.message == "Module variables cannot use unbounded sequence types"


@pytest.mark.parametrize(
    ("typ", "abi_type"),
    [
        ("DynArray[Bytes[10], INF]", "bytes[]"),
        ("DynArray[String[10], INF]", "string[]"),
        ("DynArray[DynArray[uint256, 3], INF]", "uint256[][]"),
    ],
)
def test_inf_dynarray_abi_dynamic_elements_accepted(typ, abi_type):
    # bounded but ABI-dynamic element types are allowed in DynArray[..., INF]
    code = f"""
@external
def foo(x: {typ}) -> {typ}:
    return x
    """
    out = compiler.compile_code(
        code, output_formats=["abi"], settings=Settings(experimental_codegen=True)
    )
    (fn,) = out["abi"]
    assert fn["inputs"][0]["type"] == abi_type
    assert fn["outputs"][0]["type"] == abi_type


@pytest.mark.parametrize(
    "code",
    [
        """
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return abi_encode(x)
        """,
        """
@external
def foo(code: Bytes[INF]) -> address:
    return raw_create(code)
        """,
        """
@external
def foo(target: address, x: Bytes[INF]) -> address:
    return create_from_blueprint(target, x)
        """,
        """
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return abi_decode(x, Bytes[INF])
        """,
        """
@external
def foo(x: Bytes[INF]):
    print(x)
        """,
    ],
)
def test_inf_builtin_args(compile_inf_code, code):
    compile_inf_code(code)


def test_inf_print_rejects_nested_arg():
    code = """
@external
def foo(x: Bytes[INF]):
    print((x,))
    """
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    message = "Unsupported unbounded sequence nesting in print argument type: (Bytes[INF],)"
    assert e.value.message == message
    assert e.value.annotations[0].node_source_code == "(x,)"


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            """
@external
def foo(x: DynArray[uint256, INF]) -> Bytes[INF]:
    return convert(x, Bytes[INF])
        """,
            "Can't convert DynArray[uint256, INF] to Bytes[INF]",
        ),
        (
            """
@external
def foo(x: DynArray[uint256, 5]) -> Bytes[INF]:
    return convert(x, Bytes[INF])
        """,
            "Can't convert DynArray[uint256, 5] to Bytes[INF]",
        ),
        (
            """
@external
def foo(x: uint256) -> DynArray[uint256, INF]:
    return convert(x, DynArray[uint256, INF])
        """,
            "Can't convert uint256 to DynArray[uint256, INF]",
        ),
        (
            """
@external
def foo(x: uint256) -> DynArray[uint256, 5]:
    return convert(x, DynArray[uint256, 5])
        """,
            "Can't convert uint256 to DynArray[uint256, 5]",
        ),
    ],
)
def test_convert_rejects_dynarray_source_or_target(code, message):
    with pytest.raises(TypeMismatch) as e:
        compiler.compile_code(code)
    assert e.value.message == message


@pytest.mark.parametrize(
    "code",
    [
        """
@external
def foo(x: Bytes[INF]) -> uint256:
    return convert(x, uint256)
        """,
        """
@external
def foo(x: String[INF]) -> Bytes[INF]:
    return convert(x, Bytes[INF])
        """,
        """
@external
def foo() -> uint256:
    return convert(msg.data, uint256)
        """,
    ],
)
def test_inf_convert(compile_inf_code, code):
    compile_inf_code(code)


@pytest.mark.parametrize(
    "code",
    [
        """
@internal
def _unused(x: Bytes[INF]) -> Bytes[INF]:
    return x

@external
def foo() -> uint256:
    return 1
        """,
        """
@internal
def _unused() -> uint256:
    x: Bytes[INF] = b"abc"
    return 1

@external
def foo() -> uint256:
    return 1
        """,
    ],
)
def test_unused_inf_internal(compile_inf_code, code):
    compile_inf_code(code)


def test_expression_only_inf(compile_inf_code):
    code = """
@external
def foo() -> uint256:
    return len(empty(Bytes[INF]))
    """
    compile_inf_code(code)


@pytest.mark.parametrize(
    "code",
    [
        """
@external
def foo(x: address) -> bytes32:
    return keccak256(x.code)
        """,
        """
@external
def foo(x: address) -> Bytes[32]:
    return raw_call(0x0000000000000000000000000000000000000004, x.code, max_outsize=32)
        """,
        """
interface Foo:
    def f() -> Bytes[...]: view

@external
def bar(a: address) -> uint256:
    return len(staticcall Foo(a).f())
        """,
        """
interface Foo:
    def f() -> Bytes[...]: nonpayable

@external
def bar(a: address) -> Bytes[2]:
    return slice(extcall Foo(a).f(), 0, 2)
        """,
        """
interface Foo:
    def f() -> Bytes[...]: view

@external
def bar(a: address) -> Bytes[2]:
    return slice(staticcall Foo(a).f(), 0, 2)
        """,
    ],
)
def test_inf_valued_expression(compile_inf_code, code):
    compile_inf_code(code)


def test_json_abi_extcall_slice(compile_inf_code, make_input_bundle):
    # bytes returns from JSON ABI interfaces resolve to Bytes[INF] at the
    # call site; legacy codegen has no lowering for the resulting value
    abi = [
        {
            "inputs": [],
            "name": "returns_bytes",
            "outputs": [{"name": "", "type": "bytes"}],
            "stateMutability": "nonpayable",
            "type": "function",
        }
    ]
    code = """
import JSONInterface

@external
def foo(x: JSONInterface) -> Bytes[2]:
    return slice(extcall x.returns_bytes(), 0, 2)
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps(abi)})
    compile_inf_code(code, input_bundle=input_bundle)


@pytest.mark.parametrize(
    "code",
    [
        """
@external
def foo() -> uint256:
    return len(msg.data)
        """,
        """
@external
def foo() -> Bytes[4]:
    return slice(msg.data, 0, 4)
        """,
        """
@external
def foo(x: address) -> Bytes[4]:
    return slice(x.code, 0, 4)
        """,
        """
@external
def foo() -> Bytes[4]:
    return slice(self.code, 0, 4)
        """,
        """
@external
@payable
def foo(target: address) -> Bytes[32]:
    return raw_call(target, msg.data, max_outsize=32)
        """,
    ],
)
def test_adhoc_bytes_sources_allowed_in_legacy(code):
    # msg.data, self.code and <address>.code have special legacy lowerings
    # inside len()/slice()/raw_call() which never materialize an unbounded
    # sequence value
    compiler.compile_code(code, settings=Settings(experimental_codegen=False))


@pytest.mark.parametrize("call_kwargs", ["", ", is_static_call=True", ", is_delegate_call=True"])
@pytest.mark.parametrize("revert_on_failure", [True, False])
def test_raw_call_unbounded_outsize_return_type(call_kwargs, revert_on_failure):
    return_annotation = "Bytes[INF]" if revert_on_failure else "(bool, Bytes[INF])"
    code = f"""
@external
def foo(a: address) -> {return_annotation}:
    return raw_call(a, b"", max_outsize=INF, revert_on_failure={revert_on_failure}{call_kwargs})
    """
    module = compiler.CompilerData(
        code, settings=Settings(experimental_codegen=True)
    ).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.get("func.id") == "raw_call"]
    return_type = call.func._metadata["type"].fetch_call_return(call)
    if revert_on_failure:
        assert return_type == BytesT(INF)
    else:
        assert return_type == TupleT([BoolT(), BytesT(INF)])


@pytest.mark.parametrize(
    ("revert_on_failure", "abi_types"), [(True, ["bytes"]), (False, ["bool", "bytes"])]
)
def test_raw_call_unbounded_outsize_abi(revert_on_failure, abi_types):
    return_annotation = "Bytes[INF]" if revert_on_failure else "(bool, Bytes[INF])"
    code = f"""
@external
def foo(target: address) -> {return_annotation}:
    return raw_call(target, b"", max_outsize=INF, revert_on_failure={revert_on_failure})
    """
    out = compiler.compile_code(
        code, output_formats=["abi"], settings=Settings(experimental_codegen=True)
    )
    (fn,) = out["abi"]
    assert [output["type"] for output in fn["outputs"]] == abi_types


def test_exported_inf_function(compile_inf_code, make_input_bundle):
    lib = """
@external
def foo() -> uint256:
    x: Bytes[INF] = b"hi"
    return len(x)
    """
    code = """
import lib

exports: lib.foo
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    compile_inf_code(code, input_bundle=input_bundle)


def test_imported_inf_function_call(compile_inf_code, make_input_bundle):
    lib = """
@internal
def helper() -> uint256:
    x: Bytes[INF] = b"hi"
    return len(x)
    """
    code = """
import lib

@external
def foo() -> uint256:
    return lib.helper()
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    compile_inf_code(code, input_bundle=input_bundle)


@pytest.mark.parametrize(
    ("lib", "statement"),
    [
        (
            """
event E:
    x: Bytes[INF]
    """,
            "log lib.E(x=b'abc')",
        ),
        (
            """
error E:
    x: Bytes[INF]
    """,
            "raise lib.E(x=b'abc')",
        ),
    ],
)
def test_imported_inf_event_and_error(compile_inf_code, make_input_bundle, lib, statement):
    code = f"""
import lib

@external
def foo():
    {statement}
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    compile_inf_code(code, input_bundle=input_bundle)


def test_inf_default_arg_expression_rejected():
    # default argument expressions may only be literals or environment
    # variables, so INF-typed expressions cannot appear in defaults with
    # a bounded arg type; INF-typed args are covered by the argument checks
    code = """
@external
def foo(x: uint256 = len(empty(Bytes[INF]))) -> uint256:
    return x
    """
    with pytest.raises(StateAccessViolation) as e:
        compiler.compile_code(code)
    assert e.value.message == "Value must be a literal or environment variable"


def test_legacy_codegen_allows_bounded_local_user_type():
    code = """
struct Quote:
    value: uint256

@external
def foo() -> uint256:
    quotes: DynArray[Quote, 1] = []
    return len(quotes)
    """
    compiler.compile_code(code, settings=Settings(experimental_codegen=False))


def test_inf_constants_compile():
    settings = Settings(experimental_codegen=True)
    code = """
C1: constant(Bytes[INF]) = b"abc"
C2: constant(DynArray[uint256, INF]) = [1, 2, 3]
C3: constant((uint256, Bytes[INF])) = (1, b"abc")

@external
def bytes_value() -> Bytes[INF]:
    return C1

@external
def dynarray_value() -> DynArray[uint256, INF]:
    return C2

@external
def tuple_value() -> (uint256, Bytes[INF]):
    return C3
    """
    compiler.compile_code(code, settings=settings)


def test_inf_pure_param(compile_inf_code):
    code = """
@pure
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return x
    """
    compile_inf_code(code)


def test_inf_pure_param_string(compile_inf_code):
    code = """
@pure
@external
def foo(x: String[INF]) -> String[INF]:
    return x
    """
    compile_inf_code(code)


def test_inf_pure_return(compile_inf_code):
    code = """
@pure
@external
def foo() -> Bytes[INF]:
    return b""
    """
    compile_inf_code(code)


def test_inf_pure_local_var(compile_inf_code):
    code = """
@pure
@external
def foo() -> Bytes[INF]:
    x: Bytes[INF] = b""
    return x
    """
    compile_inf_code(code)


def test_inf_pure_internal(compile_inf_code):
    code = """
@pure
@internal
def _bar(x: Bytes[INF]) -> Bytes[INF]:
    return x

@pure
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return self._bar(x)
    """
    compile_inf_code(code)


def test_wildcard_return_dynamic_element_resolves_to_inf():
    # no expected bound: the wildcard resolves to DynArray[Bytes[10], INF]
    inf_code = """
interface I:
    def foo() -> DynArray[Bytes[10], ...]: view

@external
def f(a: address) -> DynArray[Bytes[10], INF]:
    return staticcall I(a).foo()

@external
def g(a: address) -> uint256:
    return len(staticcall I(a).foo())
    """
    out = compiler.compile_code(
        inf_code, output_formats=["abi"], settings=Settings(experimental_codegen=True)
    )
    f_abi = next(fn for fn in out["abi"] if fn["name"] == "f")
    assert f_abi["outputs"][0]["type"] == "bytes[]"

    accepted = """
interface I:
    def foo() -> DynArray[Bytes[10], ...]: view

@external
def f(a: address) -> DynArray[Bytes[10], 5]:
    return staticcall I(a).foo()
    """
    compiler.compile_code(accepted)


def test_wildcard_return_unbounded_element_resolves_to_inf():
    # no expected element bound: the wildcard resolves to DynArray[Bytes[INF], 5]
    code = """
interface I:
    def foo() -> DynArray[Bytes[...], 5]: view

@external
def f(a: address) -> uint256:
    return len(staticcall I(a).foo())
    """
    module = compiler.CompilerData(
        code, settings=Settings(experimental_codegen=True)
    ).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if "call_return_type" in n._metadata]
    assert call._metadata["call_return_type"] == DArrayT(BytesT(INF), 5)

    bounded = """
interface I:
    def foo() -> DynArray[Bytes[...], 5]: view

@external
def f(a: address) -> DynArray[Bytes[10], 5]:
    return staticcall I(a).foo()
    """
    module = compiler.CompilerData(bounded).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if "call_return_type" in n._metadata]
    assert call._metadata["call_return_type"] == DArrayT(BytesT(10), 5)


@pytest.mark.parametrize(
    ("element_type", "expected"),
    [("Bytes[...]", BytesT(INF)), ("DynArray[uint256, ...]", DArrayT(UINT256_T, INF))],
)
def test_wildcard_arg_accepts_unbounded_element(element_type, expected):
    unbounded_type = element_type.replace("...", "INF")
    code = f"""
interface I:
    def foo(xs: DynArray[{element_type}, 5]): nonpayable

@external
def f(a: address, xs: DynArray[{unbounded_type}, 5]):
    extcall I(a).foo(xs)
    """
    module = compiler.CompilerData(
        code, settings=Settings(experimental_codegen=True)
    ).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.get("func.attr") == "foo"]
    assert call.args[0]._metadata["type"] == DArrayT(expected, 5)


@pytest.mark.parametrize("arg_source", ["xs", "[]", "[1, 2]"])
def test_wildcard_arg_accepts_bounded_values(arg_source):
    # bounded variables and literals passed to a wildcard interface arg compile
    code = f"""
interface I:
    def foo(xs: DynArray[uint256, ...]): nonpayable

@external
def f(a: address):
    xs: DynArray[uint256, 3] = [1, 2, 3]
    extcall I(a).foo({arg_source})
    """
    compiler.compile_code(code)


@pytest.mark.parametrize(
    ("param_type", "arg", "expected"),
    [
        ("DynArray[uint256, ...]", "[]", DArrayT(UINT256_T, 0)),
        ("DynArray[Bytes[...], 5]", "[]", DArrayT(BytesT(INF), 0)),
        ("DynArray[String[...], ...]", "[]", DArrayT(StringT(INF), 0)),
        ("DynArray[DynArray[uint256, ...], ...]", "[]", DArrayT(DArrayT(UINT256_T, INF), 0)),
        ("DynArray[DynArray[Bytes[...], 5], 5]", "[[]]", DArrayT(DArrayT(BytesT(INF), 0), 1)),
        ("DynArray[uint256, ...][1]", "[[]]", SArrayT(DArrayT(UINT256_T, 0), 1)),
        ("DynArray[Bytes[10], ...][1]", "[[]]", SArrayT(DArrayT(BytesT(10), 0), 1)),
        (
            "(DynArray[uint256, ...], uint256)",
            "([], 1)",
            TupleT((DArrayT(UINT256_T, 0), UINT256_T)),
        ),
    ],
)
def test_wildcard_arg_empty_list(param_type, arg, expected):
    # an empty list has no elements to infer from, so a wildcard element
    # type resolves to INF; the length is the literal's own
    code = f"""
interface I:
    def foo(xs: {param_type}): nonpayable

@external
def f(a: address):
    extcall I(a).foo({arg})
    """
    data = compiler.CompilerData(code, settings=Settings(experimental_codegen=True))
    module = data.annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.get("func.attr") == "foo"]
    assert call.args[0]._metadata["type"] == expected
    assert data.bytecode


@pytest.mark.parametrize("venom", [False, True])
@pytest.mark.parametrize(
    ("param_type", "arg"),
    [
        ("DynArray[Bytes[...], 5][1]", "[[]]"),
        ("(DynArray[Bytes[...], 5], uint256)", "([], 1)"),
        ("DynArray[String[...], ...][1]", "[[]]"),
        ("(DynArray[DynArray[uint256, ...], 5], uint256)", "([], 1)"),
        ("DynArray[DynArray[Bytes[...], 5], 5][1]", "[[[]]]"),
        ("DynArray[Bytes[...], 5][1]", "[[]] if b else [[]]"),
        ("(DynArray[Bytes[...], 5], uint256)", "([] if b else [], 1)"),
    ],
)
def test_wildcard_empty_list_in_fixed_aggregate_rejected(param_type, arg, venom):
    code = f"""
interface I:
    def foo(xs: {param_type}): nonpayable

@external
def f(a: address, b: bool):
    extcall I(a).foo({arg})
    """
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=venom))
    message = "Function arguments cannot contain unbounded sequence types inside aggregate types"
    assert e.value.message == message


@pytest.mark.parametrize("venom", [False, True])
@pytest.mark.parametrize(
    "body",
    [
        "extcall I(a).foo([])",
        "return len(staticcall I(a).src())",
        "extcall I(a).foo(staticcall I(a).src())",
    ],
)
def test_wildcard_static_array_element_resolving_to_inf_rejected(body, venom):
    # `DynArray[uint256, ...][2]` is a valid wildcard element, but a static
    # array holding INF has no layout, so resolving it to INF is rejected
    code = f"""
interface I:
    def src() -> DynArray[DynArray[uint256, ...][2], 5]: view
    def foo(xs: DynArray[DynArray[uint256, ...][2], 5]): nonpayable

@external
def f(a: address) -> uint256:
    {body}
    return 0
    """
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=venom))
    message = "DynArray elements cannot contain unbounded sequence types inside aggregate types"
    assert e.value.message == message


def test_wildcard_arg_subscripted_list_literal():
    code = """
interface I:
    def foo(xs: DynArray[uint256, ...]): nonpayable

@external
def f(a: address, xs: DynArray[uint256, 5]):
    extcall I(a).foo([xs][0])
    """
    compiler.compile_code(code)


@pytest.mark.parametrize(
    "param_type,arg,arg_type,child_types",
    [
        # the elements are typed with the list's own element type, not with the
        # (larger) element type of the parameter
        (
            "DynArray[DynArray[uint256, 9], ...]",
            "[[1], [2, 3]]",
            DArrayT(DArrayT(UINT256_T, 2), 2),
            [DArrayT(UINT256_T, 2), DArrayT(UINT256_T, 2)],
        ),
        # inner wildcard
        (
            "DynArray[DynArray[uint256, ...], 3]",
            "[[1], [2, 3]]",
            DArrayT(DArrayT(UINT256_T, 2), 2),
            [DArrayT(UINT256_T, 2), DArrayT(UINT256_T, 2)],
        ),
        (
            "DynArray[DynArray[uint256, ...], ...]",
            "[[1], [2, 3]]",
            DArrayT(DArrayT(UINT256_T, 2), 2),
            [DArrayT(UINT256_T, 2), DArrayT(UINT256_T, 2)],
        ),
        (
            "DynArray[DynArray[DynArray[uint256, 3], ...], ...]",
            "[[[1]], [[2], [3, 4]]]",
            DArrayT(DArrayT(DArrayT(UINT256_T, 2), 2), 2),
            [DArrayT(DArrayT(UINT256_T, 2), 2), DArrayT(DArrayT(UINT256_T, 2), 2)],
        ),
        # both ternary arms are typed with the ternary's type
        (
            "DynArray[DynArray[uint256, 9], ...]",
            "[[1]] if c else xs",
            DArrayT(DArrayT(UINT256_T, 2), 2),
            [DArrayT(DArrayT(UINT256_T, 2), 2), DArrayT(DArrayT(UINT256_T, 2), 2)],
        ),
        # also an empty arm, which has no elements to take its type from
        (
            "DynArray[Bytes[100], ...]",
            '[b"x"] if c else []',
            DArrayT(BytesT(1), 1),
            [DArrayT(BytesT(1), 1), DArrayT(BytesT(1), 1)],
        ),
    ],
)
def test_wildcard_arg_nested_list_literal_types(param_type, arg, arg_type, child_types):
    code = f"""
interface I:
    def foo(xs: {param_type}): nonpayable

@external
def f(a: address, c: bool):
    xs: DynArray[DynArray[uint256, 2], 2] = []
    extcall I(a).foo({arg})
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "foo"]
    (arg_node,) = call.args
    assert arg_node._metadata["type"] == arg_type

    if isinstance(arg_node, vy_ast.IfExp):
        children = [arg_node.body, arg_node.orelse]
    else:
        children = arg_node.elements
    assert [child._metadata["type"] for child in children] == child_types

    # every list literal agrees with its elements
    for list_node in arg_node.get_descendants(vy_ast.List, include_self=True):
        list_type = list_node._metadata["type"]
        for element in list_node.elements:
            assert element._metadata["type"] == list_type.value_type

    for experimental_codegen in (False, True):
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


@pytest.mark.parametrize(
    "arg", ['[b"x", staticcall I(a).source()]', '[staticcall I(a).source(), b"x"]']
)
def test_wildcard_arg_list_literal_wildcard_call_element_types(arg):
    # a wildcard call return in the list takes the parameter's element bound,
    # whichever element comes first
    code = f"""
interface I:
    def source() -> Bytes[...]: view
    def sink(xs: DynArray[Bytes[10], ...]): nonpayable

@external
def f(a: address):
    extcall I(a).sink({arg})
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "sink"]
    (arg_node,) = call.args
    assert arg_node._metadata["type"] == DArrayT(BytesT(10), 2)
    assert [element._metadata["type"] for element in arg_node.elements] == [BytesT(10)] * 2
    (source_call,) = [
        n for n in arg_node.get_descendants(vy_ast.Call) if n.func.get("attr") == "source"
    ]
    assert source_call._metadata["call_return_type"] == BytesT(10)

    for experimental_codegen in (False, True):
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


def _call_return_types(node):
    return {
        call.func.attr: call._metadata["call_return_type"]
        for call in node.get_descendants(vy_ast.Call)
        if "call_return_type" in call._metadata
    }


@pytest.mark.parametrize(
    "elements",
    [
        "staticcall I(a).wide(), staticcall I(a).short(), xs",
        "staticcall I(a).short() if cond else staticcall I(a).wide(), xs",
    ],
)
def test_wildcard_list_preserves_fixed_sibling_limit(elements):
    code = f"""
interface I:
    def wide() -> DynArray[Bytes[2], ...]: view
    def short() -> DynArray[Bytes[2], 1]: view
    def sink(xs: DynArray[DynArray[Bytes[2], 1], ...]): nonpayable

@external
def f(a: address, xs: DynArray[Bytes[1], 2], cond: bool):
    extcall I(a).sink([{elements}])
    """
    # The sink can fix the return wildcard to 1, but xs can contain two items.
    with pytest.raises(TypeMismatch, match=r"expected DynArray\[Bytes\[2\], 1\]"):
        compiler.compile_code(code)


@pytest.mark.parametrize(
    "arg",
    [
        "[staticcall I(a).wide(), staticcall I(a).bounded()]",
        "[staticcall I(a).bounded(), staticcall I(a).wide()]",
    ],
)
def test_wildcard_arg_list_literal_wildcard_call_elements_types(arg):
    # the element type has every wildcard of the call returns, whichever
    # comes first, and each call keeps the fixed bounds of its return type
    code = f"""
interface I:
    def wide() -> DynArray[Bytes[...], ...]: view
    def bounded() -> DynArray[Bytes[10], ...]: view
    def sink(xs: DynArray[DynArray[Bytes[...], ...], ...]): nonpayable

@external
def f(a: address):
    extcall I(a).sink({arg})
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "sink"]
    (arg_node,) = call.args
    assert arg_node._metadata["type"] == DArrayT(DArrayT(BytesT(INF), INF), 2)
    assert _call_return_types(arg_node) == {
        "wide": DArrayT(BytesT(INF), INF),
        "bounded": DArrayT(BytesT(10), INF),
    }

    compiler.compile_code(code, settings=Settings(experimental_codegen=True))


@pytest.mark.parametrize(
    "arg",
    [
        "staticcall I(a).wide() if c else staticcall I(a).longer()",
        "staticcall I(a).longer() if c else staticcall I(a).wide()",
    ],
)
def test_wildcard_arg_ternary_wildcard_call_arm_shorter_than_other_arm_types(arg):
    # the type of `longer()` is the supertype of the two, but the parameter
    # fixes the wildcard of `wide()`, whichever arm comes first
    code = f"""
interface I:
    def wide() -> DynArray[Bytes[...], 2]: view
    def longer() -> DynArray[Bytes[10], 3]: view
    def sink(xs: DynArray[Bytes[20], ...]): nonpayable

@external
def f(a: address, c: bool):
    extcall I(a).sink({arg})
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "sink"]
    (arg_node,) = call.args
    assert arg_node._metadata["type"] == DArrayT(BytesT(20), 3)
    assert _call_return_types(arg_node) == {
        "wide": DArrayT(BytesT(20), 2),
        "longer": DArrayT(BytesT(10), 3),
    }


@pytest.mark.parametrize(
    "member",
    [
        "staticcall I(a).bounded() if d else staticcall I(a).wide()",
        "staticcall I(a).wide() if d else staticcall I(a).bounded()",
    ],
)
def test_wildcard_arg_ternary_of_tuples_wildcard_call_member_types(member):
    # the parameter fixes the wildcard of `wide()` through the tuple,
    # whichever arm of the inner ternary comes first
    code = f"""
interface I:
    def wide() -> DynArray[Bytes[...], 2]: view
    def bounded() -> DynArray[Bytes[10], 2]: view
    def sink(xs: (DynArray[Bytes[20], ...], bool)): nonpayable

@external
def f(a: address, c: bool, d: bool):
    extcall I(a).sink(({member}, True) if c else (staticcall I(a).bounded(), False))
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "sink"]
    (arg_node,) = call.args
    assert tuple(arg_node._metadata["type"].member_types) == (DArrayT(BytesT(20), 2), BoolT())
    assert _call_return_types(arg_node)["wide"] == DArrayT(BytesT(20), 2)


@pytest.mark.parametrize(
    "base", ['[b"x", staticcall I(a).source()]', '[staticcall I(a).source(), b"x"]']
)
def test_subscripted_list_literal_wildcard_call_element_types(base):
    # the subscript does not pass its type on to the list, so the other
    # element fixes the wildcard of the call return, whichever comes first
    code = f"""
interface I:
    def source() -> Bytes[...]: view
    def sink(x: Bytes[10]): nonpayable

@external
def f(a: address, i: uint256):
    extcall I(a).sink({base}[i])
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (node,) = module.get_descendants(vy_ast.List)
    assert node._metadata["type"] == SArrayT(BytesT(1), 2)
    assert _call_return_types(node)["source"] == BytesT(1)

    for experimental_codegen in (False, True):
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


@pytest.mark.parametrize(
    "iterable",
    [
        "staticcall I(a).bounded() if c else staticcall I(a).source()",
        "staticcall I(a).source() if c else staticcall I(a).bounded()",
    ],
)
def test_for_loop_ternary_iterable_wildcard_call_arm_types(iterable):
    # the loop variable does not pass its type on to the iterable, so the
    # other arm fixes the wildcards of the call return, whichever comes first
    code = f"""
interface I:
    def source() -> DynArray[Bytes[...], ...]: view
    def bounded() -> DynArray[Bytes[10], 2]: view

@external
def f(a: address, c: bool) -> uint256:
    n: uint256 = 0
    for x: Bytes[10] in ({iterable}):
        n += len(x)
    return n
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (node,) = module.get_descendants(vy_ast.IfExp)
    assert node._metadata["type"] == DArrayT(BytesT(10), 2)
    assert _call_return_types(node)["source"] == DArrayT(BytesT(10), 2)

    for experimental_codegen in (False, True):
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


def test_wildcard_call_return_wider_expected_type():
    # the expected type only fixes the wildcards of the return type
    code = """
interface I:
    def source() -> DynArray[Bytes[10], ...]: view

@external
def f(a: address):
    xs: DynArray[Bytes[20], 5] = staticcall I(a).source()
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    assert _call_return_types(module) == {"source": DArrayT(BytesT(10), 5)}

    for experimental_codegen in (False, True):
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


@pytest.mark.parametrize(
    "return_type,param_type,call_return_type,codegens",
    [
        # unbounded sequence types only compile with --experimental-codegen
        ("DynArray[Bytes[...], ...]", "DynArray[Bytes[10], ...]", DArrayT(BytesT(10), INF), [True]),
        ("DynArray[Bytes[...], ...]", "DynArray[Bytes[...], 5]", DArrayT(BytesT(INF), 5), [True]),
        (
            "DynArray[Bytes[...], 3]",
            "DynArray[Bytes[10], ...]",
            DArrayT(BytesT(10), 3),
            [False, True],
        ),
        (
            "(Bytes[...], DynArray[uint256, 3])",
            "(Bytes[10], DynArray[uint256, ...])",
            TupleT((BytesT(10), DArrayT(UINT256_T, 3))),
            [False, True],
        ),
    ],
)
def test_wildcard_call_return_passed_to_wildcard_parameter_types(
    return_type, param_type, call_return_type, codegens
):
    # the fixed lengths of the parameter fix the wildcards of the return type,
    # and a length which is a wildcard in both is unbounded
    code = f"""
interface I:
    def source() -> {return_type}: view
    def sink(xs: {param_type}): nonpayable

@external
def f(a: address):
    extcall I(a).sink(staticcall I(a).source())
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "sink"]
    (arg_node,) = call.args
    assert arg_node._metadata["type"] == call_return_type
    assert _call_return_types(arg_node) == {"source": call_return_type}

    for experimental_codegen in codegens:
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


@pytest.mark.parametrize(
    "return_type,param_type,call_return_type,codegens",
    [
        # unbounded sequence types only compile with --experimental-codegen
        ("DynArray[Bytes[...], ...]", "DynArray[Bytes[10], ...]", DArrayT(BytesT(10), INF), [True]),
        (
            "DynArray[Bytes[...], 3]",
            "DynArray[Bytes[10], ...]",
            DArrayT(BytesT(10), 3),
            [False, True],
        ),
        (
            "DynArray[Bytes[...], 3]",
            "DynArray[Bytes[10], 3]",
            DArrayT(BytesT(10), 3),
            [False, True],
        ),
    ],
)
@pytest.mark.parametrize("default", ["[]", "narrower", "staticcall I(a).source()"])
def test_wildcard_call_default_return_value_types(
    return_type, param_type, call_return_type, codegens, default
):
    # the default replaces the returned value when the call returns no data,
    # so it is typed as the call return, with the lengths the parameter fixed
    code = f"""
interface I:
    def source() -> {return_type}: view
    def sink(xs: {param_type}): nonpayable

@external
def f(a: address, narrower: DynArray[Bytes[5], 2]):
    extcall I(a).sink(staticcall I(a).source(default_return_value={default}))
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (keyword,) = module.get_descendants(vy_ast.keyword)
    assert keyword.value._metadata["type"] == call_return_type
    # a call used as the default is bounded like the call it replaces
    for call in module.get_descendants(vy_ast.Call):
        if call.func.get("attr") == "source":
            assert call._metadata["call_return_type"] == call_return_type

    for experimental_codegen in codegens:
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


@pytest.mark.parametrize("param_type", ["DynArray[Bytes[10], ...]", "DynArray[Bytes[10], 3]"])
def test_wildcard_call_default_return_value_wider_than_parameter(param_type):
    # the parameter bounds the returned value, so it bounds the default too
    code = f"""
interface I:
    def source() -> DynArray[Bytes[...], 3]: view
    def sink(xs: {param_type}): nonpayable

@external
def f(a: address, wider: DynArray[Bytes[100], 3]):
    extcall I(a).sink(staticcall I(a).source(default_return_value=wider))
    """
    message = "Given reference has type DynArray[Bytes[100], 3], expected DynArray[Bytes[10], 3]"
    for experimental_codegen in (False, True):
        settings = Settings(experimental_codegen=experimental_codegen)
        with pytest.raises(TypeMismatch) as e:
            compiler.compile_code(code, settings=settings)
        assert e.value.message == message


@pytest.mark.parametrize(
    "param_type,arg,arg_type",
    [
        # the arg's own bounds are kept, however large the parameter's fixed bounds are
        ("DynArray[DynArray[uint256, 2**58], ...]", "xs", DArrayT(DArrayT(UINT256_T, 2), 2)),
        (
            "DynArray[DynArray[uint256, 2**58], ...]",
            "xs if c else ys",
            DArrayT(DArrayT(UINT256_T, 2), 2),
        ),
        (
            "(DynArray[DynArray[uint256, 2**58], ...], uint256)",
            "(xs if c else ys, 5)",
            TupleT((DArrayT(DArrayT(UINT256_T, 2), 2), UINT256_T)),
        ),
    ],
)
def test_wildcard_arg_variable_keeps_own_bounds(param_type, arg, arg_type):
    code = f"""
interface I:
    def foo(xs: {param_type}): nonpayable

@external
def f(a: address, c: bool):
    xs: DynArray[DynArray[uint256, 2], 2] = []
    ys: DynArray[DynArray[uint256, 2], 2] = []
    extcall I(a).foo({arg})
    """
    module = compiler.CompilerData(code).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.func.get("attr") == "foo"]
    (arg_node,) = call.args
    assert arg_node._metadata["type"] == arg_type
    for name in arg_node.get_descendants(vy_ast.Name):
        if name.id in ("xs", "ys"):
            assert name._metadata["type"] == DArrayT(DArrayT(UINT256_T, 2), 2)

    for experimental_codegen in (False, True):
        compiler.compile_code(code, settings=Settings(experimental_codegen=experimental_codegen))


def test_wildcard_arg_ternary_sarray_element():
    # Note: this should pass once we use expected type typing
    code = """
interface I:
    def bar() -> DynArray[uint256, ...]: nonpayable
    def foo(xs: DynArray[uint256, ...][1]): nonpayable

@external
def f(a: address, c: bool, ys: DynArray[uint256, 5][1]):
    extcall I(a).foo([extcall I(a).bar()] if c else ys)
    """
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    message = "Function arguments cannot contain unbounded sequence types inside aggregate types"
    assert e.value.message == message


def test_wildcard_tuple_interface_arg_rejects_inf_source():
    code = """
interface I:
    def foo(x: (Bytes[...], uint256)) -> uint256: view

@external
def f(a: address, x: Bytes[INF]) -> uint256:
    return staticcall I(a).foo((x, 1))
    """
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    message = "Function arguments cannot contain unbounded sequence types inside aggregate types"
    assert e.value.message == message


@pytest.mark.parametrize("venom", [False, True])
def test_nested_tuple_wildcard_call_return(venom):
    interface = """
interface I:
    def source() -> ((Bytes[...], bool), bool): view
"""
    settings = Settings(experimental_codegen=venom)
    bounded = """
@external
def f(a: address) -> ((Bytes[8], bool), bool):
    return staticcall I(a).source()
"""
    compiler.compile_code(interface + bounded, settings=settings)

    unbounded = """
@external
def f(a: address) -> Bytes[512]:
    return abi_encode(staticcall I(a).source())
"""
    with pytest.raises(StructureException) as exc:
        compiler.compile_code(interface + unbounded, settings=settings)
    assert exc.value.message == (
        "Unsupported unbounded sequence nesting in abi_encode argument type: "
        "((Bytes[INF], bool), bool)"
    )


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            """
interface I:
    def source() -> (Bytes[...], DynArray[uint256, ...]): nonpayable
    def sink(x: (Bytes[10], DynArray[uint256, ...])): nonpayable

@external
def f(a: address):
    extcall I(a).sink(extcall I(a).source())
    """,
            "Function arguments cannot contain unbounded sequence types inside aggregate types",
        ),
        (
            """
interface I:
    def source() -> (Bytes[...], uint256): nonpayable
    def sink(x: (Bytes[...], uint256)): nonpayable

@external
def f(a: address):
    extcall I(a).sink(extcall I(a).source())
    """,
            "Function arguments cannot contain unbounded sequence types inside aggregate types",
        ),
        # the wildcard call is an element of a tuple literal
        (
            """
interface I:
    def source() -> Bytes[...]: view
    def sink(x: (Bytes[...], uint256)): nonpayable

@external
def f(a: address):
    extcall I(a).sink((staticcall I(a).source(), 1))
    """,
            "Function arguments cannot contain unbounded sequence types inside aggregate types",
        ),
        # only the member receiving the wildcard call is a wildcard
        (
            """
interface I:
    def source() -> DynArray[uint256, ...]: view
    def sink(x: (Bytes[10], DynArray[uint256, ...])): nonpayable

@external
def f(a: address):
    extcall I(a).sink((b"hi", staticcall I(a).source()))
    """,
            "Function arguments cannot contain unbounded sequence types inside aggregate types",
        ),
        (
            """
interface I:
    def source() -> (Bytes[...], DynArray[uint256, ...]): nonpayable

@external
def f(a: address):
    print(extcall I(a).source())
    """,
            "Unsupported unbounded sequence nesting in print argument type: "
            "(Bytes[INF], DynArray[uint256, INF])",
        ),
        (
            """
interface I:
    def source() -> (Bytes[...], DynArray[uint256, ...]): nonpayable

@external
def f(a: address, code: Bytes[100]) -> address:
    return raw_create(code, extcall I(a).source())
    """,
            "Unsupported unbounded sequence nesting in constructor argument type: "
            "(Bytes[INF], DynArray[uint256, INF])",
        ),
        (
            """
interface I:
    def source() -> (Bytes[...], DynArray[uint256, ...]): nonpayable

@external
def f(a: address, target: address) -> address:
    return create_from_blueprint(target, extcall I(a).source())
    """,
            "Unsupported unbounded sequence nesting in constructor argument type: "
            "(Bytes[INF], DynArray[uint256, INF])",
        ),
    ],
)
def test_wildcard_tuple_return_rejected_as_argument(code, message):
    # without a bounded expected type a wildcard call return resolves to INF,
    # which is not a valid argument type inside an aggregate. this holds for
    # the call passed directly and for a call nested in a tuple literal
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, settings=Settings(experimental_codegen=True))
    assert e.value.message == message


def test_wildcard_call_return_in_list_literal_argument():
    # the wildcard call resolves to Bytes[INF], which a list literal can hold
    code = """
interface I:
    def source() -> Bytes[...]: view
    def sink(xs: DynArray[Bytes[...], ...]): nonpayable

@external
def f(a: address):
    extcall I(a).sink([staticcall I(a).source()])
    """
    module = compiler.CompilerData(
        code, settings=Settings(experimental_codegen=True)
    ).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if n.get("func.attr") == "sink"]
    assert call.args[0]._metadata["type"] == DArrayT(BytesT(INF), 1)


def test_wildcard_tuple_return_member_access_compile():
    code = """
interface I:
    def foo() -> (Bytes[...], uint256): view

@external
def f(a: address) -> uint256:
    return len((staticcall I(a).foo())[0])
    """
    compiler.compile_code(
        code, output_formats=["bytecode"], settings=Settings(experimental_codegen=True)
    )


def test_wildcard_tuple_return_dynamic_element_resolves_to_inf():
    code = """
interface I:
    def foo() -> (uint256, DynArray[Bytes[10], ...]): view

@external
def f(a: address) -> uint256:
    return len((staticcall I(a).foo())[1])
    """
    module = compiler.CompilerData(
        code, settings=Settings(experimental_codegen=True)
    ).annotated_vyper_module
    (call,) = [n for n in module.get_descendants(vy_ast.Call) if "call_return_type" in n._metadata]
    assert call._metadata["call_return_type"].member_types[1] == DArrayT(BytesT(10), INF)


def test_imported_wildcard_event_accepts_inf_arg(make_input_bundle):
    abi = [
        {
            "anonymous": False,
            "inputs": [{"indexed": False, "name": "x", "type": "bytes"}],
            "name": "Foo",
            "type": "event",
        }
    ]
    code = """
import JSONInterface

@external
def emit(x: Bytes[INF]):
    log JSONInterface.Foo(x=x)
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps(abi)})
    compiler.compile_code(
        code,
        output_formats=["bytecode"],
        input_bundle=input_bundle,
        settings=Settings(experimental_codegen=True),
    )


def test_imported_wildcard_event_accepts_bounded_arg(make_input_bundle):
    abi = [
        {
            "anonymous": False,
            "inputs": [{"indexed": False, "name": "x", "type": "bytes"}],
            "name": "Foo",
            "type": "event",
        }
    ]
    code = """
import JSONInterface

@external
def emit(x: Bytes[10]):
    log JSONInterface.Foo(x=x)
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps(abi)})
    compiler.compile_code(code, output_formats=["bytecode"], input_bundle=input_bundle)


def test_bounded_event_accepts_wildcard_call_return():
    code = """
event Foo:
    x: Bytes[10]

interface I:
    def foo() -> Bytes[...]: view

@external
def emit(a: address):
    log Foo(x=staticcall I(a).foo())
    """
    compiler.compile_code(code, output_formats=["bytecode"])


@pytest.mark.parametrize(
    ("abi_item", "statement"),
    [
        (
            {
                "anonymous": False,
                "inputs": [{"indexed": False, "name": "x", "type": "bytes"}],
                "name": "Foo",
                "type": "event",
            },
            "log JSONInterface.Foo(x=staticcall JSONInterface(a).returns_bytes())",
        ),
        (
            {"inputs": [{"name": "x", "type": "bytes"}], "name": "Oops", "type": "error"},
            "raise JSONInterface.Oops(x=staticcall JSONInterface(a).returns_bytes())",
        ),
    ],
)
def test_imported_wildcard_user_type_accepts_wildcard_call_return(
    make_input_bundle, abi_item, statement
):
    # both wildcards resolve to INF, which events and errors can encode
    function_abi = {
        "inputs": [],
        "name": "returns_bytes",
        "outputs": [{"name": "", "type": "bytes"}],
        "stateMutability": "view",
        "type": "function",
    }
    code = f"""
import JSONInterface

@external
def run(a: address):
    {statement}
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps([function_abi, abi_item])})
    compiler.compile_code(
        code,
        output_formats=["bytecode"],
        input_bundle=input_bundle,
        settings=Settings(experimental_codegen=True),
    )


def test_abi_encode_resolves_json_abi_wildcard_call_return(make_input_bundle):
    abi = [
        {
            "inputs": [],
            "name": "returns_bytes",
            "outputs": [{"name": "", "type": "bytes"}],
            "stateMutability": "view",
            "type": "function",
        }
    ]
    code = """
import JSONInterface

@external
def encode(a: JSONInterface) -> Bytes[INF]:
    return abi_encode(staticcall a.returns_bytes())
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps(abi)})
    compiler.compile_code(
        code,
        output_formats=["bytecode"],
        input_bundle=input_bundle,
        settings=Settings(experimental_codegen=True),
    )


def test_imported_wildcard_error_accepts_bounded_arg(make_input_bundle):
    abi = [{"inputs": [{"name": "x", "type": "bytes"}], "name": "Oops", "type": "error"}]
    code = """
import JSONInterface

@external
def boom(x: Bytes[10]):
    raise JSONInterface.Oops(x=x)
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps(abi)})
    compiler.compile_code(
        code,
        output_formats=["bytecode"],
        input_bundle=input_bundle,
        settings=Settings(experimental_codegen=True),
    )


def test_imported_wildcard_error_accepts_inf_arg(make_input_bundle):
    abi = [{"inputs": [{"name": "x", "type": "bytes"}], "name": "Oops", "type": "error"}]
    code = """
import JSONInterface

@external
def boom(x: Bytes[INF]):
    raise JSONInterface.Oops(x=x)
    """
    input_bundle = make_input_bundle({"JSONInterface.json": json.dumps(abi)})
    compiler.compile_code(
        code,
        output_formats=["bytecode"],
        input_bundle=input_bundle,
        settings=Settings(experimental_codegen=True),
    )


def test_dynarray_inf_pure(compile_inf_code):
    code = """
@pure
@external
def foo(x: DynArray[uint256, INF]) -> DynArray[uint256, INF]:
    return x
    """
    compile_inf_code(code)


@pytest.mark.parametrize("output_format", ["ir_dict", "ir_runtime_dict"])
def test_legacy_ir_outputs_reject_inf_under_experimental_codegen(output_format):
    # these outputs are built from legacy IR even with experimental codegen
    # on. legacy codegen cannot compile unbounded sequence types, so the
    # request must fail with a user-facing error, not an internal one.
    code = """
@external
def foo(x: Bytes[INF]) -> Bytes[INF]:
    return x
    """
    settings = Settings(experimental_codegen=True)
    with pytest.raises(StructureException) as e:
        compiler.compile_code(code, output_formats=[output_format], settings=settings)
    assert e.value.message == "legacy IR output does not support unbounded sequence types"

    # bounded contracts still get legacy IR from these outputs
    bounded = """
@external
def foo(x: Bytes[10]) -> Bytes[10]:
    return x
    """
    out = compiler.compile_code(bounded, output_formats=[output_format], settings=settings)
    assert isinstance(out[output_format], dict)
