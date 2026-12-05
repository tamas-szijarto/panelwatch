// POST {plan: "basic" | "pro"} -> {url} of a Stripe Checkout session for the signed-in user.
import { fail, json, serveWith } from "../_shared/http.ts";
import { ACTIVE_STATUSES } from "../_shared/plans.ts";
import { admin, caller, HttpError, prices, siteUrl, stripeCall } from "../_shared/supa.ts";

Deno.serve(serveWith(async (req) => {
  if (req.method !== "POST") return fail(405, "Method not allowed");
  const db = admin();
  const who = await caller(req, db);
  if (!who) return fail(401, "Sign in required");
  const body = await req.json().catch(() => ({}));
  const price = body.plan === "basic" || body.plan === "pro" ? prices()[body.plan as "basic" | "pro"] : "";
  if (!price) return fail(400, "Unknown or unavailable plan.");

  const { data: p } = await db.from("profiles").select("plan,sub_status,stripe_customer_id,stripe_subscription_id").eq("user_id", who.id).single();
  if (p && (p.plan !== "free" || (p.stripe_subscription_id && ACTIVE_STATUSES.has(p.sub_status)))) {
    return fail(409, "You already have a subscription: change or cancel it from Manage billing.");
  }
  const site = siteUrl();
  const data: Record<string, string | number> = {
    mode: "subscription",
    "line_items[0][price]": price,
    "line_items[0][quantity]": 1,
    client_reference_id: who.id,
    "subscription_data[metadata][user_id]": who.id,
    "metadata[user_id]": who.id,
    allow_promotion_codes: "true",
    success_url: `${site}?checkout=success`,
    cancel_url: `${site}?checkout=cancel`,
  };
  if (p?.stripe_customer_id) data.customer = p.stripe_customer_id; else data.customer_email = who.email;
  try {
    return json({ url: (await stripeCall("POST", "/v1/checkout/sessions", data)).url });
  } catch (e) {
    if (e instanceof HttpError) return fail(e.status, e.message);
    throw e;
  }
}));
