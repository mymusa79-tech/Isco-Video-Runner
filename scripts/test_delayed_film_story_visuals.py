"""A delayed-identity Film must show its authored scenes before the logo card, not freeze on the hook picture."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from clean_v2 import media
from clean_v2.identity_sequence import PRAYER_SENTENCE

S1 = "افتتاح الحلقة هنا. أول فكرة في القصة. ثاني فكرة في القصة. ثالث فكرة في القصة."
S2 = "رابع فكرة في القصة. جسر قصير قبل البطاقة."
S3 = "فكرة بعد الدعاء الأولى. فكرة بعد الدعاء الثانية."


def build(root: Path, *, fmt="film", with_intro=True):
    anchors = {"a": "افتتاح الحلقة هنا.", "b": "أول فكرة في القصة.", "c": "ثالث فكرة في القصة.",
               "d": "رابع فكرة في القصة.", "e": "فكرة بعد الدعاء الأولى.", "f": "فكرة بعد الدعاء الثانية."}
    sections = {"s1": S1, "s2": S2 + " " + PRAYER_SENTENCE + " " + S3}
    plan = [("a", "s1", "hook"), ("b", "s1", "body"), ("c", "s1", "body"),
            ("d", "s2", "body"), ("e", "s2", "body"), ("f", "s2", "body")]
    rows = [{"local_file": f"{k}.mp4", "section_id": sid, "role": role, "beat_id": k,
             "writer_anchor_ar": anchors[k]} for k, sid, role in plan]
    (root / "rights-manifest.json").write_text(json.dumps({"assets": rows}))
    (root / "script.json").write_text(json.dumps({"sections": [{"id": k, "narration": v} for k, v in sections.items()]}))
    events = [{"kind": "hook", "start": 0, "end": 4}, {"kind": "post_hook_silence", "start": 4, "end": 4.5}]
    if with_intro:
        events.append({"kind": "intro", "start": 30, "end": 34})
    events += [{"kind": "prayer", "start": 34, "end": 38}, {"kind": "post_prayer_silence", "start": 38, "end": 39},
               {"kind": "topic", "start": 39, "end": 60}]
    timeline = {"format": fmt, "template": "direct_cinematic", "identity_events": events,
                "section_events": [{"section_id": "s1", "start": 0, "end": 20}, {"section_id": "s2", "start": 20, "end": 60}]}
    (root / "timeline-first.json").write_text(json.dumps(timeline))
    return [root / f"{k}.mp4" for k, _s, _r in plan], timeline


class DelayedFilmStoryVisualTests(unittest.TestCase):
    def test_every_scene_is_scheduled_and_nothing_overlaps(self):
        with tempfile.TemporaryDirectory() as temp:
            paths, timeline = build(Path(temp))
            slots = media._voice_owned_visual_schedule(Path(temp), paths, timeline)
            self.assertEqual([s["local_file"] for s in slots], [p.name for p in paths])
            self.assertEqual(slots[0]["end"], 4.0)
            self.assertAlmostEqual(slots[1]["start"], 4.5, places=1)
            # nothing may be shown after the card starts until the topic opens
            for slot in slots:
                self.assertTrue(slot["end"] <= 30.05 or slot["start"] >= 38.95, slot)
            for left, right in zip(slots, slots[1:]):
                self.assertLessEqual(left["end"], right["start"] + 1e-6)
            self.assertEqual([s["kind"] for s in slots], ["hook", "story", "story", "story", "topic", "topic"])

    def test_no_picture_lasts_through_the_whole_story_stretch(self):
        with tempfile.TemporaryDirectory() as temp:
            paths, timeline = build(Path(temp))
            slots = media._voice_owned_visual_schedule(Path(temp), paths, timeline)
            self.assertLess(max(s["duration_seconds"] for s in slots), 20)

    def test_podcast_and_card_free_films_keep_the_old_windows(self):
        with tempfile.TemporaryDirectory() as temp:
            paths, timeline = build(Path(temp), fmt="podcast")
            self.assertIsNone(media._delayed_film_story_window(timeline))
        with tempfile.TemporaryDirectory() as temp:
            paths, timeline = build(Path(temp), with_intro=False)
            self.assertIsNone(media._delayed_film_story_window(timeline))


if __name__ == "__main__":
    unittest.main()
