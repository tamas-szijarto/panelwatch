// Favorite matching, alert rules and digests (port of server/app/alerts.py). Pure functions: no I/O.
import { type Json, metric } from "./plans.ts";

export const THRESHOLD_KINDS = ["hype", "invest", "art", "overall"] as const;
export const RULE_KINDS = ["favorites", ...THRESHOLD_KINDS] as const;
export type RuleKind = typeof RULE_KINDS[number];
export const KIND_LABEL: Record<string, string> = { favorites: "Favorite", hype: "Hype", invest: "Invest", art: "Art", overall: "Overall score" };

export interface Rule { kind: RuleKind; threshold: number | null; on_page: boolean; email: boolean; enabled: boolean }

export function fold(text: unknown): string {
  return String(text ?? "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim();
}
const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** Whole-word, accent-insensitive match (same behavior as the page). */
export function containsName(hay: string, name: string): boolean {
  const n = fold(name);
  if (!n) return false;
  return new RegExp(`(^|[^a-z0-9])${escapeRe(n)}([^a-z0-9]|$)`).test(fold(hay));
}

export function matchFavorites(c: Json, creators: string[], characters: string[]): string[] {
  const credits = [c.writer, c.artist, c.creators, c.covers, ...(Array.isArray(c.suggested_variants) ? c.suggested_variants : [])]
    .map((x) => String(x ?? "")).join(" | ");
  const story = ["title", "first_appearance", "notes", "comp_title"].map((k) => String(c[k] ?? "")).join(" | ");
  return [...creators.filter((n) => containsName(credits, n)), ...characters.filter((n) => containsName(story, n))];
}

/** Returns the cleaned rules or throws Error(user-facing message). */
export function validateRules(raw: unknown): Rule[] {
  if (!Array.isArray(raw) || raw.length > RULE_KINDS.length) throw new Error("rules must be a list");
  const seen = new Set<string>();
  return raw.map((r: Json) => {
    if (!r || typeof r !== "object" || !(RULE_KINDS as readonly string[]).includes(r.kind)) throw new Error("unknown alert kind");
    if (seen.has(r.kind)) throw new Error(`duplicate rule: ${r.kind}`);
    seen.add(r.kind);
    let threshold: number | null = null;
    if (r.kind !== "favorites") {
      threshold = Number(r.threshold);
      if (r.threshold === null || r.threshold === undefined || r.threshold === "" || !Number.isFinite(threshold)) {
        throw new Error(`${KIND_LABEL[r.kind]} threshold must be a number from 1 to 10`);
      }
      if (threshold < 1 || threshold > 10) throw new Error(`${KIND_LABEL[r.kind]} threshold must be between 1 and 10`);
      threshold = Math.round(threshold * 2) / 2; // half-point steps
    }
    return { kind: r.kind, threshold, on_page: r.on_page !== false, email: r.email === true, enabled: r.enabled !== false };
  });
}

export interface Match { kind: string; comic_id: string; title: string; message: string }

/** Every (rule, issue) match of one user. The caller stores only the ones not recorded before. */
export function findMatches(comics: Json[], rules: Rule[], creators: string[], characters: string[]): Match[] {
  const out: Match[] = [];
  for (const c of comics) {
    if (!c?.id) continue;
    for (const rule of rules) {
      if (!rule.enabled) continue;
      if (rule.kind === "favorites") {
        const matched = matchFavorites(c, creators, characters);
        if (matched.length) out.push({ kind: "favorites", comic_id: c.id, title: String(c.title ?? "").slice(0, 200), message: "Features your favorite " + matched.join(", ") });
      } else {
        const v = metric(c, rule.kind);
        if (v > 0 && v >= (rule.threshold ?? 11)) {
          out.push({ kind: rule.kind, comic_id: c.id, title: String(c.title ?? "").slice(0, 200), message: `${KIND_LABEL[rule.kind]} ${v}/10 (your threshold: ${rule.threshold})` });
        }
      }
    }
  }
  return out;
}

const esc = (s: string) => s.replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]!));

export function digest(siteUrl: string, rows: Array<{ title: string; message: string; kind: string }>) {
  const n = rows.length, noun = n === 1 ? "issue" : "issues";
  const text = `PanelWatch found ${n} new ${noun} matching your alerts:\n\n` +
    rows.map((r) => `- ${r.title}: ${r.message} [${KIND_LABEL[r.kind] ?? r.kind}]`).join("\n") +
    `\n\nOpen PanelWatch: ${siteUrl}\nChange or turn off alerts: ${siteUrl}#profile\n`;
  const html = `<p>PanelWatch found ${n} new ${noun} matching your alerts:</p><ul>` +
    rows.map((r) => `<li><strong>${esc(r.title)}</strong> &ndash; ${esc(r.message)}</li>`).join("") +
    `</ul><p><a href="${esc(siteUrl)}">Open PanelWatch</a> &middot; <a href="${esc(siteUrl)}#profile">Change or turn off alerts</a></p>`;
  return { subject: `PanelWatch alert: ${n} new ${n === 1 ? "match" : "matches"}`, text, html };
}
