// GET/POST /functions/v1/releases: the dataset, redacted to the caller's plan (anonymous = Free).
import { fail, json, serveWith } from "../_shared/http.ts";
import { redactDataset } from "../_shared/plans.ts";
import { admin, caller } from "../_shared/supa.ts";
import { loadReleases } from "../_shared/store.ts";

Deno.serve(serveWith(async (req) => {
  if (req.method !== "GET" && req.method !== "POST") return fail(405, "Method not allowed");
  const db = admin();
  const who = await caller(req, db);
  const data = await loadReleases(db);
  if (!data) return json({ comics: [], plan: who?.plan ?? "free", note: "No data has been published yet." });
  return json(redactDataset(data, who?.plan ?? "free"));
}));
