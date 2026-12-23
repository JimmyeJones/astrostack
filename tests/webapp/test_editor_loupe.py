"""«Check it at full size»: one window of the picture rendered at 1:1.

The live preview is a ≤1500 px strided decimation of what may be a 150 MP mosaic,
and four editor controls carry an advisory about it — deconvolution understates,
sharpening understates, star reduction differs, hot-pixel removal is skipped.
Each is honest, and each leaves a beginner with a slider they cannot set by eye.
This endpoint is the answer instead of the apology: one modest full-resolution
window, through the same recipe.

What makes it honest rather than a second lie is the two channels underneath it.
The ops that measure the **whole image** get the fits the whole-image render made
(``EditContext.fit``, v0.328.2); the three ``background.*`` passes, which fit a
sky *model*, have the field they subtracted replayed onto the window rather than
re-fitted there (``replay_field``, v0.328.6). The decisive test here is therefore
not "does it return a PNG" but **does the window agree with the preview where the
two show the same source pixels** — with its control, that a window re-rendered
without those channels does not.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from PIL import Image

from seestack.io.library import Library
from seestack.io.project import StackRunRow

# Big enough that the proxy is genuinely decimated (a canvas past PROXY_MAX_PX,
# 1920, is strided down to 1500 px on its long side, so this
# strides by 2) — the whole point of the feature is the gap between the two, and a
# fixture that fits in the proxy cannot exhibit it at all.
BIG_W, BIG_H = 2000, 900
STEP = 2


def _make_run(data_root: Path, safe: str, *, basename: str, w: int, h: int) -> int:
    """A stack run whose FITS carries an asymmetric sky gradient and stars.

    The gradient matters: it is what the background pass fits, and a flat sky
    would be fitted identically on any window, so the replay would have nothing to
    do and the parity test below would pass for the wrong reason.
    """
    rng = np.random.default_rng(7)
    yy, xx = np.mgrid[0:h, 0:w]
    ny, nx = yy / (h - 1), xx / (w - 1)
    sky = 0.02 + 0.05 * nx + 0.03 * ny + 0.02 * (nx - 0.5) ** 2

    stars = np.zeros((h, w), dtype=np.float32)
    ys = rng.integers(8, h - 8, 400)
    xs = rng.integers(8, w - 8, 400)
    stars[ys, xs] = 10 ** rng.uniform(-1.2, -0.2, 400)

    cube = np.empty((3, h, w), dtype=np.float32)
    for c, tint in enumerate((1.15, 1.0, 0.85)):
        cube[c] = (sky * tint + stars
                   + rng.normal(0.0, 0.0012, size=(h, w))).astype(np.float32)

    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            outdir = Path(proj.project_dir) / "output"
            outdir.mkdir(parents=True, exist_ok=True)
            fp = outdir / f"{basename}.fits"
            fits.writeto(fp, cube, overwrite=True)
            return proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc="2026-05-02T00:00:00Z",
                output_basename=basename, fits_path=str(fp), tiff_path=None,
                preview_path=None, n_frames_used=12, canvas_h=h, canvas_w=w,
                coverage_min=12, coverage_max=12, options_json="{}",
            ))
        finally:
            proj.close()
    finally:
        lib.close()


def _enc(ops: list[dict]) -> str:
    return base64.urlsafe_b64encode(
        json.dumps({"version": 1, "ops": ops}).encode()).decode()


#: Background + tone only, on purpose. A *spatial* op (sharpen, denoise) reaches
#: across the window's edge and legitimately differs there — a separate question,
#: and the one the loupe exists to let a person judge by eye rather than by test.
FLAT_RECIPE = [
    {"uid": "bg", "id": "background.final_gradient", "enabled": True,
     "params": {"mode": "per_channel", "box_size": 128}},
    {"uid": "st", "id": "tone.stretch", "enabled": True,
     "params": {"mode": "stf", "target_bg": 0.2}},
    {"uid": "lv", "id": "tone.levels", "enabled": True,
     "params": {"black": 0.0, "white": 1.0, "gamma": 1.1}},
]


def _png(resp) -> np.ndarray:
    return np.asarray(Image.open(io.BytesIO(resp.content)).convert("RGB"),
                      dtype=np.int16)


def _big(client, built_library, basename="big"):
    return _make_run(built_library, "M_42", basename=basename, w=BIG_W, h=BIG_H)


# --- when it is offered at all ------------------------------------------------

def test_it_is_offered_where_the_preview_is_decimated(client, built_library):
    run_id = _big(client, built_library)
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                   params={"recipe": _enc(FLAT_RECIPE)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is True
    assert body["reason"] is None
    assert body["proxy_scale"] == STEP
    assert (body["canvas_width"], body["canvas_height"]) == (BIG_W, BIG_H)


def test_it_is_not_offered_when_the_preview_already_shows_every_pixel(
        client, built_library):
    """A small stack's proxy *is* the picture, so there is nothing to check — and
    saying so is better than a control that returns the image you already see."""
    run_id = _make_run(built_library, "M_42", basename="small", w=200, h=140)
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                   params={"recipe": _enc(FLAT_RECIPE)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is False
    assert "every pixel" in body["reason"]


def test_a_rotated_picture_is_declined_rather_than_guessed_at(client, built_library):
    """Where the user clicked is not answerable once the render isn't a crop of
    the canvas, so both the offer and the render refuse — in plain language."""
    run_id = _big(client, built_library, basename="rot")
    rotated = _enc([{"uid": "ro", "id": "geometry.rotate", "enabled": True,
                     "params": {"angle": 5.0}}, *FLAT_RECIPE])

    info = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                      params={"recipe": rotated}).json()
    assert info["available"] is False
    assert "rotated" in info["reason"]

    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": rotated})
    assert r.status_code == 409
    assert "rotated" in r.json()["detail"]


def test_a_crop_before_the_background_pass_is_declined(client, built_library):
    """The replayed sky field remembers where it was measured; a crop upstream of
    the pass moves that origin and the field would land in the wrong place. Auto
    puts its crop last, so this only fires on a hand-reordered recipe."""
    run_id = _big(client, built_library, basename="cropfirst")
    bad = _enc([{"uid": "cr", "id": "geometry.crop", "enabled": True,
                 "params": {"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9}},
                *FLAT_RECIPE])
    info = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                      params={"recipe": bad}).json()
    assert info["available"] is False
    assert "background" in info["reason"]
    assert client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                      params={"recipe": bad}).status_code == 409


def test_a_crop_after_the_background_pass_is_fine(client, built_library):
    """…and the ordinary shape — Auto's own — is not refused."""
    run_id = _big(client, built_library, basename="cropafter")
    ok = _enc([*FLAT_RECIPE,
               {"uid": "cr", "id": "geometry.crop", "enabled": True,
                "params": {"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9}}])
    info = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                      params={"recipe": ok}).json()
    assert info["available"] is True


_SHARPEN = {"uid": "sh", "id": "detail.sharpen", "enabled": True,
            "params": {"amount": 0.6, "radius": 3.0}}
_HALF = {"uid": "rz", "id": "geometry.resize", "enabled": True,
         "params": {"scale": 0.5}}


def test_a_resize_ahead_of_the_sharpen_is_declined(client, built_library):
    """The window renders at 1:1 with geometry off, but the export runs the
    sharpen on the *resized* grid — radius 3 at scale 0.5 is 6 native px there —
    so the check would vouch for sharpening the export does not apply. This is
    the order the Add menu used to build (a Resize spliced in straight after the
    stretch, ahead of Auto's sharpen)."""
    run_id = _big(client, built_library, basename="resizefirst")
    bad = _enc([*FLAT_RECIPE, _HALF, _SHARPEN])
    info = _info(client, run_id, bad)
    assert info["available"] is False
    assert info["fixable"] is True
    assert "Resize" in info["reason"]
    assert client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                      params={"recipe": bad}).status_code == 409


def test_a_resize_at_the_end_is_fine(client, built_library):
    """…and with the Resize last — where the Add menu now puts it — nothing runs
    on the resized grid, so the 1:1 window is the export's own pixels."""
    run_id = _big(client, built_library, basename="resizelast")
    info = _info(client, run_id, _enc([*FLAT_RECIPE, _SHARPEN, _HALF]))
    assert info["reason"] is None
    assert info["available"] is True


@pytest.mark.parametrize("geom", [
    {"uid": "cr", "id": "geometry.crop", "enabled": True, "params": {}},
    {"uid": "cr", "id": "geometry.crop", "enabled": True,
     "params": {"x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}},
    {"uid": "ro", "id": "geometry.rotate", "enabled": True, "params": {}},
    {"uid": "ro", "id": "geometry.rotate", "enabled": True,
     "params": {"angle": 0.0}},
    {"uid": "rz", "id": "geometry.resize", "enabled": True, "params": {}},
    {"uid": "rz", "id": "geometry.resize", "enabled": True,
     "params": {"scale": 1.0}},
], ids=["crop-empty", "crop-full", "rotate-empty", "rotate-zero",
        "resize-empty", "resize-one"])
def test_a_geometry_op_at_its_defaults_does_not_refuse_the_check(
        client, built_library, geom):
    """A Crop, Rotate or Resize fresh from the Add menu reshapes nothing.

    All three default to a no-op — a whole-frame rectangle, 0°, scale 1.0 — and
    the ops themselves return the image untouched, so the replayed sky field
    lands exactly where it was measured and the window is answerable. Refusing
    here told the reader *"this recipe crops or resizes before its background
    pass… move the crop after the background steps"* about a recipe that does
    neither, and took the priority-1 "check it at full size" control away on the
    decimated canvas that is the only place it is ever offered.
    """
    run_id = _big(client, built_library, basename="noopgeom")
    rec = _enc([geom, *FLAT_RECIPE])
    info = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                      params={"recipe": rec}).json()
    assert info["reason"] is None
    assert info["available"] is True
    # …and the window itself renders rather than 409ing.
    assert client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                      params={"recipe": rec}).status_code == 200


def test_a_refusal_the_user_can_undo_is_marked_apart_from_one_they_cannot(
        client, built_library):
    """``fixable`` separates "move this op and it comes back" from "there is
    nothing here to check", so the editor can explain the first without putting a
    line on every small stack."""
    big = _big(client, built_library, basename="fixable")
    rotated = _enc([{"uid": "ro", "id": "geometry.rotate", "enabled": True,
                     "params": {"angle": 5.0}}, *FLAT_RECIPE])
    crop_first = _enc([{"uid": "cr", "id": "geometry.crop", "enabled": True,
                        "params": {"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9}},
                       *FLAT_RECIPE])

    def info(run_id: int, recipe: str) -> dict:
        return client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                          params={"recipe": recipe}).json()

    # Both geometry refusals: the reader can move an op and get the check back.
    for recipe in (rotated, crop_first):
        body = info(big, recipe)
        assert body["available"] is False
        assert body["fixable"] is True

    # The refusal nothing can be done about stays silent.
    assert info(big, _enc(FLAT_RECIPE))["fixable"] is False
    small = _make_run(built_library, "M_42", basename="fixsmall", w=200, h=140)
    body = info(small, _enc(FLAT_RECIPE))
    assert body["available"] is False
    assert body["fixable"] is False


# --- the one thing it cannot vouch for ---------------------------------------

def _info(client, run_id: int, recipe: str) -> dict:
    return client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                      params={"recipe": recipe}).json()


def test_it_names_the_ops_whose_strength_the_window_re_measures(
        client, built_library):
    """The loupe's honesty rests on every op being handed the *whole* picture's
    measurements, and three take one by a route ``EditContext.fit`` cannot reach —
    they re-measure the 512 px crop, so the strength shown there is not the
    export's. The control says which ones, from each op's own
    ``OpSpec.window_unfaithful``; a recipe with none of them stays silent."""
    run_id = _big(client, built_library, basename="unvouched")

    quiet = _info(client, run_id, _enc(FLAT_RECIPE))
    assert quiet["available"] is True
    assert quiet["unvouched_ops"] == []

    noisy = _info(client, run_id, _enc([
        {"uid": "dn", "id": "detail.denoise", "enabled": True,
         "params": {"method": "wavelet", "strength": 0.6}},
        {"uid": "sh", "id": "detail.sharpen", "enabled": True,
         "params": {"amount": 1.0, "radius": 2.0}},
        *FLAT_RECIPE]))
    # Sharpening is window-faithful and must not be named: an advisory that
    # over-claims is the thing this control was built to stop being.
    assert noisy["unvouched_ops"] == ["Noise reduction"]


def test_the_ops_the_preview_sends_here_are_named_here(client, built_library):
    """Why the field is worth having, and what shrinking the list looks like.

    Three of the four "the preview isn't the export" advisories — hot-pixel
    removal skipped, deconvolution understates, bilateral denoise previews weaker
    — send the reader to this control *at the threshold they set*. Two of those
    three are still ops the window re-measures, so the two answers have to arrive
    together: the histogram's advisory, and this list.

    **Deconvolution is the third, and since v0.493.9 it is deliberately absent
    from the list while its advisory still speaks** — ``_deconvolve`` now carries
    its percentile span through ``EditContext.fit``, which was its only
    whole-array measurement, so the window renders the picture's own pixels and
    the advisory that sends the reader here can finally be answered here. The
    recipe below fires that advisory *and* asserts the silence, because a control
    that kept apologising for an op it had been fixed for would be the same defect
    this field exists about, pointing the other way.
    """
    run_id = _big(client, built_library, basename="bothends")
    recipe = _enc([
        {"uid": "hp", "id": "detail.hot_pixels", "enabled": True,
         "params": {"sigma": 4.0}},
        # 0.5 px is what `deconv_understates_on_proxy` fires on at this
        # fixture's stride of 2: the advisory and the list have to be read
        # together, so the recipe has to make the advisory actually speak.
        {"uid": "dc", "id": "detail.deconvolve", "enabled": True,
         "params": {"iterations": 8, "psf_sigma": 0.5}},
        *FLAT_RECIPE])

    hist = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/histogram",
                      params={"recipe": recipe})
    assert hist.status_code == 200, hist.text
    body = hist.json()
    assert body["hot_pixels_preview_skipped"] is True
    assert body["deconv_preview_understates"] is True

    info = _info(client, run_id, recipe)
    assert info["available"] is True
    assert info["unvouched_ops"] == ["Hot-pixel removal"]


def test_a_disabled_op_is_not_named_and_a_repeated_one_is_named_once(
        client, built_library):
    """A disabled op applies nothing, so warning about it would be noise; and the
    Add menu has no duplicate guard, so a recipe can carry one op twice — a name
    said twice in one sentence reads like a mistake rather than like two ops."""
    run_id = _big(client, built_library, basename="dedupe")

    off = _info(client, run_id, _enc([
        {"uid": "dn", "id": "detail.denoise", "enabled": False,
         "params": {"method": "bilateral", "strength": 0.9}}, *FLAT_RECIPE]))
    assert off["unvouched_ops"] == []

    twice = _info(client, run_id, _enc([
        {"uid": "d1", "id": "detail.denoise", "enabled": True,
         "params": {"method": "wavelet", "strength": 0.3}},
        {"uid": "d2", "id": "detail.denoise", "enabled": True,
         "params": {"method": "tv", "strength": 0.7}}, *FLAT_RECIPE]))
    assert twice["unvouched_ops"] == ["Noise reduction"]


def test_every_named_op_is_one_the_registry_declares(client, built_library):
    """The labels are the registry's own, not a copy: the editor builds a sentence
    naming controls, and a sentence naming a control by a name the control does
    not have is worse than no sentence. (The *membership* claim is measured op by
    op in ``tests/test_edit_window_fidelity.py``; this is the wiring.)"""
    from seestack.edit.registry import all_specs

    declared = {s.label for s in all_specs() if s.window_unfaithful}
    assert declared, "no op declares window_unfaithful — the field has gone"

    run_id = _big(client, built_library, basename="alldeclared")
    ops = [{"uid": f"u{i}", "id": s.id, "enabled": True, "params": {}}
           for i, s in enumerate(all_specs()) if s.window_unfaithful]
    info = _info(client, run_id, _enc([*ops, *FLAT_RECIPE]))
    assert set(info["unvouched_ops"]) == declared
    assert len(info["unvouched_ops"]) == len(declared)


def test_the_advisories_it_answers_keep_speaking_through_a_geometry_refusal(
        client, built_library):
    """Why ``fixable`` is worth a field: the four "the preview isn't the export"
    advisories are gated on the *proxy*, not on the geometry — so a rotation
    leaves the reader told to judge sharpening at full size with no way to."""
    run_id = _big(client, built_library, basename="cofire")
    ops = [{"uid": "ro", "id": "geometry.rotate", "enabled": True,
            "params": {"angle": 5.0}},
           {"uid": "sh", "id": "detail.sharpen", "enabled": True,
            "params": {"radius": 1.0, "amount": 0.5}},
           {"uid": "hp", "id": "detail.hot_pixels", "enabled": True, "params": {}},
           *FLAT_RECIPE]
    recipe = _enc(ops)

    hist = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/histogram",
                      params={"recipe": recipe})
    assert hist.status_code == 200, hist.text
    body = hist.json()
    assert body["sharpen_preview_understates"] is True
    assert body["hot_pixels_preview_skipped"] is True

    info = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe-info",
                      params={"recipe": recipe}).json()
    assert info["available"] is False
    # …so the sentence that names the op to move is the only thing standing
    # between the reader and advice they cannot act on.
    assert info["fixable"] is True
    assert "rotation" in info["reason"]


