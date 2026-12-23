"""Editor API: op schema, recipe round-trip, proxy preview, histogram,
auto-process, presets, full-res export + batch (non-destructive)."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from seestack.io.library import Library
from seestack.io.project import StackRunRow


def _make_run(data_root, safe, basename="master", h=80, w=100,
              coverage_min=1, coverage_max=5, is_mosaic=None,
              ts="2026-05-02T00:00:00Z",
              capture_start_utc=None, capture_end_utc=None,
              with_preview=False, n_frames_used=5, options_json="{}"):
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            outdir = Path(proj.project_dir) / "output"
            outdir.mkdir(parents=True, exist_ok=True)
            rng = np.random.default_rng(0)
            cube = (rng.random((3, h, w)) * 0.1).astype("float32")
            # a bright blob so the stretch has something to reveal
            yy, xx = np.mgrid[0:h, 0:w]
            cube += 0.4 * np.exp(-(((xx - w / 2) / 8) ** 2 + ((yy - h / 2) / 8) ** 2))
            fp = outdir / f"{basename}.fits"
            fits.writeto(fp, cube, overwrite=True)
            preview_path = None
            if with_preview:
                # A real (tiny) preview PNG on disk, for the paths that rewrite it.
                from PIL import Image
                preview = outdir / f"{basename}.png"
                Image.new("RGB", (4, 4), (10, 20, 30)).save(preview)
                preview_path = str(preview)
            return proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc=ts, output_basename=basename,
                fits_path=str(fp), tiff_path=None, preview_path=preview_path,
                n_frames_used=n_frames_used,
                canvas_h=h, canvas_w=w, coverage_min=coverage_min,
                coverage_max=coverage_max, options_json=options_json,
                is_mosaic=is_mosaic,
                capture_start_utc=capture_start_utc,
                capture_end_utc=capture_end_utc,
            ))
        finally:
            proj.close()
    finally:
        lib.close()


def _write_coverage(data_root, safe, cov, basename="master"):
    """Write a ``{basename}_coverage.fits`` sibling next to a run's output FITS."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            fp = Path(proj.project_dir) / "output" / f"{basename}_coverage.fits"
            fits.writeto(fp, np.asarray(cov, dtype="float32"), overwrite=True)
        finally:
            proj.close()
    finally:
        lib.close()


def _output_dir(data_root, safe):
    """A target's ``output/`` directory, where a run's sibling maps live."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            return Path(proj.project_dir) / "output"
        finally:
            proj.close()
    finally:
        lib.close()


def _write_frame_coverage(data_root, safe, counts, basename="master"):
    """Write a ``{basename}_framecov.fits`` sibling — the honest per-pixel frame
    count, which is what the border trim measures a panel's depth in."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            fp = Path(proj.project_dir) / "output" / f"{basename}_framecov.fits"
            fits.writeto(fp, np.asarray(counts, dtype="float32"), overwrite=True)
        finally:
            proj.close()
    finally:
        lib.close()


def _ragged_border_coverage(h: int = 80, w: int = 100, *, deep: float = 5.0,
                            border: int = 4) -> np.ndarray:
    """A well-covered interior inside a genuinely **ragged, thin** border.

    Deliberately not the fixture these trim tests used to share — a full canvas at
    coverage 1.0 with a deeper block dropped in the middle, commented "thin
    single-frame fringe" while being **62 % of the canvas**. A large region at a
    lower depth is not a border, it is a shallower *panel*, and treating it as
    fringe is exactly the D1 wrong-result bug (2026-09-07): the audit's "1x2 with
    no overlap, 400 vs 150 subs" case is that shape, and discarding the thin side
    is what it counted as the defect. Six tests here carried it, which is part of
    why the bug survived three audits.

    So the border is now what a reprojection/dither border actually is: a few
    pixels wide and *ramped*, so no single low level owns a real share of the
    canvas. Each test's own assertions are unchanged in kind.
    """
    cov = np.full((h, w), deep, dtype=np.float32)
    for k in range(border):
        v = deep * (k + 1) / (border + 1)
        cov[k, :] = np.minimum(cov[k, :], v)
        cov[-1 - k, :] = np.minimum(cov[-1 - k, :], v)
        cov[:, k] = np.minimum(cov[:, k], v)
        cov[:, -1 - k] = np.minimum(cov[:, -1 - k], v)
    return cov


def _enc(recipe: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(recipe).encode()).decode()


def test_proxy_coverage_loads_and_strides_the_sibling(tmp_path):
    """The preview/histogram paths feed EditContext.coverage via _proxy_coverage so
    the Coverage-leveling op works on the proxy and matches the full-res export."""
    from webapp.routers.editor import _proxy_coverage

    cov = np.arange(40 * 32, dtype=np.float32).reshape(40, 32)
    fp = tmp_path / "master.fits"
    fits.writeto(fp.with_name("master_coverage.fits"), cov)

    full = _proxy_coverage(str(fp), scale=1.0)
    assert full is not None and np.array_equal(full, cov)
    # A 2x proxy strides the coverage to match the decimated image.
    strided = _proxy_coverage(str(fp), scale=2.0)
    assert np.array_equal(strided, cov[::2, ::2])


def test_proxy_coverage_none_without_sibling(tmp_path):
    from webapp.routers.editor import _proxy_coverage

    assert _proxy_coverage(str(tmp_path / "master.fits"), scale=1.0) is None


def _write_linear_stack_fits(path, rgb):
    """Write an (H, W, 3) float32 array as a linear stack FITS cube."""
    cube = np.transpose(np.asarray(rgb, dtype=np.float32), (2, 0, 1))
    hdu = fits.PrimaryHDU(data=cube)
    hdu.header["BUNIT"] = "ADU"
    hdu.writeto(path, overwrite=True)


def test_fullres_export_keeps_nan_coverage_on_a_no_stretch_recipe(tmp_path):
    """The full-res export must mirror the live preview: its fallback STF
    autostretch renders uncovered (NaN) pixels as black 0, so it has to restore NaN
    afterwards. Otherwise a no-stretch export (empty recipe, or a recipe with no
    stretch op) bakes mosaic-gap / reproject-border "no coverage" to real black
    in the float32 FITS — diverging from the preview and making a re-edit treat
    the gap as covered black. Regression for the export path dropping the NaN
    restore that ``seestack/edit/pipeline.apply_recipe`` performs."""
    from webapp.pipeline import _render_recipe_fullres

    rng = np.random.default_rng(0)
    rgb = rng.uniform(0.01, 0.05, size=(64, 64, 3)).astype(np.float32)
    rgb[:12, :12, :] = np.nan          # uncovered corner (mosaic gap / reproj border)
    rgb[40:44, 40:44, :] = 0.8         # a bright star so the stretch has range
    fp = tmp_path / "master.fits"
    _write_linear_stack_fits(fp, rgb)

    def _noop(*a, **k):
        return None

    # Empty recipe → the default STF autostretch fallback runs. The gap must stay NaN.
    out, _ = _render_recipe_fullres(str(fp), {"ops": []}, _noop)
    out = np.asarray(out)
    assert np.isnan(out[:12, :12, :]).all(), "no-coverage gap baked to black on export"
    # The covered region is still finite and actually stretched (viewable).
    assert np.isfinite(out[20:24, 20:24, :]).all()
    assert float(np.nanmax(out)) > 0.5

    # A recipe with an explicit stretch op already preserved NaN — keep it green.
    stretch_recipe = {"ops": [{"id": "tone.stretch",
                               "params": {"mode": "stf"}, "enabled": True}]}
    out2, _ = _render_recipe_fullres(str(fp), stretch_recipe, _noop)
    assert np.isnan(np.asarray(out2)[:12, :12, :]).all()


# A *liveness* bound, not an assertion about the app: every claim this module
# makes is checked after the wait returns, and a job that never finishes still
# fails here — just later. 30.0 was the lowest budget of the fourteen
# `_wait_job` helpers in `tests/webapp` (every other module sits at 60–180), and
# this one waits on the heaviest jobs of the lot: the editor's *print* export
# renders the picture onto a whole sheet of paper (A3 at 300 dpi is ~3500×4960
# px, from a 3000×2000 master). Measured on a 4-core box:
# `test_export_print_is_fitted_to_the_paper_and_carries_its_dpi` takes **6.3 s**
# alone and **11.1 s** under six busy CPUs — but it timed out under the suite's
# own `-n 4` (AGENTS.md §7), where the other three workers are stacking, so the
# real margin was under 3×. Raised to the 120.0 the two sibling *export* modules
# already use (`test_editor_export_carries_the_light.py`,
# `test_pictures_archive.py`), so this module is no longer the outlier.
# **Do not tidy it back down**: a red suite from a starved worker reads exactly
# like a red `main`, which §2 makes the next run's first task.
def _wait_job(client, job_id, timeout=120.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = client.get(f"/api/jobs/{job_id}").json()
        if j["state"] in ("done", "error", "cancelled", "interrupted"):
            return j
        time.sleep(0.2)
    raise AssertionError("job did not finish in time")


def _set_fwhm(data_root, safe, values):
    """Set fwhm_px on the target's frames (in id order) and mark them accepted."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            frames = list(proj.iter_frames())
            for f, v in zip(frames, values):
                proj.update_frame(f.id, fwhm_px=v, accept=True)
        finally:
            proj.close()
    finally:
        lib.close()


def test_psf_suggestion_from_median_fwhm(client, built_library, data_root):
    """And the σ it answers is one the ``psf_sigma`` slider has a stop for.

    It used to be ``round(σ, 2)``: on this very FWHM that is **1.27**, against a
    control whose step is 0.1 — a value the slider cannot be dragged to, printed
    on a button beside a readout that shows 1.27 and a thumb that sits between
    two stops. Asserted against the op's own ``EditParam`` rather than against a
    tolerance, so the step moving is a failure here rather than a silent
    off-grid suggestion (``tests/test_edit_suggestion_grid.py`` sweeps all ten).
    """
    import math

    from seestack.edit.registry import param_grid, param_spec

    _set_fwhm(data_root, "M_42", [2.0, 3.0, 4.0])
    r = client.get("/api/targets/M_42/editor/psf-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["fwhm_px"] == 3.0  # median of 2, 3, 4, in the frames' QC units
    # … and the σ is sized to that star on the master: ×2 for QC's half-res
    # green plane (this target has no drizzled run).
    assert body["master_fwhm_px"] == 6.0
    expected_sigma = 6.0 / (2.0 * math.sqrt(2.0 * math.log(2.0)))
    step = param_spec("detail.deconvolve", "psf_sigma").step
    assert body["psf_sigma"] in param_grid("detail.deconvolve", "psf_sigma")
    # The nearest stop to the real σ, not merely a nearby one.
    assert abs(body["psf_sigma"] - expected_sigma) <= step / 2 + 1e-9


def test_psf_suggestion_none_without_fwhm(client, built_library):
    # No frame carries an FWHM → both fields null (button won't be offered).
    r = client.get("/api/targets/M_42/editor/psf-suggestion")
    assert r.status_code == 200
    assert r.json() == {"fwhm_px": None, "psf_sigma": None, "master_fwhm_px": None}


def test_psf_suggestion_clamps_to_op_range(client, built_library, data_root):
    # A huge FWHM would map to σ well above the op's 5.0 ceiling; it's clamped.
    _set_fwhm(data_root, "M_42", [30.0, 30.0, 30.0])
    body = client.get("/api/targets/M_42/editor/psf-suggestion").json()
    assert body["psf_sigma"] == 5.0


def test_sharpen_suggestion_from_median_fwhm(client, built_library, data_root):
    import math

    _set_fwhm(data_root, "M_42", [2.0, 3.0, 4.0])
    r = client.get("/api/targets/M_42/editor/sharpen-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["fwhm_px"] == 3.0  # median of 2, 3, 4
    assert body["master_fwhm_px"] == 6.0  # the same star on the master grid
    # radius ≈ the star's Gaussian σ, on the op's own stops — read off the
    # ``EditParam`` rather than re-implementing its step here, which is the copy
    # this change removed from three modules.
    from seestack.edit.registry import param_grid, param_spec

    expected = 6.0 / (2.0 * math.sqrt(2.0 * math.log(2.0)))
    assert body["radius"] in param_grid("detail.sharpen", "radius")
    assert abs(body["radius"] - expected) <= param_spec(
        "detail.sharpen", "radius").step / 2 + 1e-9


def test_sharpen_suggestion_none_without_fwhm(client, built_library):
    r = client.get("/api/targets/M_42/editor/sharpen-suggestion")
    assert r.status_code == 200
    assert r.json() == {"fwhm_px": None, "radius": None, "master_fwhm_px": None}


def test_sharpen_suggestion_clamps_to_op_range(client, built_library, data_root):
    # A tiny FWHM would map below the op's 0.5 floor; a huge one above its 10 ceiling.
    _set_fwhm(data_root, "M_42", [0.5, 0.5, 0.5])
    assert client.get("/api/targets/M_42/editor/sharpen-suggestion").json()["radius"] == 0.5
    _set_fwhm(data_root, "M_42", [40.0, 40.0, 40.0])
    assert client.get("/api/targets/M_42/editor/sharpen-suggestion").json()["radius"] == 10.0


def test_star_size_suggestion_from_median_fwhm(client, built_library, data_root):
    _set_fwhm(data_root, "M_42", [2.0, 3.0, 4.0])
    r = client.get("/api/targets/M_42/editor/star-size-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["fwhm_px"] == 3.0  # median of 2, 3, 4
    assert body["master_fwhm_px"] == 6.0
    assert body["size"] == 6  # round(6.0) master px, an int in [1, 8]


def test_star_size_suggestion_none_without_fwhm(client, built_library):
    r = client.get("/api/targets/M_42/editor/star-size-suggestion")
    assert r.status_code == 200
    assert r.json() == {"fwhm_px": None, "size": None, "master_fwhm_px": None}


def test_star_size_suggestion_clamps_to_op_range(client, built_library, data_root):
    # A tiny FWHM floors at the op's min of 1; a huge one caps at its max of 8.
    _set_fwhm(data_root, "M_42", [0.2, 0.2, 0.2])
    assert client.get("/api/targets/M_42/editor/star-size-suggestion").json()["size"] == 1
    _set_fwhm(data_root, "M_42", [40.0, 40.0, 40.0])
    assert client.get("/api/targets/M_42/editor/star-size-suggestion").json()["size"] == 8


def test_from_your_stars_suggestions_follow_the_edited_runs_drizzle(
        client, built_library, data_root):
    """A drizzled run's master pixels are finer, so the same frames' star is
    bigger on it: ``run_id`` picks the run, and without one the target's newest
    run decides (an older client never sends it). An unknown run is a 404."""
    _set_fwhm(data_root, "M_42", [2.0, 2.0, 2.0])
    plain = _make_run(data_root, "M_42", basename="plain",
                      ts="2026-05-01T00:00:00Z",
                      options_json='{"drizzle": false}')
    drizzled = _make_run(data_root, "M_42", basename="drz",
                         ts="2026-05-02T00:00:00Z",
                         options_json='{"drizzle": true, "drizzle_scale": 1.5}')
    for path in ("psf-suggestion", "sharpen-suggestion", "star-size-suggestion"):
        base = f"/api/targets/M_42/editor/{path}"
        newest = client.get(base).json()
        assert newest["fwhm_px"] == 2.0
        assert newest["master_fwhm_px"] == 6.0  # 2 × 2 (QC half-res) × 1.5
        assert client.get(f"{base}?run_id={drizzled}").json() == newest
        on_plain = client.get(f"{base}?run_id={plain}").json()
        assert on_plain["fwhm_px"] == 2.0
        assert on_plain["master_fwhm_px"] == 4.0
        assert client.get(f"{base}?run_id=99999").status_code == 404
    assert client.get(
        f"/api/targets/M_42/editor/star-size-suggestion?run_id={drizzled}"
    ).json()["size"] == 6
    assert client.get(
        f"/api/targets/M_42/editor/star-size-suggestion?run_id={plain}"
    ).json()["size"] == 4


def test_from_your_stars_on_an_export_reads_its_sources_drizzle(
        client, built_library, data_root):
    """An editor export stores its recipe, not stack knobs, so it used to read
    as undrizzled: on an export of a ×1.5 drizzle every star-derived number was
    ⅔ of the star (Scout 2026-10-20, sweep (2)). The export's grid is its
    source's — walked down a chain of exports — times any resize its recipe did."""
    import json

    _set_fwhm(data_root, "M_42", [2.0, 2.0, 2.0])
    src = _make_run(data_root, "M_42", basename="drz", ts="2026-05-01T00:00:00Z",
                    options_json='{"drizzle": true, "drizzle_scale": 1.5}')
    export = _make_run(data_root, "M_42", basename="drz_edit",
                       ts="2026-05-02T00:00:00Z",
                       options_json=json.dumps({
                           "editor_recipe": {"ops": [{"id": "tone.white_balance"}]},
                           "derived_from": src, "display_space": True}))
    halved = _make_run(data_root, "M_42", basename="drz_edit_edit",
                       ts="2026-05-03T00:00:00Z",
                       options_json=json.dumps({
                           "editor_recipe": {"ops": [
                               {"id": "geometry.resize", "params": {"scale": 0.5}},
                               {"id": "geometry.resize", "params": {"scale": 2.0},
                                "enabled": False}]},
                           "derived_from": export, "display_space": True}))
    base = "/api/targets/M_42/editor/star-size-suggestion"
    assert client.get(f"{base}?run_id={src}").json()["master_fwhm_px"] == 6.0
    assert client.get(f"{base}?run_id={export}").json()["master_fwhm_px"] == 6.0
    assert client.get(f"{base}?run_id={halved}").json()["master_fwhm_px"] == 3.0
    # The newest run (no run_id) is the halved export, and Auto agrees with it.
    assert client.get(base).json()["master_fwhm_px"] == 3.0
    a = client.post(
        f"/api/targets/M_42/stack-runs/{export}/editor/auto-analysis").json()
    assert a["median_fwhm"] == 6.0


def test_run_grid_supersampling_survives_a_pruned_source_and_a_cycle():
    from webapp.routers.editor import run_grid_supersampling

    class _Run:
        def __init__(self, rid, options_json):
            self.id, self.options_json = rid, options_json

    orphan = _Run(2, '{"editor_recipe": {"ops": [{"id": "geometry.resize", '
                     '"params": {"scale": 0.5}}]}, "derived_from": 1}')
    assert run_grid_supersampling(orphan, [orphan]) == 0.5
    assert run_grid_supersampling(orphan) == 0.5
    a = _Run(3, '{"editor_recipe": {"ops": []}, "derived_from": 4}')
    b = _Run(4, '{"editor_recipe": {"ops": []}, "derived_from": 3}')
    assert run_grid_supersampling(a, [a, b]) == 1.0
    assert run_grid_supersampling(None) == 1.0


def test_auto_analysis_star_size_is_on_the_runs_master_grid(
        client, built_library, data_root):
    """Auto's sharpen radius — and the star size it reports beside it — read
    the frames' QC FWHM converted onto this run's master (×2 half-res, × its
    drizzle), not the raw QC number."""
    _set_fwhm(data_root, "M_42", [2.0, 2.0, 2.0])
    rid = _make_run(data_root, "M_42", is_mosaic=False,
                    options_json='{"drizzle": true, "drizzle_scale": 1.5}')
    a = client.post(f"/api/targets/M_42/stack-runs/{rid}/editor/auto-analysis").json()
    assert a["median_fwhm"] == 6.0
    sharpen = client.get(
        f"/api/targets/M_42/editor/sharpen-suggestion?run_id={rid}").json()
    assert a["sharpen_radius"] == sharpen["radius"]


def test_denoise_suggestion_from_image_noise(client, solved_library):
    # The run's proxy has a bright blob on a noisy sky (see _make_run), so the
    # endpoint returns a measurable noise σ and a usable in-range strength.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="denoise_src")
    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/denoise-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["noise_sigma"] is not None and body["noise_sigma"] > 0
    assert 0.1 <= body["strength"] <= 1.0


def test_denoise_suggestion_empty_recipe_matches_raw(client, solved_library):
    # Backward compatibility: passing an (effectively empty) recipe measures the
    # bare proxy exactly like passing no recipe at all — the per-op button and the
    # "Your data" noise chip must agree when nothing precedes denoise.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="denoise_bc")
    raw = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/denoise-suggestion").json()
    q = _enc({"ops": [{"id": "detail.denoise", "uid": "dn1", "params": {}}]})
    withrec = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/denoise-suggestion"
        f"?recipe={q}&uid=dn1").json()
    assert withrec["noise_sigma"] == raw["noise_sigma"]
    assert withrec["strength"] == raw["strength"]


def test_denoise_suggestion_measures_image_entering_the_op(client, solved_library):
    # Recipe-aware: a linear op ahead of denoise changes the noise the op will
    # actually receive, so the suggestion must reflect it rather than the raw proxy.
    # A strong sharpen before denoise amplifies high-frequency noise, so the
    # measured σ entering denoise is strictly higher than the bare-proxy σ.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="denoise_aware")
    raw = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/denoise-suggestion").json()
    recipe = {"ops": [
        {"id": "detail.sharpen", "uid": "sh1", "params": {"amount": 1.0, "radius": 2.0}},
        {"id": "detail.denoise", "uid": "dn1", "params": {}},
    ]}
    q = _enc(recipe)
    aware = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/denoise-suggestion"
        f"?recipe={q}&uid=dn1").json()
    assert aware["noise_sigma"] is not None
    assert aware["noise_sigma"] > raw["noise_sigma"]
    assert 0.1 <= aware["strength"] <= 1.0


def test_levels_suggestion_from_image(client, solved_library):
    # A stretch places the image into display space; the Levels suggestion then
    # measures black/white from the image *entering* the Levels op (the stretch
    # applied), so it returns a usable in-range pair with white > black.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="levels_src")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.6, "black": 0.35}},
        {"id": "tone.levels", "uid": "lv1", "params": {}},
    ]}
    q = _enc(recipe)
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/levels-suggestion?recipe={q}&uid=lv1")
    assert r.status_code == 200
    body = r.json()
    assert body["black"] is not None and body["white"] is not None
    assert 0.0 <= body["black"] < body["white"] <= 1.0
    # The payload carries the optional midtone gamma field (a float lift or null).
    assert "gamma" in body
    assert body["gamma"] is None or (0.1 <= body["gamma"] <= 5.0)
    # gamma_target names the goal the lift solves for; present iff a gamma is
    # suggested, and it's the engine's target grey (0..1).
    if body["gamma"] is None:
        assert body["gamma_target"] is None
    else:
        from seestack.edit.levels import GAMMA_TARGET
        assert body["gamma_target"] == GAMMA_TARGET


def test_levels_suggestion_unknown_uid_falls_back(client, solved_library):
    # An absent uid drops the tone.levels op(s) and measures the rest, so a stale
    # uid still yields a sensible (non-self-referential) suggestion rather than 404.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="levels_fb")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.6, "black": 0.35}},
        {"id": "tone.levels", "uid": "lv1", "params": {}},
    ]}
    q = _enc(recipe)
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/levels-suggestion?recipe={q}&uid=zzz")
    assert r.status_code == 200
    body = r.json()
    assert body["black"] is not None and body["white"] is not None
    assert body["white"] > body["black"]


def test_op_input_histogram_is_the_image_entering_the_op(client, solved_library):
    # The Levels/Curves guides are positions on the histogram of the picture
    # *entering* the op. The main histogram is the finished picture's: behind a
    # Levels op with black=0.3 it has every pixel the op crushed piled at 0 and the
    # rest spread over the full range, so a "B" line at 0.3 drawn on it marks data
    # that is not black at all. This endpoint measures what the op receives.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="op_input_hist")
    stretch = {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.6, "black": 0.35}}
    levels = {"id": "tone.levels", "uid": "lv1", "params": {"black": 0.3, "white": 0.9}}
    full = {"ops": [stretch, levels]}
    q = _enc(full)
    base = f"/api/targets/{safe}/stack-runs/{rid}/editor"
    r = client.get(f"{base}/op-input-histogram?recipe={q}&uid=lv1")
    assert r.status_code == 200
    entering = r.json()
    finished = client.get(f"{base}/histogram?recipe={q}").json()
    for key in ("bins", "edges", "r", "g", "b"):
        assert key in entering
    assert entering["bins"] == finished["bins"]

    # It is exactly the stretch-only picture's histogram — what Levels receives.
    want = client.get(f"{base}/histogram?recipe={_enc({'ops': [stretch]})}").json()
    assert entering["g"] == want["g"]

    # …and not the finished picture's: below the 0.3 black point the entering
    # histogram has real data, which Levels has moved to the bottom bin.
    edge = int(0.3 * entering["bins"])
    assert sum(entering["g"][1:edge]) > 0
    assert entering["g"] != finished["g"]
    assert finished["g"][0] > entering["g"][0]

    # A Curves op is measured the same way (everything before it applied).
    curves = {"id": "tone.curves", "uid": "c1", "params": {}}
    q2 = _enc({"ops": [stretch, curves, levels]})
    r2 = client.get(f"{base}/op-input-histogram?recipe={q2}&uid=c1")
    assert r2.status_code == 200 and r2.json()["g"] == want["g"]


