"""Browser tools plugin — observability for Playwright MCP, agent-browser and
Claude in Chrome.

The ``agent-browser`` command tables below track the CLI's subcommand surface
(verified against 0.33.0) and sort it into four tiers:

``readonly``
    Observation only — auto-allowed by the shipped policies.
``mutation``
    Drives the page or the browser session — policy-gated, and auto-approved
    inside the ``/task`` verify phase.
``credential``
    Reaches auth material (cookies, storage, saved logins, clipboard, state
    files). Gated like a mutation but never auto-approved on a caller's
    behalf, so a phase that auto-approves browsing cannot also lift secrets.
``privileged``
    Outside the browser-automation trust envelope: installs code
    (``plugin``), binds a network listener (``mcp``, ``dashboard``,
    ``stream``), attaches to the user's real Chrome (``connect``), ships page
    content to a third party (``chat``), carries opaque nested commands past
    per-segment evaluation (``batch``), or resolves agent-browser's own
    confirmation gate (``confirm``/``deny``). Always human-gated.

Unrecognized subcommands classify as ``None`` and fall through to the policy
default (``require_approval``), so a future CLI release fails closed.
"""

from __future__ import annotations

import re
import shutil
from typing import TYPE_CHECKING, Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict

from leashd.core.events import TOOL_ALLOWED, TOOL_DENIED, TOOL_GATED
from leashd.core.safety.analyzer import (
    command_units,
    inline_shell_script,
    strip_benign_prefixes,
)
from leashd.core.safety.policy import normalize_tool_name
from leashd.plugins.base import LeashdPlugin, PluginMeta

if TYPE_CHECKING:
    from leashd.core.events import Event
    from leashd.plugins.base import PluginContext

logger = structlog.get_logger()

PLAYWRIGHT_MCP_HINT = (
    "The playwright browser backend runs @playwright/mcp through npx, which "
    "was not found. Install Node.js, then run `npx playwright install chromium`."
)


def playwright_mcp_available() -> bool:
    return shutil.which("npx") is not None


BROWSER_READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "browser_snapshot",
        "browser_take_screenshot",
        "browser_console_messages",
        "browser_network_requests",
        "browser_tab_list",
        "browser_wait_for",
        "browser_generate_playwright_test",
    }
)

BROWSER_MUTATION_TOOLS: frozenset[str] = frozenset(
    {
        "browser_navigate",
        "browser_navigate_back",
        "browser_navigate_forward",
        "browser_click",
        "browser_type",
        "browser_hover",
        "browser_drag",
        "browser_press_key",
        "browser_select_option",
        "browser_file_upload",
        "browser_handle_dialog",
        "browser_fill_form",
        "browser_evaluate",
        "browser_tabs",
        "browser_tab_new",
        "browser_tab_select",
        "browser_tab_close",
        "browser_resize",
        "browser_pdf_save",
        "browser_close",
        "browser_install",
    }
)

ALL_BROWSER_TOOLS: frozenset[str] = BROWSER_READONLY_TOOLS | BROWSER_MUTATION_TOOLS


class BrowserToolSet(BaseModel):
    model_config = ConfigDict(frozen=True)

    snap_tool: str
    screenshot_tool: str
    eval_tool: str
    click_tool: str
    type_tool: str
    navigate_tool: str
    press_key_tool: str
    new_tab_tool: str


BROWSER_TOOL_SETS: dict[str, BrowserToolSet] = {
    "playwright": BrowserToolSet(
        snap_tool="browser_snapshot",
        screenshot_tool="browser_take_screenshot",
        eval_tool="browser_evaluate",
        click_tool="browser_click",
        type_tool="browser_type",
        navigate_tool="browser_navigate",
        press_key_tool="browser_press_key",
        new_tab_tool="browser_tab_new",
    ),
    "agent-browser": BrowserToolSet(
        snap_tool="agent-browser snapshot -i",
        screenshot_tool="agent-browser screenshot",
        eval_tool="agent-browser eval",
        click_tool="agent-browser click",
        type_tool="agent-browser type",
        navigate_tool="agent-browser open",
        press_key_tool="agent-browser press",
        new_tab_tool="agent-browser tab new",
    ),
    "claude-in-chrome": BrowserToolSet(
        snap_tool="mcp__claude-in-chrome__read_page",
        screenshot_tool="mcp__claude-in-chrome__computer (action: screenshot)",
        eval_tool="mcp__claude-in-chrome__javascript_tool",
        click_tool="mcp__claude-in-chrome__computer (action: left_click)",
        type_tool="mcp__claude-in-chrome__computer (action: type)",
        navigate_tool="mcp__claude-in-chrome__navigate",
        press_key_tool="mcp__claude-in-chrome__computer (action: key)",
        new_tab_tool="mcp__claude-in-chrome__tabs_create_mcp",
    ),
}

