// UniSlicer Go: every 5 minutes - a lab computer whose UniSlicer stopped reporting without saying goodbye
// (computer off, crashed, internet down) is announced to its owner once; it is re-armed when it reports again.
// A normal close of UniSlicer is not announced (the page shows "UniSlicer closed").
import { db, Missing, sendTo } from "../lib/firebase.mjs";

const LATE_MS = 5 * 60 * 1000;

export default async () => {
  try {
    const ids = Object.keys((await db("agents", "GET", undefined, "&shallow=true")) || {});
    const now = Date.now();
    for (const id of ids) {
      const [info, owner] = await Promise.all([db(`agents/${id}/info`), db(`agents/${id}/owner`)]);
      if (!info || !owner || !info.seen) continue;
      const late = now - Number(info.seen) > LATE_MS;
      if (late && info.online && !info.closed && !info.offline_sent) {
        await sendTo(owner, [{ type: "offline", key: id }], String(info.name || ""));
        await db(`agents/${id}/info`, "PATCH", { offline_sent: now });
      }
    }
  } catch (e) {
    if (!(e instanceof Missing)) console.error("watchdog:", e.message || e);
  }
};

export const config = { schedule: "*/5 * * * *" };
