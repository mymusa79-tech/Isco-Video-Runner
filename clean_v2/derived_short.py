"""Optional, offline extraction from a SUCCESS parent; never imports or calls TTS.

The first voice pass may expose approved sentence boundaries as measured chunks.
Extraction and retries only read the frozen video, audio and timing evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any, Mapping

from .contracts import atomic_write_json
from .production_package import section_text, spoken_text

INPUT_NAMES = ("final.mp4", "narration-mastered.wav", "timeline-first.json", "voice-sections.json",
               "script.json", "production.json", "derivative-context.json")
CAPTION_ROLES = {"topic", "outro", "promo_short", "cta_topic"}
# Text-free master kept beside the parent so a retry cuts the Short from it, not from the captioned final.
CLEAN_MASTER = "final-no-captions.mp4"
CLEAN_MASTER_MAX_BYTES = 400 * 1024 * 1024
# Every derived Short ends like a Nidaa Short: the clip plays untouched, then a short quiet beat after
# the last word and the owner's branded outro (icon + subscribe), exactly the standalone Short's outro.
OUTRO_QUIET_SECONDS = 0.45
# Two soft bell notes (A5 then E6) with exponential decay, ~0.9 s, played once as
# the closing card appears. Volume is relative to the speech bed.
_CHIME_EXPR = ("0.5*sin(2*PI*880*t)*exp(-5*t)"
               "+0.42*gte(t,0.16)*sin(2*PI*1318.5*(t-0.16))*exp(-6*(t-0.16))")
CTA_CHIME_SOURCE = f"aevalsrc='{_CHIME_EXPR}|{_CHIME_EXPR}':d=0.9:s=44100"
CTA_CHIME_VOLUME = 1.1
OUTRO_SECONDS = 67 / 30


def derivative_candidates(doc: Mapping[str, Any] | None) -> list[dict]:
    """The primary derivative first, then up to four extra Shorts from the same episode."""
    doc = doc or {}
    primary = doc.get("derivative")
    extras = [c for c in (doc.get("extra_derivatives") or []) if isinstance(c, dict)]
    return ([primary] if isinstance(primary, dict) else []) + extras


def window_performance(section_text: str, candidates: list[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """(window text, direction) for every derivative that carries its own `performance.direction`.

    The first voice pass already cuts the section at each derivative's start and end, so the
    fragment between those cuts is the Short's own passage and can be performed on its own terms.
    """
    flat = " ".join(str(section_text or "").split())
    found: list[tuple[str, str]] = []
    for candidate in candidates:
        direction = str((candidate.get("performance") or {}).get("direction") or "").strip()
        start = " ".join(str(candidate.get("start_text") or "").split())
        end = " ".join(str(candidate.get("end_text") or "").split())
        if not direction or not start or not end or flat.count(start) != 1:
            continue
        left = flat.index(start)
        right = flat.find(end, left)
        if right < 0:
            continue
        found.append((flat[left:right + len(end)], direction))
    return found


def direction_for_chunk(chunk_text: str, windows: list[tuple[str, str]]) -> str:
    """The derivative's own direction when this voice fragment lies inside its passage, else ''."""
    flat = " ".join(str(chunk_text or "").split())
    if len(flat) < 20:
        return ""
    for window, direction in windows:
        if flat in window:
            return direction
    return ""


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prefix(root: Path) -> str:
    return "podcast-short" if _read(root / "timeline-first.json")["format"] == "podcast" else "long-short"


