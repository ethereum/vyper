import pytest

from vyper import compile_code
from vyper.compiler.settings import Settings
from vyper.evm.opcodes import EVM_VERSIONS
from vyper.exceptions import (
    ArrayIndexException,
    ImmutableViolation,
    InvalidOperation,
    MemoryAllocationException,
    StructureException,
    TypeMismatch,
    UndeclaredDefinition,
)

fail_list = [
    (
        """
foo: DynArray[HashMap[uint8, uint8], 2]
    """,
        StructureException,
    ),
    (
        """
foo: public(DynArray[HashMap[uint8, uint8], 2])
    """,
        StructureException,
    ),
    (
        """
@external
def foo():
    a: DynArray = [1, 2, 3]
    """,
        StructureException,
    ),
    (
        """
@external
def foo():
    a: DynArray[uint256, FOO] = [1, 2, 3]
    """,
        UndeclaredDefinition,
    ),
    (
        """
@external
def foo(x: DynArray[uint256, INF + 1]):
    pass
    """,
        TypeMismatch,
    ),
    (
        """
@external
def foo(x: DynArray[uint256, INF - 1]):
    pass
    """,
        TypeMismatch,
    ),
    (
        """
@external
def foo(x: DynArray[uint256, inf]):
    pass
    """,
        UndeclaredDefinition,
    ),
    (
        """
@external
def foo(x: DynArray[uint256, INF]) -> DynArray[uint256, 5]:
    return x
    """,
        TypeMismatch,
    ),
    (
        """
@external
def foo():
    [].append(1)
    """,
        TypeMismatch,
    ),
    (
        """
@external
def foo():
    x: uint256 = [].pop()
    """,
        # this branch rejects mutating a temporary instead of panicking
        ImmutableViolation,
    ),
    (
        """
@external
def foo() -> uint256:
    return [][0]
    """,
        ArrayIndexException,
    ),
]


@pytest.mark.parametrize("bad_code,exc", fail_list)
def test_block_fail(bad_code, exc):
    with pytest.raises(exc):
        compile_code(bad_code)


@pytest.mark.parametrize("op,always", [("in", "False"), ("not in", "True")])
def test_membership_in_empty_list(op, always):
    code = f"""
@external
def foo():
    x: bool = 1 {op} []
    """
    with pytest.raises(InvalidOperation) as excinfo:
        compile_code(code)
    assert excinfo.value.message == "Cannot perform membership comparison against an empty list"
    assert excinfo.value.hint == f"the result is always `{always}`"


def test_dynarray_negative_length():
    code = """
@external
def foo():
    x: DynArray[uint256, -1] = []
    """
    with pytest.raises(ArrayIndexException) as excinfo:
        compile_code(code)
    assert excinfo.value.message == "Subscript must be at least 0"


