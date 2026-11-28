"""
Stack orchestrator.

Drives the full stacking pipeline:

  1. Pick a reference frame and lock in the output canvas (its WCS + shape).
  2. **Pass 1**: stream every accepted frame through ``align_one`` and feed it
     into a Welford accumulator → per-pixel mean and σ.
  3. (If sigma-clipping enabled.) **Pass 2**: re-stream and only contribute
     pixels within ``mean ± k·σ`` of pass-1's estimate, into a weighted-sum
     accumulator. Final image = sum / weight.
  4. (If clipping disabled.) The pass-1 accumulator's mean *is* the final image
     and we skip pass 2 entirely.

Parallelism: I/O + reproject runs in worker threads via ``ThreadPoolExecutor``.
The numpy and reproject operations release the GIL during their hot loops so
threads give close to linear speedup. The accumulator update is done on the
main thread as ``Future``s complete — no locking needed.

Progress is reported via a simple callback ``cb(phase, done, total)``. The GUI
adapter wraps this into Qt signals.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import numpy as np

from seestack.bg.per_frame import BackgroundOptions
from seestack.core.xp import GPU_AVAILABLE
from seestack.io.project import (
    REJECT_REASON_BAD_SOLVE_FOOTPRINT,
    REJECT_REASON_BAD_SOLVE_SCALE,
    FrameRow,
    Project,
    count_unreadable_frames,
    readable_frame_path,
)
from seestack.stack.accumulator import (
    MinMaxRejectAccumulator,
    WeightedSumAccumulator,
    WelfordAccumulator,
)
from seestack.stack.align import (
    REF_PATCH_MIN_COVERAGE, align_one, extract_reference_patch,
)
from seestack.stack.output import _sanitize_basename, pack_unit
from seestack.stack.overlapgain import (
    OverlapGainStats, compute_overlap_gain_scales,
)
from seestack.stack.pointings import (
    PANEL_LINK_DIST_DEG,
    cluster_pointings,
    pointing_groups,
)
from seestack.stack.reference import (
    ReferenceChoice, pick_central_frame, pick_reference_frame,
)
from seestack.stack.photometric import (
    PhotometricStats,
    compute_photometric_scales,
    photometric_reference,
)
from seestack.stack.weighting import (
    WeightingStats,
    combine_weights_with_photometric,
    compute_frame_weights,
    unit_weights,
    weight_yardsticks,
)

if TYPE_CHECKING:
    from seestack.bg.coverage_leveling import CoverageGrain
    from seestack.calibrate.apply import CalibrationMasters
    from seestack.stack.autodrizzle import (
        AutoDrizzleDecision,
        AutoDrizzleRun,
        DitherSpread,
    )

# Peak count of full-canvas float32 RGB arrays alive at once across the stack
# passes (Welford mean/M2/count, or drizzle output/weight, plus working
# copies). Used only to *estimate* memory and refuse oversized stacks before
# allocating — a wrong guess just shifts the refusal threshold a little.
_PEAK_CANVAS_ARRAYS = 4
# Two-pass drizzle rejection holds more at once during pass 1: the value and
# value² drizzlers (img+wht each → 4 RGB-equivalents) plus the mean/tol maps
# being extracted (2) and per-channel temporaries (~1).
_PEAK_CANVAS_ARRAYS_DRIZZLE_REJECT = 7
_DEFAULT_STACK_BUDGET_GB = 12.0


def _available_memory_bytes() -> int | None:
    """Linux MemAvailable in bytes, or None if it can't be read."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


class StackMemoryBudget(NamedTuple):
    """The working-memory ceiling one stack is priced against, **and where the
    number came from**.

    The number on its own cannot be explained to anybody. Four different facts
    produce it, and they do not mean the same thing to whoever reads the
    sentence: only ``"available"`` — the default — makes the same target, with
    the same subs and the same options, come out differently on different days,
    and only ``"env"`` means the control the owner can actually reach is being
    ignored. So anything that *says* what the budget is (the refusal's advice,
    the Settings page) needs the source alongside it, or it ends up telling
    someone to change a number the run will not read.

    ``source`` is one of:

    ``"env"``
        ``ASTROSTACK_MAX_STACK_GB`` is set and parses — a deployment knob that
        silently beats the Settings value.
    ``"setting"``
        the user-facing Settings budget (``Settings.max_stack_memory_gb``).
    ``"available"``
        ~70 % of the RAM that happened to be free when this was asked. The
        default, and the only source that is not reproducible.
    ``"fallback"``
        this box's free memory could not be read, so a fixed default stands in.
    """

    bytes: float
    source: str


def resolve_stack_memory_budget(
    setting_gb: float | None = None,
) -> StackMemoryBudget:
    """How much working memory a single stack may use, and which source decided
    it. Precedence: the ``ASTROSTACK_MAX_STACK_GB`` env override (a
    deployment/container knob) wins, then an explicit ``setting_gb`` (the
    user-facing Settings value passed in by the webapp), then ~70% of
    currently-available RAM (leaving headroom for worker subprocesses, OS cache
    and the web app).

    One function, so the guard that refuses a run, the sentence that explains the
    refusal and the Settings page that offers to change it cannot come to
    different opinions about which number is in force.
    """
    override = os.environ.get("ASTROSTACK_MAX_STACK_GB")
    if override:
        try:
            return StackMemoryBudget(float(override) * 1e9, "env")
        except ValueError:
            pass
    if setting_gb is not None and setting_gb > 0:
        return StackMemoryBudget(float(setting_gb) * 1e9, "setting")
    avail = _available_memory_bytes()
    if avail:
        return StackMemoryBudget(avail * 0.7, "available")
    return StackMemoryBudget(_DEFAULT_STACK_BUDGET_GB * 1e9, "fallback")


def _stack_memory_budget_bytes(setting_gb: float | None = None) -> float:
    """Just the ceiling, for the dozen call sites that only need the number.
    :func:`resolve_stack_memory_budget` is the decision; this is a thin view of
    it, so there is still exactly one place the precedence lives."""
    return resolve_stack_memory_budget(setting_gb).bytes


def raise_the_budget_sentence(source: str) -> str:
    """The "…or give the stack more memory" clause, naming the control **in force**.

    The env override silently beats the Settings field, so an install that sets
    it must not be told to raise a number the run will not read — and, far more
    common, an install that does *not* set it must not be told to go and set a
    container environment variable when the app ships the same knob one click
    away. Every memory refusal and every memory step-down ends with this clause.
    """
    if source == "env":
        return ("raise ASTROSTACK_MAX_STACK_GB, which is set on this install "
                "and overrides the Settings budget")
    return ("raise the stack memory budget in Settings → Stacking → Memory "
            "(or ASTROSTACK_MAX_STACK_GB, which overrides it)")


def _min_max_reject_arrays(reject_count: int) -> int:
    """Canvas-plane count the ``MinMaxRejectAccumulator`` holds at once for a given
    reject count: ``sum`` + ``count`` + k min-planes + k max-planes = ``2 + 2k``.
    Charged in the memory estimate so a large k can't slip past the OOM guard."""
    return 2 + 2 * max(1, int(reject_count))


def _min_max_reject_runs(options: "StackOptions", n: int) -> bool:
    """Is the per-pixel **order-statistic** min/max reject the combine that will
    actually run — the one path that allocates the extra canvas planes and that
    ignores per-frame quality weights?

    Asked of :func:`combine_method` rather than re-derived, for the same reason
    the dispatcher and :func:`_records_rejection_map` are: the predicate
    ``min_max_reject and not drizzle and n >= 3`` used to be written out at nine
    separate sites in this module, and one of them (``weights_applied``) decides
    whether the finished stack *claims* its quality weighting was honoured. A
    gate that drives a sentence the user reads must not be a hand-written copy
    of a gate that has already drifted once (v0.323.1).

    Pass the *effective* options (post :func:`_resolve_auto_reject`), exactly as
    the dispatcher does — the question is what runs, not what was asked for.
    """
    return combine_method(options, n) == "min-max-reject"


def _records_rejection_map(options: "StackOptions", n: int) -> bool:
    """Will this run actually allocate a per-pixel rejection map?

    Only the two **data-driven** rejections record one, under exactly the
    conditions their own branches in :func:`run_stack` take: two-pass drizzle
    (``drizzle and drizzle_reject and n >= 4``) and κ-σ (``sigma_clip and
    n >= 4``, drizzle off, min/max not taking precedence). Everything else — a
    single-pass drizzle, a min/max reject whose drop is structural rather than
    data-driven, a plain mean, a stack too small to reject at all — records
    nothing and writes no sibling.

    Pass the *effective* options (post ``_resolve_auto_reject`` /
    ``_afford_drizzle_reject``), so the memory guard, the in-flight cap and the
    pre-submit estimate all charge the plane exactly when the run allocates it.

    The branch is asked of :func:`combine_method` rather than re-derived here,
    so a change to the dispatcher's gates cannot leave this mirror behind — the
    two used to carry the same three conditions written out twice.
    """
    if not options.record_rejection_map:
        return False
    combine = combine_method(options, n)
    if combine == "drizzle":
        return bool(options.drizzle_reject) and n >= 4
    return combine == "sigma-clip"


def _estimate_peak_bytes(dst_shape: tuple[int, int], *, drizzle: bool,
                         drizzle_scale: float,
                         drizzle_reject: bool = False,
                         reject_arrays: int = 0,
                         rejection_map: bool = False,
                         ) -> tuple[int, tuple[int, int]]:
    """Peak working-memory estimate for a stack and its post-drizzle output
    shape. ``dst_shape`` is (h, w) of the pre-drizzle canvas; drizzle multiplies
    each axis by ``drizzle_scale``. Returns ``(peak_bytes, (out_h, out_w))``.

    ``reject_arrays`` is the number of canvas planes a top/bottom-k min/max reject
    accumulator holds at once (see ``_min_max_reject_arrays``); it raises the array
    factor when a k>1 reject would need more than the baseline working set.

    ``rejection_map`` adds the one ``uint16`` **2-D** plane
    ``StackOptions.record_rejection_map`` allocates — charged at its true size
    (2 bytes/pixel, a sixth of an RGB float32 array) rather than rounded up to a
    whole array, so asking for the overlay can't push a run over the budget by
    six times what it actually costs.

    Shared by ``_guard_stack_memory`` (which refuses over-budget stacks) and
    ``estimate_stack`` (which surfaces the same number to the UI *before* a run
    is refused), so the warning and the guard can never disagree."""
    h, w = dst_shape
    if drizzle:
        s = max(1.0, float(drizzle_scale))
        # Match the *actual* drizzle canvas formula in
        # ``drizzle_path._compute_output_canvas`` (``int(round(dim·scale))``)
        # exactly, so the estimated/guarded output shape equals the file the run
        # really writes. The old ``int(dim·s + 1)`` over-stated each axis by up to
        # 1 px whenever ``dim·s`` was near-integer — harmless for the memory guard
        # (it only over-reserved) but it surfaced wrong ``output_w``/``output_h``
        # dimensions in the pre-run estimate the UI shows.
        out_h, out_w = int(round(h * s)), int(round(w * s))
    else:
        out_h, out_w = h, w
    out_pixels = out_h * out_w
    if drizzle and drizzle_reject:
        arrays = _PEAK_CANVAS_ARRAYS_DRIZZLE_REJECT
    else:
        arrays = max(_PEAK_CANVAS_ARRAYS, reject_arrays)
    need = out_pixels * 3 * 4 * arrays  # float32 RGB working arrays
    if rejection_map:
        need += out_pixels * 2  # one uint16 2-D drop-count plane
    return need, (out_h, out_w)


