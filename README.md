# 🌙 ATHENIA

**Undang bot ke server kamu:** https://discord.com/oauth2/authorize?client_id=1577162011429834864&permissions=36817984&scope=bot%20applications.commands

Bot musik Discord: putar lagu dari **link Spotify**, **link YouTube**, atau **judul lagu**.
Keterangan lagunya selalu tampil di channel — judul, artis, album, durasi, cover,
yang minta lagu, dan isi antrean.

## Arsitektur: Lavalink (seperti Jockie Music)

Bot ini **tidak memproses audio sendiri**. Semua audio ditangani server
**Lavalink** (Java) yang terpisah — bot (Python: discord.py + wavelink)
hanya mengirim perintah putar / skip / pause dan mengelola antrean.
Ini jalur audio yang sama dengan bot musik besar seperti Jockie Music:
lebih stabil, dan bot tidak perlu FFmpeg / encode Opus sendiri.

```
Discord <-> Bot (main.py, wavelink) <-> Lavalink (Java, port 2333) <-> YouTube Music
```

## Cara kerja Spotify

Spotify tidak mengizinkan bot memutar audio langsung dari server mereka.
Jadi bot membaca info lagu dari link (judul, artis, album, cover) lewat
**halaman embed publik Spotify** (`open.spotify.com/embed/...`) — cara ini
tidak butuh API, Client ID/Secret, maupun akun Premium. Lalu Lavalink
memutar audio yang cocok dari YouTube Music.
Di telinga hasilnya sama, dan keterangan lagunya tetap dari Spotify.

Batasan embed: playlist memberi maks. ~50 lagu; album hanya lagu
pertamanya. Kalau embed gagal, bot fallback ke **Spotify Web API**
(butuh `SPOTIFY_CLIENT_ID` + `SPOTIFY_CLIENT_SECRET`); sejak 2026 API itu
menolak kalau pemilik app tidak berlangganan Premium, jadi jangan andalkan.

## Command

| Command | Fungsi |
|---|---|
| `/play <link/judul>` | Putar lagu / tambah ke antrean |
| `/skip` | Lewati lagu yang sedang diputar |
| `/stop` | Berhenti & bersihkan antrean |
| `/pause` • `/resume` | Jeda / lanjutkan |
| `/queue` | Lihat antrean lagu |
| `/nowplaying` | Info lagu yang sedang diputar |
| `/volume <0-100>` | Atur volume (berlaku langsung, juga saat lagu jalan) |
| `/8d` | Nyalakan/matikan efek audio 8D (suara berputar mengelilingi) |
| `/slowed` | Nyalakan/matikan efek slowed (tempo sedikit lebih lambat) |
| `/bassboost` | Nyalakan/matikan efek bass boost |
| `/efek` | Lihat efek audio yang sedang aktif |
| `/cari <judul>` | Cari lagu, lalu pilih dari 5 hasil (judul + artis + durasi) |
| `/autoplay` | Nyalakan/matikan autoplay (lanjut lagu mirip saat antrean habis) |
| `/lirik [judul]` | Lihat lirik lagu yang sedang diputar, atau cari lirik lagu (sumber: LRCLIB, ada tombol pindah halaman) |
| `/leave` | Bot keluar dari voice channel |
| `/music` | Bantuan |
| `/help` | Bantuan — daftar semua command yang tersedia (sama seperti `/music`) |
| `/musiccard <nama> <lagu> [artis] [untuk] [spotify] [playlist]` | Buat music card JPG ala kartu ID (nama + lagu favorit + foto profil Discord; opsional: artis, member lain, QR link Spotify, nama playlist) |
| `/ngomong <teks>` | Bot ngomong di voice channel dengan suara wanita Indonesia yang fasih (TTS, maks. 500 karakter; intonasi ikut emosi teks: senang/sedih/marah/semangat) |
| `/chat <pesan>` | Ngobrol dengan ATHENIA (AI Gemini gratis; persona: tengil, clingy, blak-blakan; kenal namamu, bisa memutar musik kalau diminta; maks. 500 karakter) |
| `/ngobrol` | Ngobrol SUARA dengan ATHENIA di voice channel (bot mendengarkan & menjawab pakai suara; balasan butuh beberapa detik karena dengar → mikir → jawab; /play tetap jalan sambil ngobrol) |
| `/stopngobrol` | Berhenti mode ngobrol suara (bot keluar dari voice kalau tidak ada musik; kalau musik jalan, bot tetap di channel) |
| `/lupa` | Hapus ingatan obrolanmu dengan ATHENIA |
| `/setaichannel <channel>` | Atur channel AI: ATHENIA auto-balas semua pesan di channel itu tanpa /chat (1 channel per server; kenal nama tiap user, bisa minta lagu diputar; butuh Manage Server) |
| `/aichannel` | Lihat channel AI yang sedang aktif di server ini |
| `/unsetaichannel` | Matikan auto-balas AI di server ini (butuh Manage Server) |
| `/playlist buat <nama>` | Buat playlist baru dengan nama sendiri (per server) |
| `/playlist tambah <nama> <judul/link>` | Tambah lagu ke playlist (judul, link YouTube, atau link Spotify) |
| `/playlist putar <nama>` | Putar semua lagu di playlist |
| `/playlist lihat <nama>` | Lihat isi playlist |
| `/playlist daftar` | Lihat semua playlist di server ini |
| `/playlist hapus <nama>` | Hapus playlist |
| `/playlist hapuslagu <nama> <nomor>` | Hapus satu lagu dari playlist |

