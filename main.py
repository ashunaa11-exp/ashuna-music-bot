# Ashuna Music Bot — streaming musik di Discord dari link Spotify / YouTube / pencarian
#
# Cara kerja Spotify:
#   Spotify tidak mengizinkan bot memutar audio langsung dari server mereka,
#   jadi bot memakai API Spotify (gratis) untuk membaca info lagu dari link
#   (judul, artis, album, cover), lalu memutar audio yang cocok dari YouTube.
#   Hasilnya sama saja di telinga — dan keterangan lagunya tetap dari Spotify.
#
# Command:
#   /play <link spotify / link youtube / judul lagu> - putar / tambah ke antrean
#   /skip   - lewati lagu yang sedang diputar
#   /stop   - berhenti & bersihkan antrean
#   /pause  - jeda    /resume - lanjutkan
#   /queue  - lihat antrean lagu
#   /nowplaying - info lagu yang sedang diputar
#   /volume <0-100> - atur volume
#   /leave  - bot keluar dari voice channel
#   /music  - bantuan
#
# Env (.env):
#   DISCORD_TOKEN=...            (wajib)
#   SPOTIFY_CLIENT_ID=...        (opsional, tapi wajib kalau mau pakai link Spotify)
#   SPOTIFY_CLIENT_SECRET=...    (opsional, idem)
#
# Spotify API gratis: https://developer.spotify.com/dashboard -> Create app ->
# salin Client ID & Client Secret. Tidak perlu Premium, tidak perlu bayar.
# Butuh FFmpeg terpasang di mesin yang menjalankan bot.

import asyncio
import ctypes.util
import glob
import os
import re
import shutil
import subprocess
import traceback
import uuid
from dataclasses import dataclass, field

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "")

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

# ---------- yt-dlp (audio dari YouTube) ----------
import yt_dlp

YDL_OPTS = {
    "format": "bestaudio/best",
    "quiet": True,
    "noplaylist": True,
    "no_warnings": True,
    "noprogress": True,
    "default_search": "ytsearch",
    "extract_flat": False,
    # Gagal cepat, jangan gantung: YouTube kadang memblokir IP datacenter
    # (Railway) dengan bot-check — lebih baik cepat gagal + fallback.
    "socket_timeout": 15,
    "retries": 2,
    # YouTube memblokir IP datacenter dengan "Sign in to confirm you're not
    # a bot" kalau memakai player web. Player Android/iOS biasanya lolos
    # tanpa cookies — coba itu dulu, web sebagai cadangan terakhir.
    "extractor_args": {
        "youtube": {
            "player_client": ["android", "ios", "web"],
        },
    },
}

# Audio diunduh dulu ke file sementara, baru diputar — JANGAN streaming URL
# langsung. URL googlevideo dari client Android di-403 oleh Google kalau
# diambil ffmpeg (User-Agent Lavf ditolak), tapi yt-dlp sendiri berhasil
# mengunduhnya karena memakai header client yang benar.
DOWNLOAD_DIR = "/tmp/ashuna-music"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
for _f in os.listdir(DOWNLOAD_DIR):  # bersihkan sisa unduhan deployment lama
    try:
        os.remove(os.path.join(DOWNLOAD_DIR, _f))
    except OSError:
        pass


async def cari_dengan_timeout(query: str, timeout: int = 45) -> dict | None:
    """Ekstraksi yt-dlp dengan batas waktu supaya /play tidak gantung."""
    try:
        return await asyncio.wait_for(cari_youtube(query), timeout=timeout)
    except asyncio.TimeoutError:
        print(f"[yt-dlp] timeout ({timeout} dtk): {query}")
        return None


async def cari_audio(query: str) -> dict | None:
    """Cari info audio (metadata). Pencarian judul: SoundCloud dulu
    (paling andal dari Railway — YouTube sering tidak menyediakan format
    dari IP server), baru YouTube. Link YouTube langsung tetap diambil
    dari YouTube — link yang dikasih user jangan diganti lagunya.
    """
    if YOUTUBE_RE.search(query):
        return await cari_dengan_timeout(query)
    info = await cari_dengan_timeout(f"scsearch1:{query}")
    if info:
        return info
    print(f"[audio] SoundCloud gagal untuk '{query}', coba YouTube...")
    return await cari_dengan_timeout(query)


