// Plans, entitlements and server-side data redaction (port of server/app/plans.py).
// The browser mirrors FEATURES for the UI only; the data is stripped here, before it leaves the backend.

export type Plan = "free" | "basic" | "pro";
// deno-lint-ignore no-explicit-any
export type Json = Record<string, any>;

export const PLANS: Plan[] = ["free", "basic", "pro"];
const RANK: Record<string, number> = { free: 0, basic: 1, pro: 2 };

// Stripe subscription statuses that keep the paid plan (past_due = grace period while Stripe retries the card).
export const ACTIVE_STATUSES = new Set(["active", "trialing", "past_due"]);

export const FEATURES: Record<Plan, Record<string, boolean>> = {
  free: { details: false, filters: false, picks: false, trends: false, foc: false, favorites: false, profile: false, alerts: false },
  basic: { details: true, filters: true, picks: true, trends: true, foc: false, favorites: false, profile: false, alerts: false },
  pro: { details: true, filters: true, picks: true, trends: true, foc: true, favorites: true, profile: true, alerts: true },
};

export function normalizePlan(p: unknown): Plan {
  return typeof p === "string" && p in RANK ? (p as Plan) : "free";
}
export const atLeast = (plan: unknown, min: Plan) => RANK[normalizePlan(plan)] >= RANK[min];

function stripFoc(c: Json): Json {
  const out: Json = {};
  for (const [k, v] of Object.entries(c)) if (!k.startsWith("foc_") && k !== "foc") out[k] = v;
  if (Array.isArray(out.later_printings)) {
    out.later_printings = out.later_printings.map((p: unknown) => {
      if (!p || typeof p !== "object") return p;
      return Object.fromEntries(Object.entries(p as Json).filter(([k]) => !k.startsWith("foc")));
    });
  }
  return out;
}

function focPassed(c: Json, today: string): boolean {
  const raw = c.foc_date;
  return typeof raw === "string" && /^\d{4}-\d{2}-\d{2}/.test(raw) && raw.slice(0, 10) < today;
}

export const isoToday = (d = new Date()) => d.toISOString().slice(0, 10);

/** Copy of the releases dataset containing only what `plan` is entitled to. FOC-expired issues are dropped for every plan. */
export function redactDataset(data: Json, planIn: unknown, today = isoToday()): Json {
  const plan = normalizePlan(planIn);
  const comics: Json[] = (Array.isArray(data.comics) ? data.comics : []).filter(
    (c: unknown) => c && typeof c === "object" && !focPassed(c as Json, today),
  );
  const meta: Json = {};
  for (const k of ["schemaVersion", "updatedAt", "windowStart", "windowEnd", "note"]) if (k in data) meta[k] = data[k];
  meta.totalCount = comics.length;
  meta.plan = plan;

  if (plan === "free") {
    meta.comics = comics.map((c) => ({ id: c.id, title: c.title }));
    return meta;
  }
  const out: Json = structuredClone(Object.fromEntries(Object.entries(data).filter(([k]) => k !== "comics")));
  Object.assign(out, meta);
  let list = structuredClone(comics);
  if (plan === "basic") {
    for (const k of Object.keys(out)) if (k.startsWith("foc")) delete out[k]; // focWarnDays, focWarnings, ...
    list = list.map(stripFoc);
  }
  out.comics = list;
  if (out.picks && typeof out.picks === "object") {
    const listed = new Set(list.map((c) => c.id));
    out.picks = Object.fromEntries(Object.entries(out.picks as Json).filter(([, v]) => v && listed.has((v as Json).id)));
  }
  return out;
}

// ---- scores used by alert thresholds (same weighting as scripts/picks.py) ----
const ART_WEIGHT = 1.5;
const num = (c: Json, k: string) => {
  const n = Number(c[k] ?? 0);
  return Number.isFinite(n) ? n : 0;
};
/** Weighted average of hype, invest and art (art counts 1.5x) on the 1-10 scale; without art: hype and invest only. */
export function overall10(c: Json): number {
  const h = num(c, "hype"), i = num(c, "invest"), a = num(c, "art");
  const v = a > 0 ? (h + i + ART_WEIGHT * a) / (2 + ART_WEIGHT) : (h + i) / 2;
  return Math.round(v * 100) / 100;
}
export const metric = (c: Json, kind: string) => (kind === "overall" ? overall10(c) : num(c, kind));
