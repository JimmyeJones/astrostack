"""Upgrade safety: an existing config.json must keep working after an upgrade.

These guard the "my NAS upgrades without trouble" contract — a deployed
config.json written by an older version must still load, keep its values, pick
up new fields at their defaults, and never silently reset everything just
because one field is now out of range or auth was added.
"""

from __future__ import annotations

import json
from pathlib import Path

from webapp.config import Settings, SettingsStore, _load_resilient


def _write_cfg(root: Path, cfg: dict) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "config.json").write_text(json.dumps(cfg))


def test_old_config_loads_keeps_values_and_defaults_new_fields(tmp_path):
    _write_cfg(tmp_path, {
        "auto_stack": True, "cpu_workers": 6, "astap_fov_deg": 1.3,
        "watch_poll_interval_s": 300,
    })
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_stack is True and s.cpu_workers == 6      # existing values kept
    assert s.auth_password_hash == "" and s.auth_username == "admin"  # auth OFF
    assert s.astap_use_solve_hints is True                 # new field defaulted
    # New streak-keep flag defaults off → streaks still fully rejected as before.
    assert s.keep_streaked_frames is False
    # Auto-grade defaults off → an upgrade never starts rejecting frames on its
    # own; the sensitivity default is the balanced middle.
    assert s.auto_grade_frames is False
    assert s.auto_grade_sensitivity == "balanced"
    # Auto-edit-on-autostack defaults ON since v0.395.0 (the owner approved it
    # 2026-09-08). That reaches a *fresh* install only, and this config is a
    # hand-made partial one: a real install that has ever booted carries an
    # explicit value, because SettingsStore re-saves the whole model — which is
    # what the stored-false test below actually pins.
    assert s.auto_edit_on_autostack is True
    # New auto-bind-calibration flag defaults off → an upgrade never starts
    # binding master darks/flats to unattended stacks on its own (a live
    # install's autonomous output is unchanged until the user opts in).
    assert s.auto_bind_calibration is False
    # New mixed-pointing guard defaults off → an upgrade never starts skipping an
    # unattended stack on its own; a bimodal batch stacks exactly as before until
    # the user opts in.
    assert s.mixed_pointing_guard is False
    # New read-only token defaults to *never minted*, so an upgraded install's
    # auth gate is byte-for-byte what it was: one credential, all-or-nothing.
    # Nothing is accepted under the reserved username until the owner mints one.
    assert s.readonly_token_hash == "" and s.readonly_token_salt == ""
    # New walk-away minimum-frames floor defaults to 3 → an unattended auto-stack
    # holds a 1-2 frame target back (the single-frame speckle the owner reported)
    # instead of publishing it, while a real stack still goes through. Loads
    # cleanly from an old config that never wrote the field.
    assert s.auto_stack_min_frames == 3
    # New walk-away settle window defaults to 20 minutes. This one *does* change
    # what an install with auto_stack ON does — deliberately, and only in the
    # direction of waiting: a target still receiving subs is held, never skipped,
    # and stacks on the first scan after they stop. That replaces re-stacking the
    # whole target after every 5-minute poll all night, which is what the walk-away
    # promise is not. Set it to 0 for the old cadence, exactly.
    assert s.auto_stack_settle_min == 20
    assert Settings(**{**s.model_dump(), "auto_stack_settle_min": 0}
                    ).auto_stack_settle_min == 0
    # New "let Auto trim the ragged mosaic border" preference defaults ON — the
    # historical behaviour — so an upgraded install's one-click Auto frames every
    # picture exactly as it did before the setting existed.
    assert s.auto_crop_border is True
    # New job-history cap defaults to the long-standing hard-coded value, so an
    # upgraded install keeps exactly as much job history as before.
    assert s.job_history_limit == 200
    # New observing-site fields default to "unset" so the Tonight planner is
    # inert on upgrade (it falls back to reading a frame header) and never
    # changes existing behaviour.
    assert s.site_lat is None and s.site_lon is None
    assert s.site_elevation_m == 0.0
    assert s.min_target_altitude_deg == 30
    # New stack-then-solve bootstrap defaults off → an upgrade never adds the
    # extra deep-image-solve pass on its own; solving behaves exactly as before
    # until the user opts in (loads cleanly from an old config missing the field).
    assert s.astap_bootstrap_solve is False


def test_auto_stack_defaults_on_for_a_fresh_install(tmp_path):
    # v0.391.0 flipped the shipped default: a brand-new install walks the whole
    # chain (ingest → QC → solve → stack) without the owner finding a switch.
    assert Settings().auto_stack is True
    # And a genuinely fresh state dir — no config.json at all — gets that default.
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    assert SettingsStore(str(tmp_path)).get().auto_stack is True


