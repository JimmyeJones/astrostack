import {
  ActionIcon, Anchor, Badge, Button, Center, Group, Loader, Paper, Progress, Stack, Switch,
  Text, Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconActivity, IconDownload, IconFlask, IconPhoto, IconX } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { type ReactNode, useRef, useState } from "react";
import { api, type Job } from "../api/client";
import { AlertNoticeBoard } from "../components/AlertNoticeBoard";
import { AutoDrizzleNote } from "../components/AutoDrizzleNote";
import { NOTICE_PRIORITY } from "../components/NoticeBoard";
import { BringFolderInButton } from "../components/BringFolderInButton";
import {
  type SkipReason, skipReasonOf, skippedFolderLine, skippedFoldersExplainer,
  skippedFoldersTitle,
} from "../components/skippedFolderCopy";
import { QueryError } from "../components/QueryError";
import { HintIcon } from "../components/HintIcon";
import { settingsLink } from "../settingsSections";
import { CalibrationSkippedNote } from "../components/CalibrationSkippedNote";
import { StackNoiseBadge } from "../components/StackNoiseBadge";
import { TryHarderButton } from "../components/TryHarderButton";
import { thinStackWarning, type ThinStackWarning } from "../components/target/thinStack";
import { rejectionNote } from "../components/target/rejectionNote";
import { type EtaSample, etaLabel, updateEtaAnchor } from "../jobEta";
import { importWaitingNote } from "../importWaiting";
import {
  isJobNotifyEnabled, notificationsSupported, requestNotificationPermission,
  setJobNotifyEnabled,
} from "../jobNotify";

const COLOR: Record<string, string> = {
  running: "violet",
  queued: "gray",
  done: "teal",
  error: "red",
  cancelled: "orange",
  interrupted: "orange",
};

// Plain-language names for the engine's internal job kinds. The backend submits
// jobs under snake_case identifiers (webapp/pipeline.py) — `pipeline`, `qc_solve`,
// `editor_png` … — which mean nothing to a Seestar beginner, and Jobs is the very
// first screen a new user lands on (clicking "Scan incoming" navigates here). Every
// other screen already translates engine jargon (History's combineMethodLabel,
// Target's rejectReasonLabel); this brings Jobs into line. Unknown kinds fall back
// to the raw identifier so a future job type is still shown, just untranslated.
// `tests/test_job_kind_labels.py` fails if a kind the backend submits has no entry.
const KIND_LABEL: Record<string, string> = {
  pipeline: "Importing & processing new frames",
  qc_solve: "Quality check & plate-solve",
  rescue_unsolved: "Locating your un-located subs together",
  process_target: "Processing target (check, solve & stack)",
  stack: "Stacking",
  reprocess_all: "Reprocessing all targets",
  editor_png: "Rendering full-resolution PNG",
  editor_export: "Exporting edited image",
  editor_batch: "Batch export",
  editor_share: "Making a picture to share",
  editor_print: "Making a print file",
  build_master: "Building calibration master",
  channel_combine: "Channel combine",
  video_stack: "Stacking Moon/Sun video",
  video_grade: "Checking Moon/Sun video",
  pictures_archive: "Preparing your full-size pictures",
  refinish_pictures: "Giving back pictures a restack flattened",
  finish_unedited_pictures: "Finishing your unedited pictures with Auto",
  unedited_preview_trim: "Trimming the ragged border off your older pictures",
  diagnostics: "Running a read-only check on your library",
  diagnostics_report: "Building your report for Claude (read-only)",
};

/** Human-readable name for an engine job kind (pure, tested). */
export function jobKindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind;
}

// Plain-language text for each *known fatal* failure category. Keyed by the stable
// canonical `error_kind` the backend now stamps on a failed job (webapp/jobs.py),
// so a beginner sees a sentence + next step instead of a bare Python exception like
// `MemoryError: stack output canvas 8000×6000 …` or `ValueError: no accepted,
// plate-solved frames to stack`.
/** A failed job's plain-language explanation, its next step, and — when the next
 * step is "change a setting" — a link straight to the section that holds it.
 * `next` stays a plain string (it is pinned by tests and read as prose); the
 * link is a sibling, the same shape `StackHealthCard`'s `noteAction` uses. */
export interface JobErrorHelp {
  message: string;
  next?: string;
  action?: { label: string; href: string };
}

const JOB_ERROR_KIND: Record<string, JobErrorHelp> = {
  // Stack refused *before running* because the output canvas would exceed the
  // memory budget (the OOM guard in stacker.py, raised as MemoryError).
  memory_budget: {
    message:
      "This stack needs more memory than the budget allows, so it was refused "
      + "before running rather than risk crashing the app.",
    next:
      "Lower the drizzle scale, set Canvas mode to “reference”, reject off-target "
      + "frames, or raise the memory limit in Settings, then stack again.",
    // "…in Settings" is one of seven pages; the memory budget lives on Stacking.
    action: { label: "Open Settings → Stacking →", href: settingsLink("stacking") },
  },
  // Nothing accepted + plate-solved to stack.
  no_solved_frames: {
    message: "There are no accepted, plate-solved frames to stack yet.",
    next:
      "Run Quality check & plate-solve first, and make sure at least one accepted "
      + "frame solved successfully.",
  },
  // Alignment produced nothing usable (non-overlapping / different fields).
  no_alignment: {
    message: "None of the frames could be aligned into a stack.",
    next:
      "This usually means the frames don’t overlap or solved to different fields — "
      + "check they’re all the same target, then re-run plate-solve and stack again.",
  },
  // Reference frame has no usable WCS to align the others against.
  no_reference_wcs: {
    message: "The reference frame isn’t plate-solved, so the stack has nothing to align to.",
    next: "Re-run Quality check & plate-solve, then stack again.",
  },
  // A mosaic's union canvas came out over the size or area limit
  // (seestack/stack/mosaic.py::compute_mosaic_canvas). Its frames ARE solved —
  // usually a few solved to the wrong part of the sky and stretched the canvas.
  canvas_too_large: {
    message:
      "This mosaic came out far too big to stack, so it was refused before running. "
      + "That almost always means a few frames plate-solved to the wrong part of "
      + "the sky and stretched the picture's canvas.",
    next:
      "Open the target's Frames table, sort by RA/Dec, and reject (or re-solve) the "
      + "frames whose position is far from the rest, then stack again. Only if the "
      + "mosaic really covers that much sky does the limit need raising, and that is "
      + "set where the app is installed (ASTROSTACK_MAX_CANVAS_MEGAPIXELS), not here.",
  },
  // A "Build master" job was pointed at a folder with no FITS frames.
  no_fits_in_folder: {
    message: "No FITS frames were found in that folder.",
    next:
      "Point it at the folder that holds your calibration frames (the .fits darks, "
      + "flats or bias subs) and build the master again.",
  },
  // The disk (or the dataset's quota) ran out while the job was writing. On a NAS
  // this is the one failure that is about the box rather than the picture, and
  // the raw `[Errno 28] No space left on device: '/data/…'` names neither.
  disk_full: {
    message:
      "The disk your library is on ran out of space (or reached its quota) "
      + "while this was being saved, so it couldn't finish.",
    next:
      "Free up some room — the Storage page shows what the app's own files use "
      + "and which caches are safe to clear — then run it again.",
    action: { label: "Open Storage →", href: "/storage" },
  },
  // The app's user isn't allowed to read or write a file the job needs.
  no_permission: {
    message: "The app wasn't allowed to open or save a file this needed.",
    next:
      "This is usually the folder's permissions on the NAS: the app needs to be "
      + "able to read your incoming folder and to read and write your library "
      + "folder. Check the dataset's permissions, then run it again.",
  },
  // A restart cut the job off part-way (webapp/jobs.py::_recover_interrupted).
  // On this install that is usually the box running out of memory on a very big
  // stack — the kill leaves the worker no chance to say so itself — or a redeploy.
  restarted: {
    message:
      "The app restarted while this was running, so it didn't finish. That is "
      + "usually the NAS running out of memory on a very big stack, or an update.",
    next:
      "Run it again. If a big stack keeps stopping here, lower the drizzle scale or "
      + "set Canvas mode to “reference”, and check Logs for the last lines before "
      + "the restart.",
    action: { label: "Open Logs →", href: "/logs" },
  },
  // A restart came while the job was still waiting its turn: nothing ran.
  not_started: {
    message: "The app restarted before this job got its turn, so it never ran and nothing was changed.",
    next: "Run it again.",
  },
};

// Translate a failed job into a plain sentence + next step. Prefer the backend's
// stable `error_kind` (reword-proof, classified server-side where the exception
// *type* is known); fall back to matching the raw `error` string for an older
// backend that doesn't stamp the field. Anything unrecognised falls through to the
// raw text verbatim so no information is ever hidden.
export function friendlyJobError(
  raw: string, kind?: string | null,
): JobErrorHelp {
  const s = raw.toLowerCase();
  // Ahead of the stamped kind on purpose: a build before this kind existed
  // stamped the mosaic canvas refusal "no_solved_frames" (its text blames "bad
  // plate-solves"), and those jobs and scan results are kept — they must stop
  // telling the owner of a solved mosaic that nothing is plate-solved yet.
  if (s.includes("mosaic canvas would be")) return JOB_ERROR_KIND.canvas_too_large;
  if (kind && JOB_ERROR_KIND[kind]) return JOB_ERROR_KIND[kind];
  // The restart notes first (mirrors webapp/jobs.py::classify_error_message):
  // the "was running" one advises rejecting bad "plate-solve frames", which the
  // plate-solve match below would read as "no plate-solved frames to stack".
  if (s.startsWith("container restarted while this job was running")) {
    return JOB_ERROR_KIND.restarted;
  }
  if (s.startsWith("the app restarted before this job started")) {
    return JOB_ERROR_KIND.not_started;
  }
  if (s.includes("memoryerror") || s.includes("working memory")) {
    return JOB_ERROR_KIND.memory_budget;
  }
  if (s.includes("plate-solve") || s.includes("plate solved")
      || s.includes("plate-solved")) {
    return JOB_ERROR_KIND.no_solved_frames;
  }
  if (s.includes("no frames could be aligned") || s.includes("no usable frames")
      || s.includes("did not intersect the canvas")
      || s.includes("produced no usable frames")) {
    return JOB_ERROR_KIND.no_alignment;
  }
  if (s.includes("missing wcs") || s.includes("wcs could not be parsed")
      || s.includes("reference wcs")) {
    return JOB_ERROR_KIND.no_reference_wcs;
  }
  if (s.includes("no fits files found")) {
    return JOB_ERROR_KIND.no_fits_in_folder;
  }
  // The OS's own wording (mirrors webapp/jobs.py::classify_error_message).
  if (s.includes("no space left on device") || s.includes("disk quota exceeded")
      || s.includes("[errno 28]")) {
    return JOB_ERROR_KIND.disk_full;
  }
  if (s.includes("permission denied") || s.includes("operation not permitted")
      || s.includes("read-only file system")) {
    return JOB_ERROR_KIND.no_permission;
  }
  return { message: raw };
}

/** One cause a batch's targets failed for, with the targets that hit it. */
export interface BatchFailureGroup {
  message: string;
  next?: string;
  targets: string[];
}

// Said once, for a failure that arrived with no text at all — so every failed
// target lands in exactly one group and none is silently dropped from the list.
const FAILED_WITHOUT_SAYING_WHY = "It failed without saying why.";

/** Failed targets grouped by the plain-language sentence each one's error
 *  translates to — one group per cause, in first-seen order (pure). */
function groupBatchFailures(
  entries: { name: string; error: string; kind: string | null }[],
): BatchFailureGroup[] {
  const byCause = new Map<string, BatchFailureGroup>();
  for (const f of entries) {
    const help = f.error
      ? friendlyJobError(f.error, f.kind)
      : { message: FAILED_WITHOUT_SAYING_WHY };
    const group = byCause.get(help.message)
      ?? { message: help.message, next: help.next, targets: [] };
    group.targets.push(f.name);
    byCause.set(help.message, group);
  }
  return [...byCause.values()];
}

