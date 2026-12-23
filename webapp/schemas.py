"""Pydantic models for the API + the StackOptions form schema.

``STACK_OPTION_FIELDS`` is the single source of truth the frontend uses to
render the stacking form generically (so adding a knob to the engine's
``StackOptions`` only requires adding a descriptor here). A unit test asserts
the descriptors stay in lockstep with the dataclass fields.
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any, Literal

from pydantic import BaseModel

from seestack.stack.stacker import StackOptions

# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------


class TargetOut(BaseModel):
    safe_name: str
    name: str
    ra_deg: float | None = None
    dec_deg: float | None = None
    n_frames: int = 0
    n_frames_accepted: int = 0
    total_exposure_s: float = 0.0
    last_activity_utc: str | None = None
    has_preview: bool = False
    notes: str | None = None
    tags: list[str] = []
    # Run id (in this target's project) the user pinned as the showcase "cover"
    # image, or None to show the newest stack (the default). Lets the UI mark
    # which History run is the current cover.
    cover_stack_run_id: int | None = None
    # How many single-frame field-fulls of sky this target's newest stack
    # covers — 1.0 for a single field, ~4.0 for a 2×2 no-overlap mosaic. Set
    # by :func:`webapp.routers.targets.get_target` (the Target-page detail
    # read) so its "Is it enough yet?" card can scale the per-object-type goal
    # by the panel count. ``None`` on the light list endpoint (where computing
    # it O(N) per Library refresh would be wasted work), for a target with no
    # stack yet, and on an older backend — the card then falls back to the
    # un-scaled goal (today's behaviour). See :mod:`webapp.field_fulls`.
    field_fulls: float | None = None
    # The measured counterpart, also set by ``get_target``: the newest run's
    # ``n_frames_used ÷ coverage_median_depth``
    # (:func:`webapp.field_fulls.target_depth_fulls`). ``field_fulls`` is an
    # area ratio, so a goal scaled by it prices the canvas *mean* — which a
    # grown mosaic lifts far above what a typical part holds. The card scales
    # by this where it is measured (``perPixel.typicalPartFulls``) and keeps
    # ``field_fulls`` to name how much sky. ``None`` on a single field, an older
    # run with no median, and everywhere ``field_fulls`` is.
    depth_fulls: float | None = None
    # The mosaic of the same object this library already holds, when this
    # target is a single field (``webapp.mosaic_companion``). Set by
    # ``get_target`` only, so the page that tells a single field "shoot it in
    # mosaic mode" can point at the mosaic he has already shot instead. ``None``
    # on a mosaic, when there is no such mosaic, on the list endpoint and on an
    # older backend — the page then reads exactly as before.
    mosaic_companion: TargetCompanionOut | None = None


class TargetCompanionOut(BaseModel):
    """Another target the Target page links to — just enough to name it."""

    safe_name: str
    name: str
    n_frames_accepted: int = 0
    total_exposure_s: float = 0.0


class TargetPatch(BaseModel):
    notes: str | None = None
    tags: list[str] | None = None
    # A new **display name** for the target ("NGC 6888_SUB" → "Crescent Nebula").
    # Null (or absent, as every older client sends) leaves the name alone. The
    # folder, project and every stored path keep the target's safe name, so this
    # only ever changes the label the app shows.
    name: str | None = None


class SetCoverRequest(BaseModel):
    # The run id to pin as the target's cover. Null clears the pin (use newest).
    run_id: int | None = None


class FramingHintOut(BaseModel):
    """A "will it fit in one Seestar frame?" verdict for a matched target."""

    level: str  # "fits" | "tight" | "mosaic"
    text: str


class LightTravelOut(BaseModel):
    """"How far did you see?" — the light-travel line for a matched target."""

    distance_ly: float
    years: str   # the friendly duration alone, e.g. "2.5 million years"
    text: str    # the ready-to-render sentence


class AngularSizeOut(BaseModel):
    """"How big is it, really?" — a matched target's span in full Moons."""

    size_arcmin: float   # the catalog major axis this was built from
    moons: float         # that size in full-Moon widths, unrounded
    text: str            # the ready-to-render sentence


class MosaicPlanOut(BaseModel):
    """"How big a mosaic?" — the panel grid a too-big target's span needs."""

    cols: int   # panels along the frame's long edge
    rows: int   # panels along its short edge
    panels: int
    text: str   # a complete sentence, e.g. "About a 3×2 mosaic (6 panels) covers all of it."


class FieldFillOut(BaseModel):
    """"How much of your frame does it fill?" — the to-scale numbers for the
    little "here's how it fits" diagram on the identity card.

    ``frac_long``/``frac_short`` are the object's major/minor axes as fractions
    of the frame's long/short edges, deliberately **unclamped** (a value above 1
    is a real overflow the drawing has to show). The field's own edges ride along
    so the drawing gets the frame's *shape* right without re-deriving which
    telescope the fractions were measured against.
    """

    frac_long: float
    frac_short: float
    field_long_arcmin: float
    field_short_arcmin: float
    text: str


class DifficultyHintOut(BaseModel):
    """A "how hard is this for a Seestar?" verdict for a matched target."""

    level: str  # "easy" | "moderate" | "challenging"
    label: str  # one-word badge text, e.g. "Easy"
    text: str
    # True when the verdict came from the hand-curated per-object table rather
    # than the "clusters are uniformly easy" type rule — i.e. when it knows
    # something a per-type answer does not (see
    # :class:`seestack.target_difficulty.DifficultyHint`). Additive with a False
    # default, so an older frontend ignores it and an older backend omitting it
    # reads as "type rule", which is the conservative answer: the integration
    # goal then stays exactly where it is today.
    curated: bool = False


class BackgroundModeHintOut(BaseModel):
    """A suggested per-frame background-flatten mode for a matched target.

    ``mode`` is a ``StackOptions.background_mode`` value, so the Stack form can
    wire its one-click fix straight to it rather than re-deriving the choice.
    """

    mode: str   # "luminance" today
    text: str


class BestFrameOut(BaseModel):
    """The target's sharpest accepted sub, for the pre-stack "First look" card.

    ``frame_id`` is ``null`` when nothing is QC'd yet (no accepted frame carries
    a usable FWHM), so the UI shows no card. The metrics are echoed so the card
    can caption the pick ("your sharpest sub — FWHM 2.1 px, 480 stars")."""

    frame_id: int | None = None
    captured_utc: str | None = None
    fwhm_px: float | None = None
    star_count: int | None = None
    n_accepted: int = 0


class ObjectInfoOut(BaseModel):
    """Friendly identity for a target matched against the bundled catalog."""

    id: str
    name: str
    type: str
    constellation: str
    constellation_abbr: str
    ra_deg: float
    dec_deg: float
    matched_by: str
    # Major-axis angular size (arcmin) and the framing verdict derived from it,
    # when the catalog records a size for this object; ``null`` otherwise. Old
    # backends omit both, so the UI treats absent as "no framing hint".
    size_arcmin: float | None = None
    framing: FramingHintOut | None = None
    # "How big a mosaic?" — the panel grid for a target bigger than one frame;
    # ``null`` when it fits or has no vetted size. Old backends omit it, so the
    # UI treats absent as "nothing to say".
    mosaic: MosaicPlanOut | None = None
    # "How much of the frame does it fill?" — the to-scale numbers behind the
    # framing sentence, for the card's little "here's how it fits" diagram.
    # ``null`` exactly when ``framing`` is null (no vetted size). Old backends
    # omit it, so the UI simply draws nothing.
    field_fill: FieldFillOut | None = None
    # A plain-language, beginner-friendly one-liner about the object ("what am I
    # looking at?"), for the popular targets; ``""`` when the catalog has none.
    # Old backends omit it, so the UI treats absent/empty as "no blurb".
    blurb: str = ""
    # "How hard is this target for a Seestar?" — easy/moderate/challenging plus one
    # honest sentence, for the vetted popular objects; ``null`` when the object
    # isn't vetted (old backends omit it — the UI treats absent as "no verdict").
    difficulty: DifficultyHintOut | None = None
    # "Which per-frame background-flatten mode suits this target?" — set only for
    # a catalog target that is *extended emission* and big enough for the default
    # per-channel fit to bend into it; ``null`` for everything else, which is the
    # overwhelming majority (old backends omit it — the UI treats absent as "no
    # advice" and shows nothing).
    background_mode_hint: BackgroundModeHintOut | None = None
    # "How far did you see?" — the light in this picture left N years ago, from
    # the catalog's vetted distance. ``null`` for an object with no vetted
    # distance (old backends omit it — the UI shows nothing either way).
    light_travel: LightTravelOut | None = None
    # "How big is it, really?" — the object's span in full Moons, the one
    # angular yardstick a beginner already owns. ``null`` when the catalog has
    # no vetted size, or the object is too small for the comparison to say
    # anything (old backends omit it — the UI shows nothing either way).
    angular_size: AngularSizeOut | None = None
    # Which family a nebula's glow belongs to — "emission" | "reflection" |
    # "both" | "unknown" — from the bundled catalog; ``""`` for everything that
    # isn't a classified nebula. The "does my colour look right?" note is built
    # server-side from this (see the editor histogram's ``colour_check``); it is
    # exposed here so the identity card can stay the one place that answers
    # "what am I looking at?". Old backends omit it.
    nebula_class: str = ""
    # "This looks like M 31 — use this name?" — the display name worth offering
    # for a target still called after its folder, set only when the *solved*
    # centre sits within the tight title-grade cone and the stored name
    # identifies nothing (:func:`seestack.objectinfo.suggested_target_rename`).
    # ``null`` for every target that already carries a recognisable name, which
    # is the common case. Nothing renames on its own — the UI only offers it.
    rename_to: str | None = None


