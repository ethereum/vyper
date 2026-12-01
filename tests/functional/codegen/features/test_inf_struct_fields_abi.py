import pytest
from eth_abi import decode as eth_abi_decode
from eth_abi import encode as eth_abi_encode

from tests.evm_backends.abi import abi_decode
from tests.evm_backends.base_env import ExecutionReverted
from tests.utils import deploy_raw_returner, word
from vyper.compiler import compile_code
from vyper.utils import keccak256, method_id


@pytest.fixture(autouse=True)
def _venom_only(experimental_codegen):
    if not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")


LENGTHS = [0, 1, 3, 40]

BATCH = """
struct Batch:
    owner: address
    values: DynArray[uint256, INF]
"""

OWNER = "0x" + "12" * 20

ZERO_ADDRESS = "0x" + "00" * 20


# External calls. The encoded size of such a struct has no static bound: the
# argument buffer is sized at runtime, and the returndata is copied to
# scratch and decoded like a calldata argument.

SUMMER = BATCH + """
@external
def take(b: Batch) -> (uint256, uint256):
    acc: uint256 = 0
    for v: uint256 in b.values:
        acc += v
    return acc, len(b.values)
"""

MAKER = BATCH + """
@external
@view
def make(owner: address, n: uint256) -> Batch:
    b: Batch = Batch(owner=owner, values=[])
    for i: uint256 in range(n, bound=100):
        b.values.append(i + 1)
    return b
"""


@pytest.mark.parametrize("n", LENGTHS)
def test_extcall_struct_arg(get_contract, n):
    caller_code = BATCH + """
interface Summer:
    def take(b: Batch) -> (uint256, uint256): nonpayable

@external
def f(target: address, b: Batch) -> (uint256, uint256, uint256):
    c: Batch = b
    total: uint256 = 0
    count: uint256 = 0
    total, count = extcall Summer(target).take(c)
    c.values.append(100)
    return total, count, len(c.values)
    """

    summer = get_contract(SUMMER)
    caller = get_contract(caller_code)
    values = list(range(1, n + 1))
    assert caller.f(summer.address, (OWNER, values)) == (sum(values), n, n + 1)


def test_extcall_struct_arg_with_other_args(get_contract):
    callee_code = BATCH + """
@external
def take(x: uint256, b: Batch, s: String[8]) -> (uint256, address, String[8]):
    return x + len(b.values), b.owner, s
    """
    caller_code = BATCH + """
interface Callee:
    def take(x: uint256, b: Batch, s: String[8]) -> (uint256, address, String[8]): nonpayable

@external
def f(target: address, b: Batch) -> (uint256, address, String[8]):
    return extcall Callee(target).take(10, b, "tail")
    """

    callee = get_contract(callee_code)
    caller = get_contract(caller_code)
    assert caller.f(callee.address, (OWNER, [1, 2, 3])) == (13, OWNER, "tail")


@pytest.mark.parametrize("n", [0, 1, 32, 100])
def test_extcall_bytes_member_arg(get_contract, n):
    msg = """
struct Msg:
    kind: uint256
    payload: Bytes[INF]
"""
    callee_code = msg + """
@external
def take(m: Msg) -> (uint256, uint256, bytes32):
    return m.kind, len(m.payload), keccak256(m.payload)
    """
    caller_code = msg + """
interface Callee:
    def take(m: Msg) -> (uint256, uint256, bytes32): nonpayable

@external
def f(target: address, m: Msg) -> (uint256, uint256, bytes32):
    return extcall Callee(target).take(m)
    """

    callee = get_contract(callee_code)
    caller = get_contract(caller_code)
    payload = bytes(range(256))[:n]
    assert caller.f(callee.address, (7, payload)) == (7, n, keccak256(payload))


def test_extcall_nested_struct_arg(get_contract):
    outer = BATCH + """
struct Outer:
    tag: uint256
    inner: Batch
"""
    callee_code = outer + """
@external
def take(o: Outer) -> (uint256, uint256, uint256):
    return o.tag, len(o.inner.values), o.inner.values[1]
    """
    caller_code = outer + """
interface Callee:
    def take(o: Outer) -> (uint256, uint256, uint256): nonpayable

@external
def f(target: address, b: Batch) -> (uint256, uint256, uint256):
    o: Outer = Outer(tag=5, inner=b)
    return extcall Callee(target).take(o)
    """

    callee = get_contract(callee_code)
    caller = get_contract(caller_code)
    assert caller.f(callee.address, (OWNER, [1, 2, 3])) == (5, 3, 2)


@pytest.mark.parametrize("n", LENGTHS)
def test_staticcall_struct_return(get_contract, n):
    caller_code = BATCH + """
interface Maker:
    def make(owner: address, n: uint256) -> Batch: view

@external
def f(target: address, owner: address, n: uint256) -> (address, uint256, uint256):
    b: Batch = staticcall Maker(target).make(owner, n)
    last: uint256 = 0
    if len(b.values) > 0:
        last = b.values[len(b.values) - 1]
    return b.owner, len(b.values), last
    """

    maker = get_contract(MAKER)
    caller = get_contract(caller_code)
    assert caller.f(maker.address, OWNER, n) == (OWNER, n, n)


def test_staticcall_struct_return_echo(get_contract):
    caller_code = BATCH + """
interface Maker:
    def make(owner: address, n: uint256) -> Batch: view

@external
def f(target: address, owner: address, n: uint256) -> Batch:
    return staticcall Maker(target).make(owner, n)
    """

    maker = get_contract(MAKER)
    caller = get_contract(caller_code)
    assert caller.f(maker.address, OWNER, 3) == (OWNER, [1, 2, 3])


def test_staticcall_struct_return_survives_second_call(get_contract):
    caller_code = BATCH + """
interface Maker:
    def make(owner: address, n: uint256) -> Batch: view

@external
def f(target: address) -> (DynArray[uint256, INF], DynArray[uint256, INF]):
    first: Batch = staticcall Maker(target).make(self, 2)
    first.values.append(50)
    second: Batch = staticcall Maker(target).make(self, 3)
    second.values[0] = 60
    return first.values, second.values
    """

    maker = get_contract(MAKER)
    caller = get_contract(caller_code)
    assert caller.f(maker.address) == ([1, 2, 50], [60, 2, 3])


