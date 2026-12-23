"""Tone & colour operations: stretch (the boundary), curves, levels, saturation,
white balance, SCNR (green removal), and photometric colour calibration."""

from __future__ import annotations

import numpy as np

from seestack.edit.registry import (
    EditContext, EditParam, OpSpec, as_rgb, finite_mask, luminance, register,
)

# ``gaia`` is retired (v0.418.0) and deliberately absent: it needed astroquery (in
# no dependency list, so absent from the shipped image) and a CDS network call,
# which AGENTS.md §1 declines as standing policy. Offering it meant a mode that
# silently did nothing. An old recipe naming it is coerced to the default by
# ``recipe.validate_ops``, and ``_color_calibrate`` degrades it explicitly too.
_MODE_CC = ["gray_star"]


# --- the single stretch boundary -------------------------------------------

def _stretch(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    from seestack.render.thumbnail import (
        asinh_stretch, autostretch, measure_stretch_stats,
    )

    src = as_rgb(rgb)
    mode = str(params.get("mode", "asinh"))
    # "Hold back highlights": 0 (the default) is byte-for-byte the historical
    # stretch; higher starts the highlight shoulder earlier so a bright galaxy /
    # nebula core keeps its gradient instead of blowing out to flat white. It
    # applies to both curves — the blow-out is a property of the shared shoulder,
    # not of the tone mapping above it.
    highlights = float(params.get("highlights", 0.0) or 0.0)
    # Both curves are anchored on the *whole picture's* robust sky level and
    # spread. Measured here they come from whatever array this render was handed,
    # which is right for the preview and the export (both are the whole frame) and
    # wrong for a render of one region — a crop of the bright core has a different
    # median, so it would come back stretched differently from the picture it was
    # cut out of. `ctx.fit` hands back the whole-image measurement when the caller
    # supplied one, and is a plain self-measurement otherwise (byte-for-byte the
    # historical stretch, pinned by a test).
    if mode == "stf" and bool(params.get("linked", False)):
        # The finished look's linked, dark-sky-anchored stretch (one black point
        # and one midtone for R, G and B; see ``seestack.edit.finished_look``).
        # Its anchor is a whole-picture measurement too, so it goes through
        # ``ctx.fit`` under its own name; the tile side is a full-resolution
        # length, so a decimated proxy reads the same patches of sky as the
        # export does.
        from seestack.edit.finished_look import (
            DARK_TILE_PX,
            linked_stf,
            measure_dark_sky,
        )

        dark = ctx.fit("linked_sky",
                       lambda: measure_dark_sky(src, ctx.scaled_px(DARK_TILE_PX)))
        out = linked_stf(src, target_bg=float(params.get("target_bg", 0.20)),
                         highlight_protect=highlights, stats=dark)
        out = as_rgb(out).copy()
        out[~finite_mask(src)] = np.nan
        return out
    stats = ctx.fit("stretch_stats", lambda: measure_stretch_stats(src))
    if mode == "stf":
        out = autostretch(src, target_bg=float(params.get("target_bg", 0.20)),
                          highlight_protect=highlights, stats=stats)
    else:
        out = asinh_stretch(src, stretch=float(params.get("stretch", 0.5)),
                            black=float(params.get("black", 0.35)),
                            highlight_protect=highlights, stats=stats)
    # asinh_stretch/autostretch fill uncovered (NaN) pixels with 0. Restore the
    # NaN so "no coverage" stays distinct from real black through the rest of the
    # pipeline: the histogram and Levels/gamma suggestions exclude it (no false
    # "shadows clipping" from a bin-0 spike, no biased black point on mosaics),
    # and the PNG/TIFF encoders fill it to black at the very end.
    out = as_rgb(out).copy()
    out[~finite_mask(src)] = np.nan
    return out


# --- nonlinear tone shapers (operate in display space [0,1]) ----------------

# The gentle fixed S-curve the auto-contrast fallback used to be, kept as the
# reference shape ``seestack.edit.curve.fallback_tone_curve`` reproduces at a sky
# of zero. It is no longer applied as-is: its lower point (0.25→0.20) sits *below*
# the sky of a typical stretched stack, so using it darkened the background by
# about a fifth whenever the data-driven suggestion declined. The fallback now
# anchors the same shoulder on the image's own measured sky instead.
_AUTO_CONTRAST_FALLBACK = [[0.0, 0.0], [0.25, 0.2], [0.75, 0.82], [1.0, 1.0]]


def _points_are_identity(pts) -> bool:
    """True iff ``pts`` is exactly the untouched identity default ``[[0,0],[1,1]]``.
    Auto-contrast only engages while the curve is still the identity line, so a
    hand-edited curve is never overridden. Defensive against a malformed list."""
    try:
        if len(pts) != 2:
            return False
        (x0, y0), (x1, y1) = pts[0], pts[1]
        return (abs(float(x0)) < 1e-6 and abs(float(y0)) < 1e-6
                and abs(float(x1) - 1.0) < 1e-6 and abs(float(y1) - 1.0) < 1e-6)
    except (TypeError, ValueError):
        return False


def _curves(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    pts = params.get("points") or [[0.0, 0.0], [1.0, 1.0]]
    # Auto-contrast: when enabled *and* the curve is still the untouched identity,
    # derive a gentle data-driven contrast curve from the image entering the op —
    # which is already display-space at this (nonlinear) pipeline position, exactly
    # what ``suggest_tone_curve`` expects. This lets the one-click Auto recipe (which
    # is a static op list built *before* the image is rendered) carry a contrast
    # curve that adapts to the actual stack at apply time, falling back to a fixed
    # gentle S-curve when the data offers no useful suggestion. A hand-edited curve
    # (non-identity points) always wins, so toggling auto never discards manual work.
    if params.get("auto") and _points_are_identity(pts):
        from seestack.edit.curve import fallback_tone_curve, suggest_tone_curve
        src = as_rgb(rgb)

        def _derive():
            suggested = suggest_tone_curve(src)
            # Both branches obey the same rule — never move the sky — so which side
            # of the suggestion's gate a stack falls on can't change its background.
            return suggested if suggested is not None else fallback_tone_curve(src)

        # The curve is anchored on the whole image's sky mode and median, so a
        # render of one region must be handed the *picture's* curve rather than
        # deriving a different one from a crop of it (see EditContext.fit).
        pts = ctx.fit("points", _derive)
    xs = np.array([p[0] for p in pts], dtype=np.float64)
    ys = np.array([p[1] for p in pts], dtype=np.float64)
    # A tone curve needs at least two control points spanning a range of x. A
    # single point (or an all-equal-x set) makes np.interp return a constant,
    # blanking the whole image to a flat tone — a degenerate hand-built/preset
    # recipe could otherwise silently destroy the picture. Treat it as identity.
    if xs.size < 2 or float(xs.max() - xs.min()) < 1e-6:
        return as_rgb(rgb)
    order = np.argsort(xs)
    xs, ys = xs[order], ys[order]
    grid = np.linspace(0.0, 1.0, 256)
    lut = np.interp(grid, xs, ys)  # monotone-ish piecewise-linear LUT
    out = as_rgb(rgb).copy()
    mask = finite_mask(out)
    for c in range(3):
        chan = out[..., c]
        chan[mask] = np.interp(np.clip(chan[mask], 0.0, 1.0), grid, lut)
    return out


def _levels(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    black = float(params.get("black", 0.0))
    white = float(params.get("white", 1.0))
    gamma = max(1e-3, float(params.get("gamma", 1.0)))
    # The black/white sliders are independent, so a user can drag white down to or
    # below black. That collapses the range to ~zero and hard-thresholds every
    # pixel to pure black/white — silently binarising the picture with no error.
    # Treat a degenerate/inverted (white <= black) range as identity, like the
    # single-point Curves guard, so a mis-set slider can't destroy the image.
    if white - black < 1e-3:
        return as_rgb(rgb)
    rng = white - black
    out = as_rgb(rgb).copy()
    mask = finite_mask(out)
    for c in range(3):
        chan = out[..., c]
        x = np.clip((chan[mask] - black) / rng, 0.0, 1.0)
        chan[mask] = x ** (1.0 / gamma)
    return out


def _saturation(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    amount = float(params.get("amount", 1.0))
    out = as_rgb(rgb).copy()
    lum = luminance(out)[..., None]
    # ``lum + amount·(out − lum)``, built in one buffer and written back where
    # covered without a boolean gather: the expression form held three temporary
    # canvases plus two gathered copies at once (4.7× the picture on a
    # full-resolution export). Byte-identical — IEEE multiply and add commute.
    sat = out - lum
    sat *= np.float32(amount)
    sat += lum
    np.clip(sat, 0.0, 1.0, out=sat)
    np.copyto(out, sat, where=finite_mask(out)[..., None])
    return out


def _white_balance(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    gains = np.array([
        float(params.get("r", 1.0)),
        float(params.get("g", 1.0)),
        float(params.get("b", 1.0)),
    ], dtype=np.float32)
    return as_rgb(rgb) * gains


def _neutralize_background(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    """Remove a residual colour cast by balancing each channel's *sky* level.

    Measures the robust per-channel sky-background median at render time (the same
    sky population the editor's "Sky background" read-out reports) and multiplies
    each channel by ``min_median / channel_median`` — driving every channel's sky
    to the darkest channel's level, so the background goes neutral grey. Targeting
    the *minimum* keeps every gain ``<= 1`` (it only ever darkens the off-channels),
    which neutralises with no highlight clipping. Meant to run in **display space**
    (add it after the stretch), where the read-out measures the cast; it's a plain
    per-channel gain so it's harmless either side.

    ``strength`` (0..1) blends the correction toward identity: 1.0 fully neutralises,
    lower keeps some of the original tint. NaN (no-coverage) pixels are preserved.
    Deriving the gains at render time (rather than baking fixed numbers) keeps the
    background neutral even as upstream ops change, exactly like the auto-contrast
    curve derives its shape from the image entering it."""
    from seestack.edit.histogram import sky_channel_medians

    strength = float(params.get("strength", 1.0))
    out = as_rgb(rgb).copy()
    if strength <= 0.0:
        return out
    # The sky's per-channel medians are a property of the whole frame; measured on
    # a region they describe that region's sky, so a crop would be neutralised
    # toward a different grey. `ctx.fit` reuses the whole-image measurement when
    # the caller supplied one (see EditContext.fit) and measures as before otherwise.
    medians = ctx.fit("sky_medians", lambda: sky_channel_medians(out))
    if medians is None:
        return out
    lo = min(medians)
    if not (lo > 0.0):  # can't scale toward a non-positive reference
        return out
    for c in range(3):
        m = medians[c]
        if not (m > 0.0):
            continue
        gain = 1.0 + strength * (lo / m - 1.0)  # in (0, 1], = 1 for the darkest channel
        out[..., c] *= np.float32(gain)
    return out


# Pixels of Gaussian smoothing used to estimate the green *excess* in the default
# (noise-protected) SCNR path. Wide enough that per-pixel chroma noise averages
# out (so a truly neutral but noisy sky isn't dragged magenta) while real green
# structure — always broader than a few px — survives and is still removed.
# This is a **full-resolution** pixel measure; see ``scnr_noise_sigma``.
_SCNR_NOISE_SIGMA = 3.0

# The smallest smoothing the decimated preview proxy is allowed to shrink to.
# Below ~1 px a Gaussian is dominated by its own centre tap, so the "smoothing"
# stops being smoothing and the estimator degenerates back towards the per-pixel
# one this path exists to replace — taking its magenta bias with it. Measured on
# a neutral noisy sky, as green wrongly removed (% of sky level): the unprotected
# per-pixel cap sits at **+2.05 %**, the export at **+0.20 %**, and an unfloored
# 1/proxy_scale reaches **+1.34 %** at proxy step 6 — two thirds of the way back
# to the estimator it replaced. The floor caps it at **+0.59 %**.
_SCNR_PROXY_SIGMA_FLOOR = 1.0


def scnr_noise_sigma(proxy_scale: float) -> float:
    """The green-excess smoothing radius, in pixels of a render at ``proxy_scale``.

    ``_SCNR_NOISE_SIGMA`` is a full-resolution measure, so on the decimated
    live-preview proxy it has to shrink by ``proxy_scale`` for the preview to
    estimate the excess over the same *physical* patch of sky as the export.
    Unscaled it did not, and the preview under-removed green wherever the cast
    had structure at all — measured on green knots a few pixels across, the
    preview took out **0.83x** the export's green at proxy step 2, **0.68x** at
    step 3 and **0.45x** at step 6, i.e. someone tuning ``amount`` on a mosaic
    preview saved a picture greener-corrected than the one they judged. Scaled,
    the same measurement lands at 1.00 / 1.00 / 0.83, and the whole-canvas
    divergence falls from 5.5-15.6 % to 0.3-5.5 %.

    Pure, so the tests can pin it. On the export (``proxy_scale <= 1``) this is
    ``_SCNR_NOISE_SIGMA`` exactly, so no saved picture moves by a bit.
    """
    return max(_SCNR_PROXY_SIGMA_FLOOR,
               _SCNR_NOISE_SIGMA / max(1.0, float(proxy_scale)))


def _scnr(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    """Subtractive chromatic noise reduction: pull the green channel down toward
    the neutral of red/blue (removes the green cast common on OSC nebulae).

    The classic per-pixel estimator caps green against the *raw* red/blue neutral
    (``min(G, neutral)``). On a truly neutral but noisy sky ``E[min(G, N)] < E[G]``
    whenever there is per-pixel noise, so the op *creates* a magenta cast
    proportional to the noise — measured −10 %..−15 % on a realistic S30 stack, a
    cast a beginner can't name or undo. The default now instead subtracts a
    *noise-suppressed* green excess: smooth green and the neutral before
    differencing so per-pixel noise cancels, while genuine (broad) green structure
    survives and is removed just as before. On a flat patch the two paths are
    identical. The old per-pixel behaviour stays available via ``protect_noise``
    off for anyone who wants it."""
    amount = float(params.get("amount", 0.8))
    out = as_rgb(rgb).copy()
    if amount <= 0.0:
        return out
    r, g, b = out[..., 0], out[..., 1], out[..., 2]
    neutral = np.maximum.reduce([r, b]) if str(params.get("mode", "average")) == "maximum" \
        else 0.5 * (r + b)
    if not bool(params.get("protect_noise", True)):
        capped = np.minimum(g, neutral)
        out[..., 1] = g + amount * (capped - g)
        return out
    # Noise-protected default: estimate the green excess from smoothed channels so
    # zero-mean per-pixel noise doesn't bias it (no more magenta sky). Smooth on a
    # NaN-filled copy and keep NaN gaps as NaN — never invent green over a mosaic
    # hole. Green is only ever *reduced* (excess clipped at 0), never added.
    # The radius is a full-res pixel measure shrunk for the proxy, so the preview
    # and the export estimate the excess over the same patch of sky — see
    # ``scnr_noise_sigma``. Identity on the export.
    from scipy.ndimage import gaussian_filter

    sigma = scnr_noise_sigma(float(ctx.proxy_scale))
    mask = finite_mask(out)
    g_fill = np.where(mask, g, np.nan)
    n_fill = np.where(mask, neutral, np.nan)
    g_med = float(np.nanmedian(g_fill)) if mask.any() else 0.0
    n_med = float(np.nanmedian(n_fill)) if mask.any() else 0.0
    g_s = gaussian_filter(np.where(mask, g, g_med).astype(np.float32),
                          sigma=sigma, mode="nearest")
    n_s = gaussian_filter(np.where(mask, neutral, n_med).astype(np.float32),
                          sigma=sigma, mode="nearest")
    excess = np.clip(g_s - n_s, 0.0, None)
    new_g = g - amount * excess  # g is NaN over gaps → stays NaN
    if ctx.stage == "nonlinear" or ctx.already_display:
        # Past the stretch the picture is display-space [0, 1], and the excess is
        # a *smoothed* estimate: on a pixel the STF pressed to black it is larger
        # than that pixel's own green, which went negative (measured −0.026). The
        # PNG/TIFF clip it back to 0 anyway, but the display-space FITS the
        # export stamps "[0,1]" carried it, and every later op received it. So
        # green bottoms out at 0 — what the picture already showed — or at its
        # own value if it arrived below 0 (never made worse). NaN stays NaN.
        new_g = np.where(new_g < 0.0, np.minimum(g, 0.0), new_g)
    out[..., 1] = new_g
    return out


def _color_calibrate(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    from seestack.post.color_cal import (
        DEFAULT_APERTURE_RADIUS_PX,
        DEFAULT_DETECT_FWHM_PX,
        MIN_APERTURE_RADIUS_PX,
        MIN_DETECT_FWHM_PX,
        MODE_GAIA,
        MODE_GRAY_STAR,
        ColorCalibrationOptions,
        ColorCalibrationResult,
        apply_scale,
        calibrate_color,
    )

    # ``gaia`` is retired (see MODE_GAIA in seestack.post.color_cal) and no surface
    # offers it; ``recipe.validate_ops`` already rewrites a stored value to the
    # default. A value that still arrives here — from a direct engine caller that
    # never went through the recipe validator — is passed straight through on
    # purpose: ``calibrate_color`` owns the retirement, solves gray-star and stamps
    # a note saying so, which is what reaches the editor's read-out. Rewriting it
    # here instead would make the degradation silent again.
    mode = str(params.get("mode", MODE_GRAY_STAR))
    # The star-detection geometry is in *full-resolution* pixels; on the decimated
    # preview proxy a 3 px star spans 3/proxy_scale px, so shrink both the finder's
    # FWHM and the photometry aperture by the same factor. Unscaled, the proxy hunted
    # for stars several times wider than any it contained, found too few, and fell
    # back to a *different white balance* than the export — a preview that lies about
    # the picture's colour, worst on the big mosaic canvases that decimate the most.
    # On the export (proxy_scale == 1) ``scaled_px`` is the identity, so nothing moves.
    opts = ColorCalibrationOptions(
        enabled=True, mode=mode,
        detect_fwhm_px=max(MIN_DETECT_FWHM_PX, ctx.scaled_px(DEFAULT_DETECT_FWHM_PX)),
        aperture_radius_px=max(MIN_APERTURE_RADIUS_PX,
                               ctx.scaled_px(DEFAULT_APERTURE_RADIUS_PX)),
    )
    # The white balance is solved from the *star field*, so it belongs to the whole
    # picture: a region holding a handful of stars (or none) would solve a different
    # balance, or fall back to background-neutral, and come back a different colour
    # from the picture it was cut out of. When the caller froze a whole-image solve
    # (see EditContext.fit) re-apply exactly those gains instead of re-solving —
    # which also skips the detection, by far the op's dominant cost.
    frozen: ColorCalibrationResult | None = ctx.frozen_fit("white_balance")
    if frozen is not None:
        result = frozen
        calibrated = apply_scale(rgb, result.scale_rgb)
    else:
        calibrated, result = calibrate_color(rgb, ctx.wcs, opts)
    ctx.record_fit("white_balance", result)
    # Record which white-balance path actually ran (star-based, background-neutral
    # fallback, or gave up) so a caller can tell the user whether their image was
    # really colour-calibrated. Best-effort, JSON-safe scalars only.
    ctx.record_note("tone.color_calibrate", {
        "mode_used": result.mode_used,
        "n_stars_used": int(result.n_stars_used),
        "notes": result.notes,
        # Scaling the geometry closes most of the gap, but a heavily-decimated proxy
        # can still hold too few resolvable stars for a star-based solve the export
        # will manage. When that happens the preview's colour genuinely is not the
        # export's, so say so (the editor captions it) instead of diverging silently.
        # ``proxy_scale > 1`` is the real condition, not ``is_proxy``: a small stack's
        # "proxy" is the full pixels undecimated, so a fallback there is the export's
        # own answer and there is nothing to warn about.
        # The requested mode is star-based (gray-star, or the retired gaia that now
        # resolves to it) while the outcome is not — i.e. it fell back to the
        # starless balance. ``calibrate_color`` never *reports* gaia as used, so
        # MODE_GAIA only ever appears on the requested side.
        "proxy_fallback": bool(
            ctx.is_proxy and ctx.proxy_scale > 1.0
            and mode in (MODE_GRAY_STAR, MODE_GAIA)
            and result.mode_used not in (MODE_GRAY_STAR, MODE_GAIA)
        ),
    })
    return calibrated


register(OpSpec(
    id="tone.color_calibrate", label="Color calibration", group="tone", glossary="colour-calibration",
    stage="linear", apply=_color_calibrate, proxy_safe=True,
    help="Photometric white balance from the colours of your own stars. Works offline.",
    # The MODE_* constants live in seestack.post.color_cal, which is imported
    # lazily inside _color_calibrate (it pulls photutils) — so spell the default
    # here, as the rest of this module's descriptors do.
    params=[EditParam("mode", "Mode", "enum", default="gray_star", options=_MODE_CC,
                      option_labels={"gray_star": "Gray-star (offline)"},
                      help="How to find neutral: the average star in a big enough sample "
                           "is close to white, so balancing your own stars to grey "
                           "removes the camera's colour cast. Nothing leaves your box.")],
))

register(OpSpec(
    id="tone.white_balance", label="White balance", group="tone", stage="linear",
    glossary="white-balance",
    apply=_white_balance, proxy_safe=True,
    help="Manual per-channel gain (applied to linear data).",
    params=[
        EditParam("r", "Red gain", "float", default=1.0, min=0.0, max=3.0, step=0.01,
                  help="Multiplier for the red channel. 1.0 = unchanged; raise to warm, "
                       "lower to cool. Prefer Color calibration for an automatic balance."),
        EditParam("g", "Green gain", "float", default=1.0, min=0.0, max=3.0, step=0.01,
                  help="Multiplier for the green channel. 1.0 = unchanged."),
        EditParam("b", "Blue gain", "float", default=1.0, min=0.0, max=3.0, step=0.01,
                  help="Multiplier for the blue channel. 1.0 = unchanged; raise to cool, "
                       "lower to warm."),
    ],
))

register(OpSpec(
    id="tone.neutralize_background", label="Neutralize background", group="tone",
    # The colour-calibration entry names this control as the after-the-stretch
    # half of the same job; there is one concept here, not two.
    glossary="colour-calibration",
    stage="nonlinear", apply=_neutralize_background, proxy_safe=True,
    help="Remove a residual colour cast from the sky by balancing each channel's "
         "background to the darkest — a display-space fix, so add it after the stretch.",
    params=[
        EditParam("strength", "Strength", "float", default=1.0, min=0.0, max=1.0, step=0.05,
                  help="How fully to neutralise the measured sky cast. 1.0 balances the "
                       "background to neutral grey; lower keeps some of the original tint."),
    ],
))

register(OpSpec(
    id="tone.stretch", label="Stretch", group="tone", stage="any", is_stretch=True, glossary="stretching",
    apply=_stretch, proxy_safe=True,
    help="Tone-map linear data to display. Asinh reveals faint detail naturally.",
    params=[
        EditParam("mode", "Curve", "enum", default="asinh", options=["asinh", "stf"],
                  option_labels={"asinh": "Asinh (manual)", "stf": "Auto (STF)"},
                  help="Asinh: manual strength/black point. STF: auto-stretch to a target sky level."),
        EditParam("stretch", "Strength", "float", default=0.5, min=0.0, max=1.0, step=0.01,
                  help="0 ≈ linear, 1 ≈ extreme faint lift.", depends_on="mode=asinh"),
        EditParam("black", "Black point", "float", default=0.35, min=0.0, max=1.0, step=0.01,
                  help="Higher darkens/cleans the sky.", depends_on="mode=asinh"),
        EditParam("target_bg", "STF sky level", "float", default=0.20, min=0.02, max=0.6,
                  step=0.01, depends_on="mode=stf",
                  help="Target background brightness for the auto-stretch (higher = brighter sky)."),
        EditParam("highlights", "Hold back highlights", "float", default=0.0,
                  min=0.0, max=1.0, step=0.05, group="advanced",
                  help="Compress the very brightest tones so a bright galaxy or nebula "
                       "core keeps its detail instead of washing out to flat white. "
                       "Your sky stays exactly where it is; on a very bright core the "
                       "midtones dim a little to make room for it. 0 = as before."),
        EditParam("linked", "Linked colour (anchored on dark sky)", "bool",
                  default=False, group="advanced", depends_on="mode=stf",
                  help="Stretch red, green and blue together, anchored on the "
                       "darkest patches of real sky instead of each colour's "
                       "average. Keeps a frame-filling nebula red and the sky "
                       "neutral, and \"Hold back highlights\" then holds the three "
                       "colours back together, so stars keep their colour. Off = "
                       "the original per-colour stretch."),
    ],
))

register(OpSpec(
    id="tone.curves", label="Curves", group="tone", stage="nonlinear", apply=_curves,
    glossary="curves",
    proxy_safe=True, help="Freeform tone curve over all channels.",
    params=[
        EditParam("points", "Curve", "curve", default=[[0.0, 0.0], [1.0, 1.0]]),
        EditParam("auto", "Auto contrast", "bool", default=False, group="advanced",
                  help="Derive a gentle contrast curve from your image — a subtle "
                       "midtone lift that keeps the sky dark and star cores intact. "
                       "Applies only while the curve is still the default straight "
                       "line; edit any point to take manual control."),
    ],
))

register(OpSpec(
    id="tone.levels", label="Levels", group="tone", stage="nonlinear", apply=_levels,
    glossary="levels",
    proxy_safe=True,
    help="Set where black and white fall and adjust midtone brightness — the classic "
         "black-point / white-point / gamma controls.",
    params=[
        EditParam("black", "Black point", "float", default=0.0, min=0.0, max=1.0, step=0.01,
                  help="Tones at or below this become pure black. Raise it to darken the "
                       "sky background; too high clips faint detail."),
        EditParam("white", "White point", "float", default=1.0, min=0.0, max=1.0, step=0.01,
                  help="Tones at or above this become pure white. Lower it to brighten, "
                       "but too low blows out star cores."),
        EditParam("gamma", "Midtones (gamma)", "float", default=1.0, min=0.1, max=5.0,
                  step=0.05,
                  help="Brighten (>1) or darken (<1) the midtones without moving black "
                       "or white. 1.0 = unchanged."),
    ],
))

register(OpSpec(
    id="tone.saturation", label="Saturation", group="tone", stage="nonlinear",
    glossary="saturation",
    apply=_saturation, proxy_safe=True, help="Boost or reduce colour, preserving luminance.",
    params=[EditParam("amount", "Amount", "float", default=1.0, min=0.0, max=3.0, step=0.05,
                      help="1.0 = unchanged, above 1 lifts colour, below 1 mutes it. "
                           "Try 1.1–1.3; too high looks garish and amplifies noise.")],
))

register(OpSpec(
    id="tone.scnr", label="SCNR (green removal)", group="tone", stage="any", glossary="scnr",
    apply=_scnr, proxy_safe=True, help="Remove the green colour cast on OSC nebulae.",
    params=[
        EditParam("amount", "Amount", "float", default=0.8, min=0.0, max=1.0, step=0.05,
                  help="How much of the excess green to remove. 0 = off, 1 = fully "
                       "neutralise. It can only reduce green, never add colour."),
        EditParam("mode", "Protect", "enum", default="average", options=["average", "maximum"],
                  option_labels={"average": "Average of red & blue",
                                 "maximum": "Maximum of red & blue"},
                  group="advanced",
                  help="How to cap green: to the average (stronger) or maximum (gentler) of red/blue."),
        EditParam("protect_noise", "Protect from noise", "bool", default=True,
                  group="advanced",
                  help="On (recommended): estimate the excess green from smoothed "
                       "channels so a noisy but neutral sky isn't turned magenta. "
                       "Off: the classic per-pixel cap (can add a faint magenta cast "
                       "to noisy skies)."),
    ],
))
