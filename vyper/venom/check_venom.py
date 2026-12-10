from vyper.evm.opcodes import BASE_OPCODES, OPCODE_OVERRIDES
from vyper.exceptions import CompilerPanic
from vyper.venom.analysis import DFGAnalysis, IRAnalysesCache, VarDefinition
from vyper.venom.basicblock import (
    RET_INSTRUCTIONS,
    IRBasicBlock,
    IRInstruction,
    IRLabel,
    IRLiteral,
    IROperand,
    IRVariable,
)
from vyper.venom.call_layout import FunctionCallLayout, InvokeLayout, parse_dret_shape
from vyper.venom.context import IRContext
from vyper.venom.function import IRFunction
from vyper.venom.memory_location import (
    get_memory_read_op,
    get_memory_write_op,
    get_read_size,
    get_write_max_size,
)

# raw (pre-lowering) FMP opcodes; none of these may coexist with the
# lowered convention or survive FmpLoweringPass
RAW_FMP_OPS = frozenset(["dalloca", "dret", "getfmp", "setfmp", "retfmp"])


class VenomError(Exception):
    message: str


class BasicBlockNotTerminated(VenomError):
    message: str = "basic block does not terminate"

    def __init__(self, basicblock):
        self.basicblock = basicblock

    def __str__(self):
        return f"basic block is not terminated:\n{self.basicblock}"


class VarNotDefined(VenomError):
    message: str = "variable is used before definition"

    def __init__(self, var, inst):
        self.var = var
        self.inst = inst

    def __str__(self):
        bb = self.inst.parent
        return f"var {self.var} not defined:\n  {self.inst}\n\n{bb}"


class InconsistentReturnArity(VenomError):
    message: str = "function has inconsistent return arity"

    def __init__(self, function: IRFunction, arities: set[int]):
        self.function = function
        self.arities = arities

    def __str__(self):
        return (
            f"function {self.function.name} has inconsistent 'ret' arities: {sorted(self.arities)}"
        )


class InvokeArityMismatch(VenomError):
    message: str = "invoke outputs do not match callee return arity"

    def __init__(self, caller: IRFunction, inst: IRInstruction, expected: int, got: int):
        self.caller = caller
        self.inst = inst
        self.expected = expected
        self.got = got

    def __str__(self):
        bb = self.inst.parent
        return (
            f"invoke arity mismatch in {self.caller.name}: "
            f"expected {self.expected}, got {self.got}\n"
            f"  {self.inst}\n\n{bb}"
        )


class InvokeTargetError(VenomError):
    message: str = "invoke target must be a function label"

    def __init__(self, caller: IRFunction, inst: IRInstruction):
        self.caller = caller
        self.inst = inst

    def __str__(self):
        bb = self.inst.parent
        return f"invoke target error in {self.caller.name}:\n" f"  {self.inst}\n\n{bb}"


class InvokeArgumentCountMismatch(VenomError):
    message: str = "invoke arguments do not match callee params"

    def __init__(
        self,
        caller: IRFunction,
        callee: IRFunction,
        inst: IRInstruction,
        expected_user_args: int,
        expected_hidden_fmp_args: int,
        got_args_after_target: int,
    ):
        self.caller = caller
        self.callee = callee
        self.inst = inst
        self.expected_user_args = expected_user_args
        self.expected_hidden_fmp_args = expected_hidden_fmp_args
        self.got_args_after_target = got_args_after_target

    def __str__(self):
        bb = self.inst.parent
        expected = self.expected_user_args + self.expected_hidden_fmp_args
        return (
            f"invoke argument mismatch in {self.caller.name} calling {self.callee.name}: "
            f"expected {expected} arg(s) after target "
            f"({self.expected_user_args} user, {self.expected_hidden_fmp_args} hidden FMP), "
            f"got {self.got_args_after_target}\n"
            f"  {self.inst}\n\n{bb}"
        )


class FunctionCallLayoutError(VenomError):
    message: str = "function call layout metadata is inconsistent"

    def __init__(self, function: IRFunction, detail: str):
        self.function = function
        self.detail = detail

    def __str__(self):
        return f"function {self.function.name} has invalid call layout: {self.detail}"


class MultiOutputNotAllowed(VenomError):
    message: str = "multi-output assignment only supported for invoke/bump"

    def __init__(self, caller: IRFunction, inst: IRInstruction):
        self.caller = caller
        self.inst = inst

    def __str__(self):
        bb = self.inst.parent
        return f"multi-output not allowed in {self.caller.name}:\n" f"  {self.inst}\n\n{bb}"


