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

## 3. (Opsional) Ambil Supadata API Key — untuk transkrip asli
Tanpa ini, analisis script tetap jalan dari judul & deskripsi saja.
Dengan ini, AI membaca isi omongan asli di videonya — lebih akurat.
1. Buka https://supadata.ai/ , daftar akun gratis (gak perlu kartu kredit).
2. Ambil API key dari dashboard.
3. Gratis 100 kredit/bulan (1 video = 1 kredit, reset tiap bulan, gak ngumpul).

## 4. Deploy ke Streamlit Community Cloud (gratis)
1. Punya akun GitHub (buat di https://github.com/signup kalau belum).
2. Buat repository baru, upload `app.py` dan `requirements.txt` ke repo itu.
3. Buka https://share.streamlit.io/ → login dengan GitHub.
4. **New app** → pilih repo ini → main file path: `app.py`.
5. Sebelum deploy, buka **Advanced settings → Secrets**, isi:
   ```
   YOUTUBE_API_KEY = "tempel-key-youtube-disini"
   GEMINI_API_KEY = "tempel-key-gemini-disini"
   SUPADATA_API_KEY = "tempel-key-supadata-disini"
   ```
   (Baris SUPADATA_API_KEY boleh dilewati kalau belum mau pakai fitur ini.)
6. Klik **Deploy**. Tunggu beberapa menit sampai selesai build.

Setelah itu aplikasi bisa diakses lewat link `https://nama-app-kamu.streamlit.app`.

## Catatan
- Kuota YouTube API: 10.000 unit/hari, gratis.
- Gemini API free tier: gratis, tanpa kartu kredit, tapi ada batas request/hari.
- Transkrip diambil lewat Supadata (opsional), bukan library `youtube-transcript-api`,
  karena YouTube memblokir permintaan transkrip dari IP hosting cloud seperti
  Streamlit Community Cloud. Supadata gratis 100 kredit/bulan.
- Analisis teknik editing memakai fitur Gemini yang bisa "menonton" video
  langsung dari link YouTube (tanpa download manual, jadi gak kena blokir
  IP cloud seperti kasus transkrip). Gratis, dengan batas wajar 8 jam video
  per hari di tier gratis — jauh di atas kebutuhan 3 video sampel per analisis.
- Analisis "Statistik Produksi" (durasi & frekuensi upload) tetap berbasis
  metadata sebagai pelengkap angka, terpisah dari analisis teknik editing.
