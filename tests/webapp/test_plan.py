"""Tests for the 'Tonight' night-planner endpoint (``/api/plan/tonight``)."""

from __future__ import annotations

from datetime import date as _date
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from webapp.site_location import parse_angle as _parse_angle
from webapp.site_location import site_from_header as _site_from_header

# A fixed winter evening in the northern hemisphere → a real dark window.
JAN_EVENING = "2026-01-15T20:00:00+00:00"
# …and a fixed late-January evening where the Moon is 46% lit and up 16:35–22:35
# from London, so the planner has a Moon *session* to offer. JAN_EVENING has
# none — its waning crescent never clears the altitude floor while the Sun is
# down, which is the self-hiding case and the common one. (Both measured; the
# values themselves are pinned in ``tests/test_moon_shoot.py``.)
JAN_MOON_EVENING = "2026-01-25T20:00:00+00:00"


def test_parse_angle_handles_float_and_sexagesimal():
    assert _parse_angle(51.5) == 51.5
    assert _parse_angle("51.5") == 51.5
    assert abs(_parse_angle("51:30:00") - 51.5) < 1e-6
    assert abs(_parse_angle("-0:07:48") - (-0.13)) < 1e-3
    assert _parse_angle(None) is None
    assert _parse_angle("") is None
    assert _parse_angle("not-an-angle") is None


def test_site_from_header():
    assert _site_from_header({"SITELAT": 51.5, "SITELONG": -0.13}) == (51.5, -0.13)
    assert _site_from_header({"SITELAT": 51.5}) is None          # no longitude
    assert _site_from_header({"SITELAT": 999, "SITELONG": 0}) is None  # out of range


def test_tonight_without_location_prompts_for_one(client, solved_library):
    # Synth frames carry no SITELAT and no site is configured → the planner
    # can't run and asks the user to set a location, rather than 500-ing.
    r = client.get("/api/plan/tonight", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["dark_window"] is None
    assert body["targets"] == []


def test_tonight_says_the_subs_carry_no_site_rather_than_asking_for_more_subs(
        client, solved_library):
    """The prompt must not promise something this library already disproves.

    These frames are *solved* and carry no ``SITELAT`` — the bundled sample's
    exact shape — so "once you've solved some subs it'll just work" is false
    here. ``location_reason`` is what lets the page say so instead.
    """
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["location_source"] == "none"
    assert body["location_reason"] == "no-site-header"


def test_tonight_on_a_library_with_no_frames_still_asks_for_subs(client):
    # The case where the old sentence was right, kept right: nothing scanned,
    # so more subs really is the answer.
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["location_source"] == "none"
    assert body["location_reason"] == "no-frames"


def test_tonight_with_a_known_location_has_nothing_to_explain(client, solved_library):
    # `location_reason` is always present so a reader never has to tell "this
    # build doesn't send it" from "there is nothing to explain" — null is the
    # latter, on every path where the site is known.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["location_source"] == "settings"
    assert body["location_reason"] is None


def test_tonight_with_settings_location(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/tonight", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    assert body["observer"]["lat_deg"] == 51.5
    assert body["dark_window"] is not None
    assert body["dark_window"]["sun_alt_threshold_deg"] == -18.0
    assert 0.0 <= body["moon_illumination"] <= 1.0
    # 2026-01-15 is a waning crescent (days before the ~01-18 new Moon).
    assert body["moon_waxing"] is False
    # The plan carries a moon-window cue alongside the dark window (concrete
    # rise/set time or an all-night flag); shape-checked here, values pinned in
    # the engine tests.
    mw = body["moon_window"]
    assert mw is not None
    assert set(mw) == {"rise_utc", "set_utc", "up_all_night", "down_all_night"}
    assert not (mw["up_all_night"] and mw["down_all_night"])
    # The Moon-as-a-subject half is present and **null** on this night: the
    # crescent never clears the altitude floor while the Sun is down, so there is
    # no session to plan and the card shows nothing extra.
    assert "moon_shoot" in body
    assert body["moon_shoot"] is None

    targets = body["targets"]
    assert targets, "expected a ranked target list"
    # Scores are sorted best-first.
    scores = [t["score"] for t in targets]
    assert scores == sorted(scores, reverse=True)
    # The library target M_42 (ra 83.6 / dec −5.4) is present, deduped from the
    # catalog's M42, and flagged as already targeted with its capture stats.
    already = [t for t in targets if t["already_targeted"]]
    assert any(t["target_safe"] == "M_42" for t in already)
    m42 = next(t for t in already if t["target_safe"] == "M_42")
    assert m42["frames_accepted"] >= 1
    # No *catalog* duplicate is emitted near a library target's position (the
    # fixture's two library targets happen to share M42's coords, so both of
    # those legitimately show — dedup only suppresses the bundled-catalog copy).
    near_m42 = [t for t in targets if abs(t["ra_deg"] - 83.6) < 1.0
                and abs(t["dec_deg"] - (-5.4)) < 1.0]
    assert near_m42 and all(t["already_targeted"] for t in near_m42)
    # The catalog fills in "not yet targeted" candidates too.
    assert any(not t["already_targeted"] for t in targets)
    # A sized catalog candidate carries its "will it fit?" framing hint so the
    # planner can nudge toward mosaic mode pre-capture.
    by_id = {t["id"]: t for t in targets}
    if "M31" in by_id:  # Andromeda is up from London in January
        m31 = by_id["M31"]
        assert m31["size_arcmin"] == 178.0
        assert m31["framing"]["level"] == "mosaic"
        assert "mosaic" in m31["framing"]["text"]
        # …and how big a mosaic, serialized through asdict as a nested dict.
        assert m31["mosaic"]["cols"] == 3
        assert m31["mosaic"]["rows"] == 2
        assert m31["mosaic"]["panels"] == 6
        assert "3×2 mosaic (6 panels)" in m31["mosaic"]["text"]
        # ...and its "how hard for a Seestar?" verdict, so the planner shows
        # difficulty while choosing (serialized through asdict → nested dict).
        assert m31["difficulty"]["level"] == "easy"
        assert m31["difficulty"]["label"] == "Easy"
        assert m31["difficulty"]["text"]


def test_tonight_offers_a_moon_session_when_there_is_one(client, solved_library):
    """The other half of what the plan says about the Moon: it is a *subject*,
    not only interference. Shape-pinned here (what the card reads); the astronomy
    is pinned in ``tests/test_moon_shoot.py``."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_MOON_EVENING}).json()

    shoot = body["moon_shoot"]
    assert shoot is not None
    assert set(shoot) == {"illumination", "waxing", "level", "text",
                          "start_utc", "end_utc", "peak_altitude_deg"}
    # A 46%-lit Moon is the terminator night — the one the feature exists for.
    assert shoot["level"] == "great"
    assert shoot["start_utc"] < shoot["end_utc"]
    assert shoot["peak_altitude_deg"] >= 20.0
    # The card renders this sentence verbatim, so it must name the phase and
    # carry **no** clock time — those render in the viewer's own zone.
    assert "%" in shoot["text"]
    assert ":" not in shoot["text"]


def test_tonight_already_targeted_rows_carry_object_type(client, solved_library):
    # Regression: 'already targeted' rows used to emit type="" / con="", so every
    # owned target bucketed as "Other" (flat 4 h goal) and contradicted the
    # Dashboard "Target progress" card. The already-targeted M_42 must now carry
    # its catalog classification, resolved via the same identify_object path.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["type"] == "nebula"
    assert m42["con"] == "Ori"
    # ...and it agrees with what /api/library-progress reports for the same target.
    prog = client.get("/api/library-progress").json()
    m42_prog = next((r for r in prog if r["safe"] == "M_42"), None)
    if m42_prog is not None:
        assert m42_prog["object_type"] == m42["type"]


def test_tonight_already_targeted_rows_carry_the_framing_verdict(
        client, solved_library):
    """The same regression as the difficulty one below, one field over — and the
    one that costs a night rather than a badge.

    "Needs 3×3 mosaic" is advice about the **mode the scope is set to**, and it
    is set before the session. A *catalog* row of M 42 carries it; an
    already-targeted row did not, so it disappeared the moment the owner shot one
    frame — i.e. before every session after the first, on the one screen they are
    reading while pointing. (The Target page says it, but that card is read the
    morning after, which is the argument `recentre_nudge` is already carried
    here for.)

    Asserted against the *catalog* verdict for the same object in the same
    response where there is one, because the claim is that one object gets one
    answer — and both have to be measured against the same frame field, which the
    webapp's own `identify_object` call (which passes none) could not have given.
    """
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["size_arcmin"] and m42["size_arcmin"] > 0
    assert m42["framing"] is not None
    # M 42 is ~85' — comfortably bigger than a Seestar frame either way.
    assert m42["framing"]["level"] == "mosaic"
    assert m42["mosaic"] is not None and m42["mosaic"]["panels"] >= 2

    # Every catalog row in the same response is judged the same way, so pick one
    # that is sized and check the pair share a rule rather than a literal.
    sized = [t for t in body["targets"]
             if not t["already_targeted"] and t.get("size_arcmin")]
    assert sized, "the fixture needs at least one sized catalog row"
    for t in sized:
        assert (t["framing"] is None) == (t["size_arcmin"] is None)


def test_tonight_stands_the_framing_verdict_down_on_a_mosaic_target(
        client, solved_library, monkeypatch):
    """A target already being shot as a mosaic has answered "will it fit?", and
    quoting it the whole grid's cost from scratch is the misreading the Target
    page's `alreadyAMosaic` clause exists for — which a planner row has no
    picture to anchor. The stand-down is keyed on the newest stacking run's
    canvas spanning more sky than one frame, the engine's own mosaic test."""
    from webapp.routers import plan as plan_router

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    # A 2x2-ish canvas on every target, which is what `target_field_fulls`
    # answers for a target whose newest stack is a mosaic.
    monkeypatch.setattr(plan_router, "_annotate_library_targets",
                        _mosaic_canvas(plan_router._annotate_library_targets))
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["framing"] is None and m42["mosaic"] is None
    assert m42["size_arcmin"] is None
    # Nothing else about the row moved.
    assert m42["type"] == "nebula" and m42["difficulty"] is not None


def _single_pointing_run(data_root, safe: str, *, uncovered_frac: float | None,
                         drift: float = 1.5) -> int:
    """A stack run from **one** pointing whose canvas is a drifted bounding box.

    ``drift`` is how many frame widths/heights the union's bounding box spans:
    1.5 on each axis is 2.25 field-fulls of raw canvas area, which is what a
    night of pointing drift and field rotation produces from a single pointing
    and is well past the planner's 1.3 mosaic line. ``uncovered_frac`` is the
    share of that box no frame reached — the run's own measurement, and the
    thing that says the corners are not sky.
    """
    from seestack.io.library import Library
    from seestack.io.project import StackRunRow
    from tests.webapp.conftest import FRAME_H, FRAME_W

    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            run_id = proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc="2026-05-01T00:00:00Z",
                output_basename="m", fits_path=None, tiff_path=None,
                preview_path=None, n_frames_used=119,
                canvas_h=int(FRAME_H * drift), canvas_w=int(FRAME_W * drift),
                coverage_min=1, coverage_max=119,
                options_json='{"sigma_clip": true}',
                uncovered_frac=uncovered_frac,
            ))
        finally:
            proj.close()
        lib.refresh_target_stats(safe)
        return int(run_id)
    finally:
        lib.close()


