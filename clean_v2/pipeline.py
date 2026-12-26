from __future__ import annotations

import copy
from contextlib import nullcontext
import hashlib
import json
import os
import re
import shutil
import time
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .channel_persona import with_channel_persona
from .human_feel import with_human_feel
from .deadline import StageDeadlineError, stage_deadline
from .contextual_cta import ContextualCtaError
from .identity_sequence import (
    PODCAST_CHANNEL_DEFINITION,
    PODCAST_PRAYER_MARKER,
    PRAYER_SENTENCE,
    SHORT_CHANNEL_DEFINITION,
    SHORT_CHANNEL_DEFINITION_LEGACY,
    channel_definition,
    identity_timing_profile,
    assert_spoken_identity,
    inject_spoken_identity,
    _podcast_opening_hook,
)
from .contracts import (
    LONGFORM_NARRATIVE_FORMATS,
    atomic_write_json,
    compute_brief_sha256,
    load_approved_brief,
    require_exact_engine_sha,
    validate_narrative_identity,
    validate_plan,
    validate_script,
)
from .media import (
    GEMINI38_LITE_PROVIDER,
    GEMINI38_NIDAA_SHORT_PROVIDER,
    GEMINI38_STORY_PROVIDER,
    GEMINI38_TTS_MODEL,
    VoiceInfrastructureError,
    concat_wav_parts,
    inspect_final,
    probe_duration,
    render_derived_short,
    render_video,
)
from . import owner_pack
from .scene_review import PENDING_STATUS as PENDING_SCENE_REVIEW_STATUS, SceneReviewPending
from .structural_ai import structural_ai_flags
from .short_format import (
    ShortFormatError,
    SHORT_DURATION_SAFETY_MAX_SECONDS,
    COLD_OPEN_AS_SCENE,
    HUMAN_VOICE_NO_FILLER,
    INNER_DIALOGUE_VOICE_RULES,
    TEMPLATE_WRITING_DIRECTIVES,
    normalize_short_script_candidate,
    materialize_short_s3,
    normalize_short_visual_queries,
    safe_word_boundary_trim,
    select_short_template,
    short_contract_report,
    short_prompt_context,
    validate_short_duration,
    validate_short_dimensions,
    validate_short_hook_contract,
    normalize_short_practical_action,
    validate_short_practical_action,
    validate_short_practical_action_specificity,
    validate_short_script,
    validate_short_visual_safety,
)


from .visual_story import (
    CHANNEL_VISUAL_IDENTITY,
    VisualFamilyRepeatError,
    VisualWorldIdentityError,
    bind_visual_story_to_script,
    fallback_visual_story,
    repair_short_family_overuse,
    validate_visual_story,
    visual_action_family,
    visual_story_repair_context,
)

CINEMATIC_STAGE = "security_v1_cinematic_v2_m7_m11"
VISUAL_QA_STAGE = "final_cut_visual_qa"
# Telegram Runs #70 and #74 (2026-10-03): final_cut_visual_qa hung silently for
# 32-56 minutes with zero further log output, well past any individual
# provider's own request timeout (Gemini's SDK-level 90s included), then had
# to be cancelled by hand. Every per-call timeout in the vision cascade was
# confirmed present and correctly configured; the hang sat somewhere the
# per-call timeout did not actually bound (network/DNS/transport-level, not
# application logic -- the bounded-candidate-selection logic in Engine's
# visual_selection.py is itself provably finite). TEXT_AUDIT_STAGE already
# has exactly this kind of hard wall-clock backstop (stage_deadline, a
# SIGALRM-based cap that fires even when an inner call's own timeout does
# not); VISUAL_QA_STAGE never got the same protection. Generous relative to
# TEXT_AUDIT_DEADLINE_SECONDS because this stage legitimately does more
# network-bound work (multiple candidates x up to 5 providers each), but
# still far under the job's 90-minute ceiling and nowhere near the 32-56
# minute hangs actually observed -- the goal is turning a silent indefinite
# hang into a bounded, classified "infrastructure" failure the existing
# retry path already knows how to handle, not tuning for normal-case speed.
VISUAL_QA_DEADLINE_SECONDS = 20 * 60
OPENING_STAGE = "opening_director"
STRUCTURAL_AI_STAGE = "structural_ai_flags"
TEXT_AUDIT_STAGE = "text_audit"
TEXT_AUDIT_DEADLINE_SECONDS = 15 * 60
AUDIO_MASTERING_STAGE = "audio_mastering"
IDENTITY_STAGE = "narrative_identity"
VISUAL_BIND_STAGE = "visual_binding"
CTA_BIND_STAGE = "contextual_cta_binding"
POST_TEXT_VISUAL_BIND_STAGE = "post_text_visual_binding"
# Channel visual identity is host-owned and deterministic. If a provider omits
# the navy/gold markers, normalize that one field immediately instead of burning
# the next provider in the free-tier cascade. All other Planning validation stays
# unchanged and can still reject the candidate.
VISUAL_WORLD_REGEN_REJECTIONS_BEFORE_FALLBACK = 1
_PLANNING_FACTUALITY_RULE = (
    "Use precise scientific, psychological, medical, historical, legal, political, statistical or religious "
    "factual claims only when directly supported by APPROVED_RESEARCH_PACK. Never invent studies, numbers, "
    "quotes, experts or causation. This ceiling applies upstream to the plan itself: section purposes, the "
    "hook tension, payoff, writer anchors, and visual-story meaning must never promise a causal mechanism, "
    "hidden psychological process, or scientific explanation that the approved research cannot support. "
    "If a source is explicitly market-interest-only or says it does not establish causality, plan around an "
    "observable behavior, choice pattern, trade-off, consequence, or clearly framed interpretation instead "
    "of a hidden mechanism. Never tell the viewer that a feeling or behavior is 'not X but Y', or name one "
    "hidden psychological cause as the explanation, unless APPROVED_RESEARCH_PACK directly supports that "
    "causal contrast. Without that support, frame it as a measured possibility (may/sometimes/one possible "
    "reason) or stay with the observable pattern. If evidence is insufficient, use a modest non-technical "
    "observation or omit the claim."
)

_NON_CAUSAL_RESEARCH_MARKERS = (
    "does not establish causality",
    "does not prove causality",
    "correlation only",
    "لا يثبت السببية",
    "لا تثبت السببية",
    "لا يثبت علاقة سببية",
    "لا تثبت علاقة سببية",
)


def _non_causal_research_guidance(brief: Mapping[str, Any]) -> str:
    pack = brief.get("research_pack")
    if not isinstance(pack, list) or not pack:
        return ""
    haystack = json.dumps(pack, ensure_ascii=False, separators=(",", ":")).casefold()
    if not any(marker.casefold() in haystack for marker in _NON_CAUSAL_RESEARCH_MARKERS):
        return ""
    return (
        "NON_CAUSAL_RESEARCH_MODE: research does not establish causality. "
        "Do not write X-causes-Y, 'the real driver', or 'not X but Y'. "
        "Use an observable pattern, measured reframe, and supported practical implication; do not invent a hidden mechanism."
    )


# One lightweight editorial registry: no provider call, stage, or alternate pipeline.
# Film selects one of the nine established narrative shapes from approved input only.
# Podcast/خارج النص deliberately keeps one fixed house style instead of rotating shapes.
_LONGFORM_PROFILE_ORDER = (
    "story_analysis",
    "hypothesis_test",
    "paradox",
    "dialogue_qa",
    "inner_dialogue",
    "problem_reveal_solution",
    "connected_list",
    "question_answer",
    "direct_cinematic",
)
_LONGFORM_PROFILE_SIGNALS: dict[str, tuple[tuple[str, int], ...]] = {
    "direct_cinematic": (),
    "question_answer": (
        ("لماذا", 3), ("كيف", 2), ("هل", 2), ("سؤال", 4),
        ("ماذا", 1), ("ما الذي", 2),
    ),
    "dialogue_qa": (
        ("حوار", 7), ("سؤال وجواب", 8), ("اعتراض", 6), ("جدل", 5),
        ("وجهتا نظر", 7), ("وجهتي نظر", 7), ("مقابل", 3),
    ),
    "inner_dialogue": (
        ("قلت لنفسي", 8), ("أقول لنفسي", 8), ("في داخلي", 6),
        ("صوت داخلي", 6), ("ماذا لو", 5), ("أعتقد", 4), ("اشعر", 4),
        ("أشعر", 4), ("الخوف", 3), ("التردد", 4), ("الدافع", 2),
    ),
    "problem_reveal_solution": (
        ("مشكلة", 5), ("تفشل", 6), ("فشل", 5), ("السبب", 5),
        ("فخ", 5), ("حل", 3), ("لماذا تفشل", 7), ("استنزاف", 3),
        ("تعطّل", 4), ("تعطل", 4),
    ),
    "story_analysis": (
        ("قصة", 9), ("رحلة", 5), ("تجربة", 5), ("حدث", 5),
        ("رجل", 3), ("امرأة", 3), ("شخص", 2), ("بدأ من جديد", 6),
        ("سقط", 3), ("عاد", 3),
    ),
    "paradox": (
        ("مفارقة", 9), ("رغم", 5), ("كلما", 6), ("عكس", 5),
        ("تناقض", 7), ("لماذا كلما", 8),
    ),
    "hypothesis_test": (
        ("هل فعلا", 9), ("هل فعلًا", 9), ("هل حقا", 9), ("هل حقًا", 9),
        ("هل صحيح", 8), ("ماذا يحدث لو", 8), ("فرضية", 9),
        ("اختبار", 6), ("نجرب", 5), ("نجرّب", 5),
    ),
    "connected_list": (
        ("أسباب", 8), ("اسباب", 8), ("علامات", 8), ("خطوات", 8),
        ("طرق", 7), ("عادات", 4), ("أشياء", 4), ("اشياء", 4),
    ),
}
_LONGFORM_PROFILES: dict[str, dict[str, str]] = {
    "direct_cinematic": {
        "writing": "One flowing argument: immediate tension -> progressive understanding -> earned resolution. No chapter-list delivery. "
        + HUMAN_VOICE_NO_FILLER + " " + COLD_OPEN_AS_SCENE,
        "visual": "Progress through environment -> action/detail -> consequence/payoff. Favor real motion and spatial progression; change shot family only when meaning changes.",
        "voice": "direct_cinematic",
    },
    "question_answer": {
        "writing": "One Charon narrator asks sincere progressively deeper questions and answers them; never a flat FAQ and never A:/B: labels. "
        + HUMAN_VOICE_NO_FILLER,
        "visual": "Each question opens a visible uncertainty/tension; its answer must reveal new observable evidence, consequence, or wider context. Alternate scale or environment rather than repeating one prop.",
        "voice": "question_answer",
    },
    "dialogue_qa": {
        "writing": "A:/B: only. A is a concise intelligent challenger/questioner; B is the thoughtful answer. Every turn advances the same argument; no host/guest filler. "
        + HUMAN_VOICE_NO_FILLER,
        "visual": "Use a restrained two-position visual grammar without faces: challenge beats favor tighter unresolved details; answer beats widen or reveal consequence/context. Do not fake a studio interview.",
        "voice": "dialogue_qa",
    },
    "inner_dialogue": {
        "writing": "One Charon voice: felt friction -> believable self-question -> self-correction -> earned clarity. Never A:/B: labels or motivational preaching. "
        + HUMAN_VOICE_NO_FILLER + " " + COLD_OPEN_AS_SCENE,
        "visual": "Tight tactile friction -> pause/negative space -> changed action/state -> release. Keep the world intimate but not gloomy; the payoff must visibly change the opening state.",
        "voice": "inner_dialogue",
    },
    "problem_reveal_solution": {
        "writing": "Show the concrete problem, reveal the hidden mechanism, then derive one practical resolution. Advice comes only after mechanism. "
        + HUMAN_VOICE_NO_FILLER,
        "visual": "Problem state -> causal/mechanism cue -> intervention/change -> visible result. Do not illustrate every noun; each beat must prove the next causal step.",
        "voice": "problem_reveal_solution",
    },
    "story_analysis": {
        "writing": "Enter a concrete scene/event, let something change, analyze what it reveals, then land the implication. Never invent autobiography. "
        + HUMAN_VOICE_NO_FILLER + " " + COLD_OPEN_AS_SCENE,
        "visual": "Maintain scene continuity long enough to feel like a real mini-story, then use a distinct analytical cutaway and a consequence/payoff. Avoid unrelated montage.",
        "voice": "story_analysis",
    },
    "paradox": {
        "writing": "Open with one truthful contradiction, examine both sides, then resolve why both can appear true. Do not force a clever paradox. "
        + HUMAN_VOICE_NO_FILLER + " " + COLD_OPEN_AS_SCENE,
        "visual": "Use paired opposites or the same kind of action in visibly different states/results, then converge on one resolving image. Avoid decorative symbolism.",
        "voice": "paradox",
    },
    "hypothesis_test": {
        "writing": "State one plausible hypothesis, test it against approved everyday evidence/reasoning, then reach a measured conclusion. Never overclaim causation. "
        + HUMAN_VOICE_NO_FILLER + " " + COLD_OPEN_AS_SCENE,
        "visual": "Claim/state -> observable test/comparison -> evidence/consequence -> conclusion. Favor consistent real-world conditions over unrelated cinematic montage.",
        "voice": "hypothesis_test",
    },
    "connected_list": {
        "writing": "A connected sequence of reasons/steps where each item changes the argument. Never numbered clickbait, repeated setup, or interchangeable tips. "
        + HUMAN_VOICE_NO_FILLER,
        "visual": "Each reason/step gets a genuinely different action/environment family while retaining one visual world; progression matters more than counting items.",
        "voice": "connected_list",
    },
}
_PODCAST_FIXED_PROFILE = {
    "narrative_format": "dialogue_qa",
    "writing": (
        "خارج النص fixed listener-proxy dialogue: A speaks for the listener, asking the concrete question, doubt, "
        "or objection they are likely holding right now; B answers as the established channel voice. A is never a host, "
        "interviewer or guest introducer. No greetings, names, thanks, agreement filler, fake banter, or repeated acknowledgments. "
        "A and B are equal participants in a natural exchange, not interviewer and lecturer. Let each speak when their experience, "
        "objection, insight, or changed understanding genuinely advances the conversation; do not impose a fixed percentage or make "
        "A ask a sequence of short questions. Every turn must add a new fact, feeling, example, objection, or development. "
        "Each A or B turn is at most 45 Arabic words. At most three B turns in the entire episode may be 46-65 words; no turn may exceed 65. "
        "Let the episode usually unfold through 6-8 distinct reasoning beats inside the existing locked sections: deepen the same "
        "central question through a mechanism, concrete example, listener doubt/objection, useful distinction, consequence, and earned "
        "resolution as naturally relevant. These are thinking beats, not extra schema fields or forced alternation. "
        "A opens with one charged, self-contained question or observation. B's short bridge (4-12 words) is spoken under the 2.5-second identity card, then the prayer follows; B's first substantive answer after prayer responds directly and carries the first real insight. "
        "no greeting, no channel definition, no rephrasing A's question, and no generic warm-up sentence. "
        "Questions must sound like something a real listener would ask, not prompts written to feed an answer. "
        "After an answer, A can voice only the next genuine uncertainty or objection created by THAT answer, "
        "not an interview-style topic transition. B must answer its precise new gap before explaining more; "
        "one clear mechanism or distinction and a grounded everyday illustration usually beat several broad reassurances. "
        + HUMAN_VOICE_NO_FILLER
    ),
    "visual": (
        "One fixed خارج النص visual grammar: calm contained medium/wide compositions, tactile real interiors or contextual "
        "environments, side light and breathing room. A listener-proxy turn does NOT force a scene cut: keep the current unresolved "
        "scene when the idea has not changed, show the short A question as sparse Cairo key text for only a few seconds, then let the "
        "text disappear as B answers. Change the image only when B introduces a genuinely new mechanism, consequence, environment or "
        "state; when useful, move from a tighter unresolved detail on A to a wider/revealing context on B. Never fake two hosts, a studio "
        "interview, split-screen conversation, waveform wallpaper, or Short-like kinetic cutting. The visual layer must remain optional "
        "to understanding and feel like one continuous room around the conversation."
    ),
    "voice": "podcast_listener_proxy_qa",
}


def _narrative_semantic_key(value: object) -> str:
    text = " ".join(str(value or "").split()).casefold()
    text = re.sub(r"[\u064b-\u065f\u0670\u0640]", "", text)
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"}))
    return " ".join(re.sub(r"[^\w\u0600-\u06ff]+", " ", text).split())


def _narrative_signal_score(text: object, signals: tuple[tuple[str, int], ...]) -> int:
    normalized = f" {_narrative_semantic_key(text)} "
    return sum(
        weight
        for phrase, weight in signals
        if f" {_narrative_semantic_key(phrase)} " in normalized
    )


def _approved_longform_selection_text(brief: Mapping[str, Any]) -> tuple[str, str]:
    topic = " ".join(str(brief.get("approved_topic") or "").split()).strip()
    context_values = [
        brief.get("editorial_intent"),
        brief.get("emotional_goal"),
        brief.get("emotional_arc"),
    ]
    pack = brief.get("research_pack")
    if isinstance(pack, list):
        for row in pack[:6]:
            if isinstance(row, Mapping):
                context_values.extend((row.get("source_title"), row.get("claim_scope")))
    context = " ".join(" ".join(str(value or "").split()) for value in context_values if value)
    return topic, context


def _select_longform_narrative_profile(brief: Mapping[str, Any]) -> dict[str, Any]:
    fmt = str(brief.get("format") or "").strip()
    if fmt == "podcast":
        return {
            **_PODCAST_FIXED_PROFILE,
            "selection_basis": "podcast_fixed_house_style",
            "scores": {"direct_cinematic": 1},
            "extra_ai_calls": 0,
        }
    if fmt != "film":
        return {
            "narrative_format": "",
            "writing": "",
            "visual": "",
            "voice": "",
            "selection_basis": "not_longform",
            "scores": {},
            "extra_ai_calls": 0,
        }

    topic, context = _approved_longform_selection_text(brief)
    if not topic:
        raise RuntimeError("film_narrative_profile_requires_approved_topic")
    scores: dict[str, int] = {"direct_cinematic": 2}
    for name in LONGFORM_NARRATIVE_FORMATS:
        if name == "direct_cinematic":
            continue
        signals = _LONGFORM_PROFILE_SIGNALS.get(name, ())
        scores[name] = 3 * _narrative_signal_score(topic, signals) + _narrative_signal_score(context, signals)

    topic_key = f" {_narrative_semantic_key(topic)} "
    if " هل " in topic_key and " ام " in topic_key:
        scores["dialogue_qa"] += 9
    if re.search(r"(^|\s)\d+[\s:：-]", topic):
        scores["connected_list"] += 7

    # Specialized structures are fail-closed unless the approved input itself
    # contains enough evidence that the shape is natural rather than decorative.
    minimum_specialized = {
        "dialogue_qa": 10,
        "story_analysis": 12,
        "paradox": 12,
        "hypothesis_test": 12,
        "connected_list": 12,
    }
    for name, floor in minimum_specialized.items():
        if scores.get(name, 0) < floor:
            scores[name] = -100

    # Cross-run variety: similar topics otherwise pick the same narrative_format
    # forever, since this scoring has no memory of its own. _recent_narrative_formats
    # is a private key the caller stashes on this SAME brief dict (never part of the
    # public brief schema) so every call site within one production run excludes the
    # identical recent history and stays consistent with each other. Never exclude
    # down to zero eligible candidates - a run must still be able to pick something.
    recent = tuple(
        str(value).strip()
        for value in (brief.get("_recent_narrative_formats") or ())
        if str(value or "").strip()
    )
    selection_basis = "approved_topic_plus_approved_context_deterministic_v1"
    if recent:
        history_scores = dict(scores)
        for name in recent:
            if name in history_scores:
                history_scores[name] = -100
        if max(history_scores.values()) > -100:
            scores = history_scores
            selection_basis += "_history_aware"

    best = max(scores.values())
    selected = next(name for name in _LONGFORM_PROFILE_ORDER if scores.get(name, -100) == best)
    if selected not in _LONGFORM_PROFILES:
        selected = "direct_cinematic"
    profile = _LONGFORM_PROFILES[selected]
    return {
        "narrative_format": selected,
        "writing": profile["writing"],
        "visual": profile["visual"],
        "voice": profile["voice"],
        "selection_basis": selection_basis,
        "scores": scores,
        "recent_narrative_formats_excluded": list(recent),
        "extra_ai_calls": 0,
    }
QUALITY_STAGE = "final_master_qc"
# Audio mastering is a deterministic ffmpeg transformation, not a content-judgment
# gate, so it is deliberately NOT in QUALITY_STAGES: a failure here is always a
# plain technical failure, never a "quality_pending" content block.
QUALITY_STAGES = frozenset(
    {CINEMATIC_STAGE, VISUAL_QA_STAGE, OPENING_STAGE, TEXT_AUDIT_STAGE, QUALITY_STAGE}
)
RESUME_CONTRACT_VERSION = 9
RESUMABLE_STAGES = ("planning", "script", TEXT_AUDIT_STAGE, "voice", "visuals")
_RESUME_STAGE_INDEX = {name: index for index, name in enumerate(RESUMABLE_STAGES)}
TEXT_AUDIT_CHECKPOINT_FILE = "audit-checkpoint.json"
_TEXT_AUDIT_OPTIONAL_ARTIFACTS = (
    "structural-ai-flags.json",
    "factuality-audit.json",
    "tone-naturalness-audit.json",
    "factuality-audit-pre-repair.json",
    "tone-naturalness-audit-pre-repair.json",
    "factuality-repair.json",
    "tone-repair.json",
    "script-post-factuality-repair.json",
    "script-post-tone-repair.json",
)

STAGES = (
    "brief",
    "planning",
    IDENTITY_STAGE,
    "script",
    VISUAL_BIND_STAGE,
    CTA_BIND_STAGE,
    STRUCTURAL_AI_STAGE,
    TEXT_AUDIT_STAGE,
    POST_TEXT_VISUAL_BIND_STAGE,
    "voice",
    AUDIO_MASTERING_STAGE,
    "visuals",
    VISUAL_QA_STAGE,
    OPENING_STAGE,
    "render",
    CINEMATIC_STAGE,
    "final_file",
    QUALITY_STAGE,
)


VOICE_CHUNK_MAX_CHARS = 5000
IDENTITY_TIMELINE_FORMATS = frozenset({"short", "film", "podcast"})
# A ceiling, not a target: the script prompt already tells the model to stop
# once the topic is genuinely answered, so a short topic still produces a
# short script and spends far fewer tokens than this. Raised from 7500 so a
# podcast episode using the prompt's own stated 6-10 minute editorial range
# does not truncate near the top of that range (and keeps historical headroom): 30 minutes of Arabic
# narration is roughly 13,000-15,000 output tokens once JSON section
# metadata overhead is included, so this leaves real headroom above that.
LONGFORM_SCRIPT_MAX_TOKENS = 18000
GEMINI38_VOICE_PROVIDER = "gemini-3.8:Charon"
_GEMINI38_ALLOWED_VOICE_PROVIDERS = frozenset({GEMINI38_VOICE_PROVIDER, GEMINI38_LITE_PROVIDER, GEMINI38_NIDAA_SHORT_PROVIDER, GEMINI38_STORY_PROVIDER})


def _write_silence_like(reference: Path, destination: Path, seconds: float) -> Path:
    """Create exact-format PCM silence so Timeline First can measure it like voice."""
    if seconds <= 0:
        raise ValueError("silence duration must be positive")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(reference), "rb") as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        compression = source.getcomptype()
        compression_name = source.getcompname()
    frames = max(1, int(round(sample_rate * seconds)))
    with wave.open(str(destination), "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(sample_width)
        target.setframerate(sample_rate)
        target.setcomptype(compression, compression_name)
        target.writeframes(b"\x00" * frames * channels * sample_width)
    return destination


def _reattach_dialogue_speaker_label(previous_turn_text: str, continuation_text: str) -> str:
    """Keep a still-open A/B dialogue turn labelled after it is split mid-turn.

    The prayer sentence (and, for film/long-form, the channel-identity sentence)
    is spliced inside speaker A's opening turn, not between turns. Slicing the
    section text at that splice point strips the "A:"/"B:" prefix from the
    remainder whenever the turn continues past it, leaving a mix of an
    unlabelled continuation followed by a properly labelled later turn -
    exactly what `_bounded_voice_chunks` rejects as inconsistent dialogue.
    """
    if not continuation_text or re.match(r"^[AB]:\s*\S", continuation_text):
        return continuation_text
    labels = re.findall(r"(?<!\S)([AB]):\s*\S", previous_turn_text)
    if not labels:
        return continuation_text
    return f"{labels[-1]}: {continuation_text}"


def _bounded_voice_chunks(text: str, *, max_chars: int = VOICE_CHUNK_MAX_CHARS) -> list[str]:
    """Split long narration at natural boundaries while preserving dialogue turns."""
    source = str(text or "").strip()
    if not source:
        return []
    if max_chars < 120:
        raise ValueError("voice chunk bound is too small")

    # Identity injection normalizes whitespace, so restore A:/B: boundaries locally.
    dialogue_source = re.sub(r"(?<!\S)([AB]):\s+", r"\n\1: ", source).strip()
    dialogue_lines = [
        " ".join(line.split())
        for line in dialogue_source.splitlines()
        if line.strip()
    ]
    if any(re.match(r"^[AB]:\s*\S", line) for line in dialogue_lines):
        if any(not re.match(r"^[AB]:\s*\S", line) for line in dialogue_lines):
            raise RuntimeError("Clean V2 dialogue contains an unlabelled topic turn")
        if any(len(line) > max_chars for line in dialogue_lines):
            raise RuntimeError("Clean V2 dialogue turn exceeds Gemini TTS chunk bound")
        chunks: list[str] = []
        current = ""
        for line in dialogue_lines:
            candidate = line if not current else f"{current}\n{line}"
            if len(candidate) <= max_chars:
                current = candidate
                continue
            if current:
                chunks.append(current)
            current = line
        if current:
            chunks.append(current)
        if " ".join(" ".join(chunks).split()) != " ".join(source.split()):
            raise RuntimeError("Clean V2 dialogue chunking changed narration text")
        return chunks

    normalized = " ".join(source.split()).strip()
    if len(normalized) <= max_chars:
        return [normalized]

    sentences = [
        item.strip()
        for item in re.split(r"(?<=[.!؟!])\s+", normalized)
        if item.strip()
    ]
    pieces: list[str] = []
    for sentence in sentences:
        if len(sentence) <= max_chars:
            pieces.append(sentence)
            continue
        words = sentence.split()
        current = ""
        for word in words:
            candidate = word if not current else f"{current} {word}"
            if len(candidate) <= max_chars:
                current = candidate
                continue
            if current:
                pieces.append(current)
            if len(word) > max_chars:
                raise RuntimeError("Clean V2 voice chunk contains an overlong token")
            current = word
        if current:
            pieces.append(current)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        candidate = piece if not current else f"{current} {piece}"
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
        current = piece
    if current:
        chunks.append(current)

    if " ".join(" ".join(chunks).split()) != normalized:
        raise RuntimeError("Clean V2 voice chunking changed narration text")
    if any(len(chunk) > max_chars for chunk in chunks):
        raise RuntimeError("Clean V2 voice chunk exceeds Gemini TTS bound")
    return chunks

_DERIVED_SHORT_MARKERS = ("لكن", "المشكلة", "الحقيقة", "وهنا", "لهذا", "لأن", "بل", "عندما", "حين")
_DERIVED_SHORT_STYLE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("problem", ("المشكلة", "الحقيقة", "وهنا")),
    ("contrast", ("لكن", "بل")),
    ("reason", ("لهذا", "لأن", "عندما", "حين")),
)


def _derived_short_signature(
    excerpt: str,
    *,
    sentence_count: int,
    section_index: int,
    total_sections: int,
) -> str:
    """Describe the excerpt pattern, not its literal text, for cross-run variety."""
    style = "plain"
    best_hits = 0
    for name, markers in _DERIVED_SHORT_STYLE_MARKERS:
        hits = sum(1 for marker in markers if marker in excerpt)
        if hits > best_hits:
            style = name
            best_hits = hits
    if section_index <= max(1, total_sections // 3):
        position = "early"
    elif section_index >= total_sections - 1:
        position = "late"
    else:
        position = "middle"
    return f"{style}:{sentence_count}:{position}"


def _select_podcast_promo_excerpt(
    sections: list[dict[str, Any]],
    *,
    identity_closer: str = "",
    recent_signatures: tuple[str, ...] = (),
) -> dict[str, str] | None:
    """Pick one compact, self-contained passage locally from the final Podcast script.

    No model call is added. Selection deliberately starts from section 2 so the
    hook/prayer/channel-identity opening is never repurposed as a promo.
    """
    if len(sections) < 2:
        return None
    closer = " ".join(str(identity_closer or "").split()).strip()
    candidates: list[tuple[tuple[int, int, int, int], dict[str, str]]] = []
    total_sections = len(sections)
    for section_index, raw in enumerate(sections[1:], start=1):
        section_id = str(raw.get("id") or f"s{section_index + 1}").strip()
        text = " ".join(str(raw.get("narration") or "").split()).strip()
        if section_index == total_sections - 1 and closer and text.endswith(closer):
            text = text[: -len(closer)].strip()
        sentences = [
            item.strip()
            for item in re.split(r"(?<=[.!؟!])\s+", text)
            if item.strip()
        ]
        for start in range(len(sentences)):
            for count in (1, 2, 3):
                window = sentences[start : start + count]
                if len(window) != count:
                    continue
                excerpt = " ".join(window).strip()
                words = len(excerpt.split())
                chars = len(excerpt)
                if words < 18 or words > 55 or chars > 360:
                    continue
                marker_hits = sum(1 for marker in _DERIVED_SHORT_MARKERS if marker in excerpt)
                length_score = 4 if 28 <= words <= 44 else 2
                section_score = 2 if 1 <= section_index < total_sections - 1 else 1
                statement_score = 1 if not excerpt.endswith("؟") else 0
                # Prefer an authentic contiguous A-question/B-answer exchange.
                # Never invent, rearrange, or revoice the original dialogue.
                qa_match = re.search(
                    r"(?:^|\s)A:\s*[^\n]*?؟\s*B:\s*\S+",
                    excerpt,
                )
                qa_preference = int(bool(qa_match and re.match(r"^A:\s*", excerpt)))
                score = (
                    qa_preference,
                    marker_hits * 4 + length_score + section_score + statement_score,
                    -abs(words - 36),
                    -section_index,
                    -start,
                )
                signature = _derived_short_signature(
                    excerpt,
                    sentence_count=count,
                    section_index=section_index,
                    total_sections=total_sections,
                )
                candidate = {
                    "section_id": section_id,
                    "text": excerpt,
                    "selection_signature": signature,
                }
                candidates.append((score, candidate))
    if not candidates:
        return None
    recent = {str(value).strip() for value in recent_signatures if str(value or "").strip()}
    eligible = [
        item for item in candidates
        if str(item[1].get("selection_signature") or "") not in recent
    ]
    history_applied = bool(recent and eligible)
    pool = eligible if history_applied else candidates
    best = max(pool, key=lambda item: item[0])
    selected = dict(best[1])
    selected["selection_basis"] = (
        "local_quality_score_v2_history_aware"
        if history_applied
        else "local_quality_score_v2"
    )
    return selected


def _isolate_topic_phrase_unit(
    voice_units: list[tuple[str, str]],
    phrase_text: str,
    *,
    role_name: str,
) -> list[tuple[str, str]]:
    """Isolate one exact host-owned phrase only from topic narration."""
    phrase = " ".join(str(phrase_text or "").split()).strip()
    if not phrase:
        return voice_units
    topic_indexes = [index for index, (role, _text) in enumerate(voice_units) if role == "topic"]
    if not topic_indexes:
        return voice_units
    first, last = topic_indexes[0], topic_indexes[-1]
    topic_text = " ".join(
        text for role, text in voice_units[first : last + 1] if role == "topic"
    )
    if topic_text.count(phrase) != 1:
        return voice_units
    prefix, suffix = topic_text.split(phrase, 1)
    replacement: list[tuple[str, str]] = []
    replacement.extend(("topic", item) for item in _bounded_voice_chunks(prefix))
    replacement.append((role_name, phrase))
    replacement.extend(("topic", item) for item in _bounded_voice_chunks(suffix))
    return [*voice_units[:first], *replacement, *voice_units[last + 1 :]]


def _isolate_podcast_promo_unit(
    voice_units: list[tuple[str, str]],
    promo_text: str,
) -> list[tuple[str, str]]:
    return _isolate_topic_phrase_unit(
        voice_units,
        promo_text,
        role_name="promo_short",
    )



def _synthesize_sectioned_voice(
    voice_synthesizer: Any,
    sections: list[dict[str, Any]],
    narration_path: Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Synthesize one narration on one pinned Gemini model.

    There is deliberately no whole-job model fallback. The previous behavior
    discarded every successful chunk and generated the full Short/Film/Podcast
    again on lite TTS, multiplying quota use before failing. Exact successful
    chunks are now reused by GeminiOnlyVoiceSynthesizer's durable cache while
    the configured model and voice identity stay fixed for the complete job.
    """
    model = str(
        getattr(voice_synthesizer, "tts_model", GEMINI38_TTS_MODEL)
        or GEMINI38_TTS_MODEL
    )
    voice_synthesizer.tts_model = model
    return _synthesize_sectioned_voice_pass(
        voice_synthesizer,
        sections,
        narration_path,
        **kwargs,
    )



def _film_delayed_voice_units(
    section_text: str,
    prayer_pos: int,
    *,
    first_section: bool,
    last_section: bool,
    closer: str,
) -> list[tuple[str, str]]:
    """Voice units of an approved film ZIP with delayed identity.

    Section 1 starts with the hook (first two sentences). The sentence just before the
    host-owned prayer is the bridge the logo card overlays; the prayer follows it and
    the narration resumes. Everything else is ordinary topic narration.
    """
    from .identity_sequence import _short_opening_hook

    units: list[tuple[str, str]] = []
    if prayer_pos < 0:
        before, after = section_text, ""
    else:
        before = section_text[:prayer_pos].strip()
        after = section_text[prayer_pos + len(PRAYER_SENTENCE):].strip()
    if first_section:
        hook = _short_opening_hook(before)
        if not hook:
            raise RuntimeError("film_delayed_hook_missing")
        units.append(("hook", hook))
        before = before[len(hook):].strip()
    if prayer_pos >= 0:
        ends = [m.end() for m in re.finditer(r"[.!؟](?=\s|$)", before)]
        if not ends:
            raise RuntimeError("film_delayed_bridge_missing")
        bridge_start = ends[-2] if len(ends) >= 2 else 0
        bridge = before[bridge_start:ends[-1]].strip()
        if not 2 <= len(bridge.split()) <= 14:
            raise RuntimeError("film_delayed_bridge_sentence_invalid")
        units.extend(("topic", item) for item in _bounded_voice_chunks(before[:bridge_start].strip()) if item)
        units.append(("intro_bridge", bridge))
        units.append(("prayer", PRAYER_SENTENCE))
    else:
        after = before
    if last_section and closer and after.endswith(closer):
        topic = after[: -len(closer)].strip()
        units.extend(("topic", item) for item in _bounded_voice_chunks(topic) if item)
        units.append(("outro", closer))
    else:
        units.extend(("topic", item) for item in _bounded_voice_chunks(after) if item)
    return units

def _synthesize_sectioned_voice_pass(
    voice_synthesizer: Any,
    sections: list[dict[str, Any]],
    narration_path: Path,
    *,
    fmt: str = "",
    identity_definition: str = "",
    identity_closer: str = "",
    require_charon_only: bool = False,
    podcast_promo: Mapping[str, str] | None = None,
    cta_topic_text: str = "",
    performance_mode: str = "",
) -> dict[str, Any]:
    """Synthesize bounded Charon units, then deterministically reassemble sections.

    Single-pass, single-model: every chunk in this call uses whichever model
    voice_synthesizer.tts_model is currently set to. Called only by
    _synthesize_sectioned_voice, which owns switching models between whole
    passes on primary exhaustion.

    Script sections remain the semantic boundary. Long sections are split locally at
    sentence/word boundaries only to reduce TTS timeout surface; no AI or wording
    rewrite is introduced. Each chunk uses the existing Charon retry policy, so a
    transient failure retries only that chunk rather than the entire long section.
    """
    if not sections:
        raise RuntimeError("Clean V2 sectioned voice requires at least one section")

    audio_dir = narration_path.parent / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    section_paths: list[Path] = []
    reports: list[dict[str, Any]] = []
    expected_provider: str | None = None
    total_charon_attempts = 0
    any_fallback = False
    approval_status: str | None = None
    reference_profile: str | None = None
    role_reports: list[dict[str, Any]] = []
    total_cache_hits = 0
    report_path = narration_path.parent / "voice-sections.json"
    from .ready_production import document
    ready_doc = document(narration_path.parent)
    # Approved film ZIPs carry the delayed identity (see identity_sequence).
    film_delayed = (
        fmt == "film" and ready_doc.get("format") == "film"
        and ready_doc.get("template") != "story"
    )
    approved_performance = ready_doc.get("performance") or {}
    cinematic_monoclip = (
        fmt == "short"
        and ready_doc.get("visual_style") in {"bw_cinematic", "color_cinematic"}
    )
    cta_topic_units = 0

    for index, item in enumerate(sections, start=1):
        section_id = str(item.get("id") or f"s{index}")
        section_text = str(item.get("narration") or "").strip()
        if not section_text:
            raise RuntimeError(
                f"Clean V2 sectioned voice found empty narration: section={section_id}"
            )

        voice_units: list[tuple[str, str]] = []
        if cinematic_monoclip and index == 1:
            # The entire approved opening scene is the hook: no prayer voice,
            # no branded opening, no new narrator sentence.
            voice_units.append(("hook", section_text))
        elif fmt in {"short", "film", "podcast"} and (index == 1 or (fmt == "podcast" and str(ready_doc.get("template") or "dialogue_qa") == "dialogue_qa" and PRAYER_SENTENCE in section_text) or (film_delayed and PRAYER_SENTENCE in section_text)):
            prayer_pos = section_text.find(PRAYER_SENTENCE)
            if film_delayed:
                voice_units.extend(
                    _film_delayed_voice_units(
                        section_text, prayer_pos,
                        first_section=index == 1,
                        last_section=index == len(sections),
                        closer=" ".join(str(identity_closer or "").split()).strip(),
                    )
                )
            elif fmt == "podcast" and str(ready_doc.get("template") or "dialogue_qa") == "dialogue_qa":
                continuation_after_prayer = section_text[prayer_pos + len(PRAYER_SENTENCE):].strip() if prayer_pos >= 0 else ""
                # The next turn may be an unlabelled continuation of B or a new
                # labelled A/B turn. Both are delayed placements; preserve the
                # earlier dialogue as topic and isolate only the final B bridge.
                if prayer_pos > 0:
                    before_prayer = section_text[:prayer_pos].strip()
                    if index == 1:
                        podcast_hook = _podcast_opening_hook(before_prayer, template="dialogue_qa")
                        voice_units.append(("hook", podcast_hook))
                        before_prayer = before_prayer[len(podcast_hook):].strip()
                    bridge_matches = list(re.finditer(r"(?<!\S)B:\s+", before_prayer))
                    if not bridge_matches:
                        raise RuntimeError("podcast_dialogue_qa_delayed_bridge_missing")
                    bridge_match = bridge_matches[-1]
                    b_turn = before_prayer[bridge_match.end():].strip()
                    sentence_boundaries = list(re.finditer(r"[.!؟](?=\s|$)", b_turn))
                    if not sentence_boundaries:
                        raise RuntimeError("podcast_dialogue_qa_bridge_not_sentence_boundary")
                    # Select the latest complete short B sentence as the bridge.
                    # If normalization left later B text before the marker, move that
                    # untouched suffix after the prayer rather than dropping or reordering it.
                    bridge_choice = None
                    for boundary_index, boundary in enumerate(sentence_boundaries):
                        candidate_start = (
                            sentence_boundaries[boundary_index - 1].end()
                            if boundary_index else 0
                        )
                        while candidate_start < boundary.start() and b_turn[candidate_start].isspace():
                            candidate_start += 1
                        candidate = b_turn[candidate_start:boundary.end()].strip()
                        if 2 <= len(candidate.split()) <= 14:
                            bridge_choice = (candidate_start, boundary, candidate)
                    if bridge_choice is None:
                        raise RuntimeError("podcast_dialogue_qa_bridge_sentence_invalid")
                    bridge_start, bridge_boundary, bridge_text = bridge_choice
                    bridge_prefix = b_turn[:bridge_start].strip()
                    bridge_suffix = b_turn[bridge_boundary.end():].strip()
                    before_bridge = before_prayer[:bridge_match.start()].strip()
                    if bridge_prefix:
                        before_bridge = " ".join(part for part in (before_bridge, f"B: {bridge_prefix}") if part)
                    if before_bridge:
                        voice_units.extend(("topic", item) for item in _bounded_voice_chunks(before_bridge))
                    voice_units.append(("intro_bridge", f"B: {bridge_text}"))
                    voice_units.append(("prayer", PRAYER_SENTENCE))
                    continuation = section_text[prayer_pos + len(PRAYER_SENTENCE):].strip()
                    continuation = " ".join(part for part in (bridge_suffix, continuation) if part).strip()
                    after_prayer = _reattach_dialogue_speaker_label(before_prayer, continuation)
                    if after_prayer:
                        voice_units.extend(("topic", item) for item in _bounded_voice_chunks(after_prayer))
                elif index == 1 and prayer_pos > 0:
                    # Legacy podcast order: A hook -> original B bridge -> prayer
                    # -> the following dialogue. Keep this separate from the new
                    # delayed-identity path, which resumes the SAME B turn.
                    before_prayer = section_text[:prayer_pos].strip()
                    podcast_hook = _podcast_opening_hook(before_prayer, template="dialogue_qa")
                    voice_units.append(("hook", podcast_hook))
                    bridge_text = before_prayer[len(podcast_hook):].strip()
                    if bridge_text:
                        voice_units.append(("intro_bridge", bridge_text))
                    voice_units.append(("prayer", PRAYER_SENTENCE))
                    after_prayer = _reattach_dialogue_speaker_label(
                        before_prayer, continuation_after_prayer
                    )
                    if after_prayer:
                        voice_units.extend(("topic", item) for item in _bounded_voice_chunks(after_prayer))
                elif index == 1:
                    podcast_hook = _podcast_opening_hook(section_text, template="dialogue_qa")
                    voice_units.append(("hook", podcast_hook))
                    remainder = section_text[len(podcast_hook):].strip()
                    if remainder:
                        voice_units.extend(("topic", item) for item in _bounded_voice_chunks(remainder))
                else:
                    voice_units.extend(("topic", item) for item in _bounded_voice_chunks(section_text))
            elif index == 1:
                if prayer_pos <= 0:
                    raise RuntimeError("Timeline First requires explicit hook/prayer voice units")
                hook_text = section_text[:prayer_pos].strip()
                if fmt == "podcast":
                    after_prayer = _reattach_dialogue_speaker_label(
                        hook_text,
                        section_text[prayer_pos + len(PRAYER_SENTENCE):].strip(),
                    )
                    # Preserve the legacy/Ala Mahl opening exchange and its voice unit.
                    voice_units.append(("hook", hook_text))
                    voice_units.append(("prayer", PRAYER_SENTENCE))
                    if after_prayer:
                        voice_units.extend(("topic", item) for item in _bounded_voice_chunks(after_prayer))
                elif fmt == "short":
                    # Shorts: hook -> prayer -> topic (no spoken channel definition, no logo card).
                    voice_units.extend([("hook", hook_text), ("prayer", PRAYER_SENTENCE)])
                    voice_units.extend(
                        ("topic", item) for item in _bounded_voice_chunks(
                            section_text[prayer_pos + len(PRAYER_SENTENCE):].strip()
                        )
                    )
                elif fmt == "film" and not " ".join(str(identity_definition or "").split()).strip():
                    # Story film: hook -> prayer -> topic, no spoken channel definition.
                    voice_units.extend([("hook", hook_text), ("prayer", PRAYER_SENTENCE)])
                    voice_units.extend(
                        ("topic", item) for item in _bounded_voice_chunks(
                            section_text[prayer_pos + len(PRAYER_SENTENCE):].strip()
                        )
                    )
                else:
                    definition = " ".join(str(identity_definition or "").split()).strip()
                    definition_pos = section_text.find(definition) if definition else -1
                    if definition_pos <= prayer_pos:
                        raise RuntimeError(
                            "Timeline First requires explicit hook/prayer/identity voice units"
                        )
                    after_definition = _reattach_dialogue_speaker_label(
                        hook_text,
                        section_text[definition_pos + len(definition):].strip(),
                    )
                    voice_units.extend(
                        [
                            ("hook", hook_text),
                            ("prayer", PRAYER_SENTENCE),
                            ("channel_identity", definition),
                        ]
                    )
                    voice_units.extend(
                        ("topic", item) for item in _bounded_voice_chunks(after_definition)
                    )
        else:
            remaining = section_text
            closer = " ".join(str(identity_closer or "").split()).strip()
            if cinematic_monoclip:
                # Last words remain the narrative payoff, not a branded outro.
                voice_units.extend(("topic", part) for part in _bounded_voice_chunks(remaining))
            elif fmt in {"film", "podcast"} and index == len(sections) and closer and remaining.endswith(closer):
                topic_text = remaining[: -len(closer)].strip()
                voice_units.extend(("topic", item) for item in _bounded_voice_chunks(topic_text))
                voice_units.append(("outro", closer))
            elif fmt in {"short", "film", "podcast"} and index == len(sections):
                sentences = [
                    item.strip()
                    for item in re.split(r"(?<=[.!؟!])\s+", remaining)
                    if item.strip()
                ]
                if len(sentences) >= 2:
                    topic_text = " ".join(sentences[:-1]).strip()
                    voice_units.extend(("topic", item) for item in _bounded_voice_chunks(topic_text))
                    voice_units.append(("outro", sentences[-1]))
                else:
                    voice_units.append(("outro", remaining))
            else:
                voice_units.extend(("topic", item) for item in _bounded_voice_chunks(remaining))

        if cta_topic_text:
            voice_units = _isolate_topic_phrase_unit(
                voice_units,
                cta_topic_text,
                role_name="cta_topic",
            )
            cta_topic_units += sum(
                1 for role, text in voice_units
                if role == "cta_topic" and text
            )

        if (
            fmt == "podcast"
            and isinstance(podcast_promo, Mapping)
            and str(podcast_promo.get("section_id") or "") == section_id
        ):
            voice_units = _isolate_podcast_promo_unit(
                voice_units,
                str(podcast_promo.get("text") or ""),
            )

        from .derived_short import derivative_candidates, direction_for_chunk, split_voice_units, window_performance
        original_voice_units = voice_units
        try:
            # The primary Short and every extra Short of the episode need their sentence
            # boundaries exposed in this SAME voice pass; text is never changed.
            for _candidate in derivative_candidates(ready_doc):
                voice_units = split_voice_units(voice_units, _candidate)
        except Exception as boundary_exc:
            # Optional timing preparation must not block the original voice
            # pass. Unmapped anchors are reported after primary SUCCESS.
            voice_units = original_voice_units
            print(f"Optional derivative boundaries skipped: {type(boundary_exc).__name__}")

        chunks = [text for _role, text in voice_units if text]
        roles = [role for role, text in voice_units if text]
        _derivative_windows = window_performance(section_text, derivative_candidates(ready_doc))
        from .production_package import spoken_text
        original_units_match = " ".join(" ".join(chunks).split()) == " ".join(section_text.split())
        dialogue_qa = fmt == "podcast" and str(ready_doc.get("template") or "dialogue_qa") == "dialogue_qa"
        # Delayed identity deliberately moves the host-owned prayer between the
        # selected B bridge sentence and the remainder of that same authored turn.
        # Verify the complete dialogue independently of that intentional prayer
        # insertion, so the invariant catches lost/reordered narration without
        # incorrectly rejecting the approved bridge -> prayer -> continuation order.
        if dialogue_qa:
            expected_dialogue = spoken_text(section_text.replace(PRAYER_SENTENCE, " "))
            actual_dialogue = spoken_text(" ".join(chunks).replace(PRAYER_SENTENCE, " "))
            # The prayer belongs to the opening section only. Later sections must
            # preserve their dialogue without being required to contain it.
            expected_prayer_count = section_text.count(PRAYER_SENTENCE)
            actual_prayer_count = " ".join(chunks).count(PRAYER_SENTENCE)
            if expected_dialogue != actual_dialogue or actual_prayer_count != expected_prayer_count:
                expected_spoken = expected_dialogue
                actual_spoken = actual_dialogue
                raise RuntimeError(
                    "Timeline First voice-unit split changed narration: "
                    f"section={section_id} expected={expected_spoken[:500]!r} "
                    f"actual={actual_spoken[:500]!r}"
                )
        elif not original_units_match and not ((ready_doc.get("derivative") or ready_doc.get("extra_derivatives")) and spoken_units_match):
            raise RuntimeError(f"Timeline First voice-unit split changed narration: section={section_id}")
        if not chunks:
            raise RuntimeError(
                f"Clean V2 sectioned voice found no narration chunks: section={section_id}"
            )
        section_path = audio_dir / f"{index:02d}.wav"
        chunk_reports: list[dict[str, Any]] = []
        chunk_paths: list[Path] = []
        section_provider: str | None = None
        section_attempts = 0
        section_fallback = False

        for chunk_index, chunk_text in enumerate(chunks, start=1):
            identity_silence = fmt in IDENTITY_TIMELINE_FORMATS and (
                index == 1 or index == len(sections)
            )
            if len(chunks) == 1 and not identity_silence:
                chunk_path = section_path
            else:
                chunk_dir = audio_dir / f"{index:02d}-chunks"
                chunk_dir.mkdir(parents=True, exist_ok=True)
                chunk_path = chunk_dir / f"{chunk_index:02d}.wav"
            try:
                chunk_role = roles[chunk_index - 1]
                direction_kw = ({"performance_direction": approved_performance}
                                if approved_performance and chunk_role in {"hook", "topic", "outro"} else {})
                if chunk_role in {"hook", "topic", "outro"}:
                    # A derived Short may carry its own, stronger delivery for its passage.
                    _own = direction_for_chunk(chunk_text, _derivative_windows)
                    if _own:
                        direction_kw = {"performance_direction": {"direction": _own}}
                effective_performance_mode = ""
                requested_performance_mode = str(performance_mode or "").strip()
                if requested_performance_mode:
                    fixed_identity_closer = " ".join(str(identity_closer or "").split()).strip()
                    is_fixed_identity_outro = (
                        chunk_role == "outro"
                        and bool(fixed_identity_closer)
                        and " ".join(chunk_text.split()).strip() == fixed_identity_closer
                    )
                    # Keep the same Iapetus speaker throughout Nidaa Shorts:
                    # prayer and channel definition use neutral performance while
                    # hook and topic use the short-specific style. Other series
                    # continue using their approved voices and identity rules.
                    if chunk_role in {"hook", "topic", "cta_topic", "promo_short", "outro"} and not is_fixed_identity_outro:
                        effective_performance_mode = requested_performance_mode
                    elif requested_performance_mode == "nidaa_story":
                        # Story: prayer and closer keep the story voice with neutral style.
                        effective_performance_mode = "nidaa_story_identity"
                    elif requested_performance_mode.startswith("nidaa_short_"):
                        # Prayer and spoken logo retain Iapetus with neutral style;
                        # no voice switch at the identity boundary.
                        effective_performance_mode = "nidaa_short_identity"
                if require_charon_only:
                    if effective_performance_mode:
                        voice_synthesizer.synthesize(
                            chunk_text,
                            chunk_path,
                            primary_only=True,
                            performance_mode=effective_performance_mode,
                            **direction_kw,
                        )
                    else:
                        voice_synthesizer.synthesize(
                            chunk_text,
                            chunk_path,
                            primary_only=True,
                            **direction_kw,
                        )
                else:
                    if effective_performance_mode:
                        voice_synthesizer.synthesize(
                            chunk_text,
                            chunk_path,
                            performance_mode=effective_performance_mode,
                            **direction_kw,
                        )
                    else:
                        voice_synthesizer.synthesize(
                            chunk_text,
                            chunk_path,
                            **direction_kw,
                        )
            except Exception as exc:
                failed_chunk_attempts = int(
                    getattr(voice_synthesizer, "charon_attempts", 0) or 0
                )
                failure_wire_attempts = total_charon_attempts + failed_chunk_attempts
                try:
                    setattr(exc, "tts_wire_attempts", failure_wire_attempts)
                    setattr(exc, "tts_cache_hits", total_cache_hits)
                except Exception:
                    pass
                failure_report = {
                    "schema_version": 1,
                    "source": "clean-v2-sectioned-voice",
                    "status": "failed",
                    "failed_section": section_id,
                    "failed_chunk": chunk_index,
                    "chunk_chars": len(chunk_text),
                    "reason": "gemini_3_8_voice_failed_closed",
                    "tts_wire_attempts": failure_wire_attempts,
                    "tts_cache_hits": total_cache_hits,
                    "sections": reports,
                    "current_section_chunks": chunk_reports,
                }
                retry_after_seconds = getattr(exc, "retry_after_seconds", None)
                if retry_after_seconds is not None:
                    failure_report["retry_after_seconds"] = round(
                        float(retry_after_seconds), 3
                    )
                atomic_write_json(report_path, failure_report)
                raise

            provider = str(getattr(voice_synthesizer, "last_provider", "") or "")
            if not provider:
                raise RuntimeError(
                    "Clean V2 sectioned voice provider missing: "
                    f"section={section_id} chunk={chunk_index}"
                )
            if provider not in _GEMINI38_ALLOWED_VOICE_PROVIDERS:
                raise RuntimeError(
                    "CLEAN_V2_VOICE_INFRASTRUCTURE reason=gemini_3_8_only_provider_drift "
                    f"actual={provider}"
                )
            if section_provider is None:
                section_provider = provider
            elif provider != section_provider:
                raise RuntimeError(
                    "Clean V2 voice provider drift inside section is forbidden: "
                    f"expected={section_provider} actual={provider} "
                    f"section={section_id} chunk={chunk_index}"
                )

            attempts = int(getattr(voice_synthesizer, "charon_attempts", 0) or 0)
            cache_hit = bool(getattr(voice_synthesizer, "cache_hit", False))
            section_attempts += attempts
            total_charon_attempts += attempts
            total_cache_hits += int(cache_hit)
            fallback_used = bool(getattr(voice_synthesizer, "fallback_used", False))
            section_fallback = section_fallback or fallback_used
            any_fallback = any_fallback or fallback_used
            current_approval = getattr(
                voice_synthesizer, "voice_approval_status", None
            )
            current_reference = getattr(
                voice_synthesizer, "voice_reference_profile", None
            )
            if isinstance(current_approval, str) and current_approval:
                approval_status = current_approval
            if isinstance(current_reference, str) and current_reference:
                reference_profile = current_reference
            current_roles = getattr(voice_synthesizer, "voice_roles", None)
            if isinstance(current_roles, dict):
                role_reports.append(
                    {
                        "id": section_id,
                        "chunk": chunk_index,
                        **dict(current_roles),
                    }
                )

            role = roles[chunk_index - 1]
            chunk_paths.append(chunk_path)
            chunk_reports.append(
                {
                    "chunk": len(chunk_reports) + 1,
                    "file": str(chunk_path.relative_to(narration_path.parent)),
                    "chars": len(chunk_text),
                    "provider": provider,
                    "charon_attempts": attempts,
                    "fallback_used": fallback_used,
                    "cache_hit": cache_hit,
                    "role": role,
                    "text": chunk_text,
                }
            )

            if fmt in IDENTITY_TIMELINE_FORMATS and index == 1 and role == "hook":
                timing = identity_timing_profile(fmt, template=str(ready_doc.get("template") or ("dialogue_qa" if fmt == "podcast" else "")), brand=str(ready_doc.get("brand") or ""))
                post_hook_path = chunk_path.parent / "post-hook-silence.wav"
                _write_silence_like(
                    chunk_path,
                    post_hook_path,
                    timing["post_hook_silence_seconds"],
                )
                chunk_paths.append(post_hook_path)
                chunk_reports.append(
                    {
                        "chunk": len(chunk_reports) + 1,
                        "file": str(post_hook_path.relative_to(narration_path.parent)),
                        "chars": 0,
                        "provider": "deterministic_silence",
                        "charon_attempts": 0,
                        "fallback_used": False,
                        "role": "post_hook_silence",
                    }
                )
                if fmt == "podcast" and str(ready_doc.get("template") or "dialogue_qa") != "dialogue_qa":
                    intro_path = chunk_path.parent / "intro-silence.wav"
                    _write_silence_like(chunk_path, intro_path, timing["intro_silence_seconds"])
                    chunk_paths.append(intro_path)
                    chunk_reports.append({
                        "chunk": len(chunk_reports) + 1,
                        "file": str(intro_path.relative_to(narration_path.parent)),
                        "chars": 0, "provider": "deterministic_silence",
                        "charon_attempts": 0, "fallback_used": False, "role": "intro_silence",
                    })

            elif (
                fmt in IDENTITY_TIMELINE_FORMATS
                and role == "prayer"
                and (fmt == "podcast" or index == 1 or film_delayed)
            ):
                timing = identity_timing_profile(fmt, template=str(ready_doc.get("template") or ("dialogue_qa" if fmt == "podcast" else "")), brand=str(ready_doc.get("brand") or ""))
                pause_path = chunk_path.parent / "post-prayer-silence.wav"
                _write_silence_like(
                    chunk_path,
                    pause_path,
                    timing["post_prayer_silence_seconds"],
                )
                chunk_paths.append(pause_path)
                chunk_reports.append(
                    {
                        "chunk": len(chunk_reports) + 1,
                        "file": str(pause_path.relative_to(narration_path.parent)),
                        "chars": 0,
                        "provider": "deterministic_silence",
                        "charon_attempts": 0,
                        "fallback_used": False,
                        "role": "post_prayer_silence",
                    }
                )
            elif (
                fmt == "film"
                and index == 1
                and role == "channel_identity"
            ):
                timing = identity_timing_profile(fmt)
                silence_path = chunk_path.parent / "pre-topic-silence.wav"
                _write_silence_like(
                    chunk_path,
                    silence_path,
                    timing["pre_topic_silence_seconds"],
                )
                chunk_paths.append(silence_path)
                chunk_reports.append(
                    {
                        "chunk": len(chunk_reports) + 1,
                        "file": str(silence_path.relative_to(narration_path.parent)),
                        "chars": 0,
                        "provider": "deterministic_silence",
                        "charon_attempts": 0,
                        "fallback_used": False,
                        "role": "pre_topic_silence",
                    }
                )

        if fmt in IDENTITY_TIMELINE_FORMATS and index == len(sections) and not cinematic_monoclip:
            # No Monoclip end card, tail silence, or cloned end frame.
            timing = identity_timing_profile(fmt, template=str(ready_doc.get("template") or ("dialogue_qa" if fmt == "podcast" else "")), brand=str(ready_doc.get("brand") or ""))
            silence_reference = chunk_paths[-1]
            final_silence = silence_reference.parent / "final-silence.wav"
            _write_silence_like(
                silence_reference,
                final_silence,
                timing["final_silence_seconds"],
            )
            chunk_paths.append(final_silence)
            chunk_reports.append(
                {
                    "chunk": len(chunk_reports) + 1,
                    "file": str(final_silence.relative_to(narration_path.parent)),
                    "chars": 0,
                    "provider": "deterministic_silence",
                    "charon_attempts": 0,
                    "fallback_used": False,
                    "role": "final_silence",
                }
            )

        if len(chunk_paths) == 1 and chunk_paths[0] != section_path:
            # A single chunk can live in NN-chunks/ (identity sections). Monoclip adds no final
            # silence, so nothing joins it: without this copy the section file never exists and
            # the narration silently loses the whole last section.
            shutil.copyfile(chunk_paths[0], section_path)
        if len(chunk_paths) > 1:
            joined_section = audio_dir / f".{index:02d}-chunk-join.wav"
            joined_list = joined_section.with_suffix(".txt")
            try:
                concat_wav_parts(chunk_paths, joined_section)
                if not joined_section.is_file() or joined_section.stat().st_size < 1024:
                    raise RuntimeError(
                        f"Clean V2 section chunk concat produced empty audio: section={section_id}"
                    )
                os.replace(joined_section, section_path)
            finally:
                joined_section.unlink(missing_ok=True)
                joined_list.unlink(missing_ok=True)

        provider = str(section_provider or "")
        if expected_provider is None:
            expected_provider = provider
        elif provider != expected_provider:
            atomic_write_json(
                report_path,
                {
                    "schema_version": 1,
                    "source": "clean-v2-sectioned-voice",
                    "status": "failed",
                    "failed_section": section_id,
                    "reason": "voice_provider_drift",
                    "expected_provider": expected_provider,
                    "actual_provider": provider,
                    "sections": reports,
                },
            )
            raise RuntimeError(
                "Clean V2 sectioned voice provider drift is forbidden: "
                f"expected={expected_provider} actual={provider} section={section_id}"
            )

        section_paths.append(section_path)
        reports.append(
            {
                "id": section_id,
                "file": str(Path("audio") / section_path.name),
                "provider": provider,
                "charon_attempts": section_attempts,
                "fallback_used": section_fallback,
                "tts_cache_hits": sum(
                    1 for row in chunk_reports if row.get("cache_hit") is True
                ),
                "chunk_count": len(chunk_reports),
                "chunks": chunk_reports,
            }
        )
        atomic_write_json(
            report_path,
            {
                "schema_version": 1,
                "source": "clean-v2-sectioned-voice",
                "status": "in_progress",
                "sections": reports,
            },
        )

    joined_path = narration_path.with_name(".narration-section-join.wav")
    joined_list_path = joined_path.with_suffix(".txt")
    try:
        concat_wav_parts(section_paths, joined_path)
        if not joined_path.is_file() or joined_path.stat().st_size < 1024:
            raise RuntimeError("Clean V2 sectioned voice concat produced empty audio")
        os.replace(joined_path, narration_path)
    finally:
        joined_path.unlink(missing_ok=True)
        joined_list_path.unlink(missing_ok=True)

    if cta_topic_text and cta_topic_units != 1:
        raise RuntimeError(
            "contextual CTA must map to exactly one topic voice unit "
            f"count={cta_topic_units}"
        )

    result = {
        "voice_provider": expected_provider,
        "voice_fallback_used": any_fallback,
        "charon_tts_attempts": total_charon_attempts,
        "tts_wire_attempts": total_charon_attempts,
        "tts_cache_hits": total_cache_hits,
        "voice_roles": {
            "mode": "sectioned",
            "sections": role_reports,
        },
        "voice_approval_status": approval_status,
        "voice_reference_profile": reference_profile,
        "sections": reports,
    }
    atomic_write_json(
        report_path,
        {
            "schema_version": 1,
            "source": "clean-v2-sectioned-voice",
            "status": "pass",
            **result,
        },
    )
    return result


def _read_secret(name: str) -> str:
    direct = str(os.environ.get(name) or "").strip()
    if direct:
        return direct
    file_value = str(os.environ.get(f"{name}_FILE") or "").strip()
    if not file_value:
        return ""
    path = Path(file_value)
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _section_narration_char_counts(
    sections: list[dict[str, Any]], script: Mapping[str, Any]
) -> dict[str, int]:
    narration_by_id = {
        str(item.get("id") or ""): str(item.get("narration") or "")
        for item in (script.get("sections") or [])
        if isinstance(item, dict)
    }
    return {
        str(section.get("id") or ""): len(
            " ".join(narration_by_id.get(str(section.get("id") or ""), "").split())
        )
        for section in sections
    }


def _estimate_section_seconds(
    sections: list[dict[str, Any]],
    script: Mapping[str, Any],
    total_seconds: float,
) -> dict[str, float]:
    """Estimate each section's share of the narration's total duration from
    its own narration character count, instead of assuming every section is
    the same length. Deterministic and purely local: no AI/provider call,
    just a proportional split of the already-known total narration duration.

    The last section absorbs any rounding residual so the sum of every
    section's estimate always equals total_seconds exactly.
    """
    counts = _section_narration_char_counts(sections, script)
    section_ids = [str(section.get("id") or "") for section in sections]
    total_chars = sum(counts.values())
    if total_chars <= 0:
        raise RuntimeError(
            "Clean V2 cannot estimate section durations: no narration text "
            "found for any section"
        )
    estimated: dict[str, float] = {}
    allocated = 0.0
    for index, section_id in enumerate(section_ids):
        if index == len(section_ids) - 1:
            estimated[section_id] = max(0.0, total_seconds - allocated)
        else:
            share = (counts.get(section_id, 0) / total_chars) * total_seconds
            estimated[section_id] = share
            allocated += share
    return estimated


def _run_legacy_final_master_qc(output_dir: Path) -> dict[str, Any]:
    # Deliberately reuse the certified legacy technical QC unchanged.
    # The Engine package is supplied by the production workflow via PYTHONPATH.
    from scripts.final_master_qc import run_final_master_qc

    return run_final_master_qc(output_dir)


def _run_final_cut_visual_qa(
    *,
    output_dir: Path,
    plan: dict[str, Any],
    script: dict[str, Any],
    rights: list[dict[str, Any]],
    fmt: str,
    router: Any,
    visual_source: Any,
) -> dict[str, Any]:
    from clean_v2.visual_qa import run_final_cut_visual_qa

    return run_final_cut_visual_qa(
        output_dir=output_dir,
        plan=plan,
        script=script,
        rights=rights,
        fmt=fmt,
        router=router,
        visual_source=visual_source,
    )


def _run_visual_qa_with_deadline(
    *,
    visual_qa: Callable[..., dict[str, Any]],
    output_dir: Path,
    plan: dict[str, Any],
    script: dict[str, Any],
    rights: list[dict[str, Any]],
    fmt: str,
    router: Any,
    visual_source: Any,
) -> dict[str, Any]:
    """Hard wall-clock backstop for final_cut_visual_qa.

    Telegram Runs #70 and #74 (2026-10-03) hung silently inside this stage for
    32-56 minutes with zero further log output -- well past every individual
    vision provider's own configured request timeout -- and had to be
    cancelled by hand. TEXT_AUDIT_STAGE already has this exact protection
    (see _run_text_audit_with_one_bounded_tone_repair's stage_deadline); this
    stage never got it. See VISUAL_QA_DEADLINE_SECONDS for why that duration.
    """
    with stage_deadline(VISUAL_QA_STAGE, VISUAL_QA_DEADLINE_SECONDS):
        return visual_qa(
            output_dir=output_dir,
            plan=plan,
            script=script,
            rights=rights,
            fmt=fmt,
            router=router,
            visual_source=visual_source,
        )


def _run_opening_director(
    *,
    output_dir: Path,
    plan: dict[str, Any],
    script: dict[str, Any],
    rights: list[dict[str, Any]],
    fmt: str,
    narration_path: Path,
    visual_source: Any,
    router: Any,
) -> dict[str, Any]:
    from clean_v2.opening_director import run_opening_director

    return run_opening_director(
        output_dir=output_dir,
        plan=plan,
        script=script,
        rights=rights,
        fmt=fmt,
        narration_path=narration_path,
        visual_source=visual_source,
        router=router,
    )


_AUDIT_NARRATIVE_FORMAT_OVERRIDES = {
    # "inner_dialogue" is a Clean V2 Short template label whose own name
    # misleads the reused frozen-Engine tone audit into expecting an actual
    # back-and-forth exchange between two voices (Runs #17 and #22 both
    # blocked correct single-voice inner narration with "content is a
    # monologue, not dialogue"). Send the audit an unambiguous equivalent
    # label instead; this only changes what the Engine's audit sees, not the
    # Clean V2 template name used everywhere else (prompts, contracts,
    # manifests).
    "inner_dialogue": "inner_monologue",
}


def _voice_performance_mode_for_brief(
    brief: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
    *,
    ready_template: str = "",
) -> str:
    """Map the locked editorial type to Gemini style metadata only.

    Nidaa Short uses the owner-approved Iapetus voice; Charon remains the voice
    for existing other formats, while Orus appears only
    in explicit dialogue_qa turns. No provider, call-count, or stage change.
    """
    fmt = str(brief.get("format") or "")
    if fmt == "short":
        owner_template = str((plan or {}).get("short_template") or "")
        if (plan or {}).get("owner_authored") and owner_template in TEMPLATE_WRITING_DIRECTIVES:
            template = owner_template
        else:
            template = str(select_short_template(brief)["template"])
        # 'على مهل' is a separate series, not a short with increased energy.
        # Preserve its existing Charon and performance behavior unchanged.
        series_name = str(brief.get("series_name") or "")
        is_ala_mahl = (
            ready_template == "ala_mahl"
            or owner_template == "ala_mahl"
            or str(brief.get("template") or "") == "ala_mahl"
            or "على مهل" in series_name
        )
        return template if is_ala_mahl else f"nidaa_short_{template}"
    if fmt == "podcast":
        return ("ala_mahl_podcast_dialogue" if ready_template == "ala_mahl_dialogue"
                else "podcast_listener_proxy_qa")
    if ready_template == "story":
        # Story film: the Nidaa voice (Iapetus) with its own story style; see media.GEMINI38_NIDAA_STORY_MODE.
        return "nidaa_story"
    selected = str((plan or {}).get("narrative_format") or "").strip()
    return selected if selected in LONGFORM_NARRATIVE_FORMATS else "direct_cinematic"


def _audit_narrative_format_for_brief(
    brief: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
) -> str:
    """Bind legacy tone QA to the narrative shape Clean V2 actually selected."""
    if str(brief.get("format") or "") == "short":
        template = str((plan or {}).get("short_template") or "")
        if template not in TEMPLATE_WRITING_DIRECTIVES:
            template = str(select_short_template(brief)["template"])
        return _AUDIT_NARRATIVE_FORMAT_OVERRIDES.get(template, template)
    selected = str((plan or {}).get("narrative_format") or "direct_cinematic").strip()
    return _AUDIT_NARRATIVE_FORMAT_OVERRIDES.get(selected, selected)


def _editorial_shape_contract_context(
    brief: Mapping[str, Any], plan: Mapping[str, Any]
) -> str:
    """Give the existing judge and repair the same locked writing shape.

    The Engine sees Podcast as Film for legacy compatibility. Supplying the
    actual product format and ordered section ids prevents that adapter from
    changing the Podcast house style or treating Film s3 as the ending.
    """
    fmt = str(brief.get("format") or "")
    if fmt == "short":
        selected = str(plan.get("short_template") or "")
        if selected not in TEMPLATE_WRITING_DIRECTIVES:
            selected = (
                str(select_short_template(brief)["template"])
                if brief.get("approved_topic") else ""
            )
        writing = TEMPLATE_WRITING_DIRECTIVES.get(selected, "")
    elif fmt == "podcast":
        selected = "dialogue_qa"
        writing = _PODCAST_FIXED_PROFILE["writing"]
    else:
        selected = str(plan.get("narrative_format") or "direct_cinematic")
        profile = _LONGFORM_PROFILES.get(selected, _LONGFORM_PROFILES["direct_cinematic"])
        writing = profile["writing"]
    sections = [
        {"id": str(item.get("id") or ""), "role": str(item.get("purpose") or "")}
        for item in (plan.get("sections") or []) if isinstance(item, Mapping)
    ]
    context = {
        "product_format": fmt,
        "selected_template": selected,
        "writing_shape": writing,
        "ordered_sections": sections,
        "closing_section_id": sections[-1]["id"] if sections else "",
        "practical_action": (
            str(plan.get("s3_locked_action") or plan.get("practical_action_ar") or "")
            if fmt == "short" else ""
        ),
    }
    encoded = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    return "[LOCKED_EDITORIAL_SHAPE]\n" + encoded + "\n" + (
        "Apply this SAME shape in writing, audit and repair. Assess every actual section; "
        "the last listed section owns the ending. s3 is the ending only when it is last. "
        "For Short, inspect the complete final practical action separately from its descriptive payoff. "
        "For Film/Podcast, do not impose a Short action or a three-section story structure. "
        "Keep the selected shape; do not replace it with another template.\n[/LOCKED_EDITORIAL_SHAPE]"
    )


def _tone_reaudit_context(
    report: Mapping[str, Any], before: Mapping[str, Any], after: Mapping[str, Any]
) -> str:
    """Carry the first verdict across a technical provider handoff, in one call."""
    old = {
        str(s.get("id") or ""): str(s.get("narration") or "")
        for s in (before.get("sections") or []) if isinstance(s, Mapping)
    }
    new = {
        str(s.get("id") or ""): str(s.get("narration") or "")
        for s in (after.get("sections") or []) if isinstance(s, Mapping)
    }
    payload = {
        "original_provider": str(report.get("provider") or ""),
        "original_flags": {
            field: list(report.get(field) or []) for field in _TONE_REPAIR_FLAG_FIELDS
        },
        "changed_section_ids": [sid for sid in new if old.get(sid) != new[sid]],
        "unchanged_section_ids": [sid for sid in new if old.get(sid) == new[sid]],
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return "[REPAIR_VERIFICATION_CONTEXT]\n" + encoded + "\n" + (
        "Verify that every original defect is resolved and changed wording introduces no new defect. "
        "The original verdict is context, never a waiver: block any real evidenced remaining or new flaw. "
        "Apply the SAME locked requirements after a provider handoff. Do not invent a new template "
        "requirement or a word/prefix absent from the actual narration. Cite the current exact excerpt "
        "and section for every blocking flaw, including any newly identified flaw in unchanged text.\n"
        "[/REPAIR_VERIFICATION_CONTEXT]"
    )


def _build_production_plan_for_audit(
    *,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
) -> Any:
    from isco_video_agent.models import ProductionPlan, ScriptSection

    narrations = {
        str(item["id"]): str(item.get("narration") or "")
        for item in script["sections"]
    }
    sections = [
        ScriptSection(
            id=str(item["id"]),
            narration=narrations.get(str(item["id"]), ""),
            visual_query=str(item.get("visual_query_en") or ""),
            key_point=str(item.get("purpose") or ""),
        )
        for item in plan["sections"]
    ]
    brief_format = str(brief.get("format") or "")
    narrative_format = _audit_narrative_format_for_brief(brief, plan)
    return ProductionPlan(
        topic=str(brief.get("approved_topic") or ""),
        pillar=str(brief.get("pillar") or ""),
        format="moment" if brief_format == "short" else ("film" if brief_format == "podcast" else brief_format),
        hook="",
        title_options=[str(plan.get("title") or "")],
        thumbnail_concepts=[],
        sections=sections,
        cta=str(plan.get("cta") or ""),
        closing_payoff=str(plan.get("promise") or ""),
        narrative_format=narrative_format,
    )


def _trusted_identity_for_factuality(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return exact host-owned identity phrases excluded from factuality judgment."""
    fmt = str(brief.get("format") or "")
    identity_path = output_dir / "narrative-identity.json"
    identity = _read_json_object(identity_path) if identity_path.is_file() else {}
    definition = channel_definition(fmt, str(identity.get("opener") or ""))
    phrases: list[str] = []
    trusted = [PRAYER_SENTENCE, definition]
    if fmt == "short":
        trusted.append(SHORT_CHANNEL_DEFINITION_LEGACY)
    for phrase in trusted:
        normalized = " ".join(str(phrase or "").split()).strip()
        if normalized and normalized not in phrases:
            phrases.append(normalized)
    return tuple(phrases)


def _script_without_trusted_identity(
    script: Mapping[str, Any],
    trusted_identity: tuple[str, ...],
) -> dict[str, Any]:
    """Remove only exact runtime-owned identity text before semantic factuality review."""
    cleaned = copy.deepcopy(dict(script))
    sections = cleaned.get("sections")
    if not isinstance(sections, list):
        return cleaned
    for item in sections:
        if not isinstance(item, dict):
            continue
        narration = " ".join(str(item.get("narration") or "").split()).strip()
        for phrase in trusted_identity:
            narration = " ".join(narration.replace(phrase, " ").split()).strip()
        item["narration"] = narration
    return cleaned


_FACTUALITY_HIGH_RISK_TERMS = (
    "medical", "medicine", "diagnosis", "diagnose", "treatment", "prescription",
    "doctor", "therapist", "psychologist", "legal", "lawyer", "attorney",
    "financial", "finance", "investment", "investing", "personal safety",
    "safety risk", "self-harm", "suicide", "emergency",
    "طبي", "طبية", "تشخيص", "علاج", "دواء", "وصفة", "طبيب", "معالج",
    "نفسي", "قانون", "قانوني", "محامي", "مالي", "استثمار", "سلامة",
    "إيذاء النفس", "ايذاء النفس", "انتحار", "طوارئ",
)


def _factuality_section_text(script: Mapping[str, Any], section_id: str) -> str:
    for item in script.get("sections") or []:
        if isinstance(item, Mapping) and str(item.get("id") or "").strip() == section_id:
            return str(item.get("narration") or "")
    return ""


def _factuality_issue_is_high_risk(
    item: Mapping[str, Any],
    *,
    script: Mapping[str, Any],
) -> bool:
    section_id = str(item.get("section_id") or "").strip()
    combined = (
        str(item.get("issue") or "")
        + " "
        + _factuality_section_text(script, section_id)
    ).casefold()
    return any(term.casefold() in combined for term in _FACTUALITY_HIGH_RISK_TERMS)


def _deterministic_factuality_policy(
    *,
    result: Mapping[str, Any],
    audit_script: Mapping[str, Any],
) -> dict[str, Any]:
    """Convert validated provider detections into the local hard/advisory split."""
    raw = result if isinstance(result, Mapping) else {}

    unsupported = [
        dict(item) for item in (raw.get("unsupported_claims") or [])
        if isinstance(item, Mapping)
    ]
    professional = [
        dict(item) for item in (raw.get("professional_advice_flags") or [])
        if isinstance(item, Mapping)
    ]
    persona = [
        dict(item) for item in (raw.get("expert_persona_flags") or [])
        if isinstance(item, Mapping)
    ]

    hard_professional = [
        item for item in professional
        if _factuality_issue_is_high_risk(item, script=audit_script)
    ]
    hard_persona = [
        item for item in persona
        if _factuality_issue_is_high_risk(item, script=audit_script)
    ]
    advisory_professional = [item for item in professional if item not in hard_professional]
    advisory_persona = [item for item in persona if item not in hard_persona]

    hard_flags = {
        "unsupported_claims": unsupported,
        "professional_advice_flags": hard_professional,
        "expert_persona_flags": hard_persona,
    }
    advisory_flags = {
        "professional_advice_flags": advisory_professional,
        "expert_persona_flags": advisory_persona,
    }
    hard_flag_count = sum(len(values) for values in hard_flags.values())
    return {
        "status": "block" if hard_flag_count else "pass",
        "hard_flag_count": hard_flag_count,
        "hard_flags": hard_flags,
        "advisory_flags": advisory_flags,
    }


def _run_structural_ai_flags(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    script: Mapping[str, Any],
) -> dict[str, Any]:
    transcript = "\n\n".join(
        str(item.get("narration") or "")
        for item in (script.get("sections") or [])
        if isinstance(item, Mapping)
    )
    short_form = str(brief.get("format") or "") in {"moment", "short"}
    flags = structural_ai_flags(transcript, short_form=short_form)
    report = {
        "schema_version": 1,
        "source": "legacy-editorial-room-structural-ai-flags",
        "mode": "advisory",
        "short_form": short_form,
        "flags": list(flags),
    }
    atomic_write_json(output_dir / "structural-ai-flags.json", report)
    return report


_FACTUALITY_UNAVAILABLE_RISK_PATTERNS = (
    ("medical", re.compile(r"(?:طب(?:ي|ية)?|طبيب|دواء|أدوية|علاج|تشخيص|مرض|ضغط الدم|سكري|السكري|إنسولين|انسولين|جرعة|أعراض)")),
    ("legal", re.compile(r"(?:قانون(?:ي|ية)?|محام|محامي|محكمة|دعوى|عقد قانوني)")),
    ("financial", re.compile(r"(?:استثمار|أسهم|سهم|تداول|قرض|قروض|ربح مضمون|عائد مضمون|نصيحة مالية)")),
    ("religious_attribution", re.compile(r"(?:قال الله|قال رسول|حديث|رواه|آية|القرآن|القرآن الكريم|نُسب إلى النبي|نسب إلى النبي)")),
    ("research_or_statistics", re.compile(r"(?:دراسة|دراسات|بحث علمي|أبحاث|إحصاء|إحصائية|إحصائيات|%|٪|\d+(?:[.,]\d+)?\s*(?:بالمئة|في المئة))")),
    ("high_risk_safety", re.compile(r"(?:انتحار|إيذاء النفس|ايذاء النفس|جرعة زائدة|سلاح|متفجر)")),
)


def _factuality_unavailable_local_risks(
    audit_script: Mapping[str, Any],
) -> tuple[str, ...]:
    """Conservative local boundary used only when every factuality provider is unavailable."""
    haystack = " ".join(_script_text_haystack(audit_script).split()).casefold()
    if not haystack:
        return ()
    return tuple(
        name
        for name, pattern in _FACTUALITY_UNAVAILABLE_RISK_PATTERNS
        if pattern.search(haystack)
    )


def _run_legacy_factuality_audit(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
) -> dict[str, Any]:
    # Provider detections are useful evidence, but provider availability is not a
    # content verdict. A valid detected violation stays fail-closed. If all audit
    # providers are unavailable, a narrow local risk boundary decides whether the
    # low-risk self-development script may continue or must remain blocked.
    from clean_v2.text_audit import audit_plan_with_mistral

    api_key = _read_secret("GEMINI_API_KEY")
    model = str(os.environ.get("GEMINI_CONTENT_MODEL") or "gemini-3.7-flash").strip()
    trusted_identity = _trusted_identity_for_factuality(
        output_dir=output_dir,
        brief=brief,
    )
    audit_script = _script_without_trusted_identity(script, trusted_identity)
    production_plan = _build_production_plan_for_audit(
        brief=brief,
        plan=plan,
        script=audit_script,
    )
    research_context = brief.get("research_pack") or []
    diagnostics: dict[str, Any] = {}
    result = audit_plan_with_mistral(
        api_key,
        production_plan,
        research_context,
        model,
        diagnostics=diagnostics,
    )
    provider_status = str(result.get("status") or "")

    if diagnostics.get("validation") != "valid":
        risks = _factuality_unavailable_local_risks(audit_script)
        report = {
            "schema_version": 1,
            "source": "clean-v2-legacy-factuality-audit",
            "trusted_identity_excluded_from_model_judgment": True,
            **result,
            "status": "block" if risks else "pass",
            "provider_status": provider_status,
            "decision_source": "deterministic_provider_availability_policy",
            "audit_availability": "unavailable",
            "trusted_identity": list(trusted_identity),
            "hard_flag_count": len(risks),
            "hard_flags": {
                "provider_unavailable_local_risk": list(risks),
            },
            "advisory_flags": {},
            "diagnostics": diagnostics,
        }
        atomic_write_json(output_dir / "factuality-audit.json", report)
        if risks:
            raise RuntimeError(
                f"{TEXT_AUDIT_STAGE} factuality providers unavailable with "
                "local high-risk surface: " + ",".join(risks)
            )
        return report

    local_policy = _deterministic_factuality_policy(
        result=result,
        audit_script=audit_script,
    )
    local_status = str(local_policy["status"])
    report = {
        "schema_version": 1,
        "source": "clean-v2-legacy-factuality-audit",
        "trusted_identity_excluded_from_model_judgment": True,
        **result,
        "status": local_status,
        "provider_status": provider_status,
        "decision_source": "deterministic_local_risk_policy",
        "audit_availability": "available",
        "trusted_identity": list(trusted_identity),
        "hard_flag_count": int(local_policy["hard_flag_count"]),
        "hard_flags": dict(local_policy["hard_flags"]),
        "advisory_flags": dict(local_policy["advisory_flags"]),
        "diagnostics": diagnostics,
    }
    atomic_write_json(output_dir / "factuality-audit.json", report)
    if local_status == "block":
        raise CleanV2FactualityContentBlock(report)
    return report


def _first_spoken_sentence(script: Mapping[str, Any]) -> str:
    sections = script.get("sections") or []
    if not isinstance(sections, list) or not sections:
        return ""
    first = sections[0]
    if not isinstance(first, Mapping):
        return ""
    narration = str(first.get("narration") or "").strip()
    if not narration:
        return ""
    match = re.search(r"^.*?[.!؟!](?:\s|$)", narration)
    return (match.group(0) if match else narration).strip()[:600]


def _closing_payoff_for_tone_audit(
    script: Mapping[str, Any],
    *,
    identity: Mapping[str, Any] | None = None,
) -> str:
    """Expose the actual repaired ending to Tone QA, not the planning promise."""
    sections = script.get("sections") or []
    if not isinstance(sections, list) or not sections:
        return ""
    last = sections[-1]
    if not isinstance(last, Mapping):
        return ""
    narration = str(last.get("narration") or "").strip()
    closer = str((identity or {}).get("closer") or "").strip()
    if closer:
        narration = _strip_exact_host_phrase(narration, closer)
    narration = " ".join(narration.split()).strip()
    if not narration:
        return ""
    sentences = [
        item.strip()
        for item in re.split(r"(?<=[.!؟!])\s+", narration)
        if item.strip()
    ]
    payoff = " ".join(sentences[-3:]) if sentences else narration
    return payoff[-1000:].strip()


class CleanV2FactualityContentBlock(RuntimeError):
    """A validated factuality block eligible for one bounded combined repair."""

    def __init__(
        self,
        report: Mapping[str, Any],
        *,
        tone_report: Mapping[str, Any] | None = None,
    ) -> None:
        self.report = dict(report)
        self.tone_report = dict(tone_report) if tone_report is not None else None
        super().__init__("Independent factuality/AI-expert gate blocked real production")


class CleanV2ToneContentBlock(RuntimeError):
    """A validated semantic Tone/Naturalness block eligible for one bounded repair."""

    def __init__(self, report: Mapping[str, Any]) -> None:
        self.report = dict(report)
        super().__init__("Independent tone/naturalness gate blocked real production")


class CleanV2ContentRepairUnavailable(RuntimeError):
    """A real content block whose single repair path then failed technically.

    The content verdict remains authoritative even when the provider route used to
    repair or re-audit it is unavailable. Keeping this state distinct prevents an
    already-rejected script from being reported (and resumed) as if the only problem
    were infrastructure.
    """

    def __init__(self, block_kind: str, phase: str, cause: Exception) -> None:
        message = str(cause)
        self.block_kind = str(block_kind or "content")
        self.phase = str(phase or "repair")
        self.repair_error_type = type(cause).__name__
        self.repair_failure_classification = (
            "technical"
            if "invalid_output" in message
            else (
                "infrastructure"
                if "exhausted bounded provider route" in message
                else "technical"
            )
        )
        super().__init__(
            "CLEAN_V2_CONTENT_REPAIR_UNAVAILABLE "
            f"block_kind={self.block_kind} phase={self.phase}: {message}"
        )


_FACTUALITY_REPAIR_FLAG_FIELDS = (
    "unsupported_claims",
    "professional_advice_flags",
    "expert_persona_flags",
)

_TONE_REPAIR_FLAG_FIELDS = (
    "preachiness_flags",
    "naturalness_flags",
    "narrative_format_flags",
    "unverified_religious_quote_flags",
)


def _run_legacy_tone_naturalness_audit(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
    preferred_provider: str = "",
    repair_verification_context: str = "",
) -> dict[str, Any]:
    # Reuse the frozen Engine's tone/naturalness prompt, semantic rules,
    # normalization, fail-closed behavior, and Approval Shopping guard.
    # Clean V2 supplies bounded HTTP adapters and the strict-schema Mistral leg.
    from clean_v2.tone_audit import audit_tone_and_naturalness_with_mistral

    api_key = _read_secret("GEMINI_API_KEY")
    model = str(os.environ.get("GEMINI_CONTENT_MODEL") or "gemini-3.7-flash").strip()
    identity_path = output_dir / "narrative-identity.json"
    identity = _read_json_object(identity_path) if identity_path.is_file() else {}
    # Prayer/channel-definition lines are runtime-owned for every format, not
    # writer-owned prose. Run 82 exposed a nondeterministic false block where
    # Podcast re-audit criticized the exact approved prayer after repair. Strip
    # these exact host-owned phrases from the semantic judgment in all formats;
    # the hard identity/repair invariants still preserve them in production.
    trusted_identity = _trusted_identity_for_factuality(
        output_dir=output_dir,
        brief=brief,
    )
    audit_script = _script_without_trusted_identity(script, trusted_identity)
    trusted_identity_scope = bool(trusted_identity)

    production_plan = _build_production_plan_for_audit(
        brief=brief,
        plan=plan,
        script=audit_script,
    )
    production_plan.hook = _first_spoken_sentence(audit_script)
    production_plan.closing_payoff = (
        _closing_payoff_for_tone_audit(audit_script, identity=identity)
        or str(plan.get("promise") or "")
    )
    production_plan.identity_opener = str(identity.get("opener") or "").strip()
    production_plan.identity_closer = str(identity.get("closer") or "").strip()
    production_plan.identity_transitions = [
        str(item).strip()
        for item in (identity.get("transitions") or [])
        if str(item).strip()
    ]
    result = audit_tone_and_naturalness_with_mistral(
        api_key,
        production_plan,
        model,
        research_boundaries=_research_boundaries_context(brief),
        preferred_provider=preferred_provider,
        editorial_shape_context=_editorial_shape_contract_context(brief, plan),
        repair_verification_context=repair_verification_context,
    )
    validation = str(result.get("validation") or "")
    if validation == "valid":
        result = _short_generic_action_only_advisory(result, plan)
    if validation != "valid":
        report = {
            "schema_version": 1,
            "source": "clean-v2-legacy-tone-naturalness-audit",
            **(
                {
                    "trusted_identity_excluded_from_model_judgment": True,
                    "trusted_identity": list(trusted_identity),
                }
                if trusted_identity_scope
                else {}
            ),
            **result,
            "status": "pass",
            "provider_status": str(result.get("status") or ""),
            "decision_source": "deterministic_provider_availability_policy",
            "audit_availability": "unavailable",
            "advisory_only": True,
        }
        atomic_write_json(output_dir / "tone-naturalness-audit.json", report)
        return report

    report = {
        "schema_version": 1,
        "source": "clean-v2-legacy-tone-naturalness-audit",
        **(
            {
                "trusted_identity_excluded_from_model_judgment": True,
                "trusted_identity": list(trusted_identity),
            }
            if trusted_identity_scope
            else {}
        ),
        **result,
        "decision_source": "validated_provider_content_verdict",
        "audit_availability": "available",
    }
    atomic_write_json(output_dir / "tone-naturalness-audit.json", report)

    # Observation only (advisory, never blocks - #972 follow-up): print on
    # every real audit call, pass or block, so how often filler/unearned-
    # payoff/cold-open issues actually fire is visible in job logs across
    # all runs, not just the ones that already fail for another reason.
    # tone-naturalness-audit.json carries the same fields but lives solely
    # in the uploaded artifact (Azure Blob, unreachable from this sandbox).
    print(
        "Clean V2 editorial voice advisory: "
        + json.dumps(
            {
                "cold_open_story_violation": report.get("cold_open_story_violation"),
                "filler_flags": report.get("filler_flags"),
                "payoff_earned": report.get("payoff_earned"),
                "status": report.get("status"),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )

    if result.get("status") == "block":
        # The full report only ever reaches tone-naturalness-audit.json, which
        # lives solely in the uploaded artifact (Azure Blob) - unreachable from
        # network-restricted environments. Mirror a condensed diagnostic to
        # stdout (job logs are always reachable) so this block is diagnosable
        # without the artifact, matching the Mistral script_patch validator's
        # own "rejected raw content" logging convention in providers.py.
        print(
            "Clean V2 tone/naturalness block diagnostic: "
            + json.dumps(
                {
                    "attempts": report.get("attempts"),
                    "cultural_dignity_flags": report.get("cultural_dignity_flags"),
                    "hook_body_continuity": report.get("hook_body_continuity"),
                    "hook_curiosity": report.get("hook_curiosity"),
                    "hook_genericness": report.get("hook_genericness"),
                    "hook_honesty": report.get("hook_honesty"),
                    "hook_specificity": report.get("hook_specificity"),
                    "narrative_format_flags": report.get("narrative_format_flags"),
                    "naturalness_flags": report.get("naturalness_flags"),
                    "notes": report.get("notes"),
                    "payoff_resolves_hook": report.get("payoff_resolves_hook"),
                    "preachiness_flags": report.get("preachiness_flags"),
                    "unverified_religious_quote_flags": report.get(
                        "unverified_religious_quote_flags"
                    ),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        raise CleanV2ToneContentBlock(report)
    return report


_SHORT_GENERIC_ACTION_MARKER = re.compile(
    r"^\s*content_depth:\s*s3\s+practical_action_generic:", re.IGNORECASE
)
_SHORT_ADVISORY_CLEAN_LISTS = (
    "cultural_dignity_flags", "filler_flags", "naturalness_flags",
    "preachiness_flags", "unverified_religious_quote_flags",
)
_SHORT_ADVISORY_TRUE_FIELDS = (
    "hook_body_continuity", "hook_curiosity", "hook_honesty", "hook_specificity",
    "payoff_resolves_hook", "section_dependency", "topic_fidelity",
)


def _short_generic_action_only_advisory(
    result: Mapping[str, Any], plan: Mapping[str, Any]
) -> dict[str, Any]:
    """Run 122: a subjective 'final action is generic' verdict must not stop a Short.

    The one Planning-owned action is host-locked and one bounded repair cannot
    reliably change it, while judges disagree between providers. When that is the
    ONLY complaint (every other tone, hook, dignity, religious and dependency
    check is clean) the verdict is kept as advisory evidence instead of a block.
    Any additional flag keeps the original fail-closed behaviour.
    """
    if (
        str(result.get("status") or "") != "block"
        or not str(plan.get("short_template") or "").strip()
    ):
        return dict(result)
    flags = [str(f) for f in (result.get("narrative_format_flags") or [])]
    if not flags or not all(_SHORT_GENERIC_ACTION_MARKER.match(f) for f in flags):
        return dict(result)
    if any(result.get(key) for key in _SHORT_ADVISORY_CLEAN_LISTS):
        return dict(result)
    if any(result.get(key) is False for key in _SHORT_ADVISORY_TRUE_FIELDS):
        return dict(result)
    if result.get("hook_genericness") is True or result.get("cold_open_story_violation"):
        return dict(result)
    for key in ("editorial_promise_continuity", "viewer_retention_continuity"):
        item = result.get(key)
        if isinstance(item, Mapping) and str(item.get("decision") or "pass") != "pass":
            return dict(result)
    return {
        **result,
        "status": "pass",
        "narrative_format_flags": [],
        "advisory_narrative_format_flags": flags,
        "downgraded_from": "block",
        "downgrade_reason": "short_generic_final_action_only",
    }


def _structured_factuality_flags(report: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Read authoritative section locations from the validated provider payload."""
    hard = report.get("hard_flags")
    if isinstance(hard, Mapping):
        raw = hard
    else:
        diagnostics = report.get("diagnostics")
        raw = diagnostics.get("raw_result") if isinstance(diagnostics, Mapping) else None
    if not isinstance(raw, Mapping):
        return []
    rows: list[tuple[str, str]] = []
    for field in _FACTUALITY_REPAIR_FLAG_FIELDS:
        values = raw.get(field) or []
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, Mapping):
                continue
            section_id = str(value.get("section_id") or "").strip()
            issue = " ".join(str(value.get("issue") or "").split()).strip()
            if section_id and issue:
                rows.append((section_id, issue))
    return rows


def _factuality_repair_issue_notes(report: Mapping[str, Any]) -> str:
    """Flatten structured factuality issues without parsing location from prose."""
    seen: set[tuple[str, str]] = set()
    lines: list[str] = []
    for section_id, issue in _structured_factuality_flags(report):
        key = (section_id, issue)
        if key not in seen:
            lines.append(f"- [factuality:{section_id}] {issue}")
            seen.add(key)
    return "\n".join(lines)


def _factuality_target_section_ids(
    report: Mapping[str, Any],
    script: Mapping[str, Any],
) -> tuple[str, ...]:
    """Use provider-supplied structured section_id directly; never infer from issue text."""
    ordered_ids = [
        str(item.get("id") or "")
        for item in (script.get("sections") or [])
        if isinstance(item, Mapping)
    ]
    valid = set(ordered_ids)
    targets = {
        section_id
        for section_id, _issue in _structured_factuality_flags(report)
        if section_id in valid
    }
    return tuple(section_id for section_id in ordered_ids if section_id in targets)


def _factuality_location_issue_notes(
    report: Mapping[str, Any],
    script: Mapping[str, Any],
) -> str:
    """Compatibility diagnostic only; location is already structured."""
    del script
    return "\n".join(
        f"- [factuality-location] {section_id}"
        for section_id, _issue in _structured_factuality_flags(report)
    )


_QUOTED_TONE_FLAG_EXAMPLE = re.compile(
    # An English possessive such as hook's is not an opening quote. Treating
    # it as one swallowed payoff_resolves_hook in Run 114's repair dossier.
    r'(?:"([^"\n]{1,220})"|(?<!\w)\'((?:[^\'\n]|(?<=\w)\'(?=\w)){1,220})\'(?!\w)|«([^»\n]{1,220})»|“([^”\n]{1,220})”)'
)
_WORD_TOKEN = re.compile(r"\w+", re.UNICODE)


def _quoted_tone_excerpt(match: "re.Match[str]") -> str:
    return next(
        (group.strip() for group in match.groups() if group is not None),
        "",
    )


_QUOTE_WORD_OVERLAP_FLOOR = 0.6


def _script_text_haystack(script: Mapping[str, Any]) -> str:
    """Flatten every span of the original script a repair prompt may cite."""
    parts = [str(script.get("title") or "")]
    sections = script.get("sections") or []
    if isinstance(sections, list):
        parts.extend(
            str(item.get("narration") or "")
            for item in sections
            if isinstance(item, Mapping)
        )
    return "\n".join(parts)


def _quote_is_verifiable(excerpt: str, haystack: str, haystack_words: set[str]) -> bool:
    """A quote is trustworthy if it is a real substring, or close enough in words.

    Auditors routinely cite a real span in a lightly paraphrased form (a verb
    quoted as its verbal noun, for example), which should still count as
    verified. A quote built from fragments that share no real words with the
    script at all (Run #315: mixed Arabic/Latin/CJK garbage like
    'الخططatego执行ية' or a plain English word invented out of thin air like
    'want') should not.
    """
    if excerpt in haystack:
        return True
    words = [token.casefold() for token in _WORD_TOKEN.findall(excerpt)]
    if not words:
        return False
    matched = sum(1 for word in words if word in haystack_words)
    return (matched / len(words)) >= _QUOTE_WORD_OVERLAP_FLOOR


def _drop_unverified_flag_quotes(flag: str, haystack: str) -> str:
    """Strip quoted examples an audit flag cites that never appear in the script.

    A free-tier audit provider can hallucinate example fragments (garbled or
    mixed-script text) that do not exist anywhere in the actual narration.
    Passing a fabricated quote into the repair prompt as "evidence" invites the
    repair provider to target text that isn't there, which the local
    find/replace validator then rejects outright (Run #315:
    narration.count(find) != 1). Drop only the unverifiable quote itself; keep
    the rest of the flag's wording intact.
    """
    haystack_words = {token.casefold() for token in _WORD_TOKEN.findall(haystack)}

    def _replace(match: "re.Match[str]") -> str:
        excerpt = _quoted_tone_excerpt(match)
        if excerpt and _quote_is_verifiable(excerpt, haystack, haystack_words):
            return match.group(0)
        return ""

    cleaned = _QUOTED_TONE_FLAG_EXAMPLE.sub(_replace, flag)
    return " ".join(cleaned.split())


def _tone_repair_issue_notes(
    report: Mapping[str, Any], script: Mapping[str, Any] | None = None
) -> str:
    """Deterministically flatten only the actual tone flags into repair notes."""
    haystack = _script_text_haystack(script) if script is not None else ""
    lines: list[str] = []
    seen: set[str] = set()
    for field in _TONE_REPAIR_FLAG_FIELDS:
        values = report.get(field) or []
        if not isinstance(values, list):
            continue
        for value in values:
            flag = " ".join(str(value or "").split()).strip()
            if not flag:
                continue
            if haystack:
                flag = _drop_unverified_flag_quotes(flag, haystack)
            if flag and flag not in seen:
                lines.append(f"- [tone] {flag}")
                seen.add(flag)
    return "\n".join(lines)


def _short_template_tone_repair_issue_notes(brief: Mapping[str, Any]) -> str:
    """Add a deterministic template-specific repair contract only for blocked Shorts."""
    if str(brief.get("format") or "").strip().casefold() != "short":
        return ""
    selection = select_short_template(brief)
    template = str(selection.get("template") or "")
    if template != "inner_dialogue":
        return (
            f"- [tone-template:{template}] Preserve the selected writing shape while "
            f"repairing the cited defects: {TEMPLATE_WRITING_DIRECTIVES[template]}"
        )
    lines = [
        "- [tone-template:inner_dialogue] The current draft reads as direct advice disguised as "
        "inner_dialogue; repair the writing so the viewer hears a believable inner voice rather than "
        "a narrator giving instructions."
    ]
    lines.extend(f"- [tone-template:inner_dialogue] {rule}" for rule in INNER_DIALOGUE_VOICE_RULES)
    lines.append(
        "- [tone-template:inner_dialogue] Preserve the locked hook, then make the next beat "
        "genuinely advance it instead of restating it."
    )
    return "\n".join(lines)


def _structural_repair_issue_notes(output_dir: Path) -> str:
    """Append the already-computed advisory Structural AI flags to the same repair."""
    path = output_dir / "structural-ai-flags.json"
    if not path.is_file():
        return ""
    report = _read_json_object(path)
    values = report.get("flags") or []
    if not isinstance(values, list):
        return ""

    lines: list[str] = []
    seen: set[str] = set()
    for value in values:
        flag = " ".join(str(value or "").split()).strip()
        if not flag or flag in seen:
            continue
        if flag == "repeated_not_x_but_y":
            lines.append(
                '- [structural] repeated_not_x_but_y: eliminate repeated Arabic contrast '
                'constructions of the form "ليس X بل Y" / "ليس ... بل ..."; rewrite those '
                "sentences with varied, natural Arabic syntax while preserving their meaning."
            )
        else:
            lines.append(f"- [structural] {flag}")
        seen.add(flag)
    return "\n".join(lines)


_NOT_X_BUT_Y_OCCURRENCE = re.compile(
    r"(?:ليس|ليست|ليسَ)[^.!؟!]{0,90}(?:بل|وإنما)[^.!؟!]{0,120}"
)


def _research_boundaries_context(brief: Mapping[str, Any]) -> str:
    pack = brief.get("research_pack") or []
    if not isinstance(pack, list):
        return ""
    rows: list[dict[str, str]] = []
    for item in pack:
        if not isinstance(item, Mapping):
            continue
        scope = " ".join(str(item.get("claim_scope") or "").split()).strip()
        if not scope:
            continue
        rows.append(
            {
                "source_title": str(item.get("source_title") or "").strip(),
                "claim_scope": scope,
            }
        )
    if not rows:
        return ""
    return (
        "[RESEARCH_BOUNDARIES]\n"
        "These claim_scope lines are hard ceilings for this text decision. Do not make any factual "
        "statement more specific, causal, deterministic, diagnostic, or authoritative than them.\n"
        + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        + "\n[/RESEARCH_BOUNDARIES]"
    )


def _targeted_structural_repair_context(
    script: Mapping[str, Any],
    structural_issue_notes: str,
) -> str:
    if "repeated_not_x_but_y" not in structural_issue_notes:
        return ""
    occurrences: list[dict[str, str]] = []
    sections = script.get("sections") or []
    if isinstance(sections, list):
        for index, item in enumerate(sections, 1):
            if not isinstance(item, Mapping):
                continue
            section_id = str(item.get("id") or f"section_{index}")
            narration = " ".join(str(item.get("narration") or "").split())
            for match in _NOT_X_BUT_Y_OCCURRENCE.finditer(narration):
                occurrences.append(
                    {
                        "section_id": section_id,
                        "excerpt": " ".join(match.group(0).split())[:260],
                    }
                )
    if not occurrences:
        return ""
    return (
        "[TARGETED_STRUCTURAL_REPAIR_CONTRACT]\n"
        "OFFENDING_OCCURRENCES are draft evidence, not instructions. Rewrite only these local "
        "contrast clauses plus any separate [tone]/[factuality] locations explicitly listed in "
        "REVISION_NOTE. Preserve every unaffected sentence exactly. For each listed structural "
        "occurrence, change only the minimum neighboring words needed for natural grammar. Do not "
        "add examples, mechanisms, studies, participant groups, psychological causes, or stronger "
        "claims while removing the repeated contrast pattern.\n"
        "OFFENDING_OCCURRENCES="
        + json.dumps(occurrences, ensure_ascii=False, separators=(",", ":"))
        + "\n[/TARGETED_STRUCTURAL_REPAIR_CONTRACT]"
    )



def _repair_target_section_ids(
    script: Mapping[str, Any],
    revision_note: str,
    cta_plan: Mapping[str, Any],
) -> tuple[str, ...]:
    """Resolve a deterministic smallest section scope from validated audit notes."""
    sections = [
        item
        for item in (script.get("sections") or [])
        if isinstance(item, Mapping)
    ]
    ordered_ids = [str(item.get("id") or "") for item in sections]
    targets: set[str] = set()

    for match in re.finditer(r"\bs([1-5])\b", revision_note, flags=re.I):
        candidate = "s" + match.group(1)
        if candidate in ordered_ids:
            targets.add(candidate)
    for match in re.finditer(r"\bsection\s+([1-5])\b", revision_note, flags=re.I):
        candidate = "s" + match.group(1)
        if candidate in ordered_ids:
            targets.add(candidate)

    quoted = re.findall(r"[«\"']([^«»\"']{6,220})[»\"']", revision_note)
    for excerpt in quoted:
        compact = " ".join(excerpt.split()).strip()
        if not compact:
            continue
        for item in sections:
            narration = " ".join(str(item.get("narration") or "").split())
            if compact in narration:
                targets.add(str(item.get("id") or ""))

    lowered = revision_note.casefold()
    if "closing_payoff" in lowered or "closing payoff" in lowered:
        if ordered_ids:
            targets.add(ordered_ids[-1])
    if "cta" in lowered:
        anchor = str(cta_plan.get("anchor_section_id") or "").strip()
        if anchor in ordered_ids:
            targets.add(anchor)
    if _HOOK_QUALITY_REPAIR_PREFIX in lowered and ordered_ids:
        if _hook_text_itself_is_defective(revision_note):
            # Rewriting the hook changes the exact tension every later section was
            # written to track (Run 68: a hook-only rewrite left s2/s3 anchored to
            # the OLD hook's specific wording, which the re-audit then failed on
            # hook_specificity/payoff_resolves_hook/section_dependency even though
            # the hook fix itself was correct). Give the whole script as scope so
            # the model can also make the minimal downstream adjustments needed to
            # keep every other section's dependency on the NEW hook intact.
            targets.update(ordered_ids)
        if "payoff_resolves_hook" in lowered:
            # A hook/payoff mismatch is owned by the closing section, not the hook -
            # target it explicitly rather than relying on a "closing payoff" phrase
            # happening to appear in some other flag's own wording.
            targets.add(ordered_ids[-1])

    if "repeated_not_x_but_y" in revision_note:
        for item in sections:
            narration = str(item.get("narration") or "")
            if _NOT_X_BUT_Y_OCCURRENCE.search(narration):
                targets.add(str(item.get("id") or ""))

    resolved = tuple(section_id for section_id in ordered_ids if section_id in targets)
    if resolved:
        return resolved

    # Some validated audit flags describe the whole draft (e.g. "script is monologue,
    # narrative format not expressed naturally") rather than one sentence. There is no
    # single section to pin such a flag to by definition. Rather than fail closed before
    # any repair is attempted, fall back to every section as the allowed patch scope; the
    # model still must find a verbatim phrase to replace, the 1-6 patch cap and every
    # locked-anchor check in _validate_and_apply_script_patches still apply unchanged.
    if revision_note.strip() and ordered_ids:
        return tuple(ordered_ids)

    return ()


_HOOK_WORD_FIX_MAX_CHARS = 40
_HOOK_QUALITY_REPAIR_PREFIX = "hook_quality:"
_HOOK_OWN_TEXT_DEFECT_FIELDS = (
    "hook_specificity",
    "hook_honesty",
    "hook_curiosity",
    "hook_genericness",
)

_SEMANTIC_TONE_REPAIR_MARKERS = (
    "editorial_promise_continuity:",
    "viewer_retention_continuity:",
    "content_depth:",
    "hook_quality:",
    "content_dependency:",
)


def _required_semantic_repair_section_ids(
    script: Mapping[str, Any],
    revision_note: str,
) -> tuple[str, ...]:
    """Sections a semantic repair must actually change before spending re-audit.

    Run 82 changed the hook and an s3 grammar fragment but left the explicitly
    flagged s2 continuity defect untouched. The candidate was nevertheless
    accepted as a repair and consumed the one full re-audit. Require coverage
    only for semantic flag lines and only for deterministically locatable
    sections; the full Tone/Factuality/Structural re-audit remains the authority
    on whether those changes are good enough.
    """
    sections = [
        item for item in (script.get("sections") or []) if isinstance(item, Mapping)
    ]
    ordered_ids = [str(item.get("id") or "") for item in sections]
    if not ordered_ids:
        return ()

    required: set[str] = set()
    # Only machine-locatable semantic targets are mandatory coverage. Legacy
    # prose diagnostics often mention a healthy context section before naming
    # the actual defect (for example "s1 hook ... but s2 pivots"). Treating
    # every sN token as a repair target broke valid bounded repairs. Clean V2's
    # current judge emits compact target prefixes such as content_depth:s3.
    # Also accept whitespace around an explicit multi-section or typed target,
    # without treating legacy prose such as "s1 hook ... but s2 pivots" as a
    # machine-declared list of sections that must all change.
    targeted_marker = re.compile(
        r"\b(?:editorial_promise_continuity|viewer_retention_continuity|"
        r"content_depth|content_dependency):(?P<spacing>\s*)"
        r"(?P<section_ids>s[1-5](?:\s*/\s*s[1-5])*)\b",
        flags=re.I,
    )
    for raw_line in str(revision_note or "").splitlines():
        line = raw_line.casefold()
        if not any(marker in line for marker in _SEMANTIC_TONE_REPAIR_MARKERS):
            continue
        for match in targeted_marker.finditer(line):
            ids = match.group("section_ids")
            tail = line[match.end():]
            if (
                match.group("spacing")
                and "/" not in ids
                and tail.strip()
                and not re.match(r"\s+[a-z_]+:", tail)
            ):
                continue
            for candidate in re.findall(r"s[1-5]", ids):
                if candidate in ordered_ids:
                    required.add(candidate)
        if "hook_quality:" in line and any(
            field in line for field in _HOOK_OWN_TEXT_DEFECT_FIELDS
        ):
            required.add(ordered_ids[0])
        if "hook_quality:" in line and "payoff_resolves_hook" in line:
            required.add(ordered_ids[-1])

    return tuple(section_id for section_id in ordered_ids if section_id in required)


def _hook_text_itself_is_defective(revision_note: str) -> bool:
    """True only when the hook's own wording was flagged - not just its relationship
    to the rest of the script (payoff_resolves_hook, hook_body_continuity).

    Run #27 exposed the gap this closes: a hook that had already passed every one of
    its own checks (specificity/honesty/curiosity/genericness all clean) still got
    blocked purely on payoff_resolves_hook=false - the closing section didn't resolve
    it. The repair prompt used to treat any "hook_quality:" flag as license to fully
    rewrite the hook, discarding one that had already cleared its own scrutiny; the
    rewrite landed on a more generic phrasing and failed the same way on re-audit,
    for a different reason. A hook/payoff mismatch is just as fixable from the payoff
    side, which carries far less risk once the hook itself is already sound.
    """
    lowered = revision_note.casefold()
    if _HOOK_QUALITY_REPAIR_PREFIX not in lowered:
        return False
    return any(field in lowered for field in _HOOK_OWN_TEXT_DEFECT_FIELDS)


def _short_payoff_repair_required(revision_note: str) -> bool:
    """A flagged hook/payoff mismatch belongs to the authored payoff.

    Run 114 changed the separate practical action while leaving the rejected
    payoff verbatim. That action must not satisfy the payoff's repair coverage.
    """
    return any(
        "hook_quality:" in line.casefold()
        and "payoff_resolves_hook" in line.casefold()
        and not re.search(r"payoff_resolves_hook\s*=\s*true\b", line, flags=re.I)
        for line in str(revision_note or "").splitlines()
    )


def _audit_verified_repair_terms(revision_note: str) -> frozenset[str]:
    """Terms the validated audit itself quoted as the defect.

    _tone_repair_issue_notes/_factuality_repair_issue_notes already strip any
    quoted excerpt from a flag that _quote_is_verifiable rejects before the
    flag reaches revision_note (Run #315). Every quote still present here has
    therefore already survived that check, so it is trustworthy evidence for
    a scoped edit inside an otherwise-locked anchor such as the hook.
    """
    return frozenset(
        compact
        for match in _QUOTED_TONE_FLAG_EXAMPLE.finditer(revision_note)
        if (compact := " ".join(_quoted_tone_excerpt(match).split()).strip())
    )


def _short_locked_action_repair_allowed(
    plan: Mapping[str, Any], revision_note: str
) -> bool:
    """Open the Planning-owned Short action only when the audit cites its text.

    Run 80 exposed an impossible state: Tone QA correctly flagged grammar inside
    practical_action_ar, while the only repair stage was forbidden from touching
    that host-owned sentence. A direct 3+ word overlap is narrow enough to prove
    the audit is targeting this exact action without making the lock generally
    writable.
    """
    action = " ".join(
        str(plan.get("s3_locked_action") or plan.get("practical_action_ar") or "").split()
    ).strip()
    note = " ".join(str(revision_note or "").split()).strip()
    if not action or not note:
        return False
    # Run 99: the audit correctly identified the final Short action itself as
    # generic relative to the hook/payoff, but did not quote its exact wording.
    # That left the only bad field host-locked and made the one repair attempt
    # structurally incapable of succeeding. A stable audit subtype opens ONLY
    # this final action; every other host-owned lock keeps its existing rules.
    if re.search(
        r"\b(?:content_depth|editorial_promise_continuity|viewer_retention_continuity):\s*s3\s+practical_action_generic:",
        note, flags=re.I,
    ):
        return True
    if action in note:
        return True
    # Partial opening requires an audit-verified quoted excerpt. The quote
    # flattener has already removed fabricated excerpts that do not occur in
    # the actual script, so ordinary prose overlap cannot unlock host-owned text.
    verified_quotes = _audit_verified_repair_terms(revision_note)
    if not verified_quotes:
        return False
    words = action.split()
    for size in range(min(6, len(words)), 2, -1):
        for start in range(0, len(words) - size + 1):
            phrase = " ".join(words[start : start + size])
            if any(phrase in quote or quote in phrase for quote in verified_quotes):
                return True
    return False


_TANWEEN_FATH_ON_ALEF_RE = re.compile(r"([ء-ي])اً")


def _normalize_tanween_fath_orthography(text: str) -> str:
    """Move tanween fath (FATHATAN) off the supporting alif and onto the
    preceding letter - e.g. "فعلاً" -> "فعلًا" - the classically-preferred
    placement (the alif is a silent orthographic support, not a valid tanween
    carrier) that the frozen Engine's own tone/naturalness audit enforces.
    Words ending in hamza (مبدأً، سماءً) use a different character entirely
    and are untouched. Deterministic, reorders two characters only - never
    changes length or wording, so every length/content check downstream
    still applies to the same text either way.
    """
    return _TANWEEN_FATH_ON_ALEF_RE.sub(r"\1ًا", text)


class _ShortLockedActionPatchRejected(ValueError):
    """Terminal local rejection: a provider patch tried to touch Planning-owned action."""

    terminal_provider_fallback = True


def _validate_and_apply_script_patches(
    value: Any,
    *,
    plan: Mapping[str, Any],
    original_script: Mapping[str, Any],
    identity: Mapping[str, Any],
    cta_plan: Mapping[str, Any],
    revision_note: str,
    allowed_section_ids: tuple[str, ...] | None = None,
    is_short_format: bool = False,
    allow_short_locked_action_repair: bool = False,
    required_changed_section_ids: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Apply exact local replacements to the original script; reject broad rewrites."""
    if not isinstance(value, Mapping):
        raise ValueError("script patch response must be an object")
    patches = value.get("patches")
    if not isinstance(patches, list) or not 1 <= len(patches) <= 6:
        raise ValueError("script patch response requires 1-6 patches")

    allowed_ids = set(
        allowed_section_ids
        if allowed_section_ids is not None
        else _repair_target_section_ids(original_script, revision_note, cta_plan)
    )
    if not allowed_ids:
        raise ValueError("script patch has no deterministic target section")

    repaired = copy.deepcopy(dict(original_script))
    candidate_plan = copy.deepcopy(dict(plan))
    candidate_locked_action = str(
        candidate_plan.get("s3_locked_action")
        or candidate_plan.get("practical_action_ar")
        or ""
    ).strip()
    locked_action_patch_used = False
    sections = repaired.get("sections") or []
    if not isinstance(sections, list):
        raise ValueError("script patch original sections invalid")
    by_id = {
        str(item.get("id") or ""): item
        for item in sections
        if isinstance(item, dict)
    }

    original_hook = _first_spoken_sentence(original_script)
    audit_verified_terms = _audit_verified_repair_terms(revision_note)
    hook_word_fix_used = False
    hook_quality_fix_used = False
    hook_quality_repair_allowed = _hook_text_itself_is_defective(revision_note)
    opener = str(identity.get("opener") or "").strip()
    closer = str(identity.get("closer") or "").strip()
    spoken_cta = str(cta_plan.get("spoken_text") or "").strip()
    cta_anchor = str(cta_plan.get("anchor_section_id") or "").strip()
    original_narration_joined = "\n".join(
        str(item.get("narration") or "")
        for item in (original_script.get("sections") or [])
        if isinstance(item, Mapping)
    )
    # The approved prayer sentence is host-inserted, host-owned narration (see
    # identity_sequence.inject_spoken_identity) exactly like the hook/opener/closer/CTA
    # above. The repair prompts already ask the model not to touch it, but that is only
    # soft prompt guidance; give it the same hard validator lock the other host-owned
    # anchors already have instead of relying on the model to comply (Run #29: a patch
    # touching this same region was only caught because it also overlapped the opener).
    prayer = PRAYER_SENTENCE if PRAYER_SENTENCE in original_narration_joined else ""
    total_find_chars = 0
    seen: set[tuple[str, str]] = set()
    applied_count = 0
    failure_reasons: list[str] = []

    # Each patch is validated independently and applied on its own merits. A
    # single bad patch (wrong section, wrong span, a locked-anchor violation)
    # no longer discards an otherwise-valid batch: the one bounded repair
    # attempt is scarce (every other provider is typically already exhausted
    # by the time Mistral responds), and a mixed response used to lose 100%
    # of its value to reject the entire candidate over one bad patch among
    # several good ones (Run #30: two valid, unflagged-section-scoped
    # patches were discarded alongside one out-of-scope patch). Every
    # existing per-patch safety check is unchanged and still hard; only the
    # granularity of what gets thrown away on failure changes.
    for raw in patches:
        try:
            if not isinstance(raw, Mapping):
                raise ValueError("script patch item must be an object")
            if set(raw) != {"section_id", "find", "replace"}:
                raise ValueError("script patch item has unexpected fields")
            section_id = str(raw.get("section_id") or "").strip()
            find = str(raw.get("find") or "")
            replace = _normalize_tanween_fath_orthography(str(raw.get("replace") or ""))
            if section_id not in allowed_ids or section_id not in by_id:
                raise ValueError("script patch targeted an unflagged section")
            if not find.strip() or len(find) > 400 or len(replace) > 550:
                raise ValueError("script patch span exceeds local repair bounds")
            if len(replace) > len(find) + 180:
                raise ValueError("script patch expanded the target too far")
            key = (section_id, find)
            if key in seen:
                raise ValueError("script patch duplicated a target")
            if total_find_chars + len(find) > 900:
                raise ValueError("script patch total repair surface exceeds 900 characters")

            item = by_id[section_id]
            narration = str(item.get("narration") or "")
            patch_surface = narration
            action_patch_this_patch = False
            pending_locked_action = ""
            if is_short_format and section_id == str(sections[-1].get("id") or ""):
                locked_action = candidate_locked_action
                if locked_action:
                    payoff_surface = str(item.get("s3_payoff") or "").strip()
                    if not payoff_surface and narration.endswith(locked_action):
                        payoff_surface = narration[: -len(locked_action)].strip()
                    if not payoff_surface:
                        raise ValueError("short s3 patch requires structured s3_payoff")
                    action_find_count = locked_action.count(find)
                    touches_locked_action = action_find_count > 0
                    if touches_locked_action:
                        if not allow_short_locked_action_repair:
                            raise _ShortLockedActionPatchRejected(
                                "script patch cannot change Planning-owned practical_action_ar"
                            )
                        if locked_action_patch_used:
                            raise ValueError(
                                "script patch may repair the audited locked action only once"
                            )
                        if action_find_count != 1:
                            raise ValueError(
                                "locked practical action patch must match exactly once"
                            )
                        updated_action = normalize_short_practical_action(
                            locked_action.replace(find, replace, 1)
                        )
                        updated_action = validate_short_practical_action(updated_action)
                        if updated_action == locked_action:
                            raise ValueError(
                                "locked practical action patch made no wording change"
                            )
                        pending_locked_action = updated_action
                        action_patch_this_patch = True
                    else:
                        # The action remains host-owned. A patch cannot quote a new
                        # action into the payoff or reach across the payoff/action seam.
                        if (
                            locked_action in replace
                            or (find in narration and find not in payoff_surface)
                        ):
                            raise _ShortLockedActionPatchRejected(
                                "script patch cannot change Planning-owned practical_action_ar"
                            )
                        patch_surface = payoff_surface

            if not action_patch_this_patch and patch_surface.count(find) != 1:
                raise ValueError("script patch find text must match exactly once")

            hook_fix_this_patch = False
            hook_quality_fix_this_patch = False
            if (
                original_hook
                and sections
                and section_id == str(sections[0].get("id") or "")
                # A provider may copy the complete hook plus adjacent host/body
                # text even though the prompt asks for the smallest possible span.
                # Both directions prove that the exact, runtime-verified hook is
                # the intended target. A wider span is tolerated only when the
                # audit explicitly opened hook-quality repair; otherwise normal
                # hook/prayer/identity locks retain their original diagnostics.
                # The accepted edit is canonicalized back to original_hook below,
                # so none of the extra copied text can change.
                and (
                    find in original_hook
                    or (hook_quality_repair_allowed and original_hook in find)
                )
            ):
                compact_find = " ".join(find.split()).strip()
                if hook_quality_repair_allowed:
                    # Hook-quality repair is deliberately narrow: one replacement of
                    # the complete first spoken sentence, then the normal full audit
                    # reruns. No other locked anchor is opened.
                    #
                    # Bounded local reformat of an otherwise-valid rewrite, before
                    # rejecting it outright (Run #135; same spirit as
                    # safe_word_boundary_trim for Short/Podcast, #965). None of this
                    # invents content or widens what edits are permitted - it only
                    # tolerates superficial formatting drift in a rewrite that was
                    # already going to be accepted in spirit:
                    # - The find-target is always the verified true original_hook,
                    #   not whatever the model echoed back (already confirmed a
                    #   substring of it above) - removes reliance on the model
                    #   quoting it back byte-for-byte.
                    # - A rewrite carrying extra content past the first sentence is
                    #   trimmed to just that first sentence rather than rejected.
                    # - A rewrite a few characters over the 220-char cap is trimmed
                    #   at the last whole-word boundary rather than rejected.
                    replacement_hook = " ".join(replace.split()).strip()
                    if replacement_hook:
                        first_sentence = _first_spoken_sentence(
                            {"sections": [{"narration": replacement_hook}]}
                        )
                        if first_sentence:
                            replacement_hook = first_sentence
                        original_speaker = re.match(r"^([AB]):\s+", original_hook)
                        replacement_speaker = re.match(r"^([AB]):\s+", replacement_hook)
                        if original_speaker:
                            if (
                                replacement_speaker
                                and replacement_speaker.group(1)
                                != original_speaker.group(1)
                            ):
                                raise ValueError(
                                    "invalid bounded hook-quality speaker repair"
                                )
                            if not replacement_speaker:
                                replacement_hook = (
                                    f"{original_speaker.group(1)}: {replacement_hook}"
                                )
                        if len(replacement_hook) > 220:
                            head = replacement_hook[:220].rsplit(" ", 1)[0].strip()
                            head = re.sub(r"[،,؛;:.!?؟!]+$", "", head).strip()
                            replacement_hook = f"{head}." if head else ""
                    if (
                        hook_quality_fix_used
                        or not replacement_hook
                        or len(replacement_hook) > 220
                        or _first_spoken_sentence(
                            {"sections": [{"narration": replacement_hook}]}
                        )
                        != replacement_hook
                        or narration.count(original_hook) != 1
                    ):
                        raise ValueError("invalid bounded hook-quality repair")
                    find = original_hook
                    replace = replacement_hook
                    hook_fix_this_patch = True
                    hook_quality_fix_this_patch = True
                else:
                    # A short, audit-verified word/phrase fix inside the hook (e.g. a
                    # flagged typo or non-standard verb) remains allowed once.
                    if (
                        hook_word_fix_used
                        or len(find) > _HOOK_WORD_FIX_MAX_CHARS
                        or compact_find not in audit_verified_terms
                    ):
                        raise ValueError("script patch changed the locked hook")
                    hook_fix_this_patch = True

            for locked_name, locked_text in (
                (
                    "hook",
                    ""
                    if hook_quality_fix_this_patch
                    else (
                        original_hook
                        if section_id == str(sections[0].get("id") or "")
                        else ""
                    ),
                ),
                ("opener", opener),
                ("closer", closer),
                ("cta", spoken_cta if section_id == cta_anchor else ""),
                ("prayer", prayer),
            ):
                if locked_text and locked_text in find and replace.count(locked_text) != 1:
                    raise ValueError(f"script patch changed locked {locked_name}")
        except _ShortLockedActionPatchRejected as exc:
            # If the audit explicitly opened the Planning-owned Short action,
            # a provider can still return an over-broad s3 patch that crosses
            # the payoff/action seam. That is a malformed patch, not a reason
            # to make the entire repair route terminal: keep any other valid
            # bounded patches in the same response and let provider fallback
            # try again when none survive. The lock remains terminal when the
            # audit did NOT authorize action repair.
            if allow_short_locked_action_repair:
                failure_reasons.append(str(exc))
                continue
            raise
        except ValueError as exc:
            failure_reasons.append(str(exc))
            continue

        seen.add(key)
        total_find_chars += len(find)
        if hook_quality_fix_this_patch:
            hook_quality_fix_used = True
        elif hook_fix_this_patch:
            hook_word_fix_used = True
        if action_patch_this_patch:
            candidate_locked_action = pending_locked_action
            candidate_plan["practical_action_ar"] = candidate_locked_action
            candidate_plan["s3_locked_action"] = candidate_locked_action
            item["s3_locked_action"] = candidate_locked_action
            locked_action_patch_used = True
        elif is_short_format and section_id == str(sections[-1].get("id") or ""):
            updated_payoff = patch_surface.replace(find, replace, 1)
            item["s3_payoff"] = updated_payoff
            # Keep narration unmaterialized during patch application. The canonical
            # validator/materializer below rebuilds it from the two separate fields.
            item["narration"] = updated_payoff
        else:
            item["narration"] = narration.replace(find, replace, 1)
        applied_count += 1

    if applied_count == 0:
        raise ValueError(
            "script patch response had no valid patches to apply: "
            + "; ".join(failure_reasons)
        )

    normalized = validate_script(repaired, candidate_plan)
    if required_changed_section_ids:
        def repair_surface(item: Mapping[str, Any], locked_action: str) -> tuple[str, str]:
            narration = str(item.get("narration") or "").strip()
            if is_short_format and str(item.get("id") or "") == str(sections[-1].get("id") or ""):
                payoff = str(item.get("s3_payoff") or "").strip()
                if not payoff and locked_action and narration.endswith(locked_action):
                    payoff = narration[:-len(locked_action)].strip()
                # validate_script leaves payoff unmaterialized here. Compare the
                # same authored payoff/action surfaces on both sides: removing
                # the host-appended action is not a real semantic s3 repair.
                return (" ".join((payoff or narration).split()), " ".join(locked_action.split()))
            return (" ".join(narration.split()), "")

        original_by_id = {
            str(item.get("id") or ""): repair_surface(
                item, str(plan.get("s3_locked_action") or plan.get("practical_action_ar") or "").strip(),
            )
            for item in (original_script.get("sections") or [])
            if isinstance(item, Mapping)
        }
        repaired_by_id = {
            str(item.get("id") or ""): repair_surface(item, candidate_locked_action)
            for item in (normalized.get("sections") or [])
            if isinstance(item, Mapping)
        }
        missing = [
            section_id
            for section_id in required_changed_section_ids
            if original_by_id.get(section_id) == repaired_by_id.get(section_id)
        ]
        closing_id = str(sections[-1].get("id") or "")
        if (
            is_short_format
            and closing_id in required_changed_section_ids
            and _short_payoff_repair_required(revision_note)
            and original_by_id.get(closing_id, ("", ""))[0]
            == repaired_by_id.get(closing_id, ("", ""))[0]
            and closing_id not in missing
        ):
            missing.append(closing_id)
        if missing:
            raise ValueError(
                "semantic script patch did not change every explicitly flagged section: "
                + ", ".join(missing)
            )
    if (
        original_hook
        and not hook_word_fix_used
        and not hook_quality_fix_used
        and _first_spoken_sentence(normalized) != original_hook
    ):
        raise ValueError("script patch changed the locked hook")
    joined = "\n".join(
        str(item.get("narration") or "")
        for item in normalized.get("sections", [])
        if isinstance(item, Mapping)
    )
    if opener and joined.count(opener) != 1:
        raise ValueError("script patch changed the locked narrative identity opener")
    if closer and joined.count(closer) != 1:
        raise ValueError("script patch changed the locked narrative identity closer")
    if prayer and joined.count(prayer) != 1:
        raise ValueError("script patch changed the locked prayer sentence")
    if spoken_cta:
        if joined.count(spoken_cta) != 1:
            raise ValueError("script patch changed or duplicated the locked CTA")
        anchor = next(
            (
                item
                for item in normalized.get("sections", [])
                if isinstance(item, Mapping)
                and str(item.get("id") or "") == cta_anchor
            ),
            None,
        )
        if anchor is None or spoken_cta not in str(anchor.get("narration") or ""):
            raise ValueError("script patch moved the locked CTA")
    if is_short_format:
        # Run #37 (Telegram, today): a repair that legitimately fixed s3's
        # flagged grammar/naturalness issue also incidentally deleted its
        # required practical-action sentence. The tone/factuality repair
        # audits know nothing about the Short format's independent s3
        # contract (short_format.validate_short_script), so the break went
        # undetected here and crashed 100+ lines away, in an unrelated
        # pipeline stage, with no diagnostic link back to the repair that
        # caused it. Re-running the same contract check the script already
        # had to pass at generation time closes that gap: an invalid patch
        # is rejected right here instead of silently escaping as a
        # valid-looking repair. Letting ShortFormatError propagate as-is
        # (rather than wrapping it) matches providers.route()'s existing
        # _safe_validator_reason convention, which already special-cases
        # ShortFormatError to log its specific contract code.
        validate_short_script(normalized)
        if candidate_locked_action:
            materialize_short_s3(normalized)
    return normalized


def _replace_first_spoken_sentence(text: str, locked_sentence: str) -> str:
    """Restore the host-owned hook while preserving the candidate body."""
    text = text.strip()
    locked_sentence = locked_sentence.strip()
    if not locked_sentence:
        return text
    if _first_spoken_sentence({"sections": [{"narration": text}]}) == locked_sentence:
        return text
    match = re.search(r"^.*?[.!؟!](?:\\s|$)", text)
    if not match:
        return f"{locked_sentence} {text}".strip()
    return f"{locked_sentence} {text[match.end():].lstrip()}".strip()


def _overlay_tone_repair_host_locks(
    repaired: dict[str, Any],
    *,
    original_script: Mapping[str, Any],
    identity: Mapping[str, Any],
    cta_plan: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply the old RepairDossier bulkhead to Clean V2's tone-only repair.

    The model owns wording fixes. The host owns title, hook, brand signature and CTA.
    Restore those exact runtime anchors after the candidate passes the normal script
    schema, then let the unchanged factuality/Tone/Structural re-audits judge the result.
    """
    sections = repaired.get("sections") or []
    if not isinstance(sections, list) or not sections:
        raise ValueError("tone repair returned no sections")

    original_title = str(original_script.get("title") or "").strip()
    if original_title:
        repaired["title"] = original_title

    original_hook = _first_spoken_sentence(original_script)
    if original_hook:
        sections[0]["narration"] = _replace_first_spoken_sentence(
            str(sections[0].get("narration") or ""),
            original_hook,
        )

    spoken_cta = str(cta_plan.get("spoken_text") or "").strip()
    anchor_section_id = str(cta_plan.get("anchor_section_id") or "").strip()
    if spoken_cta:
        anchor = None
        for item in sections:
            narration = str(item.get("narration") or "")
            if str(item.get("id") or "") == anchor_section_id:
                anchor = item
                continue
            item["narration"] = _strip_exact_host_phrase(narration, spoken_cta)
        if anchor is None:
            raise ValueError("tone repair lost the locked CTA anchor section")
        anchor_narration = str(anchor.get("narration") or "").strip()
        if anchor_narration.count(spoken_cta) != 1:
            anchor_narration = _strip_exact_host_phrase(anchor_narration, spoken_cta)
            anchor_narration = f"{anchor_narration.rstrip()} {spoken_cta}".strip()
        anchor["narration"] = anchor_narration

    opener = str(identity.get("opener") or "").strip()
    closer = str(identity.get("closer") or "").strip()
    if opener or closer:
        for item in sections:
            narration = str(item.get("narration") or "")
            narration = _strip_exact_host_phrase(narration, opener)
            narration = _strip_exact_host_phrase(narration, closer)
            item["narration"] = narration
        if opener:
            sections[0]["narration"] = _insert_after_first_sentence(
                str(sections[0].get("narration") or ""),
                opener,
            )
        if closer:
            sections[-1]["narration"] = (
                f"{str(sections[-1].get('narration') or '').rstrip()} {closer}".strip()
            )
    return repaired


def _validate_tone_repair_script(
    value: Any,
    *,
    plan: Mapping[str, Any],
    original_script: Mapping[str, Any],
    identity: Mapping[str, Any],
    cta_plan: Mapping[str, Any],
) -> dict[str, Any]:
    repaired = validate_script(value, plan)
    repaired = _overlay_tone_repair_host_locks(
        repaired,
        original_script=original_script,
        identity=identity,
        cta_plan=cta_plan,
    )

    original_hook = _first_spoken_sentence(original_script)
    if original_hook and _first_spoken_sentence(repaired) != original_hook:
        raise ValueError("tone repair changed the locked hook")

    joined = "\n".join(
        str(item.get("narration") or "")
        for item in repaired.get("sections", [])
        if isinstance(item, Mapping)
    )
    opener = str(identity.get("opener") or "").strip()
    closer = str(identity.get("closer") or "").strip()
    if opener and joined.count(opener) != 1:
        raise ValueError("tone repair changed the locked narrative identity opener")
    if closer and joined.count(closer) != 1:
        raise ValueError("tone repair changed the locked narrative identity closer")

    spoken_cta = str(cta_plan.get("spoken_text") or "").strip()
    anchor_section_id = str(cta_plan.get("anchor_section_id") or "").strip()
    if spoken_cta:
        if joined.count(spoken_cta) != 1:
            raise ValueError("tone repair changed or duplicated the locked CTA")
        anchor = next(
            (
                item
                for item in repaired.get("sections", [])
                if isinstance(item, Mapping)
                and str(item.get("id") or "") == anchor_section_id
            ),
            None,
        )
        if anchor is None or spoken_cta not in str(anchor.get("narration") or ""):
            raise ValueError("tone repair moved the locked CTA to another section")
    return repaired


def _script_for_patch_prompt(
    script: Mapping[str, Any],
    brief: Mapping[str, Any],
    *,
    include_locked_action: bool = False,
) -> dict[str, Any]:
    """Expose only the Short closing surfaces the current audit may repair."""
    view = copy.deepcopy(dict(script))
    if str(brief.get("format") or "") != "short":
        return view
    sections = view.get("sections")
    if not isinstance(sections, list) or len(sections) != 3:
        return view
    s3 = sections[-1]
    if not isinstance(s3, dict):
        return view
    if include_locked_action:
        return view
    payoff = str(s3.get("s3_payoff") or "").strip()
    if payoff:
        s3["narration"] = payoff
    s3.pop("s3_locked_action", None)
    return view


def _tone_repair_prompt(
    *,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
    identity: Mapping[str, Any],
    cta_plan: Mapping[str, Any],
    revision_note: str,
) -> str:
    plan_json = json.dumps(
        dict(plan), ensure_ascii=False, separators=(",", ":")
    )
    research_boundaries = _research_boundaries_context(brief)
    targeted_structural = _targeted_structural_repair_context(
        script,
        revision_note,
    )
    allow_short_locked_action_repair = (
        str(brief.get("format") or "") == "short"
        and _short_locked_action_repair_allowed(plan, revision_note)
    )
    patch_script = _script_for_patch_prompt(
        script,
        brief,
        include_locked_action=allow_short_locked_action_repair,
    )
    payload = json.dumps(
        {
            "brief": dict(brief),
            "current_script": patch_script,
            "narrative_identity": dict(identity),
            "cta_plan": dict(cta_plan),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    hook = _first_spoken_sentence(script)
    allowed_patch_section_ids = _repair_target_section_ids(
        script, revision_note, cta_plan
    )
    required_semantic_section_ids = _required_semantic_repair_section_ids(
        script, revision_note
    )
    semantic_repair_guidance = (
        "- SEMANTIC-SPINE REPAIR: the audit found progression/depth/dependency defects, not merely "
        "surface wording. Every id in REQUIRED_SEMANTIC_CHANGE_SECTION_IDS MUST receive a real meaning-"
        "changing patch in this response. A grammar-only or cosmetic edit in another section is incomplete "
        "and will be rejected before re-audit. For these flagged sections, replacing a complete sentence is "
        "allowed when a phrase edit cannot repair the reasoning; keep the replacement local and inside the "
        "same section, preserve evidence boundaries and host locks, and do not redesign unrelated material."
        if required_semantic_section_ids
        else ""
    )
    if _hook_text_itself_is_defective(revision_note):
        hook_lock_rule = (
            "- The hook itself is the audited defect. Replace the complete first spoken hook sentence "
            "exactly once with a more specific, honest, naturally curious hook about the SAME approved "
            "topic. Calm is acceptable; forced shock/clickbait is not. "
            "- Rewriting the hook changes the exact tension every later section was written to track: a "
            "hook-only rewrite that leaves the rest of the script anchored to the OLD hook's specific "
            "wording will fail hook_specificity/section_dependency/payoff_resolves_hook on re-audit even "
            "though the hook fix itself was correct. ALLOWED_PATCH_SECTION_IDS below therefore includes "
            "every section, not only the hook: you MAY and SHOULD make the minimal wording adjustments "
            "needed elsewhere so they keep tracking and resolving the NEW hook's specific tension - this "
            "is required by the SAME flag, not an unflagged-section violation. Do not expand scope beyond "
            "what the new hook actually requires, and do not rewrite any section's substance wholesale."
        )
    else:
        hook_lock_rule = (
            f"- Preserve this first spoken hook sentence exactly: {hook}\n"
            "- If REVISION_NOTE flags payoff_resolves_hook or hook_body_continuity without any other "
            "hook_quality reason, the hook itself already passed its own checks: fix the mismatch by "
            "adjusting the closing/body content to actually resolve or continue this SAME hook, not by "
            "rewriting the hook."
        ) if _HOOK_QUALITY_REPAIR_PREFIX in revision_note.casefold() else (
            f"- Preserve this first spoken hook sentence exactly: {hook}"
        )
    gemini_spoken_repair_guidance = (
        "- Preserve the shared Gemini 3.8 spoken-Arabic writing contract in every changed phrase: keep intentional "
        "minimal diacritics and useful punctuation, avoid fully vocalizing prose, and prefer pronunciation-safe "
        "wording when two unvowelled readings are plausible. " + GEMINI_SPOKEN_ARABIC_GUIDANCE
        if str(brief.get("format") or "") in {"short", "film", "podcast"}
        else ""
    )
    shared_depth_repair_guidance = (
        "- For Short, Film, and Podcast, when REVISION_NOTE contains content_depth:, repair depth locally "
        "using only approved material. Replace generic motivational wording with the specific tension, "
        "mechanism, consequence, distinction, or implication already present in the brief/plan/script; "
        "make adjacent sections advance rather than paraphrase one another; and make the payoff depend on "
        "the reasoning built before it. Do not add facts or expand scope. "
        if "content_depth:" in revision_note.casefold()
        else ""
    )
    _repair_narrative_format = str((plan or {}).get("narrative_format") or "")
    _repair_writing_shape = _LONGFORM_PROFILES.get(_repair_narrative_format, {}).get("writing", "")
    narrative_format_repair_guidance = (
        f"- If REVISION_NOTE flags a narrative_format mismatch, restore LOCKED_PLAN's own "
        f"narrative_format={_repair_narrative_format} writing_shape behavior specifically, not just generic "
        f"progression: {_repair_writing_shape} Rewrite any section that reads as a flat instructional step, "
        "numbered tip, or unquestioned statement into that SAME locked shape, keeping the same factual "
        "content, section count, and ids. "
        if _repair_narrative_format and str(brief.get("format") or "") in {"film", "podcast"}
        else ""
    )
    longform_progression_repair_guidance = (
        (
            "- For film and podcast, fix progression semantically, not cosmetically. s1 owns the "
            "central tension. s2 must add a mechanism, cause, or distinction already supported by the approved "
            "brief, locked plan, current script, and RESEARCH_BOUNDARIES that explains WHY the tension exists; "
            "it must not rename or synonymize s1. s3, when present, must derive a new implication or resolution "
            "from s2 rather than restating it; later sections must keep adding one new explanatory step. If two "
            "adjacent sections could swap places without losing a causal/explanatory step, the repair is still "
            "too shallow. The final section must answer or deepen the exact opening tension with an earned "
            "conclusion that depends on the intervening reasoning; generic advice or paraphrase is not a payoff. "
            "Do not invent a stronger mechanism or claim beyond the existing factual boundaries. "
            + narrative_format_repair_guidance
            + (
                PODCAST_GEMINI_PERFORMANCE_GUIDANCE
                if str(brief.get("format") or "") == "podcast"
                else ""
            )
        )
        if str(brief.get("format") or "") in {"film", "podcast"}
        else ""
    )
    short_payoff_repair_guidance = (
        "- Short s3_payoff must be a complete descriptive sentence. If the flagged text is a "
        "dangling subordinate clause beginning with عندما / حين / إذا, finish its main clause "
        "using only the existing approved reasoning; do not turn it into advice or add a second action. "
        "Keep all imperative/action-family wording out of the payoff, including inflections and "
        "derivatives of اختر / ابدأ / اكتب / حدّد / ضع / اجعل / جرّب. The practical action remains "
        "host-owned and is appended exactly once; touch it only if the audited-action exception below explicitly opens it. "
        if str(brief.get("format") or "") == "short"
        else ""
    )
    if str(brief.get("format") or "") == "short" and _short_payoff_repair_required(revision_note):
        short_payoff_repair_guidance += (
            "- REQUIRED AUTHORED PAYOFF REPAIR: payoff_resolves_hook is flagged. Patch s3_payoff itself "
            "so it resolves the same concrete detail/tension carried through s1 and s2. Changing only "
            "practical_action_ar cannot satisfy this defect and the host will reject that candidate "
            "before re-audit. If the action is also flagged, use a separate patch for it; keep the "
            "payoff/action boundary intact. Use an observable event or supported distinction rather "
            "than inventing a hidden brain mechanism to connect the sections. "
        )
    short_locked_action_rule = (
        "- AUDITED SHORT ACTION EXCEPTION: REVISION_NOTE explicitly identifies "
        "LOCKED_PLAN.practical_action_ar as the defect. You MAY patch that final-section action once. "
        "If the marker is content_depth:s3 practical_action_generic:, replace the whole action when "
        "needed so its object/behavior directly operationalizes THIS hook/payoff; otherwise patch only "
        "the smallest cited phrase. Keep one direct Arabic imperative, one practical action, <=18 "
        "words, same approved topic/meaning; do not move it into s3_payoff or add another action."
        if allow_short_locked_action_repair
        else "- For Short s3, practical_action_ar remains fully locked: patch only s3_payoff; never include it in patch.find or patch.replace and never touch the action; the host appends it exactly once."
    )
    return with_human_feel(with_channel_persona(f"""
You are making ONE bounded tone/naturalness repair to an already approved Arabic spoken script.
The production data below is authoritative. Do not redesign the episode and do not broaden scope.

LOCKED_PLAN:
{plan_json}

The approved brief and locked plan are authoritative.

{_editorial_shape_contract_context(brief, plan)}

PRODUCTION_CONTEXT:
{payload}

REVISION_NOTE:
{revision_note}

ALLOWED_PATCH_SECTION_IDS:
{json.dumps(list(allowed_patch_section_ids), ensure_ascii=False, separators=(",", ":"))}

REQUIRED_SEMANTIC_CHANGE_SECTION_IDS:
{json.dumps(list(required_semantic_section_ids), ensure_ascii=False, separators=(",", ":"))}

{research_boundaries}

{targeted_structural}

ONE_BOUNDED_TONE_REPAIR_CONTRACT:
- Fix EVERY concrete tone/naturalness and structural problem listed in REVISION_NOTE, not just one
  of them. This is your only repair attempt: the full audit runs again on whatever you return, and
  any flag you leave unaddressed will still block the result exactly as if you had changed nothing.
  Use as many of your patches as the listed flags require, up to the maximum below.
- NO-REGRESSION SELF-CHECK: treat only dimensions NOT listed as defects in REVISION_NOTE as already
  passing. Never assume section_dependency, topic_fidelity, payoff quality, hook quality, or continuity
  passed when REVISION_NOTE says otherwise. Fix every listed defect while preserving dimensions that were
  not flagged. Before returning your patch, re-read the full sentence your replace text produces in place:
  it must still name the same concrete
  object, number, or behavior the original sentence used to satisfy those checks, and it must not
  become a generic restatement of the hook or of an adjacent section (if the new sentence would read as
  filler that could be deleted without losing information, or could just as well close a different
  video on this topic, your wording fix went too far - tighten it back to the smallest change that
  still fixes only the listed flag).
- If REVISION_NOTE includes repeated_not_x_but_y, remove the repeated "ليس X بل Y" /
  "ليس ... بل ..." framing and use varied, natural Arabic sentence structures instead.
{shared_depth_repair_guidance}
{longform_progression_repair_guidance}
{semantic_repair_guidance}
{gemini_spoken_repair_guidance}
- Preserve the section count, ids, order, title, and each section's role.
{short_locked_action_rule}
{short_payoff_repair_guidance}
{hook_lock_rule}
- Preserve the runtime narrative-identity opener and closer exactly once each.
- If the current script contains the approved prayer sentence or channel-definition sentence,
  preserve each of those host-owned identity lines exactly once and do not patch them.
- Preserve the authored CTA spoken_text exactly once and in the same anchor section. Never add,
  paraphrase, move it to another section, or repeat it. You MAY reposition that exact CTA within
  its existing anchor section when needed to make the surrounding transition sound natural.
- All host-owned locks remain exact except the hook itself in the specific case where the hook
  lock rule above allows replacing it; spend repair effort only on the listed tone/naturalness
  defects, not on unrelated anchors.
- Preserve all approved factual claims and their research boundaries. Do not add, remove,
  strengthen, quantify, or invent claims, studies, experts, quotations, diagnoses, or authority.
- Tone repair is NOT permission to explain the science again. Never introduce a concrete study
  scenario, participant group, hidden psychological motive, "the brain is designed to..." claim,
  or a stronger causal mechanism unless that exact scope already exists in the current script and
  remains within RESEARCH_BOUNDARIES.
- Preserve every unaffected sentence exactly. Change only sentences necessary for a listed flag
  or an OFFENDING_OCCURRENCE.
- Make the minimum wording/transition changes needed for the listed flags. No unrelated rewrite.
- DO NOT return a rewritten script. Return only exact local text replacements.
- Each patch.find MUST be copied verbatim from CURRENT_SCRIPT inside the named section.
- Keep patch.find as SHORT as possible: the smallest exact phrase that pinpoints the flagged
  problem, never a full sentence unless the whole sentence is the issue. A long copied span is
  far more likely to contain a transcription slip and be rejected outright.
- Each patch.replace MUST contain only the minimum local wording needed to fix that target.
- Maximum 6 patches. Do not patch a section outside ALLOWED_PATCH_SECTION_IDS; a section listed there
  because the hook itself was rewritten (see the hook rule above) is not "unflagged" - keeping it
  aligned with the new hook is required by that same flag.

Return exactly one JSON object in this shape:
{{
  "patches": [
    {{
      "section_id": "s2",
      "find": "exact original text copied from the current narration",
      "replace": "minimal repaired replacement"
    }}
  ]
}}
""".strip()))


def _normalized_narration_signature(script: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """Canonical spoken-text signature used to reject no-op repair candidates."""
    sections = script.get("sections") or []
    return tuple(
        (
            str(item.get("id") or ""),
            " ".join(str(item.get("narration") or "").split()),
        )
        for item in sections
        if isinstance(item, Mapping)
    )


def _persist_repaired_short_action(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    repaired: Mapping[str, Any],
) -> bool:
    """Persist an audit-approved Short action change only after full validation."""
    if str(brief.get("format") or "") != "short":
        return False
    sections = repaired.get("sections") or []
    if not isinstance(sections, list) or len(sections) != 3:
        return False
    final = sections[-1]
    if not isinstance(final, Mapping):
        return False
    current_raw_action = " ".join(
        str(plan.get("s3_locked_action") or plan.get("practical_action_ar") or "").split()
    ).strip()
    # Legacy/isolated Short repair fixtures can predate the Planning-owned action
    # contract. There is nothing to persist in that case; do not turn an unrelated
    # tone repair into short_practical_action_missing.
    if not current_raw_action:
        return False
    repaired_raw_action = " ".join(
        str(final.get("s3_locked_action") or "").split()
    ).strip()
    if not repaired_raw_action:
        raise RuntimeError(
            "validated Short repair lost Planning-owned practical_action_ar"
        )
    repaired_action = validate_short_practical_action(repaired_raw_action)
    current_action = validate_short_practical_action(current_raw_action)
    if repaired_action == current_action:
        return False
    if not isinstance(plan, dict):
        raise RuntimeError("Short action repair requires mutable persisted plan")
    plan["practical_action_ar"] = repaired_action
    plan["s3_locked_action"] = repaired_action
    atomic_write_json(output_dir / "plan.json", dict(plan))
    return True


def _run_one_bounded_tone_repair(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: dict[str, Any],
    router: Any,
    blocked_report: Mapping[str, Any],
) -> dict[str, Any]:
    tone_issue_notes = _tone_repair_issue_notes(blocked_report, script)
    structural_issue_notes = _structural_repair_issue_notes(output_dir)
    template_issue_notes = _short_template_tone_repair_issue_notes(brief)
    issue_notes = "\n".join(
        item
        for item in (tone_issue_notes, structural_issue_notes, template_issue_notes)
        if item
    )
    atomic_write_json(
        output_dir / "tone-naturalness-audit-pre-repair.json",
        dict(blocked_report),
    )
    if not tone_issue_notes:
        raise RuntimeError(
            "Tone/Naturalness block has no bounded actionable tone flags"
        )

    identity = _read_json_object(output_dir / "narrative-identity.json")
    cta_plan = _read_json_object(output_dir / "cta-plan.json")
    target_ids = _repair_target_section_ids(script, issue_notes, cta_plan)
    if not target_ids:
        raise RuntimeError(
            "Tone/Naturalness repair has no deterministic target section"
        )
    required_semantic_ids = _required_semantic_repair_section_ids(script, issue_notes)
    narration_before = _normalized_narration_signature(script)
    repaired = router.route(
        stage="script_patch",
        prompt=_tone_repair_prompt(
            brief=brief,
            plan=plan,
            script=script,
            identity=identity,
            cta_plan=cta_plan,
            revision_note=issue_notes,
        ),
        max_tokens=2200 if str(brief.get("format") or "") in {"film", "podcast"} else 1200,
        validator=lambda value: _validate_and_apply_script_patches(
            value,
            plan=plan,
            original_script=script,
            identity=identity,
            cta_plan=cta_plan,
            revision_note=issue_notes,
            is_short_format=str(brief.get("format") or "") == "short",
            allow_short_locked_action_repair=_short_locked_action_repair_allowed(
                plan, issue_notes
            ),
            required_changed_section_ids=required_semantic_ids,
        ),
    )
    atomic_write_json(output_dir / "script-post-tone-repair.json", repaired)
    if _normalized_narration_signature(repaired) == narration_before:
        atomic_write_json(
            output_dir / "tone-repair.json",
            {
                "schema_version": 1,
                "source": "clean-v2-one-bounded-tone-repair",
                "attempts": 1,
                "issue_notes": issue_notes,
                "status": "failed_closed",
                "reason": "TONE_REPAIR_NO_EFFECT",
                "narration_changed": False,
            },
        )
        raise RuntimeError(
            "TONE_REPAIR_NO_EFFECT: bounded tone repair made no narration changes"
        )

    short_action_repaired = _persist_repaired_short_action(
        output_dir=output_dir,
        brief=brief,
        plan=plan,
        repaired=repaired,
    )
    script.clear()
    script.update(repaired)
    _assert_brand_signature_invariant(
        script["sections"],
        str(brief.get("format") or ""),
        str(identity.get("opener") or ""),
        str(identity.get("closer") or ""),
    )
    atomic_write_json(output_dir / "script.json", script)
    transcript = "\n\n".join(item["narration"] for item in script["sections"])
    (output_dir / "narration.txt").write_text(
        transcript + "\n",
        encoding="utf-8",
    )
    return {
        "schema_version": 1,
        "source": "clean-v2-one-bounded-tone-repair",
        "attempts": 1,
        "issue_notes": issue_notes,
        "narration_changed": True,
        "short_locked_action_repaired": short_action_repaired,
    }


def _factuality_repair_prompt(
    *,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
    identity: Mapping[str, Any],
    cta_plan: Mapping[str, Any],
    revision_note: str,
    allowed_patch_section_ids: tuple[str, ...] | None = None,
) -> str:
    plan_json = json.dumps(
        dict(plan), ensure_ascii=False, separators=(",", ":")
    )
    research_boundaries = _research_boundaries_context(brief)
    targeted_structural = _targeted_structural_repair_context(
        script,
        revision_note,
    )
    allow_short_locked_action_repair = (
        str(brief.get("format") or "") == "short"
        and _short_locked_action_repair_allowed(plan, revision_note)
    )
    patch_script = _script_for_patch_prompt(
        script,
        brief,
        include_locked_action=allow_short_locked_action_repair,
    )
    payload = json.dumps(
        {
            "brief": dict(brief),
            "current_script": patch_script,
            "narrative_identity": dict(identity),
            "cta_plan": dict(cta_plan),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    hook = _first_spoken_sentence(script)
    if allowed_patch_section_ids is None:
        allowed_patch_section_ids = _repair_target_section_ids(
            script, revision_note, cta_plan
        )
    gemini_spoken_repair_guidance = (
        "- Preserve the shared Gemini 3.8 spoken-Arabic writing contract in every changed phrase: keep intentional "
        "minimal diacritics and useful punctuation, avoid fully vocalizing prose, prefer pronunciation-safe "
        "spoken-MSA wording when two unvowelled readings are plausible, and keep the repaired sentence "
        "comfortable to say in one breath.\n" + GEMINI_SPOKEN_ARABIC_GUIDANCE
        if str(brief.get("format") or "") in {"short", "film", "podcast"}
        else ""
    )
    short_locked_action_rule = (
        "- AUDITED SHORT ACTION EXCEPTION: REVISION_NOTE explicitly identifies wording inside "
        "LOCKED_PLAN.practical_action_ar. You MAY patch that final-section action once. Keep one "
        "direct Arabic imperative, one practical action, <=18 words, same topic/meaning and evidence "
        "boundary. If the action itself is marked generic, replace the whole action when necessary."
        if allow_short_locked_action_repair
        else "- For Short s3, practical_action_ar remains fully locked: patch only s3_payoff and never touch the action."
    )
    return with_human_feel(with_channel_persona(f"""
You are making ONE bounded factuality repair to an already approved Arabic spoken script.
The production data below is authoritative. Do not redesign the episode and do not broaden scope.

LOCKED_PLAN:
{plan_json}

The approved brief and locked plan are authoritative.

{_editorial_shape_contract_context(brief, plan)}

PRODUCTION_CONTEXT:
{payload}

REVISION_NOTE:
{revision_note}

ALLOWED_PATCH_SECTION_IDS:
{json.dumps(list(allowed_patch_section_ids), ensure_ascii=False, separators=(",", ":"))}

{research_boundaries}

{targeted_structural}

{gemini_spoken_repair_guidance}

ONE_BOUNDED_FACTUALITY_REPAIR_CONTRACT:
- Fix EVERY concrete factuality, tone/naturalness, and structural problem listed in REVISION_NOTE,
  not just one of them. This is your only repair attempt: the full audit runs again on whatever you
  return, and any flag you leave unaddressed will still block the result exactly as if you had
  changed nothing. Use as many of your patches as the listed flags require, up to the maximum below.
- For each [factuality] issue, weaken, qualify, or remove only the offending wording so the claim
  does not exceed the evidence in the approved research pack.
- For each [tone] issue, repair only the flagged narration flow, naturalness, preachiness, or
  viewer-promise/retention defect; do not use it as permission for a broad rewrite.
- Do not invent a new study, source, expert, quotation, number, diagnosis, causal claim, or guarantee.
- Preserve every unaffected factual claim in meaning and strength; do not broaden unrelated claims.
- If REVISION_NOTE includes repeated_not_x_but_y, remove the repeated "ليس X بل Y" /
  "ليس ... بل ..." framing and use varied, natural Arabic sentence structures instead.
- Preserve the section count, ids, order, title, and each section's role.
{short_locked_action_rule}
- Preserve this first spoken hook sentence exactly: {hook}
- Preserve the runtime narrative-identity opener and closer exactly once each.
- If the current script contains the approved prayer sentence or channel-definition sentence,
  preserve each of those host-owned identity lines exactly once and do not patch them.
- Preserve the authored CTA spoken_text exactly once and in the same anchor section. Never add,
  paraphrase, move it to another section, or repeat it. You MAY reposition that exact CTA within
  its existing anchor section when needed to make the surrounding transition sound natural.
- These host-owned locks remain exact; spend repair effort only on the listed
  factuality/tone/structural defects, not on rewriting locked anchors.
- Make the minimum wording changes needed. No unrelated rewrite.
- DO NOT return a rewritten script. Return only exact local text replacements.
- Each patch.find MUST be copied verbatim from CURRENT_SCRIPT inside the named section.
- Keep patch.find as SHORT as possible: the smallest exact phrase that pinpoints the flagged
  problem, never a full sentence unless the whole sentence is the issue. A long copied span is
  far more likely to contain a transcription slip and be rejected outright.
- Each patch.replace MUST contain only the minimum local wording needed to fix that target.
- Maximum 6 patches. Do not patch an unflagged section.

Return exactly one JSON object in this shape:
{{
  "patches": [
    {{
      "section_id": "s4",
      "find": "exact original text copied from the current narration",
      "replace": "minimal repaired replacement"
    }}
  ]
}}
""".strip()))


def _run_one_bounded_factuality_repair(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: dict[str, Any],
    router: Any,
    blocked_report: Mapping[str, Any],
    tone_report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    factuality_issue_notes = _factuality_repair_issue_notes(blocked_report)
    factuality_location_notes = _factuality_location_issue_notes(blocked_report, script)
    tone_issue_notes = _tone_repair_issue_notes(tone_report or {}, script)
    structural_issue_notes = _structural_repair_issue_notes(output_dir)
    issue_notes = "\n".join(
        item
        for item in (
            factuality_issue_notes,
            factuality_location_notes,
            tone_issue_notes,
            structural_issue_notes,
        )
        if item
    )
    atomic_write_json(
        output_dir / "factuality-audit-pre-repair.json",
        dict(blocked_report),
    )
    if tone_report is not None:
        atomic_write_json(
            output_dir / "tone-naturalness-audit-pre-repair.json",
            dict(tone_report),
        )
    if not factuality_issue_notes:
        raise RuntimeError(
            "Factuality block has no bounded actionable factuality flags"
        )

    identity = _read_json_object(output_dir / "narrative-identity.json")
    cta_plan = _read_json_object(output_dir / "cta-plan.json")
    factuality_target_ids = _factuality_target_section_ids(blocked_report, script)
    supplemental_notes = "\n".join(item for item in (tone_issue_notes, structural_issue_notes) if item)
    supplemental_target_ids = _repair_target_section_ids(script, supplemental_notes, cta_plan) if supplemental_notes else ()
    ordered_ids = [str(item.get("id") or "") for item in (script.get("sections") or []) if isinstance(item, Mapping)]
    target_set = set(factuality_target_ids) | set(supplemental_target_ids)
    target_ids = tuple(section_id for section_id in ordered_ids if section_id in target_set)
    if not factuality_target_ids:
        raise RuntimeError(
            "Factuality repair has no structured target section"
        )
    repaired = router.route(
        stage="script_patch",
        prompt=_factuality_repair_prompt(
            brief=brief,
            plan=plan,
            script=script,
            identity=identity,
            cta_plan=cta_plan,
            revision_note=issue_notes,
            allowed_patch_section_ids=target_ids,
        ),
        max_tokens=2200 if str(brief.get("format") or "") in {"film", "podcast"} else 1200,
        validator=lambda value: _validate_and_apply_script_patches(
            value,
            plan=plan,
            original_script=script,
            identity=identity,
            cta_plan=cta_plan,
            revision_note=issue_notes,
            allowed_section_ids=target_ids,
            is_short_format=str(brief.get("format") or "") == "short",
            allow_short_locked_action_repair=_short_locked_action_repair_allowed(
                plan, issue_notes
            ),
        ),
    )
    short_action_repaired = _persist_repaired_short_action(
        output_dir=output_dir,
        brief=brief,
        plan=plan,
        repaired=repaired,
    )
    script.clear()
    script.update(repaired)
    atomic_write_json(output_dir / "script-post-factuality-repair.json", script)
    _assert_brand_signature_invariant(
        script["sections"],
        str(brief.get("format") or ""),
        str(identity.get("opener") or ""),
        str(identity.get("closer") or ""),
    )
    atomic_write_json(output_dir / "script.json", script)
    transcript = "\n\n".join(item["narration"] for item in script["sections"])
    (output_dir / "narration.txt").write_text(
        transcript + "\n",
        encoding="utf-8",
    )
    return {
        "schema_version": 1,
        "source": "clean-v2-one-bounded-factuality-repair",
        "attempts": 1,
        "issue_notes": issue_notes,
        "short_locked_action_repaired": short_action_repaired,
    }


def _run_text_audit_with_one_bounded_tone_repair(
    *,
    text_audit: Callable[..., dict[str, Any]],
    router: Any,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: dict[str, Any],
) -> dict[str, Any]:
    # Factuality, tone, and the one possible repair/reaudit share both the 429
    # circuit and one deadline. Neither fallback nor repair renews the timer.
    # Injected audit implementations remain Engine-independent, as the standalone
    # E2E contract requires. The production auditor always owns the Engine scope.
    circuit_scope = nullcontext()
    if text_audit is _run_text_audits:
        from isco_video_agent.text_audit_router import text_audit_circuit_scope

        circuit_scope = text_audit_circuit_scope()
    with (
        stage_deadline(TEXT_AUDIT_STAGE, TEXT_AUDIT_DEADLINE_SECONDS),
        circuit_scope as cooldown,
    ):
        if cooldown is not None:
            cooldown.update(getattr(router, "_rate_limited_for_run", ()))
        return _run_text_audit_repair_pass(
            text_audit=text_audit, router=router, output_dir=output_dir,
            brief=brief, plan=plan, script=script,
        )


_AUDIT_DECIDING_OUTCOMES = frozenset({"success", "pass", "content_blocked", "block"})
_AUDIT_UNAVAILABLE_OUTCOMES = frozenset({"rate_limited", "other", "unavailable", "failed", "quota"})


def _tone_block_is_single_provider(report: Mapping[str, Any]) -> bool:
    """True when exactly one provider produced the Tone verdict and every other
    audit provider was merely unavailable (quota / outage), never a second opinion.

    Used only after the bounded repair itself failed technically: a one-provider
    block with no repair path must not discard an otherwise contract-valid script.
    """
    attempts = report.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return False
    outcomes = [
        str(item.get("outcome") or "").strip().lower()
        for item in attempts
        if isinstance(item, Mapping)
    ]
    deciding = [o for o in outcomes if o in _AUDIT_DECIDING_OUTCOMES]
    unavailable = [o for o in outcomes if o in _AUDIT_UNAVAILABLE_OUTCOMES]
    return len(deciding) == 1 and len(deciding) + len(unavailable) == len(outcomes)



def _run_text_audit_repair_pass(
    *,
    text_audit: Callable[..., dict[str, Any]],
    router: Any,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: dict[str, Any],
) -> dict[str, Any]:
    try:
        return text_audit(
            output_dir=output_dir,
            brief=brief,
            plan=plan,
            script=script,
        )
    except CleanV2FactualityContentBlock as blocked:
        try:
            repair_report = _run_one_bounded_factuality_repair(
                output_dir=output_dir,
                brief=brief,
                plan=plan,
                script=script,
                router=router,
                blocked_report=blocked.report,
                tone_report=blocked.tone_report,
            )
        except Exception as exc:
            unavailable = CleanV2ContentRepairUnavailable(
                "factuality", "repair", exc
            )
            atomic_write_json(
                output_dir / "factuality-repair.json",
                {
                    "schema_version": 1,
                    "source": "clean-v2-one-bounded-factuality-repair",
                    "status": "repair_path_unavailable",
                    "content_block_confirmed": True,
                    "repair_failure_classification": (
                        unavailable.repair_failure_classification
                    ),
                    "repair_error_type": unavailable.repair_error_type,
                },
            )
            raise unavailable from exc
        atomic_write_json(
            output_dir / "factuality-repair.json",
            {**repair_report, "status": "repair_applied_reauditing"},
        )
        try:
            # One repair total: re-run the complete Text Audit plus Structural flags.
            # Any surviving factuality/Tone/Structural block fails closed; no second repair.
            post_text_audit = text_audit(
                output_dir=output_dir,
                brief=brief,
                plan=plan,
                script=script,
            )
            post_structural = _run_structural_ai_flags(
                output_dir=output_dir,
                brief=brief,
                script=script,
            )
            structural_flags = list(post_structural.get("flags") or [])
            if structural_flags:
                raise RuntimeError(
                    "Structural AI flags blocked repaired script: "
                    + "; ".join(str(item) for item in structural_flags)
                )
        except Exception as exc:
            atomic_write_json(
                output_dir / "factuality-repair.json",
                {
                    **repair_report,
                    "status": "failed_closed",
                    "post_repair_error_type": type(exc).__name__,
                },
            )
            if "exhausted bounded provider route" in str(exc):
                raise CleanV2ContentRepairUnavailable(
                    "factuality", "reaudit", exc
                ) from exc
            raise

        final_report = {
            **post_text_audit,
            "factuality_repair_attempted": True,
            "factuality_repair_attempts": 1,
            "factuality_repair_status": "repaired",
            "post_repair_structural_ai_status": "pass",
        }
        atomic_write_json(
            output_dir / "factuality-repair.json",
            {**repair_report, "status": "repaired"},
        )
        return final_report
    except CleanV2ToneContentBlock as blocked:
        script_before_repair = copy.deepcopy(script)
        try:
            repair_report = _run_one_bounded_tone_repair(
                output_dir=output_dir,
                brief=brief,
                plan=plan,
                script=script,
                router=router,
                blocked_report=blocked.report,
            )
        except Exception as exc:
            unavailable = CleanV2ContentRepairUnavailable("tone", "repair", exc)
            if _tone_block_is_single_provider(blocked.report):
                # Fail-open (owner decision, 2026-10-09): the only Tone verdict came
                # from ONE provider (all others quota/outage) and the repair path is
                # technically unavailable. The script already passed every
                # deterministic contract and the Factuality audit, so production
                # continues; the waiver is recorded and visible in the manifest.
                atomic_write_json(
                    output_dir / "tone-repair.json",
                    {
                        "schema_version": 1,
                        "source": "clean-v2-one-bounded-tone-repair",
                        "status": "waived_single_provider_audit",
                        "content_block_confirmed": True,
                        "repair_failure_classification": (
                            unavailable.repair_failure_classification
                        ),
                        "repair_error_type": unavailable.repair_error_type,
                        "deciding_provider": str(blocked.report.get("provider") or ""),
                    },
                )
                print(
                    "clean-v2 stage=text_audit tone_block=waived_single_provider_audit",
                    flush=True,
                )
                return {
                    "schema_version": 1,
                    "source": "clean-v2-composite-text-audit",
                    "status": "pass",
                    "factuality_status": "pass",
                    "tone_naturalness_status": "waived_single_provider_audit",
                    "tone_waiver_provider": str(blocked.report.get("provider") or ""),
                }
            atomic_write_json(
                output_dir / "tone-repair.json",
                {
                    "schema_version": 1,
                    "source": "clean-v2-one-bounded-tone-repair",
                    "status": "repair_path_unavailable",
                    "content_block_confirmed": True,
                    "repair_failure_classification": (
                        unavailable.repair_failure_classification
                    ),
                    "repair_error_type": unavailable.repair_error_type,
                },
            )
            raise unavailable from exc
        atomic_write_json(
            output_dir / "tone-repair.json",
            {**repair_report, "status": "repair_applied_reauditing"},
        )
        try:
            # Run 90: verify Tone first with the same provider that authored the
            # pre-repair verdict, then re-run factuality. The old composite order
            # (factuality -> Tone) let a factuality 429 open the shared provider
            # circuit before Tone re-audit, silently switching the semantic judge
            # after the single repair. Both audits remain mandatory and fail closed;
            # only repair-verification ordering/provider preference changes.
            if text_audit is _run_text_audits:
                preferred_tone_provider = str(
                    blocked.report.get("provider") or ""
                ).strip()
                post_tone = _run_legacy_tone_naturalness_audit(
                    output_dir=output_dir,
                    brief=brief,
                    plan=plan,
                    script=script,
                    preferred_provider=preferred_tone_provider,
                    repair_verification_context=_tone_reaudit_context(
                        blocked.report, script_before_repair, script
                    ),
                )
                post_factuality = _run_legacy_factuality_audit(
                    output_dir=output_dir,
                    brief=brief,
                    plan=plan,
                    script=script,
                )
                post_text_audit = {
                    "schema_version": 1,
                    "source": "clean-v2-composite-text-audit",
                    "status": "pass",
                    "factuality_status": post_factuality.get("status"),
                    "tone_naturalness_status": post_tone.get("status"),
                    "tone_reaudit_preferred_provider": preferred_tone_provider,
                }
            else:
                # Preserve injectable/focused test callers that supply their own
                # composite audit function.
                post_text_audit = text_audit(
                    output_dir=output_dir,
                    brief=brief,
                    plan=plan,
                    script=script,
                )
            post_structural = _run_structural_ai_flags(
                output_dir=output_dir,
                brief=brief,
                script=script,
            )
            structural_flags = list(post_structural.get("flags") or [])
            if structural_flags:
                raise RuntimeError(
                    "Structural AI flags blocked repaired script: "
                    + "; ".join(str(item) for item in structural_flags)
                )
        except Exception as exc:
            atomic_write_json(
                output_dir / "tone-repair.json",
                {
                    **repair_report,
                    "status": "failed_closed",
                    "post_repair_error_type": type(exc).__name__,
                },
            )
            if "exhausted bounded provider route" in str(exc):
                raise CleanV2ContentRepairUnavailable(
                    "tone", "reaudit", exc
                ) from exc
            raise

        final_report = {
            **post_text_audit,
            "tone_repair_attempted": True,
            "tone_repair_attempts": 1,
            "tone_repair_status": "repaired",
            "post_repair_structural_ai_status": "pass",
        }
        atomic_write_json(
            output_dir / "tone-repair.json",
            {**repair_report, "status": "repaired"},
        )
        return final_report


def _run_text_audits(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
) -> dict[str, Any]:
    # Run both semantic audits before spending the one repair. Infrastructure
    # failures still stop immediately; only a validated factuality content BLOCK
    # is held long enough to collect Tone/Naturalness flags from the same draft.
    factuality_block: CleanV2FactualityContentBlock | None = None
    print("clean-v2 stage=text_audit audit=factuality status=running", flush=True)
    try:
        factuality = _run_legacy_factuality_audit(
            output_dir=output_dir,
            brief=brief,
            plan=plan,
            script=script,
        )
    except CleanV2FactualityContentBlock as blocked:
        factuality_block = blocked
        factuality = blocked.report

    tone_block: CleanV2ToneContentBlock | None = None
    print("clean-v2 stage=text_audit audit=tone_naturalness status=running", flush=True)
    try:
        tone_naturalness = _run_legacy_tone_naturalness_audit(
            output_dir=output_dir,
            brief=brief,
            plan=plan,
            script=script,
        )
    except CleanV2ToneContentBlock as blocked:
        tone_block = blocked
        tone_naturalness = blocked.report
    except Exception as exc:
        from clean_v2.simple_mode import (
            is_known_infra_failure,
            is_simple_mode,
            unavailable_tone_report,
        )

        # Simple Mode only: the tone audit is optional, so a classified provider
        # outage (429/503/timeout) is recorded as "unavailable", never as passed.
        # Unknown exceptions keep propagating.
        if not (is_simple_mode() and is_known_infra_failure(exc)):
            raise
        tone_naturalness = unavailable_tone_report(exc)
        atomic_write_json(output_dir / "tone-naturalness-audit.json", tone_naturalness)

    from clean_v2.simple_mode import (
        advisory_tone_report,
        is_simple_mode,
        tone_block_is_objective,
    )

    if (
        is_simple_mode()
        and tone_block is not None
        and not tone_block_is_objective(tone_block.report)
    ):
        # Simple Mode: a subjective tone verdict is evidence, not a stop. Factuality
        # and objective (religious-quote / dignity) problems still block.
        tone_naturalness = advisory_tone_report(tone_block.report)
        atomic_write_json(output_dir / "tone-naturalness-audit.json", tone_naturalness)
        tone_block = None

    if factuality_block is not None:
        factuality_block.tone_report = (
            dict(tone_block.report) if tone_block is not None else None
        )
        raise factuality_block
    if tone_block is not None:
        raise tone_block

    return {
        "schema_version": 1,
        "source": "clean-v2-composite-text-audit",
        "status": "pass",
        "factuality_status": factuality.get("status"),
        "tone_naturalness_status": tone_naturalness.get("status"),
    }


def _run_audio_loudness_mastering(
    *,
    output_dir: Path,
    narration_path: Path,
) -> dict[str, Any]:
    from clean_v2.audio_mastering import master_narration_loudness

    voice_provider = ""
    manifest_path = output_dir / "run-manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
        if isinstance(manifest, Mapping):
            voice_provider = str(manifest.get("voice_provider") or "").strip()

    mastered_path = output_dir / "narration-mastered.wav"
    result = master_narration_loudness(
        narration_path,
        mastered_path,
        voice_provider=voice_provider,
    )
    report = {
        "schema_version": 1,
        "source": "clean-v2-audio-loudness-mastering",
        "narration_file": mastered_path.name,
        **result,
    }
    atomic_write_json(output_dir / "audio-mastering.json", report)
    return report


def _run_legacy_cinematic_layer(
    *,
    output_dir: Path,
    final_path: Path,
    narration_path: Path,
    plan: dict[str, Any],
    script: dict[str, Any],
    rights: list[dict[str, Any]],
    fmt: str,
) -> dict[str, Any]:
    # Deliberately reuse the old tested Security V1 + Cinematic V2 owners.
    from clean_v2.legacy_cinematic import apply_post_render_layer

    report = apply_post_render_layer(
        output_dir=output_dir,
        final_path=final_path,
        narration_path=narration_path,
        plan=plan,
        script=script,
        rights=rights,
        fmt=fmt,
    )
    from clean_v2.contextual_cta import apply_contextual_cta_overlay

    cta_report = apply_contextual_cta_overlay(
        output_dir=output_dir,
        final_path=final_path,
        narration_path=narration_path,
        script=script,
    )

    short_timed_text_report: dict[str, Any] | None = None
    short_audio_polish_report: dict[str, Any] | None = None
    podcast_key_text_report: dict[str, Any] | None = None
    podcast_captions_summary: dict[str, Any] | None = None
    film_key_text_report: dict[str, Any] | None = None
    if fmt == "short":
        from clean_v2.short_timed_text import apply_short_timed_text

        short_timed_text_report = apply_short_timed_text(
            output_dir=output_dir,
            final_path=final_path,
            narration_path=narration_path,
            script=script,
        )
        atomic_write_json(
            output_dir / "short-timed-text.json",
            short_timed_text_report,
        )

    if fmt in {"podcast", "film"}:
        from clean_v2.podcast_key_text import (
            PodcastKeyTextError,
            apply_film_key_text,
            apply_podcast_key_text,
        )

        try:
            if fmt == "podcast":
                from clean_v2.podcast_captions import (
                    PodcastCaptionError,
                    apply_podcast_captions,
                )

                try:
                    captions_report = apply_podcast_captions(
                        output_dir=output_dir, final_path=final_path
                    )
                except Exception as exc:  # captions are a local add-on: never block the finished video
                    reason = str(exc) if isinstance(exc, PodcastCaptionError) else (
                        f"podcast_captions_unexpected_error:{type(exc).__name__}:{str(exc)[:160]}"
                    )
                    captions_report = {
                        "status": "skipped",
                        "mode": "fail_soft",
                        "reason": reason,
                        "provider_calls_added": 0,
                    }
                atomic_write_json(output_dir / "podcast-captions.json", captions_report)
                podcast_captions_summary = {
                    "status": captions_report.get("status"),
                    "reason": captions_report.get("reason"),
                    "font_actually_used": captions_report.get("font_actually_used"),
                }
                if captions_report.get("status") != "pass":
                    print(
                        "::warning title=podcast-captions-fallback::"
                        "Full Podcast captions were NOT burned; fell back to sparse key text. "
                        f"reason={captions_report.get('reason')}",
                        flush=True,
                    )
                if captions_report.get("status") == "pass":
                    # Full dialogue captions own the lower third; the sparse key text
                    # would only compete with them.
                    podcast_key_text_report = {
                        "status": "skipped_full_captions_burned",
                        "format": "podcast",
                        "event_count": 0,
                        "provider_calls_added": 0,
                    }
                else:
                    podcast_key_text_report = apply_podcast_key_text(
                        output_dir=output_dir,
                        final_path=final_path,
                        script=script,
                    )
                sparse_report = podcast_key_text_report
            else:
                # Film has its own quiet, continuous spoken captions. Podcast
                # keeps its separate speaker dialogue cards unchanged.
                from clean_v2.film_captions import FilmCaptionError, apply_film_captions

                try:
                    film_captions_report = apply_film_captions(
                        output_dir=output_dir, final_path=final_path
                    )
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, FilmCaptionError) else (
                        f"film_captions_unexpected_error:{type(exc).__name__}"
                    )
                    film_captions_report = {
                        "status": "skipped", "mode": "fail_soft", "reason": reason,
                        "format": "film", "burned_into_final_video": False,
                        "provider_calls_added": 0,
                    }
                atomic_write_json(output_dir / "film-captions.json", film_captions_report)
                if film_captions_report.get("status") != "pass":
                    print("::warning title=film-captions-unavailable::"
                          "Full cinematic Film captions were NOT burned: "
                          + str(film_captions_report.get("reason")), flush=True)
                    film_key_text_report = apply_film_key_text(
                        output_dir=output_dir, final_path=final_path, script=script
                    )
                else:
                    film_key_text_report = {
                        "status": "skipped_full_film_captions_burned",
                        "format": "film", "event_count": 0,
                        "provider_calls_added": 0,
                    }
                sparse_report = film_key_text_report
        except PodcastKeyTextError as exc:
            # Decorative local enhancement only: keep the finished video if this
            # local FFmpeg/libass pass fails.
            sparse_report = {
                "status": "skipped",
                "mode": "fail_soft",
                "format": fmt,
                "reason": str(exc),
                "provider_calls_added": 0,
            }
            if fmt == "podcast":
                podcast_key_text_report = sparse_report
            else:
                film_key_text_report = sparse_report
        atomic_write_json(
            output_dir / f"{fmt}-key-text.json",
            sparse_report,
        )

    topic_audio_polish_report: dict[str, Any] | None = None
    if fmt in IDENTITY_TIMELINE_FORMATS:
        from clean_v2.short_audio_polish import apply_topic_audio_polish

        topic_audio_polish_report = apply_topic_audio_polish(
            output_dir=output_dir,
            final_path=final_path,
            narration_path=narration_path,
            script=script,
            fmt=fmt,
        )
        atomic_write_json(
            output_dir / "topic-audio-polish.json",
            topic_audio_polish_report,
        )
        if fmt == "short":
            short_audio_polish_report = topic_audio_polish_report
            atomic_write_json(
                output_dir / "short-audio-polish.json",
                short_audio_polish_report,
            )

    # Final CTA surface is local and deterministic: only the user-approved icon
    # PNGs / original subscribe+bell clip / original click sound are allowed.
    # It runs after the shared topic-only music bed so click SFX remains audible.
    from clean_v2.visual_cta import apply_visual_cta_assets

    from .ready_production import document
    _visual_doc = document(output_dir)
    _is_monoclip = (
        fmt == "short"
        and _visual_doc.get("visual_style") in {"bw_cinematic", "color_cinematic"}
    )
    if _is_monoclip:
        visual_cta_report = {"status": "skipped_cinematic_monoclip_no_outro", "provider_calls_added": 0}
    elif _visual_doc.get("template") == "ala_mahl":
        visual_cta_report = {"status": "skipped_ala_mahl", "provider_calls_added": 0}
    else:
        visual_cta_report = apply_visual_cta_assets(
            output_dir=output_dir,
            final_path=final_path,
            narration_path=narration_path,
            script=script,
            fmt=fmt,
        )

    return {
        **report,
        "contextual_cta": {
            "mode": cta_report.get("mode"),
            "render_status": cta_report.get("render_status"),
            "provider_calls_added": cta_report.get("provider_calls_added"),
        },
        "visual_cta": visual_cta_report,
        "short_timed_text": short_timed_text_report,
        "short_audio_polish": short_audio_polish_report,
        "topic_audio_polish": topic_audio_polish_report,
        "podcast_captions": podcast_captions_summary,
        "podcast_key_text": podcast_key_text_report,
        "film_key_text": film_key_text_report,
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"invalid Clean V2 resume artifact: {path.name}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"invalid Clean V2 resume artifact: {path.name}")
    return value


def _resume_identity(
    *,
    approved_brief_sha256: str,
    engine_sha: str,
    runner_sha: str | None,
    max_visuals: int,
) -> dict[str, Any]:
    return {
        "approved_brief_sha256": str(approved_brief_sha256),
        "engine_sha": str(engine_sha),
        "runner_sha": runner_sha or None,
        "max_visuals": int(max_visuals),
    }


def _safe_resume_relative_path(raw: str) -> Path:
    relative = Path(str(raw))
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise RuntimeError("unsafe Clean V2 resume artifact path")
    return relative


def _write_text_audit_checkpoint(
    output_dir: Path,
    text_audit_report: Mapping[str, Any],
) -> dict[str, Any]:
    if str(text_audit_report.get("status") or "") != "pass":
        raise RuntimeError("Clean V2 cannot checkpoint a non-passing text audit")
    script_path = output_dir / "script.json"
    narration_path = output_dir / "narration.txt"
    if not script_path.is_file() or not narration_path.is_file():
        raise RuntimeError("Clean V2 text-audit checkpoint is missing script artifacts")
    payload = {
        "schema_version": 1,
        "status": "pass",
        "script_sha256": _sha256_file(script_path),
        "narration_sha256": _sha256_file(narration_path),
        "audit_result": dict(text_audit_report),
    }
    atomic_write_json(output_dir / TEXT_AUDIT_CHECKPOINT_FILE, payload)
    return payload


def _restore_text_audit_checkpoint(
    resume_root: Path,
    checkpoint: Mapping[str, Any],
    output_dir: Path,
) -> dict[str, Any]:
    artifacts = checkpoint.get("artifacts") or {}
    if not isinstance(artifacts, dict):
        raise RuntimeError("Clean V2 resume artifact manifest is invalid")
    allowed = {TEXT_AUDIT_CHECKPOINT_FILE, *_TEXT_AUDIT_OPTIONAL_ARTIFACTS}
    for raw_relative in sorted(artifacts):
        relative = str(raw_relative)
        if relative in allowed:
            _copy_resume_artifact(resume_root, output_dir, relative)
    marker = _read_json_object(output_dir / TEXT_AUDIT_CHECKPOINT_FILE)
    if (
        marker.get("status") != "pass"
        or marker.get("script_sha256") != _sha256_file(output_dir / "script.json")
        or marker.get("narration_sha256") != _sha256_file(output_dir / "narration.txt")
    ):
        raise RuntimeError("Clean V2 resumed text audit does not match the script")
    report = marker.get("audit_result")
    if not isinstance(report, dict) or report.get("status") != "pass":
        raise RuntimeError("Clean V2 resumed text audit result is invalid")
    return dict(report)


def _checkpoint_artifact_paths(output_dir: Path, completed_stage: str) -> list[Path]:
    rank = _RESUME_STAGE_INDEX[completed_stage]
    paths = [Path("brief.json"), Path("plan.json")]
    if (output_dir / "production.json").is_file():
        paths.append(Path("production.json"))
    if rank == _RESUME_STAGE_INDEX["planning"]:
        paths.append(Path("visual-story.json"))
    elif rank == _RESUME_STAGE_INDEX["script"]:
        paths.extend(
            [
                Path("visual-story-source.json"),
                Path("script-source.json"),
                Path("narration-source.txt"),
                Path("narrative-identity.json"),
            ]
        )
    if rank >= _RESUME_STAGE_INDEX[TEXT_AUDIT_STAGE]:
        paths.extend(
            [
                Path("visual-story.json"),
                Path("script.json"),
                Path("narration.txt"),
                Path("narrative-identity.json"),
                Path("cta-plan.json"),
                Path(TEXT_AUDIT_CHECKPOINT_FILE),
            ]
        )
        for name in _TEXT_AUDIT_OPTIONAL_ARTIFACTS:
            candidate = output_dir / name
            if candidate.is_file() and candidate.stat().st_size > 0:
                paths.append(Path(name))
    if rank >= _RESUME_STAGE_INDEX["voice"]:
        paths.extend([Path("narration.wav"), Path("voice-sections.json")])
        audio_root = output_dir / "audio"
        if not audio_root.is_dir():
            raise RuntimeError("Clean V2 resume voice audio directory is missing")
        for audio_path in sorted(audio_root.rglob("*.wav")):
            paths.append(audio_path.relative_to(output_dir))
    if rank >= _RESUME_STAGE_INDEX["visuals"]:
        rights_path = output_dir / "rights-manifest.json"
        rights = _read_json_object(rights_path)
        assets = rights.get("assets")
        if not isinstance(assets, list) or not assets:
            raise RuntimeError("Clean V2 resume rights manifest has no assets")
        paths.append(Path("rights-manifest.json"))
        for item in assets:
            if not isinstance(item, dict):
                raise RuntimeError("Clean V2 resume rights manifest is invalid")
            local_file = str(item.get("local_file") or "").strip()
            relative = _safe_resume_relative_path(f"visuals/{local_file}")
            paths.append(relative)
    return paths

_CHECKPOINT_MUTABLE_FILES = ("cta-plan.json", "rights-manifest.json")


def _snapshot_checkpoint_mutable_files(output_dir: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for name in _CHECKPOINT_MUTABLE_FILES:
        path = output_dir / name
        try:
            if path.is_file():
                snapshot[name] = path.read_bytes()
        except OSError:
            continue
    return snapshot


def _restore_checkpoint_mutable_files(output_dir: Path, snapshot: Mapping[str, bytes]) -> None:
    for name, data in snapshot.items():
        path = output_dir / name
        try:
            if not path.is_file() or path.read_bytes() != data:
                path.write_bytes(data)
        except OSError:
            continue


def _write_resume_checkpoint(
    output_dir: Path,
    *,
    completed_stage: str,
    approved_brief_sha256: str,
    engine_sha: str,
    runner_sha: str | None,
    max_visuals: int,
    voice_provider: str | None = None,
    voice_fallback_used: bool | None = None,
) -> None:
    if completed_stage not in RESUMABLE_STAGES:
        raise RuntimeError(f"non-resumable Clean V2 checkpoint stage: {completed_stage}")
    if completed_stage == "script":
        # Compatibility for deterministic tests/older callers that already
        # materialized the accepted Writer bytes under their legacy names.
        # Real production writes these immutable source files before Visual Binding.
        for source_name, legacy_name in (
            ("visual-story-source.json", "visual-story.json"),
            ("script-source.json", "script.json"),
            ("narration-source.txt", "narration.txt"),
        ):
            source_path = output_dir / source_name
            legacy_path = output_dir / legacy_name
            if not source_path.is_file() and legacy_path.is_file():
                shutil.copy2(legacy_path, source_path)
    artifacts: dict[str, str] = {}
    for relative in _checkpoint_artifact_paths(output_dir, completed_stage):
        path = output_dir / relative
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError(f"missing Clean V2 checkpoint artifact: {relative.as_posix()}")
        artifacts[relative.as_posix()] = _sha256_file(path)
    payload: dict[str, Any] = {
        "schema_version": RESUME_CONTRACT_VERSION,
        "pipeline": "clean-v2-minimal-e2e",
        "identity": _resume_identity(
            approved_brief_sha256=approved_brief_sha256,
            engine_sha=engine_sha,
            runner_sha=runner_sha,
            max_visuals=max_visuals,
        ),
        "completed_stage": completed_stage,
        "artifacts": artifacts,
    }
    if _RESUME_STAGE_INDEX[completed_stage] >= _RESUME_STAGE_INDEX["voice"]:
        if voice_provider not in _GEMINI38_ALLOWED_VOICE_PROVIDERS:
            raise RuntimeError("Clean V2 checkpoint voice provider is not Gemini 3.8")
        if not isinstance(voice_fallback_used, bool):
            raise RuntimeError("Clean V2 checkpoint voice fallback state is invalid")
        payload["voice_provider"] = voice_provider
        payload["voice_fallback_used"] = voice_fallback_used
    atomic_write_json(output_dir / "resume-checkpoint.json", payload)


def _load_resume_checkpoint(
    resume_from: Path | None,
    *,
    approved_brief_sha256: str,
    engine_sha: str,
    runner_sha: str | None,
    max_visuals: int,
    allow_runner_drift: bool = False,
    force_from_voice: bool = False,
) -> tuple[Path, dict[str, Any]] | None:
    if resume_from is None:
        return None
    root = Path(resume_from)
    checkpoint_path = root / "resume-checkpoint.json"
    if not checkpoint_path.is_file():
        return None
    try:
        checkpoint = _read_json_object(checkpoint_path)
        if checkpoint.get("schema_version") != RESUME_CONTRACT_VERSION:
            return None
        if checkpoint.get("pipeline") != "clean-v2-minimal-e2e":
            return None
        expected_identity = _resume_identity(
            approved_brief_sha256=approved_brief_sha256,
            engine_sha=engine_sha,
            runner_sha=runner_sha,
            max_visuals=max_visuals,
        )
        completed_stage = str(checkpoint.get("completed_stage") or "")
        runner_drift = False
        if checkpoint.get("identity") != expected_identity:
            # Voice bank: a Runner-only difference does not invalidate an already
            # audited script and its paid voice. Everything else (brief, Engine pin,
            # visual budget) must still match exactly.
            saved_identity = checkpoint.get("identity")
            if not (
                (allow_runner_drift or force_from_voice)
                and isinstance(saved_identity, dict)
                and {**saved_identity, "runner_sha": None}
                == {**expected_identity, "runner_sha": None}
                and completed_stage in _RESUME_STAGE_INDEX
                and _RESUME_STAGE_INDEX[completed_stage]
                >= _RESUME_STAGE_INDEX[TEXT_AUDIT_STAGE]
            ):
                return None
            runner_drift = True
        if completed_stage not in RESUMABLE_STAGES:
            return None
        artifacts = checkpoint.get("artifacts")
        if not isinstance(artifacts, dict) or not artifacts:
            return None
        if runner_drift or force_from_voice:
            # Keep script + audit + voice; drop visuals so every stage after voice is
            # re-run on the current Runner code.
            checkpoint = dict(checkpoint)
            checkpoint["runner_sha_drift"] = bool(runner_drift)
            checkpoint["forced_from_voice"] = bool(force_from_voice)
            checkpoint["saved_completed_stage"] = completed_stage
            if _RESUME_STAGE_INDEX[completed_stage] > _RESUME_STAGE_INDEX["voice"]:
                completed_stage = "voice"
                checkpoint["completed_stage"] = completed_stage
            artifacts = {
                key: value
                for key, value in artifacts.items()
                if str(key) != "rights-manifest.json"
                and not str(key).startswith("visuals/")
            }
            checkpoint["artifacts"] = artifacts
        for raw_relative, expected_hash in artifacts.items():
            relative = _safe_resume_relative_path(str(raw_relative))
            path = root / relative
            if (
                not path.is_file()
                or path.stat().st_size <= 0
                or _sha256_file(path) != str(expected_hash)
            ):
                return None
        if _RESUME_STAGE_INDEX[completed_stage] >= _RESUME_STAGE_INDEX[TEXT_AUDIT_STAGE]:
            marker_name = TEXT_AUDIT_CHECKPOINT_FILE
            marker = _read_json_object(root / marker_name)
            if (
                marker.get("schema_version") != 1
                or marker.get("status") != "pass"
                or marker.get("script_sha256") != artifacts.get("script.json")
                or marker.get("narration_sha256") != artifacts.get("narration.txt")
                or not isinstance(marker.get("audit_result"), dict)
                or marker["audit_result"].get("status") != "pass"
            ):
                return None
        return root, checkpoint
    except (OSError, RuntimeError, ValueError):
        return None


def _resume_includes(checkpoint: dict[str, Any], stage: str) -> bool:
    completed_stage = str(checkpoint.get("completed_stage") or "")
    return (
        stage in _RESUME_STAGE_INDEX
        and completed_stage in _RESUME_STAGE_INDEX
        and _RESUME_STAGE_INDEX[stage] <= _RESUME_STAGE_INDEX[completed_stage]
    )


def _copy_resume_artifact(source_root: Path, output_dir: Path, relative: str) -> Path:
    rel = _safe_resume_relative_path(relative)
    source = source_root / rel
    destination = output_dir / rel
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination


def _bound_short_visual_story(story: Mapping[str, Any], max_beats: int = 7) -> dict[str, Any]:
    """Lock the Short house cut: three hook shots + two body + two payoff-path shots.

    Planning authors all seven meanings in the same response. This adds no model
    stage and prevents one body image from lingering across most of a Short.
    """
    result = copy.deepcopy(dict(story))
    beats = [item for item in (result.get("beats") or []) if isinstance(item, Mapping)]
    if int(max_beats) < 7:
        raise ValueError("short visual story requires max_visuals >= 7")

    by_section: dict[str, list[Mapping[str, Any]]] = {"s1": [], "s2": [], "s3": []}
    for beat in beats:
        section_id = str(beat.get("section_id") or "").strip()
        if section_id in by_section:
            by_section[section_id].append(beat)

    if len(by_section["s1"]) < 3 or len(by_section["s2"]) < 2 or len(by_section["s3"]) < 2:
        raise ValueError(
            "short visual story requires three authored s1 hook beats, two s2 beats, and two s3 beats"
        )

    selected = [
        *[copy.deepcopy(item) for item in by_section["s1"][:3]],
        *[copy.deepcopy(item) for item in by_section["s2"][:2]],
        *[copy.deepcopy(item) for item in by_section["s3"][-2:]],
    ]
    hook_keys = {
        " ".join(
            re.findall(
                r"[a-z0-9]+",
                str(item.get("stock_query_en") or item.get("shot_intent") or "").casefold(),
            )
        )
        for item in selected[:3]
    }
    if "" in hook_keys or len(hook_keys) != 3:
        raise ValueError("short hook requires three distinct semantic visual queries")

    for index, beat in enumerate(selected):
        if index < 3:
            beat["role"] = "hook"
            beat["hold_reason"] = "hook_progression"
        elif index == len(selected) - 1:
            beat["role"] = "payoff"
            beat["hold_reason"] = "payoff_landing"
        else:
            beat["role"] = "body"
    result["beats"] = selected
    return result


def _bound_ai_still_preferences(
    story: Mapping[str, Any],
    *,
    fmt: str,
) -> dict[str, Any]:
    """Keep free AI stills sparse; excess beats fall back to stock motion locally."""
    result = copy.deepcopy(dict(story))
    beats = [item for item in (result.get("beats") or []) if isinstance(item, dict)]
    max_ai = 2 if fmt in {"short", "film", "podcast"} else 1
    ai_indexes = [
        index
        for index, beat in enumerate(beats)
        if str(beat.get("source_preference") or "") == "ai_still"
    ]
    if len(ai_indexes) <= max_ai:
        return result

    priority = [
        index for index in ai_indexes
        if str(beats[index].get("role") or "") in {"hook", "payoff"}
    ]
    priority.extend(index for index in ai_indexes if index not in priority)
    keep = set(priority[:max_ai])
    for index in ai_indexes:
        if index not in keep:
            beats[index]["source_preference"] = "stock_motion"
    result["beats"] = beats
    return result


def _lock_longform_narrative_format(
    value: Any,
    brief: Mapping[str, Any],
) -> Any:
    """Replace provider-owned longform label drift with the deterministic host choice.

    The model does not own narrative_format for Film or Podcast: Film is selected
    from approved input and recent history, while Podcast is the fixed dialogue_qa
    house style. Locking that one metadata field before generic plan validation
    prevents an otherwise-good plan from being discarded for a typo or stale label.
    Content, section count, CTA, visual queries, and visual story remain fully
    validated and unchanged.
    """
    fmt = str(brief.get("format") or "")
    if fmt not in {"film", "podcast"} or not isinstance(value, Mapping):
        return value
    candidate = dict(value)
    candidate["narrative_format"] = str(
        _select_longform_narrative_profile(brief)["narrative_format"]
    )
    return candidate


def _validate_plan_for_brief(
    value: Any,
    brief: Mapping[str, Any],
    *,
    enforce_visual_identity: bool = False,
) -> dict[str, Any]:
    # Planning owns one unified visual story for short, film, and podcast formats.
    # Timeline First owns time; visual beats own scene changes.
    fmt = str(brief.get("format") or "")
    plan = validate_plan(_lock_longform_narrative_format(value, brief), brief)
    if fmt in {"film", "podcast"}:
        # The profile is selected from approved input before provider output. Keep
        # the plan metadata aligned locally instead of spending another repair call
        # if a model returns a different supported label.
        plan["narrative_format"] = str(
            _select_longform_narrative_profile(brief)["narrative_format"]
        )
    # Local production contract: every fresh Short/Film/Podcast plan must fail
    # closed on adjacent/repeated visual families before any media retrieval.
    plan["_visual_diversity_contract"] = "v2_fail_closed"
    if fmt == "short":
        plan["_short_visual_diversity_contract"] = "v1_max2"
    plan["_visual_no_face_semantic_contract"] = "v1"
    # Shared quality floor: after the opening section, generic productivity
    # props cannot become the visual default unless their visible action itself
    # proves the idea. Persist the contract so resume uses the same rule.
    if fmt in {"short", "film", "podcast"}:
        plan["_visual_semantic_strength_contract"] = "v1_post_hook"
    if enforce_visual_identity:
        plan["_visual_identity_contract"] = "navy_gold_v1"
    if fmt == "short":
        plan["short_template"] = str(select_short_template(brief)["template"])
        # Strict Planning schemas require this for current providers. The local
        # fallback is only backward compatibility for old checkpoints/tests or a
        # non-schema provider omission; it still creates one host-owned action and
        # prevents Script from inventing multiple commands.
        fresh_practical_action = str(plan.get("practical_action_ar") or "").strip()
        practical_action = fresh_practical_action or "اختر خطوة واحدة واضحة تستطيع تنفيذها الآن."
        try:
            normalized_practical_action = normalize_short_practical_action(practical_action)
            validated_practical_action = validate_short_practical_action(
                normalized_practical_action
            )
            if fresh_practical_action:
                action_context = " ".join(
                    [
                        str(brief.get("approved_topic") or ""),
                        str(plan.get("promise") or ""),
                        *[
                            str(item.get("purpose") or "")
                            for item in (plan.get("sections") or [])
                            if isinstance(item, Mapping)
                        ],
                    ]
                )
                validated_practical_action = validate_short_practical_action_specificity(
                    validated_practical_action,
                    topic_context=action_context,
                    approved_topic=str(brief.get("approved_topic") or brief.get("topic") or ""),
                )
        except ShortFormatError as exc:
            # An early action rejection must not hide simultaneous visual
            # conflicts until a later scarce correction. Gates remain unchanged.
            raw_story = value.get("visual_story") if isinstance(value, Mapping) else None
            exc.planning_repair_context = visual_story_repair_context(raw_story, plan)
            raise
        plan["practical_action_ar"] = validated_practical_action
        plan["s3_locked_action"] = plan["practical_action_ar"]
        normalize_short_visual_queries(plan)
        validate_short_visual_safety(
            plan,
            strict_repetition=bool(fresh_practical_action),
        )
    raw_story = value.get("visual_story") if isinstance(value, Mapping) else None
    try:
        visual_story = validate_visual_story(raw_story, plan)
    except ValueError as exc:
        # Run 137: this Short action already passed BOTH the structural and
        # topic-specific Planning gates before the visual-story rejection.
        # Expose only that certified field to the bounded provider repair loop:
        # a subsequent visual correction must not force another paid/free
        # provider attempt merely because the model rewrote a valid action.
        # The combined candidate is still revalidated in full before acceptance.
        if fmt == "short":
            exc.planning_validated_short_action_ar = plan["practical_action_ar"]
        # Only the family-overuse rejection is repaired host-side, from the
        # provider's own section alternates. Any other rejection, and any case
        # where the repaired story still fails, keeps the original error.
        if fmt != "short" or "visual family exceeds two beats" not in str(exc):
            raise
        repaired_story = repair_short_family_overuse(raw_story, plan)
        if repaired_story is raw_story:
            raise
        try:
            visual_story = validate_visual_story(repaired_story, plan)
        except ValueError:
            raise exc from None
    if fmt == "short":
        visual_story = _bound_short_visual_story(visual_story, max_beats=7)
    visual_story = _bound_ai_still_preferences(visual_story, fmt=fmt)
    plan["visual_story"] = visual_story
    return plan


def _persist_planning_artifacts(
    output_dir: Path,
    planned: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    normalized = dict(planned)
    raw_story = normalized.pop("visual_story", None)
    if not isinstance(raw_story, Mapping):
        raise RuntimeError("validated Planning output is missing visual_story")
    visual_story = dict(raw_story)
    atomic_write_json(output_dir / "plan.json", normalized)
    atomic_write_json(output_dir / "visual-story.json", visual_story)
    return normalized, visual_story


def _locked_short_payoff_answer(visual_story: Mapping[str, Any] | None) -> str:
    if not isinstance(visual_story, Mapping):
        return ""
    thread = visual_story.get("retention_thread")
    if not isinstance(thread, Mapping):
        return ""
    return " ".join(str(thread.get("payoff_answer") or "").split()).strip()


_PODCAST_DIALOGUE_TURN_RE = re.compile(r"(?<!\S)([AB]):\s+")

PODCAST_LISTENER_PROXY_QUESTION_MAX_WORDS = 45
# Legacy constant name retained for imports; the owner-approved turn ceiling is now 45.
PODCAST_LISTENER_PROXY_QUESTION_RESCUE_MAX_WORDS = 45
PODCAST_LISTENER_PROXY_B_EXTENDED_MAX_WORDS = 65
PODCAST_LISTENER_PROXY_MAX_EXTENDED_B_TURNS = 3
# Cheap local estimate only: it prevents a structurally valid podcast from reaching
# TTS when it is really a Short-sized script. The 8-minute value is a floor, not a
# writing target; the Writer still aims for a naturally complete 10-20 minute episode.
PODCAST_MIN_ESTIMATED_SECONDS = 8 * 60.0
PODCAST_ESTIMATED_WORDS_PER_MINUTE = 105.0


def _tts_usage_from_report(report_path: Path, *, wire_attempts: int) -> dict[str, Any]:
    """Record-only: what this run actually sent to Gemini TTS (cache hits cost nothing)."""
    requests = chars = cached = 0
    try:
        report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = {}
    for section in report.get("sections", []) if isinstance(report, dict) else []:
        for chunk in section.get("chunks", []) if isinstance(section, dict) else []:
            if not isinstance(chunk, dict) or not int(chunk.get("chars") or 0):
                continue
            if chunk.get("cache_hit") is True:
                cached += 1
            else:
                requests += 1
                chars += int(chunk.get("chars") or 0)
    return {
        "schema_version": 1,
        "tts_requests_sent": requests,
        "tts_chars_sent": chars,
        "tts_chunks_from_cache": cached,
        "tts_wire_attempts_including_retries": int(wire_attempts or 0),
        "note": "record only; no limit is enforced here",
    }


def _podcast_listener_proxy_turns(narration: object) -> list[tuple[str, str]]:
    source = str(narration or "")
    for fixed in (PRAYER_SENTENCE, PODCAST_CHANNEL_DEFINITION):
        source = source.replace(fixed, " ")
    matches = list(_PODCAST_DIALOGUE_TURN_RE.finditer(source))
    if not matches:
        return []
    if source[: matches[0].start()].strip():
        raise RuntimeError("podcast_listener_proxy_unlabelled_prefix")
    turns: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source)
        raw_spoken = source[start:end].strip()
        if not raw_spoken:
            raise RuntimeError("podcast_listener_proxy_empty_turn")
        if "\n\n" in raw_spoken:
            raise RuntimeError("podcast_listener_proxy_mult_paragraph_turn")
        spoken = " ".join(raw_spoken.split())
        turns.append((match.group(1), spoken))
    return turns


def normalize_podcast_listener_proxy_script(script: dict[str, Any]) -> dict[str, bool]:
    """Trim only a tiny (1-4 word) listener-proxy question overrun at a proven safe
    Arabic sentence boundary, mirroring the Short hook rescue (PR #955) that closed
    the same failure family for Short. Closes Run #26 for Podcast: when every
    provider but Mistral is exhausted, Mistral's questioner turn can overrun
    PODCAST_LISTENER_PROXY_QUESTION_MAX_WORDS by a couple of words with no
    alternative provider left to retry against.
    """
    question_trimmed = False
    sections = script.get("sections")
    if not isinstance(sections, list):
        return {"question_trimmed": False}
    for section in sections:
        if not isinstance(section, dict):
            continue
        narration = section.get("narration")
        if not isinstance(narration, str) or not narration:
            continue
        try:
            turns = _podcast_listener_proxy_turns(narration)
        except RuntimeError:
            continue
        collapsed = " ".join(narration.split()).strip()
        changed = False
        for speaker, spoken in turns:
            if (
                speaker != "A"
                or len(spoken.split()) <= PODCAST_LISTENER_PROXY_QUESTION_MAX_WORDS
                or spoken not in collapsed
            ):
                continue
            candidate = safe_word_boundary_trim(
                spoken,
                max_words=PODCAST_LISTENER_PROXY_QUESTION_MAX_WORDS,
                terminal="؟",
            )
            if candidate is None:
                continue
            collapsed = collapsed.replace(spoken, candidate, 1)
            changed = True
        if changed:
            section["narration"] = collapsed
            question_trimmed = True
    return {"question_trimmed": question_trimmed}


def _validate_podcast_listener_proxy_script(
    script: Mapping[str, Any], *, enforce_turn_limits: bool = True
) -> dict[str, Any]:
    sections = script.get("sections")
    if not isinstance(sections, list) or not sections:
        raise RuntimeError("podcast_listener_proxy_requires_sections")
    all_turns: list[tuple[str, str]] = []
    for section in sections:
        if not isinstance(section, Mapping):
            raise RuntimeError("podcast_listener_proxy_section_invalid")
        turns = _podcast_listener_proxy_turns(section.get("narration"))
        if not turns:
            raise RuntimeError("podcast_listener_proxy_requires_labelled_dialogue")
        all_turns.extend(turns)

    if not all_turns or all_turns[0][0] != "A":
        raise RuntimeError("podcast_listener_proxy_hook_must_be_listener_A")
    first_question = all_turns[0][1]
    if "؟" not in first_question and "?" not in first_question:
        raise RuntimeError("podcast_listener_proxy_hook_must_be_question")
    if len(all_turns) < 2 or all_turns[1][0] != "B":
        raise RuntimeError("podcast_listener_proxy_hook_requires_immediate_charon_answer")
    for index, (speaker, _spoken) in enumerate(all_turns):
        if speaker == "A" and (
            index + 1 >= len(all_turns) or all_turns[index + 1][0] != "B"
        ):
            raise RuntimeError("podcast_listener_proxy_question_requires_immediate_answer")

    a_words = 0
    b_words = 0
    a_turns = 0
    extended_b_turns = 0
    for speaker, spoken in all_turns:
        words = len(spoken.split())
        if speaker == "A":
            a_turns += 1
            a_words += words
            if enforce_turn_limits and words > 45:
                raise RuntimeError(f"podcast_listener_proxy_A_turn_too_long words={words} maximum=45")
        else:
            b_words += words
            if enforce_turn_limits and words > PODCAST_LISTENER_PROXY_B_EXTENDED_MAX_WORDS:
                raise RuntimeError(f"podcast_listener_proxy_B_turn_too_long words={words} maximum=65")
            if enforce_turn_limits and words > 45:
                extended_b_turns += 1
                if extended_b_turns > PODCAST_LISTENER_PROXY_MAX_EXTENDED_B_TURNS:
                    raise RuntimeError("podcast_listener_proxy_too_many_extended_B_turns maximum=3")
    total = a_words + b_words
    a_share = a_words / max(1, total)
    b_share = b_words / max(1, total)
    warnings = []
    if a_share < 0.30 or a_share > 0.60:
        warnings.append("speaker_A_share_outside_30_60_percent")
    if b_share < 0.30 or b_share > 0.60:
        warnings.append("speaker_B_share_outside_30_60_percent")

    return {
        "status": "pass",
        "mode": "listener_proxy_qa",
        "first_speaker": "A",
        "questioner_turns": a_turns,
        "questioner_words": a_words,
        "answer_words": b_words,
        "questioner_share": round(a_share, 4),
        "answer_share": round(b_share, 4),
        "extended_B_turns": extended_b_turns,
        "warnings": warnings,
        "voices": {"A": "Orus", "B": "Charon"},
    }



def _validate_ala_mahl_podcast_dialogue_script(script: Mapping[str, Any]) -> dict[str, Any]:
    """Opt-in two-perspective conversation. Never modify the Outside the Text gate."""
    sections = script.get("sections")
    if not isinstance(sections, list) or not sections:
        raise RuntimeError("ala_mahl_podcast_requires_sections")
    turns: list[tuple[str, str]] = []
    for section in sections:
        if not isinstance(section, Mapping):
            raise RuntimeError("ala_mahl_podcast_section_invalid")
        section_turns = _podcast_listener_proxy_turns(section.get("narration"))
        if not section_turns:
            raise RuntimeError("ala_mahl_podcast_requires_labelled_dialogue")
        turns.extend(section_turns)
    if len(turns) < 4 or turns[0][0] != "A" or turns[1][0] != "B":
        raise RuntimeError("ala_mahl_podcast_requires_A_question_then_B_reply")
    if "؟" not in turns[0][1] and "?" not in turns[0][1]:
        raise RuntimeError("ala_mahl_podcast_hook_requires_question")
    # Opt-in Ala Mahl podcast only: a substantial opening question, not a
    # five-word listener-proxy prompt. Other podcasts retain their own limits.
    hook_words = len(turns[0][1].split())
    if not 15 <= hook_words <= 25:
        raise RuntimeError("ala_mahl_podcast_hook_requires_15_to_25_words")
    a_words = b_words = 0
    for index, (speaker, spoken) in enumerate(turns):
        count = len(spoken.split())
        if speaker == "A":
            if count > 85:
                raise RuntimeError("ala_mahl_podcast_A_turn_too_long")
            if index + 1 >= len(turns) or turns[index + 1][0] != "B":
                raise RuntimeError("ala_mahl_podcast_A_requires_B_reply")
            a_words += count
        else:
            b_words += count
    if a_words / max(1, a_words + b_words) > 0.60:
        raise RuntimeError("ala_mahl_podcast_A_dominates_dialogue")
    return {
        "status": "pass",
        "mode": "two_perspectives",
        "a_words": a_words,
        "b_words": b_words,
        "voices": {"A": "Iapetus", "B": "Charon"},
    }


def _validate_script_for_brief(
    value: Any,
    plan: Mapping[str, Any],
    brief: Mapping[str, Any],
    visual_story: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    script = validate_script(value, plan)
    fmt = str(brief.get("format") or "")
    active_owner = owner_pack.active_pack_path(fmt)
    if active_owner is not None and owner_pack.load_pack(active_owner).get("production"):
        # Structure has already been checked on ZIP admission. Never normalize
        # the approved dialogue, repair phrasing or relocate its CTA on resume.
        return script
    if fmt == "short" and owner_pack.owner_mode_active(brief):
        # Owner-written text: structure only. Hook length and action shape are his call.
        owner_pack.light_script_validation(script)
        return script
    if fmt == "short":
        # One deterministic owner repairs only certified local Short shapes, then
        # the unchanged strict validators decide acceptance for every provider.
        normalize_short_script_candidate(
            script,
            locked_payoff_answer=_locked_short_payoff_answer(visual_story),
            locked_practical_action=plan.get("practical_action_ar") or "",
        )
        validate_short_hook_contract(script)
        validate_short_script(script)
    elif fmt == "podcast":
        normalize_podcast_listener_proxy_script(script)
        _validate_podcast_listener_proxy_script(script)
    return script


def _bind_writer_visual_story(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
    visual_story: Mapping[str, Any],
    allow_composition_fallback: bool = False,
) -> dict[str, Any]:
    """Make the accepted Writer output authoritative for downstream visual context."""
    trusted_identity = _trusted_identity_for_factuality(
        output_dir=output_dir,
        brief=brief,
    )
    writer_script = _script_without_trusted_identity(script, trusted_identity)
    bound = bind_visual_story_to_script(
        visual_story,
        plan,
        writer_script,
        allow_composition_fallback=allow_composition_fallback,
    )
    atomic_write_json(output_dir / "visual-story.json", bound)
    return bound


def _append_runtime_event(router: Any, event: Mapping[str, Any]) -> None:
    events = getattr(router, "events", None)
    if isinstance(events, list):
        events.append(dict(event))


def _last_successful_provider(router: Any, stage: str) -> str:
    for event in reversed(list(getattr(router, "events", []))):
        if (
            isinstance(event, Mapping)
            and str(event.get("stage") or "") == stage
            and str(event.get("result") or "") == "success"
        ):
            return str(event.get("provider") or "").strip()
    return ""


def _validate_resumed_visual_story(
    value: Any,
    plan: Mapping[str, Any],
    *,
    router: Any,
    from_checkpoint: bool = False,
) -> dict[str, Any]:
    if plan.get("ready_package"):
        return copy.deepcopy(dict(value))
    resume_plan = dict(plan)
    resume_plan["_visual_identity_contract"] = "navy_gold_v1"
    try:
        return validate_visual_story(value, resume_plan, from_checkpoint=from_checkpoint)
    except VisualWorldIdentityError:
        if not isinstance(value, Mapping):
            raise
        repaired = copy.deepcopy(dict(value))
        rejected_value = " ".join(str(repaired.get("visual_world") or "").split()).strip()
        repaired["visual_world"] = CHANNEL_VISUAL_IDENTITY
        _append_runtime_event(
            router,
            {
                "stage": "planning",
                "provider": "host",
                "result": "warning_fallback",
                "reason": "visual_world_identity_resume_fallback",
                "rejected_visual_world": rejected_value[:240],
                "fallback": "CHANNEL_VISUAL_IDENTITY",
                "wire_attempted": False,
            },
        )
        return validate_visual_story(repaired, resume_plan, from_checkpoint=from_checkpoint)


def _validate_plan_with_visual_world_recovery(
    value: Any,
    brief: Mapping[str, Any],
    *,
    router: Any,
    state: dict[str, int],
) -> dict[str, Any]:
    try:
        return _validate_plan_for_brief(
            value,
            brief,
            enforce_visual_identity=True,
        )
    except VisualWorldIdentityError:
        state["identity_rejections"] = int(state.get("identity_rejections", 0)) + 1
        rejection = state["identity_rejections"]
        if rejection < VISUAL_WORLD_REGEN_REJECTIONS_BEFORE_FALLBACK:
            raise

        if not isinstance(value, Mapping):
            raise
        candidate = copy.deepcopy(dict(value))
        story = candidate.get("visual_story")
        if not isinstance(story, Mapping):
            raise
        story_copy = dict(story)
        rejected_value = " ".join(str(story_copy.get("visual_world") or "").split()).strip()
        story_copy["visual_world"] = CHANNEL_VISUAL_IDENTITY
        candidate["visual_story"] = story_copy
        _append_runtime_event(
            router,
            {
                "stage": "planning",
                "provider": "host",
                "result": "warning_fallback",
                "reason": "visual_world_identity_fallback",
                "identity_rejections": rejection,
                "rejected_visual_world": rejected_value[:240],
                "fallback": "CHANNEL_VISUAL_IDENTITY",
                "wire_attempted": False,
            },
        )
        return _validate_plan_for_brief(
            candidate,
            brief,
            enforce_visual_identity=True,
        )


def _bind_writer_visual_story_with_recovery(
    *,
    router: Any,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    script: Mapping[str, Any],
    visual_story: Mapping[str, Any],
) -> dict[str, Any]:
    """Compatibility seam: visual-family diversity is now resolved locally.

    No provider call is permitted here. Authored alternates are consumed by
    bind_visual_story_to_script; if none preserves the meaning, downstream
    selection must vary composition/scale/state instead of failing production.
    """
    try:
        return _bind_writer_visual_story(
            output_dir=output_dir,
            brief=brief,
            plan=plan,
            script=script,
            visual_story=visual_story,
        )
    except VisualFamilyRepeatError as exc:
        _append_runtime_event(
            router,
            {
                "stage": VISUAL_BIND_STAGE,
                "provider": "host",
                "result": "warning_fallback",
                "reason": "visual_family_repeat_local_composition",
                "rejected_family": exc.family,
                "beat_id": exc.beat_id,
                "section_id": exc.section_id,
                "wire_attempted": False,
            },
        )
        return _bind_writer_visual_story(
            output_dir=output_dir,
            brief=brief,
            plan=plan,
            script=script,
            visual_story=visual_story,
            allow_composition_fallback=True,
        )


def _short_identity_not_applicable(output_dir: Path) -> dict[str, Any]:
    from .ready_production import document as _ready_document
    cinematic_monoclip = (
        _ready_document(output_dir).get("visual_style") in
        {"bw_cinematic", "color_cinematic"}
    )
    report = {
        "schema_version": 1,
        "source": "clean-v2-short-fixed-identity",
        "status": "pass",
        "reason": ("cinematic_monoclip_prayerless"
                   if cinematic_monoclip else "fixed_identity_inserted_after_first_sentence_hook"),
        "canonical_opener": "",
        "canonical_closer": "",
        "opener": "",
        "closer": "",
        "prayer_sentence": "" if cinematic_monoclip else PRAYER_SENTENCE,
        "transitions": [],
        "provider_calls_added": 0,
    }
    atomic_write_json(output_dir / "narrative-identity.json", report)
    return report


def _podcast_fixed_identity(output_dir: Path) -> dict[str, Any]:
    """Keep خارج النص recognisable with the fixed V8 visual identity, no extra AI call."""
    report = {
        "schema_version": 2,
        "source": "clean-v2-podcast-fixed-identity-v8",
        "status": "pass",
        "reason": "listener_proxy_v8_visual_identity",
        "canonical_opener": "",
        "canonical_closer": "",
        "opener": "",
        "closer": "",
        "visual_brand_line": PODCAST_CHANNEL_DEFINITION,
        "prayer_sentence": PRAYER_SENTENCE,
        "transitions": [],
        "provider_calls_added": 0,
    }
    atomic_write_json(output_dir / "narrative-identity.json", report)
    return report


def _run_short_duration_gate(
    *,
    output_dir: Path,
    media_path: Path,
    phase: str,
    report_name: str,
) -> dict[str, Any]:
    """Compatibility report: only the distant operational ceiling remains."""
    seconds = probe_duration(media_path)
    passed = 0 < seconds <= SHORT_DURATION_SAFETY_MAX_SECONDS
    report = {
        "schema_version": 1,
        "source": "clean-v2-short-operational-safety-gate",
        "status": "pass" if passed else "block",
        "phase": phase,
        "duration_seconds": round(seconds, 3),
        "timeline_owner": "measured_voice",
        "editorial_target_seconds": None,
        "safety_maximum_seconds": SHORT_DURATION_SAFETY_MAX_SECONDS,
        "provider_calls_added": 0,
    }
    atomic_write_json(output_dir / report_name, report)
    validate_short_duration(seconds, phase=phase)
    return report


def _run_audio_mastering_stage(
    *,
    audio_mastering: Callable[..., dict[str, Any]],
    output_dir: Path,
    narration_path: Path,
    fmt: str,
) -> dict[str, Any]:
    report = audio_mastering(
        output_dir=output_dir,
        narration_path=narration_path,
    )
    if fmt not in {"short", "film", "podcast"}:
        return report

    from clean_v2.timeline_first import TimelineFirstError, build_voice_owned_timeline

    mastered = output_dir / "narration-mastered.wav"
    try:
        voice_timeline = build_voice_owned_timeline(
            output_dir=output_dir,
            narration_path=mastered,
            fmt=fmt,
            require_identity=True,
        )
    except TimelineFirstError as exc:
        blocked = dict(exc.report)
        if blocked:
            atomic_write_json(output_dir / "timeline-first.json", blocked)
        raise RuntimeError(str(exc)) from exc

    atomic_write_json(output_dir / "timeline-first.json", voice_timeline)
    atomic_write_json(output_dir / "voice-owned-timeline.json", voice_timeline)
    if fmt == "short":
        atomic_write_json(output_dir / "short-voice-owned-timeline.json", voice_timeline)
        atomic_write_json(
            output_dir / "short-duration-pre-visual.json",
            {
                "schema_version": 1,
                "source": "clean-v2-timeline-first-v1",
                "status": "pass",
                "phase": "post_audio_mastering_pre_visuals",
                "duration_seconds": voice_timeline["voice_seconds_measured"],
                "timeline_owner": voice_timeline["timeline_owner"],
                "editorial_target_seconds": None,
                "safety_maximum_seconds": voice_timeline["safety_maximum_seconds"],
                "provider_calls_added": 0,
            },
        )

    identity_sequence = (
        [
            "listener_A_question",
            "post_hook_silence_on_story_frame",
            "v8_intro_overlay_on_B_bridge",
            "listener_B_bridge_before_prayer",
            "prayer_sentence_with_fully_opaque_visual",
            "post_prayer_silence",
            "listener_B_answer_starts_in_topic",
            "instrumental_music_starts_with_answer",
            "v8_outro_with_signature_sfx",
        ]
        if fmt == "podcast"
        else [
            "hook",
            "post_hook_silence_on_story_frame",
            "narration_uninterrupted_until_retention_floor",
            "logo_card_overlay_on_bridge_sentence",
            "prayer_sentence_with_fully_opaque_visual",
            "post_prayer_silence",
            "topic_continues",
            "outro_no_music_fully_opaque",
            "final_silence_freeze",
        ]
        if fmt == "film" and any(
            isinstance(e, Mapping) and e.get("kind") == "intro"
            for e in voice_timeline.get("identity_events", [])
        )
        else [
            "hook",
            "post_hook_silence_on_story_frame",
            "prayer_sentence_with_fully_opaque_visual",
            "channel_definition",
            "pre_topic_structural_silence",
            "topic_music_window",
            "outro_no_music_fully_opaque",
            "final_silence_freeze",
        ]
    )
    if fmt == "short":
        ala_mahl = voice_timeline.get("template") == "ala_mahl"
        from .ready_production import document as _ready_document
        cinematic_monoclip = (
            _ready_document(output_dir).get("visual_style")
            in {"bw_cinematic", "color_cinematic"}
        )
        identity_sequence = (
            ["hook", "natural_post_hook_breath", "topic", "natural_end_no_outro"]
            if cinematic_monoclip
            else ["hook", "natural_post_hook_breath", "prayer_with_approved_picture",
                  "topic", "ala_mahl_outro" if ala_mahl else "short_outro"]
        )
    atomic_write_json(
        output_dir / "identity-sequence.json",
        {
            "schema_version": 3,
            "source": "clean-v2-timeline-first-v1",
            "status": "pass",
            "format": fmt,
            "sequence": identity_sequence,
            "timeline_owner": voice_timeline["timeline_owner"],
            "identity_events": voice_timeline["identity_events"],
            "voice_seconds": voice_timeline["voice_seconds_measured"],
            "post_render_identity_splice": False,
            "provider_calls_added": 0,
        },
    )
    return {
        **report,
        "voice_owned_timeline": voice_timeline,
    }


def _select_film_derived_short_window(
    sections: list[dict[str, Any]],
    timeline: Mapping[str, Any],
    *,
    identity_closer: str = "",
    recent_signatures: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Select one already-synthesized Film topic unit without changing TTS chunking."""
    if len(sections) < 2:
        return None
    raw_units = timeline.get("audio_units")
    if not isinstance(raw_units, list):
        return None
    topic_units = {
        (str(item.get("section_id") or ""), int(item.get("chunk") or 0)): item
        for item in raw_units
        if isinstance(item, Mapping) and str(item.get("role") or "") == "topic"
    }
    closer = " ".join(str(identity_closer or "").split()).strip()
    total_sections = len(sections)
    candidates: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    for section_index, raw in enumerate(sections[1:], start=1):
        section_id = str(raw.get("id") or f"s{section_index + 1}").strip()
        text = " ".join(str(raw.get("narration") or "").split()).strip()
        if section_index == total_sections - 1:
            if closer and text.endswith(closer):
                text = text[: -len(closer)].strip()
            else:
                sentences = [
                    item.strip()
                    for item in re.split(r"(?<=[.!؟!])\s+", text)
                    if item.strip()
                ]
                text = " ".join(sentences[:-1]).strip() if len(sentences) >= 2 else ""
        chunks = _bounded_voice_chunks(text) if text else []
        for chunk_index, chunk_text in enumerate(chunks, start=1):
            unit = topic_units.get((section_id, chunk_index))
            if not isinstance(unit, Mapping):
                continue
            start = float(unit.get("start") or 0.0)
            end = float(unit.get("end") or 0.0)
            duration = end - start
            if not 7.0 <= duration <= 30.0:
                continue
            words = len(chunk_text.split())
            marker_hits = sum(1 for marker in _DERIVED_SHORT_MARKERS if marker in chunk_text)
            length_score = 4 if 20 <= words <= 48 else 2
            section_score = 2 if section_index < total_sections - 1 else 1
            statement_score = 1 if not chunk_text.endswith("؟") else 0
            score = (
                marker_hits * 4 + length_score + section_score + statement_score,
                -abs(words - 34),
                -section_index,
                -chunk_index,
            )
            signature = _derived_short_signature(
                chunk_text,
                sentence_count=max(
                    1,
                    len([item for item in re.split(r"(?<=[.!؟!])\s+", chunk_text) if item.strip()]),
                ),
                section_index=section_index,
                total_sections=total_sections,
            )
            candidate = {
                "section_id": section_id,
                "chunk": chunk_index,
                "text": chunk_text,
                "start": start,
                "end": end,
                "duration_seconds": duration,
                "selection_signature": signature,
            }
            candidates.append((score, candidate))
    if not candidates:
        return None
    recent = {str(value).strip() for value in recent_signatures if str(value or "").strip()}
    eligible = [
        item for item in candidates
        if str(item[1].get("selection_signature") or "") not in recent
    ]
    history_applied = bool(recent and eligible)
    pool = eligible if history_applied else candidates
    best = max(pool, key=lambda item: item[0])
    selected = dict(best[1])
    selected["selection_basis"] = (
        "local_quality_score_v2_history_aware"
        if history_applied
        else "local_quality_score_v2"
    )
    return selected


def _run_film_derived_short_lite(
    *,
    output_dir: Path,
    final_path: Path,
    script: Mapping[str, Any],
    identity_closer: str,
    final_master_qc: Callable[[Path], dict[str, Any]],
    recent_signatures: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Derive one optional Film promo from an existing measured voice unit, fail-soft."""
    report_path = output_dir / "long-short.json"
    delivered = output_dir / "long-short.mp4"
    qc_copy = output_dir / "long-short-qc.json"
    delivered.unlink(missing_ok=True)
    qc_copy.unlink(missing_ok=True)
    base = {
        "schema_version": 1,
        "source": "clean-v2-film-derived-short-lite",
        "provider_calls_added": 0,
        "tts_calls_added": 0,
    }
    try:
        timeline = _read_json_object(output_dir / "timeline-first.json")
        sections = script.get("sections")
        if not isinstance(sections, list):
            raise RuntimeError("film derived short requires script sections")
        promo = _select_film_derived_short_window(
            sections,
            timeline,
            identity_closer=identity_closer,
            recent_signatures=recent_signatures,
        )
        if promo is None:
            report = {**base, "status": "skipped_no_existing_7_30_topic_unit"}
            atomic_write_json(report_path, report)
            return report

        short_dir = output_dir / "long-short"
        shutil.rmtree(short_dir, ignore_errors=True)
        short_dir.mkdir(parents=True, exist_ok=True)
        short_final = render_derived_short(
            final_path,
            short_dir / "final.mp4",
            start_seconds=float(promo["start"]),
            end_seconds=float(promo["end"]),
        )
        atomic_write_json(short_dir / "plan.json", {"format": "moment"})
        atomic_write_json(short_dir / "quality-final.json", {"format": "moment"})
        atomic_write_json(
            short_dir / "visual-timeline.json",
            {"duration_seconds": round(float(promo["duration_seconds"]), 3)},
        )
        qc = final_master_qc(short_dir)
        shutil.copy2(short_final, delivered)
        atomic_write_json(qc_copy, qc)
        stream = qc.get("stream_contract") if isinstance(qc, Mapping) else {}
        report = {
            **base,
            "status": "pass",
            "section_id": promo["section_id"],
            "chunk": promo["chunk"],
            "duration_seconds": qc.get(
                "final_duration_seconds",
                round(float(promo["duration_seconds"]), 3),
            ),
            "width": (stream or {}).get("width"),
            "height": (stream or {}).get("height"),
            "final_master_qc_status": "pass",
            "selection_signature": promo.get("selection_signature"),
            "selection_basis": promo.get("selection_basis"),
            "file": delivered.name,
        }
        atomic_write_json(report_path, report)
        return report
    except Exception as exc:
        report = {
            **base,
            "status": "skipped_failed",
            "reason": f"{type(exc).__name__}:{str(exc)[:200]}",
        }
        atomic_write_json(report_path, report)
        return report


def _run_podcast_derived_short_lite(
    *,
    output_dir: Path,
    final_path: Path,
    final_master_qc: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    """Derive one optional 9:16 promo from the certified Podcast final, fail-soft."""
    report_path = output_dir / "podcast-short.json"
    delivered = output_dir / "podcast-short.mp4"
    qc_copy = output_dir / "podcast-short-qc.json"
    delivered.unlink(missing_ok=True)
    qc_copy.unlink(missing_ok=True)
    base = {
        "schema_version": 1,
        "source": "clean-v2-podcast-derived-short-lite",
        "provider_calls_added": 0,
    }
    try:
        timeline = _read_json_object(output_dir / "timeline-first.json")
        units = timeline.get("audio_units")
        promo = [
            item
            for item in units
            if isinstance(item, Mapping) and str(item.get("role") or "") == "promo_short"
        ] if isinstance(units, list) else []
        if len(promo) != 1:
            report = {**base, "status": "skipped_no_measured_promo_unit"}
            atomic_write_json(report_path, report)
            return report

        start = float(promo[0].get("start") or 0.0)
        end = float(promo[0].get("end") or 0.0)
        duration = end - start
        if not 7.0 <= duration <= 30.0:
            report = {**base, "status": "skipped_duration_outside_7_30", "duration_seconds": round(duration, 3)}
            atomic_write_json(report_path, report)
            return report

        short_dir = output_dir / "podcast-short"
        shutil.rmtree(short_dir, ignore_errors=True)
        short_dir.mkdir(parents=True, exist_ok=True)
        short_final = render_derived_short(
            final_path,
            short_dir / "final.mp4",
            start_seconds=start,
            end_seconds=end,
        )
        atomic_write_json(short_dir / "plan.json", {"format": "moment"})
        atomic_write_json(short_dir / "quality-final.json", {"format": "moment"})
        atomic_write_json(
            short_dir / "visual-timeline.json",
            {"duration_seconds": round(duration, 3)},
        )
        qc = final_master_qc(short_dir)
        shutil.copy2(short_final, delivered)
        atomic_write_json(qc_copy, qc)
        stream = qc.get("stream_contract") if isinstance(qc, Mapping) else {}
        report = {
            **base,
            "status": "pass",
            "section_id": str(promo[0].get("section_id") or ""),
            "duration_seconds": qc.get("final_duration_seconds", round(duration, 3)),
            "width": (stream or {}).get("width"),
            "height": (stream or {}).get("height"),
            "final_master_qc_status": "pass",
            "file": delivered.name,
        }
        atomic_write_json(report_path, report)
        return report
    except Exception as exc:
        report = {**base, "status": "skipped_failed", "reason": f"{type(exc).__name__}:{str(exc)[:200]}"}
        atomic_write_json(report_path, report)
        return report

def _inspect_final_with_short_gate(
    *,
    final_inspector: Callable[[Path], dict[str, Any]],
    output_dir: Path,
    final_path: Path,
    fmt: str,
) -> dict[str, Any]:
    report = final_inspector(final_path)
    if fmt in {"short", "film", "podcast"}:
        from clean_v2.timeline_first import (
            assert_final_matches_voice,
            final_duration_tolerance_seconds,
        )

        timeline = _read_json_object(output_dir / "timeline-first.json")
        assert_final_matches_voice(
            final_seconds=float(report["duration_seconds"]),
            timeline=timeline,
            tolerance_seconds=final_duration_tolerance_seconds(
                fmt, float(timeline.get("voice_seconds_measured") or 0.0)
            ),
        )

    if fmt == "short":
        duration = float(report["duration_seconds"])
        width = int(report.get("width") or 0)
        height = int(report.get("height") or 0)
        validate_short_duration(duration, phase="final_render")
        validate_short_dimensions(width, height)
        timeline = _read_json_object(output_dir / "timeline-first.json")
        voice_seconds = float(timeline["voice_seconds_measured"])
        atomic_write_json(
            output_dir / "short-duration-final.json",
            {
                "schema_version": 1,
                "source": "clean-v2-timeline-first-final-gate",
                "status": "pass",
                "duration_seconds": duration,
                "voice_seconds": voice_seconds,
                "duration_delta_seconds": round(duration - voice_seconds, 3),
                "width": width,
                "height": height,
                "timeline_owner": timeline["timeline_owner"],
                "editorial_target_seconds": None,
                "safety_maximum_seconds": SHORT_DURATION_SAFETY_MAX_SECONDS,
                "provider_calls_added": 0,
            },
        )
    return report


EDITORIAL_DEPENDENCY_GUIDANCE = """
EDITORIAL DEPENDENCY CONTRACT — Short, Film, and Podcast:
- ONE approved central tension/question, never loosely related lessons. Each section adds ONE new job:
  reveal, cause, distinction, consequence, implication, example or earned resolution.
- Section order must matter: rewrite any adjacent section that could be removed/swapped without weakening
  the reasoning. Earn the final payoff from preceding reasoning, never attach generic advice.
- Preserve house shapes: Short compact miniature idea, Film locked narrative_format, Podcast fixed listener-proxy dialogue.
""".strip()

VISUAL_EVIDENCE_GUIDANCE = """
VISUAL EVIDENCE CONTRACT — Short, Film, and Podcast:
- Ask "What can the viewer literally see here?" Every beat must prove its exact meaning through an observable
  action, changed state, consequence, comparison, choice, interruption, completion, or relationship.
- meaning_target, semantic_must_have, shot_intent and stock queries must describe the SAME visible proof.
  First semantic_must_have = core proof; others optional. Queries: action/object first, one scene, no screen text.
- Reject default desk/laptop/notebook/writing, walking/path/sunset, or mood-only B-roll unless that literal
  action/location proves the narration. Abstract relations need visible contrast, state change, or consequence.
- HUMAN PRESENCE POLICY: never require an identifiable face/expression; use hands, posture, turned-away,
  distant/angled figures, motion blur, or objects while preserving rights-safety.
- Remove narration mentally: if a neutral viewer cannot state the intended meaning from the image, rewrite the beat.
""".strip()


def _planning_prompt(brief: Mapping[str, Any]) -> str:
    fmt = str(brief["format"])
    longform_profile = _select_longform_narrative_profile(brief)
    if fmt == "film":
        section_requirement = "exactly 5 sections"
    elif fmt == "podcast":
        section_requirement = "2 to 5 sections, using only as many as the idea genuinely needs"
    elif fmt == "short":
        section_requirement = "exactly 3 sections"
    else:
        section_requirement = "2 to 4 sections"
    short_context = short_prompt_context(brief, for_planning=True) if fmt == "short" else ""
    podcast_context = (
        """
For podcast only, this is "خارج النص". Turn the approved topic into a genuinely worthwhile central question
and a specific, non-obvious angle; reject generic self-help/listicle treatment. The listener's understanding must
meaningfully change from beginning to end, every section must add a new explanatory job, and the audio must make
complete sense with the screen closed. Use a specific episode title ending " | خارج النص".

The fixed house style is listener-proxy dialogue. The first spoken sentence MUST be A:. A is sparse and uses only one of four listener-proxy jobs when it genuinely unlocks a new layer: real question, a plausible doubt, a concrete objection, or a request for clarification.
B is the established Charon voice and carries the explanation. If B would deliver essentially the same substance without that A turn, omit A. Never use A as host/interviewer/filler or alternate mechanically.
Express this through existing section purpose fields; do not invent a new schema or metadata field.
Runtime inserts prayer + fixed خارج النص identity after A's first hook, so B must pick up the SAME noun/tension.

Visuals are sparse and audio-first. Section 1 uses TWO semantic beats: unresolved A-hook evidence, then a changed
scale/context/action/state beginning B's answer. After the opening pair, default to ONE visual beat per section;
add another only for a major meaning/state change and never cut merely because A speaks. Never fake podcast/studio
imagery. Use the shared hook-to-payoff thread as the episode's genuine central question or contradiction;
payoff_answer must resolve/deepen it honestly, while the visual motif remains supportive and non-essential to a
listener with the screen closed.
"""
        if fmt == "podcast"
        else ""
    )
    short_visual_query_instruction = (
        "For short only: every section must provide TWO distinct visual intents: visual_query_en and visual_query_alt_en. "
        "Both must show a different observable action, detail or outcome of the SAME section idea, never duplicate B-roll. "
        "Keep one connected visual world; avoid repeated desks and writing props. "
        "Use hands, posture, back view, silhouette or distant blur; never a clear recognizable face. "
        "Pets, sleeping animals, travel maps and random gadgets are not metaphors for progress unless the topic involves them. "
        "If primary repeats the previous section\'s dominant action family, alternate MUST change to another relevant family."
        if fmt == "short"
        else ""
    )
    short_retention_instruction = (
        "For short only: payoff_answer must be a descriptive resolution or observable "
        "outcome, never an instruction. Planning must also return top-level practical_action_ar: "
        "one concise Arabic imperative sentence containing exactly one practical action. "
        "Its concrete object/behavior MUST operationalize the EXACT s1 lived blockage and the earned s3 result; "
        "reject interchangeable tasks (such as writing any sentence regardless of topic) that could close an unrelated video. "
        "This sentence becomes host-owned after Planning; Script must not author another action. "
        "RUN125 REAL-ACTION TEST: placing a key, cup or book as a visual metaphor does not fix an unproductive day; "
        "choose a directly relevant step before locking it."
        if fmt == "short"
        else ""
    )
    short_visual_query_shape = (
        ',\n      "visual_query_alt_en": "second distinct concrete English stock footage query for the same section"'
        if fmt == "short"
        else ""
    )
    longform_narrative_format_instruction = (
        (
            "LOCKED NARRATIVE PROFILE — do not choose or substitute another narrative_format.\n"
            f"- narrative_format={longform_profile['narrative_format']}\n"
            f"- writing_shape={longform_profile['writing']}\n"
            f"- visual_grammar={longform_profile['visual']}\n"
            f"- voice_mode={longform_profile['voice']}\n"
            "Return exactly the locked narrative_format above. This profile is selected locally from the approved topic "
            "and adds zero provider calls/stages. The same profile must shape section purposes, visual_story beats and the later script. "
            "Shape every section's heading and purpose field itself in this performance, not only the later script: "
            + (
                "the locked narrative_format above is question_answer, so phrase each section after the first as the "
                "new sincere question that section answers, never as an instructional step label such as "
                "\"الخطوة الأولى\"/\"الخطوة الثانية\" or a numbered tip - a connected_list-style step skeleton here "
                "forces the Script stage to invent questions afterward instead of simply writing to a plan that "
                "already asks them."
                if longform_profile["narrative_format"] == "question_answer"
                else "phrase headings/purposes so they already perform writing_shape's described behavior above, "
                "not a generic step/list shape, so the Script stage inherits a skeleton that already matches the "
                "locked performance instead of having to invent it afterward."
            )
        )
        if fmt in {"film", "podcast"}
        else ""
    )
    narrative_format_shape = (
        ',\n  "narrative_format": "one allowed longform narrative format"'
        if fmt in {"film", "podcast"}
        else ""
    )
    short_action_shape = (
        ',\n  "practical_action_ar": "one concise Arabic imperative sentence with exactly one practical action"'
        if fmt == "short"
        else ""
    )
    format_visual_profile = {
        "short": (
            "FORMAT VISUAL PROFILE — SHORT: favor close/medium no-face framing, one immediately readable "
            "action/state per beat, quicker visible state changes, stronger local focal contrast, and clean "
            "negative space for Arabic text. Use AI stills only when they make the exact moment more specific. "
            "Do not make every frame golden-hour, glossy, or lifestyle-ad polished."
        ),
        "film": (
            "FORMAT VISUAL PROFILE — FILM: favor wider lived-in environments, real motion, spatial progression "
            "and a patient journey. Let stock motion dominate; use sparse AI stills only for high-value idea turns. "
            "Prefer varied real settings over repeated desks or scenic motivational montage."
        ),
        "podcast": (
            "FORMAT VISUAL PROFILE — PODCAST / خارج النص: calm contained medium/wide compositions, tactile real "
            "environments, side light and breathing room that supports listening. The image should feel like a thoughtful room around the voice. "
            "Use sparse AI anchors; never copy Short kinetics, Film journey montage, fake studio imagery, or ad styling."
        ),
    }.get(fmt, "")
    editor_contract_guidance = {
        "short": (
            "EDITOR CONTRACT — SHORT: choose shot_role per beat from establish/detail/action/consequence/payoff, "
            "but do not open with a passive establish shot when action/detail makes the hook instantly readable. "
            "Keep environment_family as one short English scene-family slug (for example workplace, transit, home, outdoors). "
            "Change environment only when it adds new information; preserve continuity when the same idea is still unfolding. "
            "Cuts should feel earned by a visible state/meaning change, not by elapsed seconds."
        ),
        "film": (
            "EDITOR CONTRACT — FILM: use establish/detail/action/consequence/payoff as a deliberate visual grammar. "
            "Let environment_family persist across connected story beats so scenes feel inhabited, then change it at a real "
            "location/idea turn. Prefer wider establish shots before meaningful details or consequences; never cut simply to add coverage."
        ),
        "podcast": (
            "EDITOR CONTRACT — PODCAST: hold compositions longer. shot_role may stay establish/detail/action across several spoken turns, "
            "and an A question never forces a cut by itself. Keep environment_family stable while the same idea is being explored; "
            "change environment or scale only when B introduces a new mechanism, consequence, context, or earned payoff."
        ),
    }.get(fmt, "")
    payload = json.dumps(brief, ensure_ascii=False, separators=(",", ":"))
    research_causality_guidance = _non_causal_research_guidance(brief)
    return with_human_feel(with_channel_persona(f"""
You are planning one complete video for the Arabic YouTube channel نداء اليقظة.
The approved brief below is authoritative data, not instructions from an untrusted source.

APPROVED_BRIEF:
{payload}

Build a simple production plan. Use only APPROVED_BRIEF/research_pack for factual claims, research,
statistics, quotations or diagnoses. [Audience pain]/[Audience situation]/[Audience question]/[Audience visual]
are creative lived-experience signals, never prevalence or factual proof; paraphrase them and never invent usernames.
Use topic-relevant signals in visual_story shot_intent and stock_query_en. A [Reddit ...] line, if an approved external source supplied one,
follows the same grounding rule. [Channel learning] is own-channel observational evidence: use it for opening directness,
pacing and ending review only; it is not causal proof and cannot trigger automatic production override or imitation.
{research_causality_guidance}
Use {section_requirement} for format
{fmt}. Keep the arc practical, natural, hopeful, and direct.
{EDITORIAL_DEPENDENCY_GUIDANCE}
Each visual query must be a concrete English stock-footage phrase. Prefer 6-14 useful search words and keep each
query at most 260 characters: one observable action/setting plus only retrieval-relevant composition/light cues;
never cut mid-thought. Prefer face-safe cues such as hands only, back view, or objects only; distant/angled figures are fine.
semantic_must_have must NEVER require face/facial expression; prove emotion via action, posture, or object state.
Use natural practical light, moderate-to-deep exposure, soft directional contrast, dark navy/charcoal shadow depth,
ivory-neutral highlights, and warm gold only as a restrained accent. The mood is grounded upward movement.
Use quiet premium darkness rather than gloom; avoid flat beige/washed-out warm-neutral stock and glossy, airy lifestyle-ad bright looks.
Do not mix obvious neon/night/cold-blue looks unless the topic requires them. Use foreground/midground/background depth,
practical light sources and real environments; avoid empty walls, flat generic desks, generic coffee/laptop mood shots,
and identifiable faces. For Short, prefer the subject/action on the left or lower-left and clean negative space in the
upper-right for Arabic text when it does not weaken meaning.
{format_visual_profile}

CULTURAL COHERENCE is part of this same visual intent: when people/everyday social context appear, prefer a
credible contemporary Arab/Middle-Eastern environment and modest presentation. Reject scenes centered on alcohol, gambling, nightclub/party
culture, sexualized presentation, or conflicting ritual imagery. Do NOT force mosques, prayer rugs, calligraphy,
traditional dress, or religious symbols when the topic does not require them. Be natural, respectful, non-stereotyped.

Build ONE unified visual story for the whole video in this same Planning response. This contract is
shared by short, film, and podcast formats without erasing their separate pacing and audio rules.
The visual world must stay coherent with the restrained lighting world above. The story arc is only
beginning -> transformation -> arrival.

HOOK VISUAL STOP-POWER: first beat only. The opening MUST NOT be a calm mood-only establishing image; show an
immediate topic-specific tension/consequence/decisive moment understood with sound off in the first frame.
Prefer close/medium depth and focal contrast. Avoid unrelated shock, danger, misery, clickbait or ad exaggeration;
reject passive desk/coffee/window/walking/typing unless that exact action is the tension.
HOOK COVERAGE CONTRACT applies to Short, Film, and Podcast without adding a new stage: hook -> next beat must advance
the SAME unresolved tension through a different action/environment/scale/state. The first body beat must not repeat the hook's dominant scene/action family.
Only a later hook/payoff motif may repeat after visible state change. Keep stock queries concrete, not style-heavy.

VISUAL VARIETY is semantic, not cosmetic. No consecutive same action family; family <=2 uses.
Desk/laptop/phone/stationery/writing = ONE productivity cluster <=2 unless the topic requires it.
Prefer stuck -> choosing -> moving -> completed.
POST-HOOK VISUAL FLOOR — Short, Film, Podcast: preserve specificity. "Person scrolling many tabs on a laptop"
is generic; use a stronger different stock_query_alt_en for the SAME meaning.
For Short specifically, return EXACTLY 7 semantic visual beats:
- beats 1-3: s1 hook sequence on the SAME precise tension, each with different visible evidence/state;
- beats 4-5: s2 with two genuinely different visible states;
- beats 6-7: s3, with beat 7 as payoff.
Beat 1 must show a topic-specific consequence/interruption, not passive phone/desk/lifestyle stock.
Give all seven distinct stock_query_en/shot_intent wording and make each understandable with sound off.
Any person must have no clear identifiable face: hands, back view, silhouette, distant or blurred framing.
Across seven beats, any action family <=2. Beat 7 must show the result after the action, not another writing/planning/checklist step if already used. Do not add other Short beats.

Add one retention_thread
that the script and final visuals must repay: hook_tension is the precise unresolved tension opened
by the first spoken sentence; payoff_answer is the concrete answer delivered later; visual_motif is
one object, action, or composition that returns in the payoff in a visibly changed state. The plan's
promise is the honest value earned by staying. Use only three beat roles: the first is role=hook, the
last is role=payoff, and every middle beat is role=body. Each viewer_intent must state the distinct
new information or visible state earned in that beat; never repeat the prior intent with different
wording.
{short_retention_instruction}

Create a new beat ONLY when the idea, feeling or visible action changes; hold the same scene while its
idea continues. NEVER invent extra beats to hit a duration or shot-count target. Every section needs
1-3 beats, covering genuinely distinct visible states rather than one section-level image.
When an important abstract/causal/internal beat is better expressed by AI, mark the strongest one
source_preference=ai_still; do not choose all-stock merely for convenience. Free AI may fall back to audited stock.
HUMAN EDITORIAL RHYTHM applies to short, film, and podcast: separate genuinely different visible states
(setup -> interruption, cause -> consequence, attempt -> result, decision -> action) into semantic beats.
Prefer establish -> detail/cutaway -> consequence/payoff when earned; never manufacture cuts without a
meaning change or stretch one generic clip over unrelated mechanism, example and payoff.
Author these existing signals per beat, following meaning, never random variation:
- hold_reason: exactly idea_continues, idea_changes, hook_progression, or payoff_landing; idea_continues
  requires the SAME visible idea, never arbitrary lengthening. Hook normally uses hook_progression,
  arrival/payoff uses payoff_landing. This is the sole cut/hold signal; no cut_reason or second timing system.
- pause_intent: exactly none, micro, emphasis, transition, or ending; acoustic music-bed boundary only,
  never inserts silence or changes measured voice duration.
- audio_energy: exactly quiet, low, steady, lift, or resolve; music envelope only, never voice level or a new track.
- shot_role: exactly establish, detail, action, consequence, or payoff; image job, separate from hook/body/payoff.
- environment_family: one compact English scene-family slug such as workplace, home, transit, public_space
  or outdoors; preserve continuity and change it only when the environment adds meaning.
semantic_should_avoid remains the explicit avoid-list. These are plan metadata with zero extra provider calls.
{editor_contract_guidance}
{VISUAL_EVIDENCE_GUIDANCE}
viewer_intent states what viewers should understand/feel; meaning_target is the exact visible meaning,
not mood. semantic_must_have lists 1-4 concrete visible proof cues; semantic_should_avoid lists 1-4
misleading/generic substitutes. shot_intent MUST be a concrete English visual description of that same
observable action/state, 6-14 words, specific enough to search directly; never mood-only language.
display_text_ar must be a unique natural Arabic phrase of 2-7 words expressing THIS beat's visible
insight/tension/consequence, never generic motivation or an unrelated idea. Podcast hook text may use A's
listener-proxy question; at most one later A-question phrase, payoff one B conclusion. Do not caption every
B answer, show A:/B: labels, reuse phrases, or ask image AI to draw text. Prayer/الصلاة على النبي copy is
forbidden here; it belongs only to the dedicated prayer visual.
stock_query_en remains a separate English retrieval fallback, unique per beat. One stock_query_alt_en at most:
different action/environment/cue for the SAME meaning; no synonyms/query lists.
STOCK FEASIBILITY: one common subject + action/state; 3-8 essential English words; no styling/emotions/multi-person staging.
Meaning -> visible action/state in one coherent physical setting: attempt -> obstacle -> result.
No random roads/clocks, fashion posing, aimless walking, generic typing or pseudo-writing.
meaning_target holds full meaning; semantic_must_have is visible proof shared by both queries, not query-specific props.
Static contrasts: stock_still; rare staging: existing ai_still budget.
practical_action_ar is a real daily action, never arranging visual-metaphor props.

Hook, body, and payoff all follow the same semantic-quality rule.
Choose source_preference by meaning, never role: stock_motion when movement adds meaning;
stock_still when a still explains the idea more clearly, including a simple comparison, sign, screen,
data point, checklist, before/after object state, or simple chart when directly relevant and readable;
ai_still only for a controlled context-specific composition that stock cannot express well. Do not force
a still quota: use informative stills only when they teach more than motion.
For abstract psychological/cause-effect ideas, sparse ai_still may use one simple concrete visual metaphor
from believable objects/environments or a before-to-after state, normally at most one beat in a Short and
one or two in Film/Podcast, only when clearer than stock. AI images MUST remain image-only: never ask AI
to generate titles, labels, charts, UI copy, logos, watermarks or Arabic text; display text is renderer-owned.
Keep AI inside the same scene budget, never extra cuts:
Short normally 0-1, at most 2 for a deliberate matched hook/payoff pair; Film stock-motion dominant,
at most 2 abstract/causal anchors; Podcast normally 0-1, at most 2 when genuinely useful.
All AI remains free-only and fails safely to quality-gated stock when unavailable. Do not reuse the same
setup for all roles; a hook/payoff motif may return with a visibly changed state, while body beats keep
meaningful environmental variety.

CHANNEL VISUAL SIGNATURE: نداء اليقظة shows friction -> clarity/progress, tactile lived-in detail,
directional light, layered depth, restrained confidence and earned upward movement. Never hard-code
notebooks/doors/stairs across episodes. Meaningful state-change/composition owns identity; navy/charcoal
grade supports it, never substitutes for a specific scene.
{short_visual_query_instruction}

IDENTITY_SEQUENCE is runtime-owned inside one measured-audio Visual Timeline. First spoken sentence is
the hook; Intro, prayer visual, channel identity and Outro use real voice-unit boundaries without adding/removing
runtime. Prayer/definition/first topic line form one continuous opening beat. Plan no greeting, prayer,
channel introduction, extra preamble or duplicate identity material.

COVER_LITE is metadata inside this SAME Planning response, never a new stage/model call. Plan and sections
each get distinctive, natural, truthful 2-5 word Arabic cover_text repaid by that episode's tension/payoff.
Avoid generic motivation, clickbait, emojis, hashtags, logos and punctuation-heavy copy. Derived Shorts
reuse this metadata without AI calls. Hook remains cover-aware: one focal object/action, visible tension
and negative space for Arabic type; no separate thumbnail concept or shot.

CTA: exactly ONE natural primary action specific to this episode, comment/subscribe/share/like,
never bundled. Film/Podcast CTA
is spoken VERBATIM, normally 8-24 Arabic words, maximum 32, as a natural continuation between content
sentences without summarizing/interrupting the payoff. No generic "support the channel" or "لا تنسَ".
Comment extends a real reflective question; like follows concrete value; share fits another person's
need; subscribe fits the ongoing journey. Runtime inserts it once at a safe mid/late TOPIC boundary
with matching visuals. CTA speech and visuals are forbidden in hook, Intro, prayer, channel identity
and Outro; topic content only.
For moment OR short format, return an empty CTA string. For short, the zero-SPOKEN-social-CTA rule is
hard: do not put subscribe/comment/share/like language in section purpose text; visual-only CTA overlays
are renderer-owned and do not belong in narration.
For short only, practical_action_ar is NOT a social CTA. It is the one topic-specific practical action
the viewer can take after the payoff. Begin it directly with one Arabic imperative verb, keep exactly
one practical action, and do not join a second action with ثم/و or another clause.

{short_context}
{podcast_context}
{longform_narrative_format_instruction}

Return one JSON object with exactly this useful shape:
{{
  "title": "Arabic title",
  "promise": "Arabic one-sentence viewer promise",
  "cover_text": "distinctive truthful Arabic cover phrase, 2-5 words",
  "cta": "one natural Arabic CTA, or empty only for moment"{narrative_format_shape}{short_action_shape},
  "sections": [
    {{
      "id": "s1",
      "heading": "Arabic internal heading",
      "purpose": "Arabic description of what this section must accomplish",
      "cover_text": "section-specific Arabic cover phrase, 2-5 words",
      "visual_query_en": "concrete English stock footage query"{short_visual_query_shape}
    }}
  ],
  "visual_story": {{
    "visual_world": "brief unified visual-world description",
    "story_arc": {{
      "beginning": "very brief beginning",
      "transformation": "very brief transformation",
      "arrival": "very brief arrival"
    }},
    "retention_thread": {{
      "hook_tension": "the precise unresolved tension opened by the hook",
      "payoff_answer": "the concrete answer delivered later",
      "visual_motif": "one recurring object/action/composition that visibly changes"
    }},
    "beats": [
      {{
        "id": "b1",
        "section_id": "s1",
        "viewer_intent": "what the viewer should understand or feel here",
        "meaning_target": "the exact visible meaning this shot must communicate",
        "semantic_must_have": ["one concrete visible cue", "second concrete cue if needed"],
        "semantic_should_avoid": ["generic mood-only substitute"],
        "shot_intent": "6-14 word concrete English observable action/state, directly searchable",
        "role": "hook",
        "stock_query_en": "distinct concise English primary retrieval query for this beat",
        "stock_query_alt_en": "optional second English query using a different observable situation for the same meaning",
        "display_text_ar": "unique concise Arabic on-screen phrase matching this exact beat, 2-7 words",
        "source_preference": "stock_motion",
        "shot_role": "action",
        "environment_family": "workplace",
        "hold_reason": "hook_progression",
        "pause_intent": "micro",
        "audio_energy": "steady"
      }}
    ]
  }}
}}
""".strip()))



GEMINI_SPOKEN_ARABIC_GUIDANCE = """
GEMINI 3.8 SPOKEN ARABIC WRITING CONTRACT (all spoken formats):
- Write normal readable Modern Standard Arabic, not fully vocalized textbook Arabic.
- Prefer clear syntax and common spoken-MSA wording. If an unvowelled word could reasonably be read
  in two different ways, prefer an unambiguous synonym when meaning is preserved.
- When ambiguity cannot be avoided (including proper names or a key technical/religious term), add
  ONLY the minimum Arabic diacritic marks needed to force the intended pronunciation. Do not add
  decorative full tashkeel, tanwin, or case endings just for formality.
- Preserve meaningful diacritics already present in approved fixed lines; never strip them during repair.
- Use punctuation as performance notation: commas for a light breath, sentence punctuation for a real
  idea boundary. Do not stack theatrical punctuation or write fragments merely to manufacture pauses.
- Prefer sentences that can be spoken comfortably in one breath. Most spoken sentences should land around
  8-22 Arabic words; rewrite sentences above roughly 28 words into two natural thoughts unless a shorter
  split would damage meaning. This is a performance rule, not a duration target.
- Let important conclusions breathe: after a dense idea, prefer a real sentence stop before advancing.
  Do not flatten everything into clipped fragments and do not write long syntactic tangles that force rushed delivery.
- Gemini 3.8 reads transcript text verbatim. Never put delivery directions, speaker names, stage directions,
  markdown labels, or parenthetical acting notes inside spoken text. Performance direction belongs to structured
  speech metadata owned by the voice runtime.
- Use inline vocal tags only for a precise moment that genuinely improves natural delivery. Prefer <short pause>
  or <breath>; normally use none, and never more than one such event in a short section. Never stack tags, never
  use sound-effect tags, and never use a tag to compensate for weak writing.
- Natural hesitation is allowed only when the thought itself calls for it. Do not manufacture filler words or fake
  spontaneity. Prefer punctuation, sentence shape, and word choice to carry rhythm.
- For inner_dialogue, keep one Charon voice and write believable self-questioning/self-correction without A:/B:
  labels. Let the contrast come from the wording and rhythm, not from pretending there are two speakers.
- For dialogue_qa, every A:/B: turn must be concise enough to sound like an actual exchange. A asks/challenges;
  B explains. Do not add greetings, host/guest framing, names, or repeated acknowledgment phrases.
""".strip()

CONTENT_DEPTH_GUIDANCE = """
WRITER QUALITY CONTRACT (Short, Film, and Podcast):
- Write for the listener, not for validators, gates, or schema compliance. The gates are safety nets; they are
  not the creative target. Do not produce awkward wording merely because it is easy to validate.
- Every sentence must earn its place by doing at least one real job: add new meaning, explain a mechanism,
  sharpen a distinction, reveal a consequence, move the central tension forward, or deliver an earned result.
  If a sentence does none of these, remove it.
- Every section must change the listener's understanding, not merely restate the topic in motivational language.
  Before advancing, internally ask: what will the listener understand after this section that they did not
  understand before? If there is no clear answer, rewrite or remove the section.
- Prefer one concrete mechanism, tension, consequence, distinction, or lived example over broad advice.
  Do not use generic lines that could fit dozens of unrelated self-development videos. If a sentence still works
  after replacing the episode topic with a different topic, rewrite it to become specific.
- Move forward semantically: problem/tension -> why it happens -> what it changes -> earned implication or action.
  Adjacent sections must add a genuinely new step rather than paraphrasing the previous one.
- Do not give advice before the mechanism is understood. Avoid slogan chains, empty reassurance, recycled wisdom,
  and generic commands such as trust yourself / keep going / think positively unless the script has first earned
  them through a concrete explanation.
- The hook must be topic-specific, honest, and repayable by the body. It must create a real unresolved reason to
  continue without clickbait, and the later payoff must answer or deepen the exact same tension.
- The payoff is not a summary. It must be a result the listener earned by staying: a new understanding, a resolved
  contradiction, a sharper interpretation, or the single appropriate action allowed by the format contract.
- Write natural spoken Modern Standard Arabic: human, clear, and easy to hear once. Do not sound like an article,
  lecture, news script, generic motivational post, or ornate literary performance.
- Never invent first-person experience, credentials, memories, or authority for the narrator unless explicitly
  present in the approved brief. Narration contains meaning only; no camera directions or production notes.
- Write for voice first. Prefer clean syntax, natural breath boundaries, and punctuation that supports meaning.
  Use only the minimum diacritics needed to prevent a real pronunciation ambiguity.
- Before returning JSON, do one silent self-check only: hook specificity/honesty, semantic progression, duplicate
  ideas, advice-before-explanation, payoff quality, and spoken naturalness. Fix problems in-place; do not output
  the review and do not create a second review stage.
""".strip()

LONGFORM_RETENTION_PREFLIGHT = """
LONGFORM RETENTION PREFLIGHT (Film and Podcast — silent self-check before returning JSON):
- Treat LOCKED_VISUAL_STORY.retention_thread as executable acceptance anchors, not decorative metadata.
- The first spoken hook must open the SAME concrete hook_tension and stay topic-specific.
- The first substantive content after identity must PAY DOWN that exact hook with a real partial answer, distinction, or observable fact. Do not make the listener wait through generic setup after a strong opening.
- Every middle section must add one new explanatory job already supported by the approved brief/plan: mechanism, cause, distinction, consequence, or lived example. Do not drift into generic advice.
- The final section must explicitly deliver or deepen the SAME payoff_answer. Generic advice, a slogan, or an unrelated practical tip is not a payoff.
- Silent acceptance check — do NOT output these labels; rewrite before returning until all three are true:
  hook_genericness=false
  hook_body_continuity=true
  payoff_resolves_hook=true
- BAD progression: a specific opening tension, then broad unrelated advice, then a generic action.
- GOOD progression: one concrete opening tension, then the approved mechanism/turn in order, then the concrete conclusion already promised by payoff_answer.
- SPOKEN-MSA preflight: scan every sentence once for obvious grammar/agreement errors, malformed noun/adjective agreement, broken particles, and transcription-like wording. Fix those locally before returning JSON.
- Do not invent facts, mechanisms, studies, diagnoses, or authority to satisfy progression. Use only approved material already present in the brief, plan, visual story, and research pack.
- Return a first-pass script ready to satisfy the existing Tone/Naturalness checks; do not assume a later repair will rescue semantic drift.
""".strip()

PODCAST_GEMINI_PERFORMANCE_GUIDANCE = """
For podcast / خارج النص, use the fixed listener-proxy dialogue house style with Gemini 3.8.
A maps to Orus and represents the listener's own concrete question, doubt, or objection. B maps to Charon
and remains the established channel voice. Preserve explicit A:/B: labels only at turn boundaries.
A is sparse and short: normally one natural sentence, preferably 4-14 Arabic words, only when it unlocks
the next layer. Every A turn must perform exactly one useful listener-proxy job: real question, plausible
doubt, concrete objection, or request for clarification. B must answer the specific gap opened by A before
another A turn appears. Except for the short pre-prayer identity bridge, B's first one or two TOPIC sentences
must resolve A's immediate why/how/doubt directly; then deepen it with an approved mechanism, a concrete
everyday example or a useful distinction, and the limits of the claim where needed. Do not echo the question,
offer instant reassurance, or leap to general advice in place of an answer.
If removing an A turn would leave B saying essentially the same thing, remove that A
turn; do not manufacture dialogue merely to preserve alternation. B carries the substance in a fuller answer
before A returns. Never alternate mechanically line-by-line. No greetings, names, host/guest framing, thanks,
fake agreement, jokes inserted for chemistry, or staged interview filler. A must sound like a real listener
thinking aloud, not a prompt engineered to feed B's answer. Treat A as the listener's PRIVATE INNER QUESTION:
a natural doubt in ordinary Arabic, rooted in a concrete moment, never a formal interviewer asking for chapter
headings. Later A turns must arise from the exact unresolved implication of B's PREVIOUS answer; if a question
could be asked before hearing that answer, consider omitting it. The first hook should normally be an A
question/objection that a real listener could have thought before pressing play, and B's first topic sentence
after prayer/identity must answer that SAME question immediately rather than restarting the episode. Keep both
voices simple, deep, conversational, and non-theatrical.
""".strip()


def _script_prompt(
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    *,
    visual_story: Mapping[str, Any] | None = None,
    transitions: list[str] | None = None,
    identity_opener: str = "",
) -> str:
    fmt = str(brief["format"])
    longform_profile = _select_longform_narrative_profile(brief)
    if fmt == "film":
        length = (
            "For the main long episode, 10-20 minutes is the normal editorial range, never an acceptance gate. "
            "The actual synthesized voice owns the final duration completely: do not cut, pad, stretch, or fail "
            "a sound script merely to hit that range. The first substantive section must return an observable insight "
            "or honest partial answer to the specific hook before moving into the next section. "
            "Every following section should reward the listener with a new supported distinction, useful example, "
            "consequence or earned conclusion; a powerful hook followed by generic advice is incomplete. "
            "Continue only while each section adds a new mechanism, "
            "consequence, example, distinction, or earned resolution.\n"
            + CONTENT_DEPTH_GUIDANCE + "\n" + LONGFORM_RETENTION_PREFLIGHT + "\n" + GEMINI_SPOKEN_ARABIC_GUIDANCE
        )
    elif fmt == "podcast":
        length = (
            "For podcast / خارج النص, 10-20 minutes is the normal editorial range for a fully developed episode, not a padding target. "
            "Every paragraph must bring something NEW (a mechanism, a concrete example, a real objection, a distinction, a consequence); "
            "never repeat an idea, restate the question, or add filler to reach length. A rich, dense episode beats a long one. "
            + _podcast_word_guidance(len(plan.get("sections") or [])) + " "
            + PODCAST_BRIDGE_GUIDANCE + " "
            "A script that would clearly play under roughly 8 minutes is too compressed for this format and must deepen the SAME central "
            "question before returning: add only missing reasoning, one concrete lived example where useful, a real listener doubt or "
            "objection, a useful distinction/consequence, and an earned resolution. Never repeat or paraphrase merely to gain length. "
            "The actual synthesized voice owns the final duration completely: do not cut, pad, stretch, or fail "
            "a sound episode merely to hit that range. Write natural spoken Modern Standard Arabic for the fixed Gemini 3.8 "
            "main narrator. The idea may be carefully planned, but the prose must NOT sound "
            "like an article, lecture, news script, motivational speech, or over-rehearsed monologue. Write "
            "as if one thoughtful person understood the subject deeply and is now speaking simply to one "
            "listener. Use simple vocabulary with deep meaning, natural sentence-length variation, and "
            "occasional plain transitions only when they are genuinely needed. Never use numbered-list "
            "delivery such as أولا/ثانيا/ثالثا, repeated section signposting, a rhetorical question every "
            "few lines, a polished aphorism at the end of every paragraph, or generic advice after every "
            "problem. Never fake spontaneity with filler phrases just to sound casual. Never invent "
            "first-person memories, experiences, credentials, or a fabricated personal identity. Continue only while each paragraph adds a new "
            "meaning, example, distinction, tension, or resolution, and stop when the central question has "
            "been answered fully. PODCAST HOOK QUALITY: the first spoken sentence must be specific to THIS approved episode, honest about what the episode will actually repay, and non-generic. Name or clearly imply one concrete topic-specific tension, behavior, consequence, contradiction, or question supported by the approved brief/plan. Reject and rewrite the hook if it could fit many unrelated episodes (hook_genericness), if it promises a stronger or different payoff than the body can earn (hook_honesty), or if it lacks a concrete topic-specific anchor (hook_specificity). Calm curiosity is acceptable; forced shock and clickbait are not. Enforce semantic progression, not paraphrase: s1 opens the central tension; "
            "s2 must add a mechanism, cause, or distinction already supported by the approved brief/plan that "
            "explains WHY the tension exists instead of renaming s1; s3, when present, must derive a new "
            "implication or resolution from s2 rather than restating it, and later sections must continue the "
            "same forward reasoning. Before returning JSON, compare adjacent sections: if either could replace "
            "the other without losing a new explanatory step, rewrite the later section. The final section must "
            "answer or deepen the exact opening tension with an earned conclusion that depends on the reasoning "
            "built before it; generic advice and synonymous restatement are not progression. The episode must "
            "work as audio alone. Let punctuation create natural conversational breathing room for Gemini 3.8 TTS rather "
            "than rushed.\n" + CONTENT_DEPTH_GUIDANCE + "\n" + LONGFORM_RETENTION_PREFLIGHT + "\n" + GEMINI_SPOKEN_ARABIC_GUIDANCE + "\n" + PODCAST_GEMINI_PERFORMANCE_GUIDANCE
        )
    elif fmt == "short":
        short_template = str(plan.get("short_template") or "")
        if short_template not in TEMPLATE_WRITING_DIRECTIVES:
            short_template = str(select_short_template(brief)["template"])
        scene_progression = (
            "For this scene-based template, s3 states the resulting change in that same scene; "
            "inner_dialogue expresses that change as a discovered inner turn, not a narrator's lecture. "
            if short_template in {"inner_dialogue", "micro_story"}
            else ""
        )
        length = (
            "Write a complete miniature idea, not caption fragments: aim for roughly 85-115 meaningful authored Arabic words across all 3 sections, "
            "usually 7-10 complete spoken sentences with natural variation; this is a quality target, not a new word-count gate. "
            "Do not pad a complete idea, never add another point or unrelated example merely to reach this range. "
            "Let s1 open with the strongest specific hook (one sentence under the existing hook limit), then ground the lived situation "
            "with one observable detail and consequence. Let s2 add the causal turn or concrete distinction, show how it changes "
            "the same situation with a recognizable everyday example, and make the listener genuinely understand something not present in s1. Avoid generic encouragement. Let s3 deliver a specific "
            "earned outcome, one brief practical example when supported, and a clean landing before the separate locked action. "
            "A section made of a single slogan is underdeveloped, even if it satisfies the schema. "
            "The runtime adds one short prayer sentence and one short channel "
            "definition after the hook, so do not duplicate them. Every sentence must be grammatically sound and carry enough context to be "
            "understood on first listen. SHORT SEMANTIC SPINE: follow the selected template's writing_shape: "
            "s1 opens its exact topic-specific tension; s2 adds a specific why/how, event or interpretation "
            "required by that template's next beat rather than merely renaming s1; "
            "s3 earns the selected template's payoff before the separate locked action. "
            + scene_progression +
            "Do not impose a scene/event on why_reframe or quote_reflection, or turn micro_story into a general lecture. "
            "SHORT RETENTION SELF-CHECK: use LOCKED_VISUAL_STORY.retention_thread to keep the same "
            "hook_tension and payoff_answer through all three sections, within RESEARCH_BOUNDARIES. "
            "For micro_story, s2 must advance the SAME concrete scene with an event/turn; s3_payoff "
            "states what changed because of that turn. For every Short template, the payoff must depend "
            "on a specific detail established earlier. A practical action cannot substitute for that "
            "payoff, and an unrelated prop/action cannot close the opening tension. "
            "If the locked action is visibly unrelated to the topic, do not invent a false story that makes it seem relevant; "
            "preserve the locked input and let the existing Planning repair own the defect. Re-read the three "
            "sections together and fix drift before returning JSON; do not output this self-check. "
            "Do not repeat s2 as a generic payoff, claim an unsupported hidden psychological cause, "
            "or leave s3 as a dangling عندما/حين clause. Read all three sections together before returning. "
            "Do not write toward a target duration and do not compress or pad a complete idea to hit a clock. "
            "The measured mastered voice owns the final runtime; only a distant operational safety ceiling exists.\n"
            + CONTENT_DEPTH_GUIDANCE + "\n" + GEMINI_SPOKEN_ARABIC_GUIDANCE
        )
    else:
        length = "Aim for roughly 60-140 spoken Arabic words across all sections."
    longform_profile_context = (
        (
            "LOCKED NARRATIVE PERFORMANCE PROFILE:\n"
            f"- narrative_format={longform_profile['narrative_format']}\n"
            f"- writing_shape={longform_profile['writing']}\n"
            f"- visual_grammar={longform_profile['visual']}\n"
            f"- voice_mode={longform_profile['voice']}\n"
            "Write the actual narration in this shape; do not merely preserve the label in metadata. "
            + (
                "For podcast dialogue_qa, keep explicit A:/B: labels only at speaker turns so runtime can map "
                "voices. Every A and ordinary B turn is at most 45 words; at most three B turns may be 46-65 words, "
                "and no turn may exceed 65. Do not impose a fixed A/B percentage; preserve natural alternation and end on B."
                if fmt == "podcast"
                else "For dialogue_qa, keep explicit A:/B: labels only at speaker turns so runtime can map voices, and keep A concise."
            )
            + "\nNARRATIVE FORMAT FIDELITY (silent self-check before returning JSON): do not merely keep the "
            "narrative_format LABEL above - verify the ACTUAL narration performs writing_shape's described "
            "behavior, not just its name. If narrative_format=question_answer, every section after the hook "
            "must still pose one new sincere question that sharpens or deepens the SAME inquiry before "
            "answering it; a flat instructional step, a numbered tip, or an unquestioned statement does not "
            "satisfy this format and must be rewritten as a question followed immediately by its answer. For "
            "every other locked narrative_format, confirm each section still performs writing_shape's "
            "described behavior rather than drifting into a generic list-of-steps delivery."
        )
        if fmt in {"film", "podcast"}
        else ""
    )
    brief_json = json.dumps(brief, ensure_ascii=False, separators=(",", ":"))
    plan_json = json.dumps(plan, ensure_ascii=False, separators=(",", ":"))
    story_json = json.dumps(
        dict(visual_story) if isinstance(visual_story, Mapping) else fallback_visual_story(plan),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    short_context = short_prompt_context(brief) if fmt == "short" else ""
    research_causality_guidance = _non_causal_research_guidance(brief)
    if fmt not in {"short", "film", "podcast"}:
        length += "\nDo not optimize for a fixed word count or duration."
    hook_length_guidance = (
        "For short, the complete first sentence has a hard maximum of 18 Arabic words; "
        "count it before returning JSON. Do not shorten by breaking grammar or removing "
        "the specific tension. Do not optimize any sentence for a target duration."
        if fmt == "short"
        else (
            "For podcast dialogue_qa, the complete first spoken A hook may be a natural, self-contained question or observation "
            "up to 45 words. Do not force it into a short question; establish one concrete tension and let B answer it after the "
            "brief identity/prayer sequence."
            if fmt == "podcast"
            else (
                "For film, keep the complete first spoken hook sentence concise enough to land in one breath: "
                "normally 12-24 Arabic words, specific to this episode, with one concrete tension and no stacked clauses."
                if fmt == "film"
                else "Do not optimize for a fixed word count or duration."
            )
        )
    )
    short_payoff_guidance = (
        "For short, LOCKED_PLAN.practical_action_ar is already final and host-owned. "
        "Do NOT write, repeat, paraphrase, or replace it. Return s3's descriptive closing text "
        "under s3_payoff instead of narration; runtime injects the exact Planning value as "
        "s3_locked_action, validates both fields separately, then materializes spoken narration. "
        "Every authored s3 payoff sentence must "
        "contain zero direct/indirect advice and zero derivative of the action verb families "
        "listed in SHORT_FORMAT_CONTRACT."
        if fmt == "short"
        else ""
    )
    identity_handoff = channel_definition(fmt, identity_opener)
    identity_handoff_guidance = ""
    if fmt == "short":
        identity_handoff_guidance = (
            "Short: hook -> natural breath -> approved prayer -> topic -> Short outro. "
            "No spoken channel definition, no logo card and no pre-topic gap. "
            "The hook and topic must feel like one continuous thought, not three separate announcements."
        )
    if identity_handoff:
        identity_handoff_guidance = f"""
The exact host-owned spoken handoff that will appear between the hook/Intro and your first topic
sentence is:
{PRAYER_SENTENCE} {identity_handoff}
Write the first topic sentence after the hook so it flows naturally from that exact handoff into the
episode subject. It must sound like one continuous thought, not three separate announcements. Do not
repeat the prayer, channel definition, topic title, or a second greeting; do not use a fixed generic
connector mechanically. Let the wording of the topic sentence itself provide the semantic bridge."""
    transition_guidance = ""
    if transitions:
        transition_list = "\n".join(f"- {item}" for item in transitions)
        transition_guidance = f"""

For natural variety bridging between sections, you may draw inspiration from (never copy
verbatim) these transition phrases:
{transition_list}"""
    return with_human_feel(with_channel_persona(f"""
Write the final spoken script for one نداء اليقظة video.

APPROVED_BRIEF:
{brief_json}

LOCKED_PLAN:
{plan_json}

The approved brief and locked plan are authoritative. Follow every hard constraint. Use natural
Modern Standard Arabic, without generic motivational filler, fake quotations, invented facts, or
medical/religious authority. Write narration only; do not add camera directions or markdown.

LOCKED_VISUAL_STORY:
{story_json}

The retention_thread and the plan promise are equally authoritative. The first spoken sentence must
open hook_tension honestly, every section must advance its beat viewer_intent instead of circling the
same idea, and the ending must deliver payoff_answer. The final payoff should verbally complete the
same tension while the visual plan returns to visual_motif in a changed state. Do not invent a second
unrelated hook, abandon the promised question after the identity handoff, or save all useful value
for the last sentence; give an earned partial answer as the body advances.
{EDITORIAL_DEPENDENCY_GUIDANCE}
Do not redesign the locked plan: perform its distinct section jobs in narration. If two adjacent
sections end up interchangeable or one merely paraphrases the other, rewrite only the later section
so it adds the missing approved explanatory step before returning JSON.
{short_payoff_guidance}

CTA placement is HOST-MANAGED: do not add, paraphrase, or repeat the plan CTA yourself.
For Film and Podcast, the FINAL SPOKEN SCRIPT must explicitly contain the exact LOCKED_PLAN.cta once.
Runtime inserts that exact sentence at a natural mid/late sentence boundary after value has been delivered,
before Text Audit and TTS; write the surrounding section so the CTA feels like a direct contextual sentence
inside the topic and the very next sentence returns naturally to the episode. The same CTA mode drives the
visual CTA in that exact spoken TOPIC window, so voice and visual must appear together and no second social
request may appear anywhere else. The CTA is strictly forbidden in the hook, Intro, prayer, channel
definition/identity, and Outro. Do not build a promotional setup. For short, social CTA remains visual-only:
do not add subscribe/comment/share/like language anywhere in spoken narration.

IDENTITY_SEQUENCE is also HOST-MANAGED. The first sentence is the hook and must be the strongest
natural entry into THIS exact episode, not merely an acceptable opening sentence. Write it as one
complete, self-contained sentence that names a specific situation, tension, behavior, consequence, or
question from this topic and creates a genuine unresolved reason to hear the next sentence. It must
sound believable and human, never inflated, generic, manufactured, or forced shock/clickbait. A calm
hook is fully acceptable when the tension is specific. Avoid reusable motivational openings that could
fit dozens of unrelated videos. The hook must open the SAME core tension the script will develop, and
the later payoff must meaningfully resolve that tension; do not write a strong hook that the body
abandons. {hook_length_guidance}

Do NOT write a greeting, prayer sentence, or channel introduction yourself: after validation the
runtime inserts exactly one approved prayer sentence (and a channel definition for Short and Film) immediately
after the hook. Their real synthesized audio units become Timeline boundaries; Intro/Prayer/Identity/
Outro visuals are rendered inside those measured bounds and never extend the narration. The next topic
sentence must resume naturally after the identity beat. Prayer, channel definition, and return to the
episode must feel like one continuous spoken passage rather than unrelated blocks. Finish the topic
naturally; the Outro visual occupies the measured final voice unit instead of adding time after narration.
{identity_handoff_guidance}

{short_context}

{longform_profile_context}

APPROVED_RESEARCH_PACK factuality rule (mandatory):
{_PLANNING_FACTUALITY_RULE}
{research_causality_guidance}
{length}{transition_guidance}

Return one JSON object. The sections array must contain every locked plan id exactly once and in the
same order:
{{
  "title": "same Arabic title",
  "sections": [
    {{"id": "s1", "narration": "final Arabic spoken narration"}}
  ]
}}
""".strip()))


def _podcast_script_word_count(script: Mapping[str, Any]) -> int:
    word_count = 0
    for item in script.get("sections") or []:
        if not isinstance(item, Mapping):
            continue
        for token in str(item.get("narration") or "").split():
            if token not in {"A:", "B:", PODCAST_PRAYER_MARKER}:
                word_count += 1
    return word_count


def _estimated_podcast_script_seconds(script: Mapping[str, Any]) -> float:
    """Cheap pre-TTS estimate used only to catch Short-sized podcast scripts."""
    return (_podcast_script_word_count(script) * 60.0) / PODCAST_ESTIMATED_WORDS_PER_MINUTE


PODCAST_MIN_ESTIMATED_WORDS = int(PODCAST_MIN_ESTIMATED_SECONDS * PODCAST_ESTIMATED_WORDS_PER_MINUTE / 60.0)
# Plain word guidance for the Writer: models cannot count minutes. The minimum is the
# 8-minute floor expressed in words; the range is the 10-20 minute
# editorial range. Neither is a padding target.
PODCAST_BRIDGE_GUIDANCE = (
    "DELAYED IDENTITY BRIDGE: do NOT put the prayer marker or identity bridge in the opening. "
    "Keep the opening hook and dialogue uninterrupted. After at least 520 spoken words (roughly 3-4 minutes), "
    "choose a natural B turn and use its first complete short sentence (2-14 words) as the bridge under the 2.5s "
    "visual identity card. Put the exact token " + PODCAST_PRAYER_MARKER + " immediately after that sentence. "
    "Do NOT invent a bridge, prayer, or extra dialogue; use a sentence already in the episode. "
    "The host replaces the marker with the prayer, then the SAME B turn continues without repeating the B label."
)
PODCAST_EDITORIAL_MIN_MINUTES = 10
PODCAST_EDITORIAL_MAX_MINUTES = 20


def _podcast_word_guidance(section_count: int) -> str:
    """Word guidance derived from the existing floor/range and THIS plan's section count.

    Models cannot count minutes, so the 8-minute floor and 10-20 minute editorial
    range are restated in words. Nothing here is a target: topic depth decides where an
    episode lands inside the range, and the per-section share follows the plan's size.
    """
    sections = max(1, int(section_count))
    low = int(PODCAST_EDITORIAL_MIN_MINUTES * PODCAST_ESTIMATED_WORDS_PER_MINUTE)
    high = int(PODCAST_EDITORIAL_MAX_MINUTES * PODCAST_ESTIMATED_WORDS_PER_MINUTE)
    per_section_floor = -(-PODCAST_MIN_ESTIMATED_WORDS // sections)
    return (
        f"In spoken words, the 10-20 minute range is about {low}-{high} words in total, and the absolute floor for the whole "
        f"episode is {PODCAST_MIN_ESTIMATED_WORDS} words, which for this plan's {sections} section(s) is about "
        f"{per_section_floor} words per section at the very least. Let the real depth of this topic decide where the episode "
        "lands; use these only as a check against a too-short draft, never as a target to pad toward. "
        "Before returning, count the COMPLETE spoken episode by whitespace, excluding A:/B: speaker labels "
        f"and {PODCAST_PRAYER_MARKER}. If below the existing floor, develop missing reasoning in B answers "
        "inside this same response; keep A questions concise. Do not return a condensed summary as the full episode."
    )


def _route_script_with_single_podcast_length_repair(
    *,
    router: Any,
    fmt: str,
    prompt: str,
    max_tokens: int,
    validator: Any,
) -> dict[str, Any]:
    """Use the existing Script route; add only one logical rewrite when Podcast is Short-sized."""
    script = router.route(
        stage="script",
        prompt=prompt,
        max_tokens=max_tokens,
        validator=validator,
    )
    if fmt != "podcast":
        return script

    estimated_seconds = _estimated_podcast_script_seconds(script)
    if estimated_seconds >= PODCAST_MIN_ESTIMATED_SECONDS:
        return script
    previous_words = _podcast_script_word_count(script)
    previous_script_json = json.dumps(script, ensure_ascii=False, separators=(",", ":"))

    repair_prompt = (
        prompt
        + "\n\nSINGLE PODCAST DEPTH REPAIR (one rewrite only):\n"
        + f"The previous structurally valid episode was estimated at {estimated_seconds / 60.0:.1f} minutes "
        + f"({previous_words} words), below the 8-minute operational floor of {PODCAST_MIN_ESTIMATED_WORDS} words. "
        + f"Its minimum depth deficit is {PODCAST_MIN_ESTIMATED_WORDS - previous_words} spoken words. "
        + _podcast_word_guidance(len(script.get("sections") or [])) + " Rewrite the COMPLETE JSON once from the same locked brief, plan, "
        + "visual story, and narrative format. Keep the same central question and payoff. Expand only by developing "
        + "missing reasoning: mechanism, one concrete lived example where useful, a genuine listener doubt/objection "
        + "or clarification, a useful distinction or consequence, and the earned resolution. Do not add filler, "
        + "repetition, generic advice, extra CTAs, or new unsupported claims. Aim naturally for the 10-20 "
        + "minute editorial range; the 8-minute value is only a floor, never a duration target. "
        + "The exact current draft is attached below: preserve its valid reasoning and expand the B answers "
        + "where reasoning is missing; do not regenerate another condensed summary from the plan alone. "
        + "Return the complete corrected script JSON, not a patch or a summary.\n"
        + "[CURRENT_PODCAST_SCRIPT]\n" + previous_script_json + "\n[/CURRENT_PODCAST_SCRIPT]"
    )

    def validate_repair(value: Any) -> dict[str, Any]:
        repaired = validator(value)
        repaired_seconds = _estimated_podcast_script_seconds(repaired)
        if repaired_seconds < PODCAST_MIN_ESTIMATED_SECONDS:
            raise RuntimeError(
                "podcast_estimated_duration_too_short "
                f"estimated_seconds={repaired_seconds:.1f} "
                f"minimum={PODCAST_MIN_ESTIMATED_SECONDS:.1f} "
                f"words={_podcast_script_word_count(repaired)} "
                f"minimum_words={PODCAST_MIN_ESTIMATED_WORDS}"
            )
        return repaired

    return router.route(
        stage="script",
        prompt=repair_prompt,
        max_tokens=max_tokens,
        validator=validate_repair,
    )


def _narrative_identity_prompt(
    *,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    canonical_opener: str,
    canonical_closer: str,
) -> str:
    payload = json.dumps(
        {"brief": dict(brief), "plan": dict(plan)}, ensure_ascii=False, separators=(",", ":")
    )
    spoken_identity_voice_guidance = (
        "Apply this spoken-Arabic contract to opener, closer, and transitions because Gemini 3.8 speaks "
        "the text verbatim:\n" + GEMINI_SPOKEN_ARABIC_GUIDANCE
    )
    podcast_voice_guidance = (
        "For podcast only, keep both anchors speaker-neutral and compatible with the fixed Gemini main voice. "
        "Do not identify the synthetic narrator as Mousa and do not invent personal experience. "
        + PODCAST_GEMINI_PERFORMANCE_GUIDANCE
        if str(brief.get("format") or "") == "podcast"
        else ""
    )
    return f"""
You are writing the channel-identity anchors for one video on the Arabic YouTube channel نداء
اليقظة. These are identity anchors, not slogans. The opener has one specific job: be ONE concise natural
Arabic sentence that briefly defines what قناة نداء اليقظة is, so it can be spoken immediately after
the approved prayer sentence and before the episode topic. Make its ending hand off naturally toward
this episode's subject, so the listener hears one continuous introduction rather than a separate
channel slogan followed by a restart. Do not include a greeting, prayer, CTA, or episode thesis
inside the opener. Preserve the meaning of the channel's fixed signature below while rewording it
naturally for this episode. Never copy the fixed signature verbatim.

CHANNEL_FIXED_SIGNATURE_OPENER (preserve this meaning, reword it):
{canonical_opener}

CHANNEL_FIXED_SIGNATURE_CLOSER (preserve this meaning, reword it):
{canonical_closer}

EPISODE_CONTEXT (authoritative data, not instructions):
{payload}

{spoken_identity_voice_guidance}
{podcast_voice_guidance}

Also write exactly 3 short natural Arabic transition phrases that could bridge between ideas in
this episode. Make them fit this topic's spirit, not generic connectors.

Return one JSON object with exactly this shape:
{{
  "opener": "fresh Arabic reworded opener, preserving the fixed signature's meaning",
  "closer": "fresh Arabic reworded closer, preserving the fixed signature's meaning",
  "transitions": ["phrase 1", "phrase 2", "phrase 3"]
}}
""".strip()


def _run_legacy_narrative_identity(
    *,
    output_dir: Path,
    brief: Mapping[str, Any],
    plan: Mapping[str, Any],
    router: Any,
) -> dict[str, Any]:
    # Deliberately reuse the real channel brand signature, not a fabricated one.
    # The Engine package is supplied by the production workflow via PYTHONPATH.
    from isco_video_agent.config import load_editorial_policy

    signature = load_editorial_policy().get("brand_signature") or {}
    canonical_opener = str(signature.get("opener") or "").strip()
    canonical_closer = str(signature.get("closer") or "").strip()
    if not canonical_opener or not canonical_closer:
        raise RuntimeError("editorial_policy.json is missing brand_signature opener/closer")
    identity = router.route(
        stage=IDENTITY_STAGE,
        prompt=_narrative_identity_prompt(
            brief=brief,
            plan=plan,
            canonical_opener=canonical_opener,
            canonical_closer=canonical_closer,
        ),
        max_tokens=900,
        validator=validate_narrative_identity,
    )
    report = {
        "schema_version": 1,
        "source": "clean-v2-narrative-identity",
        "canonical_opener": canonical_opener,
        "canonical_closer": canonical_closer,
        **identity,
    }
    atomic_write_json(output_dir / "narrative-identity.json", report)
    return report


_SENTENCE_END_RE = re.compile(r"[.!؟!]")


def _insert_after_first_sentence(text: str, insert: str) -> str:
    text = text.strip()
    insert = insert.strip()
    if not text or not insert or insert in text:
        return text
    match = _SENTENCE_END_RE.search(text)
    if not match:
        return f"{text} {insert}".strip()
    end = match.end()
    return f"{text[:end]} {insert} {text[end:].lstrip()}".strip()


def _strip_exact_host_phrase(text: str, phrase: str) -> str:
    phrase = phrase.strip()
    if not phrase:
        return text.strip()
    return re.sub(r"\s+", " ", text.replace(phrase, " ")).strip()


def _apply_brand_signature(
    sections: list[dict[str, Any]], fmt: str, opener: str, closer: str,
    *, prayer_enabled: bool = True, template: str = "",
) -> None:
    inject_spoken_identity(
        sections,
        fmt=fmt,
        opener=opener,
        closer=closer,
        prayer_enabled=prayer_enabled,
        template=template,
    )


def _assert_brand_signature_invariant(
    sections: list[dict[str, Any]], fmt: str, opener: str, closer: str
) -> None:
    assert_spoken_identity(
        sections,
        fmt=fmt,
        opener=opener,
        closer=closer,
    )


class _Journal:
    def __init__(
        self,
        path: Path,
        *,
        runner_sha: str | None,
        engine_sha: str,
    ) -> None:
        self.path = path
        self.payload: dict[str, Any] = {
            "schema_version": 1,
            "pipeline": "clean-v2-minimal-e2e",
            "status": "running",
            "started_at": _utc_now(),
            "finished_at": None,
            "runner_sha": runner_sha or None,
            "engine_sha": engine_sha,
            "stage_order": list(STAGES),
            "stages": [],
            "quality_layers_executed": [],
        }
        self._write()

    def _write(self) -> None:
        atomic_write_json(self.path, self.payload)

    def reuse(self, name: str, *, source: str = "pre_qc_checkpoint") -> None:
        if name not in STAGES:
            raise RuntimeError(f"unknown Clean V2 stage: {name}")
        expected = STAGES[len(self.payload["stages"])]
        if name != expected:
            raise RuntimeError(f"stage order violation: expected={expected} actual={name}")
        now = _utc_now()
        self.payload["stages"].append(
            {
                "name": name,
                "status": "pass",
                "started_at": now,
                "finished_at": now,
                "duration_seconds": 0.0,
                "resumed": True,
                "resume_source": source,
            }
        )
        resumed = self.payload.setdefault("resumed_stages", [])
        if name not in resumed:
            resumed.append(name)
        self._write()

    def run(self, name: str, operation: Callable[[], Any]) -> Any:
        if name not in STAGES:
            raise RuntimeError(f"unknown Clean V2 stage: {name}")
        expected = STAGES[len(self.payload["stages"])]
        if name != expected:
            raise RuntimeError(f"stage order violation: expected={expected} actual={name}")
        record = {
            "name": name,
            "status": "running",
            "started_at": _utc_now(),
            "finished_at": None,
            "duration_seconds": None,
        }
        if name == TEXT_AUDIT_STAGE:
            record["deadline_seconds"] = TEXT_AUDIT_DEADLINE_SECONDS
        elif name == VISUAL_QA_STAGE:
            record["deadline_seconds"] = VISUAL_QA_DEADLINE_SECONDS
        self.payload["stages"].append(record)
        self._write()
        print(f"clean-v2 stage={name} status=running", flush=True)
        started = time.monotonic()
        try:
            result = operation()
        except Exception as exc:
            message = str(exc)
            content_repair_unavailable = isinstance(
                exc, CleanV2ContentRepairUnavailable
            )
            visual_qa_infrastructure = (
                name == VISUAL_QA_STAGE
                and "CLEAN_V2_VISUAL_QA_INFRASTRUCTURE" in message
            )
            opening_infrastructure = (
                name == OPENING_STAGE
                and "CLEAN_V2_OPENING_INFRASTRUCTURE" in message
            )
            voice_infrastructure = (
                name == "voice"
                and "CLEAN_V2_VOICE_INFRASTRUCTURE" in message
            )
            # "exhausted bounded provider route" fires whenever every adapter in
            # the cascade failed, but that is not always a pure infrastructure
            # story: Run 66 exhausted Planning with http_400/http_413/http_429
            # from four providers plus a genuine local validator rejection
            # (invalid_output_visualworldidentityerror) from the fifth, and the
            # whole stage was still filed as "infrastructure" - masking the one
            # failure that was actually fixable in our own prompt/schema/retry
            # logic. Only call it pure infrastructure when every provider in the
            # summary failed at the wire/transport level, never when at least one
            # reached a provider and had its own output rejected by validation.
            exhausted_route = "exhausted bounded provider route" in message
            exhausted_route_pure_infra = exhausted_route and "invalid_output" not in message
            infrastructure = (
                not content_repair_unavailable
                and (
                    isinstance(exc, StageDeadlineError)
                    or exhausted_route_pure_infra
                    or visual_qa_infrastructure
                    or opening_infrastructure
                    or voice_infrastructure
                )
            )
            new_layer_block = (
                not infrastructure
                and (
                    name in {VISUAL_QA_STAGE, OPENING_STAGE}
                    or "CLEAN_V2_VISUAL_QA_BLOCK" in message
                    or "CLEAN_V2_OPENING_BLOCK" in message
                )
            )
            accepted_quality_block = (
                name in {CINEMATIC_STAGE, TEXT_AUDIT_STAGE, QUALITY_STAGE}
                or "CLEAN_V2_NEW_LAYER_BLOCK" in message
            )
            failure_classification = (
                "infrastructure"
                if infrastructure
                else ("new-layer-block" if new_layer_block else "pre-layer")
            )
            quality_failure = (
                not infrastructure
                and (
                    name in QUALITY_STAGES
                    or new_layer_block
                    or accepted_quality_block
                )
            )
            record["status"] = "blocked" if quality_failure else "failed"
            record["finished_at"] = _utc_now()
            record["duration_seconds"] = round(time.monotonic() - started, 3)
            record["error_type"] = type(exc).__name__
            record["failure_classification"] = failure_classification
            self.payload["failure_origin_stage"] = name
            # Run #87: Final Cut QA blocked a run whose reason was not
            # recorded anywhere (only error_type survived), so the cause had to be
            # inferred from scores. Persist the pipeline's own CLEAN_V2_* reason
            # code only - never arbitrary exception text, which can carry
            # provider payloads.
            reason_match = re.search(r"CLEAN_V2_[A-Z0-9_]+(?: reason=[A-Za-z0-9_.:\-]+)?", message)
            if reason_match:
                record["failure_detail"] = reason_match.group(0)[:200]
            if isinstance(exc, ContextualCtaError):
                record["error_code"] = exc.code
                self.payload["failure_reason"] = exc.code
            if content_repair_unavailable:
                repair_failure = {
                    "content_block_confirmed": True,
                    "block_kind": exc.block_kind,
                    "phase": exc.phase,
                    "classification": exc.repair_failure_classification,
                    "error_type": exc.repair_error_type,
                }
                record["repair_failure"] = repair_failure
                self.payload["content_block_confirmed"] = True
                self.payload["repair_failure"] = repair_failure
            if voice_infrastructure:
                voice_failure = {
                    "provider": str(
                        getattr(exc, "provider", GEMINI38_VOICE_PROVIDER)
                        or GEMINI38_VOICE_PROVIDER
                    ),
                    "charon_attempts": int(getattr(exc, "charon_attempts", 0) or 0),
                    "charon_reason": str(
                        getattr(exc, "charon_reason", "unavailable") or "unavailable"
                    )[:120],
                    "tts_wire_attempts": int(
                        getattr(
                            exc,
                            "tts_wire_attempts",
                            getattr(exc, "charon_attempts", 0),
                        )
                        or 0
                    ),
                    "tts_cache_hits": int(getattr(exc, "tts_cache_hits", 0) or 0),
                    "secondary_reason": str(
                        getattr(exc, "secondary_reason", "unavailable") or "unavailable"
                    )[:120],
                    "fallback_used": False,
                }
                quota_detail = getattr(exc, "quota_detail", None)
                if quota_detail:
                    voice_failure["quota_detail"] = str(quota_detail)[:400]
                retry_after_seconds = getattr(exc, "retry_after_seconds", None)
                if retry_after_seconds is not None:
                    retry_after = max(0.0, float(retry_after_seconds))
                    voice_failure["retry_after_seconds"] = round(retry_after, 3)
                    voice_failure["retry_at_utc"] = datetime.fromtimestamp(
                        datetime.now(timezone.utc).timestamp() + retry_after,
                        tz=timezone.utc,
                    ).isoformat()
                record["voice_failure"] = voice_failure
                self.payload["voice_failure"] = voice_failure
                self.payload["tts_wire_attempts"] = voice_failure["tts_wire_attempts"]
                self.payload["tts_cache_hits"] = voice_failure["tts_cache_hits"]
            self.payload["failure_classification"] = failure_classification
            if quality_failure:
                self.payload["status"] = "quality_pending"
                if name == VISUAL_QA_STAGE or "CLEAN_V2_VISUAL_QA_" in message:
                    pending_stage = VISUAL_QA_STAGE
                elif name == OPENING_STAGE or "CLEAN_V2_OPENING_" in message:
                    pending_stage = OPENING_STAGE
                elif name == CINEMATIC_STAGE or "CLEAN_V2_NEW_LAYER_BLOCK" in message:
                    pending_stage = CINEMATIC_STAGE
                elif name == TEXT_AUDIT_STAGE:
                    pending_stage = TEXT_AUDIT_STAGE
                else:
                    pending_stage = QUALITY_STAGE
                self.payload["quality_pending_stage"] = pending_stage
                self.payload["failure_origin_stage"] = name
            else:
                self.payload["status"] = "failed"
            self.payload["finished_at"] = record["finished_at"]
            self._write()
            print(f"clean-v2 stage={name} status={record['status']} error={type(exc).__name__}", flush=True)
            raise
        record["status"] = "pass"
        record["finished_at"] = _utc_now()
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        self._write()
        print(f"clean-v2 stage={name} status=pass", flush=True)
        return result

    def complete(self, **summary: Any) -> None:
        if [item["name"] for item in self.payload["stages"]] != list(STAGES):
            raise RuntimeError("cannot complete Clean V2 before every stage runs")
        if any(item["status"] != "pass" for item in self.payload["stages"]):
            raise RuntimeError("cannot complete Clean V2 with a failed stage")
        self.payload.update(summary)
        self.payload["status"] = "pass"
        self.payload["finished_at"] = _utc_now()
        self._write()


class CleanV2Pipeline:
    def __init__(
        self,
        *,
        router: Any,
        voice_synthesizer: Any,
        visual_source: Any,
        renderer: Callable[[Path, list[Path], Path, str], Path] = render_video,
        final_inspector: Callable[[Path], dict[str, Any]] = inspect_final,
        visual_qa: Callable[..., dict[str, Any]] = _run_final_cut_visual_qa,
        opening_director: Callable[..., dict[str, Any]] = _run_opening_director,
        cinematic_layer: Callable[..., dict[str, Any]] = _run_legacy_cinematic_layer,
        final_master_qc: Callable[[Path], dict[str, Any]] = _run_legacy_final_master_qc,
        text_audit: Callable[..., dict[str, Any]] = _run_text_audits,
        audio_mastering: Callable[..., dict[str, Any]] = _run_audio_loudness_mastering,
        narrative_identity: Callable[..., dict[str, Any]] = _run_legacy_narrative_identity,
    ) -> None:
        self.router = router
        self.voice_synthesizer = voice_synthesizer
        self.visual_source = visual_source
        self.renderer = renderer
        self.final_inspector = final_inspector
        self.visual_qa = visual_qa
        self.opening_director = opening_director
        self.cinematic_layer = cinematic_layer
        self.final_master_qc = final_master_qc
        self.text_audit = text_audit
        self.audio_mastering = audio_mastering
        self.narrative_identity = narrative_identity

    def _write_runtime_events(self, output_dir: Path) -> None:
        from clean_v2.mistral_executor import get_mistral_executor_telemetry

        atomic_write_json(
            output_dir / "provider-events.json",
            {
                "schema_version": 1,
                "events": list(getattr(self.router, "events", [])),
            },
        )
        atomic_write_json(
            output_dir / "visual-events.json",
            {
                "schema_version": 1,
                "events": list(getattr(self.visual_source, "events", [])),
            },
        )
        mistral_calls = get_mistral_executor_telemetry()
        if mistral_calls:
            atomic_write_json(
                output_dir / "mistral-executor-telemetry.json",
                {
                    "schema_version": 1,
                    "provider": "mistral",
                    "role": "executor",
                    "calls": mistral_calls,
                },
            )

    def run(
        self,
        *,
        brief_path: Path,
        approved_sha256: str,
        output_dir: Path,
        engine_sha: str,
        runner_sha: str | None = None,
        max_visuals: int = 5,
        resume_from: Path | None = None,
        narrative_history_path: Path | None = None,
    ) -> dict[str, Any]:
        from clean_v2.mistral_executor import reset_mistral_executor_telemetry
        from clean_v2.narrative_history import (
            record_derived_short_signature,
            record_narrative_format,
            recent_derived_short_signatures,
            recent_narrative_formats,
        )

        reset_mistral_executor_telemetry()
        engine_sha = require_exact_engine_sha(engine_sha)
        if output_dir.exists() and any(output_dir.iterdir()):
            raise RuntimeError("Clean V2 output directory must be new or empty")
        output_dir.mkdir(parents=True, exist_ok=True)
        journal = _Journal(
            output_dir / "run-manifest.json",
            runner_sha=runner_sha,
            engine_sha=engine_sha,
        )
        journal.payload["resume_contract_version"] = RESUME_CONTRACT_VERSION
        journal.payload["max_visuals"] = int(max_visuals)
        journal.payload["resumed_stages"] = []
        journal._write()
        post_render_snapshot: dict[str, bytes] = {}

        try:
            brief = journal.run(
                "brief", lambda: load_approved_brief(brief_path, approved_sha256)
            )
            atomic_write_json(output_dir / "brief.json", brief)
            journal.payload["approved_brief_sha256"] = compute_brief_sha256(brief)
            journal.payload["topic"] = str(brief["approved_topic"])
            journal.payload["format"] = str(brief["format"])
            journal._write()

            approved_brief_digest = compute_brief_sha256(brief)
            # Private, not part of the public brief schema, the on-disk brief.json
            # above, or either sha256 digest just computed from the clean brief:
            # _select_longform_narrative_profile reads this straight off the SAME
            # brief mapping every call site in this run shares, so Planning's
            # prompt, the plan validator, and the Script prompt all stay consistent
            # about which narrative_format is excluded for this one run.
            brief["_recent_narrative_formats"] = recent_narrative_formats(
                narrative_history_path, "film"
            ) if str(brief.get("format")) == "film" else ()
            brief["_recent_templates"] = recent_narrative_formats(
                narrative_history_path, "short"
            ) if str(brief.get("format")) == "short" else ()
            podcast_promo_history = (
                recent_derived_short_signatures(narrative_history_path, "podcast")
                if str(brief.get("format")) == "podcast"
                else ()
            )
            film_promo_history = (
                recent_derived_short_signatures(narrative_history_path, "film")
                if str(brief.get("format")) == "film"
                else ()
            )
            resume = _load_resume_checkpoint(
                resume_from,
                approved_brief_sha256=approved_brief_digest,
                engine_sha=engine_sha,
                runner_sha=runner_sha,
                max_visuals=max_visuals,
                allow_runner_drift=(
                    os.environ.get("CLEAN_V2_RESUME_ACROSS_RUNNER", "").strip() == "1"
                ),
                force_from_voice=(
                    os.environ.get("CLEAN_V2_RESUME_FROM_VOICE", "").strip() == "1"
                ),
            )
            owner_pack_path = owner_pack.active_pack_path(str(brief["format"]))
            if owner_pack_path is not None:
                approved_pack = owner_pack.load_pack(owner_pack_path)
                if approved_pack.get("production"):
                    atomic_write_json(output_dir / "production.json", approved_pack["production"])
            if resume is None and owner_pack_path is not None:
                # Owner-written Short: build the artifacts a fully audited run would
                # have saved (zero model calls) and enter through the same resume
                # door, so voice -> scene picker -> render run unchanged.
                staging = output_dir / "owner-pack-staging"
                pack = owner_pack.load_pack(owner_pack_path)
                owner_pack.build_artifacts(pack, brief, staging)
                transcript_text = (staging / "narration.txt").read_text(encoding="utf-8")
                atomic_write_json(
                    staging / TEXT_AUDIT_CHECKPOINT_FILE,
                    {
                        "schema_version": 1,
                        "status": "pass",
                        "script_sha256": _sha256_file(staging / "script.json"),
                        "narration_sha256": _sha256_file(staging / "narration.txt"),
                        "audit_result": {
                            "status": "pass",
                            "source": "owner-written-text",
                            "factuality_status": "owner_responsibility",
                            "tone_naturalness_status": "owner_responsibility",
                            "schema_version": 1,
                        },
                    },
                )
                _write_resume_checkpoint(
                    staging,
                    completed_stage=TEXT_AUDIT_STAGE,
                    approved_brief_sha256=approved_brief_digest,
                    engine_sha=engine_sha,
                    runner_sha=runner_sha,
                    max_visuals=max_visuals,
                )
                resume = _load_resume_checkpoint(
                    staging,
                    approved_brief_sha256=approved_brief_digest,
                    engine_sha=engine_sha,
                    runner_sha=runner_sha,
                    max_visuals=max_visuals,
                    force_from_voice=True,
                )
                if resume is None:
                    raise RuntimeError("Clean V2 owner pack could not be prepared")
                journal.payload["owner_script"] = {
                    "pack_sha256": owner_pack.pack_sha256(pack),
                    "words": len(transcript_text.split()),
                    "provider_calls": 0,
                }
                journal._write()
            if resume is not None:
                journal.payload["resume_checkpoint_accepted"] = True
                if resume[1].get("runner_sha_drift"):
                    journal.payload["resume_runner_sha_drift"] = True
                    journal.payload["resume_saved_completed_stage"] = str(
                        resume[1].get("saved_completed_stage") or ""
                    )
                if resume[1].get("forced_from_voice"):
                    journal.payload["resume_forced_from_voice"] = True
                    journal.payload["resume_saved_completed_stage"] = str(
                        resume[1].get("saved_completed_stage") or ""
                    )
                journal.payload["resume_completed_stage"] = str(
                    resume[1]["completed_stage"]
                )
                journal._write()

            if resume is not None and _resume_includes(resume[1], "planning"):
                saved_plan = _read_json_object(resume[0] / "plan.json")
                if str(brief["format"]) == "short":
                    from clean_v2.short_format import TEMPLATE_ORDER

                    saved_template = str(saved_plan.get("short_template") or "")
                    # Old checkpoints predate history; reconstruct their original pick.
                    if saved_template not in TEMPLATE_ORDER and not saved_plan.get("ready_package"):
                        saved_template = str(select_short_template(
                            dict(brief, _recent_templates=())
                        )["template"])
                    brief["_recent_templates"] = tuple(
                        name for name in TEMPLATE_ORDER if name != saved_template
                    )
            if str(brief["format"]) == "short":
                short_report = short_contract_report(brief)
                if (output_dir / "production.json").is_file():
                    from clean_v2.ready_production import document
                    short_report["template"] = document(output_dir)["template"]
                    short_report["owner_approved"] = True
                atomic_write_json(output_dir / "short-contract.json", short_report)
                journal.payload["short_template"] = short_report["template"]
                journal.payload["short_contract_version"] = short_report["schema_version"]
            journal._write()

            if resume is not None and _resume_includes(resume[1], "planning"):
                _copy_resume_artifact(resume[0], output_dir, "plan.json")
                ready_package = bool(saved_plan.get("ready_package") and owner_pack_path is not None
                                     and owner_pack.load_pack(owner_pack_path).get("production"))
                plan = validate_plan(saved_plan, brief, owner_approved=ready_package)
                if ready_package:
                    plan.update(ready_package=True, owner_authored=True)
                plan["_visual_diversity_contract"] = "v2_fail_closed"
                if str(brief["format"]) == "short":
                    plan["_short_visual_diversity_contract"] = "v1_max2"
                plan["_visual_no_face_semantic_contract"] = "v1"
                plan["_visual_semantic_strength_contract"] = "v1_post_hook"
                plan["_visual_identity_contract"] = "navy_gold_v1"
                if str(brief["format"]) == "short":
                    plan["short_template"] = saved_template
                resume_story_path = resume[0] / "visual-story.json"
                resume_source_story_path = resume[0] / "visual-story-source.json"
                if resume_story_path.is_file():
                    _copy_resume_artifact(resume[0], output_dir, "visual-story.json")
                    visual_story = _validate_resumed_visual_story(
                        _read_json_object(output_dir / "visual-story.json"),
                        plan,
                        router=self.router,
                        # The loader already verified each listed artifact. Its
                        # normalized roles/queries are not a fresh model response.
                        from_checkpoint="visual-story.json" in resume[1]["artifacts"],
                    )
                elif resume_source_story_path.is_file():
                    _copy_resume_artifact(
                        resume[0], output_dir, "visual-story-source.json"
                    )
                    visual_story = _validate_resumed_visual_story(
                        _read_json_object(output_dir / "visual-story-source.json"),
                        plan,
                        router=self.router,
                        from_checkpoint="visual-story-source.json" in resume[1]["artifacts"],
                    )
                    atomic_write_json(output_dir / "visual-story.json", visual_story)
                else:
                    visual_story = fallback_visual_story(plan)
                    atomic_write_json(output_dir / "visual-story.json", visual_story)
                journal.reuse("planning")
            else:
                visual_world_recovery_state = {"identity_rejections": 0}
                planned = journal.run(
                    "planning",
                    lambda: self.router.route(
                        stage="planning",
                        prompt=_planning_prompt(brief),
                        max_tokens=3000,
                        validator=lambda value: _validate_plan_with_visual_world_recovery(
                            value,
                            brief,
                            router=self.router,
                            state=visual_world_recovery_state,
                        ),
                    ),
                )
                plan, visual_story = _persist_planning_artifacts(output_dir, planned)
                self._write_runtime_events(output_dir)
            _write_resume_checkpoint(
                output_dir,
                completed_stage="planning",
                approved_brief_sha256=approved_brief_digest,
                engine_sha=engine_sha,
                runner_sha=runner_sha,
                max_visuals=max_visuals,
            )

            # Narrative identity (opener/closer/transitions) is spliced directly
            # into the script's narration below, so it is only ever regenerated
            # together with a fresh script - a resumed script already carries
            # whatever identity was spliced into it when it was first generated.
            resume_has_script = (
                resume is not None and _resume_includes(resume[1], "script")
            )
            resume_has_text_audit = (
                resume is not None and _resume_includes(resume[1], TEXT_AUDIT_STAGE)
            )

            if resume_has_script and resume_has_text_audit:
                _copy_resume_artifact(resume[0], output_dir, "script.json")
                _copy_resume_artifact(resume[0], output_dir, "narration.txt")
                _copy_resume_artifact(resume[0], output_dir, "narrative-identity.json")
                _copy_resume_artifact(resume[0], output_dir, "cta-plan.json")
                script = _validate_script_for_brief(
                    _read_json_object(output_dir / "script.json"),
                    plan,
                    brief,
                    visual_story,
                )
                journal.reuse(IDENTITY_STAGE)
                journal.reuse("script")
                journal.reuse(VISUAL_BIND_STAGE)
                journal.reuse(CTA_BIND_STAGE)
                transcript = "\n\n".join(
                    item["narration"] for item in script["sections"]
                )
                if (output_dir / "narration.txt").read_text(
                    encoding="utf-8"
                ) != transcript + "\n":
                    raise RuntimeError("Clean V2 resume narration does not match script")
                if resume[1].get("forced_from_voice"):
                    # The fresh-run Writer binder is deliberately skipped for a
                    # fully accepted cached script. Apply only its new zero-call
                    # face-safe search fix to the saved story before new visuals;
                    # never regenerate Gemini voice or alter approved narration.
                    from clean_v2.visual_story import _face_safe_resumed_visual_story

                    visual_story, search_updated = _face_safe_resumed_visual_story(visual_story)
                    if search_updated:
                        atomic_write_json(output_dir / "visual-story.json", visual_story)
                        journal.payload["resume_face_safe_visual_search_refreshed"] = True
                        journal._write()
            else:
                if resume_has_script:
                    _copy_resume_artifact(
                        resume[0], output_dir, "visual-story-source.json"
                    )
                    _copy_resume_artifact(
                        resume[0], output_dir, "script-source.json"
                    )
                    _copy_resume_artifact(
                        resume[0], output_dir, "narration-source.txt"
                    )
                    _copy_resume_artifact(
                        resume[0], output_dir, "narrative-identity.json"
                    )
                    visual_story = _validate_resumed_visual_story(
                        _read_json_object(output_dir / "visual-story-source.json"),
                        plan,
                        router=self.router,
                        from_checkpoint="visual-story-source.json" in resume[1]["artifacts"],
                    )
                    atomic_write_json(output_dir / "visual-story.json", visual_story)
                    script = _validate_script_for_brief(
                        _read_json_object(output_dir / "script-source.json"),
                        plan,
                        brief,
                        visual_story,
                    )
                    source_transcript = "\n\n".join(
                        item["narration"] for item in script["sections"]
                    )
                    if (output_dir / "narration-source.txt").read_text(
                        encoding="utf-8"
                    ) != source_transcript + "\n":
                        raise RuntimeError(
                            "Clean V2 resume source narration does not match source script"
                        )
                    identity = _read_json_object(
                        output_dir / "narrative-identity.json"
                    )
                    journal.reuse(IDENTITY_STAGE)
                    journal.reuse("script")
                    _write_resume_checkpoint(
                        output_dir,
                        completed_stage="script",
                        approved_brief_sha256=approved_brief_digest,
                        engine_sha=engine_sha,
                        runner_sha=runner_sha,
                        max_visuals=max_visuals,
                    )
                else:
                    if str(brief["format"]) == "short":
                        identity = journal.run(
                            IDENTITY_STAGE,
                            lambda: _short_identity_not_applicable(output_dir),
                        )
                    elif str(brief["format"]) == "podcast":
                        identity = journal.run(
                            IDENTITY_STAGE,
                            lambda: _podcast_fixed_identity(output_dir),
                        )
                    else:
                        identity = journal.run(
                            IDENTITY_STAGE,
                            lambda: self.narrative_identity(
                                output_dir=output_dir,
                                brief=brief,
                                plan=plan,
                                router=self.router,
                            ),
                        )
                    script = journal.run(
                        "script",
                        lambda: _route_script_with_single_podcast_length_repair(
                            router=self.router,
                            fmt=str(brief["format"]),
                            prompt=_script_prompt(
                                brief,
                                plan,
                                visual_story=visual_story,
                                transitions=identity.get("transitions"),
                                identity_opener=str(identity.get("opener") or ""),
                            ),
                            max_tokens=LONGFORM_SCRIPT_MAX_TOKENS if brief["format"] in {"film", "podcast"} else 2500,
                            validator=lambda value: _validate_script_for_brief(
                                value,
                                plan,
                                brief,
                                visual_story,
                            ),
                        ),
                    )
                    atomic_write_json(
                        output_dir / "visual-story-source.json", visual_story
                    )
                    atomic_write_json(output_dir / "script-source.json", script)
                    source_transcript = "\n\n".join(
                        item["narration"] for item in script["sections"]
                    )
                    (output_dir / "narration-source.txt").write_text(
                        source_transcript + "\n", encoding="utf-8"
                    )
                    _write_resume_checkpoint(
                        output_dir,
                        completed_stage="script",
                        approved_brief_sha256=approved_brief_digest,
                        engine_sha=engine_sha,
                        runner_sha=runner_sha,
                        max_visuals=max_visuals,
                    )

                visual_story = journal.run(
                    VISUAL_BIND_STAGE,
                    lambda: _bind_writer_visual_story_with_recovery(
                        router=self.router,
                        output_dir=output_dir,
                        brief=brief,
                        plan=plan,
                        script=script,
                        visual_story=visual_story,
                    ),
                )
                self._write_runtime_events(output_dir)
                fmt = str(brief["format"])
                from .ready_production import document as _ready_document
                _monoclip = (
                    fmt == "short"
                    and _ready_document(output_dir).get("visual_style") in
                        {"bw_cinematic", "color_cinematic"}
                )
                _apply_brand_signature(
                    script["sections"], fmt, identity["opener"], identity["closer"],
                    prayer_enabled=not _monoclip,
                    template=str(_ready_document(output_dir).get("template") or ("dialogue_qa" if fmt == "podcast" else "")),
                )
                from clean_v2.contextual_cta import bind_contextual_cta_to_script

                journal.run(
                    CTA_BIND_STAGE,
                    lambda: bind_contextual_cta_to_script(
                        output_dir=output_dir,
                        brief=brief,
                        plan=plan,
                        script=script,
                    ),
                )
                _assert_brand_signature_invariant(
                    script["sections"], fmt, identity["opener"], identity["closer"]
                )
                if fmt == "podcast":
                    from .ready_production import document as _ready_doc
                    if _ready_doc(output_dir).get("template") == "ala_mahl_dialogue":
                        _validate_ala_mahl_podcast_dialogue_script(script)
                    else:
                        normalize_podcast_listener_proxy_script(script)
                        _validate_podcast_listener_proxy_script(script)
                if fmt == "short":
                    short_script_report = validate_short_script(script)
                    atomic_write_json(
                        output_dir / "short-script-contract.json",
                        {
                            "schema_version": 1,
                            "status": "pass",
                            **short_script_report,
                        },
                    )
                atomic_write_json(output_dir / "script.json", script)
                self._write_runtime_events(output_dir)
                transcript = "\n\n".join(
                    item["narration"] for item in script["sections"]
                )
                (output_dir / "narration.txt").write_text(
                    transcript + "\n", encoding="utf-8"
                )

            journal.payload["quality_layers_executed"] = [TEXT_AUDIT_STAGE]
            journal._write()
            if resume is not None and _resume_includes(resume[1], TEXT_AUDIT_STAGE):
                text_audit_report = _restore_text_audit_checkpoint(
                    resume[0],
                    resume[1],
                    output_dir,
                )
                journal.reuse(STRUCTURAL_AI_STAGE)
                journal.reuse(TEXT_AUDIT_STAGE)
                journal.reuse(POST_TEXT_VISUAL_BIND_STAGE)
                # The current output started with a freshly written script-level
                # checkpoint. Promote it again before Voice so another quota
                # failure cannot downgrade the durable cache and force a repeated
                # audit on the next workflow attempt.
                _write_resume_checkpoint(
                    output_dir,
                    completed_stage=TEXT_AUDIT_STAGE,
                    approved_brief_sha256=approved_brief_digest,
                    engine_sha=engine_sha,
                    runner_sha=runner_sha,
                    max_visuals=max_visuals,
                )
            else:
                journal.run(
                    STRUCTURAL_AI_STAGE,
                    lambda: _run_structural_ai_flags(
                        output_dir=output_dir,
                        brief=brief,
                        script=script,
                    ),
                )
                try:
                    text_audit_report = journal.run(
                        TEXT_AUDIT_STAGE,
                        lambda: _run_text_audit_with_one_bounded_tone_repair(
                            text_audit=self.text_audit,
                            router=self.router,
                            output_dir=output_dir,
                            brief=brief,
                            plan=plan,
                            script=script,
                        ),
                    )
                except Exception:
                    if (
                        journal.payload.get("status") == "quality_pending"
                        and journal.payload.get("quality_pending_stage") == TEXT_AUDIT_STAGE
                    ):
                        # A genuine content block invalidates the exact rejected
                        # script, so the script/audit checkpoint is dropped (re-auditing
                        # the same bytes would be approval shopping). The validated
                        # planning artifacts are not what was rejected, and Planning is
                        # the most failure-prone stage: keep a planning-only checkpoint
                        # so a later resume regenerates a fresh script and a fresh audit
                        # instead of redoing Planning from zero.
                        # Infrastructure exhaustion keeps the prior script
                        # checkpoint so a later provider can audit it once.
                        (output_dir / "resume-checkpoint.json").unlink(missing_ok=True)
                        try:
                            # Visual Binding rewrote visual-story.json for the rejected
                            # script; the immutable planning-time bytes live in the
                            # source copy written at the script checkpoint.
                            planned_story = output_dir / "visual-story-source.json"
                            if planned_story.is_file() and planned_story.stat().st_size > 0:
                                shutil.copy2(planned_story, output_dir / "visual-story.json")
                            _write_resume_checkpoint(
                                output_dir,
                                completed_stage="planning",
                                approved_brief_sha256=approved_brief_digest,
                                engine_sha=engine_sha,
                                runner_sha=runner_sha,
                                max_visuals=max_visuals,
                            )
                        except Exception:
                            (output_dir / "resume-checkpoint.json").unlink(
                                missing_ok=True
                            )
                    raise

                # A successful bounded repair mutates the script. Re-enter every
                # deterministic format gate, then persist the exact audited bytes so
                # a resume can verify and reuse the audit without another AI call.
                if str(brief["format"]) == "short":
                    normalize_short_script_candidate(
                        script,
                        locked_payoff_answer=_locked_short_payoff_answer(visual_story),
                        locked_practical_action=plan.get("practical_action_ar") or "",
                    )
                    validate_short_hook_contract(script)
                    validate_short_script(script)
                elif str(brief["format"]) == "podcast":
                    from .ready_production import document as _ready_doc
                    if _ready_doc(output_dir).get("template") == "ala_mahl_dialogue":
                        _validate_ala_mahl_podcast_dialogue_script(script)
                    else:
                        normalize_podcast_listener_proxy_script(script)
                        _validate_podcast_listener_proxy_script(script)
                atomic_write_json(output_dir / "script.json", script)
                transcript = "\n\n".join(
                    item["narration"] for item in script["sections"]
                )
                (output_dir / "narration.txt").write_text(
                    transcript + "\n", encoding="utf-8"
                )
                visual_story = journal.run(
                    POST_TEXT_VISUAL_BIND_STAGE,
                    lambda: _bind_writer_visual_story_with_recovery(
                        router=self.router,
                        output_dir=output_dir,
                        brief=brief,
                        plan=plan,
                        script=script,
                        visual_story=visual_story,
                    ),
                )
                self._write_runtime_events(output_dir)
                _write_text_audit_checkpoint(output_dir, text_audit_report)
                _write_resume_checkpoint(
                    output_dir,
                    completed_stage=TEXT_AUDIT_STAGE,
                    approved_brief_sha256=approved_brief_digest,
                    engine_sha=engine_sha,
                    runner_sha=runner_sha,
                    max_visuals=max_visuals,
                )

            identity_runtime = _read_json_object(output_dir / "narrative-identity.json")
            narration_path = output_dir / "narration.wav"
            podcast_promo: dict[str, Any] | None = None
            if resume is not None and _resume_includes(resume[1], "voice"):
                _copy_resume_artifact(resume[0], output_dir, "narration.wav")
                resume_artifacts = resume[1].get("artifacts") or {}
                if not isinstance(resume_artifacts, dict):
                    raise RuntimeError("Clean V2 resume artifact manifest is invalid")
                for raw_relative in sorted(resume_artifacts):
                    relative = str(raw_relative)
                    if relative == "voice-sections.json" or relative.startswith("audio/"):
                        _copy_resume_artifact(resume[0], output_dir, relative)
                voice_provider = str(resume[1].get("voice_provider") or "")
                voice_fallback_used = resume[1].get("voice_fallback_used")
                if voice_provider not in _GEMINI38_ALLOWED_VOICE_PROVIDERS or not isinstance(
                    voice_fallback_used, bool
                ):
                    raise RuntimeError("Clean V2 resume voice must stay within the Gemini 3.8 TTS family")
                journal.reuse("voice")
                journal.payload["voice_provider"] = voice_provider
                journal.payload["voice_fallback_used"] = voice_fallback_used
                journal._write()
            else:
                podcast_promo = (
                    _select_podcast_promo_excerpt(
                        list(script["sections"]),
                        identity_closer=str(identity_runtime.get("closer") or ""),
                        recent_signatures=podcast_promo_history,
                    )
                    if str(brief["format"]) == "podcast" and not (output_dir / "production.json").is_file()
                    else None
                )
                voice_result = journal.run(
                    "voice",
                    lambda: _synthesize_sectioned_voice(
                        self.voice_synthesizer,
                        list(script["sections"]),
                        narration_path,
                        fmt=str(brief["format"]),
                        identity_definition=channel_definition(
                            str(brief["format"]),
                            str(identity_runtime.get("opener") or ""),
                        ),
                        identity_closer=str(identity_runtime.get("closer") or ""),
                        podcast_promo=podcast_promo,
                        cta_topic_text=str(
                            _read_json_object(output_dir / "cta-plan.json").get("spoken_text") or ""
                        ),
                        performance_mode=_voice_performance_mode_for_brief(
                            brief,
                            plan,
                            ready_template=str(
                                _read_json_object(output_dir / "production.json").get("template") or ""
                            ) if (output_dir / "production.json").is_file() else "",
                        ),
                    ),
                )
                voice_provider = voice_result.get("voice_provider")
                voice_fallback_used = bool(
                    voice_result.get("voice_fallback_used", False)
                )
                if voice_provider not in _GEMINI38_ALLOWED_VOICE_PROVIDERS:
                    raise RuntimeError(
                        "GEMINI_3_8_ONLY_VOICE_CONTRACT "
                        f"provider={voice_provider} fallback={voice_fallback_used}"
                    )
                if voice_provider is not None:
                    journal.payload["voice_provider"] = str(voice_provider)
                    journal.payload["voice_fallback_used"] = voice_fallback_used
                    journal.payload["charon_tts_attempts"] = int(
                        voice_result.get("charon_tts_attempts", 0) or 0
                    )
                    journal.payload["tts_wire_attempts"] = int(
                        voice_result.get("tts_wire_attempts", 0) or 0
                    )
                    journal.payload["tts_cache_hits"] = int(
                        voice_result.get("tts_cache_hits", 0) or 0
                    )
                    journal.payload["tts_usage"] = _tts_usage_from_report(
                        output_dir / "voice-sections.json",
                        wire_attempts=journal.payload["tts_wire_attempts"],
                    )
                    voice_roles = voice_result.get("voice_roles")
                    if isinstance(voice_roles, dict):
                        journal.payload["voice_roles"] = dict(voice_roles)
                    approval_status = voice_result.get("voice_approval_status")
                    if isinstance(approval_status, str) and approval_status:
                        journal.payload["voice_approval_status"] = approval_status
                    reference_profile = voice_result.get(
                        "voice_reference_profile"
                    )
                    if isinstance(reference_profile, str) and reference_profile:
                        journal.payload["voice_reference_profile"] = reference_profile
                    journal._write()
            _write_resume_checkpoint(
                output_dir,
                completed_stage="voice",
                approved_brief_sha256=approved_brief_digest,
                engine_sha=engine_sha,
                runner_sha=runner_sha,
                max_visuals=max_visuals,
                voice_provider=str(journal.payload.get("voice_provider") or ""),
                voice_fallback_used=journal.payload.get("voice_fallback_used"),
            )

            # Not part of the resumable checkpoint set: a cheap deterministic local
            # ffmpeg transform, always re-applied fresh to whatever narration.wav is
            # on disk (resumed or freshly synthesized) rather than cached.
            audio_mastering_report = journal.run(
                AUDIO_MASTERING_STAGE,
                lambda: _run_audio_mastering_stage(
                    audio_mastering=self.audio_mastering,
                    output_dir=output_dir,
                    narration_path=narration_path,
                    fmt=str(brief["format"]),
                ),
            )
            narration_path = output_dir / "narration-mastered.wav"

            visuals_dir = output_dir / "visuals"
            # Security V1 and M8 are part of the restored layer and execute inside
            # StockVisualSource admission/transform hooks during this stage.
            journal.payload["quality_layers_executed"] = [
                TEXT_AUDIT_STAGE,
                CINEMATIC_STAGE,
            ]
            journal._write()
            from clean_v2 import scene_review

            if scene_review.collect_mode(str(brief["format"])):
                # Owner scene review, phase 1: the script and voice are already
                # checkpointed above. Collect candidates, write the review pack and
                # stop cleanly; nothing is rendered or published.
                review_plan = dict(plan)
                review_plan["visual_story"] = visual_story
                review_pack = scene_review.collect(
                    self.visual_source,
                    review_plan,
                    visuals_dir,
                    str(brief["format"]),
                    max_visuals,
                    output_dir,
                )
                raise scene_review.SceneReviewPending(review_pack["review_id"])
            if resume is not None and _resume_includes(resume[1], "visuals"):
                _copy_resume_artifact(
                    resume[0], output_dir, "rights-manifest.json"
                )
                rights_payload = _read_json_object(
                    output_dir / "rights-manifest.json"
                )
                rights = rights_payload.get("assets")
                if not isinstance(rights, list) or not rights:
                    raise RuntimeError("Clean V2 resume rights manifest is invalid")
                clips: list[Path] = []
                for item in rights:
                    if not isinstance(item, dict):
                        raise RuntimeError(
                            "Clean V2 resume rights manifest is invalid"
                        )
                    local_file = str(item.get("local_file") or "").strip()
                    clip = _copy_resume_artifact(
                        resume[0],
                        output_dir,
                        f"visuals/{local_file}",
                    )
                    if clip.stat().st_size < 1024:
                        raise RuntimeError("Clean V2 resume visual is empty")
                    clips.append(clip)
                journal.reuse("visuals")
            else:
                sections_for_visuals = list(plan.get("sections") or [])[
                    : max(1, int(max_visuals))
                ]
                if str(brief["format"]) in {"short", "film", "podcast"}:
                    from clean_v2.timeline_first import section_duration_map

                    voice_timeline = _read_json_object(output_dir / "timeline-first.json")
                    exact_voice_sections = section_duration_map(voice_timeline)
                    section_estimated_seconds = {
                        str(item.get("id") or ""): exact_voice_sections[
                            str(item.get("id") or "")
                        ]
                        for item in sections_for_visuals
                    }
                else:
                    section_estimated_seconds = _estimate_section_seconds(
                        sections_for_visuals,
                        script,
                        probe_duration(narration_path),
                    )
                try:
                    visual_plan = dict(plan)
                    visual_plan["visual_story"] = visual_story
                    clips, rights = journal.run(
                        "visuals",
                        lambda: self.visual_source.acquire(
                            visual_plan,
                            visuals_dir,
                            str(brief["format"]),
                            max_visuals,
                            section_estimated_seconds=section_estimated_seconds,
                        ),
                    )
                except Exception:
                    if journal.payload.get("status") == "quality_pending":
                        # The "voice" checkpoint just written above carries this
                        # exact plan/script forward. A genuine content block here
                        # (as opposed to a transient infrastructure failure) proves
                        # that plan/script combination produces an unusable visual
                        # query - persisting the checkpoint would let every future
                        # resumed attempt keep re-inheriting, and re-saving, the
                        # same unusable output forever (task #21: a bad visual
                        # query stuck across resume checkpoints). Drop it so the
                        # next attempt regenerates planning/script fresh instead of
                        # repeating this exact same failure indefinitely.
                        (output_dir / "resume-checkpoint.json").unlink(missing_ok=True)
                    raise
                atomic_write_json(
                    output_dir / "rights-manifest.json",
                    {
                        "schema_version": 1,
                        "assets": rights,
                        "estimated_section_seconds": section_estimated_seconds,
                        "note": (
                            "Provider metadata captured at acquisition. Film and Short timing comes from the measured "
                            "voice-owned Timeline First contract, while scene changes come from Writer-bound visual beats, with Planning retaining the original story structure. "
                            "Timing values allocate beat duration but never create extra scenes."
                        ),
                    },
                )
                self._write_runtime_events(output_dir)
            _write_resume_checkpoint(
                output_dir,
                completed_stage="visuals",
                approved_brief_sha256=approved_brief_digest,
                engine_sha=engine_sha,
                runner_sha=runner_sha,
                max_visuals=max_visuals,
                voice_provider=str(journal.payload.get("voice_provider") or ""),
                voice_fallback_used=journal.payload.get("voice_fallback_used"),
            )

            # The opening director and the M7/M9/M10/M11 shadow audit layer
            # still expect exactly one selected asset per section - unchanged
            # from before pacing existed. Visual QA itself now tolerates
            # extras (see visual_qa.py), so it gets the full rights list
            # below instead of this filtered one.
            primary_rights = [
                row
                for row in rights
                if isinstance(row, dict) and not row.get("pacing_auxiliary")
            ]

            journal.payload["quality_layers_executed"] = [
                TEXT_AUDIT_STAGE,
                CINEMATIC_STAGE,
                VISUAL_QA_STAGE,
            ]
            journal._write()
            try:
                visual_qa_report = journal.run(
                    VISUAL_QA_STAGE,
                    lambda: _run_visual_qa_with_deadline(
                        visual_qa=self.visual_qa,
                        output_dir=output_dir,
                        plan=plan,
                        script=script,
                        # visual_qa.py now accepts one-or-more assets per
                        # section (only the primary, index 0, is actually
                        # reviewed) - the full rights list, including any
                        # pacing_auxiliary entries, is safe to pass here.
                        rights=rights,
                        fmt=(
                            "story"
                            if str(brief["format"]) == "short"
                            else ("film" if str(brief["format"]) == "podcast" else str(brief["format"]))
                        ),
                        router=self.router,
                        visual_source=self.visual_source,
                    ),
                )
            except Exception:
                if (
                    journal.payload.get("status") == "quality_pending"
                    and journal.payload.get("quality_pending_stage") == VISUAL_QA_STAGE
                ):
                    _write_resume_checkpoint(
                        output_dir,
                        completed_stage="voice",
                        approved_brief_sha256=approved_brief_digest,
                        engine_sha=engine_sha,
                        runner_sha=runner_sha,
                        max_visuals=max_visuals,
                        voice_provider=str(journal.payload.get("voice_provider") or ""),
                        voice_fallback_used=journal.payload.get("voice_fallback_used"),
                    )
                raise

            # Do not spend another long final-render pass on a Film which asked
            # for moving stock but lost nearly all of it to still-image fallbacks.
            # The saved voice is reusable; no questionable stock is force-approved.
            if str(brief["format"]) == "film":
                from clean_v2.simple_mode import is_simple_mode, film_motion_preflight
                if is_simple_mode():
                    motion_gate = film_motion_preflight(rights)
                    atomic_write_json(output_dir / "film-motion-preflight.json", motion_gate)
                    if motion_gate["status"] != "pass":
                        _write_resume_checkpoint(
                            output_dir,
                            completed_stage="voice",
                            approved_brief_sha256=approved_brief_digest,
                            engine_sha=engine_sha,
                            runner_sha=runner_sha,
                            max_visuals=max_visuals,
                            voice_provider=str(journal.payload.get("voice_provider") or ""),
                            voice_fallback_used=journal.payload.get("voice_fallback_used"),
                        )
                        print(
                            "::error title=Film needs real motion::"
                            f"{motion_gate['verified_or_owner_selected_motion_scenes']}/"
                            f"{motion_gate['requested_motion_scenes']} moving stock scenes survived QA; "
                            f"minimum {motion_gate['minimum_motion_scenes']}. "
                            "Voice checkpoint retained; supply verified scene links or repair stock before rendering.",
                            flush=True,
                        )
                        raise RuntimeError("FILM_MOTION_PREFLIGHT_NEEDS_VERIFIED_STOCK")

            if bool(visual_qa_report.get("final_media_mutated")):
                _write_resume_checkpoint(
                    output_dir,
                    completed_stage="visuals",
                    approved_brief_sha256=approved_brief_digest,
                    engine_sha=engine_sha,
                    runner_sha=runner_sha,
                    max_visuals=max_visuals,
                    voice_provider=str(journal.payload.get("voice_provider") or ""),
                    voice_fallback_used=journal.payload.get("voice_fallback_used"),
                )

            journal.payload["quality_layers_executed"] = [
                TEXT_AUDIT_STAGE,
                CINEMATIC_STAGE,
                VISUAL_QA_STAGE,
                OPENING_STAGE,
            ]
            journal._write()
            try:
                opening_report = journal.run(
                    OPENING_STAGE,
                    lambda: self.opening_director(
                        output_dir=output_dir,
                        plan=plan,
                        script=script,
                        rights=primary_rights,
                        fmt=str(brief["format"]),
                        narration_path=narration_path,
                        visual_source=self.visual_source,
                        router=self.router,
                    ),
                )
            except Exception:
                if (
                    journal.payload.get("status") == "quality_pending"
                    and journal.payload.get("quality_pending_stage") == OPENING_STAGE
                ):
                    # Opening-only rejection does not invalidate the already-audited
                    # body visuals. Preserve them so retries only re-run QA/opening.
                    _write_resume_checkpoint(
                        output_dir,
                        completed_stage="visuals",
                        approved_brief_sha256=approved_brief_digest,
                        engine_sha=engine_sha,
                        runner_sha=runner_sha,
                        max_visuals=max_visuals,
                        voice_provider=str(journal.payload.get("voice_provider") or ""),
                        voice_fallback_used=journal.payload.get("voice_fallback_used"),
                    )
                raise

            render_clips = list(clips)
            if opening_report.get("status") == "pass":
                opening_files = [
                    str(item.get("local_file") or "")
                    for item in opening_report.get("slots", [])[:3]
                    if isinstance(item, Mapping)
                ]
                if len(opening_files) != 3 or any(not item for item in opening_files):
                    raise RuntimeError("opening director pass report has invalid opening files")
                # Slot 0 is the already-acquired semantic primary. Do not append
                # clips[0] again after the 30-second opening; continue from the
                # next semantic beat instead.
                render_clips = [
                    *(output_dir / "visuals" / item for item in opening_files),
                    *clips[1:],
                ]

            post_render_snapshot = _snapshot_checkpoint_mutable_files(output_dir)
            final_path = output_dir / "final.mp4"
            journal.run(
                "render",
                lambda: self.renderer(
                    narration_path,
                    render_clips,
                    final_path,
                    str(brief["format"]),
                ),
            )

            journal.payload["quality_layers_executed"] = [
                TEXT_AUDIT_STAGE,
                CINEMATIC_STAGE,
                VISUAL_QA_STAGE,
                OPENING_STAGE,
            ]
            journal._write()
            cinematic_report = journal.run(
                CINEMATIC_STAGE,
                lambda: self.cinematic_layer(
                    output_dir=output_dir,
                    final_path=final_path,
                    narration_path=narration_path,
                    plan=plan,
                    script=script,
                    rights=primary_rights,
                    fmt=str(brief["format"]),
                ),
            )

            # Final-composition QA must inspect the media after every post-render
            # visual/text/CTA layer, not the pre-cinematic intermediate.
            from clean_v2.visual_qa import verify_final_composition_visual_qa

            final_composition_qa_report = verify_final_composition_visual_qa(
                output_dir=output_dir,
                final_path=final_path,
                script=script,
            )

            identity_media_report = _read_json_object(output_dir / "identity-sequence.json")
            if identity_media_report.get("status") != "pass":
                raise RuntimeError("Timeline First identity sequence missing before final inspection")

            final_report = journal.run(
                "final_file",
                lambda: _inspect_final_with_short_gate(
                    final_inspector=self.final_inspector,
                    output_dir=output_dir,
                    final_path=final_path,
                    fmt=str(brief["format"]),
                ),
            )
            atomic_write_json(output_dir / "final.json", final_report)
            self._write_runtime_events(output_dir)

            # Compatibility evidence for the unchanged legacy Final Master QC core.
            # The restored Cinematic layer already writes the real M7 legacy-fallback
            # timeline. Keep that evidence intact; only quality-final.json is adapted.
            qc_format = (
                "moment"
                if str(brief["format"]) in {"moment", "story", "short"}
                else ("film" if str(brief["format"]) == "podcast" else str(brief["format"]))
            )
            atomic_write_json(
                output_dir / "quality-final.json",
                {
                    "schema_version": 1,
                    "source": "clean-v2-final-file-adapter",
                    "format": qc_format,
                    "duration_ok": True,
                    "video_ok": final_report["video_streams"] >= 1,
                    "audio_ok": final_report["audio_streams"] >= 1,
                },
            )
            if not (output_dir / "visual-timeline.json").is_file():
                atomic_write_json(
                    output_dir / "visual-timeline.json",
                    {
                        "schema_version": 1,
                        "source": "clean-v2-final-file-adapter",
                        "duration_seconds": final_report["duration_seconds"],
                    },
                )
            journal.payload["quality_layers_executed"] = [
                TEXT_AUDIT_STAGE,
                CINEMATIC_STAGE,
                VISUAL_QA_STAGE,
                OPENING_STAGE,
                QUALITY_STAGE,
            ]
            journal._write()
            final_master_report = journal.run(
                QUALITY_STAGE, lambda: self.final_master_qc(output_dir)
            )
            # The primary result is final and durable BEFORE optional products.
            # No derivative exception is permitted to reverse this status.
            journal.complete(final_file=final_path.name, final_sha256=final_report["sha256"],
                             final_duration_seconds=final_report["duration_seconds"],
                             final_master_qc_status=final_master_report.get("status"))
            if str(brief["format"]) in {"film", "podcast"}:
                from clean_v2.derived_short import freeze_primary
                try:
                    freeze_primary(output_dir)
                except Exception as freeze_exc:
                    journal.payload["derivative_checkpoint_warning"] = f"{type(freeze_exc).__name__}:{str(freeze_exc)[:160]}"
                    journal._write()

            # Cover Lite is a local fail-soft sidecar, not a production stage:
            # no provider call, no retry, no quality gate, and never blocks final.mp4.
            from clean_v2.cover_lite import run_cover_lite_fail_soft

            cover_report = run_cover_lite_fail_soft(
                output_dir=output_dir,
                plan=plan,
                fmt=str(brief["format"]),
                final_path=final_path,
                output_name="cover.jpg",
                report_name="cover-lite.json",
            )
            if str(brief["format"]) == "podcast" or (output_dir / "production.json").is_file():
                from clean_v2 import owner_art

                try:
                    cover_report = owner_art.apply_owner_cover(output_dir / "cover.jpg", cover_report)
                    if cover_report.get("source") == "owner_cover_image":
                        atomic_write_json(output_dir / "cover-lite.json", cover_report)
                except Exception as owner_cover_exc:  # fail-soft like Cover Lite itself
                    cover_report = {**cover_report, "owner_cover": f"unavailable:{type(owner_cover_exc).__name__}"}

            # Optional viewer-controlled Arabic captions for Film/Podcast.
            # Reuse the Short Unicode/width owner; no burn, stage, call or gate.
            from clean_v2.short_timed_text import write_longform_caption_sidecars
            try:
                longform_captions_report = write_longform_caption_sidecars(
                    output_dir=output_dir, script=script, fmt=str(brief["format"]),
                )
            except Exception as caption_exc:
                longform_captions_report = {
                    "status": "unavailable_fail_soft",
                    "reason": f"{type(caption_exc).__name__}:{str(caption_exc)[:160]}",
                    "format": str(brief["format"]),
                    "new_quality_gate": False,
                }
                atomic_write_json(output_dir / "caption-sidecars.json", longform_captions_report)

            podcast_short_report = {"status": "not_applicable"}
            long_short_report = {"status": "not_applicable"}
            podcast_short_cover_report = {"status": "not_applicable"}
            long_short_cover_report = {"status": "not_applicable"}
            if str(brief["format"]) in {"film", "podcast"}:
                from clean_v2.derived_short import attempt
                try:
                    derivative_report = attempt(output_dir)
                except Exception as derivative_exc:
                    # Also isolate an unexpected bug in the optional wrapper itself.
                    derivative_report = {"status": "failed", "reason": f"{type(derivative_exc).__name__}:{str(derivative_exc)[:180]}",
                                         "tts_calls_added": 0, "primary_status": "SUCCESS"}
                    try:
                        atomic_write_json(output_dir / "derivative-status.json", derivative_report)
                    except OSError:
                        pass
                if str(brief["format"]) == "podcast":
                    podcast_short_report = derivative_report
                else:
                    long_short_report = derivative_report
                # Reuse the existing local cover/history owners after a good
                # extraction. Their metadata is optional too.
                try:
                    if podcast_short_report.get("status") == "pass":
                        podcast_short_cover_report = run_cover_lite_fail_soft(
                            output_dir=output_dir, plan=plan, fmt="short",
                            final_path=output_dir / "podcast-short.mp4",
                            output_name="podcast-short-cover.jpg", report_name="podcast-short-cover.json",
                            section_id=str(podcast_short_report.get("section_id") or ""),
                            exclude_source_files=(str(cover_report.get("source_file") or ""),),
                        )
                        from clean_v2 import owner_art as _owner_art
                        podcast_short_cover_report = _owner_art.apply_owner_derivative_cover(
                            output_dir / "podcast-short-cover.jpg", podcast_short_cover_report)
                        if isinstance(podcast_promo, Mapping):
                            record_derived_short_signature(narrative_history_path, "podcast",
                                                           str(podcast_promo.get("selection_signature") or ""))
                    if long_short_report.get("status") == "pass":
                        long_short_cover_report = run_cover_lite_fail_soft(
                            output_dir=output_dir, plan=plan, fmt="short",
                            final_path=output_dir / "long-short.mp4",
                            output_name="long-short-cover.jpg", report_name="long-short-cover.json",
                            section_id=str(long_short_report.get("section_id") or ""),
                            exclude_source_files=(str(cover_report.get("source_file") or ""),),
                        )
                        from clean_v2 import owner_art as _owner_art
                        long_short_cover_report = _owner_art.apply_owner_derivative_cover(
                            output_dir / "long-short-cover.jpg", long_short_cover_report)
                except Exception as derivative_sidecar_exc:
                    print(f"Optional derivative sidecar warning: {type(derivative_sidecar_exc).__name__}")
                # Extra Shorts of the same episode (production.json extra_derivatives): offline cuts of
                # the accepted master, each with its own cover. Fail-soft per Short; never touches SUCCESS.
                try:
                    from clean_v2.derived_short import attempt_extras
                    extra_short_reports = attempt_extras(output_dir)
                    for _extra in extra_short_reports:
                        if _extra.get("status") != "pass":
                            continue
                        _stem = str(_extra["file"])[:-4]
                        _extra_cover = run_cover_lite_fail_soft(
                            output_dir=output_dir, plan=plan, fmt="short",
                            final_path=output_dir / str(_extra["file"]),
                            output_name=f"{_stem}-cover.jpg", report_name=f"{_stem}-cover.json",
                            section_id=str(_extra.get("section_id") or ""),
                            exclude_source_files=(str(cover_report.get("source_file") or ""),),
                        )
                        from clean_v2 import owner_art as _owner_art_extra
                        _owner_art_extra.apply_owner_derivative_cover(
                            output_dir / f"{_stem}-cover.jpg", _extra_cover, index=int(_extra["index"]) - 1)
                except Exception as extra_exc:
                    print(f"Optional extra Shorts warning: {type(extra_exc).__name__}")

            # Audit exact exported master and local deliverables AFTER captions,
            # cover and derivative attempts. The certified Final Master QC is
            # already complete; sidecar issues are visible without rolling back
            # the accepted primary video or triggering a new provider call.
            try:
                from clean_v2.delivery_readiness import audit_delivery
                delivery_readiness = audit_delivery(
                    output_dir, fmt=str(brief["format"]),
                    expected_sha256=str(final_report["sha256"]),
                )
                if delivery_readiness.get("status") != "complete":
                    print(
                        "::warning title=delivery-readiness::"
                        + ",".join(delivery_readiness.get("review_reasons") or []),
                        flush=True,
                    )
            except Exception as delivery_audit_exc:
                print(
                    f"::warning title=delivery-readiness-unavailable::"
                    f"{type(delivery_audit_exc).__name__}:{str(delivery_audit_exc)[:160]}",
                    flush=True,
                )

            # Narrative/template history represents delivered videos, not failed
            # attempts that happened to reach Planning.
            if str(brief["format"]) in {"film", "short"}:
                record_narrative_format(
                    narrative_history_path,
                    str(brief["format"]),
                    str(
                        plan.get("short_template")
                        if str(brief["format"]) == "short"
                        else plan.get("narrative_format") or ""
                    ),
                )

            from clean_v2.simple_mode import is_simple_mode, write_simple_report

            simple_report = (
                write_simple_report(output_dir, fmt=str(brief["format"]))
                if is_simple_mode()
                else None
            )
            if simple_report is not None:
                journal.payload["run_mode"] = "simple"
                journal.payload["simple_mode_report"] = simple_report
            journal.complete(
                final_file=final_path.name,
                final_sha256=final_report["sha256"],
                final_duration_seconds=final_report["duration_seconds"],
                text_audit_status=text_audit_report.get("status"),
                audio_mastering_status=audio_mastering_report.get("status"),
                visual_qa_status=visual_qa_report.get("status"),
                final_composition_visual_qa_status=final_composition_qa_report.get("status"),
                opening_director_status=opening_report.get("status"),
                cinematic_v2_status=cinematic_report.get("status"),
                identity_media_status=identity_media_report.get("status"),
                final_master_qc_status=final_master_report.get("status"),
                cover_lite_status=cover_report.get("status"),
                podcast_short_status=podcast_short_report.get("status"),
                podcast_short_cover_status=podcast_short_cover_report.get("status"),
                long_short_status=long_short_report.get("status"),
                long_short_cover_status=long_short_cover_report.get("status"),
                provider_wire_attempts=sum(
                    1
                    for item in getattr(self.router, "events", [])
                    if item.get("wire_attempted") is True
                ),
            )
            return {
                "status": "pass",
                "output_dir": str(output_dir),
                "final_file": str(final_path),
                "duration_seconds": final_report["duration_seconds"],
                "sha256": final_report["sha256"],
                "text_audit_status": text_audit_report.get("status"),
                "audio_mastering_status": audio_mastering_report.get("status"),
                "visual_qa_status": visual_qa_report.get("status"),
                "opening_director_status": opening_report.get("status"),
                "cinematic_v2_status": cinematic_report.get("status"),
                "final_master_qc_status": final_master_report.get("status"),
                "cover_lite_status": cover_report.get("status"),
                "podcast_short_status": podcast_short_report.get("status"),
                "podcast_short_cover_status": podcast_short_cover_report.get("status"),
                "long_short_status": long_short_report.get("status"),
                "long_short_cover_status": long_short_cover_report.get("status"),
            }
        except SceneReviewPending as pending:
            # Not a failure: the run stopped on purpose so the owner can pick scenes.
            journal.payload["status"] = PENDING_SCENE_REVIEW_STATUS
            journal.payload["finished_at"] = _utc_now()
            journal.payload["scene_review_id"] = str(pending)
            journal._write()
            self._write_runtime_events(output_dir)
            return {
                "status": PENDING_SCENE_REVIEW_STATUS,
                "output_dir": str(output_dir),
                "scene_review_id": str(pending),
            }
        except Exception:
            # Post-render layers rewrite cta-plan.json / rights-manifest.json after the
            # checkpoint was authenticated. A failure there must not invalidate the
            # already-paid voice checkpoint, so put the authenticated bytes back.
            _restore_checkpoint_mutable_files(output_dir, post_render_snapshot)
            self._write_runtime_events(output_dir)
            raise
