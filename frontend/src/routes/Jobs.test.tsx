import { MantineProvider } from "@mantine/core";
import { Notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  JobRow, JobsView, autoRegradedBackCount, autoRegradedBackNote, bootstrapRescueNote,
  bootstrapRescuedCount,
  bootstrapStarMatchedCount,
  starMatchedNote, buildMasterSummary, friendlyJobError, jobHeaderNote,
  jobTempNote,
  jobKindLabel, jobProgressText,
  calibrationMismatchNote, heldForFilesLine, heldForSubsLine,
  heldSettlingLine, missingSubsNote,
  readErrorsNote,
  storageTroubleAlert,
  batchExportSummary, diagnosticsSummary, finishPicturesSummary, previewTrimSummary,
  pipelineSummary, processTargetSummary, qcSolveNudge, qcSolveSummary, reprocessSummary,
  rescueUnsolvedNote,
  skippedFolders, videoFoldersNote, broughtFolderInNote,
  unreadableSubs, unreadableSubsLine,
} from "./Jobs";
import * as client from "../api/client";
import type { Job } from "../api/client";

function mkJob(overrides: Partial<Job> = {}): Job {
  return {
    id: "job-1", kind: "stack", target: "M 42", state: "running", phase: "aligning",
    done: 3, total: 10, detail: "", created_utc: null, started_utc: null,
    finished_utc: null, error: null, result: null,
    ...overrides,
  };
}

function renderJobs() {
  const qc = new QueryClient();
  return render(
    <MantineProvider>
      <Notifications />
      <QueryClientProvider client={qc}>
        <MemoryRouter><JobsView /></MemoryRouter>
      </QueryClientProvider>
    </MantineProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

describe("JobsView", () => {
  it("says nothing about the queue while the import is keeping up", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([mkJob()]);
    vi.spyOn(client.api, "jobQueueHealth").mockResolvedValue({ waiting: null });

    renderJobs();
    await waitFor(() => expect(client.api.jobQueueHealth).toHaveBeenCalled());
    expect(screen.queryByText(/waiting to be imported/)).not.toBeInTheDocument();
  });

  it("says out loud when an import has been queued behind a long job", async () => {
    // A queued import reads as a bare grey "queued" badge on its own row, which
    // is indistinguishable from one enqueued a second ago — so the page that
    // *has* the queue has to say it above the rows.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({ id: "rep", kind: "reprocess_all", target: null, state: "running" }),
      mkJob({ id: "imp", kind: "pipeline", target: null, state: "queued" }),
    ]);
    vi.spyOn(client.api, "jobQueueHealth").mockResolvedValue({
      waiting: {
        job_id: "imp", queued_utc: "2026-09-11T01:04:48Z", waiting_hours: 70,
        n_waiting: 1, holder_id: "rep", holder_kind: "reprocess_all",
        holder_target: null, holder_hours: 96,
      },
    });

    renderJobs();
    expect(await screen.findByText("New frames are waiting to be imported"))
      .toBeInTheDocument();
    expect(screen.getByText(/waiting 3 days behind “Reprocessing all targets”/))
      .toBeInTheDocument();
  });

  it("shows an error notification when cancelling a job fails", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([mkJob()]);
    vi.spyOn(client.api, "cancelJob").mockRejectedValue(new Error("job already finished"));

    renderJobs();
    await waitFor(() => expect(screen.getByText("Stacking")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Cancel job" }));

    await waitFor(() => expect(screen.getByText("job already finished")).toBeInTheDocument());
  });

  it("offers a 'notify me when done' toggle that requests permission when supported", async () => {
    // jsdom has no Notification API by default; stub it as supported.
    const requestPermission = vi.fn().mockResolvedValue("granted");
    vi.stubGlobal("Notification", Object.assign(vi.fn(), { permission: "default", requestPermission }));
    try {
      vi.spyOn(client.api, "listJobs").mockResolvedValue([mkJob()]);
      renderJobs();
      await waitFor(() => expect(screen.getByText("Stacking")).toBeInTheDocument());

      const toggle = screen.getByLabelText("Notify me when done");
      expect(toggle).toBeInTheDocument();
      fireEvent.click(toggle);
      await waitFor(() => expect(requestPermission).toHaveBeenCalledOnce());
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("explains the notify toggle without asking the browser for permission",
    async () => {
      // The sentence used to be a Tooltip *wrapped around the switch*, so on a
      // phone the only way to reach it was the tap that flips the switch — which
      // here also fires the browser's permission prompt. Reading what a control
      // does must not be the same gesture as agreeing to it.
      const requestPermission = vi.fn().mockResolvedValue("granted");
      vi.stubGlobal("Notification", Object.assign(
        vi.fn(), { permission: "default", requestPermission }));
      try {
        vi.spyOn(client.api, "listJobs").mockResolvedValue([mkJob()]);
        renderJobs();
        await waitFor(() => expect(screen.getByText("Stacking")).toBeInTheDocument());

        // Whatever the stored preference is when this test runs, reading the
        // hint must leave it exactly there.
        const was = (screen.getByLabelText("Notify me when done") as HTMLInputElement)
          .checked;
        fireEvent.click(screen.getByRole("button", { name: "What does this do?" }));
        expect(await screen.findByText(/desktop notification when a job finishes/))
          .toBeInTheDocument();
        expect(requestPermission).not.toHaveBeenCalled();
        expect((screen.getByLabelText("Notify me when done") as HTMLInputElement)
          .checked).toBe(was);
      } finally {
        vi.unstubAllGlobals();
      }
    });

  it("hides the notify toggle where the browser has no Notification API", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([mkJob()]);
    renderJobs();
    await waitFor(() => expect(screen.getByText("Stacking")).toBeInTheDocument());
    expect(screen.queryByLabelText("Notify me when done")).not.toBeInTheDocument();
  });

  it("summarises a reprocess-all batch, saying why its targets failed", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "rp-1", kind: "reprocess_all", target: null, state: "done",
        result: {
          total: 3, stacked: 2, cancelled: false,
          failed: [{ target: "NGC_7000_sub", name: "NGC 7000",
                     error: "ValueError: drizzle: no usable frames",
                     error_kind: "no_alignment" }],
        },
      }),
    ]);
    renderJobs();
    await waitFor(() =>
      expect(screen.getByText("Restacked 2/3 targets — 1 failed.")).toBeInTheDocument());
    const help = friendlyJobError("", "no_alignment");
    // The cause and the next step, not a bare name — and the *display* name.
    expect(screen.getByText(`Failed on 1 target — ${help.message}`))
      .toBeInTheDocument();
    expect(screen.getByText(String(help.next))).toBeInTheDocument();
    expect(screen.getByText("NGC 7000")).toBeInTheDocument();
  });

  it("shows a plain-language name (not the raw engine kind) for the first job a beginner sees", async () => {
    // "Scan incoming" submits a `pipeline` job and lands the user here — it must
    // never read as the raw identifier `pipeline`.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({ kind: "pipeline", target: null }),
    ]);
    renderJobs();
    await waitFor(() =>
      expect(screen.getByText("Importing & processing new frames")).toBeInTheDocument());
    expect(screen.queryByText("pipeline")).not.toBeInTheDocument();
  });

  it("shows a plain-language failure (not the raw Python exception) for a known fatal error", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "err-1", kind: "stack", state: "error",
        error: "MemoryError: stack output canvas 8000×6000 ×2 drizzle needs ~7.2 GB "
          + "of working memory, over the ~4.0 GB budget. Reduce drizzle scale, …",
      }),
    ]);
    renderJobs();
    await waitFor(() =>
      expect(screen.getByText(/needs more memory than the budget allows/)).toBeInTheDocument());
    // The raw Python "MemoryError:" prefix is never surfaced to the user.
    expect(screen.queryByText(/MemoryError:/)).not.toBeInTheDocument();
    expect(screen.getByText(/Lower the drizzle scale/)).toBeInTheDocument();
    // The setting the advice names is reachable from the failure itself.
    expect(screen.getByRole("link", { name: /Settings/ }))
      .toHaveAttribute("href", "/settings/stacking");
  });

  it("uses the backend's error_kind even when the raw text is unrecognisable", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "err-kind", kind: "stack", state: "error",
        // Raw text a string matcher wouldn't catch; the canonical kind still does.
        error: "SomeReworded: allocation over the configured ceiling",
        error_kind: "memory_budget",
      }),
    ]);
    renderJobs();
    await waitFor(() =>
      expect(screen.getByText(/needs more memory than the budget allows/)).toBeInTheDocument());
    expect(screen.queryByText(/SomeReworded:/)).not.toBeInTheDocument();
  });

  it("falls back to the raw text for an unrecognised error", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({ id: "err-2", state: "error", error: "OSError: disk is full" }),
    ]);
    renderJobs();
    await waitFor(() =>
      expect(screen.getByText("OSError: disk is full")).toBeInTheDocument());
  });

  it("guides the user to Scan incoming when there are no jobs", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([]);
    renderJobs();
    await waitFor(() => expect(screen.getByText("No jobs running.")).toBeInTheDocument());
    expect(screen.getByText(/Scan incoming/)).toBeInTheDocument();
    // Also point the no-NAS beginner at the Library upload on-ramp.
    const uploadLink = screen.getByRole("link", { name: "Upload FITS files" });
    expect(uploadLink).toHaveAttribute("href", "/library");
  });

  it("cancels a job and refreshes the list on success", async () => {
    vi.spyOn(client.api, "listJobs")
      .mockResolvedValueOnce([mkJob()])
      .mockResolvedValueOnce([mkJob({ state: "cancelled" })]);
    const cancel = vi.spyOn(client.api, "cancelJob").mockResolvedValue(undefined as never);

    renderJobs();
    await waitFor(() => expect(screen.getByText("Stacking")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Cancel job" }));

    await waitFor(() => expect(cancel).toHaveBeenCalledWith("job-1"));
    await waitFor(() => expect(screen.getByText("cancelled")).toBeInTheDocument());
  });
});

describe("JobsView process_target result actions", () => {
  function renderJobsRouted() {
    const qc = new QueryClient();
    return render(
      <MantineProvider>
        <Notifications />
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <JobsView />
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
  }

  it("deep-links 'View result' to the finished run's editor when a run id is known", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-1", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: true, solved_accepted: 8, stack: { n_frames_used: 8, run_id: 7 } },
      }),
    ]);
    renderJobsRouted();
    const link = await screen.findByRole("link", { name: "View result" });
    expect(link).toHaveAttribute("href", "/targets/M_42/edit/7");
    expect(screen.getByText("Stacked 8 frames into a new master.")).toBeInTheDocument();
  });

  it("puts a finished stack's warnings on one board — two inline, the third folded", async () => {
    // ⭐ declutter slice 5: a thin stack off a flaking drive with a mismatched
    // dark used to be three stacked yellow boxes on one row.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-warn", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: true, solved_accepted: 2, stack: {
          n_frames_used: 2, n_unreadable: 5, n_offered: 7,
          calibration_warnings: ["Master dark is 30s but your subs are 10s — "
            + "its pedestal will be over-subtracted on every frame."],
        } },
      }),
    ]);
    renderJobsRouted();
    const board = await screen.findByTestId("job-result-notes");
    const order = Array.from(board.querySelectorAll("[data-notice]"))
      .map((el) => el.getAttribute("data-notice"));
    expect(order).toEqual(["thin", "storage", "cal-mismatch"]);
    await waitFor(() => expect(screen.getByText("1 more note")).toBeInTheDocument());
    const dark = screen.getByText("Your master dark doesn't match these subs");
    expect(dark).not.toBeVisible();
    fireEvent.click(screen.getByText("1 more note"));
    expect(dark).toBeVisible();
  });

  it("keeps a finished full-size archive collectable from the Jobs page", async () => {
    // The build takes minutes, so the tab that started it is often gone by the
    // time it lands. Without this row the only way back to the finished file is
    // to render every picture again.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "arch-1", kind: "pictures_archive", target: null, state: "done",
        result: { path: "/data/exports/my-astrostack-pictures-full.zip",
                  n_pictures: 12, n_full_res: 12 },
      }),
    ]);
    renderJobsRouted();
    const link = await screen.findByRole("link",
      { name: "Download 12 full-size pictures" });
    expect(link).toHaveAttribute("href", "/api/gallery/pictures-archive/arch-1");
    expect(screen.getByText("Preparing your full-size pictures")).toBeInTheDocument();
  });

  it("keeps a finished share picture and print file collectable from the Jobs page", async () => {
    // The editor downloads them only while it is still open; someone who left
    // mid-render (or whose render queued behind a stack) had no way back to
    // the finished JPEG.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "sh-1", kind: "editor_share", target: "M_42", state: "done",
        result: { safe: "M_42", run_id: 7, jpeg_path: "/data/x_share.jpg",
                  filename: "x_share.jpg", blurb: "M 42", op_errors: [] },
      }),
      mkJob({
        id: "pr-1", kind: "editor_print", target: "M_42", state: "done",
        result: { safe: "M_42", run_id: 7, jpeg_path: "/data/x_print.jpg",
                  filename: "x_print.jpg", size_name: "A4", dpi: 300, op_errors: [] },
      }),
      mkJob({
        id: "pr-2", kind: "editor_print", target: "M_42", state: "error",
        error: "boom", result: null,
      }),
    ]);
    renderJobsRouted();
    const share = await screen.findByRole("link", { name: "Download picture to share" });
    expect(share).toHaveAttribute("href", "/api/targets/M_42/stack-runs/7/editor/share/sh-1");
    const print = screen.getByRole("link", { name: "Download print file (A4 at 300 DPI)" });
    expect(print).toHaveAttribute("href", "/api/targets/M_42/stack-runs/7/editor/print/pr-1");
    // A failed print offers nothing to download.
    expect(screen.getAllByRole("link", { name: /Download print file/ })).toHaveLength(1);
  });

  it("links a finished stack, and a finished Moon/Sun video stack, to its picture", async () => {
    // The Stack page's own card links the result only while that page is open;
    // a big stack runs for hours, and whoever came back to this list had no way
    // to the finished picture.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "st-1", kind: "stack", target: "M_42", state: "done",
        result: { run_id: 9, n_frames_used: 120, cancelled: false, errors: [] },
      }),
      mkJob({
        id: "st-2", kind: "stack", target: "M_31", state: "error",
        error: "boom", result: null,
      }),
      mkJob({
        id: "st-3", kind: "stack", target: "M_33", state: "cancelled",
        result: { cancelled: true, run_id: null },
      }),
      mkJob({
        id: "vs-1", kind: "video_stack", target: "cap-1", state: "done",
        result: { capture_id: "cap-1", n_graded: 400, n_kept: 100, n_stacked: 100 },
      }),
    ]);
    renderJobsRouted();
    await screen.findByText("M_31");
    const links = screen.getAllByRole("link", { name: "View result" });
    expect(links.map((a) => a.getAttribute("href")))
      .toEqual(["/targets/M_42/edit/9", "/moon-sun"]);
  });

  it("links a finished Moon/Sun sharpness check back to its card", async () => {
    // The grade-only pass decodes the whole recording; its curve lands on the
    // Moon & Sun page, and the finished row had no way back to it.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "vg-1", kind: "video_grade", target: "cap-1", state: "done",
        result: { capture_id: "cap-1", n_graded: 400 },
      }),
      mkJob({
        id: "vg-2", kind: "video_grade", target: "cap-2", state: "cancelled",
        result: { cancelled: true, capture_id: "cap-2" },
      }),
    ]);
    renderJobsRouted();
    const links = await screen.findAllByRole("link", { name: "See the check" });
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["/moon-sun"]);
  });

  it("falls back to History when the backend didn't report a run id", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-2", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: true, solved_accepted: 5, stack: { n_frames_used: 5 } },
      }),
    ]);
    renderJobsRouted();
    const link = await screen.findByRole("link", { name: "View result" });
    expect(link).toHaveAttribute("href", "/targets/M_42/history");
  });

  it("says when auto-grade put subs back, beside the count it dropped", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-back", kind: "process_target", target: "M_42", state: "done",
        result: {
          stacked: true, solved_accepted: 8, auto_graded: 2, auto_regraded_back: 1,
          stack: { n_frames_used: 8, run_id: 7 },
        },
      }),
    ]);
    renderJobsRouted();
    await screen.findByRole("link", { name: "View result" });
    expect(screen.getByText("Stacked 8 frames into a new master (auto-grade dropped 2)."))
      .toBeInTheDocument();
    expect(screen.getByText(
      "Put 1 sub back: with more of your night to compare against, it's "
      + "no longer an outlier.",
    )).toBeInTheDocument();
  });

  it("shows the 'cut your noise ~N×' payoff on a healthy finished stack", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-noise", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: true, solved_accepted: 300, stack: { n_frames_used: 300, run_id: 9 } },
      }),
    ]);
    vi.spyOn(client.api, "oneSubVsStackNoise").mockResolvedValue({ ratio: 17.1 });
    renderJobsRouted();
    await screen.findByRole("link", { name: "View result" });
    await waitFor(() =>
      expect(client.api.oneSubVsStackNoise).toHaveBeenCalledWith("M_42", 9));
    expect(
      screen.getByText("Stacking your 300 subs cut the background noise about 17×."),
    ).toBeInTheDocument();
  });

  it("omits the noise payoff when the measurement is unavailable", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-null", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: true, solved_accepted: 8, stack: { n_frames_used: 8, run_id: 7 } },
      }),
    ]);
    vi.spyOn(client.api, "oneSubVsStackNoise").mockResolvedValue({ ratio: null });
    renderJobsRouted();
    await screen.findByRole("link", { name: "View result" });
    await waitFor(() => expect(client.api.oneSubVsStackNoise).toHaveBeenCalled());
    expect(screen.queryByTestId("stack-noise-badge")).not.toBeInTheDocument();
  });

  it("says here — not only in History's Info panel — that a saved master was skipped", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-skip", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: true, solved_accepted: 40, stack: { n_frames_used: 40, run_id: 12 } },
      }),
    ]);
    vi.spyOn(client.api, "stackRunInfo").mockResolvedValue({
      run_id: 12, integration_s: 400, n_frames: 40, cards: [],
      calibration_skipped: [
        "Your saved master dark wasn't used: it's no longer in your calibration library.",
      ],
    } as never);
    renderJobsRouted();
    await screen.findByRole("link", { name: "View result" });
    await waitFor(() =>
      expect(
        screen.getByText(/Your saved master dark wasn't used/),
      ).toBeInTheDocument());
  });

  it("offers 'Open target' (not a result link) when nothing was stacked", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pt-3", kind: "process_target", target: "M_42", state: "done",
        result: { stacked: false, stack_skipped_reason: "no_solved_frames" },
      }),
    ]);
    renderJobsRouted();
    const link = await screen.findByRole("link", { name: "Open target" });
    expect(link).toHaveAttribute("href", "/targets/M_42");
    expect(
      screen.getByText(/no frames could be plate-solved yet/),
    ).toBeInTheDocument();
  });
});