def test_tonight_keeps_the_framing_advice_on_a_drifted_single_field(
        client, solved_library):
    """Observer #1095: a single pointing read as up to 2.29 field-fulls of sky,
    so the planner called 46 of the owner's 50 single-field pictures "already a
    mosaic" and stood their framing verdict down — withholding "shoot it in
    mosaic mode" from five big nebulae on the grounds that they were already
    being shot wide. M 42 is the measured case: 119 subs at one pointing, 43.8 %
    of its canvas empty, read as 2.22 fields of sky.

    A canvas is the bounding box of the frames' footprints, so drift and field
    rotation leave corners inside the box and outside every frame. The run
    records what share that is, so the advice no longer turns on it."""
    _single_pointing_run(solved_library, "M_42", uncovered_frac=0.56)

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    # The advice an 85' nebula shot at one pointing exists for, intact.
    assert m42["size_arcmin"] and m42["size_arcmin"] > 0
    assert m42["framing"] is not None and m42["framing"]["level"] == "mosaic"
    assert m42["mosaic"] is not None and m42["mosaic"]["panels"] >= 2
    # …and the scale the goal is read against is the sky with data on it.
    assert m42["field_fulls"] == pytest.approx(1.0, abs=1e-9)


def test_tonight_still_stands_down_on_a_genuine_mosaic_canvas(
        client, solved_library):
    """The guard-rail on the fix above, in the direction that matters more.

    A real 2x2-ish raster whose bounding box is 56 % empty is still well past
    the mosaic line, so a target genuinely being shot wide keeps its stand-down
    and is not asked to plan the grid it is already shooting. The stand-down
    holds before the fix as much as after it, which is exactly the point: a
    correction that talked a real mosaic down into the single-field goal would
    be the failure `webapp/field_fulls.py` exists to prevent, arriving from the
    other side. Only the figure beside it moves (9.0 of bounding box → 3.96 of
    sky with data on it)."""
    _single_pointing_run(solved_library, "M_42", uncovered_frac=0.56, drift=3.0)

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["field_fulls"] == pytest.approx(9.0 * 0.44, abs=1e-6)
    assert m42["framing"] is None and m42["mosaic"] is None
    assert m42["size_arcmin"] is None


def _mosaic_canvas(real):
    """Wrap `_annotate_library_targets` so every row reports a mosaic canvas.

    Cheaper and more honest than faking a 2x2 stack on disk: what is under test
    is what the planner does with the flag, and the flag's own derivation from
    `target_field_fulls` is covered where that function is.
    """
    import dataclasses

    def wrapped(*args, **kwargs):
        return [dataclasses.replace(t, canvas_is_mosaic=True)
                for t in real(*args, **kwargs)]

    return wrapped


def test_tonight_already_targeted_rows_carry_the_difficulty_verdict(
        client, solved_library):
    """The same shape of regression as the object type above, on the other input
    to the goal.

    A *catalog* row has carried its "how hard for a Seestar?" verdict since the
    badge shipped; an already-targeted row did not — so the same object lost its
    verdict the moment the owner started shooting it. Cosmetically that dropped a
    badge; behind the badge it meant this row's readiness hint judged the target
    against the plain per-type goal while the Target page, the Dashboard card and
    "Point here tonight" all judged it against the sharpened one.
    """
    from seestack.objectinfo import identify_object

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    expected = identify_object("M 42").difficulty
    assert expected is not None
    assert m42["difficulty"] == {
        "level": expected.level, "label": expected.label,
        "text": expected.text, "curated": expected.curated,
    }
    # …and it is the same answer /api/library-progress gives for that target, so
    # the two screens cannot quote two goals for one picture.
    prog = client.get("/api/library-progress").json()
    m42_prog = next((r for r in prog if r["safe"] == "M_42"), None)
    if m42_prog is not None:
        assert m42_prog["difficulty"] == m42["difficulty"]


def test_tonight_already_targeted_rows_carry_a_user_set_goal(client, solved_library):
    """A goal the owner set has to reach the planner, or the two screens disagree
    about the same target: Tonight would say "Plenty — try something new" from the
    per-type default while the Target page correctly says "keep going"."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})

    # No goal set → the field is present and null, so the per-type default applies
    # exactly as before.
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["goal_s"] is None

    put = client.put("/api/targets/M_42/integration-goal", json={"goal_s": 12 * 3600.0})
    assert put.status_code == 200
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["goal_s"] == 12 * 3600.0
    # ...and it is the same number /api/library-progress reports for that target.
    prog = client.get("/api/library-progress").json()
    m42_prog = next((r for r in prog if r["safe"] == "M_42"), None)
    if m42_prog is not None:
        assert m42_prog["goal_s"] == m42["goal_s"]

    # A catalog row the user has never shot carries no goal at all.
    catalog_row = next(t for t in body["targets"] if not t["already_targeted"])
    assert catalog_row["goal_s"] is None


def test_tonight_survives_an_unreadable_project_when_reading_goals(
    client, solved_library, monkeypatch
):
    """A project that won't open must cost that row its goal, not the whole plan."""
    from seestack.io.library import Library

    def _boom(self, safe):  # noqa: ANN001
        raise OSError("project is toast")

    monkeypatch.setattr(Library, "open_target", _boom)
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/tonight", params={"when": JAN_EVENING})
    assert r.status_code == 200
    m42 = next(t for t in r.json()["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["goal_s"] is None
    # The pace read shares that same failed open, so it degrades the same way.
    assert m42["recent_pace_s"] is None


def _seed_nights(data_root, safe: str, nights: list[int], *, subs: int = 40) -> None:
    """Give one target ``len(nights)`` capture nights of ``subs`` × 30 s subs, a
    week apart, so it has a measurable recent pace. Mirrors the helper in
    ``test_library_progress.py`` — the two surfaces must agree on the number."""
    from seestack.io.library import Library
    from seestack.io.project import FrameRow

    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            for day in nights:
                base = datetime(2026, 7, day, 22, 0, 0)
                for i in range(subs):
                    ts = base + timedelta(seconds=30 * i)
                    proj.add_frame(FrameRow(
                        source_path=f"/seed/{safe}-{day}-{i}.fit",
                        timestamp_utc=ts.isoformat(),
                        exposure_s=30.0,
                        accept=True,
                    ))
        finally:
            proj.close()
        lib.refresh_target_stats(safe)
    finally:
        lib.close()


def test_tonight_already_targeted_rows_carry_a_recent_pace(client, solved_library):
    """The planner row is where the user picks tonight's target, so it has to be
    able to say "~1 more clear night finishes this" — which needs the target's own
    recent pace, the same figure the Dashboard overview reports."""
    _seed_nights(solved_library, "M_42", [1, 8])
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})

    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    by_safe = {t["target_safe"]: t for t in body["targets"] if t["already_targeted"]}
    # 40 subs × 30 s = 1200 s a night, twice → median 1200 s.
    assert by_safe["M_42"]["recent_pace_s"] == 1200.0
    # ...and it is the same number /api/library-progress reports for that target,
    # so the planner and the Dashboard can never quote different ETAs.
    prog = {r["safe"]: r for r in client.get("/api/library-progress").json()}
    assert prog["M_42"]["recent_pace_s"] == by_safe["M_42"]["recent_pace_s"]

    # A target with a single ingest night has no pace — one session is not a
    # pace, so the row says nothing about nights rather than guessing.
    assert by_safe["NGC_7000"]["recent_pace_s"] is None
    # A catalog row the user has never shot carries none at all.
    catalog_row = next(t for t in body["targets"] if not t["already_targeted"])
    assert catalog_row["recent_pace_s"] is None


def test_usual_night_pace_is_the_median_of_the_targets_that_have_one():
    """The library-wide "your usual pace", from the per-target paces already read.

    Pure arithmetic, so its silences can be pinned without a library: a first-timer
    (nobody has a pace yet) gets ``None`` rather than a guess, and a target whose
    pace could not be measured never drags the median down as a zero."""
    from seestack.nightplan import LibraryTarget

    from webapp.routers.plan import usual_night_pace_s

    def t(pace):
        return LibraryTarget(
            safe="x", name="x", ra_deg=0.0, dec_deg=0.0,
            frames_accepted=0, total_exposure_s=0.0, recent_pace_s=pace,
        )

    # Odd count → the middle value; even → the mean of the middle two.
    assert usual_night_pace_s([t(1200.0), t(3600.0), t(2400.0)]) == 2400.0
    assert usual_night_pace_s([t(1200.0), t(2400.0)]) == 1800.0
    # Targets with no measurable pace are absent from the median, not zeros in it.
    assert usual_night_pace_s([t(None), t(3600.0), t(0.0)]) == 3600.0
    # Nobody has a pace yet: say nothing rather than divide by a guess.
    assert usual_night_pace_s([]) is None
    assert usual_night_pace_s([t(None), t(None)]) is None


def test_tonight_carries_the_owners_usual_clear_night_pace(client, solved_library):
    """A row for a target the owner has *not* started — an oversized one needing a
    mosaic — still needs a pace to answer "can I do that?". The per-target
    ``recent_pace_s`` cannot serve it (a target never shot has none), so the plan
    carries the library-wide median alongside."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})

    # Before any target has two productive nights there is no pace to quote, and
    # the field is null rather than a guessed number.
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["usual_pace_s"] is None

    _seed_nights(solved_library, "M_42", [1, 8])
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    # 40 subs x 30 s = 1200 s a night; M 42 is the only target with a pace, so the
    # library-wide median is its own figure.
    assert body["usual_pace_s"] == 1200.0
    by_safe = {t["target_safe"]: t for t in body["targets"] if t["already_targeted"]}
    assert by_safe["M_42"]["recent_pace_s"] == 1200.0


def test_tonight_without_a_location_still_carries_the_pace_key(client, solved_library):
    """The self-hiding "set a site" payload keeps the same shape, so the frontend
    reads one field rather than branching on whether it exists."""
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["location_source"] == "none"
    assert body["usual_pace_s"] is None


def test_suggest_carries_the_owners_usual_clear_night_pace(client, solved_library):
    """The Dashboard's "Try something new tonight" card shows the same mosaic
    badge as the planner table, so it needs the same pace to hover with."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    assert client.get("/api/plan/suggest",
                      params={"when": JAN_EVENING}).json()["usual_pace_s"] is None

    _seed_nights(solved_library, "M_42", [1, 8])
    body = client.get("/api/plan/suggest", params={"when": JAN_EVENING}).json()
    assert body["usual_pace_s"] == 1200.0
    # ...and it is exactly what /tonight reports, so the two surfaces can never
    # quote different night counts for the same mosaic.
    tonight = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["usual_pace_s"] == tonight["usual_pace_s"]