# --- where it looks -----------------------------------------------------------

def _window(resp) -> dict:
    return json.loads(resp.headers["X-Loupe-Window"])


def test_it_returns_a_full_resolution_window_of_the_place_that_was_clicked(
        client, built_library):
    run_id = _big(client, built_library, basename="where")
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": _enc(FLAT_RECIPE), "fx": 0.25, "fy": 0.75,
                           "size": 256})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert _png(r).shape == (256, 256, 3)

    win = _window(r)
    assert (win["width"], win["height"]) == (256, 256)
    # Centred on the click, to within the rounding of a half-pixel.
    assert abs(win["x"] + 128 - 0.25 * BIG_W) <= 1
    assert abs(win["y"] + 128 - 0.75 * BIG_H) <= 1
    assert win["canvas_width"] == BIG_W


def test_a_window_at_the_very_edge_stays_inside_the_canvas(client, built_library):
    run_id = _big(client, built_library, basename="edge")
    for fx, fy in ((0.0, 0.0), (1.0, 1.0), (-3.0, 9.0)):
        r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                       params={"recipe": _enc(FLAT_RECIPE), "fx": fx, "fy": fy,
                               "size": 256})
        assert r.status_code == 200, r.text
        win = _window(r)
        assert 0 <= win["x"] <= BIG_W - win["width"]
        assert 0 <= win["y"] <= BIG_H - win["height"]
        assert _png(r).shape == (256, 256, 3)