def test_staticcall_struct_return_with_default(env, get_contract):
    caller_code = BATCH + """
interface Maker:
    def make() -> Batch: view

@external
def f(target: address) -> Batch:
    return staticcall Maker(target).make(default_return_value=Batch(owner=self, values=[7, 8]))
    """

    caller = get_contract(caller_code)
    empty_target = deploy_raw_returner(env, b"")
    assert caller.f(empty_target.address) == (caller.address, [7, 8])

    target = deploy_raw_returner(env, eth_abi_encode(["(address,uint256[])"], [(OWNER, [1, 2, 3])]))
    assert caller.f(target.address) == (OWNER, [1, 2, 3])


def test_staticcall_struct_return_default_is_independent(env, get_contract):
    # the default keeps room for in-place appends; neither the result nor
    # the default may observe a write through the other
    caller_code = BATCH + """
interface Maker:
    def make() -> Batch: view

@external
def f(target: address, b: Batch) -> (DynArray[uint256, INF], DynArray[uint256, INF]):
    fallback: Batch = b
    fallback.values.append(4)
    fallback.values.append(5)
    r: Batch = staticcall Maker(target).make(default_return_value=fallback)
    r.values.append(9)
    r.values[0] = 100
    fallback.values.append(6)
    fallback.values[1] = 200
    return r.values, fallback.values
    """

    caller = get_contract(caller_code)
    empty_target = deploy_raw_returner(env, b"")
    assert caller.f(empty_target.address, (OWNER, [1, 2, 3])) == (
        [100, 2, 3, 4, 5, 9],
        [1, 200, 3, 4, 5, 6],
    )


# abi_encode / abi_decode. The encoding buffer is sized at runtime; the
# decoder bounds every member by the end of the input instead of by a size
# bound of the type.


@pytest.mark.parametrize("n", LENGTHS)
def test_abi_encode_struct(get_contract, n):
    code = BATCH + """
@external
def enc(b: Batch) -> Bytes[INF]:
    return abi_encode(b)

@external
def enc_no_tuple(b: Batch) -> Bytes[INF]:
    return abi_encode(b, ensure_tuple=False)

@external
def enc_method_id(b: Batch, x: uint256) -> Bytes[INF]:
    return abi_encode(b, x, method_id=method_id("take((address,uint256[]),uint256)"))
    """

    c = get_contract(code)
    values = list(range(1, n + 1))
    b = (OWNER, values)
    assert c.enc(b) == eth_abi_encode(["(address,uint256[])"], [b])
    assert c.enc_no_tuple(b) == eth_abi_encode(["address", "uint256[]"], list(b))
    assert c.enc_method_id(b, 7) == method_id("take((address,uint256[]),uint256)") + eth_abi_encode(
        ["(address,uint256[])", "uint256"], [b, 7]
    )


def test_abi_encode_struct_bytes_and_nested_members(get_contract):
    code = BATCH + """
struct Msg:
    kind: uint256
    payload: Bytes[INF]

struct Outer:
    tag: uint256
    inner: Batch
    msg: Msg

@external
def enc(o: Outer) -> Bytes[INF]:
    return abi_encode(o)
    """

    c = get_contract(code)
    o = (5, (OWNER, [1, 2, 3]), (9, b"hello unbounded world"))
    assert c.enc(o) == eth_abi_encode(["(uint256,(address,uint256[]),(uint256,bytes))"], [o])


@pytest.mark.parametrize("n", LENGTHS)
def test_abi_decode_struct(get_contract, n):
    code = BATCH + """
@external
def dec(d: Bytes[INF]) -> Batch:
    return abi_decode(d, Batch)

@external
def dec_no_tuple(d: Bytes[INF]) -> Batch:
    return abi_decode(d, Batch, unwrap_tuple=False)

@external
def roundtrip(b: Batch) -> (address, uint256, uint256):
    d: Bytes[INF] = abi_encode(b)
    c: Batch = abi_decode(d, Batch)
    c.values.append(100)
    return c.owner, len(c.values), c.values[len(c.values) - 1]
    """

    c = get_contract(code)
    values = list(range(1, n + 1))
    b = (OWNER, values)
    assert c.dec(eth_abi_encode(["(address,uint256[])"], [b])) == b
    assert c.dec_no_tuple(eth_abi_encode(["address", "uint256[]"], list(b))) == b
    assert c.roundtrip(b) == (OWNER, n + 1, 100)


def test_abi_decode_struct_bytes_and_nested_members(get_contract):
    code = BATCH + """
struct Msg:
    kind: uint256
    payload: Bytes[INF]

struct Outer:
    tag: uint256
    inner: Batch
    msg: Msg

@external
def dec(d: Bytes[INF]) -> Outer:
    return abi_decode(d, Outer)
    """

    c = get_contract(code)
    o = (5, (OWNER, [1, 2, 3]), (9, b"hello unbounded world"))
    assert c.dec(eth_abi_encode(["(uint256,(address,uint256[]),(uint256,bytes))"], [o])) == o


# Malformed and non-canonical input. Every ingress path (calldata argument,
# external call return, abi_decode in both unwrap modes) runs the calldata
# decoder over a copy of the bytes, so each case must have the same outcome
# on every path: the decoded value, or a revert.

_INGRESS_CODE = """
struct Msg:
    owner: address
    values: DynArray[uint256, INF]
    payload: Bytes[INF]

interface Source:
    def data() -> Msg: view

@external
def from_calldata(m: Msg) -> Msg:
    return m

@external
def from_returndata(addr: address) -> Msg:
    return staticcall Source(addr).data()

@external
def from_bytes(d: Bytes[INF]) -> Msg:
    return abi_decode(d, Msg)

@external
def from_bytes_no_tuple(d: Bytes[INF]) -> Msg:
    return abi_decode(d, Msg, unwrap_tuple=False)
"""

_INGRESS_PATHS = ("calldata", "returndata", "abi_decode", "abi_decode_no_tuple")

_VALUES_TAIL = word(1) + word(9)
_PAYLOAD_TAIL = word(5) + b"hello".ljust(32, b"\0")


def _msg_body(values_offset, payload_offset, tail=b""):
    """Encoding of a Msg starting at its head; offsets are relative to the head."""
    return word(int(OWNER, 16)) + word(values_offset) + word(payload_offset) + tail


_CANONICAL = (OWNER, [9], b"hello")