def test_tonight_reuses_the_cached_per_target_annotation(
    client, solved_library, monkeypatch
):
    """The pace read scans every dated frame of every target, so the planner must
    not redo it on every render — but it must never serve a stale answer either."""
    import seestack.session_recap as session_recap

    calls: list[int] = []
    real = session_recap.recent_night_pace_s

    def _counted(proj, **kw):  # noqa: ANN001
        calls.append(1)
        return real(proj, **kw)

    monkeypatch.setattr(session_recap, "recent_night_pace_s", _counted)
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})

    client.get("/api/plan/tonight", params={"when": JAN_EVENING})
    after_first = len(calls)
    assert after_first > 0
    # Second render of the same unchanged library: served from the cache.
    client.get("/api/plan/tonight", params={"when": JAN_EVENING})
    assert len(calls) == after_first

    # Setting a goal doesn't move the registry signature (it writes project
    # meta), so the cache is dropped explicitly — the user must not have to wait
    # out a TTL to see the goal they just set.
    client.put("/api/targets/M_42/integration-goal", json={"goal_s": 9 * 3600.0})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert len(calls) > after_first
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["goal_s"] == 9 * 3600.0

    # New subs *do* move the signature, so they invalidate it on their own.
    before_seed = len(calls)
    _seed_nights(solved_library, "M_42", [1, 8])
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert len(calls) > before_seed
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["recent_pace_s"] == 1200.0


def test_tonight_min_alt_override_changes_usable_window(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    low = client.get("/api/plan/tonight", params={"when": JAN_EVENING, "min_alt": 10}).json()
    high = client.get("/api/plan/tonight", params={"when": JAN_EVENING, "min_alt": 60}).json()
    assert low["min_altitude_deg"] == 10
    assert high["min_altitude_deg"] == 60
    # A stricter altitude floor can only shrink each target's usable window.
    low_by_id = {t["id"]: t["minutes_above_min_alt"] for t in low["targets"]}
    for t in high["targets"]:
        if t["id"] in low_by_id:
            assert t["minutes_above_min_alt"] <= low_by_id[t["id"]] + 1e-6


def test_tonight_horizon_mask_trims_usable_windows(client, solved_library):
    # A horizon/tree wall raised above the min-altitude floor (but reachable) can
    # only shrink each target's usable window vs. the same plan with no mask, and
    # the response advertises that the mask is active.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    flat = client.get("/api/plan/tonight",
                      params={"when": JAN_EVENING, "min_alt": 20}).json()
    assert flat["horizon_active"] is False

    # A 45° wall across the whole sky. The settings save round-trips the profile.
    saved = client.put("/api/settings",
                       json={"horizon_profile": [[0, 45], [180, 45]]}).json()
    assert saved["horizon_profile"] == [[0.0, 45.0], [180.0, 45.0]]

    walled = client.get("/api/plan/tonight",
                        params={"when": JAN_EVENING, "min_alt": 20}).json()
    assert walled["horizon_active"] is True
    flat_by_id = {t["id"]: t["minutes_above_min_alt"] for t in flat["targets"]}
    for t in walled["targets"]:
        if t["id"] in flat_by_id:
            assert t["minutes_above_min_alt"] <= flat_by_id[t["id"]] + 1e-6
    # At least one target actually lost usable time to the wall (it isn't a no-op).
    assert any(t["minutes_above_min_alt"] < flat_by_id.get(t["id"], 0.0) - 1e-6
               for t in walled["targets"])


def test_settings_sanitises_a_malformed_horizon_profile(client):
    # Garbage points are dropped, azimuth wraps, altitude clamps — the save never
    # 422s and stores a clean, ordered profile.
    body = client.put("/api/settings", json={"horizon_profile": [
        [370, 15], ["bad", "pair"], [90], [45, 200], [180, -3],
    ]}).json()
    assert body["horizon_profile"] == [[10.0, 15.0], [45.0, 90.0], [180.0, 0.0]]
    # An empty profile is valid and inert (the default).
    cleared = client.put("/api/settings", json={"horizon_profile": []}).json()
    assert cleared["horizon_profile"] == []


def test_tonight_rejects_bad_when(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/tonight", params={"when": "not-a-timestamp"})
    assert r.status_code == 422


def test_reference_for_date_lands_on_local_noon():
    # Local solar noon in UTC is 12:00 − lon/15 h: Greenwich noons at 12:00 UTC,
    # 15°E an hour earlier, 30°W two hours later — always on the chosen date.
    from webapp.routers.plan import _reference_for_date

    d = _date(2026, 7, 15)
    assert _reference_for_date(d, 0.0) == datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    assert _reference_for_date(d, 15.0) == datetime(2026, 7, 15, 11, 0, tzinfo=timezone.utc)
    assert _reference_for_date(d, -30.0) == datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc)


def test_tonight_plans_a_chosen_future_date(client, solved_library):
    # A calendar-date pick a few weeks out plans that night's dark window — the
    # same offline computation, just aimed at a different night. The Moon has moved
    # meaningfully by then, so the plan is genuinely date-specific, not "tonight".
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    today = datetime.now(timezone.utc)
    future = (today + timedelta(days=20)).date().isoformat()
    r = client.get("/api/plan/tonight", params={"date": future, "min_alt": 20})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    assert body["dark_window"] is not None
    # generated_utc sits on (or adjacent to, across the noon boundary) the picked date.
    gen = datetime.fromisoformat(body["generated_utc"]).date()
    assert abs((gen - datetime.fromisoformat(future + "T00:00:00").date()).days) <= 1
    assert body["targets"], "expected a ranked target list for the chosen night"


def test_tonight_date_differs_from_today(client, solved_library):
    # Planning a night ~2 weeks out gives a different Moon than tonight (the Moon
    # cycles in ~29.5 days), proving the date actually drove the ephemeris.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    tonight = client.get("/api/plan/tonight").json()
    future = (datetime.now(timezone.utc) + timedelta(days=14)).date().isoformat()
    later = client.get("/api/plan/tonight", params={"date": future}).json()
    # Illumination alone can coincide: two nights either side of a full (or new)
    # Moon are equally lit — on 2026-11-17 both read 0.473 and this failed CI. The
    # phase can't repeat 14 days on, so the lit fraction *with* its direction
    # always differs.
    assert ((tonight["moon_illumination"], tonight["moon_waxing"])
            != (later["moon_illumination"], later["moon_waxing"]))


