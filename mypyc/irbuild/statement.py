"""Transform mypy statement ASTs to mypyc IR (Intermediate Representation).

The top-level AST transformation logic is implemented in mypyc.irbuild.visitor
and mypyc.irbuild.builder.

A few statements are transformed in mypyc.irbuild.function (yield, for example).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Sequence
from typing import Final

import mypy.nodes
from mypy.nodes import (
    ARG_NAMED,
    ARG_POS,
    AssertStmt,
    AssignmentStmt,
    AwaitExpr,
    Block,
    BreakStmt,
    ContinueStmt,
    DelStmt,
    Expression,
    ExpressionStmt,
    ForStmt,
    IfStmt,
    Import,
    ImportAll,
    ImportFrom,
    IndexExpr,
    ListExpr,
    Lvalue,
    MatchStmt,
    NameExpr,
    OperatorAssignmentStmt,
    RaiseStmt,
    ReturnStmt,
    StarExpr,
    StrExpr,
    TempNode,
    TryStmt,
    TupleExpr,
    TypeAliasStmt,
    WhileStmt,
    WithStmt,
    YieldExpr,
    YieldFromExpr,
)
from mypy.types import Instance, get_proper_type
from mypyc.common import (
    GENERATOR_HELPER_NAME,
    KEEP_ALIVE_SHORT_LIVED,
    KEEP_ALIVE_WHOLE_EXPRESSION,
    source_name_from_generator_attribute,
)
from mypyc.ir.ops import (
    ERR_NEVER,
    NAMESPACE_MODULE,
    NO_TRACEBACK_LINE_NO,
    Assign,
    BasicBlock,
    Branch,
    Call,
    Integer,
    LoadAddress,
    LoadErrorValue,
    LoadLiteral,
    LoadStatic,
    MethodCall,
    PrimitiveDescription,
    RaiseStandardError,
    Register,
    Return,
    TupleGet,
    Unborrow,
    Unreachable,
    Value,
)
from mypyc.ir.rtypes import (
    RInstance,
    RTuple,
    c_pointer_rprimitive,
    c_pyssize_t_rprimitive,
    exc_rtuple,
    is_tagged,
    lock_rprimitive,
    none_rprimitive,
    object_pointer_rprimitive,
    object_rprimitive,
)
from mypyc.irbuild.ast_helpers import is_borrow_friendly_expr, process_conditional
from mypyc.irbuild.builder import (
    IRBuilder,
    create_type_params,
    expr_has_suspend,
    find_walrus_targets,
    int_borrow_friendly_op,
)
from mypyc.irbuild.constant_fold import check_native_int_final
from mypyc.irbuild.for_helpers import find_loop_assignments, for_loop_helper
from mypyc.irbuild.generator import add_raise_exception_blocks_to_generator_class
from mypyc.irbuild.nonlocalcontrol import (
    ExceptNonlocalControl,
    FinallyNonlocalControl,
    TryFinallyNonlocalControl,
)
from mypyc.irbuild.specialize import apply_dunder_specialization
from mypyc.irbuild.targets import (
    AssignmentTarget,
    AssignmentTargetAttr,
    AssignmentTargetIndex,
    AssignmentTargetRegister,
    AssignmentTargetTuple,
)
from mypyc.primitives.exc_ops import (
    contextmanager_bind_op,
    contextmanager_enter_op,
    contextmanager_exit_exception_op,
    contextmanager_exit_normal_op,
    error_catch_op,
    exc_matches_op,
    get_exc_info_op,
    get_exc_value_op,
    keep_propagating_op,
    no_err_occurred_op,
    propagate_if_error_op,
    raise_exception_from_op,
    raise_exception_op,
    reraise_exception_op,
    restore_exc_info_op,
)
from mypyc.primitives.generic_ops import iter_op, py_delattr_op
from mypyc.primitives.librt_threading_ops import lock_acquire_op, lock_release_op
from mypyc.primitives.misc_ops import (
    coro_op,
    get_native_attrs_op,
    import_cache_replace_for_import_op,
    import_from_many_op,
    import_many_op,
    import_op,
    send_op,
    set_type_alias_compute_function_op,
    type_op,
    yield_from_except_op,
)

from .match import MatchVisitor

GenFunc = Callable[[], None]
ValueGenFunc = Callable[[], Value]


def transform_block(builder: IRBuilder, block: Block) -> None:
    if not block.is_unreachable:
        builder.block_reachable_stack.append(True)
        for stmt in block.body:
            builder.accept(stmt)
            if not builder.block_reachable_stack[-1]:
                # The rest of the block is unreachable, so skip it
                break
        builder.block_reachable_stack.pop()
    # Raise a RuntimeError if we hit a non-empty unreachable block.
    # Don't complain about empty unreachable blocks, since mypy inserts
    # those after `if MYPY`.
    elif block.body:
        builder.add(
            RaiseStandardError(
                RaiseStandardError.RUNTIME_ERROR, "Reached allegedly unreachable code!", block.line
            )
        )
        builder.add(Unreachable())


def transform_expression_stmt(builder: IRBuilder, stmt: ExpressionStmt) -> None:
    if isinstance(stmt.expr, StrExpr):
        # Docstring. Ignore
        return
    # ExpressionStmts do not need to be coerced like other Expressions, so
    # we shouldn't call builder.accept here.
    builder.expression_depth += 1
    builder.reassigned_in_expr = find_walrus_targets(stmt.expr)
    builder.expr_has_suspend = expr_has_suspend(stmt.expr)
    stmt.expr.accept(builder.visitor)
    builder.expression_depth -= 1
    builder.reassigned_in_expr = set()
    builder.expr_has_suspend = False
    builder.flush_keep_alives(stmt.line, scope=KEEP_ALIVE_SHORT_LIVED)
    builder.flush_keep_alives(stmt.line, scope=KEEP_ALIVE_WHOLE_EXPRESSION)


def transform_return_stmt(builder: IRBuilder, stmt: ReturnStmt) -> None:
    if stmt.expr:
        retval = builder.accept(stmt.expr)
    else:
        retval = builder.builder.none()
    retval = builder.coerce(retval, builder.ret_types[-1], stmt.line)
    builder.nonlocal_control[-1].gen_return(builder, retval, stmt.line)


def check_unsupported_cls_assignment(builder: IRBuilder, stmt: AssignmentStmt) -> None:
    fn = builder.fn_info
    method_args = fn.fitem.arg_names
    if fn.name != "__new__" or len(method_args) == 0:
        return

    ir = builder.get_current_class_ir()
    if ir is None or ir.inherits_python or not ir.is_ext_class:
        return

    cls_arg = method_args[0]

    def flatten(lvalues: list[Expression]) -> list[Expression]:
        flat = []
        for lvalue in lvalues:
            if isinstance(lvalue, (TupleExpr, ListExpr)):
                flat += flatten(lvalue.items)
            else:
                flat.append(lvalue)
        return flat

    lvalues = flatten(stmt.lvalues)

    for lvalue in lvalues:
        if isinstance(lvalue, NameExpr) and lvalue.name == cls_arg:
            # Disallowed because it could break the transformation of object.__new__ calls
            # inside __new__ methods.
            builder.error(
                f'Assignment to argument "{cls_arg}" in "__new__" method unsupported', stmt.line
            )


def transform_assignment_stmt(builder: IRBuilder, stmt: AssignmentStmt) -> None:
    lvalues = stmt.lvalues
    assert lvalues
    builder.disallow_class_assignments(lvalues, stmt.line)
    check_unsupported_cls_assignment(builder, stmt)
    first_lvalue = lvalues[0]
    if stmt.type and isinstance(stmt.rvalue, TempNode):
        # This is actually a variable annotation without initializer. Don't generate
        # an assignment but we need to call get_assignment_target since it adds a
        # name binding as a side effect.
        builder.get_assignment_target(first_lvalue, stmt.line)
        return

    # Special case multiple assignments like 'x, y = e1, e2'.
    if (
        isinstance(first_lvalue, (TupleExpr, ListExpr))
        and isinstance(stmt.rvalue, (TupleExpr, ListExpr))
        and len(first_lvalue.items) == len(stmt.rvalue.items)
        and all(is_simple_lvalue(item) for item in first_lvalue.items)
        and len(lvalues) == 1
    ):
        temps = []
        for right in stmt.rvalue.items:
            rvalue_reg = builder.accept(right)
            temp = Register(rvalue_reg.type)
            builder.assign(temp, rvalue_reg, stmt.line)
            temps.append(temp)
        for left, temp in zip(first_lvalue.items, temps):
            assignment_target = builder.get_assignment_target(left)
            builder.assign(assignment_target, temp, stmt.line)
        builder.flush_keep_alives(stmt.line)
        return

    # Special case indexed assignment like 'x[i] = e' if there's a specialized
    # __setitem__ for the base type. The specializer evaluates the rvalue, so do this
    # before evaluating it here.
    if len(lvalues) == 1 and isinstance(first_lvalue, IndexExpr):
        specialized = apply_dunder_specialization(
            builder,
            first_lvalue.base,
            [first_lvalue.index, stmt.rvalue],
            "__setitem__",
            first_lvalue,
        )
        if specialized is not None:
            builder.flush_keep_alives(first_lvalue.line)
            return

    line = stmt.rvalue.line
    rvalue_reg = builder.accept(stmt.rvalue)
    check_native_int_final(builder, stmt)

    if builder.non_function_scope() and stmt.is_final_def:
        builder.init_final_static(first_lvalue, rvalue_reg)

    # Special-case multiple assignments like 'x, y = expr' to reduce refcount ops.
    if (
        isinstance(first_lvalue, (TupleExpr, ListExpr))
        and isinstance(rvalue_reg.type, RTuple)
        and len(rvalue_reg.type.types) == len(first_lvalue.items)
        and len(lvalues) == 1
        and all(is_simple_lvalue(item) for item in first_lvalue.items)
        and any(t.is_refcounted for t in rvalue_reg.type.types)
    ):
        n = len(first_lvalue.items)
        borrows = [builder.add(TupleGet(rvalue_reg, i, borrow=True)) for i in range(n)]
        builder.builder.keep_alive([rvalue_reg], line, steal=True)
        for lvalue_item, rvalue_item in zip(first_lvalue.items, borrows):
            rvalue_item = builder.add(Unborrow(rvalue_item))
            builder.assign(builder.get_assignment_target(lvalue_item), rvalue_item, line)
        builder.flush_keep_alives(line)
        return

    for lvalue in lvalues:
        target = builder.get_assignment_target(lvalue)
        builder.assign(target, rvalue_reg, line)
        builder.flush_keep_alives(line)


def is_simple_lvalue(expr: Expression) -> bool:
    return not isinstance(expr, (StarExpr, ListExpr, TupleExpr))


def transform_operator_assignment_stmt(builder: IRBuilder, stmt: OperatorAssignmentStmt) -> None:
    """Operator assignment statement such as x += 1"""
    builder.disallow_class_assignments([stmt.lvalue], stmt.line)
    if (
        is_tagged(builder.node_type(stmt.lvalue))
        and is_tagged(builder.node_type(stmt.rvalue))
        and stmt.op in int_borrow_friendly_op
    ):
        can_borrow = is_borrow_friendly_expr(builder, stmt.rvalue) and is_borrow_friendly_expr(
            builder, stmt.lvalue
        )
    else:
        can_borrow = False
    target = builder.get_assignment_target(stmt.lvalue)
    target_value = builder.read(target, stmt.line, can_borrow=can_borrow)
    rreg = builder.accept(stmt.rvalue, can_borrow=can_borrow)
    # the Python parser strips the '=' from operator assignment statements, so re-add it
    op = stmt.op + "="
    res = builder.binary_op(target_value, rreg, op, stmt.line)
    # usually operator assignments are done in-place
    # but when target doesn't support that we need to manually assign
    builder.assign(target, res, res.line)
    builder.flush_keep_alives(res.line)


def import_globals_id_and_name(module_id: str, as_name: str | None) -> tuple[str, str]:
    """Compute names for updating the globals dict with the appropriate module.

    * For 'import foo.bar as baz' we add 'foo.bar' with the name 'baz'
    * For 'import foo.bar' we add 'foo' with the name 'foo'

    Typically we then ignore these entries and access things directly
    via the module static, but we will use the globals version for
    modules that mypy couldn't find, since it doesn't analyze module
    references from those properly."""
    if as_name:
        globals_id = module_id
        globals_name = as_name
    else:
        globals_id = globals_name = module_id.split(".")[0]

    return globals_id, globals_name


def transform_import(builder: IRBuilder, node: Import) -> None:
    if node.is_mypy_only:
        return

    # Imports (not from imports!) are processed in an odd way so they can be
    # table-driven and compact. Here's how it works:
    #
    # Import nodes are divided in groups (in the prebuild visitor). Each group
    # consists of consecutive Import nodes:
    #
    #   import mod         <| group #1
    #   import mod2         |
    #
    #   def foo() -> None:
    #       import mod3    <- group #2 (*)
    #
    #   import mod4        <| group #3
    #   import mod5         |
    #
    # Every time we encounter the first import of a group, build IR to import
    # all modules in the group. Native same-group imports are handled individually,
    # while non-native imports use a table-driven helper for compactness.

    if not node.is_top_level:
        # (*) Unless the import is within a function. In that case, prioritize
        # speed over codesize when generating IR.
        group = [(mod_id, as_id, node.line) for mod_id, as_id in node.ids]
        transform_imports_without_grouping(builder, group)
        return

    if node not in builder.module_import_groups:
        return

    group_nodes = builder.module_import_groups[node]
    subgroups = split_import_group_to_python_and_native(builder, group_nodes)
    for subgroup, is_native in subgroups:
        if is_native:
            transform_imports_without_grouping(builder, subgroup)
        else:
            transform_non_native_import_group(builder, subgroup)


def split_import_group_to_python_and_native(
    builder: IRBuilder, group: list[Import]
) -> list[tuple[list[tuple[str, str | None, int]], bool]]:
    """Split imports into consecutive runs of native same-group and non-native imports."""
    flat_list = []
    for imp in group:
        for mod_id, as_name in imp.ids:
            flat_list.append(
                (
                    mod_id,
                    as_name,
                    imp.line,
                    builder.is_native_module(mod_id) and builder.is_same_group_module(mod_id),
                )
            )
    result = []
    i = 0
    while i < len(flat_list):
        i0 = i
        is_native = flat_list[i][3]
        i += 1
        while i < len(flat_list) and flat_list[i][3] == is_native:
            i += 1
        result.append(([t[:3] for t in flat_list[i0:i]], is_native))
    return result


def transform_imports_without_grouping(
    builder: IRBuilder, group: list[tuple[str, str | None, int]]
) -> None:
    globals = builder.load_globals_dict()
    for mod_id, as_name, line in group:
        imported = builder.gen_import(mod_id, line)
        globals_id, globals_name = import_globals_id_and_name(mod_id, as_name)
        globals_name_value = builder.load_str(globals_name)
        module = (
            imported
            if imported is not None and globals_id == mod_id
            else builder.get_module(globals_id, line)
        )
        builder.gen_method_call(
            globals, "__setitem__", [globals_name_value, module], result_type=None, line=line
        )


def transform_non_native_import_group(
    builder: IRBuilder, group: list[tuple[str, str | None, int]]
) -> None:
    """Transform a group of import statements that target non-native modules."""
    modules = []
    static_ptrs = []
    # To show the right line number on failure, we have to add the traceback
    # entry within the helper function (which is admittedly ugly). To drive
    # this, we need the line number corresponding to each module.
    mod_lines = []
    first_line = group[0][2] if group else NO_TRACEBACK_LINE_NO
    for mod_id, as_name, line in group:
        builder.imports[mod_id] = None
        modules.append((mod_id, *import_globals_id_and_name(mod_id, as_name)))
        mod_static = LoadStatic(object_rprimitive, mod_id, namespace=NAMESPACE_MODULE)
        static_ptrs.append(builder.add(LoadAddress(c_pointer_rprimitive, mod_static)))
        mod_lines.append(Integer(line, c_pyssize_t_rprimitive))

    static_array_ptr = builder.builder.setup_rarray(c_pointer_rprimitive, static_ptrs, first_line)
    import_line_ptr = builder.builder.setup_rarray(c_pyssize_t_rprimitive, mod_lines, first_line)
    builder.call_c(
        import_many_op,
        [
            builder.add(LoadLiteral(tuple(modules), object_rprimitive)),
            static_array_ptr,
            builder.load_globals_dict(),
            builder.load_str(builder.module_path),
            builder.load_str(builder.fn_info.name),
            import_line_ptr,
        ],
        NO_TRACEBACK_LINE_NO,
    )


def transform_import_from(builder: IRBuilder, node: ImportFrom) -> None:
    if node.is_mypy_only:
        return

    module_state = builder.graph[builder.module_name]
    if builder.module_path.endswith("__init__.py"):
        module_package = builder.module_name
    elif module_state.ancestors is not None and module_state.ancestors:
        module_package = module_state.ancestors[0]
    else:
        module_package = ""

    id = importlib.util.resolve_name("." * node.relative + node.id, module_package)
    builder.imports[id] = None

    names = [name for name, _ in node.names]
    as_names = [as_name or name for name, as_name in node.names]

    parent_is_native = builder.is_native_module(id) and builder.is_same_group_module(id)
    transform_import_from_buckets(builder, id, names, as_names, node.line, parent_is_native)


# Import kind constants for classify_import_from.
IMPORT_NATIVE_SUBMODULE: Final = 0  # native same-group submodule (import directly)
IMPORT_NATIVE_ATTR: Final = 1  # attribute of a native module (getattr)
IMPORT_NON_NATIVE: Final = 2  # non-native or cross-group (use Python import system)


class ImportFromBucket:
    def __init__(self, kind: int, names: list[str], as_names: list[str]) -> None:
        self.kind = kind
        self.names = names
        self.as_names = as_names


def group_consecutive(items: list[tuple[int, str, str]]) -> list[ImportFromBucket]:
    """Group consecutive items by kind (first element) into ImportFromBuckets.

    Each item is a (kind, name, as_name) tuple.
    """
    result: list[ImportFromBucket] = []
    i = 0
    while i < len(items):
        kind = items[i][0]
        i0 = i
        i += 1
        while i < len(items) and items[i][0] == kind:
            i += 1
        result.append(
            ImportFromBucket(kind, [t[1] for t in items[i0:i]], [t[2] for t in items[i0:i]])
        )
    return result


def classify_import_from(
    builder: IRBuilder,
    module_id: str,
    names: list[str],
    as_names: list[str],
    parent_is_native: bool,
) -> list[ImportFromBucket]:
    """Classify each imported name and group consecutive same-kind names into buckets."""
    flat_list = []
    for name, as_name in zip(names, as_names):
        submodule_id = f"{module_id}.{name}"
        if builder.is_native_module(submodule_id) and builder.is_same_group_module(submodule_id):
            kind = IMPORT_NATIVE_SUBMODULE
        elif parent_is_native and submodule_id not in builder.graph:
            kind = IMPORT_NATIVE_ATTR
        else:
            kind = IMPORT_NON_NATIVE
        flat_list.append((kind, name, as_name))
    return group_consecutive(flat_list)


def transform_import_from_buckets(
    builder: IRBuilder,
    module_id: str,
    names: list[str],
    as_names: list[str],
    line: int,
    parent_is_native: bool,
) -> None:
    """Handle 'from module_id import names' by dispatching each bucket to the right strategy."""
    buckets = classify_import_from(builder, module_id, names, as_names, parent_is_native)
    module = None
    for bucket in buckets:
        if bucket.kind == IMPORT_NATIVE_SUBMODULE:
            group: list[tuple[str, str | None, int]] = [
                (f"{module_id}.{name}", as_name, line)
                for name, as_name in zip(bucket.names, bucket.as_names)
            ]
            transform_imports_without_grouping(builder, group)
        elif bucket.kind == IMPORT_NATIVE_ATTR:
            native_module = builder.gen_import(module_id, line)
            assert native_module is not None
            names_literal = builder.add(LoadLiteral(tuple(bucket.names), object_rprimitive))
            if bucket.as_names == bucket.names:
                as_names_literal = names_literal
            else:
                as_names_literal = builder.add(
                    LoadLiteral(tuple(bucket.as_names), object_rprimitive)
                )
            builder.call_c(
                get_native_attrs_op,
                [native_module, names_literal, as_names_literal, builder.load_globals_dict()],
                line,
            )
        else:
            assert bucket.kind == IMPORT_NON_NATIVE
            # Note that we miscompile import from inside of functions here,
            # since that case *shouldn't* load everything into the globals dict.
            # This probably doesn't matter much and the code runs basically right.
            names_literal = builder.add(LoadLiteral(tuple(bucket.names), object_rprimitive))
            if bucket.as_names == bucket.names:
                as_names_literal = names_literal
            else:
                as_names_literal = builder.add(
                    LoadLiteral(tuple(bucket.as_names), object_rprimitive)
                )
            module = builder.call_c(
                import_from_many_op,
                [
                    builder.load_str(module_id),
                    names_literal,
                    as_names_literal,
                    builder.load_globals_dict(),
                ],
                line,
            )
    if module is not None:
        mod_static = LoadStatic(object_rprimitive, module_id, namespace=NAMESPACE_MODULE)
        module_cache = builder.add(LoadAddress(c_pointer_rprimitive, mod_static))
        builder.call_c(import_cache_replace_for_import_op, [module_cache, module], line)


def transform_import_all(builder: IRBuilder, node: ImportAll) -> None:
    if node.is_mypy_only:
        return
    builder.gen_import(node.id, node.line)


def transform_if_stmt(builder: IRBuilder, stmt: IfStmt) -> None:
    if_body, next = BasicBlock(), BasicBlock()
    else_body = BasicBlock() if stmt.else_body else next

    # If statements are normalized
    assert len(stmt.expr) == 1

    process_conditional(builder, stmt.expr[0], if_body, else_body)
    builder.activate_block(if_body)
    builder.accept(stmt.body[0])
    builder.goto(next)
    if stmt.else_body:
        builder.activate_block(else_body)
        builder.accept(stmt.else_body)
        builder.goto(next)
    builder.activate_block(next)


def transform_while_stmt(builder: IRBuilder, s: WhileStmt) -> None:
    body, next, top, else_block = BasicBlock(), BasicBlock(), BasicBlock(), BasicBlock()
    normal_loop_exit = else_block if s.else_body is not None else next

    builder.push_loop_stack(top, next)

    # Split block so that we get a handle to the top of the loop.
    builder.goto_and_activate(top)
    process_conditional(builder, s.expr, body, normal_loop_exit)

    builder.activate_block(body)
    builder.accept(s.body)
    # Add branch to the top at the end of the body.
    builder.goto(top)

    builder.pop_loop_stack()

    if s.else_body is not None:
        builder.activate_block(else_block)
        builder.accept(s.else_body)
        builder.goto(next)

    builder.activate_block(next)


def transform_for_stmt(builder: IRBuilder, s: ForStmt) -> None:
    def body() -> None:
        builder.accept(s.body)

    def else_block() -> None:
        assert s.else_body is not None
        builder.accept(s.else_body)

    for_loop_helper(
        builder,
        s.index,
        s.expr,
        body,
        else_block if s.else_body else None,
        s.is_async,
        s.line,
        reassigned=find_loop_assignments(s),
    )


def transform_break_stmt(builder: IRBuilder, node: BreakStmt) -> None:
    builder.nonlocal_control[-1].gen_break(builder, node.line)


def transform_continue_stmt(builder: IRBuilder, node: ContinueStmt) -> None:
    builder.nonlocal_control[-1].gen_continue(builder, node.line)


def transform_raise_stmt(builder: IRBuilder, s: RaiseStmt) -> None:
    if s.expr is None:
        builder.call_c(reraise_exception_op, [], NO_TRACEBACK_LINE_NO)
        builder.add(Unreachable())
        return

    exc = builder.accept(s.expr)
    if s.from_expr is not None:
        if isinstance(exc, Register):
            # Evaluating the cause may reassign the variable holding the exception.
            temp = Register(exc.type)
            builder.assign(temp, exc, s.line)
            exc = temp
        cause = builder.accept(s.from_expr)
        builder.call_c(raise_exception_from_op, [exc, cause], s.line)
    else:
        builder.call_c(raise_exception_op, [exc], s.line)
    builder.add(Unreachable())


def transform_try_except(
    builder: IRBuilder,
    body: GenFunc,
    handlers: Sequence[tuple[tuple[ValueGenFunc, int] | None, Expression | None, GenFunc]],
    else_body: GenFunc | None,
    line: int,
) -> None:
    """Generalized try/except/else handling that takes functions to gen the bodies.

    The point of this is to also be able to support with."""
    assert handlers, "try needs except"

    except_entry, exit_block, cleanup_block = BasicBlock(), BasicBlock(), BasicBlock()
    double_except_block = BasicBlock()
    # If there is an else block, jump there after the try, otherwise just leave
    else_block = BasicBlock() if else_body else exit_block

    # Compile the try block with an error handler
    builder.builder.push_error_handler(except_entry)
    builder.goto_and_activate(BasicBlock())
    body()
    builder.goto(else_block)
    builder.builder.pop_error_handler()

    # The error handler catches the error and then checks it
    # against the except clauses. We compile the error handler
    # itself with an error handler so that it can properly restore
    # the *old* exc_info if an exception occurs.
    # The exception chaining will be done automatically when the
    # exception is raised, based on the exception in exc_info.
    builder.builder.push_error_handler(double_except_block)
    builder.activate_block(except_entry)
    old_exc = builder.call_c(error_catch_op, [], line)
    if builder.code_fn_info.is_generator:
        # CFG cleanup may remove the CallC's block while resume cleanup paths remain.
        old_exc = builder.ensure_register(old_exc)
    # Compile the except blocks with the nonlocal control flow overridden to clear exc_info
    builder.nonlocal_control.append(ExceptNonlocalControl(builder.nonlocal_control[-1], old_exc))

    # Process the bodies
    for type, var, handler_body in handlers:
        next_block = None
        if type:
            type_f, type_line = type
            next_block, body_block = BasicBlock(), BasicBlock()
            matches = builder.call_c(exc_matches_op, [type_f()], type_line)
            builder.add(Branch(matches, body_block, next_block, Branch.BOOL, type_line))
            builder.activate_block(body_block)
        if var:
            target = builder.get_assignment_target(var)
            builder.assign(target, builder.call_c(get_exc_value_op, [], var.line), var.line)
        handler_body()
        builder.goto(cleanup_block)
        if next_block:
            builder.activate_block(next_block)

    # Reraise the exception if needed
    if next_block:
        builder.call_c(reraise_exception_op, [], NO_TRACEBACK_LINE_NO)
        builder.add(Unreachable())

    builder.nonlocal_control.pop()
    builder.builder.pop_error_handler()

    # Cleanup for if we leave except through normal control flow:
    # restore the saved exc_info information and continue propagating
    # the exception if it exists.
    builder.activate_block(cleanup_block)
    builder.call_c(restore_exc_info_op, [builder.read(old_exc, line)], line)
    builder.goto(exit_block)

    # Cleanup for if we leave except through a raised exception:
    # restore the saved exc_info information and continue propagating
    # the exception.
    builder.activate_block(double_except_block)
    builder.call_c(restore_exc_info_op, [builder.read(old_exc, line)], line)
    builder.call_c(keep_propagating_op, [], NO_TRACEBACK_LINE_NO)
    builder.add(Unreachable())

    # If present, compile the else body in the obvious way
    if else_body:
        builder.activate_block(else_block)
        else_body()
        builder.goto(exit_block)

    builder.activate_block(exit_block)


def transform_try_except_stmt(builder: IRBuilder, t: TryStmt) -> None:
    def body() -> None:
        builder.accept(t.body)

    # Work around scoping woes
    def make_handler(body: Block) -> GenFunc:
        return lambda: builder.accept(body)

    def make_entry(type: Expression) -> tuple[ValueGenFunc, int]:
        return (lambda: builder.accept(type), type.line)

    handlers = [
        (make_entry(type) if type else None, var, make_handler(body))
        for type, var, body in zip(t.types, t.vars, t.handlers)
    ]

    _else_body = t.else_body
    else_body = (lambda: builder.accept(_else_body)) if _else_body else None
    transform_try_except(builder, body, handlers, else_body, t.line)


def try_finally_try(
    builder: IRBuilder,
    err_handler: BasicBlock,
    return_entry: BasicBlock,
    main_entry: BasicBlock,
    try_body: GenFunc,
) -> Register | None:
    # Compile the try block with an error handler
    control = TryFinallyNonlocalControl(return_entry)
    builder.builder.push_error_handler(err_handler)

    builder.nonlocal_control.append(control)
    builder.goto_and_activate(BasicBlock())
    try_body()
    builder.goto(main_entry)
    builder.nonlocal_control.pop()
    builder.builder.pop_error_handler()

    return control.ret_reg


def try_finally_entry_blocks(
    builder: IRBuilder,
    err_handler: BasicBlock,
    return_entry: BasicBlock,
    main_entry: BasicBlock,
    finally_block: BasicBlock,
    ret_reg: Register | None,
) -> Value:
    line = builder.fn_info.fitem.line
    old_exc = Register(exc_rtuple, line=line)

    # Entry block for non-exceptional flow
    builder.activate_block(main_entry)
    if ret_reg:
        builder.assign(ret_reg, builder.add(LoadErrorValue(builder.ret_types[-1], line)), line)
    builder.goto(return_entry)

    builder.activate_block(return_entry)
    builder.add(Assign(old_exc, builder.add(LoadErrorValue(exc_rtuple, line)), line))
    builder.goto(finally_block)

    # Entry block for errors
    builder.activate_block(err_handler)
    if ret_reg:
        builder.assign(ret_reg, builder.add(LoadErrorValue(builder.ret_types[-1], line)), line)
    builder.add(Assign(old_exc, builder.call_c(error_catch_op, [], line), line))
    builder.goto(finally_block)

    return old_exc


def try_finally_body(
    builder: IRBuilder, finally_block: BasicBlock, finally_body: GenFunc, old_exc: Value
) -> tuple[BasicBlock, FinallyNonlocalControl]:
    cleanup_block = BasicBlock()
    # Compile the finally block with the nonlocal control flow overridden to restore exc_info
    builder.builder.push_error_handler(cleanup_block)
    finally_control = FinallyNonlocalControl(builder.nonlocal_control[-1], old_exc)
    builder.nonlocal_control.append(finally_control)
    builder.activate_block(finally_block)
    finally_body()
    builder.nonlocal_control.pop()

    return cleanup_block, finally_control


def try_finally_resolve_control(
    builder: IRBuilder,
    cleanup_block: BasicBlock,
    finally_control: FinallyNonlocalControl,
    old_exc: Value,
    ret_reg: Register | None,
) -> BasicBlock:
    """Resolve the control flow out of a finally block.

    This means returning if there was a return, propagating
    exceptions, break/continue (soon), or just continuing on.
    """
    line = builder.fn_info.fitem.line
    reraise, rest = BasicBlock(), BasicBlock()
    builder.add(Branch(old_exc, rest, reraise, Branch.IS_ERROR, line))

    # Reraise the exception if there was one
    builder.activate_block(reraise)
    builder.call_c(reraise_exception_op, [], NO_TRACEBACK_LINE_NO)
    builder.add(Unreachable(line))
    builder.builder.pop_error_handler()

    # If there was a return, keep returning
    if ret_reg:
        builder.activate_block(rest)
        return_block, rest = BasicBlock(), BasicBlock()
        builder.add(Branch(ret_reg, rest, return_block, Branch.IS_ERROR, line))

        builder.activate_block(return_block)
        builder.nonlocal_control[-1].gen_return(builder, ret_reg, line)

    # TODO: handle break/continue
    builder.activate_block(rest)
    out_block = BasicBlock()
    builder.goto(out_block)

    # If there was an exception, restore again
    builder.activate_block(cleanup_block)
    finally_control.gen_cleanup(builder, line)
    builder.call_c(keep_propagating_op, [], NO_TRACEBACK_LINE_NO)
    builder.add(Unreachable())

    return out_block


def transform_try_finally_stmt(
    builder: IRBuilder, try_body: GenFunc, finally_body: GenFunc, line: int = -1
) -> None:
    """Generalized try/finally handling that takes functions to gen the bodies.

    The point of this is to also be able to support with."""
    # Finally is a big pain, because there are so many ways that
    # exits can occur. We emit 10+ basic blocks for every finally!

    err_handler, main_entry, return_entry, finally_block = (
        BasicBlock(),
        BasicBlock(),
        BasicBlock(),
        BasicBlock(),
    )

    # Compile the body of the try
    ret_reg = try_finally_try(builder, err_handler, return_entry, main_entry, try_body)

    # Set up the entry blocks for the finally statement
    old_exc = try_finally_entry_blocks(
        builder, err_handler, return_entry, main_entry, finally_block, ret_reg
    )

    # Compile the body of the finally
    cleanup_block, finally_control = try_finally_body(
        builder, finally_block, finally_body, old_exc
    )

    # Resolve the control flow out of the finally block
    out_block = try_finally_resolve_control(
        builder, cleanup_block, finally_control, old_exc, ret_reg
    )

    builder.activate_block(out_block)


def transform_try_finally_stmt_async(
    builder: IRBuilder, try_body: GenFunc, finally_body: GenFunc, line: int = -1
) -> None:
    """Async-aware try/finally handling for when finally contains await.

    This version uses a modified approach that preserves exceptions across await."""

    # We need to handle returns properly, so we'll use TryFinallyNonlocalControl
    # to track return values, similar to the regular try/finally implementation

    err_handler, main_entry, return_entry, finally_entry = (
        BasicBlock(),
        BasicBlock(),
        BasicBlock(),
        BasicBlock(),
    )

    # Track if we're returning from the try block
    control = TryFinallyNonlocalControl(return_entry)
    builder.builder.push_error_handler(err_handler)
    builder.nonlocal_control.append(control)
    builder.goto_and_activate(BasicBlock())
    try_body()
    builder.goto(main_entry)
    builder.nonlocal_control.pop()
    builder.builder.pop_error_handler()
    ret_reg = control.ret_reg

    # Normal case - no exception or return
    builder.activate_block(main_entry)
    builder.goto(finally_entry)

    # Return case
    builder.activate_block(return_entry)
    builder.goto(finally_entry)

    # Exception case - need to catch to clear the error indicator
    builder.activate_block(err_handler)
    # Catch the error to clear Python's error indicator
    builder.call_c(error_catch_op, [], line)
    # We're not going to use old_exc since it won't survive await
    # The exception is now in sys.exc_info()
    builder.goto(finally_entry)

    # Finally block
    builder.activate_block(finally_entry)

    # Execute finally body
    finally_body()

    # After finally, we need to handle exceptions carefully:
    # 1. If finally raised a new exception, it's in the error indicator - let it propagate
    # 2. If finally didn't raise, check if we need to reraise the original from sys.exc_info()
    # 3. If there was a return, return that value
    # 4. Otherwise, normal exit

    # First, check if there's a current exception in the error indicator
    # (this would be from the finally block)
    no_current_exc = builder.call_c(no_err_occurred_op, [], line)
    finally_raised = BasicBlock()
    check_original = BasicBlock()
    builder.add(Branch(no_current_exc, check_original, finally_raised, Branch.BOOL))

    # Finally raised an exception - let it propagate naturally
    builder.activate_block(finally_raised)
    builder.call_c(keep_propagating_op, [], NO_TRACEBACK_LINE_NO)
    builder.add(Unreachable())

    # No exception from finally, check if we need to handle return or original exception
    builder.activate_block(check_original)

    # Check if we have a return value
    if ret_reg:
        return_block, check_old_exc = BasicBlock(), BasicBlock()
        builder.add(
            Branch(
                builder.read(ret_reg, line, allow_error_value=True),
                check_old_exc,
                return_block,
                Branch.IS_ERROR,
            )
        )

        builder.activate_block(return_block)
        builder.nonlocal_control[-1].gen_return(builder, builder.read(ret_reg, line), line)

        builder.activate_block(check_old_exc)

    # Check if we need to reraise the original exception from sys.exc_info
    exc_info = builder.call_c(get_exc_info_op, [], line)
    exc_type = builder.add(TupleGet(exc_info, 0, line))

    # Check if exc_type is None
    none_obj = builder.none_object()
    has_exc = builder.binary_op(exc_type, none_obj, "is not", line)

    reraise_block, exit_block = BasicBlock(), BasicBlock()
    builder.add(Branch(has_exc, reraise_block, exit_block, Branch.BOOL))

    # Reraise the original exception
    builder.activate_block(reraise_block)
    builder.call_c(reraise_exception_op, [], NO_TRACEBACK_LINE_NO)
    builder.add(Unreachable())

    # Normal exit
    builder.activate_block(exit_block)


# A simple visitor to detect await expressions
class AwaitDetector(mypy.traverser.TraverserVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.has_await = False

    def visit_await_expr(self, o: mypy.nodes.AwaitExpr) -> None:
        self.has_await = True
        super().visit_await_expr(o)


def transform_try_stmt(builder: IRBuilder, t: TryStmt) -> None:
    # Our compilation strategy for try/except/else/finally is to
    # treat try/except/else and try/finally as separate language
    # constructs that we compile separately. When we have a
    # try/except/else/finally, we treat the try/except/else as the
    # body of a try/finally block.
    if t.is_star:
        builder.error("Exception groups and except* cannot be compiled yet", t.line)

    # Check if we're in an async function with a finally block that contains await
    use_async_version = False
    if t.finally_body and builder.fn_info.is_coroutine:
        detector = AwaitDetector()
        t.finally_body.accept(detector)

        if detector.has_await:
            # Use the async version that handles exceptions correctly
            use_async_version = True

    if t.finally_body:

        def transform_try_body() -> None:
            if t.handlers:
                transform_try_except_stmt(builder, t)
            else:
                builder.accept(t.body)

        body = t.finally_body

        if use_async_version:
            transform_try_finally_stmt_async(
                builder, transform_try_body, lambda: builder.accept(body), t.line
            )
        else:
            transform_try_finally_stmt(
                builder, transform_try_body, lambda: builder.accept(body), t.line
            )
    else:
        transform_try_except_stmt(builder, t)


def get_sys_exc_info(builder: IRBuilder) -> list[Value]:
    line = builder.fn_info.fitem.line
    exc_info = builder.call_c(get_exc_info_op, [], line)
    return [builder.add(TupleGet(exc_info, i, line)) for i in range(3)]


def transform_with(
    builder: IRBuilder,
    expr: Expression,
    target: Lvalue | None,
    body: GenFunc,
    is_async: bool,
    line: int,
) -> None:

    if isinstance(expr, mypy.nodes.CallExpr) and isinstance(expr.callee, mypy.nodes.RefExpr):
        callee = expr.callee
        ctm_def_node: mypy.nodes.SymbolNode | None = callee.node
        self_expr: Expression | None = None
        if isinstance(callee, mypy.nodes.MemberExpr) and not builder.is_module_member_expr(callee):
            ctm_def_node = None
            # Since we construct the call to the method ourselves in _transform_with_contextmanager,
            # we're a little paranoid about doing things in the wrong order in weird cases
            if not find_walrus_targets(expr) and not expr_has_suspend(expr):
                self_type = get_proper_type(builder.types[callee.expr])
                if isinstance(self_type, Instance):
                    symbol = self_type.type.get(callee.name)
                    if symbol is not None:
                        ctm_def_node = symbol.node
                        self_expr = callee.expr

        if (
            not is_async
            and isinstance(dec := ctm_def_node, mypy.nodes.Decorator)
            and not (self_expr is not None and (dec.func.is_static or dec.func.is_class))
            and len(dec.decorators) == 1
            and isinstance(dec1 := dec.decorators[0], mypy.nodes.RefExpr)
            and dec1.node
            and dec1.node.fullname == "contextlib.contextmanager"
        ):
            return _transform_with_contextmanager(builder, expr, target, body, line, self_expr)

    # This is basically a straight transcription of the Python code in PEP 343.
    # I don't actually understand why a bunch of it is the way it is.

    al = "a" if is_async else ""

    mgr_v = builder.accept(expr)

    if not is_async and mgr_v.type == lock_rprimitive:
        transform_with_lock(builder, mgr_v, target, body, line)
        return None
    # The methods may be inherited from a non-native class, and then they can't be
    # called natively.
    is_native = (
        isinstance(mgr_v.type, RInstance)
        and mgr_v.type.class_ir.has_method(f"__{al}enter__")
        and mgr_v.type.class_ir.has_method(f"__{al}exit__")
    )
    if is_native:
        value = builder.add(MethodCall(mgr_v, f"__{al}enter__", args=[], line=line))
        exit_ = None
    else:
        typ = builder.primitive_op(type_op, [mgr_v], line)
        exit_ = builder.py_get_attr(typ, f"__{al}exit__", line)
        value = builder.py_call(builder.py_get_attr(typ, f"__{al}enter__", line), [mgr_v], line)

    mgr = mgr_v
    exc = builder.ensure_register(builder.true())
    if is_async:
        value = emit_await(builder, value, line)

    def maybe_natively_call_exit(exc_info: bool) -> Value:
        if exc_info:
            args = get_sys_exc_info(builder)
        else:
            none = builder.none_object()
            args = [none, none, none]

        if is_native:
            assert isinstance(mgr_v.type, RInstance), mgr_v.type
            exit_val = builder.gen_method_call(
                builder.read(mgr, line),
                f"__{al}exit__",
                arg_values=args,
                line=line,
                result_type=none_rprimitive,
            )
        else:
            assert exit_ is not None
            exit_val = builder.py_call(
                builder.read(exit_, line), [builder.read(mgr, line)] + args, line
            )

        if is_async:
            return emit_await(builder, exit_val, line)
        else:
            return exit_val

    def try_body() -> None:
        if target:
            builder.assign(builder.get_assignment_target(target), value, line)
        body()

    def except_body() -> None:
        builder.assign(exc, builder.false(), line)
        out_block, reraise_block = BasicBlock(), BasicBlock()
        builder.add_bool_branch(maybe_natively_call_exit(exc_info=True), out_block, reraise_block)
        builder.activate_block(reraise_block)
        builder.call_c(reraise_exception_op, [], NO_TRACEBACK_LINE_NO)
        builder.add(Unreachable())
        builder.activate_block(out_block)

    def finally_body() -> None:
        out_block, exit_block = BasicBlock(), BasicBlock()
        builder.add(Branch(builder.read(exc, line), exit_block, out_block, Branch.BOOL))
        builder.activate_block(exit_block)

        maybe_natively_call_exit(exc_info=False)
        builder.goto_and_activate(out_block)

    transform_try_finally_stmt(
        builder,
        lambda: transform_try_except(builder, try_body, [(None, None, except_body)], None, line),
        finally_body,
        line,
    )


def transform_with_lock(
    builder: IRBuilder, mgr_v: Value, target: Lvalue | None, body: GenFunc, line: int
) -> None:
    """Optimized 'with' for librt.threading.Lock.

    Generate a simple try/finally with direct acquire/release calls.
    Lock.__exit__ never suppresses exceptions, so we don't need the
    full PEP 343 try/except/finally machinery.
    """
    # __enter__: acquire the lock
    value = builder.primitive_op(lock_acquire_op, [mgr_v], line)

    mgr = mgr_v

    def try_body() -> None:
        if target:
            builder.assign(builder.get_assignment_target(target), value, line)
        body()

    def finally_body() -> None:
        # __exit__: release the lock (ignoring exception info)
        builder.primitive_op(lock_release_op, [builder.read(mgr, line)], line)

    transform_try_finally_stmt(builder, try_body, finally_body, line)


def _transform_with_contextmanager(
    builder: IRBuilder,
    expr: mypy.nodes.CallExpr,
    target: Lvalue | None,
    with_body: GenFunc,
    line: int,
    receiver_expr: Expression | None,
) -> None:

    # wrapped_call = {expr.callee}.__wrapped__(*args, **kwargs)
    # where {expr.callee} is either a function or a method

    assert isinstance(expr.callee, mypy.nodes.RefExpr)
    if receiver_expr is None:
        wrapped_call = mypy.nodes.CallExpr(
            mypy.nodes.MemberExpr(expr.callee, "__wrapped__"),
            expr.args,
            expr.arg_kinds,
            expr.arg_names,
        )
        wrapped_call.line = line
        gen = builder.accept(wrapped_call)
    else:
        assert isinstance(expr.callee, mypy.nodes.MemberExpr)
        receiver = builder.accept(receiver_expr)
        method = builder.py_get_attr(receiver, expr.callee.name, line)
        wrapped = builder.py_get_attr(method, "__wrapped__", line)
        wrapped = builder.call_c(contextmanager_bind_op, [method, wrapped], line)
        args = [builder.accept(arg) for arg in expr.args]
        gen = builder.py_call(wrapped, args, line, expr.arg_kinds, expr.arg_names)

    # try:
    #     mgr_target = next(gen)
    # except StopIteration:
    #     raise RuntimeError("generator didn't yield") from None
    mgr_target = builder.call_c(contextmanager_enter_op, [gen], line)

    # try:
    #     {body}

    def try_body() -> None:
        if target:
            builder.assign(builder.get_assignment_target(target), mgr_target, line)
        with_body()

    # except BaseException as e:
    #     {contextmanager_exit_exception_op}
    # finally:
    #     {contextmanager_exit_normal_op}

    exc = builder.ensure_register(builder.true())

    def except_body() -> None:
        builder.assign(exc, builder.false(), line)
        suppressed = builder.call_c(
            contextmanager_exit_exception_op, [builder.read(gen), *get_sys_exc_info(builder)], line
        )
        out_block, reraise_block = BasicBlock(), BasicBlock()
        builder.add_bool_branch(suppressed, out_block, reraise_block)
        builder.activate_block(reraise_block)
        builder.call_c(reraise_exception_op, [], NO_TRACEBACK_LINE_NO)
        builder.add(Unreachable())
        builder.activate_block(out_block)

    handlers = [(None, None, except_body)]

    def finally_body() -> None:
        out_block, exit_block = BasicBlock(), BasicBlock()
        builder.add(Branch(builder.read(exc), exit_block, out_block, Branch.BOOL))
        builder.activate_block(exit_block)
        builder.call_c(contextmanager_exit_normal_op, [builder.read(gen)], line)
        builder.goto_and_activate(out_block)

    transform_try_finally_stmt(
        builder,
        lambda: transform_try_except(builder, try_body, handlers, None, line),
        finally_body,
        line,
    )


def transform_with_stmt(builder: IRBuilder, o: WithStmt) -> None:
    # Generate separate logic for each expr in it, left to right
    def generate(i: int) -> None:
        if i >= len(o.expr):
            builder.accept(o.body)
        else:
            transform_with(
                builder, o.expr[i], o.target[i], lambda: generate(i + 1), o.is_async, o.line
            )

    generate(0)


def transform_assert_stmt(builder: IRBuilder, a: AssertStmt) -> None:
    if builder.options.strip_asserts:
        return
    cond = builder.accept(a.expr)
    ok_block, error_block = BasicBlock(), BasicBlock()
    builder.add_bool_branch(cond, ok_block, error_block)
    builder.activate_block(error_block)
    if a.msg is None:
        # Special case (for simpler generated code)
        builder.add(RaiseStandardError(RaiseStandardError.ASSERTION_ERROR, None, a.line))
    elif isinstance(a.msg, StrExpr):
        # Another special case
        builder.add(RaiseStandardError(RaiseStandardError.ASSERTION_ERROR, a.msg.value, a.line))
    else:
        # The general case -- explicitly construct an exception instance
        message = builder.accept(a.msg)
        exc_type = builder.load_module_attr_by_fullname("builtins.AssertionError", a.line)
        exc = builder.py_call(exc_type, [message], a.line)
        builder.call_c(raise_exception_op, [exc], a.line)
    builder.add(Unreachable())
    builder.activate_block(ok_block)


def transform_del_stmt(builder: IRBuilder, o: DelStmt) -> None:
    transform_del_item(builder, builder.get_assignment_target(o.expr), o.line)


def transform_del_item(builder: IRBuilder, target: AssignmentTarget, line: int) -> None:
    if isinstance(target, AssignmentTargetIndex):
        builder.gen_method_call(
            target.base, "__delitem__", [target.index], result_type=None, line=line
        )
    elif isinstance(target, AssignmentTargetAttr):
        if isinstance(target.obj_type, RInstance):
            cl = target.obj_type.class_ir
            if not cl.is_deletable(target.attr):
                _, decl_cl = cl.attr_details(target.attr)
                name = source_name_from_generator_attribute(target.attr, decl_cl.fullname)
                builder.error(f'"{name}" cannot be deleted', line)
                builder.note(
                    'Using "__deletable__ = '
                    + '[\'<attr>\']" in the class body enables "del obj.<attr>"',
                    line,
                )
        key = builder.load_str(target.attr)
        builder.primitive_op(py_delattr_op, [target.obj, key], line)
    elif isinstance(target, AssignmentTargetRegister):
        # Delete a local by assigning an error value to it, which will
        # prompt the insertion of uninit checks.
        builder.add(
            Assign(target.register, builder.add(LoadErrorValue(target.type, undefines=True)), line)
        )
    elif isinstance(target, AssignmentTargetTuple):
        for subtarget in target.items:
            transform_del_item(builder, subtarget, line)


# yield/yield from/await

# These are really expressions, not statements... but they depend on try/except/finally


def emit_yield(builder: IRBuilder, val: Value, line: int) -> Value:
    retval = builder.coerce(val, builder.ret_types[-1], line)

    cls = builder.code_fn_info.generator_class
    # Create a new block for the instructions immediately following the yield expression, and
    # set the next label so that the next time '__next__' is called on the generator object,
    # the function continues at the new block.
    next_block = BasicBlock()
    next_label = len(cls.continuation_blocks)
    cls.continuation_blocks.append(next_block)
    builder.assign(cls.next_label_target, Integer(next_label), line)
    builder.add(Return(retval, line, yield_target=next_block))
    builder.activate_block(next_block)

    add_raise_exception_blocks_to_generator_class(builder, line)

    assert cls.send_arg_reg is not None
    return cls.send_arg_reg


def emit_yield_from_or_await(
    builder: IRBuilder, val: Value, line: int, *, is_await: bool
) -> Value:
    # This is basically an implementation of the code in PEP 380.

    # TODO: do we want to use the right types here?
    result = Register(object_rprimitive, line=line)
    to_yield_reg = Register(object_rprimitive, line=line)
    received_reg = Register(object_rprimitive, line=line)

    helper_method = GENERATOR_HELPER_NAME
    if (
        isinstance(val, (Call, MethodCall))
        and isinstance(val.type, RInstance)
        and val.type.class_ir.has_method(helper_method)
    ):
        # This is a generated native generator class, and we can use a fast path.
        # This allows two optimizations:
        # 1) No need to call CPy_GetCoro() or iter() since for native generators
        #    it just returns the generator object (implemented here).
        # 2) Call the generator helper method directly instead of using PyIter_Send.
        iter_val: Value = val
    else:
        get_op = coro_op if is_await else iter_op
        if isinstance(get_op, PrimitiveDescription):
            iter_val = builder.primitive_op(get_op, [val], line)
        else:
            iter_val = builder.call_c(get_op, [val], line)

    iter_reg = builder.ensure_register(iter_val)

    stop_block, main_block, done_block = BasicBlock(), BasicBlock(), BasicBlock()

    fast_path = isinstance(iter_reg.type, RInstance) and iter_reg.type.class_ir.has_method(
        helper_method
    )

    # Neither the direct helper call nor CPyIter_Send raises StopIteration on normal
    # completion. Instead they store the return value through a PyObject ** argument,
    # which must be cleared before each call.
    stop_iter_val = Register(object_rprimitive)

    def clear_stop_iter_val() -> Value:
        """Reset the stop iteration value and return a pointer to it."""
        err = builder.add(LoadErrorValue(object_rprimitive, undefines=True))
        builder.assign(stop_iter_val, err, line)
        return builder.add(LoadAddress(object_pointer_rprimitive, stop_iter_val))

    def native_step(sent: Value) -> Value:
        """Advance a native generator/coroutine child by calling its helper directly.

        Returns the value yielded by the child, or NULL if the child completed or
        raised. On normal completion the return value is stored in stop_iter_val,
        which is set to the error value if a real exception was raised instead.
        """
        obj = builder.read(iter_reg, line)
        nn = builder.none_object()
        ptr = clear_stop_iter_val()
        m = MethodCall(obj, helper_method, [nn, nn, nn, sent, ptr], line)
        # Generators have custom error handling, so disable normal error handling.
        m.error_kind = ERR_NEVER
        return builder.add(m)

    if fast_path:
        # Second fast path optimization: call helper directly (see also comment above).
        #
        # Calling a generated generator, so avoid raising StopIteration by passing
        # an extra PyObject ** argument to helper where the stop iteration value is stored.
        _y_init = native_step(builder.none_object())
    else:
        # Use PyIter_Send (via CPyIter_Send) so that a natively compiled iterator can
        # complete through its am_send slot without raising StopIteration, even if we
        # don't know the type statically.
        ptr = clear_stop_iter_val()
        _y_init = builder.call_c(
            send_op, [builder.read(iter_reg, line), builder.none_object(), ptr], line
        )

    builder.add(Branch(_y_init, stop_block, main_block, Branch.IS_ERROR))

    builder.activate_block(stop_block)
    builder.primitive_op(propagate_if_error_op, [stop_iter_val], line)
    builder.assign(result, stop_iter_val, line)
    # Clear the spilled iterator/coroutine so that it will be freed.
    # Otherwise, the freeing of the spilled register would likely be delayed.
    err = builder.add(LoadErrorValue(iter_reg.type))
    builder.assign(iter_reg, err, line)
    builder.goto(done_block)

    builder.activate_block(main_block)
    builder.assign(to_yield_reg, _y_init, line)

    # OK Now the main loop!
    loop_block = BasicBlock()
    builder.goto_and_activate(loop_block)

    def try_body() -> None:
        # Traceback will be added if yield_from_except_op propagates an error.
        # Skip it here to not have a duplicated entry.
        builder.assign(
            received_reg,
            emit_yield(builder, builder.read(to_yield_reg, line), NO_TRACEBACK_LINE_NO),
            line,
        )

    def except_body() -> None:
        # The body of the except is all implemented in a C function to
        # reduce how much code we need to generate. It returns a value
        # indicating whether to break or yield (or raise an exception).
        val = Register(object_rprimitive)
        val_address = builder.add(LoadAddress(object_pointer_rprimitive, val))
        to_stop = builder.call_c(
            yield_from_except_op, [builder.read(iter_reg, line), val_address], line
        )

        ok, stop = BasicBlock(), BasicBlock()
        builder.add(Branch(to_stop, stop, ok, Branch.BOOL))

        # The exception got swallowed. Continue, yielding the returned value
        builder.activate_block(ok)
        builder.assign(to_yield_reg, val, line)
        builder.nonlocal_control[-1].gen_continue(builder, line)

        # The exception was a StopIteration. Stop iterating.
        builder.activate_block(stop)
        builder.assign(result, val, line)
        builder.nonlocal_control[-1].gen_break(builder, line)

    def else_body() -> None:
        # This path runs when the parent's yield is resumed normally via next() or send().
        # An exception injected via throw() or close() takes the except_body path instead.
        if fast_path:
            # Reuse the direct helper call on resumes as well, so that native-to-native
            # completion doesn't have to go through .send() and StopIteration.
            _y = native_step(builder.read(received_reg, line))
        else:
            # Do a next() or a .send(). It will return NULL on exception or on normal
            # completion, but it won't automatically propagate an error.
            ptr = clear_stop_iter_val()
            _y = builder.call_c(
                send_op,
                [builder.read(iter_reg, line), builder.read(received_reg, line), ptr],
                line,
            )
        ok, stop = BasicBlock(), BasicBlock()
        builder.add(Branch(_y, stop, ok, Branch.IS_ERROR))

        # Everything's fine. Yield it.
        builder.activate_block(ok)
        builder.assign(to_yield_reg, _y, line)
        builder.nonlocal_control[-1].gen_continue(builder, line)

        # The iterator completed (or raised). If it completed normally, the
        # return value is the result of the await/yield from. Otherwise
        # propagate the exception.
        builder.activate_block(stop)
        builder.primitive_op(propagate_if_error_op, [stop_iter_val], line)
        builder.assign(result, stop_iter_val, line)
        builder.nonlocal_control[-1].gen_break(builder, line)

    builder.push_loop_stack(loop_block, done_block)
    transform_try_except(builder, try_body, [(None, None, except_body)], else_body, line)
    builder.pop_loop_stack()

    builder.goto_and_activate(done_block)
    return builder.read(result, line)


def emit_await(builder: IRBuilder, val: Value, line: int) -> Value:
    return emit_yield_from_or_await(builder, val, line, is_await=True)


def transform_yield_expr(builder: IRBuilder, expr: YieldExpr) -> Value:
    if builder.fn_info.is_coroutine:
        builder.error("async generators are unimplemented", expr.line)

    if expr.expr:
        retval = builder.accept(expr.expr)
    else:
        retval = builder.builder.none()
    return emit_yield(builder, retval, expr.line)


def transform_yield_from_expr(builder: IRBuilder, o: YieldFromExpr) -> Value:
    return emit_yield_from_or_await(builder, builder.accept(o.expr), o.line, is_await=False)


def transform_await_expr(builder: IRBuilder, o: AwaitExpr) -> Value:
    return emit_yield_from_or_await(builder, builder.accept(o.expr), o.line, is_await=True)


def transform_match_stmt(builder: IRBuilder, m: MatchStmt) -> None:
    m.accept(MatchVisitor(builder, m))


def transform_type_alias_stmt(builder: IRBuilder, s: TypeAliasStmt) -> None:
    line = s.line
    # Use "_typing" to avoid importing "typing", as the latter can be expensive.
    # "_typing" includes everything we need here.
    mod = builder.call_c(import_op, [builder.load_str("_typing")], line)
    type_params = create_type_params(builder, mod, s.type_args, s.line)

    type_alias_type = builder.py_get_attr(mod, "TypeAliasType", line)
    args = [builder.load_str(s.name.name), builder.none()]
    arg_names: list[str | None] = [None, None]
    arg_kinds = [ARG_POS, ARG_POS]
    if s.type_args:
        args.append(builder.new_tuple(type_params, line))
        arg_names.append("type_params")
        arg_kinds.append(ARG_NAMED)
    alias = builder.py_call(type_alias_type, args, line, arg_names=arg_names, arg_kinds=arg_kinds)

    # Use primitive to set function used to lazily compute type alias type value.
    # The value needs to be lazily computed to match Python runtime behavior, but
    # Python public APIs don't support this, so we use a C primitive.
    compute_fn = s.value.accept(builder.visitor)
    builder.builder.primitive_op(set_type_alias_compute_function_op, [alias, compute_fn], line)

    target = builder.get_assignment_target(s.name)
    builder.assign(target, alias, line)
