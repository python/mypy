"""Helpers for generating for loops and comprehensions.

We special case certain kinds for loops such as "for x in range(...)"
for better efficiency.  Each for loop generator class below deals one
such special case.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Set as AbstractSet
from contextlib import contextmanager
from typing import ClassVar, cast

from mypy.nodes import (
    ARG_POS,
    AssignmentExpr,
    AssignmentStmt,
    CallExpr,
    DelStmt,
    DictionaryComprehension,
    Expression,
    ForStmt,
    GeneratorExpr,
    ListExpr,
    Lvalue,
    MemberExpr,
    NameExpr,
    OperatorAssignmentStmt,
    RefExpr,
    SetExpr,
    StarExpr,
    SymbolNode,
    TryStmt,
    TupleExpr,
    TypeAlias,
    Var,
    WithStmt,
)
from mypy.patterns import AsPattern, MappingPattern, StarredPattern
from mypy.traverser import TraverserVisitor
from mypy.types import LiteralType, TupleType, get_proper_type, get_proper_types
from mypyc.common import GENERATOR_HELPER_NAME, MAX_SHORT_INT, MIN_SHORT_INT
from mypyc.ir.ops import (
    ERR_NEVER,
    BasicBlock,
    Branch,
    ComparisonOp,
    Integer,
    IntOp,
    LoadAddress,
    LoadErrorValue,
    LoadGlobal,
    LoadLiteral,
    MethodCall,
    RaiseStandardError,
    Register,
    TupleGet,
    TupleSet,
    Value,
)
from mypyc.ir.rtypes import (
    RInstance,
    RPrimitive,
    RTuple,
    RType,
    RVec,
    bool_rprimitive,
    c_pyssize_t_rprimitive,
    int_rprimitive,
    is_bool_or_bit_rprimitive,
    is_bytearray_rprimitive,
    is_dict_rprimitive,
    is_fixed_width_rtype,
    is_immutable_rprimitive,
    is_list_rprimitive,
    is_sequence_rprimitive,
    is_short_int_rprimitive,
    is_str_rprimitive,
    is_tagged,
    is_tuple_rprimitive,
    native_int_bounds,
    object_pointer_rprimitive,
    object_rprimitive,
    short_int_rprimitive,
)
from mypyc.irbuild.builder import IRBuilder
from mypyc.irbuild.constant_fold import constant_fold_expr
from mypyc.irbuild.context import FuncInfo
from mypyc.irbuild.env_class import add_vars_to_env, finalize_env_class, setup_env_class
from mypyc.irbuild.targets import AssignmentTargetRegister, AssignmentTargetTuple
from mypyc.irbuild.vec import (
    vec_append,
    vec_create,
    vec_get_item_unsafe,
    vec_init_item_unsafe,
    vec_set_len_unsafe,
)
from mypyc.primitives.dict_ops import (
    dict_check_size_op,
    dict_item_iter_op,
    dict_key_iter_op,
    dict_next_item_op,
    dict_next_key_op,
    dict_next_value_op,
    dict_value_iter_op,
)
from mypyc.primitives.exc_ops import no_err_occurred_op, propagate_if_error_op
from mypyc.primitives.generic_ops import aiter_op, anext_op, index_op, iter_op, next_op
from mypyc.primitives.list_ops import (
    list_append_op,
    list_get_item_int64_op,
    list_get_item_or_null_op,
    list_get_item_unsafe_op,
    new_list_set_item_op,
    new_list_set_size_op,
)
from mypyc.primitives.misc_ops import stop_async_iteration_op
from mypyc.primitives.registry import CFunctionDescription
from mypyc.primitives.set_ops import set_add_op
from mypyc.primitives.str_ops import str_get_item_unsafe_op
from mypyc.primitives.tuple_ops import tuple_get_item_unsafe_op

GenFunc = Callable[[], None]


def for_loop_helper(
    builder: IRBuilder,
    index: Lvalue,
    expr: Expression,
    body_insts: GenFunc,
    else_insts: GenFunc | None,
    is_async: bool,
    line: int,
    after_init: GenFunc | None = None,
    reassigned: AbstractSet[SymbolNode] = frozenset(),
) -> None:
    """Generate IR for a loop.

    Args:
        index: the loop index Lvalue
        expr: the expression to iterate over
        body_insts: a function that generates the body of the loop
        else_insts: a function that generates the else block instructions
        after_init: a function that generates instructions to run after the iterable has
            been evaluated (and iter() called on it) but before the first iteration
        reassigned: local variables that the loop index or body may assign to
            (see find_loop_assignments)
    """
    # Body of the loop
    body_block = BasicBlock()
    # Block that steps to the next item
    step_block = BasicBlock()
    # Block for the else clause, if we need it
    else_block = BasicBlock()
    # Block executed after the loop
    exit_block = BasicBlock()

    # Determine where we want to exit, if our condition check fails.
    normal_loop_exit = else_block if else_insts is not None else exit_block

    for_gen = make_for_loop_generator(
        builder,
        index,
        expr,
        body_block,
        normal_loop_exit,
        line,
        is_async=is_async,
        reassigned=reassigned,
    )
    if after_init is not None:
        after_init()

    builder.push_loop_stack(step_block, exit_block)
    condition_block = BasicBlock()
    builder.goto_and_activate(condition_block)

    # Add loop condition check.
    for_gen.gen_condition()

    # Generate loop body.
    builder.activate_block(body_block)
    for_gen.begin_body()
    body_insts()

    # We generate a separate step block (which might be empty).
    builder.goto_and_activate(step_block)
    for_gen.gen_step()
    # Go back to loop condition.
    builder.goto(condition_block)

    for_gen.add_cleanup(normal_loop_exit)
    builder.pop_loop_stack()

    if else_insts is not None:
        builder.activate_block(else_block)
        else_insts()
        builder.goto(exit_block)

    builder.activate_block(exit_block)


def for_loop_helper_with_index(
    builder: IRBuilder,
    index: Lvalue,
    expr: Expression,
    expr_reg: Value,
    body_insts: Callable[[Value], None],
    line: int,
    length: Value,
) -> Register:
    """Generate IR for a sequence iteration.

    This function only works for sequence type. Compared to for_loop_helper,
    it would feed iteration index to body_insts. Return the index register,
    which holds the number of iterations after the loop.

    Args:
        index: the loop index Lvalue
        expr: the expression to iterate over
        body_insts: a function that generates the body of the loop.
                    It needs a index as parameter.
    """
    assert is_sequence_rprimitive(expr_reg.type) or isinstance(expr_reg.type, RVec), (
        expr_reg,
        expr_reg.type,
    )
    target_type = builder.get_sequence_type(expr)

    body_block = BasicBlock()
    step_block = BasicBlock()
    exit_block = BasicBlock()
    condition_block = BasicBlock()

    for_gen = ForSequence(builder, index, body_block, exit_block, line, False)
    for_gen.init(expr_reg, target_type, reverse=False, length=length)

    builder.push_loop_stack(step_block, exit_block)

    # If the sequence is known to be non-empty, skip the first condition check, unless the
    # item is read as part of the condition
    if isinstance(length, Integer) and length.value > 0 and not for_gen.reads_item_in_condition():
        builder.goto(body_block)
        builder.activate_block(condition_block)
    else:
        builder.goto_and_activate(condition_block)

    for_gen.gen_condition()

    builder.activate_block(body_block)
    for_gen.begin_body()
    body_insts(builder.read(for_gen.index_target, line))

    builder.goto_and_activate(step_block)
    for_gen.gen_step()
    builder.goto(condition_block)

    for_gen.add_cleanup(exit_block)
    builder.pop_loop_stack()

    builder.activate_block(exit_block)
    return for_gen.index_target


def can_preallocate_from_generator(
    builder: IRBuilder, gen: GeneratorExpr, *, resizable: bool = False
) -> bool:
    """Can a sequence be built from a generator expression with a preallocated length?

    This requires a single loop without conditions over a sequence of known length.
    If the length of the sequence can change during iteration (e.g. a list), the
    built sequence must be resizable, since the preallocated length can be wrong.
    """
    if not (len(gen.sequences) == 1 and len(gen.indices) == 1 and len(gen.condlists[0]) == 0):
        return False
    rtype = builder.node_type(gen.sequences[0])
    if isinstance(rtype, RTuple):
        # for_loop_helper_with_index crashes for empty tuples
        return bool(rtype.types)
    if not resizable and sequence_length_can_change(builder, gen.sequences[0]):
        return False
    return is_indexed_sequence_rprimitive(rtype) or isinstance(rtype, RVec)


def is_indexed_sequence_rprimitive(rtype: RType) -> bool:
    """Do we iterate over a primitive sequence by index, instead of using an iterator?

    We use an iterator for bytearray, since there is no fast unsafe item access for it,
    and since overrides of __len__ and __getitem__ in a subclass must not be used.
    """
    return is_sequence_rprimitive(rtype) and not is_bytearray_rprimitive(rtype)


def sequence_length_can_change(builder: IRBuilder, expr: Expression) -> bool:
    """Can the length of a sequence change while we iterate over it?

    A list can be modified in the loop body, or by another thread. This isn't
    possible if the length is known at compile time, since the list is then
    created by the expression (e.g. a list display), and nothing else refers to it.
    """
    rtype = builder.node_type(expr)
    if not is_list_rprimitive(rtype):
        return False
    return get_expr_length(builder, expr) is None


def sequence_from_generator_preallocate_helper(
    builder: IRBuilder,
    gen: GeneratorExpr,
    empty_op_llbuilder: Callable[[Value, int], Value],
    set_item_op: Callable[[Value, Value, Value, int], None],
    after_first_init: GenFunc | None = None,
    append_op: Callable[[Value, Value, Value, int], Value] | None = None,
    set_size_op: Callable[[Value, Value, int], Value] | None = None,
) -> Value | None:
    """Generate a new tuple or list from a simple generator expression.

    Currently we only optimize for simplest generator expression, which means that
    there is no condition list in the generator and only one original sequence with
    one index is allowed.

    e.g.  (1) tuple(f(x) for x in a_list/a_tuple/a_str/a_bytes/an_rtuple)
          (2) list(f(x) for x in a_list/a_tuple/a_str/a_bytes/an_rtuple)
          (3) [f(x) for x in a_list/a_tuple/a_str/a_bytes/an_rtuple]

    Args:
        empty_op_llbuilder: A function that can generate an empty sequence op when
            passed in length. See `new_list_op_with_length` and `new_tuple_op_with_length`
            for detailed implementation.
        set_item_op: A primitive that can modify an arbitrary position of a sequence.
            The op should have three arguments:
                - Self
                - Target position
                - New Value
            See `new_list_set_item_op` and `new_tuple_set_item_op` for detailed
            implementation.
        after_first_init: Optional function that generates instructions to run after the
            sequence has been evaluated (see comprehension_helper).
        append_op: Optional function that appends an item to a sequence, when the
            target position is at or after the preallocated length. It's called with
            Self, Target position and New Value, and returns the resulting sequence
            (which can be a new value, e.g. for vecs and tuples).
        set_size_op: Optional function that reduces the length of a sequence, dropping
            uninitialized items at the end. It's called with Self and New Length, and
            returns the resulting sequence.

    If the length of the original sequence can change during iteration (e.g. it's a
    list), append_op and set_size_op are required, since the preallocated length can
    be wrong. If they aren't given, return None for such sequences.
    """
    resizable = append_op is not None and set_size_op is not None
    if can_preallocate_from_generator(builder, gen, resizable=resizable):
        line = gen.line
        sequence_expr = gen.sequences[0]
        rtype = builder.node_type(sequence_expr)

        if isinstance(rtype, RTuple):
            # If input is RTuple, box it to tuple_rprimitive for generic iteration
            # TODO: this can be optimized a bit better with an unrolled ForRTuple helper
            proper_type = get_proper_type(builder.types[sequence_expr])
            assert isinstance(proper_type, TupleType), proper_type
            proper_types = get_proper_types(proper_type.items)

            get_item_ops: list[LoadLiteral | TupleGet]
            if all(isinstance(typ, LiteralType) for typ in proper_types):
                get_item_ops = [
                    LoadLiteral(cast(LiteralType, typ).value, object_rprimitive)
                    for typ in proper_types
                ]

            else:
                sequence = builder.accept(sequence_expr)
                get_item_ops = [
                    (
                        LoadLiteral(typ.value, object_rprimitive)
                        if isinstance(typ, LiteralType)
                        else TupleGet(sequence, i, line)
                    )
                    for i, typ in enumerate(proper_types)
                ]

            items = list(map(builder.add, get_item_ops))
            sequence = builder.new_tuple(items, line)

        else:
            sequence = builder.accept(sequence_expr)

        if after_first_init is not None:
            after_first_init()

        length = get_expr_length_value(builder, sequence_expr, sequence, line, use_pyssize_t=True)

        target_op = empty_op_llbuilder(length, line)

        if not sequence_length_can_change(builder, sequence_expr):

            def set_item(item_index: Value) -> None:
                with builder.enter_borrow_scope(line):
                    e = builder.accept(gen.left_expr)
                set_item_op(target_op, item_index, e, line)

            for_loop_helper_with_index(
                builder, gen.indices[0], sequence_expr, sequence, set_item, line, length
            )
            return target_op

        # The original sequence can grow or shrink while we iterate over it (e.g. if
        # it's modified in the loop body). Like CPython, we include all items that
        # we see, so the preallocated length can be wrong.
        assert append_op is not None and set_size_op is not None
        target = builder.ensure_register(target_op)

        def update_target(value: Value) -> None:
            if value is not target:
                builder.assign(target, value, line)

        def set_or_append_item(item_index: Value) -> None:
            with builder.enter_borrow_scope(line):
                e = builder.accept(gen.left_expr)
            set_block, append_block, next_block = BasicBlock(), BasicBlock(), BasicBlock()
            fits = builder.binary_op(item_index, length, "<", line)
            builder.add_bool_branch(fits, set_block, append_block)
            builder.activate_block(set_block)
            set_item_op(target, item_index, e, line)
            builder.goto(next_block)
            builder.activate_block(append_block)
            update_target(append_op(target, item_index, e, line))
            builder.goto_and_activate(next_block)

        index = for_loop_helper_with_index(
            builder, gen.indices[0], sequence_expr, sequence, set_or_append_item, line, length
        )
        # If the sequence shrank, drop the items at the end that we didn't set. After the
        # loop, the index is the number of items we set or appended.
        update_target(set_size_op(target, index, line))
        return target
    return None


def translate_list_comprehension(
    builder: IRBuilder, gen: GeneratorExpr, *, after_first_init: GenFunc | None = None
) -> Value:
    """Generate a list from a comprehension or generator expression.

    See comprehension_helper for the meaning of after_first_init.
    """
    if raise_error_if_contains_unreachable_names(builder, gen):
        if after_first_init is not None:
            after_first_init()
        return builder.none()

    def set_item(x: Value, y: Value, z: Value, line: int) -> None:
        builder.call_c(new_list_set_item_op, [x, y, z], line)

    def append(x: Value, y: Value, z: Value, line: int) -> Value:
        builder.primitive_op(list_append_op, [x, z], line)
        return x

    def set_size(x: Value, y: Value, line: int) -> Value:
        builder.call_c(new_list_set_size_op, [x, y], line)
        return x

    # Try simplest list comprehension, otherwise fall back to general one
    val = sequence_from_generator_preallocate_helper(
        builder,
        gen,
        empty_op_llbuilder=builder.builder.new_list_op_with_length,
        set_item_op=set_item,
        after_first_init=after_first_init,
        append_op=append,
        set_size_op=set_size,
    )
    if val is not None:
        return val

    list_ops = builder.new_list_op([], gen.line)

    loop_params = list(zip(gen.indices, gen.sequences, gen.condlists, gen.is_async))

    def gen_inner_stmts() -> None:
        e = builder.accept(gen.left_expr)
        builder.primitive_op(list_append_op, [builder.read(list_ops, gen.line), e], gen.line)

    comprehension_helper(
        builder, loop_params, gen_inner_stmts, gen.line, after_first_init=after_first_init
    )
    return builder.read(list_ops, gen.line)


def translate_generator_to_list(
    builder: IRBuilder, gen: GeneratorExpr, *, before_loop: GenFunc | None = None
) -> Value:
    """Generate a list from a generator expression whose items are all consumed at once.

    This is equivalent to creating and fully consuming a generator object, when the
    consumer doesn't run other code while iterating.

    If given, before_loop generates code for the other arguments of the consuming call.
    CPython evaluates them after the first iterable (when the generator object is created)
    but before the generator runs, so we do the same.
    """
    with comprehension_scope(builder, gen):
        return translate_list_comprehension(builder, gen, after_first_init=before_loop)


def generator_loop_helper(
    builder: IRBuilder,
    gen: GeneratorExpr,
    gen_inner_stmts: GenFunc,
    *,
    before_loop: GenFunc | None = None,
) -> None:
    """Generate loops that iterate a generator expression inline (no generator object).

    gen_inner_stmts generates code for each item (gen.left_expr). See
    translate_generator_to_list for the meaning of before_loop.
    """
    loop_params = list(zip(gen.indices, gen.sequences, gen.condlists, gen.is_async))
    with comprehension_scope(builder, gen):
        comprehension_helper(
            builder, loop_params, gen_inner_stmts, gen.line, after_first_init=before_loop
        )


@contextmanager
def comprehension_scope(
    builder: IRBuilder, node: GeneratorExpr | DictionaryComprehension
) -> Generator[None]:
    """Enter a lightweight scope for a comprehension, if it needs one.

    A comprehension gets a scope when it contains a lambda, so that the closure/env-class
    machinery sees the comprehension as a separate scope and the lambda can capture loop
    variables. The comprehension is still generated inline (same basic blocks and
    registers).
    """
    if node not in builder.comprehension_to_fitem:
        yield
        return

    comprehension_fdef = builder.comprehension_to_fitem[node]
    fn_info = FuncInfo(
        fitem=comprehension_fdef,
        name=comprehension_fdef.name,
        is_nested=True,
        contains_nested=True,
        is_comprehension_scope=True,
    )

    with builder.enter_scope(fn_info):
        setup_env_class(builder)
        finalize_env_class(builder)
        add_vars_to_env(builder)
        yield


def raise_error_if_contains_unreachable_names(
    builder: IRBuilder, gen: GeneratorExpr | DictionaryComprehension
) -> bool:
    """Raise a runtime error and return True if generator contains unreachable names.

    False is returned if the generator can be safely transformed without crashing.
    (It may still be unreachable!)
    """
    if any(isinstance(s, NameExpr) and s.node is None for s in gen.indices):
        error = RaiseStandardError(
            RaiseStandardError.RUNTIME_ERROR,
            "mypyc internal error: should be unreachable",
            gen.line,
        )
        builder.add(error)
        return True

    return False


def translate_set_comprehension(builder: IRBuilder, gen: GeneratorExpr) -> Value:
    if raise_error_if_contains_unreachable_names(builder, gen):
        return builder.none()

    set_ops = builder.new_set_op([], gen.line)
    loop_params = list(zip(gen.indices, gen.sequences, gen.condlists, gen.is_async))

    def gen_inner_stmts() -> None:
        e = builder.accept(gen.left_expr)
        builder.primitive_op(set_add_op, [builder.read(set_ops, gen.line), e], gen.line)

    comprehension_helper(builder, loop_params, gen_inner_stmts, gen.line)
    return builder.read(set_ops, gen.line)


def translate_vec_comprehension(
    builder: IRBuilder, vec_type: RVec, gen: GeneratorExpr, *, capacity: Value | None = None
) -> Value:
    def set_item(x: Value, y: Value, z: Value, line: int) -> None:
        vec_init_item_unsafe(builder.builder, x, y, z, line)

    def append(x: Value, y: Value, z: Value, line: int) -> Value:
        return vec_append(builder.builder, x, z, line)

    def set_size(x: Value, y: Value, line: int) -> Value:
        return vec_set_len_unsafe(builder.builder, x, y, line)

    # Try simplest comprehension, otherwise fall back to general one
    val = sequence_from_generator_preallocate_helper(
        builder,
        gen,
        empty_op_llbuilder=lambda length, line: vec_create(
            builder.builder, vec_type, length, line, capacity=capacity
        ),
        set_item_op=set_item,
        append_op=append,
        set_size_op=set_size,
    )
    if val is not None:
        return val

    vec = Register(vec_type)
    builder.assign(
        vec, vec_create(builder.builder, vec_type, 0, gen.line, capacity=capacity), gen.line
    )
    loop_params = list(zip(gen.indices, gen.sequences, gen.condlists, gen.is_async))

    def gen_inner_stmts() -> None:
        e = builder.accept(gen.left_expr)
        builder.assign(vec, vec_append(builder.builder, vec, e, gen.line), gen.line)

    comprehension_helper(builder, loop_params, gen_inner_stmts, gen.line)
    return vec


def comprehension_helper(
    builder: IRBuilder,
    loop_params: list[tuple[Lvalue, Expression, list[Expression], bool]],
    gen_inner_stmts: Callable[[], None],
    line: int,
    after_first_init: GenFunc | None = None,
) -> None:
    """Helper function for list comprehensions.

    Args:
        loop_params: a list of (index, expr, [conditions]) tuples defining nested loops:
            - "index" is the Lvalue indexing that loop;
            - "expr" is the expression for the object to be iterated over;
            - "conditions" is a list of conditions, evaluated in order with short-circuiting,
                that must all be true for the loop body to be executed
        gen_inner_stmts: function to generate the IR for the body of the innermost loop
        after_first_init: function to generate IR to run after the first (outermost)
            iterable has been evaluated, but before the first iteration
    """

    def handle_loop(
        loop_params: list[tuple[Lvalue, Expression, list[Expression], bool]],
        after_init: GenFunc | None = None,
    ) -> None:
        """Generate IR for a loop.

        Given a list of (index, expression, [conditions]) tuples, generate IR
        for the nested loops the list defines.
        """
        index, expr, conds, is_async = loop_params[0]
        for_loop_helper(
            builder,
            index,
            expr,
            lambda: loop_contents(conds, loop_params[1:]),
            None,
            is_async=is_async,
            line=line,
            after_init=after_init,
        )

    def loop_contents(
        conds: list[Expression],
        remaining_loop_params: list[tuple[Lvalue, Expression, list[Expression], bool]],
    ) -> None:
        """Generate the body of the loop.

        Args:
            conds: a list of conditions to be evaluated (in order, with short circuiting)
                to gate the body of the loop
            remaining_loop_params: the parameters for any further nested loops; if it's empty
                we'll instead evaluate the "gen_inner_stmts" function
        """
        # Check conditions, in order, short-circuiting them.
        for cond in conds:
            with builder.enter_borrow_scope(line):
                cond_val = builder.accept(cond)
            cont_block, rest_block = BasicBlock(), BasicBlock()
            # If the condition is true we'll skip the continue.
            builder.add_bool_branch(cond_val, rest_block, cont_block)
            builder.activate_block(cont_block)
            builder.nonlocal_control[-1].gen_continue(builder, cond.line)
            builder.goto_and_activate(rest_block)

        if remaining_loop_params:
            # There's another nested level, so the body of this loop is another loop.
            return handle_loop(remaining_loop_params)
        else:
            # We finally reached the actual body of the generator.
            # Generate the IR for the inner loop body.
            with builder.enter_borrow_scope(line):
                gen_inner_stmts()

    handle_loop(loop_params, after_first_init)


def is_range_ref(expr: RefExpr) -> bool:
    return (
        expr.fullname == "builtins.range"
        or isinstance(expr.node, TypeAlias)
        and expr.fullname == "six.moves.xrange"
    )


def find_loop_assignments(s: ForStmt) -> set[SymbolNode]:
    """Return the variables that the index or the body of a for loop may assign to."""
    collector = AssignmentCollector()
    collector.add_lvalue(s.index)
    s.body.accept(collector)
    return collector.symbols


def find_with_assignments(s: WithStmt) -> set[SymbolNode]:
    """Return the variables that a with statement may assign to."""
    collector = AssignmentCollector()
    s.accept(collector)
    return collector.symbols


class AssignmentCollector(TraverserVisitor):
    """Collect the symbols of the variables assigned to (or deleted) in a subtree."""

    def __init__(self) -> None:
        super().__init__()
        self.symbols: set[SymbolNode] = set()

    def add_lvalue(self, lvalue: Expression | None) -> None:
        if isinstance(lvalue, NameExpr):
            if lvalue.node is not None:
                self.symbols.add(lvalue.node)
        elif isinstance(lvalue, (TupleExpr, ListExpr)):
            for item in lvalue.items:
                self.add_lvalue(item)
        elif isinstance(lvalue, StarExpr):
            self.add_lvalue(lvalue.expr)

    def visit_assignment_stmt(self, o: AssignmentStmt) -> None:
        for lvalue in o.lvalues:
            self.add_lvalue(lvalue)
        super().visit_assignment_stmt(o)

    def visit_operator_assignment_stmt(self, o: OperatorAssignmentStmt) -> None:
        self.add_lvalue(o.lvalue)
        super().visit_operator_assignment_stmt(o)

    def visit_assignment_expr(self, o: AssignmentExpr) -> None:
        self.add_lvalue(o.target)
        super().visit_assignment_expr(o)

    def visit_for_stmt(self, o: ForStmt) -> None:
        self.add_lvalue(o.index)
        super().visit_for_stmt(o)

    def visit_with_stmt(self, o: WithStmt) -> None:
        for target in o.target:
            self.add_lvalue(target)
        super().visit_with_stmt(o)

    def visit_try_stmt(self, o: TryStmt) -> None:
        for var in o.vars:
            self.add_lvalue(var)
        super().visit_try_stmt(o)

    def visit_del_stmt(self, o: DelStmt) -> None:
        self.add_lvalue(o.expr)
        super().visit_del_stmt(o)

    def visit_as_pattern(self, o: AsPattern) -> None:
        self.add_lvalue(o.name)
        super().visit_as_pattern(o)

    def visit_starred_pattern(self, o: StarredPattern) -> None:
        self.add_lvalue(o.capture)
        super().visit_starred_pattern(o)

    def visit_mapping_pattern(self, o: MappingPattern) -> None:
        self.add_lvalue(o.rest)
        super().visit_mapping_pattern(o)


def accept_unaliased(
    builder: IRBuilder, expr: Expression, reassigned: AbstractSet[SymbolNode]
) -> Value:
    """Evaluate an expression whose value is read again later.

    If the value is the register of a local variable in "reassigned", copy it to a new
    register, so that assigning to the variable doesn't change the value read later.
    Examples are the iterable of a specialized loop ("for x in a: a = []") and the
    subject of a match statement ("match x: case [x, y]: ...").
    """
    return copy_if_reassigned(builder, builder.accept(expr), reassigned, expr.line)


def copy_if_reassigned(
    builder: IRBuilder, value: Value, reassigned: AbstractSet[SymbolNode], line: int
) -> Value:
    """Copy value to a new register if it's the register of a reassigned local variable."""
    if isinstance(value, Register):
        for symbol in reassigned:
            target = builder.symtables[-1].get(symbol)
            if isinstance(target, AssignmentTargetRegister) and target.register is value:
                copy = Register(value.type)
                builder.assign(copy, value, line)
                return copy
    return value


