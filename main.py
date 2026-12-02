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
#   /leave  - bot keluar dari voice channel
#   /music  - bantuan
#   /help   - bantuan (sama seperti /music)
#   /playlist buat|tambah|putar|lihat|daftar|hapus|hapuslagu - playlist
#             dengan nama sendiri (per server, disimpan di playlists.json)
#
# Env (.env):
#   DISCORD_TOKEN=...            (wajib)
#   SPOTIFY_CLIENT_ID=...        (opsional; hanya fallback kalau halaman embed gagal)
#   SPOTIFY_CLIENT_SECRET=...    (opsional; idem)
#   LAVALINK_HOST=...            (default: lavalink.railway.internal)
#   LAVALINK_PORT=...            (default: 2333)
#   LAVALINK_PASSWORD=...        (default: ashuna-lavalink-pass)
#
# Link Spotify (track/playlist/album) dibaca lewat halaman embed publik
# Spotify (open.spotify.com/embed/...), jadi tidak butuh API maupun Premium.
# Kredensial API di atas hanya dipakai sebagai fallback; sejak 2026 API itu
# menolak kalau pemilik app tidak berlangganan Premium, jadi jangan andalkan.

import asyncio
import json
import os
import random
import re
import time
import traceback
import urllib.parse
from dataclasses import dataclass, field

import aiohttp
import discord
import wavelink
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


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
# slowed = timescale (tempo sedikit lebih lambat, tidak terlalu lambat).
# bassboost = equalizer (frekuensi rendah dinaikkan).
# Efek disimpan per server di GuildState dan digabung jadi satu Filters
# setiap kali diubah, supaya efek yang satu tidak mematikan yang lain.
# Bassboost: 15 band equalizer Lavalink (0 = frekuensi terendah).
GAIN_BASSBOOST = [0.4, 0.35, 0.2, 0.1] + [0.0] * 11
# Slowed: tempo hanya sedikit lebih lambat (speed 0.9 / pitch 0.95).
# Reverb sempat ditambahkan lalu DIHAPUS atas permintaan user (2 Des 2026).
SLOWED_SPEED = 0.9
SLOWED_PITCH = 0.95


async def terapkan_efek(player: wavelink.Player, state: GuildState) -> None:
    """Terapkan semua efek audio yang aktif di server ini ke player."""
    f = wavelink.Filters()
    if state.efek_8d:
        f.rotation.set(rotation_hz=0.2)
    if state.efek_slowed:
        f.timescale.set(speed=SLOWED_SPEED, pitch=SLOWED_PITCH, rate=1.0)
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
        "durasi": (track.length // 1000) if track.length else 0,
        "is_stream": track.is_stream,
    }


def label_sumber(sumber: str) -> str:
    return {
        "spotify": "Spotify 🎧",
        "youtube": "YouTube ▶️",
        "youtube_music": "YouTube Music 🎵",
        "soundcloud": "SoundCloud ☁️",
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
               album=None, thumbnail=None, sumber="search", url=None):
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


