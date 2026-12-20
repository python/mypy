import types

from typing import TypeVar, Iterable

T = TypeVar('T')

class int: pass
class str: pass

def any(i: Iterable[T]) -> bool: pass

class dict: pass