def test_stretch_suggestion_from_image(client, solved_library):
    # The Stretch op receives the run's *linear* proxy; the suggestion measures it
    # (no stretch in the sub-recipe) and returns an in-range asinh strength/black
    # plus the target grey it solves the sky median to.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="stretch_src")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.5, "black": 0.35}},
    ]}
    q = _enc(recipe)
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/stretch-suggestion?recipe={q}&uid=s1")
    assert r.status_code == 200
    body = r.json()
    assert body["stretch"] is not None and body["black"] is not None
    assert 0.0 <= body["stretch"] <= 1.0
    assert 0.0 <= body["black"] <= 1.0
    # target_bg names the goal the strength solves for; it's the engine's target.
    from seestack.edit.stretch import STRETCH_TARGET_BG
    assert body["target_bg"] == STRETCH_TARGET_BG


def test_stretch_suggestion_unknown_uid_falls_back(client, solved_library):
    # An absent uid drops the tone.stretch op(s) and measures the linear proxy, so
    # a stale uid still yields a sensible suggestion (never the stretch's own
    # output) rather than a 404.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="stretch_fb")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.5, "black": 0.35}},
    ]}
    q = _enc(recipe)
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/stretch-suggestion?recipe={q}&uid=zzz")
    assert r.status_code == 200
    body = r.json()
    assert body["stretch"] is not None and body["black"] is not None


def test_stretch_suggestion_threads_already_display(client, solved_library, monkeypatch):
    # Regression: stretch_suggestion must build its EditContext with the run's
    # already_display flag, like every sibling suggestion endpoint. For a
    # display-space run the ctx must carry already_display=True — without it, a
    # re-edited export would double-stretch in the stretch measurement should the
    # endpoint ever enable the auto-stretch fallback (latent trap, closed here).
    import webapp.routers.editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _register_display_space_run(solved_library, safe, "stretch_disp",
                                      json.dumps({"display_space": True}))

    captured = {}
    real_apply = editor_mod.apply_recipe

    def _spy(rgb, recipe, ctx, *args, **kwargs):
        captured["already_display"] = ctx.already_display
        return real_apply(rgb, recipe, ctx, *args, **kwargs)

    monkeypatch.setattr(editor_mod, "apply_recipe", _spy)
    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1",
                       "params": {"stretch": 0.5, "black": 0.35}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/stretch-suggestion?recipe={q}&uid=s1")
    assert r.status_code == 200
    assert captured["already_display"] is True


def test_curve_suggestion_from_image(client, solved_library):
    # A stretch places the image into display space; the Curve suggestion then
    # measures the histogram *entering* the Curves op and returns a gentle,
    # strictly-monotone starting curve (endpoints pinned, midtone lifted).
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="curve_src")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.7, "black": 0.3}},
        {"id": "tone.curves", "uid": "cv1", "params": {}},
    ]}
    q = _enc(recipe)
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/curve-suggestion?recipe={q}&uid=cv1")
    assert r.status_code == 200
    body = r.json()
    pts = body["points"]
    assert pts is not None, "a stretched Seestar stack should yield a starting curve"
    # Endpoints pinned; strictly monotone in both axes (never inverts/posterises).
    assert pts[0] == [0.0, 0.0] and pts[-1] == [1.0, 1.0]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    assert all(b > a for a, b in zip(xs, xs[1:]))
    assert all(b > a for a, b in zip(ys, ys[1:]))
    # target_bg names the goal the *data-driven midtone lift* solves for. It is set
    # on that branch only: the sky-anchored fallback (which this synthetic
    # sky-dominated stack takes, since its median IS its sky) pins the background
    # and lifts a shoulder above it, so there is no target grey to name.
    from seestack.edit.curve import CURVE_TARGET_BG
    assert body["target_bg"] in (None, CURVE_TARGET_BG)
    if body["target_bg"] is not None:
        mid = next(p for p in pts if p[1] > p[0])
        assert mid[1] <= CURVE_TARGET_BG + 1e-6


def test_curve_suggestion_is_the_curve_auto_contrast_will_actually_apply(
        client, solved_library):
    """The editor draws this response as the ghost behind the Curves op's flat
    identity line, and bakes it on click — so it has to be what the op applies,
    on *both* of the op's branches.

    It used to return ``null`` whenever the data-driven lift declined, while the
    render went on applying a fallback curve: the widget drew a straight line
    contradicting the preview beside it, and "Bake to edit" had nothing to bake.
    """
    import seestack.edit.curve as curve_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="curve_parity")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.7, "black": 0.3}},
        {"id": "tone.curves", "uid": "cv1", "params": {}},
    ]}
    q = _enc(recipe)
    url = (f"/api/targets/{safe}/stack-runs/{rid}/editor/curve-suggestion"
           f"?recipe={q}&uid=cv1")

    # Force the branch the op takes on a sky-dominated stack: the data-driven lift
    # declines, and the sky-anchored fallback is what gets rendered.
    original = curve_mod.suggest_tone_curve
    curve_mod.suggest_tone_curve = lambda *a, **k: None
    try:
        body = client.get(url).json()
    finally:
        curve_mod.suggest_tone_curve = original

    pts = body["points"]
    assert pts is not None, "the fallback is applied, so it must be drawn"
    assert pts[0] == [0.0, 0.0] and pts[-1] == [1.0, 1.0]
    assert len(pts) >= 3, "a drawn fallback is never the bare identity"
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    assert all(b > a for a, b in zip(xs, xs[1:]))
    assert all(b > a for a, b in zip(ys, ys[1:]))
    # The fallback pins the sky and lifts a shoulder above it — there is no midtone
    # target to name, so it must not claim one.
    assert body["target_bg"] is None


def test_curve_suggestion_unknown_uid_falls_back(client, solved_library):
    # An absent uid drops the tone.curves op(s) and measures the rest, so a stale
    # uid still yields a sensible suggestion (200, not 404).
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="curve_fb")
    recipe = {"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"stretch": 0.7, "black": 0.3}},
        {"id": "tone.curves", "uid": "cv1", "params": {}},
    ]}
    q = _enc(recipe)
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/curve-suggestion?recipe={q}&uid=zzz")
    assert r.status_code == 200
    # points may be a valid curve or null on degenerate data, but never an error.
    assert "points" in r.json()


def test_ops_schema(client):
    r = client.get("/api/editor/ops/schema")
    assert r.status_code == 200
    ops = r.json()
    ids = {o["id"] for o in ops}
    assert {"tone.stretch", "tone.curves", "detail.denoise", "stars.reduce",
            "geometry.crop", "background.final_gradient"} <= ids
    stretch = next(o for o in ops if o["id"] == "tone.stretch")
    assert stretch["is_stretch"] is True
    assert any(p["key"] == "stretch" for p in stretch["params"])
    # the curve param surfaces with the new "curve" type
    curves = next(o for o in ops if o["id"] == "tone.curves")
    assert curves["params"][0]["type"] == "curve"
    # the `heavy` hint (drives the editor's adaptive preview debounce) is exposed:
    # the iterative/restoration ops are heavy, the cheap tone ops are not.
    heavy = {o["id"] for o in ops if o.get("heavy")}
    assert {"detail.denoise", "detail.deconvolve"} <= heavy
    assert "tone.saturation" not in heavy
    assert "tone.stretch" not in heavy


def test_recipe_round_trip_and_validation(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    assert client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe").json()["ops"] == []

    recipe = {"ops": [
        {"id": "tone.stretch", "params": {"stretch": 0.6, "black": 0.4}},
        {"id": "bogus.op", "params": {}},            # dropped by validation
        {"id": "tone.saturation", "params": {"amount": 1.4}},
    ]}
    put = client.put(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe", json=recipe)
    assert put.status_code == 200
    saved = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe").json()
    assert [o["id"] for o in saved["ops"]] == ["tone.stretch", "tone.saturation"]
    assert saved["base_run_id"] == rid


def test_a_non_finite_param_is_not_a_500(client, solved_library):
    from seestack.edit.registry import get_op

    # ``Infinity`` is legal in the JSON the server parses; an infinite int param
    # used to raise OverflowError out of recipe validation on save and on preview.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    body = '{"ops": [{"id": "background.subtract", "params": {"box_size": Infinity}}]}'
    put = client.put(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe", content=body,
                     headers={"content-type": "application/json"})
    assert put.status_code == 200
    saved = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe").json()
    assert saved["ops"][0]["params"]["box_size"] == get_op("background.subtract").defaults()["box_size"]
    q = base64.urlsafe_b64encode(body.encode()).decode()
    prev = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/preview?recipe={q}")
    assert prev.status_code == 200


def test_an_overflowing_integer_param_is_not_a_500(client, solved_library):
    from seestack.edit.registry import get_op

    # A JSON integer literal too big for a float raised OverflowError out of
    # recipe validation — the case the ``Infinity`` guard above never sees.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    body = '{"ops": [{"id": "background.subtract", "params": {"box_size": 1%s}}]}' % ("0" * 400)
    put = client.put(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe", content=body,
                     headers={"content-type": "application/json"})
    assert put.status_code == 200
    saved = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe").json()
    assert saved["ops"][0]["params"]["box_size"] == get_op("background.subtract").defaults()["box_size"]


@pytest.mark.parametrize("body", [
    '{"ops": 5}',
    '{"ops": true}',
    '{"ops": [], "version": Infinity}',
])
def test_a_malformed_recipe_body_is_not_a_500(client, solved_library, body):
    # ``put_recipe`` takes an unvalidated ``dict`` body: a non-list ``ops`` raised
    # TypeError out of the op loop, and an infinite ``version`` OverflowError out
    # of ``int()`` — both unhandled 500s, on save and on the query-recipe preview.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    put = client.put(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe", content=body,
                     headers={"content-type": "application/json"})
    assert put.status_code == 200
    saved = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe").json()
    assert saved["ops"] == []
    q = base64.urlsafe_b64encode(body.encode()).decode()
    prev = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/preview?recipe={q}")
    assert prev.status_code == 200


def test_previous_recipe_carry_over(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # An older run the user edited...
    old = _make_run(solved_library, safe, basename="run_old",
                    ts="2026-05-01T00:00:00Z")
    client.put(f"/api/targets/{safe}/stack-runs/{old}/editor/recipe",
               json={"ops": [{"id": "tone.stretch", "params": {"stretch": 0.7}},
                             {"id": "tone.saturation", "params": {"amount": 1.3}}]})
    # ...and a newer run with no saved edit yet.
    new = _make_run(solved_library, safe, basename="run_new",
                    ts="2026-05-03T00:00:00Z")

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{new}/editor/previous-recipe").json()
    assert body["run_id"] == old
    assert body["count"] == 2
    assert [o["id"] for o in body["ops"]] == ["tone.stretch", "tone.saturation"]
    # The ops are validated on load (each param clamped/filled), so they're safe to
    # apply straight into the working recipe.
    assert body["ops"][0]["params"]["stretch"] == 0.7

    # Asked from the *only* edited run, there's no other edited run → None.
    none = client.get(
        f"/api/targets/{safe}/stack-runs/{old}/editor/previous-recipe").json()
    assert none["run_id"] is None
    assert none["ops"] == [] and none["count"] == 0


def _overwrite_fits(data_root, safe, cube, basename="master"):
    """Replace a run's output FITS with a custom ``(3, H, W)`` cube (before any
    proxy is cached), so an endpoint test can control the classified content."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            fp = Path(proj.project_dir) / "output" / f"{basename}.fits"
            fits.writeto(fp, np.asarray(cube, dtype="float32"), overwrite=True)
        finally:
            proj.close()
    finally:
        lib.close()


@pytest.fixture
def uncatalogued_target(monkeypatch):
    """The shared library's target sits at the Orion Nebula's coordinates, so the
    bundled catalogue calls it a **nebula** — and since the catalogue veto
    (``presets.reconcile_with_catalog``) a star-only field planted there is,
    correctly, *not* a star cluster. The tests that use this fixture are about how
    a pixel verdict is wired (which preset, which bucket), not about which object
    the target is, so they give it no catalogue identity: the pixels decide alone,
    exactly as they do for an uncatalogued patch of sky. The veto itself is pinned
    by the ``catalogue`` tests below."""
    from webapp.routers import editor as editor_mod

    monkeypatch.setattr(editor_mod, "target_catalog_family", lambda entry: None)


def test_preset_suggestion_endpoint_classifies_a_star_cluster(client, solved_library,
                                                              uncatalogued_target):
    """The preset-suggestion endpoint classifies the run's own proxy and, on a clear
    archetype, names the matching built-in preset — a read-only hint (it never changes
    the Auto recipe). A star-dominated field → the Star-cluster preset."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="cluster_run", h=200, w=200)

    rng = np.random.default_rng(11)
    h, w = 200, 200
    yy, xx = np.mgrid[0:h, 0:w]
    lum = np.full((h, w), 0.02, np.float32)
    for _ in range(180):
        cy, cx = rng.uniform(3, h - 3), rng.uniform(3, w - 3)
        lum += 0.8 * rng.uniform(0.5, 1.0) * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / 2.0)
    lum += rng.normal(0, 0.004, (h, w)).astype("float32")
    _overwrite_fits(solved_library, safe, np.stack([lum, lum, lum]), basename="cluster_run")

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["preset_id"] == "globular_cluster"
    assert body["label"] and body["reason"]
    assert set(body) == {"preset_id", "label", "reason", "confidence"}


def test_preset_suggestion_measures_stars_at_the_runs_own_pixel_scale(
        client, solved_library, monkeypatch):
    """The chip's star/diffuse separator is a length on the **sensor**, so the
    endpoint has to tell the classifier how hard this run's proxy was decimated.

    Without it the same sky answers differently on two canvases: measured on the
    two bundled mosaic samples — which the sample data's own comment says "differ
    in scale alone" — the small one was called a *galaxy* and the full-size one a
    star cluster. ``build_proxy`` strides a master to <=1500 px, so the scale is
    a property of the run, and only the endpoint knows it.
    """
    from webapp.routers import editor as editor_mod

    seen: list[float] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        seen.append(kw.get("proxy_scale"))
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)

    safe = client.get("/api/targets").json()[0]["safe_name"]
    # 2000 px on the long edge is past the proxy cap (1920 whole, 1500 strided), so this run's proxy
    # is strided by two; the small one beside it is served whole.
    wide = _make_run(solved_library, safe, basename="wide_run", h=120, w=2000)
    small = _make_run(solved_library, safe, basename="small_run", h=120, w=200)

    for rid in (wide, small):
        assert client.post(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion"
        ).status_code == 200

    assert seen == [2.0, 1.0]


def test_preset_suggestion_classifies_the_picture_auto_is_about_to_make(
        client, solved_library, monkeypatch):
    """The chip must read the rectangle the border trim keeps, not the ragged
    fringe beside it.

    ``auto_recipe`` keys its taste profile on this very classification, and since
    v0.410.1 it reads it off ``presets.measured_region`` — the picture its own last
    op leaves behind. This endpoint asked the same question of the whole canvas, so
    one picture had two archetypes, and the canvas's was the worse of the two: a
    fringe one to three subs deep is several times grainier than the panels, that
    grain lifts the classifier's signal threshold until faint diffuse structure
    vanishes under it, and the verdict walks toward "star cluster". Measured on the
    engine's own ragged canvases, the verdict flips on 21 of 210 — the cheapest at
    a 9.8 % trim, inside the band AGENTS.md calls a healthy ragged edge
    (``tests/test_auto_noise_measure.py`` carries the numbers).

    Here it is the wiring: what *shape* the classifier is handed."""
    from webapp.routers import editor as editor_mod

    shapes: list[tuple[int, int]] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        shapes.append(None if rgb is None else tuple(rgb.shape[:2]))
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())

    assert client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion"
    ).status_code == 200

    # The trim this map asks for cuts the two outer rings of a four-pixel ramp —
    # the same rectangle `trim-suggestion` reports for it — so the classified
    # picture is 76x96 of the 80x100 canvas, not the canvas.
    assert shapes == [(76, 96)]


def _make_fringe_mosaic_run(data_root, safe, *, basename,
                            h: int = 80, w: int = 100) -> int:
    """A mosaic run whose *canvas* and whose *kept rectangle* classify differently.

    A small nebulous field inside a two-pixel ring of much coarser grain — the ring
    the border trim cuts. Classified whole it is **all** point sources
    (``star_share`` 1.0, ``ext_frac`` 0.0) and reads as a star cluster; classified
    on the rectangle the trim keeps it is the nebulous field it actually is, and
    nothing is confidently one archetype.

    The ring is deliberately far noisier than a real one-sub fringe (a fringe
    covered once against panels covered twelve times is ~3.5x grainier, not 30x),
    because a two-pixel ring is only ~5 % of an 80x100 canvas and the flip has to
    be unambiguous in one assertion. The same flip at **realistic** depth, on the
    ragged 300x600 canvases a mosaic actually stacks onto, is measured in
    ``tests/test_auto_noise_measure.py`` — 21 of 210, from a 9.8 % trim up.

    Shared by the "try this preset?" chip's test and the taste-profile bucket's,
    so the two are provably about one picture: they are the same classification
    read for two different purposes, which is the whole reason the second one went
    on reading the canvas after v0.492.49 narrowed the first.
    """
    rid = _make_run(data_root, safe, basename=basename, h=h, w=w, is_mosaic=True)
    _write_frame_coverage(data_root, safe, _ragged_border_coverage(h, w),
                          basename=basename)

    rng = np.random.default_rng(7)
    yy, xx = np.mgrid[0:h, 0:w]
    lum = np.full((h, w), 0.08, np.float32)
    lum += (0.05 * np.exp(-(((xx - w / 2) / 14.0) ** 2
                            + ((yy - h / 2) / 10.0) ** 2))).astype("float32")
    for _ in range(25):
        cy, cx = rng.uniform(5, h - 5), rng.uniform(5, w - 5)
        lum += (0.5 * rng.uniform(0.4, 1.0)
                * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / 2.2)).astype("float32")
    lum += rng.normal(0, 0.003, (h, w)).astype("float32")
    ring = np.zeros((h, w), bool)
    ring[:2, :] = ring[-2:, :] = True
    ring[:, :2] = ring[:, -2:] = True
    lum[ring] += rng.normal(0, 0.1, int(ring.sum())).astype("float32")
    _overwrite_fits(data_root, safe,
                    np.stack([lum, lum * 1.01, lum * 0.99]), basename=basename)
    return rid


def test_preset_suggestion_does_not_call_a_mosaic_a_star_cluster_off_its_fringe(
        client, solved_library):
    """And the symptom, end to end: the ``preset_id`` the editor prints.

    The picture is a small nebulous field inside a two-pixel ring of much coarser
    grain — the ring the trim cuts. Classified whole it is **all** point sources
    (``star_share`` 1.0, ``ext_frac`` 0.0) and the chip said *"your image looks
    like a Star cluster"*; classified on the rectangle the trim keeps it is the
    nebulous field it actually is, and the chip stays quiet.

    The ring here is deliberately far noisier than a real one-sub fringe (a fringe
    covered once against panels covered twelve times is ~3.5x grainier, not 30x),
    because a two-pixel ring is only ~5 % of an 80x100 canvas and the flip has to
    be unambiguous in one assertion. The same flip at **realistic** depth, on the
    ragged 300x600 canvases a mosaic actually stacks onto, is measured in
    ``tests/test_auto_noise_measure.py`` — 21 of 210, from a 9.8 % trim up."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="fringe_run")

    body = client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion").json()
    assert body["preset_id"] is None, body


@pytest.mark.usefixtures("measure_every_request")
def test_preset_suggestion_classifies_the_kept_picture_with_the_trim_off_too(
        client, solved_library, monkeypatch):
    """The chip's claim is about the **object**, so the border-trim preference must
    not move it — which is the opposite of what this test asserted until now, and
    the measurement is why.

    The gate was there by the rule Auto's own cues follow: with the trim off no
    crop runs, so the fringe *is* in the picture and the whole canvas looked like
    the honest thing to classify. But ``classify_target``'s signal threshold is
    **global** (``sky + max(0.06, 6·sky_sigma)``), so the fringe's grain hides
    faint diffuse structure in the *interior* too: the whole-canvas verdict is not
    a better description of the fringe-inclusive picture, it is a worse one.
    Measured over the engine's own 360 ragged four-panel canvases (9 bands × 8
    seeds × 5 σ, ``tests/test_auto_noise_measure.py``'s ``_ragged``): the two
    regions disagree on **5**, every one a confident whole-canvas ``cluster``
    (0.82–0.84) against a kept-rectangle *nothing*, none below a 15.4 % trim. So
    what the gate bought was an invented "Star cluster" chip on a canvas whose own
    content supports no verdict at all.

    The ``auto_crop`` field stays **accepted** — an older frontend sends one and
    dropping a request field would be an API break (§9) — it simply no longer
    changes the answer."""
    from webapp.routers import editor as editor_mod

    shapes: list[tuple[int, int]] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        shapes.append(None if rgb is None else tuple(rgb.shape[:2]))
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion"

    # The per-run override off, the override on, and the library-wide setting off
    # — three ways of saying "leave the fringe in", and the kept rectangle all
    # three times.
    assert client.post(url, json={"auto_crop": False}).status_code == 200
    assert client.post(url, json={"auto_crop": True}).status_code == 200
    assert client.put("/api/settings",
                      json={"auto_crop_border": False}).status_code == 200
    assert client.post(url).status_code == 200
    assert shapes == [(76, 96), (76, 96), (76, 96)]


def test_preset_suggestion_on_a_single_field_run_is_untouched(client,
                                                              solved_library, uncatalogued_target):
    """Upgrade safety as a property: a single-field run has no trim rectangle, so
    nothing is narrowed and the chip answers exactly what it answered before."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="single_run", h=200, w=200)

    rng = np.random.default_rng(11)
    h, w = 200, 200
    yy, xx = np.mgrid[0:h, 0:w]
    lum = np.full((h, w), 0.02, np.float32)
    for _ in range(180):
        cy, cx = rng.uniform(3, h - 3), rng.uniform(3, w - 3)
        lum += 0.8 * rng.uniform(0.5, 1.0) * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / 2.0)
    lum += rng.normal(0, 0.004, (h, w)).astype("float32")
    _overwrite_fits(solved_library, safe, np.stack([lum, lum, lum]),
                    basename="single_run")

    body = client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion").json()
    assert body["preset_id"] == "globular_cluster"


