"""Speech-to-text engines for transcript regeneration.

Regeneration re-transcribes a meeting's archived speech segments (see
:mod:`scriber.audio`) with a different engine than the live pipeline used:

- ``whisper`` — local faster-whisper with any model profile (tiny … large-v3,
  turbo). Nothing leaves the machine.
- ``voxtral`` — Mistral's Voxtral audio transcription API.
- ``elevenlabs`` — ElevenLabs Scribe speech-to-text API.
- ``google`` — Google Cloud Speech-to-Text v2 (Chirp models).
- ``gradium`` — Gradium speech-to-text (``/speech/asr``, one request per clip).

Like the summarizer, the cloud engines use raw ``httpx`` (no provider SDKs by
design). Each archived segment is transcribed separately so the rebuilt
transcript keeps per-speaker attribution.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from typing import Awaitable, Callable

import httpx
import numpy as np

from scriber import config, gradium
from scriber.audio import pcm16_to_wav_bytes
from scriber.config import SttProviderConfig

log = logging.getLogger(__name__)

#: HTTP timeout per segment request, in seconds.
REQUEST_TIMEOUT = 120.0
#: Concurrent in-flight requests against a cloud STT API.
API_CONCURRENCY = 4
#: Retries per segment on a transient failure (rate limit, 5xx, network),
#: with exponential backoff between attempts (first wait, cap, in seconds).
API_RETRIES = 8
API_BACKOFF_FIRST = 2.0
API_BACKOFF_MAX = 60.0
#: Segments shorter than this many seconds are skipped (mirrors the live pipeline).
MIN_SEGMENT_SECONDS = 0.4
#: Sample rate of the decoded archive segments handed to the engines.
SAMPLE_RATE = 16_000
#: Segments whose loudest 20 ms frame stays below this RMS (int16 scale) are
#: silence — gated breath, comfort noise — and are not sent to a cloud engine:
#: they are billed for nothing and invite hallucinated text. Measured on a real
#: meeting, speech peaks well above it (typically ~2000) while silent segments
#: sit near 0; local Whisper keeps its own VAD instead.
SILENCE_PEAK_RMS = 300.0
_FRAME_SAMPLES = SAMPLE_RATE // 50

#: Languages Gradium's speech-to-text accepts (its API lists them when a
#: request names none); anything else asks it to detect the language.
GRADIUM_LANGUAGES: frozenset[str] = frozenset(
    {"en", "fr", "de", "es", "pt", "ar", "hi", "ko", "ja", "pl", "sv", "fi", "no", "it", "nl"}
)
#: Gradium reports a refusal made before the stream as HTTP 500 with a plain
#: text body "error from server <code>: <reason>": 1008 is a policy refusal
#: (invalid audio…) and retrying it cannot help.
_GRADIUM_POLICY_ERROR = re.compile(r"error from server 1008\b")

#: Common local Whisper model profiles offered in the dashboard. Any other
#: faster-whisper model name typed by the user works too.
WHISPER_PROFILES: tuple[str, ...] = (
    "tiny",
    "base",
    "small",
    "medium",
    "large-v3",
    "large-v3-turbo",
    "distil-large-v3",
)


class TranscriptionProviderError(Exception):
    """Raised when a regeneration engine fails."""


class TransientProviderError(TranscriptionProviderError):
    """A cloud STT call failed in a way worth retrying (429, 5xx, network).

    ``retry_after`` carries the server's ``Retry-After`` hint in seconds when
    it sent one.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def engine_catalog() -> list[dict]:
    """Describe the available regeneration engines and their configured state.

    ``ready`` says whether the engine can be used right now; a cloud engine
    becomes ready once its API key (and, for Google, the project id) is set in
    the settings. ``models`` are suggestions — a custom model id is accepted.
    """
    cfg = config.get()
    voxtral = cfg.stt_providers["voxtral"]
    elevenlabs = cfg.stt_providers["elevenlabs"]
    google = cfg.stt_providers["google"]
    gradium = cfg.stt_providers["gradium"]
    return [
        {
            "id": "whisper",
            "label": "Whisper (local)",
            "ready": True,
            "requires": None,
            "default_model": cfg.whisper_model,
            "models": list(WHISPER_PROFILES),
        },
        {
            "id": "voxtral",
            "label": "Voxtral (Mistral)",
            "ready": voxtral.ready,
            "requires": "VOXTRAL_API_KEY",
            "default_model": voxtral.model or "voxtral-mini-latest",
            "models": [
                "voxtral-mini-latest",
                "voxtral-mini-transcribe-3-0",
                "voxtral-small-transcribe-3-0",
            ],
        },
        {
            "id": "elevenlabs",
            "label": "ElevenLabs Scribe",
            "ready": elevenlabs.ready,
            "requires": "ELEVENLABS_API_KEY",
            "default_model": elevenlabs.model or "scribe_v2",
            "models": ["scribe_v2", "scribe_v1"],
        },
        {
            "id": "google",
            "label": "Google Chirp",
            "ready": google.ready,
            "requires": "GOOGLE_SPEECH_API_KEY + GOOGLE_SPEECH_PROJECT",
            "default_model": google.model or "chirp_3",
            "models": ["chirp_3", "chirp_2", "latest_long"],
        },
        {
            "id": "gradium",
            "label": "Gradium",
            "ready": gradium.ready,
            "requires": "GRADIUM_API_KEY",
            "default_model": gradium.model or "default",
            "models": ["default"],
        },
    ]


