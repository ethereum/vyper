import copy
from contextlib import contextmanager
from pathlib import Path
from random import Random
from typing import Generator

import hypothesis
import pytest
from _pytest.fixtures import FixtureRequest
from eth_keys.datatypes import PrivateKey
from hexbytes import HexBytes

import tests.hevm
import vyper.evm.opcodes as evm_opcodes
from tests.evm_backends.base_env import BaseEnv, DeploymentOrigin, ExecutionReverted
from tests.evm_backends.pyevm_env import PyEvmEnv
from tests.evm_backends.revm_env import RevmEnv
from tests.exports import TestExporter
from tests.utils import working_directory
from vyper import compiler
from vyper.codegen_legacy.ir_node import IRnode
from vyper.compiler import compile_code
from vyper.compiler.input_bundle import FilesystemInputBundle
from vyper.compiler.settings import OptimizationLevel, Settings, set_global_settings
from vyper.exceptions import EvmVersionException, StructureException
from vyper.ir import compile_ir, optimizer
from vyper.utils import keccak256

############
# PATCHING #
############


# disable hypothesis deadline globally
hypothesis.settings.register_profile("ci", deadline=None)
hypothesis.settings.load_profile("ci")


def pytest_addoption(parser):
    parser.addoption(
        "--optimize",
        choices=["codesize", "gas", "none", "O1", "O2", "O3", "Os"],
        default="gas",
        help="change optimization mode",
    )
    parser.addoption("--enable-compiler-debug-mode", action="store_true")
    parser.addoption("--experimental-codegen", action="store_true")
    parser.addoption("--tracing", action="store_true")
    parser.addoption("--hevm", action="store_true")

    parser.addoption(
        "--evm-version",
        choices=list(evm_opcodes.EVM_VERSIONS.keys()),
        default="prague",
        help="set evm version",
    )

    parser.addoption(
        "--evm-backend", choices=["py-evm", "revm"], default="revm", help="set evm backend"
    )

    parser.addoption("--export", help="enable test data exporting to specified directory")


@pytest.fixture(scope="module")
def output_formats(experimental_codegen):
    output_formats = compiler.OUTPUT_FORMATS.copy()

    to_drop = ("cfg", "cfg_runtime", "archive", "archive_b64", "solc_json")
    if experimental_codegen:
        # venom bytecode does not derive from legacy IR; these formats run
        # legacy codegen on the side, which cannot lower venom-only types
        # (unbounded sequence types) and still panics on subscript overlaps
        # that codegen_venom handles.
        to_drop += ("ir_dict", "ir_runtime_dict")

    for s in to_drop:
        del output_formats[s]

    return output_formats


@pytest.fixture(scope="session")
def optimize(pytestconfig):
    flag = pytestconfig.getoption("optimize")
    return OptimizationLevel.from_string(flag)


@pytest.fixture(scope="session")
def debug(pytestconfig):
    debug = pytestconfig.getoption("enable_compiler_debug_mode")
    assert isinstance(debug, bool)
    return debug


@pytest.fixture(scope="session")
def experimental_codegen(pytestconfig):
    ret = pytestconfig.getoption("experimental_codegen")
    assert isinstance(ret, bool)
    return ret


@pytest.fixture
def compile_inf_code(experimental_codegen):
    """
    Compile code that uses unbounded sequence types. Only venom can lower
    them; legacy codegen rejects them at analysis time.
    """

    def _compile(code, **kwargs):
        if experimental_codegen:
            return compile_code(code, **kwargs)
        with pytest.raises(StructureException) as e:
            compile_code(code, **kwargs)
        assert e.value.message == "unbounded sequence types require --experimental-codegen"
        return None

    return _compile


@pytest.fixture(scope="session")
def evm_version(pytestconfig):
    # note: configure the evm version that we emit code for.
    # The env will read this fixture and apply the evm version there.
    return pytestconfig.getoption("evm_version")


# This is a separate flag from just setting `-m hevm`, since it turns out
# that marker detection is somewhat cumbersome in pytest. To run hevm tests,
# run `./quicktest.sh -m hevm --hevm`, combining the CLI arguments.
@pytest.fixture(scope="session", autouse=True)
def set_hevm(pytestconfig):
    flag_value = pytestconfig.getoption("hevm")
    assert isinstance(flag_value, bool)
    # set a global, this way helper functions can be defined without
    # reference to pytest fixtures.
    tests.hevm.HAS_HEVM = flag_value


@pytest.fixture(scope="session")
def hevm(pytestconfig, set_hevm):
    return tests.hevm.HAS_HEVM


