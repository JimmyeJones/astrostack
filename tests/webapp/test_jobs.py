"""JobManager: serialization, progress, cancel, persistence, restart recovery."""

from __future__ import annotations

import threading
import time

import pytest

from webapp.jobs import Job, JobManager


def _wait(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_evict_old_prunes_jobs_db(tmp_path):
    import sqlite3

    jm = JobManager(tmp_path / "jobs.sqlite", max_history=3)  # disk keep = max(30, 50) = 50
    for i in range(70):
        job = Job(kind="t", state="done")
        job.created_utc = f"{i:04d}"
        job.finished_utc = f"{i:04d}"
        jm._persist(job)
    jm._evict_old()
    with sqlite3.connect(jm.db_path) as conn:
        n = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert n == 50  # pruned to the on-disk cap, not unbounded


def test_clear_history_removes_finished_only(tmp_path):
    import sqlite3

    jm = JobManager(tmp_path / "jobs.sqlite")
    for i in range(5):
        job = Job(kind="t", state="done")
        job.created_utc = job.finished_utc = f"{i:04d}"
        jm._persist(job)
    running = Job(kind="t", state="running")
    jm._persist(running)

    removed = jm.clear_history()
    assert removed == 5
    with sqlite3.connect(jm.db_path) as conn:
        states = [r[0] for r in conn.execute("SELECT state FROM jobs")]
    assert states == ["running"]  # only the in-flight job survives


def test_list_never_truncates_active_jobs(tmp_path):
    """Regression: the currently-running job must stay visible in ``list`` even
    when more than ``limit`` newer jobs exist.

    A single serial worker holds many queued jobs plus one running one whose
    ``created_utc`` predates them. The old ``list`` merged live + history, sorted
    by ``created_utc DESC`` and truncated to ``limit`` — so the old running job
    fell off the end and ``GET /api/jobs`` couldn't show or cancel the job that
    was actually executing. Active jobs are now guaranteed present.
    """
    jm = JobManager(tmp_path / "jobs.sqlite")

    # A pipeline that started before everything else (oldest created_utc).
    running = Job(kind="pipeline", state="running")
    running.created_utc = running.started_utc = "0000"
    jm._jobs[running.id] = running  # active jobs live in the in-memory map
    jm._persist(running)

    # A queue of newer jobs, all created after it and well past a limit=5 window.
    for i in range(1, 21):
        q = Job(kind="editor_png", state="queued")
        q.created_utc = f"{i:04d}"
        jm._jobs[q.id] = q
        jm._persist(q)

    listed = jm.list(limit=5)
    ids = {j.id for j in listed}
    # The running job is present despite 20 newer jobs and a limit of 5.
    assert running.id in ids
    running_out = next(j for j in listed if j.id == running.id)
    assert running_out.state == "running"
    # All active jobs are surfaced (21 total: 1 running + 20 queued); history
    # only fills the *remaining* slots, so a large active queue is never hidden.
    assert len(listed) == 21
    assert all(j.state in ("running", "queued") for j in listed)


def test_list_history_still_bounded_by_limit(tmp_path):
    """With no active jobs, ``list`` still returns at most ``limit`` history rows
    (newest first) — the limit bounds history exactly as before."""
    jm = JobManager(tmp_path / "jobs.sqlite")
    for i in range(20):
        j = Job(kind="t", state="done")
        j.created_utc = j.finished_utc = f"{i:04d}"
        jm._persist(j)
    listed = jm.list(limit=5)
    assert len(listed) == 5
    # Newest five (created 0015..0019), most-recent first.
    assert [j.created_utc for j in listed] == ["0019", "0018", "0017", "0016", "0015"]


def test_runs_and_records_result(tmp_path):
    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        def body(job: Job):
            job.set_progress("work", 1, 1)
            return {"answer": 42}

        job = jm.submit("test", body)
        assert _wait(lambda: jm.get(job.id).state == "done")
        assert jm.get(job.id).result == {"answer": 42}
    finally:
        jm.stop()


def test_jobs_serialize_one_at_a_time(tmp_path):
    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        active = 0
        max_active = 0
        lock = threading.Lock()

        def body(job: Job):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.1)
            with lock:
                active -= 1

        jobs = [jm.submit("test", body) for _ in range(4)]
        assert _wait(lambda: all(jm.get(j.id).state == "done" for j in jobs), timeout=10)
        assert max_active == 1, "jobs must not run concurrently"
    finally:
        jm.stop()


