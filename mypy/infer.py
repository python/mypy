"""Utilities for type argument inference."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from mypy.constraints import (
    SUBTYPE_OF,
    SUPERTYPE_OF,
    Constraint,
    filter_imprecise_kinds,
    filter_satisfiable,
    infer_constraints,
    infer_constraints_for_callable,
)
from mypy.nodes import ArgKind
from mypy.solve import solve_constraints
from mypy.subtypes import is_subtype
from mypy.types import (
    CallableType,
    Instance,
    ParamSpecType,
    Type,
    TypeVarLikeType,
    TypeVarType,
    UnionType,
    get_proper_type,
    has_type_vars,
)


class ArgumentInferContext:
    """Type argument inference context.

    We need this because we pass around ``Mapping`` and ``Iterable`` types.
    These types are only known by ``TypeChecker`` itself.
    It is required for ``*`` and ``**`` argument inference.

    https://github.com/python/mypy/issues/11144
    """

    def __init__(self, mapping_type: Instance, iterable_type: Instance) -> None:
        self.mapping_type: Final = mapping_type
        self.iterable_type: Final = iterable_type


def infer_function_type_arguments(
    callee_type: CallableType,
    arg_types: Sequence[Type | None],
    arg_kinds: list[ArgKind],
    arg_names: Sequence[str | None] | None,
    formal_to_actual: list[list[int]],
    context: ArgumentInferContext,
    strict: bool = True,
    allow_polymorphic: bool = False,
    extra_constraints: list[Constraint] | None = None,
) -> tuple[list[Type | None], list[TypeVarLikeType]]:
    """Infer the type arguments of a generic function.

    Return an array of lower bound types for the type variables -1 (at
    index 0), -2 (at index 1), etc. A lower bound is None if a value
    could not be inferred.

    Arguments:
      callee_type: the target generic function
      arg_types: argument types at the call site (each optional; if None,
                 we are not considering this argument in the current pass)
      arg_kinds: nodes.ARG_* values for arg_types
      formal_to_actual: mapping from formal to actual variable indices
    """
    # Infer constraints.
    constraints = infer_constraints_for_callable(
        callee_type, arg_types, arg_kinds, arg_names, formal_to_actual, context
    )
    if extra_constraints:
        constraints += extra_constraints
        # Combining extra constraints may shadow precise constraints by imprecise ones.
        if any(isinstance(v, ParamSpecType) for v in callee_type.variables):
            constraints = filter_imprecise_kinds(constraints)
    # https://github.com/python/mypy/issues/22451
    # To solve this, args as UnionTypes or arg of Callable with return type as UnionType handling is added
    if any(
        # args are UnionTypes
        isinstance(formal := get_proper_type(parameter), UnionType)
        or (
            # arg has a Callable with return type as UnionType
            isinstance(formal, CallableType)
            and isinstance(get_proper_type(formal.ret_type), UnionType)
        )
        for parameter in callee_type.arg_types
    ):
        constraints.extend(
            _infer_union_constraints(
                callee_type, arg_types, arg_kinds, formal_to_actual, constraints
            )
        )

    # Solve constraints.
    return solve_constraints(callee_type.variables, constraints, strict, allow_polymorphic)


def _infer_union_constraints(
    callee_type: CallableType,
    arg_types: Sequence[Type | None],
    arg_kinds: list[ArgKind],
    formal_to_actual: list[list[int]],
    existing_constraints: list[Constraint],
) -> list[Constraint]:
    """Try to assign each generic argument to an arm of its type-variable union."""
    type_vars = callee_type.variables
    if not (
        type_vars
        and len(arg_types) == len(formal_to_actual)
        and all(
            len(matches) == 1 for matches in formal_to_actual
        )  # Only 1 mapped arg per params; no default or *args/**kwargs values
        and all(not kind.is_star() for kind in arg_kinds)  # No *args/**kwargs
        and not has_type_vars(callee_type.ret_type)  # Return type does not have type vars
        and all(not var.has_default() for var in type_vars)  # No default handling for type vars
    ):
        return []

    variables = set(type_vars)
    constrained_vars = {bound.type_var for bound in existing_constraints}
    bounds: dict[TypeVarLikeType, Constraint] = {}
    for formal_type, matches in zip(callee_type.arg_types, formal_to_actual):
        if not has_type_vars(formal_type):
            continue
        # Resolve any alias on the parameter type
        formal = get_proper_type(formal_type)
        if isinstance(formal, TypeVarType) and formal in variables:
            continue
        # Get the type of the argument mapped to this parameter
        actual = get_proper_type(arg_types[matches[0]])
        if isinstance(formal, CallableType) and isinstance(actual, CallableType):
            return_type = get_proper_type(formal.ret_type)
            if not isinstance(return_type, UnionType):
                continue
            if actual.variables:
                return []
            # Callable returns supply lower bounds in the same direction as direct arguments.
            formal = return_type
            actual = get_proper_type(actual.ret_type)
        if not isinstance(formal, UnionType) or not isinstance(actual, Instance):
            return []
        # Checks if Union of TypeVars and some other non-TypeVars type,
        # then can ignore the TypeVars resolution if the other type already matches the actual
        if any(not has_type_vars(arm) and is_subtype(actual, arm) for arm in formal.items):
            continue
        if not set(formal.items) <= variables:
            return []
        if any(
            bound.op == SUPERTYPE_OF
            and bound.origin_type_var in formal.items
            and is_subtype(actual, bound.target)
            for bound in existing_constraints
        ):
            continue

        # An earlier argument may already have chosen this arm.
        candidates = []
        for var in type_vars:
            if var in formal.items and var.id not in constrained_vars:
                previous = bounds.get(var)
                target = UnionType.make_union([previous.target, actual]) if previous else actual
                candidates.append(Constraint(var, SUPERTYPE_OF, target))
        if not (viable := filter_satisfiable(candidates)):
            return []
        bound = viable[0]
        bounds[bound.origin_type_var] = bound
    return list(bounds.values())


def infer_type_arguments(
    type_vars: Sequence[TypeVarLikeType],
    template: Type,
    actual: Type,
    is_supertype: bool = False,
    skip_unsatisfied: bool = False,
    erase_types: bool = True,
) -> tuple[list[Type | None], list[Constraint]]:
    # Like infer_function_type_arguments, but only match a single type
    # against a generic type.
    constraints = infer_constraints(
        template, actual, SUPERTYPE_OF if is_supertype else SUBTYPE_OF, erase_types=erase_types
    )
    solutions, _ = solve_constraints(type_vars, constraints, skip_unsatisfied=skip_unsatisfied)
    return solutions, constraints
