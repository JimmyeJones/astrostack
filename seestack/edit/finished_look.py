"""The pieces behind Auto's opt-in **"Finished"** look.

Today's Auto is a *screen* stretch: STF pins every channel's own frame median to
grey, so a deep stack is stretched until its noise is as visible as a thin one's,
and on a frame that is mostly nebula it pins the *nebula* to neutral grey — the
true sky comes out teal, stars cyan and Hα pink
(``docs/audit/2026-11-26/editor.md`` §2 items 1–2, defect 2). This module holds
what the finished look needs instead, each piece opt-in and inert unless a recipe
asks for it:

* :func:`measure_dark_sky` — the sky read off the **darkest tiles** of the frame,
  per channel, rather than off each channel's frame median;
* :func:`linked_stf` — one black point and one midtone for R, G and B, anchored on
  that dark sky (each channel's dark-sky pedestal is taken out first, so the real
  sky lands neutral and the nebula keeps its own colour);
* :func:`reanchor_on_luminance` — "Hold back highlights" applied to the picture's
  *brightness* and the three channels scaled together, so the shoulder can no
  longer tint a star (audit defect 6);
* :func:`nebula_fill` — how much of the frame is diffuse, coloured signal, the
  cue Auto uses to pick the linked stretch (and that must stay quiet on a galaxy
  or a star cluster).

Engine-side and pure numpy/scipy. NaN = uncovered everywhere, excluded from every
statistic and kept NaN-shaped in every output.
"""

from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

#: Side of a dark-sky tile, in **full-resolution** pixels (callers on a decimated
#: proxy pass ``tile_px / proxy_scale``).
DARK_TILE_PX = 64
#: The share of the frame's tiles, darkest first, that count as "the sky".
DARK_TILE_SHARE = 0.10
#: Luminance weights used for the brightness the shoulder is applied to.
_LUM_W = (0.2126, 0.7152, 0.0722)
#: How many values at most the normalisation percentile is read from (an even
#: stride over the covered pixels) — the percentile of a strided sample is stable
#: to well under a display level and keeps a full-resolution export cheap.
_HI_SAMPLE = 1 << 20


#: Where the linked stretch puts black, in dark-sky σ below the sky. The
#: per-channel STF uses −2σ of each channel's *whole-frame* MAD, which stars and
#: nebula inflate well past the sky's own noise; the linked stretch reads σ off
#: the dark sky alone, so the same −2 would stretch the sky's grain harder than
#: the classic look does. −3 puts the visible sky grain back where the per-channel
#: stretch's effective black point leaves it (display grain ≈ target·(1−target)/3).
LINKED_SIGMA_FACTOR = -3.0


class DarkSky(NamedTuple):
    """The dark-sky anchor of one picture (linear units of the array measured)."""

    sky: tuple[float, float, float]   # per-channel median of the darkest tiles
    sigma: float                      # luminance noise σ inside those tiles
    hi: float                         # 99.5th pct of (value − sky), all channels
    n_tiles: int


def _tile_grid(plane: np.ndarray, t: int) -> np.ndarray:
    h, w = plane.shape
    nr, nc = h // t, w // t
    return plane[:nr * t, :nc * t].reshape(nr, t, nc, t).swapaxes(1, 2).reshape(nr, nc, t * t)


