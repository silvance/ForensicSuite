"""Start the real app with ``--self-test`` and expect a clean exit.

This is the same check CI runs against the installed Windows
executable, here against the source tree: full start-up (imports, Qt,
main window, event loop) in a fresh per-user profile, so first-run
paths are exercised too.
"""

from __future__ import annotations

import os
import subprocess
import sys

from PySide6.QtWidgets import QDialog, QWidget
from suite_common import self_test


def test_app_starts_and_exits_cleanly_in_self_test_mode(tmp_path) -> None:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    # Fresh profile: nothing here may depend on (or touch) real user data.
    env["HOME"] = str(tmp_path)
    env["LOCALAPPDATA"] = str(tmp_path)
    env["SUITE_SELF_TEST_REPORT"] = str(tmp_path / "report.txt")
    proc = subprocess.run(
        [sys.executable, "-m", "inscription", "--self-test"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]


# ------------------------------------------------- suite_common.self_test.arm
# Lives here rather than in suite_common/tests because it needs a
# QApplication (pytest-qt's ``qapp``).


def test_arm_ends_the_loop_even_when_a_window_refuses_to_close(qapp) -> None:
    """Inscription's main window ignores close (it hides to the tray);
    ``quit()`` would be cancelled by that, ``exit()`` is not."""
    class Stubborn(QWidget):
        def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
            event.ignore()

    window = Stubborn()
    window.show()
    timer = self_test.arm(qapp, run_ms=20)
    try:
        assert qapp.exec() == 0
    finally:
        timer.stop()
        timer.deleteLater()
        window.hide()
        window.deleteLater()


def test_arm_ends_a_nested_startup_dialog_then_the_main_loop(qapp) -> None:
    """A first-run dialog shown from a window constructor (CaseForge's
    onboarding) runs its own event loop before ``app.exec()`` starts."""
    timer = self_test.arm(qapp, run_ms=20)
    try:
        dialog = QDialog()
        dialog.exec()  # returns only because the first tick ends it
        assert qapp.exec() == 0  # a later tick ends the main loop
    finally:
        timer.stop()
        timer.deleteLater()
