import { assert, assertEquals, assertFalse, assertThrows } from "jsr:@std/assert@1";
import { atLeast, FEATURES, overall10, redactDataset } from "../functions/_shared/plans.ts";
import { containsName, digest, findMatches, matchFavorites, validateRules } from "../functions/_shared/alerts.ts";
import { subscriptionPatch, verifySignature } from "../functions/_shared/stripe.ts";

const TODAY = "2026-12-05";
const comic = (id: string, title: string, extra: Record<string, unknown> = {}) => ({
  id, title, publisher: "Image", foc_date: "2999-01-01", foc_source: "PRH", foc_estimated: false, hype: 5, invest: 5, art: 5,
  writer: "Some Writer", artist: "An Artist", notes: "secret analyst notes", price: 4.99,
  later_printings: [{ label: "2nd", foc: "2999-01-01", source: "PRH" }], ...extra,
});
const dataset = (...comics: unknown[]) => ({
  schemaVersion: 1, updatedAt: "x", focWarnDays: 7, focWarnings: [{ id: "pw_1" }], sourceHealth: { stats: {} },
  picks: { overall: { id: "pw_1", title: "One" }, art: { id: "pw_gone", title: "Gone" } }, comics,
});

Deno.test("free sees only titles", () => {
  const out = redactDataset(dataset(comic("pw_1", "One"), comic("pw_2", "Two")), "free", TODAY);
  assertEquals(out.comics, [{ id: "pw_1", title: "One" }, { id: "pw_2", title: "Two" }]);
  assertFalse("picks" in out);
  assertFalse(JSON.stringify(out).includes("secret"));
});

Deno.test("basic: everything except FOC data", () => {
  const out = redactDataset(dataset(comic("pw_1", "One")), "basic", TODAY);
  const c = out.comics[0];
  assertEquals(c.hype, 5);
  assert(c.notes);
  assertEquals(Object.keys(c).filter((k) => k.startsWith("foc")), []);
  assertEquals(out.comics[0].later_printings[0].foc, undefined);
  assertEquals(Object.keys(out).filter((k) => k.startsWith("foc")), []);
  assertEquals(Object.keys(out.picks), ["overall"]); // pick pointing at an unlisted issue dropped
  assertFalse(JSON.stringify(out).includes("2999-01-01"));
});

Deno.test("pro: everything", () => {
  const out = redactDataset(dataset(comic("pw_1", "One")), "pro", TODAY);
  assertEquals(out.comics[0].foc_date, "2999-01-01");
  assert(out.focWarnings);
});

Deno.test("FOC-expired issues are dropped for every plan; source untouched", () => {
  const data = dataset(comic("pw_old", "Old", { foc_date: "2026-12-01" }), comic("pw_new", "New"));
  for (const p of ["free", "basic", "pro"]) assertEquals(redactDataset(data, p, TODAY).comics.map((c: { id: string }) => c.id), ["pw_new"]);
  redactDataset(data, "basic", TODAY);
  assert("foc_date" in (data.comics[1] as Record<string, unknown>));
});

Deno.test("feature matrix and plan order", () => {
  assertFalse(FEATURES.free.details);
  assert(FEATURES.basic.filters && !FEATURES.basic.favorites && !FEATURES.basic.foc);
  assert(Object.values(FEATURES.pro).every(Boolean));
  assert(atLeast("pro", "basic") && !atLeast("free", "basic") && !atLeast("bogus", "basic"));
});

Deno.test("overall score", () => {
  assertEquals(overall10({ hype: 8, invest: 6 }), 7);
  assertEquals(overall10({ hype: 10, invest: 10, art: 10 }), 10);
});

Deno.test("name matching is accent-insensitive and whole-word", () => {
  assert(containsName("Written by Zoë Quinn", "zoe quinn"));
  assertFalse(containsName("Spider-Manor", "Spider-Man"));
  assert(containsName("SPIDER-MAN #1", "spider-man"));
  const c = comic("pw_1", "SPIDER-MAN: Reign #1", { writer: "Carlos Pachéco" });
  assertEquals(matchFavorites(c, ["Carlos Pacheco"], ["Spider-Man"]), ["Carlos Pacheco", "Spider-Man"]);
});

Deno.test("rule validation", () => {
  assertThrows(() => validateRules([{ kind: "hype", threshold: 11 }]));
  assertThrows(() => validateRules([{ kind: "hype", threshold: 0 }]));
  assertThrows(() => validateRules([{ kind: "hype" }]));
  assertThrows(() => validateRules([{ kind: "nope", threshold: 5 }]));
  assertThrows(() => validateRules([{ kind: "hype", threshold: 5 }, { kind: "hype", threshold: 6 }]));
  const ok = validateRules([{ kind: "favorites", email: true }, { kind: "overall", threshold: 7.3 }]);
  assertEquals(ok[1].threshold, 7.5);
  assertEquals(ok[0], { kind: "favorites", threshold: null, on_page: true, email: true, enabled: true });
});

