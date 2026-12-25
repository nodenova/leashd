import json
import os

import pytest

from leashd.core.claude_history import (
    claude_conversations_dir,
    find_conversation,
    list_conversations,
    looks_like_conversation_ref,
)

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
EMPTY = "33333333-3333-4333-8333-333333333333"


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    project = tmp_path / "proj"
    project.mkdir()
    return str(project)


def _write(cwd, uuid, records, mtime):
    directory = claude_conversations_dir(cwd)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    os.utime(path, (mtime, mtime))
    return path


def _prompt(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def test_lists_newest_first_with_best_title(project):
    _write(project, FIRST, [_prompt("fix the login bug")], 1000)
    _write(
        project,
        SECOND,
        [
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            _prompt("<command-name>/model</command-name>"),
            _prompt("add a resume picker"),
            {"type": "ai-title", "aiTitle": "Resume picker"},
            {"type": "custom-title", "customTitle": "My picker work"},
        ],
        2000,
    )
    _write(project, EMPTY, [{"type": "mode", "mode": "normal"}], 3000)

    conversations = list_conversations(project)

    assert [c.uuid for c in conversations] == [SECOND, FIRST]
    assert conversations[0].title == "My picker work"
    assert conversations[1].title == "fix the login bug"


def test_list_honours_exclude_and_limit(project):
    _write(project, FIRST, [_prompt("one")], 1000)
    _write(project, SECOND, [_prompt("two")], 2000)

    assert [
        c.uuid for c in list_conversations(project, exclude=frozenset({SECOND}))
    ] == [FIRST]
    assert len(list_conversations(project, limit=1)) == 1


def test_missing_directory_lists_nothing(project):
    assert list_conversations(project) == []


def test_find_by_prefix_requires_a_unique_match(project):
    _write(project, FIRST, [_prompt("one")], 1000)
    _write(project, SECOND, [_prompt("two")], 2000)

    found = find_conversation(project, "22222222")

    assert found is not None
    assert found.uuid == SECOND
    assert find_conversation(project, "33333333") is None
    assert find_conversation(project, "../etc") is None


def test_long_titles_are_shortened(project):
    _write(project, FIRST, [_prompt("word " * 60)], 1000)

    (conversation,) = list_conversations(project)

    assert len(conversation.title) <= 80
    assert conversation.title.endswith("…")


def test_ref_detection():
    assert looks_like_conversation_ref(FIRST)
    assert looks_like_conversation_ref("deadbeef")
    assert not looks_like_conversation_ref("carry on")
    assert not looks_like_conversation_ref("abc")
