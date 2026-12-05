// POST -> {url} of the Stripe customer portal (change plan, update card, cancel).
import { fail, json, serveWith } from "../_shared/http.ts";
import { admin, caller, HttpError, siteUrl, stripeCall } from "../_shared/supa.ts";

Deno.serve(serveWith(async (req) => {
  if (req.method !== "POST") return fail(405, "Method not allowed");
  const db = admin();
  const who = await caller(req, db);
  if (!who) return fail(401, "Sign in required");
  const { data: p } = await db.from("profiles").select("stripe_customer_id").eq("user_id", who.id).single();
  if (!p?.stripe_customer_id) return fail(409, "No billing account yet: pick a plan first.");
  try {
    return json({ url: (await stripeCall("POST", "/v1/billing_portal/sessions", { customer: p.stripe_customer_id, return_url: siteUrl() })).url });
  } catch (e) {
    if (e instanceof HttpError) return fail(e.status, e.message);
    throw e;
  }
}));
