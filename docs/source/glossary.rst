Glossary
========

This page gives short names for the type-system concepts used throughout the
mypy documentation. The examples use the terminology consistently so that a
``Foo[T]`` and a ``Foo[int]`` are easy to distinguish.

Type variable
------------

A :py:class:`typing.TypeVar` is a type-level variable that can be substituted
with a concrete type when a generic is used. ``T = TypeVar("T")`` declares an
unconstrained type variable. A **bound type variable** has a ``bound=``
constraint, such as ``TypeVar("T", bound=Base)``. A **constrained type
variable** lists the exact alternatives, such as ``TypeVar("T", int, str)``.

Generic
-------

A **generic class** or function is parameterized by one or more type
variables. In ``class Foo(Generic[T]): ...``, ``Foo`` is a generic class and
``T`` is its type parameter. A generic with more than one type variable is a
multi-parameter generic, for example ``class Pair(Generic[T, U]): ...``.

An **unparameterized generic** is written as ``Foo``. A **parameterized
instance** supplies type arguments, as in ``Foo[int]``. The act of supplying
type arguments is **parameterization**. Type checkers use the resulting type
when checking calls and attribute access.

Type alias
----------

A **type alias** gives a name to another type expression. For example,
``IntList = list[int]`` is an alias for ``list[int]``. A parameterized alias can
use type variables, while a concrete alias supplies their arguments. In modern
Python, an explicit ``type IntList = list[int]`` declaration (Python 3.12+) is
also a type alias.

Type argument and type parameter
--------------------------------

A **type parameter** is the variable declared by a generic definition, such as
``T`` in ``Foo(Generic[T])``. A **type argument** is the concrete type supplied
at a use site, such as ``int`` in ``Foo[int]``. A parameterized type therefore
has type arguments, and an unparameterized generic has not supplied them yet.

See also
--------

* :doc:`generics` for defining and using generic classes and functions.
* :doc:`more_types` for type aliases and advanced type expressions.
* :doc:`type_inference_and_annotations` for how mypy infers missing types.