def make_for_loop_generator(
    builder: IRBuilder,
    index: Lvalue,
    expr: Expression,
    body_block: BasicBlock,
    loop_exit: BasicBlock,
    line: int,
    is_async: bool = False,
    nested: bool = False,
    reassigned: AbstractSet[SymbolNode] = frozenset(),
) -> ForGenerator:
    """Return helper object for generating a for loop over an iterable.

    If "nested" is True, this is a nested iterator such as "e" in "enumerate(e)".

    "reassigned" contains the local variables that the loop may assign to
    (see accept_unaliased).
    """

    # Do an async loop if needed. async is always generic
    if is_async:
        expr_reg = builder.accept(expr)
        async_obj = ForAsyncIterable(builder, index, body_block, loop_exit, line, nested)
        item_type = builder._analyze_iterable_item_type(expr)
        item_rtype = builder.type_to_rtype(item_type)
        async_obj.init(expr_reg, item_rtype)
        return async_obj

    rtyp = builder.node_type(expr)
    if is_indexed_sequence_rprimitive(rtyp) or isinstance(rtyp, RVec):
        # Special case "for x in <seq>" for concrete sequence types.
        expr_reg = accept_unaliased(builder, expr, reassigned)
        target_type = builder.get_sequence_type(expr)

        for_list = ForSequence(builder, index, body_block, loop_exit, line, nested)
        for_list.init(expr_reg, target_type, reverse=False)
        return for_list

    if is_dict_rprimitive(rtyp):
        # Special case "for k in <dict>".
        expr_reg = accept_unaliased(builder, expr, reassigned)
        target_type = builder.get_dict_key_type(expr)

        for_dict = ForDictionaryKeys(builder, index, body_block, loop_exit, line, nested)
        for_dict.init(expr_reg, target_type)
        return for_dict

    if isinstance(expr, CallExpr) and isinstance(expr.callee, RefExpr):
        if (
            is_range_ref(expr.callee)
            and (
                len(expr.args) <= 2
                or (len(expr.args) == 3 and builder.extract_int(expr.args[2]) is not None)
            )
            and set(expr.arg_kinds) == {ARG_POS}
        ):
            # Special case "for x in range(...)".
            # We support the 3 arg form but only for int literals, since it doesn't
            # seem worth the hassle of supporting dynamically determining which
            # direction of comparison to do.
            if len(expr.args) == 1:
                start_reg: Value = Integer(0)
                end_reg = accept_unaliased(builder, expr.args[0], reassigned)
            else:
                start_reg = builder.accept(expr.args[0])
                end_reg = accept_unaliased(builder, expr.args[1], reassigned)
            if len(expr.args) == 3:
                step = builder.extract_int(expr.args[2])
                assert step is not None
                if step == 0:
                    builder.error("range() step can't be zero", expr.args[2].line)
            else:
                step = 1

            for_range = ForRange(builder, index, body_block, loop_exit, line, nested)
            for_range.init(start_reg, end_reg, step)
            return for_range

        elif (
            expr.callee.fullname == "builtins.enumerate"
            and len(expr.args) == 1
            and expr.arg_kinds == [ARG_POS]
            and isinstance(index, TupleExpr)
            and len(index.items) == 2
        ):
            # Special case "for i, x in enumerate(y)".
            lvalue1 = index.items[0]
            lvalue2 = index.items[1]
            for_enumerate = ForEnumerate(builder, index, body_block, loop_exit, line, nested)
            for_enumerate.init(lvalue1, lvalue2, expr.args[0], reassigned)
            return for_enumerate

        elif (
            expr.callee.fullname == "builtins.zip"
            and len(expr.args) >= 2
            and set(expr.arg_kinds) == {ARG_POS}
            and isinstance(index, TupleExpr)
            and len(index.items) == len(expr.args)
        ):
            # Special case "for x, y in zip(a, b)".
            for_zip = ForZip(builder, index, body_block, loop_exit, line, nested)
            for_zip.init(index.items, expr.args, reassigned)
            return for_zip

        if (
            expr.callee.fullname == "builtins.reversed"
            and len(expr.args) == 1
            and expr.arg_kinds == [ARG_POS]
            and is_indexed_sequence_rprimitive(builder.node_type(expr.args[0]))
        ):
            # Special case "for x in reversed(<list>)".
            expr_reg = accept_unaliased(builder, expr.args[0], reassigned)
            target_type = builder.get_sequence_type(expr)

            for_list = ForSequence(builder, index, body_block, loop_exit, line, nested)
            for_list.init(expr_reg, target_type, reverse=True)
            return for_list
    if isinstance(expr, CallExpr) and isinstance(expr.callee, MemberExpr) and not expr.args:
        # Special cases for dictionary iterator methods, like dict.items().
        rtype = builder.node_type(expr.callee.expr)
        if is_dict_rprimitive(rtype) and expr.callee.name in ("keys", "values", "items"):
            expr_reg = accept_unaliased(builder, expr.callee.expr, reassigned)
            for_dict_type: type[ForGenerator] | None = None
            if expr.callee.name == "keys":
                target_type = builder.get_dict_key_type(expr.callee.expr)
                for_dict_type = ForDictionaryKeys
            elif expr.callee.name == "values":
                target_type = builder.get_dict_value_type(expr.callee.expr)
                for_dict_type = ForDictionaryValues
            else:
                target_type = builder.get_dict_item_type(expr.callee.expr)
                for_dict_type = ForDictionaryItems
            for_dict_gen = for_dict_type(builder, index, body_block, loop_exit, line, nested)
            for_dict_gen.init(expr_reg, target_type)
            return for_dict_gen

    iterable_expr_reg: Value | None = None
    if isinstance(expr, SetExpr):
        # Special case "for x in <set literal>".
        from mypyc.irbuild.expression import precompute_set_literal

        set_literal = precompute_set_literal(builder, expr)
        if set_literal is not None:
            iterable_expr_reg = set_literal

    # Default to a generic for loop.
    if iterable_expr_reg is None:
        iterable_expr_reg = builder.accept(expr)

    it = iterable_expr_reg.type
    for_obj: ForNativeGenerator | ForIterable
    if isinstance(it, RInstance) and it.class_ir.has_method(GENERATOR_HELPER_NAME):
        # Directly call generator object methods if iterating over a native generator.
        for_obj = ForNativeGenerator(builder, index, body_block, loop_exit, line, nested)
    else:
        # Generic implementation that works of arbitrary iterables.
        for_obj = ForIterable(builder, index, body_block, loop_exit, line, nested)
    item_type = builder._analyze_iterable_item_type(expr)
    item_rtype = builder.type_to_rtype(item_type)
    for_obj.init(iterable_expr_reg, item_rtype)
    return for_obj


