from __future__ import annotations

import copy
import io
import json
import os
import stat
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

from clean_v2 import owner_art, owner_pack, production_package as package, ready_production
from clean_v2.contracts import atomic_write_json
from clean_v2.identity_sequence import PRAYER_SENTENCE, SHORT_CHANNEL_DEFINITION
from scripts import telegram_clean_v2_control as control


def manifest(fmt="short", template=None):
    count = 2 if fmt == "podcast" else (5 if fmt == "film" else 3)
    texts = [
        "لم يكن يحتاج إلى يوم مثالي كي يبدأ. جلس أمام فنجانه البارد، ثم فتح النافذة وقرر أن يمنح خطوة واحدة فرصة حقيقية اليوم.",
        "في البداية بدت الخطوة أصغر من أن تصنع فرقًا. لكنه أكملها بهدوء، ورأى للمرة الأولى عملًا صغيرًا ينتهي بدل قائمة طويلة تنتظره.",
        "حين عاد إلى فنجانه كان يومه قد تغيّر قليلًا. ابتسم للباب المفتوح، وعرف أن الطريق يبدأ حين نعطي أول خطوة وقتها، ثم نواصل.",
        "بعد ذلك عاد إلى العمل نفسه، وهذه المرة عرف كيف يبدأ. لم يبحث عن خطة جديدة بل أكمل ما كان أمامه حتى النهاية.",
        "وفي المساء رأى ما أنجزه، فكتب لنفسه موعدًا بسيطًا للغد. كان التقدم واضحًا في فعل صغير، لا في انتظار شعور كبير كي يتحرك.",
    ]
    sections = [{"id": f"s{i+1}", "text": texts[i]} for i in range(count)]
    if fmt == "film" and template != "story":
        # Delayed identity (12 Dec 2026): the prayer waits for at least 520 spoken words, so a
        # film fixture needs a realistic length; every filler sentence is unique and short.
        sections = [{"id": f"s{i+1}", "text": texts[i] + " " + " ".join(
            f"في الخطوة رقم {i * 40 + k} تعلّم شيئًا جديدًا عن نفسه." for k in range(20))}
            for i in range(count)]
    if fmt == "podcast":
        sections = [{"id": f"s{i+1}", "turns": [
            {"speaker": "A", "text": f"لماذا تبدو الخطوة {i+1} صعبة أحيانًا رغم أننا نعرف ما ينبغي فعله اليوم في حياتنا؟"},
            {"speaker": "B", "text": texts[i] + " " + texts[i+2]},
        ]} for i in range(count)]
    doc = {"schema_version": 1, "format": fmt,
           "template": template or {"short": "micro_story", "film": "direct_cinematic", "podcast": "dialogue_qa"}[fmt],
           "title": "خطوة واحدة تغيّر يومك", "approval": {"status": "approved", "reviewer": "Claude"},
           "script": {"sections": sections}, "performance": {"direction": "حديث طبيعي مع صديق، بوقفات قصيرة."},
           "scenes": [{"id": f"image_{i+1}", "section_id": s["id"], "asset": f"assets/scene_{1 if fmt == 'podcast' else i + 1:02d}.png",  # podcast: one picture for the whole episode
                       "start_text": package.spoken_text(package.section_text(s)).split(". ")[0],
                       "motion": "slow_pan" if i % 2 else "slow_zoom", "transition": "dissolve"}
                      for i, s in enumerate(sections)],
           "editing": {"music": "none"}, "captions": {"font": "Cairo Bold", "max_lines": 2, "enabled": True},
           "cover": {"asset": None, "text": "خطوة واحدة"},
           "publishing": {"title": "خطوة واحدة تغيّر يومك", "description": "قصة عن بداية صغيرة.", "hashtags": ["#نداء_اليقظة"]}}
    if fmt == "podcast":
        doc["roles"] = {"A": "listener", "B": "host"}
        if doc["template"] == "dialogue_qa":
            doc["dialogue_contract_version"] = 1
    return doc