describe("buildMasterSummary", () => {
  it("reports the frame count on a clean build", () => {
    expect(buildMasterSummary({ kind: "dark", n_frames: 15, n_skipped: 0 }))
      .toBe("Built a master dark from 15 frames.");
  });

  it("singularises a one-frame build", () => {
    expect(buildMasterSummary({ kind: "bias", n_frames: 1, n_skipped: 0 }))
      .toBe("Built a master bias from 1 frame.");
  });

  it("names how many frames were set aside and why", () => {
    expect(buildMasterSummary({
      kind: "flat", n_frames: 15, n_skipped: 5,
      skipped_buckets: { "wrong size": 3, unreadable: 2 },
    })).toBe(
      "Built a master flat from 15 frames · 5 frames set aside (3 wrong size, 2 unreadable).",
    );
  });

  it("tells you what to do with darks set aside for their length", () => {
    // "3 wrong exposure" is a fact, not a next step — and unlike a wrong-size or
    // unreadable frame, those are good darks the owner still wants a master from.
    const line = buildMasterSummary({
      kind: "dark", n_frames: 12, n_skipped: 3,
      skipped_buckets: { "wrong exposure": 3 },
    });
    expect(line).toContain("3 frames set aside (3 wrong exposure)");
    expect(line).toContain("a dark only matches subs of its own exposure");
    expect(line).toContain("build a second master");
  });

  it("tells you what to do with frames set aside for their gain", () => {
    // Same shape one setting sideways: a dark carries the gain-dependent
    // readout pedestal, and unlike a length nothing anywhere rescales it.
    const line = buildMasterSummary({
      kind: "dark", n_frames: 12, n_skipped: 2,
      skipped_buckets: { "wrong gain": 2 },
    });
    expect(line).toContain("2 frames set aside (2 wrong gain)");
    expect(line).toContain("shot at a different gain");
    expect(line).toContain("gain-dependent readout pedestal");
    expect(line).toContain("build a second master");
  });

  it("names both reasons when a folder holds two lengths and two gains", () => {
    // Naming one would send the owner to re-run a build that sets frames aside
    // again for a reason this line never mentioned.
    const line = buildMasterSummary({
      kind: "dark", n_frames: 10, n_skipped: 4,
      skipped_buckets: { "wrong exposure": 1, "wrong gain": 3 },
    });
    expect(line).toContain("shot at a different length and gain");
    expect(line).toContain("its own exposure and gain");
  });

  it("gives a bias its own reason for a frame set aside for its length", () => {
    // A bias is the one master whose exposure rule is not "match your subs" but
    // "be zero" — it is exposure-independent where it is *applied*. So "a bias
    // only matches subs of its own exposure" would be false; what it cannot
    // survive is a seconds-long frame in the folder it is built from.
    const line = buildMasterSummary({
      kind: "bias", n_frames: 10, n_skipped: 2,
      skipped_buckets: { "wrong exposure": 2 },
    });
    expect(line).toContain("shot at a different length");
    expect(line).toContain("a bias is the readout on its own");
    expect(line).toContain("dark current rather than a bias");
    expect(line).not.toContain("only matches subs of its own exposure");
    expect(line).toContain("build a second master");

    const both = buildMasterSummary({
      kind: "bias", n_frames: 10, n_skipped: 4,
      skipped_buckets: { "wrong exposure": 1, "wrong gain": 3 },
    });
    expect(both).toContain("a bias is the readout on its own");
    expect(both).toContain("gain-dependent readout pedestal too");
    expect(both).not.toContain("its own exposure and gain");
  });

  it("does not offer that advice when nothing was set aside for its length", () => {
    expect(buildMasterSummary({
      kind: "flat", n_frames: 15, n_skipped: 5,
      skipped_buckets: { "wrong size": 3, unreadable: 2 },
    })).not.toContain("second master");
  });

  it("still counts set-aside frames when the buckets are absent", () => {
    expect(buildMasterSummary({ kind: "dark", n_frames: 8, n_skipped: 1 }))
      .toBe("Built a master dark from 8 frames · 1 frame set aside.");
  });

  it("falls back to 'master' when the kind is missing", () => {
    expect(buildMasterSummary({ n_frames: 4 })).toBe("Built a master master from 4 frames.");
  });

  it("explains a large set that was evenly sampled, as sufficiency not loss", () => {
    // 200 darks in, 64 combined: the beginner must not be left thinking 136
    // files failed. Says what happened and that it was enough.
    expect(buildMasterSummary({
      kind: "dark", n_frames: 64, n_skipped: 0, n_supplied: 200,
    })).toBe(
      "Built a master dark from 64 of the 200 frames you gave (evenly sampled "
      + "across the whole set — plenty for a clean master).",
    );
  });

  it("keeps the set-aside detail alongside the sampling note", () => {
    expect(buildMasterSummary({
      kind: "flat", n_frames: 64, n_skipped: 2, n_supplied: 200,
      skipped_buckets: { unreadable: 2 },
    })).toBe(
      "Built a master flat from 64 of the 200 frames you gave (evenly sampled "
      + "across the whole set — plenty for a clean master) · 2 frames set aside "
      + "(2 unreadable).",
    );
  });

  it("says nothing about sampling when nothing was sampled", () => {
    // Supplied == combined + set aside → the whole set was used; and an older
    // backend that doesn't report the supplied count reads exactly as before.
    expect(buildMasterSummary({
      kind: "dark", n_frames: 18, n_skipped: 2, n_supplied: 20,
    })).toBe("Built a master dark from 18 frames · 2 frames set aside.");
    expect(buildMasterSummary({ kind: "dark", n_frames: 15, n_skipped: 0 }))
      .toBe("Built a master dark from 15 frames.");
  });
});

describe("pipelineSummary", () => {
  it("summarises a scan that imported frames and auto-stacked some targets", () => {
    const { line, held } = pipelineSummary({
      scanned: 42, auto_stacked: ["M 42", "M 31"], auto_edited: 2,
    });
    expect(line).toBe("Imported 42 new frames · auto-stacked 2 targets · finished 2 into pictures.");
    expect(held).toEqual([]);
  });

  it("surfaces targets held back for more located subs (the invisible state)", () => {
    const { line, held } = pipelineSummary({
      scanned: 10, auto_stacked: [],
      auto_stack_held_thin: [
        { target: "M 42", frames: 2, min: 3 },
        { target: "NGC 7000", frames: 1, min: 3 },
      ],
    });
    expect(line).toBe("Imported 10 new frames · held 2 for more subs.");
    expect(held).toEqual([
      { target: "M 42", frames: 2, min: 3, panelDepth: 0, panels: 0 },
      { target: "NGC 7000", frames: 1, min: 3, panelDepth: 0, panels: 0 },
    ]);
  });

  it("says which targets are still receiving subs, rather than reading as nothing done", () => {
    // A beginner watching Jobs on a night of shooting would otherwise see
    // "Imported 60 new frames." and no picture, with nothing saying why.
    // "arriving" rather than "being shot": the hold fires just as readily on a
    // drop folder still copying in, which is the case the owner met (#1090),
    // and "still being shot" reads as a bug to someone shooting nothing.
    const { line, heldSettling } = pipelineSummary({
      scanned: 60, auto_stacked: [],
      auto_stack_held_settling: [
        { target: "M 42", quiet_min: 2, settle_min: 20 },
        { target: "NGC 7000", quiet_min: 0, settle_min: 20 },
      ],
    });
    expect(line).toBe("Imported 60 new frames · waiting on 2 still arriving.");
    expect(heldSettling).toEqual([
      { target: "M 42", quietMin: 2, settleMin: 20, waiting: 0, onDisk: 0 },
      { target: "NGC 7000", quietMin: 0, settleMin: 20, waiting: 0, onDisk: 0 },
    ]);
    // The settle window is what spoke here, so the line is the quiet one.
    expect(heldSettlingLine(heldSettling[0]))
      .toBe(": last sub 2 min ago — waits for 20 min of quiet.");
    expect(heldSettlingLine(heldSettling[1]))
      .toBe(": a sub arrived just now — waits for 20 min of quiet.");
  });

  it("says a folder is still copying in when that is the guard that spoke", () => {
    // The second of the two backend guards (observer #1090): the drop folder
    // holds files the library has no row for. Saying "last sub 0 min ago —
    // waits for 20 min of quiet" there would be wrong twice over — the subs are
    // hours old, and the wait is on the *copy*, not on a quiet window. Both
    // guards share one alert rather than adding a second always-on banner, so
    // this line is the only thing that tells them apart.
    const { line, heldSettling } = pipelineSummary({
      scanned: 7, auto_stacked: [],
      auto_stack_held_settling: [
        { target: "C 9", waiting: 735, on_disk: 742, folders: 1 },
      ],
    });
    expect(line).toBe("Imported 7 new frames · waiting on 1 still arriving.");
    expect(heldSettlingLine(heldSettling[0])).toBe(
      ": its folder holds 742 files, 735 of them not imported yet — it looks "
      + "like it's still copying in.");
  });

  it("stays grammatical at one file and at one waiting sub", () => {
    // "1 sub of the 10 ... haven't been imported" is the shape this phrasing
    // exists to avoid: the count goes in a clause that reads the same either way.
    expect(heldSettlingLine(
      { target: "X", quietMin: 0, settleMin: 20, waiting: 1, onDisk: 10 },
    )).toBe(": its folder holds 10 files, 1 of them not imported yet — it looks "
      + "like it's still copying in.");
    expect(heldSettlingLine(
      { target: "X", quietMin: 0, settleMin: 20, waiting: 1, onDisk: 1 },
    )).toBe(": its folder holds 1 file, 1 of them not imported yet — it looks "
      + "like it's still copying in.");
  });

  it("reads 'No new frames' and singularises one target / one picture", () => {
    expect(pipelineSummary({ scanned: 0, auto_stacked: ["M 42"], auto_edited: 1 }).line)
      .toBe("No new frames · auto-stacked 1 target · finished 1 into a picture.");
  });

  it("counts failures across both unattended passes", () => {
    expect(pipelineSummary({
      scanned: 5, auto_stacked: ["A"],
      stack_errors: { B: "boom" }, qc_errors: { C: "bad" },
    }).line).toBe("Imported 5 new frames · auto-stacked 1 target · 2 couldn't finish.");
  });

  it("carries the mosaic depth a scan measured, so the copy can tell the two holds apart", () => {
    // A mosaic held on *depth* has every sub located — its count is well past
    // the floor — so the count sentence would be nonsense there ("9 of your
    // subs located so far — needs 3").
    const { held } = pipelineSummary({
      auto_stack_held_thin: [
        { target: "M 31", frames: 9, min: 3, panel_depth: 1, panels: 9 },
      ],
    });
    expect(held).toEqual([
      { target: "M 31", frames: 9, min: 3, panelDepth: 1, panels: 9 },
    ]);
  });

  it("words a mosaic hold about its panels and a plain one about locating subs", () => {
    expect(heldForSubsLine({ target: "M 42", frames: 2, min: 3 }))
      .toBe(": 2 of your subs located so far — needs 3.");
    expect(heldForSubsLine({
      target: "M 31", frames: 9, min: 3, panelDepth: 1, panels: 9,
    })).toBe(
      ": your 9 subs are spread over 9 panels, so a typical part of the picture "
      + "has only 1 sub on it — needs 3.",
    );
    // Plural, and a panel count it can't trust degrades to the bare word.
    expect(heldForSubsLine({
      target: "M 31", frames: 8, min: 3, panelDepth: 2, panels: 0,
    })).toContain("spread over panels");
    expect(heldForSubsLine({
      target: "M 31", frames: 8, min: 3, panelDepth: 2, panels: 4,
    })).toContain("only 2 subs on it");
    // A panel with nothing readable is its own sentence, and a panel count it
    // can't trust leaves the plain one.
    expect(heldForFilesLine({
      target: "M 31", offered: 550, readable: 450, unreadable: 100,
      panels: 4, panelsMissing: 1,
    })).toBe(
      ": 100 of 550 subs couldn't be read (450 still readable), and none of the "
      + "subs on 1 of its 4 panels can be read — that part of the mosaic would "
      + "have been missing from the picture.",
    );
    expect(heldForFilesLine({
      target: "M 31", offered: 550, readable: 450, unreadable: 100,
      panels: 0, panelsMissing: 1,
    })).toBe(": 100 of 550 subs couldn't be read (450 still readable).");
  });

  it("carries a missing mosaic panel through the scan summary", () => {
    const { heldFiles } = pipelineSummary({
      auto_stack_held_unreadable: [
        { target: "M 31", offered: 550, readable: 450, unreadable: 100,
          prior_best: 400, panels_missing: 1, panels: 4 },
      ],
    });
    expect(heldFiles[0]).toMatchObject({ panelsMissing: 1, panels: 4, panelDepth: 0 });
  });

  it("says a mosaic panel left with a few readable subs would have been grainier", () => {
    expect(heldForFilesLine({
      target: "M 31", offered: 2310, readable: 1660, unreadable: 650,
      panels: 4, panelsThinned: 1,
    })).toBe(
      ": 650 of 2310 subs couldn't be read (1660 still readable), and fewer than "
      + "half of the subs on 1 of its 4 panels can be read — that part of the "
      + "mosaic would have been much grainier than in the picture.",
    );
    // A missing panel is the stronger fact and keeps its own sentence.
    expect(heldForFilesLine({
      target: "M 31", offered: 550, readable: 450, unreadable: 100,
      panels: 4, panelsMissing: 1, panelsThinned: 1,
    })).toContain("would have been missing");
    const { heldFiles } = pipelineSummary({
      auto_stack_held_unreadable: [
        { target: "M 31", offered: 2310, readable: 1660, unreadable: 650,
          prior_best: 1410, panels_missing: 0, panels_thinned: 1, panels: 4 },
      ],
    });
    expect(heldFiles[0]).toMatchObject({ panelsThinned: 1, panelsMissing: 0, panels: 4 });
  });

  it("words a missing-files hold about the panels when the mosaic is the reason", () => {
    // The readable count can clear every floor in the chain while those subs lie
    // one deep across the panels — so on a mosaic the count is not the story.
    expect(heldForFilesLine({
      target: "M 42", offered: 787, readable: 271, unreadable: 516,
    })).toBe(": 516 of 787 subs couldn't be read (271 still readable).");
    expect(heldForFilesLine({
      target: "M 31", offered: 48, readable: 12, unreadable: 36,
      panelDepth: 1, panels: 12,
    })).toBe(
      ": 36 of 48 subs couldn't be read (12 still readable), and those are "
      + "spread over 12 panels — a typical part of the picture would have only "
      + "1 sub on it.",
    );
    // Plural, and a panel count it can't trust degrades to the bare word.
    expect(heldForFilesLine({
      target: "M 31", offered: 48, readable: 12, unreadable: 36,
      panelDepth: 2, panels: 0,
    })).toContain("spread over panels");
    expect(heldForFilesLine({
      target: "M 31", offered: 48, readable: 12, unreadable: 36,
      panelDepth: 2, panels: 4,
    })).toContain("only 2 subs on it");
  });

  it("tolerates a bare/empty summary and malformed held entries", () => {
    expect(pipelineSummary({}).line).toBe("No new frames.");
    const { held } = pipelineSummary({ auto_stack_held_thin: [null, "junk", { target: "X" }] });
    expect(held).toEqual([{ target: "X", frames: 0, min: 0, panelDepth: 0, panels: 0 }]);
  });

  it("surfaces targets held back because their subs aren't on disk", () => {
    // The walk-away path used to stack whatever it could read and publish the
    // thinner result silently — the owner's "my images turned out worse". Now
    // it holds off, and this is where a scan says so.
    const { line, heldFiles } = pipelineSummary({
      scanned: 0, auto_stacked: [],
      auto_stack_held_unreadable: [
        { target: "M 42", offered: 787, readable: 271, unreadable: 516,
          prior_best: 787, reason: "that would be a thinner stack…" },
      ],
    });
    expect(line).toBe("No new frames · held 1 — some subs aren't on disk.");
    expect(heldFiles).toEqual([
      { target: "M 42", offered: 787, readable: 271, unreadable: 516,
        panelDepth: 0, panels: 0, panelsMissing: 0, panelsThinned: 0 },
    ]);
  });

  it("tolerates malformed unreadable-hold entries", () => {
    const { heldFiles } = pipelineSummary({
      auto_stack_held_unreadable: [null, "junk", { target: "X" }],
    });
    expect(heldFiles).toEqual([
      { target: "X", offered: 0, readable: 0, unreadable: 0,
        panelDepth: 0, panels: 0, panelsMissing: 0, panelsThinned: 0 },
    ]);
  });

  it("says when a thin picture was re-made from the full set", () => {
    // The heal only fires when the same target already made a better picture
    // and every sub is readable again, so the scan re-stacked it once. Saying
    // so is what stops "why did it stack again with no new subs?".
    const { line, healed } = pipelineSummary({
      scanned: 0, auto_stacked: ["M 42"],
      auto_stack_healed: [{ target: "M 42", frames: 787, newest: 271, best: 787 }],
    });
    expect(line).toBe(
      "No new frames · auto-stacked 1 target · re-made 1 picture that came out thin.",
    );
    expect(healed).toEqual([
      { target: "M 42", frames: 787, newest: 271, best: 787 },
    ]);
  });

  it("tolerates malformed heal entries and says nothing when there are none", () => {
    expect(pipelineSummary({ auto_stack_healed: [null, "junk", { target: "X" }] }).healed)
      .toEqual([{ target: "X", frames: 0, newest: 0, best: 0 }]);
    const { line, healed } = pipelineSummary({ scanned: 3, auto_stacked: [] });
    expect(healed).toEqual([]);
    expect(line).not.toMatch(/came out thin/);
  });
});

