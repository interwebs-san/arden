"""Local voice — faster-whisper STT + Piper TTS (v1.2).

Both engines are OPTIONAL. The server must boot, pass all tests, and
serve chat/approvals normally when either is missing: the endpoints
then answer with a clean ``voice_unavailable`` error and the UI
disables the mic. Nothing here is imported at module load — the
imports happen lazily inside the loader functions, so merely
importing this module never fails on a machine without the packages.

Everything stays on this machine: faster-whisper transcribes the
uploaded audio locally (PyAV decodes the browser's webm/opus or ogg
container), Piper synthesizes the reply locally. No audio, text, or
metadata is sent anywhere. The Whisper/Piper model files are loaded
from the local disk only (Talkernal already has both on the laptop);
no model is ever downloaded by this code — if the configured model
file is absent, TTS reports unavailable instead of fetching one.
Arden is a Russian woman with a very thick accent, so when several
Piper voices are installed the picker prefers ru_RU-irina-medium —
a Russian voice reading English gives the thick accent (English
pronunciation will be imperfect; the model was trained on Russian
phonemes) — then any Russian female voice, then a feminine English
voice, then whatever is available. Set ARDEN_TTS_VOICE to name a
different preferred voice, or ARDEN_PIPER_MODEL to pin a specific
voice file outright.

Injectable backends: ``VoiceService(stt_fn=..., tts_fn=...)`` lets
tests stub STT/TTS without the real packages installed. A stub that
returns a string (STT) or ``(wav_bytes, sample_rate)`` (TTS) stands
in for the real engine exactly.
"""

from __future__ import annotations

import glob
import io
import os
import tempfile
import wave
from pathlib import Path

MAX_VOICE_BYTES = 10 * 1024 * 1024  # 10 MB upload cap
TTS_MAX_CHARS = 500  # speak at most this much of a reply


class VoiceUnavailableError(Exception):
    """The requested voice engine is not installed/configured."""


class VoiceError(Exception):
    """The audio could not be decoded/transcribed/synthesized."""


def _sniff_suffix(data: bytes) -> str:
    """Pick a filename suffix from the container's magic bytes so
    PyAV can sniff the format. Falls back to .webm (what Chrome and
    Firefox MediaRecorder produce)."""
    if data[:4] == b"\x1a\x45\xdf\xa3":  # EBML: webm / mkv
        return ".webm"
    if data[:4] == b"OggS":
        return ".ogg"
    if len(data) > 11 and data[4:8] == b"ftyp":  # mp4 / m4a (Safari)
        return ".mp4"
    if data[:4] == b"RIFF":  # wav
        return ".wav"
    return ".webm"


