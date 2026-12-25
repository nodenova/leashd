from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import leashd
from leashd import claude_in_chrome as cic
from leashd.agents.runtimes.tmux_session import native_allow_rules, native_ask_rules
from leashd.agents.types import PermissionAllow, PermissionDeny
from leashd.core.events import EventBus
from leashd.core.safety.approvals import ApprovalResult
from leashd.core.safety.audit import AuditLogger
from leashd.core.safety.gatekeeper import (
    CLAUDE_IN_CHROME_BROWSING_SCOPE,
    ToolGatekeeper,
    approve_all_grant,
    approve_all_group,
)
from leashd.core.safety.policy import PolicyDecision, PolicyEngine
from leashd.core.safety.sandbox import SandboxEnforcer
from leashd.plugins.builtin.browser_tools import (
    CLAUDE_IN_CHROME_AUTO_APPROVE,
    classify_claude_in_chrome_call,
    claude_in_chrome_approval_keys,
    drives_agent_browser,
)

POLICIES = Path(leashd.__file__).parent / "policies"
C = "mcp__claude-in-chrome__"


def batch(*calls):
    return {"actions": [{"name": n, "input": i} for n, i in calls]}


CLICK = ("computer", {"action": "left_click"})
SHOT = ("computer", {"action": "screenshot"})
JS = ("javascript_tool", {"text": "1"})

CALLS = [
    ("read_page", {}, "readonly"),
    ("find", {}, "readonly"),
    ("computer", {"action": "screenshot"}, "readonly"),
    ("computer", {"action": "left_click"}, "mutation"),
    ("computer", {}, "mutation"),
    ("navigate", {"url": "https://a.b"}, "mutation"),
    ("navigate", {"url": "localhost:3000/x"}, "mutation"),
    ("navigate", {"url": "back"}, "mutation"),
    ("navigate", {"url": "a.b:8080/x"}, "mutation"),
    ("navigate", {"url": "127.0.0.1:3000"}, "mutation"),
    ("navigate", {"url": "[::1]:3000/x"}, "mutation"),
    ("navigate", {"url": "[::1]/x"}, "mutation"),
    ("navigate", {"url": "a.b/x?u=http://c"}, "mutation"),
    ("navigate", {"url": "javascript:alert(1)"}, "privileged"),
    ("navigate", {"url": "javascript:1/alert(1)"}, "privileged"),
    ("navigate", {"url": "javascript:1"}, "privileged"),
    ("navigate", {"url": "java\tscript:alert(1)"}, "privileged"),
    ("navigate", {"url": "java\nscript:1?a"}, "privileged"),
    ("navigate", {"url": "\x01JavaScript:alert(1)"}, "privileged"),
    ("navigate", {"url": "\ufeffjavascript:alert(1)"}, "privileged"),
    ("navigate", {"url": "data:1/x"}, "privileged"),
    ("navigate", {"url": "view-source:https://a.b"}, "privileged"),
    ("navigate", {"url": "chrome://settings"}, "privileged"),
    ("navigate", {"url": " file:///etc/passwd"}, "privileged"),
    ("javascript_tool", {"text": "1"}, "privileged"),
    ("read_network_requests", {}, "privileged"),
    ("file_upload", {"paths": ["/a"]}, "privileged"),
    ("switch_browser", {}, "privileged"),
    ("browser_batch", batch(SHOT, ("find", {})), "readonly"),
    ("browser_batch", batch(SHOT, CLICK), "mutation"),
    ("browser_batch", batch(CLICK, JS), "privileged"),
    ("browser_batch", batch(CLICK, (f"{C}javascript_tool", {})), "privileged"),
    ("browser_batch", batch(("brand_new", {})), "privileged"),
    ("browser_batch", batch(("browser_batch", batch(JS))), "privileged"),
    ("browser_batch", {}, "privileged"),
    ("browser_batch", {"actions": "x"}, "privileged"),
    ("brand_new", {}, None),
]


@pytest.mark.parametrize(("tool", "tool_input", "tier"), CALLS)
def test_tiers(tool, tool_input, tier):
    assert classify_claude_in_chrome_call(C + tool, tool_input) == tier


def test_other_servers_have_no_tier():
    assert classify_claude_in_chrome_call("mcp__other__find", {}) is None
    assert classify_claude_in_chrome_call("Bash", {"command": "x"}) is None


EXPECTED = {
    "default": ("allow", "require_approval", "require_approval"),
    "autonomous": ("allow", "require_approval", "require_approval"),
    "permissive": ("allow", "allow", "require_approval"),
    "strict": ("require_approval", "require_approval", "require_approval"),
}