describe("starMatchedNote", () => {
  it("says how much of the depth came from star-matched subs", () => {
    expect(starMatchedNote(6, 8)).toBe(
      "6 subs of the 8 in this picture were lined up by recognising their stars, "
      + "because the app couldn't read the sky in them — so their position comes "
      + "from a sub it could read, not from the sky itself.",
    );
  });

  it("singularises one", () => {
    expect(starMatchedNote(1, 3)).toBe(
      "1 sub of the 3 in this picture was lined up by recognising its stars, "
      + "because the app couldn't read the sky in it — so its position comes from "
      + "a sub it could read, not from the sky itself.",
    );
  });

  it("stays silent on every ordinary run", () => {
    // The option is off by default, so this is the case that matters most.
    expect(starMatchedNote(0, 40)).toBeNull();
    expect(starMatchedNote(undefined, 40)).toBeNull();
    expect(starMatchedNote(null, 40)).toBeNull();
    expect(starMatchedNote("lots", 40)).toBeNull();
    expect(starMatchedNote(-3, 40)).toBeNull();
  });

  it("never prints a count larger than the picture it describes", () => {
    // A garbled or older result must not produce "9 subs of the 2".
    expect(starMatchedNote(9, 2)).toContain("9 subs of the 9");
    expect(starMatchedNote(4, undefined)).toContain("4 subs of the 4");
  });
});

describe("bootstrapRescueNote", () => {
  it("reads the single-target job's own propagated count", () => {
    expect(bootstrapRescuedCount({ bootstrap_engaged: true, bootstrap_propagated: 12 }))
      .toBe(12);
    expect(bootstrapRescueNote({ bootstrap_propagated: 12 })).toBe(
      "Located 12 more subs by combining your un-located frames into a deeper "
      + "image — they're in your stack now.",
    );
  });

  it("sums the scan's per-target map", () => {
    expect(bootstrapRescuedCount({ bootstrap_rescued: { "M 42": 8, "NGC 7000": 3 } }))
      .toBe(11);
    expect(bootstrapRescueNote({ bootstrap_rescued: { "M 42": 8, "NGC 7000": 3 } }))
      ?.toContain("Located 11 more subs");
  });

  it("singularises one rescued sub", () => {
    expect(bootstrapRescueNote({ bootstrap_propagated: 1 })).toBe(
      "Located 1 more sub by combining your un-located frames into a deeper "
      + "image — it's in your stack now.",
    );
  });

  it("stays silent when the bootstrap never engaged or rescued nothing", () => {
    expect(bootstrapRescueNote({})).toBeNull();
    expect(bootstrapRescueNote({ bootstrap_engaged: true, bootstrap_propagated: 0 }))
      .toBeNull();
    expect(bootstrapRescueNote({ bootstrap_rescued: {} })).toBeNull();
  });

  it("tolerates junk values rather than printing NaN", () => {
    expect(bootstrapRescuedCount({ bootstrap_propagated: "lots" })).toBe(0);
    expect(bootstrapRescuedCount({ bootstrap_rescued: "nope" })).toBe(0);
    expect(bootstrapRescuedCount({ bootstrap_rescued: { "M 42": "x", "M 31": 2 } }))
      .toBe(2);
  });

  it("credits star-pattern matching when that is what located them", () => {
    expect(bootstrapStarMatchedCount({ bootstrap_star_matched: 9 })).toBe(9);
    expect(bootstrapRescueNote(
      { bootstrap_propagated: 9, bootstrap_star_matched: 9 },
    )).toBe(
      "Located 9 more subs by matching their star patterns to a sub the app "
      + "could already place — they're in your stack now.",
    );
    expect(bootstrapRescueNote(
      { bootstrap_propagated: 1, bootstrap_star_matched: 1 },
    )).toBe(
      "Located 1 more sub by matching its star pattern to a sub the app could "
      + "already place — it's in your stack now.",
    );
  });

  it("says which part of a mixed rescue the star patterns did", () => {
    expect(bootstrapRescueNote(
      { bootstrap_propagated: 12, bootstrap_star_matched: 5 },
    )).toBe(
      "Located 12 more subs by combining your un-located frames into a deeper "
      + "image (5 of them by matching star patterns, for the part of the night "
      + "the sky had turned) — they're in your stack now.",
    );
  });

  it("never claims more star matches than subs, or prints NaN for junk", () => {
    expect(bootstrapStarMatchedCount({})).toBe(0);
    expect(bootstrapStarMatchedCount({ bootstrap_star_matched: "many" })).toBe(0);
    expect(bootstrapStarMatchedCount({ bootstrap_star_matched: -4 })).toBe(0);
    // A count larger than the rescue itself (an older engine, a garbled result)
    // must not produce a sentence that contradicts its own first number.
    expect(bootstrapRescueNote(
      { bootstrap_propagated: 3, bootstrap_star_matched: 99 },
    )).toBe(
      "Located 3 more subs by matching their star patterns to a sub the app "
      + "could already place — they're in your stack now.",
    );
  });
});

describe("rescueUnsolvedNote", () => {
  it("says nothing when the rescue worked — that line is bootstrapRescueNote's", () => {
    // Two surfaces must not congratulate the user in two different voices.
    expect(rescueUnsolvedNote({ bootstrap_propagated: 6 })).toBeNull();
  });

  it("explains a stand-down in the user's terms, not the engine's", () => {
    expect(rescueUnsolvedNote({ bootstrap_reason: "enough subs already solved" }))
      ?.toContain("already located in the sky");
    expect(rescueUnsolvedNote({ bootstrap_reason: "too few unsolved subs to bootstrap" }))
      ?.toContain("Shoot more of this target");
    expect(rescueUnsolvedNote({ bootstrap_reason: "too few readable subs to integrate" }))
      ?.toContain("drive holding them is connected");
    expect(rescueUnsolvedNote({
      bootstrap_reason: "too few subs registered to a common frame",
    })).toContain("aren't all pointing at the same thing");
  });

  it("never leaves a finished job silent, whatever reason the engine gave", () => {
    // A job the user pressed a button for must always say what came of it — so
    // an unrecognised (or missing) reason still gets an honest sentence.
    for (const r of [
      {},
      { bootstrap_reason: "deep image did not solve" },
      { bootstrap_reason: "a reason nobody has written yet" },
      { bootstrap_engaged: true, bootstrap_propagated: 0 },
    ]) {
      expect(rescueUnsolvedNote(r)).toBeTruthy();
    }
    expect(rescueUnsolvedNote({ bootstrap_reason: "deep image did not solve" }))
      ?.toContain("nothing was lost");
  });
});

describe("qcSolveSummary", () => {
  it("states what the job checked and what it located", () => {
    expect(qcSolveSummary({
      qc_total: 42, qc_done: 42, solve_total: 42, solve_done: 42, solve_ok: 40,
    })).toBe("Checked 42 subs. Located 40 of 42 in the sky — 2 couldn't be placed.");
  });

  it("celebrates a clean sweep", () => {
    expect(qcSolveSummary({
      qc_total: 12, qc_done: 12, solve_total: 12, solve_done: 12, solve_ok: 12,
    })).toBe("Checked 12 subs. Located all 12 of them in the sky.");
  });

  it("never passes off 'attempted' as 'located'", () => {
    // solve_done reaches solve_total even when every solve failed — the honest
    // figure is solve_ok, and this is the case the whole helper exists for.
    expect(qcSolveSummary({
      qc_total: 30, qc_done: 30, solve_total: 30, solve_done: 30, solve_ok: 0,
    })).toBe("Checked 30 subs. None of the 30 could be placed in the sky.");
  });

  it("omits the located clause entirely on an older backend with no solve_ok", () => {
    expect(qcSolveSummary({
      qc_total: 8, qc_done: 8, solve_total: 8, solve_done: 8,
    })).toBe("Checked 8 subs.");
  });

  it("says so when there was nothing left to do", () => {
    expect(qcSolveSummary({
      qc_total: 0, qc_done: 0, solve_total: 0, solve_done: 0, solve_ok: 0,
    })).toBe("Everything was already checked and located — nothing new to do.");
  });

  it("singularises one sub", () => {
    expect(qcSolveSummary({ qc_total: 1, solve_total: 1, solve_ok: 1 }))
      .toBe("Checked 1 sub. Located it in the sky.");
    expect(qcSolveSummary({ qc_total: 1, solve_total: 1, solve_ok: 0 }))
      .toBe("Checked 1 sub. It couldn't be placed in the sky.");
  });

  it("stays null on a result that carries none of the counts", () => {
    expect(qcSolveSummary({})).toBeNull();
    expect(qcSolveSummary({ qc_total: "lots" })).toBeNull();
  });
});

describe("qcSolveNudge", () => {
  it("points at the deep-image rescue when most subs couldn't be placed", () => {
    expect(qcSolveNudge({ solve_total: 40, solve_ok: 3 }))
      ?.toContain("Rescue faint fields with a deep-image solve");
  });

  it("describes the rescue rather than telling you to press something", () => {
    // Both ways in are rendered under this sentence and one of them self-hides
    // on a target where the rescue would stand down, so an imperative could end
    // up pointing at nothing. The sentence has to read correctly either way.
    const nudge = qcSolveNudge({ solve_total: 40, solve_ok: 3 }) ?? "";
    expect(nudge).toContain("one deeper image");
    expect(nudge).toContain("on request");
    expect(nudge).not.toMatch(/below|press|click|button/i);
  });

  it("doesn't lecture over a couple of stragglers on a good night", () => {
    expect(qcSolveNudge({ solve_total: 40, solve_ok: 38 })).toBeNull();
    expect(qcSolveNudge({ solve_total: 40, solve_ok: 40 })).toBeNull();
  });

  it("stays quiet when the bootstrap already rescued them", () => {
    expect(qcSolveNudge({
      solve_total: 40, solve_ok: 3, bootstrap_propagated: 35,
    })).toBeNull();
  });

  it("stays quiet with nothing to judge", () => {
    expect(qcSolveNudge({})).toBeNull();
    expect(qcSolveNudge({ solve_total: 40 })).toBeNull();  // older backend
  });
});

describe("autoRegradedBackNote", () => {
  it("reads the single-target job's own count", () => {
    expect(autoRegradedBackCount({ auto_regraded_back: 3 })).toBe(3);
    expect(autoRegradedBackNote({ auto_regraded_back: 3 })).toBe(
      "Put 3 subs back: with more of your night to compare against, they're "
      + "no longer outliers.",
    );
  });

  it("sums the scan's per-target map", () => {
    expect(autoRegradedBackCount({ auto_regraded_back: { "M 42": 2, "M 31": 4 } }))
      .toBe(6);
    expect(autoRegradedBackNote({ auto_regraded_back: { "M 42": 2, "M 31": 4 } }))
      ?.toContain("Put 6 subs back");
  });

  it("singularises one restored sub", () => {
    expect(autoRegradedBackNote({ auto_regraded_back: 1 })).toBe(
      "Put 1 sub back: with more of your night to compare against, it's "
      + "no longer an outlier.",
    );
  });

  it("stays silent when auto-grade gave nothing back", () => {
    expect(autoRegradedBackNote({})).toBeNull();
    expect(autoRegradedBackNote({ auto_regraded_back: 0 })).toBeNull();
    expect(autoRegradedBackNote({ auto_regraded_back: {} })).toBeNull();
    // An older backend that only reports rejections says nothing either.
    expect(autoRegradedBackNote({ auto_graded: 4 })).toBeNull();
  });

  it("tolerates junk values rather than printing NaN", () => {
    expect(autoRegradedBackCount({ auto_regraded_back: "some" })).toBe(0);
    expect(autoRegradedBackCount({ auto_regraded_back: { "M 42": "x", "M 31": 2 } }))
      .toBe(2);
  });
});

