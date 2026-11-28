"""The opt-in hot-pixel map learned from a run's own subs (roadmap 1.0 M2 item 2).

The owner has no darks, so the dark-based repair never runs, and the always-on
per-frame suppression works after the debayer has smeared each hot photosite into
a coloured blob that walks across the stack as the field drifts. The learned map
finds the photosites that are isolated outliers in most subs — a star moves
between subs, a broken photosite does not — and repairs them in the raw Bayer
data before debayer, in every pass that reads subs.

The improvement tests compare against today's default run on the same subs, so
they fail on the code before this option existed.
"""

from __future__ import annotations

import hashlib
import os

import numpy as np
import pytest

pytest.importorskip("astropy")

from seestack.calibrate import learned_defects as ld  # noqa: E402
from seestack.calibrate.learned_defects import (  # noqa: E402
    learned_defect_map_for_run,
    photosite_outliers,
    pick_sample,
)

H, W = 160, 240
CAM = np.array([0.55, 1.0, 0.45], np.float32)


def _stars(shift, rng_seed=5, n=90):
    rng = np.random.default_rng(rng_seed)
    img = np.zeros((H, W), np.float32)
    sig = 2.4 / 2.3548
    yy, xx = np.indices((9, 9))
    for _ in range(n):
        cx = rng.uniform(10, W - 10) + shift[0]
        cy = rng.uniform(10, H - 10) + shift[1]
        peak = float(rng.lognormal(np.log(400), 1.0))
        ix, iy = int(cx), int(cy)
        if 4 <= ix < W - 4 and 4 <= iy < H - 4:
            img[iy - 4:iy + 5, ix - 4:ix + 5] += peak * np.exp(
                -((xx - 4 - (cx - ix)) ** 2 + (yy - 4 - (cy - iy)) ** 2) / (2 * sig * sig))
    return img


def _cfa(rgb):
    out = np.empty(rgb.shape[:2], np.float32)
    out[0::2, 0::2] = rgb[0::2, 0::2, 0]
    out[0::2, 1::2] = rgb[0::2, 1::2, 1]
    out[1::2, 0::2] = rgb[1::2, 0::2, 1]
    out[1::2, 1::2] = rgb[1::2, 1::2, 2]
    return out


def _defects():
    """Sensor-fixed hot (300–3000 ADU) and warm (60–200 ADU) photosites."""
    rng = np.random.default_rng(11)
    ys = rng.integers(6, H - 6, 60)
    xs = rng.integers(6, W - 6, 60)
    amp = np.concatenate([rng.uniform(300, 3000, 30), rng.uniform(60, 200, 30)])
    m = np.zeros((H, W), np.float32)
    m[ys, xs] = amp
    return m


def _shifts(n, drift):
    return [(drift * (i / max(n - 1, 1) - 0.5) + 0.37 * np.sin(7 * i),
             0.6 * drift * (i / max(n - 1, 1) - 0.5) + 0.29 * np.cos(5 * i)) for i in range(n)]


