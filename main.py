# ATHENIA — bot musik Discord via Lavalink (seperti Jockie Music)
#
# Arsitektur:
#   Bot (Python: discord.py + wavelink) <-> Lavalink (server audio Java)
#   Lavalink yang mengambil audio (YouTube Music / HTTP), mendecode,
#   dan mengirimkannya ke voice channel. Bot hanya mengirim perintah putar /
#   skip / pause dan mengelola antrean — jadi jalur audionya sama dengan
#   bot musik besar seperti Jockie Music.
#
# Command:
#   /play <link spotify / link youtube / judul lagu> - putar / tambah ke antrean
#   /skip   - lewati lagu yang sedang diputar
#   /stop   - berhenti & bersihkan antrean
#   /pause  - jeda    /resume - lanjutkan
#   /queue  - lihat antrean lagu
#   /nowplaying - info lagu yang sedang diputar
#   /volume <0-100> - atur volume (berlaku langsung, juga saat lagu jalan)
#   /8d /slowed /bassboost - efek audio (toggle)   /efek - lihat efek aktif
#   Panel "Sedang Diputar" punya tombol interaktif (3 atas + 3 bawah):
#   Previous, Pause, Resume / Next, Loop, Shuffle — simbol teks, biru saat
#   idle, hijau saat aktif (kecuali Previous/Next yang selalu biru)
#   /testsuara - putar nada beep untuk cek suara
#   /leave  - bot keluar dari voice channel
#   /music  - bantuan
#   /help   - bantuan (sama seperti /music)
#   /musiccard <nama> <lagu> [artis] [untuk] - buat music card JPG (nama +
#             lagu favorit + foto profil Discord, gaya kartu ID)
#   /ngomong <teks> - bot ngomong di voice channel (suara wanita, TTS)
#   /playlist buat|tambah|putar|lihat|daftar|hapus|hapuslagu - playlist
#             dengan nama sendiri (per server, disimpan di playlists.json)
#
# Env (.env):
#   DISCORD_TOKEN=...            (wajib)
#   SPOTIFY_CLIENT_ID=...        (opsional, tapi wajib kalau mau pakai link Spotify)
#   SPOTIFY_CLIENT_SECRET=...    (opsional, idem)
#   LAVALINK_HOST=...            (default: lavalink.railway.internal)
#   LAVALINK_PORT=...            (default: 2333)
#   LAVALINK_PASSWORD=...        (default: ashuna-lavalink-pass)
#
# Spotify API gratis: https://developer.spotify.com/dashboard -> Create app ->
# salin Client ID & Client Secret. Tidak perlu Premium, tidak perlu bayar.

import asyncio
import io
import json
import os
import random
import re
import time
import traceback
import urllib.parse
import uuid
from dataclasses import dataclass, field

import aiohttp
import discord
import wavelink
from aiohttp import web
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# edge-tts dipakai /ngomong (suara wanita GadisNeural, lebih natural).
# Di-import defensif supaya bot tetap jalan kalau dependensinya belum ada
# (saat itu /ngomong fallback ke Google Translate TTS).
try:
    import edge_tts

    EDGE_TTS_OK = True
except Exception:
    EDGE_TTS_OK = False

# Pillow + qrcode dipakai /musiccard (render kartu JPG ala kartu ID).
# Di-import defensif supaya bot tetap jalan kalau dependensinya belum ada.
try:
    import qrcode
    from PIL import Image, ImageDraw, ImageFont

    PIL_OK = True
except Exception:
    PIL_OK = False

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "")

LAVALINK_HOST = os.getenv("LAVALINK_HOST", "lavalink.railway.internal")
LAVALINK_PORT = int(os.getenv("LAVALINK_PORT", "2333"))
LAVALINK_PASSWORD = os.getenv("LAVALINK_PASSWORD", "ashuna-lavalink-pass")

# ---------- Spotify (opsional, untuk membaca info dari link) ----------
sp = None
SPOTIFY_OK = False
if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
    try:
        import spotipy
        from spotipy.oauth2 import SpotifyClientCredentials

        sp = spotipy.Spotify(
            auth_manager=SpotifyClientCredentials(
                client_id=SPOTIFY_CLIENT_ID,
                client_secret=SPOTIFY_CLIENT_SECRET,
            )
        )
        SPOTIFY_OK = True
    except Exception as e:
        print(f"[spotify] tidak bisa init: {e}")

SPOTIFY_RE = re.compile(
    r"open\.spotify\.com/(track|playlist|album)/([A-Za-z0-9]+)"
)
YOUTUBE_RE = re.compile(r"(youtube\.com|youtu\.be)/")
URL_RE = re.compile(r"^https?://")

# Nada beep publik untuk /testsuara (Lavalink memutar langsung dari URL HTTP).
# Dulu pakai soundjay — Lavalink mengembalikan hasil kosong untuk URL itu
# (permintaan tercatat, tapi tidak ada track). Sekarang pakai beep pendek
# dari pustaka suara Google (8 KB, OGG, langsung bisa diunduh).
BEEP_URL = "https://actions.google.com/sounds/v1/alarms/beep_short.ogg"


# ---------- State per server ----------
@dataclass
class GuildState:
    channel_teks: discord.TextChannel | None = None
    volume: int = 100  # 0-100 (wavelink/Lavalink: 100 = 100%)
    efek_8d: bool = False
    efek_slowed: bool = False
    efek_bassboost: bool = False
    # Riwayat lagu untuk tombol Previous (lagu yang sudah diputar, terlama dulu).
    riwayat: list = field(default_factory=list)
    lagu_saat_ini: wavelink.Playable | None = None
    # View tombol panel "Sedang Diputar" yang sedang aktif (hanya yang terbaru).
    view_panel: discord.ui.View | None = None
    # /ngomong: True kalau bot join voice khusus untuk TTS (tidak ada musik).
    tts_saja: bool = False
    # True sejak potongan TTS pertama mulai diputar (untuk auto-leave).
    tts_dimainkan: bool = False
    # /autoplay: True kalau bot lanjut memutar lagu mirip saat antrean habis.
    autoplay: bool = False
    # URI lagu yang sudah diputar lewat autoplay (anti pengulangan).
    autoplay_riwayat: list = field(default_factory=list)
    # Kegagalan autoplay beruntun (3x gagal -> autoplay dimatikan).
    autoplay_gagal: int = 0
    # True kalau /stop baru ditekan (supaya autoplay tidak jalan setelah /stop).
    stop_ditekan: bool = False


guilds: dict[int, GuildState] = {}


def get_state(guild_id: int) -> GuildState:
    if guild_id not in guilds:
        guilds[guild_id] = GuildState()
    return guilds[guild_id]


# ---------- Playlist (nama custom, lagu bisa ditumpuk) ----------
# Disimpan di playlists.json di direktori kerja bot, per server (guild).
# Format: {"<guild_id>": {"<nama>": {"dibuat_oleh": <user_id>,
#            "lagu": [{"query", "judul", "artis", "durasi", "url"}]}}}
# CATATAN: filesystem Railway hilang setiap redeploy, jadi playlist akan
# ikut hilang saat bot di-redeploy. Supaya permanen, simpan file ini di
# volume persisten (atur PLAYLIST_FILE ke path di volume itu).
PLAYLIST_FILE = os.getenv("PLAYLIST_FILE", "playlists.json")
BATAS_LAGU_PLAYLIST = 100
BATAS_PLAYLIST_SERVER = 20

playlist_data: dict = {}


def muat_playlist() -> dict:
    try:
        with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[playlist] gagal muat {PLAYLIST_FILE}: {e}")
        return {}


def simpan_playlist() -> None:
    try:
        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
            json.dump(playlist_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[playlist] gagal simpan {PLAYLIST_FILE}: {e}")


def playlist_server(guild_id: int) -> dict:
    return playlist_data.setdefault(str(guild_id), {})


def cari_playlist(guild_id: int, nama: str):
    """Cari playlist berdasarkan nama (tidak peka huruf besar/kecil).
    Kembalikan (nama_asli, data) atau (None, None)."""
    daftar = playlist_server(guild_id)
    kunci = nama.strip().lower()
    for nama_asli, data in daftar.items():
        if nama_asli.lower() == kunci:
            return nama_asli, data
    return None, None


playlist_data = muat_playlist()


def get_player(guild: discord.Guild) -> wavelink.Player | None:
    vc = guild.voice_client
    return vc if isinstance(vc, wavelink.Player) else None


# ---------- Efek audio (filter Lavalink) ----------
# 8D = rotation (suara berputar mengelilingi pendengar),
# slowed = timescale (tempo lebih lambat),
# bassboost = equalizer (frekuensi rendah dinaikkan).
# Efek disimpan per server di GuildState dan digabung jadi satu Filters
# setiap kali diubah, supaya efek yang satu tidak mematikan yang lain.
# Bassboost: 15 band equalizer Lavalink (0 = frekuensi terendah).
GAIN_BASSBOOST = [0.4, 0.35, 0.2, 0.1] + [0.0] * 11


async def terapkan_efek(player: wavelink.Player, state: GuildState) -> None:
    """Terapkan semua efek audio yang aktif di server ini ke player."""
    f = wavelink.Filters()
    if state.efek_8d:
        f.rotation.set(rotation_hz=0.2)
    if state.efek_slowed:
        f.timescale.set(speed=0.8, pitch=0.9, rate=1.0)
    if state.efek_bassboost:
        f.equalizer.set(
            bands=[{"band": n, "gain": g} for n, g in enumerate(GAIN_BASSBOOST)]
        )
    await player.set_filters(f)


def teks_efek_aktif(state: GuildState) -> str:
    aktif = []
    if state.efek_8d:
        aktif.append("8D")
    if state.efek_slowed:
        aktif.append("Slowed")
    if state.efek_bassboost:
        aktif.append("BassBoost")
    return ", ".join(aktif) if aktif else "tidak ada"


def format_durasi(detik: int) -> str:
    if not detik:
        return "?:??"
    jam, sisa = divmod(int(detik), 3600)
    menit, dtk = divmod(sisa, 60)
    if jam:
        return f"{jam}:{menit:02d}:{dtk:02d}"
    return f"{menit}:{dtk:02d}"


# ---------- Info lagu ----------
def info_track(track: wavelink.Playable) -> dict:
    """Judul/artis/album/cover diambil dari extras dulu (diisi saat lagu
    masuk antrean, mis. metadata Spotify), lalu dari data track Lavalink."""
    ex = track.extras
    sumber = getattr(ex, "sumber", None) or track.source
    return {
        "judul": getattr(ex, "judul", None) or track.title,
        "artis": getattr(ex, "artis", None) or track.author,
        "album": getattr(ex, "album", None) or (track.album.name if track.album else None) or "",
        "thumbnail": getattr(ex, "thumbnail", None) or track.artwork or "",
        "url": getattr(ex, "url", None) or track.uri or "",
        "sumber": sumber,
        "requester_id": getattr(ex, "requester_id", 0),
        "is_test": getattr(ex, "is_test", False),
        "is_tts": getattr(ex, "is_tts", False),
        "durasi": (track.length // 1000) if track.length else 0,
        "is_stream": track.is_stream,
    }


def label_sumber(sumber: str) -> str:
    return {
        "spotify": "Spotify 🎧",
        "youtube": "YouTube ▶️",
        "youtube_music": "YouTube Music 🎵",
        "soundcloud": "SoundCloud ☁️",
        "http": "🔔 Nada tes",
        "tts": "🔊 Ngomong",
    }.get(sumber, sumber)


def embed_sekarang(track: wavelink.Playable, player: wavelink.Player, guild_id: int) -> discord.Embed:
    info = info_track(track)
    # Kartu "Sedang Diputar" mengikuti template yang diminta pengguna:
    # judul embed "SEDANG DIPUTAR", lalu di deskripsi ada garis pemisah,
    # judul lagu, dan pasangan label kapital + nilai (ARTIST / DURASI /
    # DI PUTAR OLEH / ANTRIAN), ditutup garis pemisah lagi. Tanpa field
    # terpisah, tanpa VOLUME/SUMBER (tidak ada di template).
    garis = "────────────────────"
    baris = [garis]
    # Judul lagu — klik untuk buka videonya kalau ada URL.
    if info["url"]:
        baris.append(f"[{info['judul']}]({info['url']})")
    else:
        baris.append(info["judul"])
    baris.append("")
    baris.append("ARTIST")
    baris.append(info["artis"] or "-")
    baris.append("")
    baris.append("DURASI")
    baris.append("LIVE" if info["is_stream"] else format_durasi(info["durasi"]))
    if info["requester_id"]:
        baris.append("")
        baris.append("DI PUTAR OLEH")
        baris.append(f"<@{info['requester_id']}>")
    baris.append("")
    baris.append("ANTRIAN")
    n_antrean = len(player.queue)
    baris.append(
        "Tidak ada lagu menunggu" if n_antrean == 0 else f"{n_antrean} lagu menunggu"
    )
    baris.append(garis)
    embed = discord.Embed(
        title="SEDANG DIPUTAR",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 200, 0),
    )
    if info["thumbnail"]:
        embed.set_thumbnail(url=info["thumbnail"])
    embed.set_footer(text="ATHENIA • /queue untuk lihat antrean")
    return embed


def embed_antrean(player) -> discord.Embed:
    """Kartu antrean mengikuti gaya template yang sama dengan kartu
    'Sedang Diputar': judul kapital, garis pemisah, label kapital +
    nilai, tanpa field terpisah."""
    garis = "────────────────────"
    baris = [garis]
    if player and player.current:
        info = info_track(player.current)
        baris.append("SEDANG DIPUTAR")
        if info["url"]:
            baris.append(f"[{info['judul']}]({info['url']})")
        else:
            baris.append(info["judul"])
        baris.append("")
        baris.append("ARTIST")
        baris.append(info["artis"] or "-")
        baris.append("")
        baris.append("DURASI")
        baris.append("LIVE" if info["is_stream"] else format_durasi(info["durasi"]))
        baris.append("")
    daftar = list(player.queue)[:10] if player else []
    baris.append("BERIKUTNYA")
    if daftar:
        for i, t in enumerate(daftar, start=1):
            info = info_track(t)
            dur = "LIVE" if info["is_stream"] else format_durasi(info["durasi"])
            if info["artis"]:
                baris.append(f"{i}. {info['judul']} — {info['artis']} ({dur})")
            else:
                baris.append(f"{i}. {info['judul']} ({dur})")
        if player and len(player.queue) > 10:
            baris.append(f"...dan {len(player.queue) - 10} lagu lagi")
    else:
        baris.append("Tidak ada lagu menunggu")
    baris.append(garis)
    embed = discord.Embed(
        title="ANTREAN MUSIK",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 200, 0),
    )
    embed.set_footer(text="ATHENIA • /queue untuk lihat antrean")
    return embed