def engine_label(engine: str, model: str) -> str:
    """Human-readable version label, e.g. ``Whisper (large-v3)``."""
    names = {entry["id"]: entry["label"] for entry in engine_catalog()}
    return f"{names.get(engine, engine)} ({model})"


def _too_short(segment: np.ndarray) -> bool:
    return segment.size < int(SAMPLE_RATE * MIN_SEGMENT_SECONDS)


def _too_quiet(segment: np.ndarray) -> bool:
    """True when no 20 ms frame of the segment reaches speech level."""
    usable = segment.size - segment.size % _FRAME_SAMPLES
    if usable == 0:
        return True
    frames = segment[:usable].astype(np.float32).reshape(-1, _FRAME_SAMPLES)
    return float(np.sqrt((frames * frames).mean(axis=1)).max()) < SILENCE_PEAK_RMS


def _skip_for_cloud(segment: np.ndarray) -> bool:
    """Segments not worth a (billed) cloud transcription request."""
    return _too_short(segment) or _too_quiet(segment)


async def transcribe_segments(
    engine: str,
    model: str,
    language: str,
    segments: list[np.ndarray],
    progress: Callable[[], None],
) -> list[str]:
    """Transcribe every 16 kHz mono int16 segment with the chosen engine.

    Returns one text per segment (empty for skipped/silent ones), calling
    ``progress()`` after each finished segment. Raises
    :class:`TranscriptionProviderError` when the engine fails.
    """
    if engine == "whisper":
        return await _whisper_segments(model, language, segments, progress)
    if engine in _API_CALLERS:
        provider = config.get().stt_providers[engine]
        if not provider.ready:
            raise TranscriptionProviderError(
                f"The {engine} engine is not configured — set its API key in Settings."
            )
        return await _api_segments(engine, provider, model, language, segments, progress)
    raise TranscriptionProviderError(f"Unknown transcription engine {engine!r}")


# ------------------------------- local whisper -------------------------------


async def _whisper_segments(
    model: str,
    language: str,
    segments: list[np.ndarray],
    progress: Callable[[], None],
) -> list[str]:
    """Run a dedicated faster-whisper instance over the segments.

    A separate model instance is loaded so the live engine's model (used by an
    ongoing recording) is left untouched; it is released when the job ends.
    """
    from faster_whisper import WhisperModel  # deferred: heavy import

    cfg = config.get()
    lang = None if language in ("", "auto") else language

    def _load() -> WhisperModel:
        return WhisperModel(
            model,
            device=cfg.whisper_device,
            compute_type=cfg.whisper_compute_type,
            download_root=str(cfg.data_dir / "models"),
        )

    def _one(instance: WhisperModel, segment: np.ndarray) -> str:
        audio = segment.astype(np.float32) / 32768.0
        pieces, _info = instance.transcribe(audio, language=lang, vad_filter=True)
        return " ".join(piece.text.strip() for piece in pieces).strip()

    try:
        instance = await asyncio.to_thread(_load)
    except Exception as exc:
        raise TranscriptionProviderError(f"Could not load Whisper model {model!r}: {exc}") from exc
    try:
        texts: list[str] = []
        for segment in segments:
            if _too_short(segment):
                texts.append("")
            else:
                try:
                    texts.append(await asyncio.to_thread(_one, instance, segment))
                except Exception as exc:
                    raise TranscriptionProviderError(
                        f"Whisper transcription failed: {exc}"
                    ) from exc
            progress()
        return texts
    finally:
        del instance


# -------------------------------- cloud engines ------------------------------


