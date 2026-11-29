"""Bundled-Ollama discovery and lifecycle.

The apps must work when started WITHOUT the launcher script: find the
runtime bundled next to them, pick a model that is actually in the
bundle's store, and start the server on first use. These tests lay out
a fake bundle on disk and -- for the lifecycle half -- put a tiny real
HTTP server behind the ``ollama`` binary name, so the spawn / probe /
stop path runs for real rather than against mocks.
"""

from __future__ import annotations

import json
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from suite_common import ollama_runtime
from suite_common.llm import (
    DEFAULT_LLM_BASE_URL,
    DEFAULT_LLM_MODEL,
    ENV_SUITE_LLM_BASE_URL,
    ENV_SUITE_LLM_MODEL,
    LLMClient,
    LLMRequestError,
    available_models_hint,
    default_llm_base_url,
    default_llm_model,
    list_available_models,
    llm_setting_to_store,
    resolve_llm_setting,
)

#: The interpreter running the tests -- captured before any test patches
#: ``sys.executable`` to simulate a frozen app.
_REAL_PYTHON = sys.executable

_FAKE_OLLAMA = '''\
#!{python}
"""Stand-in for the ollama binary: serves just enough of its HTTP API."""
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

record = os.environ.get("FAKE_OLLAMA_RECORD")
if record:
    with open(record, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{
            "argv": sys.argv[1:],
            "models": os.environ.get("OLLAMA_MODELS"),
            "host": os.environ.get("OLLAMA_HOST"),
            "keep_alive": os.environ.get("OLLAMA_KEEP_ALIVE"),
        }}) + "\\n")

mode = os.environ.get("FAKE_OLLAMA_MODE", "serve")
if mode == "exit":
    sys.exit(3)
if mode == "hang":
    time.sleep(120)
    sys.exit(0)

host, port = os.environ["OLLAMA_HOST"].split(":")


class H(BaseHTTPRequestHandler):
    def _send(self, body):
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/api/tags":
            self._send({{"models": []}})
        elif self.path == "/v1/models":
            self._send({{"data": [{{"id": "qwen2.5:7b-instruct-q5_K_M"}}]}})
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{{}}")
        self._send({{"choices": [{{"message": {{"content": "model=" + body.get("model", "")}}}}]}})

    def log_message(self, *args):
        return


HTTPServer((host, int(port)), H).serve_forever()
'''


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _make_bundle(
    tmp_path: Path,
    *,
    runtime: str | None = "ollama/bin/ollama",
    models: tuple[str, ...] = ("qwen2.5:7b-instruct-q5_K_M",),
) -> Path:
    """Lay out a fake installed bundle; returns its root."""
    root = tmp_path / "InscriptionSuite"
    (root / "Inscription").mkdir(parents=True)
    (root / "Inscription" / "Inscription.exe").write_text("", encoding="utf-8")
    (root / "version.json").write_text('{"git_sha": "abc"}', encoding="utf-8")
    if runtime is not None:
        exe = root / runtime
        exe.parent.mkdir(parents=True)
        exe.write_text(_FAKE_OLLAMA.format(python=_REAL_PYTHON), encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    library = root / "models" / "manifests" / "registry.ollama.ai" / "library"
    for model in models:
        name, tag = model.split(":", 1)
        (library / name).mkdir(parents=True, exist_ok=True)
        (library / name / tag).write_text("{}", encoding="utf-8")
    return root


@pytest.fixture
def frozen_bundle(tmp_path, monkeypatch):
    """Simulate running as ``<bundle>/Inscription/Inscription.exe``."""

    def _activate(**kwargs) -> Path:
        root = _make_bundle(tmp_path, **kwargs)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(root / "Inscription" / "Inscription.exe"))
        return root

    monkeypatch.delenv(ENV_SUITE_LLM_BASE_URL, raising=False)
    monkeypatch.delenv(ENV_SUITE_LLM_MODEL, raising=False)
    return _activate


@pytest.fixture
def bundled_port(monkeypatch):
    """Move the dedicated port somewhere free and clean up any server."""
    port = _free_port()
    monkeypatch.setattr(ollama_runtime, "BUNDLED_OLLAMA_PORT", port)
    yield port
    ollama_runtime.stop_owned_server()


