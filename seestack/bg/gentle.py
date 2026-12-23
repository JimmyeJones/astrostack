"""
Gentle per-frame sky model: one low-order surface (a tilt, or a tilt and a curve)
per colour channel, instead of the 128 px mesh.

Why it exists (roadmap 1.0, M2 item 1; audit ``engine.md`` I-1). The default
per-frame flatten fits ``Background2D`` on 128 px boxes. A box that small is a
high-pass filter: any nebula larger than a few boxes *is* the "background" as far
as the mesh can tell, and a single sub's object mask cannot see faint nebulosity
under its own noise to protect it. Measured, the mesh keeps 6–31 % of a nebula
larger than ~20′ and digs a dark bowl around it — and the S30's 2.1° field is
pointed at exactly those targets.

What a *per-frame* model actually has to remove is the light-pollution tilt,
which changes from sub to sub as the target crosses the sky. That is low-order,
and so is this model: a degree-1 (plane) or degree-2 (quadratic) polynomial per
channel. A plane cannot bend into a nebula, however large, so the nebula's
shape survives. Whatever curvature the sky really has (vignetting, with no
flats) stays in with "plane"; "quadratic" takes a soft bend out per sub, at some
cost to a very large nebula. Removing that curvature *after* stacking does not
escape the trade-off: measured on synthetic single fields, any automatic
curvature pass on the stack takes most of a soft nebula filling half the frame,
because without flats the two have the same shape to one field. Separating them
needs a learned flat (roadmap R4), so the choice is left to the owner's A/B.

How it is fitted, for speed and robustness on the per-frame hot path:

1. **Decimate.** Each channel is block-averaged ``_BLOCK``×``_BLOCK`` (NaN-aware,
   so a mosaic window's uncovered edge does not drag a block down). A 1080×1920
   sub becomes 135×240, and averaging 64 pixels cuts the noise 8×, which is what
   makes faint *extended* structure visible to the mask at all.
2. **Mask objects** on the decimated luminance: detrend by a robust plane,
   threshold at ``_MASK_SIGMA`` robust sigmas, dilate. Done twice, so a nebula
   big enough to tilt the first detrend is masked and refitted out of it.
3. **Fit** each channel's surface through per-tile *medians* of the unmasked
   blocks (a median is unbiased by the faint stars a mask misses), rejecting
   tiles that sit high — nebulosity the mask missed — and re-solving.
4. **Subtract** the surface evaluated at full resolution.

The fitted surface's own constant term is the sky level measured on sky tiles,
so there is no separate "zero the sky" step: the mesh path's whole-frame mode
estimate would read a frame-filling nebula as sky and subtract it right back.

Too little sky to fit a degree (a frame that is nearly all nebula, or nearly all
NaN) steps down to the next lower degree, and finally to a constant. A frame
with no sky at all is returned unchanged — never a guessed surface.
"""

from __future__ import annotations

import numpy as np

from seestack.bg.sky_poly import eval_poly_surface, poly_design

# StackOptions.background_model values. "mesh" is today's photutils Background2D
# flatten and the default; the two gentle models are opt-in.
MODEL_MESH = "mesh"
MODEL_PLANE = "plane"
MODEL_QUADRATIC = "quadratic"
GENTLE_DEGREES = {MODEL_PLANE: 1, MODEL_QUADRATIC: 2}
BACKGROUND_MODELS = (MODEL_MESH, MODEL_PLANE, MODEL_QUADRATIC)