def test_preset_suggestion_endpoint_declines_on_a_blank_field(client, solved_library):
    """A structureless field yields no suggestion (preset_id=None) — the chip stays
    hidden and the general Auto recipe remains the fallback."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="blank_run", h=160, w=160)

    rng = np.random.default_rng(12)
    flat = np.full((160, 160), 0.1, np.float32) + rng.normal(0, 0.01, (160, 160)).astype("float32")
    _overwrite_fits(solved_library, safe, np.stack([flat, flat, flat]), basename="blank_run")

    body = client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion").json()
    assert body["preset_id"] is None
    assert body["label"] is None and body["reason"] is None


def test_auto_note_endpoint_returns_stored_note_only(client, solved_library):
    """The auto-note endpoint serves the plain-language note a background job
    stamped when it auto-edited a run (so the editor can explain a recipe the user
    didn't build), and returns None for a run no unattended job touched — so a
    hand-built recipe never surfaces a stale explanation."""
    from webapp.routers.editor import AUTO_EDIT_NOTE_PREFIX

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)

    # No note stored yet → None.
    body = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-note")
    assert body.status_code == 200
    assert body.json()["note"] is None

    # A background auto-edit job stamps its note as project meta.
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            proj.set_meta(f"{AUTO_EDIT_NOTE_PREFIX}{rid}",
                          "Auto-edited: flattened the background, then sharpened detail.")
        finally:
            proj.close()
    finally:
        lib.close()

    body = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-note").json()
    assert body["note"].startswith("Auto-edited:")
    assert "sharpened detail" in body["note"]

    # A different run without a stamped note still returns None.
    other = _make_run(solved_library, safe, basename="run_other",
                      ts="2026-05-04T00:00:00Z")
    assert client.get(
        f"/api/targets/{safe}/stack-runs/{other}/editor/auto-note").json()["note"] is None


def test_previous_recipe_prefers_the_newest_edited_run(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    a = _make_run(solved_library, safe, basename="run_a", ts="2026-05-01T00:00:00Z")
    b = _make_run(solved_library, safe, basename="run_b", ts="2026-05-02T00:00:00Z")
    client.put(f"/api/targets/{safe}/stack-runs/{a}/editor/recipe",
               json={"ops": [{"id": "tone.stretch", "params": {"stretch": 0.5}}]})
    client.put(f"/api/targets/{safe}/stack-runs/{b}/editor/recipe",
               json={"ops": [{"id": "tone.curves", "params": {}},
                             {"id": "tone.saturation", "params": {"amount": 1.2}}]})
    # A brand-new run gets the *most recent* edited run (b), not the oldest.
    new = _make_run(solved_library, safe, basename="run_c", ts="2026-05-03T00:00:00Z")
    body = client.get(
        f"/api/targets/{safe}/stack-runs/{new}/editor/previous-recipe").json()
    assert body["run_id"] == b
    assert [o["id"] for o in body["ops"]] == ["tone.curves", "tone.saturation"]


# --------------------------------------------------------------------------- #
# Scout 2026-10-21, sweep (1): "Use my previous edit" copied the other run's
# crop as raw fractions, so on a mosaic that grew a column it framed different
# sky. It now shares the reprocess carry's rule (pipeline._recrop_for_new_canvas).
# --------------------------------------------------------------------------- #

_PREV_CROP_OPS = [
    {"id": "tone.stretch", "enabled": True, "params": {"mode": "asinh", "stretch": 0.3}},
    {"id": "geometry.crop", "enabled": True,
     "params": {"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9}},
]


def _tan_run(data_root, safe, basename, *, w, h, crpix, ts, wcs=True):
    """A run whose master carries a plain TAN WCS (or none) on a ``w``×``h`` canvas."""
    rid = _make_run(data_root, safe, basename=basename, h=h, w=w, ts=ts)
    if wcs:
        lib = Library.open_or_create(data_root / "library")
        try:
            proj = lib.open_target(safe)
            try:
                fp = Path(proj.project_dir) / "output" / f"{basename}.fits"
            finally:
                proj.close()
        finally:
            lib.close()
        hdr = fits.Header()
        hdr["CTYPE1"], hdr["CTYPE2"] = "RA---TAN", "DEC--TAN"
        hdr["CRVAL1"], hdr["CRVAL2"] = 83.6, -5.4
        hdr["CRPIX1"], hdr["CRPIX2"] = crpix
        hdr["CDELT1"], hdr["CDELT2"] = -1e-3, 1e-3
        fits.writeto(fp, np.zeros((3, h, w), dtype=np.float32), hdr, overwrite=True)
    return rid


def _previous_ops(client, solved_library, *, dst_shape, dst_crpix, src_wcs=True,
                  dst_wcs=True):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    old = _tan_run(solved_library, safe, "run_old", w=200, h=240, crpix=(100.5, 120.5),
                   ts="2026-05-01T00:00:00Z", wcs=src_wcs)
    client.put(f"/api/targets/{safe}/stack-runs/{old}/editor/recipe",
               json={"ops": _PREV_CROP_OPS})
    dw, dh = dst_shape
    new = _tan_run(solved_library, safe, "run_new", w=dw, h=dh, crpix=dst_crpix,
                   ts="2026-05-03T00:00:00Z", wcs=dst_wcs)
    body = client.get(
        f"/api/targets/{safe}/stack-runs/{new}/editor/previous-recipe").json()
    assert body["run_id"] == old
    assert body["count"] == len(body["ops"])
    return body["ops"]


def test_previous_recipe_reaims_the_crop_onto_a_grown_mosaic_canvas(client, solved_library):
    """Fails before: the button returned x 0.1–0.9 on the 360 px canvas — 288 px
    of sky against the 160 px he framed."""
    ops = _previous_ops(client, solved_library, dst_shape=(360, 250),
                        dst_crpix=(100.5, 125.5))
    (crop,) = [o["params"] for o in ops if o["id"] == "geometry.crop"]
    assert crop["x0"] == pytest.approx(20 / 360, abs=1e-4)
    assert crop["x1"] == pytest.approx(180 / 360, abs=1e-4)
    assert crop["y0"] == pytest.approx(29 / 250, abs=1e-4)
    assert crop["y1"] == pytest.approx(221 / 250, abs=1e-4)
    assert [o["id"] for o in ops] == ["tone.stretch", "geometry.crop"]


def test_previous_recipe_drops_a_crop_it_cannot_place(client, solved_library):
    """No WCS on the older master and a different canvas → the crop is left off
    (the editor's own trim frames the new canvas); the tone look still comes."""
    ops = _previous_ops(client, solved_library, dst_shape=(360, 250),
                        dst_crpix=(100.5, 125.5), src_wcs=False)
    assert [o["id"] for o in ops] == ["tone.stretch"]


def test_previous_recipe_keeps_the_crop_on_an_unmoved_same_shape_canvas(
        client, solved_library):
    ops = _previous_ops(client, solved_library, dst_shape=(200, 240),
                        dst_crpix=(100.5, 120.5))
    assert [o["params"] for o in ops if o["id"] == "geometry.crop"] == [
        _PREV_CROP_OPS[1]["params"]]


def test_previous_recipe_none_when_no_edits(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    r1 = _make_run(solved_library, safe, basename="run1", ts="2026-05-01T00:00:00Z")
    _make_run(solved_library, safe, basename="run2", ts="2026-05-02T00:00:00Z")
    # Neither run has a saved recipe → nothing to carry over.
    body = client.get(
        f"/api/targets/{safe}/stack-runs/{r1}/editor/previous-recipe").json()
    assert body["run_id"] is None and body["ops"] == []


def test_default_recipe_unset_is_empty(client, built_library):
    # No default saved yet → the editor is told there's nothing to offer.
    body = client.get("/api/editor/default-recipe").json()
    assert body["ops"] == [] and body["count"] == 0


def test_default_recipe_set_get_and_clear(client, built_library):
    # Saving the current edit as the default validates the ops (drops unknown ops)
    # and stores it library-wide.
    put = client.put("/api/editor/default-recipe", json={"ops": [
        {"id": "tone.stretch", "params": {"stretch": 0.65}},
        {"id": "bogus.op", "params": {}},                 # dropped by validation
        {"id": "tone.saturation", "params": {"amount": 1.3}},
    ]})
    assert put.status_code == 200
    assert [o["id"] for o in put.json()["ops"]] == ["tone.stretch", "tone.saturation"]
    assert put.json()["count"] == 2

    # A later GET returns the same validated recipe (params clamped/filled).
    got = client.get("/api/editor/default-recipe").json()
    assert [o["id"] for o in got["ops"]] == ["tone.stretch", "tone.saturation"]
    assert got["ops"][0]["params"]["stretch"] == 0.65
    assert got["count"] == 2

    # DELETE clears it → back to "no default".
    deleted = client.delete("/api/editor/default-recipe").json()
    assert deleted["ops"] == [] and deleted["count"] == 0
    assert client.get("/api/editor/default-recipe").json()["count"] == 0


def test_default_recipe_empty_put_clears(client, built_library):
    client.put("/api/editor/default-recipe",
               json={"ops": [{"id": "tone.stretch", "params": {"stretch": 0.5}}]})
    assert client.get("/api/editor/default-recipe").json()["count"] == 1
    # Putting an empty op list is an explicit "clear", same as DELETE.
    client.put("/api/editor/default-recipe", json={"ops": []})
    assert client.get("/api/editor/default-recipe").json()["count"] == 0


# ---- Adaptive Auto: the per-library taste profile --------------------------

def test_auto_preferences_unset_is_neutral(client, built_library):
    body = client.get("/api/editor/auto-preferences").json()
    assert body["neutral"] is True
    assert body["biases"] == {}
    assert body["note"] is None


def test_auto_feedback_records_and_resets(client, built_library):
    # A "too dark" cue biases brightness up and yields a plain-language note.
    r = client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_dark"})
    assert r.status_code == 200
    body = r.json()
    assert body["neutral"] is False
    assert body["biases"]["brightness"] == 1
    assert body["note"] and "brighter" in body["note"]
    # It persists across a fresh GET.
    assert client.get("/api/editor/auto-preferences").json()["biases"]["brightness"] == 1
    # Reset clears it back to neutral.
    d = client.delete("/api/editor/auto-preferences").json()
    assert d["neutral"] is True and d["biases"] == {}
    assert client.get("/api/editor/auto-preferences").json()["neutral"] is True


def test_auto_preferences_report_a_faded_taste(client, built_library):
    """Recency decay reaches the editor: a taste the owner stopped reinforcing has
    already eased off by the time the endpoint serves it, and the response says so
    rather than letting the "why Auto shifted" note quietly vanish."""
    import json as _json

    from seestack.edit import auto_prefs

    client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_dark"})
    fresh = client.get("/api/editor/auto-preferences").json()
    assert fresh["biases"]["brightness"] == 1
    assert fresh["fade_note"] is None          # nothing has faded yet

    # Age the stored stamp past one decay period, exactly as the clock would.
    from seestack.io.library import Library

    key = "editor_auto_preferences"
    lib = Library.open_or_create(built_library / "library")
    try:
        stored = _json.loads(lib.get_meta(key))
        stored["stamps"]["brightness"] -= (auto_prefs.DECAY_DAYS + 1) * 86400.0
        lib.set_meta(key, _json.dumps(stored))
    finally:
        lib.close()

    aged = client.get("/api/editor/auto-preferences").json()
    assert aged["neutral"] is True and aged["biases"] == {}
    assert aged["note"] is None
    assert aged["fade_note"] and "measured default" in aged["fade_note"]


def test_auto_feedback_unknown_cue_is_rejected(client, built_library):
    r = client.post("/api/editor/auto-preferences/feedback", json={"cue": "make_it_pop"})
    assert r.status_code == 422
    # The store is untouched — a stale/garbage cue can't corrupt the profile.
    assert client.get("/api/editor/auto-preferences").json()["neutral"] is True


def test_auto_feedback_shifts_the_auto_recipe(client, solved_library):
    """The point of the feature: feedback changes what one-click Auto emits — a
    'too dark' bias raises the STF stretch's target sky level — while an unset
    profile is byte-for-byte the neutral Auto."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="adaptive")

    def stretch_target_bg():
        ops = client.post(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
        return next(o for o in ops if o["id"] == "tone.stretch")["params"]["target_bg"]

    base = stretch_target_bg()
    # Two "too dark" clicks nudge brightness up by two bounded steps.
    for _ in range(2):
        client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_dark"})
    biased = stretch_target_bg()
    assert biased > base
    # Reset restores the neutral, purely data-driven Auto.
    client.delete("/api/editor/auto-preferences")
    assert stretch_target_bg() == base


def test_core_clipped_feedback_turns_on_the_stretch_highlight_hold(
        client, solved_library):
    """The bright-core cue reaches the served Auto recipe as the stretch's
    ``highlights`` param — off until asked for, and walked back off by the
    opposite cue (a beginner must be able to undo it with the same taps)."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="corehold")

    def stretch_highlights():
        ops = client.post(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
        params = next(o for o in ops if o["id"] == "tone.stretch")["params"]
        return params.get("highlights", 0.0)

    assert stretch_highlights() == 0.0
    r = client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "core_clipped"})
    assert r.status_code == 200, r.text
    assert "bright cores" in (r.json()["note"] or "")
    assert stretch_highlights() > 0.0
    # The opposite cue walks it straight back to off in one tap.
    client.post("/api/editor/auto-preferences/feedback", json={"cue": "core_flat"})
    assert stretch_highlights() == 0.0
    assert client.get("/api/editor/auto-preferences").json()["neutral"] is True


def test_the_green_pair_walks_the_served_auto_recipe_both_ways(
        client, solved_library):
    """The green cue's walk-back, end to end on the recipe the editor renders.

    ``too_green`` shipped without an opposite, so three taps saturated
    ``tone.scnr``'s amount at full green-cast removal and the only way back was
    ``DELETE /api/editor/auto-preferences``, which discards *every* learned
    taste. ``too_magenta`` — named for the cast the histogram read-out on the
    same screen already reports — brings it back one tap at a time, leaving the
    rest of the profile alone."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="greenpair")

    def scnr_amount():
        ops = client.post(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
        return next(o for o in ops if o["id"] == "tone.scnr")["params"]["amount"]

    base = scnr_amount()
    # An unrelated taste that must survive the walk-back untouched.
    client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_dark"})
    for _ in range(3):
        client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_green"})
    saturated = scnr_amount()
    assert saturated > base

    r = client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_magenta"})
    assert r.status_code == 200, r.text
    assert scnr_amount() < saturated, "one tap must move it, not just the third"
    for _ in range(2):
        client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_magenta"})
    assert scnr_amount() == pytest.approx(base), (
        "three 'too magenta' taps must undo three 'too green' ones"
    )
    # ...and the brightness taste the owner also gave is still in force, so the
    # walk-back was not the whole-profile Reset it used to require.
    prefs = client.get("/api/editor/auto-preferences").json()
    assert prefs["biases"].get("brightness") == 1
    assert prefs["neutral"] is False

    # Below neutral is a real taste too (less green removal than Auto measured),
    # bounded like every other two-sided bias and never switching the op off.
    for _ in range(3):
        client.post("/api/editor/auto-preferences/feedback", json={"cue": "too_magenta"})
    lighter = scnr_amount()
    assert lighter < base
    assert lighter >= 0.05, "a saturated walk-back must not drop the op entirely"
    note = client.get("/api/editor/auto-preferences").json()["note"] or ""
    assert "lighter green-cast removal" in note


def test_auto_feedback_with_run_context_is_scoped_to_the_object_type(
        client, solved_library, monkeypatch, uncatalogued_target):
    """Feedback given while editing a run is recorded into that run's archetype
    bucket (not the global taste), and the returned note names the archetype — so
    a 'too dark' on a galaxy brightens galaxies without touching clusters."""
    import seestack.edit.presets as presets

    # Force the classifier so the test doesn't depend on the synthetic proxy's
    # content — the classifier itself is covered by its own unit tests.
    #
    # The stub **asserts** it was given the proxy scale rather than quietly
    # tolerating it. `_classify_run` catches every exception by design ("never
    # sink feedback"), so a stub whose signature has fallen behind the real
    # function does not raise here — it returns `None`, the feedback silently
    # lands in the *global* bucket instead of the archetype's, and the only
    # symptom is a note that says "for you" where it should say "for your
    # galaxies". That has now happened twice, at v0.410.1 and v0.492.33, so the
    # stub is a tripwire instead of a lambda.
    def _forced(cls):
        def stub(rgb, coverage=None, *, proxy_scale=None, **kw):
            assert proxy_scale is not None, (
                "the caller must hand the classifier the run's own proxy scale; "
                "see presets._star_opening_side")
            assert not kw, f"unexpected classifier kwargs: {sorted(kw)}"
            return {"cls": cls}
        return stub

    monkeypatch.setattr(presets, "classify_target", _forced("galaxy"))

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="scoped")

    r = client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_dark", "safe": safe, "run_id": rid})
    assert r.status_code == 200
    body = r.json()
    # The response is scoped to the run's archetype: brighter, named for galaxies.
    assert body["neutral"] is False
    assert body["biases"]["brightness"] == 1
    assert body["note"] and "for your galaxies" in body["note"]

    # The *global* view (library-wide GET, no run context) stays neutral — the
    # taste lives only in the galaxy bucket.
    glob = client.get("/api/editor/auto-preferences").json()
    assert glob["neutral"] is True and glob["biases"] == {}

    # The run-scoped GET reflects the galaxy taste on load (before any new tap).
    run_view = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences").json()
    assert run_view["neutral"] is False
    assert run_view["biases"]["brightness"] == 1
    assert "for your galaxies" in (run_view["note"] or "")

    # And the run's own one-click Auto reflects the galaxy bias (apply path
    # classifies via the same patched classifier → galaxy → brighter stretch).
    def stretch_target_bg():
        ops = client.post(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
        return next(o for o in ops if o["id"] == "tone.stretch")["params"]["target_bg"]

    monkeypatch.setattr(presets, "classify_target", _forced("cluster"))
    cluster_bg = stretch_target_bg()  # a cluster is untouched by the galaxy taste
    monkeypatch.setattr(presets, "classify_target", _forced("galaxy"))
    galaxy_bg = stretch_target_bg()
    assert galaxy_bg > cluster_bg


def _auto_target_bg(client, safe: str, rid: int) -> float:
    """The grey one-click Auto aims this run's sky at — the whole recipe in one
    number, and the one a ``too_dark`` tap is supposed to move."""
    ops = client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
    return next(o for o in ops
                if o["id"] == "tone.stretch")["params"]["target_bg"]


def test_auto_feedback_is_filed_under_the_archetype_auto_itself_reads(
        client, solved_library, monkeypatch):
    """The *write* side of the taste profile must agree with the read side.

    ``auto_recipe`` keys the Adaptive-Auto profile on ``classify_target`` read off
    ``presets.measured_region`` — the rectangle Auto's own border trim keeps. The
    bucket a feedback tap is filed in was keyed on the **whole canvas**, so on a
    ragged mosaic the two disagree, and a disagreement here is not a mislabel: it
    files the owner's tap somewhere Auto never looks.

    Here it is the wiring — what *shape* the classifier is handed on the feedback
    request. (v0.492.49 fixed the chip and left this one; see
    ``editor.classify_run_measured``.)"""
    from webapp.routers import editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="bucket_wiring")

    shapes: list[tuple[int, int] | None] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        shapes.append(None if rgb is None else tuple(rgb.shape[:2]))
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)

    assert client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "too_dark", "safe": safe,
                             "run_id": rid}).status_code == 200
    # ...and the run-scoped GET, which reports the taste in force for this picture.
    assert client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"
    ).status_code == 200

    # The trim this coverage map asks for cuts the two outer rings of a four-pixel
    # ramp, so the classified picture is 76x96 of the 80x100 canvas — both times.
    assert shapes == [(76, 96), (76, 96)]


def test_auto_feedback_on_a_ragged_mosaic_actually_changes_what_auto_does(
        client, solved_library):
    """And the symptom the owner sees: tapping "too dark" has to change the picture.

    The editor answers a tap with *"Thanks — Auto will lean that way for you"* and
    immediately re-runs Auto. On this canvas the fringe said **cluster** while Auto
    keyed on the kept rectangle, which is confidently nothing — so the bias
    saturated in a ``by_type["cluster"]`` bucket ``effective_biases`` never reads
    for this picture, and the re-run came back byte-identical. Three taps, no
    change, no error, nothing to notice.

    Measured on the engine's own ragged four-panel canvases (the realistic depth
    this 80x100 fixture stands in for): the two archetypes differ on **8 of 30**,
    the cheapest at a 13.6 % trim — inside the band AGENTS.md calls a healthy
    ragged edge — and three "too dark" taps moved Auto's stretch target by
    **0.0000** against the 0.06 they are worth."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="bucket_effect")

    before = _auto_target_bg(client, safe, rid)
    for _ in range(3):
        r = client.post("/api/editor/auto-preferences/feedback",
                        json={"cue": "too_dark", "safe": safe, "run_id": rid})
        assert r.status_code == 200, r.text
    assert _auto_target_bg(client, safe, rid) > before


def test_a_tap_that_cannot_move_the_taste_says_so_instead_of_thanks(
        client, solved_library):
    """The chip that is dead from the **first** tap, on every picture.

    ``highlights`` is Adaptive Auto's one one-sided knob — highlight protection
    starts *off*, so ``_PARAM_MIN_STEP["highlights"] = 0`` floors the bias and
    "Core looks flat" has nothing below neutral to ask for. On any picture Auto
    has not been told to hold back (which is every picture, until "Core blown
    out" is tapped) the cue stores nothing, ``auto_recipe`` rebuilds a
    byte-identical recipe, and the editor answered *"Thanks — Auto will lean that
    way for you"* anyway.

    The predicate is free and exact: the effective biases for this archetype did
    not move, so every other input to ``auto_recipe`` is identical too."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="flat_core")

    r = client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "core_flat", "safe": safe, "run_id": rid})
    assert r.status_code == 200, r.text
    note = r.json()["limit_note"]
    assert note, "a tap that changes nothing must say so"
    assert "this picture" in note and "bright cores" in note, note
    assert r.json()["neutral"] is True, "and nothing was stored"

    # The walk-back's own cue is live, so it must *not* be told it did nothing —
    # and once a bias exists, "Core looks flat" becomes live too.
    up = client.post("/api/editor/auto-preferences/feedback",
                     json={"cue": "core_clipped", "safe": safe, "run_id": rid})
    assert up.json()["limit_note"] is None
    back = client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "core_flat", "safe": safe, "run_id": rid})
    assert back.json()["limit_note"] is None, (
        "with a bias in force the walk-back has somewhere to go"
    )


def test_a_tap_that_does_move_this_picture_is_not_told_it_changed_nothing(
        client, solved_library):
    """The control, on the same run: a live chip must stay silent about limits.

    ``too_dark`` has three real steps here and the fourth tap has nowhere to go
    (``MAX_STEPS``), so this pins both edges of the same sentence — and the taps
    that work are the ones a false "that changed nothing" would be worst on."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="live_chip")

    before = _auto_target_bg(client, safe, rid)
    for tap in range(1, 4):
        r = client.post("/api/editor/auto-preferences/feedback",
                        json={"cue": "too_dark", "safe": safe, "run_id": rid})
        assert r.status_code == 200, r.text
        assert r.json()["limit_note"] is None, f"tap {tap} did move the picture"
    assert _auto_target_bg(client, safe, rid) > before

    fourth = client.post("/api/editor/auto-preferences/feedback",
                         json={"cue": "too_dark", "safe": safe, "run_id": rid})
    note = fourth.json()["limit_note"]
    assert note and "this picture" in note, (
        "the taste is at MAX_STEPS, so the fourth identical tap stores nothing "
        "new and the picture cannot change"
    )


def test_a_feedback_tap_with_no_run_context_never_claims_a_limit(client):
    """Without ``safe``/``run_id`` there is no picture to measure, so the answer
    stays exactly what every older frontend gets: no limit note, whatever the
    taste is doing. (The read endpoints never carry one either.)"""
    for _ in range(6):
        r = client.post("/api/editor/auto-preferences/feedback",
                        json={"cue": "too_dark"})
        assert r.status_code == 200
        assert r.json()["limit_note"] is None
    assert client.get("/api/editor/auto-preferences").json()["limit_note"] is None


def test_auto_feedback_with_the_trim_off_is_filed_on_the_kept_picture_too(
        client, solved_library, monkeypatch):
    """The border-trim preference must not decide which bucket a tap lands in —
    the opposite of what this test asserted until now (v0.492.54), and the reason
    is the *consequence* rather than the region.

    ``auto_prefs.effective_biases`` reads a per-type override **only** for that
    type. This fixture's canvas classifies as a star **cluster** and its kept
    rectangle as nothing at all, so with the trim off a tap used to be filed under
    ``by_type["cluster"]`` — a verdict the ragged fringe invented — and the
    library-wide taste stayed *neutral*. The owner's "too dark" then did nothing
    at all for this target the moment the fringe shrank or the preference flipped,
    which is the whole 0.06 of stretch target one tap is worth. The archetype is a
    claim about the object, so it no longer asks a display preference; the
    assertion below is the user-visible half of that (the taste is in force), and
    the shape is the wiring."""
    from webapp.routers import editor as editor_mod

    assert client.put("/api/settings",
                      json={"auto_crop_border": False}).status_code == 200
    assert client.get("/api/editor/auto-preferences").json()["neutral"] is True

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="bucket_nocrop")

    shapes: list[tuple[int, int] | None] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        shapes.append(None if rgb is None else tuple(rgb.shape[:2]))
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)

    assert client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "too_dark", "safe": safe,
                             "run_id": rid}).status_code == 200
    assert shapes == [(76, 96)]

    # ...and the tap is somewhere Auto reads: the library-wide profile, which is
    # what a picture this classifier has no opinion about is shifted by. Filed in
    # the fringe's `cluster` bucket this read answers `neutral: True`.
    lib_wide = client.get("/api/editor/auto-preferences").json()
    assert lib_wide["neutral"] is False, lib_wide
    assert lib_wide["biases"], lib_wide