def split_voice_units(units: list[tuple[str, str]], candidate: Mapping[str, str] | None) -> list[tuple[str, str]]:
    """Expose complete-sentence anchors in the SAME first synthesis pass.

    Text is never generated here. When a split continues a dialogue turn, carry
    its existing speaker label so Gemini cannot assign that fragment another voice.
    """
    if not candidate:
        return units
    start, end = str(candidate.get("start_text") or ""), str(candidate.get("end_text") or "")
    if not start or not end or not all(re.search(r"[.!؟!]$", x.strip()) for x in (start, end)):
        return units
    result = []
    for role, text in units:
        cuts = {0, len(text)}
        if role in CAPTION_ROLES:
            if text.count(start) == 1:
                cuts.add(text.index(start))
            if text.count(end) == 1:
                cuts.add(text.index(end) + len(end))
        boundaries = sorted(cuts)
        for left, right in zip(boundaries, boundaries[1:]):
            fragment = text[left:right].strip()
            # A cut immediately after "B: " must carry that label with the next
            # spoken words. Leaving a dangling label would make it part of A's text.
            fragment = re.sub(r"(?:^|\s)[AB]:\s*$", "", fragment).strip()
            if not fragment:
                continue
            before = list(re.finditer(r"(?<!\S)([AB]):\s*", text[:left]))
            if before and not re.match(r"[AB]:\s*", fragment):
                fragment = before[-1].group(1) + ": " + fragment
            result.append((role, fragment))
    if spoken_text(" ".join(t for _, t in result)) != spoken_text(" ".join(t for _, t in units)):
        raise RuntimeError("derivative_boundary_split_changed_approved_text")
    return result


def _audio_rows(root: Path) -> list[dict]:
    voice = _read(root / "voice-sections.json")
    texts = {(str(s["id"]), int(c["chunk"])): str(c.get("text") or "")
             for s in voice["sections"] for c in s["chunks"]}
    rows = []
    for unit in _read(root / "timeline-first.json")["audio_units"]:
        row = dict(unit)
        row["text"] = texts.get((str(unit["section_id"]), int(unit["chunk"])), "")
        rows.append(row)
    return rows


def freeze_primary(root: Path) -> dict:
    """Persist SUCCESS and hashes before attempting ANY optional derivative work."""
    root = Path(root)
    primary = root / "primary-success.json"
    if primary.is_file():
        return _read(primary)
    manifest = _read(root / "run-manifest.json")
    if manifest.get("status") != "pass":
        raise RuntimeError("derivative_requires_successful_parent")
    required = INPUT_NAMES[:5]
    if any(not (root / name).is_file() for name in required):
        raise RuntimeError("saved_parent_input_missing")
    report = {"schema_version": 1, "status": "SUCCESS", "format": manifest["format"],
              "files": {name: _hash(root / name) for name in INPUT_NAMES if (root / name).is_file()},
              "source": "final_master_qc_pass_before_optional_derivative"}
    atomic_write_json(primary, report)
    return report


def prepare_retry_source(root: Path) -> None:
    """Save text/timing/caption events with the accepted audio; no network calls."""
    from .podcast_captions import build_events
    root = Path(root)
    context_path = root / "derivative-context.json"
    if not context_path.is_file():
        rows = _audio_rows(root)
        events, timing = build_events(root, fmt="short", caption_roles=CAPTION_ROLES)
        doc = _read(root / "production.json") if (root / "production.json").is_file() else {}
        atomic_write_json(context_path, {"schema_version": 1, "rows": rows, "events": events,
                                         "caption_timing": timing, "candidate": doc.get("derivative"),
                                         "extra_candidates": doc.get("extra_derivatives") or [],
                                         "format": _read(root / "timeline-first.json")["format"]})
    primary = _read(root / "primary-success.json")
    primary["files"]["derivative-context.json"] = _hash(context_path)
    atomic_write_json(root / "primary-success.json", primary)
    archive = root / "derivative-source.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for name in (*INPUT_NAMES[1:], "primary-success.json"):
            if (root / name).is_file():
                out.write(root / name, name)
        clean = root / CLEAN_MASTER
        if clean.is_file() and 0 < clean.stat().st_size <= CLEAN_MASTER_MAX_BYTES:
            out.write(clean, CLEAN_MASTER, compress_type=zipfile.ZIP_STORED)