class ForGenerator:
    """Abstract base class for generating for loops."""

    def __init__(
        self,
        builder: IRBuilder,
        index: Lvalue,
        body_block: BasicBlock,
        loop_exit: BasicBlock,
        line: int,
        nested: bool,
    ) -> None:
        self.builder = builder
        self.index = index
        self.body_block = body_block
        self.line = line
        self.nested = nested
        # Some for loops need a cleanup block that we execute at exit. We
        # create a cleanup block if needed. However, if we are generating a for
        # loop for a nested iterator, such as "e" in "enumerate(e)", the
        # outermost generator should generate the cleanup block -- we don't
        # need to do it here.
        if self.need_cleanup() and not nested:
            # Create a new block to handle cleanup after loop exit.
            self.loop_exit = BasicBlock()
        else:
            # Just use the existing loop exit block.
            self.loop_exit = loop_exit

    def need_cleanup(self) -> bool:
        """If this returns true, we need post-loop cleanup."""
        return False

    def add_cleanup(self, exit_block: BasicBlock) -> None:
        """Add post-loop cleanup, if needed."""
        if self.need_cleanup():
            self.builder.activate_block(self.loop_exit)
            self.gen_cleanup()
            self.builder.goto(exit_block)

    def gen_condition(self) -> None:
        """Generate check for loop exit (e.g. exhaustion of iteration)."""

    def begin_body(self) -> None:
        """Generate ops at the beginning of the body (if needed)."""

    def gen_step(self) -> None:
        """Generate stepping to the next item (if needed)."""

    def gen_cleanup(self) -> None:
        """Generate post-loop cleanup (if needed)."""

    def load_len(self, expr: Value) -> Value:
        """A helper to get collection length, used by several subclasses."""
        return self.builder.builder.builtin_len(
            self.builder.read(expr, self.line), self.line, use_pyssize_t=True
        )


