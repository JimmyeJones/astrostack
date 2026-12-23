"""Job bodies: thin adapters that drive the seestack engine and report progress
into a :class:`~webapp.jobs.Job`.

These run on the single job-worker thread. Each opens the Library / Project,
calls the existing engine functions (``scan_and_organize``,
``run_qc_and_solve``, ``run_stack``), and maps their progress callbacks onto the
job record so the SSE stream and the jobs DB stay current.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import threading
import time
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from seestack.io.ingest import find_fits_files
from seestack.io.library import Library
from seestack.io.project import (
    first_existing_frame_path,
)
from seestack.io.scanner import ScanResult, run_qc_and_solve, scan_and_organize
from seestack.render.thumbnail import invalidate_frame_thumbs
from seestack.stack.pointings import (
    MixedPointings,
    detect_mixed_pointings,
    link_dist_for_field,
)
from seestack.stackhealth import readable_transparency_ratio
from webapp import __version__ as APP_VERSION
from webapp import jobqueue
from webapp.drizzletime import price_auto_drizzle
from webapp.config import Settings
# "Is the picture this target is *showing* a finished one?" — one definition,
# shared with the Library wall's "Not stretched yet" chip and the endpoint
# behind it, so no two surfaces can disagree about the same target.
from webapp.finishedpicture import (
    displayed_picture_run as _displayed_picture_run,
    run_is_a_finished_picture as _run_is_a_finished_picture,
)
from webapp.jobs import Job, JobManager, classify_job_error
from webapp.preview_orient import baked_north_up_deg
from webapp.schemas import (
    STACK_DEFAULTS_META_KEY,
    coerce_stack_options,
    strip_non_form_keys,
)
from webapp.walkaway import (
    apply_auto_drizzle,
    apply_unattended_rejection,
    parse_saved_stack_defaults,
)

if TYPE_CHECKING:
    from seestack.io.project import StackRunRow

log = logging.getLogger(__name__)

# Per-target meta marker recording the solved+accepted frame count of the last
# *auto*-stack attempt. Used to break a crash loop: if a stack repeatedly kills
# the process (e.g. OOM), the container restarts, the watcher re-scans, and
# without this we'd auto-stack the same data forever. We attempt a given frame
# count once; the user can still trigger a manual stack to retry.
AUTO_STACK_ATTEMPT_META_KEY = "web_auto_stack_attempt"

# Per-target meta marker recording the confident-master fingerprint of the last
# calibration-availability *re-stack*. The frame-count auto-stack trigger only
# fires when new subs solve, so a beginner who follows the app's own "add darks"
# advice and drops in a master *without* capturing new subs would otherwise never
# get their noisy uncalibrated result re-stacked with the darks. The
# calibration recheck (:func:`_auto_stack_calibration_recheck`) closes that loop —
# and this marker holds it to *once per newly-available master set*, mirroring the
# crash-loop discipline of ``AUTO_STACK_ATTEMPT_META_KEY`` so a restack that (for
# any reason) stays uncalibrated can't re-trigger on every subsequent scan.
AUTO_STACK_CALIB_META_KEY = "web_auto_stack_calib_retrigger"

# Per-target meta marker recording how many of the last stack attempt's
# solved+accepted subs had **no readable file on disk at the time**. The
# attempt marker above is a pure DB-level count, so it cannot tell "I already
# covered these 800 subs" from "I attempted 800 subs but could only read 280 of
# them" — and without that distinction a stack crippled by a transient storage
# problem (an unmounted drive, a NAS share that flapped, a folder moved
# mid-session) marks the data covered and is never retried, leaving the thin,
# noisy result standing as the target's newest picture indefinitely. Pairing the
# attempt count with the unreadable count lets the trigger re-fire *once* the
# files come back, while still refusing to loop while they are still missing.
# Absent (older installs, and every healthy target) reads as 0, which is exactly
# today's behaviour — see :func:`_auto_stack_frame_count`.
AUTO_STACK_UNREADABLE_META_KEY = "web_auto_stack_unreadable"

# Per-target meta marker recording the ``best:solved`` fingerprint of the last
# *degraded-picture heal* re-stack. The readability preflight above stops a new
# walk-away stack from publishing a picture made thin by missing files, but it
# cannot undo one that was already published (the owner's live install sat on a
# 271-frame result where the same target had previously made 787), because the
# frame-count trigger correctly refuses to re-stack data it has already covered.
# :func:`_auto_stack_degraded_recheck` closes that loop once the data is all
# readable again, and this marker holds it to **once per situation** — mirroring
# the calibration recheck's discipline — so a heal that (for any reason) still
# comes out thin can never re-trigger on every subsequent scan.
AUTO_STACK_DEGRADED_META_KEY = "web_auto_stack_degraded_retrigger"

# Per-target meta marker recording how this target's drop folders looked **on
# disk** the last time the arrival hold held it back: ``folder=n`` for each
# folder its subs sit in, sorted and ``|``-joined (the fingerprint idiom of
# :func:`_calib_fingerprint`). The hold compares the folders' *current* shape
# against this one and holds only when the two differ, and that comparison is
# what makes it structurally un-strandable: a folder holding a file no scan can
# **ever** import — an unreadable header, and this owner's library has ~147 such
# rows (issue #880) — would otherwise read as "still copying" on every poll for
# ever, silently switching auto-stack off for that target. One observed on-disk
# shape buys one hold, so the worst case is a single extra poll, once, per shape
# the folder is ever seen in. Absent (older installs, and every target whose
# folder has never been caught mid-copy) reads as "no shape held yet", which is
# exactly today's behaviour.
AUTO_STACK_ARRIVAL_META_KEY = "web_auto_stack_arrival_seen"

# How much thinner than the target's best a newest picture must be before a heal
# is worth the compute. A stack that drops a few subs at alignment is normal and
# run-to-run consistent; losing a fifth of the night is not. Both rails must be
# cleared, so a tiny target can't be re-stacked over a one-frame wobble.
AUTO_STACK_DEGRADED_MAX_RATIO = 0.8
AUTO_STACK_DEGRADED_MIN_LOSS = 2


def _progress(jm: JobManager, job: Job):
    """Engine ``(phase, done, total)`` callback bound to a job."""
    def cb(phase: str, done: int, total: int) -> None:
        job.set_progress(phase, done, total)
        jm.maybe_flush(job)
    return cb


def _unstacked_video_captures(
    settings: Settings, scan_root: Path,
) -> list[dict[str, Any]]:
    """The ``*_video/`` folders under ``scan_root`` the user hasn't dealt with yet.

    The scanner skips these deliberately (they hold no deep-sky subs) and says
    nothing, so a beginner's lunar clip can sit in ``incoming/`` unmentioned
    forever while every scan reports only the subs it added. This is the pointer
    to the page that *can* stack them.

    **Gated on "not already dealt with"**, or it would nag on every scan for the
    rest of the install's life: a capture that already has a stacked still, or a
    quicklook from the "Check this capture first" pass, is one the user has
    plainly found — it drops out of the report and stays out. Both checks are a
    single ``stat`` of a file the video store already writes, so this costs one
    cheap directory walk plus two stats per capture and never opens a video.

    Best-effort throughout: a discovery that raises (an unreadable drop, a
    vanished mount) returns nothing rather than failing a scan that has already
    ingested the user's frames.

    ``label`` is the plain-language subject for the sentence ("Moon", "Sun") and
    is **null unless the folder's own prefix says which**, because ``label``
    falls back to the folder's base name for an unrecognised capture — and
    "that's a stuff video" is worse copy than "that's a video capture". Deciding
    that here rather than on the client keeps the "am I confident?" test in one
    place instead of a magic-string check in TypeScript.
    """
    from webapp.video import discover_captures, has_quicklook, has_result

    out: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        for cap in _captures_under(settings, scan_root, discover_captures):
            if has_result(settings, cap.id) or has_quicklook(settings, cap.id):
                continue
            out.append({
                "name": cap.folder_name,
                "label": cap.label if cap.kind in ("lunar", "solar") else None,
            })
    return out


def _captures_under(settings: Settings, scan_root: Path, discover) -> list:
    """The captures inside ``scan_root``, with the ids the Moon & Sun page uses.

    A scan of one night folder must not discover from that folder alone: there
    its ``Lunar_video`` is unique and would get the bare id, which can belong to
    another night's still — so the "already dealt with" check would ask about
    the wrong capture. Discover from ``incoming/`` and keep the ones inside.
    """
    incoming = Path(settings.resolved_incoming_dir)
    try:
        root = scan_root.resolve()
        inc = incoming.resolve()
    except OSError:
        return discover(settings, scan_root)
    if root != inc and inc not in root.parents:
        return discover(settings, scan_root)
    out = []
    for cap in discover(settings):
        with contextlib.suppress(OSError):
            if root == inc or root in Path(cap.folder).resolve().parents:
                out.append(cap)
    return out


def _is_same_dir(a: Path, b: Path) -> bool:
    """True when two paths name the same directory.

    Lexical first, then a resolved comparison, for the same reason
    ``routers/pipeline._confined_scan_root`` does it that way: on this box the
    incoming folder is routinely a symlinked NAS share, so the two spellings of
    it must not read as two different folders.
    """
    def norm(p: Path) -> str:
        return os.path.normpath(os.path.abspath(str(p)))

    if norm(a) == norm(b):
        return True
    try:
        return norm(a.resolve()) == norm(b.resolve())
    except (OSError, RuntimeError):  # unresolvable path (loop, permission)
        return False


def _remember_unreadable_subs(
    lib: Library, scan: ScanResult, settings: Settings
) -> None:
    """Write this scan's unreadable files into the registry, by folder.

    The Dashboard's lag note is handed the watcher's listing and may not open a
    single file under ``incoming/`` (AGENTS.md §10), so it has no way of its own
    to tell "not imported yet" from "cannot ever be imported". The scan has just
    opened every one of them, so the scan says.

    Best-effort by construction, exactly like :func:`_remember_scan_skips`: a
    scan that ingested the owner's frames must never be reported as failed
    because a note about it could not be written."""
    from webapp.unreadablesubs import folders_from_scan, remember_unreadable

    try:
        remember_unreadable(
            lib, folders_from_scan(scan, str(settings.resolved_incoming_dir)))
    except Exception:  # noqa: BLE001 — never fail a scan over a side note
        log.warning("could not remember this scan's unreadable files", exc_info=True)


def _remember_calibration_skips(lib: Library, scan: ScanResult) -> None:
    """Write down which unit folders this scan passed over as calibration data.

    The Dashboard's lag note offers a **Scan incoming** button over every folder
    it names, and a folder of declared darks is one no scan will ever take — so
    naming it promises a fix that cannot arrive. The note has always excluded the
    Calibration page's own ``incoming/`` walk, and that walk disagrees with the
    scan about where a folder begins once the frames sit one directory down
    (observer issue #1088). This scan has the unit boundaries *and* has just read
    the headers, so this scan says. See ``webapp/calibrationskips.py``.

    Best-effort by construction, exactly like :func:`_remember_unreadable_subs`: a
    scan that ingested the owner's frames must never be reported as failed
    because a note about it could not be written."""
    from webapp.calibrationskips import (
        folders_from_scan,
        remember_calibration_skips,
    )

    try:
        remember_calibration_skips(lib, folders_from_scan(scan))
    except Exception:  # noqa: BLE001 — never fail a scan over a side note
        log.warning("could not remember this scan's calibration skips",
                    exc_info=True)


def _remember_scan_skips(
    lib: Library, scan: ScanResult, *, single_target: bool
) -> None:
    """Write this scan's unexplained folder skips into the registry, so the
    Library page can show them as a standing nudge (``webapp/skipped_folders.py``).

    The two scan shapes remember different things, and conflating them would lose
    a finding:

    * A **whole-incoming** scan has just looked at every folder, so its answer is
      the whole answer and *replaces* what was remembered — including with an
      empty list, which is how a folder that has since been renamed or removed
      stops being mentioned.
    * A **scoped** scan looked at exactly one folder (it is what the card's own
      "bring it in" button fires), so it may not overwrite the list. It re-filters
      it instead, which is what drops the folder it just brought in.

    Best-effort by construction: remembering this is a convenience, and a scan
    that ingested the owner's frames must not be reported as failed because a
    note about it could not be written."""
    from webapp.skipped_folders import (
        SKIPPED_FOLDERS_META_KEY,
        SkippedFolder,
        decode_skipped_folders,
        remember_skipped_folders,
        still_missing,
    )

    try:
        if single_target:
            remembered = decode_skipped_folders(
                lib.get_meta(SKIPPED_FOLDERS_META_KEY))
            if remembered:
                remember_skipped_folders(lib, still_missing(lib, remembered))
            return
        remember_skipped_folders(lib, still_missing(lib, [
            SkippedFolder(
                name=s.name,
                path=str(Path(s.parent) / s.name),
                n_files=s.n_files,
                n_unvouched=s.n_unvouched,
                reason=s.reason,
            )
            for s in scan.unvouched_skips
        ]))
    except Exception:  # noqa: BLE001 — never fail a scan over a side note
        log.warning("could not remember this scan's skipped folders", exc_info=True)


def submit_pipeline(settings: Settings, jm: JobManager, *, root: str | None = None) -> Job:
    def body(job: Job) -> dict[str, Any]:
        return _pipeline_body(settings, jm, job, root=root)
    return jm.submit("pipeline", body)


def _pipeline_body(
    settings: Settings, jm: JobManager, job: Job, *, root: str | None
) -> dict[str, Any]:
    # The watcher queues this without passing the endpoint's layout guard; on
    # an install in the unsafe nested layout a scan adopts raw folders as
    # targets, which is what lets a later delete reach them (§10).
    conflict = settings.layout_conflict()
    if conflict is not None:
        raise RuntimeError("Scan skipped to protect your raw frames. " + conflict)
    lib = Library.open_or_create(settings.resolved_library_root)
    scan_root = Path(root) if root else settings.resolved_incoming_dir
    # A ``root`` naming a folder *inside* incoming is the scoped "bring this one
    # folder in" scan — the folder itself is the target, not a folder of target
    # folders. Without this the frames landed in ``Unsorted``, because the target
    # name is derived relative to the scan root and a folder pointed *at* leaves
    # nothing to derive from. Absent/empty root, or the incoming folder itself,
    # is the ordinary whole-library scan and is byte-for-byte unchanged.
    single_target = bool(root) and not _is_same_dir(
        scan_root, settings.resolved_incoming_dir)
    summary: dict[str, Any] = {"root": str(scan_root), "targets": []}
    if single_target:
        summary["folder"] = scan_root.name
    try:
        if settings.auto_ingest:
            job.set_progress("scan", 0, 0, f"Scanning {scan_root}")
            scan = scan_and_organize(
                lib, scan_root,
                copy_to_cache=settings.copy_to_cache,
                progress=_progress(jm, job),
                single_target=single_target,
            )
            if scan.n_device_output_skipped:
                summary["device_pictures_skipped"] = scan.n_device_output_skipped
            # Re-QC a target when it gained new frames OR when a dedup-skipped
            # frame's cache was refreshed (a mid-copy sub whose source completed):
            # its stale QC was reset, so re-grade it here rather than waiting for
            # brand-new frames to touch the target.
            touched_names = [
                t.safe_name for t in scan.targets
                if t.n_frames_added > 0 or t.n_frames_refreshed > 0
            ]
            # A refreshed frame's content changed under a reused id, but its cached
            # preview PNGs key on id alone and only regenerate when missing — so
            # drop them here or the Frames table keeps showing the old capture.
            for t in scan.targets:
                for fid in t.refreshed_frame_ids:
                    with contextlib.suppress(OSError):
                        invalidate_frame_thumbs(lib.targets_dir / t.safe_name, fid)
            summary["scanned"] = scan.total_added
            # Subs the scan could not read at all — a file whose FITS header
            # won't parse yields no frame row, so it leaves no trace anywhere in
            # the library: no row, no reject reason, no count. The scanner has
            # always tallied them (``TargetScanResult.n_errors``) and the legacy
            # desktop dialog has always printed the tally; on a container install
            # — which is how this app is actually run — nothing read it, so an
            # unreadable sub was dropped, retried on the next scan, dropped
            # again, and never mentioned. Reported here, never acted on, exactly
            # like the skipped folders and the video captures below: the files
            # themselves are left alone (AGENTS.md §10) and are re-tried every
            # scan, so the report renews itself for as long as the problem lasts
            # and goes quiet the moment it is fixed.
            #
            # Deliberately *not* folded into the QC/solve error counters below:
            # those are target-level failures ("this target couldn't finish"),
            # and a beginner reading "1 couldn't finish" about a whole target
            # learns nothing about one damaged file among 4,000 good ones.
            unreadable = [
                {"target": t.target_name, "safe": t.safe_name, "n": t.n_errors,
                 "examples": list(t.unreadable_examples)}
                for t in scan.targets if t.n_errors > 0
            ]
            if unreadable:
                summary["unreadable"] = sum(int(u["n"]) for u in unreadable)
                summary["unreadable_targets"] = unreadable
            # …and remembered, for the same reason the skipped folders below are.
            # The Dashboard's "some of your subs never made it into your library"
            # note compares files on disk with frame rows, and a file that cannot
            # be read is missing a row *permanently* — so without this it reads
            # as forever-waiting and offers a scan that can never help. Only a
            # whole-library scan may write the record: it re-tries every file, so
            # its answer is complete, where a scoped scan has only looked at one
            # folder. See ``webapp/unreadablesubs.py``.
            if not single_target:
                _remember_unreadable_subs(lib, scan, settings)
                # …and, for the same note and the same reason, which units this
                # scan passed over as calibration data. A folder of declared
                # darks is waiting for nothing, and only the scan knows both
                # where a unit begins and what its frames said — see
                # ``webapp/calibrationskips.py``. Whole-library scans only: a
                # scoped scan has looked at one folder, so its answer is not the
                # whole answer and must not replace one.
                _remember_calibration_skips(lib, scan)
            # Folders the Seestar convention passed over as "the device's own
            # finished picture" that hold files its naming can't vouch for — i.e.
            # possibly a user's own raw subs sitting in a plainly-named folder
            # beside a "<T>_sub/". Empty on a healthy Seestar library (there the
            # skipped folders are pure "Stacked*.fit"), so this only ever appears
            # when a scan really has passed over frames unexplained. Reported,
            # never acted on: the skip's behaviour is unchanged.
            # ``path`` is what turns the report into something the user can act
            # on: posted back as ``POST /api/scan``'s ``root`` it brings exactly
            # that folder in, so the recovery stops being "rename it on your NAS"
            # — a rename inside ``incoming/``, which this app may never make and
            # would rather not ask for either (AGENTS.md §10). Re-confined
            # server-side on the way back in, like any other scan root.
            unvouched = [
                {"name": s.name, "n_files": s.n_files,
                 "n_unrecognised": s.n_unvouched,
                 "path": str(Path(s.parent) / s.name),
                 "reason": s.reason}
                for s in scan.unvouched_skips
            ]
            if unvouched:
                summary["skipped_folders"] = unvouched
            # …and remember them, because this summary lives on the Jobs page
            # attached to one scan's result, and on a walk-away install the scan
            # that finds them is the watcher's — fired while nobody is looking.
            # The finding then renews itself on the next scan and scrolls away
            # again. Written down here, where the scan has already computed it,
            # the Library page can offer it as a standing nudge without walking
            # ``incoming/`` on every poll. See ``webapp/skipped_folders.py``.
            _remember_scan_skips(lib, scan, single_target=single_target)
            # The *other* silent skip, and the one that has somewhere to go.
            # ``_apply_seestar_convention`` walks past "<T>_video/" folders with
            # the same wordless ``continue``, and that skip is right — they hold
            # no stackable deep-sky subs. But a beginner who copies their whole
            # Seestar share in and reads "40 subs added" has no way to know their
            # Lunar_video was passed over, and unlike the bare-folder case the
            # app *can* do something with it: the Moon & Sun page stacks exactly
            # these clips. Reported, never acted on.
            summary_videos = _unstacked_video_captures(settings, scan_root)
            if summary_videos:
                summary["video_folders"] = summary_videos
        else:
            touched_names = [t.safe_name for t in lib.list_targets()]
        summary["targets"] = touched_names

        if settings.auto_qc or settings.auto_solve:
            graded: dict[str, int] = {}
            # Subs auto-grade *put back* this pass (it reconsiders its own earlier
            # rejects against the now-larger population). Counted per target like
            # ``graded`` so the walk-away scan can say it out loud instead of the
            # frame silently reappearing.
            regraded_back: dict[str, int] = {}
            qc_errors: dict[str, str] = {}
            # Subs the stack-then-solve bootstrap rescued per target (it can only
            # engage when most subs failed to plate-solve). The single-target
            # jobs already return run_qc_and_solve's summary verbatim, but the
            # scan loop discarded it — so the walk-away path, which is exactly
            # where the rescue happens unattended, had no way to say so.
            rescued: dict[str, int] = {}
            # Of those, how many were located by their **star pattern** rather
            # than by a correlation shift — a batch total, not per target, because
            # it answers "how were they located" rather than "which target".
            star_matched_total = 0
            # Subs put back because their file reappeared, after the owner had
            # set them aside as missing (see ``Project.restore_missing_frames``).
            # Reported so a scan that quietly un-does a manual decision says so.
            missing_restored: dict[str, int] = {}
            for safe in touched_names:
                if job.cancel_requested():
                    # Surface the cancel at the top level so JobManager._run's
                    # ``engine_cancelled`` check marks the job 'cancelled' rather
                    # than 'done' — a bare truthy summary would otherwise read as a
                    # fully-successful scan on the Jobs/History page.
                    summary["cancelled"] = True
                    break
                try:
                    proj = lib.open_target(safe)
                    try:
                        qc_summary = run_qc_and_solve(
                            proj,
                            astap_path=settings.astap_path,
                            astap_fov_deg=settings.astap_fov_deg,
                            astap_timeout_s=settings.astap_timeout_s,
                            max_workers=settings.cpu_workers,
                            run_qc=settings.auto_qc,
                            run_solve=settings.auto_solve,
                            only_new_qc=True,  # don't re-QC frames already done on re-scans
                            # a sub that keeps failing to solve waits between
                            # tries instead of costing ASTAP time on every import
                            solve_backoff=True,
                            use_solve_hints=settings.astap_use_solve_hints,
                            auto_reject_streaks=not settings.keep_streaked_frames,
                            bootstrap_solve=settings.astap_bootstrap_solve,
                            progress=_progress(jm, job),
                            should_stop=job.cancel_requested,
                        )
                        n_rescued = int((qc_summary or {}).get("bootstrap_propagated") or 0)
                        if n_rescued > 0:
                            rescued[safe] = n_rescued
                        star_matched_total += int(
                            (qc_summary or {}).get("bootstrap_star_matched") or 0)
                        if settings.auto_grade_frames and settings.auto_qc:
                            counts = _auto_grade_target(proj, settings)
                            if counts.rejected:
                                graded[safe] = counts.rejected
                            if counts.restored:
                                regraded_back[safe] = counts.restored
                        # Subs the owner set aside as "gone" whose files are back.
                        # Free here (the project is already open) and one indexed
                        # predicate on a target that never used the button, i.e.
                        # every healthy install. See ``restore_missing_frames``.
                        n_back = len(proj.restore_missing_frames())
                        if n_back:
                            missing_restored[safe] = n_back
                    finally:
                        proj.close()
                    lib.refresh_target_stats(safe)
                except Exception as exc:  # noqa: BLE001 — one target shouldn't sink the batch
                    # A target-level failure in QC/solve (a process-pool spin-up
                    # error, a build_*_arglist raise, a DB hiccup) must isolate like
                    # every sibling per-target loop (auto-stack, reprocess-all,
                    # editor-batch) — otherwise one bad target aborts the whole
                    # unattended pipeline, marks the job 'error', and skips the
                    # auto-stack pass for *all* targets (the frames were already
                    # scanned/persisted, so this is purely lost automation + a
                    # misleading red job). A cancel surfaces as a graceful early
                    # return from run_qc_and_solve, not a raise, but re-check it here
                    # so a cancel-driven error is still classified as a cancel.
                    if job.cancel_requested():
                        summary["cancelled"] = True
                        break
                    log.warning("auto QC/solve failed for %s: %s", safe, exc)
                    qc_errors[safe] = str(exc)
            if graded:
                summary["auto_graded"] = graded
            if regraded_back:
                summary["auto_regraded_back"] = regraded_back
            if rescued:
                summary["bootstrap_rescued"] = rescued
            if star_matched_total:
                summary["bootstrap_star_matched"] = star_matched_total
            if missing_restored:
                summary["missing_files_restored"] = missing_restored
            if qc_errors:
                summary["qc_errors"] = qc_errors

        # Auto-stack runs as its own pass (not gated on QC/solve being on) and is
        # non-fatal per target. It considers *all* targets — not just the ones
        # touched by this batch — so enabling auto-stack and running a scan picks
        # up existing data too. A target is (re)stacked only when it has new
        # plate-solved accepted frames since its last stack, so repeated scans
        # don't redundantly re-stack unchanged targets.
        if settings.auto_stack:
            stacked: list[str] = []
            skipped: list[str] = []
            held_thin: list[dict[str, Any]] = []
            held_unreadable: list[dict[str, Any]] = []
            held_settling: list[dict[str, Any]] = []
            healed: list[dict[str, Any]] = []
            # The two library-wide tallies the arrival hold subtracts from what a
            # drop folder holds on disk. Read at most once per scan, and only if
            # some target actually reaches that guard: `imported_by_folder` opens
            # every target's project, so asking it per candidate would be
            # quadratic in the library's target count. One snapshot is as good as
            # a fresh read for every candidate because nothing in this pass
            # ingests a frame — stacking adds pictures, never rows.
            incoming_prefix = os.path.join(
                str(settings.resolved_incoming_dir), "")
            arrival_state: tuple[dict[str, int], dict[str, int]] | None = None
            arrival_state_read = False
            mixed_skipped: list[str] = []
            legacy_skipped: list[str] = []
            stack_errors: dict[str, str] = {}
            auto_edited = 0
            for entry in lib.list_targets():
                if job.cancel_requested():
                    summary["cancelled"] = True
                    break
                safe = entry.safe_name
                if entry.legacy_mixed_drop:
                    # A legacy whole-device / mixed-folder drop the container-
                    # expansion re-scan superseded: it holds several objects' subs
                    # (plus on-device outputs/videos) jumbled into one target, so
                    # auto-stacking it just makes mixed-pointing gibberish and burns
                    # compute — and the correct per-target versions already exist.
                    # Skip it (it's surfaced for one-click cleanup) without marking
                    # an attempt, so removing it is the only state change. A user can
                    # still stack it by hand if they really want to.
                    legacy_skipped.append(safe)
                    continue
                # The whole per-target body — pre-checks included — is wrapped so
                # one target can't sink the batch. The pre-check helpers each
                # open_target(safe), which raises FileNotFoundError if the target
                # was deleted mid-scan (live DELETE /api/targets/{safe}) or a
                # sqlite "database is locked" if a request thread holds the write
                # lock past the busy_timeout; without this guard such a raise
                # escapes _pipeline_body, marks the whole (already-successful)
                # scan job 'error', and skips auto-stack for every remaining
                # target — the exact non-fatality the QC/solve loop above honours.
                try:
                    calib_fp: str | None = None
                    degraded_fp: str | None = None
                    # Put back any sub the owner set aside as "gone" whose file
                    # has since reappeared, *before* deciding whether to stack —
                    # otherwise the target would stack the thin set once more
                    # before healing on the following scan. Covers targets the
                    # QC pass above didn't touch (no new subs), which is exactly
                    # the state a target sits in while its files are away.
                    _restore_missing_frames(lib, safe)
                    attempt_n = _auto_stack_frame_count(lib, safe)
                    if attempt_n is None:
                        # No *new* frames to stack — but if the target's stack is
                        # still uncalibrated and a confident master has newly
                        # become available (the beginner added darks after their
                        # first stack), re-stack it once to actually apply them.
                        recheck = _auto_stack_calibration_recheck(settings, lib, safe)
                        if recheck is None:
                            # …and if the target's newest picture came out
                            # materially thinner than one it already made, and
                            # every sub is readable again, heal it once rather
                            # than leave the worse picture standing (the state a
                            # storage hiccup left behind before the readability
                            # preflight existed).
                            heal = _auto_stack_degraded_recheck(lib, safe)
                            if heal is None:
                                skipped.append(safe)
                                continue
                            attempt_n, degraded_fp, heal_detail = heal
                        else:
                            attempt_n, calib_fp = recheck
                    if attempt_n < settings.auto_stack_min_frames:
                        # Too few located subs to make anything but single-frame
                        # colour speckle (the owner-reported gibberish). Hold the
                        # target back — *without* marking the attempt, so the next
                        # scan re-checks and stacks it the moment enough subs solve
                        # — rather than auto-publishing (and auto-editing) noise.
                        # The already-shipped thin-stack warning covers the
                        # notification; this is the "don't silently publish it" half.
                        held_thin.append(
                            {"target": safe, "frames": attempt_n,
                             "min": settings.auto_stack_min_frames})
                        continue
                    depth = _auto_stack_panel_depth(
                        lib, safe, settings.auto_stack_min_frames)
                    if depth is not None:
                        # Same floor, asked of the number that actually describes
                        # a pixel. A mosaic's subs are spread over its panels, so
                        # a count that clears the floor can still be a picture
                        # that is one sub deep everywhere — speckle, published
                        # and auto-edited as the target's newest picture. Held
                        # with the same discipline as the count case: no attempt
                        # marker, so the next scan stacks it the moment the
                        # panels are deep enough (or the owner stacks by hand).
                        held_thin.append(
                            {"target": safe, "frames": attempt_n,
                             "min": settings.auto_stack_min_frames,
                             "panel_depth": depth["depth"],
                             "panels": depth["panels"]})
                        continue
                    unread_hold = _auto_stack_readability_hold(
                        lib, safe, attempt_n, settings.auto_stack_min_frames)
                    if unread_hold is not None:
                        # Some of this target's subs have no file on disk right
                        # now, and stacking without them would publish a worse
                        # picture than the one that already stands. Hold back
                        # *without* marking the attempt — same discipline as
                        # held_thin — so the next scan stacks it the moment the
                        # files come back, instead of stamping the data
                        # "covered" and stranding the degraded result.
                        held_unreadable.append(unread_hold)
                        continue
                    settle_hold = _auto_stack_settle_hold(
                        lib, safe, settings.auto_stack_settle_min)
                    if settle_hold is not None:
                        # Subs are still arriving for this target. Stacking now
                        # would re-stack every night it has, publish a picture of
                        # a night that is not over, and be superseded by the next
                        # poll. Hold *without* marking the attempt — same
                        # discipline as the two holds above — so the first scan
                        # after the subs stop stacks it once, on the whole night.
                        held_settling.append(settle_hold)
                        continue
                    if not arrival_state_read:
                        arrival_state = _incoming_import_state(
                            lib, incoming_prefix)
                        arrival_state_read = True
                    arrival_hold = _auto_stack_arrival_hold(
                        lib, safe, incoming_prefix, arrival_state)
                    if arrival_hold is not None:
                        # The folder itself still holds files the library has no
                        # row for: it is mid-copy, and every count above this was
                        # taken from the rows that *had* arrived. Stacking now
                        # publishes — and auto-edits — a picture of a fraction of
                        # the night; 6 of 742 subs on the owner's own install.
                        # Held with the same discipline as the three holds above:
                        # no attempt marker, so the next scan ingests the rest and
                        # stacks it once, on everything the folder holds.
                        held_settling.append(arrival_hold)
                        continue
                    if settings.mixed_pointing_guard and _mixed_pointing_check(
                            lib, safe) is not None:
                        # Looks like two+ targets in one folder — don't burn a
                        # walk-away stack on one pointing. Skip without marking the
                        # attempt, so the next scan re-checks (and stacks once the
                        # user rejects the odd-target frames), rather than stranding
                        # it.
                        mixed_skipped.append(safe)
                        continue
                    # Record the attempt *before* stacking so that if this stack
                    # crashes the whole process, the watcher won't re-trigger the
                    # identical stack on restart (crash-loop guard). A
                    # calibration-availability re-stack (no new frames) also stamps
                    # its master-set fingerprint first, so a restack that stays
                    # uncalibrated can't loop the recheck on every scan.
                    if calib_fp is not None:
                        _mark_auto_stack_calib_retrigger(lib, safe, calib_fp)
                    if degraded_fp is not None:
                        _mark_auto_stack_degraded_heal(lib, safe, degraded_fp)
                    _mark_auto_stack_attempt(lib, safe, attempt_n)
                    # Before the stack, while the old picture is still the one
                    # shown: whose pin is on it (``_settle_app_pin_after_stack``).
                    shown_before = _displayed_picture_state(lib, safe)
                    res = _stack_target(
                        settings, jm, job, lib, safe,
                        auto_bind_calibration=settings.auto_bind_calibration,
                        auto=True)
                    if res.get("cancelled"):
                        # A user cancel mid-stack is a survivable, non-crash outcome
                        # that recorded no run and raised no exception, so it never
                        # reaches the except handler below. Clear the crash-loop
                        # marker written at line ~123 (exactly as that handler does
                        # for a survivable error) — otherwise the target is stranded
                        # and never auto-stacked again until brand-new frames arrive
                        # — and don't report a cancelled target as stacked. The loop
                        # breaks on the next iteration's cancel check anyway.
                        with contextlib.suppress(Exception):
                            _clear_auto_stack_attempt(lib, safe)
                        if calib_fp is not None:
                            with contextlib.suppress(Exception):
                                _clear_auto_stack_calib_retrigger(lib, safe)
                        if degraded_fp is not None:
                            with contextlib.suppress(Exception):
                                _clear_auto_stack_degraded_heal(lib, safe)
                        summary["cancelled"] = True
                        break
                    stacked.append(safe)
                    if degraded_fp is not None:
                        # Report the heal only once it actually happened — the
                        # checks between the recheck and here (thin floor, mixed
                        # pointings) can still hold the target back.
                        healed.append(heal_detail)
                    # Optionally finish the fresh master into a picture (the same
                    # Auto-recipe chain the one-click Process/Reprocess use), so
                    # the fully-unattended path returns a finished image, not a
                    # flat linear master. Best-effort: never sinks the batch.
                    run_id = res.get("run_id")
                    # The per-target override wins over the library setting, and
                    # survives the night because it lives in the project rather
                    # than in a page's state — the owner made "easy to override"
                    # a condition of turning this on (see webapp/auto_edit_pref).
                    new_run_finished = False
                    if run_id is not None and not job.cancel_requested() and \
                            _wants_auto_edit_for(
                                lib, safe, settings.auto_edit_on_autostack):
                        if _auto_edit_process_run(
                                lib, safe, run_id,
                                auto_crop=settings.auto_crop_border,
                                **_auto_look_kwargs(settings)) is not None:
                            auto_edited += 1
                            new_run_finished = True
                    _settle_app_pin_after_stack(lib, safe, shown_before, run_id,
                                                new_run_finished=new_run_finished)
                except Exception as exc:  # noqa: BLE001 — one target shouldn't sink the batch
                    # The process survived this failure, so the crash-loop marker
                    # written at line 123 must be cleared — otherwise a *transient*
                    # error (flapping mount, momentary lock) would strand the
                    # target's auto-stack permanently. A true process-killing crash
                    # never reaches here, so this doesn't weaken the crash-loop guard.
                    with contextlib.suppress(Exception):
                        _clear_auto_stack_attempt(lib, safe)
                    if calib_fp is not None:
                        with contextlib.suppress(Exception):
                            _clear_auto_stack_calib_retrigger(lib, safe)
                    if degraded_fp is not None:
                        with contextlib.suppress(Exception):
                            _clear_auto_stack_degraded_heal(lib, safe)
                    # A cancel that surfaced as a raise (rather than a graceful
                    # cancelled result) is a cancel, not a target error — classify
                    # it as one and stop, mirroring the QC/solve loop above.
                    if job.cancel_requested():
                        summary["cancelled"] = True
                        break
                    log.warning("auto-stack failed for %s: %s", safe, exc)
                    stack_errors[safe] = str(exc)
            summary["auto_stacked"] = stacked
            summary["auto_stack_skipped"] = skipped
            if held_thin:
                summary["auto_stack_held_thin"] = held_thin
            if held_unreadable:
                summary["auto_stack_held_unreadable"] = held_unreadable
            if held_settling:
                summary["auto_stack_held_settling"] = held_settling
            if healed:
                summary["auto_stack_healed"] = healed
            if mixed_skipped:
                summary["auto_stack_mixed_skipped"] = mixed_skipped
            if legacy_skipped:
                summary["auto_stack_legacy_skipped"] = legacy_skipped
            if auto_edited:
                summary["auto_edited"] = auto_edited
            if stack_errors:
                summary["stack_errors"] = stack_errors
        return summary
    finally:
        lib.close()


def submit_build_master(
    settings: Settings, jm: JobManager, *,
    kind: str, source_dir: str, name: str | None = None,
    method: str = "median", sigma: float = 3.0,
    require_declared_kind: bool = False,
) -> Job:
    """Build a master dark/flat/bias from a folder of raw FITS frames and
    register it in the library-level calibration store.

    ``require_declared_kind`` drops a frame whose header declares a *different*
    slot (a light, a flat in a dark build). It is set only by the one-click
    **discovered-folder** build, which picked the kind from a handful of sampled
    headers — see :func:`seestack.calibrate.masters.build_master`. A build the user
    aimed at a folder themselves still takes what is in it, as it always has."""
    def body(job: Job) -> dict[str, Any]:
        from webapp import calibration
        from seestack.calibrate.masters import build_master

        paths = calibration.find_fits_in_dir(source_dir)
        if not paths:
            raise FileNotFoundError(f"No FITS files found in {source_dir}")
        job.set_progress("loading", 0, len(paths), f"{len(paths)} frames")
        skipped: list[tuple[str, str]] = []
        built = build_master(
            paths, kind=kind, method=method, sigma=sigma,
            progress=_progress(jm, job),
            should_stop=job.cancel_requested,
            skipped=skipped,
            require_declared_kind=require_declared_kind,
        )
        if built is None:
            # Cancelled mid-build (no master was written). Surface a cancellation
            # sentinel so the worker classifies the job 'cancelled', not 'done'.
            return {"cancelled": True}
        array, meta = built
        entry = calibration.register_master(
            settings.resolved_library_root, name=name or "", array=array, meta=meta,
        )
        # Bucket the dropped frames so the Jobs page can tell the user how many of
        # their frames were actually used vs. set aside (and why) — not just a bare
        # "done" with a silently smaller master.
        skipped_buckets: dict[str, int] = {}
        for _fname, reason in skipped:
            skipped_buckets[reason] = skipped_buckets.get(reason, 0) + 1
        return {
            "id": entry["id"], "name": entry["name"], "kind": entry["kind"],
            "n_frames": entry["n_frames"], "width_px": entry["width_px"],
            "height_px": entry["height_px"],
            "n_skipped": len(skipped), "skipped_buckets": skipped_buckets,
            # How many frames the user actually pointed at, so a build that was
            # sampled down to the memory bound can say so. A beginner who drops
            # 200 darks and reads "built from 64 frames" has no way to tell
            # whether 136 failed or the app is broken; it did neither.
            "n_supplied": meta.n_supplied,
            # What the frames' own IMAGETYP cards said, and the plain-language
            # verdict on whether they agree with the kind that was asked for —
            # so "you just built a master dark out of your subs" is said at the
            # moment it happens, not only next time the Calibration page loads.
            # Both are None/absent when no frame carried a card we recognise.
            "header_kinds": dict(meta.header_kinds or {}),
            "header_note": calibration.header_kind_note(
                entry["kind"], meta.header_kinds, entry["n_frames"]),
            # The coldest and warmest frame that went in, and the sentence for a
            # master dark whose own frames straddle two nights — said here, at
            # the moment it is built, as well as on the Calibration page. A
            # master's single stamped temperature is a median, so without these
            # a blend of a cold night and a warm one looks like a clean build.
            # Both None (and the note absent) when no frame recorded a
            # temperature, and on every kind but a dark.
            "sensor_temp_min_c": meta.sensor_temp_min_c,
            "sensor_temp_max_c": meta.sensor_temp_max_c,
            "temp_note": calibration.master_temp_note(
                entry["kind"], meta.sensor_temp_min_c, meta.sensor_temp_max_c),
        }

    return jm.submit("build_master", body)


class AutoGradeCounts(NamedTuple):
    """How many frames one auto-grade pass moved, in each direction.

    ``rejected`` is what the pass took away; ``restored`` is what it *gave back*
    (frames it had rejected against a smaller, noisier population that the
    now-larger night no longer flags). Both are worth saying out loud — the app
    narrates what automation did everywhere else, and a sub silently reappearing
    is as confusing as one silently vanishing.
    """

    rejected: int
    restored: int


def _auto_grade_target(proj: Any, settings: Settings) -> AutoGradeCounts:
    """Run auto-grade over a target's accepted frames and apply the rejections
    (the opt-in ``auto_grade_frames`` pipeline hook). Returns how many frames the
    pass rejected and how many it put back.
    Best-effort: grading must never sink a QC/ingest pass.

    ``grade_frames`` caps a *single* pass at ``MAX_REJECT_FRACTION`` of the
    considered set, but this hook re-grades a target on **every** scan and a
    Seestar drips subs continuously, so an actively-imaged target is re-graded
    many times. Two problems came out of that, and one grading pass over one
    stable population fixes both: we hand ``grade_frames`` the target's own
    ``auto:grade`` rejects as its ``reconsider`` list, so the set it decides over
    is "everything auto-grade has ever considered" — the accepted non-override
    frames **plus** the ones it already dropped.

    1. *The cap was per-pass.* Each pass used to re-centre on the **shrinking**
       survivor set (removing the low tail raises the median and tightens the
       MAD), so borderline frames that cleared the practical-significance floor
       last pass crossed it this pass and the cumulative auto-rejected fraction
       crept past the documented 25% rail (measured to converge at ~29% on a
       bimodal session). Grading over the combined set measures ``grade_frames``'
       own cap against that original population directly, so the rail is
       cumulative with no external budget arithmetic.
    2. *Machine decisions were permanent.* A frame rejected **early** — graded
       against a tiny, noisy population — stayed rejected forever even once
       hundreds of good subs made it plainly typical, silently losing the user a
       good sub. The same pass now names those frames in ``report.re_accept`` and
       we put them back.

    The combined set is invariant under auto-grade's own moves (a frame only ever
    swaps halves), so the pass is deterministic across scans and can't oscillate.
    A user decision is never touched: ``user_override`` frames are excluded from
    ``reconsider``, and the re-accept step only clears an ``auto:grade`` reason.
    """
    from seestack.qc.grading import apply_grade_reaccepts, apply_grade_report, grade_frames

    try:
        all_frames = list(proj.iter_frames())
        accepted = [f for f in all_frames if f.accept]
        # Frames auto-grade itself already rejected (machine decision, not a user
        # override) still belong to its population. Streak/QC/manual rejects are a
        # different decision and stay out of it entirely — neither counted nor
        # reconsidered.
        reconsider = [
            f for f in all_frames
            if not f.accept and not f.user_override
            and (f.reject_reason or "").startswith("auto:grade")
        ]
        if not accepted and not reconsider:
            return AutoGradeCounts(0, 0)
        report = grade_frames(
            accepted,
            sensitivity=settings.auto_grade_sensitivity,
            reconsider=reconsider,
        )
        changed = apply_grade_report(proj, report)
        restored = apply_grade_reaccepts(proj, report)
        if changed:
            log.info("Auto-grade rejected %d frame(s): %s", len(changed),
                     ", ".join(f"{r.name} ({r.primary_metric})"
                               for r in report.recommendations if r.frame_id in set(changed)))
        if restored:
            log.info(
                "Auto-grade re-accepted %d frame(s) the larger population no "
                "longer flags: %s", len(restored),
                ", ".join(str(fid) for fid in restored),
            )
        return AutoGradeCounts(len(changed), len(restored))
    except Exception as exc:  # noqa: BLE001 — advisory automation, never fatal
        log.warning("Auto-grade failed: %s", exc)
        return AutoGradeCounts(0, 0)


def submit_qc_solve(settings: Settings, jm: JobManager, safe: str) -> Job:
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            proj = lib.open_target(safe)
            try:
                summary = run_qc_and_solve(
                    proj,
                    astap_path=settings.astap_path,
                    astap_fov_deg=settings.astap_fov_deg,
                    astap_timeout_s=settings.astap_timeout_s,
                    max_workers=settings.cpu_workers,
                    run_qc=settings.auto_qc or True,
                    run_solve=settings.auto_solve or True,
                    use_solve_hints=settings.astap_use_solve_hints,
                    auto_reject_streaks=not settings.keep_streaked_frames,
                    bootstrap_solve=settings.astap_bootstrap_solve,
                    progress=_progress(jm, job),
                    should_stop=job.cancel_requested,
                )
                summary = dict(summary)
                if settings.auto_grade_frames:
                    counts = _auto_grade_target(proj, settings)
                    if counts.rejected:
                        summary["auto_graded"] = counts.rejected
                    if counts.restored:
                        summary["auto_regraded_back"] = counts.restored
            finally:
                proj.close()
            lib.refresh_target_stats(safe)
            if job.cancel_requested():
                # QC/solve honours the cancel between frame completions and
                # returns its (truthy) partial summary with no cancelled marker;
                # surface it at the top level so the job is classified 'cancelled'
                # rather than a misleading 'done'. Partial QC results are already
                # persisted, so nothing is lost either way.
                summary["cancelled"] = True
            return summary
        finally:
            lib.close()

    return jm.submit("qc_solve", body, target=safe)


def submit_rescue_unsolved(settings: Settings, jm: JobManager, safe: str) -> Job:
    """"Try harder to locate these subs" — the deep-image rescue, on demand.

    On a faint / star-poor target a single 10 s sub has too few stars for ASTAP,
    so most subs stay *accepted but un-located* and ``run_stack`` silently leaves
    them out — the beginner's picture stays a noisy handful of frames. The cure
    already exists and is measured (``seestack.solve.bootstrap``: integrate the
    un-located subs into one deeper image, solve **that** once, and propagate the
    position back to each sub), but until now it could only be reached by finding
    ``astap_bootstrap_solve`` in Settings — which is exactly the user who does not
    know to look.

    So this runs **only** the rescue: no QC pass and, deliberately, no per-sub
    solve pass. Re-running the ladder that already failed on every one of these
    subs would cost minutes and locate nothing new; the rescue is the new lever,
    and it is what the button promises.

    Independent of ``settings.astap_bootstrap_solve``: the user asked for it by
    pressing the button, which is a stronger signal than a global default. The
    setting keeps its own meaning — "do this automatically from now on" — and is
    neither read nor written here, so nothing about the install changes.

    Non-destructive: the rescue only ever *adds* a WCS to a sub that had none,
    never touches an already-solved or rejected sub, and skips any member it
    cannot register confidently (see the module docstring).
    """
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            proj = lib.open_target(safe)
            try:
                summary = dict(run_qc_and_solve(
                    proj,
                    astap_path=settings.astap_path,
                    astap_fov_deg=settings.astap_fov_deg,
                    astap_timeout_s=settings.astap_timeout_s,
                    max_workers=settings.cpu_workers,
                    run_qc=False,
                    run_solve=False,
                    bootstrap_solve=True,
                    progress=_progress(jm, job),
                    should_stop=job.cancel_requested,
                ))
            finally:
                proj.close()
            lib.refresh_target_stats(safe)
            if job.cancel_requested():
                summary["cancelled"] = True
            return summary
        finally:
            lib.close()

    return jm.submit("rescue_unsolved", body, target=safe)


def submit_process_target(settings: Settings, jm: JobManager, safe: str) -> Job:
    """The one-click process job for ``safe`` (see ``submit_process_target_once``)."""
    return submit_process_target_once(settings, jm, safe)[0]


def submit_process_target_once(
    settings: Settings, jm: JobManager, safe: str,
) -> tuple[Job, bool]:
    """One-click "process this target": QC + plate-solve every frame, auto-grade
    (when enabled), then stack — the whole ``drop files → good image`` middle in
    one job, so the user reaches a finished stack without configuring the global
    auto toggles or hand-filling the Stack form.

    Reuses the same primitives as the auto pipeline (``run_qc_and_solve`` →
    ``_auto_grade_target`` → ``_stack_target``) but scoped to one target and run
    on demand regardless of the ``auto_*`` settings. The stack uses the target's
    saved defaults (falling back to the global defaults), exactly like auto-stack,
    and is **non-destructive** — a new ``stack_runs`` row alongside any existing
    output. The stack step is skipped (with a reason) when nothing is
    plate-solved yet or the job was cancelled during QC/solve.
    """
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            proj = lib.open_target(safe)
            try:
                summary = dict(run_qc_and_solve(
                    proj,
                    astap_path=settings.astap_path,
                    astap_fov_deg=settings.astap_fov_deg,
                    astap_timeout_s=settings.astap_timeout_s,
                    max_workers=settings.cpu_workers,
                    run_qc=True,
                    run_solve=True,
                    use_solve_hints=settings.astap_use_solve_hints,
                    auto_reject_streaks=not settings.keep_streaked_frames,
                    bootstrap_solve=settings.astap_bootstrap_solve,
                    progress=_progress(jm, job),
                    should_stop=job.cancel_requested,
                ))
                if settings.auto_grade_frames:
                    counts = _auto_grade_target(proj, settings)
                    if counts.rejected:
                        summary["auto_graded"] = counts.rejected
                    if counts.restored:
                        summary["auto_regraded_back"] = counts.restored
                solved_accepted = _solved_accepted_count(proj)
                # Pre-flight mixed-pointing check while the project is still open
                # (below reflects the post-grade accept state the stack will use).
                mixed = (_detect_mixed_pointings(proj)
                         if settings.mixed_pointing_guard else None)
            finally:
                proj.close()
            lib.refresh_target_stats(safe)

            summary["solved_accepted"] = solved_accepted
            if job.cancel_requested():
                # Cancelled *during* QC/solve, before the stack. Surface the
                # cancel at the top level (mirroring the stack-phase cancel below)
                # so the job is classified 'cancelled', not a misleading 'done'.
                summary["cancelled"] = True
                summary["stacked"] = False
                summary["stack_skipped_reason"] = "cancelled"
                return summary
            if solved_accepted == 0:
                # Nothing to combine yet (e.g. ASTAP not set up, so no frame has a
                # WCS). Leave a clear reason instead of failing the whole job.
                summary["stacked"] = False
                summary["stack_skipped_reason"] = "no_solved_frames"
                return summary
            if mixed is not None:
                # The batch looks like two+ targets in one folder — stacking would
                # burn the run on one pointing and silently drop the rest. Skip
                # with guidance instead (guard is opt-in; off by default).
                summary["stacked"] = False
                summary["stack_skipped_reason"] = "mixed_pointings"
                summary["mixed_pointings"] = _mixed_pointing_summary(mixed)
                summary["mixed_pointings_message"] = _mixed_pointing_message(mixed)
                return summary
            shown_before = _displayed_picture_state(lib, safe)
            summary["stack"] = _stack_target(
                settings, jm, job, lib, safe,
                auto_bind_calibration=settings.auto_bind_calibration,
                auto=True)
            if summary["stack"].get("cancelled"):
                # Cancelled *during* the stack: no run was written. Surface the
                # cancellation at the top level (mirroring submit_stack /
                # reprocess_all) so JobMan._run's ``engine_cancelled`` check
                # classifies the job 'cancelled' rather than 'done' — otherwise a
                # user who cancels mid-stack sees a misleading "done" with
                # ``stacked:True``/``run_id:None`` on the Jobs page.
                summary["cancelled"] = True
                summary["stacked"] = False
                return summary
            summary["stacked"] = True
            run_id = summary["stack"].get("run_id")
            if run_id is not None and not job.cancel_requested():
                # Chain a one-click auto-edit onto the fresh master so the result
                # is a finished *picture*, not a flat linear stack: save the Auto
                # recipe as the run's editor recipe (so it opens edited) and
                # re-render its History/Target thumbnail through that recipe.
                # Best-effort — a failure here never fails the whole Process job;
                # the linear master is already recorded.
                n_ops = _auto_edit_process_run(
                    lib, safe, run_id, auto_crop=settings.auto_crop_border,
                    **_auto_look_kwargs(settings))
                if n_ops is not None:
                    summary["auto_edited"] = n_ops
            if not job.cancel_requested():
                settled = _settle_app_pin_after_stack(
                    lib, safe, shown_before, run_id,
                    new_run_finished=summary.get("auto_edited") is not None)
                if settled is not None:
                    summary["cover"] = settled
            return summary
        finally:
            lib.close()

    # A process job for this target that is still waiting its turn is the same
    # job — hand it back rather than queue a second whole-target stack.
    return jm.submit_unless_queued("process_target", body, target=safe)


def submit_stack(
    settings: Settings, jm: JobManager, safe: str, options: dict[str, Any]
) -> Job:
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            shown_before = _displayed_picture_state(lib, safe)
            res = _stack_target(settings, jm, job, lib, safe, options=options)
            if not res.get("cancelled") and not job.cancel_requested():
                settled = _settle_app_pin_after_stack(
                    lib, safe, shown_before, res.get("run_id"),
                    new_run_finished=False)
                if settled is not None:
                    res["cover"] = settled
            return res
        finally:
            lib.close()

    return jm.submit("stack", body, target=safe)


def _stack_options_from_run_json(options_json: str | None) -> dict[str, Any] | None:
    """Parse a stack run's ``options_json`` back into a plain ``StackOptions``
    dict, or ``None`` when the run isn't a genuine stack.

    Editor-export and channel-combine runs are also recorded in ``stack_runs``
    but store a different shape (``{"editor_recipe": …}`` / ``{"channel_combine":
    …}``), so they're rejected — we only want to reuse the settings that produced
    an actual integration. Empty/garbage/unknown-only JSON also yields ``None``
    so the caller falls back to the target's saved defaults.
    """
    if not options_json:
        return None
    try:
        data = json.loads(options_json)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict) or "editor_recipe" in data or "channel_combine" in data:
        return None
    import dataclasses

    from seestack.stack.stacker import StackOptions

    valid = {f.name for f in dataclasses.fields(StackOptions)}
    clean = {k: v for k, v in data.items() if k in valid}
    return clean or None


def _last_stack_options_for_target(lib: Library, safe: str) -> dict[str, Any] | None:
    """The most recent *genuine* stack run's options for a target, or ``None``.

    Walks the target's runs newest-first and returns the first that parses as a
    real ``StackOptions`` dict (skipping editor/combine runs), so a reprocess
    reuses exactly the settings that made the target's current image.
    """
    proj = lib.open_target(safe)
    try:
        for run in proj.iter_stack_runs():  # newest first
            opts = _stack_options_from_run_json(run.options_json)
            if opts is not None:
                return opts
    finally:
        proj.close()
    return None


def _newest_genuine_stack_run(proj) -> StackRunRow | None:
    """The target's most recent *genuine* stack run (the first, newest-first, whose
    options parse as a real ``StackOptions`` — skipping editor-export/combine runs),
    or ``None`` when it has none. Shared by the reprocess reuse/stale logic and the
    stale-target count so they agree on what "the current image's stack" is.
    """
    for run in proj.iter_stack_runs():  # newest first
        if _stack_options_from_run_json(run.options_json) is not None:
            return run
    return None


def _last_stack_version_for_target(lib: Library, safe: str) -> str | None:
    """The ``engine_version`` of the target's most recent *genuine* stack run
    (skipping editor/combine runs), or ``None`` when it has no genuine stack or
    that run predates version tracking. Used by the "reprocess only stale targets"
    filter to skip targets already stacked on the current build.
    """
    proj = lib.open_target(safe)
    try:
        run = _newest_genuine_stack_run(proj)
        return run.engine_version if run is not None else None
    finally:
        proj.close()


def _skip_unreadable_target(what: str, safe: str) -> None:
    """Log that one target's project DB could not be read, and carry on.

    The three library-wide read-outs below — :func:`reprocess_status`,
    :func:`auto_cast_summary`, :func:`auto_highlight_summary` — each walk every
    target's own SQLite, and all three land on **one** page: Settings (the
    reprocess scope and its counts, the two Auto read-outs) plus the navbar's
    outdated-targets badge. So a single unreadable project — a truncated
    ``project.sqlite``, a schema a newer build wrote, a target folder a NAS mount
    took away mid-read — used to 500 all three at once, blanking the page that
    exists to *run* maintenance exactly when something needed maintaining, and
    with nothing on screen to say which target was at fault.

    Every other cross-target reader in the app already skips the one broken
    target and answers for the rest — ``routers/gallery.py`` ("one broken project
    must not 500 the wall"), ``routers/sky.py``, ``routers/overtrim.py``,
    ``routers/newsubs.py``, ``refinish.py``, ``routers/incominglag.py`` — and
    these three are now the same shape. The log line is the only place the
    failure is reported, deliberately: these are counts, and a roll-up has no
    per-target row to hang a message on.

    A target that fails *partway* through keeps whatever it contributed before it
    failed. Deliberate, and not worth all-or-nothing bookkeeping: these DBs break
    on open, not between two reads of one connection, and the numbers at stake are
    a broken target's own.
    """
    log.warning("%s: skipping unreadable target %s", what, safe, exc_info=True)


def reprocess_status(lib: Library) -> dict[str, Any]:
    """Count targets whose current image is stale relative to the running build.

    A target is **outdated** when its most recent *genuine* stack was produced by
    a different app version than the one now running (including a run that predates
    version tracking, ``engine_version`` ``None`` — it was made by some older
    build). A target with no genuine stack yet is neither outdated nor up to date:
    there's no existing image to refresh, so it's excluded from both counts (it
    isn't "stale", it just hasn't been stacked). This drives the proactive
    "N targets were made with an older version — reprocess" nudge, so it counts
    only images a reprocess would actually change.

    It also counts how many of those targets currently *display* a *finished*
    picture (:func:`_run_is_a_finished_picture` on the run
    :func:`_displayed_picture_run` picks). A reprocess writes each restack as a
    new, unedited run, and the displayed picture is the newest one — so with the
    batch's "also auto-edit" switch off, every one of these targets goes back to
    showing a flat linear stack until it is edited or re-run. Nothing is lost
    (the edits stay on their own runs, reachable in History), but the wall
    changes, and it used to change silently: the confirm dialog promised
    "your existing edits are untouched", which is true and answers a different
    question. ``finished_pictures_stale_only`` is the same count restricted to
    the targets a ``stale_only`` batch would actually restack, so the dialog can
    quote the number that matches the scope the user picked.

    ``new_light``/``new_light_subs`` are the third scope's own pair: how many
    targets hold accepted-and-solved subs their own picture does not contain, and
    how many such subs there are in all — the sentence the "Bring my pictures up
    to date" button needs before it queues hours of CPU. "Does not contain" is
    wider than "shot since" and deliberately so; the reasoning is on
    :func:`webapp.routers.newsubs.new_light_since_picture`. They are asked through
    :func:`webapp.routers.newsubs.new_light_since_picture`, the same helper the
    Dashboard note is built on, so the note and the batch can never name
    different targets. ``finished_pictures_new_light_only`` completes the set:
    the finished-picture warning must never quote a number bigger than the batch
    will touch, so each scope needs its own.

    Note the two pairs of counters are deliberately **not** the same population.
    ``outdated``/``up_to_date`` describe *images a reprocess would change*, so a
    target with no genuine stack is in neither. The finished-picture counters
    describe *targets the batch will restack*, which is every target —
    ``stale_only`` skips only those whose newest genuine stack is already on this
    build, so a target with no genuine stack at all (an editor export and
    nothing else) is restacked by both modes and counts in both.

    ``hand_finished`` / ``hand_finished_stale_only`` / ``hand_finished_new_light_only``
    are the subset of each finished count whose displayed picture the **owner**
    finished (a finished picture with no ``editor_auto_baked_look`` stamp): the
    ones a batch keeps on the wall rather than replaces
    (:func:`_settle_cover_after_restack`), so the dialog can say which promise
    applies to how many — the auto-finished ones are re-finished, the
    hand-finished ones are kept.

    Returns ``{current_version, outdated, up_to_date, total_targets,
    finished_pictures, finished_pictures_stale_only,
    finished_pictures_new_light_only, hand_finished, hand_finished_stale_only,
    hand_finished_new_light_only, new_light, new_light_subs}``.
    """
    from webapp.routers.editor import AUTO_EDIT_BAKED_LOOK_PREFIX
    from webapp.routers.newsubs import new_light_since_picture

    outdated = 0
    up_to_date = 0
    total = 0
    finished = 0
    finished_stale_only = 0
    new_light = 0
    new_light_subs = 0
    finished_new_light = 0
    hand_finished = 0
    hand_finished_stale_only = 0
    hand_finished_new_light = 0
    for entry in lib.list_targets():
        total += 1
        # One unreadable project must not cost the whole read-out — see
        # :func:`_skip_unreadable_target`. The target still counts in
        # ``total_targets`` (it exists); it simply lands in no bucket, exactly as
        # a never-stacked one already does.
        try:
            proj = lib.open_target(entry.safe_name)
        except Exception:  # noqa: BLE001 — one broken project must not 500 the page
            _skip_unreadable_target("reprocess status", entry.safe_name)
            continue
        try:
            runs = list(proj.iter_stack_runs())  # newest first
            run = next((r for r in runs
                        if _stack_options_from_run_json(r.options_json) is not None),
                       None)
            shown = _displayed_picture_run(
                runs, getattr(entry, "cover_stack_run_id", None))
            is_finished = (shown is not None
                           and _run_is_a_finished_picture(proj, shown))
            is_hand_finished = bool(
                is_finished and not proj.get_meta(
                    f"{AUTO_EDIT_BAKED_LOOK_PREFIX}{shown.id}"))
            # Asked of the rows already in hand, so this costs one indexed COUNT
            # per target rather than a second walk of the library. The run it
            # measures is deliberately *not* ``run`` above: the note's own rule
            # is the displayed picture's stack, and a second spelling is how the
            # Dashboard and this page would come to disagree about which targets
            # are behind.
            _, n_new = new_light_since_picture(
                proj, runs, getattr(entry, "cover_stack_run_id", None))
        except Exception:  # noqa: BLE001 — one broken project must not 500 the page
            _skip_unreadable_target("reprocess status", entry.safe_name)
            continue
        finally:
            proj.close()
        if run is not None:
            if run.engine_version == APP_VERSION:
                up_to_date += 1
            else:
                outdated += 1
        has_new_light = n_new > 0
        if has_new_light:
            new_light += 1
            new_light_subs += n_new
        if is_finished:
            finished += 1
            hand_finished += int(is_hand_finished)
            # What ``stale_only`` actually skips: a target whose newest genuine
            # stack is already this build (``_last_stack_version_for_target``).
            # Everything else — including a target with no genuine stack — is
            # restacked either way.
            if run is None or run.engine_version != APP_VERSION:
                finished_stale_only += 1
                hand_finished_stale_only += int(is_hand_finished)
            # And ``new_light_only`` restacks exactly the targets with new
            # light, so its share of the warning is a plain intersection.
            if has_new_light:
                finished_new_light += 1
                hand_finished_new_light += int(is_hand_finished)
    return {
        "current_version": APP_VERSION,
        "outdated": outdated,
        "up_to_date": up_to_date,
        "total_targets": total,
        # How many targets would visibly change if the batch ran without
        # auto-editing its results — see the docstring. Additive: an older
        # frontend ignores these keys and behaves exactly as before.
        "finished_pictures": finished,
        "finished_pictures_stale_only": finished_stale_only,
        "finished_pictures_new_light_only": finished_new_light,
        # …and of those, the ones the owner finished himself — kept on the wall
        # by the batch rather than replaced. Additive, same as the trio above.
        "hand_finished": hand_finished,
        "hand_finished_stale_only": hand_finished_stale_only,
        "hand_finished_new_light_only": hand_finished_new_light,
        # The "Bring my pictures up to date" scope's own size, so its confirm
        # dialog can say what it is about to queue without a second
        # cross-target read.
        "new_light": new_light,
        "new_light_subs": new_light_subs,
    }


def auto_cast_summary(lib: Library) -> dict[str, Any]:
    """Aggregate every auto-edited run's finished sky-background cast into one
    library-wide "does Auto land neutral?" read-out.

    Each unattended auto-edit (Process-target / reprocess-everything / watcher
    auto-stack) stamps the finished picture's residual sky-background cast into
    that run's provenance (``editor_auto_skycast:{run_id}`` project meta — r/g/b
    sky medians + a neutral/colour verdict, see ``measure_sky_cast``). Read on
    their own those are one dimmed History line each; aggregated they answer the
    exact question the deferred "vet on REAL data: does Auto's colour path leave a
    background cast?" items need — *on how many of the owner's real auto-edited
    runs did the ``color_calibrate → SCNR`` path actually land the background
    neutral, and when it didn't, which way did it skew?*

    Pure read-only aggregation over data already on disk: iterates every target's
    stack runs, reads the stamped cast metas, and tallies the neutral/cast split,
    the counts by dominant tint, and the median per-channel deviation. Runs whose
    measurement couldn't be taken (``cast == "unknown"`` — a failed/empty stack)
    are ignored so they neither inflate nor skew the split. Empty (all zeros) until
    auto-edited runs accrue.

    Returns ``{measured, neutral, cast, by_cast, median_deviation}`` where
    ``measured`` is the number of auto-edited runs with a usable cast reading,
    ``neutral``/``cast`` split it, ``by_cast`` counts the dominant tints among the
    cast runs, and ``median_deviation`` is the median largest per-channel departure
    from grey across the measured runs (``None`` when nothing is measured).
    """
    import numpy as np

    from webapp.routers.editor import AUTO_EDIT_SKYCAST_PREFIX

    neutral = 0
    cast = 0
    by_cast: dict[str, int] = {}
    deviations: list[float] = []
    for entry in lib.list_targets():
        # Skipped rather than fatal, like its two siblings — see
        # :func:`_skip_unreadable_target`.
        try:
            proj = lib.open_target(entry.safe_name)
        except Exception:  # noqa: BLE001 — one broken project must not 500 the page
            _skip_unreadable_target("auto cast summary", entry.safe_name)
            continue
        try:
            for run in proj.iter_stack_runs():
                raw = proj.get_meta(f"{AUTO_EDIT_SKYCAST_PREFIX}{run.id}")
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(parsed, dict):
                    continue
                verdict = parsed.get("cast")
                if not isinstance(verdict, str) or verdict == "unknown":
                    continue  # not measurable — don't count it either way
                dev = parsed.get("deviation")
                if isinstance(dev, (int, float)):
                    deviations.append(float(dev))
                if verdict == "neutral" or parsed.get("neutral") is True:
                    neutral += 1
                else:
                    cast += 1
                    by_cast[verdict] = by_cast.get(verdict, 0) + 1
        except Exception:  # noqa: BLE001 — one broken project must not 500 the page
            _skip_unreadable_target("auto cast summary", entry.safe_name)
            continue
        finally:
            proj.close()
    measured = neutral + cast
    median_dev = float(np.median(deviations)) if deviations else None
    return {
        "measured": measured,
        "neutral": neutral,
        "cast": cast,
        "by_cast": by_cast,
        "median_deviation": (round(median_dev, 5)
                             if median_dev is not None else None),
    }


def auto_highlight_summary(lib: Library) -> dict[str, Any]:
    """Aggregate every auto-edited run's highlight measurement into one
    library-wide "how often does Auto leave a blown-out core?" read-out.

    The sibling of :func:`auto_cast_summary`, and it exists for the same reason:
    the *automatic* highlight-clip cue is deliberately real-data-gated — a
    threshold picked from a synthetic scene would silently change everyone's
    picture — and nothing on disk said how often a genuinely blown core actually
    occurs on the owner's stacks, or how severe it is when it does. Each
    unattended auto-edit now stamps what the editor's "Hold back highlights"
    solver would offer on the picture it just made
    (``editor_auto_highlight:{run_id}`` project meta, see
    ``AUTO_EDIT_HIGHLIGHT_PREFIX``), and this turns those per-run readings into
    the distribution that decision needs.

    Pure read-only aggregation over data already on disk. A run whose
    measurement could not be taken has no meta at all and is simply not counted,
    so "measured and clean" and "not measured" never blur together.

    Returns ``{measured, blown, median_strength, median_flat_fraction,
    max_flat_fraction}`` — ``measured`` is the number of auto-edited runs with a
    reading, ``blown`` how many of those had a recoverable blown core, and the
    three statistics describe the blown ones only (``None`` when there are none).
    """
    import numpy as np

    from webapp.routers.editor import AUTO_EDIT_HIGHLIGHT_PREFIX

    measured = 0
    strengths: list[float] = []
    fractions: list[float] = []
    for entry in lib.list_targets():
        # Skipped rather than fatal, like its two siblings — see
        # :func:`_skip_unreadable_target`.
        try:
            proj = lib.open_target(entry.safe_name)
        except Exception:  # noqa: BLE001 — one broken project must not 500 the page
            _skip_unreadable_target("auto highlight summary", entry.safe_name)
            continue
        try:
            for run in proj.iter_stack_runs():
                raw = proj.get_meta(f"{AUTO_EDIT_HIGHLIGHT_PREFIX}{run.id}")
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(parsed, dict):
                    continue
                measured += 1
                strength = parsed.get("strength")
                if not isinstance(strength, (int, float)):
                    continue  # measured, nothing to suggest — a clean core
                strengths.append(float(strength))
                frac = parsed.get("flat_fraction")
                if isinstance(frac, (int, float)):
                    fractions.append(float(frac))
        except Exception:  # noqa: BLE001 — one broken project must not 500 the page
            _skip_unreadable_target("auto highlight summary", entry.safe_name)
            continue
        finally:
            proj.close()
    return {
        "measured": measured,
        "blown": len(strengths),
        "median_strength": (round(float(np.median(strengths)), 3)
                            if strengths else None),
        "median_flat_fraction": (round(float(np.median(fractions)), 4)
                                 if fractions else None),
        "max_flat_fraction": (round(float(max(fractions)), 4)
                              if fractions else None),
    }


def _refresh_target(settings: Settings, jm: JobManager, job: Job,
                    lib: Library, safe: str) -> None:
    """Deep-rescan one target before it's restacked: re-run QC + plate-solve over
    *all* its existing library frames (not just new ones) and re-apply auto-grade,
    so a "reprocess everything" after an in-place upgrade also picks up QC / solve /
    grading improvements — not only the stacker's.

    ``run_qc_and_solve`` is called with ``only_new_qc=False`` so the metrics are
    re-derived for every frame with the current engine; ``apply_qc_result_to_db``
    still honours a user's manual accept/reject (``user_override``), so re-QC never
    clobbers a hand-made decision. Solving is best-effort — with no ASTAP available
    it simply solves nothing. Auto-grade is applied only when the user has grading
    enabled (``auto_grade_frames``), matching the ordinary ingest pipeline.

    Best-effort and self-contained: a refresh failure is logged and swallowed so it
    can never sink the target's restack (the whole point of reprocess is the new
    stack; a flaky re-QC must not cost the user that)."""
    try:
        proj = lib.open_target(safe)
        try:
            run_qc_and_solve(
                proj,
                astap_path=settings.astap_path,
                astap_fov_deg=settings.astap_fov_deg,
                astap_timeout_s=settings.astap_timeout_s,
                max_workers=settings.cpu_workers,
                run_qc=True,
                run_solve=True,
                only_new_qc=False,  # re-derive QC for *every* frame with the new engine
                use_solve_hints=settings.astap_use_solve_hints,
                auto_reject_streaks=not settings.keep_streaked_frames,
                bootstrap_solve=settings.astap_bootstrap_solve,
                progress=_progress(jm, job),
                should_stop=job.cancel_requested,
            )
            if settings.auto_grade_frames:
                _auto_grade_target(proj, settings)
        finally:
            proj.close()
        lib.refresh_target_stats(safe)
    except Exception as exc:  # noqa: BLE001 — refresh is advisory, never fatal
        log.warning("reprocess-all deep-rescan failed for %s: %s", safe, exc)


class DisplayedPicture(NamedTuple):
    """What a target is showing, read *before* a restack changes the answer.

    ``run_id`` is the run :func:`webapp.finishedpicture.displayed_picture_run`
    picks; ``finished`` is :func:`webapp.finishedpicture.run_is_a_finished_picture`
    of it; ``auto_baked`` says the app itself baked its look
    (``editor_auto_baked_look``) — so *finished and not auto_baked* is a picture
    the owner finished by hand (his own recipe rendered in place, or an export).
    ``cover_pinned`` is whether the registry has a cover at all, and
    ``app_pin_reason`` who pinned it: ``None`` for the owner's own pin (or no
    pin), else one of :mod:`seestack.coverpin`'s reasons.
    """

    run_id: int
    finished: bool
    auto_baked: bool
    cover_pinned: bool
    app_pin_reason: str | None


def _displayed_picture_state(lib: Library, safe: str) -> DisplayedPicture | None:
    """The picture ``safe`` is showing now, or ``None`` when it shows nothing
    (no run has a preview) or cannot be read.

    ``reprocess_all`` records each restack as a *new* run, and the picture every
    wall surface shows is the newest one — the library stamps
    ``last_stack_preview`` from it, and
    :func:`webapp.routers.targets.current_picture_path` falls back to it. So a
    batch run with the auto-edit switch **off** replaces a whole library of
    finished pictures with flat linear masters: the Library wall, the life list,
    the wishlist thumbnails and the all-sky map all go flat at once, with nothing
    on any of them saying why. The edits themselves are not lost (each stays on
    its own run and is reachable in History) — which is exactly why the dialog's
    "your existing edits are untouched" promise reads as true while the pictures
    change anyway. Seen on the owner's install: 44 pictures at once (observer
    issue #903).

    So the batch reads this per target, *before* the restack, and decides two
    things from it afterwards (:func:`_settle_cover_after_restack`): whether the
    fresh run gets the same finish the shown one had — only where the app baked
    it (``auto_baked``), because re-deriving Auto is "re-do what this picture
    already had" and a hand-saved recipe is somebody else's work Auto's look is
    no evidence of — and whether the picture on the wall is one a batch is
    allowed to replace at all.

    Note the stamp, not "has a recipe": ``auto_baked`` deliberately asks a
    *narrower* question than ``finished``, which counts any baked recipe because
    it is answering "should the wall say this isn't finished?". Here the answer
    decides whether to *write* something. It is also why the fresh run is
    auto-edited rather than handed the old recipe verbatim: a reprocess exists
    for the new engine's pixels, and a saved ``geometry.crop`` is expressed
    against the canvas it was cropped on.

    Fail-soft on purpose: anything unreadable answers ``None``, and every caller
    treats that as "do what this batch always did".
    """
    from seestack.coverpin import app_pin_reason
    from seestack.io.project import Project
    from webapp.routers.editor import AUTO_EDIT_BAKED_LOOK_PREFIX

    try:
        entry = lib.find_target(safe)
        if entry is None:
            return None
        proj = Project.open(lib.target_dir(entry))
        try:
            shown = _displayed_picture_run(list(proj.iter_stack_runs()),
                                           entry.cover_stack_run_id)
            if shown is None or shown.id is None:
                return None
            return DisplayedPicture(
                run_id=int(shown.id),
                finished=_run_is_a_finished_picture(proj, shown),
                auto_baked=bool(proj.get_meta(
                    f"{AUTO_EDIT_BAKED_LOOK_PREFIX}{shown.id}")),
                cover_pinned=entry.cover_stack_run_id is not None,
                app_pin_reason=app_pin_reason(proj, entry.cover_stack_run_id),
            )
        finally:
            proj.close()
    except Exception:  # noqa: BLE001 — an unreadable target keeps today's behaviour
        return None


def _picture_is_auto_finished(lib: Library, safe: str) -> bool:
    """Is this target's **displayed** picture a finished auto-edit that a restack
    is about to supersede — so the fresh run should get the same finish?

    The ``auto_baked`` bit of :func:`_displayed_picture_state`. It used to
    answer ``False`` whenever a cover was pinned, on the reasoning that a pinned
    cover outranks the newest run so nothing regresses. That reasoning left the
    fresh, deeper run flat and undisplayed behind a pin the *app* had placed
    (a Combine's), which is the other half of #903's shape; now the pin is
    settled separately, so a pinned auto-finished picture carries its finish
    onto the run that may replace it.
    """
    state = _displayed_picture_state(lib, safe)
    return bool(state is not None and state.auto_baked)


#: :func:`_settle_cover_after_restack`'s answers.
COVER_KEPT = "kept"          # a hand-finished picture stays on the wall, pinned
COVER_ADVANCED = "advanced"  # an app pin was lifted so the fresh run shows


def _settle_cover_after_restack(lib: Library, safe: str,
                                shown: DisplayedPicture | None,
                                new_run_id: int | None, *,
                                new_run_finished: bool) -> str | None:
    """Decide what the wall shows now that ``new_run_id`` is the newest run.

    The rule the batch promises: **it never makes a finished picture look worse
    without the owner choosing it.** Read with ``shown`` taken *before* the
    restack, three cases, in order:

    1. **The owner pinned the cover** (``cover_pinned`` and no app reason) —
       nothing. He chose the picture; the fresh run is in History.
    2. **The picture on the wall was finished by hand** (``finished`` and not
       ``auto_baked``: his own recipe rendered in place, or an export) — it
       stays on the wall: pinned as the cover if it was not already, and
       recorded as an app pin with reason ``kept_finished``
       (:mod:`seestack.coverpin`), so the *next* batch knows it may lift it
       and the new-light note knows to measure the deeper run in History
       rather than nag about the one deliberately kept. Answer ``"kept"``.
       Before this existed, a batch with the switch off replaced exactly such
       pictures with flat linear masters — the #903 shape — and the guard that
       stopped it only covered pictures the app had baked.
    3. **The app pinned the cover** (a Combine keeping the deep picture over a
       carried one-night stack, or a previous batch's "kept") and the picture
       is not hand-finished — the pin has done its job and is lifted, so the
       deeper run just made is the picture (``"advanced"``). One guard: an
       *auto-finished* picture is only replaced by a run that is finished too
       (``new_run_finished``); if the fresh run's auto-edit failed, the pin
       stays and the wall keeps the finished picture. Before this, a
       merge-pinned cover meant the deeper run was made and **never shown**.

    Anything else (no pin, an unfinished or auto-baked picture) is the batch's
    ordinary behaviour: the newest run is the picture. ``None`` on every path
    that changes nothing, including an unreadable target.
    """
    from seestack.coverpin import (
        PIN_REASON_KEPT_FINISHED,
        clear_app_pin,
        mark_app_pin,
    )
    from seestack.io.project import Project

    if shown is None or new_run_id is None:
        return None
    try:
        entry = lib.find_target(safe)
        if entry is None:
            return None
        pinned = entry.cover_stack_run_id
        owner_pinned = pinned is not None and shown.app_pin_reason is None
        if owner_pinned:
            return None
        hand_finished = shown.finished and not shown.auto_baked
        if hand_finished:
            if pinned != shown.run_id:
                lib.set_target_cover(safe, shown.run_id)
            proj = Project.open(lib.target_dir(entry))
            try:
                mark_app_pin(proj, shown.run_id, PIN_REASON_KEPT_FINISHED)
            finally:
                proj.close()
            return COVER_KEPT
        if shown.app_pin_reason is not None and pinned == shown.run_id:
            if shown.finished and not new_run_finished:
                return None
            lib.set_target_cover(safe, None)
            proj = Project.open(lib.target_dir(entry))
            try:
                clear_app_pin(proj)
            finally:
                proj.close()
            return COVER_ADVANCED
    except Exception:  # noqa: BLE001 — the batch's bookkeeping never fails a target
        log.warning("reprocess-all: could not settle %s's cover", safe, exc_info=True)
    return None


def _settle_app_pin_after_stack(lib: Library, safe: str,
                                shown: DisplayedPicture | None,
                                new_run_id: int | None, *,
                                new_run_finished: bool) -> str | None:
    """The batch's cover rule, for a **one-target** stack — but only where the
    *app* pinned the cover.

    A Combine pins the deep target's own picture so the carried one-night stack
    cannot take its place (``PIN_REASON_MERGE``). Only "Bring my pictures up to
    date" ever lifted that pin, so the owner who did what the Dashboard's
    "N subs you've shot aren't in the picture yet" note says — open the target,
    press Stack — got the deeper run in History, the old shallower picture
    still on the wall, and the same note still naming the same subs, for ever
    (Builder 2026-11-02, dogfood ``--combine --calibration``: a 7-sub restack
    of a 4 + 3 Combine left the 4-sub picture pinned and "+3" on the board).

    So the Stack form, the Target page's Process and the walk-away auto-stack
    now settle the cover exactly as the batch does
    (:func:`_settle_cover_after_restack`) — a flat or auto-finished picture's
    app pin is lifted (the latter only when the fresh run is finished too), a
    hand-finished one stays and is re-recorded as kept — **and touch nothing
    else**: no pin (the newest run already is the picture) and the owner's own
    pin are both left exactly as before, so an ordinary stack behaves as it
    always did.
    """
    if shown is None or shown.app_pin_reason is None:
        return None
    return _settle_cover_after_restack(lib, safe, shown, new_run_id,
                                       new_run_finished=new_run_finished)


def _carry_hand_saved_recipe(lib: Library, safe: str,
                             new_run_id: int | None) -> int | None:
    """Copy the owner's own saved editor look onto a freshly restacked run, so
    his edit meets the deeper pixels instead of having to be redone on them.

    Returns the id of the run the recipe was copied **from**, or ``None`` when
    nothing was copied. The rule, in order:

    * **Never over a recipe the new run already has** — the Auto finish the
      batch may just have chained on (the switch, or ``kept_finished``) is that
      run's look, and anything else on it is somebody's.
    * The source is the **newest other run carrying a look** (a saved recipe with
      an enabled op), walking past editor exports and channel combines: their
      pixels are already tone-mapped or are not this target's stack, so a recipe
      saved on one is no recipe for a linear master.
    * Only a **hand-saved** look is copied. When that newest look is one the app
      baked and nobody has changed since (``editor_auto_baked_look`` agrees with
      it), the owner's latest look *is* Auto's, which the batch already
      re-derives for the new pixels where it should (``_picture_is_auto_finished``)
      — so an older hand recipe further back is no evidence of what he wants now.
      A baked recipe he re-opened and changed is his, and is copied.

    **The preview is deliberately not re-rendered** (owner answer, 2026-10-19).
    The copied recipe is a saved-but-unbaked edit, exactly as if he had opened the
    run and pressed Save: the wall keeps the plain autostretch, so the "Not
    stretched yet" chip and ``unexported_edit`` stay honest, and the look is
    judged where it belongs — in the editor, where a saved crop is re-checked
    against *this* run's coverage (``routers.editor.crop_health_for_run`` reads
    the recipe by run id, so the copy is judged on the new canvas, not the old).
    The recipe goes through ``recipe_from_json`` on the way, so ops a newer
    build dropped and out-of-range params are cleaned exactly as the editor
    would clean them on load.

    **A crop is re-aimed when the canvas changed shape** (a mosaic night that
    added a row or column, a drizzle-scale change): its fractions are of the
    *source* canvas, so copied as-is they frame different sky — and the crop
    check above only measures how much a crop keeps, never where it sits. See
    :func:`_recrop_for_new_canvas`. A same-shape restack copies byte-for-byte.

    Best-effort: an unreadable target or recipe copies nothing and never fails
    the batch.
    """
    from seestack.edit.recipe import recipe_from_json
    from seestack.io.project import Project
    from webapp.routers.editor import AUTO_EDIT_BAKED_LOOK_PREFIX, RECIPE_META_PREFIX
    from webapp.routers.stack import _baked_look_disagrees, _recipe_look

    if new_run_id is None:
        return None
    try:
        entry = lib.find_target(safe)
        if entry is None:
            return None
        proj = Project.open(lib.target_dir(entry))
        try:
            if proj.get_meta(f"{RECIPE_META_PREFIX}{new_run_id}"):
                return None
            runs = list(proj.iter_stack_runs())  # newest first
            new_run = next((r for r in runs if r.id == new_run_id), None)
            for run in runs:
                if run.id is None or run.id == new_run_id:
                    continue
                try:
                    opts = json.loads(run.options_json or "null")
                except (json.JSONDecodeError, TypeError, ValueError):
                    opts = None
                if isinstance(opts, dict) and any(
                        opts.get(k) for k in ("editor_recipe", "display_space",
                                              "channel_combine")):
                    continue
                raw = proj.get_meta(f"{RECIPE_META_PREFIX}{run.id}")
                look = _recipe_look(raw)
                if not look:
                    continue
                baked = proj.get_meta(f"{AUTO_EDIT_BAKED_LOOK_PREFIX}{run.id}")
                if baked and not _baked_look_disagrees(baked, look):
                    return None
                recipe = recipe_from_json(raw)
                if not any(op.enabled for op in recipe.ops):
                    continue
                if new_run is not None:
                    # A same-shape canvas is not the same sky: a single field's
                    # canvas is its *reference sub's* footprint, and a night shot
                    # from a re-pointed GoTo moves the median and so the reference.
                    recipe = _recrop_for_new_canvas(
                        recipe, run.fits_path, new_run.fits_path,
                        same_shape=((run.canvas_h, run.canvas_w)
                                    == (new_run.canvas_h, new_run.canvas_w)))
                recipe.base_run_id = new_run_id
                recipe.updated_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                proj.set_meta(f"{RECIPE_META_PREFIX}{new_run_id}", recipe.to_json())
                return int(run.id)
        finally:
            proj.close()
    except Exception:  # noqa: BLE001 — the batch's bookkeeping never fails a target
        log.warning("reprocess-all: could not carry %s's saved edit", safe, exc_info=True)
    return None


def _recrop_for_new_canvas(recipe, src_fits: str | None,  # noqa: ANN001,ANN201
                           dst_fits: str | None, *, same_shape: bool = False):
    """``recipe`` with its crop moved onto a restack whose canvas changed shape,
    so it frames the same sky the owner framed.

    Only the **first crop that really reshapes** is re-aimed, through the two
    masters' WCS (:func:`seestack.io.wcs_io.crop_reprojected_between_fits`):
    every later crop is fractions of *that* crop's output, which now covers the
    same sky, so it carries unchanged, and a resize or a rotate after it is
    canvas-independent. When the crop can't be placed — either WCS unreadable,
    the framed sky not on the new canvas, or a real rotate *before* it (its
    fractions are of a rotated grid) — every reshaping crop is **dropped**, so the
    editor's own trim frames the new canvas instead of a crop aimed at the wrong
    sky; the rest of the look still carries. Mutates and returns ``recipe``.

    ``same_shape`` — the restack kept the canvas's pixel size. That is still
    re-aimed (a single field's canvas is whichever sub is the reference, and a
    re-pointed night changes which one — Scout 2026-10-20 measured the crop
    framing sky 40–90 px off), but a crop that can't be placed there is kept as
    drawn, as it was before re-aiming existed, and one that moves by under half
    a pixel is left byte-for-byte alone.
    """
    from seestack.edit.ops.geometry import reshapes_frame
    from seestack.io.wcs_io import crop_reprojected_between_fits
    from seestack.previewcrop import make_crop

    first = None
    rotated_before = False
    for op in recipe.ops:
        if not op.enabled or not reshapes_frame(op.id, op.params):
            continue
        if op.id == "geometry.rotate":
            rotated_before = True
        elif op.id == "geometry.crop":
            first = op
            break
    if first is None:
        return recipe
    moved = None
    if not rotated_before:
        p = first.params
        crop = make_crop(p.get("x0", 0.0), p.get("y0", 0.0),
                         p.get("x1", 1.0), p.get("y1", 1.0))
        moved = crop_reprojected_between_fits(src_fits, dst_fits, crop)
    if moved is not None:
        if same_shape and _crop_moved_under_half_px(crop, moved, dst_fits):
            return recipe
        first.params = {**first.params, "x0": moved.x0, "y0": moved.y0,
                        "x1": moved.x1, "y1": moved.y1}
        return recipe
    if same_shape:
        return recipe
    log.info("the saved crop can't be placed on the new canvas; "
             "carrying the look without it")
    recipe.ops = [op for op in recipe.ops
                  if not (op.id == "geometry.crop" and op.enabled
                          and reshapes_frame(op.id, op.params))]
    return recipe


def _crop_moved_under_half_px(crop, moved, fits_path: str | None) -> bool:  # noqa: ANN001
    """True when every edge of ``moved`` is within half a pixel of ``crop`` on
    ``fits_path``'s canvas — the same sky, so the drawn fractions stand."""
    from seestack.io.wcs_io import celestial_wcs_from_fits

    _, w, h = celestial_wcs_from_fits(fits_path)
    if not w or not h:
        return False
    return (max(abs(moved.x0 - crop.x0), abs(moved.x1 - crop.x1)) * w < 0.5
            and max(abs(moved.y0 - crop.y0), abs(moved.y1 - crop.y1)) * h < 0.5)


def _reprocess_yield(settings: Settings, jm: JobManager, job: Job, waiting_kind: str, *,
                     remaining: list[str], counters: dict[str, Any],
                     stale_only: bool, deep_rescan: bool,
                     auto_edit: bool) -> dict[str, Any]:
    """Stand down mid-batch so a waiting import can have the single worker.

    Re-submits the untouched remainder of the batch as a fresh ``reprocess_all``
    job carrying the counters so far, then returns this slice's summary. The
    queue is FIFO and the import was enqueued first, so it runs next and the
    remainder after it — one job at a time throughout, which is the whole point
    of the serial worker.

    Nothing is lost by pausing here: the batch's unit of work is one target, each
    already writes a *new* run alongside the old output, and the boundary this is
    called at has none in flight.
    """
    resumed = submit_reprocess_all(
        settings, jm, stale_only=stale_only, deep_rescan=deep_rescan,
        auto_edit=auto_edit, only_targets=remaining, carried=counters)
    done = int(counters.get("done") or 0)
    total = int(counters.get("total") or 0)
    what = "import" if waiting_kind == jobqueue.IMPORT_KIND else waiting_kind
    job.detail = (
        f"Paused after {done}/{total} targets so a waiting {what} can run — "
        "the rest resumes straight afterwards."
    )
    jm.maybe_flush(job)
    log.info("reprocess-all: yielding to a queued %s job after %d/%d targets; "
             "%d remaining resume as job %s", waiting_kind, done, total,
             len(remaining), resumed.id)
    return {
        "total": total,
        "stacked": int(counters.get("stacked") or 0),
        "skipped": int(counters.get("skipped") or 0),
        "rescanned": int(counters.get("rescanned") or 0),
        "auto_edited": int(counters.get("auto_edited") or 0),
        "kept_finished": int(counters.get("kept_finished") or 0),
        "kept_displayed": int(counters.get("kept_displayed") or 0),
        "kept_displayed_targets": list(counters.get("kept_displayed_targets") or []),
        "cover_advanced": int(counters.get("cover_advanced") or 0),
        "carried_edits": int(counters.get("carried_edits") or 0),
        "failed": list(counters.get("failed") or []),
        "cancelled": False,
        # Additive: this slice stopped early *on purpose* and the work continues
        # in another job. A reader that does not know the key sees an honest
        # partial summary, which is what it is.
        "yielded": True,
        "yielded_to": waiting_kind,
        "resumed_job_id": resumed.id,
        "remaining": len(remaining),
    }


def submit_reprocess_all(settings: Settings, jm: JobManager, *,
                         stale_only: bool = False,
                         deep_rescan: bool = False,
                         auto_edit: bool = False,
                         new_light_only: bool = False,
                         only_targets: list[str] | None = None,
                         carried: dict[str, Any] | None = None) -> Job:
    """Restack *every* target with the current engine — the owner's one-click
    "reprocess everything after an upgrade" maintenance action.

    Each target is restacked reusing the settings that produced its current image
    (its last genuine stack run's ``options_json``; falling back to its saved
    stack defaults / global auto-defaults when it has none). The per-target stacks
    run **serially** inside this single job — the stack hot path is memory-bounded
    on purpose (OOM history), so exactly one runs at a time — and each is recorded
    as a *new* ``stack_runs`` row **alongside** the existing output: nothing is
    ever deleted or overwritten, so a worse restack can't lose a good result.

    Cancellable between targets (and within each target's stack). A target that
    fails to stack is isolated: its error is recorded and the batch carries on.

    Each target's stack runs with ``unattended=True`` — the posture, not ``auto``
    (see :func:`_stack_target`). A batch that walks the whole library is the most
    unattended job the app has; on the owner's it runs for days, and until v0.473.0
    it told the engine somebody was watching, so every over-budget mosaic refused
    with ``MemoryError`` into ``failed`` rather than stepping its drizzle scale
    down and making a picture.

    ``stale_only`` skips targets whose most recent *genuine* stack was already
    produced by the current app version — so after an upgrade the user reprocesses
    only the images that would actually change, not the whole library. A target
    with no genuine stack (or one that predates version tracking) is treated as
    stale and reprocessed.

    ``new_light_only`` scopes the batch the other way: to the targets holding
    accepted-and-solved subs **their own picture does not contain** — the
    "Bring my pictures up to date" button. It is the scope the owner's cadence
    actually wants and the one the endpoint had no way to express: ``stale_only``
    asks "did the *engine* change?", and nothing asked "did the *light* change?",
    so catching up after a night of capture meant N trips through the Stack form
    or restacking the whole library to reach a handful of targets. It is strictly
    *smaller* than either existing scope: only pictures that would actually grow
    are queued, which is also the honest answer to the single-worker queue — a
    catch-up holds the one stack thread for as long as it has real work and no
    longer.

    The set is :func:`webapp.routers.newsubs.new_light_since_picture`'s, i.e. the
    one the Dashboard's "you've shot more of these" note names, so the note and
    the batch cannot be about different targets. It is resolved **once, when the
    batch opens**, exactly as ``lib.list_targets()`` is: a resumed slice carries
    the answer forward in ``only_targets`` rather than re-deriving it against a
    library this very batch has been adding runs to. Most-waiting-first, because
    a batch that can be cancelled or yield to an import should buy the most light
    first.

    ``deep_rescan`` additionally re-runs QC / plate-solve / auto-grade over each
    target's existing frames *before* its restack (see :func:`_refresh_target`), so
    the reprocess also benefits from QC/solve/grading improvements, not just the
    stacker. Off by default (the plain restack is the common case and a full rescan
    is much slower); the refresh is best-effort per target and honours manual frame
    decisions. It runs only for targets that are going to be restacked, so a
    ``stale_only`` skip skips the rescan too.

    Each reprocessed run is written to a **fresh, version-tagged basename** (see
    :func:`_reprocess_output_basename`) rather than the target's existing
    ``master`` — otherwise the reused ``options_json`` (which carries the old run's
    ``output_name="master"``) would make the stacker *archive* the current
    ``master.fits`` to an orphaned timestamped file and write the new pixels in its
    place, so the old run's DB row would silently start serving the *new* image.
    A distinct basename keeps the old output on disk and reachable, making the
    "nothing is deleted or overwritten — compare them in History" promise true.

    ``auto_edit`` chains the one-click Auto recipe onto every restacked run (see
    :func:`_auto_edit_process_run`), so a reprocess after an upgrade yields finished
    *pictures* across the whole library — not flat linear masters the user must
    hand-edit one by one. Off by default: it seeds an editor recipe on many runs at
    once, so it's an explicit opt-in. It only touches each *new* run's own recipe and
    preview thumbnail (never an existing run's saved edit), is best-effort per run (a
    failure never fails the batch), and is fully reversible in the editor (Reset/undo).

    **With it off, a target whose picture is already a finished auto-edit still
    gets one.** Off used to mean "every restacked run is a flat linear master" —
    and since the newest run *is* the picture the Library wall, the life list, the
    wishlist and the all-sky map show, a batch nobody asked to auto-edit silently
    flattened every finished picture in the library. Nothing was lost, and that is
    what made it so hard to see: the edits sat safely on their own runs while the
    pictures changed. So the off case now carries each target's existing finish
    forward — only where the app itself baked it (:func:`_picture_is_auto_finished`),
    never over somebody's own saved recipe — and reports how many in
    ``kept_finished``. The switch still means what it said: finish *every* result,
    including targets that have never been edited at all.

    **And a picture the owner finished by hand stays on the wall, whatever the
    switch says** (:func:`_settle_cover_after_restack`, the 2026-09-30 audit's
    C-F4). The carry-forward above cannot reach a hand-finished picture — Auto's
    look is no evidence of what he wanted — so until now such a picture was
    replaced by the flat (or Auto'd) fresh run, exactly the #903 shape with a
    different author. Now it is pinned as the cover before the fresh run can
    take its place, recorded as an app pin (:mod:`seestack.coverpin`) so a later
    batch may lift it, and reported in ``kept_displayed`` with the names in
    ``kept_displayed_targets``; the deeper run sits in History, and the Target
    page's cover nudge offers it. The mirror case is a cover the **app** pinned
    — a Combine keeping the deep picture over a carried one-night stack — which
    used to mean the deeper run this batch made was **never displayed**; that pin
    now advances (``cover_advanced``), unless the picture it protected was
    finished and the fresh run's finish failed. A cover the owner pinned himself
    is never touched.

    **It hands the worker back to a waiting import, between targets.** The job
    manager is one queue and one thread on purpose (two stacks at once on a
    RAM-capped NAS is an OOM kill), so a batch that runs for days holds the
    worker for days — and the job behind it is usually the *import*, which
    nobody starts by hand and whose delay means new subs are simply not in the
    library. Measured on the owner's box: 2,259 subs across two nights sat on
    disk for eleven days behind exactly this job. Re-ordering the queue could
    not have helped (the blocker was *running*, not queued) and a second worker
    is the change the memory bound exists to prevent — so at each target
    boundary this batch asks whether an import is waiting
    (:func:`webapp.jobqueue.queued_kind_to_yield_to`) and, if one is, stops and
    re-submits its own remainder. The import then runs, and the remainder runs
    after it. Nothing runs concurrently at any point.

    ``only_targets`` and ``carried`` are how a resumed slice picks up: the safe
    names still to do, and the counters of the slices already done so the
    summary is about the whole batch rather than the last piece of it. They are
    internal — the router never passes them — and a batch never yields before it
    has finished at least one target, so every slice makes progress and the
    number of slices is bounded by the target count.
    """
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            targets = list(lib.list_targets())
            if only_targets is not None:
                # A resumed slice: the same snapshot, minus what is already done,
                # in its original order. A safe name that has since disappeared
                # is simply dropped rather than failing the slice. Note this
                # branch is also what keeps ``new_light_only`` a *snapshot* — the
                # scope was resolved into this list when the batch opened and is
                # never re-derived mid-batch (see the docstring).
                by_safe = {e.safe_name: e for e in targets}
                targets = [by_safe[s] for s in only_targets if s in by_safe]
            elif new_light_only:
                from webapp.routers.newsubs import scan_new_subs_waiting

                # Most-waiting-first, which is the scan's own order.
                by_safe = {e.safe_name: e for e in targets}
                targets = [by_safe[it.safe] for it in scan_new_subs_waiting(lib)
                           if it.safe in by_safe]
            prior = dict(carried or {})
            done_before = int(prior.get("done") or 0)
            # The *batch's* total, not this slice's, so progress and the summary
            # keep describing the thing the user asked for.
            total = int(prior.get("total") or 0) or len(targets)
            job.set_progress("reprocess", done_before, total,
                             f"{done_before}/{total} targets")
            jm.maybe_flush(job)
            stacked = int(prior.get("stacked") or 0)
            skipped = int(prior.get("skipped") or 0)
            rescanned = int(prior.get("rescanned") or 0)
            auto_edited = int(prior.get("auto_edited") or 0)
            kept_finished = int(prior.get("kept_finished") or 0)
            kept_displayed = int(prior.get("kept_displayed") or 0)
            kept_displayed_targets: list[str] = list(
                prior.get("kept_displayed_targets") or [])
            cover_advanced = int(prior.get("cover_advanced") or 0)
            carried_edits = int(prior.get("carried_edits") or 0)
            failed: list[dict[str, str]] = list(prior.get("failed") or [])
            cancelled = False
            for i, entry in enumerate(targets):
                if job.cancel_requested():
                    cancelled = True
                    break
                # Hand the worker to a waiting import, at the one boundary where
                # nothing is half-done. Never before the first target of a slice:
                # a slice that yields having stacked nothing would make no
                # progress, and a watcher re-enqueuing an import could then bounce
                # the batch forever. See the docstring.
                waiting = (jobqueue.queued_kind_to_yield_to(
                    j.to_dict() for j in jm.active()) if i > 0 else None)
                if waiting is not None:
                    return _reprocess_yield(
                        settings, jm, job, waiting,
                        remaining=[e.safe_name for e in targets[i:]],
                        counters={
                            "total": total, "done": done_before + i,
                            "stacked": stacked, "skipped": skipped,
                            "rescanned": rescanned, "auto_edited": auto_edited,
                            "kept_finished": kept_finished,
                            "kept_displayed": kept_displayed,
                            "kept_displayed_targets": kept_displayed_targets,
                            "cover_advanced": cover_advanced,
                            "carried_edits": carried_edits,
                            "failed": failed,
                        },
                        stale_only=stale_only, deep_rescan=deep_rescan,
                        auto_edit=auto_edit)
                safe = entry.safe_name
                name = entry.name or safe
                if stale_only and _last_stack_version_for_target(lib, safe) == APP_VERSION:
                    # Up to date on the current build — nothing would change, skip it.
                    skipped += 1
                    job.set_progress("reprocess", done_before + i + 1, total,
                                     f"{done_before + i + 1}/{total} targets")
                    jm.maybe_flush(job)
                    continue
                # Persistent label; the inner run_stack progress updates
                # phase/done/total per frame but leaves detail untouched.
                job.detail = f"Target {done_before + i + 1}/{total}: {name}"
                jm.maybe_flush(job)
                if deep_rescan and not job.cancel_requested():
                    # Re-derive QC/solve/grade with the current engine first, so the
                    # restack below stacks the freshly-graded frame set.
                    _refresh_target(settings, jm, job, lib, safe)
                    rescanned += 1
                    if job.cancel_requested():
                        cancelled = True
                        break
                reuse = _last_stack_options_for_target(lib, safe)
                # Read *before* the restack, because afterwards the fresh run is
                # the newest one and the question can no longer be answered: what
                # is the picture this target shows, who finished it, and who
                # pinned it? Two decisions hang off it once the run exists — see
                # ``_displayed_picture_state`` and ``_settle_cover_after_restack``.
                shown = _displayed_picture_state(lib, safe)
                # Where the shown picture is a finished auto-edit, the fresh run
                # gets the same finish. Skipped entirely when the switch is on,
                # since then every run is finished anyway.
                keep_finish = (not auto_edit and shown is not None
                               and shown.auto_baked)
                # Write to a fresh, version-tagged basename so the reprocessed run
                # lands *alongside* the target's existing output instead of
                # archiving/orphaning its ``master`` (the reused options carry the
                # old run's output_name). This is what makes the batch genuinely
                # non-destructive.
                proj = lib.open_target(safe)
                try:
                    existing = {r.output_basename for r in proj.iter_stack_runs()
                                if r.output_basename}
                finally:
                    proj.close()
                fresh_name = _reprocess_output_basename(existing, APP_VERSION)
                try:
                    res = _stack_target(
                        settings, jm, job, lib, safe,
                        options=reuse, output_name=fresh_name,
                        auto_bind_calibration=settings.auto_bind_calibration,
                        # Nobody is watching a batch that walks the whole library
                        # one target at a time — on the owner's it runs for days.
                        # ``auto`` stays off (the reused options are the owner's
                        # own and must not be re-defaulted); the posture alone is
                        # what lets an over-budget mosaic step its drizzle scale
                        # down and still make a picture instead of raising
                        # MemoryError into ``failed`` days before anyone reads it.
                        unattended=True)
                except Exception as exc:  # noqa: BLE001 — isolate one bad target
                    log.exception("reprocess-all: target %s failed", safe)
                    # ``name`` and ``error_kind`` are additive beside the two keys
                    # an older frontend reads. The kind is the same stable key a
                    # single failed job is stamped with, classified here where the
                    # exception *type* is still in hand — a batch that walks the
                    # whole library over days ends on one red line, and until now
                    # that line held nothing but safe names.
                    # ``failed_utc`` stamps the row itself: a yielded slice
                    # carries earlier slices' rows forward, so the job's own
                    # finish time is not when *they* failed
                    # (``stackfailure.latest_stack_failures`` reads it).
                    from datetime import UTC, datetime
                    failed.append({"target": safe, "name": name,
                                   "error": f"{type(exc).__name__}: {exc}",
                                   "error_kind": classify_job_error(exc) or "",
                                   "failed_utc": datetime.now(UTC).strftime(
                                       "%Y-%m-%dT%H:%M:%SZ")})
                else:
                    if res.get("cancelled"):
                        cancelled = True
                        break
                    stacked += 1
                    run_id = res.get("run_id")
                    new_run_finished = False
                    if ((auto_edit or keep_finish) and run_id is not None
                            and not job.cancel_requested()):
                        # Chain the one-click Auto recipe onto the fresh master so the
                        # reprocess yields a finished *picture*, not a flat linear
                        # stack — same helper the single-target Process action uses.
                        # Best-effort: a failure here never fails the batch.
                        if _auto_edit_process_run(
                                lib, safe, run_id,
                                auto_crop=settings.auto_crop_border,
                                **_auto_look_kwargs(settings)) is not None:
                            auto_edited += 1
                            new_run_finished = True
                            # Counted apart so the job summary can say *why* a
                            # batch nobody asked to auto-edit auto-edited some
                            # runs: it was keeping a finished picture finished.
                            if keep_finish:
                                kept_finished += 1
                    # His own saved look goes onto the deeper run too, unbaked —
                    # after the Auto chain above, so a run that just got Auto's
                    # finish keeps it (the helper never writes over a recipe).
                    if (run_id is not None and not job.cancel_requested()
                            and _carry_hand_saved_recipe(lib, safe, run_id) is not None):
                        carried_edits += 1
                    # Now that the fresh run is the newest: is the picture on
                    # the wall one this batch may replace? A hand-finished one
                    # stays (pinned); a pin the app placed for a reason that is
                    # now gone is lifted so the deeper run shows.
                    settled = _settle_cover_after_restack(
                        lib, safe, shown, run_id, new_run_finished=new_run_finished)
                    if settled == COVER_KEPT:
                        kept_displayed += 1
                        kept_displayed_targets.append(name)
                    elif settled == COVER_ADVANCED:
                        cover_advanced += 1
                job.set_progress("reprocess", done_before + i + 1, total,
                                 f"{done_before + i + 1}/{total} targets")
                jm.maybe_flush(job)
            return {
                "total": total,
                "stacked": stacked,
                "skipped": skipped,
                "rescanned": rescanned,
                "auto_edited": auto_edited,
                # The subset of ``auto_edited`` that happened to keep an
                # already-finished picture finished rather than because the
                # switch asked for it. Always present so a reader never has to
                # tell "none needed it" apart from "an older build".
                "kept_finished": kept_finished,
                # Pictures the owner finished by hand that stayed on the wall
                # (pinned) while their deeper restack went into History, with
                # their names so the summary can say which — and how many app
                # pins (a Combine's) were lifted so the fresh run is shown.
                # Always present, for the same reason as ``kept_finished``.
                "kept_displayed": kept_displayed,
                "kept_displayed_targets": kept_displayed_targets,
                "cover_advanced": cover_advanced,
                # Restacked runs that now open in the editor with the owner's
                # own saved edit (copied, not rendered — the wall still shows the
                # plain stretch). Always present, as above.
                "carried_edits": carried_edits,
                "failed": failed,
                "cancelled": cancelled,
                # Always present so a reader never has to tell "did not yield"
                # apart from "an older build that could not".
                "yielded": False,
            }
        finally:
            lib.close()

    return jm.submit("reprocess_all", body)


def _load_full_rgb_wcs(fits_path: str) -> tuple[Any, Any]:
    """Read a stack FITS to float32 (H,W,3) + an optional celestial WCS."""
    import numpy as np
    from astropy.io import fits as _fits

    with _fits.open(fits_path) as hdul:
        data = np.asarray(hdul[0].data, dtype=np.float32)
        header = hdul[0].header
    if data.ndim == 3:
        rgb = np.transpose(data, (1, 2, 0))
        if rgb.shape[2] == 1:
            rgb = np.repeat(rgb, 3, axis=2)
        elif rgb.shape[2] > 3:
            rgb = rgb[..., :3]
    else:
        rgb = np.stack([data, data, data], axis=-1)
    wcs = None
    try:
        from astropy.wcs import WCS
        w = WCS(header).celestial
        if w.has_celestial:
            wcs = w
    except Exception:  # noqa: BLE001
        wcs = None
    return rgb, wcs


def _deconv_psf_meta(recipe) -> dict[str, Any]:  # noqa: ANN001
    """If an editor recipe includes enabled ``detail.deconvolve`` op(s), return a
    ``DECONPSF`` provenance card recording the Gaussian PSF σ (px) actually used,
    so a sharpened export self-documents whether and how hard it was deconvolved.

    Records a single float when one deconvolution ran, or a comma-joined string
    when several ran (in application order). Empty dict when none did.
    """
    sigmas = [round(float(op.params.get("psf_sigma", 1.5)), 3)
              for op in recipe.ops
              if op.enabled and op.id == "detail.deconvolve"]
    if not sigmas:
        return {}
    value: Any = sigmas[0] if len(sigmas) == 1 else ", ".join(str(s) for s in sigmas)
    return {"DECONPSF": (value, "Richardson-Lucy PSF sigma (px)")}


def _recipe_history(recipe) -> list[str]:  # noqa: ANN001
    """Human-readable FITS HISTORY lines, one per enabled editor op (in order),
    e.g. ``AstroStack: detail.denoise(method=wavelet, strength=0.5)``. This is the
    canonical FITS provenance mechanism, so an edited export self-documents its
    full processing chain in Siril/PixInsight/APP — not just the op count."""
    lines: list[str] = []
    for op in recipe.ops:
        if not op.enabled:
            continue
        parts = []
        for k, v in op.params.items():
            if isinstance(v, float):
                v = round(v, 4)
            # skip long/structured params (e.g. curve control points) — keep the
            # line human-readable and within the 72-char FITS card limit.
            text = f"{k}={v}"
            if len(text) <= 24:
                parts.append(text)
        args = ", ".join(parts)
        lines.append(f"AstroStack: {op.id}({args})"[:72])
    return lines


def _carry_provenance(fits_path: str) -> dict[str, Any]:
    """Read provenance cards from a source stack FITS so a derived export can
    keep describing the underlying integration (target, frame count, exposure).

    Best-effort: any header that can't be read simply yields no carry-over cards.
    Only the integration-describing keys are carried; ``STACKER``/``STACKMTD`` are
    intentionally left for the caller to overwrite with the derivation method.
    """
    from astropy.io import fits as _fits

    carry: dict[str, Any] = {}
    try:
        with _fits.open(fits_path) as hdul:
            header = hdul[0].header
            for key in ("OBJECT", "NFRAMES", "EXPOSURE", "EXPTOTAL",
                        "COLORTYP", "DATE-OBS", "DATE-END",
                        # The camera the subs were taken with, and the optics it
                        # can be derived from — so a baked caption names the
                        # owner's actual gear instead of asserting a model.
                        "INSTRUME", "FOCALLEN"):
                if key in header:
                    carry[key] = (header[key], header.comments[key])
    except Exception:  # noqa: BLE001 — provenance is non-critical
        pass
    return carry


def _nameplate_camera(prov: dict) -> str | None:
    """The camera to print on a baked caption, from the stack's own header.

    This used to be the constant ``"ZWO Seestar S50"``, applied unconditionally to
    the nameplate, the keepsake and every print — a **wrong fact printed onto every
    shared picture** of an owner who has an S30, justified by a comment citing an
    `AGENTS.md` §1 that had never named a model. It now reads what the stack says
    (``INSTRUME``, stamped from the subs' own headers since v0.326.5, else the
    optics), and returns ``None`` when it says nothing — a caption with no camera
    is honest; a caption naming the wrong one is not.

    A master stacked before v0.326.5 carries neither card, so its captions simply
    drop the camera until the target is next stacked. That is the intended
    behaviour, not a gap to paper over with a default.
    """
    from seestack.io.fits_loader import camera_name_from_header

    return camera_name_from_header({k: v[0] for k, v in prov.items()})


def _nameplate_fields(fits_path: str, entry: Any, run: Any,
                      lon_deg: float | None = None) -> Any:
    """Build a :class:`NameplateFields` for a run's share export, preferring the
    stamped FITS provenance and falling back to the library/run record. Every
    field is best-effort — a missing/unparseable one is simply left ``None`` and
    the nameplate omits that part (never a blank line).

    The **date** is the exception that reads the run record *first*: it is the
    app's own answer to "when was this shot" (``capture_start_utc`` /
    ``capture_end_utc``), named as the observing night through the same helper
    every other night surface uses, so a baked caption and the Nights card cannot
    date one session differently. The header card is the fallback — it is what a
    FITS from elsewhere, or one written before the stacker stamped a capture
    time, has to offer.

    ``lon_deg`` is the observer's longitude for that bucketing; every caller
    passes :func:`webapp.site_location.resolve_site_lon`'s answer (Settings, else
    the frames' own ``SITELONG``) so all three nameplate surfaces agree with the
    Nights card. ``None`` (no location anywhere) falls back to UTC noon-to-noon,
    exactly as the rest of the app does.
    """
    from seestack.nameplate import NameplateFields
    from webapp.capture_nights import capture_night_count, capture_night_range

    prov = _carry_provenance(fits_path)  # key -> (value, comment)

    def _num(key: str, default: Any = None) -> Any:
        card = prov.get(key)
        try:
            return float(card[0]) if card is not None else default
        except (TypeError, ValueError):
            return default

    target = None
    obj = prov.get("OBJECT")
    if obj is not None and str(obj[0]).strip():
        target = str(obj[0]).strip()
    else:
        target = getattr(entry, "name", None)
    # A beginner who drops loose FITS in gets a target called "Unsorted" or
    # "MyWorks_2026-08-14", and that is what the caption prints under the picture
    # they were about to post. When the plate solve lands squarely on a catalog
    # object *and* the stored name identifies nothing, the catalog's own name is
    # the honest, useful title. `confident_object_title` keeps the user's words
    # whenever they mean something, so this can only ever replace a name that
    # said nothing. Display-time only — nothing is written back to the target,
    # the library or the FITS.
    from seestack.objectinfo import confident_object_title
    try:
        better = confident_object_title(
            target, getattr(entry, "ra_deg", None), getattr(entry, "dec_deg", None))
    except Exception:  # a catalog read is best-effort, like every other field here
        better = None
    if better:
        target = better

    n_card = prov.get("NFRAMES")
    try:
        n_frames = int(n_card[0]) if n_card is not None else getattr(run, "n_frames_used", None)
    except (TypeError, ValueError):
        n_frames = getattr(run, "n_frames_used", None)

    date_iso, date_end_iso = capture_night_range(
        getattr(run, "capture_start_utc", None),
        getattr(run, "capture_end_utc", None),
        lon_deg,
    )
    # How many nights the span covers, bucketed for the same longitude, so the
    # baked caption and the app's own night surfaces cannot disagree. Absent for
    # every run predating schema 19, which simply captions the span alone.
    nights = capture_night_count(getattr(run, "capture_hours_json", None), lon_deg)
    if date_iso is None:
        for key in ("DATE-OBS", "DATE-END"):
            card = prov.get(key)
            value = str(card[0]).strip() if card is not None else ""
            if value:
                if date_iso is None:
                    date_iso = value
                else:
                    date_end_iso = value

    return NameplateFields(
        target=target,
        integration_s=_num("EXPTOTAL", getattr(run, "total_exposure_s", None)),
        n_frames=n_frames,
        sub_exposure_s=_num("EXPOSURE"),
        date_iso=date_iso,
        date_end_iso=date_end_iso,
        nights=nights,
        camera=_nameplate_camera(prov),
    )


def _preview_curve_fits(rgb, recipe, coverage, frame_coverage,  # noqa: ANN001
                        display_space: bool) -> dict | None:
    """The auto-contrast curve(s) the live preview applied, for the export to reuse.

    ``tone.curves`` with ``auto`` on (every one-click Auto recipe ends with one)
    derives its points at apply time from the image entering it, and the
    data-driven lift is **gated**: :func:`seestack.edit.curve.suggest_tone_curve`
    lifts the midtone only when it sits ``_MIN_GAP`` above the sky's histogram
    mode, and otherwise falls back to a shoulder-only curve. That mode is a
    128-bin argmax and wobbles by ~0.01 between two samplings of the *same*
    picture — and on a mosaic the gap sits right at the gate (measured 0.020–0.032
    on a 2×2 canvas), so the preview's proxy and the export's full canvas took
    different branches: the export's median came out 0.02 darker (or lighter)
    than the picture the user approved, while every other op agreed to ≤0.002.

    The curve's points are display-space *values*, not pixel measures, so the
    preview's are exactly as valid at full size. So the export measures them where
    the preview does — on the same strided proxy view of this array, with the
    preview's context — and freezes them through the ``EditContext.fit`` channel
    the loupe already uses. Only those points are carried: every other op still
    measures itself at full resolution, exactly as before.

    ``None`` (measure at full size, today's behaviour) when the recipe has no
    auto curve or the proxy render fails for any reason."""
    try:
        import numpy as np

        from seestack.edit.ops.tone import _points_are_identity
        from seestack.edit.pipeline import apply_recipe
        from seestack.edit.proxy import proxy_step
        from seestack.edit.recipe import Recipe
        from seestack.edit.registry import EditContext

        enabled = [o for o in recipe.ops if o.enabled]
        auto_idx = [i for i, o in enumerate(enabled)
                    if o.id == "tone.curves" and o.params.get("auto")
                    and _points_are_identity(
                        o.params.get("points") or [[0.0, 0.0], [1.0, 1.0]])]
        if not auto_idx:
            return None
        step = proxy_step(*rgb.shape[:2])

        def _view(a):  # noqa: ANN001, ANN202
            if a is None:
                return None
            return np.ascontiguousarray(a[::step, ::step] if step > 1 else a,
                                        dtype=np.float32)

        pctx = EditContext(proxy_scale=float(step), is_proxy=True, wcs=None,
                           coverage=_view(coverage),
                           frame_coverage=_view(frame_coverage),
                           already_display=display_space)
        prefix = Recipe(ops=enabled[:auto_idx[-1] + 1])
        apply_recipe(_view(rgb), prefix, pctx, for_preview=True,
                     auto_stretch=False)
        wanted = {f"{enabled[i].uid}:points" for i in auto_idx}
        fits = {k: v for k, v in pctx.fitted.items() if k in wanted}
        return fits or None
    except Exception:  # noqa: BLE001 — a failed measurement must not cost the export
        log.warning("export: could not measure the preview's auto-contrast curve; "
                    "measuring it at full size", exc_info=True)
        return None


def _render_recipe_fullres(fits_path: str, recipe_dict: dict, progress,
                           errors: list[str] | None = None) -> tuple[Any, Any]:
    """Apply an editor recipe to a full-res FITS. Returns ``(out_rgb, recipe)``
    where ``out_rgb`` is the display-stretched 0..1 result. A default STF
    autostretch is applied if the recipe has no stretch op (so the result is never
    raw-linear/black), matching the live preview's fallback.

    An op that raises on the full-res data is dropped (best-effort, like the live
    preview) but its failure message is appended to ``errors`` (when provided) —
    same format as ``apply_recipe`` — so the caller can surface it instead of the
    export silently changing the look with no notice to the user.

    When ``fits_path`` is itself a tone-mapped display-space export (re-editing an
    edited run), the default fallback stretch is suppressed so an empty/no-stretch
    recipe doesn't double-stretch the already-stretched image — matching the live
    preview's ``ctx.already_display`` behaviour."""
    import numpy as np

    from seestack.edit.recipe import recipe_from_dict
    from seestack.edit.registry import EditContext, as_rgb, get_op

    from seestack.edit.proxy import load_coverage, load_frame_coverage
    from seestack.stack.output import fits_is_display_space

    display_space = fits_is_display_space(fits_path)
    rgb, wcs = _load_full_rgb_wcs(fits_path)
    recipe = recipe_from_dict(recipe_dict)
    n = max(len([o for o in recipe.ops if o.enabled]), 1)
    # Load the run's per-pixel coverage map (if any) so the "Coverage leveling" op
    # can equalise the sky across mosaic panels; None for a single-field image.
    coverage = load_coverage(fits_path)
    # …and the honest per-pixel frame count beside it, so the leveling op bins
    # this mosaic's panels by subs rather than by a sum of weights. None on a run
    # recorded before that sibling existed — same behaviour as before.
    frame_coverage = load_frame_coverage(fits_path)
    ctx = EditContext(wcs=wcs, is_proxy=False, proxy_scale=1.0, coverage=coverage,
                      frame_coverage=frame_coverage,
                      frozen_fits=_preview_curve_fits(
                          rgb, recipe, coverage, frame_coverage, display_space))
    ctx.stage = "linear"
    out = as_rgb(np.asarray(rgb, dtype=np.float32))
    # Nothing below reads the loaded master again, so let it go with the first
    # op's result: held under its own name it stayed alive beside every op's
    # output for the whole render — one extra full-resolution canvas at every
    # op's peak, on the export path whose memory AGENTS.md calls deliberate.
    del rgb
    stretched = False
    done = 0
    for op in [o for o in recipe.ops if o.enabled]:
        spec = get_op(op.id)
        if spec is None:
            continue
        # Key fits to this op instance, as ``apply_recipe`` does, so the frozen
        # auto-contrast curve above reaches the op it was measured for.
        ctx.op_uid = op.uid
        try:
            out = as_rgb(spec.apply(out, op.params, ctx))
            if spec.is_stretch:
                stretched = True
                ctx.stage = "nonlinear"
        except Exception as exc:  # noqa: BLE001
            msg = f"{spec.label}: {type(exc).__name__}: {exc}"
            log.warning("editor op %s failed on export: %s", op.id, msg)
            if errors is not None:
                errors.append(msg)
        finally:
            ctx.op_uid = None
        done += 1
        progress("render", done, n)
    if not stretched and not display_space:
        # Mirror the live preview's fallback (seestack/edit/pipeline.py): the STF
        # autostretch renders uncovered (NaN) pixels as black 0, so restore NaN
        # afterwards. Without this the export bakes mosaic-gap / reproject-border
        # "no coverage" to real black in the float32 FITS — diverging from the
        # preview and making a re-edit treat the gap as covered black. Using the
        # same autostretch as the preview keeps a no-stretch export byte-parallel
        # with what the editor showed.
        from seestack.edit.registry import finite_mask
        from seestack.render.thumbnail import autostretch
        uncovered = ~finite_mask(out)
        out = as_rgb(autostretch(out)).copy()
        out[uncovered] = np.nan
    return out, recipe


def _edit_export_wcs_text(fits_path: str, recipe) -> str | None:  # noqa: ANN001
    """The celestial WCS to write onto an editor export of ``fits_path``.

    An editor export used to be written with ``wcs_text=None`` unconditionally, so
    **every** edited picture lost its sky solution — and with it North-up, the
    scale bar, the compass and object labels, all of which read the run's own FITS
    (:func:`seestack.io.wcs_io.celestial_wcs_from_fits`). Tone edits don't move a
    single pixel, so there was nothing to lose in the first place; crop and resize
    move pixels in a way the solution can follow exactly.

    Returns ``None`` — no WCS, rather than a wrong one — when the source has no
    solution, or when the recipe rotates (see
    :func:`~seestack.edit.ops.geometry.geometry_pixel_steps`). Best-effort: any
    failure here yields ``None`` and the export is written exactly as it was
    before, so this can never cost a user their edit.
    """
    from seestack.edit.ops.geometry import geometry_pixel_steps
    from seestack.io.wcs_io import celestial_wcs_from_fits, wcs_text_after_pixel_steps, wcs_to_text

    try:
        wcs, width, height = celestial_wcs_from_fits(fits_path)
        if wcs is None or width <= 0 or height <= 0:
            return None
        steps = geometry_pixel_steps(recipe, (height, width))
        if steps is None:
            return None
        return wcs_text_after_pixel_steps(wcs_to_text(wcs), steps)
    except Exception:  # noqa: BLE001 — provenance, never worth failing an export over
        log.warning("editor export WCS carry-over failed", exc_info=True)
        return None


def render_run_recipe_fullres_png(
    fits_path: str, recipe_dict: dict, *,
    max_long_edge: int = 8000, north_up: bool = False,
) -> bytes:
    """PNG bytes of a run's full-res FITS rendered through a *saved editor recipe* —
    the finished, edited picture at native resolution, matching the preview the user
    clicked.

    A "Process target" auto-edit leaves the run's FITS **linear** and stores the
    tone-mapped look as the run's editor recipe, so the plain STF render
    (:func:`~seestack.render.thumbnail.render_preview_png_full_res`) serves the
    *un-edited* master — the wrong picture — for such a run. This renders the recipe
    instead and encodes it exactly like ``render_preview_png_full_res`` (same
    ``north_up`` rotation + ``max_long_edge`` decimation), so the full-res download
    is the picture on screen, just bigger.
    """
    import io

    import numpy as np
    from PIL import Image

    from seestack.edit.ops.geometry import recipe_rotation_deg
    from seestack.render.orient import rotate_image_north_up
    from seestack.render.thumbnail import preview_north_up_remainder_deg
    from seestack.stack.output import pack_unit

    def _noop_progress(*_a: Any, **_k: Any) -> None:  # this path has no job to report to
        return None

    out, recipe = _render_recipe_fullres(fits_path, recipe_dict, _noop_progress)
    disp = np.clip(np.nan_to_num(np.asarray(out, dtype=np.float32)), 0.0, 1.0)
    if north_up:
        # The master's WCS says how far *its* grid is from North-up; a recipe that
        # rotates has already turned the picture part (or all) of that way, so only
        # the remainder is applied. Turning by the master's whole angle on top used
        # to rotate an editor-straightened picture a second time — North off by the
        # recipe's own angle and the canvas grown with black corners.
        angle = preview_north_up_remainder_deg(
            fits_path, already_deg=recipe_rotation_deg(recipe))
        if angle:
            disp = np.clip(rotate_image_north_up(disp, angle), 0.0, 1.0)
    u8 = pack_unit(disp)
    img = Image.fromarray(u8, mode="RGB")
    h, w = u8.shape[:2]
    long_edge = max(h, w)
    if long_edge > max_long_edge:
        scale = max_long_edge / long_edge
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                         Image.BOX)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _stored_bytes_carry_north_up(baked_deg: float, recipe_dict: dict | None) -> bool:
    """Whether a run's stored preview carries a **North-up** turn beyond what
    re-rendering ``recipe_dict`` reproduces by itself.

    ``baked_deg`` is :func:`~webapp.preview_orient.baked_north_up_deg`: how far
    the stored bytes sit from the canvas grid. With no recipe to replay any
    non-zero angle is a North-up save. With one, the recipe's own enabled
    Rotate ops (:func:`~seestack.edit.ops.geometry.recipe_rotation_deg`) account
    for that much of it — a keep-processed save without North up records exactly
    that — and only an angle beyond it means North up was asked for. Compared
    modulo 360° within the Rotate op's own 1e-3° no-op threshold.
    """
    baked = float(baked_deg or 0.0)
    if not baked:
        return False
    if recipe_dict is None:
        return True
    try:
        from seestack.edit.ops.geometry import recipe_rotation_deg
        from seestack.edit.recipe import recipe_from_dict

        own = recipe_rotation_deg(recipe_from_dict(recipe_dict))
    except Exception:  # noqa: BLE001 — an unreadable recipe: today's reading
        return True
    # Turns compose modulo a whole turn, so 150° and -210° are the same bytes.
    return abs((baked - own + 180.0) % 360.0 - 180.0) >= 1e-3