SCREENSHOT_SAVE_DIR = ".leashd"

CLAUDE_IN_CHROME_PREFIX = "mcp__claude-in-chrome__"

CLAUDE_IN_CHROME_NAVIGATE = f"{CLAUDE_IN_CHROME_PREFIX}navigate"

ClaudeInChromeTier = Literal["readonly", "mutation", "privileged"]

_CLAUDE_IN_CHROME_TOOL_TIERS: dict[ClaudeInChromeTier, frozenset[str]] = {
    "readonly": frozenset(
        {
            "find",
            "get_page_text",
            "list_connected_browsers",
            "read_console_messages",
            "read_page",
            "tabs_context_mcp",
        }
    ),
    "mutation": frozenset(
        {
            "computer",
            "form_input",
            "gif_creator",
            "navigate",
            "resize_window",
            "tabs_close_mcp",
            "tabs_create_mcp",
        }
    ),
    "privileged": frozenset(
        {
            "file_upload",
            "javascript_tool",
            "read_network_requests",
            "select_browser",
            "switch_browser",
            "upload_image",
        }
    ),
}

_CLAUDE_IN_CHROME_BATCH = "browser_batch"

_CLAUDE_IN_CHROME_READONLY_ACTIONS: frozenset[str] = frozenset(
    {"screenshot", "wait", "zoom"}
)

_URL_IGNORED_CHARS_RE = re.compile(r"[\x00-\x20\x7f]")

_URL_PREFIX_RE = re.compile(r"^([^/?#\\]*?):")

_HOST_AND_PORT_RE = re.compile(
    r"^(?:localhost|[a-z0-9-]+(?:\.[a-z0-9-]+)+|\[[0-9a-f:.]+\]):\d{1,5}(?:[/?#]|$)",
    re.IGNORECASE,
)

_BRACKETED_HOST_RE = re.compile(r"^\[[0-9a-f:.]+\](?:[/?#]|$)", re.IGNORECASE)

_WEB_URL_SCHEMES: frozenset[str] = frozenset({"http", "https"})

CLAUDE_IN_CHROME_AUTO_APPROVE: frozenset[str] = frozenset(
    f"{CLAUDE_IN_CHROME_PREFIX}{tool}"
    for tool in (
        _CLAUDE_IN_CHROME_TOOL_TIERS["readonly"]
        | _CLAUDE_IN_CHROME_TOOL_TIERS["mutation"]
    )
)

_CLAUDE_IN_CHROME_ALIAS_PREFIX = "claude-in-chrome:"


def claude_in_chrome_alias(tier: ClaudeInChromeTier) -> str:
    """The policy tool name that stands for every call of one tier."""
    return f"{_CLAUDE_IN_CHROME_ALIAS_PREFIX}{tier}"


def is_claude_in_chrome_alias(name: str) -> bool:
    return name.startswith(_CLAUDE_IN_CHROME_ALIAS_PREFIX)


def expand_claude_in_chrome_alias(name: str) -> list[str]:
    """Real tool names behind a policy alias; any other name is returned as is.

    Only tools that never leave the tier are named, so the result is safe in a
    native allow rule. ``computer``, ``navigate`` and ``browser_batch`` change
    tier with their input.
    """
    if not is_claude_in_chrome_alias(name):
        return [name]
    tier = name.removeprefix(_CLAUDE_IN_CHROME_ALIAS_PREFIX)
    tools: set[str] = set()
    for known, members in _CLAUDE_IN_CHROME_TOOL_TIERS.items():
        if known == tier:
            tools |= members
    tools -= {"computer", "navigate"}
    return sorted(f"{CLAUDE_IN_CHROME_PREFIX}{tool}" for tool in tools)


