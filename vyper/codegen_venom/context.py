"""
Code generation context and state management.

VenomCodegenContext tracks:
- Current function/module being compiled
- Variable locations (memory offsets, storage slots)
- Memory allocation (free pointer, allocations)
- VenomBuilder instance for IR emission
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Callable, ClassVar, Optional, Sequence

from vyper.codegen_shared.layout import has_length_word, punnable
from vyper.codegen_venom.buffer import Buffer, Ptr
from vyper.codegen_venom.bytestring_literal import LiteralPool, chain_instructions
from vyper.codegen_venom.constants import POINTER_CELL_CAPACITY_OFFSET
from vyper.codegen_venom.layout import unbounded_member_cells
from vyper.codegen_venom.value import VyperValue
from vyper.compiler.settings import _opt_codesize, _opt_lowering_only_ir
from vyper.evm.opcodes import version_check
from vyper.exceptions import CompilerPanic, MemoryAllocationException, StateAccessViolation
from vyper.semantics.data_locations import DataLocation
from vyper.semantics.types import (
    TupleT,
    VyperType,
    _BytestringT,
    is_bounded_length,
    is_pointer_cell_struct_type,
    is_supported_unbounded_tuple_type,
    is_unbounded_bytestring_type,
    is_unbounded_dynarray_type,
    is_unbounded_sequence_type,
    type_contains_unbounded_sequence,
)
from vyper.semantics.types.function import ContractFunctionT, StateMutability
from vyper.semantics.types.module import ModuleT
from vyper.semantics.types.subscriptable import DArrayT, SArrayT
from vyper.semantics.types.user import StructT
from vyper.semantics.types.utils import member_slot_size
from vyper.utils import IDENTITY_PRECOMPILE, POINTER_CELL_SIZE
from vyper.venom.basicblock import IRLabel, IRLiteral, IROperand, IRVariable
from vyper.venom.builder import VenomBuilder


class Constancy(Enum):
    Mutable = 0
    Constant = 1


def same_memory_layout(src_typ: VyperType, dst_typ: VyperType) -> bool:
    """Return True if `dst_typ.memory_bytes_required` bytes copied from memory
    laid out as `src_typ` form a valid `dst_typ` value.

    `punnable` accepts a wider top-level DynArray capacity or bytestring
    bound in `dst_typ` (the data present has the same layout), but a flat
    copy of the destination size would then read past the source.

    Not `src_typ != dst_typ`: `TupleT` compares by its never-populated
    `members` dict, so any two tuple types are equal.
    """
    if not punnable(src_typ, dst_typ):
        return False
    return src_typ.memory_bytes_required == dst_typ.memory_bytes_required


def reuses_memory_layout(src_typ: VyperType, dst_typ: VyperType) -> bool:
    """Return True if a `src_typ` value in memory can be used as `dst_typ`
    without a copy.

    A bounded `dst_typ` value can be copied flat with its size, so it needs
    the same layout and size (`same_memory_layout`). An unbounded value is
    only read up to its runtime length, so `punnable` suffices.
    """
    if is_unbounded_sequence_type(dst_typ):
        return punnable(src_typ, dst_typ)
    return same_memory_layout(src_typ, dst_typ)


@dataclass
class LocalVariable:
    """Tracks a variable during Venom codegen."""

    name: str
    value: VyperValue  # must be located in MEMORY
    mutable: bool = True
    scopes: set[int] = field(default_factory=set)
    is_pointer_cell: bool = False

    def __post_init__(self):
        if self.value.is_stack_value:  # pragma: nocover
            raise CompilerPanic("LocalVariable.value must be located")
        if self.value.location != DataLocation.MEMORY:  # pragma: nocover
            raise CompilerPanic("LocalVariable must be in MEMORY")


@dataclass
class VenomCodegenContext:
    """Tracks state during direct Venom codegen."""

    module_ctx: ModuleT
    builder: VenomBuilder

    # Variable tracking (name -> LocalVariable)
    variables: dict[str, LocalVariable] = field(default_factory=dict)

    # Scope tracking
    _scopes: set[int] = field(default_factory=set)
    _scope_id: int = 0

    # Function context
    func_t: Optional[ContractFunctionT] = None
    constancy: Constancy = Constancy.Mutable
    is_ctor_context: bool = False

    # Loop targets (for break/continue)
    break_target: Optional[IRLabel] = None
    continue_target: Optional[IRLabel] = None

    # Return handling
    return_buffer: Optional[IRVariable] = None
    return_pc: Optional[IRVariable] = None  # For internal function returns
    # Exit block of `__init__` itself (not of internal functions inlined into
    # the deploy code, which return normally). Set only while lowering the
    # constructor body; `return` jumps here instead of halting.
    ctor_exit_label: Optional[IRLabel] = None

    # Loop variable tracking (prevents assignment to loop variables)
    forvars: dict[str, bool] = field(default_factory=dict)

    # Range expression context - set to True when evaluating range/iterator expressions
    in_range_expr: bool = False

    # set while lowering a revert reason or custom error arguments
    on_revert_path: bool = False

    # the literal data items of the code segment being lowered; None only
    # for the dispatcher contexts, which lower no expressions
    literal_pool: Optional[LiteralPool] = None

    # Immutables region alloca (for constructor context).
    # Reserves memory at position 0 for immutables staging;
    # used by deploy epilogue to copy staging area into bytecode.
    immutables_alloca: Optional[IRVariable] = None

    @staticmethod
    def is_dynamic_tuple_frame_type(typ: VyperType) -> bool:
        return (
            isinstance(typ, TupleT)
            and type_contains_unbounded_sequence(typ)
            and is_supported_unbounded_tuple_type(typ)
        )

    @staticmethod
    def dynamic_tuple_frame_size(typ: TupleT) -> int:
        """Return the Venom-only frame size for a tuple containing INF members."""
        return 32 * len(typ.member_types)

    def new_variable(self, name: str, typ: VyperType, mutable: bool = True) -> LocalVariable:
        """Allocate memory for a named variable, register it, return the variable."""
        buf = self.allocate_buffer(typ.memory_bytes_required, annotation=name)
        value = VyperValue.from_ptr(buf.base_ptr(), typ)
        var = LocalVariable(name=name, value=value, mutable=mutable, scopes=self._scopes.copy())
        self.variables[name] = var
        return var

    # Layout of the cell holding an unbounded (INF) value's payload pointer
    # and capacity. The size is shared with type sizing in vyper.utils; the
    # capacity offset is codegen-only.
    POINTER_CELL_SIZE = POINTER_CELL_SIZE
    POINTER_CELL_CAPACITY_OFFSET = POINTER_CELL_CAPACITY_OFFSET

    def new_pointer_cell_variable(
        self, name: str, typ: VyperType, mutable: bool = True
    ) -> LocalVariable:
        """Register a local whose stable memory cell stores its current payload
        pointer and capacity (see `store_pointer_cell`).
        """
        buf = self.allocate_buffer(self.POINTER_CELL_SIZE, annotation=f"{name}_ptr")
        value = VyperValue.from_ptr(buf.base_ptr(), typ)
        var = LocalVariable(
            name=name,
            value=value,
            mutable=mutable,
            scopes=self._scopes.copy(),
            is_pointer_cell=True,
        )
        self.variables[name] = var
        return var

    def register_dynamic_variable(
        self, name: str, typ: VyperType, ptr: IRVariable, mutable: bool = True
    ) -> None:
        """Register a local backed directly by runtime-sized memory."""
        value = self.dynamic_memory_value(ptr, typ, annotation=name)
        var = LocalVariable(name=name, value=value, mutable=mutable, scopes=self._scopes.copy())
        self.variables[name] = var

    def register_pointer_cell_variable(
        self, name: str, typ: VyperType, ptr: IRVariable, mutable: bool = True
    ) -> None:
        """Register an existing memory cell that stores the local's current payload
        pointer and capacity (see `store_pointer_cell`).
        """
        buf = Buffer(_ptr=ptr, size=self.POINTER_CELL_SIZE, annotation=f"{name}_ptr")
        value = VyperValue.from_ptr(buf.base_ptr(), typ)
        var = LocalVariable(
            name=name,
            value=value,
            mutable=mutable,
            scopes=self._scopes.copy(),
            is_pointer_cell=True,
        )
        self.variables[name] = var

    def store_pointer_cell(self, cell: IROperand, ptr: IROperand, capacity: IROperand) -> None:
        """Store a local's current memory pointer and capacity into its pointer cell.

        The 64-byte cell holds two words: the payload pointer at `cell` and
        the capacity at `cell + 32`. Capacity is the element count the owned
        payload has room for; 0 is a sentinel meaning "no owned spare room",
        which forces reallocation on the next append. For a struct member it
        also means the payload may not be owned at all: a struct copy shares
        the payload between the cells of both structs (see
        `zero_pointer_cell_capacities`), so a write through a member cell at
        capacity 0 copies the payload first
        (`materialize_owned_dynarray_cell`). A local's payload is never
        shared, so its element stores and pops stay in place at capacity 0.
        Every store except DynArray append and the materializing copy passes
        0 (Bytes[INF]/String[INF] cells keep it permanently 0 — bytestrings
        have no append).
        """
        assert isinstance(cell, IRVariable)
        self.builder.mstore(cell, ptr)
        capacity_slot = self.builder.add(cell, IRLiteral(self.POINTER_CELL_CAPACITY_OFFSET))
        self.builder.mstore(capacity_slot, capacity)

    def load_pointer_cell(self, cell: IROperand) -> tuple[IRVariable, IRVariable]:
        """Load `(ptr, capacity)` from a pointer cell; layout in `store_pointer_cell`."""
        assert isinstance(cell, IRVariable)
        ptr = self.builder.mload(cell)
        capacity_slot = self.builder.add(cell, IRLiteral(self.POINTER_CELL_CAPACITY_OFFSET))
        capacity = self.builder.mload(capacity_slot)
        assert isinstance(ptr, IRVariable)
        assert isinstance(capacity, IRVariable)
        return ptr, capacity

    def zero_pointer_cell_capacities(self, struct_ptr: IROperand, typ: StructT) -> None:
        """Mark every pointer cell of a struct as sharing its payload.

        A flat copy of the struct copies the cells, so both structs then
        reference the same payloads. With capacity 0 on both sides the next
        write through either cell reallocates instead of writing into the
        shared payload.
        """
        for offset, _ in unbounded_member_cells(typ):
            capacity_slot = self.builder.add(
                struct_ptr, IRLiteral(offset + self.POINTER_CELL_CAPACITY_OFFSET)
            )
            self.builder.mstore(capacity_slot, IRLiteral(0))

    def materialize_owned_dynarray_cell(self, cell: IRVariable, typ: DArrayT) -> IRVariable:
        """Return the payload pointer of a member cell that may be written in place.

        A cell with capacity 0 may share its payload with other cells (see
        `zero_pointer_cell_capacities`), so its payload is first copied into
        a fresh buffer with capacity equal to the length. From then on the
        cell is the only reference to that payload. Lowering the same member
        as an lvalue more than once within a statement (`b.xs[b.xs.pop()] =
        v`) relies on the copied cell having capacity = length: a second
        lowering must find the cell owned and reuse the payload.
        """
        b = self.builder
        ptr, capacity = self.load_pointer_cell(cell)

        copy_bb = b.create_block("cell_copy")
        owned_bb = b.create_block("cell_owned")
        b.jnz(capacity, owned_bb.label, copy_bb.label)

        b.append_block(copy_bb)
        b.set_block(copy_bb)
        length = b.mload(ptr)
        # the payload was allocated with a checked size, so recomputing it
        # cannot overflow
        size = self.unchecked_dynarray_runtime_size_from_length(length, typ)
        new_ptr = self.allocate_scratch(size)
        self.copy_memory_dynamic(new_ptr, ptr, size)
        self.store_pointer_cell(cell, new_ptr, length)
        b.jmp(owned_bb.label)

        b.append_block(owned_bb)
        b.set_block(owned_bb)
        payload = b.mload(cell)
        assert isinstance(payload, IRVariable)
        return payload

    def register_variable(
        self, name: str, typ: VyperType, ptr: IRVariable, mutable: bool = True
    ) -> None:
        """Register a variable with an existing pointer (no allocation).

        Used for internal function parameters where memory is already
        allocated by the caller.
        """
        # Create a dummy buffer for the existing pointer
        buf = Buffer(_ptr=ptr, size=typ.memory_bytes_required, annotation=name)
        value = VyperValue.from_ptr(buf.base_ptr(), typ)
        var = LocalVariable(name=name, value=value, mutable=mutable, scopes=self._scopes.copy())
        self.variables[name] = var

    def new_temporary_value(self, typ: VyperType, annotation: Optional[str] = None) -> VyperValue:
        """
        Allocate typed scratch memory.

        Returns VyperValue pointing to a new buffer. Not registered anywhere -
        caller holds the only reference. Use for temporary/intermediate values
        during code generation.
        """
        buf = self.allocate_buffer(typ.memory_bytes_required, annotation)
        return VyperValue.from_ptr(buf.base_ptr(), typ)

    def const_bytestring_value(
        self, data: bytes, typeclass: type[_BytestringT], annotation: Optional[str] = None
    ) -> VyperValue:
        """Allocate memory and write a constant Bytes/String value."""
        typ = typeclass(len(data))
        val = self.new_temporary_value(typ, annotation=annotation)
        assert isinstance(val.operand, IRVariable)

        if _opt_lowering_only_ir():
            # the lowering-only levels keep the chain, they are not meant
            # to optimize; `chain_instructions` is also what the pool's
            # rewrite emits, so the two chains cannot drift apart
            for inst in chain_instructions(self.builder.fn, val.operand, data):
                self.builder.current_block.insert_instruction(inst)
        else:
            # the data item is exact (the last word is zeroed first) at
            # codesize levels and in revert payloads, and padded to whole
            # words otherwise; either way memory ends up identical to the
            # mstore chain. a revert payload is built once on a failing
            # path, so size wins there, while other literals may be
            # rebuilt in loops.
            padded = not (_opt_codesize() or self.on_revert_path)
            assert self.literal_pool is not None
            self.literal_pool.use(
                self.builder, val.operand, data, padded=padded, revert_path=self.on_revert_path
            )

        # the length store goes last so that loads of the length stay
        # forwardable no matter how precisely LoadAnalysis models the copy
        self.ptr_store(val.ptr(), IRLiteral(len(data)))

        return val

    def dynamic_memory_value(
        self, ptr: IRVariable, typ: VyperType, annotation: Optional[str] = None
    ) -> VyperValue:
        """Wrap a runtime-sized memory pointer as a located Vyper value.

        The value is not owned (`VyperValue.owned`): other values may reference
        the same memory, so a pointer cell copies it before taking it (see
        `payload_for_cell`).
        """
        buf = Buffer(_ptr=ptr, size=None, annotation=annotation)
        return VyperValue.from_ptr(buf.base_ptr(), typ)

    def owned_memory_value(
        self, ptr: IRVariable, typ: VyperType, annotation: Optional[str] = None
    ) -> VyperValue:
        """Like `dynamic_memory_value`, for a scratch buffer the caller allocated
        and fills itself, which nothing else references (`VyperValue.owned`).
        """
        return replace(self.dynamic_memory_value(ptr, typ, annotation=annotation), owned=True)

    def dynamic_tuple_frame_value(
        self, ptr: IRVariable, typ: TupleT, annotation: Optional[str] = None
    ) -> VyperValue:
        """Wrap a Venom-only dynamic tuple return frame as a memory value.

        This is not ABI/memory tuple layout. Each 32-byte cell stores either a
        primitive word value or a pointer to a runtime-sized sequence member.
        """
        assert self.is_dynamic_tuple_frame_type(typ)
        buf = Buffer(_ptr=ptr, size=self.dynamic_tuple_frame_size(typ), annotation=annotation)
        return VyperValue.from_ptr(buf.base_ptr(), typ)

    def dynamic_tuple_frame_values(
        self, ptr: IRVariable, typ: TupleT, annotation: Optional[str] = None
    ) -> list[VyperValue]:
        """Read top-level members from a dynamic tuple return frame."""
        assert self.is_dynamic_tuple_frame_type(typ)

        ret: list[VyperValue] = []
        for i, member_t in enumerate(typ.member_types):
            cell = self.builder.add(ptr, IRLiteral(i * 32))
            cell_value = self.builder.mload(cell)
            if member_t._is_prim_word:
                ret.append(VyperValue.from_stack_op(cell_value, member_t))
            else:
                assert isinstance(cell_value, IRVariable)
                ret.append(
                    self.dynamic_memory_value(
                        cell_value, member_t, annotation=f"{annotation}.{i}" if annotation else None
                    )
                )

        return ret

    def dynamic_tuple_frame_from_outputs(
        self, outputs: Sequence[IROperand], typ: TupleT, annotation: Optional[str] = None
    ) -> VyperValue:
        """Materialize mixed ordinary/dynamic `dret` outputs into a tuple frame."""
        assert self.is_dynamic_tuple_frame_type(typ)

        member_types = tuple(typ.member_types)
        ordinary_count = sum(1 for member_t in member_types if member_t._is_prim_word)
        dynamic_count = len(member_types) - ordinary_count
        assert len(outputs) == ordinary_count + dynamic_count

        frame = self.allocate_scratch(IRLiteral(self.dynamic_tuple_frame_size(typ)))
        ordinary_i = 0
        dynamic_i = 0
        for i, member_t in enumerate(member_types):
            cell = self.builder.add(frame, IRLiteral(i * 32))
            if not member_t._is_prim_word:
                value = outputs[ordinary_count + dynamic_i]
                dynamic_i += 1
                if isinstance(member_t, _BytestringT) and not is_unbounded_bytestring_type(
                    member_t
                ):
                    # `dret` packs a bounded bytestring at its runtime size,
                    # but it is read at its type's size: copy it into a
                    # buffer of that size
                    assert isinstance(value, IRVariable)
                    buf = self.new_temporary_value(member_t, annotation=annotation)
                    assert isinstance(buf.operand, IRVariable)
                    # Empty members copy only the length word. Clear reused
                    # data so signed conversions of an empty value yield zero.
                    data_ptr = self.builder.add(buf.operand, IRLiteral(32))
                    self.builder.mstore(data_ptr, IRLiteral(0))
                    self.store_memory(value, buf.operand, member_t)
                    value = buf.operand
            else:
                value = outputs[ordinary_i]
                ordinary_i += 1
            self.builder.mstore(cell, value)

        return self.dynamic_tuple_frame_value(frame, typ, annotation=annotation)

    def dynamic_tuple_frame_from_value(
        self, vv: VyperValue, typ: TupleT, annotation: Optional[str] = None
    ) -> VyperValue:
        """Materialize a tuple value into the Venom dynamic tuple frame layout."""
        assert self.is_dynamic_tuple_frame_type(typ)

        if self.is_dynamic_tuple_frame_type(vv.typ):
            assert isinstance(vv.typ, TupleT)
            if self._frame_members_reusable(vv.typ, typ):
                return vv
            return self._dynamic_tuple_frame_from_frame(vv, typ, annotation=annotation)

        if not isinstance(vv.typ, TupleT):  # pragma: nocover
            raise CompilerPanic(f"expected tuple default value, got {vv.typ}")

        src = self.unwrap(vv)
        assert isinstance(src, IRVariable)
        frame = self.allocate_scratch(IRLiteral(self.dynamic_tuple_frame_size(typ)))

        src_offset = 0
        member_pairs = zip(vv.typ.member_types, typ.member_types)
        for i, (src_member_t, dst_member_t) in enumerate(member_pairs):
            cell = self.builder.add(frame, IRLiteral(i * 32))
            src_member = self.builder.add(src, IRLiteral(src_offset))
            assert isinstance(src_member, IRVariable)

            if dst_member_t._is_prim_word:
                value = self.load_memory(src_member, src_member_t)
            else:
                src_vv = self.dynamic_memory_value(
                    src_member, src_member_t, annotation=f"{annotation}.{i}" if annotation else None
                )
                if is_unbounded_sequence_type(dst_member_t):
                    member_vv = self.copy_sequence_to_scratch(
                        src_vv, dst_member_t, annotation=annotation
                    )
                else:
                    member_vv = self.materialize_value(src_vv, dst_member_t, annotation=annotation)
                value = self.unwrap(member_vv)

            self.builder.mstore(cell, value)
            src_offset += src_member_t.memory_bytes_required

        return self.dynamic_tuple_frame_value(frame, typ, annotation=annotation)

    @staticmethod
    def _frame_members_reusable(src_typ: TupleT, dst_typ: TupleT) -> bool:
        # frame cells hold a word or a pointer, so member sizes do not matter
        # for the frame itself, only each member's own buffer
        n = len(dst_typ.member_types)
        assert len(src_typ.member_types) == n
        return all(
            reuses_memory_layout(src_typ.member_types[i], dst_typ.member_types[i]) for i in range(n)
        )

    def _dynamic_tuple_frame_from_frame(
        self, vv: VyperValue, typ: TupleT, annotation: Optional[str] = None
    ) -> VyperValue:
        """Rebuild a frame of a narrower tuple type in the layout of `typ`.

        A member can be narrower than the corresponding member of `typ`
        (e.g. DynArray[Bytes[10], 5] vs DynArray[Bytes[512], 5]) and its
        data is read with the wider layout, so such members are copied.
        """
        assert isinstance(vv.typ, TupleT)
        assert isinstance(vv.operand, IRVariable)
        members = self.dynamic_tuple_frame_values(vv.operand, vv.typ, annotation=annotation)
        frame = self.allocate_scratch(IRLiteral(self.dynamic_tuple_frame_size(typ)))

        for i, dst_member_t in enumerate(typ.member_types):
            cell = self.builder.add(frame, IRLiteral(i * 32))
            member_vv = members[i]
            if dst_member_t._is_prim_word:
                value = member_vv.operand
            else:
                member_vv = self.ensure_memory_layout(
                    member_vv, dst_member_t, annotation=annotation
                )
                value = self.unwrap(member_vv)
            self.builder.mstore(cell, value)

        return self.dynamic_tuple_frame_value(frame, typ, annotation=annotation)

    def load_pointer_cell_value(self, var: LocalVariable) -> VyperValue:
        """Load the current payload pointer from a pointer-cell local.

        Only the pointer word is read; the cell also carries capacity
        (see `store_pointer_cell`).
        """
        ptr = self.ptr_load(var.value.ptr())
        assert isinstance(ptr, IRVariable)
        return self.dynamic_memory_value(ptr, var.value.typ, annotation=var.name)

    def lookup(self, name: str) -> LocalVariable:
        """Get a local registered in the current scope, as guaranteed by semantic analysis."""
        return self.variables[name]

    def unwrap(self, vv: VyperValue) -> IROperand:
        """Unwrap a VyperValue, loading from location if needed.

        - If already a value (location=None): return operand directly
        - If complex type (>32 bytes): return operand as pointer (or copy)
        - Otherwise: emit load instruction and return the loaded value
        """
        if vv.location is None:
            return vv.operand

        # Complex types (>32 bytes)
        if vv.typ is not None and not vv.typ._is_prim_word:
            if vv.location == DataLocation.IMMUTABLES:
                return self.load_immutable_to_memory(vv.operand, vv.typ)
            if vv.location == DataLocation.STORAGE:
                return self.load_storage_to_memory(vv.operand, vv.typ)
            if vv.location == DataLocation.TRANSIENT:
                return self.load_transient_to_memory(vv.operand, vv.typ)
            # MEMORY location: return pointer directly
            return vv.operand

        # Primitive word type: emit load based on location
        return self.load_word(vv.operand, vv.location)

    def store_vyper_value(self, vv: VyperValue, ptr: IRVariable, typ: VyperType) -> None:
        """Store a VyperValue into memory, preserving its source layout.

        This is `make_setter` for a destination given as a bare memory pointer.
        """
        self.store_memory(self.unwrap(vv), ptr, typ, src_typ=vv.typ)

    def ceil32(self, size: IROperand) -> IROperand:
        """Round `size` up to the next multiple of 32."""
        mask = self.builder.not_(IRLiteral(31))
        return self.builder.and_(self.builder.add(size, IRLiteral(31)), mask)

    def checked_add(self, left: IROperand, right: IROperand) -> IROperand:
        """Add two uint256 operands and assert the result did not wrap."""
        ret = self.builder.add(left, right)
        self.builder.assert_(self.builder.iszero(self.builder.lt(ret, left)))
        return ret

    def checked_mul(self, left: IROperand, right: IROperand) -> IROperand:
        """Multiply two uint256 operands and assert the result did not wrap."""
        ret = self.builder.mul(left, right)
        no_overflow = self.builder.or_(
            self.builder.iszero(right), self.builder.eq(self.builder.div(ret, right), left)
        )
        self.builder.assert_(no_overflow)
        return ret

    def add_size(
        self, left: IROperand, right: IROperand, left_unbounded: bool, right_unbounded: bool
    ) -> tuple[IROperand, bool]:
        """Add sizes and return whether the sum depends on an unbounded value.

        Once either operand is unbounded, this and subsequent additions need
        overflow checks. Bounded operands retain the plain-add path.
        """
        if left_unbounded or right_unbounded:
            return self.checked_add(left, right), True

        return self.builder.add(left, right), False

    def bytestring_runtime_size_from_length(self, length: IROperand) -> IROperand:
        """Return runtime memory size for a bytestring with `length` bytes."""
        padded_length = self.ceil32(length)
        no_padding_overflow = self.builder.iszero(self.builder.lt(padded_length, length))
        self.builder.assert_(no_padding_overflow)
        return self.checked_add(padded_length, IRLiteral(32))

    def unchecked_bytestring_runtime_size_from_length(self, length: IROperand) -> IROperand:
        """Return 32 + ceil32(length) when type caps already prove no overflow."""
        return self.builder.add(self.ceil32(length), IRLiteral(32))

    def assert_abi_bytes_payload_in_bounds(
        self, src: IROperand, length: IROperand, hi: IROperand, data_start: IROperand | None = None
    ) -> None:
        """Assert ABI bytes payload `[src + 32, src + 32 + length)` is in bounds."""
        b = self.builder
        if data_start is None:
            data_start = self.assert_abi_length_word_in_bounds(src, hi)

        data_end = b.add(data_start, length)
        no_end_overflow = b.iszero(b.lt(data_end, data_start))
        in_bounds = b.iszero(b.gt(data_end, hi))
        b.assert_(b.and_(no_end_overflow, in_bounds))

    def assert_abi_head_word_in_bounds(self, src: IROperand, hi: IROperand) -> IROperand:
        """Assert ABI dynamic child head word `[src, src + 32)` is in bounds."""
        b = self.builder
        data_start = b.add(src, IRLiteral(32))
        no_start_overflow = b.iszero(b.lt(data_start, src))
        has_head_word = b.iszero(b.gt(data_start, hi))
        b.assert_(b.and_(no_start_overflow, has_head_word))
        return data_start

    def assert_abi_length_word_in_bounds(self, src: IROperand, hi: IROperand) -> IROperand:
        """Assert ABI sequence length word `[src, src + 32)` is in bounds."""
        return self.assert_abi_head_word_in_bounds(src, hi)

    def assert_abi_dynarray_payload_in_bounds(
        self,
        src: IROperand,
        count: IROperand,
        elem_static_size: int,
        hi: IROperand,
        data_start: IROperand | None = None,
    ) -> None:
        """Assert ABI DynArray payload fits in `[src, hi]` before runtime allocation."""
        b = self.builder
        if data_start is None:
            data_start = self.assert_abi_length_word_in_bounds(src, hi)

        available_payload = b.sub(hi, data_start)
        max_count = b.div(available_payload, IRLiteral(elem_static_size))
        b.assert_(b.iszero(b.gt(count, max_count)))

    def bytestring_runtime_size(self, ptr: IRVariable) -> IROperand:
        """Return runtime memory size for a bytestring: 32 + ceil32(length)."""
        length = self.builder.mload(ptr)
        return self.bytestring_runtime_size_from_length(length)

    def unchecked_bytestring_runtime_size(self, ptr: IRVariable) -> IROperand:
        """Return runtime memory size for a bounded bytestring."""
        length = self.builder.mload(ptr)
        return self.unchecked_bytestring_runtime_size_from_length(length)

    @staticmethod
    def dynarray_elem_stride(typ: DArrayT) -> int:
        """Return the bytes one element occupies inline in a DynArray's memory.

        An unbounded element is a pointer cell (`member_slot_size`), so the
        stride is a compile-time constant for every element type.
        """
        return member_slot_size(typ.value_type)

    def array_elem_size_in(self, typ: SArrayT | DArrayT, location: DataLocation) -> int:
        """Return the size one element occupies inline in an array in
        `location`: slots in storage and transient storage, bytes elsewhere.
        """
        if is_unbounded_sequence_type(typ.value_type):
            # only a DynArray in memory holds unbounded elements
            assert isinstance(typ, DArrayT) and location == DataLocation.MEMORY
            return self.dynarray_elem_stride(typ)
        return typ.value_type.get_size_in(location)

    def dynarray_runtime_size_from_length(self, length: IROperand, typ: DArrayT) -> IROperand:
        """Return runtime memory size for a DynArray with `length` elements."""
        elem_size = self.dynarray_elem_stride(typ)
        data_size = self.checked_mul(length, IRLiteral(elem_size))
        return self.checked_add(IRLiteral(32), data_size)

    def unchecked_dynarray_runtime_size_from_length(
        self, length: IROperand, typ: DArrayT
    ) -> IROperand:
        """Return 32 + len * elem_size when type caps already prove no overflow."""
        elem_size = self.dynarray_elem_stride(typ)
        data_size = self.builder.mul(length, IRLiteral(elem_size))
        return self.builder.add(IRLiteral(32), data_size)

    def dynarray_runtime_size(self, ptr: IRVariable, typ: DArrayT) -> IROperand:
        """Return runtime memory size for a DynArray: 32 + len * elem_size."""
        length = self.builder.mload(ptr)
        return self.dynarray_runtime_size_from_length(length, typ)

    def unchecked_dynarray_runtime_size(self, ptr: IRVariable, typ: DArrayT) -> IROperand:
        """Return runtime memory size for a bounded-source DynArray."""
        length = self.builder.mload(ptr)
        return self.unchecked_dynarray_runtime_size_from_length(length, typ)

    def dynarray_runtime_abi_size(self, ptr: IRVariable, typ: DArrayT) -> IROperand:
        """Return a runtime bound on the ABI-encoded size of an unbounded DynArray.

        The result is exact for ABI-static elements. For ABI-dynamic elements
        (e.g. `DynArray[Bytes[512], INF]`) every element is charged its full
        head + tail bound, so the result is an upper bound on the encoded size,
        not the encoded length. Callers may use it only to size buffers and
        must take the real length from the encoder's return value.
        """
        assert not type_contains_unbounded_sequence(typ.value_type)
        length = self.builder.mload(ptr)
        elem_abi_t = typ.value_type.abi_type
        # the elements are bounded, so the per-element bound is a compile-time
        # constant; an array of INF-bearing elements is sized element by
        # element instead (`abi_encoder._runtime_abi_size_for_dynarray`)
        elem_bound = elem_abi_t.embedded_static_size() + elem_abi_t.embedded_dynamic_size_bound()
        data_size = self.checked_mul(length, IRLiteral(elem_bound))
        return self.checked_add(IRLiteral(32), data_size)

    def sequence_runtime_size(self, ptr: IRVariable, typ: VyperType) -> IROperand:
        """Return runtime memory size for an unbounded sequence."""
        if is_unbounded_bytestring_type(typ):
            return self.bytestring_runtime_size(ptr)
        if isinstance(typ, DArrayT) and is_unbounded_dynarray_type(typ):
            return self.dynarray_runtime_size(ptr, typ)
        raise CompilerPanic(f"expected unbounded sequence type, got {typ}")  # pragma: nocover

    def zero_bytestring_padding(self, ptr: IRVariable, length: IROperand) -> None:
        """Zero the last data word so bytestring padding is clean after a byte copy."""
        last_word = self.builder.add(ptr, self.ceil32(length))
        self.builder.mstore(last_word, IRLiteral(0))

    def materialize_code_bytes(
        self,
        offset: IROperand,
        length: IROperand,
        typ: VyperType,
        *,
        address: Optional[IROperand] = None,
        annotation: Optional[str] = None,
    ) -> VyperValue:
        """Copy code bytes into a runtime-sized bytestring memory value."""
        # CODE/extcodecopy lengths are either self-code/blueprint code size or
        # bounded by contract code size; unlike caller-controlled INF calldata,
        # these cannot overflow the 32 + ceil32(length) size calculation.
        size = self.unchecked_bytestring_runtime_size_from_length(length)
        ptr = self.allocate_scratch(size)
        self.builder.mstore(ptr, length)
        self.zero_bytestring_padding(ptr, length)
        data_ptr = self.builder.add(ptr, IRLiteral(32))
        if address is None:
            self.builder.codecopy(data_ptr, offset, length)
        else:
            self.builder.extcodecopy(address, data_ptr, offset, length)
        return self.owned_memory_value(ptr, typ, annotation=annotation)

    def materialize_returndata_bytes(self, typ: VyperType) -> VyperValue:
        """Copy the whole returndata into a runtime-sized bytestring memory value."""
        length = self.builder.returndatasize()
        size = self.bytestring_runtime_size_from_length(length)
        ptr = self.allocate_scratch(size)
        self.builder.mstore(ptr, length)
        self.zero_bytestring_padding(ptr, length)
        data_ptr = self.builder.add(ptr, IRLiteral(32))
        self.builder.returndatacopy(data_ptr, IRLiteral(0), length)
        return self.owned_memory_value(ptr, typ)

    def materialize_bytes_from_location(
        self,
        offset: IROperand,
        length: IROperand,
        typ: VyperType,
        location: DataLocation,
        annotation: Optional[str] = None,
    ) -> VyperValue:
        """Copy byte-addressed data into a runtime-sized bytestring memory value."""
        size = self.bytestring_runtime_size_from_length(length)
        ptr = self.allocate_scratch(size)
        self.builder.mstore(ptr, length)
        self.zero_bytestring_padding(ptr, length)
        data_ptr = self.builder.add(ptr, IRLiteral(32))
        self.builder.copy_to_memory(data_ptr, offset, length, location)
        return self.owned_memory_value(ptr, typ, annotation=annotation)

    def payload_for_cell(
        self, vv: VyperValue, typ: VyperType, annotation: Optional[str] = None
    ) -> IRVariable:
        """Return a payload for `vv` that a pointer cell may own.

        An owned value (`VyperValue.owned`) of the cell's type is taken as is.
        Anything else -- a variable, an element, a literal, a value of another
        layout, a result which may be its argument (`convert`) -- is copied,
        so that the cell never shares memory which may be written in place
        later. Taking is sound because an owned value reaches at most one
        such consumer: each expression is lowered once, and the assignment
        consuming it does so once.
        """
        if vv.owned and vv.typ == typ:
            assert isinstance(vv.operand, IRVariable)
            return vv.operand
        payload = self.copy_sequence_to_scratch(vv, typ, annotation=annotation)
        assert isinstance(payload.operand, IRVariable)
        return payload.operand

    def bind_cell(
        self, cell: IROperand, vv: VyperValue, typ: VyperType, annotation: Optional[str] = None
    ) -> None:
        """Point the pointer cell `cell` at a payload holding `vv` (see
        `payload_for_cell`).

        The capacity is 0 because the payload is sized for its current
        length, with no spare room: the next append through the cell
        reallocates, and a write through a struct member cell copies the
        payload first (see `store_pointer_cell`).
        """
        payload = self.payload_for_cell(vv, typ, annotation=annotation)
        self.store_pointer_cell(cell, payload, IRLiteral(0))

    def copy_sequence_to_scratch(
        self, vv: VyperValue, typ: VyperType, annotation: Optional[str] = None
    ) -> VyperValue:
        """Copy an unbounded sequence value into exact-sized runtime scratch memory."""
        src = self.unwrap(vv)
        assert isinstance(src, IRVariable)

        if is_unbounded_bytestring_type(typ):
            # INF source length is runtime-controlled, so keep overflow-checked
            # size arithmetic. Bounded source length is already capped by type.
            if is_unbounded_bytestring_type(vv.typ):
                size = self.bytestring_runtime_size(src)
            else:
                size = self.unchecked_bytestring_runtime_size(src)
        elif isinstance(typ, DArrayT) and is_unbounded_dynarray_type(typ):
            # Bounded source count is already capped by type; INF count needs
            # checked runtime size arithmetic.
            if isinstance(vv.typ, DArrayT) and is_bounded_length(vv.typ.length):
                size = self.unchecked_dynarray_runtime_size(src, typ)
            else:
                size = self.dynarray_runtime_size(src, typ)
            if self.unbounded_dynarray_element_layout_differs(typ, vv.typ):
                # Widened elements (e.g. DynArray[Bytes[10], 5] copied into
                # DynArray[Bytes[512], INF]) have a different memory stride,
                # so a byte copy would misplace them.
                assert isinstance(vv.typ, DArrayT)
                dst = self.allocate_scratch(size)
                self._copy_dynarray_memory_typed(dst, typ, src, vv.typ)
                return self.dynamic_memory_value(dst, typ, annotation=annotation)
        else:
            raise CompilerPanic(f"expected unbounded sequence type, got {typ}")  # pragma: nocover

        dst = self.allocate_scratch(size)
        self.copy_memory_dynamic(dst, src, size)
        return self.dynamic_memory_value(dst, typ, annotation=annotation)

    @staticmethod
    def unbounded_dynarray_element_layout_differs(dst_typ: VyperType, src_typ: VyperType) -> bool:
        """True when copying `src_typ` into the unbounded DynArray `dst_typ` must
        convert element layout. Conservatively true whenever the element types
        differ (matches `_copy_dynarray_memory_typed`'s fast-path predicate)."""
        return (
            isinstance(dst_typ, DArrayT)
            and is_unbounded_dynarray_type(dst_typ)
            and isinstance(src_typ, DArrayT)
            and src_typ.value_type != dst_typ.value_type
        )

    def materialize_value(
        self, vv: VyperValue, typ: Optional[VyperType] = None, annotation: Optional[str] = None
    ) -> VyperValue:
        """Copy a VyperValue into a fresh memory temporary."""
        if typ is None:
            typ = vv.typ

        ret = self.new_temporary_value(typ, annotation=annotation)
        assert isinstance(ret.operand, IRVariable)
        self.store_vyper_value(vv, ret.operand, typ)
        return ret

    def snapshot_live_array(self, vv: VyperValue, typ: VyperType) -> VyperValue:
        """Copy the live elements of a storage or transient array into
        runtime-sized scratch memory.

        A dynamic array is copied up to its current length rather than its
        declared capacity, which need not fit in memory. The storage and
        memory layouts agree word for word, so the copy is a valid memory
        value of `typ` for any in-bounds access.
        """
        assert isinstance(typ, (SArrayT, DArrayT))
        b = self.builder
        slot = vv.operand
        location = vv.location
        assert location in (DataLocation.STORAGE, DataLocation.TRANSIENT)
        elem_words = typ.value_type.storage_size_in_words

        word_count: IROperand
        if isinstance(typ, DArrayT):
            # cannot overflow, the length is capped by the declared capacity
            length = self.load_word(slot, location)
            word_count = b.add(b.mul(length, IRLiteral(elem_words)), IRLiteral(1))
        else:
            word_count = IRLiteral(typ.count * elem_words)

        dst = self.allocate_scratch(b.mul(word_count, IRLiteral(32)))
        # Keep the element stride, but only load live data within each element.
        self._load_slots_to_memory(slot, dst, typ, location == DataLocation.TRANSIENT)
        return self.dynamic_memory_value(dst, typ)

    def ensure_memory_layout(
        self, vv: VyperValue, typ: VyperType, annotation: Optional[str] = None
    ) -> VyperValue:
        """Return `vv` laid out as `typ`, copying only when the layouts differ."""
        if reuses_memory_layout(vv.typ, typ):
            return vv

        if is_unbounded_sequence_type(typ):
            # an unbounded type has no bounded temporary; the scratch copy
            # already converts the element layout
            return self.copy_sequence_to_scratch(vv, typ, annotation=annotation)

        return self.materialize_value(vv, typ, annotation=annotation)

    def snapshot_value_for_delayed_use(
        self,
        vv: VyperValue,
        target_typ: Optional[VyperType] = None,
        annotation: Optional[str] = None,
        *,
        copy_composites: bool = False,
    ) -> VyperValue:
        """Freeze a value whose source must survive later expression evaluation.

        Delayed users such as calls and ABI encoders often lower all arguments
        before storing/encoding them. If a value is still a storage pointer or a
        memory pointer into mutable data, later arguments can change what is
        observed. This helper turns primitives into stack values immediately and
        copies composites when the delayed user needs owned memory.
        """
        if vv.typ._is_prim_word:
            return VyperValue.from_stack_op(self.unwrap(vv), vv.typ)

        if target_typ is None:
            target_typ = vv.typ

        target_is_unbounded = is_unbounded_sequence_type(target_typ)
        if target_is_unbounded or is_unbounded_sequence_type(vv.typ):
            copy_typ = target_typ if target_is_unbounded else vv.typ
            return self.copy_sequence_to_scratch(vv, copy_typ, annotation=annotation)

        if copy_composites:
            return self.materialize_value(vv, vv.typ, annotation=annotation)

        return vv

    def bytes_data_ptr(self, vv: VyperValue) -> IROperand:
        """Get pointer to bytestring data (skipping length word).

        Like legacy bytes_data_ptr: add_ofst(ptr, location.word_scale)
        """
        # None location treated as MEMORY (for in-memory bytestrings without explicit location)
        loc = vv.location
        assert loc is None or loc in (
            DataLocation.MEMORY,
            DataLocation.STORAGE,
            DataLocation.TRANSIENT,
        ), f"bytes_data_ptr expects MEMORY, STORAGE, or TRANSIENT, got {loc}"
        word_scale = 32 if loc is None or loc == DataLocation.MEMORY else 1
        return self._with_byte_offset(vv.operand, word_scale)

    def bytestring_length(self, vv: VyperValue) -> IROperand:
        """Get length of bytestring from its pointer.

        Like legacy get_bytearray_length: LOAD(ptr)
        None location treated as MEMORY (for in-memory bytestrings without explicit location).
        """
        loc = vv.location
        assert loc is None or loc in (
            DataLocation.MEMORY,
            DataLocation.STORAGE,
            DataLocation.TRANSIENT,
        ), f"bytestring_length expects MEMORY, STORAGE, or TRANSIENT, got {loc}"
        # None location treated as MEMORY
        if loc is None:
            assert isinstance(vv.operand, IRVariable)
            return self.builder.mload(vv.operand)
        return self.builder.load(vv.operand, loc)

    def load_word(self, addr: IROperand, location: DataLocation) -> IROperand:
        """Load a single word from addr at the given location.

        Handles IMMUTABLES via iload (ctor) or dload (runtime).
        CODE always uses dload (for constructor args in code section).
        """
        if location == DataLocation.IMMUTABLES:
            if self.is_ctor_context:
                assert self.immutables_alloca is not None
                addr = self.builder.add(addr, self.immutables_alloca)
                return self.builder.iload(addr)
            return self.builder.dload(addr)
        # NOTE: CODE falls through to builder.load (dload). If a future
        # code path needs ctor-aware CODE loads, add an explicit branch here.
        return self.builder.load(addr, location)

    def ensure_bytestring_in_memory(self, vv: VyperValue) -> VyperValue:
        """Return a bytestring value guaranteed to be in memory.

        Hashing and certain builtins require memory-backed bytestring data.
        STORAGE/TRANSIENT/IMMUTABLES values are copied into a temporary memory buffer
        sized by the value's own type (the annotated type of the expression
        it came from can be wider, e.g. a map key or comparison operand).
        """
        typ = vv.typ
        assert isinstance(typ, _BytestringT)
        if vv.location is DataLocation.STORAGE or vv.location is DataLocation.TRANSIENT:
            buf_val = self.new_temporary_value(typ)
            self.slot_to_memory(vv.operand, buf_val.operand, typ, vv.location)
            return buf_val

        if vv.location is DataLocation.IMMUTABLES:
            buf_val = self.new_temporary_value(typ)
            self.copy_to_memory(
                buf_val.operand, vv.operand, typ.memory_bytes_required, DataLocation.IMMUTABLES
            )
            return buf_val

        assert vv.location is None or vv.location is DataLocation.MEMORY
        return vv

    def is_constant(self) -> bool:
        """Check if in constant (view) context or range expression."""
        return self.constancy is Constancy.Constant or self.in_range_expr

    def check_is_not_constant(self, err: str, node) -> None:
        """Raise StateAccessViolation if in constant/view context."""
        if self.is_constant():
            raise StateAccessViolation(f"Cannot {err} from {self.pp_constancy()}", node)

    def pp_constancy(self) -> str:
        """Pretty-print the current constancy context."""
        if self.in_range_expr:
            return "a range expression"
        elif self.constancy == Constancy.Constant:
            return "a constant function"
        raise CompilerPanic(f"bad constancy: {self.constancy}")  # pragma: nocover

    # Context managers for scoped variable management
    @contextmanager
    def block_scope(self):
        """Scope for block-level variables."""
        scope_id = self._scope_id
        self._scope_id += 1
        self._scopes.add(scope_id)

        try:
            yield
        finally:
            # Remove variables scoped to this block
            to_remove = [name for name, var in self.variables.items() if scope_id in var.scopes]
            for name in to_remove:
                del self.variables[name]
            self._scopes.remove(scope_id)

    @contextmanager
    def loop_scope(self, break_bb: IRLabel, continue_bb: IRLabel):
        """Scope for loop with break/continue targets."""
        old_break, old_continue = self.break_target, self.continue_target
        self.break_target, self.continue_target = break_bb, continue_bb

        try:
            with self.block_scope():
                yield
        finally:
            self.break_target, self.continue_target = old_break, old_continue

    @contextmanager
    def range_scope(self):
        """Scope for range expression evaluation (treats context as constant)."""
        prev_value = self.in_range_expr
        self.in_range_expr = True
        try:
            yield
        finally:
            self.in_range_expr = prev_value

    @contextmanager
    def revert_scope(self):
        old_constancy, old_on_revert_path = self.constancy, self.on_revert_path
        self.constancy, self.on_revert_path = Constancy.Constant, True
        try:
            yield
        finally:
            self.constancy, self.on_revert_path = old_constancy, old_on_revert_path

    # === Nonreentrant Lock Support ===

    def emit_nonreentrant_lock(self, func_t: ContractFunctionT) -> None:
        """Emit nonreentrant lock acquire (at function entry)."""
        if not func_t.nonreentrant:
            return

        nkey = func_t.reentrancy_key_position.position

        if version_check(begin="cancun"):
            LOAD = self.builder.tload
            STORE = self.builder.tstore
            temp_value = 1
        else:
            LOAD = self.builder.sload
            STORE = self.builder.sstore
            temp_value = 2

        # Check not already locked
        current = LOAD(IRLiteral(nkey))
        not_locked = self.builder.iszero(self.builder.eq(current, IRLiteral(temp_value)))
        self.builder.assert_(not_locked)

        # Set lock (unless view function)
        if func_t.mutability != StateMutability.VIEW:
            STORE(IRLiteral(nkey), IRLiteral(temp_value))

    def emit_nonreentrant_unlock(self, func_t: ContractFunctionT) -> None:
        """Emit nonreentrant lock release (at function exit)."""
        if not func_t.nonreentrant:
            return

        if func_t.mutability == StateMutability.VIEW:
            return  # View functions don't modify lock

        nkey = func_t.reentrancy_key_position.position

        if version_check(begin="cancun"):
            final_value = 0
            self.builder.tstore(IRLiteral(nkey), IRLiteral(final_value))
        else:
            final_value = 3
            self.builder.sstore(IRLiteral(nkey), IRLiteral(final_value))

    # === Memory Operations ===

    def load_memory(self, ptr: IROperand, typ: VyperType) -> IROperand:
        """Load value from memory pointer.

        For primitive word types, returns the loaded value.
        For complex types (including single-word structs and arrays),
        returns the pointer itself since caller will work with the pointer.
        """
        if typ._is_prim_word:
            assert isinstance(ptr, IRVariable)
            return self.builder.mload(ptr)
        else:
            # Complex types: return pointer (caller handles copy if needed)
            return ptr

    def store_memory(
        self,
        val: IROperand,
        ptr: IRVariable,
        typ: VyperType,
        src_typ: Optional[VyperType] = None,
        *,
        stage: bool = False,
    ) -> None:
        """Store value to memory pointer.

        For primitive word types, stores the value directly via mstore.
        For complex types (structs, arrays), val is a source pointer and
        we copy from val to ptr.
        For bytestrings, copies actual length from source, not max size.
        Callers request staging when source and destination may overlap. A
        struct's ownership transition happens once, before either copy.

        Note: Single-word structs are NOT primitive word types - they are
        complex types that happen to fit in one word. The caller passes
        a pointer to struct data, not the struct value itself.
        """
        if src_typ is None:
            src_typ = typ

        if is_pointer_cell_struct_type(src_typ):
            assert isinstance(src_typ, StructT)
            assert src_typ == typ
            self.zero_pointer_cell_capacities(val, src_typ)

        if stage:
            assert not typ._is_prim_word
            temporary = self.new_temporary_value(src_typ)
            assert isinstance(temporary.operand, IRVariable)
            self.copy_memory(temporary.operand, val, src_typ.memory_bytes_required)
            val = temporary.operand

        if typ._is_prim_word:
            assert isinstance(ptr, IRVariable)
            self.builder.mstore(ptr, val)
        elif isinstance(typ, _BytestringT):
            # Bytestring: copy length word + ceil32(actual data), not max size.
            assert isinstance(val, IRVariable)
            if is_unbounded_bytestring_type(typ) or is_unbounded_bytestring_type(src_typ):
                copy_len = self.bytestring_runtime_size(val)
            else:
                copy_len = self.unchecked_bytestring_runtime_size(val)
            self.copy_memory_dynamic(ptr, val, copy_len, self.memory_size_bound(src_typ))
        elif not same_memory_layout(src_typ, typ):
            # Layout-aware copy for assignments between compatible but not
            # identical memory layouts (e.g. DynArray[Bytes[540]] -> DynArray[Bytes[704]]).
            self._store_memory_typed(dst=ptr, dst_typ=typ, src=val, src_typ=src_typ)
        else:
            # Complex type: val is a pointer, copy memory
            self.copy_memory(ptr, val, typ.memory_bytes_required)

    def _store_memory_typed(
        self, dst: IRVariable, dst_typ: VyperType, src: IROperand, src_typ: VyperType
    ) -> None:
        """Store memory value with potential source/destination type layout differences."""
        if dst_typ._is_prim_word:
            assert isinstance(dst, IRVariable)
            assert isinstance(src, IRVariable)
            self.builder.mstore(dst, self.builder.mload(src))
            return

        if isinstance(dst_typ, _BytestringT) and isinstance(src_typ, _BytestringT):
            # Bytes/string assignment is value-based: copy actual runtime length.
            self.store_memory(src, dst, dst_typ)
            return

        if isinstance(dst_typ, DArrayT) and isinstance(src_typ, DArrayT):
            self._copy_dynarray_memory_typed(dst, dst_typ, src, src_typ)
            return

        if isinstance(dst_typ, SArrayT) and isinstance(src_typ, SArrayT):
            assert src_typ.count == dst_typ.count
            self._copy_sarray_memory_typed(dst, dst_typ, src, src_typ)
            return

        if isinstance(dst_typ, TupleT) and isinstance(src_typ, TupleT):
            dst_ofst = 0
            src_ofst = 0
            for dst_member_t, src_member_t in zip(dst_typ.member_types, src_typ.member_types):
                dst_ptr = self._with_byte_offset(dst, dst_ofst)
                src_ptr = self._with_byte_offset(src, src_ofst)
                assert isinstance(dst_ptr, IRVariable)
                self._store_memory_typed(dst_ptr, dst_member_t, src_ptr, src_member_t)
                dst_ofst += dst_member_t.memory_bytes_required
                src_ofst += src_member_t.memory_bytes_required
            return

        if isinstance(dst_typ, StructT) and isinstance(src_typ, StructT):
            dst_ofst = 0
            src_ofst = 0
            for name, dst_member_t in dst_typ.member_types.items():
                src_member_t = src_typ.member_types[name]
                dst_ptr = self._with_byte_offset(dst, dst_ofst)
                src_ptr = self._with_byte_offset(src, src_ofst)
                assert isinstance(dst_ptr, IRVariable)
                self._store_memory_typed(dst_ptr, dst_member_t, src_ptr, src_member_t)
                dst_ofst += dst_member_t.memory_bytes_required
                src_ofst += src_member_t.memory_bytes_required
            return

        raise CompilerPanic(
            f"_store_memory_typed: unhandled types {src_typ} -> {dst_typ}"
        )  # pragma: nocover

    def _copy_sarray_memory_typed(
        self, dst: IRVariable, dst_typ: SArrayT, src: IROperand, src_typ: SArrayT
    ) -> None:
        """Copy SArray in memory when source and destination element layouts
        may differ.

        Mirrors the legacy codegen heuristic (_complex_make_setter):
        batch-copy when element layouts match and no dynamic-sized children;
        otherwise emit a runtime loop that copies element-by-element.
        """
        count = src_typ.count
        dst_elem_t = dst_typ.value_type
        src_elem_t = src_typ.value_type
        dst_elem_size = dst_elem_t.memory_bytes_required
        src_elem_size = src_elem_t.memory_bytes_required

        # Fast path: batch copy when element layouts match and there is no
        # dynamic-sized data (same heuristic as legacy _complex_make_setter).
        if dst_elem_size == src_elem_size and not dst_typ.abi_type.is_dynamic():
            self.copy_memory(dst, src, dst_typ.memory_bytes_required)
            return

        # Slow path: runtime loop, element-by-element copy.
        self._copy_elements_typed(dst, dst_elem_t, src, src_elem_t, IRLiteral(count))

    def _copy_dynarray_memory_typed(
        self, dst: IRVariable, dst_typ: DArrayT, src: IROperand, src_typ: DArrayT
    ) -> None:
        """Copy DynArray in memory when source and destination element layouts may differ."""
        b = self.builder
        assert isinstance(src, IRVariable)
        length = b.mload(src)
        if is_bounded_length(dst_typ.length):
            # defensive: runtime length must not exceed destination capacity
            b.assert_(b.iszero(b.gt(length, IRLiteral(dst_typ.length))))
        b.mstore(dst, length)

        dst_elem_t = dst_typ.value_type
        src_elem_t = src_typ.value_type
        dst_elem_size = self.dynarray_elem_stride(dst_typ)
        src_data = self._with_byte_offset(src, 32)
        dst_data = self._with_byte_offset(dst, 32)

        # Fast path when element layouts match: copy exactly `length` elements.
        if src_elem_t == dst_elem_t:
            data_size = b.mul(length, IRLiteral(dst_elem_size))
            assert isinstance(dst_data, IRVariable)
            self.copy_memory_dynamic(dst_data, src_data, data_size, self.data_size_bound(src_typ))
            return

        self._copy_elements_typed(dst_data, dst_elem_t, src_data, src_elem_t, length)

    def _copy_elements_typed(
        self,
        dst_data: IROperand,
        dst_elem_t: VyperType,
        src_data: IROperand,
        src_elem_t: VyperType,
        length: IROperand,
    ) -> None:
        """Copy `length` array elements one at a time, converting layouts."""
        b = self.builder
        dst_elem_size = member_slot_size(dst_elem_t)
        src_elem_size = member_slot_size(src_elem_t)

        def copy_element(counter: IRVariable) -> None:
            src_ofst = b.mul(counter, IRLiteral(src_elem_size))
            dst_ofst = b.mul(counter, IRLiteral(dst_elem_size))
            src_elem_ptr = b.add(src_data, src_ofst)
            dst_elem_ptr = b.add(dst_data, dst_ofst)
            if is_unbounded_sequence_type(dst_elem_t):
                # the destination element is a pointer cell: copy the source
                # element into an exact-sized payload of its own, whether it
                # is a widened inline element or the payload behind a cell of
                # a different element type
                assert isinstance(src_elem_ptr, IRVariable)
                if is_unbounded_sequence_type(src_elem_t):
                    src_elem_ptr = b.mload(src_elem_ptr)
                    assert isinstance(src_elem_ptr, IRVariable)
                    src_vv = self.dynamic_memory_value(src_elem_ptr, src_elem_t)
                else:
                    src_vv = VyperValue.from_ptr(
                        Buffer(_ptr=src_elem_ptr, size=src_elem_t.memory_bytes_required).base_ptr(),
                        src_elem_t,
                    )
                self.bind_cell(dst_elem_ptr, src_vv, dst_elem_t, annotation="element")
                return
            self._store_memory_typed(dst_elem_ptr, dst_elem_t, src_elem_ptr, src_elem_t)

        self.emit_counted_loop(length, copy_element, "typed_elem_copy")

    def emit_counted_loop(
        self, length: IROperand, body: Callable[[IRVariable], None], label: str
    ) -> None:
        """Emit `body(i)` for every i in [0, length).

        `label` prefixes the loop's block labels. The counter is a stack
        variable reassigned in whatever block `body` ends in; MakeSSA gives
        it the loop phi.
        """
        b = self.builder
        cond_block = b.create_block(f"{label}_cond")
        body_block = b.create_block(f"{label}_body")
        exit_block = b.create_block(f"{label}_exit")

        counter = b.assign(IRLiteral(0))
        b.jmp(cond_block.label)

        b.append_block(cond_block)
        b.set_block(cond_block)
        done = b.iszero(b.lt(counter, length))
        b.jnz(done, exit_block.label, body_block.label)

        b.append_block(body_block)
        b.set_block(body_block)
        body(counter)
        b.assign_to(b.add(counter, IRLiteral(1)), counter)
        b.jmp(cond_block.label)

        b.append_block(exit_block)
        b.set_block(exit_block)

    # Threshold for using identity precompile vs unrolling (pre-Cancun).
    # Identity precompile has ~25 bytes overhead, unrolling is ~15 bytes/word.
    # For 3+ words, identity precompile produces smaller bytecode.
    _IDENTITY_PRECOMPILE_THRESHOLD = 96  # 3 words

    def _with_byte_offset(self, base: IROperand, byte_offset: int) -> IROperand:
        """Add a compile-time byte offset to an operand, preserving literals."""
        if byte_offset == 0:
            return base
        if isinstance(base, IRLiteral):
            return IRLiteral(base.value + byte_offset)
        return self.builder.add(base, IRLiteral(byte_offset))

    def copy_memory(self, dst: IRVariable, src: IROperand, size: int) -> None:
        """Copy memory region from src to dst (static size known at compile time).

        Uses mcopy for Cancun+. Pre-Cancun uses identity precompile for large
        copies (>= 96 bytes) and word-by-word for small copies.
        """
        if size == 0:
            return

        # For Cancun+, use mcopy
        if version_check(begin="cancun"):
            self.builder.mcopy(dst, src, IRLiteral(size))
            return

        # Pre-Cancun: use identity precompile for large copies
        if size >= self._IDENTITY_PRECOMPILE_THRESHOLD:
            b = self.builder
            assert isinstance(src, IRVariable)
            success = b.staticcall(
                b.gas(), IRLiteral(IDENTITY_PRECOMPILE), src, IRLiteral(size), dst, IRLiteral(size)
            )
            b.assert_(success)
            return

        # Pre-Cancun: word-by-word copy for small copies
        for offset in range(0, size, 32):
            src_ptr = self._with_byte_offset(src, offset)
            dst_ptr = self._with_byte_offset(dst, offset)
            assert isinstance(src_ptr, IRVariable)
            val = self.builder.mload(src_ptr)
            assert isinstance(dst_ptr, IRVariable)
            self.builder.mstore(dst_ptr, val)

    @staticmethod
    def memory_size_bound(typ: VyperType) -> Optional[int]:
        """Frontend bound on a value's memory footprint; None for unbounded types."""
        if type_contains_unbounded_sequence(typ):
            return None
        return typ.memory_bytes_required

    @classmethod
    def data_size_bound(cls, typ: VyperType) -> Optional[int]:
        """`memory_size_bound` without the leading length word."""
        bound = cls.memory_size_bound(typ)
        return None if bound is None else bound - 32

    def copy_memory_dynamic(
        self, dst: IRVariable, src: IROperand, length: IROperand, max_length: Optional[int] = None
    ) -> None:
        """Copy memory region with dynamic length (known at runtime).

        `max_length` is the frontend-proven upper bound retained as IR
        metadata; None for runtime-sized (unbounded) copies, which have no
        static bound. Uses mcopy for Cancun+, otherwise identity precompile.
        """
        b = self.builder
        assert max_length is None or max_length >= 0

        # For Cancun+, use mcopy
        if version_check(begin="cancun"):
            b.mcopy(dst, src, length)
            b.get_last_inst("mcopy").memory_read_max_size = max_length
            return

        # Pre-Cancun: use identity precompile
        # staticcall(gas, IDENTITY_PRECOMPILE, src, length, dst, length)
        assert isinstance(src, IRVariable)
        success = b.staticcall(b.gas(), IRLiteral(IDENTITY_PRECOMPILE), src, length, dst, length)
        b.get_last_inst("staticcall").memory_read_max_size = max_length
        b.assert_(success)

    def copy_dynarray_elements_to_immutables(
        self, src: IROperand, dst_elem_base: IROperand, elem_typ: VyperType, length: IROperand
    ) -> None:
        """Copy DynArray elements from memory to the immutables buffer
        (constructor only). Immutables are byte-addressed like memory but
        written with `istore`, so the copy goes word by word.
        """
        b = self.builder

        def store_immutable_word(offset: IROperand, val: IROperand) -> None:
            self.store_word(offset, val, DataLocation.IMMUTABLES)

        words = b.mul(length, IRLiteral(elem_typ.memory_bytes_required // 32))
        self._word_copy_loop(
            src, dst_elem_base, words, b.mload, store_immutable_word, 32, 32, "m2i_dyn"
        )

    _ALLOCATION_LIMIT: ClassVar[int] = 2**64

    def allocate_buffer(self, size: int, annotation: Optional[str] = None) -> Buffer:
        """Allocate anonymous memory buffer. Use buf.base_ptr() to get a Ptr."""
        if size >= self._ALLOCATION_LIMIT:
            raise MemoryAllocationException(
                f"Tried to allocate {size} bytes! (limit is {self._ALLOCATION_LIMIT} (2**64) bytes)"
            )
        ptr = self.builder.alloca(size)
        return Buffer(_ptr=ptr, size=size, annotation=annotation)

    def allocate_scratch(self, size: "IROperand") -> "IRVariable":
        """Allocate a scoped, runtime-sized scratch buffer.

        Returns a pointer to `ceil32(size)` bytes of scratch space above all
        static allocations and spill slots.
        """
        return self.builder.dalloca(size)

    # === Storage Operations ===

    # Storage is word-addressed (word_scale=1): slot N is at slot N, not byte N*32.
    # This differs from memory which is byte-addressed (word_scale=32).

    def load_storage_to_memory(self, slot: IROperand, typ: VyperType) -> IROperand:
        """Load value from storage slot.

        For primitive types, returns sload result directly.
        For complex types (structs, etc.), allocates memory buffer and copies,
        even for single-word types (needed for ABI encoding and return handling).
        """
        if typ._is_prim_word:
            # Primitive types: return value directly
            return self.builder.sload(slot)
        else:
            # Complex types: always need memory buffer for struct/tuple handling
            val = self.new_temporary_value(typ)
            self.slot_to_memory(slot, val.operand, typ, DataLocation.STORAGE)
            return val.operand

    def store_storage(self, val: IROperand, slot: IROperand, typ: VyperType) -> None:
        """Store value to storage slot.

        For primitive types, direct sstore.
        For complex types, val is memory ptr - load value first or copy.
        """
        if typ._is_prim_word:
            # Primitive types: store value directly
            self.builder.sstore(slot, val)
        else:
            # val is memory pointer, copy to storage
            self._store_memory_to_slots(val, slot, typ, transient=False)

    def slot_to_memory(
        self, slot: IROperand, buf: IROperand, typ: VyperType, location: DataLocation
    ) -> None:
        """Load a value of type `typ` from slot-addressed location to memory.

        For slot-addressed locations (storage, transient) where slots
        increment by 1. Dynamic values copy only their live length rather
        than their capacity. For byte-addressed locations, use copy_to_memory.
        """
        if location == DataLocation.STORAGE:
            self._load_slots_to_memory(slot, buf, typ, transient=False)
        elif location == DataLocation.TRANSIENT:
            self._load_slots_to_memory(slot, buf, typ, transient=True)
        else:  # pragma: nocover
            raise CompilerPanic(f"slot_to_memory: unexpected location {location}")

    def copy_to_memory(
        self, dst: IROperand, src: IROperand, size: int, location: DataLocation
    ) -> None:
        """Copy size bytes from src at location into dst (memory).

        For byte-addressed locations (memory, code, immutables, calldata).
        Word-by-word using load_word, so IMMUTABLES is handled correctly
        in both constructor and runtime contexts.

        For slot-addressed locations (storage, transient), use slot_to_memory.
        """
        # TODO: refactor — DataLocation should have word_scale/word_addressable
        # properties (like AddrSpace does) instead of hardcoding this.
        _byte_addressed = (
            DataLocation.MEMORY,
            DataLocation.CODE,
            DataLocation.IMMUTABLES,
            DataLocation.CALLDATA,
        )
        assert (
            location in _byte_addressed
        ), f"copy_to_memory: expected byte-addressed location, got {location}"
        for i in range(0, size, 32):
            src_ptr = self._with_byte_offset(src, i)
            dst_ptr = self._with_byte_offset(dst, i)
            word = self.load_word(src_ptr, location)
            assert isinstance(dst_ptr, IRVariable)
            self.builder.mstore(dst_ptr, word)

    def _word_copy_loop(
        self,
        src_addr: IROperand,
        dst_addr: IROperand,
        word_count: int | IROperand,
        load_fn,
        store_fn,
        src_scale: int,
        dst_scale: int,
        prefix: str,
    ) -> None:
        """Emit a word-copy loop between two address spaces.

        Parameterized over load/store functions and addressing scales.
        Slot-addressed spaces (storage, transient) use scale=1.
        Byte-addressed spaces (memory) use scale=32.

        Used for storage↔memory and transient↔memory bulk copies.
        """
        b = self.builder

        cond_block = b.create_block(f"{prefix}_cond")
        body_block = b.create_block(f"{prefix}_body")
        exit_block = b.create_block(f"{prefix}_exit")

        counter = b.assign(IRLiteral(0))
        b.jmp(cond_block.label)

        b.append_block(cond_block)
        b.set_block(cond_block)
        if isinstance(word_count, int):
            word_count = IRLiteral(word_count)
        done = b.eq(counter, word_count)
        cond_finish = b.current_block

        b.append_block(body_block)
        b.set_block(body_block)

        if src_scale == 1:
            src_offset = b.add(src_addr, counter)
        else:
            src_offset = b.add(src_addr, b.mul(counter, IRLiteral(src_scale)))
        val = load_fn(src_offset)

        if dst_scale == 1:
            dst_offset = b.add(dst_addr, counter)
        else:
            dst_offset = b.add(dst_addr, b.mul(counter, IRLiteral(dst_scale)))
        store_fn(dst_offset, val)

        new_counter = b.add(counter, IRLiteral(1))
        b.assign_to(new_counter, counter)
        b.jmp(cond_block.label)

        cond_finish.append_instruction("jnz", done, exit_block.label, body_block.label)

        b.append_block(exit_block)
        b.set_block(exit_block)

    def _load_slots_to_memory(
        self, slot: IROperand, buf: IROperand, typ: VyperType, transient: bool
    ) -> None:
        """Copy a value of type `typ` from storage or transient storage to memory.

        Mirror `_store_memory_to_slots`: dynamic values copy their length and
        live payload only, at any nesting depth, while subtrees without dynamic
        data are copied whole.
        """
        b = self.builder
        if transient:
            load_word, prefix = b.tload, "t2m"
        else:
            load_word, prefix = b.sload, "s2m"

        if not typ.abi_type.is_dynamic():
            if typ.storage_size_in_words == 1:
                assert isinstance(buf, IRVariable)
                b.mstore(buf, load_word(slot))
            else:
                self._word_copy_loop(
                    slot, buf, typ.storage_size_in_words, load_word, b.mstore, 1, 32, prefix
                )
            return

        if isinstance(typ, _BytestringT):
            length = load_word(slot)
            assert isinstance(buf, IRVariable)
            b.mstore(buf, length)
            data_words = b.shr(IRLiteral(5), b.add(length, IRLiteral(31)))
            src_data = b.add(slot, IRLiteral(1))
            dst_data = b.add(buf, IRLiteral(32))
            self._word_copy_loop(src_data, dst_data, data_words, load_word, b.mstore, 1, 32, prefix)
            return

        if isinstance(typ, DArrayT):
            self._copy_dynarray_to_memory(slot, buf, typ, transient)
            return

        if isinstance(typ, SArrayT):
            self._copy_elements_to_memory(
                slot, buf, typ.value_type, IRLiteral(typ.count), transient
            )
            return

        assert isinstance(typ, (StructT, TupleT))
        mem_ofst = 0
        slot_ofst = 0
        for member_t in typ.tuple_members():
            member_slot = self._with_byte_offset(slot, slot_ofst)
            member_buf = self._with_byte_offset(buf, mem_ofst)
            self._load_slots_to_memory(member_slot, member_buf, member_t, transient)
            mem_ofst += member_t.memory_bytes_required
            slot_ofst += member_t.storage_size_in_words

    def _copy_dynarray_to_memory(
        self, slot: IROperand, buf: IROperand, typ: DArrayT, transient: bool
    ) -> None:
        """Copy DynArray from slots to memory, reading only length + actual elements."""
        b = self.builder
        if transient:
            load_word, prefix = b.tload, "t2m"
        else:
            load_word, prefix = b.sload, "s2m"

        length = load_word(slot)
        assert isinstance(buf, IRVariable)
        b.mstore(buf, length)

        # elements start after the length word, in storage and in memory
        src_data = b.add(slot, IRLiteral(1))
        dst_data = b.add(buf, IRLiteral(32))
        elem_typ = typ.value_type
        if not elem_typ.abi_type.is_dynamic():
            elem_words = elem_typ.storage_size_in_words
            word_count = b.mul(length, IRLiteral(elem_words))
            self._word_copy_loop(src_data, dst_data, word_count, load_word, b.mstore, 1, 32, prefix)
        else:
            self._copy_elements_to_memory(src_data, dst_data, elem_typ, length, transient)

    def _copy_elements_to_memory(
        self,
        slot: IROperand,
        buf: IROperand,
        elem_typ: VyperType,
        count: IROperand,
        transient: bool,
    ) -> None:
        """Copy `count` array elements of type `elem_typ` from the slots
        starting at `slot` to memory `buf`, each by `_load_slots_to_memory`."""
        b = self.builder
        elem_mem_size = elem_typ.memory_bytes_required
        elem_words = elem_typ.storage_size_in_words

        def copy_element(counter: IRVariable) -> None:
            src_slot = b.add(slot, b.mul(counter, IRLiteral(elem_words)))
            dst = b.add(buf, b.mul(counter, IRLiteral(elem_mem_size)))
            self._load_slots_to_memory(src_slot, dst, elem_typ, transient)

        self.emit_counted_loop(count, copy_element, "slots_to_mem")

    def _bytestring_word_count(self, src: IROperand) -> IROperand:
        """The words a bytestring at memory `src` occupies: its length word
        and the words holding its bytes, 1 + ceil(length / 32)."""
        assert isinstance(src, IRVariable)
        b = self.builder
        return b.shr(IRLiteral(5), b.add(b.mload(src), IRLiteral(63)))

    def store_empty(self, dst: Ptr, typ: VyperType) -> None:
        """Write empty(typ) to `dst` in place.

        A Bytestring or DynArray has only its length word zeroed, in any
        location, so its data keeps its contents. Any other type is walked
        by its storage layout and must be in storage or transient storage.
        """
        if has_length_word(typ):
            self.ptr_store(dst, IRLiteral(0))
            return

        assert dst.location in (DataLocation.STORAGE, DataLocation.TRANSIENT), dst.location
        if not typ.abi_type.is_dynamic():
            self._clear_slot_words(dst, typ.storage_size_in_words)
        elif isinstance(typ, SArrayT):
            stride = IRLiteral(typ.value_type.storage_size_in_words)

            def clear_element(i: IRVariable) -> None:
                elem = self.add_offset(dst, self.builder.mul(i, stride))
                self.store_empty(elem, typ.value_type)

            self.emit_counted_loop(IRLiteral(typ.count), clear_element, "clear_elements")
        else:
            assert isinstance(typ, (StructT, TupleT))
            offset = 0
            for member in typ.tuple_members():
                self.store_empty(self.add_offset(dst, offset), member)
                offset += member.storage_size_in_words

    # a loop of zero stores is smaller than unrolled ones from 6 words at a
    # fixed slot (2 bytes larger at 5 words, 2 bytes smaller at 6). at a
    # computed slot it is already smaller at 5; 6 is used for both
    _CLEAR_LOOP_MIN_WORDS = 6

    def _clear_slot_words(self, dst: Ptr, words: int) -> None:
        """Zero `words` consecutive slots starting at `dst`."""

        def clear_word(i: IROperand) -> None:
            self.ptr_store(self.add_offset(dst, i), IRLiteral(0))

        if words < self._CLEAR_LOOP_MIN_WORDS:
            for i in range(words):
                clear_word(IRLiteral(i))
        else:
            self.emit_counted_loop(IRLiteral(words), clear_word, "clear_words")

    def _store_memory_to_slots(
        self, src: IROperand, slot: IROperand, typ: VyperType, transient: bool
    ) -> None:
        """Copy a value of type `typ` at memory `src` to the slots starting
        at `slot` (storage, or transient storage if `transient`).

        Only the words that hold the value are written: a DynArray's length
        and its first `length` elements, and a bytestring's length word and
        the words holding its bytes, at any nesting depth. The slots past
        them keep their contents, as in legacy codegen, except that legacy
        codegen also copies the data word of an empty bytestring when the
        source type's maximum length is at most 32. Subtrees without
        dynamic data are copied whole.
        """
        b = self.builder
        if transient:
            store_word, prefix = b.tstore, "m2t"
        else:
            store_word, prefix = b.sstore, "m2s"

        # abi_type.is_dynamic(): does typ contain a DynArray or bytestring
        if not typ.abi_type.is_dynamic():
            if typ.storage_size_in_words == 1:
                assert isinstance(src, IRVariable)
                store_word(slot, b.mload(src))
            else:
                self._word_copy_loop(
                    src, slot, typ.storage_size_in_words, b.mload, store_word, 32, 1, prefix
                )
        elif isinstance(typ, _BytestringT):
            word_count = self._bytestring_word_count(src)
            self._word_copy_loop(src, slot, word_count, b.mload, store_word, 32, 1, prefix)
        elif isinstance(typ, DArrayT):
            self._copy_dynarray_to_storage(src, slot, typ, transient)
        elif isinstance(typ, SArrayT):
            self._copy_elements_to_slots(src, slot, typ.value_type, IRLiteral(typ.count), transient)
        else:
            assert isinstance(typ, (StructT, TupleT))
            mem_ofst = 0
            slot_ofst = 0
            for member_t in typ.tuple_members():
                member_src = self._with_byte_offset(src, mem_ofst)
                member_slot = self._with_byte_offset(slot, slot_ofst)
                self._store_memory_to_slots(member_src, member_slot, member_t, transient)
                mem_ofst += member_t.memory_bytes_required
                slot_ofst += member_t.storage_size_in_words

    # === Transient Storage (EIP-1153, Cancun+) ===

    def load_transient_to_memory(self, slot: IROperand, typ: VyperType) -> IROperand:
        """Load from transient storage (Cancun+).

        For primitive types, returns tload result directly.
        For complex types (structs, etc.), allocates memory buffer and copies,
        even for single-word types (needed for ABI encoding and return handling).
        """
        if typ._is_prim_word:
            # Primitive types: return value directly
            return self.builder.tload(slot)
        else:
            # Complex types: always need memory buffer for struct/tuple handling
            val = self.new_temporary_value(typ)
            self.slot_to_memory(slot, val.operand, typ, DataLocation.TRANSIENT)
            return val.operand

    def store_transient(self, val: IROperand, slot: IROperand, typ: VyperType) -> None:
        """Store to transient storage (Cancun+).

        For primitive types, direct tstore.
        For complex types, val is memory ptr - load value first or copy.
        """
        if typ._is_prim_word:
            # Primitive types: store value directly
            self.builder.tstore(slot, val)
        else:
            # val is memory pointer, copy to transient storage
            self._store_memory_to_slots(val, slot, typ, transient=True)

    # === Immutables ===

    # Immutables are stored in bytecode (CODE location), accessed via iload/istore.
    # They are byte-addressed (word_scale=32), like memory.

    def load_immutable_to_memory(self, offset: IROperand, typ: VyperType) -> IROperand:
        """Load immutable value into a memory buffer.

        Uses load_word which dispatches correctly for IMMUTABLES
        (iload in ctor, dload at runtime).

        For primitive word types, returns the loaded value directly.
        For complex types, allocates a memory buffer and returns the pointer.
        """
        if typ._is_prim_word:
            return self.load_word(offset, DataLocation.IMMUTABLES)

        val = self.new_temporary_value(typ)
        self.copy_to_memory(val.operand, offset, typ.memory_bytes_required, DataLocation.IMMUTABLES)
        return val.operand

    def store_immutable(self, val: IROperand, offset: IROperand, typ: VyperType) -> None:
        """Store immutable value (during constructor only).

        val is a memory ptr; copy word-by-word, also for one-word
        non-primitive types (e.g. uint256[1]).
        """
        size = typ.memory_bytes_required
        for i in range(0, size, 32):
            mem_ptr = self._with_byte_offset(val, i)
            assert isinstance(mem_ptr, IRVariable)
            word = self.builder.mload(mem_ptr)
            imm_offset = self._with_byte_offset(offset, i)
            self.store_word(imm_offset, word, DataLocation.IMMUTABLES)

    # === Ptr Operations ===

    def add_offset(self, p: Ptr, n: IROperand | int) -> Ptr:
        """Add an offset to a pointer. Preserves location and buf."""
        if isinstance(n, int):
            n = IRLiteral(n)
        new_operand = self.builder.add(p.operand, n)
        return Ptr(operand=new_operand, location=p.location, buf=p.buf)

    def ptr_load(self, src: Ptr) -> IROperand:
        """Load 32-byte value from pointer. Dispatches on location."""
        return self.load_word(src.operand, src.location)

    def ptr_store(self, dst: Ptr, val: IROperand) -> None:
        """Store 32-byte value to pointer. Dispatches on location."""
        return self.store_word(dst.operand, val, dst.location)

    def store_word(self, addr: IROperand, val: IROperand, location: DataLocation) -> None:
        """Store a single word to addr at the given location."""
        if location == DataLocation.IMMUTABLES:
            assert self.immutables_alloca is not None
            addr = self.builder.add(self.immutables_alloca, addr)
            self.builder.istore(addr, val)
        elif location == DataLocation.MEMORY:
            assert isinstance(addr, IRVariable)
            self.builder.mstore(addr, val)
        elif location == DataLocation.STORAGE:
            self.builder.sstore(addr, val)
        elif location == DataLocation.TRANSIENT:
            self.builder.tstore(addr, val)
        elif location == DataLocation.CODE:  # pragma: nocover
            raise CompilerPanic("cannot store to CODE")
        else:  # pragma: nocover
            raise CompilerPanic(f"cannot store to: {location}")

    def make_setter(self, dst_ptr: Ptr, typ: VyperType, src_vv: VyperValue) -> None:
        """Store `src_vv` into `dst_ptr` as `typ`.

        Like legacy make_setter, this does not stage the source: callers
        copy it to a temporary when it may alias `dst_ptr` (see
        `Stmt._assign_value`). `src_vv` is a stack value or located in
        memory, storage, transient storage or immutables.
        """
        if typ._is_prim_word:
            self.ptr_store(dst_ptr, self.unwrap(src_vv))
            return

        src_typ = src_vv.typ
        src = self.unwrap(src_vv)  # always a memory ptr for complex types

        if (
            not same_memory_layout(src_typ, typ)
            and dst_ptr.location is not DataLocation.MEMORY
            and not (isinstance(src_typ, _BytestringT) and isinstance(typ, _BytestringT))
        ):
            # Normalize source into destination layout before writing to
            # storage/transient/code locations that don't carry src_typ.
            normalized = self.new_temporary_value(typ)
            assert isinstance(normalized.operand, IRVariable)
            self.store_memory(src, normalized.operand, typ, src_typ=src_typ)
            src = normalized.operand
            src_typ = typ

        loc = dst_ptr.location
        is_slot_addressed = loc in (DataLocation.STORAGE, DataLocation.TRANSIENT)

        if is_slot_addressed:
            # store_storage / store_transient write only the live parts of
            # DynArrays and bytestrings, at any depth.
            store_fn = self.store_transient if loc is DataLocation.TRANSIENT else self.store_storage
            store_fn(src, dst_ptr.operand, typ)
        elif loc == DataLocation.IMMUTABLES:
            # Immutables in constructor.
            if isinstance(typ, _BytestringT):
                # as for storage, write only the length word and the words
                # holding the value
                def store_immutable_word(offset, val):
                    self.store_word(offset, val, DataLocation.IMMUTABLES)

                self._word_copy_loop(
                    src,
                    dst_ptr.operand,
                    self._bytestring_word_count(src),
                    self.builder.mload,
                    store_immutable_word,
                    32,
                    32,
                    "m2i",
                )
            elif typ.memory_bytes_required <= 32:
                assert isinstance(src, IRVariable)
                val = self.builder.mload(src)
                self.ptr_store(dst_ptr, val)
            else:
                self.store_immutable(src, dst_ptr.operand, typ)
        else:
            assert loc is DataLocation.MEMORY
            assert isinstance(dst_ptr.operand, IRVariable)
            # Memory destination: use layout-aware copy when types differ.
            self.store_memory(src, dst_ptr.operand, typ, src_typ=src_typ)

    def _copy_dynarray_to_storage(
        self, src: IROperand, dst_slot: IROperand, typ: DArrayT, transient: bool
    ) -> None:
        """Copy DynArray from memory to storage, writing only length + actual elements.

        This matches legacy codegen behavior (core.py:_dynarray_make_setter) which
        only copies the actual elements, not the full capacity. This is important
        for hevm symbolic equivalence - slots beyond length should not be modified.

        Args:
            src: Memory pointer to source DynArray
            dst_slot: Storage slot for destination
            typ: DynArray type
            transient: If True, use tstore instead of sstore
        """
        b = self.builder

        # Load length from source (at offset 0)
        assert isinstance(src, IRVariable)
        length = b.mload(src)

        # elements start after the length word, in memory and in storage
        self._copy_elements_to_slots(
            b.add(src, IRLiteral(32)),
            b.add(dst_slot, IRLiteral(1)),
            typ.value_type,
            length,
            transient,
        )

        # write length last (matches legacy behavior)
        if transient:
            b.tstore(dst_slot, length)
        else:
            b.sstore(dst_slot, length)

    def _copy_elements_to_slots(
        self,
        src: IROperand,
        dst_slot: IROperand,
        elem_typ: VyperType,
        count: IROperand,
        transient: bool,
    ) -> None:
        """Copy `count` array elements of type `elem_typ` from memory `src`
        to the slots starting at `dst_slot`, each by _store_memory_to_slots."""
        b = self.builder

        elem_mem_size = elem_typ.memory_bytes_required
        elem_words = elem_typ.storage_size_in_words

        def copy_element(counter: IRVariable) -> None:
            src_ptr = b.add(src, b.mul(counter, IRLiteral(elem_mem_size)))
            dst_slot_i = b.add(dst_slot, b.mul(counter, IRLiteral(elem_words)))
            self._store_memory_to_slots(src_ptr, dst_slot_i, elem_typ, transient)

        self.emit_counted_loop(count, copy_element, "dyn")
