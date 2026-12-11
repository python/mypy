"""Transform class definitions from the mypy AST form to IR."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from typing import Final

from mypy.nodes import (
    ARG_POS,
    EXCLUDED_ENUM_ATTRIBUTES,
    TYPE_VAR_TUPLE_KIND,
    AssignmentStmt,
    CallExpr,
    ClassDef,
    Decorator,
    EllipsisExpr,
    ExpressionStmt,
    FuncDef,
    IndexExpr,
    Lvalue,
    MemberExpr,
    NameExpr,
    OverloadedFuncDef,
    PassStmt,
    StrExpr,
    TempNode,
    TypeInfo,
    TypeParam,
    Var,
    is_class_var,
)
from mypy.types import Instance, UnboundType, get_proper_type
from mypyc.common import (
    GENERATOR_HELPER_NAME,
    MYPYC_DEFAULTS_SETUP,
    MYPYC_WARN_DEPRECATED,
    PROPSET_PREFIX,
)
from mypyc.ir.class_ir import ClassIR, NonExtClassInfo
from mypyc.ir.func_ir import FUNC_STATICMETHOD, FuncDecl, FuncIR, FuncSignature
from mypyc.ir.ops import (
    NAMESPACE_TYPE,
    BasicBlock,
    Branch,
    Call,
    InitStatic,
    LoadAddress,
    LoadErrorValue,
    LoadStatic,
    MethodCall,
    Register,
    Return,
    SetAttr,
    TupleSet,
    Value,
)
from mypyc.ir.rtypes import RType, bool_rprimitive, dict_rprimitive, object_rprimitive
from mypyc.irbuild.builder import IRBuilder, create_type_params
from mypyc.irbuild.constant_fold import check_native_int_final
from mypyc.irbuild.function import (
    gen_deprecation_warning,
    gen_property_getter_ir,
    gen_property_setter_ir,
    handle_ext_method,
    handle_non_ext_method,
    load_type,
)
from mypyc.irbuild.util import (
    dataclass_type,
    default_attr_name,
    get_class_deprecations,
    get_func_def,
    is_constant,
    is_dataclass_decorator,
)
from mypyc.primitives.dict_ops import dict_new_op, exact_dict_set_item_op
from mypyc.primitives.generic_ops import (
    iter_op,
    next_op,
    py_get_item_op,
    py_hasattr_op,
    py_setattr_op,
)
from mypyc.primitives.misc_ops import (
    dataclass_sleight_of_hand,
    import_op,
    isinstance_type,
    not_implemented_op,
    py_calc_meta_op,
    py_init_subclass_op,
    py_resolve_bases_op,
    pytype_from_template_op,
    type_object_op,
)
from mypyc.subtype import is_subtype


def transform_class_def(builder: IRBuilder, cdef: ClassDef) -> None:
    """Create IR for a class definition.

    This can generate both extension (native) and non-extension
    classes.  These are generated in very different ways. In the
    latter case we construct a Python type object at runtime by doing
    the equivalent of "type(name, bases, dict)" in IR. Extension
    classes are defined via C structs that are generated later in
    mypyc.codegen.emitclass.

    This is the main entry point to this module.
    """
    if cdef.info not in builder.mapper.type_to_ir:
        builder.error("Nested class definitions not supported", cdef.line)
        return

    ir = builder.mapper.type_to_ir[cdef.info]

    # We do this check here because the base field of parent
    # classes aren't necessarily populated yet at
    # prepare_class_def time.
    if any(ir.base_mro[i].base != ir.base_mro[i + 1] for i in range(len(ir.base_mro) - 1)):
        builder.error("Multiple inheritance is not supported (except for traits)", cdef.line)

    if ir.allow_interpreted_subclasses:
        for parent in ir.mro:
            if not parent.allow_interpreted_subclasses:
                builder.error(
                    'Base class "{}" does not allow interpreted subclasses'.format(
                        parent.fullname
                    ),
                    cdef.line,
                )

    # Currently, we only create non-extension classes for classes that are
    # decorated or inherit from Enum. Classes decorated with @trait do not
    # apply here, and are handled in a different way.
    if ir.is_ext_class:
        cls_type = dataclass_type(cdef)
        if cls_type is None:
            cls_builder: ClassBuilder = ExtClassBuilder(builder, cdef)
        elif cls_type in ["dataclasses", "attr-auto"]:
            cls_builder = DataClassBuilder(builder, cdef)
        elif cls_type == "attr":
            cls_builder = AttrsClassBuilder(builder, cdef)
        else:
            raise ValueError(cls_type)
    else:
        cls_builder = NonExtClassBuilder(builder, cdef)

    # Set up class body context so that intra-class ClassVar references
    # (e.g. C = A | B where A is defined earlier in the same class) can be
    # resolved from the class being built instead of module globals.
    builder.class_body_classvars = {}
    builder.class_body_obj = cls_builder.class_body_obj()
    builder.class_body_ir = ir

    for stmt in cdef.defs.body:
        if (
            isinstance(stmt, (FuncDef, Decorator, OverloadedFuncDef))
            and stmt.name == GENERATOR_HELPER_NAME
        ):
            builder.error(
                f'Method name "{stmt.name}" is reserved for mypyc internal use', stmt.line
            )

        if isinstance(stmt, OverloadedFuncDef) and stmt.is_property:
            if isinstance(cls_builder, NonExtClassBuilder):
                # properties with both getters and setters in non_extension
                # classes not supported
                builder.error("Property setters not supported in non-extension classes", stmt.line)
            for item in stmt.items:
                with builder.catch_errors(stmt.line):
                    cls_builder.add_method(get_func_def(item))
        elif isinstance(stmt, (FuncDef, Decorator, OverloadedFuncDef)):
            # Ignore plugin generated methods (since they have no
            # bodies to compile and will need to have the bodies
            # provided by some other mechanism.)
            if cdef.info.names[stmt.name].plugin_generated:
                continue
            with builder.catch_errors(stmt.line):
                cls_builder.add_method(get_func_def(stmt))
        elif isinstance(stmt, PassStmt) or (
            isinstance(stmt, ExpressionStmt) and isinstance(stmt.expr, EllipsisExpr)
        ):
            continue
        elif isinstance(stmt, AssignmentStmt):
            if len(stmt.lvalues) != 1:
                builder.error("Multiple assignment in class bodies not supported", stmt.line)
                continue
            lvalue = stmt.lvalues[0]
            if not isinstance(lvalue, NameExpr):
                builder.error(
                    "Only assignment to variables is supported in class bodies", stmt.line
                )
                continue
            check_native_int_final(builder, stmt)
            # We want to collect class variables in a dictionary for both real
            # non-extension classes and fake dataclass ones.
            cls_builder.add_attr(lvalue, stmt)
            # Track this ClassVar so subsequent class body statements can reference it.
            if is_class_var(lvalue) or stmt.is_final_def:
                assert isinstance(lvalue.node, Var), lvalue.node
                builder.class_body_classvars[lvalue.node] = None

        elif isinstance(stmt, ExpressionStmt) and isinstance(stmt.expr, StrExpr):
            # Docstring. Ignore
            pass
        else:
            builder.error("Unsupported statement in class body", stmt.line)

    # Clear class body context (nested classes are rejected above, so no need to save/restore).
    builder.class_body_classvars = {}
    builder.class_body_obj = None
    builder.class_body_ir = None

    # Generate implicit property setters/getters
    for name, decl in ir.method_decls.items():
        if decl.implicit and decl.is_prop_getter:
            getter_ir = gen_property_getter_ir(builder, decl, cdef, ir.is_trait)
            builder.functions.append(getter_ir)
            ir.methods[getter_ir.decl.name] = getter_ir

            setter_ir = None
            setter_name = PROPSET_PREFIX + name
            if setter_name in ir.method_decls:
                setter_ir = gen_property_setter_ir(
                    builder, ir.method_decls[setter_name], cdef, ir.is_trait
                )
                builder.functions.append(setter_ir)
                ir.methods[setter_name] = setter_ir

            ir.properties[name] = (getter_ir, setter_ir)
            # TODO: Generate glue method if needed?
            # TODO: Do we need interpreted glue methods? Maybe not?

    cls_builder.finalize(ir)


class ClassBuilder:
    """Create IR for a class definition.

    This is an abstract base class.
    """

    def __init__(self, builder: IRBuilder, cdef: ClassDef) -> None:
        self.builder = builder
        self.cdef = cdef
        self.attrs_to_cache: list[tuple[Lvalue, RType]] = []

    @abstractmethod
    def add_method(self, fdef: FuncDef) -> None:
        """Add a method to the class IR"""

    @abstractmethod
    def add_attr(self, lvalue: NameExpr, stmt: AssignmentStmt) -> None:
        """Add an attribute to the class IR"""

    @abstractmethod
    def finalize(self, ir: ClassIR) -> None:
        """Perform any final operations to complete the class IR"""

    def class_body_obj(self) -> Value | None:
        """Return the object to use for loading class attributes during class body init.

        For extension classes, this is the type object. For non-extension classes,
        this is the class dict. Returns None if not applicable.
        """
        return None


class NonExtClassBuilder(ClassBuilder):
    def __init__(self, builder: IRBuilder, cdef: ClassDef) -> None:
        super().__init__(builder, cdef)
        self.non_ext = self.create_non_ext_info()

    def class_body_obj(self) -> Value | None:
        return self.non_ext.dict

    def create_non_ext_info(self) -> NonExtClassInfo:
        builder, cdef = self.builder, self.cdef
        generic_base = None
        type_params = None
        if cdef.type_args:
            # Create type parameters first, since base class expressions can refer to them.
            generic_base, tvs = make_generic_base_class(
                builder, cdef.fullname, cdef.type_args, cdef.line
            )
            type_params = builder.new_tuple(tvs, cdef.line)
        non_ext_bases = populate_non_ext_bases(builder, cdef, generic_base)
        orig_bases = None
        if uses_non_ext_base_exprs(cdef):
            orig_bases = non_ext_bases
            non_ext_bases = builder.call_c(py_resolve_bases_op, [non_ext_bases], cdef.line)
        non_ext_metaclass = find_non_ext_metaclass(builder, cdef, non_ext_bases)
        non_ext_dict = setup_non_ext_dict(builder, cdef, non_ext_metaclass, non_ext_bases)
        if type_params is not None:
            builder.call_c(
                exact_dict_set_item_op,
                [non_ext_dict, builder.load_str("__type_params__"), type_params],
                cdef.line,
            )
        # We populate __annotations__ for non-extension classes
        # because dataclasses uses it to determine which attributes to compute on.
        # TODO: Maybe generate more precise types for annotations
        non_ext_anns = builder.call_c(dict_new_op, [], cdef.line)
        return NonExtClassInfo(
            non_ext_dict, non_ext_bases, non_ext_anns, non_ext_metaclass, orig_bases
        )

    def add_method(self, fdef: FuncDef) -> None:
        handle_non_ext_method(self.builder, self.non_ext, self.cdef, fdef)

    def add_attr(self, lvalue: NameExpr, stmt: AssignmentStmt) -> None:
        add_non_ext_class_attr_ann(self.builder, self.non_ext, lvalue, stmt)
        add_non_ext_class_attr(
            self.builder, self.non_ext, lvalue, stmt, self.cdef, self.attrs_to_cache
        )

    def finalize(self, ir: ClassIR) -> None:
        # Dynamically create the class via the type constructor
        non_ext_class = load_non_ext_class(self.builder, ir, self.non_ext, self.cdef.line)
        decorated_class = load_decorated_class(self.builder, self.cdef, non_ext_class)
        type_obj = decorated_class
        if ir.is_decorated:
            type_obj = load_decorated_class_type(
                self.builder, non_ext_class, decorated_class, self.cdef.line
            )

        # Try to avoid contention when using free threading.
        self.builder.set_immortal_if_free_threaded(type_obj, self.cdef.line)
        if type_obj is not decorated_class:
            self.builder.set_immortal_if_free_threaded(decorated_class, self.cdef.line)

        # Save the class object
        self.builder.add(
            InitStatic(type_obj, self.cdef.name, self.builder.module_name, NAMESPACE_TYPE)
        )

        # Add the decorated class to the dict
        self.builder.call_c(
            exact_dict_set_item_op,
            [
                self.builder.load_globals_dict(),
                self.builder.load_str(self.cdef.name),
                decorated_class,
            ],
            self.cdef.line,
        )

        # Cache any cacheable class attributes
        cache_class_attrs(self.builder, self.attrs_to_cache, self.cdef)


class ExtClassBuilder(ClassBuilder):
    def __init__(self, builder: IRBuilder, cdef: ClassDef) -> None:
        super().__init__(builder, cdef)
        # If the class is not decorated, generate an extension class for it.
        self.type_obj: Value = allocate_class(builder, cdef)
        # The @deprecated decorators of the class that emit a warning. They aren't
        # applied at runtime (see add_deprecations).
        self.deprecation_warnings = [d for d in get_class_deprecations(cdef) if d.emits_warning]

    def class_body_obj(self) -> Value | None:
        return self.type_obj

    def add_method(self, fdef: FuncDef) -> None:
        if fdef.name == "__init_subclass__" and self.deprecation_warnings:
            # Creating a subclass of a deprecated class emits the warning. The runtime
            # decorator wraps an __init_subclass__ that the class defines to do this.
            self.builder.fdefs_to_deprecations[fdef] = (
                self.deprecation_warnings + self.builder.fdefs_to_deprecations.get(fdef, [])
            )
        handle_ext_method(self.builder, self.cdef, fdef)

    def add_attr(self, lvalue: NameExpr, stmt: AssignmentStmt) -> None:
        # Variable declaration with no body
        if isinstance(stmt.rvalue, TempNode):
            return
        # Only treat marked class variables as class variables.
        if not (is_class_var(lvalue) or stmt.is_final_def):
            return
        typ = self.builder.load_native_type_object(self.cdef.fullname)
        value = self.builder.accept(stmt.rvalue)
        self.builder.primitive_op(
            py_setattr_op, [typ, self.builder.load_str(lvalue.name), value], stmt.line
        )
        if self.builder.non_function_scope() and stmt.is_final_def:
            self.builder.init_final_static(lvalue, value, self.cdef.name)

    def finalize(self, ir: ClassIR) -> None:
        # Call __init_subclass__ after class attributes have been set
        self.builder.call_c(py_init_subclass_op, [self.type_obj], self.cdef.line)

        # Under separate compilation, prepare.py pre-registers the decl iff
        # the class has its own default attribute assignments to emit, so we
        # can skip the body walk entirely when it isn't present. Without
        # separate compilation, find_attr_initializers walks the MRO so that
        # inherited defaults are reflected in ir.attrs_with_defaults (relied
        # on by the attribute-definedness analysis), so we always run it.
        if not self.builder.options.separate or MYPYC_DEFAULTS_SETUP in ir.method_decls:
            attrs_with_defaults, default_assignments = find_attr_initializers(
                self.builder, self.cdef
            )
            ir.attrs_with_defaults.update(attrs_with_defaults)
            generate_attr_defaults_init(self.builder, self.cdef, default_assignments)
        create_ne_from_eq(self.builder, self.cdef)
        self.add_deprecations(ir)

    def add_deprecations(self, ir: ClassIR) -> None:
        """Deprecate the class if it's decorated with @deprecated (PEP 702).

        These decorators aren't applied at runtime (see get_class_deprecations in
        mypyc.irbuild.util). Set __deprecated__ like they do, and generate a function that
        emits their warnings. The generated C code calls it when an instance of the class
        itself (but not of a subclass) is created, and in __init_subclass__ if the class
        doesn't define it (see mypyc.codegen.emitclass).
        """
        deprecations = get_class_deprecations(self.cdef)
        if not deprecations:
            return
        builder = self.builder
        # The outermost decorator would be applied last.
        message, _, _, line = deprecations[0]
        builder.primitive_op(
            py_setattr_op,
            [self.type_obj, builder.load_str("__deprecated__"), builder.load_str(message)],
            line,
        )
        if not self.deprecation_warnings:
            return
        builder.enter(MYPYC_WARN_DEPRECATED, ret_type=bool_rprimitive)
        for deprecation in self.deprecation_warnings:
            gen_deprecation_warning(builder, deprecation)
        builder.add(Return(builder.true()))
        arg_regs, args, blocks, ret_type, _ = builder.leave()
        decl = FuncDecl(
            MYPYC_WARN_DEPRECATED,
            ir.name,
            builder.module_name,
            FuncSignature(args, ret_type),
            FUNC_STATICMETHOD,
            internal=True,
        )
        # This isn't added to ir.methods, so that it doesn't get a vtable entry. The
        # layout of the vtable would otherwise depend on a decorator argument (category)
        # that doesn't affect the interface of the module as mypy sees it, and modules
        # with subclasses wouldn't be recompiled in incremental mode when it changes.
        ir.method_decls[MYPYC_WARN_DEPRECATED] = decl
        builder.functions.append(FuncIR(decl, arg_regs, blocks, self.cdef.line))


class DataClassBuilder(ExtClassBuilder):
    # controls whether an __annotations__ attribute should be added to the class
    # __dict__.  This is not desirable for attrs classes where auto_attribs is
    # disabled, as attrs will reject it.
    add_annotations_to_dict = True

    def __init__(self, builder: IRBuilder, cdef: ClassDef) -> None:
        super().__init__(builder, cdef)
        self.non_ext = self.create_non_ext_info()

    def create_non_ext_info(self) -> NonExtClassInfo:
        """Set up a NonExtClassInfo to track dataclass attributes.

        In addition to setting up a normal extension class for dataclasses,
        we also collect its class attributes like a non-extension class so
        that we can hand them to the dataclass decorator.
        """
        return NonExtClassInfo(
            self.builder.call_c(dict_new_op, [], self.cdef.line),
            self.builder.add(TupleSet([], self.cdef.line)),
            self.builder.call_c(dict_new_op, [], self.cdef.line),
            self.builder.add(LoadAddress(type_object_op.type, type_object_op.src, self.cdef.line)),
        )

    def get_type_annotation(self, stmt: AssignmentStmt) -> TypeInfo | None:
        # We populate __annotations__ because dataclasses uses it to determine
        # which attributes to compute on.
        ann_type = get_proper_type(stmt.type)
        if isinstance(ann_type, Instance):
            return ann_type.type
        return None

    def add_attr(self, lvalue: NameExpr, stmt: AssignmentStmt) -> None:
        add_non_ext_class_attr_ann(
            self.builder, self.non_ext, lvalue, stmt, self.get_type_annotation
        )
        add_non_ext_class_attr(
            self.builder, self.non_ext, lvalue, stmt, self.cdef, self.attrs_to_cache
        )
        super().add_attr(lvalue, stmt)

    def finalize(self, ir: ClassIR) -> None:
        """Generate code to finish instantiating a dataclass.

        This works by replacing all of the attributes on the class
        (which will be descriptors) with whatever they would be in a
        non-extension class, calling dataclass, then switching them back.

        The resulting class is an extension class and instances of it do not
        have a __dict__ (unless something else requires it).
        All methods written explicitly in the source are compiled and
        may be called through the vtable while the methods generated
        by dataclasses are interpreted and may not be.

        (If we just called dataclass without doing this, it would think that all
        of the descriptors for our attributes are default values and generate an
        incorrect constructor. We need to do the switch so that dataclass gets the
        appropriate defaults.)
        """
        super().finalize(ir)
        assert self.type_obj
        add_dunders_to_non_ext_dict(
            self.builder, self.non_ext, self.cdef.line, self.add_annotations_to_dict
        )
        dec = self.builder.accept(
            next(d for d in self.cdef.decorators if is_dataclass_decorator(d))
        )
        dataclass_type_val = self.builder.load_str(dataclass_type(self.cdef) or "unknown")
        self.builder.call_c(
            dataclass_sleight_of_hand,
            [dec, self.type_obj, self.non_ext.dict, self.non_ext.anns, dataclass_type_val],
            self.cdef.line,
        )


class AttrsClassBuilder(DataClassBuilder):
    """Create IR for an attrs class where auto_attribs=False (the default).

    When auto_attribs is enabled, attrs classes behave similarly to dataclasses
    (i.e. types are stored as annotations on the class) and are thus handled
    by DataClassBuilder, but when auto_attribs is disabled the types are
    provided via attr.ib(type=...)
    """

    add_annotations_to_dict = False

    def get_type_annotation(self, stmt: AssignmentStmt) -> TypeInfo | None:
        if isinstance(stmt.rvalue, CallExpr):
            # find the type arg in `attr.ib(type=str)`
            callee = stmt.rvalue.callee
            if (
                isinstance(callee, MemberExpr)
                and callee.fullname in ["attr.ib", "attr.attr"]
                and "type" in stmt.rvalue.arg_names
            ):
                index = stmt.rvalue.arg_names.index("type")
                type_name = stmt.rvalue.args[index]
                if isinstance(type_name, NameExpr) and isinstance(type_name.node, TypeInfo):
                    lvalue = stmt.lvalues[0]
                    assert isinstance(lvalue, NameExpr), lvalue
                    return type_name.node
        return None


def allocate_class(builder: IRBuilder, cdef: ClassDef) -> Value:
    # OK AND NOW THE FUN PART
    base_exprs = cdef.base_type_exprs + cdef.removed_base_type_exprs
    new_style_type_args = cdef.type_args
    if new_style_type_args:
        generic_base, _ = make_generic_base_class(
            builder, cdef.fullname, new_style_type_args, cdef.line
        )
        bases = [generic_base]
    else:
        bases = []

    if base_exprs or new_style_type_args:
        bases.extend([builder.accept(x) for x in base_exprs])
        tp_bases = builder.new_tuple(bases, cdef.line)
    else:
        tp_bases = builder.add(LoadErrorValue(object_rprimitive, is_borrowed=True))
    modname = builder.load_str(builder.module_name)
    template = builder.add(
        LoadStatic(object_rprimitive, cdef.name + "_template", builder.module_name, NAMESPACE_TYPE)
    )
    # Create the class
    tp = builder.call_c(pytype_from_template_op, [template, tp_bases, modname], cdef.line)

    # Set type object to be immortal if free threaded, as otherwise reference count contention
    # can cause a big performance hit.
    builder.set_immortal_if_free_threaded(tp, cdef.line)

    # Immediately fix up the trait vtables, before doing anything with the class.
    ir = builder.mapper.type_to_ir[cdef.info]
    if not ir.is_trait and not ir.builtin_base:
        builder.add(
            Call(
                FuncDecl(
                    cdef.name + "_trait_vtable_setup",
                    None,
                    builder.module_name,
                    FuncSignature([], bool_rprimitive),
                ),
                [],
                cdef.line,
            )
        )
        builder.add_coroutine_setup_call(cdef.name, tp)

    # Populate a '__mypyc_attrs__' field containing the list of attrs
    builder.primitive_op(
        py_setattr_op,
        [
            tp,
            builder.load_str("__mypyc_attrs__"),
            create_mypyc_attrs_tuple(builder, builder.mapper.type_to_ir[cdef.info], cdef.line),
        ],
        cdef.line,
    )

    # Save the class
    builder.add(InitStatic(tp, cdef.name, builder.module_name, NAMESPACE_TYPE))

    # Add it to the dict
    builder.call_c(
        exact_dict_set_item_op,
        [builder.load_globals_dict(), builder.load_str(cdef.name), tp],
        cdef.line,
    )

    return tp


def make_generic_base_class(
    builder: IRBuilder, fullname: str, type_args: list[TypeParam], line: int
) -> tuple[Value, list[Value]]:
    """Construct Generic[...] base class object for a new-style generic class (Python 3.12).

    Also return the created type parameter objects.
    """
    mod = builder.call_c(import_op, [builder.load_str("_typing")], line)
    tvs = create_type_params(builder, mod, type_args, line)
    args = []
    for tv, type_param in zip(tvs, type_args):
        if type_param.kind == TYPE_VAR_TUPLE_KIND:
            # Evaluate *Ts for a TypeVarTuple
            it = builder.primitive_op(iter_op, [tv], line)
            tv = builder.call_c(next_op, [it], line)
        args.append(tv)

    gent = builder.py_get_attr(mod, "Generic", line)
    if len(args) == 1:
        arg = args[0]
    else:
        arg = builder.new_tuple(args, line)

    base = builder.primitive_op(py_get_item_op, [gent, arg], line)
    return base, tvs


# Mypy uses these internally as base classes of TypedDict classes. These are
# lies and don't have any runtime equivalent.
MAGIC_TYPED_DICT_CLASSES: Final[tuple[str, ...]] = (
    "typing._TypedDict",
    "typing_extensions._TypedDict",
)


def uses_non_ext_base_exprs(cdef: ClassDef) -> bool:
    """Should the base classes of a non-extension class be evaluated as written?

    Resolved base types erase Generic[...] bases and type arguments, but they are
    needed at runtime, e.g. to make the class generic. Any bases are missing from
    resolved base types, so Python must determine the bases and instance layout.
    """
    info = cdef.info
    if info.is_named_tuple or info.typeddict_type is not None:
        # These have synthesized base classes that need special casing.
        return False
    return bool(
        info.fallback_to_any
        or cdef.type_args
        or cdef.removed_base_type_exprs
        or any(isinstance(expr, IndexExpr) for expr in cdef.base_type_exprs)
    )


def populate_non_ext_bases(
    builder: IRBuilder, cdef: ClassDef, generic_base: Value | None
) -> Value:
    """Create base class tuple of a non-extension class.

    The tuple is passed to the metaclass constructor, after resolving __mro_entries__
    if uses_non_ext_base_exprs(cdef) is true. If given, generic_base is the implicit
    Generic[...] base of a new-style generic class.
    """
    is_named_tuple = cdef.info.is_named_tuple
    ir = builder.mapper.type_to_ir[cdef.info]
    for base_type in cdef.info.bases:
        # Add the current class to the base classes list of concrete subclasses.
        base_ir = builder.mapper.type_to_ir.get(base_type.type)
        if base_ir is not None and base_ir.children is not None:
            base_ir.children.append(ir)

    if uses_non_ext_base_exprs(cdef):
        # Mypy removes Generic[...] bases, so restore source order before evaluation.
        base_exprs = sorted(
            cdef.base_type_exprs + cdef.removed_base_type_exprs,
            key=lambda expr: (expr.line, expr.column),
        )
        items = [builder.accept(expr) for expr in base_exprs]
        if generic_base is not None:
            items.append(generic_base)
        return builder.new_tuple(items, cdef.line)

    bases = []
    for cls in (b.type for b in cdef.info.bases):
        if cls.fullname == "builtins.object":
            continue
        if is_named_tuple and cls.fullname in (
            "typing.Sequence",
            "typing.Iterable",
            "typing.Collection",
            "typing.Reversible",
            "typing.Container",
            "typing.Sized",
        ):
            # HAX: Synthesized base classes added by mypy don't exist at runtime, so skip them.
            #      This could break if they were added explicitly, though...
            continue
        if cls.fullname in MAGIC_TYPED_DICT_CLASSES:
            # HAX: Mypy internally represents TypedDict classes differently from what
            #      should happen at runtime. Replace with something that works.
            module = "typing"
            name = "_TypedDict"
            base = builder.get_module_attr(module, name, cdef.line)
        elif is_named_tuple and cls.fullname == "builtins.tuple":
            name = "_NamedTuple"
            base = builder.get_module_attr("typing", name, cdef.line)
        else:
            # The base may be a nested class such as "mod.Outer.Inner".
            attrs = cls.fullname[len(cls.module_name) + 1 :].split(".")
            if cls.module_name == builder.current_module:
                base = builder.load_global_str(attrs[0], cdef.line)
            else:
                # The module may not have been imported yet, for example if the base class
                # was imported through a re-export, or if the module is only imported in
                # a function body, so import it if needed.
                base = builder.get_module_attr(cls.module_name, attrs[0], cdef.line)
            for attr in attrs[1:]:
                base = builder.py_get_attr(base, attr, cdef.line)
        bases.append(base)
        if cls.fullname in MAGIC_TYPED_DICT_CLASSES:
            # The remaining base classes are synthesized by mypy and should be ignored.
            break
    return builder.new_tuple(bases, cdef.line)


def find_non_ext_metaclass(builder: IRBuilder, cdef: ClassDef, bases: Value) -> Value:
    """Find the metaclass of a class from its defs and bases."""
    if cdef.metaclass:
        declared_metaclass = builder.accept(cdef.metaclass)
    else:
        if cdef.info.typeddict_type is not None:
            # The metaclass for class-based TypedDict is typing._TypedDictMeta.
            # We can't easily calculate it generically, so special case it.
            return builder.get_module_attr("typing", "_TypedDictMeta", cdef.line)
        elif cdef.info.is_named_tuple:
            # The metaclass for class-based NamedTuple is typing.NamedTupleMeta.
            # We can't easily calculate it generically, so special case it.
            return builder.get_module_attr("typing", "NamedTupleMeta", cdef.line)

        declared_metaclass = builder.add(
            LoadAddress(type_object_op.type, type_object_op.src, cdef.line)
        )

    return builder.call_c(py_calc_meta_op, [declared_metaclass, bases], cdef.line)


def setup_non_ext_dict(
    builder: IRBuilder, cdef: ClassDef, metaclass: Value, bases: Value
) -> Value:
    """Initialize the class dictionary for a non-extension class.

    This class dictionary is passed to the metaclass constructor.
    """
    # Check if the metaclass defines a __prepare__ method, and if so, call it.
    has_prepare = builder.primitive_op(
        py_hasattr_op, [metaclass, builder.load_str("__prepare__")], cdef.line
    )

    non_ext_dict = Register(dict_rprimitive)

    true_block, false_block, exit_block = BasicBlock(), BasicBlock(), BasicBlock()
    builder.add_bool_branch(has_prepare, true_block, false_block)

    builder.activate_block(true_block)
    cls_name = builder.load_str(cdef.name)
    prepare_meth = builder.py_get_attr(metaclass, "__prepare__", cdef.line)
    prepare_dict = builder.py_call(prepare_meth, [cls_name, bases], cdef.line)
    builder.assign(non_ext_dict, prepare_dict, cdef.line)
    builder.goto(exit_block)

    builder.activate_block(false_block)
    builder.assign(non_ext_dict, builder.call_c(dict_new_op, [], cdef.line), cdef.line)
    builder.goto(exit_block)
    builder.activate_block(exit_block)

    return non_ext_dict


def add_non_ext_class_attr_ann(
    builder: IRBuilder,
    non_ext: NonExtClassInfo,
    lvalue: NameExpr,
    stmt: AssignmentStmt,
    get_type_info: Callable[[AssignmentStmt], TypeInfo | None] | None = None,
) -> None:
    """Add a class attribute to __annotations__ of a non-extension class."""
    # FIXME: try to better preserve the special forms and type parameters of generics.
    typ: Value | None = None
    if get_type_info is not None:
        type_info = get_type_info(stmt)
        if type_info:
            # NOTE: Using string type information is similar to using
            # `from __future__ import annotations` in standard python.
            # NOTE: For string types we need to use the fullname since it
            # includes the module. If string type doesn't have the module,
            # @dataclass will try to get the current module and fail since the
            # current module is not in sys.modules.
            if builder.current_module == type_info.module_name and stmt.line < type_info.line:
                typ = builder.load_str(type_info.fullname)
            else:
                typ = load_type_for_annotation(builder, type_info, stmt)

    if typ is None:
        # FIXME: if get_type_info is not provided, don't fall back to stmt.type?
        ann_type = get_proper_type(stmt.type)
        if (
            isinstance(stmt.unanalyzed_type, UnboundType)
            and stmt.unanalyzed_type.original_str_expr is not None
        ):
            # Annotation is a forward reference, so don't attempt to load the actual
            # type and load the string instead.
            #
            # TODO: is it possible to determine whether a non-string annotation is
            # actually a forward reference due to the __annotations__ future?
            typ = builder.load_str(stmt.unanalyzed_type.original_str_expr)
        elif isinstance(ann_type, Instance):
            typ = load_type_for_annotation(builder, ann_type.type, stmt)
        else:
            typ = builder.add(LoadAddress(type_object_op.type, type_object_op.src, stmt.line))

    key = builder.load_str(lvalue.name)
    builder.call_c(exact_dict_set_item_op, [non_ext.anns, key, typ], stmt.line)


def load_type_for_annotation(
    builder: IRBuilder, type_info: TypeInfo, stmt: AssignmentStmt
) -> Value:
    """Load the class object of a class named in an annotation in a class body.

    A native class doesn't exist until its class statement has run, which may not have
    happened yet: its module may not have been imported (for example if it's only imported
    under TYPE_CHECKING), or it may be defined later in this module, or be the non-extension
    class being defined. Python doesn't evaluate annotations like these with
    "from __future__ import annotations", so use the name of the class instead in that case.
    """
    typ = load_type(builder, type_info, stmt.unanalyzed_type, stmt.line)
    if type_info not in builder.mapper.type_to_ir:
        return typ
    # The class object is NULL if the class doesn't exist yet
    result = Register(object_rprimitive)
    missing, present, done = BasicBlock(), BasicBlock(), BasicBlock()
    builder.add(Branch(typ, missing, present, Branch.IS_ERROR))
    builder.activate_block(present)
    builder.assign(result, typ, stmt.line)
    builder.goto(done)
    builder.activate_block(missing)
    builder.assign(result, builder.load_str(type_info.fullname), stmt.line)
    builder.goto_and_activate(done)
    return result


def add_non_ext_class_attr(
    builder: IRBuilder,
    non_ext: NonExtClassInfo,
    lvalue: NameExpr,
    stmt: AssignmentStmt,
    cdef: ClassDef,
    attr_to_cache: list[tuple[Lvalue, RType]],
) -> None:
    """Add a class attribute to __dict__ of a non-extension class."""
    # Only add the attribute to the __dict__ if the assignment is of the form:
    # x: type = value (don't add attributes of the form 'x: type' to the __dict__).
    if not isinstance(stmt.rvalue, TempNode):
        rvalue = builder.accept(stmt.rvalue)
        builder.add_to_non_ext_dict(non_ext, lvalue.name, rvalue, stmt.line)
        # We cache enum attributes to speed up enum attribute lookup since they
        # are final.
        if (
            cdef.info.bases
            # Enum class must be the last parent class.
            and cdef.info.bases[-1].type.is_enum
            # Skip these since Enum will remove it
            and lvalue.name not in EXCLUDED_ENUM_ATTRIBUTES
        ):
            # Enum values are always boxed, so use object_rprimitive.
            attr_to_cache.append((lvalue, object_rprimitive))


def find_attr_initializers(
    builder: IRBuilder, cdef: ClassDef
) -> tuple[set[str], list[tuple[AssignmentStmt, str]]]:
    """Find initializers of attributes in a class body.

    Under separate compilation, only this class's own body is walked, and
    generate_attr_defaults_init emits a runtime call to the parent's
    __mypyc_defaults_setup so inherited defaults are produced by chaining,
    not by inlining. Walking the MRO here would break under separate=True
    with mypy's incremental cache: a base class loaded from the cache has
    an empty ClassDef.defs.body (mypy/nodes.py::ClassDef.serialize doesn't
    serialize the class body), so inherited assignments would be silently
    dropped and the subclass's __mypyc_defaults_setup would leave inherited
    slots in the "undefined" state at runtime.

    Without separate compilation, all modules are parsed in the same pass
    and the MRO walk is safe; we keep the original inline-all behavior
    there as an optimization (no chain call needed for instance creation).
    """
    cls = builder.mapper.type_to_ir[cdef.info]
    if cls.builtin_base:
        return set(), []

    attrs_with_defaults: set[str] = set()
    default_assignments: dict[str, tuple[AssignmentStmt, str]] = {}

    # TODO: Support nested statements
    if builder.options.separate:
        infos: list[TypeInfo] = [cdef.info]
    else:
        infos = list(reversed(cdef.info.mro))

    for info in infos:
        info_ir = builder.mapper.type_to_ir.get(info)
        if info_ir is None:
            continue
        info_cls_type = dataclass_type(info.defn)
        for stmt in info.defn.defs.body:
            if not isinstance(stmt, AssignmentStmt):
                continue
            name = default_attr_name(stmt, info_ir, info_cls_type)
            if name is None:
                continue
            attrs_with_defaults.add(name)
            # Keep only the last default per name: initializer stores don't free an earlier value.
            default_assignments.pop(name, None)
            default_assignments[name] = (stmt, info.module_name)

    return attrs_with_defaults, list(default_assignments.values())


def generate_attr_defaults_init(
    builder: IRBuilder, cdef: ClassDef, default_assignments: list[tuple[AssignmentStmt, str]]
) -> None:
    """Generate an initialization method for default attr values (from class vars).

    Under separate compilation, the emitted __mypyc_defaults_setup chains to
    the nearest ancestor that has the method (Python __init__ style), then
    sets only this class's own defaults; inherited defaults are produced by
    the chain at runtime. The ancestor lookup uses cls.mro[1:] and relies on
    prepare.py having registered the FuncDecl on every class that needs one
    before any IR build runs. IR build within a compilation group proceeds
    in filename order, so this class may be IR-built before its base, and a
    method_decls lookup that depended on the base having been IR-built first
    would miss. Without separate compilation, find_attr_initializers has
    already collected the full MRO's defaults into default_assignments, one
    per attribute name, so we inline them all as before.
    """
    cls = builder.mapper.type_to_ir[cdef.info]
    if cls.builtin_base:
        return

    parent_with_defaults: ClassIR | None = None
    if builder.options.separate:
        for ancestor in cls.mro[1:]:
            if MYPYC_DEFAULTS_SETUP in ancestor.method_decls:
                parent_with_defaults = ancestor
                break

    if not default_assignments and parent_with_defaults is None:
        return

    with builder.enter_method(cls, MYPYC_DEFAULTS_SETUP, bool_rprimitive):
        self_var = builder.self()

        # Chain to parent's setup so inherited defaults run first; propagate
        # its False return so a parent default that raised still aborts
        # instance creation rather than being silently swallowed here.
        if parent_with_defaults is not None:
            decl = parent_with_defaults.method_decl(MYPYC_DEFAULTS_SETUP)
            parent_ok = builder.builder.call(decl, [self_var], [ARG_POS], [None], cdef.line)
            fail_block, continue_block = BasicBlock(), BasicBlock()
            builder.add(Branch(parent_ok, continue_block, fail_block, Branch.BOOL))
            builder.activate_block(fail_block)
            builder.add(Return(builder.false()))
            builder.activate_block(continue_block)

        for stmt, origin_module in default_assignments:
            lvalue = stmt.lvalues[0]
            assert isinstance(lvalue, NameExpr), lvalue
            if not stmt.is_final_def and not is_constant(stmt.rvalue):
                builder.warning("Unsupported default attribute value", stmt.rvalue.line)

            attr_type = cls.attr_type(lvalue.name)
            # When the default comes from a parent in a different module,
            # set the globals lookup module so NameExpr references resolve
            # against the correct module's globals dict.
            builder.globals_lookup_module = (
                origin_module if origin_module != builder.module_name else None
            )
            try:
                # The rvalue was also transformed in the class body.
                val = builder.coerce(
                    builder.accept(stmt.rvalue, allow_duplicate=True), attr_type, stmt.line
                )
            finally:
                builder.globals_lookup_module = None
            init = SetAttr(self_var, lvalue.name, val, stmt.rvalue.line)
            # The parent's setup may have stored a default for an inherited attribute
            # already, so use a regular store, which releases it. Separate builds don't
            # treat any attribute as always defined, so the store checks for NULL first.
            if parent_with_defaults is None or not any(
                lvalue.name in base.attributes for base in cls.mro[1:]
            ):
                init.mark_as_initializer()
            builder.add(init)

        builder.add(Return(builder.true()))


def create_ne_from_eq(builder: IRBuilder, cdef: ClassDef) -> None:
    """Create a "__ne__" method from a "__eq__" method (if only latter exists)."""
    cls = builder.mapper.type_to_ir[cdef.info]
    if cls.has_method("__eq__") and not cls.has_method("__ne__"):
        gen_glue_ne_method(builder, cls, cdef.line)


def gen_glue_ne_method(builder: IRBuilder, cls: ClassIR, line: int) -> None:
    """Generate a "__ne__" method from a "__eq__" method."""
    eq_sig = cls.method_sig("__eq__")
    strict_typing = builder.options.strict_dunders_typing
    with builder.enter_method(cls, "__ne__", eq_sig.ret_type):
        rhs_type = eq_sig.args[1].type
        rhs_arg = builder.add_argument("rhs", rhs_type)
        eqval = builder.add(MethodCall(builder.self(), "__eq__", [rhs_arg], line))

        can_return_not_implemented = is_subtype(not_implemented_op.type, eq_sig.ret_type)
        return_bool = is_subtype(eq_sig.ret_type, bool_rprimitive)

        if not strict_typing or can_return_not_implemented:
            # If __eq__ returns NotImplemented, then __ne__ should also
            not_implemented_block, regular_block = BasicBlock(), BasicBlock()
            not_implemented = builder.add(
                LoadAddress(not_implemented_op.type, not_implemented_op.src, line)
            )
            builder.add(
                Branch(
                    builder.translate_is_op(eqval, not_implemented, "is", line),
                    not_implemented_block,
                    regular_block,
                    Branch.BOOL,
                )
            )
            builder.activate_block(regular_block)
            rettype = bool_rprimitive if return_bool and strict_typing else object_rprimitive
            retval = builder.coerce(
                builder.builder.unary_not(eqval, line, likely_bool=True), rettype, line
            )
            builder.add(Return(retval))
            builder.activate_block(not_implemented_block)
            builder.add(Return(not_implemented))
        else:
            rettype = bool_rprimitive if return_bool and strict_typing else object_rprimitive
            retval = builder.coerce(builder.unary_op(eqval, "not", line), rettype, line)
            builder.add(Return(retval))


def load_non_ext_class(
    builder: IRBuilder, ir: ClassIR, non_ext: NonExtClassInfo, line: int
) -> Value:
    cls_name = builder.load_str(ir.name)

    add_dunders_to_non_ext_dict(builder, non_ext, line)

    if non_ext.orig_bases is not None:
        changed = builder.builder.translate_is_op(
            non_ext.bases, non_ext.orig_bases, "is not", line
        )
        update, done = BasicBlock(), BasicBlock()
        builder.add_bool_branch(changed, update, done)
        builder.activate_block(update)
        builder.call_c(
            exact_dict_set_item_op,
            [non_ext.dict, builder.load_str("__orig_bases__"), non_ext.orig_bases],
            line,
        )
        builder.goto_and_activate(done)

    class_type_obj = builder.py_call(
        non_ext.metaclass, [cls_name, non_ext.bases, non_ext.dict], line
    )
    return class_type_obj


def load_decorated_class(builder: IRBuilder, cdef: ClassDef, type_obj: Value) -> Value:
    """Apply class decorators to create a decorated (non-extension) class object.

    Given a decorated ClassDef and a register containing a
    non-extension representation of the ClassDef created via the type
    constructor, applies the corresponding decorator functions on that
    decorated ClassDef and returns a register containing the decorated
    ClassDef.
    """
    decorators = cdef.decorators
    dec_class = type_obj
    for d in reversed(decorators):
        decorator = d.accept(builder.visitor)
        assert isinstance(decorator, Value), decorator
        dec_class = builder.py_call(decorator, [dec_class], dec_class.line)
    return dec_class


def load_decorated_class_type(
    builder: IRBuilder, undecorated: Value, decorated: Value, line: int
) -> Value:
    """Find the class object to use in type checks of a decorated non-extension class.

    A class decorator can replace the class with an object that isn't a class, such as
    a functools.cache wrapper. Instances still have the undecorated class as their type
    then, so use it. If the decorator returned a class (perhaps a new one, as
    six.add_metaclass does), use that.
    """
    result = Register(object_rprimitive)
    builder.assign(result, decorated, line)
    is_class = builder.primitive_op(isinstance_type, [decorated], line)
    not_class, done = BasicBlock(), BasicBlock()
    builder.add(Branch(is_class, done, not_class, Branch.BOOL))
    builder.activate_block(not_class)
    builder.assign(result, undecorated, line)
    builder.goto_and_activate(done)
    return result


def cache_class_attrs(
    builder: IRBuilder, attrs_to_cache: list[tuple[Lvalue, RType]], cdef: ClassDef
) -> None:
    """Add class attributes to be cached to the global cache."""
    typ = builder.load_native_type_object(cdef.info.fullname)
    for lval, rtype in attrs_to_cache:
        assert isinstance(lval, NameExpr), lval
        rval = builder.py_get_attr(typ, lval.name, cdef.line)
        builder.init_final_static(lval, rval, cdef.name, type_override=rtype)


def create_mypyc_attrs_tuple(builder: IRBuilder, ir: ClassIR, line: int) -> Value:
    attrs = [name for ancestor in ir.mro for name in ancestor.attributes]
    if ir.inherits_python:
        attrs.append("__dict__")
    items = [builder.load_str(attr) for attr in attrs]
    return builder.new_tuple(items, line)


def add_dunders_to_non_ext_dict(
    builder: IRBuilder, non_ext: NonExtClassInfo, line: int, add_annotations: bool = True
) -> None:
    if add_annotations:
        # Add __annotations__ to the class dict.
        builder.add_to_non_ext_dict(non_ext, "__annotations__", non_ext.anns, line)

    # We add a __doc__ attribute so if the non-extension class is decorated with the
    # dataclass decorator, dataclass will not try to look for __text_signature__.
    # https://github.com/python/cpython/blob/3.7/Lib/dataclasses.py#L957
    filler_doc_str = "mypyc filler docstring"
    builder.add_to_non_ext_dict(non_ext, "__doc__", builder.load_str(filler_doc_str), line)
    builder.add_to_non_ext_dict(non_ext, "__module__", builder.load_str(builder.module_name), line)
