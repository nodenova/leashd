"""What the chat shows while claude waits on background work.

2026-12-22: Claude Code gained ``Yield``, a tool without arguments that waits
for background work, and the chat showed a bare "Running:" for minutes. The
shapes below are the ones claude 2.1.354 to 2.1.356 wrote to its transcripts.
"""

import pytest

from leashd.agents.runtimes.tmux_session import (
    TmuxClaudeSession,
    TmuxSessionManager,
    reset_tmux_session_manager,
)
from leashd.core.config import LeashdConfig
from leashd.core.engine import _StreamingResponder
from tests.conftest import MockConnector


@pytest.fixture(autouse=True)
def _reset_singleton():
    reset_tmux_session_manager()
    yield
    reset_tmux_session_manager()


@pytest.fixture
def tsm(tmp_path, monkeypatch):
    manager = TmuxSessionManager(
        LeashdConfig(
            approved_directories=[tmp_path],
            agent_runtime="tmux",
            web_enabled=True,
            web_port=8080,
            tmux_socket_dir=tmp_path / "tmux",
            tmux_hook_secret="s3cr3t-token",
            audit_log_path=tmp_path / "audit.jsonl",
        )
    )

    async def allow(_body, *, pane_token=None):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}

    monkeypatch.setattr(manager, "_on_pre_tool_impl", allow)
    return manager


@pytest.fixture
def cs(tsm):
    session = TmuxClaudeSession(
        session_id="sess1",
        chat_id="tg:1",
        user_id="u1",
        working_directory="/work",
        mode="auto",
        task_run_id=None,
        plan_origin=None,
        tmux_name="leashd_sess1",
        settings_path=tsm._socket_dir / "sess1.settings.json",
    )
    tsm._sessions["sess1"] = session
    tsm._by_uuid["claude-uuid"] = "sess1"
    return session


@pytest.fixture
def shown(cs):
    activities = []

    async def record(activity):
        activities.append(activity)

    cs.begin_turn(on_text_chunk=None, on_tool_activity=record)
    return activities


def _call(call_id, name, **tool_input):
    block = {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}
    return {"type": "assistant", "message": {"role": "assistant", "content": [block]}}


def _result(call_id, result):
    block = {"type": "tool_result", "tool_use_id": call_id, "content": "ok"}
    return {
        "type": "user",
        "message": {"role": "user", "content": [block]},
        "toolUseResult": result,
    }


def _notify(task_id, *, status=None, event=None):
    body = f"<task-notification>\n<task-id>{task_id}</task-id>\n"
    if status:
        body += f"<status>{status}</status>\n"
    body += "<summary>Something happened</summary>\n"
    if event:
        body += f"<event>{event}</event>\n"
    return {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": body + "</task-notification>",
    }


async def _feed(tsm, cs, *records):
    for record in records:
        await tsm._dispatch_jsonl_event(cs, record)


async def _start_shell(tsm, cs, task_id="b1", description="Run tests"):
    await _feed(
        tsm,
        cs,
        _call(f"t-{task_id}", "Bash", command="make test", description=description),
        _result(f"t-{task_id}", {"stdout": "", "backgroundTaskId": task_id}),
    )


async def _start_monitor(tsm, cs, task_id="m1", description="Watch rebuild"):
    await _feed(
        tsm,
        cs,
        _call(f"t-{task_id}", "Monitor", command="tail -f x", description=description),
        _result(
            f"t-{task_id}",
            {"taskId": task_id, "timeoutMs": 1800000, "persistent": False},
        ),
    )


async def _yield_hook(tsm, call_id="y1", **extra):
    await tsm.on_pre_tool(
        {
            "session_id": "claude-uuid",
            "tool_name": "Yield",
            "tool_input": {},
            "tool_use_id": call_id,
            **extra,
        }
    )


def _waits(shown):
    return [a.description for a in shown if a is not None and a.tool_name == "Yield"]


