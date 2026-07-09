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

EDITING_SAMPLE_SIZE = 5
# Jumlah video (dari video-video TERPOPULER) yang benar-benar "ditonton" Gemini
# buat analisis teknik editing. Makin besar = makin akurat tapi makin lama
# (tiap video butuh waktu proses ekstra, kira-kira 20-30 detik/video).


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
# HELPER: ambil data channel + video TERPOPULER (diurutkan dari jumlah
# views terbanyak -- BUKAN dari yang paling baru diupload).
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

    # search.list + order="viewCount" adalah satu-satunya cara resmi YouTube
    # Data API buat mengurutkan video satu channel dari yang paling banyak
    # ditonton. Biayanya 100 unit kuota (lebih mahal dari playlistItems yang
    # cuma 1 unit), tapi kuota harian 10.000 unit masih lebih dari cukup
    # (~90+ kali analisis per hari, karena ini cuma dipanggil 1x per klik).
    search_resp = (
        youtube.search()
        .list(
            part="id",
            channelId=channel_id,
            type="video",
            order="viewCount",
            maxResults=max_videos,
        )
        .execute()
    )
    video_ids = [
        item["id"]["videoId"]
        for item in search_resp.get("items", [])
        if item.get("id", {}).get("videoId")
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

    # Urutkan ulang pakai view_count ASLI dari videos.list, jaga-jaga kalau
    # urutan balikan search.list gak 100% presisi sama urutan videos.list.
    videos.sort(key=lambda v: v["view_count"], reverse=True)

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
# HELPER: statistik produksi tambahan dari metadata. Durasi & panjang
# judul tetap valid walau video sekarang diurutkan dari yang terpopuler.
# "Rata-rata jarak upload" versi lama DIHAPUS di sini karena gak akurat
# lagi kalau videonya gak berurutan secara kronologis (video terpopuler
# bisa loncat-loncat tahun) -- diganti dengan rentang tahun, yang malah
# lebih berguna: nunjukkin apakah video terpopuler channel ini video
# lama (evergreen) atau video baru-baru ini.
# =========================================================
def compute_production_stats(videos):
    if not videos:
        return {}
    durations = [v["duration_seconds"] for v in videos if v["duration_seconds"]]
    dates = sorted(
        datetime.fromisoformat(v["published_at"].replace("Z", "+00:00")) for v in videos
    )
    title_lengths = [len(v["title"]) for v in videos]
    return {
        "avg_duration_min": round(statistics.mean(durations) / 60, 1) if durations else 0,
        "min_duration_min": round(min(durations) / 60, 1) if durations else 0,
        "max_duration_min": round(max(durations) / 60, 1) if durations else 0,
        "oldest_year": dates[0].year if dates else None,
        "newest_year": dates[-1].year if dates else None,
        "avg_title_length": int(round(statistics.mean(title_lengths), 0)) if title_lengths else 0,
    }


# =========================================================
# GEMINI: analisis niche + peta topik + script (versi lebih dalam & padat,
# dirancang biar hasilnya bisa langsung dipakai jadi "referensi" saat
# minta AI bikinkan ide topik baru atau naskah baru).
# =========================================================
def analyze_text_with_gemini(client, channel_name, videos):
    blocks = []
    for v in videos:
        block = f"Judul: {v['title']}\nViews: {v['view_count']:,}\nDeskripsi: {v['description'][:300]}"
        if v.get("transcript"):
            block += f"\nCuplikan transkrip: {v['transcript'][:1500]}"
        blocks.append(block)
    combined = "\n---\n".join(blocks)

    prompt = f"""Kamu adalah analis konten YouTube profesional yang membantu seorang content
creator melakukan riset ATM (Amati, Tiru, Modifikasi) terhadap channel referensi/kompetitor.

Berikut data video-video TERPOPULER (diurutkan dari jumlah views terbanyak, BUKAN video
terbaru) milik channel "{channel_name}":

{combined}

Buat analisis MENDALAM dan PADAT dalam Bahasa Indonesia, format markdown persis seperti di
bawah ini. Isi tiap bagian dengan poin-poin SPESIFIK yang merujuk langsung ke judul/topik di
atas -- hindari jawaban generik yang bisa berlaku untuk channel manapun.

## 🎯 Niche & Positioning
Niche spesifik channel ini, sudut pandang/positioning uniknya, dan dugaan kenapa video-video
di atas jadi yang paling banyak ditonton dibanding video lain di niche yang sama.

## 📚 Peta Topik yang Terbukti Laku
Daftar topik/sub-topik konkret dari video-video ini satu per satu (bukan cuma nama niche
besar). Untuk tiap topik: sebutkan judul video sumbernya, dan 1-2 kalimat kenapa topik itu
menarik buat audiens. Bagian ini paling penting -- nantinya dipakai sebagai bahan referensi
saat brainstorming topik baru dan bikin naskah baru, jadi buat selengkap dan sekonkret
mungkin.

## 🧑‍🤝‍🧑 Target Audiens
Demografi, minat, dan masalah/kebutuhan audiens yang paling mungkin ditarget dari isi video
ini.

## ✍️ Gaya Bahasa & Struktur Script
Teknik hook di awal video, struktur cerita/penjelasan yang dipakai, gaya bahasa
(formal/santai/humoris/dll), dan pola call-to-action yang kelihatan berulang.

## 💪 Pola yang Berulang di Video-Video Populer Ini
Kesamaan yang muncul di semua atau sebagian besar video ini -- dari judul, cara buka, cara
nutup, atau formula konten yang kelihatan dipakai berkali-kali.

## 💡 Rekomendasi ATM (Amati - Tiru - Modifikasi)
- **Amati**: hal spesifik yang paling penting diperhatikan dari channel ini
- **Tiru**: elemen yang aman & efektif buat diadopsi langsung
- **Modifikasi**: cara mengubahnya jadi versi unik biar gak keliatan niru mentah-mentah

Kasih contoh konkret yang merujuk ke judul/topik spesifik di atas, jangan cuma teori umum.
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

    prompt = """Ini adalah kumpulan thumbnail dari video-video TERPOPULER (paling banyak
ditonton) satu channel YouTube.

Analisis gaya visualnya secara detail dalam Bahasa Indonesia dengan format markdown persis
seperti ini:

## 🖼️ Gaya Visual Thumbnail
Pola warna dominan, komposisi (posisi wajah/objek utama, close-up vs wide shot), penggunaan
teks di atas thumbnail kalau ada (font, warna, ukuran), dan seberapa konsisten gaya ini
dipakai di semua thumbnail.

## 🎨 Kesan Keseluruhan & Branding
Kesan/emosi yang mau dibangun (misalnya: terpercaya, heboh, related, misterius, premium,
dll), dan seberapa kuat identitas visual channel ini kalau dilihat sekilas di antara video
lain di beranda YouTube.
"""

    contents = [prompt] + images
    response = client.models.generate_content(model=GEMINI_MODEL, contents=contents)
    return response.text


# =========================================================
# GEMINI: analisis TEKNIK EDITING (Gemini nonton videonya langsung lewat
# link YouTube -- bukan nebak dari metadata). Sample video diambil dari
# video-video TERPOPULER, karena itu yang paling layak dipelajari/ditiru.
# =========================================================
EDITING_PROMPT = """Kamu editor video profesional. Tonton video ini dan jelaskan dalam Bahasa
Indonesia:

1. Teknik editing spesifik yang dipakai (sebutkan nama tekniknya, misalnya jump cut, match
   cut, zoom punch, freeze frame, split screen, dll) beserta contoh momen di video ini yang
   memakainya
2. Ritme/pacing perpindahan antar shot (cepat/lambat, konsisten/bervariasi, dan di bagian
   mana pacing-nya berubah)
3. Gaya transisi antar adegan
4. Gaya teks/grafis on-screen kalau ada: font, animasi, posisi, warna
5. Teknik di 3-5 detik pembuka buat menarik perhatian (hook visual, bukan cuma dari script)

Jawab padat tapi lengkap (maksimal 200 kata), pakai istilah teknik editing yang tepat."""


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

    synthesis_prompt = f"""Berikut hasil analisis editing dari {len(per_video_notes)} video
TERPOPULER sebuah channel YouTube:

{chr(10).join(per_video_notes)}

Rangkum jadi satu analisis gaya editing KHAS channel ini dalam Bahasa Indonesia, format
markdown persis seperti ini:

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
st.caption(
    "Tempel link channel YouTube → dapat analisis niche, topik, script, visual, dan gaya "
    "editing dari video-video TERPOPULER-nya (bukan video terbaru)."
)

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
    max_videos = st.slider("Jumlah video terpopuler yang dianalisis", 5, 15, 10)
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
                with st.spinner("Mencari video-video TERPOPULER di channel ini..."):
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

                    with st.spinner("AI sedang menganalisis niche, topik & script..."):
                        text_analysis = analyze_text_with_gemini(
                            client, channel["snippet"]["title"], videos
                        )

                    with st.spinner("AI sedang menganalisis visual thumbnail..."):
                        visual_analysis = analyze_visuals_with_gemini(
                            client, [v["thumbnail_url"] for v in videos]
                        )

                    with st.spinner(
                        f"AI sedang nonton {min(EDITING_SAMPLE_SIZE, len(videos))} video "
                        "terpopuler buat analisis teknik editing (agak lama, ±2-3 menit)..."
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
                    oldest = production_stats.get("oldest_year")
                    newest = production_stats.get("newest_year")
                    if oldest and newest:
                        rentang_tahun = str(oldest) if oldest == newest else f"{oldest}–{newest}"
                    else:
                        rentang_tahun = "N/A"
                    p2.metric("Rentang Tahun Video Populer", rentang_tahun)
                    p3.metric("Rata-rata Panjang Judul", f"{production_stats.get('avg_title_length', 0)} karakter")
                    st.caption(
                        "Angka pelengkap dari metadata video-video TERPOPULER yang dianalisis di atas "
                        "(bukan dari nonton video) — di luar analisis teknik editing yang lebih detail "
                        "di bagian atas."
                    )

                    with st.expander("📋 Lihat daftar video yang dianalisis (urut dari paling populer)"):
                        for i, v in enumerate(videos, 1):
                            st.write(f"{i}. **{v['title']}** — {v['view_count']:,} views")

        except Exception as e:
            st.error(f"Terjadi error: {e}")
            st.caption(
                "Coba cek lagi API key kamu di sidebar. Kalau masih error, "
                "copy pesan error ini dan kirim ke Claude buat dibantu debug."
            )