async def ambil_spotify_embed(jenis: str, sid: str) -> list[dict]:
    """Baca daftar lagu dari link Spotify lewat halaman embed publik.

    Halaman embed (open.spotify.com/embed/...) memuat daftar lagunya di
    dalam JSON, jadi tidak butuh API Spotify, Client ID/Secret, maupun akun
    Premium. Batasan: playlist memberi maks. ~50 lagu; album hanya lagu
    pertamanya (sisanya dimuat lewat JS di halaman itu).
    """
    url = f"https://open.spotify.com/embed/{jenis}/{sid}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    print(f"[spotify-embed] HTTP {resp.status} untuk {jenis}/{sid}")
                    return []
                html = await resp.text()
    except Exception as e:
        print(f"[spotify-embed] gagal fetch {jenis}/{sid}: {e}")
        return []
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", html, re.S):
        s = m.group(1)
        if '"entity"' not in s:
            continue
        try:
            data = json.loads(s)
            ent = data["props"]["pageProps"]["state"]["data"]["entity"]
        except Exception:
            continue
        if not isinstance(ent, dict) or "type" not in ent:
            continue
        hasil: list[dict] = []
        # Lagu satuan: entity-nya sendiri adalah lagunya.
        if ent.get("type") == "track":
            artis = ", ".join(
                a.get("name", "") for a in ent.get("artists", [])
            ) or "-"
            judul = ent.get("title") or ent.get("name") or "?"
            hasil.append({
                "judul": judul,
                "artis": artis,
                "album": "",
                "durasi": int(ent.get("duration", 0) // 1000),
                "url": f"https://open.spotify.com/track/{sid}",
                "thumbnail": "",
                "query": f"{artis} - {judul}",
            })
            return hasil
        # Playlist / album: daftar lagu ada di trackList.
        cover = ""
        try:
            cover = ent.get("coverArt", {}).get("sources", [{}])[0].get("url", "")
        except Exception:
            cover = ""
        for t in ent.get("trackList") or []:
            artis = (t.get("subtitle") or "-").replace("\xa0", " ")
            artis = re.sub(r"\s*,\s*", ", ", artis).strip() or "-"
            judul = t.get("title", "?")
            uri = t.get("uri", "")
            tid = uri.rsplit(":", 1)[-1] if uri else ""
            hasil.append({
                "judul": judul,
                "artis": artis,
                "album": ent.get("name", "") if ent.get("type") == "album" else "",
                "durasi": int(t.get("duration", 0) // 1000),
                "url": f"https://open.spotify.com/track/{tid}" if tid else "",
                "thumbnail": cover,
                "query": f"{artis} - {judul}",
            })
        return hasil[:100]
    return []


async def ambil_spotify(jenis: str, sid: str) -> list[dict]:
    """Kembalikan daftar info lagu dari link Spotify (track = 1 lagu).

    Coba dulu lewat halaman embed publik (tanpa API, tanpa Premium).
    Kalau embed kosong/gagal, fallback ke Spotify Web API (butuh
    SPOTIFY_CLIENT_ID/SECRET + pemilik app berlangganan Premium).
    """
    hasil = await ambil_spotify_embed(jenis, sid)
    if hasil:
        return hasil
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
            if state.channel_teks:
                try:
                    await state.channel_teks.send(
                        f"⚠️ **{payload.track.title}** gagal dimuat — dilewati ya."
                    )
                except Exception:
                    pass
    # Lagu terakhir habis dan antrean kosong: hapus status voice channel.
    # Kalau masih ada lagu berikutnya, statusnya akan ditimpa oleh
    # on_wavelink_track_start lagu itu.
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
        if isinstance(error, app_commands.MissingPermissions):
            pesan = "⛔ Kamu butuh izin **Manage Channels** untuk memakai perintah ini~"
        elif isinstance(error, app_commands.CheckFailure):
            pesan = "⛔ Kamu tidak punya izin untuk memakai perintah ini~"
        else:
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
        # Link Spotify dibaca lewat halaman embed publik (tanpa API /
        # Premium), jadi tidak perlu cek SPOTIFY_OK di sini.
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


@bot.tree.command(name="slowed", description="Nyalakan/matikan efek slowed (tempo sedikit lebih lambat)")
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
            "👋 `/leave` — Keluar dari voice\n"
            "🎶 `/playlist buat <nama>` — Buat playlist dengan nama sendiri\n"
            "🎶 `/playlist tambah <nama> <judul/link>` — Tambah lagu ke playlist\n"
            "🎶 `/playlist putar <nama>` — Putar semua lagu di playlist\n"
            "🎶 `/playlist lihat <nama>` • `/playlist daftar` — Lihat isi / semua playlist\n"
            "🎶 `/playlist hapus <nama>` • `/playlist hapuslagu <nama> <nomor>` — Hapus\n"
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
        # Link Spotify dibaca lewat halaman embed publik (tanpa API /
        # Premium), jadi tidak perlu cek SPOTIFY_OK di sini.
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


bot.tree.add_command(playlist_group)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN belum diisi di .env")
    bot.run(DISCORD_TOKEN)