# (name, body, expected): `body` starts at the struct head, `expected` is
# None when decoding must be rejected
_MALFORMED_CASES = [
    ("canonical", _msg_body(96, 160, _VALUES_TAIL + _PAYLOAD_TAIL), _CANONICAL),
    ("empty", b"", None),
    ("head_truncated_after_owner", word(int(OWNER, 16)), None),
    ("head_truncated_before_payload_offset", word(int(OWNER, 16)) + word(96), None),
    ("values_offset_without_length_word", _msg_body(96, 96), None),
    ("values_count_past_end", _msg_body(96, 160, word(2**32) + _PAYLOAD_TAIL), None),
    ("values_one_element_short", _msg_body(160, 96, _PAYLOAD_TAIL + word(2) + word(9)), None),
    ("values_offset_outside_body", _msg_body(224, 96, _PAYLOAD_TAIL), None),
    ("values_offset_wraps", _msg_body(2**256 - 32, 96, _PAYLOAD_TAIL), None),
    # the count word is the payload offset word
    ("values_offset_points_into_head", _msg_body(32, 96, _PAYLOAD_TAIL), None),
    ("payload_offset_outside_body", _msg_body(96, 224, _VALUES_TAIL), None),
    ("payload_length_past_end", _msg_body(96, 160, _VALUES_TAIL + word(64)), None),
    # the length word is the owner word
    ("payload_offset_points_at_head", _msg_body(96, 0, _VALUES_TAIL), None),
    # accepted non-canonical encodings
    (
        "payload_length_5_unpadded",
        _msg_body(96, 160, _VALUES_TAIL + word(5) + b"hello"),
        _CANONICAL,
    ),
    (
        "values_length_zero_with_trailing_word",
        _msg_body(96, 160, word(0) + word(7) + _PAYLOAD_TAIL),
        (OWNER, [], b"hello"),
    ),
    ("trailing_garbage", _msg_body(96, 160, _VALUES_TAIL + _PAYLOAD_TAIL + b"garbage"), _CANONICAL),
    (
        "values_offset_skips_a_word",
        _msg_body(128, 192, word(0xDEAD) + _VALUES_TAIL + _PAYLOAD_TAIL),
        _CANONICAL,
    ),
    (
        "member_offsets_unaligned",
        _msg_body(97, 161, b"\0" + _VALUES_TAIL + _PAYLOAD_TAIL),
        _CANONICAL,
    ),
    (
        "values_tail_overlaps_payload_tail",
        _msg_body(96, 160, word(2) + word(9) + _PAYLOAD_TAIL),
        (OWNER, [9, 5], b"hello"),
    ),
    # the payload's length word is the element count, its data the first element
    (
        "both_members_alias_the_same_tail",
        _msg_body(96, 96, word(2) + word(9) + word(8)),
        (OWNER, [9, 8], b"\0\0"),
    ),
]

# (name, payload, expected): cases about the offset word that wraps the
# struct, which only the tuple-wrapped paths read
_MALFORMED_WRAPPED_CASES = [
    ("wrapped_empty", b"", None),
    ("struct_offset_word_only", word(32), None),
    ("struct_offset_outside_payload", word(1000) + _MALFORMED_CASES[0][1], None),
    ("struct_offset_wraps", word(2**256 - 31) + _MALFORMED_CASES[0][1], None),
    ("struct_offset_skips_a_word", word(64) + word(0xDEAD) + _MALFORMED_CASES[0][1], _CANONICAL),
]


@pytest.fixture(scope="module")
def ingress(get_contract, experimental_codegen):
    # module-scoped, so it is set up before the function-scoped skip above
    if not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")
    return get_contract(_INGRESS_CODE)


def _run_ingress(env, c, path, payload):
    if path == "calldata":
        selector = method_id("from_calldata((address,uint256[],bytes))")
        ret = env.message_call(c.address, data=selector + payload)
        return abi_decode("((address,uint256[],bytes))", ret)[0]
    if path == "returndata":
        return c.from_returndata(deploy_raw_returner(env, payload).address)
    if path == "abi_decode":
        return c.from_bytes(payload)
    assert path == "abi_decode_no_tuple"
    return c.from_bytes_no_tuple(payload)


def _check_ingress(env, ingress, tx_failed, path, payload, expected):
    if expected is None:
        with tx_failed():
            _run_ingress(env, ingress, path, payload)
    else:
        assert _run_ingress(env, ingress, path, payload) == expected, path


@pytest.mark.parametrize(
    ("body", "expected"),
    [pytest.param(body, expected, id=name) for name, body, expected in _MALFORMED_CASES],
)
def test_malformed_struct_same_outcome_on_every_ingress_path(
    env, ingress, tx_failed, body, expected
):
    for path in _INGRESS_PATHS:
        payload = body if path == "abi_decode_no_tuple" else word(32) + body
        _check_ingress(env, ingress, tx_failed, path, payload, expected)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(payload, expected, id=name)
        for name, payload, expected in _MALFORMED_WRAPPED_CASES
    ],
)
def test_malformed_struct_offset_same_outcome_on_every_wrapped_path(
    env, ingress, tx_failed, payload, expected
):
    for path in _INGRESS_PATHS[:-1]:
        _check_ingress(env, ingress, tx_failed, path, payload, expected)


# Events, custom errors, print and create_*: the same runtime-sized encoding
# as external call arguments.


@pytest.mark.parametrize("n", LENGTHS)
def test_event_with_struct_member(env, get_contract, n):
    code = BATCH + """
event Submitted:
    sender: indexed(address)
    batch: Batch
    nonce: uint256

@external
def submit(b: Batch, nonce: uint256):
    log Submitted(sender=msg.sender, batch=b, nonce=nonce)
    """

    c = get_contract(code)
    values = list(range(1, n + 1))
    c.submit((OWNER, values), 7)
    topics, data = env.get_logs(c, raw=True)[0]
    assert len(topics) == 2
    assert data == eth_abi_encode(["(address,uint256[])", "uint256"], [(OWNER, values), 7])


def test_event_with_nested_struct_member(env, get_contract):
    code = BATCH + """
struct Outer:
    tag: uint256
    inner: Batch

event E:
    o: Outer

@external
def emit_it(b: Batch):
    log E(o=Outer(tag=3, inner=b))
    """

    c = get_contract(code)
    c.emit_it((OWNER, [4, 5]))
    assert env.get_logs(c, raw=True)[0][1] == eth_abi_encode(
        ["(uint256,(address,uint256[]))"], [(3, (OWNER, [4, 5]))]
    )