class ForIterable(ForGenerator):
    """Generate IR for a for loop over an arbitrary iterable (the general case)."""

    def need_cleanup(self) -> bool:
        # Create a new cleanup block for when the loop is finished.
        return True

    def init(self, expr_reg: Value, target_type: RType) -> None:
        # Define a target containing the iterator used by the for-loop. The generator spill
        # transform will promote it to the private generator frame if needed.
        builder = self.builder
        iter_reg = builder.primitive_op(iter_op, [expr_reg], self.line)
        self.iter_target = iter_reg
        self.target_type = target_type

    def gen_condition(self) -> None:
        # We call __next__ on the iterator and check to see if the return value
        # is NULL, which signals either the end of the Iterable being traversed
        # or an exception being raised. Note that Branch.IS_ERROR checks only
        # for NULL (an exception does not necessarily have to be raised).
        builder = self.builder
        line = self.line
        self.next_reg = builder.call_c(next_op, [builder.read(self.iter_target, line)], line)
        builder.add(Branch(self.next_reg, self.loop_exit, self.body_block, Branch.IS_ERROR))

    def begin_body(self) -> None:
        # Assign the value obtained from __next__ to the
        # lvalue so that it can be referenced by code in the body of the loop.
        builder = self.builder
        line = self.line
        # We unbox here so that iterating with tuple unpacking generates a tuple based
        # unpack instead of an iterator based one.
        next_reg = builder.coerce(self.next_reg, self.target_type, line)
        builder.assign(builder.get_assignment_target(self.index), next_reg, line)

    def gen_step(self) -> None:
        # Nothing to do here, since we get the next item as part of gen_condition().
        pass

    def gen_cleanup(self) -> None:
        # We set the branch to go here if the conditional evaluates to true. If
        # an exception was raised during the loop, then err_reg will be set to
        # True. If no_err_occurred_op returns False, then the exception will be
        # propagated using the ERR_FALSE flag.
        self.builder.call_c(no_err_occurred_op, [], self.line)


