// UniSlicer Go: a lab computer reports printer events (finished, needs someone, ends soon, started) and its
// owner's phones are notified. Also: the owner's own "send a test notification" from the page.
// Only a signed-in lab computer that is linked to an owner can notify, and only that owner.
import { db, json, Missing, sendTo, TYPES, verify } from "../lib/firebase.mjs";

const MAX_EVENTS = 20;

export default async (req) => {
  if (req.method !== "POST") return json(405, { error: "POST only" });
  let body;
  try { body = await req.json(); } catch (e) { return json(400, { error: "bad JSON" }); }
  try {
    const who = await verify(body.idToken);
    if (!who) return json(401, { error: "not signed in" });
    if (body.test) return json(200, { sent: await sendTo(who.uid, [{ type: "test" }]) });
    const owner = await db(`agents/${who.uid}/owner`);
    if (!owner || typeof owner !== "string") return json(403, { error: "this computer is not linked" });
    const info = (await db(`agents/${who.uid}/info`)) || {};
    const events = (Array.isArray(body.events) ? body.events : []).slice(0, MAX_EVENTS)
      .filter(e => e && TYPES.includes(e.type) && e.type !== "offline")
      .map(e => ({ type: e.type, printer: String(e.printer || ""), file: String(e.file || ""), state: String(e.state || ""),
                   error: String(e.error || ""), key: String(e.key || ""), minutes: Number(e.minutes) || undefined }));
    if (!events.length) return json(200, { sent: 0 });
    return json(200, { sent: await sendTo(owner, events, String(info.name || "")) });
  } catch (e) {
    return json(e instanceof Missing ? 503 : 500, { error: String(e.message || e) });
  }
};