@pytest.mark.parametrize("n", LENGTHS)
def test_custom_error_with_struct_member(get_contract, n):
    code = BATCH + """
error Rejected:
    batch: Batch
    reason: uint256

@external
def boom(b: Batch):
    raise Rejected(batch=b, reason=42)
    """

    c = get_contract(code)
    values = list(range(1, n + 1))
    with pytest.raises(ExecutionReverted) as excinfo:
        c.boom((OWNER, values))
    revert_hex = excinfo.value.args[0]
    assert bytes.fromhex(revert_hex.removeprefix("0x")) == method_id(
        "Rejected((address,uint256[]),uint256)"
    ) + eth_abi_encode(["(address,uint256[])", "uint256"], [(OWNER, values), 42])


def test_print_struct(get_contract, compiler_settings):
    # the console call cannot be observed by the test harness; the runtime
    # code is checked for the wire format instead: the `log(string,bytes)`
    # selector with the struct's ABI schema, and the hardhat selector
    code = BATCH + """
@external
def f(b: Batch) -> uint256:
    print(b)
    print(b, hardhat_compat=True)
    return len(b.values)
    """

    c = get_contract(code)
    assert c.f((OWNER, [1, 2, 3])) == 3

    out = compile_code(code, output_formats=["bytecode_runtime"], settings=compiler_settings)
    runtime = out["bytecode_runtime"]
    assert method_id("log(string,bytes)").hex() in runtime
    assert b"((address,uint256[]))".hex() in runtime
    assert method_id("log((address,uint256[]))").hex() in runtime


def test_create_from_blueprint_with_struct_arg(env, get_contract, deploy_blueprint_for):
    child_code = BATCH + """
count: public(uint256)
last: public(uint256)
owner: public(address)

@deploy
def __init__(b: Batch, tag: uint256):
    self.count = len(b.values)
    self.last = b.values[len(b.values) - 1] + tag
    self.owner = b.owner
    """
    blueprint, _ = deploy_blueprint_for(child_code)

    deployer_code = BATCH + """
@external
def deploy(target: address, b: Batch, tag: uint256) -> address:
    return create_from_blueprint(target, b, tag)
    """

    deployer = get_contract(deployer_code)
    addr = deployer.deploy(blueprint.address, (OWNER, [5, 6, 7]), 100)
    assert eth_abi_decode(["uint256"], env.message_call(addr, data=method_id("count()"))) == (3,)
    assert eth_abi_decode(["uint256"], env.message_call(addr, data=method_id("last()"))) == (107,)
    assert eth_abi_decode(["address"], env.message_call(addr, data=method_id("owner()"))) == (
        OWNER.lower(),
    )


# A DynArray of such structs on every ingress path (calldata argument,
# external call return, abi_decode). The contracts below flatten the decoded
# array -- the count, then per element the owner, the member length and the
# member values -- so the check does not depend on the encoder.

_ARRAY_INGRESS_CODE = BATCH + """
interface Source:
    def data() -> DynArray[Batch, {bound}]: view

@internal
def _flat(bs: DynArray[Batch, {bound}]) -> DynArray[uint256, INF]:
    out: DynArray[uint256, INF] = [len(bs)]
    for b: Batch in bs:
        out.append(convert(b.owner, uint256))
        out.append(len(b.values))
        for v: uint256 in b.values:
            out.append(v)
    return out

@external
def from_calldata(bs: DynArray[Batch, {bound}]) -> DynArray[uint256, INF]:
    return self._flat(bs)

@external
def from_returndata(addr: address) -> DynArray[uint256, INF]:
    bs: DynArray[Batch, {bound}] = staticcall Source(addr).data()
    return self._flat(bs)

@external
def from_bytes(d: Bytes[INF]) -> DynArray[uint256, INF]:
    bs: DynArray[Batch, {bound}] = abi_decode(d, DynArray[Batch, {bound}])
    return self._flat(bs)

@external
def from_bytes_no_tuple(d: Bytes[INF]) -> DynArray[uint256, INF]:
    bs: DynArray[Batch, {bound}] = abi_decode(d, DynArray[Batch, {bound}], unwrap_tuple=False)
    return self._flat(bs)
"""

_ARRAY_BOUNDS = ("3", "INF")


def _flat(rows):
    out = [len(rows)]
    for owner, values in rows:
        out += [int(owner, 16), len(values), *values]
    return out


def _rows(n):
    return [(OWNER, list(range(j, j + LENGTHS[j % len(LENGTHS)]))) for j in range(n)]


@pytest.fixture(scope="module")
def array_ingress(get_contract, experimental_codegen):
    if not experimental_codegen:
        pytest.skip("unbounded sequence types require --experimental-codegen")
    return {bound: get_contract(_ARRAY_INGRESS_CODE.format(bound=bound)) for bound in _ARRAY_BOUNDS}


def _run_array_ingress(env, c, path, payload):
    if path == "calldata":
        selector = method_id("from_calldata((address,uint256[])[])")
        ret = env.message_call(c.address, data=selector + payload)
        return list(abi_decode("(uint256[])", ret)[0])
    if path == "returndata":
        return c.from_returndata(deploy_raw_returner(env, payload).address)
    if path == "abi_decode":
        return c.from_bytes(payload)
    assert path == "abi_decode_no_tuple"
    return c.from_bytes_no_tuple(payload)


def _check_array_ingress(env, c, tx_failed, path, payload, expected):
    if expected is None:
        with tx_failed():
            _run_array_ingress(env, c, path, payload)
    else:
        assert _run_array_ingress(env, c, path, payload) == expected, path


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
@pytest.mark.parametrize("n", LENGTHS)
def test_dynarray_of_structs_on_every_ingress_path(env, array_ingress, tx_failed, bound, n):
    rows = _rows(n)
    body = eth_abi_encode(["(address,uint256[])[]"], [rows])
    # more elements than the bound: rejected on every path
    expected = None if bound != "INF" and n > int(bound) else _flat(rows)
    for path in _INGRESS_PATHS:
        payload = body[32:] if path == "abi_decode_no_tuple" else body
        _check_array_ingress(env, array_ingress[bound], tx_failed, path, payload, expected)


# one element with values [9] (head: owner, values offset; tail: count, value)
_ELEM = word(int(OWNER, 16)) + word(64) + word(1) + word(9)
# one element with no values
_ELEM_EMPTY = word(int(OWNER, 16)) + word(64) + word(0)


