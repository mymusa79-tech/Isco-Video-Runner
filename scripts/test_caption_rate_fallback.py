"""A pause snap must never squeeze a caption phrase above the readable ceiling."""
import unittest
from unittest import mock

from clean_v2 import podcast_captions as pc


class RateFallbackTests(unittest.TestCase):
    def test_snapped_flash_falls_back_to_word_weighted_cuts(self):
        tagged = [("A", ("كلمة " * 9).strip()), ("A", ("كلمة " * 9).strip())]
        duration = 4.0  # a punchy 4.5 words/second voice
        # a breath at 1.1 s pulls the cut within tolerance and squeezes nine words into 1.1 s
        snapped = pc.align_phrases(tagged, duration, [1.1])
        rate = max(len(c.split()) / (b - a) for _s, c, a, b in snapped)
        self.assertGreater(rate, pc.READABLE_WORDS_PER_SECOND)
        weighted = pc.align_phrases(tagged, duration, [])
        rate = max(len(c.split()) / (b - a) for _s, c, a, b in weighted)
        self.assertLess(rate, pc.READABLE_WORDS_PER_SECOND)


if __name__ == "__main__":
    unittest.main()