def _project(tmp_path, name, *, n=12, drift=14.0, hot=True, folder=None, panel_px=0.0,
             start=0, total=None, proj=None):
    """A target whose subs live in ``folder`` (default ``tmp_path/incoming/name``).

    ``panel_px`` > 0 makes it mosaic-shaped: odd subs point at a second panel
    that many pixels along, with almost no drift inside each panel. ``start`` /
    ``total`` / ``proj`` add subs ``start..start+n`` of a ``total``-sub night to
    an existing target (a later night arriving)."""
    from tests.synth import make_synth_wcs_text, write_seestar_fits

    from seestack.io.project import FrameRow, Project

    folder = folder or (tmp_path / "incoming" / name)
    folder.mkdir(parents=True, exist_ok=True)
    dmap = _defects()
    if proj is None:
        proj = Project.create(tmp_path / "library" / name, name=name)
    shifts = _shifts(total or n, drift)
    for i in range(start, start + n):
        dx, dy = shifts[i]
        dx += panel_px * (i % 2)
        rgb = _stars((dx, dy))[..., None] * CAM + 300.0 * CAM * np.array([1.25, 1, 0.7])
        cfa = _cfa(rgb.astype(np.float32))
        noise = np.random.default_rng(100 + i).normal(size=cfa.shape).astype(np.float32)
        cfa = cfa + noise * np.sqrt(cfa + 9.0) + 20.0
        if hot:
            cfa = cfa + dmap
        ts = f"2026-10-0{1 + i % 3}T2{i % 4}:00:{i:02d}"
        fp = write_seestar_fits(folder / f"sub{i:03d}.fit", width=W, height=H, add_wcs=True,
                                data=np.clip(cfa, 0, 65535).astype(np.uint16), date_obs=ts)
        proj.add_frame(FrameRow(
            source_path=str(fp), cached_path=str(fp),
            wcs_json=make_synth_wcs_text(width=W, height=H, crpix_shift=(dx, dy)),
            width_px=W, height_px=H, bayer_pattern="RGGB", accept=True,
            ra_center_deg=83.6, dec_center_deg=-5.4, fwhm_px=2.4, timestamp_utc=ts,
            source_size_bytes=fp.stat().st_size, source_mtime=fp.stat().st_mtime))
    return proj, dmap


def _stack(proj, **kw):
    from astropy.io import fits

    from seestack.stack.stacker import StackOptions, run_stack

    try:
        res = run_stack(proj, StackOptions(mosaic_canvas="reference", **kw))
    finally:
        proj.close()
    with fits.open(res.fits_path) as h:
        data = np.asarray(h[0].data, np.float64)
        hdr = dict(h[0].header)
    return np.moveaxis(data, 0, -1), hdr


# --- the per-sub test ---------------------------------------------------------


def test_an_isolated_hot_photosite_is_an_outlier_and_a_star_core_is_not():
    rng = np.random.default_rng(0)
    raw = 300.0 + rng.normal(scale=17.0, size=(64, 64)).astype(np.float32)
    raw[20, 21] += 800.0                       # hot photosite
    raw[40, 40] -= 250.0                       # dead photosite
    yy, xx = np.indices((64, 64))
    raw += 2000.0 * np.exp(-((xx - 45.3) ** 2 + (yy - 12.6) ** 2) / (2 * 1.0 ** 2))  # a star
    hot, dead = photosite_outliers(raw)
    assert hot[20, 21] and dead[40, 40]
    assert not hot[10:16, 42:49].any()         # the star core is never "hot"


def test_the_sample_is_bounded_spread_over_nights_and_deterministic():
    from seestack.io.project import FrameRow

    frames = []
    for night, count in ((1, 400), (2, 30), (3, 5)):
        for k in range(count):
            frames.append(FrameRow(source_path=f"/data/n{night}/{k}.fit", id=len(frames) + 1,
                                   timestamp_utc=f"2026-10-0{night}T22:{k // 60 % 60:02d}:{k % 60:02d}"))
    sample = pick_sample(frames, max_n=60)
    assert len(sample) == 60
    nights = {f.source_path.split("/")[2] for f in sample}
    assert nights == {"n1", "n2", "n3"}        # the short nights are not crowded out
    assert sum(f.source_path.startswith("/data/n3/") for f in sample) == 5
    assert [f.id for f in pick_sample(frames, max_n=60)] == [f.id for f in sample]


# --- learning -------------------------------------------------------------------


def test_learning_finds_the_defects_and_no_stars(tmp_path):
    proj, dmap = _project(tmp_path, "learn")
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        lmap, learned = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
    finally:
        proj.close()
    assert lmap is not None and learned.mask is not None
    truth = dmap > 0
    found = learned.mask & truth
    false = learned.mask & ~truth
    assert found.sum() >= 0.9 * truth.sum(), (found.sum(), truth.sum())
    assert false.sum() == 0, np.argwhere(false)