describe("JobsView pipeline result actions", () => {
  function renderJobsRouted() {
    const qc = new QueryClient();
    return render(
      <MantineProvider>
        <Notifications />
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <JobsView />
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
  }

  it("renders the held-for-more-subs alert with a link to the waiting target", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-1", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 12, auto_stacked: [],
          auto_stack_held_thin: [{ target: "M 42", frames: 2, min: 3 }],
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Imported 12 new frames · held 1 for more subs.",
    )).toBeInTheDocument();
    expect(screen.getByText("Waiting for more of your subs to be located")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "M 42" });
    expect(link).toHaveAttribute("href", "/targets/M 42");
  });

  it("renders the subs-not-on-disk alert with the real numbers", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-1u", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 0, auto_stacked: [],
          auto_stack_held_unreadable: [
            { target: "M 42", offered: 787, readable: 271, unreadable: 516 },
          ],
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Some of your subs aren't on disk right now",
    )).toBeInTheDocument();
    expect(screen.getByText(
      /516 of 787 subs couldn't be read \(271 still readable\)\./,
    )).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "M 42" }))
      .toHaveAttribute("href", "/targets/M 42");
  });

  it("renders the re-made-a-thin-picture alert with the real numbers", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-1h", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 0, auto_stacked: ["M 42"],
          auto_stack_healed: [
            { target: "M 42", frames: 787, newest: 271, best: 787 },
          ],
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Re-made a picture that had come out thin",
    )).toBeInTheDocument();
    expect(screen.getByText(
      /last picture used 271 subs, this one used all 787 \(its best before was 787\)\./,
    )).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "M 42" }))
      .toHaveAttribute("href", "/targets/M 42");
  });

  // ⭐ declutter slice 5: a scan that trips every note used to stack six coloured
  // boxes on one row. They now share a notice board — the two problems lead,
  // the rest fold behind "N more notes", and nothing is removed.
  it("folds a scan's notes onto one board, problems first, nothing removed", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-all", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 60, auto_stacked: ["M 42"],
          unreadable_targets: [{ target: "M 31", safe: "M_31", n: 2, examples: ["a.fit"] }],
          auto_stack_held_thin: [{ target: "NGC 7000", frames: 2, min: 3 }],
          auto_stack_held_unreadable: [
            { target: "M 42", offered: 787, readable: 271, unreadable: 516 },
          ],
          auto_stack_held_settling: [{ target: "C 9", waiting: 7, on_disk: 40, folders: 1 }],
          auto_stack_healed: [{ target: "M 81", frames: 787, newest: 271, best: 787 }],
        },
      }),
    ]);
    renderJobsRouted();
    const board = await screen.findByTestId("scan-result-notes");
    const order = Array.from(board.querySelectorAll("[data-notice]"))
      .map((el) => el.getAttribute("data-notice"));
    expect(order).toEqual(
      ["unreadable-subs", "held-files", "held-thin", "held-settling", "healed"]);
    const shown = (key: string) =>
      (board.querySelector(`[data-notice="${key}"]`)!.parentElement as HTMLElement)
        .style.display !== "none";
    await waitFor(() => expect(screen.getByText("3 more notes")).toBeInTheDocument());
    expect(order.map((k) => shown(k!))).toEqual([true, true, false, false, false]);
    expect(board.querySelectorAll(".mantine-Alert-root")).toHaveLength(5);
    fireEvent.click(screen.getByText("3 more notes"));
    expect(order.map((k) => shown(k!))).toEqual([true, true, true, true, true]);
    expect(screen.getByText("Re-made a picture that had come out thin")).toBeVisible();
  });

  it("credits the stack-then-solve rescue on a finished scan", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-2", kind: "pipeline", target: null, state: "done",
        result: { scanned: 40, auto_stacked: ["M 42"], bootstrap_rescued: { "M 42": 12 } },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Located 12 more subs by combining your un-located frames into a deeper "
      + "image — they're in your stack now.",
    )).toBeInTheDocument();
  });

  it("says when auto-grade handed subs back on a finished scan", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-3", kind: "pipeline", target: null, state: "done",
        result: { scanned: 40, auto_regraded_back: { "M 42": 3 } },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Put 3 subs back: with more of your night to compare against, they're "
      + "no longer outliers.",
    )).toBeInTheDocument();
  });

  it("credits the rescue on a Check & locate job that otherwise says nothing", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "qs-1", kind: "qc_solve", target: "M 42", state: "done",
        result: { qc_done: 40, bootstrap_engaged: true, bootstrap_propagated: 12 },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(/Located 12 more subs/)).toBeInTheDocument();
  });

  it("says nothing about a rescue on a Check & locate job the bootstrap didn't touch", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "qs-2", kind: "qc_solve", target: "M 42", state: "done",
        result: { qc_done: 40, solve_done: 40 },
      }),
    ]);
    renderJobsRouted();
    await screen.findByText("M 42");
    expect(screen.queryByText(/Located .* more sub/)).not.toBeInTheDocument();
  });

  it("gives a Check & locate job a real outcome instead of a bare 'done'", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "qs-3", kind: "qc_solve", target: "M 42", state: "done",
        result: {
          qc_total: 42, qc_done: 42, solve_total: 42, solve_done: 42, solve_ok: 40,
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Checked 42 subs. Located 40 of 42 in the sky — 2 couldn't be placed.",
    )).toBeInTheDocument();
    // Two stragglers out of 42 is a normal night — no lecture.
    expect(screen.queryByText(/Rescue faint fields/)).not.toBeInTheDocument();
  });

  it("nudges the deep-image rescue when a star-poor field mostly failed", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "qs-4", kind: "qc_solve", target: "M 42", state: "done",
        result: {
          qc_total: 40, qc_done: 40, solve_total: 40, solve_done: 40, solve_ok: 2,
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Checked 40 subs. Located 2 of 40 in the sky — 38 couldn't be placed.",
    )).toBeInTheDocument();
    expect(screen.getByText(/Rescue faint fields with a deep-image solve/))
      .toBeInTheDocument();
    // ...and the switch it names is a tap away, not a hunt.
    expect(screen.getByRole("link", { name: /Plate solving/ }))
      .toHaveAttribute("href", "/settings/plate-solving");
  });

  it("adds no Settings link to a job that needs no setting changed", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "qs-5", kind: "qc_solve", target: "M 42", state: "done",
        result: {
          qc_total: 42, qc_done: 42, solve_total: 42, solve_done: 42, solve_ok: 40,
        },
      }),
    ]);
    renderJobsRouted();
    await screen.findByText(/Checked 42 subs/);
    expect(screen.queryByRole("link", { name: /Plate solving/ })).not.toBeInTheDocument();
  });
});

describe("JobsView build_master result actions", () => {
  function renderJobsRouted() {
    const qc = new QueryClient();
    return render(
      <MantineProvider>
        <Notifications />
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <JobsView />
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
  }

  it("shows the plain-language build outcome with skip accounting and a masters link", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "bm-1", kind: "build_master", state: "done",
        result: {
          id: 1, name: "My Dark", kind: "dark", n_frames: 15,
          n_skipped: 2, skipped_buckets: { "wrong size": 2 },
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "Built a master dark from 15 frames · 2 frames set aside (2 wrong size).",
    )).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "View masters" });
    expect(link).toHaveAttribute("href", "/calibration");
  });

  it("says so at once when the darks straddled two nights", async () => {
    // Nothing was set aside, so the summary line reports a clean build — the
    // one case the frame counts structurally cannot reach.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "bm-3", kind: "build_master", state: "done",
        result: {
          id: 3, name: "Two nights", kind: "dark", n_frames: 6, n_skipped: 0,
          sensor_temp_min_c: -10, sensor_temp_max_c: 15,
          temp_note: {
            severity: "warn",
            message: "This master dark mixes frames shot between -10°C and "
              + "15°C — 25°C apart.",
          },
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(/Built a master dark from 6 frames\./))
      .toBeInTheDocument();
    expect(await screen.findByText(/mixes frames shot between -10°C and 15°C/))
      .toBeInTheDocument();
  });

  it("says so at once when the frames say they are the wrong kind", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "bm-2", kind: "build_master", state: "done",
        result: {
          id: 2, name: "Oops", kind: "dark", n_frames: 40, n_skipped: 0,
          header_kinds: { light: 40 },
          header_note: {
            severity: "warn",
            message: "Every frame here says something else: 40 say they are "
              + "light frames (your subs).",
          },
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(/40 say they are light frames \(your subs\)/))
      .toBeInTheDocument();
  });
});

describe("jobHeaderNote", () => {
  it("passes a well-formed server note through", () => {
    expect(jobHeaderNote({ header_note: { severity: "warn", message: "nope" } }))
      .toEqual({ severity: "warn", message: "nope" });
    expect(jobHeaderNote({ header_note: { severity: "ok", message: "fine" } }))
      .toEqual({ severity: "ok", message: "fine" });
  });

  it("is null when there is nothing to say — the common case", () => {
    // A camera that doesn't write IMAGETYP, and every older job result.
    expect(jobHeaderNote({})).toBeNull();
    expect(jobHeaderNote({ header_note: null })).toBeNull();
    expect(jobHeaderNote({ header_note: { severity: "warn" } })).toBeNull();
    expect(jobHeaderNote({ header_note: { severity: "warn", message: "" } })).toBeNull();
    expect(jobHeaderNote({ header_note: "warn" })).toBeNull();
  });

  it("never invents a warning out of an unexpected severity", () => {
    expect(jobHeaderNote({ header_note: { severity: "boom", message: "x" } }))
      .toEqual({ severity: "ok", message: "x" });
  });
});

describe("jobTempNote", () => {
  it("passes the server's blended-dark sentence through", () => {
    expect(jobTempNote({
      temp_note: { severity: "warn", message: "This master dark mixes frames…" },
    })).toEqual({ severity: "warn", message: "This master dark mixes frames…" });
  });

  it("is null when there is nothing to say — the common case", () => {
    // A one-night dark folder, every flat and bias, a camera that writes no
    // CCD-TEMP, and every build made before the range was recorded.
    expect(jobTempNote({})).toBeNull();
    expect(jobTempNote({ temp_note: null })).toBeNull();
    expect(jobTempNote({ temp_note: { severity: "warn" } })).toBeNull();
    expect(jobTempNote({ temp_note: { severity: "warn", message: "" } })).toBeNull();
    expect(jobTempNote({ temp_note: "warn" })).toBeNull();
  });

  it("reads its own key, never the other note's", () => {
    // The two notes answer different questions about one build and both can
    // fire at once; neither may stand in for the other.
    expect(jobTempNote({ header_note: { severity: "warn", message: "x" } }))
      .toBeNull();
    expect(jobHeaderNote({ temp_note: { severity: "warn", message: "x" } }))
      .toBeNull();
  });
});

describe("JobRow time-left estimate", () => {
  function renderRow(job: Job, eta?: string | null) {
    return render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow job={job} onCancel={() => {}} eta={eta} />
        </MemoryRouter>
      </MantineProvider>,
    );
  }

  it("shows the per-step estimate next to a running step's count", () => {
    renderRow(mkJob({ state: "running", phase: "aligning", done: 40, total: 100 }), "~2 min left");
    expect(screen.getByText(/aligning 40\/100 · ~2 min left/)).toBeInTheDocument();
  });

  it("omits the estimate when none is available yet", () => {
    renderRow(mkJob({ state: "running", phase: "aligning", done: 0, total: 100 }), null);
    expect(screen.queryByText(/left/)).not.toBeInTheDocument();
  });

  it("never shows an estimate on a queued (not-yet-started) job", () => {
    // A stale eta must not leak onto a job that isn't running.
    renderRow(mkJob({ state: "queued", phase: "", done: 0, total: 0 }), "~5 min left");
    expect(screen.queryByText(/left/)).not.toBeInTheDocument();
  });
});

describe("jobProgressText", () => {
  const base = { done: 0, total: 0, started_utc: null, finished_utc: null };

  it("says a finished job is done, and how long it took, not its last raw step", () => {
    // The audit's row: a done stack still read "stack:Saving 1/1".
    expect(jobProgressText({ ...base, state: "done", phase: "stack:Saving", done: 1, total: 1,
      started_utc: "2026-12-01T20:00:00Z", finished_utc: "2026-12-01T20:42:10Z" })).toBe("Done in 42 min");
    expect(jobProgressText({ ...base, state: "done", phase: "stack:Saving", done: 1, total: 1 })).toBe("Done");
    expect(jobProgressText({ ...base, state: "done", phase: "",
      started_utc: "2026-12-01T20:00:00Z", finished_utc: "2026-12-02T15:00:00Z" })).toBe("Done in 19 h");
  });

  it("shows a running step without the engine's kind prefix", () => {
    expect(jobProgressText({ ...base, state: "running", phase: "stack:Aligning", done: 3, total: 10 }))
      .toBe("Aligning 3/10");
    expect(jobProgressText({ ...base, state: "running", phase: "aligning", done: 40, total: 100 }))
      .toBe("aligning 40/100");
    expect(jobProgressText({ ...base, state: "queued", phase: "" })).toBe("");
  });

  it("says where a stopped job stopped", () => {
    expect(jobProgressText({ ...base, state: "cancelled", phase: "stack:Rejecting", done: 5, total: 9 }))
      .toBe("Stopped during “Rejecting”");
    expect(jobProgressText({ ...base, state: "error", phase: "" })).toBe("");
  });

  it("puts the plain line on a finished row", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({ state: "done", phase: "stack:Saving", done: 1, total: 1 })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.queryByText(/stack:Saving/)).toBeNull();
    expect(screen.getByText("Done")).toBeTruthy();
  });
});

describe("jobKindLabel", () => {
  it("translates every known engine job kind to plain language", () => {
    expect(jobKindLabel("pipeline")).toBe("Importing & processing new frames");
    expect(jobKindLabel("qc_solve")).toBe("Quality check & plate-solve");
    expect(jobKindLabel("rescue_unsolved")).toBe("Locating your un-located subs together");
    expect(jobKindLabel("finish_unedited_pictures")).toBe("Finishing your unedited pictures with Auto");
    expect(jobKindLabel("unedited_preview_trim")).toBe("Trimming the ragged border off your older pictures");
    expect(jobKindLabel("process_target")).toBe("Processing target (check, solve & stack)");
    expect(jobKindLabel("stack")).toBe("Stacking");
    expect(jobKindLabel("reprocess_all")).toBe("Reprocessing all targets");
    expect(jobKindLabel("editor_png")).toBe("Rendering full-resolution PNG");
    expect(jobKindLabel("editor_export")).toBe("Exporting edited image");
    expect(jobKindLabel("editor_batch")).toBe("Batch export");
    // The editor's Share and Print buttons each run a job; both showed their raw
    // snake_case id on the Jobs page and in the "Notify me when done" ping.
    expect(jobKindLabel("editor_share")).toBe("Making a picture to share");
    expect(jobKindLabel("editor_print")).toBe("Making a print file");
    expect(jobKindLabel("build_master")).toBe("Building calibration master");
    expect(jobKindLabel("channel_combine")).toBe("Channel combine");
    expect(jobKindLabel("pictures_archive")).toBe("Preparing your full-size pictures");
  });
  it("falls back to the raw kind for an unknown job type", () => {
    expect(jobKindLabel("some_future_kind")).toBe("some_future_kind");
  });
});

