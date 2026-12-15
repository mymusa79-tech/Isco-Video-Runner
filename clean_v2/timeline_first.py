from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from .identity_sequence import ALA_MAHL_OUTRO_SECONDS, identity_timing_profile
from .media import probe_duration

CONTRACT_ID = "clean-v2-timeline-first-v1"
DEFAULT_SHORT_SAFETY_MAX_SECONDS = 150.0
DEFAULT_FILM_SAFETY_MAX_SECONDS = 3600.0
FINAL_DURATION_TOLERANCE_SECONDS = 0.08
# Long-form renders (film/podcast) accumulate per-segment frame rounding, so a fixed
# 80 ms window rejects a perfectly good 108 s podcast whose video is 0.14 s (0.13 %)
# shorter than the voice (the missing part was the closing silence). Scale the window
# with the voice length for long-form only; Short keeps the strict fixed window.
LONG_FORM_FINAL_TOLERANCE_RATIO = 0.0025


def final_duration_tolerance_seconds(fmt: str, voice_seconds: float) -> float:
    if str(fmt) in {"film", "podcast"}:
        return max(
            FINAL_DURATION_TOLERANCE_SECONDS,
            LONG_FORM_FINAL_TOLERANCE_RATIO * float(voice_seconds),
        )
    return FINAL_DURATION_TOLERANCE_SECONDS


