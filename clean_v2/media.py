from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import statistics
from dataclasses import dataclass
import urllib.error
import urllib.parse
import urllib.request
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .visual_source_policy import ai_fallback_allowed, effective_preference
from .visual_story import EDITORIAL_HOLD_WEIGHTS, compact_searchable_visual_intent, stock_scene_requires_motion


MAX_MEDIA_BYTES = 160 * 1024 * 1024
MAX_SEARCH_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_TTS_AUDIO_BYTES = 64 * 1024 * 1024

CHARON_MAX_ATTEMPTS = 2
CHARON_RETRY_DELAYS_SECONDS = (1.0, 2.0)
MAX_SHORT_TTS_RETRY_AFTER_SECONDS = 10.0
# Gemini TTS free-tier 429s carry a per-minute Retry-After (observed 33 s and 57 s in
# podcast runs 38/40, which each died at the first chunk and lost the whole production
# on the fixed 10 s ceiling). One bounded same-provider retry per chunk may wait up to
# this long when the exception does not name a daily/day quota.
MAX_TTS_RATE_WINDOW_RETRY_AFTER_SECONDS = 65.0
_TTS_DAILY_QUOTA_MARKERS = ("perday", "per day", "per_day", "daily")

GEMINI38_TTS_MODEL = "gemini-3.8-flash-tts"
GEMINI38_LITE_TTS_MODEL = "gemini-3.8-flash-lite-tts"
_GEMINI38_ALLOWED_TTS_MODELS = frozenset({GEMINI38_TTS_MODEL, GEMINI38_LITE_TTS_MODEL})
GEMINI38_PRIMARY_VOICE = "Charon"
# Owner-approved Nidaa Short voice: Iapetus also reads the prayer and spoken identity. Other formats remain unchanged.
GEMINI38_NIDAA_SHORT_PRIMARY_VOICE = "Iapetus"
GEMINI38_NIDAA_SHORT_PROVIDER = "gemini-3.8:Iapetus"
GEMINI38_NIDAA_SHORT_REFERENCE_PROFILE = "gemini-3.8-flash-tts:Iapetus:Orus"
GEMINI38_QUESTIONER_VOICE = "Orus"
# Separate opt-in podcast only; Nidaa Shorts already approve Iapetus.
GEMINI38_ALA_MAHL_QUESTIONER_VOICE = "Iapetus"
GEMINI38_ALA_MAHL_PODCAST_PROFILE = "ala_mahl_podcast_dialogue"
GEMINI38_ALA_MAHL_REFERENCE_PROFILE = "gemini-3.8-flash-tts:Charon:Iapetus"
GEMINI38_PROVIDER = "gemini-3.8:Charon"
GEMINI38_REFERENCE_PROFILE = "gemini-3.8-flash-tts:Charon:Orus"
# Reviewed by ear against flash-tts:Charon: on gemini-3.8-flash-lite-tts,
# Algenib reads better in Arabic than lite-Charon. Orus stays the fixed
# questioner voice on both models. Lite remains available only when explicitly
# configured; production never switches models after a failed chunk.
GEMINI38_LITE_PRIMARY_VOICE = "Algenib"
GEMINI38_LITE_PROVIDER = "gemini-3.8:Algenib"
GEMINI38_LITE_REFERENCE_PROFILE = "gemini-3.8-flash-lite-tts:Algenib:Orus"
GEMINI38_NARRATOR_STYLE = (
    "Natural Modern Standard Arabic adult narrator. Warm, mature, intelligent and conversational; "
    "calm confidence, human pacing, clear articulation, no announcer tone."
)
GEMINI38_QUESTIONER_STYLE = (
    "Natural Modern Standard Arabic questioner. Concise, intelligent and curious; "
    "firm but calm, never theatrical."
)
GEMINI38_INNER_REFLECTIVE_STYLE = (
    "Warm, mature and intimate; subtle hesitation before questions, calm self-correction in answers, "
    "human pacing, no announcer tone, no theatrical acting, no second character."
)
GEMINI38_INNER_RESOLVED_STYLE = (
    "Same exact Charon speaker and identity. Slightly clearer and steadier as the thought resolves, "
    "still private and conversational, never motivational-speaker delivery."
)
GEMINI38_LISTENER_PROXY_STYLE = (
    "Natural Modern Standard Arabic listener voice. Brief, curious and personally invested, as if voicing "
    "the listener's own question or objection; warm and spontaneous, never interviewer-like, theatrical or performative."
)
GEMINI38_ALA_MAHL_A_STYLE = (
    "Natural Modern Standard Arabic. Curious, observant and engaged in a real two-person "
    "conversation. Offer a concrete perspective or objection in short clear turns; "
    "never interview patter, theatrical outrage or fake agreement. "
)
GEMINI38_ALA_MAHL_B_STYLE = (
    "Natural Modern Standard Arabic. Warm, grounded and thoughtful; investigate the "
    "other side of a real-life situation, answer the exact objection, allow uncertainty, "
    "and speak as an equal rather than a lecturer. No invented claims or sermon tone. "
)
GEMINI38_PODCAST_ANSWER_STYLE = (
    "Same established Charon channel voice. Calm, close and thoughtful, answering one listener directly; "
    "simple-deep conversational delivery, unhurried but not sleepy, never announcer or lecture tone."
)
GEMINI38_NIDAA_SHORT_BASE_STYLE = (
    "Short-form Modern Standard Arabic delivery: alert, present and forward-moving from the "
    "first word; more energy and conviction than long-form narration; brisk natural pace "
    "with short pauses only at real turns; stress important words and land sentences clearly. "
    "Grounded, human and conversational, no shouting, newsreader or sales pitch. "
)
GEMINI38_NIDAA_SHORT_STYLES = {
    "nidaa_short_why_reframe": (
        "Challenge one mistaken assumption with a sharp, direct opening; "
        "emphasize the false belief, then land the useful reframe with conviction and warmth."
    ),
    "nidaa_short_inner_dialogue": (
        "An honest inner voice with real stakes: curious, lively self-questioning, "
        "quick natural rhythm; land the conclusion decisively without fading or acting."
    ),
    "nidaa_short_micro_story": (
        "Vivid and concrete, quicker through the setup, one brief pause at the turn, "
        "then an earned, clear and confident payoff."
    ),
    "nidaa_short_quote_reflection": (
        "Focused, present, emphasize only the quotation's meaningful words, "
        "never sleepy or ponderous, close with quiet conviction."
    ),
}

# Story film (production.json template "story"): owner-chosen voice Algenib on Flash TTS, one narrator
# for every unit (identity units use mode "nidaa_story_identity" with the same voice and neutral style).
GEMINI38_NIDAA_STORY_MODE = "nidaa_story"
GEMINI38_NIDAA_STORY_IDENTITY_MODE = "nidaa_story_identity"
GEMINI38_STORY_PRIMARY_VOICE = "Algenib"
GEMINI38_STORY_PROVIDER = "gemini-3.8-flash:Algenib"
GEMINI38_STORY_REFERENCE_PROFILE = "gemini-3.8-flash-tts:Algenib"
GEMINI38_NIDAA_STORY_STYLE = (
    "Story narration in clear, simple Modern Standard Arabic, spoken the way a person tells something true "
    "to one listener: warm, close and felt, never an announcer. Slow down on the heavy moments and leave a "
    "real pause at every turn and before the key sentence; let the voice drop a little on small losses and "
    "lift slightly when speaking to the listener. No theatrical acting, no sermon, no sleepy drag."
)

GEMINI38_PERFORMANCE_STYLES = {
    **{
        mode: GEMINI38_NIDAA_SHORT_BASE_STYLE + detail
        for mode, detail in GEMINI38_NIDAA_SHORT_STYLES.items()
    },
    GEMINI38_NIDAA_STORY_MODE: GEMINI38_NIDAA_STORY_STYLE,
    "why_reframe": (
        "Same Charon identity. Clear and lightly incisive: open the mistaken frame with controlled tension, "
        "then become warmer and steadier as the useful reframe lands. Never salesy or preachy."
    ),
    "micro_story": (
        "Same Charon identity. Natural story-bearing cadence with concrete forward motion and small pauses at real turns; "
        "intimate and observant, never dramatic acting."
    ),
    "quote_reflection": (
        "Same Charon identity. Measured and spacious with restrained emphasis around the approved quote and its meaning; "
        "calm, clear and reflective without becoming sad or solemn."
    ),
    "direct_cinematic": (
        "Same Charon identity. Grounded forward-moving narration: confident, warm and clear, with gradual lift toward the payoff."
    ),
    "question_answer": (
        "Same Charon identity. Curious self-questioning followed by clear explanatory answers; vary question and answer cadence naturally, "
        "never sound like an FAQ host."
    ),
    "problem_reveal_solution": (
        "Same Charon identity. Focused and concrete: controlled concern on the problem, sharper clarity on the mechanism, "
        "then practical calm on the resolution."
    ),
    "story_analysis": (
        "Same Charon identity. Observational narrative warmth through the scene, then a slightly more analytical but still human tone "
        "when extracting meaning; no documentary announcer delivery."
    ),
    "paradox": (
        "Same Charon identity. Calm intellectual tension when holding two apparently conflicting ideas, then measured confidence as the contradiction resolves."
    ),
    "hypothesis_test": (
        "Same Charon identity. Curious and evidence-minded, lightly provisional during the test and measured at the conclusion; "
        "never overstate certainty."
    ),
    "connected_list": (
        "Same Charon identity. Clear cumulative momentum where each reason or step adds weight; avoid numbered-list cadence or punchy listicle delivery."
    ),
}

_DIALOGUE_LABEL_RE = re.compile(r"(?m)^\s*([AB]):\s*\S")

# Visual-pacing bounds for splitting one section's own narration-weighted
# estimated duration across several distinct same-query clips instead of one
# clip lingering for the whole section. Numeric philosophy borrowed from the
# legacy Engine's M7 adaptive pacing (_MIN_ADAPTIVE_SHOT_SECONDS /
# MAX_SHOTS_PER_SCENE), not its semantic-director machinery - Clean V2 has no
# beat/scene/candidate pipeline to drive that, so this is the plain
# arithmetic equivalent.
PACING_MAX_SHOT_SECONDS = 22.0
PACING_MIN_SHOT_SECONDS = 3.5
PACING_MAX_SHOTS_PER_SECTION = 3

# Short visuals are semantic-story owned: the planner authors a three-shot
# hook plus one body and one payoff beat. Measured voice only fits those authored
# beats to time; runtime never fabricates unrelated coverage.
SHORT_CUT_DISSOLVE_SECONDS = 0.12
SHORT_HOOK_MAX_SINGLE_SHOT_SECONDS = 5.0
SHORT_HOOK_SECOND_SHOT_TRIGGER_SECONDS = 4.0
SHORT_HOOK_THREE_SHOT_MIN_SECONDS = 0.75
SHORT_LOCAL_AI_STILL_MAX_BYTES = 20 * 1024 * 1024
SHORT_LOCAL_AI_STILL_SECONDS = 8.0
AI_STILL_CLIP_SECONDS = 12.0
SHORT_MIN_COLOR_SATURATION_AVG = 5.0
COVERR_MAX_SEARCHES_PER_RUN = 12
STOCK_PRIMARY_PAGE_SIZE = 24

# Edit Decision Contract V1 is deliberately local and deterministic. Planning
# already authors these semantic signals; the renderer now consumes them instead
# of inventing a second creative layer or making another provider call.
EDIT_DECISION_CONTRACT_VERSION = 1


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_secret(name: str) -> str:
    direct = str(os.environ.get(name) or "").strip()
    if direct:
        return direct
    secret_file = str(os.environ.get(f"{name}_FILE") or "").strip()
    if not secret_file:
        return ""
    path = Path(secret_file)
    try:
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except OSError:
        return ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tts_http_status(exc: BaseException) -> int | None:
    direct = getattr(exc, "http_status", None)
    response = getattr(exc, "response", None)
    candidates = (
        direct,
        getattr(response, "status_code", None),
        getattr(exc, "code", None),
    )
    for candidate in candidates:
        try:
            status = int(candidate)
        except (TypeError, ValueError):
            continue
        if 100 <= status <= 599:
            return status
    match = re.search(
        r"(?:status(?:_code)?|http)[^0-9]{0,12}([1-5][0-9]{2})",
        str(exc),
        re.I,
    )
    if match:
        return int(match.group(1))
    standalone = re.search(r"(?<![0-9])429(?![0-9])", str(exc))
    return 429 if standalone else None


def _tts_retry_after_seconds(exc: BaseException) -> float | None:
    direct = getattr(exc, "retry_after_seconds", None)
    headers = getattr(exc, "headers", None)
    response = getattr(exc, "response", None)
    if headers is None:
        headers = getattr(response, "headers", None)
    raw_header: object = None
    if headers is not None:
        try:
            raw_header = headers.get("Retry-After") or headers.get("retry-after")
        except (AttributeError, TypeError):
            raw_header = None
    values = [direct, raw_header]
    match = re.search(r"retry-after\s*[=:]\s*([0-9]+(?:\.[0-9]+)?)", str(exc), re.I)
    if match:
        values.append(match.group(1))
    for value in values:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _tts_retry_after_body_seconds(raw: bytes) -> float | None:
    """Extract Google RetryInfo/message delay without retaining provider payloads."""
    if not raw:
        return None
    text = raw[: 64 * 1024].decode("utf-8", errors="replace")
    patterns = (
        r'"retryDelay"\s*:\s*"([0-9]+(?:\.[0-9]+)?)s"',
        r'"retry_after(?:_seconds)?"\s*:\s*"?([0-9]+(?:\.[0-9]+)?)"?',
        r"retry\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*s(?:ec(?:ond)?s?)?",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        try:
            seconds = float(match.group(1))
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _tts_quota_detail(raw: bytes) -> str | None:
    """Bounded quota identifiers from a Google error body (no request content, no keys)."""
    if not raw:
        return None
    text = raw[: 64 * 1024].decode("utf-8", errors="replace")
    parts: list[str] = []
    for name in ("quotaMetric", "quotaId", "quotaValue", "quota_metric", "quota_id", "quota_value"):
        match = re.search(r'"%s"\s*:\s*"?([^",}\s]{1,120})' % name, text)
        if match:
            parts.append(f"{name}={match.group(1)}")
    message = re.search(r'"message"\s*:\s*"([^"]{1,200})', text)
    if message:
        parts.append("message=" + " ".join(message.group(1).split()))
    # HTTP 400 bodies name the offending field in field violations.
    for name in ("field", "description"):
        match = re.search(r'"%s"\s*:\s*"([^"]{1,160})' % name, text)
        if match:
            parts.append(f"{name}=" + " ".join(match.group(1).split()))
    joined = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[redacted]", " ".join(parts))
    return joined[:400] or None


def _charon_retry_delay(exc: BaseException, retry_index: int) -> float | None:
    """Return a safe same-provider delay, or None when retrying would violate evidence."""
    status = _tts_http_status(exc)
    if status in {400, 401, 403, 404}:
        return None
    retry_after = _tts_retry_after_seconds(exc)
    detail = str(exc).casefold()
    quota_limited = status == 429 or any(
        marker in detail
        for marker in ("quota", "rate limit", "rate_limit", "resource_exhausted")
    )
    if quota_limited:
        # An opaque/daily quota cannot heal inside this production run. Even when
        # Gemini supplies a very short Retry-After, permit one delayed retry only;
        # repeatedly spending the same exhausted TTS quota is worse than failing
        # closed with already-generated chunks preserved in the durable cache.
        if retry_index > 0 or retry_after is None or retry_after <= 0:
            return None
        ceiling = (
            MAX_SHORT_TTS_RETRY_AFTER_SECONDS
            if any(marker in detail for marker in _TTS_DAILY_QUOTA_MARKERS)
            else MAX_TTS_RATE_WINDOW_RETRY_AFTER_SECONDS
        )
        if retry_after > ceiling:
            return None
        return retry_after
    if status == 503:
        # A short service-overload window can heal inside the existing second
        # attempt. Do not apply the daily-quota ceiling to a temporary 503.
        delay = retry_after if retry_after is not None else 30.0
        return delay if delay <= MAX_TTS_RATE_WINDOW_RETRY_AFTER_SECONDS else None
    if retry_after is not None:
        if retry_after > MAX_SHORT_TTS_RETRY_AFTER_SECONDS:
            return None
        return retry_after
    index = min(max(0, retry_index), len(CHARON_RETRY_DELAYS_SECONDS) - 1)
    return CHARON_RETRY_DELAYS_SECONDS[index]


def _tts_exception_detail(exc: BaseException, *, limit: int = 200) -> str:
    """Bounded, single-line detail for a TTS exception whose type alone
    isn't diagnostic.

    Engine's synthesize_wav wraps every underlying Gemini TTS failure -
    auth, quota, network, model access, content refusal - in one generic
    RuntimeError built from its own safe_error() helper (type name and any
    HTTP status only, no request/secret data), so type(exc).__name__ alone
    is always "RuntimeError" no matter the real cause. That detail exists
    only in str(exc); this just surfaces it instead of silently dropping it.
    """
    text = " ".join(str(exc).split())
    return text[:limit]


def _tts_failure_reason(exc: BaseException | None, *, missing: str) -> str:
    if exc is None:
        return missing
    status = _tts_http_status(exc)
    reason = type(exc).__name__
    detail = _tts_exception_detail(exc)
    if detail and detail != reason:
        reason = f"{reason}({detail})"
    return f"{reason}_http_{status}" if status is not None else reason


def _gemini38_dialogue_turns(transcript: str) -> list[tuple[str, str]]:
    """Parse A:/B: turns without ever exposing speaker labels to the TTS model.

    The runtime identity injector may place the prayer/channel sentence between
    dialogue turns. Unlabelled text is therefore owned by the main B/Charon voice.
    """
    source = str(transcript or "").strip()
    if not source:
        return []
    marker = re.compile(r"(^|\n|\s)([AB]):\s+", re.M)
    matches = list(marker.finditer(source))
    if not matches:
        return []

    turns: list[tuple[str, str]] = []
    prefix = source[: matches[0].start()].strip()
    if prefix:
        turns.append(("B", prefix))
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source)
        spoken = source[start:end].strip()
        if spoken:
            turns.append((match.group(2), spoken))
    if not turns:
        raise RuntimeError("Clean V2 dialogue voice contract has no spoken turns")
    return turns


def _spoken_voice_roles(
    transcript: str, *, questioner_voice: str = GEMINI38_QUESTIONER_VOICE,
    primary_voice: str = GEMINI38_PRIMARY_VOICE,
) -> dict[str, str]:
    """Bind every supported narration shape to the fixed Gemini voice roster."""
    turns = _gemini38_dialogue_turns(transcript)
    if turns:
        return {
            "mode": "dialogue_qa",
            "questioner": questioner_voice,
            "responder": primary_voice,
        }
    return {"mode": "single_narrator", "narrator": primary_voice}