@pytest.fixture
def measure_every_request(monkeypatch):
    """Bypass ``webapp.run_measure_memo`` so every request measures the picture.

    For the tests that pin *which region* each request measures by counting the
    calls a spy sees: with the memo on, the second request about one run's
    unchanged files is a lookup and the spy sees nothing — which is the memo
    working, not the region moving. Bypassing it keeps those tests asking their
    own question of every request; the memo's own tests sit beside them."""
    from webapp import run_measure_memo

    monkeypatch.setattr(run_measure_memo, "lookup",
                        lambda _key: run_measure_memo.MISS)


def _classify_shape_spy(monkeypatch) -> list:
    """Record the ``(h, w)`` of every array the webapp hands ``classify_target``."""
    from webapp.routers import editor as editor_mod

    shapes: list[tuple[int, int] | None] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        shapes.append(None if rgb is None else tuple(rgb.shape[:2]))
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)
    return shapes


def _knob_shape_spy(monkeypatch) -> list:
    """Record the ``(h, w)`` of every array the webapp measures its Auto knobs on."""
    from webapp.routers import editor as editor_mod

    shapes: list[tuple[int, int] | None] = []
    real = editor_mod.presets_mod.measured_auto_knobs

    def spy(m_rgb, m_cov=None, **kw):
        shapes.append(None if m_rgb is None else tuple(m_rgb.shape[:2]))
        return real(m_rgb, m_cov, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "measured_auto_knobs", spy)
    return shapes


def test_an_auto_feedback_tap_does_not_re_measure_the_picture_the_editor_opened_on(
        client, solved_library, monkeypatch):
    """The "How did Auto do?" chip tap, found by a ``--dithered --editor`` dogfood
    pass whose drive read *"NOTHING SAID"* after "Too dark": every tap re-read the
    proxy, re-measured the kept rectangle and re-classified the picture — **twice**,
    once for the POST's bucket and once for the chip row's re-read — about files
    no tap changes. 2.3-3.2 s for the POST and 4.4 s for the re-read on a canvas
    smaller than the owner's mosaics, so the tap's answer arrived seconds late.

    Now the editor's opening read measures once, and the tap and the re-read after
    it are lookups that answer exactly what the measurement did."""
    from webapp import run_measure_memo
    run_measure_memo.clear()
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="memo_tap")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"
    classified = _classify_shape_spy(monkeypatch)
    knobs = _knob_shape_spy(monkeypatch)

    opened = client.get(url)
    assert opened.status_code == 200
    assert (len(classified), len(knobs)) == (1, 1)

    tap = client.post("/api/editor/auto-preferences/feedback",
                      json={"cue": "too_dark", "safe": safe, "run_id": rid})
    assert tap.status_code == 200
    reread = client.get(url)
    assert reread.status_code == 200
    assert (len(classified), len(knobs)) == (1, 1), (
        "a tap re-measured a picture that had not changed")

    # ...and the remembered answers are the measured ones: the same tap and
    # re-read with the memo emptied first file the cue in the same bucket and
    # say the same note and marks.
    remembered = (tap.json(), reread.json())
    client.delete("/api/editor/auto-preferences")
    run_measure_memo.clear()
    client.get(url)
    tap2 = client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "too_dark", "safe": safe, "run_id": rid})
    run_measure_memo.clear()
    reread2 = client.get(url)
    assert (tap2.json(), reread2.json()) == remembered
    assert len(classified) == 3


def test_a_restack_re_measures_the_picture_the_memo_remembered(
        client, solved_library, monkeypatch):
    """The memo is keyed on the run's files, so a master written again — a
    re-stack into the same path — is a new picture and is measured afresh rather
    than answered from the old one."""
    import os
    from webapp import run_measure_memo
    run_measure_memo.clear()
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="memo_restack")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"
    classified = _classify_shape_spy(monkeypatch)

    assert client.get(url).status_code == 200
    assert client.get(url).status_code == 200
    assert len(classified) == 1

    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            fp = Path(proj.project_dir) / "output" / "memo_restack.fits"
        finally:
            proj.close()
    finally:
        lib.close()
    st = fp.stat()
    os.utime(fp, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert client.get(url).status_code == 200
    assert len(classified) == 2


def test_a_failed_knob_measurement_is_not_remembered(
        client, solved_library, monkeypatch):
    """The marks are the optional half of the read and degrade on their own; a
    measurement that failed once is retried on the next read, not remembered as
    "no marks" for the life of the container."""
    from webapp import run_measure_memo
    from webapp.routers import editor as editor_mod
    run_measure_memo.clear()
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="memo_knobfail")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"
    real = editor_mod.presets_mod.measured_auto_knobs
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("transient")
        return real(*a, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "measured_auto_knobs", flaky)
    assert client.get(url).status_code == 200
    assert client.get(url).status_code == 200
    assert client.get(url).status_code == 200
    assert calls["n"] == 2


@pytest.mark.usefixtures("measure_every_request")
def test_the_per_run_trim_override_does_not_move_the_region_the_knobs_are_read_off(
        client, solved_library, monkeypatch):
    """The remainder of the lead v0.494.5 decided the archetype half of, and the
    reverse of what this sibling asserted for the **knobs** until v0.495.3.

    Those four cues set pixels, which is why they were left following the
    preference: with the trim off the fringe is in the rendered picture. The
    measurement (``presets.measured_region``) says that does not make the fringe
    able to answer what the sky is doing — the kept rectangle's sky level is flat
    in the fringe width while the whole canvas's climbs with it, so the trim-off
    stretch target drifted 2.3-10.6 % low with how ragged the border was, and the
    fringe renders nowhere near either target anyway. So both halves now read one
    region, and the override is accepted and changes neither answer.

    The library-wide setting stays **on**, so the override is the only thing that
    could move the measurement."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="override_knobs")
    assert client.get("/api/settings").json()["auto_crop_border"] is True
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"

    shapes = _knob_shape_spy(monkeypatch)

    assert client.get(f"{url}?auto_crop=false").status_code == 200
    assert client.get(f"{url}?auto_crop=true").status_code == 200
    assert client.get(url).status_code == 200          # omitted ⇒ the setting (on)
    # The 76x96 rectangle the trim keeps, every time — and not the whole canvas,
    # which this fixture's fringe makes a different shape.
    assert shapes == [(76, 96), (76, 96), (76, 96)]


@pytest.mark.usefixtures("measure_every_request")
def test_the_per_run_trim_override_does_not_move_the_bucket_a_cue_is_filed_in(
        client, solved_library, monkeypatch):
    """The editor's **per-run** border-trim switch must *not* reach the
    classification — which is the reverse of what this test asserted under
    v0.492.54, and the argument is in ``editor.classify_run_measured``.

    What v0.492.54 was protecting is still protected, and that is the point of
    there being one function: the write side (this POST) and the read side
    (``auto_recipe``'s taste bucket) cannot disagree, because neither of them asks
    the preference any more. Where the override still has to reach is Auto's own
    cues, which decide pixels — pinned by
    :func:`test_auto_crop_body_overrides_the_setting_for_one_run` and
    :func:`test_auto_analysis_trim_matches_the_auto_crop`, not here.

    The library-wide setting stays **on**, so the override is the only thing that
    could move the measurement."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="override_feedback")
    assert client.get("/api/settings").json()["auto_crop_border"] is True

    shapes = _classify_shape_spy(monkeypatch)

    for crop in (False, True):
        assert client.post("/api/editor/auto-preferences/feedback",
                           json={"cue": "too_dark", "safe": safe, "run_id": rid,
                                 "auto_crop": crop}).status_code == 200
    # The 76x96 rectangle the trim keeps, both times — the fringe cannot name the
    # bucket by being left in the picture.
    assert shapes == [(76, 96), (76, 96)]


@pytest.mark.usefixtures("measure_every_request")
def test_the_run_scoped_profile_reads_the_same_archetype_whatever_the_override(
        client, solved_library, monkeypatch):
    """And the other half of the pair: the run-scoped "why Auto shifted" note.

    It is a GET, so the override arrives as a query param rather than in a body —
    the one shape difference between these two requests. It must answer about the
    same archetype the feedback POST beside it files into, and now that neither
    asks the border-trim preference that holds across every spelling of it."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="override_get")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"

    shapes = _classify_shape_spy(monkeypatch)

    assert client.get(f"{url}?auto_crop=false").status_code == 200
    assert client.get(f"{url}?auto_crop=true").status_code == 200
    assert client.get(url).status_code == 200          # omitted ⇒ the setting (on)
    assert shapes == [(76, 96), (76, 96), (76, 96)]


@pytest.mark.usefixtures("measure_every_request")
def test_the_archetype_is_the_same_with_the_setting_off_and_the_override_on(
        client, solved_library, monkeypatch):
    """Both directions, which is the case a test that only ever turns the override
    off cannot see: someone who normally keeps the full frame, letting Auto crop
    this one picture, gets the same archetype as everybody else. The preference is
    simply not an input to this question any more, however it is spelled."""
    assert client.put("/api/settings",
                      json={"auto_crop_border": False}).status_code == 200

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="override_both")

    shapes = _classify_shape_spy(monkeypatch)

    # Setting off, override on.
    assert client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "too_dark", "safe": safe, "run_id": rid,
                             "auto_crop": True}).status_code == 200
    # ...and omitted, which still means the setting, which is off.
    assert client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "too_dark", "safe": safe,
                             "run_id": rid}).status_code == 200
    assert shapes == [(76, 96), (76, 96)]


@pytest.mark.usefixtures("measure_every_request")
def test_the_chip_and_the_bucket_answer_one_question_by_one_rule(
        client, solved_library, monkeypatch):
    """The property that made this one task rather than two, and the one worth
    keeping whichever way the rule goes: the "try this preset?" chip and the taste
    bucket are the same classification read for two purposes, so they must never
    answer by two rules. Asserted across the override rather than for one value of
    it — the shape *and* the chip's own verdict, so a divergence in either is a
    failure."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_fringe_mosaic_run(solved_library, safe, basename="override_chip")
    chip = f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion"

    shapes = _classify_shape_spy(monkeypatch)

    verdicts = []
    for crop in (False, True):
        r = client.post(chip, json={"auto_crop": crop})
        assert r.status_code == 200
        verdicts.append(r.json()["preset_id"])
        assert client.post("/api/editor/auto-preferences/feedback",
                           json={"cue": "too_dark", "safe": safe, "run_id": rid,
                                 "auto_crop": crop}).status_code == 200
    assert shapes == [(76, 96)] * 4
    # The kept picture is not confidently any one archetype, so the honest chip is
    # no chip — and it says the same thing either way.
    assert verdicts == [None, None], verdicts


def test_auto_feedback_on_a_single_field_classifies_the_whole_frame(
        client, solved_library, monkeypatch):
    """The other control: a single-field run has no ragged border to trim, reads no
    coverage sibling at all, and is classified exactly as it is today — the shared
    helper must not narrow a picture Auto is not going to crop."""
    from webapp.routers import editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="bucket_single", h=80, w=100,
                    is_mosaic=False)

    shapes: list[tuple[int, int] | None] = []
    real = editor_mod.presets_mod.classify_target

    def spy(rgb, coverage=None, **kw):
        shapes.append(None if rgb is None else tuple(rgb.shape[:2]))
        # A single-field run reads no coverage map at all.
        assert coverage is None
        return real(rgb, coverage, **kw)

    monkeypatch.setattr(editor_mod.presets_mod, "classify_target", spy)

    assert client.post("/api/editor/auto-preferences/feedback",
                       json={"cue": "too_dark", "safe": safe,
                             "run_id": rid}).status_code == 200
    assert shapes == [(80, 100)]


def test_edit_preview_and_histogram(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, is_mosaic=True)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6, "black": 0.35}},
                      {"id": "tone.curves", "params": {"points": [[0, 0], [0.5, 0.6], [1, 1]]}}]}
    q = _enc(recipe)

    img = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/preview?recipe={q}")
    assert img.status_code == 200
    assert img.headers["content-type"].startswith("image/png")
    assert len(img.content) > 100

    hist = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}").json()
    assert len(hist["r"]) == hist["bins"] and len(hist["g"]) == hist["bins"]
    assert sum(hist["r"]) > 0
    # Proxy geometry is surfaced so the editor can warn "preview is downscaled".
    assert hist["proxy_scale"] >= 1.0
    assert hist["proxy_width"] > 0 and hist["proxy_height"] > 0
    # This run is a mosaic (persisted is_mosaic flag), so the editor can enable the
    # Coverage-leveling op instead of warning it's a no-op.
    assert hist["is_mosaic"] is True
    # With no reshaping geometry op the rendered dims equal the raw proxy dims.
    assert hist["render_width"] == hist["proxy_width"]
    assert hist["render_height"] == hist["proxy_height"]


def test_histogram_reports_sky_cast(client, solved_library):
    """The histogram endpoint returns a read-only ``sky_cast`` measurement of the
    finished picture's residual background colour balance, so the editor can show
    a "Sky background: neutral ✓ / slight green cast" line."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6, "black": 0.35}}]}
    q = _enc(recipe)
    hist = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}").json()
    sc = hist["sky_cast"]
    assert set(sc) == {"r", "g", "b", "neutral", "cast", "deviation"}
    assert sc["cast"] in {"neutral", "unknown", "red", "green", "blue",
                          "cyan", "magenta", "yellow"}
    # A real (finite) stack yields measured medians, not the empty sentinel.
    assert sc["cast"] != "unknown"
    assert sc["r"] is not None and 0.0 <= sc["r"] <= 1.0
    # A linear stack (not a re-opened editor export) is not already display-space,
    # so the one-click neutralise fix is gated on the enabled stretch instead.
    assert hist["already_display"] is False


def test_histogram_reports_color_cal_outcome(client, solved_library):
    """The histogram endpoint surfaces which white-balance path an enabled
    colour-calibration op ran on the live preview (``color_cal``), so the
    interactive editor can show the same read-out the History Info panel shows for
    the autonomous auto-edit. Absent (None) when no colour-cal op is in the recipe."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    # A recipe with an enabled colour-cal op → the endpoint reports its outcome.
    recipe = {"ops": [{"id": "tone.color_calibrate", "params": {"mode": "gray_star"}}]}
    hist = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={_enc(recipe)}").json()
    cc = hist["color_cal"]
    assert cc is not None
    assert set(cc) == {"mode_used", "n_stars_used", "notes", "proxy_fallback"}
    # gray_star on the preview solves from stars, falls back to background-neutral,
    # or gives up — every path stamps one of these modes (never gaia on the proxy).
    assert cc["mode_used"] in {"gray_star", "background_neutral", "none"}
    assert isinstance(cc["n_stars_used"], int)
    # ``proxy_fallback`` is the honest "this preview's colour is not the export's"
    # flag: always present (so the editor can trust it), and true only when the
    # preview really did land on a different white balance from the export's.
    assert isinstance(cc["proxy_fallback"], bool)
    assert cc["proxy_fallback"] == (
        hist["proxy_scale"] > 1.0 and cc["mode_used"] not in {"gray_star", "gaia"})
    # A recipe with no colour-cal op → no outcome to report.
    plain = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6, "black": 0.35}}]}
    hist2 = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={_enc(plain)}").json()
    assert hist2["color_cal"] is None


def test_histogram_reports_rendered_dims_after_crop(client, solved_library):
    """Regression: a recipe with a reshaping geometry op (crop) must report the
    *rendered* dims (``render_width``/``render_height``), matching the preview PNG,
    so the editor sizes its image box to the cropped image instead of letterboxing
    it inside the un-cropped aspect (which mis-aligns the Split divider / trim
    rectangle). The raw ``proxy_width``/``height`` stay the un-cropped source dims
    (for the "downscaled" caption)."""
    from io import BytesIO

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)  # 100x80 proxy, scale 1
    # Crop to the central half-width, full height → the rendered frame is ~half as
    # wide as the source proxy but the same height.
    recipe = {"ops": [
        {"id": "tone.stretch", "params": {"mode": "stf"}},
        {"id": "geometry.crop", "params": {"x0": 0.25, "y0": 0.0, "x1": 0.75, "y1": 1.0}},
    ]}
    q = _enc(recipe)

    img = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/preview?recipe={q}")
    assert img.status_code == 200
    png = np.asarray(Image.open(BytesIO(img.content)))
    png_h, png_w = png.shape[:2]

    hist = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}").json()
    # Rendered dims track the crop and match the actual preview PNG exactly.
    assert hist["render_width"] == png_w
    assert hist["render_height"] == png_h
    # The crop halves the width, so the rendered frame is narrower than the raw
    # proxy while the height is unchanged.
    assert hist["render_width"] < hist["proxy_width"]
    assert hist["render_height"] == hist["proxy_height"]


def test_preview_survives_thin_crop_plus_downscale(client, solved_library):
    """A thin crop (a 2px strip on the proxy) followed by a downscale used to
    collapse an axis to 0 px, producing an empty image that crashed the PNG render
    with an unhandled 500. The preview must now return a valid PNG instead."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)  # 80x100, proxy_scale 1
    recipe = {"ops": [
        {"id": "tone.stretch", "params": {"mode": "stf"}},
        # rows 40..42 → a 2px-tall strip that survives the crop's >=2px guard
        {"id": "geometry.crop", "params": {"x0": 0.0, "y0": 0.5, "x1": 1.0, "y1": 0.525}},
        {"id": "geometry.resize", "params": {"scale": 0.1}},
    ]}
    q = _enc(recipe)

    img = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/preview?recipe={q}")
    assert img.status_code == 200
    assert img.headers["content-type"].startswith("image/png")
    # A valid (if tiny) PNG — the collapse produced a 1px-tall strip, not an empty
    # image; anything with the PNG signature and an IEND chunk is well-formed.
    assert img.content.startswith(b"\x89PNG") and img.content.endswith(b"IEND\xaeB`\x82")
    # The histogram endpoint (same proxy render) must also survive.
    hist = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}")
    assert hist.status_code == 200


def test_histogram_flags_deconv_preview_understatement(client, solved_library):
    """When the preview proxy is decimated enough that an enabled Deconvolution
    op's PSF collapses to the floor, the histogram reports
    ``deconv_preview_understates`` so the editor can honestly caption that the
    preview shows less than the export applies. A PSF that survives the proxy,
    or a disabled deconv op, must not raise the flag."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # A wide master (2100 px) → proxy_scale 2, so psf_sigma 0.5 collapses
    # (0.5 / 2 = 0.25 < the 0.4 floor) while psf_sigma 2.0 survives (2.0/2 = 1.0).
    rid = _make_run(solved_library, safe, basename="wide", h=120, w=2100)

    def hist_for(recipe):
        q = _enc(recipe)
        return client.get(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}").json()

    weak = hist_for({"ops": [{"id": "detail.deconvolve",
                              "params": {"iterations": 5, "psf_sigma": 0.5}}]})
    assert weak["proxy_scale"] >= 2.0
    assert weak["deconv_preview_understates"] is True

    # A wide PSF is representable on the same proxy → no understatement.
    strong = hist_for({"ops": [{"id": "detail.deconvolve",
                                "params": {"iterations": 5, "psf_sigma": 2.0}}]})
    assert strong["deconv_preview_understates"] is False

    # A disabled deconv op doesn't count.
    disabled = hist_for({"ops": [{"id": "detail.deconvolve", "enabled": False,
                                  "params": {"iterations": 5, "psf_sigma": 0.5}}]})
    assert disabled["deconv_preview_understates"] is False

    # A recipe with no deconv op is never flagged.
    none = hist_for({"ops": [{"id": "tone.stretch", "params": {}}]})
    assert none["deconv_preview_understates"] is False


def test_histogram_flags_star_reduce_preview_divergence(client, solved_library):
    """A Star-reduction op's live preview does not apply the export's strength on
    any decimated proxy — its erosion footprint rounds to whole proxy pixels and
    the stars are what decimation destroys first. The histogram reports
    ``star_reduce_preview_overstates`` (key kept for compatibility) so the editor
    can caption it. An undecimated view, or a disabled op, must not raise it.

    The rule used to be "the star size fell below one proxy pixel", and the
    caption told the user the export would keep their stars larger. Measured, the
    preview goes both ways (0.63x-1.58x of the export) with no consistent sign at
    the default size — see tests/test_edit_proxy_parity.py — so a big star on a
    decimated proxy is flagged too, and no direction is claimed.
    """
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # A wide master (2100 px) → proxy_scale 2.
    rid = _make_run(solved_library, safe, basename="wide_star", h=120, w=2100)

    def hist_for(recipe):
        q = _enc(recipe)
        return client.get(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}").json()

    small = hist_for({"ops": [{"id": "stars.reduce",
                               "params": {"amount": 0.5, "size": 1}}]})
    assert small["proxy_scale"] >= 2.0
    assert small["star_reduce_preview_overstates"] is True

    # A larger star size is no more faithful on the same decimated proxy — it was
    # simply wrong in the other direction, and used to go uncaptioned.
    large = hist_for({"ops": [{"id": "stars.reduce",
                               "params": {"amount": 0.5, "size": 4}}]})
    assert large["star_reduce_preview_overstates"] is True

    # A disabled star-reduce op doesn't count.
    disabled = hist_for({"ops": [{"id": "stars.reduce", "enabled": False,
                                  "params": {"amount": 0.5, "size": 1}}]})
    assert disabled["star_reduce_preview_overstates"] is False

    # A recipe with no star-reduce op is never flagged.
    none = hist_for({"ops": [{"id": "tone.stretch", "params": {}}]})
    assert none["star_reduce_preview_overstates"] is False

    # ...and neither is a run small enough that the "proxy" is the real pixels:
    # there the preview *is* the export, so there is nothing to warn about.
    small_rid = _make_run(solved_library, safe, basename="small_star", h=80, w=100)
    q = _enc({"ops": [{"id": "stars.reduce", "params": {"amount": 0.5, "size": 1}}]})
    undecimated = client.get(
        f"/api/targets/{safe}/stack-runs/{small_rid}/editor/histogram?recipe={q}").json()
    assert undecimated["proxy_scale"] == 1.0
    assert undecimated["star_reduce_preview_overstates"] is False


def test_histogram_flags_the_bilateral_denoise_preview_shortfall(client, solved_library):
    """Noise reduction's **bilateral** method leaves visibly more grain in the
    live preview than in the export — its spatial sigma is scaled onto the proxy
    correctly, but a stride is not an average, so the matched window has far fewer
    samples to work with (measured up to 2x the export's remaining grain; see
    tests/test_edit_proxy_parity.py). The histogram reports
    ``denoise_preview_understates`` so the editor can say so, instead of letting
    someone raise the strength until the preview looks clean and save a picture
    smoothed twice as hard as the one they judged.

    Wavelet (the default) and TV match their export at every proxy step and must
    never be flagged, and neither must a gentle bilateral, a disabled op, or an
    undecimated run where the preview *is* the export.
    """
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # A wide master (2100 px) → proxy_scale 2, where a pushed bilateral already
    # leaves ~1.2x the export's grain and a gentle one leaves none of it.
    rid = _make_run(solved_library, safe, basename="wide_denoise", h=120, w=2100)

    def hist_for(recipe):
        q = _enc(recipe)
        return client.get(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}").json()

    pushed = hist_for({"ops": [{"id": "detail.denoise",
                                "params": {"method": "bilateral", "strength": 0.9}}]})
    assert pushed["proxy_scale"] >= 2.0
    assert pushed["denoise_preview_understates"] is True

    # The same strength on the default method previews what it saves.
    wavelet = hist_for({"ops": [{"id": "detail.denoise",
                                 "params": {"method": "wavelet", "strength": 0.9}}]})
    assert wavelet["denoise_preview_understates"] is False

    # A gentle bilateral is honest on this proxy — the advisory is not a nag
    # about the method, it is about the shortfall.
    gentle = hist_for({"ops": [{"id": "detail.denoise",
                                "params": {"method": "bilateral", "strength": 0.4}}]})
    assert gentle["denoise_preview_understates"] is False

    # A disabled denoise op doesn't count.
    disabled = hist_for({"ops": [{"id": "detail.denoise", "enabled": False,
                                  "params": {"method": "bilateral", "strength": 0.9}}]})
    assert disabled["denoise_preview_understates"] is False

    # A recipe with no denoise op is never flagged.
    none = hist_for({"ops": [{"id": "tone.stretch", "params": {}}]})
    assert none["denoise_preview_understates"] is False

    # ...and neither is a run small enough that the "proxy" is the real pixels.
    small_rid = _make_run(solved_library, safe, basename="small_denoise", h=80, w=100)
    q = _enc({"ops": [{"id": "detail.denoise",
                       "params": {"method": "bilateral", "strength": 0.9}}]})
    undecimated = client.get(
        f"/api/targets/{safe}/stack-runs/{small_rid}/editor/histogram?recipe={q}").json()
    assert undecimated["proxy_scale"] == 1.0
    assert undecimated["denoise_preview_understates"] is False


