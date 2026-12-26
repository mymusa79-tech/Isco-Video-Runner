"""Optional approved loop clip(s) for a Film / Podcast package: one clip for a one-picture package, or one clip per scene.

``production.json`` declares ``"loop": "assets/loop.mp4"``. The single approved still stays
the scene asset (planning, review, covers); at render time the clip repeats continuously
under the identity cards and captions instead of that still.

The structural check is pure Python because the Telegram import job has no FFmpeg. Where
FFmpeg exists (production), the clip is also decoded in full before any voice is spent.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

LOOP_ASSET = "assets/loop.mp4"
SCENE_LOOP = re.compile(r"assets/loop_[0-9]{2}\.mp4\Z")  # one loop per scene: loop_01.mp4, loop_02.mp4 ...
SCENE_CLIP = re.compile(r"assets/clip_[0-9]{2}\.mp4\Z")  # a looping shot for ONE scene among still scenes: clip_01.mp4 ...
MAX_LOOP_BYTES = 10 * 1024 * 1024
MIN_SECONDS, MAX_SECONDS = 2.0, 12.0
MIN_WIDTH, MAX_WIDTH, MAX_HEIGHT = 1280, 1920, 1088
_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}


class LoopClipError(ValueError):
    pass


def _boxes(data: bytes):
    position = 0
    while position + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[position:position + 8])
        header = 8
        if size == 1:
            if position + 16 > len(data):
                raise LoopClipError("truncated")
            size, header = struct.unpack(">Q", data[position + 8:position + 16])[0], 16
        elif size == 0:
            size = len(data) - position
        if size < header or position + size > len(data):
            raise LoopClipError("truncated")
        yield kind, data[position + header:position + size]
        position += size
    if position != len(data):
        raise LoopClipError("trailing_bytes")


def _walk(data: bytes):
    for kind, body in _boxes(data):
        yield kind, body
        if kind in _CONTAINERS:
            yield from _walk(body)


def probe(data: bytes) -> dict:
    """Duration, size, codec and track kinds read from the MP4 boxes."""
    try:
        top = dict(_boxes(data))
        if b"ftyp" not in top or b"moov" not in top or b"mdat" not in top:
            raise LoopClipError("not_mp4")
        seconds, handlers, codecs, sizes = 0.0, [], [], []
        for kind, body in _walk(top[b"moov"]):
            if kind == b"mvhd":
                scale, length = (struct.unpack(">IQ", body[20:32]) if body[0] == 1
                                 else struct.unpack(">II", body[12:20]))
                seconds = length / scale
            elif kind == b"hdlr":
                handlers.append(body[8:12])
            elif kind == b"stsd":
                codecs.append(body[12:16])
            elif kind == b"tkhd":
                sizes.append(tuple(v >> 16 for v in struct.unpack(">II", body[-8:])))
    except (struct.error, IndexError, ZeroDivisionError) as exc:
        raise LoopClipError("malformed") from exc
    return {"seconds": seconds, "handlers": handlers, "codecs": codecs, "sizes": sizes}


def problem(data: bytes) -> str:
    """Why the clip is unusable, or "" when it is fine."""
    if not data or len(data) > MAX_LOOP_BYTES:
        return "حجم loop.mp4 يجب ألا يتجاوز 10MB."
    try:
        info = probe(data)
    except LoopClipError:
        return "loop.mp4 ليس ملف MP4 سليمًا."
    if info["handlers"] != [b"vide"] or info["codecs"] != [b"avc1"] or len(info["sizes"]) != 1:
        return "loop.mp4: مسار فيديو H.264 واحد فقط، بلا صوت."
    if not MIN_SECONDS <= info["seconds"] <= MAX_SECONDS:
        return "مدة loop.mp4 من 2 إلى 12 ثانية."
    width, height = info["sizes"][0]
    if not (MIN_WIDTH <= width <= MAX_WIDTH and height <= MAX_HEIGHT and abs(width / height - 16 / 9) < 0.02):
        return "أبعاد loop.mp4 أفقية 16:9 بين 1280×720 و1920×1080."
    if shutil.which("ffmpeg") and not _decodes(data):
        return "loop.mp4 تالف: تعذر فك ترميزه بالكامل."
    return ""


def _decodes(data: bytes) -> bool:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "loop.mp4"
        path.write_bytes(data)
        try:
            result = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-xerror", "-i", str(path),
                                     "-f", "null", "-"], capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0 and not result.stderr.strip()
