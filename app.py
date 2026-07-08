import re
import statistics
from datetime import datetime
from io import BytesIO

import requests
import streamlit as st
from googleapiclient.discovery import build
from youtube_transcript_api import YouTubeTranscriptApi
from google import genai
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
# HELPER: ambil transkrip video (best-effort, boleh gagal per video)
# =========================================================
def get_transcript_text(video_id, max_chars=2000):
    try:
        ytt_api = YouTubeTranscriptApi()
        fetched = ytt_api.fetch(video_id)
        text = " ".join(snippet.text for snippet in fetched)
        return text[:max_chars]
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
    max_videos = st.slider("Jumlah video yang dianalisis", 5, 15, 10)
    st.caption("Panduan cara dapat kedua API key ini ada di README.md repo.")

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

                    with st.spinner(f"Mengambil transkrip dari {len(videos)} video..."):
                        for v in videos:
                            v["transcript"] = get_transcript_text(v["id"])
                    found = sum(1 for v in videos if v.get("transcript"))
                    st.info(f"📝 Transkrip berhasil diambil dari {found} dari {len(videos)} video.")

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

                    st.markdown("---")
                    st.markdown(text_analysis)
                    st.markdown("---")
                    st.markdown(visual_analysis)

                    st.markdown("---")
                    st.markdown("## 🎬 Gaya Produksi (Proxy Editing)")
                    p1, p2, p3 = st.columns(3)
                    p1.metric("Rata-rata Durasi", f"{production_stats.get('avg_duration_min', 0)} menit")
                    gap = production_stats.get("avg_gap_days")
                    p2.metric("Rata-rata Jarak Upload", f"{gap} hari" if gap is not None else "N/A")
                    p3.metric("Rata-rata Panjang Judul", f"{production_stats.get('avg_title_length', 0)} karakter")
                    st.caption(
                        "Catatan: ini dihitung dari metadata (durasi & frekuensi upload), bukan dari "
                        "analisis frame video langsung — cara paling ringan & gratis untuk membaca pola gaya produksi."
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
