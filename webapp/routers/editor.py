"""Non-destructive editor endpoints: op schema, recipes, live proxy preview,
histogram, auto-process, presets, full-res export, and batch apply.

Live preview/histogram run on the cached downsampled proxy via ``run_in_threadpool``
(like ``render_stack_run``); full-res export and batch go through the job worker.
"""

from __future__ import annotations

import base64
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from seestack.colourcheck import colour_expectation
from seestack.edit.coverage_trim import (
    coverage_is_mosaic,
    largest_covered_rect,
    sampled_rect_to_full_res,
    shrink_rect_to_covered,
)
from seestack.edit.histogram import (
    compute_histogram,
    measure_object_colour,
    measure_sky_cast,
)
from seestack.edit.ops.detail import (
    deconv_understates_on_proxy,
    denoise_understates_on_proxy,
    hot_pixels_skipped_on_proxy,
    sharpen_understates_on_proxy,
)
from seestack.edit.opnotes import COLOR_CAL_OP, merge_color_cal
from seestack.edit.ops.stars import star_reduce_differs_on_proxy
from seestack.edit.pipeline import apply_recipe
from seestack.edit.proxy import (
    cached_source_grain_ratio,
    coverage_path_for,
    frame_coverage_path_for,
    get_proxy,
    load_coverage,
    load_frame_coverage,
)
from seestack.edit.recipe import Recipe, preview_crop_of_recipe, recipe_from_dict
from seestack.edit.registry import EditContext, as_rgb, get_op, snap_to_param
from seestack.stack.output import pack_unit
from seestack.edit import auto_prefs as auto_prefs_mod
from seestack.edit import presets as presets_mod
from seestack.qc.metrics import frame_fwhm_to_master_px
from webapp import deps
from webapp import edit_fit_cache
from webapp import edit_resume_cache
from webapp import run_measure_memo
from webapp import stale_crop
from webapp.field_fulls import canvas_supersampling
from webapp.run_options import derived_from_run_id, parse_run_options
from webapp.schemas import EditOpOut, editor_ops_schema

router = APIRouter(tags=["editor"])

RECIPE_META_PREFIX = "editor_recipe:"
# The recipe an *export* of this run actually rendered, stamped on the **source**
# run by ``pipeline._apply_editor_to_run``. The saved recipe above stays where it
# is (it is the user's document, and re-opening the editor must still find it), so
# without this marker there is nothing on disk to tell "saved and never exported"
# from "saved, and exported — done", and every surface kept asking the user to
# finish an edit they had already finished. Compared by look rather than by bytes
# (``stack._recipe_look``), so editing further and saving flags the run again.
# Absent on every run that has never been exported, which is the whole library on
# an upgrading install — read as "not exported", exactly as before it existed.
EXPORTED_RECIPE_META_PREFIX = "editor_exported:"
# Plain-language "what Auto did (and why)" note, stamped per run whenever an
# *unattended* job auto-edits it (Process-target / reprocess-everything / watcher
# auto-stack). Surfaced on the History Info panel so a beginner sees what the
# silent auto-edit did to a result they didn't drive. Absent on manual/un-edited
# runs, so it only ever annotates runs the auto-edit actually touched.
AUTO_EDIT_NOTE_PREFIX = "editor_auto_note:"
# The finished picture's residual sky-background colour cast, measured on the
# auto-edited display render an *unattended* job produced (Process-target /
# reprocess-everything / watcher auto-stack) and stored as JSON per run. Surfaced
# on the History Info panel so a beginner sees whether the hands-off Auto path
# landed the background neutral — and, aggregated across many walk-away runs, it
# gives the owner a passive real-data signal on whether Auto's colour path
# (color_calibrate → SCNR) actually neutralises real Seestar backgrounds. Absent
# on manual/un-edited runs, so it only ever annotates runs the auto-edit touched.
AUTO_EDIT_SKYCAST_PREFIX = "editor_auto_skycast:"
# Which colour-calibration (white-balance) path the auto-edit's Auto recipe
# actually ran and on how many stars — the star-based gray-star/Gaia solve, the
# v0.107.9 background-neutral fallback (too few stars), or a genuine no-op. Stored
# as JSON per run so the History Info panel can tell the user whether their
# hands-off image was really white-balanced (and by which route). Absent on
# manual/un-edited runs, so it only ever annotates runs the auto-edit touched.
AUTO_EDIT_COLORCAL_PREFIX = "editor_auto_colorcal:"
# What the editor's "Hold back highlights" suggestion would say about the picture
# an *unattended* auto-edit just produced — the strength that would reopen its
# bright core, the share of that core rendering flat white today, and the core's
# size — or ``{"strength": null}`` when the measurement ran and found nothing to
# suggest (a core that is fine, absent, or beyond the knob's reach). Stored as
# JSON per run, and **absent** when the measurement itself couldn't be taken, so
# "measured and clean" is distinguishable from "not measured".
#
# It changes no pixel and is never shown on the picture. It exists because the
# automatic highlight-clip cue is real-data-gated: nobody knows how often a
# genuinely blown core occurs on the owner's own stacks, or at what severity, and
# a threshold guessed from a synthetic scene would silently change everyone's
# picture. Aggregated by ``pipeline.auto_highlight_summary`` into the Settings
# self-check line, this accrues that distribution passively, from real runs.
AUTO_EDIT_HIGHLIGHT_PREFIX = "editor_auto_highlight:"
# The recipe *look* (``stack._recipe_look``, as JSON) that an unattended auto-edit
# actually baked into this run's stored preview PNG. The auto-edit writes the recipe
# and the preview in one step, so at that moment the two agree — and several surfaces
# rely on it, taking the saved recipe to *be* what the stored preview shows (the
# one-sub-vs-stack reveal renders the "before" through it; ``_unexported_edit``
# deliberately never flags such a run). But re-opening that run in the editor,
# changing a parameter and pressing **Save** rewrites the recipe and leaves the baked
# preview alone, and from then on the assumption is false. This stamp is the only
# thing on disk that can tell: compare it to the saved recipe's look and a mismatch
# means "the preview shows something else". Absent on every run auto-edited before it
# existed (and on every manual run), which reads as "can't tell" — exactly the
# behaviour those surfaces had before, so an upgrading install is unaffected.
AUTO_EDIT_BAKED_LOOK_PREFIX = "editor_auto_baked_look:"
USER_PRESETS_META_KEY = "editor_user_presets"
# A single, user-designated "house style" recipe stored library-wide (not per
# target). Once set, the editor offers it as a one-click seed on any run that has
# no saved edit yet — so a repeat imager's default look is one click away on every
# new target, without diving into the Presets menu. Off until the user sets it.
DEFAULT_RECIPE_META_KEY = "editor_default_recipe"
# Adaptive Auto: a per-library "taste" profile of bounded biases the owner builds
# up by giving the one-click Auto result plain-language feedback ("too dark",
# "over-sharpened", …). Applied on top of Auto's data-driven values (still
# data-driven, just shifted toward the owner's taste) and fully reversible. Absent
# / empty ⇒ today's Auto byte-for-byte, so a never-configured library is unchanged.
AUTO_PREFERENCES_META_KEY = "editor_auto_preferences"


# ---- helpers ---------------------------------------------------------------

def _run_info(request: Request, safe: str, run_id: int) -> tuple[Path, Any]:
    """(project_dir, run) for a stack run, or 404. Closes the DB handles."""
    lib, proj = deps.open_target_project(request, safe)
    try:
        run = next((r for r in proj.iter_stack_runs() if r.id == run_id), None)
        pdir = Path(proj.project_dir)
    finally:
        proj.close()
        lib.close()
    if run is None:
        raise HTTPException(status_code=404, detail="No such stack run")
    if not run.fits_path or not Path(run.fits_path).exists():
        raise HTTPException(status_code=404, detail="Run has no FITS to edit")
    return pdir, run


def _target_nebula_class(request: Request, safe: str) -> str:
    """The bundled catalog's nebula family for this target, or ``""``.

    ``""`` covers everything the "does my colour look right?" note stays silent
    about: an unidentified target, a galaxy or cluster, and a nebula whose
    family isn't confidently one thing. Best-effort — an identification failure
    is *absence of a note*, never an error on the preview path, so it swallows.
    """
    from seestack.objectinfo import identify_object

    try:
        lib = deps.open_library(request)
        try:
            entry = lib.find_target(safe)
            if entry is None:
                return ""
            info = identify_object(entry.name, entry.ra_deg, entry.dec_deg)
        finally:
            lib.close()
    except Exception:  # noqa: BLE001
        return ""
    return info.nebula_class if info is not None else ""


def target_catalog_family(entry: Any) -> str | None:
    """The archetype (``galaxy``/``nebula``/``cluster``) the bundled catalogue
    says this library target *is*, or ``None`` — unidentified, or a type with no
    archetype (``presets.catalog_family``).

    It is the one thing every caller of the archetype has to agree on besides
    the pixels: the chip, the bucket a feedback tap is filed in and the bucket
    Auto reads all pass it to ``presets.reconcile_with_catalog``, so a pixel
    verdict the catalogue contradicts is "unsure" on all three sides at once.
    Best-effort: an identification failure is *no opinion*, never an error."""
    from seestack.objectinfo import identify_object

    if entry is None:
        return None
    try:
        info = identify_object(entry.name, entry.ra_deg, entry.dec_deg)
    except Exception:  # noqa: BLE001
        return None
    return presets_mod.catalog_family(info.type) if info is not None else None


def _target_catalog_family(request: Request, safe: str) -> str | None:
    """:func:`target_catalog_family` for ``safe``, opening the library itself."""
    try:
        lib = deps.open_library(request)
        try:
            return target_catalog_family(lib.find_target(safe))
        finally:
            lib.close()
    except Exception:  # noqa: BLE001 — no opinion, never an error
        return None


def _veto_archetype(cls: str | None, family: str | None) -> str | None:
    """``presets.reconcile_with_catalog`` on a bare archetype."""
    return presets_mod.reconcile_with_catalog({"cls": cls}, family).get("cls")


def _run_display_space(run: Any) -> bool:
    """True when this run's stacked image is already tone-mapped display space (an
    editor export), so the editor proxy must not default-stretch it again — the
    re-edit double-stretch. Read from the run's own ``options_json`` (written by
    the editor export), so it needs no FITS read on the hot preview path. Old
    runs (no flag) return False → today's linear-stack behaviour."""
    import json as _json

    if not getattr(run, "options_json", None):
        return False
    try:
        return bool(_json.loads(run.options_json).get("display_space", False))
    except (ValueError, TypeError):
        return False


def _decode_recipe_query(request: Request, safe: str, run_id: int, recipe_q: str | None) -> Recipe:
    """Decode a base64url JSON recipe from the query, or fall back to the saved one."""
    if recipe_q:
        try:
            data = json.loads(base64.urlsafe_b64decode(recipe_q.encode()).decode())
            return recipe_from_dict(data)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Bad recipe encoding")
    return _load_saved_recipe(request, safe, run_id)


def _load_saved_recipe(request: Request, safe: str, run_id: int) -> Recipe:
    lib, proj = deps.open_target_project(request, safe)
    try:
        raw = proj.get_meta(f"{RECIPE_META_PREFIX}{run_id}")
    finally:
        proj.close()
        lib.close()
    from seestack.edit.recipe import recipe_from_json
    return recipe_from_json(raw)


def _proxy_coverage(fits_path: str, scale: float) -> np.ndarray | None:
    """The run's per-pixel coverage map, strided to the live-preview proxy so the
    "Coverage leveling" op works in preview and matches the full-res export. The
    proxy is built by striding with ``step = round(proxy_scale)`` (see
    ``build_proxy``), so we decimate the coverage the same way. None when the run
    has no coverage sibling (a single-field image)."""
    return load_coverage(fits_path, step=max(1, int(round(scale))))


def _proxy_frame_coverage(fits_path: str, scale: float) -> np.ndarray | None:
    """The run's honest per-pixel *frame count*, strided to the same proxy grid.

    What the sky-leveling op should bin a mosaic's panels by — a sum of weights
    splits one panel across several bins once quality weighting is on. ``None``
    for a run recorded before the sibling file existed, which falls back to the
    weighted map exactly as it always has."""
    return load_frame_coverage(fits_path, step=max(1, int(round(scale))))


def _load_run_coverage_strided(run):
    """The run's per-pixel coverage map, strided down if huge so the O(h·w) sweeps
    and distribution checks stay cheap. ``None`` when there's no coverage sibling
    (a single-field image whose stack wrote no coverage FITS)."""
    cov_path = coverage_path_for(run.fits_path)
    if not cov_path.exists():
        return None
    return load_coverage(run.fits_path, step=_trim_step_for(cov_path))


