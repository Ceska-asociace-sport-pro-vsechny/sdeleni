# Příručka redaktora a správce – Sdělení ČASPV

Tento jediný společný návod popisuje celé **Redakční studio Sdělení ČASPV**. Aby bylo na první pohled jasné, co dělá **Redaktor** a co je vyhrazeno pouze **Správci systému**, je příručka rozdělena na **Část A (každodenní práce Redaktora)** a **Část B (správa systému na konci dokumentu)** a v celém textu jsou použity výrazné štítky rolí.

## Kdo co dělá: Redaktor vs. Správce

| Oblast | Role | Kde v aplikaci |
|---|---|---|
| Nahrávání podkladů (DOCX, PDF, Excel, MSG/EML, ZIP) | [REDAKTOR I SPRÁVCE] | `/podklady` |
| Správa sledovaných webů (přidat / odebrat) | [REDAKTOR I SPRÁVCE] | `/zdroje` |
| Spuštění sběru zdrojů a vygenerování AI návrhu | [REDAKTOR I SPRÁVCE] | `/` (Přehled) |
| Úprava textu v Editoru, citace `[Zdroj #N]`, chat AI Redaktor | [REDAKTOR I SPRÁVCE] | `/vydani/RRRR_MM` |
| Zkušební e-mail sobě, schválení revize, správa adresáře | [REDAKTOR I SPRÁVCE] | `Rozesílka`, `/adresy` |
| Podpis, pozdrav, změna vlastního hesla, stažení PDF návodu | [REDAKTOR I SPRÁVCE] | `/nastaveni` |
| První instalace (`/setup`), pozvánky a aktivace uživatelů | [JEN SPRÁVCE] | `/nastaveni` |
| Nastavení AI modelu, API klíče, rozpočtu USD, SMTP/IMAP a 1. vlny | [JEN SPRÁVCE] | `/nastaveni` |
| Ostré odeslání fází rozesílky (1. vlna, VV, všichni) | [JEN SPRÁVCE] | `/vydani/RRRR_MM/rozesilka` |
| Schválení změn kódu a PDF šablon navržených AI Správcem | [JEN SPRÁVCE] | `/asistent?mode=sysadmin` |
| Zdraví systému, raw YAML zdrojů a kompletní záloha `.tar.gz` | [JEN SPRÁVCE] | `/doctor`, `/nastaveni` |

---

## ČÁST A – Návod pro REDAKTORA [REDAKTOR]

Tato část pokrývá kompletní přípravu měsíčního čísla Sdělení. Pro běžnou redakční práci nepotřebujete žádná správcovská oprávnění ani technické znalosti.

### A1. Přihlášení, zapomenuté heslo a vlastní nastavení [REDAKTOR]
1. Po obdržení pozvánky od správce klikněte na jednorázový aktivační odkaz (platný 24 hodin) a zvolte si heslo o délce alespoň 12 znaků.
2. Přihlašujete se vždy svým **e-mailem** a heslem na přihlašovací stránce. Pokud heslo zapomenete, zadejte svůj e-mail do rámečku *Zapomenuté heslo* – přijde vám jednorázový přihlašovací odkaz na 15 minut.
3. V záložce **Nastavení** můžete kdykoli upravit svůj redakční **Pozdrav** a **Podpis**, změnit vlastní heslo a stáhnout vždy aktuální verzi tohoto PDF návodu.

### A2. Vložení podkladů a sledované weby [REDAKTOR]
1. V horním menu klikněte na **Podklady** (`/podklady`) a přetáhněte soubory od oddílů a komisí myší do rámečku. Podporovány jsou `.docx`, `.pdf`, `.xlsx`/`.xls`, `.pptx`, `.msg`/`.eml`, `.txt` i hromadné balíky **`.zip`**, které se samy bezpečně rozbalí.
2. Nahrané podklady se uchovávají a automaticky mažou po **366 dnech** (vydaná čísla v archivu zůstávají natrvalo).
3. Na stránce **Sledované zdroje** (`/zdroje`) vidíte seznam sledovaných webových stránek, můžete je filtrovat, přidávat nové URL (doména se povolí automaticky) nebo nepoužívané weby odebírat.

### A3. Sběr zdrojů a vygenerování návrhu (AI) [REDAKTOR]
1. Na stránce **Přehled** (`/`) zkontrolujte aktuální vydání a klikněte na **„Posbírat zdroje a vygenerovat návrh (AI)“**.
2. Zpracování velkého počtu podkladů a webů trvá přibližně **2 až 4 minuty**. Průběh vidíte na živém ukazateli s časomírou na Přehledu i v horní liště napříč ostatními stránkami (tlačítko je po dobu běhu zamčené proti nechtěnému dvojitému spuštění). Po dokončení se Editor otevře automaticky.

### A4. Úpravy textu v Editoru a chat AI Redaktor [REDAKTOR]
1. V **Editoru a náhledu** (`/vydani/RRRR_MM`) upravujete vlevo Markdown text a vpravo okamžitě kontrolujete vysázené **PDF**, **Web HTML5**, **Náhled e-mailu** i **Audit rozporů**.
2. Nad editorem nastavíte pole **Číslo sestavil/a** – jméno redaktora se propíše do zápatí všech 4 výstupů. Tlačítky `[Zdroj #N]` pod editorem jedním klikem ověříte přesnou větu a odkaz z podkladů.
3. V pravém panelu na záložce **AI Redaktor (Chat)** (nebo na stránce **AI Asistent**) můžete psát pokyny česky (odeslání klávesou `Enter`) nebo použít 4 rychlá tlačítka: *Doplnit z podkladů*, *Zkrátit (Smart Brevity)*, *Spolkový tón ČASPV*, *Zkontrolovat termíny a částky*. AI Redaktor má k dispozici všechny lokální podklady, konverzace se trvale ukládá a každou úpravu textu vrátíte jedním kliknutím tlačítkem **Vrátit předchozí revizi**.