def test_the_click_is_read_through_the_recipes_own_crop(client, built_library):
    """The browser can only report a fraction of what it is *showing*, and a
    trailing crop means that is a fraction of the crop, not of the canvas. The
    centre of a cropped preview is the centre of the crop."""
    run_id = _big(client, built_library, basename="mapped")
    cropped = _enc([*FLAT_RECIPE,
                    {"uid": "cr", "id": "geometry.crop", "enabled": True,
                     "params": {"x0": 0.6, "y0": 0.0, "x1": 1.0, "y1": 0.4}}])
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": cropped, "fx": 0.5, "fy": 0.5, "size": 256})
    assert r.status_code == 200, r.text
    win = _window(r)
    # The crop's own centre is 0.8 across and 0.2 down the canvas — not 0.5/0.5.
    assert abs(win["x"] + 128 - 0.8 * BIG_W) <= 1
    assert abs(win["y"] + 128 - 0.2 * BIG_H) <= 1


def test_the_window_is_also_reported_where_the_preview_would_draw_it(
        client, built_library):
    """The marker's own coordinate system. ``x``/``y`` are full-canvas pixels,
    which is the right frame for "which part of my picture is this?" and the
    wrong one for a rectangle drawn on the preview — with no crop the two agree,
    which is exactly why the disagreement went unnoticed."""
    run_id = _big(client, built_library, basename="onpreview")
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": _enc(FLAT_RECIPE), "fx": 0.25, "fy": 0.75,
                           "size": 256})
    assert r.status_code == 200, r.text
    win = _window(r)
    assert win["preview_width"] == round(256 / BIG_W, 6)
    assert win["preview_height"] == round(256 / BIG_H, 6)
    # Centred on the click, in the preview's own fractions.
    assert abs(win["preview_x"] + win["preview_width"] / 2 - 0.25) < 0.002
    assert abs(win["preview_y"] + win["preview_height"] / 2 - 0.75) < 0.002