def _fixed(name):
    """Fixed timestamp so two calls give identical ZIP bytes (no 2-second clock flake)."""
    return zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))


def archive_bytes(doc=None, *, missing=None, extra=None, size=(180, 320)):
    doc = doc or manifest()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(_fixed("production.json"), json.dumps(doc, ensure_ascii=False))
        written = set()
        for i, scene in enumerate(doc["scenes"]):
            if scene["asset"] == missing or scene["asset"] in written:
                continue
            written.add(scene["asset"])
            picture = Image.new("RGB", size, (20 + i * 25, 30, 50))
            picture.paste((180, 120, 60), (20+i*10, 45, 80+i*10, 200))
            raw = io.BytesIO()
            picture.save(raw, "PNG")
            archive.writestr(_fixed(scene["asset"]), raw.getvalue())
        for name, data in (extra or {}).items():
            archive.writestr(_fixed(name), data)
    return stream.getvalue()


def ala_mahl_manifest(count):
    """Two/four-image V22 packages and five/six-image legacy fixtures."""
    doc = manifest(template="ala_mahl")
    choices = {2: [0, 4], 3: [0, 2, 4], 4: [0, 2, 3, 4], 5: [0, 1, 2, 3, 4], 6: list(range(6))}
    scenes = []
    for index, section in enumerate(doc["script"]["sections"]):
        for sentence in section["text"].split(". "):
            scenes.append({"id": f"image_{len(scenes)+1}", "section_id": section["id"],
                           "asset": f"assets/scene_{len(scenes)+1:02d}.png", "start_text": sentence,
                           "motion": "hold", "transition": "dissolve"})
    doc["scenes"] = [scenes[i] for i in choices[count]]
    return doc


def imported_pack(doc=None):
    checked = package.inspect_archive(archive_bytes(doc))
    doc = checked["manifest"]
    return {"schema_version": 1, "format": doc["format"], "title": doc["title"], "production": doc,
            "asset_sha256": checked["asset_sha256"], "zip_sha256": checked["zip_sha256"]}