def test_auto_edit_on_autostack_defaults_on_for_a_fresh_install(tmp_path):
    # v0.395.0 flipped the shipped default, so a brand-new install comes back
    # from a night to a *picture* rather than a flat linear master — the last
    # step of the walk-away promise. Approved by the owner on 2026-09-08 with a
    # condition ("easy to override"), which ships alongside it: the Settings
    # switch, a per-target override (webapp/auto_edit_pref) and a guard that
    # never writes over a saved recipe.
    assert Settings().auto_edit_on_autostack is True
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    assert SettingsStore(str(tmp_path)).get().auto_edit_on_autostack is True


def test_a_stored_auto_edit_false_survives_the_default_flip(tmp_path):
    # Same §9 argument as auto_stack's, and the same reason it is a real
    # assertion: the stored value differs from the fresh default, so an upgrade
    # that quietly re-enabled it would fail here rather than pass tautologically.
    _write_cfg(tmp_path, {"auto_edit_on_autostack": False, "cpu_workers": 6})
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_edit_on_autostack is False
    assert s.auto_edit_on_autostack is not Settings().auto_edit_on_autostack
    assert SettingsStore(str(tmp_path)).get().auto_edit_on_autostack is False
    assert json.loads((tmp_path / "state" / "config.json").read_text())[
        "auto_edit_on_autostack"] is False


def test_a_stored_auto_stack_false_survives_the_default_flip(tmp_path):
    # The whole point of AGENTS.md §9. Every install that has ever booted carries
    # an explicit "auto_stack": false (SettingsStore re-saves the full model), and
    # the file cannot tell "the owner turned it off" from "the app dumped the old
    # default" — so an upgrade must never flip it back on. A stored false loads as
    # False *and differs from the fresh default*, which is what makes this a real
    # assertion rather than a tautology.
    _write_cfg(tmp_path, {"auto_stack": False, "cpu_workers": 6})
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_stack is False
    assert s.auto_stack is not Settings().auto_stack
    # It also survives the re-save the store does on every boot.
    assert SettingsStore(str(tmp_path)).get().auto_stack is False
    assert json.loads(
        (tmp_path / "state" / "config.json").read_text())["auto_stack"] is False


def test_astap_bootstrap_solve_round_trips(tmp_path):
    _write_cfg(tmp_path, {"astap_bootstrap_solve": True})
    s = SettingsStore(str(tmp_path)).get()
    assert s.astap_bootstrap_solve is True


def test_observing_site_config_round_trips(tmp_path):
    # A config that sets a site location must load it back unchanged.
    _write_cfg(tmp_path, {
        "site_lat": 48.2, "site_lon": 11.6, "site_elevation_m": 520.0,
        "min_target_altitude_deg": 40,
    })
    s = SettingsStore(str(tmp_path)).get()
    assert s.site_lat == 48.2 and s.site_lon == 11.6
    assert s.site_elevation_m == 520.0 and s.min_target_altitude_deg == 40


def test_horizon_profile_defaults_empty_and_round_trips(tmp_path):
    # An old config without the field defaults to an empty (inert) horizon mask.
    _write_cfg(tmp_path, {"site_lat": 48.2, "site_lon": 11.6})
    s = SettingsStore(str(tmp_path)).get()
    assert s.horizon_profile == []
    # A config that sets one loads it back cleaned + ordered (never a whole reset).
    _write_cfg(tmp_path, {"horizon_profile": [[180, 25], [0, 15]]})
    s2 = SettingsStore(str(tmp_path)).get()
    assert s2.horizon_profile == [[0.0, 15.0], [180.0, 25.0]]


def test_malformed_horizon_profile_is_sanitised_not_wiped(tmp_path):
    # A hand-edited profile with a couple of bad points keeps the good ones (the
    # validator drops the junk) rather than resetting the whole config.
    _write_cfg(tmp_path, {"auto_stack": True, "horizon_profile": [
        [45, 30], ["junk"], [400, 50],
    ]})
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_stack is True  # untouched
    assert s.horizon_profile == [[40.0, 50.0], [45.0, 30.0]]  # cleaned + wrapped


def test_bad_site_lat_resets_only_that_field(tmp_path):
    # An out-of-range latitude must reset just that field, not wipe the config.
    _write_cfg(tmp_path, {"auto_stack": True, "site_lat": 200.0, "site_lon": 11.6})
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_stack is True and s.site_lon == 11.6  # untouched
    assert s.site_lat is None  # bad value reset to the "unset" default