def test_cancel_queued_job(tmp_path):
    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        release = threading.Event()

        def slow(job: Job):
            release.wait(2.0)

        running = jm.submit("test", slow)
        queued = jm.submit("test", slow)
        assert _wait(lambda: jm.get(running.id).state == "running")
        # Cancel the one still queued.
        assert jm.cancel(queued.id) is True
        assert jm.get(queued.id).state == "cancelled"
        release.set()
    finally:
        jm.stop()


def test_error_is_captured(tmp_path):
    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        def boom(job: Job):
            raise ValueError("nope")

        job = jm.submit("test", boom)
        assert _wait(lambda: jm.get(job.id).state == "error")
        assert "nope" in jm.get(job.id).error
        # An unrecognised failure carries no canonical kind (frontend shows raw text).
        assert jm.get(job.id).error_kind is None
    finally:
        jm.stop()


def test_persist_swallows_db_write_errors(tmp_path):
    """A failing DB write in _persist must not propagate (it runs in the single
    worker thread; an unguarded raise would kill it and halt all jobs)."""
    import sqlite3

    jm = JobManager(tmp_path / "jobs.sqlite")

    def boom():
        raise sqlite3.OperationalError("database or disk is full")

    jm._connect = boom  # simulate a full/locked DB on the persist write
    # Before the fix this raised sqlite3.OperationalError; now it's swallowed.
    jm._persist(Job(kind="t", state="running"))


def test_worker_survives_a_persistent_db_write_failure(tmp_path):
    """If the jobs DB becomes unwritable (disk full / prolonged lock), the
    single job-worker thread must keep draining the queue rather than dying and
    silently stalling every subsequent job until a process restart."""
    import sqlite3

    from webapp.jobs import _TERMINAL

    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        def boom(*_a, **_k):
            raise sqlite3.OperationalError("database or disk is full")

        # Every DB touch now fails, as under a full disk. _persist is called in
        # submit() and twice in the worker loop per job; the fix keeps all of
        # them best-effort so the job still runs to completion in memory.
        jm._connect = boom
        j1 = jm.submit("test", lambda job: {"n": 1})
        j2 = jm.submit("test", lambda job: {"n": 2})
        # Both must finish — if the worker died persisting j1, j2 would hang.
        assert _wait(lambda: jm.get(j1.id).state in _TERMINAL
                     and jm.get(j2.id).state in _TERMINAL)
        assert jm.get(j1.id).state == "done"
        assert jm.get(j2.id).state == "done"
        assert jm.get(j1.id).result == {"n": 1}
        assert jm._worker is not None and jm._worker.is_alive()
    finally:
        jm.stop()


def test_classify_job_error_maps_known_signatures():
    from webapp.jobs import classify_job_error

    # Type-based (reword-proof) for the OOM guard.
    assert classify_job_error(MemoryError("stack canvas needs ~7 GB")) == "memory_budget"
    # ...or by message when raised as a plain exception carrying "working memory".
    assert classify_job_error(
        RuntimeError("needs 7 GB of working memory")) == "memory_budget"
    assert classify_job_error(
        ValueError("no accepted, plate-solved frames to stack")) == "no_solved_frames"
    assert classify_job_error(
        ValueError("no frames could be aligned")) == "no_alignment"
    assert classify_job_error(
        ValueError("drizzle: no usable frames")) == "no_alignment"
    assert classify_job_error(
        ValueError("reference frame is missing WCS or dimensions")) == "no_reference_wcs"
    # A Build-master job pointed at an empty/wrong folder.
    assert classify_job_error(
        FileNotFoundError("No FITS files found in /mnt/darks")) == "no_fits_in_folder"
    # But an *internal* FileNotFoundError (missing target/run) is not dressed up
    # as a folder problem.
    assert classify_job_error(FileNotFoundError("no target 'M31'")) is None
    # Anything unrecognised stays None so the raw text is shown verbatim.
    assert classify_job_error(OSError("disk is full")) is None