def test_the_preview_rectangle_is_measured_against_the_crop_not_the_canvas(
        client, built_library):
    """With a crop the two frames genuinely differ, and this is the pair of
    numbers that cannot be derived in the browser without a second copy of the
    mapping. A click at the centre of a preview cropped to the last 40 % of the
    width is 0.8 across the *canvas* and still 0.5 across the *preview*."""
    run_id = _big(client, built_library, basename="onpreviewcrop")
    cropped = _enc([*FLAT_RECIPE,
                    {"uid": "cr", "id": "geometry.crop", "enabled": True,
                     "params": {"x0": 0.6, "y0": 0.0, "x1": 1.0, "y1": 0.4}}])
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": cropped, "fx": 0.5, "fy": 0.5, "size": 256})
    assert r.status_code == 200, r.text
    win = _window(r)
    # Canvas-frame: 0.8 across. Preview-frame: still the middle.
    assert abs(win["x"] + 128 - 0.8 * BIG_W) <= 1
    assert abs(win["preview_x"] + win["preview_width"] / 2 - 0.5) < 0.005
    assert abs(win["preview_y"] + win["preview_height"] / 2 - 0.5) < 0.005
    # …and the window is a bigger share of a cropped preview than of the canvas.
    assert win["preview_width"] > win["width"] / BIG_W