class ImportTests(unittest.TestCase):
    def test_sequence_mode_accepts_coverr_videos_and_still_rejects_other_hosts(self):
        base = {"mode": "sequence", "urls": [
            "https://www.pexels.com/video/hand-typing-on-phone-1234567/",
            "https://coverr.co/videos/hand-writing-in-notebook-a1b2c3d4e5",
            "https://pixabay.com/videos/smartphone-typing-message-169446/",
        ]}
        for fmt, template in (("short", "micro_story"), ("film", "direct_cinematic")):
            self.assertEqual(package._stock(copy.deepcopy(base), fmt, template)["mode"], "sequence")
        other = copy.deepcopy(base)
        other["urls"][1] = "https://example.com/videos/hand-writing-in-notebook-a1b2c3d4e5"
        with self.assertRaises(Exception):
            package._stock(other, "short", "micro_story")
        dup = copy.deepcopy(base)
        dup["urls"][2] = dup["urls"][1]
        with self.assertRaises(Exception):
            package._stock(dup, "short", "micro_story")

    def test_podcast_import_report_warns_on_speaker_share_without_blocking(self):
        doc = {"format": "podcast", "template": "dialogue_qa", "script": {"sections": [
            {"turns": [{"speaker": "A", "text": " ".join(["سؤال"] * 40) + "؟"},
                       {"speaker": "B", "text": " ".join(["جواب"] * 20) + "."}]}
        ]}}
        report = package.podcast_dialogue_import_report(doc)
        self.assertGreater(report["shares"]["A"], 0.60)
        self.assertTrue(report["warnings"])
        self.assertTrue(report["legacy_contract"])

    def test_podcast_derivative_requires_question_and_adjacent_answer_word_bands(self):
        question = " ".join(["سؤال"] * 20) + "؟"
        answer = " ".join(["جواب"] * 45) + "."
        package._validate_podcast_derivative_window(
            {"s1": f"A: {question} B: {answer}"},
            {"start_text": question, "end_text": answer},
            "derivative",
        )
        with self.assertRaises(owner_pack.OwnerPackError):
            package._validate_podcast_derivative_window(
                {"s1": f"A: {question} B: {answer}"},
                {"start_text": "سؤال؟", "end_text": answer},
                "derivative",
            )

    def test_versioned_podcast_zip_rejects_B_turn_over_65_words(self):
        doc = manifest("podcast")
        doc["script"]["sections"][0]["turns"][1]["text"] = " ".join(["جواب"] * 70) + "."
        with self.assertRaisesRegex(owner_pack.OwnerPackError, "B_turn_too_long"):
            package.validate_manifest(doc)

    def test_legacy_podcast_zip_with_long_B_turn_remains_importable(self):
        doc = manifest("podcast")
        doc.pop("dialogue_contract_version")
        doc["script"]["sections"][0]["turns"][1]["text"] = " ".join(["ج"] * 70) + "."
        doc["scenes"][0]["start_text"] = package.spoken_text(
            package.section_text(doc["script"]["sections"][0])
        ).split(". ")[0]
        package.validate_manifest(doc)

    def test_versioned_derivative_counts_question_and_answer_excerpts_within_turns(self):
        question = " ".join(["سؤال"] * 15) + "؟"
        answer = " ".join(["جواب"] * 45) + "."
        package._validate_podcast_derivative_window(
            {"s1": f"A: تمهيد قصير. {question} B: بداية الرد. {answer} نهاية."},
            {"start_text": question, "end_text": answer},
            "derivative",
        )

    def test_podcast_import_rejects_multi_paragraph_turn(self):
        doc = manifest("podcast")
        doc["script"]["sections"][0]["turns"][1]["text"] = "فقرة أولى.\n\nفقرة ثانية."
        with self.assertRaisesRegex(owner_pack.OwnerPackError, "فقرات متعددة"):
            package.validate_manifest(doc)

    def test_podcast_multiple_approved_images_and_optional_stock(self):
        doc = manifest("podcast")
        doc["scenes"][1]["asset"] = "assets/scene_02.png"
        doc["scenes"][1]["stock"] = {"query_en": "person closing bedroom curtains"}
        cover = io.BytesIO()
        Image.new("RGB", (1280, 720), "gray").save(cover, "PNG")
        doc["cover"] = {"asset": "assets/podcast_cover.png", "text": "الليل لنفسي"}
        checked = package.inspect_archive(archive_bytes(
            doc, extra={"assets/podcast_cover.png": cover.getvalue()}))
        self.assertEqual(checked["manifest"]["scenes"][1]["stock"]["query_en"],
                         "person closing bedroom curtains")
        self.assertEqual(len({s["asset"] for s in checked["manifest"]["scenes"]}), 2)

    def test_valid_zip_requires_one_explicit_confirmation_and_no_scene_picker(self):
        data = archive_bytes()
        update = {"message": {"document": {"file_id": "approved", "file_name": "ready.zip", "file_size": len(data)}}}
        state = control.default_state()
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(control, "authorized", return_value=True), \
             mock.patch.object(control, "_download_telegram_file", return_value=data), mock.patch.object(control, "send_telegram") as send:
            dispatch = Path(temporary) / "dispatch.json"
            control.handle_update(state, update, dispatch)
            request = state["requests"][state["current_request_id"]]
            self.assertEqual(request["status"], "awaiting_confirmation")
            self.assertFalse(dispatch.exists())
            self.assertIn("لم يبدأ الإنتاج", send.call_args.args[0])
            control._stage_confirmation_dispatch(state, dispatch)
            self.assertTrue(dispatch.is_file())
            self.assertNotIn("scene_review", request)
            self.assertEqual(request["owner_pack"]["production"], manifest())

    def test_podcast_zip_import_displays_nonblocking_speaker_share_warning(self):
        data = archive_bytes(manifest("podcast"))
        update = {"message": {"document": {"file_id": "podcast", "file_name": "podcast.zip", "file_size": len(data)}}}
        state = control.default_state()
        with tempfile.TemporaryDirectory() as temporary:
            dispatch = Path(temporary) / "dispatch.json"
            with mock.patch.object(control, "authorized", return_value=True):
                with mock.patch.object(control, "_download_telegram_file", return_value=data):
                    with mock.patch.object(control, "send_telegram") as send:
                        control.handle_update(state, update, dispatch)
            message = send.call_args.args[0]
            self.assertIn("توزيع الحوار", message)
            self.assertIn("تنبيه توازن غير حاجب", message)
            self.assertNotIn("حدود الحوار الجديدة غير مفعّلة", message)
            self.assertFalse(dispatch.exists())

    def test_corrupt_zip_missing_json_images_and_bad_json_are_rejected(self):
        for data in (b"not a zip", archive_bytes(missing="assets/scene_02.png"),
                     archive_bytes(extra={"unknown.exe": b"code"}), b""):
            with self.subTest(data=data[:4]), self.assertRaises(owner_pack.OwnerPackError):
                package.inspect_archive(data)
        for raw in ('{"schema_version":1,"schema_version":2}', '{"x": NaN}', '[]'):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("production.json", raw)
            with self.assertRaises(owner_pack.OwnerPackError):
                package.inspect_archive(stream.getvalue())

    def test_zip_slip_absolute_backslash_duplicate_symlink_and_bombs_are_rejected(self):
        for name in ("../escape.jpg", "/tmp/escape.png", "assets/../../escape.png", "assets\\escape.png", "C:/escape.png", "assets/a.svg"):
            with self.subTest(name=name), self.assertRaises(owner_pack.OwnerPackError):
                package.inspect_archive(archive_bytes(extra={name: b"bad"}))
        for variant in ("duplicate", "symlink", "bomb"):
            stream = io.BytesIO(archive_bytes())
            with zipfile.ZipFile(stream, "a") as archive:
                if variant == "symlink":
                    info = zipfile.ZipInfo("assets/link.png")
                    info.create_system = 3
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    archive.writestr(info, "../../secret")
                elif variant == "duplicate":
                    archive.writestr("PRODUCTION.JSON", "{}")
                else:
                    archive.writestr("assets/bomb.png", b"0" * 1024 * 1024, compress_type=zipfile.ZIP_DEFLATED)
            with self.subTest(variant=variant), self.assertRaises(owner_pack.OwnerPackError):
                package.inspect_archive(stream.getvalue())
        with mock.patch.object(package, "MAX_ZIP_BYTES", 10), self.assertRaises(owner_pack.OwnerPackError):
            package.inspect_archive(archive_bytes())

    def test_bad_image_wrong_aspect_and_missing_cover_are_rejected(self):
        with self.assertRaises(owner_pack.OwnerPackError):
            package.inspect_archive(archive_bytes(extra={"assets/not_image.png": b"not image"}))
        doc = manifest(template="ala_mahl")
        doc["cover"]["asset"] = "assets/cover.png"
        with self.assertRaisesRegex(owner_pack.OwnerPackError, "مفقودة"):
            package.inspect_archive(archive_bytes(doc))
        doc = manifest(template="ala_mahl")
        with self.assertRaisesRegex(owner_pack.OwnerPackError, "9:16"):
            package.inspect_archive(archive_bytes(doc, size=(320, 180)))
        data = archive_bytes(doc)
        checked = package.inspect_archive(data)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(owner_pack.OwnerPackError, "تغير"):
                package.extract_archive(data, root, expected_sha256="0" * 64)
            package.extract_archive(data, root, expected_sha256=checked["zip_sha256"])
            with self.assertRaisesRegex(owner_pack.OwnerPackError, "فارغ"):
                package.extract_archive(data, root, expected_sha256=checked["zip_sha256"])

    def test_unsafe_json_voice_override_reordered_scenes_and_A_B_drift_are_rejected(self):
        for mutate in (lambda d: d.update(voice="other"), lambda d: d["scenes"].reverse(),
                       lambda d: d["scenes"][0].update(asset="../a.png")):
            doc = manifest(); mutate(doc)
            with self.assertRaises(owner_pack.OwnerPackError):
                package.validate_manifest(doc)
        doc = manifest("podcast"); doc["roles"]["B"] = "listener"
        with self.assertRaises(owner_pack.OwnerPackError):
            package.validate_manifest(doc)


