"""
tests for the uses/initializes checker
main properties to test:
- state usage -- if a module uses state, it must `used` or `initialized`
- conversely, if a module does not touch state, it should not be `used`
- global initializer check: each used module is `initialized` exactly once
"""

import pytest

from vyper.compiler import compile_code
from vyper.compiler.phases import CompilerData
from vyper.exceptions import (
    BorrowException,
    CallViolation,
    FunctionDeclarationException,
    ImmutableViolation,
    InitializerException,
    StructureException,
    UndeclaredDefinition,
)

from .helpers import NONREENTRANT_NOTE


def test_initialize_uses(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    pass
    """
    lib2 = """
import lib1

uses: lib1

counter: uint256

@deploy
def __init__():
    pass

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib2
import lib1

initializes: lib2[lib1 := lib1]
initializes: lib1

@deploy
def __init__():
    lib1.__init__()
    lib2.__init__()
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initialize_multiple_uses(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    pass
    """
    lib2 = """
totalSupply: uint256
    """
    lib3 = """
import lib1
import lib2

# multiple uses on one line
uses: (
    lib1,
    lib2
)

counter: uint256

@deploy
def __init__():
    pass

@internal
def foo():
    x: uint256 = lib2.totalSupply
    lib1.counter += 1
    """
    main = """
import lib1
import lib2
import lib3

initializes: lib1
initializes: lib2
initializes: lib3[
    lib1 := lib1,
    lib2 := lib2
]

@deploy
def __init__():
    lib1.__init__()
    lib3.__init__()
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initialize_multi_line_uses(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    pass
    """
    lib2 = """
totalSupply: uint256
    """
    lib3 = """
import lib1
import lib2

uses: lib1
uses: lib2

counter: uint256

@deploy
def __init__():
    pass

@internal
def foo():
    x: uint256 = lib2.totalSupply
    lib1.counter += 1
    """
    main = """
import lib1
import lib2
import lib3

initializes: lib1
initializes: lib2
initializes: lib3[
    lib1 := lib1,
    lib2 := lib2
]

@deploy
def __init__():
    lib1.__init__()
    lib3.__init__()
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initialize_uses_attribute(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    pass
    """
    lib2 = """
import lib1

uses: lib1

counter: uint256

@deploy
def __init__():
    pass

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib1
import lib2

initializes: lib2[lib1 := lib1]
initializes: lib1

@deploy
def __init__():
    lib2.__init__()
    # demonstrate we can call lib1.__init__ through lib2.lib1
    # (not sure this should be allowed, really.
    lib2.lib1.__init__()
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initializes_without_init_function(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

uses: lib1

counter: uint256

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib1
import lib2

initializes: lib2[lib1 := lib1]
initializes: lib1

@deploy
def __init__():
    pass
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_imported_as_different_names(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1 as m

uses: m

counter: uint256

@internal
def foo():
    m.counter += 1
    """
    main = """
import lib1 as some_module
import lib2

initializes: lib2[m := some_module]
initializes: some_module
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initializer_list_module_mismatch(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
something: uint256
    """
    lib3 = """
import lib1

uses: lib1

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib1
import lib2
import lib3

initializes: lib1
initializes: lib3[lib1 := lib2]  # typo -- should be [lib1 := lib1]
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    with pytest.raises(StructureException) as e:
        assert compile_code(main, input_bundle=input_bundle) is not None

    assert e.value._message == "lib1 is not lib2!"


def test_imported_as_different_names_error(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1 as m

uses: m

counter: uint256

@internal
def foo():
    m.counter += 1
    """
    main = """
import lib1
import lib2

initializes: lib2[lib1 := lib1]
initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(UndeclaredDefinition) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "unknown module `lib1`"
    assert e.value._hint == "did you mean `m := lib1`?"


def test_global_initializer_constraint(make_input_bundle, chdir_tmp_path):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

uses: lib1

counter: uint256

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib1
import lib2

initializes: lib2[lib1 := lib1]
# forgot to initialize lib1!
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "module `lib1.vy` is used but never initialized!"
    assert e.value._hint == "add `initializes: lib1` to the top level of your main contract"


def test_valid_initialized_twice(make_input_bundle):
    # Initialized by both lib2 and lib3
    lib1 = """
counter: uint256
    """

    lib2 = """
import lib1

initializes: lib1
    """

    lib3 = """
import lib1

initializes: lib1
    """

    main = """
import lib2
import lib3

initializes: lib2
# lib3 not initialized, so lib1 is only initialized once
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    compile_code(main, input_bundle=input_bundle)


def test_invalid_initialized_twice(make_input_bundle):
    # Initialized by both lib2 and lib3
    lib1 = """
counter: uint256
    """

    lib2 = """
import lib1

initializes: lib1
    """

    lib3 = """
import lib1

initializes: lib1
    """

    main = """
import lib2
import lib3

# both initialize lib1, invalid!
initializes: lib2
initializes: lib3
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value.message == "`lib1` initialized twice!"


def test_initializer_no_references(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

uses: lib1

counter: uint256

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib1
import lib2

initializes: lib2
initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "`lib2` uses `lib1`, but it is not initialized with `lib1`"
    assert e.value._hint == "did you mean lib2[lib1 := lib1]?"


def test_missing_uses(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!

counter: uint256

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib1
import lib2

initializes: lib2
initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_for_read(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!

counter: uint256

@internal
def foo() -> uint256:
    return lib1.counter
    """
    main = """
import lib1
import lib2

initializes: lib1

@deploy
def __init__():
    lib1.counter = 100
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_for_read_immutable(make_input_bundle):
    lib1 = """
MY_IMMUTABLE: immutable(uint256)

@deploy
def __init__():
    self.MY_IMMUTABLE = 7
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!

counter: uint256

@internal
def foo() -> uint256:
    return lib1.MY_IMMUTABLE
    """
    main = """
import lib1
import lib2

initializes: lib1

@deploy
def __init__():
    lib1.counter = 100
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_for_read_inside_call(make_input_bundle):
    lib1 = """
MY_IMMUTABLE: immutable(uint256)

@deploy
def __init__():
    self.MY_IMMUTABLE = 9

@internal
def get_counter() -> uint256:
    return self.MY_IMMUTABLE
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!

counter: uint256

@internal
def foo() -> uint256:
    return lib1.get_counter()
    """
    main = """
import lib1
import lib2

initializes: lib1

@deploy
def __init__():
    lib1.counter = 100
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_for_hashmap(make_input_bundle):
    lib1 = """
counter: HashMap[uint256, HashMap[uint256, uint256]]
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!

@internal
def foo() -> uint256:
    return lib1.counter[1][2]
    """
    main = """
import lib1
import lib2

initializes: lib1

@deploy
def __init__():
    lib1.counter = 100
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_for_tuple(make_input_bundle):
    lib1 = """
counter: HashMap[uint256, HashMap[uint256, uint256]]
    """
    lib2 = """
import lib1

interface Foo:
    def foo() -> (uint256, uint256): nonpayable

something: uint256

# forgot `uses: lib1`!

@internal
def foo() -> uint256:
    lib1.counter[1][2], self.something = extcall Foo(msg.sender).foo()
    """
    main = """
import lib1
import lib2

initializes: lib1
initializes: lib2

@deploy
def __init__():
    lib1.counter = 100
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_for_tuple_function_call(make_input_bundle):
    lib1 = """
counter: HashMap[uint256, HashMap[uint256, uint256]]

something: uint256

interface Foo:
    def foo() -> (uint256, uint256): nonpayable

@internal
def write_tuple():
    self.counter[1][2], self.something = extcall Foo(msg.sender).foo()
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!
@internal
def foo():
    lib1.write_tuple()
    """
    main = """
import lib1
import lib2

initializes: lib1
initializes: lib2

@deploy
def __init__():
    lib1.counter = 100
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_function_call(make_input_bundle):
    # test missing uses through function call
    lib1 = """
counter: uint256

@internal
def update_counter(new_value: uint256):
    self.counter = new_value
    """
    lib2 = """
import lib1

# forgot `uses: lib1`!

counter: uint256

@internal
def foo():
    lib1.update_counter(lib1.counter + 1)
    """
    main = """
import lib1
import lib2

initializes: lib2
initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_nested_attribute(make_input_bundle):
    # test missing uses through nested attribute access
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

counter: uint256

@internal
def foo():
    pass
    """
    main = """
import lib1
import lib2

initializes: lib1

# did not `use` or `initialize` lib2!

@external
def foo(new_value: uint256):
    # cannot access lib1 state through lib2
    lib2.lib1.counter = new_value
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib2` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib2` or `initializes: lib2` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_subscript(make_input_bundle):
    # test missing uses through nested subscript/attribute access
    lib1 = """
struct Foo:
    array: uint256[5]

foos: Foo[5]
    """
    lib2 = """
import lib1

counter: uint256

@internal
def foo():
    pass
    """
    main = """
import lib1
import lib2

initializes: lib1

# did not `use` or `initialize` lib2!

@external
def foo(new_value: uint256):
    # cannot access lib1 state through lib2
    lib2.lib1.foos[0].array[1] = new_value
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib2` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib2` or `initializes: lib2` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_missing_uses_nested_attribute_function_call(make_input_bundle):
    # test missing uses through nested attribute access
    lib1 = """
counter: uint256

@internal
def update_counter(new_value: uint256):
    self.counter = new_value
    """
    lib2 = """
import lib1

counter: uint256

@internal
def foo():
    pass
    """
    main = """
import lib1
import lib2

initializes: lib1

# did not `use` or `initialize` lib2!

@external
def foo(new_value: uint256):
    # cannot access lib1 state through lib2
    lib2.lib1.update_counter(new_value)
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib2` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib2` or `initializes: lib2` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_uses_skip_import(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

@internal
def foo():
    pass
    """
    main = """
import lib1
import lib2

uses: lib2

@external
def foo(new_value: uint256):
    # cannot access lib1 state through lib2, lib2 does not `use` lib1.
    lib2.lib1.counter = new_value
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot access `lib1` state!" + NONREENTRANT_NOTE

    expected_hint = "add `uses: lib1` or `initializes: lib1` as a "
    expected_hint += "top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_uses_skip_import2(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

initializes: lib1

@internal
def foo():
    pass
    """
    main = """
import lib1
import lib2

initializes: lib2

@external
def foo(new_value: uint256):
    # *can* access lib1 state through lib2, because lib2 initializes lib1
    lib2.lib1.counter = new_value
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_invalid_uses(make_input_bundle, chdir_tmp_path):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

uses: lib1  # not necessary!

counter: uint256

@internal
def foo():
    pass
    """
    main = """
import lib1
import lib2

initializes: lib2[lib1 := lib1]
initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(BorrowException) as e:
        compile_code(main, input_bundle=input_bundle)
    expected = "`lib1` is declared as used, but its state is not"
    expected += " actually used in lib2.vy!"
    assert e.value._message == expected
    assert e.value._hint == "delete `uses: lib1`"


def test_invalid_uses2(make_input_bundle, chdir_tmp_path):
    # test a more complicated invalid uses
    lib1 = """
counter: uint256

@internal
def foo(addr: address):
    # sends value -- modifies ethereum state
    to_send_value: uint256 = 100
    raw_call(addr, b"someFunction()", value=to_send_value)
    """
    lib2 = """
import lib1

uses: lib1  # not necessary!

counter: uint256

@internal
def foo():
    lib1.foo(msg.sender)
    """
    main = """
import lib1
import lib2

initializes: lib2[lib1 := lib1]
initializes: lib1

@external
def foo():
    lib2.foo()
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})

    with pytest.raises(BorrowException) as e:
        compile_code(main, input_bundle=input_bundle)
    expected = "`lib1` is declared as used, but its state is not "
    expected += "actually used in lib2.vy!"
    assert e.value._message == expected
    assert e.value._hint == "delete `uses: lib1`"


def test_initializes_uses_conflict(make_input_bundle):
    lib1 = """
counter: uint256
    """
    main = """
import lib1

initializes: lib1
uses: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})

    with pytest.raises(StructureException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "ownership already set to `initializes`"


def test_uses_initializes_conflict(make_input_bundle):
    lib1 = """
counter: uint256
    """
    main = """
import lib1

uses: lib1
initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})

    with pytest.raises(StructureException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "ownership already set to `uses`"


def test_uses_twice(make_input_bundle):
    lib1 = """
counter: uint256
    """
    main = """
import lib1

uses: lib1

random_variable: constant(uint256) = 3

uses: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})

    with pytest.raises(StructureException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "ownership already set to `uses`"


def test_initializes_twice(make_input_bundle):
    lib1 = """
counter: uint256
    """
    main = """
import lib1

initializes: lib1

random_variable: constant(uint256) = 3

initializes: lib1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})

    with pytest.raises(StructureException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "ownership already set to `initializes`"


def test_no_initialize_unused_module(make_input_bundle):
    lib1 = """
counter: uint256

@internal
def set_counter(new_value: uint256):
    self.counter = new_value

@internal
@pure
def add(x: uint256, y: uint256) -> uint256:
    return x + y
    """
    main = """
import lib1

# not needed: `initializes: lib1`

@external
def do_add(x: uint256, y: uint256) -> uint256:
    return lib1.add(x, y)
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})
    assert compile_code(main, input_bundle=input_bundle) is not None


def test_no_initialize_unused_module2(make_input_bundle):
    # slightly more complicated
    lib1 = """
counter: uint256

@internal
def set_counter(new_value: uint256):
    self.counter = new_value

@internal
@pure
def add(x: uint256, y: uint256) -> uint256:
    return x + y
    """
    lib2 = """
import lib1

@internal
@pure
def addmul(x: uint256, y: uint256, z: uint256) -> uint256:
    return lib1.add(x, y) * z
    """
    main = """
import lib1
import lib2

@external
def do_addmul(x: uint256, y: uint256) -> uint256:
    return lib2.addmul(x, y, 5)
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})
    assert compile_code(main, input_bundle=input_bundle) is not None


def test_init_uninitialized_function(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    pass
    """
    main = """
import lib1

# missing `initializes: lib1`!

@deploy
def __init__():
    lib1.__init__()
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "tried to initialize `lib1`, but it is not in initializer list!"
    assert e.value._hint == "add `initializes: lib1` as a top-level statement to your contract"


def test_init_uninitialized_function2(make_input_bundle):
    # test that we can't call module.__init__() even when we call `uses`
    lib1 = """
counter: uint256

@deploy
def __init__():
    pass
    """
    main = """
import lib1

uses: lib1
# missing `initializes: lib1`!

@deploy
def __init__():
    lib1.__init__()
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "tried to initialize `lib1`, but it is not in initializer list!"
    assert e.value._hint == "add `initializes: lib1` as a top-level statement to your contract"


def test_noinit_initialized_function(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    self.counter = 5
    """
    main = """
import lib1

initializes: lib1

@deploy
def __init__():
    pass  # missing `lib1.__init__()`!
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "not initialized!"
    assert e.value._hint == "add `lib1.__init__()` to your `__init__()` function"


def test_noinit_initialized_function2(make_input_bundle):
    lib1 = """
counter: uint256

@deploy
def __init__():
    self.counter = 5
    """
    main = """
import lib1

initializes: lib1

# missing `lib1.__init__()`!
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "not initialized!"
    assert e.value._hint == "add `lib1.__init__()` to your `__init__()` function"


def test_ownership_decl_errors_not_swallowed(make_input_bundle):
    lib1 = """
counter: uint256
    """
    main = """
import lib1
# forgot to import lib2

uses: (lib1, lib2)  # should get UndeclaredDefinition
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})
    with pytest.raises(UndeclaredDefinition) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "'lib2' has not been declared."


def test_partial_compilation(make_input_bundle):
    lib1 = """
counter: uint256
    """
    main = """
import lib1

uses: lib1

@internal
def use_lib1():
    lib1.counter += 1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})
    assert (
        compile_code(main, input_bundle=input_bundle, output_formats=["annotated_ast_dict"])
        is not None
    )


def test_hint_for_missing_initializer_in_list(make_input_bundle):
    lib1 = """
counter: uint256
    """
    lib3 = """
counter: uint256
        """
    lib2 = """
import lib1
import lib3

uses: lib1
uses: lib3

counter: uint256

@internal
def foo():
    lib1.counter += 1
    lib3.counter += 1
    """
    main = """
import lib1
import lib2
import lib3

initializes: lib2[lib1:=lib1]
initializes: lib1
initializes: lib3
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "`lib2` uses `lib3`, but it is not initialized with `lib3`"
    assert e.value._hint == "add `lib3 := lib3` to its initializer list"


def test_hint_for_missing_initializer_when_no_import(make_input_bundle, chdir_tmp_path):
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

uses: lib1

counter: uint256

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib2

initializes: lib2
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "`lib2` uses `lib1`, but it is not initialized with `lib1`"
    hint = "try importing `lib1` first (located at `lib1.vy`)"
    assert e.value._hint == hint


@pytest.fixture
def nonreentrant_library_bundle(make_input_bundle):
    # test simple case
    lib1 = """
# lib1.vy
@internal
@nonreentrant
def bar():
    pass

# lib1.vy
@external
@nonreentrant
def ext_bar():
    pass
    """
    # test case with recursion
    lib2 = """
@internal
def bar():
    self.baz()

@external
def ext_bar():
    self.baz()

@nonreentrant
@internal
def baz():
    return
    """
    # test case with nested recursion
    lib3 = """
import lib1
uses: lib1

@internal
def bar():
    lib1.bar()

@external
def ext_bar():
    lib1.bar()
    """

    return make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})


@pytest.mark.parametrize("lib", ("lib1", "lib2", "lib3"))
def test_nonreentrant_exports(nonreentrant_library_bundle, lib):
    main = f"""
import {lib}

exports: {lib}.ext_bar  # line 4

@external
def foo():
    pass
    """
    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=nonreentrant_library_bundle)
    assert e.value._message == f"Cannot access `{lib}` state!" + NONREENTRANT_NOTE
    hint = f"add `uses: {lib}` or `initializes: {lib}` as a top-level statement to your contract"
    assert e.value._hint == hint
    assert e.value.annotations[0].lineno == 4


@pytest.mark.parametrize("lib", ("lib1", "lib2", "lib3"))
def test_internal_nonreentrant_import(nonreentrant_library_bundle, lib):
    main = f"""
import {lib}

@external
def foo():
    {lib}.bar()  # line 6
    """
    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=nonreentrant_library_bundle)
    assert e.value._message == f"Cannot access `{lib}` state!" + NONREENTRANT_NOTE

    hint = f"add `uses: {lib}` or `initializes: {lib}` as a top-level statement to your contract"
    assert e.value._hint == hint
    assert e.value.annotations[0].lineno == 6


def test_global_initialize_missed_import_hint(make_input_bundle, chdir_tmp_path):
    lib1 = """
import lib2
import lib3

initializes: lib2[
    lib3 := lib3
]
    """
    lib2 = """
import lib3

uses: lib3

@external
def set_some_mod():
    a: uint256 = lib3.var
    """
    lib3 = """
var: uint256
    """
    main = """
import lib1

initializes: lib1
    """

    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message == "module `lib3.vy` is used but never initialized!"
    assert e.value._hint is None


# import has nonreentrancy pragma on and an external function
# and thus must be initialized
def test_import_has_nonreentrancy_pragma(make_input_bundle, get_contract, tx_failed):
    lib1 = """
# pragma nonreentrancy on

@external
def bar():
    pass
    """
    main = """
import lib1

exports: lib1.bar
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message.startswith("Cannot access `lib1` state!")
    expected_hint = "add `uses: lib1` or `initializes: lib1` as a"
    expected_hint += " top-level statement to your contract"
    assert e.value._hint == expected_hint


initializable_modules = [
    """
counter: uint32
    """,
    """
ended: public(bool)
    """,
    """
@external
@nonreentrant
def foo():
    pass
    """,
    """
@internal
@nonreentrant
def foo():
    pass
    """,
]


@pytest.mark.parametrize("module", initializable_modules)
def test_initializes_on_modules_with_state_related_vars(module, make_input_bundle):
    # test modules that use storage can be initialized
    main = """
import lib
initializes: lib
    """
    input_bundle = make_input_bundle({"lib.vy": module, "main.vy": main})
    compile_code(main, input_bundle=input_bundle)


def test_initializes_on_modules_with_immutables(make_input_bundle):
    # test modules with immutables can be initialized
    lib = """
foo: immutable(int128)

@deploy
def __init__():
    foo = 2
    """

    main = """
import lib
initializes: lib

@deploy
def __init__():
    lib.__init__()
    """
    input_bundle = make_input_bundle({"lib.vy": lib, "main.vy": main})
    compile_code(main, input_bundle=input_bundle)


stateless_modules = [
    """
    """,
    """
@internal
@pure
def foo(x: uint256, y: uint256) -> uint256:
    return unsafe_add(x & y, (x ^ y) >> 1)
    """,
    """
FOO: constant(int128) = 128
    """,
    """
# pragma nonreentrancy on

def bar(): # internal functions are always reentrant by default
    pass
    """,
]


@pytest.mark.parametrize("module", stateless_modules)
def test_forbids_initializes_on_stateless_modules(module, make_input_bundle):
    # test we cannot initialize modules that don't use state
    main = """
import lib
initializes: lib
        """
    input_bundle = make_input_bundle({"lib.vy": module, "main.vy": main})
    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)

    assert e.value._message == "Cannot initialize a stateless concrete module `lib`!"
    assert e.value._hint == "remove `initializes: lib`"


@pytest.mark.parametrize("module", stateless_modules)
def test_works_without_initializes_on_stateless_modules(module, make_input_bundle):
    # test stateless modules compile fine without `initializes`
    main = """
import lib
        """
    input_bundle = make_input_bundle({"lib.vy": module, "main.vy": main})
    compile_code(main, input_bundle=input_bundle)


def test_initializes_on_modules_with_uses(make_input_bundle):
    lib0 = """
import lib1
uses: lib1

@internal
def foo() -> uint32:
    return lib1.counter
           """
    lib1 = """
counter: uint32
           """
    main = """
import lib1
initializes: lib1

import lib0
initializes: lib0[lib1 := lib1]

@internal
def use_lib0():
    lib0.foo()
           """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib0.vy": lib0, "main.vy": main})
    compile_code(main, input_bundle=input_bundle)


def test_initializes_on_modules_with_initializes(make_input_bundle):
    lib0 = """
import lib1
initializes: lib1
           """
    lib1 = """
counter: uint32
           """
    main = """
import lib0
initializes: lib0
           """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib0.vy": lib0, "main.vy": main})
    compile_code(main, input_bundle=input_bundle)


def test_initializes_on_modules_with_init_function(make_input_bundle):
    lib = """
interface Foo:
    def foo(): payable

@deploy
def __init__():
    extcall Foo(self).foo()
           """
    main = """
import lib
initializes: lib

@deploy
def __init__():
    lib.__init__()

@external
def foo():
    pass
           """
    input_bundle = make_input_bundle({"lib.vy": lib, "main.vy": main})
    compile_code(main, input_bundle=input_bundle)


# ===== Abstract/Override Initializer Tests =====
# Tests for uses/initializes requirements with @abstract/@override


def test_stateful_override_without_initializes(make_input_bundle):
    contract = """
import abstract_m
import override_m

uses: abstract_m
# initializes: override_m # should fail gracefully without this

@external
def my_method() -> uint256:
    return abstract_m.bar()
    """

    abstract_m = """
@abstract
def bar() -> uint256: ...
    """

    override_m = """
import abstract_m
initializes: abstract_m

counter: uint256

@override(abstract_m)
def bar() -> uint256:
    self.counter += 1
    return 101
    """
    input_bundle = make_input_bundle({"abstract_m.vy": abstract_m, "override_m.vy": override_m})

    with pytest.raises(InitializerException) as e:
        compile_code(contract, input_bundle=input_bundle)

    # Verify the error message is helpful
    expected_msg = "abstract_m.vy` is used but never initialized!"
    assert expected_msg in e.value._message
    expected_hint = "add `initializes: abstract_m`"
    assert expected_hint in e.value._hint


def test_call_to_abstract_without_uses(make_input_bundle):
    # Test that the same contract works when override_m is properly initialized
    contract = """
import abstract_m
import override_m

# uses: abstract_m
initializes: override_m

@external
def my_method() -> uint256:
    return abstract_m.bar() # Call to abstract method from un-uses-ed module
    """

    abstract_m = """
@abstract
def bar() -> uint256: ...
    """

    override_m = """
import abstract_m
initializes: abstract_m

counter: uint256

@override(abstract_m)
def bar() -> uint256:
    self.counter += 1
    return 101
    """
    input_bundle = make_input_bundle({"abstract_m.vy": abstract_m, "override_m.vy": override_m})

    with pytest.raises(StructureException) as e:
        compile_code(contract, input_bundle=input_bundle)

    expected_msg = "Cannot access abstract methods of `abstract_m`"
    assert expected_msg in e.value._message
    expected_hint = "add `uses: abstract_m` as a top-level statement to your contract"
    assert e.value._hint == expected_hint


def test_call_to_abstract_with_initializes_fails(make_input_bundle):
    """
    Test that calling an abstract method from a module you initialize fails.
    When you `initializes:` a module, you must provide overrides, so calling
    abstract methods through the abstract interface is disallowed - use `uses:` instead.
    """
    contract = """
import abstract_m

initializes: abstract_m

@external
def my_method() -> uint256:
    return abstract_m.bar()  # Cannot call abstract method when you initialize

@override(abstract_m)
def bar() -> uint256:
    return 42
    """

    abstract_m = """
@abstract
def bar() -> uint256: ...
    """

    input_bundle = make_input_bundle({"abstract_m.vy": abstract_m})

    with pytest.raises(CallViolation) as e:
        compile_code(contract, input_bundle=input_bundle)

    expected_msg = (
        "Abstract method `abstract_m.bar` is overridden by `self.bar`, call that instead."
    )
    assert expected_msg in str(e.value)


def test_override_non_initialized_module_fails(make_input_bundle):
    """Test that overriding from a non-initialized module fails with proper error"""
    contract = """
import foo
# Missing: initializes: foo

@override(foo)
def bar() -> uint256:
    return 42
    """

    foo = """
@abstract
def bar() -> uint256: ...
    """

    input_bundle = make_input_bundle({"foo.vy": foo})

    with pytest.raises(FunctionDeclarationException) as e:
        compile_code(contract, input_bundle=input_bundle)

    assert e.value.message == "Cannot override `foo.bar` as it is not initialized"


def test_uses_clause_does_not_allow_override(make_input_bundle):
    """Test that a module with only uses clause cannot override abstract methods"""

    abstract_module = """
@abstract
def foo() -> uint256: ...
    """

    contract = """
import abstract_module

uses: abstract_module  # Only uses, not initializes

@override(abstract_module)  # Should fail - can't override from uses-only
def foo() -> uint256:
    return 100
    """

    input_bundle = make_input_bundle({"abstract_module.vy": abstract_module})

    with pytest.raises(FunctionDeclarationException) as e:
        compile_code(contract, input_bundle=input_bundle)

    assert "not initialized" in e.value._message


def test_module_override_without_initializing(make_input_bundle):
    """Test that a module cannot override from another module it doesn't initialize"""

    abstract_module = """
@abstract
def foo() -> uint256: ...
    """

    override_module = """
import abstract_module

uses: abstract_module  # Only uses, not initializes

@override(abstract_module)  # Should fail
def foo() -> uint256:
    return 42
    """

    contract = """
import override_module
import abstract_module

initializes: abstract_module
initializes: override_module
    """

    input_bundle = make_input_bundle(
        {"abstract_module.vy": abstract_module, "override_module.vy": override_module}
    )

    with pytest.raises(FunctionDeclarationException) as e:
        compile_code(contract, input_bundle=input_bundle)

    assert "not initialized" in e.value._message


def test_uninitialized_abstract_call_fails(make_input_bundle):
    abstract_module = """
@abstract
def foo() -> uint256: ...
    """

    override_module = """
import abstract_module

initializes: abstract_module

@override(abstract_module)
def foo() -> uint256:
    return 42
    """

    contract = """
import override_module
import abstract_module

uses: abstract_module
# initializes: override_module # Without this, we have no way of knowing which override to pick

@external
def test_foo() -> uint256:
    return abstract_module.foo()
    """

    input_bundle = make_input_bundle(
        {"abstract_module.vy": abstract_module, "override_module.vy": override_module}
    )

    with pytest.raises(InitializerException) as e:
        compile_code(contract, input_bundle=input_bundle)

    assert "abstract_module.vy` is used but never initialized!" in e.value._message
    assert "add `initializes: abstract_module`" in e.value._hint


def test_at_call_does_not_propagate_writes(make_input_bundle):
    # calling a module's function via __at__ is an external call.
    # the callee's variable writes should NOT be propagated into
    # the caller function's _variable_writes.
    other = """
counter: uint256

@external
def increment():
    self.counter += 1
    """
    main = """
import other

@external
def foo(addr: address):
    extcall other.__at__(0x0000000000000000000000000000000000000000).increment()
    """
    input_bundle = make_input_bundle({"other.vy": other})

    data = CompilerData(main, input_bundle=input_bundle)
    foo_t = data.function_signatures["foo"]
    assert len(foo_t._variable_writes) == 0


def test_at_call_does_not_propagate_reads(make_input_bundle):
    # calling a module's function via __at__ is an external call.
    # the callee's variable reads should NOT be propagated into
    # the caller function's _variable_reads.
    lib = """
counter: uint256

@external
@view
def get_counter() -> uint256:
    return self.counter
    """
    main = """
import lib

@external
@view
def foo() -> uint256:
    return staticcall lib.__at__(0x0000000000000000000000000000000000000000).get_counter()
    """
    input_bundle = make_input_bundle({"lib.vy": lib})

    data = CompilerData(main, input_bundle=input_bundle)
    foo_t = data.function_signatures["foo"]
    assert len(foo_t._variable_reads) == 0


_NESTED_INITIALIZES_SOURCES = {
    "lib0.vy": "owner: address",
    "lib1.vy": """
import lib0

uses: lib0

@deploy
def __init__():
    lib0.owner = msg.sender

@external
def claim():
    lib0.owner = msg.sender
    """,
    "lib2.vy": """
import lib1

counter: uint256
    """,
    # initializes the nested module `lib2.lib1`
    "lib3.vy": """
import lib0
import lib2

initializes: lib0
initializes: lib2
initializes: lib2.lib1[lib0 := lib0]

@deploy
def __init__():
    lib2.lib1.__init__()
    """,
}


@pytest.mark.parametrize("import_lib3", [True, False])
def test_initializes_nested_module_unrelated_import(make_input_bundle, import_lib3):
    # `lib3` initializing `lib2.lib1` must not affect `main`
    maybe_import = "import lib3" if import_lib3 else ""
    main = f"""
import lib0
import lib2
{maybe_import}

initializes: lib0
initializes: lib2
initializes: lib2.lib1[lib0 := lib0]
exports: lib2.lib1.claim

@deploy
def __init__():
    lib2.lib1.__init__()
    """
    input_bundle = make_input_bundle(_NESTED_INITIALIZES_SOURCES)

    assert compile_code(main, input_bundle=input_bundle) is not None


@pytest.mark.parametrize("import_lib3", [True, False])
def test_missing_initializes_nested_module_unrelated_import(make_input_bundle, import_lib3):
    # `lib3` initializing `lib2.lib1` must not let `main` access `lib2.lib1`
    maybe_import = "import lib3" if import_lib3 else ""
    main = f"""
import lib0
import lib2
{maybe_import}

initializes: lib0
initializes: lib2
exports: lib2.lib1.claim
    """
    input_bundle = make_input_bundle(_NESTED_INITIALIZES_SOURCES)

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message.startswith("Cannot access `lib1` state!")


def test_uses_nested_module_unrelated_import(make_input_bundle):
    # `lib3` declaring `uses: lib2.lib1` must not let `main` access
    # `lib2.lib1`
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

n: uint256
    """
    lib3 = """
import lib1
import lib2

uses: lib1
uses: lib2.lib1

@internal
def foo():
    lib1.counter += 1
    """
    main = """
import lib2
import lib3

uses: lib2

@internal
def foo():
    lib2.n += 1
    lib2.lib1.counter += 1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message.startswith("Cannot access `lib1` state!")


def test_initializes_nested_module_twice(make_input_bundle):
    # `main` and `lib3` both initialize `lib2.lib1`
    lib1 = """
counter: uint256
    """
    lib2 = """
import lib1

n: uint256
    """
    lib3 = """
import lib2

initializes: lib2
initializes: lib2.lib1
    """
    main = """
import lib2
import lib3

uses: lib2
initializes: lib3
initializes: lib2.lib1

@internal
def foo():
    lib2.n += 1
    """
    input_bundle = make_input_bundle({"lib1.vy": lib1, "lib2.vy": lib2, "lib3.vy": lib3})

    with pytest.raises(InitializerException) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value.message == "`lib1` initialized twice!"


_QUALIFIED_NESTED_INITIALIZES_SOURCES = {
    "lib1.vy": """
counter: uint256

@external
def foo():
    self.counter += 1
    """,
    "lib2.vy": """
import lib1

n: uint256
    """,
    # initializes the nested module `lib2.lib1`
    "lib3.vy": """
import lib2

initializes: lib2
initializes: lib2.lib1
    """,
}


def test_initializes_nested_module_qualified_read(make_input_bundle):
    # `lib3` initializes `lib2.lib1`, so `main` can read it through `lib3`
    main = """
import lib3

initializes: lib3

@external
def bar() -> uint256:
    return lib3.lib2.lib1.counter
    """
    input_bundle = make_input_bundle(_QUALIFIED_NESTED_INITIALIZES_SOURCES)

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initializes_nested_module_qualified_export(make_input_bundle):
    # `lib3` initializes `lib2.lib1`, so `main` can export it through `lib3`
    main = """
import lib3

initializes: lib3
exports: lib3.lib2.lib1.foo
    """
    input_bundle = make_input_bundle(_QUALIFIED_NESTED_INITIALIZES_SOURCES)

    assert compile_code(main, input_bundle=input_bundle) is not None


def test_initializes_nested_module_qualified_unrelated_import(make_input_bundle):
    # `lib3` initializing `lib2.lib1` must not let `main` access `lib2.lib1`
    # through its own import of `lib2`
    main = """
import lib2
import lib3

uses: lib2
initializes: lib3

@external
def bar() -> uint256:
    return lib2.n + lib2.lib1.counter
    """
    input_bundle = make_input_bundle(_QUALIFIED_NESTED_INITIALIZES_SOURCES)

    with pytest.raises(ImmutableViolation) as e:
        compile_code(main, input_bundle=input_bundle)
    assert e.value._message.startswith("Cannot access `lib1` state!")
