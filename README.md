# PanelWatch — Skilled AI Agentic GitHub Pages Edition

Magyar nyelvű, több-ügynökös (Multi-Agent) `#1` képregény-megjelenés és hype-követő alkalmazás. A GitHub Actions minden szerdán (a kiadói bejelentések napján) automatikusan lefuttatja a **Skilled AI Agent** folyamatot, a GitHub Pages pedig kiszolgálja a borítónézetes felületet.

## Implementált AI Agent Képességek (Skills)

1. **Stateful Memory:** Betölti az előző `data/releases.json` állapotot, kiszámolja a heti `hype_delta` és `invest_delta` változásokat, és elkerüli a már frissen elemzett füzetek felesleges újrafuttatását.
2. **Scout & Extractor Agent:** Feltérképezi a `comicreleases.com` Solicitations kategóriáját (keresési fallbackkel), kiszűri a one-shot, facsimile, reprint és TPB kiadásokat, és kinyeri a borítóképeket (`cover_image`).
3. **Fast Triage Skill (`gemini-3.5-flash-lite`):** Gyors előszűrést végez minden `#1` jelöltön, és csak a kiemelt potenciállal rendelkező füzeteket küldi tovább drágább élő keresésre és képelemzésre.
4. **Skilled Market & Key Analyst (`gemini-3-flash` + Google Search):**
   - **KeyIssueForensics:** Rejtett első megjelenések és kiadói kulcsszavak azonosítása.
   - **CreatorPedigree:** Írói és rajzolói múlt értékelése (különös tekintettel az alacsonyabb példányszámú indie `#1` indításokra).
   - **VariantArbitrage:** Incentive variánsok (`1:25`, `1:50`, `1:100`) és kiemelt borítóművészek azonosítása.
   - **FOCVelocity:** Előrendelési lendület és korai 2. nyomások figyelése.
5. **Multimodal Visual Cover Critic:** A borítóképet közvetlenül Gemini Vision bemeneten keresztül értékeli (`Art: 1–10` pontszám és magyar nyelvű vizuális kritika).
6. **Breakout Alerting:** Opcionális Discord (`DISCORD_WEBHOOK_URL`) vagy Telegram (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`) értesítés kiemelkedő (`>= 8/10`) vagy gyorsan erősödő (`+Δ`) megjelenésekről.

## Telepítés és Push

```bash
git pull --rebase origin main
git add scripts/collect.py .github/workflows/update.yml index.html README.md
git commit -m "feat: integrate full Skilled AI Agent architecture, vision critic, and memory"
git push origin main
```