def isi_extras(track: wavelink.Playable, *, requester_id: int, judul=None, artis=None,
               album=None, thumbnail=None, sumber="search", url=None, is_test=False,
               is_tts=False):
    """Simpan info tambahan di track (ikut terkirim ke Lavalink sebagai
    userData, jadi tetap ada saat lagu mulai diputar)."""
    track.extras.requester_id = requester_id
    if judul:
        track.extras.judul = judul
    if artis:
        track.extras.artis = artis
    if album:
        track.extras.album = album
    if thumbnail:
        track.extras.thumbnail = thumbnail
    track.extras.sumber = sumber
    if url:
        track.extras.url = url
    track.extras.is_test = is_test
    track.extras.is_tts = is_tts


# ---------- Pencarian di Lavalink ----------
def _id_video_youtube(url: str) -> str | None:
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def _id_playlist_youtube(url: str) -> str | None:
    m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


async def oembed_video(url: str) -> dict | None:
    """Ambil info video YouTube lewat oEmbed (endpoint publik, tanpa auth).
    Kembalikan {"judul", "artis", "judul_lengkap"} atau None kalau gagal.
    Judul oEmbed video musik biasanya sudah "Artis - Judul"."""
    try:
        # trust_env=True: pakai proxy dari environment kalau ada (mis. saat
        # dijalankan di sandbox); di Railway tidak ada proxy, jadi langsung.
        async with aiohttp.ClientSession(trust_env=True) as s:
            async with s.get(
                "https://www.youtube.com/oembed",
                params={"url": url, "format": "json"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status != 200:
                    return None
                data = await r.json()
        judul_lengkap = (data.get("title") or "").strip()
        artis = (data.get("author_name") or "").strip()
        if not judul_lengkap:
            return None
        judul = judul_lengkap
        if artis and judul_lengkap.lower().startswith(artis.lower() + " - "):
            judul = judul_lengkap[len(artis) + 3:].strip()
        return {"judul": judul or judul_lengkap, "artis": artis,
                "judul_lengkap": judul_lengkap}
    except Exception as e:
        print(f"[lavalink] oEmbed gagal untuk '{url}': {e}")
        return None


async def judul_dari_link_youtube(url: str) -> str | None:
    """Ambil 'Artis - Judul' video YouTube lewat oEmbed, supaya link bisa
    dicari lewat YouTube Music. Kembalikan None kalau oEmbed gagal."""
    info = await oembed_video(url)
    return info["judul_lengkap"] if info else None


async def stream_url_youtube(video_url: str) -> str | None:
    """Ambil URL stream audio LANGSUNG dari video YouTube lewat yt-dlp.
    Dipakai supaya link memutar VIDEO YANG PERSIS dari linknya, bukan
    upload lain dari hasil pencarian. Kembalikan None kalau gagal.
    Dijalankan di thread terpisah supaya tidak memblokir bot."""
    import subprocess
    import sys

    def _jalankan():
        try:
            out = subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--no-playlist",
                 "--extractor-args", "youtube:player_client=android,ios,tv",
                 "-f", "bestaudio[ext=m4a]/bestaudio/best",
                 "-g", video_url],
                capture_output=True, text=True, timeout=15,
            )
            for baris in (out.stdout or "").splitlines():
                baris = baris.strip()
                if baris.startswith("http"):
                    return baris
            # Gagal: catat baris error terakhir supaya bisa didiagnosis.
            err = (out.stderr or "").strip().splitlines()
            print(f"[yt-dlp] gagal untuk '{video_url}': "
                  f"{err[-1] if err else 'tanpa output'}")
            return None
        except Exception as e:
            print(f"[yt-dlp] gagal untuk '{video_url}': {e}")
            return None

    return await asyncio.to_thread(_jalankan)


async def cari_track(query: str) -> list[wavelink.Playable]:
    """Cari lagu di Lavalink. Sumber utama sekarang YouTube Music.
    Judul lagu: dicari langsung lewat YouTube Music (SoundCloud di
    Lavalink sedang rusak — "Did not detect any supported formats").
    Link YouTube: diusahakan memutar VIDEO YANG PERSIS dari linknya:
      1. Muat langsung lewat URL YouTube Music (klien MUSIC yang andal).
      2. Muat langsung lewat URL YouTube biasa (plugin memakai klien TV
         yang sudah login via OAuth untuk lookup video by ID).
      3. yt-dlp: stream audio video yang persis, diputar via HTTP.
      4. oEmbed + cari lewat YouTube Music (video persis dipakai kalau
         ada di hasil pencarian, kalau tidak pakai hasil teratas).
    Playlist YouTube (URL mengandung list=): dimuat seluruhnya lewat
    Lavalink (maks. 100 lagu, sesuai README)."""
    try:
        if YOUTUBE_RE.search(query):
            # Playlist YouTube: muat seluruh playlist lewat Lavalink.
            if _id_playlist_youtube(query):
                try:
                    hasil = await wavelink.Playable.search(query)
                    daftar = _ke_daftar(hasil)
                    if daftar:
                        return daftar
                except Exception as e:
                    print(f"[lavalink] playlist YouTube gagal untuk '{query}': {e}")
                # Gagal muat playlist — lanjut ke logika video tunggal
                # (kalau URL-nya watch?v=...&list=..., putar videonya saja).
            vid = _id_video_youtube(query)
            info = await oembed_video(query)
            # 1. Muat video yang persis lewat YouTube Music.
            if vid:
                try:
                    hasil = await wavelink.Playable.search(
                        f"https://music.youtube.com/watch?v={vid}"
                    )
                    daftar = _ke_daftar(hasil)
                    if daftar and vid in (daftar[0].uri or ""):
                        t = daftar[0]
                        if info:
                            t.extras.judul = info["judul"]
                            t.extras.artis = info["artis"]
                        # Kartu tetap menautkan ke video YouTube aslinya.
                        t.extras.url = query
                        return [t]
                except Exception as e:
                    print(f"[lavalink] muat YTM langsung gagal untuk '{vid}': {e}")
            # 2. Muat video yang persis lewat URL YouTube biasa.
            #    Plugin YouTube Lavalink memakai klien TV (sudah login
            #    via OAuth, refresh token sudah tersimpan) untuk lookup
            #    video by ID. Diterima hanya kalau URI hasilnya
            #    mengandung ID video yang diminta.
            if vid:
                try:
                    hasil = await wavelink.Playable.search(query)
                    daftar = _ke_daftar(hasil)
                    if daftar and vid in (daftar[0].uri or ""):
                        t = daftar[0]
                        if info:
                            t.extras.judul = info["judul"]
                            t.extras.artis = info["artis"]
                        # Kartu tetap menautkan ke video YouTube aslinya.
                        t.extras.url = query
                        return [t]
                except Exception as e:
                    print(f"[lavalink] muat URL YouTube langsung gagal untuk '{vid}': {e}")
            # 3. yt-dlp: stream video yang persis dari link.
            stream = await stream_url_youtube(query)
            if stream:
                try:
                    hasil = await wavelink.Playable.search(stream)
                    daftar = _ke_daftar(hasil)
                    if daftar:
                        t = daftar[0]
                        if info:
                            t.extras.judul = info["judul"]
                            t.extras.artis = info["artis"]
                        # Kartu tetap menautkan ke video YouTube aslinya.
                        t.extras.url = query
                        return [t]
                except Exception as e:
                    print(f"[lavalink] stream yt-dlp gagal: {e}")
            # 4. Fallback: oEmbed + YouTube Music.
            q = info["judul_lengkap"] if info else None
            if q:
                try:
                    hasil = await wavelink.Playable.search(
                        q, source=wavelink.TrackSource.YouTubeMusic
                    )
                    daftar = _ke_daftar(hasil)
                    if daftar:
                        if vid:
                            for t in daftar:
                                if vid in (t.uri or ""):
                                    return [t]
                        # Video persis dari link tidak ada di hasil
                        # pencarian — pakai hasil teratas saja, JANGAN
                        # seluruh daftar (satu link = satu lagu, bukan 20).
                        return [daftar[0]]
                except Exception as e:
                    print(f"[lavalink] YouTube Music gagal untuk '{q}': {e}")
            # Fallback terakhir: kirim URL mentah (perilaku lama).
            hasil = await wavelink.Playable.search(query)
            return _ke_daftar(hasil)
        if URL_RE.match(query):
            hasil = await wavelink.Playable.search(query)
        else:
            # Sumber utama: YouTube Music.
            hasil = await wavelink.Playable.search(
                query, source=wavelink.TrackSource.YouTubeMusic
            )
        return _ke_daftar(hasil)
    except Exception as e:
        print(f"[lavalink] gagal cari '{query}': {e}")
        return []


def _ke_daftar(hasil: wavelink.Search) -> list[wavelink.Playable]:
    if isinstance(hasil, wavelink.Playlist):
        return list(hasil.tracks)
    if isinstance(hasil, list):
        return hasil
    return []


async def cari_banyak(queries: list[str]) -> list[wavelink.Playable | None]:
    """Cari banyak lagu sekaligus (untuk playlist Spotify), 5 bersamaan
    supaya playlist besar tidak butuh waktu lama."""
    sem = asyncio.Semaphore(5)

    async def satu(q: str):
        async with sem:
            daftar = await cari_track(q)
            return daftar[0] if daftar else None

    return await asyncio.gather(*(satu(q) for q in queries))


# ---------- Spotify: ubah link jadi daftar lagu ----------
def spotify_ke_info(track: dict) -> dict:
    artis = ", ".join(a["name"] for a in track.get("artists", [])) or "-"
    album = track.get("album", {}).get("name", "")
    cover = ""
    images = track.get("album", {}).get("images", [])
    if images:
        cover = images[0]["url"]
    return {
        "judul": track.get("name", "?"),
        "artis": artis,
        "album": album,
        "durasi": int(track.get("duration_ms", 0) // 1000),
        "url": track.get("external_urls", {}).get("spotify", ""),
        "thumbnail": cover,
        "query": f"{artis} - {track.get('name', '')}",
    }


async def ambil_spotify(jenis: str, sid: str) -> list[dict]:
    """Kembalikan daftar info lagu dari link Spotify (track = 1 lagu)."""
    if not SPOTIFY_OK:
        return []
    try:
        if jenis == "track":
            track = await asyncio.to_thread(sp.track, sid)
            return [spotify_ke_info(track)]
        if jenis == "album":
            album = await asyncio.to_thread(sp.album, sid)
            return [
                spotify_ke_info(t)
                for t in album.get("tracks", {}).get("items", [])
            ][:100]
        if jenis == "playlist":
            hasil: list[dict] = []
            offset = 0
            while len(hasil) < 100:
                page = await asyncio.to_thread(
                    sp.playlist_items, sid, offset=offset, limit=100
                )
                items = page.get("items", [])
                if not items:
                    break
                for it in items:
                    t = it.get("track")
                    if t:
                        hasil.append(spotify_ke_info(t))
                offset += len(items)
                if len(items) < 100:
                    break
            return hasil[:100]
    except Exception as e:
        print(f"[spotify] gagal ambil {jenis}: {e}")
    return []


# ---------- Bot ----------
intents = discord.Intents.default()
intents.voice_states = True
bot = commands.Bot(command_prefix="!", intents=intents)


async def setup_hook():
    # Sekali saat bot start: server HTTP file TTS + bersih-bersih berkala.
    asyncio.create_task(_jalankan_server_tts())
    if not _bersihkan_tts.is_running():
        _bersihkan_tts.start()


bot.setup_hook = setup_hook


async def hubungkan_node() -> bool:
    """Hubungkan bot ke server Lavalink (sekali saja; wavelink akan
    mencoba ulang sendiri kalau node sempat putus)."""
    if wavelink.Pool.nodes:
        return True
    try:
        node = wavelink.Node(
            uri=f"http://{LAVALINK_HOST}:{LAVALINK_PORT}",
            password=LAVALINK_PASSWORD,
            # Tetap di voice channel seperti sebelumnya — jangan keluar
            # sendiri kalau antrean habis atau semua orang keluar sebentar.
            inactive_player_timeout=None,
        )
        await wavelink.Pool.connect(nodes=[node], client=bot)
        print(f"[lavalink] node terhubung: {LAVALINK_HOST}:{LAVALINK_PORT}")
        return True
    except Exception as e:
        print(f"[lavalink] gagal terhubung ({LAVALINK_HOST}:{LAVALINK_PORT}): {e}")
        return False


@tasks.loop(seconds=30)
async def jaga_node():
    if not wavelink.Pool.nodes:
        await hubungkan_node()


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"ATHENIA online sebagai {bot.user} | Spotify: {'OK' if SPOTIFY_OK else 'belum dikonfigurasi'}")
    print(f"Slash commands: {len(bot.tree.get_commands())}")
    print(f"[lavalink] node: http://{LAVALINK_HOST}:{LAVALINK_PORT}")
    await hubungkan_node()
    if not jaga_node.is_running():
        jaga_node.start()
    if not _sinkron_stat.is_running():
        _sinkron_stat.start()
    # Sinkronisasi awal channel statistik (kalau server sudah punya).
    for guild in bot.guilds:
        try:
            await update_server_stats(guild)
        except Exception:
            pass


