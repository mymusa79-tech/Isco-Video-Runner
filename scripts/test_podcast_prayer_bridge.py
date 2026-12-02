import io
import json
import tempfile
import wave
import unittest
from pathlib import Path
from unittest.mock import patch

from clean_v2.identity_sequence import (
    identity_timing_profile,
    PODCAST_FALLBACK_BRIDGE,
    PODCAST_PRAYER_MARKER,
    PRAYER_SENTENCE,
    inject_spoken_identity,
)
from clean_v2.media import GeminiOnlyVoiceSynthesizer
from clean_v2.pipeline import _synthesize_sectioned_voice
from clean_v2.pipeline import PODCAST_BRIDGE_GUIDANCE, _podcast_listener_proxy_turns, _podcast_script_word_count, _script_prompt
from clean_v2.ready_production import _identity_template_for_document

HOOK = "A: لماذا نؤجل ما نعرف أنه صحيح؟"
ANSWER = "B: لأن الدماغ يفضل الراحة الآن على المكسب لاحقاً."


def _run(narration, extra=None):
    sections = [{"narration": narration}] + (extra or [])
    inject_spoken_identity(sections, fmt="podcast", template="dialogue_qa", retention_min_words=0)
    return sections


class BridgeInjectionTests(unittest.TestCase):
    def test_ready_zip_outside_text_uses_delayed_identity_contract(self):
        template = _identity_template_for_document({"format": "podcast", "template": ""})
        self.assertEqual(template, "dialogue_qa")
        opening_a = "A: " + " ".join(["تفصيل"] * 260) + "."
        opening_b = " B: " + " ".join(["ملاحظة"] * 260) + "."
        sections = [
            {"narration": opening_a + opening_b},
            {"narration": "A: " + " ".join(["اعتراض"] * 10) + ". B: سأجيبك بوضوح. ثم نكمل الفكرة."},
        ]
        inject_spoken_identity(sections, fmt="podcast", template=template)
        self.assertNotIn(PRAYER_SENTENCE, sections[0]["narration"])
        self.assertIn("سأجيبك بوضوح. " + PRAYER_SENTENCE, sections[1]["narration"])

    def test_retention_floor_crossed_inside_b_turn_uses_first_short_sentence(self):
        opening = "A: " + " ".join(["تفصيل"] * 150) + "."
        long_b = "B: " + " ".join(["ملاحظة"] * 370) + "."
        bridge = " ثم نصل إلى النقطة الأهم الآن."
        sections = [{"narration": opening + " " + long_b + bridge}]
        inject_spoken_identity(sections, fmt="podcast", template="dialogue_qa")
        narration = sections[0]["narration"]
        self.assertIn("النقطة الأهم الآن. " + PODCAST_PRAYER_MARKER, narration)
        self.assertLess(narration.index("ملاحظة ملاحظة"), narration.index(PODCAST_PRAYER_MARKER))
        self.assertEqual(narration.count(PODCAST_PRAYER_MARKER), 1)

    def test_ready_zip_ala_mahl_keeps_legacy_identity_contract(self):
        template = _identity_template_for_document({"format": "podcast", "template": "ala_mahl_dialogue"})
        self.assertEqual(template, "ala_mahl_dialogue")
        timing = identity_timing_profile("podcast", template=template)
        self.assertEqual(timing["intro_silence_seconds"], 6.0)

    def test_dialogue_qa_identity_marker_is_delayed_until_after_520_words(self):
        opening = "A: " + " ".join(["تفصيل"] * 190) + "."
        middle = " B: " + " ".join(["ملاحظة"] * 190) + "."
        bridge = " B: سأجيبك بوضوح."
        continuation = " ثم نكمل الفكرة بالتفصيل."
        sections = [
            {"narration": opening + middle},
            {"narration": " A: " + " ".join(["اعتراض"] * 190) + "." + bridge + continuation},
        ]
        inject_spoken_identity(sections, fmt="podcast", template="dialogue_qa")
        joined = " ".join(item["narration"] for item in sections)
        self.assertEqual(joined.count(PRAYER_SENTENCE), 1)
        self.assertGreater(joined.index(PRAYER_SENTENCE), joined.index("اعتراض"))
        self.assertIn("سأجيبك بوضوح. " + PRAYER_SENTENCE, joined)
        self.assertNotIn(PODCAST_PRAYER_MARKER, joined)
        self.assertIn("ثم نكمل الفكرة بالتفصيل", joined)

    def test_520_word_threshold_never_splits_a_b_sentence_or_connected_clause(self):
        opening = "A: " + " ".join(["تفصيل"] * 260) + "."
        middle = " B: " + " ".join(["ملاحظة"] * 260) + "."
        bridge_sentence = "B: سأجيبك بعد أن أنهي الفكرة كاملة."
        continuation = "ثم أكمل السبب من النقطة التي توقفت عندها."
        sections = [
            {"narration": opening + middle},
            {"narration": " A: " + " ".join(["اعتراض"] * 10) + ". " + bridge_sentence + " " + continuation},
        ]
        inject_spoken_identity(sections, fmt="podcast", template="dialogue_qa")
        joined = " ".join(item["narration"] for item in sections)
        expected = "سأجيبك بعد أن أنهي الفكرة كاملة. " + PRAYER_SENTENCE
        self.assertIn(expected, joined)
        self.assertIn(PRAYER_SENTENCE + " " + continuation, joined)
        self.assertNotIn("كاملة " + PRAYER_SENTENCE, joined)
    def test_podcast_identity_intro_is_shortened_to_two_point_five_seconds(self):
        timing = identity_timing_profile("podcast", template="dialogue_qa")
        self.assertEqual(timing["intro_silence_seconds"], 0.0)
        self.assertEqual(timing["intro_duration_seconds"], 2.5)
    def test_multisentence_a_question_is_complete_before_prayer(self):
        listener = "A: الساعة الواحدة وأربعون دقيقة. أغلقت الهاتف ثلاث مرات. لماذا أرفض النوم؟"
        out = _run(f"{listener} B: سأوضح السبب. {PODCAST_PRAYER_MARKER} {ANSWER}")[0]["narration"]
        self.assertTrue(out.startswith(listener))
        self.assertLess(out.index("لماذا أرفض النوم؟"), out.index(PRAYER_SENTENCE))
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)

    def test_multisentence_a_question_without_marker_is_kept_whole(self):
        listener = "A: الساعة الواحدة. أغلقت الهاتف ثم عدت. لماذا لا أنام؟"
        out = _run(f"{listener} {ANSWER}")[0]["narration"]
        self.assertTrue(out.startswith(listener))
        self.assertLess(out.index("لماذا لا أنام؟"), out.index(PRAYER_SENTENCE))

    def test_valid_marker_keeps_writer_bridge_and_swaps_prayer(self):
        out = _run(f"{HOOK} B: سأشرح لك السبب بهدوء. {PODCAST_PRAYER_MARKER} {ANSWER}")[0]["narration"]
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)
        self.assertNotIn(PODCAST_PRAYER_MARKER, out)
        self.assertNotIn(PODCAST_FALLBACK_BRIDGE, out)
        self.assertLess(out.index("سأشرح لك السبب"), out.index(PRAYER_SENTENCE))
        self.assertLess(out.index(PRAYER_SENTENCE), out.index("لأن الدماغ"))

    def test_first_b_reply_follows_the_prayer_after_the_hook(self):
        # Owner order (29 Nov 2026): A hook -> identity -> prayer -> B's first answer.
        out = _run(f"{HOOK} {ANSWER}")[0]["narration"]
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)
        self.assertIn(PODCAST_FALLBACK_BRIDGE, out)
        self.assertEqual(out.count("B:"), 1)  # bridge + answer remain one B turn
        self.assertEqual([speaker for speaker, _ in _podcast_listener_proxy_turns(out)], ["A", "B"])
        self.assertLess(out.index("لماذا نؤجل"), out.index(PRAYER_SENTENCE))
        self.assertLess(out.index(PRAYER_SENTENCE), out.index("لأن الدماغ"))

    def test_dialogue_continues_with_a_after_the_prayer(self):
        out = _run(f"{HOOK} {ANSWER} A: وماذا أفعل الآن؟ B: ابدأ بخطوة صغيرة.")[0]["narration"]
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)
        self.assertLess(out.index(PRAYER_SENTENCE), out.index("لأن الدماغ"))
        self.assertLess(out.index("لأن الدماغ"), out.index("وماذا أفعل الآن؟"))

    def test_misplaced_marker_is_stripped_and_falls_back(self):
        extra = [{"narration": f"B: تتمة {PODCAST_PRAYER_MARKER} الكلام."}]
        sections = _run(f"{HOOK} {ANSWER}", extra)
        joined = " ".join(s["narration"] for s in sections)
        self.assertNotIn(PODCAST_PRAYER_MARKER, joined)
        self.assertEqual(joined.count(PRAYER_SENTENCE), 1)
        self.assertIn(PODCAST_FALLBACK_BRIDGE, joined)
        self.assertLess(joined.index(PRAYER_SENTENCE), joined.index("لأن الدماغ"))

    def test_bridge_with_question_or_prayer_text_is_rejected(self):
        for bad in ("هل تعرف السبب؟", f"{PRAYER_SENTENCE}"):
            out = _run(f"{HOOK} B: {bad} {PODCAST_PRAYER_MARKER} {ANSWER}")[0]["narration"]
            self.assertNotIn(PODCAST_PRAYER_MARKER, out)
            self.assertEqual(out.count(PRAYER_SENTENCE), 1)

    def test_too_long_bridge_is_rejected(self):
        long = " ".join(["كلمة"] * 20) + "."
        out = _run(f"{HOOK} B: {long} {PODCAST_PRAYER_MARKER} {ANSWER}")[0]["narration"]
        self.assertNotIn(PODCAST_PRAYER_MARKER, out)
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)
        self.assertIn(PODCAST_FALLBACK_BRIDGE, out)
        self.assertLess(out.index(PODCAST_FALLBACK_BRIDGE), out.index(PRAYER_SENTENCE))
        self.assertLess(out.index(PRAYER_SENTENCE), out.index("كلمة كلمة"))

    def test_two_markers_rejected(self):
        out = _run(f"{HOOK} B: سأجيب الآن. {PODCAST_PRAYER_MARKER} {ANSWER} {PODCAST_PRAYER_MARKER}")[0]["narration"]
        self.assertNotIn(PODCAST_PRAYER_MARKER, out)
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)

    def test_writer_prayer_text_is_not_duplicated(self):
        out = _run(f"{HOOK} B: سأشرح لك السبب. {PRAYER_SENTENCE} {PODCAST_PRAYER_MARKER} {ANSWER}")[0]["narration"]
        self.assertEqual(out.count(PRAYER_SENTENCE), 1)


