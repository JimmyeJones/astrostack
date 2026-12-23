"""The opt-in gentle per-frame sky model (roadmap 1.0 M2 item 1).

Today's per-frame flatten (``background_model="mesh"``, the default) fits 128 px
boxes, which is a high-pass filter: a big faint nebula is "background" to it and
is subtracted with the sky. The gentle models fit one low-order surface per
channel, which removes the light-pollution tilt and cannot bend into the nebula.

Each improvement test here fails on today's behaviour — it compares the gentle
model against the mesh on the same frames, and the mesh is what every stack ran
before this option existed.
"""

from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("astropy")
pytest.importorskip("photutils")

from seestack.bg.gentle import (  # noqa: E402
    BACKGROUND_MODELS,
    MODEL_MESH,
    subtract_gentle_background,
)
from seestack.bg.per_frame import BackgroundOptions, subtract_background  # noqa: E402

H, W = 360, 640
CAM = np.array([0.55, 1.0, 0.45], dtype=np.float32)


def _scene(kind: str, *, seed: int = 1, h: int = H, w: int = W, shift=(0, 0),
           tilt=(0.10, 0.04), noise: float = 1.0):
    """``(frame, nebula)``: LP tilt + stars + an optional object + shot noise.

    ``kind``: "none", "big" (a faint nebula filling ~half the frame — the case
    the mesh erases) or "galaxy" (small and bright — what the mesh handles).
    """
    rng = np.random.default_rng(100 + seed)
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    x = x - shift[0]
    y = y - shift[1]
    xn = (x + shift[0]) / (w - 1) - 0.5
    yn = (y + shift[1]) / (h - 1) - 0.5
    sky = 300.0 * (1 + 2 * tilt[0] * xn + 2 * tilt[1] * yn)
    frame = sky[..., None] * np.array([1.25, 1.0, 0.7], np.float32) * CAM
    if kind == "big":
        r = np.sqrt((x - w * 0.5) ** 2 + ((y - h * 0.5) / 0.75) ** 2)
        lum = 12.0 * np.exp(-(r / (0.26 * w)) ** 4)   # ~45 % of the frame above 20 % of peak
        neb = lum[..., None] * np.array([1.0, 0.45, 0.35], np.float32) * CAM
    elif kind == "galaxy":
        r = np.sqrt((x - w * 0.55) ** 2 + ((y - h * 0.45) / 0.4) ** 2)
        lum = 60.0 * np.exp(-r / 15.0) + 6.0 * np.exp(-r / 50.0)
        neb = lum[..., None] * np.array([1.0, 0.9, 0.75], np.float32) * CAM
    else:
        neb = np.zeros((h, w, 3), np.float32)
    srng = np.random.default_rng(5)
    for _ in range(120):
        cx, cy = srng.uniform(6, w - 6) + shift[0], srng.uniform(6, h - 6) + shift[1]
        peak = float(srng.lognormal(np.log(150), 1.0))
        iy, ix = int(cy), int(cx)
        if 3 <= iy < h - 3 and 3 <= ix < w - 3:
            yy, xx = np.mgrid[iy - 3:iy + 4, ix - 3:ix + 4]
            k = peak * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * 1.0 ** 2))
            frame[iy - 3:iy + 4, ix - 3:ix + 4] += k[..., None] * CAM
    frame = frame + neb
    signal = frame - sky[..., None] * np.array([1.25, 1.0, 0.7], np.float32) * CAM
    frame = frame + noise * rng.normal(size=frame.shape).astype(np.float32) * np.sqrt(frame + 9.0)
    _SIGNAL[(kind, seed, h, w, shift)] = signal.astype(np.float32)
    return frame.astype(np.float32), neb


#: The noiseless stars + object of the last ``_scene`` with each key, so a
#: residual-gradient measure can subtract what is *meant* to stay.
_SIGNAL: dict = {}


def _kept(model: str, kind: str) -> np.ndarray:
    """Per-channel share of the object's flux that survives one sub's flatten,
    measured against the identical sub without it (same noise)."""
    with_obj, neb = _scene(kind)
    without, _ = _scene("none")
    opts = BackgroundOptions(model=model)
    a = subtract_background(with_obj, opts, use_gpu=False)
    b = subtract_background(without, opts, use_gpu=False)
    return (a - b).reshape(-1, 3).sum(0) / neb.reshape(-1, 3).sum(0)


