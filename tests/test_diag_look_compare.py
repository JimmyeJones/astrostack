"""R8 for M3: today's Auto beside the finished look, on the owner's own targets
(``seestack.diag.look_compare``).

A small library shaped like his — a galaxy, a nebula, a nebula mosaic, a star
cluster and a thin target, each with a stack on disk — and the check must pick
one of each kind, render both looks, keep its pictures small, stay inside the
privacy contract, write nothing, and stop when asked.
"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from seestack.diag import DiagnosticStopped, check_result_is_safe, registry
from seestack.diag import look_compare as lc
from tests.lookscenes import cluster_scene, galaxy_scene, nebula_scene
from tests.synth import make_star_field, write_seestar_fits

H, W = 270, 480
# (folder name, scene, subs, is_mosaic)
TARGETS = [
    ("M 31", lambda: galaxy_scene(H, W), 40, False),
    ("NGC 7000", lambda: nebula_scene(H, W), 30, False),
    ("IC 1396 mosaic", lambda: nebula_scene(H, W, seed=5), 25, True),
    ("M 45", lambda: cluster_scene(H, W), 20, False),
    ("NGC 891", lambda: galaxy_scene(H, W, seed=7), 6, False),
    ("M 101", lambda: galaxy_scene(H, W, seed=9), 2, False),   # too thin to compare
]


def _snapshot(root: Path) -> dict[str, tuple[int, float]]:
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            st = p.stat()
            out[str(p)] = (st.st_size, st.st_mtime)
    return out


@pytest.fixture
def library(tmp_path):
    from seestack.io.library import Library
    from seestack.io.project import StackRunRow
    from seestack.io.scanner import scan_and_organize

    incoming = tmp_path / "incoming"
    for name, _scene, subs, _mos in TARGETS:
        d = incoming / name
        d.mkdir(parents=True)
        for i in range(subs):
            data = make_star_field(width=96, height=64, n_stars=8, seed=3, noise_seed=i)
            write_seestar_fits(d / f"f{i:03d}.fit", width=96, height=64, data=data,
                               date_obs=f"2026-01-10T03:{i % 60:02d}:00")
    lib = Library.open_or_create(tmp_path / "library")
    scan_and_organize(lib, incoming, copy_to_cache=False)
    by_folder = {name: scene for name, scene, _s, _m in TARGETS}
    mosaic = {name: m for name, _sc, _s, m in TARGETS}
    for entry in lib.list_targets():
        key = next(n for n in by_folder if n.replace(" ", "").lower()
                   in entry.name.replace(" ", "").lower()
                   or entry.name.replace(" ", "").lower() in n.replace(" ", "").lower())
        proj = lib.open_target(entry.safe_name)
        try:
            for f in proj.iter_frames():
                proj.update_frame(f.id, accept=1)
            out = Path(proj.project_dir) / "output"
            out.mkdir(parents=True, exist_ok=True)
            fp = out / "stack.fits"
            s = by_folder[key]()
            fits.writeto(fp, np.transpose(s.rgb, (2, 0, 1)).astype("float32"))
            proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc="2026-01-20T00:00:00Z", output_basename="stack",
                fits_path=str(fp), tiff_path=None, preview_path=None, n_frames_used=10,
                canvas_h=H, canvas_w=W, coverage_min=1, coverage_max=10,
                options_json="{}", is_mosaic=mosaic[key]))
        finally:
            proj.close()
        lib.refresh_target_stats(entry.safe_name)
    yield lib, tmp_path
    lib.close()


def test_it_is_registered_on_demand_only():
    d = next(d for d in registry() if d.name == "look_compare")
    assert d.on_demand is True and d.version >= 1


def test_it_compares_five_targets_of_different_kinds(library):
    lib, root = library
    before = _snapshot(root)
    r = lc.run(lib)
    after = _snapshot(root)
    # Read-only: not one file created, changed or removed — the incoming subs,
    # the stacks, the project databases, no proxy cache.
    assert after == before

    check_result_is_safe(r)
    rows = r["targets"]
    assert len(rows) == lc.MAX_TARGETS
    kinds = {t["kind"] for t in rows}
    assert {"galaxy", "emission nebula", "big nebula mosaic", "star cluster",
            "faint / thin"} == kinds, rows
    # The thin target is the thinnest one with enough subs to compare.
    thin = next(t for t in rows if t["kind"] == "faint / thin")
    assert thin["subs"] == 6
    assert not any(t["subs"] < lc.MIN_SUBS for t in rows)
    for t in rows:
        assert "error" not in t, t
        for look in ("classic", "finished"):
            n = t[look]
            for k in ("sky", "grain_l", "grain_rgb", "sky_rgb", "white_stars_pct",
                      "blown_pct", "sky_cast"):
                assert k in n
        assert t["finished"]["white_stars_pct"] <= t["classic"]["white_stars_pct"]
        if t["family"] != "nebula":
            # Darker and smoother wherever the classic sky was the frame's own
            # median (on a nebula the classic "sky" is pinned under the nebula,
            # and the finished look's job there is colour, not level).
            assert t["finished"]["sky"] < t["classic"]["sky"], (t["kind"], t["classic"], t["finished"])
            assert t["finished"]["grain_l"] < t["classic"]["grain_l"]
        else:
            assert t["finished"]["sky_cast"] < t["classic"]["sky_cast"], (t["kind"], t["classic"], t["finished"])
    assert next(t for t in rows if t["kind"] == "emission nebula")[
        "finished_used_linked_stretch"] is True
    assert next(t for t in rows if t["kind"] == "galaxy")[
        "finished_used_linked_stretch"] is False


def test_its_pictures_are_small_side_by_side_jpegs(library):
    from PIL import Image

    lib, _root = library
    r = lc.run(lib)
    total = 0
    for t in r["targets"]:
        for key, half in (("overview_jpeg", lc.OVERVIEW_PX), ("detail_jpeg", lc.DETAIL_PX)):
            url = t[key]
            assert url.startswith("data:image/jpeg;base64,")
            raw = base64.b64decode(url.split(",", 1)[1])
            im = Image.open(io.BytesIO(raw))
            assert im.format == "JPEG"
            w, h = im.size
            assert w <= 2 * half + 8 and h <= half
            total += len(url)
    assert total == r["pictures_bytes"]
    assert total < 2_000_000
    # And the whole result, as the report stores it.
    assert len(json.dumps(r)) < 2_000_000


def test_it_stops_when_asked(library):
    lib, _root = library
    calls = {"n": 0}

    def stop_after_a_few():
        calls["n"] += 1
        return calls["n"] > 3

    with pytest.raises(DiagnosticStopped):
        lc.run(lib, should_stop=stop_after_a_few)


def test_choose_targets_without_every_kind():
    cands = [{"name": f"T{i}", "family": None, "is_mosaic": False, "canvas_px": 1,
              "subs": 10 * (i + 1)} for i in range(7)]
    chosen = lc.choose_targets(cands)
    assert len(chosen) == 5
    assert chosen[0]["kind"] == "faint / thin" and chosen[0]["subs"] == 10
    assert [c["kind"] for c in chosen[1:]] == ["other"] * 4
    assert lc.choose_targets([]) == []