class BridgePromptTests(unittest.TestCase):
    def _brief(self, fmt):
        return {"approved_by_user": True, "approved_topic": "موضوع", "format": fmt,
                "language": "ar", "research_pack": []}

    def _plan(self):
        return {"title": "t", "promise": "p", "cta": "c", "narrative_format": "dialogue_qa",
                "sections": [{"id": "s1", "heading": "h", "purpose": "p", "visual_query_en": "q"}]}

    def test_podcast_prompt_has_bridge_guidance_and_never_names_the_prayer_text(self):
        prompt = _script_prompt(self._brief("podcast"), self._plan())
        self.assertIn(PODCAST_BRIDGE_GUIDANCE, prompt)
        self.assertIn(PODCAST_PRAYER_MARKER, PODCAST_BRIDGE_GUIDANCE)
        self.assertIn("After at least 520 spoken words", PODCAST_BRIDGE_GUIDANCE)
        self.assertIn("do NOT put the prayer marker or identity bridge in the opening", PODCAST_BRIDGE_GUIDANCE)
        self.assertNotIn(PRAYER_SENTENCE, PODCAST_BRIDGE_GUIDANCE)

    def test_word_count_ignores_marker(self):
        a = _podcast_script_word_count({"sections": [{"narration": "كلمة كلمة كلمة"}]})
        b = _podcast_script_word_count({"sections": [{"narration": f"كلمة {PODCAST_PRAYER_MARKER} كلمة كلمة"}]})
        self.assertEqual(a, b)


