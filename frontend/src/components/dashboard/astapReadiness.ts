import type { SystemInfo } from "../../api/client";

// Plate-solving readiness, classified from `GET /api/system`. ASTAP (and a star
// database to match against) is required before *any* frame can be stacked, so a
// first-timer who lands on the Dashboard with no targets yet should be told
// upfront that it isn't set up — today that's surfaced only *reactively*, on the
// Settings page (badges) and on a Target page once a solve has already failed
// (`solveSetup.ts`). This mirrors the `astap.found` / `star_db_found` signals the
// Settings page already reads, so the Dashboard cue stays consistent with them.
export type AstapReadiness =
  | { ready: true }
  | { ready: false; kind: "astap" | "database"; cannotRun?: boolean };

export function astapReadiness(astap: SystemInfo["astap"] | undefined): AstapReadiness {
  // System info not loaded yet (or an old backend without the field) → don't nag.
  if (!astap) return { ready: true };
  if (!astap.found) return { ready: false, kind: "astap" };
  // Found but the `-h` self-test couldn't start it (no execute bit, a `noexec`
  // mount, built for another CPU). `runs` is absent on older backends, so only a
  // definite false counts.
  if (astap.runs === false) return { ready: false, kind: "astap", cannotRun: true };
  // `star_db_found` is optional on older backends; only flag a *definite* false so
  // a backend that doesn't report it never shows a spurious "database missing".
  if (astap.star_db_found === false) return { ready: false, kind: "database" };
  return { ready: true };
}

// A stable string identifying the *specific* current problem (or null when
// ready), so a dismissal can be keyed to it: dismissing "ASTAP missing" then
// shouldn't suppress a later *different* problem ("database missing", or a
// problem that returns after ASTAP had been working and broke again).
export function astapReadinessSignature(r: AstapReadiness): string | null {
  if (r.ready) return null;
  return r.kind === "astap" && r.cannotRun ? "astap-cannot-run" : r.kind;
}

/** The Dashboard notice's title and sentence for a plate-solving problem.
 *
 * Solving is what lets a *new* frame be stacked; pictures already made are not
 * affected. The old text said solving was "required before you can stack
 * anything" on a box that already had stacks, and the Settings hint told a
 * non-technical owner to set an environment variable (full audit 2026-11-26,
 * ux.md bug 7). This says what is waiting, that nothing made is lost, and where
 * in the app the fix is. Pure, so it is tested without rendering. */
export function astapNoticeText(r: AstapReadiness): { title: string; body: string } | null {
  if (r.ready) return null;
  const waits = "New frames can't be stacked until they are solved (solving finds where "
    + "each one points in the sky); your pictures so far are not affected.";
  if (r.kind === "astap" && r.cannotRun) {
    return {
      title: "ASTAP is there but can't be started",
      body: `${waits} ASTAP, the plate-solver, was found but won't start. Open Settings → Plate `
        + "solving: the note there says why, and clearing the ASTAP path box goes back "
        + "to the copy that comes with the app.",
    };
  }
  if (r.kind === "astap") {
    return {
      title: "Plate-solving isn't set up yet",
      body: `${waits} ASTAP, the plate-solver that normally comes with the app, wasn't found. `
        + "Open Settings → Plate solving: if the ASTAP path box has something in it, clear it; "
        + "if you installed ASTAP yourself, put where it is in that box.",
    };
  }
  return {
    title: "Plate-solving needs a star database",
    body: `${waits} ASTAP was found, but it has no star database to match against. `
      + "Open Settings → Plate solving to see where it looked.",
  };
}