class OpcodeArityError(VenomError):
    """
    An opcode with a fixed shape (see _FIXED_ARITY) has the wrong
    operand/output count.
    """

    message: str = "opcode has a fixed operand/output arity"

    def __init__(self, caller: IRFunction, inst: IRInstruction):
        self.caller = caller
        self.inst = inst

    def __str__(self):
        bb = self.inst.parent
        return (
            f"{self.inst.opcode} arity error in {self.caller.name}: "
            f"got {len(self.inst.operands)} operand(s), {self.inst.num_outputs} output(s)\n"
            f"  {self.inst}\n\n{bb}"
        )


# per-opcode subclasses give each opcode family a specific message; all
# behavior lives in OpcodeArityError
class BumpArityError(OpcodeArityError):
    message: str = "bump must have exactly 2 operands and 2 outputs"


class DallocaArityError(OpcodeArityError):
    message: str = "dalloca must have exactly 1 operand and 1 output"


class GetfmpArityError(OpcodeArityError):
    message: str = "getfmp must have exactly 0 operands and 1 output"


class SetfmpArityError(OpcodeArityError):
    message: str = "setfmp must have exactly 1 operand and 0 outputs"


class InitialFmpArityError(OpcodeArityError):
    message: str = "initial_fmp must have exactly 1 literal operand and 1 output"


# fixed-arity opcodes: opcode -> (expected operand count, expected output
# count, error class)
_FIXED_ARITY: dict[str, tuple[int, int, type[OpcodeArityError]]] = {
    "bump": (2, 2, BumpArityError),
    "dalloca": (1, 1, DallocaArityError),
    "getfmp": (0, 1, GetfmpArityError),
    "setfmp": (1, 0, SetfmpArityError),
    "initial_fmp": (1, 1, InitialFmpArityError),
    # venom-only instructions whose operands are read at fixed positions;
    # instructions named after an EVM opcode are checked in _check_evm_arity
    "iload": (1, 1, OpcodeArityError),
    "istore": (2, 0, OpcodeArityError),
    "dload": (1, 1, OpcodeArityError),
    "dloadbytes": (3, 0, OpcodeArityError),
    "assert": (1, 0, OpcodeArityError),
    "assert_unreachable": (1, 0, OpcodeArityError),
}

# EVM opcode stack arities across all supported forks, so the check does
# not depend on the target EVM version (forks only add or reprice opcodes)
_EVM_OPCODES = BASE_OPCODES.copy()
for _fork_opcodes in OPCODE_OVERRIDES.values():
    _EVM_OPCODES.update(_fork_opcodes)


def _check_fixed_arity(caller: IRFunction, inst: IRInstruction, errors: list[VenomError]) -> None:
    expected_operands, expected_outputs, err_cls = _FIXED_ARITY[inst.opcode]
    if len(inst.operands) != expected_operands or inst.num_outputs != expected_outputs:
        errors.append(err_cls(caller, inst))


def _check_evm_arity(caller: IRFunction, inst: IRInstruction, errors: list[VenomError]) -> bool:
    # an instruction named after an EVM opcode must take that opcode's stack
    # inputs as operands and produce its stack outputs
    evm_opcode = _EVM_OPCODES.get(inst.opcode.upper())
    if evm_opcode is None:
        return False
    _, n_inputs, n_outputs, _ = evm_opcode
    if len(inst.operands) != n_inputs or inst.num_outputs != n_outputs:
        errors.append(OpcodeArityError(caller, inst))
    return True


class LogArityError(OpcodeArityError):
    message: str = (
        "log must have a literal topic count in 0..4 followed by exactly "
        "that many topics, a size and an offset, and no output"
    )


def _check_log_arity(caller: IRFunction, inst: IRInstruction, errors: list[VenomError]) -> None:
    # internal operand order is [topic_count, topic_n-1, ..., topic0, size, offset].
    # the assembler trusts topic_count to pick LOG0..LOG4, so a mismatch
    # would emit a LOGn that consumes the wrong number of stack items.
    topic_count = inst.operands[0] if len(inst.operands) > 0 else None
    if (
        not isinstance(topic_count, IRLiteral)
        or not 0 <= topic_count.value <= 4
        or len(inst.operands) != topic_count.value + 3
        or inst.num_outputs != 0
    ):
        errors.append(LogArityError(caller, inst))


class DretShapeError(VenomError):
    message: str = "dret operands are malformed"

    def __init__(self, caller: IRFunction, inst: IRInstruction, detail: str):
        self.caller = caller
        self.inst = inst
        self.detail = detail

    def __str__(self):
        bb = self.inst.parent
        return f"dret shape error in {self.caller.name}: {self.detail}\n  {self.inst}\n\n{bb}"


