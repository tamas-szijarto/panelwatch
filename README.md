# PanelWatch — Skilled AI Agentic GitHub Pages Edition

Magyar nyelvű, több-ügynökös (Multi-Agent) `#1` képregény-megjelenés és hype-követő alkalmazás. A GitHub Actions minden szerdán (a kiadói bejelentések napján) automatikusan lefuttatja a **Skilled AI Agent** folyamatot, a GitHub Pages pedig kiszolgálja a borítónézetes és variáns-ajánló felületet.

## Implementált AI Agent Képességek (Skills)

1. **Stateful Memory:** Betölti az előző `data/releases.json` állapotot, kiszámolja a heti `hype_delta` és `invest_delta` változásokat, és elkerüli a már frissen elemzett füzetek felesleges újrafuttatását.
2. **Latest-Only Solicitation Scout (`comicreleases.com/category/solicitations/`):** Nincs fix hónap: minden futáskor az RSS-ből és a kategóriaoldalakról kiderítve a legfrissebb solicitation hónapot, és csak a legutóbbi `PANELWATCH_LATEST_MONTHS` (alap: 2) hónap kiadói posztjait ellenőrzi. A megjelenési ablak is ehhez igazodik. Borítóképek (`cover_image`) kinyerésével.
3. **Determinisztikus előszűrés:** a `#1` jelölteket szabályalapú parser nyeri ki (AI-hívás nélkül), az AI-keretet a legígéretesebb füzetekre költi először.
4. **Skilled Market & Key Analyst – csak ingyenes (free tier) Gemini modellek:** `gemini-4-hydrogen` (5 RPM / 20 RPD) → `gemini-3.8-flash` (5/20) → `gemini-3.6-flash` (5/20) → `gemini-3.5-flash-lite` (15/500) → `gemini-3.1-flash-lite` (15/500). A script modellenként tartja az RPM-et, futásonként a napi keret 75%-át használja, a napi kvóta (429) vagy túlterhelés (503) esetén azonnal a következő modellre vált. Fizetős modellt (Neon, Carbon) nem használ. Ha egy füzetet tartalék modell elemzett, egy későbbi futás a Hydrogennel újraelemzi. A Google Search grounding ingyenes szinten nem érhető el, ezért alapból ki van kapcsolva (`PANELWATCH_SEARCH_GROUNDING=1` fizetős szinten).
   - **KeyIssueForensics:** Rejtett első megjelenések és kiadói kulcsszavak azonosítása.
   - **CreatorPedigree:** Írói és rajzolói múlt értékelése (különös tekintettel az alacsonyabb példányszámú indie `#1` indításokra).
   - **VariantArbitrage:** Incentive variánsok (`1:25`, `1:50`, `1:100`) és kiemelt borítóművészek rangsorolása (`suggested_variants`).
   - **FOCVelocity:** Élő Bleeding Cool / ComicsBeat / Reddit RSS visszhangok beépítése.