def render_run_full_res_png(
    run, recipe_json: str | None, *,  # noqa: ANN001 — a StackRunRow, detached from the DB
    north_up: bool = False, max_long_edge: int = 8000, trim_border: bool = False,
) -> bytes:
    """PNG bytes of **the run's current picture** at native resolution.

    The one place that decides *which* full-resolution render a finished run
    means — the saved editor recipe when its preview is a baked display-space
    edit, otherwise the STF (or the asinh curve History's "Adjust" saved), plus
    the North-up turn the stored preview already carries. Both callers go
    through it: the per-run download button
    (``…/stack-runs/{id}/full-res-png``) and the whole-library archive
    (:func:`submit_pictures_archive`), so a picture in the zip cannot come out
    looking different from the same picture downloaded on its own.

    ``recipe_json`` is the run's saved editor recipe *when its preview is
    display-space* — the caller reads it, because only the caller has the
    project open. ``None`` (no recipe, or a corrupt one) renders the master.
    Blocking: run it in a threadpool from async code.

    ``trim_border`` is the owner's ``auto_crop_border`` setting, passed by the two
    callers that hand over a *file* — the Full-res PNG button and the archive.
    With it on, a picture with no saved recipe has its ragged mosaic border cut
    away (:func:`unedited_border_trim`), the same rectangle the editor's Auto
    would trim: an unedited picture used to come out with the whole low-coverage
    fringe — the colour-confetti band the owner took for his sensor — because
    only Auto ever asked for the trim. A saved recipe's framing always wins. The
    share/wallpaper source passes it only when the stored preview it stands in
    for was itself trimmed (:func:`trim_unedited_stored_preview`), so the two
    stay one picture; the default ``False`` is the whole canvas.
    """
    recipe_dict = None
    if recipe_json:
        with contextlib.suppress(json.JSONDecodeError):
            parsed = json.loads(recipe_json)
            if isinstance(parsed, dict):
                recipe_dict = parsed

    # A run whose preview a past "Adjust → North up → Save" turned shows that
    # turned picture *everywhere* — the thumbnail, the big view, the share JPEG,
    # the wallpaper — because all of them serve the stored bytes. This render
    # starts from the FITS instead, which is on the canvas grid, so without this
    # it would hand back the same picture rotated back: a download that visibly
    # disagrees with the picture it claims to be. The turn is applied whenever
    # the stored bytes carry one, whether or not the caller asked for it — and
    # asking for it as well is the same render, not a second rotation, because
    # both mean "the run's own full North-up correction".
    #
    # Not *every* recorded angle is a North-up turn, though: History's "Adjust →
    # keep processed" save of a recipe that rotates records the recipe's own turn
    # (v0.506.37), because that is how far those bytes sit from the canvas grid.
    # This render replays that recipe, so it already carries that turn — reading
    # it as "North up was baked" turned a picture straightened by hand all the way
    # North-up, a download that no longer matched the picture on screen.
    render_north_up = bool(north_up) or _stored_bytes_carry_north_up(
        baked_north_up_deg(run), recipe_dict)

    if recipe_dict is not None:
        return render_run_recipe_fullres_png(
            run.fits_path, recipe_dict,
            max_long_edge=max_long_edge, north_up=render_north_up)
    # A run the user tuned in History's "Adjust" has its stored preview baked
    # through the *asinh* curve, not the STF — and the thumbnail, share-JPEG and
    # wallpaper all serve those bytes. Carry the saved stretch/black into the
    # full-res render so this download shows the same picture instead of
    # silently reverting to the autostretch. An unadjusted run (columns NULL)
    # keeps the STF exactly as before.
    from seestack.render.thumbnail import render_preview_png_full_res

    return render_preview_png_full_res(
        run.fits_path, max_long_edge=max_long_edge, north_up=render_north_up,
        stretch=run.preview_stretch, black=run.preview_black,
        crop=unedited_border_trim(run) if trim_border else None)


