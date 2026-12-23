"""Simple, truth-free numbers about a *finished* (display-space) picture.

What the owner would say looking at an Auto result, as numbers: how bright the
sky is, how gritty it is, how many stars are burnt to colourless white, how much
of the frame is blown out, and whether the sky is neutral. Used by the
"finished look" comparison diagnostic (``seestack.diag.look_compare``) on his own
targets and by the tests that pin the finished look on synthetic scenes.

Everything is measured on a ``(H, W, 3)`` float array in ``[0, 1]`` (NaN =
uncovered, excluded everywhere) and reported in 0-255 levels where that is the
natural unit. "Sky" is the darkest tiles of the frame (:func:`dark_sky_tiles`) —
the same idea the finished look anchors its stretch on — so a frame that is
mostly nebula is still measured on its real background.
"""

from __future__ import annotations

import numpy as np

_TILE = 32
_DARK_SHARE = 0.15
_WHITE = 254.0 / 255.0


def _lum(rgb: np.ndarray) -> np.ndarray:
    return 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]


def dark_sky_tiles(lum: np.ndarray, tile: int = _TILE,
                   share: float = _DARK_SHARE) -> np.ndarray:
    """``(n, 2)`` array of ``(row, col)`` tile origins: the darkest ``share`` of
    the frame's fully covered ``tile``×``tile`` tiles, ranked by their median."""
    h, w = lum.shape
    t = max(4, min(tile, h // 4 or 1, w // 4 or 1))
    nr, nc = h // t, w // t
    if nr == 0 or nc == 0:
        return np.zeros((0, 2), dtype=int)
    block = lum[:nr * t, :nc * t].reshape(nr, t, nc, t).swapaxes(1, 2).reshape(nr, nc, -1)
    covered = np.isfinite(block).all(axis=2)
    med = np.where(covered, np.median(np.where(np.isfinite(block), block, 0.0), axis=2),
                   np.inf)
    order = np.argsort(med, axis=None)
    n_ok = int(covered.sum())
    k = max(1, int(round(n_ok * share))) if n_ok else 0
    pick = order[:k]
    rows, cols = np.unravel_index(pick, med.shape)
    return np.stack([rows * t, cols * t], axis=1)


def _tile_values(arr: np.ndarray, origins: np.ndarray, t: int) -> list[np.ndarray]:
    return [arr[r:r + t, c:c + t].ravel() for r, c in origins]


def _robust_sigma(v: np.ndarray) -> float:
    v = v[np.isfinite(v)]
    if v.size < 8:
        return float("nan")
    med = np.median(v)
    return float(1.4826 * np.median(np.abs(v - med)))


def star_peaks(lum: np.ndarray, sky: float, sigma: float,
               max_peaks: int = 400) -> np.ndarray:
    """``(n, 2)`` (row, col) of local maxima clearly above the sky — stars."""
    from scipy.ndimage import maximum_filter

    filled = np.where(np.isfinite(lum), lum, -np.inf)
    thr = sky + max(10.0 * sigma, 0.08)
    peaks = (filled == maximum_filter(filled, size=5)) & (filled > thr)
    rows, cols = np.nonzero(peaks)
    if rows.size > max_peaks:
        keep = np.argsort(filled[rows, cols])[::-1][:max_peaks]
        rows, cols = rows[keep], cols[keep]
    return np.stack([rows, cols], axis=1)


def look_numbers(rgb: np.ndarray) -> dict[str, float | list[float]]:
    """The finished-picture numbers for one display-space image.

    * ``sky`` — median luminance of the darkest tiles, 0-255;
    * ``grain_l`` / ``grain_rgb`` — robust σ of luminance / mean of the three
      channels' σ inside those tiles (the median over tiles, so a gradient across
      the frame does not count as grain), 0-255 levels;
    * ``sky_rgb`` — the per-channel median of the darkest tiles, 0-255, and
      ``sky_cast`` its max − min spread;
    * ``white_stars_pct`` — share of detected star peaks whose every channel is
      ≥ 254/255 (a colourless burnt-out dot);
    * ``blown_pct`` — share of covered pixels with every channel ≥ 254/255.
    """
    a = np.asarray(rgb, dtype=np.float32)
    lum = _lum(a)
    t = max(4, min(_TILE, lum.shape[0] // 4 or 1, lum.shape[1] // 4 or 1))
    origins = dark_sky_tiles(lum, t)
    out: dict[str, float | list[float]] = {}
    if len(origins) == 0:
        return out
    tiles_l = _tile_values(lum, origins, t)
    sky = float(np.median(np.concatenate(tiles_l)))
    sig_l = float(np.nanmedian([_robust_sigma(v) for v in tiles_l]))
    sky_rgb, sig_c = [], []
    for c in range(3):
        tv = _tile_values(a[..., c], origins, t)
        sky_rgb.append(float(np.median(np.concatenate(tv))) * 255.0)
        sig_c.append(float(np.nanmedian([_robust_sigma(v) for v in tv])))
    out["sky"] = round(sky * 255.0, 1)
    out["grain_l"] = round(sig_l * 255.0, 2)
    out["grain_rgb"] = round(float(np.mean(sig_c)) * 255.0, 2)
    out["sky_rgb"] = [round(v, 1) for v in sky_rgb]
    out["sky_cast"] = round(max(sky_rgb) - min(sky_rgb), 1)
    peaks = star_peaks(lum, sky, sig_l)
    if len(peaks):
        cores = a[peaks[:, 0], peaks[:, 1], :]
        out["white_stars_pct"] = round(float((cores.min(axis=1) >= _WHITE).mean()) * 100.0, 1)
        out["n_stars"] = int(len(peaks))
    else:
        out["white_stars_pct"] = 0.0
        out["n_stars"] = 0
    finite = np.isfinite(a).all(axis=2)
    blown = (a.min(axis=2) >= _WHITE) & finite
    out["blown_pct"] = round(float(blown.sum()) / max(1, int(finite.sum())) * 100.0, 3)
    return out