def _yt_extract(query: str) -> dict | None:
    """Jalankan di thread terpisah (blocking). Kembalikan info video YouTube."""
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        try:
            info = ydl.extract_info(query, download=False)
        except Exception as e:
            print(f"[yt-dlp] gagal: {e}")
            return None
    if not info:
        return None
    if "entries" in info:  # hasil search
        entries = [e for e in info["entries"] if e]
        if not entries:
            return None
        info = entries[0]
    return info


async def cari_youtube(query: str) -> dict | None:
    return await asyncio.to_thread(_yt_extract, query)


def _yt_download(query: str) -> tuple[dict | None, str | None]:
    """Ekstrak + UNDUH audio ke file sementara. Kembalikan (info, path file).

    Dijalankan di thread terpisah (blocking). Path dicari lewat tag unik di
    nama file, bukan lewat prepare_filename, supaya tidak salah kalau ext
    hasil unduhan berbeda dari perkiraan.
    """
    tag = uuid.uuid4().hex[:8]
    opts = dict(YDL_OPTS)
    opts["outtmpl"] = os.path.join(DOWNLOAD_DIR, f"%(id)s-{tag}.%(ext)s")
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(query, download=True)
        except Exception as e:
            print(f"[yt-dlp] gagal unduh: {e}")
            return None, None
    if not info:
        return None, None
    if "entries" in info:  # hasil search
        entries = [e for e in info["entries"] if e]
        if not entries:
            return None, None
        info = entries[0]
    hasil = glob.glob(os.path.join(DOWNLOAD_DIR, f"*-{tag}.*"))
    if not hasil:
        print(f"[yt-dlp] unduhan tidak ketemu untuk '{query}'")
        return info, None
    return info, hasil[0]