def full_res_load_decimates(
    run, recipe_json: str | None, *,  # noqa: ANN001 — a StackRunRow, detached from the DB
    max_long_edge: int = 8000, trim_border: bool = False,
) -> bool:
    """Whether :func:`render_run_full_res_png` reads the master **shrunk** — i.e.
    the file it hands over is smaller than the run's true picture because of the
    long-edge cap, whatever size the file then comes out at.

    The archive needs this where :func:`full_res_png_size` cannot predict the
    true size (a North-up turn): it used to judge by the file alone ("long edge
    at the cap"), but a canvas wider than the cap is area-averaged at **load**
    (``full_res_load_width``) and only then turned with ``expand``, so a turn
    that is not a right angle lands the shrunk picture back *under* the cap and
    it was counted as full size (Scout 2026-11-11). Mirrors the renderer's own
    choice of path: a saved recipe (``render_run_recipe_fullres_png``) reads the
    master at native size and caps only at the end, so it never decimates at
    load; a finished display-space edit ignores the trim. Reads one FITS header
    and the coverage trim; never the pixels. Unreadable → ``False`` (the caller
    still has the file's own size to go on)."""
    if recipe_json:
        with contextlib.suppress(json.JSONDecodeError):
            if isinstance(json.loads(recipe_json), dict):
                return False
    if not run.fits_path:
        return False
    from seestack.render.thumbnail import _fits_canvas_width, full_res_load_width
    from seestack.stack.output import fits_is_display_space

    try:
        canvas_w = _fits_canvas_width(run.fits_path)
        rect = unedited_border_trim(run) if trim_border else None
        load_w = full_res_load_width(
            canvas_w, rect, max_long_edge,
            display_space=rect is not None and fits_is_display_space(run.fits_path))
    except Exception:  # noqa: BLE001 — an unreadable header promises nothing
        return False
    return canvas_w > load_w


