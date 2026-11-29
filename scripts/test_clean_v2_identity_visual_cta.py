from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clean_v2.identity_sequence import (
    PODCAST_CHANNEL_DEFINITION,
    PRAYER_SENTENCE,
    SHORT_CHANNEL_DEFINITION,
    assert_spoken_identity,
    identity_timing_profile,
    identity_asset_paths,
    inject_spoken_identity,
)
from clean_v2 import timeline_render
from clean_v2.visual_cta import _events, _longform_contextual_event


class ApprovedIdentityLiteTests(unittest.TestCase):
    def test_ala_mahl_selects_the_approved_outro_without_changing_other_formats(self) -> None:
        from clean_v2.media import probe_duration

        usual = identity_asset_paths("short")
        ala_mahl = identity_asset_paths("short", template="ala_mahl")
        self.assertEqual(ala_mahl["prayer"], usual["prayer"])
        self.assertEqual(usual["outro"].name, "short_outro.mp4")
        self.assertEqual(hashlib.sha256(ala_mahl["outro"].read_bytes()).hexdigest(),
                         "e841e9261835025afd84af7ad59105dd3d146cddc2b1ae506aca085da0ce4bd0")
        self.assertAlmostEqual(identity_timing_profile("short", template="ala_mahl")["final_silence_seconds"],
                               probe_duration(ala_mahl["outro"]), places=3)
        self.assertEqual(identity_timing_profile("short")["final_silence_seconds"], 2.7)
        self.assertEqual(identity_timing_profile("film", template="ala_mahl"), identity_timing_profile("film"))
        ala_podcast_timing = identity_timing_profile("podcast", template="ala_mahl")
        outside_text_timing = identity_timing_profile("podcast", template="dialogue_qa")
        self.assertEqual(ala_podcast_timing["post_hook_silence_seconds"], 0.75)
        self.assertEqual(ala_podcast_timing["intro_silence_seconds"], 6.00)
        self.assertEqual(ala_podcast_timing["intro_duration_seconds"], 6.00)
        self.assertEqual(outside_text_timing["post_hook_silence_seconds"], 0.25)
        self.assertEqual(outside_text_timing["intro_silence_seconds"], 0.00)
        self.assertEqual(outside_text_timing["intro_duration_seconds"], 2.50)
        self.assertEqual(identity_asset_paths("film", template="ala_mahl"), identity_asset_paths("film"))

    def test_ala_mahl_saved_audio_keeps_its_window_and_is_copied_without_intro(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            timeline = {"template": "ala_mahl", "voice_seconds_measured": 30.0, "identity_events": [
                {"kind": "prayer", "start": 2.0, "end": 4.0},
                {"kind": "post_prayer_silence", "start": 4.0, "end": 4.25},
                {"kind": "outro", "start": 28.75, "end": 30.0},
            ]}
            with mock.patch.object(timeline_render.subprocess, "run") as run:
                timeline_render.render_identity_composition(root / "saved.mp4", root / "out.mp4",
                                                            fmt="short", timeline=timeline)
            command = run.call_args.args[0]
            filters = command[command.index("-filter_complex") + 1]
            self.assertIn(str(identity_asset_paths("short", template="ala_mahl")["outro"]), command)
            self.assertNotIn(str(identity_asset_paths("short")["intro"]), command)
            self.assertNotIn("-stream_loop", command)
            self.assertIn("trim=duration=1.250,setpts=PTS-STARTPTS+28.750/TB[outro]", filters)
            self.assertEqual(command[command.index("-c:a") + 1], "copy")
            self.assertEqual(command[command.index("-t") + 1], "30.000")
            self.assertFalse((root / ".ala-mahl-signature.png").exists())

    def test_short_has_no_logo_or_spoken_definition_window(self) -> None:
        from clean_v2.pipeline import _synthesize_sectioned_voice
        from clean_v2.timeline_first import build_voice_owned_timeline
        from scripts.test_clean_v2 import _FakeVoice

        sections = [
            {"id": "s1", "narration": "لماذا نؤجل الخطوة الأولى؟ هذه هي بداية الموضوع دون تعريف مكرر."},
            {"id": "s2", "narration": "تتغير النتيجة حين نبدأ بفعل واحد صغير وواضح."},
            {"id": "s3", "narration": "اختر عملًا واحدًا الآن. ثم أعطه الوقت الذي يستحقه."},
        ]
        inject_spoken_identity(sections, fmt="short")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _synthesize_sectioned_voice(_FakeVoice(), sections, root / "narration.wav", fmt="short")
            voice = json.loads((root / "voice-sections.json").read_text())
            roles = [c["role"] for s in voice["sections"] for c in s["chunks"]]
            self.assertNotIn("intro_silence", roles)
            self.assertNotIn("channel_identity", roles)  # owner decision: prayer + outro only
            self.assertNotIn("pre_topic_silence", roles)
            self.assertEqual(roles[:5], ["hook", "post_hook_silence", "prayer", "post_prayer_silence", "topic"])
            timeline = build_voice_owned_timeline(output_dir=root, narration_path=root / "narration.wav", fmt="short")
            kinds = [e["kind"] for e in timeline["identity_events"]]
            self.assertNotIn("intro", kinds)
            self.assertIn("outro", kinds)

    def test_short_spoken_order_is_hook_prayer_topic_without_channel_definition(self) -> None:
        sections = [
            {
                "id": "s1",
                "narration": (
                    "قد لا تكون المشكلة في الدافع نفسه. "
                    "حين تتوقف قليلًا ترى ما يحدث بوضوح."
                ),
            },
            {
                "id": "s2",
                "narration": "السبب العملي يبدأ حين تربط الحركة بالشعور.",
            },
            {
                "id": "s3",
                "narration": "ابدأ بخطوة واحدة واضحة الآن.",
            },
        ]
        inject_spoken_identity(sections, fmt="short")
        first = sections[0]["narration"]
        self.assertTrue(first.startswith("قد لا تكون المشكلة في الدافع نفسه. حين تتوقف قليلًا ترى ما يحدث بوضوح. "))
        self.assertEqual(first.count(PRAYER_SENTENCE), 1)
        self.assertEqual(first.count(SHORT_CHANNEL_DEFINITION), 0)  # owner decision: prayer + outro only
        assert_spoken_identity(sections, fmt="short")
        # Owner order (27 Oct 2026): the prayer waits for the first TWO sentences.
        self.assertTrue(first.endswith(f"حين تتوقف قليلًا ترى ما يحدث بوضوح. {PRAYER_SENTENCE}"))

    def test_short_prayer_waits_for_two_sentences_even_in_a_longer_first_section(self) -> None:
        sections = [
            {"id": "s1", "narration": "فتحت الهاتف لدقيقة فمرّت ساعة. لماذا يحدث هذا كل مرة؟ لأن الشاشة تبدأ قبلك."},
            {"id": "s2", "narration": "ابدأ بخطوة واحدة واضحة الآن."},
        ]
        inject_spoken_identity(sections, fmt="short")
        assert_spoken_identity(sections, fmt="short")
        first = sections[0]["narration"]
        self.assertEqual(first.count(PRAYER_SENTENCE), 1)
        self.assertTrue(first.startswith(
            f"فتحت الهاتف لدقيقة فمرّت ساعة. لماذا يحدث هذا كل مرة؟ {PRAYER_SENTENCE} لأن الشاشة"))
        # An old placement (prayer after one sentence) no longer passes the order check.
        bad = [{"id": "s1", "narration": f"فتحت الهاتف. {PRAYER_SENTENCE} لماذا؟ لأن الشاشة تبدأ."},
               {"id": "s2", "narration": "ابدأ."}]
        with self.assertRaises(RuntimeError):
            assert_spoken_identity(bad, fmt="short")

    def test_short_spoken_order_normalizes_punctuationless_hook_boundary(self) -> None:
        sections = [
            {"id": "s1", "narration": "قد لا تكون المشكلة في الوقت"},
            {"id": "s2", "narration": "ابدأ بخطوة واحدة واضحة الآن."},
            {"id": "s3", "narration": "ثم راقب ما يتغير."},
        ]
        inject_spoken_identity(sections, fmt="short")
        assert_spoken_identity(sections, fmt="short")

        first = sections[0]["narration"]
        self.assertTrue(first.startswith("قد لا تكون المشكلة في الوقت. "))
        self.assertIn(PRAYER_SENTENCE, first)
        self.assertEqual(first.count(PRAYER_SENTENCE), 1)
        self.assertEqual(first.count(SHORT_CHANNEL_DEFINITION), 0)

    def test_outside_text_podcast_orders_A_hook_B_intro_bridge_prayer_then_B_answer(self) -> None:
        sections = [
            {
                "id": "s1",
                "narration": (
                    "A: لماذا أعرف ما أريد ومع ذلك لا أتحرك؟ "
                    "B: لأن وضوح الهدف لا يلغي احتكاك البداية."
                ),
            },
            {
                "id": "s2",
                "narration": "B: هنا يبدأ الفرق حين تصبح أول حركة قابلة للتنفيذ.",
            },
        ]
        inject_spoken_identity(sections, fmt="podcast", opener="ignored dynamic opener", template="dialogue_qa")
        first = sections[0]["narration"]
        self.assertTrue(first.startswith("A: لماذا أعرف ما أريد"))
        self.assertEqual(first.count(PRAYER_SENTENCE), 1)
        self.assertEqual(first.count(PODCAST_CHANNEL_DEFINITION), 0)
        # Owner order (29 Nov 2026): A hook -> identity overlay + B bridge -> prayer -> B answer.
        self.assertLess(first.index("A: لماذا أعرف ما أريد"), first.index("سأجيبك على هذا"))
        self.assertLess(first.index("سأجيبك على هذا"), first.index(PRAYER_SENTENCE))
        self.assertLess(first.index(PRAYER_SENTENCE), first.index("لأن وضوح الهدف لا يلغي احتكاك البداية"))
        self.assertTrue(sections[1]["narration"].startswith("B: هنا يبدأ الفرق"))
        assert_spoken_identity(sections, fmt="podcast", opener="ignored dynamic opener")

        timing = identity_timing_profile("podcast", template="dialogue_qa")
        self.assertEqual(timing["post_hook_silence_seconds"], 0.25)
        self.assertEqual(timing["intro_silence_seconds"], 0.00)
        self.assertEqual(timing["intro_duration_seconds"], 2.50)
        self.assertEqual(timing["post_prayer_silence_seconds"], 0.65)
        self.assertEqual(timing["pre_topic_silence_seconds"], 0.00)
        self.assertEqual(timing["final_silence_seconds"], 6.50)

    def test_podcast_v8_identity_uses_asset_sfx_without_second_brand_card(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            assets = {kind: root / f"{kind}.mp4" for kind in ("intro", "prayer", "outro")}
            for path in assets.values():
                path.write_bytes(b"fixture" * 300)
            timeline = {"voice_seconds_measured": 30.0, "identity_events": [
                {"kind": "intro", "start": 5.25, "end": 7.75},
                {"kind": "prayer", "start": 7.75, "end": 9.75},
                {"kind": "post_prayer_silence", "start": 9.75, "end": 10.4},
                {"kind": "outro", "start": 23.5, "end": 25.0},
                {"kind": "final_silence", "start": 25.0, "end": 30.0},
            ]}
            with mock.patch.object(timeline_render, "identity_asset_paths", return_value=assets), \
                 mock.patch.object(timeline_render.subprocess, "run") as run:
                timeline_render.render_identity_composition(root / "source.mp4", root / "final.mp4",
                                                           fmt="podcast", timeline=timeline)
            command = run.call_args.args[0]
            filters = command[command.index("-filter_complex") + 1]
            self.assertNotIn("[channel]", filters)
            self.assertNotIn("[identity]", filters)
            self.assertIn("[v2][outro]overlay=0:0", filters)
            self.assertIn("[1:a]atrim=duration=2.500", filters)
            self.assertIn("[3:a]atrim", filters)
            self.assertIn("[0:a][aintro][aoutro]amix", filters)
            self.assertIn("gte(t,7.750)*lt(t,10.400)", filters)
            self.assertIn("[aout]", command)
            self.assertEqual(command[command.index("-t") + 1], "30.000")

    def test_short_identity_mixes_outro_tap_sound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = {kind: root / f"{kind}.mp4" for kind in ("prayer", "outro")}
            for path in assets.values():
                path.write_bytes(b"fixture" * 300)
            timeline = {"voice_seconds_measured": 30.0, "identity_events": [
                {"kind": "prayer", "start": 5.0, "end": 8.0},
                {"kind": "post_prayer_silence", "start": 8.0, "end": 8.25},
                {"kind": "outro", "start": 27.0, "end": 29.2},
            ]}
            with mock.patch.object(timeline_render, "identity_asset_paths", return_value=assets), \
                 mock.patch.object(timeline_render.subprocess, "run") as run:
                timeline_render.render_identity_composition(root / "source.mp4", root / "final.mp4",
                                                           fmt="short", timeline=timeline)
            command = run.call_args.args[0]
            filters = command[command.index("-filter_complex") + 1]
            self.assertIn("[2:a]atrim=duration=2.200", filters)
            self.assertIn("adelay=27000", filters)
            self.assertIn("amix=inputs=2", filters)
            self.assertIn("[aout]", command)

    def test_short_keeps_one_visual_only_social_cta(self) -> None:
        cases = (
            (36.0, "كيف تنهض عندما تفقد الدافع؟", "comment"),
            (24.0, "فكرة عملية", "like"),
        )
        for duration, title, expected_mode in cases:
            with self.subTest(duration=duration):
                events = _events(
                    fmt="short",
                    duration=duration,
                    script={"title": title},
                    authored_mode="none",
                )
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].mode, expected_mode)
                self.assertLess(events[0].x, 540)

    def test_longform_fallback_uses_one_authored_action_only(self) -> None:
        for fmt in ("film", "podcast"):
            with self.subTest(fmt=fmt):
                events = _events(
                    fmt=fmt,
                    duration=240.0,
                    script={"title": "حلقة"},
                    authored_mode="comment",
                )
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].mode, "comment")

    def test_longform_visual_cta_matches_spoken_schedule_and_mode(self) -> None:
        cases = (
            ("film", "comment", "comment"),
            ("podcast", "subscribe", "subscribe_combo"),
        )
        for fmt, authored, expected in cases:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "cta-plan.json").write_text(
                    json.dumps(
                        {
                            "mode": authored,
                            "spoken_text": "CTA منطوقة",
                            "visual_only": False,
                            "schedule": {
                                "start_seconds": 72.0,
                                "end_seconds": 75.6,
                                "anchor_section_id": "s3",
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                events = _longform_contextual_event(
                    output_dir=root,
                    fmt=fmt,
                    duration=180.0,
                )
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].mode, expected)
                self.assertEqual(events[0].start_seconds, 72.0)
                self.assertLess(events[0].x, 960)

    def test_long_cta_count_is_exactly_one_when_authored(self) -> None:
        script = {"title": "حلقة طويلة"}
        for duration in (150.0, 300.0, 600.0):
            with self.subTest(duration=duration):
                events = _events(
                    fmt="film",
                    duration=duration,
                    script=script,
                    authored_mode="comment",
                )
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].mode, "comment")
                self.assertLessEqual(events[0].end_seconds, duration - 10.0)


if __name__ == "__main__":
    unittest.main()