def _array_body(offsets, tail):
    """Encoding of a DynArray[Batch] starting at its count word; offsets are
    relative to the first offset word."""
    return word(len(offsets)) + b"".join(word(o) for o in offsets) + tail


_ARRAY_CANONICAL = _flat([(OWNER, [9]), (OWNER, [])])

# (name, body, expected): `body` starts at the array's count word, `expected`
# is None when decoding must be rejected
_MALFORMED_ARRAY_CASES = [
    ("canonical", _array_body([64, 192], _ELEM + _ELEM_EMPTY), _ARRAY_CANONICAL),
    ("empty", b"", None),
    ("count_word_only", word(2), None),
    ("count_past_end", word(2**40), None),
    ("offset_words_truncated", word(2) + word(64), None),
    ("element_offset_outside_body", _array_body([1000], _ELEM), None),
    ("element_offset_wraps", _array_body([2**256 - 32], _ELEM), None),
    ("element_head_truncated", _array_body([32], word(int(OWNER, 16))), None),
    (
        "element_values_offset_outside_body",
        _array_body([32], word(int(OWNER, 16)) + word(1000)),
        None,
    ),
    (
        "element_values_count_past_end",
        _array_body([32], word(int(OWNER, 16)) + word(64) + word(2**32)),
        None,
    ),
    # accepted non-canonical encodings
    (
        "trailing_garbage",
        _array_body([64, 192], _ELEM + _ELEM_EMPTY + b"garbage"),
        _ARRAY_CANONICAL,
    ),
    ("count_zero_with_trailing_word", word(0) + word(7), [0]),
    ("elements_alias_one_tail", _array_body([64, 64], _ELEM), _flat([(OWNER, [9]), (OWNER, [9])])),
    ("element_offset_unaligned", _array_body([33], b"\0" + _ELEM), _flat([(OWNER, [9])])),
    # the offset words read as an element: owner 0, values at the first word
    ("element_offsets_point_at_the_offset_words", _array_body([0, 0], b""), [2, 0, 0, 0, 0]),
    # the first element's values run into the second element's head
    (
        "element_values_overlap_next_element",
        _array_body([64, 192], word(int(OWNER, 16)) + word(64) + word(3) + word(9) + _ELEM_EMPTY),
        _flat([(OWNER, [9, int(OWNER, 16), 64]), (OWNER, [])]),
    ),
]

# (name, payload, expected): cases about the offset word that wraps the
# array, which only the tuple-wrapped paths read
_MALFORMED_ARRAY_WRAPPED_CASES = [
    ("wrapped_empty", b"", None),
    ("array_offset_word_only", word(32), None),
    ("array_offset_outside_payload", word(1000) + _MALFORMED_ARRAY_CASES[0][1], None),
    (
        "array_offset_skips_a_word",
        word(64) + word(0xDEAD) + _MALFORMED_ARRAY_CASES[0][1],
        _ARRAY_CANONICAL,
    ),
]


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
@pytest.mark.parametrize(
    ("body", "expected"),
    [pytest.param(body, expected, id=name) for name, body, expected in _MALFORMED_ARRAY_CASES],
)
def test_malformed_dynarray_of_structs_same_outcome_on_every_ingress_path(
    env, array_ingress, tx_failed, bound, body, expected
):
    for path in _INGRESS_PATHS:
        payload = body if path == "abi_decode_no_tuple" else word(32) + body
        _check_array_ingress(env, array_ingress[bound], tx_failed, path, payload, expected)


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(payload, expected, id=name)
        for name, payload, expected in _MALFORMED_ARRAY_WRAPPED_CASES
    ],
)
def test_malformed_dynarray_of_structs_offset_same_outcome_on_every_wrapped_path(
    env, array_ingress, tx_failed, bound, payload, expected
):
    for path in _INGRESS_PATHS[:-1]:
        _check_array_ingress(env, array_ingress[bound], tx_failed, path, payload, expected)


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
def test_dynarray_of_structs_offset_word_near_the_top(env, array_ingress, tx_failed, bound):
    # the offset points 27 bytes below the top of the address space. In
    # memory that is below the payload, which every path rejects. Calldata
    # args start at 4, so for the bounded array the pointer is past the end of
    # calldata, where reads are zero: the bounded decoder accepts an empty
    # array there, as it does for `DynArray[uint256, 3]`; the unbounded
    # decoder's wrap checks reject it.
    payload = word(2**256 - 31) + _MALFORMED_ARRAY_CASES[0][1]
    for path in _INGRESS_PATHS[:-1]:
        expected = [0] if bound != "INF" and path == "calldata" else None
        _check_array_ingress(env, array_ingress[bound], tx_failed, path, payload, expected)