/** Plain-language outcome of a finished reprocess-all batch (pure, tested). */
export function reprocessSummary(r: Record<string, unknown>): {
  line: string; failed: string[]; failedGroups: BatchFailureGroup[];
} {
  const total = Number(r.total ?? 0);
  const stacked = Number(r.stacked ?? 0);
  const skipped = Number(r.skipped ?? 0);
  const rescanned = Number(r.rescanned ?? 0);
  const autoEdited = Number(r.auto_edited ?? 0);
  const keptFinished = Number(r.kept_finished ?? 0);
  const keptDisplayed = Number(r.kept_displayed ?? 0);
  const keptNames = Array.isArray(r.kept_displayed_targets)
    ? (r.kept_displayed_targets as unknown[]).map(String).filter(Boolean)
    : [];
  const coverAdvanced = Number(r.cover_advanced ?? 0);
  const carriedEdits = Number(r.carried_edits ?? 0);
  const failedArr = Array.isArray(r.failed) ? r.failed : [];
  // ``name`` is the display name the backend now sends beside the safe one; an
  // older backend sends only ``target``, and then that is what the list shows.
  const failedEntries = failedArr
    .map((f) => (f && typeof f === "object" ? f as Record<string, unknown> : null))
    .map((f) => (f === null ? null : {
      name: String(f.name ?? f.target ?? ""),
      error: String(f.error ?? ""),
      kind: f.error_kind == null ? null : String(f.error_kind),
    }))
    .filter((f): f is { name: string; error: string; kind: string | null } =>
      f !== null && Boolean(f.name));
  const failed = failedEntries.map((f) => f.name);
  // One line per *cause*, not one list of names. This batch walks the whole
  // library — on the owner's it runs for days — and the only sight he ever gets
  // of what went wrong is this summary when it ends. Eleven targets that failed
  // the same way are one thing to do, not eleven mysteries, so they are grouped
  // by the very sentence a single failed job already gets from
  // :func:`friendlyJobError` — same words on both surfaces, no second vocabulary.
  const failedGroups = groupBatchFailures(failedEntries);
  let line = `Restacked ${stacked}/${total} target${total === 1 ? "" : "s"}`;
  if (r.cancelled) line += " (cancelled early)";
  // The batch stood aside mid-way so a waiting import could have the single
  // worker, and the rest is queued behind it. Said here because otherwise a
  // half-finished batch reads as one that stopped for no reason — and "paused"
  // is the honest word: nothing was skipped and nothing needs re-clicking.
  else if (r.yielded) line += " so far — paused to let an import through, resuming after it";
  // Only present when the deep-rescan option was used (re-ran QC/solve/grade first).
  if (rescanned > 0) line += ` — re-ran QC/solve/grade on ${rescanned}`;
  // Only present when the auto-edit option was used (finished pictures, not linear).
  if (autoEdited > 0) {
    line += ` — auto-edited ${autoEdited}`;
    // Says *why* a batch nobody asked to auto-edit auto-edited some runs: those
    // targets were already showing a finished picture, and the newest run is the
    // one every wall surface shows, so leaving them linear would have flattened
    // them. Silent when nothing needed it, and when the switch was on (then
    // every restack was going to be finished regardless).
    if (keptFinished > 0 && keptFinished < autoEdited) {
      line += ` (${keptFinished} to keep a finished picture finished)`;
    } else if (keptFinished > 0) {
      line += " to keep finished pictures finished";
    }
  }
  // A picture the owner finished by hand is never replaced by a batch: it stays
  // on the wall (pinned) and the deeper restack waits in History, where the
  // Target page offers it as a cleaner cover. Named, because "restacked N" alone
  // would leave him wondering why those cards did not change (issue #903, the
  // other way round).
  if (keptDisplayed > 0) {
    const which = keptNames.length > 0 && keptNames.length <= 4
      ? ` (${keptNames.join(", ")})`
      : "";
    line += keptDisplayed === 1
      ? ` — kept 1 picture you finished yourself on the wall${which}; its deeper restack is in History`
      : ` — kept ${keptDisplayed} pictures you finished yourself on the wall${which}; their deeper restacks are in History`;
  }
  // A cover the app itself had pinned (a Combine keeping the deep picture over
  // a carried one-night stack) is lifted once the deeper run exists, so the
  // fresh picture is the one shown. Silent when none was.
  if (coverAdvanced > 0) {
    line += coverAdvanced === 1
      ? " — 1 target now shows its new, deeper picture in place of a cover the app had pinned"
      : ` — ${coverAdvanced} targets now show their new, deeper pictures in place of covers the app had pinned`;
  }
  // His own saved edit was copied onto the deeper restack, so he does not have
  // to redo it — but only *saved* there, not rendered (the picture on the wall
  // is unchanged), so the line says where to see it. Silent when none was.
  if (carriedEdits > 0) {
    line += carriedEdits === 1
      ? " — copied your saved edit onto 1 new restack; open it in the editor to see your look on the deeper stack"
      : ` — copied your saved edits onto ${carriedEdits} new restacks; open them in the editor to see your look on the deeper stacks`;
  }
  if (skipped > 0) line += ` — ${skipped} already up to date`;
  if (failed.length) line += ` — ${failed.length} failed`;
  return { line: `${line}.`, failed, failedGroups };
}

// What each "left alone" reason of the two finish-with-Auto jobs is called —
// the same words Settings → Maintenance used when it offered the button, so the
// result reads back what the offer promised. A reason not named here (the
// repair's `never_finished`: flat pictures the app never finished, which the
// other button is for) is not counted, as the offer did not count it either.
const FINISH_LEFT_ALONE: [string, (n: number) => string][] = [
  ["has_edit", (n) => `${n} with an edit you saved`],
  ["by_hand", (n) => `${n} you finished yourself`],
  ["cover_pinned", (n) => `${n} you pinned as the cover`],
  ["auto_edit_off", (n) => `${n} with auto-editing turned off`],
];

// The job's own "it did nothing" reason (`_auto_edit_process_run` returned
// None): the stacked file is gone, or the picture now carries a recipe the app
// did not bake — so Auto refused to write over it.
const FINISH_SKIPPED =
  "Left as it was — its stacked file is missing, or it now has an edit the app didn't make.";

/** Plain-language outcome of a finished "Finish my unedited pictures" or "Give
 * back pictures a restack flattened" job (pure, tested).
 *
 * Settings → Maintenance starts either one and then *sends the user here* —
 * so this row is the only place they learn how many pictures were finished,
 * which ones were deliberately left alone, and which ones failed. Before this,
 * a finished row said nothing but its step count. */
export function finishPicturesSummary(kind: string, r: Record<string, unknown>): {
  line: string; leftAlone: string | null; failedGroups: BatchFailureGroup[]; finished: number;
} {
  const names = Array.isArray(r.refinished) ? r.refinished
    : Array.isArray(r.finished) ? r.finished : [];
  const finished = names.length;
  const failedEntries = (Array.isArray(r.failed) ? r.failed : [])
    .map((f) => (f && typeof f === "object" ? f as Record<string, unknown> : null))
    .filter((f): f is Record<string, unknown> => f !== null && Boolean(f.target ?? f.name))
    .map((f) => {
      const error = String(f.error ?? "");
      return {
        name: String(f.name ?? f.target),
        // Said in words, not as the engine's "skipped: …" note.
        error: error.startsWith("skipped:") ? FINISH_SKIPPED : error,
        kind: null,
      };
    });
  const failedGroups = groupBatchFailures(failedEntries);
  const pics = (n: number) => `${n} picture${n === 1 ? "" : "s"}`;
  const verb = kind === "refinish_pictures" ? "Re-finished" : "Finished";
  let line = finished === 0 && failedEntries.length === 0 && !r.cancelled
    ? "There was nothing left to finish"
    : `${verb} ${pics(finished)} with Auto`;
  if (r.cancelled) line += " (cancelled early)";
  if (failedEntries.length) line += ` — ${failedEntries.length} could not be finished`;
  const leftObj = r.left_alone && typeof r.left_alone === "object"
    ? r.left_alone as Record<string, unknown> : {};
  const parts = FINISH_LEFT_ALONE
    .map(([key, say]) => {
      const v = leftObj[key];
      const n = Array.isArray(v) ? v.length : 0;
      return n > 0 ? say(n) : null;
    })
    .filter((p): p is string => p !== null);
  return {
    line: `${line}.`,
    leftAlone: parts.length ? `Left alone: ${parts.join(", ")}.` : null,
    failedGroups,
    finished,
  };
}

/** Plain-language outcome of a finished batch export, `editor_batch` (pure,
 * tested).
 *
 * Two buttons start it — the Gallery's "Apply preset to selected" and the
 * dashboard's "export every edit I saved" — and the Gallery one *sends the user
 * here*. The job isolates each picture's failure and still finishes "done", so
 * a batch whose every picture failed (a source FITS gone missing, the disk
 * full) used to read as a success with a "View 0 in Gallery" button and not a
 * word about why nothing came out. This says how many were made, groups the
 * failures by cause in the words a single job gets, and names the pictures. */
export function batchExportSummary(r: Record<string, unknown>): {
  line: string; failedGroups: BatchFailureGroup[]; exported: number;
} {
  const exported = Array.isArray(r.exported) ? r.exported.length : 0;
  const errObj = r.errors && typeof r.errors === "object" && !Array.isArray(r.errors)
    ? r.errors as Record<string, unknown> : {};
  const failedEntries = Object.entries(errObj).map(([key, err]) => {
    // Keyed "<target>:<run id>" by `submit_editor_batch`; a key without a run id
    // (or an older shape) is shown as it came.
    const cut = key.lastIndexOf(":");
    const name = cut > 0 && key.slice(cut + 1)
      ? `${key.slice(0, cut)} (stack ${key.slice(cut + 1)})` : key;
    return { name, error: typeof err === "string" ? err : "", kind: null };
  });
  const failedGroups = groupBatchFailures(failedEntries);
  let line = exported === 0 && failedEntries.length === 0
    ? "There was nothing to export"
    : `Made ${exported} new edited picture${exported === 1 ? "" : "s"}`;
  if (failedEntries.length) {
    line += exported === 0 && failedEntries.length > 1
      ? ` — none of the ${failedEntries.length} could be made`
      : ` — ${failedEntries.length} could not be made`;
  }
  return { line: `${line}.`, failedGroups, exported };
}

/** Plain-language outcome of the boot-time "Trimming the ragged border off your
 * older pictures" job, `unedited_preview_trim` (pure, tested).
 *
 * The app queues it by itself at start-up (`submit_unedited_preview_trim_backfill`)
 * — nobody pressed a button — so a finished row that says only its step count
 * leaves the owner wondering what just changed under his Gallery cards. This
 * says how many targets had a picture trimmed, which could not be read, and that
 * both an unread target and a cancelled run's leftovers are offered again at the
 * next start (the backfill stamps a target only once it was fully offered). */
export function previewTrimSummary(r: Record<string, unknown>): {
  line: string;
  trimmed: string[];
  failed: string[];
  retry: string | null;
} {
  const names = (v: unknown) => (Array.isArray(v) ? v : [])
    .filter((s): s is string => typeof s === "string" && s.length > 0);
  const trimmed = names(r.trimmed_targets);
  const failed = names(r.failed);
  const n = trimmed.length;
  let line = n === 0
    ? "Nothing needed trimming — your older pictures already match their Full-res PNG"
    : `Trimmed the ragged border off the older pictures of ${n} target${n === 1 ? "" : "s"}, `
      + "so their cards, share and wallpaper images match their Full-res PNG";
  if (r.cancelled) line += " (cancelled early)";
  if (failed.length) {
    line += ` — ${failed.length} target${failed.length === 1 ? "" : "s"} could not be read`;
  }
  const retry = failed.length || r.cancelled
    ? "Anything not reached is tried again the next time the app starts. Your stacks and edits were not touched."
    : null;
  return { line: `${line}.`, trimmed, failed, retry };
}

/** Plain-language outcome of the boot-time "Running a read-only check on your
 * library" job, `diagnostics` (pure, tested).
 *
 * Like the border trim, the app queues it by itself after an update
 * (`webapp.diagnostics.submit_pending_diagnostics`) — nobody pressed a button —
 * so a finished row with only a step count leaves the owner wondering what the
 * app just did to his library. This says the one thing he needs: how many checks
 * ran, that they only read (nothing was changed), and that one which could not
 * run on this library is not retried. */
export function diagnosticsSummary(r: Record<string, unknown>): string {
  const ran = (Array.isArray(r.ran) ? r.ran : [])
    .filter((x): x is Record<string, unknown> => !!x && typeof x === "object");
  const n = ran.length;
  const failed = ran.filter((x) => x.status === "error").length;
  if (n === 0) {
    return "No library checks were waiting to run. Nothing in your library was changed.";
  }
  let line = `Ran ${n} read-only check${n === 1 ? "" : "s"} on your library, which help `
    + "improve the app — they only read your frames, and nothing in your library was changed";
  if (failed) {
    line += failed === n
      ? `. ${n === 1 ? "It couldn't" : "None of them could"} run on this library, and won't be tried again`
      : `. ${failed} of them couldn't run on this library, and won't be tried again`;
  }
  return `${line}.`;
}

/** Plain-language outcome of a finished one-click "Process target" job (pure,
 * tested). Mirrors `reprocessSummary` for the single-target chain: says whether a
 * master was produced and, when it wasn't, why — so the user isn't left with a
 * bare "done" and no idea where the result is (or why there isn't one). */
