"""Per-scene looping clips mixed with still scenes in a Film ZIP (field `clip`)."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clean_v2 import owner_art, owner_pack, production_package as package, ready_production
from scripts.test_production_package import archive_bytes, manifest

FFMPEG = shutil.which("ffmpeg")


def make_clip(path: Path, seconds: int = 3):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=size=1280x720:rate=30:duration={seconds}", "-an", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


def film_doc():
    doc = manifest("film")
    return doc


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class SceneClipContractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.clip = make_clip(Path(self._tmp.name) / "c.mp4")

    def tearDown(self):
        self._tmp.cleanup()

    def test_mixed_still_and_clip_scenes_are_accepted(self):
        doc = film_doc()
        doc["scenes"][0]["clip"] = "assets/clip_01.mp4"
        checked = package.inspect_archive(archive_bytes(doc, extra={"assets/clip_01.mp4": self.clip}))
        self.assertIn("assets/clip_01.mp4", checked["files"])

    def test_undeclared_clip_file_is_refused(self):
        with self.assertRaises(owner_pack.OwnerPackError):
            package.inspect_archive(archive_bytes(film_doc(), extra={"assets/clip_01.mp4": self.clip}))

    def test_declared_but_missing_clip_is_refused(self):
        doc = film_doc()
        doc["scenes"][0]["clip"] = "assets/clip_01.mp4"
        with self.assertRaises(owner_pack.OwnerPackError):
            package.inspect_archive(archive_bytes(doc))

    def test_bad_name_duplicate_and_loop_mix_are_refused(self):
        for mutate in (
            lambda d: d["scenes"][0].update(clip="assets/x.mp4"),
            lambda d: [s.update(clip="assets/clip_01.mp4") for s in d["scenes"][:2]],
            lambda d: (d.update(loop="assets/loop.mp4"), d["scenes"][0].update(clip="assets/clip_01.mp4")),
        ):
            doc = film_doc()
            mutate(doc)
            with self.subTest(), self.assertRaises(owner_pack.OwnerPackError):
                package.inspect_archive(archive_bytes(doc, extra={"assets/clip_01.mp4": self.clip}))

    def test_short_format_cannot_use_clips(self):
        doc = manifest("short")
        doc["scenes"][0]["clip"] = "assets/clip_01.mp4"
        with self.assertRaises(owner_pack.OwnerPackError):
            package.inspect_archive(archive_bytes(doc, extra={"assets/clip_01.mp4": self.clip}))

    def test_clip_too_short_is_refused(self):
        tiny = make_clip(Path(self._tmp.name) / "t.mp4", seconds=1)
        doc = film_doc()
        doc["scenes"][0]["clip"] = "assets/clip_01.mp4"
        with self.assertRaises(owner_pack.OwnerPackError):
            package.inspect_archive(archive_bytes(doc, extra={"assets/clip_01.mp4": tiny}))

    def test_clip_reaches_the_beat(self):
        doc = film_doc()
        doc["scenes"][0]["clip"] = "assets/clip_01.mp4"
        story = ready_production.build_story(doc)
        clipped = [b for b in story["beats"] if b.get("owner_clip")]
        self.assertTrue(clipped)
        self.assertEqual(clipped[0]["owner_clip"], "assets/clip_01.mp4")
        self.assertTrue(all("owner_clip" not in b for b in story["beats"] if b not in clipped))


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class SceneClipRenderTests(unittest.TestCase):
    def test_clip_is_repeated_to_the_slot_length(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "c.mp4"
            make_clip(source, seconds=3)
            out = owner_art.make_loop_scene_clip(source, root / "o.mp4", seconds=8.0)
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height:format=duration",
                                    "-of", "default=nw=1", str(out)], capture_output=True, text=True).stdout
            self.assertIn("width=1280", probe)
            self.assertIn("height=720", probe)
            duration = float([l for l in probe.splitlines() if l.startswith("duration=")][0].split("=")[1])
            self.assertAlmostEqual(duration, 8.0, delta=0.2)


class SceneClipAcquisitionTests(unittest.TestCase):
    def test_clip_scene_uses_loop_and_still_scene_stays_still(self):
        import io, json, zipfile
        doc = film_doc()
        doc["scenes"][0]["clip"] = "assets/clip_01.mp4"
        doc["scenes"][1]["motion"] = "hold"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "production.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            with zipfile.ZipFile(io.BytesIO(archive_bytes(doc))) as archive:
                for name in archive.namelist():
                    if name.startswith("assets/"):
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).write_bytes(archive.read(name))
            (root / "assets/clip_01.mp4").write_bytes(b"x")
            looped, still = [], []

            def fake_loop(src, dest, **kw):
                looped.append((Path(src).name, kw["seconds"]))
                Path(dest).write_bytes(b"v")
                return Path(dest)

            def fake_motion(src, dest, **kw):
                still.append((Path(src).name, kw["motion_kind"]))
                Path(dest).write_bytes(b"v")
                return Path(dest)

            inner = mock.Mock()
            with mock.patch.object(owner_art, "make_loop_scene_clip", side_effect=fake_loop), \
                    mock.patch.object(owner_art, "make_motion_clip", side_effect=fake_motion), \
                    mock.patch.object(owner_art, "grade_clip", return_value="film"):
                owner_art.OwnerArtVisualSource(inner, root).acquire(
                    {"visual_story": ready_production.build_story(doc)}, root / "render", "film", 9,
                    {"s1": 20.0, "s2": 20.0, "s3": 20.0})
            self.assertTrue(looped)
            self.assertEqual({n for n, _ in looped}, {"clip_01.mp4"})  # a hook scene may continue into the topic
            self.assertTrue(any(kind == "hold" for _n, kind in still))


if __name__ == "__main__":
    unittest.main()