def _trim_step_for(cov_path) -> int:
    """How far to stride a coverage sibling so the O(h·w) sweeps stay cheap."""
    try:
        from astropy.io import fits as _fits

        hdr = _fits.getheader(cov_path)
        dim = max(int(hdr.get("NAXIS1", 0)), int(hdr.get("NAXIS2", 0)))
        if dim > _TRIM_MAX_DIM:
            return -(-dim // _TRIM_MAX_DIM)  # ceil division
    except (OSError, ValueError):
        return 1
    return 1


def _load_run_frame_counts_strided(run):
    """The run's honest per-pixel **frame count**, strided like the map above, or
    ``None`` for a run recorded before the ``_framecov.fits`` sibling existed.

    What the border trim should measure a panel's depth in. A coverage value is a
    sum of per-frame *weights* once ``quality_weighted`` is on — the walk-away
    default, so it is what the owner's own maps hold — and that spreads one real
    panel across a band of values, which is the input D1 kept being wrong on. The
    frame count is flat inside a panel by construction: "bin by panel geometry,
    not by how good a panel's subs happened to be", the same lesson the mosaic
    sky-leveling pass and :func:`seestack.render.thumbnail.stack_detail_mask`
    already learned. Measured over 147 fully tiled rasters, the trim over-cropped
    2 of them on the weighted map and **none** on the frame-count map.

    ``None`` falls back to the weighted map, i.e. exactly today's behaviour for
    every run that has no sibling."""
    cov_path = frame_coverage_path_for(run.fits_path)
    if not cov_path.exists():
        return None
    return load_frame_coverage(run.fits_path, step=_trim_step_for(cov_path))


def _run_is_mosaic(run, coverage=None, *, load: bool = False) -> bool:
    """Whether a run is a mosaic (union canvas). Uses the stacker's *authoritative*
    persisted ``is_mosaic`` flag when present; for legacy runs recorded before that
    flag existed, falls back to the coverage map's distribution (``coverage_is_mosaic``).
    Never the old ``coverage_max > coverage_min`` test — the reprojection border is
    uncovered, so that minimum is ~always 0 and it mislabels single-field stacks.

    ``coverage`` may be a coverage array already loaded by the caller (no extra
    I/O); when it's ``None`` and ``load`` is set, the coverage map is loaded here."""
    if run.is_mosaic is not None:
        return bool(run.is_mosaic)
    if coverage is None and load:
        coverage = _load_run_coverage_strided(run)
    if coverage is not None:
        return bool(coverage_is_mosaic(coverage))
    return False


def _trim_rect_for_run(run, min_frac: float = 0.5
                       ) -> tuple[float, float, float, float] | None:
    """Fractional ``(x0, y0, x1, y1)`` bounds of the largest well-covered rectangle
    of a run's coverage map (the ragged mosaic border trimmed away), or ``None``
    when there's no coverage sibling or nothing worth trimming (a full-frame
    result). Shared by the "Trim border" suggestion and Auto-process.

    Measured on the **frame count** where the run wrote one
    (:func:`_load_run_frame_counts_strided`), falling back to the weighted
    coverage map for runs recorded before that sibling existed.

    On a strided map the answer is then checked against the **full-res** map it
    crops (:func:`_full_res_trim_rect`): a point-sampled rectangle can end up to
    one stride past the last covered sample, which kept a band of no-coverage
    pixels along a trimmed mosaic's right/bottom edge."""
    cov_path = frame_coverage_path_for(run.fits_path)
    cov = _load_run_frame_counts_strided(run)
    if cov is None:
        cov_path = coverage_path_for(run.fits_path)
        cov = _load_run_coverage_strided(run)
    if cov is None:
        return None
    rect = largest_covered_rect(cov, min_frac=min_frac)
    if rect is None:
        return None
    step = _trim_step_for(cov_path)
    if step > 1:
        return _full_res_trim_rect(cov_path, rect, cov.shape, step)
    return (round(rect[0], 4), round(rect[1], 4), round(rect[2], 4), round(rect[3], 4))


def _full_res_trim_rect(cov_path, rect, sampled_shape, step: int
                        ) -> tuple[float, float, float, float]:
    """A strided map's trim rectangle, made true of the full-res map it crops.

    Bounded by what was sampled (:func:`sampled_rect_to_full_res`), then walked in
    until no edge line holds an uncovered pixel (:func:`shrink_rect_to_covered`),
    reading only strips along the four edges through a memmap — a few rows and
    columns, never the canvas, so the library-wide crop-health scan stays cheap.
    The fractions are rounded **inward** to four places, so ``crop_bounds``'
    own rounding on the full-res width can never land a pixel outside again.
    A map that can't be re-read keeps the sampled bound alone."""
    from astropy.io import fits as _fits

    full = None
    try:
        with _fits.open(cov_path, memmap=True) as hdul:
            hdu = next((h for h in hdul if getattr(h, "data", None) is not None), None)
            data = None if hdu is None else hdu.data
            if data is not None and data.ndim == 2:
                bounds = sampled_rect_to_full_res(rect, sampled_shape, data.shape, step)
                full = data.shape
                bounds = shrink_rect_to_covered(data, bounds, band=step + 1) or bounds
    except (OSError, ValueError):
        full = None
    if full is None:
        h, w = sampled_shape[0] * step, sampled_shape[1] * step
        full = (h, w)
        bounds = sampled_rect_to_full_res(rect, sampled_shape, full, step)
    h, w = full
    x0, y0, x1, y1 = bounds
    return (math.ceil(x0 / w * 1e4 - 1e-6) / 1e4, math.ceil(y0 / h * 1e4 - 1e-6) / 1e4,
            math.floor(x1 / w * 1e4 + 1e-6) / 1e4, math.floor(y1 / h * 1e4 + 1e-6) / 1e4)


def _auto_measure_coverage(run, scale: float, is_mosaic: bool | None = None):
    """The coverage map Auto should *measure* a run's proxy against: the proxy-grid
    frame count where the run wrote one, else the weighted map, else ``None``.

    Same precedence, and the same reason, as the sky-leveling op and the border
    trim: a coverage value is a sum of per-frame *weights* once quality weighting
    is on, which splits one real panel across a band of values, while the frame
    count is flat inside a panel by construction.

    ``None`` unless the run is a **mosaic**, because a mosaic run is exactly where
    Auto prepends the pass that removes those panel steps — measuring out a step
    the recipe is going to leave in would be the same mistake in the other
    direction. A single-field run reads no sibling at all and is measured exactly
    as it is today. Pass ``is_mosaic`` when the caller has already resolved it;
    otherwise it is resolved here."""
    if is_mosaic is None:
        is_mosaic = _run_is_mosaic(run, load=True)
    if not is_mosaic:
        return None
    cov = _proxy_frame_coverage(run.fits_path, scale)
    if cov is None:
        cov = _proxy_coverage(run.fits_path, scale)
    return cov


def _auto_measure_grain_ratio(project_dir: Path, run, scale: float) -> float | None:
    """The stride correction Auto's noise measurement needs for this run — the
    factor that puts a σ read off the *decimated* proxy back on the master's own
    grid (``seestack.edit.proxy.source_grain_ratio``).

    The noise bars Auto reads σ against are full-resolution numbers, but the
    proxy is strided whenever the canvas is bigger than ``PROXY_MAX_PX`` — which
    is every mosaic this owner shoots — and the stacker's reprojection leaves the
    grain correlated over about a pixel, so a strided read is systematically
    *high* and Auto over-denoises exactly the thin mosaic panels that can least
    afford it. ``1.0`` (no correction, today's number) for an undecimated proxy,
    and ``None`` when the master can't be measured — the one place that falls
    back to the uncorrected reading, deliberately, since a wrong correction is
    worse than none.

    A handful of ``hdu.section`` window reads, never the canvas — ~0.4 s on a
    canvas the owner's size, and *memoized in the proxy's sidecar* beside
    ``proxy_scale``, because it is as fixed for the run's lifetime as that is and
    both Auto endpoints ask on every click."""
    try:
        return cached_source_grain_ratio(project_dir, run.id, run.fits_path,
                                         int(round(scale)))
    except (OSError, ValueError, TypeError):
        return None


def auto_look_for(settings) -> str:  # noqa: ANN001
    """The Auto look the owner's settings ask for: ``presets.LOOK_FINISHED`` when
    ``auto_finished_look`` is on, else ``presets.LOOK_CLASSIC`` (today's Auto).
    A settings object without the field (an older one) reads as classic."""
    return (presets_mod.LOOK_FINISHED if bool(getattr(settings, "auto_finished_look", False))
            else presets_mod.LOOK_CLASSIC)


def auto_look_kwargs(settings) -> dict:  # noqa: ANN001
    """``{"look": "finished"}`` when the finished look is on, else ``{}`` — so a
    classic Auto call is exactly the call it always was (the hands-off chains'
    ``_auto_edit_process_run`` keeps its historical signature for every caller
    and test that does not opt in)."""
    look = auto_look_for(settings)
    return {} if look == presets_mod.LOOK_CLASSIC else {"look": look}


def build_auto_recipe_for_run(project_dir: Path, run, median_fwhm: float | None,
                              prefs: dict | None = None,
                              auto_crop: bool = True, runs=None,
                              catalog_family: str | None = None,
                              look: str = presets_mod.LOOK_CLASSIC) -> Recipe:
    """The one-click Auto recipe for a run, built from its own proxy — the same
    logic the ``…/editor/auto`` endpoint serves, factored out so the one-click
    "Process target" job can chain an auto-edit onto the stack it just produced
    without re-implementing it. A mosaic stack gets a coverage-leveling pass (and,
    when meaningful, a border trim) prepended; a single-field stack is unchanged.

    The run's proxy-grid coverage map goes with the proxy, so Auto reads the sky
    level off a plane with the panel steps that pass removes already taken out
    (see :func:`_auto_measure_coverage` and ``presets._delevelled_luminance``).

    ``prefs`` is the library's Adaptive-Auto taste profile (see
    ``AUTO_PREFERENCES_META_KEY``): when supplied it shifts Auto's data-driven
    values toward the owner's taste, each clamped to a safe range. ``None``/empty ⇒
    unchanged (today's Auto).

    ``auto_crop`` is the owner's "let Auto trim the ragged border" preference
    (``auto_crop_border``, default on = today's behaviour); off keeps the full
    frame.

    ``median_fwhm`` is the target's per-frame QC median (``Project.median_fwhm``,
    half-resolution green pixels); it is put on this run's master grid here
    (:func:`master_fwhm_for_run`) before it sizes the sharpen radius; ``runs``
    (the target's stack runs) lets an editor export find its source's grid.

    ``catalog_family`` is :func:`target_catalog_family` for the run's target: the
    taste bucket Auto reads is vetoed by it exactly as the bucket a tap is filed
    in is (:func:`classify_run_measured`).

    ``look`` is the owner's Auto look (:func:`auto_look_for`); the default is
    today's Auto, byte-for-byte."""
    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    is_mosaic = _run_is_mosaic(run, load=True)
    trim = _trim_rect_for_run(run) if is_mosaic else None
    return presets_mod.auto_recipe(
        rgb, median_fwhm=master_fwhm_for_run(median_fwhm, run, runs), is_mosaic=is_mosaic, trim_crop=trim,
        prefs=prefs, auto_crop=auto_crop,
        coverage=_auto_measure_coverage(run, scale, is_mosaic),
        proxy_scale=scale,
        grain_ratio=_auto_measure_grain_ratio(project_dir, run, scale),
        catalog_family=catalog_family, look=look)


def build_auto_analysis_for_run(project_dir: Path, run, median_fwhm: float | None,
                                auto_crop: bool = True, runs=None) -> dict:
    """The measured cues that *drove* the Auto recipe for a run — the causal
    inputs behind the ops (sky level, background noise, star size, mosaic trim).
    Mirrors ``build_auto_recipe_for_run`` exactly (same proxy, same mosaic verdict,
    same trim rect) so the reported numbers match the recipe it would build, but
    returns only the analysis so the ``…/editor/auto`` Recipe response shape stays
    unchanged (a separate, additive sibling endpoint serves this).

    The reported star size is on the run's master grid, like the radius it
    explains — see :func:`master_fwhm_for_run`."""
    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    is_mosaic = _run_is_mosaic(run, load=True)
    trim = _trim_rect_for_run(run) if is_mosaic else None
    return presets_mod.analyze_auto_inputs(
        rgb, median_fwhm=master_fwhm_for_run(median_fwhm, run, runs), is_mosaic=is_mosaic, trim_crop=trim,
        auto_crop=auto_crop,
        coverage=_auto_measure_coverage(run, scale, is_mosaic),
        grain_ratio=_auto_measure_grain_ratio(project_dir, run, scale))


def _measured_region_for_run(project_dir: Path, run):
    """``(m_rgb, m_cov, proxy_scale)`` — the pixels Auto measures for a run.

    The shared prologue of :func:`build_auto_recipe_for_run` and its mirrors: the
    run's own proxy, the coverage map Auto measures against (``None`` off a
    mosaic, see :func:`_auto_measure_coverage`), both narrowed to the rectangle
    the recipe's border trim keeps (``presets.measured_region``).

    It takes **no** border-trim preference, matching ``presets.auto_recipe``: the
    well-covered rectangle is the region every Auto measurement is read off,
    whichever way that preference points, and that module's
    ``measured_region`` carries the measurement behind it.

    A *function*, so a caller that needs two answers about the same picture —
    the archetype and the measured knobs, which the editor's run-scoped
    preferences GET does — reads the proxy once instead of twice."""
    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    is_mosaic = _run_is_mosaic(run, load=True)
    trim = _trim_rect_for_run(run) if is_mosaic else None
    m_rgb, m_cov = presets_mod.measured_region(
        rgb, _auto_measure_coverage(run, scale, is_mosaic), trim)
    return m_rgb, m_cov, scale


def classify_run_measured(project_dir: Path, run,
                          catalog_family: str | None = None) -> dict:
    """``presets.classify_target`` on the **well-covered** picture — the one place
    in the webapp that asks a run's coarse archetype.

    Reads the same proxy, the same :func:`_run_is_mosaic` verdict and the same
    :func:`_trim_rect_for_run` rectangle ``build_auto_recipe_for_run`` does, for
    the reason :func:`build_auto_analysis_for_run` already gives: ``auto_recipe``
    keys the Adaptive-Auto taste profile on this very verdict, so a second region
    here would be a second opinion about one picture. The ragged fringe is one to
    three subs deep where the panels are a dozen, and that grain lifts
    ``classify_target``'s ``6·sky_sigma`` signal threshold until faint diffuse
    structure vanishes under it — the verdict then walks toward "star cluster",
    which is a statement about the canvas rather than about what was photographed.

    It is a *function*, not two call sites, because both of its callers are the
    same question with different consequences — the editor's "try this preset?"
    chip (:func:`build_preset_suggestion_for_run`) and the bucket a feedback tap
    is filed in (:func:`_classify_run`) — and the second one went on reading the
    whole canvas after v0.492.49 narrowed the first.

    **It takes no border-trim preference, which was a change from v0.492.54, and
    the measurement is why.** The preference gated this narrowing until v0.494.5,
    by the rule the Auto siblings then followed: with the trim off no crop runs,
    so the fringe *is* in the picture and the whole canvas was taken as the honest
    thing to classify. That conflates two questions this one region was answering
    at once — *which pixels are in the picture* (all of them, with the trim off)
    and *which pixels should set a global noise threshold* (the well-covered ones,
    always). The second is what ``classify_target`` does with them, and its
    threshold is global: fringe grain hides faint structure **in the interior
    too**, so the whole-canvas verdict is not a better description of the
    fringe-inclusive picture, it is a worse one. Measured over the engine's own
    360 ragged four-panel canvases (``_ragged``, 9 fringe bands × 8 seeds × 5 σ):
    the two regions disagree on **5**, every one of them a confident whole-canvas
    ``cluster`` (0.82–0.84) against a kept-rectangle *nothing*, and none below a
    **15.4 %** trim — so nothing moves on a healthy ragged edge, and what moves
    is always an invented verdict rather than a lost one.

    The consequence that makes it worth fixing rather than noting is the taste
    profile, because the bucket is library-wide and the preference is per-picture.
    ``auto_prefs.effective_biases`` reads a per-type override **only** for that
    type, so a tap taken while the trim was off used to be filed under the
    ``cluster`` the fringe invented — and then silently stopped applying the
    moment the fringe shrank or the preference flipped, which is the whole 0.06 of
    stretch target one tap is worth (v0.492.54 measured it). The archetype is a
    claim about the *object*, so it must not depend on a display preference at all.

    **And since v0.495.3 nothing else follows it either**, which is the rest of
    that lead, measured: the four cues that set *pixels* — ``auto_recipe``'s sky
    level and σ, the denoise strength, the denoise↔sharpen crossfade and the
    saturation term — are read off this same rectangle. The kept rectangle's sky
    level is flat in the fringe width while the whole canvas's climbs with it, so
    the trim-off stretch target drifted 2.3–10.6 % low purely with how ragged the
    border was, and the fringe it was chasing renders nowhere near either target
    anyway. The table is in ``presets.measured_region``.

    **And a pixel verdict the catalogue contradicts is "unsure"** —
    ``catalog_family`` is :func:`target_catalog_family`, and
    ``presets.reconcile_with_catalog`` carries the measurement (a small galaxy on
    the S30's 2.1° field reads as a star cluster 12 times in 16). The memo keeps
    the raw pixel verdict, because that is what is fixed for the run's files;
    the veto is applied on the way out, by every caller alike.
    """
    key = run_measure_memo.key_for("classify", project_dir, run)
    out = run_measure_memo.lookup(key)
    if out is run_measure_memo.MISS:
        m_rgb, m_cov, scale = _measured_region_for_run(project_dir, run)
        out = presets_mod.classify_target(m_rgb, m_cov, proxy_scale=scale)
        # Remembered per run's files (``webapp.run_measure_memo``): every Auto
        # feedback tap asks this again about a picture that has not changed.
        run_measure_memo.store(key, out)
    return presets_mod.reconcile_with_catalog(out, catalog_family)


def build_preset_suggestion_for_run(project_dir: Path, run,
                                    catalog_family: str | None = None) -> dict:
    """Coarsely classify a run's own proxy and, when one archetype is clear, suggest
    the matching built-in preset (galaxy / nebula / star cluster) — a hint the editor
    shows as a one-click "try this preset?" chip. Read-only: it never changes the Auto
    recipe or persists anything, so a mis-suggestion costs a click, not an image.
    Declines (``preset_id=None``) on an ambiguous or blank field.

    Classifies through :func:`classify_run_measured`, which reads the same proxy,
    the same mosaic verdict and the same trim rect ``build_auto_recipe_for_run``
    does. The reason is in that function's docstring; the measurement is in
    ``presets.measured_region`` (the verdict flips on 21 of 210 ragged canvases,
    from the 9.8 % trim upward).

    It takes **no** border-trim preference, and that is deliberate — see
    :func:`classify_run_measured`: the archetype is a claim about the object, so it
    is read off the well-covered picture whatever the owner has told the trim to
    do."""
    out = classify_run_measured(project_dir, run, catalog_family)
    # Only the user-facing fields; the raw cues stay server-side (debug/tests only).
    return {"preset_id": out["preset_id"], "label": out["label"],
            "reason": out["reason"], "confidence": out["confidence"]}


def render_run_display_array(
    project_dir: Path, run, recipe: Recipe, *, return_ctx: bool = False):
    """Render a recipe on the run's live-preview proxy and return the display-space
    RGB array (values in 0..1, NaN = uncovered). Shared by the PNG preview endpoint
    and the "Process target" auto-edit's thumbnail render.

    With ``return_ctx=True`` returns ``(array, ctx)`` so a caller can read the
    ``EditContext.op_notes`` an op recorded during the render (e.g. which
    colour-calibration path ran); the default returns just the array so existing
    callers are unchanged."""
    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    out, ctx = _render_preview_array(project_dir, run, recipe, rgb, scale)
    if return_ctx:
        return out, ctx
    return out


def _render_preview_array(project_dir: Path, run, recipe: Recipe, rgb, scale: float,
                          errors: list[str] | None = None):
    """``(display RGB, ctx)`` for the whole-proxy live preview.

    The one place both live-preview endpoints — the PNG and the histogram beside
    it — go through, so what either of them reuses from the render before is one
    decision rather than two. Two caches sit here, and they carry different
    things:

    * :mod:`webapp.edit_fit_cache` hands every op the *number* an earlier render
      measured, for the longest prefix the two recipes agree on; and
    * :mod:`webapp.edit_resume_cache` hands this render the *picture* at the last
      additive ``background.*`` op, so the sky fit above it is skipped entirely
      rather than re-measured. That is the half a number cannot express — a mesh
      is not a scalar — and it is measured at 1.85× a render on a mosaic the size
      of the owner's own.

    Splitting the pipeline at that boundary is safe because no stretch has run
    there (``edit_resume_cache.boundary`` declines otherwise), so the prefix call
    and the tail call compose into exactly what one call over the whole recipe
    does — asserted bit-for-bit rather than argued.
    """
    ctx = _preview_context(project_dir, run, recipe, rgb, scale)
    key = edit_resume_cache.render_key(
        project_dir, run.id, run.fits_path, proxy_scale=scale,
        proxy_shape=rgb.shape, already_display=ctx.already_display)
    fingerprints = edit_fit_cache.op_fingerprints(recipe)
    ops = edit_resume_cache.enabled_ops(recipe)
    errs: list[str] = []

    point = edit_resume_cache.resume_for(key, fingerprints)
    if point is not None:
        ctx.op_notes.update(edit_resume_cache.notes_onto(point, ops))
        out = apply_recipe(point.array, Recipe(ops=ops[point.n_ops:]), ctx,
                           for_preview=True, errors=errs)
    else:
        n = edit_resume_cache.boundary(ops)
        if n <= 0:
            out = apply_recipe(rgb, recipe, ctx, for_preview=True, errors=errs)
        else:
            # `auto_stretch=False` on the prefix: the fallback stretch belongs to
            # the end of the *recipe*, and the prefix is not the end of it.
            mid = apply_recipe(rgb, Recipe(ops=ops[:n]), ctx, for_preview=True,
                               auto_stretch=False, errors=errs)
            notes = edit_resume_cache.notes_from(ctx.op_notes, ops[:n])
            out = apply_recipe(mid, Recipe(ops=ops[n:]), ctx, for_preview=True,
                               errors=errs)
            # Only a clean render is worth keeping: an op that failed was skipped
            # rather than applied, so its array is not the picture this recipe
            # makes — and the next render must re-run it so the editor says so
            # again.
            if not errs:
                edit_resume_cache.remember(key, fingerprints, array=mid,
                                           n_ops=n, notes=notes)
    if errors is not None:
        errors.extend(errs)
    _remember_preview_fits(project_dir, run, recipe, rgb, scale, ctx)
    return out, ctx


def _preview_context(project_dir: Path, run, recipe: Recipe,
                     rgb, scale: float) -> EditContext:
    """The whole-proxy live-preview ``EditContext``, with any measurements the
    previous render of this same picture already made carried forward.

    The carry is :mod:`webapp.edit_fit_cache`, which only ever offers the fits of
    ops the two renders agree on from the top — so an op either receives the
    number it would have measured anyway, or measures it. Output is unchanged
    either way; what changes is that dragging a slider stops re-solving the star
    field above it. See that module for the measurement and the safety rule."""
    already = _run_display_space(run)
    key = edit_fit_cache.render_key(
        project_dir, run.id, proxy_scale=scale, proxy_shape=rgb.shape,
        already_display=already)
    return EditContext(
        proxy_scale=scale, is_proxy=True, wcs=None,
        coverage=_proxy_coverage(run.fits_path, scale),
        frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
        already_display=already,
        frozen_fits=edit_fit_cache.frozen_fits_for(
            key, edit_fit_cache.op_fingerprints(recipe)),
    )


def _remember_preview_fits(project_dir: Path, run, recipe: Recipe,
                           rgb, scale: float, ctx: EditContext) -> None:
    """Store what this render measured, for the next render of the same picture."""
    edit_fit_cache.remember(
        edit_fit_cache.render_key(
            project_dir, run.id, proxy_scale=scale, proxy_shape=rgb.shape,
            already_display=ctx.already_display),
        edit_fit_cache.op_fingerprints(recipe), ctx.fitted)


def render_sub_display_array(fits_path: str | Path, recipe: Recipe, *,
                             bayer_pattern: str | None = None,
                             max_width: int = 1024):
    """Render a recipe over **one raw sub** and return the display-space RGB array
    (0..1), the same shape :func:`render_run_display_array` returns for a stack.

    This is the "before" half of the one-frame-vs-your-stack reveal on a run whose
    picture is an in-place Auto edit: putting the single sub through the run's own
    recipe is the only honest match for a recipe-toned stack, because both halves
    then carry *identical* processing and differ only in how many frames went in.
    (Matching a raw STF sub against a recipe-toned stack would sell a tone
    difference as what stacking bought you — the one thing the reveal must never
    do.)

    The sub has no coverage map and is not a stacked canvas, so ``coverage`` /
    ``frame_coverage`` are ``None`` — which the coverage-leveling op treats as "no
    coverage to level" and skips, exactly as it does on a single-field export.
    Pure inputs/outputs, so it can run in a worker thread.
    """
    from seestack.render.thumbnail import load_sub_linear_rgb

    rgb, scale = load_sub_linear_rgb(
        fits_path, bayer_pattern=bayer_pattern, max_width=max_width)
    ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None)
    return apply_recipe(rgb, recipe, ctx, for_preview=True)