def verify_primary(root: Path) -> dict:
    primary = _read(root / "primary-success.json")
    if primary.get("status") != "SUCCESS":
        raise RuntimeError("parent_success_not_frozen")
    for name, digest in primary["files"].items():
        if name not in INPUT_NAMES or not (root / name).is_file() or _hash(root / name) != digest:
            raise RuntimeError("saved_parent_input_changed_or_missing:" + str(name))
    return primary


def _selection(context: Mapping[str, Any], doc: Mapping[str, Any]) -> tuple[dict | None, str]:
    rows = context["rows"]
    requested = context.get("candidate")
    approved = spoken_text(" ".join(section_text(s) for s in doc.get("script", {}).get("sections", [])))
    if requested:
        start, end = requested["start_text"], requested["end_text"]
        if not all(re.search(r"[.!؟!]$", s.strip()) for s in (start, end)):
            return None, "candidate_requires_complete_sentence_boundaries"
        if approved and (approved.count(start) != 1 or approved.count(end) != 1):
            return None, "candidate_text_missing_or_ambiguous_in_approved_script"
        if approved:
            position = approved.index(start)
            if position and approved[:position].rstrip()[-1] not in ".!؟!":
                return None, "candidate_starts_inside_a_sentence"
        # A complete approved turn may span several measured TTS chunks. Align
        # against the concatenated text of contiguous topic units, then require
        # both requested boundaries to coincide with actual audio-unit edges.
        groups: list[list[tuple[int, str, int, int]]] = []
        current: list[tuple[int, str, int, int]] = []
        current_section = None
        for index, unit in enumerate(rows):
            section_id = str(unit.get("section_id") or "")
            role = str(unit.get("role") or "")
            part = spoken_text(str(unit.get("text") or ""))
            if not part or role not in CAPTION_ROLES:
                if current:
                    groups.append(current)
                    current = []
                current_section = None
                continue
            if current and section_id != current_section:
                groups.append(current)
                current = []
            current_section = section_id
            current.append((index, part, 0, 0))
        if current:
            groups.append(current)

        aligned: list[tuple[int, int]] = []
        for group in groups:
            pieces: list[str] = []
            offsets: list[tuple[int, int, int]] = []
            cursor = 0
            for index, part, _, _ in group:
                if pieces:
                    cursor += 1
                left = cursor
                pieces.append(part)
                cursor += len(part)
                offsets.append((index, left, cursor))
            combined = " ".join(pieces)
            start_positions = [m.start() for m in re.finditer(re.escape(start), combined)]
            end_positions = [m.end() for m in re.finditer(re.escape(end), combined)]
            if len(start_positions) != 1 or len(end_positions) != 1:
                continue
            first = next((index for index, left, _ in offsets if left == start_positions[0]), None)
            last = next((index for index, _, right in offsets if right == end_positions[0]), None)
            if first is not None and last is not None and first <= last:
                aligned.append((first, last))
        if len(aligned) != 1:
            return None, "candidate_not_uniquely_aligned_to_saved_audio_units"
        selected = rows[aligned[0][0]:aligned[0][1] + 1]
    else:
        def complete_sentence_unit(unit):
            text = spoken_text(unit["text"])
            if not re.search(r"[.!؟!]$", text):
                return False
            # A bounded voice chunk may have been split at a word limit. A
            # measured duration alone does not make that a complete excerpt.
            return bool(approved) and any(
                match.start() == 0 or approved[:match.start()].rstrip()[-1] in ".!؟!"
                for match in re.finditer(re.escape(text), approved)
            )
        valid = [u for u in rows if u["role"] in CAPTION_ROLES and u["text"]
                 and 7 <= float(u["end"]) - float(u["start"]) <= 60 and complete_sentence_unit(u)]
        # The old measured Podcast promo is preferred when it exists.
        valid.sort(key=lambda u: (u["role"] != "promo_short", abs(float(u["end"])-float(u["start"])-25)))
        if not valid:
            return None, "no_existing_complete_7_60_second_topic_unit"
        selected = [valid[0]]
    duration = float(selected[-1]["end"]) - float(selected[0]["start"])
    if not 7 <= duration <= 60:
        return None, "candidate_duration_outside_7_60_seconds"
    text = " ".join(u["text"] for u in selected)
    if context["format"] == "podcast":
        turns = [t for s in doc.get("script", {}).get("sections", []) for t in s.get("turns", [])]
        if turns:
            from .media import _gemini38_dialogue_turns
            selected_turns = _gemini38_dialogue_turns(text)
            first = selected_turns[0][1] if selected_turns else ""
            last = selected_turns[-1][1] if selected_turns else ""
            if not first or not any(spoken_text(t["text"]).startswith(first) for t in turns) or not any(spoken_text(t["text"]).endswith(last) for t in turns):
                return None, "podcast_candidate_must_keep_complete_turn_boundaries"
        speakers = re.findall(r"(?<!\S)([AB]):", text)
        if speakers and speakers[-1] == "A":
            return None, "podcast_candidate_ends_with_unanswered_question"
    return {"start": float(selected[0]["start"]), "end": float(selected[-1]["end"]),
            "text": text, "section_id": selected[0]["section_id"],
            "selection_basis": "approved_exact_text_measured_audio_units" if requested else "existing_measured_topic_unit",
            "hook": str((requested or {}).get("hook") or "").strip()}, ""


