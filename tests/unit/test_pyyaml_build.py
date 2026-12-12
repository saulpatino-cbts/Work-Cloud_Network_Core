"""Guards for how PyYAML reaches the Python images (TODO.md T-726).

PyYAML shipped no CPython 3.15 wheel until 6.0.4 (yaml/pyyaml#951), so both Python
Dockerfiles and the ``lockfile`` job of ``300-test-codebase.yml`` built it from its
hash-checked source archive with ``PYYAML_FORCE_LIBYAML=0`` — the plain-Python
implementation, because the slim builder stage has no C compiler. 6.0.4 ships cp315
manylinux wheels for both image architectures, so the workaround is gone and PyYAML
installs as an ordinary hash-checked wheel like every other dependency.

Two things must not silently regress:

* The wheels are built with libyaml, so ``yaml.__with_libyaml__`` is now True and
  ``yaml.safe_load`` runs the C loader. That is the intended state: nothing in this
  repository names ``CSafeLoader``/``CLoader`` or depends on the pure-Python loader's
  behaviour — the only YAML use is ``safe_load``/``safe_dump``/``dump`` of module
  manifests and workflow files. A silent flip back to False would mean PyYAML was
  built from source again, which is what T-726 removed.
* No build file may reintroduce a PyYAML source build. ``--no-binary pyyaml`` in the
  lockfile job lifts that job's ``--only-binary :all:`` for PyYAML alone, which is
  exactly the hole that let Dependabot's 3.14 -> 3.15 base bump pass CI with a lock
  that had no cp315 wheels.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
BUILD_FILES = (
    ROOT / "Dockerfile",
    ROOT / "apps" / "cna-api" / "Dockerfile",
    ROOT / ".github" / "workflows" / "300-test-codebase.yml",
)
WORKAROUND_MARKERS = (
    "PYYAML_FORCE_LIBYAML",
    "--no-build-isolation-package pyyaml",
    "--no-binary pyyaml",
)
# The architectures the images are built for; the lock must carry a cp315 manylinux
# wheel for each, or `--require-hashes --only-binary :all:` has nothing to install.
REQUIRED_WHEEL_TAGS = ("manylinux_2_28_x86_64", "manylinux_2_28_aarch64")


def test_pyyaml_uses_the_libyaml_c_loader() -> None:
    """The cp315 wheels are built with libyaml; the forced plain-Python build is gone."""
    assert yaml.__with_libyaml__ is True


def test_no_build_file_reintroduces_the_pyyaml_source_build() -> None:
    for path in BUILD_FILES:
        text = path.read_text(encoding="utf-8")
        for marker in WORKAROUND_MARKERS:
            assert marker not in text, f"{path} still carries the PyYAML workaround: {marker}"


def test_lock_carries_cp315_manylinux_wheels_for_pyyaml() -> None:
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    block = re.search(r'\[\[package\]\]\nname = "pyyaml"\n.*?(?=\n\[\[package\]\])', lock, re.S)
    assert block is not None, "uv.lock no longer resolves pyyaml"
    wheels = block.group(0)
    for tag in REQUIRED_WHEEL_TAGS:
        # The filename carries every compatible manylinux tag, e.g.
        # pyyaml-6.0.4-cp315-cp315-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl
        pattern = rf"pyyaml-[\d.]+-cp315-cp315-[\w.]*{re.escape(tag)}\.whl"
        assert re.search(pattern, wheels), f"uv.lock has no cp315 {tag} wheel for pyyaml"