class DretReturnMixError(VenomError):
    message: str = "function cannot mix ret and dret"

    def __init__(self, function: IRFunction):
        self.function = function

    def __str__(self):
        return f"function {self.function.name} mixes 'ret' and 'dret'"


class DretShapeMismatch(VenomError):
    message: str = "function has inconsistent dret shape"

    def __init__(self, function: IRFunction, shapes: set[tuple[int, int]]):
        self.function = function
        self.shapes = shapes

    def __str__(self):
        return (
            f"function {self.function.name} has inconsistent 'dret' shapes: {sorted(self.shapes)}"
        )


class RetfmpShapeError(VenomError):
    message: str = "retfmp operands are malformed"

    def __init__(self, caller: IRFunction, inst: IRInstruction, detail: str):
        self.caller = caller
        self.inst = inst
        self.detail = detail

    def __str__(self):
        bb = self.inst.parent
        return f"retfmp shape error in {self.caller.name}: {self.detail}\n  {self.inst}\n\n{bb}"


class RetfmpReturnMixError(VenomError):
    message: str = "function cannot mix retfmp with ret or dret"

    def __init__(self, function: IRFunction):
        self.function = function

    def __str__(self):
        return f"function {self.function.name} mixes 'retfmp' with 'ret' or 'dret'"


class ParamLayoutError(VenomError):
    message: str = "function param layout is malformed"

    def __init__(self, function: IRFunction, detail: str, inst: IRInstruction | None = None):
        self.function = function
        self.detail = detail
        self.inst = inst

    def __str__(self):
        s = f"param layout error in {self.function.name}: {self.detail}"
        if self.inst is not None:
            s += f"\n  {self.inst}"
        return s


class FmpAnnotationError(VenomError):
    message: str = "function-header annotation is missing or inconsistent"

    def __init__(self, function: IRFunction, detail: str, inst: IRInstruction | None = None):
        self.function = function
        self.detail = detail
        self.inst = inst

    def __str__(self):
        s = f"annotation error in {self.function.name}: {self.detail}"
        if self.inst is not None:
            s += f"\n  {self.inst}"
        return s


class MixedFmpIRError(VenomError):
    message: str = "mixed raw/lowered FMP IR"

    def __init__(self, function: IRFunction, detail: str, inst: IRInstruction | None = None):
        self.function = function
        self.detail = detail
        self.inst = inst

    def __str__(self):
        s = f"mixed raw/lowered FMP IR in {self.function.name}: {self.detail}"
        if self.inst is not None:
            s += f"\n  {self.inst}"
        return s


class PostLoweringError(VenomError):
    message: str = "lowered IR violates the frozen FMP convention"

    def __init__(self, function: IRFunction, detail: str, inst: IRInstruction | None = None):
        self.function = function
        self.detail = detail
        self.inst = inst

    def __str__(self):
        s = f"post-lowering error in {self.function.name}: {self.detail}"
        if self.inst is not None:
            s += f"\n  {self.inst}"
        return s


class UnsupportedInstruction(VenomError):
    message: str = "unsupported instruction"

    def __init__(self, caller: IRFunction, inst: IRInstruction, detail: str):
        self.caller = caller
        self.inst = inst
        self.detail = detail

    def __str__(self):
        bb = self.inst.parent
        return (
            f"unsupported instruction in {self.caller.name}: {self.detail}\n  {self.inst}\n\n{bb}"
        )


def _handle_var_definition(
    fn: IRFunction, bb: IRBasicBlock, var_def: VarDefinition
) -> list[VenomError]:
    errors: list[VenomError] = []
    for inst in bb.instructions:
        if inst.opcode == "phi":
            for label, op in inst.phi_operands:
                defined = var_def.defined_vars_bb[fn.get_basic_block(label.name)]
                if op not in defined:
                    errors.append(VarNotDefined(var=op, inst=inst))
            continue
        defined = var_def.defined_vars[inst]
        for op in inst.operands:
            if isinstance(op, IRVariable):
                if op not in defined:
                    errors.append(VarNotDefined(var=op, inst=inst))
    return errors


def find_semantic_errors_fn(fn: IRFunction) -> list[VenomError]:
    errors: list[VenomError] = []

    # check that all the bbs are terminated
    for bb in fn.get_basic_blocks():
        if not bb.is_terminated:
            errors.append(BasicBlockNotTerminated(basicblock=bb))

    if len(errors) > 0:
        return errors

    ac = IRAnalysesCache(fn, isolated=True)
    var_def: VarDefinition = ac.request_analysis(VarDefinition)
    for bb in fn.get_basic_blocks():
        e = _handle_var_definition(fn, bb, var_def)
        errors.extend(e)
    return errors