def test_trim_suggestion_mosaic(client, solved_library):
    """On a mosaic, the trim endpoint returns a fractional crop to the largest
    well-covered rectangle, excluding the ragged low-coverage border."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)  # mosaic
    cov = _ragged_border_coverage()
    _write_coverage(solved_library, safe, cov)

    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["is_mosaic"] is True
    assert body["crop"] is not None
    c = body["crop"]
    assert 0.0 <= c["x0"] < c["x1"] <= 1.0
    assert 0.0 <= c["y0"] < c["y1"] <= 1.0
    # It should land on the well-covered interior, not the full frame. The border
    # ramps 1→2→3→4 over four pixels against a panel depth of 5, so the two outer
    # rings fall below half a panel and are cut, and the two inner ones clear it
    # and are kept — which is the rule doing exactly what it says.
    assert abs(c["x0"] - 2 / 100) < 1e-6 and abs(c["y0"] - 2 / 80) < 1e-6
    assert abs(c["x1"] - 98 / 100) < 1e-6 and abs(c["y1"] - 78 / 80) < 1e-6


def test_trim_suggestion_measures_the_frame_count_not_the_weights(client,
                                                                  solved_library):
    """The trim reads ``_framecov.fits`` where the run wrote one.

    A coverage value is a sum of per-frame *weights* once ``quality_weighted`` is
    on — the walk-away default — which spreads one real panel across a band of
    values and is the input D1 kept being wrong on. The frame count is flat inside
    a panel by construction. Here the two maps disagree on purpose: the weighted
    map has no border at all (so it would offer no trim), while the frame count
    has the ragged one. The answer must follow the frame count."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_coverage(solved_library, safe, np.full((80, 100), 5.0, dtype="float32"))
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion").json()
    assert body["crop"] is not None, "the frame-count map's border was ignored"
    c = body["crop"]
    assert abs(c["x0"] - 2 / 100) < 1e-6 and abs(c["y0"] - 2 / 80) < 1e-6
    assert abs(c["x1"] - 98 / 100) < 1e-6 and abs(c["y1"] - 78 / 80) < 1e-6


def test_trim_suggestion_falls_back_to_the_weighted_map_without_a_sibling(
        client, solved_library):
    """Every run recorded before ``_framecov.fits`` existed keeps exactly the
    behaviour it has today — the weighted coverage map, read as before."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_coverage(solved_library, safe, _ragged_border_coverage())
    proj_dir = _output_dir(solved_library, safe)
    assert not (proj_dir / "master_framecov.fits").exists()

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion").json()
    c = body["crop"]
    assert c is not None
    assert abs(c["x0"] - 2 / 100) < 1e-6 and abs(c["y0"] - 2 / 80) < 1e-6


def test_trim_suggestion_single_field_is_noop(client, solved_library):
    """A single-field stack (uniform coverage) is not a mosaic → no crop offered."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="single", is_mosaic=False)
    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["is_mosaic"] is False
    assert body["crop"] is None


def test_histogram_single_field_legacy_run_is_not_mosaic(client, solved_library):
    """Regression: a *legacy* single-field run (no persisted is_mosaic flag) whose
    coverage sibling is one interior plateau + a thin uncovered border must be
    classified single-field. The old ``coverage_max > coverage_min`` heuristic said
    mosaic (min is 0 at the uncovered border, max is the frame count), wrongly
    enabling the mosaic tools + a spurious Auto crop on the primary user's every
    single-field stack."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # is_mosaic=None → forces the coverage-distribution fallback; a real
    # single-field stack stores coverage_min=0 (uncovered border), max=frames.
    rid = _make_run(solved_library, safe, h=120, w=160,
                    coverage_min=0, coverage_max=6, is_mosaic=None)
    cov = np.zeros((120, 160), dtype=np.float32)
    cov[2:-2, 2:-2] = 6.0            # interior: all frames
    cov[1, :] = cov[-2, :] = 3.0     # thin reprojection-border ramp
    cov[:, 1] = cov[:, -2] = 3.0
    _write_coverage(solved_library, safe, cov)

    hist = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram").json()
    assert hist["is_mosaic"] is False


def test_histogram_legacy_mosaic_run_from_coverage_distribution(client, solved_library):
    """A legacy mosaic run (no persisted flag) is still recognised as a mosaic via
    its coverage distribution — two large plateaus at distinct levels."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=120, w=160,
                    coverage_min=0, coverage_max=8, is_mosaic=None)
    cov = np.zeros((120, 160), dtype=np.float32)
    cov[:, :80] = 4.0
    cov[:, 80:] = 8.0
    _write_coverage(solved_library, safe, cov)

    hist = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram").json()
    assert hist["is_mosaic"] is True


def test_trim_suggestion_mosaic_without_coverage_sibling(client, solved_library):
    """A mosaic run whose coverage sibling is missing yields no crop, not an error."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="nocov", is_mosaic=True)  # mosaic, no sibling
    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion")
    assert r.status_code == 200
    body = r.json()
    assert body["is_mosaic"] is True and body["crop"] is None


def test_coverage_map_png(client, solved_library):
    """The coverage-map overlay renders the run's coverage sibling as a PNG."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100)
    cov = np.full((80, 100), 1.0, dtype=np.float32)
    cov[20:60, 25:75] = 5.0
    _write_coverage(solved_library, safe, cov)

    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/coverage-map")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_coverage_map_follows_recipe_geometry(client, solved_library):
    """With a crop op in the recipe, the coverage overlay is reshaped to match the
    cropped preview (smaller PNG), not the raw full frame — so it stays aligned."""
    import io as _io

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100)
    cov = np.full((80, 100), 1.0, dtype=np.float32)
    cov[20:60, 25:75] = 5.0
    _write_coverage(solved_library, safe, cov)

    base = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/coverage-map")
    assert base.status_code == 200
    base_size = Image.open(_io.BytesIO(base.content)).size  # (w, h)

    recipe = {"ops": [{"id": "geometry.crop", "enabled": True,
                       "params": {"x0": 0.25, "y0": 0.25, "x1": 0.75, "y1": 0.75}}]}
    enc = base64.urlsafe_b64encode(json.dumps(recipe).encode()).decode()
    cropped = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/coverage-map?recipe={enc}")
    assert cropped.status_code == 200
    assert cropped.content[:8] == b"\x89PNG\r\n\x1a\n"
    crop_size = Image.open(_io.BytesIO(cropped.content)).size
    # The central 50%×50% crop yields a strictly smaller coverage map.
    assert crop_size[0] < base_size[0] and crop_size[1] < base_size[1]


def test_coverage_map_404_without_sibling(client, solved_library):
    """A run with no coverage sibling (single-field) has no coverage map → 404."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="nocovmap")
    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/coverage-map")
    assert r.status_code == 404


def test_star_mask_preview(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)

    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/star-mask")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    # A custom star size is accepted and still renders.
    r2 = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/star-mask", params={"size_px": 6}
    )
    assert r2.status_code == 200
    assert r2.content[:8] == b"\x89PNG\r\n\x1a\n"


# Faint stars live in the bottom band (rows ≥ this); the two bright stars sit in
# the top corners. Measuring the mask only in the bottom band isolates the
# faint-star signal from the bright stars (whose mask saturates either way).
_FAINT_BAND_Y0 = 50


def _write_star_field_run(data_root, safe, basename="starfield", h=80, w=100):
    """A run whose master has two bright stars (top corners) and several faint ones
    (bottom band) on a low background — so the linear image buries the faint stars
    near the noise floor but a stretch reveals them (exactly the case the mask
    overlay must reflect)."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            outdir = Path(proj.project_dir) / "output"
            outdir.mkdir(parents=True, exist_ok=True)
            rng = np.random.default_rng(1)
            cube = (rng.random((3, h, w)) * 0.008).astype("float32")  # dim sky
            yy, xx = np.mgrid[0:h, 0:w]

            def add_star(cx, cy, amp):
                blob = amp * np.exp(-(((xx - cx) / 1.2) ** 2 + ((yy - cy) / 1.2) ** 2))
                for c in range(3):
                    cube[c] += blob

            add_star(20, 20, 0.7)   # bright (top-left)
            add_star(85, 15, 0.6)   # bright (top-right)
            for cx, cy in [(40, 55), (55, 60), (30, 68), (65, 58), (48, 72), (70, 68)]:
                add_star(cx, cy, 0.09)  # faint — buried in linear noise, lifted by stretch
            fp = outdir / f"{basename}.fits"
            fits.writeto(fp, cube, overwrite=True)
            return proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc="2026-05-02T00:00:00Z", output_basename=basename,
                fits_path=str(fp), tiff_path=None, preview_path=None, n_frames_used=5,
                canvas_h=h, canvas_w=w, coverage_min=1, coverage_max=1,
                options_json="{}",
            ))
        finally:
            proj.close()
    finally:
        lib.close()


def _faint_band_mask_weight(png_bytes):
    """Total mask weight (0..1 per px) in the faint-star band of the mask PNG."""
    import io as _io

    from PIL import Image
    arr = np.asarray(Image.open(_io.BytesIO(png_bytes)).convert("L")).astype(np.float32)
    return float(arr[_FAINT_BAND_Y0:].sum()) / 255.0


def test_star_mask_display_space_reveals_more_than_linear(client, solved_library):
    """Regression: the overlay must mask the display-space image the star ops gate
    on, not the raw linear proxy — where faint stars sit in the noise floor and are
    drastically under-represented. Passing a recipe (a stretch) must mark
    meaningfully more faint-star area than the recipe-less (linear) render."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _write_star_field_run(solved_library, safe)
    base = f"/api/targets/{safe}/stack-runs/{rid}/editor/star-mask"

    linear = client.get(base)
    assert linear.status_code == 200
    # An empty recipe still triggers the display-space path: apply_recipe auto-adds
    # the default STF autostretch, so this is the post-stretch image the ops see.
    display = client.get(base, params={"recipe": _enc({"ops": [], "base_run_id": rid})})
    assert display.status_code == 200

    w_lin = _faint_band_mask_weight(linear.content)
    w_disp = _faint_band_mask_weight(display.content)
    # The stretch lifts the faint stars out of the noise, so the display-space mask
    # carries materially more weight over them than the linear one.
    assert w_disp > w_lin * 2.5


def test_star_mask_recipe_stops_before_selected_star_op(client, solved_library):
    """When a star op is selected (its uid passed), the mask is computed on the
    image *entering* that op — so a boost_nebula op after the stretch doesn't feed
    back into its own gate. The endpoint accepts recipe+uid and still renders."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _write_star_field_run(solved_library, safe)
    recipe = {"ops": [
        {"id": "tone.stretch", "params": {}, "enabled": True},
        {"id": "stars.boost_nebula", "uid": "star1", "params": {"size": 4}, "enabled": True},
    ], "base_run_id": rid}
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/star-mask",
        params={"recipe": _enc(recipe), "uid": "star1", "size_px": 4},
    )
    assert r.status_code == 200
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_star_mask_follows_recipe_crop(client, solved_library):
    """The star-mask overlay must be reshaped by the recipe's geometry ops (like
    the coverage overlay), so it lands in the same cropped frame as the edited
    preview / image box. Otherwise, shown in the cropped box, a full-frame mask
    squishes and its stars no longer line up with the edit."""
    from io import BytesIO

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _write_star_field_run(solved_library, safe)  # 100x80
    base = f"/api/targets/{safe}/stack-runs/{rid}/editor/star-mask"

    full = client.get(base, params={"recipe": _enc({"ops": [
        {"id": "tone.stretch", "params": {"mode": "stf"}, "enabled": True},
    ], "base_run_id": rid})})
    cropped = client.get(base, params={"recipe": _enc({"ops": [
        {"id": "tone.stretch", "params": {"mode": "stf"}, "enabled": True},
        {"id": "geometry.crop",
         "params": {"x0": 0.25, "y0": 0.0, "x1": 0.75, "y1": 1.0}, "enabled": True},
    ], "base_run_id": rid})})
    assert full.status_code == 200 and cropped.status_code == 200

    w_full = np.asarray(Image.open(BytesIO(full.content))).shape[1]
    w_crop = np.asarray(Image.open(BytesIO(cropped.content))).shape[1]
    # The half-width crop halves the mask's width so it tracks the cropped preview.
    assert w_crop < w_full


def test_auto_process(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, is_mosaic=True)
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto")
    assert r.status_code == 200
    op_objs = r.json()["ops"]
    ops = [o["id"] for o in op_objs]
    assert "tone.stretch" in ops
    # This run is a mosaic (persisted is_mosaic flag), so Auto prepends a
    # coverage-leveling pass before the gradient fit to flatten the panel steps.
    assert "background.level_coverage" in ops
    assert ops.index("background.level_coverage") < ops.index("tone.stretch")
    # No coverage sibling written here → no meaningful trim → no crop appended.
    assert "geometry.crop" not in ops
    # Auto carries a gentle contrast curve (auto-derived at apply time) after the
    # saturation boost, matching the built-in presets.
    assert "tone.curves" in ops
    assert ops.index("tone.saturation") < ops.index("tone.curves")
    curve = next(o for o in op_objs if o["id"] == "tone.curves")
    assert curve["params"]["auto"] is True


def test_auto_process_trims_ragged_mosaic_border(client, solved_library):
    """On a mosaic whose coverage sibling has a ragged low-coverage border, Auto
    appends a final geometry.crop to the well-covered interior so the one-click
    result is cleanly framed (reusing the Trim-border machinery)."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)  # mosaic
    cov = _ragged_border_coverage()
    _write_coverage(solved_library, safe, cov)

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto")
    assert r.status_code == 200
    ops = r.json()["ops"]
    ids = [o["id"] for o in ops]
    assert ids[-1] == "geometry.crop"  # trim runs last
    # The coverage-leveling op still runs before the crop (on the uncropped frame).
    assert ids.index("background.level_coverage") < ids.index("geometry.crop")
    crop = ops[-1]["params"]
    # The crop tightens onto the interior (strictly inside the full 0..1 frame).
    assert crop["x0"] > 0.0 and crop["y0"] > 0.0
    assert crop["x1"] < 1.0 and crop["y1"] < 1.0


def test_auto_process_single_field_not_cropped(client, solved_library):
    """A single-field stack (uniform coverage) is never trimmed by Auto."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=False)
    cov = np.full((80, 100), 3.0, dtype=np.float32)
    _write_coverage(solved_library, safe, cov)

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto")
    assert r.status_code == 200
    assert "geometry.crop" not in [o["id"] for o in r.json()["ops"]]


def test_auto_analysis_reports_causal_cues(client, solved_library):
    """The auto-analysis sibling endpoint returns the measured cues that drove the
    Auto recipe (sky, noise, star size, mosaic trim) without changing the recipe
    response, so the editor can explain *why* Auto chose its steps."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=False)
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-analysis")
    assert r.status_code == 200
    a = r.json()
    # Sky/noise were measured from the proxy; the shape is the full nullable schema.
    for key in ("sky", "sky_sigma", "noisy", "noise_fraction", "median_fwhm",
                "sharpen_radius", "is_mosaic", "trim_fraction"):
        assert key in a
    assert a["sky"] is not None and 0.0 <= a["sky"] <= 1.0
    assert a["noise_fraction"] is not None
    assert a["is_mosaic"] is False
    assert a["trim_fraction"] is None          # single-field → nothing trimmed


def test_auto_analysis_trim_matches_the_auto_crop(client, solved_library):
    """On a mosaic with a ragged coverage border, the analysis' reported trim
    fraction matches the frame area the Auto recipe's geometry.crop removes."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    cov = _ragged_border_coverage()
    _write_coverage(solved_library, safe, cov)

    recipe = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()
    crop = next(o for o in recipe["ops"] if o["id"] == "geometry.crop")["params"]
    kept = (crop["x1"] - crop["x0"]) * (crop["y1"] - crop["y0"])

    a = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-analysis").json()
    assert a["is_mosaic"] is True
    assert a["trim_fraction"] == pytest.approx(1.0 - kept, abs=1e-3)


def test_export_creates_new_run_non_destructive(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}},
                      {"id": "tone.saturation", "params": {"amount": 1.2}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "edited1"})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job

    runs = client.get(f"/api/targets/{safe}/stack-runs").json()
    names = {x["output_basename"] for x in runs}
    assert "edited1" in names               # new edited run exists
    assert any(x["id"] == rid for x in runs)  # original run untouched
    edited = next(x for x in runs if x["output_basename"] == "edited1")
    assert edited["has_fits"] and edited["notes"] == "edited"


def test_export_marks_run_display_space(client, solved_library):
    """An editor export is a tone-mapped display-space image, so the new run is
    marked both in its options_json (display_space) and in its FITS (SSDISPLY) —
    so re-opening it doesn't double-stretch and external tools know it's not
    linear ADU. Regression for the re-edit double-stretch / dishonest-FITS bug."""
    from seestack.stack.output import fits_is_display_space

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="disp_src")
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "disp_edit"})
    assert _wait_job(client, r.json()["job_id"])["state"] == "done"

    runs = client.get(f"/api/targets/{safe}/stack-runs").json()
    edited = next(x for x in runs if x["output_basename"] == "disp_edit")
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            new_run = next(r for r in proj.iter_stack_runs() if r.id == edited["id"])
            opts = json.loads(new_run.options_json)
            assert opts["display_space"] is True
            assert fits_is_display_space(new_run.fits_path) is True
            # The source (linear) run is unaffected.
            src = next(r for r in proj.iter_stack_runs() if r.id == rid)
            assert fits_is_display_space(src.fits_path) is False
        finally:
            proj.close()
    finally:
        lib.close()


def _register_display_space_run(data_root, safe, basename, options_json):
    """Write a mid-grey [0,1] display-space FITS and register a run pointing at it
    with the given options_json (so the editor's display-space handling can be
    exercised without a real export)."""
    from seestack.stack.output import write_stack_outputs

    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            ramp = np.clip(np.linspace(0.0, 1.0, 100, dtype=np.float32), 0, 1)
            rgb = np.repeat(np.tile(ramp, (80, 1))[..., None], 3, axis=2)  # mean ~0.5
            cov = np.ones(rgb.shape[:2], dtype=np.float32)
            paths = write_stack_outputs(Path(proj.project_dir), rgb, cov, wcs_text=None,
                                        out_basename=basename, already_display=True)
            return proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc="2026-05-02T00:00:00Z", output_basename=basename,
                fits_path=str(paths["fits"]), tiff_path=None, preview_path=None,
                n_frames_used=5, canvas_h=80, canvas_w=100, coverage_min=1,
                coverage_max=1, options_json=options_json,
            ))
        finally:
            proj.close()
    finally:
        lib.close()


def test_reopening_display_space_run_does_not_double_stretch(client, solved_library):
    """The editor preview of a display-space run with an empty recipe renders it
    verbatim (mean ~0.5 grey), not double-stretched. The SAME data registered
    WITHOUT the display_space flag falls back to the default STF autostretch (a
    materially different look) — proving the flag drives the fix, and old runs are
    unaffected."""
    from io import BytesIO

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    disp_id = _register_display_space_run(solved_library, safe, "dd_disp",
                                          json.dumps({"display_space": True}))
    lin_id = _register_display_space_run(solved_library, safe, "dd_lin",
                                         json.dumps({}))

    empty = _enc({"ops": []})
    disp_png = client.get(
        f"/api/targets/{safe}/stack-runs/{disp_id}/editor/preview?recipe={empty}").content
    lin_png = client.get(
        f"/api/targets/{safe}/stack-runs/{lin_id}/editor/preview?recipe={empty}").content

    disp_mean = np.asarray(Image.open(BytesIO(disp_png)).convert("RGB")).mean()
    lin_mean = np.asarray(Image.open(BytesIO(lin_png)).convert("RGB")).mean()
    assert abs(disp_mean - 127) <= 8            # verbatim ~0.5 ramp, not re-stretched
    assert abs(lin_mean - disp_mean) > 20       # the fallback autostretch changes the look


def test_export_reports_failed_ops_in_result(client, solved_library, monkeypatch):
    """An op that raises on the full-res data is dropped best-effort, but its
    failure is threaded into the export job result (op_errors) so the editor can
    warn the user the exported look changed silently — not just logged away."""
    from seestack.edit.registry import get_op

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)

    def boom(*_a, **_k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(get_op("tone.saturation"), "apply", boom)
    recipe = {"ops": [{"id": "tone.stretch", "params": {}},
                      {"id": "tone.saturation", "params": {"amount": 1.2}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "with_failure"})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job                 # bad op didn't sink the export
    errs = job["result"]["op_errors"]
    assert any("kaboom" in e for e in errs), errs


def test_export_clean_recipe_has_no_op_errors(client, solved_library):
    """A recipe whose ops all succeed reports an empty op_errors list."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    recipe = {"ops": [{"id": "tone.stretch", "params": {}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "clean"})
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done"
    assert job["result"]["op_errors"] == []


def test_export_carries_provenance_headers(client, solved_library):
    """The derived master.fits keeps the source integration provenance
    (OBJECT/NFRAMES/EXPTOTAL) and records how it was produced (STACKMTD/EDITFROM)."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="prov_src")
    # Stamp provenance cards onto the source FITS, as a real stack would.
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            run = next(r for r in proj.iter_stack_runs() if r.id == rid)
            with fits.open(run.fits_path, mode="update") as hdul:
                hdul[0].header["OBJECT"] = "M42"
                hdul[0].header["NFRAMES"] = 840
                hdul[0].header["EXPTOTAL"] = 2520.0
                hdul[0].header["STACKER"] = "sigma-clip"
        finally:
            proj.close()
    finally:
        lib.close()

    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "prov_edit"})
    assert r.status_code == 200
    assert _wait_job(client, r.json()["job_id"])["state"] == "done"

    runs = client.get(f"/api/targets/{safe}/stack-runs").json()
    edited = next(x for x in runs if x["output_basename"] == "prov_edit")
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            new_run = next(r for r in proj.iter_stack_runs() if r.id == edited["id"])
            hdr = fits.getheader(new_run.fits_path)
        finally:
            proj.close()
    finally:
        lib.close()
    # Integration provenance carried forward…
    assert hdr["OBJECT"] == "M42"
    assert int(hdr["NFRAMES"]) == 840
    assert float(hdr["EXPTOTAL"]) == 2520.0
    # …and the derivation is recorded.
    assert "editor recipe" in str(hdr["STACKMTD"])
    assert int(hdr["EDITFROM"]) == rid


def test_export_records_deconvolution_psf_header(client, solved_library):
    """An editor recipe with a deconvolution op stamps the PSF sigma actually
    used into the derived master.fits (DECONPSF), self-documenting the sharpen."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="deconv_src")
    recipe = {"ops": [
        {"id": "tone.stretch", "params": {"stretch": 0.6}},
        {"id": "detail.deconvolve", "params": {"psf_sigma": 2.3}},
    ]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "deconv_edit"})
    assert r.status_code == 200
    assert _wait_job(client, r.json()["job_id"])["state"] == "done"

    runs = client.get(f"/api/targets/{safe}/stack-runs").json()
    edited = next(x for x in runs if x["output_basename"] == "deconv_edit")
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            new_run = next(r for r in proj.iter_stack_runs() if r.id == edited["id"])
            hdr = fits.getheader(new_run.fits_path)
        finally:
            proj.close()
    finally:
        lib.close()
    assert float(hdr["DECONPSF"]) == 2.3
    # …and the Info endpoint surfaces it as a provenance card.
    info = client.get(f"/api/targets/{safe}/stack-runs/{edited['id']}/info").json()
    assert any(c["key"] == "DECONPSF" for c in info["cards"])


def test_export_no_deconvolution_omits_psf_header(client, solved_library):
    """A recipe without a deconvolution op leaves no DECONPSF card."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="nodeconv_src")
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "nodeconv_edit"})
    assert r.status_code == 200
    assert _wait_job(client, r.json()["job_id"])["state"] == "done"

    runs = client.get(f"/api/targets/{safe}/stack-runs").json()
    edited = next(x for x in runs if x["output_basename"] == "nodeconv_edit")
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            new_run = next(r for r in proj.iter_stack_runs() if r.id == edited["id"])
            hdr = fits.getheader(new_run.fits_path)
        finally:
            proj.close()
    finally:
        lib.close()
    assert "DECONPSF" not in hdr