class ForNativeGenerator(ForGenerator):
    """Generate IR for a for loop over a native generator."""

    def init(self, expr_reg: Value, target_type: RType) -> None:
        # The generator expression is also the iterator. The generator spill transform will
        # promote it to the private generator frame if needed.
        self.iter_target = expr_reg
        self.target_type = target_type

    def gen_condition(self) -> None:
        builder = self.builder
        line = self.line
        self.return_value = Register(object_rprimitive)
        err = builder.add(LoadErrorValue(object_rprimitive, undefines=True))
        builder.assign(self.return_value, err, line)

        # Call generated generator helper method, passing a PyObject ** as the final
        # argument that will be used to store the return value in the return value
        # register. We ignore the return value but the presence of a return value
        # indicates that the generator has finished. This is faster than raising
        # and catching StopIteration, which is the non-native way of doing this.
        ptr = builder.add(LoadAddress(object_pointer_rprimitive, self.return_value))
        nn = builder.none_object()
        helper_call = MethodCall(
            builder.read(self.iter_target, line),
            GENERATOR_HELPER_NAME,
            [nn, nn, nn, nn, ptr],
            line,
        )
        # We provide custom handling for error values.
        helper_call.error_kind = ERR_NEVER

        self.next_reg = builder.add(helper_call)
        stop_block = BasicBlock()
        builder.add(Branch(self.next_reg, stop_block, self.body_block, Branch.IS_ERROR))

        # The generator has stopped. If it didn't set the return value, it raised an
        # exception that we need to propagate. Check this here rather than when the loop
        # exits, since in zip() another iterator can end the loop while the generator
        # is suspended, and the return value is NULL then too.
        builder.activate_block(stop_block)
        builder.primitive_op(propagate_if_error_op, [self.return_value], line)
        builder.goto(self.loop_exit)

    def begin_body(self) -> None:
        # Assign the value obtained from the generator helper method to the
        # lvalue so that it can be referenced by code in the body of the loop.
        builder = self.builder
        line = self.line
        # We unbox here so that iterating with tuple unpacking generates a tuple based
        # unpack instead of an iterator based one.
        next_reg = builder.coerce(self.next_reg, self.target_type, line)
        builder.assign(builder.get_assignment_target(self.index), next_reg, line)

    def gen_step(self) -> None:
        # Nothing to do here, since we get the next item as part of gen_condition().
        pass