def test_tonight_rejects_a_far_future_date(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    far = (datetime.now(timezone.utc) + timedelta(days=120)).date().isoformat()
    r = client.get("/api/plan/tonight", params={"date": far})
    assert r.status_code == 422


def test_tonight_accepts_the_pickers_farthest_date_across_the_tz_boundary(client, solved_library):
    # The date picker offers up to `local_today + 60`; for a viewer east of UTC in
    # their local morning that is `UTC_today + 61`. The backend must accept it (one
    # day of slack on the upper bound, mirroring the min) — before the fix the
    # farthest date the app's own picker allowed 422'd for eastern-hemisphere users.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    from webapp.routers.plan import _MAX_LOOKAHEAD_DAYS
    edge = (datetime.now(timezone.utc) + timedelta(days=_MAX_LOOKAHEAD_DAYS + 1)).date().isoformat()
    r = client.get("/api/plan/tonight", params={"date": edge})
    assert r.status_code == 200, r.text
    # One day past the picker's own max is still rejected (the cap still bites).
    beyond = (datetime.now(timezone.utc) + timedelta(days=_MAX_LOOKAHEAD_DAYS + 2)).date().isoformat()
    assert client.get("/api/plan/tonight", params={"date": beyond}).status_code == 422


def test_tonight_rejects_a_past_date(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    past = (datetime.now(timezone.utc) - timedelta(days=10)).date().isoformat()
    r = client.get("/api/plan/tonight", params={"date": past})
    assert r.status_code == 422


def test_tonight_rejects_a_malformed_date(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/tonight", params={"date": "2026-13-40"})
    assert r.status_code == 422


def test_next_session_returns_upcoming_windows_for_a_library_target(client, solved_library):
    # The forward-looking companion to /tonight: for a well-placed library target
    # it returns the next few nights it's shootable, so the Target page can say
    # "…and here's your next good window".
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    assert body["target_has_position"] is True
    assert body["nights_scanned"] >= 1
    wins = body["windows"]
    assert wins, "Orion is well up on January nights from London"
    prev = None
    for w in wins:
        assert w["dark_start_utc"] < w["dark_end_utc"]
        assert w["usable_start_utc"] is not None
        assert w["max_altitude_deg"] > 30.0
        assert w["minutes_above_min_alt"] >= 45.0
        assert 0.0 <= w["moon_illumination"] <= 1.0
        # Chronological (soonest window first).
        if prev is not None:
            assert w["dark_start_utc"] > prev
        prev = w["dark_start_utc"]


def test_next_session_without_location_self_hides(client, solved_library):
    # No configured site and the synth frames carry no SITELAT → no windows to
    # compute, but a clean 200 with an empty list so the card just self-hides.
    r = client.get("/api/plan/next-session/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["windows"] == []


def test_next_session_defaults_to_three_windows(client, solved_library):
    # The default is unchanged by the `want` parameter: every existing caller
    # (and the .ics download) still gets the same three-window answer.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    assert len(r.json()["windows"]) == 3


def test_next_session_want_returns_more_windows_for_a_longer_goal(client, solved_library):
    # A goal that needs 5 more clear nights used to get *no* finish date at all,
    # because the endpoint only ever returned three windows to count against.
    # Asking for more is a bigger slice of the same 14-night scan.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42",
                   params={"when": JAN_EVENING, "want": 5})
    assert r.status_code == 200
    body = r.json()
    wins = body["windows"]
    assert len(wins) == 5
    # Still the same scan, still chronological, and the first three are exactly
    # the ones the default request returns.
    assert body["nights_scanned"] == 14
    assert [w["dark_start_utc"] for w in wins] == sorted(w["dark_start_utc"] for w in wins)
    default = client.get("/api/plan/next-session/M_42",
                         params={"when": JAN_EVENING}).json()["windows"]
    assert [w["dark_start_utc"] for w in wins[:3]] == [w["dark_start_utc"] for w in default]


def test_next_session_want_is_bounded(client, solved_library):
    # Bounded on both ends so one request can't be turned into a long grind, and
    # so "0 windows" can't be asked for. Out-of-range is a 422, not a silent clamp.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    for bad in (0, -1, 9, 1000):
        r = client.get("/api/plan/next-session/M_42",
                       params={"when": JAN_EVENING, "want": bad})
        assert r.status_code == 422, bad
    r = client.get("/api/plan/next-session/M_42",
                   params={"when": JAN_EVENING, "want": 8})
    assert r.status_code == 200
    assert len(r.json()["windows"]) <= 8


def test_next_session_want_does_not_widen_the_scan_horizon(client, solved_library):
    # The 14-night scan stays the real limit: `want` slices what that scan found,
    # it never looks further ahead. Every window returned for the widest ask is
    # still inside the fortnight.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42",
                   params={"when": JAN_EVENING, "want": 8})
    body = r.json()
    start = datetime.fromisoformat(JAN_EVENING)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    horizon = start + timedelta(days=body["nights_scanned"] + 1)
    for w in body["windows"]:
        assert datetime.fromisoformat(w["dark_start_utc"]) < horizon


def test_next_session_unknown_target_404s(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/NOPE_404", params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_next_session_never_rising_target_has_no_windows(client, solved_library):
    # A high altitude floor Orion can't clear from London → no usable window, so
    # the list is empty (the card self-hides) rather than 500-ing.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42",
                   params={"when": JAN_EVENING, "min_alt": 80})
    assert r.status_code == 200
    body = r.json()
    assert body["min_altitude_deg"] == 80
    assert body["windows"] == []


def test_next_session_ics_downloads_a_calendar_for_a_placed_target(client, solved_library):
    # One-tap "Add to calendar": the same upcoming windows, served as an .ics the
    # user's phone/desktop calendar imports.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42/calendar.ics",
                   params={"when": JAN_EVENING})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/calendar")
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "M_42-next-session.ics" in r.headers.get("content-disposition", "")
    body = r.text
    assert body.startswith("BEGIN:VCALENDAR")
    assert "END:VCALENDAR" in body
    assert "BEGIN:VEVENT" in body
    assert "SUMMARY:Image " in body
    assert "DTSTART:" in body and "DTEND:" in body
    # A plain-language, jargon-free description a beginner can act on.
    assert "Bring the Seestar out" in body


def test_next_session_ics_unknown_target_404s(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/NOPE_404/calendar.ics",
                   params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_next_session_ics_without_location_404s(client, solved_library):
    # No site → nothing to add; 404 rather than a blank file (the card hides it).
    r = client.get("/api/plan/next-session/M_42/calendar.ics",
                   params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_next_session_ics_no_window_404s(client, solved_library):
    # An altitude floor Orion can't clear → no window, so the download 404s
    # instead of handing back an event-less calendar.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/next-session/M_42/calendar.ics",
                   params={"when": JAN_EVENING, "min_alt": 80})
    assert r.status_code == 404


def test_best_months_returns_a_seasonal_strip_for_a_library_target(client, solved_library):
    # The plan-ahead companion to /next-session: twelve months of observability
    # for this target, so the Target page can say "a winter target — best Nov–Feb".
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/best-months/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    assert body["target_has_position"] is True
    assert body["year"] == 2026
    months = body["months"]
    assert [m["month"] for m in months] == list(range(1, 13))
    by_month = {m["month"]: m for m in months}
    # Orion (M42) from London: usable in deep winter, not in high summer.
    assert max(by_month[m]["usable_dark_minutes"] for m in (12, 1, 2)) > 60.0
    assert max(by_month[m]["usable_dark_minutes"] for m in (5, 6, 7)) == 0.0


def test_best_months_without_location_self_hides(client, solved_library):
    # No configured site and no SITELAT in the synth frames → empty strip (the UI
    # self-hides) with a clean 200, not a 500.
    r = client.get("/api/plan/best-months/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["months"] == []


def test_best_months_unknown_target_404s(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/best-months/NOPE_404", params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_best_months_rejects_bad_when(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/best-months/M_42", params={"when": "not-a-date"})
    assert r.status_code == 422


def test_moon_returns_an_interference_readout_for_a_library_target(client, solved_library):
    # "Is the Moon going to wash this out tonight?" — one honest verdict + sentence
    # for this target, so the Target page can warn before a clear night is wasted.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/moon/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    assert body["target_has_position"] is True
    moon = body["moon"]
    assert moon is not None
    assert 0.0 <= moon["illumination"] <= 1.0
    assert isinstance(moon["waxing"], bool)
    assert moon["phase_name"]
    assert moon["level"] in ("good", "ok", "poor")
    assert moon["text"]
    assert -90.0 <= moon["moon_altitude_deg"] <= 90.0
    assert 0.0 <= moon["separation_deg"] <= 180.0


def test_moon_without_location_self_hides(client, solved_library):
    # No configured site and no SITELAT in the synth frames → null readout (the
    # card self-hides) with a clean 200, not a 500.
    r = client.get("/api/plan/moon/M_42", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["moon"] is None


def test_moon_unknown_target_404s(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/moon/NOPE_404", params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_moon_rejects_bad_when(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/moon/M_42", params={"when": "not-a-date"})
    assert r.status_code == 422


def test_suggest_without_location_self_hides(client, solved_library):
    # No configured site and the synth frames carry no SITELAT → nothing to
    # suggest, but a clean 200 with an empty list so the card just self-hides.
    r = client.get("/api/plan/suggest", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["suggestions"] == []


def test_suggest_returns_new_showpieces(client, solved_library):
    # "Try something new tonight": with a site set, a few famous, well-placed
    # showpieces the user hasn't captured, each with a plain-language blurb.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/suggest", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    sugg = body["suggestions"]
    assert sugg, "expected some new showpieces up on a January night from London"
    assert len(sugg) <= 3
    # Easiest first, one-frame before mosaic, then best-placed first
    # (ux.md bug 6) — see test_suggest_leads_with_the_easiest_showpieces.
    keys = [({"easy": 0, "moderate": 1, "challenging": 2}[s["difficulty"]["level"]],
             1 if s["mosaic"] else 0, -s["score"]) for s in sugg]
    assert keys == sorted(keys)
    for s in sugg:
        assert s["blurb"]                      # tells the beginner what it is
        assert s["max_altitude_deg"] > 30.0    # genuinely up
        assert s["minutes_above_min_alt"] >= 45.0
        # The library's M_42 (Orion) is "already have it" — never suggested.
        assert not (abs(s["ra_deg"] - 83.6) < 1.0 and abs(s["dec_deg"] + 5.4) < 1.0)


def test_suggest_read_just_before_dawn_self_hides(client, solved_library):
    """Read inside the night, the card scores only the darkness left: with 40
    minutes to dawn nothing clears the 45-minute floor, so it self-hides rather
    than quoting the whole night it was "up" for (Scout 2026-11-01)."""
    from datetime import datetime, timedelta

    from seestack.nightplan import Observer, _find_dark_window

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    window = _find_dark_window(Observer(51.5, -0.13), datetime.fromisoformat(JAN_EVENING))
    assert window is not None
    late = (window.end - timedelta(minutes=40)).isoformat()
    assert client.get("/api/plan/suggest", params={"when": late}).json()["suggestions"] == []
    # Two hours out it still suggests, and never more time than is left.
    early = (window.end - timedelta(minutes=120)).isoformat()
    sugg = client.get("/api/plan/suggest", params={"when": early}).json()["suggestions"]
    assert sugg
    assert all(s["minutes_above_min_alt"] <= 120.0 for s in sugg)


def test_suggest_ics_downloads_a_calendar_for_a_showpiece(client, solved_library):
    # One-tap "Add to calendar" for a *suggested* (not-yet-captured) target.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/suggest/M81/calendar.ics", params={"when": JAN_EVENING})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/calendar")
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "M81-next-session.ics" in r.headers.get("content-disposition", "")
    body = r.text
    assert body.startswith("BEGIN:VCALENDAR")
    assert "BEGIN:VEVENT" in body
    assert "SUMMARY:Image Bode's Galaxy" in body
    assert "Bring the Seestar out" in body


def test_suggest_ics_non_showpiece_id_404s(client, solved_library):
    # M1 is a real catalog object but NOT on the showpiece whitelist — the .ics is
    # only meant to back the suggestion card, so it 404s rather than calendaring
    # an arbitrary catalog row.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    assert client.get("/api/plan/suggest/M1/calendar.ics",
                      params={"when": JAN_EVENING}).status_code == 404
    assert client.get("/api/plan/suggest/NOPE_404/calendar.ics",
                      params={"when": JAN_EVENING}).status_code == 404


def test_suggest_ics_without_location_404s(client, solved_library):
    # No site → nothing to add; 404 rather than a blank file (the card hides it).
    r = client.get("/api/plan/suggest/M81/calendar.ics", params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_tonight_detects_site_from_fits_header(tmp_path: Path, monkeypatch):
    """With no configured site, the planner sniffs SITELAT/SITELONG from a frame."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fastapi.testclient import TestClient
    from synth import write_seestar_fits

    from seestack.io.library import Library
    from seestack.io.scanner import scan_and_organize
    from webapp.main import create_app

    data_root = tmp_path / "data"
    incoming = data_root / "incoming" / "M_13"
    incoming.mkdir(parents=True)
    for i in range(2):
        write_seestar_fits(
            incoming / f"frame_{i:03d}.fit", add_wcs=True,
            ra_center_deg=250.4, dec_center_deg=36.5,
            site_lat=48.0, site_lon=11.0, seed=200 + i,
        )
    lib = Library.open_or_create(data_root / "library")
    try:
        scan_and_organize(lib, data_root / "incoming", copy_to_cache=False)
    finally:
        lib.close()

    monkeypatch.setenv("ASTROSTACK_DATA", str(data_root))
    app = create_app()
    with TestClient(app) as c:
        c.put("/api/settings", json={"watcher_enabled": False})
        body = c.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert body["location_source"] == "fits"
    assert abs(body["observer"]["lat_deg"] - 48.0) < 1e-6
    assert abs(body["observer"]["lon_deg"] - 11.0) < 1e-6


# ---- "Best use of your scope right now" (/api/plan/best-tonight) -------------

# Around M 42's transit from London — the one library target these fixtures have.
JAN_MIDNIGHT = "2026-01-16T00:00:00+00:00"


def test_best_tonight_ranks_the_users_own_targets(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/best-tonight",
                      params={"when": JAN_MIDNIGHT, "min_alt": 20}).json()
    assert body["location_source"] == "settings"
    assert body["observer"]["lat_deg"] == 51.5
    assert body["dark_now"] is True
    assert body["dark_minutes_left"] > 0
    pick = next(p for p in body["picks"] if p["safe"] == "M_42")
    # It only ever ranks the user's *own* targets — never the bundled catalog.
    owned = {t["safe_name"] for t in client.get("/api/targets").json()}
    assert {p["safe"] for p in body["picks"]} <= owned
    assert pick["altitude_now_deg"] is not None
    assert 0.0 < pick["noise_gain"] <= 1.0
    assert "M_42" in pick["reason"]
    assert "up right now" in pick["reason"]


def test_best_tonight_without_location_still_answers_the_depth_half(client, solved_library):
    """No site configured and no SITELAT in the synth headers: rather than 500 or
    go blank, it ranks on "would more subs help?" and says the placement is
    unknown."""
    body = client.get("/api/plan/best-tonight", params={"when": JAN_MIDNIGHT}).json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["dark_now"] is False
    assert body["picks"], "the depth-only half is still worth answering"
    assert all(p["altitude_now_deg"] is None for p in body["picks"])
    # Said once on the answer, not repeated inside every pick's own sentence.
    assert "Set your location in Settings" in body["note"]
    assert all("Set your location" not in p["reason"] for p in body["picks"])


def test_best_tonight_honours_the_limit_and_rejects_a_bad_when(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/best-tonight",
                      params={"when": JAN_MIDNIGHT, "min_alt": 20, "limit": 1}).json()
    assert len(body["picks"]) <= 1
    assert client.get("/api/plan/best-tonight",
                      params={"when": "not-a-time"}).status_code == 422


def test_a_best_tonight_mosaic_pick_speaks_its_depth_per_panel(
        client, solved_library):
    """End-to-end: the one claim on the card that decides whether to point there
    has to be readable per *panel*, so the scale has to survive the whole way
    out — and the sentence is built server-side, so this is the only place it
    can be corrected.

    Both cards that show it (``PointHereTonightCard``, ``WorthMoreTimeList``)
    print ``reason`` verbatim, so a target total reaching the browser is a target
    total shown to the owner: on a 2x2 that is 4x what any patch of sky received,
    and he shoots 5x5, 10x10 and 12x8 rasters.
    """
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0)

    body = client.get("/api/plan/best-tonight",
                      params={"when": JAN_MIDNIGHT, "min_alt": 20}).json()
    pick = next(p for p in body["picks"] if p["safe"] == "M_42")
    assert pick["field_fulls"] == 4.0
    # The fixture's own integration is 30 s of synth subs, so a quarter of it is
    # seconds a panel — the branch that says so in words and keeps the total in
    # the parentheses. (Which depth the fixture lands on is pinned exactly in
    # `tests/test_nightplan.py`; what this test is for is that the scale reaches
    # the sentence at all rather than being dropped on the way out.)
    assert ("you've barely started on a typical part of it "
            "(30 s in total, spread over about 4 fields of sky)") in pick["reason"]
    # The placement half of the sentence is untouched.
    assert "up right now" in pick["reason"]
    # …and so is the percentage: it is already per panel (the F cancels), so it
    # is still computed from, and agrees with, the totals the row carries.
    assert 0.0 < pick["noise_gain"] <= 1.0
    assert f"about {round(pick['noise_gain'] * 100)}%" in pick["reason"]


def test_a_best_tonight_mosaic_pick_ranks_by_its_measured_median_depth(
        client, solved_library):
    """End-to-end: the newest stack run's ``coverage_median_depth`` reaches the
    planner as ``depth_fulls`` (``n_frames_used ÷ median``), so an uneven
    raster's typical part — not its canvas mean — is what the row's gain and
    sentence describe. 1200 subs over a median pixel of 30 is 40 "typical
    parts" on a canvas of 4 fields of sky: the thin majority of the picture."""
    from seestack import nightplan as np_plan

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0, coverage_median_depth=30.0)

    body = client.get("/api/plan/best-tonight",
                      params={"when": JAN_MIDNIGHT, "min_alt": 20}).json()
    pick = next(p for p in body["picks"] if p["safe"] == "M_42")
    total_s = next(t["total_exposure_s"] for t in client.get("/api/targets").json()
                   if t["safe_name"] == "M_42")
    measured = round(np_plan._panel_noise_gain(total_s, 4.0, 40.0), 3)
    assert pick["noise_gain"] == measured
    assert measured != round(np_plan.noise_gain_from_more_time(total_s), 3)
    assert f"about {round(pick['noise_gain'] * 100)}%" in pick["reason"]


def test_target_depth_fulls_reads_the_newest_stacking_runs_median(
        solved_library):
    """``None`` with no stack or no median recorded (the planner then keeps the
    area ratio), ``n_frames_used ÷ median`` once one is, clamped to ``>= 1``."""
    from seestack.io.library import Library
    from webapp.field_fulls import target_depth_fulls

    def read() -> float | None:
        lib = Library.open_or_create(solved_library / "library")
        try:
            proj = lib.open_target("M_42")
            try:
                return target_depth_fulls(proj)
            finally:
                proj.close()
        finally:
            lib.close()

    assert read() is None
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0)
    assert read() is None
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0, coverage_median_depth=30.0,
                         when="2026-01-11T00:00:00Z")
    assert read() == 40.0
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0, coverage_median_depth=5000.0,
                         when="2026-01-12T00:00:00Z")
    assert read() == 1.0


def test_a_best_tonight_single_field_pick_still_quotes_its_total(
        client, solved_library):
    """The ordinary case, and the one that makes the field safe to add: nothing
    stacked, nothing measured, so the sentence says what it always has."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/best-tonight",
                      params={"when": JAN_MIDNIGHT, "min_alt": 20}).json()
    assert body["picks"], "something of the owner's is up at Orion's transit"
    for pick in body["picks"]:
        assert "field_fulls" in pick and pick["field_fulls"] is None
        assert "typical part" not in pick["reason"]
        assert "fields of sky" not in pick["reason"]


def test_best_tonight_goes_quiet_when_nothing_is_up(client, solved_library):
    """A floor nothing clears leaves an empty list, so the card can just hide
    itself instead of recommending something that isn't there."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/best-tonight",
                      params={"when": JAN_MIDNIGHT, "min_alt": 80}).json()
    assert body["picks"] == []