class IntegrationGoalOut(BaseModel):
    """A user-set per-target integration goal (total accepted exposure), in
    seconds, or ``null`` when the user hasn't set one (the readiness card then
    falls back to its sane per-object-type default)."""

    goal_s: float | None = None


class IntegrationGoalPatch(BaseModel):
    """Set (positive value) or clear (``null``) a target's integration goal."""

    goal_s: float | None = None


class AutoEditPrefOut(BaseModel):
    """Whether the **unattended** walk-away pass finishes this target's new
    stacks into a picture.

    ``auto_edit`` is the per-target override: ``null`` means "follow the library
    setting" (every target, until someone says otherwise), ``true``/``false`` an
    explicit choice for this one target that survives the next night.
    ``library_default`` is what the Settings switch currently says, and
    ``effective`` is what will actually happen — so a screen never has to
    re-derive the combination and can never disagree with the pipeline about it.
    """

    auto_edit: bool | None = None
    library_default: bool = False
    effective: bool = False


class AutoEditPrefPatch(BaseModel):
    """Set (``true``/``false``) or clear (``null``) a target's auto-finish
    override. Clearing returns the target to following the library setting."""

    auto_edit: bool | None = None


class SessionQualityDriftOut(BaseModel):
    """A cross-session softness nudge: the newest session is materially softer
    than the target's *typical* previous one (higher FWHM = softer stars).

    ``baseline_fwhm_px`` is the median of the prior sessions' medians. It used to
    be the sharpest of them, which was a number that fell as the project grew —
    so this nudge fired on ordinary nights the longer the owner stayed on one
    target. The field name and shape are unchanged; only the number it carries is
    now stationary."""

    kind: str
    latest_fwhm_px: float
    baseline_fwhm_px: float
    n_latest: int
    n_baseline: int


class AutoStackHoldOut(BaseModel):
    """Why the last hands-off scan held *this* target's stack back.

    The walk-away readability preflight (v0.270.1) refuses to publish a picture
    made thin by subs it couldn't read, and says so on the Jobs page — but a
    beginner whose picture stops updating looks at the **Target** page, where
    their picture lives. Same numbers, same wording, at the surface they
    actually stare at. Read-only, and derived from the most recent finished scan
    only, so it disappears by itself the moment a scan stacks the target.

    ``panel_depth``/``panels`` are the mosaic case, and say *why* the hold is
    right when the plain readable count looks healthy: the subs that can still be
    read are spread over the mosaic's panels, so the picture they would make is
    ``panel_depth`` subs deep at a typical pixel. ``0`` on a single field, on the
    other reasons, and on a scan recorded by a build before the depth was
    measured — the same "unknown, say nothing extra" default
    :class:`AutoStackThinHoldOut` uses.

    ``panels_missing`` is the other mosaic case: that many panels have subs but
    **none** readable, so the stack would have left part of the mosaic out of the
    picture the target already has (``panels`` is then the mosaic's panel count).
    ``0`` on a single field, on the other reasons, and on an older scan record.

    ``panels_thinned`` is the same case short of zero: that many panels keep
    fewer than half of their subs readable, so that part of the picture would be
    much grainier than in the one standing. ``0`` wherever ``panels_missing`` is.
    """

    offered: int
    readable: int
    unreadable: int
    reason: str | None = None
    panel_depth: int = 0
    panels: int = 0
    panels_missing: int = 0
    panels_thinned: int = 0
    when_utc: str | None = None


class AutoStackThinHoldOut(BaseModel):
    """Why the last hands-off scan judged *this* target too thin to publish.

    The sibling of :class:`AutoStackHoldOut`, for the other hold the walk-away
    scan applies: the minimum-frames floor (v0.183.0). The Target page has
    always guessed at this state from the frame counts it happens to hold, which
    can only see the "not enough subs are located yet" half — so a target held
    because its **mosaic panels** are one sub deep, or one held with nothing left
    to locate, looked simply idle. This reports what the scan actually decided.

    ``panel_depth``/``panels`` are the mosaic case (0 on a single field, and on a
    scan recorded by a build before the depth was measured): the subs *are*
    located, there just aren't enough of them on any one patch of sky yet.
    Read-only, newest finished scan only, so it clears itself the moment a scan
    stacks the target.
    """

    frames: int
    min_frames: int
    panel_depth: int = 0
    panels: int = 0
    when_utc: str | None = None


class CleanestShotOut(BaseModel):
    """The newest stack is materially cleaner than the target's pinned cover.

    A pinned cover never changes on its own — deliberately, because the choice
    is the user's — so a beginner who keeps adding subs can end up showing an
    older, noisier picture on every showcase surface than the one their own
    library already holds. This is the one-tap offer to close that gap; it never
    swaps anything by itself. ``null`` whenever there's nothing to say (see
    :func:`seestack.covernudge.cleanest_shot`).
    """

    run_id: int
    cover_run_id: int
    noise_sigma: float
    cover_noise_sigma: float
    percent_cleaner: int
    n_frames_used: int
    cover_n_frames_used: int
    timestamp_utc: str


class GrainierNewestOut(BaseModel):
    """The newest stack — which, with nothing pinned, *is* the cover — came out
    materially grainier than an earlier one the target already has.

    The mirror of :class:`CleanestShotOut`, for the state a beginner is actually
    in: nothing pinned, so the cover follows the newest stack and a hazy night's
    restack silently demotes a better picture everywhere. Same one-tap
    ``set-cover``, offering the earlier run instead; it never pins anything by
    itself. ``null`` whenever there's nothing to say (see
    :func:`seestack.covernudge.grainier_newest`).
    """

    run_id: int
    newest_run_id: int
    noise_sigma: float
    newest_noise_sigma: float
    percent_grainier: int
    n_frames_used: int
    newest_n_frames_used: int
    timestamp_utc: str


class SessionRecapOut(BaseModel):
    """Plain-language recap of a target's most recent capture session."""

    n_frames: int
    n_kept: int
    n_set_aside: int
    session_exposure_s: float
    kept_exposure_s: float
    total_kept_exposure_s: float
    start_utc: str | None = None
    end_utc: str | None = None
    # The *observing night* this session belongs to, as ISO ``YYYY-MM-DD`` — the
    # same noon-to-noon local bucket the Nights card and the imaging calendar use,
    # so the surfaces can't disagree about which night a session was. Additive and
    # optional: ``None`` when the start time can't be parsed, and an older frontend
    # simply shows no date at all, exactly as it did before.
    night_date: str | None = None
    reject_buckets: dict[str, int] = {}
    quality_drift: SessionQualityDriftOut | None = None
    # "Was the Moon washing this out?" — one plain-language sentence, present
    # **only** when a bright Moon was genuinely up and close to this target while
    # the session was being shot. Deliberately quiet: ``None`` on a good or merely
    # passable night (the common case), when the site is unknown, or when the
    # target has no solved position — so the card hides it rather than nagging.
    # Additive and optional; an older frontend simply ignores it.
    moon_note: str | None = None


class LiveConditionsOut(BaseModel):
    """How the last handful of subs have been going — the rolling "is it working
    right now?" read behind the live session view."""

    # "good" / "mixed" / "poor" / "unknown" — the last means "too few recent subs
    # to say", never "bad".
    verdict: str
    n_recent: int
    n_recent_kept: int
    median_fwhm_px: float | None = None
    recent_buckets: dict[str, int] = {}


class LiveSessionOut(BaseModel):
    """The capture session in progress (or the trailing one, if it has gone
    quiet) — "Tonight, live"."""

    active: bool
    n_frames: int
    n_kept: int
    n_set_aside: int
    kept_exposure_s: float
    session_exposure_s: float
    total_kept_exposure_s: float
    start_utc: str | None = None
    latest_utc: str | None = None
    minutes_since_latest: float | None = None
    conditions: LiveConditionsOut
    reject_buckets: dict[str, int] = {}
    newest_kept_frame_id: int | None = None
    # The target's readiness goal, when one is set — the other half of "have I got
    # enough to go inside?". ``None`` when no goal exists, so the page simply says
    # nothing rather than inventing a target to hit.
    goal_exposure_s: float | None = None
    # "Capture seems to have gone quiet" — this session was mid-run and the subs
    # stopped, judged against the cadence the target itself had been keeping
    # (``typical_gap_minutes``) after waiting ``quiet_after_minutes``. Strictly
    # narrower than ``not active``: a night the owner simply finished, or one that
    # went quiet so long ago it is history, both read ``false``.
    quiet: bool = False
    typical_gap_minutes: float | None = None
    quiet_after_minutes: float | None = None


class RestackGainOut(BaseModel):
    """What re-stacking this target's newest picture would *give* the owner —
    named as a gain, never as a version number.

    A picture stacked before the app recorded when its subs were shot can never
    say which night it is from, on any surface, and unlike the coverage share and
    the seam figure that fact cannot be healed from disk. This is the one place
    that says so, with the button that fixes it. ``null`` whenever there is
    nothing honest to offer — including when the target's own subs aren't datable
    enough for a re-stack to fill the gap (see
    :func:`seestack.restackgain.restack_gain`).
    """

    run_id: int
    timestamp_utc: str
    n_frames_used: int
    n_frames_ready: int
    missing_capture_window: bool
    missing_night_count: bool


