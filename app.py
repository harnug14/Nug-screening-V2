import re
import statistics
import time
from datetime import datetime
from io import BytesIO

import requests
import streamlit as st
from googleapiclient.discovery import build
from google import genai
from google.genai import types
from PIL import Image

# =========================================================
# KONFIGURASI HALAMAN
# =========================================================
st.set_page_config(page_title="YouTube Channel Analyzer", page_icon="📊", layout="wide")

GEMINI_MODEL = "gemini-2.5-flash"
# Kalau suatu saat model ini error "not found" / deprecated, cek daftar model
# gratis yang masih aktif di https://ai.google.dev/gemini-api/docs/models
# lalu ganti nilai GEMINI_MODEL di atas.


# =========================================================
# HELPER: baca secrets dengan aman (gak crash kalau belum ada secrets.toml)
# =========================================================
def get_secret(key, default=""):
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


# =========================================================
# HELPER: parsing link/handle channel YouTube
# =========================================================
def extract_channel_identifier(text):
    text = text.strip()
    patterns = [
        (r"youtube\.com/channel/([a-zA-Z0-9_-]+)", "id"),
        (r"youtube\.com/@([a-zA-Z0-9_.\-]+)", "handle"),
        (r"youtube\.com/c/([a-zA-Z0-9_-]+)", "custom"),
        (r"youtube\.com/user/([a-zA-Z0-9_-]+)", "username"),
    ]
    for pattern, id_type in patterns:
        match = re.search(pattern, text)
        if match:
            return id_type, match.group(1)
    if text.startswith("@"):
        return "handle", text[1:]
    return "search", text


def resolve_channel_id(youtube, id_type, value):
    """Ubah identifier (handle/username/nama) jadi channel ID asli."""
    try:
        if id_type == "id":
            return value

        if id_type == "handle":
            resp = youtube.channels().list(part="id", forHandle=value).execute()
            items = resp.get("items", [])
            if items:
                return items[0]["id"]

        if id_type == "username":
            resp = youtube.channels().list(part="id", forUsername=value).execute()
            items = resp.get("items", [])
            if items:
                return items[0]["id"]

        # Fallback terakhir: search.list (dipakai untuk custom URL /c/,
        # atau kalau handle/username di atas gak ketemu). Ini satu-satunya
        # panggilan yang "mahal" kuota (100 unit), makanya cuma jadi fallback.
        resp = (
            youtube.search()
            .list(part="id", q=value, type="channel", maxResults=1)
            .execute()
        )
        items = resp.get("items", [])
        if items:
            return items[0]["id"]["channelId"]

    except Exception as e:
        st.error(f"Gagal mencari channel: {e}")
        return None
    return None


# =========================================================
# HELPER: parsing durasi ISO 8601 (contoh: "PT10M30S" -> detik)
# =========================================================
def parse_duration(duration_str):
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration_str or "")
    if not match:
        return 0
    h, m, s = match.groups()
    h = int(h) if h else 0
    m = int(m) if m else 0
    s = int(s) if s else 0
    return h * 3600 + m * 60 + s


# =========================================================
# HELPER: ambil data channel + video terbaru
# =========================================================
def get_channel_data(youtube, channel_id, max_videos=10):
    channel_resp = (
        youtube.channels()
        .list(part="snippet,statistics,contentDetails", id=channel_id)
        .execute()
    )
    items = channel_resp.get("items", [])
    if not items:
        return None
    channel = items[0]
    uploads_playlist_id = channel["contentDetails"]["relatedPlaylists"]["uploads"]

    playlist_resp = (
        youtube.playlistItems()
        .list(part="contentDetails", playlistId=uploads_playlist_id, maxResults=max_videos)
        .execute()
    )
    video_ids = [
        item["contentDetails"]["videoId"] for item in playlist_resp.get("items", [])
    ]
    if not video_ids:
        return {"channel": channel, "videos": []}

    videos_resp = (
        youtube.videos()
        .list(part="snippet,statistics,contentDetails", id=",".join(video_ids))
        .execute()
    )

    videos = []
    for item in videos_resp.get("items", []):
        try:
            thumbs = item["snippet"]["thumbnails"]
            thumb_url = (thumbs.get("high") or thumbs.get("default"))["url"]
            videos.append(
                {
                    "id": item["id"],
                    "title": item["snippet"]["title"],
                    "description": item["snippet"].get("description", ""),
                    "published_at": item["snippet"]["publishedAt"],
                    "thumbnail_url": thumb_url,
                    "duration_seconds": parse_duration(
                        item["contentDetails"].get("duration")
                    ),
                    "view_count": int(item["statistics"].get("viewCount", 0)),
                }
            )
        except Exception:
            continue  # skip video yang datanya aneh/gak lengkap

    return {"channel": channel, "videos": videos}