class ForAsyncIterable(ForGenerator):
    """Generate IR for an async for loop."""

    def init(self, expr_reg: Value, target_type: RType) -> None:
        # Define a target containing the iterator used by the for-loop. The generator spill
        # transform will promote it to the private generator frame if needed.
        builder = self.builder
        iter_reg = builder.call_c(aiter_op, [expr_reg], self.line)
        self.iter_target = iter_reg
        self.target_type = target_type
        self.stop_reg = Register(bool_rprimitive)

    def gen_condition(self) -> None:
        # This does the test and fetches the next value
        # try:
        #     TARGET = await type(iter).__anext__(iter)
        #     stop = False
        # except StopAsyncIteration:
        #     stop = True
        #
        # What a pain.
        # There are optimizations available here if we punch through some abstractions.

        from mypyc.irbuild.statement import emit_await, transform_try_except

        builder = self.builder
        line = self.line

        def except_match() -> Value:
            return builder.add(
                LoadGlobal(stop_async_iteration_op.type, stop_async_iteration_op.src, line)
            )

        def try_body() -> None:
            awaitable = builder.call_c(anext_op, [builder.read(self.iter_target, line)], line)
            self.next_reg = emit_await(builder, awaitable, line)
            builder.assign(self.stop_reg, builder.false(), line)

        def except_body() -> None:
            builder.assign(self.stop_reg, builder.true(), line)

        transform_try_except(
            builder, try_body, [((except_match, line), None, except_body)], None, line
        )

        builder.add(Branch(self.stop_reg, self.loop_exit, self.body_block, Branch.BOOL))

    def begin_body(self) -> None:
        # Assign the value obtained from await __anext__ to the
        # lvalue so that it can be referenced by code in the body of the loop.
        builder = self.builder
        line = self.line
        # We unbox here so that iterating with tuple unpacking generates a tuple based
        # unpack instead of an iterator based one.
        next_reg = builder.coerce(self.next_reg, self.target_type, line)
        builder.assign(builder.get_assignment_target(self.index), next_reg, line)

    def gen_step(self) -> None:
        # Nothing to do here, since we get the next item as part of gen_condition().
        pass


def unsafe_index(builder: IRBuilder, target: Value, index: Value, line: int) -> Value:
    """Emit a potentially unsafe index into a target."""
    # This doesn't really fit nicely into any of our data-driven frameworks
    # since we want to use __getitem__ if we don't have an unsafe version,
    # so we just check manually.
    if is_list_rprimitive(target.type):
        if not builder.options.target_python.free_threaded:
            return builder.primitive_op(list_get_item_unsafe_op, [target, index], line)
        else:
            return builder.primitive_op(list_get_item_int64_op, [target, index], line)
    elif is_tuple_rprimitive(target.type):
        return builder.call_c(tuple_get_item_unsafe_op, [target, index], line)
    elif is_str_rprimitive(target.type):
        return builder.call_c(str_get_item_unsafe_op, [target, index], line)
    elif isinstance(target.type, RVec):
        return vec_get_item_unsafe(builder.builder, target, index, line)
    else:
        return builder.gen_method_call(target, "__getitem__", [index], None, line)


class ForSequence(ForGenerator):
    """Generate optimized IR for a for loop over a sequence.

    Supports iterating in both forward and reverse.
    """

    length_reg: Value | None

    def init(
        self, expr_reg: Value, target_type: RType, reverse: bool, length: Value | None = None
    ) -> None:
        assert is_sequence_rprimitive(expr_reg.type) or isinstance(expr_reg.type, RVec), (
            expr_reg,
            expr_reg.type,
        )
        builder = self.builder
        # Record a Value indicating the length of the sequence, if known at compile time.
        self.length = length
        self.reverse = reverse
        # The generator spill transform will promote loop state to the private generator frame
        # if needed.
        self.expr_target = expr_reg
        if is_immutable_rprimitive(expr_reg.type):
            # If the expression is an immutable type, we can load the length just once.
            self.length_reg = self.length or self.load_len(self.expr_target)
        else:
            # Otherwise, even if the length is known, we must recalculate the length
            # at every iteration for compatibility with python semantics.
            self.length_reg = None
        if not reverse:
            index_reg: Value = Integer(0, c_pyssize_t_rprimitive)
        else:
            if self.length_reg is not None:
                len_val = builder.read(self.length_reg, self.line)
            else:
                len_val = self.load_len(self.expr_target)
            index_reg = builder.builder.int_sub(len_val, 1)
        self.index_target = builder.ensure_register(index_reg)
        self.target_type = target_type
        # On free-threaded builds another thread could shrink a list after the length
        # check, so the item read can find that the index is out of range. Stop the loop
        # in that case, like the list iterator.
        self.item_may_be_missing = (
            is_list_rprimitive(expr_reg.type) and builder.options.target_python.free_threaded
        )

    def gen_condition(self) -> None:
        builder = self.builder
        line = self.line
        if self.reverse:
            # If we are iterating in reverse order, we obviously need
            # to check that the index is still positive. Somewhat less
            # obviously we still need to check against the length,
            # since it could shrink out from under us.
            comparison = builder.binary_op(
                builder.read(self.index_target, line), Integer(0), ">=", line
            )
            second_check = BasicBlock()
            builder.add_bool_branch(comparison, second_check, self.loop_exit)
            builder.activate_block(second_check)
        if self.length_reg is None:
            # For compatibility with python semantics we recalculate the length
            # at every iteration.
            len_reg = self.load_len(self.expr_target)
        else:
            # (unless input is immutable type).
            len_reg = builder.read(self.length_reg, line)
        comparison = builder.binary_op(builder.read(self.index_target, line), len_reg, "<", line)
        if self.reads_item_in_condition():
            # In zip() or enumerate(), read the item right after the length check, as
            # the sequence's iterator would. Other iterators may be advanced and other
            # loop targets assigned before our begin_body(), and either could shrink
            # the sequence. If the item may be missing, also stop the loop here.
            read_block = BasicBlock()
            builder.add_bool_branch(comparison, read_block, self.loop_exit)
            builder.activate_block(read_block)
            self.next_reg = self.read_item()
            if self.item_may_be_missing:
                builder.add(
                    Branch(self.next_reg, self.loop_exit, self.body_block, Branch.IS_ERROR)
                )
            else:
                builder.goto(self.body_block)
        else:
            builder.add_bool_branch(comparison, self.body_block, self.loop_exit)

    def reads_item_in_condition(self) -> bool:
        return self.nested or self.item_may_be_missing

    def read_item(self) -> Value:
        builder = self.builder
        line = self.line
        if self.item_may_be_missing:
            return builder.call_c(
                list_get_item_or_null_op,
                [builder.read(self.expr_target, line), builder.read(self.index_target, line)],
                line,
            )
        return unsafe_index(
            builder,
            builder.read(self.expr_target, line),
            builder.read(self.index_target, line),
            line,
        )

    def begin_body(self) -> None:
        builder = self.builder
        line = self.line
        # Read the next list item, unless gen_condition() already did.
        value_box = self.next_reg if self.reads_item_in_condition() else self.read_item()
        # We coerce to the type of list elements here so that
        # iterating with tuple unpacking generates a tuple based
        # unpack instead of an iterator based one.
        builder.assign(
            builder.get_assignment_target(self.index),
            builder.coerce(value_box, self.target_type, line),
            line,
        )

    def gen_step(self) -> None:
        # Step to the next item.
        builder = self.builder
        line = self.line
        step = 1 if not self.reverse else -1
        add = builder.builder.int_add(builder.read(self.index_target, line), step)
        builder.assign(self.index_target, add, line)


