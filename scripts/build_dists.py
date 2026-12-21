"""Build the sdist, then the wheel from that sdist, into dist/.

The same two steps `python -m build` takes, called through setuptools' own build
hooks so that nothing beyond the setuptools in requirements-build.lock is needed.
Install that first, with --require-hashes, and the build uses no package that was
not checked against a hash.

Building the wheel from the unpacked sdist, rather than from this tree, is the
point of the order: a file the sdist leaves out is then missing from the wheel as
well, and the check in CI that looks for it fails, instead of PyPI receiving an
sdist nobody can build.

Run from the repository root: `python scripts/build_dists.py`.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"


def _hook(name: str, source: Path, out: Path) -> str:
    """Call one PEP 517 hook of setuptools in `source`, return the file it wrote."""
    code = f"import sys, setuptools.build_meta as backend; print(backend.{name}(sys.argv[1]))"
    done = subprocess.run(
        [sys.executable, "-c", code, str(out)],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip().splitlines()[-1]


def main() -> int:
    """Write dist/stormhook-VERSION.tar.gz and the wheel built from it."""
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir()
    sdist = DIST / _hook("build_sdist", ROOT, DIST)
    with tempfile.TemporaryDirectory() as scratch:
        with tarfile.open(sdist) as archive:
            archive.extractall(scratch, filter="data")
        (unpacked,) = Path(scratch).iterdir()
        wheel = _hook("build_wheel", unpacked, DIST)
    for built in (sdist.name, wheel):
        print(DIST / built)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
