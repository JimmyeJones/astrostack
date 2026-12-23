"""Auto's opt-in **finished** look (roadmap M3 items 1-2), measured against today's.

The 2026-11-26 editor audit (``docs/audit/2026-11-26/editor.md`` §2 items 1-2,
defects 1, 2, 4-7) measured what today's Auto does on synthetic linear OSC
scenes; :mod:`tests.lookscenes` rebuilds those scenes with their ground truth.
These tests pin both halves of the change:

* **the default is untouched** — with the option off, Auto builds exactly the
  recipe it always built and renders it to exactly the same pixels;
* **each improvement**, as a number that today's Auto fails: sky level and
  grain, white-clipped stars and blown area on a galaxy and a cluster, and on a
  frame-filling nebula a neutral true sky, white stars and a red nebula.

Numbers in the comments are this file's own scenes, measured with
``seestack.edit.look_metrics`` (0-255 levels).
"""
from __future__ import annotations

import numpy as np
import pytest

from seestack.edit import finished_look as fl
from seestack.edit import presets
from seestack.edit.look_metrics import look_numbers
from seestack.edit.pipeline import apply_recipe
from seestack.edit.recipe import OpInstance, Recipe
from seestack.edit.registry import EditContext
from tests.lookscenes import cluster_scene, galaxy_scene, nebula_scene


def _render(rgb, rec, scale=1.0):
    return apply_recipe(rgb, rec, EditContext(proxy_scale=scale, is_proxy=True))


@pytest.fixture(scope="module")
def scenes():
    return {"galaxy": galaxy_scene(), "nebula": nebula_scene(), "cluster": cluster_scene()}


@pytest.fixture(scope="module")
def rendered(scenes):
    out = {}
    for name, s in scenes.items():
        classic = presets.auto_recipe(s.rgb, median_fwhm=2.6)
        finished = presets.auto_recipe(s.rgb, median_fwhm=2.6, look=presets.LOOK_FINISHED)
        out[name] = {"classic_recipe": classic, "finished_recipe": finished,
                     "classic": _render(s.rgb, classic),
                     "finished": _render(s.rgb, finished)}
    return out


def _op(rec, op_id):
    return next((o for o in rec.ops if o.id == op_id), None)


def _true_sky_rgb(scene, disp):
    return np.median(disp[scene.sky_mask], axis=0) * 255.0


def _star_ratio(scene, disp):
    """Median (R−sky)/(G−sky) and (B−sky)/(G−sky) at the centres of the scene's
    medium-bright stars (linear peak 0.02-0.6: bright enough to measure, not
    saturated in the data). The scene's stars are symmetric about white, so the
    truth is 1, 1."""
    sky = np.median(disp[scene.sky_mask], axis=0)
    rg, bg = [], []
    for st in scene.stars:
        if not 0.02 < st["peak"] < 0.6:
            continue
        d = disp[int(round(st["y"])), int(round(st["x"]))] - sky
        if d[1] > 0.05:
            rg.append(d[0] / d[1])
            bg.append(d[2] / d[1])
    return float(np.median(rg)), float(np.median(bg))


# --- the default is untouched -------------------------------------------------

def test_the_classic_look_is_the_default_everywhere(scenes):
    for s in scenes.values():
        default = presets.auto_recipe(s.rgb, median_fwhm=2.6)
        explicit = presets.auto_recipe(s.rgb, median_fwhm=2.6, look=presets.LOOK_CLASSIC)
        strip = lambda r: [(o["id"], o["params"], o["enabled"]) for o in r.to_dict()["ops"]]  # noqa: E731
        assert strip(default) == strip(explicit)
        stretch = _op(default, "tone.stretch").params
        assert stretch["linked"] is False and stretch["highlights"] == 0.0
        assert _op(default, "background.final_gradient").params["dark_sky_anchor"] is False


def test_the_classic_recipe_is_the_one_auto_always_built(rendered):
    """The numbers Auto chose on these scenes before the finished look existed
    (checked against the previous release's code on the same scenes: identical
    recipes, bit-identical renders)."""
    def tone(rec):
        return [(o.id, o.params.get("target_bg"), o.params.get("amount"),
                 o.params.get("strength")) for o in rec.ops
                if o.id.startswith(("tone.stretch", "detail."))]

    assert tone(rendered["galaxy"]["classic_recipe"]) == [
        ("tone.stretch", 0.22, None, None), ("detail.sharpen", None, 0.5, None)]
    assert tone(rendered["cluster"]["classic_recipe"]) == [
        ("tone.stretch", 0.2, None, None), ("detail.sharpen", None, 0.5, None)]
    assert tone(rendered["nebula"]["classic_recipe"]) == [
        ("detail.denoise", None, None, 0.6), ("tone.stretch", 0.14, None, None),
        ("detail.sharpen", None, 0.1, None), ("detail.chroma_denoise", None, None, 0.4)]