def _teaser_cta_ass(duration: float, *, podcast: bool) -> str:
    """Visual-only closing invitation over the existing final five seconds.

    Never trims speech, modifies audio, or extends the measured excerpt.
    """
    start = max(0.0, duration - 5.0)
    end = max(start, duration - 0.08)
    from .podcast_captions import BAR_ALPHA_ASS, BAR_COLOUR_ASS, GOLD_ASS, _rounded_card

    # Two big lines: white call, gold payoff word (148pt reads clearly on a phone).
    gold = "{\\1c" + GOLD_ASS + "}"
    message = ("شاهد البودكاست\\N" + gold + "كاملًا") if podcast else ("شاهد الحلقة\\N" + gold + "كاملة")

    # Navy + gold card (same identity as the captions), high enough to clear them.
    left, right, top, bottom = 40, 1040, 120, 500
    stamp = f"{_ass_clock(start)},{_ass_clock(end)}"
    fade = r"\fad(260,200)"

    def shape(colour: str, alpha: str, extra: str = "") -> str:
        return f"{{\\an7\\pos(0,0){fade}\\1c{colour}\\1a{alpha}\\bord0\\shad0{extra}\\p1}}"

    return (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        "Style: Teaser,Cairo,148,&H00FFFFFF,&H00FFFFFF,&H00121B29,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,5,100,100,0,1\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        f"Dialogue: 0,{stamp},Teaser,shade,0,0,0,,"
        f"{shape('&H000000&', '&H78&', chr(92) + 'blur16')}{_rounded_card(left, top + 10, right, bottom + 10, 44)}{{\\p0}}\n"
        f"Dialogue: 1,{stamp},Teaser,card,0,0,0,,"
        f"{shape(BAR_COLOUR_ASS, BAR_ALPHA_ASS)}{_rounded_card(left, top, right, bottom, 44)}{{\\p0}}\n"
        f"Dialogue: 2,{stamp},Teaser,rim,0,0,0,,"
        f"{{\\an7\\pos(0,0){fade}\\1a&HFF&\\3c{GOLD_ASS}\\3a&H60&\\bord2\\shad0\\p1}}"
        f"{_rounded_card(left, top, right, bottom, 44)}{{\\p0}}\n"
        f"Dialogue: 2,{stamp},Teaser,accent,0,0,0,,"
        f"{shape(GOLD_ASS, '&H00&')}{_rounded_card(right - 52, top + 36, right - 42, bottom - 36, 5)}{{\\p0}}\n"
        f"Dialogue: 3,{stamp},Teaser,line,0,0,0,,"
        f"{{\\an5\\pos(520,{(top + bottom) // 2}){fade}\\fscx86\\fscy86\\t(0,260,\\fscx100\\fscy100)}}{message}\n"
    )


