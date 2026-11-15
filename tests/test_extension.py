"""Checks on the Chrome extension that can run without a browser.

* Static checks: manifest permissions, no secrets, constants in step with the backend.
* The extension's JavaScript unit tests (Node's built-in test runner).
* An integration test: the extension's real connection + audio-encoding code, run in Node,
  talking to the real FastAPI backend over a real socket.

None of this loads the extension in Chrome. Tab capture, the popup and the offscreen document
can only be verified by hand — see "Load the extension" in README.md.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from backend import protocol as p
from backend.config import PROJECT_ROOT, Settings, get_settings

EXTENSION = PROJECT_ROOT / "extension"
JS_TESTS = PROJECT_ROOT / "tests" / "extension"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="Node.js is not installed — extension JS tests NOT run")


def extension_files() -> list[Path]:
    return [f for f in EXTENSION.rglob("*") if f.is_file()]


def read(name: str) -> str:
    return (EXTENSION / name).read_text(encoding="utf-8")


def js_constant(source: str, name: str) -> int:
    match = re.search(rf"\b{name}\s*[:=]\s*(\d+)", source)
    assert match, f"{name} not found"
    return int(match.group(1))


# ------------------------------------------------------------------ static checks


def test_manifest_is_mv3_with_minimal_permissions():
    manifest = json.loads(read("manifest.json"))
    assert manifest["manifest_version"] == 3
    assert sorted(manifest["permissions"]) == ["activeTab", "offscreen", "storage", "tabCapture"]
    assert manifest["host_permissions"] == ["http://127.0.0.1:8765/*"]  # the local backend only
    assert "<all_urls>" not in json.dumps(manifest)
    assert "content_scripts" not in manifest  # nothing is injected into pages at this milestone
    assert manifest["background"] == {"service_worker": "background.js", "type": "module"}
    assert manifest["action"]["default_popup"] == "popup.html"


def test_every_file_the_extension_refers_to_exists():
    manifest = json.loads(read("manifest.json"))
    referenced = {manifest["background"]["service_worker"], manifest["action"]["default_popup"], "offscreen.html", "pcm-worklet.js"}
    for html in ("popup.html", "offscreen.html"):
        referenced.update(re.findall(r'(?:src|href)="([^"#:]+)"', read(html)))
    for name in sorted(referenced):
        assert (EXTENSION / name).is_file(), f"{name} is referenced but missing"
    for script in EXTENSION.rglob("*.js"):
        for target in re.findall(r'from "(\.[^"]+)"', script.read_text(encoding="utf-8")):
            assert (script.parent / target).resolve().is_file(), f"{script.name} imports missing {target}"


def test_no_remote_code_or_inline_script():
    """Manifest V3 forbids remote and inline scripts; also keeps the popup free of trackers."""
    for html in ("popup.html", "offscreen.html"):
        source = read(html)
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", source), f"inline script in {html}"
        assert not re.search(r'(?:src|href)="https?://', source), f"remote resource in {html}"
    for script in EXTENSION.rglob("*.js"):
        source = script.read_text(encoding="utf-8")
        assert "eval(" not in source and "new Function(" not in source, script.name
        assert "innerHTML" not in source, f"{script.name}: use textContent — subtitles are untrusted text"


def test_no_provider_secrets_in_the_extension():
    settings = Settings()
    secrets = [s.get_secret_value() for s in (settings.gnani_api_key, settings.groq_api_key, settings.client_token) if s]
    for file in extension_files():
        text = file.read_text(encoding="utf-8", errors="ignore")
        for secret in secrets:
            assert secret not in text, f"a secret from .env appears in extension/{file.name}"
        for name in ("GNANI_API_KEY", "GROQ_API_KEY", "x-api-key-id", "api.vachana.ai", "api.groq.com"):
            assert name.lower() not in text.lower(), f"extension/{file.name} mentions {name}"
        assert not re.search(r"gsk_[A-Za-z0-9]{20,}", text), f"Groq-key-shaped string in extension/{file.name}"


def test_protocol_constants_match_the_backend():
    source = read("lib/protocol.js")
    assert js_constant(source, "PROTOCOL_VERSION") == p.PROTOCOL_VERSION
    assert js_constant(source, "AUDIO_IN_SAMPLE_RATE") == p.AUDIO_IN_SAMPLE_RATE
    assert js_constant(source, "MAX_AUDIO_FRAME_BYTES") == p.MAX_AUDIO_FRAME_BYTES
    for js_name, value in (
        ("NORMAL", p.CLOSE_NORMAL), ("INTERNAL_ERROR", p.CLOSE_INTERNAL_ERROR),
        ("PROTOCOL_ERROR", p.CLOSE_PROTOCOL_ERROR), ("UNAUTHORIZED", p.CLOSE_UNAUTHORIZED),
        ("HELLO_TIMEOUT", p.CLOSE_HELLO_TIMEOUT), ("TOO_MANY_SESSIONS", p.CLOSE_TOO_MANY_SESSIONS),
    ):
        assert js_constant(source, js_name) == value
    pcm = read("lib/pcm.js")
    assert js_constant(pcm, "TARGET_SAMPLE_RATE") == p.AUDIO_IN_SAMPLE_RATE
    assert js_constant(pcm, "FRAME_SAMPLES") == 512  # Prisma's required frame size


def test_language_list_matches_the_backend():
    codes = re.findall(r'code:\s*"([a-z]{2}-IN)"', read("lib/languages.js"))
    assert len(codes) == 10 and set(codes) == set(p.TARGET_LANGUAGES)
    popup_codes = set(re.findall(r'value="([a-z]{2}-IN)"', read("popup.html")))
    assert popup_codes == set()  # the popup builds its list from languages.js, not a second copy


def test_consent_notice_names_who_receives_what():
    notice = read("popup.html")
    for required in ("Gnani AI", "Groq", "Tab audio", "Transcript text", "I understand and agree"):
        assert required in notice
    popup = read("popup.js")
    assert "consentAccepted" in popup
    background = read("background.js")
    assert "consentAccepted" in background  # enforced in the service worker too, not just hidden UI


# ------------------------------------------------------------------ JavaScript unit tests


@needs_node
def test_javascript_unit_tests_pass():
    result = subprocess.run(
        [NODE, "--test", "tests/extension/*.test.js"], cwd=PROJECT_ROOT, capture_output=True, text=True,
        encoding="utf-8", timeout=120,
    )
    summary = "\n".join(line for line in result.stdout.splitlines() if line.startswith(("ℹ", "✖", "not ok")))
    assert result.returncode == 0, f"{summary}\n{result.stdout[-3000:]}\n{result.stderr[-1000:]}"
    passed = re.search(r"ℹ pass (\d+)", result.stdout)
    assert passed and int(passed.group(1)) >= 30, summary


# ------------------------------------------------------------------ extension code ↔ real backend


@pytest.fixture
def scripted_backend(clean_env):
    """Real uvicorn server on a free port. The pipeline is the scripted TEST DOUBLE from
    test_websocket.py (canned subtitle + tone), so this exercises transport, not AI."""
    import uvicorn

    from backend.main import app
    from backend.session_manager import SessionManager
    from tests.test_websocket import TOKEN, ScriptedPipeline

    clean_env.setenv("VOICETRACE_CLIENT_TOKEN", TOKEN)
    clean_env.setenv("VOICETRACE_ALLOWED_ORIGINS", "[]")
    get_settings.cache_clear()
    ScriptedPipeline.instances = []
    ScriptedPipeline.fail_tts_after_chunks = None
    ScriptedPipeline.crash_on_feed = False
    app.state.sessions = SessionManager()
    app.state.pipeline_factory = ScriptedPipeline
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    yield f"ws://127.0.0.1:{port}/ws", TOKEN, ScriptedPipeline
    server.should_exit = True
    thread.join(timeout=10)
    app.state.pipeline_factory = None
    get_settings.cache_clear()


def run_client(url: str, token: str) -> tuple[int, dict]:
    result = subprocess.run(
        [NODE, str(JS_TESTS / "integration_client.mjs"), url, token],
        cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.stdout.strip(), f"client printed nothing; stderr: {result.stderr[-2000:]}"
    return result.returncode, json.loads(result.stdout.strip().splitlines()[-1])


@needs_node
def test_extension_client_code_talks_to_the_real_backend(scripted_backend):
    url, token, pipeline_class = scripted_backend
    code, summary = run_client(url, token)
    assert code == 0, summary
    assert summary["states"][:2] == ["connecting", "ready"]
    assert summary["ready"]["protocol_version"] == 1 and summary["ready"]["target_lang"] == "en-IN"

    # Audio produced by the extension's encoder was accepted frame for frame by the backend.
    session = pipeline_class.instances[0].session
    assert summary["framesSent"] == session.audio_frames_in == 37  # 1.2 s at 48 kHz → 37 × 32 ms
    assert summary["framesDropped"] == 0
    assert session.audio_bytes_in == 37 * 1024
    assert session.client_version == "0.1.0"

    # Subtitles and audio came back in protocol order and the router paired every audio frame.
    types = [m["type"] for m in summary["messages"]]
    assert types[:4] == ["speech_state", "transcript_final", "translation", "audio_start"]
    assert types.count("audio_chunk") == summary["audioChunks"] == 5
    assert summary["audioBytes"] == 24_000  # the scripted 0.5 s tone at 24 kHz, 16-bit
    assert "error" not in types
    # The language change made in the client reached the pipeline.
    assert types[-1] == "status" and summary["messages"][-1]["code"] == "config_updated"
    assert pipeline_class.instances[0].target_lang == "kn-IN"
    # …and stop() ended the session cleanly on the server.
    deadline = time.monotonic() + 5
    while not pipeline_class.instances[0].stopped and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pipeline_class.instances[0].stopped


@needs_node
def test_extension_client_reports_a_wrong_token_as_fatal(scripted_backend):
    url, _token, pipeline_class = scripted_backend
    code, summary = run_client(url, "not-the-token")
    assert code == 0, summary
    assert summary["states"] == ["connecting", "failed", "idle"]
    assert "Invalid client token" in summary["failure"]
    assert summary["ready"] is None and pipeline_class.instances == []