# =========================================================
# HELPER: ambil transkrip video lewat Supadata API (best-effort, boleh
# gagal per video). Dipakai gantiin youtube-transcript-api karena
# youtube-transcript-api diblokir YouTube kalau jalan dari IP cloud
# hosting (termasuk Streamlit Community Cloud).
# =========================================================
def get_transcript_text(video_id, supadata_api_key, max_chars=2000):
    if not supadata_api_key:
        return None
    try:
        resp = requests.get(
            "https://api.supadata.ai/v1/transcript",
            params={
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "text": "true",
            },
            headers={"x-api-key": supadata_api_key},
            timeout=20,
        )
        if resp.status_code != 200:
            return None
        content = resp.json().get("content")
        if isinstance(content, str) and content.strip():
            return content[:max_chars]
        return None
    except Exception:
        return None


# =========================================================
# HELPER: statistik gaya produksi (proxy untuk "editing style")
# =========================================================
def compute_production_stats(videos):
    if not videos:
        return {}
    durations = [v["duration_seconds"] for v in videos if v["duration_seconds"]]
    dates = sorted(
        (datetime.fromisoformat(v["published_at"].replace("Z", "+00:00")) for v in videos),
        reverse=True,
    )
    gaps = [(dates[i] - dates[i + 1]).days for i in range(len(dates) - 1)]
    title_lengths = [len(v["title"]) for v in videos]

    return {
        "avg_duration_min": round(statistics.mean(durations) / 60, 1) if durations else 0,
        "min_duration_min": round(min(durations) / 60, 1) if durations else 0,
        "max_duration_min": round(max(durations) / 60, 1) if durations else 0,
        "avg_gap_days": round(statistics.mean(gaps), 1) if gaps else None,
        "avg_title_length": int(round(statistics.mean(title_lengths), 0)) if title_lengths else 0,
    }


# =========================================================
# GEMINI: analisis niche + script
# =========================================================
def analyze_text_with_gemini(client, channel_name, videos):
    blocks = []
    for v in videos:
        block = f"Judul: {v['title']}\nDeskripsi: {v['description'][:300]}"
        if v.get("transcript"):
            block += f"\nCuplikan transkrip: {v['transcript'][:1500]}"
        blocks.append(block)
    combined = "\n---\n".join(blocks)

    prompt = f"""Kamu adalah analis konten YouTube profesional. Berikut data dari beberapa video terbaru channel "{channel_name}":

{combined}

Buat analisis dalam Bahasa Indonesia dengan format markdown persis seperti ini:

## 🎯 Niche & Target Audiens
## ✍️ Gaya Bahasa & Struktur Script
## 💪 Kekuatan Konten
## 💡 Rekomendasi
"""
    response = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
    return response.text


# =========================================================
# GEMINI: analisis visual thumbnail
# =========================================================
def analyze_visuals_with_gemini(client, thumbnail_urls):
    images = []
    for url in thumbnail_urls[:8]:
        try:
            resp = requests.get(url, timeout=10)
            images.append(Image.open(BytesIO(resp.content)))
        except Exception:
            continue

    if not images:
        return "⚠️ Gagal mengambil gambar thumbnail untuk dianalisis."

    prompt = """Ini adalah kumpulan thumbnail dari video-video terbaru satu channel YouTube.
Analisis gaya visualnya dalam Bahasa Indonesia dengan format markdown persis seperti ini:

## 🖼️ Gaya Visual Thumbnail
## 🎨 Kesan Keseluruhan
"""
    contents = [prompt] + images
    response = client.models.generate_content(model=GEMINI_MODEL, contents=contents)
    return response.text