def _outro_for(root: Path) -> Path:
    """The outro of the channel the episode belongs to: Ala Mahl is its own channel, never Nidaa's logo."""
    from . import identity_sequence as identity
    try:
        template = str(_read(Path(root) / "production.json").get("template") or "")
    except (OSError, ValueError):
        template = ""
    return identity._ALA_MAHL_OUTRO if template in {"ala_mahl", "ala_mahl_dialogue"} else identity._SHORT_OUTRO


def identity_sequence_outro_nidaa() -> Path:
    from . import identity_sequence as identity
    return identity._SHORT_OUTRO


def _hook_ass(text: str, duration: float) -> str:
    """Visual-only opening line over the first ~2.6 s (never touches speech or timing).

    Same navy + gold card as the closing invitation, so the Short opens and closes in one identity.
    It always ends before the closing card starts.
    """
    from .podcast_captions import BAR_ALPHA_ASS, BAR_COLOUR_ASS, GOLD_ASS, _rounded_card

    end = max(0.5, min(2.6, duration - 5.0 - 0.1))
    stamp = f"{_ass_clock(0.15)},{_ass_clock(end)}"
    left, right, top, bottom = 40, 1040, 120, 500
    fade = r"\fad(220,220)"
    body = text.replace("\\", " ").replace("{", "(").replace("}", ")")
    # Big and readable on a phone: one line up to 14 characters, otherwise two balanced
    # lines (WrapStyle 2 never wraps by itself, so the break is explicit and the size drops
    # with the length so no line leaves the card).
    size = 130
    if len(body) > 14:
        words = body.split()
        cut = min(range(1, len(words)), key=lambda i: abs(len(" ".join(words[:i])) - len(" ".join(words[i:])))) if len(words) > 1 else 0
        if cut:
            body = " ".join(words[:cut]) + "\\N" + " ".join(words[cut:])
        size = 116 if len(text) <= 28 else 94

    def shape(colour: str, alpha: str) -> str:
        return f"{{\\an7\\pos(0,0){fade}\\1c{colour}\\1a{alpha}\\bord0\\shad0\\p1}}"

    return (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        f"Style: Hook,Cairo,{size},&H00FFFFFF,&H00FFFFFF,&H00121B29,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,5,100,100,0,1\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        f"Dialogue: 1,{stamp},Hook,card,0,0,0,,{shape(BAR_COLOUR_ASS, BAR_ALPHA_ASS)}{_rounded_card(left, top, right, bottom, 44)}{{\\p0}}\n"
        f"Dialogue: 2,{stamp},Hook,rim,0,0,0,,"
        f"{{\\an7\\pos(0,0){fade}\\1a&HFF&\\3c{GOLD_ASS}\\3a&H60&\\bord2\\shad0\\p1}}"
        f"{_rounded_card(left, top, right, bottom, 44)}{{\\p0}}\n"
        f"Dialogue: 3,{stamp},Hook,line,0,0,0,,{{\\an5\\pos(540,{(top + bottom) // 2}){fade}}}{body}\n"
    )