Playlist disimpan di `playlists.json` di server bot (maks. 20 playlist per server, 100 lagu per playlist). Catatan: filesystem Railway hilang setiap redeploy, jadi playlist ikut hilang saat bot di-redeploy — supaya permanen, simpan file itu di volume persisten (atur `PLAYLIST_FILE` ke path di volume itu).

## Music Card (`/musiccard`)

`/musiccard <nama> <lagu> [artis] [untuk] [spotify] [playlist]` membuat kartu
musik **JPG** ala kartu ID (header maroon "MUSIC CARD", latar krem, foto profil
Discord di kiri, nama besar maroon, judul lagu favorit, pill NUMBER emas dari
ID Discord, dan QR profil Discord). Fotonya diambil dari foto profil Discord
yang menjalankan command (atau member yang disebut di `untuk`). Dua fitur
opsional: `spotify` (link Spotify — ditampilkan sebagai QR "SPOTIFY" di bawah
QR profil Discord; harus link spotify.com) dan `playlist` (nama playlist —
ditampilkan di bawah foto profil; nama panjang dipotong maksimal 2 baris
dengan "…"). Kartu di-render dengan Pillow di server bot; font DejaVu
di-install lewat `Dockerfile`.

## Ngomong (`/ngomong`)

`/ngomong <teks>` membuat bot berbicara di voice channel dengan suara wanita
Indonesia yang natural (**Microsoft Edge TTS, suara `id-ID-GadisNeural`**,
maks. 500 karakter). Suara ini sengaja dipertahankan sebagai suara utama
demi kefasihan Bahasa Indonesia: suara Jepang (mis. `ja-JP-NanamiNeural`)
membaca kalimat Indonesia dengan aksen Jepang dan banyak kata terpotong,
jadi tidak cocok jadi suara utama bot. Prosodi dasar di-retune ke arah
gaya karakter anime wanita yang diminta pengguna (perempuan muda, cerah,
ceria, bernada tinggi — gaya saja, BUKAN kloning suara karakter, yang
tidak boleh): pitch `+40Hz` (lebih muda/cerah, masih wajar dan tidak
cempreng) dan rate `+8%` (sedikit lebih cepat/riang).

Selain itu ada **intonasi berbasis emosi**: emosi teks ditebak dengan
heuristik ringan (kata kunci Bahasa Indonesia + tanda baca + huruf
kapital + emoji, tanpa API call tambahan supaya tetap cepat dan gratis),
lalu pitch/rate/volume edge-tts digeser sesuai emosi:

| Emosi | Pitch | Rate | Volume |
|---|---|---|---|
| senang | +55Hz | +12% | +5% |
| sedih | +15Hz | -8% | -10% |
| marah | +30Hz | +12% | +10% |
| semangat | +50Hz | +15% | +5% |
| netral | +40Hz (dasar) | +8% (dasar) | +0% |