valid_list = [
    """
flag Foo:
    FE
    FI

bar: DynArray[Foo, 10]
    """,  # dynamic arrays of flags are allowed, but not static arrays
    """
flag Foo:
    FE
    FI

@external
def bar():
    d: DynArray[Foo, 10] = []
    """,  # empty arrays can be assigned to dynamic arrays of flags
    """
bar: DynArray[Bytes[30], 10]
    """,  # dynamic arrays of bytestrings are allowed, but not static arrays
    """
@external
def bar():
    d: DynArray[uint256, 10] = []
    i: DynArray[uint256, 30] = d
    """,  # dynamic arrays can be assigned to others of larger size
    """
@external
def bar():
    d: DynArray[DynArray[uint256, 10], 10] = [[]]
    for i: DynArray[uint256, 30] in d:
        pass
    """,  # dynamic arrays can be assigned to others of larger size
    """
FOO: constant(uint256) = 4

@external
def foo():
    a: DynArray[uint256, FOO] = [1, 2, 3]
    """,  # dynamic arrays can take constants as length
    """
interface IFoo:
    def bar() -> DynArray[uint256, INF]: nonpayable
    """,  # DynArray with INF in interface return type
    """
interface IFoo:
    def bar() -> DynArray[uint256, ...]: nonpayable
    """,  # DynArray with wildcard in interface return type
    """
interface IFoo:
    def bar() -> DynArray[Bytes[10], ...]: nonpayable
    """,  # DynArray with wildcard in interface return type can have dynamic elements
    """
@external
def foo():
    tmp: DynArray[Bytes[3], 1] = [[b"abc"], []][0]
    """,
    """
@external
def foo():
    tmp: DynArray[Bytes[3], 1] = [[], [b"abc"]][1]
    """,
    """
@external
def foo():
    x: uint256 = len([])
    """,
    """
@external
def foo():
    x: DynArray[uint256, 0] = []
    """,
    """
@external
def foo():
    x: DynArray[uint256, 4] = []
    """,
    # constants and unrelated variables can't overlap
    """
C: constant(uint256[2]) = [1, 2]
d: DynArray[uint256, 4]

@external
def foo() -> uint256:
    x: DynArray[uint256, 4] = [1, 2]
    return C[self.d.pop()] + x[self.d.pop()]
    """,
    # an external call can't modify a literal, a constant, environment
    # variables or a HashMap read after the index
    """
interface Target:
    def f() -> uint256: nonpayable

C: constant(uint256[2]) = [1, 2]
m: HashMap[uint256, uint256]

@internal
def g() -> uint256[2]:
    return [1, 2]

@external
def foo() -> uint256:
    t: Target = Target(msg.sender)
    x: uint256 = [1, 2][extcall t.f()] + C[extcall t.f()] + self.m[extcall t.f()]
    return x + self.g()[extcall t.f()] + [block.number, 1][extcall t.f()]
    """,
]


@pytest.mark.parametrize("good_code", valid_list)
def test_dynarray_pass(good_code):
    assert compile_code(good_code) is not None


def test_len_of_singleton_list_literal():
    code = """
@external
def foo():
    x: uint256 = len([1])
    """
    compile_code(code)


def test_dynarray_inf_param(compile_inf_code):
    code = """
@external
def foo(x: DynArray[uint256, INF]):
    pass
    """
    compile_inf_code(code)


def test_dynarray_inf_local_var(compile_inf_code):
    code = """
@external
def foo():
    a: DynArray[uint256, INF] = []
    b: DynArray[uint256, INF] = [1, 2, 3, 4, 5, max_value(uint256)]
    """
    compile_inf_code(code)


@pytest.mark.parametrize(
    "typ",
    [
        "DynArray[DynArray[uint256, INF], 5]",
        "DynArray[Bytes[INF], 5]",
        "DynArray[Bytes[INF], INF]",
        "DynArray[DynArray[uint256, INF], INF]",
        "DynArray[DynArray[Bytes[INF], INF], INF]",
    ],
)
def test_dynarray_inf_elements(compile_inf_code, typ):
    code = f"""
@external
def foo(a: {typ}):
    pass
    """
    compile_inf_code(code)


# an INF array's element may take at most 2**64 - 1 bytes in memory and in
# the ABI, the limit static memory allocations have
@pytest.mark.parametrize(
    ("typ", "structs"),
    [
        # memory size 2**64 - 32
        ("DynArray[DynArray[uint256, 2**59 - 2], INF]", ""),
        ("DynArray[uint256[2**59 - 1], INF]", ""),
        ("DynArray[S, INF]", "struct S:\n    a: Bytes[INF]\n    b: DynArray[uint256, 2**59 - 4]"),
    ],
)
def test_dynarray_inf_element_size_below_limit(compile_inf_code, typ, structs):
    code = f"""
{structs}

@external
def foo(xs: {typ}) -> uint256:
    return len(xs)
    """
    compile_inf_code(code)


