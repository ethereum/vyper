import hashlib

import pytest

from vyper import compile_code
from vyper.compiler.settings import Settings
from vyper.exceptions import CompilerPanic, InvalidOperation, TypeCheckFailure

# TODO: rewrite the tests in type-centric way, parametrize array and indices types


def test_negative_ix_access(get_contract, tx_failed):
    # Arrays can't be accessed with negative indices
    code = """
arr: uint256[3]

@external
def foo(i: int128):
    self.arr[i] = 1
    """

    c = get_contract(code)

    with tx_failed():
        c.foo(-1)
    with tx_failed():
        c.foo(-3)
    with tx_failed():
        c.foo(-(2**127) + 1)


def test_negative_ix_access_to_large_arr(get_contract, tx_failed):
    # Arrays can't be accessed with negative indices
    code = """
arr: public(uint256[max_value(uint256)-1])

@external
def set(idx: int256):
    self.arr[idx] = 1
    """

    c = get_contract(code)
    with tx_failed():
        c.set(-(2**255))
    with tx_failed():
        c.set(-(2**255) + 5)
    with tx_failed():
        c.set(-(2**128))
    with tx_failed():
        c.set(-1)


def test_oob_access_to_large_arr(get_contract, tx_failed):
    # Test OOB access to large array
    code = """
arr: public(uint256[max_value(uint256)-1])

@external
def set(idx: int256):
    self.arr[idx] = 3

@external
def set2(idx: uint256):
    self.arr[idx] = 3
    """
    c = get_contract(code)

    with tx_failed():
        c.set2(2**256 - 1)
    with tx_failed():
        c.set2(2**256 - 2)


def test_boundary_access_to_arr(get_contract):
    # Test access to the boundary of the array
    code = """
arr1: public(int256[max_value(int256)])

@external
def set1(idx: int256):
    self.arr1[idx] = 3

    """
    code2 = """
arr2: public(uint256[max_value(uint256)-1])

@external
def set2(idx: uint256):
    self.arr2[idx] = 3
    """
    c1 = get_contract(code)

    c1.set1(2**255 - 2)
    assert c1.arr1(2**255 - 2) == 3
    c1.set1(0)
    assert c1.arr1(0) == 3

    c2 = get_contract(code2)

    c2.set2(2**256 - 3)
    assert c2.arr2(2**256 - 3) == 3


def test_valid_ix_access(get_contract):
    code = """
arr: public(uint256[3])
arr2: public(int256[3])

@external
def foo(i: int128):
    self.arr[i] = 1

@external
def bar(i: uint256):
    self.arr[i] = 2
    """

    c = get_contract(code)
    for i in range(3):
        c.foo(i)
        assert c.arr(i) == 1
        c.bar(i)
        assert c.arr(i) == 2


def test_for_loop_ix_access(get_contract):
    # Arrays can be accessed with for loop iterators of type int
    code = """
arr: public(int256[10])

@external
def foo():
    for i: int256 in range(10):
        self.arr[i] = i
    """

    c = get_contract(code)
    c.foo()
    for i in range(10):
        assert c.arr(i) == i