def _residual_gradient(model: str, kind: str = "none") -> float:
    """Smoothed (63 px) rms of what the flatten left of the sky (flattened frame
    minus the noiseless stars and object), R channel, in ADU."""
    from scipy.ndimage import uniform_filter

    frame, _ = _scene(kind)
    signal = _SIGNAL[(kind, 1, H, W, (0, 0))]
    flat = subtract_background(frame, BackgroundOptions(model=model), use_gpu=False)
    r = uniform_filter(flat[..., 0] - signal[..., 0], 63, mode="nearest")[40:-40, 40:-40]
    return float(np.sqrt(np.mean((r - r.mean()) ** 2)))


# --- defaults and plumbing ----------------------------------------------------


def test_defaults_are_todays_mesh():
    from seestack.stack.stacker import StackOptions

    assert BackgroundOptions().model == MODEL_MESH
    assert StackOptions().background_model == MODEL_MESH
    assert StackOptions().background_options().model == MODEL_MESH
    assert StackOptions(background_model="plane").background_options().model == "plane"
    assert set(BACKGROUND_MODELS) == {"mesh", "plane", "quadratic"}


def test_unknown_model_is_refused_not_guessed():
    frame, _ = _scene("none")
    with pytest.raises(ValueError):
        subtract_background(frame, BackgroundOptions(model="wiggly"), use_gpu=False)


def test_run_stack_refuses_an_unknown_model_up_front(tmp_path):
    from seestack.stack.stacker import StackOptions, run_stack

    proj = _project(tmp_path, "bad", "none", n=2)
    try:
        with pytest.raises(ValueError, match="background_model"):
            run_stack(proj, StackOptions(background_model="wiggly"))
    finally:
        proj.close()


# --- the improvement, one sub at a time -----------------------------------------


@pytest.mark.parametrize("model", ["plane", "quadratic"])
def test_gentle_model_keeps_a_large_faint_nebula_the_mesh_erases(model):
    mesh = _kept("mesh", "big")
    gentle = _kept(model, "big")
    # Today's mesh keeps almost none of a half-frame nebula fainter than one sub's
    # noise (the audit measured 6–31 % on brighter ones)…
    assert mesh[0] < 0.25 and mesh[1] < 0.25, mesh
    # …the plane keeps most of it. The quadratic can bend a little into a nebula
    # this size (the trade it makes for following a soft vignette), so it is held
    # to "far better than today", not to the plane's bar.
    if model == "plane":
        assert (gentle > 0.7).all(), gentle
    else:
        assert (gentle > mesh + 0.25).all(), (gentle, mesh)


@pytest.mark.parametrize("model", ["plane", "quadratic"])
def test_gentle_model_removes_a_light_pollution_tilt_as_well_as_the_mesh(model):
    raw = _residual_gradient_raw()
    mesh = _residual_gradient("mesh")
    gentle = _residual_gradient(model)
    assert gentle < 0.05 * raw            # the tilt is gone
    assert gentle <= mesh * 1.25 + 0.05   # and no worse than today in a way that matters


def _residual_gradient_raw() -> float:
    from scipy.ndimage import uniform_filter

    frame, _ = _scene("none")
    r = uniform_filter(frame[..., 0], 63, mode="nearest")[40:-40, 40:-40]
    return float(np.sqrt(np.mean((r - r.mean()) ** 2)))


@pytest.mark.parametrize("model", ["plane", "quadratic"])
def test_gentle_model_does_not_harm_a_galaxy(model):
    assert (_kept(model, "galaxy") >= _kept("mesh", "galaxy") - 0.02).all()
    assert _residual_gradient(model, "galaxy") <= _residual_gradient("mesh", "galaxy") * 1.25 + 0.05


def test_gentle_model_preserves_no_coverage_nan():
    frame, _ = _scene("big")
    frame[:40, :] = np.nan
    frame[:, -25:] = np.nan
    out = subtract_gentle_background(frame, 1)
    assert np.array_equal(np.isnan(out), np.isnan(frame))
    assert np.isfinite(out[60:, :-40]).all()


def test_a_frame_with_no_sky_is_returned_unchanged():
    frame = np.full((64, 96, 3), np.nan, dtype=np.float32)
    out = subtract_gentle_background(frame, 2)
    assert np.isnan(out).all()
    tiny = np.full((6, 6, 3), 5.0, dtype=np.float32)
    assert np.allclose(subtract_gentle_background(tiny, 1), 0.0)


def test_gentle_model_is_fast():
    """The point of fitting on a decimated frame: far cheaper than the mesh."""
    import time

    frame, _ = _scene("big", h=1080, w=1920)
    t = time.perf_counter()
    subtract_background(frame, BackgroundOptions(model="plane"), use_gpu=False)
    gentle = time.perf_counter() - t
    t = time.perf_counter()
    subtract_background(frame, BackgroundOptions(model="mesh"), use_gpu=False)
    mesh = time.perf_counter() - t
    assert gentle < 0.5 * mesh, (gentle, mesh)