def test_bad_auto_grade_sensitivity_resets_only_that_field(tmp_path):
    # A hand-edited/corrupt sensitivity must not wipe the rest of the config.
    _write_cfg(tmp_path, {"auto_stack": True, "auto_grade_frames": True,
                          "auto_grade_sensitivity": "extreme"})
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_stack is True and s.auto_grade_frames is True
    assert s.auto_grade_sensitivity == "balanced"  # only the bad field reset


def test_one_bad_field_does_not_wipe_the_rest(tmp_path):
    # watch_poll_interval_s below the new lower bound must reset ONLY that field.
    _write_cfg(tmp_path, {"auto_stack": True, "cpu_workers": 6,
                          "watch_poll_interval_s": 0})
    s = SettingsStore(str(tmp_path)).get()
    assert s.auto_stack is True and s.cpu_workers == 6     # untouched
    assert s.watch_poll_interval_s == Settings().watch_poll_interval_s  # reset to default


def test_malformed_json_falls_back_to_defaults(tmp_path):
    (tmp_path / "state").mkdir(parents=True)
    (tmp_path / "state" / "config.json").write_text("{ not json")
    s = SettingsStore(str(tmp_path)).get()
    assert s.auth_password_hash == ""  # clean defaults, no crash


def test_load_resilient_keeps_valid_fields():
    txt = json.dumps({"auto_qc": False, "cpu_workers": -3})  # cpu_workers invalid
    s = _load_resilient(txt, "/tmp/x")
    assert s.auto_qc is False                       # valid field preserved
    assert s.cpu_workers == Settings().cpu_workers  # invalid one reset


def test_pre_drizzle_reject_stack_options_still_coerce(tmp_path):
    """A config (or saved per-target defaults / old run record) written before
    drizzle_reject existed must coerce cleanly, with the new knob defaulting
    to off — an in-place upgrade must not change what an old drizzle run does."""
    from webapp.schemas import coerce_stack_options

    old_payload = {"drizzle": True, "drizzle_scale": 2.0, "sigma_clip": True}
    opts = coerce_stack_options(old_payload)
    assert opts.drizzle is True and opts.drizzle_scale == 2.0
    assert opts.drizzle_reject is False  # new behaviour stays opt-in

    _write_cfg(tmp_path, {"default_stack_options": old_payload})
    s = SettingsStore(str(tmp_path)).get()
    assert s.default_stack_options == old_payload  # survives verbatim


def test_pre_m2_stack_options_load_with_both_new_options_off(tmp_path):
    """A config, a per-target "Save as defaults" blob or an old run record written
    before v0.515.0 carries neither ``background_model`` nor
    ``learned_hot_pixel_map``. It must load unchanged and get both at today's
    behaviour — the mesh sky model and no learned map — so an in-place upgrade
    changes no picture until the owner picks the new ones (AGENTS.md §5/§9)."""
    from seestack.stack.stacker import StackOptions
    from webapp.schemas import coerce_stack_options, validate_stack_options
    from webapp.walkaway import parse_saved_stack_defaults

    old_payload = {"background_flatten": True, "background_mode": "luminance",
                   "background_box_size": 192, "suppress_hot_pixels": True,
                   "repair_sensor_defects": False}
    validate_stack_options(old_payload)
    opts = coerce_stack_options(old_payload)
    assert opts.background_model == "mesh" and opts.learned_hot_pixel_map is False
    assert opts.background_box_size == 192 and opts.background_mode == "luminance"

    # The saved per-target blob goes through the same reader + coercion.
    saved = parse_saved_stack_defaults(json.dumps(old_payload))
    assert coerce_stack_options(saved).background_model == "mesh"

    # An old run record's options_json rebuilds into today's dataclass.
    assert StackOptions(**old_payload).learned_hot_pixel_map is False

    _write_cfg(tmp_path, {"default_stack_options": old_payload})
    s = SettingsStore(str(tmp_path)).get()
    assert s.default_stack_options == old_payload  # survives verbatim

    # The new values are accepted when chosen, and a bad one is refused.
    validate_stack_options({"background_model": "plane", "learned_hot_pixel_map": True})
    validate_stack_options({"background_model": "quadratic"})
    import pytest

    with pytest.raises(ValueError):
        validate_stack_options({"background_model": "wiggly"})


# --- the library may never be pointed inside incoming/ (AGENTS.md §10) --------
#
# Every destructive call in the app is correctly scoped to the library's own
# trees today — which is exactly why the *layout* is the risk: nest the library
# (or the data root, which carries state/) under incoming/ and a perfectly
# correctly-scoped rmtree resolves inside the owner's only copy of their raws.
# Nothing stopped a settings save from doing that.


