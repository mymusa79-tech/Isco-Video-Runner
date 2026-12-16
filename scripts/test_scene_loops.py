"""Film / Podcast packages may give every scene its own approved loop clip (assets/loop_01.mp4 ...)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clean_v2 import media, owner_art, production_package as package
from clean_v2.owner_pack import OwnerPackError
from scripts.test_approved_loop_clip import clip
from scripts.test_production_package import archive_bytes, manifest


def looped(fmt="film"):
    doc = manifest(fmt)
    for number, scene in enumerate(doc["scenes"], 1):
        scene["loop"] = f"assets/loop_{number:02d}.mp4"
    return doc


def files(doc, data, skip=()):
    return {scene["loop"]: data for scene in doc["scenes"] if "loop" in scene and scene["loop"] not in skip}


def pack(doc, data, **kw):
    return archive_bytes(doc, extra=kw.get("extra", files(doc, data)), size=(320, 180))


class ScenePackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._temporary.name)
        cls.good = clip(cls.folder)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def rejected(self, doc, data=None, **kw):
        with self.assertRaises(OwnerPackError):
            package.inspect_archive(pack(doc, data or self.good, **kw))

    def test_film_accepts_one_loop_per_scene(self):
        checked = package.inspect_archive(pack(looped(), self.good))
        for number in range(1, 6):
            self.assertIn(f"assets/loop_{number:02d}.mp4", checked["asset_sha256"])

    def test_cannot_mix_with_the_single_loop_or_partial_loops(self):
        mixed = looped(); mixed["loop"] = "assets/loop.mp4"
        self.rejected(mixed, extra={**files(mixed, self.good), "assets/loop.mp4": self.good})
        partial = looped(); del partial["scenes"][2]["loop"]
        self.rejected(partial)
        repeated = looped(); repeated["scenes"][1]["loop"] = repeated["scenes"][0]["loop"]
        self.rejected(repeated)

    def test_names_files_and_clips_must_be_exact(self):
        badname = looped(); badname["scenes"][0]["loop"] = "assets/loop_1.mp4"
        self.rejected(badname)
        doc = looped()
        self.rejected(doc, extra=files(doc, self.good, skip={"assets/loop_03.mp4"}))
        self.rejected(doc, extra={**files(doc, self.good), "assets/loop_09.mp4": self.good})
        self.rejected(doc, clip(self.folder, audio=True, name="a.mp4"))
        self.rejected(doc, clip(self.folder, seconds=1, name="b.mp4"))

    def test_only_film_or_podcast_without_stock(self):
        self.rejected(looped("short"))
        stocked = looped(); stocked["scenes"][0]["stock"] = {"query_en": "man using phone at night"}
        self.rejected(stocked)

    def test_packages_without_loops_are_unchanged(self):
        package.inspect_archive(archive_bytes(manifest("film"), size=(320, 180)))


class SceneIntervalTests(unittest.TestCase):
    def test_identity_gaps_continue_the_scene_before_them(self):
        ids = ["s1", "__identity__", "s2", "s2", "__identity__"]
        self.assertEqual(media._scene_loop_intervals(ids, [4, 1, 3, 2, 6], ["s1", "s2"]),
                         [("s1", 5.0), ("s2", 11.0)])

    def test_a_leading_gap_belongs_to_the_first_scene_and_unknown_sections_stop(self):
        self.assertEqual(media._scene_loop_intervals(["__identity__", "s1"], [2, 3], ["s1"]), [("s1", 5.0)])
        with self.assertRaisesRegex(RuntimeError, "approved_scene_loop_section_missing"):
            media._scene_loop_intervals(["s9"], [1], ["s1"])

    def test_a_declared_but_missing_clip_stops_the_render(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "production.json").write_text(json.dumps(looped()), encoding="utf-8")
            with mock.patch.dict(os.environ, {owner_art.ART_DIR_ENV: str(output / "nowhere")}):
                with self.assertRaisesRegex(RuntimeError, "approved_loop_clip_missing"):
                    media._approved_scene_loops(output, "film")


class SceneRenderTests(unittest.TestCase):
    def test_each_scene_plays_its_own_loop_and_identity_gaps_keep_the_previous_one(self):
        colors = ["red", "blue", "green"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            art, output = root / "art", root / "out"
            (art / "assets").mkdir(parents=True)
            output.mkdir()
            doc = looped()
            doc["scenes"] = doc["scenes"][:3]
            for number, color in enumerate(colors, 1):
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:size=1280x720:rate=30",
                                "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                                str(art / "assets" / f"loop_{number:02d}.mp4")], check=True)
            (output / "production.json").write_text(json.dumps(doc), encoding="utf-8")
            (output / "timeline-first.json").write_text(json.dumps({
                "status": "pass", "template": "direct_cinematic",
                "identity_events": [{"kind": "hook", "start": 0.0, "end": 2.0}, {"kind": "topic", "start": 2.0, "end": 9.0}],
                "section_events": [{"section_id": "s1", "start": 0.0, "end": 4.0}]}), encoding="utf-8")
            narration = output / "narration.wav"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=200", "-t", "9",
                            str(narration)], check=True)
            stills = []
            for index in range(3):
                still = output / f"visual-owner-{index}.mp4"
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:size=1280x720:rate=30",
                                "-t", "3", "-pix_fmt", "yuv420p", str(still)], check=True)
                stills.append(still)
            slots = [{"section_id": f"s{i + 1}", "path": stills[i], "start": start, "end": end,
                      "duration_seconds": end - start}
                     for i, (start, end) in enumerate([(0.0, 3.0), (4.0, 6.0), (6.5, 9.0)])]
            with mock.patch.dict(os.environ, {owner_art.ART_DIR_ENV: str(art)}), \
                 mock.patch.object(media, "_pacing_section_ids", return_value=["s1", "s2", "s3"]), \
                 mock.patch.object(media, "_voice_owned_visual_schedule", return_value=slots), \
                 mock.patch.object(media, "_extend_last_slot_to_terminal"), \
                 mock.patch("clean_v2.timeline_render.render_identity_composition",
                            side_effect=lambda source, destination, **kw: shutil.copy(source, destination)):
                final = media.render_video(narration, stills, output / "final.mp4", "film")
            self.assertAlmostEqual(media.probe_duration(final), 9.0, delta=0.2)

            def dominant(at):
                raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(final), "-frames:v", "1",
                                      "-vf", "scale=16:9", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                                     check=True, capture_output=True).stdout
                means = [sum(raw[i::3]) / (len(raw) // 3) for i in range(3)]
                return means.index(max(means))

            self.assertEqual(dominant(1.0), 0)   # s1: red
            self.assertEqual(dominant(3.6), 0)   # identity gap keeps the scene before it
            self.assertEqual(dominant(5.0), 2)   # s2: blue
            self.assertEqual(dominant(8.0), 1)   # s3: green


if __name__ == "__main__":
    unittest.main()
