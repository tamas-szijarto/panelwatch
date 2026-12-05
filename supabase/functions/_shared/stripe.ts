// Stripe helpers: webhook signature check and the subscription -> profile mapping (pure, unit-tested).
import { ACTIVE_STATUSES, type Json, type Plan } from "./plans.ts";

const enc = new TextEncoder();
const toHex = (buf: ArrayBuffer) => [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");

async function hmacHex(secret: string, msg: string): Promise<string> {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return toHex(await crypto.subtle.sign("HMAC", key, enc.encode(msg)));
}
function safeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

/** Stripe-Signature: t=<ts>,v1=<hmac_sha256(secret, `${ts}.${payload}`)>[,v1=...] */
export async function verifySignature(payload: string, header: string, secret: string, tolerance = 300, at = Math.floor(Date.now() / 1000)): Promise<boolean> {
  if (!secret || !header) return false;
  const t: string[] = [], v1: string[] = [];
  for (const part of header.split(",")) {
    const [k, ...rest] = part.trim().split("=");
    const v = rest.join("=");
    if (k === "t") t.push(v); else if (k === "v1") v1.push(v);
  }
  const ts = Number(t[0]);
  if (!Number.isInteger(ts) || Math.abs(at - ts) > tolerance) return false;
  const expected = await hmacHex(secret, `${ts}.${payload}`);
  return v1.some((sig) => safeEqual(expected, sig));
}

export interface PriceMap { basic: string; pro: string }
export const planForPrice = (prices: PriceMap, id?: string | null): Plan | null =>
  id && id === prices.pro ? "pro" : id && id === prices.basic ? "basic" : null;

export interface ProfileRow {
  user_id: string; plan: Plan; sub_status: string; stripe_customer_id: string | null;
  stripe_subscription_id: string | null; stripe_event_ts: number;
}

/**
 * Profile columns to write for a subscription event, or null when the event must not change anything
 * (older than the applied state, a second/stale subscription, unknown price).
 */
export function subscriptionPatch(profile: ProfileRow, sub: Json, eventTs: number, deleted: boolean, prices: PriceMap): Json | null {
  if (eventTs < profile.stripe_event_ts) return null; // late, out-of-order event
  const tracked = profile.stripe_subscription_id;
  const trackedActive = ACTIVE_STATUSES.has(profile.sub_status);
  if (deleted) {
    if (tracked && sub.id !== tracked) return null; // an old, replaced subscription ended
  } else if (tracked && sub.id !== tracked && trackedActive) {
    return null; // never adopt a second subscription while one is active
  }
  const status = deleted ? "canceled" : String(sub.status ?? "");
  const item = sub.items?.data?.[0];
  let plan = planForPrice(prices, item?.price?.id);
  if (!plan && ACTIVE_STATUSES.has(status)) {
    // Unknown price: never grant a plan from it; keep what the user already has.
    plan = profile.plan !== "free" ? profile.plan : null;
    if (!plan) return null;
  }
  const effective: Plan = plan && ACTIVE_STATUSES.has(status) ? plan : "free";
  return {
    plan: effective,
    sub_status: status,
    stripe_customer_id: sub.customer ?? profile.stripe_customer_id,
    stripe_subscription_id: sub.id,
    current_period_end: sub.current_period_end ?? item?.current_period_end ?? null,
    cancel_at_period_end: !!sub.cancel_at_period_end,
    stripe_event_ts: eventTs,
  };
}
