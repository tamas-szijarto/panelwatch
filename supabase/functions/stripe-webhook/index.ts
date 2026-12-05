// Stripe -> plan sync. Deployed with --no-verify-jwt: authenticity comes from the Stripe signature.
import { fail, json, serveWith } from "../_shared/http.ts";
import { admin, env, prices } from "../_shared/supa.ts";
import { type ProfileRow, subscriptionPatch, verifySignature } from "../_shared/stripe.ts";

Deno.serve(serveWith(async (req) => {
  if (req.method !== "POST") return fail(405, "Method not allowed");
  const payload = await req.text();
  if (!(await verifySignature(payload, req.headers.get("stripe-signature") ?? "", env("STRIPE_WEBHOOK_SECRET")))) return fail(400, "Bad signature");
  const event = JSON.parse(payload);
  const obj = event?.data?.object ?? {};
  const ts = Number(event.created) || Math.floor(Date.now() / 1000);
  const db = admin();

  if (event.type === "checkout.session.completed" && obj.mode === "subscription") {
    const uid = obj.client_reference_id ?? obj.metadata?.user_id;
    if (uid && obj.customer) {
      await db.from("profiles").update({ stripe_customer_id: obj.customer, stripe_subscription_id: obj.subscription ?? null }).eq("user_id", uid);
    }
    return json({ received: true, result: "linked" });
  }

  const created = event.type === "customer.subscription.created" || event.type === "customer.subscription.updated";
  const deleted = event.type === "customer.subscription.deleted";
  if (!created && !deleted) return json({ received: true, result: "ignored" });

  // The customer link may not exist yet (events can arrive before checkout.session.completed): fall back to metadata.
  let { data: profile } = await db.from("profiles").select("*").eq("stripe_customer_id", obj.customer).maybeSingle();
  if (!profile && obj.metadata?.user_id) {
    ({ data: profile } = await db.from("profiles").select("*").eq("user_id", obj.metadata.user_id).maybeSingle());
  }
  if (!profile) {
    console.warn("subscription", obj.id, "has no matching profile");
    return json({ received: true, result: "no-profile" }); // 200: retrying would not help
  }
  const patch = subscriptionPatch(profile as ProfileRow, obj, ts, deleted, prices());
  if (!patch) return json({ received: true, result: "skipped" });
  // lte keeps this atomic against a concurrent newer event: it only writes if nothing newer was applied.
  const { error } = await db.from("profiles").update(patch).eq("user_id", profile.user_id).lte("stripe_event_ts", ts);
  if (error) throw error; // 500 -> Stripe retries
  return json({ received: true, result: "applied" });
}));
