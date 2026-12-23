import type { SystemInfo } from "../../api/client";
import { jobKindLabel } from "../../routes/Jobs";

function hours(s: number): string {
  const h = Math.round(s / 3600);
  return h <= 1 ? "about an hour" : `${h} hours`;
}

/** The Dashboard's one line about the job worker, or `null` while it is fine.
 *
 * The app runs one job at a time. If that one job hangs, or the worker itself
 * dies, every import and stack after it waits for ever while every page still
 * looks healthy (full audit 2026-11-26, backend.md finding 13). The server
 * reports `worker` on `/api/system`; this turns it into plain words. Pure, so it
 * is tested without rendering. */
export function workerNotice(worker: SystemInfo["worker"] | undefined):
  { title: string; body: string } | null {
  if (!worker) return null; // older backend, or not loaded yet
  if (!worker.alive) {
    return {
      title: "The app has stopped running jobs",
      body: "Nothing new will be imported or stacked until the app is restarted. "
        + "Restart the AstroStack app on your NAS; your subs and pictures are safe.",
    };
  }
  const cur = worker.current;
  if (cur && cur.stuck) {
    const name = jobKindLabel(cur.kind) + (cur.target ? ` (${cur.target})` : "");
    return {
      title: "A job looks stuck",
      body: `“${name}” has been running for ${hours(cur.running_s)} and hasn't moved for `
        + `${hours(cur.since_progress_s)}. Every job after it is waiting. You can cancel it `
        + "on the Jobs page, or restart the app if Cancel doesn't stop it.",
    };
  }
  return null;
}