class RestoredSubsOut(BaseModel):
    """Subs the app set aside on its own and later put back — *after* this
    target's newest picture was stacked, so the picture was made without them.

    The counterpart of the "N subs missing from your current picture" nudge for the
    one thing a *count* cannot say — that a restoration is **why** the picture is
    thin. (Until that nudge read the server's own rule it could not see this case at
    all: it compared capture times, and a restored sub was shot long before the
    stack ran.) ``null`` whenever nothing came back after the newest run, which is
    every healthy install (see :func:`seestack.restorednudge.restored_since_stack`).
    """

    run_id: int
    timestamp_utc: str
    n_frames_used: int
    n_restored: int


class NightEarlyStopOut(BaseModel):
    """A night that stopped notably earlier than this target's recent nights do.

    The same measurement the Dashboard's "Last night" card reports
    (``seestack.session_recap.early_stop``), minus the target's name and safe
    name: on a target's own page the reader already knows which target this is.
    """

    stopped_utc: str            # the last sub of that night
    minutes_earlier: float      # how much earlier than this target's usual stop
    n_nights_compared: int      # how many earlier nights the median was over


class NightMoonOut(BaseModel):
    """How much the Moon washed out one of a target's capture nights.

    The same retrospective reading the "Last night" card already carries for the
    *newest* session (``seestack.nightplan.session_moon``), attached to every row
    of the Nights table so a beginner can see *which* of their ten nights the
    Moon hurt rather than only the most recent one. ``text`` is a finished
    sentence **only** on a ``poor`` night — bright, up and close — so the card can
    mark that row and stay silent on the rest.
    """

    level: str                  # "good" | "ok" | "poor"
    illumination: float         # illuminated fraction of the Moon's disk, 0..1
    moon_altitude_deg: float    # < 0 = below the horizon, so it can't have hurt
    separation_deg: float       # Moon-to-target angular distance
    text: str | None = None     # the one plain-language sentence, "poor" only


class NightSummaryOut(BaseModel):
    """One capture night in the per-target "Nights" breakdown."""

    start_utc: str | None = None
    end_utc: str | None = None
    # The *observing night* this session belongs to, as ISO ``YYYY-MM-DD`` — the
    # noon-to-noon local date the imaging calendar buckets on, so the two surfaces
    # can never name the same session's night differently. Additive and optional:
    # ``None`` when the start time can't be parsed, and an older frontend simply
    # keeps labelling from ``start_utc``.
    night_date: str | None = None
    n_frames: int
    n_kept: int
    n_set_aside: int
    exposure_s: float
    kept_exposure_s: float
    median_fwhm_px: float | None = None
    verdict: str                         # "sharp" | "soft" | "hazy" | "" (too few measured)
    # What the verdict was measured against: the median of the target's OTHER
    # nights' median FWHMs. Additive and optional (``None`` when this is the only
    # judgeable night, and an older frontend simply ignores it) — it lets the
    # "soft" badge say *why* it is yellow, which matters because the button
    # beside it offers to discard the night.
    typical_fwhm_px: float | None = None
    is_best: bool = False
    reject_buckets: dict[str, int] = {}
    # Set on the newest row only, when that night stopped notably earlier than
    # this target's own recent nights. Additive and optional (``None`` on every
    # other row, and an older frontend simply ignores it) — it is the Dashboard
    # "Last night" fact in the one place it survives past breakfast.
    ended_early: NightEarlyStopOut | None = None
    # How bright and how close the Moon was while this night was being shot.
    # Additive and optional: ``None`` when the site or the target's sky position
    # isn't known (or the ephemeris wouldn't compute), and an older frontend
    # simply ignores it. Never a reason to reject anything — moonlit subs are
    # still real signal; this only explains a washed-out night.
    moon: NightMoonOut | None = None


class MosaicPanelOut(BaseModel):
    """One panel of a mosaic and how much time has landed on it."""

    row: int                 # 0 = top (highest Dec), drawn North-up
    col: int                 # 0 = left (highest RA), drawn East-left
    n_frames: int            # accepted, solved subs on this panel
    exposure_s: float        # their total integration
    ra_deg: float            # the panel's own centre…
    dec_deg: float           # …so a tooltip can say where it is


class MosaicDepthMapOut(BaseModel):
    """"Your mosaic, panel by panel" — where the mosaic is thin.

    ``null`` from the endpoint whenever the target isn't clearly a mosaic; the
    card then renders nothing at all, so a single-field target is unaffected."""

    panels: list[MosaicPanelOut]
    rows: int
    cols: int
    median_exposure_s: float
    # The thinnest panel, only when it is *materially* thinner than the rest.
    # ``None`` on an even mosaic — there is nothing to point at.
    thin: MosaicPanelOut | None = None
    text: str                # one plain-language sentence
    # The same fact as `text`, said in one clause, for a surface with room for a
    # line rather than a paragraph (the Dashboard's "point here right now"
    # recommendation). ``None`` on an even mosaic — there is no corner to aim at.
    # Additive and defaulted, so an older frontend simply ignores it.
    aim_hint: str | None = None


class FocusTrendPointOut(BaseModel):
    """One accepted, measured sub on the focus-trend sparkline."""

    t_utc: str
    fwhm_px: float


class FocusTrendOut(BaseModel):
    """Star-sharpness (FWHM) over capture time for the target's latest session,
    plus a plain-language verdict ("steady" | "softened" | "improved")."""

    verdict: str
    points: list[FocusTrendPointOut]
    n_points: int
    median_fwhm_px: float
    early_fwhm_px: float
    late_fwhm_px: float
    start_utc: str | None = None
    end_utc: str | None = None
    soft_after_utc: str | None = None
    # Did the target's newest genuine stack actually count worse subs less?
    # "applied" | "not_applied" | "unstacked" | "unknown" (see
    # ``routers.targets.latest_stack_weighting``). The card's reassurance that the
    # night's soft subs "were counted less in your stack" is only true for
    # "applied"; the others get honest wording instead. Defaults to "unknown",
    # which is also what an older client reads when the field is absent, so the
    # general phrasing is the fallback everywhere.
    weighting: str = "unknown"


class TransparencyTrendPointOut(BaseModel):
    """One accepted, measured sub on the transparency-trend sparkline."""

    t_utc: str
    transparency: float


class TransparencyTrendOut(BaseModel):
    """Sky-clarity (transparency) over capture time for the target's latest
    session, plus a plain-language verdict ("clear" | "degraded" | "cleared")."""

    verdict: str
    points: list[TransparencyTrendPointOut]
    n_points: int
    median_transparency: float
    early_transparency: float
    late_transparency: float
    start_utc: str | None = None
    end_utc: str | None = None
    degraded_after_utc: str | None = None
    # The same "did the stack really down-weight them?" datum the focus card
    # carries, for the identical promise this card makes about hazy subs.
    weighting: str = "unknown"
    # How many mosaic panels this night's subs split into — 0 (and absent from an
    # older backend) for the ordinary single-pointing target. Non-zero means the
    # scores above were levelled panel by panel, because a mosaic's panels are
    # different patches of sky and their star flux legitimately differs; the card
    # says so rather than letting the reader assume one continuous sky.
    n_pointings: int = 0


class HealthNoteOut(BaseModel):
    """One plain-language "How's my stack?" note (see seestack.stackhealth)."""

    kind: str
    severity: str          # "good" | "info" — colour only, never alarming
    message: str
    # UI action key ("trim_border" | "calibration" | "solve_help" | "restack" |
    # "background") or null. Free-form on purpose: an older frontend simply
    # renders no link for a key it doesn't know, so adding one is upgrade-safe.
    action: str | None = None


class DarkSpecOut(BaseModel):
    """The exposure/gain a beginner should shoot dark frames at (read from the
    target's own subs), powering the "How to add darks" guide's pre-filled
    numbers. Either field is ``null`` when the subs didn't record it.

    ``exposures_s`` is the set ``exposure_s`` is the median of. It is what stops
    the guide saying "at the same settings as your subs — 20 s" about a target
    shot at 10 s and 30 s. Additive and defaulted, so an older client ignores it
    and an older backend omitting it reads as "one length", which is what every
    library that has never changed sub length actually has.

    ``gains`` is the same set for the gain, and ``gain`` itself is now the
    setting the **most** subs were shot at rather than their median — a gain is a
    discrete setting, so the midpoint of two of them is a number no camera can be
    dialled to, which is worse than a length no sub was shot at. Same additive,
    both-directions-safe shape as ``exposures_s``."""

    exposure_s: float | None = None
    gain: float | None = None
    exposures_s: list[float] = []
    gains: list[float] = []


class StackHealthOut(BaseModel):
    """Ranked health notes for a target's current stack, or ``null`` when the
    target has no genuine stack yet. The card shows the top one or two."""

    run_id: int | None = None
    notes: list[HealthNoteOut] = []
    # The exposure/gain to shoot darks at, for the "How to add darks" guide shown
    # beside an uncalibrated note. Additive/nullable — older clients ignore it.
    dark_spec: DarkSpecOut | None = None
    # Whether this run's own background σ was measured and measured clean
    # (``seestack.stackhealth.background_reads_clean``). It is the fact the
    # uncalibrated note's wording already turns on, served so the how-to guide
    # rendered underneath that note says the same thing about the same picture
    # instead of re-asserting "the single biggest cleanup for a noisy image" over
    # a note that has just withdrawn the claim. Additive/nullable — an older
    # backend sends nothing and the guide keeps its general wording.
    background_clean: bool | None = None


