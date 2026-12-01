# Railway memakai Dockerfile ini untuk build (Railpack mengabaikan nixpacks.toml,
# jadi FFmpeg harus dipasang di sini, bukan lewat nixpacks).
FROM python:3.13-slim

# ffmpeg (untuk memutar audio) + libopus0 (untuk encode Opus discord.py,
# wajib ada meski ffmpeg sudah membawanya — dipasang eksplisit supaya jelas).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# -u = output Python tanpa buffer, supaya print() langsung muncul di log Railway
CMD ["python", "-u", "main.py"]