def test_classify_job_error_reads_a_too_big_mosaic_canvas_as_itself():
    """The mosaic canvas guard's refusal is ``canvas_too_large``, not "nothing
    is plate-solved yet".

    Both of ``compute_mosaic_canvas``'s refusals blame "bad plate-solve(s)", and
    the plate-solve phrase used to win: the owner of a fully solved mosaic whose
    canvas a few wrong solves had stretched was told to run plate-solve first —
    on the Jobs page, the Target page's stack-failed note and the Dashboard.
    Driven by the engine's own messages so a reword is caught here, not by him.
    """
    pytest.importorskip("astropy")
    from seestack.io.project import FrameRow
    from seestack.stack.mosaic import compute_mosaic_canvas
    from tests.synth import make_synth_wcs_text
    from webapp.jobs import classify_error_message, classify_job_error

    def frame(ra: float, dec: float) -> FrameRow:
        return FrameRow(
            id=None, source_path=f"{ra}_{dec}.fit", width_px=480, height_px=320,
            bayer_pattern="RGGB", ra_center_deg=ra, dec_center_deg=dec,
            pixscale_arcsec=5.0,
            wcs_json=make_synth_wcs_text(
                width=480, height=320, ra_center_deg=ra, dec_center_deg=dec,
                pixscale_arcsec=5.0),
        )

    # Two pointings ~5° apart, too few frames for the outlier pass to drop
    # either: over a tiny area budget, then over a per-side cap smaller than
    # one frame (so dropping outliers cannot rescue it either).
    frames = [frame(40.0, 10.0)] * 2 + [frame(44.0, 14.0)] * 2
    refusals = []
    for limits in ({"max_canvas_px": 100000, "max_canvas_mp": 0.5},
                   {"max_canvas_px": 200}):
        with pytest.raises(ValueError) as caught:
            compute_mosaic_canvas(frames, reference_shape=(320, 480), **limits)
        refusals.append(caught.value)
    assert "MP memory budget" in str(refusals[0])
    assert "px limit" in str(refusals[1])
    for exc in refusals:
        assert "plate-solve" in str(exc)  # the phrase that used to win
        assert classify_job_error(exc) == "canvas_too_large"
        # run_stack re-raises it as a fresh ValueError, and the walk-away
        # auto-stack keeps only the text — with or without the type in front.
        assert classify_job_error(ValueError(str(exc))) == "canvas_too_large"
        assert classify_error_message(str(exc)) == "canvas_too_large"
        assert classify_error_message(f"ValueError: {exc}") == "canvas_too_large"
    # The genuine "nothing solved" refusal still reads as that.
    assert classify_job_error(ValueError(
        "No accepted frames are plate-solved yet. Run Plate Solve first, and "
        "make sure at least one accepted frame solved successfully.",
    )) == "no_solved_frames"


def test_classify_job_error_names_a_full_disk_and_a_permission_refusal():
    """The two NAS failures a long job meets that are about the box, not the
    picture, get their own kinds instead of a bare ``[Errno 28] …`` line —
    by ``errno`` when the exception is in hand, by the OS's own wording when
    only ``str(exc)`` survived (the walk-away auto-stack path)."""
    import errno
    import os

    from webapp.jobs import classify_error_message, classify_job_error

    # A *real* full disk, not a constructed one: Linux's /dev/full answers
    # every write with ENOSPC, exactly what a full pool does mid-save.
    full = None
    if os.path.exists("/dev/full"):
        try:
            with open("/dev/full", "wb") as fh:
                fh.write(b"x" * 4096)
                fh.flush()
        except OSError as exc:
            full = exc
    if full is None:
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "/data/targets/M_42/x.fits")
    assert full.errno == errno.ENOSPC
    assert classify_job_error(full) == "disk_full"
    assert classify_error_message(f"{type(full).__name__}: {full}") == "disk_full"
    assert classify_error_message(str(full)) == "disk_full"
    if hasattr(errno, "EDQUOT"):  # a TrueNAS dataset quota reads the same
        quota = OSError(errno.EDQUOT, os.strerror(errno.EDQUOT), "/data/out.png")
        assert classify_job_error(quota) == "disk_full"
        assert classify_error_message(str(quota)) == "disk_full"

    for code in (errno.EACCES, errno.EPERM, errno.EROFS):
        exc = PermissionError(code, os.strerror(code), "/data/targets/M_42")
        assert classify_job_error(exc) == "no_permission", code
        assert classify_error_message(str(exc)) == "no_permission", code

    # Only a real errno is trusted: our own words carry none and stay raw, and
    # a file-not-found (an OSError too) is not dressed up as either.
    assert classify_job_error(OSError("disk is full")) is None
    assert classify_job_error(PermissionError("nope")) is None
    assert classify_job_error(
        FileNotFoundError(errno.ENOENT, "No such file or directory", "/x")) is None
    # The memory guard still wins over everything else.
    assert classify_job_error(MemoryError("needs working memory")) == "memory_budget"