# =========================================================
# GEMINI: analisis TEKNIK EDITING (Gemini nonton videonya langsung
# lewat link YouTube -- bukan proxy metadata). Sample dibatasi kecil
# karena ini paling berat/lama dibanding pemanggilan lain, tapi gaya
# editing biasanya konsisten di satu channel jadi sample kecil cukup.
# =========================================================
EDITING_SAMPLE_SIZE = 3

EDITING_PROMPT = """Kamu editor video profesional. Tonton video ini dan jelaskan dalam Bahasa Indonesia:

1. Teknik editing spesifik yang dipakai (sebutkan nama tekniknya, misalnya jump cut, match cut, zoom punch, freeze frame, split screen, dll) beserta contoh momen di video ini yang memakainya
2. Ritme/pacing perpindahan antar shot (cepat/lambat, konsisten/bervariasi)
3. Gaya transisi antar adegan
4. Gaya teks/grafis on-screen kalau ada: font, animasi, posisi
5. Teknik di 3-5 detik pembuka buat menarik perhatian

Jawab singkat dan padat (maksimal 150 kata), pakai istilah teknik editing yang tepat."""


def analyze_editing_with_gemini(client, videos):
    sample = videos[:EDITING_SAMPLE_SIZE]
    per_video_notes = []

    for i, v in enumerate(sample):
        try:
            video_part = types.Part.from_uri(
                file_uri=f"https://www.youtube.com/watch?v={v['id']}",
                mime_type="video/*",
            )
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[EDITING_PROMPT, video_part],
            )
            per_video_notes.append(f"### {v['title']}\n{response.text}")
        except Exception:
            continue  # skip video yang gagal dianalisis, lanjut ke video berikutnya
        if i < len(sample) - 1:
            time.sleep(2)  # video call lebih berat, jaga rate limit lebih longgar

    if not per_video_notes:
        return None  # semua sample gagal -- ditangani di pemanggil

    synthesis_prompt = f"""Berikut hasil analisis editing dari {len(per_video_notes)} video sebuah channel YouTube:

{chr(10).join(per_video_notes)}

Rangkum jadi satu analisis gaya editing KHAS channel ini dalam Bahasa Indonesia,
format markdown persis seperti ini:

## 🎞️ Teknik Editing yang Konsisten Dipakai
## ⚡ Ritme & Pacing
## 💬 Gaya Teks/Grafis
"""
    final = client.models.generate_content(model=GEMINI_MODEL, contents=synthesis_prompt)
    return final.text


# =========================================================
# UI STREAMLIT
# =========================================================
st.title("📊 YouTube Channel Analyzer")
st.caption("Tempel link channel YouTube → dapat analisis niche, script, visual, dan gaya produksi.")

with st.sidebar:
    st.header("🔑 API Keys")
    youtube_api_key = st.text_input(
        "YouTube Data API Key",
        value=get_secret("YOUTUBE_API_KEY"),
        type="password",
    )
    gemini_api_key = st.text_input(
        "Gemini API Key",
        value=get_secret("GEMINI_API_KEY"),
        type="password",
    )
    supadata_api_key = st.text_input(
        "Supadata API Key (opsional)",
        value=get_secret("SUPADATA_API_KEY"),
        type="password",
        help="Buat analisis script berdasarkan transkrip asli, bukan cuma judul & deskripsi. "
        "Kosongkan kalau belum punya — aplikasi tetap jalan tanpa ini.",
    )
    max_videos = st.slider("Jumlah video yang dianalisis", 5, 15, 10)
    st.caption("Panduan cara dapat API key ini ada di README.md repo.")

channel_input = st.text_input(
    "Link atau handle channel YouTube",
    placeholder="https://www.youtube.com/@namachannel",
)