def _render_png(project_dir: Path, run, recipe: Recipe) -> bytes:
    import io

    from PIL import Image

    out = render_run_display_array(project_dir, run, recipe)
    u8 = pack_unit(np.clip(np.nan_to_num(out), 0.0, 1.0))
    buf = io.BytesIO()
    Image.fromarray(u8, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def _render_coverage_png(project_dir: Path, run, recipe: Recipe | None = None) -> bytes | None:
    """Render the run's per-pixel frame-coverage map (strided to the preview
    proxy so it lines up with the shown image) as a viridis-coloured PNG — dark
    blue where the fewest frames overlap (the ragged mosaic edges / gaps),
    yellow where the most do. A colour heatmap reads the coverage gradient at a
    glance and is visually distinct from the grayscale star mask. ``None`` when
    the run has no coverage sibling (a single-field image).

    When a ``recipe`` is supplied, its *enabled geometry ops* (crop/rotate/resize)
    are applied to the coverage map first, so the overlay tracks the reshaped
    preview instead of showing the raw full frame (which no longer lines up once a
    crop/rotate is in the recipe). Only geometry ops move the map; tone ops are
    ignored. NaN = uncovered is preserved through the transform."""
    import io

    from PIL import Image

    from seestack.edit.ops.geometry import apply_geometry_to_map
    from seestack.render.colormap import apply_viridis

    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    cov = _proxy_coverage(run.fits_path, scale)
    if cov is None:
        return None
    if recipe is not None:
        ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None)
        cov = apply_geometry_to_map(cov, recipe, ctx)
    finite = np.isfinite(cov)
    peak = float(cov[finite].max()) if finite.any() else 0.0
    norm = np.zeros(cov.shape, dtype=np.float32)
    if peak > 0:
        norm = np.clip(np.nan_to_num(cov, nan=0.0) / peak, 0.0, 1.0)
    rgb_map = apply_viridis(norm)
    buf = io.BytesIO()
    Image.fromarray(rgb_map, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def _render_star_mask_png(project_dir: Path, run, size_px: float, grow: float,
                          recipe: Recipe | None = None, uid: str | None = None) -> bytes:
    """Render the soft star mask (the same map that gates star ops) as a grayscale
    PNG, so the user can *see* what the editor treats as stars vs background.

    The star ops (``stars.reduce`` / ``stars.boost_nebula``) run in display space
    (post-stretch) and gate on the *stretched* image at their position in the
    pipeline — where faint stars pop out of the noise. Computing the overlay on the
    raw **linear** proxy instead drastically under-represents what the ops touch
    (faint stars sit in the noise floor there). So when a recipe is supplied, apply
    it up to (but not including) the selected star op and mask the resulting
    display-space image; fall back to the linear proxy only when no recipe is given
    (e.g. an old client)."""
    import io

    from PIL import Image

    from seestack.edit.starmask import star_mask

    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                      coverage=_proxy_coverage(run.fits_path, scale),
                      frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                      already_display=_run_display_space(run))
    if recipe is not None:
        sub = _recipe_before_uid(recipe, uid,
                                 drop_ids=("stars.reduce", "stars.boost_nebula"))
        # Mask the display-space image the op gates on, but in the *un-reshaped*
        # frame (geometry ops stripped) — then reshape the mask with the recipe's
        # geometry below, so the overlay lands in the same crop/rotate/resize frame
        # as the edited preview and the coverage map (matching the sized image box).
        # Otherwise a mask computed before a trailing crop is full-frame and, shown
        # in the cropped box, squishes so its stars no longer sit where they do in
        # the edit. No-op when the recipe has no geometry op (the common case).
        sub = Recipe(ops=[o for o in sub.ops if not o.id.startswith("geometry.")],
                     version=sub.version, base_run_id=sub.base_run_id)
        img = apply_recipe(rgb, sub, ctx, for_preview=True)
    else:
        img = rgb
    mask = star_mask(img, size_px=size_px, grow=grow, ctx=ctx)
    if recipe is not None:
        from seestack.edit.ops.geometry import apply_geometry_to_map
        mask = apply_geometry_to_map(mask, recipe, ctx)
    u8 = pack_unit(np.clip(np.nan_to_num(mask), 0.0, 1.0))
    buf = io.BytesIO()
    Image.fromarray(u8, mode="L").save(buf, format="PNG")
    return buf.getvalue()


# ---- op schema + presets ---------------------------------------------------

@router.get("/api/editor/ops/schema", response_model=list[EditOpOut])
def ops_schema() -> list[EditOpOut]:
    return editor_ops_schema()


@router.get("/api/editor/presets")
def list_presets(request: Request) -> dict:
    builtin = [
        {"id": pid, "label": p["label"], "group": p["group"],
         "ops": [o.to_dict() for o in p["ops"]]}
        for pid, p in presets_mod.BUILTIN_PRESETS.items()
    ]
    lib = deps.open_library(request)
    try:
        raw = lib.get_meta(USER_PRESETS_META_KEY)
    finally:
        lib.close()
    try:
        user = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        user = []
    return {"builtin": builtin, "user": user}


class PresetCreate(BaseModel):
    label: str
    ops: list[dict]


@router.post("/api/editor/presets")
def create_preset(body: PresetCreate, request: Request) -> dict:
    import uuid

    # Normalize ops through the validator so only known ops/params persist.
    recipe = recipe_from_dict({"ops": body.ops})
    preset = {"id": "user_" + uuid.uuid4().hex[:8], "label": body.label.strip() or "Preset",
              "group": "My presets", "ops": [o.to_dict() for o in recipe.ops]}
    lib = deps.open_library(request)
    try:
        raw = lib.get_meta(USER_PRESETS_META_KEY)
        existing = json.loads(raw) if raw else []
        if not isinstance(existing, list):
            existing = []
        existing.append(preset)
        lib.set_meta(USER_PRESETS_META_KEY, json.dumps(existing))
    finally:
        lib.close()
    return preset


def _user_preset_recipe(request: Request, preset_id: str):
    """The user's saved preset ``preset_id`` as a validated ``Recipe``, or ``None``
    when there is no such preset (or the store is unreadable)."""
    lib = deps.open_library(request)
    try:
        raw = lib.get_meta(USER_PRESETS_META_KEY)
    finally:
        lib.close()
    try:
        existing = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return None
    if not isinstance(existing, list):
        return None
    preset = next((p for p in existing
                   if isinstance(p, dict) and p.get("id") == preset_id), None)
    if preset is None:
        return None
    try:
        return recipe_from_dict({"ops": preset.get("ops") or []})
    except (ValueError, TypeError):
        return None


def _without_saved_crop(recipe: dict) -> dict:
    """A saved look's ops minus every ``geometry.crop``.

    A crop is stored as fractions of the canvas it was framed on, so replaying it on
    another picture cuts that picture by the wrong rectangle (a look saved off a
    mosaic's Auto trim took 46 % off a single field). Framing belongs to one picture;
    everything else in a saved look carries over. The stored look is left untouched —
    this only shapes what is *applied*."""
    ops = [o for o in recipe.get("ops") or []
           if not (isinstance(o, dict) and o.get("id") == "geometry.crop")]
    return {**recipe, "ops": ops}


@router.delete("/api/editor/presets/{preset_id}")
def delete_preset(preset_id: str, request: Request) -> dict:
    lib = deps.open_library(request)
    try:
        raw = lib.get_meta(USER_PRESETS_META_KEY)
        existing = json.loads(raw) if raw else []
        existing = [p for p in existing if p.get("id") != preset_id]
        lib.set_meta(USER_PRESETS_META_KEY, json.dumps(existing))
    finally:
        lib.close()
    return {"deleted": preset_id}


# ---- personal default recipe ("my house style") ---------------------------

class DefaultRecipeOut(BaseModel):
    """The user's library-wide default editor recipe, offered as a one-click seed
    on any run with no saved edit. ``count`` is 0 (and ``ops`` empty) when the user
    hasn't set one — the editor then simply doesn't offer it. The ops are validated
    on load (stale ops dropped, params clamped), so applying them can never 500."""

    ops: list[dict] = []
    count: int = 0


def _load_default_recipe(lib) -> DefaultRecipeOut:
    """Read + validate the stored default recipe. A stale/garbage store degrades to
    "no default" rather than erroring."""
    raw = lib.get_meta(DEFAULT_RECIPE_META_KEY)
    if not raw:
        return DefaultRecipeOut(ops=[], count=0)
    try:
        rec = recipe_from_dict(json.loads(raw))
    except (ValueError, TypeError):
        return DefaultRecipeOut(ops=[], count=0)
    ops = [op.to_dict() for op in rec.ops]
    return DefaultRecipeOut(ops=ops, count=len(ops))


@router.get("/api/editor/default-recipe", response_model=DefaultRecipeOut)
def get_default_recipe(request: Request) -> DefaultRecipeOut:
    """The user's saved default recipe (validated), or an empty one if unset."""
    lib = deps.open_library(request)
    try:
        return _load_default_recipe(lib)
    finally:
        lib.close()


class DefaultRecipeIn(BaseModel):
    ops: list[dict] = []


@router.put("/api/editor/default-recipe", response_model=DefaultRecipeOut)
def put_default_recipe(body: DefaultRecipeIn, request: Request) -> DefaultRecipeOut:
    """Save the current edit as the library-wide default. Ops are normalised through
    the validator so only known ops/params persist; an empty list clears the
    default (same as DELETE). Additive/opt-in — nothing changes for other runs until
    the user chooses to apply it."""
    recipe = recipe_from_dict({"ops": body.ops})
    ops = [op.to_dict() for op in recipe.ops]
    lib = deps.open_library(request)
    try:
        lib.set_meta(DEFAULT_RECIPE_META_KEY, json.dumps({"ops": ops}))
    finally:
        lib.close()
    return DefaultRecipeOut(ops=ops, count=len(ops))


@router.delete("/api/editor/default-recipe", response_model=DefaultRecipeOut)
def delete_default_recipe(request: Request) -> DefaultRecipeOut:
    """Clear the user's saved default recipe."""
    lib = deps.open_library(request)
    try:
        lib.set_meta(DEFAULT_RECIPE_META_KEY, json.dumps({"ops": []}))
    finally:
        lib.close()
    return DefaultRecipeOut(ops=[], count=0)


# ---- Adaptive Auto — the personal "taste" profile --------------------------

class AutoPreferencesOut(BaseModel):
    """The library's Adaptive-Auto profile as the editor needs it: the active
    per-parameter ``biases`` (empty when neutral), a plain-language ``note`` for
    the "why Auto shifted" line (``None`` when neutral), and a ``neutral`` flag so
    the UI can show/hide the "Reset" affordance. All fields are safe defaults when
    the profile is unset — a never-configured library reads as neutral."""

    biases: dict[str, int] = {}
    # On the **run-scoped** read this sentence is narrowed to the picture: a stored
    # bias whose shift Auto's own clamps swallow on this image is moved into a
    # clause that says so rather than claimed as something Auto *is* doing, because
    # on the owner's deep clean mosaic it is not (``_run_inert_bias_params``). Every
    # phrase is kept — the taste is library-wide, and this note is also where the
    # Reset link lives. The library-wide GET and the feedback POST have no picture
    # to measure, so they keep the plain claim, byte for byte.
    note: str | None = None
    neutral: bool = True
    # Recency decay (``auto_prefs.DECAY_DAYS``) quietly walks an unreinforced taste
    # back toward neutral; this says so when it has actually moved something, so the
    # profile never drifts silently. ``None`` whenever nothing has faded — which is
    # every profile written before decay shipped.
    fade_note: str | None = None
    # Said only in answer to a feedback tap that left Auto's recipe for the run
    # **byte-for-byte unchanged** — the taste was already at its limit, or this
    # picture's own measured value is. ``None`` on every read endpoint, on a tap
    # with no run context, and whenever the tap did move something. See
    # :func:`_feedback_limit_note`.
    limit_note: str | None = None
    # ``{cue: why}`` for the chips that cannot move **this** picture, so the row
    # can mark them *before* they are tapped rather than apologise afterwards —
    # the taste is already at its limit, or the value Auto measured for this
    # image is. Only the run-scoped read has a picture to answer about; the
    # library-wide GET and the feedback POST leave it ``{}`` (an older frontend
    # ignores the field either way, so every response stays compatible).
    inert_cues: dict[str, str] = {}


def _read_auto_preferences(lib) -> dict:
    """The stored Adaptive-Auto profile (sanitised, never raises) — a §9-safe
    loader: an unset/garbled store degrades to a neutral profile."""
    raw = lib.get_meta(AUTO_PREFERENCES_META_KEY)
    if not raw:
        return auto_prefs_mod.empty_profile()
    try:
        stored = json.loads(raw)
    except (ValueError, TypeError):
        return auto_prefs_mod.empty_profile()
    # record_feedback with an unknown cue is a no-op that returns a *sanitised*
    # copy — the cheapest way to coerce an arbitrary stored dict to a valid profile.
    return auto_prefs_mod.record_feedback(stored, "")


def _auto_preferences_out(profile: dict,
                          object_type: str | None = None,
                          limit_note: str | None = None,
                          inert_cues: dict[str, str] | None = None,
                          inert_params: tuple[str, ...] = (),
                          ) -> AutoPreferencesOut:
    """The profile as the editor needs it. With ``object_type`` (the archetype of
    the run being edited) the biases/note/neutral reflect that type's *effective*
    taste (global set + per-type override); with ``None`` they reflect the global
    set — so the library-wide GET stays a global view while the per-run feedback
    response is scoped to the target the owner just judged.

    ``limit_note``, ``inert_cues`` and ``inert_params`` are carried straight
    through — only the feedback POST ever has the first and only the run-scoped GET
    the other two, so every other endpoint keeps its response byte-for-byte.
    ``inert_params`` does not become a field: it only narrows the ``note``, whose
    wording ``describe_profile`` owns (see :func:`_run_inert_bias_params`)."""
    return AutoPreferencesOut(
        biases=auto_prefs_mod.effective_biases(profile, object_type),
        note=auto_prefs_mod.describe_profile(profile, object_type,
                                             inert_params=inert_params),
        neutral=auto_prefs_mod.is_neutral(profile, object_type),
        fade_note=auto_prefs_mod.fade_note(profile, object_type),
        limit_note=limit_note,
        inert_cues=inert_cues or {},
    )


def _classify_run(request: Request, safe: str, run_id: int) -> str | None:
    """Best-effort coarse archetype (galaxy/nebula/cluster) of a run's own proxy,
    so type-scoped feedback lands in the right bucket. Returns ``None`` — i.e. fall
    back to the global taste — on any failure (missing run, unreadable proxy).

    **It has to be the archetype ``auto_recipe`` itself keys on**, which is why it
    goes through :func:`classify_run_measured` rather than classifying the canvas:
    this is the *write* side of the taste profile and ``auto_recipe`` is the read
    side, so a disagreement does not merely mislabel a bucket — it files the tap
    somewhere Auto never looks. Measured on the engine's own ragged four-panel
    canvases: the two archetypes differ on **8 of 30** (the cheapest at a 13.6 %
    trim, inside the band AGENTS.md calls a healthy ragged edge), every one of
    them a whole-canvas ``cluster`` against a kept-rectangle *nothing* — so three
    "too dark" taps moved Auto's stretch target by **0.0000** where filing them
    under the archetype Auto reads moves it by 0.06. The editor says "Thanks —
    Auto will lean that way for you" and re-runs Auto on a byte-identical recipe.

    **It takes no border-trim override, and that is the point of the one function.**
    v0.492.54 threaded the editor's per-run override through here so the write side
    and the read side could not disagree; the agreement is now kept where it
    belongs — in :func:`classify_run_measured`, which no longer asks the
    preference at all, so both sides answer about the object rather than about
    whether the owner wanted a trim. A tap can therefore no longer be stranded in
    a bucket the fringe invented (the measurement is in that function's
    docstring). The override still reaches everything it set out to reach: Auto's
    own cues, which decide pixels.
    """
    try:
        project_dir, run = _run_info(request, safe, run_id)
        return classify_run_measured(
            project_dir, run, _target_catalog_family(request, safe)).get("cls")
    except Exception:  # noqa: BLE001 — classification is advisory; never sink feedback
        return None


def _run_taste_context(request: Request, safe: str, run_id: int,
                       auto_crop: bool | None = None,
                       ) -> tuple[str | None, dict[str, float] | None]:
    """``(archetype, measured knobs)`` for the run being edited — the two things a
    taste profile has to be read against, from **one** pass over the proxy.

    The archetype is :func:`_classify_run`'s answer and is used for exactly the
    same reason (the bucket Auto keys the profile on). The knobs are the numbers
    Auto measured from the picture, and they are what turns "which chips can move
    this picture?" from a two-recipe-rebuild question per tap into a free one —
    see :func:`_run_inert_cue_hints`.

    Best-effort **in two stages, not one**: a failure to measure the knobs costs
    the chip marks and nothing else, because the archetype is the older and more
    load-bearing of the two answers — it decides which bucket the owner's taste is
    read from, and losing it would silently fall the note back to the global taste
    (the v0.492.50 symptom). ``(None, None)`` only when the proxy itself is
    unreadable, which is exactly today's behaviour.

    ``auto_crop`` is the editor's per-run border-trim override. It is still
    **accepted** — an older frontend sends one — and it no longer changes either
    answer: both the archetype and the knobs are read off the rectangle the trim
    keeps, exactly as ``presets.auto_recipe`` reads them, because the fringe
    describes how ragged the canvas is rather than what the sky is doing whether
    or not it survives into the render. The argument is in
    :func:`classify_run_measured` and the measurement in
    ``presets.measured_region``. One region now, so the second narrowing this
    function used to pay on a trim-off request is gone."""
    try:
        project_dir, run = _run_info(request, safe, run_id)
    except Exception:  # noqa: BLE001 — advisory; never 500 the editor's load
        return None, None
    # Both answers are remembered per run's files (``webapp.run_measure_memo``):
    # the chip row re-reads this after every tap, about a picture no tap changes.
    # The classification is filed under :func:`classify_run_measured`'s own key
    # too, so the editor's opening read already answers the first tap's POST.
    key = run_measure_memo.key_for("taste", project_dir, run)
    cls_key = run_measure_memo.key_for("classify", project_dir, run)
    # The memo holds the raw pixel verdict (fixed for the run's files); the
    # catalogue veto is applied on the way out, as :func:`classify_run_measured`
    # applies it, so the bucket read here is the one a tap is filed in.
    family = _target_catalog_family(request, safe)
    hit = run_measure_memo.lookup(key)
    if hit is not run_measure_memo.MISS:
        return _veto_archetype(hit[0], family), hit[1]
    try:
        m_rgb, m_cov, scale = _measured_region_for_run(project_dir, run)
        classified = presets_mod.classify_target(m_rgb, m_cov, proxy_scale=scale)
        cls = classified.get("cls")
    except Exception:  # noqa: BLE001 — advisory; never 500 the editor's load
        return None, None
    run_measure_memo.store(cls_key, classified)
    try:
        knobs = presets_mod.measured_auto_knobs(
            m_rgb, m_cov,
            grain_ratio=_auto_measure_grain_ratio(project_dir, run, scale))
    except Exception:  # noqa: BLE001 — the marks are the optional half
        # Not remembered: a failed half is retried on the next read.
        return _veto_archetype(cls, family), None
    run_measure_memo.store(key, (cls, knobs))
    return _veto_archetype(cls, family), knobs