@pytest.mark.parametrize("name", EXPECTED)
def test_policies_apply_tiers_only_when_enabled(name):
    policy = PolicyEngine([POLICIES / f"{name}.yaml"])
    calls = [
        (C + "read_page", {}),
        (C + "computer", {"action": "left_click"}),
        (C + "javascript_tool", {}),
    ]
    assert all(policy.classify(*c).category == "unmatched" for c in calls)
    for _ in range(2):
        policy.set_claude_in_chrome(True)
    got = tuple(policy.evaluate(policy.classify(*c)).value for c in calls)
    assert got == EXPECTED[name]
    assert policy.classify(C + "brand_new", {}).category == "unmatched"
    names = [r.name for r in policy.rules]
    assert len(names) == len(set(names))
    policy.set_claude_in_chrome(False)
    assert all(policy.classify(*c).category == "unmatched" for c in calls)


def test_toggling_restores_rule_order():
    policy = PolicyEngine([POLICIES / "default.yaml", POLICIES / "dev-tools.yaml"])
    policy.set_claude_in_chrome(True)
    first = [r.name for r in policy.rules]
    policy.set_claude_in_chrome(False)
    policy.set_claude_in_chrome(True)
    assert [r.name for r in policy.rules] == first
    i = first.index("claude-in-chrome-readonly")
    assert first[i + 1] == "codebase-memory-readonly"


def test_native_rules_name_real_tools():
    policy = PolicyEngine([POLICIES / "default.yaml"])
    policy.set_claude_in_chrome(True)
    allow = native_allow_rules(policy.rules, CLAUDE_IN_CHROME_AUTO_APPROVE)
    ask, names = native_ask_rules(policy.rules)
    assert not any(e.startswith("claude-in-chrome:") for e in [*allow, *ask])
    assert C + "read_page" in allow
    for tool in ("browser_batch", "javascript_tool", "navigate"):
        assert C + tool not in allow
    assert not any(e.startswith(C) for e in ask)
    assert not any(n.startswith("claude-in-chrome") for n in names)
    granted = native_allow_rules(policy.rules, {f"{C}navigate file:"})
    assert not any(" file:" in e for e in granted)


def test_native_allow_never_covers_a_tool_that_changes_tier():
    policy = PolicyEngine([POLICIES / "permissive.yaml"])
    policy.set_claude_in_chrome(True)
    allow = native_allow_rules(policy.rules, ())
    assert C + "tabs_create_mcp" in allow
    assert C + "navigate" not in allow
    assert C + "browser_batch" not in allow


def test_approval_keys():
    assert claude_in_chrome_approval_keys(C + "find", {}) == [C + "find"]
    assert claude_in_chrome_approval_keys(
        C + "browser_batch", batch(SHOT, ("find", {}), CLICK, JS)
    ) == [C + "javascript_tool", C + "computer"]
    assert claude_in_chrome_approval_keys(C + "browser_batch", batch(("find", {}))) == [
        C + "find"
    ]
    assert claude_in_chrome_approval_keys(C + "browser_batch", {}) == [
        C + "browser_batch"
    ]
    assert claude_in_chrome_approval_keys(C + "navigate", {"url": "file:///x"}) == [
        C + "navigate file:"
    ]


def test_approve_all_covers_browsing_but_not_privileged():
    assert approve_all_group(C + "navigate") == CLAUDE_IN_CHROME_BROWSING_SCOPE
    assert approve_all_grant(C + "navigate") == CLAUDE_IN_CHROME_AUTO_APPROVE
    js = C + "javascript_tool"
    assert approve_all_group(js) == ""
    assert approve_all_grant(js) == frozenset({js})
    assert js not in CLAUDE_IN_CHROME_AUTO_APPROVE


@pytest.fixture
def make_gate(tmp_path):
    def make(**kwargs):
        approvals = AsyncMock()
        approvals.request_approval.return_value = ApprovalResult(approved=False)
        policy = PolicyEngine([POLICIES / "default.yaml"])
        gate = ToolGatekeeper(
            SandboxEnforcer([tmp_path]),
            AuditLogger(tmp_path / "audit.jsonl"),
            EventBus(),
            policy_engine=policy,
            approval_coordinator=approvals,
            **kwargs,
        )
        return gate, approvals

    return make


async def test_auto_approve_covers_browsing_and_asks_for_javascript(make_gate):
    gate, approvals = make_gate(browser_auto_approve=True, claude_in_chrome=True)
    ok = await gate.check(C + "browser_batch", batch(SHOT, CLICK), "s", "c")
    assert isinstance(ok, PermissionAllow)
    approvals.request_approval.assert_not_called()
    await gate.check(C + "browser_batch", batch(CLICK, JS), "s", "c")
    assert approvals.request_approval.call_args.kwargs["tool_name"] == (
        C + "javascript_tool"
    )


async def test_browsing_asks_without_auto_approve(make_gate):
    gate, approvals = make_gate(browser_auto_approve=False, claude_in_chrome=True)
    await gate.check(C + "navigate", {"url": "https://a.b"}, "s", "c")
    approvals.request_approval.assert_called_once()