// The note webapp/jobs.py::_recover_interrupted leaves on a job a restart cut off.
const RESTART_NOTE =
  "Container restarted while this job was running — likely an out-of-memory "
  + "kill (very large mosaic stacks can exhaust RAM) or a manual redeploy. "
  + "The job was not completed; re-queue it. If it's a big stack that keeps "
  + "crashing, reject bad plate-solve frames or lower the frame count, and see "
  + "the Logs page for the last lines before the restart.";

describe("friendlyJobError", () => {
  it("reads a restart as a restart, not as 'nothing plate-solved'", () => {
    // The note advises rejecting bad "plate-solve frames"; matched by text (an
    // older backend sends no kind) it used to come back as no_solved_frames.
    for (const kind of [undefined, "restarted"]) {
      const r = friendlyJobError(RESTART_NOTE, kind);
      expect(r.message).toMatch(/restarted while this was running/);
      expect(r.message).not.toMatch(/plate-solved/);
      expect(r.action?.href).toBe("/logs");
    }
  });

  it("says a queued job a restart caught never ran", () => {
    const note = "The app restarted before this job started, so it never ran and "
      + "nothing was changed. Run it again.";
    for (const kind of [undefined, "not_started"]) {
      const r = friendlyJobError(note, kind);
      expect(r.message).toMatch(/never ran and nothing was changed/);
      expect(r.next).toBe("Run it again.");
    }
  });

  it("translates the memory-budget refusal", () => {
    const r = friendlyJobError("MemoryError: stack output canvas needs ~7 GB of working memory");
    expect(r.message).toMatch(/more memory than the budget allows/);
    expect(r.next).toMatch(/drizzle scale/);
    // "raise the memory limit in Settings" names one of seven sections; carry
    // the way there rather than leaving the reader to find it.
    expect(r.action?.href).toBe("/settings/stacking");
  });

  it("offers no Settings link for an error that doesn't send you there", () => {
    expect(friendlyJobError("OSError: disk is full").action).toBeUndefined();
    expect(friendlyJobError("ValueError: no frames could be aligned").action).toBeUndefined();
  });
  it("translates 'nothing plate-solved to stack'", () => {
    expect(friendlyJobError("ValueError: no accepted, plate-solved frames to stack").message)
      .toMatch(/no accepted, plate-solved frames/);
    expect(friendlyJobError(
      "ValueError: No accepted frames are plate-solved yet. Run Plate Solve first.").next)
      .toMatch(/Quality check & plate-solve/);
  });
  it("reads a too-big mosaic canvas as itself, not as 'nothing plate-solved'", () => {
    // Both of the engine's refusals (seestack/stack/mosaic.py) blame bad
    // plate-solves; the plate-solve match used to win and told the owner of a
    // solved mosaic to run plate-solve first.
    const area = "ValueError: mosaic canvas would be 9000×21000 px (189 MP), exceeding the "
      + "150 MP memory budget. This usually means bad plate-solves are inflating the "
      + "field (a small object shouldn't need a huge canvas) — open the Frames table, "
      + "reject the frames whose centre is far from the rest, then re-stack. To allow a "
      + "genuinely large mosaic, raise ASTROSTACK_MAX_CANVAS_MEGAPIXELS.";
    const side = "mosaic canvas would be 17000×900 px, exceeding the 16000 px limit, even "
      + "after dropping outliers. Several frames likely have a bad plate-solve. Open the "
      + "target's Frames table, sort by RA/Dec, and reject the ones whose centre is far "
      + "from the rest (or re-solve them).";
    // undefined: an older backend; canvas_too_large: this one; no_solved_frames:
    // the kind a build before this one stamped on the same text, still on record.
    for (const raw of [area, side]) {
      for (const kind of [undefined, "canvas_too_large", "no_solved_frames"]) {
        const r = friendlyJobError(raw, kind);
        expect(r.message).toMatch(/mosaic came out far too big/);
        expect(r.message).not.toMatch(/no accepted, plate-solved/);
        expect(r.next).toMatch(/Frames table/);
        expect(r.next).toMatch(/ASTROSTACK_MAX_CANVAS_MEGAPIXELS/);
      }
    }
    // The genuine refusal is untouched.
    expect(friendlyJobError("whatever", "no_solved_frames").message)
      .toMatch(/no accepted, plate-solved frames/);
  });
  it("translates an empty-alignment failure", () => {
    expect(friendlyJobError("ValueError: no frames could be aligned").message)
      .toMatch(/None of the frames could be aligned/);
    expect(friendlyJobError("ValueError: drizzle: no usable frames").message)
      .toMatch(/None of the frames could be aligned/);
  });
  it("translates a missing-WCS reference failure", () => {
    expect(friendlyJobError("ValueError: reference frame is missing WCS or dimensions").message)
      .toMatch(/reference frame isn/);
  });
  it("translates a Build-master empty-folder failure", () => {
    const r = friendlyJobError("FileNotFoundError: No FITS files found in /mnt/darks");
    expect(r.message).toMatch(/No FITS frames were found/);
    expect(r.next).toMatch(/calibration frames/);
    // Also reachable via the canonical kind.
    expect(friendlyJobError("whatever", "no_fits_in_folder").message)
      .toMatch(/No FITS frames were found/);
  });
  it("translates a full disk, by kind and by the OS's own wording", () => {
    const raw = "OSError: [Errno 28] No space left on device: '/data/targets/M_42/master.fits'";
    const r = friendlyJobError(raw, "disk_full");
    expect(r.message).toMatch(/ran out of space/);
    expect(r.next).toMatch(/Storage page/);
    expect(r.action?.href).toBe("/storage");
    // Older backend (no kind) and the unattended path (text only).
    expect(friendlyJobError(raw).message).toMatch(/ran out of space/);
    expect(friendlyJobError("OSError: [Errno 122] Disk quota exceeded: '/data/x'").message)
      .toMatch(/ran out of space/);
  });
  it("translates a permission refusal without sending you to Settings", () => {
    const raw = "PermissionError: [Errno 13] Permission denied: '/data/targets/M_42'";
    const r = friendlyJobError(raw, "no_permission");
    expect(r.message).toMatch(/wasn't allowed to open or save a file/);
    expect(r.next).toMatch(/permissions/);
    expect(r.action).toBeUndefined();
    expect(friendlyJobError(raw).message).toMatch(/wasn't allowed/);
    expect(friendlyJobError("OSError: [Errno 30] Read-only file system: '/data'").message)
      .toMatch(/wasn't allowed/);
  });
  it("returns the raw text verbatim for anything unrecognised", () => {
    expect(friendlyJobError("OSError: disk is full")).toEqual({ message: "OSError: disk is full" });
  });
  it("prefers the backend's canonical error_kind over string matching", () => {
    // Even when the raw text is unrecognisable (e.g. reworded upstream), a known
    // kind still yields the plain-language message — reword-proof.
    const r = friendlyJobError("SomeReworded: allocation exceeded", "memory_budget");
    expect(r.message).toMatch(/more memory than the budget allows/);
    expect(r.next).toMatch(/drizzle scale/);
    expect(friendlyJobError("whatever", "no_solved_frames").message)
      .toMatch(/no accepted, plate-solved frames/);
  });
  it("falls back to string matching when error_kind is absent or unknown", () => {
    // Older backend: no kind → match the raw text.
    expect(friendlyJobError("MemoryError: needs working memory", null).message)
      .toMatch(/more memory than the budget allows/);
    // Unknown kind → still fall back to the raw text.
    expect(friendlyJobError("OSError: disk is full", "future_kind"))
      .toEqual({ message: "OSError: disk is full" });
  });
});

describe("reprocessSummary", () => {
  it("reports a clean full run", () => {
    expect(reprocessSummary({ total: 5, stacked: 5, failed: [], cancelled: false }))
      .toEqual({ line: "Restacked 5/5 targets.", failed: [], failedGroups: [] });
  });
  it("notes cancellation and failures", () => {
    expect(reprocessSummary({
      total: 4, stacked: 2, failed: [{ target: "A" }, { target: "B" }], cancelled: true,
    })).toEqual({
      line: "Restacked 2/4 targets (cancelled early) — 2 failed.",
      failed: ["A", "B"],
      // No error text at all: one honest group rather than two targets dropped
      // out of the list the card renders from.
      failedGroups: [{ message: "It failed without saying why.", targets: ["A", "B"] }],
    });
  });
  it("singularises one target and tolerates missing/garbage fields", () => {
    expect(reprocessSummary({ total: 1, stacked: 1 }))
      .toEqual({ line: "Restacked 1/1 target.", failed: [], failedGroups: [] });
    expect(reprocessSummary({}))
      .toEqual({ line: "Restacked 0/0 targets.", failed: [], failedGroups: [] });
    expect(reprocessSummary({ total: 2, stacked: 1, failed: [{ target: "X" }, {}, "junk"] }))
      .toEqual({
        line: "Restacked 1/2 targets — 1 failed.",
        failed: ["X"],
        failedGroups: [{ message: "It failed without saying why.", targets: ["X"] }],
      });
  });
  it("groups a batch's failures by cause, in the words a single job gets", () => {
    // The owner's own shape (observer #880): a batch that walked the whole
    // library for days, ending on one red line that held nothing but names.
    const { failed, failedGroups } = reprocessSummary({
      total: 20, stacked: 17,
      failed: [
        { target: "a", name: "73 Leonis (mosaic)",
          error: "ValueError: drizzle: no usable frames" },
        { target: "b", name: "Alphecca (mosaic)",
          error: "ValueError: drizzle: no usable frames" },
        { target: "c", name: "M 31",
          error: "MemoryError: stack output canvas 8000x6000 exceeds the budget" },
      ],
    });
    expect(failed).toEqual(["73 Leonis (mosaic)", "Alphecca (mosaic)", "M 31"]);
    expect(failedGroups).toHaveLength(2);
    expect(failedGroups[0].targets)
      .toEqual(["73 Leonis (mosaic)", "Alphecca (mosaic)"]);
    expect(failedGroups[0].message)
      .toBe(friendlyJobError("ValueError: drizzle: no usable frames").message);
    expect(failedGroups[0].next).toBeTruthy();
    expect(failedGroups[1].targets).toEqual(["M 31"]);
    expect(failedGroups[1].message)
      .toBe(friendlyJobError("MemoryError: x").message);
  });
  it("prefers the backend's stable error_kind over the raw text", () => {
    // Same contract as a single failed job: a reworded engine message must not
    // cost the beginner their sentence.
    const { failedGroups } = reprocessSummary({
      total: 1, stacked: 0,
      failed: [{ target: "M_42", error: "ValueError: something reworded",
                 error_kind: "no_reference_wcs" }],
    });
    const help = friendlyJobError("", "no_reference_wcs");
    expect(failedGroups).toHaveLength(1);
    expect(failedGroups[0].message).toBe(help.message);
    expect(failedGroups[0].next).toBe(help.next);
    expect(failedGroups[0].targets).toEqual(["M_42"]);
  });
  it("reports how many targets were skipped as already up to date", () => {
    expect(reprocessSummary({ total: 5, stacked: 2, skipped: 3, failed: [] }))
      .toEqual({ line: "Restacked 2/5 targets — 3 already up to date.", failed: [], failedGroups: [] });
    // Zero skipped is omitted; failures still appended after the skip note.
    expect(reprocessSummary({ total: 3, stacked: 1, skipped: 1, failed: [{ target: "Z" }] }))
      .toEqual({
        line: "Restacked 1/3 targets — 1 already up to date — 1 failed.",
        failed: ["Z"],
        failedGroups: [{ message: "It failed without saying why.", targets: ["Z"] }],
      });
  });
  it("says a batch that stood aside for an import is paused, not stopped", () => {
    // A batch that handed the single worker back mid-way reads as one that
    // stopped for no reason unless the summary says so — and nothing was
    // skipped and nothing needs re-clicking, so "paused" is the honest word.
    expect(reprocessSummary({ total: 104, stacked: 12, failed: [], yielded: true }))
      .toEqual({
        line: "Restacked 12/104 targets so far — paused to let an import "
          + "through, resuming after it.",
        failed: [],
        failedGroups: [],
      });
    // A cancel is not a pause: the two never both apply, and cancel wins.
    expect(reprocessSummary({
      total: 4, stacked: 1, failed: [], cancelled: true, yielded: false,
    })).toEqual({ line: "Restacked 1/4 targets (cancelled early).", failed: [], failedGroups: [] });
    // An older backend sends no flag at all, which reads as the finished batch
    // it has always been.
    expect(reprocessSummary({ total: 3, stacked: 3, failed: [] }))
      .toEqual({ line: "Restacked 3/3 targets.", failed: [], failedGroups: [] });
  });
  it("reports how many targets were deep-rescanned (QC/solve/grade) when the option was used", () => {
    expect(reprocessSummary({ total: 3, stacked: 3, rescanned: 3, failed: [] }))
      .toEqual({
        line: "Restacked 3/3 targets — re-ran QC/solve/grade on 3.",
        failed: [], failedGroups: [],
      });
    // Zero rescanned (the default plain restack) omits the clause entirely.
    expect(reprocessSummary({ total: 3, stacked: 3, rescanned: 0, failed: [] }))
      .toEqual({ line: "Restacked 3/3 targets.", failed: [], failedGroups: [] });
    // Ordering: rescan note before the skip note before failures.
    expect(reprocessSummary({
      total: 4, stacked: 2, rescanned: 2, skipped: 1, failed: [{ target: "Q" }],
    })).toEqual({
      line: "Restacked 2/4 targets — re-ran QC/solve/grade on 2 — 1 already up to date — 1 failed.",
      failed: ["Q"],
      failedGroups: [{ message: "It failed without saying why.", targets: ["Q"] }],
    });
  });
  it("reports how many results were auto-edited when the option was used", () => {
    expect(reprocessSummary({ total: 3, stacked: 3, auto_edited: 3, failed: [] }))
      .toEqual({ line: "Restacked 3/3 targets — auto-edited 3.", failed: [], failedGroups: [] });
    // Zero auto-edited (the default) omits the clause entirely.
    expect(reprocessSummary({ total: 3, stacked: 3, auto_edited: 0, failed: [] }))
      .toEqual({ line: "Restacked 3/3 targets.", failed: [], failedGroups: [] });
    // Ordering: rescan note before auto-edit note before the skip note.
    expect(reprocessSummary({
      total: 4, stacked: 3, rescanned: 3, auto_edited: 3, skipped: 1, failed: [],
    })).toEqual({
      line: "Restacked 3/4 targets — re-ran QC/solve/grade on 3 — auto-edited 3 — 1 already up to date.",
      failed: [],
      failedGroups: [],
    });
  });
  it("says when an auto-edit was to keep an already-finished picture finished", () => {
    // The switch was off, so the only reason anything was auto-edited is that
    // those targets were already showing a finished picture and the fresh run
    // would otherwise have flattened them on every wall surface (issue #903).
    expect(reprocessSummary({
      total: 5, stacked: 5, auto_edited: 2, kept_finished: 2, failed: [],
    })).toEqual({
      line: "Restacked 5/5 targets — auto-edited 2 to keep finished pictures finished.",
      failed: [],
      failedGroups: [],
    });
    // Switch on *and* some carried forward: the count says how many of the
    // auto-edits were the carry-forward rather than the option.
    expect(reprocessSummary({
      total: 5, stacked: 5, auto_edited: 5, kept_finished: 2, failed: [],
    })).toEqual({
      line: "Restacked 5/5 targets — auto-edited 5 (2 to keep a finished picture finished).",
      failed: [],
      failedGroups: [],
    });
    // Nothing needed carrying forward, and an older backend that never sent the
    // key, both read as today's plain line.
    expect(reprocessSummary({
      total: 5, stacked: 5, auto_edited: 5, kept_finished: 0, failed: [],
    })).toEqual({ line: "Restacked 5/5 targets — auto-edited 5.", failed: [], failedGroups: [] });
    expect(reprocessSummary({ total: 5, stacked: 5, auto_edited: 5, failed: [] }))
      .toEqual({ line: "Restacked 5/5 targets — auto-edited 5.", failed: [], failedGroups: [] });
  });
});

describe("reprocessSummary — pictures kept on the wall (#903, C-F4)", () => {
  it("names the hand-finished pictures the batch kept, and where their restacks went", () => {
    expect(reprocessSummary({
      total: 5, stacked: 5, kept_displayed: 2,
      kept_displayed_targets: ["M 42", "NGC 7000"], failed: [],
    })).toEqual({
      line: "Restacked 5/5 targets — kept 2 pictures you finished yourself on the wall "
        + "(M 42, NGC 7000); their deeper restacks are in History.",
      failed: [],
      failedGroups: [],
    });
    expect(reprocessSummary({
      total: 5, stacked: 5, kept_displayed: 1, kept_displayed_targets: ["M 42"], failed: [],
    }).line).toBe(
      "Restacked 5/5 targets — kept 1 picture you finished yourself on the wall (M 42); "
      + "its deeper restack is in History.");
  });
  it("drops the name list when it would be a wall of text", () => {
    const names = ["a", "b", "c", "d", "e"];
    expect(reprocessSummary({
      total: 5, stacked: 5, kept_displayed: 5, kept_displayed_targets: names, failed: [],
    }).line).toBe(
      "Restacked 5/5 targets — kept 5 pictures you finished yourself on the wall; "
      + "their deeper restacks are in History.");
  });
  it("says when a cover the app had pinned was lifted so the deeper picture shows", () => {
    expect(reprocessSummary({ total: 3, stacked: 3, cover_advanced: 1, failed: [] }).line)
      .toBe("Restacked 3/3 targets — 1 target now shows its new, deeper picture in place "
        + "of a cover the app had pinned.");
    expect(reprocessSummary({ total: 3, stacked: 3, cover_advanced: 2, failed: [] }).line)
      .toBe("Restacked 3/3 targets — 2 targets now show their new, deeper pictures in "
        + "place of covers the app had pinned.");
  });
  it("is silent on an older backend and when nothing was kept or advanced", () => {
    expect(reprocessSummary({ total: 3, stacked: 3, failed: [] }).line)
      .toBe("Restacked 3/3 targets.");
    expect(reprocessSummary({
      total: 3, stacked: 3, kept_displayed: 0, cover_advanced: 0, failed: [],
    }).line).toBe("Restacked 3/3 targets.");
  });
});

describe("reprocessSummary — a hand-saved edit carried onto the restack", () => {
  it("says the edit was copied, and that the editor is where to see it", () => {
    expect(reprocessSummary({ total: 3, stacked: 3, carried_edits: 1, failed: [] }).line)
      .toBe("Restacked 3/3 targets — copied your saved edit onto 1 new restack; open it "
        + "in the editor to see your look on the deeper stack.");
    expect(reprocessSummary({ total: 3, stacked: 3, carried_edits: 2, failed: [] }).line)
      .toBe("Restacked 3/3 targets — copied your saved edits onto 2 new restacks; open "
        + "them in the editor to see your look on the deeper stacks.");
  });
  it("is silent when nothing was carried, and on an older backend", () => {
    expect(reprocessSummary({ total: 3, stacked: 3, carried_edits: 0, failed: [] }).line)
      .toBe("Restacked 3/3 targets.");
  });
});

describe("processTargetSummary", () => {
  it("summarises a successful one-click process into a new master", () => {
    expect(processTargetSummary({
      stacked: true, solved_accepted: 8, stack: { n_frames_used: 8 },
    })).toEqual({
      line: "Stacked 8 frames into a new master.", stacked: true, thin: null,
      cleaned: null, storage: null, calMismatch: null, starMatched: null,
    });
  });
  it("says when a run only added tonight's subs to the last stack", () => {
    expect(processTargetSummary({
      stacked: true, solved_accepted: 512,
      stack: { n_frames_used: 10512, incremental_added: 512 },
    }).line).toBe("Added 512 new subs to the last stack (10512 in the picture now).");
    // A full stack (or an older backend that doesn't report it) reads as before.
    expect(processTargetSummary({
      stacked: true, solved_accepted: 8,
      stack: { n_frames_used: 8, incremental_added: null,
        incremental_reason: "there is no saved state from a previous stack yet" },
    }).line).toBe("Stacked 8 frames into a new master.");
  });
  it("names the outlier clean-up a small auto-stack made with min/max", () => {
    const { cleaned } = processTargetSummary({
      stacked: true, solved_accepted: 8,
      stack: { n_frames_used: 8, rejection_mode: "min-max-reject", rejection_fraction: null },
    });
    expect(cleaned).toMatch(/only 8 subs stacked/);
    expect(cleaned).toMatch(/brightest and darkest/);
  });
  it("names the min/max clean-up by the mosaic's depth, not its total", () => {
    // The depth is what chose the method (`_resolve_auto_reject` sizes it from
    // the thinnest substantial panel), and it is what the guarantee is about —
    // so "because only 21 subs stacked" under a four-panel mosaic names a
    // number that is neither, on the surface the walk-away owner reads.
    const { cleaned } = processTargetSummary({
      stacked: true, solved_accepted: 21,
      stack: {
        n_frames_used: 21, field_fulls: 3.5,
        rejection_mode: "min-max-reject", rejection_fraction: null,
      },
    });
    expect(cleaned).toMatch(/Your 21 subs are spread across/);
    expect(cleaned).toMatch(/about 6 subs on a typical part of this picture/);
    expect(cleaned).not.toMatch(/only 21 subs stacked/);
  });
  it("names a κ-σ clean-up as a percentage on a healthy stack", () => {
    const { cleaned } = processTargetSummary({
      stacked: true, solved_accepted: 40,
      stack: { n_frames_used: 40, rejection_mode: "sigma-clip", rejection_fraction: 0.012 },
    });
    expect(cleaned).toMatch(/Cleaned ~1\.2% of pixels/);
  });
  it("suppresses the clean-up note on a thin stack (the warning wins)", () => {
    const { thin, cleaned } = processTargetSummary({
      stacked: true, solved_accepted: 2,
      stack: { n_frames_used: 2, rejection_mode: "min-max-reject", rejection_fraction: null },
    });
    expect(thin?.level).toBe("thin");
    expect(cleaned).toBeNull();
  });
  it("flags a walk-away mosaic that is one sub deep, though it stacked nine", () => {
    // The walk-away path is where the owner actually meets a thin mosaic, and
    // the summary's heads-up is a claim about one pixel: nine subs over a 3x3
    // raster is a single sub everywhere. Read off the count alone (9 > 4) the
    // Jobs page reported a cheerful green "Stacked 9 frames" while the Target
    // page called the very same picture a single sub.
    const { line, thin } = processTargetSummary({
      stacked: true, solved_accepted: 9,
      stack: { n_frames_used: 9, field_fulls: 9 },
    });
    // The line still reports what actually combined…
    expect(line).toBe("Stacked 9 frames into a new master.");
    // …and the warning explains what that means per part of the picture.
    expect(thin?.level).toBe("single");
    expect(thin?.message).toMatch(/spread across about 9 fields of sky/);
  });
  it("leaves a genuinely deep mosaic's summary unwarned", () => {
    const { thin } = processTargetSummary({
      stacked: true, solved_accepted: 180,
      stack: { n_frames_used: 180, field_fulls: 9 },
    });
    expect(thin).toBeNull();
  });
  it("reads the count itself when the backend sends no field_fulls", () => {
    // An older backend omits the field; the summary must behave exactly as it
    // did before it existed.
    const { thin } = processTargetSummary({
      stacked: true, solved_accepted: 9, stack: { n_frames_used: 9 },
    });
    expect(thin).toBeNull();
  });
  it("notes auto-graded drops and singularises one frame", () => {
    const { line, stacked, thin } = processTargetSummary({
      stacked: true, solved_accepted: 1, auto_graded: 2, stack: { n_frames_used: 1 },
    });
    expect(line).toBe("Stacked 1 frame into a new master (auto-grade dropped 2).");
    expect(stacked).toBe(true);
    // A 1-frame auto-stack is the owner's "gibberish" case — flag it.
    expect(thin?.level).toBe("single");
  });
  it("falls back to solved_accepted when the stack count is missing", () => {
    expect(processTargetSummary({ stacked: true, solved_accepted: 5 }))
      .toEqual({
        line: "Stacked 5 frames into a new master.", stacked: true, thin: null,
        cleaned: null, storage: null, calMismatch: null, starMatched: null,
      });
  });
  it("flags a thin stack (very few frames combined) so it isn't shown as a clean result", () => {
    const { line, thin } = processTargetSummary({
      stacked: true, solved_accepted: 3, stack: { n_frames_used: 3 },
    });
    expect(line).toBe("Stacked 3 frames into a new master.");
    expect(thin?.level).toBe("thin");
    expect(thin?.frames).toBe(3);
  });
  it("does not flag a healthy stack as thin", () => {
    expect(processTargetSummary({
      stacked: true, solved_accepted: 20, stack: { n_frames_used: 20 },
    }).thin).toBeNull();
  });
  it("names subs that couldn't be read at all, and how to get them back", () => {
    const { storage } = processTargetSummary({
      stacked: true, solved_accepted: 358,
      stack: { n_frames_used: 358, n_offered: 500, n_unreadable: 142 },
    });
    expect(storage?.title).toBe("Some subs couldn't be read");
    expect(storage?.message).toContain("142 of 500 subs couldn't be read");
    expect(storage?.message).toContain("connected");
  });
  it("says nothing about missing subs when every file was there", () => {
    expect(processTargetSummary({
      stacked: true, solved_accepted: 20,
      stack: { n_frames_used: 20, n_offered: 20, n_unreadable: 0 },
    }).storage).toBeNull();
    // ...or when the backend is too old to report it at all.
    expect(processTargetSummary({
      stacked: true, solved_accepted: 20, stack: { n_frames_used: 20 },
    }).storage).toBeNull();
  });
  it("explains a skip with nothing plate-solved to stack", () => {
    expect(processTargetSummary({
      stacked: false, stack_skipped_reason: "no_solved_frames",
    })).toEqual({
      line: "Checked and solved, but no frames could be plate-solved yet — "
        + "so there was nothing to stack.",
      stacked: false,
      thin: null,
      cleaned: null,
      storage: null,
      calMismatch: null,
      starMatched: null,
    });
  });
  it("explains a cancellation and an unknown non-stacked outcome", () => {
    expect(processTargetSummary({ stacked: false, stack_skipped_reason: "cancelled" }))
      .toEqual({
        line: "Cancelled before stacking.", stacked: false, thin: null,
        cleaned: null, storage: null, calMismatch: null, starMatched: null,
      });
    expect(processTargetSummary({ stacked: false }))
      .toEqual({
        line: "Finished, but no stack was produced.", stacked: false, thin: null,
        cleaned: null, storage: null, calMismatch: null, starMatched: null,
      });
  });
});

describe("calibrationMismatchNote", () => {
  it("passes the engine's sentence through and joins several", () => {
    const exposure = "Master dark is 30s but your subs are 10s — its pedestal "
      + "will be over-subtracted on every frame.";
    const temp = "Master dark was shot at -10°C but your subs are at 5°C.";
    expect(calibrationMismatchNote([exposure])).toBe(exposure);
    expect(calibrationMismatchNote([exposure, temp])).toBe(`${exposure} ${temp}`);
  });
  it("stays silent on a healthy run, an older backend, and junk", () => {
    expect(calibrationMismatchNote([])).toBeNull();
    // An older backend omits the field entirely.
    expect(calibrationMismatchNote(undefined)).toBeNull();
    expect(calibrationMismatchNote(null)).toBeNull();
    expect(calibrationMismatchNote("not a list")).toBeNull();
    // Blanks and non-strings are dropped, not rendered as an empty warning.
    expect(calibrationMismatchNote(["  ", 7, null])).toBeNull();
  });
});

describe("processTargetSummary — calibration mismatch", () => {
  it("surfaces a master that was applied but doesn't match these subs", () => {
    const { calMismatch } = processTargetSummary({
      stacked: true, solved_accepted: 20,
      stack: {
        n_frames_used: 20,
        calibration_warnings: ["Master dark is 30s but your subs are 10s — "
          + "its pedestal will be over-subtracted on every frame."],
      },
    });
    // The line above says the stack succeeded; this is the only cue that it was
    // calibrated *wrongly* rather than not at all.
    expect(calMismatch).toContain("30s but your subs are 10s");
  });
  it("says nothing when the masters matched or the backend is older", () => {
    expect(processTargetSummary({
      stacked: true, solved_accepted: 20,
      stack: { n_frames_used: 20, calibration_warnings: [] },
    }).calMismatch).toBeNull();
    expect(processTargetSummary({
      stacked: true, solved_accepted: 20, stack: { n_frames_used: 20 },
    }).calMismatch).toBeNull();
  });
});

describe("missingSubsNote", () => {
  it("stays silent when nothing was missing or nothing was reported", () => {
    expect(missingSubsNote(0, 500)).toBeNull();
    expect(missingSubsNote(5, 0)).toBeNull();
    expect(missingSubsNote(NaN, 500)).toBeNull();
    expect(missingSubsNote(5, NaN)).toBeNull();
  });
  it("names the count, the total and the fix", () => {
    const note = missingSubsNote(1420, 5000)!;
    expect(note).toContain("1,420 of 5,000 subs couldn't be read");
    expect(note).toContain("weren't on disk");
    expect(note).toContain("scan and stack again");
  });
  it("never claims more missing subs than were offered", () => {
    expect(missingSubsNote(99, 10)).toContain("10 of 10 subs");
  });
});

describe("readErrorsNote", () => {
  it("stays silent when nothing errored or nothing was reported", () => {
    expect(readErrorsNote(0, 0, 500)).toBeNull();
    expect(readErrorsNote(5, 0, 0)).toBeNull();
    expect(readErrorsNote(NaN, 0, 500)).toBeNull();
    expect(readErrorsNote(5, 0, NaN)).toBeNull();
  });
  it("names the count and points at the drive, not the subs", () => {
    const note = readErrorsNote(7, 0, 500)!;
    expect(note).toContain("7 subs hit a read error");
    expect(note).toContain("network share");
    expect(note).not.toContain("second try");
  });
  it("says so when every blip recovered, so nothing reads as lost", () => {
    const note = readErrorsNote(3, 3, 500)!;
    expect(note).toContain("all of them read fine on the second try");
    expect(note).toContain("in your picture");
  });
  it("counts the partial recovery", () => {
    expect(readErrorsNote(9, 4, 500)!).toContain(
      "4 of them read fine on the second try");
  });
  it("uses the singular for one sub", () => {
    expect(readErrorsNote(1, 0, 500)!).toContain("1 sub hit a read error");
  });
  it("never claims more errored or recovered subs than were offered", () => {
    const note = readErrorsNote(99, 99, 10)!;
    expect(note).toContain("10 subs hit a read error");
    expect(note).toContain("all of them");
  });
});

describe("processTargetSummary read errors", () => {
  it("carries the read-error note through the stack result", () => {
    const { storage } = processTargetSummary({
      stacked: true,
      stack: { n_frames_used: 495, n_offered: 500, n_read_errors: 5,
               n_read_recovered: 2 },
    });
    expect(storage?.title).toBe("Some subs didn't read cleanly");
    expect(storage?.message).toContain("5 subs hit a read error");
    expect(storage?.message).toContain("2 of them read fine");
  });
  it("stays null on a healthy run and on an older backend", () => {
    expect(processTargetSummary({
      stacked: true, stack: { n_frames_used: 500, n_offered: 500 },
    }).storage).toBeNull();
    expect(processTargetSummary({ stacked: false }).storage).toBeNull();
  });
});

describe("storageTroubleAlert", () => {
  it("says nothing when every sub read fine", () => {
    expect(storageTroubleAlert(0, 0, 0, 500)).toBeNull();
    // …and on an older backend that reports no totals at all.
    expect(storageTroubleAlert(0, 0, 0, 0)).toBeNull();
  });

  it("is the missing-files note alone when only files were absent", () => {
    const a = storageTroubleAlert(142, 0, 0, 500)!;
    expect(a.title).toBe("Some subs couldn't be read");
    expect(a.message).toBe(missingSubsNote(142, 500));
  });

  it("is the read-error note alone when only reads failed", () => {
    const a = storageTroubleAlert(0, 5, 2, 500)!;
    expect(a.title).toBe("Some subs didn't read cleanly");
    expect(a.message).toBe(readErrorsNote(5, 2, 500));
  });

  it("folds a flaking drive's two failures into one alert, said once", () => {
    // The regression: a share that unmounts mid-scan fires both notes, and two
    // stacked yellow alerts each ending in "go check the drive" read as two
    // problems. One alert, both counts kept distinct, one fix sentence.
    const a = storageTroubleAlert(142, 5, 3, 500)!;
    expect(a.title).toBe("Trouble reading your subs");
    // Both counts survive, and the two causes stay different diagnoses.
    expect(a.message).toContain("142 of 500 subs couldn't be read at all");
    expect(a.message).toContain("their files weren't on disk");
    expect(a.message).toContain("Another 5 subs were there but hit a read error");
    expect(a.message).toContain("3 of them read fine on the second try");
    // The fix is said exactly once — that's the whole point of composing them.
    expect(a.message.match(/check the drive/g)).toHaveLength(1);
    expect(a.message.match(/scan and stack again/g)).toHaveLength(1);
    // …and it's one alert, not two notes glued together.
    expect(a.message).not.toContain("worth checking");
  });

  it("reads naturally for a single errored sub, and when all of them recovered", () => {
    expect(storageTroubleAlert(9, 1, 0, 500)!.message)
      .toContain("Another 1 sub was there but hit a read error");
    expect(storageTroubleAlert(9, 4, 4, 500)!.message)
      .toContain("all of them read fine on the second try");
  });

  it("never claims more failures than subs were offered", () => {
    const a = storageTroubleAlert(9_000, 9_000, 9_000, 10)!;
    expect(a.message).toContain("10 of 10 subs couldn't be read at all");
    expect(a.message).toContain("Another 10 subs were there");
  });
});

// A bare "<T>/" beside "<T>_sub/" is skipped as the Seestar's own on-device
// picture. Right for a finished picture, wrong for a plainly-named folder of
// the user's own subs — and it used to happen without a word.
describe("skippedFolders", () => {
  it("lists a folder holding files the device's naming can't vouch for", () => {
    expect(skippedFolders({
      skipped_folders: [{
        name: "NGC 6888", n_files: 4815, n_unrecognised: 4815,
        path: "/incoming/NGC 6888",
      }],
    })).toEqual([{
      name: "NGC 6888", nFiles: 4815, nUnrecognised: 4815,
      path: "/incoming/NGC 6888", reason: "device_output",
    }]);
  });

  it("still reports a folder from a backend that sends no path", () => {
    // The path is what makes the folder *actionable*; without one it is still
    // worth saying that thousands of files were passed over.
    expect(skippedFolders({
      skipped_folders: [{ name: "NGC 6888", n_files: 4815, n_unrecognised: 4815 }],
    })).toEqual([{
      name: "NGC 6888", nFiles: 4815, nUnrecognised: 4815, path: "",
      reason: "device_output",
    }]);
  });

  it("drops a folder the device's naming fully explains", () => {
    // The backend already filters these out; the UI must not resurrect one if
    // an older or chattier backend sends it.
    expect(skippedFolders({
      skipped_folders: [{ name: "M 42", n_files: 2, n_unrecognised: 0 }],
    })).toEqual([]);
  });

  it("says nothing on an ordinary scan", () => {
    expect(skippedFolders({ scanned: 40 })).toEqual([]);
    expect(skippedFolders({ skipped_folders: [] })).toEqual([]);
  });

  it("tolerates junk rather than printing NaN or a nameless row", () => {
    expect(skippedFolders({ skipped_folders: "nope" })).toEqual([]);
    expect(skippedFolders({ skipped_folders: [null, 7, { n_files: 3 }] })).toEqual([]);
    expect(skippedFolders({
      skipped_folders: [{ name: "M 13", n_files: "lots", n_unrecognised: 2, path: 7 }],
    })).toEqual([{
      name: "M 13", nFiles: 0, nUnrecognised: 2, path: "",
      reason: "device_output",
    }]);
  });

  it("keeps another program's working folder even with nothing unrecognised", () => {
    // The device-output rule can be certain it is right, so a fully-explained
    // folder is dropped above. A name-pattern guess about someone else's
    // directory cannot be — and this report is the only place the "bring it in"
    // override is offered, so dropping it would make the skip unrecoverable.
    expect(skippedFolders({
      skipped_folders: [{
        name: "batch_stack_tmp", n_files: 137, n_unrecognised: 0,
        path: "/incoming/batch_stack_tmp", reason: "temp_folder",
      }],
    })).toEqual([{
      name: "batch_stack_tmp", nFiles: 137, nUnrecognised: 0,
      path: "/incoming/batch_stack_tmp", reason: "temp_folder",
    }]);
  });

  it("reads an unknown reason as the only one an older backend could send", () => {
    expect(skippedFolders({
      skipped_folders: [{ name: "M 13", n_files: 3, n_unrecognised: 1,
                          reason: "something_new" }],
    })[0].reason).toBe("device_output");
  });
});

// The scoped "bring this one folder in" scan — silent on every scan the Scan
// button starts, because the user never pointed at a folder.
describe("broughtFolderInNote", () => {
  it("says nothing about an ordinary whole-incoming scan", () => {
    expect(broughtFolderInNote({ scanned: 40 })).toBeNull();
    expect(broughtFolderInNote({ folder: "" })).toBeNull();
    expect(broughtFolderInNote({ folder: 7 })).toBeNull();
  });

  it("names the folder the user asked for", () => {
    expect(broughtFolderInNote({ folder: "NGC 6888", scanned: 2 }))
      .toBe('Scanned just "NGC 6888".');
  });

  it("accounts for the device's own pictures it left out", () => {
    expect(broughtFolderInNote({ folder: "NGC 6888", device_pictures_skipped: 1 }))
      .toBe('Scanned just "NGC 6888". Left out 1 file named like your '
        + "Seestar's own finished picture — those aren't subs to stack.");
    expect(broughtFolderInNote({ folder: "NGC 6888", device_pictures_skipped: 9 }))
      .toContain("Left out 9 files named like");
  });
});

describe("the scan's skipped-folder note", () => {
  it("names the folder, the count, and says nothing was touched", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-skip", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 3110,
          skipped_folders: [{ name: "NGC 6888", n_files: 4815, n_unrecognised: 4815 }],
        },
      }),
    ]);
    renderJobs();
    expect(await screen.findByText(
      "Some folders were skipped as your Seestar's own pictures",
    )).toBeInTheDocument();
    expect(screen.getByText(/NGC 6888: 4,815 files skipped/)).toBeInTheDocument();
    expect(screen.getByText(/nothing was deleted, moved or renamed/))
      .toBeInTheDocument();
  });

  it("says what another program's working folder actually is", async () => {
    // Calling a scratch directory "your Seestar's own finished picture" would be
    // a plain untruth, and it is the sentence this alert used to carry for every
    // skip. Fails before: the title and the paragraph named the wrong rule.
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-tmp", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 40,
          skipped_folders: [{
            name: "batch_stack_tmp", n_files: 137, n_unrecognised: 137,
            path: "/data/incoming/batch_stack_tmp", reason: "temp_folder",
          }],
        },
      }),
    ]);
    renderJobs();
    expect(await screen.findByText(
      "Another program's working folder was skipped")).toBeInTheDocument();
    expect(screen.getByText(
      /batch_stack_tmp: 137 files skipped — another stacking program's working folder/,
    )).toBeInTheDocument();
    expect(screen.queryByText(/finished picture your Seestar made/)).toBeNull();
    // …and it is still recoverable, which is the owner's condition on the skip.
    expect(screen.getByRole(
      "button", { name: 'Bring "batch_stack_tmp" in anyway' })).toBeInTheDocument();
  });

  it("offers to bring the folder in, and scans exactly that folder", async () => {
    // The recovery used to be "rename the folder" — a rename inside
    // `incoming/`, where the owner's only copy of their raws lives.
    const scan = vi.spyOn(client.api, "scan").mockResolvedValue({ job_id: "j1" });
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-skip-act", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 3110,
          skipped_folders: [{
            name: "NGC 6888", n_files: 4815, n_unrecognised: 4815,
            path: "/data/incoming/NGC 6888",
          }],
        },
      }),
    ]);
    renderJobs();
    const button = await screen.findByRole(
      "button", { name: 'Bring "NGC 6888" in anyway' });
    fireEvent.click(button);
    await waitFor(() => expect(scan).toHaveBeenCalledWith("/data/incoming/NGC 6888"));
  });

  it("does not offer the button when the backend sent no path", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-skip-nopath", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 3110,
          skipped_folders: [{ name: "NGC 6888", n_files: 4815, n_unrecognised: 4815 }],
        },
      }),
    ]);
    renderJobs();
    expect(await screen.findByText(/NGC 6888: 4,815 files skipped/))
      .toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Bring "NGC 6888" in anyway/ }))
      .not.toBeInTheDocument();
  });

  it("says which folder a scoped scan brought in, and stays quiet otherwise",
    async () => {
      vi.spyOn(client.api, "listJobs").mockResolvedValue([
        mkJob({
          id: "pl-scoped", kind: "pipeline", target: null, state: "done",
          result: { scanned: 2, folder: "NGC 6888", device_pictures_skipped: 1 },
        }),
        mkJob({
          id: "pl-plain", kind: "pipeline", target: null, state: "done",
          result: { scanned: 40 },
        }),
      ]);
      renderJobs();
      expect(await screen.findByText(/Scanned just "NGC 6888"/))
        .toBeInTheDocument();
      expect(screen.getAllByText(/Scanned just/)).toHaveLength(1);
    });

  it("stays out of the way on an ordinary scan", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-noskip", kind: "pipeline", target: null, state: "done",
        result: { scanned: 40 },
      }),
    ]);
    renderJobs();
    await screen.findByText(/40/);
    expect(screen.queryByText(
      "Some folders were skipped as your Seestar's own pictures",
    )).not.toBeInTheDocument();
  });
});