@bot.event
async def on_wavelink_node_ready(payload: wavelink.NodeReadyEventPayload):
    print(f"[lavalink] node siap: {payload.node.identifier} (resumed: {payload.resumed})")


async def atur_status_voice(player, teks: str | None):
    """Tampilkan lagu yang sedang diputar di bawah nama voice channel
    (mis. '♪ I Don't Love You - My Chemical Romance'), atau hapus
    statusnya kalau teks None. Bot boleh mengatur ini karena sedang
    terhubung ke voice channel tersebut; kalau gagal, cukup dicatat
    di log — pemutaran tetap jalan."""
    saluran = getattr(player, "channel", None)
    if not saluran:
        return
    try:
        await saluran.edit(status=teks)
    except Exception as e:
        print(f"[status-voice] gagal atur status: {e}")


@bot.event
async def on_wavelink_track_start(payload: wavelink.TrackStartEventPayload):
    """Setiap lagu mulai (termasuk yang lanjut otomatis dari antrean):
    kirim embed 'Sedang Diputar' ke channel teks."""
    player = payload.player
    if not player or not player.guild:
        return
    info = info_track(payload.track)
    state = get_state(player.guild.id)
    if info["is_tts"]:
        # Potongan TTS /ngomong: tidak ada embed, riwayat, atau status voice.
        state.tts_dimainkan = True
        return
    if info["is_test"]:
        return
    # Lagu beneran mulai — bot tidak lagi "join khusus TTS".
    state.tts_saja = False
    # Riwayat untuk tombol Previous: simpan lagu sebelumnya (maks. 50).
    # Lagu yang sama yang diputar ulang (mode loop) tidak dicatat dua kali.
    if state.lagu_saat_ini is not None and state.lagu_saat_ini is not payload.track:
        state.riwayat.append(state.lagu_saat_ini)
        state.riwayat = state.riwayat[-50:]
    state.lagu_saat_ini = payload.track
    if state.channel_teks:
        try:
            await state.channel_teks.send(
                embed=embed_sekarang(payload.track, player, player.guild.id),
                view=buat_panel_musik(player.guild.id, player),
            )
        except Exception as e:
            print(f"[nowplaying] gagal kirim embed: {e}")
    teks_status = f"♪ {info['judul']} - {info['artis']}" if info["artis"] else f"♪ {info['judul']}"
    await atur_status_voice(player, teks_status[:500])


@bot.event
async def on_wavelink_track_end(payload: wavelink.TrackEndEventPayload):
    if payload.reason == "loadFailed":
        print(f"[lavalink] track gagal dimuat, dilewati: {payload.track.title}")
        player = payload.player
        if player and player.guild:
            state = get_state(player.guild.id)
            # Potongan TTS yang gagal cukup dicatat di log (judulnya URL).
            if not info_track(payload.track)["is_tts"] and state.channel_teks:
                try:
                    await state.channel_teks.send(
                        f"⚠️ **{payload.track.title}** gagal dimuat — dilewati ya."
                    )
                except Exception:
                    pass
    # Lagu terakhir habis dan antrean kosong: hapus status voice channel.
    # Kalau masih ada lagu berikutnya, statusnya akan ditimpa oleh
    # on_wavelink_track_start lagu itu.
    # Hapus file TTS lokal yang sudah selesai diputar.
    try:
        berkas = getattr(payload.track.extras, "tts_file", None)
        if berkas:
            _hapus_file_tts(berkas)
    except Exception:
        pass
    player = payload.player
    if player and player.guild and len(player.queue) == 0:
        await atur_status_voice(player, None)
    # Autoplay: lagu habis alami / dilewati (bukan /stop) + antrean kosong
    # + autoplay nyala -> cari lagu mirip dan putar (di task terpisah
    # supaya pencarian tidak menahan event ini).
    if (
        payload.reason in ("finished", "stopped")
        and player
        and player.guild
        and player.connected
        and len(player.queue) == 0
        and player.queue.mode is wavelink.QueueMode.normal
    ):
        state = get_state(player.guild.id)
        if state.autoplay:
            info = info_track(payload.track)
            if not info["is_tts"] and not info["is_test"]:
                if state.stop_ditekan:
                    # /stop yang menyebabkan track berhenti — jangan autoplay.
                    state.stop_ditekan = False
                else:
                    asyncio.create_task(
                        _autoplay_lanjut(player, player.guild.id, info)
                    )


async def _autoplay_lanjut(
    player: wavelink.Player, guild_id: int, info_terakhir: dict
) -> None:
    """Cari lagu mirip (artis yang sama) dan putar saat antrean habis.
    Dipanggil dari on_wavelink_track_end kalau autoplay nyala."""
    state = get_state(guild_id)
    artis = (info_terakhir.get("artis") or "").strip()
    judul = (info_terakhir.get("judul") or "").strip()
    uri_terakhir = info_terakhir.get("url") or ""
    sudah = set(state.autoplay_riwayat)
    if uri_terakhir:
        sudah.add(uri_terakhir)
    # Cari berdasarkan artis dulu (lagu lain dari artis yang sama),
    # kalau tidak ada hasil, coba berdasarkan judul lagu.
    kandidat: list = []
    queries = ([artis] if artis and artis != "-" else []) + ([judul] if judul else [])
    for query in queries:
        try:
            daftar = await cari_track(query)
        except Exception as e:
            print(f"[autoplay] gagal cari '{query}': {e}")
            continue
        for t in daftar:
            info_t = info_track(t)
            uri_t = info_t["url"] or t.uri or ""
            if uri_t and uri_t in sudah:
                continue
            if judul and (info_t["judul"] or "").strip().lower() == judul.lower():
                continue
            kandidat.append(t)
        if kandidat:
            break
    if not kandidat:
        state.autoplay_gagal += 1
        print(f"[autoplay] tidak ketemu lagu mirip (gagal {state.autoplay_gagal}x)")
        if state.autoplay_gagal >= 3:
            state.autoplay = False
            state.autoplay_gagal = 0
            if state.channel_teks:
                try:
                    await state.channel_teks.send(
                        "🔁 Autoplay dimatikan — tidak ketemu lagu mirip "
                        "3x berturut-turut."
                    )
                except Exception:
                    pass
        return
    # Validasi ulang: user mungkin sudah memutar lagu lain selama pencarian.
    player_baru = get_player(player.guild)
    if (
        not state.autoplay
        or not player_baru
        or player_baru is not player
        or not player_baru.connected
        or player_baru.playing
        or player_baru.paused
        or len(player_baru.queue) > 0
        or player_baru.queue.mode is not wavelink.QueueMode.normal
    ):
        return
    # Pilih acak dari 5 kandidat teratas supaya tidak selalu lagu yang sama.
    pilihan = random.choice(kandidat[:5])
    info_p = info_track(pilihan)
    isi_extras(
        pilihan,
        requester_id=info_terakhir.get("requester_id") or 0,
        sumber="youtube_music",
    )
    state.autoplay_riwayat.append(info_p["url"] or pilihan.uri or "")
    state.autoplay_riwayat = state.autoplay_riwayat[-20:]
    state.autoplay_gagal = 0
    player_baru.queue.put(pilihan)
    pertama = player_baru.queue.get()
    await player_baru.play(pertama)
    if state.channel_teks:
        try:
            await state.channel_teks.send(
                f"🔁 Autoplay: **{info_p['judul']}** — {info_p['artis']}~"
            )
        except Exception:
            pass


@bot.event
async def on_wavelink_track_exception(payload: wavelink.TrackExceptionEventPayload):
    print(f"[lavalink] track exception: {payload.exception} (track: {payload.track.title})")


@bot.event
async def on_wavelink_track_stuck(payload: wavelink.TrackStuckEventPayload):
    print(f"[lavalink] track stuck: {payload.track.title} (threshold: {payload.threshold}ms)")


async def pastikan_player(interaction: discord.Interaction) -> wavelink.Player | None:
    """Pastikan bot ada di voice channel yang sama dengan user.
    Mengembalikan wavelink.Player, atau None kalau gagal."""
    state = get_state(interaction.guild_id)
    channel = interaction.user.voice.channel
    player = get_player(interaction.guild)
    saluran_player = getattr(player, "channel", None)
    if player and player.connected and saluran_player and saluran_player.id == channel.id:
        state.channel_teks = interaction.channel
        return player
    # Player ada tapi tidak terhubung / di channel lain / state-nya basi
    # (mis. setelah Lavalink restart, sesi voice bisa nyangkut dan connect
    # ulang langsung timeout): putuskan dulu supaya state voice bersih.
    if player:
        try:
            await player.disconnect()
        except Exception as e:
            print(f"[voice] gagal disconnect player lama: {e}")
    if not any(
        n.status is wavelink.NodeStatus.CONNECTED
        for n in wavelink.Pool.nodes.values()
    ):
        await interaction.followup.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return None
    player = None
    for percobaan in (1, 2):
        try:
            player = await asyncio.wait_for(
                channel.connect(cls=wavelink.Player), timeout=30
            )
            break
        except Exception as e:
            # Kegagalan connect (mis. timeout handshake voice / tidak ada
            # izin Connect) harus dilaporkan ke log, lalu coba sekali lagi
            # setelah membersihkan state voice yang basi.
            print(f"[voice] gagal connect (percobaan {percobaan}): {type(e).__name__}: {e}")
            traceback.print_exc()
            player = None
            lama = get_player(interaction.guild)
            if lama:
                try:
                    await lama.disconnect()
                except Exception:
                    pass
            await asyncio.sleep(1)
    if not player:
        await interaction.followup.send(
            "Tidak bisa masuk voice channel — coba /leave dulu lalu /play lagi ya~",
            ephemeral=True,
        )
        return None
    # Antrean jalan otomatis ke lagu berikut (tanpa rekomendasi).
    player.autoplay = wavelink.AutoPlayMode.partial
    # wavelink: volume 100 = 100% (skala 0-1000 hanya untuk boost di atas 100%).
    await player.set_volume(state.volume)
    # Terapkan lagi efek audio yang aktif di server ini (filter Lavalink
    # hilang saat player dibuat ulang / Lavalink restart).
    await terapkan_efek(player, state)
    state.channel_teks = interaction.channel
    return player


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: Exception):
    """Penangkap error global: /play tidak boleh lagi gantung di 'thinking...'.

    Setiap error command dicetak lengkap ke log Railway dan dilaporkan ke user
    supaya penyebabnya langsung terlihat.
    """
    print(f"[command error] {type(error).__name__}: {error}")
    traceback.print_exc()
    try:
        pesan = f"⚠️ Terjadi error: {error}"
        if interaction.response.is_done():
            await interaction.followup.send(pesan, ephemeral=True)
        else:
            await interaction.response.send_message(pesan, ephemeral=True)
    except Exception:
        pass


# ---------- Panel musik interaktif (tombol di bawah "Sedang Diputar") ----------
# Baris 1 (3 tombol): Previous, Pause, Resume.
# Baris 2 (3 tombol): Next, Loop, Shuffle.
# Simbol tombol berupa karakter teks (◀◀ ❚❚ ▶ ▶▶ ↻ ⇄), bukan emoji, dan
# tertulis di label tombol. Warna: biru (primary) saat idle, hijau (success)
# saat aktif/diklik — kecuali Previous dan Next yang selalu biru.
# timeout=None supaya tombol tetap bisa dipakai selama bot jalan; hanya panel
# terbaru yang aktif — view lama dihentikan setiap lagu baru mulai
# (disimpan di GuildState.view_panel). Ukuran tombol diatur Discord sendiri:
# tombol dalam satu baris berbagi lebar secara merata, jadi 3 + 3 tampil
# proporsional (tidak terlalu besar/kecil).
MODE_LOOP_BERIKUTNYA = {
    wavelink.QueueMode.normal: wavelink.QueueMode.loop,
    wavelink.QueueMode.loop: wavelink.QueueMode.loop_all,
    wavelink.QueueMode.loop_all: wavelink.QueueMode.normal,
}
TEKS_MODE_LOOP = {
    wavelink.QueueMode.normal: "Mati",
    wavelink.QueueMode.loop: "Lagu ini",
    wavelink.QueueMode.loop_all: "Antrean",
}