class FrameOut(BaseModel):
    id: int
    name: str
    timestamp_utc: str | None = None
    # The observing night this sub belongs to (ISO ``YYYY-MM-DD``), bucketed
    # noon-to-noon in the observer's local time exactly as the imaging calendar,
    # the Nights card and every "Shot …" caption are. `timestamp_utc` alone is a
    # raw UTC instant, which names the *following* day for anyone west of
    # Greenwich. Additive/nullable — an older client ignores it, and a frame with
    # no usable capture stamp sends `null`.
    night_date: str | None = None
    exposure_s: float | None = None
    gain: float | None = None
    width_px: int | None = None
    height_px: int | None = None
    # The plate solve's measured scale (″/px), so a client can tell the field a
    # sub covers (scale × size) without assuming a scope model — the
    # mixed-pointing guard scales its link from it. Additive/nullable.
    pixscale_arcsec: float | None = None
    bayer_pattern: str | None = None
    solved: bool = False
    ra_center_deg: float | None = None
    dec_center_deg: float | None = None
    ra_hint_deg: float | None = None
    dec_hint_deg: float | None = None
    fwhm_px: float | None = None
    star_count: int | None = None
    sky_adu_median: float | None = None
    eccentricity_median: float | None = None
    transparency_score: float | None = None
    streak_detected: bool = False
    accept: bool = True
    reject_reason: str | None = None
    user_override: bool = False


class FramePatch(BaseModel):
    accept: bool | None = None
    reject_reason: str | None = None
    bayer_pattern: str | None = None


class BulkFrameAction(BaseModel):
    # Reject the worst `fraction` of accepted frames by `metric`,
    # reject every accepted frame flagged with a satellite/plane trail
    # (`reject_streaked`), reject accepted frames whose stars are strong
    # eccentricity outliers (`reject_trailed`), or accept/reject an
    # explicit list of ids.
    action: Literal[
        "accept", "reject", "reject_worst", "reject_streaked", "reject_trailed",
    ]
    ids: list[int] | None = None
    metric: Literal[
        "fwhm_px", "star_count", "eccentricity_median", "sky_adu_median",
        "transparency_score",
    ] = "fwhm_px"
    fraction: float = 0.1


class NightSetAside(BaseModel):
    """Bounds of one capture night to set aside (reject its accepted subs), as
    carried by a ``NightSummary`` from the Nights card. Sessions are
    gap-separated, so the inclusive ``[start_utc, end_utc]`` window names exactly
    that night's frames."""

    start_utc: str
    end_utc: str


class GradeReasonOut(BaseModel):
    """One plain-language reason a frame was flagged by auto-grade."""

    metric: str
    label: str      # human-readable explanation with numbers
    value: float
    typical: float  # population median for this metric
    z: float        # robust (modified) z-score in the bad direction


class GradeRecommendationOut(BaseModel):
    frame_id: int
    name: str
    reasons: list[GradeReasonOut]


class GradeReportOut(BaseModel):
    """Preview of what auto-grade would reject (GET) / did reject (POST)."""

    sensitivity: str
    n_accepted: int
    n_considered: int
    recommendations: list[GradeRecommendationOut]
    metrics_used: list[str]
    metrics_skipped: dict[str, str]
    capped: bool
    # Which of the two 25% rails truncated the list — they have different causes
    # and different remedies, and ``capped`` alone cannot tell them apart (see
    # ``GradeReport``). Additive with defaults that reproduce today's reading:
    # an older frontend keeps showing the target-wide sentence off ``capped``.
    capped_overall: bool = False
    capped_panels: int = 0
    withheld_per_panel: int = 0
    # How many mosaic panels the star-count / sky / transparency metrics were
    # graded against separately (each panel judged against itself, since panels
    # are different patches of sky). 0 for an ordinary single-pointing target,
    # where grading is target-wide as it always has been. Additive: an older
    # frontend simply ignores it.
    pointing_groups: int = 0
    # POST …/apply only: the frame ids actually rejected (for one-click undo).
    changed_ids: list[int] | None = None


class StackRunOut(BaseModel):
    id: int
    timestamp_utc: str
    output_basename: str
    n_frames_used: int
    canvas_w: int
    canvas_h: int
    coverage_min: int
    coverage_max: int
    has_fits: bool = False
    has_tiff: bool = False
    has_preview: bool = False
    # True when this run recorded *where* outlier rejection dropped samples (the
    # ``{base}_rejected.fits`` sibling — ``StackOptions.record_rejection_map``,
    # off by default), so the card can offer "show me what was removed". Defaults
    # False, which is every run that didn't ask and every run recorded before the
    # option existed — an older client simply ignores the field.
    has_rejection_map: bool = False
    # True when this run is the target's pinned showcase "cover" (the image the
    # Library/Dashboard tile shows). False when unpinned (the default) — the tile
    # then shows the newest stack. Only ever one run per target is the cover.
    is_cover: bool = False
    # True when a Combine brought this picture in from another folder of the same
    # object (``seestack.io.merge.CARRIED_FROM_META_PREFIX``). It keeps the date it
    # was stacked on, so it can be the newest row here while being a picture of
    # one folder's subs rather than a stack made of this target — the Target
    # page's "latest stack" notes skip it for that reason. False for every run
    # stacked here, and for a run carried in before the mark existed. Additive.
    carried_in: bool = False
    notes: str | None = None
    # Effective integration time in seconds (None for pre-schema-4 runs), so the
    # UI can show "2.3 h · 840 subs" on a card without reading the FITS header.
    total_exposure_s: float | None = None
    # True when this run's options can pre-fill the Stack form ("reuse settings").
    # False for editor-recipe / channel-combine runs, which carry no stack knobs.
    reusable: bool = False
    # When the subs in this picture were **shot**, as observing-night dates
    # (ISO ``YYYY-MM-DD``, local noon-to-noon — the same bucketing the Nights
    # card and the imaging calendar use). Equal when the whole stack came from
    # one night. None for pre-schema-18 runs and for a run whose subs carry no
    # capture time; every caller then drops the clause rather than falling back
    # to ``timestamp_utc``, which is when the stack *ran* — a difference of years
    # on a re-stack of a back catalogue, and the reason the shareable caption
    # used to claim a picture was "shot on" the day it was processed.
    capture_night_start: str | None = None
    capture_night_end: str | None = None
    # How many observing **nights** those subs came from — the fact the window
    # above cannot supply (15→18 Nov is equally consistent with two nights and
    # with four), and the one a caption wants: "600 subs over 4 nights". None for
    # a run recorded before the app tracked it, so a caller says nothing rather
    # than claiming a count it does not have. Additive.
    capture_nights: int | None = None
    # Median transparency of the stacked frames ÷ the target's clear-sky
    # baseline (< ~0.6 ⇒ hazy). None for pre-schema-5 runs or when not
    # computable; the figure behind the "hazy night" badge's tooltip percentage.
    transparency_ratio: float | None = None
    # ...and whether that figure may be *read* as haze: "hazy", or None when
    # there is nothing honest to say — no measurement, a clear night, or a
    # **mosaic** run whose figure predates v0.304.2 and is therefore on a
    # different scale from the bar it would be read through (the same shape as
    # ``seam_verdict`` below, one metric over). Computed server-side by
    # `seestack.stackhealth.stored_hazy_verdict_for`, so the three surfaces that
    # draw this badge cannot disagree about one run. Additive and optional.
    hazy_verdict: str | None = None
    # Background-noise σ of the stacked image, normalized to its own signal range
    # so it's comparable across gain/exposure (lower = cleaner). None for
    # pre-schema-6 runs or when not computable; lets the UI show a noise readout
    # and flag the cleanest of several stacks of one target.
    noise_sigma: float | None = None
    # This stack's own median star size (FWHM) in native-frame pixels — the per-run
    # sharpness counterpart of noise_sigma (lower = tighter stars). None for
    # pre-schema-14 runs or when too few stars to fit; lets the UI show a per-run
    # sharpness readout and compare a target's stacks.
    stack_fwhm_px: float | None = None
    # The North-up rotation (degrees) baked into this run's *stored preview PNG*
    # by History's "Adjust" save — 0.0/None when the picture was saved
    # un-rotated. Anything that draws on top of those stored bytes (the object
    # pins and the scale bar, whose coordinates are measured on the un-rotated
    # FITS grid) needs to know, or it plots on a picture that has since turned.
    preview_north_up_deg: float | None = None
    # What the *stored preview PNG* shows of the stack canvas when the "Process
    # target" auto-edit trimmed its ragged border: fractional ``x0/y0/x1/y1``
    # bounds, or None (the common case) for a plain full-canvas downscale. The
    # object pins and scale bar are measured on the un-cropped FITS grid, so they
    # have to be shifted into this rectangle before they're drawn on those bytes.
    preview_crop: dict[str, float] | None = None
    # True when the stored preview came out of a recipe whose geometry can't be
    # reduced to a crop of the canvas at all, so nothing measured on the FITS grid
    # can honestly be placed on it — the UI hides the pins/bar rather than
    # mis-plotting them, exactly as it does for a North-up-saved picture.
    preview_geometry_unknown: bool = False
    # How flat this *mosaic's* panel joins came out: the sky step still left
    # between coverage levels, in units of the picture's own grain (~0 = the
    # panels matched; around 1 is where a seam starts to show once stretched).
    # None for a single-field stack (no joins to compare), pre-schema-15 runs, or
    # when it couldn't be measured — the UI self-hides rather than guessing.
    seam_residual: float | None = None
    # The plain-language reading of ``seam_residual``: "flat" (the joins matched),
    # "check" (a step big enough to show once stretched), or None when there is
    # nothing honest to say — no measurement, or the deliberately silent middle
    # band where large-scale structure makes the figure ambiguous. Computed
    # server-side by the same `seestack.stackhealth.seam_verdict` the "How's my
    # stack?" notes use, so a card chip and the health note can never disagree.
    seam_verdict: str | None = None
    # The second verdict on the same picture: "uneven" when a substantial part
    # of the canvas was shot with fewer subs than the rest and measures grainier
    # for it, else None. A mosaic can be perfectly *level* and still show an
    # obvious rectangle — the two answer different questions — so the chip reads
    # both and says which of them it is looking at. Additive and optional; an
    # older frontend ignores it and a run with no measurement reads as None,
    # which is exactly today's wording.
    grain_verdict: str | None = None
    # ...and whether that grainier part is the canvas's ragged *perimeter* — the
    # thing "Trim border" crops away — rather than a panel that is simply behind.
    # `seestack.stackhealth.has_ragged_border`, the same predicate the "How's my
    # stack?" notes decide between "crop it" and "go and shoot that panel" with,
    # served rather than re-derived: the prescribing cards on the Target page
    # give the same advice, and a second reader of one rule is how two surfaces
    # come to prescribe opposite things about one region. Absent on an older
    # backend, which reads as False — the wording those runs have always carried.
    ragged_border: bool = False
    # Which calibration masters were applied to the lights ("dark+flat",
    # "bias+flat", "flat", …), or None when the stack was uncalibrated / for
    # pre-schema-7 runs; lets a card show a "dark+flat" chip at a glance.
    calstat: str | None = None
    # The stacking options this run was made with (parsed from options_json), so
    # the History card can show *how* the result was combined (σ-clip / min-max /
    # drizzle) — the same badge the Gallery derives. Empty dict when unrecorded.
    options: dict[str, object] = {}
    # The AstroStack version that produced this run, for provenance ("made with
    # v0.75.0"). None for runs recorded before this was tracked (schema < 9).
    engine_version: str | None = None
    # True when the user saved an edit for this run in the editor but never
    # exported it, so the preview every surface shows is still the plain
    # auto-stretch of the linear stack rather than the picture they made. Lets
    # those surfaces say so — and offer to finish the export — instead of
    # silently presenting the wrong image. False for every ordinary run.
    unexported_edit: bool = False
    # The run whose picture the file this row names actually is, or None (the
    # normal case) when this run owns its own. Set only for a History row written
    # before the v0.81.7–0.81.8 overwrite guard, which still points at a *newer*
    # run's ``master.*`` because nothing ever migrated it — so the card shows this
    # run's frame count and integration time beside somebody else's image. Decided
    # server-side by :func:`webapp.displacedpicture.picture_owner_by_run_id` with
    # no file read beyond one ``stat`` per shared path, because the cheap History
    # endpoints promise not to open the FITS. Additive and optional: an older
    # client ignores it and behaves exactly as it does today.
    picture_owned_by_run_id: int | None = None

    # How many single-frame *field-fulls of sky* this run's canvas covers — 1.0
    # for a single field, ~4.0 for a 2x2 no-overlap mosaic (see
    # :mod:`webapp.field_fulls`). A mosaic's canvas grows as its panels are shot,
    # so ``total_exposure_s`` alone cannot say whether a target got *deeper* or
    # merely *wider* between two runs; dividing by this gives the per-pixel
    # integration the noise-vs-time trend actually depends on. None when the
    # target records no native frame shape or the run no canvas — the reader then
    # treats it as 1.0, which is exactly the pre-field behaviour. Additive.
    field_fulls: float | None = None
    # True when the *unattended* pass finished this run into a picture for the
    # user (it stamped a "what Auto did" note beside the run). Lets the hero
    # offer "leave this target's pictures alone" exactly where someone meets a
    # picture they did not make, rather than as a standing control on every
    # target page. Defaults False — every hand-driven run, and every run made
    # before the note existed; an older client simply ignores the field.
    auto_edited: bool = False