def _gemini38_synthesize(
    api_key: str,
    transcript: str,
    output_path: Path,
    *,
    model: str,
    primary_voice: str,
    questioner_voice: str,
    performance_mode: str = "",
    performance_direction: Mapping[str, str] | None = None,
) -> Path:
    """Call Gemini 3.8 TTS directly over REST; no SDK upgrade is required."""
    if model not in _GEMINI38_ALLOWED_TTS_MODELS:
        raise RuntimeError(
            f"Clean V2 Gemini TTS model drift: allowed={sorted(_GEMINI38_ALLOWED_TTS_MODELS)} actual={model}"
        )
    if not api_key:
        raise RuntimeError("Clean V2 Gemini TTS requires GEMINI_API_KEY")

    turns = _gemini38_dialogue_turns(transcript)
    if turns:
        ala_mahl_podcast = str(performance_mode or "") == GEMINI38_ALA_MAHL_PODCAST_PROFILE
        listener_proxy = str(performance_mode or "") == "podcast_listener_proxy_qa"
        content: list[dict[str, Any]] = []
        for speaker, spoken in turns:
            content.append(
                {
                    "type": "text",
                    "text": spoken,
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "speaker": speaker,
                            "style": (
                                (GEMINI38_ALA_MAHL_A_STYLE if ala_mahl_podcast else
                                 GEMINI38_LISTENER_PROXY_STYLE if listener_proxy else GEMINI38_QUESTIONER_STYLE)
                                if speaker == "A"
                                else (GEMINI38_ALA_MAHL_B_STYLE if ala_mahl_podcast else
                                      GEMINI38_PODCAST_ANSWER_STYLE if listener_proxy else GEMINI38_NARRATOR_STYLE)
                            ),
                        }
                    ],
                }
            )
        # Google's Interactions API rejects the old {"mode","speakers"} object
        # ("Unknown parameter 'mode' at generation_config.structured_speech_config",
        # runs 171-173). Multi-speaker uses the same array form as single-speaker,
        # with one {speaker, voice} entry per speaker.
        speech_config: Any = [
            {"speaker": "A", "voice": questioner_voice},
            {"speaker": "B", "voice": primary_voice},
        ]
    else:
        source = transcript.strip()
        if str(performance_mode or "") == "inner_dialogue":
            sentences = [
                item.strip()
                for item in re.split(r"(?<=[.!؟!])\s+", source)
                if item.strip()
            ]
            if not sentences:
                sentences = [source]
            content = []
            for index, sentence in enumerate(sentences):
                style = (
                    GEMINI38_INNER_RESOLVED_STYLE
                    if index == len(sentences) - 1
                    else GEMINI38_INNER_REFLECTIVE_STYLE
                )
                content.append(
                    {
                        "type": "text",
                        "text": sentence,
                        "annotations": [
                            {
                                "type": "speech_metadata",
                                "style": style,
                            }
                        ],
                    }
                )
        else:
            resolved_style = GEMINI38_PERFORMANCE_STYLES.get(
                str(performance_mode or ""),
                GEMINI38_NARRATOR_STYLE,
            )
            content = [
                {
                    "type": "text",
                    "text": source,
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "style": resolved_style,
                        }
                    ],
                }
            ]
        speech_config = [{"voice": primary_voice}]

    if performance_direction:
        for part in content:
            metadata = part["annotations"][0]
            direction = str(performance_direction.get("direction") or "")
            role_direction = str(performance_direction.get(str(metadata.get("speaker") or "")) or "")
            metadata["style"] += " " + " ".join(item for item in (direction, role_direction) if item)
    payload = {
        "model": model,
        "input": [{"type": "user_input", "content": content}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": speech_config},
    }
    request = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/interactions",
        data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "Isco-Clean-V2/1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = response.read((MAX_TTS_AUDIO_BYTES * 2) + 1024 * 1024)
    except urllib.error.HTTPError as exc:
        retry_after_seconds = _tts_retry_after_seconds(exc)
        raw_error = b""
        try:
            raw_error = exc.read(64 * 1024)
        except (OSError, ValueError, AttributeError):
            raw_error = b""
        if retry_after_seconds is None:
            retry_after_seconds = _tts_retry_after_body_seconds(raw_error)
        raise TtsProviderError(
            f"gemini_3_8_http_{int(exc.code)}",
            http_status=int(exc.code),
            retry_after_seconds=retry_after_seconds,
            quota_detail=_tts_quota_detail(raw_error) if int(exc.code) in {400, 429} else None,
        ) from None
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise TtsProviderError(
            f"gemini_3_8_transport_{type(exc).__name__.lower()}"
        ) from None

    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Gemini 3.8 TTS returned invalid JSON") from exc

    encoded = ""
    steps = decoded.get("steps") if isinstance(decoded, dict) else None
    if isinstance(steps, list):
        for step in reversed(steps):
            if not isinstance(step, dict):
                continue
            blocks = step.get("content")
            if not isinstance(blocks, list):
                continue
            for block in reversed(blocks):
                if (
                    isinstance(block, dict)
                    and str(block.get("type") or "") == "audio"
                    and isinstance(block.get("data"), str)
                ):
                    encoded = str(block["data"])
                    break
            if encoded:
                break
    if not encoded:
        raise RuntimeError("Gemini 3.8 TTS returned no audio payload")

    try:
        audio = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise RuntimeError("Gemini 3.8 TTS returned invalid base64 audio") from exc

    if len(audio) < 1024 or len(audio) > MAX_TTS_AUDIO_BYTES:
        raise RuntimeError("Gemini 3.8 TTS returned an invalid audio size")
    if not audio.startswith(b"RIFF"):
        raise RuntimeError("Gemini 3.8 TTS unary output is not WAV/RIFF")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(f".{output_path.name}.gemini38.tmp.wav")
    temporary.write_bytes(audio)
    try:
        with wave.open(str(temporary), "rb") as wav:
            if (
                wav.getnchannels() != 1
                or wav.getsampwidth() != 2
                or wav.getframerate() != 24000
                or wav.getnframes() <= 0
            ):
                raise RuntimeError("Gemini 3.8 TTS returned an unexpected WAV format")
        os.replace(temporary, output_path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return output_path


class TtsProviderError(RuntimeError):
    def __init__(
        self,
        reason: str,
        *,
        http_status: int | None = None,
        retry_after_seconds: float | None = None,
        quota_detail: str | None = None,
    ) -> None:
        self.reason = str(reason or "tts_provider_error")
        self.http_status = http_status
        self.retry_after_seconds = retry_after_seconds
        self.quota_detail = quota_detail
        super().__init__(self.reason)


class VoiceInfrastructureError(RuntimeError):
    """Terminal Gemini 3.8 voice failure after bounded same-provider retries."""

    def __init__(
        self,
        *,
        charon_attempts: int,
        charon_reason: str,
        provider: str = GEMINI38_PROVIDER,
        secondary_reason: str = "gemini_3_8_only_fail_closed_no_fallback",
        retry_after_seconds: float | None = None,
        quota_detail: str | None = None,
    ) -> None:
        self.quota_detail = quota_detail
        self.charon_attempts = int(charon_attempts)
        self.charon_reason = str(charon_reason or "unknown")
        self.provider = str(provider or GEMINI38_PROVIDER)
        self.secondary_reason = str(secondary_reason or "gemini_3_8_only_fail_closed_no_fallback")
        self.retry_after_seconds = (
            float(retry_after_seconds)
            if retry_after_seconds is not None
            and math.isfinite(float(retry_after_seconds))
            and float(retry_after_seconds) >= 0
            else None
        )
        self.fallback_used = False
        super().__init__(
            "CLEAN_V2_VOICE_INFRASTRUCTURE "
            f"reason=gemini_3_8_unavailable attempts={self.charon_attempts} "
            f"error={self.charon_reason} fallback=false"
        )


class GeminiOnlyVoiceSynthesizer:
    """Gemini 3.8 Flash TTS family only.

    Tries exactly one model per call: whichever `tts_model` this instance is
    currently configured with. It never substitutes a different model or
    vendor mid-call - any exhausted cloud failure after bounded same-model
    retries raises VoiceInfrastructureError and fails that call closed.

    The questioner voice (Orus) is fixed on both models. The primary/
    answering voice is Charon on gemini-3.8-flash-tts, but Algenib on
    gemini-3.8-flash-lite-tts - reviewed by ear and picked because it reads
    better in Arabic than lite-Charon on that model.

    A narration made of several of these calls (one per section/chunk) pins
    this configured model for the complete job. Successful chunks may be
    restored from the content-addressed cache only when transcript, model,
    voices and performance mode all match exactly; no automatic model/voice
    restart is allowed after a quota failure.
    """

    EXPECTED_PRIMARY_VOICE = GEMINI38_PRIMARY_VOICE
    EXPECTED_QUESTIONER_VOICE = GEMINI38_QUESTIONER_VOICE

    def __init__(
        self,
        api_key: str,
        *,
        tts_model: str = GEMINI38_TTS_MODEL,
    ) -> None:
        self.api_key = str(api_key or "").strip()
        self.tts_model = str(tts_model or "").strip() or GEMINI38_TTS_MODEL
        self.last_provider: str | None = None
        self.fallback_used: bool | None = None
        self.charon_attempts = 0
        self.voice_roles: dict[str, str] | None = None
        self.voice_approval_status: str | None = None
        self.voice_reference_profile: str | None = None
        self.cache_hit = False

    def synthesize(
        self,
        transcript: str,
        output_path: Path,
        *,
        primary_only: bool = False,
        performance_mode: str = "",
        performance_direction: Mapping[str, str] | None = None,
    ) -> Path:
        del primary_only  # Compatibility flag; the configured model is pinned for the job.
        if not transcript.strip():
            raise RuntimeError("cannot synthesize an empty transcript")
        if self.tts_model not in _GEMINI38_ALLOWED_TTS_MODELS:
            raise RuntimeError(
                "Clean V2 Gemini-only TTS model drift: "
                f"allowed={sorted(_GEMINI38_ALLOWED_TTS_MODELS)} actual={self.tts_model}"
            )

        is_lite = self.tts_model == GEMINI38_LITE_TTS_MODEL
        # The exact same text can be spoken by a different voice only when the
        # Nidaa Short mode is explicitly selected. Never infer it from length.
        short_profile = str(performance_mode or "").startswith("nidaa_short_")
        story_profile = str(performance_mode or "") in {GEMINI38_NIDAA_STORY_MODE, GEMINI38_NIDAA_STORY_IDENTITY_MODE}
        ala_mahl_podcast = str(performance_mode or "") == GEMINI38_ALA_MAHL_PODCAST_PROFILE
        if ala_mahl_podcast and is_lite:
            raise RuntimeError("Ala Mahl podcast Iapetus/Charon voice roster requires Flash TTS")
        if short_profile and is_lite:
            raise RuntimeError("Nidaa Short Iapetus is approved on Flash TTS only; lite is not a substitute")
        if story_profile and is_lite:
            raise RuntimeError("Story narration (Algenib) is approved on Flash TTS only; lite is not a substitute")
        # Consistent Iapetus timbre for every Nidaa Short voice unit.
        # Identity units use neutral performance metadata, NOT a second voice.
        primary_voice = (
            GEMINI38_NIDAA_SHORT_PRIMARY_VOICE if short_profile
            else GEMINI38_STORY_PRIMARY_VOICE if story_profile
            else GEMINI38_LITE_PRIMARY_VOICE if is_lite
            else self.EXPECTED_PRIMARY_VOICE
        )
        questioner_voice = (GEMINI38_ALA_MAHL_QUESTIONER_VOICE if ala_mahl_podcast
                            else self.EXPECTED_QUESTIONER_VOICE)
        provider = (
            GEMINI38_NIDAA_SHORT_PROVIDER if short_profile
            else GEMINI38_STORY_PROVIDER if story_profile
            else GEMINI38_LITE_PROVIDER if is_lite else GEMINI38_PROVIDER
        )
        reference_profile = (
            GEMINI38_NIDAA_SHORT_REFERENCE_PROFILE if short_profile
            else GEMINI38_STORY_REFERENCE_PROFILE if story_profile
            else GEMINI38_ALA_MAHL_REFERENCE_PROFILE if ala_mahl_podcast
            else GEMINI38_LITE_REFERENCE_PROFILE if is_lite else GEMINI38_REFERENCE_PROFILE
        )

        self.voice_roles = _spoken_voice_roles(
            transcript, questioner_voice=questioner_voice, primary_voice=primary_voice
        )
        if (short_profile or story_profile) and self.voice_roles.get("mode") == "single_narrator":
            self.voice_roles["narrator"] = primary_voice
        self.last_provider = None
        self.fallback_used = self.tts_model != GEMINI38_TTS_MODEL
        self.voice_approval_status = None
        self.voice_reference_profile = None
        self.charon_attempts = 0
        self.cache_hit = False
        output_path.parent.mkdir(parents=True, exist_ok=True)
        last_error: BaseException | None = None

        from .tts_cache import build_binding, persist, restore

        # New short profiles bind the exact final metadata style. Legacy
        # bindings are passed unchanged, preserving long/podcast/old cache keys.
        style_binding = {}
        if short_profile or story_profile:
            style = GEMINI38_PERFORMANCE_STYLES.get(
                str(performance_mode or ""), GEMINI38_NARRATOR_STYLE
            )
            if performance_direction:
                direction = str(performance_direction.get("direction") or "")
                style += " " + " ".join(v for v in (direction,) if v)
            style_binding["style_sha256"] = hashlib.sha256(style.encode("utf-8")).hexdigest()
        cache_binding = build_binding(
            transcript=transcript,
            model=self.tts_model,
            primary_voice=primary_voice,
            questioner_voice=questioner_voice,
            performance_mode=performance_mode,
            provider=provider,
            **({"performance_direction": performance_direction} if performance_direction else {}),
            **style_binding,
        )
        if restore(cache_binding, output_path):
            self.last_provider = provider
            self.voice_approval_status = "user_selected_gemini_3_8"
            self.voice_reference_profile = reference_profile
            self.cache_hit = True
            print(
                f"Clean V2 voice provider restored: {self.last_provider} "
                f"model={self.tts_model} cache_hit=true"
            )
            return output_path

        if self.api_key:
            for attempt in range(1, CHARON_MAX_ATTEMPTS + 1):
                self.charon_attempts = attempt
                try:
                    _gemini38_synthesize(
                        self.api_key,
                        transcript,
                        output_path,
                        model=self.tts_model,
                        primary_voice=primary_voice,
                        questioner_voice=questioner_voice,
                        performance_mode=performance_mode,
                        **({"performance_direction": performance_direction} if performance_direction else {}),
                    )
                    if not output_path.is_file() or output_path.stat().st_size < 1024:
                        raise RuntimeError("Gemini 3.8 TTS produced an empty narration file")
                    self.last_provider = provider
                    self.voice_approval_status = "user_selected_gemini_3_8"
                    self.voice_reference_profile = reference_profile
                    try:
                        persist(cache_binding, output_path)
                    except Exception as exc:
                        print(
                            "Clean V2 TTS cache write skipped: "
                            f"error_type={type(exc).__name__}"
                        )
                    print(
                        f"Clean V2 voice provider selected: {self.last_provider} "
                        f"model={self.tts_model} fallback={self.fallback_used} "
                        f"attempt={attempt}/{CHARON_MAX_ATTEMPTS}"
                    )
                    return output_path
                except Exception as exc:
                    last_error = exc
                    output_path.unlink(missing_ok=True)
                    print(
                        "Clean V2 Gemini TTS attempt failed: "
                        f"model={self.tts_model} attempt={attempt}/{CHARON_MAX_ATTEMPTS} "
                        f"error_type={type(exc).__name__} "
                        f"detail={_tts_exception_detail(exc)}"
                        + (
                            f" provider_detail={getattr(exc, 'quota_detail')}"
                            if getattr(exc, "quota_detail", None)
                            else ""
                        )
                    )
                    if attempt >= CHARON_MAX_ATTEMPTS:
                        break
                    delay = _charon_retry_delay(exc, attempt - 1)
                    if delay is None:
                        break
                    print(
                        "Clean V2 Gemini TTS retry scheduled: "
                        f"model={self.tts_model} wait_seconds={delay:g} "
                        f"next_attempt={attempt + 1}/{CHARON_MAX_ATTEMPTS}",
                        flush=True,
                    )
                    time.sleep(delay)

        reason = _tts_failure_reason(last_error, missing="missing_api_key")
        raise VoiceInfrastructureError(
            charon_attempts=self.charon_attempts,
            charon_reason=reason,
            provider=provider,
            retry_after_seconds=(
                _tts_retry_after_seconds(last_error)
                if last_error is not None
                else None
            ),
            quota_detail=getattr(last_error, "quota_detail", None),
        )


def _get_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30,
) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Isco-Clean-V2/1", **dict(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_SEARCH_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"http_{int(exc.code)}") from None
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise RuntimeError(f"transport_{type(exc).__name__.lower()}") from None
    if len(raw) > MAX_SEARCH_RESPONSE_BYTES:
        raise RuntimeError("search_response_too_large")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("search_response_not_json") from None
    if not isinstance(value, dict):
        raise RuntimeError("search_response_not_object")
    return value


def _safe_media_host(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = str(parsed.hostname or "").lower()
    allowed = ("pexels.com", "pixabay.com", "coverr.co")
    return parsed.scheme == "https" and any(
        host == suffix or host.endswith(f".{suffix}") for suffix in allowed
    )


def _download_media(url: str, destination: Path) -> None:
    if not _safe_media_host(url):
        raise RuntimeError("unexpected_media_host")
    request = urllib.request.Request(url, headers={"User-Agent": "Isco-Clean-V2/1"})
    destination.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=120) as response, destination.open("wb") as handle:
            declared = int(response.headers.get("Content-Length") or 0)
            if declared and declared > MAX_MEDIA_BYTES:
                raise RuntimeError("media_too_large")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_MEDIA_BYTES:
                    raise RuntimeError("media_too_large")
                handle.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    if total < 1024:
        destination.unlink(missing_ok=True)
        raise RuntimeError("empty_media")


def _validated_local_short_ai_still() -> tuple[Path | None, str | None]:
    """Resolve an optional local AI still without network/provider coupling."""
    raw = str(os.environ.get("CLEAN_V2_SHORT_AI_STILL") or "").strip()
    if not raw:
        return None, None
    path = Path(raw).expanduser()
    try:
        path = path.resolve()
    except OSError:
        return None, "invalid_local_ai_still_path"
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return None, "unsupported_local_ai_still_type"
    try:
        size = path.stat().st_size
    except OSError:
        return None, "local_ai_still_missing"
    if size <= 0 or size > SHORT_LOCAL_AI_STILL_MAX_BYTES:
        return None, "local_ai_still_size_invalid"
    return path, None


def _render_local_short_ai_still(source: Path, destination: Path) -> Path:
    """Turn one local still into a restrained zero-cost portrait motion clip."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        "zoompan=z='min(pzoom+0.0006,1.06)':"
        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        "d=1:s=1080x1920:fps=30,format=yuv420p"
    )
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-loop",
            "1",
            "-framerate",
            "30",
            "-i",
            str(source),
            "-vf",
            vf,
            "-t",
            f"{SHORT_LOCAL_AI_STILL_SECONDS:g}",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ],
        timeout=180,
    )
    if not destination.is_file() or destination.stat().st_size < 1024:
        destination.unlink(missing_ok=True)
        raise RuntimeError("local_ai_still_render_failed")
    return destination


def _render_ai_still(source: Path, destination: Path, *, fmt: str) -> Path:
    """Turn one generated still into a restrained clip for the shared renderer."""
    # final_cut_visual_qa uses the legacy "story" label for Short clips.
    # Acquisition and generated-still paths use "short". Both are portrait.
    if fmt in {"short", "story"}:
        width, height = 1080, 1920
    elif fmt in {"film", "podcast"}:
        width, height = 1920, 1080
    else:
        raise RuntimeError("ai_still_render_format_unsupported")
    frames = max(1, int(round(AI_STILL_CLIP_SECONDS * 30.0)))
    zoom = 0.025
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},"
        f"zoompan=z='min({1.0 + zoom:.6f},1+{zoom:.6f}*on/{frames})':"
        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d=1:s={width}x{height}:fps=30,format=yuv420p"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-loop",
            "1",
            "-framerate",
            "30",
            "-i",
            str(source),
            "-vf",
            vf,
            "-t",
            f"{AI_STILL_CLIP_SECONDS:g}",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ],
        timeout=240,
    )
    if not destination.is_file() or destination.stat().st_size < 1024:
        destination.unlink(missing_ok=True)
        raise RuntimeError("ai_still_render_failed")
    return destination


def _prepare_ai_reference(source: Path, destination: Path) -> Path:
    """Create the sub-512px reference required by FLUX.2 Klein."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-vf",
            (
                "scale=480:480:force_original_aspect_ratio=decrease,"
                "pad=480:480:(ow-iw)/2:(oh-ih)/2:color=black"
            ),
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(destination),
        ],
        timeout=90,
    )
    if not destination.is_file() or destination.stat().st_size < 1024:
        destination.unlink(missing_ok=True)
        raise RuntimeError("ai_still_reference_failed")
    return destination


def _ai_still_prompt(
    visual_story: Mapping[str, Any],
    beat: Mapping[str, Any],
    *,
    fmt: str,
    with_reference: bool,
) -> str:
    thread = visual_story.get("retention_thread")
    thread = thread if isinstance(thread, Mapping) else {}
    orientation = "vertical 9:16" if fmt == "short" else "horizontal 16:9"
    motif = str(thread.get("visual_motif") or "").strip()[:180]
    viewer_intent = str(beat.get("viewer_intent") or "").strip()[:240]
    meaning_target = str(beat.get("meaning_target") or viewer_intent).strip()[:240]
    must_have = ", ".join(str(item) for item in (beat.get("semantic_must_have") or []))[:240]
    should_avoid = ", ".join(str(item) for item in (beat.get("semantic_should_avoid") or []))[:220]
    scene = str(beat.get("shot_intent") or "").strip()[:260]
    role = str(beat.get("role") or "").strip()
    shot_role = str(beat.get("shot_role") or "").strip()
    environment_family = str(beat.get("environment_family") or "").strip()
    hook_visual_rule = (
        "HOOK FRAME: make the first frame visually arresting but truthful to the exact topic. "
        "Show observable tension or a decisive action with stronger local subject contrast and close/medium framing; "
        "avoid generic establishing shots unrelated to that tension. "
        if role == "hook"
        else ""
    )
    reference_rule = (
        "Use input image 0 as the exact environment/style anchor; preserve its location, "
        "palette, practical lighting, lens language, textures, and recurring motif. "
        if with_reference
        else "Establish one distinctive coherent environment that can be reused later. "
    )
    core = (
        f"Natural photographic {orientation} frame, like an unpolished real-camera film still. "
        f"Scene: {scene}. {reference_rule}{hook_visual_rule}"
        f"Must visibly include: {must_have}. Specific meaning target: {meaning_target}. "
        f"Recurring motif: {motif}. "
        f"Story role: {role}. Editorial shot role: {shot_role}. "
        f"Environment family: {environment_family}. "
        f"Viewer intent: {viewer_intent}. "
        f"Avoid generic substitutes: {should_avoid}. "
        "Lived-in foreground, midground and background depth. "
        "One clear focal action; body/payoff stay restrained."
    )
    mandatory_tail = (
        "IMAGE ONLY: do not render any caption, title, subtitle, word, letter, Arabic text, or logo. "
        "If a screen or interface is required by the semantic cue, keep its shapes abstract and all copy illegible; "
        "otherwise avoid interface elements. "
        "Natural, low-saturation to moderate colors, soft contrast, neutral shadows, realistic material textures, "
        "slight photographic imperfections and fine grain. Window light or ordinary practical lamps only. "
        "Preserve real white balance; identity navy/gold belongs to graphics, never a global image tint. "
        "Use no HDR look, artificial glow, golden/orange cast, plastic sheen, artificial haze or neon. "
        "Keep the lower 25-30% quiet for later captions, without a drawn band or gradient. "
        "No identifiable faces; hands, back view, objects, or environment only. "
        "Do not assume Gulf or traditional dress or setting unless the beat itself requires it. "
        "Keep recurring characters, ordinary clothing, props and lighting consistent with the reference. "
        "No readable text, letters, logos, watermarks, collage, poster, split screen, fantasy glow, "
        "or exaggerated advertising look."
    )
    core = " ".join(core.split())
    mandatory_tail = " ".join(mandatory_tail.split())
    core_budget = max(0, 2048 - len(mandatory_tail) - 1)
    return (core[:core_budget].rstrip() + " " + mandatory_tail).strip()


def _pexels_file(video: Mapping[str, Any], *, portrait: bool) -> Mapping[str, Any] | None:
    files = [item for item in (video.get("video_files") or []) if isinstance(item, dict) and item.get("link")]
    if not files:
        return None

    def score(item: Mapping[str, Any]) -> tuple[int, int, int]:
        width, height = int(item.get("width") or 0), int(item.get("height") or 0)
        orientation = int((height > width) if portrait else (width >= height))
        pixels = width * height
        usable = int(pixels >= 640 * 360)
        target = (720 * 1280) if portrait else (1280 * 720)
        distance = -abs(pixels - target)
        return orientation, usable, distance

    return max(files, key=score)


def _short_visual_color_compatible(path: Path) -> tuple[bool, str | None]:
    """Reject only near-monochrome Short stock; leave normal footage to the existing grade."""
    try:
        from isco_video_agent.media.color import measure_color_stats
    except Exception:
        return True, None
    try:
        stats = measure_color_stats(Path(path))
    except Exception:
        return True, None
    saturation = float(stats.saturation_avg)
    if saturation < SHORT_MIN_COLOR_SATURATION_AVG:
        return False, f"short_near_monochrome saturation_avg={saturation:.2f}"
    return True, None


_STOCK_INTENT_DROP_TOKENS = frozenset({
    "cinematic", "warm", "neutral", "lighting", "light", "shot", "frame",
    "composition", "depth", "foreground", "background", "soft", "natural",
})


# Provider-aware retrieval stays deterministic and free: one semantic beat/query
# enters the stock layer, then each site's documented search shape gets a local
# representation of the SAME meaning. No extra model call, provider request, or
# new pipeline stage is introduced.
_PEXELS_QUERY_DROP_TOKENS = frozenset({
    "cinematic", "shot", "frame", "composition",
})
_COVERR_QUERY_DROP_TOKENS = _STOCK_INTENT_DROP_TOKENS | frozenset({
    "realistic", "documentary", "premium",
})
_PIXABAY_QUERY_DROP_TOKENS = _COVERR_QUERY_DROP_TOKENS | frozenset({
    "a", "an", "the", "of", "with", "at", "in", "on", "for", "to",
    "close", "up", "medium", "wide", "view",
})


def _bounded_provider_query_chars(value: str, limit: int) -> str:
    compact = " ".join(str(value or "").split()).strip()
    if len(compact) <= limit:
        return compact
    head = compact[:limit].rstrip()
    if " " in head:
        head = head.rsplit(" ", 1)[0].rstrip()
    return head or compact[:limit].rstrip()


def _provider_stock_query(query: str, provider: str) -> str:
    """Adapt one approved semantic query to each stock site's search surface.

    Pexels explicitly accepts natural broad/specific phrases, so it keeps the
    most descriptive wording. Coverr is tightened toward title/tag metadata.
    Pixabay's q field is a short search term capped at 100 characters, so it
    receives the most keyword-like form. Compaction only removes retrieval
    style/glue words; it never invents synonyms or new scene semantics.
    """
    raw = " ".join(str(query or "").split()).strip()
    if not raw:
        return ""

    name = str(provider or "").casefold()
    if name.startswith("pexels"):
        adapted = compact_searchable_visual_intent(
            raw,
            drop_tokens=_PEXELS_QUERY_DROP_TOKENS,
            max_words=16,
        )
        return _bounded_provider_query_chars(adapted or raw, 200)

    if name.startswith("coverr"):
        adapted = compact_searchable_visual_intent(
            raw,
            drop_tokens=_PIXABAY_QUERY_DROP_TOKENS | frozenset({"showing", "many", "small", "over"}),
            # Run 125's six-word truncation lost the target object "cup" from
            # "cluttered desk with empty coffee cup". Keep up to eight meaningful
            # tokens, still one Coverr search within the existing 160-char cap.
            max_words=8,
        )
        return _bounded_provider_query_chars(adapted or raw, 160)

    if name.startswith("pixabay"):
        adapted = compact_searchable_visual_intent(
            raw,
            drop_tokens=_PIXABAY_QUERY_DROP_TOKENS,
            max_words=8,
        )
        return _bounded_provider_query_chars(adapted or raw, 100)

    return _bounded_provider_query_chars(raw, 200)


def _specific_beat_stock_query(value: object) -> str:
    """Reuse the Beat's own English visual intent as the stock query when safe.

    This restores the simple #866 behavior: no new model call, no new search pass,
    and no semantic layer. Localized or overly vague/empty intent falls back to the
    dedicated stock_query_en authored in Planning.
    """
    return compact_searchable_visual_intent(
        value,
        drop_tokens=_STOCK_INTENT_DROP_TOKENS,
    )


# Keep retrieval semantic. Visual drama is judged by existing Visual QA/rendering,
# not by stuffing generic cinematic adjectives into the stock search.
HOOK_STOCK_RETRIEVAL_SUFFIX = "close up"


def _hook_stock_retrieval_query(query: str, beat: Mapping[str, Any]) -> str:
    """Strengthen only the hook retrieval without adding another provider request."""
    compact = " ".join(str(query or "").split()).strip()
    if str(beat.get("role") or "").strip() != "hook" or not compact:
        return compact
    lowered = compact.lower()
    missing = [word for word in HOOK_STOCK_RETRIEVAL_SUFFIX.split() if word not in lowered]
    return " ".join([compact, *missing])[:260].strip()


CHANNEL_STOCK_QUERY_SUFFIX = ""


def _channel_stock_query(query: str) -> str:
    """Keep provider search semantic; channel styling is enforced after acquisition.

    Historical searches appended ``warm neutral cinematic``. Provider docs and live
    retrieval showed those generic style words consume scarce query space without
    proving the action/state. The renderer already owns grade/composition, so stock
    search now preserves only the concrete scene semantics.
    """
    return " ".join(str(query or "").split()).strip()


def _stock_query_ladder(primary_query: str, beat: Mapping[str, Any]) -> tuple[str, ...]:
    """Return at most two meaning-preserving searches for one visual beat.

    The primary query is already the authoritative writer/shot-intent boundary, so
    preserve it verbatim apart from whitespace. Only a fallback alternate is locally
    compacted. Runtime evaluates the alternate lazily *after* the primary search fails.
    """
    primary = " ".join(str(primary_query or "").split()).strip()[:160]
    if not primary:
        return ()

    queries = [primary]
    seen = {" ".join(re.findall(r"[a-z0-9]+", primary.casefold()))}
    raw_alternates: list[object] = [beat.get("stock_query_alt_en")]
    if not str(beat.get("stock_query_alt_en") or "").strip():
        raw_alternates.extend(list(beat.get("semantic_must_have") or [])[:2])
        raw_alternates.append(beat.get("stock_query_en"))

    for raw in raw_alternates:
        compact = compact_searchable_visual_intent(
            raw,
            drop_tokens=_STOCK_INTENT_DROP_TOKENS,
            max_words=10,
        )
        if not compact:
            continue
        key = " ".join(re.findall(r"[a-z0-9]+", compact.casefold()))
        if not key or key in seen:
            continue
        queries.append(compact[:160])
        break
    return tuple(queries)


_STOCK_RANK_STOP_TOKENS = frozenset({
    "cinematic", "warm", "neutral", "natural", "practical", "light", "lighting",
    "close", "up", "wide", "shot", "frame", "strong", "focal", "contrast",
    "no", "face", "visible", "only", "soft", "depth", "dark", "bright",
    "the", "and", "with", "without", "for", "from", "into", "onto", "over",
    "under", "while", "then", "that", "this", "person", "people", "someone",
    "http", "https", "www", "com", "photo", "photos", "video", "videos",
    "pexels", "pixabay", "coverr",
})


def _stock_rank_tokens(value: str) -> set[str]:
    """Normalize ordinary inflections without turning metadata into visual proof."""
    tokens = set()
    for token in re.findall(r"[a-z]+", str(value or "").casefold()):
        if len(token) <= 2 or token in _STOCK_RANK_STOP_TOKENS:
            continue
        if token.endswith("ies") and len(token) > 4:
            token = token[:-3] + "y"
        elif token.endswith("s") and not token.endswith("ss") and len(token) > 3:
            token = token[:-1]
        if token.endswith("ing") and len(token) > 5:
            token = token[:-3]
            if len(token) > 2 and token[-1] == token[-2]:
                token = token[:-1]
        elif token.endswith("ed") and len(token) > 4:
            token = token[:-2]
        tokens.add(token.rstrip("e") if len(token) > 3 else token)
    return tokens


