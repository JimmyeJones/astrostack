import { describe, expect, it } from "vitest";
import { astapNoticeText, astapReadiness, astapReadinessSignature } from "./astapReadiness";
import type { SystemInfo } from "../../api/client";

function astap(over: Partial<SystemInfo["astap"]> = {}): SystemInfo["astap"] {
  return { found: true, path: "/usr/bin/astap", star_db_found: true, ...over };
}

describe("astapReadiness", () => {
  it("is ready when ASTAP and a star database are both present", () => {
    expect(astapReadiness(astap())).toEqual({ ready: true });
  });

  it("flags ASTAP missing before the database", () => {
    // ASTAP missing takes precedence — without the solver a database is moot.
    expect(astapReadiness(astap({ found: false, star_db_found: false })))
      .toEqual({ ready: false, kind: "astap" });
  });

  it("flags a missing star database when ASTAP is found", () => {
    expect(astapReadiness(astap({ found: true, star_db_found: false })))
      .toEqual({ ready: false, kind: "database" });
  });

  it("does not nag when the backend omits star_db_found (older backend)", () => {
    // Only a *definite* false counts, so an old backend without the field never
    // shows a spurious "database missing".
    expect(astapReadiness(astap({ found: true, star_db_found: undefined })))
      .toEqual({ ready: true });
  });

  it("flags an ASTAP that was found but won't start (runs: false)", () => {
    expect(astapReadiness({ found: true, path: "/opt/astap/astap", star_db_found: true, runs: false }))
      .toEqual({ ready: false, kind: "astap", cannotRun: true });
    // An older backend omits `runs` — never a spurious nag.
    expect(astapReadiness({ found: true, path: "/opt/astap/astap", star_db_found: true }))
      .toEqual({ ready: true });
  });

  it("does not nag when system info hasn't loaded yet", () => {
    expect(astapReadiness(undefined)).toEqual({ ready: true });
  });
});

describe("astapReadinessSignature", () => {
  it("is null when ready (nothing to dismiss)", () => {
    expect(astapReadinessSignature({ ready: true })).toBeNull();
  });

  it("distinguishes the astap and database problems", () => {
    // A different signature is what lets a later/different problem re-surface
    // after an earlier one was dismissed.
    expect(astapReadinessSignature({ ready: false, kind: "astap" })).toBe("astap");
    expect(astapReadinessSignature({ ready: false, kind: "database" })).toBe("database");
    // Dismissing "not found" must not hide a later "found but can't start".
    expect(astapReadinessSignature({ ready: false, kind: "astap", cannotRun: true }))
      .toBe("astap-cannot-run");
  });
});

describe("astapNoticeText", () => {
  it("is null when solving works", () => {
    expect(astapNoticeText({ ready: true })).toBeNull();
  });

  it("never says nothing can be stacked, and names the in-app fix", () => {
    // ux.md bug 7: "required before you can stack anything" on a box with stacks,
    // and an environment variable on the Settings page.
    for (const r of [
      { ready: false, kind: "astap" } as const,
      { ready: false, kind: "astap", cannotRun: true } as const,
      { ready: false, kind: "database" } as const,
    ]) {
      const t = astapNoticeText(r)!;
      expect(t.body).not.toMatch(/stack anything/);
      expect(t.body).not.toMatch(/SEESTACK_ASTAP_PATH|astap_path/);
      expect(t.body).toMatch(/your pictures so far are not affected/);
      expect(t.body).toMatch(/Settings → Plate solving/);
    }
    expect(astapNoticeText({ ready: false, kind: "astap" })!.title).toBe("Plate-solving isn't set up yet");
  });
});
