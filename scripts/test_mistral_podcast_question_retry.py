import unittest

from clean_v2.providers import (
    ProviderAdapter,
    ProviderRouter,
    _mistral_podcast_question_validator_retry_prompt,
)


def _router(calls):
    def fake(prompt, max_tokens, stage):
        calls.append(prompt)
        return {"n": len(calls)}
    return ProviderRouter((ProviderAdapter("mistral", fake, accepts_stage=True),))


class MistralPodcastQuestionRetryTests(unittest.TestCase):
    def test_small_A_turn_overrun_retried_once_under_45_word_contract(self):
        calls = []
        router = _router(calls)

        def validator(candidate):
            if candidate["n"] == 1:
                raise RuntimeError(
                    "podcast_listener_proxy_A_turn_too_long words=53 maximum=45"
                )
            return {"ok": True}

        out = router.route(
            stage="script",
            prompt="BASE PODCAST PROMPT",
            max_tokens=18000,
            validator=validator,
        )

        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertIn("MISTRAL_PODCAST_QUESTION_VALIDATOR_RETRY", calls[1])
        self.assertIn("owner-approved maximum is 45", calls[1])
        self.assertIn("at or below 45 words", calls[1])
        self.assertTrue(
            any(
                event["reason"] == "mistral_podcast_question_validator_retry"
                for event in router.events
            )
        )

    def test_retry_is_bounded_to_one(self):
        calls = []
        router = _router(calls)

        with self.assertRaises(RuntimeError):
            router.route(
                stage="script",
                prompt="BASE PODCAST PROMPT",
                max_tokens=18000,
                validator=lambda _candidate: (_ for _ in ()).throw(
                    RuntimeError(
                        "podcast_listener_proxy_A_turn_too_long words=53 maximum=45"
                    )
                ),
            )

        self.assertEqual(len(calls), 2)

    def test_large_or_unrelated_rejection_does_not_spend_retry(self):
        self.assertIsNone(
            _mistral_podcast_question_validator_retry_prompt(
                "BASE",
                RuntimeError(
                    "podcast_listener_proxy_A_turn_too_long words=54 maximum=45"
                ),
            )
        )
        self.assertIsNone(
            _mistral_podcast_question_validator_retry_prompt(
                "BASE",
                RuntimeError("speaker_A_share_outside_30_60_percent"),
            )
        )
        self.assertIsNone(
            _mistral_podcast_question_validator_retry_prompt(
                "BASE",
                ValueError(
                    "podcast_listener_proxy_A_turn_too_long words=53 maximum=45"
                ),
            )
        )


if __name__ == "__main__":
    unittest.main()
