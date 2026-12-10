"""
Shared function metadata used by both codegen pipelines.

If codegen_legacy is removed, consider refactoring — some fields
(ir_node, func_ir, frame_info) are only used by the legacy pipeline
and can be removed at that point.
"""

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Optional

import vyper.ast as vy_ast
from vyper.semantics.types.function import ContractFunctionT
from vyper.utils import OrderedSet

if TYPE_CHECKING:
    from vyper.codegen_legacy.function_definitions.common import FrameInfo, InternalFuncIR
    from vyper.codegen_legacy.ir_node import IRnode
    from vyper.semantics.types.module import ModuleT
    from vyper.venom.basicblock import IRVariable


@dataclass
class _FuncIRInfo:
    func_t: ContractFunctionT
    gas_estimate: Optional[int] = None
    frame_info: Optional["FrameInfo"] = None
    func_ir: Optional["InternalFuncIR"] = None
    # For venom codegen: maps kwarg names to alloca IRVariables for sharing between entry points
    kwarg_alloca_vars: Optional[dict[str, "IRVariable"]] = None

    @property
    def visibility(self):
        return "internal" if self.func_t.is_internal else "external"

    @property
    def exit_sequence_label(self) -> str:
        return self.ir_identifier + "_cleanup"

    @cached_property
    def ir_identifier(self) -> str:
        argz = ",".join([str(argtyp) for argtyp in self.func_t.argument_types])

        name = self.func_t.name
        function_id = self.func_t._function_id
        assert function_id is not None

        # include module id in the ir identifier to disambiguate functions
        # with the same name but which come from different modules
        return f"{self.visibility} {function_id} {name}({argz})"

    def set_frame_info(self, frame_info: "FrameInfo") -> None:
        # XXX: when can this happen?
        if self.frame_info is not None:
            assert frame_info == self.frame_info
        else:
            self.frame_info = frame_info

    def set_func_ir(self, func_ir: "InternalFuncIR") -> None:
        assert self.func_t.is_internal or self.func_t.is_deploy
        self.func_ir = func_ir

    @property
    # common entry point for external function with kwargs
    def external_function_base_entry_label(self) -> str:
        assert not self.func_t.is_internal, "uh oh, should be external"
        return self.ir_identifier + "_common"

    def internal_function_label(self, is_ctor_context: bool = False) -> str:
        f = self.func_t
        assert f.is_internal or f.is_constructor, "uh oh, should be internal"

        if f.is_constructor:
            # sanity check - imported init functions only callable from main init
            assert is_ctor_context

        suffix = "_deploy" if is_ctor_context else "_runtime"
        return self.ir_identifier + suffix


@dataclass
class EntryPointInfo:
    func_t: ContractFunctionT
    min_calldatasize: int  # the min calldata required for this entry point
    ir_node: Optional["IRnode"] = None  # the ir for this entry point (None for venom codegen)

    def __post_init__(self):
        # sanity check ABI v2 properties guaranteed by the spec.
        # https://docs.soliditylang.org/en/v0.8.21/abi-spec.html#formal-specification-of-the-encoding states:  # noqa: E501
        # > Note that for any X, len(enc(X)) is a multiple of 32.
        assert self.min_calldatasize >= 4
        assert (self.min_calldatasize - 4) % 32 == 0


def init_ir_info(func_t: ContractFunctionT):
    # initialize IRInfo on the function
    func_t._ir_info = _FuncIRInfo(func_t)


class IDGenerator:
    """
    Assign unique IDs to functions.

    A function may already have an ID when lowering starts: deploy lowering
    runs after runtime lowering, and functions from builtin modules (e.g.
    `math`) are cached and shared across compilations in the same process.
    Keep existing IDs so labels and metadata stay stable, and hand out new
    IDs above every existing one so they cannot collide.
    """

    def __init__(self, module_t: "ModuleT"):
        ids = [fn_t._function_id for fn_t in module_t.reachable_functions]
        self._id = max((fn_id for fn_id in ids if fn_id is not None), default=-1) + 1

    def ensure_id(self, fn_t: ContractFunctionT) -> None:
        if fn_t._function_id is None:
            fn_t._function_id = self._id
            self._id += 1
        else:
            self._id = max(self._id, fn_t._function_id + 1)


# calculate globally reachable functions to see which
# ones should make it into the final bytecode.
def runtime_reachable_functions(module_t, id_generator):
    ret = OrderedSet()

    for fn_t in module_t.exposed_functions:
        assert isinstance(fn_t.ast_def, vy_ast.FunctionDef)

        ret.update(fn_t.reachable_internal_functions)
        ret.add(fn_t)

    # create globally unique IDs for each function
    for fn_t in ret:
        id_generator.ensure_id(fn_t)

    return ret


def is_constructor(func_ast):
    return func_ast._metadata["func_type"].is_constructor


def is_fallback(func_ast):
    return func_ast._metadata["func_type"].is_fallback


def is_internal(func_ast):
    return func_ast._metadata["func_type"].is_internal