def _ass_clock(seconds: float) -> str:
    centiseconds = max(0, round(seconds * 100))
    hours, rest = divmod(centiseconds, 360000)
    minutes, rest = divmod(rest, 6000)
    secs, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _extract_short(root: Path, context: Mapping[str, Any], window: Mapping[str, Any], prefix: str,
                   base: Mapping[str, Any], temporary: list, renderer=None) -> dict:
    """Cut one excerpt from the frozen master, burn its captions, verify it, and return its report."""
    from .media import render_derived_short, inspect_final, _run
    from .podcast_captions import build_ass, build_srt
    from .short_timed_text import _filter_escape_path
    raw, final = root / f".{prefix}-raw.mp4", root / f".{prefix}-captioned.mp4"
    temporary += [raw, final]
    # Podcast burns long captions into final.mp4; cut from the caption-free
    # master when this run kept one (retry from a release has final.mp4 only).
    source_video = root / CLEAN_MASTER
    if not source_video.is_file():
        source_video = root / "final.mp4"
    (renderer or render_derived_short)(source_video, raw,
        start_seconds=window["start"], end_seconds=window["end"], maximum_seconds=60)
    events = [dict(e, start=round(float(e["start"])-window["start"], 3),
                    end=round(float(e["end"])-window["start"], 3)) for e in context["events"]
              if float(e["start"]) >= window["start"]-0.01 and float(e["end"]) <= window["end"]+0.01]
    if not events:
        raise RuntimeError("derived_caption_events_missing")
    ass = root / f"{prefix}.ass"
    ass.write_text(build_ass(events, fmt="short"), encoding="utf-8")
    (root / f"{prefix}.srt").write_text(build_srt(events), encoding="utf-8")
    cta_ass = root / f"{prefix}-teaser-cta.ass"
    cta_ass.write_text(_teaser_cta_ass(window["end"] - window["start"],
                                      podcast=context["format"] == "podcast"), encoding="utf-8")
    # Show the invitation over the final five seconds while preserving
    # every spoken word and the original measured clip duration.
    excerpt_duration = window["end"] - window["start"]
    filters = "ass='" + _filter_escape_path(ass) + "',ass='" + _filter_escape_path(cta_ass) + "'"
    hook = str(window.get("hook") or "").strip()
    if hook and excerpt_duration >= 7.0:
        hook_ass = root / f"{prefix}-hook.ass"
        hook_ass.write_text(_hook_ass(hook, excerpt_duration), encoding="utf-8")
        filters += ",ass='" + _filter_escape_path(hook_ass) + "'"
    outro_asset = _outro_for(root)
    if not outro_asset.is_file():
        raise RuntimeError("derived_short_outro_asset_missing")
    # A short generated two-note chime marks the start of the closing card. It is
    # synthesised by ffmpeg (no third-party audio, no licence), mixed under the
    # speech, and never trims or moves a spoken word.
    chime_delay_ms = int(round(max(0.0, excerpt_duration - 5.0) * 1000))
    graph = (
        f"[0:v]setsar=1,fps=30,format=yuv420p,tpad=stop_mode=clone:stop_duration={OUTRO_QUIET_SECONDS}[v0];"
        "[1:v]setsar=1,fps=30,format=yuv420p[v1];"
        f"[0:a]aresample=44100,aformat=channel_layouts=stereo,apad=pad_dur={OUTRO_QUIET_SECONDS}[a0s];"
        f"[2:a]aformat=channel_layouts=stereo,volume={CTA_CHIME_VOLUME},adelay={chime_delay_ms}:all=1[chime];"
        "[a0s][chime]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[a0];"
        "[1:a]aresample=44100,aformat=channel_layouts=stereo[a1];"
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]"
    )
    _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw), "-i", str(outro_asset),
          "-f", "lavfi", "-i", CTA_CHIME_SOURCE,
          "-filter_complex", f"[0:v]{filters}[cv];" + graph.replace("[0:v]", "[cv]", 1),
          "-map", "[v]", "-map", "[a]",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
          "-c:a", "aac", "-b:a", "192k", str(final)], timeout=900)
    qc = inspect_final(final)
    total_duration = excerpt_duration + OUTRO_QUIET_SECONDS + OUTRO_SECONDS
    if (qc["width"], qc["height"]) != (1080, 1920) or abs(qc["duration_seconds"]-total_duration) > 0.3:
        raise RuntimeError("derived_short_stream_or_duration_mismatch")
    final.replace(root / f"{prefix}.mp4")
    atomic_write_json(root / f"{prefix}-qc.json", {**qc, "status": "pass"})
    report = {**base, **window, "status": "pass", "file": f"{prefix}.mp4", "width": 1080, "height": 1920,
              "duration_seconds": qc["duration_seconds"], "caption_timing": context["caption_timing"],
              "clip_boundary_timing": "exact_saved_audio_units", "word_level_alignment_claimed": False,
              "source_video": source_video.name, "teaser_cta_seconds": 5,
              "teaser_cta_over_original_speech": True,
              "teaser_cta_chime": True,
              "outro": _outro_for(root).stem, "outro_seconds": round(OUTRO_QUIET_SECONDS + OUTRO_SECONDS, 3),
              "clip_seconds": round(excerpt_duration, 3),
              "hook_text": str(window.get("hook") or "") or None,
              "final_master_qc_status": "pass"}
    return report