Deno.test("findMatches: thresholds and favorites", () => {
  const comics = [
    comic("pw_1", "Great all-round", { hype: 9, invest: 8, art: 8 }), // overall 8.3
    comic("pw_2", "Pretty", { hype: 3, invest: 3, art: 9 }),
    comic("pw_3", "Nothing"),
    comic("pw_4", "By Tom", { writer: "Tom King" }),
  ];
  const rules = validateRules([{ kind: "overall", threshold: 8 }, { kind: "art", threshold: 9 }, { kind: "favorites" }]);
  const got = findMatches(comics, rules, ["Tom King"], []).map((m) => `${m.comic_id}:${m.kind}`).sort();
  assertEquals(got, ["pw_1:overall", "pw_2:art", "pw_4:favorites"]);
  // disabled rule and zero scores never match
  assertEquals(findMatches([comic("pw_5", "Zero", { hype: 0 })], validateRules([{ kind: "hype", threshold: 1 }]), [], []), []);
  assertEquals(findMatches(comics, validateRules([{ kind: "hype", threshold: 1, enabled: false }]), [], []), []);
});

Deno.test("digest escapes html", () => {
  const d = digest("https://x.test/", [{ title: "<b>Hi</b>", message: "m", kind: "hype" }]);
  assert(d.html.includes("&lt;b&gt;Hi") && !d.html.includes("<b>Hi"));
  assertEquals(d.subject, "PanelWatch alert: 1 new match");
});

async function sign(payload: string, secret: string, ts: number) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${ts}.${payload}`));
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

Deno.test("stripe signature verification", async () => {
  const payload = '{"a":1}', sig = await sign(payload, "s", 100);
  assert(await verifySignature(payload, `t=100,v1=${sig}`, "s", 300, 100));
  assertFalse(await verifySignature(payload, `t=100,v1=${sig}`, "other", 300, 100));
  assertFalse(await verifySignature(payload + " ", `t=100,v1=${sig}`, "s", 300, 100));
  assertFalse(await verifySignature(payload, `t=100,v1=${sig}`, "s", 300, 401)); // replay window
  assertFalse(await verifySignature(payload, "", "s", 300, 100));
  assertFalse(await verifySignature(payload, `t=100,v1=${sig}`, "", 300, 100));
});

const PRICES = { basic: "price_basic", pro: "price_pro" };
const profile = (over = {}) => ({ user_id: "u1", plan: "free" as const, sub_status: "", stripe_customer_id: null, stripe_subscription_id: null, stripe_event_ts: 0, ...over });
const sub = (price: string, status = "active", id = "sub_1") => ({ id, customer: "cus_1", status, items: { data: [{ price: { id: price } }] }, current_period_end: 2e9, cancel_at_period_end: false });

Deno.test("subscription lifecycle -> plan", () => {
  let p = profile();
  const apply = (s: unknown, ts: number, deleted = false) => {
    const patch = subscriptionPatch(p, s as Record<string, unknown>, ts, deleted, PRICES);
    if (patch) p = { ...p, ...patch };
    return patch;
  };
  apply(sub("price_basic"), 1000);
  assertEquals(p.plan, "basic");
  apply(sub("price_pro"), 2000);
  assertEquals(p.plan, "pro");
  apply(sub("price_pro", "past_due"), 3000);
  assertEquals(p.plan, "pro"); // grace while Stripe retries the card
  apply(sub("price_pro", "unpaid"), 4000);
  assertEquals(p.plan, "free");
  apply(sub("price_basic"), 5000);
  assertEquals(p.plan, "basic");
  apply(sub("price_basic", "canceled"), 6000, true);
  assertEquals(p.plan, "free");
  assertEquals(p.sub_status, "canceled");
});

Deno.test("late, second and unknown-price subscriptions do not change the plan", () => {
  const pro = profile({ plan: "pro", sub_status: "active", stripe_subscription_id: "sub_1", stripe_event_ts: 2000 });
  assertEquals(subscriptionPatch(pro, sub("price_basic"), 1000, false, PRICES), null); // older event
  assertEquals(subscriptionPatch(pro, sub("price_basic", "active", "sub_2"), 3000, false, PRICES), null); // second subscription
  assertEquals(subscriptionPatch(pro, sub("price_basic", "canceled", "sub_9"), 3000, true, PRICES), null); // old one ended
  assertEquals(subscriptionPatch(profile(), sub("price_mystery"), 1000, false, PRICES), null); // never grants from unknown price
  assertEquals(subscriptionPatch(pro, sub("price_mystery"), 3000, false, PRICES)?.plan, "pro"); // keeps what exists
});