def _tile_size(h: int, w: int, tile_px: float) -> int:
    t = int(round(tile_px))
    # At least eight tiles across the short side — a small picture still needs
    # enough sky tiles for the envelope's surface (measured: a 270×480 nebula
    # frame at 64 px tiles kept 3-5 sky tiles and fitted a constant that left the
    # true sky 14e-4 off in red; at 33 px it keeps dozens) — and never below
    # 8 px, so a tile holds enough pixels for a median that a star cannot move.
    return max(8, min(t, h // 8, w // 8))


def dark_tiles(lum: np.ndarray, tile_px: float = DARK_TILE_PX,
               share: float = DARK_TILE_SHARE) -> tuple[np.ndarray, int]:
    """Boolean ``(nr, nc)`` selection of the darkest fully covered tiles of
    ``lum``, and the tile side used. Empty selection when nothing is covered."""
    h, w = lum.shape
    t = _tile_size(h, w, tile_px)
    if h < t or w < t:
        return np.zeros((0, 0), dtype=bool), t
    grid = _tile_grid(lum, t)
    covered = np.isfinite(grid).all(axis=2)
    med = np.full(covered.shape, np.inf, dtype=np.float64)
    if covered.any():
        med[covered] = np.median(grid[covered], axis=1)
    n_ok = int(covered.sum())
    pick = np.zeros(covered.shape, dtype=bool)
    if n_ok == 0:
        return pick, t
    k = max(1, int(round(n_ok * share)))
    order = np.argsort(med, axis=None, kind="stable")[:k]
    pick.flat[order] = True
    return pick, t


def _robust_sigma(v: np.ndarray) -> float:
    med = np.median(v)
    return float(1.4826 * np.median(np.abs(v - med)))


def measure_dark_sky(rgb: np.ndarray, tile_px: float = DARK_TILE_PX) -> DarkSky | None:
    """The :class:`DarkSky` anchor of a linear ``(H, W, 3)`` picture, or ``None``
    when it has too little covered area to say."""
    a = np.asarray(rgb, dtype=np.float32)
    if a.ndim != 3 or a.shape[2] < 3:
        return None
    lum = a[..., :3].mean(axis=2)
    pick, t = dark_tiles(lum, tile_px)
    if pick.size == 0 or not pick.any():
        return None
    sky = []
    for c in range(3):
        grid = _tile_grid(a[..., c], t)
        sky.append(float(np.median(grid[pick])))
    lgrid = _tile_grid(lum, t)[pick]
    # The median of the per-tile σ, so a residual gradient *between* tiles is not
    # counted as grain.
    sigma = float(np.median([_robust_sigma(row) for row in lgrid]))
    if not math.isfinite(sigma) or sigma <= 0:
        sigma = float(np.std(lgrid)) or 1e-6
    finite = np.isfinite(a[..., :3]).all(axis=2)
    vals = a[..., :3][finite]
    if vals.shape[0] == 0:
        return None
    step = max(1, vals.shape[0] // _HI_SAMPLE)
    sample = vals[::step] - np.asarray(sky, dtype=np.float32)[None, :]
    hi = float(np.percentile(sample, 99.5))
    if not math.isfinite(hi) or hi <= 0:
        hi = float(np.max(sample))
    if not math.isfinite(hi) or hi <= 0:
        return None
    return DarkSky((sky[0], sky[1], sky[2]), sigma, hi, int(pick.sum()))


def reanchor_on_luminance(out: np.ndarray, finite: np.ndarray, *,
                          knee_display: float, anchor: float,
                          headroom: float) -> np.ndarray:
    """"Hold back highlights" on the picture's **brightness**, in place.

    The same three-band remap as ``thumbnail._reanchor_highlights`` — sky and
    below untouched, midtones compressed, the shoulder expanded onto
    ``headroom`` — but computed once on the luminance and applied to R, G and B
    as **one** factor, so a star's colour ratios survive it. Applied per channel
    (the historical knob), a channel whose own curve put its shoulder elsewhere
    is moved by a different amount, which is how the knob tinted stars
    green-cyan on a nebula frame. Any channel the common factor would lift past
    white is brought back by scaling the pixel's three channels together.
    """
    from seestack.render.thumbnail import _reanchor_highlights

    if headroom <= 0.0:
        return out
    lum = (_LUM_W[0] * out[..., 0] + _LUM_W[1] * out[..., 1]
           + _LUM_W[2] * out[..., 2])
    move = finite & (lum > anchor)
    if not move.any():
        return out
    lv = lum[move]
    new = _reanchor_highlights(lv, knee_display=knee_display, anchor=anchor,
                               headroom=headroom)
    if new is lv:
        return out
    factor = new / np.maximum(lv, 1e-9)
    px = out[move] * factor[:, None]
    peak = px.max(axis=1)
    over = peak > 1.0
    if over.any():
        px[over] /= peak[over][:, None]
    out[move] = np.clip(px, 0.0, 1.0)
    return out


def linked_stf(rgb: np.ndarray, *, target_bg: float = 0.11,
               highlight_protect: float = 0.0, stats: DarkSky | None = None,
               sigma_factor: float = LINKED_SIGMA_FACTOR) -> np.ndarray:
    """A linked, dark-sky-anchored STF stretch of linear ``rgb``.

    Each channel's dark-sky level is subtracted (so the true sky is neutral), the
    three are normalised by **one** scale, and one shadow point and one midtone
    transfer — chosen so the dark sky lands on ``target_bg`` — are applied to all
    three. Unlike the per-channel STF, nothing here pins a channel's *frame
    median* (which on a nebula-filled frame is the nebula) to grey, so emission
    keeps its colour and a star's colour ratios are those of the data.

    ``highlight_protect`` is the "Hold back highlights" strength, applied on
    luminance (:func:`reanchor_on_luminance`) after the same knee/rolloff the
    historical stretch uses. Uncovered pixels come back as 0, like
    ``autostretch`` (the op restores the NaN).
    """
    from seestack.render.thumbnail import (
        _HIGHLIGHT_SKY_GUARD_SIGMA,
        _highlight_headroom_for,
        _highlight_rolloff,
        _midtones_for,
        _mtf,
        highlight_knee_for,
    )

    img = np.asarray(rgb, dtype=np.float32)
    if img.ndim == 2:
        img = np.stack([img, img, img], axis=-1)
    img = img[..., :3]
    st = stats if stats is not None else measure_dark_sky(img)
    out = np.zeros(img.shape, dtype=np.float32)
    finite = np.isfinite(img).all(axis=2)
    if st is None or not finite.any():
        return out
    knee = highlight_knee_for(highlight_protect)
    headroom = _highlight_headroom_for(highlight_protect)
    sig_n = st.sigma / st.hi
    shadows = sigma_factor * sig_n                  # below the sky (sky → 0)
    rng = max(1.0 - shadows, 1e-6)
    x_sky = max((0.0 - shadows) / rng, 1e-6)
    m = _midtones_for(x_sky, target_bg)
    vals = img[finite]                               # (n, 3) copy
    vals -= np.asarray(st.sky, dtype=np.float32)[None, :]
    vals /= np.float32(st.hi)
    vals -= np.float32(shadows)
    vals /= np.float32(rng)
    vals = _highlight_rolloff(vals, knee, in_place=True)
    vals = _mtf(vals, m, in_place=True)
    np.clip(vals, 0.0, 1.0, out=vals)
    out[finite] = vals
    if headroom > 0.0:
        sky_ceiling = (_HIGHLIGHT_SKY_GUARD_SIGMA * sig_n - shadows) / rng
        reanchor_on_luminance(
            out, finite,
            knee_display=float(_mtf(knee, m)),
            anchor=float(_mtf(min(sky_ceiling, knee), m)),
            headroom=headroom)
    return out


class SkyEnvelope(NamedTuple):
    """A per-channel polynomial sky surface on normalised ``(y, x)`` in [0, 1] —
    small and resolution-free, so a preview and its export subtract the same
    surface whatever their pixel grids."""

    degree: int
    coefs: tuple[tuple[float, ...], ...]   # one tuple per channel
    n_tiles: int


def _poly_terms(y: np.ndarray, x: np.ndarray, deg: int) -> np.ndarray:
    cols = [np.ones_like(y)]
    if deg >= 1:
        cols += [y, x]
    if deg >= 2:
        cols += [y * y, x * y, x * x]
    return np.stack(cols, axis=-1)


def _fit_poly(y: np.ndarray, x: np.ndarray, v: np.ndarray, deg: int) -> np.ndarray:
    a = _poly_terms(y, x, deg)
    coef, *_ = np.linalg.lstsq(a, v, rcond=None)
    return coef


def sky_envelope(rgb: np.ndarray, tile_px: float = DARK_TILE_PX) -> SkyEnvelope | None:
    """Fit the sky gradient through the **real sky only**, per channel.

    A gradient fit that reads "sky" as everything its object mask misses fits
    the nebula on a nebula-filled frame: measured on the synthetic nebula scene
    (``tests/lookscenes.py``), the shipped fit left the true sky's red at
    −12, −10 and −39 ×1e-4 in the three thirds of the frame (σ 9e-4), so no
    single per-channel offset could make it neutral. This fits a **lower
    envelope** instead: tile medians (a star cannot move a median), a low-order
    surface through them, and every tile sitting clearly *above* that surface
    rejected and the surface refitted, until nothing changes — nebula is always
    above the sky, so it is peeled off from the top and the surface settles on
    the sky underneath. Each channel then gets its own surface through the same
    sky tiles. Degree 2 when enough sky tiles survive, else 1, else a constant.
    ``None`` when the frame has too little covered area.
    """
    a = np.asarray(rgb, dtype=np.float32)
    if a.ndim != 3 or a.shape[2] < 3:
        return None
    h, w = a.shape[:2]
    t = _tile_size(h, w, tile_px)
    if h < 2 * t or w < 2 * t:
        return None
    lum = a[..., :3].mean(axis=2)
    lgrid = _tile_grid(lum, t)
    covered = np.isfinite(lgrid).all(axis=2)
    if int(covered.sum()) < 6:
        return None
    nr, nc = covered.shape
    yy, xx = np.mgrid[0:nr, 0:nc].astype(np.float64)
    yc = ((yy + 0.5) * t / h)[covered]
    xc = ((xx + 0.5) * t / w)[covered]
    # Per-channel tile medians: emission is often in one channel only (Hα is
    # red), so a tile is sky only if it is not above the surface in *any*.
    cmed = np.stack([np.median(_tile_grid(a[..., c], t)[covered], axis=1)
                     for c in range(3)], axis=1).astype(np.float64)
    floors = []
    for c in range(3):
        g = _tile_grid(a[..., c], t)[covered]
        pix_sigma = float(np.median([_robust_sigma(r) for r in g]))
        # A tile median's own noise (≈1.25σ/√n); the rejection never tightens
        # past a few of these, so a clean sky keeps nearly all its tiles.
        floors.append(3.0 * 1.2533 * pix_sigma / t)
    n_all = cmed.shape[0]
    # Never fewer sky tiles than this: a handful of tiles can only carry a
    # constant, and a constant cannot follow a light-pollution gradient.
    n_min = min(n_all, max(12, int(round(0.10 * n_all))))
    lmed = cmed.mean(axis=1)
    keep = np.ones(n_all, dtype=bool)
    for it in range(25):
        n_keep = int(keep.sum())
        deg = 2 if n_keep >= 24 else (1 if n_keep >= 8 else 0)
        terms = _poly_terms(yc, xc, deg)
        if it < 2:
            # Walk down first: nebula only ever sits *above* the sky, so the
            # lower half of the tiles (by brightness) is a better sky than the
            # whole frame. A plane only, to settle the level before the curvature.
            d1 = min(deg, 1)
            t1 = _poly_terms(yc, xc, d1)
            r = lmed - t1 @ _fit_poly(yc[keep], xc[keep], lmed[keep], d1)
            new = keep & (r <= np.median(r[keep]))
            if int(new.sum()) < n_min:
                new = np.zeros_like(keep)
                new[np.argsort(r)[:n_min]] = True
            keep = new
            continue
        # How far above the surface each tile sits, in units of the sky's own
        # scatter — read off the side nebula cannot reach (the tiles *below*
        # the surface), mirrored — and of a tile median's own noise.
        excess = np.zeros(n_all)
        for c in range(3):
            coef = _fit_poly(yc[keep], xc[keep], cmed[keep, c], deg)
            resid = cmed[:, c] - terms @ coef
            below = resid[keep & (resid < 0)]
            scale = (float(1.4826 * np.median(np.abs(below))) if below.size >= 3
                     else 0.0)
            excess = np.maximum(excess, resid / (2.5 * max(scale, floors[c])))
        new = excess < 1.0
        if int(new.sum()) < n_min:
            new = np.zeros_like(keep)
            new[np.argsort(excess)[:n_min]] = True
        if np.array_equal(new, keep):
            break
        keep = new
    n_keep = int(keep.sum())
    if n_keep < 3:
        return None
    deg = 2 if n_keep >= 24 else (1 if n_keep >= 8 else 0)
    coefs = tuple(tuple(float(v) for v in _fit_poly(yc[keep], xc[keep], cmed[keep, c], deg))
                  for c in range(3))
    return SkyEnvelope(deg, coefs, n_keep)


def subtract_sky_envelope(rgb: np.ndarray, env: SkyEnvelope) -> np.ndarray:
    """``rgb`` minus ``env``'s per-channel surface (NaN stays NaN)."""
    a = np.asarray(rgb, dtype=np.float32)
    h, w = a.shape[:2]
    y = ((np.arange(h, dtype=np.float32) + 0.5) / h)[:, None]
    x = ((np.arange(w, dtype=np.float32) + 0.5) / w)[None, :]
    out = a.copy()
    for c in range(3):
        k = env.coefs[c]
        surf = np.full((h, w), k[0], dtype=np.float32)
        if env.degree >= 1:
            surf += np.float32(k[1]) * y + np.float32(k[2]) * x
        if env.degree >= 2:
            surf += (np.float32(k[3]) * y * y + np.float32(k[4]) * x * y
                     + np.float32(k[5]) * x * x)
        out[..., c] -= surf
    return out


# --- "is this frame mostly nebula?" -----------------------------------------

#: Share of the frame that has to be diffuse signal before the linked stretch is
#: chosen. A galaxy on the S30's 2.1° field covers a few percent; even M31, the
#: largest, is a long thin ellipse and the catalogue veto below covers it.
NEBULA_FILL_MIN = 0.35
#: …and that signal has to be **coloured** (emission), measured as the median
#: chroma of the diffuse tiles relative to their brightness above the sky.
NEBULA_CHROMA_MIN = 0.45


def nebula_fill(rgb: np.ndarray, tile_px: float = DARK_TILE_PX) -> dict[str, float]:
    """How nebula-filled a linear picture is.

    Returns ``{"fill": share of tiles carrying diffuse signal, "chroma": that
    signal's median colourfulness}``. A tile counts as diffuse signal when its
    median luminance (a star cannot move a median) sits more than one pixel-σ
    above the dark-sky level; the chroma is ``(max − min)/max`` of the tile's
    per-channel excess over the dark sky, so neutral galaxy light or a star
    cluster's unresolved glow reads near 0 and Hα/OIII reads high. Both are 0
    when the picture cannot be measured.
    """
    a = np.asarray(rgb, dtype=np.float32)
    if a.ndim != 3 or a.shape[2] < 3:
        return {"fill": 0.0, "chroma": 0.0}
    a = a[..., :3]
    st = measure_dark_sky(a, tile_px)
    if st is None:
        return {"fill": 0.0, "chroma": 0.0}
    lum = a.mean(axis=2)
    t = _tile_size(*lum.shape, tile_px)
    lgrid = _tile_grid(lum, t)
    covered = np.isfinite(lgrid).all(axis=2)
    if not covered.any():
        return {"fill": 0.0, "chroma": 0.0}
    # Residual frame-scale gradient: compare each tile to the dark-sky level of
    # its own neighbourhood would be finer, but the finished look runs this on the
    # *gradient-removed* picture, so one level is the honest reference.
    lmed = np.full(covered.shape, -np.inf)
    lmed[covered] = np.median(lgrid[covered], axis=1)
    sky_l = float(np.mean(st.sky))
    diffuse = covered & (lmed > sky_l + 1.0 * st.sigma)
    fill = float(diffuse.sum()) / float(covered.sum())
    if not diffuse.any():
        return {"fill": round(fill, 4), "chroma": 0.0}
    ex = []
    for c in range(3):
        g = _tile_grid(a[..., c], t)
        ex.append(np.median(g[diffuse], axis=1) - st.sky[c])
    ex = np.clip(np.stack(ex, axis=1), 0.0, None)
    top = ex.max(axis=1)
    ok = top > 0
    chroma = float(np.median((top[ok] - ex[ok].min(axis=1)) / top[ok])) if ok.any() else 0.0
    return {"fill": round(fill, 4), "chroma": round(chroma, 4)}


def is_nebula_filled(cues: dict[str, float], catalog_family: str | None = None) -> bool:
    """The finished look's verdict from :func:`nebula_fill`'s cues. A catalogue
    identity of galaxy or star cluster vetoes it outright."""
    if catalog_family in ("galaxy", "cluster"):
        return False
    return (cues.get("fill", 0.0) >= NEBULA_FILL_MIN
            and cues.get("chroma", 0.0) >= NEBULA_CHROMA_MIN)


def _star_gains(rgb: np.ndarray, st: DarkSky) -> np.ndarray:
    """Rough per-channel white balance from the frame's own unsaturated stars
    (the median star is close to white), so the nebula test reads colour rather
    than the camera's green cast. ``1, 1, 1`` when too few stars are found."""
    from scipy.ndimage import maximum_filter

    a = np.asarray(rgb, dtype=np.float32)[..., :3]
    finite = np.isfinite(a).all(axis=2)
    ex = a - np.asarray(st.sky, dtype=np.float32)[None, None, :]
    lum = np.where(finite, ex.mean(axis=2), -np.inf)
    if not finite.any():
        return np.ones(3, dtype=np.float32)
    top = float(a[finite].max())
    peaks = (lum == maximum_filter(lum, size=5)) & (lum > 20.0 * st.sigma)
    peaks &= finite & (np.where(finite[..., None], a, np.inf).max(axis=2) < 0.95 * top)
    rows, cols = np.nonzero(peaks)
    if rows.size < 10:
        return np.ones(3, dtype=np.float32)
    order = np.argsort(lum[rows, cols])[::-1][:300]
    px = ex[rows[order], cols[order], :]
    px = px[(px > 0).all(axis=1)]
    if px.shape[0] < 10:
        return np.ones(3, dtype=np.float32)
    g = np.array([np.median(px[:, 1] / px[:, c]) for c in range(3)], dtype=np.float32)
    if not np.all(np.isfinite(g)) or np.any(g <= 0):
        return np.ones(3, dtype=np.float32)
    return g


#: The long side, in pixels, the nebula test strides the measurement proxy down
#: to: it reads tile medians, so a quarter-size view answers the same question.
_DETECT_MAX_PX = 960


def nebula_cues(rgb: np.ndarray | None, proxy_scale: float = 1.0) -> dict[str, float]:
    """:func:`nebula_fill` on the picture as Auto's own first ops leave it — the
    sky gradient removed (``background.final_gradient``, luminance mode) and the
    camera's cast balanced from its stars — on a strided view of ``rgb``.

    Without the gradient removal a plain light-pollution tilt reads as "diffuse
    signal" over half the frame, and without the balance a neutral galaxy reads
    as coloured. Bounded: at most :data:`_DETECT_MAX_PX` on the long side.
    """
    if rgb is None:
        return {"fill": 0.0, "chroma": 0.0}
    from seestack.bg.final_gradient import FinalGradientOptions, remove_final_gradient

    a = np.asarray(rgb, dtype=np.float32)
    if a.ndim != 3 or a.shape[2] < 3 or min(a.shape[:2]) < 32:
        return {"fill": 0.0, "chroma": 0.0}
    step = max(1, int(math.ceil(max(a.shape[:2]) / _DETECT_MAX_PX)))
    small = np.ascontiguousarray(a[::step, ::step, :3])
    scale = max(1.0, float(proxy_scale)) * step
    try:
        flat = remove_final_gradient(small, FinalGradientOptions(
            enabled=True, mode="luminance",
            box_size=max(16, int(round(256 / scale))),
            dilate_px=max(0, int(round(16 / scale))),
            proxy_scale=scale))
    except Exception:  # noqa: BLE001 — a cue, never a failure
        flat = small
    st = measure_dark_sky(flat, DARK_TILE_PX / scale)
    if st is None:
        return {"fill": 0.0, "chroma": 0.0}
    balanced = flat * _star_gains(flat, st)[None, None, :]
    return nebula_fill(balanced, DARK_TILE_PX / scale)
