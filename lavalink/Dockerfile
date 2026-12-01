# Service Lavalink untuk Ashuna Music Bot (dipakai Railway sebagai service
# terpisah "lavalink" dengan Root Directory = lavalink/).
# Image resmi Lavalink 4.x sudah berisi Java + Lavalink.jar; file ini hanya
# menyalin application.yml dan membatasi memori JVM supaya muat di container
# kecil (heap maks 384 MB).
FROM ghcr.io/lavalink-devs/lavalink:4.2.2

COPY application.yml /opt/Lavalink/application.yml

ENV _JAVA_OPTIONS="-Xmx384M"