// The scanner walks past "<T>_video/" as wordlessly as it walks past the
// device's own picture — but this one has somewhere to go.
describe("videoFoldersNote", () => {
  it("names a single capture and what kind it is", () => {
    expect(videoFoldersNote({
      video_folders: [{ name: "Lunar_video", label: "Moon" }],
    })).toEqual({
      lead: 'Skipped "Lunar_video" — that\'s a Moon video, not deep-sky subs.',
      plural: false,
    });
  });

  it("stays generic when the server isn't confident of the kind", () => {
    // `label` is null for a folder whose prefix doesn't say Moon or Sun, and
    // "that's a stuff video" would be worse than saying nothing specific.
    expect(videoFoldersNote({
      video_folders: [{ name: "stuff_video", label: null }],
    })?.lead).toBe(
      'Skipped "stuff_video" — that\'s a video capture, not deep-sky subs.');
  });

  it("counts a few and lists them", () => {
    expect(videoFoldersNote({
      video_folders: [{ name: "Lunar_video" }, { name: "Solar_video" }],
    })).toEqual({
      lead: 'Skipped 2 video folders ("Lunar_video", "Solar_video") — those are '
        + "video captures, not deep-sky subs.",
      plural: true,
    });
  });

  it("stops naming them once a whole archive lands at once", () => {
    // The count stays exact; only the list is capped, so one dropped-in archive
    // can't turn a signpost into a wall of folder names.
    const note = videoFoldersNote({
      video_folders: ["a", "b", "c", "d", "e"].map((name) => ({ name })),
    });
    expect(note?.lead).toBe(
      'Skipped 5 video folders ("a", "b", "c" and 2 more) — those are video '
      + "captures, not deep-sky subs.");
    expect(note?.plural).toBe(true);
  });

  it("says nothing on an ordinary scan, or once the captures are dealt with", () => {
    expect(videoFoldersNote({ scanned: 40 })).toBeNull();
    expect(videoFoldersNote({ video_folders: [] })).toBeNull();
  });

  it("tolerates junk rather than printing a nameless folder", () => {
    expect(videoFoldersNote({ video_folders: "nope" })).toBeNull();
    expect(videoFoldersNote({ video_folders: [null, 7, { label: "Moon" }] })).toBeNull();
    expect(videoFoldersNote({
      video_folders: [{ name: "" }, { name: "Lunar_video" }],
    })?.plural).toBe(false);
  });
});

