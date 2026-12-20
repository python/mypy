# builtins stub used in NotImplemented related cases.

import types

class object:
    def __init__(self) -> None: pass

class type: pass
class bool: pass
class int: pass
class str: pass
class dict: pass
class tuple: pass
class list: pass

from types import NotImplementedType
NotImplemented: NotImplementedType

class BaseException: pass