@pytest.fixture(scope="session")
def evm_backend(pytestconfig):
    backend_str = pytestconfig.getoption("evm_backend")
    return {"py-evm": PyEvmEnv, "revm": RevmEnv}[backend_str]


@pytest.fixture(scope="session")
def tracing(pytestconfig):
    return pytestconfig.getoption("tracing")


@pytest.fixture
def chdir_tmp_path(tmp_path):
    # this is useful for when you want imports to have relpaths
    with working_directory(tmp_path):
        yield


# CMC 2024-03-01 this doesn't need to be a fixture
@pytest.fixture
def keccak():
    return keccak256


@pytest.fixture
def make_file(tmp_path):
    # writes file_contents to file_name, creating it in the
    # tmp_path directory. returns final path.
    def fn(file_name, file_contents):
        path = tmp_path / file_name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            f.write(file_contents)

        return path

    return fn


# this can either be used for its side effects (to prepare a call
# to get_contract), or the result can be provided directly to
# compile_code / CompilerData.
@pytest.fixture
def make_input_bundle(tmp_path, make_file):
    def fn(sources_dict):
        for file_name, file_contents in sources_dict.items():
            make_file(file_name, file_contents)
        return FilesystemInputBundle([tmp_path])

    return fn


@pytest.fixture(scope="module")
def gas_limit():
    # set absurdly high gas limit so that london basefee never adjusts
    # (note: 2**63 - 1 is max that py-evm allows)
    return 10**10


@pytest.fixture(scope="module")
def account_keys():
    random = Random(b"vyper")
    return [PrivateKey(random.randbytes(32)) for _ in range(10)]


@pytest.fixture(scope="session")
def exporter(request: FixtureRequest):
    export_dir_str = request.config.getoption("export")
    if not export_dir_str:
        yield None
        return

    export_dir = Path(export_dir_str)
    export_dir.mkdir(parents=True, exist_ok=True)

    project_root = request.config.rootpath
    test_root = (project_root / "tests").resolve()

    e = TestExporter(export_dir, test_root)
    request.config.active_test_exporter = e
    yield e

    e.finalize_export()
    request.config.active_test_exporter = None


@pytest.fixture(scope="module")
def env(gas_limit, evm_version, evm_backend, tracing, account_keys, exporter) -> BaseEnv:
    return evm_backend(
        gas_limit=gas_limit,
        tracing=tracing,
        block_number=1,
        evm_version=evm_version,
        account_keys=account_keys,
        exporter=exporter,
    )


@pytest.fixture(scope="module")
def get_contract_from_ir(env, optimize):
    def ir_compiler(ir, *args, **kwargs):
        ir = IRnode.from_list(ir)
        if not kwargs.pop("optimize", optimize).uses_lowering_only_ir():
            ir = optimizer.optimize(ir)

        assembly = compile_ir.compile_to_assembly(ir, optimize=optimize)
        bytecode, _ = compile_ir.assembly_to_evm(assembly)

        export_metadata = None
        if env.exporter:
            ir_str = str(ir)
            export_metadata = {"raw_ir": ir_str, "deployment_origin": DeploymentOrigin.IR}

        abi = kwargs.pop("abi", [])
        return env.deploy(abi, bytecode, *args, export_metadata=export_metadata, **kwargs)

    return ir_compiler


@pytest.fixture(scope="module", autouse=True)
def compiler_settings(optimize, experimental_codegen, evm_version, debug):
    compiler.settings.DEFAULT_ENABLE_DECIMALS = True
    settings = Settings(
        optimize=optimize,
        evm_version=evm_version,
        experimental_codegen=experimental_codegen,
        debug=debug,
    )
    set_global_settings(settings)
    return settings


_HEVM_MARKER = None


# request.node.get_closest_marker does something different if fixture is module-scoped,
# workaround with a global variable
@pytest.fixture(autouse=True)
def hevm_marker(request):
    global _HEVM_MARKER

    _HEVM_MARKER = request.node.get_closest_marker("hevm")