def _run_inert_cue_hints(knobs: dict[str, float] | None, profile: dict,
                         object_type: str | None) -> dict[str, str]:
    """``{cue: why}`` for the chips that cannot move this run's picture — the
    *before the tap* half of :func:`_feedback_limit_note`, which is the half worth
    having: a chip marked before it is pressed is guidance; the same sentence
    afterwards is an apology.

    The predicate is ``presets.inert_auto_cues`` — exact, because it rebuilds the
    op params Auto emits either side of each of the twelve taps through the same
    helpers ``auto_recipe`` itself is built from, and free, because the only image
    work is the single ``measured_auto_knobs`` pass the caller already made.
    ``None`` knobs (an unreadable proxy, or no run context at all) ⇒ ``{}``, and
    the row renders exactly as it always has."""
    if not knobs:
        return {}
    out: dict[str, str] = {}
    for cue in presets_mod.inert_auto_cues(knobs, profile, object_type):
        hint = auto_prefs_mod.limit_hint(cue)
        if hint:
            out[cue] = hint
    return out


def _run_inert_bias_params(knobs: dict[str, float] | None, profile: dict,
                           object_type: str | None) -> tuple[str, ...]:
    """The biased parameters whose stored taste cannot move this run's picture, for
    the "why Auto shifted" note to say so instead of claiming them.

    The note's sibling of :func:`_run_inert_cue_hints`, off the same single
    ``measured_auto_knobs`` pass and with the same degradation: ``None`` knobs (an
    unreadable proxy, or no run context) ⇒ ``()`` and the note is today's sentence
    byte for byte. The predicate is ``presets.inert_bias_params`` — exact, because
    it rebuilds the op params Auto emits with and without each bias through the
    helpers ``auto_recipe`` is built from.

    Only this endpoint has it, and that is the point: the note is a claim about a
    *picture*, and the library-wide GET and the feedback POST have none (the POST
    deliberately measures nothing, which is this feature's cost argument — the
    run-scoped read the chips row re-fetches after every tap is what narrows the
    note again, one request later)."""
    if not knobs:
        return ()
    return presets_mod.inert_bias_params(knobs, profile, object_type)


def _feedback_limit_note(cue: str, before: dict, after: dict,
                         object_type: str | None) -> str | None:
    """The plain-language line for a tap that cannot change the picture — or
    ``None`` when it can.

    The predicate is **free and exact**: if the *effective* biases for this
    archetype did not move, every other input to ``auto_recipe`` is identical
    too, so the recipe it rebuilds is byte-for-byte the one already on screen.
    No proxy is read and nothing is measured.

    That covers the taps whose dead end is in the **store**: ``_clamp_step`` caps
    an accumulated bias at ``MAX_STEPS``, so the *fourth* identical tap on any of
    the twelve chips stores nothing new; and ``_PARAM_MIN_STEP["highlights"] = 0``
    floors the one one-sided knob, so **"Core looks flat" is dead from the very
    first tap** on any picture whose highlight protection is already off — which
    is every picture Auto has not been told to hold back.

    It does **not** cover the second mechanism, where the bias moves but
    ``_nudge``'s range clamp swallows the shift because the value Auto measured
    for this picture already sits at the end of that parameter's
    ``_PARAM_RANGE``. That one is measured and filed as a LEAD in
    `docs/IMPROVEMENTS.md` rather than built here, because answering it needs the
    picture: comparing the recipe either side of the tap is exact and cannot
    drift from ``auto_recipe``, but it costs **two builds at a measured 639 ms
    each** on a 1000x1500 proxy — 1.28 s added to every *live* tap, on the
    PRIORITY-1 hot path, to label a minority of them. The lead names the two
    cheaper homes; this function is deliberately the half that costs nothing.
    """
    now = time.time()
    if (auto_prefs_mod.effective_biases(before, object_type, now)
            != auto_prefs_mod.effective_biases(after, object_type, now)):
        return None
    return auto_prefs_mod.unchanged_note(cue)


@router.get("/api/editor/auto-preferences", response_model=AutoPreferencesOut)
def get_auto_preferences(request: Request) -> AutoPreferencesOut:
    """The library's current Adaptive-Auto taste profile (neutral if unset)."""
    lib = deps.open_library(request)
    try:
        return _auto_preferences_out(_read_auto_preferences(lib))
    finally:
        lib.close()


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/auto-preferences",
            response_model=AutoPreferencesOut)
def get_run_auto_preferences(safe: str, run_id: int,
                             request: Request,
                             auto_crop: bool | None = None) -> AutoPreferencesOut:
    """The Adaptive-Auto profile *scoped to this run's archetype* — so the editor's
    "why Auto shifted" note reflects the taste that actually applies to the target
    the owner is looking at (galaxy taste on a galaxy), on load, not only after the
    next feedback tap. Falls back to the global taste when the run can't be
    classified. Read-only.

    It also reports which feedback chips **cannot move this picture**
    (``inert_cues``), so the row can mark them before they are tapped instead of
    answering the tap with an apology — see :func:`_run_inert_cue_hints` — and for
    the same reason it narrows the ``note`` itself to the taste this picture can
    actually show (:func:`_run_inert_bias_params`), because a chip marked as dead
    under a note claiming Auto runs that way is the same untruth one line up. That
    is what this endpoint is for: it is the one request in the family that is about
    a *picture* and runs before any tap, and the measurement both answers need is
    the one it is already making to classify the run.

    ``auto_crop`` is the editor's per-run border-trim override, as a query param
    because this is a GET (the two Auto endpoints take the same flag in a body).
    Omitted ⇒ the saved ``auto_crop_border`` setting, i.e. what every older
    frontend asks for and gets today."""
    object_type, knobs = _run_taste_context(request, safe, run_id, auto_crop)
    lib = deps.open_library(request)
    try:
        profile = _read_auto_preferences(lib)
    finally:
        lib.close()
    return _auto_preferences_out(
        profile, object_type,
        inert_cues=_run_inert_cue_hints(knobs, profile, object_type),
        inert_params=_run_inert_bias_params(knobs, profile, object_type))


class AutoFeedbackIn(BaseModel):
    cue: str
    # Optional context: the run the owner is judging. When given, the cue is scoped
    # to that run's archetype (galaxy/nebula/cluster) so a "brighter core" taste
    # learned on galaxies doesn't also brighten clusters. Absent (older frontend) ⇒
    # the cue updates the global taste exactly as before.
    safe: str | None = None
    run_id: int | None = None
    # The editor's per-run "let Auto trim the ragged border?" override, the same
    # flag `…/editor/auto` and `…/editor/auto-analysis` accept — because the
    # archetype this cue is filed under has to be the one Auto keys on, and with
    # the trim off Auto keys on the whole canvas. Absent ⇒ the saved
    # `auto_crop_border` setting (every older frontend, unchanged).
    auto_crop: bool | None = None


@router.post("/api/editor/auto-preferences/feedback", response_model=AutoPreferencesOut)
def post_auto_feedback(body: AutoFeedbackIn, request: Request) -> AutoPreferencesOut:
    """Record one plain-language feedback cue on the Auto result and return the
    updated profile. Unknown cues are ignored (the profile is unchanged), so a
    stale frontend can never corrupt the store; every bias is bounded, so repeated
    feedback saturates rather than running away.

    When the request carries the run's ``safe``/``run_id``, the cue is recorded into
    that run's object-type bucket (best-effort classification; unclassifiable ⇒ the
    global set), and the returned note is scoped to that archetype. The optional
    ``auto_crop`` field stays accepted (an older frontend sends it, and removing a
    request field would be an API break — §9) but no longer reaches the bucket:
    the archetype is a claim about the object rather than about the trim the owner
    asked for, so a tap can no longer be stranded in a bucket the ragged fringe
    invented (see :func:`classify_run_measured` for the measurement)."""
    if body.cue not in auto_prefs_mod.known_cues():
        raise HTTPException(status_code=422, detail=f"unknown feedback cue: {body.cue!r}")
    object_type = None
    if body.safe and body.run_id is not None:
        object_type = _classify_run(request, body.safe, body.run_id)
    lib = deps.open_library(request)
    try:
        stored = _read_auto_preferences(lib)
        updated = auto_prefs_mod.record_feedback(
            stored, body.cue, object_type=object_type)
        lib.set_meta(AUTO_PREFERENCES_META_KEY, json.dumps(updated))
    finally:
        lib.close()
    # The tap is recorded either way — a taste that cannot move *this* picture
    # still applies to the next one. What changes is what the editor says about
    # it, when the answer would otherwise be a claim that is not true here.
    # Gated on the run, because the sentence is about a picture: a tap with no run
    # context (every older frontend) answers byte-for-byte as it always has.
    limit_note = None
    if body.safe and body.run_id is not None:
        limit_note = _feedback_limit_note(
            body.cue, stored, updated, object_type)
    return _auto_preferences_out(updated, object_type, limit_note)


@router.delete("/api/editor/auto-preferences", response_model=AutoPreferencesOut)
def delete_auto_preferences(request: Request) -> AutoPreferencesOut:
    """Reset the Adaptive-Auto profile — Auto goes back to its neutral, purely
    data-driven behaviour. One click, fully reversible (§1 trust value)."""
    empty = auto_prefs_mod.empty_profile()
    lib = deps.open_library(request)
    try:
        lib.set_meta(AUTO_PREFERENCES_META_KEY, json.dumps(empty))
    finally:
        lib.close()
    return _auto_preferences_out(empty)


# ---- recipe load/save ------------------------------------------------------

@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/recipe")
def get_recipe(safe: str, run_id: int, request: Request) -> dict:
    return _load_saved_recipe(request, safe, run_id).to_dict()


class AutoNoteOut(BaseModel):
    """The plain-language "what Auto did (and why)" note that an *unattended*
    auto-edit job (Process-target / reprocess-everything / watcher auto-stack)
    stamped on this run. ``note`` is ``None`` unless a background job auto-edited
    the run — a hand-built or interactively-Auto'd recipe stores none — so the
    editor only ever shows it for a recipe the user didn't build themselves, and a
    hand-built recipe can never surface a stale explanation."""

    note: str | None = None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/auto-note",
            response_model=AutoNoteOut)
def get_auto_note(safe: str, run_id: int, request: Request) -> AutoNoteOut:
    """Return the stored auto-edit note for this run (or ``None``). Read-only;
    lets the editor explain a recipe applied by a background job — the same
    reasoning the History Info panel shows (v0.92.0) — on the surface the
    Process-target deep-link actually lands the user on."""
    lib, proj = deps.open_target_project(request, safe)
    try:
        note = proj.get_meta(f"{AUTO_EDIT_NOTE_PREFIX}{run_id}")
    finally:
        proj.close()
        lib.close()
    return AutoNoteOut(note=note or None)


class PreviousRecipeOut(BaseModel):
    """The most recent *other* stack run's saved editor recipe, offered as a
    one-click carry-over so a re-stacked target keeps the look the user dialled in
    on an earlier run. ``run_id`` is ``None`` when no earlier run has a saved
    (non-empty) edit. The ops are validated on load (stale ops dropped, params
    clamped), so applying them can never 500 the editor."""

    run_id: int | None = None
    ops: list[dict] = []
    count: int = 0


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/previous-recipe",
            response_model=PreviousRecipeOut)
def previous_recipe(safe: str, run_id: int, request: Request) -> PreviousRecipeOut:
    """Find the newest *other* run of this target that carries a non-empty saved
    recipe, so the editor can offer "use my previous run's edit" when the current
    run has none — keeping a multi-night project visually consistent across
    re-stacks with one click. Read-only; nothing is written or seeded server-side.

    A crop is **re-aimed onto this run's canvas** the way the reprocess-all carry
    re-aims it (``pipeline._recrop_for_new_canvas``, through both masters' WCS):
    its fractions are of the *other* run's canvas, so on a mosaic that grew a
    column they would frame different sky. One that can't be placed on a
    different-shape canvas is dropped and the editor's own trim takes over; the
    rest of the look still comes across."""
    from seestack.edit.recipe import recipe_from_json
    from webapp import pipeline

    lib, proj = deps.open_target_project(request, safe)
    try:
        runs = list(proj.iter_stack_runs())  # newest first (timestamp DESC)
        cur = next((r for r in runs if r.id == run_id), None)
        for run in runs:
            if run.id == run_id:
                continue
            raw = proj.get_meta(f"{RECIPE_META_PREFIX}{run.id}")
            if not raw:
                continue
            rec = recipe_from_json(raw)
            if rec.ops:
                if cur is not None:
                    rec = pipeline._recrop_for_new_canvas(
                        rec, run.fits_path, cur.fits_path,
                        same_shape=((run.canvas_h, run.canvas_w)
                                    == (cur.canvas_h, cur.canvas_w)))
                return PreviousRecipeOut(
                    run_id=run.id,
                    ops=[op.to_dict() for op in rec.ops],
                    count=len(rec.ops),
                )
    finally:
        proj.close()
        lib.close()
    return PreviousRecipeOut(run_id=None, ops=[], count=0)


# Gaussian FWHM → σ, and the bounds the deconvolution op's ``psf_sigma`` accepts
# (kept in step with the EditParam definition in seestack/edit/ops/detail.py).
_FWHM_TO_SIGMA = 1.0 / (2.0 * math.sqrt(2.0 * math.log(2.0)))  # ≈ 0.4247


def _export_resize_factor(options_json: str | None) -> float:
    """How much an editor export's own recipe rescaled its source's grid.

    The product of the enabled ``geometry.resize`` scales in the stored
    ``editor_recipe`` (validated on load, so a hand-edited value is clamped the
    way the render clamped it); ``1.0`` for a stack, or a recipe with none.
    Crop and rotate move pixels about but leave each one the size it was."""
    raw = parse_run_options(options_json).get("editor_recipe")
    if not isinstance(raw, dict):
        return 1.0
    factor = 1.0
    for op in recipe_from_dict(raw).ops:
        if op.enabled and op.id == "geometry.resize":
            scale = float(op.params.get("scale", 1.0))
            if math.isfinite(scale) and scale > 0 and abs(scale - 1.0) >= 1e-3:
                factor *= scale
    return factor


def run_grid_supersampling(run, runs=None) -> float:
    """Master pixels per native frame pixel on ``run``'s own grid.

    A stack's answer is its drizzle (:func:`canvas_supersampling`). An editor
    export stores the recipe it rendered, not stack knobs, so it would read as
    undrizzled: its grid is its *source's*, times whatever its recipe resized.
    ``runs`` (the target's stack runs) lets the derived chain be walked down to
    the stack at its bottom — the same walk ``derived_light.root_stack`` does;
    without it, or with the source pruned, an export is taken at what it can
    say about itself."""
    if run is None:
        return 1.0
    by_id = {r.id: r for r in runs} if runs is not None else {}
    factor = 1.0
    seen = {getattr(run, "id", None)}
    current = run
    while True:
        options_json = getattr(current, "options_json", None)
        source_id = derived_from_run_id(options_json)
        if source_id is None:
            return factor * canvas_supersampling(options_json)
        factor *= _export_resize_factor(options_json)
        source = by_id.get(source_id)
        if source is None or source_id in seen:
            return factor
        seen.add(source_id)
        current = source


def master_fwhm_for_run(frame_fwhm: float | None, run, runs=None) -> float | None:
    """The target's per-frame median star FWHM on ``run``'s own master grid.

    Every frame ``fwhm_px`` is measured by QC on the half-resolution green
    plane, but the ops it seeds (sharpen radius, PSF σ, star size) read the
    master's full-resolution pixels — drizzled finer still when the run
    drizzled. Feeding the raw number straight across offered about half the
    star the user was aiming at (×1.8 measured on a plain master, ×2.1 on a
    ×1.5 drizzle). ``None`` when nothing was measured; a run whose stored
    options don't say it drizzled (or no run at all) is taken at 1.0.

    An editor export is read on its source's grid (see
    :func:`run_grid_supersampling`, which needs ``runs`` to find the source)."""
    if frame_fwhm is None or not frame_fwhm > 0:
        return None
    return frame_fwhm_to_master_px(frame_fwhm, run_grid_supersampling(run, runs))


def _suggestion_fwhm(request: Request, safe: str,
                     run_id: int | None) -> tuple[float | None, float | None]:
    """``(frame_fwhm, master_fwhm)`` for the "From your stars" endpoints.

    ``run_id`` names the run being edited; absent ⇒ the target's newest run
    (older clients, which never sent one). An unknown ``run_id`` is a 404, as
    on every run-scoped editor route."""
    lib, proj = deps.open_target_project(request, safe)
    try:
        fwhm = proj.median_fwhm()
        runs = list(proj.iter_stack_runs())
        if run_id is None:
            run = runs[0] if runs else None
        else:
            run = next((r for r in runs if r.id == run_id), None)
            if run is None:
                raise HTTPException(status_code=404, detail="No such stack run")
    finally:
        proj.close()
        lib.close()
    if fwhm is None or fwhm <= 0:
        return None, None
    return fwhm, master_fwhm_for_run(fwhm, run, runs)


def psf_sigma_for_fwhm(fwhm: float) -> float:
    """The deconvolution PSF σ to offer for a measured median star ``fwhm``
    (in the master's own pixels — see :func:`master_fwhm_for_run`).

    σ = FWHM / (2·√(2·ln2)), landed on the ``psf_sigma`` slider's own stops
    (:func:`seestack.edit.registry.snap_to_param`) rather than on a pair of
    bounds copied here — the two numbers this module used to keep. A σ between
    two stops is one the user cannot drag back to, and the button's own label
    would print it at a precision the readout beside it rounds away.

    Named rather than inlined in the endpoint so the sweep in
    ``tests/test_edit_suggestion_grid.py`` can run it across the whole FWHM range
    the QC layer reports, with no library behind it.
    """
    return float(snap_to_param("detail.deconvolve", "psf_sigma",
                               fwhm * _FWHM_TO_SIGMA))