def _load_doc(root: Path, context: Mapping[str, Any]) -> dict:
    if (root / "production.json").is_file():
        return _read(root / "production.json")
    # TXT and the legacy flow have the same approved script/timing
    # checkpoint, even though they have no production.json manifest.
    from .media import _gemini38_dialogue_turns
    saved = _read(root / "script.json")
    sections = []
    for section in saved["sections"]:
        text = section["narration"]
        turns = _gemini38_dialogue_turns(text) if context["format"] == "podcast" else []
        sections.append({"turns": [{"speaker": speaker, "text": words} for speaker, words in turns]}
                        if turns else {"text": text})
    return {"script": {"sections": sections}}


def attempt(root: Path, *, renderer=None) -> dict:
    """Optional extraction; failure is a report, never a parent-production error."""
    root = Path(root)
    prefix = "derived-short"
    base = {"schema_version": 1, "primary_status": "SUCCESS", "provider_calls_added": 0, "tts_calls_added": 0}
    temporary = []
    try:
        prefix = _prefix(root)
        freeze_primary(root)
        prepare_retry_source(root)
        verify_primary(root)
        context = _read(root / "derivative-context.json")
        doc = _load_doc(root, context)
        window, reason = _selection(context, doc)
        if window is None:
            report = {**base, "status": "skipped", "reason": reason}
        else:
            report = _extract_short(root, context, window, prefix, base, temporary, renderer)
    except Exception as exc:
        report = {**base, "status": "failed", "reason": f"{type(exc).__name__}:{str(exc)[:220]}"}
    finally:
        for path in temporary:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        atomic_write_json(root / f"{prefix}.json", report)
        atomic_write_json(root / "derivative-status.json", report)
        if report["status"] != "pass":
            (root / f"{prefix}.mp4").unlink(missing_ok=True)
            (root / f"{prefix}-qc.json").unlink(missing_ok=True)
    except OSError:
        pass  # An optional status-write failure cannot invalidate the accepted parent.
    return report