class ForDictionaryCommon(ForGenerator):
    """Generate optimized IR for a for loop over dictionary keys/values.

    The logic is pretty straightforward, we use PyDict_Next() API wrapped in
    a tuple, so that we can modify only a single register. The layout of the tuple:
      * f0: are there more items (bool)
      * f1: current offset (int)
      * f2: next key (object)
      * f3: next value (object)
    For more info see https://docs.python.org/3/c-api/dict.html#c.PyDict_Next.

    Note that for subclasses we fall back to generic PyObject_GetIter() logic,
    since they may override some iteration methods in subtly incompatible manner.
    The fallback logic is implemented in CPy.h via dynamic type check.
    """

    dict_next_op: ClassVar[CFunctionDescription]
    dict_iter_op: ClassVar[CFunctionDescription]

    def need_cleanup(self) -> bool:
        # Technically, a dict subclass can raise an unrelated exception
        # in __next__(), so we need this.
        return True

    def init(self, expr_reg: Value, target_type: RType) -> None:
        builder = self.builder
        self.target_type = target_type

        # The generator spill transform will promote loop state that crosses a yield.
        self.expr_target = expr_reg
        offset = Integer(0)
        self.offset_target = builder.ensure_register(offset)
        self.size = self.load_len(self.expr_target)

        # For dict class (not a subclass) this is the dictionary itself.
        iter_reg = builder.call_c(self.dict_iter_op, [expr_reg], self.line)
        self.iter_target = iter_reg

    def gen_condition(self) -> None:
        """Get next key/value pair, set new offset, and check if we should continue."""
        builder = self.builder
        line = self.line
        self.next_tuple = self.builder.call_c(
            self.dict_next_op,
            [builder.read(self.iter_target, line), builder.read(self.offset_target, line)],
            line,
        )

        # Do this here instead of in gen_step() to minimize variables in environment.
        new_offset = builder.add(TupleGet(self.next_tuple, 1, line))
        builder.assign(self.offset_target, new_offset, line)

        should_continue = builder.add(TupleGet(self.next_tuple, 0, line))
        builder.add(Branch(should_continue, self.body_block, self.loop_exit, Branch.BOOL))

    def gen_step(self) -> None:
        """Check that dictionary didn't change size during iteration.

        Raise RuntimeError if it is not the case to match CPython behavior.
        """
        builder = self.builder
        line = self.line
        # Technically, we don't need a new primitive for this, but it is simpler.
        builder.call_c(
            dict_check_size_op,
            [builder.read(self.expr_target, line), builder.read(self.size, line)],
            line,
        )

    def gen_cleanup(self) -> None:
        # Same as for generic ForIterable.
        self.builder.call_c(no_err_occurred_op, [], self.line)


class ForDictionaryKeys(ForDictionaryCommon):
    """Generate optimized IR for a for loop over dictionary keys."""

    dict_next_op = dict_next_key_op
    dict_iter_op = dict_key_iter_op

    def begin_body(self) -> None:
        builder = self.builder
        line = self.line

        # Key is stored at the third place in the tuple.
        key = builder.add(TupleGet(self.next_tuple, 2, line))
        builder.assign(
            builder.get_assignment_target(self.index),
            builder.coerce(key, self.target_type, line),
            line,
        )


class ForDictionaryValues(ForDictionaryCommon):
    """Generate optimized IR for a for loop over dictionary values."""

    dict_next_op = dict_next_value_op
    dict_iter_op = dict_value_iter_op

    def begin_body(self) -> None:
        builder = self.builder
        line = self.line

        # Value is stored at the third place in the tuple.
        value = builder.add(TupleGet(self.next_tuple, 2, line))
        builder.assign(
            builder.get_assignment_target(self.index),
            builder.coerce(value, self.target_type, line),
            line,
        )


class ForDictionaryItems(ForDictionaryCommon):
    """Generate optimized IR for a for loop over dictionary items."""

    dict_next_op = dict_next_item_op
    dict_iter_op = dict_item_iter_op

    def begin_body(self) -> None:
        builder = self.builder
        line = self.line

        key = builder.add(TupleGet(self.next_tuple, 2, line))
        value = builder.add(TupleGet(self.next_tuple, 3, line))

        # Coerce just in case e.g. key is itself a tuple to be unpacked.
        assert isinstance(self.target_type, RTuple), self.target_type
        key = builder.coerce(key, self.target_type.types[0], line)
        value = builder.coerce(value, self.target_type.types[1], line)

        target = builder.get_assignment_target(self.index)
        if isinstance(target, AssignmentTargetTuple):
            # Simpler code for common case: for k, v in d.items().
            if len(target.items) != 2:
                builder.error("Expected a pair for dict item iteration", line)
            builder.assign(target.items[0], key, line)
            builder.assign(target.items[1], value, line)
        else:
            rvalue = builder.add(TupleSet([key, value], line))
            builder.assign(target, rvalue, line)


class ForRange(ForGenerator):
    """Generate optimized IR for a for loop over an integer range."""

    def init(self, start_reg: Value, end_reg: Value, step: int) -> None:
        builder = self.builder
        start_reg = self.convert_arg(start_reg)
        end_reg = self.convert_arg(end_reg)
        self.start_reg = start_reg
        self.end_reg = end_reg
        self.step = step
        self.end_target = end_reg
        if (
            is_short_int_rprimitive(start_reg.type)
            and is_short_int_rprimitive(end_reg.type)
            and not short_int_range_step_may_overflow(end_reg, step)
        ):
            index_type: RType = short_int_rprimitive
        elif is_fixed_width_rtype(end_reg.type):
            index_type = end_reg.type
        else:
            index_type = int_rprimitive
        index_reg = Register(index_type, line=self.line)
        builder.assign(index_reg, start_reg, self.line)
        self.index_reg = index_reg

    def convert_arg(self, value: Value) -> Value:
        """Convert a range() argument to an int using __index__, like range() does."""
        if (
            is_tagged(value.type)
            or is_fixed_width_rtype(value.type)
            or is_bool_or_bit_rprimitive(value.type)
        ):
            return value
        if (
            isinstance(value.type, RInstance)
            and value.type.class_ir.is_ext_class
            and value.type.class_ir.has_method("__index__")
        ):
            # Directly call the __index__ method on native classes that have it.
            index = self.builder.gen_method_call(value, "__index__", [], int_rprimitive, self.line)
        else:
            index = self.builder.call_c(index_op, [value], self.line)
        return self.builder.coerce(index, int_rprimitive, self.line)

    def gen_condition(self) -> None:
        builder = self.builder
        line = self.line
        # Add loop condition check.
        cmp = "<" if self.step > 0 else ">"
        comparison = builder.binary_op(
            builder.read(self.index_reg, line), builder.read(self.end_target, line), cmp, line
        )
        builder.add_bool_branch(comparison, self.body_block, self.loop_exit)

    def begin_body(self) -> None:
        # Update the user-visible loop variable at the start of the body,
        # after the condition check passes. This ensures the variable isn't
        # assigned if the range is empty, and isn't "overshot" when the loop
        # exits (matching CPython semantics).
        builder = self.builder
        line = self.line
        builder.assign(
            builder.get_assignment_target(self.index), builder.read(self.index_reg, line), line
        )

    def gen_step(self) -> None:
        builder = self.builder
        line = self.line
        index_type = self.index_reg.type
        index = builder.read(self.index_reg, line)

        # Increment index register. If the range is known to fit in short ints, use
        # short ints (init() has checked that the step can't overflow).
        if is_short_int_rprimitive(index_type):
            new_val = builder.int_op(
                short_int_rprimitive, index, Integer(self.step), IntOp.ADD, line
            )
        elif is_fixed_width_rtype(index_type):
            self.gen_fixed_width_overflow_check(index, index_type)
            if self.step < 0 and not index_type.is_signed:
                # A negative step isn't a valid unsigned value, so subtract its magnitude.
                # Signed types add the step, since its magnitude may not fit (-128 for i8).
                new_val = builder.binary_op(index, Integer(-self.step), "-", line)
            else:
                new_val = builder.binary_op(index, Integer(self.step), "+", line)
        else:
            # Tagged int arithmetic can't overflow. The step may not fit in a short int.
            new_val = builder.binary_op(index, builder.load_int(self.step, line), "+", line)
        builder.assign(self.index_reg, new_val, line)

    def gen_fixed_width_overflow_check(self, index: Value, index_type: RPrimitive) -> None:
        """Exit the loop if stepping a native int index would overflow.

        If index + step doesn't fit in the index type, it's past the end of the range,
        so the loop is done. A step of 1 or -1 can't overflow, since index < end (or
        index > end) holds here.
        """
        step = self.step
        if step in (1, -1):
            return
        lo, hi = native_int_bounds(index_type)
        end = self.end_target
        # Overflow if index > hi - step (or index < lo - step, if the step is negative)
        limit = (hi if step > 0 else lo) - step
        if not lo <= limit <= hi:
            # The step doesn't fit in the index type. This is reported as an error elsewhere.
            return
        if isinstance(end, Integer) and not range_step_may_overflow(
            end.numeric_value(), step, lo, hi
        ):
            return
        if step > 0:
            op = ComparisonOp.SGT if index_type.is_signed else ComparisonOp.UGT
        else:
            op = ComparisonOp.SLT if index_type.is_signed else ComparisonOp.ULT
        builder = self.builder
        line = self.line
        overflow = builder.add(ComparisonOp(index, Integer(limit, index_type, line), op, line))
        ok = BasicBlock()
        builder.add(Branch(overflow, self.loop_exit, ok, Branch.BOOL, rare=True))
        builder.activate_block(ok)