@pytest.mark.parametrize(
    ("typ", "structs"),
    [
        # memory size close to 2**256
        ("DynArray[DynArray[uint256, 2**251 - 3], INF]", ""),
        # memory size 2**64
        ("DynArray[DynArray[uint256, 2**59 - 1], INF]", ""),
        ("DynArray[uint256[2**59], INF]", ""),
        ("DynArray[S, INF]", "struct S:\n    a: Bytes[INF]\n    b: DynArray[uint256, 2**59 - 3]"),
        # memory size 2**64 - 32, ABI size bound 1.5 * 2**64 - 64
        ("DynArray[DynArray[Bytes[1], 2**58 - 1], INF]", ""),
        # nested in an INF element
        ("DynArray[DynArray[DynArray[uint256, 2**59 - 1], INF], INF]", ""),
    ],
)
def test_dynarray_inf_element_size_limit(typ, structs):
    code = f"""
{structs}

@external
def foo(xs: {typ}) -> uint256:
    return len(xs)
    """
    with pytest.raises(MemoryAllocationException) as e:
        compile_code(code, settings=Settings(experimental_codegen=True))
    assert "Element type of DynArray[..., INF]" in e.value.message


def test_dynarray_inf_element_size_limit_wildcard():
    # the wildcard resolves to INF where the call has no expected bound
    code = """
interface I:
    def foo() -> DynArray[DynArray[uint256, 2**59 - 1], ...]: view

@external
def f(a: address) -> uint256:
    return len(staticcall I(a).foo())
    """
    with pytest.raises(MemoryAllocationException) as e:
        compile_code(code, settings=Settings(experimental_codegen=True))
    assert "Element type of DynArray[..., INF]" in e.value.message


def test_dynarray_inf_append(compile_inf_code):
    code = """
@external
def foo():
    a: DynArray[uint256, INF] = []
    a.append(1)
    """
    compile_inf_code(code)


_WRITE_MSG = "Index writes a variable that the indexed value reads"
_CALL_MSG = "Index makes an external call, which may modify the indexed array"
_HINT = "evaluate the index into a local variable first"

_STRUCT_S = "struct S:\n    a: DynArray[uint256, 4]\n    b: DynArray[uint256, 4]"
_STRUCT_DECLS = (
    _STRUCT_S + "\nstruct Outer:\n    inner: S\nd: DynArray[uint256, 4]\ne: DynArray[uint256, 4]"
)


@pytest.mark.parametrize(
    "decls,write,expr",
    [
        ("d: DynArray[uint256, 4]", "self.d = [5]", "self.d[self.hook()]"),
        ("d: uint256[4]", "self.d[0] = 5", "self.d[self.hook()]"),
        ("d: HashMap[uint256, DynArray[uint256, 4]]", "self.d[0] = [5]", "self.d[0][self.hook()]"),
        ("m: HashMap[uint256, uint256]", "self.m[0] = 5", "self.m[self.hook()]"),
        # per variable, not per member
        (_STRUCT_S + "\nd: S", "self.d.b = [5]", "self.d.a[self.hook()]"),
        (
            "d: DynArray[uint256, 4]",
            "self.d = [5]",
            "(self.d if self.d[0] == 0 else [1])[self.hook()]",
        ),
        ("d: DynArray[uint256, 4]", "self.d = [5]", "[self.d[0], 1][self.hook()]"),
        ("d: DynArray[uint256, 4]", "self.d = [5]", "(self.d, msg.sender)[0][self.hook()]"),
        # every member of a struct literal counts
        (_STRUCT_DECLS, "self.e = [5]", "S(a=self.d, b=self.e).a[self.hook()]"),
        (_STRUCT_DECLS, "self.e = [5]", "S(a=self.d, b=self.e).b[self.hook()]"),
        (_STRUCT_DECLS, "self.e = [5]", "S(a=self.d, b=self.e).a[self.e.pop()]"),
        (_STRUCT_DECLS, "self.e = [5]", "Outer(inner=S(a=self.d, b=self.e)).inner.a[self.hook()]"),
    ],
)
def test_index_writing_base_rejected(decls, write, expr):
    code = f"""
{decls}

@internal
def hook() -> uint256:
    {write}
    return 0

@external
def foo() -> uint256:
    return {expr}
    """
    with pytest.raises(StructureException) as e:
        compile_code(code, output_formats=["annotated_ast_dict"])
    assert e.value.message == _WRITE_MSG
    assert e.value.hint == _HINT
    assert e.value.annotations[0].node_source_code == expr


