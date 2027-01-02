#!/usr/bin/env python3
"""Download and check the mypy distributions built for a commit.

The mypyc-compiled wheels, the pure Python wheel and the sdist are built by
https://github.com/mypyc/mypy_mypyc-wheels and attached to a GitHub release there.
This is run by .github/workflows/publish.yml, which uploads the result to PyPI.
It never uploads anything itself, so it's safe to run locally to check a release:

    python misc/fetch_release_dists.py <full commit SHA> dist/

"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib.request import Request, urlopen

BASE = "https://api.github.com/repos"
REPO = "mypyc/mypy_mypyc-wheels"
TIMEOUT = 60


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def github_api(path: str, accept: str = "application/vnd.github+json") -> bytes:
    headers = {"Accept": accept}
    # Only needed to avoid the low rate limit for unauthenticated requests
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(f"{BASE}/{REPO}/{path}", headers=headers), timeout=TIMEOUT) as f:
        data = f.read()
    assert isinstance(data, bytes)
    return data


def check_commit(commit: str) -> None:
    # Tags and branches are mutable, so only accept a full SHA
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit(f"Not a full commit SHA: {commit!r}")
    try:
        is_commit = git("cat-file", "-t", commit) == "commit"
    except subprocess.CalledProcessError:
        is_commit = False
    if not is_commit:
        raise SystemExit(f"{commit} is not a commit in this repository")


def get_base_version(commit: str) -> str:
    """Return the version in mypy/version.py, such as "1.2.3" or "1.2.3+dev"."""
    version_py = git("show", f"{commit}:mypy/version.py")
    match = re.search(r'^__version__ = "([0-9]+\.[0-9]+\.[0-9]+(\+dev)?)"$', version_py, re.M)
    if match is None:
        raise SystemExit(f"Could not find a valid version in mypy/version.py at {commit}")
    return match.group(1)


def check_wheels_commit(wheels_tag: str, commit: str) -> None:
    """Check that the wheels were built from the commit that we are releasing."""
    raw = github_api(
        f"contents/mypy_commit?ref={quote(wheels_tag, safe='')}", "application/vnd.github.raw+json"
    )
    built = raw.decode("ascii").strip()
    if built != commit:
        raise SystemExit(
            f"{REPO} built {wheels_tag} from {built}, not {commit}.\n"
            "Only the first commit pushed with a given release version gets built. Either release\n"
            f"that commit, or delete the {wheels_tag} release and tag in {REPO}\n"
            "and re-run the 'Trigger wheel build' workflow for the right commit."
        )


def get_assets(wheels_tag: str, version: str, base_version: str) -> list[dict[str, Any]]:
    release = json.loads(github_api(f"releases/tags/{quote(wheels_tag, safe='')}"))
    assert release["tag_name"] == wheels_tag
    assets: list[dict[str, Any]] = release["assets"]
    names = {asset["name"] for asset in assets}
    # In dev builds, the pure Python wheel doesn't have the commit in its version
    required = {f"mypy-{version}.tar.gz", f"mypy-{base_version}-py3-none-any.whl"}
    if missing := required - names:
        raise SystemExit(f"Missing from release: {sorted(missing)}")
    for name in names - required:
        if not re.fullmatch(rf"mypy-{re.escape(version)}-[\w.-]+\.whl", name):
            raise SystemExit(f"Unexpected file in release: {name}")
    if len(names) <= 10:
        raise SystemExit(f"Expected more than 10 files in release, found {len(names)}")
    return assets


def download_asset(asset: dict[str, Any], dst: Path) -> str:
    path = dst / asset["name"]
    with urlopen(asset["browser_download_url"], timeout=TIMEOUT) as src_file:
        with open(path, "wb") as dst_file:
            shutil.copyfileobj(src_file, dst_file)
    digest = f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    if digest != asset["digest"]:
        raise SystemExit(f"{path.name}: expected {asset['digest']}, got {digest}")
    return f"{digest}  {path.name}"


def check_sdist(sdist: Path, base_version: str) -> None:
    with tarfile.open(sdist) as f:
        version_py = f.extractfile(f"{sdist.name.removesuffix('.tar.gz')}/mypy/version.py")
        assert version_py is not None
        if f'"{base_version}"' not in version_py.read().decode("utf-8"):
            raise SystemExit("Version does not match version.py in sdist")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("commit", help="full SHA of the mypy commit to release")
    parser.add_argument("dest", type=Path, help="directory to download to; must not exist")
    args = parser.parse_args()
    commit: str = args.commit
    dest: Path = args.dest

    check_commit(commit)
    base_version = get_base_version(commit)
    is_dev = base_version.endswith("+dev")
    version = f"{base_version}.{commit}" if is_dev else base_version
    tag = f"v{version}"

    check_wheels_commit(tag, commit)
    assets = get_assets(tag, version, base_version)
    dest.mkdir(parents=True)
    print(f"Downloading {len(assets)} files for mypy {version}...")
    with ThreadPoolExecutor() as e:
        for line in e.map(lambda asset: download_asset(asset, dest), assets):
            print(line)
    check_sdist(dest / f"mypy-{version}.tar.gz", base_version)

    # The publish job only runs if this output is set
    can_publish = not is_dev and tag in git("tag", "--points-at", commit).splitlines()
    if can_publish:
        print(f"All checks passed, {tag} can be published")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a") as f:
                f.write(f"version={version}\n")
    else:
        print(f"All checks passed, but {commit} has no release tag so it can't be published")


if __name__ == "__main__":
    main()
