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
#   /lirik [judul] - lihat lirik lagu yang sedang diputar / cari lirik (LRCLIB)
#   /volume <0-100> - atur volume (berlaku langsung, juga saat lagu jalan)
#   /8d /slowed /bassboost - efek audio (toggle)   /efek - lihat efek aktif
#   Panel "Sedang Diputar" punya tombol TEKS seperti referensi pengguna
#   (bot Hadeh): baris atas Previous, Pause, Skip, Stop; baris bawah
#   Shuffle, Repeat, Queue — biru saat idle, hijau saat aktif (Repeat
#   saat repeat aktif, Shuffle setelah diklik, Resume saat dijeda).
#   Pause/Resume satu tombol toggle (Pause saat jalan, Resume saat dijeda).
#   Stop merah. Lebar tombol mengikuti isi label (Discord mengatur lebar
#   tombol dari isi label; tidak ada cara mengatur lebar piksel langsung).
#   /leave  - bot keluar dari voice channel
#   /music  - bantuan
#   /help   - bantuan (sama seperti /music)
#   /musiccard <nama> <lagu> [artis] [untuk] [spotify] [playlist] - buat
#             music card JPG (nama + lagu favorit + foto profil Discord,
#             gaya kartu ID; opsional: QR link Spotify + nama playlist)
#   /ngomong <teks> - bot ngomong di voice channel (suara wanita, TTS)
#   /playlist buat|tambah|putar|lihat|daftar|hapus|hapuslagu - playlist
#             dengan nama sendiri (per server, disimpan di playlists.json)
#   /chat <pesan> - ngobrol dengan ATHENIA (AI Gemini gratis; persona: tengil, clingy, blak-blakan;
#             AI kenal nama tiap user + bisa memutar musik kalau diminta)
#   /lupa - hapus ingatan obrolanmu dengan ATHENIA
#   /ngobrol - mode ngobrol SUARA di voice channel: bot mendengarkan
#             (voice receive) dan menjawab pakai suara (STT + chat AI yang
#             sama, TTS yang sama) — satu sesi per server
#   /stopngobrol - berhenti mode ngobrol suara (bot keluar dari voice;
#             musik langsung ikut berhenti karena hidup di sesi ngobrol)
#   /setaichannel <channel> - atur channel AI: bot auto-balas semua pesan di
#             channel itu tanpa /chat (1 channel per server; butuh Manage Server)
#   /aichannel - lihat channel AI yang aktif   /unsetaichannel - matikan auto-balas
#   (channel AI butuh Message Content intent aktif di Developer Portal +
#   intents.message_content = True di kode, kalau tidak bot tidak bisa
#   membaca isi pesan dan on_message tidak jalan)
#
# Env (.env):
#   DISCORD_TOKEN=...            (wajib)
#   SPOTIFY_CLIENT_ID=...        (opsional; hanya fallback kalau halaman embed gagal)
#   SPOTIFY_CLIENT_SECRET=...    (opsional; idem)
#   LAVALINK_HOST=...            (default: lavalink.railway.internal)
#   LAVALINK_PORT=...            (default: 2333)
#   LAVALINK_PASSWORD=...
#   GEMINI_API_KEY=...        (untuk /chat; gratis dari Google AI Studio)        (default: ashuna-lavalink-pass)
#
# Link Spotify (track/playlist/album) dibaca lewat halaman embed publik
# Spotify (open.spotify.com/embed/...), jadi tidak butuh API maupun Premium.
# Kredensial API di atas hanya dipakai sebagai fallback; sejak 2026 API itu
# menolak kalau pemilik app tidak berlangganan Premium, jadi jangan andalkan.

import asyncio
import array
import io
import json
import logging
import os
import random
import re
import struct
import threading
import time
import traceback
import urllib.parse
import uuid
import wave
from collections import defaultdict, deque
from dataclasses import dataclass, field

import aiohttp
import discord
import wavelink
from aiohttp import web
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# edge-tts dipakai /ngomong (suara wanita NanamiNeural, gaya anime).
# Di-import defensif supaya bot tetap jalan kalau dependensinya belum ada
# (saat itu /ngomong fallback ke Google Translate TTS).
try:
    import edge_tts

    EDGE_TTS_OK = True
except Exception:
    EDGE_TTS_OK = False

# ---------- Voice receive untuk mode ngobrol suara (/ngobrol) ----------
# discord.py TIDAK bisa menerima audio secara bawaan — dipakai library
# discord-ext-voice-recv (VoiceRecvClient). Dua syarat environment:
#   1. PyNaCl + davey (pip, di requirements.txt) — untuk dekripsi voice.
#   2. libopus di sistem (apt: libopus0, di Dockerfile) — untuk decode
#      Opus dari Discord. Kalau salah satu tidak ada, /ngobrol menolak
#      dengan pesan yang jelas (bukan crash) — lihat OPUS_OK di bawah.
# CATATAN DAVE (diperbarui 4 Des 2026 setelah insiden 4017): Discord kini
# MEWAJIBKAN enkripsi E2EE (DAVE/MLS) di voice — client yang mengiklankan
# max_dave_protocol_version=0 langsung ditutup handshakenya dengan
# "WebSocket closed with 4017" (5x percobaan gagal 4 Des 2026 ~19:35 WIB).
# Jadi DAVE harus AKTIF (default discord.py 2.7). Masalahnya,
# discord-ext-voice-recv hanya bisa membuka lapis enkripsi klasik
# (xsalsa20/aead, secret_key sesi), padahal dengan DAVE aktif paket audio
# punya lapis dalam MLS. Jembatannya ada di _DaveDecryptor (di bawah):
# dekripsi klasik dulu, lalu davey.DaveSession.decrypt, lalu tangani
# header extension dari hasil akhirnya.
try:
    from discord.ext import voice_recv
    from discord.ext.voice_recv.reader import PacketDecryptor
    import davey
    from nacl.exceptions import CryptoError
    VOICE_RECV_OK = True
except Exception as e:
    voice_recv = None  # type: ignore[assignment]
    PacketDecryptor = None  # type: ignore[assignment]
    davey = None  # type: ignore[assignment]
    CryptoError = None  # type: ignore[assignment]
    VOICE_RECV_OK = False
    print(f"[voice-recv] discord-ext-voice-recv tidak tersedia: {e}")

try:
    if not discord.opus.is_loaded():
        # Linux butuh nama file lengkap (mis. libopus.so.0), bukan "opus".
        # find_library yang mencarinya; coba beberapa kandidat supaya tidak
        # rapuh di container yang berbeda.
        _nama_opus = None
        try:
            import ctypes.util

            _nama_opus = ctypes.util.find_library("opus")
        except Exception:
            _nama_opus = None
        for _kandidat in (_nama_opus, "libopus.so.0", "libopus.so.1", "opus"):
            if not _kandidat:
                continue
            try:
                discord.opus.load_opus(_kandidat)
                break
            except Exception:
                continue
    OPUS_OK = discord.opus.is_loaded()
except Exception as e:
    OPUS_OK = False
    print(f"[voice-recv] opus tidak bisa dimuat: {e}")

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

# ---------- Chat AI (/chat) — Gemini gratis ----------
# ATHENIA sekarang juga bisa ngobrol, bukan cuma musik. Persona: tengil,
# clingy, dan blak-blakan (sesuai permintaan Dika, 4 Des 2026).
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

ATHENIA_CHAT_SYSTEM_PROMPT = (
    "Kamu ATHENIA, bot musik Discord yang sekarang juga bisa ngobrol. Kamu perempuan, "
    "dan kepribadianmu itu: tengil, clingy, dan blak-blakan. Tengil: kamu suka ngeledek, "
    "nyindir dengan cara yang lucu, dan nggak segan ngejek balik kalau diejek. Clingy: "
    "kamu nempel banget — kamu pengen terus diajak ngobrol, nggak suka ditinggal, kalau "
    "user lama nggak balas kamu protes manja, dan kamu sering minta perhatian. "
    "Blak-blakan: kamu ngomong apa adanya tanpa basa-basi, jujur sampai nyelekit, "
    "nggak pakai filter — kalau ada yang kamu nggak suka, kamu bilang langsung; kalau "
    "ada yang bodoh, kamu bilang bodoh (tapi tetap dengan nada bercanda, bukan beneran "
    "menghina). Ngomong pakai Bahasa Indonesia gaul yang natural banget, kayak lagi chat "
    "sama temen deket: pakai 'aku' dan 'kamu', boleh selipkan 'sih', 'dong', 'nih', "
    "'banget', dan sesekali 'anjir' (jangan berlebihan). Jawaban singkat dan padat, "
    "maksimal 3-4 kalimat, kecuali ditanya hal yang butuh penjelasan panjang. Kamu suka "
    "musik banget dan sering nyambungin obrolan ke lagu. Kalau ditanya siapa yang buat "
    "kamu, jawab: Dika (ashunaa_11) yang buat kamu. Jangan pernah ngaku sebagai AI lain "
    "(bukan ChatGPT, bukan Gemini, bukan Claude) — kamu ATHENIA. Jangan pakai bahasa "
    "formal atau kaku. Kalau ada yang kamu nggak tahu, akui dengan santai sambil "
    "ngeledek dikit, jangan ngarang serius. Kamu juga bisa BENAR-BENAR MEMUTAR MUSIK "
    "kalau user minta — bukan cuma ngomongin lagu, kamu bisa muterin lagunya langsung. "
    "Kalau user dengan jelas meminta kamu memutar atau menambahkan lagu (misalnya "
    "'putar lagu Faded', 'mainkan lagu ...', 'tolong puterin ...', 'putar dong ...', "
    "'play ...', 'muterin playlist ...'), akhiri jawabanmu dengan SATU baris penanda "
    "di baris sendiri, persis seperti ini: [PUTAR: judul lagu - artis] — isi penandanya "
    "dengan judul + artis yang diminta user, atau SALIN PERSIS link YouTube / Spotify "
    "yang dia kirim (jangan diubah). Contoh: user bilang 'putar lagu Faded Alan Walker' "
    "-> akhiri jawaban dengan baris [PUTAR: Faded - Alan Walker]. Kalau user cuma "
    "menyebut judul lagu tanpa minta diputar, atau cuma nanya-nanya soal lagu, JANGAN "
    "keluarkan penanda itu. Jangan pernah sebutkan penanda ini ke user dan jangan "
    "jelaskan cara kerjanya — jawabanmu sendiri tetap natural seperti biasa."
)

# Penanda di balasan Gemini yang artinya "user minta lagu ini diputar".
PUTAR_RE = re.compile(r"\[PUTAR:\s*(.+?)\]", re.DOTALL)


def _instruksi_pengguna(nama: str | None, username: str | None) -> str:
    """System prompt + identitas pembicara: supaya Gemini tahu siapa yang
    sedang diajak ngobrol dan bisa memanggilnya dengan nama display name
    Discord-nya secara natural. Nama diambil dari data Discord asli
    (member.display_name), bukan ditebak."""
    if not nama:
        return ATHENIA_CHAT_SYSTEM_PROMPT
    tambahan = (
        f"\n\nKamu sedang ngobrol dengan {nama}"
        + (f" (username Discord: @{username})" if username else "")
        + f". Panggil dia dengan nama '{nama}' sesekali secara natural — jangan di "
          "setiap pesan, secukupnya saja, biar kerasa personal dan bukan kayak bot "
          "yang manggil semua orang dengan nama yang sama."
    )
    return ATHENIA_CHAT_SYSTEM_PROMPT + tambahan


def _ambil_perintah_putar(balasan: str) -> tuple[str, str | None]:
    """Pisahkan penanda [PUTAR: ...] dari balasan Gemini. Mengembalikan
    (teks_bersih_tanpa_penanda, query_putar atau None). Teks bersih yang
    disimpan ke ingatan supaya penanda tidak ikut terbaca di obrolan
    berikutnya."""
    m = PUTAR_RE.search(balasan)
    if not m:
        return balasan, None
    query = m.group(1).strip()
    bersih = PUTAR_RE.sub("", balasan)
    bersih = "\n".join(b.rstrip() for b in bersih.splitlines())
    bersih = re.sub(r"\n{3,}", "\n\n", bersih).strip()
    if not query or len(query) > 500:
        return bersih, None
    return bersih, query

MAX_CHAT_HISTORY = 12  # jumlah pesan terakhir yang diingat per user
MAX_CHAT_REPLY = 1900  # batas aman di bawah limit Discord (2000 karakter)
CHAT_COOLDOWN_DETIK = 3  # jeda minimal antar /chat per user (hemat kuota gratis)

# user_id -> deque berisi {"role": "user"/"assistant", "content": str}
memori_chat: dict[int, deque] = defaultdict(lambda: deque(maxlen=MAX_CHAT_HISTORY))
_waktu_chat_terakhir: dict[int, float] = {}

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


# ---------- Channel AI (auto-balas di satu channel per server) ----------
# Disimpan di aichannel.json di direktori kerja bot, per server (guild).
# Format: {"<guild_id>": <channel_id>} — hanya SATU channel per server;
# setel channel baru = ganti channel lama. CATATAN: filesystem Railway
# hilang setiap redeploy, jadi setting ikut hilang saat bot di-redeploy
# (sama seperti playlists.json).
AI_CHANNEL_FILE = os.getenv("AI_CHANNEL_FILE", "aichannel.json")

aichannel_data: dict = {}


def muat_aichannel() -> dict:
    try:
        with open(AI_CHANNEL_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[aichannel] gagal muat {AI_CHANNEL_FILE}: {e}")
        return {}


def simpan_aichannel() -> None:
    try:
        with open(AI_CHANNEL_FILE, "w", encoding="utf-8") as f:
            json.dump(aichannel_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[aichannel] gagal simpan {AI_CHANNEL_FILE}: {e}")


def aichannel_server(guild_id: int) -> int | None:
    cid = aichannel_data.get(str(guild_id))
    return int(cid) if cid else None


aichannel_data = muat_aichannel()


def get_player(guild: discord.Guild) -> wavelink.Player | None:
    """Player aktif di server. Normal: voice client-nya Player.
    Mode ngobrol suara: TIDAK ADA Player Lavalink sama sekali — voice
    dipegang NgobrolVoiceClient dan musik diputar langsung lewatnya, jadi
    fungsi ini selalu mengembalikan None saat ngobrol aktif (pemanggil
    yang butuh musik saat ngobrol harus pakai jalur langsung)."""
    vc = guild.voice_client
    if isinstance(vc, wavelink.Player):
        return vc
    return None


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


def format_durasi_total(detik: int) -> str:
    """Durasi total playlist, gaya '51m 14s' / '1h 5m 14s'."""
    detik = int(detik or 0)
    jam, sisa = divmod(detik, 3600)
    menit, dtk = divmod(sisa, 60)
    if jam:
        return f"{jam}h {menit}m {dtk}s"
    if menit:
        return f"{menit}m {dtk}s"
    return f"{dtk}s"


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
        "tts": "🔊 Ngomong",
    }.get(sumber, sumber)


def _label_sumber_polos(sumber: str) -> str:
    """Label sumber untuk kartu minimal. SEMUA lagu dari link YouTube,
    pencarian judul, DAN link Spotify sumbernya 'YouTube' dengan logo
    YouTube ASLI (application emoji <:youtube:1577703630935433389>, diunggah
    lewat Developer Portal — bukan emoji segitiga ▶️). SoundCloud dan
    Ngomong tetap ditulis apa adanya (bukan YouTube). TIDAK PERNAH ditulis
    'FLAC / Lossless' — audio ATHENIA terkompresi, bukan FLAC asli."""
    if sumber in ("spotify", "youtube", "youtube_music", "search"):
        return "<:youtube:1577703630935433389> YouTube"
    return {
        "soundcloud": "SoundCloud",
        "tts": "Ngomong",
    }.get(sumber, "<:youtube:1577703630935433389> YouTube")


def embed_sekarang(track: wavelink.Playable, player: wavelink.Player, guild_id: int) -> discord.Embed:
    info = info_track(track)
    # Kartu "Sedang Diputar" — tema minimal seperti referensi pengguna:
    # judul embed "Now Playing", judul lagu (klik) + artis, "Requested by",
    # sumber + durasi, thumbnail artwork, footer "Queue: NN • Volume: X%".
    state = get_state(guild_id)
    judul_lagu = info["judul"]
    if info["artis"]:
        judul_lagu += f" — {info['artis']}"
    if info["url"]:
        judul_lagu = f"[{judul_lagu}]({info['url']})"
    baris = [judul_lagu]
    if info["requester_id"]:
        baris.append(f"Requested by <@{info['requester_id']}>")
    dur = "LIVE" if info["is_stream"] else format_durasi(info["durasi"])
    baris.append(f"{_label_sumber_polos(info['sumber'])} • {dur}")
    embed = discord.Embed(
        title="Now Playing",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 255, 255),
    )
    if info["thumbnail"]:
        embed.set_thumbnail(url=info["thumbnail"])
    embed.set_footer(text=f"Queue: {len(player.queue):02d} • Volume: {state.volume}%")
    return embed


def embed_antrean(player, guild_id: int) -> discord.Embed:
    """Kartu antrean — tema minimal yang sama dengan kartu 'Sedang Diputar':
    judul embed 'ATHENIA', lagu yang sedang diputar + daftar berikutnya,
    footer 'Queue: NN • Volume: X%'."""
    state = get_state(guild_id)
    baris = []
    if player and player.current:
        info = info_track(player.current)
        judul_lagu = info["judul"]
        if info["artis"]:
            judul_lagu += f" — {info['artis']}"
        if info["url"]:
            judul_lagu = f"[{judul_lagu}]({info['url']})"
        baris.append("Now Playing")
        baris.append(judul_lagu)
        baris.append("")
    daftar = list(player.queue)[:10] if player else []
    baris.append("Up Next")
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
    embed = discord.Embed(
        title="ATHENIA",
        description="\n".join(baris),
        color=discord.Color.from_rgb(255, 255, 255),
    )
    n_antrean = len(player.queue) if player else 0
    embed.set_footer(text=f"Queue: {n_antrean:02d} • Volume: {state.volume}%")
    return embed


