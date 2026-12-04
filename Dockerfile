# Railway memakai Dockerfile ini untuk build (Railpack mengabaikan nixpacks.toml).
# Musik NORMAL tetap ditangani server Lavalink terpisah (service "lavalink").
# NAMUN mode ngobrol suara (/ngobrol) memakai SATU koneksi voice
# (NgobrolVoiceClient) untuk mendengarkan + berbicara + musik — audio
# diputar langsung lewat discord.py (FFmpegPCMAudio), jadi binary ffmpeg
# WAJIB ada di container ini. Tanpa ffmpeg, balasan suara + musik saat
# ngobrol gagal total (dan /ngobrol hanya bisa mendengarkan).
# libopus0 juga wajib ada (decode Opus untuk voice receive).
FROM python:3.13-slim

# Font DejaVu (untuk render music card dengan Pillow — /musiccard).
# ffmpeg (pemutaran audio langsung saat /ngobrol — FFmpegPCMAudio).
# libopus0 (untuk decode audio voice receive — /ngobrol).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core ffmpeg libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# -u = output Python tanpa buffer, supaya print() langsung muncul di log Railway
CMD ["python", "-u", "main.py"]
