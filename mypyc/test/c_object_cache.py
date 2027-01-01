"""Cache of compiled lib-rt C files, to speed up mypyc run tests.

These are the C support files that are linked into every compiled extension.
Compiling them is slow compared to compiling a typical test case, so we only do
it once per test session and share the object files between all tests.

This doesn't include the librt package (librt.strings, etc.), which contains
separate extension modules that compiled code can import. See librt_cache.py
for how tests build it.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import sysconfig as std_sysconfig
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import IO, Any

import pytest

C_OBJECT_CACHE_DIR = pytest.StashKey[str]()


def optional_lib_rt_files() -> list[str]:
    """Return lib-rt C files that are only needed by some tests.

    New dependencies defined in mypyc.ir.deps are included automatically.
    """
    from mypyc.ir import deps

    # This one isn't defined in mypyc.ir.deps.
    sources = ["internal/librt_internal_api.c"]
    for value in vars(deps).values():
        if isinstance(value, deps.SourceDep):
            sources.append(value.path)
        elif isinstance(value, deps.Capsule):
            sources.append(value.internal_dep().path)
    return sources


def compile_jobs() -> int:
    """Return how many C compiler processes to use when filling the cache.

    Other test workers are idle while they wait for the cache, so we can use as many
    processes as there are workers. If tests aren't run in parallel, use all CPUs.
    """
    workers = os.environ.get("PYTEST_XDIST_WORKER_COUNT")
    return int(workers) if workers else os.cpu_count() or 1


@contextmanager
def redirect_output_fds(file: IO[bytes]) -> Iterator[None]:
    """Redirect stdout and stderr to a file, including output from subprocesses."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [(fd, os.dup(fd)) for fd in (1, 2)]
    try:
        for fd, _ in saved:
            os.dup2(file.fileno(), fd)
        yield
    finally:
        for fd, saved_fd in saved:
            os.dup2(saved_fd, fd)
            os.close(saved_fd)


def get_cached_objects(
    cache_root: str, *, opt_level: str, experimental_features: bool, jobs: int
) -> dict[str, str]:
    """Return a dict from C file names (relative to lib-rt) to object files.

    Compile the files first if this is the first test that needs them.
    """
    from mypyc.build import get_cflags, import_distutils, include_dir
    from mypyc.common import RUNTIME_C_FILES

    ccompiler, sysconfig = import_distutils()
    compiler = ccompiler.new_compiler()
    sysconfig.customize_compiler(compiler)
    if sys.platform == "win32" and std_sysconfig.get_config_var("Py_GIL_DISABLED"):
        # Setuptools also does this in build_ext, since on Windows pyconfig.h is shared
        # with the default build.
        compiler.define_macro("Py_GIL_DISABLED", "1")
    cflags = get_cflags(
        compiler_type=compiler.compiler_type,
        opt_level=opt_level,
        experimental_features=experimental_features,
    )
    names = list(RUNTIME_C_FILES) + optional_lib_rt_files()
    sources = [os.path.join(include_dir(), name) for name in names]
    include_dirs = [include_dir()]
    for plat_specific in (False, True):
        path = sysconfig.get_python_inc(plat_specific=plat_specific)
        if path and path not in include_dirs:
            include_dirs.append(path)
    include_dirs.extend(
        os.path.join(include_dir(), subdir)
        for subdir in sorted({os.path.dirname(name) for name in names} - {""})
    )
    # Tests can use different build options, and each combination needs its own files.
    configuration = (
        compiler.compiler_type,
        getattr(compiler, "compiler_so", None),  # Not defined for MSVC
        cflags,
        include_dirs,
        [(var, os.environ.get(var)) for var in ("CC", "CXX", "CFLAGS", "CPPFLAGS")],
    )
    key = hashlib.sha256(repr(configuration).encode()).hexdigest()[:16]
    build_dir = os.path.join(cache_root, key)
    objects = compiler.object_filenames(sources, output_dir=build_dir)
    # This only exists if the build finished, so that we never use a partial build.
    marker = os.path.join(build_dir, ".complete")
    # If the build fails, remember the error so that the remaining tests fail quickly.
    failed_marker = os.path.join(cache_root, key + ".failed")
    # Import here, since conftest.py imports this module, and filelock may not be available
    # if only running mypy tests (e.g. when testing Pyodide wheels).
    import filelock

    with filelock.FileLock(os.path.join(cache_root, key + ".lock"), timeout=300):
        if os.path.isfile(failed_marker):
            with open(failed_marker, encoding="utf-8") as f:
                raise RuntimeError(f.read())
        if not os.path.isfile(marker):
            shutil.rmtree(build_dir, ignore_errors=True)
            # The compiler would also create these, but not in a thread-safe way.
            for obj in objects:
                os.makedirs(os.path.dirname(obj), exist_ok=True)

            if compiler.compiler_type == "msvc":
                # This would otherwise happen on first use, but not in a thread-safe way.
                compiler.initialize()

            def compile_one(source: str) -> None:
                compiler.compile(
                    [source],
                    output_dir=build_dir,
                    include_dirs=include_dirs,
                    extra_postargs=cflags,
                )

            with tempfile.TemporaryFile() as output_file:
                try:
                    with (
                        redirect_output_fds(output_file),
                        ThreadPoolExecutor(max_workers=jobs) as executor,
                    ):
                        # Use list() to propagate exceptions.
                        list(executor.map(compile_one, sources))
                except Exception as err:
                    output_file.seek(0)
                    output = output_file.read().decode("utf-8", errors="replace")
                    message = f"Compiling lib-rt files failed: {err}\n\n{output}"
                    with open(failed_marker, "w", encoding="utf-8") as f:
                        f.write(message)
                    raise RuntimeError(message) from err
            with open(marker, "w") as f:
                f.write("ok\n")
    return dict(zip(names, objects))


def link_cached_objects(extensions: list[Any], objects: dict[str, str], build_dir: str) -> None:
    """Make extensions use cached object files instead of compiling the lib-rt files.

    This is called from the setup.py of each test, and build_dir is where the test
    has its copies of the lib-rt files.
    """
    objects_by_source = {
        os.path.abspath(os.path.join(build_dir, name)): obj for name, obj in objects.items()
    }
    for ext in extensions:
        sources = []
        for source in ext.sources:
            obj = objects_by_source.get(os.path.abspath(source))
            if obj is None:
                sources.append(source)
            else:
                ext.extra_objects.append(obj)
        ext.sources = sources