class PsfSuggestionOut(BaseModel):
    """A data-driven default PSF width for editor deconvolution, derived from
    the target's measured star sizes. ``None`` when no frame carries an FWHM.

    ``fwhm_px`` stays in the frames' own QC units (comparable with the Frames
    table); ``master_fwhm_px`` is the same star on the edited run's master grid,
    which is what ``psf_sigma`` was derived from (additive)."""

    fwhm_px: float | None
    psf_sigma: float | None
    master_fwhm_px: float | None = None


@router.get("/api/targets/{safe}/editor/psf-suggestion", response_model=PsfSuggestionOut)
def psf_suggestion(safe: str, request: Request,
                   run_id: int | None = None) -> PsfSuggestionOut:
    """Suggest a deconvolution PSF σ from the target's median star FWHM, so the
    user doesn't have to hand-guess a Gaussian width — the QC layer already
    measured it. σ = FWHM / (2·√(2·ln2)), landed on the op's own slider stops —
    see :func:`psf_sigma_for_fwhm`."""
    fwhm, master = _suggestion_fwhm(request, safe, run_id)
    if fwhm is None or master is None:
        return PsfSuggestionOut(fwhm_px=None, psf_sigma=None)
    return PsfSuggestionOut(fwhm_px=round(fwhm, 3),
                            psf_sigma=psf_sigma_for_fwhm(master),
                            master_fwhm_px=round(master, 3))


def sharpen_radius_for_fwhm(fwhm: float) -> float:
    """The unsharp-mask radius to offer for a measured median star ``fwhm``
    (in the master's own pixels — see :func:`master_fwhm_for_run`).

    A good radius is on the scale of the star's own blur, so this reuses the
    FWHM→σ conversion the PSF suggestion uses and lands the result on the
    ``radius`` slider's own stops. The three bounds this file used to keep "in
    step with the EditParam" by hand are gone; the declaration is read instead.
    """
    return float(snap_to_param("detail.sharpen", "radius",
                               fwhm * _FWHM_TO_SIGMA))


class SharpenSuggestionOut(BaseModel):
    """A data-driven sharpen radius derived from the target's median star FWHM
    (radius ≈ the star's Gaussian σ), so the user doesn't hand-guess a radius.
    ``None`` when no frame carries an FWHM. ``master_fwhm_px`` as on
    :class:`PsfSuggestionOut`."""

    fwhm_px: float | None
    radius: float | None
    master_fwhm_px: float | None = None


@router.get("/api/targets/{safe}/editor/sharpen-suggestion", response_model=SharpenSuggestionOut)
def sharpen_suggestion(safe: str, request: Request,
                       run_id: int | None = None) -> SharpenSuggestionOut:
    """Suggest an unsharp-mask radius from the target's median star FWHM, so the
    user doesn't hand-guess — mirrors the PSF-from-stars button. The star's
    Gaussian σ (= FWHM / 2·√(2·ln2)) is the natural detail scale to enhance,
    landed on the op's own slider stops — see :func:`sharpen_radius_for_fwhm`."""
    fwhm, master = _suggestion_fwhm(request, safe, run_id)
    if fwhm is None or master is None:
        return SharpenSuggestionOut(fwhm_px=None, radius=None)
    return SharpenSuggestionOut(fwhm_px=round(fwhm, 3),
                                radius=sharpen_radius_for_fwhm(master),
                                master_fwhm_px=round(master, 3))


def star_size_for_fwhm(fwhm: float) -> int:
    """The star-reduction ``size`` to offer for a measured median star ``fwhm``
    (in the master's own pixels — see :func:`master_fwhm_for_run`).

    ``size`` is a star-scale in pixels — the same physical quantity the FWHM
    measures — so the median FWHM maps straight across, landed on the ``size``
    slider's own integer stops read from the ``EditParam`` rather than from the
    pair of bounds this file used to keep.
    """
    return int(snap_to_param("stars.reduce", "size", fwhm))


class StarSizeSuggestionOut(BaseModel):
    """A data-driven star size for the star-reduction op, derived from the
    target's median star FWHM (``size`` ≈ the star's diameter in px), so the user
    doesn't hand-guess. ``None`` when no frame carries an FWHM.
    ``master_fwhm_px`` as on :class:`PsfSuggestionOut`."""

    fwhm_px: float | None
    size: int | None
    master_fwhm_px: float | None = None


@router.get("/api/targets/{safe}/editor/star-size-suggestion",
            response_model=StarSizeSuggestionOut)
def star_size_suggestion(safe: str, request: Request,
                         run_id: int | None = None) -> StarSizeSuggestionOut:
    """Suggest a star-reduction ``size`` from the target's median star FWHM, so the
    user doesn't hand-guess how big their stars are — mirrors the sharpen/PSF
    from-stars buttons. ``size`` is a star-scale in px, so the FWHM maps directly
    onto the op's own integer stops — see :func:`star_size_for_fwhm`."""
    fwhm, master = _suggestion_fwhm(request, safe, run_id)
    if fwhm is None or master is None:
        return StarSizeSuggestionOut(fwhm_px=None, size=None)
    return StarSizeSuggestionOut(fwhm_px=round(fwhm, 3),
                                 size=star_size_for_fwhm(master),
                                 master_fwhm_px=round(master, 3))


class DenoiseSuggestionOut(BaseModel):
    """A data-driven starting strength for the editor's noise-reduction op,
    derived from the run's own background noise. ``None`` when the proxy has no
    measurable image data."""

    noise_sigma: float | None
    strength: float | None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/denoise-suggestion",
            response_model=DenoiseSuggestionOut)
async def denoise_suggestion(safe: str, run_id: int, request: Request,
                             recipe: str | None = None,
                             uid: str | None = None) -> DenoiseSuggestionOut:
    """Suggest a denoise strength from the run's measured background noise, so the
    user doesn't have to hand-tune the 0..1 knob — mirrors the PSF-from-stars
    button for deconvolution. Robust σ of adjacent-pixel differences, normalized
    to the image's own signal range and mapped to the op's strength slider.

    Denoise is a *linear-stage* op, so the honest measurement is the **linear**
    image entering it. When ``recipe``+``uid`` are supplied (the per-op "From your
    image" button) the ops *before* this denoise op are applied first — with the
    default stretch suppressed (``auto_stretch=False``) so the σ is measured on
    linear data, never a tone-mapped one — before estimating the noise. This
    mirrors the recipe-aware levels/stretch/curve suggestions, so a linear
    background/gradient or colour-balance op ahead of denoise (the Auto recipe
    puts both there) is reflected in the suggested strength instead of ignored.
    With no ``recipe`` the raw proxy is measured exactly as before, so the "Your
    data" noise chip and bulk apply (which want the stack's *inherent* noise) are
    unchanged."""
    from seestack.edit.noise import suggest_denoise_strength

    project_dir, run = _run_info(request, safe, run_id)
    sub: Recipe | None = None
    if recipe is not None:
        rec = _decode_recipe_query(request, safe, run_id, recipe)
        sub = _recipe_before_uid(rec, uid, drop_ids=("detail.denoise",))

    def work() -> DenoiseSuggestionOut:
        rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
        measured = rgb
        if sub is not None:
            ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                              coverage=_proxy_coverage(run.fits_path, scale),
                              frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                              already_display=_run_display_space(run))
            measured = apply_recipe(rgb, sub, ctx, for_preview=True, auto_stretch=False)
        # Same stride correction Auto applies, for the same reason and off the
        # same master: ``_SIGMA_FULL`` is a full-resolution bar and this proxy is
        # strided on every mosaic. It also has to be the *same* number Auto used,
        # or the "Your data" chip and the one-click recipe would print two
        # different σ for one run. (With a ``recipe`` ahead of the op the factor
        # is the master's own grain correlation, which the linear ops Auto puts
        # there — background, gradient, colour balance — leave alone; a
        # hand-added convolution ahead of denoise would make it approximate,
        # which is still far closer than no correction at all.)
        sigma, strength = suggest_denoise_strength(
            measured, _auto_measure_grain_ratio(project_dir, run, scale))
        return DenoiseSuggestionOut(noise_sigma=sigma, strength=strength)

    return await run_in_threadpool(work)


class LevelsSuggestionOut(BaseModel):
    """Data-driven black/white points for the ``tone.levels`` op, from low/high
    percentiles of the image *as it enters the op*. ``black``/``white`` are ``None``
    when there's no useful suggestion (too few finite pixels or a near-empty range).
    ``gamma`` is an optional midtone lift that lands the image's typical tone at a
    pleasant target grey after those points are applied; ``None`` when no meaningful
    lift exists (older clients simply ignore the field). ``gamma_target`` is the
    display-space grey (0..1) that lift aims for, so the UI can name the goal the
    number solves for; ``None`` when there's no gamma suggestion."""

    black: float | None
    white: float | None
    gamma: float | None = None
    gamma_target: float | None = None


def _recipe_before_uid(rec: Recipe, uid: str | None,
                       drop_ids: tuple[str, ...] = ("tone.levels",)) -> Recipe:
    """A copy of ``rec`` truncated to the ops *before* the one with ``uid`` (so a
    suggestion/overlay measures the display-space image that op will receive). When
    ``uid`` isn't present, drop every op whose id is in ``drop_ids`` instead — the
    next-best proxy for "the image without this adjustment"."""
    ops = rec.ops
    idx = next((i for i, op in enumerate(ops) if op.uid == uid), None)
    kept = ops[:idx] if idx is not None else [op for op in ops if op.id not in drop_ids]
    return Recipe(ops=list(kept), version=rec.version, base_run_id=rec.base_run_id)


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/levels-suggestion",
            response_model=LevelsSuggestionOut)
async def levels_suggestion(safe: str, run_id: int, request: Request,
                            recipe: str | None = None,
                            uid: str | None = None) -> LevelsSuggestionOut:
    """Suggest black & white points for the Levels op from the histogram of the
    image *entering* that op (all ops before it in the recipe applied), so a
    beginner gets a safe auto-levels they can then nudge instead of hand-guessing
    the two 0..1 sliders. Mirrors the other data-driven "From your image" buttons.
    """
    from seestack.edit.levels import (
        GAMMA_TARGET,
        suggest_levels_gamma,
        suggest_levels_points,
    )

    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    sub = _recipe_before_uid(rec, uid)

    def work() -> LevelsSuggestionOut:
        rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
        ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                          coverage=_proxy_coverage(run.fits_path, scale),
                          frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                          already_display=_run_display_space(run))
        out = apply_recipe(rgb, sub, ctx, for_preview=True)
        pts = suggest_levels_points(out)
        if pts is None:
            return LevelsSuggestionOut(black=None, white=None)
        gamma = suggest_levels_gamma(out, pts[0], pts[1])
        return LevelsSuggestionOut(
            black=pts[0], white=pts[1], gamma=gamma,
            gamma_target=GAMMA_TARGET if gamma is not None else None,
        )

    return await run_in_threadpool(work)


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/op-input-histogram")
async def op_input_histogram(safe: str, run_id: int, request: Request,
                             recipe: str | None = None,
                             uid: str | None = None) -> dict:
    """The histogram of the image *entering* the op with ``uid`` (every op before
    it applied) — the tonal axis that op's own numbers live on.

    The Levels black/white points and the Curves control points are positions on
    the histogram of the picture going *into* the op, but the editor's main
    histogram is the finished picture's. Drawn there, a black point of 0.15 behind
    a Levels op that has already mapped 0.15 to pure black marks a spot in the
    data that is not black at all, and the guide disagrees with the suggestion
    beside it (which is measured here). So while one of those ops is selected the
    editor draws its guides on this histogram instead. Measured exactly as the
    Levels suggestion measures (same sub-recipe, same fallback stretch), so the
    suggested-point markers and the graph agree. Read-only. ``{bins, edges, r, g,
    b}``, the same shape as the main histogram's counts.
    """
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    sub = _recipe_before_uid(rec, uid, drop_ids=("tone.levels", "tone.curves"))

    def work() -> dict:
        rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
        ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                          coverage=_proxy_coverage(run.fits_path, scale),
                          frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                          already_display=_run_display_space(run))
        return compute_histogram(apply_recipe(rgb, sub, ctx, for_preview=True))

    return await run_in_threadpool(work)


class StretchSuggestionOut(BaseModel):
    """Data-driven Strength + Black point for the asinh ``tone.stretch`` op,
    solved from the run's own linear data (sky floor → black; sky median lifted
    to a pleasant dark-sky grey). ``stretch``/``black`` are ``None`` when there's
    no useful suggestion (too few finite pixels or no dynamic range). ``target_bg``
    is the display-space grey (0..1) the strength aims the sky at, so the UI can
    name the goal the number solves for; ``None`` when there's no suggestion."""

    stretch: float | None
    black: float | None
    target_bg: float | None = None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/stretch-suggestion",
            response_model=StretchSuggestionOut)
async def stretch_suggestion(safe: str, run_id: int, request: Request,
                             recipe: str | None = None,
                             uid: str | None = None) -> StretchSuggestionOut:
    """Suggest asinh Strength + Black point for the Stretch op from the run's own
    linear data — the one major tonal control still without a "From your image"
    button. The image *entering* the Stretch op (any prior linear ops applied) is
    measured, the sky floor put at black and the sky median solved to a clean
    dark-sky grey, so a beginner gets a well-exposed asinh stretch to nudge from
    instead of hand-guessing the two sliders. Mirrors the Levels suggestion."""
    from seestack.edit.stretch import STRETCH_TARGET_BG, suggest_asinh_stretch

    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    # Drop the stretch op(s) when the uid is absent, so the measurement sees the
    # linear image the stretch will receive (never the stretch's own output).
    sub = _recipe_before_uid(rec, uid, drop_ids=("tone.stretch",))

    def work() -> StretchSuggestionOut:
        rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
        ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                          coverage=_proxy_coverage(run.fits_path, scale),
                          frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                          already_display=_run_display_space(run))
        # Measure the *linear* image the stretch op will receive: apply the prior
        # (linear) ops but suppress the default-stretch fallback, so we never
        # measure a tone-mapped image.
        out = apply_recipe(rgb, sub, ctx, for_preview=True, auto_stretch=False)
        sug = suggest_asinh_stretch(out)
        if sug is None:
            return StretchSuggestionOut(stretch=None, black=None)
        return StretchSuggestionOut(
            stretch=sug[0], black=sug[1], target_bg=STRETCH_TARGET_BG)

    return await run_in_threadpool(work)


class HighlightSuggestionOut(BaseModel):
    """Data-driven "Hold back highlights" strength for the ``tone.stretch`` op.

    ``strength`` is the smallest slider step that reopens the run's blown-out
    bright core; ``flat_fraction`` is the share of that core which renders flat
    white today while still carrying structure in the linear data, and
    ``core_px`` the size of the core measured (on the proxy). All three are
    ``None`` when there is no suggestion — no bright core, one too small to be
    anything but a star, one barely clipped, one already saturated at capture
    (nothing to bring back), or one the knob can't meaningfully reopen. The UI
    hides the button in that case rather than implying the picture has a
    problem."""

    strength: float | None
    flat_fraction: float | None = None
    core_px: int | None = None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/highlight-suggestion",
            response_model=HighlightSuggestionOut)
async def highlight_suggestion(safe: str, run_id: int, request: Request,
                               recipe: str | None = None,
                               uid: str | None = None) -> HighlightSuggestionOut:
    """Suggest the Stretch op's "Hold back highlights" strength from the image.

    The knob (v0.237.0) makes the stretch's highlight shoulder adjustable, but a
    beginner has to notice their core is washed out before they touch it — and
    unlike sharpen ("size it from your stars") or denoise ("from your image"),
    it had no measured partner. This is that partner.

    It measures the *linear* image entering the Stretch op (all prior ops
    applied, the default-stretch fallback suppressed), then re-runs **this
    user's own Stretch op** at increasing protection and returns the smallest
    step that actually reopens the core — so the number is solved against the
    op that will render it, not mapped through a guessed curve. A core already
    saturated in the linear data is reported as no suggestion, because holding
    the highlights back would only darken it.
    """
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)

    def work() -> HighlightSuggestionOut:
        found = solve_highlight_protect(project_dir, run, rec, uid)
        if found is None:
            return HighlightSuggestionOut(strength=None)
        return HighlightSuggestionOut(
            strength=found.strength, flat_fraction=found.flat_fraction,
            core_px=found.core_px)

    return await run_in_threadpool(work)


def solve_highlight_protect(project_dir: Path, run: Any, rec: Recipe,
                            uid: str | None = None):
    """Solve the "Hold back highlights" strength for ``rec``'s Stretch op — the
    one answer behind both the editor's button and the passive record an
    unattended auto-edit stamps.

    ``uid`` names the Stretch op being solved for; when it is ``None`` (the
    unattended path, which has a recipe but no clicked control) the recipe's
    **first** ``tone.stretch`` op is used, which is the one the Auto recipe
    builds. Returns a ``BlownCore`` or ``None`` (no recoverable blown core).

    Measured on the run's cached **proxy**, exactly as the button is, so the
    recorded number is the number the owner would be offered. On a decimated
    proxy the core it found is then *measured* on a native window of the master
    (:func:`_highlight_native_window`), rendered the way the full-size check
    renders one — so the answer stops drifting with the proxy's step.
    """
    from seestack.edit.highlights import suggest_highlight_protect

    spec = get_op("tone.stretch")
    if spec is None:
        return None
    # The op we're suggesting *for* — its own params (asinh vs STF, strength,
    # black point, sky level) shape the stretch we solve against. Fall back to
    # the op's defaults when the uid isn't in the recipe.
    stretch_params = dict(spec.defaults())
    target_uid = uid
    for op in rec.ops:
        if op.id != "tone.stretch":
            continue
        if op.uid == uid or (uid is None and target_uid is None):
            stretch_params.update(op.params or {})
            target_uid = op.uid
            break
    sub = _recipe_before_uid(rec, target_uid, drop_ids=("tone.stretch",))

    rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
    ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                      coverage=_proxy_coverage(run.fits_path, scale),
                      frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                      already_display=_run_display_space(run),
                      capture_fields=scale > 1.0)
    linear = apply_recipe(rgb, sub, ctx, for_preview=True, auto_stretch=False)

    def restretch(protect: float) -> np.ndarray:
        return spec.apply(linear, {**stretch_params, "highlights": protect}, ctx)

    native_window = None
    grain_ratio = None
    if scale > 1.0:
        native_window = _highlight_native_window(run, sub, ctx, linear, spec,
                                                 stretch_params)
        grain_ratio = _auto_measure_grain_ratio(project_dir, run, scale)
    return suggest_highlight_protect(linear, restretch, proxy_scale=scale,
                                     frame_px=_run_frame_px(project_dir, run),
                                     native_window=native_window,
                                     grain_ratio=grain_ratio)