export function processTargetSummary(r: Record<string, unknown>): {
  line: string; stacked: boolean; thin: ThinStackWarning | null;
  cleaned: string | null; storage: { title: string; message: string } | null;
  calMismatch: string | null;
  starMatched: string | null;
} {
  const stacked = Boolean(r.stacked);
  const solved = Number(r.solved_accepted ?? 0);
  const graded = Number(r.auto_graded ?? 0);
  if (stacked) {
    const stack = r.stack && typeof r.stack === "object"
      ? (r.stack as Record<string, unknown>) : {};
    const used = Number(stack.n_frames_used ?? 0) || solved;
    // "Add new subs to the last stack" (opt-in per target): say that this run
    // only read tonight's subs, or the owner can't tell why it took minutes.
    const added = Math.max(0, Number(stack.incremental_added ?? 0) || 0);
    let line = added > 0
      ? `Added ${added} new sub${added === 1 ? "" : "s"} to the last stack `
        + `(${used} in the picture now)`
      : `Stacked ${used} frame${used === 1 ? "" : "s"} into a new master`;
    if (graded > 0) line += ` (auto-grade dropped ${graded})`;
    // A thin auto-stack (≤4 subs on one part of the picture) is the owner's
    // "gibberish" case: the Jobs page would otherwise cheerfully report a green
    // "Stacked 1 frame" with a View-result link and no hint the picture is just
    // noise. Surface the same honest heads-up the Target page shows, right where
    // the result lands — and read it per *pixel*, from the run's own
    // `field_fulls`, or a 3x3 raster one sub deep reports "Stacked 9 frames"
    // with no warning at all while the Target page calls it a single sub.
    const thin = thinStackWarning(
      used,
      typeof stack.field_fulls === "number" ? stack.field_fulls : null,
    );
    // Name the invisible outlier-rejection clean-up (e.g. the lone satellite/
    // plane trail a small walk-away auto-stack removed with min/max) — the honest
    // counterpart to "some frames were left out". Omit it on a thin stack, where
    // the "this is basically one noisy sub" warning is the message that matters.
    const cleaned = thin ? null : rejectionNote(
      typeof stack.rejection_mode === "string" ? stack.rejection_mode : null,
      typeof stack.rejection_fraction === "number" ? stack.rejection_fraction : null,
      Number(stack.n_frames_used ?? 0) || null,
      // …and the same `field_fulls` the thin-stack cue above reads, so the
      // min/max sentence names the depth that actually chose the method rather
      // than the target's total.
      typeof stack.field_fulls === "number" ? stack.field_fulls : null,
    );
    // The walk-away user's only cue that their subs didn't come off the disk
    // cleanly — files that weren't there at all (Stage-1 cache cleared while the
    // originals sit on an offline share, a drive unmounted) and files that were
    // there and blew up mid-read. Both diagnoses in ONE alert, because a share
    // that unmounts mid-scan produces both and they are one story about one
    // drive. Self-omits when everything read fine, and on an older backend that
    // doesn't report the counts.
    const storage = storageTroubleAlert(
      Number(stack.n_unreadable ?? 0) || 0,
      Number(stack.n_read_errors ?? 0) || 0,
      Number(stack.n_read_recovered ?? 0) || 0,
      Number(stack.n_offered ?? 0) || 0,
    );
    // A master dark that *was* applied but doesn't match these subs (wrong
    // exposure, or shot at a very different sensor temperature) over/under-
    // subtracts its pedestal on every frame. The engine has always measured it
    // and written it to the server log — which is exactly the place a walk-away
    // user never looks — so say it where the finished picture lands.
    const calMismatch = calibrationMismatchNote(stack.calibration_warnings);
    // Where the extra depth came from, when "Include subs that aren't located
    // yet" was on: those subs were positioned from a neighbour rather than found
    // in the sky, and a picture that is suddenly twice as deep should say so.
    const starMatched = starMatchedNote(
      stack.n_star_matched, stack.n_frames_used,
    );
    return {
      line: `${line}.`, stacked, thin, cleaned, storage, calMismatch, starMatched,
    };
  }
  const reason = typeof r.stack_skipped_reason === "string"
    ? r.stack_skipped_reason : null;
  let line: string;
  if (reason === "cancelled") {
    line = "Cancelled before stacking.";
  } else if (reason === "no_solved_frames") {
    line = "Checked and solved, but no frames could be plate-solved yet — "
      + "so there was nothing to stack.";
  } else {
    line = "Finished, but no stack was produced.";
  }
  return {
    line, stacked, thin: null, cleaned: null, storage: null, calMismatch: null,
    starMatched: null,
  };
}

/** Plain-language credit when part of a stack's depth came from subs the app
 * placed by recognising their stars, rather than by locating each one in the sky
 * (pure, tested).
 *
 * `star_match_unsolved` is off by default, so this is silent on every ordinary
 * run. When it is on it matters: the picture can be several times deeper than the
 * user's last one, and the reason is that some of its subs were positioned from a
 * neighbour rather than measured against the sky — which is an honest thing to
 * know about a picture and a useless thing to have to go and find out. Returns
 * null for 0, for junk, and for a backend that doesn't report the count. */
export function starMatchedNote(n: unknown, used: unknown): string | null {
  const matched = Math.max(0, Number(n ?? 0) || 0);
  if (matched <= 0) return null;
  const total = Math.max(matched, Number(used ?? 0) || 0);
  const one = matched === 1;
  return `${one ? "1 sub" : `${matched} subs`} of the ${total} in this picture `
    + `${one ? "was" : "were"} lined up by recognising ${one ? "its" : "their"} `
    + `stars, because the app couldn't read the sky in ${one ? "it" : "them"} — so `
    + `${one ? "its" : "their"} position comes from a sub it could read, not from `
    + "the sky itself.";
}

/** The run's master-vs-subs calibration mismatches as one sentence, or null when
 * everything matched (pure, tested).
 *
 * The engine writes these already-plain-language sentences ("Master dark is 30s
 * but your subs are 10s — its pedestal will be over-subtracted on every frame…"),
 * so this only joins and guards them. Returns null for an older backend that
 * doesn't report the field, a non-list value, and a list of nothing but blanks. */
export function calibrationMismatchNote(warnings: unknown): string | null {
  if (!Array.isArray(warnings)) return null;
  const parts = warnings
    .filter((w): w is string => typeof w === "string")
    .map((w) => w.trim())
    .filter(Boolean);
  return parts.length ? parts.join(" ") : null;
}

/** Plain-language note when some of a target's subs had no file on disk at all
 * when the stack ran, so they couldn't be combined (pure, tested).
 *
 * `readable_frame_path` falls back from the Stage-1 cache to the original
 * source, and the stacker quietly skips a frame with neither — so a cleared
 * cache plus an offline NAS share (or an unmounted drive) silently thins the
 * stack. The engine now counts them up front; this turns the count into the one
 * sentence that names the cause *and* the fix. Returns null when nothing was
 * missing, or when the count/total isn't reported (older backend). */
export function missingSubsNote(nUnreadable: number, nOffered: number): string | null {
  if (!Number.isFinite(nUnreadable) || nUnreadable <= 0) return null;
  if (!Number.isFinite(nOffered) || nOffered <= 0) return null;
  const missing = Math.min(Math.round(nUnreadable), Math.round(nOffered));
  const nf = (n: number) => n.toLocaleString();
  return `${nf(missing)} of ${nf(nOffered)} subs couldn't be read — their files `
    + "weren't on disk. If they live on a drive or network share, check it's "
    + "connected, then scan and stack again.";
}

/** Plain-language note when some subs' files *were* on disk and then failed
 * mid-read, so the stacker recorded a per-frame error for them (pure, tested).
 *
 * The sibling of `missingSubsNote`: that one is "the file wasn't there", this one
 * is "the file was there and the read blew up" — a flaking network share, a bad
 * sector, a half-written file. The engine has always recorded these as raw
 * per-file strings in the run's `errors` list, which no screen reads, so a night
 * of dropped reads reached the owner only as an unexplained thin stack. This
 * turns the count into the one sentence that names the cause and the fix, and
 * says how many read fine on the run's other pass — those subs *are* in the
 * picture, which is the difference between "check the drive tomorrow" and "your
 * night is gone". Returns null when nothing errored, or when the counts aren't
 * reported (older backend). */
export function readErrorsNote(
  nReadErrors: number, nRecovered: number, nOffered: number,
): string | null {
  if (!Number.isFinite(nReadErrors) || nReadErrors <= 0) return null;
  if (!Number.isFinite(nOffered) || nOffered <= 0) return null;
  const errored = Math.min(Math.round(nReadErrors), Math.round(nOffered));
  const recovered = Number.isFinite(nRecovered)
    ? Math.min(Math.max(Math.round(nRecovered), 0), errored) : 0;
  const nf = (n: number) => n.toLocaleString();
  const subs = `${nf(errored)} sub${errored === 1 ? "" : "s"}`;
  const lead = `${subs} hit a read error while stacking`;
  const recoveredClause = recovered > 0
    ? recovered === errored
      ? ` — all of them read fine on the second try, so they're in your picture`
      : ` — ${nf(recovered)} of them read fine on the second try, so those are `
        + `in your picture`
    : "";
  return `${lead}${recoveredClause}. The files are there but didn't read `
    + "cleanly — worth checking the drive or network share they live on.";
}

/** The run's storage trouble as ONE alert — title and body — or null when every
 * sub read fine (pure, tested).
 *
 * `missingSubsNote` and `readErrorsNote` are deliberately different diagnoses
 * ("the file wasn't there" vs. "the file was there and the read blew up"), and on
 * a healthy install at most one ever fires. But a share that unmounts mid-scan
 * fires **both**, and two stacked yellow alerts that each end by telling the owner
 * to go check the same drive read as two problems and bury the one action under
 * twice the words. When both fire this composes them into a single alert that
 * keeps the two counts and their two causes distinct — they really are different
 * failures — and says the shared fix once. When only one fires it is that note,
 * unchanged, under its own title.
 *
 * Both underlying helpers stay exported and untouched: History renders them as
 * separate lines beside its align clause, where the one-story problem doesn't
 * arise. */
export function storageTroubleAlert(
  nUnreadable: number, nReadErrors: number, nRecovered: number, nOffered: number,
): { title: string; message: string } | null {
  const missing = missingSubsNote(nUnreadable, nOffered);
  const readErrors = readErrorsNote(nReadErrors, nRecovered, nOffered);
  if (!missing && !readErrors) return null;
  if (missing && !readErrors) {
    return { title: "Some subs couldn't be read", message: missing };
  }
  if (readErrors && !missing) {
    return { title: "Some subs didn't read cleanly", message: readErrors };
  }
  // Both. Rebuild the clauses rather than concatenating the two notes, so the
  // "check the drive" sentence is said once instead of twice.
  const offered = Math.round(nOffered);
  const gone = Math.min(Math.round(nUnreadable), offered);
  const errored = Math.min(Math.round(nReadErrors), offered);
  const recovered = Number.isFinite(nRecovered)
    ? Math.min(Math.max(Math.round(nRecovered), 0), errored) : 0;
  const nf = (n: number) => n.toLocaleString();
  const recoveredClause = recovered > 0
    ? recovered === errored
      ? " (all of them read fine on the second try, so they're in your picture)"
      : ` (${nf(recovered)} of them read fine on the second try, so those are `
        + "in your picture)"
    : "";
  return {
    title: "Trouble reading your subs",
    message: `${nf(gone)} of ${nf(offered)} subs couldn't be read at all — their `
      + `files weren't on disk. Another ${nf(errored)} sub`
      + `${errored === 1 ? " was" : "s were"} there but hit a read error while `
      + `stacking${recoveredClause}. Both point at the same place: check the drive `
      + "or network share these files live on is connected, then scan and stack "
      + "again.",
  };
}

/** How many subs the stack-then-solve bootstrap rescued in this job result, or
 * 0 when it never engaged (pure, tested).
 *
 * The bootstrap only engages when *most* subs failed to plate-solve on their own:
 * it stacks the un-located ones into a deeper image, solves that once, and
 * propagates the result back. Single-target jobs (`qc_solve`, `process_target`)
 * carry the engine's own `bootstrap_propagated`; the whole-library scan reports
 * `bootstrap_rescued` as a per-target map. Both shapes are read here so one
 * helper covers every surface. */
export function bootstrapRescuedCount(r: Record<string, unknown>): number {
  const direct = Number(r.bootstrap_propagated ?? 0) || 0;
  const perTarget = r.bootstrap_rescued && typeof r.bootstrap_rescued === "object"
    ? Object.values(r.bootstrap_rescued as Record<string, unknown>)
        .reduce<number>((sum, n) => sum + (Number(n) || 0), 0)
    : 0;
  return Math.max(0, direct + perTarget);
}

/** How many of those subs were located by matching their *star patterns* rather
 * than by sliding a deeper image over them (pure, tested).
 *
 * The two answers rest on different evidence and only one of them can follow a
 * field that rotated overnight, so the credit below names whichever did the work.
 * A single number on every surface: the single-target jobs carry the engine's own
 * count, and the whole-library scan totals it across the batch. */
export function bootstrapStarMatchedCount(r: Record<string, unknown>): number {
  return Math.max(0, Number(r.bootstrap_star_matched ?? 0) || 0);
}

/** The plain-language credit for that rescue, or null when it didn't happen.
 *
 * Without this the beginner who turned the setting on (because their faint
 * targets came out noisy) just sees a suddenly-thicker stack with no idea why —
 * and the Target page's "N not located yet" badge silently drops instead of
 * saying what fixed it. Says what happened in one calm sentence, no jargon.
 *
 * "Matching the star patterns" is the honest words for the second way a sub gets
 * located: a scope on an alt-az mount turns the sky through a long session, and a
 * sub that has turned can't be placed by sliding a deeper image over it — it is
 * placed by recognising the same stars in a new arrangement. Saying "combined
 * into a deeper image" for those would be describing something that didn't
 * happen. */
export function bootstrapRescueNote(r: Record<string, unknown>): string | null {
  const n = bootstrapRescuedCount(r);
  if (n <= 0) return null;
  const starred = Math.min(bootstrapStarMatchedCount(r), n);
  const pattern = n === 1 ? "its star pattern" : "their star patterns";
  const how = starred >= n
    ? `by matching ${pattern} to a sub the app could already place`
    : starred > 0
      ? `by combining your un-located frames into a deeper image (${starred} of `
        + "them by matching star patterns, for the part of the night the sky had "
        + "turned)"
      : "by combining your un-located frames into a deeper image";
  return n === 1
    ? `Located 1 more sub ${how} — it's in your stack now.`
    : `Located ${n} more subs ${how} — they're in your stack now.`;
}

/** Plain-language outcome of a finished "Try harder to locate these" job, or
 * null when there is nothing to say (pure, tested).
 *
 * That job runs only the deep-image rescue — no QC pass, no per-sub solve — so
 * none of the `qc_*`/`solve_*` counters exist on its result and `qcSolveSummary`
 * would (correctly) say nothing. Its whole outcome is `bootstrap_propagated`
 * when it worked, and the engine's own `bootstrap_reason` when it didn't. The
 * success line is `bootstrapRescueNote`'s, so the two surfaces cannot end up
 * congratulating the user in two different voices; this is the *failure* half,
 * which no surface had before because the rescue used to be a silent passenger
 * on a bigger job.
 *
 * Reasons are matched on the engine's stable phrases rather than reproduced, and
 * anything unrecognised falls back to one honest generic sentence — a new reason
 * string must never leave a finished job saying nothing at all. */
