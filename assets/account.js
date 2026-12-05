/* PanelWatch accounts, plans, Pro profile and alerts (browser side).
 *
 * The server is the only authority: it strips the data a plan does not include before sending it.
 * `PW.features` (from /api/me) only decides what the UI shows. All text is inserted with textContent / el(),
 * never as HTML, so names and titles from the API cannot inject markup.
 */
(function () {
  "use strict";

  const NONE = { details: false, filters: false, picks: false, trends: false, foc: false, favorites: false, profile: false, alerts: false };
  const LEGACY = { details: true, filters: true, picks: true, trends: true, foc: true, favorites: true, profile: false, alerts: false };
  const PW = (window.PW = { me: { authenticated: false, plan: "free", features: NONE, prices: { basic: 1.99, pro: 2.99 } }, features: NONE });
  PW.can = f => !!PW.features[f];

  // ---- tiny helpers ---------------------------------------------------------------------------------------
  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === false || v == null) continue;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) n.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    return n;
  }
  const $ = id => document.getElementById(id);
  const toast = msg => (window.showToast ? window.showToast(msg) : undefined);
  const money = n => Number(n).toFixed(2);

  // ---- backend: Supabase (auth, row-level-secured tables, edge functions) ---------------------------------
  // PW.api keeps the same route names the UI always used; each route is answered by Supabase.
  const CFG = window.PANELWATCH || {};
  const FEATURES = {
    free: NONE,
    basic: { details: true, filters: true, picks: true, trends: true, foc: false, favorites: false, profile: false, alerts: false },
    pro: { details: true, filters: true, picks: true, trends: true, foc: true, favorites: true, profile: true, alerts: true },
  };
  let sb = null;
  function client() {
    if (!sb) {
      if (!CFG.supabaseUrl || !CFG.supabaseAnonKey || !window.supabase) throw new Error("not configured");
      sb = window.supabase.createClient(CFG.supabaseUrl, CFG.supabaseAnonKey, { auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true } });
    }
    return sb;
  }
  const fail = (message, status) => Object.assign(new Error(message || "Request failed"), { status });

  async function fn(name, body) {
    const { data, error } = await client().functions.invoke(name, { body });
    if (error) {
      let detail = error.message;
      try { detail = (await error.context.json()).detail || detail; } catch { /* not an HTTP error body */ }
      throw fail(detail, error.context && error.context.status);
    }
    return data;
  }
  const ok = ({ data, error }) => { if (error) throw fail(error.message, 400); return data; };

  async function currentUser() {
    const { data } = await client().auth.getSession();
    return data.session ? data.session.user : null;
  }

  const ROUTES = {
    "GET /api/me": async () => {
      const user = await currentUser();
      const prices = { basic: 1.99, pro: 2.99 };
      if (!user) return { authenticated: false, plan: "free", features: NONE, prices, checkout_enabled: true };
      const p = ok(await client().from("profiles").select("*").eq("user_id", user.id).maybeSingle()) || {};
      const plan = p.plan || "free";
      return {
        authenticated: true, email: user.email, display_name: p.display_name || "", plan, features: FEATURES[plan], prices, checkout_enabled: true,
        subscription: { status: p.sub_status || "", cancel_at_period_end: !!p.cancel_at_period_end, current_period_end: p.current_period_end, can_manage: !!p.stripe_customer_id },
      };
    },
    "GET /api/releases": () => fn("releases"),
    "POST /api/auth/request": async body => {
      const email = String(body.email || "").trim();
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) throw fail("Enter a valid e-mail address", 422);
      ok(await client().auth.signInWithOtp({ email, options: { emailRedirectTo: location.origin + location.pathname, shouldCreateUser: true } }));
      return { message: "Check your inbox: a sign-in link is on its way. New addresses get an account automatically." };
    },
    "POST /api/auth/logout": async () => { await client().auth.signOut(); return { ok: true }; },
    "POST /api/billing/checkout": body => fn("checkout", body),
    "POST /api/billing/portal": () => fn("portal", {}),
    "DELETE /api/me": async () => { await fn("account", { action: "delete" }); await client().auth.signOut({ scope: "local" }).catch(() => {}); return { ok: true }; },
    "GET /api/profile": async () => {
      const user = await currentUser();
      if (!user) throw fail("Sign in required", 401);
      const [p, favs, rules] = await Promise.all([
        client().from("profiles").select("display_name").eq("user_id", user.id).maybeSingle(),
        client().from("favorites").select("type,name").order("name_fold"),
        client().from("alert_rules").select("kind,threshold,on_page,email,enabled").order("kind"),
      ]);
      return {
        email: user.email, display_name: (ok(p) || {}).display_name || "",
        favorites: groupFavs(ok(favs)),
        rules: ok(rules).map(r => ({ ...r, threshold: r.threshold === null ? null : Number(r.threshold) })),
      };
    },
    "PUT /api/profile": async body => {
      const user = await currentUser();
      ok(await client().from("profiles").update({ display_name: String(body.display_name || "").trim().slice(0, 60) }).eq("user_id", user.id));
      return { ok: true };
    },
    "POST /api/favorites": body => fn("account", { action: "favorites.add", ...body }),
    "POST /api/favorites/delete": body => fn("account", { action: "favorites.remove", ...body }),
    "POST /api/favorites/import": body => fn("account", { action: "favorites.import", ...body }),
    "PUT /api/alerts/rules": body => fn("account", { action: "rules.save", rules: body.rules }),
    "GET /api/alerts": async () => {
      const rows = ok(await client().from("alert_events").select("id,kind,comic_id,title,message,created_at,read_at")
        .eq("baseline", false).eq("want_page", true).order("created_at", { ascending: false }).limit(50));
      const { count } = await client().from("alert_events").select("id", { count: "exact", head: true }).eq("baseline", false).eq("want_page", true).is("read_at", null);
      return { unread: count || 0, events: rows.map(r => ({ id: r.id, kind: r.kind, comic_id: r.comic_id, title: r.title, message: r.message, created_at: r.created_at, read: !!r.read_at })) };
    },
    "POST /api/alerts/read": async body => {
      let q = client().from("alert_events").update({ read_at: new Date().toISOString() }).is("read_at", null);
      if (Array.isArray(body.ids)) q = q.in("id", body.ids.slice(0, 200));
      ok(await q);
      return ROUTES["GET /api/alerts"]();
    },
    "GET /api/marks": async () => {
      const rows = ok(await client().from("marks").select("comic_id,data"));
      return { marks: Object.fromEntries(rows.map(r => [r.comic_id, r.data])) };
    },
    "PUT /api/marks": async body => ({ marks: ok(await client().rpc("replace_marks", { p: body.marks })) }),
  };
  function groupFavs(rows) {
    return { creators: rows.filter(r => r.type === "creators").map(r => r.name), characters: rows.filter(r => r.type === "characters").map(r => r.name) };
  }

  PW.api = async function api(path, opts = {}) {
    const route = ROUTES[(opts.method || "GET") + " " + path];
    if (!route) throw fail("Unknown request " + path);
    return route(opts.body || {});
  };
  // The dataset: from the backend (plan-redacted), or the classic public file when no backend is configured.
  PW.releases = async function () {
    if (PW.legacy) {
      const res = await fetch("data/releases.json?ts=" + Date.now());
      if (!res.ok) throw new Error("HTTP " + res.status);
      return res.json();
    }
    return PW.api("/api/releases");
  };

  // ---- dialog ---------------------------------------------------------------------------------------------
  let openDialog = null;
  function closeDialog() {
    if (!openDialog) return;
    openDialog.overlay.remove();
    const opener = openDialog.opener;
    openDialog = null;
    if (opener && opener.focus) opener.focus();
  }
  function showDialog(title, body, wide) {
    closeDialog();
    const opener = document.activeElement;
    const titleId = "pw-dlg-title";
    const box = el("div", { class: "pw-surface rounded-2xl w-full overflow-y-auto shadow-2xl p-5 space-y-4", style: `max-width:${wide ? "56rem" : "28rem"};max-height:90vh`, role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
      el("div", { class: "flex items-center justify-between gap-2" },
        el("h2", { id: titleId, class: "text-base font-bold text-white", text: title }),
        el("button", { type: "button", class: "btn", style: "min-width:44px", "aria-label": "Close", onclick: closeDialog, text: "✕" })),
      body);
    const overlay = el("div", { class: "fixed inset-0 z-[70] flex items-center justify-center p-4", style: "background:rgba(0,0,0,.65)" }, box);
    overlay.addEventListener("mousedown", e => { if (e.target === overlay) closeDialog(); });
    document.body.append(overlay);
    openDialog = { overlay, opener };
    const first = box.querySelector("input:not([type=checkbox]), .btn-primary") || box.querySelector("button");
    if (first) first.focus();
  }
  document.addEventListener("keydown", e => { if (e.key === "Escape" && openDialog) { e.stopPropagation(); closeDialog(); } }, true);
  // Jumping to an issue from an alert closes the dialog (the page-level handler does the filtering).
  document.addEventListener("click", e => { if (openDialog && e.target.closest("[data-open-id]")) closeDialog(); });

  const primary = (text, onclick, extra) => el("button", { type: "button", class: "btn btn-primary px-4 font-bold", style: "background:var(--primary);color:#0B1020;border-color:var(--primary)", onclick, text, ...(extra || {}) });
  const secondary = (text, onclick) => el("button", { type: "button", class: "btn px-3", onclick, text });

  // ---- plans ----------------------------------------------------------------------------------------------
  const PLAN_NAME = { free: "Free", basic: "Basic", pro: "Pro" };
  const PLAN_TEXT = {
    free: [
      "Titles of all upcoming #1 issues",
      "No scores, covers, notes or variant tips",
      "No search, filters or sorting",
    ],
    basic: [
      "Hype, Invest and Art scores, weekly change and trend",
      "Covers, creators, price, release date, key-issue and variant notes, weekly picks",
      "Search, filters (publisher, type, month, AI), sorting, compact list",
      "Interested / Want marks and pull list, saved in your account",
      "Not included: FOC deadlines, favorites, alerts",
    ],
    pro: [
      "Everything in Basic",
      "FOC (final order cutoff) dates, countdowns, FOC filter and sorting",
      "Favorite creators and characters: highlighted issues, filter, synced to your account",
      "Profile settings: display name, favorites, alerts",
      "Alerts on the page and/or by e-mail when a new issue features a favorite, or its Hype, Invest, Art or overall score reaches your threshold (1-10)",
    ],
  };

  function planCard(plan) {
    const me = PW.me, current = me.plan === plan;
    const price = plan === "free" ? "Free" : money(me.prices[plan]) + " / month";
    let action = null;
    if (plan !== "free" && !current) {
      if (!me.authenticated) action = primary("Sign in to subscribe", () => PW.showAccount("Sign in first, then pick a plan."));
      else if (me.plan === "free") action = primary("Subscribe to " + PLAN_NAME[plan], () => checkout(plan));
      else action = secondary("Change plan", portal);
      if (!me.checkout_enabled) action = el("span", { class: "text-xs muted", text: "Payments are not available yet." });
    }
    return el("div", { class: "rounded-xl p-4 space-y-2 flex flex-col", style: `border:1px solid ${current ? "var(--sel-border)" : "var(--border-strong)"};background:var(--bg)` },
      el("div", { class: "flex items-baseline justify-between gap-2" },
        el("h3", { class: "font-bold text-white", text: PLAN_NAME[plan] }),
        current ? el("span", { class: "chip chip-calm", text: "Your plan" }) : null),
      el("div", { class: "text-lg font-extrabold accent", text: price }),
      el("ul", { class: "text-xs space-y-1 flex-1", style: "list-style:'✓ ';padding-left:1.1em" }, PLAN_TEXT[plan].map(t => el("li", { text: t }))),
      action);
  }

  async function checkout(plan) {
    try { location.href = (await PW.api("/api/billing/checkout", { method: "POST", body: { plan } })).url; }
    catch (e) { toast(e.message); }
  }
  async function portal() {
    try { location.href = (await PW.api("/api/billing/portal", { method: "POST" })).url; }
    catch (e) { toast(e.message); }
  }

  function fmtDate(sec) { return sec ? new Date(sec * 1000).toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" }) : ""; }

  PW.showAccount = function showAccount(hint) {
    const me = PW.me;
    const body = el("div", { class: "space-y-4" });
    if (hint) body.append(el("p", { class: "text-sm", style: "color:var(--soon-text)", text: hint }));

    if (!me.authenticated) {
      const msg = el("p", { class: "text-xs muted", role: "status", "aria-live": "polite" });
      const input = el("input", { type: "email", required: true, autocomplete: "email", placeholder: "you@example.com", "aria-label": "E-mail address", class: "ctl flex-1 min-w-[12rem]", maxlength: "254" });
      const form = el("form", { class: "space-y-2" },
        el("label", { class: "text-sm font-semibold text-white", for: "pw-email", text: "Sign in or sign up" }),
        el("p", { class: "text-xs muted", text: "New here? Just enter your e-mail: your account is created with the first sign-in. No password, we e-mail you a one-time link." }),
        el("div", { class: "flex flex-wrap gap-2" }, input, el("button", { type: "submit", class: "btn px-4 font-bold", style: "background:var(--primary);color:#0B1020;border-color:var(--primary)", text: "Send link" })),
        msg);
      input.id = "pw-email";
      form.addEventListener("submit", async e => {
        e.preventDefault();
        msg.textContent = "Sending…";
        try { msg.textContent = (await PW.api("/api/auth/request", { method: "POST", body: { email: input.value } })).message; }
        catch (err) { msg.textContent = err.message; }
      });
      body.append(form);
    } else {
      const sub = me.subscription || {};
      const lines = [el("div", { class: "text-sm" }, "Signed in as ", el("strong", { class: "text-white", text: me.email }), " · ", el("span", { class: "chip chip-calm", text: PLAN_NAME[me.plan] + " plan" }))];
      if (me.plan !== "free" && sub.current_period_end) {
        lines.push(el("div", { class: "text-xs muted", text: sub.cancel_at_period_end ? `Ends on ${fmtDate(sub.current_period_end)} (cancelled).` : `Renews on ${fmtDate(sub.current_period_end)}.` }));
      }
      if (sub.status === "past_due") lines.push(el("div", { class: "text-xs", style: "color:var(--urgent-text)", text: "Your last payment failed. Update your card under Manage billing to keep your plan." }));
      const actions = el("div", { class: "flex flex-wrap gap-2" });
      if (sub.can_manage) actions.append(secondary("Manage billing / cancel", portal));
      actions.append(secondary("Sign out", async () => { try { await PW.api("/api/auth/logout", { method: "POST" }); } finally { location.reload(); } }));
      body.append(el("div", { class: "space-y-2" }, lines, actions));
    }

    if (me.authenticated) {
      const host = el("section", { class: "space-y-4 rounded-xl p-4", style: "border:1px solid var(--border-strong)" });
      body.append(host);
      buildProfileSettings(host);
    }
    const plans = el("div", { class: "grid grid-cols-1 sm:grid-cols-3 gap-3" }, ["free", "basic", "pro"].map(planCard));
    body.append(plans, el("p", { class: "text-xs muted", text: "Monthly, cancel any time. Billed in EUR or USD; the currency is shown at checkout. Payments are handled by Stripe." }));

    if (me.authenticated) {
      body.append(el("details", { class: "text-xs muted" }, el("summary", { class: "cursor-pointer", text: "Delete my account" }),
        el("p", { class: "my-2", text: "This permanently deletes your account, favorites and alerts, and cancels an active subscription immediately." }),
        el("button", {
          type: "button", class: "btn px-3", style: "color:var(--urgent-text)", text: "Delete account permanently",
          onclick: async () => {
            if (!confirm("Delete your account permanently? An active subscription is cancelled immediately.")) return;
            try { await PW.api("/api/me", { method: "DELETE" }); location.reload(); } catch (e) { toast(e.message); }
          },
        })));
    }
    showDialog(me.authenticated ? "Your profile" : "Sign in / Sign up", body, true);
  };

  // ---- Pro: profile and alerts (rendered inside the favorites drawer) ---------------------------------------
  const RULES = [
    { kind: "favorites", label: "Saved favorites appear in a new issue", threshold: false },
    { kind: "hype", label: "Hype score reaches", threshold: true },
    { kind: "invest", label: "Invest score reaches", threshold: true },
    { kind: "art", label: "Art score reaches", threshold: true },
    { kind: "overall", label: "Overall score reaches", threshold: true },
  ];

  // Settings of the signed-in user. Pro: name, favorites, alerts. Others see them locked, with the way to upgrade.
  async function buildProfileSettings(host) {
    host.replaceChildren(el("h3", { class: "text-sm font-bold text-white", text: "Profile settings" }));
    if (!PW.can("profile")) {
      host.append(
        el("p", { class: "text-sm muted", text: "Favorite creators and characters, alerts and your display name are Pro settings. Your Interested / Want marks are saved with your account on the Basic and Pro plans." }),
        el("p", { class: "text-sm", style: "color:var(--soon-text)", text: PW.me.plan === "free" ? "Choose Basic or Pro below." : "Upgrade to Pro below to unlock them." }));
      return;
    }
    let profile;
    try { profile = await PW.api("/api/profile"); } catch (e) { host.append(el("p", { class: "text-xs muted", text: e.message })); return; }
    const byKind = Object.fromEntries(profile.rules.map(r => [r.kind, r]));

    // -- display name
    const name = el("input", { type: "text", class: "ctl flex-1 min-w-[10rem]", maxlength: "60", value: profile.display_name || "", "aria-label": "Display name", placeholder: "Display name" });
    host.append(
      el("div", { class: "text-xs muted" }, "E-mail: ", el("span", { class: "text-white", text: profile.email })),
      el("div", { class: "flex flex-wrap gap-2" }, name, secondary("Save name", async () => {
        try { await PW.api("/api/profile", { method: "PUT", body: { display_name: name.value } }); toast("Profile saved."); } catch (e) { toast(e.message); }
      })));

    // -- favorites
    const chips = el("div", { class: "flex flex-wrap gap-2" });
    const paint = fav => {
      chips.replaceChildren(...["creators", "characters"].flatMap(type => fav[type].map(n =>
        el("span", { class: "inline-flex items-center gap-1 text-xs pl-3 pr-1 min-h-[36px] rounded-full bg-pink-500/10 text-pink-200 border border-pink-500/30" },
          (type === "creators" ? "Creator: " : "Character: ") + n,
          el("button", { type: "button", class: "btn", style: "min-height:32px;min-width:32px;padding:0", "aria-label": "Remove " + n, text: "✕",
            onclick: async () => { try { const f = await PW.api("/api/favorites/delete", { method: "POST", body: { type, name: n } }); paint(f); changed(f); } catch (e) { toast(e.message); } } })))));
      if (!chips.children.length) chips.append(el("span", { class: "text-xs muted", text: "No favorites yet." }));
    };
    const changed = f => { if (window.pwFavoritesChanged) window.pwFavoritesChanged(f); };
    paint(profile.favorites);
    const type = el("select", { class: "ctl", "aria-label": "Type" }, el("option", { value: "creators", text: "Creator" }), el("option", { value: "characters", text: "Character" }));
    const fname = el("input", { type: "text", class: "ctl flex-1 min-w-[10rem]", maxlength: "60", placeholder: "e.g. Jonathan Hickman or Spider-Man", "aria-label": "Favorite name" });
    const addForm = el("form", { class: "flex flex-wrap gap-2" }, type, fname, el("button", { type: "submit", class: "btn px-3", text: "+ Add" }));
    addForm.addEventListener("submit", async e => {
      e.preventDefault();
      try { const f = await PW.api("/api/favorites", { method: "POST", body: { type: type.value, name: fname.value } }); fname.value = ""; paint(f); changed(f); } catch (err) { toast(err.message); }
    });
    host.append(el("h4", { class: "text-xs font-bold uppercase tracking-wider ind", text: "Favorites" }), addForm, chips);

    // -- alerts
    const rows = RULES.map(def => {
      const r = byKind[def.kind] || {};
      const on = el("input", { type: "checkbox", checked: !!r.enabled, "aria-label": def.label });
      const th = def.threshold ? el("input", { type: "number", min: "1", max: "10", step: "0.5", value: r.threshold ?? 8, class: "ctl", style: "width:5rem", "aria-label": def.label + " (1 to 10)" }) : null;
      const page = el("input", { type: "checkbox", checked: r.on_page !== false, "aria-label": "Show on the page" });
      const mail = el("input", { type: "checkbox", checked: !!r.email, "aria-label": "Send by e-mail" });
      return {
        def, on, th, page, mail,
        node: el("div", { class: "rounded-lg p-3 space-y-2", style: "border:1px solid var(--border-strong)" },
          el("label", { class: "flex items-center gap-2 text-sm font-semibold text-white" }, on, def.label, th),
          el("div", { class: "flex flex-wrap gap-4 text-xs muted pl-6" },
            el("label", { class: "inline-flex items-center gap-1.5" }, page, "On the page"),
            el("label", { class: "inline-flex items-center gap-1.5" }, mail, "By e-mail"))),
      };
    });
    host.append(
      el("h4", { class: "text-xs font-bold uppercase tracking-wider ind", text: "Alerts" }),
      el("p", { class: "text-xs muted", text: "You are alerted about issues that match after you save. Issues that already match now are not announced." }),
      ...rows.map(r => r.node),
      primary("Save alerts", async () => {
        const rules = rows.filter(r => r.on.checked).map(r => ({ kind: r.def.kind, threshold: r.th ? Number(r.th.value) : null, on_page: r.page.checked, email: r.mail.checked, enabled: true }));
        if (rules.some(r => !r.on_page && !r.email)) { toast("Choose the page, e-mail or both for every active alert."); return; }
        try { await PW.api("/api/alerts/rules", { method: "PUT", body: { rules } }); toast("Alerts saved."); } catch (e) { toast(e.message); }
      }));
  }

  // Keeps the server copy of the favorites in step with the browser (Pro).
  PW.saveFavorite = async function (type, name, added) {
    if (!PW.me.authenticated) return;
    try { await PW.api(added ? "/api/favorites" : "/api/favorites/delete", { method: "POST", body: { type, name } }); }
    catch (e) { toast("Could not save the favorite: " + e.message); }
  };
  // First sign-in on this browser merges the old local favorites into the account; afterwards the server list wins.
  PW.loadFavorites = async function (local) {
    if (!PW.me.authenticated) return local;
    const key = "panelwatch_fav_imported_" + PW.me.email;
    try {
      if (!localStorage.getItem(key)) {
        const merged = await PW.api("/api/favorites/import", { method: "POST", body: { creators: local.creators, characters: local.characters } });
        localStorage.setItem(key, "1");
        localStorage.removeItem("panelwatch_favorites_v1");  // the account is the store now
        return merged;
      }
      return (await PW.api("/api/profile")).favorites;
    } catch { return local; }
  };

  // Interested / Want marks live in the account (Basic and up). First sign-in merges what this browser already had.
  PW.loadMarks = async function (local) {
    if (!PW.me.authenticated) return local;
    const key = "panelwatch_marks_imported_" + PW.me.email;
    try {
      if (!localStorage.getItem(key)) {
        const server = (await PW.api("/api/marks")).marks;
        const merged = { ...local, ...server };
        const saved = (await PW.api("/api/marks", { method: "PUT", body: { marks: merged } })).marks;
        localStorage.setItem(key, "1");
        localStorage.removeItem("panelwatch_user_overrides_v1");  // the account is the store now
        return saved;
      }
      return (await PW.api("/api/marks")).marks;
    } catch { return local; }
  };
  let marksTimer = null;
  PW.saveMarks = function (marks) {
    if (!PW.me.authenticated || !PW.can("details")) return;
    clearTimeout(marksTimer);
    marksTimer = setTimeout(async () => {
      try { await PW.api("/api/marks", { method: "PUT", body: { marks } }); }
      catch (e) { toast("Could not save your marks to the account: " + e.message); }
    }, 700);
  };

  // ---- alerts bell ----------------------------------------------------------------------------------------
  async function refreshBell() {
    const btn = $("btn-bell");
    if (!btn || !PW.can("alerts")) return;
    try {
      const data = await PW.api("/api/alerts");
      PW.alertFeed = data;
      const n = $("bell-n");
      n.textContent = data.unread ? String(data.unread) : "";
      n.classList.toggle("hidden", !data.unread);
      btn.setAttribute("aria-label", data.unread ? `Alerts, ${data.unread} unread` : "Alerts");
    } catch { /* offline or signed out: keep quiet */ }
  }
  async function openBell() {
    await refreshBell();
    const feed = PW.alertFeed || { events: [] };
    const list = feed.events.length
      ? el("ul", { class: "space-y-2" }, feed.events.map(ev => el("li", null,
        el("button", { type: "button", "data-open-id": ev.comic_id, class: "text-left w-full rounded-lg px-3 py-2 hover:bg-[var(--calm-bg)]", style: "border:1px solid var(--border-strong)" },
          el("div", { class: "text-sm font-bold text-white" }, ev.read ? null : el("span", { class: "px-1.5 mr-1 rounded bg-pink-500 text-white text-[11px]", text: "NEW" }), ev.title),
          el("div", { class: "text-xs muted", text: ev.message + " · " + new Date(ev.created_at).toLocaleDateString() })))))
      : el("p", { class: "text-sm muted", text: "No alerts yet. Set them up in your profile." });
    const body = el("div", { class: "space-y-3" }, list,
      el("div", { class: "flex flex-wrap gap-2" },
        feed.unread ? secondary("Mark all as read", async () => { await PW.api("/api/alerts/read", { method: "POST", body: {} }); refreshBell(); closeDialog(); }) : null,
        secondary("Alert settings", () => { closeDialog(); PW.showAccount(); })));
    showDialog("Alerts", body, false);
  }

  // ---- plan-dependent page layout -------------------------------------------------------------------------
  function removeOptions(select, values) {
    if (!select) return;
    for (const o of [...select.options]) if (values.includes(o.value)) o.remove();
  }
  function applyPlanUI() {
    const f = PW.features, hide = (id, yes) => { const n = $(id); if (n) n.classList.toggle("hidden", yes); };
    const free = !f.details;
    ["filter-bar", "filter-row2", "data-caveat", "foc-strip", "weekly-picks-section", "top-picks-section", "pulllist-bar", "btn-pulllist"].forEach(id => { if (free) hide(id, true); });
    if (!f.foc) {
      removeOptions($("filter-sort"), ["foc"]);
      removeOptions($("filter-conviction"), ["foc", "focsoon"]);
      const sort = $("filter-sort");
      if (sort && sort.value === "foc") sort.value = f.filters ? "score" : "";
    }
    if (!f.favorites) removeOptions($("filter-conviction"), ["favs"]);

    // Header: account button, bell, locked favorites button.
    const acct = $("btn-account");
    acct.querySelector("span").textContent = PW.me.authenticated ? PLAN_NAME[PW.me.plan] + " · Account" : "Sign in / Sign up";
    acct.onclick = () => PW.showAccount();
    const bell = $("btn-bell");
    if (bell) { bell.classList.toggle("hidden", !f.alerts); bell.onclick = openBell; }
    const favs = $("btn-favs");
    if (favs) {
      favs.classList.toggle("hidden", free);
      if (!f.favorites) {
        $("fav-label").textContent = "Favorites · Pro";
        favs.title = "Favorites, FOC dates and alerts are part of the Pro plan";
        favs.addEventListener("click", e => { e.stopImmediatePropagation(); PW.showAccount("Favorites, FOC dates and alerts are part of the Pro plan."); }, true);
      }
    }
    refreshBell();
    if (f.alerts) setInterval(refreshBell, 5 * 60 * 1000);
  }

  // Free plan: only the issue titles, plus the invitation to subscribe.
  PW.renderTitles = function (items) {
    const grid = $("comics-grid");
    grid.className = "space-y-3";
    grid.replaceChildren(
      el("div", { class: "pw-surface rounded-xl p-4 space-y-2" },
        el("h2", { class: "font-bold text-white", text: `${items.length} upcoming #1 issues` }),
        el("p", { class: "text-sm muted", text: "The free plan shows the titles only. Subscribe to see Hype, Invest and Art scores, key-issue notes, variant tips, covers, search and filters." }),
        primary("See plans", () => PW.showAccount())),
      el("ul", { class: "grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-2" },
        [...items].sort((a, b) => String(a.title).localeCompare(String(b.title))).map(c =>
          el("li", { class: "pw-surface rounded-lg px-3 py-2 text-sm text-white", text: c.title }))));
  };

  // ---- boot -----------------------------------------------------------------------------------------------
  // A failed or expired magic link comes back as #error_description=... : tell the user instead of failing silently.
  function handleAuthError() {
    const m = /[#&]error_description=([^&]+)/.exec(location.hash);
    if (!m) return;
    history.replaceState(null, "", location.pathname + location.search);
    toast(decodeURIComponent(m[1].replace(/\+/g, " ")) + ". Request a new sign-in link.");
  }
  async function handleCheckoutReturn() {
    const q = new URLSearchParams(location.search);
    const state = q.get("checkout");
    if (!state) return;
    history.replaceState(null, "", location.pathname + location.hash);
    if (state === "cancel") { toast("Checkout cancelled. You were not charged."); return; }
    // The plan is activated by Stripe's webhook, which may arrive a moment after the redirect.
    for (let i = 0; i < 10; i++) {
      PW.me = await PW.api("/api/me");
      if (PW.me.plan !== "free") { toast("Thank you! Your " + PLAN_NAME[PW.me.plan] + " plan is active."); return; }
      await new Promise(r => setTimeout(r, 1500));
    }
    toast("Payment received. Your plan will be active within a minute: reload the page.");
  }

  PW.boot = async function boot() {
    handleAuthError();
    try {
      PW.me = await PW.api("/api/me");
    } catch {
      // No backend configured (assets/config.js) or reachable: behave like the classic single-user page.
      PW.legacy = true;
      PW.features = LEGACY;
      const a = $("btn-account");
      if (a) a.classList.add("hidden");
      return PW.me;
    }
    await handleCheckoutReturn();
    PW.features = PW.me.features || NONE;
    applyPlanUI();
    if (location.hash === "#profile" && PW.me.authenticated) setTimeout(() => PW.showAccount(), 300);
    return PW.me;
  };
})();