def test_export_records_recipe_history(client, solved_library):
    """The derived master.fits records each enabled editor op as a FITS HISTORY
    card, so an edited export self-documents its full processing chain."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hist_src")
    recipe = {"ops": [
        {"id": "tone.stretch", "params": {"stretch": 0.6}},
        {"id": "detail.denoise", "params": {"method": "tv", "strength": 0.4},
         "enabled": False},  # disabled ops are not recorded
        {"id": "detail.sharpen", "params": {"amount": 1.2}},
    ]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "hist_edit"})
    assert r.status_code == 200
    assert _wait_job(client, r.json()["job_id"])["state"] == "done"

    runs = client.get(f"/api/targets/{safe}/stack-runs").json()
    edited = next(x for x in runs if x["output_basename"] == "hist_edit")
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            new_run = next(r for r in proj.iter_stack_runs() if r.id == edited["id"])
            hdr = fits.getheader(new_run.fits_path)
        finally:
            proj.close()
    finally:
        lib.close()
    history = "\n".join(str(c) for c in hdr["HISTORY"])
    assert "tone.stretch" in history
    assert "detail.sharpen" in history
    assert "detail.denoise" not in history  # disabled op omitted

    # The Info endpoint surfaces the same chain as a friendly, ordered list so
    # the History panel can show "Processing: Stretch → Sharpen".
    info = client.get(f"/api/targets/{safe}/stack-runs/{edited['id']}/info").json()
    chain = info["processing"]
    assert [s["op"] for s in chain] == ["tone.stretch", "detail.sharpen"]
    assert [s["label"] for s in chain] == ["Stretch", "Sharpen"]


def test_info_processing_chain_empty_for_plain_stack(client, solved_library):
    """A plain (non-edited) stack has no AstroStack HISTORY cards, so the Info
    endpoint reports an empty processing chain rather than erroring."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="plain_src")
    info = client.get(f"/api/targets/{safe}/stack-runs/{rid}/info").json()
    assert info["processing"] == []


def test_export_sanitizes_path_traversal_output_name(client, solved_library, tmp_path):
    # output_name is free text from the client and is spliced into a
    # filename under <project>/output/; a path-separator payload must not
    # be able to write outside the project (write_stack_outputs sanitizes
    # it rather than failing the job outright).
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export",
                    json={"recipe": recipe, "output_name": "../../../../tmp/pwned"})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    assert not (Path("/tmp") / "pwned.fits").exists()


def test_presets_crud(client):
    base = client.get("/api/editor/presets").json()
    assert any(p["id"] == "nebula_broadband" for p in base["builtin"])
    assert base["user"] == []

    created = client.post("/api/editor/presets", json={
        "label": "My Look", "ops": [{"id": "tone.stretch", "params": {"stretch": 0.7}}],
    }).json()
    assert created["label"] == "My Look"
    after = client.get("/api/editor/presets").json()
    assert any(p["id"] == created["id"] for p in after["user"])

    client.delete(f"/api/editor/presets/{created['id']}")
    assert client.get("/api/editor/presets").json()["user"] == []


def test_batch_apply(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    r1 = _make_run(solved_library, safe, basename="a")
    r2 = _make_run(solved_library, safe, basename="b")
    body = {
        "items": [{"safe": safe, "run_id": r1}, {"safe": safe, "run_id": r2}],
        "preset_id": "galaxy_broadband",
        "output_name": "batchout",
    }
    r = client.post("/api/editor/batch", json=body)
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    assert len(job["result"]["exported"]) == 2


def test_batch_apply_user_preset(client, solved_library):
    """The Gallery's "Apply preset to selected" menu offers the user's own saved
    presets ("My presets") by id; the batch must find them, not 404."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    r1 = _make_run(solved_library, safe, basename="a")
    created = client.post("/api/editor/presets", json={
        "label": "My Look",
        "ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}],
    }).json()
    r = client.post("/api/editor/batch", json={
        "items": [{"safe": safe, "run_id": r1}], "preset_id": created["id"],
    })
    assert r.status_code == 200, r.text
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    assert len(job["result"]["exported"]) == 1
    # A preset id that is neither built-in nor saved is still refused.
    r = client.post("/api/editor/batch", json={
        "items": [{"safe": safe, "run_id": r1}], "preset_id": "user_nope",
    })
    assert r.status_code == 404


def test_batch_apply_user_preset_does_not_replay_its_crop(client, solved_library):
    """A look saved off a mosaic's Auto trim holds that canvas's crop fractions; the
    Gallery batch must not cut every selected picture by them (it wrote 70x62 of a
    100x80 run). The stored preset keeps its crop — only the apply drops it."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100)
    crop = {"id": "geometry.crop",
            "params": {"x0": 0.15, "y0": 0.12, "x1": 0.85, "y1": 0.90}}
    created = client.post("/api/editor/presets", json={
        "label": "Mosaic look",
        "ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}, crop],
    }).json()
    r = client.post("/api/editor/batch", json={
        "items": [{"safe": safe, "run_id": rid}], "preset_id": created["id"],
    })
    assert r.status_code == 200, r.text
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    new_id = job["result"]["exported"][0]["run_id"]
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            run = next(r for r in proj.iter_stack_runs() if r.id == new_id)
        finally:
            proj.close()
    finally:
        lib.close()
    assert fits.getdata(run.fits_path).shape[-2:] == (80, 100)
    stored = client.get("/api/editor/presets").json()["user"][0]
    assert any(o["id"] == "geometry.crop" for o in stored["ops"])


def test_export_png_full_res_download(client, solved_library):
    import io

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export-png",
                    json={"recipe": recipe})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job

    dl = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/png/{r.json()['job_id']}")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("image/png")
    assert "attachment" in dl.headers.get("content-disposition", "")
    # Full resolution: PNG matches the native canvas (w=100, h=80).
    img = Image.open(io.BytesIO(dl.content))
    assert img.size == (100, 80)


def test_export_png_reports_failed_ops_in_result(client, solved_library, monkeypatch):
    """The full-res PNG render (the download path) threads a dropped op's failure
    into its job result (op_errors) too, so the editor can warn on download."""
    from seestack.edit.registry import get_op

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)

    def boom(*_a, **_k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(get_op("tone.saturation"), "apply", boom)
    recipe = {"ops": [{"id": "tone.stretch", "params": {}},
                      {"id": "tone.saturation", "params": {"amount": 1.2}}]}
    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/export-png",
                    json={"recipe": recipe})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    assert any("kaboom" in e for e in job["result"]["op_errors"])


def test_histogram_reports_op_errors(client, solved_library, monkeypatch):
    from seestack.edit.registry import get_op

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)

    def boom(*_a, **_k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(get_op("tone.saturation"), "apply", boom)
    recipe = {"ops": [{"id": "tone.stretch", "params": {}},
                      {"id": "tone.saturation", "params": {"amount": 1.2}}]}
    h = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={_enc(recipe)}").json()
    assert any("kaboom" in e for e in h["errors"])


def test_stf_stretch_renders_non_black(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"mode": "stf", "target_bg": 0.2}}]}
    h = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={_enc(recipe)}").json()
    assert h["empty"] is False
    assert sum(h["r"]) > 0 and h["errors"] == []


def test_histogram_flags_empty_stack(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]

    # A normal stack is not empty.
    rid = _make_run(solved_library, safe)
    h = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram").json()
    assert h["empty"] is False

    # An all-NaN stack (failed solve/stack) is flagged empty, not a 500.
    nan_id = _make_run(solved_library, safe, basename="blank")
    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            run = next(r for r in proj.iter_stack_runs() if r.id == nan_id)
            cube = np.full((3, 80, 100), np.nan, dtype="float32")
            fits.writeto(run.fits_path, cube, overwrite=True)
        finally:
            proj.close()
    finally:
        lib.close()
    hb = client.get(f"/api/targets/{safe}/stack-runs/{nan_id}/editor/histogram")
    assert hb.status_code == 200
    assert hb.json()["empty"] is True


def test_export_share_jpeg_download_and_blurb(client, solved_library):
    """The share endpoint renders a social-sized JPEG (long edge ≤ 2048) of the
    edited image and returns a copy-friendly caption in the job result."""
    import io

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    # Wider than the 2048 long-edge cap so the downscale path is exercised.
    rid = _make_run(solved_library, safe, h=40, w=2500)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/share",
                    json={"recipe": recipe})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    # Copy-friendly caption from the run's metadata (5 subs, from _make_run).
    assert "5 subs" in job["result"]["blurb"]

    dl = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/share/{r.json()['job_id']}")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("image/jpeg")
    assert "attachment" in dl.headers.get("content-disposition", "")
    img = Image.open(io.BytesIO(dl.content))
    assert img.format == "JPEG"
    assert max(img.size) == 2048  # downscaled from the 2500 px native width


def test_the_share_caption_names_the_night_it_was_shot(client, solved_library):
    """The copyable caption used to be the only one of the app's four with no date
    at all. The fixture's capture window and its stack stamp are deliberately
    **years apart** — a same-day run would let the processing stamp pass for the
    capture date, which is exactly the class of bug the v0.313.0 sweep closed
    everywhere else."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, ts="2026-05-02T00:00:00Z",
                    capture_start_utc="2024-11-15T22:03:00Z",
                    capture_end_utc="2024-11-18T04:10:00Z")

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/share",
                    json={"recipe": {"ops": []}})
    assert r.status_code == 200
    blurb = _wait_job(client, r.json()["job_id"])["result"]["blurb"]
    # 18 Nov 04:10 UTC belongs to the *night of the 17th* — the same noon-to-noon
    # bucket every other night surface uses, so the caption and the Nights card
    # name the same last night rather than one being a day ahead.
    assert "15–17 Nov 2024" in blurb
    assert "2026" not in blurb, f"the stack's own timestamp leaked in: {blurb}"


def test_print_sizes_offers_only_what_the_picture_can_print_sharply(client, solved_library):
    """The print menu is a promise: every size listed is one this picture has the
    detail to fill without being upscaled. A small stack therefore gets a short
    list (or none), and never a soft A3."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    big = _make_run(solved_library, safe, basename="big", h=2000, w=3000)
    body = client.get(
        f"/api/targets/{safe}/stack-runs/{big}/editor/print-sizes").json()
    names = [s["name"] for s in body["sizes"]]
    assert names, "a 6 MP picture must print at something"
    assert names[0] == "A3"          # largest it can fill sharply, and it leads
    assert all(s["dpi"] >= 150 for s in body["sizes"])
    assert "A3" in body["advice"]
    assert all("label" in s and s["name"] in s["label"] for s in body["sizes"])

    tiny = _make_run(solved_library, safe, basename="tiny", h=80, w=100)
    small_body = client.get(
        f"/api/targets/{safe}/stack-runs/{tiny}/editor/print-sizes").json()
    assert small_body["sizes"] == []
    # …and says why, rather than leaving an empty menu with no explanation.
    assert "doesn't have enough detail" in small_body["advice"]


def test_print_sizes_says_what_would_unlock_a_bigger_print(client, solved_library):
    """The motivating half: how far off the next size is, and — the part that has
    to be right — that the lever is more *pixels*, never more exposure."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    mid = _make_run(solved_library, safe, basename="mid", h=1500, w=2000)
    body = client.get(
        f"/api/targets/{safe}/stack-runs/{mid}/editor/print-sizes").json()
    assert "A3" not in [s["name"] for s in body["sizes"]]
    bigger = body["bigger"]
    assert bigger is not None
    assert bigger["name"] == "A3"
    assert bigger["scale"] > 1.0
    assert bigger["width_px"] > 2000 or bigger["height_px"] > 1500
    assert "cleaner, not bigger" in bigger["text"]

    # A picture that already fills the largest size has nothing to reach for.
    big = client.get(
        f"/api/targets/{safe}/stack-runs/"
        f"{_make_run(solved_library, safe, basename='huge', h=3500, w=5000)}"
        "/editor/print-sizes").json()
    assert big["sizes"][0]["name"] == "A3"
    assert big["bigger"] is None

    # …and the picture that can't print at all — the one whose size menu hides
    # itself — is exactly the one that still gets a next step.
    tiny = client.get(
        f"/api/targets/{safe}/stack-runs/"
        f"{_make_run(solved_library, safe, basename='wee', h=400, w=600)}"
        "/editor/print-sizes").json()
    assert tiny["sizes"] == []
    assert tiny["bigger"] is not None and tiny["bigger"]["name"] == "6×4 in"


def test_print_sizes_does_not_send_a_thin_picture_off_to_drizzle(
        client, solved_library):
    """The nudge's lever is Drizzle — and the app's *own* Stack form answers a
    re-stack of a picture this thin with "Consider turning Drizzle off for this
    stack". One screen was recommending what the other withdraws, and on a
    mosaic that is the ordinary case: the fixture's subs are 480×320, so a
    2000×1500 canvas spans ~19.5 fields and 120 subs is ~6 on any one pixel.
    """
    safe = client.get("/api/targets").json()[0]["safe_name"]
    thin = _make_run(solved_library, safe, basename="thin", h=1500, w=2000,
                     n_frames_used=120)
    bigger = client.get(
        f"/api/targets/{safe}/stack-runs/{thin}/editor/print-sizes"
    ).json()["bigger"]
    assert bigger is not None and bigger["name"] == "A3"
    assert "about 6 subs" in bigger["text"], bigger["text"]
    assert "keep shooting this target first" in bigger["text"]

    # …and a picture that clears the bar still gets the plain recommendation,
    # so the correction hedges the thin case rather than every case.
    deep = _make_run(solved_library, safe, basename="deep", h=1500, w=2000,
                     n_frames_used=3000)
    deep_text = client.get(
        f"/api/targets/{safe}/stack-runs/{deep}/editor/print-sizes"
    ).json()["bigger"]["text"]
    assert "keep shooting" not in deep_text
    assert "Drizzle" in deep_text


def test_print_sizes_divides_out_a_run_s_own_drizzle_before_judging_its_depth(
        client, solved_library):
    """A drizzled canvas has more pixels covering the same sky, so counting its
    area as extra field-fulls would under-report the depth and nag a stack that
    is genuinely deep enough. Same run, same subs — only the stored options
    differ."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # The pair is chosen to straddle the bar: a 2000×1500 canvas over 480×320
    # subs is ~19.5 fields at face value and ~4.9 once a ×2 drizzle is divided
    # out, so 586 subs is ~30 a pixel counted naively and ~120 counted right.
    driz = json.dumps({"drizzle": True, "drizzle_scale": 2.0})
    deep = _make_run(solved_library, safe, basename="driz", h=1500, w=2000,
                     n_frames_used=586, options_json=driz)
    deep_text = client.get(
        f"/api/targets/{safe}/stack-runs/{deep}/editor/print-sizes"
    ).json()["bigger"]["text"]
    assert "keep shooting" not in deep_text, deep_text

    # The identical canvas and count with no drizzle recorded really did only
    # get ~30 subs on a pixel, and is nagged — so the line above is the drizzle
    # division doing work, not the bar being loose.
    plain = _make_run(solved_library, safe, basename="plain", h=1500, w=2000,
                      n_frames_used=586)
    plain_text = client.get(
        f"/api/targets/{safe}/stack-runs/{plain}/editor/print-sizes"
    ).json()["bigger"]["text"]
    assert "about 30 subs" in plain_text, plain_text


def test_print_sizes_judges_a_cropped_export_on_the_sky_its_subs_covered(
        client, solved_library):
    """A finished picture is a *crop* of the stack it came from — Auto seeds a
    border trim on first open — and its ``stack_runs`` row records the canvas it
    wrote while carrying the source's frame count forward whole. Divide one by
    the other and the picture claims the depth of a raster it never was.

    Here: 2500 subs over a 2800×2100 mosaic is ~65 on a pixel, under the ~100
    Drizzle wants. Cropped to 2000×1500 its own canvas would say ~128 — over the
    bar — so the nudge would send a beginner to re-stack with Drizzle on exactly
    the picture the Stack form then warns them off.
    """
    safe = client.get("/api/targets").json()[0]["safe_name"]
    src = _make_run(solved_library, safe, basename="wide", h=2100, w=2800,
                    n_frames_used=2500)
    export = _make_run(
        solved_library, safe, basename="wide_edit", h=1500, w=2000,
        n_frames_used=2500,
        options_json=json.dumps({"editor_recipe": {"ops": []},
                                 "derived_from": src, "display_space": True}))

    text = client.get(
        f"/api/targets/{safe}/stack-runs/{export}/editor/print-sizes"
    ).json()["bigger"]["text"]
    assert "about 65 subs" in text, text
    assert "keep shooting this target first" in text

    # …and the paper sizes themselves still come off the *export's* pixels,
    # which really are what would be printed. Only the depth moved.
    sizes = client.get(
        f"/api/targets/{safe}/stack-runs/{export}/editor/print-sizes"
    ).json()["sizes"]
    from seestack.printexport import print_options
    assert [o["name"] for o in sizes] == [o.name for o in print_options(2000, 1500)]


def test_print_sizes_keeps_its_general_wording_when_the_depth_is_unknowable(
        client, solved_library, monkeypatch):
    """A library with no measured frame shape (an older project, a broken row)
    must read exactly as it did before the depth was passed at all — never as
    "about 1 sub", which would nag every picture on the install."""
    from webapp import field_fulls

    monkeypatch.setattr(field_fulls, "native_frame_shape", lambda _proj: None)
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="noshape", h=1500, w=2000,
                    n_frames_used=120)
    text = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/print-sizes"
    ).json()["bigger"]["text"]
    assert "keep shooting" not in text
    assert "pays off when you have plenty of subs" in text


def test_print_sizes_sizes_the_recipe_s_crop_and_survives_a_hostile_one(
        client, solved_library):
    """Sent the recipe, the menu sizes the picture its crop leaves; a geometry
    param that cannot be replayed falls back to the stored canvas, never a 500."""
    import base64
    import json

    def enc(rec):
        return base64.urlsafe_b64encode(json.dumps(rec).encode()).decode()

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="sized", h=2000, w=3000)
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/print-sizes"
    assert client.get(url).json()["sizes"][0]["name"] == "A3"
    half = {"ops": [{"id": "geometry.crop", "enabled": True,
                     "params": {"x0": 0.25, "y0": 0.25, "x1": 0.75, "y1": 0.75}}]}
    from seestack.printexport import print_options
    # The 1500×1000 the crop leaves, not the 3000×2000 canvas.
    want = print_options(1500, 1000)[0].name
    assert want != "A3"
    assert client.get(url, params={"recipe": enc(half)}).json()["sizes"][0]["name"] == want
    for hostile in ({"scale": 1e308}, {"scale": "nan"}):
        rec = {"ops": [{"id": "geometry.resize", "enabled": True, "params": hostile}]}
        r = client.get(url, params={"recipe": enc(rec)})
        assert r.status_code == 200, r.text
    assert client.get(url, params={"recipe": "%%%"}).status_code == 400


def test_print_sizes_404s_for_a_run_that_does_not_exist(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    r = client.get(f"/api/targets/{safe}/stack-runs/99999/editor/print-sizes")
    assert r.status_code == 404


def test_export_print_is_fitted_to_the_paper_and_carries_its_dpi(client, solved_library):
    """The point of the whole feature: the downloaded file is the paper's exact
    pixel canvas *and* carries the DPI tag, so a lab prints it at the size the
    app promised instead of sizing it from the pixel count."""
    import io

    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="printable", h=2000, w=3000)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/print",
                    json={"recipe": recipe})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    assert job["result"]["size_name"] == "A3"      # the default is the biggest
    dpi = job["result"]["dpi"]
    assert dpi >= 150

    dl = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/print/{r.json()['job_id']}")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("image/jpeg")
    assert "attachment" in dl.headers.get("content-disposition", "")
    img = Image.open(io.BytesIO(dl.content))
    assert img.size == (job["result"]["width_px"], job["result"]["height_px"])
    # Landscape picture → landscape paper, and the canvas is A3 at that DPI.
    assert img.size[0] > img.size[1]
    assert img.info["dpi"][0] == pytest.approx(dpi, abs=1)
    # Never upscaled: the print canvas fits inside the picture's own pixels.
    assert img.size[0] <= 3000 and img.size[1] <= 2000


def test_export_print_honours_a_smaller_size_and_refuses_one_that_would_be_soft(
        client, solved_library):
    """A user may want a small print of a big picture — that's fine. Asking for a
    size the picture can't fill is refused with advice, never silently upscaled."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    # 1200x800 prints 6x4 and 7x5 sharply but not 10x8 or bigger.
    rid = _make_run(solved_library, safe, basename="chosen", h=800, w=1200)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/print",
                    json={"recipe": recipe, "size_name": "6\u00d74 in"})
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "done", job
    assert job["result"]["size_name"] == "6\u00d74 in"

    bad = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/print",
                      json={"recipe": recipe, "size_name": "A3"})
    bad_job = _wait_job(client, bad.json()["job_id"])
    assert bad_job["state"] == "error"
    assert "print soft" in (bad_job.get("error") or "")


def test_a_crop_that_makes_a_print_impossible_says_so_without_promising_more_subs(
        client, solved_library):
    """The refusal a *cropping* user meets, and the one sentence it must not say.

    ``print-sizes`` is costed off the run's canvas and says so — "a recipe that
    crops makes this a little optimistic; the export itself re-checks against the
    real rendered pixels" — so this branch is the designed landing place for a
    tight crop, not an edge case. It used to answer it with *"another night or
    two of subs will get it there"*: the one lever that cannot work (subs add
    signal, not pixels), two inches under a panel whose own advice line exists to
    say exactly that, and on a picture whose pixels were never the problem in the
    first place.
    """
    from seestack.printexport import print_options

    safe = client.get("/api/targets").json()[0]["safe_name"]
    # 1200x800 prints sharply; the crop leaves 480x320, which prints at nothing.
    rid = _make_run(solved_library, safe, basename="cropped", h=800, w=1200)
    recipe = {"ops": [
        {"id": "tone.stretch", "params": {"stretch": 0.6}},
        {"id": "geometry.crop",
         "params": {"x0": 0.3, "x1": 0.7, "y0": 0.3, "y1": 0.7}},
    ]}

    r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/print",
                    json={"recipe": recipe})
    assert r.status_code == 200
    job = _wait_job(client, r.json()["job_id"])
    assert job["state"] == "error", job
    err = job.get("error") or ""

    # Not the untruth, in any wording: nothing here may suggest that shooting
    # more gets this picture printed.
    assert "night" not in err.lower()
    assert "more exposure" in err               # …named only to rule it out
    # It names what is actually being exported, what it was cut from, and the
    # lever the user can pull right now.
    assert "480×320" in err and "1200×800" in err
    assert "crop or resize" in err
    assert print_options(1200, 800)[0].name in err
    # The whole-canvas offer still stands on the same run, which is what makes
    # the refusal's advice checkable rather than a guess.
    sizes = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/print-sizes").json()
    assert sizes["sizes"], sizes
    assert sizes["sizes"][0]["name"] == print_options(1200, 800)[0].name


def test_export_share_bakes_the_nameplate_when_requested(client, solved_library):
    """With ``nameplate=true`` the share JPEG carries a baked-on acquisition footer
    (built from the run's own metadata); without it the pixels are unchanged."""
    import io

    import numpy as np
    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=120, w=400)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}

    def _render(nameplate: bool):
        r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/share",
                        json={"recipe": recipe, "nameplate": nameplate})
        assert r.status_code == 200
        job = _wait_job(client, r.json()["job_id"])
        assert job["state"] == "done", job
        dl = client.get(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/share/{r.json()['job_id']}")
        assert dl.status_code == 200
        return np.asarray(Image.open(io.BytesIO(dl.content)).convert("RGB"))

    plain = _render(False)
    plated = _render(True)
    assert plain.shape == plated.shape
    # White caption text lands in the footer band — bright pixels the plain render
    # (dark sky at the bottom edge) doesn't have; the top of the frame is untouched.
    assert plated[-30:].max() >= 240
    assert plated[-30:].max() > int(plain[-30:].max())
    assert np.array_equal(plain[:20], plated[:20])


def test_export_share_defaults_to_no_nameplate(client, solved_library):
    """Omitting the flag renders the historical (bare) share image."""
    import io

    import numpy as np
    from PIL import Image

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=120, w=400)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]}

    def _render(body):
        r = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/share", json=body)
        assert r.status_code == 200
        job = _wait_job(client, r.json()["job_id"])
        assert job["state"] == "done", job
        dl = client.get(
            f"/api/targets/{safe}/stack-runs/{rid}/editor/share/{r.json()['job_id']}")
        return np.asarray(Image.open(io.BytesIO(dl.content)).convert("RGB"))

    # No flag at all vs an explicit false must render identically (no footer).
    assert np.array_equal(_render({"recipe": recipe}),
                          _render({"recipe": recipe, "nameplate": False}))