def _collect_ret_arities(context: IRContext) -> dict[IRFunction, set[int]]:
    ret_arities: dict[IRFunction, set[int]] = {}
    for fn in context.functions.values():
        arities: set[int] = set()
        for bb in fn.get_basic_blocks():
            for inst in bb.instructions:
                if inst.opcode in ("ret", "retfmp"):
                    # last operand is return PC; all preceding (if any) are return values
                    arities.add(len(inst.operands) - 1)
                elif inst.opcode == "dret":
                    shape = parse_dret_shape(inst)
                    if shape is not None:
                        ordinary_count, dyn_count = shape
                        arities.add(ordinary_count + dyn_count)

        ret_arities[fn] = arities

    return ret_arities


def _find_fmp_errors(fn: IRFunction) -> list[VenomError]:
    """
    Validate the shapes of the raw FMP publishing terminators (`dret`,
    `retfmp`) and their mixing rules with plain `ret`.
    """
    errors: list[VenomError] = []
    shapes: set[tuple[int, int]] = set()
    has_ret = False
    has_dret = False
    has_retfmp = False
    layout = FunctionCallLayout(fn)

    for bb in fn.get_basic_blocks():
        for inst in bb.instructions:
            if inst.opcode == "ret":
                has_ret = True
                continue
            if inst.opcode == "retfmp":
                has_retfmp = True
                if inst.num_outputs != 0:
                    errors.append(RetfmpShapeError(fn, inst, "retfmp must not have outputs"))
                    continue
                if len(inst.operands) == 0:
                    errors.append(
                        RetfmpShapeError(fn, inst, "expected return values and return_pc")
                    )
                    continue

                # like dret, retfmp publishes the FMP to the caller, which is
                # only meaningful in internal functions with a return-PC param.
                return_pc = inst.operands[-1]
                if layout.param_for_alias(return_pc) is None:
                    errors.append(RetfmpShapeError(fn, inst, "return_pc must be a param alias"))
                continue
            if inst.opcode != "dret":
                continue

            has_dret = True
            if inst.num_outputs != 0:
                errors.append(DretShapeError(fn, inst, "dret must not have outputs"))
                continue

            shape = parse_dret_shape(inst)
            if shape is None:
                errors.append(
                    DretShapeError(
                        fn,
                        inst,
                        "expected literal dyn_count >= 1, dynamic src/size pairs, and return_pc",
                    )
                )
                continue

            # dret is valid only in internal functions with a return-PC param.
            # A static label (or any other unresolvable return_pc) must be
            # rejected: the lowered convention would otherwise conjure an FMP
            # param that pops the caller's return PC at runtime.
            return_pc = inst.operands[-1]
            if layout.param_for_alias(return_pc) is None:
                errors.append(DretShapeError(fn, inst, "return_pc must be a param alias"))
                continue

            shapes.add(shape)

    if has_ret and has_dret:
        errors.append(DretReturnMixError(fn))

    if has_retfmp and (has_ret or has_dret):
        errors.append(RetfmpReturnMixError(fn))

    if len(shapes) > 1:
        errors.append(DretShapeMismatch(fn, shapes))

    return errors


def _find_function_call_layout_errors(fn: IRFunction) -> list[VenomError]:
    errors: list[VenomError] = []
    layout = FunctionCallLayout(fn)

    return_pc = layout.return_pc_param
    if return_pc is not None:
        if layout.params[-1] is not return_pc:
            errors.append(
                FunctionCallLayoutError(fn, "return-PC param must be the final function param")
            )
        else:
            # every ret must anchor the same (final) return-PC param
            for bb in fn.get_basic_blocks():
                for inst in bb.instructions:
                    if inst.opcode not in RET_INSTRUCTIONS or len(inst.operands) == 0:
                        continue
                    ret_pc_param = layout.param_for_alias(inst.operands[-1])
                    if ret_pc_param is not None and ret_pc_param is not return_pc:
                        errors.append(
                            FunctionCallLayoutError(
                                fn, "ret anchors a param other than the return-PC param"
                            )
                        )
                        return errors

    if fn._has_memory_return_buffer_param and layout.expected_user_arg_count == 0:
        errors.append(
            FunctionCallLayoutError(
                fn, "memory return buffer metadata requires at least one user param"
            )
        )

    return errors