def short_int_range_step_may_overflow(end: Value, step: int) -> bool:
    """Could index + step overflow a short int in a short_int range loop?

    Apart from literals, short_int values are lengths, counts and similar values, which
    are far from the short int limits. Assume that the magnitude of a non-literal end
    value is at most MAX_SHORT_INT // 2. The check is exact for a literal end.
    """
    if not MIN_SHORT_INT <= step <= MAX_SHORT_INT:
        return True
    if isinstance(end, Integer):
        end_value = end.numeric_value()
    else:
        end_value = MAX_SHORT_INT // 2 if step > 0 else -(MAX_SHORT_INT // 2)
    return range_step_may_overflow(end_value, step, MIN_SHORT_INT, MAX_SHORT_INT)


def range_step_may_overflow(end: int, step: int, lo: int, hi: int) -> bool:
    """Could index + step fall outside [lo, hi] for an index in range(..., end, step)?

    The step is only taken when index < end (or index > end, if the step is negative).
    """
    last = end - 1 if step > 0 else end + 1
    return not lo <= last + step <= hi


class ForInfiniteCounter(ForGenerator):
    """Generate optimized IR for a for loop counting from 0 to infinity."""

    def init(self) -> None:
        builder = self.builder
        # Create a register to store the state of the loop index and
        # initialize this register to 0.
        zero = Integer(0)
        self.index_reg = builder.ensure_register(zero)

    def gen_step(self) -> None:
        builder = self.builder
        line = self.line
        # We can safely assume that the integer is short, since we are not going to wrap
        # around a 63-bit integer.
        # NOTE: This would be questionable if short ints could be 32 bits.
        new_val = builder.int_op(
            short_int_rprimitive, builder.read(self.index_reg, line), Integer(1), IntOp.ADD, line
        )
        builder.assign(self.index_reg, new_val, line)

    def begin_body(self) -> None:
        builder = self.builder
        line = self.line
        builder.assign(
            builder.get_assignment_target(self.index), builder.read(self.index_reg, line), line
        )


class ForEnumerate(ForGenerator):
    """Generate optimized IR for a for loop of form "for i, x in enumerate(it)"."""

    def need_cleanup(self) -> bool:
        # The wrapped for loop might need cleanup. This might generate a
        # redundant cleanup block, but that's okay.
        return True

    def init(
        self,
        index1: Lvalue,
        index2: Lvalue,
        expr: Expression,
        reassigned: AbstractSet[SymbolNode] = frozenset(),
    ) -> None:
        # Count from 0 to infinity (for the index lvalue).
        self.index_gen = ForInfiniteCounter(
            self.builder, index1, self.body_block, self.loop_exit, self.line, nested=True
        )
        self.index_gen.init()
        # Iterate over the actual iterable.
        self.main_gen = make_for_loop_generator(
            self.builder,
            index2,
            expr,
            self.body_block,
            self.loop_exit,
            self.line,
            nested=True,
            reassigned=reassigned,
        )

    def gen_condition(self) -> None:
        # No need for a check for the index generator, since it's unconditional.
        self.main_gen.gen_condition()

    def begin_body(self) -> None:
        self.index_gen.begin_body()
        self.main_gen.begin_body()

    def gen_step(self) -> None:
        self.index_gen.gen_step()
        self.main_gen.gen_step()

    def gen_cleanup(self) -> None:
        self.index_gen.gen_cleanup()
        self.main_gen.gen_cleanup()


class ForZip(ForGenerator):
    """Generate IR for a for loop of form `for x, ... in zip(a, ...)`."""

    def need_cleanup(self) -> bool:
        # The wrapped for loops might need cleanup. We might generate a
        # redundant cleanup block, but that's okay.
        return True

    def init(
        self,
        indexes: list[Lvalue],
        exprs: list[Expression],
        reassigned: AbstractSet[SymbolNode] = frozenset(),
    ) -> None:
        assert len(indexes) == len(exprs)
        # Condition check will require multiple basic blocks, since there will be
        # multiple conditions to check.
        self.cond_blocks = [BasicBlock() for _ in range(len(indexes) - 1)] + [self.body_block]
        self.gens: list[ForGenerator] = []
        for index, expr, next_block in zip(indexes, exprs, self.cond_blocks):
            gen = make_for_loop_generator(
                self.builder,
                index,
                expr,
                next_block,
                self.loop_exit,
                self.line,
                nested=True,
                reassigned=reassigned,
            )
            self.gens.append(gen)

    def gen_condition(self) -> None:
        for i, gen in enumerate(self.gens):
            gen.gen_condition()
            if i < len(self.gens) - 1:
                self.builder.activate_block(self.cond_blocks[i])

    def begin_body(self) -> None:
        for gen in self.gens:
            gen.begin_body()

    def gen_step(self) -> None:
        for gen in self.gens:
            gen.gen_step()

    def gen_cleanup(self) -> None:
        for gen in self.gens:
            gen.gen_cleanup()


def get_expr_length(builder: IRBuilder, expr: Expression) -> int | None:
    folded = constant_fold_expr(builder, expr)
    if isinstance(folded, (str, bytes)):
        return len(folded)
    elif isinstance(expr, (ListExpr, TupleExpr)):
        # if there are no star expressions, or we know the length of them,
        # we know the length of the expression
        stars = [get_expr_length(builder, i) for i in expr.items if isinstance(i, StarExpr)]
        if None not in stars:
            other = sum(not isinstance(i, StarExpr) for i in expr.items)
            return other + sum(stars)  # type: ignore [arg-type]
    elif isinstance(expr, StarExpr):
        return get_expr_length(builder, expr.expr)
    elif (
        isinstance(expr, RefExpr)
        and isinstance(expr.node, Var)
        and expr.node.is_final
        and isinstance(expr.node.final_value, str)
        and expr.node.has_explicit_value
    ):
        return len(expr.node.final_value)
    elif (
        isinstance(expr, CallExpr)
        and isinstance(callee := expr.callee, NameExpr)
        and all(kind == ARG_POS for kind in expr.arg_kinds)
    ):
        fullname = callee.fullname
        if (
            fullname
            in (
                "builtins.list",
                "builtins.tuple",
                "builtins.enumerate",
                "builtins.sorted",
                "builtins.reversed",
            )
            and len(expr.args) == 1
        ):
            return get_expr_length(builder, expr.args[0])
        elif fullname == "builtins.map" and len(expr.args) == 2:
            return get_expr_length(builder, expr.args[1])
        elif fullname == "builtins.zip" and expr.args:
            arg_lengths = [get_expr_length(builder, arg) for arg in expr.args]
            if all(arg is not None for arg in arg_lengths):
                return min(arg_lengths)  # type: ignore [type-var]
        elif fullname == "builtins.range" and len(expr.args) <= 3:
            folded_args = [constant_fold_expr(builder, arg) for arg in expr.args]
            if all(isinstance(arg, int) for arg in folded_args):
                try:
                    return len(range(*cast(list[int], folded_args)))
                except ValueError:  # prevent crash if invalid args
                    pass

    # TODO: extend this, passing length of listcomp and genexp should have worthwhile
    # performance boost and can be (sometimes) figured out pretty easily. set and dict
    # comps *can* be done as well but will need special logic to consider the possibility
    # of key conflicts.

    # we might still be able to get the length directly from the type
    rtype = builder.node_type(expr)
    if isinstance(rtype, RTuple):
        return len(rtype.types)
    return None


def get_expr_length_value(
    builder: IRBuilder, expr: Expression, expr_reg: Value, line: int, use_pyssize_t: bool
) -> Value:
    rtype = builder.node_type(expr)
    assert is_sequence_rprimitive(rtype) or isinstance(rtype, (RTuple, RVec)), rtype
    length = get_expr_length(builder, expr)
    if length is None:
        # We cannot compute the length at compile time, so we will fetch it.
        return builder.builder.builtin_len(expr_reg, line, use_pyssize_t=use_pyssize_t)
    # The expression result is known at compile time, so we can use a constant.
    return Integer(length, c_pyssize_t_rprimitive if use_pyssize_t else short_int_rprimitive)