@pytest.mark.parametrize("stmt", ["return x[x.pop()]", "x[x.pop()] = 1\n    return 0"])
def test_index_popping_local_base_rejected(stmt):
    code = f"""
@external
def foo() -> uint256:
    x: DynArray[uint256, 4] = [1, 2]
    {stmt}
    """
    with pytest.raises(StructureException) as e:
        compile_code(code, output_formats=["annotated_ast_dict"])
    assert e.value.message == _WRITE_MSG
    assert e.value.hint == _HINT
    assert e.value.annotations[0].node_source_code == "x[x.pop()]"


@pytest.mark.parametrize(
    "expr",
    [
        "self.d[extcall Target(msg.sender).f()]",
        "self.d[self.calls_out()]",
        "self.d[convert(create_forwarder_to(msg.sender), uint256) % 4]",
        "self.d[convert(raw_call(msg.sender, b'', max_outsize=32), uint256) % 4]",
        "self.d[convert(raw_call(msg.sender, b'', max_outsize=32, is_static_call=False), uint256)]",
        "self.d[P(a=0, b=extcall Target(msg.sender).f()).a]",
    ],
)
def test_index_calling_out_rejected(expr):
    code = f"""
interface Target:
    def f() -> uint256: nonpayable

struct P:
    a: uint256
    b: uint256

d: DynArray[uint256, 4]

@internal
def calls_out() -> uint256:
    return extcall Target(msg.sender).f()

@external
def foo() -> uint256:
    return {expr}
    """
    with pytest.raises(StructureException) as e:
        compile_code(code, output_formats=["annotated_ast_dict"])
    assert e.value.message == _CALL_MSG
    assert e.value.hint == _HINT
    assert e.value.annotations[0].node_source_code == expr


@pytest.mark.parametrize(
    "expr",
    [
        "self.d[staticcall Target(self).f()]",
        "self.d[convert(raw_call(self, method_id('f()'), max_outsize=32, is_static_call=True), uint256)]",  # noqa: E501
    ],
)
def test_index_static_call_compiles(get_contract, expr):
    # a static call can't modify `self.d`
    code = f"""
interface Target:
    def f() -> uint256: view

d: DynArray[uint256, 4]

@external
@view
def f() -> uint256:
    return 1

@external
def foo() -> uint256:
    self.d = [10, 20]
    return {expr}
    """
    assert get_contract(code).foo() == 20


# a reentrant call can't modify memory, calldata or immutables
_REENTRANT_TARGET = """
interface Target:
    def f() -> uint256: nonpayable

@external
def f() -> uint256:
    return 1
"""


@pytest.mark.parametrize(
    "code",
    [
        _REENTRANT_TARGET + """
@external
def foo() -> uint256:
    x: DynArray[uint256, 4] = [10, 20]
    return x[extcall Target(self).f()]
    """,
        _REENTRANT_TARGET + """
@external
def foo(x: DynArray[uint256, 4] = [10, 20]) -> uint256:
    return x[extcall Target(self).f()]
    """,
        _REENTRANT_TARGET + """
X: immutable(uint256[2])

@deploy
def __init__():
    X = [10, 20]

@external
def foo() -> uint256:
    return X[extcall Target(self).f()]
    """,
    ],
)
def test_index_calling_out_non_state_base_compiles(get_contract, code):
    assert get_contract(code).foo() == 20