def _highlight_native_window(run: Any, sub: Recipe, whole: EditContext,
                             linear: np.ndarray, spec: Any, stretch_params: dict):
    """The "Hold back highlights" solver's ``native_window``, or ``None`` when
    ``sub`` (the ops ahead of the Stretch) can't be rendered on a window faithfully.

    The window is rendered exactly as the full-size check renders one
    (:func:`_render_loupe_png`): read off the master with ``hdu.section``, the
    proxy render's fits and sky fields frozen onto it, geometry off. Then the
    Stretch is applied with the **whole picture's** statistics, so the window is
    the export's pixels there. Declines — leaving the proxy's answer — where the
    loupe would: a geometry op ahead of the Stretch (the proxy pixel would no
    longer be ``step`` source pixels from the origin), and an op whose window
    render is not the picture's.
    """
    from seestack.edit.ops.geometry import reshapes_frame
    from seestack.edit.proxy import read_window_rgb, source_shape
    from seestack.render.thumbnail import measure_stretch_stats

    for op in sub.ops:
        if op.enabled and op.id.startswith("geometry.") \
                and reshapes_frame(op.id, op.params):
            return None
    if _loupe_unvouched_labels(sub):
        return None
    shape = source_shape(run.fits_path)
    if shape is None:
        return None
    full_h, full_w = shape
    stats = measure_stretch_stats(as_rgb(linear))
    display = _run_display_space(run)
    window_rec = _without_geometry(sub)

    def native_window(y0: int, x0: int, h: int, w: int):
        h = min(h, full_h - y0)
        w = min(w, full_w - x0)
        if h < 8 or w < 8:
            return None
        try:
            window = read_window_rgb(run.fits_path, y0, x0, h, w)
            wctx = EditContext(proxy_scale=1.0, is_proxy=False, wcs=None,
                               already_display=display,
                               source_origin=(float(y0), float(x0)),
                               frozen_fits=whole.fitted,
                               frozen_deltas=whole.field_deltas)
            lin_w = apply_recipe(window, window_rec, wctx, auto_stretch=False)
        except Exception:  # noqa: BLE001 — best-effort; the proxy answer stands
            return None
        sctx = EditContext(proxy_scale=1.0, is_proxy=False, wcs=None,
                           already_display=display,
                           frozen_fits={"stretch_stats": stats})

        def restretch_w(protect: float) -> np.ndarray:
            return spec.apply(lin_w, {**stretch_params, "highlights": protect}, sctx)

        return lin_w, restretch_w

    return native_window


def _run_frame_px(project_dir: Path, run: Any) -> float | None:
    """One sub's footprint on ``run``'s canvas, in canvas pixels, or ``None``.

    The native frame's width × height (any measured frame — a target's subs are
    all one shape) times the run's drizzle factor squared, since a drizzled
    canvas pixel is a fraction of a camera pixel. It lets a size floor that is
    really "per field of sky" stay per field on a mosaic, whose canvas holds
    several (the "Hold back highlights" floor, v0.505.22). Best-effort: an
    unreadable DB or a target with no measured frame returns ``None``, and the
    caller keeps its whole-canvas behaviour.
    """
    from seestack.io.project import Project
    from webapp.field_fulls import native_frame_shape

    try:
        proj = Project.open(Path(project_dir))
    except Exception:  # noqa: BLE001 — a missing frame shape is not an error
        return None
    try:
        shape = native_frame_shape(proj)
    finally:
        proj.close()
    if shape is None:
        return None
    sup = canvas_supersampling(getattr(run, "options_json", None))
    return float(shape[0]) * float(shape[1]) * sup * sup


class CurveSuggestionOut(BaseModel):
    """The tone curve auto-contrast will actually apply to this image — a gentle,
    strictly-monotone curve derived from the display-space histogram of the image
    entering the op. ``points`` is an ordered list of ``[x, y]`` control points
    (endpoints pinned at 0/1), or ``None`` when there is nothing to draw at all.
    ``target_bg`` is the display-space grey the midtone lift aims for, so the UI
    can name the goal; ``None`` when the data-driven lift declined and the
    sky-anchored fallback is what will run."""

    points: list[list[float]] | None
    target_bg: float | None = None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/curve-suggestion",
            response_model=CurveSuggestionOut)
async def curve_suggestion(safe: str, run_id: int, request: Request,
                           recipe: str | None = None,
                           uid: str | None = None) -> CurveSuggestionOut:
    """Suggest a gentle starting tone curve for the Curves op from the histogram of
    the display-space image *entering* that op (all ops before it applied), so a
    beginner gets a pleasant contrast start to nudge instead of a flat identity
    line. Mirrors the other data-driven "From your image" buttons.

    Returns the curve auto-contrast *will apply*, which is the point: the editor
    draws this as the ghost behind the flat identity line, and bakes it on click.
    So when the data-driven lift declines it returns the sky-anchored fallback the
    op falls back to — the same call, in the same order, as
    :func:`seestack.edit.ops.tone._curves` — rather than nothing, which would draw
    a straight line contradicting the preview beside it."""
    from seestack.edit.curve import (
        CURVE_TARGET_BG,
        fallback_tone_curve,
        suggest_tone_curve,
    )

    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    sub = _recipe_before_uid(rec, uid, drop_ids=("tone.curves",))

    def work() -> CurveSuggestionOut:
        rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
        ctx = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                          coverage=_proxy_coverage(run.fits_path, scale),
                          frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                          already_display=_run_display_space(run))
        out = apply_recipe(rgb, sub, ctx, for_preview=True)
        pts = suggest_tone_curve(out)
        if pts is not None:
            return CurveSuggestionOut(points=pts, target_bg=CURVE_TARGET_BG)
        # The fallback has no midtone target to name — it pins the sky and lifts a
        # shoulder above it — so ``target_bg`` stays None and the UI says nothing
        # about a target grey. An identity fallback means there is genuinely
        # nothing to draw.
        fallback = fallback_tone_curve(out)
        if len(fallback) <= 2:
            return CurveSuggestionOut(points=None)
        return CurveSuggestionOut(points=fallback)

    return await run_in_threadpool(work)


# Cap the coverage grid the O(h·w) largest-rectangle sweep runs on: a mosaic's
# full-res coverage map can be >100 MP, but fractional crop bounds need nowhere
# near that precision, so we stride it down first (mirrors the proxy decimation).
_TRIM_MAX_DIM = 512


class TrimCrop(BaseModel):
    x0: float
    y0: float
    x1: float
    y1: float


class TrimSuggestionOut(BaseModel):
    """A one-click "trim the ragged mosaic border" suggestion. ``crop`` is the
    fractional (0..1) rectangle of the largest well-covered area to set the
    ``geometry.crop`` op to, or ``None`` when there's nothing worth trimming
    (a single-field stack, uniform coverage, or an already-full-frame result)."""

    is_mosaic: bool
    crop: TrimCrop | None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/trim-suggestion",
            response_model=TrimSuggestionOut)
async def trim_suggestion(safe: str, run_id: int, request: Request,
                          min_frac: float = 0.5) -> TrimSuggestionOut:
    """Suggest a crop to the largest well-covered rectangle of a mosaic, so a
    user can trim the ragged, low-coverage union-canvas edges in one click
    instead of hand-dragging the crop bounds. Only offered on a mosaic (the
    stacker's persisted verdict, or the coverage distribution for legacy runs); a
    single-field stack is left untouched. The coverage map already written next to
    the stack drives it.
    """
    project_dir, run = _run_info(request, safe, run_id)
    if run.is_mosaic is False:  # authoritative single-field — no coverage I/O
        return TrimSuggestionOut(is_mosaic=False, crop=None)

    def work() -> TrimSuggestionOut:
        if not _run_is_mosaic(run, load=True):
            return TrimSuggestionOut(is_mosaic=False, crop=None)
        rect = _trim_rect_for_run(run, min_frac=min_frac)
        crop = None if rect is None else TrimCrop(x0=rect[0], y0=rect[1],
                                                  x1=rect[2], y1=rect[3])
        return TrimSuggestionOut(is_mosaic=True, crop=crop)

    return await run_in_threadpool(work)


class CropHealthOut(BaseModel):
    """Whether this run's **saved** recipe carries a crop an older build's border
    trim got wrong (see :mod:`webapp.stale_crop`).

    ``stale`` is the only field a surface needs to decide whether to speak; the
    rest exist so the sentence beside the picture can name real numbers instead of
    repeating the stored auto-note's frozen percentage — which is the half of the
    2026-09-10 audit finding that made the wrong picture read as the right one.

    Every field is safely absent: a run with no saved crop, no coverage sibling,
    or no recipe at all answers ``stale=False`` with nulls, which is what every
    picture on a healthy install answers."""

    stale: bool = False
    #: Share of the canvas the saved crop keeps (0..1), or ``None`` if it has none.
    stored_keep_fraction: float | None = None
    #: Share the current border rule would keep, or ``None`` if it can't be measured.
    suggested_keep_fraction: float | None = None
    #: The crop a one-click re-seed would write, or ``None`` for "no crop at all"
    #: (the rule wants the full frame). Only meaningful when ``stale``.
    suggested_crop: TrimCrop | None = None


def crop_health_for_run(proj, run) -> CropHealthOut:  # noqa: ANN001
    """The stale-crop verdict for one run, given an **open** project handle.

    Factored out of the endpoint so the library-wide Dashboard count
    (:mod:`webapp.routers.overtrim`) reaches the same answer through the same
    code, rather than the two surfaces naming different pictures — the mistake
    ``scan_new_subs_waiting`` was written to avoid for its own note.

    Cheap on the common case: a run with no saved ``geometry.crop`` returns before
    any coverage I/O, so a library of ordinary single-field pictures costs one
    metadata read per target."""
    from seestack.edit.recipe import recipe_from_json

    raw = proj.get_meta(f"{RECIPE_META_PREFIX}{run.id}")
    if not raw:
        return CropHealthOut()
    ops = recipe_from_json(raw).ops
    if not stale_crop.enabled_crop_ops(ops):
        return CropHealthOut()
    # Only now is the coverage map worth reading. `_trim_rect_for_run` answers
    # `None` both for "the rule wants the full frame" and for "there is no map to
    # measure" — only the first is a judgement, so resolve measurability first.
    # By path rather than by loading: the two `_load_run_*` helpers start with the
    # same existence check, and loading a strided mosaic map twice per run is real
    # I/O on the library-wide scan.
    measurable = (frame_coverage_path_for(run.fits_path).exists()
                  or coverage_path_for(run.fits_path).exists())
    rect = _trim_rect_for_run(run) if measurable else None
    suggested = (None if rect is None
                 else {"x0": rect[0], "y0": rect[1], "x1": rect[2], "y1": rect[3]})
    v = stale_crop.stale_crop_verdict(ops, suggested, measurable=measurable)
    sc = v["suggested_crop"]
    return CropHealthOut(
        stale=v["stale"],
        stored_keep_fraction=v["stored_keep_fraction"],
        suggested_keep_fraction=v["suggested_keep_fraction"],
        suggested_crop=None if sc is None else TrimCrop(**sc),
    )


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/crop-health",
            response_model=CropHealthOut)
async def crop_health(safe: str, run_id: int, request: Request) -> CropHealthOut:
    """Does this picture's saved recipe still carry an older build's over-trim?

    Read-only, and it never touches the stored recipe: the crop may be the
    owner's own framing, so this only ever reports (see :mod:`webapp.stale_crop`).
    The editor turns a ``stale`` answer into one note and a button that replaces
    the crop op alone."""
    _project_dir, run = _run_info(request, safe, run_id)

    def work() -> CropHealthOut:
        lib, proj = deps.open_target_project(request, safe)
        try:
            return crop_health_for_run(proj, run)
        finally:
            proj.close()
            lib.close()

    return await run_in_threadpool(work)


@router.put("/api/targets/{safe}/stack-runs/{run_id}/editor/recipe")
def put_recipe(safe: str, run_id: int, body: dict, request: Request) -> dict:
    import time

    recipe = recipe_from_dict(body)
    recipe.base_run_id = run_id
    recipe.updated_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lib, proj = deps.open_target_project(request, safe)
    try:
        proj.set_meta(f"{RECIPE_META_PREFIX}{run_id}", recipe.to_json())
    finally:
        proj.close()
        lib.close()
    return recipe.to_dict()


# ---- "check it at full size" (the loupe) -----------------------------------
#
# The live preview is a ≤1500 px strided decimation of what may be a 150 MP
# mosaic, and four editor controls carry an advisory saying so: deconvolution
# understates, sharpening understates, star reduction differs, hot-pixel removal
# is skipped entirely. Every one of those is honest, and every one leaves a
# beginner with a slider they cannot set by eye. They are all the *same*
# limitation, and all of them vanish at ``proxy_scale == 1``.
#
# So: render one small window of the picture at full resolution, through the same
# recipe, and show it. What makes that honest rather than a second lie is the two
# channels shipped in v0.328.2 and v0.328.6 — the ops that measure the *whole*
# image (stretch, auto contrast, colour calibration, background neutralize, and
# the star mask the two ``stars.*`` ops gate on) are handed the fits the
# whole-image render made, and the ops that fit a *sky model* (the three
# ``background.*`` passes) have the field they subtracted replayed onto the window
# instead of re-fitted there. Without those a window of a bright core would come
# back stretched and flattened differently from the picture it was cut out of, and
# the beginner would be tuning sharpening through the wrong tone curve.
#
# The star mask joined that list late and the gap is worth remembering: "star
# reduction differs" is one of the four advisories above, so the window was the
# only place the reader was told to judge it — and it was building the mask from
# the 512 px window's own brightest pixel. Measured, a star-poor window's
# reference came back 27x low. Anything added to the editor that measures the
# whole array belongs in ``EditContext.fit`` before it reaches this control.
#
# And where it genuinely cannot go there — the measurement happens inside skimage,
# or in a stack hot-path module — the op declares
# :attr:`~seestack.edit.registry.OpSpec.window_unfaithful` and this control *says
# so*, by name, in :func:`_loupe_unvouched_labels`. Three ops do, and two of them
# are the subject of two of the four advisories above, which all send the reader
# here "at the threshold you've set" — so for those two the window is still being
# cited as the authority for an op it re-measures, and naming them is the half of
# the fix that changes nothing about what the editor renders.
#
# It was four ops and three advisories until v0.493.9, and the one that left is
# the reason to re-check the other three rather than quote this comment: the
# percentile span both restoration ops normalise by turned out to be carryable
# after all, which made "deconvolution understates on the proxy" — an advisory
# that exists to send the reader *here* — answerable here for the first time.

#: How big a full-resolution window the loupe reads, in source pixels. Small on
#: purpose: it is one modest render on the request path, affordable on the owner's
#: largest canvas precisely because it does not scale with the canvas.
LOUPE_SIZE_PX = 512
LOUPE_MAX_SIZE_PX = 1024


def _loupe_geometry_problem(rec: Recipe) -> str | None:
    """Why this recipe's preview can't be mapped back to source pixels, or ``None``.

    Three distinct refusals, and all are refusals rather than guesses:

    * **A rotation.** ``preview_crop_of_recipe`` returns ``UNKNOWN`` for an enabled
      ``geometry.rotate`` with a real angle — the render simply isn't a crop of the
      canvas any more, so where the user clicked is not answerable.
    * **A geometry op *before* an additive background pass.** The replayed sky
      field remembers where it was measured in source coordinates; a crop or resize
      upstream of the pass moves that origin, and the field would land in the wrong
      place. Auto puts its ``geometry.crop`` last, after every tone and detail op,
      so the ordinary path is unaffected — this only fires on a hand-built recipe
      that reorders them.

      **A geometry op that is at its own defaults moves nothing, and is not one of
      these.** All three default to a no-op (a whole-frame rectangle, 0°, scale
      1.0), so a Crop, Rotate or Resize added from the Add menu and not yet aimed
      — or a crop dragged back out to the full frame — left this refusing the
      priority-1 control while naming a crop or resize the recipe did not have.
      :func:`~seestack.edit.ops.geometry.reshapes_frame` is the question, and it is
      deliberately conservative: only a *certain* no-op changes the answer.
    * **A Resize ahead of any other op.** The window renders at 1:1 with geometry
      off, so whatever runs after a real ``geometry.resize`` on the export —
      Auto's sharpen above all — would be shown at the wrong pixel scale.
    """
    from seestack.edit.ops.geometry import reshapes_frame
    from seestack.previewcrop import UNKNOWN

    if preview_crop_of_recipe(rec) is UNKNOWN:
        return ("This picture is rotated, so we can't tell which part of the "
                "original frame you're looking at. Turn the rotation off to check "
                "it at full size.")
    seen_geometry = False
    seen_resize = False
    for op in rec.ops:
        if not op.enabled:
            continue
        if op.id.startswith("geometry."):
            reshapes = reshapes_frame(op.id, op.params)
            seen_geometry = seen_geometry or reshapes
            seen_resize = seen_resize or (reshapes and op.id == "geometry.resize")
        elif seen_geometry and (spec := get_op(op.id)) is not None and spec.additive_field:
            return ("This recipe crops or resizes before its background pass, so "
                    "the full-size view can't line up with the preview. Move the "
                    "crop after the background steps to check it at full size.")
        elif seen_resize:
            # The window is rendered with geometry off, at 1:1 — but the export
            # runs every op after a Resize on the *resized* grid, so a sharpen
            # radius, a star-reduction footprint or a denoise extent lands
            # 1/scale wider (or narrower) there than here. Which ops read their
            # pixel sizes from the render is not something this can list
            # honestly, so any op after the Resize declines; the editor's Add
            # menu puts a Resize last, where nothing follows it.
            return ("This recipe resizes the picture before some of its steps, so "
                    "the full-size view would show them at a different scale than "
                    "your export. Move the Resize to the end of the list to check "
                    "it at full size.")
    return None


def _loupe_unvouched_labels(rec: Recipe) -> list[str]:
    """The enabled ops in ``rec`` whose window render is not the picture's, by
    label, in recipe order.

    One list, read off each op's own
    :attr:`~seestack.edit.registry.OpSpec.window_unfaithful` declaration rather
    than written out here, because a prose copy of "which ops measure the whole
    image" is exactly what was wrong for the whole life of this control
    (v0.493.5). The labels are the registry's own, so the sentence the editor
    builds cannot come to call a control something the control is not called.

    Deduped: the Add menu has no duplicate guard, and a name said twice in one
    sentence reads like a mistake rather than like two ops.
    """
    out: list[str] = []
    for op in rec.ops:
        if not op.enabled:
            continue
        spec = get_op(op.id)
        if spec is not None and spec.window_unfaithful and spec.label not in out:
            out.append(spec.label)
    return out


