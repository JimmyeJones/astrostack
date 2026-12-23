"""Settings model + persistence.

Config lives as a single human-editable JSON file inside the dataset's
``state/`` folder (``$ASTROSTACK_DATA/state/config.json``). Keeping it in the
dataset means it survives container recreation — the whole point of pointing
the container at a TrueNAS dataset.

The layout inside the data root:

    <data_root>/
      incoming/      ← watch this; drop Seestar target folders here
      library/       ← organised per-target projects (the Library root)
      state/         ← config.json + jobs.sqlite (kept out of the library tree)
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from threading import RLock
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from webapp.atomicio import write_text_durably

log = logging.getLogger(__name__)

CONFIG_FILENAME = "config.json"


def _abs(p: Path) -> Path:
    """Absolute, symlink-resolved form of a path that need not exist yet."""
    try:
        return Path(p).resolve()
    except OSError:  # a broken mount or a path loop — abspath still tells us enough
        return Path(os.path.abspath(str(p)))


def _is_within(child: Path, parent: Path) -> bool:
    """True when *child* is *parent* itself or sits anywhere beneath it."""
    child, parent = _abs(child), _abs(parent)
    return child == parent or parent in child.parents


LIBRARY_MANAGED_SUBDIRS = ("targets", "calibration")
# The data-root folders the app writes, rewrites and unlinks files in:
# ``state/`` (config.json, jobs.sqlite), the Moon & Sun stills store
# (``webapp.video.video_root``) and the pictures archive
# (``webapp.picturesarchive.ARCHIVE_DIRNAME``) — a test pins that they agree.
DATA_ROOT_MANAGED_SUBDIRS = ("state", "video", "exports")


def nested_incoming_conflict(incoming: Path, library: Path, data_root: Path) -> str | None:
    """The one folder layout the app must never be pointed at, in plain language.

    ``incoming/`` holds the owner's **only** copy of every raw sub and is
    strictly read-only (``AGENTS.md`` §10). The library tree and the state
    folder are the opposite: the app prunes caches, thumbnails and stack outputs
    inside the library, and rewrites ``config.json`` in the state folder. Every
    one of those deletes is correctly scoped *to its own tree today* — which is
    exactly why nesting one tree inside the other is the whole risk: point the
    library (or the data root, which carries ``state/``) at somewhere under
    ``incoming/`` and a perfectly correctly-scoped ``rmtree`` resolves inside the
    raw folder, with no backup behind it.

    Returns a message to show the user, or ``None`` when the layout is safe.
    ``incoming/`` living elsewhere inside the library root is allowed — nothing
    deletes outside the library's own ``targets/`` and ``calibration/`` trees —
    but **inside one of those two trees** it is the same risk the other way round:
    at or under ``targets/`` a scan adopts each raw folder as a target's own
    project folder (``project.sqlite``, ``cache/`` and ``output/`` land beside the
    subs), and deleting or merging that target ``rmtree``s it, raws and all.
    """
    for label, path in (("library folder", library), ("data folder", data_root)):
        if _is_within(path, incoming):
            return (
                f"Your {label} would sit inside the incoming folder "
                f"({_abs(incoming)}). Those two have to stay separate: the app "
                f"tidies up old files inside the {label}, and your incoming "
                f"folder holds the only copy of your raw frames — it must never "
                f"be written to or cleaned up. Pick a folder outside it."
            )
    # The library subtrees the app creates, tidies and deletes folders inside.
    # Literal names, not imports (this module is imported before either owner):
    # ``seestack.io.library._TARGETS_SUBDIR`` and
    # ``webapp.calibration.CALIBRATION_SUBDIR`` — a test pins that they agree.
    for sub in LIBRARY_MANAGED_SUBDIRS:
        managed = Path(library) / sub
        if _is_within(incoming, managed):
            return (
                f"Your incoming folder would sit inside the library's own "
                f"\"{sub}\" folder ({_abs(managed)}). The app creates, tidies and "
                f"deletes folders in there, and your incoming folder holds the "
                f"only copy of your raw frames — it must never be written to or "
                f"cleaned up. Pick a folder outside it."
            )
    # The same the other way round for the data root: ``incoming/`` at
    # ``<data>/video`` makes each capture's own folder its stills folder, so a
    # Moon/Sun stack writes ``stack.png``/``meta.json`` beside the raw clip and a
    # later re-stack overwrites them; at ``<data>/state`` every save rewrites
    # ``config.json`` and the jobs database inside it.
    for sub in DATA_ROOT_MANAGED_SUBDIRS:
        managed = Path(data_root) / sub
        if _is_within(incoming, managed):
            return (
                f"Your incoming folder would sit inside the app's own "
                f"\"{sub}\" folder ({_abs(managed)}). The app writes and replaces "
                f"files in there, and your incoming folder holds the only copy "
                f"of your raw frames — it must never be written to or cleaned "
                f"up. Pick a folder outside it."
            )
    return None


def default_data_root() -> str:
    return os.environ.get("ASTROSTACK_DATA", "/data")


def _default_cpu_workers() -> int | None:
    env = os.environ.get("ASTROSTACK_CPU_WORKERS")
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    return None  # None → engine uses os.cpu_count()


class Settings(BaseModel):
    """All user-tunable configuration. Serialized to ``state/config.json``."""

    data_root: str = Field(default_factory=default_data_root)
    # These default to sub-dirs of data_root when left blank (see resolved_*).
    incoming_dir: str = ""
    library_root: str = ""

    # --- watcher -----------------------------------------------------------
    watcher_enabled: bool = True
    # A file must be size+mtime-stable for this long before it's ingested, so
    # half-copied frames arriving over SMB/NFS are never read mid-write.
    # Bounded so a typo (e.g. 0) can't defeat the half-written-file guard,
    # and an absurd value can't stall ingestion for days.
    watch_quiet_period_s: int = Field(default=30, ge=1, le=3600)
    # Polling safety net — inotify is unreliable on network mounts.
    watch_poll_interval_s: int = Field(default=300, ge=2, le=86400)

    # --- auto pipeline (configurable per the user's request) ---------------
    copy_to_cache: bool = False
    auto_ingest: bool = True
    auto_qc: bool = True
    auto_solve: bool = True
    # ON by default since v0.391.0 (owner decision, 2026-09-07). "Drop your subs
    # in and come back to a picture" is the product's North Star, and until now a
    # fresh install did the first four steps of that chain and then stopped,
    # leaving a beginner staring at a Stack form. The three guards that make it
    # safe unattended all landed first: the readability preflight and the
    # thinner-than-best hold (v0.270.1), ``auto_stack_min_frames`` (v0.256.0) and
    # the settle window (v0.390.1), so a hands-off stack now waits for the night
    # to finish, refuses to publish a thinner picture than the target already
    # has, and never fires on one or two lone solved subs.
    #
    # **This flip only reaches a FRESH install.** ``SettingsStore`` re-saves the
    # whole model on every boot, so any install that has ever run carries an
    # explicit ``"auto_stack": false`` in ``state/config.json`` and keeps it —
    # that is AGENTS.md §9 working as intended, and it is deliberate: the file
    # cannot tell a value the owner turned off from a value the app dumped, so
    # nothing here may migrate a stored ``false``. An existing install turns it
    # on from Settings.
    auto_stack: bool = True
    # After a successful background auto-stack, also auto-edit the fresh master
    # into a finished picture (persist the one-click Auto recipe as the run's
    # editor recipe + re-render its thumbnail through it), the same chain the
    # one-click "Process target" and "Reprocess everything" runs use. Best-effort
    # per target — a failed auto-edit never sinks the stack. Requires
    # ``auto_stack``.
    #
    # **Default True since v0.395.0 — the last step of "drop subs in, walk away,
    # come back to a great image".** Without it the picture the unattended chain
    # publishes is a flat linear master, and the auto-seed (v0.390.0) only helps
    # someone who opens the editor. The owner approved it on 2026-09-08 — *"yes,
    # but should be easy to override with manual settings"* — and that condition
    # ships with it, not after it: the Settings switch below, a **per-target**
    # override that survives the night (``webapp/auto_edit_pref``), a guard that
    # never writes over a saved recipe, and the edit itself is one Reset from the
    # plain stack.
    #
    # **Like ``auto_stack``, the flip only reaches a FRESH install** — every
    # install that has ever run carries an explicit ``false`` in
    # ``state/config.json`` and keeps it, because the file cannot tell a value the
    # owner turned off from a value the app dumped (AGENTS.md §9). An existing
    # install turns it on from Settings.
    auto_edit_on_autostack: bool = True
    # Minimum solved+accepted frames before the *unattended* walk-away auto-stack
    # will produce (and, with ``auto_edit_on_autostack``, publish) a master. A
    # faint / sparse-star field where ASTAP fails to plate-solve most subs can
    # leave just one or two frames located; auto-stacking that lone sub yields a
    # single-frame "master" that is nothing but per-pixel colour speckle (the
    # owner-reported gibberish) — and, once auto-edited, gets stretched and served
    # as a finished picture. With a floor >1 the target is instead held back with
    # an honest "waiting for more located subs" status; it auto-stacks as soon as
    # enough subs solve (the re-stack guard re-checks every scan), so a growing
    # session is only delayed, never stranded. Default 3 blocks the worst
    # single/near-single speckle while still letting a small-but-real stack
    # through; raise it (e.g. 5) to wait for a cleaner first look, or set it to 1
    # to restore the old stack-from-the-first-solved-frame behaviour. Only the
    # hands-off auto-stack scan is gated — the interactive Stack form and the
    # one-click "Process target" button still stack whatever the user explicitly
    # asks for.
    auto_stack_min_frames: int = Field(default=3, ge=1, le=1000)
    # How long a target must have gone **without a new sub** before the hands-off
    # chain will stack it, in minutes. 0 = the old behaviour, exactly.
    #
    # Why this exists. ``_auto_stack_frame_count`` fires whenever more solved subs
    # exist than the last stack covered, and nothing between it and the stack asks
    # whether subs are still *arriving*. So on a night of shooting one target, each
    # poll (``watch_poll_interval_s``, 5 min) delivers a batch, the scan solves it,
    # and the app re-stacks the **whole target** — every night's subs — only for
    # the next poll to make it do so again. The single-worker job manager
    # serialises those, so the box spends the night re-stacking, and the target's
    # "newest picture" keeps being replaced by a picture of a night that is not
    # over. Twenty minutes is longer than any poll interval and shorter than a
    # meridian-flip pause, so it settles between sessions without stranding one.
    # Only the *unattended* chain is held: the Stack form and "Process target"
    # stack immediately, whatever this says. See
    # ``webapp.pipeline._auto_stack_settle_hold``.
    auto_stack_settle_min: int = Field(default=20, ge=0, le=1440)
    # Let the *unattended* chains (the watcher's auto-stack and the one-click
    # "Process target") pick the outlier-removal method themselves, even for a
    # target whose saved defaults already name one.
    #
    # Why this is worth a setting. The chain already picks a method when nobody
    # chose — but a saved choice is honoured verbatim, and that is a decision
    # made once, at one depth, then applied to every night after it. κ-σ
    # *dispatches* from 4 subs and is blind to a lone satellite trail until
    # ``kappa_min_frames`` (11 at the default κ=3), so an owner who once saved
    # ``sigma_clip`` gets plain κ-σ on every walk-away stack, removing nothing on
    # any night — or, for a mosaic, any panel — thinner than that. The app can
    # now *say* so before the night (the Target page's rejection-outlook note and
    # the Stack form's save confirmation); this is the opt-in that lets it act,
    # by handing the choice back to ``auto_reject``, which picks min/max below
    # the κ-σ floor and κ-σ above it, per stack, from the real per-pixel depth.
    #
    # **Off by default, and deliberately not a widening of the existing "nobody
    # chose" guard** — overruling a setting the user took control of is a pixel
    # change on the hot path, so it only ever happens because they asked. With it
    # off, every built option blob is byte-for-byte what it is today. The
    # interactive Stack form is never affected either way (it is not unattended),
    # and neither is reprocess-all, which replays a prior run's own options.
    auto_reject_on_unattended: bool = False
    # Let a *hands-off* stack decide for itself whether to drizzle — the owner's
    # "Auto, when worth it" (2026-10-12).
    #
    # Why it exists. He noticed his finished pictures come out at the sensor's
    # own resolution and asked whether drizzle is ever used. It never was:
    # ``StackOptions.drizzle`` defaults off and no unattended path set it, so
    # super-resolution needed a box ticked on the Stack form before every single
    # run — on an install whose whole promise is that you drop your subs in and
    # come back to a finished picture. Asked what he wanted instead, he chose
    # "Auto, when worth it".
    #
    # *When* it is worth it is :mod:`seestack.stack.autodrizzle`'s judgement,
    # taken inside the run from the real output canvas: at least 200 subs on one
    # of **its** pixels (counted per output pixel, never as a mosaic's frame
    # total), the subs actually moved sub-pixel between frames, and the
    # super-resolved canvas plus its own two-pass outlier rejection fits the
    # memory budget. Below any of those the run makes exactly the picture it
    # makes today, and says in its own header why.
    #
    # **On by default, and that is a deliberate behaviour change on a live
    # install** — the §9 sign-off is the owner's own answer, recorded in
    # ``docs/SHIPPED.md`` under this version. It is bounded on every side a §9
    # reader would ask about: it only reaches a run nobody is watching, an
    # explicit ``drizzle`` in the global or per-target saved defaults always wins
    # (on *or* off), the interactive Stack form is never touched, and
    # "Bring my pictures up to date" stands down by itself because the options it
    # replays carry an explicit ``drizzle`` already.
    #
    # **What it costs when it says yes: about ×7 the per-sub wall-clock of the
    # plain path** — measured 2026-10-12 with ``scripts/measure_drizzle_cost.py``
    # (per-sub slope over 12/24/36 subs at 1920×1080: plain 0.78 s against 5.68 s
    # for ×1.5 with two-pass rejection; ~×2.9 of that is drizzle plus the canvas
    # and a further ~×2.5 the second pass). The ratio is the half that transfers
    # between machines, and ``seestack.stacktime.estimate_from_runs`` holds the
    # owner's own seconds-per-sub. **Nothing refuses on time**, and that is a
    # decision rather than an oversight: a time gate is a new refusal on this
    # on-by-default path and is filed under "Needs owner sign-off" with these
    # numbers. Turning this off is the owner's own answer to the same question,
    # and it is one switch.
    auto_drizzle: bool = True
    # Should the one-click Auto edit trim the ragged, low-coverage border off a
    # mosaic/dithered result? On (the historical behaviour) Auto ends with a
    # ``geometry.crop`` to the largest well-covered rectangle, so the picture is
    # cleanly framed. Some owners would rather keep the *whole* frame — uneven
    # edges and all — than have Auto silently reframe their image, so this makes
    # it a choice. Off ⇒ the crop op is simply not emitted (everything else about
    # Auto is identical, and the editor's "Trim border" button still crops by
    # hand). Applies to every Auto path: the editor's Auto-process button, the
    # one-click "Process target", the walk-away auto-edit and "Reprocess
    # everything". Defaults to on so an existing install is unchanged.
    auto_crop_border: bool = True
    # Which look the one-click Auto edit aims at. Off (the default, and every
    # existing install) is today's Auto exactly — a bright "screen stretch".
    # On is the opt-in *finished* look (roadmap M3 items 1-2, built from the
    # 2026-11-26 editor audit): a darker, smoother sky, bright cores and stars
    # held back instead of burnt white, and on a frame that is mostly nebula a
    # linked, dark-sky-anchored stretch that keeps the sky neutral and the
    # nebula red. It changes the picture, so it stays off until the owner picks
    # it from the side-by-sides in his "report for Claude" (AGENTS.md §5, §9).
    # Applies to every Auto path, exactly like ``auto_crop_border``.
    auto_finished_look: bool = False
    # When an *unattended* stack (watcher auto-stack, one-click "Process target",
    # or library-wide "Reprocess everything") has no calibration masters chosen,
    # auto-bind the library's best *confidently-matching* master dark/flat/bias to
    # it — so a beginner who built masters once still gets a calibrated result on
    # the walk-away path, instead of an uncalibrated stack because they never
    # opened the Stack form. Only a confident match is applied (a dark whose
    # exposure matches the subs within 25%, the recommended flat, and a bias only
    # when no dark matched); an ambiguous/mismatched library leaves the stack
    # uncalibrated exactly as today. Off by default (it changes what the
    # autonomous chains produce on a live install); the interactive Stack form is
    # never affected — it keeps honouring exactly what the user picked (or didn't).
    auto_bind_calibration: bool = False
    # Pre-flight guard for the *unattended* stack chains (watcher auto-stack /
    # one-click "Process target"): before stacking, cluster the accepted+solved
    # subs' plate-solved pointings; if they split into two+ well-separated targets
    # (a batch that looks like two objects dropped in one folder — a contiguous
    # mosaic never trips it), skip the stack with a plain-language reason instead
    # of silently combining only one pointing and dropping the rest of the night.
    # Off by default (it changes what the walk-away chains do on a bimodal batch —
    # today they stack the majority pointing and drop the strays); the interactive
    # Stack form is never affected (it already shows a pre-flight warning + a
    # one-click "reject the odd-target frames" fix, and honours the user's choice).
    mixed_pointing_guard: bool = False
    # QC auto-rejects a whole frame when it detects a satellite/plane streak,
    # discarding ~99% good pixels with it. With this on, streaked frames are
    # *flagged* but kept accepted, so a stack with per-pixel rejection
    # (sigma-clip or drizzle rejection) can remove the streak while keeping the
    # frame's good signal. Off by default (the streak is fully rejected) since it
    # only pays off when rejection is enabled at stack time.
    keep_streaked_frames: bool = False
    # Auto-grade: after QC, statistically grade each target's accepted frames
    # (robust outliers on FWHM / stars / sky / eccentricity / transparency) and
    # reject the clearly-bad ones with a plain-language reason. Off by default —
    # the Target page's "Auto-grade" preview covers the manual workflow; this
    # setting makes it hands-off. Frames the user graded are never touched.
    auto_grade_frames: bool = False
    auto_grade_sensitivity: Literal["conservative", "balanced", "aggressive"] = "balanced"

    # --- plate solving -----------------------------------------------------
    astap_path: str | None = None  # falls back to $SEESTACK_ASTAP_PATH, then PATH
    astap_fov_deg: float = Field(default=1.3, ge=0.1, le=20.0)
    # A too-low timeout (e.g. 0) would make every solve attempt fail instantly.
    astap_timeout_s: float = Field(default=60.0, ge=5.0, le=1800.0)
    # Use the telescope target RA/Dec from each frame's FITS header as a
    # plate-solve search hint (localises ASTAP's search; speeds up solving).
    astap_use_solve_hints: bool = True
    # Stack-then-solve bootstrap: on a faint / sparse-star field a single 10 s
    # Seestar sub often lacks the SNR to plate-solve, so most subs stay unsolved
    # and never stack (→ the thin "gibberish" stack). When this is on, after the
    # per-sub solve pass leaves most subs unsolved, the app integrates the
    # accepted-but-unsolved subs into a higher-SNR deep image, solves *that* once,
    # and propagates the solved position back to each sub so the whole burst can
    # finally stack. Off by default — it's an extra pass that only helps faint
    # fields, and it's newer than the per-sub path; turn it on if your faint
    # targets keep coming out noisy because "most subs aren't located yet".
    astap_bootstrap_solve: bool = False

    # --- compute -----------------------------------------------------------
    # ge=1: a zero/negative worker count would crash the thread/process pool.
    cpu_workers: int | None = Field(default_factory=_default_cpu_workers, ge=1)

    # --- Seestar telescope integration -------------------------------------
    # Monitor (and optionally control) Seestar scopes over the LAN via the
    # unofficial JSON-RPC port 4700. Off by default — it only makes sense when
    # the container can actually reach the scope's network (Station mode).
    seestar_enabled: bool = False
    # Control commands (goto / start / stop / park) are gated separately so
    # monitoring can be on without any risk of disturbing an active session.
    seestar_control_enabled: bool = False
    # CIDR to scan for scopes (e.g. "192.168.1.0/24"). Blank = auto-detect from
    # the container's own interfaces.
    seestar_scan_subnet: str = ""
    # Devices that auto-discovery can't reach can be pinned here by IP.
    seestar_known_ips: list[str] = Field(default_factory=list)
    seestar_scan_interval_s: int = Field(default=300, ge=30, le=86400)
    seestar_poll_interval_s: int = Field(default=5, ge=1, le=3600)

    # --- stacking ----------------------------------------------------------
    # Global default StackOptions (per-target overrides live in project meta).
    default_stack_options: dict[str, Any] = Field(default_factory=dict)
    # Working-memory cap for a single stack, in GB. None = auto (~70% of
    # available RAM). The ASTROSTACK_MAX_STACK_GB env var, when set, still wins
    # over this (a deployment-level override). Bounds keep a fat-fingered value
    # from either OOM-ing the box or refusing every stack.
    max_stack_memory_gb: float | None = Field(default=None, ge=0.5, le=1024.0)

    # --- observing site (Tonight night planner) ----------------------------
    # Optional observer location for the offline 'Tonight' planner. When unset,
    # the planner falls back to a site latitude/longitude read from a solved
    # frame's FITS header (Seestar writes SITELAT/SITELONG), so a Seestar owner
    # usually needs to set nothing. Kept nullable so an old config still loads
    # and the feature is inert until a location is known. Longitude is +E.
    site_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    site_lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    site_elevation_m: float = Field(default=0.0, ge=-500.0, le=9000.0)
    # Minimum altitude (deg) a target must clear to count as "usable" tonight.
    min_target_altitude_deg: int = Field(default=30, ge=0, le=80)
    # Optional horizon / tree-cover mask for the Tonight planner: a list of
    # [azimuth_deg, min_altitude_deg] samples describing where trees, buildings or
    # the house block the low sky. The planner interpolates between them (wrapping
    # at 360°) and only counts a target as usable while it clears the obstruction
    # at its azimuth. Empty (the default) = a flat, unobstructed horizon, so an old
    # config is inert here. Kept lenient — malformed points are dropped rather than
    # rejecting the whole save (see the validator).
    horizon_profile: list[list[float]] = Field(default_factory=list)

    @field_validator("horizon_profile", mode="before")
    @classmethod
    def _clean_horizon_profile(cls, v: Any) -> list[list[float]]:
        """Coerce raw input into a clean, bounded list of [az, alt] pairs.

        Wraps azimuth into [0, 360), clamps altitude into [0, 90], drops
        malformed / non-finite entries, and caps the count. Deliberately forgiving
        so a slightly-off value never 422s the settings save or wipes the profile.
        """
        import math

        if not isinstance(v, (list, tuple)):
            return []
        out: list[list[float]] = []
        for pair in v:
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                continue
            try:
                az = float(pair[0])
                alt = float(pair[1])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(az) and math.isfinite(alt)):
                continue
            out.append([round(az % 360.0, 3), round(max(0.0, min(90.0, alt)), 3)])
            if len(out) >= 360:
                break
        out.sort()
        return out

    # --- jobs --------------------------------------------------------------
    # How many finished jobs the in-memory map keeps (and, at ~10×, how many
    # rows jobs.sqlite retains) before old history is pruned. Higher keeps more
    # of the Jobs/Logs history at the cost of a slightly larger DB; the default
    # matches the long-standing hard-coded cap so an existing install is
    # unchanged. Bounds keep a fat-fingered value from either losing all history
    # or letting the DB grow without bound.
    job_history_limit: int = Field(default=200, ge=10, le=100000)

    # --- access control ----------------------------------------------------
    # Optional HTTP Basic auth. Empty hash = disabled (the app is open). Managed
    # only via /api/auth/password — never set these through the settings PUT.
    auth_username: str = "admin"
    auth_password_hash: str = ""
    auth_salt: str = ""
    # An optional *second* credential: a read-only token for a locked-down local
    # account (the owner's on-NAS observer) that needs to read diagnostics and
    # must be unable to do anything else. Empty hash = never minted, which is the
    # default and leaves the gate byte-for-byte what it was. Stored exactly like
    # the password above (PBKDF2 + per-mint salt, never in the clear) and managed
    # only via /api/auth/readonly-token — never set these through the settings
    # PUT. It buys read access, not open access: the gate accepts it for GET only,
    # and only on its own short diagnostics allowlist (webapp/main.py).
    readonly_token_hash: str = ""
    readonly_token_salt: str = ""

    # Numeric ranges are enforced by the per-field ``Field(ge=, le=)`` bounds
    # above (a bad value 422s on the settings PUT; see routers/settings.py).

    # ---- resolved paths ---------------------------------------------------

    @property
    def resolved_incoming_dir(self) -> Path:
        return Path(self.incoming_dir) if self.incoming_dir else Path(self.data_root) / "incoming"

    @property
    def resolved_library_root(self) -> Path:
        return Path(self.library_root) if self.library_root else Path(self.data_root) / "library"

    @property
    def state_dir(self) -> Path:
        return Path(self.data_root) / "state"

    def layout_conflict(self) -> str | None:
        """:func:`nested_incoming_conflict` for these settings' own folders.

        Non-``None`` only on an install that reached the unsafe layout before the
        save-time guard existed (it still boots, §9). Every destructive endpoint
        and the scan refuse while it is set — see :func:`webapp.deps.refuse_on_unsafe_layout`.
        """
        return nested_incoming_conflict(
            self.resolved_incoming_dir, self.resolved_library_root, Path(self.data_root))

    @property
    def config_path(self) -> Path:
        return self.state_dir / CONFIG_FILENAME

    @property
    def jobs_db_path(self) -> Path:
        return self.state_dir / "jobs.sqlite"

    def ensure_dirs(self) -> None:
        for d in (
            Path(self.data_root),
            self.resolved_incoming_dir,
            self.resolved_library_root,
            self.state_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def _load_resilient(text: str, root: str) -> "Settings":
    """Load settings from JSON, tolerating a few bad fields on upgrade.

    A single out-of-range or malformed value must never wipe every other
    setting (the app persists user config here, and field bounds can tighten
    between versions). We validate, and if that fails we drop only the offending
    fields — which then fall back to their defaults — and retry, rather than
    discarding the whole file.
    """
    try:
        return Settings.model_validate_json(text)
    except Exception:  # noqa: BLE001
        pass
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        log.warning("config.json is not valid JSON; using defaults")
        return Settings(data_root=root)
    if not isinstance(raw, dict):
        return Settings(data_root=root)
    from pydantic import ValidationError

    for _ in range(len(raw) + 1):
        try:
            return Settings.model_validate(raw)
        except ValidationError as exc:
            bad = {e["loc"][0] for e in exc.errors() if e.get("loc")}
            if not bad or not (bad & raw.keys()):
                break
            for k in bad:
                raw.pop(k, None)  # drop the bad field → it reverts to default
            log.warning("config.json: reset invalid field(s) %s to defaults", sorted(bad))
    return Settings(data_root=root)


def _parse_config(text: str | None) -> dict | None:
    """``config.json``'s top-level object, or ``None`` when the file can't be
    read or isn't a JSON object at all (truncated, garbled, empty)."""
    if text is None:
        return None
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _keep_unreadable_copy(path: Path) -> Path | None:
    """Copy an unreadable ``config.json`` to ``config.json.unreadable-<UTC stamp>``
    beside it, so whatever survives in it can still be recovered by hand.
    Best-effort: a full or read-only disk returns ``None`` and boot carries on."""
    import shutil
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = path.with_name(f"{path.name}.unreadable-{stamp}")
    try:
        data = path.read_bytes()
        # A container restart-looping on the same damaged file keeps one copy,
        # not one per boot.
        for prior in sorted(path.parent.glob(f"{path.name}.unreadable-*")):
            try:
                if prior.read_bytes() == data:
                    return prior
            except OSError:
                continue
        shutil.copy2(path, dest)
        return dest
    except OSError as exc:
        log.warning("could not keep a copy of the unreadable config.json (%s)", exc)
        return None


