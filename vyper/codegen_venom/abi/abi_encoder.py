"""
ABI encoding/decoding for Venom IR.

Port of vyper/codegen_legacy/abi_encoder.py for direct AST-to-Venom codegen.

The ABI encoding follows the Ethereum ABI spec:
- Static types are encoded inline at fixed offsets
- Dynamic types (bytes, string, arrays) store an offset in the static section
  and the actual data in a dynamic tail section
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vyper.codegen_shared.abi_utils import abi_encoding_matches_vyper, is_tuple_like
from vyper.codegen_venom.layout import struct_member_offsets
from vyper.exceptions import CompilerPanic
from vyper.semantics.types import (
    DArrayT,
    SArrayT,
    StructT,
    TupleT,
    VyperType,
    _BytestringT,
    is_unbounded_bytestring_type,
    is_unbounded_sequence_type,
    type_contains_unbounded_sequence,
)
from vyper.semantics.types.shortcuts import UINT256_T
from vyper.venom.basicblock import IRLiteral, IROperand, IRVariable

if TYPE_CHECKING:
    from vyper.codegen_venom.context import VenomCodegenContext
    from vyper.codegen_venom.value import VyperValue


def runtime_abi_size_for_arg(ctx: VenomCodegenContext, arg_vv: VyperValue) -> IROperand:
    """Return a runtime upper bound on the ABI-encoded size of `arg_vv`.

    Bounded types are sized by their static bound; unbounded bytestrings and
    unbounded DynArrays with ABI-static elements are exact; unbounded DynArrays
    with ABI-dynamic elements are bounded per element (see
    `VenomCodegenContext.dynarray_runtime_abi_size`); structs with INF members
    and DynArrays of such structs are summed member by member and element by
    element. Use it only to size buffers; the encoded length is the encoder's
    return value.
    """
    typ = arg_vv.typ
    if isinstance(typ, _BytestringT):
        ptr = ctx.unwrap(arg_vv)
        assert isinstance(ptr, IRVariable)
        if is_unbounded_bytestring_type(typ):
            return ctx.bytestring_runtime_size(ptr)
        return ctx.unchecked_bytestring_runtime_size(ptr)
    if isinstance(typ, DArrayT) and type_contains_unbounded_sequence(typ):
        ptr = ctx.unwrap(arg_vv)
        assert isinstance(ptr, IRVariable)
        if not type_contains_unbounded_sequence(typ.value_type):
            return ctx.dynarray_runtime_abi_size(ptr, typ)
        return _runtime_abi_size_for_dynarray(ctx, ptr, typ)
    if isinstance(typ, StructT) and type_contains_unbounded_sequence(typ):
        return _runtime_abi_size_for_struct(ctx, arg_vv, typ)
    return IRLiteral(typ.abi_type.size_bound())


def _runtime_abi_size_for_struct(
    ctx: VenomCodegenContext, arg_vv: VyperValue, typ: StructT
) -> IROperand:
    """Return a runtime bound on the ABI-encoded size of a struct with INF members.

    `abi_type.size_bound()` multiplies by the element bound, which is INF
    here. The head is still a compile-time constant, so only the members that
    land in the tail have to be measured at runtime.
    """
    ptr = ctx.unwrap(arg_vv)
    assert isinstance(ptr, IRVariable)

    size: IROperand = IRLiteral(typ.abi_type.static_size())
    size_unbounded = False
    for i, (_key, member_t) in enumerate(typ.tuple_items()):
        if not member_t.abi_type.is_dynamic():
            continue
        member_ptr, _ = _get_element_ptr(ctx, ptr, IRLiteral(i), typ)
        assert isinstance(member_ptr, IRVariable)
        member_vv = ctx.dynamic_memory_value(member_ptr, member_t)
        size, size_unbounded = ctx.add_size(
            size,
            runtime_abi_size_for_arg(ctx, member_vv),
            size_unbounded,
            type_contains_unbounded_sequence(member_t),
        )
    return size


def _runtime_abi_size_for_dynarray(
    ctx: VenomCodegenContext, ptr: IRVariable, typ: DArrayT
) -> IROperand:
    """Return a runtime bound on the ABI-encoded size of a DynArray whose elements hold INF.

    The elements keep a compile-time stride (an INF member or element is a
    pointer cell) but no compile-time encoded size, so each one is sized in turn.
    """
    b = ctx.builder
    elem_t = typ.value_type
    elem_abi_t = elem_t.abi_type
    assert elem_abi_t.is_dynamic()

    length = b.mload(ptr)
    # the head: the length word and one offset word per element
    head = ctx.checked_mul(length, IRLiteral(elem_abi_t.embedded_static_size()))
    size = b.assign(ctx.checked_add(IRLiteral(32), head))
    data = b.add(ptr, IRLiteral(32))
    stride = ctx.dynarray_elem_stride(typ)

    def add_element_size(counter: IRVariable) -> None:
        elem_ptr = b.add(data, b.mul(counter, IRLiteral(stride)))
        if is_unbounded_sequence_type(elem_t):
            # the element is a pointer cell; size the payload it points at
            elem_ptr = b.mload(elem_ptr)
        assert isinstance(elem_ptr, IRVariable)
        elem_vv = ctx.dynamic_memory_value(elem_ptr, elem_t)
        b.assign_to(ctx.checked_add(size, runtime_abi_size_for_arg(ctx, elem_vv)), size)

    ctx.emit_counted_loop(length, add_element_size, "dyn_abi_size")
    return size


def runtime_abi_size_for_encode(
    ctx: VenomCodegenContext, arg_vals: list[VyperValue], encode_type: VyperType
) -> IROperand:
    """Return a runtime upper bound on the ABI-encoded size of `arg_vals` as `encode_type`.

    Same contract as `runtime_abi_size_for_arg`: allocation only, the
    encoded length is the encoder's return value.
    """
    if isinstance(encode_type, TupleT):
        size: IROperand = IRLiteral(encode_type.abi_type.static_size())
        size_unbounded = False
        for arg_vv in arg_vals:
            if arg_vv.typ.abi_type.is_dynamic():
                arg_unbounded = type_contains_unbounded_sequence(arg_vv.typ)
                size, size_unbounded = ctx.add_size(
                    size, runtime_abi_size_for_arg(ctx, arg_vv), size_unbounded, arg_unbounded
                )
        return size

    return runtime_abi_size_for_arg(ctx, arg_vals[0])


def _check_buffer_size(typ: VyperType, bufsz: int | None) -> None:
    """Check that `bufsz` bytes at the destination can hold an encoding of `typ`.

    `bufsz` is None for runtime-sized buffers, which have no static bound.
    """
    if bufsz is None:
        return

    if type_contains_unbounded_sequence(typ):
        raise CompilerPanic(f"static buffer provided to abi_encode for unbounded type {typ}")

    size_bound = typ.abi_type.size_bound()
    if bufsz < size_bound:
        raise CompilerPanic("buffer provided to abi_encode not large enough")

    if size_bound < typ.memory_bytes_required:
        raise CompilerPanic("Bad ABI size calc")


def abi_encode_value_to_buf(
    ctx: VenomCodegenContext,
    dst: IRVariable,
    arg_val: VyperValue,
    encode_type: VyperType,
    bufsz: int | None,
) -> IROperand:
    """
    Encode the single value `arg_val` to ABI format at dst. `encode_type` is
    the type of the argument; `arg_val` can have narrower bounds than it,
    which does not change the encoding.

    `bufsz` is the number of bytes available at dst (the allocation size
    minus any prefix before dst), or None for a runtime-sized buffer.
    """
    _check_buffer_size(encode_type, bufsz)

    if encode_type._is_prim_word:
        ctx.store_vyper_value(arg_val, dst, encode_type)
        return IRLiteral(encode_type.abi_type.static_size())

    src = ctx.unwrap(arg_val)
    assert isinstance(src, IRVariable)
    return _abi_encode_to_buf(ctx, dst, src, arg_val.typ)


def abi_encode_values_to_buf(
    ctx: VenomCodegenContext,
    dst: IRVariable,
    arg_vals: list[VyperValue],
    encode_type: TupleT,
    bufsz: int | None,
) -> IROperand:
    """
    Encode `arg_vals`, the members of the tuple `encode_type`, to ABI format
    at dst as a value of `encode_type`.

    `bufsz` is the number of bytes available at dst (the allocation size
    minus any prefix before dst), or None for a runtime-sized buffer.
    """
    b = ctx.builder

    assert isinstance(encode_type, TupleT)
    _check_buffer_size(encode_type, bufsz)

    dyn_ofst_val = ctx.new_temporary_value(UINT256_T)
    ctx.ptr_store(dyn_ofst_val.ptr(), IRLiteral(encode_type.abi_type.static_size()))
    dyn_ofst_unbounded = False

    static_ofst = 0
    for arg_vv in arg_vals:
        typ = arg_vv.typ
        static_loc = b.add(dst, IRLiteral(static_ofst))

        if typ.abi_type.is_dynamic():
            dyn_ofst = ctx.ptr_load(dyn_ofst_val.ptr())
            child_dst = b.add(dst, dyn_ofst)
            child_src = ctx.unwrap(arg_vv)
            assert isinstance(child_src, IRVariable)
            child_len = _abi_encode_to_buf(ctx, child_dst, child_src, typ)
            b.mstore(static_loc, dyn_ofst)
            arg_unbounded = type_contains_unbounded_sequence(typ)
            new_dyn_ofst, dyn_ofst_unbounded = ctx.add_size(
                dyn_ofst, child_len, dyn_ofst_unbounded, arg_unbounded
            )
            ctx.ptr_store(dyn_ofst_val.ptr(), new_dyn_ofst)
        else:
            ctx.store_vyper_value(arg_vv, static_loc, typ)

        static_ofst += typ.abi_type.embedded_static_size()

    return ctx.ptr_load(dyn_ofst_val.ptr())


def _is_complex_type(typ: VyperType) -> bool:
    """Check if type is tuple/struct/static array (needs element-by-element encoding)."""
    return is_tuple_like(typ) or isinstance(typ, SArrayT)


def _get_element_ptr(
    ctx: VenomCodegenContext, parent_ptr: IROperand, key: IRLiteral, parent_typ: VyperType
) -> tuple[IROperand, VyperType]:
    """
    Get pointer to element and its type.

    The key is an integer index for tuples, structs, and static arrays.
    Returns (element_ptr, element_type).
    """
    b = ctx.builder

    if is_tuple_like(parent_typ):
        # key is an integer index into tuple/struct
        # Calculate offset: sum of preceding element sizes
        idx = key.value

        # Dynamic tuples reach the encoder one member at a time; only a
        # struct has pointer cells in its inline memory layout.
        if isinstance(parent_typ, StructT):
            _, offset, elem_typ = struct_member_offsets(parent_typ)[idx]
        else:
            items = parent_typ.tuple_items()  # type: ignore[attr-defined]
            offset = 0
            for i, (_k, elem_typ) in enumerate(items):
                if i == idx:
                    break
                offset += elem_typ.memory_bytes_required
            else:  # pragma: nocover
                raise CompilerPanic(f"Tuple index {idx} out of range")

        elem_ptr: IROperand
        elem_ptr = b.add(parent_ptr, IRLiteral(offset))
        if isinstance(parent_typ, StructT) and is_unbounded_sequence_type(elem_typ):
            # what gets encoded is the payload the cell points at
            assert isinstance(elem_ptr, IRVariable)
            elem_ptr = b.mload(elem_ptr)
        return elem_ptr, elem_typ

    elif isinstance(parent_typ, SArrayT):
        # Static array: key is index, element size is fixed
        elem_typ = parent_typ.value_type
        elem_size = elem_typ.memory_bytes_required

        offset_val = key.value * elem_size
        sarray_elem_ptr = b.add(parent_ptr, IRLiteral(offset_val))
        return sarray_elem_ptr, elem_typ

    else:  # pragma: nocover
        raise CompilerPanic(f"Cannot get element ptr of type {parent_typ}")


def _pre_zero_pad(ctx: VenomCodegenContext, dst: IROperand, length: IROperand) -> None:
    """
    Pre-zero-pad: write 0 to the last word of the encoding, then the
    subsequent copy overwrites real data bytes, leaving padding zeros.

    The encoding layout is:
    [length(32 bytes)][data(length bytes)][zero-pad to 32-byte boundary]
    Total size = 32 + ceil32(length).

    We write 0 at offset ceil32(length) = (length + 31) & ~31.
    The bit trick rounds up: adding 31 and clearing the low 5 bits aligns
    to the next 32-byte boundary. This is safe because:
      ceil32(length) <= length + 31 < length + 32
    so the copy (which writes [0, 32+length)) always covers this word.
    When length % 32 == 0, the zero is at offset length and fully within
    the copy range — it gets overwritten harmlessly. When length % 32 != 0,
    the zero covers the padding bytes beyond the data, and the copy only
    overwrites the data portion of that word, leaving the tail zeros intact.
    """
    b = ctx.builder

    # Write 0 to the last word of the encoding, at offset ceil32(length)
    inv_31 = ~31 & (2**256 - 1)
    last_word_offset = b.and_(b.add(length, IRLiteral(31)), IRLiteral(inv_31))
    last_word_ptr = b.add(dst, last_word_offset)
    b.mstore(last_word_ptr, 0)


def _encode_child(
    ctx: VenomCodegenContext,
    dst: IROperand,
    child_ptr: IROperand,
    child_typ: VyperType,
    static_ofst: int,
    dyn_ofst_val: VyperValue,
) -> None:
    """
    Encode a child element of a complex type.

    Port of _encode_child_helper from abi_encoder.py.

    Args:
        ctx: Venom codegen context
        dst: Base destination buffer
        child_ptr: Pointer to child data in memory
        child_typ: Type of child
        static_ofst: Compile-time offset in static section
        dyn_ofst_val: Memory value tracking the dynamic section offset
    """
    b = ctx.builder
    child_abi_t = child_typ.abi_type

    # Calculate static location
    static_loc = b.add(dst, IRLiteral(static_ofst))
    assert isinstance(static_loc, IRVariable)

    if not child_abi_t.is_dynamic():
        # Static type: encode directly at static location
        _abi_encode_to_buf(ctx, static_loc, child_ptr, child_typ)
    else:
        # Dynamic type:
        #
        # ABI encoding is not alias-safe: `dst` must not overlap any source
        # region being encoded. The child tail is emitted before its static
        # offset; this ordering does not make overlapping encodes valid.

        # 1. Read current dyn_ofst
        dyn_ofst = ctx.ptr_load(dyn_ofst_val.ptr())
        # 2. Encode child to dynamic section.
        child_dst = b.add(dst, dyn_ofst)
        child_len = _abi_encode_to_buf(ctx, child_dst, child_ptr, child_typ)

        # 3. Write static section offset (safe now — child data is already encoded).
        b.mstore(static_loc, dyn_ofst)

        # 4. Update dyn_ofst
        new_dyn_ofst = b.add(dyn_ofst, child_len)
        ctx.ptr_store(dyn_ofst_val.ptr(), new_dyn_ofst)


def _encode_dyn_array(
    ctx: VenomCodegenContext,
    dst: IRVariable,
    src_ptr: IROperand,
    src_typ: DArrayT,
    dyn_ofst_val: VyperValue,
) -> None:
    """
    Encode a dynamic array.

    Port of _encode_dyn_array_helper from abi_encoder.py.

    The encoding is: [length_word] [encoded elements...]
    Where elements follow the ABI nested encoding rules.
    """
    b = ctx.builder

    subtyp = src_typ.value_type
    child_abi_t = subtyp.abi_type
    static_elem_size = child_abi_t.embedded_static_size()

    # Get runtime length
    assert isinstance(src_ptr, IRVariable)
    length = b.mload(src_ptr)

    # Write length word to dst
    b.mstore(dst, length)

    # Create loop blocks (but don't switch yet - we're still in entry block)
    loop_header = b.create_block("dyn_encode_hdr")
    b.append_block(loop_header)
    loop_body = b.create_block("dyn_encode_body")
    b.append_block(loop_body)
    loop_exit = b.create_block("dyn_encode_exit")
    b.append_block(loop_exit)

    # Initialize loop counter in memory (still in entry block)
    i_val = ctx.new_temporary_value(UINT256_T)
    ctx.ptr_store(i_val.ptr(), IRLiteral(0))

    # Initialize child dynamic offset tracker if needed
    if child_abi_t.is_dynamic():
        # Start of dynamic section for children = length * static_elem_size
        child_dyn_ofst_val = ctx.new_temporary_value(UINT256_T)
        initial_child_dyn = b.mul(length, IRLiteral(static_elem_size))
        ctx.ptr_store(child_dyn_ofst_val.ptr(), initial_child_dyn)
    else:
        child_dyn_ofst_val = None

    # Jump to header and switch
    b.jmp(loop_header.label)

    # --- Loop header: check i < length ---
    b.set_block(loop_header)
    i = ctx.ptr_load(i_val.ptr())
    done = b.lt(i, length)
    done = b.iszero(done)
    b.jnz(done, loop_exit.label, loop_body.label)

    # --- Loop body ---
    b.set_block(loop_body)

    # Re-load i (we're in a new block, previous i is in different block)
    i = ctx.ptr_load(i_val.ptr())

    # Get source element pointer
    # Source elements start at src_ptr + 32 (skip length word)
    elem_size = ctx.dynarray_elem_stride(src_typ)
    src_data = b.add(src_ptr, IRLiteral(32))
    src_offset = b.mul(i, IRLiteral(elem_size))
    child_src: IROperand = b.add(src_data, src_offset)
    if is_unbounded_sequence_type(subtyp):
        # what gets encoded is the payload the element's cell points at
        assert isinstance(child_src, IRVariable)
        child_src = b.mload(child_src)

    # Get destination element position
    # dst + 32 (skip length word) + i * static_elem_size
    dst_data = b.add(dst, IRLiteral(32))
    static_ofst = b.mul(i, IRLiteral(static_elem_size))

    if child_abi_t.is_dynamic():
        # Need to handle offset tracking
        static_loc = b.add(dst_data, static_ofst)
        assert child_dyn_ofst_val is not None
        dyn_ofst = ctx.ptr_load(child_dyn_ofst_val.ptr())
        child_dst = b.add(dst_data, dyn_ofst)
        child_len = _abi_encode_to_buf(ctx, child_dst, child_src, subtyp)

        # Emit the child tail before its static offset. This ordering does not
        # make overlapping encodes valid; see _abi_encode_to_buf's contract.
        b.mstore(static_loc, dyn_ofst)

        new_dyn_ofst = b.add(dyn_ofst, child_len)
        ctx.ptr_store(child_dyn_ofst_val.ptr(), new_dyn_ofst)
    else:
        # Static child: encode directly
        child_dst = b.add(dst_data, static_ofst)
        _abi_encode_to_buf(ctx, child_dst, child_src, subtyp)

    # Increment counter
    new_i = b.add(i, IRLiteral(1))
    ctx.ptr_store(i_val.ptr(), new_i)
    b.jmp(loop_header.label)

    # --- Exit block ---
    b.set_block(loop_exit)

    # Update parent dyn_ofst
    # Total size = 32 (length word) + final child_dyn_ofst (or length * static_size for static)
    # Note: need to reload length since we're in a new block
    assert isinstance(src_ptr, IRVariable)
    length_exit = b.mload(src_ptr)
    if child_abi_t.is_dynamic():
        assert child_dyn_ofst_val is not None
        final_child_dyn = ctx.ptr_load(child_dyn_ofst_val.ptr())
        total_size = b.add(IRLiteral(32), final_child_dyn)
    else:
        # Static elements: 32 + length * static_elem_size
        total_size = b.add(IRLiteral(32), b.mul(length_exit, IRLiteral(static_elem_size)))

    parent_dyn = ctx.ptr_load(dyn_ofst_val.ptr())
    new_parent_dyn = b.add(parent_dyn, total_size)
    ctx.ptr_store(dyn_ofst_val.ptr(), new_parent_dyn)


def _abi_encode_to_buf(
    ctx: VenomCodegenContext, dst: IRVariable, src: IROperand, src_typ: VyperType
) -> IROperand:
    """
    Encode src to ABI format at dst.

    Port of abi_encode() from abi_encoder.py.

    Precondition: dst must not overlap src or any child source region. ABI
    encoding is not alias-safe; callers must stage through a temporary buffer
    when overlap is possible.

    Args:
        ctx: Venom codegen context
        dst: Destination buffer pointer (in memory)
        src: Source value/pointer
        src_typ: Type of source

    Returns:
        Encoded length (dead variable elimination cleans up if unused)
    """
    b = ctx.builder
    abi_t = src_typ.abi_type

    # Fast path: if ABI encoding matches Vyper memory layout, just copy
    if abi_encoding_matches_vyper(src_typ):
        size = src_typ.memory_bytes_required
        assert abi_t.embedded_static_size() == size
        ctx.copy_memory(dst, src, size)
        return IRLiteral(abi_t.embedded_static_size())

    elif isinstance(src_typ, _BytestringT):
        # Bytes/String: pre-zero-pad then copy
        # Layout: [length(32)][data(length bytes)][zero-padding]
        assert isinstance(src, IRVariable)
        length = b.mload(src)
        _pre_zero_pad(ctx, dst, length)

        # Copy length word + data (32 + length bytes)
        copy_len = b.add(IRLiteral(32), length)
        ctx.copy_memory_dynamic(dst, src, copy_len, ctx.memory_size_bound(src_typ))

        # Return total encoded size = ceil32(32 + length) = 32 + ceil32(length)
        if is_unbounded_bytestring_type(src_typ):
            return ctx.bytestring_runtime_size_from_length(length)
        return ctx.unchecked_bytestring_runtime_size_from_length(length)

    elif isinstance(src_typ, DArrayT):
        # Dynamic array: use helper
        # Need to set up dyn_ofst tracking for parent
        dyn_ofst_val = ctx.new_temporary_value(UINT256_T)
        ctx.ptr_store(dyn_ofst_val.ptr(), IRLiteral(0))
        _encode_dyn_array(ctx, dst, src, src_typ, dyn_ofst_val)
        return ctx.ptr_load(dyn_ofst_val.ptr())

    elif _is_complex_type(src_typ):
        # Tuple/Struct/SArray: encode element by element
        if is_tuple_like(src_typ):
            items = src_typ.tuple_items()  # type: ignore[attr-defined]
        else:
            # SArrayT
            assert isinstance(src_typ, SArrayT)
            items = [(i, src_typ.value_type) for i in range(src_typ.count)]

        # Set up dynamic offset tracking if needed
        has_dynamic = abi_t.is_dynamic()
        if has_dynamic:
            dyn_ofst_val = ctx.new_temporary_value(UINT256_T)
            dyn_section_start = abi_t.static_size()
            ctx.ptr_store(dyn_ofst_val.ptr(), IRLiteral(dyn_section_start))
        else:
            dyn_ofst_val = None

        static_ofst = 0
        for idx, (_key, elem_typ) in enumerate(items):
            elem_ptr, _ = _get_element_ptr(ctx, src, IRLiteral(idx), src_typ)

            if has_dynamic:
                assert dyn_ofst_val is not None
                _encode_child(ctx, dst, elem_ptr, elem_typ, static_ofst, dyn_ofst_val)
            else:
                # All static, encode directly
                child_dst = b.add(dst, IRLiteral(static_ofst))
                _abi_encode_to_buf(ctx, child_dst, elem_ptr, elem_typ)

            static_ofst += elem_typ.abi_type.embedded_static_size()

        if has_dynamic:
            assert dyn_ofst_val is not None
            return ctx.ptr_load(dyn_ofst_val.ptr())
        else:
            return IRLiteral(abi_t.embedded_static_size())

    else:  # pragma: nocover
        raise CompilerPanic(f"Cannot ABI encode type: {src_typ}")


def abi_encode_to_buf(
    ctx: VenomCodegenContext, dst: IRVariable, src: IROperand, src_typ: VyperType, bufsz: int | None
) -> IROperand:
    """
    Public entry point for ABI encoding.

    Encode src to ABI format at dst.

    Precondition: dst must not overlap src or any child source region. ABI
    encoding is not alias-safe; callers must stage through a temporary buffer
    when overlap is possible.

    Args:
        ctx: Venom codegen context
        dst: Destination buffer pointer (in memory)
        src: Source value/pointer
        src_typ: Type of source
        bufsz: Bytes available at dst (the allocation size minus any prefix
            before dst), or None for a runtime-sized buffer

    Returns:
        Encoded length (dead variable elimination cleans up if unused)
    """
    _check_buffer_size(src_typ, bufsz)
    return _abi_encode_to_buf(ctx, dst, src, src_typ)