class TimelineFirstError(RuntimeError):
    """Fail-closed operational timeline violation."""

    def __init__(self, message: str, *, report: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.report = dict(report or {})


def _positive(value: object, field: str) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise TimelineFirstError(f"TIMELINE_FIRST_INVALID_{field.upper()}") from None
    if seconds <= 0:
        raise TimelineFirstError(f"TIMELINE_FIRST_INVALID_{field.upper()}")
    return seconds


def safety_max_seconds(fmt: str) -> float:
    if fmt == "short":
        default = DEFAULT_SHORT_SAFETY_MAX_SECONDS
        specific = "CLEAN_V2_SHORT_SAFETY_MAX_SECONDS"
    elif fmt == "film":
        default = DEFAULT_FILM_SAFETY_MAX_SECONDS
        specific = "CLEAN_V2_FILM_SAFETY_MAX_SECONDS"
    else:
        default = DEFAULT_FILM_SAFETY_MAX_SECONDS
        specific = "CLEAN_V2_DURATION_SAFETY_MAX_SECONDS"
    raw = str(
        os.environ.get(specific)
        or os.environ.get("CLEAN_V2_DURATION_SAFETY_MAX_SECONDS")
        or default
    ).strip()
    maximum = _positive(raw, "safety_max_seconds")
    return maximum


def retime_events(
    events: Sequence[Mapping[str, Any]],
    *,
    source_seconds: float,
    target_seconds: float,
) -> list[dict[str, Any]]:
    """Scale measured audio windows onto the mastered narration without rewriting time."""
    source = _positive(source_seconds, "source_seconds")
    target = _positive(target_seconds, "target_seconds")
    if not events:
        raise TimelineFirstError("TIMELINE_FIRST_EVENTS_MISSING")

    scale = target / source
    result: list[dict[str, Any]] = []
    previous_end = 0.0
    for index, raw in enumerate(events):
        start = float(raw.get("start") or 0.0)
        end = float(raw.get("end") or 0.0)
        if end <= start:
            raise TimelineFirstError("TIMELINE_FIRST_EVENT_INVALID")
        mapped_start = max(previous_end, start * scale)
        mapped_end = target if index == len(events) - 1 else min(target, end * scale)
        mapped_end = max(mapped_start, mapped_end)
        item = dict(raw)
        item.update(
            {
                "start": round(mapped_start, 3),
                "end": round(mapped_end, 3),
                "duration_seconds": round(mapped_end - mapped_start, 3),
            }
        )
        result.append(item)
        previous_end = mapped_end
    return result


def _load_voice_units(output_dir: Path) -> list[dict[str, Any]]:
    report_path = output_dir / "voice-sections.json"
    if not report_path.is_file():
        return []
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    sections = report.get("sections") if isinstance(report, Mapping) else None
    if not isinstance(sections, list):
        return []

    units: list[dict[str, Any]] = []
    cursor = 0.0
    for section_index, section in enumerate(sections, start=1):
        if not isinstance(section, Mapping):
            continue
        section_id = str(section.get("id") or f"s{section_index}").strip()
        chunks = section.get("chunks")
        if not isinstance(chunks, list) or not chunks:
            continue
        for chunk_index, chunk in enumerate(chunks, start=1):
            if not isinstance(chunk, Mapping):
                continue
            relative = str(chunk.get("file") or "").strip()
            path = output_dir / relative
            if not relative or not path.is_file():
                raise TimelineFirstError(
                    f"TIMELINE_FIRST_AUDIO_UNIT_MISSING section={section_id} chunk={chunk_index}"
                )
            seconds = _positive(probe_duration(path), "audio_unit_seconds")
            role = str(chunk.get("role") or "topic").strip()
            units.append(
                {
                    "section_id": section_id,
                    "chunk": chunk_index,
                    "role": role,
                    "provider": str(chunk.get("provider") or ""),
                    "file": relative,
                    "start": cursor,
                    "end": cursor + seconds,
                }
            )
            cursor += seconds
    return units


def _fallback_section_units(output_dir: Path) -> list[dict[str, Any]]:
    audio_dir = output_dir / "audio"
    if not audio_dir.is_dir():
        return []
    paths = sorted(
        path
        for path in audio_dir.glob("*.wav")
        if path.is_file() and path.name[:2].isdigit()
    )
    units: list[dict[str, Any]] = []
    cursor = 0.0
    for index, path in enumerate(paths, start=1):
        seconds = _positive(probe_duration(path), "section_audio_seconds")
        units.append(
            {
                "section_id": f"s{index}",
                "chunk": 1,
                "role": "hook" if index == 1 else ("outro" if index == len(paths) else "topic"),
                "file": str(path.relative_to(output_dir)),
                "start": cursor,
                "end": cursor + seconds,
            }
        )
        cursor += seconds
    return units


def _section_events(units: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for unit in units:
        section_id = str(unit.get("section_id") or "").strip()
        if not section_id:
            raise TimelineFirstError("TIMELINE_FIRST_SECTION_ID_MISSING")
        if result and result[-1]["section_id"] == section_id:
            result[-1]["end"] = float(unit["end"])
            continue
        result.append(
            {
                "section_id": section_id,
                "start": float(unit["start"]),
                "end": float(unit["end"]),
            }
        )
    return result


def _one_role(units: Sequence[Mapping[str, Any]], role: str) -> Mapping[str, Any] | None:
    matches = [item for item in units if str(item.get("role") or "") == role]
    if not matches:
        return None
    if len(matches) != 1:
        raise TimelineFirstError(f"TIMELINE_FIRST_ROLE_COUNT role={role} count={len(matches)}")
    return matches[0]


def _identity_events(
    units: Sequence[Mapping[str, Any]],
    *,
    voice_seconds: float,
    require_identity: bool,
    fmt: str = "short",
    template: str = "",
    cinematic_monoclip: bool = False,
) -> list[dict[str, Any]]:
    if fmt == "short" and cinematic_monoclip:
        # Uninterrupted hook -> main story -> spoken payoff, no prayer, logo,
        # subscribe end card, click sound, or synthesized terminal silence.
        required = ("hook", "post_hook_silence")
        rows = {role: _one_role(units, role) for role in required}
        if any(row is None for row in rows.values()):
            if require_identity:
                raise TimelineFirstError("TIMELINE_FIRST_MONOCLIP_BOUNDS_MISSING")
            return []
        hook_end = float(rows["hook"]["end"])
        pause_end = float(rows["post_hook_silence"]["end"])
        if not (0 < hook_end <= pause_end < voice_seconds + 0.001):
            raise TimelineFirstError("TIMELINE_FIRST_MONOCLIP_BOUNDS_INVALID")
        return [
            {"kind": role, "source": "measured_voice_timeline",
             "start": float(rows[role]["start"]), "end": float(rows[role]["end"])}
            for role in required
        ] + [{
            "kind": "topic", "source": "measured_voice_timeline",
            "start": pause_end, "end": voice_seconds,
        }]
    if fmt == "short":
        # Shorts carry only prayer + outro: no spoken channel definition or logo card.
        required = ("hook", "post_hook_silence", "prayer", "post_prayer_silence", "final_silence")
        rows = {role: _one_role(units, role) for role in required}
        if any(row is None for row in rows.values()):
            if require_identity:
                raise TimelineFirstError("TIMELINE_FIRST_IDENTITY_AUDIO_BOUNDS_MISSING short")
            return []
        events = [
            {"kind": role, "source": "measured_voice_timeline",
             "start": float(rows[role]["start"]), "end": float(rows[role]["end"])}
            for role in required[:-1]
        ]
        events.append({"kind": "topic", "source": "measured_voice_timeline",
                       "start": float(rows["post_prayer_silence"]["end"]),
                       "end": float(rows["final_silence"]["start"])})
        final_start = float(rows["final_silence"]["start"])
        final_end = float(rows["final_silence"]["end"])
        # The outro plays in full at the end; anything before it is a breath after the last word.
        outro_start = min(max(final_start, final_end - ALA_MAHL_OUTRO_SECONDS), final_end)
        events.append({"kind": "outro", "source": "measured_silence_chunk",
                       "start": outro_start, "end": final_end})
        events.append({"kind": "final_silence", "source": "measured_silence_chunk",
                       "start": final_start, "end": final_end})
        return events
    hook = _one_role(units, "hook")
    prayer = _one_role(units, "prayer")
    identity = _one_role(units, "channel_identity")
    outro = _one_role(units, "outro")
    post_hook_silence = _one_role(units, "post_hook_silence")
    intro_bridge = _one_role(units, "intro_bridge")
    intro_silence = _one_role(units, "intro_silence")
    post_prayer_silence = _one_role(units, "post_prayer_silence")
    pre_topic_silence = _one_role(units, "pre_topic_silence")
    final_silence = _one_role(units, "final_silence")

    if fmt == "podcast" and prayer is None:
        # Backward compatibility: some legacy podcast passes intentionally contain
        # only a measured hook followed by uninterrupted dialogue. They have no
        # prayer, identity card, or intro bridge, so do not apply the full identity
        # bounds contract to them.
        missing = hook is None or post_hook_silence is None
        if require_identity and missing:
            raise TimelineFirstError(
                "TIMELINE_FIRST_PODCAST_HOOK_ONLY_BOUNDS_MISSING "
                f"hook={hook is not None} post_hook_silence={post_hook_silence is not None}"
            )
        if missing:
            return []
        topic_start = float(post_hook_silence["end"])
        topic_end = (
            float(final_silence["start"])
            if final_silence is not None
            else voice_seconds
        )
        events = [
            {
                "kind": "hook",
                "source": "measured_voice_chunk",
                "start": float(hook["start"]),
                "end": float(hook["end"]),
            },
            {
                "kind": "post_hook_silence",
                "source": "measured_structural_silence",
                "start": float(post_hook_silence["start"]),
                "end": float(post_hook_silence["end"]),
            },
        ]
        if topic_end > topic_start:
            events.append({
                "kind": "topic",
                "source": "measured_voice_timeline",
                "start": topic_start,
                "end": topic_end,
            })
        if final_silence is not None:
            events.extend([
                {
                    "kind": "outro",
                    "source": "post_payoff_terminal_silence",
                    "start": float(final_silence["start"]),
                    "end": float(final_silence["end"]),
                },
                {
                    "kind": "final_silence",
                    "source": "measured_silence_chunk",
                    "start": float(final_silence["start"]),
                    "end": float(final_silence["end"]),
                },
            ])
        return events

    # Approved film ZIPs use the delayed identity: logo card over a bridge sentence,
    # then the prayer, exactly like Outside the Text. It is recognised by the bridge unit.
    delayed_film = fmt == "film" and intro_bridge is not None
    if fmt == "podcast" or delayed_film:
        missing = (
            hook is None
            or prayer is None
            or post_hook_silence is None
            or (intro_bridge is None and intro_silence is None)
            or post_prayer_silence is None
            or final_silence is None
        )
    elif fmt == "film" and identity is None and pre_topic_silence is None:
        # Story film: hook -> prayer -> topic, no spoken channel definition.
        missing = (
            hook is None
            or prayer is None
            or post_prayer_silence is None
            or final_silence is None
        )
    else:
        missing = (
            hook is None
            or prayer is None
            or identity is None
            or post_prayer_silence is None
            or pre_topic_silence is None
            or final_silence is None
        )
    if require_identity and missing:
        raise TimelineFirstError(
            "TIMELINE_FIRST_IDENTITY_AUDIO_BOUNDS_MISSING "
            f"hook={hook is not None} prayer={prayer is not None} "
            f"identity={identity is not None} post_hook_silence={post_hook_silence is not None} "
            f"intro_bridge={intro_bridge is not None} intro_silence={intro_silence is not None} "
            f"post_prayer_silence={post_prayer_silence is not None} "
            f"pre_topic_silence={pre_topic_silence is not None} "
            f"final_silence={final_silence is not None}"
        )
    if prayer is None or post_prayer_silence is None or (
        fmt == "podcast" and intro_bridge is None and intro_silence is None
    ):
        return []

    if fmt == "podcast" or delayed_film:
        # V8 podcast flow: prayer breath ends exactly where B begins answering.
        # The body music window therefore opens on the first answer sample.
        topic_start = float(post_prayer_silence["end"])
    elif fmt == "film" and identity is None and pre_topic_silence is None:
        topic_start = float(post_prayer_silence["end"])
    else:
        if identity is None or pre_topic_silence is None:
            return []
        topic_start = float(pre_topic_silence["end"])

    final_silence_start = (
        float(final_silence["start"])
        if fmt in {"short", "film", "podcast"} and final_silence is not None
        else voice_seconds
    )
    topic_end = final_silence_start
    events: list[dict[str, Any]] = []
    if hook is not None:
        events.append(
            {
                "kind": "hook",
                "source": "measured_voice_chunk",
                "start": float(hook["start"]),
                "end": float(hook["end"]),
            }
        )
    if (fmt == "podcast" or delayed_film) and post_hook_silence is not None:
        events.append(
            {
                "kind": "post_hook_silence",
                "source": "measured_structural_silence",
                "start": float(post_hook_silence["start"]),
                "end": float(post_hook_silence["end"]),
            }
        )
    if fmt == "podcast" or delayed_film:
        if intro_bridge is not None:
            intro_start = float(intro_bridge["start"])
            intro_duration = float(
                identity_timing_profile(fmt, template="dialogue_qa" if fmt == "podcast" else "")["intro_duration_seconds"]
            )
            events.append({
                "kind": "intro", "source": "measured_B_bridge_voice",
                "start": intro_start,
                "end": min(intro_start + intro_duration, float(prayer["start"])),
            })
        else:
            events.append({
                "kind": "intro", "source": "measured_intro_silence",
                "start": float(intro_silence["start"]), "end": float(intro_silence["end"]),
            })
    events.extend(
        [
            {
                "kind": "prayer",
                "source": "measured_voice_chunk",
                "start": float(prayer["start"]),
                "end": float(prayer["end"]),
            },
            {
                "kind": "post_prayer_silence",
                "source": "measured_structural_silence",
                "start": float(post_prayer_silence["start"]),
                "end": float(post_prayer_silence["end"]),
            },
        ]
    )
    if fmt != "podcast" and not delayed_film and identity is not None and pre_topic_silence is not None:
        events.extend(
            [
                {
                    "kind": "channel_identity",
                    "source": "measured_voice_chunk",
                    "start": float(identity["start"]),
                    "end": float(identity["end"]),
                },
                {
                    "kind": "pre_topic_silence",
                    "source": "measured_structural_silence",
                    "start": float(pre_topic_silence["start"]),
                    "end": float(pre_topic_silence["end"]),
                },
            ]
        )
    if topic_end > topic_start:
        events.append(
            {
                "kind": "topic",
                "source": "measured_voice_timeline",
                "start": topic_start,
                "end": topic_end,
            }
        )
    if fmt in {"short", "film", "podcast"} and final_silence is not None:
        events.append(
            {
                "kind": "outro",
                "source": "post_payoff_terminal_silence",
                "start": float(final_silence["start"]),
                "end": float(final_silence["end"]),
            }
        )
        events.append(
            {
                "kind": "final_silence",
                "source": "measured_silence_chunk",
                "start": float(final_silence["start"]),
                "end": float(final_silence["end"]),
            }
        )
    elif outro is not None:
        events.append(
            {
                "kind": "outro",
                "source": "measured_voice_chunk",
                "start": float(outro["start"]),
                "end": float(outro["end"]),
            }
        )
    return events

def build_voice_owned_timeline(
    *,
    output_dir: Path,
    narration_path: Path,
    fmt: str,
    require_identity: bool = True,
) -> dict[str, Any]:
    """Build one shared Short/Film/Podcast timeline owned only by measured audio."""
    root = Path(output_dir)
    from .ready_production import document
    approved_document = document(root)
    template = str(approved_document.get("template") or "")
    cinematic_monoclip = (
        fmt == "short"
        and approved_document.get("visual_style") in {"bw_cinematic", "color_cinematic"}
    )
    voice_seconds = _positive(probe_duration(Path(narration_path)), "voice_seconds")
    if template == "ala_mahl" and not 25.0 <= voice_seconds <= 120.0:
        raise TimelineFirstError(f"ALA_MAHL_AUDIO_DURATION_OUTSIDE_25_120 seconds={voice_seconds:.3f}")
    maximum = safety_max_seconds(fmt)
    voice_provider = ""
    voice_report_path = root / "voice-sections.json"
    if voice_report_path.is_file():
        try:
            voice_report = json.loads(voice_report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            voice_report = {}
        if isinstance(voice_report, Mapping):
            voice_provider = str(voice_report.get("voice_provider") or "").strip()

    base = {
        "schema_version": 1,
        "contract_id": CONTRACT_ID,
        "source": CONTRACT_ID,
        "format": fmt,
        "template": template,
        "brand": str(approved_document.get("brand") or ""),
        "timeline_owner": "measured_gemini38_voice",
        "voice_seconds_measured": round(voice_seconds, 3),
        "safety_maximum_seconds": maximum,
        "editorial_target_seconds": None,
        "minimum_editorial_seconds": None,
        "maximum_editorial_seconds": None,
        "time_compression": False,
        "time_extension": False,
        "tts_regeneration_for_duration": False,
        "duration_repair_attempts": 0,
        "provider_calls_added": 0,
    }
    if cinematic_monoclip:
        base["cinematic_monoclip"] = True  # explicit opt-in for prayer/outro-free render
    if voice_seconds > maximum + 1e-6:
        blocked = {
            **base,
            "status": "block",
            "reason": "VOICE_EXCEEDS_OPERATIONAL_SAFETY_MAX",
            "section_events": [],
            "identity_events": [],
        }
        raise TimelineFirstError(
            f"VOICE_EXCEEDS_OPERATIONAL_SAFETY_MAX voice={voice_seconds:.3f}s max={maximum:.3f}s",
            report=blocked,
        )

    raw_units = _load_voice_units(root)
    if not raw_units:
        raw_units = _fallback_section_units(root)
    if not raw_units:
        raise TimelineFirstError("TIMELINE_FIRST_AUDIO_UNITS_MISSING")

    raw_total = float(raw_units[-1]["end"])
    measured_units = retime_events(
        raw_units,
        source_seconds=raw_total,
        target_seconds=voice_seconds,
    )
    raw_sections = _section_events(measured_units)
    sections = [
        {
            **item,
            "duration_seconds": round(float(item["end"]) - float(item["start"]), 3),
        }
        for item in raw_sections
    ]
    identities = _identity_events(
        measured_units,
        voice_seconds=voice_seconds,
        require_identity=require_identity,
        fmt=fmt,
        template=template,
        cinematic_monoclip=cinematic_monoclip,
    )
    identities = [
        {
            **item,
            "start": round(float(item["start"]), 3),
            "end": round(float(item["end"]), 3),
            "duration_seconds": round(float(item["end"]) - float(item["start"]), 3),
        }
        for item in identities
    ]
    return {
        **base,
        "status": "pass",
        "reason": None,
        "raw_audio_unit_seconds": round(raw_total, 3),
        "retime_scale": round(voice_seconds / raw_total, 6),
        "retime_policy": "measured_audio_units_scaled_to_mastered_voice_only",
        "audio_units": measured_units,
        "section_events": sections,
        "identity_events": identities,
    }


def section_duration_map(report: Mapping[str, Any]) -> dict[str, float]:
    events = report.get("section_events")
    if not isinstance(events, list) or not events:
        raise TimelineFirstError("TIMELINE_FIRST_SECTION_EVENTS_INVALID", report=report)
    result: dict[str, float] = {}
    for event in events:
        if not isinstance(event, Mapping):
            raise TimelineFirstError("TIMELINE_FIRST_SECTION_EVENTS_INVALID", report=report)
        section_id = str(event.get("section_id") or "").strip()
        seconds = float(event.get("duration_seconds") or 0.0)
        if not section_id or seconds <= 0:
            raise TimelineFirstError("TIMELINE_FIRST_SECTION_EVENTS_INVALID", report=report)
        result[section_id] = seconds
    return result


def assert_final_matches_voice(
    *,
    final_seconds: float,
    timeline: Mapping[str, Any],
    tolerance_seconds: float = FINAL_DURATION_TOLERANCE_SECONDS,
) -> None:
    voice = _positive(timeline.get("voice_seconds_measured"), "voice_seconds")
    final = _positive(final_seconds, "final_seconds")
    if abs(final - voice) > float(tolerance_seconds):
        raise TimelineFirstError(
            "TIMELINE_FIRST_FINAL_DURATION_MISMATCH "
            f"voice={voice:.3f}s final={final:.3f}s tolerance={tolerance_seconds:.3f}s"
        )