def test_a_window_clamped_past_a_crops_edge_says_so_rather_than_sliding_inward(
        client, built_library):
    """The window is clamped inside the **canvas**, not inside the crop, so at the
    edge of a crop that touches the canvas edge it genuinely hangs over the side.
    Reporting a fraction outside 0..1 lets the caller draw it clipped, which is
    the truth; clamping here would draw it somewhere it is not."""
    run_id = _big(client, built_library, basename="onpreviewedge")
    # A crop flush against the right/bottom edge, narrower than the 256 px window.
    cropped = _enc([*FLAT_RECIPE,
                    {"uid": "cr", "id": "geometry.crop", "enabled": True,
                     "params": {"x0": 0.95, "y0": 0.95, "x1": 1.0, "y1": 1.0}}])
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": cropped, "fx": 1.0, "fy": 1.0, "size": 256})
    assert r.status_code == 200, r.text
    win = _window(r)
    assert win["preview_x"] < 0 and win["preview_width"] > 1
    # The canvas-frame answer is still correct and still inside the canvas.
    assert 0 <= win["x"] <= BIG_W - win["width"]


# --- the point of it: the window is the same picture --------------------------

def _overlap(preview: np.ndarray, loupe: np.ndarray, win: dict):
    """The preview pixels the window covers, beside the loupe pixels that are the
    very same source samples. The proxy is a strided decimation, so proxy pixel
    ``(i, j)`` *is* full pixel ``(i·step, j·step)`` — no interpolation involved on
    either side of this comparison."""
    y0, x0, h, w = win["y"], win["x"], win["height"], win["width"]
    i0, j0 = -(-y0 // STEP), -(-x0 // STEP)
    i1, j1 = (y0 + h - 1) // STEP + 1, (x0 + w - 1) // STEP + 1
    a = preview[i0:i1, j0:j1]
    b = loupe[i0 * STEP - y0::STEP, j0 * STEP - x0::STEP][:i1 - i0, :j1 - j0]
    assert a.shape == b.shape and a.size > 0
    return a, b


def test_the_window_is_the_same_picture_the_preview_is_showing(client, built_library):
    """The claim the whole three-slice project exists to make.

    A beginner tunes against the preview and judges at full size; if the two are
    different pictures, the loupe is worse than the advisories it replaces. With
    the whole-image fits frozen and the sky field replayed, the window reproduces
    the preview at every source pixel the two share — to within 8-bit rounding,
    which is all a PNG can carry.
    """
    run_id = _big(client, built_library, basename="parity")
    rec = _enc(FLAT_RECIPE)
    preview = _png(client.get(
        f"/api/targets/M_42/stack-runs/{run_id}/editor/preview", params={"recipe": rec}))
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": rec, "fx": 0.35, "fy": 0.6, "size": 256})
    assert r.status_code == 200, r.text

    a, b = _overlap(preview, _png(r), _window(r))
    # Measured: **0 of 255** — the shared samples come back byte-identical, against
    # 22.1 mean / 117 max for the naive window in the control below. The assertion
    # allows one level because a PNG is all the comparison can carry.
    assert np.abs(a - b).max() <= 1, f"max 8-bit difference {np.abs(a - b).max()}"


def test_without_the_frozen_channels_the_same_window_is_a_different_picture(
        client, built_library):
    """The control. Re-running the recipe over the window at ``proxy_scale = 1`` —
    the shape this feature would have taken without the two channels — fits the
    *window's* sky and stretch, and comes back visibly different. Without this
    assertion the test above could pass on a fixture too flat to show the problem.
    """
    from seestack.edit.pipeline import apply_recipe
    from seestack.edit.proxy import read_window_rgb
    from seestack.edit.recipe import recipe_from_dict
    from seestack.edit.registry import EditContext

    run_id = _big(client, built_library, basename="control")
    rec = _enc(FLAT_RECIPE)
    preview = _png(client.get(
        f"/api/targets/M_42/stack-runs/{run_id}/editor/preview", params={"recipe": rec}))
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": rec, "fx": 0.35, "fy": 0.6, "size": 256})
    win = _window(r)

    lib = Library.open_or_create(built_library / "library")
    try:
        proj = lib.open_target("M_42")
        try:
            fits_path = Path(proj.project_dir) / "output" / "control.fits"
        finally:
            proj.close()
    finally:
        lib.close()

    naive = apply_recipe(
        read_window_rgb(fits_path, win["y"], win["x"], win["height"], win["width"]),
        recipe_from_dict({"version": 1, "ops": FLAT_RECIPE}),
        EditContext(proxy_scale=1.0))
    naive8 = (np.clip(np.nan_to_num(naive), 0.0, 1.0) * 255).astype(np.int16)

    a, b = _overlap(preview, naive8, win)
    # Measured: 22.1 mean / 117 max of 255 — a different picture, not a rounding
    # difference, and exactly what a beginner would have been tuning against.
    assert np.abs(a - b).mean() > 3, (
        f"the naive window already matches ({np.abs(a - b).mean():.2f}/255) — "
        "the fixture's gradient is too kind to exhibit the problem")


def _add_bright_object(data_root: Path, basename: str, cx: float, cy: float) -> None:
    """Paint a bright extended object (a nebula core) off-centre into a run's FITS.

    A window on it has a sky median far above the picture's, which is what the
    default stretch must *not* re-anchor to 20 % grey on its own.
    """
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target("M_42")
        try:
            fp = Path(proj.project_dir) / "output" / f"{basename}.fits"
        finally:
            proj.close()
    finally:
        lib.close()
    cube = fits.getdata(fp).astype(np.float32)
    _, h, w = cube.shape
    yy, xx = np.mgrid[0:h, 0:w]
    blob = 0.25 * np.exp(-(((xx - cx * w) / 160.0) ** 2 + ((yy - cy * h) / 120.0) ** 2))
    for c, tint in enumerate((1.3, 1.0, 0.7)):
        cube[c] += (blob * tint).astype(np.float32)
    fits.writeto(fp, cube, overwrite=True)


@pytest.mark.parametrize("ops", [
    [],
    [{"uid": "sh", "id": "detail.sharpen", "enabled": True, "params": {}}],
], ids=["empty-recipe", "sharpen-only"])
def test_a_recipe_without_a_stretch_keeps_the_whole_pictures_curve(
        client, built_library, ops):
    """The editor opens a run on an **empty** recipe, so the fallback stretch
    ``apply_recipe`` inserts is what a first-time user is looking at. It is
    anchored on the whole picture's sky like the Stretch op, so the window must
    borrow the whole-proxy measurement too — measured on its own, a nebula-core
    window was pinned to flat 20 % grey (mean |Δ| ≈ 100 of 255 against the
    preview)."""
    run_id = _big(client, built_library, basename="nostretch")
    _add_bright_object(built_library, "nostretch", 0.7, 0.4)
    rec = _enc(ops)
    preview = _png(client.get(
        f"/api/targets/M_42/stack-runs/{run_id}/editor/preview", params={"recipe": rec}))
    r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                   params={"recipe": rec, "fx": 0.7, "fy": 0.4, "size": 256})
    assert r.status_code == 200, r.text

    a, b = _overlap(preview, _png(r), _window(r))
    if ops:
        # A spatial op reaches across the window's edge (see FLAT_RECIPE's note);
        # judge the interior, where both renders saw the same neighbourhood.
        m = 16 // STEP
        a, b = a[m:-m, m:-m], b[m:-m, m:-m]
    # The object really is bright here — otherwise the window's own sky would
    # match the picture's and the test could pass for the wrong reason.
    assert a.mean() > 90, f"window is not on the bright object ({a.mean():.1f}/255)"
    d = np.abs(a - b)
    # Measured before the fix: mean 122 / 120 of 255 — a different picture. After:
    # the empty recipe is byte-identical (0/255); with the sharpen, mean 0.19 and a
    # p99 of 2 — the sharpen itself acting at full resolution on the odd star, which
    # is what the loupe is opened to see, not a re-stretch.
    if not ops:
        assert d.max() <= 1, f"max 8-bit difference {d.max()}"
    else:
        assert d.mean() <= 1, f"mean 8-bit difference {d.mean():.2f}"


