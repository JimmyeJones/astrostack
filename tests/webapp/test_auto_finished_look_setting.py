"""The owner's "Auto's look" switch (``Settings.auto_finished_look``, v0.516.0).

Opt-in and off by default (AGENTS.md §5, §9): an existing ``config.json`` loads
with it off, a fresh install starts with it off, and with it off every Auto path
builds exactly the recipe it always did. With it on, the editor's Auto button and
the hands-off chains build the finished look (``presets.LOOK_FINISHED``).
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from astropy.io import fits

from seestack.edit import presets
from seestack.io.library import Library
from seestack.io.project import StackRunRow
from tests.lookscenes import nebula_scene
from webapp.config import Settings, SettingsStore


def test_an_old_config_loads_with_the_classic_look(tmp_path: Path):
    (tmp_path / "state").mkdir(parents=True)
    (tmp_path / "state" / "config.json").write_text(json.dumps(
        {"auto_stack": True, "auto_crop_border": False}))
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_finished_look is False
    assert s.auto_crop_border is False and s.auto_stack is True     # values kept
    assert Settings().auto_finished_look is False                    # fresh install


def test_a_stored_choice_round_trips(tmp_path: Path):
    (tmp_path / "state").mkdir(parents=True)
    (tmp_path / "state" / "config.json").write_text(json.dumps({"auto_finished_look": True}))
    assert SettingsStore(str(tmp_path)).get().auto_finished_look is True
    assert SettingsStore(str(tmp_path)).get().auto_finished_look is True


def test_the_look_helpers():
    from webapp.routers.editor import auto_look_for, auto_look_kwargs

    assert auto_look_for(Settings()) == presets.LOOK_CLASSIC
    assert auto_look_kwargs(Settings()) == {}
    on = Settings(auto_finished_look=True)
    assert auto_look_for(on) == presets.LOOK_FINISHED
    assert auto_look_kwargs(on) == {"look": presets.LOOK_FINISHED}
    assert auto_look_for(object()) == presets.LOOK_CLASSIC       # no such field


def _nebula_run(data_root: Path, safe: str) -> int:
    s = nebula_scene(h=270, w=480)
    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            outdir = Path(proj.project_dir) / "output"
            outdir.mkdir(parents=True, exist_ok=True)
            fp = outdir / "neb.fits"
            fits.writeto(fp, np.transpose(s.rgb, (2, 0, 1)).astype("float32"),
                         overwrite=True)
            return proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc="2026-11-20T00:00:00Z", output_basename="neb",
                fits_path=str(fp), tiff_path=None, preview_path=None, n_frames_used=40,
                canvas_h=270, canvas_w=480, coverage_min=1, coverage_max=40,
                options_json="{}", is_mosaic=False))
        finally:
            proj.close()
    finally:
        lib.close()


def _stretch_and_gradient(client, safe, rid):
    ops = client.post(f"/api/targets/{safe}/stack-runs/{rid}/editor/auto").json()["ops"]
    by_id = {o["id"]: o["params"] for o in ops}
    return by_id["tone.stretch"], by_id["background.final_gradient"], by_id


def test_the_editor_auto_button_follows_the_setting(client, built_library):
    safe = client.get("/api/targets").json()[0]["safe_name"]
    rid = _nebula_run(built_library, safe)

    stretch, grad, ops = _stretch_and_gradient(client, safe, rid)
    assert stretch["linked"] is False and stretch["highlights"] == 0.0
    assert stretch["target_bg"] >= 0.14                 # the classic clamp
    assert grad["dark_sky_anchor"] is False

    assert client.put("/api/settings", json={"auto_finished_look": True}).status_code == 200
    stretch, grad, ops = _stretch_and_gradient(client, safe, rid)
    assert stretch["linked"] is True and stretch["highlights"] == 0.6
    assert 0.10 <= stretch["target_bg"] <= 0.12
    assert grad["dark_sky_anchor"] is True
    assert "detail.sharpen" not in ops

    # …and off again is classic again: nothing sticky.
    client.put("/api/settings", json={"auto_finished_look": False})
    stretch, grad, _ = _stretch_and_gradient(client, safe, rid)
    assert stretch["linked"] is False and grad["dark_sky_anchor"] is False


def test_the_hands_off_auto_edit_carries_the_look(built_library, monkeypatch):
    """``_auto_edit_process_run`` builds the finished recipe when the chains
    pass the owner's look, and the historical recipe when they do not."""
    import webapp.pipeline as pipeline_mod
    from webapp.routers import editor as editor_mod

    lib = Library.open_or_create(built_library / "library")
    try:
        safe = lib.list_targets()[0].safe_name
    finally:
        lib.close()
    rid = _nebula_run(built_library, safe)
    rid2 = _nebula_run(built_library, safe)
    seen: list[str] = []
    real = editor_mod.build_auto_recipe_for_run

    def spy(*a, **kw):
        seen.append(kw.get("look", presets.LOOK_CLASSIC))
        return real(*a, **kw)

    monkeypatch.setattr(editor_mod, "build_auto_recipe_for_run", spy)
    lib = Library.open_or_create(built_library / "library")
    try:
        assert pipeline_mod._auto_edit_process_run(lib, safe, rid) is not None
        assert pipeline_mod._auto_edit_process_run(
            lib, safe, rid2, **pipeline_mod._auto_look_kwargs(
                Settings(auto_finished_look=True))) is not None
        proj = lib.open_target(safe)
        try:
            from webapp.routers.editor import RECIPE_META_PREFIX

            classic = json.loads(proj.get_meta(f"{RECIPE_META_PREFIX}{rid}"))
            saved = json.loads(proj.get_meta(f"{RECIPE_META_PREFIX}{rid2}"))
        finally:
            proj.close()
    finally:
        lib.close()
    assert seen == [presets.LOOK_CLASSIC, presets.LOOK_FINISHED]
    stretch = next(o for o in saved["ops"] if o["id"] == "tone.stretch")["params"]
    assert stretch["linked"] is True
    stretch = next(o for o in classic["ops"] if o["id"] == "tone.stretch")["params"]
    assert stretch["linked"] is False


def test_every_hands_off_chain_passes_the_look():
    """The four chains that call ``_auto_edit_process_run`` each pass the
    owner's look, the same way they pass ``auto_crop_border``."""
    src = Path(__file__).resolve().parents[2].joinpath("webapp", "pipeline.py").read_text()
    calls = src.count("_auto_edit_process_run(\n")
    assert calls == 4
    assert src.count("**_auto_look_kwargs(settings)") == calls
