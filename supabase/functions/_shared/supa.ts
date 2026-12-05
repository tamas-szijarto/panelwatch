// Supabase clients and per-request context (edge functions only; not used by the unit tests).
import { createClient, type SupabaseClient } from "npm:@supabase/supabase-js@2.47.10";
import { bearer } from "./http.ts";
import { normalizePlan, type Plan } from "./plans.ts";

export const env = (k: string, fallback = "") => Deno.env.get(k) ?? fallback;

/** Service-role client: bypasses RLS. Only ever used after the caller was authenticated by the function itself. */
export function admin(): SupabaseClient {
  return createClient(env("SUPABASE_URL"), env("SUPABASE_SERVICE_ROLE_KEY"), { auth: { persistSession: false, autoRefreshToken: false } });
}

export interface Caller { id: string; email: string; plan: Plan }

/** The signed-in user behind the Authorization header, or null (anonymous / invalid token). */
export async function caller(req: Request, db = admin()): Promise<Caller | null> {
  const token = bearer(req);
  if (!token) return null;
  const { data, error } = await db.auth.getUser(token);
  if (error || !data.user) return null;
  const { data: p } = await db.from("profiles").select("plan").eq("user_id", data.user.id).maybeSingle();
  return { id: data.user.id, email: data.user.email ?? "", plan: normalizePlan(p?.plan) };
}

export const siteUrl = () => env("SITE_URL").replace(/\/?$/, "/");

export function prices() {
  return { basic: env("STRIPE_PRICE_BASIC"), pro: env("STRIPE_PRICE_PRO") };
}

/** Stripe REST call (form encoded), so there is no SDK/API-version coupling. */
export async function stripeCall(method: string, path: string, data?: Record<string, string | number>): Promise<Record<string, any>> { // deno-lint-ignore no-explicit-any
  const key = env("STRIPE_SECRET_KEY");
  if (!key) throw new HttpError(503, "Payments are not configured.");
  const res = await fetch(`https://api.stripe.com${path}`, {
    method,
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/x-www-form-urlencoded" },
    body: data ? new URLSearchParams(Object.entries(data).map(([k, v]) => [k, String(v)])) : undefined,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    console.error("stripe error", path, res.status, body?.error?.message);
    throw new HttpError(502, "The payment provider rejected the request.");
  }
  return body;
}

export class HttpError extends Error {
  constructor(public status: number, message: string) { super(message); }
}
