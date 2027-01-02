"""
This module is for (more basic) type operations that should not depend on is_subtype(),
meet_types(), join_types() etc. We don't want to keep them in mypy/types.py for two reasons:
* Reduce the size of that module.
* Reduce use of get_proper_type() in types.py to avoid cyclic imports
  expand_type <-> types, if we move get_proper_type() to the former.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import cast

from mypy.nodes import ARG_STAR, ARG_STAR2, FuncItem, TypeAlias
from mypy.types import (
    AnyType,
    CallableType,
    Instance,
    LiteralType,
    NoneType,
    Overloaded,
    ParamSpecType,
    ProperType,
    TupleType,
    Type,
    TypeAliasType,
    TypedDictType,
    TypeType,
    TypeVarId,
    TypeVarTupleType,
    TypeVarType,
    UninhabitedType,
    UnionType,
    UnpackType,
    flatten_nested_unions,
    get_proper_type,
    get_proper_types,
    split_with_prefix_and_suffix,
)


def flatten_types(types: Iterable[Type]) -> Iterable[Type]:
    for t in types:
        tp = get_proper_type(t)
        if isinstance(tp, UnionType):
            yield from flatten_types(tp.items)
        else:
            yield t


def strip_type(typ: Type) -> Type:
    """Make a copy of type without 'debugging info' (function name)."""
    orig_typ = typ
    typ = get_proper_type(typ)
    if isinstance(typ, CallableType):
        return typ.copy_modified(name=None)
    elif isinstance(typ, Overloaded):
        return Overloaded([cast(CallableType, strip_type(item)) for item in typ.items])
    else:
        return orig_typ


def is_invalid_recursive_alias(seen_nodes: set[TypeAlias], target: Type) -> bool:
    """Flag aliases like A = Union[int, A], T = tuple[int, *T] (and similar mutual aliases).

    Such aliases don't make much sense, and cause problems in later phases.
    """
    if isinstance(target, TypeAliasType):
        if target.alias in seen_nodes:
            return True
        assert target.alias, f"Unfixed type alias {target.type_ref}"
        return is_invalid_recursive_alias(seen_nodes | {target.alias}, get_proper_type(target))
    assert isinstance(target, ProperType)
    if not isinstance(target, (UnionType, TupleType)):
        return False
    if isinstance(target, UnionType):
        return any(is_invalid_recursive_alias(seen_nodes, item) for item in target.items)
    for item in target.items:
        if isinstance(item, UnpackType):
            if is_invalid_recursive_alias(seen_nodes, item.type):
                return True
    return False


class _RecursiveAliasTypeFormCycleFinder:
    """Find recursive aliases whose cycle goes through a type[...] (or TypeForm[...]) item.

    Expanding a type alias application that appears as an item of `type[...]` forces the
    item to a proper type in TypeType.make_normalized(). If that expansion gets back to
    the alias being defined, get_proper_type() recurses forever.

    The walk below expands alias applications lazily and never calls get_proper_type() on
    them, since doing so is exactly what loops on such aliases. The stack keeps track of
    the alias applications that are currently being expanded; a cycle is reported only if
    it is reached while forcing the item of a type[...] or TypeForm[...].
    """

    def __init__(self, alias: TypeAlias) -> None:
        self.stack: list[tuple[TypeAlias, tuple[Type, ...]]] = [
            (alias, tuple(alias.alias_tvars))
        ]

    def _resolve(
        self, t: Type, env: dict[TypeVarId, Type]
    ) -> tuple[Type, dict[TypeVarId, Type]]:
        """Substitute type variables from env, dropping consumed variables.

        Type variables are dropped once substituted, so that a replacement containing
        the same type variable (as in `G = Union[T, G[List[T]]]`) doesn't expand forever;
        this mirrors how ExpandTypeVisitor doesn't look inside a substituted value.
        """
        seen: set[TypeVarId] = set()
        while isinstance(t, (TypeVarType, TypeVarTupleType, ParamSpecType)):
            if t.id in seen or t.id not in env:
                break
            seen.add(t.id)
            repl = env[t.id]
            if repl is t:
                break
            env = {k: v for k, v in env.items() if k not in seen}
            t = repl
        return t, env

    def _is_active(self, alias: TypeAlias) -> bool:
        return any(active is alias for active, _ in self.stack)

    def _is_active_application(self, alias: TypeAlias, args: list[Type]) -> bool:
        for active, active_args in self.stack:
            if active is alias and len(active_args) == len(args):
                if all(a == b for a, b in zip(active_args, args)):
                    return True
        return False

    def _extend_env(
        self, alias: TypeAlias, args: list[Type], env: dict[TypeVarId, Type]
    ) -> dict[TypeVarId, Type]:
        new_env = dict(env)
        if alias.tvar_tuple_index is None:
            for tvar, arg in zip(alias.alias_tvars, args):
                new_env[tvar.id] = arg
        else:
            prefix = alias.tvar_tuple_index
            suffix = len(alias.alias_tvars) - prefix - 1
            start, middle, end = split_with_prefix_and_suffix(tuple(args), prefix, suffix)
            tvar = alias.alias_tvars[prefix]
            assert isinstance(tvar, TypeVarTupleType)
            new_env[tvar.id] = TupleType(list(middle), tvar.tuple_fallback)
            for v, sub in zip(
                alias.alias_tvars[:prefix] + alias.alias_tvars[prefix + 1 :], start + end
            ):
                new_env[v.id] = sub
        return new_env

    def _walk_normal(self, t: Type, env: dict[TypeVarId, Type]) -> bool:
        """Walk a type in a normal (non-forced) position."""
        t, env = self._resolve(t, env)
        if isinstance(t, TypeAliasType):
            alias = t.alias
            if alias is None or not t.args:
                # Non-generic alias nodes are left unexpanded by traversers, so they
                # cannot cause unbounded expansion here.
                return False
            if alias.no_args:
                return any(self._walk_normal(arg, env) for arg in t.args)
            if self._is_active_application(alias, t.args):
                return False
            self.stack.append((alias, tuple(t.args)))
            try:
                return self._walk_forced(
                    alias.target, self._extend_env(alias, t.args, env)
                )
            finally:
                self.stack.pop()
        return self._walk_proper(t, env)

    def _walk_forced(
        self,
        t: Type,
        env: dict[TypeVarId, Type],
        *,
        split_unions: bool = False,
        in_type_form: bool = False,
    ) -> bool:
        """Walk a type whose alias expansion is forced to a proper type.

        If split_unions is set, unions are normalized like TypeType.make_normalized() does.
        in_type_form tells whether we are forcing the item of a type[...] or TypeForm[...].
        """
        pushed = 0
        while True:
            t, env = self._resolve(t, env)
            if not isinstance(t, TypeAliasType):
                break
            alias = t.alias
            if alias is None:
                return False
            if alias.no_args:
                return any(self._walk_normal(arg, env) for arg in t.args)
            if self._is_active(alias):
                # Expanding this alias again at the top level would loop in
                # get_proper_type(); only report it if forced by a type[...] item.
                return in_type_form
            self.stack.append((alias, tuple(t.args)))
            pushed += 1
            env = self._extend_env(alias, t.args, env)
            t = alias.target
        try:
            # We must not expand aliases here, so plain isinstance() is intentional.
            if isinstance(t, UnionType):  # type: ignore[misc]
                if split_unions:
                    return any(
                        self._walk_forced(
                            item, env, split_unions=True, in_type_form=True
                        )
                        for item in t.items
                    )
                return any(self._walk_normal(item, env) for item in t.items)
            return self._walk_proper(t, env)
        finally:
            del self.stack[len(self.stack) - pushed :]

    def _walk_proper(self, t: Type, env: dict[TypeVarId, Type]) -> bool:
        """Walk the components of a proper type, mostly in normal positions."""
        if isinstance(t, TypeAliasType):
            return False
        # The caller only passes types that were not expanded on purpose, so plain
        # isinstance() checks are safe here (and get_proper_type() would recurse).
        if isinstance(t, TypeType):  # type: ignore[misc]
            return self._walk_forced(
                t.item, env, split_unions=not t.is_type_form, in_type_form=True
            )
        if isinstance(t, UnionType):  # type: ignore[misc]
            return any(self._walk_normal(item, env) for item in t.items)
        if isinstance(t, Instance):  # type: ignore[misc]
            return any(self._walk_normal(arg, env) for arg in t.args)
        if isinstance(t, TupleType):  # type: ignore[misc]
            for item in t.items:
                if isinstance(item, UnpackType):
                    item = item.type
                if self._walk_normal(item, env):
                    return True
            return False
        if isinstance(t, CallableType):  # type: ignore[misc]
            for item in t.arg_types:
                if self._walk_normal(item, env):
                    return True
            for item in (t.ret_type, t.type_guard, t.type_is):
                if item is not None and self._walk_normal(item, env):
                    return True
            return False
        if isinstance(t, Overloaded):  # type: ignore[misc]
            return any(self._walk_normal(item, env) for item in t.items)
        if isinstance(t, TypedDictType):  # type: ignore[misc]
            return any(self._walk_normal(item, env) for item in t.items.values())
        if isinstance(t, UnpackType):
            return self._walk_normal(t.type, env)
        if isinstance(t, ParamSpecType):
            return any(self._walk_normal(item, env) for item in t.prefix.arg_types)
        return False

    def find_cycle(self, target: Type) -> bool:
        return self._walk_normal(target, {})


def is_invalid_recursive_alias_through_type_form(alias: TypeAlias, target: Type) -> bool:
    """Flag recursive aliases whose expansion cycle goes through a type[...] item.

    Examples:
        type Meta[T] = type[T]
        type X = Meta[X]            # type[...] of itself
        type Y = list[Meta[Y]]      # also, list[type[Y]]
        type Z = int | Meta[Z]
    """
    return _RecursiveAliasTypeFormCycleFinder(alias).find_cycle(target)


def get_bad_type_type_item(item: Type) -> str | None:
    """Prohibit types like Type[Type[...]].

    Such types are explicitly prohibited by PEP 484. Also, they cause problems
    with recursive types like T = Type[T], because internal representation of
    TypeType item is normalized (i.e. always a proper type).

    Also forbids `Type[Literal[...]]`, because typing spec does not allow it.
    """
    # TODO: what else cannot be present in `type[...]`?
    item = get_proper_type(item)
    if isinstance(item, TypeType):
        return "Type[...]"
    if isinstance(item, LiteralType):
        return "Literal[...]"
    if isinstance(item, UnionType):
        items = [
            bad_item
            for typ in flatten_nested_unions(item.items)
            if (bad_item := get_bad_type_type_item(typ)) is not None
        ]
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        return f"Union[{', '.join(items)}]"
    return None


def is_union_with_any(tp: Type) -> bool:
    """Is this a union with Any or a plain Any type?"""
    tp = get_proper_type(tp)
    if isinstance(tp, AnyType):
        return True
    if not isinstance(tp, UnionType):
        return False
    return any(is_union_with_any(t) for t in get_proper_types(tp.items))


def is_generic_instance(tp: Type) -> bool:
    tp = get_proper_type(tp)
    return isinstance(tp, Instance) and bool(tp.args)


def is_overlapping_none(t: Type) -> bool:
    t = get_proper_type(t)
    return isinstance(t, NoneType) or (
        isinstance(t, UnionType) and any(isinstance(get_proper_type(e), NoneType) for e in t.items)
    )


def remove_optional(typ: Type) -> Type:
    typ = get_proper_type(typ)
    if isinstance(typ, UnionType):
        return UnionType.make_union(
            [t for t in typ.items if not isinstance(get_proper_type(t), NoneType)]
        )
    elif isinstance(typ, NoneType):
        return UninhabitedType()
    else:
        return typ


def is_self_type_like(typ: Type, *, is_classmethod: bool) -> bool:
    """Does this look like a self-type annotation?"""
    typ = get_proper_type(typ)
    if not is_classmethod:
        return isinstance(typ, TypeVarType)
    if not isinstance(typ, TypeType):
        return False
    return isinstance(typ.item, TypeVarType)


def store_argument_type(
    defn: FuncItem, i: int, typ: CallableType, named_type: Callable[[str, list[Type]], Instance]
) -> None:
    arg_type = typ.arg_types[i]
    if typ.arg_kinds[i] == ARG_STAR:
        if isinstance(arg_type, ParamSpecType):
            pass
        elif isinstance(arg_type, UnpackType):
            unpacked_type = get_proper_type(arg_type.type)
            if isinstance(unpacked_type, TupleType):
                # Instead of using Tuple[Unpack[Tuple[...]]], just use Tuple[...]
                arg_type = unpacked_type
            elif (
                isinstance(unpacked_type, Instance)
                and unpacked_type.type.fullname == "builtins.tuple"
            ):
                arg_type = unpacked_type
            else:
                # TODO: verify that we can only have a TypeVarTuple here.
                arg_type = TupleType(
                    [arg_type],
                    fallback=named_type("builtins.tuple", [named_type("builtins.object", [])]),
                )
        else:
            # builtins.tuple[T] is typing.Tuple[T, ...]
            arg_type = named_type("builtins.tuple", [arg_type])
    elif typ.arg_kinds[i] == ARG_STAR2:
        if not isinstance(arg_type, ParamSpecType) and not typ.unpack_kwargs:
            arg_type = named_type("builtins.dict", [named_type("builtins.str", []), arg_type])
    defn.arguments[i].variable.type = arg_type
