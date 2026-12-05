// Database/storage operations shared by several edge functions (service-role client, caller already authenticated).
import type { SupabaseClient } from "npm:@supabase/supabase-js@2.47.10";
import { type Json, redactDataset } from "./plans.ts";
import { findMatches, type Rule } from "./alerts.ts";

export const BUCKET = "datasets";

/** Current dataset (cached for a minute per function instance). */
let cache: { at: number; data: Json } | null = null;
export async function loadReleases(db: SupabaseClient): Promise<Json | null> {
  if (cache && Date.now() - cache.at < 60_000) return cache.data;
  const { data, error } = await db.storage.from(BUCKET).download("releases.json");
  if (error || !data) return null;
  const parsed = JSON.parse(await data.text());
  cache = { at: Date.now(), data: parsed };
  return parsed;
}

/** All listed issues (FOC-expired removed) with every field: the input for alert evaluation. */
export async function currentComics(db: SupabaseClient): Promise<Json[]> {
  const data = await loadReleases(db);
  return data ? (redactDataset(data, "pro").comics as Json[]) : [];
}

export async function getFavorites(db: SupabaseClient, uid: string) {
  const { data, error } = await db.from("favorites").select("type,name").eq("user_id", uid).order("name_fold");
  if (error) throw error;
  return {
    creators: (data ?? []).filter((r) => r.type === "creators").map((r) => r.name as string),
    characters: (data ?? []).filter((r) => r.type === "characters").map((r) => r.name as string),
  };
}

export async function getRules(db: SupabaseClient, uid: string): Promise<Rule[]> {
  const { data, error } = await db.from("alert_rules").select("kind,threshold,on_page,email,enabled").eq("user_id", uid).order("kind");
  if (error) throw error;
  return (data ?? []).map((r) => ({ ...r, threshold: r.threshold === null ? null : Number(r.threshold) })) as Rule[];
}

/**
 * Stores an alert event per (rule, issue) that matches and was not recorded before.
 * `baseline` records them silently (already read and mailed): used when a rule/favorite is saved, so switching
 * an alert on never floods the user with the whole catalogue. Returns the number of new events.
 */
export async function recordMatches(db: SupabaseClient, uid: string, comics: Json[], baseline: boolean): Promise<number> {
  const rules = (await getRules(db, uid)).filter((r) => r.enabled);
  if (!rules.length) return 0;
  const fav = await getFavorites(db, uid);
  const byKind = new Map(rules.map((r) => [r.kind as string, r]));
  const now = new Date().toISOString();
  const rows = findMatches(comics, rules, fav.creators, fav.characters).map((m) => ({
    user_id: uid, kind: m.kind, comic_id: m.comic_id, title: m.title, message: m.message,
    baseline, want_page: byKind.get(m.kind)!.on_page, want_email: byKind.get(m.kind)!.email,
    read_at: baseline ? now : null, emailed_at: baseline ? now : null,
  }));
  let created = 0;
  for (let i = 0; i < rows.length; i += 500) {
    const { data, error } = await db.from("alert_events")
      .upsert(rows.slice(i, i + 500), { onConflict: "user_id,kind,comic_id", ignoreDuplicates: true }).select("id");
    if (error) throw error;
    created += data?.length ?? 0;
  }
  return baseline ? 0 : created;
}