def _wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x00\x00" * 4096)
    return buf.getvalue()


class BridgeVoiceUnitTests(unittest.TestCase):
    def test_listener_hook_and_b_bridge_are_separate_voice_units(self):
        calls = []

        def tts(_key, transcript, path, *, model, **_kw):
            calls.append(transcript)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(_wav())
            return Path(path)

        def concat(inputs, target, *a, **k):
            Path(target).write_bytes(_wav())
            return Path(target)

        listener = ("A: الساعة الواحدة وأربعون دقيقة. أغلقت الهاتف ثلاث مرات، "
                    "ثم عدت إليه. غدًا عمل مبكر، فلماذا أرفض النوم؟")
        sections = _run(f"{listener} B: سأجيبك بهدوء. {PODCAST_PRAYER_MARKER} {ANSWER}")
        sections[0]["id"] = "s1"
        with tempfile.TemporaryDirectory() as tmp:
            synth = GeminiOnlyVoiceSynthesizer("gemini-test-key")
            with patch("clean_v2.media._gemini38_synthesize", side_effect=tts), patch(
                "clean_v2.media.time.sleep"
            ), patch("clean_v2.pipeline.concat_wav_parts", side_effect=concat):
                _synthesize_sectioned_voice(
                    synth, sections, Path(tmp) / "n.wav", fmt="podcast", require_charon_only=True
                )
        question_calls = [c for c in calls if "الساعة الواحدة" in c]
        self.assertEqual(len(question_calls), 1)
        self.assertIn("غدًا عمل مبكر، فلماذا أرفض النوم؟", question_calls[0])
        self.assertNotIn(PRAYER_SENTENCE, question_calls[0])
        # The A hook is isolated; B's short bridge is voiced after the intro and before prayer.
        self.assertNotIn("سأجيبك بهدوء", question_calls[0])
        bridge_call = next(c for c in calls if "سأجيبك بهدوء" in c)
        prayer_call = next(c for c in calls if PRAYER_SENTENCE in c)
        self.assertNotIn(PRAYER_SENTENCE, bridge_call)
        self.assertLess(calls.index(question_calls[0]), calls.index(bridge_call))
        self.assertLess(calls.index(bridge_call), calls.index(prayer_call))
        self.assertEqual(sum(PRAYER_SENTENCE in c for c in calls), 1)

    def test_bridge_is_voiced_by_charon_with_prayer_after_question(self):
        calls = []

        def tts(_key, transcript, path, *, model, **_kw):
            calls.append(transcript)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(_wav())
            return Path(path)

        def concat(inputs, target, *a, **k):
            Path(target).write_bytes(_wav())
            return Path(target)

        sections = _run(f"{HOOK} B: سأشرح لك السبب بهدوء. {PODCAST_PRAYER_MARKER} {ANSWER}")
        sections[0]["id"] = "s1"
        with tempfile.TemporaryDirectory() as tmp:
            synth = GeminiOnlyVoiceSynthesizer("gemini-test-key")
            with patch("clean_v2.media._gemini38_synthesize", side_effect=tts), patch(
                "clean_v2.media.time.sleep"
            ), patch("clean_v2.pipeline.concat_wav_parts", side_effect=concat):
                _synthesize_sectioned_voice(
                    synth, sections, Path(tmp) / "n.wav", fmt="podcast", require_charon_only=True
                )
        joined = "\n".join(calls)
        self.assertEqual(joined.count(PRAYER_SENTENCE), 1)
        self.assertLess(joined.index("سأشرح لك السبب"), joined.index(PRAYER_SENTENCE))
        question_call = next(c for c in calls if "لماذا نؤجل" in c)
        bridge_call = next(c for c in calls if "سأشرح لك السبب" in c)
        prayer_call = next(c for c in calls if PRAYER_SENTENCE in c)
        answer_call = next(c for c in calls if "لأن الدماغ" in c)
        self.assertNotIn("سأشرح لك السبب", question_call)
        self.assertNotIn(PRAYER_SENTENCE, question_call)
        self.assertLess(calls.index(question_call), calls.index(bridge_call))
        self.assertLess(calls.index(bridge_call), calls.index(prayer_call))
        self.assertLess(calls.index(prayer_call), calls.index(answer_call))

    def test_a_hook_then_bridge_prayer_then_b_answer_and_rest(self):
        calls = []

        def tts(_key, transcript, path, *, model, **_kw):
            calls.append(transcript)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(_wav())
            return Path(path)

        def concat(inputs, target, *a, **k):
            Path(target).write_bytes(_wav())
            return Path(target)

        sections = _run(f"{HOOK} {ANSWER} A: وماذا أفعل الآن؟ B: ابدأ بخطوة صغيرة.")
        sections[0]["id"] = "s1"
        with tempfile.TemporaryDirectory() as tmp:
            synth = GeminiOnlyVoiceSynthesizer("gemini-test-key")
            with patch("clean_v2.media._gemini38_synthesize", side_effect=tts), patch(
                "clean_v2.media.time.sleep"
            ), patch("clean_v2.pipeline.concat_wav_parts", side_effect=concat):
                _synthesize_sectioned_voice(
                    synth, sections, Path(tmp) / "n.wav", fmt="podcast", require_charon_only=True
                )
            voice = json.loads((Path(tmp) / "voice-sections.json").read_text())
            roles = [chunk["role"] for section in voice["sections"] for chunk in section["chunks"]]
            self.assertIn("intro_bridge", roles)
            self.assertNotIn("intro_silence", roles)
            self.assertLess(roles.index("hook"), roles.index("intro_bridge"))
            self.assertLess(roles.index("intro_bridge"), roles.index("prayer"))
        opening = next(c for c in calls if "لماذا نؤجل" in c)
        bridge = next(c for c in calls if PODCAST_FALLBACK_BRIDGE in c)
        prayer = next(c for c in calls if PRAYER_SENTENCE in c)
        topic = next(c for c in calls if "لأن الدماغ" in c and "وماذا أفعل الآن" in c)
        self.assertNotIn("لأن الدماغ", opening)
        self.assertNotIn(PRAYER_SENTENCE, opening)
        self.assertLess(calls.index(opening), calls.index(bridge))
        self.assertLess(calls.index(bridge), calls.index(prayer))
        self.assertLess(calls.index(prayer), calls.index(topic))
        self.assertLess(topic.index("لأن الدماغ"), topic.index("وماذا أفعل الآن"))


if __name__ == "__main__":
    unittest.main()
