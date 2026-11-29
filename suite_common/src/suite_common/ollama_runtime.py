r"""Find, start and stop the Ollama runtime bundled next to the apps.

The air-gapped bundle ships an Ollama runtime and model store as
siblings of the app folders::

    InscriptionSuite/
    |-- Inscription/Inscription.exe
    |-- CaseGuide/CaseGuide.exe
    |-- ollama/ollama.exe            (Linux: ollama/bin/ollama)
    |-- models/manifests/registry.ollama.ai/library/<name>/<tag>
    +-- version.json

Originally only the launcher script (``start-suite.ps1`` / ``.sh``)
knew about that layout: it started the server on a dedicated port and
exported ``SUITE_LLM_BASE_URL`` / ``SUITE_LLM_MODEL`` for the apps it
spawned. That made the launcher a single point of failure. An app
started any other way -- a taskbar pin, a double-click on the .exe, a
shortcut -- had no server and pointed at a built-in default model the
bundle never shipped, and every launcher bug (the ``q`` model name, a
blocked upgrade leaving a stale script on disk) became an "AI doesn't
work" report that no in-app setting could fix.

This module gives the apps the same knowledge directly, in Python
where it is unit-tested: they resolve the bundled endpoint and model
themselves and start the server on first use. The launcher keeps
working unchanged -- when it has already started the server, the probe
here finds it up and nothing is spawned.

Stdlib-only, like the rest of the non-UI half of suite_common.
"""

from __future__ import annotations

import atexit
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Final

from suite_common.bundle import bundle_root

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

#: Dedicated port for the bundled server -- one above Ollama's default
#: 11434, so a system-wide Ollama install (different model store,
#: possibly different output) is never silently reused. Must match
#: start-suite.ps1 / start-suite.sh / enable-ai.ps1.
BUNDLED_OLLAMA_PORT: Final = 11435

#: How long a freshly spawned server gets to answer its first probe.
#: Cold starts are a second or two; antivirus scanning the runtime's
#: DLLs on first launch can stretch that considerably.
STARTUP_TIMEOUT_S: Final = 60.0

#: Keeps loaded weights resident between requests so only the first AI
#: call of a session pays the model-load cost. Same value the launcher
#: uses; an operator-set OLLAMA_KEEP_ALIVE wins.
_KEEP_ALIVE: Final = "10m"

#: Runtime locations relative to the bundle root, per platform layout.
_EXE_CANDIDATES: Final = ("ollama/ollama.exe", "ollama/bin/ollama")

#: Serialises start-up so two worker threads cannot both spawn a server.
_start_lock = threading.Lock()
#: Guards ``_owned``. Separate from ``_start_lock`` on purpose: app exit
#: must be able to stop a server that is still mid-start-up without
#: waiting out the start-up timeout.
_owned_lock = threading.Lock()
#: The server process THIS app started, if any. A server someone else
#: started (the launcher, a sibling app) is used but never owned.
_owned: subprocess.Popen[bytes] | None = None
_atexit_registered = False


class BundledOllamaError(Exception):
    """The bundled runtime exists but could not be brought up."""


def bundled_host() -> str:
    """``host:port`` the bundled server listens on."""
    return f"127.0.0.1:{BUNDLED_OLLAMA_PORT}"


def bundled_base_url() -> str:
    """OpenAI-compatible base URL of the bundled server."""
    return f"http://{bundled_host()}/v1"


def bundled_ollama_exe(root: Path | None = None) -> Path | None:
    """Path to the bundled Ollama binary, or ``None`` when there is none.

    ``None`` covers a source checkout (not frozen), a lite install
    whose operator has not enabled AI yet, and any layout we do not
    recognise -- callers then fall back to the built-in defaults.
    """
    root = bundle_root() if root is None else root
    if root is None:
        return None
    for rel in _EXE_CANDIDATES:
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def bundled_models(root: Path | None = None) -> list[str]:
    """``name:tag`` of every model in the bundle's store, sorted.

    Reads the manifest tree directly instead of asking the server, so
    it works before the server is up and costs no HTTP round trip.
    Sorted the same way the launcher's picker sorts, so "the first
    one" means the same model in both places.
    """
    root = bundle_root() if root is None else root
    if root is None:
        return []
    library = root / "models" / "manifests" / "registry.ollama.ai" / "library"
    found: list[str] = []
    try:
        for name_dir in library.iterdir():
            if not name_dir.is_dir():
                continue
            found.extend(
                f"{name_dir.name}:{tag_file.name}"
                for tag_file in name_dir.iterdir()
                if tag_file.is_file()
            )
    except OSError:
        return []
    return sorted(found, key=str.lower)


def default_base_url() -> str | None:
    """The bundled endpoint when a bundled runtime exists, else ``None``."""
    return bundled_base_url() if bundled_ollama_exe() is not None else None


def default_model() -> str | None:
    """First bundled model when a bundled runtime exists, else ``None``."""
    if bundled_ollama_exe() is None:
        return None
    models = bundled_models()
    return models[0] if models else None