# --- "Nudge it this way, before you start" ---------------------------------- #
#
# The framing verdict on a finished picture already says *which way* to move the
# scope next time — but on the card you read the morning after. The planner is
# the screen you read while pointing, so the nudge is repeated there.

def _add_stack_run(data_root, safe: str, *, ra: float, dec: float,
                   w: int = 4000, h: int = 3000, arcsec_per_px: float = 3.0,
                   when: str = "2026-05-01T00:00:00Z") -> int:
    """Register a stack run whose master FITS carries a TAN WCS centred on
    (ra, dec) — the geometry the framing verdict reads, as in production."""
    import numpy as np
    from astropy.io import fits

    from seestack.io.library import Library
    from seestack.io.project import StackRunRow

    lib = Library.open_or_create(data_root / "library")
    try:
        tdir = Path(lib.target_dir(lib.find_target(safe)))
        fits_path = tdir / f"plan_framing_{ra}_{dec}_{when[:10]}.fits"
        hdu = fits.PrimaryHDU(data=np.zeros((3, h, w), dtype=np.float32))
        hdr = hdu.header
        hdr["CTYPE1"] = "RA---TAN"
        hdr["CTYPE2"] = "DEC--TAN"
        hdr["CRPIX1"] = w / 2 + 0.5
        hdr["CRPIX2"] = h / 2 + 0.5
        hdr["CRVAL1"] = ra
        hdr["CRVAL2"] = dec
        hdr["CD1_1"] = -arcsec_per_px / 3600.0
        hdr["CD1_2"] = 0.0
        hdr["CD2_1"] = 0.0
        hdr["CD2_2"] = arcsec_per_px / 3600.0
        hdu.writeto(fits_path, overwrite=True)
        # A real stack always writes a preview beside its master, and the library
        # registry records the newest one — which is what tells the cached
        # planner roll-up that a *new* picture has landed. Registering a run
        # without one would be a fixture that never happens in production.
        preview_path = fits_path.with_name(f"{fits_path.stem}_preview.png")
        preview_path.write_bytes(b"\x89PNG\r\n\x1a\n")

        proj = lib.open_target(safe)
        try:
            run_id = proj.add_stack_run(StackRunRow(
                id=None, timestamp_utc=when,
                output_basename=f"master_{when[:10]}", fits_path=str(fits_path),
                tiff_path=None, preview_path=str(preview_path), n_frames_used=3,
                canvas_h=h, canvas_w=w, coverage_min=1, coverage_max=3,
                options_json="{}",
            ))
        finally:
            proj.close()
        lib.refresh_target_stats(safe)
        return run_id
    finally:
        lib.close()


def _tonight_rows(client) -> dict:
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    return {t["target_safe"]: t for t in body["targets"] if t["already_targeted"]}


def test_tonight_row_says_which_way_to_nudge_after_a_badly_framed_picture(
    client, solved_library
):
    """M 42's last picture was pointed 1° north of it, so half the nebula ran off
    the bottom. The planner row now says to move south *before* the next session,
    in the same words the finished picture's card uses."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    run_id = _add_stack_run(solved_library, "M_42", ra=83.822, dec=-5.391 + 1.0)

    row = _tonight_rows(client)["M_42"]
    nudge = row["recentre_nudge"]
    assert nudge is not None
    assert nudge["direction"] == "south"
    assert nudge["degrees"] == pytest.approx(1.0, abs=0.05)
    assert nudge["short"] == "1.0° south"
    assert "nudge your Seestar about 1.0° south" in nudge["text"]

    # …and it is *the same* advice the picture's own card gives, so the two
    # screens can never disagree about which way to move the scope.
    card = client.get(f"/api/targets/M_42/stack-runs/{run_id}/framing").json()
    assert card["nudge"] == nudge


def test_tonight_row_stays_silent_when_the_last_picture_was_well_framed(
    client, solved_library
):
    """A centred picture needs no advice, and a target with no picture at all has
    nothing to go on — both say nothing rather than inventing a direction."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _add_stack_run(solved_library, "M_42", ra=83.822, dec=-5.391)

    rows = _tonight_rows(client)
    assert rows["M_42"]["recentre_nudge"] is None
    assert rows["NGC_7000"]["recentre_nudge"] is None       # never stacked
    catalog_row = next(
        t for t in client.get("/api/plan/tonight",
                              params={"when": JAN_EVENING}).json()["targets"]
        if not t["already_targeted"])
    assert catalog_row["recentre_nudge"] is None


