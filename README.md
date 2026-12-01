# 🌙 Ashuna Music Bot

Bot musik Discord: putar lagu dari **link Spotify**, **link YouTube**, atau **judul lagu**.
Keterangan lagunya selalu tampil di channel — judul, artis, album, durasi, cover,
yang minta lagu, dan isi antrean.

## Cara kerja Spotify

Spotify tidak mengizinkan bot memutar audio langsung dari server mereka.
Jadi bot memakai **API Spotify (gratis)** untuk membaca info lagu dari link
(judul, artis, album, cover), lalu memutar audio yang cocok dari YouTube.
Di telinga hasilnya sama, dan keterangan lagunya tetap dari Spotify.

## Command

| Command | Fungsi |
|---|---|
| `/play <link/judul>` | Putar lagu / tambah ke antrean |
| `/skip` | Lewati lagu yang sedang diputar |
| `/stop` | Berhenti & bersihkan antrean |
| `/pause` • `/resume` | Jeda / lanjutkan |
| `/queue` | Lihat antrean lagu |
| `/nowplaying` | Info lagu yang sedang diputar |
| `/volume <0-100>` | Atur volume |
| `/leave` | Bot keluar dari voice channel |
| `/music` | Bantuan |

`/play` menerima:
- Link **track Spotify** — 1 lagu
- Link **playlist / album Spotify** — semua lagunya masuk antrean (maks. 100)
- Link **video YouTube**
- **Judul lagu** — dicari di YouTube

Setiap lagu yang mulai diputar, bot mengirim embed **"🎵 Sedang Diputar"** ke
channel tempat command dipakai: judul, artis, album, durasi, cover, yang
meminta, jumlah antrean, dan volume. Lagu yang ditambahkan saat ada lagu
berjalan akan dibalas dengan embed **"➕ Ditambahkan ke Antrean"** berisi
posisinya di antrean.

## Setup

1. **Discord bot** (seperti biasa):
   - https://discord.com/developers/applications → New Application → beri nama
     misal "Ashuna Music" → Bot → Reset Token → salin tokennya
   - Aktifkan intent **Server Members** dan **Message Content**
     (tidak wajib untuk slash command, tapi disarankan)
   - Invite ke server: OAuth2 → URL Generator → scope `bot` +
     `applications.commands` → Bot Permissions: Connect, Speak, Send Messages,
     Embed Links, Use Slash Commands
2. **Spotify API (gratis, untuk link Spotify)**:
   - https://developer.spotify.com/dashboard → Log in → Create app
   - Isi nama & deskripsi apa saja → salin **Client ID** dan **Client Secret**
   - Tidak perlu Premium, tidak perlu bayar
   - Tanpa ini, link Spotify tidak bisa dibaca — tapi link YouTube dan
     pencarian judul lagu tetap jalan
3. **Jalankan**:
   ```bash
   pip install -r requirements.txt
   cp .env.example .env   # lalu isi token & kredensial Spotify
   python main.py
   ```
   Butuh **FFmpeg** terpasang di mesin (`ffmpeg` di PATH).
   Di Ubuntu/Debian: `sudo apt install ffmpeg`.

## Deploy ke Railway

Repo ini sudah siap: `Procfile` (worker) + `nixpacks.toml` (FFmpeg).
Deploy dari GitHub seperti bot ticket: buat repo, hubungkan ke Railway,
lalu isi Variables: `DISCORD_TOKEN`, `SPOTIFY_CLIENT_ID`,
`SPOTIFY_CLIENT_SECRET`. Setelah push update, pakai **Deploy latest commit**
(bukan Redeploy biasa) supaya kode terbaru yang jalan.

## Catatan

- Bot hanya memutar audio di voice channel tempat user yang menjalankan
  `/play` berada.
- Playlist Spotify dibatasi 100 lagu per sekali `/play`.
- Kalau audio sebuah lagu tidak ketemu di YouTube, lagu itu dilewati otomatis.