class JobOut(BaseModel):
    id: str
    kind: str
    target: str | None = None
    state: str
    phase: str = ""
    done: int = 0
    total: int = 0
    detail: str = ""
    created_utc: str | None = None
    started_utc: str | None = None
    finished_utc: str | None = None
    error: str | None = None
    # Stable canonical classification of a fatal error (memory_budget,
    # no_solved_frames, …) stamped server-side by JobManager. Mirrors the SSE
    # payload and Job.to_dict(); the frontend prefers it over string-matching the
    # raw `error` text (webapp/jobs.py, Jobs.tsx). None when unclassified.
    error_kind: str | None = None
    result: dict[str, Any] | None = None
    # What the automatic drizzle this job chose will cost — scale, the estimated
    # seconds for the drizzled run and for the plain stack it replaces, how many
    # past runs the rate was measured over, and whether this build measured them
    # (webapp/drizzletime.py). The owner asked to be told the estimate before an
    # automatic drizzle runs and then left alone (sign-off item 19), and a
    # running job's row is where he sees it. None on every other job, which is
    # every job that did not choose to drizzle itself.
    auto_drizzle: dict[str, Any] | None = None


class ImportWaitingOut(BaseModel):
    """An import job that has been queued too long, and what is holding the one
    serial worker. See `webapp/jobqueue.py`."""

    job_id: str
    queued_utc: str
    waiting_hours: float
    n_waiting: int
    holder_id: str | None = None
    holder_kind: str | None = None
    holder_target: str | None = None
    holder_hours: float | None = None


class JobQueueHealthOut(BaseModel):
    """``waiting`` is None on a healthy queue, which is the ordinary answer."""

    waiting: ImportWaitingOut | None = None


class TargetCreate(BaseModel):
    name: str


class MergeRequest(BaseModel):
    into: str
    sources: list[str]


class MergeSuggestionTarget(BaseModel):
    """One target inside a same-object merge suggestion."""

    safe: str
    name: str
    n_frames_accepted: int
    total_exposure_s: float


class MergeSuggestionOut(BaseModel):
    """A friendly "these look like the same object — combine them?" suggestion:
    a cluster of ≥2 targets whose plate-solved centres agree. ``targets`` are
    ordered deepest-integration first, so ``targets[0].safe`` is the natural
    ``into`` for the one-click merge (it keeps the most history). Read-only."""

    object_name: str | None  # catalog id/common name for the cluster, or null
    center_ra_deg: float
    center_dec_deg: float
    max_sep_arcmin: float    # widest pairwise separation in the group (arcmin)
    targets: list[MergeSuggestionTarget]


class CleanupSuggestionOut(BaseModel):
    """A leftover target an old (pre-v0.184.9) scan built before the scanner
    learned the Seestar folder convention. Read-only detection: the Library offers
    a one-click "remove these" and the user confirms; nothing is deleted until then
    (``DELETE /api/targets/{safe}``). ``reason`` is one of ``"video"`` /
    ``"photo"`` / ``"on_device_output"`` (built from a Seestar output, ``_video``
    or ``_photo`` folder rather than raw sub-frames — cannot be stacked) or
    ``"temp_folder"`` (built from another program's scratch folder sharing the
    astro share, e.g. ``batch_stack_tmp`` — not a capture folder at all) or
    ``"duplicate_sub"`` (a
    ``<T>_sub``-named duplicate holding the *same* raw subs the base target ``<T>``
    now owns — a harmless clutter/wasted-compute leftover, not corrupt data) or
    ``"legacy_mixed_drop"`` (a legacy giant target an old scan built from a
    whole-device / mixed-folder container drop, mixing several objects' subs with
    on-device outputs/videos — the correct per-target versions now exist, so it's a
    stale duplicate that keeps auto-stacking gibberish; flagged at scan time) or
    ``"duplicate_sub_merge"`` (the same confirmed duplicate as ``"duplicate_sub"``,
    except that this one also carries the owner's *own* data — a stack-run history
    or free-text notes that live nowhere else — so the honest offer is to **combine**
    it into its base rather than remove it; ``merge_into_safe`` / ``merge_into_name``
    name the destination for ``POST /api/targets/merge``, which carries the frames,
    the finished pictures and their recipes, and the notes/tags/preferences across
    before the leftover goes);
    ``detail`` is a plain-language explanation for the beginner.

    ``merge_into_safe`` / ``merge_into_name`` are additive and ``null`` for every
    other reason — a client that ignores them sees exactly the response it always
    did."""

    safe: str
    name: str
    n_frames: int
    reason: str
    detail: str
    merge_into_safe: str | None = None
    merge_into_name: str | None = None


class SkippedFolderOut(BaseModel):
    """A folder in ``incoming/`` a scan walked past and could not fully account
    for: it is named like the Seestar's own finished picture (a bare ``<T>/``
    beside a ``<T>_sub/``), but some of the files inside it are *not* named like
    the device's output — so they may be raw subs that aren't reaching a stack.

    Read-only and remembered from the last scan rather than re-derived, so the
    Library page can show it without walking ``incoming/`` on every poll
    (``webapp/skipped_folders.py``). ``path`` is the folder on disk, posted back
    verbatim as ``POST /api/scan``'s ``root`` to bring exactly that folder in —
    and re-confined server-side on the way, like any other scan root. Nothing
    here changes anything on disk: the app never writes to ``incoming/``."""

    name: str
    path: str
    n_files: int
    n_unrecognised: int
    #: Which rule skipped it: ``"device_output"`` (the case above) or
    #: ``"temp_folder"`` — another program's scratch directory, skipped by name
    #: at scan time (owner-decided 2026-09-08). Additive with a default, so an
    #: older frontend ignores it and an older backend omitting it reads as the
    #: only case that backend could produce.
    reason: str = "device_output"