describe("the scan's video-folder signpost", () => {
  it("points at the Moon & Sun page, as one line and not an alert", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-video", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 40,
          video_folders: [{ name: "Lunar_video", label: "Moon" }],
        },
      }),
    ]);
    renderJobs();
    const note = await screen.findByText(
      /Skipped "Lunar_video" — that's a Moon video/);
    const link = screen.getByRole("link", { name: "Moon & Sun" });
    expect(link).toHaveAttribute("href", "/moon-sun");
    // Nothing is wrong here, so it must not look like the skipped-subs warning
    // that sits beside it — one dimmed line, never a second alert.
    expect(note.closest('[class*="mantine-Alert"]')).toBeNull();
  });

  it("stays out of the way on a scan with no video folders", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-novideo", kind: "pipeline", target: null, state: "done",
        result: { scanned: 40 },
      }),
    ]);
    renderJobs();
    await screen.findByText(/40/);
    expect(screen.queryByRole("link", { name: "Moon & Sun" })).not.toBeInTheDocument();
  });
});

describe("JobRow offers the rescue where the solve just failed", () => {
  function renderRow(job: Job) {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    return render(
      <MantineProvider>
        <Notifications />
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <JobRow job={job} onCancel={() => {}} />
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
  }

  const failedSolve = (over: Partial<Job> = {}) => mkJob({
    kind: "qc_solve", state: "done", target: "M_42",
    result: { qc_total: 40, solve_total: 40, solve_ok: 3 },
    ...over,
  });

  it("puts the one-press fix under the advice, beside the way to automate it", async () => {
    vi.spyOn(client.api, "rejectSummary").mockResolvedValue({
      counts: {}, total: 0, deep_rescue_offered: true,
    } as unknown as Awaited<ReturnType<typeof client.api.rejectSummary>>);

    renderRow(failedSolve());
    expect(await screen.findByRole("button", { name: "Try harder to locate these" }))
      .toBeInTheDocument();
    // The Settings route stays: it answers the other question ("every time from
    // now on"), and neither answer replaces the other.
    expect(screen.getByText(/Turn it on in Settings/)).toBeInTheDocument();
  });

  it("offers nothing extra where the rescue would stand down", async () => {
    vi.spyOn(client.api, "rejectSummary").mockResolvedValue({
      counts: {}, total: 0, deep_rescue_offered: false,
    } as unknown as Awaited<ReturnType<typeof client.api.rejectSummary>>);

    renderRow(failedSolve());
    await waitFor(() => expect(client.api.rejectSummary).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Try harder to locate these" }))
      .toBeNull();
    expect(screen.getByText(/Turn it on in Settings/)).toBeInTheDocument();
  });

  it("asks nothing at all on a job whose solve went fine", async () => {
    const read = vi.spyOn(client.api, "rejectSummary");
    renderRow(failedSolve({ result: { qc_total: 40, solve_total: 40, solve_ok: 40 } }));
    await waitFor(() =>
      expect(screen.getByText(/Located all 40 of them/)).toBeInTheDocument());
    expect(read).not.toHaveBeenCalled();
  });
});

describe("unreadableSubs", () => {
  it("is silent on every healthy scan", () => {
    expect(unreadableSubs({ scanned: 42 })).toBeNull();
    // A backend that sent the key but nothing in it, and one whose row counts
    // zero, both read as "nothing to say" rather than as an empty alert.
    expect(unreadableSubs({ unreadable_targets: [] })).toBeNull();
    expect(unreadableSubs({ unreadable_targets: [{ target: "M 42", n: 0 }] })).toBeNull();
  });

  it("reads the targets and totals them from the rows it kept", () => {
    const got = unreadableSubs({
      unreadable: 999,  // deliberately wrong — the rows are the truth
      unreadable_targets: [
        { target: "M 101", safe: "M_101", n: 2, examples: ["a.fit", "b.fit"] },
        { target: "M 81", safe: "M_81", n: 1, examples: ["c.fit"] },
      ],
    });
    expect(got).not.toBeNull();
    expect(got!.total).toBe(3);
    expect(got!.rest).toBe(0);
    expect(got!.targets).toEqual([
      { target: "M 101", safe: "M_101", n: 2, examples: ["a.fit", "b.fit"] },
      { target: "M 81", safe: "M_81", n: 1, examples: ["c.fit"] },
    ]);
  });

  it("drops junk rows rather than rendering them", () => {
    const got = unreadableSubs({
      unreadable_targets: [
        null, "nope", { n: "x" },
        { target: "M 42", safe: "M_42", n: 3, examples: ["ok.fit", 7, ""] },
      ],
    });
    expect(got!.targets).toEqual([
      { target: "M 42", safe: "M_42", n: 3, examples: ["ok.fit"] },
    ]);
    expect(got!.total).toBe(3);
  });

  it("degrades on an older backend that sends no safe name or examples", () => {
    const got = unreadableSubs({ unreadable_targets: [{ target: "M 42", n: 1 }] });
    expect(got!.targets).toEqual([
      { target: "M 42", safe: "", n: 1, examples: [] },
    ]);
  });

  it("stops listing targets once a whole archive is damaged", () => {
    const got = unreadableSubs({
      unreadable_targets: Array.from({ length: 9 }, (_, i) => (
        { target: `T${i}`, safe: `T${i}`, n: 2, examples: [] })),
    });
    expect(got!.total).toBe(18);
    expect(got!.named).toHaveLength(6);
    expect(got!.rest).toBe(3);
  });
});

describe("unreadableSubsLine", () => {
  it("names the files when it has them", () => {
    expect(unreadableSubsLine(
      { target: "M 101", safe: "M_101", n: 1, examples: ["Light_0002.fit"] },
    )).toBe(" — 1 file: Light_0002.fit");
  });

  it("says there are more when the sample is short of the count", () => {
    expect(unreadableSubsLine(
      { target: "M 101", safe: "M_101", n: 8, examples: ["a.fit", "b.fit"] },
    )).toBe(" — 8 files: a.fit, b.fit, and more");
  });

  it("falls back to the count alone on an older backend", () => {
    expect(unreadableSubsLine(
      { target: "M 101", safe: "M_101", n: 2, examples: [] },
    )).toBe(" — 2 files");
  });
});

describe("JobsView unreadable-subs alert", () => {
  function renderJobsRouted() {
    const qc = new QueryClient();
    return render(
      <MantineProvider>
        <Notifications />
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <JobsView />
          </MemoryRouter>
        </QueryClientProvider>
      </MantineProvider>,
    );
  }

  it("names the damaged subs and links to the target they belong to", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-u1", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 3, auto_stacked: [], unreadable: 2,
          unreadable_targets: [
            { target: "M 101", safe: "M_101", n: 2,
              examples: ["Light_0002.fit", "Light_0003.fit"] },
          ],
        },
      }),
    ]);
    renderJobsRouted();
    // The headline number is on the summary line too — "Imported 3 new frames"
    // out of a folder of five otherwise reads as a complete success.
    expect(await screen.findByText(
      "Imported 3 new frames · 2 subs couldn't be read.",
    )).toBeInTheDocument();
    expect(screen.getByText("2 of your subs couldn't be read")).toBeInTheDocument();
    expect(screen.getByText(
      /— 2 files: Light_0002\.fit, Light_0003\.fit/,
    )).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "M 101" }))
      .toHaveAttribute("href", "/targets/M_101");
  });

  it("says nothing at all on a scan that read everything", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-u2", kind: "pipeline", target: null, state: "done",
        result: { scanned: 3, auto_stacked: [] },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText("Imported 3 new frames.")).toBeInTheDocument();
    expect(screen.queryByText(/couldn't be read/)).not.toBeInTheDocument();
  });

  it("uses singular wording for a single damaged sub", async () => {
    vi.spyOn(client.api, "listJobs").mockResolvedValue([
      mkJob({
        id: "pl-u3", kind: "pipeline", target: null, state: "done",
        result: {
          scanned: 0, auto_stacked: [],
          unreadable_targets: [
            { target: "M 81", safe: "M_81", n: 1, examples: ["Light_0002.fit"] },
          ],
        },
      }),
    ]);
    renderJobsRouted();
    expect(await screen.findByText(
      "No new frames · 1 sub couldn't be read.",
    )).toBeInTheDocument();
    expect(screen.getByText("One of your subs couldn't be read")).toBeInTheDocument();
  });
});

