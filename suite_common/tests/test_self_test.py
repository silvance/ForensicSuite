"""``--self-test`` plumbing: flag detection and the crash guard.

The Qt half (:func:`suite_common.self_test.arm`) is covered in
inscription/tests/test_self_test.py, next to a real QApplication.
"""

from __future__ import annotations

import argparse
import sys

import pytest

from suite_common import self_test


def test_requested_reads_the_flag() -> None:
    assert self_test.requested(["app", "--self-test"]) is True
    assert self_test.requested(["app", "--case-dir", "x"]) is False


def test_flag_parses_but_stays_out_of_help() -> None:
    parser = argparse.ArgumentParser(prog="app")
    self_test.add_argument(parser)
    assert parser.parse_args(["--self-test"]).self_test is True
    assert parser.parse_args([]).self_test is False
    assert "self-test" not in parser.format_help()


def test_guard_is_transparent_on_a_normal_run(monkeypatch) -> None:
    """Outside self-test mode a crash must stay a crash."""
    monkeypatch.setattr(sys, "argv", ["app"])
    assert self_test.guard(lambda: 7, app_name="App") == 7

    def boom() -> int:
        raise RuntimeError("real failure")

    with pytest.raises(RuntimeError, match="real failure"):
        self_test.guard(boom, app_name="App")


def test_guard_turns_a_startup_crash_into_exit_1_with_a_report(monkeypatch, tmp_path) -> None:
    report = tmp_path / "report.txt"
    monkeypatch.setattr(sys, "argv", ["app", "--self-test"])
    monkeypatch.setenv(self_test.REPORT_ENV, str(report))

    def boom() -> int:
        import module_pyinstaller_forgot  # noqa: F401

        return 0

    assert self_test.guard(boom, app_name="App") == 1
    text = report.read_text(encoding="utf-8")
    assert "ModuleNotFoundError" in text
    assert "module_pyinstaller_forgot" in text


def test_guard_survives_a_missing_stderr(monkeypatch, tmp_path) -> None:
    """Windowed frozen builds have ``sys.stderr is None``."""
    monkeypatch.setattr(sys, "argv", ["app", "--self-test"])
    monkeypatch.setenv(self_test.REPORT_ENV, str(tmp_path / "r.txt"))
    monkeypatch.setattr(sys, "stderr", None)

    def boom() -> int:
        raise RuntimeError("x")

    assert self_test.guard(boom, app_name="App") == 1


def test_guard_passes_success_and_system_exit_through(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sys, "argv", ["app", "--self-test"])
    monkeypatch.setenv(self_test.REPORT_ENV, str(tmp_path / "r.txt"))
    assert self_test.guard(lambda: 0, app_name="App") == 0

    def version_flag() -> int:
        raise SystemExit(0)

    with pytest.raises(SystemExit):
        self_test.guard(version_flag, app_name="App")
    assert not (tmp_path / "r.txt").exists()


def test_report_path_defaults_to_the_temp_dir(monkeypatch) -> None:
    monkeypatch.delenv(self_test.REPORT_ENV, raising=False)
    assert self_test.report_path("Inscription").name == "Inscription-self-test.txt"