export function rescueUnsolvedNote(r: Record<string, unknown>): string | null {
  if (bootstrapRescuedCount(r) > 0) return null;  // bootstrapRescueNote speaks
  const reason = typeof r.bootstrap_reason === "string" ? r.bootstrap_reason : "";
  if (reason.includes("enough subs already solved")) {
    return "Nothing to do — enough of your subs are already located in the sky.";
  }
  if (reason.includes("too few unsolved subs")) {
    return "There aren't enough un-located subs to combine into a deeper image "
      + "yet. Shoot more of this target and try again.";
  }
  if (reason.includes("too few readable subs")) {
    return "Your un-located subs couldn't be read from disk — check that the "
      + "drive holding them is connected, then try again.";
  }
  if (reason.includes("too few subs registered")) {
    return "Your un-located subs couldn't be lined up with each other, so a "
      + "deeper image couldn't be built from them. This usually means they "
      + "aren't all pointing at the same thing.";
  }
  return "Couldn't locate them this time — the deeper image built from your "
    + "un-located subs still couldn't be placed in the sky. They're unchanged, "
    + "so nothing was lost.";
}

/** Plain-language outcome of a finished "Quality check & plate-solve" job
 * (pure, tested), or null when the result carries nothing to report.
 *
 * Every other finished job kind states its outcome in plain language; this one
 * used to show a bare "done" unless the stack-then-solve bootstrap happened to
 * engage, so a user who pressed "Check & locate" and waited had no idea what
 * came of it.
 *
 * Honest about the numbers: `solve_done`/`qc_done` are *progress* counters
 * (frames attempted), so a field where every solve failed still finishes with
 * `solve_done === solve_total`. The located figure therefore comes from
 * `solve_ok` — the count of frames that really came back with a usable plate
 * solution — and the whole located clause is omitted on an older backend that
 * doesn't report it, rather than passing off "attempted" as "located". */
export function qcSolveSummary(r: Record<string, unknown>): string | null {
  const n = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const qcTotal = n(r.qc_total);
  const solveTotal = n(r.solve_total);
  if (qcTotal == null && solveTotal == null) return null;  // older backend

  const sentences: string[] = [];
  if (qcTotal != null && qcTotal > 0) {
    sentences.push(`Checked ${qcTotal} sub${qcTotal === 1 ? "" : "s"}.`);
  }
  const ok = n(r.solve_ok);
  if (solveTotal != null && solveTotal > 0 && ok != null) {
    const missed = Math.max(0, solveTotal - ok);
    if (missed === 0) {
      sentences.push(solveTotal === 1
        ? "Located it in the sky."
        : `Located all ${solveTotal} of them in the sky.`);
    } else if (ok > 0) {
      sentences.push(`Located ${ok} of ${solveTotal} in the sky — ${missed} `
        + "couldn't be placed.");
    } else {
      sentences.push(solveTotal === 1
        ? "It couldn't be placed in the sky."
        : `None of the ${solveTotal} could be placed in the sky.`);
    }
  }
  if (!sentences.length) {
    // Everything had already been checked and located: a real, reassuring
    // outcome rather than a bare "done".
    return "Everything was already checked and located — nothing new to do.";
  }
  return sentences.join(" ");
}

/** The follow-up guidance for a Check & locate job that left a lot of subs
 * un-located, or null when there's nothing worth saying (pure, tested).
 *
 * An un-located sub can't stack, so a mostly-failed solve is the single most
 * common reason a beginner's picture stays thin and noisy — and the app already
 * has the cure (the deep-image rescue). Only speaks up when the miss rate
 * is high enough to actually be the problem; a couple of stragglers on an
 * otherwise good night are normal and get no lecture. Stays silent when the
 * bootstrap already rescued them — that note says its own piece.
 *
 * Deliberately describes the *capability* rather than issuing an instruction:
 * the two ways to reach it are rendered beneath this sentence, and one of them
 * (`TryHarderButton`) self-hides on a target where the rescue would stand down.
 * A "press the button below" that pointed at nothing would be worse than the
 * plain description, so the sentence reads correctly either way. */
export function qcSolveNudge(r: Record<string, unknown>): string | null {
  const total = typeof r.solve_total === "number" ? r.solve_total : 0;
  const ok = typeof r.solve_ok === "number" ? r.solve_ok : null;
  if (ok == null || total <= 0) return null;
  const missed = Math.max(0, total - ok);
  if (missed === 0 || missed < total / 2) return null;
  if (bootstrapRescuedCount(r) > 0) return null;
  return "Subs that can't be placed in the sky are left out of your stack. "
    + "This is usual on a faint or star-poor target — the app can combine the "
    + "un-located subs into one deeper image and locate them together instead "
    + "of one at a time, either on request or, with \"Rescue faint fields with "
    + "a deep-image solve\" in Settings, by itself every time.";
}

/** How many subs auto-grade *put back* in this job result, or 0 when it gave
 * none back (pure, tested).
 *
 * Auto-grade reconsiders its own earlier rejections on every re-grade: a sub it
 * dropped against a small, noisy population stops being an outlier once the rest
 * of the night arrives, and gets re-accepted. Single-target jobs (`qc_solve`,
 * `process_target`) carry a plain count; the whole-library scan reports a
 * per-target map. Both shapes are read here so one helper covers every surface. */
export function autoRegradedBackCount(r: Record<string, unknown>): number {
  const v = r.auto_regraded_back;
  if (v && typeof v === "object") {
    return Math.max(0, Object.values(v as Record<string, unknown>)
      .reduce<number>((sum, n) => sum + (Number(n) || 0), 0));
  }
  return Math.max(0, Number(v ?? 0) || 0);
}

/** The plain-language note for that re-accept, or null when nothing came back.
 *
 * The app says so when auto-grade takes a sub away ("auto-grade dropped 3"), so
 * it should say so when it gives one back — otherwise the frame simply
 * reappears and the counts the user remembers stop adding up. */
export function autoRegradedBackNote(r: Record<string, unknown>): string | null {
  const n = autoRegradedBackCount(r);
  if (n <= 0) return null;
  return n === 1
    ? "Put 1 sub back: with more of your night to compare against, it's no "
      + "longer an outlier."
    : `Put ${n} subs back: with more of your night to compare against, they're `
      + "no longer outliers.";
}

/** One folder a scan passed over: either "the Seestar's own finished picture"
 * while holding files the device's naming can't vouch for, or another stacking
 * program's working folder skipped by name (see `skippedFolderCopy.ts`). */
export type SkippedFolder = {
  name: string;
  nFiles: number;
  nUnrecognised: number;
  /** The folder on disk, as the server named it. Posted back verbatim as a
   *  scan root to bring the folder in; empty when an older backend didn't send
   *  one, in which case the folder is still *reported*, just not actionable. */
  path: string;
  /** Which rule skipped it; `device_output` on an older backend that sends none. */
  reason: SkipReason;
};

/** The folders this scan skipped that it can't fully explain (pure, tested).
 *
 * A folder named `<T>/` sitting beside `<T>_sub/` is the Seestar's on-device
 * stacked picture, and skipping it is right — stacking a finished image in with
 * the raw subs would be nonsense. But the skip never looked at what was inside,
 * and it never said anything: a plainly-named folder of a user's *own* subs that
 * happens to share a name with a Seestar `_sub` folder vanished from the scan
 * without a word, however many frames it held. The backend only reports a folder
 * here when some of its files aren't named like the device's own output
 * (`Stacked*.fit`), so on a healthy Seestar library this is always empty and the
 * user is told nothing. Behaviour is unchanged either way — this reports, it
 * doesn't act. */
export function skippedFolders(r: Record<string, unknown>): SkippedFolder[] {
  const raw = Array.isArray(r.skipped_folders) ? r.skipped_folders : [];
  return raw.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const e = entry as Record<string, unknown>;
    const name = typeof e.name === "string" ? e.name : "";
    const nFiles = Number(e.n_files ?? 0) || 0;
    const nUnrecognised = Number(e.n_unrecognised ?? 0) || 0;
    const path = typeof e.path === "string" ? e.path : "";
    const reason = skipReasonOf(e.reason);
    // A device-output skip is only worth a word when the device's naming can't
    // vouch for what is inside; a temp folder is always worth one, because the
    // rule is a guess about another program's directory and this report is the
    // only place the "bring it in" override is offered.
    if (!name || (nUnrecognised <= 0 && reason !== "temp_folder")) return [];
    return [{ name, nFiles, nUnrecognised, path, reason }];
  });
}

/** One target's unreadable subs, as the scan reported them. */
export type UnreadableSubs = {
  /** The target's display name, for the sentence. */
  target: string;
  /** Its safe name, for the link; "" on an older backend that sent none. */
  safe: string;
  /** How many of its files could not be read. */
  n: number;
  /** A few of their file names — the scan caps this, so it is a sample of `n`,
   *  never the whole list. Empty on an older backend. */
  examples: string[];
};

/** How many targets the alert names before it stops listing them. A whole
 *  archive of damaged files must read as one short block, not a wall. */
const UNREADABLE_TARGETS_NAMED = 6;

/** Subs the scan could not read at all (pure, tested).
 *
 * A file whose FITS header won't parse never becomes a frame row, so it leaves
 * no trace in the library: nothing to look at in the Frames table, no reject
 * reason, no count. The scanner has always tallied these, and until now the
 * tally was rendered in exactly one place — the legacy desktop dialog — so on
 * the container install this app actually ships as, an unreadable sub was
 * dropped in silence, retried on the next scan, and dropped in silence again,
 * forever. (Measured on the owner's library, 2026-09-17: six subs across five
 * targets, on disk since May, in no `frames` table, none of them ever
 * mentioned.)
 *
 * Returns null when the scan read everything — which is every healthy scan, so
 * this says nothing at all on an ordinary night. Malformed entries are dropped
 * rather than rendered as "undefined", and a total is recomputed from the rows
 * so the headline can never disagree with the list under it.
 */
export function unreadableSubs(
  r: Record<string, unknown>,
): { total: number; targets: UnreadableSubs[]; named: UnreadableSubs[]; rest: number } | null {
  const raw = Array.isArray(r.unreadable_targets) ? r.unreadable_targets : [];
  const targets: UnreadableSubs[] = raw.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const e = entry as Record<string, unknown>;
    const n = Number(e.n ?? 0) || 0;
    if (n <= 0) return [];
    const examples = Array.isArray(e.examples)
      ? e.examples.filter((x): x is string => typeof x === "string" && !!x)
      : [];
    return [{
      target: typeof e.target === "string" ? e.target : "",
      safe: typeof e.safe === "string" ? e.safe : "",
      n,
      examples,
    }];
  });
  if (!targets.length) return null;
  const named = targets.slice(0, UNREADABLE_TARGETS_NAMED);
  return {
    total: targets.reduce((sum, t) => sum + t.n, 0),
    targets,
    named,
    rest: targets.length - named.length,
  };
}

/** One target's line inside the unreadable-subs alert (pure, tested). Names the
 *  files when the backend sent any, because "2 files in M 101_sub" sends someone
 *  to a folder while a file name sends them to the file. */
export function unreadableSubsLine(t: UnreadableSubs): string {
  const files = `${t.n} file${t.n === 1 ? "" : "s"}`;
  if (!t.examples.length) return ` — ${files}`;
  const shown = t.examples.join(", ");
  const more = t.n > t.examples.length ? ", and more" : "";
  return ` — ${files}: ${shown}${more}`;
}

/** How many video folders the line names before it just counts them. A whole
 *  archive dropped in at once has to read as one short sentence. */
const VIDEO_FOLDERS_NAMED = 3;

/** The "your video capture went somewhere useful" signpost (pure, tested).
 *
 * The scanner walks past `<T>_video/` folders as deliberately as it walks past
 * the Seestar's own stacked output, and just as wordlessly — so someone who
 * copies their whole Seestar share in reads "40 subs added" and never learns
 * their `Lunar_video` was passed over. Unlike the bare-folder skip there is
 * somewhere to send them: the Moon & Sun page stacks exactly these clips.
 *
 * Returns null once there is nothing to say. The backend only lists captures
 * that have neither a stacked still nor a quicklook, so this goes quiet as soon
 * as the user has actually opened one — it is a signpost, not a standing nag.
 *
 * A single capture names what it is when the server is confident of the kind
 * ("that's a Moon video"); `label` is null for a folder whose prefix doesn't
 * say, and then it stays the generic "a video capture" rather than guessing.
 *
 * The link text is the caller's, so this stays a pure string: it returns the
 * lead sentence plus whether to say "it" or "them". */
export function videoFoldersNote(
  r: Record<string, unknown>,
): { lead: string; plural: boolean } | null {
  const raw = Array.isArray(r.video_folders) ? r.video_folders : [];
  const found = raw.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const e = entry as Record<string, unknown>;
    if (typeof e.name !== "string" || !e.name) return [];
    return [{ name: e.name, label: typeof e.label === "string" ? e.label : "" }];
  });
  if (!found.length) return null;
  const shown = found.slice(0, VIDEO_FOLDERS_NAMED).map((f) => `"${f.name}"`);
  const rest = found.length - shown.length;
  const listed = rest > 0 ? `${shown.join(", ")} and ${rest} more` : shown.join(", ");
  const kind = found[0].label ? `a ${found[0].label} video` : "a video capture";
  const lead = found.length === 1
    ? `Skipped ${listed} — that's ${kind}, not deep-sky subs.`
    : `Skipped ${found.length} video folders (${listed}) — those are video `
      + "captures, not deep-sky subs.";
  return { lead, plural: found.length !== 1 };
}