def test_bounded_member_offset_wrapping_in_calldata(env, get_contract, tx_failed):
    # a calldata argument whose type contains an INF sequence is decoded
    # against calldatasize(), so a bounded member whose pointer lands just
    # below 2**256 (the end of its length word wraps) reverts, like the INF
    # member's would
    code = """
struct S:
    a: String[INF]
    b: String[32]

@external
def f(s: S) -> String[32]:
    return s.b
    """
    c = get_contract(code)
    selector = method_id("f((string,string))")
    # `s` starts after the selector and its head word, at calldata offset 36
    s = word(64) + word(96) + word(0) + word(1) + b"x".ljust(32, b"\0")
    ret = env.message_call(c.address, data=selector + word(32) + s)
    assert abi_decode("(string)", ret) == ("x",)

    wrapping = word(64) + word(2**256 - 32 - 36) + word(0)
    with tx_failed():
        env.message_call(c.address, data=selector + word(32) + wrapping)


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
@pytest.mark.parametrize("path", ["abi_decode", "returndata"])
def test_decoded_dynarray_element_copy_then_mutate(env, get_contract, bound, path):
    # every element's member has its own payload, exact-sized: a write
    # through an element copy reallocates and leaves the array untouched
    if path == "abi_decode":
        source = f"abi_decode(d, DynArray[Batch, {bound}])"
    else:
        source = "staticcall Source(a).data()"
    code = BATCH + f"""
interface Source:
    def data() -> DynArray[Batch, {bound}]: view

@external
def f(a: address, d: Bytes[INF]) -> (DynArray[uint256, INF], DynArray[uint256, INF], uint256):
    xs: DynArray[Batch, {bound}] = {source}
    b: Batch = xs[1]
    b.values.append(9)
    b.values[0] = 100
    return b.values, xs[1].values, len(xs[0].values)
    """

    c = get_contract(code)
    rows = [(OWNER, [5]), (OWNER, [1, 2, 3])]
    payload = eth_abi_encode(["(address,uint256[])[]"], [rows])
    source_contract = deploy_raw_returner(env, payload)
    assert c.f(source_contract.address, payload) == ([100, 2, 3, 9], [1, 2, 3], 1)


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
def test_extcall_dynarray_of_structs_return(env, get_contract, bound):
    code = BATCH + f"""
interface Source:
    def data() -> DynArray[Batch, {bound}]: nonpayable

@external
def f(a: address) -> (uint256, address, DynArray[uint256, INF]):
    xs: DynArray[Batch, {bound}] = extcall Source(a).data()
    return len(xs), xs[2].owner, xs[2].values
    """

    c = get_contract(code)
    rows = [(OWNER, []), (OWNER, [1]), ("0x" + "34" * 20, [7, 8])]
    source_contract = deploy_raw_returner(env, eth_abi_encode(["(address,uint256[])[]"], [rows]))
    assert c.f(source_contract.address) == (3, "0x" + "34" * 20, [7, 8])


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
def test_staticcall_dynarray_of_structs_return_with_default(env, get_contract, bound):
    # the default is a copy: neither the result nor the default observes a
    # write through the other
    code = BATCH + f"""
interface Source:
    def data() -> DynArray[Batch, {bound}]: view

@external
def f(a: address, b: Batch) -> (uint256, DynArray[uint256, INF], DynArray[uint256, INF]):
    fallback: DynArray[Batch, {bound}] = [b, b]
    r: DynArray[Batch, {bound}] = staticcall Source(a).data(default_return_value=fallback)
    c: Batch = r[0]
    c.values.append(9)
    r[0] = c
    d: Batch = fallback[1]
    d.values.append(8)
    fallback[1] = d
    return len(r), r[0].values, fallback[0].values
    """

    c = get_contract(code)
    empty_target = deploy_raw_returner(env, b"")
    assert c.f(empty_target.address, (OWNER, [1, 2])) == (2, [1, 2, 9], [1, 2])

    rows = [(OWNER, [5]), (OWNER, [6, 7]), (OWNER, [])]
    target = deploy_raw_returner(env, eth_abi_encode(["(address,uint256[])[]"], [rows]))
    assert c.f(target.address, (OWNER, [1, 2])) == (3, [5, 9], [1, 2])


# Encoding a DynArray of such structs: the buffer is sized at runtime from
# every element's member lengths.


def _batch_rows(n, m):
    return [("0x" + f"{i + 1:02d}" * 20, list(range(i * 100, i * 100 + m))) for i in range(n)]


_ROWS_ABI = "(address,uint256[])[]"


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
@pytest.mark.parametrize("n", [0, 1, 3])
@pytest.mark.parametrize("m", [0, 1, 40])
def test_return_dynarray_of_structs(env, get_contract, bound, n, m):
    code = BATCH + f"""
@external
def echo(bs: DynArray[Batch, {bound}]) -> DynArray[Batch, {bound}]:
    return bs
    """

    c = get_contract(code)
    rows = _batch_rows(n, m)
    calldata = method_id(f"echo({_ROWS_ABI})") + eth_abi_encode([_ROWS_ABI], [rows])
    assert env.message_call(c.address, data=calldata) == eth_abi_encode([_ROWS_ABI], [rows])


_OUTER = BATCH + """
struct Outer:
    tag: uint256
    batches: DynArray[Batch, 5]
"""
_OUTER_ABI = "(uint256,(address,uint256[])[])"


def test_return_dynarray_of_structs_with_array_member(env, get_contract):
    code = _OUTER + """
@external
def echo(os: DynArray[Outer, 2]) -> DynArray[Outer, 2]:
    return os
    """

    c = get_contract(code)
    rows = [(1, [(OWNER, [1, 2]), (OWNER, []), (OWNER, [3])]), (2, [])]
    calldata = method_id(f"echo({_OUTER_ABI}[])") + eth_abi_encode([f"{_OUTER_ABI}[]"], [rows])
    assert env.message_call(c.address, data=calldata) == eth_abi_encode([f"{_OUTER_ABI}[]"], [rows])


def test_return_dynarray_of_structs_other_members(env, get_contract):
    # a Bytes[INF] member, two INF members and a nested struct member
    code = """
struct Msg:
    kind: uint256
    payload: Bytes[INF]

struct Pair:
    left: DynArray[uint256, INF]
    right: DynArray[uint256, INF]

struct Wrapped:
    tag: uint256
    inner: Pair

@external
def msgs(xs: DynArray[Msg, INF]) -> DynArray[Msg, INF]:
    return xs

@external
def pairs(xs: DynArray[Pair, 3]) -> DynArray[Pair, 3]:
    return xs

@external
def wrapped(xs: DynArray[Wrapped, INF]) -> DynArray[Wrapped, INF]:
    return xs
    """

    c = get_contract(code)
    cases = [
        ("msgs", "(uint256,bytes)", [(1, b""), (2, b"x" * 40), (3, b"hello")]),
        ("pairs", "(uint256[],uint256[])", [([], [1]), ([2, 3], []), ([4], [5, 6, 7])]),
        ("wrapped", "(uint256,(uint256[],uint256[]))", [(9, ([1], [])), (8, ([], [2, 3]))]),
    ]
    for name, abi, rows in cases:
        calldata = method_id(f"{name}({abi}[])") + eth_abi_encode([f"{abi}[]"], [rows])
        assert env.message_call(c.address, data=calldata) == eth_abi_encode([f"{abi}[]"], [rows])


