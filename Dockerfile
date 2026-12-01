# Railway memakai Dockerfile ini untuk build (Railpack mengabaikan nixpacks.toml).
# Bot ini TIDAK lagi memproses audio sendiri — semua audio ditangani server
# Lavalink terpisah (service "lavalink"), jadi ffmpeg / libopus tidak
# dibutuhkan di container bot.
FROM python:3.13-slim

# Font DejaVu (untuk render music card dengan Pillow — /musiccard).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# -u = output Python tanpa buffer, supaya print() langsung muncul di log Railway
CMD ["python", "-u", "main.py"]
