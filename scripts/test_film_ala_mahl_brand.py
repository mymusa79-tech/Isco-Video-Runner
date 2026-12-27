"""A film (monologue) package may carry the على مهل channel identity instead of Nidaa's."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clean_v2 import ready_production, timeline_render
from clean_v2.identity_sequence import identity_asset_paths, identity_timing_profile
from clean_v2.owner_pack import OwnerPackError
from clean_v2 import production_package as package
from scripts.test_production_package import archive_bytes, manifest


def branded(**changes):
    doc = manifest("film")
    doc["brand"] = "ala_mahl"
    doc["publishing"] = {**doc["publishing"], "hashtags": ["#على_مهل"]}
    doc.update(changes)
    return doc


class BrandPackageTests(unittest.TestCase):
    def rejected(self, doc):
        with self.assertRaises(OwnerPackError):
            package.inspect_archive(archive_bytes(doc))

    def test_film_accepts_ala_mahl_brand(self):
        self.assertEqual(package.inspect_archive(archive_bytes(branded()))["manifest"]["brand"], "ala_mahl")

    def test_only_ala_mahl_and_only_film(self):
        self.rejected(branded(brand="nidaa"))
        short = manifest("short"); short["brand"] = "ala_mahl"; self.rejected(short)
        podcast = manifest("podcast"); podcast["brand"] = "ala_mahl"; self.rejected(podcast)

    def test_publishing_metadata_may_not_name_the_other_channels(self):
        for field, value in (("title", "حلقة من نداء اليقظة"), ("description", "ضمن خارج النص"), ("hashtags", ["#نداء_اليقظة"])):
            doc = branded(); doc["publishing"] = {**doc["publishing"], field: value}
            self.rejected(doc)
        doc = branded(); doc["publishing"] = {**doc["publishing"], "hashtags": ["#على_مهل"]}
        package.inspect_archive(archive_bytes(doc))

    def test_unbranded_film_keeps_nidaa_hashtags_and_identity(self):
        package.inspect_archive(archive_bytes(manifest("film")))
        self.assertEqual(identity_asset_paths("film", template="direct_cinematic"), identity_asset_paths("film"))
        self.assertEqual(identity_timing_profile("film"), identity_timing_profile("film", brand=""))

    def test_spoken_closer_is_dropped_for_the_brand(self):
        doc = branded()
        brief = {"approved_by_user": True, "approved_topic": doc["title"], "format": "film", "language": "ar",
                 "audience": "x", "editorial_intent": "x", "research_pack": [], "hard_constraints": []}
        pack = {"production": doc, "asset_sha256": package.inspect_archive(archive_bytes(doc))["asset_sha256"]}
        with tempfile.TemporaryDirectory() as folder, \
             mock.patch("clean_v2.owner_film._brand_signature", return_value=("فتح", "شكرًا لمشاهدتكم نداء اليقظة")):
            ready_production.build_artifacts(pack, brief, Path(folder))
            import json
            identity = json.loads((Path(folder) / "narrative-identity.json").read_text(encoding="utf-8"))
            self.assertEqual(identity["closer"], "")
            self.assertNotIn("نداء اليقظة", (Path(folder) / "narration.txt").read_text(encoding="utf-8"))


class BrandIdentityTests(unittest.TestCase):
    def test_assets_are_the_approved_ala_mahl_pair_and_outro_plays_in_full(self):
        from clean_v2.media import probe_duration

        with tempfile.TemporaryDirectory() as folder:
            assets = identity_asset_paths("film", runtime_dir=Path(folder), brand="ala_mahl")
            self.assertEqual(assets["intro"].name, "intro_story_16x9.mp4")
            self.assertEqual(assets["outro"].name, "outro_story_16x9.mp4")
            self.assertNotEqual(assets["outro"], identity_asset_paths("film")["outro"])
            self.assertAlmostEqual(identity_timing_profile("film", brand="ala_mahl")["final_silence_seconds"],
                                   probe_duration(assets["outro"]), delta=0.15)
        self.assertEqual(identity_timing_profile("film", brand="ala_mahl")["intro_duration_seconds"], 3.5)

    def test_render_uses_the_brand_assets(self):
        timeline = {"template": "direct_cinematic", "brand": "ala_mahl", "voice_seconds_measured": 60.0,
                    "identity_events": [
                        {"kind": "intro", "start": 10.0, "end": 13.5}, {"kind": "prayer", "start": 13.5, "end": 16.0},
                        {"kind": "post_prayer_silence", "start": 16.0, "end": 16.45},
                        {"kind": "outro", "start": 50.0, "end": 53.5}, {"kind": "final_silence", "start": 53.5, "end": 60.0}]}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            real = identity_asset_paths("film", runtime_dir=root, brand="ala_mahl")
        with tempfile.TemporaryDirectory() as folder, \
             mock.patch.object(timeline_render, "identity_asset_paths", return_value=real), \
             mock.patch.object(timeline_render.subprocess, "run") as run:
            root = Path(folder)
            timeline_render.render_identity_composition(root / "a.mp4", root / "b.mp4", fmt="film", timeline=timeline)
            command = run.call_args.args[0]
            self.assertTrue(any(str(item).endswith("outro_story_16x9.mp4") for item in command))
            self.assertFalse(any("long_outro" in str(item) for item in command))


if __name__ == "__main__":
    unittest.main()