def _non_web_scheme(url: object) -> str | None:
    """The scheme of a URL that is not plainly a web page, else None.

    Browsers drop whitespace and control characters from a URL before reading
    its scheme, so they are dropped here too. Anything before the first colon
    counts as a scheme unless it is ``http(s)`` or an unmistakable host.
    """
    text = _URL_IGNORED_CHARS_RE.sub("", str(url or ""))
    match = _URL_PREFIX_RE.match(text)
    if match is None or _HOST_AND_PORT_RE.match(text) or _BRACKETED_HOST_RE.match(text):
        return None
    scheme = match.group(1).lower()
    if scheme in _WEB_URL_SCHEMES:
        return None
    return scheme if re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme) else "unknown"


def _batch_calls(tool_input: dict[str, Any]) -> list[tuple[str, dict[str, Any]]] | None:
    actions = tool_input.get("actions")
    if not isinstance(actions, list) or not actions:
        return None
    calls: list[tuple[str, dict[str, Any]]] = []
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get("name"), str):
            return None
        inner = action.get("input", {})
        if not isinstance(inner, dict):
            return None
        bare = action["name"].removeprefix(CLAUDE_IN_CHROME_PREFIX)
        calls.append((f"{CLAUDE_IN_CHROME_PREFIX}{bare}", inner))
    return calls


def classify_claude_in_chrome_call(
    tool_name: str, tool_input: dict[str, Any]
) -> ClaudeInChromeTier | None:
    """Tier of a Claude in Chrome call, or None when leashd does not know it.

    ``javascript_tool`` and network reads can lift session credentials out of
    the user's own browser, uploads hand over local files, and choosing a
    browser moves the session to another machine's Chrome, so those are
    privileged. So is a ``navigate`` to anything but a web page:
    ``javascript:`` runs code and ``file:`` reads the disk. A batch takes the
    strictest tier it contains and is privileged when any of it is unknown.
    """
    if not tool_name.startswith(CLAUDE_IN_CHROME_PREFIX):
        return None
    tool = tool_name.removeprefix(CLAUDE_IN_CHROME_PREFIX)
    if tool == _CLAUDE_IN_CHROME_BATCH:
        calls = _batch_calls(tool_input)
        if calls is None or any(
            name.removeprefix(CLAUDE_IN_CHROME_PREFIX) == _CLAUDE_IN_CHROME_BATCH
            for name, _ in calls
        ):
            return "privileged"
        tiers = {classify_claude_in_chrome_call(name, inner) for name, inner in calls}
        if None in tiers or "privileged" in tiers:
            return "privileged"
        return "mutation" if "mutation" in tiers else "readonly"
    if tool == "computer":
        action = tool_input.get("action")
        return (
            "readonly" if action in _CLAUDE_IN_CHROME_READONLY_ACTIONS else "mutation"
        )
    if tool == "navigate" and _non_web_scheme(tool_input.get("url")):
        return "privileged"
    for tier, members in _CLAUDE_IN_CHROME_TOOL_TIERS.items():
        if tool in members:
            return tier
    return None


def claude_in_chrome_approval_keys(
    tool_name: str, tool_input: dict[str, Any]
) -> list[str]:
    """What has to be granted for a call to run unasked, most sensitive first.

    Keys keep the server prefix. Bare names such as ``find`` or ``navigate``
    are common enough that a browsing grant would reach other MCP servers.
    """
    if tool_name == f"{CLAUDE_IN_CHROME_PREFIX}{_CLAUDE_IN_CHROME_BATCH}":
        calls = _batch_calls(tool_input)
        nested = any(name == tool_name for name, _ in calls or [])
        if calls is None or nested:
            return [tool_name]
        privileged: list[str] = []
        browsing: list[str] = []
        observing: list[str] = []
        for name, inner in calls:
            keys = claude_in_chrome_approval_keys(name, inner)
            tier = classify_claude_in_chrome_call(name, inner)
            if tier == "readonly":
                observing += keys
            elif tier == "mutation":
                browsing += keys
            else:
                privileged += keys
        gated = [*privileged, *browsing] or observing
        return list(dict.fromkeys(gated))
    if tool_name == CLAUDE_IN_CHROME_NAVIGATE:
        scheme = _non_web_scheme(tool_input.get("url"))
        if scheme:
            return [f"{tool_name} {scheme}:"]
    return [tool_name]


def is_browser_tool(tool_name: str) -> bool:
    """Check if a tool is a browser tool, normalizing MCP prefixes."""
    return normalize_tool_name(tool_name) in ALL_BROWSER_TOOLS


AgentBrowserTier = Literal["readonly", "mutation", "credential", "privileged"]

