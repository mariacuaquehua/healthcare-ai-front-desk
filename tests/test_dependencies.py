"""Tests for the pinned libraries and the image that installs them."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PINNED = re.compile(
    r"^([a-z0-9-]+)==([^\s;,*]+) \\\n((?:    --hash=sha256:[0-9a-f]{64}.*\n)+)", re.M
)


def _locked() -> dict[str, str]:
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    return {name: version for name, version, _ in PINNED.findall(text)}


def test_every_library_has_an_exact_version_and_a_hash():
    """Without them, each image could bring other code (ADR-068)."""
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    left = [line for line in PINNED.sub("", text).splitlines() if line and line[0] != "#"]
    assert left == []
    assert len(_locked()) > 100


def test_the_list_has_every_package_the_project_asks_for():
    """One written only in pyproject.toml would be missing."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    wanted = {
        re.match(r"[\w.-]+", package)[0].lower()
        for package in [*project["dependencies"], *extras["gcp"], *extras["dev"]]
    }
    assert wanted - set(_locked()) == set()


def test_the_image_checks_the_hashes_and_leaves_out_the_tools():
    """Pytest is for CI, and pip is only needed to build."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--require-hashes -r requirements.txt" in text
    assert "uninstall -y pytest iniconfig pluggy pip" in text