/** Plain-language outcome of a finished "Build master" job (pure, tested). A
 * beginner building a master from a Dark/Flat folder should see how many of
 * their frames were actually combined — and, when some were set aside (wrong
 * size / unreadable), how many and why — rather than a bare "done" hiding a
 * silently smaller master. */
export function buildMasterSummary(r: Record<string, unknown>): string {
  const kind = typeof r.kind === "string" && r.kind ? r.kind : "master";
  const n = Number(r.n_frames ?? 0) || 0;
  const skipped = Number(r.n_skipped ?? 0) || 0;
  // A very large dark/flat set is evenly sampled down to a memory bound before
  // combining. That's a sound default, but it was only ever written to the log —
  // so someone who dropped 200 darks read "built from 64 frames" and reasonably
  // concluded 136 had failed. Say it, and say it as sufficiency rather than
  // loss: the frames weren't wasted, they just weren't needed.
  const supplied = Number(r.n_supplied ?? 0) || 0;
  const sampled = supplied > n + skipped;
  let line = sampled
    ? `Built a master ${kind} from ${n} of the ${supplied} frames you gave`
      + " (evenly sampled across the whole set — plenty for a clean master)"
    : `Built a master ${kind} from ${n} frame${n === 1 ? "" : "s"}`;
  if (skipped > 0) {
    const buckets = r.skipped_buckets && typeof r.skipped_buckets === "object"
      ? (r.skipped_buckets as Record<string, unknown>) : {};
    const parts = Object.entries(buckets)
      .filter(([, c]) => (Number(c) || 0) > 0)
      .map(([reason, c]) => `${Number(c)} ${reason}`);
    const detail = parts.length ? ` (${parts.join(", ")})` : "";
    line += ` · ${skipped} frame${skipped === 1 ? "" : "s"} set aside${detail}`;
    // "3 wrong exposure" is a fact, not a next step. A dark's whole content is
    // its exposure, so a folder holding two lengths holds two masters' worth of
    // frames — and the frames that were set aside are good ones the owner still
    // wants a master from. Say what to do with them. The same is true one
    // setting sideways: a dark or a bias is a photograph of a pedestal whose
    // size the *gain* sets, so a folder holding two gains is two folders too.
    const byLength = (Number(buckets["wrong exposure"]) || 0) > 0;
    const byGain = (Number(buckets["wrong gain"]) || 0) > 0;
    // Both at once is a folder someone has emptied two nights into; name both
    // rather than picking one, so the second re-run doesn't set frames aside
    // again for a reason this line never mentioned.
    const differing = byLength && byGain ? "a different length and gain"
      : byLength ? "a different length" : "a different gain";
    // A bias needs its own "because": it is the one master whose exposure rule
    // is not "match your subs" but "be zero". Saying "a bias only matches subs
    // of its own exposure" would be false — a bias is exposure-independent
    // where it is *applied*; what it cannot survive is a seconds-long frame in
    // the folder it is built from, which is dark current, not a read pedestal.
    const lengthBecause = kind === "bias"
      ? "a bias is the readout on its own, so a frame shot for seconds is dark "
        + "current rather than a bias"
      : `a ${kind} only matches subs of its own exposure`;
    const because = byLength && byGain
      ? (kind === "bias" ? `${lengthBecause}, and it carries the gain-dependent `
          + "readout pedestal too"
        : `a ${kind} only matches subs of its own exposure and gain`)
      : byLength ? lengthBecause
        : `a ${kind} carries the gain-dependent readout pedestal, and nothing `
          + `rescales it`;
    if (byLength || byGain) {
      return (
        `${line}. Those were shot at ${differing} — ${because}, so put them in `
        + `their own folder and build a second master from it.`
      );
    }
  }
  return `${line}.`;
}

/** What the built master's source frames said they were (`IMAGETYP`), as the
 * server's own sentence — or null when nothing said, which is the common case
 * for a camera that doesn't write the card and must stay silent rather than
 * guess. The wording is computed server-side (`calibration.header_kind_note`)
 * so the Calibration page and this panel can't drift apart; this only picks it
 * out of an untyped job result. Pure. */
export function jobHeaderNote(
  r: Record<string, unknown>,
): { severity: string; message: string } | null {
  return serverNote(r, "header_note");
}

/** The server's sentence about a master dark built across a wide sensor
 * temperature range — a folder holding a cold night and a warm one, which the
 * build otherwise reports as a clean success because a master stamps one
 * *median* temperature. Null when there is nothing to say, which is every
 * ordinary dark folder, every flat and bias, and every build made before the
 * range was recorded. Worded server-side
 * (`apply.dark_temperature_blend_warning`, via `calibration.master_temp_note`)
 * so this panel, the Calibration page and a run's own advisory all say the same
 * thing about one master. Pure. */
export function jobTempNote(
  r: Record<string, unknown>,
): { severity: string; message: string } | null {
  return serverNote(r, "temp_note");
}

/** One `{severity, message}` note off an untyped job result, or null when the
 * server didn't send one. Shared so the two notes above can't drift in how
 * defensively they read the same shape. */
function serverNote(
  r: Record<string, unknown>, key: string,
): { severity: string; message: string } | null {
  const note = r[key];
  if (!note || typeof note !== "object") return null;
  const { severity, message } = note as Record<string, unknown>;
  if (typeof message !== "string" || !message) return null;
  return { severity: severity === "warn" ? "warn" : "ok", message };
}

/** One target the walk-away auto-stack is holding back because too few of its
 * subs have been located (plate-solved) to make anything but single-frame
 * speckle — the `auto_stack_held_thin` entries the pipeline job records. */
export interface HeldForSubs {
  target: string; frames: number; min: number;
  /** On a **mosaic**, how many subs a typical part of the picture actually has.
   * The floor above is a statement about one pixel, and a mosaic's subs are
   * spread across its panels — so a target can clear `min` on count while every
   * pixel of it is one sub deep. Absent (0) on a single field, and on a scan
   * recorded by a build before the depth was measured. */
  panelDepth?: number;
  /** How many panels those subs are spread over (0 when not a mosaic). */
  panels?: number;
}

/** The per-target sentence under "not ready to auto-stack yet".
 *
 * Two different holds land in one list and they need different words: a single
 * field is waiting to be **located** (plate-solved), which is why the copy has
 * always pointed at Plate Solve — but a mosaic held on depth has every sub
 * located already and is waiting for more *time on each panel*. Telling a
 * mosaic owner to run Plate Solve would send them at a job with nothing to do. */
export function heldForSubsLine(h: HeldForSubs): string {
  if (h.panelDepth && h.panelDepth > 0) {
    const panels = h.panels && h.panels > 1 ? `${h.panels} panels` : "panels";
    return `: your ${h.frames} subs are spread over ${panels}, so a typical part `
      + `of the picture has only ${h.panelDepth} sub`
      + `${h.panelDepth === 1 ? "" : "s"} on it — needs ${h.min}.`;
  }
  return `: ${h.frames} of your subs located so far — needs ${h.min}.`;
}

/** One target the walk-away auto-stack is holding back because some of its subs
 * have **no file on disk right now** — a share that unmounted, a drive that
 * dropped out, a folder moved or archived mid-session. Stacking without them
 * would quietly publish a thinner, noisier picture than the one the target
 * already has, so the scan holds off and retries once the files come back
 * (`auto_stack_held_unreadable`). */
export interface HeldForFiles {
  target: string; offered: number; readable: number; unreadable: number;
  /** On a **mosaic**, how deep the subs that can still be *read* leave a typical
   * pixel. The count can look healthy while those readable subs are spread one
   * deep over the panels, which is the same substitution `panelDepth` above
   * corrects for the thin hold. Absent (0) on a single field, on the other hold
   * reasons, and on a scan recorded before the depth was measured. */
  panelDepth?: number;
  /** How many panels those readable subs are spread over (0 when not a mosaic). */
  panels?: number;
  /** How many of the mosaic's panels have subs but **none** readable — that part
   * of the picture would have gone missing. 0 on a single field, on the other
   * hold reasons, and on a scan recorded before it was measured. */
  panelsMissing?: number;
  /** Panels keeping fewer than half of their subs readable (`panels_thinned`). */
  panelsThinned?: number;
}

/** The per-target sentence under "some of your subs aren't on disk right now".
 *
 * The plain case is a count — how many of the target's subs went missing. On a
 * mosaic the count is not the story: the ones still readable can clear every
 * floor and still leave the picture one sub deep on each panel, and the owner
 * (a heavy mosaic user) is owed the number that describes the picture. Pure. */
export function heldForFilesLine(h: HeldForFiles): string {
  const head = `: ${h.unreadable} of ${h.offered} subs couldn't be read `
    + `(${h.readable} still readable)`;
  if (h.panelsMissing && h.panelsMissing > 0 && h.panels && h.panels > 1) {
    return `${head}, and none of the subs on ${h.panelsMissing} of its ${h.panels} `
      + "panels can be read — that part of the mosaic would have been missing "
      + "from the picture.";
  }
  if (h.panelsThinned && h.panelsThinned > 0 && h.panels && h.panels > 1) {
    return `${head}, and fewer than half of the subs on ${h.panelsThinned} of its `
      + `${h.panels} panels can be read — that part of the mosaic would have been `
      + "much grainier than in the picture.";
  }
  if (h.panelDepth && h.panelDepth > 0) {
    const panels = h.panels && h.panels > 1 ? `${h.panels} panels` : "panels";
    return `${head}, and those are spread over ${panels} — a typical part of the `
      + `picture would have only ${h.panelDepth} sub`
      + `${h.panelDepth === 1 ? "" : "s"} on it.`;
  }
  return `${head}.`;
}

/** One target the walk-away auto-stack is holding back because subs are **still
 * arriving** for it — the batch is not all here. Stacking now would re-stack
 * every night the target has, publish a picture of an unfinished night, and be
 * superseded by the next batch a few minutes later, so the scan waits for the
 * target to go quiet (`auto_stack_held_settling`). Nothing is skipped: the first
 * scan after the subs stop stacks it once, on everything it has.
 *
 * **"Arriving", not "being shot".** The backend measures the later of when a sub
 * landed in the library and when it was captured, so this fires just as readily
 * on a drop folder that is still *copying* — subs shot weeks ago, arriving now,
 * which is the case the owner actually met (observer #1090). Wording that says
 * "still being shot" is wrong there, and wrong in the direction that reads as a
 * bug to someone who is not shooting anything tonight.
 *
 * **Two backend guards, one thing to tell the user.** The *settle window* asks
 * when the newest sub arrived (`quietMin`/`settleMin`); the *arrival re-look*
 * asks how many files the drop folder holds right now and how many of them the
 * library has no row for (`waiting`/`onDisk`). They catch the same situation
 * from opposite ends — the second exists because a copy can finish *while the
 * job is busy stacking something else*, which spends the window honestly — and
 * the sentence a beginner needs is the same either way, so they share this one
 * alert rather than adding a second always-on banner. `waiting > 0` is what
 * says which of the two is speaking. */
export interface HeldSettling {
  target: string; quietMin: number; settleMin: number;
  /** How many FITS files this target's drop folders hold that the library has
   * no row for — i.e. still copying in. 0 when the settle window is the guard
   * that spoke. */
  waiting: number;
  /** How many files those folders hold in total, so the line can say "23 of
   * them" rather than a bare remainder. */
  onDisk: number;
}

/** The per-target line under the "subs still arriving" alert (pure, tested).
 * Branches on which of the two guards spoke — see {@link HeldSettling}. */
export function heldSettlingLine(h: HeldSettling): string {
  if (h.waiting > 0) {
    return `: its folder holds ${h.onDisk} file`
      + `${h.onDisk === 1 ? "" : "s"}, ${h.waiting} of them not imported yet `
      + "— it looks like it's still copying in.";
  }
  return (h.quietMin === 0 ? ": a sub arrived just now"
    : `: last sub ${h.quietMin} min ago`)
    + ` — waits for ${h.settleMin} min of quiet.`;
}

/** One target the scan re-stacked because its newest picture had come out much
 * thinner than one the same target already made — the state a storage hiccup
 * leaves behind — and all of its subs are readable again
 * (`auto_stack_healed`). */
export interface HealedThin {
  target: string; frames: number; newest: number; best: number;
}

/** Plain-language outcome of a finished "Importing & processing new frames"
 * (`pipeline`) scan job (pure, tested). A hands-off scan otherwise shows a bare
 * "done" with no hint of what it did — how many frames came in, how many targets
 * it auto-stacked, and (the part that used to be invisible) which targets it
 * *held back* for more located subs rather than publish as noise. Surfacing the
 * held-back state is the Jobs-page half of the v0.183.0 minimum-frames guard:
 * the Target page already explains the wait per target, but a beginner who kicks
 * off a scan and watches Jobs had no signal there. */