AGENT_BROWSER_READONLY_COMMANDS: frozenset[str] = frozenset(
    {
        "snapshot",
        "screenshot",
        "console",
        "errors",
        "get",
        "is",
        "wait",
        "diff",
        "highlight",
        "react",
        "skills",
        "profiles",
    }
)

AGENT_BROWSER_NAVIGATING_READ_COMMANDS: frozenset[str] = frozenset(
    {"read", "a11y", "vitals"}
)

AGENT_BROWSER_DIAGNOSTIC_COMMANDS: frozenset[str] = frozenset({"doctor"})

AGENT_BROWSER_MUTATION_COMMANDS: frozenset[str] = frozenset(
    {
        "open",
        "back",
        "forward",
        "reload",
        "close",
        "click",
        "dblclick",
        "fill",
        "type",
        "check",
        "uncheck",
        "select",
        "press",
        "keyboard",
        "keydown",
        "keyup",
        "focus",
        "hover",
        "drag",
        "find",
        "scroll",
        "scrollintoview",
        "mouse",
        "swipe",
        "tap",
        "device",
        "upload",
        "download",
        "dialog",
        "eval",
        "set",
        "pdf",
        "frame",
        "pushstate",
        "window",
        "network",
        "record",
        "profiler",
        "trace",
        "inspect",
        "removeinitscript",
    }
)

AGENT_BROWSER_CREDENTIAL_COMMANDS: frozenset[str] = frozenset(
    {
        "auth",
        "state",
        "cookies",
        "storage",
        "clipboard",
    }
)

AGENT_BROWSER_PRIVILEGED_COMMANDS: frozenset[str] = frozenset(
    {
        "plugin",
        "chat",
        "mcp",
        "dashboard",
        "stream",
        "connect",
        "confirm",
        "deny",
        "install",
        "upgrade",
        "batch",
    }
)

_AGENT_BROWSER_TAB_READONLY: frozenset[str] = frozenset({"list"})
_AGENT_BROWSER_TAB_MUTATION: frozenset[str] = frozenset({"new", "close"})

AGENT_BROWSER_AUTO_APPROVE: frozenset[str] = frozenset(
    {
        *(f"Bash::agent-browser {cmd}" for cmd in AGENT_BROWSER_READONLY_COMMANDS),
        *(
            f"Bash::agent-browser {cmd}"
            for cmd in AGENT_BROWSER_NAVIGATING_READ_COMMANDS
        ),
        *(f"Bash::agent-browser {cmd}" for cmd in AGENT_BROWSER_MUTATION_COMMANDS),
        "Bash::agent-browser tab",
        "Bash::agent-browser session",
    }
)

_AGENT_BROWSER_CMD_RE = re.compile(r"^agent-browser\s+(\S+)(?:\s+(\S+))?")

_URL_ARG_RE = re.compile(r"(?:https?://|\bwww\.)", re.IGNORECASE)

# Known subcommands used by strip_agent_browser_flags to disambiguate
# ``--flag <value>`` from ``--bool-flag <subcommand>``.
_AGENT_BROWSER_KNOWN_SUBS: frozenset[str] = (
    AGENT_BROWSER_READONLY_COMMANDS
    | AGENT_BROWSER_NAVIGATING_READ_COMMANDS
    | AGENT_BROWSER_DIAGNOSTIC_COMMANDS
    | AGENT_BROWSER_MUTATION_COMMANDS
    | AGENT_BROWSER_CREDENTIAL_COMMANDS
    | AGENT_BROWSER_PRIVILEGED_COMMANDS
    | frozenset({"tab", "session"})
)


_SHELL_OPERATOR_CHARS = frozenset("|;&<>")


def strip_agent_browser_flags(command: str) -> str:
    """Drop leading ``-x``/``--flag [value]`` tokens between ``agent-browser``
    and its real subcommand.

    Fixes a normalization gap where ``agent-browser --session foo click @e5``
    collapses to a bare ``Bash::agent-browser`` key and dodges the
    ``AGENT_BROWSER_AUTO_APPROVE`` allowlist, forcing a human approval prompt
    even inside ``/test``. Known subcommand names are never consumed as a
    flag's value, so boolean flags like ``--headless click`` work correctly.

    Non-agent-browser commands are returned unchanged.
    """
    if not command.startswith("agent-browser"):
        return command
    tokens = command.split()
    i = 1  # tokens[0] == "agent-browser"
    while i < len(tokens):
        tok = tokens[i]
        if not tok.startswith("-"):
            break
        if "=" in tok:
            # --flag=value — self-contained
            i += 1
            continue
        if i + 1 < len(tokens):
            nxt = tokens[i + 1]
            if (
                nxt.startswith("-")
                or nxt in _AGENT_BROWSER_KNOWN_SUBS
                or nxt[:1] in _SHELL_OPERATOR_CHARS
            ):
                i += 1
            else:
                i += 2
        else:
            i += 1
    rest = tokens[i:]
    if i == 1 or not rest or rest[0][:1] in _SHELL_OPERATOR_CHARS:
        return command
    return "agent-browser " + " ".join(rest)