def _stock_metadata_context_conflict(query: str, metadata: str) -> bool:
    """Skip obviously off-topic stock metadata before download or extra Vision work.

    This is a conservative local ranking exclusion, NOT a semantic-pass verdict.
    Run 125 returned a vaccination-calendar photo for a generic productivity
    date, a grocery list for a task list, and a spinning toy for a key action.
    Use descriptions already returned by providers; unknown metadata passes
    through to the existing review/fallback path at zero extra cost.
    """
    intent = str(query or "").casefold()
    description = urllib.parse.unquote(str(metadata or "")).casefold()
    if re.search(r"\b(?:catwalk|runway|fashion model|fashion shoot|posing|seductive|bikini|swimwear|lingerie)\b", description):
        return True
    if not intent.strip() or not description.strip():
        return False

    # Run 131: a Pexels clip of someone covering ANOTHER person's eyes
    # matched a query for hesitation with hands on one's own face.
    # The literal title explicitly contradicts the intended action.
    if (re.search(r"\b(?:overwhelmed|confus\w*|hesitat\w*|indecis\w*|options?|choic\w*|decision)\b", intent)
            and re.search(r"\bcovering[- ]the[- ]eyes[- ]of[- ](?:a[- ])?(?:man|woman|person)\b", description)
            and not re.search(r"\bcovering[- ]the[- ]eyes[- ]of[- ](?:a[- ])?(?:man|woman|person)\b", intent)):
        return True

    medical = r"\b(?:vaccin\w*|syring\w*|inject\w*|medicin\w*|medicat\w*|pills?|hospital|pharmac\w*|immuniz\w*)\b"
    medical_intent = r"\b(?:health|medical|vaccin\w*|syring\w*|inject\w*|medicin\w*|medicat\w*|pills?|hospital|pharmac\w*|immuniz\w*|clinic|doctor|nurse|patient|treatment|therapy)\b"
    if re.search(medical, description) and not re.search(medical_intent, intent):
        return True

    task_list = bool(re.search(r"\b(?:to[ -]?do|tasks?|checklist|unfinished list)\b", intent))
    grocery = bool(re.search(r"\b(?:grocer\w*|shopping list|recipe list)\b", description))
    if task_list and grocery and not re.search(r"\b(?:grocer\w*|shopping|food|recipe)\b", intent):
        return True

    if (re.search(r"\bkeys?\b", intent)
            and re.search(r"\b(?:spinning top|toy top|fidget spinner)\b", description)
            and not re.search(r"\b(?:spinning top|toy top|fidget spinner)\b", intent)):
        return True

    if (re.search(r"\b(?:hands only|no face visible|hands? close[ -]?up)\b", intent)
            and re.search(r"\b(?:portrait|(?:woman|man|person)\b.{0,90}\b(?:gazing|looking)\b|gazing out (?:a |the )?window)", description)):
        return True
    # Local metadata exclusions: never use unrelated pet/travel pictures as
    # generic motivation B-roll. Explicit animal and travel topics remain valid.
    unrelated_families = (
        (r"\b(?:dogs?|pupp(?:y|ies)|cats?|kittens?|pets?|canine|feline|horses?|birds?|parrots?|hamsters?|rabbits?)\b",
         r"\b(?:dogs?|pupp(?:y|ies)|cats?|kittens?|pets?|animals?|canine|feline|horses?|birds?|parrots?|hamsters?|rabbits?)\b"),
        (r"\b(?:world map|travel map|geographic map|cartograph\w*|globe|passport|airport|airline|boarding pass|touris\w*|vacation|holiday trip|flight tickets?|travel tickets?)\b",
         r"\b(?:maps?|geograph\w*|globe|travel|journey|touris\w*|vacation|holiday|airport|flight|passport|boarding|airline|ticket|route)\b"),
    )
    for off_topic, intentional in unrelated_families:
        if re.search(off_topic, description) and not re.search(intentional, intent):
            return True
    # An ordinary walking query is not permission for catwalk/lifestyle footage.
    if (re.search(r"\b(?:scenic|landscape|aerial|drone|highway|traffic|mountain|waterfall|beach)\b", description)
            and not re.search(r"\b(?:landscape|aerial|drone|highway|traffic|mountain|waterfall|beach|nature|environment|travel)\b", intent)):
        return True
    return False


def _stock_metadata_semantic_score(query: str, metadata: str) -> float:
    """Content-word coverage from the same response; never a safety/QA verdict.

    Glue words and a shared laptop/desk must not saturate the score while the
    requested action/state is absent. Keep the full query denominator.
    """
    query_tokens = _stock_rank_tokens(query)
    if not query_tokens:
        return 0.0
    metadata_tokens = _stock_rank_tokens(metadata)
    matched = len(query_tokens & metadata_tokens)
    return matched / float(len(query_tokens))


def _stock_result_metadata(provider: str, item: Mapping[str, Any]) -> str:
    """Use descriptive fields already returned by this search, never another fetch."""
    if provider.startswith("pexels"):
        value = " ".join(str(item.get(key) or "") for key in ("alt", "url"))
    elif provider.startswith("pixabay"):
        value = " ".join(str(item.get(key) or "") for key in ("tags", "pageURL"))
    else:
        value = " ".join(
            str(item.get(key) or "")
            for key in ("title", "description", "tags", "search_keywords")
        )
    return urllib.parse.unquote(value)[:2400]



_STOCK_REVIEW_GENERIC_PROPS = frozenset({
    "desk", "table", "office", "room", "background", "wall", "chair", "hand",
    "hands", "computer", "laptop", "phone", "notebook", "paper", "pen",
    "cup", "coffee", "book", "window", "screen", "work", "working",
})


def _stock_review_semantic_fit(query: str, candidate: Mapping[str, Any]) -> bool:
    """Conservative *metadata* preflight for the owner's shortlist.

    A search hit, pretty frame, technical score or repeated prop does not prove
    narrative relevance. Require descriptive evidence of a distinctive part of
    this beat's observable search intent before spending a download/preview
    slot. Empty/uninformative metadata is NOT a positive match. This is NOT
    pixel-level validation; the owner still reviews the surviving frames.
    """
    description = str(candidate.get("retrieval_description") or "").strip()
    if not description or _stock_metadata_context_conflict(query, description):
        return False
    expected = _stock_rank_tokens(query)
    observed = _stock_rank_tokens(description)
    overlap = expected & observed
    if not expected or not overlap:
        return False
    distinctive = expected - _STOCK_REVIEW_GENERIC_PROPS
    if distinctive and not (distinctive & observed):
        return False
    # One generic shared noun in a longer instruction is weak evidence.
    if len(expected) >= 5 and len(overlap) < 2:
        return False
    return True

def _stock_candidate_rank_key(item: Mapping[str, Any]) -> tuple[float, float]:
    # Descriptive overlap orders the shortlist; it NEVER approves a visual.
    # Unknown metadata keeps stable provider ordering, with technical rank as tie-breaker.
    return (
        float(item.get("metadata_semantic_score") or 0.0),
        float(item.get("local_rank_score") or 0.0),
    )


def _stock_local_rank_score(
    *,
    index: int,
    count: int,
    width: int,
    height: int,
    duration: float,
    portrait: bool,
    query: str = "",
    metadata: str = "",
) -> float:
    """Rank one existing result page locally; no extra provider/search call."""
    count = max(1, int(count))
    provider_relevance = 1.0 - (max(0, int(index)) / count)
    semantic = _stock_metadata_semantic_score(query, metadata)
    orientation_ok = (height > width) if portrait else (width >= height)
    pixels = min(max(0, width * height), 1920 * 1080) / float(1920 * 1080)
    duration_fit = min(1.0, max(0.0, float(duration)) / 4.0)
    return (
        provider_relevance * 0.42
        + semantic * 0.23
        + (1.0 if orientation_ok else 0.0) * 0.15
        + pixels * 0.15
        + duration_fit * 0.05
    )


def _timeline_hook_end_seconds(output_dir: Path) -> float:
    path = Path(output_dir) / "timeline-first.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0.0
    rows = payload.get("identity_events") if isinstance(payload, Mapping) else None
    for row in rows or []:
        if isinstance(row, Mapping) and str(row.get("kind") or "") == "hook":
            try:
                return max(0.0, float(row.get("end") or 0.0))
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _enforce_short_hook_shot_cap(
    paths: list[Path],
    durations: list[float],
    section_ids: list[str] | None,
    *,
    hook_seconds: float,
) -> tuple[list[Path], list[float]]:
    """Fit the three authored s1 beats inside the measured Short hook.

    Identity time is NOT hook footage. The renderer fills identity windows
    separately; a section remainder must never be parked on the third shot.
    """
    if (
        hook_seconds <= 0
        or section_ids is None
        or len(paths) != len(durations)
        or len(paths) != len(section_ids)
        or len(paths) < 3
    ):
        return list(paths), list(durations)

    first_section = section_ids[0]
    if section_ids[:3] != [first_section, first_section, first_section]:
        return list(paths), list(durations)

    result_paths = list(paths)
    result_durations = list(durations)
    first_section_indexes: list[int] = []
    for index, section_id in enumerate(section_ids):
        if section_id != first_section:
            break
        first_section_indexes.append(index)
    if len(first_section_indexes) != 3:
        return result_paths, result_durations

    quick = min(
        SHORT_HOOK_MAX_SINGLE_SHOT_SECONDS,
        hook_seconds / 3.0,
    )
    if quick < SHORT_HOOK_THREE_SHOT_MIN_SECONDS:
        return result_paths, result_durations
    result_durations[0] = quick
    result_durations[1] = quick
    result_durations[2] = hook_seconds - (quick * 2.0)
    return result_paths, result_durations