def test_the_default_stretch_is_unchanged_when_it_measures_for_itself():
    """Routing the fallback stretch's statistics through ``ctx.fit`` must not move
    the preview or the export: self-measured, they are the numbers ``autostretch``
    derives on its own — byte-for-byte, NaN gaps included."""
    from seestack.edit.pipeline import FALLBACK_STRETCH_UID, apply_recipe
    from seestack.edit.recipe import recipe_from_dict
    from seestack.edit.registry import EditContext
    from seestack.render.thumbnail import autostretch

    rng = np.random.default_rng(3)
    img = (0.05 + rng.gamma(2.0, 0.01, size=(120, 160, 3))).astype(np.float32)
    img[:20, :30] = np.nan
    ctx = EditContext()
    out = apply_recipe(img, recipe_from_dict({"version": 1, "ops": []}), ctx)
    ref = autostretch(img)
    ref[~np.isfinite(img).any(axis=2)] = np.nan
    np.testing.assert_array_equal(out, ref)
    assert f"{FALLBACK_STRETCH_UID}:stretch_stats" in ctx.fitted
    assert ctx.op_uid is None


# --- the window read ----------------------------------------------------------

def test_a_window_read_holds_exactly_the_canvas_pixels_it_covers(tmp_path):
    """``read_window_rgb`` exists so a 150 MP mosaic is never loaded to serve a few
    hundred pixels. It must still hold the same numbers a whole-file read would."""
    from seestack.edit.proxy import read_window_rgb, source_shape

    rng = np.random.default_rng(2)
    cube = rng.random((3, 60, 90)).astype(np.float32)
    fp = tmp_path / "canvas.fits"
    fits.writeto(fp, cube, overwrite=True)

    assert source_shape(fp) == (60, 90)
    got = read_window_rgb(fp, 12, 30, 20, 25)
    assert got.shape == (20, 25, 3)
    want = np.transpose(cube[:, 12:32, 30:55], (1, 2, 0))
    assert np.array_equal(got, want)


