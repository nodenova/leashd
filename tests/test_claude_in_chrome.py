import json
import socket
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from leashd import claude_in_chrome as cic
from leashd.core.config import LeashdConfig
from leashd.core.session import Session


@pytest.fixture
def bridge(monkeypatch):
    with TemporaryDirectory(dir="/tmp") as root:
        monkeypatch.setattr(cic, "_BRIDGE_ROOT", Path(root))
        monkeypatch.setattr(cic.getpass, "getuser", lambda: "u")
        directory = Path(root) / "claude-mcp-browser-bridge-u"
        directory.mkdir()
        yield directory


@pytest.fixture
def onboarded(monkeypatch, tmp_path):
    for name in (*cic._AUTH_WITHOUT_CHROME, "LEASHD_TMUX_BYPASS_PERMISSIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / ".claude.json"
    path.write_text(json.dumps({"hasCompletedClaudeInChromeOnboarding": True}))
    return path


def _session(**kwargs) -> Session:
    return Session(
        session_id="s", user_id="u", chat_id="c", working_directory="/tmp", **kwargs
    )


def _config(tmp_path, backend="auto") -> LeashdConfig:
    return LeashdConfig(approved_directories=[tmp_path], browser_backend=backend)


def test_not_connected_without_a_bridge(monkeypatch, tmp_path):
    monkeypatch.setattr(cic, "_BRIDGE_ROOT", tmp_path)
    assert cic.claude_in_chrome_connected() is False


def test_connected_only_while_the_host_is_listening(bridge):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(bridge / "1.sock"))
    listener.listen(1)
    assert cic.claude_in_chrome_connected() is True
    listener.close()
    assert (bridge / "1.sock").exists()
    assert cic.claude_in_chrome_connected() is False


def test_supported_after_onboarding(onboarded):
    assert cic.claude_in_chrome_supported() is True


@pytest.mark.parametrize("content", ["{}", "[]", "not json"])
def test_unsupported_without_onboarding(onboarded, content):
    onboarded.write_text(content)
    assert cic.claude_in_chrome_supported() is False


@pytest.mark.parametrize("name", cic._AUTH_WITHOUT_CHROME)
def test_unsupported_for_sign_ins_claude_refuses(onboarded, monkeypatch, name):
    monkeypatch.setenv(name, "x")
    assert cic.claude_in_chrome_supported() is False


def test_unsupported_under_bypass_permissions(onboarded, monkeypatch):
    monkeypatch.setenv("LEASHD_TMUX_BYPASS_PERMISSIONS", "1")
    assert cic.claude_in_chrome_supported() is False


@pytest.mark.parametrize(
    ("backend", "session", "expected"),
    [
        ("auto", {}, True),
        ("agent-browser", {}, False),
        ("playwright", {}, False),
        ("auto", {"task_run_id": "t"}, False),
        ("auto", {"web_active": True, "browser_backend": "claude-in-chrome"}, True),
        ("auto", {"web_active": True, "browser_backend": "agent-browser"}, False),
        ("auto", {"web_active": False, "browser_backend": "agent-browser"}, True),
    ],
)
def test_prefers_claude_in_chrome(tmp_path, backend, session, expected):
    config = _config(tmp_path, backend)
    assert cic.prefers_claude_in_chrome(config, _session(**session)) is expected


def test_pane_env(onboarded, tmp_path):
    config = _config(tmp_path)
    assert cic.build_claude_in_chrome_env(config, _session()) == {cic.ENABLE_ENV: "1"}
    assert cic.build_claude_in_chrome_env(config, _session(task_run_id="t")) == {
        cic.ENABLE_ENV: "0"
    }
    onboarded.write_text("{}")
    assert cic.build_claude_in_chrome_env(config, _session()) == {}
    other = _config(tmp_path, "agent-browser")
    assert cic.build_claude_in_chrome_env(other, _session(task_run_id="t")) == {}


@pytest.mark.parametrize(
    ("backend", "fresh", "connected", "expected"),
    [
        ("auto", False, True, "claude-in-chrome"),
        ("auto", False, False, "agent-browser"),
        ("auto", True, True, "agent-browser"),
        ("playwright", False, True, "playwright"),
        ("agent-browser", False, True, "agent-browser"),
    ],
)
def test_resolve_web_backend(
    onboarded, monkeypatch, backend, fresh, connected, expected
):
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: connected)
    assert cic.resolve_web_backend(backend, fresh=fresh) == expected


def test_describe(onboarded, monkeypatch):
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: True)
    assert cic.describe_claude_in_chrome() == "connected"
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: False)
    assert "not connected" in cic.describe_claude_in_chrome()
    onboarded.write_text("{}")
    assert "not set up" in cic.describe_claude_in_chrome()