def test_export_share_bad_job_id_404(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe)
    dl = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/share/nope")
    assert dl.status_code == 404


def test_auto_crop_setting_off_keeps_the_full_frame(client, solved_library):
    """The owner's "Auto-crop ragged border" setting governs the Auto endpoint: with
    it off, a mosaic that would otherwise be trimmed keeps its full frame."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    cov = _ragged_border_coverage()
    _write_coverage(solved_library, safe, cov)

    # On (the default) → trimmed, exactly as before this setting existed.
    on = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()
    assert "geometry.crop" in [o["id"] for o in on["ops"]]

    assert client.put("/api/settings", json={"auto_crop_border": False}).status_code == 200
    off = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()
    assert "geometry.crop" not in [o["id"] for o in off["ops"]]
    # Nothing else about the recipe changed — only the framing.
    assert [o["id"] for o in off["ops"]] == [o["id"] for o in on["ops"]][:-1]

    # And the analysis agrees, so the "what Auto did" note can't claim a crop.
    a = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-analysis").json()
    assert a["auto_crop"] is False
    assert a["trim_fraction"] is None
    assert a["trim_fraction_available"] is not None and a["trim_fraction_available"] > 0


def test_auto_crop_body_overrides_the_setting_for_one_run(client, solved_library):
    """The editor's per-run switch: an explicit `auto_crop` in the request body wins
    over the saved setting, in both directions, without persisting anything."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    cov = _ragged_border_coverage()
    _write_coverage(solved_library, safe, cov)
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto"

    # Setting on, this run off.
    off = client.post(url, json={"auto_crop": False}).json()
    assert "geometry.crop" not in [o["id"] for o in off["ops"]]
    # …and the setting itself is untouched (a body-less call still crops).
    assert "geometry.crop" in [o["id"] for o in client.post(url).json()["ops"]]
    assert client.get("/api/settings").json()["auto_crop_border"] is True

    # Setting off, this run on.
    client.put("/api/settings", json={"auto_crop_border": False})
    on = client.post(url, json={"auto_crop": True}).json()
    assert "geometry.crop" in [o["id"] for o in on["ops"]]


def test_auto_endpoints_ignore_a_junk_auto_crop_body(client, solved_library):
    """A malformed/absent body reads as "use the saved setting" — an older frontend
    (which posts no body at all) and a garbled one both behave as before."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    cov = _ragged_border_coverage()
    _write_coverage(solved_library, safe, cov)
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto"

    for body in ({"auto_crop": "yes please"}, {"unrelated": 1}, [1, 2, 3]):
        r = client.post(url, json=body)
        assert r.status_code == 200
        assert "geometry.crop" in [o["id"] for o in r.json()["ops"]]
    r = client.post(url, content=b"not json at all")
    assert r.status_code == 200
    assert "geometry.crop" in [o["id"] for o in r.json()["ops"]]


def test_highlight_suggestion_reports_no_blown_core_on_an_ordinary_run(
        client, solved_library):
    # The endpoint answers for every run, not only blown ones: the fixture stack
    # has no washed-out core, so the honest answer is "no suggestion" — which is
    # what makes the button self-hide instead of implying a problem.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_plain")
    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1",
                       "params": {"mode": "stf", "highlights": 0.0}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/highlight-suggestion"
        f"?recipe={q}&uid=s1")
    assert r.status_code == 200
    body = r.json()
    assert body["strength"] is None
    assert body["flat_fraction"] is None and body["core_px"] is None


def test_highlight_suggestion_solves_against_the_users_own_stretch(
        client, solved_library, monkeypatch):
    # The point of solving rather than mapping: the strength is searched by
    # re-running *this* Stretch op (its own mode/params) at rising protection, so
    # the value is measured against the op that will draw it. Pin that the op is
    # called with the recipe's params and a varying `highlights`, and that the
    # measurement it feeds is the linear image (auto_stretch suppressed).
    import webapp.routers.editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_solve")

    from seestack.edit import registry as registry_mod

    seen_params: list[dict] = []
    real_spec = registry_mod.get_op("tone.stretch")
    real_apply = real_spec.apply

    def _spy_apply(rgb, params, ctx):
        seen_params.append(dict(params))
        return real_apply(rgb, params, ctx)

    monkeypatch.setattr(real_spec, "apply", _spy_apply)

    captured = {}
    real_recipe = editor_mod.apply_recipe

    def _spy_recipe(rgb, recipe, ctx, *args, **kwargs):
        captured["auto_stretch"] = kwargs.get("auto_stretch")
        return real_recipe(rgb, recipe, ctx, *args, **kwargs)

    monkeypatch.setattr(editor_mod, "apply_recipe", _spy_recipe)

    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1",
                       "params": {"mode": "asinh", "stretch": 0.7, "black": 0.2}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/highlight-suggestion"
        f"?recipe={q}&uid=s1")
    assert r.status_code == 200
    # Measured on the linear image the stretch receives, never a tone-mapped one.
    assert captured["auto_stretch"] is False
    # The user's own curve and sliders were used, with only `highlights` varying.
    assert seen_params, "the stretch op should have been re-run to solve the knob"
    assert all(p["mode"] == "asinh" and p["stretch"] == 0.7 and p["black"] == 0.2
               for p in seen_params)
    assert seen_params[0]["highlights"] == 0.0


def test_highlight_suggestion_measures_per_native_pixel(client, solved_library,
                                                        monkeypatch):
    # The solver's flatness tests are one-pixel differences; on a decimated
    # proxy one pixel spans `proxy_scale` native ones, so the endpoint must hand
    # the proxy's own step down or a mosaic gets a weaker button than a single
    # field (Scout 2026-10-20, sweep (1)).
    import seestack.edit.highlights as hl_mod
    import webapp.routers.editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_scale")
    real_get_proxy = editor_mod.get_proxy
    monkeypatch.setattr(editor_mod, "get_proxy",
                        lambda *a, **k: (real_get_proxy(*a, **k)[0], 3.0))
    captured = {}
    real_suggest = hl_mod.suggest_highlight_protect

    def _spy(linear, restretch, proxy_scale=1.0, **kw):
        captured["proxy_scale"] = proxy_scale
        return real_suggest(linear, restretch, proxy_scale=proxy_scale, **kw)

    monkeypatch.setattr(hl_mod, "suggest_highlight_protect", _spy)
    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1", "params": {}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/highlight-suggestion"
        f"?recipe={q}&uid=s1")
    assert r.status_code == 200
    assert captured["proxy_scale"] == 3.0


@pytest.mark.parametrize("options_json,expected", [
    ("{}", 480.0 * 320.0),
    ('{"drizzle": true, "drizzle_scale": 2.0}', 4 * 480.0 * 320.0),
])
def test_highlight_suggestion_passes_one_frames_footprint(
        client, solved_library, monkeypatch, options_json, expected):
    # The core-size floor is "per field of sky": the endpoint hands the solver
    # one sub's footprint in canvas pixels (drizzle included), so a mosaic's
    # floor stops growing with its canvas (Builder 2026-11-05, v0.505.22).
    import seestack.edit.highlights as hl_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_frame",
                    options_json=options_json)
    captured = {}
    real_suggest = hl_mod.suggest_highlight_protect

    def _spy(linear, restretch, proxy_scale=1.0, frame_px=None, **kw):
        captured["frame_px"] = frame_px
        return real_suggest(linear, restretch, proxy_scale=proxy_scale,
                            frame_px=frame_px, **kw)

    monkeypatch.setattr(hl_mod, "suggest_highlight_protect", _spy)
    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1", "params": {}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/highlight-suggestion"
        f"?recipe={q}&uid=s1")
    assert r.status_code == 200
    assert captured["frame_px"] == pytest.approx(expected)


def test_run_frame_px_is_none_without_a_measured_frame(tmp_path):
    # An unreadable target keeps the whole-canvas floor rather than guessing.
    from types import SimpleNamespace

    import webapp.routers.editor as editor_mod

    run = SimpleNamespace(options_json="{}")
    assert editor_mod._run_frame_px(tmp_path / "nope", run) is None


def test_highlight_suggestion_unknown_uid_falls_back(client, solved_library):
    # A stale uid must not 404 — it drops the stretch op(s) and measures the
    # linear proxy against the op's defaults, exactly like the sibling endpoints.
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_fb")
    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1", "params": {}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/highlight-suggestion"
        f"?recipe={q}&uid=zzz")
    assert r.status_code == 200
    assert "strength" in r.json()


def test_highlight_suggestion_threads_already_display(client, solved_library,
                                                      monkeypatch):
    # Same trap the stretch suggestion closed: the EditContext must carry the
    # run's already_display flag so a re-opened export isn't measured through an
    # extra fallback stretch.
    import webapp.routers.editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _register_display_space_run(solved_library, safe, "hilite_disp",
                                      json.dumps({"display_space": True}))

    captured = {}
    real_apply = editor_mod.apply_recipe

    def _spy(rgb, recipe, ctx, *args, **kwargs):
        captured["already_display"] = ctx.already_display
        return real_apply(rgb, recipe, ctx, *args, **kwargs)

    monkeypatch.setattr(editor_mod, "apply_recipe", _spy)
    q = _enc({"ops": [{"id": "tone.stretch", "uid": "s1", "params": {}}]})
    r = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/highlight-suggestion"
        f"?recipe={q}&uid=s1")
    assert r.status_code == 200
    assert captured["already_display"] is True


def test_highlight_solver_without_a_uid_uses_the_recipes_own_stretch(
        client, solved_library, monkeypatch):
    """The unattended path has a recipe but no clicked control, so it asks with
    ``uid=None`` — which must solve against the recipe's **own** Stretch op, not
    the op's defaults. Otherwise the passive record would describe a stretch the
    picture was never rendered through."""
    from seestack.edit import registry as registry_mod
    from seestack.edit.recipe import recipe_from_dict
    from webapp.routers.editor import solve_highlight_protect

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_nouid")

    seen: list[dict] = []
    spec = registry_mod.get_op("tone.stretch")
    real_apply = spec.apply

    def _spy_apply(rgb, params, ctx):
        seen.append(dict(params))
        return real_apply(rgb, params, ctx)

    monkeypatch.setattr(spec, "apply", _spy_apply)

    lib = Library.open_or_create(solved_library / "library")
    try:
        proj = lib.open_target(safe)
        try:
            run = next(r for r in proj.iter_stack_runs() if r.id == rid)
            rec = recipe_from_dict({"ops": [
                {"id": "tone.stretch", "uid": "auto-stretch",
                 "params": {"mode": "asinh", "stretch": 0.7, "black": 0.2}},
            ]})
            solve_highlight_protect(Path(proj.project_dir), run, rec)
        finally:
            proj.close()
    finally:
        lib.close()

    assert seen, "the recipe's stretch op should have been re-run to solve the knob"
    assert all(p["mode"] == "asinh" and p["stretch"] == 0.7 and p["black"] == 0.2
               for p in seen)


def _blown_core_master(data_root, safe, basename, h, w, rc, amp, clip=None):
    """A run whose master is one exponential core on a soft disk, ``h × w``
    native px (past ``PROXY_MAX_PX`` it is strided), and ``(project_dir, run)``."""
    rid = _make_run(data_root, safe, basename=basename, h=8, w=8)
    project_dir, run = _run_and_dir(data_root, safe, rid)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = np.hypot(yy - h / 2, xx - w / 2)
    rng = np.random.default_rng(0)
    img = (0.05 + 0.02 * np.exp(-r / 100.0) + amp * np.exp(-r / rc)
           + rng.normal(0.0, 0.0005, (h, w)))
    if clip is not None:
        img = np.minimum(img, clip)
    fits.writeto(run.fits_path, np.repeat(img.astype("float32")[None], 3, axis=0),
                 overwrite=True)
    return project_dir, run


def _solve_with_and_without_window(monkeypatch, project_dir, run, rec):
    import webapp.routers.editor as editor_mod

    with_window = editor_mod.solve_highlight_protect(project_dir, run, rec)
    with monkeypatch.context() as m:
        m.setattr(editor_mod, "_highlight_native_window", lambda *a, **k: None)
        proxy_only = editor_mod.solve_highlight_protect(project_dir, run, rec)
    return with_window, proxy_only


def test_highlight_solver_measures_a_decimated_core_on_the_master(
        client, solved_library, monkeypatch):
    """On a strided proxy the core's one-pixel rim is ``step`` native pixels
    wide, so a partly capture-clipped core read as more recoverable than it is
    (0.31 at step 3 against 0.22 on the master's own grid) and the button grew
    with the canvas. The solver now measures the proxy's core on a native window
    of the master (rendered like the full-size check), and reads what the
    export's grid reads."""
    from seestack.edit import highlights as hl
    from seestack.edit.proxy import PROXY_MAX_PX, _load_fits_rgb
    from seestack.edit.recipe import recipe_from_dict
    from seestack.edit.registry import EditContext, get_op

    safe = client.get("/api/targets").json()[0]["safe_name"]
    h = 2 * PROXY_MAX_PX + 100                       # strided by 3
    project_dir, run = _blown_core_master(solved_library, safe, "hilite_clip",
                                          h=h, w=900, rc=12, amp=1.0, clip=0.1)
    rec = recipe_from_dict({"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {}}]})
    with_window, proxy_only = _solve_with_and_without_window(
        monkeypatch, project_dir, run, rec)

    native = _load_fits_rgb(run.fits_path)
    spec = get_op("tone.stretch")
    params = dict(spec.defaults())
    ctx = EditContext()
    truth = hl.suggest_highlight_protect(
        native, lambda p: spec.apply(native, {**params, "highlights": p}, ctx))
    assert truth is not None and proxy_only is not None and with_window is not None
    # The fixture shows the bug: the proxy alone overstates the severity.
    assert proxy_only.flat_fraction - truth.flat_fraction > 0.05
    assert with_window.flat_fraction == pytest.approx(truth.flat_fraction, abs=0.01)
    assert with_window.core_px == proxy_only.core_px   # still the proxy's core size


def test_highlight_solver_keeps_a_small_cores_button_on_a_decimated_proxy(
        client, solved_library, monkeypatch):
    from seestack.edit.proxy import PROXY_MAX_PX
    from seestack.edit.recipe import recipe_from_dict

    safe = client.get("/api/targets").json()[0]["safe_name"]
    h = 3 * PROXY_MAX_PX + 100                       # strided by 4
    project_dir, run = _blown_core_master(solved_library, safe, "hilite_small",
                                          h=h, w=900, rc=4, amp=0.3)
    rec = recipe_from_dict({"ops": [
        {"id": "tone.stretch", "uid": "s1", "params": {"mode": "stf"}}]})
    with_window, proxy_only = _solve_with_and_without_window(
        monkeypatch, project_dir, run, rec)
    assert proxy_only is None, "the fixture must show the proxy going silent"
    assert with_window is not None and with_window.strength > 0


def test_highlight_solver_keeps_the_proxy_answer_behind_a_crop(
        client, solved_library, monkeypatch):
    """A geometry op ahead of the Stretch moves the proxy off the master's grid,
    so the window is declined (as the full-size check declines) and the master
    is not read for it."""
    import webapp.routers.editor as editor_mod
    from seestack.edit import proxy as proxy_mod
    from seestack.edit.proxy import PROXY_MAX_PX
    from seestack.edit.recipe import recipe_from_dict

    safe = client.get("/api/targets").json()[0]["safe_name"]
    project_dir, run = _blown_core_master(solved_library, safe, "hilite_crop",
                                          h=PROXY_MAX_PX + 100, w=600, rc=12,
                                          amp=0.3)
    rec = recipe_from_dict({"ops": [
        {"id": "geometry.crop", "uid": "c1",
         "params": {"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9}},
        {"id": "tone.stretch", "uid": "s1", "params": {"mode": "stf"}}]})
    seen = []
    monkeypatch.setattr(editor_mod, "_auto_measure_grain_ratio",
                        lambda *a, **k: 1.0)
    monkeypatch.setattr(proxy_mod, "read_window_rgb",
                        lambda *a, **k: seen.append(a) or (_ for _ in ()).throw(
                            AssertionError("window read behind a crop")))
    editor_mod.solve_highlight_protect(project_dir, run, rec)
    assert seen == []


def test_auto_edit_records_what_the_highlight_button_would_say(
        client, solved_library):
    """The unattended auto-edit stamps the editor's own highlight answer into the
    run's provenance — an explicit ``strength: null`` when there is nothing to
    suggest, so "measured and clean" never reads as "never measured".

    This is passive real-data collection, not a behaviour change: no pixel moves,
    and the number recorded is the one the owner would be offered in the editor
    (``solve_highlight_protect`` answers both)."""
    from webapp.pipeline import _auto_edit_process_run
    from webapp.routers.editor import AUTO_EDIT_HIGHLIGHT_PREFIX

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="hilite_autoedit",
                    with_preview=True)
    lib = Library.open_or_create(solved_library / "library")
    try:
        assert _auto_edit_process_run(lib, safe, rid)
        proj = lib.open_target(safe)
        try:
            raw = proj.get_meta(f"{AUTO_EDIT_HIGHLIGHT_PREFIX}{rid}")
        finally:
            proj.close()
    finally:
        lib.close()

    assert raw, "the auto-edit should record a highlight reading for the run"
    reading = json.loads(raw)
    assert set(reading) == {"strength", "flat_fraction", "core_px"}
    # The fixture stack has no blown core, so the honest reading is "nothing to
    # suggest" — recorded, rather than left absent.
    assert reading["strength"] is None


def _emission_target(client) -> str:
    """The fixture target the bundled catalog identifies as an emission nebula."""
    targets = client.get("/api/targets").json()
    safe = next(t["safe_name"] for t in targets if t["name"].replace("_", " ")
                .upper().startswith("M 42") or t["safe_name"].upper().startswith("M_42"))
    return safe


def test_identify_reports_the_catalog_nebula_class(client, solved_library):
    """The bundled catalog's vetted glow family reaches the identity card, so the
    "does my colour look right?" note has something to compare against. Additive
    field — an object with no class (galaxy, cluster, planetary) reports ""."""
    safe = _emission_target(client)
    info = client.get(f"/api/targets/{safe}/identify").json()
    assert info["id"] == "M42" and info["nebula_class"] == "emission"


def test_histogram_reports_a_colour_check_only_when_it_is_confident(
        client, solved_library, monkeypatch):
    """The histogram carries a ``colour_check`` note built from the object's
    catalog family plus the measured colour of its object pixels — and carries
    ``null`` whenever there is nothing confident to say, which is most pictures."""
    from webapp.routers import editor as editor_router

    safe = _emission_target(client)
    rid = _make_run(solved_library, safe)
    recipe = {"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6, "black": 0.35}}]}
    q = _enc(recipe)
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}"

    # The key is always present, so the editor can trust its absence to mean
    # "old backend" rather than "nothing to say".
    hist = client.get(url).json()
    assert "colour_check" in hist

    # A red-pink emission nebula: the note reassures.
    monkeypatch.setattr(editor_router, "measure_object_colour", lambda _out: {
        "measured": True, "balance": 0.30, "green_excess": -0.10,
        "r": 0.2, "g": 0.1, "b": 0.11, "fraction": 0.1})
    note = client.get(url).json()["colour_check"]
    assert note is not None and note["ok"] is True
    assert note["family"] == "emission" and note["expected"] == "red-pink"
    assert "looks right" in note["text"]

    # The same target coming out green: a nudge that names the one-click fix.
    monkeypatch.setattr(editor_router, "measure_object_colour", lambda _out: {
        "measured": True, "balance": 0.0, "green_excess": 0.30,
        "r": 0.1, "g": 0.2, "b": 0.1, "fraction": 0.1})
    note = client.get(url).json()["colour_check"]
    assert note is not None and note["ok"] is False and "SCNR" in note["text"]

    # Nothing measurable → no note at all (never a hedge).
    monkeypatch.setattr(editor_router, "measure_object_colour",
                        lambda _out: {"measured": False})
    assert client.get(url).json()["colour_check"] is None


def test_histogram_colour_check_is_silent_on_an_unidentified_target(
        client, solved_library, monkeypatch):
    """A target the catalog can't confidently place in one glow family must never
    produce a colour verdict, however strong the measurement is — the failure mode
    this feature has to avoid is telling a beginner a fine picture is wrong."""
    from webapp.routers import editor as editor_router

    safe = _emission_target(client)
    rid = _make_run(solved_library, safe)
    q = _enc({"ops": [{"id": "tone.stretch", "params": {"stretch": 0.6}}]})
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/histogram?recipe={q}"
    monkeypatch.setattr(editor_router, "measure_object_colour", lambda _out: {
        "measured": True, "balance": -0.40, "green_excess": -0.10,
        "r": 0.1, "g": 0.1, "b": 0.25, "fraction": 0.1})
    # Confidently blue on an *emission* nebula → a nudge…
    assert client.get(url).json()["colour_check"]["ok"] is False
    # …but the same pixels on a target with no vetted family say nothing.
    monkeypatch.setattr(editor_router, "_target_nebula_class", lambda *_a: "")
    assert client.get(url).json()["colour_check"] is None


# --- Auto measures the sky level on the plane its own recipe will hand the
#     stretch: a mosaic run's coverage map goes with its proxy (v0.410.0) -------

def _run_and_dir(data_root, safe, rid):
    """``(project_dir, StackRunRow)`` for a run, the two things the Auto builders
    take."""
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            run = next(r for r in proj.iter_stack_runs() if r.id == rid)
            return Path(proj.project_dir), run
        finally:
            proj.close()
    finally:
        lib.close()


#: Which engine entry point each webapp Auto builder is a wrapper around — the
#: pair that has to be handed the *same* coverage map, or the reported cues
#: describe a different plane from the one the recipe was built on.
_AUTO_BUILDERS = {
    "build_auto_recipe_for_run": "auto_recipe",
    "build_auto_analysis_for_run": "analyze_auto_inputs",
}


def _captured_auto_kwarg(monkeypatch, build, data_root, safe, rid, key):
    """Run one of the Auto builders and return the ``key`` *measurement* input it
    handed the engine (``None`` when it passed none)."""
    from webapp.routers import editor as editor_mod

    seen: dict = {}
    name = _AUTO_BUILDERS[build.__name__]
    real = getattr(editor_mod.presets_mod, name)

    def spy(*args, **kwargs):
        seen[key] = kwargs.get(key)
        return real(*args, **kwargs)

    monkeypatch.setattr(editor_mod.presets_mod, name, spy)
    project_dir, run = _run_and_dir(data_root, safe, rid)
    build(project_dir, run, None)
    return seen[key]


def _captured_coverage(monkeypatch, build, data_root, safe, rid):
    """Run one of the Auto builders and return the ``coverage`` it handed the
    engine (``None`` when it passed none)."""
    return _captured_auto_kwarg(monkeypatch, build, data_root, safe, rid,
                                "coverage")


def test_auto_measures_a_mosaic_on_its_frame_count_map(monkeypatch, client,
                                                       solved_library):
    """A mosaic's panel steps are removed by the ``background.level_coverage``
    pass Auto prepends, so the sky level that sets the stretch target has to be
    read with them out — which needs the run's own coverage map. It must be the
    honest **frame count** where the run wrote one, for the same reason the border
    trim reads that map: a weighted coverage value splits one panel across a band
    of values."""
    from webapp.routers.editor import build_auto_analysis_for_run, build_auto_recipe_for_run

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    counts = np.full((80, 100), 4.0, dtype="float32")
    counts[:, 50:] = 7.0
    _write_coverage(solved_library, safe, np.full((80, 100), 5.0, dtype="float32"))
    _write_frame_coverage(solved_library, safe, counts)

    for build in (build_auto_recipe_for_run, build_auto_analysis_for_run):
        cov = _captured_coverage(monkeypatch, build, solved_library, safe, rid)
        assert cov is not None, f"{build.__name__} measured no coverage at all"
        assert np.array_equal(cov, counts), (
            f"{build.__name__} measured the weighted map, not the frame count")


def test_auto_falls_back_to_the_weighted_map_without_a_frame_count_sibling(
        monkeypatch, client, solved_library):
    """Every run recorded before ``_framecov.fits`` existed still gets measured —
    on the map it has."""
    from webapp.routers.editor import build_auto_recipe_for_run

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    weighted = _ragged_border_coverage()
    _write_coverage(solved_library, safe, weighted)
    assert not (_output_dir(solved_library, safe) / "master_framecov.fits").exists()

    cov = _captured_coverage(monkeypatch, build_auto_recipe_for_run,
                             solved_library, safe, rid)
    assert cov is not None and np.array_equal(cov, weighted)


def test_auto_measures_a_single_field_exactly_as_it_always_did(monkeypatch, client,
                                                               solved_library):
    """Upgrade safety at the seam that decides it: a single-field run gets no
    ``background.level_coverage`` pass, so measuring its coverage steps *out*
    would describe a different picture from the one its stretch will see. It is
    never asked for a map — even when one is sitting there."""
    from webapp.routers.editor import build_auto_analysis_for_run, build_auto_recipe_for_run

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="single", h=80, w=100,
                    is_mosaic=False)
    _write_coverage(solved_library, safe, _ragged_border_coverage(),
                    basename="single")
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage(),
                          basename="single")

    for build in (build_auto_recipe_for_run, build_auto_analysis_for_run):
        assert _captured_coverage(monkeypatch, build, solved_library, safe,
                                  rid) is None, build.__name__


# --- Auto reads its noise on the *full-resolution* grid its bars were
#     calibrated on, however hard the proxy was strided ------------------------

def test_auto_hands_the_engine_the_strided_grain_correction(monkeypatch, client,
                                                            solved_library):
    """A canvas past ``PROXY_MAX_PX`` is measured on a **decimated** proxy, where
    the lag-1 noise estimator's "adjacent" pixels are ``step`` real pixels apart
    — so both builders have to pass the stride correction
    (``proxy.source_grain_ratio``) or Auto reads a σ that belongs to a different
    grid from its own bars. Pinned as plumbing: this fixture's noise is *white*,
    so the honest answer here is ≈1.0, and the engine suite measures what the
    factor is worth on correlated grain."""
    from webapp.routers.editor import build_auto_analysis_for_run, build_auto_recipe_for_run

    safe = client.get("/api/targets").json()[0]["safe_name"]
    # 2000 px on the long side ⇒ build_proxy strides by 2; narrow so the fixture
    # stays a few MB rather than a real mosaic.
    rid = _make_run(solved_library, safe, basename="tall", h=2000, w=200)

    for build in (build_auto_recipe_for_run, build_auto_analysis_for_run):
        ratio = _captured_auto_kwarg(monkeypatch, build, solved_library, safe,
                                     rid, "grain_ratio")
        assert ratio is not None, f"{build.__name__} applied no stride correction"
        assert 0.9 <= ratio <= 1.0, (build.__name__, ratio)


def test_auto_needs_no_grain_correction_on_an_undecimated_canvas(monkeypatch,
                                                                 client,
                                                                 solved_library):
    """Upgrade safety at the seam that decides it: a canvas small enough that
    ``build_proxy`` does not stride at all is already on the full-resolution
    grid, so the factor is exactly ``1.0`` and the master is never read. That is
    what keeps an ordinary single-field stack's one-click Auto byte-for-byte what
    it was on the owner's running install."""
    from webapp.routers.editor import build_auto_analysis_for_run, build_auto_recipe_for_run

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="small", h=80, w=100)

    from seestack.edit import proxy as proxy_mod

    def _no_window(*_a, **_k):  # pragma: no cover - fails if reached
        raise AssertionError("an undecimated canvas was read for a correction")

    monkeypatch.setattr(proxy_mod, "read_window_rgb", _no_window)
    for build in (build_auto_recipe_for_run, build_auto_analysis_for_run):
        assert _captured_auto_kwarg(monkeypatch, build, solved_library, safe,
                                    rid, "grain_ratio") == 1.0, build.__name__


def test_the_denoise_chip_reports_the_same_sigma_auto_used(monkeypatch, client,
                                                          solved_library):
    """The editor shows a measured σ in two places on one run — the one-click
    Auto's "what Auto did" cues and the "From your image" denoise chip — and both
    read it against the same full-resolution bar. Correcting one and not the
    other would print two different numbers for one picture."""
    from webapp.routers.editor import build_auto_analysis_for_run

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="tall2", h=2000, w=200)

    chip = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/denoise-suggestion").json()
    assert chip["noise_sigma"] is not None

    project_dir, run = _run_and_dir(solved_library, safe, rid)
    cues = build_auto_analysis_for_run(project_dir, run, None)
    # analyze_proxy reports on the half-MAD scale (``_SKY_HALF_MAD_SCALE``) and
    # over the trim-kept region, so the two are not the same number — but they
    # must be the same *measurement*, i.e. one fixed ratio apart.
    from seestack.edit.presets import _SKY_HALF_MAD_SCALE

    assert cues["sky_sigma"] == pytest.approx(
        chip["noise_sigma"] * _SKY_HALF_MAD_SCALE, rel=0.1), (cues, chip)