def _diversify_recovery_candidates(
    ranked: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Spend the SAME recovery review slots across available stock providers.

    Run116 returned six results each from Pexels and Pixabay but ranked all
    three admitted alternatives from Pixabay. Keep the highest-ranked choice
    from each provider before reusing a provider; remaining candidates retain
    their original order to fill rejected/failed downloads. This never adds a
    search, download slot, model call, QA pass, or changes the safety gate.
    """
    if limit <= 1:
        return ranked
    varied: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in ranked:
        provider = str(candidate.get("provider") or "")
        if provider and provider not in seen and len(varied) < limit:
            varied.append(candidate)
            seen.add(provider)
        else:
            remaining.append(candidate)
    return varied + remaining


def _reuse_existing_visual_competitor(
    ranked_candidates: list[dict[str, Any]],
    prior_competitors: list[dict[str, Any]],
    *,
    used_assets: set[tuple[str, str]],
    limit: int,
) -> list[dict[str, Any]]:
    """Reuse one already-found cross-provider option within the SAME QA budget.

    The opening/payoff stock search can return a candidate from Pexels and one
    from Pixabay, but a metadata-only ranking keeps just one. Previously all
    the other results were thrown away and the final-cut recovery performed a
    second search. If the new shortlist is dominated by one provider, reserve
    ONE existing alternative-provider result as a candidate for the already
    existing Vision review (up to three total). Vision remains the sole judge
    of semantic fit, policy and safety.
    """
    if limit < 2 or not prior_competitors:
        return ranked_candidates
    top = ranked_candidates[:limit]
    providers = {str(row.get("provider") or "") for row in top if row.get("provider")}
    if len(providers) >= 2:
        return ranked_candidates
    for prior in sorted(prior_competitors, key=_stock_candidate_rank_key, reverse=True):
        provider = str(prior.get("provider") or "")
        asset_id = str(prior.get("asset_id") or "")
        if not provider or not asset_id or not prior.get("download_url"):
            continue
        if provider in providers or (provider, asset_id) in used_assets:
            continue
        if any(
            (provider, asset_id) == (str(row.get("provider") or ""), str(row.get("asset_id") or ""))
            for row in ranked_candidates
        ):
            continue
        # Never increase the number of review/download slots; the second-best
        # alternate yields one slot to an already-discovered different source.
        reused = dict(prior, recovery_shortlist_origin="initial_competitor")
        return (top[:1] + [reused] + ranked_candidates[1:]) if top else [reused]
    return ranked_candidates


class StockVisualSource:
    def __init__(
        self,
        *,
        query_normalizer: Callable[[str], str] | None = None,
        media_preflight: Callable[[Path], dict[str, Any] | None] | None = None,
        media_transform: Callable[[Path], Path] | None = None,
    ) -> None:
        self.events: list[dict[str, Any]] = []
        self._used: set[tuple[str, str]] = set()
        self.query_normalizer = query_normalizer
        self.media_preflight = media_preflight
        self.media_transform = media_transform
        self._coverr_search_calls = 0
        # Ephemeral shortlisted assets from the SAME production run, not a cache
        # across requests/resumes. Never store API URLs in the rights manifest.
        self._initial_visual_competitors: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def _event(
        self,
        provider: str,
        query: str,
        result: str,
        *,
        wire_attempted: bool,
        reason: str | None = None,
    ) -> None:
        self.events.append(
            {
                "timestamp": _utc_now(),
                "provider": provider,
                "query": query[:200],
                "result": result,
                "wire_attempted": wire_attempted,
                "reason": reason,
            }
        )

    def _coverr(self, query: str, *, portrait: bool) -> dict[str, Any] | None:
        semantic_query = query
        query = _provider_stock_query(query, "coverr")
        key = _read_secret("COVERR_API_KEY")
        if not key:
            self._event("coverr", query, "unavailable", wire_attempted=False, reason="missing_api_key")
            return None
        if self._coverr_search_calls >= COVERR_MAX_SEARCHES_PER_RUN:
            self._event(
                "coverr",
                query,
                "skipped",
                wire_attempted=False,
                reason="run_search_budget_exhausted",
            )
            return None
        self._coverr_search_calls += 1
        params = urllib.parse.urlencode(
            {
                "query": query[:160],
                "page_size": STOCK_PRIMARY_PAGE_SIZE,
                "sort": "popular",
                "urls": "true",
            }
        )
        try:
            body = _get_json(
                f"https://api.coverr.co/videos?{params}",
                headers={"Authorization": f"Bearer {key}"},
            )
            hits = [item for item in (body.get("hits") or []) if isinstance(item, dict)]
            ranked: list[tuple[float, dict[str, Any], str, tuple[str, str]]] = []
            count = max(1, len(hits))
            for index, hit in enumerate(hits):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("coverr", hit)):
                    continue
                asset_id = str(hit.get("id") or "").strip()
                identity = ("coverr", asset_id)
                if not asset_id or identity in self._used:
                    continue
                if bool(hit.get("is_ai") or hit.get("ai_generated")):
                    continue
                source_type = str(hit.get("source") or hit.get("type") or "").casefold()
                if source_type in {"ai", "generated", "ai_generated"}:
                    continue
                urls = hit.get("urls") or {}
                download_url = str(
                    (urls.get("mp4_download") if isinstance(urls, Mapping) else "")
                    or (urls.get("mp4") if isinstance(urls, Mapping) else "")
                    or ""
                ).strip()
                if not download_url:
                    continue
                width = int(hit.get("max_width") or 0)
                height = int(hit.get("max_height") or 0)
                if not width or not height:
                    vertical = bool(hit.get("is_vertical"))
                    width, height = ((1080, 1920) if vertical else (1920, 1080))
                metadata = " ".join(
                    [
                        str(hit.get("title") or ""),
                        str(hit.get("description") or ""),
                        " ".join(str(x) for x in (hit.get("tags") or []) if x),
                        " ".join(str(x) for x in (hit.get("search_keywords") or []) if x),
                    ]
                )
                score = _stock_local_rank_score(
                    index=index,
                    count=count,
                    width=width,
                    height=height,
                    duration=float(hit.get("duration") or 0.0),
                    portrait=portrait,
                    query=query,
                    metadata=metadata,
                )
                ranked.append((score, hit, download_url, identity))
            if ranked:
                score, hit, download_url, identity = max(
                    ranked,
                    key=lambda item: (
                        _stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("coverr", item[1])
                        ),
                        item[0],
                    ),
                )
                self._used.add(identity)
                self._event(
                    "coverr",
                    query,
                    "selected_ranked",
                    wire_attempted=True,
                    reason=f"score={score:.3f}",
                )
                return {
                    "provider": "coverr",
                    "asset_id": identity[1],
                    "download_url": download_url,
                    "source_url": str(hit.get("url") or "https://coverr.co"),
                    "creator": "Coverr",
                    "creator_url": "https://coverr.co",
                    "query": query,
                    "metadata_semantic_score": round(
                        _stock_metadata_semantic_score(semantic_query, _stock_result_metadata("coverr", hit)), 6
                    ),
                    "retrieval_description": _stock_result_metadata("coverr", hit),
                    "media_kind": "video",
                    "attribution_required": True,
                    "local_rank_score": round(float(score), 6),
                }
            self._event("coverr", query, "empty", wire_attempted=True)
        except Exception as exc:
            self._event(
                "coverr",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return None

    def _pexels_photo(self, query: str, *, portrait: bool) -> dict[str, Any] | None:
        semantic_query = query
        query = _provider_stock_query(query, "pexels_photo")
        key = _read_secret("PEXELS_API_KEY")
        if not key:
            self._event("pexels_photo", query, "unavailable", wire_attempted=False, reason="missing_api_key")
            return None
        params = urllib.parse.urlencode(
            {
                "query": query[:200],
                "orientation": "portrait" if portrait else "landscape",
                "size": "large",
                "per_page": STOCK_PRIMARY_PAGE_SIZE,
                "locale": "en-US",
            }
        )
        try:
            body = _get_json(
                f"https://api.pexels.com/v1/search?{params}",
                headers={"Authorization": key},
            )
            photos = [item for item in (body.get("photos") or []) if isinstance(item, dict)]
            ranked: list[tuple[float, dict[str, Any], str, tuple[str, str]]] = []
            count = max(1, len(photos))
            for index, photo in enumerate(photos):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("pexels_photo", photo)):
                    continue
                identity = ("pexels_photo", str(photo.get("id") or ""))
                if not identity[1] or identity in self._used:
                    continue
                src = photo.get("src") or {}
                if not isinstance(src, Mapping):
                    continue
                image_url = str(
                    src.get("large2x")
                    or src.get("large")
                    or src.get("portrait" if portrait else "landscape")
                    or src.get("original")
                    or ""
                ).strip()
                if not image_url:
                    continue
                width = int(photo.get("width") or 0)
                height = int(photo.get("height") or 0)
                score = _stock_local_rank_score(
                    index=index,
                    count=count,
                    width=width,
                    height=height,
                    duration=4.0,
                    portrait=portrait,
                    query=query,
                    metadata=" ".join(
                        [str(photo.get("alt") or ""), str(photo.get("url") or "")]
                    ),
                )
                ranked.append((score, photo, image_url, identity))
            if ranked:
                score, photo, image_url, identity = max(
                    ranked,
                    key=lambda item: (
                        _stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("pexels_photo", item[1])
                        ),
                        item[0],
                    ),
                )
                self._used.add(identity)
                self._event(
                    "pexels_photo",
                    query,
                    "selected_ranked",
                    wire_attempted=True,
                    reason=f"score={score:.3f}",
                )
                return {
                    "provider": "pexels",
                    "asset_id": identity[1],
                    "download_url": image_url,
                    "source_url": str(photo.get("url") or ""),
                    "creator": str(photo.get("photographer") or ""),
                    "creator_url": str(photo.get("photographer_url") or ""),
                    "query": query,
                    "metadata_semantic_score": round(
                        _stock_metadata_semantic_score(semantic_query, _stock_result_metadata("pexels_photo", photo)), 6
                    ),
                    "retrieval_description": _stock_result_metadata("pexels_photo", photo),
                    "media_kind": "photo",
                    "local_rank_score": round(float(score), 6),
                }
            self._event("pexels_photo", query, "empty", wire_attempted=True)
        except Exception as exc:
            self._event(
                "pexels_photo",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return None

    def _pixabay_photo(self, query: str, *, portrait: bool) -> dict[str, Any] | None:
        semantic_query = query
        query = _provider_stock_query(query, "pixabay_photo")
        key = _read_secret("PIXABAY_API_KEY")
        if not key:
            self._event("pixabay_photo", query, "unavailable", wire_attempted=False, reason="missing_api_key")
            return None
        params = urllib.parse.urlencode(
            {
                "key": key,
                "q": query[:100],
                "image_type": "photo",
                "orientation": "vertical" if portrait else "horizontal",
                "safesearch": "true",
                "order": "popular",
                "per_page": STOCK_PRIMARY_PAGE_SIZE,
            }
        )
        try:
            body = _get_json(f"https://pixabay.com/api/?{params}")
            hits = [item for item in (body.get("hits") or []) if isinstance(item, dict)]
            ranked: list[tuple[float, dict[str, Any], str, tuple[str, str]]] = []
            count = max(1, len(hits))
            for index, hit in enumerate(hits):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("pixabay_photo", hit)):
                    continue
                identity = ("pixabay_photo", str(hit.get("id") or ""))
                if not identity[1] or identity in self._used:
                    continue
                image_url = str(
                    hit.get("largeImageURL")
                    or hit.get("webformatURL")
                    or hit.get("previewURL")
                    or ""
                ).strip()
                if not image_url:
                    continue
                score = _stock_local_rank_score(
                    index=index,
                    count=count,
                    width=int(hit.get("imageWidth") or hit.get("webformatWidth") or 0),
                    height=int(hit.get("imageHeight") or hit.get("webformatHeight") or 0),
                    duration=4.0,
                    portrait=portrait,
                    query=query,
                    metadata=" ".join(
                        [str(hit.get("tags") or ""), str(hit.get("pageURL") or "")]
                    ),
                )
                ranked.append((score, hit, image_url, identity))
            if ranked:
                score, hit, image_url, identity = max(
                    ranked,
                    key=lambda item: (
                        _stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("pixabay_photo", item[1])
                        ),
                        item[0],
                    ),
                )
                self._used.add(identity)
                self._event(
                    "pixabay_photo",
                    query,
                    "selected_ranked",
                    wire_attempted=True,
                    reason=f"score={score:.3f}",
                )
                return {
                    "provider": "pixabay",
                    "asset_id": identity[1],
                    "download_url": image_url,
                    "source_url": str(hit.get("pageURL") or ""),
                    "creator": str(hit.get("user") or ""),
                    "creator_url": "",
                    "query": query,
                    "metadata_semantic_score": round(
                        _stock_metadata_semantic_score(semantic_query, _stock_result_metadata("pixabay_photo", hit)), 6
                    ),
                    "retrieval_description": _stock_result_metadata("pixabay_photo", hit),
                    "media_kind": "photo",
                    "local_rank_score": round(float(score), 6),
                }
            self._event("pixabay_photo", query, "empty", wire_attempted=True)
        except Exception as exc:
            self._event(
                "pixabay_photo",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return None

    def _pexels(self, query: str, *, portrait: bool) -> dict[str, Any] | None:
        semantic_query = query
        query = _provider_stock_query(query, "pexels")
        key = _read_secret("PEXELS_API_KEY")
        if not key:
            self._event("pexels", query, "unavailable", wire_attempted=False, reason="missing_api_key")
            return None
        params = urllib.parse.urlencode(
            {
                "query": query[:200],
                "orientation": "portrait" if portrait else "landscape",
                "size": "medium",
                "per_page": 12,
                "locale": "en-US",
            }
        )
        try:
            body = _get_json(
                f"https://api.pexels.com/v1/videos/search?{params}",
                headers={"Authorization": key},
            )
            videos = [item for item in (body.get("videos") or []) if isinstance(item, dict)]
            ranked: list[tuple[float, dict[str, Any], Mapping[str, Any], tuple[str, str]]] = []
            count = max(1, len(videos))
            for index, video in enumerate(videos):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("pexels", video)):
                    continue
                identity = ("pexels", str(video.get("id") or ""))
                selected = _pexels_file(video, portrait=portrait)
                if identity in self._used or selected is None:
                    continue
                width = int(selected.get("width") or 0)
                height = int(selected.get("height") or 0)
                duration = float(video.get("duration") or 0.0)
                ranked.append((
                    _stock_local_rank_score(
                        index=index,
                        count=count,
                        width=width,
                        height=height,
                        duration=duration,
                        portrait=portrait,
                        query=query,
                        metadata=str(video.get("url") or ""),
                    ),
                    video,
                    selected,
                    identity,
                ))
            if ranked:
                score, video, selected, identity = max(
                    ranked,
                    key=lambda item: (
                        _stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("pexels", item[1])
                        ),
                        item[0],
                    ),
                )
                self._used.add(identity)
                self._event("pexels", query, "selected_ranked", wire_attempted=True)
                user = video.get("user") or {}
                return {
                    "provider": "pexels",
                    "asset_id": identity[1],
                    "download_url": str(selected.get("link")),
                    "source_url": str(video.get("url") or ""),
                    "creator": str(user.get("name") or ""),
                    "creator_url": str(user.get("url") or ""),
                    "query": query,
                    "metadata_semantic_score": round(
                        _stock_metadata_semantic_score(semantic_query, _stock_result_metadata("pexels", video)), 6
                    ),
                    "retrieval_description": _stock_result_metadata("pexels", video),
                    "local_rank_score": round(float(score), 6),
                }
            self._event("pexels", query, "empty", wire_attempted=True)
        except Exception as exc:
            self._event(
                "pexels",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return None

    def _pixabay(self, query: str, *, portrait: bool) -> dict[str, Any] | None:
        semantic_query = query
        query = _provider_stock_query(query, "pixabay")
        key = _read_secret("PIXABAY_API_KEY")
        if not key:
            self._event("pixabay", query, "unavailable", wire_attempted=False, reason="missing_api_key")
            return None
        params = urllib.parse.urlencode(
            {
                "key": key,
                "q": query[:100],
                "video_type": "film",
                "safesearch": "true",
                "per_page": 12,
            }
        )
        try:
            body = _get_json(f"https://pixabay.com/api/videos/?{params}")
            hits = [item for item in (body.get("hits") or []) if isinstance(item, dict)]
            ranked: list[tuple[float, dict[str, Any], Mapping[str, Any], tuple[str, str]]] = []
            count = max(1, len(hits))
            for index, hit in enumerate(hits):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("pixabay", hit)):
                    continue
                identity = ("pixabay", str(hit.get("id") or ""))
                if identity in self._used:
                    continue
                variants = hit.get("videos") or {}
                candidates = [
                    item
                    for name in ("medium", "small", "large", "tiny")
                    for item in [variants.get(name) if isinstance(variants, dict) else None]
                    if isinstance(item, dict) and item.get("url")
                ]
                if not candidates:
                    continue
                selected = max(
                    candidates,
                    key=lambda item: _stock_local_rank_score(
                        index=index,
                        count=count,
                        width=int(item.get("width") or 0),
                        height=int(item.get("height") or 0),
                        duration=float(hit.get("duration") or 0.0),
                        portrait=portrait,
                    ),
                )
                ranked.append((
                    _stock_local_rank_score(
                        index=index,
                        count=count,
                        width=int(selected.get("width") or 0),
                        height=int(selected.get("height") or 0),
                        duration=float(hit.get("duration") or 0.0),
                        portrait=portrait,
                        query=query,
                        metadata=" ".join(
                            str(item or "")
                            for item in (hit.get("tags"), hit.get("pageURL"))
                        ),
                    ),
                    hit,
                    selected,
                    identity,
                ))
            if ranked:
                score, hit, selected, identity = max(
                    ranked,
                    key=lambda item: (
                        _stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("pixabay", item[1])
                        ),
                        item[0],
                    ),
                )
                self._used.add(identity)
                self._event("pixabay", query, "selected_ranked", wire_attempted=True)
                return {
                    "provider": "pixabay",
                    "asset_id": identity[1],
                    "download_url": str(selected.get("url")),
                    "source_url": str(hit.get("pageURL") or ""),
                    "creator": str(hit.get("user") or ""),
                    "creator_url": "",
                    "query": query,
                    "metadata_semantic_score": round(
                        _stock_metadata_semantic_score(semantic_query, _stock_result_metadata("pixabay", hit)), 6
                    ),
                    "retrieval_description": _stock_result_metadata("pixabay", hit),
                    "local_rank_score": round(float(score), 6),
                }
            self._event("pixabay", query, "empty", wire_attempted=True)
        except Exception as exc:
            self._event(
                "pixabay",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return None

    def acquire(
        self,
        plan: Mapping[str, Any],
        output_dir: Path,
        fmt: str,
        max_visuals: int,
        section_estimated_seconds: Mapping[str, float] | None = None,
    ) -> tuple[list[Path], list[dict[str, Any]]]:
        output_dir.mkdir(parents=True, exist_ok=True)
        portrait = fmt in {"moment", "story", "short"}
        self._initial_visual_competitors.clear()
        clips: list[Path] = []
        rights: list[dict[str, Any]] = []
        sections = list(plan.get("sections") or [])[: max(1, int(max_visuals))]

        # One provider-backed visual per semantic beat. The beat list is shared by
        # long and short formats and is produced during Planning. The current
        # section_estimated_seconds input is intentionally ignored for scene count;
        # it is retained in the method signature only for Phase-A compatibility and
        # later render-time allocation.
        del section_estimated_seconds
        section_by_id = {
            str(section.get("id") or ""): section
            for section in sections
            if isinstance(section, Mapping)
        }
        raw_story = plan.get("visual_story")
        raw_beats = (
            list(raw_story.get("beats") or [])
            if isinstance(raw_story, Mapping)
            else []
        )
        beats: list[dict[str, Any]] = []
        section_beat_counts: dict[str, int] = {}
        for index, raw_beat in enumerate(raw_beats, start=1):
            if not isinstance(raw_beat, Mapping):
                continue
            section_id = str(raw_beat.get("section_id") or "").strip()
            if section_id not in section_by_id:
                continue
            section = section_by_id[section_id]
            shot_intent = str(raw_beat.get("shot_intent") or "").strip()
            if not shot_intent:
                shot_intent = str(section.get("visual_query_en") or "").strip()

            beat_ordinal = section_beat_counts.get(section_id, 0)
            primary_query = str(section.get("visual_query_en") or "").strip()
            alternate_query = str(section.get("visual_query_alt_en") or "").strip()
            fallback_query = (
                alternate_query
                if beat_ordinal % 2 == 1 and alternate_query
                else primary_query
            )
            section_beat_counts[section_id] = beat_ordinal + 1

            # Fresh Phase-B stories own one retrieval query per semantic beat.
            # Old resumable artifacts without that field retain the latest
            # English-intent/section-query fallback instead of regressing to
            # localized text at the stock-provider boundary.
            stock_query_en = str(raw_beat.get("stock_query_en") or "").strip()
            if not stock_query_en:
                normalized_intent = " ".join(shot_intent.split()).strip()
                stock_query_en = (
                    normalized_intent
                    if normalized_intent
                    and normalized_intent.isascii()
                    and any(char.isalpha() for char in normalized_intent)
                    else fallback_query
                )
            if not stock_query_en:
                continue

            beats.append(
                {
                    "id": str(raw_beat.get("id") or f"b{index}").strip(),
                    "section_id": section_id,
                    "viewer_intent": str(raw_beat.get("viewer_intent") or "").strip(),
                    "meaning_target": str(raw_beat.get("meaning_target") or raw_beat.get("viewer_intent") or "").strip(),
                    "semantic_must_have": list(raw_beat.get("semantic_must_have") or []),
                    "semantic_should_avoid": list(raw_beat.get("semantic_should_avoid") or []),
                    "shot_intent": shot_intent,
                    "stock_query_en": stock_query_en,
                    "stock_query_alt_en": str(raw_beat.get("stock_query_alt_en") or "").strip(),
                    "writer_anchor_ar": str(raw_beat.get("writer_anchor_ar") or "").strip(),
                    "role": str(raw_beat.get("role") or "").strip(),
                    "source_preference": str(
                        raw_beat.get("source_preference") or "stock_motion"
                    ).strip(),
                    "shot_role": str(raw_beat.get("shot_role") or "").strip(),
                    "environment_family": str(raw_beat.get("environment_family") or "").strip(),
                    "hold_reason": str(raw_beat.get("hold_reason") or "").strip(),
                    "pause_intent": str(raw_beat.get("pause_intent") or "").strip(),
                    "audio_energy": str(raw_beat.get("audio_energy") or "").strip(),
                }
            )

        # Compatibility path for old plans/tests that predate visual-story.json:
        # exactly one semantic beat per section, never duration-derived splitting.
        if not beats:
            for index, section in enumerate(sections, start=1):
                beats.append(
                    {
                        "id": f"b{index}",
                        "section_id": str(section.get("id") or ""),
                        "viewer_intent": str(section.get("purpose") or "").strip(),
                        "shot_intent": str(section.get("visual_query_en") or "").strip(),
                        "stock_query_en": str(section.get("visual_query_en") or "").strip(),
                        "source_preference": "stock_motion",
                    }
                )

        # A first Film/Podcast/Short section may also contain the first spoken answer.
        # Its post-identity content needs a separate source, never a replayed hook.
        from .simple_mode import is_simple_mode
        if is_simple_mode() and fmt in {"film", "podcast", "short"}:
            try:
                timeline = json.loads((output_dir.parent / "timeline-first.json").read_text(encoding="utf-8"))
                script = json.loads((output_dir.parent / "script.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                timeline, script = {}, {}
            topic = next((e for e in timeline.get("identity_events", []) if e.get("kind") == "topic"), {})
            for section in timeline.get("section_events", [])[:1]:
                sid = str(section.get("section_id"))
                if (topic and float(section["end"]) > float(topic["start"])
                        and not any(b["section_id"] == sid and b.get("role") != "hook" for b in beats)):
                    from .identity_sequence import PRAYER_SENTENCE
                    text = next((str(s.get("narration") or "") for s in script.get("sections", []) if s.get("id") == sid), "")
                    answer = text.split(PRAYER_SENTENCE, 1)[-1].strip()
                    # Give the Short reviewer a real, section-grounded alternative
                    # for the spoken answer. Automatic production still uses the
                    # existing local fallback for this window when left unchanged.
                    section_visual = section_by_id.get(sid, {})
                    answer_query = str(
                        section_visual.get("visual_query_alt_en")
                        or section_visual.get("visual_query_en")
                        or ""
                    ).strip()
                    answer_alt = str(section_visual.get("visual_query_en") or "").strip()
                    beat = {"id": f"{sid}-topic", "section_id": sid, "role": "body",
                            "viewer_intent": answer, "meaning_target": answer, "writer_anchor_ar": answer,
                            "shot_intent": answer_query, "stock_query_en": answer_query,
                            "stock_query_alt_en": answer_alt, "source_preference": "stock_motion",
                            "hold_reason": "idea_continues", "environment_family": "local_symbolic",
                            "_local_content_window": True}
                    # A 30-scene approved Film must not silently become 31
                    # when an extra post-prayer source is synthesized.
                    if len(beats) < max(1, int(max_visuals)):
                        insertion = max((i for i, b in enumerate(beats) if b["section_id"] == sid), default=-1) + 1
                        beats.insert(insertion, beat)
                    else:
                        self._event("visual_planning", answer_query, "extra_beat_skipped",
                                    wire_attempted=False, reason="max_visuals_scene_capacity")

        ai_hook_reference: Path | None = None
        ai_route_available = True
        ai_fallbacks_used = [0]
        # Bound the automatic stock-search tail. Exact editor-pinned URLs retain
        # their existing direct-fetch route; only open-ended discovery is capped.
        stock_search_deadline = (
            time.monotonic() + 900.0
            if fmt == "film" and is_simple_mode() else float("inf")
        )

        def _admit_stock_candidate(
            candidate: dict[str, Any],
            query: str,
            section_id: str,
            beat: Mapping[str, Any],
            *,
            auxiliary: bool,
            as_still: bool,
            query_variant_index: int,
            human: bool = False,
        ) -> bool:
            provider = str(candidate.get("provider") or "unknown")
            beat_id = str(beat.get("id") or f"b{len(clips) + 1}")
            destination = output_dir / f"visual-{len(clips) + 1:02d}.mp4"
            still_source: Path | None = None
            try:
                if as_still:
                    still_dir = output_dir / ".stock-stills"
                    still_dir.mkdir(parents=True, exist_ok=True)
                    safe_provider = re.sub(r"[^a-z0-9_-]+", "-", provider.casefold())[:24] or "stock"
                    safe_asset = re.sub(
                        r"[^A-Za-z0-9_-]+",
                        "-",
                        str(candidate.get("asset_id") or beat_id),
                    )[:48] or beat_id
                    still_source = still_dir / f"{beat_id}-{safe_provider}-{safe_asset}.jpg"
                    _download_media(str(candidate["download_url"]), still_source)
                    _render_ai_still(still_source, destination, fmt=fmt)
                else:
                    _download_media(str(candidate["download_url"]), destination)

                if self.media_preflight is not None:
                    blocked = self.media_preflight(destination)
                    if blocked is not None:
                        self._event(
                            provider,
                            query,
                            "security_blocked",
                            wire_attempted=False,
                            reason=str(
                                blocked.get("local_media_rejection")
                                or "security_v1_block"
                            )[:80],
                        )
                        destination.unlink(missing_ok=True)
                        return False
                if fmt == "short" and not human:
                    # The owner's explicit pick is honoured; only automatic picks
                    # are filtered by the palette heuristic.
                    color_ok, color_reason = _short_visual_color_compatible(destination)
                    if not color_ok:
                        self._event(
                            provider,
                            query,
                            "color_rejected",
                            wire_attempted=False,
                            reason=color_reason,
                        )
                        destination.unlink(missing_ok=True)
                        return False
                if self.media_transform is not None:
                    destination = Path(self.media_transform(destination))
            except Exception as exc:
                destination.unlink(missing_ok=True)
                self._event(
                    provider,
                    query,
                    "download_failed" if not as_still else "still_prepare_failed",
                    wire_attempted=True,
                    reason=str(exc)[:80],
                )
                return False
            finally:
                if still_source is not None:
                    still_source.unlink(missing_ok=True)

            admitted = {
                key: value
                for key, value in candidate.items()
                if key != "download_url"
            }
            admitted["local_file"] = destination.name
            admitted["section_id"] = section_id
            admitted["beat_id"] = beat_id
            admitted["viewer_intent"] = str(beat.get("viewer_intent") or "")
            admitted["meaning_target"] = str(
                beat.get("meaning_target") or beat.get("viewer_intent") or ""
            )
            admitted["semantic_must_have"] = list(beat.get("semantic_must_have") or [])
            admitted["semantic_should_avoid"] = list(beat.get("semantic_should_avoid") or [])
            admitted["shot_intent"] = str(beat.get("shot_intent") or query)
            admitted["writer_anchor_ar"] = str(beat.get("writer_anchor_ar") or "")
            admitted["display_text_ar"] = str(beat.get("display_text_ar") or "")
            admitted["role"] = str(beat.get("role") or "")
            admitted["source_preference"] = str(
                beat.get("source_preference") or "stock_motion"
            )
            admitted["source_actual"] = "stock_still" if as_still else "stock_motion"
            admitted["shot_role"] = str(beat.get("shot_role") or "")
            admitted["environment_family"] = str(beat.get("environment_family") or "")
            admitted["hold_reason"] = str(beat.get("hold_reason") or "")
            admitted["pause_intent"] = str(beat.get("pause_intent") or "")
            admitted["audio_energy"] = str(beat.get("audio_energy") or "")
            admitted["query_variant_index"] = int(query_variant_index)
            admitted["query_evolution_used"] = bool(query_variant_index)
            if human:
                admitted["human_choice"] = "candidate"
            if auxiliary:
                admitted["pacing_auxiliary"] = True
                admitted["story_beat_auxiliary"] = True
            clips.append(destination)
            rights.append(admitted)
            return True

        def _try_stock_kind(
            queries: tuple[str, ...],
            section_id: str,
            beat: Mapping[str, Any],
            *,
            auxiliary: bool,
            as_still: bool,
            prepare_query: Callable[[str], str],
        ) -> bool:
            finders = (
                (self._pexels_photo, self._pixabay_photo)
                if as_still
                else (self._coverr, self._pexels, self._pixabay)
            )
            role = str(beat.get("role") or "body").strip().casefold()
            competitive_motion = not as_still and role in {"hook", "payoff"}

            for query_variant_index, raw_query in enumerate(queries):
                if time.monotonic() >= stock_search_deadline:
                    self._event("stock_search", str(raw_query), "budget_exhausted",
                                wire_attempted=False, reason="simple_film_900s_total")
                    return False
                query = prepare_query(raw_query)
                if not query:
                    continue

                if competitive_motion:
                    # Spend the extra provider calls only on the two editorially
                    # critical beats. Each provider still ranks its own page locally;
                    # then the three winners compete on the same bounded local score.
                    candidates: list[dict[str, Any]] = []
                    for finder in finders:
                        if time.monotonic() >= stock_search_deadline:
                            return False
                        candidate = finder(query, portrait=portrait)
                        if candidate is not None:
                            candidates.append(candidate)

                    ranked_candidates = sorted(
                        candidates,
                        key=_stock_candidate_rank_key,
                        reverse=True,
                    )
                    identities = {
                        (
                            str(candidate.get("provider") or ""),
                            str(candidate.get("asset_id") or ""),
                        )
                        for candidate in ranked_candidates
                        if str(candidate.get("provider") or "")
                        and str(candidate.get("asset_id") or "")
                    }
                    # Provider helpers reserve their page winner immediately. Keep
                    # failed admissions reserved so an alternate query cannot retry a
                    # bad download/security failure. If another provider wins, release
                    # only the untried healthy losers for later beats.
                    self._used.update(identities)
                    failed_identities: set[tuple[str, str]] = set()
                    for candidate in ranked_candidates:
                        identity = (
                            str(candidate.get("provider") or ""),
                            str(candidate.get("asset_id") or ""),
                        )
                        candidate["provider_competition_used"] = True
                        candidate["provider_competition_count"] = len(ranked_candidates)
                        if _admit_stock_candidate(
                            candidate,
                            query,
                            section_id,
                            beat,
                            auxiliary=auxiliary,
                            as_still=False,
                            query_variant_index=query_variant_index,
                        ):
                            for other_identity in identities:
                                if (
                                    other_identity != identity
                                    and other_identity not in failed_identities
                                ):
                                    self._used.discard(other_identity)
                            # Keep unused competitors from this SAME query in
                            # memory for the final-cut proof check. They are not
                            # accepted here; Vision decides if recovery is needed.
                            self._initial_visual_competitors[
                                (section_id, str(beat.get("id") or ""))
                            ] = [
                                dict(other) for other in ranked_candidates
                                if other is not candidate
                                and (
                                    str(other.get("provider") or ""),
                                    str(other.get("asset_id") or ""),
                                ) not in failed_identities
                            ]
                            self._event(
                                str(candidate.get("provider") or "unknown"),
                                query,
                                "critical_provider_competition_winner",
                                wire_attempted=False,
                                reason=(
                                    f"role={role};candidates={len(ranked_candidates)};"
                                    f"score={float(candidate.get('local_rank_score') or -1.0):.3f}"
                                ),
                            )
                            return True
                        if identity[0] and identity[1]:
                            failed_identities.add(identity)
                    continue

                # Body/still beats keep the low-cost sequential policy.
                for finder in finders:
                    if time.monotonic() >= stock_search_deadline:
                        return False
                    candidate = finder(query, portrait=portrait)
                    if candidate is None:
                        continue
                    candidate["provider_competition_used"] = False
                    if _admit_stock_candidate(
                        candidate,
                        query,
                        section_id,
                        beat,
                        auxiliary=auxiliary,
                        as_still=as_still,
                        query_variant_index=query_variant_index,
                    ):
                        return True
            return False

        def _acquire_one(
            queries: tuple[str, ...],
            section_id: str,
            beat: Mapping[str, Any],
            *,
            auxiliary: bool,
        ) -> bool:
            nonlocal ai_hook_reference, ai_route_available
            if not queries:
                return False
            query = queries[0]
            prepared_cache: dict[str, str] = {}

            def _prepare_query(raw_query: str) -> str:
                raw_key = " ".join(str(raw_query or "").split()).strip()
                if raw_key in prepared_cache:
                    return prepared_cache[raw_key]
                prepared = _hook_stock_retrieval_query(raw_key, beat)
                if self.query_normalizer is not None and prepared:
                    prepared = self.query_normalizer(prepared)
                prepared = _channel_stock_query(prepared)
                prepared_cache[raw_key] = prepared
                return prepared

            preference = effective_preference(beat, fmt)
            ai_fallback_pass = bool(beat.get("_ai_fallback_pass"))
            if ai_fallback_pass:
                preference = "ai_still"
            wants_ai = preference == "ai_still"
            if wants_ai and ai_route_available:
                # AI is an optional visual anchor, never a required dependency.
                # The provider module proves zero-cost eligibility before inference.
                from clean_v2.ai_still import (
                    CloudflareAIStillUnavailable,
                    generate_cloudflare_ai_still,
                )

                beat_id = str(beat.get("id") or f"b{len(clips) + 1}")
                still_dir = output_dir / ".ai-stills"
                still = still_dir / f"{beat_id}.image"
                destination = output_dir / f"visual-{len(clips) + 1:02d}.mp4"
                prompt = _ai_still_prompt(
                    raw_story if isinstance(raw_story, Mapping) else {},
                    beat,
                    fmt=fmt,
                    with_reference=(
                        str(beat.get("role") or "") == "payoff"
                        and ai_hook_reference is not None
                    ),
                )
                try:
                    provenance = generate_cloudflare_ai_still(
                        prompt=prompt,
                        destination=still,
                        fmt=fmt,
                        reference=(
                            ai_hook_reference
                            if str(beat.get("role") or "") == "payoff"
                            else None
                        ),
                    )
                    _render_ai_still(still, destination, fmt=fmt)
                    if self.media_preflight is not None:
                        blocked = self.media_preflight(destination)
                        if blocked is not None:
                            raise CloudflareAIStillUnavailable(
                                "security_v1_block:"
                                + str(
                                    blocked.get("local_media_rejection")
                                    or "security_v1_block"
                                )[:80]
                            )
                    if fmt == "short":
                        color_ok, color_reason = _short_visual_color_compatible(
                            destination
                        )
                        if not color_ok:
                            raise CloudflareAIStillUnavailable(
                                f"short_color_rejected:{color_reason}"
                            )
                    if self.media_transform is not None:
                        destination = Path(self.media_transform(destination))
                    next_hook_reference = ai_hook_reference
                    if (
                        str(beat.get("role") or "") == "hook"
                        and next_hook_reference is None
                    ):
                        next_hook_reference = _prepare_ai_reference(
                            still, still_dir / "hook-continuity-reference.jpg"
                        )
                except Exception as exc:
                    # One unavailable free AI route must never block production.
                    # Disable later AI attempts for this run and fall back to real media.
                    ai_route_available = False
                    destination.unlink(missing_ok=True)
                    still.unlink(missing_ok=True)
                    reason = str(exc)
                    local_failure = any(
                        marker in reason
                        for marker in (
                            "feature_flag_disabled",
                            "credentials_unavailable",
                            "account_id_malformed",
                            "prompt_invalid",
                            "format_unsupported",
                        )
                    )
                    self._event(
                        "cloudflare_workers_ai",
                        query,
                        "fallback_to_stock",
                        wire_attempted=not local_failure,
                        reason=reason[:120],
                    )
                else:
                    ai_hook_reference = next_hook_reference
                    candidate = {
                        "provider": "cloudflare_workers_ai",
                        "asset_id": (
                            f"ai-{beat_id}-"
                            f"{str(provenance.get('prompt_sha256') or '')[:16]}"
                        ),
                        "source_url": provenance.get("source_url"),
                        "creator": "Isco Clean V2 / FLUX.2 Klein 4B",
                        "creator_url": provenance.get("source_url"),
                        "query": query,
                        "local_file": destination.name,
                        "section_id": section_id,
                        "beat_id": beat_id,
                        "viewer_intent": str(beat.get("viewer_intent") or ""),
                        "shot_intent": str(beat.get("shot_intent") or query),
                        "writer_anchor_ar": str(beat.get("writer_anchor_ar") or ""),
                        "display_text_ar": str(beat.get("display_text_ar") or ""),
                        "role": str(beat.get("role") or ""),
                        "source_preference": "ai_still",
                        "source_actual": "ai_still",
                        **({"source_policy": "ai_fallback_after_stock"} if ai_fallback_pass else {}),
                        "shot_role": str(beat.get("shot_role") or ""),
                        "environment_family": str(beat.get("environment_family") or ""),
                        "hold_reason": str(beat.get("hold_reason") or ""),
                        "pause_intent": str(beat.get("pause_intent") or ""),
                        "audio_energy": str(beat.get("audio_energy") or ""),
                        "ai_generated": True,
                        "ai_provenance": dict(provenance),
                        "query_variant_index": 0,
                        "query_evolution_used": False,
                    }
                    if auxiliary:
                        candidate["pacing_auxiliary"] = True
                        candidate["story_beat_auxiliary"] = True
                    clips.append(destination)
                    rights.append(candidate)
                    self._event(
                        "cloudflare_workers_ai",
                        query,
                        "selected",
                        wire_attempted=True,
                    )
                    return True
            elif wants_ai:
                self._event(
                    "cloudflare_workers_ai",
                    query,
                    "fallback_to_stock",
                    wire_attempted=False,
                    reason="ai_route_disabled_after_prior_failure",
                )

            if ai_fallback_pass:
                return False  # the AI fallback failed; stock was already exhausted

            # Real-media policy: Coverr is the first motion library. A beat that
            # explicitly asks for a photographic still (or an unavailable AI still)
            # tries Pexels/Pixabay photos first. Motion beats exhaust the two bounded
            # query variants before falling back to a real photo.
            # Run117 requested visible page-turning but tagged the beat
            # stock_still. Search motion FIRST for that explicitly temporal
            # proof; leave ordinary stills and AI stills unchanged.
            prefer_still = preference in {"stock_still", "ai_still"} and not (
                preference == "stock_still"
                and stock_scene_requires_motion(beat.get("shot_intent") or query)
            )
            if prefer_still and _try_stock_kind(
                queries,
                section_id,
                beat,
                auxiliary=auxiliary,
                as_still=True,
                prepare_query=_prepare_query,
            ):
                return True
            if _try_stock_kind(
                queries,
                section_id,
                beat,
                auxiliary=auxiliary,
                as_still=False,
                prepare_query=_prepare_query,
            ):
                return True
            if not prefer_still and _try_stock_kind(
                queries,
                section_id,
                beat,
                auxiliary=auxiliary,
                as_still=True,
                prepare_query=_prepare_query,
            ):
                return True
            # Stock-first series: a free AI still is only the bounded last resort.
            if ai_route_available and ai_fallback_allowed(beat, fmt, used=ai_fallbacks_used[0]):
                ai_fallbacks_used[0] += 1
                return _acquire_one(
                    queries,
                    section_id,
                    {**beat, "source_preference": "ai_still", "_ai_fallback_pass": True},
                    auxiliary=auxiliary,
                )
            return False

        from clean_v2.simple_mode import FALLBACK_PROVIDER, is_simple_mode

        simple_mode = is_simple_mode()

        # Owner scene review (Short, Simple Mode only). Phase 1 only collects
        # candidates; phase 2 applies the owner's saved choices to this same loop.
        from clean_v2 import scene_review as _scene_review

        review_collect = simple_mode and _scene_review.collect_mode(fmt)
        human_review = _scene_review.load_choices(fmt) if simple_mode else None
        human_choices: dict[str, Any] = (human_review or {}).get("choices", {})
        if review_collect:
            self.review_pack = []
            self._review_taken = set()
        for _entry in human_choices.values():
            _picked = _entry.get("candidate") if isinstance(_entry, dict) else None
            if _picked:
                self._used.add((str(_picked["provider"]), str(_picked["asset_id"])))

        def _simple_background(
            beat: dict[str, Any], index: int, *, auxiliary: bool, human_choice: str = ""
        ) -> None:
            # Simple Mode: the channel-colour background is the LAST resort and takes
            # the failed beat's own slot, so narrative order is never rearranged.
            beat_id = str(beat.get("id") or f"b{index}")
            background = output_dir / f"visual-fallback-{beat_id}.mp4"
            create_fallback_visual(background, portrait=portrait, beat=beat)
            if self.media_transform is not None:
                background = Path(self.media_transform(background))
            clips.append(background)
            row = {
                "provider": FALLBACK_PROVIDER,
                "asset_id": f"clean-v2-simple-background-{beat_id}",
                "source_url": None,
                "creator": "Isco Clean V2",
                "creator_url": None,
                "query": None,
                "local_file": background.name,
                "section_id": str(beat.get("section_id") or ""),
                "beat_id": beat_id,
                "viewer_intent": str(beat.get("viewer_intent") or ""),
                "meaning_target": str(beat.get("meaning_target") or ""),
                "shot_intent": str(beat.get("shot_intent") or ""),
                "writer_anchor_ar": str(beat.get("writer_anchor_ar") or ""),
                "display_text_ar": str(beat.get("display_text_ar") or ""),
                "role": str(beat.get("role") or ""),
                "source_actual": "generated_background",
                "shot_role": str(beat.get("shot_role") or ""),
                "hold_reason": str(beat.get("hold_reason") or ""),
                "pause_intent": str(beat.get("pause_intent") or ""),
                "audio_energy": str(beat.get("audio_energy") or ""),
            }
            if human_choice:
                row["human_choice"] = human_choice
            if auxiliary:
                row["pacing_auxiliary"] = True
                row["story_beat_auxiliary"] = True
            rights.append(row)
            self._event(
                FALLBACK_PROVIDER, "", "selected", wire_attempted=False,
                reason="simple_mode_background_last_resort",
            )

        seen_sections: set[str] = set()
        for index, beat in enumerate(beats, start=1):
            section_id = str(beat.get("section_id") or "")
            specific = _specific_beat_stock_query(beat.get("shot_intent"))
            primary_query = specific or str(beat.get("stock_query_en") or "").strip()
            auxiliary = section_id in seen_sections
            if review_collect:
                self.review_pack.append(
                    self._review_entry(beat, primary_query, portrait=portrait)
                )
                seen_sections.add(section_id)
                continue
            owner_choice = human_choices.get(str(beat.get("id") or ""))
            if owner_choice is not None:
                if owner_choice.get("mode") == "candidate":
                    picked = dict(owner_choice["candidate"])
                    picked["provider_competition_used"] = False
                    admitted_pick = _admit_stock_candidate(
                        picked,
                        str(picked.get("query") or primary_query),
                        section_id,
                        beat,
                        auxiliary=auxiliary,
                        as_still=str(picked.get("media_kind") or "video") == "photo",
                        query_variant_index=0,
                        human=True,
                    )
                else:
                    admitted_pick = False
                if not admitted_pick:
                    _simple_background(
                        beat, index, auxiliary=auxiliary,
                        human_choice=(
                            "candidate_failed" if owner_choice.get("mode") == "candidate"
                            else "background"
                        ),
                    )
                seen_sections.add(section_id)
                continue
            if simple_mode and beat.get("_local_content_window"):
                _simple_background(beat, index, auxiliary=auxiliary)
                seen_sections.add(section_id)
                continue
            if not primary_query:
                if simple_mode:
                    _simple_background(beat, index, auxiliary=auxiliary)
                    seen_sections.add(section_id)
                continue
            evolved = _stock_query_ladder(primary_query, beat)
            if _acquire_one(
                tuple(evolved[:2]),
                section_id,
                beat,
                auxiliary=auxiliary,
            ):
                if human_review is not None and rights:
                    rights[-1].setdefault("human_choice", "auto")
                seen_sections.add(section_id)
            elif simple_mode:
                _simple_background(
                    beat, index, auxiliary=auxiliary,
                    human_choice="auto" if human_review is not None else "",
                )
                seen_sections.add(section_id)

        if review_collect:
            # Phase 1 renders nothing: the caller turns review_pack into the
            # owner's contact sheets and stops the run cleanly.
            return [], []

        if not clips:
            fallback = output_dir / "visual-fallback.mp4"
            create_fallback_visual(fallback, portrait=portrait)
            if self.media_transform is not None:
                fallback = Path(self.media_transform(fallback))
            clips.append(fallback)
            fallback_section = str(sections[0].get("id") or "") if sections else ""
            rights.append(
                {
                    "provider": "generated_local",
                    "asset_id": "clean-v2-fallback",
                    "source_url": None,
                    "creator": "Isco Clean V2",
                    "creator_url": None,
                    "query": None,
                    "local_file": fallback.name,
                    "section_id": fallback_section,
                }
            )
            self._event(
                "generated_local",
                "",
                "selected",
                wire_attempted=False,
                reason="stock_unavailable",
            )
        return clips, rights

    def _pexels_recovery_pool(
        self,
        query: str,
        *,
        portrait: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        semantic_query = query
        query = _provider_stock_query(query, "pexels")
        key = _read_secret("PEXELS_API_KEY")
        if not key:
            self._event(
                "pexels",
                query,
                "unavailable",
                wire_attempted=False,
                reason="missing_api_key",
            )
            return []
        params = urllib.parse.urlencode(
            {
                "query": query[:200],
                "orientation": "portrait" if portrait else "landscape",
                "size": "medium",
                "per_page": max(12, int(limit)),
                "locale": "en-US",
            }
        )
        candidates: list[dict[str, Any]] = []
        try:
            body = _get_json(
                f"https://api.pexels.com/v1/videos/search?{params}",
                headers={"Authorization": key},
            )
            results = [item for item in (body.get("videos") or []) if isinstance(item, dict)]
            for index, video in enumerate(results):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("pexels", video)):
                    continue
                if not isinstance(video, dict):
                    continue
                identity = ("pexels", str(video.get("id") or ""))
                selected = _pexels_file(video, portrait=portrait)
                if identity in self._used or selected is None:
                    continue
                user = video.get("user") or {}
                candidates.append(
                    {
                        "provider": "pexels",
                        "asset_id": identity[1],
                        "download_url": str(selected.get("link")),
                        "source_url": str(video.get("url") or ""),
                        "creator": str(user.get("name") or ""),
                        "creator_url": str(user.get("url") or ""),
                        "query": query,
                        "local_rank_score": round(_stock_local_rank_score(
                            index=index, count=len(results),
                            width=int(selected.get("width") or 0),
                            height=int(selected.get("height") or 0),
                            duration=float(video.get("duration") or 0.0),
                            portrait=portrait, query=query,
                            metadata=_stock_result_metadata("pexels", video),
                        ), 6),
                        "metadata_semantic_score": round(_stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("pexels", video)
                        ), 6),
                        "retrieval_description": _stock_result_metadata("pexels", video),
                    }
                )
            candidates = sorted(
                candidates, key=_stock_candidate_rank_key, reverse=True
            )[:max(1, int(limit))]
            self._event(
                "pexels",
                query,
                "recovery_pool_ready" if candidates else "empty",
                wire_attempted=True,
                reason=f"candidates={len(candidates)}",
            )
        except Exception as exc:
            self._event(
                "pexels",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return candidates

    def _coverr_recovery_pool(
        self,
        query: str,
        *,
        portrait: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Coverr candidates for semantic recovery, in local-rank order.

        Run #87: recovery searched only Pexels and Pixabay although Coverr (already
        used for first-pass selection) was available, so a weak clip could not be
        replaced from the third source. Shares the per-run Coverr search budget.
        """
        semantic_query = query
        query = _provider_stock_query(query, "coverr")
        key = _read_secret("COVERR_API_KEY")
        if not key:
            self._event("coverr", query, "unavailable", wire_attempted=False, reason="missing_api_key")
            return []
        if self._coverr_search_calls >= COVERR_MAX_SEARCHES_PER_RUN:
            self._event(
                "coverr", query, "skipped", wire_attempted=False,
                reason="run_search_budget_exhausted",
            )
            return []
        self._coverr_search_calls += 1
        params = urllib.parse.urlencode(
            {
                "query": query[:160],
                "page_size": max(12, int(limit)),
                "sort": "popular",
                "urls": "true",
            }
        )
        candidates: list[dict[str, Any]] = []
        try:
            body = _get_json(
                f"https://api.coverr.co/videos?{params}",
                headers={"Authorization": f"Bearer {key}"},
            )
            hits = [item for item in (body.get("hits") or []) if isinstance(item, dict)]
            ranked: list[tuple[float, dict[str, Any], str, str]] = []
            count = max(1, len(hits))
            for index, hit in enumerate(hits):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("coverr", hit)):
                    continue
                asset_id = str(hit.get("id") or "").strip()
                if not asset_id or ("coverr", asset_id) in self._used:
                    continue
                if bool(hit.get("is_ai") or hit.get("ai_generated")):
                    continue
                source_type = str(hit.get("source") or hit.get("type") or "").casefold()
                if source_type in {"ai", "generated", "ai_generated"}:
                    continue
                urls = hit.get("urls") or {}
                download_url = str(
                    (urls.get("mp4_download") if isinstance(urls, Mapping) else "")
                    or (urls.get("mp4") if isinstance(urls, Mapping) else "")
                    or ""
                ).strip()
                if not download_url:
                    continue
                width = int(hit.get("max_width") or 0)
                height = int(hit.get("max_height") or 0)
                if not width or not height:
                    width, height = ((1080, 1920) if bool(hit.get("is_vertical")) else (1920, 1080))
                metadata = " ".join(
                    [
                        str(hit.get("title") or ""),
                        str(hit.get("description") or ""),
                        " ".join(str(x) for x in (hit.get("tags") or []) if x),
                        " ".join(str(x) for x in (hit.get("search_keywords") or []) if x),
                    ]
                )
                score = _stock_local_rank_score(
                    index=index, count=count, width=width, height=height,
                    duration=float(hit.get("duration") or 0.0), portrait=portrait,
                    query=query, metadata=metadata,
                )
                ranked.append((score, hit, download_url, asset_id))
            for score, hit, download_url, asset_id in sorted(
                ranked, key=lambda item: (
                    _stock_metadata_semantic_score(semantic_query, _stock_result_metadata("coverr", item[1])),
                    item[0],
                ), reverse=True
            ):
                candidates.append(
                    {
                        "provider": "coverr",
                        "asset_id": asset_id,
                        "download_url": download_url,
                        "source_url": str(hit.get("url") or "https://coverr.co"),
                        "creator": "Coverr",
                        "creator_url": "https://coverr.co",
                        "query": query,
                        "metadata_semantic_score": round(_stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("coverr", hit)
                        ), 6),
                        "retrieval_description": _stock_result_metadata("coverr", hit),
                        "media_kind": "video",
                        "attribution_required": True,
                        "local_rank_score": round(float(score), 6),
                    }
                )
                if len(candidates) >= max(1, int(limit)):
                    break
            self._event(
                "coverr", query,
                "recovery_pool_ready" if candidates else "empty",
                wire_attempted=True, reason=f"candidates={len(candidates)}",
            )
        except Exception as exc:
            self._event("coverr", query, "failed", wire_attempted=True, reason=str(exc)[:80])
        return candidates

    def _pixabay_recovery_pool(
        self,
        query: str,
        *,
        portrait: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        semantic_query = query
        query = _provider_stock_query(query, "pixabay")
        key = _read_secret("PIXABAY_API_KEY")
        if not key:
            self._event(
                "pixabay",
                query,
                "unavailable",
                wire_attempted=False,
                reason="missing_api_key",
            )
            return []
        params = urllib.parse.urlencode(
            {
                "key": key,
                "q": query[:100],
                "video_type": "film",
                "safesearch": "true",
                "per_page": max(12, int(limit)),
            }
        )
        candidates: list[dict[str, Any]] = []
        try:
            body = _get_json(f"https://pixabay.com/api/videos/?{params}")
            results = [item for item in (body.get("hits") or []) if isinstance(item, dict)]
            for index, hit in enumerate(results):
                if _stock_metadata_context_conflict(semantic_query, _stock_result_metadata("pixabay", hit)):
                    continue
                if not isinstance(hit, dict):
                    continue
                identity = ("pixabay", str(hit.get("id") or ""))
                if identity in self._used:
                    continue
                variants = hit.get("videos") or {}
                variants_list = [
                    item
                    for name in ("medium", "small", "large", "tiny")
                    for item in [
                        variants.get(name) if isinstance(variants, dict) else None
                    ]
                    if isinstance(item, dict) and item.get("url")
                ]
                if not variants_list:
                    continue
                oriented = [
                    item
                    for item in variants_list
                    if (
                        (
                            int(item.get("height") or 0)
                            > int(item.get("width") or 0)
                        )
                        if portrait
                        else (
                            int(item.get("width") or 0)
                            >= int(item.get("height") or 0)
                        )
                    )
                ]
                selected = (oriented or variants_list)[0]
                candidates.append(
                    {
                        "provider": "pixabay",
                        "asset_id": identity[1],
                        "download_url": str(selected.get("url")),
                        "source_url": str(hit.get("pageURL") or ""),
                        "creator": str(hit.get("user") or ""),
                        "creator_url": "",
                        "query": query,
                        "local_rank_score": round(_stock_local_rank_score(
                            index=index, count=len(results),
                            width=int(selected.get("width") or 0),
                            height=int(selected.get("height") or 0),
                            duration=float(hit.get("duration") or 0.0),
                            portrait=portrait, query=query,
                            metadata=_stock_result_metadata("pixabay", hit),
                        ), 6),
                        "metadata_semantic_score": round(_stock_metadata_semantic_score(
                            semantic_query, _stock_result_metadata("pixabay", hit)
                        ), 6),
                        "retrieval_description": _stock_result_metadata("pixabay", hit),
                    }
                )
            candidates = sorted(
                candidates, key=_stock_candidate_rank_key, reverse=True
            )[:max(1, int(limit))]
            self._event(
                "pixabay",
                query,
                "recovery_pool_ready" if candidates else "empty",
                wire_attempted=True,
                reason=f"candidates={len(candidates)}",
            )
        except Exception as exc:
            self._event(
                "pixabay",
                query,
                "failed",
                wire_attempted=True,
                reason=str(exc)[:80],
            )
        return candidates

    def _review_entry(
        self, beat: Mapping[str, Any], primary_query: str, *, portrait: bool
    ) -> dict[str, Any]:
        """Candidate shortlist for ONE beat (owner review phase 1; no download here).

        Reuses the same recovery pools and query ladder the automatic path uses, so
        the owner sees real alternatives, never a new source. Candidates already
        shown for an earlier beat are skipped so the sheets never repeat a clip.
        """
        wanted = 9  # six previews plus spares for unavailable downloads
        queries = _stock_query_ladder(primary_query, beat) if primary_query else ()
        # A generic stationery/typing stock prompt is not an editorial concept.
        # Never use it to fill six visually irrelevant review slots.
        from .visual_story import _is_weak_generic_productivity_scene
        queries = tuple(q for q in queries if not _is_weak_generic_productivity_scene(q))
        buckets: list[list[dict[str, Any]]] = []
        searched: list[str] = []
        for variant_index, raw in enumerate(queries[:2]):
            query = _hook_stock_retrieval_query(raw, beat)
            if self.query_normalizer is not None and query:
                query = self.query_normalizer(query)
            query = _channel_stock_query(query)
            if not query:
                continue
            searched.append(query)
            # Two different authored intents should both reach the contact sheet.
            # Previously the first search filled all nine slots and the alternate
            # was never attempted, creating six nearly identical stock results.
            cap = wanted if len(queries) == 1 else (5 if variant_index == 0 else 4)
            bucket: list[dict[str, Any]] = []
            pools = (
                self._pexels_recovery_pool(query, portrait=portrait, limit=4),
                self._pixabay_recovery_pool(query, portrait=portrait, limit=4),
                self._coverr_recovery_pool(query, portrait=portrait, limit=4),
            )
            position = 0
            while len(bucket) < cap:
                added = False
                for pool in pools:
                    if position >= len(pool) or len(bucket) >= cap:
                        continue
                    added = True
                    candidate = pool[position]
                    if not _stock_review_semantic_fit(query, candidate):
                        continue
                    identity = (
                        str(candidate.get("provider") or ""),
                        str(candidate.get("asset_id") or ""),
                    )
                    if (
                        not identity[0]
                        or not identity[1]
                        or identity in self._used
                        or identity in self._review_taken
                    ):
                        continue
                    self._review_taken.add(identity)
                    item = dict(candidate)
                    item.setdefault("query", query)
                    bucket.append(item)
                if not added:
                    break
                position += 1
            buckets.append(bucket)

        # Interleave the two meaning-preserving search variants. The six visible
        # candidates therefore include both visual interpretations where possible.
        found: list[dict[str, Any]] = []
        while len(found) < wanted and any(buckets):
            for bucket in buckets:
                if bucket and len(found) < wanted:
                    found.append(bucket.pop(0))
        # One bounded photo query per existing free stock provider, in addition
        # to the real video shortlist. Mix the visual *medium* for editorial
        # choice, not only search synonyms for more of the same B-roll.
        # Never manufacture a photo match if descriptive metadata is weak.
        photos: list[dict[str, Any]] = []
        if searched:
            for finder in (self._pexels_photo, self._pixabay_photo):
                candidate = finder(searched[0], portrait=portrait)
                if not candidate or not _stock_review_semantic_fit(searched[0], candidate):
                    continue
                identity = (str(candidate.get("provider") or ""), str(candidate.get("asset_id") or ""))
                if not all(identity) or identity in self._review_taken:
                    continue
                self._review_taken.add(identity)
                photo = dict(candidate)
                photo["media_kind"] = "photo"
                photos.append(photo)
        if photos:
            # Show both motion and still imagery within the first six visible
            # slots instead of burying relevant photos after nine video results.
            mixed: list[dict[str, Any]] = []
            if found:
                mixed.append(found.pop(0))
            for photo in photos:
                mixed.append(photo)
                if found:
                    mixed.append(found.pop(0))
            found = (mixed + found)[:wanted]
        return {
            "id": str(beat.get("id") or ""),
            "role": str(beat.get("role") or ""),
            "text_ar": str(beat.get("writer_anchor_ar") or beat.get("display_text_ar") or ""),
            "shot_intent": str(beat.get("shot_intent") or ""),
            "search_queries": searched,
            "candidates": found,
        }

    def acquire_replacement_candidates(
        self,
        query: str,
        output_dir: Path,
        fmt: str,
        *,
        destination_name: str,
        section_id: str,
        beat_id: str = "",
        max_candidates: int = 3,
        source_preference: str = "stock_motion",
        rejected_observation: str = "",
        exclude_provider: str | None = None,
        exclude_asset_id: object | None = None,
        exclude_assets: list[tuple[str, object]] | None = None,
    ) -> list[tuple[Path, dict[str, Any]]]:
        """Return up to three safe alternate-query candidates with a fixed bound.

        Motion recovery performs one Pexels, one Pixabay and one Coverr search. A still
        uses the existing two photo searches instead, never a second video sweep. Rank
        their returned metadata locally before using the scarce three review slots. Admit
        at most max_candidates downloaded candidates. Security V1 and the existing
        media transform run before a candidate can reach cloud Visual QA.
        """
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        portrait = fmt in {"moment", "story", "short"}
        bounded_limit = max(1, min(3, int(max_candidates)))
        normalized_query = str(query or "").strip()
        if self.query_normalizer is not None and normalized_query:
            normalized_query = self.query_normalizer(normalized_query)
        normalized_query = _channel_stock_query(normalized_query)
        if not normalized_query:
            return []

        if exclude_provider and exclude_asset_id is not None:
            self._used.add((str(exclude_provider), str(exclude_asset_id)))
            if str(exclude_provider) in {"pexels", "pixabay"}:
                self._used.add((str(exclude_provider) + "_photo", str(exclude_asset_id)))
        for provider, asset_id in exclude_assets or []:
            if provider and asset_id is not None:
                self._used.add((str(provider), str(asset_id)))
                if str(provider) in {"pexels", "pixabay"}:
                    self._used.add((str(provider) + "_photo", str(asset_id)))

        destination = output_dir / str(destination_name)
        if not destination.name or destination.parent != output_dir:
            raise RuntimeError("replacement_destination_invalid")

        # Pull a slightly wider local pool so download/security rejections can still
        # leave up to three candidates for Visual QA without another provider search.
        per_provider_limit = bounded_limit * 2
        as_still = source_preference in {"stock_still", "ai_still"}
        if as_still:
            # AI recovery uses real photos as its existing free fallback; no second
            # image-generation attempt or another source is introduced.
            provider_pools = tuple(
                [candidate] if candidate is not None else []
                for candidate in (
                    self._pexels_photo(normalized_query, portrait=portrait),
                    self._pixabay_photo(normalized_query, portrait=portrait),
                )
            )
        else:
            provider_pools = (
                self._pexels_recovery_pool(
                    normalized_query, portrait=portrait, limit=per_provider_limit,
                ),
                self._pixabay_recovery_pool(
                    normalized_query, portrait=portrait, limit=per_provider_limit,
                ),
                self._coverr_recovery_pool(
                    normalized_query, portrait=portrait, limit=per_provider_limit,
                ),
            )
        interleaved: list[dict[str, Any]] = []
        position = 0
        while len(interleaved) < per_provider_limit * 3:
            added = False
            for pool in provider_pools:
                if position < len(pool):
                    interleaved.append(pool[position])
                    added = True
            if not added:
                break
            position += 1

        admitted: list[tuple[Path, dict[str, Any]]] = []
        missing_tokens = _stock_rank_tokens(normalized_query) - _stock_rank_tokens(rejected_observation)

        def recovery_rank(candidate: Mapping[str, Any]) -> tuple[float, float, float]:
            description = str(candidate.get("retrieval_description") or "")
            missing_fit = (
                len(missing_tokens & _stock_rank_tokens(description)) / len(missing_tokens)
                if rejected_observation and missing_tokens and description else 0.0
            )
            return (missing_fit, *_stock_candidate_rank_key(candidate))

        ranked_candidates = _diversify_recovery_candidates(
            sorted(interleaved, key=recovery_rank, reverse=True),
            limit=bounded_limit,
        )
        if not as_still and beat_id:
            # The initial hook/payoff search already spent these provider calls.
            # Share its unused shortlist with the ONE bounded final-cut decision.
            ranked_candidates = _reuse_existing_visual_competitor(
                ranked_candidates,
                self._initial_visual_competitors.get((section_id, beat_id), []),
                used_assets=self._used,
                limit=bounded_limit,
            )
        for ordinal, candidate in enumerate(ranked_candidates, start=1):
            if len(admitted) >= bounded_limit:
                break
            provider = str(candidate.get("provider") or "unknown")
            asset_id = str(candidate.get("asset_id") or "")
            identity = (provider, asset_id)
            if not asset_id or identity in self._used:
                continue
            self._used.add(identity)

            safe_asset = re.sub(r"[^A-Za-z0-9_-]+", "-", asset_id)[:48] or "asset"
            temporary = output_dir / (
                f".{destination.stem}.semantic-recovery-{ordinal:02d}-"
                f"{provider}-{safe_asset}{destination.suffix}"
            )
            temporary.unlink(missing_ok=True)
            temporary.with_suffix(".m8.json").unlink(missing_ok=True)
            try:
                if as_still:
                    still = temporary.with_suffix(".jpg")
                    try:
                        _download_media(str(candidate["download_url"]), still)
                        _render_ai_still(still, temporary, fmt=fmt)
                    finally:
                        still.unlink(missing_ok=True)
                else:
                    _download_media(str(candidate["download_url"]), temporary)
                if self.media_preflight is not None:
                    blocked = self.media_preflight(temporary)
                    if blocked is not None:
                        self._event(
                            provider,
                            normalized_query,
                            "recovery_security_blocked",
                            wire_attempted=False,
                            reason=str(
                                blocked.get("local_media_rejection")
                                or "security_v1_block"
                            )[:80],
                        )
                        temporary.unlink(missing_ok=True)
                        continue
                replacement = temporary
                if self.media_transform is not None:
                    replacement = Path(self.media_transform(temporary))
            except Exception as exc:
                temporary.unlink(missing_ok=True)
                temporary.with_suffix(".m8.json").unlink(missing_ok=True)
                self._event(
                    provider,
                    normalized_query,
                    "recovery_failed",
                    wire_attempted=True,
                    reason=str(exc)[:80],
                )
                continue

            row = {
                key: value for key, value in candidate.items() if key != "download_url"
            }
            row["local_file"] = destination.name
            row["section_id"] = str(section_id or "")
            row["source_actual"] = "stock_still" if as_still else "stock_motion"
            row["semantic_recovery"] = True
            row["semantic_recovery_candidate_index"] = len(admitted) + 1
            admitted.append((replacement, row))
            self._event(
                provider,
                normalized_query,
                "recovery_candidate_ready",
                wire_attempted=True,
                reason=f"candidate={len(admitted)}/{bounded_limit}",
            )

        return admitted

    def acquire_replacement(
        self,
        query: str,
        output_dir: Path,
        fmt: str,
        *,
        destination_name: str,
        section_id: str,
        exclude_provider: str | None = None,
        exclude_asset_id: object | None = None,
        exclude_assets: list[tuple[str, object]] | None = None,
    ) -> tuple[Path, dict[str, Any]] | None:
        """Acquire exactly one alternate-query replacement for an existing visual slot.

        The original file remains untouched until a newly searched candidate has been
        downloaded, passed the existing Security V1 preflight and completed the existing
        media transform. The already-selected asset is explicitly excluded even when
        this source instance was reconstructed from a resume checkpoint.
        """
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        portrait = fmt in {"moment", "story", "short"}
        normalized_query = str(query or "").strip()
        if self.query_normalizer is not None and normalized_query:
            normalized_query = self.query_normalizer(normalized_query)
        normalized_query = _channel_stock_query(normalized_query)
        if not normalized_query:
            return None

        if exclude_provider and exclude_asset_id is not None:
            self._used.add((str(exclude_provider), str(exclude_asset_id)))
        for provider, asset_id in exclude_assets or []:
            if provider and asset_id is not None:
                self._used.add((str(provider), str(asset_id)))

        destination = output_dir / str(destination_name)
        if not destination.name or destination.parent != output_dir:
            raise RuntimeError("replacement_destination_invalid")

        for finder in (self._pexels, self._pixabay):
            candidate = finder(normalized_query, portrait=portrait)
            if candidate is None:
                continue
            provider = str(candidate.get("provider") or "unknown")
            temporary = output_dir / (
                f".{destination.stem}.semantic-recovery-{provider}{destination.suffix}"
            )
            temporary.unlink(missing_ok=True)
            temporary.with_suffix(".m8.json").unlink(missing_ok=True)
            try:
                _download_media(str(candidate["download_url"]), temporary)
                if self.media_preflight is not None:
                    blocked = self.media_preflight(temporary)
                    if blocked is not None:
                        self._event(
                            provider,
                            normalized_query,
                            "recovery_security_blocked",
                            wire_attempted=False,
                            reason=str(
                                blocked.get("local_media_rejection")
                                or "security_v1_block"
                            )[:80],
                        )
                        temporary.unlink(missing_ok=True)
                        continue
                replacement = temporary
                if self.media_transform is not None:
                    replacement = Path(self.media_transform(temporary))

            except Exception as exc:
                temporary.unlink(missing_ok=True)
                temporary.with_suffix(".m8.json").unlink(missing_ok=True)
                self._event(
                    provider,
                    normalized_query,
                    "recovery_failed",
                    wire_attempted=True,
                    reason=str(exc)[:80],
                )
                continue

            admitted = {
                key: value for key, value in candidate.items() if key != "download_url"
            }
            admitted["local_file"] = destination.name
            admitted["section_id"] = str(section_id or "")
            admitted["source_actual"] = "stock_motion"
            admitted["semantic_recovery"] = True
            self._event(
                provider,
                normalized_query,
                "recovery_candidate_ready",
                wire_attempted=True,
            )
            return replacement, admitted
        return None

    def commit_replacement(self, replacement: Path, destination: Path) -> Path:
        """Atomically promote an already-admitted recovery candidate into the slot."""
        replacement = Path(replacement)
        destination = Path(destination)
        if not replacement.is_file() or replacement.stat().st_size < 1024:
            raise RuntimeError("replacement_candidate_missing")
        replacement_sidecar = replacement.with_suffix(".m8.json")
        destination_sidecar = destination.with_suffix(".m8.json")
        os.replace(replacement, destination)
        if replacement_sidecar.is_file():
            os.replace(replacement_sidecar, destination_sidecar)
        else:
            destination_sidecar.unlink(missing_ok=True)
        return destination


def _run(command: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"required executable is missing: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"command timed out: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "")[-2000:].replace("\n", " ")
        raise RuntimeError(f"{command[0]} failed: {detail}") from None


def concat_wav_parts(inputs: list[Path], output: Path) -> Path:
    """Concatenate PCM WAV parts using the legacy Engine's ffmpeg concat shape."""
    if not inputs:
        raise ValueError("concat_wav_parts requires at least one input")
    # ffmpeg's concat demuxer silently ends the list at a missing file and still exits 0, which
    # produced a narration without its last section. Never let a missing part pass.
    missing = [str(path) for path in inputs if not Path(path).is_file() or Path(path).stat().st_size == 0]
    if missing:
        raise FileNotFoundError(f"concat_wav_parts missing or empty input: {missing}")
    output.parent.mkdir(parents=True, exist_ok=True)
    listfile = output.with_name(f".{output.stem}.concat.txt")
    try:
        listfile.write_text(
            "\n".join(f"file '{path.resolve()}'" for path in inputs),
            encoding="utf-8",
        )
        _run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(listfile),
                "-c:a",
                "pcm_s16le",
                str(output),
            ],
            timeout=300,
        )
    finally:
        listfile.unlink(missing_ok=True)
    return output


