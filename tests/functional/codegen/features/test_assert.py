import pytest

from vyper.compiler.settings import OptimizationLevel
from vyper.exceptions import InvalidType, StateAccessViolation


def test_assert_refund(env, get_contract, tx_failed):
    code = """
@external
def foo():
    raise
    """
    c = get_contract(code)
    env.set_balance(env.deployer, 10**7)
    gas_sent = 10**6
    with tx_failed():
        c.foo(gas=gas_sent, gas_price=10)

    # check we issued `revert`, which does not consume all gas
    assert env.last_result.gas_used < gas_sent


def test_assert_reason(env, get_contract, tx_failed):
    code = """
err: String[32]

@external
def test(a: int128) -> int128:
    assert a > 1, "larger than one please"
    return 1 + a

@external
def test2(a: int128, b: int128, extra_reason: String[32]) -> int128:
    c: int128 = 11
    assert a > 1, "a is not large enough"
    assert b == 1, concat("b may only be 1", extra_reason)
    return a + b + c

@external
def test3(reason_str: String[32]):
    raise reason_str

@external
def test4(a: int128, reason_str: String[32]) -> int128:
    self.err = reason_str
    assert a > 1, self.err
    return 1 + a

@external
def test5(reason_str: String[32]):
    self.err = reason_str
    raise self.err
    """
    c = get_contract(code)

    assert c.test(2) == 3
    with tx_failed(exc_text="larger than one please"):
        c.test(0)

    # a = 0, b = 1
    with tx_failed(exc_text="a is not large enough"):
        c.test2(0, 1, "")

    # a = 1, b = 0
    with tx_failed(exc_text="b may only be 1 because I said so"):
        c.test2(2, 2, " because I said so")

    # return correct value
    assert c.test2(5, 1, "") == 17

    with tx_failed(exc_text="An exception"):
        c.test3("An exception")

    assert c.test4(2, "msg") == 3

    with tx_failed(exc_text="larger than one again please"):
        c.test4(0, "larger than one again please")

    with tx_failed(exc_text="A storage exception"):
        c.test5("A storage exception")


invalid_code = [
    """
@external
def test(a: int128) -> int128:
    assert a > 1, ""
    return 1 + a
    """,
    """
@external
def test(a: int128) -> int128:
    raise ""
    """,
    """
@external
def test():
    assert create_minimal_proxy_to(self)
    """,
]


@pytest.mark.parametrize("code", invalid_code)
def test_invalid_assertions(get_contract, assert_compile_failed, code):
    assert_compile_failed(lambda: get_contract(code))


def test_reason_string_literal_exceeds_max_length(get_contract, assert_compile_failed):
    # a string-literal revert reason longer than 1024 bytes must be rejected,
    # just like an over-long `String[N]` variable would be. See issue #3252.
    long_reason = "a" * 1025
    raise_code = f"""
@external
def foo():
    raise "{long_reason}"
    """
    assert_code = f"""
@external
def foo():
    assert False, "{long_reason}"
    """
    assert_compile_failed(lambda: get_contract(raise_code), InvalidType)
    assert_compile_failed(lambda: get_contract(assert_code), InvalidType)


def test_reason_modifying_call_is_rejected(get_contract, assert_compile_failed):
    # the revert reason is compiled in a constant context, so a state
    # modifying call there must be rejected by the typechecker rather than
    # reaching codegen (where it used to panic). See issue #4966.
    preamble = """
interface I:
    def get_msg() -> String[20]: nonpayable

error Failed:
    reason: String[20]

counter: uint256
messages: DynArray[String[20], 1]

@internal
def _bump() -> String[20]:
    self.counter += 1
    return "bumped"
    """
    bodies = [
        "assert x, extcall I(target).get_msg()",
        "raise extcall I(target).get_msg()",
        "assert x, self._bump()",
        "raise self._bump()",
        "assert x, Failed(reason=extcall I(target).get_msg())",
        "raise Failed(reason=self._bump())",
        "raise self.messages.pop()",
        "assert x, self.messages.pop()",
        "raise Failed(reason=self.messages.pop())",
    ]
    for body in bodies:
        code = f"""
{preamble}
@external
def foo(x: bool, target: address):
    {body}
        """
        assert_compile_failed(lambda code=code: get_contract(code), StateAccessViolation)


@pytest.mark.requires_evm_version("cancun")
def test_reason_transient_mutation_is_rejected(get_contract, assert_compile_failed):
    # same as above, for a member call that mutates a transient variable
    preamble = """
error Failed:
    reason: String[20]

messages: transient(DynArray[String[20], 1])
    """
    bodies = [
        "raise self.messages.pop()",
        "assert x, self.messages.pop()",
        "raise Failed(reason=self.messages.pop())",
    ]
    for body in bodies:
        code = f"""
{preamble}
@external
def foo(x: bool):
    {body}
        """
        assert_compile_failed(lambda code=code: get_contract(code), StateAccessViolation)


