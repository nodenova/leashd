"""Turn a voice note into text, with a local command or built-in mlx-whisper."""

import asyncio
import importlib.util
import shlex
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger()

_STDERR_TAIL_CHARS = 300
_SAMPLE_RATE = 16000
_FFMPEG_FALLBACK_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")

Transcriber = Callable[[bytes, str], Awaitable[str]]


class TranscriptionError(Exception):
    pass


def _argv(command: str, audio_path: Path, out_dir: Path) -> list[str]:
    tokens = shlex.split(command)
    if not tokens:
        raise TranscriptionError("transcribe command is empty")
    names_input = any("{path}" in token for token in tokens)
    argv = [
        token.replace("{path}", str(audio_path)).replace("{dir}", str(out_dir))
        for token in tokens
    ]
    return argv if names_input else [*argv, str(audio_path)]


def _written_transcript(out_dir: Path) -> str:
    texts = sorted(out_dir.glob("*.txt"))
    return "\n".join(path.read_text(errors="replace").strip() for path in texts)


async def _run(argv: list[str], timeout_seconds: float) -> bytes:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise TranscriptionError(f"could not start {argv[0]}: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_seconds
        )
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise TranscriptionError(f"timed out after {timeout_seconds:.0f}s") from exc
    if proc.returncode != 0:
        tail = stderr.decode(errors="replace").strip()[-_STDERR_TAIL_CHARS:]
        raise TranscriptionError(f"exit {proc.returncode}: {tail}")
    return stdout


async def transcribe(
    command: str, audio: bytes, suffix: str, timeout_seconds: float
) -> str:
    """Run ``command`` on the audio and return what it heard.

    ``{path}`` in the command is the audio file (appended when absent) and
    ``{dir}`` an empty directory the tool may write into. The transcript is
    the command's stdout or, when that is empty, the ``.txt`` files it wrote
    into ``{dir}``.
    """
    with tempfile.TemporaryDirectory(prefix="leashd-voice-") as tmp:
        root = Path(tmp)
        out_dir = root / "out"
        out_dir.mkdir()
        audio_path = root / f"voice{suffix}"
        audio_path.write_bytes(audio)
        argv = _argv(command, audio_path, out_dir)
        stdout = await _run(argv, timeout_seconds)
        text = stdout.decode(errors="replace").strip() or _written_transcript(out_dir)
        logger.info(
            "voice_transcribed",
            program=Path(argv[0]).name,
            audio_bytes=len(audio),
            text_length=len(text),
        )
        return text.strip()


def find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for directory in _FFMPEG_FALLBACK_DIRS:
        candidate = Path(directory) / "ffmpeg"
        if candidate.is_file():
            return str(candidate)
    return None


def mlx_whisper_available() -> bool:
    return importlib.util.find_spec("mlx_whisper") is not None


class MlxWhisperTranscriber:
    """Whisper on Apple Silicon, in-process, so the model stays loaded.

    Calls run one at a time on a dedicated thread: mlx-whisper keeps a single
    cached model, and a call that outlives its timeout still finishes before
    the next one starts.
    """

    def __init__(self, model: str, timeout_seconds: float) -> None:
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="leashd-whisper"
        )

    async def __call__(self, audio: bytes, suffix: str) -> str:
        ffmpeg = find_ffmpeg()
        if ffmpeg is None:
            raise TranscriptionError("ffmpeg not found; install it to decode audio")
        with tempfile.TemporaryDirectory(prefix="leashd-voice-") as tmp:
            audio_path = Path(tmp) / f"voice{suffix}"
            audio_path.write_bytes(audio)
            pcm = await _run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-i",
                    str(audio_path),
                    "-f",
                    "s16le",
                    "-ac",
                    "1",
                    "-ar",
                    str(_SAMPLE_RATE),
                    "-",
                ],
                self._timeout_seconds,
            )
        loop = asyncio.get_running_loop()
        try:
            result = await asyncio.wait_for(
                loop.run_in_executor(self._executor, self._transcribe_pcm, pcm),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise TranscriptionError(
                f"timed out after {self._timeout_seconds:.0f}s"
            ) from exc
        except Exception as exc:
            raise TranscriptionError(f"mlx-whisper failed: {exc}") from exc
        text = str(result.get("text") or "").strip()
        logger.info(
            "voice_transcribed",
            program="mlx-whisper",
            model=self._model,
            language=result.get("language"),
            audio_bytes=len(audio),
            text_length=len(text),
        )
        return text

    def _transcribe_pcm(self, pcm: bytes) -> dict[str, Any]:
        if not pcm:
            return {"text": ""}
        import mlx_whisper
        import numpy as np

        waveform = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
        result: dict[str, Any] = mlx_whisper.transcribe(
            waveform,
            path_or_hf_repo=self._model,
            condition_on_previous_text=False,
        )
        return result


def build_transcriber(
    command: str | None, model: str | None, timeout_seconds: float
) -> Transcriber | None:
    if command:

        async def run_command(audio: bytes, suffix: str) -> str:
            return await transcribe(command, audio, suffix, timeout_seconds)

        return run_command
    if model and mlx_whisper_available():
        return MlxWhisperTranscriber(model, timeout_seconds)
    return None
