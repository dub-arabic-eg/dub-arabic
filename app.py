import os
import tempfile
import traceback

import streamlit as st

import pipeline

st.set_page_config(page_title="دوبلاج فيديو لعربي", page_icon="🎬", layout="centered")

st.title("دوبلاج فيديو لعربي مصري")
st.caption("الصق لينك فيديو أو ارفع ملف — يرجعلك نفس الفيديو بصوت عربي.")

with st.form("dub_form"):
    url = st.text_input("لينك الفيديو", placeholder="https://www.youtube.com/watch?v=...")
    upload = st.file_uploader("أو ارفع فيديو", type=["mp4", "mov", "mkv", "webm", "m4v"])
    model_size = st.selectbox("حجم موديل التفريغ", ["tiny", "base", "small"], index=1,
                              help="أكبر = أدق وأبطأ. على السيرفر المجاني استخدم base.")
    voice = st.selectbox("الصوت العربي", ["ar-EG-ShakirNeural (راجل مصري)", "ar-EG-SalmaNeural (ست مصرية)"], index=0)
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
                captions_mode={"عربي فقط (فوق الفيديو ويغطي الأصلي)": "arabic_only",
                               "مفيش": "none",
                               "تحت الفيديو": "below"}[captions_choice],
                progress=lambda m, *a, **k: bar.progress(0, text=m),
            )
            bar.progress(100, text="خلص")
            st.video(res["video"])
            st.success(
                f"المدة {res['duration']} ثانية · تسريع الصوت {res['tempo']}× · "
                f"متوسط الصوت {res['loudness'].get('mean','?')} dB · أقصى صوت {res['loudness'].get('max','?')} dB"
            )
            with open(res["video"], "rb") as f:
                st.download_button("نزّل الفيديو", f.read(), file_name="dubbed.mp4", mime="video/mp4")
            if res.get("srt"):
                with open(res["srt"], "rb") as f:
                    st.download_button("نزّل الكابشن العربي (.srt)", f.read(),
                                       file_name="arabic.srt", mime="application/x-subrip")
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
            if "مافيهوش كلام" in msg:
                st.warning("الفيديو ده مافيهوش كلام مفهوم (مزيكا أو صوت بس). جرّب فيديو فيه حد بيتكلم.")
            elif "403" in msg or "تعذر تنزيل" in msg or "Forbidden" in msg:
                st.warning(
                    "يوتيوب/فيسبوك/انستجرام بيمنعوا التنزيل من السيرفر المجاني (HTTP 403).\n\n"
                    "الحل: نزّل الفيديو على تليفونك أو الكمبيوتر الأول، وبعدين ارفعه من خانة "
                    "«أو ارفع فيديو» فوق.\n\n"
                    "طريقة التنزيل من يوتيوب: افتح الفيديو في تطبيق يوتيوب → زرار Share → "
                    "Download (لو متاح)، أو من المتصفح استخدم أي موقع تنزيل يوتيوب، "
                    "وبعدين ارفع الملف هنا."
                )
            st.error("حصل خطأ:")
            st.code(traceback.format_exc()[-1500:])