def test_the_new_params_at_their_defaults_do_not_move_a_pixel(scenes, rendered):
    """A classic recipe carries ``linked=False`` and ``dark_sky_anchor=False``;
    the same recipe *without* those keys (what every saved recipe holds) renders
    bit-identically, so no stored recipe's picture changes on upgrade."""
    for name, s in scenes.items():
        rec = rendered[name]["classic_recipe"]
        stripped = Recipe(ops=[OpInstance(id=o.id, params={
            k: v for k, v in o.params.items() if k not in ("linked", "dark_sky_anchor")})
            for o in rec.ops])
        a = rendered[name]["classic"]
        b = _render(s.rgb, stripped)
        assert np.array_equal(np.isnan(a), np.isnan(b))
        assert np.array_equal(np.nan_to_num(a), np.nan_to_num(b))


# --- what the finished look changes -----------------------------------------

@pytest.mark.parametrize("name", ["galaxy", "cluster"])
def test_finished_sky_is_darker_and_smoother(rendered, name):
    c = look_numbers(rendered[name]["classic"])
    f = look_numbers(rendered[name]["finished"])
    # galaxy 44 → 22, cluster 47 → 25 (the audit's "47-55/255").
    assert c["sky"] > 38
    assert 18 <= f["sky"] <= 32
    # grain: galaxy 17.3 → 7.3, cluster 20.5 → 9.5 levels of luminance.
    assert f["grain_l"] < 0.6 * c["grain_l"]
    assert f["grain_rgb"] < 0.6 * c["grain_rgb"]


@pytest.mark.parametrize("name", ["galaxy", "cluster"])
def test_finished_stars_and_cores_are_not_burnt_white(rendered, name):
    c = look_numbers(rendered[name]["classic"])
    f = look_numbers(rendered[name]["finished"])
    # galaxy 63 % → 0 %, cluster 100 % → 0 % of detected star peaks pure white.
    assert c["white_stars_pct"] > 50
    assert f["white_stars_pct"] <= 5
    assert f["blown_pct"] <= 0.01 < c["blown_pct"] + 0.01
    assert f["blown_pct"] < c["blown_pct"]


@pytest.mark.parametrize("name", ["galaxy", "cluster"])
def test_finished_look_keeps_galaxy_and_cluster_colour(scenes, rendered, name):
    """Not harmed: the sky stays grey and the stars keep their colour."""
    s = scenes[name]
    sky = _true_sky_rgb(s, rendered[name]["finished"])
    assert sky.max() - sky.min() < 4.0
    rg, bg = _star_ratio(s, rendered[name]["finished"])
    assert abs(rg - 1.0) < 0.05 and abs(bg - 1.0) < 0.05


def test_finished_look_on_a_nebula_keeps_the_sky_neutral(scenes, rendered):
    s = scenes["nebula"]
    c = _true_sky_rgb(s, rendered["nebula"]["classic"])
    f = _true_sky_rgb(s, rendered["nebula"]["finished"])
    # Classic: teal, blue 9 levels over red (21/26/30). Finished: 29/24/26.
    assert c[2] - c[0] > 7.0
    assert f.max() - f.min() < 6.0
    assert f[2] - f[0] < 2.0


def test_finished_look_on_a_nebula_keeps_stars_white(scenes, rendered):
    s = scenes["nebula"]
    c_rg, _ = _star_ratio(s, rendered["nebula"]["classic"])
    f_rg, f_bg = _star_ratio(s, rendered["nebula"]["finished"])
    assert c_rg < 0.95                       # classic: 0.924, cyan stars
    assert abs(f_rg - 1.0) < 0.04 and abs(f_bg - 1.0) < 0.04


def test_finished_look_on_a_nebula_keeps_the_emission_red(scenes, rendered):
    s = scenes["nebula"]

    def red_excess(disp):
        sky = np.median(disp[s.sky_mask], axis=0)
        neb = np.median(disp[s.nebula_red_mask], axis=0) - sky
        return float(neb[0] - max(neb[1], neb[2])) * 255.0

    # Classic 61 levels of red over the other channels (pink); finished 128.
    assert red_excess(rendered["nebula"]["finished"]) > 1.5 * red_excess(
        rendered["nebula"]["classic"])


def test_finished_recipe_shape(rendered):
    for name in ("galaxy", "cluster"):
        rec = rendered[name]["finished_recipe"]
        st = _op(rec, "tone.stretch").params
        assert st["linked"] is False                  # never on a galaxy / cluster
        assert 0.10 <= st["target_bg"] <= 0.12 and st["highlights"] == 0.6
        assert _op(rec, "background.final_gradient").params["dark_sky_anchor"] is False
    neb = rendered["nebula"]["finished_recipe"]
    assert _op(neb, "tone.stretch").params["linked"] is True
    assert _op(neb, "background.final_gradient").params["dark_sky_anchor"] is True
    for name in rendered:
        rec = rendered[name]["finished_recipe"]
        # Grain first, never a pixel-scale sharpen on top of it.
        assert _op(rec, "detail.sharpen") is None
        assert _op(rec, "detail.denoise").params["strength"] >= 0.4