export function pipelineSummary(r: Record<string, unknown>): {
  line: string; held: HeldForSubs[]; heldFiles: HeldForFiles[];
  heldSettling: HeldSettling[]; healed: HealedThin[];
} {
  const scanned = Number(r.scanned ?? 0) || 0;
  const stacked = Array.isArray(r.auto_stacked) ? r.auto_stacked.length : 0;
  const autoEdited = Number(r.auto_edited ?? 0) || 0;
  const held: HeldForSubs[] = Array.isArray(r.auto_stack_held_thin)
    ? (r.auto_stack_held_thin as unknown[])
        .filter((h): h is Record<string, unknown> => !!h && typeof h === "object")
        .map((o) => ({
          target: typeof o.target === "string" ? o.target : "",
          frames: Number(o.frames ?? 0) || 0,
          min: Number(o.min ?? 0) || 0,
          panelDepth: Number(o.panel_depth ?? 0) || 0,
          panels: Number(o.panels ?? 0) || 0,
        }))
    : [];
  const heldFiles: HeldForFiles[] = Array.isArray(r.auto_stack_held_unreadable)
    ? (r.auto_stack_held_unreadable as unknown[])
        .filter((h): h is Record<string, unknown> => !!h && typeof h === "object")
        .map((o) => ({
          target: typeof o.target === "string" ? o.target : "",
          offered: Number(o.offered ?? 0) || 0,
          readable: Number(o.readable ?? 0) || 0,
          unreadable: Number(o.unreadable ?? 0) || 0,
          panelDepth: Number(o.panel_depth ?? 0) || 0,
          panels: Number(o.panels ?? 0) || 0,
          panelsMissing: Number(o.panels_missing ?? 0) || 0,
          panelsThinned: Number(o.panels_thinned ?? 0) || 0,
        }))
    : [];
  const heldSettling: HeldSettling[] = Array.isArray(r.auto_stack_held_settling)
    ? (r.auto_stack_held_settling as unknown[])
        .filter((h): h is Record<string, unknown> => !!h && typeof h === "object")
        .map((o) => ({
          target: typeof o.target === "string" ? o.target : "",
          quietMin: Number(o.quiet_min ?? 0) || 0,
          settleMin: Number(o.settle_min ?? 0) || 0,
          waiting: Number(o.waiting ?? 0) || 0,
          onDisk: Number(o.on_disk ?? 0) || 0,
        }))
    : [];
  const healed: HealedThin[] = Array.isArray(r.auto_stack_healed)
    ? (r.auto_stack_healed as unknown[])
        .filter((h): h is Record<string, unknown> => !!h && typeof h === "object")
        .map((o) => ({
          target: typeof o.target === "string" ? o.target : "",
          frames: Number(o.frames ?? 0) || 0,
          newest: Number(o.newest ?? 0) || 0,
          best: Number(o.best ?? 0) || 0,
        }))
    : [];
  // Failed targets across both unattended passes (QC/solve + auto-stack).
  const countErrs = (v: unknown) =>
    v && typeof v === "object" ? Object.keys(v as object).length : 0;
  const errors = countErrs(r.stack_errors) + countErrs(r.qc_errors);

  const clauses: string[] = [
    scanned > 0 ? `Imported ${scanned} new frame${scanned === 1 ? "" : "s"}` : "No new frames",
  ];
  // Right after the import count, which is where the number belongs: "3 new, 1
  // unreadable" is what the legacy desktop dialog has always said, and the
  // reason a beginner needs it there is that "Imported 3 new frames" out of a
  // folder of 4 otherwise reads as a complete success.
  const unreadable = unreadableSubs(r);
  if (unreadable) {
    clauses.push(
      `${unreadable.total} sub${unreadable.total === 1 ? "" : "s"} couldn't be read`);
  }
  if (stacked > 0) clauses.push(`auto-stacked ${stacked} target${stacked === 1 ? "" : "s"}`);
  if (autoEdited > 0) {
    clauses.push(`finished ${autoEdited} into ${autoEdited === 1 ? "a picture" : "pictures"}`);
  }
  if (held.length > 0) clauses.push(`held ${held.length} for more subs`);
  if (heldFiles.length > 0) {
    clauses.push(`held ${heldFiles.length} — some subs aren't on disk`);
  }
  if (heldSettling.length > 0) {
    clauses.push(`waiting on ${heldSettling.length} still arriving`);
  }
  if (healed.length > 0) {
    clauses.push(
      `re-made ${healed.length} picture${healed.length === 1 ? "" : "s"} that came out thin`);
  }
  if (errors > 0) clauses.push(`${errors} couldn't finish`);
  return { line: `${clauses.join(" · ")}.`, held, heldFiles, heldSettling, healed };
}

/** What a **scoped** scan did (pure, tested) — the "bring this one folder in"
 *  pass behind the skipped-folder button, rather than the whole-incoming scan
 *  the Scan button runs.
 *
 *  Returns null for an ordinary scan, which is every scan the Scan button
 *  starts, so this is silent unless the user actually pointed at a folder. It
 *  says *which* folder because the summary line above it ("Imported N new
 *  frames") reads identically either way, and it says what was left out because
 *  the alert that offered the button promised exactly that. */
export function broughtFolderInNote(r: Record<string, unknown>): string | null {
  const folder = typeof r.folder === "string" ? r.folder : "";
  if (!folder) return null;
  const lead = `Scanned just "${folder}".`;
  const skipped = Number(r.device_pictures_skipped ?? 0) || 0;
  if (skipped <= 0) return lead;
  return `${lead} Left out ${skipped} file${skipped === 1 ? "" : "s"} named like `
    + "your Seestar's own finished picture — those aren't subs to stack.";
}

/** Result-specific actions for finished editor jobs (download / view). */