def local_visual_recipe(beat: Mapping[str, Any] | None) -> str:
    """A small, explicit metaphor vocabulary; never invent a stock match."""
    beat = beat or {}
    meaning = " ".join(str(beat.get(k) or "") for k in ("meaning_target", "viewer_intent", "writer_anchor_ar"))
    if re.search(r"مقارن|سبق|سباق|تأخر|توقيت|comparison|compar[ei]|behind|progress|pace", meaning, re.I):
        return "independent_progress"
    if re.search(r"تركيز|تشتت|هدف|أولوي|قرار|اختيار|focus|distraction|priorit|choice|goal", meaning, re.I):
        return "one_clear_choice"
    if re.search(r"فرص|بداية|انتقال|تغيير|فتح|change|opening|opportunity|beginning", meaning, re.I):
        return "opening_space"
    return "channel_only"


def create_fallback_visual(
    path: Path, *, portrait: bool, beat: Mapping[str, Any] | None = None,
    seconds: float = 12.0,
) -> Path:
    width, height = ((720, 1280) if portrait else (1280, 720))
    path.parent.mkdir(parents=True, exist_ok=True)
    recipe = local_visual_recipe(beat)
    if recipe != "channel_only":
        # Extend the existing last-resort source with text-free, locally authored
        # moving objects. These are disclosed symbolic scenes, not claimed photos.
        from PIL import Image, ImageDraw
        with tempfile.TemporaryDirectory(prefix="clean-v2-local-scene-") as temp:
            root = Path(temp)
            image = Image.new("RGB", (width, height), (19, 29, 46))
            draw = ImageDraw.Draw(image)
            for y in range(height):
                light = max(0, 1 - abs(y / height - .40) * 2)
                draw.line((0, y, width, y), fill=(int(19 + 7 * light), int(29 + 9 * light), int(46 + 12 * light)))
            cy = int(height * .43)
            margin, travel = int(width * .18), int(width * .55)
            side = max(28, width // 18)
            token = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            ImageDraw.Draw(token).rounded_rectangle((1, 1, side - 2, side - 2), radius=side // 6, fill=(235, 230, 214, 255))
            motion = max(1.0, seconds)
            if recipe == "independent_progress":
                for offset in (-side * 2, side * 2):
                    draw.rounded_rectangle((margin, cy + offset, margin + travel + side, cy + offset + side), radius=side // 5, fill=(43, 57, 75))
                vf = (f"[0:v][1:v]overlay=x='{margin}+{travel}*min(t/{motion:.3f},1)*.72':y={cy - side * 2}[first];"
                      f"[first][2:v]overlay=x='{margin}+{travel}*(.18+.44*min(t/{motion:.3f},1))':y={cy + side * 2}[v]")
            elif recipe == "one_clear_choice":
                for index in range(5):
                    x = margin + index * travel // 5
                    draw.rounded_rectangle((x, cy - side, x + side, cy + side), radius=6, fill=(49, 62, 79))
                vf = (f"[0:v][1:v]overlay=x='{margin}+{travel}*.60':"
                      f"y='{cy - side * 2}-{side}*.35*min(t/{motion:.3f},1)'[v]")
            else:
                draw.rectangle((width * .35, cy - height * .20, width * .65, cy + height * .20), fill=(180, 173, 145), outline=(88, 104, 123), width=5)
                panel = Image.new("RGBA", (int(width * .30), int(height * .40)), (32, 46, 65, 255))
                panel.save(root / "token.png")
                vf = (f"[0:v][1:v]overlay=x='{width * .35}+{width * .19}*min(t/{motion:.3f},1)':y={cy - height * .20}[v]")
            image.save(root / "background.png")
            if not (root / "token.png").exists():
                token.save(root / "token.png")
            command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", str(root / "background.png"), "-loop", "1", "-i", str(root / "token.png")]
            if recipe == "independent_progress":
                command += ["-loop", "1", "-i", str(root / "token.png")]
            command += ["-filter_complex_threads", "1", "-filter_complex", vf, "-map", "[v]", "-t", f"{seconds:.3f}", "-r", "30", "-an", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(path)]
            _run(command, timeout=max(90, seconds * 5))
        return path
    # Run 132: channel-only clips are sometimes trimmed to ~1-3 seconds.
    # The old fixed 12s source with 1s fade-in and 11s fade-out made the
    # 45.8s and 50.3s topic/outro windows near-black. Keep the fallback visible
    # for its entire requested duration; the compositor owns transitions.
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=#283a54:s={width}x{height}:r=30:d={max(0.1, float(seconds)):.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-an",
            "-y",
            str(path),
        ],
        timeout=90,
    )
    return path


def probe_duration(path: Path) -> float:
    result = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        timeout=60,
    )
    try:
        duration = float(result.stdout.strip())
    except ValueError:
        raise RuntimeError("ffprobe returned an invalid duration") from None
    if duration <= 0:
        raise RuntimeError("media duration must be positive")
    return duration