def is_bundled_endpoint(base_url: str) -> bool:
    """True when ``base_url`` addresses the bundled server's port.

    Loopback on the dedicated port only: an operator who pointed the
    app at a remote or system-wide endpoint must never have a local
    server started behind their back.
    """
    try:
        parts = urllib.parse.urlsplit(base_url.strip())
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "http"
        and parts.hostname in {"127.0.0.1", "localhost"}
        and port == BUNDLED_OLLAMA_PORT
    )


def server_is_up(*, timeout_s: float = 1.0) -> bool:
    """Probe the bundled port; True when an Ollama server answers."""
    url = f"http://{bundled_host()}/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _server_env(exe: Path, root: Path) -> dict[str, str]:
    env = dict(os.environ)
    # Force the store and port: inheriting a system-wide OLLAMA_MODELS
    # or OLLAMA_HOST would start "our" server on someone else's models
    # or port, defeating the dedicated-instance guarantee.
    env["OLLAMA_MODELS"] = str(root / "models")
    env["OLLAMA_HOST"] = bundled_host()
    env.setdefault("OLLAMA_KEEP_ALIVE", _KEEP_ALIVE)
    if sys.platform != "win32":
        # The Linux tarball loads its runner libraries from lib/ollama.
        lib_dir = str(exe.parent.parent / "lib" / "ollama")
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{existing}" if existing else lib_dir
    return env


def _spawn(exe: Path, root: Path) -> subprocess.Popen[bytes]:
    # CREATE_NO_WINDOW: ollama.exe is a console program; without the
    # flag a GUI parent gets a console window flashing up beside it.
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        [str(exe), "serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_server_env(exe, root),
        creationflags=creationflags,
    )


def ensure_server(
    base_url: str,
    *,
    startup_timeout_s: float = STARTUP_TIMEOUT_S,
    poll_interval_s: float = 0.25,
) -> bool:
    """Make sure the bundled server is serving, starting it if needed.

    Returns ``True`` when ``base_url`` is the bundled endpoint and the
    server is up (already running, or started here). Returns ``False``
    -- touching nothing -- when ``base_url`` points anywhere else or no
    bundled runtime exists; the caller's request then succeeds or
    fails on its own.

    Raises :class:`BundledOllamaError` when the runtime exists but
    will not come up, with text an operator can act on.

    Blocks for up to ``startup_timeout_s`` on a cold start, so call it
    from a worker thread, never the GUI thread.
    """
    global _owned, _atexit_registered
    if not is_bundled_endpoint(base_url):
        return False
    root = bundle_root()
    exe = bundled_ollama_exe(root)
    if root is None or exe is None:
        return False
    with _start_lock:
        if server_is_up():
            return True
        logger.info("Starting bundled Ollama: %s", exe)
        try:
            proc = _spawn(exe, root)
        except OSError as exc:
            msg = (
                f"The AI engine bundled with the suite could not be started ({exe}): {exc}.\n\n"
                "If antivirus quarantined or blocked it, restore the file or add an "
                "exclusion for the suite's install folder, then try again."
            )
            raise BundledOllamaError(msg) from exc
        with _owned_lock:
            _owned = proc
            if not _atexit_registered:
                atexit.register(stop_owned_server)
                _atexit_registered = True
        deadline = time.monotonic() + startup_timeout_s
        while time.monotonic() < deadline:
            if server_is_up():
                logger.info("Bundled Ollama ready on %s", bundled_host())
                return True
            exit_code = proc.poll()
            if exit_code is not None:
                _disown(proc)
                msg = (
                    f"The AI engine bundled with the suite exited (code {exit_code}) "
                    f"instead of starting: {exe}.\n\n"
                    f"Something else may already be using port {BUNDLED_OLLAMA_PORT}, "
                    "or antivirus may be blocking it."
                )
                raise BundledOllamaError(msg)
            time.sleep(poll_interval_s)
        _disown(proc)
        _stop(proc)
        msg = (
            f"The AI engine bundled with the suite did not become ready on "
            f"{bundled_host()} within {startup_timeout_s:.0f}s: {exe}.\n\n"
            "Antivirus scanning it on first launch can cause this -- try again in a moment."
        )
        raise BundledOllamaError(msg)


def _disown(proc: subprocess.Popen[bytes]) -> None:
    global _owned
    with _owned_lock:
        if _owned is proc:
            _owned = None


def _stop(proc: subprocess.Popen[bytes], *, grace_s: float = 3.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            logger.warning("Bundled Ollama (pid %d) did not exit after kill", proc.pid)
    except OSError as exc:
        logger.warning("Could not stop bundled Ollama (pid %d): %s", proc.pid, exc)


def stop_owned_server() -> None:
    """Stop the server this app started, if it started one. Idempotent.

    Call it after the Qt event loop returns. A server left running
    after its app closed keeps files in the install folder open --
    which is precisely what blocks the next upgrade -- and holds model
    weights in memory for nobody. A server this app merely found
    running belongs to whoever started it and is left alone; a sibling
    app that was sharing ours simply starts its own on its next call.
    """
    global _owned
    with _owned_lock:
        proc, _owned = _owned, None
    if proc is not None:
        logger.info("Stopping bundled Ollama (pid %d)", proc.pid)
        _stop(proc)
