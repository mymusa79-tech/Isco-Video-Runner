"""Listening probe: do the approved Gemini 3.8 voices read English (and mixed Arabic/English) well?

Uses the same Interactions REST shape as clean_v2.media._gemini38_synthesize but with English
styles, because the production styles are hard-wired to Modern Standard Arabic. It only writes
WAV files for a human to listen to; it never changes the production voice roster.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
MODELS = ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts")
VOICES = ("Charon", "Orus", "Algenib", "Iapetus")
STYLE_EN = "Clear, natural American English teacher for Arabic-speaking learners. No announcer tone."
STYLE_MIXED = (
    "Bilingual teacher. Arabic parts in clear natural Arabic; English parts in clear natural "
    "American English with correct English pronunciation. Switch smoothly between the two."
)


def read_corpus(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("samples") if isinstance(data, dict) else None
    if data.get("schema_version") != 1 or not isinstance(rows, list) or not rows:
        raise ValueError("bad corpus")
    ids: set[str] = set()
    for row in rows:
        if not all(str(row.get(k) or "").strip() for k in ("id", "lang", "direction", "text")):
            raise ValueError("sample needs id/lang/direction/text")
        if row["lang"] not in {"en", "mixed"} or row["id"] in ids:
            raise ValueError("bad lang or duplicate id")
        ids.add(row["id"])
    return rows


def build_payload(sample: dict, *, model: str, voice: str) -> dict:
    style = (STYLE_MIXED if sample["lang"] == "mixed" else STYLE_EN) + " " + sample["direction"]
    return {
        "model": model,
        "input": [{"type": "user_input", "content": [
            {"type": "text", "text": sample["text"],
             "annotations": [{"type": "speech_metadata", "style": style}]}]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }


def extract_audio(decoded: dict) -> bytes:
    for step in reversed(decoded.get("steps") or []):
        for block in reversed(step.get("content") or []):
            if isinstance(block, dict) and block.get("type") == "audio" and isinstance(block.get("data"), str):
                return base64.b64decode(block["data"], validate=True)
    raise RuntimeError("no_audio_payload")


def synthesize(api_key: str, payload: dict, out: Path, *, retries: int = 2) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    for attempt in range(retries + 1):
        req = urllib.request.Request(ENDPOINT, data=body, method="POST", headers={
            "Content-Type": "application/json", "x-goog-api-key": api_key, "User-Agent": "Isco-English-Probe/1"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                audio = extract_audio(json.loads(resp.read().decode("utf-8")))
            break
        except urllib.error.HTTPError as exc:
            if exc.code in {429, 500, 503} and attempt < retries:
                time.sleep(20 * (attempt + 1))
                continue
            raise RuntimeError(f"http_{exc.code}") from None
    if not audio.startswith(b"RIFF"):
        raise RuntimeError("not_wav")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(audio)
    with wave.open(str(out), "rb") as wav:
        if wav.getnframes() <= 0:
            raise RuntimeError("empty_wav")


def run(corpus: Path, output: Path, voices: tuple[str, ...], model: str) -> dict:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise SystemExit("GEMINI_API_KEY missing")
    if model not in MODELS:
        raise SystemExit(f"model must be one of {MODELS}")
    status: dict[str, str] = {}
    for sample in read_corpus(corpus):
        for voice in voices:
            key = f"{voice}/{sample['id']}"
            try:
                synthesize(api_key, build_payload(sample, model=model, voice=voice),
                           output / voice / f"{sample['id']}.wav")
                status[key] = "ok"
            except Exception as exc:  # keep going; report per sample
                status[key] = f"error: {type(exc).__name__}: {str(exc)[:120]}"
    (output / "status.json").write_text(json.dumps({"model": model, "status": status}, indent=2), encoding="utf-8")
    return status


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--corpus", type=Path, default=Path("scripts/english_voice_probe_corpus.json"))
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--voices", default=",".join(VOICES))
    p.add_argument("--model", default=MODELS[0])
    a = p.parse_args()
    print(json.dumps(run(a.corpus, a.output, tuple(v for v in a.voices.split(",") if v), a.model), indent=2))


if __name__ == "__main__":
    main()