def _trim_for_speech(text: str, limit: int = TTS_MAX_CHARS) -> str:
    """Trim a reply to something speakable: cut at the last sentence
    boundary inside the limit when one exists, else a hard cut."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    for sep in (". ", "! ", "? ", "\n"):
        idx = head.rfind(sep)
        if idx > limit // 2:
            return head[: idx + 1].strip()
    return head.strip()


_FEMININE_VOICES = (
    "amy", "lessac", "libby", "jenny", "kathleen", "kristin",
    "kristen", "alba", "alice", "aria", "bella", "brynn",
    "clara", "cora", "darcy", "elise", "emma", "flora", "freya",
    "gwen", "hannah", "iris", "ivy", "joan", "judy", "kara",
    "lara", "lena", "lily", "luna", "mia", "nina", "nora",
    "olive", "rosa", "ruby", "sara", "sarah", "tess", "vera",
    "zoe", "female", "woman", "girl",
)
_RUSSIAN_FEMININE = ("irina", "female", "woman", "girl")


def _collect_piper_models(home: Path | None = None) -> list[str]:
    """Every Piper voice (.onnx) found in the usual local spots,
    including Talkernal's tree and the project-local voices/ dir.
    ``home`` is injectable for tests; None means Path.home()."""
    home = home or Path.home()
    candidates: list[str] = []
    for pattern in (
        str(home / ".local" / "share" / "piper-voices" / "*.onnx"),
        str(home / "piper-voices" / "*.onnx"),
        str(home / "Z" / "talkernal" / "**" / "*.onnx"),
    ):
        candidates.extend(sorted(glob.glob(pattern, recursive=True)))
    project_voices = Path(__file__).resolve().parent.parent / "voices"
    if project_voices.is_dir():
        candidates.extend(sorted(str(p) for p in project_voices.glob("*.onnx")))
    return [c for c in candidates if os.path.isfile(c)]


def _find_piper_model(
    explicit: str | None,
    preferred: str | None = None,
    home: Path | None = None,
) -> str | None:
    """Locate a Piper voice (.onnx) on the local disk. Preference
    order — Arden is a Russian woman with a very thick accent, so:

    1. ``explicit`` — an exact .onnx path (ARDEN_PIPER_MODEL) wins.
    2. ``preferred`` — a name fragment (ARDEN_TTS_VOICE, default
       "ru_RU-irina-medium"); a value that is a path is treated as
       an explicit path.
    3. Any Russian female voice (ru_RU + irina/female/...).
    4. Any feminine English voice (amy, lessac, libby, jenny, ...).
    5. Any Russian voice at all (still the accent, wrong gender).
    6. Any voice at all.

    Returns None (→ TTS unavailable) when nothing is found. Never
    downloads anything — the irina model is a documented setup step
    (see README), not a runtime fetch."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
    if preferred:
        pref = preferred.strip()
        if pref:
            pp = Path(pref).expanduser()
            if ("/" in pref or pref.endswith(".onnx")) and pp.is_file():
                return str(pp)
    found = _collect_piper_models(home)
    if not found:
        return None

    def stem(path: str) -> str:
        return Path(path).stem.lower()

    if preferred:
        needle = preferred.strip().lower()
        if needle and "/" not in needle:
            for cand in found:
                if needle in stem(cand):
                    return cand
    for cand in found:
        s = stem(cand)
        if "ru_ru" in s and any(name in s for name in _RUSSIAN_FEMININE):
            return cand
    for cand in found:
        if any(name in stem(cand) for name in _FEMININE_VOICES):
            return cand
    for cand in found:
        if "ru_ru" in stem(cand):
            return cand
    return found[0]


