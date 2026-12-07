from __future__ import annotations

from typing import Any, Iterable

from vyper.evm.assembler.instructions import (
    CONST,
    CONSTREF,
    DATA_ITEM,
    PUSH,
    PUSH_OFST,
    PUSHLABEL,
    AssemblyInstruction,
    DataHeader,
    Label,
    TaggedInstruction,
)
from vyper.evm.assembler.optimizer import optimize_assembly
from vyper.evm.opcodes import get_opcodes
from vyper.exceptions import CompilerPanic
from vyper.utils import OrderedSet, ceil32, wrap256
from vyper.venom.analysis import (
    CFGAnalysis,
    DFGAnalysis,
    IRAnalysesCache,
    IRGlobalAnalysesCache,
    LivenessAnalysis,
)
from vyper.venom.basicblock import (
    ONE_TO_ONE_INSTRUCTIONS,
    PSEUDO_INSTRUCTION,
    TEST_INSTRUCTIONS,
    IRBasicBlock,
    IRInstruction,
    IRLabel,
    IRLiteral,
    IROperand,
    IRVariable,
)
from vyper.venom.context import IRContext, IRFunction
from vyper.venom.stack_model import StackModel
from vyper.venom.stack_safety import StackCleanupSafety
from vyper.venom.stack_spiller import StackSpiller

DEBUG_SHOW_COST = False
if DEBUG_SHOW_COST:
    import sys


def _revert_postamble() -> list[AssemblyInstruction]:
    # note: PUSH(0) is evm version dependent (PUSH0 is only available from
    # shanghai on), so this must be constructed per-compilation rather than
    # frozen into a module-level constant.
    return [Label("revert"), *PUSH(0), "DUP1", "REVERT"]


# Name of the assembler-level CONST used by `initial_fmp <bound>`. The CONST
# is declared at the end of assembly generation (after spill analysis
# completes) and resolved at assembly time.
def _initial_fmp_const(bound: int) -> str:
    return f"__initial_fmp_{bound}__"


class _DeadStackItem(IROperand):
    """An intentionally retained physical stack slot with no logical value."""

    def __init__(self) -> None:
        super().__init__(object())

    def __repr__(self) -> str:
        return "<dead>"


def _assembly_peak_stack_growth(assembly: Iterable[AssemblyInstruction]) -> int:
    """Return the largest EVM stack increase in a straight-line assembly fragment."""
    height = 0
    peak = 0
    opcodes = get_opcodes()

    for item in assembly:
        if isinstance(item, (PUSHLABEL, PUSH_OFST)):
            height += 1
        elif isinstance(item, str):
            opcode = opcodes.get(item.upper())
            if opcode is None:
                raise CompilerPanic(f"Unknown assembly stack effect for {item}")
            _, inputs, outputs, _ = opcode
            height += outputs - inputs
        peak = max(peak, height)

    return peak


def apply_line_numbers(inst: IRInstruction, asm) -> list[str]:
    ret = []
    for op in asm:
        if isinstance(op, str) and not isinstance(op, TaggedInstruction):
            ret.append(TaggedInstruction(op, inst.ast_source, inst.error_msg))
        else:
            ret.append(op)
    return ret  # type: ignore


def _as_asm_symbol(label: IRLabel) -> Label:
    # Lower an IRLabel to an assembly symbol
    return Label(label.value)


def _ofst(label: Label, value: int) -> list[Any]:
    # resolve at compile time using magic PUSH_OFST op
    return [PUSH_OFST(label, value)]