class PanelMusikView(discord.ui.View):
    """Tombol interaktif di bawah panel 'Sedang Diputar'."""

    def __init__(self):
        super().__init__(timeout=None)

    def _player(self, interaction: discord.Interaction):
        player = get_player(interaction.guild)
        if not player or not player.connected:
            return None
        return player

    async def _balas(self, interaction: discord.Interaction, pesan: str) -> None:
        """Balas klik tombol: perbarui warna tombol di panel (edit pesan),
        lalu kirim konfirmasi ephemeral. Kalau panel sudah tidak bisa
        diedit, balas biasa saja."""
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.send_message(pesan, ephemeral=True)
            return
        await interaction.followup.send(pesan, ephemeral=True)

    @discord.ui.button(
        label="◀◀ Previous", style=discord.ButtonStyle.primary, row=0
    )
    async def tombol_previous(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        state = get_state(interaction.guild_id)
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        if not state.riwayat:
            await interaction.response.send_message(
                "Tidak ada lagu sebelumnya~", ephemeral=True
            )
            return
        sekarang = player.current or state.lagu_saat_ini
        sebelumnya = state.riwayat.pop()
        # Simpan lagu yang sedang diputar di depan antrean supaya tombol Next
        # bisa kembali ke lagu ini; jangan duplikasi kalau sudah ada di antrean.
        if sekarang is not None and not any(t is sekarang for t in player.queue):
            try:
                player.queue.put_at(0, sekarang)
            except Exception:
                pass
        await player.play(sebelumnya)
        info = info_track(sebelumnya)
        await interaction.response.send_message(
            f"◀◀ Kembali ke **{info['judul']}** — {info['artis']}~", ephemeral=True
        )

    @discord.ui.button(
        label="❚❚ Pause", style=discord.ButtonStyle.primary, row=0
    )
    async def tombol_pause(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        if player.paused:
            await interaction.response.send_message(
                "Lagu sudah dijeda~", ephemeral=True
            )
        elif player.playing:
            await player.pause(True)
            # Pause hijau (aktif), Resume kembali biru.
            button.style = discord.ButtonStyle.success
            self.tombol_resume.style = discord.ButtonStyle.primary
            await self._balas(interaction, "❚❚ Dijeda~")
        else:
            await interaction.response.send_message(
                "Tidak ada lagu yang sedang diputar~", ephemeral=True
            )

    @discord.ui.button(
        label="▶ Resume", style=discord.ButtonStyle.primary, row=0
    )
    async def tombol_resume(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        if player.paused:
            await player.pause(False)
            # Resume hijau (aktif), Pause kembali biru.
            button.style = discord.ButtonStyle.success
            self.tombol_pause.style = discord.ButtonStyle.primary
            await self._balas(interaction, "▶ Dilanjutkan~")
        elif player.playing:
            await interaction.response.send_message(
                "Lagu sedang berjalan~", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "Tidak ada lagu yang sedang diputar~", ephemeral=True
            )

    @discord.ui.button(
        label="▶▶ Next", style=discord.ButtonStyle.primary, row=1
    )
    async def tombol_next(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        if player.playing or player.paused:
            await player.skip()
            await interaction.response.send_message(
                "▶▶ Lagu dilewati~", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "Tidak ada lagu yang sedang diputar~", ephemeral=True
            )

    @discord.ui.button(
        label="↻ Loop", style=discord.ButtonStyle.primary, row=1
    )
    async def tombol_loop(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        player.queue.mode = MODE_LOOP_BERIKUTNYA[player.queue.mode]
        mode = player.queue.mode
        # Tandai tombol hijau saat loop aktif, biru saat mati.
        button.style = (
            discord.ButtonStyle.success
            if mode != wavelink.QueueMode.normal
            else discord.ButtonStyle.primary
        )
        await self._balas(interaction, f"↻ Loop: **{TEKS_MODE_LOOP[mode]}**")

    @discord.ui.button(
        label="⇄ Shuffle", style=discord.ButtonStyle.primary, row=1
    )
    async def tombol_shuffle(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        if len(player.queue) == 0:
            await interaction.response.send_message(
                "Antrean kosong, tidak ada yang diacak~", ephemeral=True
            )
            return
        player.queue.shuffle()
        # Shuffle hijau setelah diklik (tanda antrean sudah diacak di panel ini).
        button.style = discord.ButtonStyle.success
        await self._balas(
            interaction, f"⇄ Antrean diacak~ ({len(player.queue)} lagu)"
        )


def buat_panel_musik(guild_id: int, player) -> PanelMusikView:
    """Buat panel tombol terbaru untuk server ini; hentikan panel lama."""
    state = get_state(guild_id)
    if state.view_panel is not None:
        state.view_panel.stop()
    view = PanelMusikView()
    if player:
        # Warna awal mengikuti keadaan saat ini: biru saat idle, hijau saat
        # aktif. Previous/Next selalu biru; Shuffle biru di panel baru.
        if player.paused:
            view.tombol_pause.style = discord.ButtonStyle.success
        elif player.playing:
            view.tombol_resume.style = discord.ButtonStyle.success
        if player.queue.mode != wavelink.QueueMode.normal:
            view.tombol_loop.style = discord.ButtonStyle.success
    state.view_panel = view
    return view


def reset_panel_musik(guild_id: int) -> None:
    """Bersihkan riwayat + panel saat musik berhenti total (/stop, /leave)."""
    state = get_state(guild_id)
    state.riwayat.clear()
    state.lagu_saat_ini = None
    if state.view_panel is not None:
        state.view_panel.stop()
        state.view_panel = None


@bot.tree.command(name="play", description="Putar lagu dari link Spotify / YouTube / judul lagu")
@app_commands.describe(masukan="Link Spotify, link YouTube, atau judul lagu")
async def play(interaction: discord.Interaction, masukan: str):
    # Cek voice DULU sebelum defer — kalau user belum join voice, balas
    # langsung di sini. (Dulu cek ini dilakukan sesudah defer, sehingga
    # balasannya crash dan /play gantung di "thinking..." selamanya.)
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut~ 🎤", ephemeral=True
        )
        return
    await interaction.response.defer()
    if not wavelink.Pool.nodes:
        await interaction.followup.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return
    player = await pastikan_player(interaction)
    if not player:
        return
    requester_id = interaction.user.id
    tracks: list[wavelink.Playable] = []
    total = 0

    m = SPOTIFY_RE.search(masukan)
    if m:
        if not SPOTIFY_OK:
            await interaction.followup.send(
                "Link Spotify butuh kredensial API Spotify dulu~\n"
                "Isi `SPOTIFY_CLIENT_ID` & `SPOTIFY_CLIENT_SECRET` di .env / Railway Variables "
                "(gratis dari https://developer.spotify.com/dashboard), lalu restart bot. "
                "Sementara itu kamu tetap bisa pakai link YouTube atau judul lagu. ♡"
            )
            return
        jenis, sid = m.group(1), m.group(2)
        info_sp = await ambil_spotify(jenis, sid)
        if not info_sp:
            await interaction.followup.send(
                "Hmm, link Spotify-nya tidak bisa dibaca. Coba link track / playlist / album lain ya."
            )
            return
        total = len(info_sp)
        hasil_cari = await cari_banyak([x["query"] for x in info_sp])
        for info, t in zip(info_sp, hasil_cari):
            if not t:
                continue
            isi_extras(
                t, requester_id=requester_id, judul=info["judul"],
                artis=info["artis"], album=info["album"],
                thumbnail=info["thumbnail"], sumber="spotify", url=info["url"],
            )
            tracks.append(t)
        if not tracks:
            await interaction.followup.send(
                "Tidak ketemu audio untuk lagu-lagu Spotify itu — Lavalink tidak "
                "merespons. Coba lagi sebentar ya~"
            )
            return
    elif YOUTUBE_RE.search(masukan) or URL_RE.match(masukan):
        # Link langsung (YouTube / SoundCloud / lainnya) — Lavalink yang resolve.
        daftar = await cari_track(masukan)
        if not daftar:
            await interaction.followup.send(
                "Link-nya tidak bisa dibuka — mungkin sumbernya sedang memblokir "
                "server bot. Coba lagi sebentar, atau pakai judul lagunya~"
            )
            return
        daftar = daftar[:100]
        sumber_link = (
            "youtube_music" if YOUTUBE_RE.search(masukan)
            else ("soundcloud" if "soundcloud.com" in masukan else "search")
        )
        for t in daftar:
            isi_extras(t, requester_id=requester_id, sumber=sumber_link)
        tracks = daftar
        total = len(tracks)
    else:
        daftar = await cari_track(masukan)
        if not daftar:
            await interaction.followup.send(
                f"Tidak ketemu audio untuk \"{masukan}\" di YouTube Music. "
                "Coba lagi sebentar ya~"
            )
            return
        t = daftar[0]
        isi_extras(t, requester_id=requester_id, sumber="youtube_music")
        tracks = [t]
        total = 1

    was_playing = player.playing or player.paused
    player.queue.put(tracks)
    if not was_playing and len(player.queue) > 0:
        pertama = player.queue.get()
        await player.play(pertama)

    if len(tracks) == 1:
        info = info_track(tracks[0])
        if was_playing:
            embed = discord.Embed(
                title="➕ Ditambahkan ke Antrean",
                description=f"**[{info['judul']}]({info['url']})**" if info["url"] else f"**{info['judul']}**",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="🎤 Artis", value=info["artis"], inline=True)
            embed.add_field(name="⏱️ Durasi", value=format_durasi(info["durasi"]), inline=True)
            embed.add_field(name="🔢 Posisi antrean", value=f"#{len(player.queue)}", inline=True)
            if info["thumbnail"]:
                embed.set_thumbnail(url=info["thumbnail"])
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send(
                f"🎵 Memutar **{info['judul']}** — {info['artis']}~"
            )
    else:
        tambahan = f" ({total - len(tracks)} tidak ketemu)" if total > len(tracks) else ""
        await interaction.followup.send(
            f"🎵 Menambahkan **{len(tracks)} lagu** ke antrean~{tambahan} "
            f"({info_track(tracks[0])['judul']} dkk.)"
        )


# ---------- /cari: cari lagu lalu pilih dari hasil (judul + artis) ----------
class ViewPilihLagu(discord.ui.View):
    """Menu pilih hasil pencarian /cari (judul + artis + durasi)."""

    def __init__(self, tracks: list, requester_id: int):
        super().__init__(timeout=60)
        self.tracks = tracks
        self.requester_id = requester_id
        self.pesan: discord.Message | None = None
        opsi = []
        for i, t in enumerate(tracks):
            info = info_track(t)
            label = info["judul"] or "?"
            if len(label) > 100:
                label = label[:97] + "..."
            desc = f"{info['artis'] or '-'} • {format_durasi(info['durasi'])}"
            if len(desc) > 100:
                desc = desc[:97] + "..."
            opsi.append(
                discord.SelectOption(label=label, description=desc, value=str(i))
            )
        pilih = discord.ui.Select(
            placeholder="Pilih lagu yang mau diputar...",
            options=opsi,
            min_values=1,
            max_values=1,
        )
        pilih.callback = self.pilih_lagu
        self.add_item(pilih)

    async def pilih_lagu(self, interaction: discord.Interaction):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Pilihan ini bukan untukmu~", ephemeral=True
            )
            return
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "Masuk dulu ke voice channel ya, baru aku bisa ikut~ 🎤",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        idx = int(interaction.data["values"][0])
        track = self.tracks[idx]
        player = await pastikan_player(interaction)
        if not player:
            return
        isi_extras(track, requester_id=self.requester_id, sumber="youtube_music")
        was_playing = player.playing or player.paused
        player.queue.put(track)
        if not was_playing:
            pertama = player.queue.get()
            await player.play(pertama)
        info = info_track(track)
        # Nonaktifkan menu pilih di pesan hasil pencarian.
        try:
            if self.pesan:
                for item in self.children:
                    item.disabled = True
                await self.pesan.edit(view=self)
        except Exception:
            pass
        self.stop()
        if was_playing:
            await interaction.followup.send(
                f"➕ Ditambahkan ke antrean: **{info['judul']}** — {info['artis']}~"
            )
        else:
            await interaction.followup.send(
                f"🎵 Memutar **{info['judul']}** — {info['artis']}~"
            )

    async def on_timeout(self):
        # Waktu habis: nonaktifkan menu pilih di pesan hasil pencarian.
        try:
            if self.pesan:
                for item in self.children:
                    item.disabled = True
                await self.pesan.edit(view=self)
        except Exception:
            pass


@bot.tree.command(name="cari", description="Cari lagu, lalu pilih dari hasil (judul + artis)")
@app_commands.describe(kata="Judul lagu / nama artis yang dicari")
async def cari(interaction: discord.Interaction, kata: str):
    # Cek voice DULU sebelum defer (pola yang sama seperti /play).
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut~ 🎤", ephemeral=True
        )
        return
    await interaction.response.defer()
    if not wavelink.Pool.nodes:
        await interaction.followup.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return
    daftar = await cari_track(kata)
    if not daftar:
        await interaction.followup.send(
            f"Tidak ketemu audio untuk \"{kata}\" di YouTube Music. "
            "Coba lagi sebentar ya~"
        )
        return
    hasil = daftar[:5]
    garis = "────────────────────"
    baris = [garis, f"**Hasil pencarian: \"{kata}\"**", ""]
    for i, t in enumerate(hasil, start=1):
        info = info_track(t)
        dur = "LIVE" if info["is_stream"] else format_durasi(info["durasi"])
        baris.append(f"**{i}. {info['judul']}**")
        baris.append(f"{info['artis'] or '-'} • {dur}")
        baris.append("")
    baris.append("Pilih salah satu di menu bawah ini~ (60 detik)")
    baris.append(garis)
    embed = discord.Embed(
        title="🔍 CARI LAGU",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 200, 0),
    )
    embed.set_footer(text="ATHENIA • /cari untuk mencari lagu lain")
    view = ViewPilihLagu(hasil, interaction.user.id)
    pesan = await interaction.followup.send(embed=embed, view=view)
    view.pesan = pesan


@bot.tree.command(name="skip", description="Lewati lagu yang sedang diputar")
async def skip(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player and (player.playing or player.paused):
        await player.skip()
        await interaction.response.send_message("⏭️ Lagu dilewati~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="stop", description="Berhenti & bersihkan antrean")
async def stop(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player:
        player.queue.clear()
        if player.playing or player.paused:
            # Tandai supaya autoplay tidak langsung jalan setelah /stop.
            get_state(interaction.guild_id).stop_ditekan = True
            await player.skip()
        await atur_status_voice(player, None)
    reset_panel_musik(interaction.guild_id)
    await interaction.response.send_message("⏹️ Musik berhenti & antrean dibersihkan~")


@bot.tree.command(name="pause", description="Jeda lagu")
async def pause(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player and player.playing:
        await player.pause(True)
        await interaction.response.send_message("⏸️ Dijeda~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="resume", description="Lanjutkan lagu yang dijeda")
async def resume(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player and player.paused:
        await player.pause(False)
        await interaction.response.send_message("▶️ Dilanjutkan~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang dijeda~", ephemeral=True)


@bot.tree.command(name="queue", description="Lihat antrean lagu")
async def queue(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    await interaction.response.send_message(embed=embed_antrean(player))


@bot.tree.command(name="nowplaying", description="Info lagu yang sedang diputar")
async def nowplaying(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player and player.current and (player.playing or player.paused):
        await interaction.response.send_message(
            embed=embed_sekarang(player.current, player, interaction.guild_id),
            view=buat_panel_musik(interaction.guild_id, player),
        )
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="volume", description="Atur volume bot (0-100)")
@app_commands.describe(level="Volume 0 sampai 100")
async def volume(interaction: discord.Interaction, level: int):
    state = get_state(interaction.guild_id)
    level = max(0, min(100, level))
    state.volume = level
    player = get_player(interaction.guild)
    if player:
        # wavelink: volume 100 = 100% — berlaku langsung, juga saat lagu jalan.
        await player.set_volume(level)
    await interaction.response.send_message(f"🔊 Volume diatur ke {level}%~")


async def toggle_efek(interaction: discord.Interaction, nama: str) -> None:
    """Nyalakan/matikan satu efek audio. Dipakai /8d, /slowed, /bassboost."""
    state = get_state(interaction.guild_id)
    player = get_player(interaction.guild)
    if not player or not player.connected:
        await interaction.response.send_message(
            "Aku tidak sedang di voice channel — putar lagu dulu dengan /play ya~",
            ephemeral=True,
        )
        return
    if nama == "8d":
        state.efek_8d = not state.efek_8d
        label, nyala = "8D", state.efek_8d
    elif nama == "slowed":
        state.efek_slowed = not state.efek_slowed
        label, nyala = "Slowed", state.efek_slowed
    else:
        state.efek_bassboost = not state.efek_bassboost
        label, nyala = "BassBoost", state.efek_bassboost
    await terapkan_efek(player, state)
    status = "dinyalakan ✨" if nyala else "dimatikan"
    await interaction.response.send_message(
        f"🎧 Efek **{label}** {status}~ (efek aktif sekarang: {teks_efek_aktif(state)})"
    )


@bot.tree.command(name="8d", description="Nyalakan/matikan efek audio 8D (suara berputar)")
async def efek_8d(interaction: discord.Interaction):
    await toggle_efek(interaction, "8d")


@bot.tree.command(name="slowed", description="Nyalakan/matikan efek slowed (tempo lebih lambat)")
async def efek_slowed(interaction: discord.Interaction):
    await toggle_efek(interaction, "slowed")


@bot.tree.command(name="bassboost", description="Nyalakan/matikan efek bass boost")
async def efek_bassboost(interaction: discord.Interaction):
    await toggle_efek(interaction, "bassboost")


@bot.tree.command(name="efek", description="Lihat efek audio yang sedang aktif")
async def efek_status(interaction: discord.Interaction):
    state = get_state(interaction.guild_id)
    await interaction.response.send_message(
        "🎧 **Efek audio yang aktif:** " + teks_efek_aktif(state) + "\n"
        "Gunakan /8d, /slowed, atau /bassboost untuk menyalakan/mematikan efek."
    )


@bot.tree.command(name="autoplay", description="Nyalakan/matikan autoplay (lanjut lagu mirip saat antrean habis)")
async def autoplay_cmd(interaction: discord.Interaction):
    state = get_state(interaction.guild_id)
    state.autoplay = not state.autoplay
    if state.autoplay:
        state.autoplay_gagal = 0
        await interaction.response.send_message(
            "🔁 Autoplay **nyala** — kalau antrean habis, aku lanjut memutar "
            "lagu mirip (artis yang sama)~"
        )
    else:
        await interaction.response.send_message(
            "🔁 Autoplay **mati** — musik berhenti saat antrean habis."
        )


@bot.tree.command(name="leave", description="Bot keluar dari voice channel")
async def leave(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player and player.connected:
        player.queue.clear()
        await atur_status_voice(player, None)
        await player.disconnect()
        reset_panel_musik(interaction.guild_id)
        await interaction.response.send_message("👋 ATHENIA keluar dari voice channel~")
    else:
        await interaction.response.send_message("Aku tidak sedang di voice channel~", ephemeral=True)


def embed_bantuan() -> discord.Embed:
    """Embed bantuan — daftar semua command yang tersedia.
    Dipakai /music dan /help (keduanya menampilkan bantuan yang sama)."""
    return discord.Embed(
        title="🌙 ATHENIA — Bantuan",
        description=(
            "Halo~! Aku bisa memutar musik dari **link Spotify**, **link YouTube**, "
            "atau **judul lagu** langsung. Keterangan lagunya selalu tampil di channel ini ♡\n\n"
            "🎵 `/play <link/judul>` — Putar lagu / tambah ke antrean\n"
            "   • Link track, playlist, atau album Spotify (maks. 100 lagu)\n"
            "   • Link video YouTube\n"
            "   • Atau ketik saja judul lagunya\n"
            "⏭️ `/skip` — Lewati lagu\n"
            "⏹️ `/stop` — Berhenti & bersihkan antrean\n"
            "⏸️ `/pause` • ▶️ `/resume` — Jeda / lanjutkan\n"
            "📜 `/queue` — Lihat antrean\n"
            "🎵 `/nowplaying` — Info lagu yang sedang diputar\n"
            "🔊 `/volume <0-100>` — Atur volume\n"
            "🎧 `/8d` • `/slowed` • `/bassboost` — Nyalakan/matikan efek audio\n"
            "🎧 `/efek` — Lihat efek audio yang sedang aktif\n"
            "🔍 `/cari <judul>` — Cari lagu, lalu pilih dari hasil (judul + artis)\n"
            "🔁 `/autoplay` — Nyalakan/matikan autoplay (lanjut lagu mirip saat antrean habis)\n"
            "🎛️ Panel *Sedang Diputar* punya tombol (3 atas + 3 bawah): ◀◀ Previous, ❚❚ Pause, ▶ Resume, ▶▶ Next, ↻ Loop, ⇄ Shuffle — biru saat idle, hijau saat aktif\n"
            "🔔 `/testsuara` — Putar nada beep untuk cek suara\n"
            "👋 `/leave` — Keluar dari voice\n"
            "🎶 `/playlist buat <nama>` — Buat playlist dengan nama sendiri\n"
            "🎶 `/playlist tambah <nama> <judul/link>` — Tambah lagu ke playlist\n"
            "🎶 `/playlist putar <nama>` — Putar semua lagu di playlist\n"
            "🎶 `/playlist lihat <nama>` • `/playlist daftar` — Lihat isi / semua playlist\n"
            "🎶 `/playlist hapus <nama>` • `/playlist hapuslagu <nama> <nomor>` — Hapus\n"
            "🎵 `/musiccard <nama> <lagu>` — Buat music card JPG (nama + lagu favorit + foto profil Discord)\n"
            "🔊 `/ngomong <teks>` — Bot ngomong di voice channel (suara wanita)\n"
            "📊 `/serverstat` — Statistik server (anggota, channel, boost, dll)\n"
            "📊 `/serverstats setup` — Buat channel statistik di paling atas (auto-update)\n"
            "📊 `/serverstats tambah <stat>` • `/serverstats hapus <stat>` — Atur statistik yang ditampilkan\n"
            "📊 `/serverstats daftar` • `/serverstats off` — Lihat / hapus semua channel statistik\n"
            "❓ `/help` — Bantuan (sama seperti `/music`)\n\n"
            "Catatan: playlist disimpan di server bot, jadi ikut hilang kalau bot di-redeploy. "
            "Link Spotify dibaca infonya dari API Spotify, audionya "
            "diputar lewat Lavalink (seperti Jockie Music) — karena Spotify "
            "tidak mengizinkan bot memutar audio langsung dari server mereka."
        ),
        color=discord.Color.pink(),
    )


@bot.tree.command(name="music", description="Bantuan ATHENIA")
async def music_help(interaction: discord.Interaction):
    await interaction.response.send_message(embed=embed_bantuan())


@bot.tree.command(name="help", description="Bantuan — daftar semua command yang tersedia")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=embed_bantuan())


@bot.tree.command(name="serverstat", description="Lihat statistik server ini (anggota, channel, boost, dll)")
async def serverstat(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Perintah ini hanya bisa dipakai di dalam server~", ephemeral=True
        )
        return
    pemilik = guild.owner.mention if guild.owner else f"<@{guild.owner_id}>"
    dibuat = int(guild.created_at.timestamp())
    teks = len(guild.text_channels)
    suara = len(guild.voice_channels)
    kategori = len(guild.categories)
    di_voice = sum(len(ch.members) for ch in guild.voice_channels)
    boost = guild.premium_subscription_count or 0
    embed = discord.Embed(
        title=f"📊 Statistik Server — {guild.name}",
        color=0xFFC800,
    )
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    embed.add_field(name="👑 Pemilik", value=pemilik, inline=True)
    embed.add_field(name="🆔 ID Server", value=str(guild.id), inline=True)
    embed.add_field(
        name="📅 Dibuat",
        value=f"<t:{dibuat}:F>\n(<t:{dibuat}:R>)",
        inline=False,
    )
    embed.add_field(name="👥 Anggota", value=str(guild.member_count), inline=True)
    embed.add_field(
        name="💬 Channel",
        value=f"{teks} teks • {suara} voice • {kategori} kategori",
        inline=True,
    )
    embed.add_field(name="🎭 Role", value=str(len(guild.roles)), inline=True)
    embed.add_field(name="😀 Emoji", value=str(len(guild.emojis)), inline=True)
    embed.add_field(
        name="🚀 Boost",
        value=f"Level {guild.premium_tier} • {boost} boost",
        inline=True,
    )
    embed.add_field(
        name="🎙️ Sedang di Voice",
        value=f"{di_voice} orang",
        inline=True,
    )
    embed.set_footer(text="ATHENIA • /serverstat")
    await interaction.response.send_message(embed=embed)


# ---------- Music card (JPG ala kartu ID) ----------
# Gaya kartu referensi: header maroon, latar krem, foto kiri, nama besar
# maroon, label kecil, pill NUMBER emas, QR profil Discord, footer kecil.
# Foto diambil dari foto profil Discord member yang dibuatkan kartunya.
WARNA_KARTU = {
    "maroon": (122, 30, 30),
    "emas": (217, 164, 65),
    "krem": (246, 240, 221),
    "ink": (17, 17, 17),
    "abu": (90, 82, 70),
    "putih": (255, 255, 255),
}
FONT_BOLD_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
FONT_BIASA_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _font_kartu(bold: bool, size: int):
    """Font DejaVu (di-install di container via Dockerfile);
    fallback ke font default Pillow kalau tidak ketemu."""
    for path in FONT_BOLD_CANDIDATES if bold else FONT_BIASA_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _pasang_teks(draw, teks, bold, ukuran_awal, ukuran_min, lebar_maks):
    """Kecilkan font sampai teks muat dalam lebar_maks; kembalikan font."""
    ukuran = ukuran_awal
    while ukuran > ukuran_min:
        f = _font_kartu(bold, ukuran)
        if draw.textlength(teks, font=f) <= lebar_maks:
            return f
        ukuran -= 4
    return _font_kartu(bold, ukuran_min)


def _bagi_baris(draw, teks, bold, ukuran, lebar_maks, maks_baris=2):
    """Bagi teks jadi beberapa baris (per kata), maksimal maks_baris baris.
    Baris terakhir dipotong dengan '…' kalau masih kepanjangan."""
    f = _font_kartu(bold, ukuran)
    kata = teks.split()
    baris, kini = [], ""
    for k in kata:
        coba = (kini + " " + k).strip()
        if draw.textlength(coba, font=f) <= lebar_maks:
            kini = coba
        else:
            if kini:
                baris.append(kini)
            kini = k
            if len(baris) >= maks_baris:
                break
    if kini and len(baris) < maks_baris:
        baris.append(kini)
    while baris and draw.textlength(baris[-1], font=f) > lebar_maks:
        baris[-1] = baris[-1][:-4].rstrip() + "…"
        if len(baris[-1]) <= 1:
            break
    return f, baris


def _sudut_bulat(img, radius):
    """Beri sudut membulat pada gambar RGBA."""
    mask = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle(
        [0, 0, img.size[0] - 1, img.size[1] - 1], radius=radius, fill=255
    )
    img.putalpha(mask)
    return img


async def _ambil_avatar(member):
    """Unduh foto profil Discord member (512px, PNG);
    fallback kotak maroon kalau gagal."""
    try:
        data = await member.display_avatar.with_format("png").with_size(512).read()
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception as e:
        print(f"[musiccard] gagal unduh avatar: {e}")
        return Image.new("RGB", (512, 512), WARNA_KARTU["maroon"])


def _buat_qr(url, ukuran):
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make()
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    return img.resize((ukuran, ukuran), Image.LANCZOS)


def render_music_card(nama, lagu, artis, member, avatar_img):
    """Render kartu musik 1200x750 ala kartu ID; kembalikan bytes JPG."""
    W, H = 1200, 750
    M = WARNA_KARTU["maroon"]
    kartu = Image.new("RGB", (W, H), WARNA_KARTU["krem"])
    draw = ImageDraw.Draw(kartu)

    # Header maroon + garis emas.
    draw.rectangle([0, 0, W, 96], fill=M)
    draw.rectangle([0, 96, W, 102], fill=WARNA_KARTU["emas"])
    draw.text((48, 18), "MUSIC CARD", font=_font_kartu(True, 58), fill=WARNA_KARTU["putih"])
    sub = "ATHENIA"
    f_sub = _font_kartu(True, 26)
    draw.text(
        (W - 48 - draw.textlength(sub, font=f_sub), 34),
        sub,
        font=f_sub,
        fill=WARNA_KARTU["putih"],
    )

    # Foto profil (kiri, sudut membulat + border maroon).
    foto = avatar_img.copy()
    sisi = min(foto.size)
    kiri, atas = (foto.size[0] - sisi) // 2, (foto.size[1] - sisi) // 2
    foto = foto.crop((kiri, atas, kiri + sisi, atas + sisi)).resize(
        (300, 300), Image.LANCZOS
    )
    foto = _sudut_bulat(foto.convert("RGBA"), 18)
    bingkai = Image.new("RGBA", (312, 312), (0, 0, 0, 0))
    ImageDraw.Draw(bingkai).rounded_rectangle(
        [0, 0, 311, 311], radius=22, fill=M + (255,)
    )
    kartu.paste(bingkai, (42, 134), bingkai)
    kartu.paste(foto, (48, 140), foto)

    # QR profil Discord (kanan atas).
    qr = _buat_qr(f"https://discord.com/users/{member.id}", 150)
    draw.rounded_rectangle(
        [996, 134, 1152, 290], radius=12, fill=WARNA_KARTU["putih"], outline=M, width=4
    )
    kartu.paste(qr, (1002, 140))

    # Blok teks.
    x0, x1 = 396, 980
    lebar = x1 - x0
    draw.text((x0, 140), "N A M E", font=_font_kartu(True, 24), fill=WARNA_KARTU["abu"])
    f_nama, baris_nama = _bagi_baris(draw, nama.upper(), True, 76, lebar, 2)
    y = 172
    for b in baris_nama:
        draw.text((x0, y), b, font=f_nama, fill=M)
        y += 82
    draw.line([(x0, 356), (x1, 356)], fill=M, width=3)
    draw.text((x0, 372), "S O N G", font=_font_kartu(True, 24), fill=WARNA_KARTU["abu"])
    f_lagu, baris_lagu = _bagi_baris(draw, lagu, True, 46, lebar, 2)
    y = 404
    for b in baris_lagu:
        draw.text((x0, y), b, font=f_lagu, fill=WARNA_KARTU["ink"])
        y += 52
    if artis:
        draw.text((x0, 512), "A R T I S T", font=_font_kartu(True, 24), fill=WARNA_KARTU["abu"])
        f_artis = _pasang_teks(draw, artis, False, 36, 22, lebar)
        draw.text((x0, 542), artis, font=f_artis, fill=WARNA_KARTU["ink"])

    # Pill NUMBER emas + nomor dari ID Discord.
    nomor = str(member.id)[-11:]
    y3 = 620
    draw.rounded_rectangle(
        [x0, y3, x0 + 150, y3 + 52], radius=10, fill=WARNA_KARTU["emas"]
    )
    draw.text((x0 + 18, y3 + 12), "NUMBER", font=_font_kartu(True, 24), fill=M)
    draw.rounded_rectangle(
        [x0 + 158, y3, x0 + 458, y3 + 52],
        radius=10,
        fill=WARNA_KARTU["putih"],
        outline=M,
        width=3,
    )
    draw.text((x0 + 176, y3 + 10), nomor, font=_font_kartu(False, 30), fill=WARNA_KARTU["ink"])
    # Member since (kanan nomor), kalau datanya ada.
    joined = getattr(member, "joined_at", None)
    if joined is not None:
        try:
            tgl = joined.strftime("%Y/%m/%d")
        except Exception:
            tgl = ""
        if tgl:
            draw.text((890, 622), "MEMBER SINCE", font=_font_kartu(True, 22), fill=WARNA_KARTU["abu"])
            draw.text((890, 648), tgl, font=_font_kartu(False, 28), fill=WARNA_KARTU["ink"])

    # Footer.
    kaki = "THIS CARD CONFIRMS THAT THE INDIVIDUAL IS A LISTENER OF ATHENIA"
    f_kaki = _font_kartu(False, 20)
    draw.text(
        ((W - draw.textlength(kaki, font=f_kaki)) / 2, 708),
        kaki,
        font=f_kaki,
        fill=WARNA_KARTU["abu"],
    )

    buf = io.BytesIO()
    kartu.save(buf, "JPEG", quality=92)
    return buf.getvalue()


@bot.tree.command(name="musiccard", description="Buat music card JPG (nama + lagu favorit + foto profil Discord)")
@app_commands.describe(
    nama="Nama yang tampil di kartu",
    lagu="Judul lagu favorit",
    artis="Artis lagu (opsional)",
    untuk="Buat kartu untuk member lain (opsional)",
)
async def musiccard(
    interaction: discord.Interaction,
    nama: str,
    lagu: str,
    artis: str | None = None,
    untuk: discord.Member | None = None,
):
    if not PIL_OK:
        await interaction.response.send_message(
            "⚠️ Fitur music card belum tersedia di server bot ini.", ephemeral=True
        )
        return
    await interaction.response.defer()
    target = untuk or interaction.user
    avatar_img = await _ambil_avatar(target)
    try:
        jpg = render_music_card(nama, lagu, artis, target, avatar_img)
    except Exception as e:
        print(f"[musiccard] gagal render: {e}")
        traceback.print_exc()
        await interaction.followup.send(
            "⚠️ Gagal membuat music card, coba lagi ya~", ephemeral=True
        )
        return
    nama_file = (
        "music-card-"
        + re.sub(r"[^A-Za-z0-9_-]+", "-", nama.strip().lower() or "card")[:40]
        + ".jpg"
    )
    keterangan = f"🎵 Music card untuk **{nama}** — lagu favorit: **{lagu}**"
    if artis:
        keterangan += f" ({artis})"
    await interaction.followup.send(
        keterangan + "~",
        file=discord.File(io.BytesIO(jpg), filename=nama_file),
    )


# ---------- Ngomong (TTS suara wanita) ----------
# Suara utama: Microsoft Edge TTS, suara wanita Indonesia
# id-ID-GadisNeural (lebih natural daripada Google Translate TTS).
# Prosodi pilihan pengguna (varian B, "wanita usia 20-25 tahun"):
# pitch +25Hz (~+12% dari nada dasar Gadis, lebih muda/cerah) dan
# rate +5% (sedikit lebih cepat). Catatan: edge-tts hanya menerima
# pitch dalam Hz (mis. "+25Hz"), bukan persen.
# Intonasi mengikuti tanda baca secara alami karena GadisNeural adalah
# suara neural — modelnya menaikkan nada di kalimat tanya (?),
# memberi penekanan di seru (!), menurunkan nada di titik (.), dan
# jeda di koma (,). Tag SSML seperti <break> TIDAK bisa disisipkan
# (edge-tts meng-escape semua tag jadi teks biasa), jadi intonasi
# dijamin lewat teksnya sendiri: _rapikan_teks_tts merapikan tanda
# baca (tanda seru/tanya berulang diciutkan, baris baru jadi spasi,
# kalimat terakhir dipastikan diakhiri tanda baca) supaya model
# mendapat isyarat intonasi yang jelas.
# edge-tts menghasilkan file MP3 lokal, lalu file itu disajikan lewat
# server HTTP kecil di bot ini supaya Lavalink bisa memutarnya
# (Lavalink hanya bisa memutar dari URL). Alamat server diambil dari
# RAILWAY_PRIVATE_DOMAIN (jaringan privat Railway antar service) atau
# TTS_BASE_URL kalau diisi manual. Kalau edge-tts gagal (mis. layanan
# Microsoft tidak terjangkau), fallback ke Google Translate TTS
# per potong seperti sebelumnya — jadi bot tetap ngomong.
TTS_MAKS_KARAKTER = 500
TTS_POTONG = 180
TTS_VOICE = "id-ID-GadisNeural"
TTS_PITCH = "+25Hz"
TTS_RATE = "+5%"
TTS_DIR = os.getenv("TTS_DIR", "tts_cache")
TTS_PORT = int(os.getenv("TTS_PORT", "8080"))


def _rapikan_teks_tts(teks: str) -> str:
    """Rapikan teks supaya model neural mendapat isyarat intonasi
    yang jelas dari tanda baca: baris baru jadi spasi, spasi ganda
    diciutkan, tanda seru/tanya berulang diciutkan jadi satu
    (supaya tidak over-ekspresif), dan kalimat terakhir dipastikan
    diakhiri tanda baca (., !, ?, ... atau …) supaya nadanya turun
    dengan benar di akhir."""
    teks = re.sub(r"\s+", " ", teks.replace("\n", " ")).strip()
    teks = re.sub(r"!{2,}", "!", teks)
    teks = re.sub(r"\?{2,}", "?", teks)
    if teks and teks[-1] not in ".!?…":
        teks += "."
    return teks


def _tts_base_url() -> str:
    base = os.getenv("TTS_BASE_URL")
    if base:
        return base.rstrip("/")
    domain = os.getenv("RAILWAY_PRIVATE_DOMAIN")
    if domain:
        return f"http://{domain}:{TTS_PORT}"
    return f"http://127.0.0.1:{TTS_PORT}"


def _hapus_file_tts(path: str | None):
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception as e:
        print(f"[tts] gagal hapus {path}: {e}")


async def _jalankan_server_tts():
    """Server HTTP kecil untuk file TTS, supaya Lavalink bisa memutarnya."""
    os.makedirs(TTS_DIR, exist_ok=True)
    app = web.Application()
    app.router.add_static("/tts/", TTS_DIR, show_index=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", TTS_PORT)
    await site.start()
    print(f"[tts] server file TTS jalan di :{TTS_PORT} (base {_tts_base_url()})")


@tasks.loop(minutes=5)
async def _bersihkan_tts():
    """Hapus file TTS yang sudah berumur >10 menit (pengaman kalau ada
    file yang tidak terhapus saat track selesai)."""
    try:
        kini = time.time()
        for nama in os.listdir(TTS_DIR):
            path = os.path.join(TTS_DIR, nama)
            if os.path.isfile(path) and kini - os.path.getmtime(path) > 600:
                os.remove(path)
    except Exception as e:
        print(f"[tts] gagal bersih-bersih: {e}")


async def _buat_track_tts(teks: str, requester_id: int) -> list:
    """Buat track TTS untuk teks. Coba edge-tts (GadisNeural) dulu;
    kalau gagal, fallback ke Google Translate TTS per potong."""
    if EDGE_TTS_OK:
        nama_file = f"{uuid.uuid4().hex}.mp3"
        path = os.path.join(TTS_DIR, nama_file)
        try:
            os.makedirs(TTS_DIR, exist_ok=True)
            await edge_tts.Communicate(
                _rapikan_teks_tts(teks), TTS_VOICE, pitch=TTS_PITCH, rate=TTS_RATE
            ).save(path)
            url = f"{_tts_base_url()}/tts/{nama_file}"
            daftar = await cari_track(url)
            if daftar:
                t = daftar[0]
                isi_extras(
                    t,
                    requester_id=requester_id,
                    judul=f"🔊 Ngomong: {teks[:60]}",
                    artis="ATHENIA (TTS)",
                    sumber="tts",
                    is_tts=True,
                )
                t.extras.tts_file = path
                return [t]
            print("[ngomong] Lavalink tidak bisa memuat file TTS lokal, fallback ke Google")
            _hapus_file_tts(path)
        except Exception as e:
            print(f"[ngomong] edge-tts gagal: {e}")
            _hapus_file_tts(path)
    # Fallback: Google Translate TTS per potong.
    tracks = []
    for pot in _bagi_teks_tts(_rapikan_teks_tts(teks)):
        try:
            daftar = await cari_track(_url_tts(pot))
        except Exception:
            continue
        if not daftar:
            continue
        t = daftar[0]
        isi_extras(
            t,
            requester_id=requester_id,
            judul=f"🔊 Ngomong: {pot[:60]}",
            artis="ATHENIA (TTS)",
            sumber="tts",
            is_tts=True,
        )
        tracks.append(t)
    return tracks


def _url_tts(teks: str) -> str:
    q = urllib.parse.quote_plus(teks)
    return f"https://translate.google.com/translate_tts?ie=UTF-8&tl=id&client=tw-ob&q={q}"


def _bagi_teks_tts(teks: str, maks: int = TTS_POTONG) -> list[str]:
    """Bagi teks jadi potongan <= maks karakter, di batas kalimat/kata."""
    kalimat = re.split(r"(?<=[.!?])\s+", teks.strip())
    potongan: list[str] = []
    kini = ""

    def _tambah_kata(kata: str):
        nonlocal kini
        # Kata yang lebih panjang dari batas dipotong paksa.
        while len(kata) > maks:
            potongan.append(kata[:maks])
            kata = kata[maks:]
        coba = (kini + " " + kata).strip()
        if len(coba) <= maks:
            kini = coba
        else:
            if kini:
                potongan.append(kini)
            kini = kata

    for k in kalimat:
        if not k:
            continue
        if len(k) > maks:
            if kini:
                potongan.append(kini)
                kini = ""
            for kata in k.split():
                _tambah_kata(kata)
            continue
        coba = (kini + " " + k).strip()
        if len(coba) <= maks:
            kini = coba
        else:
            if kini:
                potongan.append(kini)
            kini = k
    if kini:
        potongan.append(kini)
    return potongan


async def _keluar_setelah_tts(guild: discord.Guild):
    """Keluar dari voice setelah /ngomong selesai — hanya kalau bot
    memang join khusus untuk TTS (tidak ada musik yang dimainkan).
    Menunggu sampai tidak ada suara/antrean selama 3 detik berturut
    turut, supaya jeda antar potongan tidak dikira selesai."""
    state = get_state(guild.id)
    diam = 0
    for _ in range(180):  # maks. 3 menit menunggu
        await asyncio.sleep(1)
        if not state.tts_saja:
            return
        player = get_player(guild)
        if not player or not player.connected:
            return
        if (
            state.tts_dimainkan
            and not player.playing
            and not player.paused
            and len(player.queue) == 0
        ):
            diam += 1
            if diam >= 3:
                try:
                    await player.disconnect()
                except Exception as e:
                    print(f"[ngomong] gagal disconnect setelah TTS: {e}")
                state.tts_saja = False
                state.tts_dimainkan = False
                return
        else:
            diam = 0


@bot.tree.command(name="ngomong", description="Bot ngomong di voice channel (suara wanita, dari teks yang kamu ketik)")
@app_commands.describe(teks="Teks yang dibacakan bot (maks. 500 karakter)")
async def ngomong(interaction: discord.Interaction, teks: str):
    teks = " ".join(teks.split())
    if not teks:
        await interaction.response.send_message(
            "Teksnya tidak boleh kosong ya~", ephemeral=True
        )
        return
    if len(teks) > TTS_MAKS_KARAKTER:
        await interaction.response.send_message(
            f"Teksnya maksimal {TTS_MAKS_KARAKTER} karakter ya~ (punyamu {len(teks)})",
            ephemeral=True,
        )
        return
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut ngomong~ 🎤",
            ephemeral=True,
        )
        return
    await interaction.response.defer()
    if not wavelink.Pool.nodes:
        await interaction.followup.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return
    player = await pastikan_player(interaction)
    if not player:
        return
    state = get_state(interaction.guild_id)
    # Kalau lagi tidak ada musik, bot join khusus untuk ngomong dan
    # keluar sendiri setelah selesai.
    tts_saja = not (player.playing or player.paused or len(player.queue) > 0)
    state.tts_saja = tts_saja
    state.tts_dimainkan = False
    tracks = await _buat_track_tts(teks, interaction.user.id)
    if not tracks:
        await interaction.followup.send("⚠️ Gagal membuat suara, coba lagi ya~")
        return
    if player.playing or player.paused:
        # Lagu sedang jalan: ngomong setelah lagu ini selesai.
        for i, t in enumerate(tracks):
            player.queue.put_at(i, t)
        await interaction.followup.send(
            f"🔊 Oke, aku ngomong setelah lagu ini selesai: \"{teks[:100]}\""
        )
    else:
        await player.play(tracks[0])
        for i, t in enumerate(tracks[1:]):
            player.queue.put_at(i, t)
        await interaction.followup.send(f"🔊 \"{teks[:100]}\"")
    if tts_saja:
        asyncio.create_task(_keluar_setelah_tts(interaction.guild))


@bot.tree.command(name="testsuara", description="Putar nada tes (beep) untuk cek suara bot")
async def testsuara(interaction: discord.Interaction):
    """Nada tes: beep singkat dari URL publik, diputar lewat Lavalink —
    tanpa pencarian lagu. Kalau beep ini terdengar, jalur suara bot
    (Lavalink → voice) sudah benar; kalau tidak, masalahnya ada di
    transmisi / aplikasi Discord pengguna, bukan di lagu."""
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut~ 🎤", ephemeral=True
        )
        return
    await interaction.response.defer()
    if not wavelink.Pool.nodes:
        await interaction.followup.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return
    player = await pastikan_player(interaction)
    if not player:
        return
    if player.playing or player.paused:
        await interaction.followup.send(
            "Lagu sedang jalan — /stop dulu, baru /testsuara ya~", ephemeral=True
        )
        return
    try:
        daftar = await cari_track(BEEP_URL)
    except Exception as e:
        print(f"[testsuara] gagal cari beep: {e}")
        await interaction.followup.send("⚠️ Gagal memuat nada tes.")
        return
    if not daftar:
        await interaction.followup.send("⚠️ Nada tes tidak ketemu.")
        return
    tone = daftar[0]
    isi_extras(tone, requester_id=interaction.user.id, judul="Nada Tes", sumber="http", is_test=True)
    await player.play(tone)
    await interaction.followup.send("🔔 Nada tes (beep) diputar — dengarkan baik-baik!")


# ---------- Playlist: nama custom, lagu bisa ditumpuk ----------
playlist_group = app_commands.Group(
    name="playlist", description="Kelola playlist musik (nama bebas, lagu bisa ditumpuk)"
)


@playlist_group.command(name="buat", description="Buat playlist baru dengan nama sendiri")
@app_commands.describe(nama="Nama playlist, mis. Chill Malam")
async def playlist_buat(interaction: discord.Interaction, nama: str):
    nama = nama.strip()
    if not nama:
        await interaction.response.send_message(
            "Namanya tidak boleh kosong ya~", ephemeral=True
        )
        return
    if len(nama) > 50:
        await interaction.response.send_message(
            "Nama playlist maksimal 50 karakter ya~", ephemeral=True
        )
        return
    daftar = playlist_server(interaction.guild_id)
    ada, _ = cari_playlist(interaction.guild_id, nama)
    if ada:
        await interaction.response.send_message(
            f"Playlist **{ada}** sudah ada. Pakai nama lain ya~", ephemeral=True
        )
        return
    if len(daftar) >= BATAS_PLAYLIST_SERVER:
        await interaction.response.send_message(
            f"Server ini sudah punya {BATAS_PLAYLIST_SERVER} playlist (maksimal). "
            "Hapus dulu yang tidak dipakai ya~",
            ephemeral=True,
        )
        return
    daftar[nama] = {"dibuat_oleh": interaction.user.id, "lagu": []}
    simpan_playlist()
    await interaction.response.send_message(
        f"✅ Playlist **{nama}** dibuat! Tambah lagu dengan "
        f"`/playlist tambah {nama} <judul/link>`~"
    )


@playlist_group.command(name="tambah", description="Tambah lagu ke playlist")
@app_commands.describe(
    nama="Nama playlist",
    lagu="Judul lagu, link YouTube, atau link Spotify (track/playlist/album)",
)
async def playlist_tambah(interaction: discord.Interaction, nama: str, lagu: str):
    nama_asli, data = cari_playlist(interaction.guild_id, nama)
    if not data:
        await interaction.response.send_message(
            f"Playlist **{nama}** tidak ketemu. Buat dulu dengan "
            f"`/playlist buat {nama}` ya~",
            ephemeral=True,
        )
        return
    if len(data["lagu"]) >= BATAS_LAGU_PLAYLIST:
        await interaction.response.send_message(
            f"Playlist **{nama_asli}** sudah penuh ({BATAS_LAGU_PLAYLIST} lagu).",
            ephemeral=True,
        )
        return
    await interaction.response.defer()
    # Resolve masukan seperti /play: link Spotify dibaca infonya dulu,
    # sisanya (judul / link YouTube) dicari langsung lewat Lavalink.
    info_lagu: list[dict] = []
    m = SPOTIFY_RE.search(lagu)
    if m:
        if not SPOTIFY_OK:
            await interaction.followup.send(
                "Link Spotify butuh kredensial API Spotify dulu~ (lihat /music)",
                ephemeral=True,
            )
            return
        info_sp = await ambil_spotify(m.group(1), m.group(2))
        if not info_sp:
            await interaction.followup.send(
                "Hmm, link Spotify-nya tidak bisa dibaca. Coba link lain ya."
            )
            return
        hasil = await cari_banyak([x["query"] for x in info_sp])
        for info, t in zip(info_sp, hasil):
            if not t:
                continue
            d = info_track(t)
            info_lagu.append({
                "query": info["query"],
                "judul": info["judul"],
                "artis": info["artis"],
                "durasi": d["durasi"],
                "url": info["url"],
            })
    else:
        daftar = await cari_track(lagu)
        if not daftar:
            await interaction.followup.send(
                f"Tidak ketemu audio untuk \"{lagu}\" — coba judul/link lain ya~"
            )
            return
        d = info_track(daftar[0])
        info_lagu.append({
            "query": lagu,
            "judul": d["judul"],
            "artis": d["artis"],
            "durasi": d["durasi"],
            "url": d["url"],
        })
    if not info_lagu:
        await interaction.followup.send(
            "Tidak ketemu audio untuk lagu itu — Lavalink tidak merespons. "
            "Coba lagi sebentar ya~"
        )
        return
    # Jangan lewati batas playlist (link Spotify playlist/album bisa banyak).
    sisa = BATAS_LAGU_PLAYLIST - len(data["lagu"])
    info_lagu = info_lagu[:sisa]
    data["lagu"].extend(info_lagu)
    simpan_playlist()
    if len(info_lagu) == 1:
        satu = info_lagu[0]
        await interaction.followup.send(
            f"✅ **{satu['judul']}** — {satu['artis']} ditambahkan ke playlist "
            f"**{nama_asli}** (lagu ke-{len(data['lagu'])})."
        )
    else:
        await interaction.followup.send(
            f"✅ {len(info_lagu)} lagu ditambahkan ke playlist **{nama_asli}** "
            f"(sekarang {len(data['lagu'])} lagu)."
        )


@playlist_group.command(name="putar", description="Putar semua lagu di playlist")
@app_commands.describe(nama="Nama playlist")
async def playlist_putar(interaction: discord.Interaction, nama: str):
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut~ 🎤", ephemeral=True
        )
        return
    nama_asli, data = cari_playlist(interaction.guild_id, nama)
    if not data:
        await interaction.response.send_message(
            f"Playlist **{nama}** tidak ketemu. Lihat daftarnya dengan "
            "`/playlist daftar` ya~",
            ephemeral=True,
        )
        return
    if not data["lagu"]:
        await interaction.response.send_message(
            f"Playlist **{nama_asli}** masih kosong. Tambah lagu dulu dengan "
            f"`/playlist tambah {nama_asli} <judul/link>`~",
            ephemeral=True,
        )
        return
    await interaction.response.defer()
    if not wavelink.Pool.nodes:
        await interaction.followup.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return
    player = await pastikan_player(interaction)
    if not player:
        return
    requester_id = interaction.user.id
    hasil = await cari_banyak([lagu["query"] for lagu in data["lagu"]])
    tracks: list[wavelink.Playable] = []
    for lagu, t in zip(data["lagu"], hasil):
        if not t:
            continue
        isi_extras(
            t, requester_id=requester_id, judul=lagu["judul"],
            artis=lagu["artis"], sumber="playlist", url=lagu["url"],
        )
        tracks.append(t)
    if not tracks:
        await interaction.followup.send(
            "Tidak ketemu audio untuk lagu-lagu di playlist ini — Lavalink "
            "tidak merespons. Coba lagi sebentar ya~"
        )
        return
    was_playing = player.playing or player.paused
    player.queue.put(tracks)
    if not was_playing and len(player.queue) > 0:
        pertama = player.queue.get()
        await player.play(pertama)
    gagal = len(data["lagu"]) - len(tracks)
    tambahan = f" ({gagal} lagu tidak ketemu)" if gagal else ""
    await interaction.followup.send(
        f"🎵 Memutar playlist **{nama_asli}** — {len(tracks)} lagu~{tambahan}"
    )


@playlist_group.command(name="lihat", description="Lihat isi playlist")
@app_commands.describe(nama="Nama playlist")
async def playlist_lihat(interaction: discord.Interaction, nama: str):
    nama_asli, data = cari_playlist(interaction.guild_id, nama)
    if not data:
        await interaction.response.send_message(
            f"Playlist **{nama}** tidak ketemu. Lihat daftarnya dengan "
            "`/playlist daftar` ya~",
            ephemeral=True,
        )
        return
    garis = "────────────────────"
    baris = [garis, f"🎵 {nama_asli} — {len(data['lagu'])} lagu", ""]
    if data["lagu"]:
        for i, lagu in enumerate(data["lagu"], start=1):
            dur = format_durasi(lagu.get("durasi") or 0)
            if lagu.get("artis"):
                baris.append(f"{i}. {lagu['judul']} — {lagu['artis']} ({dur})")
            else:
                baris.append(f"{i}. {lagu['judul']} ({dur})")
    else:
        baris.append("Belum ada lagu — tambah dengan /playlist tambah")
    baris.append(garis)
    embed = discord.Embed(
        title="PLAYLIST",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 200, 0),
    )
    embed.set_footer(text="ATHENIA • /playlist putar untuk memutar")
    await interaction.response.send_message(embed=embed)


@playlist_group.command(name="daftar", description="Lihat semua playlist di server ini")
async def playlist_daftar(interaction: discord.Interaction):
    daftar = playlist_server(interaction.guild_id)
    garis = "────────────────────"
    baris = [garis]
    if daftar:
        for nama_asli, data in daftar.items():
            baris.append(f"🎵 {nama_asli} — {len(data['lagu'])} lagu")
    else:
        baris.append("Belum ada playlist di server ini.")
        baris.append("Buat dengan /playlist buat <nama>")
    baris.append(garis)
    embed = discord.Embed(
        title="DAFTAR PLAYLIST",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 200, 0),
    )
    embed.set_footer(text="ATHENIA • /playlist buat untuk membuat playlist")
    await interaction.response.send_message(embed=embed)


@playlist_group.command(name="hapus", description="Hapus playlist")
@app_commands.describe(nama="Nama playlist")
async def playlist_hapus(interaction: discord.Interaction, nama: str):
    nama_asli, data = cari_playlist(interaction.guild_id, nama)
    if not data:
        await interaction.response.send_message(
            f"Playlist **{nama}** tidak ketemu.", ephemeral=True
        )
        return
    del playlist_server(interaction.guild_id)[nama_asli]
    simpan_playlist()
    await interaction.response.send_message(
        f"🗑️ Playlist **{nama_asli}** dihapus."
    )


@playlist_group.command(name="hapuslagu", description="Hapus satu lagu dari playlist")
@app_commands.describe(
    nama="Nama playlist",
    nomor="Nomor lagu (lihat /playlist lihat)",
)
async def playlist_hapuslagu(
    interaction: discord.Interaction, nama: str, nomor: int
):
    nama_asli, data = cari_playlist(interaction.guild_id, nama)
    if not data:
        await interaction.response.send_message(
            f"Playlist **{nama}** tidak ketemu.", ephemeral=True
        )
        return
    if nomor < 1 or nomor > len(data["lagu"]):
        await interaction.response.send_message(
            f"Nomor lagu tidak valid — playlist **{nama_asli}** punya "
            f"{len(data['lagu'])} lagu.",
            ephemeral=True,
        )
        return
    lagu = data["lagu"].pop(nomor - 1)
    simpan_playlist()
    await interaction.response.send_message(
        f"🗑️ **{lagu['judul']}** dihapus dari playlist **{nama_asli}**."
    )


# ---------- Server Stats (channel statistik auto-update) ----------
# Channel voice di kategori "📊 SERVER STATS" paling atas, namanya
# menampilkan angka (mis. "👥 Members: 2") dan diperbarui otomatis
# saat member masuk/keluar, channel dibuat/dihapus, role berubah,
# orang masuk/keluar voice, dan setiap 5 menit (sinkronisasi
# berkala). Sumber kebenarannya adalah channel itu sendiri — bot
# menemukannya dari nama kategori dan awalan nama channel — jadi
# tetap jalan walau file bot hilang saat redeploy. Perlu izin
# Manage Channels di server.
NAMA_KATEGORI_STAT = "📊 SERVER STATS"

# stat -> (awalan nama channel, label untuk pesan)
STAT_DEFS = {
    "anggota": ("👥 Members: ", "Anggota"),
    "channel": ("📊 Channels: ", "Channel"),
    "teks": ("💬 Text Channels: ", "Channel teks"),
    "voice": ("🔊 Voice Channels: ", "Channel voice"),
    "role": ("🎭 Roles: ", "Role"),
    "emoji": ("😀 Emojis: ", "Emoji"),
    "boost": ("🚀 Boosts: ", "Boost"),
    "di_voice": ("🎙️ In Voice: ", "Sedang di voice"),
}
STAT_DEFAULT = ["anggota", "channel", "role"]
# Jeda minimal antar ganti nama channel yang sama (batas rate limit Discord).
STAT_JEDA_DETIK = 60
_stat_terakhir_diubah: dict[int, float] = {}


def _kategori_stat(guild):
    for kat in guild.categories:
        if kat.name == NAMA_KATEGORI_STAT:
            return kat
    return None


def _channel_stat(guild, stat):
    kat = _kategori_stat(guild)
    if not kat:
        return None
    awalan = STAT_DEFS[stat][0]
    for ch in kat.channels:
        if ch.name.startswith(awalan):
            return ch
    return None


def _hitung_stat(guild, stat):
    kat = _kategori_stat(guild)
    id_stat = kat.id if kat else None

    def bukan_stat(ch):
        return getattr(ch, "category_id", None) != id_stat

    if stat == "anggota":
        return guild.member_count
    if stat == "channel":
        return (
            sum(1 for c in guild.text_channels if bukan_stat(c))
            + sum(1 for c in guild.voice_channels if bukan_stat(c))
            + sum(1 for c in guild.stage_channels if bukan_stat(c))
            + sum(1 for c in getattr(guild, "forum_channels", []) if bukan_stat(c))
        )
    if stat == "teks":
        return sum(1 for c in guild.text_channels if bukan_stat(c))
    if stat == "voice":
        return sum(1 for c in guild.voice_channels if bukan_stat(c))
    if stat == "role":
        return len(guild.roles)
    if stat == "emoji":
        return len(guild.emojis)
    if stat == "boost":
        return guild.premium_subscription_count or 0
    if stat == "di_voice":
        return sum(len(c.members) for c in guild.voice_channels if bukan_stat(c))
    return 0


async def update_server_stats(guild):
    """Perbarui nama semua channel statistik di server ini.
    Hanya ganti nama kalau angkanya berubah, dan beri jeda antar
    ganti nama channel yang sama (rate limit Discord)."""
    kat = _kategori_stat(guild)
    if not kat:
        return
    for stat in list(STAT_DEFS):
        ch = _channel_stat(guild, stat)
        if not ch:
            continue
        nilai = _hitung_stat(guild, stat)
        nama_baru = f"{STAT_DEFS[stat][0]}{nilai}"
        if ch.name == nama_baru:
            continue
        kini = time.time()
        if kini - _stat_terakhir_diubah.get(ch.id, 0) < STAT_JEDA_DETIK:
            continue
        try:
            await ch.edit(name=nama_baru)
            _stat_terakhir_diubah[ch.id] = time.time()
        except Exception as e:
            print(f"[serverstats] gagal update {stat} di {guild.id}: {e}")


@tasks.loop(minutes=5)
async def _sinkron_stat():
    """Sinkronisasi berkala — memastikan angka tetap benar walau ada
    event yang terlewat atau rename yang tertahan jeda rate limit."""
    for guild in bot.guilds:
        try:
            await update_server_stats(guild)
        except Exception as e:
            print(f"[serverstats] gagal sinkron {guild.id}: {e}")


@bot.event
async def on_member_join(member):
    await update_server_stats(member.guild)


@bot.event
async def on_member_remove(member):
    await update_server_stats(member.guild)


@bot.event
async def on_guild_channel_create(channel):
    await update_server_stats(channel.guild)


@bot.event
async def on_guild_channel_delete(channel):
    await update_server_stats(channel.guild)


@bot.event
async def on_guild_role_create(role):
    await update_server_stats(role.guild)


@bot.event
async def on_guild_role_delete(role):
    await update_server_stats(role.guild)


@bot.event
async def on_guild_update(before, after):
    await update_server_stats(after)


@bot.event
async def on_voice_state_update(member, before, after):
    # Hanya kalau benar-benar pindah/masuk/keluar voice (bukan mute/unmute).
    if before.channel is after.channel:
        return
    await update_server_stats(member.guild)


serverstats_group = app_commands.Group(
    name="serverstats", description="Statistik server sebagai channel (auto-update)"
)

STAT_CHOICES = [
    app_commands.Choice(name="Anggota (total member)", value="anggota"),
    app_commands.Choice(name="Channel (total)", value="channel"),
    app_commands.Choice(name="Channel teks", value="teks"),
    app_commands.Choice(name="Channel voice", value="voice"),
    app_commands.Choice(name="Role", value="role"),
    app_commands.Choice(name="Emoji", value="emoji"),
    app_commands.Choice(name="Boost", value="boost"),
    app_commands.Choice(name="Sedang di voice", value="di_voice"),
]


@serverstats_group.command(name="setup", description="Buat channel statistik server (auto-update) di paling atas")
async def serverstats_setup(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Perintah ini hanya bisa dipakai di dalam server~", ephemeral=True
        )
        return
    if not guild.me.guild_permissions.manage_channels:
        await interaction.response.send_message(
            "Aku butuh izin **Manage Channels** di server ini untuk membuat channel statistik. "
            "Minta owner/admin untuk mengaktifkan izin itu di role ATHENIA ya~",
            ephemeral=True,
        )
        return
    await interaction.response.defer()
    kat = _kategori_stat(guild)
    if kat is None:
        try:
            kat = await guild.create_category(NAMA_KATEGORI_STAT, position=0)
        except discord.Forbidden:
            await interaction.followup.send(
                "Aku tidak punya izin membuat kategori di server ini~", ephemeral=True
            )
            return
        except Exception as e:
            await interaction.followup.send(
                f"Gagal membuat kategori statistik: {e}", ephemeral=True
            )
            return
    dibuat = []
    for stat in STAT_DEFAULT:
        if _channel_stat(guild, stat):
            continue
        try:
            ch = await guild.create_voice_channel(
                f"{STAT_DEFS[stat][0]}{_hitung_stat(guild, stat)}",
                category=kat,
                overwrites={guild.default_role: discord.PermissionOverwrite(connect=False)},
            )
            dibuat.append(ch.name)
        except Exception as e:
            print(f"[serverstats] gagal buat {stat}: {e}")
    await update_server_stats(guild)
    if dibuat:
        await interaction.followup.send(
            "✅ Channel statistik dibuat di paling atas:\n"
            + "\n".join(f"• {n}" for n in dibuat)
            + "\nAngkanya update otomatis saat ada member masuk/keluar, channel/role berubah. "
            "Tambah stat lain dengan `/serverstats tambah <stat>`~"
        )
    else:
        await interaction.followup.send(
            "Channel statistik sudah ada semua~ Lihat dengan `/serverstats daftar`."
        )


@serverstats_group.command(name="tambah", description="Tambah satu statistik ke channel statistik")
@app_commands.describe(stat="Statistik yang mau ditampilkan")
@app_commands.choices(stat=STAT_CHOICES)
async def serverstats_tambah(interaction: discord.Interaction, stat: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Perintah ini hanya bisa dipakai di dalam server~", ephemeral=True
        )
        return
    kat = _kategori_stat(guild)
    if kat is None:
        await interaction.response.send_message(
            "Belum ada channel statistik — jalankan `/serverstats setup` dulu ya~",
            ephemeral=True,
        )
        return
    if not guild.me.guild_permissions.manage_channels:
        await interaction.response.send_message(
            "Aku butuh izin **Manage Channels** di server ini~", ephemeral=True
        )
        return
    ada = _channel_stat(guild, stat)
    if ada:
        await interaction.response.send_message(
            f"Statistik **{STAT_DEFS[stat][1]}** sudah ditampilkan ({ada.name})~",
            ephemeral=True,
        )
        return
    try:
        ch = await guild.create_voice_channel(
            f"{STAT_DEFS[stat][0]}{_hitung_stat(guild, stat)}",
            category=kat,
            overwrites={guild.default_role: discord.PermissionOverwrite(connect=False)},
        )
    except Exception as e:
        await interaction.response.send_message(
            f"Gagal membuat channel statistik: {e}", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"✅ Statistik **{STAT_DEFS[stat][1]}** ditambahkan: {ch.name}~"
    )


@serverstats_group.command(name="hapus", description="Hapus satu statistik dari channel statistik")
@app_commands.describe(stat="Statistik yang mau dihapus")
@app_commands.choices(stat=STAT_CHOICES)
async def serverstats_hapus(interaction: discord.Interaction, stat: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Perintah ini hanya bisa dipakai di dalam server~", ephemeral=True
        )
        return
    ch = _channel_stat(guild, stat)
    if not ch:
        await interaction.response.send_message(
            f"Statistik **{STAT_DEFS[stat][1]}** tidak sedang ditampilkan~",
            ephemeral=True,
        )
        return
    kat = _kategori_stat(guild)
    try:
        await ch.delete()
    except Exception as e:
        await interaction.response.send_message(
            f"Gagal menghapus channel statistik: {e}", ephemeral=True
        )
        return
    # Kalau tidak ada lagi channel statistik, hapus kategorinya juga.
    if kat is not None and not kat.channels:
        try:
            await kat.delete()
        except Exception:
            pass
    await interaction.response.send_message(
        f"🗑️ Statistik **{STAT_DEFS[stat][1]}** dihapus~"
    )


@serverstats_group.command(name="daftar", description="Lihat statistik apa saja yang sedang ditampilkan")
async def serverstats_daftar(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Perintah ini hanya bisa dipakai di dalam server~", ephemeral=True
        )
        return
    kat = _kategori_stat(guild)
    if kat is None:
        await interaction.response.send_message(
            "Belum ada channel statistik — jalankan `/serverstats setup` dulu ya~",
            ephemeral=True,
        )
        return
    aktif = []
    for stat in STAT_DEFS:
        ch = _channel_stat(guild, stat)
        if ch:
            aktif.append(f"• {ch.name}")
    if not aktif:
        await interaction.response.send_message(
            "Belum ada statistik yang ditampilkan~", ephemeral=True
        )
        return
    await interaction.response.send_message(
        "📊 Statistik yang sedang ditampilkan:\n" + "\n".join(aktif)
    )


@serverstats_group.command(name="off", description="Hapus semua channel statistik server")
async def serverstats_off(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Perintah ini hanya bisa dipakai di dalam server~", ephemeral=True
        )
        return
    kat = _kategori_stat(guild)
    if kat is None:
        await interaction.response.send_message(
            "Tidak ada channel statistik di server ini~", ephemeral=True
        )
        return
    try:
        for ch in list(kat.channels):
            try:
                await ch.delete()
            except Exception:
                pass
        await kat.delete()
    except Exception as e:
        await interaction.response.send_message(
            f"Gagal menghapus channel statistik: {e}", ephemeral=True
        )
        return
    await interaction.response.send_message(
        "🗑️ Semua channel statistik sudah dihapus~"
    )


bot.tree.add_command(serverstats_group)


bot.tree.add_command(playlist_group)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN belum diisi di .env")
    bot.run(DISCORD_TOKEN)