# lowered FMP artifacts: a function containing any of these has a (partially)
# materialized FMP convention and must carry the `[fmp_lowered]` annotation
# (i.e. have its `fmp_signature` set). Note `retpc_param` is *not* in this
# set: it is a level-neutral syntactic name for the return-PC slot, emitted
# by the frontend in raw IR.
LOWERED_FMP_ARTIFACTS = frozenset(["fmp_param", "bump", "initial_fmp"])


def _fn_has_raw_fmp_ops(fn: IRFunction) -> bool:
    return any(
        inst.opcode in RAW_FMP_OPS for bb in fn.get_basic_blocks() for inst in bb.instructions
    )


def _find_param_layout_errors(fn: IRFunction) -> list[VenomError]:
    errors: list[VenomError] = []

    fmp_count = 0
    retpc_count = 0
    seen_fmp = False
    seen_retpc = False
    for inst in fn.entry.instructions:
        if inst.opcode == "fmp_param":
            fmp_count += 1
            if len(inst.operands) != 0 or inst.num_outputs != 1:
                errors.append(
                    ParamLayoutError(fn, "fmp_param must have 0 operands and 1 output", inst)
                )
            if seen_retpc:
                errors.append(ParamLayoutError(fn, "fmp_param must come before retpc_param", inst))
            seen_fmp = True
        elif inst.opcode == "retpc_param":
            retpc_count += 1
            if len(inst.operands) != 0 or inst.num_outputs != 1:
                errors.append(
                    ParamLayoutError(fn, "retpc_param must have 0 operands and 1 output", inst)
                )
            seen_retpc = True
        elif inst.opcode == "param":
            if seen_fmp or seen_retpc:
                errors.append(
                    ParamLayoutError(
                        fn,
                        "plain param after fmp_param/retpc_param (canonical order is "
                        "[param*, fmp_param?, retpc_param?])",
                        inst,
                    )
                )

    if fmp_count > 1:
        errors.append(ParamLayoutError(fn, "at most one fmp_param allowed"))
    if retpc_count > 1:
        errors.append(ParamLayoutError(fn, "at most one retpc_param allowed"))

    for bb in fn.get_basic_blocks():
        if bb is fn.entry:
            continue
        for inst in bb.instructions:
            if inst.opcode in ("fmp_param", "retpc_param"):
                errors.append(
                    ParamLayoutError(fn, f"{inst.opcode} only allowed in the entry block", inst)
                )

    return errors


def _find_mixed_fmp_errors(fn: IRFunction) -> list[VenomError]:
    # raw FMP opcodes may not coexist with the lowered convention in the
    # same function: such half-lowered IR would make FmpLoweringPass (the
    # single owner of the convention) thread a function whose shape is
    # partially materialized by someone else.
    errors: list[VenomError] = []
    if not _fn_has_raw_fmp_ops(fn):
        return errors

    if fn._fmp_signature is not None:
        errors.append(
            MixedFmpIRError(fn, "function annotated `fmp_lowered` contains raw FMP opcodes")
        )

    for bb in fn.get_basic_blocks():
        for inst in bb.instructions:
            if inst.opcode in LOWERED_FMP_ARTIFACTS:
                errors.append(
                    MixedFmpIRError(fn, f"raw FMP opcodes coexist with lowered `{inst.opcode}`")
                )
                return errors

    return errors


def _find_annotation_errors(fn: IRFunction) -> list[VenomError]:
    """
    The function-header annotation (`[fmp_lowered]` / `[fmp_lowered,
    fmp_publishes]`, materialized as `fn._fmp_signature`) is the only
    carrier of the lowered-convention facts that are not opcodes. Enforce
    that it is present exactly when the IR is lowered and that the lowered
    shape is internally consistent with it.
    """
    errors: list[VenomError] = []
    sig = fn._fmp_signature

    if sig is None:
        for bb in fn.get_basic_blocks():
            for inst in bb.instructions:
                if inst.opcode in LOWERED_FMP_ARTIFACTS:
                    errors.append(
                        FmpAnnotationError(
                            fn,
                            f"lowered FMP artifact `{inst.opcode}` requires the "
                            "`[fmp_lowered]` function-header annotation",
                            inst,
                        )
                    )
                    return errors
        return errors

    layout = FunctionCallLayout(fn)
    for bb in fn.get_basic_blocks():
        for inst in bb.instructions:
            if inst.opcode != "ret" or len(inst.operands) == 0:
                continue
            if sig.publishes and len(inst.operands) < 2:
                # publishing convention: ret operands are
                # [user returns..., adopted FMP, return_pc]
                errors.append(
                    FmpAnnotationError(
                        fn,
                        "function annotated `fmp_publishes` must return the hidden "
                        "adopted-FMP value before the return PC",
                        inst,
                    )
                )
                continue
            ret_pc_param = layout.param_for_alias(inst.operands[-1])
            if ret_pc_param is not None and ret_pc_param.opcode == "param":
                # lowered IR carries the convention in opcodes only: a plain
                # param cannot serve as the return PC (no ret-anchored
                # discovery at this level)
                errors.append(
                    FmpAnnotationError(
                        fn,
                        "lowered function must name its return-PC param with `retpc_param`",
                        inst,
                    )
                )

    return errors