def unedited_border_trim(run) -> tuple[float, float, float, float] | None:  # noqa: ANN001
    """The fractional border trim a picture with **no saved recipe** gets on
    download — exactly the rule the editor's Auto applies
    (``build_auto_recipe_for_run``): the well-covered rectangle of the coverage
    map (``_trim_rect_for_run``), on a mosaic only, ``None`` when there is nothing
    worth trimming. Best-effort: anything unreadable means no trim, never a
    failed download."""
    from webapp.routers.editor import _run_is_mosaic, _trim_rect_for_run

    try:
        if not _run_is_mosaic(run, load=True):
            return None
        return _trim_rect_for_run(run)
    except Exception:  # noqa: BLE001 — a trim is never worth failing a download over
        log.warning("unedited border trim failed for run %s", getattr(run, "id", "?"),
                    exc_info=True)
        return None


def trim_unedited_stored_preview(proj, run_id: int, *, enabled: bool) -> bool:  # noqa: ANN001
    """Cut a fresh unedited mosaic's **stored preview** to the rectangle Auto would
    trim, and record that crop on the run. True when it did.

    The rest of slice (1) of the owner's ⭐ 2026-10-28 entry. v0.503.23 trimmed
    the Full-res PNG and the archive, but the thumbnail, the big view, the share
    JPEG and the wallpaper all serve the stored preview (or a native render that
    must match it), so the colour-confetti fringe was still on every one of them.
    The bytes are *cropped*, not re-rendered: the tone is the STF measured on the
    whole canvas, which is what the trimmed Full-res PNG keeps too, so the two
    stay one picture. The rectangle is :func:`unedited_border_trim`'s — Auto's own
    rule, mosaic only — and goes through ``crop_bounds``, the editor's arithmetic.

    The crop is recorded in ``stack_runs.preview_crop_json`` exactly as the
    one-click auto-edit records its trim, so every surface that lines up with the
    stored preview (Sky map, pins, scale bar, compare, wallpaper target) composes
    it through code that already handles a trimmed picture.

    Declines — the bytes untouched — with ``enabled`` (``auto_crop_border``) off,
    on a processed (display-space) preview, on one already cropped or turned, or
    on one that is not a plain downscale of its canvas. So it is safe to call
    twice. Best-effort: any failure leaves the preview whole.
    """
    import io

    from PIL import Image

    from seestack.edit.ops.geometry import crop_bounds
    from seestack.previewcrop import make_crop, preview_crop_json
    from webapp.preview_orient import recovered_preview_crop
    from webapp.routers.stack import _preview_is_display_space

    if not enabled or run_id is None:
        return False
    try:
        run = next((r for r in proj.iter_stack_runs() if r.id == run_id), None)
        if run is None or not run.preview_path or not run.fits_path:
            return False
        preview = Path(run.preview_path)
        if not preview.exists() or _preview_is_display_space(run.options_json):
            return False
        if run.preview_crop_json or baked_north_up_deg(run):
            return False
        if recovered_preview_crop(run) is not None:
            return False
        rect = unedited_border_trim(run)
        crop = make_crop(*rect) if rect is not None else None
        if crop is None or crop.is_full:
            return False
        with Image.open(preview) as im:
            img = im.convert("RGB")
        w, h = img.size
        box = crop_bounds(h, w, {"x0": crop.x0, "y0": crop.y0,
                                 "x1": crop.x1, "y1": crop.y1})
        if box is None:
            return False
        cx0, cx1, cy0, cy1 = box
        buf = io.BytesIO()
        img.crop((cx0, cy0, cx1, cy1)).save(buf, format="PNG")
        tmp = preview.with_name(f"{preview.name}.trim.tmp")
        tmp.write_bytes(buf.getvalue())
        tmp.replace(preview)
        proj.set_stack_preview_crop(run_id, preview_crop_json(crop))
        return True
    except Exception:  # noqa: BLE001 — a trim is never worth failing a stack over
        log.warning("stored-preview border trim failed for run %s", run_id,
                    exc_info=True)
        return False


