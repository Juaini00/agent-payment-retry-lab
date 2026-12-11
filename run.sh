#!/bin/sh
# Jalankan di container baru tanpa jaringan:  ./run.sh [RUNS]
set -e
cd "$(dirname "$0")"
mkdir -p hasil
command docker run --rm --network none -v "$PWD":/x:ro -v "$PWD/hasil":/out python:3.12-slim sh -c '
  python -V
  python /x/fakepay.py 8001 &
  KEY_TTL=1 python /x/fakepay.py 8002 &
  sleep 1
  python /x/harness.py '"${1:-200}"' /out
' | tee hasil/terminal.txt
