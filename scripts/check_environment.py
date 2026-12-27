"""Check that the running Python environment holds exactly the packages in ``requirements-dev.txt``.

Run from the repository root, with the Python that will run the tests::

    python -m scripts.check_environment

An environment made some time ago keeps its old packages when a pin changes, so its test results can differ from
CI's. ``scripts/upgrade_check.sh`` runs this check first, on a developer's computer and in CI.

It prints the actual Python and psycopg versions, then the result, as lines for the test record. It exits with 1 if:
    * a pinned package is missing or has another version;
    * a package is installed that is not pinned;
    * ``pip check`` finds a package whose own requirements are not met;
    * psycopg cannot be loaded.

Constraints:
    * It changes nothing and needs no network.
    * The Python version is recorded, not compared: CI runs several, and picks the newest patch of each.
    * Only the standard library is imported at the top, so a missing package is reported and not a crash.
"""

import platform
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from importlib import metadata
from pathlib import Path

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements-dev.txt"
PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)")
INSTALLERS = frozenset({"pip", "setuptools", "wheel"})
"""Tools that can come with Python itself. ``pip freeze``, which makes the pinned list, leaves them out as well."""


def normalise(name: str) -> str:
    """Normalise a package name so that spelling differences compare equal.

    Args:
        name: The package name.

    Returns:
        The name in lower case, with runs of ``-``, ``_`` and ``.`` replaced by one ``-``.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def read_pins(text: str) -> dict[str, str]:
    """Read a fully pinned requirements file.

    Args:
        text: The content of the file.

    Returns:
        Each normalised package name with its pinned version.

    Raises:
        ValueError: If a line is not a comment or one exact pin, or a package is listed twice, or nothing is pinned.
    """
    pins: dict[str, str] = {}
    for line in (raw.strip() for raw in text.splitlines()):
        if not line or line.startswith("#"):
            continue
        match = PIN.fullmatch(line)
        if match is None:
            raise ValueError(f"not one exact pin: {line}")
        name = normalise(match.group(1))
        if name in pins:
            raise ValueError(f"listed twice: {name}")
        pins[name] = match.group(2)
    if not pins:
        raise ValueError("nothing is pinned")
    return pins


def installed_packages() -> dict[str, set[str]]:
    """List what the running Python can import, as its packages describe themselves.

    Returns:
        Each normalised package name with every version found. More than one means a broken installation, and so does
        a package that does not state its name or version; it is listed as such, so it shows up as a difference.
    """
    found: dict[str, set[str]] = {}
    for package in metadata.distributions():
        fields = package.metadata
        name = normalise(fields["Name"]) if "Name" in fields else "package without a name"
        found.setdefault(name, set()).add(fields["Version"] if "Version" in fields else "no stated version")
    return found


def differences(pins: Mapping[str, str], installed: Mapping[str, Iterable[str]]) -> list[str]:
    """Compare the installed packages with the pinned ones.

    Args:
        pins: Each normalised package name with its pinned version.
        installed: Each normalised package name with every version found.

    Returns:
        One line for each package that is missing, different or not pinned, in name order. Empty if they are the same.
    """
    lines = []
    for name in sorted(pins.keys() | installed.keys() - INSTALLERS):
        wanted, found = pins.get(name, "nothing"), " and ".join(sorted(installed.get(name, ()))) or "nothing"
        if wanted != found:
            lines.append(f"{name}: pinned {wanted}, installed {found}")
    return lines


def driver_version() -> str | None:
    """Describe the PostgreSQL driver by loading it.

    Returns:
        The versions of psycopg and of the libpq it uses, or ``None`` if psycopg cannot be loaded.
    """
    try:
        import psycopg

        return f"psycopg {psycopg.__version__} ({psycopg.pq.__impl__}, libpq {psycopg.pq.version()})"
    except Exception:  # a damaged installation can fail in any way, and each one means that it cannot be used
        return None


def main() -> int:
    """Print the record of this environment.

    Returns:
        The exit code: 0 if the environment matches the pinned list, 1 if not.
    """
    try:
        pins = read_pins(REQUIREMENTS.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"- Packages: {REQUIREMENTS.name} COULD NOT BE READ: {error}")
        return 1
    kind = "virtual environment" if sys.prefix != sys.base_prefix else "not a virtual environment"
    driver = driver_version()
    problems = differences(pins, installed_packages())
    consistency = subprocess.run([sys.executable, "-m", "pip", "check"], capture_output=True, text=True, check=False)
    if consistency.returncode:
        problems.append(f"pip check: {(consistency.stdout + consistency.stderr).strip()}")
    print(f"- Python: {platform.python_version()} on {platform.system()} {platform.machine()}, {kind}")
    print(f"- Driver: {driver or 'psycopg COULD NOT BE LOADED'}")
    if problems:
        print(f"- Packages: DO NOT MATCH {REQUIREMENTS.name}")
        for problem in problems:
            print(f"  - {problem}")
    else:
        print(f"- Packages: all {len(pins)} match {REQUIREMENTS.name}, no others, pip check passed")
    return 1 if problems or driver is None else 0


if __name__ == "__main__":
    sys.exit(main())