class ScanRequest(BaseModel):
    # Default: settings.incoming_dir. When given, it must name that folder or one
    # inside it — the router confines it (`_confined_scan_root`), because this is
    # the one ingest input that isn't a database `safe_name`.
    #
    # A root naming a folder *inside* incoming is the scoped "bring this one
    # folder in" scan: the folder itself becomes the target, named by the same
    # Seestar convention a whole-incoming scan would have used
    # (`scanner.target_name_for_folder`). It used to file every frame under
    # `Unsorted` instead, which made the field read like a shortcut it wasn't.
    root: str | None = None


# ---------------------------------------------------------------------------
# StackOptions form schema
# ---------------------------------------------------------------------------


class StackOptionField(BaseModel):
    key: str
    label: str
    type: Literal["bool", "int", "float", "str", "enum", "curve"]
    group: Literal["simple", "advanced"]
    default: Any = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    options: list[str] | None = None
    # Optional friendly display names for enum ``options`` (value -> label); the
    # form falls back to the raw value for any option without a mapping.
    option_labels: dict[str, str] | None = None
    help: str | None = None
    # When set, the field is only relevant if another field is truthy, or — with
    # the ``"key=value"`` form — equals a specific value.
    depends_on: str | None = None
    # Display units for a numeric field, when the engine's own unit is not what a
    # beginner should be typing. ``"percent"`` means the value is a fraction in
    # (0, 1] that the form shows and accepts as 0–100 with a ``%`` suffix,
    # converting at the boundary — the *stored* value, the engine field and its
    # bounds are unchanged. ``None`` (the default, and every other field) means
    # the form shows the raw number, exactly as it always has.
    unit: Literal["percent"] | None = None
    # The bundled glossary entry that explains the *concept* this control acts
    # on — ``"sigma-clipping"`` for "Sigma clipping" — so the form can link at
    # ``/glossary#sigma-clipping``. ``help`` says what the control does; this
    # says what the word means, which is a different question and the one a
    # beginner is more often stuck on. ``None`` (most fields, and every editor
    # param that maps to no term) renders exactly as before.
    # ``tests/test_glossary_links.py`` fails if a slug here is not in the
    # bundled glossary, so a link can never be dead.
    glossary: str | None = None