function JobResultActions({ job }: { job: Job }) {
  if (job.state !== "done" || !job.result) return null;
  const r = job.result as Record<string, unknown>;
  if (job.kind === "process_target") {
    const { line, stacked, thin, cleaned, storage, calMismatch, starMatched } =
      processTargetSummary(r);
    // Deep-link straight to the finished run's editor when we know its id
    // (v0.85.3+ backend); fall back to the target's History on an older backend.
    const stack = r.stack && typeof r.stack === "object"
      ? (r.stack as Record<string, unknown>) : {};
    const runId = stacked && typeof stack.run_id === "number" ? stack.run_id : null;
    const to = !job.target
      ? null
      : !stacked
        ? `/targets/${job.target}`
        : runId != null
          ? `/targets/${job.target}/edit/${runId}`
          : `/targets/${job.target}/history`;
    const rescue = bootstrapRescueNote(r);
    const putBack = autoRegradedBackNote(r);
    return (
      <Stack gap={4} mt="xs">
        <Text size="sm">{line}</Text>
        {/* Credit the stack-then-solve rescue where the result lands, so a
            suddenly-thicker stack has a visible cause. */}
        {rescue ? <Text size="xs" c="dimmed">{rescue}</Text> : null}
        {/* The other half of "auto-grade dropped N": say when it handed subs
            back, so the numbers the user remembers keep adding up. */}
        {putBack ? <Text size="xs" c="dimmed">{putBack}</Text> : null}
        {/* The result's warnings share one notice board (⭐ declutter slice 5):
            the top two stay inline and a third folds behind "1 more note".
            Order among equals is the order they used to stand in:
            - a thin stack first;
            - then a storage problem named as a storage problem — otherwise a
              cleared cache over an offline share just looks like a mysteriously
              thin stack. Deliberately ONE note: a flaking drive produces both
              the missing-file and the failed-read counts, and two yellow blocks
              that both end in "go check the drive" read as two problems;
            - then the opposite of the skipped-master note below: a master that
              *was* applied but doesn't match these subs. The summary line says
              the stack succeeded, so without this a wrong-exposure dark quietly
              crushing every frame's background reads as a clean run. */}
        <AlertNoticeBoard data-testid="job-result-notes" items={[
          thin && {
            key: "thin", priority: NOTICE_PRIORITY.warning, p: "xs",
            color: thin.level === "single" ? "orange" : "yellow",
            title: "Very few frames stacked", text: thin.message,
          },
          storage && {
            key: "storage", priority: NOTICE_PRIORITY.warning, p: "xs",
            color: "yellow", title: storage.title, text: storage.message,
          },
          !!calMismatch && {
            key: "cal-mismatch", priority: NOTICE_PRIORITY.warning, p: "xs",
            color: "yellow", title: "Your master dark doesn't match these subs",
            text: calMismatch,
          },
        ]} />
        {/* Where the depth came from, when subs that were never located in the
            sky were brought in by their star patterns. Silent by default. */}
        {starMatched ? (
          <Text size="xs" c="dimmed">{starMatched}</Text>
        ) : null}
        {/* The honest "we quietly removed the trails" trust cue — self-omits on a
            thin stack (warning wins) and when no rejection pass cleaned anything. */}
        {cleaned ? (
          <Text size="xs" c="dimmed">{cleaned}</Text>
        ) : null}
        {/* The satisfying "stacking cut your noise ~N×" payoff, right where the
            finished picture lands (self-omits for a thin stack — small ratio). */}
        {job.target && stacked && runId != null ? (
          <StackNoiseBadge safe={job.target} runId={runId}
            nFrames={Number(stack.n_frames_used ?? 0) || null} />
        ) : null}
        {/* A calibration master the user explicitly saved but this unattended run
            had to drop. The binder is fail-soft by design, so this is the only
            cue the walk-away user gets that their picture is less calibrated than
            they asked for — and this page, not History's Info panel, is where
            they land. Self-hides on a run that skipped nothing. */}
        {job.target && stacked && runId != null ? (
          <CalibrationSkippedNote safe={job.target} runId={runId} />
        ) : null}
        {to ? (
          <Group>
            <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
              component={Link} to={to}>
              {stacked ? "View result" : "Open target"}
            </Button>
          </Group>
        ) : null}
      </Stack>
    );
  }
  if (job.kind === "reprocess_all") {
    const { line, failedGroups } = reprocessSummary(r);
    return (
      <Stack gap={2} mt="xs">
        <Text size="sm">{line}</Text>
        {failedGroups.map((g) => (
          <Stack key={g.message} gap={0}>
            <Text size="xs" c="red">
              Failed on {g.targets.length} target{g.targets.length === 1 ? "" : "s"}
              {" — "}{g.message}
            </Text>
            {g.next ? <Text size="xs" c="dimmed">{g.next}</Text> : null}
            <Text size="xs" c="dimmed">{g.targets.join(", ")}</Text>
          </Stack>
        ))}
      </Stack>
    );
  }
  if (job.kind === "finish_unedited_pictures" || job.kind === "refinish_pictures") {
    const { line, leftAlone, failedGroups, finished } = finishPicturesSummary(job.kind, r);
    return (
      <Stack gap={4} mt="xs">
        <Text size="sm">{line}</Text>
        {leftAlone ? <Text size="xs" c="dimmed">{leftAlone}</Text> : null}
        {failedGroups.map((g) => (
          <Stack key={g.message} gap={0}>
            <Text size="xs" c="red">
              {g.targets.length} {g.targets.length === 1 ? "picture" : "pictures"}
              {" — "}{g.message}
            </Text>
            {g.next ? <Text size="xs" c="dimmed">{g.next}</Text> : null}
            <Text size="xs" c="dimmed">{g.targets.join(", ")}</Text>
          </Stack>
        ))}
        {finished > 0 ? (
          <Group>
            <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
              component={Link} to="/gallery">
              See them in the Gallery
            </Button>
          </Group>
        ) : null}
      </Stack>
    );
  }
  if (job.kind === "editor_batch") {
    const { line, failedGroups, exported } = batchExportSummary(r);
    return (
      <Stack gap={4} mt="xs">
        <Text size="sm" c={exported === 0 && failedGroups.length ? "red" : undefined}>
          {line}
        </Text>
        {failedGroups.map((g) => (
          <Stack key={g.message} gap={0}>
            <Text size="xs" c="red">
              {g.targets.length} {g.targets.length === 1 ? "picture" : "pictures"}
              {" — "}{g.message}
            </Text>
            {g.next ? <Text size="xs" c="dimmed">{g.next}</Text> : null}
            <Text size="xs" c="dimmed">{g.targets.join(", ")}</Text>
          </Stack>
        ))}
        {exported > 0 ? (
          <Group>
            <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
              component={Link} to="/gallery">
              View {exported} in Gallery
            </Button>
          </Group>
        ) : null}
      </Stack>
    );
  }
  if (job.kind === "unedited_preview_trim") {
    const { line, trimmed, failed, retry } = previewTrimSummary(r);
    return (
      <Stack gap={4} mt="xs">
        <Text size="sm">{line}</Text>
        {trimmed.length ? <Text size="xs" c="dimmed">{trimmed.join(", ")}</Text> : null}
        {failed.length ? (
          <Text size="xs" c="red">Could not be read: {failed.join(", ")}</Text>
        ) : null}
        {retry ? <Text size="xs" c="dimmed">{retry}</Text> : null}
        {trimmed.length ? (
          <Group>
            <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
              component={Link} to="/gallery">
              See them in the Gallery
            </Button>
          </Group>
        ) : null}
      </Stack>
    );
  }
  if (job.kind === "diagnostics") {
    return <Text size="sm" mt="xs">{diagnosticsSummary(r)}</Text>;
  }
  if (job.kind === "pipeline") {
    const { line, held, heldFiles, heldSettling, healed } = pipelineSummary(r);
    const autoEdited = Number(r.auto_edited ?? 0) || 0;
    const rescue = bootstrapRescueNote(r);
    const putBack = autoRegradedBackNote(r);
    const skipped = skippedFolders(r);
    const videos = videoFoldersNote(r);
    const scoped = broughtFolderInNote(r);
    const unreadable = unreadableSubs(r);
    return (
      <Stack gap={4} mt="xs">
        <Text size="sm">{line}</Text>
        {/* Silent on an ordinary scan; says which folder when the user asked for
            one, because "Imported N new frames" reads the same either way. */}
        {scoped ? <Text size="xs" c="dimmed">{scoped}</Text> : null}
        {rescue ? <Text size="xs" c="dimmed">{rescue}</Text> : null}
        {putBack ? <Text size="xs" c="dimmed">{putBack}</Text> : null}
        {/* Deliberately one dimmed line and not a second alert: nothing is
            wrong, and the standing "the UI is extremely busy" priority means a
            signpost must not look like a warning. */}
        {videos ? (
          <Text size="xs" c="dimmed">
            {videos.lead}{" You can stack "}{videos.plural ? "them" : "it"}
            {" on the "}
            <Anchor component={Link} to="/moon-sun">Moon &amp; Sun</Anchor>
            {" page."}
          </Text>
        ) : null}
        {/* The scan's notes share one notice board (⭐ declutter slice 5): the
            top two stay inline — a problem always before a "waiting" or a
            "fixed it" — and the rest fold behind "N more notes". */}
        <AlertNoticeBoard data-testid="scan-result-notes" items={[
          /* Folders the Seestar convention passed over as the device's own
             finished picture, holding files that don't look like one. Silent on
             a healthy Seestar library; loud exactly when a scan has walked past
             frames it can't account for, which is the only case worth a word. */
          skipped.length > 0 && {
            key: "skipped-folders", priority: NOTICE_PRIORITY.warning, p: "xs", color: "yellow",
            title: skippedFoldersTitle(skipped.map((s) => s.reason)),
            body: (<>
              <Text size="xs">
                {skippedFoldersExplainer(skipped.map((s) => s.reason))}
              </Text>
              <Stack gap={2} mt={4}>
                {skipped.map((s) => (
                  <div key={s.name}>
                    <Text size="xs">{skippedFolderLine(s)}</Text>
                    {/* The button only appears on a backend that sent the folder's
                        path; an older one still reports the folder, and the
                        rename advice below still works. */}
                    {s.path ? <BringFolderInButton path={s.path} name={s.name} /> : null}
                  </div>
                ))}
              </Stack>
              <Text size="xs" mt={4}>
                {"If those really are subs you want in your picture, bring the "}
                {"folder in above — its frames join the target of the same name, "}
                {"and any of your Seestar's own finished pictures inside it are "}
                {"left out. Nothing on your disk is renamed or moved."}
              </Text>
            </>),
          },
          /* Subs the scan couldn't open at all. These leave no frame row, so this
             alert is the only place in the whole app they exist — everywhere
             else, a damaged sub simply isn't there. Silent on every healthy scan;
             it appears the moment one file can't be read, and goes away by
             itself once the file is fixed or removed, because every scan
             re-tries them. */
          unreadable && {
            key: "unreadable-subs", priority: NOTICE_PRIORITY.warning, p: "xs", color: "yellow",
            title: unreadable.total === 1
              ? "One of your subs couldn't be read"
              : `${unreadable.total} of your subs couldn't be read`,
            body: (<>
              <Text size="xs">
                {unreadable.total === 1
                  ? "This file isn't readable as a picture file, so it was left out "
                  : "These files aren't readable as picture files, so they were left out "}
                {"— nothing else was affected, and nothing on your disk was changed "}
                {"or deleted. The usual cause is a copy that didn't finish. Copying "}
                {unreadable.total === 1 ? "it " : "them "}
                {"over again from your Seestar normally fixes it; if not, "}
                {unreadable.total === 1 ? "the sub is " : "the subs are "}
                {"damaged and safe to delete. Every scan tries again, so this note "}
                {"disappears on its own once "}
                {unreadable.total === 1 ? "it's " : "they're "}
                {"sorted."}
              </Text>
              <Stack gap={0} mt={4}>
                {unreadable.named.map((t) => (
                  <Text size="xs" key={t.safe || t.target}>
                    {/* A target with unreadable subs may still have plenty of good
                        ones, so the link is worth having; an older backend that
                        sent no safe name still gets the name and the file list. */}
                    {t.safe ? (
                      <Anchor component={Link} to={`/targets/${t.safe}`}>
                        {t.target || t.safe}
                      </Anchor>
                    ) : (t.target || "One target")}
                    {unreadableSubsLine(t)}
                  </Text>
                ))}
                {unreadable.rest > 0 ? (
                  <Text size="xs" c="dimmed">{`…and ${unreadable.rest} more target`
                    + `${unreadable.rest === 1 ? "" : "s"}.`}</Text>
                ) : null}
              </Stack>
            </>),
          },
          held.length > 0 && {
            key: "held-thin", priority: NOTICE_PRIORITY.advisory, p: "xs", color: "blue",
            title: held.some((h) => (h.panelDepth ?? 0) > 0)
              ? "Not ready to auto-stack yet"
              : "Waiting for more of your subs to be located",
            body: (<>
              <Text size="xs">
                {held.length === 1
                  ? "One target isn't ready to auto-stack yet"
                  : `${held.length} targets aren't ready to auto-stack yet`}
                {" — the hands-off auto-stack is holding off rather than making a "}
                {"picture out of one or two frames (that would just be noise). "}
                {held.every((h) => (h.panelDepth ?? 0) > 0)
                  ? "Keep shooting and the next scan will stack it, or open the "
                  : "Run Plate Solve to locate more subs, or open the "}
                {'target and use "Stack" to make one now anyway:'}
              </Text>
              <Stack gap={0} mt={4}>
                {held.map((h) => (
                  <Text size="xs" key={h.target}>
                    {h.target ? (
                      <Anchor component={Link} to={`/targets/${h.target}`}>{h.target}</Anchor>
                    ) : "This target"}
                    {heldForSubsLine(h)}
                  </Text>
                ))}
              </Stack>
            </>),
          },
          heldFiles.length > 0 && {
            key: "held-files", priority: NOTICE_PRIORITY.warning, p: "xs", color: "yellow",
            title: "Some of your subs aren't on disk right now",
            body: (<>
              <Text size="xs">
                {"Stacking without them would have made a thinner, noisier picture "}
                {"than the one you already have, so it was left alone. This usually "}
                {"means a drive or network share went off-line, or a folder was "}
                {"moved. Put it back and the next scan will stack the full set "}
                {"automatically — nothing has been lost:"}
              </Text>
              <Stack gap={0} mt={4}>
                {heldFiles.map((h) => (
                  <Text size="xs" key={h.target}>
                    {h.target ? (
                      <Anchor component={Link} to={`/targets/${h.target}`}>{h.target}</Anchor>
                    ) : "This target"}
                    {heldForFilesLine(h)}
                  </Text>
                ))}
              </Stack>
            </>),
          },
          heldSettling.length > 0 && {
            key: "held-settling", priority: NOTICE_PRIORITY.info, p: "xs", color: "blue",
            title: "Subs still arriving — waiting for the batch to settle",
            body: (<>
              <Text size="xs">
                {"New subs are still arriving for these — either you're shooting "}
                {"right now, or a folder is still copying in — so the picture is "}
                {"not made yet. Stacking now would make it out of only the subs "}
                {"that have landed so far, and the next batch would replace it "}
                {"minutes later. Nothing is skipped — the next check after the "}
                {"subs stop stacks each one, once, from everything it has. Open a "}
                {'target and use "Stack" if you want one now:'}
              </Text>
              <Stack gap={0} mt={4}>
                {heldSettling.map((h) => (
                  <Text size="xs" key={h.target}>
                    {h.target ? (
                      <Anchor component={Link} to={`/targets/${h.target}`}>{h.target}</Anchor>
                    ) : "This target"}
                    {heldSettlingLine(h)}
                  </Text>
                ))}
              </Stack>
            </>),
          },
          healed.length > 0 && {
            key: "healed", priority: NOTICE_PRIORITY.info, p: "xs", color: "green",
            title: "Re-made a picture that had come out thin",
            body: (<>
              <Text size="xs">
                {"All of these subs are readable again, and the newest picture had "}
                {"been made from far fewer of them than this target managed before "}
                {"— usually because a drive or share was off-line at the time. It "}
                {"was stacked again from the full set, so the better picture is "}
                {"back. Your earlier pictures are all still in History:"}
              </Text>
              <Stack gap={0} mt={4}>
                {healed.map((h) => (
                  <Text size="xs" key={h.target}>
                    {h.target ? (
                      <Anchor component={Link} to={`/targets/${h.target}`}>{h.target}</Anchor>
                    ) : "This target"}
                    {`: last picture used ${h.newest} subs, this one used all ${h.frames} `}
                    {`(its best before was ${h.best}).`}
                  </Text>
                ))}
              </Stack>
            </>),
          },
        ]} />
        {autoEdited > 0 ? (
          <Group>
            <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
              component={Link} to="/gallery">
              View in Gallery
            </Button>
          </Group>
        ) : null}
      </Stack>
    );
  }
  if (job.kind === "rescue_unsolved") {
    // The on-demand deep-image rescue. One line either way: what it located, or
    // why it couldn't — a job the user pressed a button for must never finish on
    // a bare "done".
    const rescue = bootstrapRescueNote(r);
    const note = rescueUnsolvedNote(r);
    return (
      <Stack gap={2} mt="xs">
        {rescue ? <Text size="sm">{rescue}</Text> : null}
        {note ? <Text size="sm">{note}</Text> : null}
      </Stack>
    );
  }
  if (job.kind === "qc_solve") {
    // A Check/Plate-solve job used to finish with a bare "done" unless the
    // stack-then-solve bootstrap happened to engage. Lead with what the job
    // actually did (checked N, located M), then the rescue — the user ran this
    // *because* subs weren't located, so "12 more are located now" is the answer
    // they came for — then the guidance when most subs still couldn't be placed.
    const summary = qcSolveSummary(r);
    const rescue = bootstrapRescueNote(r);
    const putBack = autoRegradedBackNote(r);
    const nudge = qcSolveNudge(r);
    if (!summary && !rescue && !putBack) return null;
    return (
      <Stack gap={2} mt="xs">
        {summary ? <Text size="sm">{summary}</Text> : null}
        {rescue ? <Text size="sm">{rescue}</Text> : null}
        {putBack ? <Text size="sm">{putBack}</Text> : null}
        {nudge ? (
          <>
            <Text size="xs" c="dimmed">{nudge}</Text>
            {/* The nudge names two things and, until now, offered only the
                second. "Do it to this target, now" is the one the reader wants
                at this moment — they have just watched the solve fail — so it
                leads; it self-hides unless the server says the rescue would
                actually engage here. The Settings link stays underneath because
                it answers the *other* question, "do this automatically from now
                on", and neither answer replaces the other. */}
            {job.target ? <TryHarderButton safe={job.target} /> : null}
            <Anchor component={Link} to={settingsLink("plate-solving")} size="xs" fw={500}>
              Turn it on in Settings &rarr; Plate solving &rarr;
            </Anchor>
          </>
        ) : null}
      </Stack>
    );
  }
  if (job.kind === "build_master") {
    const skipped = Number(r.n_skipped ?? 0) || 0;
    const headerNote = jobHeaderNote(r);
    const tempNote = jobTempNote(r);
    return (
      <Stack gap={4} mt="xs">
        <Text size="sm" c={skipped > 0 ? "orange" : undefined}>
          {buildMasterSummary(r)}
        </Text>
        {/* "…and they say they're darks" — or "…and they say they're your
            subs", which is the one mistake this build can't otherwise catch. */}
        {headerNote ? (
          <Text size="sm" c={headerNote.severity === "warn" ? "yellow.7" : "dimmed"}>
            {headerNote.message}
          </Text>
        ) : null}
        {/* "…and they were shot across 25 °C", which the summary above cannot
            say: no frame was set aside, so by every count it reports this was a
            clean build. */}
        {tempNote ? (
          <Text size="sm" c={tempNote.severity === "warn" ? "yellow.7" : "dimmed"}>
            {tempNote.message}
          </Text>
        ) : null}
        <Group>
          <Button size="xs" variant="light" leftSection={<IconFlask size={14} />}
            component={Link} to="/calibration">
            View masters
          </Button>
        </Group>
      </Stack>
    );
  }
  let action: ReactNode = null;
  if (job.kind === "editor_png" && r.png_path && r.safe && r.run_id != null) {
    action = (
      <Button size="xs" variant="light" leftSection={<IconDownload size={14} />}
        component="a" href={api.editPngUrl(String(r.safe), Number(r.run_id), job.id)}>
        Download PNG
      </Button>
    );
  } else if ((job.kind === "editor_share" || job.kind === "editor_print")
             && r.jpeg_path && r.safe && r.run_id != null) {
    // The editor downloads these the moment they land — but only while the
    // editor is still open. Leave it mid-render (on a big mosaic the job can sit
    // queued behind a stack for hours) and the finished JPEG was on disk with no
    // way back to it short of rendering again. Same reasoning as the archive row.
    const safe = String(r.safe);
    const runId = Number(r.run_id);
    const isPrint = job.kind === "editor_print";
    const size = typeof r.size_name === "string" ? r.size_name : null;
    const dpi = typeof r.dpi === "number" ? r.dpi : null;
    action = (
      <Button size="xs" variant="light" leftSection={<IconDownload size={14} />}
        component="a"
        href={isPrint ? api.editPrintUrl(safe, runId, job.id)
          : api.editShareUrl(safe, runId, job.id)}>
        {!isPrint ? "Download picture to share"
          : size && dpi ? `Download print file (${size} at ${dpi} DPI)`
            : "Download print file"}
      </Button>
    );
  } else if (job.kind === "pictures_archive" && r.path) {
    // The archive outlives the page that started it, so someone who navigated
    // away (or closed the tab mid-build) can still collect it from here rather
    // than paying for the whole render again.
    const n = Number(r.n_pictures) || 0;
    action = (
      <Button size="xs" variant="light" leftSection={<IconDownload size={14} />}
        component="a" href={api.galleryPicturesArchiveUrl(job.id)}>
        {n > 0 ? `Download ${n} full-size pictures` : "Download pictures"}
      </Button>
    );
  } else if (job.kind === "stack" && job.target && typeof r.run_id === "number") {
    // The Stack form's own job. Its card on the Stack page links the result —
    // but only while that page is open, and a big stack runs for hours, so the
    // person who comes back to this list found the finished row with no way to
    // the picture. Same destination as a finished "Process target".
    action = (
      <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
        component={Link} to={`/targets/${job.target}/edit/${r.run_id}`}>
        View result
      </Button>
    );
  } else if (job.kind === "video_stack" && typeof r.n_stacked === "number"
             && r.n_stacked > 0) {
    // A Moon/Sun video stack: its picture lives on the Moon & Sun page.
    action = (
      <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
        component={Link} to="/moon-sun">
        View result
      </Button>
    );
  } else if (job.kind === "video_grade" && typeof r.n_graded === "number"
             && r.n_graded > 0) {
    // "Check this capture first" decodes the whole recording — minutes on a
    // long one — and its sharpness curve and quick look land on the same Moon &
    // Sun card the check was started from. Whoever left that page while it ran
    // found this finished row with no way back to what it measured.
    action = (
      <Button size="xs" variant="light" leftSection={<IconActivity size={14} />}
        component={Link} to="/moon-sun">
        See the check
      </Button>
    );
  } else if (job.kind === "editor_export" && r.safe) {
    action = (
      <Button size="xs" variant="light" leftSection={<IconPhoto size={14} />}
        component={Link} to={`/targets/${r.safe}/history`}>
        View result
      </Button>
    );
  }
  return action ? <Group mt="xs">{action}</Group> : null;
}

