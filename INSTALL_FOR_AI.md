# INSTALL_FOR_AI.md — Instalační a migrační návod pro AI agenta

Tento návod je určen AI asistentovi, který má za úkol nasadit **Sdělení ČASPV 2.0 (Redakční studio)** na nový počítač nebo Linux server pro jiného správce/redaktora.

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
2. **AI API klíč:** jakého poskytovatele použít (`gemini`, `openai`, `anthropic`, `openrouter`, `ollama`) a jaký klíč? *(Lze vynechat a zadat až v prohlížeči přes `/setup`.)*
3. **Pošta:** zkušební režim na disk (`local_only`), vlastní schránka (`smtp_imap`), nebo HTTP relay (`brevo`/`resend`)? *(Lze nastavit až v `/setup`.)*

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

## Krok 4: Povinná diagnostika a jednorázový token
```bash
docker compose exec caspv-sdeleni caspv doctor --json
docker compose exec caspv-sdeleni caspv setup-token
```
Ověř, že `overall_ok` je `true` a HTTP healthcheck vrací `{"status":"ok"}`:
```bash
curl -fsS http://127.0.0.1:8080/healthz
```

## Krok 5: Předání uživateli
Předej uživateli:
1. URL adresu studia (`CASPV_BASE_URL` + `/setup`),
2. jednorázový `setup-token` vypsaný v Kroku 4,
3. krátkou připomínku, aby si po nastavení stáhl první zálohu tlačítkem v **Nastavení → Stáhnout přenosnou zálohu**.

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