def test_settings_store_refuses_to_put_the_library_inside_incoming(tmp_path):
    """Fails before: the save was accepted, ``ensure_dirs`` created the folder
    inside ``incoming/``, and every library cleanup then resolved in there."""
    import pytest

    from webapp.config import SettingsStore

    store = SettingsStore(str(tmp_path))
    incoming = str(tmp_path / "incoming")
    with pytest.raises(ValueError, match="incoming folder"):
        store.update({"library_root": str(tmp_path / "incoming" / "library")})
    # Nothing was persisted, and nothing was created under incoming/.
    assert store.get().library_root == ""
    assert not (tmp_path / "incoming" / "library").exists()
    assert store.get().resolved_incoming_dir == Path(incoming)


def test_settings_store_refuses_incoming_that_would_swallow_the_library(tmp_path):
    """The same conflict reached from the other field: widening ``incoming_dir``
    to the data root puts the library (and state/) inside it."""
    import pytest

    from webapp.config import SettingsStore

    store = SettingsStore(str(tmp_path))
    with pytest.raises(ValueError, match="incoming folder"):
        store.update({"incoming_dir": str(tmp_path)})
    assert store.get().incoming_dir == ""


def test_settings_store_still_accepts_ordinary_folder_moves(tmp_path):
    """The guard is narrow: separate trees are fine, and so is ``incoming/``
    sitting inside the library root outside ``targets/`` and ``calibration/`` —
    nothing deletes anywhere else in the library."""
    from webapp.config import SettingsStore

    store = SettingsStore(str(tmp_path))
    s = store.update({"library_root": str(tmp_path / "elsewhere" / "library")})
    assert s.resolved_library_root == tmp_path / "elsewhere" / "library"
    s = store.update({"incoming_dir": str(tmp_path / "elsewhere" / "library" / "drop")})
    assert s.resolved_incoming_dir == tmp_path / "elsewhere" / "library" / "drop"


def test_an_install_already_in_the_unsafe_layout_still_loads(tmp_path):
    """§9: the guard refuses to *enter* the layout; it must never stop an install
    that is already in it from booting, or reset its config to defaults."""
    _write_cfg(tmp_path, {
        "library_root": str(tmp_path / "incoming" / "library"),
        "cpu_workers": 6,
    })
    s = SettingsStore(str(tmp_path)).get()
    assert s.library_root == str(tmp_path / "incoming" / "library")
    assert s.cpu_workers == 6  # nothing was reset


def test_nested_incoming_conflict_is_a_pure_check(tmp_path):
    """The helper itself, on paths that need not exist."""
    from webapp.config import nested_incoming_conflict

    incoming = tmp_path / "incoming"
    assert nested_incoming_conflict(incoming, tmp_path / "library", tmp_path) is None
    assert nested_incoming_conflict(incoming, incoming, tmp_path) is not None
    assert nested_incoming_conflict(incoming, incoming / "deep" / "lib", tmp_path) is not None
    # The data root carries state/config.json, so it counts too.
    assert nested_incoming_conflict(incoming, tmp_path / "library", incoming / "d") is not None
    # A sibling whose name merely starts the same way is not "inside".
    assert nested_incoming_conflict(incoming, tmp_path / "incoming2", tmp_path) is None


def test_the_settings_page_and_this_guard_read_the_same_table():
    """`folderConflict` (frontend/src/settingsFolders.ts) asks this same question
    while the user types, so the answer lands beside the field instead of arriving
    as a red toast after Save. The shared table
    (``tests/fixtures/folder_conflict.json``, also read by
    ``settingsFolders.test.ts``) is what stops the two drifting.

    The client is allowed to be *quieter* than this guard — a browser cannot
    resolve a symlink, a bind mount or a ``..`` segment, so those cases are marked
    ``server`` and it stays silent. It is never allowed to be louder, which is why
    every ``neither`` case is pinned here too.
    """
    import json
    from pathlib import Path as _Path

    from webapp.config import nested_incoming_conflict

    table = json.loads(
        (_Path(__file__).parent.parent / "fixtures" / "folder_conflict.json").read_text()
    )["cases"]
    assert len(table) >= 10
    for case in table:
        root = _Path(case["data_root"])
        incoming = _Path(case["incoming"]) if case["incoming"] else root / "incoming"
        library = _Path(case["library"]) if case["library"] else root / "library"
        got = nested_incoming_conflict(incoming, library, root)
        where = f"{case['incoming']} | {case['library']} | {case['data_root']}"
        if case["verdict"] == "neither":
            assert got is None, where
        else:                       # "both" and "server" are both refusals here
            assert got is not None, where