def test_a_mono_canvas_reads_as_three_equal_channels(tmp_path):
    """Matching ``_load_fits_rgb``: a 2-D stack is grey, not a crash."""
    from seestack.edit.proxy import read_window_rgb, source_shape

    plane = np.random.default_rng(4).random((40, 50)).astype(np.float32)
    fp = tmp_path / "mono.fits"
    fits.writeto(fp, plane, overwrite=True)

    assert source_shape(fp) == (40, 50)
    got = read_window_rgb(fp, 5, 6, 8, 9)
    assert got.shape == (8, 9, 3)
    for c in range(3):
        assert np.array_equal(got[..., c], plane[5:13, 6:15])


def test_a_click_that_is_not_a_number_looks_at_the_centre(client, built_library):
    """``fx``/``fy`` are float query params, and FastAPI parses ``nan`` into one.
    A NaN survives the 0..1 clamp (every comparison with it is false) and used to
    reach ``int(round(nan))`` as an unhandled 500. It is no place on the picture,
    so it reads as "not given" — the documented default, the centre."""
    run_id = _big(client, built_library, basename="nan")
    centre = _window(client.get(
        f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
        params={"recipe": _enc(FLAT_RECIPE), "size": 256}))
    for fx, fy in (("nan", "0.5"), ("0.5", "nan"), ("nan", "nan")):
        r = client.get(f"/api/targets/M_42/stack-runs/{run_id}/editor/loupe",
                       params={"recipe": _enc(FLAT_RECIPE), "fx": fx, "fy": fy,
                               "size": 256})
        assert r.status_code == 200, (fx, fy, r.text)
        win = _window(r)
        if fx == "nan":
            assert win["x"] == centre["x"]
        if fy == "nan":
            assert win["y"] == centre["y"]
