import { describe, expect, it } from "vitest";
import { workerNotice } from "./workerHealth";

describe("workerNotice", () => {
  it("says nothing on an older backend or a healthy worker", () => {
    expect(workerNotice(undefined)).toBeNull();
    expect(workerNotice({ alive: true, current: null })).toBeNull();
    expect(workerNotice({ alive: true, current: {
      id: "a", kind: "stack", target: "M 42", running_s: 7200, since_progress_s: 60, stuck: false,
    } })).toBeNull();
  });

  it("says when the worker is gone", () => {
    expect(workerNotice({ alive: false, current: null })?.title).toBe("The app has stopped running jobs");
  });

  it("names a stuck job and how long it has not moved", () => {
    const n = workerNotice({ alive: true, current: {
      id: "a", kind: "stack", target: "M 42", running_s: 19 * 3600, since_progress_s: 5 * 3600, stuck: true,
    } });
    expect(n?.title).toBe("A job looks stuck");
    expect(n?.body).toMatch(/\(M 42\)” has been running for 19 hours and hasn't moved for 5 hours/);
  });
});