def render_derived_short(
    source_path: Path,
    output_path: Path,
    *,
    start_seconds: float,
    end_seconds: float,
    maximum_seconds: float = 30.0,
) -> Path:
    """Reframe one already-approved long-form segment to 9:16 with no new media/provider call."""
    start = float(start_seconds)
    end = float(end_seconds)
    duration = end - start
    if start < 0 or duration < 7.0 or duration > maximum_seconds:
        raise RuntimeError(
            f"derived short duration must be 7-{maximum_seconds:g}s: start={start:.3f} end={end:.3f}"
        )
    source = Path(source_path)
    if not source.is_file() or source.stat().st_size <= 0:
        raise RuntimeError("derived short source is missing")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    from .portrait_reframe import fade_mask, filter_graph, focus_fraction

    vf = filter_graph(focus_fraction(source, start, duration))
    with tempfile.TemporaryDirectory(prefix="derived-reframe-") as scratch:
        mask = fade_mask(Path(scratch) / "window-fade.png")
        _run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(source),
                "-loop",
                "1",
                "-framerate",
                "30",
                "-i",
                str(mask),
                "-filter_complex",
                vf,
                "-map",
                "[v]",
                "-map",
                "0:a:0?",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-r",
                "30",
                "-pix_fmt",
                "yuv420p",
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-t",
                f"{duration:.3f}",
                "-movflags",
                "+faststart",
                "-shortest",
                str(output),
            ],
            timeout=600,
        )
    if not output.is_file() or output.stat().st_size <= 0:
        raise RuntimeError("derived short render is missing or empty")
    return output


def _rights_manifest_payload(output_dir: Path) -> dict[str, Any] | None:
    manifest_path = output_dir / "rights-manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _pacing_section_ids(output_dir: Path, paths: list[Path]) -> list[str] | None:
    """Map each body clip to its section_id via rights-manifest.json.

    Returns None (never partially) when the manifest is missing or does not
    cover every path, so callers fall back to the plain uniform-slot split
    exactly as before - this is read-only evidence lookup, never a hard
    requirement.
    """
    payload = _rights_manifest_payload(output_dir)
    assets = payload.get("assets") if payload is not None else None
    if not isinstance(assets, list):
        return None
    by_local_file = {
        str(item.get("local_file") or ""): str(item.get("section_id") or "")
        for item in assets
        if isinstance(item, dict)
    }
    section_ids = [by_local_file.get(path.name, "") for path in paths]
    if any(not section_id for section_id in section_ids):
        return None
    return section_ids


def _editorial_signals_by_local_file(
    output_dir: Path,
) -> dict[str, dict[str, str]]:
    """Read optional semantic editing signals from the existing rights manifest."""
    payload = _rights_manifest_payload(output_dir)
    assets = payload.get("assets") if payload is not None else None
    if not isinstance(assets, list):
        return {}
    result: dict[str, dict[str, str]] = {}
    for item in assets:
        if not isinstance(item, Mapping):
            continue
        local_file = str(item.get("local_file") or "").strip()
        if not local_file:
            continue
        result[local_file] = {
            "section_id": str(item.get("section_id") or "").strip(),
            "beat_id": str(item.get("beat_id") or "").strip(),
            "hold_reason": str(item.get("hold_reason") or "").strip(),
            "pause_intent": str(item.get("pause_intent") or "").strip(),
            "audio_energy": str(item.get("audio_energy") or "").strip(),
            "shot_role": str(item.get("shot_role") or "").strip(),
            "environment_family": str(item.get("environment_family") or "").strip(),
            "source_actual": str(item.get("source_actual") or "").strip(),
            "owner_transition": str(item.get("owner_transition") or ""),
        }
    return result


def _editorial_boundary_decisions(
    paths: list[Path],
    section_ids: list[str] | None,
    signals: Mapping[str, Mapping[str, str]],
    *,
    short_template: str = "",
) -> list[dict[str, Any]]:
    """Choose CUT/DISSOLVE from semantic evidence and an optional Short visual grammar.

    The visual grammar never changes shot duration, source or owner-written CUT/DISSOLVE.
    It is intentionally subordinate to concrete beat-level evidence.
    """
    if len(paths) < 2:
        return []
    decisions: list[dict[str, Any]] = []
    for index in range(1, len(paths)):
        left = paths[index - 1]
        right = paths[index]
        left_signal = signals.get(left.name, {})
        right_signal = signals.get(right.name, {})
        left_section = (
            section_ids[index - 1]
            if section_ids is not None and index - 1 < len(section_ids)
            else str(left_signal.get("section_id") or "")
        )
        right_section = (
            section_ids[index]
            if section_ids is not None and index < len(section_ids)
            else str(right_signal.get("section_id") or "")
        )
        left_environment = str(left_signal.get("environment_family") or "").strip()
        right_environment = str(right_signal.get("environment_family") or "").strip()
        right_hold = str(right_signal.get("hold_reason") or "").strip()

        decision = "CUT"
        reason = "semantic_boundary"
        same_environment = bool(
            left_environment
            and right_environment
            and left_environment == right_environment
            and left_environment != "contextual"
        )
        environment_changed = bool(
            left_environment
            and right_environment
            and left_environment != right_environment
            and "contextual" not in {left_environment, right_environment}
        )
        if left_section and right_section and left_section != right_section:
            reason = "section_change"
        elif right_hold in {"idea_changes", "hook_progression"}:
            reason = right_hold
        elif right_hold == "idea_continues" and same_environment:
            decision = "DISSOLVE"
            reason = "semantic_continuity_confirmed_by_environment"
        elif right_hold == "idea_continues" and (
            left_signal.get("source_actual") in {"stock_still", "generated_background", "generated_local"}
            or right_signal.get("source_actual") in {"stock_still", "generated_background", "generated_local"}
        ):
            # Softly bridge a still/locally-authored composition into a moving
            # clip when the *same idea* continues. Identity boundaries, hooks
            # and topic changes above remain hard cuts.
            decision = "DISSOLVE"
            reason = "continuing_idea_mixed_media_bridge"
        elif right_hold == "idea_continues" and environment_changed:
            reason = "semantic_continuity_with_environment_change"
        elif right_hold == "idea_continues":
            reason = "semantic_continuity_without_strong_environment_evidence"
        elif right_hold == "payoff_landing" and same_environment:
            decision = "DISSOLVE"
            reason = "payoff_landing_same_environment"
        elif right_hold == "payoff_landing":
            reason = "payoff_landing_cut"
        # Four Short types carry distinct, meaning-led edit grammars. They never
        # override the editor's explicit package transition or identity boundary.
        template = str(short_template or "").removeprefix("nidaa_short_")
        semantic_change = right_hold in {"idea_changes", "hook_progression"}
        if left_section and left_section == right_section and not semantic_change:
            if template == "micro_story":
                if str(right_signal.get("shot_role") or "") in {"action", "consequence"}:
                    decision, reason = "CUT", "micro_story_visible_event"
                elif same_environment and right_hold == "idea_continues":
                    decision, reason = "DISSOLVE", "micro_story_continuous_scene"
            elif template == "inner_dialogue" and same_environment:
                decision, reason = "DISSOLVE", "inner_dialogue_tension_hold"
            elif template == "why_reframe" and str(right_signal.get("shot_role") or "") in {"consequence", "payoff"}:
                decision, reason = "CUT", "why_reframe_visible_contrast"
            elif template == "quote_reflection":
                if right_hold == "idea_continues":
                    decision, reason = "DISSOLVE", "quote_reflection_held_meaning"
                elif right_hold == "payoff_landing":
                    decision, reason = "CUT", "quote_reflection_release"
        if right_signal.get("owner_transition") in {"cut", "dissolve"}:
            decision = str(right_signal["owner_transition"]).upper()
            reason = "approved_package_transition"
        decisions.append(
            {
                "from_local_file": left.name,
                "to_local_file": right.name,
                "from_section_id": left_section,
                "to_section_id": right_section,
                "decision": decision,
                "reason": reason,
            }
        )
    return decisions


