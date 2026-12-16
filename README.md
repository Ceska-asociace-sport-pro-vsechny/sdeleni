# Sdělení ČASPV 2.0 – Přenositelné redakční studio

Soběstačná, v jednom Docker kontejneru zabalená webová aplikace pro tvorbu, ověřování, sazbu a rozesílku měsíčního spolkového zpravodaje **Sdělení ČASPV**.

- **100 % vše uvnitř kontejneru:** kód, weby, fonty (`Liberation Sans`), šablony, databáze SQLite WAL, zálohy i šifrovaná tajemství žijí uvnitř pojmenovaných Docker svazků.
- **4 výstupy z jednoho zdroje:** přístupné tiskové **PDF/UA** (`WeasyPrint`), editovatelný **DOCX** pro kraje (`python-docx`), responzivní **Web HTML5** (WCAG 2.2 AA s filtry podle role) a **HTML e-mail** (`mrml` / Rust MJML s hlídáním limitu ≤ 80 KB pro Gmail/Seznam/Outlook).
- **Navrženo pro netechnického redaktora i AI asistenta:** instalace na nový počítač nebo server trvá pár minut pomocí `docker compose up -d` a návodu [INSTALL_FOR_AI.md](INSTALL_FOR_AI.md).

## Rychlý start (Docker)

```bash
cp .env.example .env
docker compose up -d --build
docker compose exec caspv-sdeleni caspv setup-token
```

Poté otevřete `http://localhost:8080` a dokončete 5krokového průvodce nastavením v prohlížeči.

## Dokumentace
- [PRIRUCKA_REDAKTORA.md](PRIRUCKA_REDAKTORA.md) – návod pro redaktora v prohlížeči
- [INSTALL_FOR_AI.md](INSTALL_FOR_AI.md) – instalační a migrační příručka pro AI agenta
- [AGENTS.md](AGENTS.md) – technická pravidla projektu