Intonasi mengikuti tanda baca secara alami
karena GadisNeural adalah suara neural — nadanya naik di kalimat tanya
(`?`), memberi penekanan di seru (`!`), turun di titik (`.`), dan jeda
di koma (`,`); teks dirapikan dulu (tanda seru/tanya berulang diciutkan,
baris baru jadi spasi, kalimat terakhir dipastikan diakhiri tanda baca)
supaya isyarat intonasinya jelas (deteksi emosi sendiri dilakukan pada
teks asli sebelum dirapikan, supaya isyarat kuat seperti `!!!` tidak
hilang). Bot menghasilkan file MP3 dengan
`edge-tts`, lalu menyajikannya lewat server HTTP kecil di bot (port
`TTS_PORT`, default 8080) supaya Lavalink bisa memutarnya; alamat server
diambil dari `RAILWAY_PRIVATE_DOMAIN` (jaringan privat Railway) atau
`TTS_BASE_URL`. File MP3 dihapus setelah selesai diputar (plus
bersih-bersih berkala tiap 5 menit untuk file berumur >10 menit). Kalau
Edge TTS gagal (mis. layanan Microsoft tidak terjangkau), bot otomatis
fallback ke Google Translate TTS per potong (maks. 180 karakter per
potong). Kalau tidak ada musik yang diputar, bot join voice, ngomong,
lalu keluar sendiri setelah selesai; kalau ada lagu yang sedang jalan,
bot ngomong setelah lagu itu selesai. Potongan TTS tidak memunculkan
kartu "Sedang Diputar", tidak masuk riwayat Previous, dan tidak mengubah
status voice channel.

## Chat AI (`/chat`)

`/chat <pesan>` (maks. 500 karakter) membuat ATHENIA ngobrol denganmu
seperti teman chat — bukan cuma musik lagi. Otaknya **Google Gemini
(gratis, model `gemini-3.5-flash-lite`)**, dengan persona yang diminta Dika:
**tengil** (suka ngeledek dengan cara lucu), **clingy** (nempel banget,
pengen terus diajak ngobrol, protes manja kalau ditinggal), dan
**blak-blakan** (ngomong apa adanya tanpa basa-basi). ATHENIA mengingat
12 pesan terakhir per user supaya obrolan nyambung; `/lupa` menghapus
ingatan itu. ATHENIA juga **kenal nama tiap user** (display name Discord)
dan bisa memanggilmu dengan namamu sesekali secara natural, serta
**bisa memutar musik kalau diminta** — contoh: `/chat putar lagu Faded
Alan Walker`, dan lagunya langsung diputar di voice channel tempat kamu
berada (kamu harus sudah masuk voice channel dulu; kalau belum, ATHENIA
bilangin dengan gayanya). Minta lewat judul lagu, link YouTube, maupun
link Spotify semuanya bisa — cara kerjanya sama seperti `/play`. Ada jeda minimal 3 detik antar `/chat` per user supaya
kuota gratis Gemini hemat. API key didapat gratis dari
https://aistudio.google.com (Get API key → Create API key), lalu
disimpan sebagai variable `GEMINI_API_KEY` di Railway. Kalau key belum
dipasang, `/chat` membalas pesan bahwa key belum ada — fitur musik
tetap jalan normal.

### Channel AI (`/setaichannel`)

Tidak mau ketik `/chat` terus? Atur satu channel per server dengan
`/setaichannel #channel` (butuh izin Manage Server) — mulai dari situ
ATHENIA auto-balas setiap pesan manusia di channel itu, dengan persona
dan ingatan yang sama seperti `/chat` (cooldown 3 detik per user tetap
berlaku, tapi diam-diam saja). Di channel AI, ATHENIA **membedakan tiap
user**: ingatan dan nama disimpan per user, jadi kalau dua orang ngobrol
bareng di channel yang sama, ATHENIA tahu siapa yang sedang diajak bicara
dan bisa memanggil nama masing-masing. Minta lagu juga bisa langsung di
channel itu ("putar lagu ...") — lagunya diputar di voice channel tempat
user yang minta berada. `/aichannel` melihat channel yang aktif,
`/unsetaichannel` mematikannya. Setel channel baru = ganti channel lama
(cuma satu channel AI per server). Pesan bot lain dan perintah slash
tidak dibalas. Setting disimpan di `aichannel.json` di server bot, jadi
ikut hilang kalau bot di-redeploy (sama seperti playlist). Supaya bot
bisa membaca isi pesan, **Message Content intent** harus aktif di
Developer Portal (Bot → Privileged Gateway Intents) dan
`intents.message_content = True` di kode.

## Ngobrol suara (`/ngobrol`)