def find_calling_convention_errors(context: IRContext) -> list[VenomError]:
    errors: list[VenomError] = []

    # Enforce invoke binding exactly callee arity
    for fn in context.functions.values():
        errors.extend(_find_fmp_errors(fn))
        errors.extend(_find_param_layout_errors(fn))
        errors.extend(_find_mixed_fmp_errors(fn))
        errors.extend(_find_annotation_errors(fn))

    ret_arities = _collect_ret_arities(context)

    for fn, arities in ret_arities.items():
        errors.extend(_find_function_call_layout_errors(fn))

        if len(arities) > 1:
            errors.append(InconsistentReturnArity(fn, arities))

    for caller in context.functions.values():
        for bb in caller.get_basic_blocks():
            for inst in bb.instructions:
                got_num = inst.num_outputs
                if inst.opcode == "initial_fmp":
                    # checked before the generic multi-output rule so a
                    # malformed initial_fmp reports its arity error rather
                    # than MultiOutputNotAllowed
                    _check_fixed_arity(caller, inst, errors)
                    # a wrong operand or output count is already reported
                    if len(inst.operands) != 1 or got_num != 1:
                        continue
                    if not isinstance(inst.operands[0], IRLiteral):
                        # the static memory bound is an assembler immediate
                        errors.append(InitialFmpArityError(caller, inst))
                    continue

                # Disallow multi-output except on invoke and bump. dalloca
                # is fixed at one output, but routes through its specific
                # arity error (like initial_fmp above) rather than the
                # generic multi-output one.
                if got_num > 1 and inst.opcode not in ("invoke", "bump", "dalloca"):
                    errors.append(MultiOutputNotAllowed(caller, inst))
                    continue
                if inst.opcode in _FIXED_ARITY:
                    _check_fixed_arity(caller, inst, errors)
                    continue
                if inst.opcode == "log":
                    _check_log_arity(caller, inst, errors)
                    continue
                if _check_evm_arity(caller, inst, errors):
                    continue
                if inst.opcode == "memtop":
                    errors.append(
                        UnsupportedInstruction(
                            caller, inst, "`memtop` has been removed; use `dalloca` instead"
                        )
                    )
                    continue
                if inst.opcode != "invoke":
                    continue
                layout = InvokeLayout(context, inst)
                target = layout.target
                callee = layout.callee
                if not isinstance(target, IRLabel) or callee is None:
                    errors.append(InvokeTargetError(caller, inst))
                    continue

                callee_layout = layout.callee_layout
                assert callee_layout is not None  # callee resolved above
                expected_operand_count = layout.expected_operand_count
                assert expected_operand_count is not None
                if len(inst.operands) != expected_operand_count:
                    errors.append(
                        InvokeArgumentCountMismatch(
                            caller,
                            callee,
                            inst,
                            callee_layout.expected_user_arg_count,
                            int(layout.expects_hidden_fmp),
                            layout.actual_operand_count_after_target,
                        )
                    )
                elif layout.expects_hidden_fmp and caller._fmp_signature is None:
                    # an invoke already carrying the hidden FMP operand is
                    # only legal in an already-lowered (annotated) caller.
                    # In any other function FmpLoweringPass is the sole
                    # writer of that operand (assert-and-set): half-lowered
                    # input must be rejected here so the pass-level panic is
                    # unreachable.
                    errors.append(
                        MixedFmpIRError(
                            caller,
                            f"invoke of {callee.name} carries a hidden FMP operand "
                            "but the caller is not lowered",
                            inst,
                        )
                    )

                callee_sig = callee._fmp_signature
                if (
                    callee_sig is not None
                    and callee_sig.publishes
                    and caller._fmp_signature is None
                ):
                    # a lowered publishing callee returns a hidden adopted-FMP
                    # value; binding (and consuming) it is part of the lowered
                    # convention, which FmpLoweringPass alone materializes --
                    # a raw caller cannot legally express this call.
                    errors.append(
                        MixedFmpIRError(
                            caller,
                            f"invoke of publishing lowered callee {callee.name} "
                            "from a non-lowered caller",
                            inst,
                        )
                    )

                arities = ret_arities[callee]

                if len(arities) == 0:
                    expected_num = 0
                elif len(arities) == 1:
                    expected_num = next(iter(arities))
                else:
                    # a function with InconsistentReturnArity, we already
                    # checked this above
                    continue

                if got_num != expected_num:
                    errors.append(InvokeArityMismatch(caller, inst, expected_num, got_num))

    return errors