# ---- "an older version trimmed this picture too far" ------------------------
#
# The D1 border-trim bugs (v0.386–v0.399) are fixed, and every one of those fixes
# re-derives the *trim*. Nothing re-derives a crop that was already **saved** —
# so a mosaic Auto-edited on an affected build still shows the sliver, on every
# surface that replays its recipe, under a stored auto-note calling it right.
# That is the state the 2026-09-10 external audit reproduced in the shipped image
# (v0.277.0 wrote `geometry.crop {0.6228, 0.0341, 0.6896, 0.5463}` = 3.4 % of a
# 5089x2045 canvas). These pin the note that finally says so.

#: The exact rectangle the audit found in the owner's saved recipe.
_AUDIT_SLIVER = {"x0": 0.6228, "y0": 0.0341, "x1": 0.6896, "y1": 0.5463}


def _save_recipe(client, safe, rid, ops):
    r = client.put(f"/api/targets/{safe}/stack-runs/{rid}/editor/recipe",
                   json={"ops": ops})
    assert r.status_code == 200, r.text


def _crop_op(rect, enabled=True):
    return {"id": "geometry.crop", "enabled": enabled, "params": dict(rect)}


def test_crop_health_flags_the_audits_saved_sliver_on_a_mosaic(client, solved_library):
    """The regression this whole feature exists for.

    A mosaic whose coverage map says ~91 % of the canvas is well covered, carrying
    a saved crop that keeps 3.4 % of it. The picture the owner sees is the sliver;
    nothing anywhere said so."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())
    _save_recipe(client, safe, rid, [
        {"id": "tone.stretch", "enabled": True, "params": {}},
        _crop_op(_AUDIT_SLIVER),
    ])

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health").json()
    assert body["stale"] is True
    assert body["stored_keep_fraction"] == pytest.approx(0.034, abs=0.002)
    # What re-seeding buys back: the border rule's own answer, the same rect the
    # "Trim border" suggestion offers — so the two can never differ by a pixel.
    trim = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion").json()["crop"]
    assert body["suggested_crop"] == trim
    assert body["suggested_keep_fraction"] == pytest.approx(0.912, abs=0.01)


def test_a_crop_that_matches_the_border_rule_is_not_flagged(client, solved_library):
    """The picture a *fixed* build produces. Auto-edited on today's code, the
    saved crop is the border rule's own answer — the note must stay silent, or
    every correctly-trimmed mosaic on the owner's install starts nagging."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())
    trim = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion").json()["crop"]
    _save_recipe(client, safe, rid, [_crop_op(trim)])

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health").json()
    assert body["stale"] is False


def test_a_hand_crop_that_keeps_most_of_the_frame_is_not_flagged(client,
                                                                 solved_library):
    """The owner's own framing. Half the canvas is a crop someone chose, not a
    bug — and this note never rewrites a recipe, so it must not accuse one."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())
    _save_recipe(client, safe, rid,
                 [_crop_op({"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9})])

    assert client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health"
    ).json()["stale"] is False


def test_a_disabled_crop_is_not_what_the_viewer_is_looking_at(client, solved_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())
    _save_recipe(client, safe, rid, [_crop_op(_AUDIT_SLIVER, enabled=False)])

    assert client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health"
    ).json()["stale"] is False


def test_a_run_with_no_coverage_sibling_is_never_accused(client, solved_library):
    """Unmeasurable is not the same as wrong. A legacy run with no coverage map
    beside it cannot have its trim re-derived, so there is nothing to compare the
    saved crop against — and a note that fires on "I don't know" would fire on
    the oldest half of the owner's library."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _save_recipe(client, safe, rid, [_crop_op(_AUDIT_SLIVER)])

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health").json()
    assert body["stale"] is False
    assert body["suggested_keep_fraction"] is None


def test_a_picture_with_no_saved_recipe_answers_silently(client, solved_library):
    """The whole library on a healthy install, and the cheap path: no recipe
    means no crop means no coverage read at all."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe, _ragged_border_coverage())

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health").json()
    assert body == {"stale": False, "stored_keep_fraction": None,
                    "suggested_keep_fraction": None, "suggested_crop": None}


def test_a_run_the_rule_would_not_trim_is_left_alone(client, solved_library):
    """With uniform coverage the border rule proposes no trim, and this declines
    to judge — the same answer the editor's own note gives (``overTrimmedVerdict``
    returns null on a null suggestion, v0.416.0).

    A sliver saved on such a run does go unreported. That is the deliberate cost
    of one rule across three surfaces: the share a crop is weighed against is what
    the canvas *offers*, and with no measured proposal the only yardstick left is
    the whole frame — which a legitimately tight hand-crop is also a small share
    of. The case this feature exists for carries a proposal (92.4 % on the audit's
    own run), and a Dashboard that named pictures the editor then stayed silent
    about would be worse than this gap."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, h=80, w=100, is_mosaic=True)
    _write_frame_coverage(solved_library, safe,
                          np.full((80, 100), 5.0, dtype="float32"))
    _save_recipe(client, safe, rid, [_crop_op(_AUDIT_SLIVER)])
    assert client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/trim-suggestion"
    ).json()["crop"] is None, "the fixture must give the rule nothing to propose"

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/crop-health").json()
    assert body["stale"] is False
    assert body["suggested_keep_fraction"] is None


# ---- Adaptive Auto — the chips that cannot move *this* picture --------------

def test_the_run_scoped_profile_marks_the_chips_that_cannot_move_this_picture(
        client, solved_library):
    """The editor's chip row is served by the run-scoped preferences GET, and that
    GET now says which of the twelve chips Auto has no room to honour on *this*
    picture — so the row can dim them before they are tapped instead of answering
    the tap with "Thanks — Auto will lean that way for you" over a byte-identical
    re-render (``editor._run_inert_cue_hints``).

    Two of the three mechanisms are picture-independent and are asserted exactly
    here: highlight protection starts *off*, so "Core looks flat" has nothing to
    walk back from the very first tap; and the third mechanism — the measured value
    sitting at the end of its range — is checked against the run's own Auto recipe,
    which is the only honest reference for it.
    """
    import seestack.edit.presets as presets
    from seestack.edit import auto_prefs

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="inert")

    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences").json()
    inert = body["inert_cues"]
    assert set(inert) <= set(auto_prefs.known_cues()), (
        "a chip the row cannot render must never be reported")

    # (1) The one one-sided knob. "Hold back highlights" starts at 0 and
    # `_PARAM_MIN_STEP` floors the bias there, so "Core looks flat" is dead until
    # something has asked for the cores to be held back.
    assert "core_flat" in inert
    assert inert["core_flat"].startswith("Auto is already leaving the bright cores")
    assert inert["core_flat"].endswith(
        "Tapping still teaches Auto for your other pictures.")

    # (2) The measured limit, read off the run's own Auto recipe rather than off
    # the same helper that produced the report. Auto only emits a sharpen above
    # 0.05, and one step down is 0.10 — so a recipe with *no* sharpen op has a
    # sharpen Auto has already measured to the floor, and "Over-sharpened" cannot
    # take it lower whatever the owner taps. Same argument for the denoise at its
    # cap: "Too noisy" has nothing left to add.
    ops = client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
    by_id = {o["id"]: o["params"] for o in ops}
    assert "detail.sharpen" not in by_id, (
        "this fixture's noisy stack is the one that pins the measured mechanism; "
        "if Auto now sharpens it, pick a noisier run")
    assert "over_sharpened" in inert
    assert by_id["detail.denoise"]["strength"] >= presets._AUTO_DENOISE_MAX
    assert "too_noisy" in inert

    # (3) And it is a *discriminating* report, not a blanket one: Auto clamps its
    # measured stretch target to 0.14–0.24 inside a 0.10–0.30 range, so the
    # brightness pair always has a step of room in both directions.
    assert "too_dark" not in inert and "too_bright" not in inert

    # The library-wide GET has no picture to answer about, and the feedback POST
    # deliberately measures nothing (that is this feature's whole cost argument),
    # so both stay byte-for-byte what an older frontend already gets.
    assert client.get("/api/editor/auto-preferences").json()["inert_cues"] == {}
    tapped = client.post("/api/editor/auto-preferences/feedback",
                         json={"cue": "too_dark", "safe": safe, "run_id": rid})
    assert tapped.json()["inert_cues"] == {}


def test_the_note_does_not_claim_a_taste_this_picture_has_no_room_for(
        client, solved_library):
    """The chips row marks the taps Auto has no room for, and the tap that lands on
    one says so — and then the "why Auto shifted" note **one line underneath** said
    *"Auto is running with more noise reduction for you"* about the very same
    parameter. The note is a claim about the taste in force now, so
    ``presets.inert_bias_params`` is asked about the stored bias rather than about
    the next tap (``editor._run_inert_bias_params``).

    This fixture's stack is noisy enough that Auto's denoise is already pinned at
    ``_AUTO_DENOISE_MAX``, which is the owner's shape mirrored — on his deep clean
    mosaic it is "with less smoothing" that has nowhere to go.
    """
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="notelimit")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"

    # Taught library-wide (no run context), so the taste applies to every target and
    # the two GETs below differ only in whether they have a picture to measure.
    for _ in range(3):
        client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_noisy"})

    body = client.get(url).json()
    assert "too_noisy" in body["inert_cues"]  # the row already marks the chip
    note = body["note"]
    assert "is running with more noise reduction" not in note
    assert note == (
        "Auto would run with more noise reduction for you, based on your recent "
        "feedback, but it is already at its limit there on this picture — your "
        "other pictures will still get it.")
    # Nothing is dropped: the taste is stored and library-wide, and the note is the
    # only place the editor's Reset link lives.
    assert body["biases"]["denoise"] == 3
    assert body["neutral"] is False

    # The library-wide GET has no picture to ask about, so it keeps the plain
    # claim — which is the right sentence there, and byte-for-byte today's.
    assert client.get("/api/editor/auto-preferences").json()["note"] == (
        "Auto is running with more noise reduction for you, based on your recent "
        "feedback.")
    # So does the feedback POST, which deliberately measures nothing (this
    # feature's whole cost argument); the run-scoped read the chips row re-fetches
    # after every tap is what narrows it again, one request later.
    tapped = client.post("/api/editor/auto-preferences/feedback",
                         json={"cue": "too_noisy", "safe": safe, "run_id": rid})
    assert tapped.json()["note"].startswith("Auto is running with more noise")


def test_a_taste_this_picture_can_show_is_still_claimed_in_full(
        client, solved_library):
    """The control, on the same run: a brightness taste moves Auto's stretch here,
    so the run-scoped note is byte-for-byte the sentence it has always been. The fix
    narrows the note; it does not hedge it."""
    from seestack.edit import auto_prefs as auto_prefs_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="notelive")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"

    for _ in range(3):
        client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_dark"})
    body = client.get(url).json()
    assert body["note"] == ("Auto is running a bit brighter for you, based on your "
                            "recent feedback.")
    # And the two predicates really are different questions about the same
    # parameter, which is why the note needed its own: three taps have the *cue* at
    # its cap, so the chip is marked — while the taste those taps built is in full
    # force on this picture, so the note claims it.
    assert "too_dark" in body["inert_cues"]
    assert body["biases"]["brightness"] == auto_prefs_mod.MAX_STEPS

    # And mixed — the shape the owner will actually meet — keeps both halves, the
    # live one as a claim and the stalled one as a clause.
    for _ in range(3):
        client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_noisy"})
    assert client.get(url).json()["note"] == (
        "Auto is running a bit brighter for you, based on your recent feedback. It "
        "would also run with more noise reduction, but it is already at its limit "
        "there on this picture — your other pictures will still get it.")


def test_a_saturated_taste_dims_its_own_chip_on_the_next_load(
        client, solved_library):
    """The store-side limit, reported *before* the fourth tap rather than after it.
    ``_feedback_limit_note`` already answers the tap that found the cap; this is the
    same fact in the place that can stop the owner reaching for it again."""
    from seestack.edit import auto_prefs

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="saturated")
    url = f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences"

    assert "too_green" not in client.get(url).json()["inert_cues"]
    for _ in range(auto_prefs.MAX_STEPS):
        client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_green", "safe": safe, "run_id": rid})
    body = client.get(url).json()
    assert "too_green" in body["inert_cues"]
    assert "as much green as it will" in body["inert_cues"]["too_green"]
    # ...and its walk-back is alive, which is what makes the pair usable.
    assert "too_magenta" not in body["inert_cues"]


def test_an_unreadable_proxy_leaves_the_chip_row_exactly_as_it_was(
        client, solved_library, monkeypatch):
    """The marking is advisory. If the measurement fails the response is the one
    every older frontend already handles — no marks, no 500 — because a hint must
    never cost the owner the editor."""
    import webapp.routers.editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="brokenproxy")

    def boom(*a, **kw):
        raise OSError("proxy gone")

    monkeypatch.setattr(editor_mod, "_measured_region_for_run", boom)
    r = client.get(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences")
    assert r.status_code == 200
    body = r.json()
    assert body["inert_cues"] == {}
    assert body["neutral"] is True and body["biases"] == {}


def test_a_failed_knob_measurement_does_not_also_cost_the_archetype(
        client, solved_library, monkeypatch, uncatalogued_target):
    """The two answers this GET resolves are not equally important. The archetype
    decides *which bucket* the owner's taste is read from, so dropping it would
    fall the "why Auto shifted" note back to the global taste — the v0.492.50
    symptom. Losing the marks costs a hint. So the measurement that only feeds the
    marks must fail on its own."""
    import seestack.edit.presets as presets
    import webapp.routers.editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _make_run(solved_library, safe, basename="knobsboom")

    monkeypatch.setattr(presets, "classify_target",
                        lambda rgb, cov=None, **kw: {"cls": "galaxy"})
    client.post("/api/editor/auto-preferences/feedback",
                json={"cue": "too_dark", "safe": safe, "run_id": rid})

    def boom(*a, **kw):
        raise ValueError("cannot measure")

    monkeypatch.setattr(editor_mod.presets_mod, "measured_auto_knobs", boom)
    body = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences").json()
    assert body["inert_cues"] == {}
    # The galaxy-scoped taste is still the one reported.
    assert body["biases"]["brightness"] == 1
    assert "for your galaxies" in (body["note"] or "")


# --- the catalogue veto: a pixel archetype the catalogue contradicts ----------
#
# The shared library's target sits at the Orion Nebula's coordinates, so the
# bundled catalogue calls it a nebula. A star-only field planted there is what a
# small galaxy on the owner's S30 field looks like to the pixel classifier (see
# ``tests/test_target_classify.py``): a confident "star cluster" that the
# catalogue knows is wrong. Every side of the archetype has to treat it as unsure.

def _star_only_run(data_root, safe, basename):
    rid = _make_run(data_root, safe, basename=basename, h=200, w=200)
    rng = np.random.default_rng(11)
    h, w = 200, 200
    yy, xx = np.mgrid[0:h, 0:w]
    lum = np.full((h, w), 0.02, np.float32)
    for _ in range(180):
        cy, cx = rng.uniform(3, h - 3), rng.uniform(3, w - 3)
        lum += 0.8 * rng.uniform(0.5, 1.0) * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / 2.0)
    lum += rng.normal(0, 0.004, (h, w)).astype("float32")
    _overwrite_fits(data_root, safe, np.stack([lum, lum, lum]), basename=basename)
    return rid


def test_the_catalogue_names_the_fixture_target_a_nebula(client, solved_library):
    """The premise of the tests below, checked rather than assumed."""
    from webapp.routers.editor import target_catalog_family

    safe = client.get("/api/targets").json()[0]["safe_name"]
    lib = Library.open_or_create(solved_library / "library")
    try:
        assert target_catalog_family(lib.find_target(safe)) == "nebula"
    finally:
        lib.close()
    assert target_catalog_family(None) is None


def test_catalogue_veto_no_star_cluster_chip_on_a_catalogued_nebula(
        client, solved_library):
    """The chip: "Star cluster — try this preset?" on the Orion Nebula is the
    symptom; the honest answer is no suggestion (Auto stays the default)."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _star_only_run(solved_library, safe, "veto_chip")
    body = client.post(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/preset-suggestion").json()
    assert body == {"preset_id": None, "label": None, "reason": None,
                    "confidence": 0.0}


def test_catalogue_veto_a_tap_is_not_filed_under_star_clusters_and_still_works(
        client, solved_library):
    """The bucket: a "too dark" tap on the Orion Nebula used to be filed under
    *cluster* ("Auto is running a bit brighter for your star clusters") — where
    it would brighten M13 next. Vetoed, it lands in the global taste, the note
    stops naming star clusters, and Auto (the read side) still moves with it."""
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _star_only_run(solved_library, safe, "veto_tap")

    before = _auto_target_bg(client, safe, rid)
    r = client.post("/api/editor/auto-preferences/feedback",
                    json={"cue": "too_dark", "safe": safe, "run_id": rid})
    assert r.status_code == 200, r.text
    assert "star cluster" not in (r.json()["note"] or "")

    lib = Library.open_or_create(solved_library / "library")
    try:
        stored = json.loads(lib.get_meta(editor_mod_key()) or "{}")
    finally:
        lib.close()
    assert "cluster" not in (stored.get("by_type") or {})
    assert stored["biases"].get("brightness") == 1

    view = client.get(
        f"/api/targets/{safe}/stack-runs/{rid}/editor/auto-preferences").json()
    assert "star cluster" not in (view["note"] or "")
    assert _auto_target_bg(client, safe, rid) > before


def editor_mod_key() -> str:
    from webapp.routers.editor import AUTO_PREFERENCES_META_KEY

    return AUTO_PREFERENCES_META_KEY


def test_catalogue_veto_auto_reads_no_cluster_taste_on_a_catalogued_nebula(
        client, solved_library):
    """The read side on its own: a taste learned on real star clusters must not
    reach a catalogued nebula the pixels mistook for one."""
    from seestack.edit import auto_prefs

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _star_only_run(solved_library, safe, "veto_read")
    neutral = _auto_target_bg(client, safe, rid)

    lib = Library.open_or_create(solved_library / "library")
    try:
        lib.set_meta(editor_mod_key(), json.dumps(
            auto_prefs.record_feedback({}, "too_dark", object_type="cluster")))
    finally:
        lib.close()
    assert _auto_target_bg(client, safe, rid) == neutral


def test_catalogue_veto_reaches_the_unattended_auto_edit(
        client, solved_library, monkeypatch):
    """"Process target"'s auto-edit builds the same recipe the editor's Auto
    does, so it must read the same taste bucket — the target's catalogue family
    goes with it."""
    from webapp import pipeline
    from webapp.routers import editor as editor_mod

    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _star_only_run(solved_library, safe, "veto_pipeline")
    seen: list = []
    real = editor_mod.build_auto_recipe_for_run

    def spy(*a, **kw):
        seen.append(kw.get("catalog_family"))
        return real(*a, **kw)

    monkeypatch.setattr(editor_mod, "build_auto_recipe_for_run", spy)
    lib = Library.open_or_create(solved_library / "library")
    try:
        assert pipeline._auto_edit_process_run(lib, safe, rid) is not None
    finally:
        lib.close()
    assert seen == ["nebula"]
