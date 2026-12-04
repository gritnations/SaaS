"""Tests that the versions pinned in ``pyproject.toml`` match the pinned lists CI installs.

The host installs from ``pyproject.toml`` while CI installs from the requirements files, so a pin
that differs between them, or a package pinned in only one, means the host runs code CI never tested.
"""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PIN = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;]+)$")


def normalise(name: str) -> str:
    """Normalise a package name so that spelling differences compare equal.

    Args:
        name: The package name.

    Returns:
        The name in lower case, with runs of ``-``, ``_`` and ``.`` replaced by one ``-``.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_pins(path: Path) -> dict[str, str]:
    """Read the exact pins from a requirements file.

    Args:
        path: The requirements file.

    Returns:
        Each normalised package name with its pinned version.
    """
    pins: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = PIN.match(line.strip())
        if match:
            pins[normalise(match.group(1))] = match.group(2)
    return pins


def project_pins(group: str | None) -> dict[str, str]:
    """Read the pins declared in ``pyproject.toml``.

    Args:
        group: An optional dependency group, or ``None`` for the runtime dependencies.

    Returns:
        Each normalised package name with its pinned version.
    """
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    entries = project["dependencies"] if group is None else project["optional-dependencies"][group]
    pins: dict[str, str] = {}
    for entry in entries:
        match = PIN.match(entry)
        assert match, f"{entry} is not pinned to one exact version"
        pins[normalise(match.group(1))] = match.group(2)
    return pins


@pytest.mark.parametrize(("group", "requirements"), [(None, "requirements.txt"), ("dev", "requirements-dev.txt")])
def test_project_pins_match_the_requirements_files(group: str | None, requirements: str) -> None:
    """Every package pinned in ``pyproject.toml`` is pinned to the same version in the matching requirements file."""
    pinned = requirement_pins(ROOT / requirements)
    declared = project_pins(group)
    assert {name: pinned.get(name) for name in declared} == declared


def test_every_runtime_package_is_pinned_for_the_host() -> None:
    """The host installs from ``pyproject.toml``, so it pins every package in ``requirements.txt`` and no other.

    A package left out would be installed at whatever version is newest on the day of the build.
    """
    assert project_pins(None) == requirement_pins(ROOT / "requirements.txt")