def find_semantic_errors(context: IRContext) -> list[VenomError]:
    errors: list[VenomError] = []

    # Per-function basic checks (var definitions, bb termination, etc.)
    for fn in context.functions.values():
        errors.extend(find_semantic_errors_fn(fn))

    # Calling convention errors can be reported too if desired
    errors.extend(find_calling_convention_errors(context))

    return errors


def check_venom_ctx(context: IRContext):
    errors = find_semantic_errors(context)

    if errors:
        raise ExceptionGroup("venom semantic errors", errors)


def check_calling_convention(context: IRContext):
    errors = find_calling_convention_errors(context)
    if errors:
        raise ExceptionGroup("venom calling convention errors", errors)


def _is_fmp_rooted(
    value: IROperand, roots: set[IRVariable], dfg: DFGAnalysis, seen: set[IRVariable] | None = None
) -> bool:
    """
    Check that `value` derives from one of the function's FMP roots (the
    hidden FMP param or an `initial_fmp` instruction) through the FMP value
    grammar: assign/phi chains, `bump` outputs, hidden adopted-FMP invoke
    outputs and add/sub offsets.
    """
    if value in roots:
        return True
    if not isinstance(value, IRVariable):
        return False

    if seen is None:
        seen = set()
    if value in seen:
        # optimistic on cycles (loop-carried runners form phi/bump cycles):
        # a cycle's rootedness is determined by its loop-external inputs,
        # which the phi branch checks separately.
        return True
    seen.add(value)

    producer = dfg.get_producing_instruction(value)
    if producer is None:
        return False

    if producer.opcode == "assign" and len(producer.operands) == 1:
        return _is_fmp_rooted(producer.operands[0], roots, dfg, seen)

    if producer.opcode == "phi":
        return all(_is_fmp_rooted(op, roots, dfg, seen.copy()) for _, op in producer.phi_operands)

    if producer.opcode == "bump":
        # both outputs are FMP-derived: outputs[0] is the pre-bump FMP (the
        # allocation pointer / reclaim mark), outputs[1] the advanced FMP
        return _is_fmp_rooted(producer.operands[0], roots, dfg, seen)

    if producer.opcode in ("add", "sub"):
        # FMP values are affine offsets of the root (e.g. the desugared
        # dret pack-destination chain)
        return any(_is_fmp_rooted(op, roots, dfg, seen.copy()) for op in producer.operands)

    if producer.opcode == "invoke":
        fn = producer.parent.parent
        callee = InvokeLayout(fn.ctx, producer).callee
        if callee is None or callee._fmp_signature is None:
            return False
        outputs = producer.get_outputs()
        return callee._fmp_signature.publishes and len(outputs) > 0 and outputs[-1] == value

    return False


def _find_fmp_rootedness_errors(fn: IRFunction) -> list[VenomError]:
    errors: list[VenomError] = []

    checks: list[tuple[IRInstruction, IROperand]] = []
    for bb in fn.get_basic_blocks():
        for inst in bb.instructions:
            if inst.opcode == "bump" and len(inst.operands) == 2:
                checks.append((inst, inst.operands[0]))
            elif inst.opcode == "invoke":
                callee = InvokeLayout(fn.ctx, inst).callee
                if callee is None or callee._fmp_signature is None:
                    continue
                if callee._fmp_signature.has_fmp_param and len(inst.operands) > 1:
                    checks.append((inst, inst.operands[-1]))

    if len(checks) == 0:
        return errors

    roots: set[IRVariable] = set()
    hidden_fmp_param = FunctionCallLayout(fn).hidden_fmp_param
    if hidden_fmp_param is not None:
        roots.add(hidden_fmp_param.output)
    for bb in fn.get_basic_blocks():
        for inst in bb.instructions:
            if inst.opcode == "initial_fmp" and inst.num_outputs == 1:
                roots.add(inst.output)

    dfg = IRAnalysesCache(fn, isolated=True).request_analysis(DFGAnalysis)
    for inst, operand in checks:
        if not _is_fmp_rooted(operand, roots, dfg):
            what = "bump base" if inst.opcode == "bump" else "hidden invoke operand"
            errors.append(PostLoweringError(fn, f"{what} is not FMP-rooted", inst))

    return errors


