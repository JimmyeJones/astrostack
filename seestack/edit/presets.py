"""Built-in object-type presets + the one-click Auto-process recipe.

A preset is a recipe fragment (ordered ops). Applying a preset replaces the working
recipe. User-saved presets live in library meta; these built-ins ship with the code.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from seestack.edit.recipe import OpInstance, Recipe, validate_ops
from seestack.edit.registry import snap_to_param

# Gaussian FWHM → σ. A good unsharp-mask radius is on the scale of the star's own
# blur (its Gaussian σ), so the median star FWHM is the natural data-driven
# default — the same conversion the editor's sharpen-from-stars button uses, and
# now landed on the same control's stops by the same helper, so the two surfaces
# cannot offer the owner two different radii for one measurement.
_FWHM_TO_SIGMA = 1.0 / (2.0 * math.sqrt(2.0 * math.log(2.0)))  # ≈ 0.4247


def _sharpen_radius_from_fwhm(median_fwhm: float | None) -> float:
    """Map a target's median star FWHM to an unsharp-mask radius (≈ the star's
    Gaussian σ), landed on the ``radius`` slider's own stops. Falls back to the
    op's 2.0 default when no FWHM is available.

    The three bounds this module used to keep "in step with the EditParam" by
    hand are gone — the declaration is read instead
    (:func:`~seestack.edit.registry.snap_to_param`). That was the last copy of a
    slider's range left in the repo after v0.493.11.
    """
    if median_fwhm is None or median_fwhm <= 0:
        return 2.0
    return float(snap_to_param("detail.sharpen", "radius",
                               median_fwhm * _FWHM_TO_SIGMA))


def _ops(*pairs: tuple[str, dict]) -> list[OpInstance]:
    return validate_ops([OpInstance(id=i, params=p) for i, p in pairs])


# Each: id -> {label, group, ops}
BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "galaxy_broadband": {
        "label": "Galaxy (broadband)", "group": "Built-in",
        "ops": _ops(
            ("background.final_gradient", {"mode": "per_channel"}),
            ("tone.color_calibrate", {"mode": "gray_star"}),
            ("tone.stretch", {"mode": "stf", "target_bg": 0.18}),
            ("tone.curves", {"points": [[0, 0], [0.25, 0.2], [0.75, 0.82], [1, 1]]}),
            ("tone.saturation", {"amount": 1.25}),
            ("detail.sharpen", {"amount": 0.6, "radius": 2.0}),
        ),
    },
    "nebula_broadband": {
        "label": "Nebula (broadband)", "group": "Built-in",
        "ops": _ops(
            ("background.final_gradient", {"mode": "luminance"}),
            ("tone.color_calibrate", {"mode": "gray_star"}),
            ("tone.stretch", {"mode": "stf", "target_bg": 0.22}),
            ("tone.scnr", {"amount": 0.8}),
            ("tone.saturation", {"amount": 1.35}),
        ),
    },
    "nebula_narrowband": {
        "label": "Nebula (narrowband)", "group": "Built-in",
        "ops": _ops(
            ("background.final_gradient", {"mode": "luminance"}),
            ("tone.stretch", {"mode": "stf", "target_bg": 0.25}),
            ("tone.scnr", {"amount": 0.6}),
            ("tone.curves", {"points": [[0, 0], [0.3, 0.28], [0.8, 0.86], [1, 1]]}),
            ("tone.saturation", {"amount": 1.15}),
        ),
    },
    "globular_cluster": {
        "label": "Star cluster", "group": "Built-in",
        "ops": _ops(
            ("background.subtract", {"mode": "per_channel"}),
            ("tone.color_calibrate", {"mode": "gray_star"}),
            ("tone.stretch", {"mode": "asinh", "stretch": 0.45, "black": 0.45}),
            ("stars.reduce", {"amount": 0.3, "size": 2}),
            ("tone.saturation", {"amount": 1.2}),
        ),
    },
}


def preset_recipe(preset_id: str) -> Recipe | None:
    p = BUILTIN_PRESETS.get(preset_id)
    if p is None:
        return None
    return Recipe(ops=[OpInstance(id=o.id, params=dict(o.params)) for o in p["ops"]])


#: The old ``sky_sigma`` was ``1.4826·MAD`` of the sky *levels* — i.e. the MAD of
#: the **lower half** of the sky's value distribution, which reads ``0.593·σ`` for
#: Gaussian noise rather than ``σ``. Every constant downstream of ``sky_sigma``
#: (``_NOISE_LO``/``_NOISE_HI``, the ``> 0.02`` "noisy" verdict, the ``× 6.0``
#: saturation term) was calibrated against that scale, so the local estimator that
#: replaced it is reported on the same scale via this factor. Pinned by
#: ``test_sky_sigma_matches_the_old_level_mad_on_pure_noise``: on structure-free
#: noise the two agree to within 2 % at every σ, so an ordinary single-field
#: stack's one-click Auto is unchanged.
_SKY_HALF_MAD_SCALE = 0.593


def _detrended_luminance(lum: np.ndarray) -> np.ndarray:
    """``lum`` with its smooth, frame-scale sky shape removed and its overall
    level left where it was — the plane the *sky level* is measured on.

    **Why the level needs this too.** v0.225.0 made the sky *noise*
    structure-blind (adjacent-pixel differences, not the MAD of the sky's levels)
    because a residual light-pollution gradient is structure, not grain. The sky
    *level* was left reading the whole-image normalized median, which a gradient
    moves bodily — and that number is what sets Auto's stretch target
    (``0.24 - sky*0.4`` in :func:`auto_recipe`). Measured on
    ``tests/test_auto_noise_measure.py``'s scene, adding a gradient took the
    reported sky from **0.024 to 0.153** and the stretch target from **0.230 to
    0.179**, finishing a picture whose sky was **23 % darker** — for a gradient
    ``background.final_gradient``, Auto's own *first* op, removes before
    ``tone.stretch`` ever sees the pixels. Detrending first makes it stable
    (0.024 at every gradient tested).

    **It corrects a measurement; it moves no threshold.** On a stack that has no
    gradient there is no shape to remove, so the number does not move: 0.0240 →
    0.0240 on that scene, and 0.00298 → 0.00298 on the bundled sample's real
    proxy. The largest pixel it changes there is 0.17 % of the image's own robust
    range, against 13.6 % on the tilted one.

    Uses the same :func:`~seestack.bg.sky_poly.fit_sky_poly` primitive the two
    background passes detrend with, so "the smooth shape light pollution has"
    means one thing across the app. Declines — returns ``lum`` unchanged —
    wherever that fit does (too little sky to fit, a non-finite surface), so an
    image it cannot measure is measured exactly as it is today.
    """
    from seestack.bg.sky_poly import fit_sky_poly

    finite = np.isfinite(lum)
    if not finite.any():
        return lum
    surface = fit_sky_poly(lum, finite)
    if surface is None or not np.all(np.isfinite(surface)):
        return lum
    # Subtract only the *shape*: keeping the surface's own median in place means
    # this changes how flat the plane is, never how bright it is — so the sky
    # level being measured is still this stack's sky level.
    return lum - (surface - np.float32(np.median(surface)))


#: A coverage value has to cover at least this share of the covered canvas before
#: :func:`_delevelled_luminance` will treat it as a **panel** whose step is worth
#: removing. A mosaic panel, and the overlap band between two of them, is a large
#: fraction of the canvas; the one-frame-deep slivers dithering leaves around a
#: canvas's own rim are far smaller, and their medians are read off a handful of
#: noisy pixels. Measured on the four-panel scene this is tested against, the
#: reported level is unmoved (0.0240) for every share from 0.002 to 0.05 — the
#: constant separates two populations that are far apart, it does not sit on a
#: cliff. It is a *share*, not a pixel count, so it means the same thing at every
#: proxy stride (the op next door has to scale its own floor by 1/step² for
#: exactly that reason).
_LEVEL_MIN_SHARE = 0.01

#: ...and never fewer pixels than this outright, whatever the canvas size, so a
#: level's "median" is a median rather than a coin toss. Matches the spirit of
#: ``coverage_leveling._MIN_STRIDED_PIXELS``, with more headroom because nothing
#: downstream rescues a level this pass measures badly.
_LEVEL_MIN_PIXELS = 64

#: How far above its own level's rough sky a pixel has to sit before it is treated
#: as *object* rather than sky when a level's own sky level is measured. Matches
#: ``level_by_coverage``'s ``object_sigma`` default, and exists for the same
#: reason: a panel that a nebula happens to fill has a median that is the
#: nebula's, and shifting the panel by it would subtract the object into the sky.
_LEVEL_OBJECT_SIGMA = 2.0

#: How many times the image's own **grain** a level's *retained* sample may be
#: spread over before that level is refused outright. Mirrors
#: ``coverage_leveling._RESCUE_MAX_SIGMA_RATIO``, and is the guard that keeps a
#: panel a nebula genuinely fills from having the nebula's own level subtracted
#: out of it: sky is flat, a region full of nebulosity is not.
#:
#: **It separates two populations, and the margins are 3.2x and 5.5x** — measured
#: on fixtures whose panel steps and coverage map describe the *same* mosaic, it
#: reads **0.89–0.95** where the canvas is sky carrying an object and **16.4–25.5**
#: where the canvas *is* the object, so 3.0 is in the gap rather than on either
#: edge. ``tests/test_auto_level_sigma_margin.py`` asserts both figures; this
#: comment used to record 0.24–0.36 and 5.1–12.5, which **neither reproduces**
#: and which implied ~8–12x of headroom above sky where there is 3.2x. That is the
#: number anyone tightening this constant would reason from, so it is asserted now
#: rather than written down (v0.493.10, and the same lesson as v0.493.9: a figure
#: inside an asserted claim is as unchecked as a list inside a prose one).
#:
#: **It is asked of the residual from the fitted sky surface, and that is what
#: makes it well posed** (v0.493.13). Asked of the raw plane it was not: a smooth
#: light-pollution ramp of only ~49 % of the sky pushed **every genuine sky
#: level** over 3.0 and the delevel declined outright, so Auto read a sky level
#: 2.08x the truth and the finished mosaic came out 7.1 % darker than the
#: identical single field — v0.409.0's own defect, switched back on by a
#: gradient. "Flat" is simply not a question you can ask of a plane that still
#: carries a gradient; with the smooth shape fitted out first (see
#: :func:`_delevelled_luminance`) the gradient no longer walks sky into the object
#: end at all — the ratio is flat across a factor of ten of ramp. **The sky end of
#: the separation is where it was (0.89-0.95 -> 0.90-0.98) and the object end came
#: down ~2.3x** (16.4-25.5 -> 6.4-11.3 on a canvas an object fills), because it is
#: measured against a residual now rather than against the object's own
#: unexplained profile. So the separation is ~3.5x rather than ~17x, which is a
#: smaller loss than it looks and is measured rather than argued: the step this
#: pass subtracts is a residual from the same surface, so levelling a canvas the
#: object fills no longer subtracts the object's own level, and every amplitude
#: that newly levels measures a *lower* error in what Auto emits than refusing it
#: did (``test_the_window_the_guard_reopened_is_harmless``).
_LEVEL_MAX_SIGMA_RATIO = 3.0

#: How many times :func:`_delevelled_luminance` re-fits the smooth sky surface
#: and the per-level steps against each other. One pass is not enough: a degree-2
#: surface fitted to a plane that still holds the panel staircase absorbs part of
#: it (**35-49 %** of a 0.012 step, measured), so the first step estimate is low,
#: and each pass hands the fit a flatter staircase and recovers more of it. It is
#: a geometric contraction, and the residual it leaves is measured in
#: ``tests/test_auto_delevel_joint_fit.py`` as the error in the ``target_bg`` Auto
#: actually emits: on a quiet 2x3 raster **0.0061 at one pass, 0.0030 at two,
#: 0.0019 at three, 0.0008 at six** against a 0.01-step control. Six is where every
#: geometry measured sits under a tenth of a slider step.
#:
#: **It is not free, and the number is this.** Each pass costs one
#: :func:`~seestack.bg.sky_poly.fit_sky_poly` plus one sigma-clipped median per
#: level, so on a 1500x1500 proxy carrying a gradient and real panel steps
#: ``auto_recipe`` measures **1433 ms -> 2522 ms** (three passes would be 2116 ms)
#: and the preset-suggestion endpoint's ``classify_target`` 1121 -> 2011 ms. That
#: is once per Auto analysis, not per render, and it buys removing an error of up
#: to two whole slider steps from 48 of 75 measured cases. **Most of that bill is
#: now back** (v0.493.15): all but the last round reads a strided plane, because
#: the steps are scalars and the surface is six coefficients and neither needs
#: every pixel — see :data:`_LEVEL_FIT_SAMPLE_CAP` for the stride, what it costs
#: the answer, and the shape of it that was measured and ruled out.
#:
#: The loop also stops early once nothing moves
#: (:data:`_LEVEL_FIT_SETTLED`): measured over five raster geometries, a canvas
#: whose panels are **already level** exits after 1-5 passes, while one with steps
#: to recover runs all six.
_LEVEL_FIT_PASSES = 6

#: The alternation stops once no level's step moved by more than this share of the
#: image's own grain — at which point another pass cannot change which levels the
#: guard keeps, nor move a step by anything the picture could show.
_LEVEL_FIT_SETTLED = 0.05

#: How many pixels the alternation above reads at a time, before the one round
#: whose surface is actually kept.
#:
#: **Everything a round produces is tiny** — the surface is six polynomial
#: coefficients and each step is one scalar — **and both halves are already
#: subsampling estimators**: :func:`~seestack.bg.sky_poly.fit_sky_poly` solves
#: over *per-tile medians* ("~600 samples instead of millions", its own
#: docstring) and :func:`~seestack.bg.coverage_leveling._robust_stats` strides
#: its own sample down to ``_STATS_SAMPLE_CAP``. Handing either of them every
#: pixel of a 1500x1500 proxy six times over buys nothing, so the rounds that
#: exist only to produce the *next* step estimate run on a strided copy of the
#: plane (:func:`_fit_stride`) and the last one runs at full size.
#:
#: The cap is the plane's total, so the smallest level this pass will measure
#: (:data:`_LEVEL_MIN_SHARE` of the canvas) still keeps thousands of samples, at
#: which point a sigma-clipped median's own error is a hundredth of the grain
#: against a settle threshold (:data:`_LEVEL_FIT_SETTLED`) of a twentieth of it.
#: A real mosaic proxy strides by 2-3 (``proxy.PROXY_STRIDE_PX`` is 1500).
#:
#: **Measured on the answer before the clock, and measured at the owner's own
#: proxy scale, because 180k pixels is below this cap and so cannot show what the
#: stride does at all** (the §1 rule arriving through the same door as in
#: v0.493.13-14: a fixture has to be big enough for the quantity being measured
#: to exist in it). On 21 scenes x three raster geometries at 1500x1500, where
#: production strides by 3, against the identical run with the cap raised out of
#: reach: the goal error moves by at most **0.00038** of ``target_bg`` — a
#: twenty-sixth of the control's own 0.01 step — against goal errors spanning
#: 0.00004-0.0097, the worst case is 0.00972 -> 0.01008, and the number of cases
#: whose emitted recipe differs from the identical single field's is **3 of 21
#: either way**, i.e. the stride moves no case across the line that matters.
#:
#: **And the cap is a floor doing work, not a round number.** Starved to a
#: *twelfth* of it (~20k samples, the stride forced onto this module's 300x600
#: test fixture), the same sweep moves the goal by up to **0.0060** and flips one
#: of 150 emitted recipes — the movement is concentrated where a level sits on
#: :data:`_LEVEL_MAX_SIGMA_RATIO`'s boundary, since a noisier surface moves the
#: residual the guard reads. Both figures are asserted in
#: ``tests/test_auto_delevel_joint_fit.py``.
#:
#: The clock, on a 1500x1500 proxy carrying a gradient and real panel steps:
#: ``_delevelled_luminance`` **1761 -> 1088 ms**, ``auto_recipe`` **2276 ->
#: 1546 ms** and ``classify_target`` **2312 -> 1573 ms**; the alternation itself,
#: timed against its alternatives in one process, **1821 -> 969 ms**.
_LEVEL_FIT_SAMPLE_CAP = 250_000


def _fit_stride(n_pixels: int) -> int:
    """Stride that brings ``n_pixels`` down to :data:`_LEVEL_FIT_SAMPLE_CAP`.

    Integer arithmetic rather than the square root of a ratio, so the strided
    plane is never *smaller* than the cap on a size where a float would land a
    hair low: 1 below the cap, 2 from 1 MP, 3 from 2.25 MP.
    """
    return max(1, math.isqrt(max(int(n_pixels), 1) // _LEVEL_FIT_SAMPLE_CAP))


def _delevelled_luminance(lum: np.ndarray,
                          coverage: np.ndarray | None) -> np.ndarray:
    """``lum`` with each *coverage level's* own step removed and the overall level
    left where it was — the mosaic half of the plane the sky level is measured on.

    **Why the level needs this too.** :func:`_detrended_luminance` takes out the
    smooth, frame-scale shape a light-pollution gradient has. A mosaic's per-panel
    offsets are not that shape — they are *steps* — so a degree-2 surface can only
    partly absorb them, and the level Auto sets its stretch target from still read
    **0.075** for a mosaic against **0.024** for the identical stack laid out as a
    single field (v0.409.0's own "not over-claimed" note). Same bug as the
    gradient, same reason it is a bug and not a trade-off: ``auto_recipe`` prepends
    ``background.level_coverage`` on every mosaic, so those steps are gone before
    ``tone.stretch`` sees a pixel — Auto was choosing the goal for one image by
    measuring another.

    So the steps are removed **the way the recipe removes them**: bin by the
    integer coverage value and shift each bin by its own robust sky median, which
    is what ``bg.coverage_leveling`` does (its ``rough_sky``), measured with that
    module's own :func:`~seestack.bg.coverage_leveling._robust_stats` so "a
    coverage level's own sky" means one thing across the app. It follows that this
    can only answer what the op itself answers: two panels that happen to share a
    frame count are one bin here exactly as they are one bin there.

    **A level's median is not a step on its own, and v0.493.13 is about that.** On
    a canvas carrying any smooth sky shape — light pollution, a flat residual, a
    canvas-filling nebula — a coverage level's own median is *its own patch of that
    shape* plus whatever step the panel really has, and the two cannot be told
    apart one level at a time. Subtracting the sum flattens a smooth ramp into a
    sawtooth the next pass cannot remove (measured: a reported sky level 2.7-5.4x
    the truth), and asking "is what is left of this level flat?" of the raw plane
    makes the gradient itself look like an object and refuses every level
    (**2.08x**, this function's filed defect).

    Both failures are the same under-determination, so the surface and the steps
    are fitted **against each other** instead: the smooth surface is fitted to the
    plane with the current step estimate taken out
    (:func:`~seestack.bg.sky_poly.fit_sky_poly`, the same primitive the two
    background passes and :func:`_detrended_luminance` use), then every level's
    step is re-measured as its residual *from that surface*, and round again
    (:data:`_LEVEL_FIT_PASSES`). A smooth shape — one every panel shares or one
    that differs between them — lands in the surface; what the surface cannot
    explain is the step. The guard then asks its flatness question of that
    residual, which is the only plane on which it is well posed, and the smooth
    shape the fit kept is left in place for :func:`_detrended_luminance` to remove
    next, exactly as the recipe's ``background.final_gradient`` removes it from the
    picture.

    Measured as the error in the ``target_bg`` Auto emits, against the identical
    stack laid out as a single field, over five raster geometries x fifteen scenes
    x four seeds: the worst case **0.0229 -> 0.0137** and the cases over half a
    slider step **48 of 75 -> 7 of 75** — and all seven remaining are a canvas the
    object fills, where the guard refuses and this function does nothing at all, as
    before. No case is worse than it was by more than **0.0008** of the goal, and
    only ever on a mosaic with no smooth shape, where the old arithmetic was exact.
    The whole sweep is in ``tests/test_auto_delevel_joint_fit.py``.

    All but the last of those rounds reads a **strided** copy of the plane
    (:data:`_LEVEL_FIT_SAMPLE_CAP`), which is where most of the alternation's
    cost went: a round's whole output is six coefficients and one scalar per
    level, and the last round — the one whose surface the guard and the steps are
    actually read off — runs at full size as before. Measured at the owner's own
    proxy scale it moves the goal by at most 0.0004 against goal errors of
    0.00004-0.0097, and the recipe Auto emits not at all.

    Only the *shape* is subtracted — the canvas's own robust median is put back —
    so, like the detrend beside it, this changes how flat the plane is and never
    how bright it is.

    One consequence worth stating, because it moves a claim: the part of a
    staircase the surface explains is deliberately **left in the surface**, so this
    pass no longer puts the panels on one level *by itself* — it leaves ~20 % of a
    0.024 staircase behind, and :func:`_detrended_luminance` removes exactly that
    part on the next line. Both callers compose the two, so the property to hold it
    to is the composition's, and that one is stronger than the pass alone ever
    made: a panel spread of 0.00052 against 0.00075 before on a quiet mosaic, and
    0.00052 against **0.02279** once the same canvas carries a ramp.

    Declines, returning ``lum`` unchanged, whenever there is nothing it can
    honestly do: no coverage map, a map that doesn't match the luminance, fewer
    than two levels big enough to measure, or a canvas with too little sky to fit
    a surface through at all. Its callers pass a map **only for a mosaic** — the
    runs whose recipe carries the leveling pass — so a single-field stack's Auto
    never reaches here at all.
    """
    if coverage is None:
        return lum
    cov = np.asarray(coverage)
    if cov.ndim == 3:
        # A per-channel coverage map (WeightedSumAccumulator) is identical across
        # channels for our pipeline — collapse it, exactly as the op does.
        cov = cov[..., 0]
    if cov.shape != lum.shape:
        return lum
    finite = np.isfinite(lum)
    if not finite.any():
        return lum
    # The integer-rounded bin is what carries the visible panel structure (the op
    # bins the same way, for the same reason).
    with np.errstate(invalid="ignore"):
        cov_int = np.rint(np.nan_to_num(cov.astype(np.float64, copy=False),
                                        nan=0.0)).astype(np.int64)
    valid = (cov_int > 0) & finite
    n_valid = int(valid.sum())
    if n_valid < 2 * _LEVEL_MIN_PIXELS:
        return lum
    floor = max(_LEVEL_MIN_PIXELS, int(round(_LEVEL_MIN_SHARE * n_valid)))
    levels, counts = np.unique(cov_int[valid], return_counts=True)
    big = [int(lv) for lv, n in zip(levels, counts, strict=True) if n >= floor]
    if len(big) < 2:
        return lum

    from seestack.bg.coverage_leveling import _robust_stats

    regions = {level: (cov_int == level) & valid for level in big}

    # Pass 1 — a *rough* per-level sky, used only to put every level on the same
    # footing so the object threshold below measures grain rather than the
    # panel-to-panel offsets. Verbatim the shape ``_level_context`` uses, and for
    # the same reason it gives.
    rough = np.zeros(lum.shape, dtype=np.float32)
    for region in regions.values():
        med, _sigma = _robust_stats(lum[region])
        if np.isfinite(med):
            rough[region] = np.float32(med)
    detrended = lum - rough
    _med, spread = _robust_stats(detrended[valid])
    if not np.isfinite(spread) or spread <= 0:
        return lum

    # The yardstick every "does this look like sky?" question below is asked
    # against is the image's own **grain**, measured structure-blind (the MAD of
    # adjacent-pixel differences, the estimator ``analyze_proxy`` reports σ with).
    # It must not be the canvas's sigma-clipped spread: on the image this guard
    # exists for — one the target genuinely fills — that spread *is* the object,
    # so it floats above everything and the guard never fires. The two populations
    # the ratio separates, and the two margins it leaves, are measured and
    # asserted in ``tests/test_auto_level_sigma_margin.py``. Reported in units of
    # the image's own robust range, so it is put back into the pixels' units here.
    from seestack.edit.noise import estimate_noise_sigma

    lum_c = lum[valid]
    span = float(np.percentile(lum_c, 99.5) - np.percentile(lum_c, 0.5))
    unit = estimate_noise_sigma(lum)
    if unit is None or not np.isfinite(span) or span <= 0:
        return lum  # no measurable grain to judge "flat" against
    grain = float(unit) * span

    # Pass 2 — the level's sky, with the object out of it. A panel a nebula fills
    # has a median that is the *nebula's*, and subtracting that would flatten the
    # object into the sky (measured: a large coloured nebula stopped being read as
    # one at all). The op next door masks for the same reason.
    sky = valid & (detrended <= (_med + _LEVEL_OBJECT_SIGMA * spread))

    # Pass 3 — the smooth sky surface and the per-level steps, fitted against each
    # other (see the docstring: a level's median on its own is its own patch of
    # the smooth shape *plus* its step, and neither is identifiable one level at a
    # time). Each round hands the fit a flatter staircase, so it absorbs less of
    # it and the next step estimate is closer; ``_LEVEL_FIT_SETTLED`` stops the
    # loop as soon as that has stopped paying for itself.
    from seestack.bg.sky_poly import fit_sky_poly

    steps: dict[int, float] = {level: 0.0 for level in big}
    # The level masks the rounds below read their samples through. Hoisted out of
    # the loop because they do not change between rounds: they used to be rebuilt
    # once per level per round, which is a whole-canvas boolean AND each time.
    regions_sky = {level: region & sky for level, region in regions.items()}

    def alternate(plane: np.ndarray,
                  plane_sky: np.ndarray,
                  plane_regions: dict[int, np.ndarray],
                  plane_regions_sky: dict[int, np.ndarray],
                  passes: int) -> np.ndarray | None:
        """``passes`` rounds of *(fit the surface | re-measure every step as its
        residual from it)* on ``plane``, updating ``steps`` in place. Returns the
        last surface fitted, or ``None`` if none could be.

        ``plane`` is the whole luminance or a strided view of it, with every mask
        strided to match (:data:`_LEVEL_FIT_SAMPLE_CAP`) — a round's whole output
        is six coefficients and one scalar per level, so it does not need every
        pixel to produce them. The pixel floor stays absolute rather than scaled
        by the stride: it asks "are these enough samples for a median?", which is
        a question about the plane being read.
        """
        out: np.ndarray | None = None
        for _ in range(passes):
            step_map = np.zeros(plane.shape, dtype=np.float32)
            for level, region in plane_regions.items():
                step_map[region] = np.float32(steps[level])
            fitted = fit_sky_poly(plane - step_map, plane_sky)
            if fitted is None or not np.all(np.isfinite(fitted)):
                break
            out = fitted
            resid = plane - fitted
            moved = 0.0
            for level, region_sky in plane_regions_sky.items():
                pixels = resid[region_sky]
                if pixels.size < _LEVEL_MIN_PIXELS:
                    continue
                med, _sigma = _robust_stats(pixels)
                if np.isfinite(med):
                    moved = max(moved, abs(float(med) - steps[level]))
                    steps[level] = float(med)
            if moved <= _LEVEL_FIT_SETTLED * grain:
                break
        return out

    # All but the last round on a strided view of everything, purely to hand the
    # last one a step estimate that is already close; the last one at full size,
    # because its surface is the one the guard and the steps below are read off.
    #
    # **The last round is one round, and not "however many the settle test
    # wants", and that is measured rather than tidy.** Handing the
    # full-resolution stage its own ``_LEVEL_FIT_PASSES`` budget reads as the
    # safer shape — the answer would then be converged at full size whatever the
    # strided rounds did — but this loop's settle test does not stop it on the
    # canvas that matters: a mosaic with steps to recover runs all six rounds
    # (that is what :data:`_LEVEL_FIT_PASSES`'s own note records), so the stage
    # runs its whole budget and the strided rounds become pure overhead —
    # measured on the 1500x1500 proxy below, **1926 ms before this change and
    # 2066 ms with that shape**, i.e. worse than the cost it exists to recover.
    # One full round it is, and what that is worth is measured on the answer at
    # the owner's own scale (:data:`_LEVEL_FIT_SAMPLE_CAP`).
    stride = _fit_stride(lum.size)
    if stride > 1:
        sub = (slice(None, None, stride), slice(None, None, stride))
        coarse = alternate(lum[sub], sky[sub],
                           {lv: r[sub] for lv, r in regions.items()},
                           {lv: m[sub] for lv, m in regions_sky.items()},
                           _LEVEL_FIT_PASSES - 1)
        # A strided plane with too little sky left in it to fit a surface through
        # at all is handed the whole budget at full size instead, so a canvas the
        # strided rounds cannot measure is measured exactly as it was before they
        # existed. (``None`` only ever comes back from the *first* round, so no
        # converged step estimate is thrown away here.)
        budget = 1 if coarse is not None else _LEVEL_FIT_PASSES
    else:
        # Below the cap there is nothing to stride, and this is the
        # full-resolution loop it has always been, round for round.
        budget = _LEVEL_FIT_PASSES
    surface = alternate(lum, sky, regions, regions_sky, budget)
    if surface is None:
        # No sky surface could be fitted at all (too little sky, a non-finite
        # fit) — measure the image exactly as it is today, which is what this
        # whole function does when it cannot measure.
        return lum

    residual = lum - surface
    per_level: dict[int, float] = {}
    for level, region_sky in regions_sky.items():
        pixels = residual[region_sky]
        if pixels.size < _LEVEL_MIN_PIXELS:
            # Too little sky left in this level to say where its sky is: leave the
            # level exactly as it came in, which is what this whole function does
            # when it cannot measure.
            continue
        # The residual's own spread, which a constant step cannot move (the
        # estimator is sigma-clipped), so this is "what is left in this level once
        # both the smooth shape and this level's own step are accounted for".
        _, level_sigma = _robust_stats(pixels)
        if not np.isfinite(level_sigma) or level_sigma > _LEVEL_MAX_SIGMA_RATIO * grain:
            # What is left of this level does not look like sky — it is a level a
            # nebula or a galaxy fills, and reading the object's level as a sky
            # offset would subtract real flux. The op refuses one for the same
            # reason, by a test of the same shape.
            continue
        per_level[level] = steps[level]
    if len(per_level) < 2:
        return lum
    reference, _ = _robust_stats(residual[valid & sky])
    if not np.isfinite(reference):
        return lum
    out = np.array(lum, dtype=np.float32, copy=True)
    for level, med in per_level.items():
        out[regions[level]] -= np.float32(med - reference)
    return out


def analyze_proxy(rgb: np.ndarray,
                  coverage: np.ndarray | None = None,
                  grain_ratio: float | None = None) -> dict[str, Any]:
    """Cheap content analysis of a proxy used to tailor the auto recipe:
    sky level, sky-noise fraction, and a coarse 'noisy' verdict.

    The sky *level* is the robust median of the whole-image-normalized luminance,
    measured after the two passes that take *structure* out of the plane it is
    read from: :func:`_delevelled_luminance` removes a mosaic's per-panel steps
    (needs ``coverage``, the run's per-pixel map on this proxy's grid, which
    ``auto_recipe`` passes only for the mosaic runs whose recipe carries the
    leveling pass — ``None`` everywhere else, and then a no-op), then
    :func:`_detrended_luminance` removes the smooth, frame-scale sky shape. In
    that order, because that is the order the recipe removes them in
    (``background.level_coverage`` is prepended ahead of
    ``background.final_gradient``) and because a poly fitted through unremoved
    steps is not the gradient.

    The sky *noise* is measured **locally**, from the MAD of adjacent-pixel
    differences (``seestack.edit.noise.estimate_noise_sigma``), not from the
    spread of the sky's levels. That distinction is the whole point: the spread of
    levels also counts every *large-scale* structure in the frame — a residual
    light-pollution gradient, and above all a **mosaic's per-panel level/colour
    offsets** — so a deep, genuinely clean mosaic used to read as one of the
    noisiest images the app had ever seen (measured: σ 0.030 vs 0.008 for the
    identical stack laid out as a single field), which drove ``auto_recipe`` to
    fire the wide-kernel ``detail.chroma_denoise`` at full strength and smear
    colour across the panel seams — the owner's "multicolour grid". Neighbouring
    pixels differ by *noise*, whatever slow structure the frame carries, so the
    local estimator is blind to gradients and seams while agreeing with the old
    one on structure-free noise. It is also the same estimator behind the
    editor's "From your image" denoise suggestion, so the two halves of the
    crossfade now measure the same thing.

    Stars and the target can't masquerade as noise either: the MAD is robust to
    the minority of large jumps at their edges.

    ``grain_ratio`` puts that local measurement back on the **full-resolution**
    grid the thresholds below were calibrated on. The local estimator is lag-1,
    so on a proxy decimated by ``step`` its "adjacent" pixels are ``step`` apart
    on the real canvas, and a stacker's reprojection leaves the noise correlated
    over about a pixel — so the *same sky* measured ×1.57 higher as a mosaic past
    ``PROXY_MAX_PX`` than as a single field, which flipped ``noisy`` and moved
    the crossfade weight 0.243 → 0.789 on one set of pixels
    (``tests/test_auto_noise_stride.py``). The factor is
    ``seestack.edit.proxy.source_grain_ratio`` (a few un-strided windows of the
    master, lag-1 against lag-``step``); it is ``1.0`` whenever the proxy was not
    decimated and for noise that is already pixel-independent, so an ordinary
    single-field stack's number — and its one-click Auto — is byte-for-byte what
    it was. ``None`` ⇒ no correction, which is both the pre-correction behaviour
    and what a caller that could not measure the master should pass.
    """
    from seestack.edit.noise import estimate_noise_sigma

    arr = np.asarray(rgb, dtype=np.float32)
    lum = arr[..., :3].mean(axis=2) if arr.ndim == 3 else arr
    if int(np.isfinite(lum).sum()) < 16:
        return {"sky": 0.1, "sky_sigma": 0.0, "noisy": False}
    # The *level* is read off the de-stepped, detrended plane (a panel step and a
    # gradient are both structure, not a sky level); the *noise* below is still
    # measured on the raw pixels, where its own estimator is already blind to that
    # structure and its thresholds are calibrated.
    flat = _detrended_luminance(_delevelled_luminance(lum, coverage))
    finite = flat[np.isfinite(flat)]
    if finite.size < 16:
        return {"sky": 0.1, "sky_sigma": 0.0, "noisy": False}
    lo, hi = float(np.nanpercentile(finite, 0.5)), float(np.nanpercentile(finite, 99.5))
    if hi <= lo:
        return {"sky": 0.1, "sky_sigma": 0.0, "noisy": False}
    norm = np.clip((finite - lo) / (hi - lo), 0.0, 1.0)
    med = float(np.median(norm))
    local = estimate_noise_sigma(arr)
    if (local is not None and grain_ratio is not None
            and np.isfinite(grain_ratio) and 0 < grain_ratio <= 1):
        local = float(local * grain_ratio)
    # Unmeasurable (too few finite pixels, no dynamic range) reads as clean —
    # the same convention the rest of the auto chain uses for "can't tell".
    sky_sigma = float(_SKY_HALF_MAD_SCALE * local) if local is not None else 0.0
    return {"sky": med, "sky_sigma": sky_sigma, "noisy": sky_sigma > 0.02}


# The noisy↔clean crossfade band (in the normalized sky-σ units analyze_proxy
# reports, centred on its 0.02 "noisy" verdict). Below _NOISE_LO the stack is
# treated as clean (sharpen only); above _NOISE_HI as noisy (denoise only); in
# between it gets *both*, crossfading, so two near-identical stacks either side
# of the old hard threshold no longer produce visibly different one-click results.
_NOISE_LO = 0.012
_NOISE_HI = 0.028

# Ceiling on the *one-click* Auto denoise strength. At the top of the crossfade a
# thin (e.g. 12-sub) S30 stack measures σ high enough that both the crossfade
# weight and the measured-noise suggestion saturate, so Auto would emit wavelet
# denoise at ~1.0 — which zeroes the fine grain (a waxy, "plastic" sky) while
# leaving the low-frequency chroma blotch untouched (measured on a realistic
# 12-sub stack). Cap the automatic value so the crossfade can't reach that
# glass-smooth end; the editor still lets the user push denoise higher by hand.
_AUTO_DENOISE_MAX = 0.6

# Ceiling on the *one-click* Auto colour-blotch smoothing (``detail.chroma_denoise``).
# That op is the other half of the cap above: what the wavelet denoise leaves on a
# thin stack is a low-frequency *colour* drift, not fine grain, so Auto now averages
# the chroma instead of waxing the luminance. It rides the same measured-noise
# crossfade as denoise — a stack Auto reads as clean gets the op *not at all*, so a
# clean stack's one-click result is byte-for-byte what it was. Measured on a
# synthetic S30 sky carrying a 25 px-scale colour drift: at this ceiling it takes
# ~20 % off the sky's colour spread while a faint (0.6σ) extended nebula keeps ~95 %
# of its own colour, and the luminance is provably untouched (see the op).
_AUTO_CHROMA_MAX = 0.5


def _noise_fraction(sky_sigma: float) -> float:
    """Map the measured background σ to a 0..1 crossfade weight: 0 at/below the
    clean end (``_NOISE_LO``), 1 at/above the noisy end (``_NOISE_HI``), linear in
    between. Denoise fades *in* and sharpen fades *out* as this rises."""
    if _NOISE_HI <= _NOISE_LO:
        return 1.0 if sky_sigma > _NOISE_LO else 0.0
    return float(np.clip((sky_sigma - _NOISE_LO) / (_NOISE_HI - _NOISE_LO), 0.0, 1.0))


# --- coarse content classification → a starting-preset *suggestion* -----------
# This is a hint only: the editor surfaces it as a one-click "this looks like a
# star cluster — try the Star-cluster preset?" chip and never changes what the
# one-click Auto recipe emits. So a mis-classification costs a wrong *suggestion*
# (a click to dismiss), not a worse *image*, and the general Auto recipe stays the
# safe fallback. It is deliberately tuned to **stay quiet unless one archetype is
# clear**: an ambiguous or low-signal field returns ``preset_id=None`` (no chip).
#
# The three coarse classes map to the OSC-relevant broadband presets; the
# narrowband nebula preset is never suggested to a one-shot-colour user.
_CLASS_PRESET: dict[str, str] = {
    "cluster": "globular_cluster",
    "nebula": "nebula_broadband",
    "galaxy": "galaxy_broadband",
}
_CLASS_REASON: dict[str, str] = {
    "cluster": "mostly point-like stars with little diffuse nebulosity",
    "nebula": "large areas of diffuse, coloured emission",
    "galaxy": "a concentrated extended object on a mostly dark sky",
}


#: Side of the box the extended region's channels are averaged over before its
#: colour is measured. Colour in a nebula is a property of the *region* — it
#: varies over tens of pixels, not between neighbours — while shot noise is
#: independent per pixel, so averaging first is what separates the two. 7 px
#: matches the opening footprint that defined the region and cuts the noise term
#: ~7×, which is enough to put a colourless thin stack well under the nebula bar
#: without measurably moving a clean image's answer (see ``_extended_chroma``).
_CHROMA_SMOOTH_PX = 7

#: Side of the box the *luminance* is averaged over before any of the geometry
#: cues are measured. Same principle as ``_CHROMA_SMOOTH_PX``, applied to the
#: other half of ``classify_target``: structure is a property of a *region*
#: (nebulosity and a galaxy's disc vary over tens of pixels, a star over a few),
#: shot noise is not, so averaging first measures the geometry rather than the
#: grain. Without it every cue below moves with how deep the stack is — measured
#: on one unchanging synthetic galaxy at 4…800 subs, ``ext_frac`` ran
#: 0.0121 → 0.0254 (a **2.1× swing**) and duly walked a scene across the
#: ``≤ 0.05`` galaxy ceiling; with it the same sweep reads 0.0217 → 0.0255
#: (±8 %) and lands on the *deep* answer at every depth. 3 px is the smallest box
#: that gets there: it cuts the noise ~3× — enough that the ``6·sky_sigma`` term
#: of the threshold below falls under its own 0.06 floor on realistic data — while
#: staying far narrower than the 7 px opening footprint that separates stars from
#: diffuse structure, so a star is still a star. (5 px was measured too and is
#: worse: it smears a dense star field into fake "extended" signal.)
_GEOM_SMOOTH_PX = 3

#: Radius, in **full-resolution** pixels, of the opening footprint that tells a
#: compact point source from extended structure in :func:`classify_target`.
#:
#: The same physical measure, for the same reason, as
#: ``seestack.edit.starmask.star_mask``'s ``size_px`` — the function this one's
#: own docstring names as where ``star_share`` comes from, and which already
#: divides its footprint by ``proxy_scale`` because "a star is a fixed size *on
#: the sensor*". This site did not, and a 7x7 footprint in *proxy* pixels is two
#: different patches of sky on two canvases: measured on the two bundled mosaic
#: samples, which the sample data's own comment says "differ in scale alone",
#: the small one (proxy step 1) read ``ext_frac`` 0.0194 and was called a
#: **galaxy** — "a concentrated extended object on a mostly dark sky" — while the
#: full-size one (the same sky through a bigger sensor, proxy step 2) read 0.0
#: and was correctly called a star cluster. Neither sample contains any extended
#: object at all: all three bundled demos are Gaussian stars on a noisy sky.
#:
#: 6 is the smallest radius that is still *continuous in sky terms* at the step a
#: real Seestar single-field stack gets: ``round(6 / 2) == _GEOM_SMOOTH_PX``, so
#: the footprint is ~13 full-resolution pixels at step 1 and ~14 at step 2
#: (see :func:`_star_opening_side` for why the floor is where it is), and a
#: 4-px-FWHM star — ``webapp.sample_data._FWHM_PX``, and a Seestar's own — no
#: longer survives it. Measured: every bundled sample, and the full-size master
#: re-read at steps 1/2/3/4/6/8, now answers "cluster" with ``ext_frac`` 0.0,
#: where step 1 alone used to answer "galaxy"; the galaxy, nebula and
#: narrow-star-cluster controls in ``tests/test_target_classify.py`` are unmoved
#: (``ext_frac`` 0.043 / 0.21 / 0.0 at every footprint from 7 to 15).
_STAR_OPENING_PX = 6


def _star_opening_side(proxy_scale: float) -> int:
    """Side of the square opening footprint, in **proxy** pixels.

    Two things have to be erased before what is left may count as extended
    structure, and they do not scale the same way:

    * the **star**, whose width on this grid is its full-resolution size over the
      proxy's stride — ``_STAR_OPENING_PX / proxy_scale``; and
    * the ``_GEOM_SMOOTH_PX`` box every geometry cue is measured through, which
      is a *proxy*-pixel measure on purpose (it averages out per-pixel shot
      noise, and grain is per-pixel at every stride) and so does **not** shrink
      with the stride. An opening no wider than that box cannot remove the
      plateau the box itself spreads each star into — measured: at step 6 and 8 a
      footprint scaled all the way down to 3x3 turns a pure star field into a
      *nebula* (``ext_frac`` 0.076).

    So the footprint is the larger of the two, which is today's 7x7 at every
    decimated step and wider only on an un-decimated proxy.
    """
    scale = float(proxy_scale)
    if not math.isfinite(scale) or scale < 1.0:
        scale = 1.0
    radius = max(_GEOM_SMOOTH_PX, int(round(_STAR_OPENING_PX / scale)))
    return 2 * radius + 1


def _extended_chroma(arr: np.ndarray, ext_sig: np.ndarray) -> float:
    """Median chroma ``(max−min)/mean`` of the extended-signal region.
    Scale-invariant (works on the linear proxy), so a coloured emission nebula
    reads high and a neutral galaxy reads low.

    **Measured on a locally averaged copy, and that is load-bearing.** Taken
    pointwise on the raw pixels this reads a stack's *noise* as colour: R, G and
    B are independent, so ``max−min`` over three noisy samples of one grey pixel
    is ~1.7σ whatever the pixel actually is. Measured across sub counts on one
    unchanging, **completely colourless** synthetic field, the pointwise number
    ran 0.118 at 4 subs → 0.010 at 800 — i.e. a thin stack of a grey object read
    nearly twice the ``chroma >= 0.06`` nebula bar purely from grain, and
    ``classify_target`` duly called it a nebula until it was stacked deep enough.
    That is the "statistic that changes meaning with how much data went in" class
    (docs/IMPROVEMENTS.md), and the depth-invariant fix is to measure the thing
    the docstring always claimed — the colour of the *region* — rather than the
    colour of single pixels.

    The average is masked to the region itself (``uniform_filter`` over
    ``channel × mask`` divided by the same filter over ``mask``), so the sky and
    the star wings just outside it can't bleed a false cast in. ``0.0`` when the
    region is too small to say anything.
    """
    from scipy.ndimage import uniform_filter

    if int(ext_sig.sum()) < 50:
        return 0.0
    px = np.clip(np.asarray(arr[..., :3], dtype=np.float32), 0.0, None)
    mask = ext_sig.astype(np.float32)
    weight = uniform_filter(mask, size=_CHROMA_SMOOTH_PX, mode="constant")
    smooth = np.empty_like(px)
    for c in range(3):
        smooth[..., c] = uniform_filter(
            np.where(ext_sig, px[..., c], 0.0).astype(np.float32),
            size=_CHROMA_SMOOTH_PX, mode="constant")
    # ``weight`` is ≥ 1/size² wherever the mask is set, so this never divides by
    # zero on a pixel we go on to read.
    smooth /= np.maximum(weight, 1e-6)[..., None]
    sel = smooth[ext_sig]
    mx = sel.max(axis=1)
    mn = sel.min(axis=1)
    mean = sel.mean(axis=1)
    chroma = (mx - mn) / (mean + 1e-6)
    return float(np.median(chroma))


def classify_target(rgb: np.ndarray | None,
                    coverage: np.ndarray | None = None,
                    *,
                    proxy_scale: float = 1.0) -> dict[str, Any]:
    """Coarsely classify a proxy as a *star cluster*, *nebula*, or *galaxy* and
    suggest the matching built-in preset — or decline (``preset_id=None``) when the
    content isn't clearly one archetype. A pure hint used by the editor's
    preset-suggestion chip; it never changes the Auto recipe (§ AGENTS.md autonomy).

    The cues are cheap and geometry-first (colour only refines the nebula/galaxy
    margin, since the proxy is linear and OSC colour is uncalibrated here). All
    of them are measured on a **locally averaged** copy of the luminance
    (``_GEOM_SMOOTH_PX``) so that one unchanging sky gives one answer however
    many subs went into it — see that constant for the two mechanisms that made
    them depth-dependent before — and on a **detrended** one
    (:func:`_detrended_luminance`, plus :func:`_delevelled_luminance` when the
    caller supplies a mosaic's ``coverage`` map) so that one unchanging sky gives
    one answer however much light pollution was sitting on top of it, and however
    the panels carrying it were laid out — and on a footprint that is a length on
    the **sensor** (``proxy_scale``, :data:`_STAR_OPENING_PX`) so that one
    unchanging sky gives one answer however big the canvas carrying it is:

    * ``star_share`` — how much of the above-sky *signal* is compact point sources
      (from the same white-top-hat ``star_mask`` the editor uses). A field that is
      almost all stars with negligible diffuse structure is a **cluster**.
    * ``ext_frac`` — the fraction of the *frame* covered by extended (non-star)
      signal. A large diffuse spread is a **nebula**; a small concentrated object
      on a mostly dark sky is a **galaxy**.
    * ``chroma`` — median colour of the extended region. Required for the nebula
      call unless the diffuse spread is unmistakably large, so a big *neutral*
      galaxy (e.g. M31) isn't confidently mis-labelled a nebula — it falls through
      to "unsure" (no chip) instead.

    ``proxy_scale`` is the preview proxy's own stride (``full_width /
    proxy_width``, what :func:`seestack.edit.proxy.build_proxy` returns beside
    the pixels). It sizes the star/diffuse separator the way
    ``starmask.star_mask`` already sizes its own; ``1.0`` — the default, for a
    caller holding an un-decimated image — is the honest answer for one.

    Returns ``{"cls", "preset_id", "label", "reason", "confidence", "cues"}``. When
    nothing is clear, ``cls``/``preset_id`` are ``None`` and no chip is shown.
    """
    none = {"cls": None, "preset_id": None, "label": None, "reason": None,
            "confidence": 0.0, "cues": {}}
    if rgb is None:
        return none
    arr = np.asarray(rgb, dtype=np.float32)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return none  # need colour to tell nebula from galaxy
    lum = arr[..., :3].mean(axis=2)
    cover = np.isfinite(lum)
    n_cov = int(cover.sum())
    if n_cov < 1024:
        return none  # too little covered area to classify meaningfully

    # Geometry is read off the plane with its frame-scale sky shape taken out, for
    # the same reason v0.225.0 stopped measuring grain from the sky's levels: the
    # signal threshold below is ``sky + max(0.06, 6·sky_sigma)`` where ``sky`` is a
    # **global** median and ``sky_sigma`` the MAD of the levels beneath it, so a
    # light-pollution gradient inflates the σ and the threshold rises until the
    # faint diffuse structure disappears under it. Measured on a star-rich field
    # with faint nebulosity, adding a tilt of 0.05 (on a 0.10 sky) took
    # ``ext_frac`` 0.059 → 0.001 and ``star_share`` 0.67 → 0.99, turning a verdict
    # of "nothing clear" into **globular cluster at confidence 1.0** — and it cuts
    # the other way too: a real coloured nebula under a strong tilt was lost
    # entirely. The colour cue below still reads the untouched ``arr`` (it is
    # scale-invariant by construction), so only the geometry moves.
    #
    # A **mosaic's panel steps** break the same threshold the same way, and worse:
    # they are not a smooth surface, so the detrend can barely touch them. Measured
    # on this file's own four-panel scene, the identical stack laid out as a mosaic
    # took ``ext_frac`` 0.0215 → 0.0030 and ``star_share`` 0.597 → 0.889, turning
    # "nothing clear" into **star cluster at confidence 0.89** (0.86–0.92 on four
    # seeds) — a verdict about the *layout*, not about what was photographed. So
    # the steps come out first, exactly as they do for the sky level next door, and
    # for the same reason: ``background.level_coverage`` has already removed them
    # from the picture this verdict is about.
    lum = _detrended_luminance(_delevelled_luminance(lum, coverage))

    lum_c = lum[cover]
    lo, hi = float(np.percentile(lum_c, 0.5)), float(np.percentile(lum_c, 99.5))
    if hi <= lo:
        return none
    norm = np.clip((lum - lo) / (hi - lo), 0.0, 1.0)

    # Every geometry cue below is measured on a locally averaged copy, and that
    # is load-bearing (see _GEOM_SMOOTH_PX): taken pointwise they are all
    # monotone functions of how deep the stack is, through two mechanisms that
    # both vanish once the grain is averaged out — the ``6·sky_sigma`` term of
    # the threshold, which on a thin stack sits far above its own 0.06 floor and
    # hides faint structure; and the opening's erosion, whose min-over-49-samples
    # is biased ~2.5σ low, so on a thin stack it depresses the *diffuse* image
    # and the object's own skirt gets counted as point sources.
    from scipy.ndimage import grey_opening, uniform_filter

    # Fill the uncovered gaps with a provisional sky before averaging so the
    # canvas edge can't drag the measurement down (the opening already did this).
    filled = np.where(cover, norm, float(np.median(norm[cover]))).astype(np.float32, copy=False)
    meas = uniform_filter(filled, size=_GEOM_SMOOTH_PX, mode="nearest")

    meas_c = meas[cover]
    sky = float(np.median(meas_c))
    sky_pop = meas_c[meas_c <= sky]
    sky_sigma = (float(1.4826 * np.median(np.abs(sky_pop - np.median(sky_pop))))
                 if sky_pop.size else 0.0)

    # "Signal" = clearly above the sky floor (robust, noise-aware threshold).
    thr = sky + max(0.06, 6.0 * sky_sigma)
    signal = (meas > thr) & cover
    n_sig = int(signal.sum())
    sig_frac = n_sig / n_cov
    if sig_frac < 0.0015:
        return none  # essentially blank — no structured target to classify

    # Separate *diffuse* structure from *compact* point sources with a grey-scale
    # morphological opening: a footprint a little wider than a star erases stars
    # (and their Gaussian wings) but leaves anything larger — nebulosity, a
    # galaxy — intact. So the opened image, thresholded above sky, is the
    # extended signal; whatever is bright in the raw image but *not* in the
    # opened image is a point source.
    #
    # "A little wider than a star" is a length on the **sensor**, so it tracks
    # the proxy's stride (:func:`_star_opening_side`). Fixed at 7x7 it was two
    # different patches of sky on two canvases, and on an un-decimated one it was
    # narrower than a real 4-px-FWHM star: the star's own core then survived the
    # opening and was counted as *extended* signal, which is how both bundled
    # star-only samples came to be called "a concentrated extended object on a
    # mostly dark sky".
    side = _star_opening_side(proxy_scale)
    opened = grey_opening(meas, footprint=np.ones((side, side), dtype=bool))
    ext_sig = (opened > thr) & cover
    point_sig = signal & ~ext_sig
    n_pt = int(point_sig.sum())
    n_ext = int(ext_sig.sum())
    pt_frac = n_pt / n_cov
    ext_frac = n_ext / n_cov
    star_share = n_pt / max(n_sig, 1)
    chroma = _extended_chroma(arr, ext_sig) if n_ext else 0.0

    cues = {
        "sig_frac": round(sig_frac, 4), "ext_frac": round(ext_frac, 4),
        "pt_frac": round(pt_frac, 4), "star_share": round(star_share, 3),
        "chroma": round(chroma, 3),
    }

    cls: str | None = None
    confidence = 0.0
    if star_share >= 0.75 and ext_frac <= 0.012 and pt_frac >= 0.0025:
        # Signal is overwhelmingly point sources with negligible diffuse structure.
        cls, confidence = "cluster", min(1.0, star_share)
    elif star_share <= 0.6 and ext_frac >= 0.06 and chroma >= 0.06:
        # Large diffuse *coloured* emission → nebula. The colour floor keeps a big
        # neutral galaxy (e.g. M31) from a confident nebula mis-label — it falls
        # through to "unsure" (no chip) instead.
        cls, confidence = "nebula", min(1.0, ext_frac / 0.06)
    elif (star_share <= 0.65 and 0.004 <= ext_frac <= 0.05
          and sig_frac <= 0.10 and chroma < 0.08):
        # A small, concentrated, neutral extended object on a dark sky → galaxy.
        cls, confidence = "galaxy", min(1.0, 0.05 / max(ext_frac, 1e-3))

    if cls is None:
        return {**none, "cues": cues}
    preset_id = _CLASS_PRESET[cls]
    return {
        "cls": cls,
        "preset_id": preset_id,
        "label": BUILTIN_PRESETS[preset_id]["label"],
        "reason": _CLASS_REASON[cls],
        "confidence": round(float(confidence), 3),
        "cues": cues,
    }


#: The bundled catalogue's plain-language ``type`` (``seestack.objectinfo``)
#: folded onto :func:`classify_target`'s three archetypes. Anything not listed —
#: a star cloud, a double star, an asterism — has no archetype of its own, so the
#: catalogue says nothing and the pixels decide alone.
_CATALOG_TYPE_FAMILY: dict[str, str] = {
    "galaxy": "galaxy",
    "globular cluster": "cluster",
    "open cluster": "cluster",
    "nebula": "nebula",
    "planetary nebula": "nebula",
    "supernova remnant": "nebula",
}


def catalog_family(object_type: str | None) -> str | None:
    """The :func:`classify_target` archetype the catalogue's ``type`` names, or
    ``None`` when it names none (or the target was never identified)."""
    if not object_type:
        return None
    return _CATALOG_TYPE_FAMILY.get(str(object_type).strip().lower())


def reconcile_with_catalog(classified: dict[str, Any],
                           family: str | None) -> dict[str, Any]:
    """:func:`classify_target`'s verdict, standing down when it contradicts what
    the catalogue already knows the target *is*.

    The pixel classifier only sees geometry, and on the owner's S30 (150 mm, a
    2.1° field) the geometry of a small galaxy is mostly stars: the galaxy is a
    hundred-odd pixels across in a frame of two million. Measured on synthetic
    S30-shaped proxies (1500×844, ``proxy_scale`` 1.28, a Gaussian galaxy of
    radius 12–35 px under 300–800 stars), **12 of 16 read as a star cluster** —
    ``star_share`` 0.75–0.97 against ``ext_frac`` ≤ 0.006 — and only the two
    biggest, sparsest fields read as a galaxy. The chip then offered the
    cluster preset on M51, and every Auto feedback tap on it was filed in the
    *cluster* bucket ("Auto is running a bit brighter for your star clusters"),
    where it brightened M13 and never reached his next galaxy.

    So a confident catalogue identity outranks a geometric guess **only to veto
    it**: a disagreement means the pixels are unsure, and "unsure" is already
    the classifier's honest answer (no chip, the global taste). It never
    *adopts* the catalogue's family — that would hand a per-type bucket to every
    catalogued target the pixels could not read, which is a behaviour change of
    its own and not this fix. ``family=None`` (unidentified, or a type with no
    archetype) returns the verdict untouched; so does an agreeing one.
    """
    cls = classified.get("cls")
    if not family or cls is None or cls == family:
        return classified
    cues = dict(classified.get("cues") or {})
    cues["catalog_family"] = family
    cues["pixel_cls"] = cls
    return {"cls": None, "preset_id": None, "label": None, "reason": None,
            "confidence": 0.0, "cues": cues}


# --- the picture Auto makes, not the fringe its own last op deletes ----------

#: The smallest side, in proxy pixels, a trim rectangle must have before Auto
#: measures *inside* it. Below this there is not enough picture left to read a
#: sky level or a grain estimate off honestly, and the whole canvas — ragged
#: fringe and all — is the better of two imperfect answers.
#: ``coverage_trim.largest_covered_rect`` never answers anything this small on a
#: real union canvas; the floor is here so a degenerate rectangle degrades
#: instead of measuring nonsense.
_MEASURE_MIN_SIDE_PX = 32


def measured_region(
    rgb: np.ndarray | None,
    coverage: np.ndarray | None,
    trim_crop: tuple[float, float, float, float] | None,
) -> tuple[np.ndarray | None, np.ndarray | None]:
    """``(rgb, coverage)`` narrowed to the rectangle Auto's own crop keeps.

    Public because the editor's *preset-suggestion* endpoint is a fourth caller
    of :func:`classify_target` living outside this module
    (``webapp.routers.editor.build_preset_suggestion_for_run``) and has to ask
    the question on the same pixels — see the end of this docstring.

    **Auto has to measure the picture it is about to make.** v0.409.0 took the sky
    gradient out of the plane the stretch target is read from and v0.410.0 the
    mosaic's panel steps, both for one reason: ``background.final_gradient`` and
    ``background.level_coverage`` are Auto's own *first* ops, so those features
    are gone before ``tone.stretch`` sees a pixel and measuring them is measuring
    a picture the recipe does not produce. ``auto_recipe``'s **last** op is the
    same argument at the other end — ``geometry.crop`` to ``trim_crop`` deletes
    the union canvas's ragged, low-coverage border — and it was not made there:
    the sky level and σ (:func:`analyze_proxy`), the denoise strength
    (:func:`~seestack.edit.noise.suggest_denoise_strength`), the
    denoise↔sharpen crossfade, the saturation term and the
    :func:`classify_target` archetype the taste profile is keyed on were all read
    off the whole canvas, fringe included.

    That fringe is a genuinely different picture from the one that survives, in
    two ways that push together: its pixels are covered once or twice where the
    interior is covered a dozen times, so its grain is several times the kept
    picture's; and its coverage counts are *overlap* counts rather than panel
    identities, so one fringe bin spans several panels,
    :func:`_delevelled_luminance` subtracts a single median from it, and the
    per-panel steps v0.410.0 removed survive inside the strip.

    Measured on this module's own four-panel scene given the ragged border a real
    union canvas has (mostly uncovered, the covered remainder thin and
    correspondingly noisier), as how far the stretch's target grey sits from the
    identical stack's: **+1.8 % at a 6 % trim, +3.1 % at 10 %, +3.3 % at 14 %**,
    rising to +8.0 % at a 36 % trim. The bundled ``--mosaic`` sample is blind to
    it (0.01 %) and that is a property of the sample, not of the bug — its fringe
    is only 3.1 % of the finite population and its sky is dark enough that
    ``target_bg`` sits at its own clamp ceiling. Details in
    ``docs/PROCESS-NOTES.md`` (2026-10-01).

    Declines, returning its inputs unchanged, when there is nothing to narrow (no
    crop is going to run, or the rectangle keeps the whole canvas) and when there
    is nothing honest to narrow to (a degenerate or tiny rectangle). A coverage
    map that does not match the image is passed through untouched, exactly as
    :func:`_delevelled_luminance` already ignores it.

    **Neither region follows the border-trim preference, and that took a third
    measurement.** The first instalment gated this narrowing on ``auto_crop`` by
    the rule *"measure the picture the recipe makes"*: with the trim off no crop
    runs, so the fringe is in the rendered picture and the whole canvas looked
    like the honest thing to measure. That conflates two questions — *which pixels
    are in the picture* (all of them, with the trim off) and *which pixels can
    answer "what is this sky doing?"* (the well-covered ones, always). Measured on
    the same ragged canvases, 8 fringe bands × 5 σ × 4 seeds = 160 of them, the
    second question has one answer and the whole canvas is not it:

    * the **kept rectangle's** sky level is flat in the fringe width — 0.0123,
      0.0125, 0.0124 at a 6 %, 14 % and 30 % fringe (σ 0.002) — while the **whole
      canvas's** climbs with it: 0.043, 0.043, 0.049 there, and 0.071 → 0.110
      across the bands when averaged over σ. One of the two numbers is a function
      of something that is not the sky.
    * through ``0.24 − sky·0.4`` that lands as a stretch target **2.3 % low at a
      5.9 % trim and 10.6 % low at 39.7 %** — more than one 0.01 stop of a control
      whose single stop moves the worst pixel 5.2–17.9 of 255 (v0.493.14) — so the
      owner's picture got *darker the raggedier its border was*. Rendering the
      whole canvas under each cue set: the interior lands at its own target either
      way (aim error 0.001–0.007), at **0.209 → 0.204** on the whole-canvas cues
      against a steady **0.217 → 0.226** on the kept rectangle's.
    * and the fringe is **not** what the discarded measurement bought: it renders
      at 0.13–0.17 grey under *both* cue sets, nowhere near either target, because
      it is a thin strip of under-covered sky and no stretch target puts it at the
      sky's grey. So measuring it only moved the 85–94 % of the picture that is
      interior.

    σ, by contrast, barely moves (1.02–1.08×), which is why the saturation term —
    a pure function of it on a 0.05-step control — never crossed a stop in 160
    canvases; the denoise strength and the denoise↔sharpen crossfade did, by up to
    0.05 at a 5.9 % fringe and 0.20 at 28 %.

    **And the archetype moves too, which the first instalment did not measure.**
    The editor's "try this preset?" chip classifies through the *same*
    :func:`classify_target`, from the webapp rather than from ``auto_recipe``, so
    it was left reading the fringe after v0.410.1 narrowed the three measurements
    inside this module. The fringe's extra grain inflates the ``6·sky_sigma``
    signal threshold, which hides faint diffuse structure — exactly the mechanism
    :func:`classify_target` records for a mosaic's panel steps — so ``ext_frac``
    falls, ``star_share`` rises, and the verdict walks toward **cluster**.
    Measured over 210 ragged four-panel canvases (seed × σ × fringe width): the
    verdict flips on **21**, every one of them whole-canvas *cluster* against a
    kept-rectangle *unsure*, the cheapest at a **9.8 % trim** — inside the band
    AGENTS.md calls a healthy ragged edge. So the chip said *"your image looks
    like a Star cluster"* about a mosaic on the strength of grain in a border its
    own panel beside it says Auto trimmed away.
    """
    if rgb is None or trim_crop is None:
        return rgb, coverage
    arr = np.asarray(rgb)
    if arr.ndim < 2:
        return rgb, coverage
    h, w = arr.shape[:2]
    # A rectangle that isn't four finite numbers is declined rather than raised
    # on: this sits on the editor's Auto button, and the honest degradation is
    # today's whole-canvas measurement, not a 500.
    try:
        x0, y0, x1, y1 = (float(v) for v in trim_crop)
    except (TypeError, ValueError):
        return rgb, coverage
    if not all(np.isfinite(v) for v in (x0, y0, x1, y1)):
        return rgb, coverage
    c0, c1 = sorted((int(round(x0 * w)), int(round(x1 * w))))
    r0, r1 = sorted((int(round(y0 * h)), int(round(y1 * h))))
    c0, c1 = max(0, min(c0, w)), max(0, min(c1, w))
    r0, r1 = max(0, min(r0, h)), max(0, min(r1, h))
    if (c1 - c0) < _MEASURE_MIN_SIDE_PX or (r1 - r0) < _MEASURE_MIN_SIDE_PX:
        return rgb, coverage
    if (c1 - c0) >= w and (r1 - r0) >= h:
        return rgb, coverage  # nothing is being trimmed away
    cov = coverage
    if cov is not None:
        cov_arr = np.asarray(cov)
        if cov_arr.ndim >= 2 and cov_arr.shape[:2] == (h, w):
            cov = cov_arr[r0:r1, c0:c1]
    return arr[r0:r1, c0:c1], cov


def measured_auto_knobs(
    m_rgb: np.ndarray | None,
    m_cov: np.ndarray | None = None,
    *,
    grain_ratio: float | None = None,
) -> dict[str, float]:
    """The Auto knobs **as measured from the picture**, before any taste profile.

    Exactly what :func:`auto_recipe` reads off the image — sky level → stretch
    target, measured σ → saturation and the denoise↔sharpen crossfade, plus the
    two knobs Auto *sets* rather than measures (the 0.7 green removal, and
    highlight protection off) — and it is ``auto_recipe`` that calls this, so
    there is one copy of the arithmetic rather than two.

    Both arguments are already **narrowed** (:func:`measured_region`): this is
    the region the recipe's own border trim keeps, and ``m_cov`` is the coverage
    map only on a mosaic, where the recipe's ``background.level_coverage`` pass
    takes the panel steps out before the stretch sees them. An unmeasurable
    image (``m_rgb`` ``None``) returns the neutral fallbacks, which is the old
    "treated as clean" behaviour.

    Public because the editor needs the knobs *without* the recipe: whether a
    feedback chip can move this picture at all is a question about where the
    measured value sits in its ``auto_prefs._PARAM_RANGE``, and answering it by
    rebuilding the recipe either side of the tap costs a measured ~0.6 s a build
    on a proxy the owner's size (see ``docs/SHIPPED.md`` under v0.492.54 for the
    table). The caller measures once, then asks
    :func:`inert_auto_cues` twelve times for free.
    """
    knobs: dict[str, float] = {
        "target_bg": 0.20,
        # Neutral fallback when the image can't be measured.
        "saturation": 1.2,
        # Crossfade weights: an unmeasurable image is treated as clean (sharpen
        # full, no denoise) — matching the old boolean fallback.
        "denoise_strength": 0.0,
        "chroma_strength": 0.0,
        "sharpen_amount": 0.5,
        # SCNR before the saturation boost caps the green channel to the R/B
        # neutral so the boost lifts real colour, not the residual OSC green
        # cast. Gentle (0.7) and monotone — it can only *reduce* excess green,
        # never invent colour.
        "scnr_amount": 0.7,
        # "Hold back highlights" starts *off*: the stretch's existing shoulder
        # already rescues an ordinary core, and deciding from the image whether a
        # core is clipping needs real-data threshold tuning (filed in
        # docs/IMPROVEMENTS.md). It moves only when the owner says the core looks
        # blown out.
        "highlight_protect": 0.0,
    }
    if m_rgb is None:
        return knobs
    a = analyze_proxy(m_rgb, m_cov, grain_ratio)
    sky_sigma = float(a["sky_sigma"])
    noise_frac = _noise_fraction(sky_sigma)
    # Darker sky → lift a little more (higher target grey), brighter → less.
    knobs["target_bg"] = float(np.clip(0.24 - a["sky"] * 0.4, 0.14, 0.24))
    # Chroma noise scales with the saturation boost, so ease off on a noisy
    # stack (where a strong boost just amplifies colour speckle) and give a
    # clean one the full lift — rather than the same fixed 1.2 for both.
    knobs["saturation"] = float(np.clip(1.25 - sky_sigma * 6.0, 1.05, 1.25))
    # Sharpen fades out as noise rises; denoise fades in. So a clean stack
    # (noise_frac 0) gets full sharpen and no denoise, a very noisy one
    # (noise_frac 1) full denoise and no sharpen — matching the old ends — and
    # a mildly-noisy one a light touch of both instead of an abrupt switch.
    knobs["sharpen_amount"] = round(0.5 * (1.0 - noise_frac), 3)
    if noise_frac > 0.0:
        # Match the denoise strength to the actual measured noise (the same
        # estimator behind the editor's "From your image" one-click), scaled by
        # the crossfade weight so it eases in across the band.
        from seestack.edit.noise import suggest_denoise_strength

        # Same stride correction as the σ above: ``_SIGMA_FULL`` is a
        # full-resolution bar, so the strided read has to be put back on that
        # grid before it is compared against it, or the strength this picks
        # disagrees with the crossfade weight that gates it.
        _, suggested = suggest_denoise_strength(m_rgb, grain_ratio)
        base = suggested if suggested is not None else 0.5
        knobs["denoise_strength"] = round(base * noise_frac, 3)
        # The *colour* half of the same problem, on the same crossfade: what a
        # noisy stack's sky shows after the wavelet pass is a low-frequency
        # green/magenta drift the wavelet can't reach (it only shrinks fine
        # scales). Ease it in with the noise, capped at _AUTO_CHROMA_MAX. A
        # clean stack (noise_frac == 0) never gets the op at all.
        knobs["chroma_strength"] = round(_AUTO_CHROMA_MAX * noise_frac, 3)
    return knobs


#: Auto's looks. ``classic`` is today's screen stretch and the default
#: everywhere; ``finished`` is the opt-in finished picture (roadmap M3 items 1-2),
#: chosen by the owner's "Auto look" setting and only after he has compared them.
LOOK_CLASSIC = "classic"
LOOK_FINISHED = "finished"
AUTO_LOOKS = (LOOK_CLASSIC, LOOK_FINISHED)

#: The finished look's sky target band (display grey) — roadmap M3: "sky ≈ 0.10
#: instead of 0.14-0.24".
_FINISHED_TARGET_BG = (0.10, 0.12)
#: "Hold back highlights" in the finished look — on, at the audit's 0.6.
_FINISHED_HIGHLIGHTS = 0.6
#: The finished look's minimum wavelet denoise (linear, before the stretch).
#: Every STF stretch lands its sky noise at about the same *visible* size whatever
#: the stack's depth (with the black point k·σ below the sky, display grain ≈
#: target·(1 − target)/k of full scale), so "clean in linear units" says nothing
#: about what the owner sees — audit defect 7. The finished look therefore always
#: smooths a little, more where the measured noise asks for more.
_FINISHED_DENOISE_FLOOR = 0.4


def finished_auto_knobs(knobs: dict[str, float], m_rgb: np.ndarray | None,
                        *, proxy_scale: float = 1.0) -> dict[str, float]:
    """``knobs`` (from :func:`measured_auto_knobs`) moved to the finished look.

    Three changes, each from the 2026-11-26 editor audit's measurements:

    * **sky at 0.10-0.12** instead of the 0.14-0.24 screen-stretch clamp (a
      little brighter on a dark sky, a little darker on a bright one — the same
      direction as the classic rule, at a fifth of its slope);
    * **"Hold back highlights" on at 0.6**. On a nebula-filled frame the linked
      stretch applies it to the three channels together (one curve, the
      display-space room taken on luminance), which is what keeps stars from
      tinting there (audit defect 6). Elsewhere the per-channel stretch keeps the
      historical per-channel shoulder: on a frame whose median *is* sky the
      channels' curves nearly coincide, and a luminance shoulder measured no
      better there (star R/G 0.976 against 0.980 on the galaxy scene, 0.976
      against 0.991 on the cluster) — so nothing about the knob's existing
      behaviour changes;
    * **grain dealt with before detail**: at least
      :data:`_FINISHED_DENOISE_FLOOR` of denoise (the measured strength when that
      is higher, still capped at ``_AUTO_DENOISE_MAX``), and **no pixel-scale
      sharpen** — the classic look sharpens exactly the stacks it measured as
      clean, whose stretched grain is as visible as a noisy one's.

    ``knobs`` is not modified; the taste profile still applies on top, exactly
    as it does to the classic look. ``proxy_scale`` is accepted for symmetry with
    the other measurements and is unused today.
    """
    out = dict(knobs)
    lo, hi = _FINISHED_TARGET_BG
    sky = float(analyze_proxy(m_rgb)["sky"]) if m_rgb is not None else 0.0
    out["target_bg"] = float(np.clip(hi - sky * 0.08, lo, hi))
    out["highlight_protect"] = _FINISHED_HIGHLIGHTS
    out["denoise_strength"] = float(min(_AUTO_DENOISE_MAX,
                                        max(out["denoise_strength"],
                                            _FINISHED_DENOISE_FLOOR)))
    out["sharpen_amount"] = 0.0
    return out


def auto_knob_values(knobs: dict[str, float],
                     prefs: dict | None = None,
                     object_type: str | None = None,
                     now: float | None = None) -> dict[str, float]:
    """``knobs`` shifted toward the stored taste, as :func:`auto_recipe` uses them.

    Adaptive Auto: shift the data-driven values toward the owner's stored taste,
    each re-clamped to a safe range. An empty/absent profile returns them
    unchanged, so a never-configured library's Auto is byte-for-byte identical.

    Then the one clamp that is applied *after* the profile: the automatic denoise
    never reaches the glass-smooth end of the wavelet op (``_AUTO_DENOISE_MAX``),
    so a learned "too noisy" bias can't push the one-click result back to a waxy
    sky either.
    """
    values = dict(knobs)
    if prefs is not None:
        from seestack.edit import auto_prefs

        adj = auto_prefs.apply_profile(
            prefs,
            target_bg=values["target_bg"],
            saturation=values["saturation"],
            sharpen_amount=values["sharpen_amount"],
            denoise_strength=values["denoise_strength"],
            scnr_amount=values["scnr_amount"],
            highlight_protect=values["highlight_protect"],
            object_type=object_type,
            now=now,
        )
        values.update(adj)
    values["denoise_strength"] = min(values["denoise_strength"], _AUTO_DENOISE_MAX)
    return values


def _emitted(op_id: str, key: str, value: float, gate: float) -> float | None:
    """``value`` as ``op_id``'s ``key`` control can actually hold it, or ``None``
    when Auto should not emit the op at all.

    Two reasons for ``None``, and they are different: ``value`` is below ``gate``
    — the op's own "don't emit a sliver" rule, read off the **measured** value so
    the op *list* in an Auto recipe is exactly what it was — or the snapped value
    is the control's own zero, which is what a sliver becomes once it is landed
    on a real stop (``detail.sharpen``'s amount moves in 0.1s against a 0.05
    gate, so this is reachable rather than theoretical).
    """
    if value < gate:
        return None
    snapped = float(snap_to_param(op_id, key, value))
    return snapped if snapped > 0.0 else None


def auto_op_params(values: dict[str, float],
                   median_fwhm: float | None = None) -> dict[str, dict]:
    """The tone/detail op params :func:`auto_recipe` emits for ``values`` — each
    op's own "don't emit a sliver" gate, and every number **landed on a stop its
    own control has**, in one place.

    Keyed by op id, and an op whose gate is not met is simply **absent**, which
    is what the recipe does with it. ``auto_recipe`` builds its op list from this
    (it owns the *order*, which is load-bearing and documented there); the point
    of the split is that "would one more step of this bias reach the recipe at
    all?" is then a dict comparison against the same arithmetic the recipe is
    built from, rather than a second copy of the gates that would drift from it.

    **Every value goes through :func:`~seestack.edit.registry.snap_to_param`**,
    because a recipe param between two of its slider's stops is a number the
    owner cannot drag back to: before v0.493.14 a real Auto run wrote
    ``tone.stretch.target_bg = 0.2388…`` on a 0.01-step control and
    ``tone.saturation.amount = 1.248`` on a 0.05-step one, the readout beside
    each showed a rounder number, the "What Auto did" sentence a third, and the
    first nudge of either slider jumped the picture. The shift is at most half a
    stop — the finest distinction the control offers, so not one the owner could
    have asked for by hand — and what it costs the *picture* is measured in
    ``tests/test_auto_knob_grid.py`` against that same yardstick: on five
    realistic canvases, mosaics included, the snap moves the worst pixel by
    1.1-2.7 of 255 where **one click** of the same sliders moves it by 5.2-17.9,
    and shifts 0.001-0.7 % of the picture by a whole level against 5-96 %. A
    taste bias still moves every knob it
    moved before, because each ``auto_prefs._PARAM_STEP`` is a whole number of
    its control's stops and the grid is anchored at the parameter's ``min`` —
    asserted in the same file.
    """
    out: dict[str, dict] = {}
    denoise = _emitted("detail.denoise", "strength",
                       values["denoise_strength"], 0.05)
    if denoise is not None:
        out["detail.denoise"] = {"method": "wavelet", "strength": denoise}
    stretch: dict = {"mode": "stf",
                     "target_bg": float(snap_to_param("tone.stretch",
                                                      "target_bg",
                                                      values["target_bg"]))}
    highlights = _emitted("tone.stretch", "highlights",
                          values["highlight_protect"], 0.01)
    if highlights is not None:
        # Only carried when a taste bias actually asked for it, so the default
        # recipe's op list — which saved recipes and tests compare against — is
        # unchanged rather than gaining a param pinned at its own default.
        stretch["highlights"] = highlights
    out["tone.stretch"] = stretch
    scnr = _emitted("tone.scnr", "amount", values["scnr_amount"], 0.05)
    if scnr is not None:
        out["tone.scnr"] = {"amount": scnr}
    out["tone.saturation"] = {"amount": float(snap_to_param("tone.saturation",
                                                            "amount",
                                                            values["saturation"]))}
    sharpen = _emitted("detail.sharpen", "amount",
                       values["sharpen_amount"], 0.05)
    if sharpen is not None:
        out["detail.sharpen"] = {"amount": sharpen,
                                 "radius": _sharpen_radius_from_fwhm(median_fwhm)}
    chroma = _emitted("detail.chroma_denoise", "strength",
                      values["chroma_strength"], 0.05)
    if chroma is not None:
        out["detail.chroma_denoise"] = {"strength": chroma}
    return out


def inert_auto_cues(knobs: dict[str, float],
                    prefs: dict | None,
                    object_type: str | None = None,
                    now: float | None = None) -> tuple[str, ...]:
    """The feedback cues that **cannot change this picture** — a tap on any of
    them leaves every op param :func:`auto_recipe` emits byte-for-byte as it is.

    Two mechanisms, answered together because the owner cannot tell them apart.
    *The taste is at its limit*: ``auto_prefs._clamp_step`` caps an accumulated
    bias at ``MAX_STEPS``, so a fourth identical tap stores nothing new, and
    ``_PARAM_MIN_STEP["highlights"] = 0`` floors the one one-sided knob. *This
    picture is at its limit*: the bias moves, but the value Auto measured for
    this image already sits at the end of that parameter's ``_PARAM_RANGE`` (or
    on the wrong side of an op's emit gate), so ``_nudge`` clamps the shift away.
    The second one is the ordinary state of a deep, clean mosaic, where
    ``auto_recipe`` leaves ``denoise_strength`` at exactly 0.0 and an
    "over-smoothed" tap has nothing to ease back — and the mirror image on a very
    noisy one, pinned at ``_AUTO_DENOISE_MAX``.

    **Exact, and free once ``knobs`` is in hand.** The predicate is the real one
    — rebuild the emitted params either side of the tap, through the same
    :func:`auto_knob_values` / :func:`auto_op_params` the recipe is built from —
    but the only *image* work it needs is the single
    :func:`measured_auto_knobs` pass the caller already paid for, so the twelve
    questions are pure dict arithmetic — measured at **0.145 ms** for all
    twelve against **~0.6 s** for a single recipe rebuild, which is why the
    editor's feedback POST could not afford two of them per tap and why this
    instead reports the whole set *before* any chip is tapped.)

    Note that an inert cue is still worth recording, and the caller still should:
    the taste profile is library-wide, so "less smoothing than you measured" is a
    real preference that will bite on a noisier target tomorrow. What is not true
    is that the tap changed *this* picture.

    ``median_fwhm`` is deliberately not a parameter: it reaches only the sharpen
    *radius*, which no cue touches, so it is identical either side of every tap
    and cannot affect the comparison.
    """
    from seestack.edit import auto_prefs

    base = auto_op_params(auto_knob_values(knobs, prefs, object_type, now))
    inert: list[str] = []
    for cue in auto_prefs.known_cues():
        after = auto_prefs.record_feedback(prefs, cue, object_type=object_type,
                                           now=now)
        if auto_op_params(auto_knob_values(knobs, after, object_type, now)) == base:
            inert.append(cue)
    return tuple(inert)


def inert_bias_params(knobs: dict[str, float],
                      prefs: dict | None,
                      object_type: str | None = None,
                      now: float | None = None) -> tuple[str, ...]:
    """The **stored** biases that cannot change this picture — the parameters whose
    taste leaves every op param :func:`auto_recipe` emits byte-for-byte as it would
    be without that bias at all.

    The sibling of :func:`inert_auto_cues`, asked of the taste the owner has
    already taught rather than of the next tap, because the editor makes two
    different claims about the same arithmetic. The chips row asks *"would one more
    step of this reach the recipe?"*; the "why Auto shifted" note asserts *"Auto is
    running with less smoothing for you"*, which is a claim about the taste that is
    in force now. On a deep clean stack — the owner's own shape — ``auto_recipe``
    measures ``denoise_strength`` 0.0, so a three-step "less smoothing" taste is
    clamped to the same 0.0 and no ``detail.denoise`` op is emitted either way: the
    note's claim is false about the picture under it, while the chip one line above
    is already marked and its tap already says so (v0.492.54, v0.492.56). The
    mirror holds on a very noisy stack, where the denoise is pinned at
    ``_AUTO_DENOISE_MAX`` and a "more noise reduction" taste adds nothing.

    **Exact and free**, for the same two reasons as :func:`inert_auto_cues`: the
    predicate is the emitted op params, rebuilt through the same
    :func:`auto_knob_values` / :func:`auto_op_params` the recipe itself is built
    from — so it cannot drift from it, and so it catches the clamps that are not in
    ``auto_prefs._PARAM_RANGE`` at all (``_AUTO_DENOISE_MAX`` runs *after* the
    taste) — and the only image work is the single :func:`measured_auto_knobs` pass
    the caller already made. One dict build per biased parameter, at most six.

    A bias is dropped from the comparison, never from the store: the taste is
    library-wide and the caller's job is to say so.
    """
    from seestack.edit import auto_prefs

    biases = auto_prefs.effective_biases(prefs, object_type, now)
    if not biases:
        return ()
    # The picture as it is now, read off the real profile — the thing the note is
    # about. ``profile_of_biases`` reproduces it exactly (``apply_profile`` reads
    # nothing but ``effective_biases``), which is what the "…_is_the_same_taste"
    # test pins, so the comparisons below differ from this in one bias and nothing
    # else.
    full = auto_op_params(auto_knob_values(knobs, prefs, object_type, now))
    inert: list[str] = []
    for param in biases:
        without = {p: step for p, step in biases.items() if p != param}
        if auto_op_params(auto_knob_values(
                knobs, auto_prefs.profile_of_biases(without))) == full:
            inert.append(param)
    return tuple(inert)


def auto_recipe(rgb: np.ndarray | None = None,
                median_fwhm: float | None = None,
                is_mosaic: bool = False,
                trim_crop: tuple[float, float, float, float] | None = None,
                prefs: dict[str, Any] | None = None,
                auto_crop: bool = True,
                coverage: np.ndarray | None = None,
                proxy_scale: float = 1.0,
                grain_ratio: float | None = None,
                catalog_family: str | None = None,
                look: str = LOOK_CLASSIC) -> Recipe:
    """One-click auto-process built from the image, not hardcoded.

    Always: background/gradient removal → photometric colour balance → a proper
    per-channel STF stretch (``tone.stretch`` mode ``stf``, the same algorithm as
    the proven ``autostretch``) → a gentle green-cast removal (SCNR) — the single
    most common OSC defect, which every built-in nebula preset also fixes. Then,
    only when warranted by the analysis: denoise (on linear data, before the
    stretch) at a *data-driven* strength scaled to the measured background noise,
    and a gentle sharpen sized to the target's *own* stars (median FWHM → radius,
    the same conversion the editor's sharpen-from-stars button uses). Rather than a
    hard noisy/clean switch (which made two near-identical stacks either side of the
    threshold produce visibly different results), the two *crossfade* across a band
    around the old threshold: a clean stack gets sharpen only, a very noisy one
    denoise only, and a mildly-noisy one a light touch of *both* — the denoise
    fading in and the sharpen fading out as the measured σ rises (see
    ``_noise_fraction``). Saturation lifts colour a touch at the end (after the
    green cast is gone, so it doesn't amplify it) — *scaled to the measured noise*
    so a noisy stack gets a gentler boost (less amplified chroma speckle) and a
    clean one the full lift. Finally a gentle **contrast curve** (``tone.curves``
    with ``auto=True``) is appended: like the built-in galaxy/nebula presets — but
    unlike the previously-flat general Auto recipe — it shapes the midtones, deriving
    a *data-driven* lift from its own stretched input at apply time (sky floor and
    highlight shoulder pinned on the identity, so it only gently lifts faint midtone
    structure without brightening the sky or blowing star cores).

    When ``is_mosaic`` is set (the stacker's authoritative union-canvas verdict,
    resolved by the caller), a ``background.level_coverage`` pass is prepended (on
    linear data, before the gradient fit) so uneven-overlap panel steps are
    equalised before anything else — the Seestar mosaic case, fixed without the
    user discovering the op. On a single-field stack it's skipped entirely, where
    it would be a no-op anyway.

    When ``trim_crop`` (fractional ``(x0, y0, x1, y1)`` bounds) is supplied — the
    largest well-covered rectangle of a mosaic's coverage map, from the same
    ``largest_covered_rect`` machinery the "Trim border" button uses — a
    ``geometry.crop`` to that rectangle is appended at the *end*, so the one-click
    result is cleanly framed instead of leaving the ragged, noisy low-coverage
    fringe of the union canvas. The caller passes it only for a mosaic where the
    trim is meaningful (``largest_covered_rect`` returns ``None`` on a full-frame
    result), so a single-field stack is never cropped. The crop runs last (after
    all tone/detail ops), which is safe and keeps the coverage-leveling op — which
    needs the native-geometry coverage map — operating on the uncropped frame.

    ``coverage`` is the run's per-pixel coverage map on the *proxy's* grid, when
    the caller has one. It is only ever a **measurement** input: it lets
    :func:`analyze_proxy` read the sky level off a plane with the mosaic's panel
    steps taken out — the same steps the prepended ``background.level_coverage``
    removes before the stretch runs — instead of letting them pull the stretch
    target down. It emits no op and changes nothing on a single-field stack
    (``None``, or one coverage level, ⇒ byte-for-byte today's recipe).

    ``auto_crop`` (default ``True`` — today's behaviour) is the owner's preference
    for that last step: some would rather keep the *whole* frame, ragged edges and
    all, than have Auto quietly reframe their picture. With it off the
    ``geometry.crop`` op is simply not emitted and **nothing else about the recipe
    changes** ("Trim border" is still there to crop by hand) — it is a framing
    preference and that is all it is. The caller still *measures* the trim
    rectangle either way, so ``analyze_auto_inputs`` can report what Auto would
    have trimmed, and every measurement below is read off the rectangle the trim
    keeps whichever way the preference points: the fringe is a worse description
    of this picture's sky than the picture is, with the trim off as much as with
    it on (:func:`measured_region` carries the measurement).

    ``proxy_scale`` is the stride ``build_proxy`` decimated this image by. It is
    a **measurement** input too, and reaches exactly one place: the archetype
    :func:`classify_target` keys the stored taste profile on, whose star/diffuse
    separator is a length on the sensor. ``1.0`` (the default, and what a caller
    with no proxy of its own should pass) leaves the recipe byte-for-byte what it
    was; with no ``prefs`` the classifier is not called at all.

    ``grain_ratio`` is the other half of that stride story and a **measurement**
    input too: it puts the noise σ read off a decimated proxy back on the
    full-resolution grid both noise bars (``_NOISE_LO``/``_NOISE_HI`` here and
    ``noise._SIGMA_FULL`` behind the denoise strength) were calibrated on. See
    :func:`analyze_proxy`; ``None``/``1.0`` ⇒ no correction, and an undecimated
    proxy is ``1.0`` by construction.

    ``catalog_family`` is the target's catalogue archetype
    (:func:`catalog_family`), and only ever narrows *which taste bucket* is read:
    a pixel verdict that contradicts it is treated as unsure
    (:func:`reconcile_with_catalog`). ``None`` ⇒ the verdict stands, as before.

    ``look`` picks the *finished* look (:data:`LOOK_FINISHED`, opt-in through
    the owner's "Auto look" setting) instead of today's screen stretch
    (:data:`LOOK_CLASSIC`, the default — byte-for-byte the recipe this has always
    built). See :func:`finished_auto_knobs` for what it changes and why; on a
    nebula-filled frame (:func:`seestack.edit.finished_look.nebula_cues`, never
    on a catalogued galaxy or cluster) it also uses the linked, dark-sky-anchored
    stretch and anchors the gradient fit's zero the same way.
    """
    # The steps are only measured *out* where the recipe actually takes them
    # out — ``background.level_coverage`` is emitted on a mosaic and nowhere
    # else — so ``is_mosaic`` decides both, in one place. A single-field stack's
    # Auto is byte-for-byte what it was, whatever map the caller supplies.
    # Measure the well-covered picture, whatever the border-trim preference says
    # (see :func:`measured_region`). When the trim runs, the fringe it deletes is
    # not part of the picture at all; when it does not, the fringe is still a
    # thin, one-to-three-subs-deep strip whose levels and grain describe how
    # ragged the canvas is rather than what the sky is doing, and every number
    # below is a claim about the sky.
    m_rgb, m_cov = measured_region(rgb, coverage, trim_crop)
    knobs = measured_auto_knobs(m_rgb, m_cov if is_mosaic else None,
                                grain_ratio=grain_ratio)
    object_type = None
    if prefs is not None and rgb is not None:
        # Per-object-type taste: classify this image (galaxy/nebula/cluster) so a
        # bias learned on one archetype only shifts that archetype. An unclassified
        # image (cls None) falls back to the global taste — see auto_prefs.
        #
        # The archetype is read off the same well-covered region every other
        # measurement here is, and for the same reason: ``classify_target``'s
        # signal threshold is a *global* ``6·sky_sigma``, so fringe grain lifts it
        # and hides faint diffuse structure in the **interior** too. Measured over
        # the engine's own 360 ragged four-panel canvases, the two regions
        # disagree on 5, every one of them a confident whole-canvas ``cluster``
        # against a kept-rectangle *nothing*
        # (``webapp.routers.editor.classify_run_measured`` carries that table).
        # The bucket is also library-wide while the preference is per-picture, so
        # letting it decide stranded a tap in a bucket Auto stops reading the
        # moment the fringe shrinks. This is the **read** side of that profile and
        # ``editor._classify_run`` is the write side; they have to answer by one
        # rule, so neither asks the preference.
        #
        # ``catalog_family`` (the target's catalogue archetype, when it has one)
        # vetoes a contradicting verdict through :func:`reconcile_with_catalog`,
        # and the write side applies the same veto — see that function.
        object_type = reconcile_with_catalog(
            classify_target(m_rgb, m_cov if is_mosaic else None,
                            proxy_scale=proxy_scale),
            catalog_family).get("cls")
    finished = look == LOOK_FINISHED
    linked = False
    if finished:
        from seestack.edit import finished_look as fl

        linked = fl.is_nebula_filled(fl.nebula_cues(m_rgb, proxy_scale),
                                     catalog_family)
        knobs = finished_auto_knobs(knobs, m_rgb, proxy_scale=proxy_scale)
    values = auto_knob_values(knobs, prefs, object_type)

    ops: list[tuple[str, dict]] = []
    if is_mosaic:
        # Equalise per-panel sky steps before the gradient fit — the coverage map
        # is loaded into the render context downstream, so on a single-field
        # export (no coverage) this op is a harmless no-op even if it slips in.
        ops.append(("background.level_coverage", {}))
    gradient: dict = {"mode": "luminance"}
    if linked:
        # The finished look on a nebula-filled frame: fit the gradient through the
        # real sky only (a lower envelope, per channel), the sky the linked
        # stretch below is anchored on.
        gradient["dark_sky_anchor"] = True
    ops += [
        ("background.final_gradient", gradient),
        ("tone.color_calibrate", {"mode": "gray_star"}),
    ]
    # Every tone/detail param below comes from one emitter — gate, rounding and
    # all — so "does a taste bias actually reach the recipe?" is answerable
    # without a second copy of this arithmetic (see :func:`auto_op_params`).
    emitted = auto_op_params(values, median_fwhm)
    if linked:
        emitted["tone.stretch"] = {**emitted["tone.stretch"], "linked": True}
    # Denoise (linear, before the stretch) once the crossfade calls for a
    # meaningful amount; skip a sub-step sliver so a near-clean stack carries no
    # no-op op.
    if "detail.denoise" in emitted:
        ops.append(("detail.denoise", emitted["detail.denoise"]))
    ops.append(("tone.stretch", emitted["tone.stretch"]))
    if "tone.scnr" in emitted:  # a bias can dial the green removal down to nothing
        ops.append(("tone.scnr", emitted["tone.scnr"]))
    ops.append(("tone.saturation", emitted["tone.saturation"]))
    # A gentle contrast curve — the built-in galaxy/nebula presets ship an S-curve,
    # but the general Auto recipe was the flat exception (denoise → stretch → SCNR →
    # saturation → sharpen, no contrast shaping). `auto=True` + the identity default
    # points make tone.curves derive a *data-driven* midtone lift from its own
    # (stretched) input at apply time — so it adapts to the actual stack rather than
    # a fixed shape — and fall back to a *sky-anchored* gentle S-curve when the data
    # offers no useful lift. Both branches keep the background and the highlight
    # shoulder on the identity (no sky brightening, no blown star cores), so it only
    # ever *gently* lifts faint structure above the noise. Scout-vetted on realistic
    # dim OSC stacks (2026-07-04); the "no sky brightening" half was only true of the
    # design, not the code, until v0.326.1 (see `seestack/edit/curve.py`).
    ops.append(("tone.curves", {"auto": True}))
    if "detail.sharpen" in emitted:  # sharpening clean data helps; noisy data hurts
        ops.append(("detail.sharpen", emitted["detail.sharpen"]))
    # Colour-blotch smoothing goes *last* among the tone/detail ops, deliberately.
    # It only ever rewrites colour (the luminance it returns is bit-identical to
    # its input), so running it after the saturation boost and the auto-contrast
    # curve means (a) it flattens the patchiness those two have already amplified
    # rather than a version of it that's about to be scaled up, and (b) it cannot
    # perturb the *data-driven* anchors ``tone.curves``/``detail.sharpen`` derive
    # at apply time — so every other part of Auto behaves exactly as it did.
    if "detail.chroma_denoise" in emitted:
        ops.append(("detail.chroma_denoise", emitted["detail.chroma_denoise"]))
    # Trim the ragged, low-coverage mosaic border last (after tone/detail ops), so
    # the auto result is cleanly framed. Only supplied when the trim is meaningful,
    # and only when the owner wants Auto to reframe at all (`auto_crop`).
    if trim_crop is not None and auto_crop:
        x0, y0, x1, y1 = trim_crop
        ops.append(("geometry.crop", {"x0": x0, "y0": y0, "x1": x1, "y1": y1}))
    return Recipe(ops=_ops(*ops))


def analyze_auto_inputs(
    rgb: np.ndarray | None = None,
    median_fwhm: float | None = None,
    is_mosaic: bool = False,
    trim_crop: tuple[float, float, float, float] | None = None,
    auto_crop: bool = True,
    coverage: np.ndarray | None = None,
    grain_ratio: float | None = None,
) -> dict[str, Any]:
    """The *measured cues* that drove the Auto recipe — the causal inputs behind
    each op, surfaced so the user sees Auto tuned itself to *their* data (not a
    fixed op list). Pure; reuses the exact same analysis ``auto_recipe`` consumes
    (``analyze_proxy`` + ``_noise_fraction`` + the FWHM→radius map + the trim
    rect) **on the same pixels** — the rectangle the recipe's own border trim
    keeps (:func:`measured_region`) — so the numbers reported here match the
    recipe it actually built, including ``coverage``, which must be passed here
    whenever it is passed to :func:`auto_recipe` or the reported sky level
    describes a different plane from the one the recipe's stretch target was
    chosen on.

    Every field is optional/nullable so it degrades gracefully: ``sky``/noise are
    ``None`` when the proxy can't be measured, ``median_fwhm`` is ``None`` when no
    solved stars gave a FWHM, and ``trim_fraction`` is ``None`` on a single-field
    (non-trimmed) stack. Values are rounded to the precision a UI would show.

    ``trim_fraction`` reports what the recipe *actually* trimmed, so with
    ``auto_crop`` off it is ``None`` even on a mosaic — matching the recipe, which
    is the whole point of this function. ``trim_fraction_available`` reports what
    the trim *would* have removed, so the UI can offer "Auto could trim 12% of
    ragged edge" without lying about what happened.

    ``grain_ratio`` must be passed here whenever it is passed to
    :func:`auto_recipe`, for the same reason ``coverage`` must: the reported σ
    would otherwise describe a different grid from the one the recipe's denoise
    was chosen on.
    """
    out: dict[str, Any] = {
        "sky": None,
        "sky_sigma": None,
        "noisy": None,
        "noise_fraction": None,
        "median_fwhm": (round(float(median_fwhm), 2)
                        if median_fwhm is not None and median_fwhm > 0 else None),
        "sharpen_radius": None,
        "is_mosaic": bool(is_mosaic),
        "trim_fraction": None,
        "trim_fraction_available": None,
        "auto_crop": bool(auto_crop),
    }
    # The steps are only measured *out* where the recipe actually takes them
    # out — ``background.level_coverage`` is emitted on a mosaic and nowhere
    # else — so ``is_mosaic`` decides both, in one place. A single-field stack's
    # Auto is byte-for-byte what it was, whatever map the caller supplies.
    # Mirrors ``auto_recipe``: the cues explain the recipe, so they are read off
    # the same pixels it measured — the kept rectangle whichever way the
    # border-trim preference points (see :func:`measured_region`). ``auto_crop``
    # still decides the two ``trim_fraction`` fields below, which report what the
    # recipe did rather than what it measured.
    m_rgb, m_cov = measured_region(rgb, coverage, trim_crop)
    if rgb is not None:
        a = analyze_proxy(m_rgb, m_cov if is_mosaic else None, grain_ratio)
        sky_sigma = float(a["sky_sigma"])
        out["sky"] = round(float(a["sky"]), 3)
        out["sky_sigma"] = round(sky_sigma, 4)
        out["noisy"] = bool(a["noisy"])
        out["noise_fraction"] = round(_noise_fraction(sky_sigma), 3)
    if median_fwhm is not None and median_fwhm > 0:
        # Only meaningful when a sharpen actually runs (clean/mildly-noisy data);
        # reported unconditionally here since it's the star size Auto *would* use.
        out["sharpen_radius"] = _sharpen_radius_from_fwhm(median_fwhm)
    if trim_crop is not None:
        x0, y0, x1, y1 = trim_crop
        kept = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        frac = round(max(0.0, 1.0 - kept), 3)
        out["trim_fraction_available"] = frac
        if auto_crop:
            out["trim_fraction"] = frac
    return out


# Plain-language phrase for each editor op the Auto recipe can emit — the Python
# mirror of the frontend's OP_PHRASES (autoSummary.ts), so an auto-edit applied by
# an *unattended* job (Process-target / reprocess-everything / watcher auto-stack)
# can stamp the same "what Auto did" note the interactive editor shows a user who
# clicks Auto. Keyed by op id; an unlisted op falls back to its raw id so it
# degrades gracefully as the op set changes.
_AUTO_OP_PHRASES: dict[str, str] = {
    "background.level_coverage": "evened out the mosaic panel brightness",
    "background.final_gradient": "flattened the background",
    "background.subtract": "removed the background gradient",
    "tone.color_calibrate": "balanced the colour",
    "detail.denoise": "reduced noise",
    "detail.chroma_denoise": "evened out the patchy sky colour",
    "tone.stretch": "applied a natural stretch",
    "tone.curves": "added a gentle contrast curve",
    "tone.scnr": "removed the green cast",
    "tone.saturation": "boosted colour saturation",
    "detail.sharpen": "sharpened detail",
    "detail.deconvolve": "deconvolved to recover sharpness",
    "geometry.crop": "trimmed the ragged mosaic border",
}


def _auto_num(n: float) -> str:
    """Compact number for the note: up to 2 decimals, no trailing-zero padding
    (0.101 → "0.1", 4.7 → "4.7", 1.05 → "1.05").

    The frontend's `fmt` (``components/editor/autoSummary.ts``) writes the same
    numbers into the same clause for the same picture — the editor's "what Auto
    did" note and the one an unattended job stamps on the History Info panel — so
    the pair is pinned from both sides against
    ``frontend/src/components/editor/autoNum.cases.json``
    (``tests/test_auto_summary_mirror.py``).

    **``floor(x + 0.5)``, not ``round()``**: Python rounds a half to *even* and
    JavaScript's ``Math.round`` rounds it *up*, so a measured 0.125 sky read
    "a ~0.12 sky" here and "a ~0.13 sky" in the editor — the same defect
    :func:`seestack.stackhealth._factor_label` was fixed for in v0.332.1, in a
    function whose docstring already claimed to mirror this one.

    **A positive value never renders as "0".** Two decimals is the right
    precision for a stretch target or a star size, but a *linear* stack's sky
    sits well below 0.01, so the bundled sample's measured 0.001 sky read
    "measured a ~0 sky" in the running app — which says the app measured
    nothing, one line above "stretched sky level 0.24". When two decimals round a
    positive
    number away, it falls back to three, which is exactly the precision
    ``analyze_auto_inputs`` carries (it rounds ``sky`` to 3 dp), so nothing below
    what was actually measured is ever invented."""
    value = float(n)
    r = math.floor(value * 100 + 0.5) / 100
    if r == 0 and value > 0:
        r = math.floor(value * 1000 + 0.5) / 1000
    return str(int(r)) if r == int(r) else str(r)


def _auto_cause_clause(analysis: dict[str, Any] | None) -> str | None:
    """The measured cues that drove the recipe, as a clause (no leading verb) —
    the Python mirror of the frontend's `autoCauseSentence`. Reads the nullable
    ``analyze_auto_inputs`` payload and lists only cues that were actually measured,
    returning ``None`` when none were (e.g. an unmeasurable proxy, no solved stars,
    a single-field stack)."""
    if not analysis:
        return None
    parts: list[str] = []
    sky = analysis.get("sky")
    if isinstance(sky, (int, float)):
        # "before stretching" is load-bearing, not decoration: this is the sky of
        # the **linear** stack the editor opens, and the value line one row below
        # reports the stretch's display-space *target* background ("stretched sky
        # level 0.24") — the same word for two quantities two orders of magnitude
        # apart, which read as a contradiction rather than a measurement and a
        # decision. Named apart on both sides; see the frontend's mirror.
        parts.append(f"a ~{_auto_num(sky)} sky before stretching")
    fwhm = analysis.get("median_fwhm")
    if isinstance(fwhm, (int, float)):
        parts.append(f"{_auto_num(fwhm)} px stars")
    noise = analysis.get("noise_fraction")
    if isinstance(noise, (int, float)) and noise > 0:
        parts.append("a noisy background" if noise >= 0.75 else "some background noise")
    trim = analysis.get("trim_fraction")
    if isinstance(trim, (int, float)) and trim >= 0.005:
        # `floor(x + 0.5)` is `Math.round`, which is what the frontend clause
        # uses — see :func:`_auto_num`. `round()` here made a 0.125 trim read
        # "12%" beside the editor's "13%" for one picture.
        parts.append(f"{math.floor(trim * 100 + 0.5)}% of ragged mosaic edge to trim")
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return f"{', '.join(parts[:-1])}, {parts[-1]}"


def auto_edit_summary(recipe: Recipe, analysis: dict[str, Any] | None = None) -> str | None:
    """A single plain-language note describing what the Auto recipe did (and, when
    measured, the data that drove it) — so an auto-edit applied silently by an
    unattended job can be shown on the History Info panel, matching the reasoning
    the interactive editor surfaces when a user clicks Auto themselves.

    Pure. Returns ``None`` when the recipe has no enabled ops (nothing to explain),
    so the caller simply stores nothing. e.g. "Auto-edited: flattened the
    background, balanced the colour, then sharpened detail · measured a ~0.1 sky,
    4.7 px stars, 12% of ragged mosaic edge to trim."
    """
    seen: set[str] = set()
    phrases: list[str] = []
    for op in recipe.ops:
        if not op.enabled:
            continue
        phrase = _AUTO_OP_PHRASES.get(op.id, op.id)
        if phrase in seen:
            continue
        seen.add(phrase)
        phrases.append(phrase)
    if not phrases:
        return None
    if len(phrases) == 1:
        did = phrases[0]
    elif len(phrases) == 2:
        did = f"{phrases[0]}, then {phrases[1]}"
    else:
        did = f"{', '.join(phrases[:-1])}, then {phrases[-1]}"
    note = f"Auto-edited: {did}"
    cause = _auto_cause_clause(analysis)
    if cause:
        note += f" · measured {cause}"
    return note + "."