@pytest.mark.parametrize(
    "code,expected",
    [
        # every call to `g` gets its own `x`
        (
            """
interface Target:
    def f() -> uint256: nonpayable

def g(k: uint256) -> DynArray[uint256, 4]:
    x: DynArray[uint256, 4] = [k, k + 5]
    return x

@external
def f() -> uint256:
    return 1

@external
def foo() -> uint256:
    return self.g(7)[extcall Target(self).f()]
    """,
            12,
        ),
        (
            """
def g(k: uint256) -> DynArray[uint256, 4]:
    x: DynArray[uint256, 4] = [1, 1]
    x[0] = k
    x.append(k + 9)
    return x

@external
def foo() -> uint256:
    return self.g(3)[self.g(0)[0] + 2]
    """,
            12,
        ),
    ],
)
def test_index_overlap_compiles(get_contract, code, expected):
    assert get_contract(code).foo() == expected


@pytest.mark.parametrize("experimental", [True, False])
def test_index_identity_copy_compiles_pre_cancun(get_contract, experimental, evm_version):
    # before cancun, legacy copies `x` with the identity precompile, a static
    # call in the index
    code = """
d: DynArray[uint256, 4]

@external
def foo(x: Bytes[64]) -> uint256:
    self.d = [10, 20, 30, 40]
    return self.d[len(concat(x, x)) % 4]
    """
    target_fork = min(evm_version, "shanghai", key=EVM_VERSIONS.__getitem__)
    settings = Settings(evm_version=target_fork, experimental_codegen=experimental)
    assert get_contract(code, compiler_settings=settings).foo(b"abc") == 30


@pytest.mark.parametrize(
    "hook_body,get_body,expr,msg",
    [
        # an override in the index
        ("return extcall Target(msg.sender).f()", "return []", "self.d[self.hook()]", _CALL_MSG),
        ("lib.d = [7]\n    return 0", "return []", "self.d[self.hook()]", _WRITE_MSG),
        # an override in the base
        ("return 0", "return lib.d", "self.get()[extcall Target(msg.sender).f()]", _CALL_MSG),
        ("return 0", "return lib.d", "self.get()[self.d.pop()]", _WRITE_MSG),
    ],
)
def test_index_through_abstract_override_rejected(
    make_input_bundle, hook_body, get_body, expr, msg
):
    lib = f"""
interface Target:
    def f() -> uint256: nonpayable

d: DynArray[uint256, 4]

@abstract
def hook() -> uint256: ...

@abstract
def get() -> DynArray[uint256, 4]: ...

def run() -> uint256:
    return {expr}
    """
    code = f"""
import lib

initializes: lib

interface Target:
    def f() -> uint256: nonpayable

@override(lib)
def hook() -> uint256:
    {hook_body}

@override(lib)
def get() -> DynArray[uint256, 4]:
    {get_body}

@external
def foo() -> uint256:
    return lib.run()
    """
    input_bundle = make_input_bundle({"lib.vy": lib})
    with pytest.raises(StructureException) as e:
        compile_code(code, input_bundle=input_bundle, output_formats=["annotated_ast_dict"])
    assert e.value.message == msg
    assert e.value.hint == _HINT
    assert e.value.annotations[0].node_source_code == expr


def test_dynarray_mutating_temporary_rejected():
    for code in (
        """
@external
def foo():
    empty(DynArray[uint256, 5]).append(1)
        """,
        """
@internal
def _xs() -> DynArray[uint256, INF]:
    return [1, 2]

@external
def foo():
    self._xs().append(3)
        """,
        """
@external
def foo() -> uint256:
    return empty(DynArray[uint256, INF]).pop()
        """,
    ):
        with pytest.raises(ImmutableViolation) as e:
            compile_code(code)
        assert e.value.message == "Read-only expression cannot be mutated."


def test_dynarray_inf_assign_bounded_to_unbounded(compile_inf_code):
    code = """
@external
def foo():
    a: DynArray[uint256, 5] = [1, 2, 3]
    b: DynArray[uint256, INF] = a
    """
    compile_inf_code(code)