def classify_agent_browser_command(
    command: str,
) -> tuple[str, AgentBrowserTier] | None:
    """Parse a Bash command → ``(subcommand, tier)``, or None if unrecognized.

    ``tab`` switches by id or label (``tab t2``, ``tab docs``) rather than a
    named verb, so any argument that isn't ``list``/``new``/``close`` is a
    switch and classifies as a mutation.

    ``find`` defaults to the ``click`` action when none is given, so the whole
    subcommand is a mutation — ``find text "Delete account"`` deletes.

    ``read``/``a11y``/``vitals`` navigate when handed a URL and merely observe
    when bare; the URL form is a mutation.

    ``doctor`` is read-only diagnosis until ``--fix``, which reinstalls Chrome
    and purges saved state.
    """
    command = strip_agent_browser_flags(command)
    m = _AGENT_BROWSER_CMD_RE.match(command)
    if not m:
        return None
    sub = m.group(1)
    arg2 = m.group(2)
    named_arg = arg2 if arg2 and not arg2.startswith("-") else None

    if sub == "tab":
        if named_arg is None:
            return "tab", "readonly"
        if named_arg in _AGENT_BROWSER_TAB_READONLY:
            return f"tab {named_arg}", "readonly"
        if named_arg in _AGENT_BROWSER_TAB_MUTATION:
            return f"tab {named_arg}", "mutation"
        return "tab switch", "mutation"
    if sub == "session":
        return (f"session {named_arg}" if named_arg else "session"), "readonly"
    if sub in AGENT_BROWSER_DIAGNOSTIC_COMMANDS:
        return sub, "privileged" if "--fix" in command.split() else "readonly"
    if sub in AGENT_BROWSER_NAVIGATING_READ_COMMANDS:
        return sub, "mutation" if _URL_ARG_RE.search(command) else "readonly"

    if sub in AGENT_BROWSER_READONLY_COMMANDS:
        return sub, "readonly"
    if sub in AGENT_BROWSER_MUTATION_COMMANDS:
        return sub, "mutation"
    if sub in AGENT_BROWSER_CREDENTIAL_COMMANDS:
        return sub, "credential"
    if sub in AGENT_BROWSER_PRIVILEGED_COMMANDS:
        return sub, "privileged"
    return None


def parse_agent_browser_command(command: str) -> tuple[str, bool] | None:
    """Parse Bash command → (subcommand, is_mutation) or None.

    Everything above the ``readonly`` tier reports as a mutation; callers that
    need the finer distinction use :func:`classify_agent_browser_command`.
    """
    classified = classify_agent_browser_command(command)
    if classified is None:
        return None
    sub, tier = classified
    return sub, tier != "readonly"


def is_agent_browser_command(tool_name: str, tool_input: dict[str, object]) -> bool:
    """Check if a Bash tool call is an agent-browser command."""
    if tool_name != "Bash":
        return False
    command = str(tool_input.get("command", ""))
    return command.startswith("agent-browser")


_AGENT_BROWSER_HOUSEKEEPING: frozenset[str] = frozenset(
    {"close", "doctor", "profiles", "session", "skills"}
)

_AGENT_BROWSER_HELPER_SCRIPTS: frozenset[str] = frozenset({"search-batch.sh"})

_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=\S*$")

_AGENT_BROWSER_CARRIERS: frozenset[str] = frozenset(
    {"bunx", "do", "dlx", "else", "exec", "npx", "pnpm", "then", "xargs", "yarn"}
)


