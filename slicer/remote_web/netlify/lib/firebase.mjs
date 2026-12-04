// UniSlicer Go - the server side of the phone notifications (Netlify functions, Node 18+, no packages).
// Talks to the lab's Firebase project with its service account (FIREBASE_SERVICE_ACCOUNT, a Netlify secret):
// reads who owns a lab computer and which phones want which notifications, and sends them with Firebase
// Cloud Messaging. Nothing here can reach a printer.
import crypto from "node:crypto";

export const API_KEY = process.env.FIREBASE_API_KEY || "AIzaSyCqoc8_l8k3ZHjsPxRDInzkAEtPaEpjAdY";
export const DB_URL = (process.env.FIREBASE_DATABASE_URL ||
  "https://unislicer-8cf3e-default-rtdb.europe-west1.firebasedatabase.app").replace(/\/$/, "");
const SCOPES = ["https://www.googleapis.com/auth/firebase.database", "https://www.googleapis.com/auth/userinfo.email",
  "https://www.googleapis.com/auth/firebase.messaging"].join(" ");
export const TYPES = ["done", "attention", "soon", "started", "offline"];
const TZ = "Asia/Jerusalem";

export class Missing extends Error {}

function serviceAccount() {
  const raw = process.env.FIREBASE_SERVICE_ACCOUNT || "";
  if (!raw) throw new Missing("FIREBASE_SERVICE_ACCOUNT is not set in Netlify");
  let sa;
  try { sa = JSON.parse(raw); } catch (e) { sa = JSON.parse(Buffer.from(raw, "base64").toString("utf8")); }
  sa.private_key = String(sa.private_key || "").replace(/\\n/g, "\n");
  return sa;
}
export const projectId = () => process.env.FIREBASE_PROJECT_ID || serviceAccount().project_id || "unislicer-8cf3e";

let cached = { token: "", until: 0 };
async function accessToken() {
  if (cached.token && Date.now() < cached.until) return cached.token;
  const sa = serviceAccount();
  const now = Math.floor(Date.now() / 1000);
  const b64 = o => Buffer.from(JSON.stringify(o)).toString("base64url");
  const unsigned = b64({ alg: "RS256", typ: "JWT" }) + "." +
    b64({ iss: sa.client_email, scope: SCOPES, aud: "https://oauth2.googleapis.com/token", iat: now, exp: now + 3600 });
  const sig = crypto.createSign("RSA-SHA256").update(unsigned).sign(sa.private_key).toString("base64url");
  const r = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer", assertion: unsigned + "." + sig })
  });
  const j = await r.json();
  if (!r.ok || !j.access_token) throw new Error("service account sign-in failed: " + (j.error_description || j.error || r.status));
  cached = { token: j.access_token, until: Date.now() + (Number(j.expires_in || 3600) - 120) * 1000 };
  return cached.token;
}

export async function db(path, method = "GET", body, query = "") {
  const url = `${DB_URL}/${path.split("/").filter(Boolean).map(encodeURIComponent).join("/")}.json?access_token=${await accessToken()}${query}`;
  const r = await fetch(url, { method, headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) });
  if (!r.ok) throw new Error(`database ${method} ${path}: ${r.status}`);
  return r.json();
}

// who signed this request: a lab computer's device account or the owner's Google account
export async function verify(idToken) {
  if (!idToken || typeof idToken !== "string" || idToken.length > 4096) return null;
  const r = await fetch(`https://identitytoolkit.googleapis.com/v1/accounts:lookup?key=${API_KEY}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ idToken }) });
  if (!r.ok) return null;
  const j = await r.json();
  const u = (j.users || [])[0];
  return u && u.localId ? { uid: u.localId, email: u.email || "" } : null;
}

const clip = (s, n) => String(s == null ? "" : s).slice(0, n);
export function text(ev, lang, computer) {
  const he = lang !== "en";
  const p = clip(ev.printer, 60), f = clip(ev.file, 90);
  switch (ev.type) {
    case "done": return [he ? `✓ ${p} סיימה` : `✓ ${p} finished`, f];
    case "attention": return [he ? `⚠ ${p} נעצרה – צריכה מישהו` : `⚠ ${p} stopped - needs someone`,
      [f, clip(ev.error || ev.state, 80)].filter(Boolean).join(" · ")];
    case "soon": { const m = Math.max(1, Math.round(Number(ev.minutes) || 10));
      return [he ? `⏱ ${p} מסיימת בעוד ${m} דק'` : `⏱ ${p} ends in ${m} min`, f]; }
    case "started": return [he ? `▶ ${p} התחילה להדפיס` : `▶ ${p} started printing`, f];
    case "offline": return [he ? "🔌 מחשב המעבדה התנתק" : "🔌 The lab computer disconnected",
      he ? `אין עדכונים מ-${computer || "UniSlicer"} כבר 5 דקות – אולי המחשב כבה או שהאינטרנט נפל`
         : `No updates from ${computer || "UniSlicer"} for 5 minutes - the computer may be off or offline`];
    case "test": return [he ? "🔔 UniSlicer Go – בדיקה" : "🔔 UniSlicer Go - test",
      he ? "ההתראות מגיעות לטלפון הזה." : "Notifications reach this phone."];
    default: return ["UniSlicer Go", ""];
  }
}

function quietNow() {
  const h = Number(new Intl.DateTimeFormat("en-GB", { hour: "numeric", hourCycle: "h23", timeZone: TZ }).format(new Date()));
  return h >= 22 || h < 7;
}

// send events to every phone of ``owner`` that wants them; returns how many went out
export async function sendTo(owner, events, computer = "") {
  const go = (await db(`users/${owner}/go`)) || {};
  const prefs = { done: true, attention: true, soon: true, offline: true, started: false, quiet: true, ...(go.prefs || {}) };
  const tokens = Object.entries(go.tokens || {}).filter(([, v]) => v && typeof v.token === "string");
  if (!tokens.length) return 0;
  const silent = prefs.quiet && quietNow();
  const tok = await accessToken();
  let sent = 0;
  for (const ev of events) {
    if (ev.type !== "test" && !prefs[ev.type]) continue;
    for (const [id, v] of tokens) {
      const [title, body] = text(ev, v.lang || prefs.lang || "he", computer);
      const message = { token: v.token,
        data: { title, body, tag: clip(`${ev.type}-${ev.key || ev.printer || ""}`, 100), silent: silent ? "1" : "0",
                url: "./", at: String(Date.now()) },
        webpush: { headers: { Urgency: ev.type === "soon" || ev.type === "started" ? "normal" : "high", TTL: "43200" } } };
      const r = await fetch(`https://fcm.googleapis.com/v1/projects/${projectId()}/messages:send`, {
        method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${tok}` },
        body: JSON.stringify({ message }) });
      if (r.ok) { sent++; continue; }
      const j = await r.json().catch(() => ({}));
      const code = JSON.stringify(j.error || {});
      if (r.status === 404 || /UNREGISTERED|registration-token-not-registered|INVALID_ARGUMENT/.test(code))
        await db(`users/${owner}/go/tokens/${id}`, "DELETE").catch(() => {});      // a phone that left
    }
  }
  return sent;
}

export const json = (status, obj) => new Response(JSON.stringify(obj), {
  status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });
