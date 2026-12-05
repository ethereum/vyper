from vyper.exceptions import CompilerPanic
from vyper.utils import OrderedSet
from vyper.venom.analysis import CFGAnalysis, DFGAnalysis
from vyper.venom.basicblock import IRBasicBlock, IRLabel
from vyper.venom.passes.base_pass import IRPass


class SimplifyCFGPass(IRPass):
    visited: OrderedSet
    cfg: CFGAnalysis

    def _merge_blocks(self, a: IRBasicBlock, b: IRBasicBlock):
        a.instructions.pop()  # pop terminating instruction
        for inst in b.instructions:
            assert inst.opcode != "phi", f"Instruction should never be phi {b}"
            inst.parent = a
            a.instructions.append(inst)

        # Update CFG
        self.cfg._cfg_out[a] = self.cfg._cfg_out[b]

        for next_bb in self.cfg.cfg_out(a):
            self.cfg.remove_cfg_in(next_bb, b)
            self.cfg.add_cfg_in(next_bb, a)

            for inst in next_bb.instructions:
                # assume phi instructions are at beginning of bb
                if inst.opcode != "phi":
                    break
                inst.operands[inst.operands.index(b.label)] = a.label

        # Schedule label replacement for data segment references
        self._schedule_label_replacement(b.label, a.label)

        self.function.remove_basic_block(b)

    def _merge_jump(self, a: IRBasicBlock, b: IRBasicBlock) -> bool:
        next_bb = self.cfg.cfg_out(b).first()
        for inst in next_bb.instructions:
            if inst.opcode != "phi":
                break
            if b.label not in inst.operands or a.label not in inst.operands:
                continue
            b_idx = inst.operands.index(b.label)
            a_idx = inst.operands.index(a.label)
            if inst.operands[b_idx + 1] != inst.operands[a_idx + 1]:
                return False

        jump_inst = a.instructions[-1]
        assert b.label in jump_inst.operands, f"{b.label} {jump_inst.operands}"
        jump_inst.operands[jump_inst.operands.index(b.label)] = next_bb.label

        # Bypassing the jump can make both arms of a `jnz` converge on the same
        # block. Canonicalize to `jmp`, otherwise consumers which expect a `jnz`
        # to have two successors (e.g. BranchOptimizationPass) see only one.
        if jump_inst.opcode == "jnz" and jump_inst.operands[1] == jump_inst.operands[2]:
            jump_inst.opcode = "jmp"
            jump_inst.operands = [jump_inst.operands[1]]

        self._schedule_label_replacement(b.label, next_bb.label)

        # Update CFG
        self.cfg.remove_cfg_out(a, b)
        self.cfg.add_cfg_out(a, next_bb)
        self.cfg.remove_cfg_in(next_bb, b)
        self.cfg.add_cfg_in(next_bb, a)

        # Update phis in next_bb: b is no longer predecessor, a is
        for inst in next_bb.instructions:
            if inst.opcode != "phi":
                break
            assert b.label in inst.operands
            b_idx = inst.operands.index(b.label)
            if a.label in inst.operands:
                del inst.operands[b_idx : b_idx + 2]
            else:
                inst.operands[b_idx] = a.label

        self.function.remove_basic_block(b)
        return True

    def _collapse_chained_blocks_r(self, bb: IRBasicBlock):
        """
        DFS into the cfg and collapse blocks with a single predecessor to the predecessor
        """
        if len((out_bbs := self.cfg.cfg_out(bb))) == 1:
            next_bb = out_bbs.first()
            if len(self.cfg.cfg_in(next_bb)) == 1:
                self._merge_blocks(bb, next_bb)
                self._collapse_chained_blocks_r(bb)
                return
        elif len(out_bbs := self.cfg.cfg_out(bb)) == 2:
            for next_bb in list(out_bbs):
                if (
                    len(self.cfg.cfg_in(next_bb)) == 1
                    and len(self.cfg.cfg_out(next_bb)) == 1
                    and len(next_bb.instructions) == 1
                ):
                    if self._merge_jump(bb, next_bb):
                        self._collapse_chained_blocks_r(bb)
                        return

        if bb in self.visited:
            return
        self.visited.add(bb)

        # Recursive simplification can mutate this block's successors through a
        # loop back-edge. Iterate over snapshots, skip successors which were
        # merged away, and rescan so their replacements are still visited.
        processed: OrderedSet[IRBasicBlock] = OrderedSet()
        while True:
            unprocessed = [bb_out for bb_out in self.cfg.cfg_out(bb) if bb_out not in processed]
            if len(unprocessed) == 0:
                break

            for bb_out in unprocessed:
                processed.add(bb_out)
                if not self.function.has_basic_block(bb.label.name):
                    return
                if bb_out not in self.cfg.cfg_out(bb):
                    continue
                self._collapse_chained_blocks_r(bb_out)

    def _collapse_chained_blocks(self, entry: IRBasicBlock):
        """
        Collapse blocks with a single predecessor to their predecessor
        """
        self.visited = OrderedSet()
        self._collapse_chained_blocks_r(entry)

    def _schedule_label_replacement(self, original_label: IRLabel, replacement_label: IRLabel):
        assert original_label not in self.label_map
        self.label_map[original_label] = replacement_label

    def remove_unreachable_blocks(self) -> int:
        # Remove unreachable basic blocks
        removed = set()

        for bb in list(self.function.get_basic_blocks()):
            if not self.cfg.is_reachable(bb):
                self.function.remove_basic_block(bb)
                removed.add(bb)

        # Remove phi instructions that reference removed basic blocks
        for bb in self.function.get_basic_blocks():
            for in_bb in list(self.cfg.cfg_in(bb)):
                if in_bb not in removed:
                    continue

                self.cfg.remove_cfg_in(bb, in_bb)

            # TODO: only run this if cfg_in changed
            self.fix_phi_instructions(bb)

        return len(removed)

    def fix_phi_instructions(self, bb):
        cfg_in_labels = tuple(in_bb.label for in_bb in self.cfg.cfg_in(bb))

        needs_sort = False
        for inst in bb.instructions:
            if inst.opcode != "phi":
                # perf todo: break
                continue

            # note: make a copy of the iterator, since it can be
            # modified inside the loop
            labels = list(inst.get_label_operands())
            for label in labels:
                if label not in cfg_in_labels:
                    needs_sort = True
                    inst.remove_phi_operand(label)

            op_len = len(inst.operands)
            if op_len == 2:
                inst.opcode = "assign"
                inst.operands = [inst.operands[1]]
            elif op_len == 0:
                inst.make_nop()

        if needs_sort:
            bb.instructions.sort(key=lambda inst: inst.opcode != "phi")

    def run_pass(self):
        fn = self.function
        entry = fn.entry

        self.cfg = self.analyses_cache.request_analysis(CFGAnalysis)
        changes = self.remove_unreachable_blocks()
        if changes:
            self.cfg = self.analyses_cache.force_analysis(CFGAnalysis)

        for _ in range(fn.num_basic_blocks):  # essentially `while True`
            self.label_map = {}
            self._collapse_chained_blocks(entry)
            self._replace_all_labels(self.label_map)
            self.cfg = self.analyses_cache.force_analysis(CFGAnalysis)
            if self.remove_unreachable_blocks() == 0:
                break
        else:
            raise CompilerPanic("Too many iterations collapsing chained blocks")

        self.analyses_cache.invalidate_analysis(CFGAnalysis)
        self.analyses_cache.invalidate_analysis(DFGAnalysis)
