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


def test_app_starts_and_exits_cleanly_in_self_test_mode(tmp_path) -> None:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    # Fresh profile: nothing here may depend on (or touch) real user data.
    env["HOME"] = str(tmp_path)
    env["LOCALAPPDATA"] = str(tmp_path)
    env["SUITE_SELF_TEST_REPORT"] = str(tmp_path / "report.txt")
    proc = subprocess.run(
        [sys.executable, "-m", "caseforge", "--self-test"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
