import vyper.codegen_legacy.events as events
import vyper.utils as util
from vyper import ast as vy_ast
from vyper.codegen_legacy.abi_encoder import abi_encode
from vyper.codegen_legacy.context import Constancy, Context
from vyper.codegen_legacy.core import (
    LOAD,
    STORE,
    IRnode,
    add_ofst,
    clamp_le,
    get_dyn_array_count,
    get_element_ptr,
    get_type_for_exact_size,
    make_setter,
    potential_overlap,
    wrap_value_for_external_return,
    writeable,
)
from vyper.codegen_legacy.expr import Expr
from vyper.codegen_legacy.return_ import make_return_stmt
from vyper.codegen_shared.writeable_calls import contains_writeable_call
from vyper.exceptions import CodegenPanic, TypeCheckFailure, tag_exceptions
from vyper.semantics.types import DArrayT, ErrorT, TupleT
from vyper.semantics.types.shortcuts import UINT256_T


class Stmt:
    def __init__(self, node: vy_ast.VyperNode, context: Context) -> None:
        self.stmt = node
        self.context = context

        fn_name = f"parse_{type(node).__name__}"
        with tag_exceptions(node, fallback_exception_type=CodegenPanic, note=fn_name):
            fn = getattr(self, fn_name)
            with context.internal_memory_scope():
                self.ir_node = fn()

            assert isinstance(self.ir_node, IRnode), self.ir_node

        self.ir_node.annotation = self.stmt.get("node_source_code")
        self.ir_node.ast_source = self.stmt

    def parse_Expr(self):
        return Expr(self.stmt.value, self.context, is_stmt=True).ir_node

    def parse_Pass(self):
        return IRnode.from_list("pass")

    def parse_AnnAssign(self):
        ltyp = self.stmt.target._metadata["type"]
        varname = self.stmt.target.id
        lhs = self.context.new_variable(varname, ltyp)

        assert self.stmt.value is not None
        rhs = Expr(self.stmt.value, self.context).ir_node

        return make_setter(lhs, rhs)

    def parse_Assign(self):
        # Assignment (e.g. x[4] = y)
        src = Expr(self.stmt.value, self.context).ir_node
        dst = self._get_target(self.stmt.target)

        ret = ["seq"]
        if potential_overlap(dst, src):
            # there is overlap between the lhs and rhs, and the type is
            # complex - i.e., it spans multiple words. for safety, we
            # copy to a temporary buffer before copying to the destination.
            tmp = self.context.new_internal_variable(src.typ)
            ret.append(make_setter(tmp, src))
            src = tmp

        ret.append(make_setter(dst, src))
        return IRnode.from_list(ret)

    def parse_If(self):
        with self.context.block_scope():
            test_expr = Expr.parse_value_expr(self.stmt.test, self.context)
            body = ["if", test_expr, parse_body(self.stmt.body, self.context)]

        if self.stmt.orelse:
            with self.context.block_scope():
                body.extend([parse_body(self.stmt.orelse, self.context)])

        return IRnode.from_list(body)

    def parse_Log(self):
        event = self.stmt._metadata["type"]

        if len(self.stmt.value.keywords) > 0:
            # keyword arguments
            to_compile = [arg.value for arg in self.stmt.value.keywords]
        else:
            # positional arguments
            to_compile = self.stmt.value.args
        args = [Expr(arg, self.context).ir_node for arg in to_compile]

        topic_ir = []
        data_ir = []
        for arg, is_indexed in zip(args, event.indexed):
            if is_indexed:
                topic_ir.append(arg)
            else:
                data_ir.append(arg)

        return events.ir_node_for_log(self.stmt, event, topic_ir, data_ir, self.context)

    def _assert_reason(self, test_expr, msg):
        if isinstance(msg, vy_ast.Name) and msg.id == "UNREACHABLE":
            return self._assert_unreachable(test_expr)

        msg_type = msg._metadata.get("type") if hasattr(msg, "_metadata") else None
        if isinstance(msg_type, ErrorT):
            assert isinstance(msg, vy_ast.Call)
            return self._assert_custom_error(test_expr, msg, msg_type)

        return self._assert_string_reason(test_expr, msg)

    def _assert_unreachable(self, test_expr):
        # from parse_Raise: None passed as the assert condition
        if test_expr is None:
            return IRnode.from_list(["invalid"], error_msg="raise unreachable")
        return IRnode.from_list(["assert_unreachable", test_expr], error_msg="assert unreachable")

    def _assert_string_reason(self, test_expr, msg):
        msg_ir = self._compile_expr_in_constant_context(msg)
        revert_seq = self._string_reason_revert_sequence(msg_ir)
        return self._assert_revert_sequence(test_expr, revert_seq, "user revert with reason")

    def _compile_expr_in_constant_context(self, node: vy_ast.VyperNode) -> IRnode:
        old_constancy = self.context.constancy
        try:
            self.context.constancy = Constancy.Constant
            return Expr(node, self.context).ir_node
        finally:
            self.context.constancy = old_constancy

    def _string_reason_revert_sequence(self, msg_ir: IRnode):
        msg_ir = wrap_value_for_external_return(msg_ir)
        assert msg_ir.typ is not None
        bufsz = 64 + msg_ir.typ.memory_bytes_required
        buf = self.context.new_internal_variable(get_type_for_exact_size(bufsz))

        # abi encode method_id + bytestring to `buf+32`, then
        # write method_id to `buf` and get out of here
        payload_buf = add_ofst(buf, 32)
        encode_bufsz = bufsz - 32  # reduce buffer by size of `method_id` slot
        encoded_length = abi_encode(
            payload_buf, msg_ir, self.context, encode_bufsz, returns_len=True
        )

        method_id = util.method_id_int("Error(string)")
        return self._selector_revert_sequence(buf, method_id, encoded_length)

    def _custom_error_args(self, call: vy_ast.Call, error_t: ErrorT) -> list[vy_ast.VyperNode]:
        if len(call.keywords) > 0:
            kwarg_lookup = {kw.arg: kw.value for kw in call.keywords}
            return [kwarg_lookup[name] for name in error_t.arguments.keys()]

        return call.args

    def _assert_custom_error(self, test_expr, msg: vy_ast.Call, error_t: ErrorT):
        revert_seq = self._custom_error_revert_sequence(msg, error_t)
        return self._assert_revert_sequence(test_expr, revert_seq, "user revert with custom error")

    def _custom_error_revert_sequence(self, msg: vy_ast.Call, error_t: ErrorT):
        arg_nodes = self._custom_error_args(msg, error_t)
        arg_irs = [self._compile_expr_in_constant_context(arg) for arg in arg_nodes]

        args_tuple_t = TupleT(tuple(error_t.arguments.values()))
        args_as_tuple = IRnode.from_list(["multi", *arg_irs], typ=args_tuple_t)

        buflen = args_tuple_t.abi_type.size_bound() + 32
        buf = self.context.new_internal_variable(get_type_for_exact_size(buflen))

        if len(arg_irs) == 0:
            return ["seq", ["mstore", buf, error_t.selector], ["revert", add_ofst(buf, 28), 4]]

        payload_buf = add_ofst(buf, 32)
        encoded_length = abi_encode(
            payload_buf, args_as_tuple, self.context, bufsz=buflen - 32, returns_len=True
        )
        return self._selector_revert_sequence(buf, error_t.selector, encoded_length)

    def _selector_revert_sequence(self, buf, selector: int, encoded_length):
        with encoded_length.cache_when_complex("encoded_len") as (b1, encoded_length):
            revert_seq = [
                "seq",
                ["mstore", buf, selector],
                ["revert", add_ofst(buf, 28), ["add", 4, encoded_length]],
            ]
            return b1.resolve(revert_seq)

    def _assert_revert_sequence(self, test_expr, revert_seq, error_msg: str):
        if test_expr is None:
            ir_node = revert_seq
        else:
            ir_node = ["if", ["iszero", test_expr], revert_seq]
        return IRnode.from_list(ir_node, error_msg=error_msg)

    def parse_Assert(self):
        test_expr = Expr.parse_value_expr(self.stmt.test, self.context)

        if self.stmt.msg:
            return self._assert_reason(test_expr, self.stmt.msg)
        else:
            return IRnode.from_list(["assert", test_expr], error_msg="user assert")

    def parse_Raise(self):
        if self.stmt.exc:
            return self._assert_reason(None, self.stmt.exc)
        else:
            return IRnode.from_list(["revert", 0, 0], error_msg="user raise")

    def parse_For(self):
        with self.context.block_scope():
            if self.stmt.get("iter.func.id") == "range":
                return self._parse_For_range()
            else:
                return self._parse_For_list()

    def _parse_For_range(self):
        assert "type" in self.stmt.target.target._metadata
        target_type = self.stmt.target.target._metadata["type"]

        range_call: vy_ast.Call = self.stmt.iter
        assert isinstance(range_call, vy_ast.Call)

        with self.context.range_scope():
            args = [Expr.parse_value_expr(arg, self.context) for arg in range_call.args]
            if len(args) == 1:
                start = IRnode.from_list(0, typ=target_type)
                end = args[0]
            elif len(args) == 2:
                start, end = args
            else:  # pragma: nocover
                raise TypeCheckFailure("unreachable")

            kwargs = {
                s.arg: Expr.parse_value_expr(s.value, self.context) for s in range_call.keywords
            }

        # sanity check that the following `end - start` is a valid operation
        assert start.typ == end.typ == target_type

        with start.cache_when_complex("start") as (b1, start):
            if "bound" in kwargs:
                with end.cache_when_complex("end") as (b2, end):
                    # note: the check for rounds<=rounds_bound happens in asm
                    # generation for `repeat`.
                    clamped_start = clamp_le(start, end, target_type.is_signed)
                    rounds = b2.resolve(IRnode.from_list(["sub", end, clamped_start]))
                rounds_bound = kwargs.pop("bound").int_value()
            else:
                rounds = end.int_value() - start.int_value()
                rounds_bound = rounds

            assert len(kwargs) == 0  # sanity check stray keywords

            if rounds_bound < 1:  # pragma: nocover
                raise TypeCheckFailure("unreachable: unchecked 0 bound")

            varname = self.stmt.target.target.id
            i = IRnode.from_list(self.context.fresh_varname("range_ix"), typ=target_type)
            iptr = self.context.new_variable(varname, target_type)

            self.context.forvars[varname] = True

            loop_body = ["seq"]
            # store the current value of i so it is accessible to userland
            loop_body.append(["mstore", iptr, i])
            loop_body.append(parse_body(self.stmt.body, self.context))

            del self.context.forvars[varname]

            # NOTE: codegen for `repeat` inserts an assertion that
            # (gt rounds_bound rounds). note this also covers the case where
            # rounds < 0.
            # if we ever want to remove that, we need to manually add the assertion
            # where it makes sense.
            loop = ["repeat", i, start, rounds, rounds_bound, loop_body]
            return b1.resolve(IRnode.from_list(loop, error_msg="range() bounds check"))

    def _parse_For_list(self):
        with self.context.range_scope():
            iter_list = Expr(self.stmt.iter, self.context).ir_node

        target_type = self.stmt.target.target._metadata["type"]
        assert iter_list.typ.value_type.is_subtype_of(target_type)

        # user-supplied name for loop variable
        varname = self.stmt.target.target.id
        loop_var = self.context.new_variable(varname, target_type)

        i = IRnode.from_list(self.context.fresh_varname("for_list_ix"), typ=UINT256_T)

        self.context.forvars[varname] = True

        ret = ["seq"]

        # if it's a list literal, force it to memory first
        if not iter_list.is_pointer:
            tmp_list = self.context.new_internal_variable(iter_list.typ)
            ret.append(make_setter(tmp_list, iter_list))
            iter_list = tmp_list

        with iter_list.cache_when_complex("list_iter") as (b1, iter_list):
            # set up the loop variable
            e = get_element_ptr(iter_list, i, array_bounds_check=False)
            body = ["seq", make_setter(loop_var, e), parse_body(self.stmt.body, self.context)]

            repeat_bound = iter_list.typ.count
            if isinstance(iter_list.typ, DArrayT):
                array_len = get_dyn_array_count(iter_list)
            else:
                array_len = repeat_bound

            # A call in the body can re-enter and shrink a storage array, so
            # also stop at its current length (GH 3185)
            if (
                isinstance(iter_list.typ, DArrayT)
                and iter_list.location.word_addressable
                and any(
                    contains_writeable_call(stmt, include_unchecked=True) for stmt in self.stmt.body
                )
            ):
                cur_len = get_dyn_array_count(iter_list)
                body = ["seq", ["if", ["ge", i, cur_len], "break"], body]

            ret.append(["repeat", i, 0, array_len, repeat_bound, body])

            del self.context.forvars[varname]
            return b1.resolve(IRnode.from_list(ret))

    def parse_AugAssign(self):
        target = self._get_target(self.stmt.target)
        right = Expr.parse_value_expr(self.stmt.value, self.context)

        if not target.typ._is_prim_word:
            # because of this check, we do not need to check for
            # make_setter references lhs<->rhs as in parse_Assign -
            # single word load/stores are atomic.
            raise TypeCheckFailure("unreachable")

        for var in target.referenced_variables:
            if var.typ._is_prim_word:
                continue
            # oob - GHSA-4w26-8p97-f4jp
            if var in right.variable_writes or (
                var.is_state_variable() and right.contains_writeable_call
            ):
                raise CodegenPanic("unreachable")

        with target.cache_when_complex("_loc") as (b, target):
            left = IRnode.from_list(LOAD(target), typ=target.typ)
            new_val = Expr.handle_binop(self.stmt.op, left, right, self.context)
            return b.resolve(STORE(target, new_val))

    def parse_Continue(self):
        return IRnode.from_list("continue")

    def parse_Break(self):
        return IRnode.from_list("break")

    def parse_Return(self):
        ir_val = None
        if self.stmt.value is not None:
            ir_val = Expr(self.stmt.value, self.context).ir_node
        return make_return_stmt(ir_val, self.stmt, self.context)

    def _get_target(self, target):
        _dbg_expr = target

        if isinstance(target, vy_ast.Name) and target.id in self.context.forvars:  # pragma: nocover
            raise TypeCheckFailure(f"Failed constancy check\n{_dbg_expr}")

        if isinstance(target, vy_ast.Tuple):
            target = Expr(target, self.context).ir_node
            items = target.args
            if any(not writeable(self.context, item) for item in items):  # pragma: nocover
                raise TypeCheckFailure(f"Failed constancy check\n{_dbg_expr}")
            return target

        target = Expr.parse_pointer_expr(target, self.context)
        if not writeable(self.context, target):  # pragma: nocover
            raise TypeCheckFailure(f"Failed constancy check\n{_dbg_expr}")
        return target


# Parse a statement (usually one line of code but not always)
def parse_stmt(stmt, context):
    return Stmt(stmt, context).ir_node


# check if a function body is "terminated"
# a function is terminated if it ends with a return stmt, OR,
# it ends with an if/else and both branches are terminated.
# (if not, we need to insert a terminator so that the IR is well-formed)
def _is_terminated(code):
    last_stmt = code[-1]

    if last_stmt.is_terminus:
        return True

    if isinstance(last_stmt, vy_ast.If):
        if last_stmt.orelse:
            return _is_terminated(last_stmt.body) and _is_terminated(last_stmt.orelse)
    return False


# codegen a list of statements
def parse_body(code, context, ensure_terminated=False):
    ir_node = ["seq"]
    for stmt in code:
        ir = parse_stmt(stmt, context)
        ir_node.append(ir)

    # force using the return routine / exit_to cleanup for end of function
    if ensure_terminated and context.return_type is None and not _is_terminated(code):
        ir_node.append(parse_stmt(vy_ast.Return(value=None), context))

    # force zerovalent, even last statement
    ir_node.append("pass")  # CMC 2022-01-16 is this necessary?
    return IRnode.from_list(ir_node)