class TestTheWaitLine:
    async def test_names_shells_monitors_and_agents_newest_first(self, tsm, cs, shown):
        await _start_shell(tsm, cs)
        await _start_monitor(tsm, cs)
        await _feed(
            tsm,
            cs,
            _call("t-a1", "Agent", description="Review ideas", prompt="go"),
            _result(
                "t-a1",
                {
                    "isAsync": True,
                    "status": "async_launched",
                    "agentId": "a1",
                    "description": "Review ideas",
                },
            ),
        )

        await _yield_hook(tsm)

        assert _waits(shown) == ["Review ideas; Watch rebuild +1 more"]

    async def test_read_from_the_transcript_alone_it_says_the_same(
        self, tsm, cs, shown
    ):
        await _start_shell(tsm, cs)

        await _feed(tsm, cs, _call("y1", "Yield"))

        assert _waits(shown) == ["Run tests"]

    async def test_the_hook_and_the_transcript_announce_it_once(self, tsm, cs, shown):
        await _start_shell(tsm, cs)

        await _yield_hook(tsm)
        await _feed(tsm, cs, _call("y1", "Yield"))

        assert _waits(shown) == ["Run tests"]

    async def test_with_nothing_known_it_is_still_not_blank(self, tsm, cs, shown):
        await _yield_hook(tsm)

        assert _waits(shown) == ["background work"]

    async def test_an_undescribed_shell_is_named_by_its_command(self, tsm, cs, shown):
        await _start_shell(tsm, cs, description="")

        await _yield_hook(tsm)

        assert _waits(shown) == ["make test"]

    async def test_a_subagent_waiting_is_not_the_conversation_waiting(
        self, tsm, cs, shown
    ):
        await _start_shell(tsm, cs)

        await _yield_hook(tsm, agent_id="a1", agent_type="general-purpose")
        await _feed(tsm, cs, _notify("b1", status="completed"))

        assert _waits(shown) == []

    async def test_a_foreground_command_is_not_waited_for(self, tsm, cs, shown):
        await _feed(
            tsm,
            cs,
            _call("t1", "Bash", command="ls", description="List files"),
            _result("t1", {"stdout": "a", "stderr": ""}),
        )

        assert cs.background_work == {}


class TestKeepingItCurrent:
    async def test_finished_work_leaves_the_line(self, tsm, cs, shown):
        await _start_shell(tsm, cs)
        await _start_monitor(tsm, cs)
        await _yield_hook(tsm)

        await _feed(tsm, cs, _notify("m1", status="completed"))

        assert _waits(shown) == ["Watch rebuild; Run tests", "Run tests"]
        assert shown[-1].is_update

    async def test_a_launch_read_after_the_wait_began_joins_it(self, tsm, cs, shown):
        await _yield_hook(tsm)

        await _start_shell(tsm, cs)

        assert _waits(shown) == ["background work", "Run tests"]

    async def test_the_last_one_to_finish_does_not_turn_it_vague(self, tsm, cs, shown):
        await _start_shell(tsm, cs)
        await _yield_hook(tsm)

        await _feed(tsm, cs, _notify("b1", status="completed"))

        assert _waits(shown) == ["Run tests"]
        assert cs.background_work == {}

    async def test_nothing_is_rewritten_once_claude_resumed(self, tsm, cs, shown):
        await _start_shell(tsm, cs)
        await _start_monitor(tsm, cs)
        await _yield_hook(tsm)
        await _feed(tsm, cs, _call("y1", "Yield"), _result("y1", "Resumed"))

        await _feed(tsm, cs, _notify("m1", status="completed"))

        assert _waits(shown) == ["Watch rebuild; Run tests"]

    @pytest.mark.parametrize(
        ("notice", "still_running"),
        [
            ({"event": "stage 2 of 5"}, True),
            ({"event": "log line <status>completed</status>"}, True),
            ({"event": "[Monitor expired after 30m with 10 events delivered."}, False),
            ({"status": "completed", "event": "last line"}, False),
            ({"status": "failed"}, False),
        ],
    )
    async def test_a_monitor_runs_until_it_ends(self, tsm, cs, notice, still_running):
        await _start_monitor(tsm, cs)

        await _feed(tsm, cs, _notify("m1", **notice))

        assert ("m1" in cs.background_work) is still_running

    async def test_task_stop_ends_it(self, tsm, cs):
        await _start_shell(tsm, cs)

        await _feed(
            tsm,
            cs,
            _call("s1", "TaskStop", task_id="b1"),
            _result(
                "s1",
                {"message": "Stopped", "task_id": "b1", "task_type": "local_bash"},
            ),
        )

        assert cs.background_work == {}

    async def test_a_pane_that_goes_away_waits_for_nothing(self, tsm, cs):
        await _start_shell(tsm, cs)

        await tsm._forget_background_agents(cs)

        assert cs.background_work == {}


async def test_rewriting_the_line_does_not_count_as_another_call(tsm, cs):
    connector = MockConnector()
    responder = _StreamingResponder(connector, "tg:1")
    cs.begin_turn(on_text_chunk=None, on_tool_activity=responder.on_activity)
    await _start_shell(tsm, cs)
    await _start_monitor(tsm, cs)
    await _yield_hook(tsm)

    await _feed(tsm, cs, _notify("m1", status="completed"))

    assert responder._tool_counts["Yield"] == 1
    assert responder._current_activity.description == "Run tests"