> [JEN SPRÁVCE] Pokud v chatu AI Redaktora požádáte o změnu vzhledu PDF (logo, okraje, barvy) nebo úpravu programu, AI Redaktor požadavek rozpozná a nabídne tlačítko **Předat AI Správci**. Samotný návrh změny kódu pak musí zkontrolovat a schválit **Správce systému**.

### A5. Příprava rozesílky a správa adresáře [REDAKTOR]
1. V záložce **Rozesílka** odešlete **zkušební e-mail sobě** a zkontrolujte zobrazení. Bez testovacího e-mailu aktuální revize nelze vydání odeslat dál.
2. Poté potvrďte text tlačítkem **Schválit aktuální revizi**. *(Jakákoli následná úprava textu schválení automaticky zruší, aby nikdy neodešla nezkontrolovaná verze.)*
3. V záložce **Adresář** (`/adresy`) můžete přidávat, vypínat a mazat kontakty příjemců nebo provádět CSV export/import pro Excel.

> [JEN SPRÁVCE] Ostré odeslání jednotlivých fází rozesílky (Fáze 1 – 1. vlna, Fáze 2 – VV/sekretariát, Fáze 3 – všem po vypsání potvrzovacího kódu) smí z bezpečnostních důvodů spustit pouze **Správce systému**.

---

## ČÁST B – Návod pro SPRÁVCE SYSTÉMU [JEN SPRÁVCE]

Následující funkce jsou přístupné výhradně uživatelům s rolí **Správce** (`admin`). Redaktor tato nastavení v prohlížeči nevidí a nemá k nim přístup.

### B1. První spuštění (`/setup`) a správa uživatelů [JEN SPRÁVCE]
1. Při první instalaci otevřete průvodce `/setup` (v soukromé síti bez ručního tokenu; na veřejné doméně s klikacím odkazem `caspv setup-token --url`), zadejte e-mail prvního správce, heslo (min. 12 znaků), podpis a pozdrav.
2. Nové kolegy zvete přes **Nastavení → Správa uživatelů a předání přístupu**: zadejte e-mail a vyberte roli **Redaktor** nebo **Správce**. Heslo se e-mailem nikdy neposílá – uživatel si jej nastaví sám přes 24hodinový aktivační odkaz. Účty lze kdykoli jedním klikem aktivovat nebo deaktivovat.

### B2. Nastavení AI poskytovatele, rozpočtu a pošty [JEN SPRÁVCE]
1. V **Nastavení** vybíráte AI poskytovatele (**Google Gemini**, **OpenAI** nebo **Anthropic**), aktuální model (včetně načtení živého seznamu z API), měsíční limit v USD a vkládáte zašifrovaný **LLM API klíč** (po uložení je vidět jen zkrácená značka a tlačítko **Otestovat uložený AI klíč**).
2. V sekci **Pošta** volíte režim **Vlastní schránka (SMTP + IMAP)**, **Google (Gmail)** nebo **Microsoft (Outlook/M365)**, odesílací adresu `From` (automaticky se sladí se schránkou, pokud zůstala zástupná adresa) a e-mail příjemce **1. vlny kontroly**.

### B3. Ostrá rozesílka po fázích a odblokování stavu `UNKNOWN` [JEN SPRÁVCE]
1. Po schválení revize spouští správce na stránce **Rozesílka** postupně **Fázi 1 (1. vlna – první kontrola)**, **Fázi 2 (VV a sekretariát)** a po opsání potvrzovacího kódu vydání **Fázi 3 (Ostrá rozesílka všem)**.
2. V automatickém režimu plánovač posouvá jednotlivé kroky v 1. týdnu v měsíci od pondělí do středy v 06:15.
3. Pokud by odesílání skončilo výpadkem v nejasném stavu `UNKNOWN`, blokuje pojistka další rozesílku, dokud správce na **Přehledu** nepotvrdí, zda e-mail odešel, nebo ne.

### B4. AI Správce kódu – schvalování, zamítání a Rollback [JEN SPRÁVCE]
1. Na stránce **AI Asistent → AI Správce (Kód aplikace)** (`/asistent?mode=sysadmin`) může správce přímo zadávat úpravy vzhledu PDF/DOCX/Webu i kódu aplikace (nebo převzít požadavek předaný od Redaktora).
2. Každý návrh projde kontrolou syntaxe a testů v izolovaném pískovišti. Teprve po schválení správcem (`Schválit, uložit do Gitu a nasadit`) se změna zapíše do Gitu a nasadí. V případě potřeby lze každou změnu jediným kliknutím vrátit zpět (**Rollback**).

### B5. Zdraví systému (`/doctor`), YAML zdrojů a záloha (`.tar.gz`) [JEN SPRÁVCE]
1. Záložka **Zdraví** (`/doctor`) v horním menu ověřuje integritu SQLite databáze, fonty, WeasyPrint, MRML, AI spojení i připojení k poště.
2. Na stránce **Nastavení** vpravo má správce navíc pokročilý editor `config/zdroje_webu.yaml` a tlačítko **Stáhnout přenosnou zálohu (`.tar.gz`)** se všemi daty, konfigurací a zašifrovanými klíči pro rychlý přesun na jiný server.
