#!/usr/bin/env bash
set -euo pipefail

# Inicializace výchozí konfigurace a interních složek uvnitř /app při 1. startu kontejneru
mkdir -p /app/config/pravidla /app/data/podklady /app/data/vydani /app/data/backups

for f in config.yaml zdroje_webu.yaml adresy_rozesilky.example.csv vzor_sdeleni.md; do
  if [ -f "/app/defaults/config/$f" ] && [ ! -f "/app/config/$f" ]; then
    cp "/app/defaults/config/$f" "/app/config/$f"
  fi
done

if [ -d "/app/defaults/config/pravidla" ]; then
  for rf in /app/defaults/config/pravidla/*; do
    base="$(basename "$rf")"
    if [ -f "$rf" ] && [ ! -f "/app/config/pravidla/$base" ]; then
      cp "$rf" "/app/config/pravidla/$base"
    fi
  done
fi

if [ -f "/app/config/adresy_rozesilky.example.csv" ] && [ ! -f "/app/config/adresy_rozesilky.csv" ]; then
  cp "/app/config/adresy_rozesilky.example.csv" "/app/config/adresy_rozesilky.csv"
fi

exec "$@"
