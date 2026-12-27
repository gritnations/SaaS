"""Tests for ``scripts/check_environment.py``: what counts as a different environment, and what it answers."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from scripts import check_environment

PINS = {"black": "26.10.1", "typing-extensions": "4.16.0"}
SAME = {"black": {"26.10.1"}, "typing-extensions": {"4.16.0"}}


def test_the_repository_file_is_fully_pinned() -> None:
    """The real list can be read, and holds the driver and the test runner."""
    pins = check_environment.read_pins(check_environment.REQUIREMENTS.read_text(encoding="utf-8"))
    assert {"psycopg", "psycopg-binary", "pytest"} <= pins.keys()


def test_names_are_compared_whatever_their_spelling() -> None:
    """Comments and blank lines are skipped, and ``_``, ``.`` and capitals make no difference to a name."""
    assert check_environment.read_pins("# note\n\nblack==26.10.1\nTyping_Extensions==4.16.0\n") == PINS


@pytest.mark.parametrize("text", ["black>=26", "black", "-r other.txt", "black==1\nBlack==2", "# only a note", ""])
def test_a_list_that_is_not_fully_pinned_is_refused(text: str) -> None:
    """A line that cannot be compared is an error and is not skipped."""
    with pytest.raises(ValueError):
        check_environment.read_pins(text)


def test_the_same_packages_match_and_installers_are_left_out() -> None:
    """The tools that come with Python are not in the pinned list, so they are not a difference."""
    installed = {**SAME, "pip": {"26.1"}, "setuptools": {"80.0"}, "wheel": {"0.45"}}
    assert check_environment.differences(PINS, installed) == []


@pytest.mark.parametrize(
    ("installed", "line"),
    [
        ({**SAME, "black": {"26.10.0"}}, "black: pinned 26.10.1, installed 26.10.0"),
        ({"black": {"26.10.1"}}, "typing-extensions: pinned 4.16.0, installed nothing"),
        ({**SAME, "httpcore": {"1.0.9"}}, "httpcore: pinned nothing, installed 1.0.9"),
        ({**SAME, "black": {"26.10.1", "26.10.0"}}, "black: pinned 26.10.1, installed 26.10.0 and 26.10.1"),
    ],
)
def test_each_kind_of_difference_is_named(installed: dict[str, set[str]], line: str) -> None:
    """Another version, a missing package, an extra one and one installed twice are each reported."""
    assert check_environment.differences(PINS, installed) == [line]


@pytest.mark.parametrize(
    ("installed", "pip_exit", "driver", "code", "expected"),
    [
        (SAME, 0, "psycopg 1", 0, "- Packages: all 2 match requirements-dev.txt, no others, pip check passed"),
        ({}, 0, "psycopg 1", 1, "  - black: pinned 26.10.1, installed nothing"),
        (SAME, 1, "psycopg 1", 1, "  - pip check: a needs b"),
        (SAME, 0, None, 1, "- Driver: psycopg COULD NOT BE LOADED"),
    ],
)
def test_the_exit_code_follows_the_record(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    installed: dict[str, set[str]],
    pip_exit: int,
    driver: str | None,
    code: int,
    expected: str,
) -> None:
    """Any difference, a failed ``pip check`` or a driver that does not load answers 1; otherwise 0."""
    pinned = tmp_path / "requirements-dev.txt"
    pinned.write_text("black==26.10.1\ntyping_extensions==4.16.0\n", encoding="utf-8")
    answer = subprocess.CompletedProcess([], pip_exit, stdout="a needs b\n" if pip_exit else "", stderr="")
    monkeypatch.setattr(check_environment, "REQUIREMENTS", pinned)
    monkeypatch.setattr(check_environment, "installed_packages", lambda: installed)
    monkeypatch.setattr(check_environment, "driver_version", lambda: driver)
    monkeypatch.setattr(subprocess, "run", lambda *args, **options: answer)
    assert check_environment.main() == code
    assert expected in capsys.readouterr().out.splitlines()


def test_the_installed_packages_are_read_from_what_python_can_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Names are normalised and every version is kept. A package without a name or version is listed, not a crash."""
    packages = {
        "a-1": "Name: Typing_Extensions\nVersion: 4.16.0\n",
        "b-1": "Name: black\nVersion: 26.10.1\n",
        "b-2": "Name: black\nVersion: 26.10.0\n",
        "c-1": "Version: 1.0\n",
        "d-1": "Name: unversioned\n",
    }
    for folder, fields in packages.items():
        (tmp_path / f"{folder}.dist-info").mkdir()
        (tmp_path / f"{folder}.dist-info" / "METADATA").write_text(f"Metadata-Version: 2.1\n{fields}", encoding="utf-8")
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    assert check_environment.installed_packages() == {
        "typing-extensions": {"4.16.0"},
        "black": {"26.10.1", "26.10.0"},
        "package without a name": {"1.0"},
        "unversioned": {"no stated version"},
    }


def test_a_damaged_driver_counts_as_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The driver is described when it works. One that imports but lacks its library is reported, not a crash."""
    described = check_environment.driver_version()
    assert described is not None and described.startswith(f"psycopg {psycopg.__version__} (")
    monkeypatch.setattr(psycopg, "pq", SimpleNamespace())
    assert check_environment.driver_version() is None


def test_a_list_that_cannot_be_read_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Without the pinned list nothing can be compared, so the answer is 1."""
    monkeypatch.setattr(check_environment, "REQUIREMENTS", tmp_path / "requirements-dev.txt")
    assert check_environment.main() == 1
    assert "COULD NOT BE READ" in capsys.readouterr().out
