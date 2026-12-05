# PanelWatch subscription server

FastAPI app that serves the UI (`index.html`, `assets/`) and the API. Plans (see `app/plans.py`, the single source of truth):

| Plan | Price | Includes |
|---|---|---|
| Free | 0 | titles of all upcoming #1 issues; no scores, covers, notes, search, filters or sorting |
| Basic | 1.99/month | scores with weekly change and trend, covers, creators, price, release date, key-issue and variant notes, weekly picks, search/filters/sorting, Interested/Want marks (saved in the account). No FOC dates, favorites or alerts |
| Pro | 2.99/month | everything in Basic + FOC dates/countdowns/filter/sort, favorites (synced to the account), personal profile, alerts on the page and/or by e-mail for favorites and Hype/Invest/Art/overall thresholds (1-10) |

Data not in a plan is removed on the server (`/api/releases`), not just hidden in the browser.

## Deploy
1. Host the Docker image (`docker build -f server/Dockerfile .` from the repo root) behind HTTPS, with a persistent volume at `/data`, one instance.
2. Stripe: create two recurring monthly Products/Prices (Basic 1.99, Pro 2.99; EUR default, add USD under currency options). Webhook endpoint `https://<host>/api/stripe/webhook` with events `checkout.session.completed`, `customer.subscription.created|updated|deleted`. Enable the Customer Portal with "switch plans" and "cancel". Put the keys/price ids in the env (`server/.env.example`).
3. SMTP credentials for sign-in links and alert e-mails.
4. GitHub secrets `PANELWATCH_URL`, `PANELWATCH_ADMIN_TOKEN`. Seed once: `python scripts/sync_state.py push`.
5. Then stop tracking the datasets: `git rm --cached data/releases.json data/post_cache.json data/history.json` and turn GitHub Pages off (it would serve the old public site).

## Develop
```bash
pip install -r server/requirements-dev.txt
python -m pytest -q server/tests
cd server && PW_ADMIN_TOKEN=$(openssl rand -hex 16) uvicorn app.main:create_app --factory --reload
```
Sign-in mails are printed to the console with `PW_MAIL_BACKEND=console`.
