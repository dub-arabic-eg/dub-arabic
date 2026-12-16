"""Dubbing pipeline: any video URL/file -> Arabic dub.

Free stack: yt-dlp, ffmpeg, faster-whisper, MyMemory translate, edge-tts (or Chatterbox for voice cloning).
"""

import asyncio
import json
import os
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request

import captions
import egyptian

WORK = os.environ.get("DUB_WORKDIR", tempfile.gettempdir())


def _run(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _run_bytes(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, timeout=timeout)


def duration(path):
    r = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
              "-of", "default=nw=1:nk=1", path])
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


PROXY = os.environ.get("DUB_PROXY", "https://dl-proxy.garoudyrayan.workers.dev/")


def _proxy_url(url, ref=None, ua=None):
    import urllib.parse as _up
    q = "?url=" + _up.quote(url, safe="")
    if ref:
        q += "&ref=" + _up.quote(ref, safe="")
    if ua:
        q += "&ua=" + _up.quote(ua, safe="")
    return PROXY.rstrip("/") + "/" + q


def _download(url, out_path, headers=None, timeout=900):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(out_path, "wb") as f:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
    return out_path


def _is_video_file(path):
    """Reject an HTML page saved with a video extension before ffmpeg ever sees it."""
    try:
        with open(path, "rb") as f:
            head = f.read(200)
    except Exception:
        return False
    if len(head) < 12:
        return False
    if head[4:8] == b"ftyp":            # mp4 / mov / m4v
        return True
    if head[:4] == b"\x1aE\xdf\xa3":    # webm / mkv
        return True
    if head[0] == 0x47 and head[188:189] == b"\x47":  # mpeg-ts
        return True
    return False


def _page_media_url(html):
    """Pull the best playable media URL out of a page's mediaDefinitions block."""
    import re
    i = html.find("mediaDefinitions")
    if i < 0:
        return None
    seg = html[i:i + 20000]
    best_mp4 = None
    best_hls = None
    for m in re.finditer(r'"videoUrl":"(.*?)"', seg):
        pre = seg[max(0, m.start() - 500):m.start()]
        heights = re.findall(r'"height":(\d+)', pre)
        formats = re.findall(r'"format":"(\w+)"', pre)
        url = m.group(1).replace("\\/", "/").replace("\\u0026", "&")
        if not url.startswith("http"):
            continue
        height = int(heights[-1]) if heights else 0
        fmt = formats[-1] if formats else ""
        if fmt == "mp4" and height <= 1080:
            if best_mp4 is None or height > best_mp4[0]:
                best_mp4 = (height, url)
        elif fmt == "hls" and height <= 720:
            if best_hls is None or height > best_hls[0]:
                best_hls = (height, url)
    # HLS first: the site's own mp4 "get_media" link needs a browser session and comes
    # back as an HTML page from the server, while the HLS playlist downloads fine.
    out = []
    if best_hls:
        out.append(best_hls[1])
    if best_mp4:
        out.append(best_mp4[1])
    return out


