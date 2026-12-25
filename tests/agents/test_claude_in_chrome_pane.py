import pytest

from leashd import claude_in_chrome as cic
from leashd.agents.runtimes import _helpers
from leashd.agents.runtimes.tmux_manifest import PaneManifest
from leashd.agents.runtimes.tmux_session import TmuxClaudeSession, TmuxSessionManager
from leashd.agents.types import PermissionAllow
from leashd.core.config import LeashdConfig
from leashd.core.session import Session
from leashd.plugins.builtin.browser_tools import CLAUDE_IN_CHROME_AUTO_APPROVE
from leashd.plugins.builtin.web_agent import (
    WebConfig,
    _build_linkedin_recipe,
    build_web_instruction,
)
from leashd.plugins.builtin.workflow import _translate_tool_hint


def _session(**kwargs) -> Session:
    return Session(
        session_id="s", user_id="u", chat_id="c", working_directory="/w", **kwargs
    )


@pytest.fixture
def config(tmp_path):
    return LeashdConfig(approved_directories=[tmp_path], browser_backend="auto")


@pytest.fixture
def supported(monkeypatch):
    monkeypatch.setattr(_helpers, "claude_in_chrome_supported", lambda: True)


def test_guidance_names_claude_in_chrome(config, supported):
    text = _helpers.build_runtime_guidance(config, _session())
    assert "mcp__claude-in-chrome__" in text


@pytest.mark.parametrize(
    "session",
    [
        {"task_run_id": "t"},
        {"web_active": True, "browser_backend": "agent-browser"},
    ],
)
def test_guidance_stays_on_agent_browser(config, supported, session):
    text = _helpers.build_runtime_guidance(config, _session(**session))
    assert "mcp__claude-in-chrome__" not in text
    assert "agent-browser" in text


def test_guidance_falls_back_on_an_unsupported_host(config, monkeypatch):
    monkeypatch.setattr(_helpers, "claude_in_chrome_supported", lambda: False)
    text = _helpers.build_runtime_guidance(config, _session())
    assert "mcp__claude-in-chrome__" not in text


def test_auto_keeps_agent_browser_configured(config):
    assert _helpers.build_agent_browser_env(config, _session())
    args = _helpers.build_agent_cli_args(
        config=config,
        session=_session(),
        settings=None,
        perm_mode="auto",
        model=None,
        append_system_prompt=None,
        resume_token=None,
    )
    assert "mcp__playwright__browser_click" in " ".join(args)
    assert "--chrome" not in args


class _Gatekeeper:
    def __init__(self):
        self.seen = []

    async def check(self, *args, claude_in_chrome=False, **kwargs):
        self.seen.append(claude_in_chrome)
        return PermissionAllow(updated_input=args[1])

    async def check_auto_gated(self, *args, claude_in_chrome=False, **kwargs):
        self.seen.append(claude_in_chrome)


def _pane(tmp_path, **attrs):
    cs = TmuxClaudeSession(
        session_id="s",
        chat_id="c",
        user_id="u",
        working_directory=str(tmp_path),
        mode="auto",
        task_run_id=None,
        plan_origin=None,
        tmux_name="leashd_s",
        settings_path=tmp_path / "s.json",
    )
    for name, value in {
        "has_claude_in_chrome": True,
        "prefers_claude_in_chrome": True,
        **attrs,
    }.items():
        setattr(cs, name, value)
    return cs


@pytest.mark.parametrize(
    ("attrs", "backend", "expected"),
    [
        ({}, "auto", True),
        ({}, "agent-browser", False),
        ({"has_claude_in_chrome": False}, "auto", False),
        ({"prefers_claude_in_chrome": False}, "auto", False),
        ({"task_run_id": "t"}, "auto", False),
    ],
)
async def test_every_gate_is_told_which_panes_use_chrome(
    tmp_path, attrs, backend, expected
):
    config = LeashdConfig(approved_directories=[tmp_path], browser_backend=backend)
    tsm = TmuxSessionManager(config)
    gatekeeper = _Gatekeeper()
    tsm._gatekeeper = gatekeeper
    cs = _pane(tmp_path, **attrs)
    tsm._sessions["s"] = cs
    tsm._by_uuid["u1"] = "s"
    body = {
        "session_id": "u1",
        "tool_name": "Bash",
        "tool_input": {"command": "agent-browser open x"},
    }
    await tsm._on_pre_tool_impl({**body, "permission_mode": "auto"})
    await tsm._on_pre_tool_impl({**body, "permission_mode": "default"})
    await tsm._on_permission_request_impl(body)
    assert gatekeeper.seen == [expected] * 3


def test_a_restart_keeps_the_pane_flags(config, tmp_path):
    tsm = TmuxSessionManager(config)
    manifest = tsm._manifest_for(_pane(tmp_path))
    assert manifest.has_claude_in_chrome is True
    assert manifest.prefers_claude_in_chrome is True
    old = PaneManifest.from_payload(
        {
            "schema_version": manifest.schema_version,
            "session_id": "s",
            "chat_id": "c",
            "user_id": "u",
            "working_directory": "/w",
        }
    )
    assert old is not None
    assert old.has_claude_in_chrome is False


def test_web_instruction_uses_chrome_tools():
    text = build_web_instruction(
        WebConfig(description="x"), None, browser_backend="claude-in-chrome"
    )
    assert "mcp__claude-in-chrome__navigate" in text
    assert "agent-browser close" not in text
    recipe = _build_linkedin_recipe("claude-in-chrome")
    assert "mcp__claude-in-chrome__read_page" in recipe.auth_instruction
    assert (
        _translate_tool_hint("browser_snapshot", "claude-in-chrome")
        == "mcp__claude-in-chrome__read_page"
    )


@pytest.mark.parametrize("connected", [True, False])
async def test_web_command_picks_the_browser(tmp_path, monkeypatch, connected):
    from unittest.mock import MagicMock

    from leashd.core.events import COMMAND_WEB, Event
    from leashd.plugins.builtin.web_agent import WebAgentPlugin

    monkeypatch.setattr(cic, "claude_in_chrome_supported", lambda: True)
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: connected)
    plugin = WebAgentPlugin()
    plugin._browser_backend = "auto"
    plugin._event_bus = MagicMock()
    session = _session().model_copy(update={"working_directory": str(tmp_path)})
    gatekeeper = MagicMock()
    event = Event(
        name=COMMAND_WEB,
        data={
            "session": session,
            "chat_id": "c",
            "args": "check the news",
            "gatekeeper": gatekeeper,
            "prompt": "",
        },
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plugin._event_bus, "emit", _noop)
        await plugin._on_web_command(event)
    granted = {call.args[1] for call in gatekeeper.enable_tool_auto_approve.mock_calls}
    expected = "claude-in-chrome" if connected else "agent-browser"
    assert session.browser_backend == expected
    assert (granted >= CLAUDE_IN_CHROME_AUTO_APPROVE) is connected


async def _noop(*args, **kwargs):
    return None