async def unduh_dengan_timeout(query: str, timeout: int = 120) -> tuple[dict | None, str | None]:
    """Unduh yt-dlp dengan batas waktu supaya /play tidak gantung."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_yt_download, query), timeout=timeout)
    except asyncio.TimeoutError:
        print(f"[yt-dlp] timeout unduh ({timeout} dtk): {query}")
        return None, None


async def unduh_audio(query: str) -> tuple[dict | None, str | None]:
    """Unduh audio. Pencarian judul: SoundCloud dulu (paling andal dari
    Railway — YouTube sering tidak menyediakan format dari IP server),
    baru YouTube. Link YouTube langsung tetap dari YouTube — link yang
    dikasih user jangan diganti lagunya.
    """
    if YOUTUBE_RE.search(query):
        return await unduh_dengan_timeout(query)
    info, path = await unduh_dengan_timeout(f"scsearch1:{query}")
    if info and path:
        return info, path
    print(f"[audio] SoundCloud gagal untuk '{query}', coba YouTube...")
    return await unduh_dengan_timeout(query)


# ---------- Model lagu & antrean ----------
@dataclass
class Lagu:
    judul: str
    artis: str = "-"
    album: str = ""
    durasi: int = 0  # detik
    url: str = ""  # link web (spotify / youtube)
    thumbnail: str = ""
    query: str = ""  # yang dicari di YouTube saat lagu mulai diputar
    requester_id: int = 0
    sumber: str = "youtube"  # spotify | youtube | search


@dataclass
class MusikGuild:
    voice: discord.VoiceClient | None = None
    antrean: list = field(default_factory=list)
    sedang: Lagu | None = None
    channel_teks: discord.TextChannel | None = None
    volume: float = 1.0
    sedang_memutar: bool = False
    file_saat_ini: str = ""  # file audio sementara yang sedang diputar


musik: dict[int, MusikGuild] = {}


def get_musik(guild_id: int) -> MusikGuild:
    if guild_id not in musik:
        musik[guild_id] = MusikGuild()
    return musik[guild_id]


def hapus_file_saat_ini(guild_id: int):
    """Hapus file audio sementara lagu yang sedang diputar (kalau ada)."""
    g = get_musik(guild_id)
    if g.file_saat_ini:
        try:
            os.remove(g.file_saat_ini)
        except OSError:
            pass
        g.file_saat_ini = ""


def format_durasi(detik: int) -> str:
    if not detik:
        return "?:??"
    jam, sisa = divmod(int(detik), 3600)
    menit, dtk = divmod(sisa, 60)
    if jam:
        return f"{jam}:{menit:02d}:{dtk:02d}"
    return f"{menit}:{dtk:02d}"


def embed_sekarang(lagu: Lagu, guild_id: int) -> discord.Embed:
    g = get_musik(guild_id)
    embed = discord.Embed(
        title="🎵 Sedang Diputar",
        description=f"**[{lagu.judul}]({lagu.url})**" if lagu.url else f"**{lagu.judul}**",
        color=discord.Color.green(),
    )
    embed.add_field(name="🎤 Artis", value=lagu.artis, inline=True)
    if lagu.album:
        embed.add_field(name="💿 Album", value=lagu.album, inline=True)
    embed.add_field(name="⏱️ Durasi", value=format_durasi(lagu.durasi), inline=True)
    embed.add_field(
        name="📥 Antrean", value=f"{len(g.antrean)} lagu menunggu", inline=True
    )
    embed.add_field(
        name="🔊 Volume", value=f"{int(g.volume * 100)}%", inline=True
    )
    if lagu.requester_id:
        embed.add_field(
            name="🙋 Diminta oleh", value=f"<@{lagu.requester_id}>", inline=True
        )
    embed.add_field(
        name="📡 Sumber",
        value="Spotify 🎧" if lagu.sumber == "spotify" else "YouTube ▶️",
        inline=True,
    )
    if lagu.thumbnail:
        embed.set_thumbnail(url=lagu.thumbnail)
    embed.set_footer(text="Ashuna Music Bot ♡ • /queue untuk lihat antrean")
    return embed


# ---------- Spotify: ubah link jadi daftar lagu ----------
def spotify_ke_lagu(track: dict, requester_id: int) -> Lagu:
    artis = ", ".join(a["name"] for a in track.get("artists", [])) or "-"
    album = track.get("album", {}).get("name", "")
    cover = ""
    images = track.get("album", {}).get("images", [])
    if images:
        cover = images[0]["url"]
    return Lagu(
        judul=track.get("name", "?"),
        artis=artis,
        album=album,
        durasi=int(track.get("duration_ms", 0) // 1000),
        url=track.get("external_urls", {}).get("spotify", ""),
        thumbnail=cover,
        query=f"{artis} - {track.get('name', '')}",
        requester_id=requester_id,
        sumber="spotify",
    )


async def ambil_spotify(jenis: str, sid: str, requester_id: int) -> list[Lagu]:
    """Kembalikan daftar lagu dari link Spotify (track = 1 lagu)."""
    if not SPOTIFY_OK:
        return []
    try:
        if jenis == "track":
            track = await asyncio.to_thread(sp.track, sid)
            return [spotify_ke_lagu(track, requester_id)]
        if jenis == "album":
            album = await asyncio.to_thread(sp.album, sid)
            return [
                spotify_ke_lagu(t, requester_id)
                for t in album.get("tracks", {}).get("items", [])
            ][:100]
        if jenis == "playlist":
            hasil: list[Lagu] = []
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
                        hasil.append(spotify_ke_lagu(t, requester_id))
                offset += len(items)
                if len(items) < 100:
                    break
            return hasil[:100]
    except Exception as e:
        print(f"[spotify] gagal ambil {jenis}: {e}")
    return []


# ---------- Pemutar ----------
def _buat_sumber_audio(path: str, volume: float):
    """Buat sumber audio dengan jalur yang berbeda dari sebelumnya: ffmpeg
    meng-encode Opus langsung (48 kHz stereo) dan discord.py meneruskan
    paket Opus itu apa adanya ke voice channel — tanpa encode ulang lewat
    opus encoder discord.py. Volume diatur lewat filter volume ffmpeg.
    """
    return discord.FFmpegOpusAudio(
        path,
        bitrate=128,
        options=f"-vn -af volume={volume}",
    )


async def putar_berikutnya(guild_id: int):
    g = get_musik(guild_id)
    g.sedang = None
    g.sedang_memutar = False
    hapus_file_saat_ini(guild_id)
    if not g.antrean or not g.voice or not g.voice.is_connected():
        return
    lagu = g.antrean.pop(0)
    g.sedang = lagu

    # Unduh audio-nya dulu (untuk lagu Spotify, cari dari judul+artis).
    # File lokal diputar ffmpeg — tidak kena 403 googlevideo seperti URL stream.
    target = lagu.url if (lagu.sumber == "youtube" and YOUTUBE_RE.search(lagu.url)) else lagu.query
    info, path = await unduh_audio(target)
    if not info or not path:
        if g.channel_teks:
            await g.channel_teks.send(
                f"⚠️ Tidak ketemu audio untuk **{lagu.judul}** — dilewati ya."
            )
        await putar_berikutnya(guild_id)
        return
    # Lengkapi info dari hasil unduhan kalau dari Spotify belum lengkap
    if not lagu.durasi:
        lagu.durasi = int(info.get("duration") or 0)
    if not lagu.thumbnail:
        lagu.thumbnail = info.get("thumbnail", "")
    if lagu.sumber == "search":
        lagu.judul = info.get("title", lagu.judul)
        lagu.artis = info.get("uploader", lagu.artis)
        lagu.url = info.get("webpage_url", lagu.url)
    g.file_saat_ini = path
    try:
        print(f"[audio] memutar {path} ({os.path.getsize(path)} bytes)")
    except OSError:
        print(f"[audio] memutar {path}")

    def setelah_selesai(error):
        if error:
            print(f"[player] error: {error}")
            # Jangan diam-diam: laporkan ke channel teks supaya user tahu
            # kenapa lagunya tidak bersuara, bukan cuma ke log.
            if g.channel_teks:
                asyncio.run_coroutine_threadsafe(
                    g.channel_teks.send(f"⚠️ Pemutar error: `{error}`"),
                    bot.loop,
                )
        hapus_file_saat_ini(guild_id)
        asyncio.run_coroutine_threadsafe(putar_berikutnya(guild_id), bot.loop)

    source = _buat_sumber_audio(path, g.volume)
    try:
        g.voice.play(source, after=setelah_selesai)
    except Exception as e:
        print(f"[player] gagal play: {e}")
        await putar_berikutnya(guild_id)
        return
    g.sedang_memutar = True
    if g.channel_teks:
        await g.channel_teks.send(embed=embed_sekarang(lagu, guild_id))


# ---------- Bot ----------
intents = discord.Intents.default()
intents.voice_states = True
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"Ashuna Music Bot online sebagai {bot.user} | Spotify: {'OK' if SPOTIFY_OK else 'belum dikonfigurasi'}")
    print(f"Slash commands: {len(bot.tree.get_commands())}")
    # Diagnostik audio: tanpa libopus / ffmpeg, bot bisa masuk voice tapi bisu.
    # (is_loaded() saja bisa False padahal library ada — opus baru dimuat saat
    # Encoder pertama dibuat — jadi paksa muat dulu di sini.)
    try:
        discord.opus._load_default()
    except Exception:
        pass
    print(f"[audio-check] opus loaded: {discord.opus.is_loaded()} | opus lib: {ctypes.util.find_library('opus')} | ffmpeg: {shutil.which('ffmpeg') or 'TIDAK KETEMU'}")


async def pastikan_voice(interaction: discord.Interaction) -> bool:
    g = get_musik(interaction.guild_id)
    channel = interaction.user.voice.channel
    if g.voice and g.voice.is_connected():
        if g.voice.channel.id != channel.id:
            await g.voice.move_to(channel)
    else:
        try:
            g.voice = await asyncio.wait_for(channel.connect(), timeout=15)
        except asyncio.TimeoutError:
            await interaction.followup.send(
                "Tidak bisa masuk voice channel (timeout) — coba lagi ya~",
                ephemeral=True,
            )
            return False
        except Exception as e:
            # Kegagalan connect (mis. PyNaCl tidak terpasang / tidak ada izin
            # Connect) harus dilaporkan, bukan dibiarkan gantung.
            print(f"[voice] gagal connect: {e}")
            traceback.print_exc()
            await interaction.followup.send(
                f"Tidak bisa masuk voice channel: {e}", ephemeral=True
            )
            return False
    g.channel_teks = interaction.channel
    return True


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
    if not await pastikan_voice(interaction):
        return
    g = get_musik(interaction.guild_id)
    requester = interaction.user.id
    lagu_baru: list[Lagu] = []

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
        lagu_baru = await ambil_spotify(jenis, sid, requester)
        if not lagu_baru:
            await interaction.followup.send(
                "Hmm, link Spotify-nya tidak bisa dibaca. Coba link track / playlist / album lain ya."
            )
            return
    elif YOUTUBE_RE.search(masukan):
        info = await cari_dengan_timeout(masukan)
        if not info:
            await interaction.followup.send(
                "Link YouTube-nya tidak bisa dibuka — mungkin YouTube sedang "
                "memblokir server bot. Coba lagi sebentar, atau pakai judul lagunya~"
            )
            return
        lagu_baru = [Lagu(
            judul=info.get("title", "?"),
            artis=info.get("uploader", "-"),
            durasi=int(info.get("duration") or 0),
            url=info.get("webpage_url", masukan),
            thumbnail=info.get("thumbnail", ""),
            query=masukan,
            requester_id=requester,
            sumber="youtube",
        )]
    else:
        info = await cari_audio(masukan)
        if not info:
            await interaction.followup.send(
                f"Tidak ketemu audio untuk \"{masukan}\" — YouTube & SoundCloud "
                "sama-sama tidak merespons. Coba lagi sebentar ya~"
            )
            return
        lagu_baru = [Lagu(
            judul=info.get("title", masukan),
            artis=info.get("uploader", "-"),
            durasi=int(info.get("duration") or 0),
            url=info.get("webpage_url", ""),
            thumbnail=info.get("thumbnail", ""),
            query=masukan,
            requester_id=requester,
            sumber="search",
        )]

    g.antrean.extend(lagu_baru)
    if len(lagu_baru) == 1:
        lagu = lagu_baru[0]
        posisi = len(g.antrean)
        if g.sedang_memutar:
            embed = discord.Embed(
                title="➕ Ditambahkan ke Antrean",
                description=f"**[{lagu.judul}]({lagu.url})**" if lagu.url else f"**{lagu.judul}**",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="🎤 Artis", value=lagu.artis, inline=True)
            embed.add_field(name="⏱️ Durasi", value=format_durasi(lagu.durasi), inline=True)
            embed.add_field(name="🔢 Posisi antrean", value=f"#{posisi}", inline=True)
            if lagu.thumbnail:
                embed.set_thumbnail(url=lagu.thumbnail)
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send(
                f"🎵 Memutar **{lagu.judul}** — {lagu.artis}~"
            )
    else:
        await interaction.followup.send(
            f"🎵 Menambahkan **{len(lagu_baru)} lagu** dari Spotify ke antrean~ "
            f"({lagu_baru[0].judul} dkk.)"
        )
    if not g.sedang_memutar:
        await putar_berikutnya(interaction.guild_id)


@bot.tree.command(name="skip", description="Lewati lagu yang sedang diputar")
async def skip(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    if g.voice and g.voice.is_playing():
        g.voice.stop()
        await interaction.response.send_message("⏭️ Lagu dilewati~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="stop", description="Berhenti & bersihkan antrean")
async def stop(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    g.antrean.clear()
    if g.voice and (g.voice.is_playing() or g.voice.is_paused()):
        g.voice.stop()
    hapus_file_saat_ini(interaction.guild_id)
    await interaction.response.send_message("⏹️ Musik berhenti & antrean dibersihkan~")


@bot.tree.command(name="pause", description="Jeda lagu")
async def pause(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    if g.voice and g.voice.is_playing():
        g.voice.pause()
        await interaction.response.send_message("⏸️ Dijeda~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="resume", description="Lanjutkan lagu yang dijeda")
async def resume(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    if g.voice and g.voice.is_paused():
        g.voice.resume()
        await interaction.response.send_message("▶️ Dilanjutkan~")
    else:
        await interaction.response.send_message("Tidak ada lagu yang dijeda~", ephemeral=True)


@bot.tree.command(name="queue", description="Lihat antrean lagu")
async def queue(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    embed = discord.Embed(title="📜 Antrean Musik", color=discord.Color.blurple())
    if g.sedang:
        embed.add_field(
            name="🎵 Sedang diputar",
            value=f"**{g.sedang.judul}** — {g.sedang.artis} ({format_durasi(g.sedang.durasi)})",
            inline=False,
        )
    if g.antrean:
        baris = []
        for i, lagu in enumerate(g.antrean[:10], start=1):
            baris.append(f"`{i}.` **{lagu.judul}** — {lagu.artis} ({format_durasi(lagu.durasi)})")
        if len(g.antrean) > 10:
            baris.append(f"...dan {len(g.antrean) - 10} lagu lagi")
        embed.add_field(name="⏭️ Berikutnya", value="\n".join(baris), inline=False)
    else:
        embed.add_field(name="⏭️ Berikutnya", value="Antrean kosong~", inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="nowplaying", description="Info lagu yang sedang diputar")
async def nowplaying(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    if g.sedang and g.sedang_memutar:
        await interaction.response.send_message(embed=embed_sekarang(g.sedang, interaction.guild_id))
    else:
        await interaction.response.send_message("Tidak ada lagu yang sedang diputar~", ephemeral=True)


@bot.tree.command(name="volume", description="Atur volume bot (0-100)")
@app_commands.describe(level="Volume 0 sampai 100")
async def volume(interaction: discord.Interaction, level: int):
    g = get_musik(interaction.guild_id)
    level = max(0, min(100, level))
    g.volume = level / 100
    # Volume diterapkan lewat filter ffmpeg saat lagu dibuat, jadi berlaku
    # untuk lagu berikutnya (atau putar ulang lagu yang sedang jalan).
    await interaction.response.send_message(f"🔊 Volume diatur ke {level}% (berlaku untuk lagu berikutnya)~")


@bot.tree.command(name="leave", description="Bot keluar dari voice channel")
async def leave(interaction: discord.Interaction):
    g = get_musik(interaction.guild_id)
    g.antrean.clear()
    hapus_file_saat_ini(interaction.guild_id)
    if g.voice and g.voice.is_connected():
        await g.voice.disconnect()
        g.voice = None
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
            "🔔 `/testsuara` — Putar nada beep 5 detik untuk cek suara\n"
            "👋 `/leave` — Keluar dari voice\n\n"
            "Catatan: link Spotify dibaca infonya dari API Spotify, audionya "
            "diputar dari YouTube — karena Spotify tidak mengizinkan bot memutar "
            "audio langsung dari server mereka."
        ),
        color=discord.Color.pink(),
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="testsuara", description="Putar nada tes (beep 5 detik) untuk cek suara bot")
async def testsuara(interaction: discord.Interaction):
    """Nada tes: beep 880 Hz selama 5 detik, dibuat langsung di server
    dengan ffmpeg — tanpa unduh lagu apa pun. Kalau beep ini terdengar,
    jalur suara bot (ffmpeg → voice) sudah benar; kalau tidak terdengar,
    masalahnya ada di transmisi / aplikasi Discord pengguna, bukan di lagu.
    """
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "Masuk dulu ke voice channel ya, baru aku bisa ikut~ 🎤", ephemeral=True
        )
        return
    await interaction.response.defer()
    if not await pastikan_voice(interaction):
        return
    g = get_musik(interaction.guild_id)
    if g.voice and (g.voice.is_playing() or g.voice.is_paused()):
        await interaction.followup.send(
            "Lagu sedang jalan — /stop dulu, baru /testsuara ya~", ephemeral=True
        )
        return
    tone_path = "/tmp/ashuna-music/nada-tes.wav"
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             "sine=frequency=880:duration=5",
             "-ar", "48000", "-ac", "2", tone_path],
            check=True, capture_output=True, timeout=30,
        )
    except Exception as e:
        print(f"[testsuara] gagal buat nada: {e}")
        await interaction.followup.send("⚠️ Gagal membuat nada tes.")
        return

    def setelah_tone(error):
        try:
            os.remove(tone_path)
        except OSError:
            pass
        if error:
            print(f"[testsuara] error: {error}")

    try:
        g.voice.play(_buat_sumber_audio(tone_path, 1.0), after=setelah_tone)
    except Exception as e:
        print(f"[testsuara] gagal play: {e}")
        await interaction.followup.send(f"⚠️ Gagal memutar nada tes: `{e}`")
        return
    await interaction.followup.send("🔔 Nada tes diputar 5 detik — dengarkan beep-nya!")


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN belum diisi di .env")
    bot.run(DISCORD_TOKEN)
