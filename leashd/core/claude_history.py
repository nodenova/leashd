"""Claude Code's saved conversations for a directory, as its ``/resume`` lists them."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from leashd.core.safety.sandbox import _claude_home, _claude_project_key

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_REF = re.compile(r"[0-9a-f][0-9a-f-]{7,35}")
_TAIL_BYTES = 256 * 1024
_HEAD_LINES = 200
_TITLE_FIELDS = {
    "custom-title": "customTitle",
    "ai-title": "aiTitle",
    "summary": "summary",
}
_TITLE_RANK = ("custom-title", "ai-title", "summary", "prompt", "last-prompt")
_TITLE_CHARS = 80


@dataclass(frozen=True)
class ClaudeConversation:
    uuid: str
    title: str
    modified: datetime


def claude_conversations_dir(cwd: str) -> Path:
    return _claude_home() / "projects" / _claude_project_key(cwd)


def list_conversations(
    cwd: str, *, limit: int = 10, exclude: frozenset[str] = frozenset()
) -> list[ClaudeConversation]:
    found: list[ClaudeConversation] = []
    for path in _transcripts(claude_conversations_dir(cwd)):
        if path.stem in exclude:
            continue
        conversation = _read_conversation(path)
        if conversation is None:
            continue
        found.append(conversation)
        if len(found) >= limit:
            break
    return found


def find_conversation(cwd: str, ref: str) -> ClaudeConversation | None:
    ref = ref.strip().lower()
    if not _REF.fullmatch(ref):
        return None
    matches = [
        path
        for path in _transcripts(claude_conversations_dir(cwd))
        if path.stem.startswith(ref)
    ]
    if len(matches) != 1:
        return None
    return _read_conversation(matches[0])


def looks_like_conversation_ref(text: str) -> bool:
    return bool(_REF.fullmatch(text.strip().lower())) and " " not in text.strip()


def _transcripts(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    paths = [p for p in directory.glob("*.jsonl") if _UUID.fullmatch(p.stem)]
    return sorted(paths, key=_mtime, reverse=True)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_conversation(path: Path) -> ClaudeConversation | None:
    try:
        titles = _titles(_head_lines(path))
        titles.update(_titles(_tail_lines(path)))
    except OSError:
        return None
    if "prompt" not in titles and "last-prompt" not in titles:
        return None
    title = next(titles[kind] for kind in _TITLE_RANK if kind in titles)
    return ClaudeConversation(
        uuid=path.stem,
        title=_shorten(title),
        modified=datetime.fromtimestamp(_mtime(path), tz=timezone.utc),
    )


def _head_lines(path: Path) -> list[str]:
    lines: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            lines.append(line)
            if len(lines) >= _HEAD_LINES:
                break
    return lines


def _tail_lines(path: Path) -> list[str]:
    with path.open("rb") as handle:
        size = handle.seek(0, 2)
        start = max(0, size - _TAIL_BYTES)
        handle.seek(start)
        data = handle.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if start else lines


def _titles(lines: list[str]) -> dict[str, str]:
    titles: dict[str, str] = {}
    for line in lines:
        record = _parse(line)
        if record is None:
            continue
        kind = record.get("type")
        if kind in _TITLE_FIELDS:
            value = record.get(_TITLE_FIELDS[kind])
            if isinstance(value, str) and value.strip():
                titles[kind] = value
        elif kind == "last-prompt":
            value = record.get("lastPrompt")
            if isinstance(value, str) and value.strip():
                titles["last-prompt"] = value
        elif kind == "user" and "prompt" not in titles:
            prompt = _user_prompt(record)
            if prompt:
                titles["prompt"] = prompt
    return titles


def _parse(line: str) -> dict[str, Any] | None:
    if '"type"' not in line:
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _user_prompt(record: dict[str, Any]) -> str | None:
    if record.get("isMeta") or record.get("isSidechain"):
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, list):
        texts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        content = " ".join(texts)
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text or text.startswith("<"):
        return None
    return text


def _shorten(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= _TITLE_CHARS:
        return flat
    return flat[: _TITLE_CHARS - 1].rstrip() + "…"