def test_settings_store_refuses_incoming_inside_the_library_targets_tree(tmp_path):
    """The reverse nesting: ``incoming/`` at or under ``<library>/targets``. A scan
    there adopts each raw folder as a target's project folder, and deleting that
    target rmtrees the raws (audit 2026-09-26, reproduced). Refused on save, and
    the running config is left untouched."""
    import pytest

    from webapp.config import SettingsStore

    store = SettingsStore(str(tmp_path))
    lib = store.get().resolved_library_root
    for bad in (lib / "targets", lib / "targets" / "raw", lib / "calibration",
                lib / "calibration" / "darks"):
        with pytest.raises(ValueError, match="library's own"):
            store.update({"incoming_dir": str(bad)})
        assert store.get().incoming_dir == ""


def test_nested_incoming_conflict_covers_the_library_managed_subtrees(tmp_path):
    from webapp.config import nested_incoming_conflict

    lib = tmp_path / "library"
    assert nested_incoming_conflict(lib / "targets", lib, tmp_path) is not None
    assert nested_incoming_conflict(lib / "targets" / "M 42_sub", lib, tmp_path) is not None
    assert nested_incoming_conflict(lib / "calibration", lib, tmp_path) is not None
    # Elsewhere in the library root is still fine, as is a look-alike sibling.
    assert nested_incoming_conflict(lib / "drop", lib, tmp_path) is None
    assert nested_incoming_conflict(lib / "targets2", lib, tmp_path) is None


def test_an_install_already_inside_the_targets_tree_still_loads(tmp_path):
    """§9, same as the other direction: refuse to *enter* the layout, never refuse
    to boot an install already in it."""
    _write_cfg(tmp_path, {
        "incoming_dir": str(tmp_path / "library" / "targets"),
        "cpu_workers": 6,
    })
    s = SettingsStore(str(tmp_path)).get()
    assert s.incoming_dir == str(tmp_path / "library" / "targets")
    assert s.cpu_workers == 6


def test_settings_store_refuses_incoming_inside_the_data_roots_own_folders(tmp_path):
    """Sweep (3), 2026-10-20, reproduced: ``incoming_dir`` at ``<data>/video``
    saved fine, and a Moon/Sun stack then wrote ``meta.json``/``stack.png``/
    ``stack.tiff`` into the raw clip's own folder (the capture id is the folder
    name, so the stills folder *is* the capture folder); at ``<data>/state``
    every save rewrote ``config.json`` and the jobs database inside it."""
    import pytest

    from webapp.config import SettingsStore

    store = SettingsStore(str(tmp_path))
    for bad in (tmp_path / "video", tmp_path / "video" / "Solar_video",
                tmp_path / "state", tmp_path / "exports"):
        with pytest.raises(ValueError, match="app's own"):
            store.update({"incoming_dir": str(bad)})
        assert store.get().incoming_dir == ""
    # A look-alike sibling and the standard layout are still fine.
    store.update({"incoming_dir": str(tmp_path / "videos")})
    store.update({"incoming_dir": str(tmp_path / "incoming")})


def test_an_install_already_inside_the_video_store_still_loads(tmp_path):
    """§9: refuse to *enter* the layout, never refuse to boot an install in it."""
    _write_cfg(tmp_path, {"incoming_dir": str(tmp_path / "video"), "cpu_workers": 6})
    s = SettingsStore(str(tmp_path)).get()
    assert s.incoming_dir == str(tmp_path / "video")
    assert s.cpu_workers == 6


def test_data_root_managed_subdirs_match_their_owners(tmp_path):
    """The guard names these folders literally; pin them to the paths the state
    store, the stills store and the pictures archive actually use."""
    from webapp import picturesarchive, video
    from webapp.config import DATA_ROOT_MANAGED_SUBDIRS, Settings

    s = Settings(data_root=str(tmp_path))
    for owned in (s.state_dir, video.video_root(s), picturesarchive.archive_dir(s)):
        assert owned.parent == tmp_path
        assert owned.name in DATA_ROOT_MANAGED_SUBDIRS


def test_library_managed_subdirs_match_their_owners():
    """The guard names these folders literally; pin them to the constants the
    library and the calibration registry actually use."""
    from seestack.io import library
    from webapp import calibration
    from webapp.config import LIBRARY_MANAGED_SUBDIRS

    assert library._TARGETS_SUBDIR in LIBRARY_MANAGED_SUBDIRS
    assert calibration.CALIBRATION_SUBDIR in LIBRARY_MANAGED_SUBDIRS
