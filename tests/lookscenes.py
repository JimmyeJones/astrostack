"""Synthetic linear one-shot-colour scenes for judging what Auto's *look* does.

Rebuilt from the description in ``docs/audit/2026-11-26/editor.md`` (its scratch
scripts did not survive the container): linear OSC data with

* Moffat stars (β 3) with a spread of colours, a power-law flux distribution and
  **sensor saturation** (every channel clipped at 1.0, as a stack delivers a
  blown star core);
* an extended object — a galaxy (bright core on a faint disk), a frame-filling
  emission nebula (Hα red with an OIII-teal lobe, dark sky only in pockets), or
  nothing (a dense open cluster);
* a light-pollution sky with a per-channel pedestal **and** a per-channel linear
  gradient, and the camera's green-heavy OSC cast on top of everything;
* noise that is spatially **correlated** over about a pixel, as the stacker's
  reprojection leaves it.

Every scene also returns its ground truth — where the true sky is, where each
star is and what colour it really has, where the nebula is — so a test can ask
what a rendering did to each of them instead of eyeballing it. Pure numpy +
scipy, deterministic per seed, and small by default (540×960, a 2× strided S30
frame) so a test can afford three of them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy.ndimage import gaussian_filter

#: The camera's own colour cast on linear data (green-heavy, as a Bayer OSC
#: sensor delivers it before any white balance).
CAMERA_GAIN = np.array([0.85, 1.0, 0.80], dtype=np.float32)


@dataclass
class Scene:
    name: str
    rgb: np.ndarray                    # (H, W, 3) float32, linear
    sky_mask: np.ndarray               # True where nothing but sky (and noise)
    stars: list[dict]                  # x, y, peak (linear, above sky), colour (R,G,B true)
    object_mask: np.ndarray | None = None   # extended object (galaxy / nebula)
    nebula_red_mask: np.ndarray | None = None
    info: dict = field(default_factory=dict)


def _moffat(h: int, w: int, x0: float, y0: float, fwhm: float, beta: float = 3.0,
            rad: int = 18) -> tuple[slice, slice, np.ndarray]:
    alpha = fwhm / (2.0 * np.sqrt(2.0 ** (1.0 / beta) - 1.0))
    xi, yi = int(round(x0)), int(round(y0))
    ys = slice(max(0, yi - rad), min(h, yi + rad + 1))
    xs = slice(max(0, xi - rad), min(w, xi + rad + 1))
    yy, xx = np.mgrid[ys, xs]
    r2 = (xx - x0) ** 2 + (yy - y0) ** 2
    return ys, xs, (1.0 + r2 / alpha ** 2) ** (-beta)


def _star_colour(rng: np.random.Generator) -> np.ndarray:
    """A real-ish star colour: blue-white through orange, mean about neutral."""
    t = rng.uniform(-1.0, 1.0)
    return np.array([1.0 + 0.30 * t, 1.0, 1.0 - 0.30 * t], dtype=np.float32)


def _add_stars(sig: np.ndarray, rng: np.random.Generator, n: int, *,
               fwhm: float, centre: tuple[float, float] | None = None,
               spread: float | None = None, peak_scale: float = 1.0) -> list[dict]:
    h, w, _ = sig.shape
    stars: list[dict] = []
    for _ in range(n):
        if centre is None:
            x, y = rng.uniform(4, w - 5), rng.uniform(4, h - 5)
        else:
            x = float(np.clip(rng.normal(centre[0], spread), 4, w - 5))
            y = float(np.clip(rng.normal(centre[1], spread), 4, h - 5))
        # Power law in flux: many faint, few bright (a handful saturate).
        peak = float(0.006 * peak_scale * (rng.pareto(1.3) + 1.0))
        peak = min(peak, 4.0)
        col = _star_colour(rng)
        ys, xs, prof = _moffat(h, w, x, y, fwhm)
        sig[ys, xs, :] += (peak * prof)[..., None] * col[None, None, :]
        stars.append({"x": x, "y": y, "peak": peak, "colour": col.tolist()})
    return stars


def _smooth_field(rng: np.random.Generator, h: int, w: int, scale: float) -> np.ndarray:
    f = gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), scale)
    f -= f.min()
    return f / max(float(f.max()), 1e-9)


def _finish(name: str, sig: np.ndarray, rng: np.random.Generator, *, sky_sigma: float,
            stars: list[dict], object_model: np.ndarray | None,
            star_model_lum: np.ndarray, extra: dict | None = None,
            nebula_red_mask: np.ndarray | None = None) -> Scene:
    h, w, _ = sig.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # Light pollution: a pedestal plus a tilted gradient, different per channel
    # (orange sodium/LED glow: red and green climb faster than blue).
    ped = np.array([0.030, 0.032, 0.026], dtype=np.float32)
    tilt = np.array([0.20, 0.16, 0.08], dtype=np.float32)        # share of pedestal
    ramp = (0.6 * xx / w + 0.4 * yy / h)[..., None]
    sky = ped[None, None, :] * (1.0 + tilt[None, None, :] * (ramp - 0.5))
    # Correlated noise: white noise smoothed over ~1 px, rescaled to sky_sigma.
    noise = rng.standard_normal((h, w, 3)).astype(np.float32)
    for c in range(3):
        n = gaussian_filter(noise[..., c], 0.8)
        noise[..., c] = n / float(n.std())
    lin = (sig + sky) * CAMERA_GAIN[None, None, :] + sky_sigma * noise
    lin = np.clip(lin, 0.0, 1.0).astype(np.float32)         # sensor saturation
    free = star_model_lum < 0.25 * sky_sigma
    if object_model is not None:
        free &= object_model < 0.25 * sky_sigma
    # Keep away from the frame edge, where the gradient fit is least sure.
    free[:8, :] = free[-8:, :] = False
    free[:, :8] = free[:, -8:] = False
    return Scene(name=name, rgb=lin, sky_mask=free, stars=stars,
                 object_mask=None if object_model is None
                 else object_model > 3.0 * sky_sigma,
                 nebula_red_mask=nebula_red_mask, info=dict(extra or {}))


def _star_lum(stars_sig: np.ndarray) -> np.ndarray:
    return stars_sig.mean(axis=2)


def galaxy_scene(h: int = 540, w: int = 960, seed: int = 1,
                 disk_scale: float = 0.11) -> Scene:
    """A bright-cored, inclined galaxy on a star field (an M31/M81-type frame).
    ``disk_scale`` (share of the width) 0.3 makes an M31 that fills the field."""
    rng = np.random.default_rng(seed)
    stars_sig = np.zeros((h, w, 3), np.float32)
    stars = _add_stars(stars_sig, rng, 260, fwhm=2.6)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cx, cy, ang = w * 0.5, h * 0.5, np.deg2rad(30)
    u = (xx - cx) * np.cos(ang) + (yy - cy) * np.sin(ang)
    v = -(xx - cx) * np.sin(ang) + (yy - cy) * np.cos(ang)
    r = np.sqrt((u / 1.0) ** 2 + (v / 0.35) ** 2)
    disk = 0.05 * np.exp(-r / (disk_scale * w))
    core = 1.6 * np.exp(-r / (0.012 * w))                    # saturates at the centre
    gal = (disk + core).astype(np.float32)
    colour = np.array([1.10, 1.0, 0.85], np.float32)          # yellowish old stars
    sig = stars_sig + gal[..., None] * colour[None, None, :]
    return _finish("galaxy", sig, rng, sky_sigma=0.0016, stars=stars,
                   object_model=gal, star_model_lum=_star_lum(stars_sig))


def nebula_scene(h: int = 540, w: int = 960, seed: int = 2) -> Scene:
    """A frame-filling emission nebula: Hα red over ~70 % of the field, an OIII
    teal lobe, and true dark sky only in a few pockets (the owner's mosaics)."""
    rng = np.random.default_rng(seed)
    stars_sig = np.zeros((h, w, 3), np.float32)
    stars = _add_stars(stars_sig, rng, 320, fwhm=2.6)
    big = _smooth_field(rng, h, w, 60.0)
    fine = _smooth_field(rng, h, w, 12.0)
    # Fill most of the frame: everything above the 30th percentile of the
    # large-scale field is nebula, with fine structure on top.
    thr = float(np.percentile(big, 30))
    env = np.clip((big - thr) / (1.0 - thr), 0.0, 1.0) ** 0.8
    ha = (0.020 * env * (0.6 + 0.8 * fine)).astype(np.float32)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    lobe = np.exp(-(((xx - 0.68 * w) / (0.12 * w)) ** 2
                    + ((yy - 0.45 * h) / (0.15 * h)) ** 2)).astype(np.float32)
    oiii = (0.006 * lobe * env).astype(np.float32)
    ha_col = np.array([1.0, 0.12, 0.08], np.float32)          # Hα (+ a little Hβ)
    oiii_col = np.array([0.05, 1.0, 0.95], np.float32)
    neb = ha[..., None] * ha_col + oiii[..., None] * oiii_col
    sig = stars_sig + neb
    model = (ha + oiii).astype(np.float32)
    red = (ha > 0.010) & (oiii < 0.001)
    return _finish("nebula", sig, rng, sky_sigma=0.0014, stars=stars,
                   object_model=model, star_model_lum=_star_lum(stars_sig),
                   nebula_red_mask=red,
                   extra={"nebula_cover": float((model > 0.002).mean())})


def cluster_scene(h: int = 540, w: int = 960, seed: int = 3) -> Scene:
    """A rich open cluster: a dense knot of bright stars on a field, no nebula."""
    rng = np.random.default_rng(seed)
    stars_sig = np.zeros((h, w, 3), np.float32)
    stars = _add_stars(stars_sig, rng, 300, fwhm=2.6)
    stars += _add_stars(stars_sig, rng, 260, fwhm=2.6, centre=(w * 0.5, h * 0.5),
                        spread=0.12 * w, peak_scale=3.0)
    return _finish("cluster", stars_sig, rng, sky_sigma=0.0011, stars=stars,
                   object_model=None, star_model_lum=_star_lum(stars_sig))


SCENES = {"galaxy": galaxy_scene, "nebula": nebula_scene, "cluster": cluster_scene}