def test_reason_staticcall_is_allowed(env, get_contract, tx_failed):
    callee = """
@external
@view
def get_msg() -> String[20]:
    return "from callee"
    """
    code = """
interface I:
    def get_msg() -> String[20]: view

@external
def foo(x: bool, target: address):
    assert x, staticcall I(target).get_msg()
    """
    target = get_contract(callee)
    c = get_contract(code)
    c.foo(True, target.address)
    with tx_failed(exc_text="from callee"):
        c.foo(False, target.address)


def test_reason_string_literal_at_max_length(get_contract):
    # a string-literal revert reason of exactly 1024 bytes is still valid, for
    # both `raise` and `assert`. See issue #3252.
    max_reason = "a" * 1024
    raise_code = f"""
@external
def foo():
    raise "{max_reason}"
    """
    assert_code = f"""
@external
def foo():
    assert False, "{max_reason}"
    """
    assert get_contract(raise_code) is not None
    assert get_contract(assert_code) is not None


valid_code = [
    """
@external
def mint(_to: address, _value: uint256):
    raise
    """,
    """
@internal
def ret1() -> int128:
    return 1
@external
def test():
    assert self.ret1() == 1
    """,
    """
@external
def test():
    assert raw_call(msg.sender, b'', max_outsize=1, gas=10, value=1000*1000) == b''
    """,
    """
@external
def test():
    assert create_minimal_proxy_to(self) == self
    """,
]


@pytest.mark.parametrize("code", valid_code)
def test_valid_assertions(get_contract, code):
    get_contract(code)


def test_assert_staticcall(get_contract, env, tx_failed):
    foreign_code = """
state: uint256
@external
def not_really_constant() -> uint256:
    self.state += 1
    return self.state
    """
    code = """
interface ForeignContract:
    def not_really_constant() -> uint256: view

@external
def test(c: ForeignContract):
    assert staticcall c.not_really_constant() == 1
    """
    c1 = get_contract(foreign_code)
    c2 = get_contract(code)

    # static call prohibits state change
    with tx_failed():
        c2.test(c1.address)


def test_assert_in_for_loop(get_contract, tx_failed):
    code = """
@external
def test(x: uint256[3]) -> bool:
    for i: uint256 in range(3):
        assert x[i] < 5
    return True
    """

    c = get_contract(code)

    c.test([1, 2, 3])
    with tx_failed():
        c.test([5, 1, 3])
    with tx_failed():
        c.test([1, 5, 3])
    with tx_failed():
        c.test([1, 3, 5])


def test_assert_with_reason_in_for_loop(get_contract, tx_failed):
    code = """
@external
def test(x: uint256[3]) -> bool:
    for i: uint256 in range(3):
        assert x[i] < 5, "because reasons"
    return True
    """

    c = get_contract(code)

    c.test([1, 2, 3])
    with tx_failed():
        c.test([5, 1, 3])
    with tx_failed():
        c.test([1, 5, 3])
    with tx_failed():
        c.test([1, 3, 5])


def test_assert_reason_revert_length(env, get_contract, tx_failed):
    code = """
@external
def test() -> int128:
    assert 1 == 2, "oops"
    return 1
"""
    c = get_contract(code)
    with tx_failed(exc_text="oops"):
        c.test()


@pytest.mark.parametrize(
    "reason",
    [
        "the argument must be larger than ten, but it was not",
        "the argument must be larger than ten, but it was not; please retry with a larger value",
    ],
)
@pytest.mark.parametrize("opt", [OptimizationLevel.GAS, OptimizationLevel.CODESIZE])
def test_assert_reason_long_literal(get_contract, tx_failed, reason, opt):
    assert len(reason) > 32
    code = f"""
@external
def foo(a: uint256) -> uint256:
    assert a > 10, "{reason}"
    return a
    """
    c = get_contract(code, override_opt_level=opt)
    assert c.foo(11) == 11
    with tx_failed(exc_text=reason):
        c.foo(10)


def test_assert_reason_from_internal_call_wins(get_contract, tx_failed):
    # the callee's assert fails first, so its reason must be the revert data,
    # even though the caller's overflow check on `x + 1` would also fail.
    code = """
counter: uint256

@internal
def bar(y: uint256):
    self.counter += y
    assert y > 7, "bar failed"
    self.counter += y * 3

@external
def foo(x: uint256, y: uint256) -> uint256:
    self.bar(y)
    return x + 1

@external
def baz(y: uint256):
    # `bar` stays a call: the inliner always inlines a single call site,
    # and a multi-site function only when it is under the inline threshold
    self.bar(y)
    self.bar(y)
    """
    c = get_contract(code)
    with tx_failed(exc_text="bar failed"):
        c.foo(2**256 - 1, 0)
