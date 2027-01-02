from __future__ import annotations

import base64
import unittest
from pathlib import Path

from scripts import english_voice_probe as probe

CORPUS = Path(__file__).with_name("english_voice_probe_corpus.json")


class EnglishVoiceProbeTests(unittest.TestCase):
    def test_corpus_has_english_and_mixed_samples(self) -> None:
        rows = probe.read_corpus(CORPUS)
        self.assertEqual(len(rows), 8)
        self.assertEqual({r["lang"] for r in rows}, {"en", "mixed"})
        mixed = [r for r in rows if r["lang"] == "mixed"]
        self.assertTrue(all(any("\u0600" <= c <= "\u06ff" for c in r["text"]) for r in mixed))

    def test_only_approved_voices_and_models(self) -> None:
        self.assertEqual(set(probe.VOICES), {"Charon", "Orus", "Algenib", "Iapetus"})
        self.assertEqual(probe.MODELS, ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"))

    def test_payload_uses_english_style_not_arabic_msa(self) -> None:
        sample = probe.read_corpus(CORPUS)[0]
        payload = probe.build_payload(sample, model=probe.MODELS[0], voice="Charon")
        style = payload["input"][0]["content"][0]["annotations"][0]["style"]
        self.assertIn("American English", style)
        self.assertNotIn("Modern Standard Arabic", style)
        self.assertEqual(payload["generation_config"]["speech_config"], [{"voice": "Charon"}])

    def test_extract_audio_takes_last_audio_block(self) -> None:
        data = base64.b64encode(b"RIFFxxxx").decode()
        decoded = {"steps": [{"content": [{"type": "text"}, {"type": "audio", "data": data}]}]}
        self.assertEqual(probe.extract_audio(decoded), b"RIFFxxxx")
        with self.assertRaises(RuntimeError):
            probe.extract_audio({"steps": []})


if __name__ == "__main__":
    unittest.main()
