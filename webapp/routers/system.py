"""System info + health check."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from seestack.stack.stacker import resolve_stack_memory_budget
from webapp import deps, pipeline

router = APIRouter(tags=["system"])


def _first_solvable_frame(lib) -> tuple[str, str] | None:
    """Return (target_safe, fits_path) of the first frame we could solve, or None."""
    from seestack.io.project import Project, readable_frame_path

    for t in lib.list_targets():
        proj = None
        try:
            proj = Project.open(lib.target_dir(t))
            for f in proj.iter_frames():
                path = readable_frame_path(f)
                if path:
                    return t.safe_name, path
        except Exception:  # noqa: BLE001 — skip broken projects
            pass
        finally:
            if proj is not None:
                proj.close()
    return None


@router.post("/api/system/astap-test")
async def astap_test(request: Request) -> dict:
    """Actually run ASTAP on a real frame from the library — the only test that
    confirms the binary + star database + a solve all work end-to-end."""
    settings = deps.get_settings(request)

    def work() -> dict:
        from seestack.solve.runner import solve_one

        lib = deps.open_library(request)
        try:
            found = _first_solvable_frame(lib)
        finally:
            lib.close()
        if found is None:
            return {"ok": False, "detail": "No ingested frames to test on. Scan some data first."}
        safe, path = found
        t0 = time.monotonic()
        res = solve_one(0, path, astap_path=settings.astap_path,
                        fov_deg=settings.astap_fov_deg, timeout_s=min(settings.astap_timeout_s, 45.0))
        elapsed = time.monotonic() - t0
        return {
            "ok": res.solved,
            "target": safe,
            "frame": Path(path).name,
            "solved": res.solved,
            "ra_deg": res.ra_center_deg,
            "dec_deg": res.dec_center_deg,
            "elapsed_s": round(elapsed, 1),
            "detail": None if res.solved else (res.error or "solve failed"),
        }

    return await run_in_threadpool(work)


def _astap_info(settings) -> dict:  # noqa: ANN001
    """Report ASTAP availability *and* whether it can actually solve.

    A common failure mode is "binary found but no star database" — every solve
    then fails. We surface the database directory + ``.290`` count and a short
    self-test so the cause is obvious from the Settings page.
    """
    try:
        import subprocess

        from seestack.solve.astap import astap_path_problem, find_astap, find_star_db_dir

        path = find_astap(settings.astap_path)
        if path is None:
            return {
                "found": False, "path": None, "star_db_found": False,
                "star_db_dir": None, "star_db_count": 0,
                "hint": (astap_path_problem(settings.astap_path)
                         or ("The plate-solver (ASTAP) wasn't found. It normally comes "
                             "with the app; if the ASTAP path box in Settings → Plate solving "
                             "has something in it, clear it, and if you installed ASTAP "
                             "yourself, put where it is in that box.")),
            }

        db_dir = find_star_db_dir(path)
        db_count = (
            len(list(db_dir.glob("*.290"))) + len(list(db_dir.glob("*.1476")))
            if db_dir else 0
        )
        info = {
            "found": True,
            "path": str(path),
            "star_db_found": db_count > 0,
            "star_db_dir": str(db_dir) if db_dir else None,
            "star_db_count": db_count,
        }
        # Quick "does it even run" probe (does not solve a frame).
        try:
            proc = subprocess.run(  # noqa: S603
                [str(path), "-h"], capture_output=True, text=True, timeout=15, check=False,
                # The help text is only scanned for a "version" line and is not
                # guaranteed to be UTF-8. A strict decode raised on one Latin-1
                # byte *after* ASTAP had run, and the handler below then reported
                # a working binary as "can't be started" (same class as
                # ``ASTAPSolver._run_astap``, v0.506.17).
                encoding="utf-8", errors="replace",
            )
            out = (proc.stdout + proc.stderr)
            ver = next((ln for ln in out.splitlines() if "version" in ln.lower()), "")
            info["runs"] = True
            info["version"] = ver.strip()[:120] or None
        except Exception as exc:  # noqa: BLE001
            info["runs"] = False
            info["error"] = f"ASTAP failed to run: {exc}"
        if db_count == 0:
            info["hint"] = (
                "ASTAP is installed but no star database (*.290 or *.1476) was found next "
                "to it — every solve will fail. Add one (e.g. d05) to "
                f"{path.parent} or set SEESTACK_ASTAP_DATA."
            )
        if info["runs"] is False:
            # More fundamental than a missing database: nothing can run at all.
            info["hint"] = (
                "ASTAP is there but can't be started — check the file is executable "
                "(and not on a noexec mount) and built for this machine."
            )
        return info
    except Exception as exc:  # noqa: BLE001
        return {"found": False, "path": None, "error": str(exc)}


def _folder_status(path: Path) -> dict:
    """Existence + writability of a resolved data folder.

    ``ensure_dirs()`` creates the incoming/library folders at boot, so in a
    healthy install both exist and are writable and the UI shows nothing. But on
    a TrueNAS/Docker box a watched folder can be a mount that later vanishes or
    goes read-only (an unmounted dataset, a typo'd custom path, a read-only
    share) — then "Scan incoming" silently finds nothing and a stack can't write
    its output, with no cue as to why. Reporting the *current* state lets the
    Dashboard warn upfront. Cheap and defensive: never raises.
    """
    try:
        exists = path.is_dir()
    except OSError:
        exists = False
    writable = False
    if exists:
        try:
            writable = os.access(path, os.W_OK)
        except OSError:
            writable = False
    return {"path": str(path), "exists": exists, "writable": writable}


def _memory_info(setting_gb: float | None = None) -> dict:
    """Total + currently-available RAM in GB (Linux /proc/meminfo), so the UI can
    warn when the stack memory budget is set higher than the box can back — plus
    the budget one stack is **actually** priced against and where that number
    comes from (``stack_budget_gb`` / ``stack_budget_source``, the engine's own
    :func:`~seestack.stack.stacker.resolve_stack_memory_budget`).

    The budget is served rather than re-derived in the browser because the
    precedence has three steps and the page was getting the top one wrong: with
    ``ASTROSTACK_MAX_STACK_GB`` set, the Settings field is ignored, and the
    "budget is higher than this machine's RAM" advisory was firing on a number
    the run would never read.

    The two RAM fields are absent when meminfo can't be read (non-Linux /
    restricted container); the two budget fields are always present, because the
    engine always has an answer — it falls back to a fixed default.
    """
    out: dict = {}
    fields: dict[str, int] = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    fields[key] = int(rest.split()[0]) * 1024  # kB → bytes
                    if len(fields) == 2:
                        break
    except (OSError, ValueError):
        fields = {}
    if "MemTotal" in fields:
        out["total_gb"] = round(fields["MemTotal"] / 1e9, 1)
    if "MemAvailable" in fields:
        out["available_gb"] = round(fields["MemAvailable"] / 1e9, 1)
    budget = resolve_stack_memory_budget(setting_gb)
    out["stack_budget_gb"] = round(budget.bytes / 1e9, 1)
    out["stack_budget_source"] = budget.source
    return out


def _gpu_available() -> bool:
    try:
        from seestack.core.xp import GPU_AVAILABLE

        return bool(GPU_AVAILABLE)
    except Exception:  # noqa: BLE001
        return False


class ReprocessAllBody(BaseModel):
    # When True, skip targets whose most recent genuine stack was already produced
    # by the current app version — reprocess only what an upgrade would change,
    # not the whole library. Defaults False so the endpoint's existing behaviour
    # (restack everything) is unchanged for any caller that omits it.
    stale_only: bool = False
    # When True, re-run QC / plate-solve / auto-grade over each target's existing
    # frames *before* restacking it, so the reprocess also picks up QC/solve/grading
    # improvements — not just the stacker's. Much slower (a full rescan), so it's an
    # explicit opt-in; defaults False (plain restack) to keep existing callers'
    # behaviour unchanged.
    deep_rescan: bool = False
    # When True, chain the one-click Auto recipe onto each restacked run so the
    # reprocess yields finished *pictures* (a saved editor recipe + re-rendered
    # thumbnail), not flat linear masters. Only touches the new runs' own recipe;
    # off by default (it seeds an editor recipe on many runs at once).
    auto_edit: bool = False
    # When True, restack only the targets holding accepted-and-solved subs their
    # own picture does not contain — the "Bring my pictures up to date" scope.
    # ("Does not contain" is wider than "shot since": see
    # ``webapp.routers.newsubs.new_light_since_picture``.)
    # Orthogonal to ``stale_only`` (which asks whether the *engine*
    # changed, not whether the *light* did); passing both intersects them, which
    # is the natural reading. Defaults False so every existing caller is
    # unchanged.
    new_light_only: bool = False


@router.post("/api/reprocess-all")
def reprocess_all(request: Request, body: ReprocessAllBody | None = None) -> dict[str, Any]:
    """Restack every target with the current engine (owner-requested maintenance
    action). Non-destructive: each restack is a new run alongside the old one,
    run serially so the memory-bounded stack hot path is never oversubscribed.

    With ``stale_only`` set, targets already stacked on the current version are
    skipped, so an upgrade reprocesses only the images that would actually change.
    With ``new_light_only`` set, only targets whose picture is missing subs they
    already hold accepted and solved are restacked — the same set the Dashboard's
    "you've shot more of these" note names, and the smallest catch-up the endpoint
    can do.
    With ``deep_rescan`` set, each target's frames are re-QC'd / re-solved /
    re-graded before its restack (slower; picks up QC/solve/grading improvements
    too, not just the stacker's). With ``auto_edit`` set, the one-click Auto recipe
    is chained onto each restacked run so the batch produces finished pictures, not
    flat linear masters.

    Idempotent-ish: if a reprocess-all batch is already queued/running, return
    that job instead of enqueuing a duplicate.
    """
    settings = deps.get_settings(request)
    # A restack writes into, and archives runs inside, each target folder —
    # on the unsafe nested layout those are the raw folders (§10).
    deps.refuse_on_unsafe_layout(settings)
    jm = deps.get_job_manager(request)
    existing = jm.active_of_kind("reprocess_all")
    if existing is not None:
        return {"job_id": existing.id, "already_running": True}
    stale_only = bool(body.stale_only) if body is not None else False
    deep_rescan = bool(body.deep_rescan) if body is not None else False
    auto_edit = bool(body.auto_edit) if body is not None else False
    new_light_only = bool(body.new_light_only) if body is not None else False
    job = pipeline.submit_reprocess_all(settings, jm, stale_only=stale_only,
                                        deep_rescan=deep_rescan, auto_edit=auto_edit,
                                        new_light_only=new_light_only)
    return {"job_id": job.id, "already_running": False}


@router.get("/api/reprocess-status")
def reprocess_status(request: Request) -> dict[str, Any]:
    """How many targets' current images were made by an older engine version than
    the running build — so the UI can *proactively* nudge the user to reprocess
    after an in-place upgrade instead of hoping they remember to. Read-only.

    Returns ``{current_version, outdated, up_to_date, total_targets,
    finished_pictures, finished_pictures_stale_only}``; ``outdated``
    counts only targets that already have a genuine stack on a different version
    (a never-stacked target is neither), i.e. exactly the images a reprocess would
    change. The ``finished_pictures*`` counts say how many targets currently
    *display* a finished (edited) picture that a restack without "also auto-edit"
    would replace with a flat linear stack — so the confirm dialog can name that
    consequence instead of letting the wall change silently. FastAPI runs this
    sync endpoint in a threadpool, so the per-target SQLite reads don't block the
    event loop.
    """
    from seestack.io.library import Library

    settings = deps.get_settings(request)
    lib = Library.open_or_create(settings.resolved_library_root)
    try:
        return pipeline.reprocess_status(lib)
    finally:
        lib.close()


@router.get("/api/auto-cast-summary")
def auto_cast_summary(request: Request) -> dict[str, Any]:
    """Library-wide "does Auto land the background neutral?" read-out.

    Aggregates the finished sky-background cast every unattended auto-edit stamps
    into its run's provenance (``editor_auto_skycast:{run_id}``) into one honest
    real-data answer: of the auto-edited runs, how many landed neutral vs carried
    a residual colour cast, which tints, and the median per-channel deviation from
    grey. This turns the per-run passive signal into a distribution the owner (and a
    future agent deciding whether to touch Auto's most-used colour path) can read,
    instead of a synthetic guess. Read-only; empty (zeros) until auto-edited runs
    accrue. FastAPI runs this sync endpoint in a threadpool, so the per-target
    SQLite reads don't block the event loop.

    Returns ``{measured, neutral, cast, by_cast, median_deviation}``.
    """
    from seestack.io.library import Library

    settings = deps.get_settings(request)
    lib = Library.open_or_create(settings.resolved_library_root)
    try:
        return pipeline.auto_cast_summary(lib)
    finally:
        lib.close()


@router.get("/api/auto-highlight-summary")
def auto_highlight_summary(request: Request) -> dict[str, Any]:
    """Library-wide "how often does Auto leave a blown-out core?" read-out.

    The sibling of ``/api/auto-cast-summary``, over the highlight measurement
    every unattended auto-edit stamps into its run's provenance
    (``editor_auto_highlight:{run_id}``): of the auto-edited runs, how many came
    out with a bright core the "Hold back highlights" knob could reopen, at what
    strength, and how washed-out the worst one was. Read-only, and empty (zeros)
    until auto-edited runs accrue. FastAPI runs this sync endpoint in a
    threadpool, so the per-target SQLite reads don't block the event loop.

    Returns ``{measured, blown, median_strength, median_flat_fraction,
    max_flat_fraction}``.
    """
    from seestack.io.library import Library

    settings = deps.get_settings(request)
    lib = Library.open_or_create(settings.resolved_library_root)
    try:
        return pipeline.auto_highlight_summary(lib)
    finally:
        lib.close()


@router.get("/api/health")
async def health() -> dict:
    """Liveness probe. Deliberately trivial — no subprocess, no disk, no locks.

    This is what Docker's HEALTHCHECK hits. It must answer *instantly* even when
    the job worker is pinning every core on a long stack; anything heavier here
    (e.g. shelling out to ASTAP, which is slow under load) can blow the probe's
    timeout, get the container restarted mid-stack, and leave jobs "interrupted".
    Rich status (ASTAP, disk, GPU) lives on ``/api/system`` instead.

    It also says which build answered, and that is the point rather than a
    decoration. This is the **only** path `_AUTH_OPEN_PATHS` leaves open, so on
    an install with a password set it is the one thing an unattended reader — a
    deploy script, a health dashboard, the owner's own on-NAS observer — can ask
    without a credential. Without it the running version can only be *inferred*
    from the newest `stack_runs.engine_version`, which is as stale as the last
    stack: the observer spent its whole life reading a checked-out tree that had
    never run here and could not have noticed
    (https://github.com/JimmyeJones/astrostack/issues/1015). A reading taken
    against the wrong code is silently wrong, and one field turns that confound
    into a check anybody can make in one request.

    Same key and same value as ``/api/system``'s ``version``, so the two can
    never give one number two names; adding a field breaks no caller (§9), and
    the probe stays a dict literal plus a ``sys.modules`` lookup. Nothing here
    is a secret: every release of this app is a public, tagged commit.
    """
    return {"ok": True, "version": __import__("webapp").__version__}


@router.get("/api/system")
def system(request: Request) -> dict:
    settings = deps.get_settings(request)
    astap = _astap_info(settings)
    disk = {}
    try:
        usage = shutil.disk_usage(settings.data_root)
        disk = {
            "total_gb": round(usage.total / 1e9, 1),
            "used_gb": round(usage.used / 1e9, 1),
            "free_gb": round(usage.free / 1e9, 1),
            # Additive, and the one the UI now renders: the three *_gb fields
            # above are decimal (1e9), while every other size the app prints —
            # the Storage page's breakdown, its "N more nights" headroom note,
            # and `df -h` — is binary (1024³). Serving the raw byte count lets
            # one client-side formatter decide, so two figures for the same free
            # disk can't disagree by 7 % on one screen. The old fields stay for
            # any older frontend or script reading them.
            "free_bytes": int(usage.free),
            "total_bytes": int(usage.total),
        }
    except OSError:
        pass
    return {
        "version": __import__("webapp").__version__,
        "data_root": settings.data_root,
        "cpu_count": os.cpu_count(),
        "cpu_workers": settings.cpu_workers,
        "gpu_available": _gpu_available(),
        "astap": astap,
        "disk": disk,
        "memory": _memory_info(settings.max_stack_memory_gb),
        "folders": {
            "incoming": _folder_status(settings.resolved_incoming_dir),
            "library": _folder_status(settings.resolved_library_root),
            # Additive: the unsafe nested layout's plain sentence, or null.
            # While set, deletes, merges, clears and the scan are refused.
            "layout_conflict": settings.layout_conflict(),
        },
        "watcher_enabled": settings.watcher_enabled,
        # Additive: is the single job worker alive, and is its job moving?
        # (``JobManager.worker_status``; backend.md finding 13.)
        "worker": deps.get_job_manager(request).worker_status(),
    }
