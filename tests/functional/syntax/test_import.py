import pytest

from vyper import compiler
from vyper.exceptions import ModuleNotFound, StructureException

CODE_TOP = """
import subdir0.lib0 as lib0
@external
def foo():
    lib0.foo()
"""

CODE_LIB1 = """
def foo():
    pass
"""


def test_implicitly_relative_import_crashes(make_input_bundle):
    lib0 = """
import subdir1.lib1 as lib1
def foo():
    lib1.foo()
    """

    input_bundle = make_input_bundle(
        {"top.vy": CODE_TOP, "subdir0/lib0.vy": lib0, "subdir0/subdir1/lib1.vy": CODE_LIB1}
    )

    file_input = input_bundle.load_file("top.vy")
    with pytest.raises(ModuleNotFound) as e:
        compiler.compile_from_file_input(file_input, input_bundle=input_bundle)
    assert "lib0.vy:" in str(e.value)


def test_implicitly_relative_import_crashes_2(make_input_bundle):
    lib0 = """
from subdir1 import lib1 as lib1
def foo():
    lib1.foo()
    """

    input_bundle = make_input_bundle(
        {"top.vy": CODE_TOP, "subdir0/lib0.vy": lib0, "subdir0/subdir1/lib1.vy": CODE_LIB1}
    )

    file_input = input_bundle.load_file("top.vy")
    with pytest.raises(ModuleNotFound) as e:
        compiler.compile_from_file_input(file_input, input_bundle=input_bundle)
    assert "lib0.vy:" in str(e.value)


def test_relative_import_searches_only_current_path(make_input_bundle):
    top = """
from subdir import b as b
@external
def foo():
    b.foo()
    """

    a = """
def foo():
    pass
    """

    b = """
from . import a as a
def foo():
    a.foo()
    """

    input_bundle = make_input_bundle({"top.vy": top, "a.vy": a, "subdir/b.vy": b})
    file_input = input_bundle.load_file("top.vy")

    with pytest.raises(ModuleNotFound) as e:
        compiler.compile_from_file_input(file_input, input_bundle=input_bundle)
    assert "b.vy:" in str(e.value)


def test_relative_import_works_with_multiple_interfaces(make_input_bundle):
    top = """
from subdir import a, b
@external
def foo():
    a.foo()
    b.bar()
    """

    a = """
def foo():
    pass
    """

    b = """
def bar():
    pass
    """

    input_bundle = make_input_bundle({"top.vy": top, "subdir/a.vy": a, "subdir/b.vy": b})
    compiler.compile_from_file_input(top, input_bundle=input_bundle)


def test_absolute_import_within_relative_import(make_input_bundle):
    top = """
import subdir0.subdir1.c as c
@external
def foo():
    c.foo()
        """
    a = """
import subdir0.b as b
def foo():
    b.foo()
            """
    b = """
def foo():
    pass
        """

    c = """
from .. import a as a
def foo():
    a.foo()
        """

    input_bundle = make_input_bundle(
        {"top.vy": top, "subdir0/a.vy": a, "subdir0/b.vy": b, "subdir0/subdir1/c.vy": c}
    )
    compiler.compile_code(top, input_bundle=input_bundle)


def test_absolute_path_passes(make_input_bundle):
    lib0 = """
import subdir0.subdir1.lib1 as lib1
def foo():
    lib1.foo()
    """

    input_bundle = make_input_bundle(
        {"top.vy": CODE_TOP, "subdir0/lib0.vy": lib0, "subdir0/subdir1/lib1.vy": CODE_LIB1}
    )
    compiler.compile_code(CODE_TOP, input_bundle=input_bundle)


def test_absolute_path_passes_2(make_input_bundle):
    lib0 = """
from .subdir1 import lib1 as lib1
def foo():
    lib1.foo()
    """

    input_bundle = make_input_bundle(
        {"top.vy": CODE_TOP, "subdir0/lib0.vy": lib0, "subdir0/subdir1/lib1.vy": CODE_LIB1}
    )
    compiler.compile_code(CODE_TOP, input_bundle=input_bundle)


def test_absolute_path_without_alias_fails(make_input_bundle):
    top = """
import subdir0.lib0
@external
def foo():
    pass
"""
    lib0 = ""

    input_bundle = make_input_bundle({"top.vy": top, "subdir0/lib0.vy": lib0})

    with pytest.raises(StructureException) as e:
        compiler.compile_code(top, input_bundle=input_bundle)

    assert "import requires an accompanying `as` statement" in e.value.message


def test_absolute_import_works_with_multiple_interfaces(make_input_bundle):
    top = """
import a
import subdir.b as b
@external
def foo():
    a.foo()
    b.bar()
    """

    a = """
def foo():
    pass
    """

    b = """
def bar():
    pass
    """

    input_bundle = make_input_bundle({"top.vy": top, "a.vy": a, "subdir/b.vy": b})
    compiler.compile_from_file_input(top, input_bundle=input_bundle)


BAD_JSON_INTERFACES = [
    "{this is not valid json",
    "",
    '[{"type": "function", "name": "foo"',
    "[1, 2,]",
    "[" * 100_000 + "]" * 100_000,  # too deeply nested for the json module
]


# see https://github.com/vyperlang/vyper/issues/5119
@pytest.mark.parametrize("bad_json", BAD_JSON_INTERFACES)
def test_import_malformed_json_interface(make_input_bundle, bad_json):
    top = """
import badiface as I

@external
def f(a: I):
    pass
    """
    input_bundle = make_input_bundle({"top.vy": top, "badiface.json": bad_json})

    with pytest.raises(StructureException) as e:
        compiler.compile_code(top, input_bundle=input_bundle)

    assert "invalid JSON in interface file `badiface.json`" in e.value.message


def test_import_malformed_json_interface_in_subdir(make_input_bundle):
    top = """
from subdir import badiface
    """
    input_bundle = make_input_bundle({"top.vy": top, "subdir/badiface.json": "{"})

    with pytest.raises(StructureException) as e:
        compiler.compile_code(top, input_bundle=input_bundle)

    assert "invalid JSON in interface file `subdir/badiface.json`" in e.value.message


NON_ABI_JSON_INTERFACES = [
    '{"foo": 1}',  # noqa: FS003
    "123",
    '"hello"',
    "null",
    "[1, 2]",
    '{"abi": 5}',  # noqa: FS003
]


@pytest.mark.parametrize("non_abi", NON_ABI_JSON_INTERFACES)
def test_import_json_interface_not_an_abi(make_input_bundle, non_abi):
    top = """
import badiface as I

@external
def f(a: I):
    pass
    """
    input_bundle = make_input_bundle({"top.vy": top, "badiface.json": non_abi})

    with pytest.raises(StructureException) as e:
        compiler.compile_code(top, input_bundle=input_bundle)

    assert "interface file `badiface.json` is not a JSON ABI" in e.value.message
    assert "import badiface as I" in str(e.value)


def test_import_valid_json_interface(make_input_bundle):
    top = """
import goodiface as I

@external
def f(a: I):
    pass
    """
    abi = """
[{"type": "function", "name": "foo", "stateMutability": "view", "inputs": [], "outputs": []}]
    """
    input_bundle = make_input_bundle({"top.vy": top, "goodiface.json": abi})

    compiler.compile_code(top, input_bundle=input_bundle)