def _proxy_bytes(url, ref=None, timeout=90):
    import urllib.request
    req = urllib.request.Request(
        _proxy_url(url, ref=ref),
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _hls_via_proxy(master, outdir, ref=None):
    """Download an HLS stream through the worker proxy, then mux it locally.

    The signed CDN URL is tied to the IP that loaded the page, so every request has
    to leave through the same proxy that fetched the page. Segments are fetched as
    files and handed to ffmpeg through a local playlist: the streams are fragmented
    MP4, which ffmpeg only reads correctly through the HLS demuxer.
    """
    import urllib.parse
    import concurrent.futures

    txt = _proxy_bytes(master, ref).decode("utf-8", "replace")
    variants = [l.strip() for l in txt.splitlines() if ".m3u8" in l and not l.startswith("#")]
    if variants:
        master = urllib.parse.urljoin(master, variants[0])
        txt = _proxy_bytes(master, ref).decode("utf-8", "replace")

    segs = [urllib.parse.urljoin(master, l.strip())
            for l in txt.splitlines() if l.strip() and not l.startswith("#")]
    if not segs:
        raise RuntimeError("مفيش مقاطع في الـm3u8")

    work = os.path.join(outdir, "segs")
    os.makedirs(work, exist_ok=True)

    def grab(item):
        i, u = item
        p = os.path.join(work, "%04d.ts" % i)
        if os.path.exists(p) and os.path.getsize(p) > 10000:
            return p
        for _ in range(3):
            try:
                data = _proxy_bytes(u, ref, timeout=120)
            except Exception:
                continue
            if len(data) > 10000 and (data[4:8] in (b"ftyp", b"moof") or data[0] == 0x47):
                with open(p, "wb") as f:
                    f.write(data)
                return p
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        got = list(ex.map(grab, list(enumerate(segs))))
    if any(g is None for g in got):
        raise RuntimeError("مقطع من الفيديو مش راضي ينزل (%d من %d)"
                           % (sum(1 for g in got if g is None), len(segs)))

    playlist = os.path.join(work, "local.m3u8")
    with open(playlist, "w") as f:
        f.write("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:17\n"
                "#EXT-X-PLAYLIST-TYPE:VOD\n")
        for i in range(len(got)):
            f.write("#EXTINF:10.0,\n%04d.ts\n" % i)
        f.write("#EXT-X-ENDLIST\n")

    mp4 = os.path.join(outdir, "source.mp4")
    r = _run(["ffmpeg", "-y", "-v", "error", "-i", playlist, "-c", "copy",
              "-bsf:a", "aac_adtstoasc", mp4])
    if not (os.path.exists(mp4) and os.path.getsize(mp4) > 10000):
        raise RuntimeError("ffmpeg مقدرش يجمع المقاطع: " + (r.stderr or "")[-200:])
    for f in os.listdir(work):
        try:
            os.remove(os.path.join(work, f))
        except Exception:
            pass
    return mp4


def fetch_video(src, outdir):
    """Local path, or a URL tried in this order:

    1. yt-dlp with several player clients and real browser headers
    2. a plain download with browser headers
    3. the same download through the Cloudflare Worker proxy (different egress IP)
    4. a plain download with no headers
    """
    if os.path.exists(src):
        return src

    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")
    out_tmpl = os.path.join(outdir, "source.%(ext)s")
    base = ["yt-dlp", "--no-playlist", "--max-filesize", "500M", "--no-warnings",
            "--user-agent", UA,
            "--add-header", "Accept-Language:en-US,en;q=0.9",
            "-f", "bv*[height<=720]+ba/b[height<=720]/b",
            "--merge-output-format", "mp4", "-o", out_tmpl]
    attempts = [
        ["--extractor-args", "youtube:player_client=android_vr,tv,web_safari"],
        ["--extractor-args", "youtube:player_client=web_embedded,ios"],
        [],
    ]
    err = ""
    import time as _t
    for extra in attempts:
        for try_i in range(2):
            for f in os.listdir(outdir):
                if f.startswith("source."):
                    os.remove(os.path.join(outdir, f))
            r = _run(base + extra + [src], timeout=600)
            for f in os.listdir(outdir):
                if f.startswith("source."):
                    return os.path.join(outdir, f)
            err = (r.stderr or "")[-300:]
            if "403" in err or "Forbidden" in err or "429" in err:
                _t.sleep(3)      # the site throttles the server IP; one more go after a pause
                continue
            break

    direct = os.path.join(outdir, "source.mp4")
    hdrs = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    for attempt_url, attempt_headers, label in (
        (src, hdrs, "مباشر"),
        (_proxy_url(src, ua=UA), {"User-Agent": UA}, "بروكسي"),
        (src, {"User-Agent": "Mozilla/5.0"}, "مباشر بدون هيدرز"),
    ):
        for try_i in range(2):
            if try_i:
                _t.sleep(3)
            try:
                _download(attempt_url, direct, attempt_headers)
                if os.path.getsize(direct) > 20000 and _is_video_file(direct):
                    return direct
            except Exception as exc:
                err = f"{label}: {exc}"

    # The site answered with its web page instead of the file. Read the media URL
    # out of that page and pull the stream through the same proxy.
    page = ""
    try:
        if os.path.exists(direct):
            with open(direct, "rb") as f:
                page = f.read(4_000_000).decode("utf-8", "replace")
    except Exception:
        page = ""
    media = _page_media_url(page) if page else []
    for cand in (media or []):
        try:
            if ".m3u8" in cand:
                out = _hls_via_proxy(cand, outdir, ref=src)
            else:
                out = os.path.join(outdir, "source.mp4")
                _download(_proxy_url(cand, ref=src, ua=UA), out, {"User-Agent": UA})
            if _is_video_file(out) and duration(out) > 0:
                return out
            err += " | الملف اللي رجع مش فيديو"
        except Exception as exc:
            err += f" | media: {exc}"
    raise RuntimeError("تعذر تنزيل الفيديو (الموقع رجّع صفحة ويب مش ملف فيديو): " + err)


def _shrink(video, outdir, max_h=720):
    """Downscale before any heavy work: the free container has ~1 GB of RAM."""
    w, h = 0, 0
    r = _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
              "-show_entries", "stream=width,height", "-of", "csv=p=0", video])
    try:
        w, h = [int(x) for x in r.stdout.strip().split(",")[:2]]
    except Exception:
        return video
    if h <= max_h:
        return video
    out = os.path.join(outdir, "small.mp4")
    _run(["ffmpeg", "-y", "-v", "error", "-i", video, "-vf", f"scale=-2:{max_h}",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-c:a", "copy", out])
    return out if os.path.exists(out) else video


def _trim_cache(limit_mb=300):
    try:
        total = sum(os.path.getsize(os.path.join(CACHE_DIR, f)) for f in os.listdir(CACHE_DIR))
        if total <= limit_mb * 1024 * 1024:
            return
        files = sorted((os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)),
                       key=os.path.getmtime)
        for f in files:
            os.remove(f)
            total -= os.path.getsize(f) if os.path.exists(f) else 0
            if total <= limit_mb * 1024 * 1024 * 0.6:
                break
    except Exception:
        pass


def extract_audio(video, outdir, sr=16000):
    wav = os.path.join(outdir, "src.wav")
    _run(["ffmpeg", "-y", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", str(sr), wav])
    if not os.path.exists(wav):
        raise RuntimeError("تعذر استخراج الصوت من الفيديو")
    return wav


def transcribe(audio, model_size="base", language=None):
    import numpy as np
    from faster_whisper import WhisperModel
    model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=2)
    # decode with ffmpeg to raw PCM so we never depend on PyAV's API version
    raw = _run_bytes(["ffmpeg", "-v", "error", "-i", audio, "-f", "f32le", "-ac", "1", "-ar", "16000", "-"]).stdout
    pcm = np.frombuffer(raw, dtype=np.float32)
    segs, info = model.transcribe(pcm, vad_filter=True, beam_size=5, language=language)
    segments = [{"start": float(s.start), "end": float(s.end), "text": s.text.strip()} for s in segs]
    segments = [s for s in segments if s["text"]]
    text = " ".join(s["text"] for s in segments).strip()
    return text, info.language, segments


EG_ALL_PROMPT = (
    "دي محادثة واحدة متقسّمة سطور. ترجمها للعامية المصرية اللي بتتقال في الشارع، "
    "جمل قصيرة زي الكلام الطبيعي مش ترجمة حرفية، والترجمة مترابطة زي حد بيتكلم.\n"
    "قواعد إلزامية:\n"
    "content creator ← بتعمل محتوى (مش كاتب ولا صانع)\n"
    "camera shy ← مكسوف من الكاميرا (مش خجول)\n"
    "oh my God ← يا نهار (مش يا إلهي)\n"
    "I couldn't ← مش هقدر (مش ماقدرتش)\n"
    "so here's ← فيه\n"
    "this / that ← ده\n"
    "ممنوع: إنشاء · التي · الذي · سوف · ليس · أيها · القيام · إلى · إن تعمله · هم · نحن.\n"
    "ممنوع تترجم cut حرفياً لو مش قصده قطع فعلي: I'm going to get the sticky part ← هاخد الجزء اللاصق (مش هقطع نفسي).\n"
    "Velcro دايماً فيلكرو، وباتش/باتشات زي ما هي.\n"
    "أمثلة معتمدة:\n"
    "«Do you really want to become a content creator» ← «عايز تبقى بتعمل محتوى بجد؟»\n"
    "«but you're like camera shy?» ← «بس إنت مكسوف من الكاميرا؟»\n"
    "«This is so much more common than you would think» ← «ده بيحصل مع ناس أكتر ما تتخيل»\n"
    "«Whenever I'm doing one-on-one coaching calls» ← «كل ما بعمل كولات تدريب فردية»\n"
    "«hey, you should be like talking more to the camera» ← «يا عم، إنت لازم تتكلم أكتر مع الكاميرا»\n"
    "«having a more engaged following» ← «وتخلي متابعينك يتفاعلوا أكتر»\n"
    "«and they're like, oh my God, I'm so camera shy» ← «وبيقولهولي: يا نهار، أنا مكسوف من الكاميرا»\n"
    "«I couldn't do that» ← «مش هقدر أعمل كده»\n"
    "«So here's an exercise that you can do» ← «فيه تمرين تعمله»\n"
    "رجّع JSON بس بالشكل: [{\"i\": 0, \"ar\": \"…\"}] بنفس عدد السطور وبنفس الترتيب."
)


def translate_all(segments, key=None, chunk=9, gap=6.0):
    """Translate the whole transcript in chunks, each call seeing the full text as context.

    One call for everything hit Groq's free-tier rate limit (HTTP 429), so the lines go
    in groups of nine with a pause between groups and two retries per group.
    """
    import time as _t
    import re as _re
    key = key or groq_key()
    if not key or not segments:
        return None
    lines = [sg["text"] for sg in segments]
    send = [_preterm(t) for t in lines]
    context = "\n".join("%d| %s" % (i, t) for i, t in enumerate(send))
    result = {}
    # gpt-oss-20b first: qwen's free quota is 100 requests a day and it runs out fast.
    models = [os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"), "qwen/qwen3.8-27b"]
    for start_i in range(0, len(lines), chunk):
        part = "\n".join("%d| %s" % (i, send[i]) for i in range(start_i, min(len(lines), start_i + chunk)))
        user = "النص الكامل للسياق:\n%s\n\nترجم السطور دي بس:\n%s" % (context, part)
        got = None
        for attempt in range(3):
            model = models[0] if attempt < 2 else models[1]
            try:
                out = _groq_chat(EG_ALL_PROMPT, user, key, model=model, timeout=60,
                                 max_tokens=3000, reasoning="low")
                m = _re.search(r"\[.*\]", out or "", _re.S)
                if m:
                    data = json.loads(m.group(0))
                    got = {}
                    for item in data:
                        try:
                            got[int(item["i"])] = str(item["ar"]).strip()
                        except Exception:
                            continue
                    if got:
                        break
            except Exception as exc:
                if "429" in repr(exc):
                    _t.sleep(20)
                    continue
                _t.sleep(3)
        if got:
            result.update(got)
        _t.sleep(gap)
    if not result:
        return None
    out = []
    failed = []
    for i, en in enumerate(lines):
        ar = _norm_ar(_msa_scrub(result.get(i, "")))
        if not _line_ok(en, ar):
            ar = ""
            failed.append(i)
        out.append(ar)
    if failed:
        # one retry for the lines that drifted, on their own so there is less to get wrong
        part = "\n".join("%d| %s" % (i, lines[i]) for i in failed)
        try:
            again = _groq_chat(EG_ALL_PROMPT, "ترجم السطور دي بس، من غير أي زيادة:\n" + part,
                               key, timeout=60, max_tokens=2000, reasoning="low")
            m = _re.search(r"\[.*\]", again or "", _re.S)
            if m:
                for item in json.loads(m.group(0)):
                    i = int(item.get("i", -1))
                    if i in failed:
                        ar = _norm_ar(_msa_scrub(str(item.get("ar", "")).strip()))
                        if _line_ok(lines[i], ar):
                            out[i] = ar
        except Exception:
            pass
    return out


TERMS = [("velcro", "فيلكرو"), ("patches", "باتشات"), ("patch", "باتش"),
         ("stickers", "ستيكرات"), ("sticker", "ستيكر"), ("sunroof", "فتحة السقف"),
         ("felt", "جوخ"), ("face time", "فيس تايم"), ("facetime", "فيس تايم")]


def _preterm(text):
    """Swap unusual English nouns for the Arabic word people actually use."""
    out = " " + (text or "") + " "
    low = out.lower()
    for en, ar in TERMS:
        idx = 0
        while True:
            i = low.find(en, idx)
            if i < 0:
                break
            out = out[:i] + ar + out[i + len(en):]
            low = out.lower()
            idx = i + len(ar)
    return out.strip()


_AR_FIX = [
    (re.compile(r"فيلكرو[يى]?|فيليكرو[يى]?|فلكرو[يى]?"), "فيلكرو"),
    (re.compile(r"أه يا باتشات"), "آه، الباتشات"),
    (re.compile(r"هقطع نفسي"), "هاخد الجزء اللاصق"),
]


def _norm_ar(text):
    """Force the glossary words and known artifacts to one fixed form."""
    out = text or ""
    for pat, rep in _AR_FIX:
        out = pat.sub(rep, out)
    return out


def _line_ok(en, ar):
    """Reject a line that drifted: wrong length, banned words, or nothing at all."""
    if not (ar or "").strip():
        return False
    if _has_msa(ar):
        return False
    we = max(1, len((en or "").split()))
    wa = len(ar.split())
    ratio = wa / we
    return 0.35 <= ratio <= 1.8


def fix_transcript(segments, key=None):
    """One pass over the whole transcript to repair words whisper misheard.

    Line-by-line context matters: a single wrong word ("hospital" for "hostel")
    turns the translation into nonsense, and the model fixes it better when it can
    read the surrounding lines.
    """
    key = key or groq_key()
    if not key or not segments:
        return segments, 0
    import json as _json
    lines = [sg["text"] for sg in segments]
    numbered = "\n".join("%d| %s" % (i, t) for i, t in enumerate(lines))
    prompt = ("دي تفريغ صوتي فيه أخطاء سماعية. صحّح الكلمات الغلط من السياق. "
              "رجّع نفس عدد السطور بنفس الترتيب وبصيغة «رقم| النص»، من غير أي شرح.")
    try:
        out = _groq_chat(prompt, numbered, key)
    except Exception:
        return segments, 0
    fixed = 0
    for line in (out or "").splitlines():
        if "|" not in line:
            continue
        head, _, body = line.partition("|")
        try:
            i = int(head.strip())
        except Exception:
            continue
        body = body.strip()
        if 0 <= i < len(segments) and body and body != lines[i]:
            segments[i]["text"] = body
            fixed += 1
    return segments, fixed


def _groq_chat(system, user, key, model=None, timeout=30, max_tokens=1500, reasoning=None):
    import urllib.request
    payload = {
        "model": model or os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"),
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    if reasoning:
        payload["reasoning_effort"] = reasoning
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions", data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read().decode())
    return (out["choices"][0]["message"]["content"] or "").strip()


def _has_arabic(s):
    return sum(1 for c in s if "\u0600" <= c <= "\u06FF") >= 3


def _gtx(chunk, src="en", tgt="ar"):
    q = urllib.parse.urlencode({"client": "gtx", "sl": src, "tl": tgt, "dt": "t", "q": chunk[:1500]})
    req = urllib.request.Request(
        "https://translate.googleapis.com/translate_a/single?" + q,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=40) as r:
        d = json.load(r)
    return "".join(seg[0] for seg in d[0] if seg[0])


def _mymemory(chunk, src="en", tgt="ar"):
    q = urllib.parse.urlencode({"q": chunk[:480], "langpair": f"{src}|{tgt}", "mt": 1})
    with urllib.request.urlopen("https://api.mymemory.translated.net/get?" + q, timeout=40) as r:
        d = json.load(r)
    return d.get("responseData", {}).get("translatedText", "")


LAST_TRANSLATE_FALLBACKS = []


_ARGOS_READY = False


def _argos_ready(src="en", tgt="ar"):
    """Install the Argos language package once, locally. No API, no key, no rate limit."""
    global _ARGOS_READY
    import argostranslate.package as pkg
    import argostranslate.translate as tr

    installed = [p for p in pkg.get_installed_packages() if p.from_code == src and p.to_code == tgt]
    if not installed:
        pkg.update_package_index()
        avail = [p for p in pkg.get_available_packages() if p.from_code == src and p.to_code == tgt]
        if not avail:
            raise RuntimeError(f"Argos: مفيش حزمة {src}->{tgt}")
        pkg.install_from_path(avail[0].download())
    _ARGOS_READY = True
    return tr


def _argos(chunk, src="en", tgt="ar"):
    tr = _argos_ready(src, tgt)
    return tr.translate(chunk, src, tgt)


def _chunk(text, limit=1400):
    parts = re.split(r"(?<=[.!?])\s+", text)
    out, cur = [], ""
    for p in parts:
        if len(cur) + len(p) < limit:
            cur = (cur + " " + p).strip()
        else:
            if cur:
                out.append(cur)
            cur = p
    if cur:
        out.append(cur)
    return out


def translate(text, src="en", tgt="ar"):
    """Translate with as few requests as possible, and never accept output in the wrong script.

    Fewer, bigger requests matter: the free Google endpoint and MyMemory both rate-limit by
    IP, and a Streamlit Cloud IP gets throttled when we fire one request per sentence.
    Any chunk no provider can translate is retried with backoff, then kept as-is and
    reported (LAST_TRANSLATE_FALLBACKS) so the app can warn instead of silently speaking
    English in an Arabic voice.
    """
    import time as _time

    out, fallbacks = [], []
    for c in _chunk(text):
        got = ""
        for attempt in range(4):
            for fn in (_argos, _gtx, _mymemory):
                try:
                    cand = fn(c, src, tgt)
                except Exception:
                    continue
                if cand and _has_arabic(cand):
                    got = cand
                    break
            if got:
                break
            _time.sleep(0.8 * (attempt + 1))
        if not got:
            fallbacks.append(c[:60])
            raise RuntimeError("الترجمة فشلت — حاول تاني. مفيش ناتج هيتعمل بنص مش مترجم.")
        out.append(got)
        _time.sleep(0.2)
    LAST_TRANSLATE_FALLBACKS[:] = fallbacks
    return " ".join(out)


LAST_VOICE = ""
CACHE_DIR = os.environ.get("DUB_CACHE", os.path.join(tempfile.gettempdir(), "dub_cache"))


def _split_for_tts(text, limit=140):
    parts = re.split(r"(?<=[.!?؟])\s+", (text or "").strip())
    chunks, cur = [], ""
    for p in parts:
        if not p.strip():
            continue
        if len(cur) + len(p) + 1 <= limit:
            cur = (cur + " " + p).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = p
    if cur:
        chunks.append(cur)
    return chunks


def tts_edge(text, voice="ar-EG-ShakirNeural", outdir=None, concurrency=16):
    """Generate speech in parallel: one edge-tts request per sentence, up to `concurrency` at once.

    Sequential generation was the slowest step of the whole pipeline (about 87 s for a
    40 s clip). Each request only takes about a second, so running them together is the
    difference between 87 s and a couple of seconds.
    """
    import hashlib
    import edge_tts

    if not (text or "").strip():
        raise RuntimeError("مفيش نص للتحدث")

    os.makedirs(CACHE_DIR, exist_ok=True)
    chunks = _split_for_tts(text) or [text]
    work = os.path.join(outdir or WORK)
    os.makedirs(work, exist_ok=True)

    key = hashlib.sha1((voice + "|" + text).encode("utf-8")).hexdigest()[:16]
    cached = os.path.join(CACHE_DIR, key + ".mp3")
    if os.path.exists(cached) and os.path.getsize(cached) > 1000:
        return cached

    paths = []
    for i, c in enumerate(chunks):
        h = hashlib.sha1((voice + "|" + c).encode("utf-8")).hexdigest()[:16]
        paths.append((c, os.path.join(CACHE_DIR, h + ".mp3")))

    sem = asyncio.Semaphore(max(1, concurrency))

    def _gtts(chunk, path):
        """Fallback voice: Google Translate TTS, free and keyless. MSA accent, not Egyptian."""
        from gtts import gTTS
        gTTS(text=chunk, lang="ar", tld="com.eg").save(path)
        return os.path.exists(path) and os.path.getsize(path) > 1000

    errors = []
    used = {"edge": 0, "gtts": 0}

    async def one(chunk, path):
        if os.path.exists(path) and os.path.getsize(path) > 1000:
            return
        async with sem:
            for _ in range(3):
                try:
                    await edge_tts.Communicate(chunk, voice).save(path)
                    if os.path.exists(path) and os.path.getsize(path) > 1000:
                        used["edge"] += 1
                        return
                except Exception as exc:
                    errors.append("edge:" + repr(exc)[:100])
                    await asyncio.sleep(2.0)
            try:
                if await asyncio.to_thread(_gtts, chunk, path):
                    used["gtts"] += 1
                    return
            except Exception as exc:
                errors.append("gtts:" + repr(exc)[:100])
            raise RuntimeError("تعذر توليد الصوت لجزء من النص | " + " | ".join(errors[-3:]))

    async def run_all():
        await asyncio.gather(*(one(c, p) for c, p in paths))

    asyncio.run(run_all())

    global LAST_VOICE
    LAST_VOICE = "edge-tts %d · gTTS %d" % (used["edge"], used["gtts"])

    if len(paths) == 1:
        import shutil
        if os.path.abspath(paths[0][1]) != os.path.abspath(cached):
            shutil.copyfile(paths[0][1], cached)
        return cached

    listing = os.path.join(work, "tts_parts.txt")
    with open(listing, "w", encoding="utf-8") as f:
        for _, pth in paths:
            f.write("file '%s'\n" % pth.replace("'", "'\\''"))
    r = _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing,
              "-c", "copy", cached])
    if not os.path.exists(cached) or os.path.getsize(cached) < 1000:
        raise RuntimeError("تعذر دمج مقاطع الصوت: " + (r.stderr or "")[-200:])
    return cached


def tts_pairs(pairs, outdir=None, concurrency=16):
    """One audio file per (text, voice) pair, generated in parallel, cached by text+voice."""
    import hashlib
    import edge_tts

    os.makedirs(CACHE_DIR, exist_ok=True)
    work = os.path.join(outdir or WORK)
    os.makedirs(work, exist_ok=True)
    sem = asyncio.Semaphore(max(1, concurrency))
    errors = []
    used = {"edge": 0, "gtts": 0}

    def _gtts(chunk, path):
        from gtts import gTTS
        gTTS(text=chunk, lang="ar", tld="com.eg").save(path)
        return os.path.exists(path) and os.path.getsize(path) > 1000

    async def one(text, voice):
        h = hashlib.sha1((voice + "|" + text).encode("utf-8")).hexdigest()[:16]
        path = os.path.join(CACHE_DIR, h + ".mp3")
        if os.path.exists(path) and os.path.getsize(path) > 1000:
            return path
        async with sem:
            for _ in range(3):
                try:
                    await edge_tts.Communicate(text, voice).save(path)
                    if os.path.exists(path) and os.path.getsize(path) > 1000:
                        used["edge"] += 1
                        return path
                except Exception as exc:
                    errors.append("edge:" + repr(exc)[:100])
                    await asyncio.sleep(2.0)
            try:
                if await asyncio.to_thread(_gtts, text, path):
                    used["gtts"] += 1
                    return path
            except Exception as exc:
                errors.append("gtts:" + repr(exc)[:100])
            raise RuntimeError("تعذر توليد الصوت لجزء من النص | " + " | ".join(errors[-3:]))

    async def run_all():
        return await asyncio.gather(*(one(t, v) for t, v in pairs))

    paths = list(asyncio.run(run_all()))
    global LAST_VOICE
    LAST_VOICE = "edge-tts %d · gTTS %d" % (used["edge"], used["gtts"])
    return paths


def _pcm16k(path):
    import numpy as np
    r = _run_bytes(["ffmpeg", "-v", "error", "-i", path, "-f", "f32le",
                    "-ac", "1", "-ar", "16000", "-"])
    return np.frombuffer(r.stdout, dtype=np.float32)


def estimate_f0(samples, sr, start, end):
    """Median fundamental frequency of one segment, by autocorrelation."""
    import numpy as np
    seg = samples[int(start * sr):int(end * sr)]
    if len(seg) < int(0.15 * sr):
        return 0.0
    win = int(0.04 * sr)
    hop = int(0.02 * sr)
    lo, hi = int(sr / 320), int(sr / 70)
    f0s = []
    for i in range(0, max(1, len(seg) - win), hop):
        frame = seg[i:i + win]
        if len(frame) < win:
            break
        frame = frame - frame.mean()
        if float((frame ** 2).mean()) < 5e-4:
            continue
        ac = np.correlate(frame, frame, mode="full")[win - 1:]
        if hi >= len(ac):
            continue
        k = int(np.argmax(ac[lo:hi])) + lo
        if k > 0 and ac[k] > 0.3 * ac[0]:
            f0s.append(sr / k)
    return float(np.median(f0s)) if f0s else 0.0


def speaker_of(f0):
    """Male vs female from median F0.

    The textbook ranges (male 85-165, female 165-255) overlap badly in real speech: a
    woman with a low voice sits around 150-160 Hz and would be read as male. 145 Hz is
    the split that held up on measured clips; anything outside 70-300 Hz is unclear and
    keeps the default voice.
    """
    if 70 <= f0 < 145:
        return "male"
    if 145 <= f0 <= 300:
        return "female"
    return None


def assemble_timeline(items, total, out_wav, sr=44100):
    """Place each generated clip at its own start time on a silent track of the video length."""
    import wave
    import numpy as np
    n = max(1, int((total or 1) * sr))
    buf = np.zeros(n, dtype=np.float32)
    for path, start in items:
        r = _run_bytes(["ffmpeg", "-v", "error", "-i", path, "-f", "f32le",
                        "-ac", "1", "-ar", str(sr), "-"])
        data = np.frombuffer(r.stdout, dtype=np.float32)
        if not len(data):
            continue
        off = int(max(0.0, start) * sr)
        if off >= n:
            continue
        end = min(n, off + len(data))
        buf[off:end] += data[:end - off]
    peak = float(np.max(np.abs(buf))) if n else 0.0
    if peak > 0.99:
        buf = buf * (0.99 / peak)
    pcm = (buf * 32767).astype("<i2")
    stereo = np.repeat(pcm.reshape(-1, 1), 2, axis=1)
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(stereo.tobytes())
    return out_wav


MSA_BLOCK = ["التحدث", "المبدعين", "صانعة", "أحلامك", "التي", "الذي", "هذه", "هذا", "سوف",
             "ليس", "ليست", "جداً", "جدا", "كذلك", "أيضاً", "أيضا", "من أجل", "يجب أن",
             "يمكنك", "يمكن أن", "الذين", "اللاتي", "بشكل", "إليك", "ما أقدرش",
             "لازم يكون", "أكتر راحة", "مهلا", "إن يكون", "أن يكون"]

EG_PROMPT = (
    "حوّل الجملة دي لعامية مصرية زي اللي بتتقال في الشارع. "
    "ممنوع: التحدث، المبدعين، صانعة، أحلامك، التي، الذي، هذه، سوف، ليس، جداً. "
    "استخدم: بتعمل محتوى، عايزة، اللي، دي، ده، هـ، مش، تقدر، أوي. "
    "رجّع الجملة بس من غير أي شرح."
)


def groq_key():
    k = os.environ.get("GROQ_API_KEY", "")
    if k:
        return k
    try:
        import streamlit as st
        return st.secrets.get("GROQ_API_KEY", "")
    except Exception:
        return ""


def _has_msa(text):
    import re as _re
    if _re.search(r"[\u064B-\u064D]", text or ""):
        return True
    return any(w.strip() in (text or "") for w in MSA_BLOCK if w.strip())


MSA_SCRUB = [("جداً", "أوي"), ("جدا", "أوي"), ("التي", "اللي"), ("الذي", "اللي"),
             ("الذين", "اللي"), ("هذه", "دي"), ("هذا", "ده"), ("ليس", "مش"),
             ("ليست", "مش"), ("سوف", "هـ"), ("أيضاً", "كمان"), ("أيضا", "كمان"),
             ("كذلك", "كمان"), ("يمكنك", "تقدر"), ("يمكن أن", "تقدر"), ("بشكل", "بطريقة"),
             ("ولديهم", "وعندهم"), ("لديهم", "عندهم"), ("مثل", "زي"), ("إليك", "خد"),
             ("صانعة", "بتعمل"), ("أحلامك", "اللي في دماغك"), ("التحدث", "الكلام"),
             ("المبدعين", "الناس اللي بتعمل محتوى"), ("مهلا", "استنى"),
             ("كاتب محتوى", "صانع محتوى"), ("خجول", "مكسوف"), ("الشي ده", "ده"),
             ("إن يكون", "يبقى"), ("أن يكون", "يبقى"), ("لازم يكون", "لازم يبقى"),
             ("أكتر راحة", "أريح"), ("اللاتي", "اللي"), ("من أجل", "عشان"),
             ("يجب أن", "لازم"), ("قام بـ", "عمل")]


def _msa_scrub(text):
    """Last line of defence: swap the worst MSA words, whole words only.

    Plain str.replace here turns «مكسوفة» into «مكهـة» (it contains «سوف»), so every
    replacement is bounded by non-Arabic-letter characters.
    """
    out = text or ""
    for a, b in MSA_SCRUB:
        out = re.sub(r"(?<![\u0621-\u064A])" + re.escape(a) + r"(?![\u0621-\u064A])", b, out)
    return out


def _groq_rewrite(text, key, timeout=20, model=None, prompt=None):
    import urllib.request
    body = json.dumps({
        "model": model or os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b"),
        "temperature": 0.3,
        "max_tokens": 400,
        "messages": [
            {"role": "system", "content": prompt or EG_PROMPT},
            {"role": "user", "content": text},
        ],
    }).encode()
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions", data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read().decode())
    return (out["choices"][0]["message"]["content"] or "").strip()


EG_FEWSHOT = (
    "أمثلة:\n"
    "«عليك التحدث مع الكاميرا» ← «عليك الكلام مع الكاميرا»\n"
    "«يجب أن تكون جداً واثق» ← «لازم تكون واثق أوي»\n"
    "«هذا الأمر ليس صعباً» ← «ده مش صعب»\n"
    "«يمكنك تصوير الفيديو مرة أخرى» ← «تقدر تصور الفيديو تاني»\n"
    "«صانعة المحتوى» ← «اللي بتعمل محتوى» · «أحلامك» ← «اللي في دماغك» · «إليك» ← «خد»\n"
    "مصطلحات بتفضل زي ما هي: محتوى، الكاميرا، جمهور، متابعين.\n"
    "بنفس طول الجملة الأصلية، من غير أي زيادة أو شرح. رجّع الجملة المصرية بس."
)


def _first_sentence(text):
    """Keep only the first sentence of a model reply: a cue has to stay one line long."""
    t = (text or "").strip().strip('"').strip("«»").strip()
    if not t:
        return t
    cut = len(t)
    for mark in ("؟", "?", "!", ".", "\n"):
        i = t.find(mark)
        if i != -1:
            cut = min(cut, i + 1)
    return t[:cut].strip()


def _bad_output(out, src):
    if not out or _has_msa(out):
        return True
    if len(out.strip()) < 0.6 * max(1, len((src or "").strip())):
        return True
    if len(out.strip()) > 1.5 * max(1, len((src or "").strip())):
        return True
    return False


def to_egyptian_llm(text, key=None, log=None):
    """Rewrite a sentence in Egyptian colloquial, two attempts, then reject what still fails."""
    key = key or groq_key()
    if not key or not (text or "").strip():
        return text, False
    first_model = os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b")
    tries = [
        (first_model, EG_PROMPT + "\n" + EG_FEWSHOT),
        ("allam-2-7b", EG_PROMPT + "\n" + EG_FEWSHOT),
    ]
    best = text
    for model, prompt in tries:
        try:
            out = _groq_rewrite(text, key, model=model, prompt=prompt)
        except Exception as exc:
            if log is not None:
                log.append(model + ":" + repr(exc)[:60])
            continue
        out = _first_sentence(out)
        if not _bad_output(out, text):
            return out, True
        best = out or best
    # both attempts failed the filter: keep the original line so the timing stays sane
    return text, False


def clone_tts(text, ref_audio, lang="ar", outdir=None, device="cpu"):
    """Chatterbox Multilingual V3 (MIT) — clones the speaker. Heavy: needs ~2GB+ RAM."""
    import torchaudio as ta
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS

    model = ChatterboxMultilingualTTS.from_pretrained(device=device, t3_model="v3")
    wav = model.generate(text, language_id=lang, audio_prompt_path=ref_audio)
    out = os.path.join(outdir or WORK, "tts.wav")
    ta.save(out, wav, model.sr)
    return out


def speaker_reference(audio, outdir, seconds=12):
    ref = os.path.join(outdir, "ref.wav")
    _run(["ffmpeg", "-y", "-v", "error", "-i", audio, "-t", str(seconds),
          "-ac", "1", "-ar", "24000", ref])
    return ref


def _spread_cues(text, total_seconds, max_chars=80):
    import captions as _c
    pieces = _c._wrap(text, max_chars) or [text]
    step = total_seconds / max(1, len(pieces))
    return [{"start": i * step, "end": min(total_seconds, (i + 1) * step), "text": p}
            for i, p in enumerate(pieces)]


def fit_and_mux(video, audio, out_path, cues=None, captions_mode="arabic_only", band=None,
                already_timed=False):
    vdur = duration(video)
    adur = duration(audio)
    tempo = 1.0 if already_timed else ((adur / vdur) if vdur and adur else 1.0)
    # Only stretch when the two are close. A clip with a few seconds of speech in a
    # long video would otherwise be slowed to a crawl; it is padded with silence instead.
    if not already_timed:
        tempo = max(0.85, min(1.6, tempo)) if 0.7 <= tempo <= 2.0 else 1.0
    filt = f"atempo={tempo:.4f}," if abs(tempo - 1) > 0.01 else ""
    fitted = os.path.join(os.path.dirname(out_path), "fit.wav")
    _run(["ffmpeg", "-y", "-v", "error", "-i", audio, "-filter:a",
          filt + "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "44100", "-ac", "2", fitted])
    if captions_mode != "none" and cues:
        import captions as _c
        _c.burn(video, fitted, out_path, cues, mode=captions_mode, band=band, total=vdur)
    else:
        _run(["ffmpeg", "-y", "-v", "error", "-i", video, "-i", fitted,
              "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
              "-af", "apad", "-c:a", "aac", "-b:a", "192k",
              "-movflags", "+faststart"]
              + (["-t", "%.3f" % vdur] if vdur else []) + [out_path])
    return out_path, tempo


def loudness(path):
    r = _run(["ffmpeg", "-i", path, "-af", "volumedetect", "-f", "null", "-"])
    stats = {}
    for line in r.stderr.splitlines():
        m = re.search(r"(mean|max)_volume:\s*(-?[\d.]+) dB", line)
        if m:
            stats[m.group(1)] = float(m.group(2))
    return stats


def dub(src, outdir=None, model_size="base", target_lang="ar", arabic_text=None,
        voice="ar-EG-ShakirNeural", tts_mode="edge", captions_mode="arabic_only", progress=None,
        speakers="auto", male_voice="ar-EG-ShakirNeural", female_voice="ar-EG-SalmaNeural",
        src_lang_hint=None):
    """Full pipeline. tts_mode: 'edge' (fast, free) or 'clone' (Chatterbox, needs RAM/GPU)."""
    outdir = outdir or tempfile.mkdtemp(prefix="dub_", dir=WORK)
    say = progress or (lambda *a, **k: None)
    import time as _t
    _t0 = _t.time()
    timings = {}

    def mark(name):
        timings[name] = round(_t.time() - _t0, 1)

    try:
        import shutil as _sh
        now = _t.time()
        for d in os.listdir(WORK):
            p = os.path.join(WORK, d)
            if d.startswith("dub_") and os.path.isdir(p) and now - os.path.getmtime(p) > 1800:
                _sh.rmtree(p, ignore_errors=True)
    except Exception:
        pass

    say("تنزيل الفيديو…")
    try:
        video = fetch_video(src, outdir)
        video = _shrink(video, outdir)
    except RuntimeError as exc:
        raise RuntimeError("التنزيل: " + str(exc))
    mark("download")
    say("فك الصوت…")
    try:
        audio = extract_audio(video, outdir)
    except Exception as exc:
        raise RuntimeError("التفريغ: تعذر استخراج الصوت من الفيديو | " + repr(exc)[:120])
    mark("audio")

    segments, en = [], ""
    if arabic_text:
        ar = egyptian.to_egyptian(arabic_text)
    else:
        say("تفريغ الكلام…")
        vdur = duration(video)
        use_model = model_size
        if model_size == "auto":
            # small is the smallest model that stops mishearing whole sentences; a
            # long video still gets base so the 3 GB container survives.
            use_model = "small" if vdur and vdur <= 180 else "base"
        try:
            en, lang, segments = transcribe(audio, use_model, language=src_lang_hint)
        except Exception as exc:
            raise RuntimeError("التفريغ: " + str(exc)[:200])
        if groq_key():
            segments, _fixed = fix_transcript(segments)
            en = " ".join(sg["text"] for sg in segments)
        mark("asr")
        say("ترجمة…")
        src_lang = lang if lang in ("en",) else "en"
        ar_parts = []
        _llm_errors, _rewritten, _rejected = [], 0, 0
        _all = translate_all(segments) if groq_key() else None
        if _all:
            for i, sg in enumerate(segments):
                ar_parts.append(_all[i])
            _rewritten = sum(1 for x in ar_parts if x)
            _rejected = sum(1 for x in ar_parts if not x)
            if segments and _rejected / len(segments) > 0.3:
                raise RuntimeError("الفيديو ده صعب تفريغه — جرّب ترفعه بصوت أوضح أو اكتب النص العربي في الخانة")
        else:
         for seg in segments:
            try:
                ar_seg = egyptian.to_egyptian(
                    translate(seg["text"], src=src_lang, tgt=target_lang))
            except Exception:
                raise
            if groq_key():
                new, ok = to_egyptian_llm(ar_seg, log=_llm_errors)
                if not ok:
                    _rejected += 1
                if new != ar_seg:
                    ar_seg = new
                    _rewritten += 1
                ar_seg = _msa_scrub(ar_seg)
            else:
                ar_seg = _msa_scrub(ar_seg)
            ar_parts.append(ar_seg)
        ar = " ".join(ar_parts)
        mark("translate")
        segments = [{"start": sg["start"], "end": sg["end"], "text": ar_parts[i]}
                    for i, sg in enumerate(segments)]

    if not (ar or "").strip():
        raise RuntimeError("الفيديو ده مافيهوش كلام مفهوم — لازم فيديو فيه حد بيتكلم")

    say("توليد الصوت العربي…")
    counts = {"male": 0, "female": 0, "unknown": 0}
    timed = None
    if tts_mode == "clone":
        ref = speaker_reference(audio, outdir)
        tts = clone_tts(ar, ref, lang=target_lang, outdir=outdir)
    elif speakers == "auto" and segments:
        # Give each line the voice that matches its own pitch, then lay the lines back
        # on the original timeline so the dub still starts where the speech starts.
        try:
            pcm = _pcm16k(audio)
            pairs, starts = [], []
            for sg in segments:
                who = speaker_of(estimate_f0(pcm, 16000, sg["start"], sg["end"]))
                pairs.append((sg["text"], male_voice if who == "male"
                              else female_voice if who == "female" else voice))
                starts.append(sg["start"])
                counts[who or "unknown"] += 1
            parts = tts_pairs(pairs, outdir=outdir)
            timed = assemble_timeline(list(zip(parts, starts)), duration(video),
                                      os.path.join(outdir, "timeline.wav"))
            tts = timed
        except Exception as exc:
            raise RuntimeError("الصوت: " + str(exc)[:300])
    else:
        try:
            tts = tts_edge(ar, voice=voice, outdir=outdir)
        except Exception as exc:
            raise RuntimeError("الصوت: " + str(exc)[:300])

    mark("tts")
    say("تركيب الصوت على الفيديو…")
    out = os.path.join(outdir, "dubbed.mp4")
    if arabic_text and not segments:
        vdur = duration(video) or 1.0
        cues = _spread_cues(arabic_text, vdur)
    else:
        # A portrait clip is narrow: 64px Amiri fits about fifteen characters a line,
        # so the cue budget comes from the real width instead of a fixed 38.
        _w, _h = captions.probe_size(video)
        _fs = max(10, round((_h or 720) * 0.089))
        _budget = max(10, int(((_w or 720) - 16) / (_fs * 0.40)))
        cues = captions.build_cues(segments, max_chars=_budget, max_lines=2) if segments else []
    srt_path = os.path.join(outdir, "arabic.srt")
    if cues:
        captions.write_srt(cues, srt_path)
    band = captions.detect_caption_band(video) if captions_mode != "none" else None
    try:
        out, tempo = fit_and_mux(video, tts, out, cues=cues, captions_mode=captions_mode,
                                 band=band, already_timed=bool(timed))
    except Exception as exc:
        raise RuntimeError("الدمج: " + repr(exc)[:200])

    mark("mux")

    # A 15-minute video leaves ~500 MB of intermediates behind (HLS segments, the
    # source file, two wav tracks). The free container died once right after such a
    # run, so everything except the deliverables is removed as soon as the mux ends.
    keep = {os.path.basename(out), os.path.basename(srt_path)}
    for name in os.listdir(outdir):
        pth = os.path.join(outdir, name)
        if os.path.basename(pth) in keep:
            continue
        try:
            if os.path.isdir(pth):
                import shutil as _sh
                _sh.rmtree(pth, ignore_errors=True)
            else:
                os.remove(pth)
        except Exception:
            pass

    _trim_cache()
    return {
        "video": out,
        "timings": timings,
        "total": round(_t.time() - _t0, 1),
        "translate_fallbacks": list(LAST_TRANSLATE_FALLBACKS),
        "voice_engine": LAST_VOICE,
        "llm_rewritten": _rewritten if not arabic_text else 0,
        "llm_rejected": _rejected if not arabic_text else 0,
        "speakers": counts,
        "srt": srt_path if os.path.exists(srt_path) else None,
        "captions": len(cues),
        "caption_max_chars": max((len(c["text"]) for c in cues), default=0),
        "transcript_en": en,
        "text_ar": ar,
        "tempo": round(tempo, 3),
        "duration": round(duration(out), 2),
        "loudness": loudness(out),
    }