async def test_no_standing_grant_under_other_backends(make_gate):
    gate, _ = make_gate(browser_auto_approve=True)
    assert not CLAUDE_IN_CHROME_AUTO_APPROVE & gate.get_auto_approve_status("c")[1]
    gate.set_claude_in_chrome(True)
    assert gate.get_auto_approve_status("c")[1] >= CLAUDE_IN_CHROME_AUTO_APPROVE
    gate.set_claude_in_chrome(False)
    assert not CLAUDE_IN_CHROME_AUTO_APPROVE & gate.get_auto_approve_status("c")[1]


async def test_a_browsing_grant_does_not_reach_other_servers(make_gate):
    gate, approvals = make_gate(browser_auto_approve=True, claude_in_chrome=True)
    await gate.check("mcp__other__navigate", {}, "s", "c")
    approvals.request_approval.assert_called_once()


OPEN = {"command": "cd /x && agent-browser open https://a.b"}


@pytest.mark.parametrize("method", ["check", "check_auto_gated"])
@pytest.mark.parametrize("policies", [True, False])
async def test_agent_browser_refused_while_chrome_is_connected(
    make_gate, monkeypatch, method, policies
):
    gate, _ = make_gate(browser_auto_approve=True, claude_in_chrome=True)
    call = getattr(gate, method)
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: True)
    denied = await call(
        "Bash", OPEN, "s", "c", policies=policies, claude_in_chrome=True
    )
    assert isinstance(denied, PermissionDeny)
    assert "mcp__claude-in-chrome__" in denied.message
    allowed = await call("Bash", OPEN, "s", "c", policies=policies)
    assert not isinstance(allowed, PermissionDeny)
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: False)
    later = await call("Bash", OPEN, "s", "c", policies=policies, claude_in_chrome=True)
    assert not isinstance(later, PermissionDeny)


async def test_other_commands_never_probe_chrome(make_gate, monkeypatch):
    def probe():
        raise AssertionError("probed")

    gate, _ = make_gate(claude_in_chrome=True)
    monkeypatch.setattr(cic, "claude_in_chrome_connected", probe)
    for command in ("ls", "agent-browser close", "grep agent-browser x"):
        result = await gate.check_auto_gated(
            "Bash", {"command": command}, "s", "c", claude_in_chrome=True
        )
        assert result is None or result


async def test_redirect_is_audited(make_gate, monkeypatch, tmp_path):
    gate, _ = make_gate(claude_in_chrome=True)
    monkeypatch.setattr(cic, "claude_in_chrome_connected", lambda: True)
    await gate.check("Bash", OPEN, "s", "c", claude_in_chrome=True)
    assert (
        f'"decision": "{PolicyDecision.DENY.value}"'
        in (tmp_path / "audit.jsonl").read_text()
    )


@pytest.mark.parametrize(
    "command",
    [
        "agent-browser open x",
        "agent-browser --session s click @e1",
        "for u in a b; do agent-browser tab new $u; done",
        "npx -y agent-browser open x",
        "bash -c 'agent-browser open x'",
        "X=1 /opt/homebrew/bin/agent-browser open x",
        "~/.claude/skills/agent-browser/templates/search-batch.sh q",
        "cat u | xargs -n1 agent-browser open",
        "x=$(agent-browser get url)",
    ],
)
def test_drives_agent_browser(command):
    assert drives_agent_browser(command)


@pytest.mark.parametrize(
    "command",
    [
        "",
        "agent-browser",
        "agent-browser close --all",
        "agent-browser --version",
        "agent-browser open --help",
        "pkill -f agent-browser",
        "echo agent-browser open x",
        "npm i agent-browser",
    ],
)
def test_does_not_drive_agent_browser(command):
    assert not drives_agent_browser(command)


async def test_auto_mode_decides_chrome_calls_in_the_hook(make_gate):
    gate, approvals = make_gate(browser_auto_approve=True, claude_in_chrome=True)
    _, names = native_ask_rules(gate._policy_engine.rules)
    for tool, tool_input in (SHOT, CLICK, ("find", {})):
        result = await gate.check_auto_gated(
            C + tool, tool_input, "s", "c", native_ask_rules=names
        )
        assert isinstance(result, PermissionAllow)
    approvals.request_approval.assert_not_called()
    name, tool_input = JS
    result = await gate.check_auto_gated(
        C + name, tool_input, "s", "c", native_ask_rules=names
    )
    assert isinstance(result, PermissionDeny)
    approvals.request_approval.assert_called_once()


async def test_auto_mode_leaves_chrome_calls_to_claude_under_other_backends(make_gate):
    gate, approvals = make_gate(browser_auto_approve=True)
    for tool, tool_input in (SHOT, CLICK, JS):
        assert await gate.check_auto_gated(C + tool, tool_input, "s", "c") is None
    approvals.request_approval.assert_not_called()