def test_subs_that_did_not_move_get_no_map(tmp_path):
    """Not dithered: a star sits on the same photosites in every sub, so lights
    alone cannot tell it from a hot pixel — the map is refused, nothing repaired."""
    # drift=0 leaves only the ±0.4 px jitter: the stars stay on their photosites.
    proj, _ = _project(tmp_path, "still", drift=0.0)
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        lmap, learned = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
    finally:
        proj.close()
    assert lmap is None and "barely moved" in learned.reason


def test_a_mosaic_with_still_panels_still_learns_a_map(tmp_path):
    """Two panels, each barely drifting: half the subs see one sky, half another,
    so no star sits on one photosite in most subs and the map is learned."""
    proj, dmap = _project(tmp_path, "mosaic", n=12, drift=0.0, panel_px=120.0)
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        lmap, learned = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
    finally:
        proj.close()
    assert lmap is not None
    truth = dmap > 0
    assert (learned.mask & truth).sum() >= 0.9 * truth.sum()
    # A star sits on the same photosite in exactly half the subs here; the map
    # needs a strict majority, so no star can be taken for a defect.
    assert (learned.mask & ~truth).sum() == 0
    assert ld.sky_motion(frames, (H, W)) == pytest.approx(0.5)


def test_too_few_subs_get_no_map(tmp_path):
    proj, _ = _project(tmp_path, "few", n=4)
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        lmap, learned = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
    finally:
        proj.close()
    assert lmap is None and learned.n_used < ld.MIN_SAMPLE


def test_the_map_is_cached_in_the_targets_own_folder_and_reused(tmp_path, monkeypatch):
    proj, _ = _project(tmp_path, "cache")
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        first, l1 = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
        path = ld.cache_path(proj.project_dir)
        assert path.is_file() and path.is_relative_to(proj.project_dir)

        calls = {"n": 0}
        real = ld.learn_defect_mask

        def counting(*a, **kw):
            calls["n"] += 1
            return real(*a, **kw)

        monkeypatch.setattr(ld, "learn_defect_mask", counting)
        again, l2 = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
        assert calls["n"] == 0 and l2.from_cache
        assert np.array_equal(again.mask, first.mask)
        # A different sample (a sub dropped) is a different key → rebuilt.
        learned_defect_map_for_run(proj.project_dir, frames[1:], (H, W))
        assert calls["n"] == 1
    finally:
        proj.close()


def test_cancelling_while_learning_stops_and_caches_nothing(tmp_path):
    proj, _ = _project(tmp_path, "cancel")
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        lmap, learned = learned_defect_map_for_run(
            proj.project_dir, frames, (H, W), max_workers=1, cancel=lambda: True)
        assert lmap is None and learned.cancelled and learned.n_used <= 1
        assert not ld.cache_path(proj.project_dir).exists()
    finally:
        proj.close()


def test_a_cancelled_stack_returns_a_cancelled_result(tmp_path):
    from seestack.stack.stacker import StackOptions, run_stack

    proj, _ = _project(tmp_path, "cancel-run")
    try:
        res = run_stack(proj, StackOptions(learned_hot_pixel_map=True, max_workers=1),
                        cancel=lambda: True)
    finally:
        proj.close()
    assert res.cancelled