def _memory_bounded_in_flight(
    per_frame_shape: tuple[int, int],
    dst_shape: tuple[int, int],
    *,
    max_in_flight: int,
    drizzle: bool = False,
    drizzle_scale: float = 1.0,
    drizzle_reject: bool = False,
    reject_arrays: int = 0,
    rejection_map: bool = False,
    memory_budget_gb: float | None = None,
) -> int:
    """Cap the number of in-flight per-frame worker buffers so they can't exceed the
    RAM left over after the persistent canvas arrays the OOM guard already charged.

    ``_pass``/``_drizzle_pass`` keep up to ``max_in_flight`` reprojected/debayered
    frame buffers alive at once (``_imap_bounded``), each ~one **native reference
    frame** RGB float32 array (``per_frame_shape`` — independent of the drizzle
    scale, which enlarges only the canvas). :func:`_estimate_peak_bytes` — the
    number the OOM guard refuses on — charges only the canvas arrays and never this
    per-worker term, so on a many-core box with a large sensor those buffers can OOM
    a run the guard just certified "safe". Bounding ``max_in_flight`` to
    ``headroom // per_frame_bytes`` prevents that OOM at the cost of throughput only
    (never correctness). Never drops below 2 — a little pipelining is needed to
    overlap the parallel load with the serialised consumer — and is inert for the
    Seestar target (small frames / few cores keep the cap above ``max_workers·2``)."""
    h, w = per_frame_shape
    per_frame_bytes = int(h) * int(w) * 3 * 4  # native RGB float32 worker buffer
    if drizzle:
        # …plus the frame's float64 (x, y) drizzle pixmap, which the workers
        # now build alongside it (audit 2026-11-26, perf I-3).
        per_frame_bytes += int(h) * int(w) * 2 * 8
    if per_frame_bytes <= 0:
        return max_in_flight
    budget = _stack_memory_budget_bytes(memory_budget_gb)
    canvas_peak, _ = _estimate_peak_bytes(
        dst_shape, drizzle=drizzle, drizzle_scale=drizzle_scale,
        drizzle_reject=drizzle_reject, reject_arrays=reject_arrays,
        rejection_map=rejection_map)
    headroom = budget - canvas_peak
    cap = int(headroom // per_frame_bytes)
    return max(2, min(max_in_flight, cap))


def _largest_drizzle_scale_within_budget(
    dst_shape: tuple[int, int], *, drizzle_reject: bool, budget: int,
    max_scale: float, step: float = 0.1,
) -> float | None:
    """Largest drizzle scale (rounded down to ``step``, in [1.0, ``max_scale``))
    whose estimated peak memory stays within ``budget``. Used to turn an
    over-budget refusal into a one-click "use ×N instead" suggestion. Returns
    None when even ×1.0 drizzle exceeds the budget (drizzle can't help — the
    user must drop to the reference canvas or reject frames instead)."""
    # Memory grows ~ scale²; start from the analytic fit, then step down to be
    # exact against ``_estimate_peak_bytes`` (which carries +1 offsets and the
    # rejection-pass array factor the closed form ignores).
    peak_at_max, _ = _estimate_peak_bytes(
        dst_shape, drizzle=True, drizzle_scale=max_scale,
        drizzle_reject=drizzle_reject)
    if peak_at_max <= budget:
        return None  # the requested scale already fits — nothing to suggest
    ratio = budget / peak_at_max if peak_at_max else 0.0
    guess = max_scale * (ratio ** 0.5)
    # Round down to the step grid and clamp into [1.0, max_scale).
    s = min(max_scale, max(1.0, (int(guess / step) * step)))
    # Walk down until it genuinely fits (analytic guess can round high).
    while s >= 1.0:
        peak, _ = _estimate_peak_bytes(
            dst_shape, drizzle=True, drizzle_scale=s,
            drizzle_reject=drizzle_reject)
        if peak <= budget and s < max_scale:
            return round(s, 2)
        s = round(s - step, 2)
    return None


@dataclass
class MemoryFix:
    """The single least-destructive change that brings an over-budget stack within
    the memory budget, as a machine-actionable suggestion.

    ``kind`` names the lever so the same fix can be rendered as a one-click button
    on the Stack form *and* worded into the run-time refusal message (one source of
    truth, so pre-submit advice and the post-refusal error can never disagree):

    * ``"drizzle_scale"`` — set ``drizzle_scale`` to ``value`` (a smaller super-res
      scale on the 0.1 grid).
    * ``"reduce_outlier_passes"`` — set ``min_max_reject_count`` to 1 (drop the
      extra min/max outlier passes; ``value`` is ``None``).
    * ``"reference_canvas"`` — set ``mosaic_canvas`` to ``"reference"`` (crop a
      mosaic union canvas to the reference frame; ``value`` is ``None``).

    ``peak_bytes`` is the peak the run lands at *after* the change, computed from
    the same :func:`_estimate_peak_bytes` the guard refuses on."""

    kind: str
    value: float | None
    peak_bytes: int


def _memory_fix_sentence(fix: MemoryFix) -> str:
    """The imperative clause naming ``fix`` for the run-time refusal message
    (e.g. ``"lower the drizzle scale to ×1.5"``). Kept beside :class:`MemoryFix`
    so the pre-submit button and the error string stay worded consistently."""
    if fix.kind == "drizzle_scale":
        return f"lower the drizzle scale to ×{fix.value:g}"
    if fix.kind == "reduce_outlier_passes":
        return "lower Extra outlier passes to 1"
    if fix.kind == "reference_canvas":
        return "switch Canvas mode to 'reference'"
    return ""  # unreachable — every kind above is enumerated


def _best_memory_fix(
    dst_shape: tuple[int, int], ref_shape: tuple[int, int] | None, *,
    is_mosaic: bool, drizzle: bool, drizzle_scale: float,
    drizzle_reject: bool, reject_arrays: int, min_max_reject_count: int,
    budget: int, rejection_map: bool = False,
) -> MemoryFix | None:
    """The single least-destructive concrete change that brings an over-budget
    stack within ``budget`` — a :class:`MemoryFix` — or ``None`` when no one lever
    obviously fits (the caller then keeps the generic four-lever guidance).

    A beginner on a RAM-capped NAS gets no help from "reduce drizzle scale, switch
    canvas, reject frames, or raise the budget" — they can't tell *which* one, or
    *how far*. This names the specific lever and the memory it lands at, computed
    from the same :func:`_estimate_peak_bytes` the guard refuses on, so the named
    "fits at ~X GB" can never disagree with the threshold. Both the pre-submit
    :func:`estimate_stack` and the run-time :func:`_guard_stack_memory` call this,
    so the one-click fix the UI offers and the refusal message always agree."""
    # Drizzle on → the only in-family lever is a smaller super-res scale (matches
    # estimate_stack's ``suggested_drizzle_scale``). If even ×1.0 can't fit, there
    # is no clean single fix — fall back to the generic guidance.
    if drizzle:
        s = _largest_drizzle_scale_within_budget(
            dst_shape, drizzle_reject=drizzle_reject, budget=budget,
            max_scale=float(drizzle_scale))
        if s is not None:
            peak, _ = _estimate_peak_bytes(
                dst_shape, drizzle=True, drizzle_scale=s,
                drizzle_reject=drizzle_reject, rejection_map=rejection_map)
            return MemoryFix("drizzle_scale", s, int(peak))
        return None
    # Non-drizzle levers, least-destructive first. Dropping extra outlier passes
    # (k>1 → the proven single min/max) costs only a little trail rejection; the
    # reference canvas crops a mosaic's field, a bigger change, so it's tried last.
    if reject_arrays > _min_max_reject_arrays(1) and min_max_reject_count > 1:
        peak, _ = _estimate_peak_bytes(
            dst_shape, drizzle=False, drizzle_scale=1.0,
            reject_arrays=_min_max_reject_arrays(1), rejection_map=rejection_map)
        if peak <= budget:
            return MemoryFix("reduce_outlier_passes", None, int(peak))
    if is_mosaic and ref_shape is not None:
        peak, _ = _estimate_peak_bytes(
            ref_shape, drizzle=False, drizzle_scale=1.0,
            reject_arrays=reject_arrays, rejection_map=rejection_map)
        if peak <= budget:
            return MemoryFix("reference_canvas", None, int(peak))
    return None


def _guard_stack_memory(dst_shape: tuple[int, int], *, drizzle: bool,
                        drizzle_scale: float,
                        drizzle_reject: bool = False,
                        reject_arrays: int = 0,
                        ref_shape: tuple[int, int] | None = None,
                        is_mosaic: bool = False,
                        min_max_reject_count: int = 1,
                        rejection_map: bool = False,
                        memory_budget_gb: float | None = None) -> None:
    """Refuse a stack whose output canvas would blow the memory budget instead
    of letting it OOM-kill the whole process. ``dst_shape`` is (h, w) of the
    pre-drizzle canvas; drizzle multiplies each axis by ``drizzle_scale``.

    When one concrete lever would make the run fit (:func:`_best_memory_fix`), the
    refusal names *that* change and the memory it lands at, so a beginner on a
    RAM-capped box gets an actionable next step instead of a generic list."""
    h, w = dst_shape
    need, _ = _estimate_peak_bytes(dst_shape, drizzle=drizzle,
                                   drizzle_scale=drizzle_scale,
                                   drizzle_reject=drizzle_reject,
                                   reject_arrays=reject_arrays,
                                   rejection_map=rejection_map)
    resolved = resolve_stack_memory_budget(memory_budget_gb)
    budget = resolved.bytes
    if need > budget:
        fix = _best_memory_fix(
            dst_shape, ref_shape, is_mosaic=is_mosaic, drizzle=drizzle,
            drizzle_scale=drizzle_scale, drizzle_reject=drizzle_reject,
            reject_arrays=reject_arrays, rejection_map=rejection_map,
            min_max_reject_count=min_max_reject_count, budget=int(budget))
        # The closing clause names whichever budget control the run actually
        # reads (:func:`raise_the_budget_sentence`). This line is shown verbatim
        # under the Jobs page's plain-language translation, so it is where a
        # beginner on a RAM-capped box learns what to change.
        raise_it = raise_the_budget_sentence(resolved.source)
        if fix is not None:
            advice = (f"To fit, {_memory_fix_sentence(fix)} "
                      f"(~{fix.peak_bytes / 1e9:.1f} GB), or {raise_it}.")
        else:
            advice = ("Reduce drizzle scale, switch Canvas mode to 'reference', "
                      f"reject outlier/off-target frames, or {raise_it}.")
        raise MemoryError(
            f"stack output canvas {w}×{h}"
            + (f" ×{drizzle_scale:g} drizzle" if drizzle else "")
            + (" with outlier rejection" if (drizzle and drizzle_reject) else "")
            + f" needs ~{need / 1e9:.1f} GB of working memory, over the "
            f"~{budget / 1e9:.1f} GB budget. " + advice
        )

log = logging.getLogger(__name__)


@dataclass
class StackOptions:
    """User-configurable knobs for one stack run."""

    sigma_clip: bool = True
    sigma_kappa: float = 3.0
    # Min/max (extremes) rejection: an order-statistic alternative to κ-σ that
    # drops exactly one per-pixel minimum and maximum before averaging, so it
    # removes a lone satellite/plane trail or hot/cold sample *even in a small
    # stack* where κ-σ mathematically can't (a lone outlier's deviation stays
    # below κ for n<11). Single streaming pass; needs ≥3 frames to spare two
    # samples (falls back to a plain mean per pixel below that). Ignores quality
    # weights (it's an order statistic). Off by default; when on it takes
    # precedence over ``sigma_clip`` on the standard (non-drizzle) path.
    min_max_reject: bool = False
    # How many per-pixel extremes to drop *per side* when ``min_max_reject`` is on.
    # 1 = the classic single min/max drop (today's behaviour). Raise it to clip
    # multiple trails crossing one pixel across a session (k=3 → up to 3 satellite/
    # plane trails). Applied only where a pixel has ≥ 2k+1 samples; below that it
    # degrades to the proven single min/max drop. Costs 2k canvas planes (charged
    # in the memory guard). Kept small — the Stack form bounds it at 5.
    min_max_reject_count: int = 1
    # Auto-pick the outlier-rejection method from the number of subs, so a
    # beginner never has to know κ-σ vs min/max. When on (and not drizzling), it
    # resolves — per :func:`_resolve_auto_reject` — to order-statistic min/max on
    # small stacks (where κ-σ is mathematically blind to a lone satellite/plane
    # trail: a point's z-score against stats that include it stays below κ until
    # ~11 frames) and to weight-respecting κ-σ once the stack is large enough for
    # it to bite. Off by default → existing configs and run records are
    # byte-for-byte unchanged; a run with it off ignores it entirely. Overrides
    # the ``sigma_clip``/``min_max_reject`` toggles when set. No-op on the drizzle
    # path (drizzle has its own two-pass rejection).
    auto_reject: bool = False
    # Record *where* outlier rejection dropped samples, not just how many: a
    # per-pixel ``uint16`` drop count written beside the picture as
    # ``{base}_rejected.fits``, which the app overlays on the finished image so
    # the user can see the satellite trails and cosmic rays that were cleaned out
    # for them. Purely observational — it watches the same keep/drop decision the
    # combine already applied, so a run with it on is pixel-identical to one with
    # it off. Costs one extra 2-bytes-per-pixel canvas plane, charged through the
    # OOM guard, which is why it is **opt-in** rather than always on.
    #
    # Recorded on the two rejection paths whose decision is *data-driven* — κ-σ
    # and two-pass drizzle — and deliberately **not** on min/max, whose drop is
    # structural (every pixel with ≥3 samples loses exactly 2k of them, see
    # ``MinMaxRejectAccumulator.rejection_counts``): a map of that is a flat wash
    # over the whole canvas, which would tell the user nothing and imply damage
    # that isn't there. A run that records nothing simply writes no sibling, and
    # every consumer reads that as "no overlay available".
    record_rejection_map: bool = False
    background_flatten: bool = True
    background_box_size: int = 128
    # 'per_channel' (default, good for star fields and small targets)
    # 'luminance'   (preserves colour on extended emission nebulas)
    background_mode: str = "per_channel"
    # Which per-frame sky surface ``background_flatten`` fits (roadmap 1.0 M2
    # item 1; :mod:`seestack.bg.gentle`). "mesh" — today's 128 px box grid, and
    # the default, so every existing config and run record is byte-for-byte
    # unchanged. "plane" / "quadratic" — the opt-in gentle models: one low-order
    # surface per channel, which removes the changing light-pollution tilt but
    # cannot bend into a large nebula. "plane" leaves the sky's curvature
    # (vignetting, with no flats) in the stack; "quadratic" takes it out per sub
    # at some cost to a big nebula. When ``final_gradient_removal`` is on, a
    # gentle single-field run uses the masked low-order final model rather than
    # the box grid. Awaiting the owner's A/B pick (R4/R8).
    background_model: str = "mesh"
    # Hot / cold pixel suppression: median-residual filter, ~10ms/frame.
    suppress_hot_pixels: bool = True
    hot_pixel_sigma: float = 5.0
    # Quality-weighted stack: weight each frame by FWHM / star_count / sky.
    quality_weighted: bool = False
    # Photometric (multiplicative) normalization: gain-match each frame's signal
    # to the run's median transparency before combining, so haze/airmass flux
    # variation across a multi-night session doesn't inflate the rejection spread
    # or let hazy nights dim the result. Derived from each frame's own
    # ``transparency_score``, bounded, neutral fallback, off by default.
    # Independent of (and composes with) ``quality_weighted``.
    photometric_normalize: bool = False
    # Cross-panel gain matching for a **mosaic**, measured in the panel overlaps
    # (``seestack.stack.overlapgain``). The pass above can only match a panel
    # against itself, so a panel shot entirely through haze stays dim; this one
    # matches it to its neighbours using the sky they share. Read only on a
    # mosaic canvas — a single-field stack ignores it entirely — and it stands
    # itself down (changing nothing) whenever the overlap evidence is thin.
    panel_gain_match: bool = True
    # Lucky imaging: keep only the top X% of frames by FWHM. 1.0 = keep all.
    lucky_fraction: float = 1.0
    # Final-stack gradient removal with object masking (post-stack pass).
    final_gradient_removal: bool = False
    final_gradient_mode: str = "per_channel"  # 'per_channel' | 'luminance'
    final_gradient_box_size: int = 256
    # Sub-pixel alignment refinement (phase correlation against ref patch).
    subpixel_refine: bool = False
    # Save an autostretched preview PNG every N frames during pass 1. Useful
    # for 10k-frame runs so the user can peek at progress. 0 disables.
    quick_look_interval: int = 0
    # Keep a short "watch your picture come together" progress reel: a handful
    # of evenly-spaced autostretched snapshots collected during pass 1 and
    # assembled into a small looping animation next to the master. Off by
    # default (byte-for-byte unchanged output when off); a friendly beginner
    # extra, purely downstream of the finished stack.
    save_progress: bool = False
    # Photometric color calibration (post-stack).
    color_calibration: bool = False
    # 'gray_star' is the only offered mode; 'gaia' is retired (v0.418.0) and still
    # accepted from an old run record — it solves gray-star and says so. See
    # MODE_GAIA in seestack/post/color_cal.py.
    color_calibration_mode: str = "gray_star"
    max_workers: int | None = None  # default: os.cpu_count()
    output_name: str = "master"
    use_gpu: bool | None = None  # None = auto-detect
    # 'linear' (default, like DSS): TIFF preserves linear data, dark on screen
    # 'autostretch': TIFF gets a gentle stretch for direct viewing
    tiff_mode: str = "linear"
    # Drizzle is an alternate stacking path. When enabled it overrides
    # ``sigma_clip`` (drizzle does its own one-pass accumulation).
    drizzle: bool = False
    drizzle_pixfrac: float = 0.8
    drizzle_scale: float = 1.5  # 1.0 = same res as ref, 2.0 = full super-res
    drizzle_kernel: str = "square"
    # Two-pass drizzle outlier rejection: pass 1 drizzles values + squares to
    # get per-output-pixel mean/σ of the contributions, pass 2 re-drizzles
    # zero-weighting contributions outside mean ± sigma_kappa·σ. Removes
    # satellites/plane trails/cosmic rays that single-pass drizzle keeps, at
    # roughly 2–3× the stacking time. Needs ≥4 frames.
    drizzle_reject: bool = False
    # Output canvas mode:
    #   'auto'      — union-of-footprints canvas when frames span more than
    #                 one Seestar field (a mosaic), reference frame otherwise.
    #   'union'     — always use the union-of-footprints canvas.
    #   'reference' — always crop to the reference frame's footprint.
    mosaic_canvas: str = "auto"
    # Stack the accepted subs no plate solve could place, by matching their star
    # patterns to the reference sub (:mod:`seestack.align.starmatch`). ``run_stack``
    # combines only accepted **and** solved frames, so on a faint or star-poor
    # field — where ASTAP fails on most subs — hundreds of good subs sit unused and
    # the picture is the handful that happened to solve. **Off by default:** it is a
    # new registration path, the position it gives a sub is derived from a
    # neighbour rather than verified against the sky, and it costs one extra read
    # per un-located sub. Stands down on a mosaic canvas (the reference's stars are
    # only on one panel) and refuses any sub whose stars do not clearly match, which
    # leaves it exactly as unused as it is today.
    star_match_unsolved: bool = False
    # Mono stacking: treat each raw frame as a single-channel luminance image
    # (no debayer) and stack it into a grayscale result. For mono cameras and
    # filtered (L / R / G / B / narrowband) subs. Off = OSC debayer (default).
    mono: bool = False
    # Dark/flat calibration. Server-side filesystem paths to master FITS frames
    # (resolved from the calibration store by the webapp — never user input).
    # None disables that correction. Applied to the raw Bayer mosaic per frame.
    dark_path: str | None = None
    flat_path: str | None = None
    # Optional dark/bias matched to the flat's exposure. Subtracted from the
    # flat before normalising for a more correct flat (a "flat-dark"). Only used
    # when ``flat_path`` is also set. Server-resolved path, never client input.
    flat_dark_path: str | None = None
    # Optional master bias subtracted from the *lights* as the readout pedestal,
    # for the bias+flat (no dark) workflow — ``(light − bias) / flat``. Ignored
    # when ``dark_path`` is set (a dark already contains the bias, so both would
    # double-subtract it). Server-resolved path, never client input.
    bias_path: str | None = None
    # Exposure-scale a master dark whose exposure differs from the lights:
    # ``dark = bias + (dark − bias)·(t_light / t_dark)``. Needs a master bias
    # (to hold the readout pedestal fixed) and known exposures; falls back to the
    # unscaled dark otherwise. Off by default. Lets a dark library shot at one
    # exposure still calibrate subs at another.
    scale_dark_to_light: bool = False
    # Derive a **sensor defect map** from the master dark (or, with no dark, the
    # master bias) and repair those photosites in every sub, in the raw Bayer
    # domain before debayer — see :mod:`seestack.calibrate.defects`. A hot or
    # dead pixel is bright/stuck in every dark regardless of where the scope
    # pointed, so this fixes exactly the broken pixels and can never touch a
    # star, unlike the always-on blind per-frame local-median filter that runs
    # after debayer. Needs a master dark or bias; off by default, so an existing
    # run record and every run that doesn't ask for it are byte-for-byte
    # unchanged.
    repair_sensor_defects: bool = False
    # Learn a **hot/dead-pixel map from this run's own subs** (no dark needed) and
    # repair those photosites in the raw Bayer data before debayer, in every pass
    # that reads subs — see :mod:`seestack.calibrate.learned_defects` (roadmap 1.0
    # M2 item 2). The map is cached in the target's ``cache/`` folder. Refused
    # (nothing repaired) when the subs did not move on the sky. Composes with
    # ``repair_sensor_defects`` (the two maps are united). Off by default →
    # byte-for-byte unchanged; awaiting the owner's A/B pick. The per-frame
    # ``suppress_hot_pixels`` filter is unaffected and still runs.
    learned_hot_pixel_map: bool = False
    # **Posture, not a knob:** True when *nobody is watching this run* — the
    # walk-away chains (watcher auto-stack, "Process target") set it; the manual
    # Stack form, the desktop app and reprocess-all never do. It is not a user
    # setting: it has no form descriptor (it lives in ``NON_FORM_KEYS``), a client
    # can't set it (``webapp.pipeline._stack_target`` writes it last, after every
    # merge), and it changes no picture on its own.
    #
    # It exists because several decisions in here are a genuine fork on *that*
    # question and nothing else: when a user is sitting in front of the Stack form
    # and the run doesn't fit in memory, refusing with one concrete fix ("lower the
    # drizzle scale to ×1.3") is the *better* outcome — they click it and get the
    # picture they asked for. At 3 a.m. with nobody there, the identical refusal
    # produces no picture at all on a target that made one yesterday. Before this
    # flag, ``_afford_drizzle_reject`` read ``auto_reject`` as the proxy for
    # "unattended", which is wrong: ``get_stack_defaults`` seeds ``auto_reject=True``
    # into the *manual form* for a never-configured target, so a watching beginner
    # posted it too and was quietly degraded instead of being told the fix.
    # Off by default → every existing run record, config and desktop run is
    # byte-for-byte unchanged.
    unattended: bool = False
    # **Posture, not a knob** (the same kind of flag as ``unattended`` above, and
    # it lives in ``NON_FORM_KEYS`` for the same reason): may this run decide
    # *for itself* whether to drizzle? The owner noticed his pictures come out at
    # the sensor's own resolution, asked whether drizzle is ever used — it never
    # was, ``drizzle`` defaults off and no unattended path set it — and chose
    # "Auto, when worth it" (2026-10-12).
    #
    # It is a posture rather than a setting because it says only *who decides*.
    # The decision itself is :mod:`seestack.stack.autodrizzle`'s, taken inside
    # ``run_stack`` from the real output canvas: how many subs land on one of its
    # pixels, whether they actually moved sub-pixel between frames, and whether
    # the super-resolved canvas fits the memory budget. ``webapp.walkaway``
    # writes it, only on a run nobody is watching and only when the merged
    # options expressed **no** ``drizzle`` choice — so an explicit ``drizzle`` in
    # the owner's global or per-target saved defaults always wins, on *or* off.
    #
    # Off by default → every existing run record, config and desktop run is
    # byte-for-byte unchanged, and the only thing that turns it on is the
    # owner-approved ``Settings.auto_drizzle``.
    auto_drizzle: bool = False
    # "Add new subs to the last stack" (:mod:`seestack.stack.incremental`). When
    # on, a standard κ-σ or weighted-mean stack of a single field saves its
    # running sums beside the outputs (``{base}_incremental.npz``, ~64 bytes per
    # canvas pixel before compression), and the next run reads only the subs
    # that are new since then instead of every sub again. Anything that would
    # make that answer differ from a real re-stack — changed options, a sub
    # un-accepted since, another reference, a canvas that moved, a mosaic,
    # drizzle — makes the run an ordinary full stack instead, which saves fresh
    # state. Off by default: a per-target choice the owner makes ("Save as
    # defaults"), so every existing config, run record and output is unchanged.
    incremental: bool = False

    def background_options(self) -> BackgroundOptions:
        return BackgroundOptions(
            box_size=self.background_box_size,
            enabled=self.background_flatten,
            mode=self.background_mode,
            model=self.background_model,
        )


@dataclass
class StackResult:
    """Outcome of a stack run."""

    output_dir: Path
    fits_path: Path
    tiff_path: Path
    preview_path: Path
    n_frames_used: int
    canvas_shape: tuple[int, int]
    coverage_min: int
    coverage_max: int
    options: StackOptions
    cancelled: bool = False
    errors: list[str] = field(default_factory=list)
    # Frames dropped (and flagged rejected) for a bad plate-solve that would
    # have flung the mosaic canvas across the sky. Human-readable labels.
    excluded_frames: list[str] = field(default_factory=list)
    # Honest frame accounting for the finished stack: how many subs the stacker
    # *attempted* to combine (post lucky/mosaic-outlier filtering) and how many of
    # those could not be aligned (load failure, or a footprint that missed the
    # canvas — usually a stray sub from another target or a bad plate-solve).
    # ``n_offered - n_align_failed == n_frames_used``. Both 0 on a cancelled /
    # nothing-aligned run that returns before the passes complete.
    n_offered: int = 0
    n_align_failed: int = 0
    # Of ``n_align_failed``, how many were simply **not on disk** when the run
    # started — neither the Stage-1 cache nor the original source file existed
    # (a cleared cache while the originals sit on an offline NAS share, an
    # unmounted drive, moved files). A subset of ``n_align_failed``, measured by
    # a cheap stat() preflight over the same frame list the passes iterate, so a
    # walk-away stack can say "142 of your 500 subs couldn't be read" instead of
    # blaming alignment for a storage problem. 0 when everything was readable.
    n_unreadable: int = 0
    # How many distinct subs raised an error while a pass was reading/aligning
    # them — the counted form of ``errors``, which is a list of raw per-file
    # strings nothing ever showed the user. Different from ``n_unreadable``
    # (whose file wasn't on disk at all): these files existed and then failed
    # mid-read, which is what a flaking share or a bad sector looks like.
    # ``n_read_recovered`` is the subset a two-pass run's *other* pass read fine
    # and combined anyway, so their light is in the picture (the same frames
    # whose error line ``_mark_recovered_errors`` qualifies). Both 0 on a healthy
    # run, which is every run with an empty ``errors`` list.
    n_read_errors: int = 0
    n_read_recovered: int = 0
    # How many contributing subs sub-pixel refine had to leave *only roughly
    # aligned* (its measured shift exceeded ``SUBPIXEL_SHIFT_CAP_PX``, so the
    # frame stacked unshifted → possibly soft/doubled stars). 0 when refine was
    # off. Observational only — it never changes which frames contribute.
    n_roughly_aligned: int = 0
    # How many contributing subs were placed by matching their **star patterns** to
    # the reference sub, rather than by a plate solve of their own — the subs
    # ``star_match_unsolved`` brought in. 0 whenever that option is off, which is
    # every run by default. Reported because a stack whose depth came partly from
    # derived positions should say so.
    n_star_matched: int = 0
    # The new ``stack_runs`` row id for this run (None if history recording was
    # skipped — e.g. a cancelled run — or failed). Lets callers deep-link the
    # finished run's editor instead of just its target's History list.
    run_id: int | None = None
    # The outlier-rejection tally, mirrored from the persisted run record so a
    # caller (e.g. the Jobs "Process target" result) can name the invisible
    # clean-up without re-reading the run row. ``rejection_mode`` is one of
    # ``"sigma-clip"`` / ``"min-max-reject"`` / ``"drizzle-reject"``; both are
    # None when no rejection pass ran (a plain-mean stack) — exactly the same
    # gate the ``stack_runs`` columns use.
    rejection_mode: str | None = None
    rejection_fraction: float | None = None
    # Advisory (non-fatal) mismatches between the master dark and the lights it
    # calibrated — a dark shot at a different exposure or a very different sensor
    # temperature over/under-subtracts its pedestal on *every* frame. These used
    # to go only to the server log, which nobody running a walk-away stack reads,
    # so a quietly mis-calibrated picture arrived with nothing to explain it.
    # Plain-language sentences straight from ``CalibrationMasters
    # .calibration_warnings`` (the wording lives there, once). Empty when the dark
    # matches, when no dark was applied, or when the headers didn't say.
    calibration_warnings: list[str] = field(default_factory=list)
    # ``StackOptions.incremental`` only: how many subs this run *added* to the
    # last stack's saved sums (None when it was a full stack), and — when the
    # option was on but a full stack ran — the plain-language reason why.
    incremental_added: int | None = None
    incremental_reason: str | None = None


@dataclass
class PrintPlan:
    """What the stack these settings describe would **print** at, said before it
    is run.

    ``printexport`` can already tell a *finished* picture the largest paper it
    fills sharply and what it would take to reach the next size up — but by then
    the canvas is fixed and the one lever that sets it (Drizzle) is a knob on a
    form the user has already left. This is the same answer in the tense that can
    still change the outcome: megapixels turned into a paper size, plus the
    concrete drizzle scale that would reach one size bigger.

    ``bigger_*`` are all None whenever there is nothing honest to offer: the
    output already fills the largest paper, the gap needs more super-resolution
    than :data:`~seestack.printexport.DRIZZLE_MAX_USEFUL_SCALE`, or the bigger
    canvas would not fit the memory budget (the estimate's own over-budget
    verdict owns that case — this must never talk past it)."""

    # The largest paper the output would print sharply at, None when the canvas
    # is too small for even the smallest size offered.
    name: str | None
    dpi: int | None
    text: str                          # the finished plain-language sentence
    bigger_name: str | None = None     # the next paper size up…
    bigger_drizzle_scale: float | None = None   # …and the scale that reaches it
    bigger_text: str | None = None


def _print_plan(out_w: int, out_h: int, dst_shape: tuple[int, int], *,
                drizzle: bool, drizzle_scale: float, drizzle_reject: bool,
                rejection_map: bool, budget: int) -> PrintPlan:
    """Turn a pre-run output canvas into :class:`PrintPlan` (see there).

    The drizzle scale offered is *verified*, not derived and hoped for: the
    candidate is stepped up the same 0.1 grid the form uses until the canvas it
    really produces qualifies for the paper, so the sentence can't promise a size
    the run would just miss. It is dropped entirely when the canvas at that scale
    would exceed ``budget``, so the nudge never argues with the memory guard."""
    from seestack.printexport import DRIZZLE_MAX_USEFUL_SCALE, bigger_print, print_options

    options = print_options(out_w, out_h)
    best = options[0] if options else None
    if best is not None:
        text = f"This stack would print sharply up to {best.name}."
    else:
        text = ("This stack won't have enough pixels for a sharp print — that "
                "takes more resolution (Drizzle, or shooting a mosaic), not "
                "more subs.")
    plan = PrintPlan(name=(best.name if best else None),
                     dpi=(best.dpi if best else None), text=text)

    nxt = bigger_print(out_w, out_h)
    if nxt is None:
        return plan
    # Output = canvas × scale, so reaching ``nxt.scale`` times more detail per
    # side means multiplying whatever scale is set now (×1.0 when drizzle is off).
    current = float(drizzle_scale) if drizzle else 1.0
    step = 0.1
    candidate = math.ceil(current * nxt.scale / step) * step
    while round(candidate, 2) <= DRIZZLE_MAX_USEFUL_SCALE + 1e-9:
        candidate = round(candidate, 2)
        peak, (cand_h, cand_w) = _estimate_peak_bytes(
            dst_shape, drizzle=True, drizzle_scale=candidate,
            drizzle_reject=drizzle_reject, rejection_map=rejection_map)
        if any(o.name == nxt.name
               for o in print_options(cand_w, cand_h)):
            if int(peak) > budget:
                return plan     # the memory verdict owns this case, not us
            verb = (f"Raising Drizzle to ×{candidate:g}" if drizzle
                    else f"Turning Drizzle on at ×{candidate:g}")
            return replace(
                plan, bigger_name=nxt.name, bigger_drizzle_scale=candidate,
                bigger_text=(f"{verb} would print it at {nxt.name} instead — "
                             "super-resolution needs plenty of well-dithered "
                             "subs to pay off."))
        candidate += step
    return plan


@dataclass
class StackEstimate:
    """A dry-run sizing of a stack: the output canvas it would produce and the
    peak working memory it would need — computed without stacking anything, so
    the UI can warn ("Drizzle ×2 → ~7680×4320, ≈2.1 GB peak, over budget")
    *before* a run is submitted and refused."""

    n_frames: int
    canvas_w: int          # pre-drizzle canvas width
    canvas_h: int          # pre-drizzle canvas height
    output_w: int          # post-drizzle output width
    output_h: int          # post-drizzle output height
    is_mosaic: bool        # union-of-footprints canvas (spans >1 field)
    peak_bytes: int
    budget_bytes: int
    would_exceed: bool     # peak_bytes > budget_bytes → run would be refused
    # When a drizzle run would_exceed the budget, the largest drizzle scale
    # (< the requested one) whose peak still fits — a one-click "use ×N instead"
    # the UI can offer. None when drizzle is off, the run already fits, or even
    # ×1.0 drizzle exceeds (drizzle can't rescue it).
    suggested_drizzle_scale: float | None = None
    # When a NON-drizzle mosaic (union canvas) run would_exceed the budget,
    # whether the reference-frame canvas alone would fit — a one-click "use the
    # reference canvas instead" the UI can offer (the drizzle-off mirror of
    # ``suggested_drizzle_scale``). False when drizzle is on, the run already
    # fits, it isn't a mosaic, or even the reference canvas exceeds the budget.
    suggested_reference_canvas: bool = False
    # The single least-destructive one-click fix (with the memory it lands at)
    # that brings an over-budget run within the budget — the *same*
    # :class:`MemoryFix` the run-time refusal message names, so the pre-submit
    # button and the error can never disagree. It also covers a lever the two
    # coarse fields above miss (dropping extra min/max outlier passes on a
    # non-drizzle stack). None when the run fits or no single lever obviously does.
    memory_fix: MemoryFix | None = None
    # What this canvas would *print* at, and the drizzle scale that would reach
    # one size bigger — the megapixel count in the unit a human actually wants,
    # said at the one moment the lever is still on screen. Never contradicts the
    # memory verdict (see :class:`PrintPlan`).
    print_plan: PrintPlan | None = None
    # On a mosaic, how many subs land on a pixel of its **thinnest substantial
    # panel** (:func:`auto_reject_depth`) — the count every outlier-rejection
    # threshold is really about, and the one the Stack form's "can this remove a
    # satellite trail?" warning has to answer for. None on a single field, where
    # it is simply ``n_frames``. Additive with a default, so an older caller that
    # never sets or reads it is unaffected.
    panel_depth: int | None = None


def kappa_min_frames(kappa: float) -> int:
    """Smallest frame count at which κ-σ can reject a *lone* outlier.

    A single point's z-score against statistics that still include it is at most
    ``(n−1)/√n``; that first reaches ``κ`` at ``n = ⌈((κ+√(κ²+4))/2)²⌉``. Below
    this, κ-σ is mathematically blind to a lone satellite/plane trail, so
    ``auto`` uses the order-statistic min/max drop (which removes an extreme even
    at n=3) instead. Floored at 3 (min/max needs ≥3 to spare two samples).

    Public because it is also the honest answer to "could this stack's rejection
    have removed anything?" — ``seestack.stackhealth`` reads it to tell a user
    whose small stack ran κ-σ that the pass could not, mathematically, have
    clipped a lone satellite trail. One definition, so the note and the
    method-picker can never disagree."""
    u = (kappa + math.sqrt(kappa * kappa + 4.0)) / 2.0
    return max(3, int(math.ceil(u * u)))


def auto_reject_method(kappa: float, n: int) -> str:
    """Which concrete method ``auto_reject`` picks for an ``n``-frame stack:
    ``"sigma_clip"`` or ``"min_max"``.

    Public because the Stack form has to be able to *say* which one will run —
    with "Auto outlier removal" on, the sigma-clip / min-max toggles below it
    are overridden, and a form that still shows them as live tells a beginner
    the opposite of what happens. One definition, read by both the picker
    (:func:`_resolve_auto_reject`) and the form, so they cannot disagree.

    ``auto_reject_switch_frames`` is the smallest ``n`` this returns
    ``"sigma_clip"`` at — the number the form quotes as "switches at ~N"."""
    use_kappa = n >= kappa_min_frames(kappa)
    # κ-σ's own dispatch needs ≥4 frames (see :func:`_resolve_auto_reject`).
    if use_kappa and n < 4:
        use_kappa = False
    return "sigma_clip" if use_kappa else "min_max"


def auto_reject_switch_frames(kappa: float) -> int:
    """The frame count at which :func:`auto_reject_method` switches from
    ``min_max`` to ``sigma_clip`` — both of its floors folded into one number."""
    return max(4, kappa_min_frames(kappa))


def combine_method(options: "StackOptions", n: int) -> str:
    """Which combine ``run_stack``'s dispatcher will actually run for ``n``
    candidate frames: ``"drizzle"``, ``"min-max-reject"``, ``"sigma-clip"`` or
    ``"mean"``.

    These gates (``min_max_reject and n >= 3``, ``sigma_clip and n >= 4``) are
    not a description of the dispatcher — ``run_stack`` branches on this
    function's answer, and so does :func:`_records_rejection_map`. Below those
    counts a run silently falls through to a plain mean with **no rejection pass
    at all**, so a 3-frame stack with sigma-clip ticked combines as ``"mean"``.

    Pass the *effective* options (post :func:`_resolve_auto_reject`) — the label
    describes what runs, not what was asked for. Public because the header
    provenance (``STACKER``) and the Stack form both have to name it, and a form
    that names a different method than the FITS card records is the shape of
    mistake this project keeps finding."""
    if options.drizzle:
        return "drizzle"
    # ``MIN_MAX_MIN_FRAMES`` rather than the literal 3: this branch *is* the
    # definition of "min/max runs", and the constant below is what four other
    # sentences — the rejection-reach verdict, the stack-health note, the Jobs
    # card and the Stack form's weighting caution — quote as the count it
    # switches at. Naming it here means they cannot drift from the switch by a
    # literal edit. (The sigma-clip floor below stays spelled out: the nearby
    # ``DRIZZLE_REJECT_MIN_FRAMES`` is the *drizzle* pass's own floor, a
    # different claim that happens to share the number.)
    if options.min_max_reject and n >= MIN_MAX_MIN_FRAMES:
        return "min-max-reject"
    if options.sigma_clip and n >= 4:
        return "sigma-clip"
    return "mean"


#: Smallest stack a per-pixel *order-statistic* rejection can run on — min/max
#: has to spare a sample at each end and still have one left to average.
MIN_MAX_MIN_FRAMES = 3

#: Smallest stack the two-pass **drizzle** rejection dispatches on, i.e. the
#: floor :func:`_afford_drizzle_reject` and :func:`_records_rejection_map` both
#: gate their ``n >= 4`` on. Named here so :func:`rejection_reach` can say
#: "the pass does not even run" without writing the literal a fifth time.
#: *Dispatching* is not the same as *reaching* — see :func:`rejection_reach`,
#: where the honest bound is :func:`kappa_min_frames`.
DRIZZLE_REJECT_MIN_FRAMES = 4


# The smallest population that counts as a real mosaic panel when auto-reject
# sizes its method. Set to ``MIN_MAX_MIN_FRAMES`` on purpose: a group thinner
# than that cannot be helped by *either* method (neither can spare two samples),
# so it cannot change the answer — and using the same floor stops one stray
# mis-solved sub from posing as a one-frame "panel" and demoting a deep mosaic.
AUTO_REJECT_PANEL_MIN_FRAMES = MIN_MAX_MIN_FRAMES

# Grid the pointings are snapped to before clustering, in degrees — see the
# "Cost" note in :func:`auto_reject_depth`. An order of magnitude below
# ``PANEL_LINK_DIST_DEG`` (0.25°) and well below a Seestar dither, so it collapses
# thousands of subs to a handful of distinct pointings without moving any
# clustering decision that wasn't already a coin flip.
_POINTING_GRID_DEG = 0.02


def auto_reject_depth(
    radecs: list[tuple[float | None, float | None]],
) -> int | None:
    """The per-pixel sample depth ``auto_reject`` must size its method from, or
    ``None`` when the target is a single field (use the frame count, as before).

    **Why the frame count is the wrong number on a mosaic.** Every threshold in
    :func:`auto_reject_method` is about how many samples land *on one pixel*:
    κ-σ cannot pull a lone trail out of statistics that include it until about
    :func:`kappa_min_frames` samples, and min/max needs three to spare two. On a
    single field those samples are the whole stack, so the frame count is the
    right proxy. On a mosaic the panels are different patches of sky, so a pixel
    only ever sees *its own panel's* subs — and a 2x2 mosaic three subs deep
    presents ``n = 12`` to a test whose real answer is 3. Measured on exactly
    that stack: ``auto_reject`` dispatched κ-σ, which recorded ``REJFRAC 0.0``
    (it rejected nothing at all) and left a satellite trail at **1,030 ADU**
    above a clean reference, where the same mosaic with min/max leaves **19**.

    So the depth is the **thinnest substantial panel**: it is the panel whose
    trails would otherwise survive, and the method is one global choice for the
    whole canvas. The cost on a mixed-depth mosaic is real and worth naming — a
    deep panel stacked with min/max loses κ-σ's multi-outlier reach and its
    quality weighting — but it is second-order (min/max drops exactly two
    samples per pixel, ~1 % of a 200-sub panel) against a first-order defect: a
    bright trail baked into the finished picture. This is the same trade
    ``auto_reject`` already makes for every small single-field stack; it is
    applied here to the depth that actually exists rather than to a count that
    describes no pixel.

    ``None`` (a single field, an unsolved target, or a mosaic too tightly packed
    for :func:`~seestack.stack.pointings.pointing_groups` to separate) means
    "nothing changes" — those stacks keep the frame count they have always used.

    **Cost.** ``cluster_pointings`` is O(n²) in pure Python — 2.4 s on the
    owner's largest target (5,477 subs). That is nothing beside a stack, but far
    too much for ``estimate_stack``, which the Stack form calls on every option
    change. So the clustering runs on the *distinct* pointings, snapped to
    ``_POINTING_GRID_DEG``, and each cluster's real frame count is summed back
    afterwards: a mosaic has thousands of subs but only a handful of places it
    points, so the quadratic term collapses from the sub count to the panel
    count (5,477 subs: 2.4 s -> under a millisecond). Duplicates link trivially
    under single linkage, so the only approximation is the snap itself — an order
    of magnitude below ``PANEL_LINK_DIST_DEG``, and it could only move an answer
    for two panels sitting within a rounding error of the link threshold, a pair
    no clustering was going to separate meaningfully anyway. The
    ">=2 substantial groups or no split at all" gate is
    :func:`~seestack.stack.pointings.pointing_groups`' own, applied here to the
    summed counts so the two cannot drift apart.
    """
    substantial = [c for c in panel_frame_counts(radecs)
                   if c >= AUTO_REJECT_PANEL_MIN_FRAMES]
    if len(substantial) < 2:
        return None                             # no sound split; use the frame count
    return min(substantial)


def _decide_auto_drizzle(
    frames: list, n: int, *,
    ref_shape: tuple[int, int],
    dst_shape: tuple[int, int],
    dst_wcs_text: str | None,
    is_mosaic: bool,
    memory_budget_gb: float | None,
) -> AutoDrizzleDecision:
    """:func:`~seestack.stack.autodrizzle.decide_auto_drizzle`, wired to this
    run's frames, canvas and memory budget.

    Three things the pure module deliberately cannot know, and must not import to
    find out: where a sub's sub-pixel phase comes from (its own WCS, projected
    through the canvas this stack is about to reproject onto), which mosaic panel
    each sub belongs to (:func:`~seestack.stack.pointings.pointing_groups`, the
    same gate every other per-panel decision in here uses), and what a drizzled
    canvas costs (:func:`_estimate_peak_bytes`).

    The phase measurement is handed over as a **callable**, not a value, because
    it is the expensive half — a WCS read per sub, plus the clustering — and the
    depth bar answers most runs on canvas arithmetic alone. A shallow walk-away
    stack therefore pays nothing for being asked the question.

    **A mosaic whose panels cannot be separated is refused, not pooled.** Each
    panel sits at its own arbitrary sub-pixel offset from the canvas grid, so
    pooling a raster's phases reads a set of perfectly undithered panels as
    beautifully dithered, while no output pixel ever sees more than one of them.
    ``pointing_groups`` returns ``None`` for a mosaic too tightly packed to split
    — and for one whose nightly re-framing chained its panels into a single
    cluster (the ``PANEL_LINK_DIST_DEG`` lead in ``docs/IMPROVEMENTS.md``) — and
    there the honest answer is "cannot tell", which the decision reads as no.
    """
    from seestack.stack.autodrizzle import (
        AUTO_DRIZZLE_PANEL_MIN_FRAMES,
        canvas_pixel_positions,
        decide_auto_drizzle,
        dither_spread_px,
        footprint_coverage_plane,
    )

    def _measure() -> DitherSpread | None:
        labels: list[int] | None = None
        if is_mosaic:
            labels = pointing_groups(_frame_radecs(frames),
                                     min_members=AUTO_DRIZZLE_PANEL_MIN_FRAMES)
            if labels is None:
                return None
        return dither_spread_px(
            canvas_pixel_positions(frames, canvas_wcs_text=dst_wcs_text),
            labels=labels, min_members=AUTO_DRIZZLE_PANEL_MIN_FRAMES)

    def _panel_depth() -> float | None:
        # A typical panel's depth, read off the subs' summed footprints with the
        # same level rule the trim and the health notes use — so one deep panel
        # of an uneven mosaic cannot lift the canvas average over the bar while
        # most of the picture sits far under it.
        plane = footprint_coverage_plane(
            frames, canvas_wcs_text=dst_wcs_text, dst_shape=dst_shape)
        return None if plane is None else coverage_panel_depth(plane)

    budget = int(_stack_memory_budget_bytes(memory_budget_gb))

    def _fits(scale: float) -> bool:
        # Priced *with* the two-pass rejection, because an automatic drizzle
        # always asks for it — a walk-away drizzle with no outlier rejection at
        # all would keep every satellite that slipped past frame QC, so the two
        # are one decision and have to be one price.
        peak, _ = _estimate_peak_bytes(dst_shape, drizzle=True,
                                       drizzle_scale=scale, drizzle_reject=True)
        return int(peak) <= budget

    return decide_auto_drizzle(
        n_frames=n, ref_shape=ref_shape, dst_shape=dst_shape,
        measure_dither=_measure, fits_budget=_fits,
        measure_panel_depth=_panel_depth)


def panel_frame_counts(
    radecs: list[tuple[float | None, float | None]],
) -> list[int]:
    """How many subs sit on each distinct patch of sky, largest first.

    The shared half of :func:`auto_reject_depth` and :func:`typical_panel_depth`:
    snap the pointings to ``_POINTING_GRID_DEG`` so the O(n²) single-linkage runs
    over the handful of *places* a target points rather than its thousands of
    subs, cluster them at ``PANEL_LINK_DIST_DEG``, then sum each cluster's real
    frame count back. Unsolved subs (no pointing) are skipped, as is anything
    ``cluster_pointings`` refuses to label. An empty list means "nothing to say".
    """
    grid: dict[tuple[int, int], int] = {}      # snapped pointing -> frame count
    for ra, dec in radecs:
        if (ra is None or dec is None
                or not math.isfinite(ra) or not math.isfinite(dec)):
            continue                            # an unsolved sub has no pointing
        key = (round(float(ra) / _POINTING_GRID_DEG),
               round(float(dec) / _POINTING_GRID_DEG))
        grid[key] = grid.get(key, 0) + 1
    if not grid:
        return []
    keys = list(grid)
    labels = cluster_pointings(
        [(kx * _POINTING_GRID_DEG, ky * _POINTING_GRID_DEG) for kx, ky in keys],
        link_dist_deg=PANEL_LINK_DIST_DEG,
    )
    counts: dict[int, int] = {}
    for key, label in zip(keys, labels, strict=True):
        if label >= 0:
            counts[label] = counts.get(label, 0) + grid[key]
    return sorted(counts.values(), reverse=True)


def typical_panel_depth(panel_counts: list[int]) -> int | None:
    """How many subs a *typical* sub's own patch of sky has, or ``None`` when the
    target is a single field (then the frame count already is that number).

    Takes the per-panel counts :func:`panel_frame_counts` measured, rather than
    the pointings themselves, so a caller that also wants to say *how many*
    panels there are pays for the clustering once.

    **Why this exists.** The walk-away auto-stack's minimum-frames floor asks
    "would stacking now publish anything but single-frame colour speckle?" and
    answers it with the target's *frame count*. On a single field that is exactly
    right — every sub lands on every pixel. On a mosaic it is not: the panels are
    different patches of sky, so a 3x3 mosaic one pass in has nine subs and a
    picture that is one sub deep **everywhere**. The floor sees ``9 >= 3``, the
    scan publishes it, and the auto-edit makes it the target's newest picture —
    the very "gibberish" the floor was added (v0.183.0) to prevent, arriving
    through the door it left open for the owner's own shooting style (AGENTS.md
    §1: heavy mosaic user).

    **Why the *frame-weighted median* and not the thinnest panel.** The thinnest
    panel is the right number for :func:`auto_reject_depth`, whose question is
    "can the rejection method bite anywhere?" — one shallow panel really does
    decide that. It is the wrong number here, where the question is "is the
    *picture* speckle?": a mosaic with eight deep panels and a corner the owner
    lost to cloud after three subs is a good picture with a grainy corner, and
    holding it back would strand the whole target on account of one cell. Taking
    the median *weighted by frames* answers the honest question — the depth of
    the panel a randomly chosen sub belongs to — and is robust by construction to
    the population that would otherwise wreck it: a single stray mis-solved sub
    forms a one-frame "panel" that moves an unweighted median to 1 and a
    frame-weighted one not at all.

    ``None`` (a single field, an unsolved target, or pointings too tightly packed
    to separate) means "nothing changes" — the caller keeps using the frame count
    it always has.
    """
    counts = sorted((int(c) for c in panel_counts), reverse=True)
    if len(counts) < 2:
        return None                             # a single field: use the count
    total = sum(counts)
    seen = 0
    for c in counts:                            # largest panel first
        seen += c
        if seen * 2 >= total:
            return int(c)
    return int(counts[-1])                      # unreachable; total > 0 above


def _frame_radecs(frames) -> list[tuple[float | None, float | None]]:
    """``(ra, dec)`` per frame in ``frames`` order, for :func:`auto_reject_depth`
    and :func:`typical_panel_depth`."""
    return [(getattr(f, "ra_center_deg", None), getattr(f, "dec_center_deg", None))
            for f in frames]


@dataclass(frozen=True)
class RejectionReach:
    """Can this stack's outlier rejection actually drop a lone satellite trail?

    The honest pre-run answer to the question ``seestack.stackhealth`` answers
    *after* a stack has run (its ``rejection_blind`` note). Both read
    :func:`kappa_min_frames`, so the warning the Stack form can still act on and
    the note on the finished picture can never disagree.
    """

    #: What :func:`combine_method` says will run, on the effective options.
    method: str
    #: Candidate frames the dispatcher will gate on.
    n_frames: int
    #: Smallest ``n`` at which ``method`` could drop a lone extreme — ``None``
    #: for ``"mean"`` (no rejection pass runs at any count) and for a drizzled
    #: run that never asked for its two-pass rejection. A drizzled run that *did*
    #: ask reports :func:`kappa_min_frames`, the same bound as κ-σ (the pass is
    #: the same κ·σ clip); whether it also fits the memory budget is
    #: ``_afford_drizzle_reject``'s question, which this pure helper cannot know.
    lone_outlier_min_frames: int | None
    #: Whether a lone satellite/plane/cosmic-ray hit in one sub can be removed.
    reaches: bool


def rejection_reach(options: "StackOptions", n: int,
                    *, depth: int | None = None) -> RejectionReach:
    """Resolve ``options`` for an ``n``-frame stack and say whether the rejection
    it lands on can remove a *lone* outlier.

    ``sigma_clip`` is the case that matters: it dispatches from 4 frames but is
    mathematically blind to a single trail until :func:`kappa_min_frames` (11 at
    the default κ=3), so at every count between the two it runs, records
    ``REJMODE = sigma-clip``, and clips nothing. Min/max removes an extreme from
    3 frames up, which is why ``auto_reject`` picks it down there.

    A **drizzled** run has exactly the same gap, and the owner drizzles mosaics:
    its two-pass rejection dispatches from :data:`DRIZZLE_REJECT_MIN_FRAMES` but
    clips with the same κ against statistics that still contain the outlier, so
    it too reaches nothing until :func:`kappa_min_frames` samples land on the
    pixel. Sized by ``depth``, that is a *panel's* depth on a mosaic — a four-
    panel mosaic 40 subs deep in total is a 10-deep problem, and 10 is under 11.

    ``depth`` is the mosaic's per-pixel sample depth (:func:`auto_reject_depth`);
    pass it so the Stack form's pre-run warning answers for the pixels a mosaic
    actually has rather than for its target-wide frame count. ``None`` — a single
    field, or a caller with no pointings to hand — is the frame count, exactly as
    before."""
    eff = _resolve_auto_reject(options, n, depth=depth)
    method = combine_method(eff, n)
    # The reach question is per-pixel too: a mosaic panel three subs deep is
    # blind to a lone trail however many frames the target holds in total.
    reach_n = n if depth is None else min(n, max(0, int(depth)))
    if method == "min-max-reject":
        need = lone_outlier_min_depth(method, eff.sigma_kappa)
        return RejectionReach(method, n, need, reach_n >= need)
    if method == "sigma-clip":
        need = lone_outlier_min_depth(method, eff.sigma_kappa)
        return RejectionReach(method, n, need, reach_n >= need)
    if method == "drizzle":
        # Two-pass drizzle rejection needs ≥4 frames to *dispatch* and the memory
        # to hold the extra planes (:func:`_afford_drizzle_reject`) — but neither
        # is the reach question, and reporting the dispatch gate as the answer is
        # what this branch used to do. The pass is the same κ·σ clip against
        # statistics that still include the outlier
        # (``DrizzleStacker.clip_reference(options.sigma_kappa)``), so it is blind
        # to a lone trail below the same :func:`kappa_min_frames`; its own
        # ``_MIN_REJECT_NEFF`` floor of 3 sits below that and never binds first.
        # Measured on a real drizzle stack (``tests/test_drizzle_reject.py``): a
        # bright block in one sub comes out fully diluted at every depth up to 10
        # and is removed from 11, at the default κ=3. So a drizzled mosaic whose
        # panels are thin stamps ``REJMODE = drizzle-reject`` and ``REJFRAC 0.0``
        # while the trail stays in the picture — the same untruth κ-σ told before
        # this helper existed, one method along.
        if not eff.drizzle_reject:
            return RejectionReach(method, n, None, False)
        need = lone_outlier_min_depth(method, eff.sigma_kappa)
        return RejectionReach(method, n, need,
                              n >= DRIZZLE_REJECT_MIN_FRAMES and reach_n >= need)
    return RejectionReach(method, n, None, False)


def lone_outlier_min_depth(mode: str, sigma_kappa: float) -> int | None:
    """Smallest **per-pixel sample depth** at which ``mode`` can drop a *lone*
    satellite/plane/cosmic-ray hit — ``None`` when no rejection pass runs at any
    depth (``"mean"``).

    The one definition of the bound behind three answers that must never
    disagree: :func:`rejection_reach`'s pre-run verdict, ``seestack.stackhealth``'s
    ``rejection_blind`` note on the finished picture, and the ``REJNEED`` /
    ``REJREACH`` cards :func:`_build_output_header_meta` stamps beside
    ``REJFRAC`` so the master FITS says for itself whether its 0 % was a clean
    sky or a blind pass.

    Accepts both spellings a run can be labelled with: :func:`combine_method`'s
    ``"drizzle"`` (what will run) and :class:`RejectionStats`' ``"drizzle-reject"``
    (what did) are the same κ·σ clip and share κ-σ's bound — see the drizzle
    branch of :func:`rejection_reach` for the measurement."""
    if mode == "min-max-reject":
        return MIN_MAX_MIN_FRAMES
    if mode in ("sigma-clip", "drizzle", "drizzle-reject"):
        return kappa_min_frames(sigma_kappa)
    return None


def _resolve_auto_reject(options: StackOptions, n: int,
                         *, depth: int | None = None) -> StackOptions:
    """Resolve ``auto_reject`` into concrete ``sigma_clip``/``min_max_reject``.

    When ``auto_reject`` is on (and not drizzling), pick order-statistic min/max
    for small stacks — the only method that removes a lone outlier below
    :func:`kappa_min_frames` — and weight-respecting κ-σ once the stack is
    large enough for κ-σ to bite. Returns ``options`` unchanged when
    ``auto_reject`` is off or drizzle is on (drizzle has its own two-pass
    rejection), so a run that doesn't opt in is byte-for-byte identical.

    ``depth`` is the per-pixel sample count the method must actually be sized
    from — :func:`auto_reject_depth` on a mosaic, ``None`` on a single field
    (where it *is* ``n``). Every threshold here is a statement about how many
    samples land on one pixel, and on a mosaic that is a panel's depth, not the
    target's frame count; see :func:`auto_reject_depth` for the measurement."""
    if not options.auto_reject or options.drizzle:
        return options
    if depth is not None:
        n = min(n, max(0, int(depth)))
    # The ≥4-frame floor inside :func:`auto_reject_method` is κ-σ's own dispatch
    # requirement (its pass-2 clip branch gates on ``n >= 4``);
    # ``kappa_min_frames`` floors at 3 for the min/max side, so at a small κ
    # (``sigma_kappa`` ≲ 1.155, reachable via the webapp's min of 1.0)
    # ``kappa_min_frames`` returns 3 and a 3-frame stack would pick κ-σ — which
    # then never runs, silently falling through to a plain mean with NO rejection
    # despite ``auto_reject``. Below 4 frames, use the order-statistic min/max drop
    # (which rejects a lone extreme at n≥3) so the user's rejection intent is met.
    use_kappa = auto_reject_method(options.sigma_kappa, n) == "sigma_clip"
    return replace(options, sigma_clip=use_kappa, min_max_reject=not use_kappa)


def _afford_drizzle_reject(options: StackOptions, n: int,
                           dst_shape: tuple[int, int],
                           memory_budget_gb: float | None) -> bool:
    """Whether the two-pass drizzle rejection actually runs for this stack.

    Folds in the ``n >= 4`` floor the pass needs for its statistics to mean
    anything, and — on an **unattended** run — whether the memory budget can
    afford it.

    Two-pass rejection holds ``_PEAK_CANVAS_ARRAYS_DRIZZLE_REJECT`` (7)
    full-canvas RGB planes against the single pass's ``_PEAK_CANVAS_ARRAYS`` (4):
    a 1.75× jump in the number :func:`_guard_stack_memory` refuses on. That is the
    right trade when a *watching* user submitted the run — the refusal names one
    concrete fix ("lower the drizzle scale to ×1.3") and they can act on it — so
    an attended run is passed through untouched and still refuses loudly.

    But the walk-away chains turn the pass on for the user (``_stack_target`` sets
    ``drizzle_reject`` alongside ``auto_reject`` when the merged options express no
    preference), and nobody is watching an unattended stack at 3 a.m. There, a
    refusal doesn't produce a better picture — it produces **no picture at all** on
    a target that made one yesterday, which is worse than the satellites the pass
    removes. The owner drizzles a mosaic union canvas, the largest canvas this app
    builds, so that is a real way for the v0.271.1 auto-enable to stop an install
    that works today. When the extra planes are what push the run over budget, the
    rejection is simply not taken and the run proceeds exactly as it did before it
    was ever auto-enabled.

    The posture comes from ``options.unattended``, not from ``auto_reject``.
    ``auto_reject`` looks like the same question ("the user expressed no
    preference") and was used for it until v0.281.0, but it isn't: the Stack form
    seeds ``auto_reject=True`` for a never-configured target
    (``get_stack_defaults``), so a beginner sitting *right there* posted it too and
    had their explicitly-ticked rejection quietly dropped instead of being handed
    the one-line fix — the opposite of what this docstring promised.

    Only the *rejection* is forgiven, never the canvas: this returns the
    single-pass answer, so a canvas that doesn't fit without the pass either is
    still refused by the guard — with a message and a suggested fix computed for
    the run that would actually be attempted.

    This lives in the engine rather than in ``_stack_target`` because pricing it
    needs the real output canvas, and for a mosaic that union canvas is computed
    inside :func:`run_stack`."""
    if not (options.drizzle and options.drizzle_reject and n >= 4):
        return False
    if not options.unattended:
        return True  # someone is watching — let the guard refuse loudly instead
    need, _ = _estimate_peak_bytes(
        dst_shape, drizzle=True, drizzle_scale=options.drizzle_scale,
        drizzle_reject=True)
    return need <= _stack_memory_budget_bytes(memory_budget_gb)


def _kappa_sigma_keep_mask(
    aligned: np.ndarray,
    mean_win: np.ndarray,
    std_win: np.ndarray,
    kappa: float,
) -> np.ndarray:
    """Per-pixel keep mask for the κ-σ pass-2 clip: keep a finite contribution
    unless it lies outside ``mean ± kappa·σ``.

    Two "no reference to clip against" cases widen to keep-all, so the clip can
    never turn real pass-2 data into a NaN coverage gap:

    * **σ unknown** (pass-1 ``n < 2`` → NaN std) → ``+inf`` tolerance, which
      keeps single-coverage mosaic-edge pixels (the ``WelfordAccumulator``
      variance contract).
    * **mean unknown** (pass-1 ``n == 0`` → NaN mean) → this pixel had *no*
      pass-1 coverage at all, so there is nothing to clip toward. Without this
      guard ``|aligned − NaN| ≤ tol`` is ``False`` and a frame that *does* cover
      the pixel in pass 2 is silently dropped to NaN — a black hole in the final
      image. Only reachable when pass-1 and pass-2 coverage diverge (a frame that
      failed to align in pass 1, e.g. a transient I/O error on a NAS over a long
      run, but succeeded in pass 2); when it happens the invariant "NaN = no
      coverage; never turn real data into a gap" must still hold, so keep it.

    An all-finite, fully-covered stack (the common case) has finite mean/σ
    everywhere covered, so both widenings are no-ops and the mask is byte-for-byte
    the plain ``mean ± kappa·σ`` test.
    """
    valid = np.isfinite(aligned)
    tol = kappa * np.where(np.isfinite(std_win), std_win, np.inf)
    within = ~np.isfinite(mean_win) | (np.abs(aligned - mean_win) <= tol)
    return valid & within


@dataclass(frozen=True)
class StackCanvasBasis:
    """The expensive, *options-independent* half of :func:`estimate_stack`.

    Sizing a stack is two jobs of wildly different cost. Picking the reference
    frame, unioning every sub's footprint into a canvas
    (:func:`~seestack.stack.mosaic.compute_mosaic_canvas`) and clustering the
    pointings for :func:`auto_reject_depth` all read the *frames* — one WCS per
    sub, so ~1 s on the owner's 5,477-sub mosaic. Everything after that (peak
    bytes, the drizzle scale that fits, the print plan, the memory fix) is
    arithmetic on ``dst_shape`` and costs microseconds.

    Only ``mosaic_canvas`` reaches the first job — ``drizzle*`` and the rejection
    knobs multiply the *output* of a canvas they cannot move. So one basis
    answers as many option sets as a caller likes, which is what lets the Stack
    form size the run on screen **and** its drizzle feasibility probe from a
    single canvas computation instead of two.
    """

    ref_shape: tuple[int, int]     # (h, w) of the reference frame
    dst_shape: tuple[int, int]     # (h, w) of the pre-drizzle stacking canvas
    is_mosaic: bool                # union-of-footprints canvas (spans >1 field)
    n_frames: int                  # frames that would reach the stacker
    panel_depth: int | None        # thinnest substantial panel's depth (mosaic only)
    mosaic_canvas: str             # the canvas mode this basis was built for


def estimate_stack_basis(project: Project,
                         mosaic_canvas: str = "auto") -> StackCanvasBasis:
    """Compute the canvas half of a stack sizing — see :class:`StackCanvasBasis`.

    Mirrors ``run_stack``'s reference-pick and canvas-selection (reference vs
    union-of-footprints). Raises ``ValueError`` with the same guidance as
    ``run_stack`` when there's nothing solved to stack."""
    choice = pick_reference_frame(project)
    if choice is None:
        raise ValueError(
            "No accepted frames are plate-solved yet. Run Plate Solve first, "
            "and make sure at least one accepted frame solved successfully."
        )
    ref = choice.frame
    if not ref.wcs_json or ref.width_px is None or ref.height_px is None:
        raise ValueError("reference frame is missing WCS or dimensions")
    ref_shape = (int(ref.height_px), int(ref.width_px))

    frames = [
        f for f in project.iter_frames(accepted_only=True)
        if f.wcs_json and (f.cached_path or f.source_path)
    ]
    if not frames:
        raise ValueError("no accepted, plate-solved frames to stack")

    dst_shape = ref_shape
    is_mosaic = False
    if mosaic_canvas != "reference":
        try:
            from seestack.stack.mosaic import compute_mosaic_canvas

            canvas = compute_mosaic_canvas(frames, ref_shape)
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 — mirror run_stack's fallback
            log.warning("Mosaic canvas estimate failed (%s); "
                        "using reference-frame canvas", exc)
            canvas = None
        if canvas is not None and canvas.excluded_frame_ids:
            # Mirror run_stack: gross plate-solve outliers dropped during canvas
            # sizing don't reach the stacker, so they must not inflate the
            # estimate's frame count (or, where n straddles the n>=4 κ-σ / n>=3
            # min/max reject-method gate, its method and peak). Read-only here —
            # unlike run_stack this estimate never flags them rejected in the DB.
            bad = set(canvas.excluded_frame_ids)
            frames = [f for f in frames if getattr(f, "id", None) not in bad]
        if canvas is not None and (mosaic_canvas == "union"
                                   or canvas.is_mosaic):
            dst_shape = canvas.shape
            is_mosaic = canvas.is_mosaic

    # The depth is read from the same pointings ``run_stack`` reads, so the
    # estimate cannot name a different method (and therefore a different peak)
    # from the run it is estimating.
    return StackCanvasBasis(
        ref_shape=ref_shape, dst_shape=dst_shape, is_mosaic=is_mosaic,
        n_frames=len(frames),
        panel_depth=auto_reject_depth(_frame_radecs(frames)),
        mosaic_canvas=str(mosaic_canvas),
    )


def estimate_stack_from_basis(basis: StackCanvasBasis, options: StackOptions,
                              memory_budget_gb: float | None = None,
                              ) -> StackEstimate:
    """Size a stack from an already-computed :class:`StackCanvasBasis`.

    The cheap half of :func:`estimate_stack` — pure arithmetic, no frame or WCS
    reads — so a caller holding one basis can price several option sets for the
    cost of one canvas computation. ``options.mosaic_canvas`` must match the
    basis's, since that is the one option the canvas *does* depend on."""
    if str(options.mosaic_canvas) != basis.mosaic_canvas:
        raise ValueError(
            f"basis was built for mosaic_canvas={basis.mosaic_canvas!r}, "
            f"but options ask for {options.mosaic_canvas!r}"
        )
    ref_shape = basis.ref_shape
    dst_shape = basis.dst_shape
    is_mosaic = basis.is_mosaic
    n = basis.n_frames
    panel_depth = basis.panel_depth
    # Resolve auto-reject so the pre-run memory estimate matches the method
    # ``run_stack`` will actually use (min/max costs extra canvas planes), and the
    # drizzle half of the same question — an auto-enabled two-pass rejection is
    # only taken when it fits, so the estimate must not warn about planes the run
    # would decline to allocate.
    options = _resolve_auto_reject(options, n, depth=panel_depth)
    options = replace(options, drizzle_reject=_afford_drizzle_reject(
        options, n, dst_shape, memory_budget_gb))
    peak, (out_h, out_w) = _estimate_peak_bytes(
        dst_shape, drizzle=options.drizzle, drizzle_scale=options.drizzle_scale,
        drizzle_reject=options.drizzle_reject,
        reject_arrays=(_min_max_reject_arrays(options.min_max_reject_count)
                       if _min_max_reject_runs(options, n) else 0),
        rejection_map=_records_rejection_map(options, n),
    )
    budget = int(_stack_memory_budget_bytes(memory_budget_gb))
    would_exceed = int(peak) > budget
    # The single least-destructive concrete fix (with its resulting peak) — the
    # same one the run-time guard would name, computed from the resolved options
    # so a k>1 min/max reject that busts the budget can offer "drop to k=1"
    # pre-submit, not only after a refusal.
    memory_fix = (
        _best_memory_fix(
            dst_shape, ref_shape, is_mosaic=is_mosaic, drizzle=options.drizzle,
            drizzle_scale=options.drizzle_scale,
            drizzle_reject=options.drizzle_reject,
            reject_arrays=(_min_max_reject_arrays(options.min_max_reject_count)
                           if _min_max_reject_runs(options, n) else 0),
            rejection_map=_records_rejection_map(options, n),
            min_max_reject_count=options.min_max_reject_count, budget=budget)
        if would_exceed else None
    )
    suggested_scale: float | None = None
    suggest_ref_canvas = False
    if would_exceed and options.drizzle:
        suggested_scale = _largest_drizzle_scale_within_budget(
            dst_shape, drizzle_reject=options.drizzle_reject,
            budget=budget, max_scale=float(options.drizzle_scale),
        )
    elif would_exceed and is_mosaic:
        # Drizzle off and the union mosaic canvas alone blows the budget — would
        # the smaller reference-frame canvas fit? If so the UI can offer a
        # one-click "use the reference canvas instead". Charge the *same*
        # min/max-reject planes the main peak (and the run-time guard) charge, so
        # a k>1 reject can't make us suggest a reference canvas the guard would
        # then refuse with MemoryError (the suggestion must match the guard).
        ref_peak, _ = _estimate_peak_bytes(
            ref_shape, drizzle=False, drizzle_scale=1.0,
            reject_arrays=(_min_max_reject_arrays(options.min_max_reject_count)
                           if _min_max_reject_runs(options, n) else 0),
            rejection_map=_records_rejection_map(options, n))
        suggest_ref_canvas = int(ref_peak) <= budget
    return StackEstimate(
        n_frames=n,
        canvas_w=dst_shape[1], canvas_h=dst_shape[0],
        output_w=out_w, output_h=out_h,
        is_mosaic=is_mosaic,
        peak_bytes=int(peak), budget_bytes=budget,
        would_exceed=would_exceed,
        suggested_drizzle_scale=suggested_scale,
        suggested_reference_canvas=suggest_ref_canvas,
        memory_fix=memory_fix,
        print_plan=_print_plan(
            out_w, out_h, dst_shape,
            drizzle=options.drizzle, drizzle_scale=options.drizzle_scale,
            drizzle_reject=options.drizzle_reject,
            rejection_map=_records_rejection_map(options, n), budget=budget),
        panel_depth=panel_depth,
    )


def estimate_stack(project: Project, options: StackOptions,
                   memory_budget_gb: float | None = None) -> StackEstimate:
    """Compute the output canvas dimensions and estimated peak working memory a
    stack *would* need, without running it.

    Mirrors ``run_stack``'s reference-pick and canvas-selection (reference vs
    union-of-footprints), then reuses ``_estimate_peak_bytes`` /
    ``_stack_memory_budget_bytes`` so the pre-run number matches the guard that
    would refuse the run. Only the canvas-affecting options are consulted
    (``drizzle``, ``drizzle_scale``, ``drizzle_reject``, ``mosaic_canvas``);
    everything else is irrelevant to sizing. Raises ``ValueError`` with the same
    guidance as ``run_stack`` when there's nothing solved to stack.

    A caller that wants to size *several* option sets for one target should
    hold a :func:`estimate_stack_basis` and call
    :func:`estimate_stack_from_basis` per option set instead — this convenience
    wrapper rebuilds the canvas every call, which is the whole cost."""
    basis = estimate_stack_basis(project, options.mosaic_canvas)
    return estimate_stack_from_basis(basis, options, memory_budget_gb)


CancelFn = Callable[[], bool]
ProgressFn = Callable[[str, int, int], None]
#: Called once when an unattended run decides to drizzle itself, so the caller
#: can say what that will cost (see ``run_stack(on_auto_drizzle=…)``).
AutoDrizzleFn = Callable[["AutoDrizzleRun"], None]


class StackCancelled(RuntimeError):
    """Raised internally when the user cancels mid-stack."""


def _integration_time_s(frames: list, n_used: int) -> float | None:
    """Effective integration time = typical sub exposure × frames combined.

    "Typical" is :func:`~seestack.calibrate.apply.typical_exposure_s`: the median
    on a target shot at one length (unchanged, and that is every ordinary target),
    the mean on one shot at several — where the median describes no part of the
    set and the reported integration can be out by ±50 % in either direction. It
    lives beside ``distinct_exposures``, the grouping that decides which of the
    two answers, because ``seestack.stackhealth`` multiplies it by a count too.

    Scaling by ``n_used`` rather than summing outright is what keeps the figure
    honest when a few candidate subs are dropped mid-stack: with every candidate
    used the mean times the count *is* the sum, exactly, and when some are dropped
    (or carry no recorded exposure at all) it is the unbiased estimate of what the
    survivors were worth. Returns ``None`` when no frame carries a usable
    exposure."""
    exposures = [
        float(f.exposure_s) for f in frames
        if getattr(f, "exposure_s", None) and f.exposure_s > 0
    ]
    if not exposures or not n_used:
        return None
    from seestack.calibrate.apply import typical_exposure_s

    per_sub = typical_exposure_s(exposures)
    if per_sub is None:  # pragma: no cover - `exposures` is already filtered
        return None
    return round(per_sub * n_used, 2)


def _capture_window(frames: list) -> tuple[str | None, str | None]:
    """When the subs going into this stack were *shot*: ``(earliest, latest)``
    ``timestamp_utc`` among ``frames``, verbatim as they were recorded.

    A stack's own ``timestamp_utc`` says when it *ran*, which is the wrong answer
    to "when was this picture taken" the moment anyone re-stacks — a Seestar
    owner arriving with a back catalogue gets a whole library whose every picture
    claims to have been shot on install day. Recording the window here is the
    only place that knows which subs actually went in.

    Ordering is by *parsed instant*, never by string: the app writes UTC stamps
    in more than one shape (a ``…Z`` suffix, a full ``+00:00`` offset, an
    occasional naive stamp), so a lexicographic min/max would pick whichever
    *spelling* sorts first. Undated frames are skipped; a set with nothing dated
    yields ``(None, None)`` and every caller drops the clause rather than
    guessing. Returns the recorded strings, not the parsed values, so nothing is
    normalised away on the way into the row.

    This is the *candidate* set — the same list :func:`_integration_time_s`
    medians over. A sub that failed mid-stack is not subtracted, so the window
    can be a little wider than the subs that truly contributed; it is a date
    range for a caption, not an accounting of contributions.
    """
    from seestack.activity_calendar import parse_utc

    dated = []  # (parsed instant, the string as recorded)
    for f in frames:
        raw = getattr(f, "timestamp_utc", None)
        if not raw:
            continue
        parsed = parse_utc(str(raw))
        if parsed is not None:
            dated.append((parsed, str(raw)))
    if not dated:
        return None, None
    return min(dated)[1], max(dated)[1]


def _stack_camera_name(frames: list) -> str | None:
    """The camera this stack's subs were taken with, or ``None`` if they don't say.

    Read from a sub's own header (``INSTRUME``, else the focal length) rather than
    assumed — see :func:`seestack.io.fits_loader.camera_name_from_header` for why
    guessing is not an option here. Only a header is authoritative, so this reads
    one: the frames' rows carry no camera field.

    Cheap and best-effort by design. It reads *headers only* (no pixel data) and
    stops at the first frame that answers, so an ordinary stack pays one header
    read; a set whose first few frames are unreadable is bounded rather than
    walking thousands of files, and a mixed-gear set is named by its first sub,
    which is the same convention every other card here uses. Any failure yields
    ``None`` and the caption simply omits the camera.
    """
    from seestack.io.fits_loader import camera_name_from_header
    from seestack.io.project import readable_frame_path

    tried = 0
    for f in frames:
        if tried >= _CAMERA_HEADER_MAX_READS:
            break
        try:
            path = readable_frame_path(f)
            if not path:
                continue
            tried += 1
            from astropy.io import fits as _fits

            name = camera_name_from_header(_fits.getheader(path))
        except Exception:  # noqa: BLE001 — provenance is non-critical
            continue
        if name:
            return name
    return None


#: How many frames :func:`_stack_camera_name` will open before giving up. The
#: first readable sub normally answers; the cap keeps a library of unreadable or
#: header-less files from turning one provenance card into thousands of reads.
_CAMERA_HEADER_MAX_READS = 5


def _capture_hours(frames: list) -> list[str]:
    """The distinct **UTC hours** this run's subs were shot in, sorted, written
    as instants on the hour (``"2024-11-15T21:00:00Z"``). ``[]`` when nothing is
    dated.

    Why this exists rather than a plain night *count*: the sentence a person
    actually says about a picture is *"600 subs over 4 nights"*, and an observing
    night is a **local** noon-to-noon bucket, so the count depends on the
    observer's longitude — which lives in ``webapp`` and which the engine may not
    import (AGENTS.md §6). Storing when the light arrived, and letting the read
    side bucket it, keeps the honest answer available for whatever location the
    owner later sets, instead of freezing a UTC-bucketed guess into the row.

    Why *hours* rather than the stamps themselves: a 500-sub run would otherwise
    write 500 timestamps into one row. Truncating to the hour caps the list at 24
    entries per observing day (a year of imaging is a few thousand), and costs
    nothing in accuracy — truncation can only move a frame across a night
    boundary if its hour *contains* local noon, which is broad daylight and not
    when subs are taken.

    Same candidate set as :func:`_capture_window`, for the same reason: it is a
    date range for a caption, not an accounting of which subs contributed.
    """
    from seestack.activity_calendar import parse_utc

    hours = set()
    for f in frames:
        raw = getattr(f, "timestamp_utc", None)
        if not raw:
            continue
        parsed = parse_utc(str(raw))
        if parsed is not None:
            hours.add(parsed.strftime("%Y-%m-%dT%H:00:00Z"))
    return sorted(hours)


# A mosaic panel needs at least this many measured subs before it counts as a
# separable pointing group (the same floor the photometric pass uses).
_TRANSPARENCY_PANEL_MIN_FRAMES = 3


def _panel_transparency_ratios(all_rows: list, run_rows: list) -> list[float]:
    """Per-**mosaic-panel** ``median(run) / p90(all)`` ratios, or ``[]``.

    ``transparency_score`` is the median flux of a frame's brightest stars, so it
    is a property of where the scope pointed as much as of the sky. A mosaic's
    panels are different star fields, so one target-wide p90 baseline is set by
    the richest panel and every other panel reads as haze — measured on a
    synthetic 3-panel mosaic shot under a perfectly steady sky: ratio **0.50**,
    i.e. a "Hazy night" badge claiming "~50% below this target's clearest
    nights". (Same class of mistake as the target-wide QC grading fixed in
    v0.270.2 and the target-wide photometric reference fixed in v0.271.0.)

    Returns ``[]`` — meaning "use the one target-wide baseline, exactly as
    before" — unless the pointings split soundly (the shared
    :func:`~seestack.stack.pointings.pointing_groups` gate) *and* at least two
    panels carry the same sample this function has always demanded on both sides
    (5 baseline frames, 3 run frames). So a single-field target, an unsolved
    target and a too-tightly-packed mosaic are all bit-for-bit unaffected.
    """
    from seestack.stack.pointings import pointing_groups

    radecs = [(f.ra_center_deg, f.dec_center_deg) for f in all_rows + run_rows]
    labels = pointing_groups(radecs, min_members=_TRANSPARENCY_PANEL_MIN_FRAMES)
    if labels is None:
        return []
    n_all = len(all_rows)
    base: dict[int, list[float]] = {}
    for label, f in zip(labels[:n_all], all_rows, strict=True):
        if label >= 0:
            base.setdefault(label, []).append(float(f.transparency_score))
    run: dict[int, list[float]] = {}
    for label, f in zip(labels[n_all:], run_rows, strict=True):
        if label >= 0:
            run.setdefault(label, []).append(float(f.transparency_score))

    ratios: list[float] = []
    for label, run_scores in run.items():
        base_scores = base.get(label, [])
        if len(base_scores) < 5 or len(run_scores) < 3:
            continue
        baseline = float(np.percentile(base_scores, 90))
        if baseline <= 0:
            continue
        ratios.append(float(np.percentile(run_scores, 50)) / baseline)
    # One panel's ratio is just the target-wide answer with a smaller sample —
    # only a real split (≥2 measurable panels) is worth preferring over it.
    return ratios if len(ratios) >= 2 else []


def _compute_transparency_ratio(project: Project, frames: list) -> float | None:
    """Median transparency of the stacked frames vs this target's clear-sky
    baseline, normalised within the target (the raw ``transparency_score`` isn't
    comparable across gain/exposure).

    Returns ``median(run) / p90(all)`` — a value well below 1.0 means the stack
    was shot through haze / thin cloud relative to the target's clearest nights.
    Mirrors the Stack form's pre-run hint so a completed run can carry the same
    verdict for an at-a-glance "hazy night" badge. ``None`` when there isn't a
    meaningful sample on both sides. Best-effort: never raises into the caller.

    On a **mosaic** the comparison is made panel by panel and the panels' ratios
    combined (median), because comparing one panel's star field against another's
    is not a measure of the sky — see :func:`_panel_transparency_ratios`.
    """
    try:
        run_rows = [f for f in frames
                    if getattr(f, "transparency_score", None) and f.transparency_score > 0]
        all_rows = [f for f in project.iter_frames()
                    if f.transparency_score is not None and f.transparency_score > 0]
        # Need a reasonable sample on both sides to say anything meaningful.
        if len(all_rows) < 5 or len(run_rows) < 3:
            return None
        per_panel = _panel_transparency_ratios(all_rows, run_rows)
        if per_panel:
            return round(float(np.median(per_panel)), 4)
        baseline = float(np.percentile([f.transparency_score for f in all_rows], 90))
        if baseline <= 0:
            return None
        run_med = float(np.percentile([f.transparency_score for f in run_rows], 50))
        return round(run_med / baseline, 4)
    except Exception:  # noqa: BLE001 — a diagnostic must never break the stack
        return None


def _compute_stack_fwhm(
    rgb: np.ndarray, *, drizzle: bool, drizzle_scale: float,
) -> float | None:
    """Median star size (FWHM) of the finished stack, in *native-frame* pixels.

    The per-run counterpart of :func:`_compute_noise_sigma`: it turns "are the
    stars sharp?" into one number a user can compare across their stacks of a
    target (lower = tighter stars), the way noise σ answers "is it clean?".

    Measured to match the per-frame QC ``fwhm_px`` so the value is comparable to
    it (and to the target-wide frame median): QC detects on a *half-resolution*
    green plane (``green_channel``), so we 2×2 block-average the stacked green
    plane before detecting — putting a non-drizzle stack on exactly that sampling
    — then divide out the drizzle super-resolution so the result is always in
    native-frame pixels regardless of canvas scale. Reuses the existing
    ``detect_stars``/``median_fwhm`` (no new detection pass elsewhere).

    Best-effort: any failure (too few stars, a fit that won't converge, a mono
    canvas) returns ``None`` and never raises into the stack.
    """
    try:
        from seestack.qc.metrics import detect_stars, estimate_sky, median_fwhm

        green = rgb[..., 1] if rgb.ndim == 3 else rgb
        green = np.asarray(green, dtype=np.float32)
        # 2×2 block-average to the half-res sampling QC's green_channel uses, so a
        # non-drizzle stack's FWHM lands on the same footing as a frame's. Crop to
        # even dims first; skip (too small to mean anything) if either axis < 4.
        h, w = green.shape[:2]
        if h < 4 or w < 4:
            return None
        h2, w2 = h - (h % 2), w - (w % 2)
        half = 0.25 * (
            green[0:h2:2, 0:w2:2] + green[1:h2:2, 0:w2:2]
            + green[0:h2:2, 1:w2:2] + green[1:h2:2, 1:w2:2]
        )
        if not np.isfinite(half).any():
            return None
        # detect_stars/median_fwhm are NaN-intolerant in the sky estimate; the
        # stacked canvas carries NaN = no-coverage, so fill gaps with the robust
        # sky median before detection (a no-op on a fully-covered single field).
        finite = half[np.isfinite(half)]
        if finite.size == 0:
            return None
        half = np.where(np.isfinite(half), half, float(np.median(finite)))
        sky_med, sky_std = estimate_sky(half)
        sources = detect_stars(half, sky_median=sky_med, sky_std=sky_std)
        fwhm = median_fwhm(half, sources)
        if fwhm is None or not np.isfinite(fwhm):
            return None
        # Undo drizzle super-resolution: the block-averaged green is drizzle_scale×
        # finer than native, so its FWHM in pixels is that much larger.
        scale = float(drizzle_scale) if drizzle else 1.0
        if scale <= 0:
            scale = 1.0
        return round(float(fwhm) / scale, 3)
    except Exception:  # noqa: BLE001 — a diagnostic must never break the stack
        return None


def _compute_noise_sigma(rgb: np.ndarray) -> float | None:
    """Background-noise σ of the finished stack, normalized to its own signal
    range so the value is comparable across gain/exposure (lower = cleaner).

    Reuses the editor's robust adjacent-pixel-difference estimator so a user can
    compare several stacks of one target by a number rather than by eye. Records
    the run's cleanliness for the History/Gallery "cleanest stack" readout.
    Best-effort: never raises into the caller."""
    try:
        from seestack.edit.noise import estimate_noise_sigma
        sigma = estimate_noise_sigma(rgb)
        return round(float(sigma), 5) if sigma is not None else None
    except Exception:  # noqa: BLE001 — a diagnostic must never break the stack
        return None


def _compute_seam_residual(
    rgb: np.ndarray,
    coverage: np.ndarray,
    frame_coverage: np.ndarray | None,
    *,
    is_mosaic: bool,
) -> float | None:
    """How flat this mosaic's panel joins actually came out (``None`` if N/A).

    The per-coverage leveling pass pushes every coverage level's sky to zero,
    but it can't always succeed — an unreadable level takes a neighbour's
    interpolated offset, and one filled by real structure is deliberately left
    alone — and until now **nothing checked the result**, so the one mosaic
    failure mode a beginner can see but not diagnose (a coloured seam grid) was
    found only by a human eyeballing an export.

    Measured on the *finished* image, so it accounts for everything downstream
    of leveling too. Returns the residual step in units of the picture's own
    grain (see :class:`~seestack.bg.coverage_leveling.SeamResidual`).

    Only runs on a **mosaic** canvas: a single-field stack has one coverage
    level and therefore no joins to compare, so it costs nothing on the ordinary
    path. Best-effort — a diagnostic must never break a finished stack.
    """
    if not is_mosaic:
        return None
    try:
        from seestack.bg.coverage_leveling import measure_seam_residual

        result = measure_seam_residual(
            rgb, coverage, frame_coverage=frame_coverage)
        return round(float(result.ratio), 4) if result is not None else None
    except Exception:  # noqa: BLE001 — a diagnostic must never break the stack
        return None


def _compute_coverage_grain(
    rgb: np.ndarray,
    coverage: np.ndarray,
    frame_coverage: np.ndarray | None,
    *,
    is_mosaic: bool,
) -> CoverageGrain | None:
    """How much grainier this mosaic's thinnest substantial region is than the
    depth most of it was shot at (``None`` if there is nothing to say).

    The companion to :func:`_compute_seam_residual`, and the half it cannot
    see. The seam number asks whether levelling *worked* — whether the sky
    matches across the joins — and a mosaic built over several nights routinely
    measures flat by that yardstick while still showing an obvious rectangle,
    because the panel with fewer subs is simply noisier. Nothing in the app
    measured that, so the health panel could truthfully say "the panels evened
    out — you shouldn't see seams" to someone looking straight at a visible
    tile.

    Gated on a **mosaic** canvas for the same reason the seam is: a single-field
    stack has one substantial coverage level and the measurement would decline
    anyway, so it never pays for the level statistics. It does build its own
    level context rather than sharing the seam pass's — that context is the
    expensive half, but it is well under a second on a stacked canvas against a
    mosaic run measured in hours, and keeping the two measurements independent
    keeps each one testable on its own. Best-effort: a diagnostic must never
    break a finished stack.
    """
    if not is_mosaic:
        return None
    try:
        from seestack.bg.coverage_leveling import measure_coverage_grain

        return measure_coverage_grain(
            rgb, coverage, frame_coverage=frame_coverage)
    except Exception:  # noqa: BLE001 — a diagnostic must never break the stack
        return None


@dataclass
class RejectionStats:
    """How much a rejection pass actually clipped, measured while it ran.

    A memory-free trust signal: the standard κ-σ pass-2 already computes a
    per-pixel ``keep`` mask, so we sum two scalars over it — the total samples
    that contributed (finite/covered) and the subset that failed the κ-σ test —
    without allocating any extra canvas. ``fraction`` is the share of covered
    samples the rejection removed; a healthy value is small (transient outliers
    — satellites, planes, cosmic rays), while a large one flags a too-tight κ
    that may be eating real signal. Stamped into the FITS header + surfaced on
    the History Info panel so the user can trust the rejection did its job."""

    mode: str
    n_contributed: int
    n_rejected: int

    @property
    def fraction(self) -> float:
        return self.n_rejected / self.n_contributed if self.n_contributed else 0.0


def _build_output_header_meta(
    project: Project, frames: list, options: StackOptions, n_used: int,
    wstats: WeightingStats | None = None,
    calibration: "Any | None" = None,
    pstats: PhotometricStats | None = None,
    photometric_auto: bool = False,
    gstats: OverlapGainStats | None = None,
    rstats: "RejectionStats | None" = None,
    weights_applied: bool = True,
    n_roughly_aligned: int = 0,
    refine_active: bool | None = None,
    n_refine_out_of_reach: int = 0,
    n_refine_patches: int = 0,
    n_unreadable: int = 0,
    n_read_errors: int = 0,
    n_read_recovered: int = 0,
    drizzle_reject_declined: bool = False,
    auto_drizzle: AutoDrizzleDecision | None = None,
    drizzle_scale_requested: float | None = None,
    min_max_reject_count_requested: int | None = None,
    rejection_map_written: bool | None = None,
    peak_depth: int | None = None,
    half_depth: int | None = None,
) -> dict[str, Any]:
    """Collect provenance for the output FITS header.

    Records the target name, frame count, integration time, per-sub exposure and
    stacking method so the saved ``master.fits`` self-documents how it was made
    (Siril/PixInsight/APP surface these keys). Best-effort: any lookup that fails
    is simply omitted rather than aborting the write.

    ``EXPTOTAL`` is the effective integration time — the median sub exposure times
    the number of frames that actually contributed (``n_used``), which is the
    honest figure when a few candidate subs were dropped mid-stack.
    """
    meta: dict[str, Any] = {}
    try:
        name = project.get_meta("name")
        if name:
            meta["OBJECT"] = (name, "target name")
    except Exception:  # noqa: BLE001 — provenance is non-critical
        pass
    if n_used:
        meta["NFRAMES"] = (int(n_used), "frames combined")
    exposures = [
        float(f.exposure_s) for f in frames
        if getattr(f, "exposure_s", None) and f.exposure_s > 0
    ]
    if exposures:
        # The same "typical sub" the integration time is built from, so the two
        # cards cannot disagree: a reader who multiplies EXPOSURE by NFRAMES must
        # land on EXPTOTAL. On a target shot at more than one length that means
        # the *mean* rather than a median that is one member of the set picked by
        # position — and the comment says so, because a bare "per-sub exposure"
        # naming a length no sub was shot at is what this is fixing.
        from seestack.calibrate.apply import (
            distinct_exposures,
            typical_exposure_s,
        )

        mixed = len(distinct_exposures(exposures)) > 1
        per_sub = typical_exposure_s(exposures)
        if per_sub is not None:  # every value here is already finite and > 0
            meta["EXPOSURE"] = (
                round(per_sub, 3),
                "mean per-sub exposure (s); subs were mixed" if mixed
                else "per-sub exposure (s)")
        total = _integration_time_s(frames, n_used)
        if total is not None:
            meta["EXPTOTAL"] = (total, "integration time (s)")
    # When the light in this master was actually collected. The master carried no
    # capture time at all until now — so a file opened in Siril/PixInsight, and
    # the app's own acquisition nameplate (which reads this card), had no date to
    # show, while this module's docstring claimed otherwise. DATE-OBS is the
    # first sub's start and DATE-END the last sub's, which is the FITS
    # convention for a combined frame; both are omitted when no sub carries a
    # capture time, exactly as every other card here degrades.
    capture_start, capture_end = _capture_window(frames)
    if capture_start:
        meta["DATE-OBS"] = (capture_start, "start of the first sub combined")
    if capture_end and capture_end != capture_start:
        meta["DATE-END"] = (capture_end, "start of the last sub combined")
    # Which camera took the light. Carried from the subs' own headers rather than
    # assumed: the acquisition nameplate baked into every shared and printed
    # picture used to *assert* "ZWO Seestar S50" with no header field behind it,
    # and the owner has an S30 (AGENTS.md §1 "Owner facts"). Absent when the subs
    # don't say — a caption with no camera beats a caption naming the wrong one.
    camera = _stack_camera_name(frames)
    if camera:
        meta["INSTRUME"] = (camera, "camera the subs were taken with")
    # Label the method the dispatcher actually ran — the *same call* it now
    # branches on, not a re-application of its gates. Below the frame-count
    # floors the dispatcher falls through to plain mean (no rejection pass runs
    # — REJMODE is correctly absent), so a 3-frame default stack or a 2-frame
    # min-max stack records STACKER="mean", not the rejection method.
    # `len(frames)` here is the candidate count `n` the dispatcher gated on, and
    # `combine_method` is shared with the Stack form's pre-run warning too, so
    # the run, the card and the warning cannot name different methods.
    method = combine_method(options, len(frames))
    meta["STACKER"] = (method, "stacking method")
    meta["COLORTYP"] = ("mono" if options.mono else "OSC", "sensor/stack colour mode")
    # Calibration provenance: which masters were actually applied to the lights
    # ("dark+flat", "bias+flat", "flat", …) so a calibrated stack self-documents.
    # Omitted when nothing was applied (describe() == "none").
    if calibration is not None:
        applied = calibration.describe()
        if applied and applied != "none":
            meta["CALSTAT"] = (applied, "calibration masters applied")
    # Sensor-defect-repair provenance: how many broken photosites the
    # (off-by-default) repair actually fixed in every sub. Stamped only when the
    # map found something, like DARKSCAL/PHOTNORM — a run that asked for the
    # repair on a spotless sensor says nothing rather than claiming "0 repaired",
    # which reads as a failure instead of as good news.
    if calibration is not None:
        n_defects = getattr(calibration, "n_sensor_defects", 0)
        if n_defects:
            meta["DEFECTPX"] = (int(n_defects),
                                "hot/dead photosites repaired per sub")
    # Dark exposure-scaling provenance: when the (off-by-default) scale_dark_to_light
    # option actually scaled a master dark to the subs' integration time — i.e. the
    # option was on, a master bias was present to hold the pedestal fixed, a dark
    # was set, and the dark's exposure differs from the subs' — record both
    # exposures so the run Info / History can show "Dark scaled to sub exposure ·
    # 30s → 10s" and the user can trust the off-by-default feature did something.
    # The scale is applied per-frame, so this stamps the run-level option + the
    # exposures, not a per-pixel value. Omitted (like PHOTNORM) whenever nothing
    # was actually scaled — matched exposures leave the dark unscaled.
    # The "did it actually scale?" test is asked of the bundle itself
    # (``dark_scaling_exposures``) rather than re-derived here: this stamp used
    # to check only that *a* bias was loaded, but a bias whose shape doesn't
    # match the dark can't hold the pedestal fixed, so the engine subtracts the
    # dark unscaled — and the run then claimed "Dark scaled to sub exposure ·
    # 30s → 10s" about a dark it hadn't touched.
    # It is asked about the **whole set** of sub lengths rather than their
    # median, because the scaling is per frame: on a target shot at 10 s one
    # night and 30 s the next, a median that lands on the dark's own length made
    # the bundle answer "nothing was scaled" and dropped the card entirely — on
    # the very runs where a third of the subs really were tripled — while a
    # median that landed on the *other* length stamped "30s → 10s" as though
    # every sub were 10 s. So a single-length target keeps DARKLEXP exactly as
    # before, and a mixed one gets DARKLEXS naming the set it was applied across,
    # since there is no one exposure it was scaled "to".
    if calibration is not None and getattr(calibration, "scale_dark_to_light", False):
        probe = getattr(calibration, "dark_scaling_exposures", None)
        scaled = probe(exposures) if callable(probe) else None
        if scaled is not None:
            dark_exp, light_exps = scaled
            meta["DARKSCAL"] = ("exposure", "dark exposure-scaling mode")
            meta["DARKDEXP"] = (round(float(dark_exp), 3), "master dark exposure (s)")
            if len(light_exps) == 1:
                meta["DARKLEXP"] = (round(float(light_exps[0]), 3),
                                    "sub exposure dark scaled to (s)")
            else:
                from seestack.calibrate.apply import _join_exposures

                meta["DARKLEXS"] = (_join_exposures(light_exps),
                                    "sub exposures the dark was scaled across")
    # Quality-weighting provenance: lets the run Info panel report how many subs
    # weighting actually demoted and over what range, so the user can trust the
    # (off-by-default) weighting did something and gauge how aggressive it was.
    # Only stamp it when the weights actually influenced the result: the min/max
    # order-statistic path (min_max_reject on a ≥3-frame non-drizzle stack)
    # combines by rank and *ignores* per-frame weights entirely, so a stack with
    # both quality_weighted and min_max_reject on must not claim "N frames
    # down-weighted" — the weights had no effect there (weights_applied=False).
    if wstats is not None and wstats.n_weighted and weights_applied:
        meta["WGTMODE"] = ("quality", "frame weighting mode")
        meta["WGTNDOWN"] = (int(wstats.n_downweighted), "frames down-weighted")
        meta["WGTMIN"] = (round(float(wstats.min_weight), 3), "min frame weight")
        meta["WGTMAX"] = (round(float(wstats.max_weight), 3), "max frame weight")
        meta["WGTMED"] = (round(float(wstats.median_weight), 3), "median frame weight")
    # …and the mirror image: weighting was asked for and computed, but the path
    # that ran ignores it. Stamping *nothing* (the WGTMODE gate above) is honest
    # about the result but silent about the cause — and on the walk-away chains
    # (watcher auto-stack / one-click Process target) the user never sees the
    # Stack form's pick-time warning, so "quality weighting had no effect" is
    # indistinguishable from "weighting was off". Record the reason instead.
    # ``auto`` vs ``manual`` matters to the wording: an auto-picked min/max
    # switches itself back to weight-respecting κ-σ once the stack is big enough
    # (WGTSKMIN frames), which is a *wait for more subs* answer; an explicitly
    # ticked min/max is a *change this setting* answer.
    elif wstats is not None and wstats.n_weighted and not weights_applied:
        meta["WGTSKIP"] = ("minmax", "weighting requested but not applied")
        meta["WGTSKAUT"] = (bool(options.auto_reject), "min/max was auto-picked")
        if options.auto_reject:
            meta["WGTSKMIN"] = (int(kappa_min_frames(options.sigma_kappa)),
                                "frames needed for weighting to apply")
    # Photometric-normalization provenance: records that frames were gain-matched
    # and over what scale range, so a normalised stack self-documents (mirrors the
    # WGT* keys). Omitted when nothing was actually scaled.
    if pstats is not None and pstats.n_scaled:
        meta["PHOTNORM"] = ("transparency", "photometric normalization mode")
        meta["PHOTNADJ"] = (int(pstats.n_adjusted), "frames photometrically scaled")
        # …and whether the *user* asked for it or the mosaic path turned it on
        # itself (mirrors the auto-for-mosaic final gradient pass), so a run the
        # user never ticked a box for still explains itself.
        meta["PHOTAUTO"] = (bool(photometric_auto), "auto-enabled for a mosaic")
        meta["PHOTMIN"] = (round(float(pstats.min_scale), 3), "min frame scale")
        meta["PHOTMAX"] = (round(float(pstats.max_scale), 3), "max frame scale")
        meta["PHOTMED"] = (round(float(pstats.median_scale), 3), "median frame scale")
        # …and how many panels were matched against *themselves* rather than
        # against each other, so a mosaic's owner can see the normalization
        # didn't reach across the join. Omitted on a single-field run.
        if pstats.n_pointing_groups:
            meta["PHOTPANL"] = (int(pstats.n_pointing_groups),
                                "panels normalized against themselves")
    # Cross-panel gain provenance, stamped independently of PHOT* because it is a
    # different measurement on a different piece of evidence: PHOT* come from
    # each sub's own transparency score, these from the sky adjacent panels
    # share. A mosaic can get either, both or neither.
    if gstats is not None:
        meta["PANGAIN"] = ("overlap", "cross-panel gain matching mode")
        meta["PANGNPAN"] = (int(gstats.n_panels), "panels gain-matched")
        meta["PANGNPAR"] = (int(gstats.n_pairs), "overlap pairs measured")
        meta["PANGMIN"] = (round(float(gstats.min_scale), 3), "min panel scale")
        meta["PANGMAX"] = (round(float(gstats.max_scale), 3), "max panel scale")
    # Rejection provenance: how much the κ-σ pass actually clipped, so the user
    # can trust the rejection removed transient outliers (satellites/planes)
    # without over-clipping real signal. Stamped whenever a rejection pass ran
    # (n_contributed > 0), even at 0% — "clipped nothing" is itself a signal.
    if rstats is not None and rstats.n_contributed > 0:
        meta["REJMODE"] = (rstats.mode, "outlier rejection method")
        meta["REJFRAC"] = (round(float(rstats.fraction), 6),
                           "fraction of samples rejected")
        meta["REJNREJ"] = (int(rstats.n_rejected), "samples rejected")
        meta["REJNTOT"] = (int(rstats.n_contributed), "samples contributed")
        # …and whether the *spatial* record of those drops was kept beside the
        # picture, so a consumer can tell "this run wasn't asked to record where"
        # from "it recorded, and nothing was removed" without stat()-ing a file.
        if rejection_map_written is not None:
            meta["REJMAP"] = (bool(rejection_map_written),
                              "per-pixel rejection map written")
        # …and whether the pass could have clipped anything at all, which
        # ``REJFRAC 0.0`` alone cannot say. A κ·σ clip tests each sample against
        # statistics that still contain it, so it is blind to a lone trail until
        # :func:`kappa_min_frames` samples land on **one pixel** — 11 at the
        # default κ=3, and a mosaic panel rarely has them. Without these cards the
        # file (and every consumer of them — the History Info panel reads this
        # block) reports the blind pass and a genuinely clean sky identically, and
        # a satellite sits in the picture with nothing anywhere saying so. Depth
        # is the *deepest* pixel on the canvas: when even that is short, no pixel
        # anywhere could be clipped, so "could not reach" is provable rather than
        # likely — the same quantity and the same direction of caution as
        # ``stackhealth``'s ``rejection_blind`` note. Omitted when the caller has
        # no coverage to hand, which is what every run before this looks like.
        need = lone_outlier_min_depth(rstats.mode, options.sigma_kappa)
        if need is not None and peak_depth is not None and peak_depth > 0:
            meta["REJDEPTH"] = (int(peak_depth), "samples on the deepest pixel")
            meta["REJNEED"] = (int(need), "samples needed to clip a lone outlier")
            meta["REJREACH"] = (bool(int(peak_depth) >= int(need)),
                                "could clip a lone outlier on the deepest px")
            # …and the same question asked of the depth at least **half** the
            # picture is at or below, because the peak is the weakest place to
            # ask it on a mosaic: it is the corner where four panels meet, so a
            # 2x2 six subs a panel stamps a peak of 12 against a κ=3 bound of 11
            # and reads as protected, while over most of that canvas six samples
            # provably cannot clip anything. ``stackhealth``'s own
            # ``rejection_blind`` note has been measured on this number since it
            # existed; stamping it here is what lets the file — and the run-info
            # panel reading it — agree with that note instead of contradicting it
            # on the same page. Omitted when the caller has no median to hand,
            # which is what every run recorded before this card looks like.
            if half_depth is not None and half_depth > 0:
                meta["REJHALF"] = (int(half_depth),
                                   "samples half the picture is at or below")
    # …and the other half of that story: an auto-enabled drizzle rejection the
    # memory budget couldn't afford, which the run deliberately skipped rather
    # than refusing outright (see :func:`_afford_drizzle_reject`). Stamped so the
    # finished picture self-documents *why* it carries no REJMODE, long after the
    # server log has rolled.
    if drizzle_reject_declined:
        meta["DRZREJSK"] = ("memory", "drizzle rejection skipped (over budget)")
    # …and the decision nobody was there to watch: whether this hands-off run
    # drizzled *itself*, and the numbers it decided from
    # (:mod:`seestack.stack.autodrizzle`). Stamped on every run that was asked
    # the question, **including the ones that said no** — a picture that came
    # back at the sensor's own resolution is the case the owner asked about in
    # the first place, so "why not" is the half most worth recording. Absent on
    # an attended run, which never carries the posture, and on every master
    # written before the feature.
    if auto_drizzle is not None:
        meta["ADRZAUTO"] = (bool(auto_drizzle.drizzle),
                            "drizzle decided automatically for this run")
        meta["ADRZWHY"] = (str(auto_drizzle.reason),
                           "why auto-drizzle decided that")
        # The bar that judged *this* run, carried on the decision rather than
        # re-read from the module constant, so the card cannot quote a different
        # number from the one that decided it.
        meta["ADRZBAR"] = (int(auto_drizzle.bar),
                           "subs/output px auto-drizzle needs")
        meta["ADRZSPP"] = (int(auto_drizzle.samples_per_pixel),
                           "subs on one output pixel")
        if auto_drizzle.dither_px is not None:
            meta["ADRZDTH"] = (round(float(auto_drizzle.dither_px), 4),
                               "sub-pixel dither spread, output px")
        if auto_drizzle.panels is not None:
            meta["ADRZPNL"] = (int(auto_drizzle.panels),
                               "pointing groups the dither was measured in")
        if auto_drizzle.scale is not None:
            meta["ADRZSCL"] = (round(float(auto_drizzle.scale), 4),
                               "drizzle scale auto-drizzle chose")
    # …and the same story one level up: an unattended run whose *canvas* didn't fit,
    # stepped down to the largest super-resolution scale the budget could hold
    # rather than refusing to make a picture at all. ``options.drizzle_scale`` here
    # is already the scale that ran (the caller passes the effective options), so
    # the pair reads "asked for ×1.5, made ×1.3" — the finished image explains its
    # own size without anyone finding the job log.
    if drizzle_scale_requested is not None:
        meta["DRZSCLAD"] = (round(float(options.drizzle_scale), 4),
                            "drizzle scale lowered to fit memory budget")
        meta["DRZSCLRQ"] = (round(float(drizzle_scale_requested), 4),
                            "drizzle scale originally requested")
    # …and the same story for the *non-drizzle* lever: an unattended run whose
    # extra outlier passes didn't fit, stepped back to the single min/max drop
    # rather than refusing to make a picture. Nothing about the picture's size or
    # shape changed, so this is quieter than DRZSCLAD — but a header that says so
    # is how a REJMODE of "min/max ×1" on a run configured for ×3 explains itself
    # long after the job log has rolled.
    if min_max_reject_count_requested is not None:
        meta["REJKAD"] = (int(options.min_max_reject_count),
                          "extremes/side lowered to fit memory")
        meta["REJKRQ"] = (int(min_max_reject_count_requested),
                          "extremes/side originally requested")
    # Frame-accounting provenance: how many of the subs the stacker *attempted*
    # to combine actually made it in. ``frames`` here is the post-filter list the
    # passes iterated (after lucky-imaging selection and any gross plate-solve
    # outlier exclusion), and ``n_used`` is how many contributed — so a frame that
    # couldn't be loaded, or whose footprint didn't intersect the canvas (a stray
    # sub from a different target, a bad plate-solve), shows up as the gap. Persisting
    # it in the header means the History Info panel can honestly report "1,850 of
    # 2,000 subs combined; 150 couldn't be aligned" long after the Jobs page is gone,
    # and flag a large align-failure fraction (usually mixed targets / bad solves).
    n_offered = len(frames)
    if n_offered:
        n_failed = max(0, n_offered - int(n_used))
        meta["NOFFERED"] = (int(n_offered), "subs offered to the stacker")
        meta["NALIGNFL"] = (int(n_failed), "subs that could not be aligned")
        # How many of those failures were simply *missing files* — neither the
        # Stage-1 cache nor the original source was on disk when the run started
        # (a cleared cache plus an offline NAS share, an unmounted drive, moved
        # files). Without this the whole gap reads as "couldn't be aligned",
        # which sends the user hunting for mixed targets or bad plate-solves
        # when the real fix is to plug the drive back in. Stamped alongside
        # NALIGNFL (0 included) so its absence means "older master", not "none".
        meta["NUNREAD"] = (int(max(0, n_unreadable)),
                           "subs whose file was not on disk")
        # …and the *other* storage failure, which NUNREAD can't see: a sub whose
        # file was there at the preflight but blew up when a worker actually read
        # it (a flaking NAS share, a bad sector, a half-written file). Those only
        # ever reached the run's per-frame ``errors`` list, which no screen reads,
        # so a night of dropped reads looked like ordinary align failures.
        # NREADREC is the reassuring half: of those subs, how many the *other*
        # pass of a two-pass run read fine and combined anyway (see
        # ``_mark_recovered_errors``), so their light IS in the picture. Stamped
        # beside NUNREAD, 0 included, so absence means "older master", not "none".
        meta["NREADERR"] = (int(max(0, n_read_errors)),
                            "subs that hit a read error")
        meta["NREADREC"] = (int(max(0, min(n_read_recovered, n_read_errors))),
                            "of those, subs combined on the other pass")
    # Sub-pixel refine accounting: how many contributing subs the refine step
    # had to leave *only roughly aligned* (its measured shift exceeded the cap,
    # so the frame stacked unshifted). Softer/doubled stars the user sees but
    # can't otherwise explain. Stamped only when refine actually ran (so the
    # card's absence means "refine off / older master", not "0 flagged"), even
    # at 0 — "nothing was rough" is itself an honest, reassuring signal (mirrors
    # REJFRAC stamping at 0%). Drizzle uses a pixmap, not the refine step, so it
    # never leaves a frame "roughly aligned" — don't stamp a meaningless 0 there.
    # ``refine_active=False`` means refine was asked for but stood down before any
    # frame (no usable reference patch), which is the same "it didn't run" as the
    # option being off — so omit the card rather than claim nothing was rough.
    # ``None`` (a caller that doesn't know) keeps the option-only gate.
    if options.subpixel_refine and not options.drizzle and refine_active is not False:
        meta["NROUGHAL"] = (int(max(0, n_roughly_aligned)),
                            "subs only roughly aligned (over cap)")
        # …and how far the step actually *reached*. A reference patch can only
        # refine frames whose footprint overlaps it, so on a mosaic every sub
        # outside the patches' panels stacks at whole-pixel alignment — correct,
        # but invisible until now. ``NREFPANL`` is how many reference patches the
        # run built (1 on a single-field stack, one per substantial panel on a
        # mosaic) and ``NREFSKIP`` how many contributing subs still fell outside
        # all of them. Both stamped at 0 for the same reason NROUGHAL is: silence
        # would be indistinguishable from an older master.
        meta["NREFPANL"] = (int(max(0, n_refine_patches)),
                            "sub-pixel refine reference patches")
        meta["NREFSKIP"] = (int(max(0, n_refine_out_of_reach)),
                            "subs no refine patch could reach")
    return meta


# Below this share of **one panel's** per-pixel frame count, a pixel counts as
# "thinly covered" — the border ramp a dither leaves, or the ragged fringe of a
# mosaic's union canvas. The *share of the picture* that is thin is what
# "How's my stack?" judges a ragged border on (``_COVERAGE_THIN_SHARE`` there).
COVERAGE_THIN_RATIO = 0.25

# The rule the two coverage shares are measured by, stamped beside them so a run
# recorded under an older rule can be told apart from a fresh one and re-derived
# (:func:`seestack.coverage_backfill.backfill_coverage_shares`).
#
#   1  (never stamped) ``coverage_thin_fraction`` measured "thin" against the
#      map's **peak**. Correct on a single field, where the peak *is* the
#      interior; on a mosaic the peak is where panels overlap, so a quarter of
#      it is one panel's own depth and whole panels read as "thin border".
#      Measured: a 2x2 mosaic 6/6/6/3 subs deep reported 22 % thin, a 3x3 with
#      8 % weight jitter 69 %, a 12x8 raster with uneven depth 74 % — every one
#      of them offering a Trim that post-D1 keeps the whole canvas.
#   2  measured against :func:`seestack.edit.coverage_trim.panel_coverage_level`
#      — the same reference the trim itself uses, so the note and its action can
#      no longer disagree. Byte-identical on a single field.
#   3  …and that reference no longer hands the **peak** back on a canvas whose
#      depths are a continuum, which is what a *dithered* mosaic's is: rule 2
#      asked for the lowest level holding 8 % of the canvas, found none there, and
#      fell through to rule 1 under a stamp saying it had not. Measured over the
#      owner's own 88 current pictures (observer report #1109): on 13 of them,
#      every one a mosaic, the thin share read 0.438-0.573 where the honest
#      reference gives 0.119-0.188 — the ragged-border note overstating a thin
#      edge by 2.8x to 4.5x and offering a trim that removed a twentieth of the
#      canvas. See :func:`seestack.edit.coverage_trim._continuum_level`.
#      Byte-identical on a single field, and on any mosaic that has a plateau
#      (74 of the owner's 75) — only the fall-through changed.
#   4  …and the *reference* a plateau search does find is now capped at the same
#      median. Rule 3 reached a dithered canvas only through the branch where no
#      window anywhere is tight; the window test's tolerance is relative, so on a
#      continuum a window can qualify at the panel **overlap** band, and there the
#      pre-D1 answer came back under a stamp saying rule 3 had removed it.
#      Measured over 20 seeds of the owner's dithered 2x2 shape: 7 took that
#      branch and read the share against 2.0x-2.3x one panel — 0.313-0.352 against
#      a 0.05 bar, where the capped reference gives 0.184-0.210, and the Trim they
#      offered left 7.5-24.2 % of what it kept still thin. Byte-identical on a
#      single field and on every blocky mosaic (including a 2x2 at 50 % overlap,
#      where the median is 2x a panel and the cap must stay out of the way) — only
#      a plateau found *above* the median moved. See
#      :func:`seestack.edit.coverage_trim._continuum_level`.
COVERAGE_SHARES_VERSION = 4

# How many coverage pixels the panel-depth estimate reads. Panel depth is a
# *distribution* statistic — where the plateaus sit — and a regular stride over a
# map whose panels are large blocks samples every level in proportion, so the
# estimate is stable long before the whole canvas is read. It is bounded because
# this runs at stack time on the full canvas and ``panel_coverage_level`` sorts a
# float64 copy of whatever it is handed: a 100 MP mosaic canvas would allocate
# ~1.6 GB on a path that is memory-bounded on purpose (OOM history). At this size
# ``PANEL_LEVEL_MIN_FRAC`` (8 % of the sample) is still four orders of magnitude
# above ``PANEL_LEVEL_MIN_PIXELS``, so the stride never changes the verdict.
_PANEL_DEPTH_SAMPLE_PX = 2_000_000


def _covered_depth_sample(cov_2d: np.ndarray) -> np.ndarray:
    """The finite, strictly-positive coverage values, strided down to at most
    :data:`_PANEL_DEPTH_SAMPLE_PX` of them — the input both depth measures below
    read. A map at or under the cap is sampled whole, so small maps (every test
    fixture, every modest single field) are exact."""
    cov = np.asarray(cov_2d)
    if cov.size > _PANEL_DEPTH_SAMPLE_PX and cov.ndim >= 2:
        step = int(math.ceil(math.sqrt(cov.size / _PANEL_DEPTH_SAMPLE_PX)))
        cov = cov[::step, ::step]
    vals = cov[np.isfinite(cov)]
    return vals[vals > 0]


def coverage_panel_depth(cov_2d: np.ndarray) -> float | None:
    """How many frames deep **one panel** of this stack is, from the coverage
    map's own distribution — or ``None`` when nothing is covered.

    A thin wrapper over :func:`seestack.edit.coverage_trim.panel_coverage_level`
    (which is where the reasoning lives) that takes a whole coverage map rather
    than its covered values, and bounds what it reads. On a single field this is
    the interior plateau, i.e. the peak; on a mosaic it is the depth of a typical
    panel rather than the depth where panels overlap.
    """
    from seestack.edit.coverage_trim import panel_coverage_level

    covered = _covered_depth_sample(cov_2d)
    if covered.size == 0:
        return None
    level = panel_coverage_level(covered)
    if level is None or not (level > 0):
        level = float(covered.max())
    return float(level)


def coverage_median_depth(cov_2d: np.ndarray) -> float | None:
    """The **median** per-pixel frame count over the covered pixels — the depth
    at least half the picture is at or below. ``None`` when nothing is covered.

    The provable counterpart to ``coverage_max`` for anything that asks "how many
    subs actually overlap here?". The peak is the *deepest* pixel, which on a
    mosaic is the corner where four panels meet — so a 2x2 mosaic three subs deep
    presents a peak of 12 to a question whose answer, nearly everywhere on the
    canvas, is 3. This one cannot overstate the picture: by construction half of
    it sits at or below. On a single field the interior plateau is the majority of
    the canvas, so this and the peak are the same number.
    """
    covered = _covered_depth_sample(cov_2d)
    if covered.size == 0:
        return None
    return float(np.median(covered))


def coverage_thin_fraction(
    cov_2d: np.ndarray, *, ratio: float = COVERAGE_THIN_RATIO,
) -> float | None:
    """What share of the picture is *thinly covered* — the fraction of covered
    pixels holding fewer than ``ratio`` of **one panel's** frame count.

    The honest measure of a ragged border, as opposed to the *extreme minimum*
    (``coverage_min``): on any dithered stack some pixel at the very fringe was
    touched by exactly one frame, so ``coverage_min`` is 1 and
    ``coverage_min/coverage_max`` is 1/N — a number that falls with the sub count
    rather than describing the picture. This one asks how much of the canvas is
    actually thin, which a 6 px dither on a 480 px frame answers with "a couple
    of percent" whatever N is.

    **The reference is the panel depth, not the map's peak** — and was the peak
    until v0.389.2, which is the same mistake D1 removed from the trim itself.
    On a single field the peak *is* the interior, so that path is unchanged to the
    digit. On a mosaic the peak is where panels **overlap**: two overlapping
    panels are 2x a panel's depth and four are 4x, so a quarter of the peak sits
    at or above whole panel interiors and the measure read a mosaic's ordinary
    panels as a ragged border — 22 % of the app's own 2x2 sample, 74 % of a 12x8
    raster with uneven panel depth — while the "Trim border" it offered kept the
    entire canvas. Measuring against
    :func:`seestack.edit.coverage_trim.panel_coverage_level` is measuring against
    what the trim keeps, so the note and its action agree by construction.

    A mosaic panel that is genuinely thinner than its neighbours is therefore no
    longer counted here, and should not be: it is not a border to crop away but a
    place to point the scope next, which is what the mosaic depth map
    (:func:`seestack.mosaicmap.mosaic_depth_map`) says, with a *where*.

    Uncovered pixels (NaN gaps, the canvas corners outside every footprint) are
    excluded: they are not part of the picture. Returns ``None`` when nothing is
    covered at all, so a caller can tell "no thin border" from "no answer".
    """
    cov = np.asarray(cov_2d)
    reference = coverage_panel_depth(cov)
    if reference is None or reference <= 0:
        return None
    n_covered = int(np.count_nonzero(cov > 0))
    if n_covered == 0:
        return None
    # Counted rather than masked-and-averaged: a boolean count is one temporary
    # the size of the canvas, where ``cov[covered]`` would copy out a float array
    # of every covered pixel — on a 100 MP mosaic canvas that is the difference
    # between ~100 MB and ~800 MB on a path that is already memory-bounded. (The
    # reference above reads a bounded *sample*, for the same reason.)
    thin = int(np.count_nonzero((cov > 0) & (cov < ratio * reference)))
    return thin / n_covered


def uncovered_fraction(cov_2d: np.ndarray) -> float | None:
    """What share of the **canvas** no frame reached — the black area.

    The companion measure to :func:`coverage_thin_fraction`, and deliberately
    blind to different pixels. That one asks how much of the *picture* is thin,
    and excludes uncovered pixels from both of its terms by construction
    (``count((cov > 0) & (cov < ratio·peak)) / count(cov > 0)``) — so a canvas
    can be 40 % empty black and still report a thin share of 0.00. This asks how
    much of the canvas is empty, over **every** pixel of it, which is the only
    honest way to say anything about the black bands themselves.

    Those bands are ordinary on a mosaic: the union canvas is the bounding box
    of every panel's footprint, so a ragged or diagonal set of pointings leaves
    the corners outside all of them (NaN = no coverage, rendered black). A
    beginner meeting that on an unedited stack has nothing telling them whether
    the picture is broken — see "How's my stack?", which reads this.

    Returns ``None`` when nothing is covered at all (an empty canvas is not a
    picture with a black border, and a caller should stay silent rather than
    report "100 % empty"), and for an empty array. NaNs count as uncovered — a
    coverage map holds counts, so a NaN is an absence, not a sample.
    """
    cov = np.asarray(cov_2d)
    if cov.size == 0:
        return None
    covered = cov > 0            # NaN compares False → counted as uncovered
    n_covered = int(np.count_nonzero(covered))
    if n_covered == 0:
        return None
    # Counted, not masked-and-copied, for the same memory reason as above: on a
    # 100 MP mosaic canvas the boolean temporary is ~100 MB where a fancy-index
    # copy would be ~800 MB, on a path that is already memory-bounded.
    return (int(cov.size) - n_covered) / int(cov.size)


# How many subs a mosaic panel needs before it earns its own sub-pixel refine
# reference patch. Two is the smallest number that can do anything: a panel of
# one would only ever correlate its single frame against a patch cut from that
# same frame, measuring a shift of zero at the cost of an extra frame load. A
# panel below this floor keeps the target-wide reference patch, i.e. exactly
# today's behaviour (refined if it overlaps that patch, skipped if it doesn't).
REFINE_PANEL_MIN_FRAMES = 2

# Frames a panel needs before its overlap is worth measuring a gain from. Two is
# enough to average a little read noise out of the shared strip, and it is the
# same floor the per-panel refine patches use — a panel too thin for one is too
# thin for the other.
PANEL_GAIN_MIN_FRAMES = 2


def _apply_overlap_panel_gain(
    frames: list[FrameRow],
    pscales: dict[int, float] | None,
    *,
    dst_wcs_text: str,
    dst_shape: tuple[int, int],
    options: StackOptions,
    calibration: CalibrationMasters | None,
) -> tuple[dict[int, float] | None, OverlapGainStats | None]:
    """Fold a mosaic's overlap-measured **panel** gains into the per-frame scales.

    ``photometric`` matches each sub against its own panel, which by construction
    cannot lift a panel that was *entirely* shot through haze. The overlaps can:
    where two panels share sky they image the same stars, so the ratio there is
    honest evidence of a gain difference (see :mod:`seestack.stack.overlapgain`).

    Returns ``(scales, stats)`` — the scale map with each panel's gain multiplied
    into every one of its frames, and what was measured. Returns
    ``(pscales, None)`` unchanged whenever the mosaic doesn't split soundly into
    panels or the overlaps can't be measured, so a stack that can't be improved
    is byte-for-byte the stack it is today.
    """
    # The same soundness gate the photometric / weighting / grading paths use, so
    # "is this a mosaic with real panels?" means exactly one thing in the engine.
    panel_labels = pointing_groups(
        [(f.ra_center_deg, f.dec_center_deg) for f in frames],
        min_members=PANEL_GAIN_MIN_FRAMES,
    )
    if panel_labels is None:
        return pscales, None
    by_label: dict[int, list[FrameRow]] = {}
    for frame, label in zip(frames, panel_labels, strict=True):
        if label >= 0:
            by_label.setdefault(label, []).append(frame)

    def align_frame(frame: FrameRow, wcs_text: str, shape: tuple[int, int]):  # noqa: ANN202
        # The stack's own aligner with the run's options bound, so the gains are
        # measured on the calibrated, hot-pixel-cleaned, background-flattened
        # pixels that will actually be combined — not on a second, different
        # rendering of the same subs.
        return align_one(
            fits_path=str(readable_frame_path(frame) or ""),
            bayer_pattern=frame.bayer_pattern,
            src_wcs_text=frame.wcs_json,
            dst_wcs_text=wcs_text,
            dst_shape=shape,
            background_options=options.background_options(),
            use_gpu=options.use_gpu,
            suppress_hot_pixels=options.suppress_hot_pixels,
            hot_pixel_sigma=options.hot_pixel_sigma,
            calibration=calibration,
            mono=options.mono,
        )

    measured = compute_overlap_gain_scales(
        by_label, dst_wcs_text, dst_shape, align_frame=align_frame)
    if measured is None:
        return pscales, None
    panel_scales, gstats = measured
    if all(abs(s - 1.0) <= 1e-3 for s in panel_scales.values()):
        # Nothing to correct — the panels already agree. Don't carry a no-op.
        log.info("Overlap panel gain: %d panels already agree to within 0.1%% "
                 "— nothing applied", gstats.n_panels)
        return pscales, None

    out = dict(pscales or {})
    for label, panel_scale in panel_scales.items():
        for frame in by_label.get(label, ()):
            if frame.id is None:
                continue
            out[frame.id] = float(out.get(frame.id, 1.0) * panel_scale)
    # Every other frame (an unsolved sub, or one in a group too thin to measure)
    # keeps whatever scale it already had — never a guessed panel gain.
    for frame in frames:
        if frame.id is not None:
            out.setdefault(frame.id, 1.0)
    log.info(
        "Overlap panel gain: %d panel(s) matched from %d overlap pair(s), "
        "scales [%.3f, %.3f]",
        gstats.n_panels, gstats.n_pairs, gstats.min_scale, gstats.max_scale)
    return out, gstats


def _panel_refine_centre(
    group: Sequence[FrameRow], star_matched_ids: set[int],
) -> FrameRow | None:
    """Which sub of a mosaic panel becomes that panel's sub-pixel refine patch.

    Only a *placed* frame can be aligned onto the canvas, so the choice is made
    among those — an unsolved sub sitting nearest the panel's median would
    otherwise cost the whole panel its patch, since ``align_one`` raises on a
    missing WCS. Among those, prefer one the **solver** placed.

    A star-matched sub (``_star_matched_unsolved_frames``) is placed by
    measurement rather than by a guess, and it belongs in every per-panel
    *population* — its gain, its weight, its share of the overlap ratio. This is
    the one path that instead makes a single sub the fixed target the whole panel
    is phase-correlated against, and a sub ASTAP could not solve is usually the
    panel's softest: fewer and fuzzier stars, a trail, thin cloud.
    :func:`~seestack.stack.reference.pick_central_frame` sorts by distance to the
    panel median first and only tie-breaks on FWHM, so it would happily pick one.

    The fallback keeps a panel holding *only* rescued subs — possible when they
    cluster clear of every solved sub — refining against its own patch rather
    than losing it.
    """
    placed = [f for f in group if f.wcs_json]
    solved = [f for f in placed if f.id not in star_matched_ids]
    return pick_central_frame(solved or placed)


def _build_refine_patch(
    frame: FrameRow,
    *,
    dst_wcs_text: str,
    dst_shape: tuple[int, int],
    canvas_3: tuple[int, int, int],
    options: StackOptions,
    calibration: CalibrationMasters | None,
    what: str = "reference",
) -> tuple[np.ndarray, tuple[int, int]] | None:
    """Align ``frame`` to the output canvas once and cut a luminance patch from
    the window it lands on — the fixed target every sub is phase-correlated
    against by the sub-pixel refine step.

    Returns ``(patch, origin)`` in canvas coordinates, or ``None`` when the
    frame can't be aligned or covers too little of its own patch to be worth
    correlating against (:data:`REF_PATCH_MIN_COVERAGE`). ``what`` names the
    patch in the log lines ("reference", "panel 2") — the whole point of the
    coverage check is that a stand-down is *visible*.
    """
    try:
        ref_result = align_one(
            fits_path=str(readable_frame_path(frame) or ""),
            bayer_pattern=frame.bayer_pattern,
            # The frame's *own* WCS is the source; the canvas WCS is the
            # destination (these differ once a mosaic canvas is used).
            src_wcs_text=frame.wcs_json,
            dst_wcs_text=dst_wcs_text,
            dst_shape=dst_shape,
            background_options=options.background_options(),
            use_gpu=options.use_gpu,
            suppress_hot_pixels=options.suppress_hot_pixels,
            hot_pixel_sigma=options.hot_pixel_sigma,
            # Build the patch in the *same* domain as the frames it will be
            # phase-correlated against (via _align_for_stack): calibrated when
            # calibration is applied, and mono-luminance for a mono stack.
            # Omitting these made the reference OSC-debayered / uncalibrated
            # while every frame was mono / calibrated — a domain mismatch that
            # degrades the measured sub-pixel shift.
            calibration=calibration,
            mono=options.mono,
        )
        if ref_result is None:
            raise ValueError("frame did not intersect the canvas")
        ref_win, _ref_valid, ref_y0, ref_x0 = ref_result
        # Embed the windowed frame into a full canvas once (cheap — one
        # allocation, freed on return) so extract_reference_patch can take the
        # patch in canvas coordinates.
        ref_full = np.full(canvas_3, np.nan, dtype=np.float32)
        rh, rw = ref_win.shape[:2]
        ref_full[ref_y0:ref_y0 + rh, ref_x0:ref_x0 + rw] = ref_win
        # Centre the patch on the frame's *panel*, not blindly on the canvas. On
        # a mosaic the union canvas is larger than any one tile, so a tile whose
        # footprint misses the canvas centre used to yield an all-NaN patch — and
        # then every frame's phase correlation raised and was swallowed, leaving
        # the whole stack on whole-pixel alignment with nothing to say why. For a
        # single-field target the panel is the canvas, so this picks the same
        # window.
        patch, origin = extract_reference_patch(
            ref_full, centre=(ref_y0 + rh // 2, ref_x0 + rw // 2))
        # Belt and braces: even centred, a window clipped to a thin sliver of the
        # canvas can leave the patch mostly uncovered, and an uncovered pixel is
        # filled with the patch median. Correlating against a mostly-flat patch
        # is worse than not refining, so stand down visibly rather than fail
        # silently once per frame.
        pph, ppw = patch.shape
        py0, px0 = origin
        covered = float(np.isfinite(
            ref_full[py0:py0 + pph, px0:px0 + ppw, 1]).mean())
        if covered < REF_PATCH_MIN_COVERAGE:
            log.info(
                "Sub-pixel refinement: no %s patch — the frame covers only "
                "%.0f%% of it at origin %s", what, covered * 100.0, origin)
            return None
        log.info("Sub-pixel refinement: %s patch %s at origin %s (%.0f%% covered)",
                 what, patch.shape, origin, covered * 100.0)
        return patch, origin
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not build %s patch for sub-pixel refine: %s", what, exc)
        return None


# How many of a target's accepted-but-unsolved subs one run will try to place by
# their star patterns. Each attempt is a load + debayer + source extraction —
# roughly what the sub's own stack pass costs — so this is the bound on the extra
# work an unattended run can take on, not a quality judgement. Generous, because
# the point is to rescue a night rather than a handful; the star-richest subs are
# tried first, so a target past the cap still spends its budget on its best ones.
STAR_MATCH_MAX_UNSOLVED = 400

# How many of a mosaic's panels are offered an anchor. Each one costs one load and
# one star extraction at setup, and one cheap triangle match per un-located sub
# thereafter, so this bounds both halves of the mosaic path's extra work. Panels are
# taken **biggest first**: the cap can only ever leave a panel's subs exactly as
# unused as they are today, so spending it on the panels holding the most subs is
# the version that rescues the most. Generous enough for any raster the Seestar's
# own mosaic mode shoots in one go.
STAR_MATCH_MAX_ANCHORS = 24

# The star-matching one run will attempt in total, across every sub and every anchor.
# **Measured on a real-sized sub (50 control points a side): astroalign's triangle
# match costs ~236 ms, while extracting one side's stars costs ~62 ms.** So on a
# mosaic the cost is the *matching*, and a pool of anchors multiplies it — which is
# why the anchors are tried nearest-in-time first (see below) and why there is a
# ceiling at all. A sub that matches its own panel stops at the first hit, so this is
# really a bound on how long a run spends on subs that match **nothing**: 2,000
# attempts is about eight minutes, against a mosaic stack at this owner's scale that
# runs for hours. Reaching it ends the pass exactly the way a cancel does — the subs
# not reached are left as unused as they are today, never mis-placed.
STAR_MATCH_MAX_MATCH_ATTEMPTS = 2000


def _anchor_order(epochs: Sequence[float | None], when: float | None) -> list[int]:
    """Indices of the anchors to try, **nearest-in-time to ``when`` first**.

    Pure, and separate from the loop that uses it so the rule can be stated and
    tested on its own. A mosaic is shot panel by panel, so the panel being shot
    around the time an un-located sub was taken is almost always the panel it is on —
    and one triangle match costs ~236 ms, so on a big raster the *order* is worth far
    more than anything else about the pass's cost. Correctness never depends on it:
    every match is validated before it is used, so this only decides which valid
    answer is found first.

    ``when`` of ``None`` (a sub with no ``DATE-OBS``) keeps the order it was given,
    and an anchor with no time of its own sorts last — stably, so anchors this cannot
    separate keep their incoming biggest-panel-first order.
    """
    order = list(range(len(epochs)))
    if when is None:
        return order
    return sorted(order, key=lambda i: (abs(when - epochs[i])
                                        if epochs[i] is not None else float("inf")))


def _capture_epoch(frame: FrameRow) -> float | None:
    """When a sub was shot, as epoch seconds, or ``None`` if it does not say.

    Only ever used to *order* candidate anchors, never to choose one: a mosaic is
    shot panel by panel, so the panel being shot closest in time to an un-located sub
    is almost always the panel it is on. Shares
    ``fits_loader._normalise_iso_datetime`` rather than re-parsing ``DATE-OBS`` a
    second way, so "when was this shot" keeps one answer in the engine.
    """
    raw = (getattr(frame, "timestamp_utc", None) or "").strip()
    if not raw:
        return None
    from seestack.io.fits_loader import _normalise_iso_datetime

    dt = _normalise_iso_datetime(raw)
    return dt.timestamp() if dt is not None else None


def _panel_anchors(
    frames: list[FrameRow],
    *,
    max_anchors: int = STAR_MATCH_MAX_ANCHORS,
) -> list[FrameRow]:
    """One solved sub per distinct pointing — the anchors a mosaic's un-located subs
    are offered, or ``[]`` when this target has only one pointing.

    On a single field the reference sub's stars are the whole target's stars, so one
    anchor is all there is. On a **mosaic** they are one panel's, and an off-panel
    sub has nothing to match against — which is why the star-match pass used to
    stand down on a mosaic canvas altogether, leaving a heavy mosaic user with none
    of the feature. Every solved panel offering its own star-richest sub is what
    replaces that: a sub is then placed by the first panel whose stars it *measurably*
    matches, which is a measurement rather than a guess about which panel it belongs
    to (an unsolved sub has no pointing, so a guess is all the alternative was).

    The clustering is the engine's shared :func:`pointing_groups`, at its shared link
    distance, so "where are this target's distinct pointings?" keeps one answer. It
    is asked with ``min_members=1``, unlike the QC / photometric / weighting callers
    that ask for five: those are estimating a *statistic* per panel and a thin panel's
    median is not trustworthy, whereas one solved sub is a perfectly good anchor —
    there is nothing being averaged. The parameter exists so each caller can say what
    it actually needs.

    Anchors are ordered biggest-panel-first (see :data:`STAR_MATCH_MAX_ANCHORS`), and
    within a panel the star-richest, then sharpest, then lowest-id sub wins — the same
    "most for the triangle matcher to work with" ordering the candidates use. Pure
    apart from the one ``stat()`` per frame that ``readable_frame_path`` costs.
    """
    labels = pointing_groups(
        [(f.ra_center_deg, f.dec_center_deg) for f in frames],
        min_members=1,
    )
    if labels is None:
        return []
    groups: dict[int, list[FrameRow]] = {}
    for label, frame in zip(labels, frames, strict=True):
        if label < 0 or not frame.wcs_json:
            continue
        if readable_frame_path(frame) is None:
            continue
        groups.setdefault(label, []).append(frame)

    def _best(members: list[FrameRow]) -> FrameRow:
        return max(members, key=lambda f: (
            (f.star_count if f.star_count is not None else -1),
            -(f.fwhm_px if f.fwhm_px is not None else 1e9),
            -(f.id if f.id is not None else 0),
        ))

    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return [_best(members) for _label, members in ranked[:max_anchors]]


def _star_matched_unsolved_frames(
    project: Project,
    anchors: Sequence[FrameRow],
    *,
    max_frames: int = STAR_MATCH_MAX_UNSOLVED,
    max_match_attempts: int = STAR_MATCH_MAX_MATCH_ATTEMPTS,
    progress: ProgressFn | None = None,
    cancel: CancelFn | None = None,
) -> tuple[list[FrameRow], int]:
    """The accepted-but-unsolved subs, each carrying a WCS read off an anchor's stars.

    ``run_stack`` combines only accepted **and** plate-solved frames, so on a faint
    or star-poor field — where ASTAP fails on most subs — hundreds of perfectly good
    subs sit unused and the "stack" is the handful that happened to solve, which is
    the per-pixel colour speckle the owner reported as gibberish. This places them
    instead: match each one's star pattern to an anchor
    (:func:`seestack.align.starmatch.find_star_transform`, which refuses unless the
    stars themselves agree sub-pixel over at least six of them) and compose that
    anchor's own solution onto the sub's pixel grid
    (:func:`seestack.io.wcs_io.wcs_text_after_pixel_affine`, which is exact).

    ``anchors`` is one solved sub on a single field — the reference — and one **per
    panel** on a mosaic (:func:`_panel_anchors`). A sub is tried against each in turn
    and placed by the first whose stars it matches; since the matcher refuses far
    more readily than it accepts, "the first that matches" is a measurement of where
    the sub is, not a guess. Each sub's own stars are extracted **once**
    (:class:`~seestack.align.starmatch.StarField`) and reused against every anchor:
    astroalign re-extracts both sides per call, so without that a twelve-panel mosaic
    would pay for twelve extractions of every sub. What actually dominates, measured,
    is the triangle match rather than the extraction (~236 ms against ~62 ms), so the
    anchors are tried **nearest-in-time first** — a mosaic is shot panel by panel, so
    the panel being shot around the time of an un-located sub is almost always the
    panel it is on — and the whole pass is bounded by
    :data:`STAR_MATCH_MAX_MATCH_ATTEMPTS`.

    Each copy also carries the ``ra_center_deg``/``dec_center_deg`` that WCS puts
    its own centre pixel at, because a position and a pointing are not the same
    fact to this engine: ``pointing_groups`` reads the centre, so a sub with a WCS
    and no centre is labelled ``-1`` — "in no substantial group" — and the four
    per-panel paths behind that gate (:mod:`~seestack.stack.photometric`,
    :mod:`~seestack.stack.weighting`, :mod:`~seestack.stack.overlapgain` and the
    sub-pixel refine patch) all leave it neutral. It would be *placed* on a panel
    and then combined without that panel's gain.

    The WCS lives **in the returned copies only** — nothing is written to the
    project DB — and that is deliberate twice over. A star-matched position is
    derived from a neighbour rather than verified against the sky, so it must never
    pose as a plate solve in the row a later reader trusts; and a frame left
    unsolved in the DB keeps being re-offered to the real solver on every scan,
    which is where it should be rescued from for good.

    Returns ``(frames, n_attempted)``. A sub that will not load, matches no anchor,
    or whose composition stands down is simply absent from the list — exactly as
    unused as it is today, and never mis-placed.
    """
    from seestack.align.starmatch import (
        extract_star_field,
        find_star_transform,
        registration_gray,
    )
    from seestack.io.wcs_io import (
        wcs_image_center_deg_from_text,
        wcs_text_after_pixel_affine,
    )

    progress = progress or (lambda *a: None)
    cancel = cancel or (lambda: False)
    anchor_rows = [a for a in anchors if a.wcs_json]
    if not anchor_rows:
        return [], 0
    candidates = [
        f for f in project.iter_frames(accepted_only=True)
        if not f.wcs_json and readable_frame_path(f) is not None
    ]
    if not candidates:
        return [], 0
    # Star-richest, then sharpest: the subs the triangle matcher has the most to
    # work with. (The bootstrap rescue orders the same population the same way for
    # the same reason — see ``bootstrap._order_members``; this is a best-effort
    # ordering under a budget, not a rule the two have to agree on.)
    candidates.sort(key=lambda f: (
        -(f.star_count if f.star_count is not None else -1),
        f.fwhm_px if f.fwhm_px is not None else 1e9,
    ))
    candidates = candidates[:max_frames]

    # Each anchor's stars, extracted once up front: on a mosaic every panel is
    # normally asked about, and loading them eagerly keeps "no anchor could be read"
    # a single honest answer rather than one discovered after a sub has been loaded
    # for nothing.
    live: list[tuple[FrameRow, object, float | None]] = []
    for anchor in anchor_rows:
        path = readable_frame_path(anchor)
        gray = registration_gray(path) if path else None
        if gray is None:
            continue
        # A StarField when the extraction works, the image itself when it does not
        # (then astroalign extracts per call, which only costs more).
        live.append((anchor, extract_star_field(gray) or gray, _capture_epoch(anchor)))
    if not live:
        log.warning(
            "Star-match: no anchor sub could be read for registration, so "
            "%d un-located sub(s) stay out of this stack", len(candidates))
        return [], 0

    out: list[FrameRow] = []
    total = len(candidates)
    placed_per_anchor: dict[int, int] = {}
    attempts = 0
    for i, frame in enumerate(candidates):
        if cancel() or attempts >= max_match_attempts:
            if attempts >= max_match_attempts:
                log.info("Star-match: spent this run's %d match attempts; the "
                         "remaining un-located subs stay out", max_match_attempts)
            break
        progress("Locating un-solved subs by their stars", i, total)
        gray = registration_gray(readable_frame_path(frame))
        if gray is None:
            continue
        h, w = gray.shape[:2]
        side = extract_star_field(gray) or gray
        # Nearest-in-time anchor first (:func:`_anchor_order`). Snapshotted, because
        # retiring an anchor below rebuilds ``live`` for the *next* sub rather than
        # renumbering this sub's pool underneath it.
        pool = list(live)
        for pool_i in _anchor_order([entry[2] for entry in pool],
                                    _capture_epoch(frame)):
            anchor, anchor_side, _at = pool[pool_i]
            attempts += 1
            transform = find_star_transform(anchor_side, side)
            if transform is None:
                continue
            matrix, translation = transform.affine()
            wcs_text = wcs_text_after_pixel_affine(
                anchor.wcs_json, matrix, translation, width=w, height=h)
            if wcs_text is None:
                # This anchor's own header is one the rewrite stands down on (SIP, a
                # legacy CROTA). It will stand down for every sub, so retire the
                # anchor rather than re-asking — another panel's header may be fine.
                log.info("Star-match: anchor sub %s has a WCS that cannot be "
                         "re-expressed on another grid; retiring it", anchor.id)
                live = [entry for entry in live if entry[0] is not anchor]
                continue
            # The centre too, not only the WCS: ``pointing_groups`` — the engine's
            # single "which panel is this sub on?" answer, behind the photometric
            # references, the quality weighting, the overlap gains and the refine
            # patch — reads ``ra_center_deg``/``dec_center_deg``, so a sub carrying a
            # WCS and no centre came back ``-1`` from it and was combined without its
            # own panel's gain. Read at the sub's **own centre pixel** rather than from
            # CRVAL, because ``wcs_text_after_pixel_affine`` keeps the anchor's CRVAL
            # and moves CRPIX (the trap ``bootstrap.propagate_wcs`` documents): CRVAL
            # is the *anchor's* pointing, which would clump every rescued sub onto it.
            centre = wcs_image_center_deg_from_text(wcs_text, width=w, height=h)
            ra_c, dec_c = centre if centre is not None else (None, None)
            out.append(replace(frame, wcs_json=wcs_text,
                               ra_center_deg=ra_c, dec_center_deg=dec_c))
            key = anchor.id if anchor.id is not None else -1
            placed_per_anchor[key] = placed_per_anchor.get(key, 0) + 1
            break
        if not live:
            log.info("Star-match: no anchor is left to place against; leaving the "
                     "remaining un-located subs out")
            break
    progress("Locating un-solved subs by their stars", total, total)
    if len(anchor_rows) > 1:
        log.info("Star-match: placed from %d of %d anchor(s) — %s",
                 len(placed_per_anchor), len(anchor_rows),
                 ", ".join(f"sub {k}: {v}" for k, v in sorted(placed_per_anchor.items()))
                 or "none matched")
    return out, total


def run_stack(
    project: Project,
    options: StackOptions,
    *,
    progress: ProgressFn | None = None,
    cancel: CancelFn | None = None,
    memory_budget_gb: float | None = None,
    app_version: str | None = None,
    on_auto_drizzle: AutoDrizzleFn | None = None,
) -> StackResult:
    """
    Execute a stacking run end-to-end. Synchronous — call this from a worker
    thread if you want a responsive GUI.

    ``app_version`` (optional) is recorded on the resulting ``stack_runs`` row for
    provenance — the webapp passes its ``__version__`` so History can show which
    build produced each image. The engine never imports the webapp, so it's passed
    in rather than looked up; ``None`` leaves the run's version unrecorded.

    ``on_auto_drizzle`` (optional) is called **once**, with an
    :class:`~seestack.stack.autodrizzle.AutoDrizzleRun`, at the moment an
    unattended run commits to drizzling itself — and never otherwise. It exists
    because the owner asked to be told how long an automatic drizzle will take
    and then left alone, and the decision is only answerable here (it needs the
    real output canvas) while the sentence is only sayable by the caller (it
    needs his own past runs' seconds-per-sub). Raising from it costs the run
    nothing: a side note must never fail a stack.
    """
    progress = progress or (lambda *a: None)
    cancel = cancel or (lambda: False)
    # Wall clock around the whole run, recorded on the resulting row so the
    # Stack form can answer "about how long will this take?" for the *next* one
    # from what this one actually cost (see :mod:`seestack.stacktime`). Monotonic
    # so a clock adjustment mid-run can't record a negative or wild duration.
    t_started = time.monotonic()

    if not (0.0 < options.lucky_fraction <= 1.0):
        raise ValueError(
            f"lucky_fraction must be in (0, 1], got {options.lucky_fraction!r}"
        )
    from seestack.bg.gentle import BACKGROUND_MODELS
    if options.background_model not in BACKGROUND_MODELS:
        raise ValueError(
            f"background_model must be one of {BACKGROUND_MODELS}, "
            f"got {options.background_model!r}"
        )
    # Sanitize up front (not just inside write_stack_outputs) so the
    # quick-look preview path below — which builds its own filename from
    # options.output_name — can't be used to escape <project>/output/ either.
    options.output_name = _sanitize_basename(options.output_name)

    # ---- 1. Pick reference -------------------------------------------------
    progress("Setup", 0, 1)
    choice = pick_reference_frame(project)
    if choice is None:
        raise ValueError(
            "No accepted frames are plate-solved yet. Run Plate Solve first, "
            "and make sure at least one accepted frame solved successfully."
        )
    ref = choice.frame
    if not ref.wcs_json or ref.width_px is None or ref.height_px is None:
        raise ValueError("reference frame is missing WCS or dimensions")
    ref_shape = (int(ref.height_px), int(ref.width_px))

    # ---- 2. Build frame list ----------------------------------------------
    frames = [
        f for f in project.iter_frames(accepted_only=True)
        if f.wcs_json and (f.cached_path or f.source_path)
    ]
    if not frames:
        raise ValueError("no accepted, plate-solved frames to stack")

    # ---- 1a. Load calibration masters (once, shared across workers) --------
    calibration = None
    # Advisory master-dark mismatches, carried out on the result so the *user*
    # sees them (they used to reach the server log only — see StackResult).
    calib_warnings: list[str] = []
    if options.dark_path or options.flat_path or options.bias_path:
        from seestack.calibrate.apply import CalibrationMasters

        calibration = CalibrationMasters.load(
            options.dark_path, options.flat_path, options.flat_dark_path,
            options.bias_path,
            scale_dark_to_light=options.scale_dark_to_light,
            repair_sensor_defects=options.repair_sensor_defects,
        )
        if calibration.is_empty:
            calibration = None
        else:
            # Fail fast on a camera/binning mismatch (raw dims = the un-debayered
            # reference frame size) rather than silently skipping every frame.
            # The reference frame's CFA phase stands in for the session's (a
            # target is one camera in one readout mode). A flat whose own phase
            # disagrees is refused here — it would divide red photosites by a
            # green correction and tint every frame — while a dark/bias phase
            # mismatch only earns an advisory below.
            calibration.validate(ref_shape, ref.bayer_pattern)
            log.info("Calibration: applying %s master(s)", calibration.describe())
            # Advisory (non-fatal): a master dark whose exposure/temperature
            # doesn't match the lights silently over/under-subtracts on every
            # frame. Log it *and* carry it out on the result, so the walk-away
            # user who never opens the server log still learns why their picture
            # came out crushed or grainy.
            #
            # Neither the reference frame's exposure, nor its temperature, nor
            # its gain stands in for the session, and none of them is allowed to
            # any more: a target shot at 10 s on one night and 30 s on the next
            # is one target with two exposures in it, a target shot across a
            # winter and a summer night is one target with a 20 °C spread in it,
            # and a target reshot at another gain is one target with two settings
            # in it. Which frame ``pick_reference_frame`` landed on then decided
            # whether the advisory fired at all. So all three whole sets go over
            # — these are the frames actually being stacked — and the dark is
            # judged against all of them. (Its CFA phase still stands in: a
            # target really is one camera in one readout mode.)
            calib_warnings = list(calibration.calibration_warnings(
                ref.exposure_s, ref.sensor_temp_c, ref.bayer_pattern,
                light_exposures_s=[f.exposure_s for f in frames],
                light_temps_c=[f.sensor_temp_c for f in frames],
                light_gain=ref.gain,
                light_gains=[f.gain for f in frames],
            ))
            for _warn in calib_warnings:
                log.warning("Calibration: %s", _warn)

    # ---- 1b. Build the output canvas --------------------------------------
    # For a single-target stack the reference frame's footprint is fine. For a
    # mosaic the canvas must be the *union* of all footprints, or off-panel
    # frames have nowhere to land and overlap edges get bright contamination.
    dst_shape = ref_shape
    dst_wcs_text = ref.wcs_json
    is_mosaic_canvas = False
    excluded_frames: list[str] = []
    if options.mosaic_canvas != "reference":
        try:
            from seestack.stack.mosaic import compute_mosaic_canvas

            canvas = compute_mosaic_canvas(frames, ref_shape)
        except ValueError as exc:
            # Canvas too large — surface it; this is a real problem to fix.
            raise ValueError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            log.warning("Mosaic canvas computation failed (%s); "
                        "using reference-frame canvas", exc)
            canvas = None
        if canvas is not None:
            # Frames dropped as gross plate-solve outliers during canvas sizing
            # must also be excluded from the stack — otherwise they'd reproject
            # to the wrong place (or off-canvas) and contaminate the result.
            if canvas.excluded_frame_ids:
                bad = set(canvas.excluded_frame_ids)
                # The two ways a plate solve can be wrong are two different things
                # for the owner to go and look at, so they get their own sentence
                # in the Frames table: a displaced footprint, or a footprint that
                # is centred correctly and the wrong *size*. Saying "far from the
                # group" about the second would be plainly false on screen.
                bad_scale = set(getattr(canvas, "scale_excluded_frame_ids", ()) or ())
                dropped = [f for f in frames if getattr(f, "id", None) in bad]
                frames = [f for f in frames if getattr(f, "id", None) not in bad]
                for f in dropped:
                    label = Path(f.source_path).name if f.source_path else f"frame {f.id}"
                    excluded_frames.append(label)
                    # Flag it rejected so it's visible in the Frames table and
                    # doesn't keep breaking this (and future) stacks.
                    reason = (
                        REJECT_REASON_BAD_SOLVE_SCALE
                        if getattr(f, "id", None) in bad_scale
                        else REJECT_REASON_BAD_SOLVE_FOOTPRINT
                    )
                    try:
                        project.update_frame(
                            f.id, accept=False, reject_reason=reason,
                        )
                    except Exception as exc:  # noqa: BLE001 — flagging is best-effort
                        log.warning("Could not flag outlier frame %s: %s", f.id, exc)
                log.warning(
                    "Excluded %d frame(s) with a bad plate-solve from the stack "
                    "and flagged them rejected: %s", len(dropped), excluded_frames,
                )
            use_union = options.mosaic_canvas == "union" or canvas.is_mosaic
            if use_union:
                dst_wcs_text = canvas.wcs_text
                dst_shape = canvas.shape
                is_mosaic_canvas = canvas.is_mosaic
                log.info(
                    "Output canvas: %d×%d union of %d footprints "
                    "(span %.2f°, %s)",
                    dst_shape[1], dst_shape[0], canvas.n_footprints,
                    canvas.span_deg,
                    "mosaic" if canvas.is_mosaic else "forced union",
                )
            else:
                log.info("Output canvas: %d×%d reference frame "
                         "(footprints fit within one field)",
                         dst_shape[1], dst_shape[0])
    log.info("Stack reference: id=%s ref_shape=%s span=%.3f° (%d candidates)",
             ref.id, ref_shape, choice.span_deg, choice.n_candidates)

    # ---- 2a. The subs no plate solve could place (opt-in) ------------------
    # Deliberately *after* the canvas decision, so a sub placed from a neighbour's
    # stars can never move the canvas. Before the lucky-imaging and readability
    # passes, so a rescued sub is filtered by exactly the same rules as a solved one.
    n_star_matched = 0
    #: The rescued subs' ids, so a path that picks one sub to *represent* a panel can
    #: still prefer one the solver itself placed — see the refine patch below.
    star_matched_ids: set[int] = set()
    if options.star_match_unsolved:
        anchors: list[FrameRow] = [ref]
        if is_mosaic_canvas:
            # A mosaic used to be declined outright here, because the reference sub's
            # stars cover one panel and an off-panel sub has nothing to match against.
            # One anchor per panel is the answer to that, and it keeps the property the
            # decline was protecting: a sub is placed by the panel whose stars it
            # measurably matches, never by a guess about which panel it belongs to.
            # A panel where *nothing* solved still has no anchor and stays out of
            # reach — its subs could only be matched through a neighbour's ~18 %
            # overlap strip, which rarely carries the six mutually-consistent stars
            # the matcher demands, and a centre-shift cap wide enough to admit a whole
            # panel step would also admit a wrong lock.
            panels = _panel_anchors(frames)
            if panels:
                anchors = panels
                log.info("Star-match: %d mosaic panel(s) offer an anchor", len(panels))
            else:
                log.info("Star-match: a mosaic canvas whose pointings do not "
                         "separate, so the reference sub is the only anchor")
        matched, n_attempted = _star_matched_unsolved_frames(
            project, anchors, progress=progress, cancel=cancel,
        )
        frames.extend(matched)
        n_star_matched = len(matched)
        star_matched_ids = {f.id for f in matched if f.id is not None}
        log.info("Star-match: %d of %d un-located sub(s) joined the stack by "
                 "their star patterns", n_star_matched, n_attempted)

    # Every sub this run was *offered* — taken here, before the lucky-imaging cut
    # and before any alignment failure, and recorded beside the run's history row
    # (``Project.set_stack_run_frames``). It is what lets "is this picture behind
    # the light I own?" be answered by membership rather than by a clock: a sub
    # a later Combine brings in was shot before this run and never restored, so
    # the capture-time rule reads it as light the picture already has. A sub the
    # run saw and dropped itself is deliberately *in* this list — a re-stack
    # would drop it again, so it is not light the owner is missing.
    offered_frame_ids = [f.id for f in frames if f.id is not None]

    # Lucky imaging: filter to the top fraction by FWHM (sharper = better).
    if options.lucky_fraction < 1.0:
        with_fwhm = [f for f in frames if f.fwhm_px is not None]
        without_fwhm = [f for f in frames if f.fwhm_px is None]
        if with_fwhm:
            n_keep = max(1, int(len(with_fwhm) * options.lucky_fraction))
            with_fwhm.sort(key=lambda f: f.fwhm_px)  # type: ignore[return-value, arg-type]
            kept = with_fwhm[:n_keep]
            log.info(
                "Lucky imaging: keeping top %d of %d frames (cutoff FWHM %.2f)",
                n_keep, len(with_fwhm),
                with_fwhm[n_keep - 1].fwhm_px or 0.0,
            )
            frames = kept + without_fwhm

    # Readability preflight over the *final* frame list (post lucky-imaging), so
    # the run can name a storage problem instead of leaving it to look like an
    # alignment one. ``_align_for_stack`` already skips a frame with nothing to
    # read, silently, as a benign failure — a target whose Stage-1 cache was
    # cleared while its originals sit on an offline share therefore produces a
    # thin stack (or "no frames could be aligned") with no plain-language reason.
    # One stat() per frame, off the pixel hot path.
    n_unreadable = count_unreadable_frames(frames)
    if n_unreadable:
        log.warning(
            "%d of %d subs have no readable file (neither the Stage-1 cache nor "
            "the original source is on disk) — they cannot be stacked",
            n_unreadable, len(frames),
        )

    # ---- 2b. Hot-pixel map learned from these subs (opt-in) ----------------
    # Before anything reads a sub's pixels (overlap gain, refine patches, both
    # passes), so every read goes through the same repair. The map rides on the
    # calibration bundle's ``apply_raw``, which every sub-reading path already
    # calls; with the option off nothing here runs and ``calibration`` is
    # untouched. Memory: the build holds two uint16 counters and a few frame-sized
    # temporaries per (≤4) worker, sequentially *before* any canvas accumulator
    # exists; the resulting map is one bool plane plus an 8×N gather — tiny next
    # to one in-flight frame, so the passes' memory bound is unchanged.
    n_learned_defects = 0
    lmap = None
    if options.learned_hot_pixel_map and frames:
        from seestack.calibrate.learned_defects import learned_defect_map_for_run

        progress("Finding hot pixels", 0, 1)
        lmap, _learned = learned_defect_map_for_run(
            getattr(project, "project_dir", None), frames, ref_shape,
            max_workers=options.max_workers or (os.cpu_count() or 4),
            cancel=cancel,
            progress=lambda d, t: progress("Finding hot pixels", d, t),
        )
        progress("Finding hot pixels", 1, 1)
        if lmap is not None:
            calibration = _with_learned_defects(calibration, lmap)
            n_learned_defects = lmap.n_defects
    # The learned map is a pixel input the options alone don't pin: adding a
    # night changes the sample and can change the map. An incremental run may
    # only continue a saved state built with the *same* map (or, both times,
    # none), so its fingerprint joins the incremental options hash. ``None``
    # with the option off → the hash is exactly what it was.
    inc_pixel_inputs = None
    if options.learned_hot_pixel_map:
        import hashlib as _hashlib

        inc_pixel_inputs = {"learned_defects": (
            _hashlib.sha256(np.packbits(lmap.mask).tobytes()).hexdigest()
            if lmap is not None else "none")}

    # Build the per-frame weight map. Defaults to all-1.0 unless quality_weighted.
    # On a mosaic the star-count / sky / transparency medians are taken per panel
    # rather than target-wide: those three metrics depend on *where the scope
    # pointed*, and target-wide they can only penalise a panel aimed at an
    # emptier patch of sky (measured 0.73×, i.e. a quarter of that panel's depth
    # thrown away for no reason). See ``weighting``'s module docstring.
    wstats: WeightingStats | None = None
    if options.quality_weighted:
        weights, wstats = compute_frame_weights(
            frames, group_by_pointing=bool(is_mosaic_canvas))
        log.info(
            "Quality weights: %d weighted (median=%.2f range=[%.2f, %.2f]), %d neutral",
            wstats.n_weighted, wstats.median_weight, wstats.min_weight,
            wstats.max_weight, wstats.n_neutral,
        )
    else:
        weights = unit_weights(frames)

    # Build the per-frame photometric scale map (all-1.0 unless enabled). Applied
    # to each frame's pixels *before* accumulation so it flows consistently
    # through every accumulator and rejection path (κ-σ, min/max, drizzle).
    #
    # Auto-enabled on a mosaic canvas for the same reason the final-stack
    # gradient pass below is (and with the same shape): a mosaic's panels are
    # shot at different times through different air, and the corrections that
    # already run automatically only touch the *sky*. The per-frame background
    # flatten removes each frame's additive sky offset and the coverage-leveling
    # pass removes the panel-to-panel sky step — but a panel shot through haze is
    # dimmed **multiplicatively**, which leaves the sky alone and survives both.
    # Gain-matching the frames is the correction for that, so a mosaic gets it
    # without the user having to know the word. Self-neutralising: a run whose
    # subs carry no usable transparency score scales nothing (``n_scaled == 0``)
    # and comes out byte-for-byte as before.
    #
    # On a mosaic the panels are matched against **themselves**, never against
    # each other (``group_by_pointing``): ``transparency_score`` is the median
    # flux of a frame's brightest stars, so a panel aimed at an emptier patch of
    # sky reads as "hazy" to a target-wide comparison and gets gain-matched away
    # from its neighbours — measured at a 2.2× panel step. See
    # ``photometric._pointing_references``.
    pscales: dict[int, float] | None = None
    pstats: PhotometricStats | None = None
    photometric_auto = bool(is_mosaic_canvas) and not options.photometric_normalize
    if options.photometric_normalize or is_mosaic_canvas:
        pscales, pstats = compute_photometric_scales(
            frames, group_by_pointing=bool(is_mosaic_canvas))
        log.info(
            "Photometric normalization%s: %d scaled (median=%.3f range=[%.3f, %.3f]), "
            "%d adjusted, %d neutral, %d panel(s)",
            " (auto for mosaic)" if photometric_auto else "",
            pstats.n_scaled, pstats.median_scale, pstats.min_scale,
            pstats.max_scale, pstats.n_adjusted, pstats.n_neutral,
            pstats.n_pointing_groups,
        )
        # Nothing measurable → don't carry a no-op scale map (keeps the hot path
        # and the provenance honest).
        if pstats.n_scaled == 0:
            pscales = None
            photometric_auto = False

    # …and the half ``transparency_score`` structurally cannot do: match one
    # panel's *gain* to the next. The pass above deliberately compares each panel
    # only against itself, so a panel whose subs were **all** shot through haze
    # is its own reference and stays dim — a visibly darker tile with a step
    # along the join. The only honest evidence for a cross-panel gain is the
    # overlap, where both panels image the same sky; ``overlapgain`` measures it
    # there and returns ``None`` for every case where the evidence is thin. Its
    # panel scale multiplies into the same ``{frame_id: scale}`` map the
    # accumulators already consume, so nothing downstream changes.
    gstats: OverlapGainStats | None = None
    if is_mosaic_canvas and options.panel_gain_match and dst_wcs_text:
        pscales, gstats = _apply_overlap_panel_gain(
            frames, pscales, dst_wcs_text=dst_wcs_text, dst_shape=dst_shape,
            options=options, calibration=calibration)

    # Inverse-variance combine weight: gain-matching a hazy frame up by ``s``
    # amplifies its noise by ``s`` too, so the *weighted-sum* combine down-weights
    # it by ``1/s²`` (and a scaled-down transparent frame is trusted more). Only
    # the final weighted combines (single-pass mean, κ-σ pass 2, drizzle final)
    # use these; the rejection-reference passes (κ-σ pass 1, min/max, drizzle
    # statistics) keep the plain quality ``weights``. When photometric scaling is
    # off (``pscales`` is None), this returns ``weights`` unchanged → byte-for-byte
    # identical stack. NB: the weighted-sum accumulator's coverage map is Σ of the
    # weights fed in, so a photometric run's ``master_coverage.fits`` shifts with
    # the 1/s² factor — a benign diagnostic change. The *leveling* binning no
    # longer rides on it: both the in-stack pass and the editor bin by the honest
    # per-pixel frame count (``frame_coverage`` / the ``_framecov.fits`` sibling),
    # which is what makes the auto-for-mosaic enable above safe.
    combine_weights = combine_weights_with_photometric(weights, pscales)

    # Pre-compute the reference patch for sub-pixel alignment, by aligning
    # the reference frame to itself once and extracting a central luminance
    # window. This happens before the parallel passes so every worker can
    # share it.
    canvas_3 = (dst_shape[0], dst_shape[1], 3)  # needed by the sub-pixel block below
    ref_patch: np.ndarray | None = None
    ref_patch_origin: tuple[int, int] | None = None
    # Per-frame override of that one patch, for a mosaic: ``{frame id: (patch,
    # origin)}``. Empty on a single-field stack and on any mosaic that doesn't
    # split soundly, where every frame keeps the target-wide patch above.
    refine_patch_by_frame: dict[int, tuple[np.ndarray, tuple[int, int]]] = {}
    n_refine_patches = 0
    if options.subpixel_refine:
        built = _build_refine_patch(
            ref, dst_wcs_text=dst_wcs_text, dst_shape=dst_shape,
            canvas_3=canvas_3, options=options, calibration=calibration)
        if built is not None:
            ref_patch, ref_patch_origin = built
            n_refine_patches = 1
    # One patch can only refine the frames whose window overlaps it — every other
    # frame takes the honest "too-small overlap" skip in
    # ``_apply_subpixel_shift_windowed``. On a single field that's nobody (the
    # frames all sit on top of each other), but on an N-panel mosaic it is every
    # sub outside the reference panel: the option quietly delivered its sharpness
    # to ~1/N of the subs. So give each substantial panel its own patch, cut from
    # its own central frame and aligned to the *same* canvas WCS — the shifts
    # therefore stay in one frame of reference, and a panel can't drift relative
    # to its neighbours. Cost: one extra frame load per panel, once, at setup.
    if ref_patch is not None and len(frames) > 1:
        # ``pointing_groups`` is the shared "does this target split into panels?"
        # gate the QC/photometric/weighting paths already use, and it returns
        # None unless at least two groups are substantial — so a single-field
        # target (one cluster) and a mosaic too tightly packed to separate both
        # keep today's single-patch behaviour by construction.
        panel_labels = pointing_groups(
            [(f.ra_center_deg, f.dec_center_deg) for f in frames],
            min_members=REFINE_PANEL_MIN_FRAMES,
        )
        if panel_labels is not None:
            by_label: dict[int, list[FrameRow]] = {}
            for f, label in zip(frames, panel_labels, strict=True):
                if label >= 0:
                    by_label.setdefault(label, []).append(f)
            # The panel the target-wide reference already covers keeps that
            # patch: its frames then correlate against exactly the bytes they do
            # today, so the common panel is bit-for-bit unchanged.
            ref_label = next(
                (label for label, group in by_label.items()
                 if any(f.id is not None and f.id == ref.id for f in group)),
                None,
            )
            for label, group in sorted(by_label.items()):
                if label == ref_label:
                    continue
                centre_frame = _panel_refine_centre(group, star_matched_ids)
                if centre_frame is None:
                    continue
                panel_patch = _build_refine_patch(
                    centre_frame, dst_wcs_text=dst_wcs_text, dst_shape=dst_shape,
                    canvas_3=canvas_3, options=options, calibration=calibration,
                    what=f"panel {label}")
                if panel_patch is None:
                    # This panel keeps the target-wide patch — today's behaviour,
                    # which for a far-off panel means no refinement at all. Losing
                    # one panel's patch must never cost the others theirs.
                    continue
                n_refine_patches += 1
                for f in group:
                    if f.id is not None:
                        refine_patch_by_frame[f.id] = panel_patch
    # Whether refinement is actually *running*, as opposed to merely requested:
    # the patch build can stand down (the reference frame missed the canvas, or
    # barely covers its patch). The provenance card and the history row both key
    # off this rather than off the option, so a stack that never refined reports
    # no roughly-aligned count at all instead of a reassuring "0 were rough".
    refine_active = bool(options.subpixel_refine and ref_patch is not None)

    n = len(frames)
    # Effective options with ``auto_reject`` resolved to a concrete method from the
    # sample count that actually lands on a pixel — the frame count on a single
    # field, the thinnest substantial panel's depth on a mosaic (a 2x2 mosaic three
    # subs deep is a 3-sample problem wearing a 12-frame label; see
    # :func:`auto_reject_depth`). ``eff`` drives the method dispatch, the memory
    # guard, and the STACKER provenance card so all three agree — **and it is
    # ``eff``, not ``options``, that gets persisted as the run's ``options_json``**
    # (see the ``asdict(eff)`` at the ``add_stack_run`` call). ``auto_reject``
    # itself stays True in the record, so "auto picked it" and "this is what ran"
    # are both readable; only the *resolved* keys are overwritten.
    #
    # That distinction is load-bearing for every listing in the app. A Gallery /
    # History / Compare chip reads a run's stored options and says what the
    # picture was made with, so it is only honest because the stored options are
    # the ones that ran: below `drizzle_reject`'s own ``n >= 4`` floor, or when
    # :func:`_afford_drizzle_reject` declines the second pass on an unattended run
    # that is over budget, the record says ``drizzle_reject: false`` and the chip
    # withdraws the promise by itself. The two tests named at the foot of
    # ``tests/test_drizzle_reject.py`` pin exactly that, because the comment that
    # used to stand here said the opposite ("the original options … is what gets
    # persisted") and sent a 2026-09-13 run off to fix a bug that does not exist.
    eff = _resolve_auto_reject(
        options, n, depth=auto_reject_depth(_frame_radecs(frames)))
    # ---- "Auto, when worth it": should this run drizzle itself? ------------
    # Asked only on a run carrying the ``auto_drizzle`` posture — which
    # ``webapp.walkaway`` writes for an unattended stack whose merged options
    # expressed no ``drizzle`` choice, so an explicit ``drizzle`` in the owner's
    # own saved defaults has already won by the time this runs, on *or* off. The
    # engine cannot tell an explicit ``drizzle: false`` from the dataclass
    # default, which is exactly why that gate lives up there and this one is only
    # ``not eff.drizzle`` (never re-scale a drizzle the owner asked for).
    #
    # Decided *here* rather than at submit time for the same reason
    # :func:`_afford_drizzle_reject` is: the question is about the real output
    # canvas — how many subs land on one of *its* pixels — and for a mosaic that
    # union canvas was only just computed a few hundred lines up. Answering it
    # from an estimate would mean a second canvas computation (one WCS read per
    # sub) and a verdict that could differ from the run's own.
    auto_drizzle: AutoDrizzleDecision | None = None
    # What this run would have been had the automatic drizzle said no — kept for
    # the "a plain stack would take about …" half of the sentence below, and
    # taken *here* so it is the same resolved options object, not a re-derivation.
    plain_eff = eff
    if eff.auto_drizzle and not eff.drizzle:
        auto_drizzle = _decide_auto_drizzle(
            frames, n, ref_shape=ref_shape, dst_shape=dst_shape,
            dst_wcs_text=dst_wcs_text, is_mosaic=is_mosaic_canvas,
            memory_budget_gb=memory_budget_gb)
        if auto_drizzle.drizzle:
            # ``drizzle_reject`` comes with it, always. The standard κ-σ/min-max
            # pass does not run under drizzle (see :func:`combine_method`), so
            # turning drizzle on without its own two-pass rejection would hand a
            # walk-away stack back with every satellite and plane trail in it.
            # The pair is priced as one in ``_decide_auto_drizzle``'s budget
            # question for the same reason; whether the second pass is
            # *affordable* in the end is still ``_afford_drizzle_reject``'s
            # answer, immediately below.
            #
            # It also means a target whose saved defaults name **min/max**
            # rejection gets drizzle's κ-σ-style pass instead, which is worth
            # saying plainly: nothing is lost, because the depth bar this
            # decision just cleared is 200 samples on a pixel — eighteen times
            # ``kappa_min_frames``, the depth below which a κ clip cannot pull a
            # lone trail out of statistics that include it. The method swap only
            # ever happens where the swapped-in method provably reaches.
            eff = replace(eff, drizzle=True, drizzle_reject=True,
                          drizzle_scale=float(auto_drizzle.scale))
            log.info(
                "Auto-drizzle: x%g — %d subs on each output pixel (bar %d), "
                "sub-pixel spread %.2f px measured over %d pointing group(s).",
                eff.drizzle_scale, auto_drizzle.samples_per_pixel,
                auto_drizzle.bar, auto_drizzle.dither_px or 0.0,
                auto_drizzle.panels or 1)
        else:
            log.info(
                "Auto-drizzle: not drizzling (%s) — %d subs on each output "
                "pixel against a bar of %d.", auto_drizzle.reason,
                auto_drizzle.samples_per_pixel, auto_drizzle.bar)
    # …and the drizzle half of the same question, which can only be answered here:
    # pricing the two-pass rejection needs the real output canvas, and for a
    # mosaic that union canvas was only just computed. ``eff.drizzle_reject`` then
    # drives the dispatch, the memory guard and the in-flight cap alike, so the
    # three can never disagree about which pass is running.
    # Only a *drizzled* run can want the drizzle rejection: a saved default can
    # carry ``drizzle_reject`` with ``drizzle`` off (the form hides the box, it
    # doesn't clear the value), and that combination has always been an inert
    # no-op — it must not now produce a "not run: over budget" warning or a
    # DRZREJSK card on a run that was never going to run the pass at all.
    _drizzle_reject_wanted = eff.drizzle and eff.drizzle_reject and n >= 4
    eff = replace(eff, drizzle_reject=_afford_drizzle_reject(
        eff, n, dst_shape, memory_budget_gb))
    if _drizzle_reject_wanted and not eff.drizzle_reject:
        # ``eff``, not ``options``: the scale this run is actually building at.
        # They used to be the same number here, and an auto-drizzled run is the
        # case where they are not — ``options.drizzle_scale`` is then whatever
        # the form's default happened to be, which would put a GB figure in this
        # sentence for a canvas nobody was going to allocate.
        _reject_need, _ = _estimate_peak_bytes(
            dst_shape, drizzle=True, drizzle_scale=eff.drizzle_scale,
            drizzle_reject=True)
        _resolved = resolve_stack_memory_budget(memory_budget_gb)
        log.warning(
            "Drizzle outlier rejection not run: its second pass would need "
            "~%.1f GB of working memory, over the ~%.1f GB budget. Stacking "
            "without it rather than refusing the run — lower the drizzle scale "
            "or %s to get it back.",
            _reject_need / 1e9,
            _resolved.bytes / 1e9,
            raise_the_budget_sentence(_resolved.source),
        )
    # ---- …and tell the caller what the drizzle it just chose will cost ------
    # Fired *after* the affordability check above, not beside the decision, so
    # ``cost_class`` is the class this run will really be recorded as: a second
    # pass declined for memory makes it ``drizzle`` rather than
    # ``drizzle+reject``, and the two differ by about 2.5× a sub. Guarded
    # because a sentence on a job row must never be able to fail a stack that is
    # otherwise fine (the same rule every side note in the webapp follows).
    if auto_drizzle is not None and auto_drizzle.drizzle and on_auto_drizzle:
        from dataclasses import asdict

        from seestack.stack.autodrizzle import AutoDrizzleRun as _AutoDrizzleRun
        from seestack.stacktime import stack_cost_class

        try:
            on_auto_drizzle(_AutoDrizzleRun(
                decision=auto_drizzle,
                n_frames=int(n),
                canvas_px=int(dst_shape[0]) * int(dst_shape[1]),
                cost_class=stack_cost_class(asdict(eff), n),
                plain_cost_class=stack_cost_class(asdict(plain_eff), n),
            ))
        except Exception:  # noqa: BLE001 — a side note never fails a stack
            log.warning("auto-drizzle cost note failed", exc_info=True)
    # …and the second half of the same asymmetry, one level up: the *canvas*
    # itself over budget. Dropping the rejection above only frees the extra
    # rejection planes; when even the single pass doesn't fit, the guard below
    # refuses the whole run. For a watching user that refusal is the better
    # outcome — it names the one lever that would fit ("lower the drizzle scale
    # to ×1.3 (~4.2 GB)") and they click it. At 3 a.m. nobody reads it, so the
    # target simply stops producing pictures until the owner next opens the Jobs
    # page — on an install that made a picture yesterday.
    #
    # So on an unattended run only, when the least-destructive fix the engine
    # already computes *is* a smaller super-resolution scale, take it instead of
    # refusing. A picture at ×1.3 beats no picture; nothing is lost but zoom, and
    # the run stamps DRZSCLAD so the finished image says so. Deliberately narrow:
    # only the ``drizzle_scale`` lever is auto-applied. ``reference_canvas`` is
    # not — silently cropping the field a user spent five nights building is a
    # different order of change — and an attended run is untouched.
    drizzle_scale_requested: float | None = None
    if eff.unattended and eff.drizzle:
        _need, _ = _estimate_peak_bytes(
            dst_shape, drizzle=True, drizzle_scale=eff.drizzle_scale,
            drizzle_reject=eff.drizzle_reject)
        _budget = int(_stack_memory_budget_bytes(memory_budget_gb))
        if int(_need) > _budget:
            _fix = _best_memory_fix(
                dst_shape, ref_shape, is_mosaic=is_mosaic_canvas, drizzle=True,
                drizzle_scale=eff.drizzle_scale,
                drizzle_reject=eff.drizzle_reject, reject_arrays=0,
                min_max_reject_count=1, budget=_budget)
            if _fix is not None and _fix.kind == "drizzle_scale":
                drizzle_scale_requested = float(eff.drizzle_scale)
                eff = replace(eff, drizzle_scale=float(_fix.value))
                log.warning(
                    "Unattended stack: the ×%g drizzle canvas would need ~%.1f GB "
                    "of working memory, over the ~%.1f GB budget. Using ×%g "
                    "(~%.1f GB) instead of refusing the run — the picture is "
                    "slightly less zoomed-in, nothing else changes.",
                    drizzle_scale_requested, _need / 1e9, _budget / 1e9,
                    eff.drizzle_scale, _fix.peak_bytes / 1e9,
                )
    # …and the *non-drizzle* half of exactly the same asymmetry, which the block
    # above deliberately left out. A plain stack's least-destructive lever is
    # dropping the **extra** outlier passes — k>1 back to the proven single
    # min/max drop — and that is even safer to take than the scale step above:
    # same canvas, same pixel grid, same output file, just a little less
    # multi-trail rejection. So a walk-away stack with k=3 on a tight budget need
    # not go dark when k=1 would have made the picture. ``reference_canvas`` stays
    # a refusal here for the same reason it does above — cropping a mosaic's field
    # is a different order of change — and an attended run is untouched.
    min_max_reject_count_requested: int | None = None
    _mmr_charged = _min_max_reject_runs(eff, n)
    if eff.unattended and _mmr_charged and eff.min_max_reject_count > 1:
        _arrays = _min_max_reject_arrays(eff.min_max_reject_count)
        _need, _ = _estimate_peak_bytes(
            dst_shape, drizzle=False, drizzle_scale=1.0, reject_arrays=_arrays)
        _budget = int(_stack_memory_budget_bytes(memory_budget_gb))
        if int(_need) > _budget:
            _fix = _best_memory_fix(
                dst_shape, ref_shape, is_mosaic=is_mosaic_canvas, drizzle=False,
                drizzle_scale=1.0, drizzle_reject=False, reject_arrays=_arrays,
                min_max_reject_count=eff.min_max_reject_count, budget=_budget)
            if _fix is not None and _fix.kind == "reduce_outlier_passes":
                min_max_reject_count_requested = int(eff.min_max_reject_count)
                eff = replace(eff, min_max_reject_count=1)
                log.warning(
                    "Unattended stack: dropping %d outlier extremes per side would "
                    "need ~%.1f GB of working memory, over the ~%.1f GB budget. "
                    "Dropping 1 (~%.1f GB) instead of refusing the run — the "
                    "picture is the same size and shape, with a little less "
                    "multi-trail rejection.",
                    min_max_reject_count_requested, _need / 1e9, _budget / 1e9,
                    _fix.peak_bytes / 1e9,
                )
    backend = "GPU (cupy)" if (
        (options.use_gpu is True) or (options.use_gpu is None and GPU_AVAILABLE)
    ) else "CPU (numpy/scipy)"
    log.info(
        "Stacking %d frames into %dx%d canvas — backend=%s, bg_flatten=%s, sigma_clip=%s",
        n, dst_shape[1], dst_shape[0], backend,
        options.background_flatten, eff.sigma_clip,
    )

    # Refuse a stack that would exhaust RAM *before* allocating anything — a
    # drizzled near-cap mosaic canvas can otherwise reach tens of GB and get the
    # whole container OOM-killed (there's no cgroup limit to catch it).
    # (Rejection is skipped below 4 frames, so don't charge its extra arrays.)
    # ``eff`` (not ``options``) from here down: an unattended over-budget run may
    # have just stepped the scale down, and an auto-drizzled one turned drizzle
    # *on* a few hundred lines up — so the guard, the in-flight cap and the
    # drizzler must all price the canvas that is actually allocated.
    _guard_stack_memory(dst_shape, drizzle=eff.drizzle,
                        drizzle_scale=eff.drizzle_scale,
                        drizzle_reject=eff.drizzle_reject,
                        reject_arrays=(_min_max_reject_arrays(eff.min_max_reject_count)
                                       if _min_max_reject_runs(eff, n) else 0),
                        ref_shape=ref_shape, is_mosaic=is_mosaic_canvas,
                        min_max_reject_count=(eff.min_max_reject_count
                                              if _min_max_reject_runs(eff, n) else 1),
                        rejection_map=_records_rejection_map(eff, n),
                        memory_budget_gb=memory_budget_gb)
    # Bound the in-flight aligned/prepared frame buffers (each ~one native
    # reference frame, ``max_workers·2`` of them by default) to the RAM left after
    # the canvas arrays the guard above charged — the guard's estimate never counts
    # these per-worker buffers, so on a many-core box with a large sensor they could
    # OOM a run it just certified "safe". Inert for the Seestar target (small frames
    # / few cores keep the cap above ``max_workers·2``); only ever trims throughput.
    _max_workers = options.max_workers or max(1, (os.cpu_count() or 4))
    max_in_flight = _memory_bounded_in_flight(
        ref_shape, dst_shape,
        max_in_flight=_max_workers * 2,
        drizzle=eff.drizzle, drizzle_scale=eff.drizzle_scale,
        drizzle_reject=eff.drizzle_reject,
        reject_arrays=(_min_max_reject_arrays(eff.min_max_reject_count)
                       if _min_max_reject_runs(eff, n) else 0),
        rejection_map=_records_rejection_map(eff, n),
        memory_budget_gb=memory_budget_gb)
    errors: list[str] = []
    # Set by the κ-σ pass-2 branch to record how much rejection actually clipped
    # (a memory-free trust signal stamped into the output header). None on paths
    # that don't run a data-driven κ-σ pass (mean / min-max / drizzle).
    rej_stats: RejectionStats | None = None
    # Per-pixel *frame count* (2-D) for the coverage_min/max diagnostics, set by
    # the weighted-sum branches. With quality weighting on, ``coverage`` there is
    # Σweights (not a frame count), so the honest "N frames per pixel" figure
    # comes from the accumulator's unweighted count instead. Left None on the
    # min/max path (whose ``coverage`` is already a true count) and the drizzle
    # path (which falls back to its weight map).
    frame_cov: np.ndarray | None = None
    # Per-pixel "how many samples did rejection drop here" map, when the run asked
    # for one (``record_rejection_map``). Filled by the κ-σ and two-pass-drizzle
    # branches below — the two rejections whose decision is data-driven — and left
    # None everywhere else, including on a run that recorded nothing, which is what
    # every consumer reads as "no overlay available".
    rejection_map: np.ndarray | None = None

    # ---- 2b. "Add new subs to the last stack" (opt-in, per target) ---------
    # See :mod:`seestack.stack.incremental`. With the option off nothing here
    # runs beyond one stat() of a crashed run's leftover spill file, so every
    # ordinary stack is byte-for-byte what it was. With it on, ``inc_plan`` says
    # whether this run may continue the saved sums; when it may, the passes
    # below read only ``pass1_frames``/``pass2_frames`` (the new subs) into the
    # restored accumulators, and the weights of *every* sub are re-derived from
    # the yardsticks frozen by the first full stack — identical for the old subs,
    # and the same rule for the new ones.
    from seestack.stack import incremental as _inc

    _inc_out_dir = project.project_dir / "output"
    inc_sidecar = _inc.sidecar_path(_inc_out_dir, options.output_name)
    inc_spill_path = _inc.welford_spill_path(_inc_out_dir, options.output_name)
    if inc_spill_path.exists():
        _inc.discard(inc_spill_path)  # a crashed run's leftover
    inc_spill: Path | None = None
    inc_plan: _inc.IncrementalPlan | None = None
    inc_meta: dict = {}
    inc_reason: str | None = None   # why a requested incremental run went full
    inc_save_state = False          # whether this run leaves state for the next
    pass1_frames: list[FrameRow] = frames
    pass2_frames: list[FrameRow] = frames
    #: The pass whose ``used`` ids are the subs now in the weighted sum.
    inc_pass2_log: _PassFrameLog | None = None
    #: …and the pass whose ``used`` ids are the subs now in the Welford state.
    inc_welford_log: _PassFrameLog | None = None
    #: The weighted-sum accumulator whose state the sidecar saves.
    wsum_for_state: WeightedSumAccumulator | None = None

    def _inc_load(loader: Callable[[Path], dict]) -> dict:
        """Read saved accumulator arrays; a damaged file is removed (so the next
        run rebuilds in full rather than failing on it again) and reported."""
        try:
            state = loader(inc_sidecar)
            if any(a.shape[:2] != tuple(dst_shape) for a in state.values()):
                raise ValueError("saved arrays do not match the canvas")
        except Exception as exc:  # noqa: BLE001 — any damage → remove and say so
            _inc.discard(inc_sidecar)
            raise ValueError(
                "The saved quick-stack state for this target was damaged, so it "
                "has been removed. Stack again and it rebuilds from every sub."
            ) from exc
        return state

    if options.incremental:
        _inc_combine = combine_method(eff, n)
        inc_save_state = _inc.unsupported_reason(
            eff, _inc_combine, is_mosaic=bool(is_mosaic_canvas),
            frames=frames) is None
        _plan = _inc.plan(
            inc_sidecar, options=eff, combine=_inc_combine,
            is_mosaic=bool(is_mosaic_canvas), frames=frames, ref=ref,
            dst_wcs_text=dst_wcs_text, dst_shape=dst_shape,
            min_base=(kappa_min_frames(eff.sigma_kappa)
                      if _inc_combine == "sigma-clip" else 1),
            pixel_inputs=inc_pixel_inputs)
        if _plan.eligible:
            inc_plan = _plan
            inc_meta = _plan.meta
            pass1_frames = _plan.pass1_frames
            pass2_frames = _plan.pass2_frames
            log.info("Incremental stack: %s", _plan.reason)
            if options.quality_weighted:
                weights, wstats = compute_frame_weights(
                    frames, yardsticks=_plan.yardsticks)
            if options.photometric_normalize:
                pscales, pstats = compute_photometric_scales(
                    frames, frozen_reference=_plan.photometric_reference)
                if pstats.n_scaled == 0:
                    pscales = None
            combine_weights = combine_weights_with_photometric(weights, pscales)
        else:
            inc_reason = _plan.reason
            log.info("Incremental stack not possible, stacking every sub: %s",
                     _plan.reason)

    # Periodic pass-1 previews: the legacy quick-look PNG and, when
    # ``save_progress`` is on, the "watch it appear" reel. Wired into the
    # standard (non-drizzle) accumulator paths below; assembled after the
    # outputs are written (post-archive). An incremental run previews the subs
    # it actually reads.
    _ql_frames = pass1_frames or pass2_frames
    ql = _QuickLook(project.project_dir, options.output_name, options,
                    len(_ql_frames), frames=_ql_frames)

    # Honest-accounting: contributing frames that sub-pixel refine had to leave
    # unshifted because the measured shift exceeded its cap (only roughly
    # aligned → possibly soft/doubled stars). A set so the two κ-σ passes, which
    # refine the same frames twice, count each frame once. Stays empty when
    # refine is off (drizzle never refines), so a run with it off is unaffected.
    roughly_ids: set[int] = set()
    # …and the other half of "how did refine actually do?": contributing frames
    # no reference patch could reach (their window shares too little area with
    # one to correlate), which stack at whole-pixel alignment. A set, for the
    # same two-pass reason.
    out_of_reach_ids: set[int] = set()

    # Honest-accounting, storage half: every pass gets a ``_PassFrameLog`` (not
    # only the two-pass ones that re-word their error lines) so the run can count
    # how many *distinct* subs hit a read error. Counting the ``errors`` list
    # itself would double-count a sub that failed both passes — the one case the
    # count most needs to get right, since that sub really is lost.
    pass_logs: list[_PassFrameLog] = []
    n_read_recovered = 0

    def _new_pass_log() -> "_PassFrameLog":
        pass_logs.append(_PassFrameLog())
        return pass_logs[-1]

    # Which combine runs, asked **once**. The three branches below used to
    # re-write their own gates (``min_max_reject and n >= 3`` etc.), which is
    # how a fifth surface — the Stack form — came to disagree with them
    # (v0.323.1). :func:`combine_method` is the definition the ``STACKER``
    # header card and the form already read, so routing the dispatcher through
    # it makes "what the app says it did" and "what it did" the same expression
    # rather than two that happen to agree. The predicate is identical
    # term-for-term to what each ``elif`` carried.
    #
    # ``eff.drizzle`` used to be nothing but ``options.drizzle``, and this
    # comment used to say so; the auto-drizzle decision beside
    # ``_resolve_auto_reject`` is the one thing that moves it, which is exactly
    # why the dispatch, the memory guard and the in-flight cap all read ``eff``.
    combine = combine_method(eff, n)

    # ---- 3a. Drizzle path (alternate accumulator) --------------------------
    if combine == "drizzle":
        from seestack.io.wcs_io import wcs_from_text, wcs_to_text
        from seestack.stack.drizzle_path import DrizzleParams, DrizzleStacker

        ref_wcs = wcs_from_text(dst_wcs_text)
        if ref_wcs is None:
            raise ValueError("reference WCS could not be parsed for drizzle")
        params = DrizzleParams(
            pixfrac=options.drizzle_pixfrac,
            # ``eff``, not ``options``: an unattended over-budget run stepped this
            # down to what the memory budget can hold, and the drizzler must build
            # exactly the canvas the guard above certified.
            scale=eff.drizzle_scale,
            kernel=options.drizzle_kernel,
        )
        # Optional two-pass outlier rejection: pass 1 accumulates value and
        # value² to get per-output-pixel contribution statistics, pass 2
        # re-drizzles with outliers (satellites, plane trails, cosmic rays)
        # zero-weighted. Mirrors the standard path's n>=4 sigma-clip gate.
        # ``eff.drizzle_reject`` already folds in the >=4-frame floor and the
        # affordability check above, so the pass that runs is the one the memory
        # guard was charged for.
        reject = eff.drizzle_reject
        if options.drizzle_reject and n < 4:
            log.info("Drizzle outlier rejection skipped: needs >=4 frames, have %d", n)
        clip = None
        # Only populated on the two-pass (rejection) drizzle, where a frame the
        # statistics pass couldn't read may still be deposited by pass 2.
        dz_stats_log: _PassFrameLog | None = None
        dz_final_log = _new_pass_log()
        if reject:
            stats = DrizzleStacker(ref_wcs, dst_shape, params, compute_stats=True)
            dz_stats_log = _new_pass_log()
            n_stats = _drizzle_pass(
                frames, ref, stats, weights,
                options=options,
                phase_label="Drizzle 1/2 (statistics)",
                progress=progress, cancel=cancel,
                errors=errors,
                calibration=calibration,
                mono=options.mono,
                photometric_scales=pscales,
                max_in_flight=max_in_flight,
                frame_log=dz_stats_log,
            )
            if n_stats == 0 and not cancel():
                raise ValueError("drizzle: no usable frames")
            if not cancel():
                clip = stats.clip_reference(options.sigma_kappa)
            # Free the statistics accumulators before pass 2 allocates its own.
            del stats
        # Only pass 2 is asked to record where samples were dropped: pass 1 builds
        # the mean/σ reference and clips nothing, so a map from it would be empty.
        # ``reject`` gates it too, because a single-pass drizzle has no clip to
        # record — that run writes no sibling, which reads as "no overlay".
        drizzler = DrizzleStacker(
            ref_wcs, dst_shape, params,
            record_rejection_map=bool(reject and options.record_rejection_map))
        log.info("Drizzle: pixfrac=%.2f scale=%.2f kernel=%s reject=%s output=%dx%d",
                 params.pixfrac, params.scale, params.kernel, clip is not None,
                 drizzler.output_canvas_shape[1], drizzler.output_canvas_shape[0])
        n_used = _drizzle_pass(
            frames, ref, drizzler, combine_weights,
            options=options,
            phase_label="Drizzle 2/2 (outlier-clipped)" if clip is not None else "Drizzle",
            clip=clip,
            progress=progress, cancel=cancel,
            errors=errors,
            calibration=calibration,
            mono=options.mono,
            photometric_scales=pscales,
            max_in_flight=max_in_flight,
            frame_log=dz_final_log,
        )
        if n_used == 0 and not cancel():
            raise ValueError("drizzle: no usable frames")
        # A sub the statistics pass blipped on but this one deposited is in the
        # picture; say so on its error line rather than leave the run's error
        # list claiming a frame the header counts as used.
        if dz_stats_log is not None:
            n_read_recovered += _mark_recovered_errors(errors, dz_stats_log,
                                                       dz_final_log)
        # Surface how much the two-pass drizzle rejection actually clipped
        # (only when rejection ran — single-pass drizzle has no clip to tally).
        if clip is not None:
            _dz_contrib, _dz_rej = drizzler.rejection_counts()
            rej_stats = RejectionStats(
                mode="drizzle-reject",
                n_contributed=_dz_contrib,
                n_rejected=_dz_rej,
            )
            rejection_map = drizzler.rejection_map
        result_image = drizzler.result()
        coverage = drizzler.coverage
        # Honest per-pixel *frame count* for the coverage_min/max diagnostics:
        # drizzle's ``coverage`` (out_wht) is Σ of weighted footprint overlap —
        # fractional under quality weighting / pixfrac<1 / scale≠1, so it is not
        # a frame count. Read the accumulator's unweighted count instead (mirrors
        # the standard weighted-sum path). ``coverage`` itself is unchanged, so
        # the coverage map output / level_by_coverage are byte-for-byte identical.
        frame_cov = drizzler.frame_coverage
        # Write outputs against the **drizzle** output canvas, not the
        # reference canvas. The drizzle WCS lives at drizzler.out_wcs.
        dst_wcs_text = wcs_to_text(drizzler.out_wcs)
        dst_shape = drizzler.output_canvas_shape

    # ---- 3a2. Min/max (extremes) rejection: single-pass order statistic ----
    # Takes precedence over κ-σ on the standard path when enabled. Rejects a
    # lone per-pixel extreme (satellite/plane trail, hot/cold sample) that κ-σ
    # can't in a small stack. Needs ≥3 frames to spare two samples.
    elif combine == "min-max-reject":
        mmr = MinMaxRejectAccumulator(canvas_3, reject_count=eff.min_max_reject_count)

        def consume_min_max(aligned: np.ndarray, y0: int, x0: int, weight: float) -> None:
            mmr.add_window(aligned, y0, x0)
            ql.on_frame(mmr.result)

        n_used = _pass(
            frames, ref, dst_wcs_text, dst_shape, weights,
            options=options,
            phase_label="Stacking (min/max reject)",
            consumer=consume_min_max,
            progress=progress, cancel=cancel,
            errors=errors,
            ref_patch=ref_patch, ref_patch_origin=ref_patch_origin,
            refine_patch_by_frame=refine_patch_by_frame,
            calibration=calibration,
            mono=options.mono,
            photometric_scales=pscales,
            max_in_flight=max_in_flight,
            roughly_aligned_ids=roughly_ids,
            out_of_reach_ids=out_of_reach_ids,
            frame_log=_new_pass_log(),
            on_settled=ql.settled,
        )
        ql.close_series(mmr.result)
        if n_used == 0 and not cancel():
            raise ValueError("no frames could be aligned")
        result_image = mmr.result()
        coverage = mmr.coverage
        _mmr_contrib, _mmr_rej = mmr.rejection_counts()
        rej_stats = RejectionStats(
            mode="min-max-reject",
            n_contributed=_mmr_contrib,
            n_rejected=_mmr_rej,
        )

    # ---- 3b. Standard path: pass 1 streaming mean + std --------------------
    # If sigma-clipping is off we go directly to the weighted sum and we're
    # done after one pass.
    elif combine == "sigma-clip":
        # An incremental run continues the saved Welford state (the same three
        # canvas arrays a fresh accumulator allocates) over the new subs only.
        wel = (WelfordAccumulator.from_state(_inc_load(_inc.load_welford_state))
               if inc_plan is not None else WelfordAccumulator(canvas_3))
        p1_log = _new_pass_log()
        p2_log = _new_pass_log()

        def consume_pass1(aligned: np.ndarray, y0: int, x0: int, _weight: float) -> None:
            wel.add_window(aligned, y0, x0)
            ql.on_frame(wel.mean)

        n_used_p1 = _pass(
            pass1_frames, ref, dst_wcs_text, dst_shape, weights,
            options=options,
            phase_label="Pass 1/2 (mean & σ)",
            consumer=consume_pass1,
            progress=progress, cancel=cancel,
            errors=errors,
            ref_patch=ref_patch, ref_patch_origin=ref_patch_origin,
            refine_patch_by_frame=refine_patch_by_frame,
            calibration=calibration,
            mono=options.mono,
            photometric_scales=pscales,
            max_in_flight=max_in_flight,
            roughly_aligned_ids=roughly_ids,
            out_of_reach_ids=out_of_reach_ids,
            frame_log=p1_log,
            on_settled=ql.settled,
        )
        ql.close_series(wel.mean)
        if n_used_p1 == 0 and not cancel() and inc_plan is None:
            raise ValueError("pass 1 produced no usable frames")
        if inc_save_state and not cancel():
            # Park the pass-1 state for the sidecar before it is freed below, so
            # pass 2 runs inside the same memory bound as an ordinary stack.
            inc_spill = _inc.spill_welford(inc_spill_path, wel.state())

        # ---- 4. Pass 2: clipped weighted sum ------------------------------
        mean = wel.mean()
        std = wel.std()
        # Free the pass-1 Welford accumulator (n/mean/M2 — 3 full-canvas arrays)
        # before pass 2 allocates its own buffers. ``mean()``/``std()`` return
        # fresh arrays, so ``wel`` is dead here, and ``del`` also empties the cell
        # the pass-1 consumer closure shares with it. Without this the pass-1
        # accumulator stays live all through pass 2, so the peak is ~7 canvas
        # arrays, not the 4 the OOM guard (``_PEAK_CANVAS_ARRAYS``) charges — a
        # large mosaic the guard certified as safe could then OOM mid-stack. The
        # drizzle two-pass path already frees its pass-1 stats the same way.
        del wel
        wsum = (WeightedSumAccumulator.from_state(_inc_load(_inc.load_wsum_state))
                if inc_plan is not None else WeightedSumAccumulator(canvas_3))
        # Memory-free rejection tally: sum two scalars over the per-pixel keep
        # mask this pass already computes (no extra canvas). "contributed" = the
        # covered samples seen; "rejected" = those clipped by the κ-σ test. Where
        # there's no pass-1 reference to clip against (σ unknown → +inf tol, or
        # mean unknown → keep — see ``_kappa_sigma_keep_mask``) nothing is
        # clipped, so it's excluded from rejected but still counted as
        # contributed — the honest denominator.
        clip_counts = {
            "contributed": int(inc_meta.get("clip_contributed") or 0),
            "rejected": int(inc_meta.get("clip_rejected") or 0),
        }
        # …and, when asked for, the *spatial* half of the same truth: how many
        # samples the clip dropped at each pixel, so the finished picture can show
        # the user the satellite trail it removed rather than only a percentage.
        # One uint16 plane (a sixth of an RGB float32 canvas), charged through the
        # OOM guard by ``_estimate_peak_bytes``; ``None`` when not recording, which
        # is the default and costs nothing.
        rej_map = (
            np.zeros(dst_shape, dtype=np.uint16)
            if options.record_rejection_map else None)

        def consume_clipped(aligned: np.ndarray, y0: int, x0: int, weight: float) -> None:
            wh, ww = aligned.shape[:2]
            mean_win = mean[y0:y0 + wh, x0:x0 + ww]
            std_win = std[y0:y0 + wh, x0:x0 + ww]
            keep = _kappa_sigma_keep_mask(aligned, mean_win, std_win, options.sigma_kappa)
            valid = np.isfinite(aligned)
            dropped = valid & ~keep
            clip_counts["contributed"] += int(valid.sum())
            clip_counts["rejected"] += int(np.count_nonzero(dropped))
            if rej_map is not None:
                # One count per *frame* that lost anything here, OR-ed across the
                # channels — κ-σ clips per channel, and a trail that only reddens
                # a pixel is still a trail the user should see. ``where=`` makes
                # the add saturating rather than wrapping, so a pathological
                # 65 535-sample pixel pins at the top instead of falling to 0.
                win = rej_map[y0:y0 + wh, x0:x0 + ww]
                np.add(win, dropped.any(axis=2), out=win,
                       where=win < np.uint16(65535), casting="unsafe")
            wsum.add_window(np.where(keep, aligned, np.nan), y0, x0, weight=weight)

        n_used_p2 = _pass(
            pass2_frames, ref, dst_wcs_text, dst_shape, combine_weights,
            options=options,
            phase_label="Pass 2/2 (clipped sum)",
            consumer=consume_clipped,
            progress=progress, cancel=cancel,
            errors=errors,
            ref_patch=ref_patch, ref_patch_origin=ref_patch_origin,
            refine_patch_by_frame=refine_patch_by_frame,
            calibration=calibration,
            mono=options.mono,
            photometric_scales=pscales,
            max_in_flight=max_in_flight,
            roughly_aligned_ids=roughly_ids,
            out_of_reach_ids=out_of_reach_ids,
            frame_log=p2_log,
        )
        # ...and the presentation half of the same truth: a sub that blipped in
        # pass 1 and loaded fine in pass 2 still carries its pass-1 error line, so
        # the run's error list would report a failure for a frame ``NFRAMES`` says
        # was combined. Qualify that line (never drop it — see
        # ``_mark_recovered_errors``) so the storage signal survives without the
        # contradiction.
        n_read_recovered += _mark_recovered_errors(errors, p1_log, p2_log)
        # The frames that actually contributed *pixels* are pass 2's — pass 1 only
        # built the mean/σ reference the clip is measured against, and a frame it
        # missed is still combined (``_kappa_sigma_keep_mask`` keeps a sample whose
        # reference is unknown, which is exactly the transient-read-error case it
        # was written for). Counting ``min(p1, p2)`` credited the *smaller* pass, so
        # a sub that blipped in pass 1 and loaded fine in pass 2 was silently left
        # out of NFRAMES, the integration time and the align-failure tally, even
        # though its light is in the picture. Identical on every ordinary run, where
        # the two passes see the same frames; the difference only ever shows up when
        # they diverge, and only ever in the direction of the truth.
        n_used = n_used_p2
        inc_pass2_log = p2_log
        inc_welford_log = p1_log
        wsum_for_state = wsum
        # Pass 1 succeeded but pass 2 aligned nothing (e.g. the cached/source
        # frames became unreadable *between* the two passes on a long run) →
        # ``wsum`` is empty and ``result()`` is all-NaN. Guard it exactly like
        # the min/max, pass-1, and single-pass branches do: raise rather than
        # fall through to writing a silent all-NaN master recorded as a
        # *successful* run with ``n_frames_used=0`` (the same hazard the drizzle
        # two-pass path already guards against). The ``not cancel()`` clause (as
        # on the drizzle path, line ~1107) is essential: a user cancel *during*
        # pass 1 leaves ``n_used_p1>0`` but makes pass 2 break on its first
        # frame (``n_used_p2==0`` → ``n_used==0``), so without it a routine
        # cancel of the *default* κ-σ stack raises a spurious error instead of
        # returning the graceful cancelled result below.
        if n_used == 0 and not cancel() and inc_plan is None:
            raise ValueError("pass 2 produced no usable frames")
        result_image = wsum.result()
        coverage = wsum.coverage
        frame_cov = wsum.frame_coverage
        rej_stats = RejectionStats(
            mode="sigma-clip",
            n_contributed=clip_counts["contributed"],
            n_rejected=clip_counts["rejected"],
        )
        rejection_map = rej_map
    else:
        # Single-pass weighted mean (continuing the saved sums when incremental).
        wsum = (WeightedSumAccumulator.from_state(_inc_load(_inc.load_wsum_state))
                if inc_plan is not None else WeightedSumAccumulator(canvas_3))
        inc_pass2_log = _new_pass_log()
        wsum_for_state = wsum

        def consume_one_pass(aligned: np.ndarray, y0: int, x0: int, weight: float) -> None:
            wsum.add_window(aligned, y0, x0, weight=weight)
            ql.on_frame(wsum.result)

        n_used = _pass(
            pass2_frames, ref, dst_wcs_text, dst_shape, combine_weights,
            options=options,
            phase_label="Stacking",
            consumer=consume_one_pass,
            progress=progress, cancel=cancel,
            errors=errors,
            ref_patch=ref_patch, ref_patch_origin=ref_patch_origin,
            refine_patch_by_frame=refine_patch_by_frame,
            calibration=calibration,
            mono=options.mono,
            photometric_scales=pscales,
            max_in_flight=max_in_flight,
            roughly_aligned_ids=roughly_ids,
            out_of_reach_ids=out_of_reach_ids,
            frame_log=inc_pass2_log,
            on_settled=ql.settled,
        )
        ql.close_series(wsum.result)
        if n_used == 0 and not cancel() and inc_plan is None:
            raise ValueError("no frames could be aligned")
        result_image = wsum.result()
        coverage = wsum.coverage
        frame_cov = wsum.frame_coverage

    # An incremental run read only the new subs; the picture holds every sub in
    # the saved sums as well, and every count below must say so.
    inc_prev_used: set[int] = set()
    if inc_plan is not None:
        inc_prev_used = {int(i) for i in inc_meta.get("used_ids") or []}
        n_used += len(inc_prev_used)
        roughly_ids.update(int(i) for i in inc_meta.get("roughly_ids") or [])
        out_of_reach_ids.update(int(i) for i in inc_meta.get("out_of_reach_ids") or [])

    if cancel():
        _inc.discard(inc_spill)
        return StackResult(
            output_dir=project.project_dir / "output",
            fits_path=Path(),
            tiff_path=Path(),
            preview_path=Path(),
            n_frames_used=n_used,
            canvas_shape=dst_shape,
            coverage_min=0, coverage_max=0,
            options=options,
            cancelled=True,
            errors=errors,
            # A cancelled run produced no picture, but the mismatch was measured
            # before the passes ran and is just as true — say it rather than drop it.
            calibration_warnings=calib_warnings,
        )

    # ---- 4.4. Per-coverage sky leveling -----------------------------------
    # Always run — it's effectively a no-op when coverage is uniform (single-
    # target stacks). For any stack with varying coverage (mosaics, dither
    # margins, partial captures) it kills the panel-rectangle steps that come
    # from per-frame biases the upstream pipeline couldn't fully remove.
    from seestack.bg.coverage_leveling import (
        SEAM_ESTIMATOR_GENERATION,
        level_by_coverage,
    )

    progress("Levelling panels", 0, 1)
    # Bin by the true per-pixel frame count (not the quality-weighted Σ-weight
    # map) so panel-step removal groups pixels by real coverage even under
    # quality weighting; ``frame_cov`` is None only on paths where coverage is
    # already an exact count (min/max), where the fallback is identical.
    result_image = level_by_coverage(
        result_image, coverage, frame_coverage=frame_cov)
    progress("Levelling panels", 1, 1)

    # ---- 4.5. Final-stack gradient removal (with object masking) ----------
    # Auto-enable on mosaic canvases: per-frame bg flatten can't fully
    # eliminate panel-to-panel level differences (different panels see
    # different sky conditions). A masked post-stack gradient pass evens it
    # out without eating the target.
    #
    # A gentle per-frame sky model (``background_model`` plane / quadratic) does
    # **not** switch this pass on by itself. Measured on synthetic single fields
    # (v0.515.0, see CHANGELOG / the M2 report): any automatic curvature removal
    # on the stack — this 256 px grid, or a masked quadratic — takes 50–95 % of a
    # soft nebula filling half the frame or more, even at 30× depth, because
    # without flats such a nebula and a vignette bowl are the same shape to a
    # single field. The gentle model alone keeps the nebula's shape intact; the
    # falloff it leaves is for a learned flat (roadmap R4) or the user's own
    # switch here.
    gentle_bg = options.background_flatten and options.background_model != "mesh"
    do_final_grad = options.final_gradient_removal or is_mosaic_canvas
    if do_final_grad:
        from seestack.bg.final_gradient import FinalGradientOptions, remove_final_gradient

        why = "(auto for mosaic)" if is_mosaic_canvas and not options.final_gradient_removal else ""
        log.info("Final-stack gradient removal %s", why)
        progress("Removing residual gradient", 0, 1)
        fg_opts = FinalGradientOptions(
            enabled=True,
            mode=options.final_gradient_mode,
            box_size=options.final_gradient_box_size,
        )
        if gentle_bg and not is_mosaic_canvas:
            # On a gentle run what is left for this pass is the sky's smooth
            # curvature (vignetting), which a masked low-order surface follows far
            # better than the box grid (measured residual 0.29 vs 1.75–2.05 ADU
            # rms at 15 % falloff) at a similar cost to the nebula. A mosaic keeps
            # the box grid it always got: each panel carries its own sensor-fixed
            # falloff, which no single canvas-wide surface can follow.
            fg_opts.model = "poly"
        result_image = remove_final_gradient(result_image, fg_opts)
        progress("Removing residual gradient", 1, 1)

    # ---- 4.7. Photometric color calibration -------------------------------
    color_cal_note = ""
    if options.color_calibration:
        from seestack.io.wcs_io import wcs_from_text
        from seestack.post.color_cal import ColorCalibrationOptions, calibrate_color

        progress("Photometric color calibration", 0, 1)
        cc_opts = ColorCalibrationOptions(
            enabled=True, mode=options.color_calibration_mode,
        )
        result_image, cc_result = calibrate_color(
            result_image, wcs=wcs_from_text(dst_wcs_text), options=cc_opts,
        )
        log.info("Color cal: mode=%s scale=R%.3f G%.3f B%.3f from %d stars (%s)",
                 cc_result.mode_used, *cc_result.scale_rgb,
                 cc_result.n_stars_used, cc_result.notes)
        color_cal_note = f"{cc_result.mode_used} from {cc_result.n_stars_used} stars"
        progress("Photometric color calibration", 1, 1)

    # ---- 5. Write outputs -------------------------------------------------
    progress("Saving", 0, 1)
    from seestack.stack.output import write_stack_outputs

    # Measure the finished stack's background noise once and reuse it for both the
    # self-documenting FITS header and the run record, so the two never disagree.
    noise_sigma = _compute_noise_sigma(result_image)
    # Measure the finished stack's own median star size (sharpness) once, for both
    # the FITS header and the run record. Normalised to native-frame pixels (see
    # _compute_stack_fwhm) so it's comparable to the per-frame QC fwhm_px.
    stack_fwhm = _compute_stack_fwhm(
        result_image, drizzle=eff.drizzle, drizzle_scale=eff.drizzle_scale)
    # Did the panels of this mosaic actually come out flat? Measured on the same
    # finished image, in units of its own grain, so "How's my stack?" can say so
    # in plain words instead of the owner having to spot a seam grid by eye.
    # None (and free) on every single-field stack.
    seam_residual = _compute_seam_residual(
        result_image, coverage, frame_cov, is_mosaic=bool(is_mosaic_canvas))
    # ...and the other way a panel shows: a region shot with fewer subs is
    # grainier than the rest, however perfectly its sky was levelled. Measured
    # on the same finished image so the health panel can name the rectangle a
    # beginner is looking at instead of calling the picture flat.
    coverage_grain = _compute_coverage_grain(
        result_image, coverage, frame_cov, is_mosaic=bool(is_mosaic_canvas))
    # The min/max order-statistic path combines by rank and ignores per-frame
    # weights, so weighting provenance must not be stamped when it ran. Every
    # other path (drizzle, κ-σ pass 2, plain weighted sum, and the min/max
    # fall-back-to-mean when n < 3) does apply the weights. Asked of the same
    # ``combine_method`` the dispatcher branched on a few hundred lines up, so
    # the WGTMODE/WGTSKIP claim a user reads cannot describe a different combine
    # from the one that ran — this used to be a hand-written copy of the gate.
    weights_applied = not _min_max_reject_runs(eff, n)
    n_roughly = len(roughly_ids)
    # How far refine reached: subs no patch covered. (``n_refine_patches`` was
    # counted as the patches were built, above: one on a single field, plus one
    # per substantial mosaic panel that earned its own.)
    n_out_of_reach = len(out_of_reach_ids)
    if refine_active and n_out_of_reach:
        log.info(
            "Sub-pixel refinement: %d of %d contributing subs were outside every "
            "reference patch and stacked at whole-pixel alignment",
            n_out_of_reach, n_used)
    # Never claim more unreadable subs than actually dropped out of the stack: a
    # frame the preflight found missing whose share came back before its worker
    # read it would otherwise make "couldn't be read" exceed the whole gap.
    n_unreadable = min(n_unreadable, max(0, len(frames) - n_used))
    # Distinct subs that errored in *any* pass, and how many of those a two-pass
    # run combined anyway. A frame that failed both passes appears in both logs
    # and is counted once; a frame with no id is never logged (the same rule the
    # error re-wording and the roughly-aligned tally already use), so on a run
    # over rows straight from the project DB this is exact.
    read_error_ids: set[int] = set()
    for _plog in pass_logs:
        read_error_ids.update(_plog.error_slot)
    n_read_errors = len(read_error_ids)
    n_read_recovered = min(n_read_recovered, n_read_errors)
    # Whether the spatial record of the drops is going beside the picture. Decided
    # here, not inside the writer, so the header card and the file on disk are the
    # same answer: a map that is all-zero writes no sibling (a canvas-sized file
    # saying "nothing was removed", which the absence already says), so the card
    # reads False. ``None`` — no map recorded at all — omits the card entirely,
    # which is what every run before this feature looks like.
    rejection_map_written = (
        bool(np.any(rejection_map)) if rejection_map is not None else None)
    # The deepest pixel on the canvas, for the REJDEPTH/REJNEED/REJREACH cards.
    # Same quantity the run record persists as ``coverage_max`` a few lines down
    # (``frame_cov`` when we have the honest per-pixel frame count, else the
    # coverage map, which *is* a count on the paths that don't), so the header and
    # the DB can never disagree about how deep this stack got. Capped at the
    # frames that actually contributed for the same reason ``stackhealth`` caps
    # it: a weighted coverage can round above the sub count, and overstating the
    # depth is the direction that would *hide* a blind pass.
    _peak_cov = frame_cov if frame_cov is not None else (
        coverage[..., 0] if coverage.ndim == 3 else coverage)
    peak_depth: int | None = None
    half_depth: int | None = None
    if _peak_cov is not None and _peak_cov.size:
        _cov_hi = float(np.nanmax(_peak_cov))
        if np.isfinite(_cov_hi):
            peak_depth = min(int(n_used), int(_cov_hi))
        # …and the depth at least half the picture is at or below, for REJHALF.
        # The same map and the same cap, off the same expression the run record's
        # ``coverage_median_depth`` is computed from below, so the card and the
        # column cannot describe one canvas two ways.
        _cov_mid = coverage_median_depth(_peak_cov)
        if _cov_mid is not None and np.isfinite(_cov_mid):
            half_depth = min(int(n_used), int(_cov_mid))
    header_meta = _build_output_header_meta(project, frames, eff, n_used, wstats,
                                            calibration=calibration, pstats=pstats,
                                            photometric_auto=photometric_auto,
                                            gstats=gstats,
                                            rstats=rej_stats,
                                            weights_applied=weights_applied,
                                            n_roughly_aligned=n_roughly,
                                            refine_active=refine_active,
                                            n_refine_out_of_reach=n_out_of_reach,
                                            n_refine_patches=n_refine_patches,
                                            n_unreadable=n_unreadable,
                                            n_read_errors=n_read_errors,
                                            n_read_recovered=n_read_recovered,
                                            drizzle_reject_declined=(
                                                _drizzle_reject_wanted
                                                and not eff.drizzle_reject),
                                            auto_drizzle=auto_drizzle,
                                            drizzle_scale_requested=(
                                                drizzle_scale_requested),
                                            min_max_reject_count_requested=(
                                                min_max_reject_count_requested),
                                            rejection_map_written=(
                                                rejection_map_written),
                                            peak_depth=peak_depth,
                                            half_depth=half_depth)
    # Provenance for the two opt-in M2 options, stamped only when they ran, so a
    # default run's header is byte-for-byte what it was.
    if eff.background_flatten and eff.background_model != "mesh":
        header_meta["BGMODEL"] = (eff.background_model, "per-frame sky model")
    if n_learned_defects:
        header_meta["HPXLEARN"] = (int(n_learned_defects),
                                   "hot/dead photosites learned from the subs")
    inc_added = (len(inc_pass2_log.used) if inc_plan is not None
                 and inc_pass2_log is not None else None)
    if options.incremental:
        header_meta["INCRMODE"] = ("added" if inc_plan is not None else "full",
                                   "quick-stack: new subs added, or full stack")
        if inc_plan is not None:
            header_meta["INCRADD"] = (int(inc_added or 0), "subs added to the last stack")
            header_meta["INCRBASE"] = (len(inc_prev_used), "subs already in the last stack")
    if noise_sigma is not None:
        header_meta["BKGSIGMA"] = (noise_sigma, "normalized background noise sigma")
    if stack_fwhm is not None:
        header_meta["STKFWHM"] = (stack_fwhm, "median star FWHM, native-frame px")
    if seam_residual is not None:
        header_meta["SEAMRES"] = (seam_residual, "mosaic panel-seam step, in sky sigma")
    if coverage_grain is not None:
        header_meta["GRAINRAT"] = (round(float(coverage_grain.ratio), 4),
                                   "thin region grain / modal region grain")
        header_meta["GRAINTHN"] = (int(coverage_grain.thin_frames),
                                   "subs per pixel in that thin region")
        header_meta["GRAINDEP"] = (int(coverage_grain.deep_frames),
                                   "subs per pixel most of the canvas is at")
        header_meta["GRAINSHR"] = (round(float(coverage_grain.thin_share), 4),
                                   "that thin region's share of the canvas")
    paths = write_stack_outputs(
        project_dir=project.project_dir,
        rgb=result_image,
        coverage=coverage,
        wcs_text=dst_wcs_text,
        out_basename=options.output_name,
        tiff_mode=options.tiff_mode,
        header_meta=header_meta,
        # The honest per-pixel frame count, so the *editor* can bin this mosaic's
        # panels by subs rather than by a sum of weights when it re-levels the
        # sky. The in-stack leveling pass above already gets it directly; the
        # editor reloads from disk and until now had nothing to reload.
        frame_coverage=frame_cov,
        # …and, when the run was asked to record it, *where* rejection dropped
        # samples — so the app can show the user the satellite trail it cleaned
        # out instead of only telling them a percentage.
        rejection_map=rejection_map,
    )
    # Assemble the "watch it appear" reel now that the previous run's reel (if
    # any) has been archived aside by write_stack_outputs — so this becomes the
    # current ``{base}_progress`` sibling. Best-effort; never fails the stack.
    ql.finish()
    progress("Saving", 1, 1)

    # If this run archived a previous output set (a re-stack of an already-stacked
    # target), repoint that previous run's history row at its archived files so it
    # keeps serving *its* image — the new ``master.*`` belongs to this run. Done
    # before recording this run so the freshly-written paths aren't repointed.
    archived = paths.get("archived") or {}
    if archived:
        try:
            project.repoint_stack_runs(archived)
        except Exception as exc:  # noqa: BLE001 — history repoint is non-critical
            log.warning("Could not repoint previous stack run(s): %s", exc)

    # Record this run in the project history.
    run_id: int | None = None
    try:
        from dataclasses import asdict
        from datetime import datetime, timezone
        import json as _json
        from seestack.io.project import StackRunRow

        # Frame-count map for the coverage_min/max diagnostics: the unweighted
        # per-pixel count when we have it (so "N frames per pixel" stays honest
        # under quality weighting — the standard weighted-sum and drizzle paths
        # both provide it), else the coverage map itself (already a true count on
        # the min/max path). Identical to the old coverage[...,0] for an
        # unweighted non-drizzle stack.
        cov_2d = frame_cov if frame_cov is not None else (
            coverage[..., 0] if coverage.ndim == 3 else coverage)
        applied_cal = calibration.describe() if calibration is not None else None
        if applied_cal in (None, "", "none"):
            applied_cal = None
        from seestack.stackhealth import TRANSPARENCY_ESTIMATOR_GENERATION

        capture_start, capture_end = _capture_window(frames)
        capture_hours = _capture_hours(frames)
        # Named before the row so the figure and the generation stamped beside it
        # are read off one expression — a second call here could disagree with
        # the first the moment the estimator's inputs are not deterministic.
        transparency_ratio = _compute_transparency_ratio(project, frames)
        run_id = project.add_stack_run(StackRunRow(
            id=None,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            output_basename=options.output_name,
            fits_path=str(paths["fits"]),
            tiff_path=str(paths["tiff"]),
            preview_path=str(paths["preview"]),
            n_frames_used=n_used,
            canvas_h=dst_shape[0],
            canvas_w=dst_shape[1],
            coverage_min=int(cov_2d.min()),
            coverage_max=int(cov_2d.max()),
            # …and how much of the picture is actually *thin*, which the min/max
            # pair cannot say: ``coverage_min`` is 1 on any dithered stack, so the
            # ratio it forms falls with the sub count instead of describing the
            # border. Persisted so "How's my stack?" can judge a ragged edge by
            # its size rather than by its extreme.
            coverage_thin_frac=coverage_thin_fraction(cov_2d),
            # …and how much of the canvas is empty *black* — the pixels the
            # measure above excludes from both of its terms, so nothing else
            # records them. A mosaic's union canvas is the bounding box of its
            # panels, so its corners are routinely outside every footprint;
            # persisted so "How's my stack?" can say what the black bands are
            # instead of leaving a beginner to wonder if the picture is broken.
            uncovered_frac=uncovered_fraction(cov_2d),
            # …and which rule those two were measured by, so a run stamped under
            # an older one can be told apart and re-derived rather than keeping a
            # wrong note until the target happens to be stacked again.
            coverage_shares_version=COVERAGE_SHARES_VERSION,
            # …and the depth at least half the picture is at or below. The
            # min/max pair above brackets the canvas; on a mosaic neither end
            # describes it, because the minimum is the fringe and the maximum is
            # the corner where four panels meet.
            coverage_median_depth=coverage_median_depth(cov_2d),
            # Persist the *effective* options: when auto_reject resolved to a
            # concrete method, record that method (so the History rejection badge
            # and any re-run reflect what actually ran) while ``auto_reject`` stays
            # True in the record to show it was auto-picked. With auto_reject off
            # (the default), ``eff is options`` so this is byte-for-byte unchanged.
            options_json=_json.dumps(_run_options_record(
                eff, incremental=options.incremental, added=inc_added,
                base=len(inc_prev_used), reason=inc_reason)),
            notes=color_cal_note or None,
            total_exposure_s=_integration_time_s(frames, n_used),
            # When the subs were *shot*, as opposed to when this stack ran —
            # the only honest source for anything that says "shot on …".
            capture_start_utc=capture_start,
            capture_end_utc=capture_end,
            # …and how the light was spread out: the hours it arrived in, so the
            # read side can count the *nights* for the observer's own longitude.
            # A window of 15→18 Nov is equally consistent with two nights and
            # with four; only this says which.
            capture_hours_json=(
                _json.dumps(capture_hours) if capture_hours else None),
            transparency_ratio=transparency_ratio,
            # …and which estimator wrote it, stamped beside the figure for the
            # same reason ``seam_scale`` is: the number carries no scale of its
            # own, v0.304.2 changed what it means on a mosaic, and a reader
            # holding only the number cannot tell a hazy night from a panel with
            # a poorer star field. NULL when there is no figure to date.
            transparency_scale=(TRANSPARENCY_ESTIMATOR_GENERATION
                                if transparency_ratio is not None else None),
            noise_sigma=noise_sigma,
            calstat=applied_cal,
            is_mosaic=bool(is_mosaic_canvas),
            engine_version=app_version,
            # Persist the outlier-rejection tally so "How's my stack?" can name the
            # trails/cosmic-rays the pass removed, without re-reading the FITS. Only
            # recorded when a rejection pass actually ran and saw samples; a plain
            # mean stack leaves both NULL (no clean-up to speak of).
            rejection_fraction=(
                rej_stats.fraction
                if rej_stats is not None and rej_stats.n_contributed > 0 else None
            ),
            rejection_mode=(
                rej_stats.mode
                if rej_stats is not None and rej_stats.n_contributed > 0 else None
            ),
            # Persist the roughly-aligned count (contributing subs refine left
            # unshifted past its cap) so the "How's my stack?" health panel can
            # name the soft-star cause without re-reading the FITS header. Only
            # meaningful when refine ran on a non-drizzle stack — otherwise NULL
            # (mirrors the NROUGHAL card gate), so an off-by-default run records
            # no signal rather than a misleading 0.
            n_roughly_aligned=(
                n_roughly
                if (eff.subpixel_refine and not eff.drizzle and refine_active)
                else None
            ),
            # This stack's own median star size (native-frame px). NULL when too
            # few stars to fit — old runs read NULL and callers self-hide.
            stack_fwhm_px=stack_fwhm,
            # How flat this mosaic's panel joins came out, in units of the
            # picture's own grain. NULL on a single-field stack (no joins) and
            # when it couldn't be measured — callers self-hide either way.
            seam_residual=seam_residual,
            # …and which estimator wrote it, stamped beside the figure rather
            # than left to be inferred from the run's version. The figure carries
            # no scale of its own and v0.313.1 changed what it means, so a reader
            # holding only the number cannot tell a step worth warning about from
            # one an older estimator's own noise invented. NULL when there is no
            # figure to date.
            seam_scale=(SEAM_ESTIMATOR_GENERATION
                        if seam_residual is not None else None),
            # The grain step between a thinly-covered region and the depth most
            # of the canvas was shot at — the panel a levelled mosaic can still
            # show. All four NULL together (a single-field stack, an evenly
            # covered mosaic, or nothing measurable), and the health note reads
            # NULL as "say nothing".
            grain_ratio=(round(float(coverage_grain.ratio), 4)
                         if coverage_grain is not None else None),
            grain_thin_frames=(int(coverage_grain.thin_frames)
                               if coverage_grain is not None else None),
            grain_deep_frames=(int(coverage_grain.deep_frames)
                               if coverage_grain is not None else None),
            grain_thin_share=(round(float(coverage_grain.thin_share), 4)
                              if coverage_grain is not None else None),
            # How long this run took, so the *next* one can be estimated from it
            # rather than from a model of the stacker (see
            # :mod:`seestack.stacktime`). Measured around the whole run —
            # everything a repeat of it would pay again — and recorded only here,
            # on the stacker's own row: an editor export or a channel combine
            # writes a ``stack_runs`` row too and neither is a stack, so both
            # leave it NULL rather than teaching the estimate a rate no stack
            # runs at.
            duration_s=round(time.monotonic() - t_started, 3),
        ))
        # …and which subs it was offered, so the picture can later be measured
        # against the light it never saw (see ``offered_frame_ids`` above).
        project.set_stack_run_frames(run_id, offered_frame_ids)
    except Exception as exc:  # noqa: BLE001 — history is non-critical
        log.warning("Could not record stack run in history: %s", exc)

    # ---- 6. Save the running sums for the next "add new subs" run ----------
    # Only for a run that asked for it and whose combine the state can describe;
    # after the outputs, so the state always belongs to a finished picture. A
    # failure here costs the next run its shortcut, never this run its picture.
    if inc_save_state and inc_pass2_log is not None and wsum_for_state is not None:
        try:
            _wel_ids = (set(int(i) for i in inc_meta.get("welford_ids") or [])
                        | set(inc_welford_log.used)
                        if inc_welford_log is not None else set())
            _used_ids = inc_prev_used | set(inc_pass2_log.used)
            _by_id = {f.id: f for f in frames}
            _old = [_by_id[i] for i in (_used_ids | _wel_ids) if i in _by_id]
            if inc_plan is not None:
                _yard = inc_meta.get("yardsticks")
                _pref = inc_meta.get("photometric_reference")
            else:
                import dataclasses as _dc

                _yard = (_dc.asdict(weight_yardsticks(frames))
                         if options.quality_weighted else None)
                _pref = (photometric_reference(frames)
                         if options.photometric_normalize else None)
            _inc.write_sidecar(inc_sidecar, {
                "options_hash": _inc.options_hash(eff, combine, inc_pixel_inputs),
                "combine": combine,
                "ref_id": ref.id,
                "canvas_wcs": dst_wcs_text,
                "canvas_shape": [int(dst_shape[0]), int(dst_shape[1])],
                "used_ids": sorted(_used_ids),
                "welford_ids": sorted(_wel_ids),
                "frames_digest": _inc.frames_digest(_old),
                "yardsticks": _yard,
                "photometric_reference": _pref,
                "n_used": int(n_used),
                "clip_contributed": int(rej_stats.n_contributed) if rej_stats else 0,
                "clip_rejected": int(rej_stats.n_rejected) if rej_stats else 0,
                "roughly_ids": sorted(int(i) for i in roughly_ids),
                "out_of_reach_ids": sorted(int(i) for i in out_of_reach_ids),
                "run_id": run_id,
            }, wsum_for_state.state(), inc_spill)
            log.info("Saved quick-stack state for the next run (%d subs): %s",
                     len(_used_ids), inc_sidecar.name)
        except Exception as exc:  # noqa: BLE001 — the shortcut is optional
            log.warning("Could not save the quick-stack state: %s", exc)
            _inc.discard(inc_sidecar)
    _inc.discard(inc_spill)

    # Coverage min/max for diagnostics — an honest *frame* count (unweighted)
    # when available, so quality weighting doesn't understate it; else the
    # coverage map (channels share the valid mask in our pipeline). Mirror the
    # history-record slice above: guard ``ndim == 3`` so a future path returning
    # a 2-D coverage map alongside ``frame_cov=None`` takes the whole map, not a
    # wrong ``[..., 0]`` slice.
    cov_2d = frame_cov if frame_cov is not None else (
        coverage[..., 0] if coverage.ndim == 3 else coverage)
    # Mirror the exact gate the ``stack_runs`` row uses (only a rejection pass
    # that saw samples counts) so the returned tally can never disagree with the
    # persisted one.
    _rej_recorded = rej_stats is not None and rej_stats.n_contributed > 0
    return StackResult(
        output_dir=project.project_dir / "output",
        fits_path=paths["fits"],
        tiff_path=paths["tiff"],
        preview_path=paths["preview"],
        n_frames_used=n_used,
        canvas_shape=dst_shape,
        coverage_min=int(cov_2d.min()),
        coverage_max=int(cov_2d.max()),
        options=options,
        errors=errors,
        excluded_frames=excluded_frames,
        n_offered=len(frames),
        n_align_failed=max(0, len(frames) - n_used),
        n_unreadable=n_unreadable,
        n_read_errors=n_read_errors,
        n_read_recovered=n_read_recovered,
        n_roughly_aligned=n_roughly,
        n_star_matched=n_star_matched,
        run_id=run_id,
        rejection_mode=rej_stats.mode if _rej_recorded else None,
        rejection_fraction=rej_stats.fraction if _rej_recorded else None,
        calibration_warnings=calib_warnings,
        incremental_added=inc_added,
        incremental_reason=inc_reason,
    )


def _with_learned_defects(calibration: "CalibrationMasters | None", lmap):
    """``calibration`` with a learned defect map added (a new bundle; the
    original is not mutated). With no masters loaded, a bundle that carries only
    the map — ``apply_raw`` then only repairs, and ``describe()`` stays "none",
    so no ``CALSTAT`` card claims masters that were never applied. A dark-derived
    map already on the bundle is united with the learned one."""
    from dataclasses import replace as _replace

    from seestack.calibrate.apply import CalibrationMasters
    from seestack.calibrate.defects import DefectMap

    if calibration is None:
        return CalibrationMasters(defects=lmap)
    if calibration.defects is not None and calibration.defects.shape == lmap.shape:
        lmap = DefectMap.from_mask(calibration.defects.mask | lmap.mask)
    return _replace(calibration, defects=lmap)


def _run_options_record(eff: StackOptions, *, incremental: bool, added: int | None,
                        base: int, reason: str | None) -> dict[str, Any]:
    """The run's persisted ``options_json``: its effective options, plus — only
    when ``incremental`` was asked for — what that run actually did, so History
    can say "Added 512 new subs to the last stack" (``incremental_added`` and
    ``incremental_base``) or why it stacked every sub (``incremental_reason``).
    With the option off this is exactly ``asdict(eff)``. Readers that build
    options back from a record ignore the extra keys (``coerce_stack_options``)."""
    from dataclasses import asdict

    record = asdict(eff)
    if incremental:
        if added is not None:
            record["incremental_added"] = int(added)
            record["incremental_base"] = int(base)
        elif reason:
            record["incremental_reason"] = reason
    return record


def _imap_bounded(ex: ThreadPoolExecutor, fn, items, max_in_flight: int):
    """Submit at most ``max_in_flight`` tasks to ``ex`` at a time, yielding
    ``(item, future)`` as each completes and only then topping up.

    The plain ``{ex.submit(fn, x): x for x in items}`` pattern submits *every*
    task up front; when each result is a full-resolution image and the consumer
    is slower than the workers, completed results pile up unbounded and can OOM
    the process (thousands of frames × tens of MB each). Capping in-flight work
    bounds peak memory to ~``max_in_flight`` results regardless of frame count.
    """
    it = iter(items)
    item_of: dict = {}
    pending: set = set()
    for item in islice(it, max_in_flight):
        fu = ex.submit(fn, item)
        item_of[fu] = item
        pending.add(fu)
    while pending:
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        for fu in done:
            yield item_of.pop(fu), fu
        for item in islice(it, max_in_flight - len(pending)):
            fu = ex.submit(fn, item)
            item_of[fu] = item
            pending.add(fu)


# Appended to the error line a pass recorded for a frame the *other* pass of a
# two-pass run went on to combine. The line is re-worded rather than dropped: the
# read really did fail, and a NAS share that drops one sub in a hundred is exactly
# what the run's error list exists to show — but leaving it unqualified made the
# list claim a lost sub for a frame ``NFRAMES`` says is in the picture.
RECOVERED_ERROR_SUFFIX = (
    " — read again on the other pass and combined, so this sub IS in the picture")


@dataclass
class _PassFrameLog:
    """Per-frame bookkeeping for one :func:`_pass` / :func:`_drizzle_pass`.

    ``error_slot`` maps a frame's ``id`` to the index of the line that pass
    appended to the run's shared ``errors`` list, so the line can later be
    re-worded **in place**; ``used`` holds the ids that actually contributed
    pixels. Together they let a two-pass run tell a transient read blip
    (failed here, combined there) from a genuinely lost sub, which is the only
    case :func:`_mark_recovered_errors` touches. Optional everywhere — a
    single-pass run simply doesn't ask for one.
    """

    error_slot: dict[int, int] = field(default_factory=dict)
    used: set[int] = field(default_factory=set)


def _mark_recovered_errors(errors: list[str], first: _PassFrameLog,
                           second: _PassFrameLog) -> int:
    """Qualify each error ``first`` recorded for a frame ``second`` combined.

    Returns how many lines were re-worded. A frame that failed **both** passes is
    left exactly as it was — that is the real failure the list is for — and so is
    one that failed the *second* pass, whose light genuinely isn't in the picture
    (``n_frames_used`` is pass 2's count). Idempotent, and a frame with no ``id``
    is never recorded in the first place, so nothing here can mis-attribute a line.
    """
    n = 0
    for fid, slot in first.error_slot.items():
        if fid not in second.used or not (0 <= slot < len(errors)):
            continue
        if errors[slot].endswith(RECOVERED_ERROR_SUFFIX):
            continue
        errors[slot] += RECOVERED_ERROR_SUFFIX
        n += 1
    return n


def _pass(
    frames: list[FrameRow],
    ref: FrameRow,
    dst_wcs_text: str,
    dst_shape: tuple[int, int],
    weights: dict[int, float],
    *,
    options: StackOptions,
    phase_label: str,
    consumer: Callable[[np.ndarray, int, int, float], None],
    progress: ProgressFn,
    cancel: CancelFn,
    errors: list[str],
    ref_patch: np.ndarray | None = None,
    ref_patch_origin: tuple[int, int] | None = None,
    refine_patch_by_frame: dict[int, tuple[np.ndarray, tuple[int, int]]] | None = None,
    calibration: "CalibrationMasters | None" = None,
    mono: bool = False,
    photometric_scales: dict[int, float] | None = None,
    max_in_flight: int | None = None,
    roughly_aligned_ids: set[int] | None = None,
    out_of_reach_ids: set[int] | None = None,
    frame_log: _PassFrameLog | None = None,
    on_settled: Callable[[FrameRow, bool], None] | None = None,
) -> int:
    """
    Run one pass over ``frames``, feeding each windowed aligned image plus its
    canvas offset and per-frame quality weight into
    ``consumer(window_rgb, y0, x0, weight)``. Returns the number of frames
    that contributed (post-error).

    ``on_settled`` (optional) is called once per frame as soon as the pass has
    decided its fate — ``(frame, True)`` immediately after the consumer absorbed
    it, still holding the consumer's lock, and ``(frame, False)`` for one that
    errored or missed the canvas. It exists so a caller can both *count* the
    frames this pass got through and read the accumulator at a consistent moment
    (:meth:`_QuickLook.settled`). It must not raise.

    ``roughly_aligned_ids`` (optional): a mutable set the pass adds a
    contributing frame's ``id`` to when sub-pixel refine measured a shift past
    its cap (the frame stacked unshifted — only *roughly* aligned). Threaded in
    (rather than returned) so the same set dedupes across the two κ-σ passes,
    which refine the same frames twice. Left empty when refine is off. Purely an
    honest-accounting signal; it never changes which frames contribute.
    ``out_of_reach_ids`` is its sibling for the other way refine can decline: no
    reference patch overlapped the frame's window at all.

    ``refine_patch_by_frame`` (optional): ``{frame id: (patch, origin)}`` — the
    reference patch a *particular* frame should correlate against, overriding
    ``ref_patch``. Set by a mosaic run, which builds one patch per panel so the
    step reaches every panel's subs rather than only the reference panel's; a
    frame with no entry (single field, an unsplit mosaic, a panel whose patch
    couldn't be built) falls back to ``ref_patch`` exactly as before.

    ``max_in_flight`` caps how many aligned frame buffers may be in flight at once
    (memory-bounded by the caller via :func:`_memory_bounded_in_flight`); when None
    it falls back to ``max_workers·2`` — the historical bound.

    ``photometric_scales`` (optional) gain-matches each frame's *pixels* by an
    in-place multiply before the consumer sees them, so the scaling is applied
    identically in every pass and every accumulator/rejection path.

    ``frame_log`` (optional) records which frames this pass errored on (and where
    it put each line in ``errors``) and which contributed, so a two-pass caller can
    qualify a pass-1 error for a frame pass 2 combined — see
    :func:`_mark_recovered_errors`.
    """
    total = len(frames)
    progress(phase_label, 0, total)
    max_workers = options.max_workers or max(1, (os.cpu_count() or 4))
    in_flight = max_in_flight if max_in_flight is not None else max_workers * 2
    used = 0
    done = 0
    consumer_lock = threading.Lock()

    bg_opts = options.background_options()
    sp_refine = options.subpixel_refine and ref_patch is not None
    def _submit(f: FrameRow):
        # This frame's own panel patch when the run built one, else the
        # target-wide reference patch (the single-field case, and every frame on
        # the reference panel).
        patch, origin = ref_patch, ref_patch_origin
        if refine_patch_by_frame and f.id is not None:
            patch, origin = refine_patch_by_frame.get(f.id, (patch, origin))
        return _align_for_stack(
            f, dst_wcs_text, dst_shape, bg_opts,
            options.use_gpu, options.suppress_hot_pixels, options.hot_pixel_sigma,
            patch if sp_refine else None,
            origin if sp_refine else None,
            sp_refine,
            calibration,
            mono,
        )

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        # Bounded in-flight work: aligned full-res frames must not pile up
        # faster than the (serialised) consumer drains them, or thousands of
        # frames will OOM the process.
        for f, fut in _imap_bounded(ex, _submit, frames, in_flight):
            done += 1
            if cancel():
                progress(phase_label + " (cancelled)", done, total)
                break
            try:
                aligned = fut.result()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{Path(f.source_path).name}: {type(exc).__name__}: {exc}")
                if frame_log is not None and f.id is not None:
                    frame_log.error_slot[f.id] = len(errors) - 1
                if on_settled is not None:
                    on_settled(f, False)
                progress(phase_label, done, total)
                continue
            if aligned is None:
                # Frame failed to load, or its footprint didn't intersect the
                # canvas (e.g. a stray frame from a different target).
                if on_settled is not None:
                    on_settled(f, False)
                progress(phase_label, done, total)
                continue
            win_rgb, y0, x0, roughly, out_of_reach = aligned
            if roughly and roughly_aligned_ids is not None and f.id is not None:
                # Refine measured a shift past the cap, so this contributing
                # frame stacked only roughly aligned. Record its id (a set, so
                # a κ-σ two-pass counts it once).
                roughly_aligned_ids.add(f.id)
            if out_of_reach and out_of_reach_ids is not None and f.id is not None:
                # No reference patch overlapped this frame's window, so refine
                # never ran on it at all — the same set-dedupe reasoning.
                out_of_reach_ids.add(f.id)
            if photometric_scales is not None:
                scale = photometric_scales.get(f.id if f.id is not None else -1, 1.0)
                if scale != 1.0:
                    # ``win_rgb`` is this frame's own freshly-reprojected array,
                    # so scale it in place (no extra allocation on the hot path);
                    # NaN gaps stay NaN, preserving coverage.
                    win_rgb *= np.float32(scale)
            w = weights.get(f.id if f.id is not None else -1, 1.0)
            with consumer_lock:
                consumer(win_rgb, y0, x0, w)
                # Still inside the lock, so a hook that reads the accumulator
                # sees exactly the frames that have gone in — which is what
                # makes a cumulative "nights so far" snapshot honest
                # (``_QuickLook.settled``).
                if on_settled is not None:
                    on_settled(f, True)
            used += 1
            if frame_log is not None and f.id is not None:
                frame_log.used.add(f.id)
            progress(phase_label, done, total)
    return used


def _drizzle_pass(
    frames: list[FrameRow],
    ref: FrameRow,
    drizzler,
    weights: dict[int, float],
    *,
    options: StackOptions,
    progress: ProgressFn,
    cancel: CancelFn,
    errors: list[str],
    phase_label: str = "Drizzle",
    clip: tuple[np.ndarray, np.ndarray] | None = None,
    calibration: "CalibrationMasters | None" = None,
    mono: bool = False,
    photometric_scales: dict[int, float] | None = None,
    max_in_flight: int | None = None,
    frame_log: _PassFrameLog | None = None,
) -> int:
    """
    One-shot drizzle accumulation. Drizzle's ``add_image`` mutates internal
    state, so we serialise additions on one thread but parallelise the per-
    frame load+debayer+bg-flatten+pixmap on workers. Workers return prepared
    payloads; the consumer thread feeds them into the drizzler.

    ``max_in_flight`` caps how many prepared frame buffers may be in flight at once
    (memory-bounded by the caller via :func:`_memory_bounded_in_flight`); when None
    it falls back to ``max_workers·2`` — the historical bound.

    ``frame_log`` (optional) records this pass's per-frame errors and contributions
    for :func:`_mark_recovered_errors`, exactly as :func:`_pass` does.
    """
    from seestack.io.wcs_io import wcs_from_text

    total = len(frames)
    progress(phase_label, 0, total)
    max_workers = options.max_workers or max(1, (os.cpu_count() or 4))
    in_flight = max_in_flight if max_in_flight is not None else max_workers * 2
    bg_opts = options.background_options()
    used = 0
    done = 0

    def prepare(frame: FrameRow):
        path = readable_frame_path(frame)
        if not path or not frame.wcs_json:
            return None
        from seestack.bg.hot_pixels import suppress_hot_cold_pixels
        from seestack.bg.per_frame import subtract_background
        from seestack.io.fits_loader import bilinear_debayer, load_seestar_raw

        raw, info = load_seestar_raw(path, debayer=False, out_dtype=np.float32)
        if calibration is not None:
            raw = calibration.apply_raw(raw, light_exposure_s=info.exposure_s)
        if mono:
            rgb = np.repeat(raw[..., None], 3, axis=2)
        else:
            pattern = frame.bayer_pattern or info.bayer_pattern or "RGGB"
            rgb = bilinear_debayer(raw, pattern=pattern)
        # Same per-frame cleanup order as the standard path (align_one):
        # debayer → hot-pixel suppression → background flatten.
        if options.suppress_hot_pixels:
            rgb = suppress_hot_cold_pixels(
                rgb, sigma=options.hot_pixel_sigma, use_gpu=options.use_gpu
            )
        if bg_opts.enabled:
            rgb = subtract_background(rgb, bg_opts, use_gpu=options.use_gpu)
        # Photometric gain-match (in place — ``rgb`` is this frame's own array),
        # applied after the sky is zeroed so it scales signal, not the pedestal.
        if photometric_scales is not None:
            scale = photometric_scales.get(frame.id if frame.id is not None else -1, 1.0)
            if scale != 1.0:
                rgb = rgb * np.float32(scale)
        in_wcs = wcs_from_text(frame.wcs_json)
        if in_wcs is None:
            return None
        # The frame's drizzle pixmap is pure per-frame work: building it here,
        # on a worker, takes ~0.65 s a sub off the serial consumer below (audit
        # 2026-11-26, perf I-3). Same function, same inputs — the same pixmap.
        pixmap_for = getattr(drizzler, "pixmap_for", None)
        pixmap = pixmap_for(in_wcs, rgb.shape[:2]) if pixmap_for is not None else None
        return rgb, in_wcs, pixmap

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        # Bounded in-flight work: prepared full-res RGB frames must not pile up
        # faster than the (serialised) drizzler consumes them — submitting all
        # frames at once is what drove the OOM on large (5k+ frame) targets.
        for f, fut in _imap_bounded(ex, prepare, frames, in_flight):
            done += 1
            if cancel():
                progress(phase_label + " (cancelled)", done, total)
                break
            try:
                payload = fut.result()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{Path(f.source_path).name}: {type(exc).__name__}: {exc}")
                if frame_log is not None and f.id is not None:
                    frame_log.error_slot[f.id] = len(errors) - 1
                progress(phase_label, done, total)
                continue
            if payload is None:
                progress(phase_label, done, total)
                continue
            rgb, in_wcs, pixmap = payload
            try:
                extra = {"pixmap": pixmap} if pixmap is not None else {}
                aligned = drizzler.add_frame(
                    rgb, in_wcs,
                    weight=weights.get(f.id if f.id is not None else -1, 1.0),
                    clip=clip, **extra)
                # Only count a frame that actually intersected the canvas.
                # A stray sub from a different pointing reprojects entirely
                # off-canvas and deposits nothing — counting it would inflate
                # n_frames_used / hide the align failure (NALIGNFL), and, worse,
                # if *every* frame is off-canvas it would slip past the
                # ``n_used == 0`` guard and write an all-NaN image to disk.
                # This mirrors the standard path's ``align_one`` → ``None`` skip.
                if aligned:
                    used += 1
                    if frame_log is not None and f.id is not None:
                        frame_log.used.add(f.id)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{Path(f.source_path).name}: drizzle add_image: {exc}")
                if frame_log is not None and f.id is not None:
                    frame_log.error_slot[f.id] = len(errors) - 1
            progress(phase_label, done, total)
    return used


def _align_for_stack(
    frame: FrameRow,
    dst_wcs_text: str,
    dst_shape: tuple[int, int],
    bg_options: BackgroundOptions,
    use_gpu: bool | None,
    suppress_hot_pixels: bool,
    hot_pixel_sigma: float,
    ref_patch: np.ndarray | None,
    ref_patch_origin: tuple[int, int] | None,
    subpixel_refine: bool,
    calibration: "CalibrationMasters | None" = None,
    mono: bool = False,
) -> tuple[np.ndarray, int, int, bool, bool] | None:
    """
    Worker entry point. Returns ``(window_rgb, y0, x0, roughly_aligned,
    refine_out_of_reach)`` — the reprojected frame cropped to its footprint, its
    canvas offset, and the two ways sub-pixel refine can decline: ``True`` when
    it measured a shift past its cap so the frame stacks only *roughly* aligned
    (unshifted), and ``True`` when the frame's window shared too little area with
    the reference patch to correlate at all (a mosaic panel no patch covers).
    ``None`` on benign failure (missing file, no WCS, footprint off-canvas). Both
    flags are ``False`` when refine didn't run; neither affects the pixels.
    """
    path = readable_frame_path(frame)
    if not path:
        return None
    if not frame.wcs_json:
        return None
    refine_stats: dict = {}
    result = align_one(
        fits_path=path,
        bayer_pattern=frame.bayer_pattern,
        src_wcs_text=frame.wcs_json,
        dst_wcs_text=dst_wcs_text,
        dst_shape=dst_shape,
        background_options=bg_options,
        use_gpu=use_gpu,
        suppress_hot_pixels=suppress_hot_pixels,
        hot_pixel_sigma=hot_pixel_sigma,
        ref_patch=ref_patch,
        ref_patch_origin=ref_patch_origin,
        subpixel_refine=subpixel_refine,
        calibration=calibration,
        mono=mono,
        refine_stats=refine_stats,
    )
    if result is None:
        return None
    win_rgb, _win_valid, y0, x0 = result
    return (win_rgb, y0, x0, bool(refine_stats.get("over_cap")),
            bool(refine_stats.get("out_of_reach")))


# Keep at most this many evenly-spaced snapshots in the progress reel, so a
# 5,000-sub run doesn't hoard memory or produce a bloated animation — ~a dozen
# frames make a smooth "watch it appear" clip.
_PROGRESS_MAX_FRAMES = 12
# Don't bother assembling a reel from fewer than this — too few frames to read
# as an animation (a 2-frame stack has nothing to "watch come together").
_PROGRESS_MIN_FRAMES = 3
# Downscale reel frames to this width so the in-memory buffer stays tiny
# regardless of a mosaic's full canvas size (bounded ~a dozen small frames).
_PROGRESS_FRAME_WIDTH = 800


def _render_preview(rgb: np.ndarray, max_w: int):
    """Autostretch + downscale an accumulator state to a small RGB PIL image.

    NaN is passed straight through — ``autostretch`` is nan-aware and must
    compute its stats over covered pixels only (a mosaic's no-data gaps would
    otherwise wreck the colour balance).
    """
    from PIL import Image
    from seestack.render.thumbnail import autostretch

    stretched = autostretch(rgb.astype(np.float32, copy=False))
    u8 = pack_unit(np.clip(stretched, 0, 1))
    h, w = u8.shape[:2]
    if w > max_w:
        new_w = max_w
        new_h = max(1, int(round(h * (new_w / w))))
        return Image.fromarray(u8, "RGB").resize((new_w, new_h), Image.BOX)
    return Image.fromarray(u8, "RGB")


@dataclass(frozen=True)
class _NightPlan:
    """How the progress reel's snapshots line up with the nights the subs were
    shot on — the "one frame per capture night, cumulative" reel.

    ``chunk_of_frame`` maps a frame id to its step index; a step is one or more
    *consecutive* observing nights (several only when the target has more nights
    than a reel has room for). ``end_ts`` holds each step's last capture stamp,
    so a cumulative frame can be captioned with the range it covers.
    """

    #: Frame id → step index (0-based, in capture order).
    chunk_of_frame: dict[int, int]
    #: The first capture stamp in the whole series — every step starts here,
    #: because every step is cumulative.
    start_ts: str
    #: Per step, the last capture stamp inside it.
    end_ts: tuple[str, ...]
    #: Per step, how many frames the whole series holds up to and including it.
    #: This is what a boundary is *counted* against rather than watched for —
    #: see :meth:`_QuickLook.settled`.
    cumulative: tuple[int, ...]

    @property
    def n_steps(self) -> int:
        return len(self.end_ts)


def plan_capture_nights(frames: Sequence[FrameRow],
                        max_steps: int = _PROGRESS_MAX_FRAMES,
                        min_steps: int = _PROGRESS_MIN_FRAMES) -> _NightPlan | None:
    """Group ``frames`` — **in the order they will be stacked** — into at most
    ``max_steps`` cumulative capture-night steps, or ``None`` when they cannot
    honestly be read that way.

    Pure, so it is unit-tested directly. It answers ``None`` — meaning "keep the
    evenly-spaced reel" — in every case where a night-by-night story would be a
    lie rather than a picture:

    * a frame with no readable capture stamp (nothing places it on a night);
    * a stacking order that is **not** non-decreasing in capture night. The reel
      snapshots a *cumulative* accumulator, so "nights 1–2" is only true if no
      night-3 sub has already gone in. Lucky imaging re-orders the list by FWHM
      (``options.lucky_fraction``), which is exactly this case;
    * fewer than ``min_steps`` distinct nights — one or two nights is not a
      progression, and :data:`_PROGRESS_MIN_FRAMES` already refuses to assemble
      a reel that short.

    A target with more nights than ``max_steps`` gets consecutive nights grouped
    into that many steps rather than losing the feature: the caption then names
    the range (``"11-14 Sep 2024 · 600 subs"``), which is what
    :func:`seestack.render.deepening.deepening_frame_label` already writes for
    the cross-run reel.

    The night boundary is UTC noon (:func:`seestack.activity_calendar.night_date_of`
    with no longitude), so a dusk-to-dawn session lands on one date. The engine
    has no observer longitude — that is a webapp setting — so a session split
    across UTC noon would read as two nights; for the Seestar's own timestamps
    that costs at most a step boundary in the wrong place, never a wrong picture.
    """
    from seestack.activity_calendar import night_date_of

    nights: list = []
    for f in frames:
        ts = getattr(f, "timestamp_utc", None)
        night = night_date_of(ts) if ts else None
        if night is None:
            return None
        nights.append(night)
    if not nights or any(b < a for a, b in zip(nights, nights[1:], strict=False)):
        return None

    ordered: list = []
    for night in nights:
        if not ordered or night != ordered[-1]:
            ordered.append(night)
    if len(ordered) < min_steps:
        return None

    # Consecutive nights per step, front-loaded so any remainder lands on the
    # earliest steps and the last step is never the fat one (the finished
    # picture should be its own frame).
    n_steps = min(len(ordered), max(1, int(max_steps)))
    per, extra = divmod(len(ordered), n_steps)
    step_of_night: dict = {}
    at = 0
    for step in range(n_steps):
        take = per + (1 if step < extra else 0)
        for night in ordered[at:at + take]:
            step_of_night[night] = step
        at += take

    chunk_of_frame: dict[int, int] = {}
    last_ts: list[str] = [""] * n_steps
    per_step = [0] * n_steps
    for f, night in zip(frames, nights, strict=True):
        step = step_of_night[night]
        if f.id is not None:
            chunk_of_frame[f.id] = step
        last_ts[step] = str(f.timestamp_utc)
        per_step[step] += 1
    cumulative: list[int] = []
    running = 0
    for count in per_step:
        running += count
        cumulative.append(running)
    return _NightPlan(
        chunk_of_frame=chunk_of_frame,
        start_ts=str(frames[0].timestamp_utc),
        end_ts=tuple(last_ts),
        cumulative=tuple(cumulative),
    )


class _QuickLook:
    """Periodic previews of the accumulator during pass 1.

    Drives two independent, best-effort outputs that share the (expensive)
    autostretch when a frame is due for both:

    * the legacy single overwritten ``{base}_quicklook.png`` — a live peek for
      very long runs, every ``quick_look_interval`` frames (unchanged); and
    * the opt-in ``save_progress`` reel — up to ``_PROGRESS_MAX_FRAMES``
      snapshots held in memory and, once the stack finishes, assembled by
      :func:`assemble_progress_reel` into a small looping "watch your picture
      come together" animation beside the master.

    **The reel's snapshots land on capture-night boundaries when they can.**
    Given the ordered frame list, :func:`plan_capture_nights` says whether the
    stack can be read as "night 1; nights 1–2; …"; when it can, a snapshot is
    taken as each step's last sub is *settled*. That is the owner's own request —
    *"a progression video … ordered by when the subs were shot, so I can see how
    my added frames affect targets"* — and it costs **no extra stacking**: the
    accumulator is already cumulative, so snapshotting it at the boundaries
    yields every step for the price of one pass. When the frames cannot be read
    that way (no capture stamps, a reordered list, fewer than three nights) it
    falls back to the evenly-spaced reel this class has always produced.

    **A boundary is counted, not watched for, because the pass completes out of
    order.** :func:`_imap_bounded` yields each frame *as it completes*, so the
    accumulator absorbs the list in roughly — not exactly — capture order, with
    the disorder bounded by the in-flight window. Snapshotting "when a sub from
    the next night turns up" would therefore fire almost immediately on a small
    stack. Counting settled frames against the plan's own cumulative totals
    instead makes the step boundaries **exact in number** — the caption's sub
    count is always the picture's true depth — and leaves only which specific
    subs of the boundary night are in, off by at most the in-flight window
    (a handful, against the hundreds of subs a real night holds).

    Every snapshot carries the same corner caption the cross-run "night after
    night" reel uses, so a downloaded clip still tells its story frame by frame.

    Neither output may ever fail the stack, so every save is guarded.
    """

    def __init__(self, project_dir: Path, out_basename: str,
                 options: "StackOptions", total_frames: int,
                 frames: Sequence[FrameRow] | None = None) -> None:
        from seestack.stack.output import safe_basename

        self.project_dir = Path(project_dir)
        # Sanitise like write_stack_outputs: output_name is free-text from the
        # web API, so it must never place a separator/``..`` into the reel path.
        self.out_basename = safe_basename(out_basename)
        self.counter = 0
        self.ql_interval = max(0, int(options.quick_look_interval))
        want_progress = bool(getattr(options, "save_progress", False))
        self.night_plan = (
            plan_capture_nights(frames)
            if want_progress and frames else None
        )
        # Aim for ~a dozen evenly-spaced snapshots regardless of stack size —
        # the fallback when the run has no readable night structure.
        self.progress_interval = (
            max(1, total_frames // _PROGRESS_MAX_FRAMES)
            if want_progress and total_frames > 0 and self.night_plan is None
            else 0
        )
        self.progress_frames: list = []
        #: The accumulator-result callable the consumer last handed us, so a
        #: boundary snapshot can reach the same accumulator without having the
        #: consumer's own closure.
        self._result_fn = None
        #: Frames whose fate this pass has decided, contributed or not — the
        #: clock the plan's cumulative boundaries are read against.
        self._settled = 0
        #: The next step still waiting for its snapshot.
        self._next_step = 0
        self._any_contributed = False

    @property
    def enabled(self) -> bool:
        return (self.ql_interval > 0 or self.progress_interval > 0
                or self.night_plan is not None)

    def _snapshot(self, rgb, end_ts: str | None) -> None:
        """Keep one small captioned reel frame. Caller guards against failure."""
        from seestack.render.deepening import (
            _draw_corner_label,
            deepening_frame_label,
        )

        img = _render_preview(rgb, _PROGRESS_FRAME_WIDTH)
        if self.night_plan is not None and end_ts:
            label = deepening_frame_label(
                self.night_plan.start_ts, self.counter, end_ts)
        else:
            n = self.counter
            label = f"{n} sub" if n == 1 else f"{n} subs"
        self.progress_frames.append(_draw_corner_label(img, label))

    def settled(self, frame: FrameRow, contributed: bool) -> None:
        """Called once per frame, as soon as the pass has decided its fate.

        ``contributed`` is False for a frame that errored or missed the canvas —
        it still moves the clock, because the plan counts *frames offered*, which
        is the only count that reaches its boundaries whatever the night's luck.
        A snapshot is only ever taken on a contributed frame, where the caller
        holds the consumer's lock and the accumulator is in a consistent state;
        a boundary crossed on a failure is picked up by the next contributed
        frame (or, for the final step, by :meth:`close_series`).

        The last step is deliberately left to :meth:`close_series`, so the reel's
        closing frame is always the finished picture rather than whatever the
        count happened to land on. No-op unless the night reel is active.
        """
        plan = self.night_plan
        if plan is None:
            return
        self._settled += 1
        self._any_contributed = self._any_contributed or contributed
        if not contributed or self._result_fn is None:
            return
        while (self._next_step < plan.n_steps - 1
               and self._settled >= plan.cumulative[self._next_step]
               and len(self.progress_frames) < _PROGRESS_MAX_FRAMES):
            step, self._next_step = self._next_step, self._next_step + 1
            try:
                self._snapshot(self._result_fn(), plan.end_ts[step])
            except Exception as exc:  # noqa: BLE001 — never fail the stack over a peek
                log.warning("Progress reel night snapshot failed: %s", exc)

    def close_series(self, result_fn) -> None:
        """Close the last step, with the accumulator still alive.

        Called right after the pass returns and before the accumulator is freed,
        so the reel ends on the finished picture. No-op unless the night reel is
        active and something actually went in.
        """
        plan = self.night_plan
        if plan is None or not self._any_contributed:
            return
        if len(self.progress_frames) >= _PROGRESS_MAX_FRAMES:
            return
        try:
            self._snapshot(result_fn(), plan.end_ts[-1])
        except Exception as exc:  # noqa: BLE001 — never fail the stack over a peek
            log.warning("Progress reel final snapshot failed: %s", exc)

    def on_frame(self, result_fn) -> None:
        """Called once per accumulated frame with a lazy accumulator-result fn."""
        if not self.enabled:
            return
        self.counter += 1
        # Remembered for the night reel, whose snapshots are taken between
        # frames (see :meth:`before_frame`) and so have no closure of their own.
        self._result_fn = result_fn
        want_ql = self.ql_interval > 0 and self.counter % self.ql_interval == 0
        want_progress = (
            self.progress_interval > 0
            and len(self.progress_frames) < _PROGRESS_MAX_FRAMES
            and self.counter % self.progress_interval == 0
        )
        if not (want_ql or want_progress):
            return
        try:
            rgb = result_fn()
            if want_ql:
                out_dir = self.project_dir / "output"
                out_dir.mkdir(parents=True, exist_ok=True)
                _render_preview(rgb, 1024).save(
                    out_dir / f"{self.out_basename}_quicklook.png", format="PNG")
                log.debug("Quick-look saved (%d frames in)", self.counter)
            if want_progress:
                # Keep a small downscaled copy in memory; assembled after the
                # stack so we never touch a stale on-disk reel mid-run.
                self._snapshot(rgb, None)
        except Exception as exc:  # noqa: BLE001 — never fail the stack over a peek
            log.warning("Quick-look/progress save failed: %s", exc)

    def finish(self) -> Path | None:
        """Assemble the collected reel beside the master. Returns its path.

        Written *after* :func:`write_stack_outputs` has archived any previous
        run's reel aside, so this becomes the current ``{base}_progress`` sibling
        (mirroring how ``master.fits`` is written post-archive). No-op unless
        enough snapshots were gathered.
        """
        if len(self.progress_frames) < _PROGRESS_MIN_FRAMES:
            return None
        try:
            out_dir = self.project_dir / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            return assemble_progress_reel(self.progress_frames, out_dir, self.out_basename)
        except Exception as exc:  # noqa: BLE001 — a reel is a nicety, never critical
            log.warning("Progress reel assembly failed: %s", exc)
            return None


def assemble_progress_reel(frames: list, out_dir: Path, out_basename: str) -> Path | None:
    """Write ``frames`` (PIL RGB images) as one looping animation beside master.

    Prefers animated WEBP (small, full colour) and falls back to APNG when the
    Pillow build lacks WEBP — both animate in a plain ``<img>`` and download as
    a shareable clip. The last frame holds a little longer so the finished look
    lands. Returns the written path, or ``None`` if there's nothing to write.
    """
    from PIL import Image, features

    if not frames:
        return None
    # Normalise to a common size (frames can differ by a rounding pixel as the
    # canvas grows) so the animation encoder is happy.
    base = frames[0]
    norm = [f if f.size == base.size else f.resize(base.size, Image.BOX) for f in frames]
    # Per-frame durations (ms): steady build, longer hold on the finished frame.
    durations = [400] * (len(norm) - 1) + [1400]
    out_dir = Path(out_dir)
    if features.check("webp"):
        path = out_dir / f"{out_basename}_progress.webp"
        norm[0].save(path, format="WEBP", save_all=True, append_images=norm[1:],
                     duration=durations, loop=0, minimize_size=True)
    else:
        path = out_dir / f"{out_basename}_progress.png"
        norm[0].save(path, format="PNG", save_all=True, append_images=norm[1:],
                     duration=durations, loop=0)
    log.info("Progress reel saved (%d frames) → %s", len(norm), path.name)
    return path


def make_test_reference_choice(frame: FrameRow) -> ReferenceChoice:
    """Helper for tests: wrap a single frame as a ReferenceChoice."""
    return ReferenceChoice(frame=frame, n_candidates=1, span_deg=0.0)


__all__ = [
    "StackOptions",
    "StackResult",
    "StackCancelled",
    "run_stack",
]