def _unit_drives_agent_browser(unit: str) -> bool:
    script = inline_shell_script(unit)
    if script is not None:
        return drives_agent_browser(script)
    tokens = strip_benign_prefixes(unit).split()
    carried = False
    for position, token in enumerate(tokens):
        head = token.strip("\"'(){}!").rsplit("/", 1)[-1]
        if not head or _ENV_ASSIGNMENT_RE.match(token):
            continue
        if head in _AGENT_BROWSER_HELPER_SCRIPTS:
            return True
        if head == "agent-browser" or head.startswith("agent-browser@"):
            rest = strip_agent_browser_flags(
                " ".join(["agent-browser", *tokens[position + 1 :]])
            ).split()
            return (
                len(rest) > 1
                and not rest[1].startswith("-")
                and rest[1] not in _AGENT_BROWSER_HOUSEKEEPING
                and "--help" not in rest
            )
        if head in _AGENT_BROWSER_CARRIERS:
            carried = True
            continue
        if carried and (head.startswith("-") or head.isdigit()):
            continue
        return False
    return False


def drives_agent_browser(command: str) -> bool:
    """Whether a Bash command opens or drives an agent-browser browser.

    Housekeeping (``close``, ``doctor``, ``--help`` …) opens no window, so it
    does not count.
    """
    return any(_unit_drives_agent_browser(text) for text, _ in command_units(command))


class BrowserToolsPlugin(LeashdPlugin):
    meta = PluginMeta(
        name="browser_tools",
        version="0.3.0",
        description=(
            "Observability for Playwright MCP, agent-browser and Claude in Chrome tools"
        ),
    )

    async def initialize(self, context: PluginContext) -> None:
        context.event_bus.subscribe(TOOL_GATED, self._on_tool_gated)
        context.event_bus.subscribe(TOOL_ALLOWED, self._on_tool_allowed)
        context.event_bus.subscribe(TOOL_DENIED, self._on_tool_denied)

    async def start(self) -> None:
        logger.info(
            "browser_tools_plugin_ready",
            readonly_count=len(BROWSER_READONLY_TOOLS),
            mutation_count=len(BROWSER_MUTATION_TOOLS),
            total_count=len(ALL_BROWSER_TOOLS),
        )

    async def stop(self) -> None:
        pass

    def _detect_browser_event(
        self, event: Event
    ) -> tuple[str, bool, str, AgentBrowserTier] | None:
        """Detect a browser tool event → (tool_name, is_mutation, backend, tier)."""
        tool_name = event.data.get("tool_name", "")

        if tool_name.startswith(CLAUDE_IN_CHROME_PREFIX):
            chrome_tier = classify_claude_in_chrome_call(
                tool_name, event.data.get("tool_input") or {}
            )
            effective: AgentBrowserTier = chrome_tier or "privileged"
            return tool_name, effective != "readonly", "claude-in-chrome", effective

        if is_browser_tool(tool_name):
            normalized = normalize_tool_name(tool_name)
            is_mutation = normalized in BROWSER_MUTATION_TOOLS
            tier: AgentBrowserTier = "mutation" if is_mutation else "readonly"
            return tool_name, is_mutation, "playwright", tier

        if tool_name == "Bash":
            tool_input = event.data.get("tool_input", {})
            command = str(tool_input.get("command", "")) if tool_input else ""
            classified = classify_agent_browser_command(command)
            if classified:
                sub, tier = classified
                return (
                    f"agent-browser {sub}",
                    tier != "readonly",
                    "agent-browser",
                    tier,
                )

        return None

    async def _on_tool_gated(self, event: Event) -> None:
        detected = self._detect_browser_event(event)
        if not detected:
            return
        tool_name, is_mutation, backend, tier = detected
        logger.info(
            "browser_tool_gated",
            tool_name=tool_name,
            is_mutation=is_mutation,
            tier=tier,
            backend=backend,
            session_id=event.data.get("session_id", "unknown"),
        )

    async def _on_tool_allowed(self, event: Event) -> None:
        detected = self._detect_browser_event(event)
        if not detected:
            return
        tool_name, _is_mutation, backend, tier = detected
        logger.info(
            "browser_tool_allowed",
            tool_name=tool_name,
            tier=tier,
            backend=backend,
            session_id=event.data.get("session_id", "unknown"),
        )

    async def _on_tool_denied(self, event: Event) -> None:
        detected = self._detect_browser_event(event)
        if not detected:
            return
        tool_name, _is_mutation, backend, tier = detected
        logger.warning(
            "browser_tool_denied",
            tool_name=tool_name,
            tier=tier,
            backend=backend,
            reason=event.data.get("reason", ""),
            session_id=event.data.get("session_id", "unknown"),
        )