@pytest.mark.parametrize("bound", _ARRAY_BOUNDS)
def test_abi_encode_dynarray_of_structs(get_contract, bound):
    code = BATCH + f"""
@external
def enc(bs: DynArray[Batch, {bound}]) -> Bytes[INF]:
    return abi_encode(bs)

@external
def enc_no_tuple(bs: DynArray[Batch, {bound}]) -> Bytes[INF]:
    return abi_encode(bs, ensure_tuple=False)

@external
def enc_method_id(bs: DynArray[Batch, {bound}], x: uint256) -> Bytes[INF]:
    return abi_encode(bs, x, method_id=method_id("take((address,uint256[])[],uint256)"))
    """

    c = get_contract(code)
    for rows in [[], _batch_rows(1, 0), _batch_rows(3, 40)]:
        encoded = eth_abi_encode([_ROWS_ABI], [rows])
        assert c.enc(rows) == encoded
        # without the tuple wrapper there is no offset word
        assert c.enc_no_tuple(rows) == encoded[32:]
        assert c.enc_method_id(rows, 7) == method_id(
            "take((address,uint256[])[],uint256)"
        ) + eth_abi_encode([_ROWS_ABI, "uint256"], [rows, 7])


@pytest.mark.parametrize("n", [0, 1, 3])
def test_event_with_dynarray_of_structs(env, get_contract, n):
    code = BATCH + """
event Submitted:
    batches: DynArray[Batch, INF]
    nonce: uint256

@external
def submit(bs: DynArray[Batch, INF], nonce: uint256):
    log Submitted(batches=bs, nonce=nonce)
    """

    c = get_contract(code)
    rows = _batch_rows(n, 2)
    c.submit(rows, 7)
    _, data = env.get_logs(c, raw=True)[0]
    assert data == eth_abi_encode([_ROWS_ABI, "uint256"], [rows, 7])


def test_custom_error_with_dynarray_of_structs(get_contract):
    code = BATCH + """
error Rejected:
    batches: DynArray[Batch, 3]
    reason: uint256

@external
def boom(bs: DynArray[Batch, 3]):
    raise Rejected(batches=bs, reason=42)
    """

    c = get_contract(code)
    rows = _batch_rows(2, 3)
    with pytest.raises(ExecutionReverted) as excinfo:
        c.boom(rows)
    revert_hex = excinfo.value.args[0]
    assert bytes.fromhex(revert_hex.removeprefix("0x")) == method_id(
        "Rejected((address,uint256[])[],uint256)"
    ) + eth_abi_encode([_ROWS_ABI, "uint256"], [rows, 42])


def test_print_dynarray_of_structs(get_contract, compiler_settings):
    # as in `test_print_struct`: the wire format is checked in the runtime code
    code = BATCH + """
@external
def f(bs: DynArray[Batch, INF]) -> uint256:
    print(bs)
    print(bs, hardhat_compat=True)
    return len(bs)
    """

    c = get_contract(code)
    assert c.f(_batch_rows(2, 1)) == 2

    out = compile_code(code, output_formats=["bytecode_runtime"], settings=compiler_settings)
    runtime = out["bytecode_runtime"]
    assert method_id("log(string,bytes)").hex() in runtime
    assert b"((address,uint256[])[])".hex() in runtime
    assert method_id("log((address,uint256[])[])").hex() in runtime


def test_create_from_blueprint_with_dynarray_of_structs_arg(
    env, get_contract, deploy_blueprint_for
):
    child_code = BATCH + """
count: public(uint256)
total: public(uint256)

@deploy
def __init__(bs: DynArray[Batch, 3], tag: uint256):
    self.count = len(bs)
    acc: uint256 = tag
    for b: Batch in bs:
        for v: uint256 in b.values:
            acc += v
    self.total = acc
    """
    blueprint, _ = deploy_blueprint_for(child_code)

    deployer_code = BATCH + """
@external
def deploy(target: address, bs: DynArray[Batch, 3], tag: uint256) -> address:
    return create_from_blueprint(target, bs, tag)
    """

    deployer = get_contract(deployer_code)
    addr = deployer.deploy(blueprint.address, [(OWNER, [5, 6]), (OWNER, []), (OWNER, [7])], 100)
    assert eth_abi_decode(["uint256"], env.message_call(addr, data=method_id("count()"))) == (3,)
    assert eth_abi_decode(["uint256"], env.message_call(addr, data=method_id("total()"))) == (118,)


_ARRAY_TAKER = """
@external
def take(bs: DynArray[Batch, 3]) -> (uint256, uint256):
    total: uint256 = 0
    for b: Batch in bs:
        for v: uint256 in b.values:
            total += v
    return len(bs), total
"""


@pytest.mark.parametrize("n", [0, 1, 3])
def test_extcall_dynarray_of_structs_arg(get_contract, n):
    # one callee declares the member unbounded, the other with a bound; the
    # ABI is the same
    bounded_callee = get_contract("""
struct Batch:
    owner: address
    values: DynArray[uint256, 50]
""" + _ARRAY_TAKER)
    unbounded_callee = get_contract(BATCH + _ARRAY_TAKER)
    code = BATCH + """
interface Taker:
    def take(bs: DynArray[Batch, 3]) -> (uint256, uint256): nonpayable

@external
def f(target: address, bs: DynArray[Batch, 3]) -> (uint256, uint256):
    return extcall Taker(target).take(bs)
    """

    c = get_contract(code)
    rows = _batch_rows(n, 4)
    expected = (n, sum(sum(values) for _, values in rows))
    assert c.f(bounded_callee.address, rows) == expected
    assert c.f(unbounded_callee.address, rows) == expected


def test_empty_dynarray_of_structs(get_contract):
    code = BATCH + """
@external
def f() -> DynArray[Batch, 3]:
    return empty(DynArray[Batch, 3])

@external
def enc() -> Bytes[INF]:
    bs: DynArray[Batch, 3] = empty(DynArray[Batch, 3])
    return abi_encode(bs)

@external
def appended(b: Batch) -> DynArray[Batch, 3]:
    bs: DynArray[Batch, 3] = empty(DynArray[Batch, 3])
    bs.append(b)
    return bs
    """

    c = get_contract(code)
    assert c.f() == []
    assert c.enc() == eth_abi_encode([_ROWS_ABI], [[]])
    assert c.appended((OWNER, [1, 2])) == [(OWNER, [1, 2])]


def test_struct_with_array_member_built_then_returned(get_contract):
    code = _OUTER + """
@external
def f(b: Batch, c: Batch) -> Outer:
    o: Outer = empty(Outer)
    o.tag = 7
    o.batches.append(b)
    o.batches.append(c)
    return o
    """

    c = get_contract(code)
    assert c.f((OWNER, [1]), (OWNER, [2, 3])) == (7, [(OWNER, [1]), (OWNER, [2, 3])])


