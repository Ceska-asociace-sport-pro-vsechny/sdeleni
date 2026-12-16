# Příručka redaktora – Sdělení ČASPV 2.9

Vítejte v webovém **Redakčním studiu Sdělení ČASPV**. Vše ovládáte jednoduše v internetovém prohlížeči bez znalosti programování nebo příkazové řádky.

---

## 1. Jak začít (První spuštění a předání přístupu kolegovi)
1. Otevřete adresu studia ve svém prohlížeči (např. `http://localhost:8080`).
2. Na obrazovce **První nastavení (`/setup`)** zadejte svůj **e-mail** (ten bude vaším přihlašovacím jménem), **heslo** (min. 12 znaků – můžete kliknout na **Vygenerovat silné heslo** a uložit ho v prohlížeči) a potvrďte podpis předsedy a spolkový pozdrav (*Pohyb je život!*). *(V soukromé síti se nevyžaduje žádný ruční instalační token; na veřejné doméně stačí otevřít klikací odkaz z instalace.)*
3. **AI model a pošta:** Při prvním nastavení (i kdykoli později v **Nastavení**) vyberete poskytovatele AI (**Google Gemini**, **OpenAI** nebo **Anthropic**) a ihned se nabídne jeho aktuální seznam modelů. U pošty vyberete buď **Vlastní schránku (SMTP + IMAP)**, **Google (Gmail)**, nebo **Microsoft (Outlook/M365)** – servery pro Google a Microsoft se doplní samy.
4. **Přidání dalšího správce nebo redaktora:** V **Nastavení → Správa uživatelů a předání přístupu** stačí zadat **e-mail** nového člověka a zvolit roli (**Redaktor** nebo **Správce**). Systém mu pošle jednorázový aktivační odkaz platný 24 hodin – po kliknutí si sám zvolí vlastní heslo.
5. **Zapomenuté heslo:** Na přihlašovací stránce zadejte svůj e-mail do rámečku *Zapomenuté heslo* – přijde vám jednorázový přihlašovací odkaz na 15 minut.

## 2. Jak vložit podklady pro nové číslo
1. V horním menu klikněte na **Podklady**.
2. Přetáhněte soubory od oddílů a komisí myší do rámečku (podporovány jsou Word `.docx`, `.pdf`, Excel `.xlsx`/`.xls`, prezentace `.pptx`, uložené e-maily `.msg`/`.eml`, `.txt` i hromadné balíky `.zip`, které se samy bezpečně rozbalí). Podklady se automaticky mažou po **366 dnech** (vydaná čísla v archivu zůstávají zachována).
3. Na stránce **Přehled** klikněte na **„Posbírat zdroje a vygenerovat návrh (AI)“**. Průběh uvidíte živě na ukazateli.

## 2B. Sledované zdroje (`/zdroje`)
V horním menu klikněte na **Sledované zdroje**:
- Zobrazuje přehledný seznam všech sledovaných webových stránek s možností filtrování podle kategorie i rychlého vyhledávání.
- **Přidat nový web:** Zadejte URL adresu a vyberte kategorii – aplikace automaticky povolí příslušnou doménu pro bezpečné stahování podkladů.
- **Odebrat web:** Tlačítkem **Odebrat** u příslušného řádku stránku ze sledování vyřadíte.

## 3. Jak upravit text a zkontrolovat fakta
1. V záložce **Editor a náhled** máte vlevo text Sdělení s tlačítky pro tučné písmo, nadpisy a odkazy, vpravo okamžitý náhled vysázeného **PDF**, **Webu**, **E-mailu** i **Auditu rozporů**.
2. **Ověření jedním klikem:** Tlačítka `[Zdroj #N]` pod editorem ukážou přesnou větu a odkaz z původního podkladu, odkud AI informaci převzalo. (Při tisku a rozesílce se tyto interní značky samy schovají.)
3. **Úpravy pomocí AI bez rizika:** Do políčka pod editorem napište česky, co chcete změnit (např. *„Doplň termín 20. 2. a zkrať zprávu o grantech“*), a zvolte akci. AI nejprve ukáže barevné srovnání změn nahoře – vy rozhodnete tlačítkem **Přijmout** nebo **Zahodit**.
4. Po každé úpravě klikněte na **„Uložit text a přesázet PDF + DOCX“** a zkontrolujte živé PDF vpravo. Nad editorem můžete upravit i pole **Číslo sestavil/a** – jméno redaktora se automaticky propíše do zápatí PDF, DOCX, Webu i e-mailu.
5. V pravém panelu na záložce **Audit rozporů** se kdykoli můžete vrátit ke starší uložené verzi jediným kliknutím.

## 3B. Přímý chat s AI Redaktorem a AI Správcem (`AI Asistent`)
V horním menu klikněte na **AI Asistent** (nebo rovnou v **Editoru a náhledu** na záložku **AI Redaktor (Chat)** vpravo):
- **AI Redaktor (Sdělení):** Napište česky požadavek na úpravu bulletinu, pozdravu, podpisu nebo pravidel. AI text ihned uloží jako novou revizi a přesází PDF, DOCX i Web (změny ve Sdělení nevyžadují schválení správce a jedním kliknutím je můžete vrátit zpět).
- **AI Správce (Kód aplikace):** Potřebujete upravit vzhled PDF, přidat nové tlačítko nebo změnit chování webu? Popište požadavek AI Správci. Ten návrh nejprve ověří v izolovaném pískovišti a **správce systému** ho následně jedním kliknutím schválí, nasadí do Gitu (s možností vrácení zpět) nebo zamítne.

## 4. Jak Sdělení schválit a rozeslat (3 pojistky proti omylu)
V záložce **Rozesílka** vidíte stav kontrol před odesláním:
1. **Odeslat testovací e-mail:** Nejprve pošlete náhled sobě na kontrolu. Dokud neodešlete test aktuální verze, ostrá rozesílka je zamčená.
2. **Schválit aktuální revizi:** Tím potvrdíte text ke zveřejnění. *(Pozor: kdykoli poté text znovu upravíte, schválení se pro jistotu samo zruší.)*
3. **Odeslání po fázích:** První verze návrhu (**Fáze 1 – 1. vlna**) se po prvním nastavení posílá automaticky na e-mail správce (kdykoli to můžete změnit v **Nastavení** nebo **Adresáři** na předsedu či jiného kontrolora). Následuje **Fáze 2 (VV a sekretariát)** a nakonec po vypsání kódu vydání spustíte **Ostrou rozesílku všem**.
   *(V automatickém režimu plánovač vše sám posouvá v 1. týdnu v měsíci od pondělí do středy v 06:15.)*

## 5. Správa adresáře a přenos na jiný počítač
- V záložce **Adresář** přidáváte, vypínáte a mažete příjemce, nebo si jedním kliknutím stáhnete/nahrajete tabulku CSV pro Excel.
- V záložce **Nastavení** můžete kdykoli změnit podpis, pozdrav, seznam sledovaných krajských webů nebo kliknout na **„Stáhnout přenosnou zálohu (.tar.gz)“** – z tohoto jediného souboru lze celé studio během chvíle obnovit na jakémkoli jiném počítači nebo serveru.
