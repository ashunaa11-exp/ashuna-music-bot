# Ashuna Music Bot — musik Discord via Lavalink (seperti Jockie Music)
#
# Arsitektur:
#   Bot (Python: discord.py + wavelink) <-> Lavalink (server audio Java)
#   Lavalink yang mengambil audio (YouTube / SoundCloud / HTTP), mendecode,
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
#   /testsuara - putar nada beep untuk cek suara
#   /leave  - bot keluar dari voice channel
#   /music  - bantuan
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
import os
import re
import traceback
from dataclasses import dataclass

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


guilds: dict[int, GuildState] = {}


def get_state(guild_id: int) -> GuildState:
    if guild_id not in guilds:
        guilds[guild_id] = GuildState()
    return guilds[guild_id]


def get_player(guild: discord.Guild) -> wavelink.Player | None:
    vc = guild.voice_client
    return vc if isinstance(vc, wavelink.Player) else None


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
        "durasi": (track.length // 1000) if track.length else 0,
        "is_stream": track.is_stream,
    }


def label_sumber(sumber: str) -> str:
    return {
        "spotify": "Spotify 🎧",
        "youtube": "YouTube ▶️",
        "soundcloud": "SoundCloud ☁️",
        "http": "🔔 Nada tes",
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
    embed.set_footer(text="ASHUNA MUSIC • /queue untuk lihat antrean")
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
    embed.set_footer(text="ASHUNA MUSIC • /queue untuk lihat antrean")
    return embed


def isi_extras(track: wavelink.Playable, *, requester_id: int, judul=None, artis=None,
               album=None, thumbnail=None, sumber="search", url=None, is_test=False):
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


# ---------- Pencarian di Lavalink ----------
def _id_video_youtube(url: str) -> str | None:
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})", url)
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
    upload lain dari hasil pencarian. Kembalikan None kalau gagal
    (mis. YouTube memblokir IP server — saat itu fallback ke cara lama).
    Dijalankan di thread terpisah supaya tidak memblokir bot."""
    import subprocess
    import sys

    def _jalankan():
        try:
            # Pakai "python -m yt_dlp" (bukan perintah "yt-dlp") supaya
            # selalu ketemu modul yang terpasang di environment bot ini.
            out = subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--no-playlist",
                 "--extractor-args", "youtube:player_client=android,ios,tv",
                 "-f", "bestaudio[ext=m4a]/bestaudio/best",
                 "-g", video_url],
                capture_output=True, text=True, timeout=25,
            )
            for baris in (out.stdout or "").splitlines():
                baris = baris.strip()
                if baris.startswith("http"):
                    return baris
            return None
        except Exception as e:
            print(f"[yt-dlp] gagal untuk '{video_url}': {e}")
            return None

    return await asyncio.to_thread(_jalankan)


async def cari_track(query: str) -> list[wavelink.Playable]:
    """Cari lagu di Lavalink. URL langsung: Lavalink yang resolve.
    Judul lagu: SoundCloud dulu (paling andal dari Railway), baru
    YouTube Music kalau SoundCloud kosong/gagal.
    Link YouTube langsung gagal di Lavalink (routeFromVideoId: klien
    video butuh login, TV tidak dipakai untuk memuat info video).
    Jadi untuk link YouTube:
      1. Coba yt-dlp dulu — ambil stream audio video YANG PERSIS dari
         link, lalu putar lewat Lavalink (sumber HTTP). Ini yang membuat
         link memutar video yang benar, bukan upload lain.
      2. Kalau yt-dlp gagal (mis. YouTube memblokir IP server), fallback
         ke oEmbed + cari lewat YouTube Music (judulnya dicari, lalu
         video yang persis dipakai kalau ada di hasil pencarian, kalau
         tidak pakai hasil teratas)."""
    try:
        if YOUTUBE_RE.search(query):
            vid = _id_video_youtube(query)
            info = await oembed_video(query)
            # 1. yt-dlp: stream video yang persis dari link.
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
            # 2. Fallback: oEmbed + YouTube Music.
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
            try:
                hasil = await wavelink.Playable.search(
                    query, source=wavelink.TrackSource.SoundCloud
                )
                if hasil:
                    return _ke_daftar(hasil)
            except Exception as e:
                print(f"[lavalink] SoundCloud gagal untuk '{query}': {e}")
            print(f"[lavalink] SoundCloud kosong untuk '{query}', coba YouTube Music...")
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
    print(f"Ashuna Music Bot online sebagai {bot.user} | Spotify: {'OK' if SPOTIFY_OK else 'belum dikonfigurasi'}")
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
    if info["is_test"]:
        return
    state = get_state(player.guild.id)
    if state.channel_teks:
        try:
            await state.channel_teks.send(
                embed=embed_sekarang(payload.track, player, player.guild.id)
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


@bot.event
async def on_wavelink_track_exception(payload: wavelink.TrackExceptionEventPayload):
    print(f"[lavalink] track exception: {payload.exception} (track: {payload.track.title})")


@bot.event
async def on_wavelink_track_stuck(payload: wavelink.TrackStuckEventPayload):
    print(f"[lavalink] track stuck: {payload.track.title} (threshold: {payload.threshold_ms}ms)")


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
            "youtube" if YOUTUBE_RE.search(masukan)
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
                f"Tidak ketemu audio untuk \"{masukan}\" — SoundCloud & YouTube "
                "sama-sama tidak merespons. Coba lagi sebentar ya~"
            )
            return
        t = daftar[0]
        isi_extras(t, requester_id=requester_id, sumber="search")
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
            await player.skip()
        await atur_status_voice(player, None)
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
            embed=embed_sekarang(player.current, player, interaction.guild_id)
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


@bot.tree.command(name="leave", description="Bot keluar dari voice channel")
async def leave(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    if player and player.connected:
        player.queue.clear()
        await atur_status_voice(player, None)
        await player.disconnect()
        await interaction.response.send_message("👋 Ashuna keluar dari voice channel~")
    else:
        await interaction.response.send_message("Aku tidak sedang di voice channel~", ephemeral=True)


@bot.tree.command(name="music", description="Bantuan Ashuna Music Bot")
async def music_help(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🌙 Ashuna Music Bot — Bantuan",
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
            "🔔 `/testsuara` — Putar nada beep untuk cek suara\n"
            "👋 `/leave` — Keluar dari voice\n\n"
            "Catatan: link Spotify dibaca infonya dari API Spotify, audionya "
            "diputar lewat Lavalink (seperti Jockie Music) — karena Spotify "
            "tidak mengizinkan bot memutar audio langsung dari server mereka."
        ),
        color=discord.Color.pink(),
    )
    await interaction.response.send_message(embed=embed)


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


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN belum diisi di .env")
    bot.run(DISCORD_TOKEN)