def test_classic_auto_sharpens_the_clean_stacks_the_finished_look_does_not(rendered):
    """Audit defect 7, both sides of it."""
    assert _op(rendered["galaxy"]["classic_recipe"], "detail.sharpen") is not None
    assert _op(rendered["galaxy"]["classic_recipe"], "detail.denoise") is None
    assert _op(rendered["galaxy"]["finished_recipe"], "detail.sharpen") is None


def test_taste_profile_still_applies_to_the_finished_look(scenes):
    from seestack.edit import auto_prefs

    s = scenes["galaxy"]
    prefs = auto_prefs.record_feedback(None, "too_dark")
    base = presets.auto_recipe(s.rgb, look=presets.LOOK_FINISHED)
    biased = presets.auto_recipe(s.rgb, look=presets.LOOK_FINISHED, prefs=prefs)
    assert (_op(biased, "tone.stretch").params["target_bg"]
            > _op(base, "tone.stretch").params["target_bg"])


# --- the nebula detector -----------------------------------------------------

@pytest.mark.parametrize("make,expected", [
    (lambda: nebula_scene(), True),
    (lambda: nebula_scene(seed=5), True),
    (lambda: galaxy_scene(), False),
    (lambda: galaxy_scene(seed=7), False),
    (lambda: galaxy_scene(disk_scale=0.3), False),     # an M31 that fills the field
    (lambda: cluster_scene(), False),
    (lambda: cluster_scene(seed=9), False),
])
def test_nebula_detector(make, expected):
    s = make()
    assert fl.is_nebula_filled(fl.nebula_cues(s.rgb)) is expected
    # …on a decimated proxy of a bigger canvas, and with mosaic gaps, too.
    assert fl.is_nebula_filled(fl.nebula_cues(s.rgb[::2, ::2], proxy_scale=2.0)) is expected
    gappy = s.rgb.copy()
    gappy[:120, :200] = np.nan
    gappy[-100:, -300:] = np.nan
    assert fl.is_nebula_filled(fl.nebula_cues(gappy)) is expected


def test_a_catalogued_galaxy_or_cluster_vetoes_the_linked_stretch(scenes):
    cues = fl.nebula_cues(scenes["nebula"].rgb)
    assert fl.is_nebula_filled(cues, None) is True
    assert fl.is_nebula_filled(cues, "nebula") is True
    assert fl.is_nebula_filled(cues, "galaxy") is False
    assert fl.is_nebula_filled(cues, "cluster") is False
    rec = presets.auto_recipe(scenes["nebula"].rgb, look=presets.LOOK_FINISHED,
                              catalog_family="galaxy")
    assert _op(rec, "tone.stretch").params["linked"] is False


def test_detector_survives_unmeasurable_input():
    assert fl.nebula_cues(None) == {"fill": 0.0, "chroma": 0.0}
    assert fl.nebula_cues(np.full((64, 64, 3), np.nan, np.float32))["fill"] == 0.0
    assert fl.nebula_cues(np.zeros((10, 10, 3), np.float32))["fill"] == 0.0


# --- the pieces --------------------------------------------------------------

