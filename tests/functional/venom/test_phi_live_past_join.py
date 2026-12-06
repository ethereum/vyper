"""
Regression test for GH issue 5467: a phi operand stayed live past a nested
join, but liveness conflated that independent use with its use as a phi
operand on another edge.
"""

import pytest

from vyper.compiler.settings import OptimizationLevel, Settings

OPT_LEVELS = [
    OptimizationLevel.NONE,
    OptimizationLevel.O1,
    OptimizationLevel.GAS,
    OptimizationLevel.CODESIZE,
    OptimizationLevel.O3,
]


def _venom_settings(compiler_settings, opt_level):
    return Settings(
        **dict(compiler_settings.__dict__, experimental_codegen=True, optimize=opt_level)
    )


@pytest.mark.parametrize("opt_level", OPT_LEVELS)
def test_phi_operand_live_past_join(get_contract, compiler_settings, opt_level):
    code = """
@external
def f(a: uint256, b: uint256) -> (uint256, uint256, int256):
    v2: uint256 = b
    if b < 5:
        v2 = 3
    v8: uint256 = v2
    if b > 7:
        if a == a:
            pass
        else:
            v8 = 2
    elif a != 0:
        for i: uint256 in range(1):
            v2 += 1
    return v2, v8, 0
    """
    c = get_contract(code, compiler_settings=_venom_settings(compiler_settings, opt_level))

    assert c.f(1, 2) == (4, 3, 0)