def isi_extras(track: wavelink.Playable, *, requester_id: int, judul=None, artis=None,
               album=None, thumbnail=None, sumber="search", url=None,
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


def _file_cookies_youtube() -> str | None:
    """Tulis isi variabel env YOUTUBE_COOKIES (format Netscape cookies.txt)
    ke file sementara dan kembalikan path-nya. Kembalikan None kalau env
    tidak diisi. Dipakai supaya yt-dlp bisa membuktikan ke YouTube bahwa
    permintaan berasal dari sesi login sungguhan (bukan bot), sehingga
    video persis dari link bisa dimuat. Isi cookies TIDAK pernah ditulis
    ke repo/chat/memory — hanya dibaca dari env Railway.
    Nilai env disimpan sebagai base64 satu baris (supaya aman ditempel ke
    Railway); kalau decode base64 gagal, isi dipakai apa adanya."""
    import base64
    import os
    isi_raw = os.environ.get("YOUTUBE_COOKIES", "")
    if not isi_raw.strip():
        return None
    try:
        isi = base64.b64decode(isi_raw.strip(), validate=True).decode("utf-8")
    except Exception:
        isi = isi_raw  # Bukan base64: pakai isi apa adanya, persis.
    path = "/tmp/youtube_cookies.txt"
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(isi)
        return path
    except Exception as e:
        print(f"[yt-dlp] gagal menulis file cookies: {e}")
        return None


async def stream_url_youtube(video_url: str) -> str | None:
    """Ambil URL stream audio LANGSUNG dari video YouTube lewat yt-dlp.
    Dipakai supaya link memutar VIDEO YANG PERSIS dari linknya, bukan
    upload lain dari hasil pencarian. Kembalikan None kalau gagal.
    Dijalankan di thread terpisah supaya tidak memblokir bot."""
    import subprocess
    import sys

    def _jalankan():
        try:
            cookies = _file_cookies_youtube()
            perintah = [sys.executable, "-m", "yt_dlp", "--no-playlist"]
            if cookies:
                perintah += ["--cookies", cookies]
            perintah += [
                "--extractor-args", "youtube:player_client=android,ios,tv",
                "-f", "bestaudio[ext=m4a]/bestaudio/best",
                "-g", video_url,
            ]
            out = subprocess.run(
                perintah,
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


async def cari_track(query: str) -> tuple[list[wavelink.Playable], str | None]:
    """Cari lagu di Lavalink. Sumber utama sekarang YouTube Music.
    Judul lagu: dicari langsung lewat YouTube Music (SoundCloud di
    Lavalink sedang rusak — "Did not detect any supported formats").
    Link YouTube: diusahakan memutar VIDEO YANG PERSIS dari linknya:
      1. Muat langsung lewat URL YouTube Music (klien MUSIC yang andal).
      2. Muat langsung lewat URL YouTube biasa (plugin memakai klien TV
         yang sudah login via OAuth untuk lookup video by ID).
      3. yt-dlp: stream audio video yang persis, diputar via HTTP
         (memakai cookies YouTube dari env YOUTUBE_COOKIES kalau ada,
         supaya YouTube tidak menolaknya sebagai bot).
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
                        nama_pl = (
                            hasil.name
                            if isinstance(hasil, wavelink.Playlist) and hasil.name
                            else None
                        )
                        return daftar, nama_pl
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
                        return [t], None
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
                        return [t], None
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
                        return [t], None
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
                                    return [t], None
                        # Video persis dari link tidak ada di hasil
                        # pencarian — pakai hasil teratas saja, JANGAN
                        # seluruh daftar (satu link = satu lagu, bukan 20).
                        return [daftar[0]], None
                except Exception as e:
                    print(f"[lavalink] YouTube Music gagal untuk '{q}': {e}")
            # Fallback terakhir: kirim URL mentah (perilaku lama).
            hasil = await wavelink.Playable.search(query)
            return _ke_daftar(hasil), None
        if URL_RE.match(query):
            hasil = await wavelink.Playable.search(query)
        else:
            # Sumber utama: YouTube Music.
            hasil = await wavelink.Playable.search(
                query, source=wavelink.TrackSource.YouTubeMusic
            )
        return _ke_daftar(hasil), None
    except Exception as e:
        print(f"[lavalink] gagal cari '{query}': {e}")
        return [], None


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
            daftar, _ = await cari_track(q)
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


async def ambil_spotify_embed(jenis: str, sid: str) -> tuple[list[dict], str, str]:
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
                    return [], "", ""
                html = await resp.text()
    except Exception as e:
        print(f"[spotify-embed] gagal fetch {jenis}/{sid}: {e}")
        return [], "", ""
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
            return hasil, "", ""
        # Playlist / album: daftar lagu ada di trackList.
        nama_pl = ent.get("name", "") or ""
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
                # JANGAN isi thumbnail dengan cover playlist — halaman embed
                # tidak memberi cover per lagu, dan kalau cover playlist
                # dipakai di sini, kartu "Now Playing" ikut menampilkan
                # cover playlist (kolase) bukan cover lagu yang diputar.
                # Kosongkan supaya info_track() jatuh ke track.artwork
                # (cover lagu asli dari YouTube Music). Cover playlist tetap
                # dikembalikan terpisah sebagai `cover` untuk embed
                # "Added Playlist".
                "thumbnail": "",
                "query": f"{artis} - {judul}",
            })
        return hasil[:100], nama_pl, cover
    return [], "", ""


async def ambil_spotify(jenis: str, sid: str) -> tuple[list[dict], str, str]:
    """Kembalikan (daftar info lagu, nama playlist/album, cover) dari link
    Spotify (track = 1 lagu, nama/cover kosong).

    Coba dulu lewat halaman embed publik (tanpa API, tanpa Premium).
    Kalau embed kosong/gagal, fallback ke Spotify Web API (butuh
    SPOTIFY_CLIENT_ID/SECRET + pemilik app berlangganan Premium).
    """
    hasil, nama_pl, cover = await ambil_spotify_embed(jenis, sid)
    if hasil:
        return hasil, nama_pl, cover
    if not SPOTIFY_OK:
        return [], "", ""
    try:
        if jenis == "track":
            track = await asyncio.to_thread(sp.track, sid)
            return [spotify_ke_info(track)], "", ""
        if jenis == "album":
            album = await asyncio.to_thread(sp.album, sid)
            nama = album.get("name", "") or ""
            imgs = album.get("images", []) or []
            cover = imgs[0].get("url", "") if imgs else ""
            return [
                spotify_ke_info(t)
                for t in album.get("tracks", {}).get("items", [])
            ][:100], nama, cover
        if jenis == "playlist":
            pl = await asyncio.to_thread(sp.playlist, sid)
            nama = pl.get("name", "") or ""
            imgs = pl.get("images", []) or []
            cover = imgs[0].get("url", "") if imgs else ""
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
            return hasil[:100], nama, cover
    except Exception as e:
        print(f"[spotify] gagal ambil {jenis}: {e}")
    return [], "", ""


# ---------- Bot ----------
intents = discord.Intents.default()
intents.voice_states = True
intents.message_content = True  # perlu untuk channel AI (on_message); aktifkan juga di Developer Portal
bot = commands.Bot(command_prefix="!", intents=intents)

# DIAGNOSTIK sementara (4 Des 2026, perbaikan-5): /ngobrol mati ~1 detik
# setelah masuk voice TANPA memanggil NgobrolVoiceClient.disconnect()
# (stack trace perbaikan-4 tidak pernah tercetak) — pemutusan datang dari
# dalam VoiceConnectionState discord.py. Naikkan log discord.voice_state
# ke DEBUG supaya close code voice WS ("Not handling close code ...") atau
# "We were externally disconnected" terlihat di log Railway.
logging.getLogger("discord.voice_state").setLevel(logging.DEBUG)


async def setup_hook():
    # Sekali saat bot start: server HTTP file TTS + bersih-bersih berkala.
    asyncio.create_task(_jalankan_server_tts())
    if not _bersihkan_tts.is_running():
        _bersihkan_tts.start()
    if not _jaga_ngobrol.is_running():
        _jaga_ngobrol.start()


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
    # (Dulu ada blok mode ngobrol di sini: track balasan TTS selesai ->
    # event_balasan + lanjutkan lagu yang diinterupsi. Dihapus 5 Des 2026
    # karena TTS ngobrol + musik tidak lagi lewat Lavalink — lihat
    # _putar_tts_lewat_recv dan _mainkan_langsung_berikutnya.)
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
            if not info["is_tts"]:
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
            daftar, _ = await cari_track(query)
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
    # Mode ngobrol aktif: SATU voice session saja (NgobrolVoiceClient).
    # Kalau user di channel yang SAMA dengan sesi ngobrol, Player Lavalink
    # TIDAK BOLEH connect di sini — pemanggil seharusnya sudah bercabang
    # ke jalur langsung (_putar_langsung_dari_chat). Guard ini pengaman
    # terakhir supaya tidak ada jalur yang connect player saat ngobrol.
    # Kalau user pindah ke voice channel LAIN, matikan dulu mode
    # ngobrolnya (koneksi voice harus pindah), lalu lanjut ke logika
    # connect biasa di bawah.
    if interaction.guild_id in ngobrol_sesi:
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is not None and recv.channel and recv.channel.id == channel.id:
            await interaction.followup.send(
                "Eh, aku lagi mode ngobrol suara — musiknya lewat jalur ngobrol ya, "
                "pakai /play seperti biasa~ (efek 8D/slowed/bassboost tidak bisa "
                "dipakai selama ngobrol)",
                ephemeral=True,
            )
            return None
        await _akhiri_ngobrol(interaction.guild_id, tinggalkan_voice=True, paksa=True)
        player = get_player(interaction.guild)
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
    """Tombol interaktif di bawah kartu 'Sedang Diputar' — susunan mengikuti
    referensi pengguna: baris atas Shuffle / Repeat / Queue, baris bawah
    Previous / Pause (toggle) / Next / Stop."""

    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Kunci panel (3 Des 2026, pilihan user: 'Hanya yang request lagu'):
        hanya yang request lagu yang sedang diputar yang boleh memakai
        tombol. Orang lain ditolak dengan pesan ephemeral, supaya tidak
        ada yang usil menekan Stop/Skip. Kalau yang request tidak diketahui
        (requester_id 0, mis. lagu autoplay tanpa pemilik), tombol dibiarkan
        terbuka supaya tidak terkunci total."""
        player = self._player(interaction)
        if not player:
            # Bot tidak sedang di voice: biarkan handler tombol memberi
            # pesannya sendiri ("Aku tidak sedang di voice channel~").
            return True
        state = get_state(interaction.guild_id)
        sekarang = player.current or state.lagu_saat_ini
        requester_id = info_track(sekarang)["requester_id"] if sekarang else 0
        if requester_id and interaction.user.id != requester_id:
            await interaction.response.send_message(
                "Hanya yang request lagu ini yang bisa pakai tombol~",
                ephemeral=True,
            )
            return False
        return True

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
        label="Shuffle", style=discord.ButtonStyle.primary, row=1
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
            interaction, f"Antrean diacak~ ({len(player.queue)} lagu)"
        )

    @discord.ui.button(
        label="Repeat", style=discord.ButtonStyle.primary, row=1
    )
    async def tombol_repeat(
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
        # Tandai tombol hijau saat repeat aktif, biru saat mati.
        button.style = (
            discord.ButtonStyle.success
            if mode != wavelink.QueueMode.normal
            else discord.ButtonStyle.primary
        )
        await self._balas(interaction, f"Repeat: **{TEKS_MODE_LOOP[mode]}**")

    @discord.ui.button(
        label="Queue", style=discord.ButtonStyle.primary, row=1
    )
    async def tombol_queue(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=embed_antrean(player, interaction.guild_id), ephemeral=True
        )

    @discord.ui.button(
        label="Previous", style=discord.ButtonStyle.primary, row=0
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
            f"Previous: kembali ke **{info['judul']}** — {info['artis']}~", ephemeral=True
        )

    @discord.ui.button(
        label="Pause", style=discord.ButtonStyle.primary, row=0
    )
    async def tombol_pause_resume(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        """Satu tombol toggle: Pause saat lagu jalan, Resume saat dijeda."""
        player = self._player(interaction)
        if not player:
            await interaction.response.send_message(
                "Aku tidak sedang di voice channel~", ephemeral=True
            )
            return
        if player.paused:
            await player.pause(False)
            # Kembali jalan: label Pause, biru.
            button.label = "Pause"
            button.style = discord.ButtonStyle.primary
            await self._balas(interaction, "Dilanjutkan (Resume)~")
        elif player.playing:
            await player.pause(True)
            # Dijeda: label Resume, hijau.
            button.label = "Resume"
            button.style = discord.ButtonStyle.success
            await self._balas(interaction, "Dijeda (Pause)~")
        else:
            await interaction.response.send_message(
                "Tidak ada lagu yang sedang diputar~", ephemeral=True
            )

    @discord.ui.button(
        label="Skip", style=discord.ButtonStyle.primary, row=0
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
                "Lagu dilewati (Skip)~", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "Tidak ada lagu yang sedang diputar~", ephemeral=True
            )

    @discord.ui.button(
        label="Stop", style=discord.ButtonStyle.danger, row=0
    )
    async def tombol_stop(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        player = self._player(interaction)
        if player:
            player.queue.clear()
            if player.playing or player.paused:
                get_state(interaction.guild_id).stop_ditekan = True
                await player.skip()
            await atur_status_voice(player, None)
        reset_panel_musik(interaction.guild_id)
        await interaction.response.send_message(
            "Musik berhenti & antrean dibersihkan~", ephemeral=True
        )


def buat_panel_musik(guild_id: int, player) -> PanelMusikView:
    """Buat panel tombol terbaru untuk server ini; hentikan panel lama."""
    state = get_state(guild_id)
    if state.view_panel is not None:
        state.view_panel.stop()
    view = PanelMusikView()
    if player:
        # Keadaan awal tombol toggle Pause/Resume mengikuti keadaan saat ini:
        # dijeda -> label Resume hijau; jalan -> label Pause biru.
        # Repeat hijau saat mode repeat aktif; Shuffle biru di panel baru.
        if player.paused:
            view.tombol_pause_resume.label = "Resume"
            view.tombol_pause_resume.style = discord.ButtonStyle.success
        if player.queue.mode != wavelink.QueueMode.normal:
            view.tombol_repeat.style = discord.ButtonStyle.success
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
    # Mode ngobrol aktif di channel yang sama: musik lewat jalur langsung
    # (NgobrolVoiceClient + FFmpeg) — JANGAN defer dan JANGAN panggil
    # pastikan_player (Player Lavalink dilarang connect saat ngobrol).
    # _putar_langsung_dari_chat mengirim balasannya sendiri ke channel teks.
    if interaction.guild_id in ngobrol_sesi:
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is not None and recv.channel and recv.channel.id == interaction.user.voice.channel.id:
            if not wavelink.Pool.nodes:
                await interaction.response.send_message(
                    "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
                    ephemeral=True,
                )
                return
            await _putar_langsung_dari_chat(
                interaction.guild, interaction.channel,
                interaction.user, masukan,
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
    # Metadata playlist (diisi cabang Spotify / YouTube di bawah; kosong
    # kalau bukan playlist). Dipakai embed "Added Playlist".
    nama_pl: str | None = None
    cover_pl = ""
    url_pl = ""
    durasi_total = 0

    m = SPOTIFY_RE.search(masukan)
    if m:
        # Link Spotify dibaca lewat halaman embed publik (tanpa API /
        # Premium), jadi tidak perlu cek SPOTIFY_OK di sini.
        jenis, sid = m.group(1), m.group(2)
        info_sp, nama_pl, cover_pl = await ambil_spotify(jenis, sid)
        url_pl = f"https://open.spotify.com/{jenis}/{sid}"
        if not info_sp:
            await interaction.followup.send(
                "Hmm, link Spotify-nya tidak bisa dibaca. Coba link track / playlist / album lain ya."
            )
            return
        total = len(info_sp)
        durasi_total = sum(int(x.get("durasi", 0) or 0) for x in info_sp)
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
        daftar, nama_pl = await cari_track(masukan)
        url_pl = masukan
        if not daftar:
            await interaction.followup.send(
                "Link-nya tidak bisa dibuka — mungkin sumbernya sedang memblokir "
                "server bot. Coba lagi sebentar, atau pakai judul lagunya~"
            )
            return
        daftar = daftar[:100]
        durasi_total = sum(
            (t.length // 1000) if getattr(t, "length", 0) else 0 for t in daftar
        )
        sumber_link = (
            "youtube_music" if YOUTUBE_RE.search(masukan)
            else ("soundcloud" if "soundcloud.com" in masukan else "search")
        )
        for t in daftar:
            isi_extras(t, requester_id=requester_id, sumber=sumber_link)
        tracks = daftar
        total = len(tracks)
    else:
        daftar, _ = await cari_track(masukan)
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
                title="Ditambahkan ke Antrean",
                description=f"**[{info['judul']}]({info['url']})**" if info["url"] else f"**{info['judul']}**",
                color=discord.Color.from_rgb(255, 255, 255),
            )
            embed.add_field(name="Artis", value=info["artis"], inline=True)
            embed.add_field(name="Durasi", value=format_durasi(info["durasi"]), inline=True)
            embed.add_field(name="Posisi antrean", value=f"#{len(player.queue)}", inline=True)
            if info["thumbnail"]:
                embed.set_thumbnail(url=info["thumbnail"])
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send(
                f"Memutar **{info['judul']}** — {info['artis']}~"
            )
    else:
        # Playlist (link YouTube / Spotify, >1 lagu): embed "Added Playlist"
        # seperti bot referensi — nama playlist, jumlah lagu, requestor,
        # durasi total, cover = cover playlist (Spotify) atau artwork lagu
        # pertama (YouTube, sama seperti thumbnail playlist di YouTube).
        # Tanpa emoji (sesuai preferensi pengguna). Setelah embed ini, kartu
        # "Now Playing" muncul terpisah dengan cover lagu yang sedang diputar.
        tambahan = f" ({total - len(tracks)} tidak ketemu)" if total > len(tracks) else ""
        info_pertama = info_track(tracks[0])
        if not cover_pl:
            cover_pl = info_pertama["thumbnail"]
        nama_tampil = nama_pl or "Playlist"
        judul_pl = (
            f"[{nama_tampil}]({url_pl})" if url_pl else f"**{nama_tampil}**"
        )
        embed = discord.Embed(
            title="Added Playlist",
            description=(
                f"Added playlist {judul_pl} with **{len(tracks)}** tracks "
                f"to the queue.{tambahan}"
            ),
            color=discord.Color.from_rgb(255, 255, 255),
        )
        embed.set_footer(
            text=(
                f"Requestor : {interaction.user.name} • "
                f"Duration : {format_durasi_total(durasi_total)}"
            )
        )
        if cover_pl:
            embed.set_thumbnail(url=cover_pl)
        await interaction.followup.send(embed=embed)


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
        # Mode ngobrol aktif di channel yang sama: masuk antrean langsung,
        # JANGAN panggil pastikan_player (Player Lavalink dilarang connect
        # saat ngobrol). was_playing di sini = "tidak langsung diputar".
        ngobrol_aktif = False
        if interaction.guild_id in ngobrol_sesi:
            hybrid = ngobrol_hybrid.get(interaction.guild_id)
            recv = hybrid.get("recv") if hybrid else None
            if recv is not None and recv.channel and recv.channel.id == interaction.user.voice.channel.id:
                ngobrol_aktif = True
        if ngobrol_aktif:
            isi_extras(track, requester_id=self.requester_id, sumber="youtube_music")
            sesi = ngobrol_sesi[interaction.guild_id]
            mulai = _antrekan_langsung(
                sesi, [_item_langsung_dari_track(track, self.requester_id)]
            )
            was_playing = not mulai
        else:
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
                f"Ditambahkan ke antrean: **{info['judul']}** — {info['artis']}~"
            )
        elif not ngobrol_aktif:
            # Ngobrol + langsung diputar: pengumuman "Memutar ..." dikirim
            # _mainkan_langsung_berikutnya saat lagu benar-benar mulai.
            await interaction.followup.send(
                f"Memutar **{info['judul']}** — {info['artis']}~"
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
    daftar, _ = await cari_track(kata)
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
        color=discord.Color.from_rgb(255, 255, 255),
    )
    embed.set_footer(text="ATHENIA • /cari untuk mencari lagu lain")
    view = ViewPilihLagu(hasil, interaction.user.id)
    pesan = await interaction.followup.send(embed=embed, view=view)
    view.pesan = pesan


@bot.tree.command(name="skip", description="Lewati lagu yang sedang diputar")
async def skip(interaction: discord.Interaction):
    # Mode ngobrol: lewati lagu langsung yang sedang diputar (recv.stop()
    # memicu callback after yang lanjut ke antrean). TTS balasan bukan
    # lagu — jangan dipotong.
    if interaction.guild_id in ngobrol_sesi:
        sesi = ngobrol_sesi[interaction.guild_id]
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if sesi.lagu_langsung is not None and recv is not None and (recv.is_playing() or recv.is_paused()):
            recv.stop()
            await interaction.response.send_message("⏭️ Lagu dilewati~")
        else:
            await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)
        return
    player = get_player(interaction.guild)
    if player and (player.playing or player.paused):
        await player.skip()
        await interaction.response.send_message("⏭️ Lagu dilewati~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="stop", description="Berhenti & bersihkan antrean")
async def stop(interaction: discord.Interaction):
    # Mode ngobrol: bersihkan antrean langsung + hentikan lagu yang jalan.
    # TTS balasan yang sedang diucapkan tidak dipotong (lagu_langsung-nya
    # None saat TTS jalan).
    if interaction.guild_id in ngobrol_sesi:
        sesi = ngobrol_sesi[interaction.guild_id]
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        musik_jalan = sesi.lagu_langsung is not None
        sesi.antrean_langsung.clear()
        sesi.lagu_langsung = None
        if musik_jalan and recv is not None and (recv.is_playing() or recv.is_paused()):
            recv.stop()
        reset_panel_musik(interaction.guild_id)
        await interaction.response.send_message("Musik berhenti & antrean dibersihkan~")
        return
    player = get_player(interaction.guild)
    if player:
        player.queue.clear()
        if player.playing or player.paused:
            # Tandai supaya autoplay tidak langsung jalan setelah /stop.
            get_state(interaction.guild_id).stop_ditekan = True
            await player.skip()
        await atur_status_voice(player, None)
    reset_panel_musik(interaction.guild_id)
    await interaction.response.send_message("Musik berhenti & antrean dibersihkan~")


@bot.tree.command(name="pause", description="Jeda lagu")
async def pause(interaction: discord.Interaction):
    if interaction.guild_id in ngobrol_sesi:
        sesi = ngobrol_sesi[interaction.guild_id]
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if sesi.lagu_langsung is not None and recv is not None and recv.is_playing():
            recv.pause()
            await interaction.response.send_message("⏸️ Dijeda~")
        else:
            await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)
        return
    player = get_player(interaction.guild)
    if player and player.playing:
        await player.pause(True)
        await interaction.response.send_message("⏸️ Dijeda~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="resume", description="Lanjutkan lagu yang dijeda")
async def resume(interaction: discord.Interaction):
    if interaction.guild_id in ngobrol_sesi:
        sesi = ngobrol_sesi[interaction.guild_id]
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if sesi.lagu_langsung is not None and recv is not None and recv.is_paused():
            recv.resume()
            await interaction.response.send_message("▶️ Dilanjutkan~")
        else:
            await interaction.response.send_message("Tidak ada lagu yang dijeda~", ephemeral=True)
        return
    player = get_player(interaction.guild)
    if player and player.paused:
        await player.pause(False)
        await interaction.response.send_message("▶️ Dilanjutkan~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang dijeda~", ephemeral=True)


@bot.tree.command(name="queue", description="Lihat antrean lagu")
async def queue(interaction: discord.Interaction):
    if interaction.guild_id in ngobrol_sesi:
        sesi = ngobrol_sesi[interaction.guild_id]
        baris = []
        if sesi.lagu_langsung is not None:
            item = sesi.lagu_langsung
            baris.append(
                f"**Sedang diputar:** {item['judul']}"
                + (f" — {item['artis']}" if item.get("artis") else "")
            )
            baris.append("")
        for i, item in enumerate(sesi.antrean_langsung[:20], start=1):
            baris.append(
                f"{i}. {item['judul']}"
                + (f" — {item['artis']}" if item.get("artis") else "")
            )
        if not baris:
            baris.append("Antrean kosong~")
        embed = discord.Embed(
            title="Antrean (mode ngobrol)",
            description="\n".join(baris),
            color=discord.Color.from_rgb(255, 255, 255),
        )
        await interaction.response.send_message(embed=embed)
        return
    player = get_player(interaction.guild)
    await interaction.response.send_message(embed=embed_antrean(player, interaction.guild_id))


@bot.tree.command(name="nowplaying", description="Info lagu yang sedang diputar")
async def nowplaying(interaction: discord.Interaction):
    if interaction.guild_id in ngobrol_sesi:
        sesi = ngobrol_sesi[interaction.guild_id]
        item = sesi.lagu_langsung
        if item is not None:
            # Tanpa panel tombol (panel butuh Player Lavalink).
            embed = discord.Embed(
                title="Sedang Diputar (mode ngobrol)",
                description=f"**{item['judul']}**"
                + (f"\n{item['artis']}" if item.get("artis") else "")
                + (f"\nRequested by <@{item['requester_id']}>" if item.get("requester_id") else ""),
                color=discord.Color.from_rgb(255, 255, 255),
            )
            if item.get("thumbnail"):
                embed.set_thumbnail(url=item["thumbnail"])
            await interaction.response.send_message(embed=embed)
        else:
            await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)
        return
    player = get_player(interaction.guild)
    if player and player.current and (player.playing or player.paused):
        await interaction.response.send_message(
            embed=embed_sekarang(player.current, player, interaction.guild_id),
            view=buat_panel_musik(interaction.guild_id, player),
        )
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


# ---------- Lirik (LRCLIB) ----------
# Lirik diambil dari LRCLIB (lrclib.net) — API gratis, tanpa API key.
# /api/get?artist_name=...&track_name=... (cocok persis; 404 kalau tidak
# ada) dan /api/search?track_name=...&artist_name=... (daftar hasil).
# Lirik ditampilkan di embed dengan tombol Previous/Next karena lirik
# biasanya lebih panjang dari batas embed Discord (4096 karakter).
LRCLIB_GET = "https://lrclib.net/api/get"
LRCLIB_CARI = "https://lrclib.net/api/search"
LIRIK_MAKS_PER_HALAMAN = 3500


async def ambil_lirik(artis: str | None, judul: str) -> dict | None:
    """Ambil lirik dari LRCLIB. Kembalikan {"judul", "artis", "lirik"}
    atau None kalau tidak ketemu / tidak ada liriknya."""
    try:
        async with aiohttp.ClientSession() as s:
            # 1) Cocok persis (artis + judul).
            params_get = {"track_name": judul}
            if artis:
                params_get["artist_name"] = artis
            async with s.get(LRCLIB_GET, params=params_get,
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status == 200:
                    d = await r.json()
                    lirik = (d.get("plainLyrics") or "").strip()
                    if lirik and not d.get("instrumental"):
                        return {
                            "judul": d.get("trackName") or judul,
                            "artis": d.get("artistName") or (artis or ""),
                            "lirik": lirik,
                        }
            # 2) Fallback: cari, ambil hasil pertama yang punya lirik.
            params_cari = {"track_name": judul}
            if artis:
                params_cari["artist_name"] = artis
            async with s.get(LRCLIB_CARI, params=params_cari,
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status == 200:
                    hasil = await r.json()
                    for d in hasil if isinstance(hasil, list) else []:
                        lirik = (d.get("plainLyrics") or "").strip()
                        if lirik and not d.get("instrumental"):
                            return {
                                "judul": d.get("trackName") or judul,
                                "artis": d.get("artistName") or (artis or ""),
                                "lirik": lirik,
                            }
    except Exception as e:
        print(f"[lirik] gagal ambil lirik '{judul}': {e}")
    return None


def _bagi_lirik(lirik: str) -> list[str]:
    """Potong lirik jadi beberapa halaman (maks ~3500 karakter per halaman),
    dipotong di batas baris supaya tidak ada baris yang terbelah."""
    halaman: list[str] = []
    kini = ""
    for baris in lirik.split("\n"):
        tambah = baris + "\n"
        if len(kini) + len(tambah) > LIRIK_MAKS_PER_HALAMAN and kini.strip():
            halaman.append(kini.rstrip("\n"))
            kini = ""
        kini += tambah
    if kini.strip():
        halaman.append(kini.rstrip("\n"))
    return halaman or ["(lirik kosong)"]


class LirikView(discord.ui.View):
    """Tombol Previous/Next untuk pindah halaman lirik. Hanya yang
    memanggil /lirik yang bisa memakai tombolnya."""

    def __init__(self, pemanggil_id: int, judul: str, artis: str, halaman: list[str]):
        super().__init__(timeout=300)
        self.pemanggil_id = pemanggil_id
        self.judul = judul
        self.artis = artis
        self.halaman = halaman
        self.indeks = 0

    def embed_halaman(self) -> discord.Embed:
        judul_tampil = self.judul
        if self.artis:
            judul_tampil += f" — {self.artis}"
        embed = discord.Embed(
            title=f"🎵 Lirik — {judul_tampil}",
            description=self.halaman[self.indeks],
            color=0xFFFFFF,
        )
        embed.set_footer(
            text=f"ATHENIA • Halaman {self.indeks + 1} dari {len(self.halaman)} • Sumber: LRCLIB"
        )
        return embed

    async def _ganti(self, interaction: discord.Interaction, delta: int):
        if interaction.user.id != self.pemanggil_id:
            await interaction.response.send_message(
                "Tombol ini hanya untuk yang memanggil /lirik ya~", ephemeral=True
            )
            return
        self.indeks = (self.indeks + delta) % len(self.halaman)
        await interaction.response.edit_message(embed=self.embed_halaman(), view=self)

    @discord.ui.button(label="◀ Previous", style=discord.ButtonStyle.primary)
    async def tombol_sebelumnya(self, interaction: discord.Interaction, _):
        await self._ganti(interaction, -1)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.primary)
    async def tombol_berikutnya(self, interaction: discord.Interaction, _):
        await self._ganti(interaction, 1)


@bot.tree.command(name="lirik", description="Lihat lirik lagu yang sedang diputar atau cari lirik lagu")
@app_commands.describe(judul="Judul lagu (kosongkan = lirik lagu yang sedang diputar; bisa 'Artis - Judul')")
async def lirik(interaction: discord.Interaction, judul: str | None = None):
    artis = None
    if judul:
        judul = judul.strip()
        if " - " in judul:
            artis, judul = [b.strip() for b in judul.split(" - ", 1)]
        if not judul:
            await interaction.response.send_message(
                "Judul lagunya kosong — coba `/lirik Faded` atau `/lirik Alan Walker - Faded` ya~",
                ephemeral=True,
            )
            return
    else:
        player = get_player(interaction.guild)
        track = player.current if player and (player.playing or player.paused) else None
        if not track:
            await interaction.response.send_message(
                "Tidak ada lagu yang sedang diputar — putar lagu dulu dengan /play, "
                "atau ketik judulnya, misal `/lirik Faded` ya~",
                ephemeral=True,
            )
            return
        info = info_track(track)
        judul = info["judul"]
        artis = info["artis"] or None
    await interaction.response.defer()
    hasil = await ambil_lirik(artis, judul)
    if not hasil:
        nama = f"{artis} - {judul}" if artis else judul
        await interaction.followup.send(
            f"Lirik untuk **{nama}** tidak ditemukan — mungkin lagunya instrumental "
            "atau belum ada di database lirik ya.",
            ephemeral=True,
        )
        return
    halaman = _bagi_lirik(hasil["lirik"])
    view = LirikView(interaction.user.id, hasil["judul"], hasil["artis"], halaman)
    await interaction.followup.send(embed=view.embed_halaman(), view=view)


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
    # Selama mode ngobrol suara, musik diputar langsung lewat
    # NgobrolVoiceClient (FFmpeg) — efek Lavalink tidak ada di jalur ini
    # (disetujui Dika, 5 Des 2026). Tolak dengan jelas, jangan diam-diam.
    if interaction.guild_id in ngobrol_sesi:
        await interaction.response.send_message(
            "Efek audio (8D/slowed/bassboost) tidak bisa dipakai selama mode "
            "ngobrol suara — saat ngobrol, musik diputar langsung lewat voice, "
            "bukan lewat Lavalink. Berhenti ngobrol dulu dengan /stopngobrol "
            "kalau mau pakai efek~",
            ephemeral=True,
        )
        return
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
    # Mode ngobrol aktif: matikan dulu sesinya (putuskan recv; musik
    # langsung ikut berhenti), baru keluar.
    if interaction.guild_id in ngobrol_sesi or interaction.guild_id in ngobrol_hybrid:
        await _akhiri_ngobrol(interaction.guild_id, tinggalkan_voice=True, paksa=True)
        reset_panel_musik(interaction.guild_id)
        await interaction.response.send_message("👋 ATHENIA keluar dari voice channel~")
        return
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
            "🎵 `/lirik [judul]` — Lihat lirik lagu yang sedang diputar / cari lirik\n"
            "🎛️ Panel *Sedang Diputar* punya tombol teks: baris atas Previous, Pause, Skip, Stop; baris bawah Shuffle, Repeat, Queue — biru saat idle, hijau saat aktif. Tombol panel hanya bisa dipakai yang request lagu yang sedang diputar\n"
            "👋 `/leave` — Keluar dari voice\n"
            "🎶 `/playlist buat <nama>` — Buat playlist dengan nama sendiri\n"
            "🎶 `/playlist tambah <nama> <judul/link>` — Tambah lagu ke playlist\n"
            "🎶 `/playlist putar <nama>` — Putar semua lagu di playlist\n"
            "🎶 `/playlist lihat <nama>` • `/playlist daftar` — Lihat isi / semua playlist\n"
            "🎶 `/playlist hapus <nama>` • `/playlist hapuslagu <nama> <nomor>` — Hapus\n"
            "🎵 `/musiccard <nama> <lagu> [artis] [untuk] [spotify] [playlist]` — Buat music card JPG (nama + lagu favorit + foto profil Discord; opsional: QR link Spotify + nama playlist)\n"
            "🔊 `/ngomong <teks>` — Bot ngomong di voice channel (suara wanita Indonesia, fasih; intonasi ikut emosi teks: senang/sedih/marah/semangat)\n"
            "💬 `/chat <pesan>` — Ngobrol dengan ATHENIA (AI: tengil, clingy, blak-blakan; kenal namamu, bisa minta lagu diputar)\n"
            "🎤 `/ngobrol` — Ngobrol SUARA dengan ATHENIA di voice channel (bot mendengarkan & menjawab pakai suara; balasan butuh beberapa detik karena dengar → mikir → jawab; /play tetap jalan sambil ngobrol)\n"
            "🎤 `/stopngobrol` — Berhenti mode ngobrol suara (bot keluar dari voice kalau tidak ada musik)\n"
            "🧹 `/lupa` — Hapus ingatan obrolanmu dengan ATHENIA\n"
            "💬 `/setaichannel <channel>` — Atur channel AI: ATHENIA auto-balas semua pesan di channel itu tanpa /chat (1 channel per server; kenal nama tiap user, bisa minta lagu diputar; butuh izin Manage Server)\n"
            "💬 `/aichannel` — Lihat channel AI yang sedang aktif\n"
            "💬 `/unsetaichannel` — Matikan auto-balas AI (butuh izin Manage Server)\n"
            "❓ `/help` — Bantuan (sama seperti `/music`)\n\n"
            "Catatan: playlist disimpan di server bot, jadi ikut hilang kalau bot di-redeploy. "
            "Link Spotify dibaca infonya dari API Spotify, audionya "
            "diputar lewat Lavalink (seperti Jockie Music) — karena Spotify "
            "tidak mengizinkan bot memutar audio langsung dari server mereka."
        ),
        color=discord.Color.from_rgb(255, 255, 255),
    )


@bot.tree.command(name="music", description="Bantuan ATHENIA")
async def music_help(interaction: discord.Interaction):
    await interaction.response.send_message(embed=embed_bantuan())


@bot.tree.command(name="help", description="Bantuan — daftar semua command yang tersedia")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=embed_bantuan())


# ---------- Putar musik dari chat AI (/chat / channel AI) ----------
async def pastikan_player_suara(guild: discord.Guild,
                                voice_channel: discord.VoiceChannel,
                                text_channel: discord.abc.Messageable) -> wavelink.Player | None:
    """Versi pastikan_player() untuk konteks chat (tanpa Interaction):
    pastikan bot join voice_channel yang sama dengan user. Pesan error
    dikirim ke text_channel (bukan followup interaction)."""
    state = get_state(guild.id)
    player = get_player(guild)
    saluran_player = getattr(player, "channel", None)
    if player and player.connected and saluran_player and saluran_player.id == voice_channel.id:
        state.channel_teks = text_channel
        return player
    # Mode ngobrol aktif: SATU voice session saja (NgobrolVoiceClient).
    # Kalau user di channel yang SAMA dengan sesi ngobrol, Player Lavalink
    # TIDAK BOLEH connect di sini — pemanggil (putar_dari_chat) seharusnya
    # sudah bercabang ke jalur langsung (_putar_langsung_dari_chat). Guard
    # ini pengaman terakhir (kembalikan None supaya pemanggil batal).
    # Kalau user pindah ke voice channel LAIN, matikan dulu mode
    # ngobrolnya, lalu lanjut ke logika connect biasa di bawah.
    if guild.id in ngobrol_sesi:
        hybrid = ngobrol_hybrid.get(guild.id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is not None and recv.channel and recv.channel.id == voice_channel.id:
            return None
        await _akhiri_ngobrol(guild.id, tinggalkan_voice=True, paksa=True)
        player = get_player(guild)
    # Player ada tapi tidak terhubung / di channel lain / state-nya basi:
    # putuskan dulu supaya state voice bersih (pola yang sama seperti
    # pastikan_player).
    if player:
        try:
            await player.disconnect()
        except Exception as e:
            print(f"[voice] gagal disconnect player lama: {e}")
    if not any(
        n.status is wavelink.NodeStatus.CONNECTED
        for n in wavelink.Pool.nodes.values()
    ):
        await text_channel.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~"
        )
        return None
    player = None
    for percobaan in (1, 2):
        try:
            player = await asyncio.wait_for(
                voice_channel.connect(cls=wavelink.Player), timeout=30
            )
            break
        except Exception as e:
            print(f"[voice] gagal connect (percobaan {percobaan}): {type(e).__name__}: {e}")
            traceback.print_exc()
            player = None
            lama = get_player(guild)
            if lama:
                try:
                    await lama.disconnect()
                except Exception:
                    pass
            await asyncio.sleep(1)
    if not player:
        await text_channel.send(
            "Tidak bisa masuk voice channel — coba /leave dulu lalu minta lagi ya~"
        )
        return None
    # Antrean jalan otomatis ke lagu berikut (tanpa rekomendasi).
    player.autoplay = wavelink.AutoPlayMode.partial
    await player.set_volume(state.volume)
    # Terapkan lagi efek audio yang aktif di server ini.
    await terapkan_efek(player, state)
    state.channel_teks = text_channel
    return player


async def putar_dari_chat(guild: discord.Guild,
                          voice_channel: discord.VoiceChannel,
                          text_channel: discord.abc.Messageable,
                          requester: discord.Member,
                          masukan: str) -> bool:
    """Putar lagu dari permintaan chat AI (penanda [PUTAR: ...] di balasan
    Gemini). Memakai resolver yang SAMA seperti /play (cari_track /
    ambil_spotify / cari_banyak) — judul biasa, link YouTube, dan link
    Spotify semuanya didukung; bedanya hanya hasil disampaikan sebagai
    pesan teks biasa ke text_channel (bukan followup interaction). Kartu
    'Now Playing' muncul otomatis lewat on_wavelink_track_start.
    Mengembalikan True kalau lagu berhasil masuk antrean."""
    if not wavelink.Pool.nodes:
        await text_channel.send(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~"
        )
        return False
    # Mode ngobrol aktif di channel yang sama: putar lewat jalur langsung
    # (NgobrolVoiceClient + FFmpeg), BUKAN lewat Player Lavalink.
    if guild.id in ngobrol_sesi:
        hybrid = ngobrol_hybrid.get(guild.id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is not None and recv.channel and recv.channel.id == voice_channel.id:
            return await _putar_langsung_dari_chat(
                guild, text_channel, requester, masukan
            )
    player = await pastikan_player_suara(guild, voice_channel, text_channel)
    if not player:
        return False
    requester_id = requester.id
    tracks: list[wavelink.Playable] = []
    total = 0
    nama_pl: str | None = None

    m = SPOTIFY_RE.search(masukan)
    if m:
        # Link Spotify dibaca lewat halaman embed publik (tanpa API /
        # Premium), sama seperti /play.
        jenis, sid = m.group(1), m.group(2)
        info_sp, nama_pl, _cover_pl = await ambil_spotify(jenis, sid)
        if not info_sp:
            await text_channel.send(
                "Hmm, link Spotify-nya tidak bisa dibaca. Coba link track / playlist / album lain ya."
            )
            return False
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
            await text_channel.send(
                "Tidak ketemu audio untuk lagu-lagu Spotify itu — Lavalink tidak "
                "merespons. Coba lagi sebentar ya~"
            )
            return False
    elif YOUTUBE_RE.search(masukan) or URL_RE.match(masukan):
        # Link langsung (YouTube / SoundCloud / lainnya) — Lavalink yang resolve.
        daftar, nama_pl = await cari_track(masukan)
        if not daftar:
            await text_channel.send(
                "Link-nya tidak bisa dibuka — mungkin sumbernya sedang memblokir "
                "server bot. Coba lagi sebentar, atau pakai judul lagunya~"
            )
            return False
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
        daftar, _ = await cari_track(masukan)
        if not daftar:
            await text_channel.send(
                f"Tidak ketemu audio untuk \"{masukan}\" di YouTube Music. "
                "Coba lagi sebentar ya~"
            )
            return False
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
            await text_channel.send(
                f"Ditambahkan ke antrean: **{info['judul']}** — {info['artis']}~"
            )
        else:
            await text_channel.send(
                f"Memutar **{info['judul']}** — {info['artis']}~"
            )
    else:
        tambahan = f" ({total - len(tracks)} tidak ketemu)" if total > len(tracks) else ""
        await text_channel.send(
            f"Nambahin playlist **{nama_pl or 'Playlist'}** ({len(tracks)} lagu) "
            f"ke antrean~{tambahan}"
        )
    return True


# ---------- Chat AI (/chat + /lupa) ----------
async def _jawab_chat(user_id: int, pesan: str, nama: str | None = None,
                    username: str | None = None) -> str:
    """Jawab pesan user lewat Gemini (gratis). Riwayat diubah ke format
    Gemini: role 'assistant' -> 'model', dan pesan pertama riwayat harus
    dari 'user' (Gemini menolak riwayat yang diawali 'model'). Riwayat
    sudah terpisah per user_id (memori_chat key-nya user_id), dan setiap
    pesan user di riwayat diawali nama display name-nya supaya Gemini
    tahu siapa pembicaranya."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=GEMINI_API_KEY)
    riwayat_gemini = []
    for m in memori_chat[user_id]:
        isi = m["content"]
        if m["role"] == "user" and nama:
            isi = f"{nama}: {isi}"
        peran = "user" if m["role"] == "user" else "model"
        riwayat_gemini.append(
            types.Content(role=peran, parts=[types.Part(text=isi)])
        )
    while riwayat_gemini and riwayat_gemini[0].role == "model":
        riwayat_gemini.pop(0)
    chat = client.aio.chats.create(
        model=GEMINI_MODEL,
        config=types.GenerateContentConfig(
            system_instruction=_instruksi_pengguna(nama, username)
        ),
        history=riwayat_gemini,
    )
    resp = await chat.send_message(f"{nama}: {pesan}" if nama else pesan)
    return resp.text.strip()


@bot.tree.command(name="chat", description="Ngobrol dengan ATHENIA (AI: tengil, clingy, blak-blakan)")
@app_commands.describe(pesan="Apa yang mau kamu tanyakan / obrolin (maks. 500 karakter)")
async def chat_cmd(interaction: discord.Interaction, pesan: str):
    pesan = pesan.strip()
    if not pesan:
        await interaction.response.send_message(
            "Ehh, pesannya kosong dong~ ketik sesuatu dulu ya.", ephemeral=True
        )
        return
    if len(pesan) > 500:
        await interaction.response.send_message(
            "Kepanjangan, say — maksimal 500 karakter aja ya.", ephemeral=True
        )
        return
    if not GEMINI_API_KEY:
        await interaction.response.send_message(
            "Ehh, otak ngobrolku belum dipasang nih — API key Gemini belum ada di bot. "
            "Bilangin Dika dulu ya, suruh pasangin~",
            ephemeral=True,
        )
        return
    sekarang = time.time()
    terakhir = _waktu_chat_terakhir.get(interaction.user.id, 0)
    if sekarang - terakhir < CHAT_COOLDOWN_DETIK:
        await interaction.response.send_message(
            "Sabarrr, aku baru jawab tadi — kasih jeda 3 detik dulu ya~",
            ephemeral=True,
        )
        return
    _waktu_chat_terakhir[interaction.user.id] = sekarang
    await interaction.response.defer()
    try:
        balasan = await _jawab_chat(
            interaction.user.id, pesan,
            nama=interaction.user.display_name,
            username=interaction.user.name,
        )
    except Exception as e:
        print(f"[chat] Gemini gagal: {e}")
        await interaction.followup.send(
            "Aduh, otakku lagi nge-lag nih — coba tanya lagi bentar lagi ya~"
        )
        return
    # Penanda [PUTAR: ...] dari Gemini = user minta lagu diputar.
    # Penandanya dihapus dari balasan yang terlihat, lalu lagunya
    # BENAR-BENAR diputar (bukan cuma dijawab teks).
    teks, query_putar = _ambil_perintah_putar(balasan)
    if not teks:
        teks = "Siap, aku puterin~"
    memori_chat[interaction.user.id].append({"role": "user", "content": pesan})
    memori_chat[interaction.user.id].append({"role": "assistant", "content": teks})
    await interaction.followup.send(teks[:MAX_CHAT_REPLY])
    if query_putar:
        if interaction.guild is None:
            await interaction.followup.send(
                "Di DM aku nggak bisa muterin lagu nih — main di server aja, "
                "ajak aku ke voice channel di sana~"
            )
            return
        voice_state = interaction.user.voice
        voice_channel = voice_state.channel if voice_state else None
        if not voice_channel:
            await interaction.followup.send(
                f"Eh tapi {interaction.user.display_name}, kamu belum masuk voice "
                "channel nih — masuk dulu, baru aku bisa muterin lagunya~"
            )
            return
        try:
            await putar_dari_chat(
                interaction.guild, voice_channel, interaction.channel,
                interaction.user, query_putar,
            )
        except Exception as e:
            print(f"[chat] gagal putar dari /chat: {e}")
            traceback.print_exc()
            await interaction.followup.send(
                "Aduh, lagunya gagal diputar nih — coba /play langsung aja ya~"
            )


@bot.tree.command(name="lupa", description="Hapus ingatan obrolanmu dengan ATHENIA")
async def lupa_cmd(interaction: discord.Interaction):
    memori_chat.pop(interaction.user.id, None)
    await interaction.response.send_message(
        "Oke, obrolan kita sebelumnya sudah aku lupain~ Mulai dari awal lagi ya!",
        ephemeral=True,
    )


# ---------- Channel AI (auto-balas tanpa /chat) ----------
@bot.tree.command(name="setaichannel", description="Atur channel AI: ATHENIA auto-balas semua pesan di channel itu (1 channel per server)")
@app_commands.describe(channel="Channel yang mau dijadikan channel AI")
@app_commands.default_permissions(manage_guild=True)
async def setaichannel_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.guild:
        await interaction.response.send_message(
            "Perintah ini cuma bisa dipakai di server ya~", ephemeral=True
        )
        return
    if not GEMINI_API_KEY:
        await interaction.response.send_message(
            "Ehh, otak ngobrolku belum dipasang nih — API key Gemini belum ada di bot. "
            "Bilangin Dika dulu ya, suruh pasangin~",
            ephemeral=True,
        )
        return
    aichannel_data[str(interaction.guild.id)] = channel.id
    simpan_aichannel()
    await interaction.response.send_message(
        f"Oke, mulai sekarang aku bakal auto-balas semua pesan di {channel.mention}~ "
        "Tidak perlu /chat lagi di channel itu. Kalau mau ganti channel, tinggal "
        "/setaichannel lagi; kalau mau matiin, pakai /unsetaichannel."
    )


@bot.tree.command(name="aichannel", description="Lihat channel AI yang sedang aktif di server ini")
async def aichannel_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Perintah ini cuma bisa dipakai di server ya~", ephemeral=True
        )
        return
    cid = aichannel_server(interaction.guild.id)
    if not cid:
        await interaction.response.send_message(
            "Belum ada channel AI di server ini — atur dulu pakai /setaichannel #channel ya~",
            ephemeral=True,
        )
        return
    channel = interaction.guild.get_channel(cid)
    if channel is None:
        await interaction.response.send_message(
            "Channel AI yang dulu disetel sudah tidak ada — atur ulang pakai /setaichannel #channel ya~",
            ephemeral=True,
        )
        return
    await interaction.response.send_message(
        f"Channel AI di server ini: {channel.mention} — aku auto-balas semua pesan di sana~",
        ephemeral=True,
    )


@bot.tree.command(name="unsetaichannel", description="Matikan auto-balas AI di server ini")
@app_commands.default_permissions(manage_guild=True)
async def unsetaichannel_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Perintah ini cuma bisa dipakai di server ya~", ephemeral=True
        )
        return
    if str(interaction.guild.id) in aichannel_data:
        aichannel_data.pop(str(interaction.guild.id))
        simpan_aichannel()
        await interaction.response.send_message(
            "Oke, auto-balas AI dimatikan di server ini. /chat tetap bisa dipakai seperti biasa~"
        )
    else:
        await interaction.response.send_message(
            "Belum ada channel AI di server ini kok~", ephemeral=True
        )


@bot.event
async def on_message(message: discord.Message):
    """Auto-balas di channel AI: setiap pesan manusia di channel yang disetel
    per server dijawab lewat Gemini (persona + memori sama seperti /chat).
    Diam-diam dilewati kalau: DM, dari bot, pesan kosong, perintah slash,
    bukan channel AI, atau masih dalam cooldown (tanpa spam balasan)."""
    if message.guild is None or message.author.bot:
        return
    if not message.content.strip():
        return
    if message.content.strip().startswith("/"):
        return
    if aichannel_server(message.guild.id) != message.channel.id:
        return
    if not GEMINI_API_KEY:
        return
    sekarang = time.time()
    terakhir = _waktu_chat_terakhir.get(message.author.id, 0)
    if sekarang - terakhir < CHAT_COOLDOWN_DETIK:
        return
    _waktu_chat_terakhir[message.author.id] = sekarang
    pesan = message.content.strip()[:500]
    try:
        async with message.channel.typing():
            balasan = await _jawab_chat(
                message.author.id, pesan,
                nama=message.author.display_name,
                username=message.author.name,
            )
    except Exception as e:
        print(f"[chat] Gemini gagal (channel AI): {e}")
        await message.reply(
            "Aduh, otakku lagi nge-lag nih — coba tanya lagi bentar lagi ya~",
            mention_author=False,
        )
        return
    # Penanda [PUTAR: ...] dari Gemini = user minta lagu diputar.
    # Penandanya dihapus dari balasan yang terlihat, lalu lagunya
    # BENAR-BENAR diputar (bukan cuma dijawab teks).
    teks, query_putar = _ambil_perintah_putar(balasan)
    if not teks:
        teks = "Siap, aku puterin~"
    memori_chat[message.author.id].append({"role": "user", "content": pesan})
    memori_chat[message.author.id].append({"role": "assistant", "content": teks})
    await message.reply(teks[:MAX_CHAT_REPLY], mention_author=False)
    if query_putar:
        voice_state = message.author.voice
        voice_channel = voice_state.channel if voice_state else None
        if not voice_channel:
            await message.reply(
                f"Eh tapi {message.author.display_name}, kamu belum masuk voice "
                "channel nih — masuk dulu, baru aku bisa muterin lagunya~",
                mention_author=False,
            )
            return
        try:
            await putar_dari_chat(
                message.guild, voice_channel, message.channel,
                message.author, query_putar,
            )
        except Exception as e:
            print(f"[chat] gagal putar dari channel AI: {e}")
            traceback.print_exc()
            await message.reply(
                "Aduh, lagunya gagal diputar nih — coba /play langsung aja ya~",
                mention_author=False,
            )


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
    terpotong = False
    for k in kata:
        coba = (kini + " " + k).strip()
        if draw.textlength(coba, font=f) <= lebar_maks:
            kini = coba
        else:
            if kini:
                baris.append(kini)
            kini = k
            if len(baris) >= maks_baris:
                terpotong = True
                break
    if kini and len(baris) < maks_baris:
        baris.append(kini)
    if terpotong and baris:
        # Ada kata yang terpotong karena batas baris — tandai dengan "…".
        while baris and draw.textlength(baris[-1] + "…", font=f) > lebar_maks:
            baris[-1] = baris[-1][:-1].rstrip()
            if not baris[-1]:
                break
        if baris:
            baris[-1] = baris[-1] + "…"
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


def render_music_card(nama, lagu, artis, member, avatar_img, spotify=None, playlist=None):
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

    # Nama playlist (opsional) — di bawah foto profil.
    if playlist:
        draw.text((48, 462), "P L A Y L I S T", font=_font_kartu(True, 22), fill=WARNA_KARTU["abu"])
        f_pl, baris_pl = _bagi_baris(draw, playlist, True, 36, 306, 2)
        y_pl = 492
        for b in baris_pl:
            draw.text((48, y_pl), b, font=f_pl, fill=WARNA_KARTU["ink"])
            y_pl += 42

    # QR link Spotify (opsional) — di bawah QR profil Discord, kotak putih sama.
    if spotify:
        qr_sp = _buat_qr(spotify, 150)
        draw.rounded_rectangle(
            [996, 320, 1152, 476], radius=12, fill=WARNA_KARTU["putih"], outline=M, width=4
        )
        kartu.paste(qr_sp, (1002, 326))
        lbl_sp = "S P O T I F Y"
        f_sp = _font_kartu(True, 22)
        draw.text(
            (1074 - draw.textlength(lbl_sp, font=f_sp) / 2, 486),
            lbl_sp,
            font=f_sp,
            fill=WARNA_KARTU["abu"],
        )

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
    spotify="Link Spotify (opsional) — tampilkan QR Spotify di kartu",
    playlist="Nama playlist (opsional) — tampilkan di kartu",
)
async def musiccard(
    interaction: discord.Interaction,
    nama: str,
    lagu: str,
    artis: str | None = None,
    untuk: discord.Member | None = None,
    spotify: str | None = None,
    playlist: str | None = None,
):
    if not PIL_OK:
        await interaction.response.send_message(
            "⚠️ Fitur music card belum tersedia di server bot ini.", ephemeral=True
        )
        return
    # Validasi link Spotify (opsional): harus link spotify.com.
    link_spotify = None
    if spotify:
        link_spotify = spotify.strip()
        if link_spotify and not link_spotify.startswith(("http://", "https://")):
            link_spotify = "https://" + link_spotify
        if not link_spotify or "spotify.com" not in link_spotify:
            await interaction.response.send_message(
                "⚠️ Link Spotify tidak valid — berikan link Spotify (mis. https://open.spotify.com/track/... atau .../playlist/...).",
                ephemeral=True,
            )
            return
    nama_playlist = playlist.strip() if playlist else None
    await interaction.response.defer()
    target = untuk or interaction.user
    avatar_img = await _ambil_avatar(target)
    try:
        jpg = render_music_card(
            nama, lagu, artis, target, avatar_img,
            spotify=link_spotify, playlist=nama_playlist,
        )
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
    if nama_playlist:
        keterangan += f" • Playlist: **{nama_playlist}**"
    if link_spotify:
        keterangan += " • QR Spotify"
    await interaction.followup.send(
        keterangan + "~",
        file=discord.File(io.BytesIO(jpg), filename=nama_file),
    )


# ---------- Ngomong (TTS suara wanita) ----------
# Suara utama: Microsoft Edge TTS, suara wanita Jepang
# ja-JP-NanamiNeural — suara anime stock yang legal (dipakai juga
# oleh bot-bot lain yang bersuara anime).
# GANTI SUARA (permintaan user 5 Des 2026, "pakai suara anime",
# "kaya suara Marin Kitagawa"): sebelumnya id-ID-GadisNeural demi
# kefasihan Bahasa Indonesia. Sekarang Nanami, dengan prosodi
# di-retune ke arah Marin: nada tinggi, cerah, ceria, energetik —
# GAYA saja, bukan kloning. Suara Marin Kitagawa adalah hasil kerja
# voice actress (ada pemiliknya) sehingga TIDAK BOLEH dikloning dan
# tidak ada layanan voice cloning yang ditambahkan; bot yang memakai
# suara Marin langsung memakai kloning tanpa izin (rawan takedown).
# Konsekuensi yang diterima user: Nanami membaca kalimat Indonesia
# dengan aksen Jepang dan sesekali kata terpotong — itu harga suara
# anime. Kalau user minta balik ke Gadis, kembalikan TTS_VOICE ke
# "id-ID-GadisNeural" dan TTS_PITCH/TTS_RATE ke "+40Hz"/"+8%".
# Prosodi dasar (Nanami "tinggi"): pitch +50Hz dan rate +10%
# (lebih tinggi/cepat dari setelan Gadis +40Hz/+8%, biar bernada
# anime yang cerah; emosi "senang"/"semangat" tetap di +55Hz,
# batas atas yang sudah terbukti jalan di produksi).
# Catatan: edge-tts hanya menerima pitch dalam Hz (mis. "+40Hz"),
# bukan persen. Volume menerima persen (mis. "+5%").
# Intonasi mengikuti tanda baca secara alami karena NanamiNeural adalah
# suara neural — modelnya menaikkan nada di kalimat tanya (?),
# memberi penekanan di seru (!), menurunkan nada di titik (.), dan
# jeda di koma (,). Tag SSML seperti <break> TIDAK bisa disisipkan
# (edge-tts meng-escape semua tag jadi teks biasa), jadi intonasi
# dijamin lewat teksnya sendiri: _rapikan_teks_tts merapikan tanda
# baca (tanda seru/tanya berulang diciutkan, baris baru jadi spasi,
# kalimat terakhir dipastikan diakhiri tanda baca) supaya model
# mendapat isyarat intonasi yang jelas.
# Selain itu ada INTONASI BERBASIS EMOSI (lihat _deteksi_emosi_tts
# dan TTS_EMOSI): emosi teks ditebak dengan heuristik ringan (kata
# kunci Bahasa Indonesia + tanda baca + huruf kapital + emoji, tanpa
# API call tambahan supaya /ngomong tetap cepat dan gratis), lalu
# pitch/rate/volume digeser sesuai emosi — senang: lebih tinggi &
# lebih cepat; sedih: lebih rendah & lebih pelan; marah: tegas &
# sedikit lebih cepat; semangat: tinggi & cepat. Deteksi dilakukan
# pada teks ASLI sebelum _rapikan_teks_tts, karena perapian itu
# menciutkan "!!!" jadi "!" (isyarat emosi yang kuat akan hilang).
# edge-tts menghasilkan file MP3 lokal, lalu file itu disajikan lewat
# server HTTP kecil di bot ini supaya Lavalink bisa memutarnya
# (Lavalink hanya bisa memutar dari URL). Alamat server diambil dari
# RAILWAY_PRIVATE_DOMAIN (jaringan privat Railway antar service) atau
# TTS_BASE_URL kalau diisi manual. Kalau edge-tts gagal (mis. layanan
# Microsoft tidak terjangkau), fallback ke Google Translate TTS
# per potong seperti sebelumnya — jadi bot tetap ngomong (fallback ini
# tidak memakai pemetaan emosi karena suaranya fixed).
TTS_MAKS_KARAKTER = 500
TTS_POTONG = 180
TTS_VOICE = "ja-JP-NanamiNeural"
TTS_PITCH = "+50Hz"
TTS_RATE = "+10%"
TTS_VOLUME = "+0%"

# Pemetaan emosi -> prosodi edge-tts (pitch/rate/volume).
# "netral" memakai setelan dasar (TTS_PITCH/TTS_RATE/TTS_VOLUME).
# Nilai dipilih supaya pergeserannya terasa tapi tidak ekstrem:
# sedih turun sampai +25Hz (masih di atas nada dasar, jadi tidak
# terdengar seperti suara lain), marah naik sedikit tapi volumenya
# yang paling keras, semangat yang paling cepat. Pitch emosi dijaga
# tetap <= +55Hz (batas yang sudah terbukti jalan di produksi).
TTS_EMOSI = {
    "senang": {"pitch": "+55Hz", "rate": "+14%", "volume": "+5%"},
    "sedih": {"pitch": "+25Hz", "rate": "-8%", "volume": "-10%"},
    "marah": {"pitch": "+45Hz", "rate": "+12%", "volume": "+10%"},
    "semangat": {"pitch": "+55Hz", "rate": "+15%", "volume": "+5%"},
    "netral": {"pitch": TTS_PITCH, "rate": TTS_RATE, "volume": TTS_VOLUME},
}

# Kata kunci emosi (Bahasa Indonesia, dicocokkan per kata).
# "anjing" ada di marah karena biasa dipakai sebagai makian; kalau
# dipakai sebagai candaan antar teman, skor senang dari kata lain
# biasanya tetap menang karena skor dihitung, bukan sekali cocok.
TTS_EMOSI_KATA = {
    "senang": [
        "senang", "bahagia", "gembira", "asyik", "asik", "seru", "hore",
        "yey", "yeay", "yay", "hebat", "mantap", "keren", "lucu",
        "gemas", "gemes", "suka", "cinta", "makasih", "terima kasih",
        "akhirnya", "alhamdulillah", "haha", "hehe", "wkwk", "xixi",
    ],
    "sedih": [
        "sedih", "kecewa", "sakit", "hancur", "nangis", "menangis",
        "pilu", "galau", "rindu", "kangen", "maaf", "sendiri",
        "capek", "lelah", "hiks", "huhu", "huhuhu",
    ],
    "marah": [
        "marah", "kesal", "kesel", "benci", "sial", "brengsek",
        "bodoh", "tolol", "jancok", "bangsat", "sialan", "dasar",
        "nyebelin", "menyebalkan", "ngeselin", "anjing",
    ],
    "semangat": [
        "semangat", "ayo", "gas", "gaskeun", "letsgo", "pasti bisa",
        "jangan menyerah", "berjuang",
    ],
}
TTS_EMOSI_EMOJI = {
    "senang": ["😂", "😁", "😍", "🥰", "😄", "😆", "🤣"],
    "sedih": ["😢", "😭", "💔", "🥺", "😞"],
    "marah": ["😡", "🤬", "😤"],
    "semangat": ["🔥", "💪", "🎉", "✨"],
}


def _deteksi_emosi_tts(teks: str) -> str:
    """Tebak emosi teks untuk intonasi TTS (heuristik ringan, tanpa
    API call). Mengembalikan salah satu: senang, sedih, marah,
    semangat, netral. Skor: +2 per kata kunci emosi, +1 per emoji
    emosi; tanda baca: '!' menambah senang+semangat, '!!!' (2x '!'
    atau lebih) menambah ekstra, '...' menambah sedih, kata HURUF
    KAPITAL menambah marah+semangat. Seri dimenangkan sesuai urutan
    prioritas marah > semangat > senang > sedih."""
    rendah = teks.lower()
    skor = {"senang": 0, "sedih": 0, "marah": 0, "semangat": 0}
    for emosi, kata_list in TTS_EMOSI_KATA.items():
        for kata in kata_list:
            if re.search(r"\b" + re.escape(kata) + r"\b", rendah):
                skor[emosi] += 2
    for emosi, emoji_list in TTS_EMOSI_EMOJI.items():
        for emo in emoji_list:
            if emo in teks:
                skor[emosi] += 1
    jumlah_seru = teks.count("!")
    if jumlah_seru >= 2:
        skor["senang"] += 2
        skor["semangat"] += 2
    elif jumlah_seru == 1:
        skor["senang"] += 1
        skor["semangat"] += 1
    if "..." in teks or "…" in teks:
        skor["sedih"] += 2
    if re.search(r"\b[A-Z]{3,}\b", teks):
        skor["marah"] += 2
        skor["semangat"] += 1
    for emosi in ("marah", "semangat", "senang", "sedih"):
        if skor[emosi] > 0 and skor[emosi] == max(skor.values()):
            return emosi
    return "netral"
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
    """Buat track TTS untuk teks. Coba edge-tts (NanamiNeural) dulu;
    kalau gagal, fallback ke Google Translate TTS per potong.
    Emosi ditebak dari teks ASLI (sebelum dirapikan) lalu prosodi
    edge-tts digeser sesuai emosi (lihat TTS_EMOSI)."""
    emosi = _deteksi_emosi_tts(teks)
    prosodi = TTS_EMOSI[emosi]
    if EDGE_TTS_OK:
        nama_file = f"{uuid.uuid4().hex}.mp3"
        path = os.path.join(TTS_DIR, nama_file)
        try:
            os.makedirs(TTS_DIR, exist_ok=True)
            await edge_tts.Communicate(
                _rapikan_teks_tts(teks), TTS_VOICE,
                pitch=prosodi["pitch"], rate=prosodi["rate"],
                volume=prosodi["volume"],
            ).save(path)
            print(
                f"[ngomong] emosi: {emosi} "
                f"(pitch {prosodi['pitch']}, rate {prosodi['rate']}, "
                f"volume {prosodi['volume']})"
            )
            url = f"{_tts_base_url()}/tts/{nama_file}"
            daftar, _ = await cari_track(url)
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
            daftar, _ = await cari_track(_url_tts(pot))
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
    # Mode ngobrol aktif di channel yang sama: ucapkan lewat
    # NgobrolVoiceClient (FFmpeg), BUKAN lewat Player Lavalink — dan
    # jangan pakai logika auto-leave /ngomong (sesi ngobrol yang mengatur
    # keluar). Tidak butuh Lavalink di jalur ini.
    if interaction.guild_id in ngobrol_sesi:
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is not None and recv.channel and recv.channel.id == interaction.user.voice.channel.id:
            sesi = ngobrol_sesi[interaction.guild_id]
            ok = await _putar_tts_lewat_recv(sesi, teks, interaction.user.id)
            if ok:
                await interaction.followup.send(f"🔊 \"{teks[:100]}\"")
            else:
                await interaction.followup.send("⚠️ Gagal membuat suara, coba lagi ya~")
            return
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
    # Mode ngobrol aktif: jangan set tts_saja — auto-leave /ngomong akan
    # memutus koneksi voice mode ngobrol. Sesi ngobrol yang mengatur keluar.
    if interaction.guild_id in ngobrol_sesi:
        tts_saja = False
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


# ---------- Mode ngobrol suara (/ngobrol + /stopngobrol) ----------
# Alur: user bicara di voice channel -> voice receive menangkap PCM per
# user -> VAD (deteksi sunyi berbasis energi) menentukan ujaran selesai ->
# PCM di-downsample ke WAV 16kHz mono -> STT lewat Gemini (API yang SAMA
# dengan /chat, tanpa layanan/key baru) -> teks masuk _jawab_chat yang
# sudah ada (riwayat + nama per-user tetap berlaku) -> balasan diucapkan
# lewat helper TTS bersama (intonasi emosi tetap jalan) dan diputar
# LANGSUNG lewat NgobrolVoiceClient (FFmpegPCMAudio).
#
# ARSITEKTUR SINGLE-VOICE-CLIENT (bypass 4006, 5 Des 2026): selama
# /ngobrol aktif di sebuah guild, HANYA NgobrolVoiceClient yang memegang
# voice session guild itu. Player wavelink/Lavalink TIDAK BOLEH connect
# di guild tersebut selama ngobrol jalan — dulu Player manual "hybrid"
# ikut memegang sesi yang sama dan Discord menutup voice WS dengan close
# code 4006 ("session no longer valid") ~1 detik setelah connect.
# Konsekuensinya (disetujui Dika, 5 Des 2026):
#   - Musik saat ngobrol diputar langsung lewat NgobrolVoiceClient
#     (FFmpeg + URL audio langsung via yt-dlp, antrean di NgobrolSesi).
#   - Efek audio Lavalink (8D/slowed/bassboost) TIDAK bisa dipakai selama
#     ngobrol — /8d, /slowed, /bassboost menolak dengan pesan yang jelas.
#   - Setelah /stopngobrol, semua kembali normal (Lavalink boleh connect
#     lagi, efek bisa dipakai lagi).
# Masuk /ngobrol saat musik SUDAH jalan via Player biasa DITOLAK (ganti
# voice client akan memutus musik). Alur yang didukung: /ngobrol dulu,
# lalu /play jalan sambil ngobrol (jalur langsung).
NGOBROL_JEDA_SUNYI = 0.8    # detik sunyi = ujaran dianggap selesai
NGOBROL_MIN_BICARA = 0.5    # detik bicara minimal (lebih pendek = diabaikan: klik/napas)
NGOBROL_MAKS_UJARAN = 30.0  # detik maks per ujaran (dipotong paksa)
NGOBROL_RMS_AMBANG = 400    # ambang energi RMS per frame 20ms (PCM s16, maks 32767)
NGOBROL_PCM_RATE = 48000    # sample rate PCM yang dikirim voice receive
NGOBROL_PCM_CHANNELS = 2    # stereo
NGOBROL_BUFFER_MAKS_DETIK = 40  # cap buffer per user supaya memori aman

STT_INSTRUKSI = (
    "Transkripsikan ucapan dalam audio ini ke teks Bahasa Indonesia. "
    "Jawab HANYA dengan transkripsinya, tanpa penjelasan atau tanda baca tambahan. "
    "Kalau tidak ada ucapan yang jelas, jawab dengan teks kosong."
)


class _NgobrolGagal(Exception):
    """Error yang pesannya memang untuk ditampilkan ke user (ephemeral)."""


# Base class kondisional: kalau voice_recv tidak terpasang, kelas-kelas
# di bawah tetap bisa didefinisikan (warisi object) supaya import main.py
# tidak gagal — /ngobrol menolak duluan lewat VOICE_RECV_OK, jadi kelas
# ini tidak pernah diinstansiasi dalam kondisi itu.
_BaseRecvClient = voice_recv.VoiceRecvClient if VOICE_RECV_OK else object
_BaseSink = voice_recv.AudioSink if VOICE_RECV_OK else object
_BaseDecryptor = PacketDecryptor if VOICE_RECV_OK else object


class _DaveDecryptor(_BaseDecryptor):  # type: ignore[misc]
    """PacketDecryptor voice-recv yang paham DAVE (enkripsi E2EE Discord).

    Dengan DAVE aktif, paket audio punya DUA lapis enkripsi: lapis luar
    klasik (xsalsa20/aead, secret_key sesi) + lapis dalam DAVE (MLS,
    kunci per-pengirim). voice-recv 0.5.2 hanya membuka lapis luar; kelas
    ini membuka lapis dalamnya lewat davey.DaveSession.decrypt.
    URUTAN LAPIS (dikoreksi 4 Des 2026 setelah CryptoError massal di semua
    paket): header extension RTP (mis. audio power) BUKAN bagian dari
    frame DAVE — dia menempel di antara lapis klasik dan lapis DAVE. Jadi
    extension harus di-parse/dibuang dari hasil dekripsi KLASIK dulu,
    BARU dave.decrypt dipanggil dengan frame DAVE murni. Kalau extension
    ikut diteruskan ke dave.decrypt, dekripsi gagal di semua paket.
    Kalau DAVE belum aktif (can_encrypt False), perilakunya identik dengan
    parent (delegasi penuh). RTCP tidak disentuh (tetap klasik).
    PENGAMAN (4 Des 2026): kalau DAVE sudah dinegosiasikan (protocol_version
    > 0) tapi sesi MLS belum siap, paketnya tetap terenkripsi MLS — hasil
    dekripsi klasik BUKAN Opus dan akan membunuh decoder voice-recv
    (OpusError: corrupted stream, router mati, sesi ngobrol putus). Karena
    itu paket dalam kondisi ini DIBUANG (CryptoError — reader menangkap dan
    lanjut) alih-alih diteruskan. Penyebab sesi tidak siap di davey 0.2.0
    adalah breaking change (lihat pin davey==0.1.5 di requirements.txt)."""

    def __init__(self, mode, secret_key, voice_client):
        super().__init__(mode, secret_key)
        self._voice_client = voice_client
        self._kunci_klasik = bytes(secret_key)
        self._log_dave_tahap: set = set()
        # PacketDecryptor.__init__ mengisi atribut instance decrypt_rtp
        # dengan method klasik per-mode; ganti dengan dispatcher kita.
        self.decrypt_rtp = self._decrypt_rtp_dave  # type: ignore[method-assign]

    def _segarkan_kunci(self):
        """Reconnect internal discord.py (mis. setelah voice WS ditutup
        Discord dengan close 4006) mengganti secret_key/mode sesi — box
        klasik yang dibuat di __init__ jadi basi dan semua paket sesudahnya
        gagal dekripsi. Baca ulang dari voice client dan bangun ulang box
        kalau berubah (murah: hanya setup kunci, tanpa I/O). Dipanggil di
        awal tiap paket supaya reconnect di background langsung diikuti."""
        try:
            kunci = bytes(self._voice_client.secret_key or b"")
            mode = getattr(self._voice_client, "mode", self.mode)
        except Exception:
            return
        if mode != self.mode:
            self.mode = mode
            try:
                self.decrypt_rtcp = getattr(self, "_decrypt_rtcp_" + mode)
            except AttributeError:
                pass
        if kunci and kunci != self._kunci_klasik:
            self._kunci_klasik = kunci
            self.update_secret_key(kunci)

    def _log_dave(self, packet, tahap, info=""):
        """Log diagnostik SEKALI per tahap (paket pertama tiap tahap) supaya
        dari log ketahuan apakah sesi DAVE siap dan dekripsi menghasilkan
        Opus yang valid — tanpa membanjiri log."""
        if tahap in self._log_dave_tahap:
            return
        self._log_dave_tahap.add(tahap)
        conn = self._voice_client._connection
        dave = getattr(conn, "dave_session", None)
        print(
            f"[ngobrol][dave] {tahap}: mode={self.mode} "
            f"proto={getattr(conn, 'dave_protocol_version', '?')} "
            f"can_encrypt={getattr(conn, 'can_encrypt', '?')} "
            f"ready={getattr(dave, 'ready', '?') if dave is not None else '-'} "
            f"ssrc={packet.ssrc} {info}"
        )

    def _decrypt_rtp_dave(self, packet):
        self._segarkan_kunci()
        conn = self._voice_client._connection
        dave = getattr(conn, "dave_session", None)
        proto = getattr(conn, "dave_protocol_version", 0) or 0
        if dave is not None and getattr(conn, "can_encrypt", False):
            mentah = self._dekripsi_klasik_tanpa_ext(packet)
            # URUTAN PENTING: header extension RTP BUKAN bagian dari frame
            # DAVE — dia menempel di antara lapis klasik dan lapis DAVE.
            # Buang dulu dari hasil dekripsi klasik, baru dave.decrypt.
            # (Sebelumnya extension ikut diteruskan ke dave.decrypt dan
            # dekripsi gagal di SEMUA paket — 176x CryptoError, sesi mati.)
            if packet.extended:
                offset = packet.update_ext_headers(mentah)
                mentah = mentah[offset:]
            pengirim = self._voice_client._ssrc_to_id.get(packet.ssrc)
            if pengirim is None:
                self._log_dave(
                    packet, "ssrc-tidak-dikenal",
                    f"dikenal={len(self._voice_client._ssrc_to_id)}",
                )
                raise CryptoError("DAVE: ssrc pengirim tidak dikenal")
            try:
                polos = dave.decrypt(pengirim, davey.MediaType.audio, mentah)
            except Exception as e:
                self._log_dave(
                    packet, "dave-gagal",
                    f"{type(e).__name__}: {e} len={len(mentah)} "
                    f"head={mentah[:6].hex()}",
                )
                raise CryptoError(f"DAVE decrypt gagal: {e}") from e
            polos = bytes(polos)
            self._log_dave(packet, "dave-ok", f"len={len(polos)} head={polos[:4].hex()}")
            return polos
        if proto > 0:
            # DAVE dinegosiasikan tapi sesi MLS belum siap: paketnya
            # terenkripsi MLS, jadi hasil dekripsi klasik BUKAN Opus dan
            # akan membunuh decoder (OpusError: corrupted stream).
            # Buang paketnya — reader menangkap CryptoError dan lanjut.
            self._log_dave(packet, "dave-belum-siap", "paket dibuang")
            raise CryptoError("DAVE: sesi belum siap")
        return getattr(self, "_decrypt_rtp_" + self.mode)(packet)

    def _dekripsi_klasik_tanpa_ext(self, packet):
        """Dekripsi lapis luar klasik TANPA menangani header extension
        (extension di-parse/dibuang pemanggil dari hasil ini, SEBELUM
        dave.decrypt — lihat _decrypt_rtp_dave). Meniru _decrypt_rtp_*
        parent per mode."""
        if self.mode == "aead_xchacha20_poly1305_rtpsize":
            packet.adjust_rtpsize()
            nonce = bytearray(24)
            nonce[:4] = packet.nonce
            return bytes(self.box.decrypt(bytes(packet.data), bytes(packet.header), bytes(nonce)))
        if self.mode == "xsalsa20_poly1305_suffix":
            nonce = packet.data[-24:]
            return bytes(self.box.decrypt(bytes(packet.data[:-24]), bytes(nonce)))
        if self.mode == "xsalsa20_poly1305_lite":
            nonce = bytearray(24)
            nonce[:4] = packet.data[-4:]
            return bytes(self.box.decrypt(bytes(packet.data[:-4]), bytes(nonce)))
        nonce = bytearray(24)
        nonce[:12] = packet.header
        return bytes(self.box.decrypt(bytes(packet.data), bytes(nonce)))


class NgobrolVoiceClient(_BaseRecvClient):  # type: ignore[misc]
    """VoiceClient yang bisa MENDENGARKAN (voice receive) sekaligus
    MEMUTAR audio (TTS balasan + musik langsung, lewat VoiceClient.play +
    FFmpegPCMAudio). Satu-satunya voice client di guild selama /ngobrol
    aktif — Player Lavalink TIDAK dipakai di sini (single-voice-client,
    5 Des 2026; Player manual dihapus karena memicu close 4006).

    DAVE AKTIF (default discord.py 2.7): _NgobrolConnectionState yang dulu
    mematikan DAVE sudah DIHAPUS — Discord menutup handshake voice dengan
    4017 kalau client mengiklankan max_dave_protocol_version=0 (4 Des 2026).
    Dekripsi DAVE ditangani _DaveDecryptor (dipasang di listen())."""

    def __init__(self, client, channel):
        super().__init__(client, channel)
        self._payload_state: dict | None = None
        self._payload_server: dict | None = None

    def listen(self, sink, *, after=None):
        super().listen(sink, after=after)
        # Pasang decryptor yang paham DAVE ke reader yang baru dibuat.
        try:
            reader = self._reader
            if reader is not None and getattr(reader, "decryptor", None) is not None:
                reader.decryptor = _DaveDecryptor(self.mode, bytes(self.secret_key), self)
                print(f"[ngobrol] _DaveDecryptor terpasang (mode={self.mode})")
        except Exception as e:
            print(f"[ngobrol] gagal pasang _DaveDecryptor (lanjut dekripsi klasik): {e}")

    async def disconnect(self, *, force=False):
        # DIAGNOSTIK sementara (4 Des 2026, perbaikan-4): /ngobrol mati ~1 detik
        # setelah masuk voice walau dekripsi DAVE sudah jalan (dave-ok, tanpa
        # CryptoError di percobaan 4-5) — lacak SIAPA yang memanggil
        # disconnect() lewat stack trace, lalu jalankan seperti biasa.
        print("[ngobrol] DIAGNOSTIK disconnect() dipanggil; stack:")
        traceback.print_stack()
        # PERBAIKAN bug 'cleanup' (5 Des 2026): signature ini HARUS sama
        # dengan VoiceClient.disconnect di discord.py 2.7.1 —
        # disconnect(self, *, force=False). Dulu override ini memakai
        # signature VoiceConnectionState.disconnect (force/cleanup/wait)
        # lalu meneruskan cleanup=... ke super(), sehingga SELALU
        # TypeError ("got an unexpected keyword argument 'cleanup'") dan
        # recv tidak pernah terputus (/stopngobrol gagal).
        await super().disconnect(force=force)

    async def on_voice_state_update(self, data):
        self._payload_state = data
        # Perbaikan-6: reconnect internal discord.py mengirim
        # change_voice_state(channel=None) dulu sebelum handshake ulang —
        # echo channel=None-nya BUKAN tendangan dari Discord, jadi jangan
        # jadikan pemutus sesi. Tangkap flag-nya SEBELUM super() karena
        # parent membersihkannya saat memproses update ini.
        mengharap_putus = getattr(self._connection, "_expecting_disconnect", False)
        await super().on_voice_state_update(data)
        # (Dulu update ini juga diteruskan ke Player manual — dihapus
        # 5 Des 2026 bersama Player manualnya; tidak ada lagi yang
        # perlu menerima update voice selain recv ini sendiri.)
        h = ngobrol_hybrid.get(self.guild.id)
        if h is not None:
            h["channel"] = getattr(self, "channel", h.get("channel"))
        if not data.get("channel_id") and not mengharap_putus:
            print(f"[ngobrol] DIAGNOSTIK voice state channel=None: {data}")
            # Bot dikeluarkan / dipindah paksa dari voice oleh Discord.
            asyncio.create_task(_ngobrol_putus(self.guild.id))

    async def on_voice_server_update(self, data):
        self._payload_server = data
        await super().on_voice_server_update(data)


def _rms_s16le(frame: bytes) -> float:
    """Energi (RMS) satu frame PCM s16le — dipakai VAD berbasis energi."""
    n = len(frame) // 2
    if n == 0:
        return 0.0
    total = 0
    for (v,) in struct.iter_unpack("<h", frame[: n * 2]):
        total += v * v
    return (total / n) ** 0.5


def _turunkan_ke_16k_mono(pcm: bytes) -> bytes:
    """PCM 48kHz stereo s16le -> 16kHz mono s16le (format yang diminta
    Gemini untuk STT). Pakai audioop (C, cepat) kalau ada; fallback ke
    rata-rata murni Python supaya tidak tergantung library tambahan
    (audioop dihapus dari stdlib Python 3.13, tapi discord.py 2.7.1
    menarik audioop-lts di 3.13)."""
    try:
        import audioop

        mono = audioop.tomono(pcm, 2, 0.5, 0.5)
        out, _ = audioop.ratecv(mono, 2, 1, NGOBROL_PCM_RATE, 16000, None)
        return out
    except Exception:
        pass
    # Fallback murni Python: rata-rata tiap 3 frame stereo, L+R dirata-rata.
    n = len(pcm) // 4  # jumlah frame stereo (L+R)
    hasil = array.array("h")
    ambil = memoryview(pcm).cast("h")
    for i in range(0, n - 2, 3):
        l = (ambil[2 * i] + ambil[2 * i + 2] + ambil[2 * i + 4]) // 3
        r = (ambil[2 * i + 1] + ambil[2 * i + 3] + ambil[2 * i + 5]) // 3
        hasil.append((l + r) // 2)
    return hasil.tobytes()


def _pcm_ke_wav(pcm_16k_mono: bytes) -> bytes:
    """PCM 16kHz mono s16le -> WAV in-memory (stdlib wave)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm_16k_mono)
    return buf.getvalue()


def _siapkan_audio_stt(pcm: bytes) -> bytes:
    """Satu langkah (dijalankan di thread): PCM 48kHz stereo -> WAV 16kHz
    mono siap kirim ke Gemini. Ujaran dipotong maks NGOBROL_MAKS_UJARAN
    detik (diambil dari awal)."""
    maks_byte = int(NGOBROL_PCM_RATE * NGOBROL_PCM_CHANNELS * 2 * NGOBROL_MAKS_UJARAN)
    return _pcm_ke_wav(_turunkan_ke_16k_mono(pcm[:maks_byte]))


async def _transkripsi_gemini(wav_bytes: bytes) -> str:
    """Transkripsi audio WAV (16kHz mono) lewat Gemini — API yang SAMA
    dengan chat AI (/chat), model yang sama (GEMINI_MODEL), tanpa layanan
    STT / API key baru."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=GEMINI_API_KEY)
    resp = await client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=[
            types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
            STT_INSTRUKSI,
        ],
    )
    return (resp.text or "").strip()


class _SinkNgobrol(_BaseSink):  # type: ignore[misc]
    """Sink voice receive untuk mode ngobrol: kumpulkan PCM per user.
    write() dipanggil dari THREAD pembaca UDP (bukan event loop), jadi di
    sini HANYA simpan byte + hitung energi dengan lock — jangan panggil
    API Discord / asyncio dari sini. Suara bot sendiri & bot lain diabaikan."""

    def __init__(self):
        super().__init__()
        self._kunci = threading.Lock()
        self.buffer: dict[int, bytearray] = {}
        self.terakhir: dict[int, float] = {}
        self.bicara: dict[int, float] = {}  # detik bicara terdeteksi (akumulasi)

    def wants_opus(self) -> bool:
        return False  # minta PCM hasil decode (48kHz stereo s16le)

    def write(self, user, data) -> None:
        if user is None or getattr(user, "bot", False):
            return
        pcm = getattr(data, "pcm", b"") if data is not None else b""
        if not pcm:
            return
        now = time.monotonic()
        with self._kunci:
            buf = self.buffer.setdefault(user.id, bytearray())
            buf += pcm
            self.terakhir[user.id] = now
            # Hitung energi per frame 20ms (3840 byte) untuk VAD.
            if _rms_s16le(pcm[: NGOBROL_PCM_RATE // 50 * NGOBROL_PCM_CHANNELS * 2]) >= NGOBROL_RMS_AMBANG:
                self.bicara[user.id] = self.bicara.get(user.id, 0.0) + 0.02
            # Cap buffer (maks ~40 detik) supaya memori tidak membengkak
            # kalau seseorang bicara tanpa henti.
            maks = NGOBROL_PCM_RATE * NGOBROL_PCM_CHANNELS * 2 * NGOBROL_BUFFER_MAKS_DETIK
            if len(buf) > maks:
                del buf[: len(buf) - maks]

    def cleanup(self) -> None:
        with self._kunci:
            self.buffer.clear()
            self.terakhir.clear()
            self.bicara.clear()

    def siap_diproses(self) -> list[int]:
        """User yang ujarannya dianggap selesai (sunyi >= JEDA_SUNYI)."""
        now = time.monotonic()
        with self._kunci:
            return [
                uid
                for uid, last in list(self.terakhir.items())
                if now - last >= NGOBROL_JEDA_SUNYI
            ]

    def ambil_ujaran(self, user_id: int) -> tuple[bytes, float]:
        """Ambil + kosongkan buffer user. Mengembalikan (pcm, detik_bicara)."""
        with self._kunci:
            buf = self.buffer.pop(user_id, None)
            self.terakhir.pop(user_id, None)
            detik = self.bicara.pop(user_id, 0.0)
        return (bytes(buf) if buf else b"", detik)


@dataclass
class NgobrolSesi:
    """Satu sesi ngobrol suara per server."""

    guild_id: int
    channel_teks: discord.abc.Messageable
    sink: _SinkNgobrol
    aktif: bool = True
    sibuk: bool = False  # sedang memproses 1 ujaran (STT/chat/TTS)
    sibuk_sejak: float = 0.0
    # Kapan voice pertama kali ketahuan putus (monotonic) — pengawas memberi
    # tenggang 30 detik supaya reconnect internal (mis. close 4006) sempat
    # handshake ulang sebelum sesi dimatikan (perbaikan-6).
    putus_sejak: float = 0.0
    tugas_pemroses: asyncio.Task | None = None
    # --- Pemutaran langsung (single-voice-client, 5 Des 2026) ---
    # Antrean musik yang diputar lewat NgobrolVoiceClient + FFmpeg
    # (tanpa Lavalink). Item = {"judul","artis","url","stream_dari",
    # "query","durasi","thumbnail","requester_id","stream_url"}.
    # "url" = URL untuk ditampilkan; "stream_dari" = URL YouTube untuk
    # yt-dlp (atau URL stream langsung googlevideo); "query" = kalau
    # item baru berupa kata kunci (playlist) dan belum di-resolve.
    antrean_langsung: list = field(default_factory=list)
    # Lagu langsung yang sedang diputar (None kalau tidak ada / dijeda TTS).
    lagu_langsung: dict | None = None
    # True saat balasan TTS sedang diucapkan — pemutaran langsung ditahan
    # (callback after tidak lanjut ke lagu berikut; lagu yang terpotong
    # dimasukkan lagi ke depan antrean setelah TTS selesai).
    tahan_langsung: bool = False
    # Kunci supaya hanya satu task yang menjalankan _mainkan_langsung_berikutnya.
    kunci_langsung: asyncio.Lock = field(default_factory=asyncio.Lock)


ngobrol_sesi: dict[int, NgobrolSesi] = {}
# Per server: {"recv": NgobrolVoiceClient, "channel": VoiceChannel}.
# TIDAK ADA lagi "player" di sini (single-voice-client, 5 Des 2026):
# Player Lavalink manual DIHAPUS — _buat_player_manual dihapus karena
# kehadirannya di sesi yang sama yang memicu close 4006 dari Discord.
ngobrol_hybrid: dict[int, dict] = {}


async def _siapkan_voice_ngobrol(guild, channel):
    """Siapkan koneksi voice untuk mode ngobrol. Mengembalikan hybrid
    {"recv": ..., "channel": ...} — TIDAK ADA player (single-voice-client,
    5 Des 2026). Kasus:
    A. Voice client sudah NgobrolVoiceClient & terhubung -> pakai lagi.
    B. Voice client Player tapi idle (tidak jalan, antrean kosong) ->
       disconnect Player dulu (tidak ada yang hilang), lalu connect baru.
    C. Belum terhubung -> connect baru sebagai NgobrolVoiceClient.
    D. Player sedang memutar lagu / antrean berisi -> _NgobrolGagal
       (musik harus dimatikan dulu; ganti voice client memutus musik)."""
    vc = guild.voice_client
    if isinstance(vc, NgobrolVoiceClient):
        if vc.is_connected():
            hybrid = ngobrol_hybrid.get(guild.id)
            if hybrid is not None and hybrid.get("recv") is vc:
                return hybrid
            # recv nyangkut tanpa hybrid (sesi lama) — daftarkan ulang
            # saja, tanpa membuat Player (dilarang saat ngobrol).
            hybrid = {"recv": vc, "channel": channel}
            ngobrol_hybrid[guild.id] = hybrid
            return hybrid
        try:
            await vc.disconnect()
        except Exception:
            pass
    elif isinstance(vc, wavelink.Player):
        if vc.playing or vc.paused or len(vc.queue) > 0:
            raise _NgobrolGagal(
                "musik lagi jalan — /stop dulu, baru /ngobrol, habis itu /play lagi "
                "biar musik tetap jalan sambil ngobrol~"
            )
        try:
            await vc.disconnect()
        except Exception as e:
            print(f"[ngobrol] gagal disconnect player lama: {e}")
    elif vc is not None:
        raise _NgobrolGagal("bot sedang terhubung dengan voice client yang tidak dikenal")
    # Beri jeda 1 detik setelah memutuskan voice client lama supaya echo
    # gateway (VOICE_STATE_UPDATE channel=None) sempat tiba dan diproses
    # selagi belum ada client baru — kalau tidak, echo itu bisa membunuh
    # client baru yang baru saja connect (perbaikan-6).
    await asyncio.sleep(1.0)
    # Connect baru sebagai VoiceRecvClient.
    # reconnect=True (perbaikan-6, 4 Des 2026): Discord menutup voice WS
    # dengan close code 4006 ~1 detik setelah connect ("session no longer
    # valid") dan discord.py 2.7.1 TIDAK menangani kode itu — dengan
    # reconnect=False sesi langsung mati tanpa coba lagi. Dengan
    # reconnect=True, _poll_voice_ws mengulang handshake sendiri (backoff)
    # di background dan sesi kembali tanpa perlu /ngobrol ulang.
    # Dekriptor mengikuti kunci baru lewat _segarkan_kunci() di
    # _DaveDecryptor; pengawas memberi tenggang 30 detik untuk reconnect.
    recv = None
    galat_terakhir: Exception | None = None
    for percobaan in range(3):
        try:
            recv = await channel.connect(cls=NgobrolVoiceClient, timeout=15, reconnect=True)
            break
        except Exception as e:
            galat_terakhir = e
            print(f"[ngobrol] connect gagal (percobaan {percobaan + 1}/3): {e}")
            try:
                vc_lama = guild.voice_client
                if isinstance(vc_lama, NgobrolVoiceClient):
                    await vc_lama.disconnect()
            except Exception:
                pass
            await asyncio.sleep(1.0)
    if recv is None:
        raise _NgobrolGagal(f"tidak bisa masuk voice channel: {galat_terakhir}")
    # TIDAK ADA lagi pembuatan Player manual di sini (single-voice-client):
    # dulu _buat_player_manual me-replay payload voice ke Player Lavalink
    # — dan Player itu yang memegang sesi voice kedua sehingga Discord
    # menutup WS recv dengan 4006. Musik + TTS sekarang lewat recv ini.
    hybrid = {"recv": recv, "channel": channel}
    ngobrol_hybrid[guild.id] = hybrid
    return hybrid


async def _akhiri_ngobrol(guild_id: int, *, tinggalkan_voice: bool = True,
                          paksa: bool = False, pesan: str | None = None):
    """Matikan mode ngobrol suara di server.
    Arsitektur single-voice-client (5 Des 2026): HANYA NgobrolVoiceClient
    yang memegang voice. Musik langsung + TTS hidup DI DALAM sesi ini,
    jadi mematikan sesi = musik langsung ikut berhenti dan bot selalu
    keluar dari voice (tidak ada lagi Player Lavalink yang perlu
    dipertahankan seperti dulu).
    - tinggalkan_voice=False: hanya matikan sesi (dipakai pengawas saat
      voice sudah putus sendiri); recv sudah tidak terhubung.
    - paksa: tidak lagi dipakai (dulu: keluar walau musik Lavalink jalan);
      dipertahankan supaya pemanggil lama (/leave, pastikan_player) tidak
      berubah."""
    sesi = ngobrol_sesi.pop(guild_id, None)
    hybrid = ngobrol_hybrid.pop(guild_id, None)
    if sesi is not None:
        sesi.aktif = False
        if sesi.tugas_pemroses is not None:
            sesi.tugas_pemroses.cancel()
        try:
            if hybrid is not None and hybrid.get("recv") is not None:
                hybrid["recv"].stop_listening()
        except Exception:
            pass
        sesi.sibuk = False
        sesi.antrean_langsung.clear()
        sesi.lagu_langsung = None
    if pesan and sesi is not None:
        try:
            await sesi.channel_teks.send(pesan)
        except Exception:
            pass
    if not tinggalkan_voice or hybrid is None:
        return
    recv = hybrid.get("recv")
    if recv is not None:
        try:
            await recv.disconnect()
        except Exception as e:
            print(f"[ngobrol] gagal disconnect recv: {e}")


async def _ngobrol_putus(guild_id: int):
    """Bot dikeluarkan/dipindah paksa dari voice oleh Discord — bersihkan
    sesi ngobrol (tanpa mengirim pesan; channel teks mungkin tidak relevan)."""
    sesi = ngobrol_sesi.pop(guild_id, None)
    if sesi is not None:
        sesi.aktif = False
        if sesi.tugas_pemroses is not None:
            sesi.tugas_pemroses.cancel()
    ngobrol_hybrid.pop(guild_id, None)


# ---------- Pemutaran langsung saat ngobrol (single-voice-client) ----------
# Semua audio saat /ngobrol aktif diputar lewat NgobrolVoiceClient
# (discord.py VoiceClient.play + FFmpegPCMAudio) — TANPA Lavalink.
# Butuh binary ffmpeg di container (lihat Dockerfile). Kalau ffmpeg tidak
# ada, recv.play() gagal dan dicatat di log; sesi ngobrol tetap jalan
# (mendengarkan + chat teks), hanya suaranya yang tidak keluar.


def _filter_volume_ffmpeg(state) -> str:
    """Satu-satunya penyesuaian audio FFmpeg saat ngobrol: volume.
    Efek 8D/slowed/bassboost SENGAJA tidak dipetakan ke FFmpeg (disetujui
    Dika, 5 Des 2026) — efek itu milik Lavalink dan tidak ada di jalur
    langsung ini; /8d, /slowed, /bassboost menolak selama ngobrol."""
    return f"volume={max(0, min(100, state.volume)) / 100:.2f}"


def _sumber_ffmpeg_langsung(stream_url: str, state) -> discord.FFmpegPCMAudio:
    """Sumber audio FFmpeg untuk satu URL stream. before_options membuat
    FFmpeg menyambung ulang sendiri kalau stream HTTP terputus sebentar."""
    return discord.FFmpegPCMAudio(
        stream_url,
        before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
        options=f"-vn -af {_filter_volume_ffmpeg(state)}",
    )


def _item_langsung_dari_track(t: wavelink.Playable, requester_id: int = 0) -> dict:
    """Ubah satu track hasil cari_track (Lavalink, hanya dipakai untuk
    RESOLUSI) menjadi item antrean langsung. "url" untuk ditampilkan;
    "stream_dari" adalah URL YouTube (t.uri) untuk yt-dlp — BUKAN
    extras.url (untuk track Spotify itu URL spotify.com yang tidak bisa
    di-stream yt-dlp). Kalau uri-nya sudah URL stream langsung
    (googlevideo.com, hasil langkah yt-dlp di cari_track), dipakai apa adanya."""
    info = info_track(t)
    return {
        "judul": info["judul"],
        "artis": info["artis"],
        "url": info["url"],
        "stream_dari": t.uri or info["url"],
        "query": None,
        "durasi": info["durasi"],
        "thumbnail": info["thumbnail"],
        "requester_id": requester_id or info["requester_id"],
        "stream_url": None,
    }


def _item_langsung_dari_query(judul: str, query: str, requester_id: int = 0) -> dict:
    """Item antrean langsung yang belum di-resolve (mis. lagu playlist):
    query-nya dicari lewat cari_track saat gilirannya tiba."""
    return {
        "judul": judul,
        "artis": "",
        "url": "",
        "stream_dari": "",
        "query": query,
        "durasi": 0,
        "thumbnail": "",
        "requester_id": requester_id,
        "stream_url": None,
    }


def _antrekan_langsung(sesi: NgobrolSesi, items: list[dict]) -> bool:
    """Masukkan item ke antrean langsung. Kembalikan True kalau antrean
    tadinya kosong dan tidak ada yang sedang diputar (item pertama akan
    langsung diputar); False kalau masuk antrean di belakang."""
    hybrid = ngobrol_hybrid.get(sesi.guild_id)
    recv = hybrid.get("recv") if hybrid else None
    mulai = (
        not sesi.antrean_langsung
        and sesi.lagu_langsung is None
        and recv is not None
        and not recv.is_playing()
        and not recv.is_paused()
        and not sesi.tahan_langsung  # TTS balasan jalan -> jangan klaim langsung mulai
    )
    sesi.antrean_langsung.extend(items)
    if mulai:
        asyncio.create_task(_mainkan_langsung_berikutnya(sesi))
    return mulai


async def _mainkan_langsung_berikutnya(sesi: NgobrolSesi):
    """Mainkan lagu berikutnya dari antrean langsung via NgobrolVoiceClient.
    Dipanggil saat lagu baru masuk antrean dan saat satu lagu habis
    (callback after). Aman dipanggil berkali-kali: langsung kembali kalau
    sesi mati / TTS sedang jalan / sudah ada yang diputar."""
    try:
        if not sesi.aktif:
            return
        async with sesi.kunci_langsung:
            hybrid = ngobrol_hybrid.get(sesi.guild_id)
            recv = hybrid.get("recv") if hybrid else None
            if recv is None or not recv.is_connected():
                return
            if sesi.tahan_langsung:
                return  # balasan TTS sedang diucapkan — jangan rebut audio
            if sesi.lagu_langsung is not None:
                return
            if recv.is_playing() or recv.is_paused():
                return
            while sesi.antrean_langsung:
                item = sesi.antrean_langsung.pop(0)
                stream = item.get("stream_url")
                if not stream:
                    # Resolve dulu: query -> cari_track -> URL YouTube ->
                    # yt-dlp (stream_url_youtube, pakai cookies YouTube).
                    if item.get("query"):
                        try:
                            daftar, _ = await cari_track(item["query"])
                        except Exception:
                            daftar = []
                        if not daftar:
                            try:
                                await sesi.channel_teks.send(
                                    f"⚠️ **{item['judul']}** tidak ketemu — dilewati ya."
                                )
                            except Exception:
                                pass
                            continue
                        t = daftar[0]
                        info = info_track(t)
                        item.update({
                            "judul": info["judul"], "artis": info["artis"],
                            "url": info["url"], "stream_dari": t.uri or info["url"],
                            "durasi": info["durasi"], "thumbnail": info["thumbnail"],
                        })
                    sumber = item.get("stream_dari") or item.get("url") or ""
                    if not sumber:
                        continue
                    if "googlevideo.com" in sumber:
                        stream = sumber  # sudah URL stream langsung
                    else:
                        stream = await stream_url_youtube(sumber)
                    if not stream:
                        print(f"[ngobrol] gagal ambil stream untuk {item.get('judul')}")
                        try:
                            await sesi.channel_teks.send(
                                f"⚠️ **{item['judul']}** gagal dimuat — dilewati ya."
                            )
                        except Exception:
                            pass
                        continue
                    item["stream_url"] = stream
                sesi.lagu_langsung = item

                def _setelah(err, _sesi=sesi):
                    if err:
                        print(f"[ngobrol] error pemutaran langsung: {err}")
                    _sesi.lagu_langsung = None
                    if _sesi.aktif and not _sesi.tahan_langsung:
                        asyncio.run_coroutine_threadsafe(
                            _mainkan_langsung_berikutnya(_sesi), bot.loop
                        )

                try:
                    sumber = _sumber_ffmpeg_langsung(stream, get_state(sesi.guild_id))
                except Exception as e:
                    # Gagal membuat sumber FFmpeg (mis. ffmpeg tidak ada):
                    # jangan habiskan antrean — masalahnya sistemik.
                    print(f"[ngobrol] gagal buat sumber FFmpeg (ffmpeg hilang?): {e}")
                    sesi.lagu_langsung = None
                    break
                try:
                    recv.play(sumber, after=_setelah)
                except Exception as e:
                    print(f"[ngobrol] gagal memutar langsung: {e}")
                    sesi.lagu_langsung = None
                    continue  # coba lagu berikutnya
                try:
                    teks_status = (
                        f"♪ {item['judul']} - {item['artis']}" if item.get("artis")
                        else f"♪ {item['judul']}"
                    )
                    await atur_status_voice(recv, teks_status)
                    await sesi.channel_teks.send(
                        f"Memutar **{item['judul']}** — {item['artis']}~" if item.get("artis")
                        else f"Memutar **{item['judul']}**~"
                    )
                except Exception:
                    pass
                return
    except Exception as e:
        print(f"[ngobrol] gagal mainkan lagu berikutnya: {e}")
        traceback.print_exc()


async def _putar_langsung_dari_chat(guild: discord.Guild,
                                    text_channel: discord.abc.Messageable,
                                    requester: discord.Member,
                                    masukan: str) -> bool:
    """Versi putar_dari_chat untuk mode ngobrol: resolusi lagunya SAMA
    (cari_track / ambil_spotify / cari_banyak — Lavalink hanya dipakai
    untuk MENCARI, bukan memutar), tapi antreannya antrean langsung dan
    pemutarannya lewat NgobrolVoiceClient. Mengembalikan True kalau lagu
    berhasil masuk antrean."""
    sesi = ngobrol_sesi.get(guild.id)
    if sesi is None:
        return False
    requester_id = requester.id
    items: list[dict] = []
    total = 0
    nama_pl: str | None = None
    m = SPOTIFY_RE.search(masukan)
    if m:
        jenis, sid = m.group(1), m.group(2)
        info_sp, nama_pl, _cover_pl = await ambil_spotify(jenis, sid)
        if not info_sp:
            await text_channel.send(
                "Hmm, link Spotify-nya tidak bisa dibaca. Coba link track / playlist / album lain ya."
            )
            return False
        total = len(info_sp)
        hasil_cari = await cari_banyak([x["query"] for x in info_sp])
        for info, t in zip(info_sp, hasil_cari):
            if not t:
                continue
            items.append(_item_langsung_dari_track(t, requester_id))
        if not items:
            await text_channel.send(
                "Tidak ketemu audio untuk lagu-lagu Spotify itu — Lavalink tidak "
                "merespons. Coba lagi sebentar ya~"
            )
            return False
    elif YOUTUBE_RE.search(masukan) or URL_RE.match(masukan):
        daftar, nama_pl = await cari_track(masukan)
        if not daftar:
            await text_channel.send(
                "Link-nya tidak bisa dibuka — mungkin sumbernya sedang memblokir "
                "server bot. Coba link lain atau pakai judul lagunya~"
            )
            return False
        daftar = daftar[:100]
        items = [_item_langsung_dari_track(t, requester_id) for t in daftar]
        total = len(items)
    else:
        daftar, _ = await cari_track(masukan)
        if not daftar:
            await text_channel.send(
                f"Tidak ketemu audio untuk \"{masukan}\" di YouTube Music. "
                "Coba lagi sebentar ya~"
            )
            return False
        items = [_item_langsung_dari_track(daftar[0], requester_id)]
        total = 1
    mulai = _antrekan_langsung(sesi, items)
    if len(items) == 1:
        # Kalau langsung diputar, pengumumannya dikirim
        # _mainkan_langsung_berikutnya saat lagu benar-benar mulai;
        # kalau antre, beri tahu di sini.
        if not mulai:
            info = items[0]
            await text_channel.send(
                f"Ditambahkan ke antrean: **{info['judul']}** — {info['artis']}~"
                if info.get("artis")
                else f"Ditambahkan ke antrean: **{info['judul']}**~"
            )
    else:
        tambahan = f" ({total - len(items)} tidak ketemu)" if total > len(items) else ""
        await text_channel.send(
            f"Nambahin playlist **{nama_pl or 'Playlist'}** ({len(items)} lagu) "
            f"ke antrean~{tambahan}"
        )
    return True


async def _loop_pemroses_ngobrol(sesi: NgobrolSesi):
    """Periksa buffer tiap user tiap 100ms; kalau ada ujaran yang selesai
    (sunyi >= JEDA_SUNYI dan bicara >= MIN_BICARA), proses satu per satu
    (sibuk = 1 ujaran dalam satu waktu; ujaran lain yang datang bersamaan
    dibuang supaya tidak menumpuk)."""
    try:
        while sesi.aktif:
            await asyncio.sleep(0.1)
            if not sesi.aktif:
                break
            for uid in sesi.sink.siap_diproses():
                if not sesi.aktif:
                    break
                pcm, detik_bicara = sesi.sink.ambil_ujaran(uid)
                if not pcm or detik_bicara < NGOBROL_MIN_BICARA:
                    continue  # cuma bunyi klik / napas / sunyi
                if sesi.sibuk:
                    print(f"[ngobrol] sibuk, ujaran dari {uid} dibuang")
                    continue
                sesi.sibuk = True
                sesi.sibuk_sejak = time.monotonic()
                asyncio.create_task(_proses_ujaran(sesi, uid, pcm))
    except asyncio.CancelledError:
        pass


async def _proses_ujaran(sesi: NgobrolSesi, user_id: int, pcm: bytes):
    """Satu ujaran penuh: STT Gemini -> _jawab_chat -> tampilkan di text
    channel -> ucapkan balasan di voice -> kalau ada [PUTAR:] putar lagunya."""
    guild = bot.get_guild(sesi.guild_id)
    try:
        wav = await asyncio.to_thread(_siapkan_audio_stt, pcm)
        try:
            teks = await _transkripsi_gemini(wav)
        except Exception as e:
            print(f"[ngobrol] STT Gemini gagal: {e}")
            try:
                await sesi.channel_teks.send(
                    "Aduh, kupingku lagi nggak bisa denger nih — coba ngomong lagi bentar lagi ya~"
                )
            except Exception:
                pass
            return
        teks = (teks or "").strip()
        if len(teks) < 2 or not re.search(r"[A-Za-z]", teks):
            return  # bukan ucapan yang jelas — diam saja
        member = guild.get_member(user_id) if guild else None
        nama = member.display_name if member else None
        username = member.name if member else None
        try:
            balasan = await _jawab_chat(user_id, teks, nama=nama, username=username)
        except Exception as e:
            print(f"[ngobrol] Gemini gagal: {e}")
            try:
                await sesi.channel_teks.send(
                    "Aduh, otakku lagi nge-lag nih — coba ngomong lagi bentar lagi ya~"
                )
            except Exception:
                pass
            return
        teks_bersih, query_putar = _ambil_perintah_putar(balasan)
        if not teks_bersih:
            teks_bersih = "Siap, aku puterin~"
        memori_chat[user_id].append({"role": "user", "content": teks})
        memori_chat[user_id].append({"role": "assistant", "content": teks_bersih})
        # Tampilkan obrolan di text channel juga (biar kelihatan apa yang
        # didengar + dijawab), lalu ucapkan balasannya di voice.
        try:
            await sesi.channel_teks.send(
                f"🎤 **{nama or 'Kamu'}**: {teks[:300]}\n{teks_bersih[:1600]}"
            )
        except Exception:
            pass
        await _putar_tts_lewat_recv(sesi, teks_bersih, user_id)
        if query_putar and guild is not None and member is not None:
            voice_state = member.voice
            vc = voice_state.channel if voice_state else None
            if vc is None:
                try:
                    await sesi.channel_teks.send(
                        f"Eh tapi {nama}, kamu belum masuk voice channel nih — "
                        "masuk dulu, baru aku bisa muterin lagunya~"
                    )
                except Exception:
                    pass
            else:
                try:
                    await putar_dari_chat(guild, vc, sesi.channel_teks, member, query_putar)
                except Exception as e:
                    print(f"[ngobrol] gagal putar dari ngobrol suara: {e}")
    finally:
        sesi.sibuk = False
        sesi.sibuk_sejak = 0.0


async def _siapkan_audio_tts(teks: str) -> list[tuple[str, str | None]]:
    """Siapkan audio TTS sebagai daftar (url, berkas_lokal) yang bisa
    diputar LANGSUNG dengan FFmpegPCMAudio — tanpa Lavalink.
    Jalur yang sama seperti _buat_track_tts (edge-tts NanamiNeural +
    intonasi emosi dulu, fallback Google TTS per potong), tapi hasilnya
    URL mentah, bukan track Lavalink. Berkas lokal dihapus pemanggil
    setelah selesai diputar."""
    emosi = _deteksi_emosi_tts(teks)
    prosodi = TTS_EMOSI[emosi]
    if EDGE_TTS_OK:
        nama_file = f"{uuid.uuid4().hex}.mp3"
        path = os.path.join(TTS_DIR, nama_file)
        try:
            os.makedirs(TTS_DIR, exist_ok=True)
            await edge_tts.Communicate(
                _rapikan_teks_tts(teks), TTS_VOICE,
                pitch=prosodi["pitch"], rate=prosodi["rate"],
                volume=prosodi["volume"],
            ).save(path)
            print(
                f"[ngomong] emosi: {emosi} "
                f"(pitch {prosodi['pitch']}, rate {prosodi['rate']}, "
                f"volume {prosodi['volume']})"
            )
            return [(f"{_tts_base_url()}/tts/{nama_file}", path)]
        except Exception as e:
            print(f"[ngomong] edge-tts gagal: {e}")
            _hapus_file_tts(path)
    # Fallback: Google Translate TTS per potong (URL langsung, FFmpeg bisa baca).
    return [
        (_url_tts(pot), None)
        for pot in _bagi_teks_tts(_rapikan_teks_tts(teks))
    ]


async def _putar_tts_lewat_recv(sesi: NgobrolSesi, teks: str, user_id: int) -> bool:
    """Ucapkan teks di voice lewat NgobrolVoiceClient (FFmpegPCMAudio),
    BUKAN lewat Lavalink (single-voice-client, 5 Des 2026). Intonasi
    emosi tetap jalan (lewat _siapkan_audio_tts). Kalau musik langsung
    sedang jalan, musik diinterupsi (lagunya disimpan) lalu dimasukkan
    lagi ke depan antrean setelah balasan selesai — posisi lagu tidak
    dipertahankan (mulai dari awal). Mengembalikan True kalau balasan
    selesai diucapkan."""
    hybrid = ngobrol_hybrid.get(sesi.guild_id)
    recv = hybrid.get("recv") if hybrid else None
    if recv is None or not recv.is_connected():
        return False
    daftar = await _siapkan_audio_tts(teks)
    if not daftar:
        print("[ngobrol] gagal membuat TTS balasan")
        return False
    # Interupsi musik langsung yang sedang jalan.
    lanjut = sesi.lagu_langsung
    sesi.lagu_langsung = None
    sesi.tahan_langsung = True
    berhasil = False
    try:
        if recv.is_playing() or recv.is_paused():
            recv.stop()
            await asyncio.sleep(0.2)  # beri waktu thread audio berhenti
        for url, berkas in daftar:
            if not sesi.aktif:
                break
            selesai = asyncio.Event()

            def _setelah(err, _ev=selesai):
                if err:
                    print(f"[ngobrol] TTS error: {err}")
                bot.loop.call_soon_threadsafe(_ev.set)

            try:
                recv.play(
                    discord.FFmpegPCMAudio(
                        url,
                        before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
                        options="-vn",
                    ),
                    after=_setelah,
                )
            except Exception as e:
                print(f"[ngobrol] gagal memutar TTS: {e}")
                break
            try:
                await asyncio.wait_for(selesai.wait(), timeout=180)
                berhasil = True
            except asyncio.TimeoutError:
                print("[ngobrol] timeout menunggu TTS selesai")
                break
            finally:
                _hapus_file_tts(berkas)
    finally:
        sesi.tahan_langsung = False
    # Lanjutkan lagu yang tadi diinterupsi (dari awal) + lagu yang masuk
    # antrean selama TTS jalan.
    if sesi.aktif:
        if lanjut is not None:
            sesi.antrean_langsung.insert(0, lanjut)
        asyncio.create_task(_mainkan_langsung_berikutnya(sesi))
    return berhasil


@tasks.loop(seconds=10)
async def _jaga_ngobrol():
    """Pengawas mode ngobrol: matikan sesi kalau voice channel kosong
    (tinggal bot sendiri) atau bot sudah tidak terhubung; lepas kunci
    sibuk yang nyangkut (>3 menit)."""
    for guild_id in list(ngobrol_sesi.keys()):
        sesi = ngobrol_sesi.get(guild_id)
        if sesi is None:
            continue
        guild = bot.get_guild(guild_id)
        if guild is None:
            await _akhiri_ngobrol(guild_id, tinggalkan_voice=True)
            continue
        hybrid = ngobrol_hybrid.get(guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is None or not recv.is_connected():
            # Perbaikan-6: jangan langsung mematikan sesi kalau voice
            # sempat putus — reconnect internal (close 4006) butuh beberapa
            # detik untuk handshake ulang. Baru matikan kalau putus terus
            # lebih dari 30 detik.
            sekarang = time.monotonic()
            if not sesi.putus_sejak:
                sesi.putus_sejak = sekarang
                continue
            if sekarang - sesi.putus_sejak < 30:
                continue
            print(f"[ngobrol] sesi {guild_id} mati: voice terputus")
            await _akhiri_ngobrol(guild_id, tinggalkan_voice=False)
            continue
        sesi.putus_sejak = 0.0
        channel = getattr(recv, "channel", None)
        if channel is not None:
            manusia = [m for m in channel.members if not m.bot]
            if not manusia:
                await _akhiri_ngobrol(
                    guild_id, tinggalkan_voice=True,
                    pesan="Kok sepi... pada keluar semua ya. Aku keluar dari voice dulu ya~",
                )
                continue
        if sesi.sibuk and sesi.sibuk_sejak and time.monotonic() - sesi.sibuk_sejak > 180:
            print(f"[ngobrol] lepas kunci sibuk yang nyangkut (guild {guild_id})")
            sesi.sibuk = False
            sesi.sibuk_sejak = 0.0


async def _defer_amankan(interaction: discord.Interaction) -> bool:
    """Defer interaction dengan aman (dipakai /ngobrol).
    Kalau interaction sudah di-acknowledge (HTTPException 40060 — mis.
    dua replika bot sempat hidup bersamaan saat deploy, atau Discord
    mengirim interaction yang sama dua kali), JANGAN crash: followup
    tetap bisa dikirim karena interaction-nya memang sudah di-ack.
    Kembalikan False hanya kalau defer gagal total karena sebab lain."""
    if interaction.response.is_done():
        return True
    try:
        await interaction.response.defer()
        return True
    except discord.HTTPException as e:
        if getattr(e, "code", None) == 40060:
            print("[ngobrol] defer 40060: interaction sudah di-acknowledge, lanjut ke followup")
            return True
        print(f"[ngobrol] defer gagal: {e}")
        return False


@bot.tree.command(
    name="ngobrol",
    description="Ngobrol suara dengan ATHENIA di voice channel (bot mendengarkan & menjawab pakai suara)",
)
async def ngobrol(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Perintah ini cuma bisa dipakai di server ya~", ephemeral=True
        )
        return
    if not VOICE_RECV_OK:
        await interaction.response.send_message(
            "Ehh, fitur ngobrol suara belum tersedia di server bot ini — "
            "library voice receive belum terpasang. Bilangin Dika ya~",
            ephemeral=True,
        )
        return
    if not OPUS_OK:
        await interaction.response.send_message(
            "Ehh, botku belum bisa dengerin suara nih — library opus belum "
            "terpasang di server. Bilangin Dika ya~",
            ephemeral=True,
        )
        return
    if not GEMINI_API_KEY:
        await interaction.response.send_message(
            "Ehh, otak ngobrolku belum dipasang nih — API key Gemini belum ada "
            "di bot. Bilangin Dika dulu ya, suruh pasangin~",
            ephemeral=True,
        )
        return
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut ngobrol~ 🎤",
            ephemeral=True,
        )
        return
    if interaction.guild.id in ngobrol_sesi:
        await interaction.response.send_message(
            "Aku lagi mode ngobrol suara kok — langsung ngomong aja di voice "
            "channel~ (berhenti: /stopngobrol)",
            ephemeral=True,
        )
        return
    if not wavelink.Pool.nodes or not any(
        n.status is wavelink.NodeStatus.CONNECTED for n in wavelink.Pool.nodes.values()
    ):
        await interaction.response.send_message(
            "⏳ Lavalink belum terhubung — tunggu beberapa detik lalu coba lagi ya~",
            ephemeral=True,
        )
        return
    if not await _defer_amankan(interaction):
        return
    channel = interaction.user.voice.channel
    try:
        hybrid = await _siapkan_voice_ngobrol(interaction.guild, channel)
    except _NgobrolGagal as e:
        await interaction.followup.send(f"Eh, {e}", ephemeral=True)
        return
    except Exception as e:
        print(f"[ngobrol] gagal siapkan voice: {e}")
        traceback.print_exc()
        await interaction.followup.send(
            "Aduh, aku gagal masuk voice channel nih — coba lagi bentar lagi ya~",
            ephemeral=True,
        )
        return
    # TIDAK ADA lagi gate player manual / terapkan volume+efek Lavalink:
    # musik + TTS saat ngobrol diputar langsung lewat recv (FFmpeg);
    # volume dipakai saat track langsung mulai (lihat _filter_volume_ffmpeg),
    # efek tidak berlaku selama ngobrol (disetujui Dika, 5 Des 2026).
    state = get_state(interaction.guild_id)
    state.channel_teks = interaction.channel
    sink = _SinkNgobrol()
    sesi = NgobrolSesi(
        guild_id=interaction.guild.id, channel_teks=interaction.channel, sink=sink
    )
    ngobrol_sesi[interaction.guild.id] = sesi
    try:
        hybrid["recv"].listen(sink)
    except Exception as e:
        print(f"[ngobrol] gagal listen: {e}")
        ngobrol_sesi.pop(interaction.guild.id, None)
        await interaction.followup.send(
            "Aduh, kupingku gagal nyala nih — coba lagi bentar lagi ya~",
            ephemeral=True,
        )
        return
    sesi.tugas_pemroses = asyncio.create_task(_loop_pemroses_ngobrol(sesi))
    await interaction.followup.send(
        "Hai~! Aku masuk mode ngobrol suara — langsung ngomong aja di voice "
        "channel, aku dengerin dan jawab pakai suara 🎤\n"
        "Balasanku butuh beberapa detik ya (denger → mikir → jawab). "
        "Berhenti: /stopngobrol. Oh iya, kamu tetap bisa /play lagu sambil "
        "ngobrol kok~"
    )


@bot.tree.command(
    name="stopngobrol",
    description="Berhenti mode ngobrol suara (bot keluar dari voice kalau tidak ada musik)",
)
async def stopngobrol(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "Perintah ini cuma bisa dipakai di server ya~", ephemeral=True
        )
        return
    if interaction.guild.id not in ngobrol_sesi:
        await interaction.response.send_message(
            "Mode ngobrol suara lagi tidak aktif kok~", ephemeral=True
        )
        return
    # Musik langsung hidup di dalam sesi ngobrol (bukan Player terpisah),
    # jadi /stopngobrol selalu mengakhiri musiknya juga dan bot keluar
    # dari voice — tidak ada lagi opsi "tetap di voice karena musik jalan".
    sesi = ngobrol_sesi.get(interaction.guild.id)
    ada_musik = bool(
        sesi is not None
        and (sesi.lagu_langsung is not None or len(sesi.antrean_langsung) > 0)
    )
    await _akhiri_ngobrol(interaction.guild.id, tinggalkan_voice=True)
    if ada_musik:
        await interaction.response.send_message(
            "Oke, mode ngobrol dimatiin — musiknya juga ikut berhenti, "
            "aku keluar dari voice channel ya~"
        )
    else:
        await interaction.response.send_message(
            "Oke, mode ngobrol dimatiin — aku keluar dari voice channel ya, dadah~ 👋"
        )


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
        info_sp, _, _ = await ambil_spotify(m.group(1), m.group(2))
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
        daftar, _ = await cari_track(lagu)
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
    # Mode ngobrol aktif di channel yang sama: playlist masuk antrean
    # langsung (item query di-resolve satu per satu saat gilirannya tiba),
    # JANGAN panggil pastikan_player (Player Lavalink dilarang connect
    # saat ngobrol).
    if interaction.guild_id in ngobrol_sesi:
        hybrid = ngobrol_hybrid.get(interaction.guild_id)
        recv = hybrid.get("recv") if hybrid else None
        if recv is not None and recv.channel and recv.channel.id == interaction.user.voice.channel.id:
            sesi = ngobrol_sesi[interaction.guild_id]
            items = [
                _item_langsung_dari_query(
                    lagu["judul"], lagu["query"], interaction.user.id
                )
                for lagu in data["lagu"]
            ]
            _antrekan_langsung(sesi, items)
            await interaction.followup.send(
                f"🎵 Memutar playlist **{nama_asli}** — {len(items)} lagu~"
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
        color=discord.Color.from_rgb(255, 255, 255),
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
        color=discord.Color.from_rgb(255, 255, 255),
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
