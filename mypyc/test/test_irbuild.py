"""Test cases for IR generation."""

from __future__ import annotations

import functools
import os.path
import sys

from mypy.errors import CompileError
from mypy.test.config import test_temp_dir
from mypy.test.data import DataDrivenTestCase
from mypyc.common import TOP_LEVEL_NAME
from mypyc.ir.pprint import format_func
from mypyc.test.testutil import (
    ICODE_GEN_BUILTINS,
    MypycDataSuite,
    assert_test_output,
    build_ir_for_single_file,
    infer_ir_build_options_from_test_name,
    make_process_temp_dir,
    remove_comment_lines,
    replace_word_size,
    use_custom_builtins,
)

files = [
    "irbuild-basic.test",
    "irbuild-int.test",
    "irbuild-bool.test",
    "irbuild-lists.test",
    "irbuild-tuple.test",
    "irbuild-dict.test",
    "irbuild-set.test",
    "irbuild-str.test",
    "irbuild-bytes.test",
    "irbuild-float.test",
    "irbuild-frozenset.test",
    "irbuild-statements.test",
    "irbuild-nested.test",
    "irbuild-classes.test",
    "irbuild-final.test",
    "irbuild-optional.test",
    "irbuild-any.test",
    "irbuild-generics.test",
    "irbuild-try.test",
    "irbuild-strip-asserts.test",
    "irbuild-i64.test",
    "irbuild-i32.test",
    "irbuild-i16.test",
    "irbuild-i8.test",
    "irbuild-u8.test",
    "irbuild-u64.test",
    "irbuild-u32.test",
    "irbuild-u16.test",
    "irbuild-vec-i64.test",
    "irbuild-vec-misc.test",
    "irbuild-vec-t.test",
    "irbuild-vec-nested.test",
    "irbuild-vectorcall.test",
    "irbuild-unreachable.test",
    "irbuild-isinstance.test",
    "irbuild-dunders.test",
    "irbuild-singledispatch.test",
    "irbuild-constant-fold.test",
    "irbuild-glue-methods.test",
    "irbuild-math.test",
    "irbuild-weakref.test",
    "irbuild-librt-strings.test",
    "irbuild-librt-random.test",
    "irbuild-base64.test",
    "irbuild-threading.test",
    "irbuild-time.test",
    "irbuild-match.test",
]

if sys.version_info >= (3, 12):
    files.append("irbuild-python312.test")

if sys.version_info >= (3, 14):
    files.append("irbuild-python314.test")

if sys.version_info >= (3, 15):
    files.append("irbuild-python315.test")


@functools.cache
def shared_mypy_cache_dir() -> str:
    """Return a cache directory shared by test cases, so that fixtures are only processed once."""
    return make_process_temp_dir("mypyc-irbuild-cache-")


class TestGenOps(MypycDataSuite):
    files = files
    base_path = test_temp_dir
    optional_out = True

    def run_case(self, testcase: DataDrivenTestCase) -> None:
        """Perform a runtime checking transformation test case."""
        options = infer_ir_build_options_from_test_name(testcase.name)
        if options is None:
            # Skipped test case
            return
        with use_custom_builtins(os.path.join(self.data_prefix, ICODE_GEN_BUILTINS), testcase):
            expected_output = remove_comment_lines(testcase.output)
            expected_output = replace_word_size(expected_output)
            name = testcase.name
            # If a test case defines extra modules using [file ...] or uses custom fixtures
            # (e.g. [typing ...]), don't use the shared cache. Otherwise, another test case
            # could pick up a cached module with the same name.
            cache_dir = None if testcase.files else shared_mypy_cache_dir()
            try:
                ir = build_ir_for_single_file(testcase.input, options, cache_dir=cache_dir)
            except CompileError as e:
                actual = e.messages
            else:
                actual = []
                for fn in ir:
                    if fn.name == TOP_LEVEL_NAME and not name.endswith("_toplevel"):
                        continue
                    actual.extend(format_func(fn))

            assert_test_output(testcase, actual, "Invalid source code output", expected_output)
