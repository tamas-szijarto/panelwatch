// POST {action, ...}: the account operations that need server-side checks.
//   favorites.add {type,name} | favorites.remove {type,name} | favorites.import {creators,characters}   (Pro)
//   rules.save {rules}                                                                                  (Pro)
//   delete                                                                                              (any plan)
import { fail, json, serveWith } from "../_shared/http.ts";
import { fold, validateRules } from "../_shared/alerts.ts";
import { ACTIVE_STATUSES, atLeast } from "../_shared/plans.ts";
import { admin, caller, HttpError, stripeCall } from "../_shared/supa.ts";
import { currentComics, getFavorites, getRules, recordMatches } from "../_shared/store.ts";

const MAX_FAVORITES = 400;
const cleanName = (raw: unknown) => String(raw ?? "").normalize("NFC").replace(/[\p{C}]/gu, "").replace(/\s+/g, " ").trim().slice(0, 60);

Deno.serve(serveWith(async (req) => {
  if (req.method !== "POST") return fail(405, "Method not allowed");
  const db = admin();
  const who = await caller(req, db);
  if (!who) return fail(401, "Sign in required");
  const body = await req.json().catch(() => ({}));
  const action = String(body.action ?? "");

  if (action === "delete") {
    // Cancel an active subscription first, so deleting the account can never leave an orphaned charge.
    const { data: p } = await db.from("profiles").select("sub_status,stripe_subscription_id").eq("user_id", who.id).maybeSingle();
    if (p?.stripe_subscription_id && ACTIVE_STATUSES.has(p.sub_status)) {
      try {
        await stripeCall("DELETE", `/v1/subscriptions/${p.stripe_subscription_id}`);
      } catch (e) {
        if (e instanceof HttpError) return fail(e.status, "Could not cancel your subscription, so the account was not deleted.");
        throw e;
      }
    }
    const { error } = await db.auth.admin.deleteUser(who.id); // cascades to every table
    if (error) throw error;
    return json({ ok: true });
  }

  if (!atLeast(who.plan, "pro")) return fail(403, "This feature is part of the Pro plan");

  const addFavorite = async (type: unknown, raw: unknown): Promise<boolean> => {
    const name = cleanName(raw);
    if ((type !== "creators" && type !== "characters") || name.length < 2) return false;
    const { count } = await db.from("favorites").select("*", { count: "exact", head: true }).eq("user_id", who.id);
    if ((count ?? 0) >= MAX_FAVORITES) return false;
    const { error } = await db.from("favorites").upsert(
      { user_id: who.id, type, name, name_fold: fold(name) }, { onConflict: "user_id,type,name_fold", ignoreDuplicates: true });
    if (error) throw error;
    return true;
  };
  const rebaseline = async () => {
    const rules = await getRules(db, who.id);
    if (rules.some((r) => r.kind === "favorites" && r.enabled)) await recordMatches(db, who.id, await currentComics(db), true);
  };

  switch (action) {
    case "favorites.add": {
      if (!(await addFavorite(body.type, body.name))) return fail(422, "Enter a name of at least 2 characters");
      await rebaseline();
      return json(await getFavorites(db, who.id));
    }
    case "favorites.remove": {
      await db.from("favorites").delete().eq("user_id", who.id).eq("type", String(body.type)).eq("name_fold", fold(cleanName(body.name)));
      return json(await getFavorites(db, who.id));
    }
    case "favorites.import": {
      for (const type of ["creators", "characters"] as const) {
        const names = Array.isArray(body[type]) ? body[type].slice(0, 200) : [];
        for (const n of names) await addFavorite(type, n);
      }
      await rebaseline();
      return json(await getFavorites(db, who.id));
    }
    case "rules.save": {
      let rules;
      try { rules = validateRules(body.rules); } catch (e) { return fail(422, (e as Error).message); }
      const now = new Date().toISOString();
      await db.from("alert_rules").delete().eq("user_id", who.id);
      if (rules.length) {
        const { error } = await db.from("alert_rules").insert(rules.map((r) => ({ ...r, user_id: who.id, updated_at: now })));
        if (error) throw error;
      }
      await recordMatches(db, who.id, await currentComics(db), true); // existing matches are not announced
      return json({ rules: await getRules(db, who.id) });
    }
    default:
      return fail(400, "Unknown action");
  }
}));