5. **FOC Guard (Final Order Cutoff):** Minden szerdai futáskor ellenőrzi a FOC és a bolti megjelenési dátumot, forrás-prioritással:
   1. **Penguin Random House Comics** nyilvános FOC-listája ([comics-foc-date-one-week](https://prhcomics.com/dynamic-titlelist/comics-foc-date-one-week/), ugyanazon a végponton 4 héttel vissza és 12 héttel előre): Marvel, BOOM!, Dark Horse, IDW, Oni és mások.
   2. **Lunar Distribution** FOC-katalógusa (`lunardistribution.com/?foc=…`): DC, Image, Vault, Mad Cave, Titan és sok indie.
   3. **Kiadói solicitation** (pl. a Marvel megjelenési menetrendje).
   4. **Becslés:** a megjelenés előtti ~4. hét hétfője, „becsült” jelöléssel.

   A terjesztő által facsimile-ként/újranyomásként listázott `#1`-eket kiszűri; a one-shotokat megtartja, `kind: "one-shot"` jelöléssel (ONE-SHOT jelvény és típusszűrő a felületen), a ratio variánsokat a terjesztői listából veszi. A `PANELWATCH_FOC_WARN_DAYS` (alap: 7) napon belüli FOC-okat jelzi (log, felület, Discord/Telegram), a lejárt FOC-ú füzeteket törli. A felület élőben számol. A forrásokat a `PANELWATCH_PRH_FOC=0` / `PANELWATCH_LUNAR_FOC=0` kapcsolja ki. A boltod saját határideje a terjesztői FOC-nál korábbi lehet.
6. **Breakout Alerting:** Opcionális Discord (`DISCORD_WEBHOOK_URL`) vagy Telegram (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`) értesítés kiemelkedő (`>= 8/10`) vagy gyorsan erősödő (`+Δ`) megjelenésekről.

7. **Kedvenc alkotók és karakterek:** a felületen alkotókat (író, rajzoló, borítóművész) és karaktereket jelölhetsz kedvencnek; a kártyán az író / rajzoló neve melletti ☆ csillaggal is. Az ezekhez illő füzeteket rózsaszín kerettel és „ÚJ” jelöléssel kiemeli, külön listában és szűrővel mutatja (ékezetfüggetlen, teljes szavas egyezés). A kedvencek csak az adott böngészőben tárolódnak.

8. **Decision 1 előszűrés (`gemini-decision-1`, ingyenes 200 RPM / 10 000 RPD):** minden jelöltre kalibrált valószínűséget ad: valódi új sorozat-e, key issue-e, mekkora a gyűjtői kereslet (0–4). Ezzel kiszűri a nem-sorozat `#1`-eket, rangsorolja az AI-sort, és jobb alappontszámot ad, ha generatív modell nem érhető el.
9. **Kötegelt AI elemzés:** egy kérés `PANELWATCH_AI_BATCH` (alap: 5) füzetet elemez, így az ingyenes napi keret (Hydrogen: 20 kérés) kb. 5× több füzetre elég.
10. **Előzmények és trend (`data/history.json`):** futásonként pillanatkép füzetenként (hype, invest, modell, FOC, kereslet); a heti Δ az előző futási naphoz mér, a kártyán mini trendgrafikon látszik.
11. **Utólagos ellenőrzés és pontosság:** ha a PRH vagy a Lunar 2nd/3rd printinget listáz egy `#1`-hez, az első nyomás elfogyott (🔥 Elfogyott jelvény, értesítés). A megjelenés után ≥ 60 nappal a PanelWatch összeveti ezt a korábbi hype-pal (pontossági riport hype-sávonként), és a kalibrációt visszaadja az AI promptnak.
12. **Személyes értesítések (`data/watchlist.json`):** a felületen a kedvencek panel „⬇ watchlist.json” gombjával letöltött fájlt a repóba téve a szerdai futás külön jelzi az új `#1`-eket a kedvenc alkotóidtól / karaktereidtől és a feliratkozott füzetek közeli FOC-ját. A felület a repóbeli listát automatikusan beolvassa.
13. **Forrás-ellenőrzés:** minden futás rögzíti, hány posztot, oldalt, `#1` jelöltet és PRH/Lunar terméket talált; ha egy forrás 0-t ad vagy 30% alá esik, a felület és az értesítés figyelmeztet. Valódi, mentett oldalakon futó regressziós tesztek (`tests/fixtures/`) jelzik a parser-töréseket.

## Fejlesztés

```bash
pip install -r requirements.txt pytest   # Python >= 3.11 (google-genai 3.x)
python -m pytest -q tests          # egységtesztek
GEMINI_API_KEY=... python scripts/collect.py   # kulcs nélkül heurisztikus fallback fut
```

Megjegyzés: a Gemini modellnevek (`GEMINI_ANALYST_MODEL`) környezeti változóval állíthatók; ismeretlen modell esetén a script automatikusan a következő fallback modellre lép. Már elemzett füzetek eredménye (pontszámok, variánsok) megmarad, ha az AI nem elérhető. A frontend minden scrape-elt adatot escape-el (XSS védelem).

14. **Terjesztő-vezérelt felfedezés (`scripts/distributor.py`):** a PRH és a Lunar listáiban szereplő `#1`-ek közül azokat is felveszi, amelyeket a comicreleases.com solicitation oldalak nem tartalmaznak (📦 jelvény). Kiszűri a csomagokat (bundle), merchandise-t, korlátozott/convention kiadásokat, régi évjáratú (`(2021)`) újrakiadásokat, magazinokat és a `VOL`/TPB köteteket. Szinopszis nincs hozzájuk, ezért az AI elemzés alacsony megbízhatóságú; a Lunar szerepkörös alkotói (író/rajzoló/borító) és borítóképei jönnek. Kikapcsolás: `PANELWATCH_DISTRIBUTOR_DISCOVERY=0`.