/** A failed job's error, translated to plain language where we recognise it.
 *
 * Exported so the pages that *start* jobs show the same sentence the Jobs page
 * does. The Stack page used to print `Error: {job.error}` — the raw engine
 * exception, `MemoryError:` prefix and all — which is the one moment a beginner
 * most needs plain language and the only page in the app that didn't give it.
 */
export function JobError(
  { raw, kind, showRaw = false }: {
    raw: string;
    kind?: string | null;
    /** Also show the engine's own line, dimmed, beneath the translation.
     *
     *  Off here (the Jobs page is a list; a raw traceback line per row is
     *  noise), on where the failure is the whole screen — the translation says
     *  *what* happened, but only the raw line carries the numbers ("~9.4 GB,
     *  over the ~6.0 GB budget") that say how far off you are. Same reasoning,
     *  and same treatment, as `StackFailedAlert`. */
    showRaw?: boolean;
  },
) {
  const { message, next, action } = friendlyJobError(raw, kind);
  return (
    <>
      <Text c="red" size="sm" mt="xs">{message}</Text>
      {next ? <Text c="dimmed" size="xs" mt={2}>{next}</Text> : null}
      {/* Never twice: an unrecognised error comes back *as* the raw line. */}
      {showRaw && raw && raw !== message ? (
        <Text size="xs" c="dimmed" mt={4} style={{ wordBreak: "break-word" }}>{raw}</Text>
      ) : null}
      {action ? (
        <Anchor component={Link} to={action.href} size="xs" fw={500}>{action.label}</Anchor>
      ) : null}
    </>
  );
}

function minutesBetween(a: string | null | undefined, b: string | null | undefined): number | null {
  if (!a || !b) return null;
  const ms = Date.parse(b) - Date.parse(a);
  return Number.isFinite(ms) && ms >= 0 ? ms / 60_000 : null;
}

function plainDuration(min: number): string {
  if (min < 1) return "under a minute";
  if (min < 90) return `${Math.round(min)} min`;
  const h = min / 60;
  return h < 48 ? `${h.toFixed(h < 10 ? 1 : 0).replace(/\.0$/, "")} h` : `${Math.round(h / 24)} days`;
}

/** The short line beside a job's name: its current step while it runs, and a
 *  plain outcome once it has stopped. A finished job used to keep showing the
 *  engine's last raw step string — "stack:Saving 1/1" (full audit 2026-11-26,
 *  ux.md bug 5). The engine's `kind:` prefix on a step ("stack:") is dropped
 *  everywhere: the row already names the job. Pure, so it is tested without
 *  rendering. */
export function jobProgressText(
  job: Pick<Job, "state" | "phase" | "done" | "total" | "started_utc" | "finished_utc">,
): string {
  const step = (job.phase ?? "").replace(/^[a-z_]+:(?=\S)/, "");
  if (job.state === "done") {
    const min = minutesBetween(job.started_utc, job.finished_utc);
    return min === null ? "Done" : `Done in ${plainDuration(min)}`;
  }
  if (job.state === "running" || job.state === "queued") {
    return `${step} ${job.total ? `${job.done}/${job.total}` : ""}`.trim();
  }
  // Cancelled, failed or interrupted: the badge says which; say where.
  return step ? `Stopped during “${step.replace(/\s+\d+\/\d+$/, "")}”` : "";
}

export function JobRow(
  { job, onCancel, eta }: { job: Job; onCancel: () => void; eta?: string | null },
) {
  const pct = job.total ? Math.round((job.done / job.total) * 100) : 0;
  const active = job.state === "running" || job.state === "queued";
  return (
    <Paper withBorder p="md">
      <Group justify="space-between">
        <Group>
          <Badge color={COLOR[job.state] ?? "gray"}>{job.state}</Badge>
          <Text fw={500}>{jobKindLabel(job.kind)}</Text>
          {job.target ? <Text c="dimmed" size="sm">{job.target}</Text> : null}
        </Group>
        <Group>
          <Text size="sm" c="dimmed">
            {jobProgressText(job)}
            {/* Per-step "time left" — shown next to this step's count so it reads
                unambiguously as the current step, not the whole job. */}
            {job.state === "running" && eta ? ` · ${eta}` : ""}
          </Text>
          {active ? (
            <ActionIcon variant="subtle" color="red" onClick={onCancel} aria-label="Cancel job">
              <IconX size={16} />
            </ActionIcon>
          ) : null}
        </Group>
      </Group>
      {active ? <Progress value={job.state === "queued" ? 0 : pct} animated mt="xs" /> : null}
      {job.error ? <JobError raw={job.error} kind={job.error_kind} /> : null}
      {job.detail ? <Text c="dimmed" size="xs" mt={4}>{job.detail}</Text> : null}
      {/* What an automatic drizzle this run chose will cost, and the two things
          to do about it. The row already has a cancel, so the note doesn't
          repeat it. Gated *here* rather than inside the note: the note needs a
          query client for its stand-down mutation, and a JobRow renders in
          plenty of places (and tests) that have no provider — so the component
          is mounted only on the rare job that actually chose to drizzle. */}
      {active && job.auto_drizzle ? (
        <AutoDrizzleNote cost={job.auto_drizzle} target={job.target} />
      ) : null}
      <JobResultActions job={job} />
    </Paper>
  );
}

// Per-job "time left" for the running jobs. We can't estimate this whole-job
// (each step restarts its own done/total — see jobEta.ts), so we anchor on the
// first observation of the *current* step and project from the rate since then.
// The anchors persist across the 1.5 s poll in a ref (a display cache, not
// render-affecting state); finished jobs are pruned so it can't grow unbounded.
function useJobEtas(jobs: Job[]): Record<string, string | null> {
  const store = useRef<Map<string, { anchor: EtaSample; cur: EtaSample }>>(new Map());
  const now = Date.now();
  const out: Record<string, string | null> = {};
  const live = new Set<string>();
  for (const j of jobs) {
    if (j.state !== "running") continue;
    live.add(j.id);
    const obs = { phase: j.phase ?? "", total: j.total ?? 0, done: j.done ?? 0 };
    const rec = store.current.get(j.id);
    // Reuse the stored observation timestamp while nothing has changed, so the
    // estimate doesn't drift upward on re-renders between polls.
    const cur: EtaSample =
      rec && rec.cur.phase === obs.phase && rec.cur.total === obs.total && rec.cur.done === obs.done
        ? rec.cur
        : { ...obs, tMs: now };
    const anchor = updateEtaAnchor(rec ? rec.anchor : null, cur);
    store.current.set(j.id, { anchor, cur });
    out[j.id] = etaLabel(anchor, cur);
  }
  for (const id of [...store.current.keys()]) {
    if (!live.has(id)) store.current.delete(id);
  }
  return out;
}

/** The "Notify me when done" opt-in toggle.
 *
 * This only owns the switch state + the permission request; the actual
 * notification firing lives in the always-mounted `GlobalJobNotifier` (App.tsx),
 * so a job pings regardless of which page is open — and, being the single firing
 * site, a job can never double-notify. The toggle persists to localStorage, which
 * the global watcher reads fresh each poll, so flipping it here takes effect
 * app-wide with no shared React state. */
function useJobFinishNotifications() {
  const [enabled, setEnabled] = useState(isJobNotifyEnabled);

  const toggle = async (on: boolean) => {
    if (!on) {
      setJobNotifyEnabled(false);
      setEnabled(false);
      return;
    }
    const perm = await requestNotificationPermission();
    if (perm === "granted") {
      setJobNotifyEnabled(true);
      setEnabled(true);
    } else {
      setJobNotifyEnabled(false);
      setEnabled(false);
      notifications.show({
        color: "gray",
        message: perm === "unsupported"
          ? "This browser doesn't support desktop notifications."
          : "Your browser blocked notifications — allow them for this site to get a ping when a job finishes.",
      });
    }
  };

  return { enabled, toggle, supported: notificationsSupported() };
}

export function JobsView() {
  const qc = useQueryClient();
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["jobs"],
    // Wrap so the default limit applies — a bare `api.listJobs` would receive
    // TanStack's query context as its `limit` argument.
    queryFn: () => api.listJobs(),
    refetchInterval: 1500,
  });
  // Whether the import is stuck behind the one serial worker. Its own query
  // (and its own, slower interval) rather than a field on the jobs list: the
  // answer only changes on the scale of hours, and the list is polled every
  // 1.5 s for progress bars.
  const queueHealth = useQuery({
    queryKey: ["job-queue-health"], queryFn: api.jobQueueHealth,
    refetchInterval: 60_000,
  });
  const stuckImport = importWaitingNote(queueHealth.data?.waiting, jobKindLabel);
  const notify = useJobFinishNotifications();
  const cancel = useMutation({
    mutationFn: (id: string) => api.cancelJob(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
    onError: (e: Error) => notifications.show({ message: e.message, color: "red" }),
  });
  const clear = useMutation({
    mutationFn: () => api.clearJobs(),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });
  const finished = (data ?? []).filter(
    (j) => !["running", "queued"].includes(j.state),
  ).length;
  // Computed every render (before the early returns) so the hook order is stable.
  const etas = useJobEtas(data ?? []);

  if (isError && !data) {
    return <QueryError error={error} onRetry={() => refetch()} />;
  }
  if (isLoading) {
    return (
      <Center h={300}>
        <Loader />
      </Center>
    );
  }

  const jobs = data ?? [];

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={2}>Jobs</Title>
        <Group gap="md">
          {notify.supported ? (
            /* Beside the switch, not wrapped around it: on a phone the only
               gesture available is the tap that flips it — which here also asks
               the browser for notification permission — so the sentence
               explaining what the switch is for was unreadable exactly where it
               was needed before deciding. */
            <Group gap={4} wrap="nowrap">
              <Switch
                size="sm"
                checked={notify.enabled}
                onChange={(e) => { void notify.toggle(e.currentTarget.checked); }}
                label="Notify me when done"
              />
              <HintIcon hint="Get a desktop notification when a job finishes, or stops without finishing, so you can switch tabs while it runs." />
            </Group>
          ) : null}
          {finished > 0 ? (
            <Button size="xs" variant="subtle" color="gray" loading={clear.isPending}
              onClick={() => clear.mutate()}>
              Clear all finished
            </Button>
          ) : null}
        </Group>
      </Group>
      {/* A queued import nobody asked for looks identical to an idle queue on
          every other screen, so the one page that *has* the queue says it out
          loud — above the rows, because the row itself only reads "queued". */}
      {/* The page's own notice board (⭐ declutter slice 5) — one note today,
          and the place the next page-level note goes rather than a new Alert. */}
      <AlertNoticeBoard data-testid="jobs-page-notes" items={[
        stuckImport && {
          key: "stuck-import", priority: NOTICE_PRIORITY.warning, color: "yellow",
          title: stuckImport.title,
          body: (<>
            <Text size="sm">{stuckImport.body}</Text>
            <Text size="sm" mt={4}>{stuckImport.reassurance}</Text>
          </>),
        },
      ]} />
      {jobs.length === 0 ? (
        <Paper withBorder p="xl">
          <Stack align="center" gap="sm">
            <IconActivity size={40} color="var(--mantine-color-dark-3)" />
            <Text c="dimmed">No jobs running.</Text>
            <Text c="dimmed" size="sm" ta="center" maw={420}>
              Click “Scan incoming” in the header to import and process your Seestar
              frames — ingest, quality check and plate-solve run here as jobs. No NAS
              share? <Anchor component={Link} to="/library">Upload FITS files</Anchor> from your
              computer in the Library instead.
            </Text>
          </Stack>
        </Paper>
      ) : (
        jobs.map((j) => (
          <JobRow key={j.id} job={j} onCancel={() => cancel.mutate(j.id)} eta={etas[j.id]} />
        ))
      )}
    </Stack>
  );
}