# Decimation block (full-res px). 8 → noise /8, a 1080×1920 sub becomes 135×240.
_BLOCK = 8
# Coarse grid of robust sky samples the surface is fitted to (rows, cols are
# derived from the frame's aspect so tiles stay roughly square).
_TILE_COARSE_PX = 12
# A tile's median is trusted only if this share of its blocks is unmasked sky.
_TILE_MIN_FRAC = 0.3
# Object mask threshold on the decimated, detrended luminance (robust sigmas).
_MASK_SIGMA = 2.0
# Dilation of the coarse object mask, in blocks (2 → 16 full-res px), so the
# faint skirt of a nebula below the threshold stays out of the sky samples too.
# Applied to *extended* detections only (at least ``_EXTENDED_BLOCKS`` blocks):
# a star is one or two blocks, the tile median already shrugs it off, and
# dilating every star into a 40 px hole would mask a rich star field away.
_MASK_DILATE = 2
_EXTENDED_BLOCKS = 6
# Tile-rejection band of the robust fit (residual / robust sigma). Asymmetric on
# purpose: unmasked nebulosity only ever sits *above* the sky.
_REJECT_HIGH = 2.5
_REJECT_LOW = 3.0
_FIT_ITERS = 6
# A tile is also rejected when it sits this many of its *own* expected noise
# units (coarse noise / √blocks) above the fit. The spread-based test above
# cannot see a broad nebula skirt — the skirt *is* the spread — while a tile
# median's own noise is tiny (≈0.1 ADU on a Seestar sub), so a skirt standing a
# fraction of an ADU above the sky is caught here.
_TILE_NOISE_HIGH = 3.0
# …but never at the price of most of the fit: if the noise test would leave
# fewer than this share of the tiles, that iteration falls back to the spread
# test alone (a sky that is simply not a plane — curvature — is not nebula).
_MIN_KEEP_FRAC = 0.35


def _block_mean(plane: np.ndarray, block: int) -> np.ndarray:
    """NaN-aware ``block``×``block`` mean of a 2-D plane (partial edge blocks dropped)."""
    h, w = plane.shape
    bh, bw = h // block, w // block
    sub = plane[: bh * block, : bw * block]
    finite = np.isfinite(sub)
    vals = np.where(finite, sub, 0.0).astype(np.float32, copy=False)
    shape = (bh, block, bw, block)
    n = finite.reshape(shape).sum(axis=(1, 3), dtype=np.float32)
    s = vals.reshape(shape).sum(axis=(1, 3), dtype=np.float32)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = s / n
    out[n == 0] = np.nan
    return out


