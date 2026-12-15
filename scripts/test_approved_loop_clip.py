"""Optional assets/loop.mp4 replaces the single still of a Film / Podcast package."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from clean_v2 import loop_clip, media, owner_art, production_package as package
from clean_v2.owner_pack import OwnerPackError
from scripts.test_production_package import archive_bytes, manifest


def clip(folder: Path, *, seconds=3, size="1280x720", audio=False, name="loop.mp4") -> bytes:
    path = folder / name
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30"]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=220", "-c:a", "aac"]
    command += ["-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(command, check=True, timeout=120)
    return path.read_bytes()


def loop_manifest(fmt="film"):
    doc = manifest(fmt)
    for scene in doc["scenes"]:
        scene["asset"] = "assets/scene_01.png"
    doc["loop"] = "assets/loop.mp4"
    return doc


def pack(doc, data):
    return archive_bytes(doc, extra=None if data is None else {"assets/loop.mp4": data}, size=(320, 180))


class LoopClipPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._temporary.name)
        cls.good = clip(cls.folder)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def rejected(self, doc, data):
        with self.assertRaises(OwnerPackError):
            package.inspect_archive(pack(doc, data))

    def test_film_and_podcast_accept_one_silent_loop(self):
        for fmt in ("film", "podcast"):
            checked = package.inspect_archive(pack(loop_manifest(fmt), self.good))
            self.assertIn("assets/loop.mp4", checked["asset_sha256"])

    def test_pure_python_probe_matches_the_clip_without_ffmpeg(self):
        with mock.patch.object(loop_clip.shutil, "which", return_value=None):
            self.assertEqual(loop_clip.problem(self.good), "")
        info = loop_clip.probe(self.good)
        self.assertEqual(info["sizes"], [(1280, 720)])
        self.assertAlmostEqual(info["seconds"], 3.0, delta=0.1)

    def test_bad_clips_are_rejected_and_never_fall_back_silently(self):
        for data in (b"not a video", self.good[: len(self.good) // 2],
                     clip(self.folder, audio=True, name="a.mp4"), clip(self.folder, seconds=1, name="b.mp4"),
                     clip(self.folder, size="720x1280", name="c.mp4"), clip(self.folder, size="640x360", name="d.mp4")):
            self.rejected(loop_manifest(), data)

    def test_declaration_and_file_must_agree(self):
        self.rejected(loop_manifest(), None)
        undeclared = loop_manifest()
        del undeclared["loop"]
        self.rejected(undeclared, self.good)

    def test_only_one_picture_film_or_podcast_may_declare_it(self):
        self.rejected(loop_manifest("short"), self.good)
        two_pictures = loop_manifest()
        two_pictures["scenes"][1]["asset"] = "assets/scene_02.png"
        self.rejected(two_pictures, self.good)
        stocked = loop_manifest()
        stocked["scenes"][0]["stock"] = {"query_en": "man using phone at night"}
        self.rejected(stocked, self.good)

    def test_packages_without_a_loop_are_unchanged(self):
        package.inspect_archive(archive_bytes(manifest("film"), size=(320, 180)))


class LoopClipRenderTests(unittest.TestCase):
    def test_render_repeats_the_clip_for_the_whole_narration_without_restarting_per_scene(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            art, output = root / "art", root / "out"
            (art / "assets").mkdir(parents=True)
            output.mkdir()
            clip(art / "assets", size="1280x720")
            (output / "production.json").write_text(json.dumps(loop_manifest()), encoding="utf-8")
            narration = output / "narration.wav"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=200", "-t", "10",
                            str(narration)], check=True)
            stills = []
            for index in range(2):
                still = output / f"visual-owner-{index}.mp4"
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:size=1280x720:rate=30",
                                "-t", "6", "-pix_fmt", "yuv420p", str(still)], check=True)
                stills.append(still)
            with mock.patch.dict(os.environ, {owner_art.ART_DIR_ENV: str(art)}):
                final = media.render_video(narration, stills, output / "final.mp4", "film")
            self.assertAlmostEqual(media.probe_duration(final), 10.0, delta=0.2)

            def frame(at):
                return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(final), "-frames:v", "1",
                                       "-vf", "scale=160:90", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                                      check=True, capture_output=True).stdout

            def difference(a, b):
                return sum(abs(x - y) for x, y in zip(a, b)) / len(a)

            # Same phase one loop (3 s) apart, even across the two-scene boundary.
            self.assertLess(difference(frame(1.0), frame(7.0)), 6.0)
            self.assertGreater(difference(frame(1.0), frame(2.5)), 6.0)
            red = bytes((255, 0, 0)) * (160 * 90)
            self.assertGreater(difference(frame(8.0), red), 40.0)

    def test_a_declared_but_missing_clip_stops_the_render(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "production.json").write_text(json.dumps(loop_manifest()), encoding="utf-8")
            with mock.patch.dict(os.environ, {owner_art.ART_DIR_ENV: str(output / "nowhere")}):
                with self.assertRaisesRegex(RuntimeError, "approved_loop_clip_missing"):
                    media._approved_loop_source(output, "film")


if __name__ == "__main__":
    unittest.main()
