"""Claude in Chrome detection and browser selection for the ``auto`` backend."""

from __future__ import annotations

import getpass
import json
import os
import socket
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from leashd.core.config import LeashdConfig
    from leashd.core.session import Session

logger = structlog.get_logger()

BACKEND_AUTO = "auto"
BACKEND_AGENT_BROWSER = "agent-browser"
BACKEND_CLAUDE_IN_CHROME = "claude-in-chrome"
BACKEND_PLAYWRIGHT = "playwright"

ENABLE_ENV = "CLAUDE_CODE_ENABLE_CFC"

_BRIDGE_ROOT = Path("/tmp")  # noqa: S108
_PROBE_TIMEOUT_SECONDS = 0.3

_AUTH_WITHOUT_CHROME = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def uses_agent_browser(backend: str | None) -> bool:
    """Whether *backend* can end up driving agent-browser, as a choice or a fallback."""
    return backend != BACKEND_PLAYWRIGHT


def _claude_global_config() -> Path:
    root = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(root).expanduser() if root else Path.home()) / ".claude.json"


def claude_in_chrome_supported() -> bool:
    """Whether a pane started on this host can be given Claude in Chrome.

    The user must have finished Claude Code's Chrome onboarding: a pane started
    with the feature on otherwise opens on the onboarding screen instead of the
    composer. Claude Code refuses the feature for API-key, env-token and
    third-party-provider sign-ins, and under ``bypassPermissions``.
    """
    if any(os.environ.get(name) for name in _AUTH_WITHOUT_CHROME):
        return False
    if os.environ.get("LEASHD_TMUX_BYPASS_PERMISSIONS") == "1":
        return False
    try:
        data = json.loads(_claude_global_config().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("hasCompletedClaudeInChromeOnboarding") is True
    )


def _bridge_dir() -> Path | None:
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        return None
    return _BRIDGE_ROOT / f"claude-mcp-browser-bridge-{user}"


def _accepts_connections(path: Path) -> bool:
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        return False
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.settimeout(_PROBE_TIMEOUT_SECONDS)
        try:
            probe.connect(str(path))
        except OSError:
            return False
    return True


def claude_in_chrome_connected() -> bool:
    """Whether a running Chrome is attached to Claude Code on this machine.

    Chrome starts Claude Code's native host, which listens on a socket named
    after its pid and goes away with the browser. The socket is dialled rather
    than listed, because a killed host leaves its file behind.
    """
    bridge = _bridge_dir()
    if bridge is None:
        return False
    try:
        sockets = sorted(bridge.glob("*.sock"))
    except OSError:
        return False
    return any(_accepts_connections(path) for path in sockets)


def prefers_claude_in_chrome(config: LeashdConfig, session: Session) -> bool:
    """Whether this session is one the ``auto`` backend moves to Claude in Chrome.

    ``/task`` phases run unattended and stay out of the user's logged-in
    browser. A ``/web`` run that started on agent-browser, because Chrome was
    not connected or ``--fresh`` asked for a clean profile, finishes there.
    """
    if config.browser_backend != BACKEND_AUTO or session.task_run_id is not None:
        return False
    return not (session.web_active and session.browser_backend == BACKEND_AGENT_BROWSER)


def resolve_web_backend(backend: str, *, fresh: bool) -> str:
    """The concrete browser a ``/web`` run starts on."""
    if backend != BACKEND_AUTO:
        return backend
    if not fresh and claude_in_chrome_supported() and claude_in_chrome_connected():
        return BACKEND_CLAUDE_IN_CHROME
    return BACKEND_AGENT_BROWSER


def build_claude_in_chrome_env(
    config: LeashdConfig, session: Session
) -> dict[str, str]:
    """The pane environment that turns Claude in Chrome on or off.

    An environment variable rather than ``--chrome``: the flag would put
    "chrome" in every pane's command line, where an unrelated
    ``pkill -f chrome`` matches it.
    """
    if config.browser_backend != BACKEND_AUTO:
        return {}
    if session.task_run_id is not None:
        return {ENABLE_ENV: "0"}
    return {ENABLE_ENV: "1"} if claude_in_chrome_supported() else {}


def describe_claude_in_chrome() -> str:
    if not claude_in_chrome_supported():
        return "not set up on this host (run `claude --chrome` once); agent-browser is used"
    if not claude_in_chrome_connected():
        return "set up, Chrome not connected; agent-browser is used until it is"
    return "connected"