def test_tonight_row_follows_the_newest_picture_not_an_old_one(
    client, solved_library
):
    """A verdict from three sessions ago must never contradict a re-pointed one:
    once the scope has been moved and a well-framed picture stacked, the row goes
    quiet even though the badly-framed run is still in the history."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _add_stack_run(solved_library, "M_42", ra=83.822, dec=-5.391 + 1.0,
                   when="2026-05-01T00:00:00Z")
    assert _tonight_rows(client)["M_42"]["recentre_nudge"] is not None

    _add_stack_run(solved_library, "M_42", ra=83.822, dec=-5.391,
                   when="2026-06-01T00:00:00Z")
    assert _tonight_rows(client)["M_42"]["recentre_nudge"] is None


def test_tonight_row_follows_a_new_picture_even_within_one_second(
    client, solved_library
):
    """…and it must not depend on the clock. The planner row is cached behind the
    library registry's signature, and ``last_activity_utc`` is written at
    one-second granularity — so a re-stack that adds no accepted frames and lands
    inside the same second as the previous registry write moves nothing the
    signature used to look at. The row then went on quoting the *older* picture
    for a whole 60 s TTL: telling someone to nudge a scope they had already
    moved. Reproduced by pinning the stamp back to what it was."""
    from seestack.io.library import Library

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _add_stack_run(solved_library, "M_42", ra=83.822, dec=-5.391 + 1.0,
                   when="2026-05-01T00:00:00Z")
    assert _tonight_rows(client)["M_42"]["recentre_nudge"] is not None

    lib = Library.open_or_create(solved_library / "library")
    try:
        stamp = lib.find_target("M_42").last_activity_utc
    finally:
        lib.close()
    _add_stack_run(solved_library, "M_42", ra=83.822, dec=-5.391,
                   when="2026-06-01T00:00:00Z")
    lib = Library.open_or_create(solved_library / "library")
    try:
        lib._conn.execute(
            "UPDATE targets SET last_activity_utc = ? WHERE safe_name = ?",
            (stamp, "M_42"))
        lib._conn.commit()
    finally:
        lib.close()

    assert _tonight_rows(client)["M_42"]["recentre_nudge"] is None


# ---------------------------------------------------------------------------
# "Plan my week" — /api/plan/week
# ---------------------------------------------------------------------------

def test_plan_week_says_which_of_my_targets_on_which_night(client, solved_library):
    """The cross-target, multi-night answer none of the other planners give.

    /tonight ranks everything for tonight, /best-tonight ranks your own targets
    right now, /next-session plans one target forward. This says "of the targets
    you've already started, here's the best one for each of the next few nights,
    and here's each one's own best night".
    """
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/week", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()

    assert body["location_source"] == "settings"
    assert body["observer"] is not None
    assert body["nights_scanned"] == 7
    assert body["n_targets_with_position"] >= 1
    assert body["n_targets_considered"] >= 1

    nights = body["nights"]
    assert nights, "January from London always has darkness"
    assert len(nights) <= 7
    dates = [n["date"] for n in nights]
    assert dates == sorted(dates)                 # chronological
    assert len(dates) == len(set(dates))          # one entry per night

    placed = [n for n in nights if n["best"] is not None]
    assert placed, "Orion is well up on January nights from London"
    for n in placed:
        assert n["dark_start_utc"] < n["dark_end_utc"]
        assert n["dark_minutes"] > 0
        assert 0.0 <= n["moon_illumination"] <= 1.0
        assert n["n_usable"] >= 1
        best = n["best"]
        assert best["safe"] and best["name"]
        assert best["max_altitude_deg"] > 30.0
        assert best["minutes_above_min_alt"] >= 45.0
        assert best["usable_start_utc"] < best["usable_end_utc"]
        # The nightly pick really is the best-scoring one that night.
        assert best["score"] > 0.0

    # …and every target that showed up at all has a single named best night,
    # which is one of the nights actually returned.
    assert body["targets"]
    for t in body["targets"]:
        assert t["date"] in dates
        assert t["minutes_above_min_alt"] >= 45.0
    per_target_dates = [t["date"] for t in body["targets"]]
    assert per_target_dates == sorted(per_target_dates)


def test_plan_week_says_when_one_of_my_targets_is_back(client, solved_library):
    """"It's back": M 42's position, from London, clears the floor again in the first days
    of October after a summer out of reach — the week payload names it once,
    with what he already has on it, and on a January week (up every night) it
    names nothing. A site-less install gets the empty list, not a missing key."""
    assert client.get("/api/plan/week").json()["returning"] == []
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/week",
                      params={"when": "2026-09-26T20:00:00+00:00"}).json()
    rows = body["returning"]
    # The fixture solves both of its targets to M 42's position, so both are
    # back on the same night — soonest first, then most-kept, then by name.
    assert sorted(r["name"] for r in rows) == ["M_42", "NGC_7000"]
    assert len({r["date"] for r in rows}) == 1
    row = rows[0]
    assert row["date"] in [n["date"] for n in body["nights"]]
    assert row["total_exposure_s"] > 0
    assert row["minutes_above_min_alt"] >= 45.0
    assert {"field_fulls", "depth_fulls"} <= row.keys()
    jan = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    assert jan["returning"] == []


def test_plan_week_picks_carry_the_framing_verdict(client, solved_library):
    """The week table's "Point at" column names a target for each of the nights
    ahead, and mosaic mode is set on the scope **before** a session — so the
    card that plans seven sessions said what to point at and nothing about how
    to shoot it. The same gap `/tonight`'s already-shot rows were given the
    verdict to close, one card over on the same page.

    Asserted against `/tonight`'s own answer for the same target rather than
    against literals: the two cards sit on one screen, so the claim is that they
    cannot badge one object two ways — which includes being measured against the
    same frame field.
    """
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    tonight = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    row = next(t for t in tonight["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert row["framing"] is not None and row["framing"]["level"] == "mosaic"

    body = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    picks = [n["best"] for n in body["nights"] if n["best"] is not None]
    assert picks, "Orion is well up on January nights from London"
    m42_picks = [p for p in picks if p["safe"] == "M_42"]
    assert m42_picks, "the fixture's M 42 should be placeable"
    for pick in m42_picks:
        assert pick["framing"] == row["framing"]
        assert pick["mosaic"] == row["mosaic"]


def test_plan_week_stands_the_framing_verdict_down_on_a_mosaic_target(
        client, solved_library, monkeypatch):
    """The same stand-down the tonight row carries, applied by the same rule
    rather than by a second copy of it: a target already being shot as a mosaic
    has answered "will it fit in one frame?"."""
    from webapp.routers import plan as plan_router

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    monkeypatch.setattr(plan_router, "_annotate_library_targets",
                        _mosaic_canvas(plan_router._annotate_library_targets))
    body = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    picks = [n["best"] for n in body["nights"] if n["best"] is not None]
    assert picks
    assert all(p["framing"] is None and p["mosaic"] is None for p in picks)
    # Nothing else about the pick moved.
    assert all(p["safe"] and p["score"] > 0.0 for p in picks)


def _add_mosaic_of_m42(data_root, name="M 42 (mosaic)", ra=83.6, dec=-5.4):  # noqa: ANN001, ANN202
    """A separate mosaic target of the fixture's M 42 — what the Seestar's own
    ``M_42_mosaic_sub/`` folder becomes under the naming convention."""
    from seestack.io.library import Library
    from seestack.io.project import FrameRow

    lib = Library.open_or_create(data_root / "library")
    try:
        entry, proj = lib.open_or_create_target(name)
        try:
            for i in range(4):
                proj.add_frame(FrameRow(
                    source_path=f"/data/incoming/{entry.safe_name}/Light_{i:03d}.fit",
                    exposure_s=10.0, ra_center_deg=ra, dec_center_deg=dec,
                ))
        finally:
            proj.close()
        lib.refresh_target_stats(entry.safe_name)
    finally:
        lib.close()
    return entry.safe_name


def test_tonight_and_the_week_name_the_mosaic_a_single_field_already_has(
        client, solved_library):
    """A single field of something bigger than one frame is told "Needs 3×3
    mosaic" on both planner cards — but for a heavy mosaic user that session is
    usually already shot: the Seestar files it as its own ``"<T> (mosaic)"``
    target. The verdict stays (the object really is bigger than this field);
    the rows now also carry *which* mosaic he has, the same answer the Target
    page's ``mosaic_companion`` gives, so the badge can point at it."""
    mosaic_safe = _add_mosaic_of_m42(solved_library)
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})

    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["framing"] is not None and m42["framing"]["level"] == "mosaic"
    assert m42["mosaic_companion"] == "M 42 (mosaic)"
    # The same answer the Target page serves for this target.
    detail = client.get("/api/targets/M_42").json()
    assert detail["mosaic_companion"]["name"] == m42["mosaic_companion"]
    # A mosaic is never told it has a mosaic, and catalog rows carry nothing.
    mosaic_row = next(t for t in body["targets"]
                      if t["already_targeted"] and t["target_safe"] == mosaic_safe)
    assert mosaic_row["mosaic_companion"] is None
    assert all(t["mosaic_companion"] is None for t in body["targets"]
               if not t["already_targeted"])

    week = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    picks = [n["best"] for n in week["nights"] if n["best"] is not None]
    assert picks
    # Every pick carries the field, and it is the same answer the tonight row
    # for that target gives — the two cards sit on one page. (On this fixture
    # the week's pick is the mosaic itself, the deeper of the two same-sky
    # twins; the single-field pick is pinned in `tests/test_nightplan.py`.)
    rows = {t["target_safe"]: t for t in body["targets"] if t["already_targeted"]}
    for pick in picks:
        assert pick["mosaic_companion"] == rows[pick["safe"]]["mosaic_companion"]


def test_an_unstacked_mosaic_target_is_not_told_it_needs_a_mosaic(
        client, solved_library):
    """Dogfood 2026-10-28: "Plan my week" badged a 2×2 mosaic target "Needs 3×3
    mosaic" — about itself. The stand-down was keyed on the newest stack's
    canvas alone, and a mosaic nobody has stacked yet has none; with
    `auto_stack` off that is every mosaic the owner has just shot. The Seestar's
    own ``<T>_mosaic_sub/`` folder names it a mosaic before any stack does, so
    both planner cards stand the verdict down on the name too — while the
    single field of the same object keeps it, pointing at this mosaic."""
    mosaic_safe = _add_mosaic_of_m42(solved_library)
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})

    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    rows = {t["target_safe"]: t for t in body["targets"] if t["already_targeted"]}
    mosaic_row = rows[mosaic_safe]
    assert mosaic_row["framing"] is None and mosaic_row["mosaic"] is None
    assert mosaic_row["size_arcmin"] is None
    # The single field is still told, and told which mosaic it has.
    assert rows["M_42"]["framing"]["level"] == "mosaic"
    assert rows["M_42"]["mosaic_companion"] == "M 42 (mosaic)"

    week = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    picks = [n["best"] for n in week["nights"]
             if n["best"] is not None and n["best"]["safe"] == mosaic_safe]
    assert picks, "the fixture's week should pick the mosaic on some night"
    assert all(p["framing"] is None and p["mosaic"] is None for p in picks)


def test_planner_rows_carry_no_mosaic_companion_without_one(client, solved_library):
    """No mosaic of this object (or only another object's) → ``None``, so the
    badge is exactly what it was."""
    _add_mosaic_of_m42(solved_library, name="M 31 (mosaic)", ra=10.68, dec=41.27)
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    m42 = next(t for t in body["targets"]
               if t["already_targeted"] and t["target_safe"] == "M_42")
    assert m42["framing"] is not None
    assert m42["mosaic_companion"] is None