async def _api_segments(
    engine: str,
    provider: SttProviderConfig,
    model: str,
    language: str,
    segments: list[np.ndarray],
    progress: Callable[[], None],
) -> list[str]:
    """Fan the segments out to a cloud STT API with bounded concurrency.

    Transient failures (rate limiting, 5xx, network hiccups) are retried with
    exponential backoff — and a rate limit pauses *every* worker, so the job
    self-paces to what the provider allows instead of hammering it. A
    permanent failure (bad key, quota, unsupported audio) aborts the whole
    job: those are systemic, and a half-transcribed meeting would be
    misleading.
    """
    semaphore = asyncio.Semaphore(API_CONCURRENCY)
    caller = _API_CALLERS[engine]
    # Once a segment fails permanently, queued segments short-circuit instead
    # of firing more doomed requests (cloud failures are usually systemic).
    aborted = asyncio.Event()
    # Shared cooldown: no request is fired before this monotonic deadline.
    pause_until = 0.0

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:

        async def attempt(segment: np.ndarray) -> str:
            """One call, mapping network errors to the retryable kind."""
            try:
                return await caller(client, provider, model, language, segment)
            except TranscriptionProviderError:
                raise
            except httpx.HTTPError as exc:
                raise TransientProviderError(f"{engine} request failed: {exc}") from exc
            except Exception as exc:
                raise TranscriptionProviderError(f"{engine} transcription failed: {exc}") from exc

        async def one(segment: np.ndarray) -> str:
            nonlocal pause_until
            if _skip_for_cloud(segment):
                progress()
                return ""
            async with semaphore:
                delay = API_BACKOFF_FIRST
                for retry in range(API_RETRIES + 1):
                    if aborted.is_set():
                        raise TranscriptionProviderError(
                            f"{engine} transcription aborted after an earlier failure"
                        )
                    wait = pause_until - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    try:
                        text = await attempt(segment)
                    except TransientProviderError as exc:
                        if retry == API_RETRIES:
                            aborted.set()
                            raise TranscriptionProviderError(
                                f"{exc} (gave up after {API_RETRIES} retries)"
                            ) from exc
                        hold = exc.retry_after if exc.retry_after else delay
                        hold = min(max(hold, 1.0), API_BACKOFF_MAX)
                        pause_until = max(pause_until, time.monotonic() + hold)
                        log.warning(
                            "%s segment: %s; retry %d/%d in %.0fs.",
                            engine, exc, retry + 1, API_RETRIES, hold,
                        )
                        delay = min(delay * 2, API_BACKOFF_MAX)
                        continue
                    except TranscriptionProviderError:
                        aborted.set()
                        raise
                    break
            progress()
            return text

        # return_exceptions keeps the client open until every in-flight task
        # settles (no retries against a closed client); the first real error
        # is then re-raised to fail the job.
        results = await asyncio.gather(
            *(one(segment) for segment in segments), return_exceptions=True
        )

    failure = next(
        (
            r
            for r in results
            if isinstance(r, TranscriptionProviderError)
            and "aborted after an earlier failure" not in str(r)
        ),
        next((r for r in results if isinstance(r, BaseException)), None),
    )
    if failure is not None:
        if isinstance(failure, TranscriptionProviderError):
            raise failure
        raise TranscriptionProviderError(f"{engine} transcription failed: {failure}")
    return [r if isinstance(r, str) else "" for r in results]


def _http_detail(response: httpx.Response) -> str:
    """Short, readable error out of a provider HTTP response."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error") or data.get("detail") or data.get("message")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if isinstance(error, str) and error:
            return error
    text = response.text.strip()
    return text[:300] if text else response.reason_phrase


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse a numeric ``Retry-After`` header, if any."""
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _raise_for_status(engine: str, response: httpx.Response) -> None:
    """Raise on an HTTP error, as retryable for rate limits and server errors."""
    if response.status_code < 400:
        return
    message = f"{engine} API returned HTTP {response.status_code}: {_http_detail(response)}"
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientProviderError(message, _retry_after_seconds(response))
    raise TranscriptionProviderError(message)


async def _voxtral_one(
    client: httpx.AsyncClient,
    provider: SttProviderConfig,
    model: str,
    language: str,
    segment: np.ndarray,
) -> str:
    """Mistral audio transcription: multipart upload, OpenAI-style response."""
    base = (provider.base_url or "https://api.mistral.ai").rstrip("/")
    data: dict[str, str] = {"model": model}
    if language not in ("", "auto"):
        data["language"] = language
    response = await client.post(
        f"{base}/v1/audio/transcriptions",
        # Mistral documents x-api-key for the audio endpoint while the rest of
        # the platform uses a Bearer header — send both, either one is enough.
        headers={
            "x-api-key": provider.api_key,
            "Authorization": f"Bearer {provider.api_key}",
        },
        data=data,
        files={"file": ("segment.wav", pcm16_to_wav_bytes(segment), "audio/wav")},
    )
    _raise_for_status("voxtral", response)
    text = response.json().get("text", "")
    return text.strip() if isinstance(text, str) else ""