def _read_text_or_none(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


class SettingsStore:
    """Thread-safe load/save wrapper around a single config.json."""

    def __init__(self, data_root: str | None = None) -> None:
        self._lock = RLock()
        root = data_root or default_data_root()
        # Bootstrap: load existing config if present, else defaults.
        cfg_path = Path(root) / "state" / CONFIG_FILENAME
        # Top-level keys this build does not know (a setting added by a newer
        # version, seen here after a rollback). They are written back by
        # :meth:`save` untouched, so rolling back and forward again keeps every
        # setting the newer version had (full audit 2026-11-26, backend.md §11).
        self._unknown: dict[str, Any] = {}
        #: Where an unreadable ``config.json`` was kept on this boot, or ``None``.
        self.unreadable_copy: Path | None = None
        unreadable = False
        if cfg_path.exists():
            text = _read_text_or_none(cfg_path)
            raw = _parse_config(text)
            if raw is None:
                # A truncated or garbled file (a crash mid-copy, a bad hand
                # edit). It used to boot on defaults — auto-stack on, the
                # password off, the folders reset — and overwrite the file at
                # once, so nothing of the owner's settings survived (backend.md
                # §10). Keep the bytes beside it, leave the file alone, and start
                # with the unattended chain paused so nothing runs on settings
                # he never chose. The first settings change he saves writes a
                # fresh file.
                unreadable = True
                self.unreadable_copy = _keep_unreadable_copy(cfg_path)
                log.error(
                    "config.json could not be read — starting on default settings "
                    "with the folder watcher and auto-stack paused; the damaged "
                    "file is left in place%s. Open Settings to set things up again "
                    "(saving there writes a fresh config.json).",
                    f" and copied to {self.unreadable_copy.name}"
                    if self.unreadable_copy is not None else "")
                self._settings = Settings(
                    data_root=root, watcher_enabled=False, auto_stack=False,
                    auto_edit_on_autostack=False)
            else:
                self._unknown = {k: v for k, v in raw.items()
                                 if k not in Settings.model_fields}
                self._settings = _load_resilient(text or "", root)
        else:
            self._settings = Settings(data_root=root)
        # Honor an explicit data_root override from env on every boot.
        self._settings.data_root = root
        # An install that reached the unsafe layout before the save-time guard
        # existed still boots — refusing to start would be far worse than the
        # risk — but it says so loudly once per boot so it can be corrected.
        conflict = self._settings.layout_conflict()
        if conflict is not None:
            log.warning("unsafe folder layout in config.json — deleting, merging, "
                        "clearing and scanning are refused until it is fixed: %s",
                        conflict)
        # Best-effort on boot. A full pool, a dataset quota or a read-only mount
        # used to make this save raise out of the lifespan, so the container
        # restart-looped and the Storage page — the friendly way to free space —
        # was unreachable (full audit 2026-11-26, backend.md finding 6). The
        # settings are already in memory; a save that fails here is retried by the
        # next real one (a settings change), and a config that is already on disk
        # byte-for-byte is not rewritten at all.
        try:
            self._settings.ensure_dirs()
            if not unreadable and self._serialised() != _read_text_or_none(cfg_path):
                self.save()
        except OSError as exc:
            log.warning(
                "could not write the settings file on start-up (%s) — starting "
                "anyway with the settings in memory; free some space and the next "
                "settings change will save them", exc)

    def get(self) -> Settings:
        with self._lock:
            return self._settings.model_copy(deep=True)

    def update(self, patch: dict[str, Any]) -> Settings:
        with self._lock:
            merged = self._settings.model_dump()
            merged.update({k: v for k, v in patch.items() if k in Settings.model_fields})
            candidate = Settings.model_validate(merged)
            # Refuse to *enter* the one unsafe layout (see
            # ``nested_incoming_conflict``) — before ``ensure_dirs`` creates a
            # folder inside ``incoming/`` and before anything is persisted, so a
            # rejected save leaves the running config untouched. Deliberately not
            # a model validator: an install already in this state must still load
            # its config (``_load_resilient`` would drop the fields, or reset the
            # whole file, on a model-level error — §9).
            conflict = nested_incoming_conflict(
                candidate.resolved_incoming_dir,
                candidate.resolved_library_root,
                Path(candidate.data_root),
            )
            if conflict is not None:
                raise ValueError(conflict)
            self._settings = candidate
            self._settings.ensure_dirs()
            self.save()
            return self._settings.model_copy(deep=True)

    def _serialised(self) -> str:
        """The exact text :meth:`save` writes: this build's settings, then any
        top-level key it does not know, carried through unchanged."""
        data = json.loads(self._settings.model_dump_json())
        for key, value in self._unknown.items():
            data.setdefault(key, value)
        return json.dumps(data, indent=2)

    def save(self) -> None:
        with self._lock:
            self._settings.state_dir.mkdir(parents=True, exist_ok=True)
            path = self._settings.config_path
            payload = self._serialised()
            # Atomic *and* durable: a crash mid-write must not corrupt
            # config.json (which would silently revert all settings to defaults
            # on next boot), and neither must a power loss in the window between
            # the rename landing and the bytes behind it reaching the disk — see
            # webapp.atomicio.
            write_text_durably(path, payload, suffix=".json.tmp")
