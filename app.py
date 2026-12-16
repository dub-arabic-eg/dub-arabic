import os
import shutil
import tempfile
import traceback

import streamlit as st

import importlib
import pipeline

# Streamlit Cloud keeps imported modules in memory between reruns; reload ours so a
# pushed change to the pipeline takes effect without rebooting the whole app.
for _m in ("egyptian", "captions", "pipeline"):
    try:
        importlib.reload(__import__(_m))
    except Exception:
        pass

def _health():
    """Container memory and free disk, so a crash can be traced to a number.

    /proc/meminfo reports the host on Streamlit Cloud, so the container's own limit
    comes from the cgroup files instead.
    """
    try:
        def _read(p, default=0):
            try:
                with open(p) as f:
                    v = f.read().strip()
                return default if v == "max" else int(v)
            except Exception:
                return default
        cur = _read("/sys/fs/cgroup/memory.current")
        mx = _read("/sys/fs/cgroup/memory.max") or _read("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        du = shutil.disk_usage("/")
        return "ذاكرة الحاوية %d/%d ميجا · مساحة حرة %.0f ميجا" % (cur // 2**20, mx // 2**20, du.free / 2**20)
    except Exception as exc:
        return "مفيش قياس: " + repr(exc)[:60]


st.set_page_config(page_title="دوبلاج فيديو لعربي", page_icon="🎬", layout="centered")

st.title("دوبلاج فيديو لعربي مصري")
st.caption("إصدار 4 · بديل صوت gTTS")
st.caption("الصق لينك فيديو أو ارفع ملف — يرجعلك نفس الفيديو بصوت عربي.")
st.caption(_health())

with st.form("dub_form"):
    upload = st.file_uploader("ارفع الفيديو (الأسهل — بيشتغل دايمًا)",
                              type=["mp4", "mov", "mkv", "webm", "m4v"])
    url = st.text_input("أو الصق لينك (بعض المواقع بتحجب التحميل من السيرفر — لو حصل، ارفع الملف)",
                        placeholder="https://...")
    model_size = st.selectbox("حجم موديل التفريغ", ["auto", "tiny", "base", "small"], index=0,
                              help="أكبر = أدق وأبطأ. على السيرفر المجاني استخدم base.")
    speakers_choice = st.radio(
        "الصوت", ["تلقائي حسب المتحدث", "صوت واحد"],
        index=0, horizontal=True,
        help="تلقائي: كل مقطع بياخد صوت راجل أو ست حسب طبقة صوته في الفيديو الأصلي.",
    )
    voice = st.selectbox("الصوت العربي", ["ar-EG-ShakirNeural (راجل مصري)", "ar-EG-SalmaNeural (ست مصرية)"], index=0,
                         help="الصوت الافتراضي لما الطبقة مش واضحة، ولصوت واحد.")
    captions_choice = st.selectbox(
        "كابشن عربي",
        ["عربي فقط (فوق الفيديو ويغطي الأصلي)", "مفيش", "تحت الفيديو"],
        index=0,
    )
    arabic_text = st.text_area("نص عربي جاهز (اختياري — لو كتبته مش هيترجم)", height=80)
    go = st.form_submit_button("ابدأ الدبلجة", type="primary")

if go:
    src = None
    tmpdir = tempfile.mkdtemp(prefix="dub_")
    if upload is not None:
        src = os.path.join(tmpdir, upload.name)
        with open(src, "wb") as f:
            f.write(upload.getbuffer())
    elif url.strip():
        src = url.strip()

    if not src:
        st.error("لازم لينك أو ملف.")
    else:
        bar = st.progress(0, text="بدأنا…")
        try:
            res = pipeline.dub(
                src,
                outdir=tmpdir,
                model_size=model_size,
                arabic_text=arabic_text.strip() or None,
                voice=voice.split(" ")[0],
                speakers="auto" if speakers_choice == "تلقائي حسب المتحدث" else "single",
                captions_mode={"عربي فقط (فوق الفيديو ويغطي الأصلي)": "arabic_only",
                               "مفيش": "none",
                               "تحت الفيديو": "below"}[captions_choice],
                progress=lambda m, *a, **k: bar.progress(0, text=m),
            )
            bar.progress(100, text="خلص")
            # no embedded player: its English "unmute" button gets machine-translated
            # into nonsense by the browser. A preview frame + a download button instead.
            try:
                prev = res["video"].replace(".mp4", "_preview.jpg")
                pipeline._run(["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", res["video"],
                               "-frames:v", "1", "-vf", "scale=480:-2", prev])
                if os.path.exists(prev):
                    st.image(prev, use_container_width=True)
            except Exception:
                pass
            st.success(
                f"المدة {res['duration']} ثانية · تسريع الصوت {res['tempo']}× · "
                f"متوسط الصوت {res['loudness'].get('mean','?')} dB · أقصى صوت {res['loudness'].get('max','?')} dB"
            )
            with open(res["video"], "rb") as f:
                _data = f.read()
            st.download_button(
                f"نزّل الفيديو المتدبلج ({round(len(_data)/1048576, 1)} ميجا · {res['duration']} ثانية)",
                _data, file_name="dubbed.mp4", mime="video/mp4", type="primary")
            if res.get("srt"):
                with open(res["srt"], "rb") as f:
                    st.download_button("نزّل الكابشن العربي (.srt)", f.read(),
                                       file_name="arabic.srt", mime="application/x-subrip")
            if res.get("timings"):
                t = res["timings"]
                st.caption(" · ".join(f"{k}: {v}ث" for k, v in t.items()) + f" · الإجمالي: {res.get('total')}ث")
            if res.get("captions"):
                st.caption(f"كابشنات: {res['captions']} · أطول سطر: {res['caption_max_chars']} حرف")
            if res.get("translate_fallbacks"):
                st.warning(f"أجزاء لم تترجم واتقرت بلغتها الأصلية: {len(res['translate_fallbacks'])} جزء. جرّب تاني.")
            with st.expander("النص العربي المستخدم"):
                st.write(res["text_ar"])
            with st.expander("النص الإنجليزي المتفَرَّغ"):
                st.write(res.get("transcript_en", ""))
        except Exception as exc:
            msg = str(exc)
            print("dub error:", repr(exc), flush=True)
            if "مافيهوش كلام" in msg:
                st.warning("الفيديو ده مافيهوش كلام مفهوم (مزيكا أو صوت بس). جرّب فيديو فيه حد بيتكلم.")
                st.code(msg[:400])
            elif msg.startswith("التنزيل:"):
                st.warning("مقدرتش أنزّل الفيديو من اللينك ده. جرّب لينك تاني أو ارفع الملف من جهازك.")
                st.code(msg[:400])
            elif msg.startswith("التفريغ:"):
                st.warning("نزّل الفيديو بس مقدرتش أطلع منه الكلام. جرّب فيديو تاني.")
                st.code(msg[:400])
            elif msg.startswith("الصوت:"):
                st.warning("الصوت وقع من خدمة التوليد. دوس «ابدأ الدبلجة» تاني.")
                st.code(msg[:400])
            elif msg.startswith("الدمج:"):
                st.warning("الصوت العربي اتولد بس الدمج على الفيديو وقع. دوس «ابدأ الدبلجة» تاني.")
                st.code(msg[:400])
            elif "الترجمة فشلت" in msg:
                st.warning("الترجمة وقعت دلوقتي. دوس «ابدأ الدبلجة» تاني — لو كررت، جرّب فيديو أقصر.")
                st.code(msg[:400])
                st.warning(
                    "حصلت مشكلة وإحنا بنعمل الفيديو. دوس «ابدأ الدبلجة» تاني — "
                    "لو كررت، جرّب فيديو تاني أو ارفع الملف من جهازك."
                )
