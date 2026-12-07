#!/bin/sh
# Start the X-RAG Docker Compose stack after boot.
# The data volume uses `nofail` in fstab; wait for Nitro to attach it so the
# bind mounts (/mnt/xrag/data and /mnt/xrag/models) exist before Docker starts.
set -eu

for _ in $(seq 1 60); do
  mountpoint -q /mnt/xrag && break
  sleep 2
done

if ! mountpoint -q /mnt/xrag; then
  echo "xrag-start: /mnt/xrag is not mounted; refusing to start" >&2
  exit 1
fi

for _ in $(seq 1 60); do
  /usr/bin/docker info >/dev/null 2>&1 && break
  sleep 2
done

if ! /usr/bin/docker info >/dev/null 2>&1; then
  echo "xrag-start: Docker daemon is not ready" >&2
  exit 1
fi

cd /home/ubuntu/xrag
exec /usr/bin/docker compose --env-file deploy.env up -d --wait --wait-timeout 300
