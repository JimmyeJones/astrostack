"""Job manager: a single background worker that serializes all heavy engine work.

Why one worker? The engine's QC/solve fan out to a ``ProcessPoolExecutor`` that
already saturates every core, and stacking holds full-canvas float buffers in
RAM. Running two such jobs at once would oversubscribe CPU and blow memory. So
every job (whether triggered by the watcher or the user) goes through one queue
consumed by one thread. That thread is also the only writer to each project's
SQLite, which keeps per-project DB access single-threaded.

Live job state is kept in memory (hot path for the SSE progress stream); state
transitions + throttled progress are persisted to a single global
``jobs.sqlite`` so history survives and interrupted jobs can be detected on
restart.
"""

from __future__ import annotations

import errno
import logging
import queue
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

JobFn = Callable[["Job"], dict[str, Any] | None]

_TERMINAL = {"done", "error", "cancelled", "interrupted"}
_PROGRESS_FLUSH_S = 1.5
#: A running job whose progress has not moved for this long is reported as
#: stuck (``JobManager.worker_status``). Generous on purpose: one phase of a
#: very big stack can take a long while between progress steps, and a false
#: "stuck" would only worry the owner.
STUCK_AFTER_S = 3 * 3600


def _utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_job_error(exc: BaseException) -> str | None:
    """Map a fatal job exception to a *stable canonical* ``error_kind`` string.

    The frontend translates a failed job into a plain-language sentence. It used
    to do so by string-matching the raw ``error`` text, which is brittle if an
    engine message is ever reworded. Classifying here — at the point the exception
    is caught, where the exception *type* and the full untruncated message are both
    available — gives the frontend a stable key to prefer (falling back to its own
    matcher on an older backend). Returns ``None`` for anything unrecognised, so
    the raw text is still shown verbatim and no information is hidden.

    The kinds mirror the frontend's known-fatal signatures:
    ``memory_budget`` (the OOM guard refused the stack before running),
    ``no_solved_frames`` (nothing accepted + plate-solved to stack),
    ``no_alignment`` (frames didn't overlap / solved to different fields),
    ``canvas_too_large`` (a mosaic's union canvas is over the size or area limit,
    almost always a few frames solved to the wrong place),
    ``no_reference_wcs`` (the reference frame isn't plate-solved),
    ``no_fits_in_folder`` (a Build-master job pointed at a folder with no FITS),
    ``disk_full`` (the disk — or the dataset's quota — ran out mid-write), and
    ``no_permission`` (the app's user may not read or write a file it needs).

    Two more kinds are never raised by a job body — :meth:`JobManager.
    _recover_interrupted` stamps them on the jobs a restart cut off:
    ``restarted`` (it was running) and ``not_started`` (it was still queued).
    """
    # Type-based first — reword-proof. The stacker refuses an over-budget canvas
    # by raising MemoryError (see stacker.py's memory guard).
    if isinstance(exc, MemoryError):
        return "memory_budget"
    # The two NAS failures a long job meets that are about the box, not the
    # picture. Read off ``errno`` rather than the text: the OS words them per
    # platform, and only a *real* errno is trusted — an ``OSError("disk is
    # full")`` raised by our own code carries none and stays unclassified.
    if isinstance(exc, OSError) and exc.errno is not None:
        if exc.errno in _DISK_FULL_ERRNOS:
            return "disk_full"
        if exc.errno in _NO_PERMISSION_ERRNOS:
            return "no_permission"
    return classify_error_message(str(exc))


# ENOSPC is a full pool; EDQUOT a TrueNAS dataset quota, which reads the same to
# the owner ("there's no room") and has the same cure.
_DISK_FULL_ERRNOS = frozenset(
    e for e in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if e is not None)
# EROFS belongs here, not with "full": a read-only mount is a permissions-shaped
# problem in the dataset/app setup, and freeing space would not fix it.
_NO_PERMISSION_ERRNOS = frozenset((errno.EACCES, errno.EPERM, errno.EROFS))

#: The opening words of the two notes a restart leaves on the jobs it cut off
#: (``JobManager._INTERRUPT_MSG`` / ``_NOT_STARTED_MSG``), lower-cased for
#: :func:`classify_error_message`. Pinned against the notes by a test.
_INTERRUPT_MSG_LEAD = "container restarted while this job was running"
_NOT_STARTED_MSG_LEAD = "the app restarted before this job started"


