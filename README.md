# PanelWatch – #1 comic release, FOC and hype tracker

A multi-agent `#1` comic release and hype tracker. Every Wednesday (the day publishers announce new solicitations) GitHub Actions runs the **Skilled AI Agent** pipeline automatically, and GitHub Pages serves the cover-based browsing and variant-recommendation UI.

## Implemented AI Agent Capabilities (Skills)

1. **Stateful Memory:** Loads the previous `data/releases.json` state, computes the weekly `hype_delta` and `invest_delta` changes, and avoids re-running issues that were analyzed recently.
2. **Latest-Only Solicitation Scout (`comicreleases.com/category/solicitations/`):** There is no fixed month: on every run it discovers the latest solicitation month from the RSS feed and the category pages, and checks only the publisher posts of the most recent `PANELWATCH_LATEST_MONTHS` months (default: 2). The release window follows the same logic. Cover images (`cover_image`) are extracted as well.
3. **Deterministic pre-filtering:** `#1` candidates are extracted by a rule-based parser (no AI calls); the AI budget is spent on the most promising issues first.
4. **Skilled Market & Key Analyst – free-tier Gemini models only:** `gemini-4-hydrogen` (5 RPM / 20 RPD) → `gemini-3.8-flash` (5/20) → `gemini-3.6-flash` (5/20) → `gemini-3.5-flash-lite` (15/500) → `gemini-3.1-flash-lite` (15/500). The script tracks RPM per model, uses 75% of the daily quota per run, and switches immediately to the next model on a daily quota error (429) or overload (503). It never uses paid models (Neon, Carbon). If an issue was analyzed by a fallback model, a later run re-analyzes it with Hydrogen. Google Search grounding is not available on the free tier, so it is off by default (`PANELWATCH_SEARCH_GROUNDING=1` on a paid tier).
   - **KeyIssueForensics:** Identifies hidden first appearances and publisher keywords.
   - **CreatorPedigree:** Evaluates the writer's and artist's track record (especially for indie `#1` launches with lower print runs).
   - **VariantArbitrage:** Ranks incentive variants (`1:25`, `1:50`, `1:100`) and standout cover artists (`suggested_variants`).
   - **FOCVelocity:** Incorporates live Bleeding Cool / ComicsBeat / Reddit RSS buzz.
5. **FOC Guard (Final Order Cutoff):** On every Wednesday run it checks the FOC and in-store release dates, using this source priority:
   1. **Penguin Random House Comics** public FOC list ([comics-foc-date-one-week](https://prhcomics.com/dynamic-titlelist/comics-foc-date-one-week/), the same endpoint going 4 weeks back and 12 weeks ahead): Marvel, BOOM!, Dark Horse, IDW, Oni and others.
   2. **Lunar Distribution** FOC catalog (`lunardistribution.com/?foc=…`): DC, Image, Vault, Mad Cave, Titan and many indies.
   3. **Publisher solicitation** (e.g. Marvel's release schedule).
   4. **Estimate:** the Monday ~4 weeks before release, marked as "estimated".

   It filters out `#1`s that the distributor lists as facsimiles/reprints; one-shots are kept and flagged `kind: "one-shot"` (ONE-SHOT badge and type filter in the UI), and ratio variants are taken from the distributor list. FOCs within `PANELWATCH_FOC_WARN_DAYS` (default: 7) days are flagged (log, UI, Discord/Telegram), and issues whose FOC has passed are removed. The UI counts days live. The sources can be switched off with `PANELWATCH_PRH_FOC=0` / `PANELWATCH_LUNAR_FOC=0`. Your own shop's deadline may be earlier than the distributor FOC.
6. **Breakout Alerting:** Optional Discord (`DISCORD_WEBHOOK_URL`) or Telegram (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`) notifications for standout (`>= 8/10`) or fast-rising (`+Δ`) releases.

7. **Favorite creators and characters:** In the UI you can mark creators (writer, artist, cover artist) and characters as favorites, also with the ☆ star next to the writer / artist name on a card. Matching issues are highlighted with a pink border and a "NEW" badge, shown in a separate list and available as a filter (accent-insensitive, whole-word matching). Favorites are stored only in the current browser.

8. **Decision 1 pre-filter (`gemini-decision-1`, free 200 RPM / 10,000 RPD):** Gives every candidate calibrated probabilities: is it a genuine new series, is it a key issue, and how high is collector demand (0–4). It filters out non-series `#1`s, ranks the AI queue, and provides a better baseline score when no generative model is available.
9. **Batched AI analysis:** One request analyzes `PANELWATCH_AI_BATCH` (default: 5) issues, so the free daily quota (Hydrogen: 20 requests) covers about 5× more issues.
10. **History and trends (`data/history.json`):** A snapshot per issue on every run (hype, invest, model, FOC, demand); the weekly Δ is measured against the previous run day, and the card shows a mini trend chart.
11. **Follow-up checks and accuracy:** If PRH or Lunar lists a 2nd/3rd printing for a `#1`, the first printing has sold out (🔥 Sold-out badge, notification). At least 60 days after release, PanelWatch compares this with the earlier hype (accuracy report per hype band) and feeds the calibration back into the AI prompt.
12. **Personal notifications (`data/watchlist.json`):** Put the file downloaded with the "⬇ watchlist.json" button of the favorites panel into the repo, and the Wednesday run separately flags new `#1`s from your favorite creators / characters and the upcoming FOC of wanted issues. The UI reads the repo list automatically.
13. **Source health check:** Every run records how many posts, pages, `#1` candidates and PRH/Lunar products it found; if a source returns 0 or falls below 30%, the UI and the notification warn you. Regression tests running on real saved pages (`tests/fixtures/`) flag parser breakage.

## Development

```bash
pip install -r requirements.txt pytest   # Python >= 3.11 (google-genai 3.x)
python -m pytest -q tests          # unit tests
GEMINI_API_KEY=... python scripts/collect.py   # without a key a heuristic fallback runs
```

Note: the Gemini model names (`GEMINI_ANALYST_MODEL`) can be set through an environment variable; for an unknown model the script automatically steps to the next fallback model. Results of issues that were already analyzed (scores, variants) are kept when the AI is unavailable. The frontend escapes all scraped data (XSS protection).

14. **Distributor-driven discovery (`scripts/distributor.py`):** From the `#1`s in the PRH and Lunar lists it also picks up those that the comicreleases.com solicitation pages do not contain (📦 badge). It filters out bundles, merchandise, limited/convention editions, old-year (`(2021)`) reissues, magazines, and `VOL`/TPB volumes. They have no synopsis, so the AI analysis has low confidence; the creators with roles (writer/artist/cover) and the cover images come from Lunar. Disable with `PANELWATCH_DISTRIBUTOR_DISCOVERY=0`.

## Subscriptions (Free / Basic / Pro)

The page stays on GitHub Pages; accounts, plan gating, Stripe billing and alerts run on Supabase (see `supabase/README.md`). Until `assets/config.js` is filled in, the page works as the classic single-user page. The weekly pipeline pulls its state from a private Supabase bucket, uploads the datasets back (`scripts/sync_state.py`) and triggers the Pro alerts. Item 12 (UI reading `data/watchlist.json`) is replaced by account-synced favorites for Pro users.