def _loupe_window(full_h: int, full_w: int, rec: Recipe,
                  fx: float, fy: float, size: int) -> tuple[int, int, int, int]:
    """The source rectangle ``(y0, x0, h, w)`` behind a click on the preview.

    ``fx``/``fy`` are fractions of the *rendered* preview, which is the only thing
    the browser can honestly report — it does not know the canvas size and the
    preview may have been cropped. They are mapped through the recipe's own
    composed crop (``geometry.resize`` is a uniform rescale, so fractions survive
    it untouched) and then clamped so the window is always wholly inside the
    canvas, and never larger than it.
    """
    # A query-param float can be ``nan``, which survives the clamp below (every
    # comparison with it is false) and reached ``int(round(nan))`` as a 500. It
    # names no place on the picture, so it takes the documented default, the
    # centre. (``±inf`` already clamps to an edge.)
    fx = 0.5 if math.isnan(fx) else fx
    fy = 0.5 if math.isnan(fy) else fy
    x0f, y0f, x1f, y1f = _preview_extent(rec)
    sx = x0f + min(max(fx, 0.0), 1.0) * (x1f - x0f)
    sy = y0f + min(max(fy, 0.0), 1.0) * (y1f - y0f)

    w = min(size, full_w)
    h = min(size, full_h)
    x0 = int(round(sx * full_w - w / 2.0))
    y0 = int(round(sy * full_h - h / 2.0))
    x0 = min(max(x0, 0), full_w - w)
    y0 = min(max(y0, 0), full_h - h)
    return y0, x0, h, w


def _preview_extent(rec: Recipe) -> tuple[float, float, float, float]:
    """What the rendered preview covers, as ``(x0, y0, x1, y1)`` fractions of the
    canvas — the recipe's own composed crop, or the whole thing when there is
    none. One definition, because two things read it: the click has to be mapped
    *through* it, and the window has to be reported back *relative to* it."""
    crop = preview_crop_of_recipe(rec)
    return (0.0, 0.0, 1.0, 1.0) if crop is None else crop.as_tuple()


def _window_on_preview(y0: int, x0: int, h: int, w: int,
                       full_h: int, full_w: int, rec: Recipe) -> dict:
    """Where the window sits **on the rendered preview**, as 0..1 fractions of it.

    The rest of ``X-Loupe-Window`` is in full-canvas pixels, which is the right
    frame for "which part of my picture is this?" and the wrong one for drawing a
    marker on the preview: with a crop those are different coordinate systems, and
    the only other way for the caller to reconcile them is to re-derive
    :func:`_preview_extent` in the browser — a second copy of this mapping, which
    is how the two would eventually disagree.

    Deliberately **not clamped to 0..1**. The window is clamped inside the canvas,
    not inside the crop, so at the very edge of a cropped preview it genuinely
    does hang over the side; saying so lets the caller draw it clipped, which is
    the truth, rather than sliding it inward, which is not.
    """
    x0f, y0f, x1f, y1f = _preview_extent(rec)
    span_w = (x1f - x0f) * full_w
    span_h = (y1f - y0f) * full_h
    if not (span_w > 0 and span_h > 0):  # a degenerate crop: say nothing
        return {}
    return {
        "preview_x": round((x0 - x0f * full_w) / span_w, 6),
        "preview_y": round((y0 - y0f * full_h) / span_h, 6),
        "preview_width": round(w / span_w, 6),
        "preview_height": round(h / span_h, 6),
    }


def _without_geometry(rec: Recipe) -> Recipe:
    """``rec`` with its geometry ops disabled, for rendering a window.

    The window is *already* the region the crop selects — running the crop again
    would cut a crop out of a crop, and a resize would shrink the very pixels the
    loupe exists to show at 1:1. Everything else runs exactly as it does on the
    preview.
    """
    from dataclasses import replace

    return replace(rec, ops=[
        replace(op, enabled=False) if op.id.startswith("geometry.") else op
        for op in rec.ops
    ])


def _render_loupe_png(project_dir: Path, run, rec: Recipe,
                      fx: float, fy: float, size: int) -> tuple[bytes, dict]:
    """The full-resolution window as PNG bytes, plus what it shows."""
    import io

    from PIL import Image

    from seestack.edit.proxy import read_window_rgb, source_shape

    shape = source_shape(run.fits_path)
    if shape is None:
        raise HTTPException(status_code=404, detail="This run has no image file to read.")
    full_h, full_w = shape

    # 1. The whole picture, exactly as the live preview renders it — this is the
    #    render whose measurements the window must borrow, so it has to be the
    #    same one, geometry ops and all.
    proxy, scale = get_proxy(project_dir, run.id, run.fits_path)
    whole = EditContext(proxy_scale=scale, is_proxy=True, wcs=None,
                        coverage=_proxy_coverage(run.fits_path, scale),
                        frame_coverage=_proxy_frame_coverage(run.fits_path, scale),
                        already_display=_run_display_space(run),
                        capture_fields=True)
    apply_recipe(proxy, rec, whole, for_preview=True)

    # 2. The window, at 1:1, with those measurements frozen onto it.
    y0, x0, h, w = _loupe_window(full_h, full_w, rec, fx, fy, size)
    window = read_window_rgb(run.fits_path, y0, x0, h, w)
    ctx = EditContext(proxy_scale=1.0, is_proxy=False, wcs=None,
                      already_display=_run_display_space(run),
                      source_origin=(float(y0), float(x0)),
                      frozen_fits=whole.fitted, frozen_deltas=whole.field_deltas)
    out = apply_recipe(window, _without_geometry(rec), ctx)

    u8 = pack_unit(np.clip(np.nan_to_num(out), 0.0, 1.0))
    buf = io.BytesIO()
    Image.fromarray(u8, mode="RGB").save(buf, format="PNG")
    return buf.getvalue(), {"x": x0, "y": y0, "width": w, "height": h,
                            "canvas_width": full_w, "canvas_height": full_h,
                            "proxy_scale": round(float(scale), 3),
                            **_window_on_preview(y0, x0, h, w, full_h, full_w, rec)}


class LoupeInfoOut(BaseModel):
    """Whether a full-size check is available here, and what it would show.

    ``available`` is ``False`` with a plain-language ``reason`` when the recipe's
    geometry makes the mapping unanswerable, and when the preview is already 1:1
    — on a small stack the proxy *is* the picture, so there is nothing to check.

    ``fixable`` separates those two, because only one of them is worth a line on
    screen. "Your picture is already shown whole" takes the control away and
    leaves nothing behind it: the four preview advisories the check answers are
    all gated on a decimated proxy, so at 1:1 none of them is speaking either.
    A *geometry* refusal takes it away while they carry on speaking — the reader
    is told sharpening previews weaker than it exports and that the way to judge
    it is at full size, and the way to judge it at full size has silently gone.
    The sentence here names the op to move; ``fixable`` is what lets the editor
    show it there without putting an explanation on every small stack.
    """

    available: bool
    reason: str | None = None
    #: True only for a refusal the *user* can undo (a rotation, or a geometry op
    #: ahead of a background pass). False for the two nothing can be done about:
    #: a picture the preview already shows whole, and a run with no image file.
    fixable: bool = False
    #: The labels of this recipe's enabled ops whose window render is *not* the
    #: picture's — see :func:`_loupe_unvouched_labels`. Empty for a recipe with
    #: none, which is Auto's own until a detail op is added, so the honest caveat
    #: costs the quiet case nothing. Additive: an older frontend ignores it and
    #: stays exactly as silent as it was.
    unvouched_ops: list[str] = []
    proxy_scale: float = 1.0
    size_px: int = LOUPE_SIZE_PX
    canvas_width: int | None = None
    canvas_height: int | None = None


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/loupe-info",
            response_model=LoupeInfoOut)
async def loupe_info(safe: str, run_id: int, request: Request,
                     recipe: str | None = None) -> LoupeInfoOut:
    """Whether "check it at full size" can answer for this run and recipe.

    Cheap: a header read and a look at the recipe — no pixels. The editor asks
    before it offers the control, so a beginner is never given a button that
    explains itself only after being pressed.
    """
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)

    def work() -> LoupeInfoOut:
        from seestack.edit.proxy import source_shape

        shape = source_shape(run.fits_path)
        if shape is None:
            return LoupeInfoOut(available=False,
                                reason="This run has no image file to read.")
        _proxy, scale = get_proxy(project_dir, run.id, run.fits_path)
        if scale <= 1.0:
            return LoupeInfoOut(
                available=False, proxy_scale=float(scale),
                canvas_height=shape[0], canvas_width=shape[1],
                reason="This picture is small enough that the preview already "
                       "shows every pixel — what you see is what you'll get.")
        problem = _loupe_geometry_problem(rec)
        return LoupeInfoOut(available=problem is None, reason=problem,
                            fixable=problem is not None,
                            proxy_scale=float(scale),
                            canvas_height=shape[0], canvas_width=shape[1],
                            unvouched_ops=_loupe_unvouched_labels(rec))

    return await run_in_threadpool(work)


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/loupe")
async def edit_loupe(safe: str, run_id: int, request: Request,
                     recipe: str | None = None,
                     fx: float = 0.5, fy: float = 0.5,
                     size: int = LOUPE_SIZE_PX) -> Response:
    """A ``size × size`` window of the picture at **full resolution**, through the
    current recipe — the answer to "is that sharpening actually doing what I
    think?", which the decimated preview cannot give.

    ``fx``/``fy`` are fractions of the rendered preview (0..1); they default to its
    centre. The window's source rectangle comes back in ``X-Loupe-Window`` so the
    caller can say *where* in the picture it is looking — in full-canvas pixels
    (``x``/``y``/``width``/``height``) for the sentence, and as fractions of the
    rendered preview (``preview_*``) for the marker drawn on it.
    """
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    problem = _loupe_geometry_problem(rec)
    if problem is not None:
        raise HTTPException(status_code=409, detail=problem)
    size = max(64, min(int(size), LOUPE_MAX_SIZE_PX))
    png, where = await run_in_threadpool(
        _render_loupe_png, project_dir, run, rec, fx, fy, size)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store",
                             "X-Loupe-Window": json.dumps(where)})


# ---- live preview + histogram ---------------------------------------------

@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/preview")
async def edit_preview(safe: str, run_id: int, request: Request,
                       recipe: str | None = None) -> Response:
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    png = await run_in_threadpool(_render_png, project_dir, run, rec)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/histogram")
async def edit_histogram(safe: str, run_id: int, request: Request,
                         recipe: str | None = None) -> dict:
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe)
    # Read outside `work()` so the measurement below stays a pure function of the
    # rendered pixels plus this one string (and so the DB handle isn't held open
    # across the render).
    nebula_class = _target_nebula_class(request, safe)

    def work() -> dict:
        rgb, scale = get_proxy(project_dir, run.id, run.fits_path)
        # Flag a stack whose proxy has no finite pixels (failed solve/stack), so
        # the UI can say "no image data" instead of showing a mystery black frame.
        empty = not bool(np.isfinite(rgb).any())
        # Same context — and the same carried-forward measurements — as the PNG
        # preview beside it: the two endpoints fire together on every change and
        # run the identical recipe over the identical proxy, so whichever lands
        # second re-uses what the first measured instead of re-solving it.
        errors: list[str] = []
        out, ctx = _render_preview_array(project_dir, run, rec, rgb, scale,
                                         errors=errors)
        hist = compute_histogram(out)
        hist["empty"] = empty
        hist["errors"] = errors  # ops that failed (surfaced near the preview)
        # Robust per-channel sky-background medians + a plain colour-cast verdict
        # over the *finished* display image, so a beginner can see whether their
        # sky background actually ended up neutral (and, later, one-click fix it).
        # Read-only measurement; the editor shows a dimmed "Sky background:
        # neutral ✓ / slight green cast" line from these fields. Absent-safe: old
        # clients ignore the extra key.
        hist["sky_cast"] = measure_sky_cast(out)
        # "Does my colour look right?" — the same display image, measured on the
        # *object* population instead of the sky, compared against what this
        # object's family actually looks like. Deliberately absent far more often
        # than present: only a catalog-identified emission or reflection nebula
        # whose measured colour is clearly right (or clearly wrong) says anything
        # at all. Read-only; absent-safe for old clients.
        note = colour_expectation(nebula_class, measure_object_colour(out))
        hist["colour_check"] = (
            None if note is None
            else {"ok": note.ok, "family": note.family,
                  "expected": note.expected, "text": note.text}
        )
        # Whether this run is already in display space (an editor export re-opened
        # for editing), so no default stretch is applied. The one-click "Neutralize
        # background" fix only lands in display space — where the cast is measured —
        # when an explicit stretch is enabled OR the run is already display-space;
        # the editor uses this (plus its own knowledge of enabled stretch ops) to
        # only offer the fix when it will actually work. Read-only; absent-safe.
        hist["already_display"] = bool(ctx.already_display)
        # Surface the proxy geometry so the editor can tell the user the live
        # preview is downscaled (a ≤1500 px proxy of what may be a 150 MP mosaic),
        # which sets expectations for why fine detail reads differently than the
        # full-res export. proxy_scale = full_width / proxy_width (>=1). These are
        # the *raw* proxy dims (before the recipe), so the "downscaled ×N" caption
        # keeps describing the true decimation of the source.
        h, w = rgb.shape[:2]
        hist["proxy_scale"] = round(float(scale), 3)
        hist["proxy_width"] = int(w)
        hist["proxy_height"] = int(h)
        # The dims of the *rendered* preview (after the recipe's geometry ops —
        # crop/rotate/resize — reshape the frame). The preview PNG has this shape,
        # so the editor must size its image box from these (not the raw proxy dims)
        # or a cropped preview gets letterboxed inside the un-cropped aspect and
        # every percentage overlay (Split divider, trim rectangle) mis-aligns.
        # Equal to proxy_width/height when the recipe has no reshaping geometry op.
        oh, ow = out.shape[:2]
        hist["render_width"] = int(ow)
        hist["render_height"] = int(oh)
        # Whether this run is a mosaic (union canvas). The "Coverage leveling" op,
        # the trim/coverage-overlay tools and the mosaic banner are only meaningful
        # on a mosaic; on a single-field stack they're a deliberate no-op. Uses the
        # stacker's persisted verdict (or the already-loaded coverage distribution
        # for legacy runs) — not coverage_max>min, which is ~always true.
        hist["is_mosaic"] = _run_is_mosaic(run, ctx.coverage)
        # A deconvolution op's live preview understates the full-res export when
        # the proxy is decimated enough that its PSF collapses to the floor (a
        # near-no-op kernel) — a fundamental limit of the sub-pixel blur on the
        # decimated grid. Flag it so the editor can honestly caption that the
        # preview shows less deconvolution than the export applies, instead of
        # silently misleading. Only enabled deconv ops count.
        hist["deconv_preview_understates"] = any(
            op.enabled and op.id == "detail.deconvolve"
            and deconv_understates_on_proxy(
                float(op.params.get("psf_sigma", 1.5)), float(scale))
            for op in rec.ops
        )
        # A sharpen op's live preview understates the full-res export for the same
        # reason as deconvolution: its radius is a full-res pixel measure, and once
        # proxy_scale shrinks it below ~0.6 proxy pixels the unsharp mask's
        # Gaussian goes sub-pixel and collapses towards the identity. Auto's own
        # 1.5 px radius on a step-4 mosaic proxy shows about a fifth of what the
        # export applies, with no advisory until now. Only enabled sharpen ops
        # count.
        hist["sharpen_preview_understates"] = any(
            op.enabled and op.id == "detail.sharpen"
            and sharpen_understates_on_proxy(
                float(op.params.get("radius", 2.0)), float(scale))
            for op in rec.ops
        )
        # Noise reduction's *bilateral* method leaves visibly more grain in the
        # preview than in the export: the proxy carries the full-res grain at full
        # amplitude (a stride is not an average) while the physically-matched
        # window reaches far fewer samples to average it with. Measured at up to
        # 2x the export's remaining grain at the strengths and mosaic proxy steps
        # this owner reaches. The danger is the direction — someone who cannot see
        # the smoothing pushes the strength up and over-smooths what they save —
        # so say it rather than let the two diverge silently. Wavelet (the
        # default) and TV agree with their export to within 3 % and are never
        # flagged. Only enabled denoise ops count.
        hist["denoise_preview_understates"] = any(
            op.enabled and op.id == "detail.denoise"
            and denoise_understates_on_proxy(
                str(op.params.get("method", "wavelet")),
                float(op.params.get("strength", 0.5)), float(scale))
            for op in rec.ops
        )
        # Hot-pixel removal is skipped entirely on a decimated preview proxy: a
        # strided proxy turns a real star into a single isolated pixel, which is
        # exactly the signature of the defect the op removes, so running it on the
        # preview ate the user's stars while the export touched none. The preview
        # now leaves the image alone and says so; the export still cleans it.
        # Only enabled hot-pixel ops count.
        hist["hot_pixels_preview_skipped"] = any(
            op.enabled and op.id == "detail.hot_pixels"
            and hot_pixels_skipped_on_proxy(float(scale))
            for op in rec.ops
        )
        # A star-reduction op's live preview doesn't apply the export's strength on
        # a decimated proxy: the erosion footprint rounds and clamps to whole proxy
        # pixels, and decimation eats the stars themselves. Measured across star
        # sizes and proxy steps the preview lands anywhere from 0.63x to 1.58x the
        # export, with no rule separating the directions — so this flags the fact,
        # and the caption names no direction (it used to, and was wrong on the
        # default size). Only enabled star-reduce ops count. The JSON key keeps its
        # original name so an older frontend keeps reading it.
        hist["star_reduce_preview_overstates"] = any(
            op.enabled and op.id == "stars.reduce"
            and star_reduce_differs_on_proxy(
                float(op.params.get("size", 2)), float(scale))
            for op in rec.ops
        )
        # Which colour-calibration (white-balance) path actually ran on this
        # live preview, if the recipe has an enabled colour-cal op (the one-click
        # Auto recipe does). The op records its outcome into ``ctx.op_notes``
        # during the render above (mode used, star count, and a note that flags a
        # clamped channel); surface it so the interactive editor can tell the user
        # whether their picture was really white-balanced — the same read-out the
        # autonomous auto-edit stamps onto the History Info panel (v0.107.10),
        # here for the in-editor Auto too. Read-only; absent when no colour-cal op
        # ran (old clients ignore the extra key). On the decimated proxy Gaia
        # falls back to gray-star, so ``mode_used`` here reflects the preview.
        # A recipe may carry the op twice (the Add menu has no duplicate guard),
        # so ``merge_color_cal`` reports the *last* balance — the one the picture
        # ends up with — while ORing the ``proxy_fallback`` parity flag across
        # every instance, the same rule the star-reduce warning above already
        # applies across every ``stars.reduce`` op. Unchanged on the single-op
        # recipe every surface actually renders.
        hist["color_cal"] = merge_color_cal(ctx.notes_for(COLOR_CAL_OP))
        return hist

    return await run_in_threadpool(work)


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/star-mask")
async def edit_star_mask(safe: str, run_id: int, request: Request,
                         size_px: float = 4.0, grow: float = 0.5,
                         recipe: str | None = None, uid: str | None = None) -> Response:
    """Grayscale preview of the star mask (~white on stars, black elsewhere) that
    drives the star-reduce / boost-nebula ops. `size_px` matches the ops' star
    size (reduce uses 2× its `size`; boost-nebula uses `size` directly).

    `recipe`/`uid` (the current edit recipe and the selected star op) make the
    overlay reflect the *display-space* image the op actually gates on — the ops
    run post-stretch, so masking the raw linear proxy badly under-counts faint
    stars. Omitting them falls back to the linear proxy (old-client behaviour)."""
    size_px = max(0.5, min(50.0, size_px))
    grow = max(0.0, min(3.0, grow))
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe) if recipe else None
    png = await run_in_threadpool(_render_star_mask_png, project_dir, run,
                                  size_px, grow, rec, uid)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/coverage-map")