needs_posix_spawn = pytest.mark.skipif(
    sys.platform == "win32", reason="fake ollama binary is a shebang script"
)


# ------------------------------------------------------------- discovery


def test_no_bundled_runtime_from_a_source_checkout(monkeypatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert ollama_runtime.bundled_ollama_exe() is None
    assert ollama_runtime.bundled_models() == []
    assert ollama_runtime.default_base_url() is None
    assert ollama_runtime.default_model() is None


@pytest.mark.parametrize("layout", ["ollama/ollama.exe", "ollama/bin/ollama"])
def test_finds_runtime_in_windows_and_linux_layouts(frozen_bundle, layout) -> None:
    root = frozen_bundle(runtime=layout)
    assert ollama_runtime.bundled_ollama_exe() == root / layout


def test_lite_bundle_without_runtime_offers_no_defaults(frozen_bundle) -> None:
    """Models on disk are useless without a runtime to serve them."""
    frozen_bundle(runtime=None)
    assert ollama_runtime.bundled_ollama_exe() is None
    assert ollama_runtime.default_base_url() is None
    assert ollama_runtime.default_model() is None


def test_bundled_models_reads_name_and_tag_sorted(frozen_bundle) -> None:
    frozen_bundle(models=("qwen2.5:7b-instruct-q5_K_M", "gemma4:latest", "qwen2.5:14b-instruct"))
    assert ollama_runtime.bundled_models() == [
        "gemma4:latest",
        "qwen2.5:14b-instruct",
        "qwen2.5:7b-instruct-q5_K_M",
    ]
    assert ollama_runtime.default_model() == "gemma4:latest"


def test_single_model_is_returned_whole_not_as_a_character(frozen_bundle) -> None:
    """The launcher's ``q`` bug, pinned down on the Python side."""
    frozen_bundle(models=("qwen2.5:7b-instruct-q5_K_M",))
    assert ollama_runtime.default_model() == "qwen2.5:7b-instruct-q5_K_M"


def test_runtime_without_models_has_endpoint_but_no_model(frozen_bundle) -> None:
    frozen_bundle(models=())
    assert ollama_runtime.default_base_url() == ollama_runtime.bundled_base_url()
    assert ollama_runtime.default_model() is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:11435/v1", True),
        ("http://localhost:11435/v1", True),
        ("http://127.0.0.1:11434/v1", False),  # system-wide Ollama
        ("http://10.0.0.5:11435/v1", False),  # someone else's machine
        ("https://127.0.0.1:11435/v1", False),
        ("http://127.0.0.1:notaport/v1", False),
        ("", False),
    ],
)
def test_is_bundled_endpoint(url, expected) -> None:
    assert ollama_runtime.is_bundled_endpoint(url) is expected


# ------------------------------------------------------- default chain