def classify_error_message(message: str) -> str | None:
    """The same classification from a raw message alone, with no exception.

    The walk-away auto-stack catches per target and keeps only ``str(exc)`` in
    the scan job's result (``webapp/pipeline.py``), so the *unattended* failures —
    the ones nobody was there to read — reach the UI as text with no exception
    behind them. They deserve the same stable keys, so the matching lives here and
    :func:`classify_job_error` adds only what the exception type can tell it.
    """
    msg = message.lower()
    # The restart notes first: the "was running" one advises rejecting bad
    # "plate-solve frames", so the matcher below would otherwise translate an
    # out-of-memory kill as "there are no plate-solved frames to stack yet".
    # A job recovered by an older build carries the text with no kind.
    if msg.startswith(_INTERRUPT_MSG_LEAD):
        return "restarted"
    if msg.startswith(_NOT_STARTED_MSG_LEAD):
        return "not_started"
    if "working memory" in msg:
        return "memory_budget"
    # The mosaic canvas guard (``seestack/stack/mosaic.py::compute_mosaic_canvas``)
    # refuses a canvas too big to stack, and both its messages blame "bad
    # plate-solves" — so it must be matched before the plate-solve phrase below,
    # which would otherwise tell the owner of a solved mosaic that nothing is
    # plate-solved yet.
    if "mosaic canvas would be" in msg:
        return "canvas_too_large"
    if ("plate-solve" in msg or "plate solved" in msg or "plate-solved" in msg):
        return "no_solved_frames"
    if ("no frames could be aligned" in msg or "no usable frames" in msg
            or "did not intersect the canvas" in msg
            or "produced no usable frames" in msg):
        return "no_alignment"
    if ("missing wcs" in msg or "wcs could not be parsed" in msg
            or "reference wcs" in msg):
        return "no_reference_wcs"
    # A calibration Build-master job pointed at an empty / wrong folder (a common
    # beginner mistake). Match the specific "no FITS files found" phrase, not
    # FileNotFoundError generally — other FileNotFoundErrors (missing target/run)
    # are internal and shouldn't be dressed up as a folder problem.
    if "no fits files found" in msg:
        return "no_fits_in_folder"
    # The unattended path keeps only ``str(exc)``, so match the OS's own strerror
    # wording — the exact phrases, never a loose "full"/"denied", which our own
    # messages could contain.
    if ("no space left on device" in msg or "disk quota exceeded" in msg
            or "[errno 28]" in msg):
        return "disk_full"
    if ("permission denied" in msg or "operation not permitted" in msg
            or "read-only file system" in msg):
        return "no_permission"
    return None


@dataclass
class Job:
    kind: str
    target: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: str = "queued"
    phase: str = ""
    done: int = 0
    total: int = 0
    detail: str = ""
    created_utc: str = field(default_factory=_utc)
    started_utc: str | None = None
    finished_utc: str | None = None
    error: str | None = None
    error_kind: str | None = None
    result: dict[str, Any] | None = None
    #: What an automatic drizzle this job chose will cost, once it has chosen —
    #: ``{"scale", "drizzle_seconds", "plain_seconds", "basis_runs",
    #: "same_engine"}`` (see :mod:`webapp.drizzletime`). The owner asked to be
    #: told the estimate and then left alone, and a running job's row is where
    #: he sees it.
    #:
    #: Deliberately **not** persisted to the jobs DB, so no migration and no new
    #: column: the note is only ever about a run that is still going, and a
    #: process that restarts mid-stack marks the job ``interrupted`` anyway, so a
    #: durable copy could only ever outlive the thing it describes. Active jobs
    #: are served from this in-memory map (see :meth:`JobManager.list`), which is
    #: exactly the note's lifetime.
    auto_drizzle: dict[str, Any] | None = None
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    _last_flush: float = field(default=0.0, repr=False)
    #: ``time.monotonic()`` when the worker started this job, and when its
    #: progress last moved — what ``JobManager.worker_status`` reports.
    _started_mono: float | None = field(default=None, repr=False)
    _progress_mono: float | None = field(default=None, repr=False)

    # ---- callbacks handed to the engine --------------------------------
    def cancel_requested(self) -> bool:
        return self._cancel.is_set()

    def set_progress(self, phase: str, done: int, total: int, detail: str = "") -> None:
        if (phase, done, total) != (self.phase, self.done, self.total):
            self._progress_mono = time.monotonic()
        self.phase = phase
        self.done = done
        self.total = total
        if detail:
            self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "target": self.target,
            "state": self.state, "phase": self.phase, "done": self.done,
            "total": self.total, "detail": self.detail,
            "created_utc": self.created_utc, "started_utc": self.started_utc,
            "finished_utc": self.finished_utc, "error": self.error,
            "error_kind": self.error_kind,
            "result": self.result,
            "auto_drizzle": self.auto_drizzle,
        }


