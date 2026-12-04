# Railway memakai Dockerfile ini untuk build (Railpack mengabaikan nixpacks.toml).
# Bot ini TIDAK lagi memproses audio sendiri untuk musik — semua audio
# musik ditangani server Lavalink terpisah (service "lavalink"), jadi
# ffmpeg tidak dibutuhkan di container bot.
# NAMUN mode ngobrol suara (/ngobrol) MENDENGARKAN audio dari Discord
# (voice receive) dan perlu libopus untuk decode Opus — libopus0 wajib ada.
FROM python:3.13-slim

# Font DejaVu (untuk render music card dengan Pillow — /musiccard).
# libopus0 (untuk decode audio voice receive — /ngobrol).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# -u = output Python tanpa buffer, supaya print() langsung muncul di log Railway
CMD ["python", "-u", "main.py"]