def test_array_index_overlap(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    code = """
a: public(DynArray[DynArray[Bytes[96], 5], 5])

@external
def foo() -> Bytes[96]:
    self.a.append([b'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'])
    return self.a[0][self.bar()]


@internal
def bar() -> uint256:
    self.a[0] = [b'yyy']
    self.a.pop()
    return 0
    """
    c = get_contract(code)
    assert c.foo() == b"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def test_array_index_overlap_extcall(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    code = """

interface Bar:
    def bar() -> uint256: payable

a: public(DynArray[DynArray[Bytes[96], 5], 5])

@external
def foo() -> Bytes[96]:
    self.a.append([b'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'])
    return self.a[0][extcall Bar(self).bar()]


@external
def bar() -> uint256:
    self.a[0] = [b'yyy']
    self.a.pop()
    return 0
    """
    c = get_contract(code)
    assert c.foo() == b"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def test_array_index_overlap_extcall2(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    code = """
interface B:
    def calculate_index() -> uint256: nonpayable

a: HashMap[uint256, DynArray[uint256, 5]]

@external
def bar() -> uint256:
    self.a[0] = [2]
    return self.a[0][extcall B(self).calculate_index()]

@external
def calculate_index() -> uint256:
    self.a[0] = [1]
    return 0
    """
    c = get_contract(code)

    assert c.bar() == 1


def test_array_index_overlap_attribute(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    code = """
struct Foo:
    b: DynArray[uint256, 4]

a: DynArray[Foo, 5]

@external
def foo() -> uint256:
    self.a.append(Foo(b=[1, 1, 1, 1]))
    return self.a[0].b[self.bar()]

@internal
def bar() -> uint256:
    self.a[0] = Foo(b=[100, 100, 100, 100])
    self.a.pop()
    return 0
    """
    c = get_contract(code)
    assert c.foo() == 1


# to fix in future release
@pytest.mark.xfail(raises=CompilerPanic, reason="risky overlap")
def test_array_index_overlap_store(get_contract):
    code = """
a: DynArray[DynArray[uint256, 5], 5]

@external
def foo() -> uint256:
    self.a.append([1])
    self.a[0][self.bar()] = 7
    return self.a[0][0]

@internal
def bar() -> uint256:
    self.a.pop()
    self.a.append([2])
    return 0
    """
    c = get_contract(code)
    assert c.foo() == 7


# to fix in future release
@pytest.mark.xfail(raises=CompilerPanic, reason="risky overlap")
def test_array_index_overlap_store_attribute(get_contract):
    code = """
struct Foo:
    b: DynArray[uint256, 4]

a: DynArray[Foo, 5]

@external
def foo() -> uint256:
    self.a.append(Foo(b=[1, 1, 1, 1]))
    self.a[0].b[self.bar()] = 7
    return self.a[0].b[0]

@internal
def bar() -> uint256:
    self.a.pop()
    self.a.append(Foo(b=[2, 2, 2, 2]))
    return 0
    """
    c = get_contract(code)
    assert c.foo() == 7


# to fix in future release
@pytest.mark.xfail(raises=CompilerPanic, reason="risky overlap")
def test_array_index_overlap_store_attribute_target(get_contract):
    code = """
struct Foo:
    b: uint256

a: DynArray[DynArray[Foo, 4], 5]

@external
def foo() -> uint256:
    self.a.append([Foo(b=1)])
    self.a[0][self.bar()].b = 7
    return self.a[0][0].b

@internal
def bar() -> uint256:
    self.a.pop()
    self.a.append([Foo(b=2)])
    return 0
    """
    c = get_contract(code)
    assert c.foo() == 7


# The storage case's idx() rewrites [1] to [2], matching the memory case's
# initial value, so both cases share the same expected result.
_MEMBER_CALLS = [("append(5)", [[[7, 5], [8]], [[9], [2]]]), ("pop()", [[[], [8]], [[9], [2]]])]


# to fix in future release
@pytest.mark.xfail(raises=CompilerPanic, reason="risky overlap")
@pytest.mark.parametrize("call,expected", _MEMBER_CALLS)
def test_array_index_overlap_member_call_target(get_contract, call, expected):
    code = f"""
@external
def foo() -> DynArray[DynArray[DynArray[uint256, 3], 3], 3]:
    x: DynArray[DynArray[DynArray[uint256, 3], 3], 3] = [[[7], [8]], [[9], [2]]]
    x[0][convert(sha256(convert(msg.sender, bytes32)), uint256) % 1].{call}
    return x
    """
    c = get_contract(code)
    assert c.foo() == expected


# to fix in future release
@pytest.mark.xfail(raises=CompilerPanic, reason="risky overlap")
@pytest.mark.parametrize("call,expected", _MEMBER_CALLS)
def test_array_index_overlap_member_call_target_storage(get_contract, call, expected):
    code = f"""
a: DynArray[DynArray[DynArray[uint256, 3], 3], 3]

@external
def foo() -> DynArray[DynArray[DynArray[uint256, 3], 3], 3]:
    self.a = [[[7], [8]], [[9], [1]]]
    self.a[0][self.idx()].{call}
    return self.a

@internal
def idx() -> uint256:
    self.a[1][1] = [2]
    return 0
    """
    c = get_contract(code)
    assert c.foo() == expected


# to fix in future release
@pytest.mark.xfail(raises=CompilerPanic, reason="risky overlap")
@pytest.mark.parametrize("call,expected", [("append(5)", [7, 5]), ("pop()", [])])
def test_array_index_overlap_member_call_target_struct_field(get_contract, call, expected):
    code = f"""
struct Foo:
    a: DynArray[uint256, 3]

x: DynArray[DynArray[Foo, 3], 3]

@external
def foo() -> DynArray[uint256, 3]:
    self.x = [[Foo(a=[7])], [Foo(a=[1])]]
    self.x[0][self.idx()].a.{call}
    return self.x[0][0].a

@internal
def idx() -> uint256:
    self.x[1][0].a = [2]
    return 0
    """
    c = get_contract(code)
    assert c.foo() == expected


def test_append_to_row_popped_by_argument(get_contract, tx_failed):
    code = """
@external
def foo() -> DynArray[DynArray[uint256, 3], 3]:
    rows: DynArray[DynArray[uint256, 3], 3] = [[1], [2]]
    rows[1].append(rows.pop()[0])
    return rows
    """
    c = get_contract(code)
    with tx_failed():
        c.foo()


def test_append_to_row_popped_by_argument_storage(get_contract, tx_failed):
    code = """
rows: DynArray[DynArray[uint256, 3], 3]

@external
def seed():
    self.rows = [[1], [2]]

@external
def foo() -> DynArray[DynArray[uint256, 3], 3]:
    self.rows[1].append(self.bar())
    return self.rows

@internal
def bar() -> uint256:
    self.rows.pop()
    return 5
    """
    c = get_contract(code)
    c.seed()
    with tx_failed():
        c.foo()


@pytest.mark.parametrize("index", [0, 1])
def test_append_to_row_in_popped_outer_array(get_contract, tx_failed, index):
    code = """
@external
def foo(index: uint256) -> DynArray[DynArray[DynArray[uint256, 3], 3], 3]:
    rows: DynArray[DynArray[DynArray[uint256, 3], 3], 3] = [[[1]], [[2]]]
    rows[index][0].append(rows.pop()[0][0])
    return rows
    """
    c = get_contract(code)
    if index == 1:
        with tx_failed():
            c.foo(index)
    else:
        assert c.foo(index) == [[[1, 2]]]


@pytest.mark.requires_evm_version("cancun")
@pytest.mark.parametrize("index", [0, 1])
def test_append_to_row_popped_by_argument_transient(get_contract, tx_failed, index):
    code = """
rows: transient(DynArray[DynArray[uint256, 3], 3])

@external
def foo(xs: DynArray[DynArray[uint256, 3], 3], index: uint256) -> DynArray[DynArray[uint256, 3], 3]:
    self.rows = xs
    self.rows[index].append(self.bar())
    return self.rows

@internal
def bar() -> uint256:
    self.rows.pop()
    return 5
    """
    c = get_contract(code)
    if index == 1:
        with tx_failed():
            c.foo([[1], [2]], index)
    else:
        assert c.foo([[1], [2]], index) == [[1, 5]]


# TODO: When it also raises with venom, move this back to analysis
def test_index_empty_list_variable_index(request, env, tx_failed, experimental_codegen):
    code = """
@external
def foo(i: uint256) -> uint256:
    return [][i]
    """
    if not experimental_codegen:
        # Legacy IR rejects `[][i]` at compile time.
        with pytest.raises(TypeCheckFailure):
            compile_code(code)
        pytest.xfail("should fail with a user-facing error, not a VyperInternalException")

    # Venom does not have the sanity check, so it compiles (it shouldn't hence xfail)
    # Make sure at least the bytecode is correct (always reverts)

    # bytecode-only: requesting `abi` forces legacy IR, which independently raises TypeCheckFailure.
    out = compile_code(code, output_formats=["bytecode"])
    bytecode = bytes.fromhex(out["bytecode"].removeprefix("0x"))
    abi = [
        {
            "type": "function",
            "name": "foo",
            "stateMutability": "pure",
            "inputs": [{"name": "i", "type": "uint256"}],
            "outputs": [{"type": "uint256"}],
        }
    ]
    c = env.deploy(abi, bytecode)
    with tx_failed():
        c.foo(0)
    pytest.xfail("compilation succeeded with correct bytecode, but should have rejected `[][i]`")


LOCATIONS = ["storage", pytest.param("transient", marks=pytest.mark.requires_evm_version("cancun"))]


# storage bounds need not fit in memory. the pre-index snapshot must only
# copy the live elements, not the declared capacity.
@pytest.mark.parametrize("location", LOCATIONS)
@pytest.mark.parametrize("bound", [5, 100000])
def test_storage_overlap_snapshots_live_elements(
    get_contract, experimental_codegen, location, bound
):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    typ = f"DynArray[DynArray[uint256, {bound}], 1]"
    if location == "transient":
        typ = f"transient({typ})"
    code = f"""
a: {typ}

@external
def foo() -> uint256:
    self.a = [[7, 8]]
    return self.a[0][self.bump()]

@internal
def bump() -> uint256:
    self.a[0] = [100, 100]
    self.a.pop()
    return 1
    """
    c = get_contract(code)
    assert c.foo() == 8


def test_storage_overlap_nested_dynamic_elements(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    code = """
a: DynArray[DynArray[DynArray[uint256, 10000], 1], 1]

@external
def setup():
    self.a = [[[7, 8]]]

@external
def foo() -> uint256:
    return self.a[0][self.bump()][1]

@internal
def bump() -> uint256:
    self.a[0][0][1] = 100
    return 0
    """
    c = get_contract(code)
    c.setup()
    # Only charge the read against this limit. A flat snapshot reads 10000 slots.
    assert c.foo(gas=2_000_000) == 8


@pytest.mark.parametrize("location", LOCATIONS)
def test_storage_overlap_snapshot_unallocatable_capacity(location, evm_version):
    # the declared capacity exceeds the memory allocation limit
    typ = f"DynArray[DynArray[uint256, {2**64}], 1]"
    if location == "transient":
        typ = f"transient({typ})"
    code = f"""
a: {typ}

@external
def foo() -> uint256:
    return self.a[0][self.bump()]

@internal
def bump() -> uint256:
    self.a.pop()
    return 0
    """
    settings = Settings(experimental_codegen=True, evm_version=evm_version)
    assert compile_code(code, output_formats=["bytecode"], settings=settings)


@pytest.mark.parametrize("location", LOCATIONS)
def test_static_row_storage_overlap_snapshot(get_contract, experimental_codegen, location):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    typ = "DynArray[uint256[3], 2]"
    if location == "transient":
        typ = f"transient({typ})"
    code = f"""
a: {typ}

@external
def foo() -> uint256:
    self.a = [[1, 2, 3], [4, 5, 6]]
    return self.a[1][self.bump()]

@internal
def bump() -> uint256:
    self.a[1] = [100, 100, 100]
    self.a.pop()
    return 2
    """
    c = get_contract(code)
    assert c.foo() == 6


# a precompile call cannot write storage, so indexing a storage array
# with its result needs no snapshot
@pytest.mark.parametrize("location", LOCATIONS)
def test_storage_index_precompile_call(get_contract, experimental_codegen, location):
    if not experimental_codegen:
        pytest.xfail("legacy codegen still rejects risky subscript overlap")

    typ = "uint256[2][1]"
    if location == "transient":
        typ = f"transient({typ})"
    code = f"""
a: {typ}

@external
def foo(seed: Bytes[32]) -> uint256:
    self.a = [[10, 11]]
    return self.a[0][convert(sha256(seed), uint256) % 2]
    """
    c = get_contract(code)
    for seed in (b"", b"a", b"b", b"c"):
        expected = 10 + int.from_bytes(hashlib.sha256(seed).digest(), "big") % 2
        assert c.foo(seed) == expected


def test_memory_overlap_keeps_snapshot(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.xfail("legacy rejects risky subscript overlap")
    code = """
@external
def foo() -> uint256:
    a: DynArray[DynArray[uint256, 3], 2] = [[7], [0]]
    return a[0][a.pop()[0]]
    """
    c = get_contract(code)
    assert c.foo() == 7


@pytest.mark.xfail(raises=InvalidOperation)
def test_index_all_empty_lists_variable_index(get_contract, tx_failed):
    code = """
@external
def foo(i: uint256) -> DynArray[uint256, 5]:
    return [[], []][i]
    """

    c = get_contract(code)

    assert c.foo(0) == []
    assert c.foo(1) == []
    with tx_failed():
        c.foo(2)