def _write_edit_decision_contract(
    output_dir: Path,
    *,
    fmt: str,
    paths: list[Path],
    durations: list[float],
    opening_enabled: bool,
    body_boundary_decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Persist the exact local edit decisions consumed by the renderer."""
    signals = _editorial_signals_by_local_file(output_dir)
    slots: list[dict[str, Any]] = []
    for path, seconds in zip(paths, durations):
        signal = signals.get(path.name, {})
        slots.append(
            {
                "local_file": path.name,
                "section_id": str(signal.get("section_id") or ""),
                "beat_id": str(signal.get("beat_id") or ""),
                "duration_seconds": round(float(seconds), 6),
                "hold_reason": str(signal.get("hold_reason") or ""),
                "shot_role": str(signal.get("shot_role") or ""),
                "environment_family": str(signal.get("environment_family") or ""),
                "pause_intent": str(signal.get("pause_intent") or ""),
                "audio_energy": str(signal.get("audio_energy") or ""),
            }
        )
    report = {
        "schema_version": EDIT_DECISION_CONTRACT_VERSION,
        "status": "pass",
        "source": "clean-v2-local-renderer",
        "compiler_mode": "local_semantic_edit_compiler_v1",
        "format": fmt,
        "timeline_owner": "measured_voice",
        "opening_director_locked": bool(opening_enabled),
        "shot_timing_owner": "measured_voice_plus_hold_reason_only",
        "transition_owner": "hold_reason_with_environment_as_supporting_evidence",
        "shot_role_is_advisory_only": True,
        "environment_family_is_advisory_only": True,
        "slots": slots,
        "body_boundaries": list(body_boundary_decisions),
        "provider_calls_added": 0,
        "ai_calls_added": 0,
        "new_production_stage_added": False,
    }
    (Path(output_dir) / "edit-decision-contract.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return report


def _delayed_film_story_window(timeline: Mapping[str, Any]) -> dict[str, Any] | None:
    """The uninterrupted narration between the hook and the delayed identity card.

    A delayed-identity Film speaks hook -> narration (>= 520 words) -> card over a bridge
    sentence -> prayer -> narration. Only hook and topic used to own pictures, so every
    scene authored for that middle stretch was dropped and the last hook picture froze
    for minutes. That stretch now owns its own scenes as a "story" window.
    """
    if str(timeline.get("format") or "") != "film":
        return None
    events = [e for e in timeline.get("identity_events", []) if isinstance(e, Mapping)]
    by_kind = {str(e.get("kind")): e for e in events}
    hook, intro = by_kind.get("hook"), by_kind.get("intro")
    if hook is None or intro is None or "channel_identity" in by_kind:
        return None
    gap = by_kind.get("post_hook_silence")
    start = max(float(hook["end"]), float(gap["end"]) if gap else 0.0)
    end = float(intro["start"])
    if end - start < 1.0:
        return None
    return {"kind": "story", "source": "measured_voice_timeline", "start": start, "end": end}


def _exact_section_seconds_from_timeline(
    output_dir: Path,
) -> dict[str, float] | None:
    """Read measured section durations so visual beats follow the voice timeline."""
    path = Path(output_dir) / "timeline-first.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows = payload.get("section_events") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not rows:
        return None
    result: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        section_id = str(row.get("section_id") or "").strip()
        try:
            start = float(row.get("start"))
            end = float(row.get("end"))
        except (TypeError, ValueError):
            return None
        if not section_id or end <= start:
            return None
        identity = payload.get("identity_events") or []
        windows = [
            event for event in identity
            if isinstance(event, Mapping) and event.get("kind") in {"hook", "topic"}
        ]
        if windows and isinstance(payload, Mapping):
            story_window = _delayed_film_story_window(payload)
            if story_window:
                windows.append(story_window)
        result[section_id] = (
            sum(max(0.0, min(end, float(event["end"])) - max(start, float(event["start"])))
                for event in windows)
            if windows else end - start
        )
    return result or None


def _section_estimated_seconds_from_manifest(
    output_dir: Path,
) -> dict[str, float] | None:
    """Read pipeline.py's narration-weighted per-section duration estimate.

    Returns None when the manifest predates this field (an older resumed
    checkpoint) or holds anything malformed, so callers fall back to the
    plain equal-share split exactly as before.
    """
    payload = _rights_manifest_payload(output_dir)
    raw = payload.get("estimated_section_seconds") if payload is not None else None
    if not isinstance(raw, dict) or not raw:
        return None
    estimated: dict[str, float] = {}
    for key, value in raw.items():
        try:
            estimated[str(key)] = float(value)
        except (TypeError, ValueError):
            return None
    return estimated


def _section_slot_durations(
    output_dir: Path, paths: list[Path], total_seconds: float, *, pad: float = 0.12
) -> list[float]:
    """Split total_seconds across paths, keeping each section's own
    narration-weighted share intact and only subdividing it among that
    section's own clips.

    A section that acquired extra same-query clips (visual pacing for a long
    section) shares its own section duration across those clips instead of
    shrinking every other section's share just because its clip count grew.
    The section sharing total_seconds' relative proportions comes from
    pipeline.py's narration-character-count estimate when available; a
    manifest without it (or a fully-flat call site with no section evidence
    at all) falls back to the previous flat equal-share split unchanged.
    """
    section_ids = _pacing_section_ids(output_dir, paths)
    if section_ids is None:
        slot = (total_seconds / len(paths)) + pad
        return [slot] * len(paths)

    order: list[str] = []
    counts: dict[str, int] = {}
    for section_id in section_ids:
        if section_id not in counts:
            order.append(section_id)
        counts[section_id] = counts.get(section_id, 0) + 1

    exact = _exact_section_seconds_from_timeline(output_dir)
    estimated = (
        exact
        if exact is not None and all(section_id in exact for section_id in order)
        else _section_estimated_seconds_from_manifest(output_dir)
    )
    if estimated is not None and all(section_id in estimated for section_id in order):
        raw_shares = {section_id: max(0.0, estimated[section_id]) for section_id in order}
        raw_total = sum(raw_shares.values())
        if raw_total > 0:
            # Renormalize the real per-section weights onto whatever time
            # budget this call site is actually distributing (the whole
            # narration, or the remaining seconds after the opening's fixed
            # 7/11/12s slots) so the final total still matches exactly.
            scale = total_seconds / raw_total
            section_share = {
                section_id: raw_shares[section_id] * scale for section_id in order
            }
        else:
            flat_slot = total_seconds / max(1, len(order))
            section_share = {section_id: flat_slot for section_id in order}
    else:
        flat_slot = total_seconds / max(1, len(order))
        section_share = {section_id: flat_slot for section_id in order}

    # Human editorial hold is a weighted split INSIDE each already-measured
    # section. Missing/legacy signals are exactly weight 1.0, preserving old behavior.
    signals = _editorial_signals_by_local_file(output_dir)
    weights = [
        EDITORIAL_HOLD_WEIGHTS.get(
            signals.get(path.name, {}).get("hold_reason", ""),
            1.0,
        )
        for path in paths
    ]
    section_weight_totals: dict[str, float] = {section_id: 0.0 for section_id in order}
    for section_id, weight in zip(section_ids, weights):
        section_weight_totals[section_id] += max(0.01, float(weight))

    last_index_for_section = {
        section_id: index for index, section_id in enumerate(section_ids)
    }
    allocated: dict[str, float] = {section_id: 0.0 for section_id in order}
    durations: list[float] = []
    for index, section_id in enumerate(section_ids):
        if index == last_index_for_section[section_id]:
            clip_seconds = section_share[section_id] - allocated[section_id]
        else:
            denominator = max(0.01, section_weight_totals[section_id])
            clip_seconds = section_share[section_id] * (weights[index] / denominator)
            allocated[section_id] += clip_seconds
        durations.append(clip_seconds + pad)
    return durations


def _voice_owned_visual_schedule(
    output_dir: Path, paths: list[Path], timeline: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Bind shots to measured content windows, never to identity time.

    Authored anchors locate idea changes inside their own spoken section.
    Their timing is a text-proportion estimate, not word-level forced alignment.
    Global frame boundaries prevent cumulative per-clip rounding/padding drift.
    """
    section_ids = _pacing_section_ids(output_dir, paths)
    if section_ids is None:
        raise RuntimeError("timeline render requires selected visual section ownership")
    windows = [e for e in timeline.get("identity_events", [])
               if isinstance(e, Mapping) and e.get("kind") in {"hook", "topic"}]
    story_window = _delayed_film_story_window(timeline)
    if story_window:
        windows.append(story_window)
    assets = (_rights_manifest_payload(output_dir) or {}).get("assets", [])
    by_file = {str(a.get("local_file")): a for a in assets if isinstance(a, Mapping)}
    try:
        script = json.loads((output_dir / "script.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        script = {}
    narration = {str(s.get("id")): str(s.get("narration") or "")
                 for s in script.get("sections", []) if isinstance(s, Mapping)}

    def words(value: str) -> list[str]:
        # Ignore punctuation/diacritics for matching; displayed words are untouched.
        value = re.sub(r"[\u064B-\u065F\u0670]", "", value)
        return re.findall(r"[\u0621-\u064A\u0660-\u0669A-Za-z0-9]+", value)

    slots: list[dict[str, Any]] = []
    for section in timeline.get("section_events", []):
        sid = str(section.get("section_id") or "")
        indexes = [i for i, value in enumerate(section_ids) if value == sid]
        content = []
        for window in windows:
            start = max(float(section["start"]), float(window["start"]))
            end = min(float(section["end"]), float(window["end"]))
            if end > start:
                content.append((start, end, str(window["kind"])))
        for start, end, kind in content:
            selected = [i for i in indexes if
                        (str(by_file.get(paths[i].name, {}).get("role") or "") == "hook") == (kind == "hook")]
            if not selected:
                selected = indexes if len(content) == 1 else []
            if not selected and not story_window:
                raise RuntimeError(f"timeline content visual missing: {sid}/{kind}")
            raw_text = narration.get(sid, "")
            if story_window and kind in {"story", "topic"} and raw_text:
                from .identity_sequence import PRAYER_SENTENCE
                before_prayer, _sep, after_prayer = raw_text.partition(PRAYER_SENTENCE)
                if kind == "story":
                    if sid == str(timeline["section_events"][0].get("section_id")):
                        from .short_timed_text import _select_event_text
                        first = _select_event_text(raw_text, "hook")
                        if before_prayer.startswith(first):
                            before_prayer = before_prayer[len(first):]
                    raw_text, part = before_prayer, True
                elif _sep:
                    raw_text, part = after_prayer, True
                else:
                    part = False
                if part:
                    spoken_part = words(raw_text)

                    def inside(i: int) -> bool:
                        anchor = words(str(by_file.get(paths[i].name, {}).get("writer_anchor_ar") or ""))
                        return bool(anchor) and any(
                            spoken_part[p:p + len(anchor)] == anchor for p in range(len(spoken_part)))
                    selected = [i for i in selected if inside(i)]
                if not selected:
                    continue  # the previous picture is held; never a missing-visual failure
            if not selected:
                continue
            selected_paths = [paths[i] for i in selected]
            if kind == "hook" and raw_text:
                from .short_timed_text import _select_event_text
                raw_text = _select_event_text(raw_text, "hook")
            elif kind == "story":
                pass  # raw_text is already the narration between the hook and the card
            elif kind == "topic" and story_window and raw_text:
                pass  # raw_text is already the narration after the prayer
            elif kind == "topic" and start > float(section["start"]) and raw_text:
                from .identity_sequence import PRAYER_SENTENCE
                raw_text = raw_text.split(PRAYER_SENTENCE, 1)[-1].strip()
                try:
                    identity = json.loads((output_dir / "narrative-identity.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    identity = {}
                definition = str(identity.get("definition") or "")
                if definition and raw_text.startswith(definition):
                    raw_text = raw_text[len(definition):].strip()
            raw_text = re.sub(r"(?<!\S)[AB]:\s*", "", raw_text)
            spoken = words(raw_text)
            positions = [0]
            for i in selected[1:]:
                anchor = words(str(by_file.get(paths[i].name, {}).get("writer_anchor_ar") or ""))
                found = next((p for p in range(positions[-1] + 1, len(spoken))
                              if anchor and spoken[p:p + len(anchor)] == anchor), None)
                if found is None:
                    positions = []
                    break
                positions.append(found)
            if positions and spoken:
                boundaries = [start + (end - start) * p / len(spoken) for p in positions] + [end]
                basis = "measured_section_with_authored_anchor_proportions"
            else:
                holds = _section_slot_durations(output_dir, selected_paths, end - start, pad=0.0)
                boundaries = [start]
                for hold in holds:
                    boundaries.append(boundaries[-1] + hold)
                boundaries[-1] = end
                basis = "measured_content_window_with_hold_weights"
            for path, left, right in zip(selected_paths, boundaries, boundaries[1:]):
                # Quantize ABSOLUTE times, not each independently rounded duration.
                left, right = round(left * 30) / 30, round(right * 30) / 30
                if right <= left:
                    raise RuntimeError("timeline visual slot below one output frame")
                slots.append({"path": path, "local_file": path.name, "section_id": sid,
                              "kind": kind, "start": left, "end": right,
                              "duration_seconds": right - left, "timing_basis": basis})
    ordered = sorted(slots, key=lambda s: s["start"])
    if timeline.get("template") != "ala_mahl":
        return ordered
    continuous: list[dict[str, Any]] = []
    for slot in ordered:
        asset = by_file.get(slot["local_file"], {}).get("owner_asset")
        previous = continuous[-1] if continuous else None
        if (previous and asset and asset == by_file.get(previous["local_file"], {}).get("owner_asset")
                and abs(previous["end"] - slot["start"]) < 0.001):
            previous["end"] = slot["end"]
            previous["duration_seconds"] = previous["end"] - previous["start"]
            previous["timing_basis"] = "measured_sections_continuing_approved_image"
        else:
            continuous.append(slot)
    return continuous


# Same crossfade duration as the Engine's own M9 live-binding dissolve
# (scripts/m9_live_binding.py::_DISSOLVE_SECONDS).
COHESION_DISSOLVE_SECONDS = 0.36

# Reference Color Match Lite: deterministic, zero-AI, zero-network color cohesion.
# M8 has already normalized admitted media to BT.709/SDR. This layer only aligns
# the creative appearance of stock clips to one representative clip per video.
COLOR_SAMPLE_FPS = "1/4"
COLOR_SAMPLE_WIDTH = 96
COLOR_SAMPLE_MAX_FRAMES = 24
COLOR_MATCH_STRENGTH = 0.82
COLOR_MATCH_SCALE_MIN = 0.94
COLOR_MATCH_SCALE_MAX = 1.06
COLOR_MATCH_OFFSET_MAX = 52.0
# Keep the existing shared matcher but soften it by format. Fixed channel
# targets are a reference, not permission to recolor skin or ordinary objects.
COLOR_MATCH_FORMAT_FACTOR = {"short": 0.60, "film": 0.52, "podcast": 0.46}
MASTER_LOOK_FORMAT_STRENGTH = {"short": 0.70, "film": 0.60, "podcast": 0.52}
COLOR_TARGET_MEAN_R = 116.0
COLOR_TARGET_MEAN_G = 116.0
COLOR_TARGET_MEAN_B = 118.0
COLOR_TARGET_STD_R = 50.0
COLOR_TARGET_STD_G = 50.0
COLOR_TARGET_STD_B = 52.0
MASTER_LOOK_LUT_SIZE = 17
MASTER_LOOK_CONTRAST = 1.10
MASTER_LOOK_SATURATION = 0.82
MASTER_LOOK_SHADOW_R = -0.030
MASTER_LOOK_SHADOW_G = -0.016
MASTER_LOOK_SHADOW_B = 0.024
MASTER_LOOK_HIGHLIGHT_R = 0.018
MASTER_LOOK_HIGHLIGHT_G = 0.010
MASTER_LOOK_HIGHLIGHT_B = -0.010
MASTER_LOOK_SHADOW_PIVOT = 0.52
MASTER_LOOK_HIGHLIGHT_PIVOT = 0.60
MASTER_LOOK_HIGHLIGHT_SHOULDER = 0.74

# One restrained local finishing pass after the shared split-tone LUT.
# It uses only FFmpeg on the already-selected pixels: no provider/model/network
# call, no timing change, and no second visual authority.
CINEMATIC_FINISH_VERSION = "clean-v2-navy-gold-depth-finish-v6"
CINEMATIC_FINISH_FILTER = (
    "eq=contrast=1.055:brightness=-0.026:saturation=0.91:gamma=0.985,"
    "unsharp=5:5:0.24:5:5:0.0,"
    "vignette=PI/15"
)


@dataclass(frozen=True)
class _RgbStats:
    mean_r: float
    mean_g: float
    mean_b: float
    std_r: float
    std_g: float
    std_b: float

    def as_dict(self) -> dict[str, float]:
        return {
            "mean_r": round(self.mean_r, 4),
            "mean_g": round(self.mean_g, 4),
            "mean_b": round(self.mean_b, 4),
            "std_r": round(self.std_r, 4),
            "std_g": round(self.std_g, 4),
            "std_b": round(self.std_b, 4),
        }


def _channel_target_stats() -> _RgbStats:
    """Fixed channel palette target; source stock never becomes color authority."""
    return _RgbStats(
        mean_r=COLOR_TARGET_MEAN_R,
        mean_g=COLOR_TARGET_MEAN_G,
        mean_b=COLOR_TARGET_MEAN_B,
        std_r=COLOR_TARGET_STD_R,
        std_g=COLOR_TARGET_STD_G,
        std_b=COLOR_TARGET_STD_B,
    )


def _clamp_color(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _sample_rgb_stats(path: Path) -> _RgbStats:
    """Measure bounded representative RGB mean/std from sparse downscaled frames.

    This is intentionally clip-level, never per-frame auto grading. The resulting
    transform is constant for the entire clip, which avoids flicker/pumping.
    """
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-vf",
                (
                    f"fps={COLOR_SAMPLE_FPS},"
                    f"scale={COLOR_SAMPLE_WIDTH}:-2:flags=area,format=rgb24"
                ),
                "-frames:v",
                str(COLOR_SAMPLE_MAX_FRAMES),
                "-an",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("required executable is missing: ffmpeg") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("color sampling timed out") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"")[-1000:].decode("utf-8", errors="replace").replace("\n", " ")
        raise RuntimeError(f"ffmpeg color sampling failed: {detail}") from None

    raw = proc.stdout or b""
    if len(raw) < 300 or len(raw) % 3:
        raise RuntimeError("color sampling returned insufficient rgb data")

    channels = (raw[0::3], raw[1::3], raw[2::3])
    values: list[tuple[float, float]] = []
    for channel in channels:
        count = len(channel)
        mean = sum(channel) / count
        variance = max(
            0.0,
            (sum(value * value for value in channel) / count) - (mean * mean),
        )
        values.append((mean, math.sqrt(variance)))
    return _RgbStats(
        mean_r=values[0][0],
        mean_g=values[1][0],
        mean_b=values[2][0],
        std_r=values[0][1],
        std_g=values[1][1],
        std_b=values[2][1],
    )


def _reference_match_filter(
    source: _RgbStats,
    reference: _RgbStats,
    *,
    fmt: str = "film",
    strength_override: float | None = None,
    scale_limits: tuple[float, float] | None = None,
    offset_limit: float | None = None,
) -> str:
    """Build one bounded, gently format-scaled RGB transfer per source clip."""
    from .simple_mode import is_simple_mode
    factor = (1.0 if is_simple_mode() else COLOR_MATCH_FORMAT_FACTOR.get(fmt, COLOR_MATCH_FORMAT_FACTOR["film"]))
    strength = COLOR_MATCH_STRENGTH * factor if strength_override is None else strength_override
    scale_min, scale_max = scale_limits or (COLOR_MATCH_SCALE_MIN, COLOR_MATCH_SCALE_MAX)
    expressions: list[str] = []
    for channel, source_mean, source_std, ref_mean, ref_std in (
        ("r", source.mean_r, source.std_r, reference.mean_r, reference.std_r),
        ("g", source.mean_g, source.std_g, reference.mean_g, reference.std_g),
        ("b", source.mean_b, source.std_b, reference.mean_b, reference.std_b),
    ):
        raw_ratio = (ref_std / source_std) if source_std >= 2.0 else 1.0
        scale = _clamp_color(
            1.0 + ((raw_ratio - 1.0) * strength),
            scale_min,
            scale_max,
        )
        target_mean = source_mean + ((ref_mean - source_mean) * strength)
        offset = _clamp_color(
            target_mean - (source_mean * scale),
            -(COLOR_MATCH_OFFSET_MAX * factor if offset_limit is None else offset_limit),
            COLOR_MATCH_OFFSET_MAX * factor if offset_limit is None else offset_limit,
        )
        expressions.append(
            f"{channel}='clip(val*{scale:.6f}{offset:+.6f},0,255)'"
        )
    return "lutrgb=" + ":".join(expressions)


PACKAGE_PALETTE_STRENGTH = 0.70
PACKAGE_PALETTE_SCALE_LIMITS = (0.94, 1.06)
PACKAGE_PALETTE_OFFSET_LIMIT = 24.0


def _package_palette_match_filters(
    paths: list[Path],
    asset_rows: list[Any],
    *,
    fmt: str,
) -> dict[str, str]:
    """Pull real stock clips toward the owner-approved pictures of the SAME package.

    In an approved ZIP the owner's pictures are the colour authority (they are never
    graded). A stock clip drops in between them with its own raw colour, so each stock clip
    is matched, once and constantly (no per-frame grading), to the average colour
    statistics of the package's approved pictures. Measurement failures leave a clip
    untouched. Strong but bounded, so skin and sky never turn into a filter look.
    """
    stock_files: set[str] = set()
    owner_files: set[str] = set()
    for row in asset_rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("local_file") or "")
        if not name:
            continue
        if row.get("owner_approved") is True:
            owner_files.add(name)
        elif row.get("source_actual") in {"stock_motion", "stock_still"}:
            stock_files.add(name)
    unique: dict[str, Path] = {}
    for raw in paths:
        unique.setdefault(str(raw), Path(raw))
    owner_paths = [p for p in unique.values() if p.name in owner_files]
    stock_paths = [p for p in unique.values() if p.name in stock_files]
    if not owner_paths or not stock_paths:
        return {}
    measured_by_path: dict[str, _RgbStats] = {}
    for path in owner_paths:
        try:
            measured_by_path[str(path)] = _sample_rgb_stats(path)
        except Exception:
            continue
    if not measured_by_path:
        return {}
    measured = list(measured_by_path.values())
    count = float(len(measured))
    reference = _RgbStats(
        mean_r=sum(m.mean_r for m in measured) / count,
        mean_g=sum(m.mean_g for m in measured) / count,
        mean_b=sum(m.mean_b for m in measured) / count,
        std_r=sum(m.std_r for m in measured) / count,
        std_g=sum(m.std_g for m in measured) / count,
        std_b=sum(m.std_b for m in measured) / count,
    )
    filters: dict[str, str] = {}
    # Match the stock shot primarily to the closest approved story picture(s).
    # A single global average may be much brighter/darker than its actual neighbours.
    ordered = list(unique.values())
    anchors = [(i, measured_by_path[str(path)]) for i, path in enumerate(ordered)
               if str(path) in measured_by_path]
    for path in stock_paths:
        try:
            stats = _sample_rgb_stats(path)
        except Exception:
            continue
        index = next(i for i, item in enumerate(ordered) if str(item) == str(path))
        nearest = sorted(anchors, key=lambda item: abs(item[0] - index))[:2]
        local = reference
        if nearest:
            weights = [1.0 / (1.0 + abs(pos - index)) for pos, _ in nearest]
            total = sum(weights)
            def weighted(field: str) -> float:
                return sum(w * getattr(values, field) for w, (_, values) in zip(weights, nearest)) / total
            local = _RgbStats(**{name: 0.75 * weighted(name) + 0.25 * getattr(reference, name)
                                 for name in ("mean_r", "mean_g", "mean_b", "std_r", "std_g", "std_b")})
        filters[str(path)] = _reference_match_filter(
            stats, local, fmt=fmt, strength_override=PACKAGE_PALETTE_STRENGTH,
            scale_limits=PACKAGE_PALETTE_SCALE_LIMITS, offset_limit=PACKAGE_PALETTE_OFFSET_LIMIT,
        )
    return filters


def _grade_clip_filter(path: Path) -> str:
    """Legacy fallback grade used only when reference matching cannot be measured."""
    try:
        from isco_video_agent.media.color import build_color_filter
    except Exception:
        return ""
    try:
        return build_color_filter(path)
    except Exception:
        return ""


def _build_reference_color_plan(
    paths: list[Path],
    output_dir: Path,
    *,
    fmt: str = "film",
) -> dict[str, str]:
    """Match every measurable clip to one fixed channel palette target.

    A clip from the current episode must never become the color authority for the
    rest of the episode. This keeps pink/beige/green stock from redefining the
    channel look and also grades single-clip videos consistently.
    """
    unique: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw)
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)

    measured: dict[str, _RgbStats] = {}
    failures: dict[str, str] = {}
    for path in unique:
        try:
            measured[str(path)] = _sample_rgb_stats(path)
        except Exception as exc:
            failures[path.name] = f"{type(exc).__name__}:{str(exc)[:120]}"

    filters: dict[str, str] = {}
    target = _channel_target_stats()
    from .simple_mode import is_simple_mode
    simple = is_simple_mode()
    asset_rows = (_rights_manifest_payload(output_dir) or {}).get("assets", [])
    local_sources = {str(r.get("local_file")) for r in asset_rows if isinstance(r, Mapping) and r.get("provider") in {"generated_local", "owner_art"}}
    report: dict[str, Any] = {
        "schema_version": 2,
        "source": "clean-v2-fixed-channel-palette-match",
        "provider_calls_added": 0,
        "ai_calls_added": 0,
        "technical_color_normalization_owner": "M8_BT709_SDR_before_render",
        "method": "fixed_channel_rgb_mean_std_target_v1",
        "match_strength": round(COLOR_MATCH_STRENGTH * (1.0 if simple else COLOR_MATCH_FORMAT_FACTOR.get(fmt, COLOR_MATCH_FORMAT_FACTOR["film"])), 3),
        "format": fmt,
        "natural_color_preservation": "bounded_format_aware_blend",
        "master_look": "channel_navy_gold_split_tone_v6",
        "measured_clip_count": len(measured),
        "reference_file": None,
        "target_stats": target.as_dict(),
        "failures": failures,
    }

    rows: list[dict[str, Any]] = []
    if measured:
        report["status"] = "applied"
        for path in unique:
            key = str(path)
            stats = measured.get(key)
            if stats is None:
                fragment = _grade_clip_filter(path)
                filters[key] = fragment
                rows.append(
                    {
                        "file": path.name,
                        "mode": "legacy_fallback",
                        "filter_applied": bool(fragment),
                    }
                )
                continue
            fragment = _reference_match_filter(stats, target, fmt=fmt)
            if simple and path.name in local_sources:
                fragment = ""  # Locally constructed navy scenes already own the palette.
            filters[key] = fragment
            rows.append(
                {
                    "file": path.name,
                    "mode": "fixed_channel_target",
                    "stats": stats.as_dict(),
                    "filter_applied": bool(fragment),
                }
            )
    else:
        report["status"] = "legacy_fallback"
        for path in unique:
            fragment = _grade_clip_filter(path)
            filters[str(path)] = fragment
            rows.append(
                {
                    "file": path.name,
                    "mode": "legacy_fallback",
                    "filter_applied": bool(fragment),
                }
            )
    report["clips"] = rows

    try:
        (Path(output_dir) / "color-match.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    return filters


def _master_look_value(r: float, g: float, b: float, *, strength: float = 1.0) -> tuple[float, float, float]:
    """Shared navy/ivory finish; partial strength keeps natural colors intact."""
    original = (r, g, b)
    source_luma = (0.2126 * r) + (0.7152 * g) + (0.0722 * b)

    # Keep the palette restrained before shaping exposure. This removes the
    # pastel/lifestyle-stock feel without turning footage grey.
    r = source_luma + ((r - source_luma) * MASTER_LOOK_SATURATION)
    g = source_luma + ((g - source_luma) * MASTER_LOOK_SATURATION)
    b = source_luma + ((b - source_luma) * MASTER_LOOK_SATURATION)

    target_luma = 0.5 + ((source_luma - 0.5) * MASTER_LOOK_CONTRAST)
    target_luma -= max(0.0, MASTER_LOOK_SHADOW_PIVOT - source_luma) * 0.035

    # Compress bright stock rather than allowing white/pastel highlights to glow.
    if target_luma > MASTER_LOOK_HIGHLIGHT_SHOULDER:
        target_luma = MASTER_LOOK_HIGHLIGHT_SHOULDER + (
            (target_luma - MASTER_LOOK_HIGHLIGHT_SHOULDER) * 0.72
        )
    target_luma = _clamp_color(target_luma, 0.0, 1.0)

    if source_luma > 0.001:
        luma_scale = target_luma / source_luma
        r *= luma_scale
        g *= luma_scale
        b *= luma_scale

    # Split tone instead of a blanket blue cast: navy/charcoal lives in shadows,
    # while bright regions stay ivory-neutral with only a restrained warm-gold lift.
    shadow_weight = _clamp_color(
        (MASTER_LOOK_SHADOW_PIVOT - target_luma) / MASTER_LOOK_SHADOW_PIVOT,
        0.0,
        1.0,
    )
    highlight_weight = _clamp_color(
        (target_luma - MASTER_LOOK_HIGHLIGHT_PIVOT)
        / max(0.001, 1.0 - MASTER_LOOK_HIGHLIGHT_PIVOT),
        0.0,
        1.0,
    )

    graded = (
        _clamp_color(
            r
            + (MASTER_LOOK_SHADOW_R * shadow_weight)
            + (MASTER_LOOK_HIGHLIGHT_R * highlight_weight),
            0.0,
            1.0,
        ),
        _clamp_color(
            g
            + (MASTER_LOOK_SHADOW_G * shadow_weight)
            + (MASTER_LOOK_HIGHLIGHT_G * highlight_weight),
            0.0,
            1.0,
        ),
        _clamp_color(
            b
            + (MASTER_LOOK_SHADOW_B * shadow_weight)
            + (MASTER_LOOK_HIGHLIGHT_B * highlight_weight),
            0.0,
            1.0,
        ),
    )
    return tuple(_clamp_color(base + (finish - base) * strength, 0.0, 1.0) for base, finish in zip(original, graded))

def _write_master_look_lut(path: Path, *, fmt: str = "film") -> Path:
    """Write a tiny deterministic Iridas .cube LUT; blue outer, red inner for FFmpeg."""
    size = MASTER_LOOK_LUT_SIZE
    if size < 2:
        raise ValueError("master look LUT size must be at least 2")
    lines = [
        'TITLE "Isco Navy Gold Depth v6"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    denominator = float(size - 1)
    for b_index in range(size):
        b = b_index / denominator
        for g_index in range(size):
            g = g_index / denominator
            for r_index in range(size):
                r = r_index / denominator
                out_r, out_g, out_b = _master_look_value(
                    r, g, b, strength=MASTER_LOOK_FORMAT_STRENGTH.get(fmt, MASTER_LOOK_FORMAT_STRENGTH["film"])
                )
                lines.append(f"{out_r:.7f} {out_g:.7f} {out_b:.7f}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return path


def _ffmpeg_filter_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _source_has_natural_motion(source: Path, seconds: float) -> bool:
    """Cheap measured motion, never semantic approval; failure preserves the source."""
    try:
        sample = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(source),
             "-vf", f"fps={2 / max(.1, seconds):.6f},scale=64:64,format=gray", "-frames:v", "3",
             "-an", "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=15, check=True).stdout
        frames = [sample[i:i + 4096] for i in range(0, len(sample), 4096) if len(sample[i:i + 4096]) == 4096]
        if len(frames) < 2:
            return True
        return max(sum(abs(a - b) for a, b in zip(left, right)) / 4096
                   for left, right in zip(frames, frames[1:])) > 1.5
    except (OSError, subprocess.SubprocessError):
        return True


_ALA_MAHL_TERMINAL_TEMPLATES = frozenset({"ala_mahl", "ala_mahl_dialogue"})


def _extend_last_slot_to_terminal(
    visual_schedule: list[dict[str, Any]], template: str, duration: float,
) -> None:
    """Let the last Ala Mahl story image run to the end of the timeline.

    The outro overlays that interval from its measured start. Without this the
    pre-outro breath fell back to the generic #283a54 slate and the podcast
    showed a ~0.2 s solid blue frame right before the outro.
    """
    if template in _ALA_MAHL_TERMINAL_TEMPLATES and visual_schedule:
        end = round(float(duration) * 30) / 30
        visual_schedule[-1]["end"] = end
        visual_schedule[-1]["duration_seconds"] = end - visual_schedule[-1]["start"]


def _render_terminal_story_hold(
    source: Path, destination: Path, *, displayed_seconds: float, seconds: float,
) -> Path:
    """Freeze the ACTUAL ending of the last story shot through the pre-outro breath.

    A generic channel slate here creates a visible blue flash just before the outro.
    Use the last displayed frame, not the first frame of a restarted/looped clip.
    """
    source_length = probe_duration(source)
    position = max(0.0, min(float(displayed_seconds), source_length) - 0.06)
    destination.parent.mkdir(parents=True, exist_ok=True)
    still = destination.with_suffix(".png")
    try:
        _run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{position:.3f}", "-i", str(source),
            "-frames:v", "1", str(still),
        ], timeout=60)
        if not still.is_file() or still.stat().st_size <= 0:
            raise RuntimeError("terminal_story_frame_missing")
        _run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", "30", "-i", str(still),
            "-t", f"{float(seconds) + 0.12:.3f}", "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", str(destination),
        ], timeout=120)
        if not destination.is_file() or destination.stat().st_size <= 0:
            raise RuntimeError("terminal_story_hold_missing")
        return destination
    finally:
        still.unlink(missing_ok=True)


def _trim_and_grade_clip(
    source: Path,
    destination: Path,
    *,
    width: int,
    height: int,
    seconds: float,
    grade_filter: str | None = None,
    preserve_motion: bool = False,
) -> Path:
    """Use real stock motion once; never restart/boomerang a clip to fill a slot."""
    grade = _grade_clip_filter(source) if grade_filter is None else grade_filter
    source_seconds = max(0.01, probe_duration(source))
    from clean_v2.simple_mode import is_simple_mode

    if not preserve_motion and is_simple_mode() and not _source_has_natural_motion(source, min(seconds, source_seconds)):
        # Still/quiet sources get one bounded linear drift, never cyclic movement.
        # Preserve a moving source, including Film/Podcast, without a second zoom.
        dx, dy = max(2, (width // 30) // 2 * 2), max(2, (height // 30) // 2 * 2)
        vf = (
            f"scale={width + dx}:{height + dy}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}:"
            f"x='(in_w-out_w)/2+(in_w-out_w)/8*(min(t/{max(.1, seconds):.3f},1)-.5)':"
            "y='(in_h-out_h)/2',setsar=1,fps=30"
        )
    else:
        vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1,fps=30"
    if grade:
        vf = f"{vf},{grade}"
    hold_seconds = max(0.0, float(seconds) - source_seconds)
    if hold_seconds > 0.01:
        vf = f"{vf},tpad=stop_mode=clone:stop_duration={hold_seconds:.3f}"
    vf = f"{vf},trim=duration={seconds:.3f},setpts=PTS-STARTPTS"
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-vf",
            vf,
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            str(destination),
        ],
        timeout=300,
    )
    return destination


def _dissolve_pair(
    left: Path, right: Path, destination: Path, *, dissolve_seconds: float = COHESION_DISSOLVE_SECONDS
) -> Path:
    """Crossfade two already-trimmed clips into one continuous segment."""
    left_seconds = probe_duration(left)
    right_seconds = probe_duration(right)
    if left_seconds <= dissolve_seconds or right_seconds <= dissolve_seconds:
        raise RuntimeError("pacing_dissolve_pair_too_short_for_timing_preserving_crossfade")
    half = dissolve_seconds / 2.0
    offset = left_seconds - half
    vf = (
        f"[0:v]tpad=stop_mode=clone:stop_duration={half:.6f},settb=AVTB,setpts=PTS-STARTPTS[v0];"
        f"[1:v]tpad=start_mode=clone:start_duration={half:.6f},settb=AVTB,setpts=PTS-STARTPTS[v1];"
        f"[v0][v1]xfade=transition=fade:duration={dissolve_seconds:.6f}:offset={offset:.6f},"
        "fps=30,setsar=1,format=yuv420p[v]"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(left),
            "-i",
            str(right),
            "-filter_complex",
            vf,
            "-map",
            "[v]",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            str(destination),
        ],
        timeout=300,
    )
    expected = left_seconds + right_seconds
    actual = probe_duration(destination)
    if abs(actual - expected) > 0.18:
        destination.unlink(missing_ok=True)
        raise RuntimeError(
            f"pacing_dissolve_timing_invariant_failed expected={expected:.3f} actual={actual:.3f}"
        )
    return destination


