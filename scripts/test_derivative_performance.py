"""A derived Short may carry its own performance direction for its passage."""
from __future__ import annotations

import unittest

from clean_v2 import derived_short, owner_pack, production_package as package
from scripts.test_production_package import archive_bytes, manifest

SECTION = ("جملة افتتاحية طويلة بما يكفي للحديث. هنا تبدأ الفقرة المقتطعة وفيها فكرة قوية جدًا ومهمة. "
           "وهنا تنتهي الفقرة المقتطعة بجملة حاسمة. وبعدها تأتي جملة ختامية عادية للحلقة.")
START = "هنا تبدأ الفقرة المقتطعة وفيها فكرة قوية جدًا ومهمة."
END = "وهنا تنتهي الفقرة المقتطعة بجملة حاسمة."
CAND = {"start_text": START, "end_text": END, "performance": {"direction": "قوي وحاد"}}


class WindowTests(unittest.TestCase):
    def test_window_covers_start_to_end(self):
        windows = derived_short.window_performance(SECTION, [CAND])
        self.assertEqual(len(windows), 1)
        self.assertTrue(windows[0][0].startswith(START) and windows[0][0].endswith(END))

    def test_only_fragments_inside_the_passage_get_the_direction(self):
        windows = derived_short.window_performance(SECTION, [CAND])
        self.assertEqual(derived_short.direction_for_chunk(f"{START} {END}", windows), "قوي وحاد")
        self.assertEqual(derived_short.direction_for_chunk("جملة افتتاحية طويلة بما يكفي للحديث.", windows), "")
        self.assertEqual(derived_short.direction_for_chunk("وبعدها تأتي جملة ختامية عادية للحلقة.", windows), "")

    def test_candidate_without_performance_is_ignored(self):
        plain = {"start_text": START, "end_text": END}
        self.assertEqual(derived_short.window_performance(SECTION, [plain]), [])

    def test_ambiguous_or_missing_anchor_is_ignored(self):
        self.assertEqual(derived_short.window_performance("نص آخر تمامًا بلا أي مرساة هنا أبدًا.", [CAND]), [])
        self.assertEqual(derived_short.window_performance(SECTION + " " + START, [CAND]), [])


class ManifestTests(unittest.TestCase):
    def _doc(self, performance):
        doc = manifest("film")
        text = doc["script"]["sections"][1]["text"]
        sentences = [s.strip() for s in text.split(". ") if s.strip()]
        start, end = sentences[2] + ".", sentences[8] + "."
        doc["derivative"] = {"start_text": start, "end_text": end}
        if performance is not None:
            doc["derivative"]["performance"] = performance
        return doc

    def test_direction_is_accepted_and_bounded(self):
        for performance, ok in (({"direction": "قوي وحاد بلا صراخ"}, True), ({"direction": "x" * 801}, False),
                                ({"direction": "ok", "other": 1}, False), ("loud", False)):
            doc = self._doc(performance)
            with self.subTest(performance=str(performance)[:20]):
                if ok:
                    package.inspect_archive(archive_bytes(doc))
                else:
                    with self.assertRaises(owner_pack.OwnerPackError):
                        package.inspect_archive(archive_bytes(doc))


if __name__ == "__main__":
    unittest.main()