#: Project meta key stamped once a target's older stored previews have been
#: offered :func:`trim_unedited_stored_preview` — so the next boot does not read
#: the same coverage maps again for runs whose trim declined.
UNEDITED_TRIM_BACKFILL_META = "unedited_preview_trim_backfill_v1"


def _unedited_trim_backfill_candidates(proj) -> list[int]:  # noqa: ANN001
    """Run ids whose stored preview *could* still need the border trim — read off
    the rows alone, never a coverage map, so the boot-time scan stays cheap.

    A run already cropped or turned, a display-space (edited) preview, a run the
    stacker recorded as a single field, and a pre-v0.81.8 row whose
    ``preview_path`` a later run also names (that file is the later run's
    picture; trimming it through the older row would record the crop on the
    wrong row and let the owner's own pass cut it a second time) are skipped.
    :func:`trim_unedited_stored_preview` re-checks everything that remains."""
    from webapp.displacedpicture import preview_owner_by_run_id
    from webapp.routers.stack import _preview_is_display_space

    runs = list(proj.iter_stack_runs())
    displaced = preview_owner_by_run_id(runs)
    out: list[int] = []
    for r in runs:
        if r.id is None or r.id in displaced or r.is_mosaic is False:
            continue
        if not r.preview_path or not r.fits_path or r.preview_crop_json:
            continue
        if baked_north_up_deg(r) or _preview_is_display_space(r.options_json):
            continue
        out.append(r.id)
    return out


def scan_unedited_trim_backfill(lib: Library) -> list[str]:
    """Targets whose pre-v0.504.2 stored previews have not yet been offered the
    border trim and have at least one candidate run. Read-only; fail-soft per
    target."""
    out: list[str] = []
    for entry in lib.list_targets():
        try:
            proj = lib.open_target(entry.safe_name)
        except Exception:  # noqa: BLE001
            log.warning("preview-trim scan: cannot open %s", entry.safe_name,
                        exc_info=True)
            continue
        try:
            if (not proj.get_meta(UNEDITED_TRIM_BACKFILL_META)
                    and _unedited_trim_backfill_candidates(proj)):
                out.append(entry.safe_name)
        except Exception:  # noqa: BLE001
            log.warning("preview-trim scan: %s failed", entry.safe_name, exc_info=True)
        finally:
            proj.close()
    return out


def backfill_unedited_preview_trims(lib: Library, safes: list[str], *,
                                    should_stop=None, on_progress=None  # noqa: ANN001
                                    ) -> dict[str, Any]:
    """Give pictures stacked **before** v0.504.2 the border trim a fresh stack's
    stored preview gets (the owner's ⭐ 2026-10-28 entry, the last of slice (1)).

    v0.504.2 trims an unedited mosaic's stored preview the moment it is made, so
    the thumbnail, share JPEG and wallpaper match the trimmed Full-res PNG — but
    every picture he already had kept its whole-canvas preview, colour-confetti
    fringe and all, while its Full-res PNG came out trimmed: two different
    pictures under one card. This runs :func:`trim_unedited_stored_preview` — the
    same crop, the same recorded ``preview_crop_json`` — on each candidate run of
    each named target, then stamps :data:`UNEDITED_TRIM_BACKFILL_META` so the
    target is never read again. No Auto, no re-render, no recipe touched, never
    the FITS. Idempotent: an already-trimmed run declines. One target failing
    never stops the rest; a target is stamped only once it was fully offered."""
    trimmed: list[str] = []
    failed: list[str] = []
    cancelled = False
    for i, safe in enumerate(safes):
        if should_stop is not None and should_stop():
            cancelled = True
            break
        try:
            proj = lib.open_target(safe)
        except Exception:  # noqa: BLE001
            log.warning("preview-trim backfill: cannot open %s", safe, exc_info=True)
            failed.append(safe)
            continue
        try:
            n = 0
            for run_id in _unedited_trim_backfill_candidates(proj):
                if trim_unedited_stored_preview(proj, run_id, enabled=True):
                    n += 1
            proj.set_meta(UNEDITED_TRIM_BACKFILL_META, "1")
            if n:
                trimmed.append(safe)
        except Exception:  # noqa: BLE001
            log.warning("preview-trim backfill: %s failed", safe, exc_info=True)
            failed.append(safe)
        finally:
            proj.close()
        if on_progress is not None:
            on_progress(i + 1, len(safes))
    return {"trimmed_targets": trimmed, "failed": failed, "cancelled": cancelled}


def submit_unedited_preview_trim_backfill(settings: Settings, jm: JobManager
                                          ) -> Job | None:
    """Queue :func:`backfill_unedited_preview_trims` when anything needs it — the
    boot-time call from :func:`webapp.main.lifespan`. ``None`` (nothing queued)
    with the owner's ``auto_crop_border`` off (he keeps his full frame, exactly
    as a fresh stack would), when no target has a candidate, or when one is
    already queued. A job, not a thread, so it is serialised with any stack the
    single worker runs and can never race a fresh run's own trim."""
    if not settings.auto_crop_border or jm.active_of_kind("unedited_preview_trim"):
        return None
    lib = Library.open_or_create(settings.resolved_library_root)
    try:
        safes = scan_unedited_trim_backfill(lib)
    finally:
        lib.close()
    if not safes:
        return None

    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            job.set_progress("trim", 0, len(safes), f"0/{len(safes)} targets")
            jm.maybe_flush(job)

            def progress(done: int, total: int) -> None:
                job.set_progress("trim", done, total, f"{done}/{total} targets")
                jm.maybe_flush(job)

            return backfill_unedited_preview_trims(
                lib, safes, should_stop=job.cancel_requested, on_progress=progress)
        finally:
            lib.close()

    return jm.submit("unedited_preview_trim", body)


def _capped_size(w: int, h: int, max_long_edge: int) -> tuple[int, int]:
    """The ``(w, h)`` the Full-res renderers' final ``max_long_edge`` resize
    leaves — the same arithmetic, so the prediction is the file's own."""
    long_edge = max(w, h)
    if long_edge <= max_long_edge:
        return w, h
    scale = max_long_edge / long_edge
    return max(1, round(w * scale)), max(1, round(h * scale))


def full_res_png_size(
    run, recipe_json: str | None, *,  # noqa: ANN001 — a StackRunRow, detached from the DB
    north_up: bool = False, max_long_edge: int = 8000, trim_border: bool = False,
) -> tuple[int, int, bool] | None:
    """``(width, height, trimmed)`` of the PNG :func:`render_run_full_res_png`
    would hand over for these arguments — **without rendering it** — or ``None``
    when that can't be said exactly.

    The download menus used to print the stack *canvas* beside "Full-res PNG",
    which stopped being the file's size the day an unedited mosaic's download
    started trimming its ragged border (v0.503.23), and never was the size of an
    Auto-edited picture whose recipe crops. ``trimmed`` is True when the size is
    smaller because :func:`unedited_border_trim` cut the border away.

    Replays the renderers' own geometry: a saved recipe's crops and resizes
    through :func:`~seestack.edit.ops.geometry.geometry_pixel_steps` (the code the
    WCS carried onto an export uses), the unedited trim through ``crop_bounds``,
    then the final long-edge cap. An unedited canvas wider than the cap replays
    the load's own grid (``full_res_load_width``, ``preview_grid_size``) first.
    ``None`` — the menu then keeps its canvas-based sentence — for a North-up
    turn (it re-grids the picture) and a recipe that rotates. Reads at most the
    coverage maps' trim and one FITS header; never the pixels."""
    w, h = int(run.canvas_w or 0), int(run.canvas_h or 0)
    if w <= 0 or h <= 0 or not run.fits_path:
        return None
    if bool(north_up) or bool(baked_north_up_deg(run)):
        return None
    recipe_dict = None
    if recipe_json:
        with contextlib.suppress(json.JSONDecodeError):
            parsed = json.loads(recipe_json)
            if isinstance(parsed, dict):
                recipe_dict = parsed
    if recipe_dict is not None:
        from seestack.edit.ops.geometry import (
            GEOMETRY_OP_IDS,
            crop_bounds,
            geometry_pixel_steps,
            resize_shape,
        )
        from seestack.edit.recipe import recipe_from_dict

        try:
            recipe = recipe_from_dict(recipe_dict)
            if geometry_pixel_steps(recipe, (h, w)) is None:
                return None  # an active rotate re-grids the picture
            for op in recipe.ops:
                if not op.enabled or op.id not in GEOMETRY_OP_IDS:
                    continue
                if op.id == "geometry.crop":
                    box = crop_bounds(h, w, op.params)
                    if box is not None:
                        w, h = box[1] - box[0], box[3] - box[2]
                elif op.id == "geometry.resize":
                    out = resize_shape(h, w, op.params)
                    if out is not None:
                        h, w = int(out[0]), int(out[1])
        except Exception:  # noqa: BLE001 — an unreadable recipe has no size to promise
            return None
        return (*_capped_size(w, h, max_long_edge), False)
    from seestack.stack.output import fits_is_display_space

    try:
        display_space = fits_is_display_space(run.fits_path)
    except Exception:  # noqa: BLE001
        return None
    rect = unedited_border_trim(run) if trim_border and not display_space else None
    if w > max_long_edge:
        # ``load_stack_rgb`` area-averages the canvas onto this grid first —
        # wide enough, with a trim, that the *trimmed* width meets the cap.
        from seestack.render.thumbnail import full_res_load_width, preview_grid_size

        w, h = preview_grid_size(
            w, h, max_width=full_res_load_width(w, rect, max_long_edge))
    trimmed = False
    if rect is not None:
        from seestack.edit.ops.geometry import crop_bounds

        box = crop_bounds(h, w, {"x0": rect[0], "y0": rect[1],
                                 "x1": rect[2], "y1": rect[3]})
        if box is not None:
            nw, nh = box[1] - box[0], box[3] - box[2]
            trimmed = (nw, nh) != (w, h)
            w, h = nw, nh
    return (*_capped_size(w, h, max_long_edge), trimmed)


#: One lock per cached Full-res PNG, so a second click on a render that is still
#: running waits for it and is then served from the cache, instead of starting a
#: second whole-canvas render beside the first — which is exactly what a beginner
#: does when the first click seems to do nothing for half a minute.
_FULL_RES_LOCKS: dict[str, threading.Lock] = {}
_FULL_RES_LOCKS_GUARD = threading.Lock()


def full_res_png_cache_path(run) -> Path | None:  # noqa: ANN001
    """Where a run's rendered Full-res PNG is cached: ``<basename>_fullres.cache``
    beside its master, a registered artefact (``RUN_ARTEFACT_SUFFIXES``), so it is
    deleted, archived and merged with the run. ``None`` without a master."""
    from seestack.stack.output import RUN_ARTEFACT_SUFFIXES

    if not run.fits_path:
        return None
    master = Path(run.fits_path)
    stem = master.name[:-len(master.suffix)] if master.suffix else master.name
    return master.with_name(f"{stem}{RUN_ARTEFACT_SUFFIXES['fullres_cache']}")


@functools.lru_cache(maxsize=1)
def renderer_fingerprint() -> str:
    """A hash of everything that can change how a stored run renders: the
    source of every engine and app Python module, plus the versions of the
    imaging libraries. It replaced the app version in
    :func:`full_res_png_signature` (audit 2026-11-26, perf D-3): an update that
    touches only the web page or the docs no longer discards every cached
    full-size picture, while any change to the Python that renders it still
    does. Falls back to the app version if the source cannot be read."""
    import hashlib
    import importlib.metadata as md

    h = hashlib.sha1()
    try:
        root = Path(__file__).resolve().parent.parent
        for pkg in ("seestack", "webapp"):
            for f in sorted((root / pkg).rglob("*.py")):
                h.update(str(f.relative_to(root)).encode())
                h.update(f.read_bytes())
    except OSError:
        return f"app-{APP_VERSION}"
    for dist in ("numpy", "scipy", "pillow", "astropy", "tifffile"):
        try:
            h.update(f"{dist}={md.version(dist)}".encode())
        except md.PackageNotFoundError:
            h.update(f"{dist}=-".encode())
    return h.hexdigest()


def full_res_png_signature(run, recipe_json: str | None, *,  # noqa: ANN001
                           north_up: bool, max_long_edge: int,
                           trim_border: bool) -> str:
    """Content signature of one Full-res PNG render: everything
    :func:`render_run_full_res_png` reads. The master and the stored preview (a
    History "Adjust" or North-up save rewrites it), both coverage maps (the
    border trim is measured on them), the saved recipe, the run row's own stretch
    and turn, the arguments, and :func:`renderer_fingerprint` — so a renderer
    change rebuilds rather than serving last release's pixels. Stats and a
    hash; no read."""
    import hashlib

    from seestack.edit.proxy import coverage_path_for, frame_coverage_path_for
    from webapp.routers.stack import _file_stamp

    fits_path = run.fits_path
    parts = [
        "v2",
        _file_stamp(fits_path),
        _file_stamp(run.preview_path),
        _file_stamp(str(frame_coverage_path_for(fits_path)) if fits_path else None),
        _file_stamp(str(coverage_path_for(fits_path)) if fits_path else None),
        hashlib.sha1((recipe_json or "").encode()).hexdigest(),
        repr((run.preview_stretch, run.preview_black,
              getattr(run, "preview_north_up_deg", None), run.is_mosaic)),
        repr((bool(north_up), int(max_long_edge), bool(trim_border))),
        renderer_fingerprint(),
    ]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def cached_run_full_res_png(
    run, recipe_json: str | None, *,  # noqa: ANN001 — a StackRunRow, detached from the DB
    north_up: bool = False, max_long_edge: int = 8000, trim_border: bool = False,
    write: bool = True,
) -> bytes:
    """:func:`render_run_full_res_png`, served from a cache beside the run when
    nothing it depends on has changed (:func:`full_res_png_signature`).

    The render is whole-canvas work — measured at ~6 s for a 3494×2470 mosaic and
    ~25 s at 5000×7000 on the agent container, and slower on a NAS — so the owner
    paid it again on every click of the same button. The file is the signature,
    a newline, then the PNG bytes, written to a private ``.tmp`` and renamed, so
    the signature and the picture can never come from two different renders and
    a concurrent reader never sees half a file. The bytes served are the render's
    own, unchanged.

    ``write=False`` reads a cached picture but never writes one: the whole-library
    archive renders every pick once, and leaving a full-size copy of each beside
    its run would spend disk the owner never asked to spend. Any cache failure
    falls back to a plain render — a cache is never worth failing a download over.
    """
    def _render() -> bytes:
        return render_run_full_res_png(
            run, recipe_json, north_up=north_up, max_long_edge=max_long_edge,
            trim_border=trim_border)

    cache = full_res_png_cache_path(run)
    if cache is None:
        return _render()
    try:
        sig = full_res_png_signature(
            run, recipe_json, north_up=north_up, max_long_edge=max_long_edge,
            trim_border=trim_border).encode()
    except Exception:  # noqa: BLE001 — see the docstring
        log.warning("full-res cache signature failed for run %s",
                    getattr(run, "id", "?"), exc_info=True)
        return _render()
    head = sig + b"\n"

    def _hit() -> bytes | None:
        with contextlib.suppress(OSError):
            data = cache.read_bytes()
            if data.startswith(head):
                return data[len(head):]
        return None

    if not write:
        return _hit() or _render()
    with _FULL_RES_LOCKS_GUARD:
        lock = _FULL_RES_LOCKS.setdefault(str(cache), threading.Lock())
    with lock:
        png = _hit()
        if png is not None:
            return png
        png = _render()
        tmp = cache.with_name(
            f"{cache.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("wb") as fh:
                fh.write(head)
                fh.write(png)
            tmp.replace(cache)
        except OSError:
            log.warning("could not cache the full-res picture at %s", cache,
                        exc_info=True)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        return png


def _apply_editor_to_run(lib: Library, safe: str, run_id: int,
                         recipe_dict: dict | None,
                         *, output_name: str | None, tiff_mode: str,
                         progress) -> dict[str, Any]:
    """Apply an editor recipe to one run's full-res FITS and record a NEW run.
    Non-destructive: the source run is untouched.

    ``recipe_dict=None`` means **this run's own saved recipe** — the "finish the
    edit I already saved" case. Resolved here, inside the project this function
    already opens, so the batch that finishes a whole library of saved edits
    needs no second export path and no extra project open per picture.
    """
    import json as _json
    from datetime import datetime, timezone

    import numpy as np

    from seestack.edit.recipe import recipe_from_json
    from seestack.io.project import Project, StackRunRow
    from seestack.stack.output import write_stack_outputs
    from webapp.routers.editor import RECIPE_META_PREFIX

    entry = lib.find_target(safe)
    if entry is None:
        raise FileNotFoundError(f"no target '{safe}'")
    proj = Project.open(lib.target_dir(entry))
    try:
        run = next((r for r in proj.iter_stack_runs() if r.id == run_id), None)
        if run is None or not run.fits_path or not Path(run.fits_path).exists():
            raise FileNotFoundError(f"run {run_id} has no FITS")
        if recipe_dict is None:
            # Validated on load (stale ops dropped, params clamped), like every
            # other read of a stored recipe.
            saved = recipe_from_json(proj.get_meta(f"{RECIPE_META_PREFIX}{run_id}"))
            if not saved.ops:
                raise ValueError(f"run {run_id} has no saved edit to export")
            recipe_dict = saved.to_dict()
        base = output_name or f"{run.output_basename}_edit"

        op_errors: list[str] = []
        out, recipe = _render_recipe_fullres(run.fits_path, recipe_dict, progress,
                                             errors=op_errors)

        n_ops = len([o for o in recipe.ops if o.enabled])
        edit_meta = _carry_provenance(run.fits_path)
        edit_meta["STACKMTD"] = (f"editor recipe ({n_ops} ops)",
                                 "how this image was produced")
        edit_meta["EDITFROM"] = (int(run_id), "source stack run id")
        edit_meta.update(_deconv_psf_meta(recipe))
        history = _recipe_history(recipe)
        if history:
            edit_meta["HISTORY"] = history

        coverage = np.ones(out.shape[:2], dtype=np.float32)
        # `out` is the recipe's display-space result (a stretch was applied), so
        # the TIFF/preview must be written as-is, not re-stretched/linear-rescaled.
        paths = write_stack_outputs(
            project_dir=proj.project_dir, rgb=out, coverage=coverage,
            wcs_text=_edit_export_wcs_text(run.fits_path, recipe),
            out_basename=base, tiff_mode=tiff_mode,
            header_meta=edit_meta, already_display=True,
        )
        # Re-exporting under an existing basename archives the prior export's
        # files; repoint its history row at them so it keeps serving its own
        # image rather than this new one (done before adding the new run).
        if paths.get("archived"):
            proj.repoint_stack_runs(paths["archived"])
        new_id = proj.add_stack_run(StackRunRow(
            id=None,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            output_basename=base,
            fits_path=str(paths["fits"]), tiff_path=str(paths["tiff"]),
            preview_path=str(paths["preview"]),
            n_frames_used=run.n_frames_used,
            canvas_h=out.shape[0], canvas_w=out.shape[1],
            coverage_min=1, coverage_max=1,
            options_json=_json.dumps({"editor_recipe": recipe.to_dict(),
                                      "derived_from": run_id,
                                      # The export is the recipe's tone-mapped
                                      # result, not a linear stack — so re-opening
                                      # it in the editor must not default-stretch
                                      # it again (matches the FITS SSDISPLY card).
                                      "display_space": True}),
            notes="edited",
            engine_version=APP_VERSION,
            # The same light, so the same exposure and the same calibration.
            # An export *re-renders* pixels a stack already combined; it collects
            # no photons of its own, so every fact about the frames that went in
            # is still true of it. Without these three the finished picture — the
            # one the owner actually shares and pins as a cover — lost how long
            # it was exposed for and what calibrated it: its Gallery and History
            # cards showed no integration time at all, and "My best pictures"
            # ranked it over two of the four metrics its blend has, because
            # ``seestack.portfolio._score`` renormalises over the figures an
            # entry carries and a missing one is simply a lower placing. Same
            # reasoning as the capture window below.
            total_exposure_s=run.total_exposure_s,
            calstat=run.calstat,
            # Read through the source's own scale rather than copied raw: a
            # mosaic figure written before v0.304.2 is on a different scale from
            # the bar it would be read through, and an export carries neither
            # ``is_mosaic`` (deliberately, see below) nor the source's
            # ``engine_version``, so a raw copy would arrive here looking
            # perfectly current. ``None`` is the same silence the export already
            # gives every other unmeasurable fact.
            transparency_ratio=readable_transparency_ratio(run),
            # Deliberately NOT carried, and the line between the two lists is
            # the whole rule: these describe the *pixels* or the stacking work,
            # both of which an edit changes.
            #   * ``noise_sigma`` / ``stack_fwhm_px`` / ``seam_residual`` /
            #     ``grain_ratio`` are measurements of the combined image. A
            #     denoise or a sharpen moves them, so inheriting one would be a
            #     measurement of something else presented as this picture's.
            #   * ``is_mosaic`` is read *behaviourally*, not just shown:
            #     ``webapp.routers.editor._run_is_mosaic`` falls back to the
            #     coverage map's distribution only while it is NULL, and an
            #     export's coverage is uniform — so stamping True here would make
            #     re-opening the edit apply a mosaic border trim to a picture
            #     Auto has already trimmed.
            #   * ``duration_s`` and the rejection/coverage columns say what the
            #     stacker did; ``duration_s``'s own docstring already names an
            #     editor export as a row that must not carry one.
            # An export is the *same light* as the run it was edited from, so it
            # carries that run's capture window forward. Without this an edited
            # picture would lose the one date that says when it was shot and fall
            # back to no date at all — the export's own stamp is when the editor
            # ran, which is exactly the thing this window exists to stop us
            # quoting.
            capture_start_utc=run.capture_start_utc,
            capture_end_utc=run.capture_end_utc,
            capture_hours_json=getattr(run, "capture_hours_json", None),
        ))
        # Remember, on the *source* run, which edit this export rendered. Its
        # saved recipe is deliberately left alone — it is the user's document —
        # so this marker is the only thing that can tell "saved and never
        # exported" from "saved, and now exported", and without it every surface
        # that offers to finish the edit kept offering after it was finished
        # (see ``webapp.routers.stack._unexported_edit``). Best-effort: a picture
        # that was written must not be reported as failed because an annotation
        # couldn't be.
        from webapp.routers.editor import EXPORTED_RECIPE_META_PREFIX
        with contextlib.suppress(Exception):
            proj.set_meta(f"{EXPORTED_RECIPE_META_PREFIX}{run_id}", recipe.to_json())
    finally:
        proj.close()
    lib.refresh_target_stats(safe)
    return {"safe": safe, "run_id": new_id, "output_basename": base,
            "output_dir": str(Path(paths["fits"]).parent),
            "op_errors": op_errors}


def submit_editor_export(settings: Settings, jm: JobManager, safe: str, run_id: int,
                         recipe_dict: dict, *, output_name: str | None = None,
                         tiff_mode: str = "linear") -> Job:
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            return _apply_editor_to_run(
                lib, safe, run_id, recipe_dict,
                output_name=output_name, tiff_mode=tiff_mode,
                progress=_progress(jm, job),
            )
        finally:
            lib.close()

    return jm.submit("editor_export", body, target=safe)


def submit_pictures_archive(settings: Settings, jm: JobManager) -> Job:
    """Build one zip holding **every finished picture at full resolution**.

    The bulk download that already exists streams each target's stored *preview*
    (1024 px) — right for a phone album, not for printing. A target's
    native-resolution picture has no file on disk, so the full-size answer has to
    be rendered target by target, which is minutes of work on a real library:
    hence a job, with progress and cancel, rather than a request that would time
    out. The finished archive's path comes back in the job result; the download
    endpoint hands it over.

    Nothing the user owns is written: no new run, no new preview, no export
    marker — just the archive, under ``<data_root>/exports/``, replacing the
    previous one so a NAS never carries two.
    """
    def body(job: Job) -> dict[str, Any]:
        from webapp import picturesarchive

        picks = picturesarchive.plan_full_size_pictures(settings)
        if not picks:
            raise FileNotFoundError("no finished pictures to put in an archive")
        report = picturesarchive.build_full_size_archive(
            settings, picks,
            progress=_progress(jm, job),
            should_stop=job.cancel_requested,
        )
        if report.cancelled:
            # The truthy-dict cancellation sentinel `JobManager` looks for, so a
            # cancelled build isn't recorded as a finished one with no file.
            return {"cancelled": True, "path": "", "n_pictures": 0}
        return {
            "path": report.path,
            "filename": report.filename,
            "n_pictures": report.n_pictures,
            "n_full_res": report.n_full_res,
            "n_preview_only": report.n_preview_only,
            "n_reduced": report.n_reduced,
            "size_bytes": report.size_bytes,
            "skipped": report.skipped,
        }

    return jm.submit("pictures_archive", body)


def submit_editor_png(settings: Settings, jm: JobManager, safe: str, run_id: int,
                      recipe_dict: dict) -> Job:
    """Render an editor recipe at full resolution and write a downloadable PNG
    (no new stack run created). The PNG path is returned in the job result."""
    def body(job: Job) -> dict[str, Any]:
        from datetime import datetime, timezone

        from seestack.io.project import Project
        from seestack.stack.output import (
            replace_older_editor_downloads,
            write_full_res_png,
        )

        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            entry = lib.find_target(safe)
            if entry is None:
                raise FileNotFoundError(f"no target '{safe}'")
            proj = Project.open(lib.target_dir(entry))
            try:
                run = next((r for r in proj.iter_stack_runs() if r.id == run_id), None)
                if run is None or not run.fits_path or not Path(run.fits_path).exists():
                    raise FileNotFoundError(f"run {run_id} has no FITS")
                op_errors: list[str] = []
                out, _recipe = _render_recipe_fullres(
                    run.fits_path, recipe_dict, _progress(jm, job),
                    errors=op_errors)
                from seestack.stack.output import safe_basename
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                png = (Path(proj.project_dir) / "output"
                       / f"{safe_basename(run.output_basename)}_edit_{ts}.png")
                write_full_res_png(png, out)
                # One file per button per run, not one per click: these exist
                # only for the download GET, and a mosaic PNG is ~43 MB.
                replace_older_editor_downloads(png, run.output_basename)
            finally:
                proj.close()
            return {"safe": safe, "run_id": run_id,
                    "png_path": str(png), "filename": png.name,
                    "op_errors": op_errors}
        finally:
            lib.close()

    return jm.submit("editor_png", body, target=safe)


def submit_editor_print(settings: Settings, jm: JobManager, safe: str, run_id: int,
                        recipe_dict: dict, *, size_name: str | None = None,
                        nameplate: bool = False,
                        site_lon: float | None = None) -> Job:
    """Render an editor recipe to a **print-ready** JPEG: fitted onto a standard
    paper size and tagged with the DPI it should be printed at, so a photo lab
    prints it at the size the app promised instead of guessing from the pixel
    count. The file path, the chosen size and its DPI come back in the job result.

    ``size_name`` picks one of :data:`seestack.printexport.PAPER_SIZES` by name;
    omit it (the beginner default) to take the **largest size this picture can
    fill sharply**. A name the picture can't print sharply is refused rather than
    quietly upscaled — a soft A3 is exactly the surprise this feature exists to
    prevent. When ``nameplate`` is set, the same acquisition footer the share
    export bakes on is drawn onto the print, at the print's own resolution.

    ``site_lon`` is the observer's longitude the router resolved
    (:func:`webapp.site_location.resolve_site_lon`, which needs a request the job
    body does not have) for dating the run by its observing night; ``None`` keeps
    ``Settings.site_lon``."""
    lon = site_lon if site_lon is not None else settings.site_lon

    def body(job: Job) -> dict[str, Any]:
        from datetime import UTC, datetime

        from seestack.io.project import Project
        from seestack.printexport import print_advice, print_options, print_refusal, render_print
        from seestack.stack.output import (
            replace_older_editor_downloads,
            safe_basename,
            save_display_jpeg,
        )
        from webapp.derived_light import stacking_samples_per_pixel
        from webapp.field_fulls import native_frame_shape

        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            entry = lib.find_target(safe)
            if entry is None:
                raise FileNotFoundError(f"no target '{safe}'")
            proj = Project.open(lib.target_dir(entry))
            try:
                # The siblings too: the refusal below names this picture's
                # depth, and a finished export's own canvas is a cropped one.
                runs = list(proj.iter_stack_runs())
                run = next((r for r in runs if r.id == run_id), None)
                if run is None or not run.fits_path or not Path(run.fits_path).exists():
                    raise FileNotFoundError(f"run {run_id} has no FITS")
                op_errors: list[str] = []
                out, _recipe = _render_recipe_fullres(
                    run.fits_path, recipe_dict, _progress(jm, job),
                    errors=op_errors)
                h, w = out.shape[0], out.shape[1]
                options = print_options(w, h)
                if not options:
                    # The refusal is the *shared* wording (`print_refusal`), not a
                    # sentence written here: this branch used to promise that
                    # "another night or two of subs will get it there", which is
                    # exactly what `print_advice` and the print-sizes endpoint
                    # both go out of their way to say is false — a print needs
                    # pixels, and more exposure adds none. The run's own canvas
                    # goes with it, because a recipe that *crops* is the ordinary
                    # way a printable stack renders to an unprintable picture and
                    # the user can undo it on the spot.
                    raise ValueError(print_refusal(
                        w, h,
                        source_w=int(run.canvas_w or 0),
                        source_h=int(run.canvas_h or 0),
                        samples_per_pixel=stacking_samples_per_pixel(
                            run, {r.id: r for r in runs},
                            native_frame_shape(proj)),
                    ))
                if size_name:
                    option = next((o for o in options if o.name == size_name), None)
                    if option is None:
                        raise ValueError(
                            f"{size_name} would have to be enlarged from this "
                            f"picture and would print soft. "
                            f"{print_advice(options)}")
                else:
                    option = options[0]
                img = render_print(out, option)
                if nameplate:
                    plate = _nameplate_fields(
                        run.fits_path, entry, run, lon)
                    if plate is not None:
                        from seestack.nameplate import draw_nameplate
                        img = draw_nameplate(img, plate)
                ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
                slug = option.name.replace("×", "x").replace(" ", "")
                jpeg = (Path(proj.project_dir) / "output"
                        / f"{safe_basename(run.output_basename)}_print_{slug}_{ts}.jpg")
                jpeg.parent.mkdir(parents=True, exist_ok=True)
                # The DPI tag is the whole point: without it a lab sizes the print
                # from the pixel count alone, which is how a 20-inch enlargement of
                # a 6-inch picture happens.
                save_display_jpeg(img, jpeg, quality=95,
                                  dpi=(option.dpi, option.dpi))
                replace_older_editor_downloads(jpeg, run.output_basename)
            finally:
                proj.close()
            return {"safe": safe, "run_id": run_id,
                    "jpeg_path": str(jpeg), "filename": jpeg.name,
                    "size_name": option.name, "dpi": option.dpi,
                    "width_px": option.width_px, "height_px": option.height_px,
                    "advice": print_advice(options), "op_errors": op_errors}
        finally:
            lib.close()

    return jm.submit("editor_print", body, target=safe)


def submit_editor_share(settings: Settings, jm: JobManager, safe: str, run_id: int,
                        recipe_dict: dict, *, nameplate: bool = False,
                        site_lon: float | None = None) -> Job:
    """Render an editor recipe to a social-ready JPEG (long edge ≤ 2048 px) of the
    image exactly as shown — for posting/sharing rather than re-processing. The
    JPEG path + a copy-friendly caption blurb are returned in the job result.

    When ``nameplate`` is set, a tasteful acquisition footer (target, integration,
    date, gear — read from the run's own FITS provenance) is baked onto the shared
    image. Off by default, so the shared pixels are byte-for-byte as before unless
    the user opts in.

    ``site_lon`` is the observer's longitude the router resolved
    (:func:`webapp.site_location.resolve_site_lon`, which needs a request the job
    body does not have) for dating the run by its observing night; ``None`` keeps
    ``Settings.site_lon``."""
    lon = site_lon if site_lon is not None else settings.site_lon

    def body(job: Job) -> dict[str, Any]:
        from datetime import datetime, timezone

        from seestack.io.project import Project
        from seestack.nightrange import format_night_range
        from seestack.sharecard import share_blurb
        from seestack.stack.output import (
            replace_older_editor_downloads,
            safe_basename,
            write_share_jpeg,
        )
        from webapp.capture_nights import capture_night_range

        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            entry = lib.find_target(safe)
            if entry is None:
                raise FileNotFoundError(f"no target '{safe}'")
            proj = Project.open(lib.target_dir(entry))
            try:
                run = next((r for r in proj.iter_stack_runs() if r.id == run_id), None)
                if run is None or not run.fits_path or not Path(run.fits_path).exists():
                    raise FileNotFoundError(f"run {run_id} has no FITS")
                op_errors: list[str] = []
                out, _recipe = _render_recipe_fullres(
                    run.fits_path, recipe_dict, _progress(jm, job),
                    errors=op_errors)
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                jpeg = (Path(proj.project_dir) / "output"
                        / f"{safe_basename(run.output_basename)}_share_{ts}.jpg")
                plate = _nameplate_fields(
                    run.fits_path, entry, run, lon) if nameplate else None
                write_share_jpeg(jpeg, out, nameplate=plate)
                replace_older_editor_downloads(jpeg, run.output_basename)
                # The night it was shot — the one fact the copyable caption was
                # missing while Target, History, Gallery and the baked nameplate
                # all carried it. Read off the run's capture window, never off
                # `timestamp_utc` (which is when the *stack* ran).
                night_start, night_end = capture_night_range(
                    run.capture_start_utc, run.capture_end_utc, lon)
                blurb = share_blurb(
                    entry.name, run.n_frames_used, run.total_exposure_s,
                    format_night_range(night_start, night_end))
            finally:
                proj.close()
            return {"safe": safe, "run_id": run_id,
                    "jpeg_path": str(jpeg), "filename": jpeg.name,
                    "blurb": blurb, "op_errors": op_errors}
        finally:
            lib.close()

    return jm.submit("editor_share", body, target=safe)


def submit_editor_batch(settings: Settings, jm: JobManager, items: list[dict],
                        recipe_dict: dict | None, *, output_name: str | None = None,
                        tiff_mode: str = "linear") -> Job:
    """Export several pictures in one cancellable job.

    ``recipe_dict`` is the one look to apply to every item ("apply this to N
    pictures"); pass **None** to give each item its *own* saved recipe instead,
    which is what "finish every edit I saved and never exported" needs. Same loop
    either way — one item's failure is isolated and reported, never sinking the
    batch, and a cancel stops before the next picture rather than mid-write.
    """
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        exported: list[dict] = []
        errors: dict[str, str] = {}
        cancelled = False
        total = len(items)
        try:
            for i, item in enumerate(items, start=1):
                if job.cancel_requested():
                    cancelled = True
                    break
                safe = str(item.get("safe"))
                try:
                    # Parse the per-item fields *inside* the try: a malformed item
                    # (missing / non-numeric run_id) must be isolated like any other
                    # per-item failure, not raise out of the loop and sink the whole
                    # job — which would also discard the records of the items already
                    # exported earlier in the batch (their new runs are on disk, but
                    # the job would report a bare 'error' with result=None).
                    rid = int(item.get("run_id"))
                    job.set_progress("batch", i, total, f"{safe} run {rid}")
                    jm.maybe_flush(job)
                    res = _apply_editor_to_run(
                        lib, safe, rid, recipe_dict,
                        output_name=output_name, tiff_mode=tiff_mode,
                        progress=lambda *a: None,  # per-item detail not surfaced
                    )
                    exported.append(res)
                except Exception as exc:  # noqa: BLE001 — one item shouldn't sink the batch
                    rid_repr = item.get("run_id")
                    log.warning("batch edit failed for %s/%s: %s", safe, rid_repr, exc)
                    errors[f"{safe}:{rid_repr}"] = str(exc)
        finally:
            lib.close()
        result: dict[str, Any] = {"exported": exported, "errors": errors}
        if cancelled:
            # Surface the cancel at the top level so JobManager._run classifies the
            # job 'cancelled' rather than a misleading 'done'; any items already
            # exported are kept in `exported`.
            result["cancelled"] = True
        return result

    return jm.submit("editor_batch", body)


def _channel_combine(
    lib: Library, target_safe: str, items: list[dict], *,
    output_name: str | None, weights: dict[str, float] | None, progress,
) -> dict[str, Any]:
    """Combine several mono stacks into one LRGB/RGB run, recorded under
    ``target_safe``. Each item: ``{safe, run_id, channel}`` (channel ∈ L/R/G/B)."""
    import json as _json
    from datetime import datetime, timezone

    import numpy as np

    from seestack.io.project import Project, StackRunRow
    from seestack.stack.channel_combine import combine_channels
    from seestack.stack.output import write_stack_outputs

    entry = lib.find_target(target_safe)
    if entry is None:
        raise FileNotFoundError(f"no target '{target_safe}'")

    channels: dict[str, np.ndarray] = {}
    wcs_text: str | None = None
    total = len(items)
    for i, item in enumerate(items, start=1):
        ch = str(item.get("channel", "")).upper()
        if ch not in ("L", "R", "G", "B"):
            raise ValueError(f"bad channel {item.get('channel')!r} (expected L/R/G/B)")
        if ch in channels:
            raise ValueError(f"channel {ch} assigned more than once")
        safe = str(item.get("safe"))
        rid = int(item.get("run_id"))
        progress("loading", i, total, f"{ch} ← {safe} run {rid}")
        src = lib.find_target(safe)
        if src is None:
            raise FileNotFoundError(f"no target '{safe}'")
        proj = Project.open(lib.target_dir(src))
        try:
            run = next((r for r in proj.iter_stack_runs() if r.id == rid), None)
            if run is None or not run.fits_path or not Path(run.fits_path).exists():
                raise FileNotFoundError(f"run {rid} in {safe} has no FITS")
            rgb, wcs = _load_full_rgb_wcs(run.fits_path)
        finally:
            proj.close()
        # Mono stacks have identical channels; luminance == that single channel.
        channels[ch] = (0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2])
        if wcs_text is None and wcs is not None:
            from seestack.io.wcs_io import wcs_to_text
            wcs_text = wcs_to_text(wcs)

    progress("combining", total, total)
    out = combine_channels(channels, weights=weights)

    dst = Project.open(lib.target_dir(entry))
    try:
        base = output_name or "lrgb"
        coverage = np.isfinite(out).all(axis=2).astype(np.float32)
        combo = "".join(c for c in ("L", "R", "G", "B") if c in channels)
        combine_meta = {
            "NCOMBINE": (len(items), "source stacks combined"),
            "STACKMTD": (f"channel-combine ({combo})", "how this image was produced"),
        }
        paths = write_stack_outputs(
            project_dir=dst.project_dir, rgb=out, coverage=coverage,
            wcs_text=wcs_text, out_basename=base, tiff_mode="linear",
            header_meta=combine_meta,
        )
        # Re-combining under an existing basename archives the prior output;
        # repoint its history row so it keeps serving its own image.
        if paths.get("archived"):
            dst.repoint_stack_runs(paths["archived"])
        new_id = dst.add_stack_run(StackRunRow(
            id=None,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            output_basename=base,
            fits_path=str(paths["fits"]), tiff_path=str(paths["tiff"]),
            preview_path=str(paths["preview"]),
            n_frames_used=len(items),
            canvas_h=out.shape[0], canvas_w=out.shape[1],
            coverage_min=1, coverage_max=1,
            options_json=_json.dumps({"channel_combine": items, "weights": weights or {}}),
            notes="channel combine",
            engine_version=APP_VERSION,
        ))
    finally:
        dst.close()
    lib.refresh_target_stats(target_safe)
    return {"safe": target_safe, "run_id": new_id, "output_basename": base,
            "channels": list(channels.keys())}