# Curated descriptors. `default` is filled from the dataclass at import time so
# there's exactly one source of truth for defaults.
_DESCRIPTORS: list[dict[str, Any]] = [
    # --- simple ---
    {"key": "output_name", "label": "Output name", "type": "str", "group": "simple",
     "help": "Base filename for the stacked outputs."},
    {"key": "auto_reject", "label": "Auto outlier removal", "type": "bool", "group": "simple",
     "help": "Picks the best outlier removal for how many subs land on one pixel "
             "— min/max where that is a handful (sigma clipping can't catch a lone "
             "satellite/plane trail there), sigma clipping where it's deep — so you "
             "don't have to choose. On a mosaic it's the thinnest panel's depth that "
             "decides, not the target's total. When on, it overrides the two options "
             "below."},
    {"key": "sigma_clip", "glossary": "sigma-clipping", "label": "Sigma clipping", "type": "bool", "group": "simple",
     "help": "Reject per-pixel outliers (satellites, cosmic rays, planes)."},
    {"key": "sigma_kappa", "glossary": "sigma-clipping", "label": "Sigma κ", "type": "float", "group": "simple",
     "min": 1.0, "max": 5.0, "step": 0.1, "depends_on": "sigma_clip",
     "help": "Lower = more aggressive rejection."},
    {"key": "min_max_reject", "glossary": "min-max-rejection", "label": "Min/max rejection", "type": "bool", "group": "simple",
     "help": "Drop one per-pixel min and max before averaging. Removes a lone "
             "satellite/plane trail or hot/cold sample even in a small stack, "
             "where sigma clipping can't. Needs 3 subs on a pixel to have a "
             "brightest and a darkest it can spare — on a mosaic that's a panel's "
             "depth, not the target's total. Takes precedence over sigma clipping "
             "and ignores quality weights."},
    {"key": "min_max_reject_count", "glossary": "min-max-rejection", "label": "Extremes to drop (per side)", "type": "int",
     "group": "advanced", "min": 1, "max": 5, "step": 1, "depends_on": "min_max_reject",
     "help": "How many of the lowest and highest values to drop at each pixel. 1 = "
             "the classic single min/max drop. Raise it to remove several trails "
             "crossing one pixel across a session (3 → up to 3 trails). Only applied "
             "where a pixel has at least 2×this+1 frames; costs a little more memory."},
    {"key": "background_flatten", "glossary": "background-flattening", "label": "Background flatten", "type": "bool", "group": "simple",
     "help": "Subtract a per-frame sky model to remove gradients."},
    {"key": "quality_weighted", "glossary": "quality-weighting", "label": "Quality weighting", "type": "bool", "group": "simple",
     "help": "Weight sharper / clearer frames more heavily."},
    {"key": "photometric_normalize", "glossary": "photometric-normalisation",
     "label": "Photometric normalization", "type": "bool",
     "group": "advanced",
     "help": "Gain-match every frame's brightness to the run's median before combining, "
             "so haze and airmass across a multi-night session don't weaken outlier "
             "rejection or let hazy nights dim the result. Uses each frame's measured "
             "transparency; leaves un-measured frames untouched. Mosaics do this "
             "automatically — a panel shot through haze would otherwise stay dimmer "
             "than the one next to it."},
    {"key": "panel_gain_match", "glossary": "mosaic", "label": "Match mosaic panel brightness", "type": "bool",
     "group": "advanced",
     "help": "Mosaics only. Where two panels overlap they photograph the same sky, so "
             "their brightness there can be compared honestly — this uses that to lift "
             "a panel shot through haze up to match its neighbours, instead of leaving "
             "it as a darker tile with a step along the join. Leave it on: it measures "
             "first and changes nothing at all unless the overlaps give it a clear "
             "answer. Single-field targets ignore this."},
    {"key": "lucky_fraction", "glossary": "fwhm", "label": "Lucky imaging (keep the sharpest frames)",
     "type": "float", "group": "simple", "min": 0.05, "max": 1.0, "step": 0.05,
     "unit": "percent",
     "help": "Keep only the sharpest frames by FWHM and drop the rest. Type how "
             "much to keep: 100 = keep all, 75 = keep the sharpest three-quarters, "
             "50 = the sharpest half. The finished picture is badged with the same "
             "number (e.g. \"Lucky 50%\")."},
    {"key": "drizzle", "glossary": "drizzle", "label": "Drizzle (super-resolution)", "type": "bool", "group": "simple",
     "help": "Use the drizzle algorithm: a finer output grid, rebuilt from the tiny "
             "shifts between subs. Best with 200+ dithered subs on each output pixel "
             "— on a mosaic that's per panel, not the target's total, so a 3x3 "
             "raster needs about nine times as many subs to get there."},
    {"key": "drizzle_reject", "glossary": "drizzle", "label": "Drizzle outlier rejection", "type": "bool",
     "group": "simple", "depends_on": "drizzle",
     "help": "Second drizzle pass that rejects satellites, plane trails and cosmic "
             "rays (single-pass drizzle keeps them). Uses Sigma κ; needs 4+ frames. "
             "Takes roughly 2–3× as long. Unattended stacks (auto-stack, Process "
             "target) turn this on for themselves when there's memory for it."},
    {"key": "mono", "label": "Mono / filtered subs", "type": "bool", "group": "simple",
     "help": "Stack as single-channel luminance (no debayer). For mono cameras and "
             "L/R/G/B/narrowband subs. Combine channels later in Channel combine."},
    # --- advanced ---
    {"key": "background_mode", "glossary": "background-flattening", "label": "Background mode", "type": "enum", "group": "advanced",
     "options": ["per_channel", "luminance"],
     "option_labels": {"per_channel": "Per channel", "luminance": "Luminance"},
     "depends_on": "background_flatten",
     "help": "How the per-frame sky model is fitted. Per channel flattens R, G and B "
             "separately — best for star fields and small targets. Luminance fits one "
             "shared model and keeps colour on extended emission (nebulae like M42 / "
             "Lagoon / North America), where per-channel can leave cyan cores and red "
             "halos. Switch to Luminance for a big diffuse nebula."},
    {"key": "background_model", "glossary": "background-flattening", "label": "Sky model per sub",
     "type": "enum", "group": "advanced",
     "options": ["mesh", "plane", "quadratic"],
     "option_labels": {"mesh": "Fine grid (standard)",
                       "plane": "Gentle: tilt only (protects large nebulae)",
                       "quadratic": "Gentle: tilt and curve"},
     "depends_on": "background_flatten",
     "help": "How the sky glow is taken out of each sub before stacking. The standard "
             "fine grid follows the sky closely, but on a big faint nebula it takes "
             "most of the nebula away with the sky. 'Tilt only' removes just the "
             "light-pollution slope, so large nebulae keep their faint outer parts — "
             "but any darkening towards the corners stays in. 'Tilt and curve' also "
             "takes out that soft darkening, and keeps a little less of a very big "
             "nebula. A trial option, off until you choose it from a side-by-side on "
             "your own targets."},
    {"key": "background_box_size", "glossary": "background-flattening", "label": "Background box size", "type": "int",
     "group": "advanced", "min": 32, "max": 512, "step": 16, "depends_on": "background_flatten",
     "help": "Grid size (px) of the sky model. Smaller follows finer gradients but risks "
             "eating real nebulosity; larger is gentler. 128 suits most Seestar frames."},
    {"key": "suppress_hot_pixels", "glossary": "hot-pixel", "label": "Hot-pixel suppression", "type": "bool",
     "group": "advanced",
     "help": "Replace stuck hot/cold pixels with a local median before stacking. "
             "Cheap (~10 ms/frame) and safe to leave on."},
    {"key": "hot_pixel_sigma", "glossary": "hot-pixel", "label": "Hot-pixel σ", "type": "float", "group": "advanced",
     "min": 2.0, "max": 10.0, "step": 0.5, "depends_on": "suppress_hot_pixels",
     "help": "How far above the local median a pixel must sit to count as hot. Lower = "
             "catches more (but can nibble faint stars); higher = only the worst."},
    {"key": "star_match_unsolved", "glossary": "alignment",
     "label": "Include subs that aren't located yet", "type": "bool",
     "group": "advanced",
     "help": "Only subs the app has found in the sky can normally be stacked, so on a "
             "faint or star-poor target most of your night can be left out. With this "
             "on, the app recognises the same stars in each un-located sub and lines it "
             "up with one it did find — so they join the picture too. It never guesses: "
             "a sub whose stars don't clearly match is simply left out, exactly as it is "
             "now. Mosaics are included: every panel that has at least one located sub "
             "can place its own, and each sub goes on the panel its stars actually "
             "match — but a panel where nothing at all was located stays out. Off by "
             "default, and it reads each un-located sub once more, so it adds some "
             "time."},
    {"key": "subpixel_refine", "glossary": "alignment", "label": "Sub-pixel alignment refine", "type": "bool",
     "group": "advanced",
     "help": "Add a phase-correlation pass that nudges each frame by a fraction of a "
             "pixel after the plate-solve align, for slightly tighter stars. Costs a "
             "little more time per frame; off by default."},
    {"key": "final_gradient_removal", "glossary": "background-flattening", "label": "Final gradient removal", "type": "bool",
     "group": "advanced", "help": "Post-stack gradient removal with object masking."},
    {"key": "final_gradient_mode", "glossary": "background-flattening", "label": "Final gradient mode", "type": "enum",
     "group": "advanced", "options": ["per_channel", "luminance"],
     "option_labels": {"per_channel": "Per channel", "luminance": "Luminance"},
     "depends_on": "final_gradient_removal",
     "help": "Same choice as Background mode, applied to the one post-stack gradient "
             "pass. Use Luminance for extended nebulae to keep their colour; Per channel "
             "for star fields."},
    {"key": "final_gradient_box_size", "glossary": "background-flattening", "label": "Final gradient box size", "type": "int",
     "group": "advanced", "min": 64, "max": 1024, "step": 32,
     "depends_on": "final_gradient_removal",
     "help": "Grid size (px) of the post-stack gradient model. Larger than the per-frame "
             "box because it works on the full stacked image; 256 suits most stacks."},
    {"key": "scale_dark_to_light", "glossary": "master-dark", "label": "Scale dark to sub exposure", "type": "bool",
     "group": "advanced",
     "help": "When your master dark was shot at a different exposure than these subs, "
             "scale its dark current to match: dark = bias + (dark − bias)×(sub ÷ dark "
             "exposure). Needs a master bias selected too (to hold the readout pedestal "
             "fixed); without one the dark is used unscaled."},
    {"key": "repair_sensor_defects", "glossary": "master-dark", "label": "Repair hot/dead pixels from the dark",
     "type": "bool", "group": "advanced",
     "help": "Use your master dark to find the photosites that are broken — bright in "
             "every dark, or stuck dark — and replace just those from their same-colour "
             "neighbours, before the colours are reconstructed. Every other pixel, "
             "including every star, is left exactly as it was. Needs a master dark (or "
             "bias) selected; off by default."},
    {"key": "learned_hot_pixel_map", "glossary": "hot-pixel", "label": "Find hot pixels from your subs",
     "type": "bool", "group": "advanced",
     "help": "No darks needed. The app looks at a sample of this target's subs (up to "
             "150, spread over your nights) and finds the single pixels that are too "
             "bright, or stuck dark, in most of them — stars move between subs, a broken "
             "pixel does not. Those pixels are fixed from their same-colour neighbours "
             "before the colours are made, so they can't leave coloured specks or "
             "trails. The list is remembered for this target. If your subs did not move "
             "on the sky it does nothing, rather than risk touching stars. A trial "
             "option, off until you choose it from a side-by-side on your own targets."},
    {"key": "color_calibration", "glossary": "colour-calibration", "label": "Color calibration", "type": "bool", "group": "advanced",
     "help": "Balance the stack's colour so a neutral background reads grey, at stack "
             "time. The editor also offers colour calibration, so you can leave this off "
             "and do it there with a live preview."},
    # "gaia" is retired (v0.418.0) — see RETIRED_OPTION_VALUES below and MODE_GAIA in
    # seestack/post/color_cal.py. It needed a CDS network call and an astroquery the
    # image does not ship, so choosing it did nothing and said nothing.
    {"key": "color_calibration_mode", "glossary": "colour-calibration", "label": "Color cal. mode", "type": "enum",
     "group": "advanced", "options": ["gray_star"],
     "option_labels": {"gray_star": "Gray-star (offline)"},
     "depends_on": "color_calibration",
     "help": "Balances the stack so the average star reads neutral, which removes the "
             "camera's colour cast. Fully offline — nothing leaves your box."},
    {"key": "mosaic_canvas", "glossary": "mosaic", "label": "Canvas mode", "type": "enum", "group": "advanced",
     "options": ["auto", "union", "reference"],
     "help": "Output framing when frames don't all cover the same field. Auto uses a "
             "union canvas only when the frames span more than one Seestar field (a "
             "mosaic), else the reference frame. Union always keeps every frame's area; "
             "Reference always crops to the first frame. Leave on Auto unless mosaicking."},
    {"key": "tiff_mode", "label": "TIFF mode", "type": "enum", "group": "advanced",
     "options": ["linear", "autostretch"],
     "help": "How the exported TIFF is scaled. Linear keeps the raw stacked data (looks "
             "dark on screen but is what you edit — like DeepSkyStacker). Autostretch "
             "bakes in a gentle stretch so the TIFF is viewable straight away."},
    {"key": "drizzle_pixfrac", "glossary": "drizzle", "label": "Drizzle pixfrac", "type": "float", "group": "advanced",
     "min": 0.1, "max": 1.0, "step": 0.05, "depends_on": "drizzle",
     "help": "How much each input pixel is shrunk before it's dropped onto the finer "
             "grid. Smaller = sharper but needs more frames to fill gaps; 0.8 is a safe "
             "middle. Only used when Drizzle is on."},
    {"key": "drizzle_scale", "glossary": "drizzle", "label": "Drizzle scale", "type": "float", "group": "advanced",
     "min": 1.0, "max": 4.0, "step": 0.1, "depends_on": "drizzle",
     "help": "Output resolution multiplier. 2.0 = twice the reference resolution (full "
             "super-res), 1.0 = same size. Higher needs many well-dithered frames to pay "
             "off. Only used when Drizzle is on."},
    {"key": "drizzle_kernel", "glossary": "drizzle", "label": "Drizzle kernel", "type": "enum", "group": "advanced",
     "options": ["square", "gaussian", "turbo", "lanczos2", "lanczos3"], "depends_on": "drizzle",
     "help": "Shape used to spread each pixel onto the output grid. Square is the robust "
             "default; Gaussian is smoother; Lanczos is sharpest but can ring around "
             "bright stars. Only used when Drizzle is on."},
    {"key": "quick_look_interval", "label": "Quick-look every N frames", "type": "int",
     "group": "advanced", "min": 0, "max": 1000, "step": 10,
     "help": "Save a preview every N frames during pass 1. 0 = off."},
    {"key": "save_progress", "label": "Save a “watch it appear” clip", "type": "bool",
     "group": "advanced",
     "help": "Keep a short looping animation of your picture coming together as frames "
             "stack, shown on the result. When the subs span several nights it becomes "
             "a night-by-night reel instead \u2014 one frame per capture night, each "
             "captioned with the date and how many subs are in by then, so you can see "
             "what another night actually added. A fun beginner extra; off by default."},
    {"key": "record_rejection_map", "label": "Record what rejection removed",
     "type": "bool", "group": "advanced",
     "help": "Keep a map of where outlier rejection dropped samples, so the finished "
             "picture can show you the satellite trails and cosmic rays it cleaned out "
             "for you. Doesn't change a single pixel of the result — it only watches. "
             "Costs a little extra memory while stacking; off by default."},
    {"key": "incremental", "label": "Add new subs to the last stack (much faster)",
     "type": "bool", "group": "advanced",
     "help": "Reuses the last stack and reads only the subs that are new since then, "
             "so a night added to a big target takes minutes instead of hours. It keeps "
             "a file of about 100 MB next to this target's pictures. If anything else "
             "changed — your settings, a sub you un-accepted, the framing — it rebuilds "
             "from every sub by itself. Plain and sigma-clipped stacks of one field only; "
             "drizzle and mosaics always rebuild. Off by default: turn it on and press "
             "“Save as defaults” to use it for this target's automatic stacks."},
    {"key": "max_workers", "label": "Max workers", "type": "int", "group": "advanced",
     "min": 1, "max": 64, "step": 1, "help": "Blank = all CPU cores."},
    {"key": "use_gpu", "label": "Use GPU (if available)", "type": "bool", "group": "advanced",
     "help": "Blank = auto-detect."},
]


