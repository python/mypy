"""Cache of compiled mypyc runtime library object files for run tests.

The lib-rt C files are compiled once per pytest session and build
configuration, and the object files are linked into each test extension.
All xdist workers share the same cache directory.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import IO, Any

import filelock
import pytest

RUNTIME_CACHE_DIR = pytest.StashKey[str]()

# This isn't used on Windows, since MSVC compiles the runtime files so quickly that
# caching them didn't make tests any faster.
USE_RUNTIME_CACHE = sys.platform != "win32"


def extra_runtime_sources() -> list[str]:
    """Return runtime C files that a test only needs in some cases.

    These are needed in addition to RUNTIME_C_FILES. The *_extra_ops.c files
    implement rarely used primitives, and they are kept separate so that they
    are only compiled when needed. The librt_*_api.c files are used to call
    librt modules from compiled code (they don't implement the modules).

    The list is derived from the SourceDep and Capsule constants in
    mypyc.ir.deps, so that new dependencies are cached automatically. Note that
    static_data.c is #included by init.c, so it must not be compiled separately.
    """
    from mypyc.ir import deps

    # This is used if depends_on_librt_internal is set, and has no SourceDep.
    sources = ["internal/librt_internal_api.c"]
    for value in vars(deps).values():
        if isinstance(value, deps.SourceDep):
            sources.append(value.path)
        elif isinstance(value, deps.Capsule):
            sources.append(value.internal_dep().path)
    return sources


def compile_jobs(config: pytest.Config) -> int:
    """Return how many C compiler processes to use when filling the cache.

    While one xdist worker compiles the runtime files, the other workers just
    wait, so we can run as many processes as there are workers. If not running
    in parallel (e.g. -n0), use the number of workers that -n auto would pick
    (this respects PYTEST_XDIST_AUTO_NUM_WORKERS).
    """
    count: object = os.environ.get("PYTEST_XDIST_WORKER_COUNT")
    if count is None and hasattr(config.hook, "pytest_xdist_auto_num_workers"):
        count = config.hook.pytest_xdist_auto_num_workers(config=config)
    try:
        return max(1, int(count))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return os.cpu_count() or 1


@contextmanager
def redirect_stderr_fd(file: IO[bytes]) -> Iterator[None]:
    """Redirect stderr to a file, including the stderr of subprocesses."""
    sys.stderr.flush()
    saved = os.dup(2)
    try:
        os.dup2(file.fileno(), 2)
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)


def get_runtime_objects(
    cache_root: str, *, opt_level: str, experimental_features: bool, jobs: int
) -> dict[str, str]:
    """Return a dict that maps runtime C file names to cached object files.

    The file names are relative to lib-rt. If the object files for this build
    configuration don't exist yet, compile them using up to 'jobs' compiler
    processes. A file lock ensures that only one worker compiles them.

    If the compilation fails, remember the error and raise it again on later calls,
    since otherwise each test would slowly try to compile the files again.
    """
    from mypyc.build import get_cflags, import_distutils, include_dir
    from mypyc.common import RUNTIME_C_FILES

    ccompiler, sysconfig = import_distutils()
    compiler: Any = ccompiler.new_compiler()
    sysconfig.customize_compiler(compiler)
    cflags = get_cflags(
        compiler_type=compiler.compiler_type,
        opt_level=opt_level,
        experimental_features=experimental_features,
    )
    names = list(RUNTIME_C_FILES) + extra_runtime_sources()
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
    # Cached objects can only be reused if the compiler, flags and include paths match.
    configuration = (
        compiler.compiler_type,
        compiler.compiler_so,
        cflags,
        include_dirs,
        [(var, os.environ.get(var)) for var in ("CC", "CXX", "CFLAGS", "CPPFLAGS")],
    )
    key = hashlib.sha256(repr(configuration).encode()).hexdigest()[:16]
    build_dir = os.path.join(cache_root, key)
    objects = compiler.object_filenames(sources, output_dir=build_dir)
    # This is written after everything has been compiled, so that we can detect
    # (and redo) an incomplete build.
    marker = os.path.join(build_dir, ".complete")
    failed_marker = os.path.join(cache_root, key + ".failed")
    with filelock.FileLock(os.path.join(cache_root, key + ".lock"), timeout=300):
        if os.path.isfile(failed_marker):
            with open(failed_marker, encoding="utf-8") as f:
                raise RuntimeError(f.read())
        if not (os.path.isfile(marker) and all(os.path.isfile(path) for path in objects)):
            shutil.rmtree(build_dir, ignore_errors=True)
            # Create the output directories before starting threads, since mkpath() isn't
            # thread safe.
            for obj in objects:
                os.makedirs(os.path.dirname(obj), exist_ok=True)

            def compile_one(source: str) -> None:
                compiler.compile(
                    [source],
                    output_dir=build_dir,
                    include_dirs=include_dirs,
                    extra_postargs=cflags,
                )

            with tempfile.TemporaryFile() as stderr:
                try:
                    # Each compile() call runs the C compiler in a subprocess, so threads
                    # are enough.
                    with (
                        redirect_stderr_fd(stderr),
                        ThreadPoolExecutor(max_workers=jobs) as executor,
                    ):
                        # Iterate over the results so that any exceptions are raised.
                        list(executor.map(compile_one, sources))
                except Exception as err:
                    stderr.seek(0)
                    output = stderr.read().decode("utf-8", errors="replace")
                    message = f"Compiling mypyc runtime files failed: {err}\n\n{output}"
                    with open(failed_marker, "w", encoding="utf-8") as f:
                        f.write(message)
                    raise RuntimeError(message) from err
            with open(marker, "w") as f:
                f.write("ok\n")
    return dict(zip(names, objects))


def use_runtime_objects(extensions: list[Any], objects: dict[str, str], build_dir: str) -> None:
    """Link cached object files into extensions instead of compiling runtime files.

    Remove the runtime C files under build_dir from the sources of each extension
    and add the corresponding object files instead. Other sources, such as the
    generated C files, are kept as is.
    """
    runtime_paths = {
        os.path.abspath(os.path.join(build_dir, name)): obj for name, obj in objects.items()
    }
    for ext in extensions:
        sources = []
        for source in ext.sources:
            obj = runtime_paths.get(os.path.abspath(source))
            if obj is None:
                sources.append(source)
            else:
                ext.extra_objects.append(obj)
        ext.sources = sources