def test_a_job_that_fills_the_disk_is_stamped_disk_full(tmp_path):
    import errno
    import os

    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        def boom(job: Job):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "/data/targets/M_42/master.fits")

        job = jm.submit("stack", boom)
        assert _wait(lambda: jm.get(job.id).state == "error")
        assert jm.get(job.id).error_kind == "disk_full"
        # The raw line is kept whole beside the kind — nothing is hidden.
        assert "No space left on device" in jm.get(job.id).error
    finally:
        jm.stop()


def test_error_kind_persisted_and_reloaded(tmp_path):
    db = tmp_path / "jobs.sqlite"
    jm = JobManager(db)
    jm.start()
    try:
        def boom(job: Job):
            raise MemoryError("stack output canvas needs more working memory")

        job = jm.submit("stack", boom)
        assert _wait(lambda: jm.get(job.id).state == "error")
        assert jm.get(job.id).error_kind == "memory_budget"
    finally:
        jm.stop()
    # Survives a reload from disk (fresh manager over the same DB).
    reloaded = JobManager(db).get(job.id)
    assert reloaded.error_kind == "memory_budget"


def test_error_kind_column_added_to_pre_existing_db(tmp_path):
    """A jobs.sqlite created before the error_kind column must migrate in place
    (additive ALTER, never a reset) and keep serving its old history."""
    import sqlite3

    db = tmp_path / "jobs.sqlite"
    # Simulate the old schema: the jobs table without an error_kind column.
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT,
                state TEXT NOT NULL, phase TEXT, done INTEGER, total INTEGER,
                detail TEXT, created_utc TEXT, started_utc TEXT, finished_utc TEXT,
                error TEXT, result_json TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO jobs(id, kind, state, error) VALUES('old1','stack','error',?)",
            ("MemoryError: needs working memory",),
        )
    # Opening a JobManager runs the additive migration.
    jm = JobManager(db)
    with sqlite3.connect(db) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert "error_kind" in cols
    old = jm.get("old1")
    assert old is not None
    assert old.error == "MemoryError: needs working memory"  # old row preserved
    assert old.error_kind is None  # not backfilled — the frontend still matches raw


def test_restart_marks_interrupted(tmp_path):
    db = tmp_path / "jobs.sqlite"
    jm = JobManager(db)
    jm.start()
    release = threading.Event()

    def slow(job: Job):
        release.wait(10.0)

    job = jm.submit("test", slow)
    try:
        assert _wait(lambda: jm.get(job.id).state == "running")
        # Simulate a crash: open a fresh manager over the same DB while the job
        # is still "running" in the DB (the worker hasn't finished).
        jm2 = JobManager(db)
        recovered = jm2.get(job.id)
        assert recovered is not None
        assert recovered.state == "interrupted"
    finally:
        release.set()
        jm.stop()


def test_rest_endpoints_include_error_kind(client):
    """The REST job endpoints must expose the server-classified ``error_kind``.

    It's persisted and returned by ``Job.to_dict()`` and the SSE stream, but the
    ``JobOut`` response model has to declare the field or FastAPI silently strips
    it — leaving the Jobs page (which loads history over ``GET /api/jobs``, not
    SSE) to fall back to brittle string-matching of the raw error text.
    """
    jm: JobManager = client.app.state.job_manager

    def boom(job: Job):
        raise MemoryError("stack output canvas needs more working memory")

    job = jm.submit("stack", boom)
    assert _wait(lambda: jm.get(job.id).state == "error")
    assert jm.get(job.id).error_kind == "memory_budget"

    # GET /api/jobs/{id}
    one = client.get(f"/api/jobs/{job.id}").json()
    assert one["error_kind"] == "memory_budget"

    # GET /api/jobs (history list) — the path the Jobs page actually uses.
    listed = client.get("/api/jobs").json()
    row = next(r for r in listed if r["id"] == job.id)
    assert row["error_kind"] == "memory_budget"