def submit_channel_combine(
    settings: Settings, jm: JobManager, target_safe: str, items: list[dict],
    *, output_name: str | None = None, weights: dict[str, float] | None = None,
) -> Job:
    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            return _channel_combine(
                lib, target_safe, items,
                output_name=output_name, weights=weights,
                progress=lambda *a: (job.set_progress(*a), jm.maybe_flush(job))[0],
            )
        finally:
            lib.close()

    return jm.submit("channel_combine", body, target=target_safe)


def _solved_accepted_count(proj: Any) -> int:
    """How many of a target's subs a stack would actually combine.

    A ``COUNT``, not a read (:meth:`~seestack.io.project.Project.count_accepted_solved`).
    The scan loop asks this of **every target on every poll** — once through
    :func:`_auto_stack_frame_count`, and again through each of the two rechecks
    behind it — and counting the rows meant building a ``FrameRow`` per accepted
    sub, whose biggest field is the very plate solution this question only asks
    the *existence* of. Measured on a synthetic project the size of the owner's
    deepest target (35,894 subs): **935 ms → 54 ms**, same number. The SQL spells
    out the empty-string case so it stays the engine's own ``if f.wcs_json``.
    """
    return proj.count_accepted_solved()


def _solved_accepted_unreadable(proj: Any) -> int:
    """How many of a target's solved+accepted subs have **no readable file now**.

    The DB row for a sub survives its file going away, so every count derived
    from the database alone (``_solved_accepted_count`` included) is a count of
    subs the app *believes* it can stack, not of subs it can actually read. The
    stacker already skips an unreadable frame silently and benignly
    (``readable_frame_path`` → ``None``), which is right for one stack but means
    a storage hiccup shows up only as a mysteriously thin result.

    One ``stat()`` per solved+accepted frame — the same check the worker makes
    per frame anyway — so callers keep it off the every-scan path and only ask
    when the answer is about to change a decision. The solved bar is the
    database's (``Project.count_unreadable_frames(solved_only=True)``), which is
    the engine's own ``if f.wcs_json`` truthiness test in SQL: the alternative
    read a whole ``FrameRow`` per sub to test the presence of its largest column.
    """
    return proj.count_unreadable_frames(accepted_only=True, solved_only=True)


def _detect_mixed_pointings(proj: Any) -> MixedPointings | None:
    """The mixed-pointing verdict over a target's accepted+solved subs, or ``None``.

    Reads exactly the frames the stacker would combine (accepted, plate-solved)
    and clusters their pointings — see :mod:`seestack.stack.pointings`. The link
    distance scales with this target's own solved field
    (:meth:`~seestack.io.project.Project.solved_frame_geometry`, :func:`link_dist_for_field`),
    so a gapped S30 strip stays one target.
    """
    radecs = [
        (ra, dec)
        for ra, dec, wcs in proj.iter_frame_columns(
            "ra_center_deg", "dec_center_deg", "wcs_json", accepted_only=True)
        if wcs
    ]
    geometry = proj.solved_frame_geometry()
    long_side = (None if geometry is None
                 else geometry[0] * max(geometry[1], geometry[2]) / 3600.0)
    return detect_mixed_pointings(radecs, link_dist_deg=link_dist_for_field(long_side))


def _auto_stack_panel_depth(
    lib: Library, safe: str, min_frames: int,
) -> dict[str, int] | None:
    """Why a walk-away stack of ``safe`` would still be speckle, or ``None``.

    The minimum-frames floor above compares the target's **frame count** to
    ``auto_stack_min_frames``, which is the right number on a single field —
    every sub lands on every pixel there — and the wrong one on a mosaic, where
    the subs are spread across the panels. A 3x3 mosaic one pass in has nine
    subs and a picture one sub deep *everywhere*: the count clears the floor of
    3, the scan publishes it, the auto-edit adopts it, and the owner (a heavy
    mosaic user — AGENTS.md §1) gets exactly the single-frame colour speckle the
    floor exists to prevent.

    So ask the floor of :func:`~seestack.stack.stacker.typical_panel_depth` —
    how deep a typical sub's own panel is — and return the numbers for the note
    when that is below the floor. ``None`` means "nothing to add": a single
    field (the depth *is* the count, already checked), a mosaic whose panels
    clear the floor, or a floor of 1, which is the documented opt-out back to
    stacking from the first frame and must stay exactly that.

    Read-only, and cheap: the pointings are grid-snapped before clustering
    (sub-millisecond on the owner's largest target), and it is asked once per
    target per scan, only for a target that is otherwise about to stack.
    """
    if min_frames <= 1:
        return None
    from seestack.stack.stacker import panel_frame_counts, typical_panel_depth

    proj = lib.open_target(safe)
    try:
        radecs = [
            (ra, dec)
            for ra, dec, wcs in proj.iter_frame_columns(
                "ra_center_deg", "dec_center_deg", "wcs_json",
                accepted_only=True)
            if wcs
        ]
    finally:
        proj.close()
    counts = panel_frame_counts(radecs)
    depth = typical_panel_depth(counts)
    if depth is None or depth >= min_frames:
        return None
    return {"depth": int(depth), "panels": len(counts)}


def _mixed_pointing_check(lib: Library, safe: str) -> MixedPointings | None:
    """Open ``safe`` and return its mixed-pointing verdict (``None`` if single)."""
    proj = lib.open_target(safe)
    try:
        return _detect_mixed_pointings(proj)
    finally:
        proj.close()


def _mixed_pointing_summary(mixed: MixedPointings) -> dict[str, Any]:
    """A small JSON-safe blob describing a bimodal batch for a job summary."""
    return {
        "pointings": mixed.pointings,
        "majority": mixed.majority,
        "others": mixed.others,
        "separation_deg": round(mixed.separation_deg, 1),
    }


def _mixed_pointing_message(mixed: MixedPointings) -> str:
    """Plain-language reason shown when the guard skips a walk-away stack."""
    total = mixed.majority + mixed.others
    return (
        f"This batch looks like {mixed.pointings} different targets "
        f"(the largest pointing has {mixed.majority} of {total} solved subs, "
        f"~{round(mixed.separation_deg)}° apart). Stacking would combine only one "
        f"pointing and silently drop the rest, so it was skipped. Open the Frames "
        f"table and reject the odd-target frames (the Target page's "
        f'"Reject the odd-target frames" button does this in one click), then stack.'
    )


def _auto_stack_frame_count(lib: Library, safe: str) -> int | None:
    """Solved+accepted frame count to stack now, or ``None`` to skip the target.

    Stacks the first time a target has solvable data, and again only when more
    accepted+solved frames exist than the last stack covered — so repeated scans
    don't redundantly re-stack unchanged targets. Every successful stack (auto or
    manual — Stack form / Process target / reprocess) records the solved+accepted
    count it covered in ``AUTO_STACK_ATTEMPT_META_KEY`` (see ``_stack_target``), so
    a stack that legitimately dropped subs at alignment (``n_frames_used <
    solved+accepted``) isn't misread as "new work". That marker also breaks a
    crash-loop: it's written *before* an auto-stack, so a process-crashing stack
    can't re-trigger forever. The ``n_frames_used`` check below is the fallback for
    a pre-existing run that predates the marker (upgrade-safe).

    The fallback compares against the *largest* coverage any prior run reached, not
    the newest run's count: a channel-combine or editor-export run records a tiny
    ``n_frames_used`` (a handful of source stacks / a copied count) and is *not* a
    genuine full stack, so if it happens to be the newest run, comparing against its
    small count would wrongly permit a redundant re-stack of unchanged data. Taking
    the max over all runs can only make this guard more conservative — it never
    blocks a legitimate re-stack (a non-genuine run's count is ≤ the genuine one's).
    """
    proj = lib.open_target(safe)
    try:
        solved_accepted = _solved_accepted_count(proj)
        if solved_accepted == 0:
            return None
        prior_max = max(
            (r.n_frames_used for r in proj.iter_stack_runs()), default=None)
        if prior_max is not None and solved_accepted <= prior_max:
            return None
        attempted = proj.get_meta(AUTO_STACK_ATTEMPT_META_KEY)
        if attempted is not None:
            with contextlib.suppress(TypeError, ValueError):
                if int(attempted) >= solved_accepted:
                    # Already tried this data — *unless* that attempt was
                    # crippled by subs whose files were missing at the time and
                    # have since come back. The marker is a DB-level count, so
                    # without this it cannot tell "covered" from "attempted with
                    # half the night unreadable"; a target hit by a transient
                    # storage problem would keep its thin, noisy result as the
                    # newest picture until brand-new subs happened to push the
                    # count past the stale marker. Re-firing only when *fewer*
                    # frames are missing than last time keeps a genuine, ongoing
                    # outage from re-stacking on every single scan.
                    if not _readability_recovered(proj):
                        return None
        return solved_accepted
    finally:
        proj.close()


def _readability_recovered(proj: Any) -> bool:
    """Did subs that were unreadable at the last stack attempt come back?

    ``False`` for every healthy target and every install that predates the
    marker (no key ⇒ 0 missing last time ⇒ nothing to recover), so this only
    ever *adds* a retry to a target that was demonstrably short-changed. The
    ``stat()`` pass is reached only when the marker says frames were missing,
    which is rare by construction.
    """
    raw = proj.get_meta(AUTO_STACK_UNREADABLE_META_KEY)
    if not raw:
        return False
    try:
        last_unreadable = int(raw)
    except (TypeError, ValueError):
        return False
    if last_unreadable <= 0:
        return False
    return _solved_accepted_unreadable(proj) < last_unreadable


def _restore_missing_frames(lib: Library, safe: str) -> int:
    """Re-accept ``safe``'s set-aside-as-missing subs whose files are back.

    The automatic half of the "those subs are gone, carry on without them"
    action (``POST …/frames/set-missing-aside``): the owner never has to undo it
    themselves. Costs one indexed predicate on a target that never used the
    button — every healthy install — and refreshes the registry only when
    something actually changed.

    Best-effort: a locked or read-only project must not sink a scan over a
    housekeeping step, so a failure is logged and the scan carries on exactly as
    it would have.
    """
    try:
        proj = lib.open_target(safe)
        try:
            back = proj.restore_missing_frames()
        finally:
            proj.close()
        if back:
            lib.refresh_target_stats(safe)
        return len(back)
    except Exception as exc:  # noqa: BLE001 — housekeeping never sinks a scan
        log.warning("restoring missing-file subs failed for %s: %s", safe, exc)
        return 0


def _auto_stack_readability_hold(
        lib: Library, safe: str, offered: int, min_frames: int) -> dict[str, Any] | None:
    """Why a walk-away stack of ``safe`` should be held back right now, or ``None``.

    The trigger above counts subs in the *database*; this is the only place that
    asks whether their files are actually on disk. A chunk of a night going
    briefly unreadable — a share that flapped, a drive unmounted, a folder moved
    or archived mid-session — is invisible to every DB-level count, so the stack
    fires, silently drops what it cannot read (``readable_frame_path`` → ``None``
    inside ``prepare``), and **publishes the thinner, noisier result as the
    target's newest picture**. That is the walk-away path quietly making the
    owner's image worse, which is the worst thing this app can do.

    So: hold back when stacking *now* would produce something materially worse
    than what the user already has — either below the same minimum-frames floor
    the thin guard uses, or thinner than the best stack this target has already
    produced. The caller holds without marking the attempt, exactly like
    ``held_thin``, so the moment the files come back the next scan stacks it.

    Deliberately gated on ``unreadable > 0``: when every sub's file is present
    (every healthy install, always) this returns ``None`` before comparing
    anything, so the guard cannot change the behaviour of a target that has no
    storage problem. It also never holds a target's *first* stack for lack of a
    better predecessor — there is no good picture to protect there, the loss may
    be permanent, and refusing to stack at all would be the bigger harm.

    **The floor is asked of a pixel, not of a count** — the same correction
    :func:`_auto_stack_panel_depth` makes to the guard two steps upstream. That
    one measures the depth of the frames the *database* lists, which is the right
    question right up until some of their files are away: a 2x2 mosaic whose
    panels are each three subs deep clears it, and if two thirds of those files
    are off-line the picture that actually gets combined is one sub deep on every
    panel. So the readable subs' own typical panel depth is what this compares,
    falling back to the plain readable count on a single field (where the two are
    the same number by construction) and on the documented ``min_frames <= 1``
    opt-out. The depth can never exceed the count, so this only ever holds a
    target back that today's rule already wanted to publish — never the reverse.

    **A missing panel is asked about on its own** (:func:`_panels_with_nothing_readable`).
    Neither the count nor the typical depth notices a mosaic panel whose subs are
    *all* off-line while newer subs on the other panels make up the number, so
    when a picture already stands and some panel has subs but none readable, the
    stack is held with ``panels_missing`` beside the readable count. A panel left
    with only a **few** of its files is the same question one step short of zero
    — 510 subs down to 10 is a part of the picture several times grainier than
    the one standing — so a panel keeping under half of its solved subs holds
    too, reported as ``panels_thinned`` (Scout 2026-10-28).

    Both panel questions are asked of the subs each panel had **when the picture
    standing was made** (:func:`_subs_on_record_at_picture`), not of every sub it
    has now: a newest night that is off-line on one panel, or a brand-new panel
    whose files are all away, takes nothing out of that picture, and holding a
    stack that would deepen the rest of the mosaic for it was a false reason
    (Scout 2026-10-28, sweep 2).
    """
    proj = lib.open_target(safe)
    try:
        unreadable = 0
        readable_radecs: list[tuple[float | None, float | None]] = []
        solved_radecs: list[tuple[float | None, float | None]] = []
        solved_readable: list[bool] = []
        solved_ingested: list[float | None] = []
        # Six columns, not frames: this runs per target per scan for every
        # target that is otherwise about to stack, and a `FrameRow` would carry
        # each sub's plate-solve header along to answer "is there one?".
        for cached, source, wcs, ra, dec, ingested in proj.iter_frame_columns(
                "cached_path", "source_path", "wcs_json",
                "ra_center_deg", "dec_center_deg", "ingested_at",
                accepted_only=True):
            if not wcs:
                continue
            ok = first_existing_frame_path(cached, source) is not None
            solved_radecs.append((ra, dec))
            solved_readable.append(ok)
            solved_ingested.append(ingested)
            if not ok:
                unreadable += 1
            else:
                readable_radecs.append((ra, dec))
        if unreadable <= 0:
            return None
        readable = max(0, offered - unreadable)
        runs = list(proj.iter_stack_runs())
        prior_max = max((r.n_frames_used for r in runs), default=None)
    finally:
        proj.close()
    on_record = (_subs_on_record_at_picture(runs, prior_max, solved_ingested)
                 if prior_max is not None else None)
    depth: dict[str, int] | None = None
    if min_frames > 1:
        from seestack.stack.stacker import panel_frame_counts, typical_panel_depth

        counts = panel_frame_counts(readable_radecs)
        readable_depth = typical_panel_depth(counts)
        if readable_depth is not None and readable_depth < min_frames:
            depth = {"depth": int(readable_depth), "panels": len(counts)}
    missing = (_panels_with_nothing_readable(
        solved_radecs, solved_readable, min_frames, on_record)
        if prior_max is not None else None)
    if readable < min_frames:
        reason = "too few of its subs are readable right now"
    elif depth is not None:
        reason = ("too few of its readable subs land on each panel of the "
                  "mosaic right now")
    elif missing is not None and missing["missing"] > 0:
        reason = ("that would leave part of the mosaic out of the picture "
                  "this target already has")
    elif missing is not None:
        reason = ("that would leave part of the mosaic much thinner than in "
                  "the picture this target already has")
    elif prior_max is not None and readable < prior_max:
        reason = "that would be a thinner stack than this target already has"
    else:
        return None
    out: dict[str, Any] = {
        "target": safe, "offered": offered, "readable": readable,
        "unreadable": unreadable, "prior_best": prior_max, "reason": reason,
    }
    if depth is not None:
        out["panel_depth"] = depth["depth"]
        out["panels"] = depth["panels"]
    elif missing is not None:
        out["panels_missing"] = missing["missing"]
        out["panels_thinned"] = missing["thinned"]
        out["panels"] = missing["panels"]
    return out


def _subs_on_record_at_picture(
        runs: list[Any], prior_max: int,
        ingested: list[float | None]) -> list[bool] | None:
    """Which solved subs already existed when the target's best picture was made,
    or ``None`` when the stamps can't say — and every sub then counts, exactly as
    before the question was asked.

    "The best picture" is the run :func:`_auto_stack_readability_hold` compares
    with (the largest ``n_frames_used``; the newest of a tie), and "existed" is
    ``frames.ingested_at`` at or before that run's ``timestamp_utc``. A sub with
    no ``ingested_at`` (a row older than the column) counts as on record, so a
    library without the stamps holds exactly what it held before — this can only
    release a hold, never add one.

    It gives up (``None``) when fewer subs are on record than that picture
    combined: the picture cannot have used subs that did not exist yet, so the
    stamps are not telling the truth about it — a clock that moved, or rows
    written again after the run (a rebuilt or re-registered target) — and the
    cautious answer is the one the hold gave before.

    **The picture is a stack, never an export of one.** ``export_edit`` records
    its result with its source's ``n_frames_used`` under the export's own
    ``timestamp_utc``, so an edit exported after the newest night arrived tied
    the stack and won the tie as the newer — and that night's off-line subs read
    as subs the picture had (Scout 2026-10-29, sweep 2). Editor exports and
    channel combines are only asked when no stack of that count is left.
    """
    def _derived(r: Any) -> bool:
        try:
            data = json.loads(r.options_json or "")
        except (TypeError, ValueError):
            return False
        return isinstance(data, dict) and (
            "editor_recipe" in data or "channel_combine" in data)

    tied = [r for r in runs if r.n_frames_used == prior_max]
    tied = [r for r in tied if not _derived(r)] or tied
    best = None
    for r in tied:
        if best is None or (r.timestamp_utc or "") > (best.timestamp_utc or ""):
            best = r
    from seestack.session_recap import parse_capture_time

    when = parse_capture_time(best.timestamp_utc if best is not None else None)
    if when is None:
        return None
    cutoff = when.timestamp()
    out = [t is None or t <= cutoff for t in ingested]
    if sum(out) < prior_max:
        return None
    return out


def _panels_with_nothing_readable(
        radecs: list[tuple[float | None, float | None]],
        readable: list[bool], min_frames: int,
        on_record: list[bool] | None = None) -> dict[str, int] | None:
    """``{"missing", "thinned", "panels"}`` when some mosaic panel has subs but
    none of them readable (``missing``), or keeps fewer than half of them
    readable (``thinned``), else ``None``.

    The two count questions in :func:`_auto_stack_readability_hold` are about
    the whole target (``readable < prior_max``) or the *typical* panel, and
    neither can see a panel that is simply absent: a grown 2x2 stacked at 400
    whose night-1-only panel's 100 files are off-line, while a newer night added
    150 to the other three, offers 450 readable subs at a healthy median depth —
    and the stack quietly publishes a picture with a quarter of it missing.

    Panels are the same :func:`seestack.stack.pointings.pointing_groups` split
    every per-panel decision in the engine uses, asked of every solved sub
    (readable or not), with a panel needing ``max(2, min_frames)`` of them to
    count — the floor that would make it a picture on its own. A single field
    never splits, so this is ``None`` there and the count rule holds unchanged.

    **Zero is only the far end of it.** v0.503.5 asked only "is anything on this
    panel readable?", so a panel shot 510 deep whose older night went off-line,
    leaving 10, passed every gate — the whole-target count is made up by the
    other panels, and the frame-weighted typical depth is theirs too — and the
    walk-away stack published that part of the mosaic ~7× noisier. So a panel
    keeping **under half** of its solved subs counts as ``thinned``: σ at least
    √2 worse there than the files on record would give, the same "thinner than
    before" the count rule means on a single field, asked per panel.

    ``on_record`` (one flag per sub, :func:`_subs_on_record_at_picture`) narrows
    "its solved subs" to the ones the standing picture could have had: a panel's
    readable subs — old or new — are compared with *those*, so an off-line
    newest night is not a loss, and a panel with none on record was never in the
    picture to go missing from it. ``None`` counts every sub, as before.
    """
    from seestack.stack.pointings import pointing_groups

    labels = pointing_groups(radecs, min_members=max(2, int(min_frames)))
    if labels is None:
        return None
    totals: dict[int, int] = {}
    kept: dict[int, int] = {}
    if on_record is None:
        on_record = [True] * len(labels)
    for label, ok, then in zip(labels, readable, on_record, strict=True):
        if label < 0:
            continue
        totals[label] = totals.get(label, 0) + (1 if then else 0)
        kept[label] = kept.get(label, 0) + (1 if ok else 0)
    missing = sum(1 for lab, n in totals.items() if n > 0 and kept[lab] == 0)
    thinned = sum(1 for lab, n in totals.items() if 0 < kept[lab] and 2 * kept[lab] < n)
    if missing <= 0 and thinned <= 0:
        return None
    return {"missing": missing, "thinned": thinned, "panels": len(totals)}


# How long a target must go without a new sub before the hands-off chain will
# stack it, when the setting leaves it to us. Twenty minutes is comfortably
# longer than the poll that delivers each batch (``watch_poll_interval_s``
# defaults to 300 s) and shorter than a meridian-flip pause, so it settles
# *between* sessions without stranding one that is merely paused. Named, rather
# than inline, because the sentence above is the whole justification for the
# number — and it is only a *default*: a user with a slower poll than this window
# raises the setting.
AUTO_STACK_SETTLE_DEFAULT_MIN = 20