`/ngobrol` membuat ATHENIA jadi lawan ngobrol di voice channel: kamu
bicara pakai suara, bot mendengarkan dan menjawab pakai suara. Caranya:
masuk ke voice channel, jalankan `/ngobrol`, lalu langsung ngomong saja.
Berhenti dengan `/stopngobrol` (bot keluar dari voice kalau tidak ada
musik; kalau musik sedang diputar, bot tetap di channel tapi mode
ngobrolnya mati). Satu sesi ngobrol per server; sesi mati otomatis kalau
voice channel kosong (tinggal bot sendiri) atau bot di-disconnect.

Alurnya: suara tiap user ditangkap lewat voice receive
(`discord-ext-voice-recv`) → deteksi sunyi berbasis energi menentukan
kapan ujaran selesai (bicara < 0,5 detik diabaikan; maks. 30 detik per
ujaran) → audio diubah jadi WAV 16kHz mono → ditranskripsi oleh Gemini
(API dan model yang **sama** dengan `/chat`, tanpa layanan STT / API key
baru) → teks masuk ke chat AI yang sama (ingatan + nama per-user tetap
berlaku, jadi dua orang bergantian ngobrol tidak tertukar) → balasan
diucapkan lewat TTS yang sama seperti `/ngomong` (lengkap dengan
intonasi emosi: senang/sedih/marah/semangat) dan diputar lewat Lavalink.
Obrolan juga ditampilkan di text channel (apa yang didengar + jawabannya).
Kalau diminta lagu ("putar lagu ..."), bot memutarnya seperti `/chat`.

Catatan penting:
- **Balasan butuh beberapa detik** per giliran (dengar → transkripsi →
  mikir → ucapkan). Sambil bot menjawab, ujaran baru dibuang — tunggu
  bot selesai ngomong dulu.
- Kalau musik sedang jalan, balasan TTS menginterupsi lagu sebentar, lalu
  lagunya dilanjutkan lagi dari posisi yang sama setelah balasan selesai.
- `/ngobrol` **ditolak** kalau musik sudah jalan lewat Player biasa
  (ganti voice client akan memutus musik) — `/stop` dulu, baru `/ngobrol`,
  habis itu `/play` lagi (musik tetap jalan sambil ngobrol).
- Syarat environment: `discord-ext-voice-recv` + `davey` (di
  `requirements.txt`) dan `libopus0` (di `Dockerfile`, untuk decode Opus).
  Kalau tidak ada, `/ngobrol` menolak dengan pesan yang jelas.
  Enkripsi E2EE Discord (DAVE) **aktif** (default discord.py 2.7) — Discord
  menutup handshake voice dengan error 4017 kalau DAVE dimatikan (insiden
  4 Des 2026). Dekripsi DAVE ditangani `_DaveDecryptor` di `main.py`
  (dekripsi klasik dulu, lalu `davey.DaveSession.decrypt`).
  **Penting: `davey` di-pin ke `==0.1.5`** — di 0.2.0 sesi DAVE tidak pernah
  siap (`ready` selalu False) karena discord.py 2.7.1 tidak memanggil
  `prepare/execute_transition`, sehingga audio tidak bisa didekripsi dan
  sesi ngobrol mati dengan `OpusError: corrupted stream` (insiden 4 Des
  2026 20:05–20:07 WIB). Jangan naikkan versinya tanpa menguji ulang.

`/play` menerima:
- Link **track Spotify** — 1 lagu
- Link **playlist / album Spotify** — semua lagunya masuk antrean (maks. 100)
- Link **video YouTube** atau **playlist YouTube** (maks. 100)
- **Judul lagu** — dicari di YouTube Music

`/cari <judul>` menampilkan 5 hasil pencarian (judul + artis + durasi) dengan
menu pilih — berguna kalau `/play` sering memutar lagu yang salah (mis. judul
sama tapi artis beda). Pilih salah satu di menu (60 detik, hanya yang
menjalankan command yang bisa memilih); lagu yang dipilih langsung diputar
atau masuk antrean seperti `/play`.

`/autoplay` menyalakan/mematikan autoplay per server (default mati). Kalau
nyala dan antrean habis, bot otomatis mencari lagu mirip (artis yang sama,
dipilih acak dari 5 hasil teratas, tidak mengulang lagu yang baru diputar)
dan memutarnya, dengan pesan "🔁 Autoplay: ...". Autoplay tidak jalan untuk
potongan TTS / nada tes, tidak jalan saat mode Loop aktif, dan tidak jalan
setelah `/stop` (sekali). Kalau 3x berturut-turut tidak ketemu lagu mirip,
autoplay dimatikan sendiri.

