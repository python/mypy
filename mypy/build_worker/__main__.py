from __future__ import annotations

import gc

# Imports create many long-lived objects, so running GC during them is a waste of time.
# GC is enabled again in the main function of the worker.
gc.disable()

from mypy.build_worker.worker import console_entry

if __name__ == "__main__":
    console_entry()