zero_length_for_loop_list = [
    """
@external
def foo(x: DynArray[uint256, 0]):
    for y: uint256 in x:
        pass
    """,
    """
@external
def foo():
    x: DynArray[uint256, 0] = []
    for y: uint256 in x:
        pass
    """,
    """
@external
def foo():
    for y: uint256 in []:
        pass
    """,
    """
@external
def foo():
    for y: Bytes[INF] in []:
        pass
    """,
]


@pytest.mark.parametrize("bad_code", zero_length_for_loop_list)
def test_zero_length_dynarray_for_loop_rejected(bad_code):
    with pytest.raises(StructureException) as e:
        compile_code(bad_code)
    assert e.value.message == "For loop must have at least 1 iteration"


unbounded_list_literal_loops = [
    ("a: Bytes[INF], b: Bytes[INF]", "Bytes[INF]"),
    ("a: String[INF], b: String[INF]", "String[INF]"),
    ("a: DynArray[uint256, INF], b: DynArray[uint256, INF]", "DynArray[uint256, INF]"),
    # bounded items widened to an unbounded loop variable
    ("a: Bytes[10], b: Bytes[10]", "Bytes[INF]"),
]


@pytest.mark.parametrize("args,typ", unbounded_list_literal_loops)
def test_list_literal_of_unbounded_items_can_be_iterated(compile_inf_code, args, typ):
    code = f"""
@external
def foo({args}):
    for x: {typ} in [a, b]:
        pass
    """
    # the annotated ast alone skips the compilation target checks, which is
    # where legacy codegen rejects the unbounded types
    out = compile_inf_code(code, output_formats=["annotated_ast_dict", "bytecode"])
    if out is None:
        return
    # the literal is typed as a DynArray of the loop variable's type
    (loop,) = out["annotated_ast_dict"]["ast"]["body"][0]["body"]
    iter_type = loop["iter"]["type"]
    assert iter_type["name"] == "DynArray"
    assert iter_type["length"] == 2
    assert iter_type["value_type"] == loop["target"]["target"]["type"]


tuple_loop_variables_with_unbounded_members = [
    ("Bytes[INF]", "(Bytes[INF], uint256)", "[(a, i), (b, j)]"),
    ("String[INF]", "(String[INF], uint256)", "[(a, i), (b, j)]"),
    ("DynArray[uint256, INF]", "(DynArray[uint256, INF], uint256)", "[(a, i), (b, j)]"),
    ("Bytes[INF]", "((Bytes[INF], uint256), uint256)", "[((a, i), j), ((b, j), i)]"),
    # same rule as for locals: a tuple cannot hold a struct with unbounded members
    ("Batch", "(Batch, uint256)", "[(a, i), (b, j)]"),
]


@pytest.mark.parametrize("item_typ,loop_typ,items", tuple_loop_variables_with_unbounded_members)
def test_tuple_loop_variable_with_unbounded_members_rejected(item_typ, loop_typ, items):
    code = f"""
struct Batch:
    xs: DynArray[uint256, INF]

@external
def foo(a: {item_typ}, b: {item_typ}, i: uint256, j: uint256):
    for x: {loop_typ} in {items}:
        pass
    """
    with pytest.raises(StructureException) as e:
        compile_code(code)
    msg = "Loop variables cannot contain unbounded sequence types inside aggregate types"
    assert e.value.message == msg


def test_list_literal_of_structs_with_unbounded_members_can_be_iterated(compile_inf_code):
    # a struct with unbounded members has a fixed size, so a list of them has a layout
    code = """
struct Batch:
    values: DynArray[uint256, INF]

@external
def foo(a: Batch, b: Batch) -> uint256:
    n: uint256 = 0
    for x: Batch in [a, b]:
        n += len(x.values)
    return n
    """
    compile_inf_code(code)
