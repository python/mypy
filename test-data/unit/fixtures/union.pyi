# Builtins stub used in tuple-related test cases.

import types

from isinstance import isinstance
from typing import Iterable, TypeVar, Generic
T = TypeVar('T')

class object:
    def __init__(self): pass

class type: pass

class tuple(Generic[T]): pass

# We need int for indexing tuples.
class int: pass
class str: pass # For convenience
class dict: pass