def _thirds(scene, plane):
    w = plane.shape[1]
    out = []
    for sl in (np.s_[:, : w // 3], np.s_[:, w // 3: 2 * w // 3], np.s_[:, 2 * w // 3:]):
        out.append(np.median(plane[sl][scene.sky_mask[sl]], axis=0))
    return np.array(out)


def test_sky_envelope_fits_the_sky_not_the_nebula(scenes):
    """The shipped gradient fit reads faint nebula as sky on this frame and
    leaves the true sky's red 10-40e-4 below zero, unevenly across the frame
    (σ ≈ 9e-4); the envelope leaves it within half a σ of zero."""
    from seestack.bg.final_gradient import FinalGradientOptions, remove_final_gradient

    s = scenes["nebula"]
    sigma = 0.0014
    shipped = remove_final_gradient(s.rgb, FinalGradientOptions(enabled=True, mode="luminance"))
    env = fl.sky_envelope(s.rgb)
    assert env is not None and env.degree == 2
    ours = fl.subtract_sky_envelope(s.rgb, env)
    red = _thirds(s, shipped)[:, 0]
    assert np.abs(red).max() > 2 * sigma and red.max() - red.min() > 1.5 * sigma
    assert np.abs(_thirds(s, ours)).max() < 0.5 * sigma


def test_sky_envelope_on_a_galaxy_is_the_ordinary_gradient(scenes):
    s = scenes["galaxy"]
    out = fl.subtract_sky_envelope(s.rgb, fl.sky_envelope(s.rgb))
    assert np.abs(_thirds(s, out)).max() < 0.25 * 0.0016


def test_linked_stretch_lands_the_dark_sky_on_target_and_grey(scenes):
    s = scenes["galaxy"]
    out = fl.linked_stf(s.rgb, target_bg=0.11)
    pick, t = fl.dark_tiles(s.rgb.mean(axis=2))
    rows, cols = np.nonzero(pick)
    meds = np.array([np.median(out[r * t:(r + 1) * t, c * t:(c + 1) * t].reshape(-1, 3), axis=0)
                     for r, c in zip(rows, cols, strict=True)])
    sky = np.median(meds, axis=0)
    assert np.all(np.abs(sky - 0.11) < 0.015)
    assert sky.max() - sky.min() < 0.01


def test_linked_stretch_keeps_nan_and_survives_empty_input(scenes):
    a = scenes["galaxy"].rgb.copy()
    a[:50, :50] = np.nan
    rec = Recipe(ops=presets._ops(("tone.stretch", {"mode": "stf", "linked": True,
                                                     "target_bg": 0.11})))
    out = _render(a, rec)
    assert np.isnan(out[:50, :50]).all() and np.isfinite(out[60:, 60:]).all()
    assert not np.isnan(out[60:, 60:]).any()
    empty = fl.linked_stf(np.full((40, 40, 3), np.nan, np.float32))
    assert np.array_equal(empty, np.zeros((40, 40, 3), np.float32))


def test_linked_stretch_window_render_matches_the_whole_picture(scenes):
    """The dark-sky anchor is a whole-picture measurement and travels through
    ``EditContext.fit`` like the classic stretch's statistics, so a render of
    one window (the loupe) is the same pixels as that window of the whole —
    and, without the carried fit, it would not be (the window's darkest tiles
    are not the picture's)."""
    s = scenes["nebula"]
    rec = Recipe(ops=presets._ops(("tone.stretch", {"mode": "stf", "linked": True,
                                                     "target_bg": 0.10, "highlights": 0.6})))
    whole_ctx = EditContext()
    whole = apply_recipe(s.rgb, rec, whole_ctx)
    win = np.s_[100:300, 200:500]
    part = apply_recipe(s.rgb[win], rec, EditContext(frozen_fits=whole_ctx.fitted))
    np.testing.assert_allclose(part, whole[win], atol=1e-6)
    alone = apply_recipe(s.rgb[win], rec, EditContext())
    assert np.abs(alone - whole[win]).max() > 0.02


def test_the_highlight_knob_by_hand_is_unchanged(scenes):
    """Nothing about "Hold back highlights" set by hand on the classic stretch
    moved: the per-channel shoulder renders as it did (the finished look gets
    its tint-free shoulder from the linked stretch instead)."""
    from seestack.render.thumbnail import autostretch

    s = scenes["nebula"]
    rec = Recipe(ops=presets._ops(("tone.stretch", {"mode": "stf", "target_bg": 0.2,
                                                     "highlights": 0.6})))
    a = _render(s.rgb, rec)
    b = autostretch(s.rgb, target_bg=0.2, highlight_protect=0.6)
    assert np.array_equal(np.nan_to_num(a), np.nan_to_num(b))


def test_preview_and_export_agree_on_the_finished_look(scenes):
    """The same finished recipe on a 2× strided proxy and on the full array:
    the sky and the nebula land on the same levels through everything the
    finished look adds (every whole-picture measurement it makes is scaled or
    resolution-free). Measured up to the auto-contrast curve, whose own
    preview/export gap the export already closes by freezing the preview's
    curve (``webapp.pipeline._preview_curve_fits``) — classic Auto has it too."""
    s = scenes["nebula"]
    rec = presets.auto_recipe(s.rgb[::2, ::2], proxy_scale=2.0, look=presets.LOOK_FINISHED)
    rec = Recipe(ops=[o for o in rec.ops if o.id not in ("tone.curves", "detail.chroma_denoise")])
    full = _render(s.rgb, rec, 1.0)
    prox = _render(s.rgb[::2, ::2], rec, 2.0)
    fs = _true_sky_rgb(s, full)
    ps = np.median(prox[s.sky_mask[::2, ::2]], axis=0) * 255.0
    assert np.abs(fs - ps).max() < 3.0
    fn = np.median(full[s.nebula_red_mask], axis=0) * 255.0
    pn = np.median(prox[s.nebula_red_mask[::2, ::2]], axis=0) * 255.0
    assert np.abs(fn - pn).max() < 4.0