class VoiceService:
    """STT + TTS with lazy, optional engines.

    ``config`` carries the env-driven settings (see
    ``RuntimeConfig``); ``stt_fn``/``tts_fn`` override the real
    engines (tests). ``stt_fn`` takes audio bytes and returns the
    transcript string; ``tts_fn`` takes text and returns
    ``(wav_bytes, sample_rate)``.
    """

    def __init__(self, config=None, stt_fn=None, tts_fn=None):
        self.config = config
        self._stt_fn = stt_fn
        self._tts_fn = tts_fn
        self._stt_model = None
        self._tts_voice = None
        self._tts_model_path: str | None = None

    # ---- availability ------------------------------------------------

    def stt_available(self) -> bool:
        if self._stt_fn is not None:
            return True
        try:
            import faster_whisper  # noqa: F401
        except ImportError:
            return False
        return True

    def tts_available(self) -> bool:
        if self._tts_fn is not None:
            return True
        try:
            import piper  # noqa: F401
        except ImportError:
            return False
        explicit = getattr(self.config, "piper_model", "") or ""
        preferred = getattr(self.config, "tts_voice", "") or ""
        return _find_piper_model(explicit, preferred) is not None

    def status(self) -> dict:
        """What the UI needs to decide whether to enable the mic."""
        stt = self.stt_available()
        tts = self.tts_available()
        detail = ""
        if not stt:
            detail = (
                "faster-whisper is not installed on this server "
                "(pip install faster-whisper) — voice input is off"
            )
        elif not tts:
            detail = (
                "Piper is not installed, or no Piper voice model was "
                "found — replies will be text-only (download the "
                "ru_RU-irina-medium voice per the README, or set "
                "ARDEN_PIPER_MODEL to a .onnx voice file)"
            )
        return {
            "stt": stt,
            "tts": tts,
            "stt_model": getattr(self.config, "whisper_model", "base") or "base",
            "tts_model": self._tts_model_path
            or _find_piper_model(
                getattr(self.config, "piper_model", "") or "",
                getattr(self.config, "tts_voice", "") or "",
            )
            or "",
            "detail": detail,
        }

    # ---- STT ---------------------------------------------------------

    def _load_stt(self):
        if self._stt_model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise VoiceUnavailableError(
                    "faster-whisper is not installed on this server"
                ) from exc
            model_name = getattr(self.config, "whisper_model", "base") or "base"
            device = getattr(self.config, "whisper_device", "cpu") or "cpu"
            compute = (
                getattr(self.config, "whisper_compute_type", "int8") or "int8"
            )
            try:
                self._stt_model = WhisperModel(
                    model_name, device=device, compute_type=compute
                )
            except Exception as exc:
                raise VoiceUnavailableError(
                    f"could not load the faster-whisper model "
                    f"'{model_name}': {exc}"
                ) from exc
        return self._stt_model

    def transcribe(self, audio: bytes) -> str:
        """Transcribe uploaded audio bytes locally. Returns the
        transcript (possibly empty for silence). Raises
        VoiceUnavailableError when STT is not installed, VoiceError
        when the audio cannot be decoded."""
        if not audio:
            raise VoiceError("no audio received")
        if self._stt_fn is not None:
            return (self._stt_fn(audio) or "").strip()
        model = self._load_stt()
        suffix = _sniff_suffix(audio)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=suffix, delete=False
            ) as fh:
                fh.write(audio)
                tmp_path = fh.name
            try:
                segments, _info = model.transcribe(tmp_path)
                text = " ".join(
                    (seg.text or "").strip() for seg in segments
                ).strip()
            except Exception as exc:
                raise VoiceError(f"could not transcribe the audio: {exc}") from exc
            return text
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # ---- TTS ---------------------------------------------------------

    def _load_tts(self):
        if self._tts_voice is None:
            try:
                from piper import PiperVoice
            except ImportError as exc:
                raise VoiceUnavailableError(
                    "Piper is not installed on this server"
                ) from exc
            explicit = getattr(self.config, "piper_model", "") or ""
            preferred = getattr(self.config, "tts_voice", "") or ""
            path = _find_piper_model(explicit, preferred)
            if path is None:
                raise VoiceUnavailableError(
                    "no Piper voice model found — download the "
                    "ru_RU-irina-medium voice per the README, or set "
                    "ARDEN_PIPER_MODEL to a .onnx voice file"
                )
            try:
                self._tts_voice = PiperVoice.load(path)
            except Exception as exc:
                raise VoiceUnavailableError(
                    f"could not load the Piper voice '{path}': {exc}"
                ) from exc
            self._tts_model_path = path
        return self._tts_voice

    def synthesize(self, text: str) -> tuple[bytes, int]:
        """Synthesize ``text`` locally with Piper. Returns
        ``(wav_bytes, sample_rate)``. Raises VoiceUnavailableError
        when Piper or a voice model is missing."""
        spoken = _trim_for_speech(text)
        if not spoken:
            raise VoiceError("nothing to speak")
        if self._tts_fn is not None:
            wav, rate = self._tts_fn(spoken)
            return wav, rate
        voice = self._load_tts()
        buf = io.BytesIO()
        rate = int(getattr(voice.config, "sample_rate", 22050) or 22050)
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            for chunk in voice.synthesize(spoken):
                data = getattr(chunk, "audio_int16_bytes", None)
                if data:
                    wav.writeframes(data)
        return buf.getvalue(), rate