def test_a_mosaic_canvas_carries_no_mosaic_companion(
        client, solved_library, monkeypatch):
    """The stand-down that drops the framing verdict on a target already shot
    as a mosaic drops the companion with it — there is no advice left for it
    to change."""
    from webapp.routers import plan as plan_router

    _add_mosaic_of_m42(solved_library)
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    monkeypatch.setattr(plan_router, "_annotate_library_targets",
                        _mosaic_canvas(plan_router._annotate_library_targets))
    body = client.get("/api/plan/tonight", params={"when": JAN_EVENING}).json()
    assert all(t["mosaic_companion"] is None for t in body["targets"])
    week = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    assert all(n["best"]["mosaic_companion"] is None
               for n in week["nights"] if n["best"] is not None)


def test_plan_week_without_location_self_hides(client, solved_library):
    """No site configured and no SITELAT in the frames → a clean, empty 200 so
    the card hides itself and the UI can explain why."""
    r = client.get("/api/plan/week", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["nights"] == []
    assert body["targets"] == []


def test_plan_week_honours_nights_and_rejects_bad_input(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/week", params={"when": JAN_EVENING, "nights": 3})
    assert r.status_code == 200
    body = r.json()
    assert body["nights_scanned"] == 3
    assert len(body["nights"]) <= 3

    assert client.get("/api/plan/week", params={"nights": 0}).status_code == 422
    assert client.get("/api/plan/week", params={"nights": 99}).status_code == 422
    assert client.get("/api/plan/week", params={"when": "not-a-time"}).status_code == 422


def test_plan_week_is_cached_but_only_for_the_same_question(client, solved_library):
    """A week is seven dark-window searches — measured ~1 s for a London site, and
    flat in library size because ``plan_week`` batches the targets. A second of
    ephemeris on every render of the card is still a second, so the answer is
    cached behind the shared registry-signature cache.

    What the cache must *not* do is answer a different question: the signature
    carries the altitude floor, the night count, the site and the library, so
    changing any of them recomputes rather than serves.
    """
    from seestack import nightplan as np_plan

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    params = {"when": JAN_EVENING}

    first = client.get("/api/plan/week", params=params)
    assert first.status_code == 200

    calls = {"n": 0}
    real = np_plan.plan_week

    def _counted(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    import webapp.routers.plan as plan_router
    original = plan_router.plan_week
    plan_router.plan_week = _counted
    try:
        # Same question, same reference instant → served, not recomputed.
        again = client.get("/api/plan/week", params=params)
        assert again.status_code == 200
        assert calls["n"] == 0
        assert again.json() == first.json()

        # A different floor is a different question.
        assert client.get("/api/plan/week",
                          params={**params, "min_alt": 55}).status_code == 200
        assert calls["n"] == 1
        # …and so is a different number of nights.
        assert client.get("/api/plan/week",
                          params={**params, "nights": 3}).status_code == 200
        assert calls["n"] == 2
    finally:
        plan_router.plan_week = original


def test_the_week_cache_notices_a_target_getting_deeper(client, solved_library):
    """A night's capture changes *which* targets a big library gets planned for,
    without adding a target or moving one — because the ``WEEK_MAX_TARGETS`` cap
    selects the most-shot ones. A signature carrying only names and positions
    would go on serving the old selection, so depth is part of it too.
    """
    from seestack import nightplan as np_plan
    from seestack.io.library import Library

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    params = {"when": JAN_EVENING}
    assert client.get("/api/plan/week", params=params).status_code == 200

    calls = {"n": 0}
    real = np_plan.plan_week

    def _counted(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    import webapp.routers.plan as plan_router
    original = plan_router.plan_week
    plan_router.plan_week = _counted
    try:
        assert client.get("/api/plan/week", params=params).status_code == 200
        assert calls["n"] == 0                       # still the same question

        # A night's capture on one target: more accepted subs, so more integration
        # — but no new target and no new position. The accepted count moves the
        # *inner* `_library_targets` cache (it is in `registry_signature`); the
        # week's own signature only notices because depth is in it too, which is
        # what this pins.
        lib = Library.open_or_create(solved_library / "library")
        try:
            safe = lib.list_targets()[0].safe_name
            lib._conn.execute(
                "UPDATE targets SET total_exposure_s = COALESCE(total_exposure_s, 0) + 3600,"
                " n_frames_accepted = COALESCE(n_frames_accepted, 0) + 120"
                " WHERE safe_name = ?", (safe,))
            lib._conn.commit()
        finally:
            lib.close()

        assert client.get("/api/plan/week", params=params).status_code == 200
        assert calls["n"] == 1
    finally:
        plan_router.plan_week = original


def test_the_week_cache_notices_a_mosaic_companion_arriving(client, solved_library):
    """A "<T> (mosaic)" target whose subs have not located yet adds no planned
    target and moves none — but it changes what the single field's pick says.
    So the companion is in the week's own signature, or the card would keep
    saying "Needs 3×3 mosaic" for a whole TTL."""
    import webapp.routers.plan as plan_router

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    params = {"when": JAN_EVENING}
    assert client.get("/api/plan/week", params=params).status_code == 200

    calls = {"n": 0}
    real = plan_router.plan_week

    def _counted(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        calls["n"] += 1
        return real(*a, **kw)

    plan_router.plan_week = _counted
    try:
        assert client.get("/api/plan/week", params=params).status_code == 200
        assert calls["n"] == 0
        # Matched by the convention's name, with no solved position of its own.
        from seestack.io.scanner import mosaic_target_name

        name = mosaic_target_name("M_42")
        _add_mosaic_of_m42(solved_library, name=name, ra=None, dec=None)
        tonight = client.get("/api/plan/tonight", params=params).json()
        m42 = next(t for t in tonight["targets"]
                   if t["already_targeted"] and t["target_safe"] == "M_42")
        assert m42["mosaic_companion"] == name
        assert client.get("/api/plan/week", params=params).status_code == 200
        assert calls["n"] == 1
    finally:
        plan_router.plan_week = real


def test_plan_week_min_alt_narrows_what_qualifies(client, solved_library):
    """A high altitude floor is honoured, exactly as the other planners honour it
    — a beginner with trees isn't told to shoot something at 20°."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    low = client.get("/api/plan/week",
                     params={"when": JAN_EVENING, "min_alt": 10}).json()
    high = client.get("/api/plan/week",
                      params={"when": JAN_EVENING, "min_alt": 80}).json()
    assert low["min_altitude_deg"] == 10
    assert high["min_altitude_deg"] == 80
    # Nothing from London clears 80° except targets near the zenith.
    assert sum(n["n_usable"] for n in high["nights"]) <= \
        sum(n["n_usable"] for n in low["nights"])
    assert all(n["best"] is None for n in high["nights"])


# ---------------------------------------------------------------------------
# "Add this week to your calendar" — /api/plan/week/calendar.ics
# ---------------------------------------------------------------------------

def test_plan_week_ics_downloads_one_event_per_planned_night(client, solved_library):
    """The card says "Saturday is your M 42 night"; this is what stops the user
    having to remember it. One event per night that has a pick, titled with what
    to point at."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    plan = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    placed = [n for n in plan["nights"] if n["best"] is not None]
    assert placed, "Orion is well up on January nights from London"

    r = client.get("/api/plan/week/calendar.ics", params={"when": JAN_EVENING})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/calendar")
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "astrostack-week.ics" in r.headers.get("content-disposition", "")

    body = r.text
    assert body.startswith("BEGIN:VCALENDAR")
    assert body.rstrip().endswith("END:VCALENDAR")
    # Exactly the nights that had a pick — never an event saying "nothing is
    # well placed", and never a night the card didn't show.
    assert body.count("BEGIN:VEVENT") == len(placed)
    assert "SUMMARY:Image " in body
    assert "Bring the Seestar out" in body   # the same jargon-free wording


def test_plan_week_ics_events_match_the_card_that_offers_them(client, solved_library):
    """The calendar and the card are the same plan, so they cannot disagree about
    which night, which target, or what time to start."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    plan = client.get("/api/plan/week", params={"when": JAN_EVENING}).json()
    body = client.get("/api/plan/week/calendar.ics",
                      params={"when": JAN_EVENING}).text

    for night in plan["nights"]:
        best = night["best"]
        if best is None:
            continue
        start = datetime.fromisoformat(best["usable_start_utc"])
        end = datetime.fromisoformat(best["usable_end_utc"])
        assert f"DTSTART:{start.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}" in body
        assert f"DTEND:{end.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}" in body
        assert best["name"] in body


def test_plan_week_ics_reuses_the_next_session_uid_so_a_night_is_never_doubled(
        client, solved_library):
    """Adding the week *and* a target's next session must update one calendar
    entry for a shared night, not create two. Both build the UID from
    (target, window start), so the same night is the same event."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    week = client.get("/api/plan/week/calendar.ics",
                      params={"when": JAN_EVENING}).text
    session = client.get("/api/plan/next-session/M_42/calendar.ics",
                         params={"when": JAN_EVENING}).text

    def _uids(ics: str) -> set[str]:
        return {ln.split(":", 1)[1].strip() for ln in ics.splitlines()
                if ln.startswith("UID:")}

    week_uids, session_uids = _uids(week), _uids(session)
    assert week_uids and session_uids
    assert len(week_uids) == week.count("BEGIN:VEVENT")   # unique within the file
    # M 42 is the library's placed target, so the week's M 42 nights are a subset
    # of the ones its own next-session calendar names — same ids, not doubles.
    assert week_uids & session_uids, "a shared night must share its UID"


def test_plan_week_ics_without_location_404s(client, solved_library):
    """No site → nothing to add, so the download 404s rather than handing back an
    event-less calendar (and the card hides the link)."""
    r = client.get("/api/plan/week/calendar.ics", params={"when": JAN_EVENING})
    assert r.status_code == 404


def test_plan_week_ics_with_nothing_placed_404s(client, solved_library):
    """An altitude floor nothing clears → no events, so 404 rather than a blank
    calendar file."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/week/calendar.ics",
                   params={"when": JAN_EVENING, "min_alt": 80})
    assert r.status_code == 404


def test_plan_week_ics_rejects_bad_input_like_its_json_twin(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    assert client.get("/api/plan/week/calendar.ics",
                      params={"nights": 0}).status_code == 422
    assert client.get("/api/plan/week/calendar.ics",
                      params={"nights": 99}).status_code == 422
    assert client.get("/api/plan/week/calendar.ics",
                      params={"when": "not-a-time"}).status_code == 422


# --- "Shoot these before they're gone" ----------------------------------------


def test_closing_names_the_library_targets_whose_season_is_ending(
        client, solved_library):
    # The library-wide half of /best-months/{safe}: nobody opens every target's
    # seasonal strip, so the season closes quietly. Both fixture targets sit at
    # Orion's position, which really is on its way out of the evening sky by late
    # January from London.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/closing", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "settings"
    assert body["horizon_weeks"] >= 1
    rows = body["targets"]
    assert rows, "Orion in late January should be reported as leaving"
    row = rows[0]
    assert row["safe"] in ("M_42", "NGC_7000")
    assert row["minutes_now"] > 45.0
    assert 0 <= row["weeks_left"] < body["horizon_weeks"]
    assert row["last_night"].startswith("2026-")
    assert 0.0 <= row["noise_gain"] <= 1.0
    # Soonest first, and every row is a target the user actually has.
    assert [x["weeks_left"] for x in rows] == sorted(x["weeks_left"] for x in rows)


def test_closing_is_silent_in_a_season_when_nothing_is_leaving(
        client, solved_library):
    # An altitude floor nothing can clear means nothing is usable tonight, so
    # nothing is "leaving" — an empty list and a clean 200, never a guess.
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    r = client.get("/api/plan/closing",
                   params={"when": JAN_EVENING, "min_alt": 80})
    assert r.status_code == 200
    assert r.json()["targets"] == []


def test_closing_without_location_self_hides(client, solved_library):
    r = client.get("/api/plan/closing", params={"when": JAN_EVENING})
    assert r.status_code == 200
    body = r.json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["targets"] == []


def test_closing_reports_the_exact_count_and_bounds_the_list(client, solved_library,
                                                             monkeypatch):
    """Two bounds, not one. The scan is wide (its cost is the horizon's, not the
    library's); the *list* is bounded so a card on a page the owner already
    calls busy cannot grow without limit — and ``n_closing`` carries the true
    total, so the headline never counts the rows it happens to have been sent.
    """
    from webapp.routers import plan as plan_router

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    full = client.get("/api/plan/closing", params={"when": JAN_EVENING}).json()
    assert len(full["targets"]) >= 2, "the fixture's two targets both leave in January"
    assert full["n_closing"] == len(full["targets"])
    soonest = full["targets"][0]

    monkeypatch.setattr(plan_router, "CLOSING_MAX_ROWS", 1)
    body = client.get("/api/plan/closing", params={"when": JAN_EVENING}).json()
    # The count does not shrink with the list, and what survives truncation is
    # the row the card leads with.
    assert body["n_closing"] == full["n_closing"]
    assert [t["safe"] for t in body["targets"]] == [soonest["safe"]]


def test_closing_rejects_bad_when_and_bounds_the_horizon(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    assert client.get("/api/plan/closing",
                      params={"when": "not-a-date"}).status_code == 422
    assert client.get("/api/plan/closing",
                      params={"when": JAN_EVENING, "weeks": 0}).status_code == 422
    assert client.get("/api/plan/closing",
                      params={"when": JAN_EVENING, "weeks": 99}).status_code == 422


def _attach_mosaic_stack(data_root: Path, safe: str, *, fields_across: int,
                         total_exposure_s: float,
                         coverage_median_depth: float | None = None,
                         when: str = "2026-01-10T00:00:00Z") -> None:
    """Give a fixture target a stack run whose canvas spans ``fields_across``
    native frames on each axis — the shape ``webapp.field_fulls`` reads a mosaic
    off (canvas area / one native frame's area, drizzle divided out)."""
    import json

    from seestack.io.library import Library
    from seestack.io.project import StackRunRow
    from tests.webapp.conftest import FRAME_H, FRAME_W

    lib = Library.open_or_create(data_root / "library")
    try:
        proj = lib.open_target(safe)
        try:
            proj.add_stack_run(StackRunRow(
                id=None,
                timestamp_utc=when,
                output_basename="master",
                fits_path=None, tiff_path=None, preview_path=None,
                n_frames_used=1200,
                canvas_h=FRAME_H * fields_across, canvas_w=FRAME_W * fields_across,
                coverage_min=1, coverage_max=1200,
                total_exposure_s=total_exposure_s,
                options_json=json.dumps({"drizzle": False, "drizzle_scale": 1.0}),
                coverage_median_depth=coverage_median_depth,
            ))
        finally:
            proj.close()
        lib.refresh_target_stats(safe)
    finally:
        lib.close()


def test_a_closing_mosaic_row_carries_the_sky_its_subs_were_spread_over(
        client, solved_library):
    """End-to-end: the card's "what you already have on it" has to be readable
    per *panel*, so the scale has to survive the whole way out.

    The row exists so the card can say whether a target leaving the sky is
    barely started or finished, and that is a question about a patch of sky. On
    a 2x2 canvas a target total is 4x what any patch of it received, and the
    season does not come round again for a year — so a total read as "finished"
    costs the object, not a sentence. ``field_fulls`` is already annotated onto
    the library row the planner is handed (``/plan`` calls
    ``webapp.field_fulls.target_field_fulls``); this pins that it reaches the
    served row rather than being dropped there.
    """
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0)

    rows = client.get("/api/plan/closing",
                      params={"when": JAN_EVENING}).json()["targets"]
    by_safe = {r["safe"]: r for r in rows}
    assert "M_42" in by_safe, "Orion in mid-January is on its way out"
    assert by_safe["M_42"]["field_fulls"] == 4.0
    # Every other row is a single field and says so by saying nothing, which is
    # what keeps a single-field owner's card byte-for-byte unchanged.
    assert all(r["field_fulls"] is None
               for safe, r in by_safe.items() if safe != "M_42")


def test_a_closing_mosaic_row_carries_its_measured_median_depth(
        client, solved_library):
    """End-to-end: the newest run's ``coverage_median_depth`` reaches the
    "Shoot these before they're gone" row as ``depth_fulls`` (1200 subs over a
    median pixel of 30 → 40 typical parts), so the card reads the thin majority
    of an uneven raster instead of its canvas mean — and its tie-break is the
    per-part cut the planner's row for the same target carries."""
    from seestack import nightplan as np_plan

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    _attach_mosaic_stack(solved_library, "M_42", fields_across=2,
                         total_exposure_s=36000.0, coverage_median_depth=30.0)

    rows = client.get("/api/plan/closing",
                      params={"when": JAN_EVENING}).json()["targets"]
    row = next(r for r in rows if r["safe"] == "M_42")
    assert row["field_fulls"] == 4.0
    assert row["depth_fulls"] == 40.0
    assert row["noise_gain"] == round(
        np_plan._panel_noise_gain(row["total_exposure_s"], 4.0, 40.0), 3)
    assert all(r["depth_fulls"] is None for r in rows if r["safe"] != "M_42")


def test_a_closing_row_with_no_stacked_picture_serves_no_scale(
        client, solved_library):
    """The ordinary case for a target the owner has only just started, and the
    one that makes the field safe to add: nothing stacked, nothing measured, so
    the card quotes the total exactly as it always has."""
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    rows = client.get("/api/plan/closing",
                      params={"when": JAN_EVENING}).json()["targets"]
    assert rows, "Orion in mid-January is on its way out"
    assert all("field_fulls" in r and r["field_fulls"] is None for r in rows)
    assert all("depth_fulls" in r and r["depth_fulls"] is None for r in rows)


# ---- "Where you observe from" (/api/plan/site) — Settings redesign slice 4 ----

def test_site_without_any_location_says_why(client, solved_library):
    # Solved synth frames carry no SITELAT, and nothing is typed in.
    body = client.get("/api/plan/site").json()
    assert body["location_source"] == "none"
    assert body["observer"] is None
    assert body["from_photos"] is None
    assert body["photos_reason"] == "no-site-header"
    assert body["location_reason"] == "no-site-header"


def test_site_reports_a_typed_location_as_the_one_in_force(client, solved_library):
    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13,
                                      "site_elevation_m": 40})
    body = client.get("/api/plan/site").json()
    assert body["location_source"] == "settings"
    assert body["observer"] == {"lat_deg": 51.5, "lon_deg": -0.13, "elevation_m": 40.0}
    assert body["location_reason"] is None


def test_site_reports_the_photos_location_even_while_a_typed_one_wins(
        tmp_path: Path, monkeypatch):
    """Settings needs both: what is in force, and what "Read it from my photos"
    would switch to — so the probe answers even when a typed location wins."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fastapi.testclient import TestClient
    from synth import write_seestar_fits

    from seestack.io.library import Library
    from seestack.io.scanner import scan_and_organize
    from webapp.main import create_app

    data_root = tmp_path / "data"
    incoming = data_root / "incoming" / "M_13"
    incoming.mkdir(parents=True)
    for i in range(2):
        write_seestar_fits(
            incoming / f"frame_{i:03d}.fit", add_wcs=True,
            ra_center_deg=250.4, dec_center_deg=36.5,
            site_lat=48.0, site_lon=11.0, seed=300 + i,
        )
    lib = Library.open_or_create(data_root / "library")
    try:
        scan_and_organize(lib, data_root / "incoming", copy_to_cache=False)
    finally:
        lib.close()

    monkeypatch.setenv("ASTROSTACK_DATA", str(data_root))
    app = create_app()
    with TestClient(app) as c:
        c.put("/api/settings", json={"watcher_enabled": False})
        body = c.get("/api/plan/site").json()
        assert body["location_source"] == "fits"
        assert body["from_photos"] == {"lat_deg": 48.0, "lon_deg": 11.0}
        assert body["observer"]["lat_deg"] == 48.0
        assert body["photos_reason"] == "found"

        c.put("/api/settings", json={"site_lat": -33.9, "site_lon": 151.2})
        body = c.get("/api/plan/site").json()
        assert body["location_source"] == "settings"
        assert body["observer"]["lat_deg"] == -33.9
        # The photos' answer is still served beside it.
        assert body["from_photos"] == {"lat_deg": 48.0, "lon_deg": 11.0}

        # …and clearing both boxes — what the button writes — goes back to it.
        c.put("/api/settings", json={"site_lat": None, "site_lon": None})
        body = c.get("/api/plan/site").json()
        assert body["location_source"] == "fits"


def test_suggest_leads_with_the_easiest_showpieces(client, solved_library):
    """The card is titled for easy targets, so a challenging mosaic must not lead
    while an easy one-frame showpiece is up (full audit 2026-11-26, ux.md bug 6:
    IC 1805, CHALLENGING / NEEDS 5x7 MOSAIC, came first on score alone)."""
    from seestack.nightplan import Observer, suggest_targets

    client.put("/api/settings", json={"site_lat": 51.5, "site_lon": -0.13})
    sugg = client.get("/api/plan/suggest", params={"when": JAN_EVENING}).json()["suggestions"]
    pool = suggest_targets(Observer(lat_deg=51.5, lon_deg=-0.13, elevation_m=0.0),
                           datetime.fromisoformat(JAN_EVENING), limit=None)
    easy_single = [t for t in pool if t.difficulty and t.difficulty.level == "easy"
                   and t.mosaic is None]
    assert easy_single, "the fixture night needs an easy one-frame showpiece up"
    assert sugg[0]["difficulty"]["level"] == "easy" and sugg[0]["mosaic"] is None, sugg[0]
    # On score alone something harder would have led this night.
    assert pool[0].difficulty.level != "easy" or pool[0].mosaic is not None, pool[0]
