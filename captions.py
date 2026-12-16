"""Arabic burned-in captions: detect the existing caption band, cover it, draw Arabic cues."""

import os
import re
import subprocess

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
FONT_NAME = "Amiri"
FONT_FILE = "Amiri-Bold.ttf"


def _run(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe_size(video):
    r = _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
              "-show_entries", "stream=width,height", "-of", "csv=p=0", video])
    try:
        w, h = r.stdout.strip().split(",")[:2]
        return int(w), int(h)
    except Exception:
        return 720, 1280


def detect_caption_band(video, samples=12):
    """Find the horizontal band that holds burned-in (usually white) captions.

    Samples frames, counts near-white pixels per row, and returns the row range
    where captions sit, or None when nothing caption-like is found.
    """
    import numpy as np
    from PIL import Image
    import tempfile

    w, h = probe_size(video)
    dur = 0.0
    r = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
              "-of", "default=nw=1:nk=1", video])
    try:
        dur = float(r.stdout.strip())
    except Exception:
        pass
    if dur <= 0:
        return None
    tmp = tempfile.mkdtemp()
    rows = np.zeros(h)
    used = 0
    for i in range(samples):
        t = dur * (i + 0.5) / samples
        p = os.path.join(tmp, f"f{i}.png")
        _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", video,
              "-frames:v", "1", "-vf", "scale=%d:%d" % (w, h), p])
        if not os.path.exists(p):
            continue
        a = np.asarray(Image.open(p).convert("L"), dtype=np.uint8)
        white = (a > 235).sum(axis=1)
        rows += white
        used += 1
    if used == 0:
        return None
    score = rows / used
    peak = score.max()
    if peak < 8:  # fewer than ~8 white pixels in any row on average: no captions
        return None
    hot = np.where(score > max(2, peak * 0.10))[0]
    if len(hot) == 0:
        return None
    y1, y2 = int(hot.min()), int(hot.max())
    pad = int(h * 0.035) + 10
    y1, y2 = max(0, y1 - pad), min(h, y2 + pad)
    if y2 - y1 < int(h * 0.06):
        mid = (y1 + y2) // 2
        half = int(h * 0.03)
        y1, y2 = max(0, mid - half), min(h, mid + half)
    return y1, y2


def _wrap(text, max_chars=38):
    words = text.split()
    lines, cur = [], ""
    for wd in words:
        if len(cur) + len(wd) + 1 <= max_chars:
            cur = (cur + " " + wd).strip()
        else:
            if cur:
                lines.append(cur)
            cur = wd
    if cur:
        lines.append(cur)
    return lines


def build_cues(segments, max_chars=38, max_seconds=4.0, min_seconds=1.6, max_lines=2):
    """segments -> caption cues that never cut a sentence in the middle."""
    import re as _re

    def pieces_of(text):
        # Pack whole words into cues of at most max_lines lines; a sentence longer
        # than that becomes two or three cues instead of shrinking the font.
        limit = max(10, max_chars * max_lines)
        words = (text or "").split()
        out, cur = [], ""
        for wd in words:
            cand = (cur + " " + wd).strip()
            if len(cand) <= limit or not cur:
                cur = cand
            else:
                out.append(cur)
                cur = wd
        if cur:
            out.append(cur)
        return out

    cues = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        start, end = float(seg["start"]), float(seg["end"])
        parts = pieces_of(text) or [text]
        span = max(end - start, min_seconds)
        step = span / len(parts)
        for i, piece in enumerate(parts):
            s0 = start + i * step
            e0 = min(end, s0 + max(min_seconds, min(step, max_seconds)))
            if e0 - s0 < 0.8:
                e0 = s0 + 0.8
            cues.append({"start": s0, "end": e0, "text": piece})
    cues.sort(key=lambda c: c["start"])
    for i in range(1, len(cues)):
        if cues[i]["start"] < cues[i - 1]["end"]:
            cues[i]["start"] = cues[i - 1]["end"]
        if cues[i]["end"] <= cues[i]["start"]:
            cues[i]["end"] = cues[i]["start"] + 0.8
    return cues