def test_dynarray_of_structs_copy_then_store_element(get_contract):
    code = BATCH + """
@external
def f(xs: DynArray[Batch, 3], other: Batch) -> (Bytes[INF], Bytes[INF]):
    ys: DynArray[Batch, 3] = xs
    zs: DynArray[Batch, 3] = ys
    ys[0] = other
    return abi_encode(ys), abi_encode(zs)
    """

    c = get_contract(code)
    rows = [(OWNER, [1, 2]), (OWNER, [])]
    other = ("0x" + "77" * 20, [9, 9, 9])
    changed, kept = c.f(rows, other)
    assert changed == eth_abi_encode([_ROWS_ABI], [[other, rows[1]]])
    assert kept == eth_abi_encode([_ROWS_ABI], [rows])


def test_struct_with_array_member_copy_then_append(get_contract):
    code = _OUTER + """
@external
def f(o: Outer, b: Batch) -> (Bytes[INF], Bytes[INF]):
    p: Outer = o
    q: Outer = p
    p.batches.append(b)
    return abi_encode(p), abi_encode(q)
    """

    c = get_contract(code)
    o = (3, [(OWNER, [1])])
    b = (OWNER, [2, 3])
    appended, kept = c.f(o, b)
    assert appended == eth_abi_encode([_OUTER_ABI], [(3, [(OWNER, [1]), b])])
    assert kept == eth_abi_encode([_OUTER_ABI], [o])


def test_dynarray_element_encodes_the_member_length(get_contract):
    # the element is stored from a local whose member has spare capacity
    code = BATCH + """
@external
def f() -> DynArray[Batch, 3]:
    b: Batch = empty(Batch)
    b.values.append(1)
    b.values.append(2)
    b.values.append(3)
    b.values.pop()
    xs: DynArray[Batch, 3] = [b]
    xs.append(b)
    return xs
    """

    c = get_contract(code)
    assert c.f() == [(ZERO_ADDRESS, [1, 2]), (ZERO_ADDRESS, [1, 2])]


def test_dynarray_of_structs_mutation_after_encode(get_contract):
    code = BATCH + """
@external
def f(xs: DynArray[Batch, 3]) -> (Bytes[INF], Bytes[INF]):
    ys: DynArray[Batch, 3] = xs
    before: Bytes[INF] = abi_encode(ys)
    b: Batch = ys[0]
    b.values.append(9)
    ys[0] = b
    return before, abi_encode(ys)
    """

    c = get_contract(code)
    rows = [(OWNER, [1]), (OWNER, [])]
    before, after = c.f(rows)
    assert before == eth_abi_encode([_ROWS_ABI], [rows])
    assert after == eth_abi_encode([_ROWS_ABI], [[(OWNER, [1, 9]), rows[1]]])


_HOLDER = BATCH + """
struct Holder:
    bs: DynArray[Batch, INF]
    n: uint256
"""
_HOLDER_ABI = "((address,uint256[])[],uint256)"


@pytest.mark.parametrize("n", [0, 1, 3])
def test_struct_with_unbounded_array_member_roundtrip(env, get_contract, n):
    code = _HOLDER + """
@external
def echo(h: Holder) -> Holder:
    return h
    """

    c = get_contract(code)
    h = (_batch_rows(n, 2), 7)
    calldata = method_id(f"echo({_HOLDER_ABI})") + eth_abi_encode([_HOLDER_ABI], [h])
    assert env.message_call(c.address, data=calldata) == eth_abi_encode([_HOLDER_ABI], [h])


@pytest.mark.parametrize(
    "write,expected_src,expected_copy",
    [
        ("k.bs.append(c)", "prepared", "grown"),
        ("src.bs.append(c)", "grown", "prepared"),
        ("k.bs[0] = c", "prepared", "stored"),
    ],
)
def test_struct_with_unbounded_array_member_copy_is_independent(
    get_contract, write, expected_src, expected_copy
):
    # the source is appended to twice first, so its array has room to grow in
    # place (see PREPARE)
    code = _HOLDER + f"""
@external
def f(h: Holder, b: Batch, c: Batch) -> (Bytes[INF], Bytes[INF]):
    src: Holder = h
    src.bs.append(b)
    src.bs.append(b)
    k: Holder = src
    {write}
    return abi_encode(src), abi_encode(k)
    """

    c = get_contract(code)
    first = ("0x" + "44" * 20, [1])
    b = (OWNER, [2, 3])
    other = ("0x" + "77" * 20, [9, 9])
    values = {
        "prepared": ([first, b, b], 5),
        "grown": ([first, b, b, other], 5),
        "stored": ([other, b, b], 5),
    }

    def enc(name):
        return eth_abi_encode([_HOLDER_ABI], [values[name]])

    assert c.f(([first], 5), b, other) == (enc(expected_src), enc(expected_copy))


# A list literal of such structs as an encoded value: an external call
# argument (a bounded and a wildcard parameter) and an event member.
def test_list_literal_of_structs_encoded(env, get_contract):
    callee = get_contract(BATCH + """
@external
@view
def take(bs: DynArray[Batch, 3]) -> Bytes[INF]:
    return abi_encode(bs)

@external
@view
def src() -> Batch:
    return Batch(owner=self, values=[7, 8])
    """)

    code = BATCH + """
interface Taker:
    def take(bs: DynArray[Batch, 3]) -> Bytes[INF]: nonpayable

interface AnyTaker:
    def take(bs: DynArray[Batch, ...]) -> Bytes[INF]: view
    def src() -> Batch: view

event Submitted:
    bs: DynArray[Batch, 3]

@external
def pair(target: address, b: Batch, c: Batch) -> Bytes[INF]:
    return extcall Taker(target).take([b, c])

@external
def fetched(target: address) -> Bytes[INF]:
    return staticcall AnyTaker(target).take([staticcall AnyTaker(target).src()])

@external
def submit(b: Batch):
    log Submitted(bs=[b])
    """

    c = get_contract(code)
    b = (OWNER, [1, 2, 3])
    other = ("0x" + "22" * 20, [])
    assert c.pair(callee.address, b, other) == eth_abi_encode([_ROWS_ABI], [[b, other]])
    expected = eth_abi_encode([_ROWS_ABI], [[(callee.address, [7, 8])]])
    assert c.fetched(callee.address) == expected

    c.submit(b)
    _, data = env.get_logs(c, raw=True)[0]
    assert data == eth_abi_encode([_ROWS_ABI], [[b]])
