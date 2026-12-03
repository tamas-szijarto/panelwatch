# PanelWatch — Skilled AI Agentic GitHub Pages Edition

Magyar nyelvű, több-ügynökös (Multi-Agent) `#1` képregény-megjelenés és hype-követő alkalmazás. A GitHub Actions minden szerdán (a kiadói bejelentések napján) automatikusan lefuttatja a **Skilled AI Agent** folyamatot, a GitHub Pages pedig kiszolgálja a borítónézetes és variáns-ajánló felületet.

## Implementált AI Agent Képességek (Skills)

1. **Stateful Memory:** Betölti az előző `data/releases.json` állapotot, kiszámolja a heti `hype_delta` és `invest_delta` változásokat, és elkerüli a már frissen elemzett füzetek felesleges újrafuttatását.
2. **Latest-Only Solicitation Scout (`comicreleases.com/category/solicitations/`):** Nincs fix hónap: minden futáskor az RSS-ből és a kategóriaoldalakról kiderítve a legfrissebb solicitation hónapot, és csak a legutóbbi `PANELWATCH_LATEST_MONTHS` (alap: 2) hónap kiadói posztjait ellenőrzi. A megjelenési ablak is ehhez igazodik. Borítóképek (`cover_image`) kinyerésével.
3. **Dual Flash-Lite Triage (`gemini-3.5-flash-lite` + `gemini-3.1-flash-lite`):** Gyors additív pontozással előszűri az összes `#1` jelöltet.
4. **Frontier Skilled Market & Key Analyst (`gemini-4-hydrogen` / `gemini-3-flash`):**
   - **KeyIssueForensics:** Rejtett első megjelenések és kiadói kulcsszavak azonosítása.
   - **CreatorPedigree:** Írói és rajzolói múlt értékelése (különös tekintettel az alacsonyabb példányszámú indie `#1` indításokra).
   - **VariantArbitrage:** Incentive variánsok (`1:25`, `1:50`, `1:100`) és kiemelt borítóművészek rangsorolása (`suggested_variants`).
   - **FOCVelocity:** Élő Bleeding Cool / ComicsBeat / Reddit RSS visszhangok beépítése.
5. **FOC Guard (Final Order Cutoff):** Minden futáskor ellenőrzi a FOC dátumot, forrás-prioritással:
   1. **Lunar Distribution** terjesztői FOC-katalógus (`lunardistribution.com/?foc=…`, DC, Image, Vault, Mad Cave, Titan és sok indie): pontos FOC és bolti megjelenési dátum, ratio variánsok; az itt one-shotként vagy facsimile-ként listázott füzeteket kiszűri.
   2. **Kiadói solicitation** (pl. a Marvel megjelenési menetrendje).
   3. **Becslés:** a megjelenés előtti ~4. hét hétfője, „becsült” jelöléssel.

   A `PANELWATCH_FOC_WARN_DAYS` (alap: 7) napon belüli FOC-okat jelzi (log, felület, Discord/Telegram), a lejárt FOC-ú füzeteket törli. A felület élőben számol. A PRH Comics (Marvel, BOOM!, Dark Horse, IDW, Oni) FOC-listái csak bejelentkezett kereskedői API-n érhetők el, ezért azokat nem olvassa. A boltod saját határideje a terjesztői FOC-nál korábbi lehet.
6. **Breakout Alerting:** Opcionális Discord (`DISCORD_WEBHOOK_URL`) vagy Telegram (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`) értesítés kiemelkedő (`>= 8/10`) vagy gyorsan erősödő (`+Δ`) megjelenésekről.

## Fejlesztés

```bash
pip install -r requirements.txt pytest
python -m pytest -q tests          # egységtesztek
GEMINI_API_KEY=... python scripts/collect.py   # kulcs nélkül heurisztikus fallback fut
```

Megjegyzés: a Gemini modellnevek (`GEMINI_ANALYST_MODEL`) környezeti változóval állíthatók; ismeretlen modell esetén a script automatikusan a következő fallback modellre lép. Már elemzett füzetek eredménye (pontszámok, variánsok) megmarad, ha az AI nem elérhető. A frontend minden scrape-elt adatot escape-el (XSS védelem).