class ApprovedArtifactsTests(unittest.TestCase):
    def test_documented_example_matches_the_real_validator(self):
        example = Path(__file__).resolve().parents[1] / "docs/examples/production.ala_mahl.json"
        package.validate_manifest(json.loads(example.read_text()))

    def test_performance_is_metadata_and_keeps_A_B_voice_bindings(self):
        from clean_v2.media import _gemini38_synthesize, GEMINI38_TTS_MODEL
        from clean_v2.tts_cache import build_binding
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"output":[]}'
        with tempfile.TemporaryDirectory() as temporary, mock.patch("clean_v2.media.urllib.request.urlopen", return_value=response) as send:
            with self.assertRaises(RuntimeError):
                _gemini38_synthesize("fake-test-key", "A: لماذا نؤجل؟ B: لأن البداية تبدو كبيرة.", Path(temporary)/"unused.wav",
                                     model=GEMINI38_TTS_MODEL, primary_voice="Charon", questioner_voice="Orus",
                                     performance_direction={"direction": "بهدوء", "A": "فضول", "B": "وضوح"})
            payload = json.loads(send.call_args.args[0].data)
        parts = payload["input"][0]["content"]
        self.assertEqual([p["text"] for p in parts], ["لماذا نؤجل؟", "لأن البداية تبدو كبيرة."])
        self.assertEqual(payload["generation_config"]["speech_config"],
                         [{"speaker": "A", "voice": "Orus"}, {"speaker": "B", "voice": "Charon"}])
        self.assertIn("فضول", parts[0]["annotations"][0]["style"])
        base = dict(transcript="نفس الكلمات", model=GEMINI38_TTS_MODEL, primary_voice="Charon", questioner_voice="Orus", performance_mode="", provider="test")
        self.assertNotEqual(build_binding(**base), build_binding(**base, performance_direction={"direction": "بهدوء"}))

    def test_delayed_podcast_identity_preserves_remainder_and_following_turns(self):
        from clean_v2.identity_sequence import inject_spoken_identity

        sections = [{
            "id": "s1",
            "narration": (
                "A: لماذا نؤجل؟ "
                "B: هذا جواب واضح. بقية الرد الأول. "
                "A: سؤال ثانٍ؟ B: جواب ثانٍ."
            ),
        }]
        inject_spoken_identity(
            sections, fmt="podcast", template="dialogue_qa", retention_min_words=2
        )
        narration = sections[0]["narration"]
        self.assertIn("بقية الرد الأول.", narration)
        self.assertIn("A: سؤال ثانٍ؟", narration)
        self.assertIn("B: جواب ثانٍ.", narration)
        self.assertLess(narration.index(PRAYER_SENTENCE), narration.index("A: سؤال ثانٍ؟"))

    def test_delayed_identity_keeps_b_sentences_before_selected_bridge(self):
        from clean_v2.identity_sequence import inject_spoken_identity

        sections = [{
            "id": "s1",
            "narration": (
                "A: سؤال افتتاحي واضح؟ "
                "B: هذه الجملة الأولى تشرح السياق. "
                "وهذه جملة قصيرة تصلح جسرًا. "
                "A: سؤال المتابعة؟ B: جواب المتابعة."
            ),
        }]
        inject_spoken_identity(
            sections, fmt="podcast", template="dialogue_qa", retention_min_words=9
        )
        narration = sections[0]["narration"]
        self.assertIn("هذه الجملة الأولى تشرح السياق.", narration)
        self.assertIn("وهذه جملة قصيرة تصلح جسرًا.", narration)
        self.assertLess(
            narration.index("هذه الجملة الأولى تشرح السياق."),
            narration.index(PRAYER_SENTENCE),
        )
        self.assertLess(
            narration.index(PRAYER_SENTENCE),
            narration.index("A: سؤال المتابعة؟"),
        )


    def test_all_formats_build_without_writing_or_relocating_any_approved_text(self):
        for fmt in ("short", "film", "podcast"):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as temporary:
                pack = imported_pack(manifest(fmt)); root = Path(temporary)
                if fmt == "podcast":
                    # dialogue_qa now deliberately waits for the 520-word retention
                    # boundary; give this production fixture a realistic long-form
                    # dialogue instead of weakening the production contract for a
                    # 121-word test-only episode.
                    sections = pack["production"]["script"]["sections"]
                    # Replace the two short baseline sections with a realistic
                    # long-form fixture; do not append to baseline turns (some are
                    # already extended). Keep exactly three B turns in the 46-65 band.
                    extended_slots = {(0, 0), (1, 0), (1, 1)}
                    for section_index, section in enumerate(sections):
                        turns = []
                        for exchange_index in range(3 if section_index == 0 else 4):
                            a_text = (
                                f"في التبادل رقم {exchange_index + 1} أريد أن أفهم لماذا نؤجل الخطوة المهمة "
                                "رغم أننا نعرف أثرها في حياتنا ونرى نتائج التأجيل كل يوم، "
                                "ونفكر فيها كثيرًا، ومع ذلك نعود إلى العادات نفسها بدل أن "
                                "نبدأ بخطوة صغيرة واضحة نستطيع تنفيذها اليوم دون انتظار "
                                "ظروف مثالية؟"
                            )
                            is_extended = (section_index, exchange_index) in extended_slots
                            b_words = 60 if is_extended else 43
                            b_text = "هذا جواب واضح ومباشر. " + " ".join(["تفصيل"] * (b_words - 4)) + "."
                            turns.extend([
                                {"speaker": "A", "text": a_text},
                                {"speaker": "B", "text": b_text},
                            ])
                        section["turns"] = turns
                    for scene in pack["production"]["scenes"]:
                        section = next(
                            item for item in sections if item["id"] == scene["section_id"]
                        )
                        scene["start_text"] = package.spoken_text(
                            package.section_text(section)
                        ).split(". ")[0]
                brief = {"format": fmt}
                script = owner_pack.build_artifacts(pack, brief, root)
                approved = copy.deepcopy(script)
                self.assertEqual(json.loads((root / "production.json").read_text()), pack["production"])
                joined = " ".join(s["narration"] for s in script["sections"])
                self.assertEqual(joined.count(PRAYER_SENTENCE), 1)
                from clean_v2.identity_sequence import LONG_CHANNEL_DEFINITION, PODCAST_FALLBACK_BRIDGE
                identity_report = json.loads((root / "narrative-identity.json").read_text())
                # Full CI loads the pinned Engine's actual Long opener/closer;
                # standalone local tests may use the default fallback identity.
                for identity in (PRAYER_SENTENCE, SHORT_CHANNEL_DEFINITION, LONG_CHANNEL_DEFINITION,
                                 PODCAST_FALLBACK_BRIDGE, identity_report["opener"], identity_report["closer"]):
                    if identity:
                        joined = joined.replace(identity, "")
                joined = package.spoken_text(joined)
                for section in pack["production"]["script"]["sections"]:
                    for text in [section["text"]] if "text" in section else [t["text"] for t in section["turns"]]:
                        self.assertIn(" ".join(text.split()), joined)
                self.assertEqual(joined, package.spoken_text(" ".join(
                    package.section_text(s) for s in pack["production"]["script"]["sections"])))
                self.assertEqual(script, approved)
                self.assertEqual(json.loads((root / "cta-plan.json").read_text())["mode"], "none")

    def test_ala_mahl_is_short_with_ordered_original_images_and_no_voice_definition(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); pack = imported_pack(manifest(template="ala_mahl"))
            script = owner_pack.build_artifacts(pack, {"format": "short"}, root)
            self.assertNotIn(SHORT_CHANNEL_DEFINITION, " ".join(s["narration"] for s in script["sections"]))
            story = json.loads((root / "visual-story.json").read_text())
            self.assertEqual([b["owner_asset"] for b in story["beats"]],
                             ["assets/scene_01.png", "assets/scene_01.png", "assets/scene_02.png", "assets/scene_03.png"])

    def test_missing_approved_image_never_calls_stock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            doc = manifest(template="ala_mahl")
            atomic_write_json(root / "production.json", doc)
            inner = mock.Mock()
            source = owner_art.OwnerArtVisualSource(inner, root)
            with self.assertRaises(owner_pack.OwnerPackError):
                source.acquire({"visual_story": ready_production.build_story(doc)}, root / "out", "short", 5)
            inner.acquire.assert_not_called()

    def test_approved_music_none_is_offline_and_does_not_change_audio(self):
        from clean_v2.short_audio_polish import apply_topic_audio_polish
        with tempfile.TemporaryDirectory() as temporary, mock.patch("clean_v2.short_audio_polish.select_music_track") as music:
            root = Path(temporary); atomic_write_json(root / "production.json", manifest())
            report = apply_topic_audio_polish(output_dir=root, final_path=root / "unused.mp4", narration_path=root / "unused.wav", script={}, fmt="short")
            music.assert_not_called()
            self.assertFalse(report["music_added"])