def test_defaults_fall_back_to_builtin_without_a_bundle(monkeypatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delenv(ENV_SUITE_LLM_BASE_URL, raising=False)
    monkeypatch.delenv(ENV_SUITE_LLM_MODEL, raising=False)
    assert default_llm_base_url() == DEFAULT_LLM_BASE_URL
    assert default_llm_model() == DEFAULT_LLM_MODEL


def test_defaults_come_from_the_bundle_without_the_launcher(frozen_bundle) -> None:
    """The case that used to fail: app started directly, no env vars."""
    frozen_bundle(models=("qwen2.5:7b-instruct-q5_K_M",))
    assert default_llm_base_url() == ollama_runtime.bundled_base_url()
    assert default_llm_model() == "qwen2.5:7b-instruct-q5_K_M"


def test_launcher_env_still_wins_over_the_bundle(frozen_bundle, monkeypatch) -> None:
    """The launcher menu's per-session model pick must keep working."""
    frozen_bundle(models=("qwen2.5:14b-instruct", "qwen2.5:7b-instruct-q5_K_M"))
    monkeypatch.setenv(ENV_SUITE_LLM_MODEL, "qwen2.5:7b-instruct-q5_K_M")
    monkeypatch.setenv(ENV_SUITE_LLM_BASE_URL, "http://127.0.0.1:9999/v1")
    assert default_llm_model() == "qwen2.5:7b-instruct-q5_K_M"
    assert default_llm_base_url() == "http://127.0.0.1:9999/v1"


def test_setting_pinned_to_builtin_default_follows_the_bundle(frozen_bundle) -> None:
    """Installs whose Settings froze gemma4@11434 get repaired."""
    frozen_bundle(models=("qwen2.5:7b-instruct-q5_K_M",))
    assert (
        resolve_llm_setting(
            DEFAULT_LLM_MODEL, env_var=ENV_SUITE_LLM_MODEL, builtin_default=DEFAULT_LLM_MODEL
        )
        == "qwen2.5:7b-instruct-q5_K_M"
    )
    assert (
        resolve_llm_setting(
            DEFAULT_LLM_BASE_URL,
            env_var=ENV_SUITE_LLM_BASE_URL,
            builtin_default=DEFAULT_LLM_BASE_URL,
        )
        == ollama_runtime.bundled_base_url()
    )


def test_explicit_override_still_beats_the_bundle(frozen_bundle) -> None:
    frozen_bundle()
    assert (
        resolve_llm_setting(
            "llama3.3:70b", env_var=ENV_SUITE_LLM_MODEL, builtin_default=DEFAULT_LLM_MODEL
        )
        == "llama3.3:70b"
    )


def test_saving_the_bundle_default_stores_nothing(frozen_bundle) -> None:
    """Saving Settings untouched must not freeze today's default."""
    frozen_bundle(models=("qwen2.5:7b-instruct-q5_K_M",))
    assert (
        llm_setting_to_store(
            "qwen2.5:7b-instruct-q5_K_M",
            env_var=ENV_SUITE_LLM_MODEL,
            builtin_default=DEFAULT_LLM_MODEL,
        )
        is None
    )


# ----------------------------------------------------------- lifecycle


def test_ensure_server_ignores_other_endpoints(frozen_bundle, bundled_port, tmp_path, monkeypatch):
    """Pointing the app elsewhere must never start a local server."""
    record = tmp_path / "spawns.jsonl"
    monkeypatch.setenv("FAKE_OLLAMA_RECORD", str(record))
    frozen_bundle()
    assert ollama_runtime.ensure_server("http://127.0.0.1:11434/v1") is False
    assert ollama_runtime.ensure_server("https://api.example.com/v1") is False
    assert not record.exists()


def test_ensure_server_is_a_noop_without_a_bundle(monkeypatch, bundled_port) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert ollama_runtime.ensure_server(ollama_runtime.bundled_base_url()) is False


@needs_posix_spawn
def test_ensure_server_starts_the_runtime_once_and_stop_ends_it(
    frozen_bundle, bundled_port, tmp_path, monkeypatch
) -> None:
    record = tmp_path / "spawns.jsonl"
    monkeypatch.setenv("FAKE_OLLAMA_RECORD", str(record))
    monkeypatch.delenv("OLLAMA_KEEP_ALIVE", raising=False)
    # A system-wide setting must not redirect OUR server's store or port.
    monkeypatch.setenv("OLLAMA_MODELS", "/somewhere/else")
    monkeypatch.setenv("OLLAMA_HOST", "0.0.0.0:11434")
    root = frozen_bundle()
    url = ollama_runtime.bundled_base_url()

    assert not ollama_runtime.server_is_up()
    assert ollama_runtime.ensure_server(url) is True
    assert ollama_runtime.server_is_up()
    # Second call finds it up and spawns nothing.
    assert ollama_runtime.ensure_server(url) is True

    spawns = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert len(spawns) == 1
    assert spawns[0] == {
        "argv": ["serve"],
        "models": str(root / "models"),
        "host": f"127.0.0.1:{bundled_port}",
        "keep_alive": "10m",
    }

    ollama_runtime.stop_owned_server()
    assert not ollama_runtime.server_is_up()
    ollama_runtime.stop_owned_server()  # idempotent


@needs_posix_spawn
def test_server_started_by_someone_else_is_used_but_not_stopped(
    frozen_bundle, bundled_port, monkeypatch
) -> None:
    """The launcher's (or a sibling app's) server is not ours to kill."""
    root = frozen_bundle()
    exe = root / "ollama" / "bin" / "ollama"
    env = {"OLLAMA_HOST": f"127.0.0.1:{bundled_port}", "PATH": "/usr/bin:/bin"}
    other = subprocess.Popen([str(exe), "serve"], env=env)
    try:
        deadline = time.monotonic() + 10
        while not ollama_runtime.server_is_up() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ollama_runtime.server_is_up()

        assert ollama_runtime.ensure_server(ollama_runtime.bundled_base_url()) is True
        ollama_runtime.stop_owned_server()
        assert other.poll() is None
        assert ollama_runtime.server_is_up()
    finally:
        other.kill()
        other.wait(timeout=5)


@needs_posix_spawn
def test_runtime_that_exits_immediately_is_reported(
    frozen_bundle, bundled_port, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_OLLAMA_MODE", "exit")
    frozen_bundle()
    with pytest.raises(ollama_runtime.BundledOllamaError, match="exited \\(code 3\\)"):
        ollama_runtime.ensure_server(ollama_runtime.bundled_base_url())
    assert not ollama_runtime.server_is_up()


@needs_posix_spawn
def test_runtime_that_never_answers_times_out_and_is_reaped(
    frozen_bundle, bundled_port, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_OLLAMA_MODE", "hang")
    frozen_bundle()
    spawned: list[subprocess.Popen[bytes]] = []
    real_spawn = ollama_runtime._spawn

    def _recording_spawn(exe, root):
        proc = real_spawn(exe, root)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(ollama_runtime, "_spawn", _recording_spawn)
    with pytest.raises(ollama_runtime.BundledOllamaError, match="did not become ready"):
        ollama_runtime.ensure_server(ollama_runtime.bundled_base_url(), startup_timeout_s=1.0)
    assert len(spawned) == 1
    assert spawned[0].poll() is not None, "hung runtime was left running"


def test_unstartable_runtime_is_reported(frozen_bundle, bundled_port, monkeypatch) -> None:
    """E.g. antivirus quarantined or locked the binary."""
    frozen_bundle()

    def _denied(exe, root):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(ollama_runtime, "_spawn", _denied)
    with pytest.raises(ollama_runtime.BundledOllamaError, match="could not be started"):
        ollama_runtime.ensure_server(ollama_runtime.bundled_base_url())


# ------------------------------------------------ through the LLM client


@needs_posix_spawn
def test_chat_starts_the_bundled_server_on_first_use(frozen_bundle, bundled_port) -> None:
    """End to end: no launcher, no env vars, no server -- chat works."""
    frozen_bundle(models=("qwen2.5:7b-instruct-q5_K_M",))
    client = LLMClient(base_url=default_llm_base_url(), model=default_llm_model(), timeout_s=10)
    assert client.chat(system="s", user="u") == "model=qwen2.5:7b-instruct-q5_K_M"


@needs_posix_spawn
def test_model_list_starts_the_bundled_server(frozen_bundle, bundled_port) -> None:
    """Settings -> Test connection / model dropdown, launcher-less."""
    frozen_bundle()
    assert list_available_models(base_url=ollama_runtime.bundled_base_url()) == [
        "qwen2.5:7b-instruct-q5_K_M"
    ]


def test_startup_failure_surfaces_as_llm_request_error(
    frozen_bundle, bundled_port, monkeypatch
) -> None:
    frozen_bundle()

    def _denied(exe, root):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(ollama_runtime, "_spawn", _denied)
    client = LLMClient(base_url=ollama_runtime.bundled_base_url(), model="m", timeout_s=5)
    with pytest.raises(LLMRequestError, match="bundled with the suite could not be started"):
        client.chat(system="s", user="u")


def test_error_dialog_hint_never_starts_a_server(
    frozen_bundle, bundled_port, tmp_path, monkeypatch
) -> None:
    """The hint runs on the GUI thread; a cold start there would freeze it."""
    record = tmp_path / "spawns.jsonl"
    monkeypatch.setenv("FAKE_OLLAMA_RECORD", str(record))
    frozen_bundle()
    assert available_models_hint(ollama_runtime.bundled_base_url()) == ""
    assert not record.exists()
