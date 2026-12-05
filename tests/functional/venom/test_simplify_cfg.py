from vyper.compiler import compile_code
from vyper.compiler.settings import OptimizationLevel, Settings


def test_o3_simplify_cfg_mutated_successor_set():
    # Regression test for GH issue #5466.
    code = """
@external
def t(a: uint256, c: bool) -> uint256:
    if c:
        for i: uint256 in range(a, bound=4):
            pass
        y: uint256 = a if c else (1 if c else 2)
    return 0
    """
    settings = Settings(experimental_codegen=True, optimize=OptimizationLevel.O3)
    compile_code(code, settings=settings)