def test_a_damaged_cache_is_rebuilt_not_trusted(tmp_path):
    proj, _ = _project(tmp_path, "damaged")
    try:
        frames = list(proj.iter_frames(accepted_only=True))
        path = ld.cache_path(proj.project_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not an npz")
        lmap, learned = learned_defect_map_for_run(proj.project_dir, frames, (H, W))
    finally:
        proj.close()
    assert lmap is not None and not learned.from_cache


def test_the_learned_map_is_tiny_next_to_one_frame():
    """The per-run array the passes hold must be tiny (AGENTS.md §10 memory)."""
    from seestack.calibrate.defects import DefectMap

    mask = np.zeros((1080, 1920), bool)
    rng = np.random.default_rng(0)
    mask[rng.integers(0, 1080, 2000), rng.integers(0, 1920, 2000)] = True
    m = DefectMap.from_mask(mask)
    held = sum(a.nbytes for a in (m.mask, m.ys, m.xs, m.nbr_ys, m.nbr_xs, m.nbr_valid))
    one_frame = 1080 * 1920 * 3 * 4
    assert held < one_frame / 4


def test_learned_map_unites_with_a_dark_derived_one():
    from seestack.calibrate.apply import CalibrationMasters
    from seestack.calibrate.defects import DefectMap
    from seestack.stack.stacker import _with_learned_defects

    a = np.zeros((8, 8), bool)
    a[2, 2] = True
    b = np.zeros((8, 8), bool)
    b[5, 5] = True
    cal = CalibrationMasters(defects=DefectMap.from_mask(a))
    out = _with_learned_defects(cal, DefectMap.from_mask(b))
    assert out.defects.mask[2, 2] and out.defects.mask[5, 5]
    assert cal.defects.mask[5, 5] == False  # noqa: E712 — the original is untouched
    only = _with_learned_defects(None, DefectMap.from_mask(b))
    assert only.describe() == "none" and only.n_sensor_defects == 1


# --- through run_stack ----------------------------------------------------------


def _residue(tmp_path, tag, **kw):
    """Count of stack pixels > 5σ in (stack with defects − identical stack without)."""
    a, hdr = _stack(_project(tmp_path, f"{tag}-hot", hot=True)[0], max_workers=2, **kw)
    b, _ = _stack(_project(tmp_path, f"{tag}-clean", hot=False)[0], max_workers=2, **kw)
    r = np.nan_to_num(a - b)[8:-8, 8:-8]
    clean = np.nan_to_num(b)[8:-8, 8:-8]
    from scipy.ndimage import median_filter

    counts = []
    for c in range(3):
        hp = clean[..., c] - median_filter(clean[..., c], size=5)
        sigma = 1.4826 * float(np.median(np.abs(hp)))
        counts.append(int((np.abs(r[..., c]) > 5 * sigma).sum()))
    return counts, hdr


PATHS = {
    "kappa_sigma": {},
    "mean": {"sigma_clip": False},
    "drizzle": {"drizzle": True, "drizzle_scale": 1.0, "drizzle_pixfrac": 1.0},
}


@pytest.mark.parametrize("path", sorted(PATHS))
def test_stack_hot_pixel_residue_old_vs_new_on_every_path(tmp_path, path):
    old, hdr_old = _residue(tmp_path, f"{path}-old", **PATHS[path])
    new, hdr_new = _residue(tmp_path, f"{path}-new", learned_hot_pixel_map=True,
                            **PATHS[path])
    # Today's default (blind suppression after debayer) leaves a coloured residue…
    assert sum(old) > 40, old
    # …the learned map, repaired before debayer, removes nearly all of it.
    assert sum(new) <= 0.1 * sum(old), (old, new)
    assert hdr_new.get("HPXLEARN", 0) > 0
    assert "HPXLEARN" not in hdr_old


def test_learned_map_does_not_touch_a_clean_sensor(tmp_path):
    """No defects → no map entries → the stack is exactly the option-off stack."""
    a, hdr = _stack(_project(tmp_path, "clean-on", hot=False)[0], max_workers=1,
                    learned_hot_pixel_map=True)
    b, _ = _stack(_project(tmp_path, "clean-off", hot=False)[0], max_workers=1)
    assert "HPXLEARN" not in hdr
    assert np.array_equal(np.nan_to_num(a, nan=-1.0), np.nan_to_num(b, nan=-1.0))


def _snapshot(folder):
    out = {}
    for root, _dirs, files in os.walk(folder):
        for name in files:
            p = os.path.join(root, name)
            st = os.stat(p)
            with open(p, "rb") as fh:
                out[p] = (st.st_size, st.st_mtime_ns, hashlib.sha256(fh.read()).hexdigest())
    return out


def test_incoming_is_never_written(tmp_path):
    """AGENTS.md §10: the subs' folder is read-only — learning, caching and
    stacking with both new options on leave it byte-for-byte as it was."""
    proj, _ = _project(tmp_path, "ro")
    incoming = tmp_path / "incoming"
    before = _snapshot(incoming)
    os.chmod(incoming / "ro", 0o555)          # any write attempt would now fail loudly
    try:
        _stack(proj, max_workers=2, learned_hot_pixel_map=True, background_model="plane")
    finally:
        os.chmod(incoming / "ro", 0o755)
    assert _snapshot(incoming) == before
    assert ld.cache_path(tmp_path / "library" / "ro").is_file()


# --- off by default: byte-for-byte -----------------------------------------------


def test_both_options_off_reach_no_new_code_and_change_no_byte(tmp_path, monkeypatch):
    """With both options off a stack is what it was: none of the new code runs
    (spies would raise), and the default run equals an explicit-off run bit for
    bit (one worker, so the float accumulation order is fixed)."""
    import seestack.bg.gentle as gentle
    import seestack.calibrate.learned_defects as learned

    def boom(*a, **kw):
        raise AssertionError("new code reached with the option off")

    monkeypatch.setattr(gentle, "subtract_gentle_background", boom)
    monkeypatch.setattr(learned, "learned_defect_map_for_run", boom)
    a, hdr_a = _stack(_project(tmp_path, "off-a")[0], max_workers=1)
    b, hdr_b = _stack(_project(tmp_path, "off-b")[0], max_workers=1,
                      background_model="mesh", learned_hot_pixel_map=False)
    assert np.array_equal(np.nan_to_num(a, nan=-1.0), np.nan_to_num(b, nan=-1.0))
    for hdr in (hdr_a, hdr_b):
        assert "HPXLEARN" not in hdr and "BGMODEL" not in hdr
    assert not ld.cache_path(tmp_path / "library" / "off-a").exists()


# --- incremental stacking ---------------------------------------------------------


def test_incremental_continues_only_with_the_same_learned_map(tmp_path, monkeypatch):
    """The learned map is a pixel input the option alone doesn't pin (adding subs
    changes the sample). Its fingerprint is in the incremental options hash: the
    same map lets the next run add its new subs; a different map forces a full
    stack, so no picture mixes subs repaired by two maps."""
    from seestack.io.project import Project
    from seestack.stack.stacker import StackOptions, run_stack

    real = ld.learned_defect_map_for_run
    flip = {"on": False}

    def maybe_different(*a, **kw):
        lmap, learned = real(*a, **kw)
        if flip["on"] and lmap is not None:
            from seestack.calibrate.defects import DefectMap

            mask = lmap.mask.copy()
            mask[3, 3] = True
            lmap = DefectMap.from_mask(mask)
        return lmap, learned

    monkeypatch.setattr(ld, "learned_defect_map_for_run", maybe_different)
    opts = dict(incremental=True, learned_hot_pixel_map=True, sigma_clip=False,
                max_workers=1, mosaic_canvas="reference")
    proj, _ = _project(tmp_path, "inc", n=10, total=16)
    root = proj.project_dir
    try:
        run_stack(proj, StackOptions(**opts))
    finally:
        proj.close()

    def add_and_stack(start):
        p = Project.open(root)
        try:
            _project(tmp_path, "inc", n=3, start=start, total=16, proj=p)
            return run_stack(p, StackOptions(**opts))
        finally:
            p.close()

    same = add_and_stack(10)
    assert same.incremental_added == 3, same.incremental_reason
    flip["on"] = True
    other = add_and_stack(13)
    assert other.incremental_added is None
    assert "changed" in (other.incremental_reason or "")


def test_the_incremental_hash_is_unchanged_without_a_learned_map():
    from seestack.stack import incremental as inc
    from seestack.stack.stacker import StackOptions

    o = StackOptions()
    assert inc.options_hash(o, "mean") == inc.options_hash(o, "mean", None)
    assert inc.options_hash(o, "mean", {"learned_defects": "a"}) != \
        inc.options_hash(o, "mean", {"learned_defects": "b"})
    # Both new options are pixel options: changing either changes the hash.
    assert inc.options_hash(StackOptions(background_model="plane"), "mean") != \
        inc.options_hash(o, "mean")
    assert inc.options_hash(StackOptions(learned_hot_pixel_map=True), "mean") != \
        inc.options_hash(o, "mean")