def _dataclass_defaults() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in dataclasses.fields(StackOptions):
        if f.default is not dataclasses.MISSING:
            out[f.name] = f.default
        elif f.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
            out[f.name] = f.default_factory()  # type: ignore[misc]
        else:
            out[f.name] = None
    return out


# Project meta key under which per-target stacking defaults are stored. Shared
# by the stack router (read/write) and the pipeline (auto-stack reads it).
# Carried across a merge when the destination has none of its own — listed by
# value in ``seestack.io.merge._CARRIED_TARGET_META``, with a drift test.
STACK_DEFAULTS_META_KEY = "web_stack_defaults"


def stack_option_fields() -> list[StackOptionField]:
    """The form schema, with defaults sourced from the dataclass."""
    defaults = _dataclass_defaults()
    fields: list[StackOptionField] = []
    for d in _DESCRIPTORS:
        d = dict(d)
        d.setdefault("default", defaults.get(d["key"]))
        fields.append(StackOptionField(**d))
    return fields


# StackOptions fields that are intentionally NOT user-facing form controls, so
# they have no descriptor. Two kinds, both server-owned:
#   * the calibration master *paths*, resolved server-side from master ids;
#   * ``unattended`` — the "nobody is watching this run" posture, written by
#     ``pipeline._stack_target`` after every option merge.
# Neither may ever be set from raw client input.
NON_FORM_KEYS = {"dark_path", "flat_path", "flat_dark_path", "bias_path",
                 "unattended", "auto_drizzle"}


def describable_keys() -> set[str]:
    return {d["key"] for d in _DESCRIPTORS}


def strip_non_form_keys(data: dict[str, Any]) -> dict[str, Any]:
    """Return *data* without any ``NON_FORM_KEYS`` (the calibration master paths
    and the two posture flags, ``unattended`` and ``auto_drizzle``).

    Those paths are resolved server-side from master *ids* and must never
    originate from raw client input (a settings PUT body, a persisted global
    ``default_stack_options``). Callers that seed a StackOptions dict from a
    source that could carry client-supplied paths strip them with this first;
    legitimate server-resolved paths (from ``trigger_stack`` / auto-bind) are
    applied downstream, after the stripped base. The two posture flags ride
    along for the same reason — ``unattended`` says whether anybody is watching
    the run and ``auto_drizzle`` whether the app may choose the drizzle itself,
    and only the server that started the job knows either.
    """
    return {k: v for k, v in data.items() if k not in NON_FORM_KEYS}


# Enum values a previous version legitimately wrote and this one no longer offers,
# mapped to what they now mean. Removing a choice from a descriptor's ``options``
# would otherwise make ``validate_stack_options`` *reject* a value already sitting
# in someone's ``config.json`` ``default_stack_options`` or in a per-target
# stack-default — the Stack form would 422 on every submit and the walk-away
# auto-stack chain would fail with it. AGENTS.md §9 forbids exactly that, so a
# retired value is translated rather than refused.
#
#   color_calibration_mode "gaia" → "gray_star" (v0.418.0): the Gaia mode queried
#   the CDS archive over the network and needed an astroquery the image does not
#   ship, so it had always silently fallen back to gray-star anyway.
RETIRED_OPTION_VALUES: dict[str, dict[str, str]] = {
    "color_calibration_mode": {"gaia": "gray_star"},
}


def normalise_retired_option_values(data: dict[str, Any]) -> dict[str, Any]:
    """Return *data* with any retired enum value replaced by its successor.

    A shallow copy; the input is never mutated. Keys with no retirement, and
    values that are not retired, are passed through untouched — so on every
    ordinary dict this is the identity.
    """
    out = dict(data)
    for key, mapping in RETIRED_OPTION_VALUES.items():
        value = out.get(key)
        if isinstance(value, str) and value in mapping:
            out[key] = mapping[value]
    return out


def coerce_stack_options(data: dict[str, Any]) -> StackOptions:
    """Build a StackOptions from a (possibly partial) dict, ignoring unknowns.

    ``None`` means "use the dataclass default" (that is how
    :func:`validate_stack_options` treats it too). A cleared numeric field in the
    React form posts ``null`` (``StackOptionControl`` emits ``v === "" ? null``),
    which for a non-optional field like ``sigma_kappa: float`` would otherwise be
    written straight into the dataclass and blow up in the engine with a raw
    ``TypeError`` (``NoneType * float``). Dropping ``None`` here is also safe for
    the genuinely-optional fields (``max_workers``, ``dark_path`` …) whose default
    is itself ``None`` — dropping the key yields the identical value. This is the
    single choke point every stack path funnels through (form POST, per-target
    stack-defaults, the global ``default_stack_options``), so guarding it here
    protects them all — including the walk-away auto-stack.
    """
    valid = {f.name for f in dataclasses.fields(StackOptions)}
    data = normalise_retired_option_values(data)
    clean = {k: v for k, v in data.items() if k in valid and v is not None}
    return StackOptions(**clean)


def validate_stack_options(data: dict[str, Any]) -> None:
    """Validate client-supplied stack-option *values* against the form descriptors.

    ``coerce_stack_options`` only drops unknown keys — it does **no** enum/range
    checking (``StackOptions`` is a plain dataclass), so a client bypassing the
    React form could send e.g. ``tiff_mode="garbage"`` or an out-of-range
    ``sigma_kappa``/``drizzle_scale`` and get a ``200 {job_id}`` back, only for the
    job to fail cryptically deep in the engine. Endpoints call this first and turn
    a ``ValueError`` into a plain-language ``400``.

    Raises ``ValueError`` on the first bad enum choice or out-of-range number.
    Unknown keys are ignored (coerce drops them); server-resolved calibration
    paths (``NON_FORM_KEYS``) and ``None`` values ("use default") are skipped.
    """
    fields = {f.key: f for f in stack_option_fields()}
    # A retired value is what a previous version wrote, not a bad choice a client
    # invented — translate before judging, or an upgrade would 422 the Stack form.
    data = normalise_retired_option_values(data)
    for key, value in data.items():
        if key in NON_FORM_KEYS or value is None:
            continue
        fld = fields.get(key)
        if fld is None:
            continue  # unknown key — coerce_stack_options ignores it
        if fld.type == "enum" and fld.options is not None:
            if value not in fld.options:
                raise ValueError(
                    f"{fld.label}: {value!r} is not a valid choice "
                    f"(expected one of {', '.join(map(str, fld.options))})")
        elif fld.type in ("int", "float"):
            # bool is a subclass of int — a checkbox value in a numeric field is wrong.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{fld.label}: expected a number, got {value!r}")
            # JSON lets a body carry ``NaN``, and a NaN slips past both range checks
            # below (every comparison with it is false), so ``sigma_kappa: NaN`` was
            # accepted with a 200 and handed to the engine. (An integer too big for a
            # float makes ``isfinite`` raise; it is out of range anyway.)
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError(f"{fld.label}: expected a finite number, got {value!r}")
            # An ``int``-typed option must be a whole number. ``coerce_stack_options``
            # does no coercion (StackOptions is a plain dataclass), so a fractional
            # float (e.g. ``max_workers=3.5``) would otherwise slip through and reach
            # the engine as a float. An *integral* float (``3.0``) is fine.
            if fld.type == "int" and isinstance(value, float) and not value.is_integer():
                raise ValueError(
                    f"{fld.label}: expected a whole number, got {value!r}")
            if fld.min is not None and value < fld.min:
                raise ValueError(
                    f"{fld.label}: {value} is below the minimum of {fld.min}")
            if fld.max is not None and value > fld.max:
                raise ValueError(
                    f"{fld.label}: {value} is above the maximum of {fld.max}")


# ---------------------------------------------------------------------------
# Editor operation schema (adapts the engine's EditParam to StackOptionField so
# the frontend renders editor controls with the same machinery as stack options).
# ---------------------------------------------------------------------------


class EditOpOut(BaseModel):
    id: str
    label: str
    group: str
    stage: str
    proxy_safe: bool
    is_stretch: bool
    heavy: bool = False
    help: str | None = None
    #: The glossary entry for the concept this op performs — see
    #: :attr:`StackOptionField.glossary`.
    glossary: str | None = None
    params: list[StackOptionField]


def editor_ops_schema() -> list[EditOpOut]:
    from seestack.edit.registry import all_specs

    out: list[EditOpOut] = []
    for spec in all_specs():
        params = [
            StackOptionField(
                key=p.key, label=p.label, type=p.type, group=p.group,
                default=p.default, min=p.min, max=p.max, step=p.step,
                options=p.options, option_labels=p.option_labels,
                help=p.help, depends_on=p.depends_on, glossary=p.glossary,
            )
            for p in spec.params
        ]
        out.append(EditOpOut(
            id=spec.id, label=spec.label, group=spec.group, stage=spec.stage,
            proxy_safe=spec.proxy_safe, is_stretch=spec.is_stretch,
            heavy=spec.heavy, help=spec.help, glossary=spec.glossary,
            params=params,
        ))
    return out