def test_restart_explains_both_the_running_and_the_queued_job(tmp_path):
    """A restart cut both off, and each says what that means for it.

    The running one gets the long note (usually an out-of-memory kill) and the
    queued one — which used to get an orange "interrupted" and nothing at all,
    after every redeploy — says it never ran and nothing changed. Each carries a
    stable kind, so neither is translated by matching the note's words.
    """
    db = tmp_path / "jobs.sqlite"
    jm = JobManager(db)
    jm.start()
    release = threading.Event()

    def slow(job: Job):
        release.wait(10.0)

    running = jm.submit("stack", slow)
    try:
        assert _wait(lambda: jm.get(running.id).state == "running")
        queued = jm.submit("stack", slow)
        jm2 = JobManager(db)
        r, q = jm2.get(running.id), jm2.get(queued.id)
        assert r.state == q.state == "interrupted"
        assert r.error == JobManager._INTERRUPT_MSG
        assert r.error_kind == "restarted"
        assert q.error == JobManager._NOT_STARTED_MSG
        assert q.error_kind == "not_started"
        # And over the REST shape too (JobOut must not strip it).
        assert jm2.get(queued.id).to_dict()["error_kind"] == "not_started"
    finally:
        release.set()
        jm.stop()


def test_the_restart_notes_are_never_read_as_a_plate_solve_problem():
    """The running note advises rejecting bad "plate-solve frames", which the
    plain-text matcher used to take for "no plate-solved frames to stack yet" —
    so a job recovered by an older build (text, no kind), and the walk-away
    paths that keep only text, got the wrong translation."""
    from webapp.jobs import (
        _INTERRUPT_MSG_LEAD,
        _NOT_STARTED_MSG_LEAD,
        classify_error_message,
    )
    assert JobManager._INTERRUPT_MSG.lower().startswith(_INTERRUPT_MSG_LEAD)
    assert JobManager._NOT_STARTED_MSG.lower().startswith(_NOT_STARTED_MSG_LEAD)
    assert classify_error_message(JobManager._INTERRUPT_MSG) == "restarted"
    assert classify_error_message(JobManager._NOT_STARTED_MSG) == "not_started"
    # A real plate-solve refusal is still a plate-solve refusal.
    assert classify_error_message(
        "no accepted, plate-solved frames to stack") == "no_solved_frames"


# --- the worker survives a BaseException, and says whether it is moving -------
# (full audit 2026-11-26, backend.md finding 13)

@pytest.mark.parametrize("exc", [SystemExit(3), KeyboardInterrupt(), GeneratorExit()])
def test_a_base_exception_fails_only_its_own_job_and_the_queue_keeps_moving(tmp_path, exc):
    jm = JobManager(tmp_path / "jobs.sqlite")
    jm.start()
    try:
        def bad(job: Job):
            raise exc

        def good(job: Job):
            return {"ok": True}

        first = jm.submit("test", bad)
        second = jm.submit("test", good)
        assert _wait(lambda: jm.get(second.id).state == "done", timeout=10), jm.get(second.id).state
        failed = jm.get(first.id)
        assert failed.state == "error"
        assert "stopped unexpectedly" in failed.error and type(exc).__name__ in failed.error
        assert jm.worker_status()["alive"] is True
    finally:
        jm.stop()


def test_worker_status_reports_running_time_and_time_since_progress(tmp_path):
    from webapp.jobs import STUCK_AFTER_S

    jm = JobManager(tmp_path / "jobs.sqlite")
    assert jm.worker_status() == {"alive": False, "current": None}
    jm.start()
    release = threading.Event()
    try:
        def body(job: Job):
            job.set_progress("reading", 1, 10)
            release.wait(10)
            return {"ok": True}

        job = jm.submit("stack", body, target="M_42")
        assert _wait(lambda: (jm.worker_status()["current"] or {}).get("id") == job.id)
        st = jm.worker_status()
        assert st["alive"] is True
        cur = st["current"]
        assert (cur["kind"], cur["target"], cur["stuck"]) == ("stack", "M_42", False)
        # Four hours on, with no step since: reported as stuck.
        later = jm.worker_status(now=time.monotonic() + STUCK_AFTER_S + 60)["current"]
        assert later["stuck"] is True and later["since_progress_s"] >= STUCK_AFTER_S
        assert later["running_s"] >= STUCK_AFTER_S
        # Progress moving again resets the clock; repeating the same step does not.
        live = jm._current
        mono = live._progress_mono
        live.set_progress("reading", 1, 10)
        assert live._progress_mono == mono
        live.set_progress("reading", 2, 10)
        assert live._progress_mono > mono
        release.set()
        assert _wait(lambda: jm.worker_status()["current"] is None)
    finally:
        release.set()
        jm.stop()


def test_system_endpoint_serves_the_worker_status(client):
    w = client.get("/api/system").json()["worker"]
    assert w["alive"] is True
    assert "current" in w