# --- through run_stack: standard κ-σ, mean and drizzle ------------------------


def _to_cfa(rgb: np.ndarray) -> np.ndarray:
    cfa = np.empty(rgb.shape[:2], np.float32)
    cfa[0::2, 0::2] = rgb[0::2, 0::2, 0]
    cfa[0::2, 1::2] = rgb[0::2, 1::2, 1]
    cfa[1::2, 0::2] = rgb[1::2, 0::2, 1]
    cfa[1::2, 1::2] = rgb[1::2, 1::2, 2]
    return cfa


SH, SW = 240, 400


def _project(tmp_path, name: str, kind: str, n: int = 6):
    from tests.synth import make_synth_wcs_text, write_seestar_fits

    from seestack.io.project import FrameRow, Project

    proj = Project.create(tmp_path / name, name=name)
    for i in range(n):
        shift = ((i % 3) * 3 - 3, (i // 3) * 2 - 1)
        rgb, _ = _scene(kind, seed=i, h=SH, w=SW, shift=shift,
                        tilt=(0.10 * np.cos(i), 0.05 * np.sin(i)))
        cfa = np.clip(_to_cfa(rgb) * 4.0, 0, 65535).astype(np.uint16)
        fp = write_seestar_fits(tmp_path / f"{name}-{i}.fit", data=cfa, add_wcs=True,
                                width=SW, height=SH, date_obs=f"2026-10-01T22:0{i}:00")
        proj.add_frame(FrameRow(
            source_path=str(fp), cached_path=str(fp),
            wcs_json=make_synth_wcs_text(width=SW, height=SH, crpix_shift=shift),
            width_px=SW, height_px=SH, bayer_pattern="RGGB", accept=True,
            ra_center_deg=83.6, dec_center_deg=-5.4, fwhm_px=2.4,
            timestamp_utc=f"2026-10-01T22:0{i}:00"))
    return proj


def _stack(tmp_path, name, kind, **kw):
    from astropy.io import fits

    from seestack.stack.stacker import StackOptions, run_stack

    proj = _project(tmp_path, name, kind)
    try:
        res = run_stack(proj, StackOptions(mosaic_canvas="reference", max_workers=2, **kw))
    finally:
        proj.close()
    with fits.open(res.fits_path) as h:
        data = np.asarray(h[0].data, dtype=np.float64)
        hdr = dict(h[0].header)
    return (np.moveaxis(data, 0, -1) if data.shape[0] == 3 else data), hdr


PATHS = {
    "kappa_sigma": {},
    "mean": {"sigma_clip": False},
    "drizzle": {"drizzle": True, "drizzle_scale": 1.0, "drizzle_pixfrac": 1.0},
}


@pytest.mark.parametrize("path", sorted(PATHS))
def test_stack_keeps_the_nebula_with_the_plane_model_on_every_path(tmp_path, path):
    """End to end through ``run_stack``: the share of the nebula's R flux left in
    the finished stack (stack with it − identical stack without it), today's
    mesh vs the plane model, on the standard κ-σ, mean and drizzle paths."""
    kept = {}
    for model in ("mesh", "plane"):
        a, hdr = _stack(tmp_path, f"{path}-{model}-neb", "big", background_model=model,
                        **PATHS[path])
        b, _ = _stack(tmp_path, f"{path}-{model}-sky", "none", background_model=model,
                      **PATHS[path])
        d = np.nan_to_num(a - b)[10:-10, 10:-10, 0]
        truth = _scene("big", h=SH, w=SW, noise=0.0)[1][10:-10, 10:-10, 0] * 4.0
        if d.shape != truth.shape:       # drizzle canvas is a hair bigger
            hh, ww = min(d.shape[0], truth.shape[0]), min(d.shape[1], truth.shape[1])
            d, truth = d[:hh, :ww], truth[:hh, :ww]
        kept[model] = float(d.sum() / truth.sum())
        if model == "plane":
            assert hdr.get("BGMODEL") == "plane"
        else:
            assert "BGMODEL" not in hdr
    # Small 240×400 debayered subs are the hard case for a single sub's mask
    # (R/B carry a quarter of the samples); full-size subs keep more — see the
    # v0.515.0 measurements in the CHANGELOG.
    assert kept["mesh"] < 0.3, kept
    assert kept["plane"] > 0.4 and kept["plane"] > 2 * kept["mesh"], kept
