# INSTALL_FOR_AI.md — Instalační a migrační návod pro AI agenta

Tento návod je určen AI asistentovi, který má za úkol nasadit **Sdělení ČASPV 2.3 (Redakční studio)** na nový počítač nebo Linux server pro jiného správce/redaktora.

## Krok 1: Ověření prerekvizit
Ověř, že na cílovém stroji běží Docker Engine a Docker Compose v2:
```bash
docker --version
docker compose version
```
Pokud Docker není dostupný, zeptej se uživatele, zda ho můžeš nainstalovat, nebo zda chce lokální Python 3.12 instalaci.

## Krok 2: Stažení a příprava `.env`
```bash
git clone https://github.com/Ceska-asociace-sport-pro-vsechny/sdeleni.git caspv-sdeleni
cd caspv-sdeleni
cp .env.example .env
```
Vygeneruj unikátní šifrovací a session klíče (např. přes `openssl rand -hex 32`) do `.env` pro `APP_MASTER_KEY` a `APP_SECRET_KEY`.

Zeptej se uživatele (číslovaně a přehledně) na tyto volitelné údaje:
1. **Režim vystavení:** lokální (`http://localhost:8080`), veřejná doména s automatickým HTTPS (`Caddy`), nebo `Cloudflare Tunnel`?
2. **AI API klíč:** jakého poskytovatele použít (`gemini`, `openai` nebo `anthropic`) a jaký klíč? *(Lze vynechat a vybrat aktuální model až v prohlížeči přes `/setup`.)*
3. **Pošta:** vlastní schránka (`smtp_imap`), Google (`google` – Gmail/Google Workspace), nebo Microsoft (`microsoft` – Outlook/Microsoft 365)? *(Lze nastavit až v `/setup`.)*

## Krok 3: Sestavení a spuštění vše-v-jednom kontejneru
- Lokálně / za vlastní reverzní proxy:
  ```bash
  docker compose up -d --build
  ```
- Na veřejném VPS s automatickým HTTPS (vyplň `CASPV_DOMAIN` v `.env`):
  ```bash
  docker compose --profile https up -d --build
  ```
- Za NATem bez otevírání portů (vyplň `CLOUDFLARE_TUNNEL_TOKEN` v `.env`):
  ```bash
  docker compose --profile tunnel up -d --build
  ```

## Krok 4: Povinná diagnostika a klikací odkaz pro `/setup`
```bash
docker compose exec caspv-sdeleni caspv doctor --json
docker compose exec caspv-sdeleni caspv setup-token --url
```
Ověř, že `overall_ok` je `true` a HTTP healthcheck vrací `{"status":"ok"}`:
```bash
curl -fsS http://127.0.0.1:8080/healthz
```

## Krok 5: Předání uživateli
Předej uživateli:
1. klikací URL adresu studia (`caspv setup-token --url`, na soukromé síti nebo `localhost` stačí přímo `CASPV_BASE_URL/setup` bez opisování tokenu — uživatel zadá jen svůj e-mail a heslo),
2. krátkou připomínku, aby si po nastavení stáhl první zálohu tlačítkem v **Nastavení → Stáhnout přenosnou zálohu** a případně pozval další kolegy jen zadáním jejich e-mailu v **Nastavení → Správa uživatelů**.

## Alternativa bez Dockeru (Debian 12+ / Ubuntu / Incus / LXC kontejner, vč. ARM64)
Pokud na cílovém serveru neběží Docker, nainstaluj studio přímo dovnitř kontejneru nebo VM do `/app`:
1. Systémové balíčky (pro WeasyPrint PDF/UA a české fonty):
   ```bash
   apt-get update && apt-get install -y --no-install-recommends \
     python3 python3-venv python3-pip git ca-certificates curl \
     libpango-1.0-0 libpangoft2-1.0-0 libpangocairo-1.0-0 \
     libcairo2 libgdk-pixbuf-2.0-0 libffi-dev shared-mime-info \
     fonts-liberation fonts-dejavu-core fontconfig \
     && fc-cache -f
   ```
2. Uživatel `appuser`, čistý klon do `/app` a virtuální prostředí `/app/.venv`:
   ```bash
   useradd -r -s /bin/bash -m appuser
   git clone https://github.com/Ceska-asociace-sport-pro-vsechny/sdeleni.git /app
   mkdir -p /app/data/podklady /app/data/vydani /app/data/backups
   cp /app/config/adresy_rozesilky.example.csv /app/config/adresy_rozesilky.csv
   chown -R appuser:appuser /app

   su - appuser -c "cd /app && python3 -m venv /app/.venv && \
     /app/.venv/bin/pip install --upgrade pip setuptools wheel && \
     /app/.venv/bin/pip install -r /app/requirements.txt && \
     /app/.venv/bin/pip install --no-deps --no-build-isolation -e /app"
   ```
3. Soubor `/app/.env` (`chmod 600`, vlastník `appuser:appuser`):
   ```env
   CASPV_APP_ROOT=/app
   CASPV_CONFIG_DIR=/app/config
   CASPV_DATA_DIR=/app/data
   CASPV_ASSETS_DIR=/app/assets
   CASPV_BASE_URL=http://localhost:8080
   ```
4. Systemd služba `/etc/systemd/system/caspv-sdeleni-studio.service` (`User=appuser`, `WorkingDirectory=/app`, `EnvironmentFile=/app/.env`, `ExecStart=/app/.venv/bin/caspv serve --host 0.0.0.0 --port 8080`), poté:
   ```bash
   systemctl daemon-reload && systemctl enable --now caspv-sdeleni-studio
   su - appuser -c "CASPV_APP_ROOT=/app /app/.venv/bin/caspv doctor --json"
   su - appuser -c "CASPV_APP_ROOT=/app /app/.venv/bin/caspv setup-token"
   ```

## Migrace z jiného serveru (1 archiv)
```bash
# Na původním serveru:
docker compose exec caspv-sdeleni caspv backup create

# Na novém serveru po naklonování repozitáře a spuštění kontejneru:
docker cp caspv-backup-RRRRMMDD.tar.gz caspv-sdeleni:/tmp/restore.tar.gz
docker compose exec caspv-sdeleni caspv backup restore /tmp/restore.tar.gz
docker compose restart caspv-sdeleni
docker compose exec caspv-sdeleni caspv doctor --json
```
