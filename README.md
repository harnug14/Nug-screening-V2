# 📊 YouTube Channel Analyzer

Aplikasi web sederhana: tempel link channel YouTube, dapatkan analisis niche,
gaya bahasa/script, gaya visual thumbnail, dan pola produksi — semuanya
pakai layanan gratis (YouTube Data API v3 + Gemini API free tier).

Panduan lengkap langkah demi langkah (dari nol, tanpa perlu bisa coding)
ada di percakapan Claude tempat file ini dibuat. Ringkasannya:

## 1. Ambil YouTube Data API Key
1. Buka https://console.cloud.google.com/ , login dengan akun Google.
2. Buat project baru (nama bebas).
3. Di search bar atas, cari **"YouTube Data API v3"** → klik **Enable**.
4. Menu kiri → **Credentials** → **+ Create Credentials** → **API key**.
5. Salin key yang muncul.

## 2. Ambil Gemini API Key
1. Buka https://aistudio.google.com/app/apikey , login dengan akun Google.
2. Klik **Create API key**.
3. Salin key yang muncul.

## 3. Deploy ke Streamlit Community Cloud (gratis)
1. Punya akun GitHub (buat di https://github.com/signup kalau belum).
2. Buat repository baru, upload `app.py` dan `requirements.txt` ke repo itu.
3. Buka https://share.streamlit.io/ → login dengan GitHub.
4. **New app** → pilih repo ini → main file path: `app.py`.
5. Sebelum deploy, buka **Advanced settings → Secrets**, isi:
   ```
   YOUTUBE_API_KEY = "tempel-key-youtube-disini"
   GEMINI_API_KEY = "tempel-key-gemini-disini"
   ```
6. Klik **Deploy**. Tunggu beberapa menit sampai selesai build.

Setelah itu aplikasi bisa diakses lewat link `https://nama-app-kamu.streamlit.app`.

## Catatan
- Kuota YouTube API: 10.000 unit/hari, gratis.
- Gemini API free tier: gratis, tanpa kartu kredit, tapi ada batas request/hari.
- Analisis "editing style" di sini berbasis metadata (durasi & frekuensi upload),
  bukan analisis frame video langsung — supaya tetap 100% gratis dan ringan.
