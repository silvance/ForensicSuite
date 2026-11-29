"""``--self-test``: prove a built app actually starts, then exit.

CI used to build the Windows executables and never run them, and the
installer only ran at release time. A frozen build that could not
start -- a module or Qt plugin PyInstaller missed, a data file left
out of the bundle -- was therefore first discovered on an operator's
workstation, one release per guess.

With ``--self-test`` an app goes through its normal start-up (imports,
Qt platform plugin, main window construction, a couple of seconds of
event loop) and then exits ``0``. Anything that goes wrong on the way
exits ``1`` with the traceback written to a report file, instead of a
windowed build's error dialog that nobody is there to read. CI runs
each *installed* executable this way on a real Windows runner.

The flag is deliberately hidden from ``--help``: it is a build check,
not an operator feature.

:func:`guard` is stdlib-only so it can wrap the import of the app
package itself; :func:`arm` imports Qt lazily.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtCore import QCoreApplication, QTimer

SELF_TEST_FLAG = "--self-test"

#: Optional override for where a failing self-test writes its report.
REPORT_ENV = "SUITE_SELF_TEST_REPORT"

#: How long the event loop runs before the self-test declares victory.
#: Long enough for the first paint and any deferred start-up work.
DEFAULT_RUN_MS = 2000


def requested(argv: list[str] | None = None) -> bool:
    """True when this process was started with ``--self-test``."""
    return SELF_TEST_FLAG in (sys.argv if argv is None else argv)


def add_argument(parser: argparse.ArgumentParser) -> None:
    """Register the (hidden) flag on an app's argument parser."""
    parser.add_argument(
        SELF_TEST_FLAG,
        action="store_true",
        dest="self_test",
        help=argparse.SUPPRESS,
    )


def report_path(app_name: str) -> Path:
    """Where a failing self-test of ``app_name`` writes its traceback."""
    override = os.environ.get(REPORT_ENV, "").strip()
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / f"{app_name}-self-test.txt"


def guard(run: Callable[[], int], *, app_name: str) -> int:
    """Run an app entry point; in self-test mode turn a crash into exit 1.

    ``run`` should do the app-package import itself (``from app import
    main; return main()``) so an import failure in the frozen build is
    caught here too. Outside self-test mode this is a plain call --
    normal runs keep their normal crash behaviour.
    """
    if not requested():
        return run()
    try:
        return run()
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 - the whole point is to report anything
        report = traceback.format_exc()
        try:
            report_path(app_name).write_text(report, encoding="utf-8")
        except OSError:
            pass
        if sys.stderr is not None:  # None in a windowed frozen build
            sys.stderr.write(report)
        return 1


def arm(app: QCoreApplication, *, run_ms: int = DEFAULT_RUN_MS) -> QTimer:
    """Make ``app``'s event loop exit ``0`` after ``run_ms``.

    Call it right after creating the application, before building any
    windows. Two details matter:

    - ``exit(0)``, not ``quit()``: Qt 6's ``quit()`` first asks every
      window to close and is cancelled if one declines -- and
      Inscription's main window declines by design (it minimises to
      the tray).
    - a REPEATING timer: if start-up is sitting in a nested event loop
      (a first-run dialog shown from a window constructor), the first
      tick only ends that loop; a later tick ends the main one.

    Returns the timer (owned by ``app``) so a caller can stop it.
    """
    from PySide6.QtCore import QTimer

    timer = QTimer(app)
    timer.setInterval(run_ms)
    timer.timeout.connect(lambda: app.exit(0))
    timer.start()
    return timer
