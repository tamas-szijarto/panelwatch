# PanelWatch backend (Supabase)

GitHub Pages keeps serving the page; Supabase provides everything that needs a server, on its free tier:

| Need | Where |
|---|---|
| Sign in / sign up (e-mail link) | Supabase Auth |
| Plan, favorites, Interested/Want marks, alert rules and events | Postgres with Row Level Security (`migrations/0001_init.sql`) |
| Free/Basic/Pro data gating | edge function `releases`: reads the private bucket `datasets` and strips what the plan does not include |
| Payments | edge functions `checkout`, `portal`, `stripe-webhook` (Stripe Billing) |
| Favorites, alert rules, delete account | edge function `account` (checks the plan, records the silent baseline) |
| Alerts (page + e-mail) | edge function `alerts-run`, called by the weekly pipeline after the upload |

Plans (single source: `functions/_shared/plans.ts`; the page only mirrors it for display):

| Plan | Price | Includes |
|---|---|---|
| Free | 0 | titles of all upcoming #1 issues; no scores, covers, notes, search, filters or sorting |
| Basic | 1.99/month | scores with weekly change and trend, covers, creators, price, release date, key-issue and variant notes, weekly picks, search/filters/sorting, Interested/Want marks (saved in the account). No FOC dates, favorites or alerts |
| Pro | 2.99/month | everything in Basic + FOC dates/countdowns/filter/sort, favorites (synced to the account), profile settings, alerts on the page and/or by e-mail for favorites and Hype/Invest/Art/overall thresholds (1-10) |

## Set up (once)
1. Create a Supabase project. Note the project URL, the **anon** key (public) and the **service_role** key (secret).
2. `supabase link --project-ref <ref>` then `supabase db push` (applies the migration, creates the private `datasets` bucket).
3. Auth settings: Site URL = your GitHub Pages URL (e.g. `https://<user>.github.io/panelwatch/`), and add it to the redirect URLs. Configure a custom SMTP sender (Authentication -> SMTP): the built-in mailer only allows a few e-mails per hour.
4. Stripe: two recurring monthly Prices (Basic 1.99, Pro 2.99; EUR default, add USD under currency options). Webhook endpoint `https://<ref>.supabase.co/functions/v1/stripe-webhook` with events `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`. Enable the Customer Portal (switch plans, cancel).
5. Secrets and deploy:
   ```bash
   supabase secrets set SITE_URL=https://<user>.github.io/panelwatch/ \
     STRIPE_SECRET_KEY=sk_live_... STRIPE_WEBHOOK_SECRET=whsec_... STRIPE_PRICE_BASIC=price_... STRIPE_PRICE_PRO=price_... \
     RESEND_API_KEY=re_... MAIL_FROM="PanelWatch <alerts@your-domain>"
   supabase functions deploy releases checkout portal stripe-webhook account alerts-run
   ```
6. Put the URL and anon key into `assets/config.js` (they are safe to publish).
7. GitHub repo secrets `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` (never in the page). Seed the data once: `SUPABASE_URL=... SUPABASE_SERVICE_ROLE_KEY=... python scripts/sync_state.py push`.
8. Stop publishing the data: `git rm --cached data/releases.json data/post_cache.json data/history.json` (the old commits stay public in git history).

## Tests
```bash
deno test supabase/tests/logic.test.ts            # plans/redaction, alert matching, Stripe signature + plan mapping
pip install pgserver psycopg2-binary pytest
pytest supabase/tests/test_migration.py           # runs the migration on a throw-away Postgres: RLS, plan protection, marks
deno check supabase/functions/*/index.ts          # type-check the handlers
```
The handlers' wiring to the live Supabase APIs (Auth, PostgREST, Stripe, Resend) is not covered by automated tests.