def _auto_stack_settle_hold(
        lib: Library, safe: str, settle_min: int,
        now: float | None = None) -> dict[str, Any] | None:
    """Why a walk-away stack of ``safe`` should wait for the night to settle, or
    ``None``.

    ``_auto_stack_frame_count`` fires whenever more solved subs exist than the
    last stack covered — and nothing between it and the stack asks whether subs
    are still *arriving*. On a night spent shooting one target that means: a poll
    delivers a batch, the scan solves it, the app re-stacks the **whole** target
    (every night's subs, thousands of them on this owner's), and by the time that
    finishes the next poll has delivered more, so it does it again. The
    single-worker job manager serialises them, so the box spends the night
    re-stacking, and the target's newest picture keeps being replaced by a picture
    of a night that is not over. None of that is what "drop subs in, walk away,
    come back to a great image" means.

    So: hold while the newest accepted sub is younger than the settle window. The
    caller holds **without** marking the attempt, exactly like the thin and
    readability holds, so the stack happens on the first scan after the subs stop
    — delayed, never stranded, and never skipped.

    "Newest" is :meth:`Project.newest_accepted_sub_time`, which answers with the
    later of the sub's **arrival** and its capture. The arrival half is what makes
    this hold able to fire at all: until ``frames.ingested_at`` existed the window
    was measured against the source file's own mtime, which a timestamp-preserving
    copy sets to the capture time — so on a library whose subs are copied in (the
    owner's: 118 of 118 drop folders, observer issue #1090) the window had already
    expired before the first sub of a folder was ingested, and this function had
    never held anything.

    Returns ``None`` — i.e. stack now — when the window is 0 (today's behaviour,
    byte for byte), when the target has no sub time at all to judge by (a library
    predating the fingerprint columns must not be held on a fact it cannot
    supply), and when the newest sub is already older than the window. Only the
    unattended chain calls this: the Stack form and "Process target" stack
    whatever the user explicitly asks for.
    """
    if settle_min <= 0:
        return None
    proj = lib.open_target(safe)
    try:
        newest = proj.newest_accepted_sub_time()
    finally:
        proj.close()
    if newest is None:
        return None
    now = time.time() if now is None else now
    quiet_s = now - float(newest)
    window_s = settle_min * 60
    # A clock skew that puts the newest sub in the *future* (a NAS whose clock
    # runs ahead — the same skew the watcher's own age gate can meet) reads as
    # "0 minutes quiet", which holds the target for one window rather than
    # forever: the window is measured from the file's time, so the next scan
    # after it passes stacks. Never treat it as a reason to hold indefinitely.
    if quiet_s >= window_s:
        return None
    return {
        "target": safe,
        "quiet_min": max(0, int(quiet_s // 60)),
        "settle_min": settle_min,
    }


def _incoming_import_state(
        lib: Library, prefix: str) -> tuple[dict[str, int], dict[str, int]] | None:
    """``(registered subs by folder, files no scan could read by folder)`` for
    everything under ``incoming/``, or ``None`` when the question cannot be
    answered.

    Both halves are library-**wide** on purpose, and both are already written,
    measured and tested for exactly these numbers by the "subs waiting in
    ``incoming/``" note:

    * :func:`webapp.routers.incominglag.imported_by_folder` counts **distinct**
      ``source_path``s across every target. A per-target row count is the wrong
      number here and would be worse than no guard at all: 76 % of this owner's
      frames are registered in *two* targets each (issue #878's mosaic
      double-registration), so a folder two targets share would read as
      half-imported on each of them and hold both back for ever.
    * :func:`webapp.unreadablesubs.recall_unreadable` is what the last
      whole-library scan **opened and could not read**, off the registry's own
      ``library_meta`` table. Subtracting it is what separates "these files have
      not arrived yet" from "these files will never import", which is the whole
      difference between a hold that ends by itself and a hold that strands.

    ``None`` — hold nothing — is the safe failure, and the *direction* is why it
    is spelled out rather than swallowed: an absent import tally would make every
    folder read as entirely unimported, so an error here would pause the one path
    the owner walks away from. Read-only throughout; nothing under ``incoming/``
    is walked, opened or ``stat``ed by either call.
    """
    from webapp.routers.incominglag import imported_by_folder
    from webapp.unreadablesubs import recall_unreadable

    try:
        imported = imported_by_folder(lib, prefix)
    except Exception:  # noqa: BLE001 — no answer must mean no hold, not every hold
        log.warning("auto-stack arrival check: no import tally, holding nothing")
        return None
    try:
        unreadable = recall_unreadable(lib)
    except Exception:  # noqa: BLE001 — a side note must not cost the whole guard
        unreadable = {}
    return (imported, unreadable)


def _auto_stack_arrival_hold(
        lib: Library, safe: str, prefix: str,
        state: tuple[dict[str, int], dict[str, int]] | None) -> dict[str, Any] | None:
    """Why a walk-away stack of ``safe`` should wait for its drop folder to
    finish copying in, or ``None``.

    Every guard before this one counts subs the library has **already ingested**,
    and the scan's own ``TargetScanResult.n_frames_found`` is what the walk
    *saw* — so a drop folder caught mid-copy read as a complete, settled target
    all the way down. That is not hypothetical: the owner's ``C_9`` was
    published, **and auto-edited, from 6 of its 742 subs** (observer issue
    #1090), then re-stacked from 609 seventy minutes later. It was not even
    QC-graded on the way past, because ``MIN_FRAMES_FOR_GRADING`` is 10 and six
    rows skip every metric — which is what turns a thin stack into a published
    one.

    :func:`_auto_stack_settle_hold` is the obvious place to expect this and it
    **cannot** cover the case, which the observer measured rather than assumed:
    that folder's copy finished *35.9 min* before its stack started, because the
    job spent 39 min stacking the other target first, so the 20-minute window had
    honestly expired. The settle hold asks "when did the newest sub arrive?";
    this asks the one question nothing between the walk and the stack ever
    asked — **how many files does the folder hold right now?** — and it has to be
    a fresh look for the same reason.

    So: count the FITS files each of this target's drop folders holds this
    instant, subtract what the library has rows for and what no scan will ever
    import (:func:`_incoming_import_state`), and hold on a positive remainder.
    The caller holds **without** marking the attempt, exactly like the thin,
    readability and settle holds, so the next scan — which ingests the rest
    first — stacks it once, on the whole folder. Delayed, never stranded.

    **Read-only, and non-recursive.** The only thing this does under
    ``incoming/`` is list a directory and read file names
    (:func:`seestack.io.ingest.find_fits_files`), which is a read: AGENTS.md §10
    is untouched. Non-recursive because the folders are the ones
    :meth:`~seestack.io.project.Project.source_folders_under` names — the whole
    relative directory each sub actually sits in — so the nested ``Darks/`` the
    Calibration page's ``MAX_DEPTH = 2`` deliberately invites is not counted as
    this target's own lights still arriving. A folder that has gone away
    entirely is skipped rather than read as "742 waiting": that says nothing
    about what is arriving, and the readability hold above is the guard for files
    that have *left*.

    **It cannot strand a target**, which is what
    :data:`AUTO_STACK_ARRIVAL_META_KEY` is for — see that constant. The bound is
    deliberately *evidence and a changed shape*, never the settle window: the
    incident is precisely that window expiring while the folder was still
    mid-import.
    """
    if state is None:
        return None
    imported, unreadable = state
    proj = lib.open_target(safe)
    try:
        on_disk: dict[str, int] = {}
        waiting = 0
        for folder, _rows in proj.source_folders_under(prefix):
            try:
                found = len(find_fits_files(
                    os.path.join(prefix, folder), recursive=False))
            except OSError:
                continue
            on_disk[folder] = found
            # Per folder, and floored at zero: a folder with more rows than files
            # (subs whose files have since been deleted) must not offset another
            # folder's genuine backlog.
            accounted = int(imported.get(folder, 0)) + int(unreadable.get(folder, 0))
            waiting += max(0, found - accounted)
        if waiting <= 0:
            return None
        shape = "|".join(f"{f}={n}" for f, n in sorted(on_disk.items()))
        if proj.get_meta(AUTO_STACK_ARRIVAL_META_KEY) == shape:
            # Held once on exactly this shape already, and the folder has not
            # moved since — so nothing is arriving into it and whatever the
            # library has no row for, it never will. Stack.
            return None
        proj.set_meta(AUTO_STACK_ARRIVAL_META_KEY, shape)
    finally:
        proj.close()
    return {
        "target": safe,
        "waiting": int(waiting),
        "on_disk": int(sum(on_disk.values())),
        "folders": len(on_disk),
    }


def _mark_auto_stack_attempt(lib: Library, safe: str, frame_count: int) -> None:
    proj = lib.open_target(safe)
    try:
        proj.set_meta(AUTO_STACK_ATTEMPT_META_KEY, str(frame_count))
    finally:
        proj.close()


def _clear_auto_stack_attempt(lib: Library, safe: str) -> None:
    """Drop the crash-loop marker so the next scan may retry the target.

    Called when an auto-stack raised a *recoverable* exception (the process
    survived): the marker was written before the stack purely to break a
    process-*crash* loop (an OOM kills the worker before it can clean up, so the
    guard must already be persisted). A survivable failure — a transient I/O
    error reading a calibration master off a flapping mount, a momentary lock —
    reaches the handler, so leaving the marker set would wrongly disable
    auto-stack for this target *forever* (until brand-new frames arrive), silently
    breaking the walk-away promise. Clearing it lets the next scan try again; a
    genuinely reproducible failure simply re-fails fast and is re-logged each
    scan, which is the acceptable cost of not stranding a transient one."""
    proj = lib.open_target(safe)
    try:
        proj.delete_meta(AUTO_STACK_ATTEMPT_META_KEY)
    finally:
        proj.close()


def _calib_fingerprint(bound: dict[str, Any]) -> str:
    """A stable fingerprint of a confident-master binding, used as the
    once-per-master-set marker for the calibration recheck. Only the master
    *path* keys matter (``scale_dark_to_light`` is a derived flag), so a re-run
    that binds the same masters produces the same string."""
    return "|".join(
        f"{k}={bound[k]}" for k in sorted(bound)
        if k.endswith("_path") and bound.get(k)
    )


def _auto_stack_calibration_recheck(
    settings: Settings, lib: Library, safe: str) -> tuple[int, str] | None:
    """``(frame_count, fingerprint)`` to *re-stack* an already-stacked target
    because a confident calibration master has newly become bindable for it — or
    ``None`` to skip.

    Closes the beginner loop the frame-count trigger can't: the app's own "How's
    my stack?" card advises "add darks", the user builds/drops a master and
    re-scans, but **no new subs arrived**, so :func:`_auto_stack_frame_count`
    never re-fires and the noisy *uncalibrated* result stands. This re-triggers a
    single restack (which the walk-away chain then auto-binds + calibrates) when
    **all** hold:

    * ``auto_bind_calibration`` is on — otherwise the restack couldn't apply the
      master and the retrigger would be pointless churn (``auto_stack`` is already
      checked by the caller). Both default off, so a default install is unchanged.
    * the target has at least one genuine stack run and **none** of its runs was
      calibrated (empty ``calstat``) — i.e. it has never had darks/flats applied;
    * a confident master now auto-binds for the target's acquisition params (the
      *same* confidence gates the walk-away path trusts, via
      :func:`_confident_master_binding`);
    * that master set's fingerprint differs from the last recheck's marker, so a
      given newly-available master set fires **once**, never every scan.

    Returns the current solved+accepted count (so the caller stacks exactly the
    frames it would have) and the fingerprint the caller persists before stacking.
    """
    if not settings.auto_bind_calibration:
        return None
    proj = lib.open_target(safe)
    try:
        solved_accepted = _solved_accepted_count(proj)
        if solved_accepted == 0:
            return None
        runs = list(proj.iter_stack_runs())
        if not runs:
            return None  # never stacked — the frame-count path owns first stacks
        if any(bool(r.calstat and r.calstat.strip()) for r in runs):
            return None  # already calibrated at some point — not our loop to close
        try:
            bound = _confident_master_binding(settings, proj)
        except Exception as exc:  # noqa: BLE001 — detection must never sink the scan
            log.warning("calibration recheck bind failed for %s: %s", safe, exc)
            return None
        if not any(bound.get(k) for k in
                   ("dark_path", "flat_path", "flat_dark_path", "bias_path")):
            return None  # no confident master available — nothing to apply
        fingerprint = _calib_fingerprint(bound)
        if proj.get_meta(AUTO_STACK_CALIB_META_KEY) == fingerprint:
            return None  # already re-stacked for this exact master set
        return solved_accepted, fingerprint
    finally:
        proj.close()


def _mark_auto_stack_calib_retrigger(lib: Library, safe: str, fingerprint: str) -> None:
    proj = lib.open_target(safe)
    try:
        proj.set_meta(AUTO_STACK_CALIB_META_KEY, fingerprint)
    finally:
        proj.close()


def _clear_auto_stack_calib_retrigger(lib: Library, safe: str) -> None:
    """Drop the calibration-recheck marker so the next scan may retry the restack.

    The marker is written *before* the calibration re-stack purely to break a
    process-*crash* loop on the recheck path (which deliberately bypasses the
    frame-count crash guard). A *survivable* failure or a user cancel reaches the
    loop's handlers, so — exactly as :func:`_clear_auto_stack_attempt` does for the
    frame-count marker — clearing it here avoids stranding a transient failure; a
    genuinely reproducible one simply re-fails fast and is re-logged each scan."""
    proj = lib.open_target(safe)
    try:
        proj.delete_meta(AUTO_STACK_CALIB_META_KEY)
    finally:
        proj.close()


def _auto_stack_degraded_recheck(
        lib: Library, safe: str) -> tuple[int, str, dict[str, Any]] | None:
    """``(frame_count, fingerprint, detail)`` to *re-stack* a target whose newest
    picture came out materially thinner than one it already made — or ``None``.

    The readability preflight (:func:`_auto_stack_readability_hold`) stops the
    walk-away path publishing a picture made thin by subs it couldn't read, and
    :func:`_readability_recovered` retries an attempt that *recorded* how many
    were missing. Neither can help a target that was **already** left sitting on
    a degraded picture — the owner's live install, whose three walk-away stacks of
    one growing night ran 787 → 575 → **271** frames before the guard existed.
    There, ``solved_accepted`` is back to 787 and the best run used 787, so
    :func:`_auto_stack_frame_count` correctly answers "already covered" and the
    271-frame result stands as the newest picture until a fresh clear night
    happens to push the count higher.

    So: when the data is demonstrably all there and the newest picture is
    demonstrably worse than one this target has already produced, re-stack it
    **once**. All of these must hold:

    * the target has ≥2 *genuine* stack runs (editor-export and channel-combine
      runs are recorded in ``stack_runs`` too, with a tiny ``n_frames_used`` that
      would read as a collapse — the trap the ``prior_max`` docstring names);
    * its newest genuine run is materially thinner than its best
      (``AUTO_STACK_DEGRADED_MAX_RATIO`` *and* ``AUTO_STACK_DEGRADED_MIN_LOSS``,
      so an ordinary handful of align drops never qualifies);
    * **every** solved+accepted sub is readable right now, so the re-stack can
      actually do better rather than reproducing the same thin result;
    * the accepted+solved population is still at least as large as that best run
      — this is what separates "a storage hiccup ate half the night" from "the
      user deliberately rejected half the subs and re-stacked", which is a
      legitimately thinner newest picture and must never be second-guessed;
    * the ``best:solved`` fingerprint differs from the last heal's marker, so a
      given situation fires once. Deliberately *not* keyed on the thin count: a
      heal that comes out thin again (for some reason of its own) must not shift
      the fingerprint and re-fire on the next scan.

    Reached only when the frame-count and calibration triggers both declined, and
    the ``stat()`` pass is the last check, so a healthy, up-to-date target pays
    nothing but a couple of DB reads.
    """
    proj = lib.open_target(safe)
    try:
        solved_accepted = _solved_accepted_count(proj)
        if solved_accepted == 0:
            return None
        genuine = [r for r in proj.iter_stack_runs()  # newest first
                   if _stack_options_from_run_json(r.options_json) is not None]
        if len(genuine) < 2:
            return None  # nothing better to compare the newest picture against
        newest_n = genuine[0].n_frames_used
        best_n = max(r.n_frames_used for r in genuine)
        if newest_n >= best_n * AUTO_STACK_DEGRADED_MAX_RATIO:
            return None
        if best_n - newest_n < AUTO_STACK_DEGRADED_MIN_LOSS:
            return None
        if solved_accepted < best_n:
            return None  # a legitimately smaller population — not a degradation
        fingerprint = f"{best_n}:{solved_accepted}"
        if proj.get_meta(AUTO_STACK_DEGRADED_META_KEY) == fingerprint:
            return None  # already healed this exact situation
        if _solved_accepted_unreadable(proj) > 0:
            # Still mid-outage: the readability preflight owns this case (it
            # holds the target back without marking anything), and re-stacking
            # now would just reproduce the thin picture.
            return None
    finally:
        proj.close()
    detail = {"target": safe, "frames": solved_accepted,
              "newest": newest_n, "best": best_n}
    return solved_accepted, fingerprint, detail


def _mark_auto_stack_degraded_heal(lib: Library, safe: str, fingerprint: str) -> None:
    proj = lib.open_target(safe)
    try:
        proj.set_meta(AUTO_STACK_DEGRADED_META_KEY, fingerprint)
    finally:
        proj.close()


def _clear_auto_stack_degraded_heal(lib: Library, safe: str) -> None:
    """Drop the degraded-heal marker so the next scan may retry the heal.

    Same reasoning as :func:`_clear_auto_stack_calib_retrigger`: the marker is
    written *before* the heal purely to break a process-*crash* loop, so a
    survivable failure or a user cancel — both of which reach the scan loop's
    handlers — must not strand the target on its degraded picture forever."""
    proj = lib.open_target(safe)
    try:
        proj.delete_meta(AUTO_STACK_DEGRADED_META_KEY)
    finally:
        proj.close()


def _reprocess_output_basename(existing: set[str], version: str) -> str:
    """A fresh, non-colliding output basename for a reprocessed run.

    Base is ``master_v<version>`` (self-documenting: the build that produced it),
    sanitised to safe filename chars. If a run already carries that basename (e.g.
    the user reprocessed twice on the same version), a ``_2``/``_3``/… suffix is
    appended so the new run never archives/overwrites the earlier one — the
    reprocess feature's non-destructive guarantee holds even in that edge case.

    ``existing`` is the set of the target's current ``output_basename`` values.
    """
    from seestack.stack.output import _sanitize_basename

    base = _sanitize_basename(f"master_v{version}")
    if base not in existing:
        return base
    n = 2
    while f"{base}_{n}" in existing:
        n += 1
    return f"{base}_{n}"


def _confident_master_binding(settings: Settings, proj: Any) -> dict[str, Any]:
    """The confidently-matching library master dark/flat/bias paths for a target's
    accepted frames — the ``StackOptions`` calibration keys an *unattended* stack
    would auto-bind — or ``{}`` when none is confident (leave it uncalibrated).

    Pure/read-only: it consults the library's masters against the target's own
    acquisition params (median exposure/gain/temp, modal frame dims) via
    :func:`calibration.auto_bind_master_paths` and never mutates the project. Shared
    by :func:`_auto_bind_calibration` (which binds it into a run's options) and
    :func:`_auto_stack_calibration_recheck` (which uses it to decide whether a
    now-available master should re-trigger a previously-uncalibrated target).

    The subs' **whole** set of exposures goes over too, not only their median: a
    target shot at 10 s one night and 30 s the next is one target with two lengths
    in it, and a dark picked against the median alone is bound unscaled onto subs
    it does not match. Given the set, the binder scales that same dark instead
    when a confident bias can carry it (see
    :func:`calibration.auto_bind_master_ids`).

    The **gain** goes over as the setting the most subs were actually shot at
    (:func:`~seestack.calibrate.apply.dominant_gain`), not as their median. Gain
    is a discrete setting, so a median across two of them names a value no frame
    was shot at — 80 and 200 average to 140 — and the binder then refuses the
    dark that matches half the target while binding one that matches none of it.
    An ordinary single-gain target is byte-for-byte unaffected: there the mode
    and the median are the same number. The *temperature* deliberately stays a
    median: unlike a gain it is continuous and drifts through a night, so a value
    between two nights' readings is a temperature the sensor really passed
    through rather than a setting it was never at.

    The six values are read as **six columns**, never as frames
    (:meth:`~seestack.io.project.Project.acquisition_values`). This is the
    *unattended* half of the question ``/calibration-suggestions`` asks on the
    Stack form, and v0.471.2 moved that one off whole rows for the same reason:
    a ``FrameRow`` is ``SELECT *`` and the biggest column on a solved sub is its
    plate solution, which nothing here reads. It matters more on this side —
    the answer is computed in the job worker with a stack about to allocate its
    canvases, on a box with an OOM history (AGENTS.md §10), and again per target
    per scan by :func:`_auto_stack_calibration_recheck`. Measured on a synthetic
    project the size of the owner's deepest target (35,894 subs, ~2 kB of
    ``wcs_json`` each): **1,525 ms / 128.3 MB peak against 513 ms / 11.7 MB**,
    for bit-identical arguments."""
    from seestack.calibrate.apply import distinct_exposures, dominant_gain
    from webapp import calibration

    acq = proj.acquisition_values()
    if not acq.n_frames:
        return {}

    def _med(vals: list[Any]) -> float | None:
        xs = sorted(v for v in vals if v is not None)
        if not xs:
            return None
        n = len(xs)
        return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0

    masters = calibration.list_masters(settings.resolved_library_root)
    return calibration.auto_bind_master_paths(
        settings.resolved_library_root, masters,
        exposure_s=_med(acq.exposures_s),
        light_exposures_s=distinct_exposures(acq.exposures_s),
        gain=dominant_gain(acq.gains),
        sensor_temp_c=_med(acq.sensor_temps_c),
        width_px=calibration.modal_dim(acq.widths_px),
        height_px=calibration.modal_dim(acq.heights_px),
        bayer_pattern=calibration.modal_bayer(acq.bayer_patterns),
    )


#: The per-target "Save as defaults" calibration picks (see
#: ``routers/stack.py::_MASTER_ID_KEYS``) mapped to the ``StackOptions`` path key
#: each resolves to, plus a human word for the log line. They are *ids*, not
#: paths: the file is always resolved server-side from the library's own master
#: registry, so a saved default can never smuggle a raw filesystem path into a run.
#: "not read yet" for a lazily-resolved value whose legitimate answer is ``None``
#: (the subs' colour-filter phase, which is unknown on a library that never
#: recorded one) — so the read happens at most once either way.
_UNREAD = object()

_SAVED_MASTER_BINDINGS = (
    ("dark_master_id", "dark_path", "dark"),
    ("flat_master_id", "flat_path", "flat"),
    ("flat_dark_master_id", "flat_dark_path", "flat-dark"),
    ("bias_master_id", "bias_path", "bias"),
)

#: Project-meta key prefix (``…:<run_id>``) under which a run records the saved
#: calibration picks its unattended stack had to *skip*, as a JSON list of
#: plain-language sentences. The skip itself is deliberately fail-soft (see
#: :func:`_apply_saved_calibration_masters`), but the user still ends up with a
#: less-calibrated picture than they asked for and a beginner won't read the
#: server log — so History reads this back and says why. Additive: an older run
#: simply has no such key and the History line stays exactly as it was.
CALIBRATION_SKIPPED_META_PREFIX = "calibration_skipped:"

#: Project-meta key prefix (``calibration_warnings:<run_id>``) holding a JSON list
#: of plain-language sentences about a master that *was* applied but doesn't match
#: the lights — a dark shot at another exposure or a very different sensor
#: temperature, which over/under-subtracts its pedestal on every frame. The engine
#: measures these (``CalibrationMasters.calibration_warnings``) and used to only
#: log them; stamped here so History can say it out loud beside the picture.
#: Additive: an older run has no such key and reads back as no warnings.
CALIBRATION_WARNINGS_META_PREFIX = "calibration_warnings:"


def _apply_saved_calibration_masters(
    settings: Settings, proj: Any, opts_dict: dict[str, Any],
    master_ids: dict[str, Any],
) -> list[str]:
    """Bind the calibration masters the user *explicitly chose and saved* for this
    target to an unattended stack (mutates ``opts_dict``).

    "Save as defaults" on the Stack form persists the four master picks alongside
    the engine options, and the toast promises they "drive auto-stacking for this
    target" — but the walk-away path (watcher auto-stack / Process target) used to
    drop them, because they aren't ``StackOptions`` fields and only the separate,
    off-by-default ``auto_bind_calibration`` applied any calibration at all (and
    that *auto-picks* masters, ignoring the user's choice). So a beginner who chose
    their darks once still got uncalibrated walk-away stacks. This resolves the
    saved ids to server-side paths — the same ``calibration`` registry lookup the
    manual Stack form's trigger uses — so an explicit pick wins.

    Runs *before* :func:`_auto_bind_calibration`, which self-skips once any
    calibration path is set, so the user's choice beats the auto-picker.

    Deliberately fail-soft, per slot: a master that was deleted since it was saved
    (or whose file has gone) is skipped with a warning rather than failing the whole
    unattended run, and a master whose *recorded dimensions* provably disagree with
    the target's subs is skipped too — binding it would make ``run_stack`` hard-fail
    at ``CalibrationMasters.validate``, turning a walk-away stack into an error. The
    dimension check only refuses on a **positive** conflict (both sides known and
    different); when either side never recorded its size we trust the explicit pick,
    exactly as the manual Stack form does.

    Returns the plain-language reasons for any picks it skipped (empty when every
    saved pick bound, or when there was nothing to bind), so the caller can stamp
    them on the run record and History can explain the uncalibrated result instead
    of leaving the reason in the server log.
    """
    from webapp import calibration

    if any(opts_dict.get(k) for _, k, _ in _SAVED_MASTER_BINDINGS):
        return []  # a path is already set (reused run options) — leave it alone

    dims: tuple[int | None, int | None] | None = None
    cfa: str | None | object = _UNREAD

    def _sub_dims() -> tuple[int | None, int | None]:
        """The subs' modal raw dimensions, read once and only when needed.

        Two columns, not frames: the same reason
        :func:`_confident_master_binding` reads columns — this runs in the job
        worker on the walk-away path, and a ``FrameRow`` would carry every sub's
        plate solution along to answer "how wide?"."""
        nonlocal dims
        if dims is None:
            rows = list(proj.iter_frame_columns("width_px", "height_px",
                                                accepted_only=True))
            dims = (calibration.modal_dim([r[0] for r in rows]),
                    calibration.modal_dim([r[1] for r in rows]))
        return dims

    def _sub_bayer() -> str | None:
        """The subs' modal colour-filter phase, read once and only when needed.

        One column, for the reason :func:`_sub_dims` gives."""
        nonlocal cfa
        if cfa is _UNREAD:
            cfa = calibration.modal_bayer(
                [r[0] for r in proj.iter_frame_columns("bayer_pattern",
                                                       accepted_only=True)])
        return cfa  # type: ignore[return-value]

    def _dims_conflict(entry: dict[str, Any]) -> bool:
        return calibration.dims_conflict(entry, *_sub_dims())

    bound: list[str] = []
    skipped: list[str] = []
    for id_key, path_key, word in _SAVED_MASTER_BINDINGS:
        mid = master_ids.get(id_key)
        if mid in (None, "", "none"):
            continue
        try:
            entry = calibration.get_master(settings.resolved_library_root, int(mid))
            path = calibration.master_path(settings.resolved_library_root, int(mid))
        except (TypeError, ValueError, OSError) as exc:  # noqa: PERF203
            log.warning("saved %s master %r for %s is unusable: %s",
                        word, mid, opts_dict.get("output_name", "?"), exc)
            skipped.append(_skip_sentence(
                word, "it couldn't be read from your calibration library"))
            continue
        if entry is None or path is None:
            log.warning("saved %s master %r for %s no longer exists — "
                        "stacking without it", word, mid,
                        opts_dict.get("output_name", "?"))
            skipped.append(_skip_sentence(
                word, "it's no longer in your calibration library"))
            continue
        if _dims_conflict(entry):
            log.warning("saved %s master %r is %sx%s, but this target's subs are "
                        "%sx%s — skipping it rather than failing the stack", word,
                        mid, entry.get("width_px"), entry.get("height_px"),
                        *_sub_dims())
            skipped.append(_skip_sentence(word, _dims_reason(entry, _sub_dims())))
            continue
        # Same fail-soft reasoning, one axis over: a saved *flat* built on another
        # colour-filter phase is refused by ``CalibrationMasters.validate`` (it
        # would divide red photosites by a green correction and tint every frame),
        # so binding it would turn a walk-away stack into an error. Flats only —
        # a dark or bias corrects each physical pixel, so its phase is irrelevant
        # and the engine merely mentions it.
        if path_key == "flat_path" and calibration.bayer_conflict(
                entry, _sub_bayer()):
            log.warning("saved %s master %r has a %s colour-filter layout, but "
                        "this target's subs are %s — skipping it rather than "
                        "failing the stack", word, mid,
                        entry.get("bayer_pattern"), _sub_bayer())
            skipped.append(_skip_sentence(word, _bayer_reason(entry, _sub_bayer())))
            continue
        opts_dict[path_key] = str(path)
        bound.append(word)
    if bound:
        log.info("applied saved calibration masters: %s", ", ".join(bound))
    elif opts_dict.get("scale_dark_to_light"):
        # No saved dark survived, so a saved ``scale_dark_to_light`` would ask the
        # engine to exposure-scale a dark that isn't there. Mirror
        # ``_auto_bind_calibration``'s handling of the same stray flag.
        opts_dict.pop("scale_dark_to_light", None)
    return skipped


def _skip_sentence(word: str, reason: str) -> str:
    """One plain-language sentence for a saved calibration pick that was skipped.

    Written for a beginner reading the History Info panel, not for the log: it
    names *which* pick was dropped and why, in the second person, so the reader
    knows their explicit choice didn't silently apply."""
    return f"Your saved master {word} wasn't used: {reason}."


def _dims_reason(entry: dict[str, Any],
                 sub_dims: tuple[int | None, int | None]) -> str:
    """The size-mismatch half of :func:`_skip_sentence` (both sides are known —
    :func:`calibration.dims_conflict` only fires on a positive conflict)."""
    return (f"it's {entry.get('width_px')}×{entry.get('height_px')} pixels, but "
            f"this target's subs are {sub_dims[0]}×{sub_dims[1]}")


def _bayer_reason(entry: dict[str, Any], sub_bayer: str | None) -> str:
    """The colour-filter-layout half of :func:`_skip_sentence` (both sides are
    known — :func:`calibration.bayer_conflict` only fires on a positive
    conflict)."""
    return (f"it was built on a {entry.get('bayer_pattern')} colour-filter "
            f"layout, but this target's subs are {sub_bayer} — a different "
            f"camera or readout mode, so dividing by it would tint every frame")


def _auto_bind_calibration(settings: Settings, proj: Any, opts_dict: dict[str, Any]) -> None:
    """Best-effort: bind confidently-matching library master darks/flats/bias to
    an unattended stack when it has no calibration chosen (mutates ``opts_dict``).

    Skips entirely when the merged options already carry any calibration path (so
    a per-target default or reused run's masters win), and never raises into the
    stack — an unresolvable master or a bad frame set just leaves it uncalibrated,
    exactly as today. The applied masters flow through the normal stack path, so
    the run's ``CALSTAT`` provenance records what was calibrated."""
    if any(opts_dict.get(k) for k in
           ("dark_path", "flat_path", "flat_dark_path", "bias_path")):
        return
    try:
        bound = _confident_master_binding(settings, proj)
    except Exception as exc:  # noqa: BLE001 — calibration binding is a best-effort nicety
        log.warning("auto-bind calibration failed for %s: %s",
                    opts_dict.get("output_name", "?"), exc)
        return
    if bound:
        opts_dict.update(bound)
        log.info("auto-bound calibration masters: %s", ", ".join(sorted(bound)))
    # A stray ``scale_dark_to_light`` left in the global defaults is only
    # meaningful when auto-bind itself bound a bias-scaled dark; otherwise it
    # asks the engine to exposure-scale a dark with no bias to scale against —
    # a no-op that misrepresents the run's calibration intent (and, if a plain
    # matched-exposure dark was just bound, contradicts it). This function only
    # runs when no calibration path was pre-set, so any flag here is a leftover
    # from ``default_stack_options`` (whose paths are stripped) — drop it unless
    # we set it ourselves.
    if opts_dict.get("scale_dark_to_light") and not bound.get("scale_dark_to_light"):
        opts_dict.pop("scale_dark_to_light", None)


#: How many of a target's newest stack runs the automatic drizzle's cost note
#: reads when timing the run it has just chosen. The same window
#: ``/stack-estimate`` uses for the Stack form's own estimate, and for the same
#: reason: only the newest ``stacktime.MAX_BASIS_RUNS`` *comparable* runs are
#: ever used, so this is how far back a match is looked for.
_DRIZZLE_TIME_SCAN_RUNS = 50


def _stack_target(
    settings: Settings,
    jm: JobManager,
    job: Job,
    lib: Library,
    safe: str,
    *,
    options: dict[str, Any] | None = None,
    output_name: str | None = None,
    auto_bind_calibration: bool = False,
    auto: bool = False,
    unattended: bool | None = None,
) -> dict[str, Any]:
    """Run a stack for one target and record it. Returns a small summary.

    ``output_name``, when given, overrides the output basename *after* the option
    merge — used by reprocess-all to force a fresh, non-colliding name so a
    restack doesn't archive/overwrite the target's existing output.

    ``auto_bind_calibration`` (set by the *unattended* chains — watcher
    auto-stack, Process target, reprocess-all — from ``settings.auto_bind_calibration``)
    binds the library's best confidently-matching master dark/flat/bias when the
    merged options carry no explicit calibration, so a walk-away stack is still
    calibrated. The interactive Stack form never sets it — it honours exactly what
    the user picked (or deliberately left blank).

    ``auto`` (set by the walk-away chains — watcher auto-stack and Process target —
    where the user made *no* stacking choices) turns on the engine's
    ``StackOptions.auto_reject`` when the merged options carry no explicit rejection
    preference. That resolves (per ``_resolve_auto_reject``) to order-statistic
    min/max on a small stack — the only method that removes a lone satellite/plane
    trail below ~11 frames, which plain κ-σ is mathematically blind to — and to
    weight-respecting κ-σ once the stack is large enough for κ-σ to bite, all with
    zero user decisions. It is applied **only** when the user has expressed no
    rejection choice (no ``auto_reject``/``sigma_clip``/``min_max_reject`` key in the
    merged options), so a saved per-target default or the manual Stack form is always
    honoured verbatim; reprocess-all likewise reuses the prior run's options
    untouched. Off (the default) leaves the built options byte-for-byte unchanged.

    ``auto`` also turns on ``StackOptions.quality_weighted`` when the merged options
    carry no explicit preference, for the same reason and with the same guard: a
    walk-away stack spanning many nights of different seeing, haze and moon would
    otherwise trust a soft or cloud-thinned sub exactly as much as a sharp one.
    ``compute_frame_weights`` derives the weights from QC metrics that are already
    measured, gives a neutral 1.0 to any metric it couldn't measure and floors every
    weight at 0.1, so it can only demote a genuinely worse sub and never drops one.
    The engine default stays **False** — a manual stack, a stored config and every
    existing run record are untouched; this only picks a better default for a user
    who clicked "just do it".

    ``auto`` finally turns on ``StackOptions.drizzle_reject`` when the run drizzles
    and the merged options express no preference. Drizzle accumulates in one shot,
    so ``auto_reject`` — and every method it resolves to — is a **no-op** there;
    without this a drizzled walk-away stack combined with no outlier rejection at
    all, keeping every satellite, plane trail and cosmic ray that slipped past
    frame-level QC. Drizzle's own two-pass rejection is the equivalent, and this is
    the same "the user chose nothing" guard the two above use. Whether that pass is
    *affordable* is settled later, in the engine: it holds ~7 canvas planes against
    the single pass's 4, and only ``run_stack`` knows the real (for a mosaic, union)
    canvas it would allocate them on. An auto-enabled rejection the memory budget
    can't take is quietly skipped rather than refusing the run — see
    ``stacker._afford_drizzle_reject``. A run somebody is *watching* still refuses
    loudly, because that user can act on the advice.

    ``unattended`` sets ``StackOptions.unattended`` — the plain "nobody is
    watching this run" posture, written after every option merge so it can't be
    spoofed by a saved default or a POST body. It is not a preference and changes
    no picture by itself; the engine reads it wherever the right answer to an
    over-budget run depends on whether there is a human there to act on the fix.
    It replaces ``auto_reject`` in that role, which only *looked* like the same
    question: ``get_stack_defaults`` seeds ``auto_reject=True`` into the manual
    Stack form for a never-configured target, so a watching beginner sent it too.

    It defaults to ``auto`` — the two questions coincide on every caller that
    existed when the flag was written — but they are **not** the same question,
    and reprocess-all is where they come apart. ``auto`` asks "did the user make
    no stacking choices?", so reprocess-all must answer **no**: it reuses each
    target's own prior options verbatim, and letting ``auto`` seed rejection or
    weighting defaults into them would change pictures the owner already has.
    ``unattended`` asks "is a human there to act on the advice?", and on a batch
    that runs for days across the whole library the answer is **no** as plainly
    as it is for the 3 a.m. watcher. Answering it ``False`` cost the owner real
    pictures: a reprocess of his library refused **7 over-budget mosaics with
    MemoryError across 3 batches** (observer issue #966, measured from his own
    ``jobs`` rows) — every one a drizzle-with-rejection canvas that the engine's
    own degrade path would have stacked at a slightly smaller drizzle scale, and
    two of them near-misses of ~0.1 GB. So the two are separate parameters, and
    reprocess-all passes ``unattended=True`` while leaving ``auto`` off.
    """
    from seestack.stack.stacker import run_stack
    from webapp.field_fulls import (
        drizzle_scale_of,
        field_fulls_of_sky,
        native_frame_shape,
    )

    # How many field-fulls of sky this run's canvas ends up covering — filled in
    # below, once the stack has a canvas and while the project is still open.
    # None until then, and on any target whose native frame shape can't be read.
    _field_fulls: float | None = None

    # Option precedence:
    #   global settings.default_stack_options
    #     → per-target "Save as defaults" (used by auto-stack)
    #       → explicit options passed for this run (manual stack from the form)
    # Never let a calibration master *path* in the global defaults reach the
    # stacker: those are resolved server-side from master ids and applied later
    # (explicit run options / auto-bind), so a raw path in default_stack_options
    # would only be a leaked client value. Strip the base defensively.
    opts_dict = strip_non_form_keys(settings.default_stack_options)
    proj = lib.open_target(safe)
    # The calibration-master *ids* the user saved for this target, if any. Only
    # ever taken from the per-target "Save as defaults" blob (never the global
    # config), so a crafted settings PUT can't reach the calibration registry.
    saved_master_ids: dict[str, Any] = {}
    try:
        if options is None:
            # ``parse_saved_stack_defaults`` is the shared reader for this row
            # (webapp/walkaway.py): a malformed or non-dict blob degrades to "no
            # saved defaults" rather than failing the walk-away job, and the
            # read-only surfaces that have to *say* what this chain will do use
            # the same reader so they cannot answer for a different blob.
            saved = parse_saved_stack_defaults(proj.get_meta(STACK_DEFAULTS_META_KEY))
            opts_dict.update(saved)
            saved_master_ids = {
                k: saved[k] for k, _, _ in _SAVED_MASTER_BINDINGS
                if saved.get(k) is not None
            }
        else:
            opts_dict.update(options)
        if output_name is not None:
            opts_dict["output_name"] = output_name
        if auto:
            # Walk-away stack: fill in the rejection choices this user never made
            # — ``auto_reject`` when no method was picked at all, and
            # ``drizzle_reject`` on a drizzled run (``auto_reject`` is a no-op
            # under drizzle, which has its own two-pass rejection and which
            # nothing ever turned on, so a drizzled walk-away stack used to
            # combine completely unfiltered). Both are gated on the merged
            # options expressing no preference, so a saved per-target default and
            # the manual Stack form are honoured verbatim. The definition lives in
            # ``webapp/walkaway.py`` because the Target page has to be able to say
            # what this chain will do *before* the night, and a second copy of the
            # rule is how the two would come to disagree.
            # ``auto_reject_on_unattended`` (opt-in, off by default) additionally
            # lets the chain pick the method for a target whose saved defaults
            # name one — a method saved once is a decision made at one depth and
            # then applied to every night after it. Off ⇒ this call is exactly
            # what it has always been.
            apply_unattended_rejection(
                opts_dict,
                override_saved_choice=settings.auto_reject_on_unattended,
            )
        if (auto and "quality_weighted" not in opts_dict
                and not (opts_dict.get("min_max_reject") and not opts_dict.get("drizzle"))):
            # Same walk-away reasoning: with no user choice, weight each sub by the
            # QC metrics we already measured so a soft / hazy night doesn't pull the
            # stack down as hard as a sharp one. Missing metrics fall back to a
            # neutral 1.0 and the weight floor is 0.1, so nothing is ever dropped.
            # Only when nothing explicit was set — a saved per-target default and
            # the manual Stack form (either way) are honoured verbatim.
            #
            # …and not when the user's own saved defaults already ask for min/max
            # rejection on the standard path, because that combine works by *rank*
            # and ignores per-frame weights entirely. Turning weighting on there
            # would change nothing in the picture but would make the run stamp
            # WGTSKIP with ``auto=False`` — which History renders as "Quality
            # weighting was on, but … use sigma clipping instead", advice to undo a
            # setting the user never chose. (The auto_reject branch above resolving
            # itself to min/max on a small stack is a different case and stays: it
            # stamps ``auto=True``, whose wording correctly says weighting starts
            # counting once there are more subs.) Drizzle is exempt — it honours
            # per-frame weights and runs its own rejection.
            opts_dict["quality_weighted"] = True
        # The posture, written **last** so nothing can spoof it: a stale saved
        # per-target default, a crafted POST body or a reused prior-run option
        # blob may all carry ``unattended``, and only this function knows whether
        # anybody is actually watching. The engine reads it where "refuse loudly
        # with a fix" and "degrade quietly and still make a picture" are the two
        # right answers to the same over-budget run (see
        # ``stacker._afford_drizzle_reject``). Always written, so the value is a
        # property of *this* run rather than of whatever was merged into it.
        #
        # ``auto`` is the *default* answer, not the question — it asks "did the
        # user make no stacking choices?", which is a different thing from "is
        # anybody watching?". They coincide on the watcher auto-stack and
        # "Process target" (both pass ``auto=True``) and on the manual Stack form
        # (neither), and they come apart on reprocess-all, which reuses each
        # target's own prior options — so ``auto`` must stay off there — while
        # running for days with nobody watching. It passes ``unattended=True``.
        opts_dict["unattended"] = bool(auto if unattended is None else unattended)
        # …and the second posture, written right after it and for the same
        # reason: may this run choose its own drizzle? The owner asked whether
        # drizzle is ever used (his pictures come out at the sensor's own
        # resolution) and chose "Auto, when worth it", so a hands-off run that
        # expressed no ``drizzle`` choice is allowed to decide — on the real
        # output canvas, inside the engine, where the question can actually be
        # answered (``seestack.stack.autodrizzle``). The rule, including why a
        # saved ``drizzle`` always wins and why reprocess-all stands down by
        # itself, lives in ``webapp/walkaway.py`` beside the rejection one.
        # Written unconditionally, so a crafted body or a replayed blob cannot
        # hand an attended run a posture it is not entitled to.
        apply_auto_drizzle(opts_dict, enabled=settings.auto_drizzle,
                           unattended=opts_dict["unattended"])
        calibration_skipped: list[str] = []
        if saved_master_ids:
            # The user's own "Save as defaults" calibration picks win over the
            # auto-picker below (which self-skips once a path is set).
            calibration_skipped = _apply_saved_calibration_masters(
                settings, proj, opts_dict, saved_master_ids)
        if auto_bind_calibration:
            _auto_bind_calibration(settings, proj, opts_dict)
        if opts_dict.get("max_workers") is None and settings.cpu_workers:
            opts_dict["max_workers"] = settings.cpu_workers
        opts = coerce_stack_options(opts_dict)

        # "Auto, when worth it" **says what it will cost, and then runs** — the
        # owner's own answer to sign-off item 19 (2026-10-13), after v0.494.2
        # measured an automatic drizzle at about ×7 a plain sub: not a refusal
        # and not a threshold, just the estimate where he sees a running job.
        # Only a run carrying the posture can ever choose to drizzle, so only
        # that run pays for the history read — and it is read *here* rather than
        # inside the callback, so nothing queries the project while the stacker
        # is mid-run. The rows cannot change underneath it either: this run's own
        # row is written when it finishes.
        drizzle_basis: list[Any] = []
        if opts.auto_drizzle:
            drizzle_basis = list(islice(proj.iter_stack_runs(),
                                        _DRIZZLE_TIME_SCAN_RUNS))

        def _note_auto_drizzle(chosen: Any) -> None:
            """Price the drizzle the engine has just committed to, onto the job."""
            cost = price_auto_drizzle(
                drizzle_basis,
                scale=float(chosen.decision.scale or 0.0),
                n_frames=chosen.n_frames,
                canvas_px=chosen.canvas_px,
                cost_class=chosen.cost_class,
                plain_cost_class=chosen.plain_cost_class,
                engine_version=APP_VERSION,
            )
            # The in-memory job is what ``GET /api/jobs`` serves for an active
            # job, so this is visible on the next poll with nothing to flush.
            job.auto_drizzle = cost.as_dict()
            log.info(
                "Auto-drizzle x%.2g on %s: about %s vs about %s plain "
                "(%d past run(s) of this target).",
                cost.scale, safe,
                "unknown" if cost.drizzle_seconds is None
                else f"{cost.drizzle_seconds / 3600.0:.1f} h",
                "unknown" if cost.plain_seconds is None
                else f"{cost.plain_seconds / 3600.0:.1f} h",
                cost.basis_runs)

        result = run_stack(
            proj, opts,
            progress=lambda phase, done, total: (
                job.set_progress(f"stack:{phase}", done, total), jm.maybe_flush(job)
            )[0],
            cancel=job.cancel_requested,
            memory_budget_gb=settings.max_stack_memory_gb,
            app_version=APP_VERSION,
            on_auto_drizzle=_note_auto_drizzle,
        )
        if not result.cancelled:
            # Record how many solved+accepted subs this stack covered, so the
            # watcher auto-stack won't redundantly re-stack this target until
            # genuinely *new* solved frames arrive. Keyed on the solved+accepted
            # count — not the align-reduced ``n_frames_used`` — because a normal
            # stack that drops subs at alignment (mosaics, mixed sessions, a few
            # bad solves) has ``n_frames_used < solved+accepted``, which the
            # ``n_frames_used`` guard alone misreads as "new work" and re-stacks.
            # Reuses the auto-stack crash-loop marker key so the manual Stack-form
            # / Process-target / reprocess paths (which otherwise write no marker)
            # are covered too; a user cancel writes nothing (the outer auto-stack
            # handler clears the pre-stack marker for that survivable case).
            proj.set_meta(AUTO_STACK_ATTEMPT_META_KEY,
                          str(_solved_accepted_count(proj)))
            # …and alongside it, how many of those subs had no file on disk for
            # this run. That count is what turns the marker from "covered" into
            # "attempted, but N subs were missing at the time" — so if the files
            # come back, the trigger knows to try again instead of leaving the
            # thin result standing (see AUTO_STACK_UNREADABLE_META_KEY). A run
            # where everything was readable *deletes* the key rather than
            # writing "0", so a healthy target's meta table is byte-for-byte
            # what it is today and a stale count can never outlive its outage.
            with contextlib.suppress(Exception):
                _n_unreadable = _solved_accepted_unreadable(proj)
                if _n_unreadable > 0:
                    proj.set_meta(AUTO_STACK_UNREADABLE_META_KEY,
                                  str(_n_unreadable))
                else:
                    proj.delete_meta(AUTO_STACK_UNREADABLE_META_KEY)
            # Stamp any saved calibration picks this run had to skip, so History
            # can say *why* the picture came out less calibrated than the user
            # asked for. Best-effort and additive: a run that skipped nothing
            # writes no key, so every existing run reads back as it does today.
            if calibration_skipped and result.run_id is not None:
                with contextlib.suppress(Exception):
                    proj.set_meta(
                        f"{CALIBRATION_SKIPPED_META_PREFIX}{result.run_id}",
                        json.dumps(calibration_skipped))
            # Stamp the mismatches between a master that *was* applied and the
            # lights it calibrated (a dark at the wrong exposure/temperature).
            # Same fail-soft, additive shape as the skipped picks above: a run
            # with a matching dark writes no key.
            _cal_warnings = list(getattr(result, "calibration_warnings", []) or [])
            if _cal_warnings and result.run_id is not None:
                with contextlib.suppress(Exception):
                    proj.set_meta(
                        f"{CALIBRATION_WARNINGS_META_PREFIX}{result.run_id}",
                        json.dumps(_cal_warnings))
        # An unedited mosaic's stored preview loses its ragged border the moment
        # it is made, so the thumbnail, the share JPEG and the wallpaper are the
        # same trimmed picture as the Full-res PNG. An auto-edit that follows
        # re-renders the preview from the FITS and records its own crop.
        trim_unedited_stored_preview(proj, result.run_id,
                                     enabled=settings.auto_crop_border)
        # How many single-frame field-fulls of sky this run's canvas covers, so
        # the Jobs summary's thin-stack heads-up is a claim about a *pixel*
        # rather than about the target's frame count (see
        # :mod:`webapp.field_fulls`). Read here, while the project is still
        # open, from the same helper the History/Gallery/Dashboard listings use.
        # Best-effort: any failure leaves it None, which every reader treats as
        # "no scaling" — the behaviour before this field existed.
        with contextlib.suppress(Exception):
            _shape = native_frame_shape(proj)
            if _shape is not None and result.canvas_shape:
                # The share of this canvas no frame reached lives on the row the
                # stacker just wrote, not on the result — and the figure is wrong
                # without it (`field_fulls_of_sky`: a canvas is a bounding box).
                # Read here rather than skipped, because every *other* surface
                # reads it off the row, and the Jobs summary quoting one field-full
                # count while the Target page quotes another for the same run is
                # the second definition of "depth" this module exists to prevent.
                # Its own suppress: an unreadable row leaves the plain area ratio,
                # which is what a run with no recorded share answers anyway.
                _uncovered: float | None = None
                with contextlib.suppress(Exception):
                    _uncovered = next(
                        (r.uncovered_frac for r in proj.iter_stack_runs()
                         if r.id == result.run_id), None)
                _field_fulls = field_fulls_of_sky(
                    result.canvas_shape[1], result.canvas_shape[0],
                    frame_w=_shape[0], frame_h=_shape[1],
                    drizzle_scale=drizzle_scale_of(opts_dict),
                    uncovered_frac=_uncovered,
                )
    finally:
        proj.close()
    lib.refresh_target_stats(safe)

    return {
        "output_dir": str(result.output_dir),
        "run_id": result.run_id,
        "n_frames_used": result.n_frames_used,
        "canvas_shape": list(result.canvas_shape),
        # How many single-frame field-fulls of sky that canvas covers (see
        # :mod:`webapp.field_fulls`). The Jobs summary's thin-stack heads-up is a
        # claim about one *pixel* — nine subs over a 3x3 raster is one sub
        # everywhere — and the frame count above cannot answer it on a mosaic.
        # None on a single field and whenever the frame shape can't be read;
        # every reader treats that as "no scaling", i.e. today's behaviour.
        "field_fulls": _field_fulls,
        "cancelled": result.cancelled,
        "errors": result.errors,
        "excluded_frames": result.excluded_frames,
        # Honest frame accounting for the Jobs summary — how many subs were
        # attempted and how many couldn't be aligned. getattr-guarded so a partial
        # result stand-in (older code path / test double) degrades to 0 rather
        # than raising; the real StackResult always carries them.
        "n_offered": getattr(result, "n_offered", 0),
        "n_align_failed": getattr(result, "n_align_failed", 0),
        # Of those failures, how many were simply missing files (cleared cache +
        # offline share, unmounted drive) — so the walk-away user is pointed at
        # the storage, not sent hunting for mixed targets or bad plate-solves.
        "n_unreadable": getattr(result, "n_unreadable", 0),
        # The other storage failure: subs whose file *was* there and then failed
        # mid-read (a flaking share, a bad sector), counted per sub rather than
        # left as raw strings in `errors` that no screen reads — and how many of
        # those a two-pass run read fine on its other pass and combined anyway.
        "n_read_errors": getattr(result, "n_read_errors", 0),
        "n_read_recovered": getattr(result, "n_read_recovered", 0),
        # How many contributing subs were placed by matching their **star
        # patterns** to a sub that *did* solve — the reference on a single field, the
        # sub's own panel's anchor on a mosaic (v0.484.0) — rather than by a plate
        # solve of their own (``star_match_unsolved``, off by default). A picture that is suddenly
        # several times deeper than the user's last one should say where that depth
        # came from, and those subs' positions are derived from a neighbour rather
        # than measured against the sky — which is an honest thing to know and a
        # useless thing to have to go looking for. 0 on every run with it off.
        "n_star_matched": getattr(result, "n_star_matched", 0),
        # The outlier-rejection tally, so the Jobs "Process target" result can
        # name the invisible clean-up (e.g. a lone satellite/plane trail that a
        # walk-away small-stack auto-picked min/max removed) right where the
        # finished picture lands. None/None when no rejection pass ran.
        "rejection_mode": getattr(result, "rejection_mode", None),
        "rejection_fraction": getattr(result, "rejection_fraction", None),
        # A master dark that doesn't match the subs it calibrated (wrong exposure
        # or a very different sensor temperature). Reported on the job result too,
        # not only on History, so the walk-away user reads it the moment the
        # unattended stack lands rather than having to go looking.
        "calibration_warnings": list(getattr(result, "calibration_warnings", []) or []),
        # "Add new subs to the last stack" (opt-in per target): how many subs this
        # run added to the saved sums, or — when it was on but every sub had to be
        # stacked again — why. Both None on every run with the option off.
        "incremental_added": getattr(result, "incremental_added", None),
        "incremental_reason": getattr(result, "incremental_reason", None),
    }


def _rendered_preview_crop(project_dir: Path, run_id: int, recipe,
                           out_shape: tuple[int, int]) -> str | None:
    """The ``stack_runs.preview_crop_json`` value for a preview just rendered from
    ``recipe``, or ``None`` when the render still shows the whole canvas.

    Reads the crop the recipe *asks* for and then checks it against what the
    render actually produced: the rendered array should be the recipe's fraction
    of the cached proxy the render ran on. If it isn't (``geometry.crop`` ignores
    a crop that is degenerate at full resolution, and clamps a sliver to 1 px),
    the recorded geometry would be a lie — so record
    :data:`~seestack.previewcrop.UNKNOWN` and let the consumers decline to place
    anything rather than place it wrong. When the proxy's own size can't be read
    the recipe's bounds are taken at face value, which is the pre-check
    behaviour and still strictly better than recording nothing."""
    from seestack.edit.proxy import cached_proxy_shape
    from seestack.edit.recipe import preview_crop_of_recipe
    from seestack.previewcrop import UNKNOWN, PreviewCrop, preview_crop_json

    crop = preview_crop_of_recipe(recipe)
    if crop is None or crop == UNKNOWN:
        return preview_crop_json(crop)
    assert isinstance(crop, PreviewCrop)
    src = cached_proxy_shape(project_dir, run_id)
    if src is not None:
        got_h, got_w = int(out_shape[0]), int(out_shape[1])
        want_h = int(round(crop.h_frac * src[0]))
        want_w = int(round(crop.w_frac * src[1]))
        # One pixel of slack per axis: the op rounds each edge independently.
        if abs(got_h - want_h) > 1 or abs(got_w - want_w) > 1:
            return preview_crop_json(UNKNOWN)
    return preview_crop_json(crop)


def submit_refinish_pictures(settings: Settings, jm: JobManager) -> Job:
    """Give back the finished pictures a restack flattened (observer #903).

    The owner-requested one-off repair: for every target
    :func:`webapp.refinish.scan_refinish` answers ``"refinish"`` for — its
    displayed picture is flat, and the picture it showed before was one the app
    itself had finished with Auto — re-apply Auto to the displayed run, with the
    owner's crop preference, through the same :func:`_auto_edit_process_run`
    every other unattended finish uses (which itself refuses to write over a
    recipe it did not bake). Every other flat target is left exactly as it is and
    named in the summary, so the owner can see what was *not* touched and why.

    Serial like every job here, cancellable between targets, one failure never
    stops the rest. Re-running it is harmless: a target it finished is no longer
    flat, so the next scan does not name it.
    """
    from webapp.refinish import REFINISH, scan_refinish

    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            out = _auto_finish_displayed_pictures(
                settings, jm, job, lib, scan_refinish(lib), REFINISH, "refinish")
            out["refinished"] = out.pop("finished")
            return out
        finally:
            lib.close()

    return jm.submit("refinish_pictures", body)


def submit_finish_unedited_pictures(settings: Settings, jm: JobManager) -> Job:
    """Finish every picture nobody ever edited, with Auto (the owner's ⭐ entry of
    2026-10-28, part 2).

    For every target :func:`webapp.finishunedited.scan_finish_unedited` answers
    ``"finish"`` for — its displayed picture is a flat autostretch with no saved
    recipe at all — apply Auto to the displayed run, with the owner's crop
    preference, through the same :func:`_auto_edit_process_run` every other
    unattended finish uses. Saved edits, his own pinned covers and targets whose
    auto-edit preference is off are left exactly as they are and named in the
    summary. Serial, cancellable between targets, one failure never stops the
    rest; re-running it is harmless because a finished picture is no longer
    unedited.
    """
    from webapp.finishunedited import FINISH, scan_finish_unedited

    def body(job: Job) -> dict[str, Any]:
        lib = Library.open_or_create(settings.resolved_library_root)
        try:
            return _auto_finish_displayed_pictures(
                settings, jm, job, lib, scan_finish_unedited(lib), FINISH, "finish")
        finally:
            lib.close()

    return jm.submit("finish_unedited_pictures", body)


def _auto_finish_displayed_pictures(settings: Settings, jm: JobManager, job: Job,
                                    lib: Library, verdicts: list[Any],
                                    act: str, phase: str) -> dict[str, Any]:
    """The loop the two "finish these pictures" jobs share: Auto onto each
    verdict whose ``verdict`` is ``act`` (at its ``run_id``), the rest grouped by
    reason under ``left_alone``. Each verdict carries ``safe_name``, ``name``,
    ``verdict`` and ``run_id``."""
    todo = [v for v in verdicts if v.verdict == act]
    left: dict[str, list[str]] = {}
    for v in verdicts:
        if v.verdict != act:
            left.setdefault(v.verdict, []).append(v.name)
    finished: list[str] = []
    failed: list[dict[str, str]] = []
    cancelled = False
    job.set_progress(phase, 0, len(todo), f"0/{len(todo)} pictures")
    jm.maybe_flush(job)
    for i, v in enumerate(todo):
        if job.cancel_requested():
            cancelled = True
            break
        try:
            n_ops = _auto_edit_process_run(
                lib, v.safe_name, v.run_id, auto_crop=settings.auto_crop_border,
                **_auto_look_kwargs(settings))
        except Exception as exc:  # noqa: BLE001 — isolate one target
            log.exception("%s: %s failed", phase, v.safe_name)
            failed.append({"target": v.name, "error": f"{type(exc).__name__}: {exc}"})
        else:
            if n_ops is None:
                failed.append({"target": v.name,
                               "error": "skipped: no stacked file, or a recipe we did not bake"})
            else:
                finished.append(v.name)
        job.set_progress(phase, i + 1, len(todo), f"{i + 1}/{len(todo)} pictures")
        jm.maybe_flush(job)
    return {
        "finished": finished,
        "failed": failed,
        "cancelled": cancelled,
        # Pictures deliberately not touched, by reason — the owner's call.
        "left_alone": left,
    }


def _wants_auto_edit_for(lib: Library, safe: str, library_default: bool) -> bool:
    """Should the unattended pass finish *this* target's fresh stack?

    Opens the target's project for one meta read, which is why it is a function
    rather than an inline lookup: the auto-stack loop has no project handle open
    at this point (``_stack_target`` closed its own), and a target that is not
    being auto-stacked never pays for the read at all.

    Fail-soft on purpose: a project that cannot be opened falls back to the
    library setting, because a preference we cannot read is not a preference the
    owner expressed — and refusing to finish the picture would be a silent,
    invisible change to the walk-away result.
    """
    from seestack.io.project import Project
    from webapp.auto_edit_pref import wants_auto_edit

    try:
        entry = lib.find_target(safe)
        if entry is None:
            return library_default
        proj = Project.open(lib.target_dir(entry))
        try:
            return wants_auto_edit(proj, library_default)
        finally:
            proj.close()
    except Exception:  # noqa: BLE001 — a side lookup never decides a stack's fate
        log.warning("could not read the auto-edit preference for %s", safe,
                    exc_info=True)
        return library_default


def _auto_look_kwargs(settings) -> dict:  # noqa: ANN001
    """The owner's Auto look as keyword arguments for :func:`_auto_edit_process_run`
    (empty for today's look — see ``webapp.routers.editor.auto_look_kwargs``)."""
    from webapp.routers.editor import auto_look_kwargs

    return auto_look_kwargs(settings)


def _auto_edit_process_run(lib: Library, safe: str, run_id: int,
                           auto_crop: bool = True, look: str = "classic") -> int | None:
    """Chain the one-click Auto recipe onto a freshly-produced stack run so the
    "Process target" result is a finished picture: persist the Auto recipe as the
    run's editor recipe (the editor then opens on the edited image) and re-render
    the run's preview thumbnail through it (History/Target show the picture, not a
    flat linear master).

    Additive and reversible — only runs the user explicitly asked to *Process* get
    this; the recipe is a normal saved editor recipe (Reset/undo restores linear)
    and only this run's own preview PNG is rewritten. Returns the number of enabled
    ops applied, or ``None`` when it was skipped (no such run / no FITS) or failed
    (best-effort — never fails the Process job).

    ``auto_crop`` carries the owner's ``auto_crop_border`` preference through to the
    recipe, so an unattended auto-edit frames the picture the same way clicking Auto
    in the editor would. ``look`` carries the owner's Auto look the same way
    (``auto_finished_look``; callers pass ``**auto_look_kwargs(settings)``, so the
    default classic call is the call it always was)."""
    from webapp.routers.editor import (
        AUTO_EDIT_BAKED_LOOK_PREFIX,
        AUTO_EDIT_COLORCAL_PREFIX,
        AUTO_EDIT_HIGHLIGHT_PREFIX,
        AUTO_EDIT_NOTE_PREFIX,
        AUTO_EDIT_SKYCAST_PREFIX,
        RECIPE_META_PREFIX,
        _read_auto_preferences,
        build_auto_analysis_for_run,
        build_auto_recipe_for_run,
        render_run_display_array,
        solve_highlight_protect,
        target_catalog_family,
    )
    from seestack.edit import presets as presets_mod
    from seestack.edit.histogram import measure_sky_cast
    from seestack.edit.opnotes import COLOR_CAL_OP, merge_color_cal
    from seestack.io.project import Project
    from seestack.stack.output import _write_preview_png

    try:
        entry = lib.find_target(safe)
        if entry is None:
            return None
        proj = Project.open(lib.target_dir(entry))
        try:
            runs = list(proj.iter_stack_runs())
            run = next((r for r in runs if r.id == run_id), None)
            if run is None or not run.fits_path or not Path(run.fits_path).exists():
                return None
            # Never write over a look somebody *saved* — a condition of the owner
            # agreeing to auto-editing at all, and one that must not rest on
            # call-site reasoning alone ("the run is always new, so it has no
            # recipe") when a refactor could make that false.
            #
            # "Somebody saved it" is not the same as "a recipe exists": this
            # function legitimately re-runs over its **own** previous result (a
            # re-render with a different `auto_crop`, "Reprocess everything"), and
            # the marker that tells the two apart already exists — the look this
            # pass baked, stored uid-/timestamp-blind beside the run. A stored
            # recipe that is exactly what we last baked is ours to redo; anything
            # else — hand-edited since, or a recipe with no marker at all — is the
            # user's, and we stand down.
            saved_recipe = proj.get_meta(f"{RECIPE_META_PREFIX}{run_id}")
            if saved_recipe:
                from webapp.routers.stack import _baked_look_disagrees, _recipe_look

                raw_baked = proj.get_meta(f"{AUTO_EDIT_BAKED_LOOK_PREFIX}{run_id}")
                # No stamp at all ⇒ this recipe did not come from us, so it is the
                # user's. (``_baked_look_disagrees`` answers False in that case —
                # correctly, for its own question, which is "has a *stamped* run
                # drifted?" — so the missing-stamp arm has to be spelled out here.)
                if not raw_baked or _baked_look_disagrees(
                        raw_baked, _recipe_look(saved_recipe)):
                    return None
            median_fwhm = proj.median_fwhm()
            # Apply the library's Adaptive-Auto taste profile (neutral if unset)
            # so an unattended "Process target" auto-edit matches what the owner
            # would get clicking Auto interactively.
            prefs = _read_auto_preferences(lib)
            recipe = build_auto_recipe_for_run(
                proj.project_dir, run, median_fwhm, prefs=prefs,
                auto_crop=auto_crop, runs=runs,
                # The same taste bucket the editor's Auto reads for this target.
                catalog_family=target_catalog_family(entry), look=look)
            proj.set_meta(f"{RECIPE_META_PREFIX}{run_id}", recipe.to_json())
            # Stamp a plain-language "what Auto did (and why)" note so the History
            # Info panel can explain this silently-applied edit — the same reasoning
            # the interactive editor shows when a user clicks Auto themselves.
            try:
                analysis = build_auto_analysis_for_run(
                    proj.project_dir, run, median_fwhm, auto_crop=auto_crop, runs=runs)
                note = presets_mod.auto_edit_summary(recipe, analysis)
            except Exception:  # noqa: BLE001 — the note is a nicety, never fatal
                note = presets_mod.auto_edit_summary(recipe, None)
            if note:
                proj.set_meta(f"{AUTO_EDIT_NOTE_PREFIX}{run_id}", note)
            if run.preview_path:
                out, render_ctx = render_run_display_array(
                    proj.project_dir, run, recipe, return_ctx=True)
                _write_preview_png(Path(run.preview_path), out, already_display=True)
                # Record *which* look these bytes show. The recipe stamped above and
                # this preview agree right now, and several surfaces lean on that —
                # but a later "open in editor, tweak, Save" rewrites the recipe and
                # leaves these bytes untouched, and nothing else on disk can tell.
                # Stored as the look rather than the recipe so it is compared the
                # same uid-/timestamp-blind way everywhere else (``_recipe_look``).
                # Imported here, not at module scope: ``routers.stack`` imports this
                # module.
                from webapp.routers.stack import _recipe_look
                proj.set_meta(f"{AUTO_EDIT_BAKED_LOOK_PREFIX}{run_id}",
                              json.dumps(_recipe_look(recipe.to_json())))
                # This render is on the master's own (un-rotated) grid, so any
                # North-up rotation an earlier "Adjust → North up → Save" baked
                # into the old bytes is gone. Clear the recorded angle with them:
                # every surface that lines up with the stored preview — the Sky
                # map's footprint and tile, the share/wallpaper North-up turn —
                # reads that column, and a stale one would have them correcting
                # for a rotation that is no longer there.
                proj.set_stack_preview_north_up(run_id, 0.0)
                # ...and record the other way this render can stop being a plain
                # downscale of the canvas: Auto ends with a `geometry.crop` that
                # trims a mosaic's ragged border (`auto_crop_border`, on by
                # default), so the bytes we just wrote can be a *crop*. Recorded
                # from what the render actually did — the recipe's composed
                # bounds, checked against the shape the render came out — so a
                # crop the op declined (degenerate on the proxy) can't be
                # recorded as one. NULL for every un-cropped render, which is
                # what every consumer already assumes.
                proj.set_stack_preview_crop(
                    run_id, _rendered_preview_crop(proj.project_dir, run_id,
                                                   recipe, out.shape[:2]))
                # The preview is now the Auto recipe's tone-mapped result, but the
                # run's FITS stays linear (the recipe is stored separately and is
                # reversible). Mark the run so the parity surfaces — the one-sub-vs-
                # stack reveal and the Adjust stretch suggestion — self-hide instead
                # of comparing a raw STF sub / anchoring an asinh curve to this
                # recipe-toned thumbnail (they already do for a display-space export).
                proj.set_run_preview_display_space(run_id)
                # Stamp which colour-calibration (white-balance) path Auto actually
                # ran and on how many stars — star-based, the v0.107.9
                # background-neutral fallback, or a no-op — so the History Info panel
                # can tell the user whether their hands-off image was really
                # white-balanced. Read-only + best-effort (a nicety, never fatal).
                cc = merge_color_cal(render_ctx.notes_for(COLOR_CAL_OP))
                if cc is not None:
                    proj.set_meta(f"{AUTO_EDIT_COLORCAL_PREFIX}{run_id}",
                                  json.dumps(cc))
                # Measure the finished picture's residual sky-background colour
                # cast on the render we just produced and stamp it into the run's
                # provenance, so History can show whether this hands-off Auto
                # result landed neutral — and the owner gets a passive real-data
                # read on Auto's colour path across every walk-away run. Read-only
                # + best-effort (a measurement is a nicety, never fatal).
                try:
                    sky_cast = measure_sky_cast(out)
                    proj.set_meta(f"{AUTO_EDIT_SKYCAST_PREFIX}{run_id}",
                                  json.dumps(sky_cast))
                except Exception:  # noqa: BLE001 — the sky-cast read is a nicety
                    pass
                # And the same passive read for the *highlights*: ask the editor's
                # own "Hold back highlights" solver what it would offer on this
                # picture, and stamp the answer (or an explicit "nothing to
                # suggest") beside the cast. Changes no pixel and is never shown on
                # the image — it exists so the real-data-gated automatic
                # highlight-clip cue can eventually be decided from the owner's own
                # stacks rather than from a synthetic scene. Best-effort: it
                # measures on the run's cached proxy, so a failure here is a missed
                # data point, never a failed job.
                try:
                    blown = solve_highlight_protect(proj.project_dir, run, recipe)
                    proj.set_meta(
                        f"{AUTO_EDIT_HIGHLIGHT_PREFIX}{run_id}",
                        json.dumps({
                            "strength": (blown.strength if blown else None),
                            "flat_fraction": (blown.flat_fraction if blown else None),
                            "core_px": (blown.core_px if blown else None),
                        }))
                except Exception:  # noqa: BLE001 — the highlight read is a nicety
                    pass
        finally:
            proj.close()
        return len([o for o in recipe.ops if o.enabled])
    except Exception as exc:  # noqa: BLE001 — auto-edit is a non-critical nicety
        log.warning("Process-target auto-edit skipped for run %s: %s", run_id, exc)
        return None