describe("finishPicturesSummary — the two finish-with-Auto jobs read back on the Jobs page", () => {
  it("counts what Auto finished and names what it deliberately left alone", () => {
    expect(finishPicturesSummary("finish_unedited_pictures", {
      finished: ["M 42", "M 31", "NGC 7000"], failed: [], cancelled: false,
      left_alone: { has_edit: ["M 81"], cover_pinned: ["M 1", "M 2"], auto_edit_off: [] },
    })).toEqual({
      line: "Finished 3 pictures with Auto.",
      leftAlone: "Left alone: 1 with an edit you saved, 2 you pinned as the cover.",
      failedGroups: [],
      finished: 3,
    });
  });

  it("reads the repair's own `refinished` key and its by-hand reason", () => {
    const s = finishPicturesSummary("refinish_pictures", {
      refinished: ["M 42"], failed: [], cancelled: false,
      // never_finished is the other button's job; the offer did not count it.
      left_alone: { by_hand: ["M 31"], never_finished: ["A", "B", "C"] },
    });
    expect(s.line).toBe("Re-finished 1 picture with Auto.");
    expect(s.leftAlone).toBe("Left alone: 1 you finished yourself.");
    expect(s.finished).toBe(1);
  });

  it("says why a picture was not finished, in words, grouped by cause", () => {
    const s = finishPicturesSummary("finish_unedited_pictures", {
      finished: ["M 42"],
      failed: [
        { target: "M 31", error: "skipped: no stacked file, or a recipe we did not bake" },
        { target: "M 33", error: "skipped: no stacked file, or a recipe we did not bake" },
        { target: "M 81" },
      ],
      cancelled: true, left_alone: {},
    });
    expect(s.line).toBe("Finished 1 picture with Auto (cancelled early) — 3 could not be finished.");
    expect(s.leftAlone).toBeNull();
    expect(s.failedGroups).toEqual([
      {
        message: "Left as it was — its stacked file is missing, or it now has an edit the app didn't make.",
        next: undefined,
        targets: ["M 31", "M 33"],
      },
      { message: "It failed without saying why.", targets: ["M 81"] },
    ]);
  });

  it("says plainly when there was nothing to do, and tolerates garbage", () => {
    expect(finishPicturesSummary("finish_unedited_pictures", { finished: [], failed: [] }).line)
      .toBe("There was nothing left to finish.");
    expect(finishPicturesSummary("finish_unedited_pictures", {})).toEqual({
      line: "There was nothing left to finish.", leftAlone: null, failedGroups: [], finished: 0,
    });
    expect(finishPicturesSummary("refinish_pictures", {
      refinished: "x", failed: [null, 3, {}], left_alone: "nope",
    }).line).toBe("There was nothing left to finish.");
  });

  it("renders on a finished row with a way to the pictures", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "finish_unedited_pictures", target: null, state: "done",
            phase: "finish", done: 2, total: 2,
            result: {
              finished: ["M 42", "M 31"], cancelled: false,
              failed: [{ target: "M 81", error: "skipped: no stacked file, or a recipe we did not bake" }],
              left_alone: { has_edit: ["M 1"] },
            },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText("Finished 2 pictures with Auto — 1 could not be finished.")).toBeTruthy();
    expect(screen.getByText("Left alone: 1 with an edit you saved.")).toBeTruthy();
    expect(screen.getByText("M 81")).toBeTruthy();
    const link = screen.getByRole("link", { name: /See them in the Gallery/ });
    expect(link.getAttribute("href")).toBe("/gallery");
  });

  it("offers no Gallery link when nothing was finished", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "refinish_pictures", target: null, state: "done",
            result: { refinished: [], failed: [], cancelled: false, left_alone: {} },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText("There was nothing left to finish.")).toBeTruthy();
    expect(screen.queryByRole("link", { name: /Gallery/ })).toBeNull();
  });
});

describe("batchExportSummary — a batch export says what it made and what failed", () => {
  const full = "[Errno 28] No space left on device: '/data/targets/M_31/x.fits'";

  it("counts what was made", () => {
    expect(batchExportSummary({ exported: [{}, {}], errors: {} })).toEqual({
      line: "Made 2 new edited pictures.", failedGroups: [], exported: 2,
    });
    expect(batchExportSummary({ exported: [{}], errors: {} }).line)
      .toBe("Made 1 new edited picture.");
  });

  it("groups failures by cause in a single job's words and names each picture", () => {
    const s = batchExportSummary({
      exported: [{}],
      errors: {
        "M_31:4": full,
        "M_33:7": full,
        "NGC_7000:2": "",
      },
    });
    expect(s.line).toBe("Made 1 new edited picture — 3 could not be made.");
    expect(s.failedGroups).toHaveLength(2);
    expect(s.failedGroups[0].message).toMatch(/ran out of space/);
    expect(s.failedGroups[0].targets).toEqual(["M_31 (stack 4)", "M_33 (stack 7)"]);
    expect(s.failedGroups[1]).toEqual({
      message: "It failed without saying why.", targets: ["NGC_7000 (stack 2)"],
    });
  });

  it("says plainly when every picture failed, or there was nothing to do", () => {
    expect(batchExportSummary({ exported: [], errors: { "M_31:4": "x", "M_33:7": "y" } }).line)
      .toBe("Made 0 new edited pictures — none of the 2 could be made.");
    expect(batchExportSummary({ exported: [], errors: { "M_31:4": "x" } }).line)
      .toBe("Made 0 new edited pictures — 1 could not be made.");
    expect(batchExportSummary({})).toEqual({
      line: "There was nothing to export.", failedGroups: [], exported: 0,
    });
    expect(batchExportSummary({ exported: "x", errors: ["nope"] }).line)
      .toBe("There was nothing to export.");
  });

  it("renders the failures on a done row and offers no Gallery link for zero pictures", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "editor_batch", target: null, state: "done", done: 2, total: 2,
            result: { exported: [], errors: { "M_31:4": full, "M_33:7": full } },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText("Made 0 new edited pictures — none of the 2 could be made."))
      .toBeTruthy();
    expect(screen.getByText("M_31 (stack 4), M_33 (stack 7)")).toBeTruthy();
    expect(screen.getByText(/2 pictures — The disk your library is on ran out of space/))
      .toBeTruthy();
    expect(screen.queryByRole("link", { name: /Gallery/ })).toBeNull();
  });

  it("keeps the Gallery link when pictures were made", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "editor_batch", target: null, state: "done",
            result: { exported: [{}, {}, {}], errors: {} },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText("Made 3 new edited pictures.")).toBeTruthy();
    const link = screen.getByRole("link", { name: /View 3 in Gallery/ });
    expect(link.getAttribute("href")).toBe("/gallery");
  });
});

describe("previewTrimSummary — the boot-time border-trim job reads back on the Jobs page", () => {
  it("counts the targets it trimmed and names them", () => {
    expect(previewTrimSummary({ trimmed_targets: ["M 42", "M 31"], failed: [], cancelled: false }))
      .toEqual({
        line: "Trimmed the ragged border off the older pictures of 2 targets, so their cards, "
          + "share and wallpaper images match their Full-res PNG.",
        trimmed: ["M 42", "M 31"], failed: [], retry: null,
      });
  });

  it("says a failed or cancelled target is tried again at the next start", () => {
    const s = previewTrimSummary({ trimmed_targets: ["M 42"], failed: ["M 81"], cancelled: true });
    expect(s.line).toBe("Trimmed the ragged border off the older pictures of 1 target, so their "
      + "cards, share and wallpaper images match their Full-res PNG (cancelled early) — "
      + "1 target could not be read.");
    expect(s.failed).toEqual(["M 81"]);
    expect(s.retry).toMatch(/tried again the next time the app starts/);
  });

  it("says plainly when nothing needed trimming, and tolerates garbage", () => {
    expect(previewTrimSummary({}).line)
      .toBe("Nothing needed trimming — your older pictures already match their Full-res PNG.");
    expect(previewTrimSummary({ trimmed_targets: "x", failed: [null, 3, ""] }))
      .toMatchObject({ trimmed: [], failed: [], retry: null });
  });

  it("renders on a finished row with a way to the pictures", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "unedited_preview_trim", target: null, state: "done",
            phase: "trim", done: 3, total: 3,
            result: { trimmed_targets: ["M 42", "M 31"], failed: ["M 81"], cancelled: false },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText(/Trimmed the ragged border off the older pictures of 2 targets/))
      .toBeTruthy();
    expect(screen.getByText("M 42, M 31")).toBeTruthy();
    expect(screen.getByText("Could not be read: M 81")).toBeTruthy();
    expect(screen.getByText(/tried again the next time the app starts/)).toBeTruthy();
    const link = screen.getByRole("link", { name: /See them in the Gallery/ });
    expect(link.getAttribute("href")).toBe("/gallery");
  });

  it("offers no Gallery link when nothing was trimmed", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "unedited_preview_trim", target: null, state: "done",
            result: { trimmed_targets: [], failed: [], cancelled: false },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText(/Nothing needed trimming/)).toBeTruthy();
    expect(screen.queryByRole("link", { name: /See them in the Gallery/ })).toBeNull();
  });
});

describe("diagnosticsSummary — the boot-time library check reads back on the Jobs page", () => {
  it("says how many checks ran and that nothing was changed", () => {
    expect(diagnosticsSummary({ ran: [
      { name: "a", version: 1, status: "done" }, { name: "b", version: 1, status: "done" },
    ] })).toBe("Ran 2 read-only checks on your library, which help improve the app — they "
      + "only read your frames, and nothing in your library was changed.");
  });

  it("says a check that could not run is not retried", () => {
    expect(diagnosticsSummary({ ran: [
      { name: "a", version: 1, status: "done" }, { name: "b", version: 1, status: "error" },
    ] })).toMatch(/\. 1 of them couldn't run on this library, and won't be tried again\.$/);
    expect(diagnosticsSummary({ ran: [{ name: "b", version: 1, status: "error" }] }))
      .toMatch(/\. It couldn't run on this library, and won't be tried again\.$/);
  });

  it("tolerates an empty or garbage result", () => {
    expect(diagnosticsSummary({})).toMatch(/^No library checks were waiting to run\./);
    expect(diagnosticsSummary({ ran: "x" })).toMatch(/^No library checks/);
    expect(diagnosticsSummary({ ran: [null, 3] })).toMatch(/^No library checks/);
  });

  it("renders on a finished row", () => {
    render(
      <MantineProvider>
        <MemoryRouter>
          <JobRow onCancel={() => {}} job={mkJob({
            kind: "diagnostics", target: null, state: "done", phase: "", done: 0, total: 0,
            result: { ran: [{ name: "a", version: 1, status: "done" }] },
          })} />
        </MemoryRouter>
      </MantineProvider>,
    );
    expect(screen.getByText(/Ran 1 read-only check on your library/)).toBeTruthy();
  });
});