def _build_section_body_segments(
    work_dir: Path,
    paths: list[Path],
    durations: list[float],
    section_ids: list[str] | None,
    *,
    width: int,
    height: int,
    dissolve_seconds: float = COHESION_DISSOLVE_SECONDS,
    grade_filters: Mapping[str, str] | None = None,
    boundary_decisions: list[dict[str, Any]] | None = None,
    preserve_motion: bool = False,
) -> list[Path]:
    """Match/trim every body clip, then dissolve only continuity-owned boundaries."""
    work_dir.mkdir(parents=True, exist_ok=True)
    groups: list[list[int]] = []
    if section_ids is None and boundary_decisions is None:
        groups = [[index] for index in range(len(paths))]
    else:
        current: list[int] = []
        current_id: str | None = None
        for index, path in enumerate(paths):
            section_id = (
                section_ids[index]
                if section_ids is not None and index < len(section_ids)
                else ""
            )
            if current and boundary_decisions is not None:
                boundary = boundary_decisions[index - 1] if index - 1 < len(boundary_decisions) else {}
                split = str(boundary.get("decision") or "CUT") != "DISSOLVE"
            else:
                split = bool(current and section_id and current_id and section_id != current_id)
            if split:
                groups.append(current)
                current = []
            current.append(index)
            current_id = section_id
        if current:
            groups.append(current)

    segments: list[Path] = []
    for group_index, group in enumerate(groups):
        trimmed: list[Path] = []
        for member_index, clip_index in enumerate(group):
            source = paths[clip_index]
            grade_filter = (
                grade_filters.get(str(source), "")
                if grade_filters is not None
                else None
            )
            trimmed.append(
                _trim_and_grade_clip(
                    source,
                    work_dir / f"trim-{group_index:02d}-{member_index:02d}.mp4",
                    width=width,
                    height=height,
                    seconds=durations[clip_index],
                    grade_filter=grade_filter,
                    preserve_motion=preserve_motion,
                )
            )
        merged = trimmed[0]
        for member_index in range(1, len(trimmed)):
            try:
                merged = _dissolve_pair(
                    merged,
                    trimmed[member_index],
                    work_dir / f"dissolve-{group_index:02d}-{member_index:02d}.mp4",
                    dissolve_seconds=dissolve_seconds,
                )
            except RuntimeError:
                segments.append(merged)
                merged = trimmed[member_index]
        segments.append(merged)
    return segments


def _require_bw_monoclip_measured_main_slot(slots: list[dict[str, Any]]) -> None:
    """Never hide a short BW main clip with a cloned last frame at final render."""
    main = [slot for slot in slots if slot.get("section_id") == "s2" and slot.get("kind") == "topic"]
    if len(main) != 1:
        raise RuntimeError("bw_cinematic_main_slot_missing_or_split")
    length = probe_duration(Path(main[0]["path"]))
    required = float(main[0]["duration_seconds"])
    if length + 0.08 < required:
        raise RuntimeError(
            f"bw_cinematic_main_clip_short_for_measured_timeline:{length:.2f}<{required:.2f}"
        )



def _require_cinematic_monoclip_whole_video(
    output_dir: Path, visual_paths: list[Path], narration_seconds: float,
) -> Path:
    """Use ONE pinned stock shot across hook, topic and payoff, without restarts.

    The three spoken sections still define the voice and captions. Legacy
    hook/payoff review stills must not replace the real moving shot.
    """
    ids = _pacing_section_ids(output_dir, visual_paths)
    if ids is None or len(ids) != len(visual_paths) or ids.count("s2") != 1:
        raise RuntimeError("cinematic_monoclip_single_stock_section_missing")
    if set(ids) != {"s1", "s2", "s3"}:
        raise RuntimeError("cinematic_monoclip_three_section_contract_missing")
    clip = Path(visual_paths[ids.index("s2")])
    assets = (_rights_manifest_payload(output_dir) or {}).get("assets") or []
    source = [
        row for row in assets
        if isinstance(row, Mapping) and str(row.get("local_file") or "") == clip.name
    ]
    if (len(source) != 1
            or source[0].get("provider") not in {"pexels", "pixabay"}
            or source[0].get("stock_pinned") is not True
            or source[0].get("media_kind") != "video"):
        raise RuntimeError("cinematic_monoclip_pinned_video_provenance_missing")
    if not clip.is_file():
        raise RuntimeError("cinematic_monoclip_stock_file_missing")
    length = probe_duration(clip)
    if length + 0.08 < narration_seconds:
        raise RuntimeError(
            f"cinematic_monoclip_whole_stock_short_for_voice:{length:.3f}<{narration_seconds:.3f}"
        )
    return clip


def _approved_loop_source(output_dir: Path, fmt: str) -> tuple[Path | None, str]:
    """The package's declared loop clip and its template. A declared clip never falls back to the still."""
    path = Path(output_dir) / "production.json"
    if fmt not in {"film", "podcast"} or not path.is_file():
        return None, ""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not doc.get("loop"):
        return None, ""
    from .owner_art import art_dir

    directory = art_dir()
    source = directory / str(doc["loop"]) if directory else None
    if source is None or not source.is_file():
        raise RuntimeError("approved_loop_clip_missing")
    return source, str(doc.get("template") or "")


def _approved_scene_loops(output_dir: Path, fmt: str) -> tuple[dict[str, Path], str]:
    """Per-scene loop clips keyed by section id (production order) and the template. A declared clip never falls back."""
    path = Path(output_dir) / "production.json"
    if fmt not in {"film", "podcast"} or not path.is_file():
        return {}, ""
    doc = json.loads(path.read_text(encoding="utf-8"))
    clips = {str(scene["section_id"]): str(scene["loop"]) for scene in doc.get("scenes", [])
             if isinstance(scene, Mapping) and scene.get("loop")}
    if not clips:
        return {}, ""
    from .owner_art import art_dir

    directory = art_dir()
    found: dict[str, Path] = {}
    for section_id, relative in clips.items():
        source = directory / relative if directory else None
        if source is None or not source.is_file():
            raise RuntimeError("approved_loop_clip_missing")
        found[section_id] = source
    return found, str(doc.get("template") or "")


def _scene_loop_intervals(section_ids: list[str], durations: list[float], scenes: list[str]) -> list[tuple[str, float]]:
    """One (section_id, seconds) interval per scene change; identity gaps keep playing the scene before them."""
    if not scenes or len(section_ids) != len(durations):
        raise RuntimeError("approved_scene_loops_need_timeline")
    intervals: list[tuple[str, float]] = []
    current = scenes[0]
    for section_id, seconds in zip(section_ids, durations):
        if section_id != "__identity__":
            if section_id not in scenes:
                raise RuntimeError("approved_scene_loop_section_missing")
            current = section_id
        if intervals and intervals[-1][0] == current:
            intervals[-1] = (current, intervals[-1][1] + float(seconds))
        elif float(seconds) > 0:
            intervals.append((current, float(seconds)))
    return intervals


def _build_continuous_loop_body(
    source: Path, destination: Path, *, width: int, height: int, seconds: float, look: str,
) -> Path:
    """One uninterrupted body: the loop keeps its own phase across every scene and identity boundary."""
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1,fps=30"
    if look and look != "null":
        vf = f"{vf},{look}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-stream_loop", "-1", "-i", str(source),
         "-t", f"{seconds:.3f}", "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", str(destination)],
        timeout=3600,
    )
    return destination


def render_video(
    narration_path: Path,
    visual_paths: list[Path],
    output_path: Path,
    fmt: str,
) -> Path:
    if not visual_paths:
        raise RuntimeError("render requires at least one visual")
    duration = probe_duration(narration_path)
    portrait = fmt in {"moment", "story", "short"}
    width, height = ((1080, 1920) if portrait else (1920, 1080))
    output_dir = Path(output_path).parent
    approved_package = (output_dir / "production.json").is_file()
    # BW is a per-package opt-in. The identity/prayer overlays are applied
    # only AFTER the monochrome body render, so their original colours stay intact.
    bw_cinematic = False
    cinematic_monoclip = False
    if approved_package and fmt == "short":
        package_doc = json.loads((output_dir / "production.json").read_text(encoding="utf-8"))
        bw_cinematic = package_doc.get("visual_style") == "bw_cinematic"
        cinematic_monoclip = package_doc.get("visual_style") in {"bw_cinematic", "color_cinematic"}
    assets = (_rights_manifest_payload(output_dir) or {}).get("assets", [])
    preserve_source_colors = approved_package or fmt == "podcast" or any(
        isinstance(asset, Mapping) and (asset.get("source_actual") in {"ai_still", "stock_still"}
                                       or asset.get("provider") == "owner_art")
        for asset in assets
    )

    timeline: dict[str, Any] = {}
    timeline_path = output_dir / "timeline-first.json"
    if fmt in {"short", "film", "podcast"} and timeline_path.is_file():
        try:
            parsed_timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
            timeline = parsed_timeline if isinstance(parsed_timeline, dict) else {}
        except (OSError, json.JSONDecodeError):
            timeline = {}
        if timeline.get("status") != "pass":
            raise RuntimeError("timeline-first manifest missing or invalid before render")

    opening_report: dict[str, Any] = {}
    opening_path = Path(output_path).parent / "opening-director.json"
    if opening_path.is_file():
        try:
            parsed = json.loads(opening_path.read_text(encoding="utf-8"))
            opening_report = parsed if isinstance(parsed, dict) else {}
        except (OSError, json.JSONDecodeError):
            opening_report = {}

    opening_enabled = not timeline and (
        opening_report.get("status") == "pass"
        and opening_report.get("mode") == "legacy_first_30_three_audited_shots"
        and len(visual_paths) >= 3
    )
    if cinematic_monoclip:
        if not timeline or timeline.get("cinematic_monoclip") is not True:
            raise RuntimeError("cinematic_monoclip_voice_timeline_required")
        if any(
            str(event.get("kind")) in {"prayer", "outro", "final_silence", "channel_identity"}
            for event in timeline.get("identity_events", [])
            if isinstance(event, Mapping)
        ):
            raise RuntimeError("cinematic_monoclip_identity_forbidden")
        source = _require_cinematic_monoclip_whole_video(
            output_dir, [Path(item) for item in visual_paths], duration,
        )
        paths, durations = [source], [duration]
    elif opening_enabled:
        slots = opening_report.get("slots") or []
        if not isinstance(slots, list) or len(slots) != 3:
            raise RuntimeError("opening director render requires exactly three audited slots")
        expected_seconds = [7.0, 11.0, 12.0]
        actual_seconds = [
            float(item.get("seconds") or 0.0) if isinstance(item, dict) else 0.0
            for item in slots
        ]
        if actual_seconds != expected_seconds:
            raise RuntimeError("opening director render timing contract drift")
        slot_names = [
            str(item.get("local_file") or "")
            for item in slots
            if isinstance(item, dict)
        ]
        input_names = [Path(item).name for item in visual_paths[:3]]
        if len(slot_names) != 3 or input_names != slot_names:
            raise RuntimeError("opening director render inputs do not match audited shots")

        opening_paths = [Path(item) for item in visual_paths[:3]]
        remaining = max(0.0, duration - 30.0)
        # No fixed upper bound here: a section that needed extra same-query
        # coverage for pacing can legitimately push the body clip count past
        # the old flat "1 clip per section" assumption.
        body_paths = [Path(item) for item in visual_paths[3:]]
        if remaining > 0.25 and not body_paths:
            raise RuntimeError("opening director render requires a body visual after 30 seconds")
        if remaining > 0.25:
            body_durations = _section_slot_durations(
                Path(output_path).parent, body_paths, remaining
            )
            paths = [*opening_paths, *body_paths]
            durations = [7.0, 11.0, 12.0, *body_durations]
        else:
            paths = opening_paths
            durations = [7.0, 11.0, 12.0]
    else:
        # Phase B: Planning beats own scene changes for both Film and Short.
        # Timeline First owns only timing, so duration never fabricates/repeats shots.
        paths = [Path(item) for item in visual_paths]
        durations = _section_slot_durations(Path(output_path).parent, paths, duration)

    visual_schedule: list[dict[str, Any]] = []
    if not cinematic_monoclip and timeline and timeline.get("identity_events") and timeline.get("section_events") and _pacing_section_ids(output_dir, paths) is not None:
        visual_schedule = _voice_owned_visual_schedule(output_dir, paths, timeline)
        _extend_last_slot_to_terminal(visual_schedule, str(timeline.get("template") or ""), duration)
        if cinematic_monoclip:
            _require_bw_monoclip_measured_main_slot(visual_schedule)
        paths = [slot["path"] for slot in visual_schedule]
        durations = [slot["duration_seconds"] for slot in visual_schedule]
        if approved_package and fmt in {"film", "podcast", "short"}:
            from .board_scene import rerender_scheduled

            rerender_scheduled(output_dir, visual_schedule, assets, fmt)  # explainer boards: exact slot, never raises
    elif fmt == "short" and not cinematic_monoclip:
        short_section_ids = _pacing_section_ids(Path(output_path).parent, paths)
        paths, durations = _enforce_short_hook_shot_cap(
            paths,
            durations,
            short_section_ids,
            hook_seconds=_timeline_hook_end_seconds(Path(output_path).parent),
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Approved artwork, photographic stills and Podcast retain their source
    # colors. Keep the established stock-only Nidaa finish unchanged.
    if preserve_source_colors:
        grade_filters = {str(path): "" for path in paths}
        if approved_package:
            grade_filters.update(_package_palette_match_filters(paths, list(assets), fmt=fmt))
    else:
        grade_filters = _build_reference_color_plan(paths, output_dir, fmt=fmt)

    opening_count = 3 if opening_enabled else 0
    opening_paths_for_render = paths[:opening_count]
    opening_durations = durations[:opening_count]
    body_paths_for_render = paths[opening_count:]
    body_durations_for_render = durations[opening_count:]

    work_dir = output_dir / ".cinematic-cohesion"
    if work_dir.is_dir():
        shutil.rmtree(work_dir, ignore_errors=True)
    try:
        body_section_ids = (
            _pacing_section_ids(output_dir, body_paths_for_render)
            if body_paths_for_render
            else None
        )
        editorial_signals = _editorial_signals_by_local_file(output_dir)
        body_boundary_decisions = _editorial_boundary_decisions(
            body_paths_for_render,
            body_section_ids,
            editorial_signals,
            short_template=str(timeline.get("template") or "") if fmt == "short" else "",
        )
        if visual_schedule:
            # Identity owns the gaps. Never play a stock scene invisibly through
            # an overlay and accidentally reveal its remainder in the topic.
            gap_source = work_dir / "identity-base.mp4"
            create_fallback_visual(gap_source, portrait=portrait)
            timed_paths: list[Path] = []
            timed_durations: list[float] = []
            timed_ids: list[str] = []
            cursor = 0.0
            for slot in visual_schedule:
                if slot["start"] > cursor + 0.001:
                    # A ZIP-approved still must not expose the generic slate
                    # between the story and the prayer identity. Hold the
                    # preceding approved image through this silent boundary;
                    # the identity compositor replaces it at prayer start.
                    gap_path = (
                        timed_paths[-1]
                        if approved_package and timed_paths and timed_ids[-1] != "__identity__"
                        else gap_source
                    )
                    timed_paths.append(gap_path)
                    timed_durations.append(slot["start"] - cursor)
                    timed_ids.append("__identity__")
                elif slot["start"] < cursor - 0.001:
                    raise RuntimeError("timeline visual windows overlap")
                timed_paths.append(slot["path"])
                timed_durations.append(slot["duration_seconds"])
                timed_ids.append(slot["section_id"])
                cursor = slot["end"]
            terminal = round(duration * 30) / 30
            if terminal > cursor + 0.001:
                # The outro overlays this interval only after its measured start.
                # Before that moment the last actual story frame must remain visible.
                tail_path = gap_source
                if fmt in {"short", "film"} and visual_schedule:
                    last_story = visual_schedule[-1]
                    tail_path = _render_terminal_story_hold(
                        Path(last_story["path"]),
                        work_dir / "terminal-story-hold.mp4",
                        displayed_seconds=float(last_story["duration_seconds"]),
                        seconds=terminal - cursor,
                    )
                    grade_filters[str(tail_path)] = grade_filters.get(str(last_story["path"]), "")
                timed_paths.append(tail_path)
                timed_durations.append(terminal - cursor)
                timed_ids.append("__identity__")
            timed_decisions = _editorial_boundary_decisions(
                timed_paths, timed_ids, editorial_signals,
                short_template=str(timeline.get("template") or "") if fmt == "short" else "",
            )
            for index, decision in enumerate(timed_decisions):
                if "__identity__" in {timed_ids[index], timed_ids[index + 1]}:
                    decision.update(decision="CUT", reason="measured_identity_boundary")
            body_paths_for_render, body_durations_for_render = timed_paths, timed_durations
            body_section_ids, body_boundary_decisions = timed_ids, timed_decisions
            grade_filters[str(gap_source)] = ""
        loop_source, loop_template = _approved_loop_source(output_dir, fmt)
        scene_loops, scene_loop_template = ({}, "") if loop_source is not None else _approved_scene_loops(output_dir, fmt)
        if scene_loops and not visual_schedule:
            raise RuntimeError("approved_scene_loops_need_timeline")
        if loop_source is not None:
            from .owner_art import GRADE_PROFILES, grade_profile

            opening_paths_for_render, opening_durations = [], []
            body_segments = [_build_continuous_loop_body(
                loop_source, work_dir / "approved-loop-body.mp4", width=width, height=height,
                seconds=duration, look=GRADE_PROFILES[grade_profile(loop_template, fmt)],
            )]
        elif scene_loops:
            from .owner_art import GRADE_PROFILES, grade_profile

            opening_paths_for_render, opening_durations = [], []
            scene_look = GRADE_PROFILES[grade_profile(scene_loop_template, fmt)]
            body_segments = [
                _build_continuous_loop_body(
                    scene_loops[section_id], work_dir / f"approved-scene-loop-{number:02d}.mp4",
                    width=width, height=height, seconds=seconds, look=scene_look,
                )
                for number, (section_id, seconds) in enumerate(
                    _scene_loop_intervals(list(body_section_ids), list(body_durations_for_render), list(scene_loops)), 1)
            ]
        elif body_paths_for_render:
            body_segments = _build_section_body_segments(
                work_dir,
                body_paths_for_render,
                body_durations_for_render,
                body_section_ids,
                width=width,
                height=height,
                dissolve_seconds=(
                    SHORT_CUT_DISSOLVE_SECONDS
                    if fmt == "short"
                    else COHESION_DISSOLVE_SECONDS
                ),
                grade_filters=grade_filters,
                boundary_decisions=body_boundary_decisions,
                preserve_motion=approved_package or fmt == "podcast",
            )
        else:
            body_segments = []

        command = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
        for path in opening_paths_for_render:
            # Opening Director must obey the same one-pass stock rule as the body.
            # Never restart a short source from frame zero to fill an opening slot.
            command.extend(["-i", str(path)])
        for segment in body_segments:
            command.extend(["-i", str(segment)])
        command.extend(["-i", str(narration_path)])

        filters: list[str] = []
        labels: list[str] = []
        input_index = 0
        for opening_path, clip_seconds in zip(opening_paths_for_render, opening_durations):
            label = f"v{input_index}"
            labels.append(f"[{label}]")
            # Opening footage uses the exact same reference-match plan as body
            # footage; timing/asset selection remain untouched.
            grade = grade_filters.get(str(opening_path), "")
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1,fps=30"
            )
            if grade:
                vf = f"{vf},{grade}"
            source_seconds = max(0.01, probe_duration(opening_path))
            hold_seconds = max(0.0, float(clip_seconds) - source_seconds)
            if hold_seconds > 0.01:
                vf = f"{vf},tpad=stop_mode=clone:stop_duration={hold_seconds:.3f}"
            vf = f"{vf},trim=duration={clip_seconds:.3f},setpts=PTS-STARTPTS"
            filters.append(f"[{input_index}:v]{vf}[{label}]")
            input_index += 1
        for _segment in body_segments:
            label = f"v{input_index}"
            labels.append(f"[{label}]")
            # Already scaled, cropped, graded, trimmed (and dissolved where
            # applicable) by _build_section_body_segments - just reset PTS.
            filters.append(f"[{input_index}:v]setpts=PTS-STARTPTS[{label}]")
            input_index += 1
        filters.append(f"{''.join(labels)}concat=n={input_index}:v=1:a=0[vcat]")
        master_look = "null"
        if bw_cinematic:
            # Last creative grade on the whole content video, after source
            # palette-matching and owner-art colorbalance; before identity
            # composition and the later subtitle burn.
            master_look = "hue=s=0"
        elif not preserve_source_colors:
            master_lut = _write_master_look_lut(work_dir / "navy-gold-master-v6.cube", fmt=fmt)
            master_look = (
                f"lut3d=file='{_ffmpeg_filter_path(master_lut)}':interp=tetrahedral,"
                f"{CINEMATIC_FINISH_FILTER}"
            )
        if timeline:
            filters.append(
                f"[vcat]{master_look},"
                f"tpad=stop_mode=clone:stop_duration={duration:.3f},"
                f"trim=duration={duration:.3f},setpts=PTS-STARTPTS[vout]"
            )
        else:
            filters.append(f"[vcat]{master_look}[vout]")

        duration_limit = (
            ["-t", f"{duration:.3f}"]
            if timeline
            else ["-shortest"]
        )

        command.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[vout]",
                "-map",
                f"{input_index}:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-ar",
                "48000",
                "-movflags",
                "+faststart",
                *duration_limit,
                "-y",
                str(output_dir / ".timeline-body.mp4" if timeline else output_path),
            ]
        )
        _run(command, timeout=1800)
        if timeline:
            from clean_v2.timeline_render import render_identity_composition

            body_path = output_dir / ".timeline-body.mp4"
            try:
                render_identity_composition(
                    body_path,
                    output_path,
                    fmt=fmt,
                    timeline=timeline,
                )
            finally:
                body_path.unlink(missing_ok=True)
        edit_report = _write_edit_decision_contract(
            output_dir,
            fmt=fmt,
            paths=paths,
            durations=durations,
            opening_enabled=opening_enabled,
            body_boundary_decisions=body_boundary_decisions,
        )
        if visual_schedule:
            edit_report["shot_timing_owner"] = "measured_content_windows_and_authored_anchors"
            edit_report["identity_time_excluded_from_shots"] = True
            edit_report["slots"] = [{k: v for k, v in slot.items() if k != "path"} for slot in visual_schedule]
            edit_report["timing_precision"] = "section_exact_anchor_proportional_frame_quantized"
            (output_dir / "edit-decision-contract.json").write_text(
                json.dumps(edit_report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return output_path


def inspect_final(path: Path) -> dict[str, Any]:
    result = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        timeout=90,
    )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("ffprobe final inspection was not JSON") from None
    streams = payload.get("streams") or []
    video_rows = [item for item in streams if item.get("codec_type") == "video"]
    video_streams = len(video_rows)
    audio_streams = sum(1 for item in streams if item.get("codec_type") == "audio")
    width = int((video_rows[0] if video_rows else {}).get("width") or 0)
    height = int((video_rows[0] if video_rows else {}).get("height") or 0)
    duration = float((payload.get("format") or {}).get("duration") or 0)
    size = path.stat().st_size if path.is_file() else 0
    if video_streams < 1 or audio_streams < 1 or duration <= 1 or size < 10_000:
        raise RuntimeError(
            "final file failed structural inspection "
            f"video={video_streams} audio={audio_streams} duration={duration:.3f} size={size}"
        )
    return {
        "schema_version": 1,
        "status": "pass",
        "path": path.name,
        "size_bytes": size,
        "sha256": _sha256(path),
        "duration_seconds": round(duration, 3),
        "width": width,
        "height": height,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "quality_layers_executed": [],
    }