if st.button("🔍 Analisis Sekarang", type="primary"):
    if not youtube_api_key or not gemini_api_key:
        st.error("Isi dulu YouTube API Key dan Gemini API Key di sidebar sebelah kiri.")
    elif not channel_input:
        st.error("Masukkan link channel YouTube dulu.")
    else:
        try:
            with st.spinner("Menghubungkan ke YouTube..."):
                youtube = build("youtube", "v3", developerKey=youtube_api_key)
                id_type, value = extract_channel_identifier(channel_input)
                channel_id = resolve_channel_id(youtube, id_type, value)

            if not channel_id:
                st.error("Channel tidak ditemukan. Coba cek lagi link-nya.")
            else:
                with st.spinner("Mengambil data video..."):
                    data = get_channel_data(youtube, channel_id, max_videos=max_videos)

                if not data or not data["videos"]:
                    st.error("Tidak ada video yang bisa diambil dari channel ini.")
                else:
                    channel = data["channel"]
                    videos = data["videos"]

                    st.success(f"✅ Channel ditemukan: **{channel['snippet']['title']}**")

                    c1, c2, c3 = st.columns(3)
                    c1.metric("Subscriber", f"{int(channel['statistics'].get('subscriberCount', 0)):,}")
                    c2.metric("Total Video", f"{int(channel['statistics'].get('videoCount', 0)):,}")
                    c3.metric("Total Views", f"{int(channel['statistics'].get('viewCount', 0)):,}")

                    if supadata_api_key:
                        with st.spinner(f"Mengambil transkrip dari {len(videos)} video..."):
                            for i, v in enumerate(videos):
                                v["transcript"] = get_transcript_text(v["id"], supadata_api_key)
                                if i < len(videos) - 1:
                                    time.sleep(1.1)  # jaga rate limit Supadata (1 request/detik)
                        found = sum(1 for v in videos if v.get("transcript"))
                        st.info(f"📝 Transkrip asli berhasil diambil dari {found} dari {len(videos)} video.")
                    else:
                        for v in videos:
                            v["transcript"] = None
                        st.info(
                            "📝 Supadata API Key belum diisi — analisis script memakai judul & "
                            "deskripsi saja (tetap jalan, cuma kurang detail dari isi omongan videonya)."
                        )

                    production_stats = compute_production_stats(videos)
                    client = genai.Client(api_key=gemini_api_key)

                    with st.spinner("AI sedang menganalisis niche & script..."):
                        text_analysis = analyze_text_with_gemini(
                            client, channel["snippet"]["title"], videos
                        )

                    with st.spinner("AI sedang menganalisis visual thumbnail..."):
                        visual_analysis = analyze_visuals_with_gemini(
                            client, [v["thumbnail_url"] for v in videos]
                        )

                    with st.spinner(
                        f"AI sedang nonton {min(EDITING_SAMPLE_SIZE, len(videos))} video buat "
                        "analisis teknik editing (agak lama, ±1-2 menit)..."
                    ):
                        editing_analysis = analyze_editing_with_gemini(client, videos)

                    st.markdown("---")
                    st.markdown(text_analysis)
                    st.markdown("---")
                    st.markdown(visual_analysis)

                    st.markdown("---")
                    if editing_analysis:
                        st.markdown(editing_analysis)
                    else:
                        st.warning(
                            "⚠️ Gagal menganalisis teknik editing dari video (coba lagi sebentar lagi, "
                            "kadang gagal sementara kalau videonya lagi diproses)."
                        )

                    st.markdown("---")
                    st.markdown("## 📐 Statistik Produksi (dari metadata)")
                    p1, p2, p3 = st.columns(3)
                    p1.metric("Rata-rata Durasi", f"{production_stats.get('avg_duration_min', 0)} menit")
                    gap = production_stats.get("avg_gap_days")
                    p2.metric("Rata-rata Jarak Upload", f"{gap} hari" if gap is not None else "N/A")
                    p3.metric("Rata-rata Panjang Judul", f"{production_stats.get('avg_title_length', 0)} karakter")
                    st.caption(
                        "Angka pelengkap dari metadata (bukan dari nonton video) — durasi & "
                        "frekuensi upload rata-rata, di luar analisis teknik editing di atas."
                    )

                    with st.expander("📋 Lihat daftar video yang dianalisis"):
                        for v in videos:
                            st.write(f"**{v['title']}** — {v['view_count']:,} views")

        except Exception as e:
            st.error(f"Terjadi error: {e}")
            st.caption(
                "Coba cek lagi API key kamu di sidebar. Kalau masih error, "
                "copy pesan error ini dan kirim ke Claude buat dibantu debug."
            )