async def _elevenlabs_one(
    client: httpx.AsyncClient,
    provider: SttProviderConfig,
    model: str,
    language: str,
    segment: np.ndarray,
) -> str:
    """ElevenLabs Scribe speech-to-text: multipart upload with xi-api-key."""
    base = (provider.base_url or "https://api.elevenlabs.io").rstrip("/")
    data: dict[str, str] = {"model_id": model}
    if language not in ("", "auto"):
        data["language_code"] = language
    response = await client.post(
        f"{base}/v1/speech-to-text",
        headers={"xi-api-key": provider.api_key},
        data=data,
        files={"file": ("segment.wav", pcm16_to_wav_bytes(segment), "audio/wav")},
    )
    _raise_for_status("elevenlabs", response)
    text = response.json().get("text", "")
    return text.strip() if isinstance(text, str) else ""


async def _google_one(
    client: httpx.AsyncClient,
    provider: SttProviderConfig,
    model: str,
    language: str,
    segment: np.ndarray,
) -> str:
    """Google Speech-to-Text v2 inline recognition (Chirp models).

    Uses the regional endpoint derived from ``GOOGLE_SPEECH_LOCATION`` and the
    implicit ``_`` recognizer, authenticated with an API key. Chirp models
    accept ``auto`` for language detection; otherwise pass a BCP-47 code
    (e.g. ``fr-FR``).
    """
    location = provider.location or "eu"
    # Spliced into the host name: anything but a region name could send the
    # API key to another server.
    if not config.GOOGLE_LOCATION_RE.match(location):
        raise TranscriptionProviderError(f"Invalid GOOGLE_SPEECH_LOCATION {location!r}.")
    host = (
        "speech.googleapis.com"
        if location == "global"
        else f"{location}-speech.googleapis.com"
    )
    url = (
        f"https://{host}/v2/projects/{provider.project}/locations/{location}"
        f"/recognizers/_:recognize"
    )
    language_code = "auto" if language in ("", "auto") else language
    response = await client.post(
        url,
        # The key goes in a header, NOT a ?key= query param: httpx logs every
        # request URL at INFO level, so a query param would leak the secret
        # into the process/container logs once per segment.
        headers={"x-goog-api-key": provider.api_key},
        json={
            "config": {
                "autoDecodingConfig": {},
                "model": model,
                "languageCodes": [language_code],
            },
            "content": base64.b64encode(pcm16_to_wav_bytes(segment)).decode("ascii"),
        },
    )
    _raise_for_status("google", response)
    results = response.json().get("results") or []
    parts: list[str] = []
    for result in results:
        alternatives = result.get("alternatives") or []
        if alternatives and isinstance(alternatives[0], dict):
            transcript = alternatives[0].get("transcript", "")
            if isinstance(transcript, str) and transcript.strip():
                parts.append(transcript.strip())
    return " ".join(parts)


async def _gradium_one(
    client: httpx.AsyncClient,
    provider: SttProviderConfig,
    model: str,
    language: str,
    segment: np.ndarray,
) -> str:
    """Gradium speech-to-text: the WAV clip as the raw body, NDJSON back.

    The answer is a stream of JSON lines; the transcript is the ``text``
    messages joined in order (``step`` lines carry voice-activity data only).
    Several keys fail over (see :mod:`scriber.gradium`); when every key's plan
    is full the failure is transient, when every key is refused it is not.
    """
    base = (provider.base_url or gradium.DEFAULT_BASE_URL).rstrip("/")
    lang = language if language in GRADIUM_LANGUAGES else "any"
    response = await gradium.post(
        client,
        provider.api_key,
        f"{base}/speech/asr",
        params={"json_config": json.dumps({"language": lang}), "model": model or "default"},
        headers={"Content-Type": "audio/wav"},
        content=pcm16_to_wav_bytes(segment),
    )
    problem = gradium.key_problem(response)
    if problem == "full":
        raise TransientProviderError(
            f"gradium API has no free session on any key: {_http_detail(response)}",
            _retry_after_seconds(response),
        )
    if problem == "key":
        raise TranscriptionProviderError(
            f"gradium API refused every key: HTTP {response.status_code}: {_http_detail(response)}"
        )
    if response.status_code >= 500 and _GRADIUM_POLICY_ERROR.search(response.text):
        raise TranscriptionProviderError(
            f"gradium API refused the request: {_http_detail(response)}"
        )
    _raise_for_status("gradium", response)
    parts: list[str] = []
    for line in response.text.splitlines():
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("type") == "error":
            raise TranscriptionProviderError(
                f"gradium transcription failed: {message.get('message') or 'unknown error'}"
            )
        if message.get("type") == "text" and isinstance(message.get("text"), str):
            parts.append(message["text"].strip())
    return " ".join(part for part in parts if part)


_API_CALLERS: dict[
    str,
    Callable[
        [httpx.AsyncClient, SttProviderConfig, str, str, np.ndarray], Awaitable[str]
    ],
] = {
    "voxtral": _voxtral_one,
    "elevenlabs": _elevenlabs_one,
    "google": _google_one,
    "gradium": _gradium_one,
}
