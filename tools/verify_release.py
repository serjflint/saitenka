# /// script
# requires-python = ">=3.13"
# dependencies = ["packaging==26.3"]
# ///
"""Bind a pushed tag to project metadata and every distribution uploaded together."""

import os
import sys
import tomllib
from pathlib import Path

from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version


def verify(project: Path, tag: str | None) -> None:
    prefix = f"{project.name}-v" if project.name else "v"
    metadata = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = Version(metadata["version"])
    suffix = str(version)
    if version.pre:
        kind, number = version.pre
        suffix = f"{version.base_version}-{kind}{number}"
    if tag is None:
        tag = prefix + suffix
    elif tag != prefix + suffix:
        raise ValueError(f"{tag} disagrees with {prefix}{suffix}")
    expected = canonicalize_name(metadata["name"]), version
    cargo = project / "Cargo.toml"
    if cargo.exists():
        crate = tomllib.loads(cargo.read_text(encoding="utf-8"))["package"]
        if Version(crate["version"]) != version:
            raise ValueError(f"{tag} disagrees with {cargo}")

    dist = Path("dist-pypi")
    wheels = list(dist.glob("*.whl"))
    sources = list(dist.glob("*.tar.gz"))
    if not wheels or not sources:
        raise ValueError(f"{tag} needs both wheels and source")
    for path in wheels + sources:
        actual = (
            parse_wheel_filename(path.name)[:2]
            if path.suffix == ".whl"
            else parse_sdist_filename(path.name)
        )
        if actual != expected:
            raise ValueError(f"{tag} disagrees with {path}")


if __name__ == "__main__":
    branch_run = (
        os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.getenv("GITHUB_REF_TYPE") == "branch"
    )
    verify(Path(sys.argv[1]), None if branch_run else os.environ["GITHUB_REF_NAME"])