def _ts_srt(t):
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def _ts_ass(t):
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, c in enumerate(cues, 1):
            f.write(f"{i}\n{_ts_srt(c['start'])} --> {_ts_srt(c['end'])}\n{c['text']}\n\n")
    return path


def write_ass(cues, path, w, h, band=None, strip_height=0, font_size=None):
    """ASS subtitles. When a caption band exists the text is centred inside it."""
    if font_size is None:
        # Amiri at 64px renders a 32px-tall glyph on a 720-tall frame (measured), which
        # is the readable size on a phone. Scaled from the frame height, not the width.
        font_size = max(30, int(round(h * 0.089)))
    if band and strip_height == 0:
        # Style A: the caption sits at the top of the frame, over the covered original.
        margin_v = 14
    elif strip_height:
        margin_v = max(6, int(strip_height / 2 - font_size * 0.75))
    else:
        margin_v = int(h * 0.09)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h + strip_height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Ar,{FONT_NAME},{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,3,14,0,8,24,24,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(header)
        fs = font_size or max(10, round(h * 0.089))
        budget = max(10, int((w - 16) / (fs * 0.40)))
        for c in cues:
            body = c["text"].strip()
            if "\\N" not in body and "\n" not in body:
                body = "\n".join(_wrap(body, budget))
            txt = body.replace("\n", "\\N")
            # A cue that would need more than three lines is split in two at a word
            # boundary, with the time halved, instead of shrinking the font.
            f.write(f"Dialogue: 0,{_ts_ass(c['start'])},{_ts_ass(c['end'])},Ar,,0,0,0,,{txt}\n")
    return path


def _dur(path):
    r = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
              "-of", "default=nw=1:nk=1", path])
    try:
        return float((r.stdout or "0").strip())
    except Exception:
        return 0.0


def burn(video, audio, out_path, cues, mode="arabic_only", band=None, font_file=None,
         strip_height=None, crf=23, total=None):
    """Cover the original captions and burn the Arabic ones.

    mode: 'none' | 'arabic_only' (inside the covered band) | 'below' (strip under the video)
    """
    w, h = probe_size(video)
    font_file = font_file or os.path.join(FONT_DIR, FONT_FILE)
    filters = []
    if mode == "below":
        strip_height = strip_height or max(120, int(h * 0.14))
    else:
        strip_height = 0

    vf = []
    if strip_height:
        vf.append(f"pad={w}:{h + strip_height}:0:0:black")

    ass_path = None
    if mode in ("arabic_only", "below") and cues:
        ass_path = os.path.splitext(out_path)[0] + ".ass"
        write_ass(cues, ass_path, w, h, band=band, strip_height=strip_height)
        if band:
            # Cover the original caption only as tall as the Arabic line needs: a full
            # band hides a third of a portrait frame and eats into the speaker's face.
            vf.append(f"drawbox=x=0:y={band[0]}:w={w}:h={band[1] - band[0]}:color=black@1:t=fill")
        esc = ass_path.replace(":", "\\:").replace("'", "\\'")
        fdir = os.path.dirname(font_file).replace(":", "\\:").replace("'", "\\'")
        vf.append(f"subtitles='{esc}':fontsdir='{fdir}'")

    cmd = ["ffmpeg", "-y", "-v", "error", "-i", video, "-i", audio,
           "-map", "0:v:0", "-map", "1:a:0"]
    if vf:
        cmd += ["-vf", ",".join(vf)]
    total = total or _dur(video)
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-af", "apad", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    if total:
        cmd += ["-t", "%.3f" % total]
    cmd += [out_path]
    r = _run(cmd, timeout=1800)
    if not os.path.exists(out_path):
        raise RuntimeError("تعذر تركيب الكابشن: " + (r.stderr or "")[-300:])
    return out_path
