from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clean_v2 import film_captions, pipeline, production_package as package
from clean_v2.identity_sequence import (
    PRAYER_SENTENCE, STORY_NO_DEFINITION_OPENER, assert_spoken_identity,
    identity_timing_profile, inject_spoken_identity,
)
from clean_v2.timeline_first import _identity_events
from clean_v2.timeline_render import render_identity_composition
from scripts.test_production_package import manifest


def _sections(words_first=560):
    first = "لو اختفيت غدًا من يلاحظ أولًا؟ ومن يتظاهر أنه لم يلاحظ؟ " + " ".join(
        f"في الخطوة رقم {k} تعلّم شيئًا جديدًا عن نفسه." for k in range(words_first // 9))
    return [
        {"id": "s1", "narration": first + " توقف هنا لحظة."},
        {"id": "s2", "narration": " ".join(f"ثم جاءت الفكرة رقم {k} وبقيت معه طويلًا." for k in range(30))},
    ]


class DelayedFilmIdentityTests(unittest.TestCase):
    def test_prayer_waits_for_the_retention_floor_and_follows_a_short_bridge(self):
        sections = _sections()
        inject_spoken_identity(sections, fmt="film", opener=STORY_NO_DEFINITION_OPENER, closer="", delayed_identity=True)
        assert_spoken_identity(sections, fmt="film", opener=STORY_NO_DEFINITION_OPENER, closer="", delayed_identity=True)
        whole = " ".join(s["narration"] for s in sections)
        before, after = whole.split(PRAYER_SENTENCE)
        self.assertEqual(whole.count(PRAYER_SENTENCE), 1)
        self.assertGreaterEqual(len(before.split()), 520)
        bridge = before.strip().rsplit(". ", 1)[-1]
        self.assertTrue(2 <= len(bridge.split()) <= 14 and "؟" not in bridge)
        self.assertGreaterEqual(len(after.split()), 50)

    def test_no_valid_bridge_fails_closed(self):
        sections = [{"id": "s1", "narration": "جملة قصيرة. " * 10}]
        with self.assertRaises(RuntimeError):
            inject_spoken_identity(sections, fmt="film", opener="", closer="", delayed_identity=True)

    def test_other_formats_keep_their_old_identity(self):
        sections = [{"id": "s1", "narration": "الهوك هنا بجملة كاملة. " + "ثم يكمل الكلام. " * 30}]
        inject_spoken_identity(sections, fmt="film", opener=STORY_NO_DEFINITION_OPENER, closer="")
        self.assertIn(PRAYER_SENTENCE, sections[0]["narration"][:200])

    def test_voice_units_order_hook_topic_bridge_prayer_topic_outro(self):
        sections = _sections()
        inject_spoken_identity(sections, fmt="film", opener=STORY_NO_DEFINITION_OPENER, closer="ختام الحلقة.", delayed_identity=True)
        units = []
        for i, s in enumerate(sections, 1):
            text = s["narration"]
            units += pipeline._film_delayed_voice_units(
                text, text.find(PRAYER_SENTENCE), first_section=i == 1,
                last_section=i == len(sections), closer="ختام الحلقة.")
        roles = [role for role, _ in units]
        self.assertEqual(roles[0], "hook")
        self.assertEqual(roles.count("intro_bridge"), 1)
        self.assertEqual(roles.count("prayer"), 1)
        self.assertLess(roles.index("intro_bridge"), roles.index("prayer"))
        self.assertEqual(roles[roles.index("intro_bridge") + 1], "prayer")
        self.assertEqual(roles[-1], "outro")
        self.assertIn("topic", roles[1:roles.index("intro_bridge")])
        self.assertEqual("".join(t for _, t in units).replace(" ", "").replace("\n", ""),
                         " ".join(s["narration"] for s in sections).replace(" ", ""))

    def test_timeline_places_card_over_bridge_then_prayer(self):
        units = [
            {"role": "hook", "start": 0.0, "end": 4.0},
            {"role": "post_hook_silence", "start": 4.0, "end": 4.35},
            {"role": "topic", "start": 4.35, "end": 240.0},
            {"role": "intro_bridge", "start": 240.0, "end": 244.0},
            {"role": "prayer", "start": 244.0, "end": 248.0},
            {"role": "post_prayer_silence", "start": 248.0, "end": 248.45},
            {"role": "topic", "start": 248.45, "end": 400.0},
            {"role": "outro", "start": 400.0, "end": 405.0},
            {"role": "final_silence", "start": 405.0, "end": 408.5},
        ]
        events = {e["kind"]: e for e in _identity_events(units, voice_seconds=408.5, require_identity=True, fmt="film")}
        self.assertEqual(events["intro"]["start"], 240.0)
        self.assertAlmostEqual(events["intro"]["end"] - events["intro"]["start"],
                               identity_timing_profile("film")["intro_duration_seconds"] if 3.5 <= 4.0 else 4.0, places=2)
        self.assertLessEqual(events["intro"]["end"], events["prayer"]["start"])
        self.assertNotIn("channel_identity", events)

    def test_render_overlays_card_on_speech_without_touching_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = {}
            for name in ("intro", "prayer", "outro"):
                assets[name] = root / f"{name}.asset"
                assets[name].write_bytes(b"A" * 2048)
            timeline = {"voice_seconds_measured": 40.0, "identity_events": [
                {"kind": "intro", "start": 20.0, "end": 23.5},
                {"kind": "prayer", "start": 24.0, "end": 27.0},
                {"kind": "outro", "start": 36.0, "end": 40.0},
                {"kind": "final_silence", "start": 36.0, "end": 40.0}]}
            with mock.patch("clean_v2.timeline_render.identity_asset_paths", return_value=assets), \
                 mock.patch("clean_v2.timeline_render.subprocess.run") as run:
                render_identity_composition(root / "s.mp4", root / "d.mp4", fmt="film", timeline=timeline)
        command = run.call_args.args[0]
        filters = command[command.index("-filter_complex") + 1]
        self.assertIn("[0:v][intro]overlay", filters)
        self.assertIn("gte(t,20.000)*lt(t,23.500)", filters)
        self.assertNotIn("amix", filters)
        self.assertNotIn("alpha=1", filters)          # identity pieces stay fully opaque
        self.assertNotIn("fade=t=out", filters)
        self.assertEqual(command[command.index("-map", command.index("[vout]")) + 1], "0:a:0")

    def test_ala_mahl_story_identity_sound_is_mixed_not_dropped(self):
        # The approved story intro/outro carry sound; a silent outro tail is an interior
        # audio dropout that Final Master QC blocks.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = {}
            for key, name in (("intro", "intro_story_16x9.mp4"), ("prayer", "prayer.asset"), ("outro", "outro_story_16x9.mp4")):
                assets[key] = root / name
                assets[key].write_bytes(b"A" * 2048)
            timeline = {"voice_seconds_measured": 40.0, "identity_events": [
                {"kind": "intro", "start": 20.0, "end": 23.5},
                {"kind": "prayer", "start": 24.0, "end": 27.0},
                {"kind": "outro", "start": 34.0, "end": 40.0},
                {"kind": "final_silence", "start": 34.0, "end": 40.0}]}
            with mock.patch("clean_v2.timeline_render.identity_asset_paths", return_value=assets), \
                 mock.patch("clean_v2.timeline_render.subprocess.run") as run:
                render_identity_composition(root / "s.mp4", root / "d.mp4", fmt="film", timeline=timeline)
        command = run.call_args.args[0]
        filters = command[command.index("-filter_complex") + 1]
        self.assertIn("adelay=34000:all=1", filters)
        self.assertIn("adelay=20000:all=1", filters)
        self.assertIn("amix=inputs=3", filters)
        self.assertEqual(command[command.index("-map", command.index("[vout]")) + 1], "[aout]")
        self.assertNotIn("copy", command[command.index("-c:a"):command.index("-c:a") + 2])

    def test_film_captions_use_the_unboxed_podcast_look_one_step_larger(self):
        from clean_v2.podcast_captions import FONT_SIZE as podcast_size
        self.assertGreater(film_captions.FONT_SIZE, podcast_size)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "timeline-first.json").write_text(json.dumps(
                {"identity_events": [{"kind": "intro", "start": 1, "end": 2}]}), encoding="utf-8")
            self.assertTrue(film_captions._is_delayed_film(root))
        ass = film_captions.build_plain_ass(
            [{"start": 0.0, "end": 3.0, "text": "لا تعتذر لمن ينتظر"}],
            speaker_colours=True, font_size=film_captions.FONT_SIZE, fmt="podcast")
        self.assertIn(",1,4,1,2,", ass)            # BorderStyle 1: outline, no rectangle
        self.assertIn(r"\fs90", ass)

    def test_manifest_contract_needs_a_valid_bridge_after_the_retention_floor(self):
        doc = manifest("film")
        package.validate_manifest(copy.deepcopy(doc))
        short = copy.deepcopy(doc)
        short["script"]["sections"][0]["text"] = "قصير جدًا لا يكفي. " * 3
        short["scenes"][0]["start_text"] = "قصير جدًا لا يكفي."
        with self.assertRaises(Exception):
            package.validate_manifest(short)


if __name__ == "__main__":
    unittest.main()
