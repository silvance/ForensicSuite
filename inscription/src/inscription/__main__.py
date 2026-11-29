"""Module entry point for `python -m inscription`."""

from __future__ import annotations

from suite_common import self_test


def _run() -> int:
    # Imported here, inside the guard: in a frozen build this import is
    # where a module or Qt plugin PyInstaller missed blows up, and
    # ``--self-test`` needs to report that rather than die in a dialog.
    from inscription.app import main  # noqa: PLC0415

    return main()


if __name__ == "__main__":
    raise SystemExit(self_test.guard(_run, app_name="Inscription"))