def find_post_lowering_errors(context: IRContext) -> list[VenomError]:
    """
    Validate the frozen FMP calling convention after the pass pipeline:
    - no raw FMP opcode survives lowering
    - the physical param shape matches the frozen `fmp_signature`
    - invoke operand/output counts match the callee's frozen signature
    - every bump base and hidden invoke operand is FMP-rooted
    """
    errors: list[VenomError] = []

    for fn in context.functions.values():
        # the param-layout invariants (single fmp_param, canonical order,
        # entry-block-only) are validated on input, but the shape checks
        # below count params through FunctionCallLayout, which assumes
        # them -- re-check so a pass bug cannot turn a malformed layout
        # into a silently wrong expected operand count.
        errors.extend(_find_param_layout_errors(fn))
        for bb in fn.get_basic_blocks():
            for inst in bb.instructions:
                if inst.opcode in RAW_FMP_OPS:
                    errors.append(
                        PostLoweringError(fn, f"raw `{inst.opcode}` survived lowering", inst)
                    )

        sig = fn._fmp_signature
        if sig is None:
            errors.append(
                PostLoweringError(fn, "missing fmp_signature (FmpLoweringPass did not run?)")
            )
            continue

        has_param = FunctionCallLayout(fn).has_physical_hidden_fmp_param
        if has_param != sig.has_fmp_param:
            errors.append(
                PostLoweringError(
                    fn,
                    f"physical hidden-FMP param shape ({has_param}) does not match "
                    f"frozen fmp_signature ({sig.has_fmp_param})",
                )
            )

    if len(errors) > 0:
        # shape facts below assume the per-function invariants hold
        return errors

    ret_arities = _collect_ret_arities(context)

    for caller in context.functions.values():
        for bb in caller.get_basic_blocks():
            for inst in bb.instructions:
                if inst.opcode != "invoke":
                    continue
                layout = InvokeLayout(context, inst)
                callee = layout.callee
                if callee is None:
                    continue
                callee_sig = callee._fmp_signature
                assert callee_sig is not None  # checked above

                # the per-function loop above already verified the physical
                # hidden-FMP param shape matches callee_sig.has_fmp_param, so
                # the syntactic expected_operand_count equals the frozen
                # signature's operand count here
                expected_operands = layout.expected_operand_count
                assert expected_operands is not None  # callee resolved above
                if len(inst.operands) != expected_operands:
                    errors.append(
                        PostLoweringError(
                            caller,
                            f"invoke of {callee.name} expects {expected_operands} operand(s) "
                            f"per frozen signature, got {len(inst.operands)}",
                            inst,
                        )
                    )

                expected_outputs = None
                if callee._return_value_count is not None:
                    expected_outputs = callee._return_value_count + int(callee_sig.publishes)
                elif len(ret_arities[callee]) == 1:
                    # post-lowering, the hidden adopted-FMP value is part of
                    # the ret operands, so the single arity is the full
                    # output count
                    expected_outputs = next(iter(ret_arities[callee]))

                if expected_outputs is not None and inst.num_outputs != expected_outputs:
                    errors.append(
                        PostLoweringError(
                            caller,
                            f"invoke of {callee.name} expects {expected_outputs} output(s) "
                            f"per frozen signature, got {inst.num_outputs}",
                            inst,
                        )
                    )

    for fn in context.functions.values():
        errors.extend(_find_fmp_rootedness_errors(fn))

    return errors


def check_post_lowering(context: IRContext):
    errors = find_post_lowering_errors(context)
    if len(errors) > 0:
        raise ExceptionGroup("venom post-lowering errors", errors)


def check_mem_ops(context: IRContext):
    for fn in context.get_functions():
        for bb in fn.get_basic_blocks():
            for inst in bb.instructions:
                write_op = get_memory_write_op(inst)
                read_op = get_memory_read_op(inst)
                if write_op is not None:
                    size = get_write_max_size(inst)
                    if size is not None and isinstance(write_op, IRLiteral):
                        raise CompilerPanic("Concrete memory write")  # pragma: no cover
                if read_op is not None:
                    size = get_read_size(inst)
                    if size is None or not isinstance(read_op, IRLiteral):
                        continue
                    raise CompilerPanic("Concrete memory read")  # pragma: no cover