class JobManager:
    def __init__(self, db_path: Path, *, max_history: int = 200) -> None:
        self.db_path = Path(db_path)
        self.max_history = max_history
        self._queue: queue.Queue[tuple[Job, JobFn]] = queue.Queue()
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        #: The job the worker is running right now (``None`` between jobs).
        self._current: Job | None = None
        self._init_db()
        self._recover_interrupted()

    # ---- lifecycle ------------------------------------------------------

    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._run, name="job-worker", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        # Unblock the worker if it's waiting on the queue.
        self._queue.put((None, None))  # type: ignore[arg-type]

    # ---- db -------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    target TEXT,
                    state TEXT NOT NULL,
                    phase TEXT, done INTEGER, total INTEGER, detail TEXT,
                    created_utc TEXT, started_utc TEXT, finished_utc TEXT,
                    error TEXT, result_json TEXT
                )
                """
            )
            # Additive migration: a DB created before v0.84.4 has no error_kind
            # column. Add it in place (never a reset) so old job history survives.
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
            if "error_kind" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN error_kind TEXT")

    _INTERRUPT_MSG = (
        "Container restarted while this job was running — likely an out-of-memory "
        "kill (very large mosaic stacks can exhaust RAM) or a manual redeploy. "
        "The job was not completed; re-queue it. If it's a big stack that keeps "
        "crashing, reject bad plate-solve frames or lower the frame count, and see "
        "the Logs page for the last lines before the restart."
    )

    _NOT_STARTED_MSG = (
        "The app restarted before this job started, so it never ran and nothing "
        "was changed. Run it again."
    )

    def _recover_interrupted(self) -> None:
        """Any job left running/queued when the process died is interrupted.

        We record an explanatory error so the user isn't left with a silent
        ``interrupted`` + ``error: null`` (a SIGKILL/OOM gives the worker no
        chance to write its own error). A running job almost certainly died to a
        crash; a merely-queued one just never started — and says so, because an
        orange "interrupted" with nothing under it (what a redeploy left on every
        queued job until v0.505.24) gives no hint that nothing happened and the
        job only needs running again. Each also gets a stable ``error_kind``
        (``restarted`` / ``not_started``), so the frontend translates it by kind
        rather than by matching the note's text.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET state='interrupted', finished_utc=?, error=?, "
                "error_kind='restarted' WHERE state='running'",
                (_utc(), self._INTERRUPT_MSG),
            )
            conn.execute(
                "UPDATE jobs SET state='interrupted', finished_utc=?, error=?, "
                "error_kind='not_started' WHERE state='queued'",
                (_utc(), self._NOT_STARTED_MSG),
            )

    def _persist(self, job: Job) -> None:
        # Persistence is best-effort — the in-memory job map is authoritative for
        # the live SSE stream and for ``get``/``list``'s active jobs; the DB is a
        # durable *history* mirror so state survives a restart. A DB write error
        # (disk full, or a lock outlasting the 5 s busy_timeout while request
        # threads also write) must therefore NEVER propagate: two of these calls
        # run in the single ``job-worker`` thread (before/after every job) and a
        # third fires on the 1.5 s progress flush, so an unguarded raise would
        # kill the worker and silently halt *all* job processing until a restart.
        # Swallow like the sibling DB helpers (``_evict_old`` / ``clear_history``).
        import json
        # Serialise the result *before* the DB write and guard it separately: a
        # non-JSON-serialisable result field (a stray numpy scalar / Path / set
        # from some future job body) raises TypeError/ValueError, which — inside
        # the DB try that only caught sqlite3.Error — would propagate out of this
        # method in the worker's finally and kill the single worker, exactly the
        # silent-halt the docstring above promises to prevent. The row is still
        # worth persisting for its state/error, so on a serialisation failure we
        # drop just the result and keep the row.
        try:
            result_json = json.dumps(job.result) if job.result is not None else None
        except (TypeError, ValueError) as exc:
            log.warning(
                "job result not JSON-serialisable for %s (%s): %s", job.id, job.kind, exc)
            result_json = None
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO jobs(id, kind, target, state, phase, done, total, detail,
                                     created_utc, started_utc, finished_utc, error,
                                     error_kind, result_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                        state=excluded.state, phase=excluded.phase, done=excluded.done,
                        total=excluded.total, detail=excluded.detail,
                        started_utc=excluded.started_utc, finished_utc=excluded.finished_utc,
                        error=excluded.error, error_kind=excluded.error_kind,
                        result_json=excluded.result_json
                    """,
                    (
                        job.id, job.kind, job.target, job.state, job.phase, job.done,
                        job.total, job.detail, job.created_utc, job.started_utc,
                        job.finished_utc, job.error, job.error_kind,
                        result_json,
                    ),
                )
        except sqlite3.Error as exc:  # noqa: BLE001 — persistence is best-effort
            log.warning("job persist failed for %s (%s): %s", job.id, job.kind, exc)

    # ---- submit / query -------------------------------------------------

    def submit(self, kind: str, fn: JobFn, *, target: str | None = None) -> Job:
        job = Job(kind=kind, target=target)
        with self._lock:
            self._jobs[job.id] = job
        self._persist(job)
        self._queue.put((job, fn))
        return job

    def submit_unless_queued(
        self, kind: str, fn: JobFn, *, target: str | None = None,
    ) -> tuple[Job, bool]:
        """Submit ``fn`` — unless a job of ``kind`` for ``target`` is still
        **queued**, in which case return that one: ``(job, already_queued)``.

        A queued job has read nothing yet, so a second identical submit would only
        repeat it (a second click on "Process target" queued a second whole-target
        stack — hours on a NAS). A *running* one does not count: it may have read
        its frames before the newest ones arrived, so a deliberate re-run after it
        is real work. The check and the enqueue share the lock the worker takes to
        flip ``queued`` → ``running``, so two racing submits cannot both slip in.
        """
        with self._lock:
            for j in self._jobs.values():
                if j.kind == kind and j.target == target and j.state == "queued":
                    return j, True
            job = Job(kind=kind, target=target)
            self._jobs[job.id] = job
        self._persist(job)
        self._queue.put((job, fn))
        return job, False

    def active(self) -> list[Job]:
        """Every non-terminal (queued/running) job, newest first.

        Active jobs always live in the in-memory map, so this needs no DB read —
        unlike ``list()``, which merges history and is bounded by ``limit``. Use
        this when the question is only about what is live right now.
        """
        with self._lock:
            live = [j for j in self._jobs.values() if j.state not in _TERMINAL]
        live.sort(key=lambda j: j.created_utc or "", reverse=True)
        return live

    def active_of_kind(self, kind: str) -> Job | None:
        """The first non-terminal (queued/running) job of ``kind``, or ``None``.

        Active jobs always live in the in-memory map, so this is a cheap way for
        an endpoint to avoid enqueuing a duplicate long-running batch job.
        """
        with self._lock:
            for j in self._jobs.values():
                if j.kind == kind and j.state not in _TERMINAL:
                    return j
        return None

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is not None:
            return job
        return self._load_from_db(job_id)

    def _load_from_db(self, job_id: str) -> Job | None:
        import json
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        job = Job(kind=row["kind"], target=row["target"], id=row["id"])
        job.state = row["state"]
        job.phase = row["phase"] or ""
        job.done = row["done"] or 0
        job.total = row["total"] or 0
        job.detail = row["detail"] or ""
        job.created_utc = row["created_utc"]
        job.started_utc = row["started_utc"]
        job.finished_utc = row["finished_utc"]
        job.error = row["error"]
        job.error_kind = row["error_kind"]
        job.result = json.loads(row["result_json"]) if row["result_json"] else None
        return job

    def list(self, limit: int = 100) -> list[Job]:
        """Active jobs (in-memory) first, then recent history from the DB.

        Active (non-terminal) jobs are **never** truncated away: they lead the
        result and ``limit`` only bounds the *history* that fills the remaining
        slots. A single serial worker can have many queued jobs plus one running
        one whose ``created_utc`` is older than ``limit`` newer jobs — sorting the
        merged list by ``created_utc`` and truncating (the previous behaviour)
        dropped that running job out of the response entirely, so ``GET
        /api/jobs`` couldn't show or offer to cancel the job actually executing.
        """
        import json
        with self._lock:
            live = list(self._jobs.values())
        live_ids = {j.id for j in live}
        active = [j for j in live if j.state not in _TERMINAL]
        # Terminal in-memory jobs count as history (they're also persisted, but
        # the in-memory copy is authoritative — dedup the DB row against it).
        history: list[Job] = [j for j in live if j.state in _TERMINAL]
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_utc DESC LIMIT ?", (limit,)
            ).fetchall()
        for row in rows:
            if row["id"] in live_ids:
                continue
            job = Job(kind=row["kind"], target=row["target"], id=row["id"])
            job.state, job.phase = row["state"], row["phase"] or ""
            job.done, job.total = row["done"] or 0, row["total"] or 0
            job.detail = row["detail"] or ""
            job.created_utc, job.started_utc = row["created_utc"], row["started_utc"]
            job.finished_utc, job.error = row["finished_utc"], row["error"]
            job.error_kind = row["error_kind"]
            job.result = json.loads(row["result_json"]) if row["result_json"] else None
            history.append(job)
        active.sort(key=lambda j: j.created_utc or "", reverse=True)
        history.sort(key=lambda j: j.created_utc or "", reverse=True)
        remaining = max(limit - len(active), 0)
        return active + history[:remaining]

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state in _TERMINAL:
                return False
            job._cancel.set()
            # Read + transition ``job.state`` under the lock so this can't race the
            # worker flipping ``queued``→``running`` in ``_run`` (which takes the
            # same lock for that transition). Without it, a cancel landing in the
            # window after the worker's "am I cancelled?" check but before it set
            # ``running`` would still see ``queued``, mark the job cancelled, and
            # then the worker would run the body anyway — telling the user a job was
            # cancelled while a master/PNG was actually produced. Holding the lock
            # makes exactly one side win: if the worker already claimed it we fall
            # through here and only set the ``_cancel`` event (a cancel-aware body
            # honours it; a non-cancel-aware one finishes — its work is real).
            was_queued = job.state == "queued"
            if was_queued:
                # Not yet picked up — mark cancelled immediately.
                job.state = "cancelled"
                job.finished_utc = _utc()
        # Persist outside the lock (DB I/O): the worker will observe ``cancelled``
        # and skip the body, so nothing else touches this job.
        if was_queued:
            self._persist(job)
        return True

    def maybe_flush(self, job: Job) -> None:
        """Throttled progress persistence — called by the engine progress cb."""
        now = time.monotonic()
        if now - job._last_flush >= _PROGRESS_FLUSH_S:
            job._last_flush = now
            self._persist(job)

    def worker_status(self, now: float | None = None) -> dict[str, Any]:
        """Is the single job worker alive, and is the job it runs moving?

        ``current`` is ``None`` between jobs; otherwise it gives how long the
        job has run and how long since its progress last moved, both in
        seconds, and ``stuck`` once that is :data:`STUCK_AFTER_S` or more (full
        audit 2026-11-26, backend.md finding 13). ``/api/system`` serves it."""
        now = time.monotonic() if now is None else now
        alive = bool(self._worker and self._worker.is_alive()) and not self._stop.is_set()
        job = self._current
        current = None
        if job is not None and job._started_mono is not None:
            since = now - (job._progress_mono or job._started_mono)
            current = {
                "id": job.id, "kind": job.kind, "target": job.target,
                "running_s": round(now - job._started_mono),
                "since_progress_s": round(since),
                "stuck": since >= STUCK_AFTER_S,
            }
        return {"alive": alive, "current": current}

    # ---- worker loop ----------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            job, fn = self._queue.get()
            if job is None:  # stop sentinel
                break
            # Claim the job under the lock: check "cancelled while queued" and flip
            # to "running" atomically w.r.t. ``cancel`` (which takes the same lock
            # to read+transition ``job.state``). This closes the queued-cancel race
            # — a cancel can no longer slip between this check and the flip and
            # leave a job both marked ``cancelled`` and run to completion. Compute
            # ``started_utc`` *before* flipping the state so the whole decision is
            # made while the state is still observably ``queued``.
            with self._lock:
                if job.state == "cancelled":  # cancelled while queued
                    continue
                job.started_utc = _utc()
                job._started_mono = job._progress_mono = time.monotonic()
                job.state = "running"
                self._current = job
            self._persist(job)
            try:
                result = fn(job)
                completed = result or job.result
                # A cancel-aware job that honored the cancel produced no finished
                # work, and must be marked 'cancelled' — it can signal that two
                # ways: (1) by returning nothing (`not completed`), or (2) by
                # returning an explicit cancellation sentinel. `run_stack` returns
                # a StackResult(cancelled=True) with no output on cancel, which
                # `_stack_target` surfaces as a top-level `{"cancelled": True,
                # "run_id": None, ...}` — a *truthy* dict, so `not completed`
                # alone would misclassify that cancelled stack as a successful
                # 'done' run with no openable output. But a job that isn't
                # cancel-aware runs to completion and returns its (non-cancelled)
                # result even after a late cancel; that work is already done, so
                # keep the result and mark it done rather than making the user
                # redo a finished stack.
                engine_cancelled = isinstance(result, dict) and result.get("cancelled") is True
                if job.cancel_requested() and (not completed or engine_cancelled):
                    job.state = "cancelled"
                    job.result = result or job.result
                else:
                    job.state = "done"
                    job.result = result or job.result
            except Exception as exc:  # noqa: BLE001
                log.exception("job %s (%s) failed", job.id, job.kind)
                job.state = "error"
                job.error = f"{type(exc).__name__}: {exc}"
                job.error_kind = classify_job_error(exc)
            except BaseException as exc:
                # ``SystemExit`` / ``KeyboardInterrupt`` / a ``BaseException``
                # subclass from a library. Uncaught, it ended this thread with the
                # job left ``running`` and every later job ``queued`` for ever,
                # while /api/health stayed green (full audit 2026-11-26,
                # backend.md finding 13). Only a real stop re-raises.
                if self._stop.is_set():
                    job.state = "interrupted"
                    job.error = "The app was shutting down while this job ran."
                    raise
                log.error("job %s (%s) ended abruptly: %r", job.id, job.kind, exc)
                job.state = "error"
                job.error = (f"This job stopped unexpectedly ({type(exc).__name__}). "
                             "It was ended so the jobs after it could run; "
                             "you can start it again.")
                job.error_kind = None
            finally:
                job.finished_utc = _utc()
                with self._lock:
                    self._current = None
                self._persist(job)
                self._evict_old()

    def clear_history(self) -> int:
        """Delete all finished jobs (DB + memory); keep running/queued. Returns
        how many were removed."""
        with self._lock:
            removed = [jid for jid, j in self._jobs.items() if j.state in _TERMINAL]
            for jid in removed:
                self._jobs.pop(jid, None)
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    f"DELETE FROM jobs WHERE state IN ({','.join('?' * len(_TERMINAL))})",
                    tuple(_TERMINAL),
                )
                return cur.rowcount if cur.rowcount and cur.rowcount > 0 else len(removed)
        except sqlite3.Error as exc:  # noqa: BLE001
            log.warning("clear job history failed: %s", exc)
            return len(removed)

    def _evict_old(self) -> None:
        """Drop old finished jobs from the in-memory map AND prune the DB so
        jobs.sqlite doesn't grow without bound on a long-running watcher."""
        with self._lock:
            finished = [j for j in self._jobs.values() if j.state in _TERMINAL]
            if len(finished) > self.max_history:
                finished.sort(key=lambda j: j.finished_utc or "")
                for j in finished[: len(finished) - self.max_history]:
                    self._jobs.pop(j.id, None)
        # Keep at most ~10× the in-memory cap on disk (history for the UI).
        keep = max(self.max_history * 10, 50)
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM jobs WHERE id NOT IN "
                    "(SELECT id FROM jobs ORDER BY COALESCE(created_utc,'') DESC LIMIT ?)",
                    (keep,),
                )
        except sqlite3.Error as exc:  # noqa: BLE001 — pruning is best-effort
            log.warning("jobs DB prune failed: %s", exc)