async def edit_coverage_map(safe: str, run_id: int, request: Request,
                            recipe: str | None = None) -> Response:
    """Viridis-coloured heatmap of the run's frame-coverage map (yellow = most
    frames overlap, dark blue = uncovered), so a user can *see* the ragged,
    low-coverage mosaic edges the "Trim border" / "Coverage leveling" tools
    address. 404 when the run has no coverage sibling (a single-field image).

    When ``recipe`` is passed, its enabled geometry ops (crop/rotate/resize) are
    applied to the coverage map so the overlay tracks the reshaped preview; older
    clients omit it and get the raw full-frame coverage."""
    project_dir, run = _run_info(request, safe, run_id)
    rec = _decode_recipe_query(request, safe, run_id, recipe) if recipe else None
    png = await run_in_threadpool(_render_coverage_png, project_dir, run, rec)
    if png is None:
        raise HTTPException(status_code=404, detail="No coverage map for this run")
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


async def _auto_crop_pref(request: Request) -> bool:
    """Whether this Auto request should trim the ragged border. The library-wide
    ``auto_crop_border`` setting is the default; an optional ``{"auto_crop": bool}``
    request body overrides it for this call alone, so the editor can offer a
    per-run switch without writing to config. A body-less POST (what every older
    frontend sends) reads as "use the setting", so the endpoint stays
    backward-compatible."""
    default = bool(deps.get_settings(request).auto_crop_border)
    try:
        raw = await request.body()
    except Exception:  # noqa: BLE001 — a preference must never sink Auto
        return default
    if not raw:
        return default
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        return default
    if isinstance(body, dict) and isinstance(body.get("auto_crop"), bool):
        return bool(body["auto_crop"])
    return default


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/auto")
async def auto_process(safe: str, run_id: int, request: Request) -> dict:
    project_dir, run = _run_info(request, safe, run_id)
    auto_crop = await _auto_crop_pref(request)
    look = auto_look_for(deps.get_settings(request))
    # The target's median star FWHM sizes the auto sharpen radius to the data
    # (same conversion as the sharpen-from-stars button), not a fixed guess.
    lib, proj = deps.open_target_project(request, safe)
    try:
        median_fwhm = proj.median_fwhm()
        runs = list(proj.iter_stack_runs())
        # The library-wide Adaptive-Auto taste profile (neutral if unset) shifts
        # Auto's data-driven values toward the owner's taste. Read here while the
        # library is open; neutral ⇒ today's Auto unchanged.
        prefs = _read_auto_preferences(lib)
        # Which taste bucket that profile is read from must agree with the bucket
        # a tap on this picture is filed in (:func:`classify_run_measured`).
        catalog_family = target_catalog_family(lib.find_target(safe))
    finally:
        proj.close()
        lib.close()

    def work() -> dict:
        # Shared with the "Process target" auto-edit chain: a mosaic stack gets a
        # coverage-leveling pass (and a border trim when meaningful) prepended; a
        # single-field stack is unchanged. Uses the stacker's authoritative
        # is_mosaic verdict, never the old coverage_max>min heuristic.
        return build_auto_recipe_for_run(
            project_dir, run, median_fwhm, prefs=prefs,
            auto_crop=auto_crop, runs=runs,
            catalog_family=catalog_family, look=look).to_dict()

    return await run_in_threadpool(work)


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/auto-analysis")
async def auto_analysis(safe: str, run_id: int, request: Request) -> dict:
    """The *measured cues* Auto read from this run's own data — sky level,
    background noise, median star size, and mosaic trim — so the editor can tell
    the user *why* Auto chose the steps it did ("tuned to your ~0.10 sky and
    4.7 px stars"), not just which ops ran. Additive sibling of ``…/editor/auto``;
    it never persists anything and leaves the Recipe response shape untouched."""
    project_dir, run = _run_info(request, safe, run_id)
    auto_crop = await _auto_crop_pref(request)
    lib, proj = deps.open_target_project(request, safe)
    try:
        median_fwhm = proj.median_fwhm()
        runs = list(proj.iter_stack_runs())
    finally:
        proj.close()
        lib.close()

    def work() -> dict:
        return build_auto_analysis_for_run(project_dir, run, median_fwhm,
                                           auto_crop=auto_crop, runs=runs)

    return await run_in_threadpool(work)


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/preset-suggestion")
async def preset_suggestion(safe: str, run_id: int, request: Request) -> dict:
    """Suggest a starting *preset* from the run's own content — "this looks like a
    star cluster / nebula / galaxy — try the matching preset?". A read-only hint the
    editor offers alongside Auto-process; it classifies the proxy coarsely and returns
    ``preset_id=None`` when nothing is clearly one archetype (the general Auto recipe
    stays the safe fallback). Additive sibling of ``…/editor/auto``; it never persists
    anything and doesn't change what Auto emits."""
    project_dir, run = _run_info(request, safe, run_id)
    # The same question the taste bucket asks, through the same helper: on a
    # mosaic the chip classifies the rectangle the border trim keeps rather than
    # the ragged fringe beside it, and — unlike Auto's own cues — it does that
    # whatever the border-trim preference says, because "this looks like a star
    # cluster" is a claim about the object (see `classify_run_measured`). The
    # request's optional `auto_crop` field therefore no longer changes the answer;
    # it stays accepted, because an older frontend still sends one and dropping a
    # request field would be an API break (§9).

    # A pixel verdict the catalogue contradicts — a small galaxy on the S30's
    # wide field reads as a star cluster — is no suggestion at all
    # (`presets.reconcile_with_catalog`).
    catalog_family = _target_catalog_family(request, safe)

    def work() -> dict:
        return build_preset_suggestion_for_run(project_dir, run, catalog_family)

    return await run_in_threadpool(work)


# ---- export + batch (jobs) -------------------------------------------------

class ExportRequest(BaseModel):
    # Omit ``recipe`` to export the run's own *saved* recipe — the "finish the
    # edit I already saved" path used by the Target page, so a user who pressed
    # Save and closed the editor doesn't have to reopen it just to press Export.
    # The editor itself always sends the live recipe, so its behaviour is
    # unchanged.
    recipe: dict | None = None
    output_name: str | None = None
    tiff_mode: str = "linear"


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/export")
def export_run(safe: str, run_id: int, body: ExportRequest, request: Request) -> dict:
    from webapp import pipeline

    from seestack.edit.recipe import recipe_from_json

    recipe_dict = body.recipe
    if recipe_dict is None:
        lib, proj = deps.open_target_project(request, safe)
        try:
            raw = proj.get_meta(f"{RECIPE_META_PREFIX}{run_id}")
        finally:
            proj.close()
            lib.close()
        # Validated on load (stale ops dropped, params clamped), same as every
        # other read of a stored recipe — a hand-edited DB can't 500 the job.
        saved = recipe_from_json(raw)
        if not saved.ops:
            raise HTTPException(
                status_code=400,
                detail="This picture has no saved edit to export.")
        recipe_dict = saved.to_dict()

    settings = deps.get_settings(request)
    jm = deps.get_job_manager(request)
    job = pipeline.submit_editor_export(
        settings, jm, safe, run_id, recipe_dict,
        output_name=body.output_name, tiff_mode=body.tiff_mode,
    )
    return {"job_id": job.id}


class PngRequest(BaseModel):
    recipe: dict | None = None


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/export-png")
def export_png(safe: str, run_id: int, body: PngRequest, request: Request) -> dict:
    """Kick off a full-resolution PNG render of the recipe. Poll the job, then
    GET .../editor/png/{job_id} to download the result."""
    from webapp import pipeline

    settings = deps.get_settings(request)
    jm = deps.get_job_manager(request)
    job = pipeline.submit_editor_png(settings, jm, safe, run_id, body.recipe or {})
    return {"job_id": job.id}


#: The editor's downloads keep one file per button per run (a newer click
#: replaces the older file, and deleting the run removes them), so an old job's
#: download link can outlive its file — say so plainly rather than "not found".
_GONE = ("{what} is no longer on the server — a newer export of this picture "
         "replaced it, or its stack was deleted. Export it again.")


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/png/{job_id}")
def download_png(safe: str, run_id: int, job_id: str, request: Request) -> FileResponse:
    jm = deps.get_job_manager(request)
    job = jm.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job")
    if job.state != "done" or not job.result:
        raise HTTPException(status_code=409, detail=f"PNG not ready (job {job.state})")
    png_path = job.result.get("png_path")
    if not png_path or not Path(png_path).exists():
        raise HTTPException(status_code=404, detail=_GONE.format(what="This PNG"))
    filename = job.result.get("filename") or Path(png_path).name
    return FileResponse(png_path, media_type="image/png", filename=filename)


def _observer_lon(request: Request) -> float | None:
    """The longitude a share/print export dates its run's night by — the same
    :func:`~webapp.site_location.resolve_site_lon` answer the Nights card uses
    (Settings, else the frames' own ``SITELONG``). Resolved here because the job
    body has no request to reach the app's site cache; a library that won't open
    keeps the Settings value rather than failing the export."""
    from webapp.site_location import resolve_site_lon

    configured = deps.get_settings(request).site_lon
    try:
        lib = deps.open_library(request)
    except Exception:  # noqa: BLE001 — best-effort, the export must not 500 on it
        return configured
    try:
        return resolve_site_lon(request, lib, configured)
    finally:
        lib.close()


class ShareRequest(PngRequest):
    # Bake a tasteful acquisition footer (target, integration, date, gear) onto
    # the shared JPEG. Off by default so an existing share is byte-for-byte
    # unchanged unless the user opts in.
    nameplate: bool = False


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/share")
def export_share(safe: str, run_id: int, body: ShareRequest, request: Request) -> dict:
    """Kick off a social-ready JPEG render (long edge ≤ 2048 px) of the recipe.
    Poll the job, then GET .../editor/share/{job_id} to download it. The job
    result also carries a copy-friendly caption ``blurb``."""
    from webapp import pipeline

    settings = deps.get_settings(request)
    jm = deps.get_job_manager(request)
    job = pipeline.submit_editor_share(settings, jm, safe, run_id, body.recipe or {},
                                       nameplate=body.nameplate,
                                       site_lon=_observer_lon(request))
    return {"job_id": job.id}


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/share/{job_id}")
def download_share(safe: str, run_id: int, job_id: str, request: Request) -> FileResponse:
    jm = deps.get_job_manager(request)
    job = jm.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job")
    if job.state != "done" or not job.result:
        raise HTTPException(status_code=409, detail=f"Share image not ready (job {job.state})")
    jpeg_path = job.result.get("jpeg_path")
    if not jpeg_path or not Path(jpeg_path).exists():
        raise HTTPException(status_code=404, detail=_GONE.format(what="This share image"))
    filename = job.result.get("filename") or Path(jpeg_path).name
    return FileResponse(jpeg_path, media_type="image/jpeg", filename=filename)


class PrintRequest(PngRequest):
    # Which standard paper size to fit onto. Omitted (the beginner default) means
    # "the largest size this picture can fill sharply".
    size_name: str | None = None
    # Bake the acquisition footer on, exactly as the share export can.
    nameplate: bool = False


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/print-sizes")
def print_sizes(safe: str, run_id: int, request: Request,
                recipe: str | None = None) -> dict:
    """Which standard print sizes this picture can fill **sharply**, largest
    first, plus one plain-language line recommending the biggest.

    Sized from the run's own canvas, so it costs nothing (no render, no FITS
    read) and the menu can offer only sizes that will actually look good.

    ``recipe`` (optional, base64url JSON like the preview's) is the edit about
    to be printed: its crop / resize / rotate are replayed on the canvas *size*
    (:func:`seestack.edit.ops.geometry.edited_shape`, no pixels) so the menu is
    sized off the picture the export will actually render. Without it the
    stored uncropped canvas was sized instead, and on a mosaic Auto trims by
    itself that made the menu's own first choice one the export then refused as
    "would print soft". Omitted, the canvas is sized as before; the export
    still re-checks against the real rendered pixels either way.

    ``bigger`` (optional, ``None`` when there's nothing to reach for) is the
    motivating half: the next size up and what it would take — named as *pixels*,
    never as more exposure, because more subs make a picture cleaner rather than
    bigger. It is the one thing a picture too small to print at all can still be
    told, and that case is exactly where the size menu hides itself.

    That nudge names **Drizzle**, so it is handed this picture's per-pixel depth
    (:func:`webapp.derived_light.stacking_samples_per_pixel` — the row listing
    and one ``LIMIT 1`` frame row, no FITS read, so the endpoint stays as cheap
    as it promises). Without it the sentence recommended a re-stack the Stack
    form would then warn against on the very same picture, which on a mosaic is
    the common case rather than the edge one. The depth is measured against the
    canvas the subs were *spread over*, which on a finished export is the stack's
    and not the crop's — dividing by the crop would read a mosaic as several
    times deeper than it is, and recommend the drizzle it cannot support.
    """
    from seestack.printexport import bigger_print, print_advice, print_options
    from webapp.derived_light import stacking_samples_per_pixel
    from webapp.field_fulls import native_frame_shape

    lib, proj = deps.open_target_project(request, safe)
    try:
        # The siblings, not just this row: the picture being sized is very often
        # a finished export, whose canvas is the *cropped* one. Its pixel count
        # is the right answer for the paper sizes below (they are about pixels)
        # and the wrong divisor for its depth, which is the stack's — see
        # :func:`webapp.derived_light.stacking_field_fulls`.
        runs = list(proj.iter_stack_runs())
        frame_shape = native_frame_shape(proj)
    finally:
        proj.close()
        lib.close()
    run = next((r for r in runs if r.id == run_id), None)
    if run is None:
        raise HTTPException(status_code=404, detail="No such run")
    canvas_w, canvas_h = int(run.canvas_w or 0), int(run.canvas_h or 0)
    if recipe and canvas_w > 0 and canvas_h > 0:
        from seestack.edit.ops.geometry import edited_shape

        rec = _decode_recipe_query(request, safe, run_id, recipe)
        try:
            out_h, out_w = edited_shape(rec, (canvas_h, canvas_w))
        except (TypeError, ValueError, OverflowError):
            # A hand-edited geometry param that will not parse: size the stored
            # canvas as before; the export's own re-check is still the net.
            out_h = out_w = 0
        if out_h > 0 and out_w > 0:
            canvas_h, canvas_w = out_h, out_w
    options = print_options(canvas_w, canvas_h)
    bigger = bigger_print(
        canvas_w, canvas_h,
        samples_per_pixel=stacking_samples_per_pixel(
            run, {r.id: r for r in runs}, frame_shape),
    )
    return {
        "sizes": [{"name": o.name, "dpi": o.dpi, "label": o.label,
                   "width_in": o.width_in, "height_in": o.height_in}
                  for o in options],
        "advice": print_advice(options),
        "bigger": ({"name": bigger.name, "scale": bigger.scale,
                    "width_px": bigger.width_px, "height_px": bigger.height_px,
                    "text": bigger.text} if bigger is not None else None),
    }


@router.post("/api/targets/{safe}/stack-runs/{run_id}/editor/print")
def export_print(safe: str, run_id: int, body: PrintRequest, request: Request) -> dict:
    """Kick off a print-ready render (fitted to a paper size, DPI-tagged) of the
    recipe. Poll the job, then GET .../editor/print/{job_id} to download it."""
    from webapp import pipeline

    settings = deps.get_settings(request)
    jm = deps.get_job_manager(request)
    job = pipeline.submit_editor_print(settings, jm, safe, run_id, body.recipe or {},
                                       size_name=body.size_name,
                                       nameplate=body.nameplate,
                                       site_lon=(_observer_lon(request)
                                                 if body.nameplate else None))
    return {"job_id": job.id}


@router.get("/api/targets/{safe}/stack-runs/{run_id}/editor/print/{job_id}")
def download_print(safe: str, run_id: int, job_id: str, request: Request) -> FileResponse:
    jm = deps.get_job_manager(request)
    job = jm.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job")
    if job.state != "done" or not job.result:
        raise HTTPException(status_code=409, detail=f"Print not ready (job {job.state})")
    jpeg_path = job.result.get("jpeg_path")
    if not jpeg_path or not Path(jpeg_path).exists():
        raise HTTPException(status_code=404, detail=_GONE.format(what="This print"))
    filename = job.result.get("filename") or Path(jpeg_path).name
    return FileResponse(jpeg_path, media_type="image/jpeg", filename=filename)


class BatchRequest(BaseModel):
    items: list[dict]                 # [{"safe": ..., "run_id": ...}, ...]
    recipe: dict | None = None
    preset_id: str | None = None
    output_name: str | None = None
    tiff_mode: str = "linear"


@router.post("/api/editor/batch")
def batch_apply(body: BatchRequest, request: Request) -> dict:
    from webapp import pipeline

    if not body.items:
        raise HTTPException(status_code=400, detail="No items to process")
    recipe = body.recipe
    if recipe is None and body.preset_id:
        pr = presets_mod.preset_recipe(body.preset_id)
        if pr is None:
            # Not a built-in: the Gallery's "Apply preset to selected" menu lists
            # the user's own saved presets too ("My presets"), stored in the
            # library — looking only at the built-ins answered every one of them
            # with a 404.
            pr = _user_preset_recipe(request, body.preset_id)
        if pr is None:
            raise HTTPException(status_code=404, detail="Unknown preset")
        # A saved look's crop is fractions of another canvas — never batch-write it.
        recipe = _without_saved_crop(pr.to_dict())
    if recipe is None:
        raise HTTPException(status_code=400, detail="Provide a recipe or preset_id")

    settings = deps.get_settings(request)
    jm = deps.get_job_manager(request)
    job = pipeline.submit_editor_batch(
        settings, jm, body.items, recipe,
        output_name=body.output_name, tiff_mode=body.tiff_mode,
    )
    return {"job_id": job.id}
