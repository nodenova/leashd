"""Claude lists its running subagents under the footer, and leashd has to keep
finding the footer above them.

The screens are claude 2.1.357 captures, anonymised. A background shell costs
the footer its ``(shift+tab to cycle)`` hint, which leaves the mode line as the
only sign of a composer, and every listed subagent pushes that line one row
further from the bottom of the pane. Read as the last three rows, the footer
was lost from the second subagent on: the pane was idle, ``await_ready`` ran
out its 45 seconds, and the message was dropped as "Claude's terminal never
reached the prompt".
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leashd.agents.runtimes.tmux_session import (
    TmuxClaudeSession,
    TmuxSessionManager,
    _composer_footer_rows,
    reset_tmux_session_manager,
)
from leashd.core.config import LeashdConfig

RULE = "─" * 160
MODE_LINE = "  ⏵⏵ auto mode on · 5 background tasks · ↓ to manage"
BUSY_MODE_LINE = (
    "  ⏵⏵ auto mode on · 5 background tasks · esc to interrupt · ↓ to manage"
)
MODEL_NOTICE = "  ⚠ switched to Opus 5.5 after a flagged message · /model"

SIDE_PANEL_WITHOUT_DIVIDER = (
    "                     " + "─" * 70 + "\n"
    "⏺ Four agents are now working, each in its own tab:                 15\n"
    "                                                                    16  Tests "
    "need no `.env`: `test/helpers.js` builds a\n"
    "  1. Software companies: how the best ones open their pages.            config "
    "with a temporary database per test.\n"
    "  2. Craft: design galleries and motion studios.                    18 -With "
    "`npm run dev` the page is at http://localhost:3000.\n"
    "                                                                       -Express "
    "serves only that page in development.\n"
    "  When they're done, I'll compare the ideas and build prototypes.   18 +With "
    "`npm run dev` the page is at http://localhost:3000.\n"
    "\n"
    "✻ Waiting for 4 background agents to finish                            +In "
    "development Express serves only that page.\n"
)

SIDE_PANEL_WITH_DIVIDER = (
    "  What the code can't tell me:                                      │counts.\n"
    "                                                                    │\n"
    "  1. The pilot. Where does it run: on their hardware, or on a box   │"
    + "─"
    * 70
    + "\n"
    "     we bring?                                                      │results-1"
    ".json (untracked)\n"
    "  2. The licence. Is it sold per server or per user?                │"
    + "─"
    * 70
    + "\n"
    "                                                                    │New file "
    "not yet staged.\n"
    "✻ Waiting for 2 background agents to finish                         │Run `git "
    "add :/results-1.json` to see line counts.\n"
    "                                                                    │\n"
)


def _agent_rows(count: int) -> list[str]:
    return [
        f"  ◯ general-purpose  Browsing page {i}".ljust(130)
        + f"3m {50 + i}s · ↓ 9{i}.9k tokens"
        for i in range(count)
    ]


def _pane(
    agents: int,
    *,
    above: str = "⏺ DELEGATED\n",
    typed: str = "",
    mode_line: str = MODE_LINE,
    notices: tuple[str, ...] = (),
) -> str:
    listed = ["", "  ⏺ main", *_agent_rows(agents)] if agents else []
    return above + "\n".join(
        [RULE, f"❯\xa0{typed}", RULE, *notices, "", mode_line, *listed]
    )


WEBSITE_PANE = _pane(
    4, above=SIDE_PANEL_WITHOUT_DIVIDER, typed="show me the prototypes first"
)
LEADLINE_PANE = _pane(
    2,
    above=SIDE_PANEL_WITH_DIVIDER,
    typed="run it on their hardware",
    notices=(MODEL_NOTICE,),
)
PRODUCTION_PANES = {"website": WEBSITE_PANE, "leadline": LEADLINE_PANE}

PERMISSION_DIALOG = (
    f"{RULE}\n"
    " Bash command\n"
    "   rm -rf build\n"
    " Do you want to proceed?\n"
    " ❯ 1. Yes\n"
    "   2. No\n"
    " Esc to cancel · Tab to amend · ctrl+x ctrl+k twice to stop background agents"
)
MODEL_PICKER = (
    f"{RULE}\n"
    "  Select model\n"
    "  ❯ 1. Opus\n"
    "    2. Sonnet\n"
    "  enter to confirm · esc to cancel"
)


@pytest.fixture(autouse=True)
def _reset_singleton():
    reset_tmux_session_manager()
    yield
    reset_tmux_session_manager()


@pytest.fixture
def cs(tmp_path):
    tsm = TmuxSessionManager(
        LeashdConfig(
            approved_directories=[tmp_path],
            agent_runtime="tmux",
            tmux_socket_dir=tmp_path / "tmux",
            audit_log_path=tmp_path / "audit.jsonl",
        )
    )
    session = TmuxClaudeSession(
        session_id="sess1",
        chat_id="web:c1",
        user_id="u1",
        working_directory="/work",
        mode="auto",
        task_run_id=None,
        plan_origin=None,
        tmux_name="leashd_sess1",
        settings_path=tmp_path / "sess1.settings.json",
    )
    tsm._sessions["sess1"] = session
    return session


@pytest.fixture
def no_real_sleep(monkeypatch):
    async def _instant(_):
        return None

    import leashd.agents.runtimes.tmux_session as ts

    monkeypatch.setattr(ts.asyncio, "sleep", _instant)


class _StillPane:
    def __init__(self, screen: str) -> None:
        self._screen = screen
        self.sent: list[str] = []

    def cmd(self, *_args):
        return SimpleNamespace(stdout=self._screen.split("\n"))

    def send_keys(self, keys, enter=False, literal=True):
        self.sent.append(keys)


@pytest.mark.parametrize("agents", range(9))
def test_the_composer_is_found_above_any_number_of_agents(cs, agents):
    screen = _pane(agents)
    assert cs.composer_footer_present(screen) is True
    assert cs.is_idle_at_composer(screen) is True
    assert cs.response_running(screen) is False


@pytest.mark.parametrize("name", sorted(PRODUCTION_PANES))
async def test_the_panes_that_dropped_a_message_are_ready(cs, no_real_sleep, name):
    """Read through ``capture()``, side panel and all, the way leashd saw them."""
    pane = _StillPane(PRODUCTION_PANES[name])
    cs.attach(object(), pane)
    assert await cs.await_ready(timeout=0.5) is True
    assert cs.is_idle_at_composer() is True
    assert pane.sent == []


@pytest.mark.parametrize("name", sorted(PRODUCTION_PANES))
async def test_nothing_is_escaped_before_typing_into_them(cs, no_real_sleep, name):
    """The check before every submit. An Escape here would land on the agent."""
    pane = _StillPane(PRODUCTION_PANES[name])
    cs.attach(object(), pane)
    assert await cs._dismiss_stray_dialog() is True
    assert pane.sent == []


@pytest.mark.parametrize("agents", [1, 2, 4])
def test_a_working_pane_with_agents_listed_is_not_idle(cs, agents):
    """The idle backstop ends a turn on this answer, so finding the footer must
    not make a pane that is still answering read as finished."""
    screen = _pane(agents, mode_line=BUSY_MODE_LINE)
    assert cs.composer_footer_present(screen) is True
    assert cs.is_idle_at_composer(screen) is False
    assert cs.response_running(screen) is True


@pytest.mark.parametrize("dialog", [PERMISSION_DIALOG, MODEL_PICKER])
@pytest.mark.parametrize("agents", [0, 2, 4])
async def test_a_dialog_under_a_quoted_composer_is_not_ready(
    cs, no_real_sleep, dialog, agents
):
    """A pane shown in the transcript carries a whole composer box. Typing into
    the dialog under it would answer the dialog."""
    screen = f"{_pane(agents)}\n{dialog}"
    assert cs.composer_footer_present(screen) is False
    assert cs._composer_accepts_input(screen) is False
    cs.attach(object(), _StillPane(screen))
    assert await cs.await_ready(timeout=0.05) is False


def test_a_multi_line_draft_keeps_its_footer(cs):
    screen = _pane(3, typed="first line\n  second line\n  third line")
    assert cs.composer_footer_present(screen) is True


def test_a_menu_in_place_of_the_footer_is_not_a_composer(cs):
    """Claude replaces the mode line with its command menu while a slash
    command is being typed."""
    screen = "\n".join(
        [RULE, "❯ /mo", RULE, "  /model   Set the model", "  /mobile  Show a QR code"]
    )
    assert cs.composer_footer_present(screen) is False


def test_the_footer_is_everything_below_the_box():
    rows = _composer_footer_rows(LEADLINE_PANE)
    assert rows[:3] == [MODEL_NOTICE, MODE_LINE, "  ⏺ main"]
    assert len(rows) == 5


def test_without_a_box_the_last_rows_stand_in():
    assert _composer_footer_rows("a\nb\n\nc\nd") == ["b", "c", "d"]
    assert _composer_footer_rows("") == []
    assert _composer_footer_rows(f"{RULE}\nonly a rule") == [RULE, "only a rule"]
