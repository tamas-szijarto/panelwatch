// Called by the weekly pipeline after it uploaded the new dataset (Authorization: Bearer <service role key>).
// Evaluates every Pro user's alert rules, then e-mails one digest per user. Deployed with --no-verify-jwt.
import { bearer, constantTimeEquals, fail, json, serveWith } from "../_shared/http.ts";
import { digest } from "../_shared/alerts.ts";
import { admin, env, siteUrl } from "../_shared/supa.ts";
import { currentComics, recordMatches } from "../_shared/store.ts";

const RETRY_DAYS = 14;

async function sendMail(to: string, mail: { subject: string; text: string; html: string }): Promise<boolean> {
  const key = env("RESEND_API_KEY");
  if (!key) { console.warn("RESEND_API_KEY not set: alert e-mails stay pending"); return false; }
  const res = await fetch("https://api.resend.com/emails", {
    method: "POST",
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
    body: JSON.stringify({ from: env("MAIL_FROM", "PanelWatch <alerts@example.com>"), to: [to], ...mail }),
  });
  if (!res.ok) console.error("mail failed", res.status, await res.text());
  return res.ok;
}

Deno.serve(serveWith(async (req) => {
  const service = env("SUPABASE_SERVICE_ROLE_KEY");
  if (req.method !== "POST" || !service || !constantTimeEquals(bearer(req), service)) return fail(401, "Unauthorized");
  const db = admin();
  const comics = await currentComics(db);

  const { data: pros } = await db.from("profiles").select("user_id").eq("plan", "pro");
  let users = 0, newEvents = 0;
  for (const p of pros ?? []) {
    const { count } = await db.from("alert_rules").select("*", { count: "exact", head: true }).eq("user_id", p.user_id).eq("enabled", true);
    if (!count) continue;
    users++;
    newEvents += await recordMatches(db, p.user_id, comics, false);
  }

  // One digest per user for everything not mailed yet (failed sends are retried on the next run).
  const since = new Date(Date.now() - RETRY_DAYS * 86400_000).toISOString();
  const { data: pending } = await db.from("alert_events").select("id,user_id,title,message,kind")
    .eq("want_email", true).eq("baseline", false).is("emailed_at", null).gt("created_at", since).order("created_at");
  const byUser = new Map<string, NonNullable<typeof pending>>();
  for (const e of pending ?? []) byUser.set(e.user_id, [...(byUser.get(e.user_id) ?? []), e]);
  let emails = 0;
  for (const [uid, rows] of byUser) {
    const { data: prof } = await db.from("profiles").select("plan").eq("user_id", uid).maybeSingle();
    if (prof?.plan !== "pro") continue; // downgraded: no more alerts
    const { data: u } = await db.auth.admin.getUserById(uid);
    if (!u?.user?.email) continue;
    if (await sendMail(u.user.email, digest(siteUrl(), rows))) {
      await db.from("alert_events").update({ emailed_at: new Date().toISOString() }).in("id", rows.map((r) => r.id));
      emails++;
    }
  }
  return json({ users, new_events: newEvents, emails });
}));