class V22StillTests(unittest.TestCase):
    def test_two_to_four_and_legacy_five_six_picture_zips_are_accepted(self):
        for count in range(2, 7):
            with self.subTest(count=count):
                doc = ala_mahl_manifest(count)
                checked = package.inspect_archive(archive_bytes(doc))
                self.assertEqual(checked["manifest"], doc)
                self.assertEqual(len(checked["asset_sha256"]), count)

    def test_sparse_scenes_keep_anchor_asset_and_dimension_validation(self):
        for count in (2, 4):
            doc = ala_mahl_manifest(count)
            for mutation in (lambda d: d["scenes"][0].update(start_text="كلمات غير موجودة"),
                             lambda d: d["scenes"][0].update(section_id="s2"),
                             lambda d: d["scenes"][-1].update(asset=d["scenes"][0]["asset"]),
                             lambda d: d["scenes"][-1].update(start_text="فنجانه")):
                bad = copy.deepcopy(doc); mutation(bad)
                with self.subTest(count=count, mutation=mutation), self.assertRaises(owner_pack.OwnerPackError):
                    package.validate_manifest(bad)
            for data in (archive_bytes(doc, missing=doc["scenes"][-1]["asset"]),
                         archive_bytes(doc, size=(320, 180))):
                with self.assertRaises(owner_pack.OwnerPackError):
                    package.inspect_archive(data)
        # Sparse coverage is specific to Ala Mahl; other formats still require every section.
        for fmt in ("short", "film", "podcast"):
            doc = manifest(fmt); doc["scenes"].pop()
            with self.assertRaises(owner_pack.OwnerPackError):
                package.validate_manifest(doc)

    def test_120_second_schedule_continues_images_across_sections_without_restarting(self):
        from clean_v2 import media

        for count in (2, 4):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary); doc = ala_mahl_manifest(count)
                pack = imported_pack(doc)
                owner_pack.build_artifacts(pack, {"format": "short"}, root)
                story = json.loads((root / "visual-story.json").read_text())
                beats = story["beats"]
                paths = [root / f"visual-{b['id']}.mp4" for b in beats]
                rights = [{**b, "local_file": p.name} for b, p in zip(beats, paths)]
                atomic_write_json(root / "rights-manifest.json", {"assets": rights})
                timeline = {"template": "ala_mahl", "identity_events": [
                    {"kind": "hook", "start": 0, "end": 5},
                    {"kind": "topic", "start": 7, "end": 120}],
                    "section_events": [{"section_id": f"s{i+1}", "start": i*40, "end": (i+1)*40}
                                       for i in range(3)]}
                slots = media._voice_owned_visual_schedule(root, paths, timeline)
                self.assertEqual(len(slots), count + 1)  # hook/prayer split, no extra story image
                self.assertEqual(slots[-1]["end"], 120)
                self.assertAlmostEqual(sum(s["duration_seconds"] for s in slots), 118)
                self.assertEqual({b["owner_asset"] for b in beats}, {s["asset"] for s in doc["scenes"]})
                if count == 2:
                    self.assertEqual([(s["start"], s["end"]) for s in slots], [(0, 5), (7, 80), (80, 120)])
                before = (root / "script.json").read_bytes()
                (root / "voice.wav").write_bytes(b"saved final voice")
                atomic_write_json(root / "production.json", doc)
                for name, raw in package.inspect_archive(archive_bytes(doc))["files"].items():
                    if name != "production.json":
                        (root / name).parent.mkdir(exist_ok=True)
                        (root / name).write_bytes(raw)
                inner = mock.Mock()
                with mock.patch.object(owner_art, "make_motion_clip", side_effect=lambda _src, dst, **kw: dst) as make:
                    _clips, acquired = owner_art.OwnerArtVisualSource(inner, root).acquire(
                        {"visual_story": story}, root / "visuals", "short", 5, {"s1": 40, "s2": 40, "s3": 40})
                inner.acquire.assert_not_called()
                self.assertEqual((root / "script.json").read_bytes(), before)
                self.assertEqual((root / "voice.wav").read_bytes(), b"saved final voice")
                self.assertEqual({a["asset_id"] for a in acquired}, {s["asset"] for s in doc["scenes"]})
                self.assertTrue(all(c.kwargs["motion_kind"] == "hold" for c in make.call_args_list))
                self.assertEqual(make.call_args_list[0].kwargs["seconds"], 81 if count == 2 else 41)

    def test_approved_hold_bypasses_simple_mode_automatic_drift(self):
        from clean_v2 import media

        with mock.patch.dict(os.environ, {"CLEAN_V2_SIMPLE_MODE": "true"}), \
             mock.patch.object(media, "probe_duration", return_value=60), \
             mock.patch.object(media, "_source_has_natural_motion", side_effect=AssertionError("authored motion owns the shot")), \
             mock.patch.object(media, "_run") as run, tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media._build_section_body_segments(root, [root / "hold.mp4"], [60], ["s1"],
                                              width=1080, height=1920, grade_filters={}, preserve_motion=True)
            command = run.call_args.args[0]
            self.assertNotIn("min(t/", command[command.index("-vf")+1])

    def test_podcast_photos_ai_and_approved_zips_skip_global_color_finishing(self):
        from clean_v2 import media

        cases = [("podcast", None, False), ("short", "ai_still", False), ("film", "stock_still", False),
                 ("short", None, True), ("film", None, True), ("podcast", None, True)]
        for fmt, source, approved in cases:
            with self.subTest(fmt=fmt, source=source, approved=approved), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary); clip = root / "clip.mp4"
                if approved:
                    atomic_write_json(root / "production.json", manifest(fmt))
                atomic_write_json(root / "rights-manifest.json", {"assets": [
                    {"local_file": clip.name, "source_actual": source}]})
                with mock.patch.object(media, "probe_duration", return_value=10), mock.patch.object(media, "_run") as run, \
                     mock.patch.object(media, "_build_reference_color_plan", side_effect=AssertionError("no regrade")), \
                     mock.patch.object(media, "_write_master_look_lut", side_effect=AssertionError("no palette LUT")):
                    media.render_video(root / "voice.wav", [clip], root / "final.mp4", fmt)
                for call in run.call_args_list:
                    self.assertFalse(any("lut3d=" in str(arg) or "lutrgb=" in str(arg) for arg in call.args[0]))


if __name__ == "__main__":
    unittest.main()