def _tile_samples(coarse: np.ndarray, include: np.ndarray, block: int,
                  full_h: int, full_w: int, counts: list[int] | None = None,
                  ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-tile medians of the included coarse blocks, positioned in the
    **full-resolution** normalised coordinates :func:`eval_poly_surface` uses.
    ``counts`` (optional) receives each sample's number of blocks."""
    bh, bw = coarse.shape
    # ~12-block tiles on a full sub (11×20 on 1080×1920); smaller on a small
    # frame, so it still gets ~8 tiles across its short side — enough for the
    # quadratic's 6 terms × 4 — instead of silently dropping to a constant.
    tile = max(3, min(_TILE_COARSE_PX, min(bh, bw) // 8))
    ny = max(2, int(round(bh / tile)))
    nx = max(2, int(round(bw / tile)))
    y_edges = np.linspace(0, bh, ny + 1).astype(int)
    x_edges = np.linspace(0, bw, nx + 1).astype(int)
    ok_all = include & np.isfinite(coarse)
    ys: list[float] = []
    xs: list[float] = []
    vals: list[float] = []
    for iy in range(ny):
        y0, y1 = y_edges[iy], y_edges[iy + 1]
        if y1 <= y0:
            continue
        for ix in range(nx):
            x0, x1 = x_edges[ix], x_edges[ix + 1]
            if x1 <= x0:
                continue
            ok = ok_all[y0:y1, x0:x1]
            n_ok = int(ok.sum())
            if n_ok < max(2, int(np.ceil(_TILE_MIN_FRAC * ok.size))):
                continue
            # Centre of the tile's footprint in full-resolution pixels: coarse
            # block i covers full rows [block·i, block·(i+1)).
            yc = (block * y0 + block * y1 - 1) * 0.5
            xc = (block * x0 + block * x1 - 1) * 0.5
            ys.append(yc / max(full_h - 1, 1) - 0.5)
            xs.append(xc / max(full_w - 1, 1) - 0.5)
            vals.append(float(np.median(coarse[y0:y1, x0:x1][ok])))
            if counts is not None:
                counts.append(n_ok)
    return (np.asarray(ys, dtype=np.float64), np.asarray(xs, dtype=np.float64),
            np.asarray(vals, dtype=np.float64))


def _robust_poly(ys: np.ndarray, xs: np.ndarray, vals: np.ndarray,
                 deg: int, tile_sigma: np.ndarray | None = None,
                 ) -> tuple[np.ndarray, int, np.ndarray] | None:
    """Robust least-squares polynomial through tile samples, stepping the degree
    down when there are too few samples. Returns ``(coef, deg_used, keep)`` —
    ``keep`` marks the tiles the final solve used — or None.

    ``tile_sigma`` (optional): each sample's expected noise, enabling the
    ``_TILE_NOISE_HIGH`` rejection of faint unmasked nebulosity."""
    for d in range(deg, -1, -1):
        n_terms = (d + 1) * (d + 2) // 2
        need = 1 if d == 0 else n_terms * 4
        if vals.size < need:
            continue
        if d == 0:
            return np.array([float(np.median(vals))]), 0, np.ones(vals.shape, dtype=bool)
        design = poly_design(ys, xs, d)
        keep = np.ones(vals.shape, dtype=bool)
        coef = None
        used = keep
        for _ in range(_FIT_ITERS):
            if int(keep.sum()) < need:
                break
            coef, *_ = np.linalg.lstsq(design[keep], vals[keep], rcond=None)
            used = keep
            resid = vals - design @ coef
            kept = resid[keep]
            sigma = 1.4826 * float(np.median(np.abs(kept - np.median(kept))))
            if not np.isfinite(sigma) or sigma <= 0.0:
                break
            new_keep = (resid < _REJECT_HIGH * sigma) & (resid > -_REJECT_LOW * sigma)
            if tile_sigma is not None:
                strict = new_keep & (resid < _TILE_NOISE_HIGH * tile_sigma)
                if int(strict.sum()) >= max(need, int(_MIN_KEEP_FRAC * vals.size)):
                    new_keep = strict
            if np.array_equal(new_keep, keep):
                break
            keep = new_keep
        if coef is not None:
            return coef, d, used
    return None


def _coarse_object_mask(luma_c: np.ndarray, block: int, h: int, w: int) -> np.ndarray:
    """Objects (stars, nebulosity) on the decimated luminance; True = not sky."""
    from scipy.ndimage import binary_dilation, label

    from seestack.core.skystats import sigma_clipped_stats_finite

    finite = np.isfinite(luma_c)
    obj = ~finite
    bh, bw = luma_c.shape
    yy = ((block * np.arange(bh) + (block - 1) * 0.5) / max(h - 1, 1) - 0.5)
    xx = ((block * np.arange(bw) + (block - 1) * 0.5) / max(w - 1, 1) - 0.5)
    for _ in range(2):
        ys, xs, vals = _tile_samples(luma_c, ~obj, block, h, w)
        fit = _robust_poly(ys, xs, vals, 1)
        if fit is None:
            break
        coef, d, _ = fit
        trend = np.full(luma_c.shape, coef[0], dtype=np.float64)
        if d >= 1:
            trend = trend + coef[1] * xx[None, :] + coef[2] * yy[:, None]
        resid = luma_c - trend
        sky = np.where(obj, np.nan, resid)
        _, med, std = sigma_clipped_stats_finite(sky, sigma=3.0, maxiters=5)
        if not (np.isfinite(med) and np.isfinite(std) and std > 0):
            break
        hits = np.where(finite, resid, -np.inf) > (med + _MASK_SIGMA * std)
        if _MASK_DILATE > 0 and hits.any():
            labels, n_found = label(hits)
            if n_found:
                extended = np.bincount(labels.ravel()) >= _EXTENDED_BLOCKS
                extended[0] = False
                ext = extended[labels]
                if ext.any():
                    hits = hits | binary_dilation(ext, iterations=_MASK_DILATE)
        obj = hits | ~finite
    return obj


def _tile_noise(coarse: np.ndarray, sky: np.ndarray, counts: list[int]) -> np.ndarray | None:
    """Expected noise of each tile median: the coarse frame's robust pixel noise
    (measured block-to-block on sky) × 1.2533 / √(blocks in the tile)."""
    from scipy.ndimage import median_filter

    if not counts:
        return None
    filled = np.where(np.isfinite(coarse), coarse, np.nanmedian(coarse))
    hp = (coarse - median_filter(filled, size=3, mode="nearest"))[sky & np.isfinite(coarse)]
    if hp.size < 16:
        return None
    sigma = 1.4826 * float(np.median(np.abs(hp - np.median(hp))))
    if not np.isfinite(sigma) or sigma <= 0:
        return None
    return 1.2533 * sigma / np.sqrt(np.asarray(counts, dtype=np.float64))


def fit_gentle_sky(rgb: np.ndarray, deg: int) -> list[np.ndarray | None]:
    """The fitted full-resolution sky surface per channel (``None`` = no fit)."""
    h, w = rgb.shape[:2]
    block = _BLOCK
    if min(h, w) // block < 8:
        block = max(1, min(h, w) // 8)
    coarse = [_block_mean(rgb[..., c], block) for c in range(3)]
    luma_c = 0.299 * coarse[0] + 0.587 * coarse[1] + 0.114 * coarse[2]
    obj = _coarse_object_mask(luma_c, block, h, w)
    # Which sky tiles to trust is decided once, on the luminance, and the same
    # tiles then serve every channel: three independent rejections can each drop
    # a different set of nebula-touched tiles, which shifts the channels' levels
    # by different amounts — a colour cast across the frame.
    counts: list[int] = []
    ys, xs, luma_vals = _tile_samples(luma_c, ~obj, block, h, w, counts)
    fit = _robust_poly(ys, xs, luma_vals, deg,
                       tile_sigma=_tile_noise(luma_c, ~obj, counts))
    if fit is None:
        return [None, None, None]
    _, d, keep = fit
    design = poly_design(ys[keep], xs[keep], d)
    surfaces: list[np.ndarray | None] = []
    for c in range(3):
        cy, cx, vals = _tile_samples(coarse[c], ~obj, block, h, w)
        if vals.shape != luma_vals.shape or not np.array_equal(cy, ys) \
                or not np.array_equal(cx, xs):
            # A channel with its own NaN pattern (not expected from a debayer)
            # gets its own robust fit rather than misaligned tiles.
            own = _robust_poly(cy, cx, vals, deg)
            surfaces.append(None if own is None else eval_poly_surface(own[0], h, w, own[1]))
            continue
        coef, *_ = np.linalg.lstsq(design, vals[keep], rcond=None)
        surfaces.append(eval_poly_surface(coef, h, w, d))
    return surfaces


def subtract_gentle_background(rgb: np.ndarray, deg: int) -> np.ndarray:
    """Subtract a robust degree-``deg`` sky surface from each channel.

    Returns a new float32 array. NaN pixels stay NaN (no coverage). If *any*
    channel cannot be fitted the frame is returned un-flattened rather than
    partly flattened — the same all-or-nothing rule the mesh path keeps, because
    flattening two channels of three is a colour cast stacking does not average
    out.
    """
    out = rgb.astype(np.float32, copy=True)
    surfaces = fit_gentle_sky(out, deg)
    if any(s is None for s in surfaces):
        return out
    for c in range(3):
        out[..., c] -= surfaces[c]
    return out
