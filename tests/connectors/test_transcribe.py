import sys
import types

import pytest

from leashd.connectors import transcribe as transcribe_module
from leashd.connectors.transcribe import (
    MlxWhisperTranscriber,
    TranscriptionError,
    build_transcriber,
    transcribe,
)


async def test_stdout_is_the_transcript_and_path_is_appended():
    assert await transcribe("cat", b"  hello there \n", ".ogg", 5) == "hello there"


async def test_path_placeholder_names_an_audio_file_with_the_suffix():
    text = await transcribe("sh -c 'basename \"$1\"' sh {path}", b"x", ".m4a", 5)
    assert text == "voice.m4a"


async def test_text_files_written_into_dir_are_the_transcript():
    command = "sh -c 'echo heard you > \"$1/voice.txt\"' sh {dir}"
    assert await transcribe(command, b"x", ".ogg", 5) == "heard you"


async def test_nonzero_exit_reports_stderr():
    with pytest.raises(TranscriptionError, match="exit 3: model missing"):
        await transcribe(
            "sh -c 'echo model missing >&2; exit 3' sh {path}", b"x", ".ogg", 5
        )


async def test_timeout_kills_the_command():
    with pytest.raises(TranscriptionError, match="timed out"):
        await transcribe("sh -c 'sleep 5' sh {path}", b"x", ".ogg", 0.2)


async def test_missing_program_is_a_transcription_error():
    with pytest.raises(TranscriptionError, match="could not start"):
        await transcribe("leashd-no-such-transcriber {path}", b"x", ".ogg", 5)


async def test_empty_command_is_rejected():
    with pytest.raises(TranscriptionError, match="empty"):
        await transcribe("   ", b"x", ".ogg", 5)


def _fake_mlx_whisper(monkeypatch, result=None, calls=None):
    def fake_transcribe(waveform, **kwargs):
        if calls is not None:
            calls.append((waveform, kwargs))
        if isinstance(result, Exception):
            raise result
        return result or {"text": " deploy the branch ", "language": "en"}

    monkeypatch.setitem(
        sys.modules, "mlx_whisper", types.SimpleNamespace(transcribe=fake_transcribe)
    )


def _fake_decoder(monkeypatch, pcm=b"\x00\x40" * 8):
    async def fake_run(argv, timeout_seconds):
        return pcm

    monkeypatch.setattr(transcribe_module, "find_ffmpeg", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(transcribe_module, "_run", fake_run)


async def test_mlx_whisper_transcribes_decoded_pcm_with_the_configured_model(
    monkeypatch,
):
    pytest.importorskip("numpy")
    calls = []
    _fake_mlx_whisper(monkeypatch, calls=calls)
    _fake_decoder(monkeypatch)
    transcriber = MlxWhisperTranscriber("mlx-community/whisper-tiny", 5)

    assert await transcriber(b"OggS", ".oga") == "deploy the branch"

    waveform, kwargs = calls[0]
    assert waveform.dtype.name == "float32"
    assert waveform[0] == 0.5
    assert kwargs["path_or_hf_repo"] == "mlx-community/whisper-tiny"
    assert kwargs["condition_on_previous_text"] is False


async def test_mlx_whisper_silence_is_empty_without_running_the_model(monkeypatch):
    calls = []
    _fake_mlx_whisper(monkeypatch, calls=calls)
    _fake_decoder(monkeypatch, pcm=b"")

    assert await MlxWhisperTranscriber("m", 5)(b"x", ".oga") == ""
    assert calls == []


async def test_mlx_whisper_failure_is_a_transcription_error(monkeypatch):
    pytest.importorskip("numpy")
    _fake_mlx_whisper(monkeypatch, result=RuntimeError("weights missing"))
    _fake_decoder(monkeypatch)

    with pytest.raises(TranscriptionError, match="weights missing"):
        await MlxWhisperTranscriber("m", 5)(b"x", ".oga")


async def test_mlx_whisper_without_ffmpeg_says_so(monkeypatch):
    monkeypatch.setattr(transcribe_module, "find_ffmpeg", lambda: None)

    with pytest.raises(TranscriptionError, match="ffmpeg not found"):
        await MlxWhisperTranscriber("m", 5)(b"x", ".oga")


async def test_command_wins_over_the_built_in_model(monkeypatch):
    monkeypatch.setattr(transcribe_module, "mlx_whisper_available", lambda: True)

    transcriber = build_transcriber("cat", "mlx-community/whisper-tiny", 5)

    assert not isinstance(transcriber, MlxWhisperTranscriber)
    assert await transcriber(b"spoken words", ".ogg") == "spoken words"


def test_built_in_model_is_used_when_mlx_whisper_is_installed(monkeypatch):
    monkeypatch.setattr(transcribe_module, "mlx_whisper_available", lambda: True)

    assert isinstance(build_transcriber(None, "m", 5), MlxWhisperTranscriber)


def test_no_transcriber_without_a_command_or_mlx_whisper(monkeypatch):
    monkeypatch.setattr(transcribe_module, "mlx_whisper_available", lambda: False)

    assert build_transcriber(None, "m", 5) is None
    assert build_transcriber(None, None, 5) is None