def attempt_extras(root: Path, *, renderer=None) -> list[dict]:
    """Cut the extra Shorts of the same episode (production.json `extra_derivatives`).

    Runs after `attempt` has frozen and verified the accepted parent. Offline like the primary:
    no TTS, no provider call. Each Short is independent: one failure never touches the parent,
    the primary Short or the other extras. Files are `<prefix>-2.mp4` ... `<prefix>-5.mp4`.
    """
    root = Path(root)
    context_path = root / "derivative-context.json"
    if not context_path.is_file():
        return []
    context = _read(context_path)
    candidates = [c for c in (context.get("extra_candidates") or []) if isinstance(c, dict)]
    if not candidates:
        return []
    base = {"schema_version": 1, "primary_status": "SUCCESS", "provider_calls_added": 0, "tts_calls_added": 0}
    reports: list[dict] = []
    taken: list[tuple[float, float]] = []
    try:
        primary = _read(root / "derivative-status.json")
        if primary.get("status") == "pass":
            taken.append((float(primary["start"]), float(primary["end"])))
    except (OSError, ValueError, KeyError):
        pass
    try:
        verify_primary(root)
        doc = _load_doc(root, context)
        prefix_root = _prefix(root)
    except Exception as exc:
        failure = {**base, "status": "failed", "reason": f"{type(exc).__name__}:{str(exc)[:200]}"}
        reports = [{**failure, "index": n} for n in range(2, 2 + len(candidates))]
        atomic_write_json(root / "derivative-extras.json", {"schema_version": 1, "shorts": reports})
        return reports
    for number, candidate in enumerate(candidates, 2):
        prefix = f"{prefix_root}-{number}"
        temporary: list = []
        try:
            window, reason = _selection({**context, "candidate": candidate}, doc)
            if window is not None and any(window["start"] < end and window["end"] > start for start, end in taken):
                window, reason = None, "candidate_overlaps_another_short_of_the_same_episode"
            if window is None:
                report = {**base, "status": "skipped", "reason": reason}
            else:
                report = _extract_short(root, context, window, prefix, base, temporary, renderer)
                taken.append((float(window["start"]), float(window["end"])))
        except Exception as exc:
            report = {**base, "status": "failed", "reason": f"{type(exc).__name__}:{str(exc)[:220]}"}
        finally:
            for path in temporary:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        report = {**report, "index": number}
        try:
            atomic_write_json(root / f"{prefix}.json", report)
            if report["status"] != "pass":
                (root / f"{prefix}.mp4").unlink(missing_ok=True)
                (root / f"{prefix}-qc.json").unlink(missing_ok=True)
        except OSError:
            pass
        reports.append(report)
    try:
        atomic_write_json(root / "derivative-extras.json", {"schema_version": 1, "shorts": reports})
    except OSError:
        pass
    return reports


def restore_retry_source(archive: Path, root: Path) -> None:
    allowed = set(INPUT_NAMES[1:]) | {"primary-success.json", CLEAN_MASTER}
    with zipfile.ZipFile(archive) as source:
        names = source.namelist()
        if len(names) != len(set(names)) or not set(names) <= allowed or sum(i.file_size for i in source.infolist()) > 1024*1024*1024:
            raise RuntimeError("unsafe_derivative_retry_source")
        for name in names:
            destination = root / name
            if destination.exists():
                raise RuntimeError("retry_source_would_replace_existing_input")
            destination.write_bytes(source.read(name))
    verify_primary(root)


def warning_text(report: Mapping[str, Any]) -> str:
    reason = str(report.get("reason") or "no_valid_clip")
    meanings = {
        "candidate_requires_complete_sentence_boundaries": "حدود المقطع لا تنتهي بجمل كاملة",
        "candidate_not_uniquely_aligned_to_saved_audio_units": "تعذر ربط الحدود النصية بتوقيت صوت محفوظ واضح",
        "candidate_text_missing_or_ambiguous_in_approved_script": "الحدود النصية مفقودة أو مكررة في النص المعتمد",
        "candidate_starts_inside_a_sentence": "بداية المقطع تقع وسط جملة",
        "candidate_crosses_identity_or_silence": "المقطع يمر عبر الهوية أو وقفة بنيوية",
        "candidate_duration_outside_7_60_seconds": "مدة المقطع خارج نطاق 7–60 ثانية",
        "no_existing_complete_7_60_second_topic_unit": "لا يوجد مقطع متصل صالح بمدة 7–60 ثانية",
        "podcast_candidate_must_keep_complete_turn_boundaries": "المقطع يقطع دور أحد المتحدثين",
        "podcast_candidate_ends_with_unanswered_question": "المقطع ينتهي بسؤال دون جوابه",
    }
    detail = meanings.get(reason, "تعذر الاستخراج أو المونتاج: " + reason[:180])
    return "⚠️ الفيديو الأساسي نجح وهو جاهز. لم يُنتج الشورت المشتق. السبب: " + detail + ". يمكن إعادة المشتق وحده دون توليد صوت جديد."


def main() -> None:
    parser = argparse.ArgumentParser(description="Retry ONLY a derivative from frozen successful parent inputs; no TTS.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--restore-source", type=Path)
    args = parser.parse_args()
    if args.restore_source:
        restore_retry_source(args.restore_source, args.output)
    print(json.dumps(attempt(args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()
