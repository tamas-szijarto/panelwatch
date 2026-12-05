// Shared HTTP helpers for the edge functions.
export const CORS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*", // bearer-token API (no cookies), so a wildcard origin is safe
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
};

export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { ...CORS, "Content-Type": "application/json", "Cache-Control": "private, no-store" } });
}
export const fail = (status: number, detail: string) => json({ detail }, status);

export function constantTimeEquals(a: string, b: string): boolean {
  const x = new TextEncoder().encode(a), y = new TextEncoder().encode(b);
  if (x.length !== y.length) return false;
  let d = 0;
  for (let i = 0; i < x.length; i++) d |= x[i] ^ y[i];
  return d === 0;
}

export const bearer = (req: Request) => {
  const h = req.headers.get("authorization") ?? "";
  return h.toLowerCase().startsWith("bearer ") ? h.slice(7).trim() : "";
};

/** Wraps a handler: CORS preflight, uncaught errors -> 500 without leaking details. */
export function serveWith(handler: (req: Request) => Promise<Response>): (req: Request) => Promise<Response> {
  return async (req) => {
    if (req.method === "OPTIONS") return new Response("ok", { headers: CORS });
    try {
      return await handler(req);
    } catch (e) {
      console.error(e);
      return fail(500, "Something went wrong");
    }
  };
}