# TODO: "assembly" gets into the recursion due to how the original
# IR was structured recursively in regards with the deploy instruction.
# There, recursing into the deploy instruction was by design, and
# made it easier to make the assembly generated "recursive" (i.e.
# instructions being lists of instructions). We don't have this restriction
# anymore, so we can probably refactor this to be iterative in coordination
# with the assembler. My suggestion is to let this be for now, and we can
# refactor it later when we are finished phasing out the old IR.
class VenomCompiler:
    ctx: IRContext
    label_counter = 0
    visited_basicblocks: OrderedSet  # {IRBasicBlock}
    liveness: LivenessAnalysis
    dfg: DFGAnalysis
    cfg: CFGAnalysis

    def __init__(self, ctx: IRContext):
        # TODO: maybe just accept a single IRContext
        self.ctx = ctx
        self.label_counter = 0
        self.visited_basicblocks = OrderedSet()
        self.spiller = StackSpiller(ctx)
        self._initial_fmp_bounds: OrderedSet[int] = OrderedSet()
        self._analyses_cache: IRAnalysesCache | None = None
        self._stack_cleanup_safety: StackCleanupSafety | None = None
        self._function_peak_stack_heights: dict[IRFunction, int] = {}

    def mklabel(self, name: str) -> Label:
        self.label_counter += 1
        return Label(f"{name}_{self.label_counter}")

    def generate_evm_assembly(self, no_optimize: bool = False) -> list[AssemblyInstruction]:
        self.visited_basicblocks = OrderedSet()
        self.label_counter = 0
        self.spiller.reset_for_codegen()
        self._initial_fmp_bounds = OrderedSet()
        self._analyses_cache = None
        self._stack_cleanup_safety = None
        self._function_peak_stack_heights = {}

        asm: list[AssemblyInstruction] = []
        previous_global_cache = self.ctx.global_analyses_cache
        analyses_caches = {fn: IRAnalysesCache(fn) for fn in self.ctx.functions.values()}
        self.ctx.global_analyses_cache = IRGlobalAnalysesCache(self.ctx, analyses_caches)

        try:
            for fn in self.ctx.functions.values():
                ac = analyses_caches[fn]
                self._analyses_cache = ac

                self.liveness = ac.request_analysis(LivenessAnalysis)
                self.dfg = ac.request_analysis(DFGAnalysis)
                self.cfg = ac.request_analysis(CFGAnalysis)

                assert self.cfg.is_normalized(), "Non-normalized CFG!"

                self.spiller.set_current_function(fn)
                self.spiller.reset_spill_slots()
                self._generate_evm_for_basicblock_r(asm, fn.entry, StackModel(), {}, None)

            if self._stack_cleanup_safety is not None:
                self._stack_cleanup_safety.verify_codegen(self._function_peak_stack_heights)
        finally:
            self.ctx.global_analyses_cache = previous_global_cache
            self._analyses_cache = None
            self._stack_cleanup_safety = None
            self.spiller.set_current_function(None)

        asm.extend(_revert_postamble())

        # Declare the initial-FMP CONSTs referenced (the entry function's FMP
        # roots are explicit `initial_fmp` instructions, lowered to CONSTREF
        # pushes below). The declarations must sit in the assembly stream
        # before resolve_symbols runs; their values are known now that all
        # per-function codegen (and spill analysis) has completed. They emit
        # no bytes and are kept after the code, next to the data segment.
        for bound in self._initial_fmp_bounds:
            asm.append(CONST(_initial_fmp_const(bound), self._initial_fmp_value(bound)))

        # Append data segment
        for data_section in self.ctx.data_segment:
            label = data_section.label
            asm_data_section: list[AssemblyInstruction] = []
            asm_data_section.append(DataHeader(_as_asm_symbol(label)))
            for item in data_section.data_items:
                data = item.data
                if isinstance(data, IRLabel):
                    asm_data_section.append(DATA_ITEM(_as_asm_symbol(data)))
                else:
                    assert isinstance(data, bytes)
                    asm_data_section.append(DATA_ITEM(data))

            asm.extend(asm_data_section)

        if no_optimize is False:
            optimize_assembly(asm)

        return asm

    def _initial_fmp_value(self, bound: int) -> int:
        # `bound` is the static memory end of the root's region, computed
        # by FmpLoweringPass. The spill end is zero when nothing spills;
        # otherwise StackSpiller places every spill slot above every
        # function's static frame. Spill slots are not tracked per region,
        # so any spill raises every root to the spill end.
        spill_end = self.spiller.peak_spill_end
        max_eom = max(self.ctx.mem_allocator.fn_eom.values(), default=0)
        assert spill_end == 0 or spill_end >= max_eom, (spill_end, max_eom)
        return ceil32(max(bound, spill_end))

    def _stack_reorder(
        self,
        assembly: list,
        stack: StackModel,
        stack_ops: list[IROperand],
        spilled: dict[IROperand, int],
        dry_run: bool = False,
    ) -> int:
        if dry_run:
            assert len(assembly) == 0, "Dry run should not work on assembly"
            stack = stack.copy()
            spilled = spilled.copy()
            snap = self.spiller.snapshot()

        if len(stack_ops) == 0:
            return 0

        assert len(stack_ops) == len(
            set(stack_ops)
        ), f"duplicated stack {stack_ops}"  # precondition

        cost = 0

        # restore spilled ops
        for op in stack_ops:
            if op in spilled:
                assert isinstance(op, IRVariable)
                self.spiller.restore_spilled_operand(assembly, stack, spilled, op, dry_run=dry_run)

        depth_order = stack_ops.copy()
        depth_order.sort(key=lambda x: stack.get_depth(x))

        for op in depth_order:
            depth = stack.get_depth(op)
            if depth < -16:
                # Try to selectively spill items to bring target within SWAP16
                # range. If this fails, swap() handles it via bulk spill/restore.
                self._reduce_depth_via_spill(
                    assembly, stack, spilled, stack_ops, op, depth, dry_run
                )

        for i, op in enumerate(stack_ops):
            final_stack_depth = -(len(stack_ops) - i - 1)

            depth = stack.get_depth(op)
            assert depth != StackModel.NOT_IN_STACK
            if depth == final_stack_depth:
                continue

            to_swap = stack.peek(final_stack_depth)
            if self.dfg.are_equivalent(op, to_swap):
                # perform a "virtual" swap
                stack.poke(final_stack_depth, op)
                stack.poke(depth, to_swap)
                continue

            cost += self.spiller.swap(assembly, stack, depth, dry_run)
            cost += self.spiller.swap(assembly, stack, final_stack_depth, dry_run)

        assert stack._stack[-len(stack_ops) :] == stack_ops, (stack, stack_ops)

        if dry_run:
            self.spiller.restore(snap)

        return cost

    def _reduce_depth_via_spill(
        self,
        assembly: list,
        stack: StackModel,
        spilled: dict[IROperand, int],
        stack_ops: list[IROperand],
        target_op: IROperand,
        depth: int,
        dry_run: bool,
        reach: int = -16,
    ) -> None:
        while depth < reach:
            candidate_depth = self._select_spill_candidate(stack, stack_ops, depth)
            if candidate_depth is None:
                return
            self.spiller.spill_operand(assembly, stack, spilled, candidate_depth, dry_run)
            depth = stack.get_depth(target_op)
            # target_op is in stack_ops which is excluded from spill candidates,
            # so it should never be spilled
            assert depth != StackModel.NOT_IN_STACK

    def _select_spill_candidate(
        self, stack: StackModel, stack_ops: list[IROperand], target_depth: int
    ) -> int | None:
        forbidden = set(stack_ops)
        max_offset = min(16, -target_depth - 1, stack.height - 1)
        # stack should never be empty when reordering operands
        assert max_offset >= 0
        for offset in range(0, max_offset + 1):
            depth = -offset
            candidate = stack.peek(depth)
            if candidate in forbidden:
                continue
            if not isinstance(candidate, IRVariable):
                continue
            return depth
        return None

    def _values_to_keep_in_place(self, inst: IRInstruction, stack: StackModel) -> list[IROperand]:
        """
        The bottom part of the stack that stays as it is when values are
        spilled to bring an operand of `inst` within DUP16 reach.

        A spilled value comes back on top of the stack at its next use, and
        spilling a value from beneath others swaps the top of the stack into
        its slot. Either way values change place, and not every consumer can
        put them back with plain swaps.
        """
        bb = inst.parent

        # `_stack_reorder` places operand i of n at depth -(n - 1 - i) and
        # SWAP16 reaches depth -16: an instruction gets all its operands
        # swapped into place only if it has at most 17 of them on the stack.
        # of the instructions that can have more, an `invoke` has all its
        # operands but the target label there, and a `ret` its return values
        # and the return pc. as long as the block has such an instruction
        # ahead, the whole stack stays.
        idx = bb.instructions.index(inst)
        for later in bb.instructions[idx:]:
            if len(list(later.get_non_label_operands())) > 17:
                return stack._stack.copy()

        # a jmp into a join point restores the stack layout of the join, in
        # which a value that is live out of the block can be expected at any
        # depth. these values stay, with everything beneath them: a spill
        # swaps the top of the stack into the spilled slot, so spilling only
        # above the topmost live-out value never moves one. when the join
        # layout is deeper than SWAP16 reaches, the jmp would put a moved
        # value back through memory.
        live_out = self.liveness.out_vars(bb)
        num_kept = 0
        for i, item in enumerate(stack._stack):
            if item in live_out:
                num_kept = i + 1
        return stack._stack[:num_kept]

    def _emit_input_operands(
        self,
        assembly: list,
        inst: IRInstruction,
        ops: list[IROperand],
        stack: StackModel,
        next_liveness: OrderedSet[IRVariable],
        spilled: dict[IROperand, int],
    ) -> None:
        # PRE: we already have all the items on the stack that have
        # been scheduled to be killed. now it's just a matter of emitting
        # SWAPs, DUPs and PUSHes until we match the `ops` argument

        # to validate store expansion invariant -
        # each op is emitted at most once.
        seen: set[IROperand] = set()

        for op in ops:
            if isinstance(op, IRVariable) and op in spilled:
                self.spiller.restore_spilled_operand(assembly, stack, spilled, op)

            if isinstance(op, IRLabel):
                # invoke emits the actual instruction itself so we don't need
                # to emit it here but we need to add it to the stack map
                if inst.opcode != "invoke":
                    assembly.append(PUSHLABEL(_as_asm_symbol(op)))
                stack.push(op)
                continue

            if isinstance(op, IRLiteral):
                if op.value < -(2**255):
                    raise Exception(f"Value too low: {op.value}")
                elif op.value >= 2**256:
                    raise Exception(f"Value too high: {op.value}")
                assembly.extend(PUSH(wrap256(op.value)))
                stack.push(op)
                continue

            if op in next_liveness:
                depth = stack.get_depth(op)
                if depth < -15:
                    # out of DUP16 reach. spill values above `op` until their
                    # next use: dup() would spill and reload them around this
                    # one DUP, leaving `op` as deep for its next copy. values
                    # that have to keep their place are not spilled; if that
                    # leaves `op` out of reach, dup() spills and reloads what
                    # is still above it.
                    keep = self._values_to_keep_in_place(inst, stack)
                    self._reduce_depth_via_spill(
                        assembly, stack, spilled, ops + keep, op, depth, dry_run=False, reach=-15
                    )
                self.dup_op(assembly, stack, op)

            # guaranteed by store expansion
            assert op not in seen, (inst, op, seen)
            seen.add(op)

    def _prepare_stack_for_function(self, asm, fn: IRFunction, stack: StackModel) -> int:
        last_param_inst = None
        for inst in fn.entry.instructions:
            if not inst.is_param:
                # note: always well defined if the bb is terminated
                next_liveness = self.liveness.live_vars_at(inst)
                break

            last_param_inst = inst

            stack.push(inst.output)

        initial_height = stack.height

        # no params (only applies for global entry function)
        if last_param_inst is None:
            return initial_height

        to_pop: list[IRVariable] = []
        for var in stack._stack:
            if var not in next_liveness:
                assert isinstance(var, IRVariable)  # help mypy
                to_pop.append(var)

        self.popmany(asm, to_pop, stack)

        self._optimistic_swap(asm, last_param_inst, next_liveness, stack)
        return initial_height

    def _get_stack_cleanup_safety(self) -> StackCleanupSafety:
        if self._stack_cleanup_safety is None:
            assert self._analyses_cache is not None
            self._stack_cleanup_safety = self._analyses_cache.request_analysis(StackCleanupSafety)
        return self._stack_cleanup_safety

    @staticmethod
    def _assert_dead_stack_prefix(stack: StackModel) -> None:
        live_item_seen = False
        for item in stack._stack:
            if isinstance(item, _DeadStackItem):
                if live_item_seen:
                    raise CompilerPanic("Retained dead stack item is above a live item")
            else:
                live_item_seen = True

    def _observe_stack_height(
        self,
        fn: IRFunction,
        initial_height: int,
        assembly: Iterable[AssemblyInstruction],
        final_height: int,
        promised_height: int | None,
        location: object,
    ) -> None:
        actual_height = max(initial_height + _assembly_peak_stack_growth(assembly), final_height)
        previous_height = self._function_peak_stack_heights.get(fn, 0)
        self._function_peak_stack_heights[fn] = max(previous_height, actual_height)

        if promised_height is not None and actual_height > promised_height:
            raise CompilerPanic(
                f"Stack cleanup safety underestimated {location}: "
                f"codegen reached {actual_height}, bound was {promised_height}"
            )

    def popmany(self, asm, to_pop: Iterable[IRVariable], stack):
        to_pop = [var for var in to_pop if stack.get_depth(var) is not StackModel.NOT_IN_STACK]
        if len(to_pop) == 0:
            return

        # if the items to pop are contiguous, we can swap the top of
        # stack to just below the lowest item-to-pop and then just issue
        # sequential pops
        depths = [stack.get_depth(var) for var in to_pop]
        deepest = min(depths)
        expected = list(range(deepest, 0))
        if deepest < 0 and -deepest <= 16 and sorted(depths) == expected:
            self.spiller.swap(asm, stack, deepest)
            self.pop(asm, stack, len(to_pop))
            return

        # small heuristic: pop from shallowest first.
        to_pop.sort(key=lambda var: -stack.get_depth(var))

        # NOTE: we could get more fancy and try to optimize the swap
        # operations here, there is probably some more room for optimization.
        for var in to_pop:
            depth = stack.get_depth(var)

            if depth != 0:
                self.spiller.swap(asm, stack, depth)
            self.pop(asm, stack)

    def _generate_evm_for_basicblock_r(
        self,
        asm: list,
        basicblock: IRBasicBlock,
        stack: StackModel,
        spilled: dict[IROperand, int],
        stack_height_bound: int | None,
    ) -> None:
        if basicblock in self.visited_basicblocks:
            return
        self.visited_basicblocks.add(basicblock)

        if DEBUG_SHOW_COST:
            print(basicblock, file=sys.stderr)

        ref = asm
        asm = []

        # assembly entry point into the block
        asm.append(_as_asm_symbol(basicblock.label))

        fn = basicblock.parent
        if basicblock == fn.entry:
            prepare_start = len(asm)
            initial_height = self._prepare_stack_for_function(asm, fn, stack)
            self._observe_stack_height(
                fn,
                initial_height,
                asm[prepare_start:],
                stack.height,
                stack_height_bound,
                f"entry preparation for {fn.name}",
            )

        cleanup_start = len(asm)
        cleanup_initial_height = stack.height
        incoming_stack_height_bound = stack_height_bound
        if len(self.cfg.cfg_in(basicblock)) == 1:
            stack_height_bound = self.clean_stack_from_cfg_in(
                asm, basicblock, stack, stack_height_bound
            )
        self._observe_stack_height(
            fn,
            cleanup_initial_height,
            asm[cleanup_start:],
            stack.height,
            incoming_stack_height_bound,
            f"entry to {basicblock.label}",
        )
        self._observe_stack_height(
            fn,
            stack.height,
            (),
            stack.height,
            stack_height_bound,
            f"cleanup elision at {basicblock.label}",
        )

        all_insts = [inst for inst in basicblock.instructions if not inst.is_param]

        # Check if this block ends with a halting terminator (return, revert, stop)
        # If so, we don't need to pop dead variables since execution halts anyway
        is_halting_block = basicblock.is_halting

        for i, inst in enumerate(all_insts):
            if i + 1 < len(all_insts):
                next_liveness = self.liveness.live_vars_at(all_insts[i + 1])
            else:
                next_liveness = self.liveness.out_vars(basicblock)

            if stack_height_bound is not None:
                self._assert_dead_stack_prefix(stack)
            initial_height = stack.height
            instruction_asm = self._generate_evm_for_instruction(
                inst, stack, next_liveness, spilled, is_halting_block
            )
            if stack_height_bound is not None:
                self._assert_dead_stack_prefix(stack)
            self._observe_stack_height(
                fn, initial_height, instruction_asm, stack.height, stack_height_bound, inst
            )
            asm.extend(instruction_asm)

        if DEBUG_SHOW_COST:
            print(" ".join(map(str, asm)), file=sys.stderr)
            print("\n", file=sys.stderr)

        ref.extend(asm)

        # each successor starts from this block's spill slots, like `stack`
        # and `spilled`: a slot freed while generating one successor may
        # still hold a live spill on entry to the next one. a slot allocated
        # fresh on one successor's path is free again on the next: none is
        # live on entry to it, and a join point is entered with every live
        # value on the stack.
        spill_state = self.spiller.snapshot()
        for bb in self.cfg.cfg_out(basicblock):
            self.spiller.restore(spill_state)
            self._generate_evm_for_basicblock_r(
                ref, bb, stack.copy(), spilled.copy(), stack_height_bound
            )

    # Pop values from the stack at entry to bb.  Live values have the same
    # ordering and depth on every incoming path.  A must-halt path may retain
    # a dead prefix below them, so its physical height can intentionally differ.
    def clean_stack_from_cfg_in(
        self,
        asm: list,
        basicblock: IRBasicBlock,
        stack: StackModel,
        stack_height_bound: int | None = None,
    ) -> int | None:
        # the input block is a splitter block, like jnz or djmp
        assert len(in_bbs := self.cfg.cfg_in(basicblock)) == 1
        in_bb = in_bbs.first()
        assert len(self.cfg.cfg_out(in_bb)) > 1

        # inputs is the input variables we need from in_bb
        inputs = self.liveness.input_vars_from(in_bb, basicblock)

        # layout is the output stack layout for in_bb (which works
        # for all possible cfg_outs from the in_bb, in_bb is responsible
        # for making sure its output stack layout works no matter which
        # bb it jumps into).
        layout = self.liveness.out_vars(in_bb)
        to_pop = []
        for item in stack._stack:
            if not isinstance(item, IRVariable):
                continue
            if item not in inputs and item not in layout:
                to_pop.append(item)
        to_pop.extend(list(layout.difference(inputs)))
        self._assert_dead_stack_prefix(stack)
        physical_to_pop = [
            var for var in to_pop if stack.get_depth(var) is not StackModel.NOT_IN_STACK
        ]
        if len(physical_to_pop) == 0:
            return stack_height_bound

        live_depths = [
            depth
            for var in inputs
            if (depth := stack.get_depth(var)) is not StackModel.NOT_IN_STACK
        ]
        deepest_live_depth = min(live_depths) if len(live_depths) > 0 else None

        # A dead slot below every live slot can never deepen or reorder a
        # future operand.  Retaining only this prefix therefore cannot create
        # extra SWAP/DUP/spill work; every omitted POP is an unconditional gas
        # saving.  Dead slots interleaved with live values are cleaned normally.
        retainable = []
        for var in physical_to_pop:
            depth = stack.get_depth(var)
            assert depth is not StackModel.NOT_IN_STACK
            if deepest_live_depth is None or depth < deepest_live_depth:
                retainable.append(var)

        if len(retainable) == 0:
            self.popmany(asm, physical_to_pop, stack)
            return stack_height_bound

        to_cleanup = [var for var in physical_to_pop if var not in retainable]
        projected_height = stack.height - len(to_cleanup)

        # The first elision sees an accurate path height and establishes a
        # whole-region promise.  Later elisions reuse that promise instead of
        # consulting a model height which may come from another predecessor.
        promised_height = stack_height_bound
        if promised_height is None:
            promised_height = self._get_stack_cleanup_safety().stack_height_bound(
                basicblock, projected_height
            )

        if promised_height is None:
            self.popmany(asm, physical_to_pop, stack)
            return stack_height_bound

        self.popmany(asm, to_cleanup, stack)
        assert stack.height == projected_height

        # Forget the logical identities so a later halting phi join cannot
        # mistake retained junk for an incoming value.
        for var in retainable:
            depth = stack.get_depth(var)
            assert depth is not StackModel.NOT_IN_STACK
            stack.poke(depth, _DeadStackItem())

        self._assert_dead_stack_prefix(stack)
        return promised_height

    def _generate_evm_for_instruction(
        self,
        inst: IRInstruction,
        stack: StackModel,
        next_liveness: OrderedSet,
        spilled: dict[IROperand, int],
        skip_pops: bool = False,
    ) -> list[str]:
        assembly: list[AssemblyInstruction] = []
        opcode = inst.opcode

        #
        # generate EVM for op
        #

        # Step 1: Apply instruction special stack manipulations

        if opcode in ["jmp", "djmp", "jnz", "invoke"]:
            operands = list(inst.get_non_label_operands())

        elif opcode == "log":
            log_topic_count = inst.operands[0].value
            assert log_topic_count in [0, 1, 2, 3, 4], "Invalid topic count"
            operands = inst.operands[1:]
        elif opcode == "initial_fmp":
            # the bound is an immediate, not a stack operand
            operands = []
        elif opcode == "ret":
            # Schedule all operands (return values + return_pc) to ensure correct stack order.
            # IR convention: rightmost operand (return_pc) at TOS, values below.
            # After JUMP consumes return_pc, values are left in correct order for caller.
            operands = list(inst.operands)
        else:
            operands = inst.operands

        if opcode == "phi":
            ret = inst.output
            phis = list(inst.get_input_variables())
            depth = stack.get_phi_depth(phis)
            # collapse the arguments to the phi node in the stack.
            # example, for `%56 = %label1 %13 %label2 %14`, we will
            # find an instance of %13 *or* %14 in the stack and replace it with %56.
            to_be_replaced = stack.peek(depth)
            # SingleUseExpansion copies phi operands that are live past the phi
            assert to_be_replaced not in next_liveness
            stack.poke(depth, ret)
            # a dead phi (e.g. its only use was removed by a late
            # SimplifyCFGPass) must be popped like any other dead output,
            # otherwise its incoming value is stranded on the stack.
            if not skip_pops and ret not in next_liveness:
                self.popmany(assembly, [ret], stack)
            return apply_line_numbers(inst, assembly)

        if opcode == "offset":
            ofst, label = inst.operands
            assert isinstance(label, IRLabel)  # help mypy
            assembly.extend(_ofst(_as_asm_symbol(label), ofst.value))
            stack.push(inst.output)
            return apply_line_numbers(inst, assembly)

        # Step 2: Emit instruction's input operands
        self._emit_input_operands(assembly, inst, operands, stack, next_liveness, spilled)

        # Step 3: Reorder stack before join points
        if opcode == "jmp":
            # prepare stack for jump into a join point
            # we only need to reorder stack before join points, which after
            # cfg normalization, join points can only be led into by
            # jmp instructions.
            assert len(self.cfg.cfg_out(inst.parent)) == 1
            next_bb = self.cfg.cfg_out(inst.parent).first()

            # guaranteed by cfg normalization+simplification
            assert len(self.cfg.cfg_in(next_bb)) > 1

            target_stack = self.liveness.input_vars_from(inst.parent, next_bb)
            self._stack_reorder(assembly, stack, list(target_stack), spilled)

        if inst.is_commutative:
            cost_no_swap = self._stack_reorder([], stack, operands, spilled, dry_run=True)
            operands[-1], operands[-2] = operands[-2], operands[-1]
            cost_with_swap = self._stack_reorder([], stack, operands, spilled, dry_run=True)
            if cost_with_swap > cost_no_swap:
                operands[-1], operands[-2] = operands[-2], operands[-1]

        cost = self._stack_reorder([], stack, operands, spilled, dry_run=True)
        if DEBUG_SHOW_COST and cost:
            print("ENTER", inst, file=sys.stderr)
            print("  HAVE", stack, file=sys.stderr)
            print("  WANT", operands, file=sys.stderr)
            print("  COST", cost, file=sys.stderr)

        # final step to get the inputs to this instruction ordered
        # correctly on the stack

        self._stack_reorder(assembly, stack, operands, spilled)

        # some instructions (i.e. invoke) need to do stack manipulations
        # with the stack model containing the return value(s), so we fiddle
        # with the stack model beforehand.

        # Step 4: Push instruction's return value(s) to stack
        stack.pop(len(operands))
        outputs = inst.get_outputs()
        for out in outputs:
            stack.push(out)

        # Step 5: Emit the EVM instruction(s)
        if opcode in ONE_TO_ONE_INSTRUCTIONS:
            assembly.append(opcode.upper())
        elif opcode == "alloca":
            pass
        elif opcode == "bump":
            self._emit_bump(assembly)
        elif opcode == "dalloca":
            # FmpLoweringPass is expected to eliminate every `dalloca`
            # before we reach codegen. If we see one here, the pipeline is
            # misconfigured.
            raise CompilerPanic("dalloca reached codegen; FmpLoweringPass missing?")
        elif opcode == "dret":
            raise CompilerPanic("dret reached codegen; DretDesugarPass missing?")
        elif opcode in ("getfmp", "setfmp", "retfmp"):
            # FMP virtual-register opcodes exist only between DretDesugarPass
            # and FmpLoweringPass; the latter must thread them away.
            raise CompilerPanic(f"{opcode} reached codegen; FmpLoweringPass missing?")
        elif opcode == "initial_fmp":
            # Lowers to a deferred PUSH of the initial FMP value. We emit a
            # CONSTREF here and declare the CONST with the final value once
            # all per-function codegen (and spill analysis) has completed.
            (bound,) = inst.operands
            # FmpLoweringPass emits a literal, SingleUseExpansion leaves it
            # in place and check_venom rejects a non-literal
            assert isinstance(bound, IRLiteral), inst
            assembly.append(PUSH_OFST(CONSTREF(_initial_fmp_const(bound.value)), 0))
            self._initial_fmp_bounds.add(bound.value)
        elif opcode in ("param", "fmp_param", "retpc_param"):
            # names for entry stack slots; all three assemble identically
            # (no code emitted)
            pass
        elif opcode == "assign":
            pass
        elif opcode == "dbname":
            pass
        elif opcode == "jnz":
            # jump if not zero
            if_nonzero_label, if_zero_label = inst.get_label_operands()
            assembly.append(PUSHLABEL(_as_asm_symbol(if_nonzero_label)))
            assembly.append("JUMPI")

            # make sure the if_zero_label will be optimized out
            # assert if_zero_label == next(iter(inst.parent.cfg_out)).label

            assembly.append(PUSHLABEL(_as_asm_symbol(if_zero_label)))
            assembly.append("JUMP")

        elif opcode == "jmp":
            (target,) = inst.operands
            assert isinstance(target, IRLabel)
            assembly.append(PUSHLABEL(_as_asm_symbol(target)))
            assembly.append("JUMP")
        elif opcode == "djmp":
            assert isinstance(
                inst.operands[0], IRVariable
            ), f"Expected IRVariable, got {inst.operands[0]}"
            assembly.append("JUMP")
        elif opcode == "invoke":
            target = inst.operands[0]
            assert isinstance(
                target, IRLabel
            ), f"invoke target must be a label (is ${type(target)} ${target})"
            return_label = self.mklabel("return_label")
            assembly.extend(
                [PUSHLABEL(return_label), PUSHLABEL(_as_asm_symbol(target)), "JUMP", return_label]
            )
        elif opcode == "ret":
            assembly.append("JUMP")
        elif opcode == "return":
            assembly.append("RETURN")
        elif opcode == "phi":
            pass
        elif opcode == "sha3":
            assembly.append("SHA3")
        elif opcode == "assert":
            assembly.extend(["ISZERO", PUSHLABEL(Label("revert")), "JUMPI"])
        elif opcode == "assert_unreachable":
            end_symbol = self.mklabel("reachable")
            assembly.extend([PUSHLABEL(end_symbol), "JUMPI", "INVALID", end_symbol])
        elif opcode == "log":
            assembly.extend([f"LOG{log_topic_count}"])
        elif opcode == "nop":
            pass
        elif opcode == "iload":
            # iload offset -> MLOAD(offset)
            # In Venom codegen, immutables are at memory address 0 during constructor.
            # Stack already has offset on top.
            assembly.append("MLOAD")
        elif opcode == "istore":
            # istore offset, val -> MSTORE(offset, val)
            # After operand reordering, stack has offset below val.
            # MSTORE consumes offset from the top, so swap once first.
            assembly.extend(["SWAP1", "MSTORE"])
        elif opcode in PSEUDO_INSTRUCTION:  # pragma: nocover
            raise CompilerPanic(f"Bad instruction: {opcode}")
        elif opcode in TEST_INSTRUCTIONS:  # pragma: nocover
            raise CompilerPanic(f"Bad instruction: {opcode}")
        else:
            raise Exception(f"Unknown opcode: {opcode}")

        # Step 6: Emit instruction output operands (if any)
        if len(outputs) == 0:
            self.spiller.release_dead_spills(spilled, next_liveness)
            return apply_line_numbers(inst, assembly)

        # Skip popping dead outputs if we're in a halting block (return/revert/stop)
        # and the instruction has a single output (popping a dead single output
        # is safe to elide because the halting terminator discards the entire
        # stack). For multi-output instructions the elision can leave a dead
        # value sandwiched between operands needed by later instructions,
        # breaking the spiller's reorder assumptions.
        if not skip_pops or len(outputs) > 1:
            dead_outputs = [out for out in outputs if out not in next_liveness]
            self.popmany(assembly, dead_outputs, stack)

        live_outputs = [out for out in outputs if out in next_liveness]
        if len(live_outputs) == 0:
            self.spiller.release_dead_spills(spilled, next_liveness)
            return apply_line_numbers(inst, assembly)

        # Heuristic scheduling based on the next expected live var
        # Use the top-most surviving output to schedule
        self._optimistic_swap(assembly, inst, next_liveness, stack)

        self.spiller.release_dead_spills(spilled, next_liveness)

        return apply_line_numbers(inst, assembly)

    def _emit_bump(self, assembly: list[AssemblyInstruction]) -> None:
        # `bump a, b` is pure arithmetic: output (a, a + b).
        # Input stack:  [..., a, b]           (b on TOS)
        # Output stack: [..., a_out, sum]     (sum on TOS, a_out below)
        #
        # where a_out == a and sum == a + b. Order matches Venom's
        # multi-output convention: outputs[0] lands deepest, outputs[-1]
        # on TOS.
        assembly.append("DUP2")
        # stack: [..., a, b, a]
        assembly.append("ADD")
        # stack: [..., a, a+b]  == [..., a_out, sum]

    def _optimistic_swap(self, assembly, inst, next_liveness, stack):
        # heuristic: peek at next_liveness to find the next scheduled
        # item, and optimistically swap with it
        if DEBUG_SHOW_COST:
            stack0 = stack.copy()

        next_index = inst.parent.instructions.index(inst)
        next_inst = inst.parent.instructions[next_index + 1]

        if next_inst.is_bb_terminator:
            return
        # if there are no live vars at the next point, nothing to schedule
        if len(next_liveness) == 0:
            return

        next_scheduled = next_liveness.last()
        cost = 0
        # Use last output (top-of-stack) when available, else the single output
        inst_outputs = inst.get_outputs()
        if len(inst_outputs) > 0:
            current_top_out = inst_outputs[-1]
            if not self.dfg.are_equivalent(current_top_out, next_scheduled):
                depth = stack.get_depth(next_scheduled)
                if depth is not StackModel.NOT_IN_STACK:
                    cost = self.spiller.swap(assembly, stack, depth)

        if DEBUG_SHOW_COST and cost != 0:
            print("ENTER", inst, file=sys.stderr)
            print("  HAVE", stack0, file=sys.stderr)
            print("  NEXT LIVENESS", next_liveness, file=sys.stderr)
            print("  NEW_STACK", stack, file=sys.stderr)

    def pop(self, assembly, stack, num=1):
        stack.pop(num)
        assembly.extend(["POP"] * num)

    def swap_op(self, assembly, stack, op):
        depth = stack.get_depth(op)
        assert depth is not StackModel.NOT_IN_STACK, f"Cannot swap non-existent operand {op}"
        return self.spiller.swap(assembly, stack, depth)

    def dup_op(self, assembly, stack, op):
        depth = stack.get_depth(op)
        assert depth is not StackModel.NOT_IN_STACK, f"Cannot dup non-existent operand {op}"
        self.spiller.dup(assembly, stack, depth)