@pytest.fixture(scope="module")
def get_contract(env, optimize, output_formats, compiler_settings, hevm, request):
    def fn(source_code, *args, **kwargs):
        if "override_opt_level" in kwargs:
            kwargs["compiler_settings"] = Settings(
                **dict(compiler_settings.__dict__, optimize=kwargs.pop("override_opt_level"))
            )

        global _HEVM_MARKER
        if hevm and _HEVM_MARKER is not None:
            settings1 = copy.copy(compiler_settings)
            settings1.experimental_codegen = False
            settings1.optimize = OptimizationLevel.NONE
            settings2 = copy.copy(compiler_settings)
            settings2.experimental_codegen = True
            settings2.optimize = OptimizationLevel.NONE

            bytecode1 = compile_code(
                source_code,
                output_formats=("bytecode_runtime",),
                settings=settings1,
                input_bundle=kwargs.get("input_bundle"),
            )["bytecode_runtime"]
            bytecode2 = compile_code(
                source_code,
                output_formats=("bytecode_runtime",),
                settings=settings2,
                input_bundle=kwargs.get("input_bundle"),
            )["bytecode_runtime"]
            tests.hevm.hevm_check_bytecode(bytecode1, bytecode2, addl_args=_HEVM_MARKER.args)

        return env.deploy_source(source_code, output_formats, *args, **kwargs)

    return fn


@pytest.fixture(scope="module")
def deploy_blueprint_for(env, output_formats):
    def fn(source_code, *args, **kwargs):
        # we don't pass any settings, but it will pick up the global settings
        return env.deploy_blueprint(source_code, output_formats, *args, **kwargs)

    return fn


@pytest.fixture(scope="module")
def get_logs(env):
    return env.get_logs


# TODO: this should not be a fixture.
# remove me and replace all uses with `with pytest.raises`.
@pytest.fixture
def assert_compile_failed(tx_failed):
    def assert_compile_failed(function_to_test, exception=Exception):
        with tx_failed(exception):
            function_to_test()

    return assert_compile_failed


@pytest.fixture
def create2_address_of(keccak):
    def _f(_addr, _salt, _initcode):
        prefix = HexBytes("0xff")
        addr = HexBytes(_addr)
        salt = HexBytes(_salt)
        initcode = HexBytes(_initcode)
        return keccak(prefix + addr + salt + keccak(initcode))[12:]

    return _f


@pytest.fixture
def side_effects_contract(get_contract):
    def generate(ret_type):
        """
        Generates a Vyper contract with an external `foo()` function, which
        returns the specified return value of the specified return type, for
        testing side effects using the `assert_side_effects_invoked` fixture.
        """
        code = f"""
counter: public(uint256)

@external
def foo(s: {ret_type}) -> {ret_type}:
    self.counter += 1
    return s
    """
        return get_contract(code)

    return generate


@pytest.fixture
def assert_side_effects_invoked():
    def assert_side_effects_invoked(side_effects_contract, side_effects_trigger, n=1):
        start_value = side_effects_contract.counter()

        side_effects_trigger()

        end_value = side_effects_contract.counter()
        assert end_value == start_value + n

    return assert_side_effects_invoked


# should probably be renamed since there is no longer a transaction object
@pytest.fixture(scope="module")
def tx_failed(env):
    @contextmanager
    def fn(exception=ExecutionReverted, exc_text=None):
        with pytest.raises(exception) as excinfo:
            yield

        if exc_text:
            # TODO test equality
            assert exc_text in str(excinfo.value), (exc_text, excinfo.value)

    return fn


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef, request):
    exporter = getattr(request.config, "active_test_exporter", None)
    if not exporter:
        yield
        return

    if fixturedef.cached_result is not None:
        yield
        return

    is_tracked = exporter.set_item(fixturedef, request=request)

    yield

    if not is_tracked:
        return

    exporter.finalize_item(fixturedef)


def pytest_runtest_setup(item):
    marker = item.get_closest_marker("skip_at_optimization")
    if marker is None:
        return

    assert marker.args, "skip_at_optimization requires at least one optimization level"
    assert all(isinstance(level, OptimizationLevel) for level in marker.args)
    assert set(marker.kwargs) == {"reason"}
    reason = marker.kwargs["reason"]
    assert isinstance(reason, str) and reason

    level = OptimizationLevel.from_string(item.config.getoption("optimize"))
    if level in marker.args:
        pytest.skip(f"{reason}; skipped at --optimize {level}")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item) -> Generator:
    marker = item.get_closest_marker("requires_evm_version")
    if marker:
        assert len(marker.args) == 1
        version = marker.args[0]
        if not evm_opcodes.version_check(begin=version):
            item.add_marker(
                pytest.mark.xfail(reason="Wrong EVM version", raises=EvmVersionException)
            )

    active_exporter = getattr(item.config, "active_test_exporter", None)
    if active_exporter:
        active_exporter.set_item(item)

    try:
        # Isolate tests by reverting the state of the environment after each test
        env = item.funcargs.get("env")
        if env:
            with env.anchor():
                yield
        else:
            yield
    finally:
        if active_exporter:
            active_exporter.finalize_test()