Setiap lagu yang mulai diputar, bot mengirim embed **"🎵 Sedang Diputar"** ke
channel tempat command dipakai: judul, artis, album, durasi, cover, yang
meminta, jumlah antrean, dan volume. Lagu yang ditambahkan saat ada lagu
berjalan akan dibalas dengan embed **"➕ Ditambahkan ke Antrean"** berisi
posisinya di antrean.

Di bawah panel **"Sedang Diputar"** ada tombol interaktif (3 atas + 3 bawah,
proporsional): baris 1 — ◀◀ Previous, ❚❚ Pause, ▶ Resume; baris 2 —
▶▶ Next, ↻ Loop, ⇄ Shuffle. Simbol tombol berupa karakter teks (bukan emoji).
Warnanya biru saat idle dan hijau saat aktif/diklik — kecuali Previous dan Next
yang selalu biru. Previous memakai riwayat lagu yang sudah diputar (maks. 50 lagu)
dan menyimpan lagu saat ini di depan antrean supaya Next bisa kembali ke lagu
itu. Loop berputar Mati → Lagu ini → Antrean (tombol jadi hijau saat aktif).
Hanya panel terbaru yang tombolnya aktif; panel lama nonaktif saat lagu baru
mulai. Riwayat direset saat `/stop` atau `/leave`.

## Setup

1. **Discord bot** (seperti biasa):
   - https://discord.com/developers/applications → New Application → beri nama
     misal "ATHENIA" → Bot → Reset Token → salin tokennya
   - Aktifkan intent **Server Members** dan **Message Content**
     (tidak wajib untuk slash command, tapi disarankan)
   - Invite ke server: OAuth2 → URL Generator → scope `bot` +
     `applications.commands` → Bot Permissions: Connect, Speak, Send Messages,
     Embed Links, Use Slash Commands
2. **Spotify API (opsional, hanya fallback untuk link Spotify)**:
   - https://developer.spotify.com/dashboard → Log in → Create app
   - Isi nama & deskripsi apa saja → salin **Client ID** dan **Client Secret**
   - Sejak 2026 API ini menolak kalau pemilik app tidak berlangganan
     Premium — link Spotify tetap jalan tanpa ini karena bot memakai
     halaman embed publik Spotify; tanpa kredensial pun link YouTube dan
     pencarian judul lagu tetap jalan
3. **Lavalink** (wajib — bot tidak bisa memutar tanpa ini):
   - Lokal: jalankan image resmi
     `ghcr.io/lavalink-devs/lavalink:4.2.2` dengan `lavalink/application.yml`
     (lihat folder `lavalink/`), atau `java -jar Lavalink.jar` (Java 17+)
   - Bot terhubung ke Lavalink lewat env `LAVALINK_HOST` / `LAVALINK_PORT` /
     `LAVALINK_PASSWORD` (lihat `.env.example`)
4. **Jalankan bot**:
   ```bash
   pip install -r requirements.txt
   cp .env.example .env   # lalu isi token, kredensial Spotify & Lavalink
   python main.py
   ```
   Tidak butuh FFmpeg — audio ditangani Lavalink.

## Deploy ke Railway

Dua service dalam satu project:

1. **Bot** (`ashuna-music-bot`, service yang sudah ada):
   `Dockerfile` di root repo. Variables: `DISCORD_TOKEN`,
   `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`,
   `LAVALINK_HOST=lavalink.railway.internal`, `LAVALINK_PORT=2333`,
   `LAVALINK_PASSWORD=<sama dengan service Lavalink>`,
   `GEMINI_API_KEY=<key gratis dari Google AI Studio, untuk /chat>`.
2. **Lavalink** (service baru bernama `lavalink`):
   Source repo yang sama, **Root Directory = `lavalink/`** (pakai
   `lavalink/Dockerfile` + `lavalink/application.yml`).
   Variables: `LAVALINK_PASSWORD=<sama dengan service bot>`.
   Bot terhubung lewat private networking (`lavalink.railway.internal:2333`).

Setelah push update, pakai **Deploy latest commit** (bukan Redeploy biasa)
supaya kode terbaru yang jalan.

## Catatan

- Bot hanya memutar audio di voice channel tempat user yang menjalankan
  `/play` berada.
- Playlist Spotify / YouTube dibatasi 100 lagu per sekali `/play`.
- Kalau audio sebuah lagu tidak ketemu, lagu itu dilewati otomatis.
- Bot tetap di voice channel walau antrean habis (tidak keluar sendiri).
