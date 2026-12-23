"""Tonight — an offline deep-sky observability planner.

Given an observer location and a moment in time, rank deep-sky targets by how
*observable* they are during tonight's dark window: how high they climb, how
long they spend above a usable altitude, and how much a bright, nearby Moon will
wash them out. It answers the pre-capture question "what's worth pointing the
Seestar at tonight?" — the complement to the post-capture stack/edit pipeline.

Everything here is **offline and deterministic**: pure ``astropy`` (already a
dependency) over bundled catalogs (``data/messier.json`` plus a curated set of
popular non-Messier NGC/IC targets in ``data/deepsky_popular.json``). No network,
no heavy dependency. Every entry point takes the reference time explicitly, so a
fixed date + site always yields the same plan (which is what the tests pin).

Design notes
------------
* The dark window is astronomical twilight (Sun below −18°). If the site never
  gets that dark tonight (short summer nights at high latitude) it degrades to
  nautical (−12°), then to Sun-below-horizon, so the planner still returns a
  usable window rather than nothing. ``None`` only when the Sun never sets.
* Coordinates are catalog J2000 (ICRS); transforming to Alt/Az at the real
  observation time lets astropy handle precession/refraction. The bundled
  coordinates are accurate to a fraction of a degree — ample for ranking, which
  only cares about altitude and window length.
* This module never imports from :mod:`webapp` (engine layer stays pure).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np

from seestack.framing import (
    FramingHint,
    MosaicPlan,
    RecentreNudge,
    FrameField,
    framing_hint,
    mosaic_plan,
)
from seestack.portfolio import per_pixel_total
from seestack.sharecard import format_duration
from seestack.target_difficulty import DifficultyHint, target_difficulty

log = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).parent / "data"
# Bundled deep-sky catalogs, loaded and concatenated in order. Messier first (its
# ids/names are canonical), then a curated set of popular non-Messier NGC/IC
# targets so "start something new" can suggest the well-known objects a Seestar
# owner actually shoots (Double Cluster, Veil, North America, …). Static files,
# no network. A later file never overrides an id an earlier one already defined.
_CATALOG_FILES = ("messier.json", "deepsky_popular.json")

# Altitude thresholds (deg) for the dark window, tried in order. Astronomical
# dark is ideal; the fallbacks keep short summer nights usable rather than empty.
_DARK_THRESHOLDS = (-18.0, -12.0, -6.0, -0.833)

# Curated "showpiece" whitelist for the "what should I shoot next?" suggester
# (:func:`suggest_targets`). These are the famous, bright, large crowd-pleasers a
# beginner Seestar owner actually enjoys — deliberately *not* the whole catalog,
# so a discovery suggestion is always something genuinely easy and rewarding
# rather than a faint 12th-magnitude smudge. Spread across the sky (galaxies,
# nebulae and clusters at a range of right ascensions) so something here is
# well-placed on any clear night, north or south. Ids must match the bundled
# catalogs exactly; any id not present is simply skipped, so the list is safe to
# curate independently of the catalog files.
_SHOWPIECE_IDS = frozenset({
    # Galaxies
    "M31", "M33", "M51", "M81", "M82", "M101", "M104", "M63", "M106",
    "NGC 253", "NGC 4565", "NGC 891",
    # Nebulae
    "M42", "M8", "M20", "M16", "M17", "M27", "M57", "M97",
    "NGC 7000", "NGC 6992", "NGC 7293", "NGC 7635", "IC 1805", "IC 5070", "NGC 3372",
    # Star clusters
    "M13", "M45", "M44", "M11", "M22", "M4", "M92", "NGC 869", "NGC 457", "M52",
})


def _configure_iers_offline() -> None:
    """Keep all time/earth-orientation maths offline and non-fatal.

    Without this astropy may try to *download* the IERS-A table (blocked/slow on
    a headless NAS) and, for dates past the bundled IERS-B table, *raise* instead
    of extrapolating. Our sub-degree ranking tolerates the extrapolation, so we
    disable the download and downgrade the past-table error to a silent
    extrapolation. Idempotent; called before any ``Time`` conversion.
    """
    from astropy.utils import iers

    iers.conf.auto_download = False
    iers.conf.iers_degraded_accuracy = "ignore"
    # The bundled IERS-A predictive table goes "stale" after auto_max_age days
    # (default 30). Once a deployed image's astropy data ages past that — or when
    # planning a date >30 days out — astropy *raises* ("predictive values that are
    # more than 30.0 days old") rather than use the stale table, which would 500
    # the planner on an offline NAS. Disable the staleness check: the IERS
    # correction is sub-arcsecond, far below this planner's degree-level ranking.
    iers.conf.auto_max_age = None


@dataclass(frozen=True)
class Observer:
    """Where the telescope is. Elevation is metres above sea level."""

    lat_deg: float
    lon_deg: float
    elevation_m: float = 0.0

    def earth_location(self):  # noqa: ANN201 — astropy EarthLocation
        from astropy import units as u
        from astropy.coordinates import EarthLocation

        return EarthLocation(
            lat=self.lat_deg * u.deg,
            lon=self.lon_deg * u.deg,
            height=self.elevation_m * u.m,
        )


@dataclass(frozen=True)
class HorizonProfile:
    """An azimuth→minimum-unobstructed-altitude mask (trees / buildings / house).

    ``points`` is a tuple of ``(azimuth_deg, min_altitude_deg)`` samples; the
    lowest *clear* altitude at any azimuth is linear-interpolated between them,
    wrapping around 360°. An **empty** profile means a flat, unobstructed horizon
    — the planner then uses only the numeric ``min_altitude_deg`` floor, exactly
    as before this feature existed. Build one from user input with
    :meth:`from_pairs`, which sanitises and orders the points.
    """

    points: tuple[tuple[float, float], ...] = ()

    @classmethod
    def from_pairs(cls, pairs) -> HorizonProfile:  # noqa: ANN001
        """Sanitise raw ``[[az, alt], …]`` input into a stable profile.

        Drops malformed / non-finite entries, wraps azimuth into ``[0, 360)``,
        clamps altitude into ``[0, 90]``, de-duplicates repeated azimuths (keeping
        the *taller* obstruction — a tree is a tree), and sorts by azimuth so
        :meth:`altitude_at` can interpolate.
        """
        import math

        cleaned: dict[float, float] = {}
        for pair in pairs or ():
            try:
                az = float(pair[0]) % 360.0
                alt = float(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if not (math.isfinite(az) and math.isfinite(alt)):
                continue
            alt = max(0.0, min(90.0, alt))
            az = round(az, 3)
            cleaned[az] = max(alt, cleaned.get(az, 0.0))
        return cls(points=tuple(sorted(cleaned.items())))

    def is_empty(self) -> bool:
        return not self.points

    def altitude_at(self, az_deg):  # noqa: ANN001, ANN201
        """Interpolated obstruction altitude(s) at the given azimuth(s), in deg.

        Accepts a scalar or an array; returns the same shape. An empty profile
        reports 0° everywhere (nothing blocks the sky).
        """
        az = np.asarray(az_deg, dtype=float) % 360.0
        if not self.points:
            return np.zeros_like(az)
        azs = np.array([p[0] for p in self.points], dtype=float)
        alts = np.array([p[1] for p in self.points], dtype=float)
        # ``period`` makes np.interp wrap 350°→10° through the seam correctly.
        return np.interp(az, azs, alts, period=360.0)


@dataclass(frozen=True)
class CatalogObject:
    """One bundled deep-sky target."""

    id: str
    name: str
    ra_deg: float
    dec_deg: float
    type: str
    con: str
    # Major-axis angular size in arcminutes, when the catalog records it — used by
    # the "will it fit in one frame?" framing hint (:mod:`seestack.framing`).
    # ``None`` for the many entries without a vetted size (we never guess a size).
    size_arcmin: float | None = None
    # Minor-axis angular size in arcminutes, vetted for the objects that are
    # bigger than one Seestar frame — the "how big a mosaic?" panel-count plan
    # (:func:`seestack.framing.mosaic_plan`) needs it, because an elongated
    # object needs far fewer panels than its major axis alone implies. ``None``
    # everywhere else, where the plan falls back to a square (worst-case) box.
    size_minor_arcmin: float | None = None
    # A plain-language, beginner-friendly one-liner about the object ("what am I
    # looking at?"), curated for the popular targets; ``""`` when the catalog has
    # none (the object-info card then reads fine from type + constellation alone).
    blurb: str = ""
    # Distance in light-years — which *is* the light-travel time in years, so it
    # drives the "how far did you see?" line (:mod:`seestack.lighttravel`).
    # ``None`` for an entry without a vetted distance (we never guess one).
    distance_ly: float | None = None
    # Only meaningful when ``type == "nebula"``: which family the glow belongs to
    # — ``"emission"`` (Hα red-pink), ``"reflection"`` (dust-lit blue),
    # ``"both"``, or ``"unknown"``. Drives the "does my colour look right?"
    # sanity note (:mod:`seestack.colourcheck`); ``""`` everywhere else, and
    # ``both``/``unknown`` deliberately produce no verdict at all.
    nebula_class: str = ""


@dataclass
class DarkWindow:
    """Tonight's usable-darkness interval (UTC) and how it was defined."""

    start: datetime
    end: datetime
    # The Sun-altitude threshold (deg) that actually defined this window — −18 in
    # the normal case, a shallower fallback for short summer nights.
    sun_alt_threshold_deg: float
    # True when this window was **clipped to "now"** because the darkness had
    # already begun (:func:`upcoming_dark_windows`), so ``duration_minutes`` is
    # the darkness *left* rather than the length of the night. Nothing else sets
    # it, and every other producer leaves it False — which is what every reader
    # got before the flag existed. It matters because a surface that prints the
    # duration is otherwise quoting two different quantities under one word: the
    # Tonight page's header says "8.3 h of darkness" (the whole night) while the
    # week table's first row said "5.9 h dark" (what is left of it).
    in_progress: bool = False

    @property
    def duration_minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60.0


@dataclass
class MoonWindow:
    """When the Moon rises/sets *during* tonight's dark window (UTC ISO strings).

    The illuminated fraction and waxing/waning direction say *how bright* the Moon
    is and roughly *which half* of the night it disturbs; this pins the concrete
    time. ``set_utc`` is a setting crossing inside the dark window (the sky clears
    after it), ``rise_utc`` a rising crossing (the sky is clean before it). When
    the Moon never crosses the horizon during the darkness, exactly one of
    ``up_all_night`` / ``down_all_night`` is true and both times are ``None``.
    """

    rise_utc: str | None
    set_utc: str | None
    up_all_night: bool
    down_all_night: bool


@dataclass
class Observability:
    """How observable one target is over a given dark window."""

    max_altitude_deg: float
    transit_utc: datetime | None
    minutes_above_min_alt: float
    moon_separation_deg: float
    score: float  # 0..100, higher = better tonight
    # Share (0..1) of the target's *usable* window during which the Moon is above
    # the horizon — the same overlap that weights the score's Moon penalty. Lets
    # the UI explain *why* a bright-Moon night still ranked a target well (the
    # Moon was down while it was up). ``None`` when the target has no usable
    # window (score 0), so the UI shows no misleading cue.
    moon_up_fraction: float | None = None
    # The clock bounds of the target's usable window tonight — the first and last
    # sampled moment it clears the floor (and any horizon mask). These answer
    # "*when* tonight can I actually shoot this?", which the single transit time
    # can't: a target up for 7 h could clear the floor at 21:00 or not until 01:00.
    # Both ``None`` when the target is never usable. With a horizon mask a window
    # can have gaps; these are the *enclosing* bounds (``minutes_above_min_alt``
    # stays the honest usable total), so the common no-mask case is exact.
    usable_start_utc: datetime | None = None
    usable_end_utc: datetime | None = None


@dataclass
class PlannedTarget:
    """A catalog/library candidate plus its observability, for the API/UI."""

    id: str
    name: str
    ra_deg: float
    dec_deg: float
    type: str
    con: str
    already_targeted: bool
    max_altitude_deg: float
    transit_utc: str | None
    minutes_above_min_alt: float
    moon_separation_deg: float
    score: float
    # Share (0..1) of this target's usable window the Moon is above the horizon
    # (see :attr:`Observability.moon_up_fraction`); ``None`` when the target has
    # no usable window. Old backends omit it, so the UI treats absent as unknown.
    moon_up_fraction: float | None = None
    # Clock bounds (UTC ISO) of the usable window tonight — *when* the target is
    # shootable, complementing the peak ``transit_utc``. Both ``None`` when it's
    # never usable; old backends omit them. See :class:`Observability`.
    usable_start_utc: str | None = None
    usable_end_utc: str | None = None
    # Present only for library targets the user has already shot.
    target_safe: str | None = None
    frames_accepted: int | None = None
    total_exposure_s: float | None = None
    # The user's own integration goal for this target (seconds), when they set
    # one — so the row's readiness hint uses the same goal as every other screen.
    # ``None`` for a catalog row, for a target with no goal set, and on an older
    # backend; the per-object-type default then applies as before.
    goal_s: float | None = None
    # This target's recent productive pace (median kept integration per clear
    # night, seconds), so the row can say how many more clear nights would
    # finish it rather than only that it is "Nearly there". ``None`` for a
    # catalog row, for a target without enough night history, and on an older
    # backend — the row then falls back to the readiness badge as before.
    recent_pace_s: float | None = None
    # How many single-frame field-fulls of sky this target's newest stack
    # covers (see :mod:`webapp.field_fulls`), so the row's readiness hint can
    # scale the per-object-type goal by the panel count. ``None`` for a
    # catalog row, for a target with no stacked picture yet, and on an older
    # backend — the row then falls back to the un-scaled goal (today's
    # behaviour). Purely annotation: it never affects scoring or ranking.
    field_fulls: float | None = None
    # The measured counterpart (:attr:`LibraryTarget.depth_fulls`, the newest
    # run's ``n_frames_used ÷ coverage_median_depth``), so the row's readiness
    # hint scales the goal by what a *typical part* holds rather than by the
    # area ratio — a canvas mean that a grown mosaic lifts far above its median
    # pixel. ``None`` wherever ``field_fulls`` is, and on an older run with no
    # median; the hint then keeps ``field_fulls``. Annotation only.
    depth_fulls: float | None = None
    # "Will it fit in one Seestar frame?" — major-axis size (arcmin) and the
    # verdict derived from it, for any row the bundled catalog has a size for;
    # ``None`` otherwise. **Library rows carry it too**, since the verdict is
    # about the *object* and not about how far along the owner is: dropping it
    # on an already-shot row meant the badge disappeared the moment they started
    # shooting, which is before every session but the first. The one stand-down
    # is a target whose picture is *already* a mosaic
    # (:attr:`LibraryTarget.canvas_is_mosaic`), which has answered this question
    # and would be quoted the whole grid's cost from scratch. Computed here, for
    # both kinds of row, from one ``field`` — see :mod:`seestack.framing`.
    size_arcmin: float | None = None
    framing: FramingHint | None = None
    # "How big a mosaic?" — the panel grid this object's span needs, so the row
    # answers the question the framing hint provokes ("shoot it in mosaic mode"
    # → *how big a mosaic?*) while the user is still choosing what to point at.
    # ``None`` when it fits one frame or has no vetted size.
    mosaic: MosaicPlan | None = None
    # The name of the mosaic of this same object the owner already has
    # (:attr:`LibraryTarget.mosaic_companion`), carried beside the framing
    # verdict so "Needs 3×3 mosaic" on a single field can say *you have one —
    # keep adding to it* rather than prescribe a session he has already shot.
    # ``None`` on catalog rows, on a mosaic's own row and when there is none.
    mosaic_companion: str | None = None
    # "How hard is this target for a Seestar?" — easy/moderate/challenging, so a
    # beginner sees the difficulty *while choosing* what to point at, not only
    # after they've shot it. Carried for **both** kinds of row — a library row's
    # comes off :attr:`LibraryTarget.difficulty`, because the same object must
    # not lose its verdict the moment the owner starts shooting it, and the
    # readiness hint on that row is judged against the goal this verdict
    # sharpens. ``None`` for an un-vetted object.
    # See :func:`seestack.target_difficulty.target_difficulty`.
    difficulty: DifficultyHint | None = None
    # "Last time it landed off-centre — nudge about 1.0° south before you start."
    # The framing advice from this target's newest finished picture, repeated
    # here because this is the screen someone is looking at *while pointing the
    # scope*, and the card that says it today is read the morning after.
    # Library rows only, and only when that picture really needs a re-point;
    # ``None`` otherwise and on an older backend. See
    # :func:`seestack.framing.recentre_nudge`.
    recentre_nudge: RecentreNudge | None = None


@dataclass
class NightPlan:
    """The full ranked plan the API returns."""

    generated_utc: str
    observer: dict
    dark_window: dict | None
    moon_illumination: float
    # Whether the Moon is waxing (sets in the evening) or waning (rises after
    # midnight) tonight — the illuminated fraction alone can't tell them apart.
    # ``None`` only when no location/plan could be computed.
    moon_waxing: bool | None
    min_altitude_deg: float
    # When the Moon rises/sets during tonight's dark window (or that it stays up /
    # down all night) — the concrete time to complement the phase. ``None`` only
    # when no dark window could be computed. See :class:`MoonWindow`.
    moon_window: dict | None = None
    # Tonight's Moon as a **subject** rather than as interference — when it is
    # worth pointing at, and what its phase says it will look like. ``None`` when
    # there is no dark window, and on the many nights the Moon never gets usefully
    # high; the UI then shows nothing extra. See :class:`MoonShoot`.
    moon_shoot: dict | None = None
    # True when a non-empty horizon/tree mask shaped the usable windows below, so
    # the UI can explain that low-altitude obstructions were accounted for.
    horizon_active: bool = False
    targets: list[PlannedTarget] = field(default_factory=list)


def _load_catalog_file(path: Path) -> list[CatalogObject]:
    """Parse one bundled catalog JSON file into :class:`CatalogObject` records."""
    with path.open(encoding="utf-8") as fh:
        raw = json.load(fh)
    return [
        CatalogObject(
            id=o["id"], name=o.get("name", ""), ra_deg=float(o["ra_deg"]),
            dec_deg=float(o["dec_deg"]), type=o.get("type", ""), con=o.get("con", ""),
            size_arcmin=(float(o["size_arcmin"]) if o.get("size_arcmin") is not None
                         else None),
            size_minor_arcmin=(float(o["size_minor_arcmin"])
                               if o.get("size_minor_arcmin") is not None else None),
            blurb=o.get("blurb", ""),
            distance_ly=(float(o["distance_ly"]) if o.get("distance_ly") is not None
                         else None),
            nebula_class=str(o.get("nebula_class", "") or ""),
        )
        for o in raw["objects"]
    ]


@lru_cache(maxsize=1)
def load_catalog() -> tuple[CatalogObject, ...]:
    """Load the bundled deep-sky catalogs, concatenated (cached; static files).

    Messier plus a curated set of popular non-Messier NGC/IC targets (see
    ``_CATALOG_FILES``). Ids are de-duplicated across files — the first file to
    define an id wins — so a target can never appear twice in the plan.
    """
    objects: list[CatalogObject] = []
    seen: set[str] = set()
    for fname in _CATALOG_FILES:
        for obj in _load_catalog_file(_DATA_DIR / fname):
            if obj.id in seen:
                continue
            seen.add(obj.id)
            objects.append(obj)
    return tuple(objects)


def _times_grid(start: datetime, end: datetime, step_minutes: float):  # noqa: ANN202
    """A UTC ``Time`` array from ``start`` to ``end`` inclusive at a fixed step.

    The grid never leaves ``[start, end]``: the step count rounds *up* and the
    final stamp is clipped to ``end``, so a window whose length isn't a whole
    number of steps still gets a sample at its very end without sampling past it.
    (Rounding to the nearest step used to put the last stamp up to half a step
    *after* ``end`` — which surfaced as a planner telling you to keep shooting a
    couple of minutes after astronomical dark was over.) A window that *is* an
    exact multiple of the step is unchanged, sample for sample.
    """
    from astropy.time import Time

    total_min = max((end - start).total_seconds() / 60.0, step_minutes)
    # -1e-9: an exact multiple mustn't gain a spurious step to floating-point dust.
    n = int(math.ceil(total_min / step_minutes - 1e-9)) + 1
    stamps = [start + timedelta(minutes=step_minutes * i) for i in range(n)]
    if stamps[-1] > end > stamps[-2]:
        stamps[-1] = end
    return stamps, Time([s.astimezone(timezone.utc).replace(tzinfo=None) for s in stamps],
                        scale="utc")


def _sample_minutes(stamps: list[datetime], step_minutes: float) -> np.ndarray:
    """Minutes of the window each :func:`_times_grid` sample stands for.

    Every sample is worth one whole step except the last, which :func:`_times_grid`
    clips to the window end and which therefore stands for only what is left of a
    step. On a window that is an exact multiple of the step that remainder *is* a
    full step, so the weights are uniform and every total is unchanged.
    """
    weights = np.full(len(stamps), float(step_minutes), dtype=float)
    if len(stamps) >= 2:
        weights[-1] = min((stamps[-1] - stamps[-2]).total_seconds() / 60.0,
                          float(step_minutes))
    return weights


def _sun_altitudes(stamps_time, location):  # noqa: ANN001, ANN202
    from astropy.coordinates import AltAz, get_sun

    sun = get_sun(stamps_time)
    altaz = sun.transform_to(AltAz(obstime=stamps_time, location=location))
    return np.asarray(altaz.alt.deg, dtype=float)


def _widest_true_run(mask) -> tuple[int | None, int | None]:  # noqa: ANN001
    """Inclusive index bounds of the widest contiguous run of ``True`` in ``mask``,
    or ``(None, None)`` when there is none.

    Lifted verbatim out of :func:`_dark_window_after_noon` when
    :func:`moon_shoot_tonight` needed the same scan over a different mask — one
    definition rather than two that can drift. The ``>=`` tie-break is part of
    that behaviour and is kept deliberately: two runs of equal length resolve to
    the **later** one, which is what the dark-window scan has always done.
    """
    best_lo = best_hi = None
    best_len = 0
    i = 0
    n = len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j + 1 < n and mask[j + 1]:
                j += 1
            if (j - i) >= best_len:
                best_len, best_lo, best_hi = (j - i), i, j
            i = j + 1
        else:
            i += 1
    return best_lo, best_hi


def _dark_window_after_noon(location, t_noon: datetime) -> DarkWindow | None:  # noqa: ANN001
    """Widest astronomical-dark span in the 24 h *after* ``t_noon`` (a local noon).

    Scans local-noon → next local-noon so the night sits contiguously in the
    middle (never split across the array ends), then takes the widest contiguous
    span below the deepest reachable Sun-altitude threshold. Returns ``None`` when
    the Sun never drops far enough (high-summer/polar day).
    """
    stamps, times = _times_grid(t_noon, t_noon + timedelta(hours=24), 4.0)
    sun_alt = _sun_altitudes(times, location)

    for threshold in _DARK_THRESHOLDS:
        below = sun_alt < threshold
        if not below.any():
            continue
        best_lo, best_hi = _widest_true_run(below)
        if best_lo is None:
            continue
        return DarkWindow(start=stamps[best_lo].astimezone(timezone.utc),
                          end=stamps[best_hi].astimezone(timezone.utc),
                          sun_alt_threshold_deg=threshold)
    return None  # Sun never sets tonight.


_NOON_STEP_MIN = 15


def _local_noon_near(location, ref: datetime) -> datetime:  # noqa: ANN001
    """The local solar noon nearest ``ref``, as a stamp on fixed UTC quarter-hours.

    Starts from the nearest *mean* local noon (``12:00 - lon/15`` h UTC) and takes
    the highest Sun in the hour either side of it, which always holds the true
    noon (the equation of time never exceeds ~17 minutes). Two properties matter:

    - **The stamp never depends on ``ref``'s own phase.** :func:`_dark_window_after_noon`
      hangs the night's 4-minute grid off this stamp; the old search ran from
      ``ref - 12 h`` in quarter-hour steps, so the night's edges moved by up to a
      step with the instant it was asked at — Tonight (asked at "now") and Plan my
      week (asked at local noon) printed two different ends of one dark window,
      one card above the other.
    - **It is defined at local midnight.** A ``ref ± 12 h`` argmax there has both
      noons just outside its ends and returned whichever clipped edge was higher.
    """
    lon = ((float(location.lon.to_value("deg")) + 180.0) % 360.0) - 180.0
    d = ref.astimezone(timezone.utc).date()
    mean = datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc) - timedelta(
        hours=lon / 15.0)
    mean = min((mean + timedelta(days=k) for k in (-1, 0, 1)),
               key=lambda m: abs((m - ref).total_seconds()))
    lo = mean - timedelta(hours=1)
    lo = lo.replace(second=0, microsecond=0) - timedelta(minutes=lo.minute % _NOON_STEP_MIN)
    stamps, times = _times_grid(lo, lo + timedelta(hours=2, minutes=_NOON_STEP_MIN),
                                float(_NOON_STEP_MIN))
    return stamps[int(np.argmax(_sun_altitudes(times, location)))]


def _find_dark_window(observer: Observer, when_utc: datetime) -> DarkWindow | None:
    """Astronomical dark window that ``when_utc`` sits in, or the next one after it.

    Anchors on the local solar noon nearest ``when_utc`` and scans the darkness
    that *follows* that noon. But if ``when_utc`` falls before that noon — i.e. the
    caller is in the small hours or pre-dawn — they may still be *inside* the
    previous night's darkness (the one that began the evening before). In that case
    return that ongoing window rather than skipping ahead to tomorrow night, so a
    post-midnight user is told about the darkness they can still use *right now*.
    """
    _configure_iers_offline()
    location = observer.earth_location()

    ref = when_utc.astimezone(timezone.utc)
    t_noon = _local_noon_near(location, ref)

    # When the reference is before the nearest noon (small hours / pre-dawn), the
    # user may still be inside the *previous* night's darkness; prefer that ongoing
    # window if ``when_utc`` hasn't passed its end yet. That day's noon is searched
    # for in its own right rather than taken as ``t_noon - 24 h``: solar noon
    # drifts by up to half a minute a day, so the two can sit a quarter-hour apart
    # and the night would again depend on which side of noon it was asked from.
    if ref < t_noon:
        prev = _dark_window_after_noon(
            location, _local_noon_near(location, t_noon - timedelta(hours=24)))
        if prev is not None and ref < prev.end:
            return prev

    return _dark_window_after_noon(location, t_noon)


def moon_illumination(when_utc: datetime) -> float:
    """Illuminated fraction of the Moon's disk (0..1) at ``when_utc``.

    Geometric phase from the Sun–Moon elongation; location-independent to the
    precision we need, so no observer is required.
    """
    _configure_iers_offline()
    from astropy.coordinates import get_body, get_sun
    from astropy.time import Time

    t = Time(when_utc.astimezone(timezone.utc).replace(tzinfo=None), scale="utc")
    sun = get_sun(t)
    moon = get_body("moon", t)
    elong = sun.separation(moon).radian
    # Illuminated fraction = (1 + cos(phase_angle)) / 2; phase angle ≈ π − elong
    # for the Sun ≫ Moon distance ratio (adequate for a "how bright is it" cue).
    return float((1.0 + np.cos(np.pi - elong)) / 2.0)


def moon_is_waxing(when_utc: datetime) -> bool:
    """True if the Moon is waxing (growing) at ``when_utc``, else waning.

    The illuminated *fraction* alone can't tell a waxing from a waning Moon, but
    for planning it matters *when* the Moon is up: a **waxing** Moon leads the Sun
    across the sky and sets in the evening (so early-night targets are safe),
    while a **waning** Moon trails the Sun and rises after midnight (so late-night
    targets suffer). The two are distinguished by the Moon's ecliptic longitude
    relative to the Sun's: ``0 < (λ_moon − λ_sun) mod 360 < 180`` is waxing
    (new → full), the rest is waning (full → new). Offline and
    location-independent, like :func:`moon_illumination`.
    """
    _configure_iers_offline()
    from astropy.coordinates import GeocentricTrueEcliptic, get_body, get_sun
    from astropy.time import Time

    t = Time(when_utc.astimezone(timezone.utc).replace(tzinfo=None), scale="utc")
    ecl = GeocentricTrueEcliptic(equinox=t)
    sun_lon = float(get_sun(t).transform_to(ecl).lon.deg)
    moon_lon = float(get_body("moon", t).transform_to(ecl).lon.deg)
    return 0.0 < (moon_lon - sun_lon) % 360.0 < 180.0


def _moon_altitudes(stamps_time, location):  # noqa: ANN001, ANN202
    """Topocentric Moon altitude (deg) at each sampled time, for this observer."""
    from astropy.coordinates import AltAz, get_body

    moon = get_body("moon", stamps_time, location)
    altaz = moon.transform_to(AltAz(obstime=stamps_time, location=location))
    return np.asarray(altaz.alt.deg, dtype=float)


def _interp_crossing_iso(t0: datetime, t1: datetime, a0: float, a1: float) -> str:
    """UTC ISO string of the horizon crossing linearly interpolated between two
    samples (altitudes ``a0``→``a1`` straddling 0°), rounded to the nearest minute."""
    frac = 0.0 if a1 == a0 else float(np.clip(-a0 / (a1 - a0), 0.0, 1.0))
    cross = t0 + (t1 - t0) * frac
    cross = cross.astimezone(timezone.utc)
    # Round to the nearest whole minute — a "~23:40" cue needs no more precision.
    cross = (cross + timedelta(seconds=30)).replace(second=0, microsecond=0)
    return cross.isoformat()


def moon_window(observer: Observer, window: DarkWindow) -> MoonWindow:
    """Moon rise/set crossings *inside* tonight's dark window (see :class:`MoonWindow`).

    Samples the topocentric Moon altitude across the dark window on a 5-minute
    grid and reports the first setting and first rising crossing of the horizon
    (altitude 0°) within it. If the Moon stays above (or below) the horizon for
    the whole window it reports ``up_all_night`` (``down_all_night``) instead and
    leaves both times ``None`` — so the UI shows no misleading time. Offline and
    deterministic, like the rest of the planner.
    """
    _configure_iers_offline()
    location = observer.earth_location()
    stamps, times = _times_grid(window.start, window.end, 5.0)
    alt = _moon_altitudes(times, location)
    above = alt >= 0.0

    rise_utc: str | None = None
    set_utc: str | None = None
    for i in range(len(alt) - 1):
        a0, a1 = float(alt[i]), float(alt[i + 1])
        if a0 < 0.0 <= a1 and rise_utc is None:  # rising through the horizon
            rise_utc = _interp_crossing_iso(stamps[i], stamps[i + 1], a0, a1)
        elif a0 >= 0.0 > a1 and set_utc is None:  # setting through the horizon
            set_utc = _interp_crossing_iso(stamps[i], stamps[i + 1], a0, a1)

    up_all = bool(above.all())
    down_all = bool((~above).all())
    return MoonWindow(rise_utc=rise_utc, set_utc=set_utc,
                      up_all_night=up_all, down_all_night=down_all)


# How high the Moon has to get before it is worth pointing at. Low down you are
# looking through several atmospheres of turbulence, which smears exactly the
# fine crater detail a lunar session is for — the same reason the planner keeps a
# ``min_altitude_deg`` floor for deep-sky targets. 20° is the ordinary amateur
# rule of thumb, and is deliberately *not* a setting: this is a beginner cue, not
# a knob. Measured consequence, recorded rather than hidden: a **summer** full
# Moon from northern Europe peaks near **10°** (2026-05-31 and 2026-06-29 from
# 51.5°N), so it gets no session at all — which is the right answer, a 10° Moon
# being a shimmering mess. A summer *crescent* still qualifies (2026-06-20
# peaks at 27°).
MOON_SHOOT_MIN_ALT_DEG = 20.0
# …and for how long, before the app calls it a session. A five-minute graze past
# the floor is not something to plan an evening around, and "up 16:31–16:51"
# reads as a bug rather than a plan.
MOON_SHOOT_MIN_MINUTES = 30.0


@dataclass
class MoonShoot:
    """"Is tonight a good night to shoot the **Moon itself**?"

    Everything else in this module treats the Moon as *interference* — how much it
    will wash out a faint target (:class:`MoonInterference`, :func:`moon_window`,
    the score's Moon penalty). But the owner shoots the Moon too (the whole
    :mod:`seestack.video` lucky-stacking workflow and the Moon & Sun page exist
    for it), and nothing in the app ever planned such a session: you had to open
    something else to learn when the Moon was up and whether it would look good.

    The two facts a beginner needs are **when** and **what it will look like**,
    and both come off numbers the planner already has:

    * *When* — the widest stretch tonight where the Moon is above
      :data:`MOON_SHOOT_MIN_ALT_DEG` and the Sun is below the horizon.
    * *What it will look like* — from the phase. This is the one genuinely
      counter-intuitive fact about lunar imaging, and it runs opposite to a
      beginner's instinct: a **full** Moon is the *worst* night for surface
      detail, because the Sun is then almost directly behind the observer and
      nothing casts a shadow. Craters and mountains show at their most dramatic
      along the **terminator**, the line between the lit and unlit halves — i.e.
      at a crescent, quarter or gibbous phase.

    Deliberately no *libration*, no true terminator longitude and no
    sub-solar-point arithmetic: that is the pro edge, and "phase decides whether
    there are shadows" is the whole of the useful idea.
    """

    #: Illuminated fraction of the Moon's disk tonight (0..1).
    illumination: float
    #: Waxing (an evening Moon) vs waning (a small-hours one); ``None`` if unknown.
    waxing: bool | None
    #: Coarse verdict: "great" | "good" | "flat" | "thin". See
    #: :func:`_moon_shoot_verdict`.
    level: str
    #: One plain-language sentence about what tonight's Moon will *look* like.
    #: Deliberately carries no clock times — those render in the viewer's own
    #: zone, so the UI composes them from the two stamps below.
    text: str
    #: When the shooting window starts/ends tonight (UTC ISO). Both always
    #: present: a night with no usable window is ``None`` overall, never a
    #: :class:`MoonShoot` with nothing in it.
    start_utc: str
    end_utc: str
    #: Highest the Moon gets inside that window (deg) — the "and it gets nicely
    #: high" half of the answer, which the times alone cannot give.
    peak_altitude_deg: float


def _moon_shoot_verdict(illum: float, waxing: bool | None) -> tuple[str, str]:
    """Coarse level + a plain-language sentence for tonight's Moon *as a subject*.

    Pure, so the wording is unit-testable without an ephemeris. The bands are
    about shadows, not about brightness:

    * ``"flat"`` (≥ 97 % lit) — full, or as good as. Sunlight comes from behind
      the observer, so almost nothing casts a shadow.
    * ``"good"`` (85–97 %) — nearly full; shadow is down to a strip along one
      limb, so most of the face reads flat.
    * ``"great"`` (15–85 %) — crescent through quarter to gibbous, where the
      terminator crosses the visible face and the relief is at its strongest.
    * ``"thin"`` (< 15 %) — a sliver. Pretty, but there is very little of it lit,
      and it hugs the Sun.
    """
    pct = round(illum * 100)
    if illum >= 0.97:
        return "flat", (
            f"Tonight's Moon is essentially full ({pct}% lit). Sunlight is coming "
            "from almost directly behind you, so nothing on the surface casts a "
            "shadow and the face looks bright and flat. Still a lovely bright "
            "thing to photograph — but for craters and mountains, a few nights "
            "either side of full shows far more.")
    if illum >= 0.85:
        return "good", (
            f"Tonight's Moon is {pct}% lit — nearly full. The shadows are down to "
            "a thin strip along one edge, so most of the face reads flat. Worth "
            "shooting, and it keeps getting better as the Moon thins out over the "
            "following nights.")
    if illum >= 0.15:
        return "great", (
            f"Tonight's Moon is {pct}% lit, so sunlight is striking it at a low "
            "angle along the line between its lit and unlit halves. That line is "
            "where craters and mountains throw long shadows — it is the best "
            "surface detail you will get. Aim there rather than at the bright "
            "middle.")
    return "thin", (
        f"Tonight's Moon is a thin sliver ({pct}% lit) — a pretty shot, but there "
        "is very little of it lit and it stays close to the Sun. Around first or "
        "last quarter it shows far more crater detail.")


def moon_shoot_tonight(
    observer: Observer, window: DarkWindow, *,
    illumination: float, waxing: bool | None,
) -> MoonShoot | None:
    """Tonight's Moon *as a subject*, or ``None`` when there is nothing to offer.

    ``illumination`` and ``waxing`` are passed in rather than re-derived, because
    :func:`plan_tonight` has already computed both — this must not become a second
    Moon-ephemeris path alongside :func:`moon_illumination` and
    :func:`moon_window`.

    The span scanned is tonight's dark window widened by six hours at each end,
    which comfortably covers sunset to sunrise (astronomical dark begins well over
    an hour after the Sun goes down). Inside it the Moon is shootable while it is
    above :data:`MOON_SHOOT_MIN_ALT_DEG` *and* the Sun is below the horizon; the
    widest such stretch is the answer. Sampled on a **15-minute** grid, which is
    all the precision an "up 19:40–23:10" cue deserves and is the step this pass
    was measured at: it returns bit-identical windows to a 10-minute grid on all
    four fixture nights while costing ~120 ms instead of ~167 ms of the Tonight
    endpoint's ~650 ms (measured on this repo's venv).

    ``None`` — say nothing at all — when the Moon never clears the floor during
    the night, or does so for less than :data:`MOON_SHOOT_MIN_MINUTES`. Both are
    ordinary: the Moon is not usefully up on a good share of every month's nights.
    """
    _configure_iers_offline()
    location = observer.earth_location()
    stamps, times = _times_grid(
        window.start - timedelta(hours=6), window.end + timedelta(hours=6), 15.0)
    moon_alt = _moon_altitudes(times, location)
    sun_alt = _sun_altitudes(times, location)
    usable = (moon_alt >= MOON_SHOOT_MIN_ALT_DEG) & (sun_alt < 0.0)

    lo, hi = _widest_true_run(usable)
    if lo is None or hi is None:
        return None
    start = stamps[lo].astimezone(timezone.utc)
    end = stamps[hi].astimezone(timezone.utc)
    if (end - start).total_seconds() / 60.0 < MOON_SHOOT_MIN_MINUTES:
        return None

    level, text = _moon_shoot_verdict(illumination, waxing)
    return MoonShoot(
        illumination=round(float(illumination), 3),
        waxing=waxing,
        level=level,
        text=text,
        start_utc=start.isoformat(),
        end_utc=end.isoformat(),
        peak_altitude_deg=round(float(moon_alt[lo:hi + 1].max()), 1),
    )


@dataclass
class MoonInterference:
    """A plain-language "is the Moon going to wash this out tonight?" readout for
    one target, evaluated at the darkest moment of tonight's dark window.

    The single biggest avoidable reason a beginner's faint-nebula night comes out
    disappointing is a bright Moon nearby flooding the sky background — and a
    non-expert has no intuition for it. This turns the ephemeris into one honest
    verdict + sentence. Offline and deterministic (see :func:`moon_interference`)."""

    # Illuminated fraction of the Moon's disk (0..1) tonight.
    illumination: float
    # Waxing (evening Moon, sets before midnight) vs waning (rises after midnight).
    waxing: bool
    # A friendly phase name ("Full Moon", "waxing crescent", …).
    phase_name: str
    # Topocentric Moon altitude at the darkest moment (deg); < 0 = below the
    # horizon, so it can't affect the shot however bright it is.
    moon_altitude_deg: float
    # Angular separation between the Moon and this target at that moment (deg).
    separation_deg: float
    # Coarse verdict: "good" (Moon down / thin / far) | "ok" | "poor" (bright & near).
    level: str
    # One plain-language sentence for the card.
    text: str
    # The darkest moment used for the readout (UTC ISO), so the UI can caption it.
    at_utc: str


def _moon_phase_name(illum: float, waxing: bool) -> str:
    """A friendly Moon-phase name from the illuminated fraction + waxing sense."""
    if illum < 0.02:
        return "New Moon"
    if illum > 0.98:
        return "Full Moon"
    if illum < 0.45:
        return "waxing crescent" if waxing else "waning crescent"
    if illum <= 0.55:
        return "first quarter" if waxing else "last quarter"
    return "waxing gibbous" if waxing else "waning gibbous"


def _moon_verdict(illum: float, moon_alt_deg: float, sep_deg: float) -> tuple[str, str]:
    """Blend illumination, Moon altitude and target separation into a coarse level
    + a plain-language sentence. Pure so it's unit-testable on its own."""
    pct = round(illum * 100)
    sep = round(sep_deg)
    if moon_alt_deg < 0:
        return "good", ("The Moon is below the horizon during tonight's dark hours, "
                        "so it won't wash out your shot.")
    if illum < 0.25:
        return "good", (f"Only a thin crescent Moon ({pct}% lit) is up tonight — it "
                        "adds very little skyglow.")
    if sep_deg >= 90:
        return "ok", (f"A {pct}%-lit Moon is up, but it's well away from this target "
                      f"(~{sep}° off), so it should be manageable.")
    if illum < 0.65:
        return "ok", (f"A {pct}%-lit Moon sits ~{sep}° from this target — you'll lose "
                      "some of the faintest detail, but bright targets are fine.")
    return "poor", (f"A bright {pct}%-lit Moon is only ~{sep}° from this target — faint "
                    "nebulae will wash out tonight. A bright galaxy, star cluster or "
                    "double star would show much better.")


def _moon_geometry_many(observer: Observer, ra_deg: float, dec_deg: float,
                        ats: Sequence[datetime]) -> list[tuple[float, float, float]]:
    """:func:`_moon_geometry` for a whole list of instants, in one ephemeris pass.

    Same three numbers, same order, one entry per element of ``ats`` — but
    astropy is evaluated **once** over a time array instead of once per instant,
    which is what makes a per-night readout affordable on a page that lists ten
    or thirty nights. Measured on this repo's venv at 30 instants: **0.74 s
    one-at-a-time versus 0.075 s batched**, and bit-for-bit the same floats (a
    60-sample comparison pins that, and :func:`_moon_geometry` delegates here so
    there is only ever one implementation to be right).

    Every ``at`` must already be timezone-aware; they are normalised to UTC here
    exactly as :func:`moon_illumination` does. An empty list is an empty result
    and touches no ephemeris at all."""
    if not ats:
        return []
    _configure_iers_offline()
    from astropy import units as u
    from astropy.coordinates import AltAz, SkyCoord, get_body, get_sun
    from astropy.time import Time

    t = Time([a.astimezone(timezone.utc).replace(tzinfo=None) for a in ats],
             scale="utc")
    # Illumination, geocentric and location-independent — the same geometric
    # phase :func:`moon_illumination` computes, vectorised over ``t``.
    sun = get_sun(t)
    elong = sun.separation(get_body("moon", t)).radian
    illum = (1.0 + np.cos(np.pi - elong)) / 2.0
    location = observer.earth_location()
    moon = get_body("moon", t, location)
    alt = moon.transform_to(AltAz(obstime=t, location=location)).alt.deg
    # Transform the Moon into the target's ICRS frame before measuring separation,
    # so astropy doesn't warn about a direction-dependent transform (as the batch
    # observability path does).
    target = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg, frame="icrs")
    sep = target.separation(moon.icrs).deg
    return [
        (float(i), float(a), float(s))
        for i, a, s in zip(np.atleast_1d(illum), np.atleast_1d(alt),
                           np.atleast_1d(sep), strict=True)
    ]


def _moon_geometry(observer: Observer, ra_deg: float, dec_deg: float,
                   at: datetime) -> tuple[float, float, float]:
    """``(illuminated fraction, Moon altitude °, target separation °)`` at ``at``.

    The one place the Moon's position is turned into the three numbers every
    verdict is built from, so the forward-looking "tonight" readout and the
    backward-looking "was the Moon washing this out?" note can never disagree
    about the same instant. ``at`` must already be timezone-aware UTC."""
    return _moon_geometry_many(observer, ra_deg, dec_deg, [at])[0]


@dataclass(frozen=True)
class SessionMoon:
    """"Was the Moon washing this out?" — a *retrospective* moonlight verdict.

    The planner already warns about the Moon **before** a night. Nothing told the
    beginner afterwards, so someone who shot a faint nebula under a full Moon saw
    a flat, low-contrast picture and concluded their gear or their editing was at
    fault. The real cause was the sky, and the fix — "shoot it again on a
    dark-Moon night" — is something the app knows and never said.

    Deliberately quiet: ``text`` is a finished sentence **only** when the Moon
    genuinely hurt this session (bright, up, and close). On a good or merely
    passable night it is ``None`` and the surface hides itself, so this can never
    become a nag. Never phrased as the user's fault."""

    # Illuminated fraction of the Moon's disk (0..1) at the session's midpoint.
    illumination: float
    # Topocentric Moon altitude then (deg); < 0 = below the horizon, so it can't
    # have affected the shot however bright it was.
    moon_altitude_deg: float
    # Angular separation between the Moon and the target then (deg).
    separation_deg: float
    # Coarse verdict, from the same table the forward-looking readout uses:
    # "good" | "ok" | "poor".
    level: str
    # The plain-language sentence, or None on anything but a "poor" night.
    text: str | None
    # The instant the readout describes (UTC ISO) — the session's midpoint.
    at_utc: str


def session_moon(observer: Observer, ra_deg: float, dec_deg: float,
                 start_utc: datetime, end_utc: datetime | None = None) -> SessionMoon:
    """How much the Moon washed out a session that has already been shot.

    Evaluated at the session's **midpoint** (``end_utc`` defaults to
    ``start_utc``, i.e. a single instant). A Seestar session runs for hours and
    the Moon moves ~0.5°/hour plus the sky's rotation, so no single sample is the
    whole truth — the midpoint is the honest one-number summary, and the verdict
    bands are coarse enough (bright/up/within 90°) that a couple of degrees never
    flips them.

    Pure apart from the ephemeris, offline, and deterministic, like the rest of
    the planner. Reuses :func:`_moon_verdict` so the retrospective note and
    tonight's warning grade the same sky the same way."""
    return session_moons(observer, ra_deg, dec_deg, [(start_utc, end_utc)])[0]


def session_moons(
    observer: Observer, ra_deg: float, dec_deg: float,
    sessions: Sequence[tuple[datetime, datetime | None]],
) -> list[SessionMoon]:
    """:func:`session_moon` for a list of ``(start, end)`` sessions at once.

    One :class:`SessionMoon` per session, in the order given, with the whole list
    costing **one** ephemeris pass (:func:`_moon_geometry_many`) rather than one
    per session. That is what makes "which of my ten nights did the Moon hurt?"
    affordable on a page that lists every night a target was shot over: at 30
    nights it is 0.075 s here against 0.74 s calling :func:`session_moon` in a
    loop, for bit-identical numbers.

    ``session_moon`` is a one-element call into this, so a single night and a
    whole table are graded by the same code and can never disagree. An empty
    ``sessions`` returns ``[]`` without touching the ephemeris."""
    if not sessions:
        return []
    mids: list[datetime] = []
    for start_utc, end_utc in sessions:
        start = start_utc.astimezone(timezone.utc)
        end = (end_utc or start_utc).astimezone(timezone.utc)
        if end < start:
            start, end = end, start
        mids.append(start + (end - start) / 2)

    out: list[SessionMoon] = []
    geometry = _moon_geometry_many(observer, ra_deg, dec_deg, mids)
    for at, (illum, moon_alt, sep) in zip(mids, geometry, strict=True):
        level, _ = _moon_verdict(illum, moon_alt, sep)
        out.append(SessionMoon(
            illumination=round(illum, 3),
            moon_altitude_deg=round(moon_alt, 1),
            separation_deg=round(sep, 1),
            level=level,
            text=_session_moon_text(illum, sep) if level == "poor" else None,
            at_utc=at.isoformat(),
        ))
    return out


def _session_moon_text(illum: float, sep_deg: float) -> str:
    """The one sentence a Moon-hit session earns. Reassurance, not a verdict on
    the user: it names the cause, says it wasn't their setup, and points at the
    thing they can actually do about it."""
    return (
        f"A bright {round(illum * 100)}%-lit Moon was only ~{round(sep_deg)}° from "
        "this target while you were shooting, so the sky background is brighter and "
        "faint detail is harder to pull out. That's the sky, not your setup — the "
        "same target on a dark-Moon night will come out cleaner."
    )


def moon_interference(observer: Observer, ra_deg: float, dec_deg: float,
                      when_utc: datetime) -> MoonInterference:
    """How much the Moon will interfere with imaging ``(ra_deg, dec_deg)`` tonight.

    Evaluated at the **darkest moment of tonight's dark window** (the solar
    midnight after ``when_utc``, or the ongoing window if the caller is already in
    the small hours) — so the reading reflects the sky the user will actually shoot
    in, not the Moon's daytime position when the page happens to load. Falls back to
    ``when_utc`` itself when no dark window can be found (e.g. polar day). Offline
    and deterministic, like the rest of the planner."""
    window = _find_dark_window(observer, when_utc)
    at = (window.start + (window.end - window.start) / 2) if window is not None else when_utc
    at = at.astimezone(timezone.utc)

    illum, moon_alt, sep = _moon_geometry(observer, ra_deg, dec_deg, at)
    waxing = moon_is_waxing(at)

    level, text = _moon_verdict(illum, moon_alt, sep)
    return MoonInterference(
        illumination=round(illum, 3),
        waxing=waxing,
        phase_name=_moon_phase_name(illum, waxing),
        moon_altitude_deg=round(moon_alt, 1),
        separation_deg=round(sep, 1),
        level=level,
        text=text,
        at_utc=at.isoformat(),
    )


def _score(max_alt: float, minutes_above: float, dark_minutes: float,
           moon_sep: float, moon_illum: float, min_alt: float,
           moon_up_fraction: float = 1.0) -> float:
    """Blend altitude, usable-window fraction and a Moon penalty into 0..100.

    * Altitude: rewards a high transit (capped at 70° — above that adds nothing
      meaningful for a small scope).
    * Window: fraction of tonight's darkness the target clears ``min_alt``.
    * Moon: a bright Moon close to the target subtracts up to 40%; a faint or
      far Moon barely matters. ``moon_up_fraction`` is the share of the target's
      *usable* window during which the Moon is actually above the horizon — the
      penalty is scaled by it, so a bright Moon that has already set (or hasn't
      yet risen) while the target is observable does **not** dock the score. It
      defaults to 1.0 (Moon up throughout), which reproduces the old behaviour.
    """
    if minutes_above <= 0 or dark_minutes <= 0:
        return 0.0
    alt_cap = 70.0  # above this a small scope gains nothing meaningful
    if max_alt <= min_alt:
        alt_component = 0.0
    elif min_alt >= alt_cap:
        # The usable floor is already at/above the "good enough" altitude, so any
        # target that clears it is as high as scoring cares about (and the
        # ``alt_cap - min_alt`` denominator below would be zero/negative).
        alt_component = 1.0
    else:
        alt_component = float(np.clip((max_alt - min_alt) / (alt_cap - min_alt), 0.0, 1.0))
    window_component = float(np.clip(minutes_above / dark_minutes, 0.0, 1.0))
    base = 0.5 * alt_component + 0.5 * window_component
    return round(100.0 * base * (1.0 - moon_penalty(moon_sep, moon_illum,
                                              moon_up_fraction)), 1)


def moon_penalty(moon_sep_deg: float, moon_illum: float,
                 moon_up_fraction: float = 1.0) -> float:
    """0..0.4 "how much does the Moon spoil this target tonight?" factor.

    A bright Moon close to the target subtracts up to 40%; a faint or far one
    barely matters. ``moon_up_fraction`` is the share of the target's usable
    window during which the Moon is actually above the horizon, so a bright Moon
    that has already set (or hasn't yet risen) doesn't dock the score.

    Public and single-definition on purpose: both the whole-night plan score and
    the "point here right now" ranking apply the *same* penalty, so the two
    surfaces can never disagree about whether the Moon is in the way.
    """
    proximity = float(np.clip((60.0 - moon_sep_deg) / 60.0, 0.0, 1.0))
    return (0.4 * float(np.clip(moon_illum, 0.0, 1.0)) * proximity
            * float(np.clip(moon_up_fraction, 0.0, 1.0)))


def _observability_batch(ras_deg, decs_deg, observer: Observer, window: DarkWindow,
                         min_alt_deg: float, moon_illum: float,
                         horizon: HorizonProfile | None = None):  # noqa: ANN001, ANN202
    """Vectorised observability for many targets over one dark window.

    Returns a list of :class:`Observability`, one per input coordinate. When a
    non-empty ``horizon`` is given, a target only counts as *usable* at a moment
    when it clears **both** the numeric ``min_alt_deg`` floor and the obstruction
    altitude at its current azimuth — so a target hidden behind trees/buildings
    for part (or all) of the night has its usable window (and score) reduced.
    """
    from astropy import units as u
    from astropy.coordinates import AltAz, SkyCoord, get_body

    location = observer.earth_location()
    stamps, times = _times_grid(window.start, window.end, 5.0)
    # Minutes each sample stands for — a whole step except the last, which the
    # grid clips to the window end, so "how long is it usable?" can't credit time
    # past the end of darkness.
    sample_min = _sample_minutes(stamps, 5.0)
    altaz_frame = AltAz(obstime=times, location=location)

    coords = SkyCoord(ra=np.asarray(ras_deg) * u.deg,
                      dec=np.asarray(decs_deg) * u.deg, frame="icrs")
    # (n_targets, n_times) altitude + azimuth grids.
    altaz = coords[:, None].transform_to(altaz_frame[None, :])
    alt = np.atleast_2d(np.asarray(altaz.alt.deg, dtype=float))
    use_horizon = horizon is not None and not horizon.is_empty()
    az = np.atleast_2d(np.asarray(altaz.az.deg, dtype=float)) if use_horizon else None

    # Moon separation at the darkest moment (mid-window) — one representative sep.
    mid = stamps[len(stamps) // 2]
    from astropy.time import Time
    # Transform the Moon (GCRS) into the targets' ICRS frame before measuring
    # separation, so astropy doesn't warn about a direction-dependent transform.
    moon = get_body("moon", Time(mid.replace(tzinfo=None), scale="utc"), location).icrs
    moon_sep = coords.separation(moon).deg
    moon_sep = np.atleast_1d(np.asarray(moon_sep, dtype=float))

    # Whether the Moon is actually above the horizon at each sampled moment, so a
    # target's Moon penalty can be weighted by how much of *its* usable window the
    # Moon is up for (a bright Moon that has set, or not yet risen, shouldn't dock
    # a target that's only observable while the Moon is down).
    moon_up = _moon_altitudes(times, location) >= 0.0

    out: list[Observability] = []
    dark_minutes = window.duration_minutes
    for i in range(alt.shape[0]):
        row = alt[i]
        imax = int(np.argmax(row))
        max_alt = float(row[imax])
        # Effective usable floor per sample: the numeric min-altitude, raised to
        # the tree/building obstruction at each moment's azimuth when a horizon
        # mask is set. ``max_altitude_deg`` stays the honest physical peak.
        floor = np.maximum(min_alt_deg, horizon.altitude_at(az[i])) if use_horizon else min_alt_deg
        usable = row >= floor
        n_usable = int(np.count_nonzero(usable))
        minutes_above = float(sample_min[usable].sum())
        transit = stamps[imax].astimezone(timezone.utc) if minutes_above > 0 else None
        # Enclosing clock bounds of the usable window (first→last sample above the
        # floor) — "when tonight can I shoot this?". None when never usable.
        usable_idx = np.flatnonzero(usable)
        if usable_idx.size:
            usable_start = stamps[int(usable_idx[0])].astimezone(timezone.utc)
            usable_end = stamps[int(usable_idx[-1])].astimezone(timezone.utc)
        else:
            usable_start = usable_end = None
        sep = float(moon_sep[i])
        # Share of the target's usable samples during which the Moon is up. For
        # scoring, 1.0 (full penalty, as before) when it has no usable window —
        # the score is 0 there anyway, so it can't matter; for the reported field
        # we surface ``None`` in that case so the UI shows no misleading cue.
        moon_up_fraction = (float(np.count_nonzero(usable & moon_up)) / n_usable
                            if n_usable else None)
        score = _score(max_alt, minutes_above, dark_minutes, sep, moon_illum,
                       min_alt_deg, 1.0 if moon_up_fraction is None else moon_up_fraction)
        out.append(Observability(
            max_altitude_deg=round(max_alt, 1),
            transit_utc=transit,
            minutes_above_min_alt=round(minutes_above, 1),
            moon_separation_deg=round(sep, 1),
            score=score,
            moon_up_fraction=(None if moon_up_fraction is None
                              else round(moon_up_fraction, 3)),
            usable_start_utc=usable_start,
            usable_end_utc=usable_end,
        ))
    return out


@dataclass(frozen=True)
class LibraryTarget:
    """A target the user has already shot (annotated onto the plan)."""

    safe: str
    name: str
    ra_deg: float
    dec_deg: float
    frames_accepted: int
    total_exposure_s: float
    # Catalog-resolved classification (best-effort), so an already-targeted row
    # carries the same object type/constellation as the un-targeted catalog rows
    # and the Dashboard "Target progress" card. Empty when unknown.
    object_type: str = ""
    con: str = ""
    # The user's own integration goal for this target (accepted-sub exposure,
    # seconds), or None when they haven't set one and the per-object-type default
    # applies. Carried so the planner's "have I shot enough of this?" row hint
    # answers with the goal the *user* set, exactly as the Target page and the
    # Dashboard overview do — a target the owner deliberately wants 12 h of must
    # not be labelled "try something new" at 7 h just because the type default is
    # 6 h. Purely annotation: it never affects scoring or ranking.
    goal_s: float | None = None
    # This target's recent productive pace — median kept integration per clear
    # night, in seconds — or None when there isn't enough history to call it a
    # pace. Carried for the same reason as ``goal_s``: it turns the planner's
    # vague "Nearly there" into the figure the user is actually choosing on
    # ("~1 more night finishes this"), in the same words the Dashboard and the
    # Target page use. Purely annotation: it never affects scoring or ranking.
    recent_pace_s: float | None = None
    # How many single-frame field-fulls of sky this target's newest stack
    # covers (see :mod:`webapp.field_fulls`). Carried so the planner's row hint
    # can scale the per-object-type goal by the panel count — without it, a
    # four-panel mosaic at 1 h/panel is told "Plenty — try something new" when
    # each panel is a quarter done. ``None`` for a catalog row, for a target
    # with no stacked picture yet, and on an older backend — the row then
    # falls back to the un-scaled goal (today's behaviour). Purely annotation:
    # it never affects scoring or ranking, except beside a ``depth_fulls`` that
    # says the raster is uneven (:func:`_panel_noise_gain`).
    field_fulls: float | None = None
    # The divisor that turns this target's total into what a *typical part* of
    # its picture holds: the newest stacking run's ``n_frames_used ÷
    # coverage_median_depth`` (:func:`webapp.field_fulls.target_depth_fulls`).
    # ``field_fulls`` is an *area* ratio, i.e. a canvas mean, which on an uneven
    # mosaic (a grown raster, a deep field merged with a thin one) sits far
    # above the median pixel. Read only where the canvas spans more than one
    # field (:func:`_panel_depth_fulls`); ``None`` — an older run, a single
    # field — keeps the area ratio, which is what the planner always used.
    depth_fulls: float | None = None
    # "Last time this landed off-centre — nudge a little south before you start."
    # The framing advice from this target's newest finished picture. It exists
    # today only on the card a beginner reads the morning after, by which point
    # the next clear night is a week away and it has been forgotten; the moment
    # it is worth anything is while they are pointing the scope. ``None`` for a
    # target that framed well, has no stacked picture yet, or isn't confidently
    # identified — never a guessed direction. Purely annotation: it never affects
    # scoring or ranking.
    recentre_nudge: RecentreNudge | None = None
    # This target's vetted "how hard is it for a Seestar?" verdict, when the
    # bundled catalog has one. A catalog row has carried this since the badge
    # shipped; an already-shot row did not, so the *same object* lost its verdict
    # the moment the owner started shooting it — and, more than cosmetically, the
    # readiness hint on that row then judged it against the plain per-type goal
    # while every other screen judged it against the sharpened one. ``None`` for
    # an un-vetted object and on an older backend. Purely annotation: it never
    # affects scoring or ranking.
    difficulty: DifficultyHint | None = None
    # The catalogue's angular size for this target's object, so the planner can
    # give an already-shot row the same "will it fit in one Seestar frame?"
    # verdict a *catalog* row of the same object carries — exactly the gap
    # ``difficulty`` above closed, one field over. Without it the badge that
    # says *"Needs 3×3 mosaic"* vanishes the moment the owner shoots one frame
    # of M 42, i.e. before every session after the first, on the one screen
    # they read *while setting the scope's mode*. (The Target page says it, but
    # that card is read the morning after — the same argument
    # ``recentre_nudge`` above is carried for.)
    #
    # The **size** travels, not the verdict: a verdict is a comparison against
    # the owner's own frame field, which :func:`plan_tonight` already holds and
    # already applies to every catalog row. Computing it there, from this, is
    # what makes the two rows one answer by construction rather than by two
    # callers remembering to pass the same field.
    size_arcmin: float | None = None
    size_minor_arcmin: float | None = None
    # Is this target's newest picture *already* a mosaic? A target being shot as
    # a mosaic is not asking "will it fit in one frame?" — it has answered that
    # — and pricing the whole grid from scratch beside a picture that is part of
    # the way through it is the misreading ``mosaicDepthText``'s
    # ``alreadyAMosaic`` clause exists for, which this row has no picture to
    # anchor. So the verdict stands down there, which is the caution the
    # original "library rows carry no framing" comment was written for. The
    # webapp also sets it for a target named a mosaic by the convention, so one
    # that has not been stacked yet is not told to become what it already is.
    canvas_is_mosaic: bool = False
    # The display name of a *separate* mosaic target of the same object, when
    # this one is a single field (:func:`webapp.mosaic_companion.find_mosaic_companion`
    # — the Seestar files mosaic subs under ``<T>_mosaic_sub/``, which the
    # convention keeps as its own ``"<T> (mosaic)"`` target). The framing verdict
    # still stands on this row — the object really is bigger than this field —
    # but the advice it carries changes from "shoot it in mosaic mode" to "keep
    # adding to the mosaic you have", which is what the Target page says too.
    mosaic_companion: str | None = None


def plan_tonight(observer: Observer, when_utc: datetime, *,
                 min_altitude_deg: float = 30.0,
                 library_targets: list[LibraryTarget] | None = None,
                 include_catalog: bool = True,
                 horizon: HorizonProfile | None = None,
                 field: FrameField | None = None) -> NightPlan:
    """Rank tonight's targets for ``observer`` at ``when_utc``.

    Combines the bundled catalog ("not yet targeted") with the user's library
    targets ("already targeted", annotated with what they've captured). A library
    target that matches a catalog object by position is shown once, as the
    already-targeted entry. Returns targets sorted best-first (score desc), then
    highest transit; targets that never clear ``min_altitude_deg`` tonight sort
    to the bottom with score 0.

    When ``horizon`` is a non-empty :class:`HorizonProfile`, a target's usable
    window (and hence its score) is trimmed to the times it is *above* the local
    tree/building obstruction at its azimuth, not merely above ``min_altitude_deg``
    — so an object that transits high but only clears the trees briefly ranks
    below one that sits lower in an open part of the sky. An empty/absent horizon
    keeps the flat-floor behaviour unchanged.
    """
    _configure_iers_offline()
    library_targets = library_targets or []
    window = _find_dark_window(observer, when_utc)
    illum = moon_illumination(when_utc)

    horizon_active = horizon is not None and not horizon.is_empty()
    plan = NightPlan(
        generated_utc=when_utc.astimezone(timezone.utc).isoformat(),
        observer=asdict(observer),
        dark_window=None,
        moon_illumination=round(illum, 3),
        moon_waxing=moon_is_waxing(when_utc),
        min_altitude_deg=min_altitude_deg,
        horizon_active=horizon_active,
    )
    if window is None:
        return plan  # Sun never sets — nothing to plan.
    plan.dark_window = {
        "start_utc": window.start.isoformat(),
        "end_utc": window.end.isoformat(),
        "duration_minutes": round(window.duration_minutes, 1),
        "sun_alt_threshold_deg": window.sun_alt_threshold_deg,
    }
    plan.moon_window = asdict(moon_window(observer, window))
    # …and the other half of the same object: the Moon as something to *shoot*.
    # Fed the illumination and waxing sense already computed above rather than
    # re-deriving them, so this stays one ephemeris path rather than two.
    shoot = moon_shoot_tonight(observer, window,
                               illumination=illum, waxing=plan.moon_waxing)
    plan.moon_shoot = asdict(shoot) if shoot is not None else None

    # Build the candidate list: library targets first, then catalog objects not
    # already covered by a library target (matched within ~0.75° on the sky).
    lib_coords = [(t.ra_deg, t.dec_deg) for t in library_targets
                  if t.ra_deg is not None and t.dec_deg is not None]

    def _covered(ra: float, dec: float) -> bool:
        return any(_angular_sep_deg(ra, dec, lra, ldec) < 0.75 for lra, ldec in lib_coords)

    ras: list[float] = []
    decs: list[float] = []
    meta: list[dict] = []
    for t in library_targets:
        if t.ra_deg is None or t.dec_deg is None:
            continue
        ras.append(t.ra_deg)
        decs.append(t.dec_deg)
        meta.append({"kind": "library", "target": t})
    if include_catalog:
        for obj in load_catalog():
            if _covered(obj.ra_deg, obj.dec_deg):
                continue
            ras.append(obj.ra_deg)
            decs.append(obj.dec_deg)
            meta.append({"kind": "catalog", "obj": obj})

    if not ras:
        return plan

    obs = _observability_batch(ras, decs, observer, window, min_altitude_deg, illum,
                               horizon=horizon)
    for m, o in zip(meta, obs, strict=True):
        if m["kind"] == "library":
            t: LibraryTarget = m["target"]
            plan.targets.append(PlannedTarget(
                id=t.safe, name=t.name, ra_deg=t.ra_deg, dec_deg=t.dec_deg,
                type=t.object_type, con=t.con, already_targeted=True,
                max_altitude_deg=o.max_altitude_deg,
                transit_utc=o.transit_utc.isoformat() if o.transit_utc else None,
                minutes_above_min_alt=o.minutes_above_min_alt,
                moon_separation_deg=o.moon_separation_deg, score=o.score,
                moon_up_fraction=o.moon_up_fraction,
                usable_start_utc=o.usable_start_utc.isoformat() if o.usable_start_utc else None,
                usable_end_utc=o.usable_end_utc.isoformat() if o.usable_end_utc else None,
                target_safe=t.safe, frames_accepted=t.frames_accepted,
                total_exposure_s=round(t.total_exposure_s, 1),
                goal_s=t.goal_s,
                recent_pace_s=t.recent_pace_s,
                field_fulls=t.field_fulls,
                depth_fulls=t.depth_fulls,
                recentre_nudge=t.recentre_nudge,
                difficulty=t.difficulty,
                # The same two calls, with the same ``field``, that the catalog
                # branch below makes — so one object cannot get two verdicts
                # depending on whether the owner has started shooting it.
                size_arcmin=None if t.canvas_is_mosaic else t.size_arcmin,
                framing=(None if t.canvas_is_mosaic
                         else framing_hint(t.size_arcmin, field=field)),
                mosaic=(None if t.canvas_is_mosaic
                        else mosaic_plan(t.size_arcmin, t.size_minor_arcmin,
                                         field=field)),
                mosaic_companion=(None if t.canvas_is_mosaic
                                  else t.mosaic_companion),
            ))
        else:
            obj: CatalogObject = m["obj"]
            plan.targets.append(PlannedTarget(
                id=obj.id, name=obj.name, ra_deg=obj.ra_deg, dec_deg=obj.dec_deg,
                type=obj.type, con=obj.con, already_targeted=False,
                max_altitude_deg=o.max_altitude_deg,
                transit_utc=o.transit_utc.isoformat() if o.transit_utc else None,
                minutes_above_min_alt=o.minutes_above_min_alt,
                moon_separation_deg=o.moon_separation_deg, score=o.score,
                moon_up_fraction=o.moon_up_fraction,
                usable_start_utc=o.usable_start_utc.isoformat() if o.usable_start_utc else None,
                usable_end_utc=o.usable_end_utc.isoformat() if o.usable_end_utc else None,
                size_arcmin=obj.size_arcmin,
                framing=framing_hint(obj.size_arcmin, field=field),
                mosaic=mosaic_plan(obj.size_arcmin, obj.size_minor_arcmin,
                                   field=field),
                difficulty=target_difficulty(obj.id, obj.type),
            ))

    plan.targets.sort(key=lambda p: (-p.score, -p.max_altitude_deg))
    return plan


@dataclass
class NextObservingWindow:
    """When a specific target is next well-placed in a night's dark window (UTC).

    The forward-looking companion to :func:`plan_tonight`: instead of ranking
    *what* to shoot tonight, it answers "when should I next point the scope at
    *this* object?" over the coming nights. Times are UTC; the caller formats
    them for the viewer.
    """

    # Bounds of the night's astronomical-dark window (may be clipped to "now" for
    # the first night so a window already mostly past isn't over-promised).
    dark_start: datetime
    dark_end: datetime
    # When the target actually clears the altitude floor within that darkness —
    # the concrete "shoot between" interval. ``None`` only defensively (a window
    # is only returned when the target is usable, so these are normally set).
    usable_start: datetime | None
    usable_end: datetime | None
    max_altitude_deg: float
    minutes_above_min_alt: float
    moon_illumination: float
    # Share (0..1) of the usable window the Moon is above the horizon, or ``None``
    # when unknown — mirrors :attr:`Observability.moon_up_fraction`.
    moon_up_fraction: float | None
    score: float


def upcoming_dark_windows(
    observer: Observer, start_utc: datetime, nights: int,
) -> list[tuple[str, DarkWindow]]:
    """The next ``nights`` astronomical-dark windows, each labelled with the local
    calendar date of the **evening** it belongs to (``"2026-09-04"``).

    Extracted from :func:`next_observing_windows` so anything that walks the nights
    ahead — one target's next sessions, or the whole library's week — anchors,
    clips and labels them identically. A night with no darkness at all (high summer
    at latitude) is simply absent from the list; the labels are therefore *not*
    guaranteed contiguous, which is the honest answer.

    The scan is anchored at local solar noon on ``start_utc``'s date, so
    :func:`_find_dark_window` (which takes the darkness *following* its reference)
    lands on that calendar night regardless of the observer's longitude — local
    noon in UTC is 12:00 − lon/15 h, east of Greenwich being earlier in UTC. A
    caller in the small hours is *inside* the night that began the previous
    evening, so the anchor moves back a day and one extra night is scanned to keep
    the same forward horizon. A window already entirely past is dropped; one
    partially past is clipped to ``start_utc``, so "tonight" only ever promises
    time still to come.
    """
    _configure_iers_offline()
    start_utc = start_utc.astimezone(timezone.utc)
    d = start_utc.date()
    anchor = datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc) - timedelta(
        hours=observer.lon_deg / 15.0)
    shift = 1 if start_utc < anchor else 0
    anchor -= timedelta(days=shift)

    out: list[tuple[str, DarkWindow]] = []
    for offset in range(max(0, nights) + shift):
        # The anchor *is* local noon of that evening, so its own date is the local
        # calendar date the night is named after ("Thursday night" = Thu evening).
        evening = anchor + timedelta(days=offset)
        window = _find_dark_window(observer, evening)
        if window is None:
            continue  # Sun never sets that night (high summer) — nothing to plan.
        if window.end <= start_utc:
            continue
        if window.start < start_utc:
            window = DarkWindow(start=start_utc, end=window.end,
                                sun_alt_threshold_deg=window.sun_alt_threshold_deg,
                                in_progress=True)
            if window.duration_minutes <= 0:
                continue
        out.append((evening.date().isoformat(), window))
    return out


def next_observing_windows(
    observer: Observer,
    ra_deg: float,
    dec_deg: float,
    *,
    start_utc: datetime,
    min_altitude_deg: float = 30.0,
    horizon: HorizonProfile | None = None,
    nights: int = 14,
    want: int = 3,
    min_usable_minutes: float = 45.0,
) -> list[NextObservingWindow]:
    """The next few nights this target is well-placed in a dark window.

    Walks up to ``nights`` calendar nights forward from ``start_utc`` and, for
    each, finds that night's astronomical-dark window (:func:`_find_dark_window`)
    and how observable the single target is over it (:func:`_observability_batch`).
    A night qualifies when the target clears ``min_altitude_deg`` for at least
    ``min_usable_minutes`` of the darkness. Returns the first ``want`` qualifying
    nights, chronologically (best time to shoot next, and the couple after it when
    the goal needs more than one session).

    Purely offline and read-only, like the rest of the planner. The first night's
    window is clipped to ``start_utc`` so a night already mostly gone isn't
    reported as a fresh opportunity; if a whole night's darkness is already past,
    or the target never rises high enough, that night is simply skipped.
    """
    out: list[NextObservingWindow] = []
    for _label, window in upcoming_dark_windows(observer, start_utc, nights):
        illum = moon_illumination(window.start + (window.end - window.start) / 2)
        o = _observability_batch([ra_deg], [dec_deg], observer, window,
                                 min_altitude_deg, illum, horizon=horizon)[0]
        if o.minutes_above_min_alt < min_usable_minutes:
            continue
        out.append(NextObservingWindow(
            dark_start=window.start,
            dark_end=window.end,
            usable_start=o.usable_start_utc,
            usable_end=o.usable_end_utc,
            max_altitude_deg=o.max_altitude_deg,
            minutes_above_min_alt=o.minutes_above_min_alt,
            moon_illumination=round(illum, 3),
            moon_up_fraction=o.moon_up_fraction,
            score=o.score,
        ))
        if len(out) >= max(1, want):
            break
    return out


#: How many of the library's targets :func:`plan_week` will scan. The per-night
#: work is one vectorised batch over all of them, so the cost is dominated by the
#: number of *nights*, not targets — but the cap keeps a library of hundreds from
#: turning a planning card into a slow request.
WEEK_MAX_TARGETS = 40

#: Nights ahead :func:`plan_week` looks by default — "this week", the horizon a
#: weekend imager actually plans over.
WEEK_NIGHTS = 7

#: Two library targets whose centres are this close are **one patch of sky** to
#: the week planner — the owner's single field of an object and his mosaic of it
#: (``M_42`` beside ``M_42_mosaic_sub``), or two framings of one nebula. About
#: half the S30's long side (2.1°), so the two pointings share most of a frame and
#: rise, transit and set together to within the planner's own sampling step.
WEEK_SAME_SKY_DEG = 1.0

#: …and how far apart two same-sky targets' scores may be and still count as a
#: tie. Scores are 0..100 rounded to 0.1, and a sub-arcminute offset between two
#: centres moves them by about that much from night to night — so without this
#: the week table named one twin on six nights and the other on the seventh. Big
#: enough to absorb that rounding noise, small enough that a twin the Moon really
#: does spoil more (a few points) still loses on its merits.
WEEK_SAME_SKY_SCORE_TOLERANCE = 1.0


@dataclass
class WeekTargetPick:
    """One target's showing on one night of the week ahead."""

    safe: str
    name: str
    # When it clears the altitude floor within that night's darkness.
    usable_start_utc: str | None
    usable_end_utc: str | None
    minutes_above_min_alt: float
    max_altitude_deg: float
    #: Share (0..1) of the usable window the Moon is up, or ``None`` when unknown.
    moon_up_fraction: float | None
    score: float
    #: "Will it fit in one Seestar frame?", and the panel grid it needs if not —
    #: the same pair :class:`PlannedTarget` carries, made by the same two calls
    #: with the same ``field``, so the two cards on one page cannot give one
    #: object two verdicts.
    #:
    #: This is the "Point at" column of the **next seven nights**, and mosaic
    #: mode is a setting chosen on the scope *before* a session — so a table that
    #: names a target for each of seven sessions and says nothing about how to
    #: shoot it is the gap ``PlannedTarget.framing`` was carried onto library
    #: rows to close, one card over. ``None`` when the object fits, has no vetted
    #: size, or is already being shot as a mosaic
    #: (:attr:`LibraryTarget.canvas_is_mosaic`, which has answered the question),
    #: and on an older backend.
    framing: FramingHint | None = None
    mosaic: MosaicPlan | None = None
    #: The mosaic of the same object the owner already has, as
    #: :attr:`PlannedTarget.mosaic_companion` — the same field from the same
    #: :class:`LibraryTarget`, so the two cards cannot disagree about it.
    mosaic_companion: str | None = None


@dataclass
class WeekNight:
    """One night of the week ahead: its darkness, its Moon, and what to point at."""

    #: Local calendar date of the **evening** the night belongs to (``2026-09-04``).
    date: str
    dark_start_utc: str
    dark_end_utc: str
    dark_minutes: float
    moon_illumination: float
    #: How many of the scanned targets are usable at all that night — so the UI can
    #: say "3 other options" without carrying every one of them.
    n_usable: int
    #: The best-placed target, or ``None`` when nothing clears the floor for long
    #: enough (a night worth telling the user to skip).
    best: WeekTargetPick | None
    #: True when this night's darkness had already started when the plan was made,
    #: so ``dark_minutes`` is what is **left** of it rather than how long the night
    #: is (:attr:`DarkWindow.in_progress`). Only ever the first night, and only
    #: when the user is inside it. The UI needs this because the same page's
    #: header quotes the *whole* night's darkness: without it, "8.3 h of darkness"
    #: and "5.9 h dark" describe one night in one word and disagree. Defaults to
    #: False, which is what every reader assumed before the field existed.
    dark_in_progress: bool = False


@dataclass
class TargetBestNight:
    """A target's single best night in the range — "M31: Thursday"."""

    safe: str
    name: str
    date: str
    minutes_above_min_alt: float
    score: float


@dataclass
class ReturningTarget:
    """One of your own targets that is **back** in your dark hours this week.

    "It's back": a target that spent the last :data:`RETURN_LOOKBACK_NIGHTS`
    nights out of reach (behind the Sun, or set before dark) and clears the
    altitude floor again on a night of the week ahead — the moment a beginner
    with a seasonal library forgets he has hours waiting on it. Read from the
    ephemeris, never from capture dates: a target he simply skipped is not
    "back" (see :func:`_returning_targets`).
    """

    safe: str
    name: str
    #: Local evening date (``"2026-11-05"``) of the first night of the week it
    #: is usable on — one of :attr:`WeekPlan.nights`' own labels.
    date: str
    #: Usable dark minutes above the floor on that night.
    minutes_above_min_alt: float
    #: What he already has on it, plus the per-part scale pair the closing card
    #: reads it by (:attr:`ClosingTarget.field_fulls` / ``depth_fulls``) — so a
    #: mosaic's total is never quoted as though one panel held it.
    total_exposure_s: float
    field_fulls: float | None = None
    depth_fulls: float | None = None


@dataclass
class WeekPlan:
    """The output of :func:`plan_week` — the whole library, over the nights ahead."""

    generated_utc: str
    observer: dict
    min_altitude_deg: float
    horizon_active: bool
    nights_scanned: int
    #: Nights that actually have darkness, chronologically. Not necessarily
    #: contiguous or ``nights_scanned`` long (high-summer nights have none).
    nights: list[WeekNight] = field(default_factory=list)
    #: Every scanned target that is usable on at least one of those nights, best
    #: night first — "your M31 night is Thursday, your M42 night is Saturday".
    targets: list[TargetBestNight] = field(default_factory=list)
    #: Targets considered (after the position filter and the cap), so the UI can
    #: say honestly that it looked at some but not all of a big library.
    n_targets_considered: int = 0
    n_targets_with_position: int = 0
    #: Targets **back** in the sky this week after two months away
    #: (:class:`ReturningTarget`), soonest night first. Empty on the ordinary
    #: week — and on an older backend, which never sent the key.
    returning: list[ReturningTarget] = field(default_factory=list)


#: How many nights a target must have spent out of reach before its first
#: usable night this week reads as a *return*. Two months: long enough that a
#: Moon-week gap or a week of low placement never qualifies, short enough that
#: the ordinary seasonal absence (a target behind the Sun, typically three to
#: six months) always does.
RETURN_LOOKBACK_NIGHTS = 60

#: Days between the look-back samples. A target's placement moves about four
#: minutes a night, so a week cannot step over a usable stretch except at the
#: very edge of a season — where the motion is one-way and the next sample sees
#: it — the same argument as :data:`SEASON_STEP_DAYS`.
RETURN_STEP_DAYS = 7


def _returning_targets(
    observer: Observer,
    first_usable: list[tuple[LibraryTarget, str, float]],
    *,
    first_evening: str,
    min_altitude_deg: float,
    horizon: HorizonProfile | None,
    min_usable_minutes: float,
) -> list[ReturningTarget]:
    """Which of ``first_usable`` (target, first usable night, its minutes) are
    *back* — not usable on any night sampled across the previous
    :data:`RETURN_LOOKBACK_NIGHTS`.

    Samples the evening before ``first_evening`` and then one a week further
    back, each anchored at local solar noon the way :func:`season_closing`
    anchors its samples (a whole night, never one clipped to "now"). Nearest
    first, dropping a candidate the moment a sample finds it usable, and
    stopping as soon as none is left — so on the ordinary week, when every
    target up this week was up last night too, this costs one dark-window
    search rather than ten.

    **Silent rather than wrong** when a sampled night has no darkness at all:
    at high latitude the summer takes the nights away, not the targets, and the
    first dark week of autumn would otherwise report the whole library as
    "back". Deterministic, offline and read-only.
    """
    candidates = [(t, d, m) for t, d, m in first_usable
                  if (t.total_exposure_s or 0.0) > 0.0]
    if not candidates:
        return []
    base = datetime.fromisoformat(first_evening).date()
    offsets = list(range(1, RETURN_LOOKBACK_NIGHTS + RETURN_STEP_DAYS, RETURN_STEP_DAYS))
    # The furthest sample must reach the look-back's far end, or "two months
    # away" would be a claim about fewer nights than it names.
    while offsets[-1] < RETURN_LOOKBACK_NIGHTS:
        offsets.append(offsets[-1] + RETURN_STEP_DAYS)
    for off in offsets:
        sampled = base - timedelta(days=off)
        anchor = datetime(sampled.year, sampled.month, sampled.day, 12, 0, 0,
                          tzinfo=timezone.utc) - timedelta(hours=observer.lon_deg / 15.0)
        window = _find_dark_window(observer, anchor)
        if window is None:
            return []                   # the nights were away, not the targets
        illum = moon_illumination(window.start + (window.end - window.start) / 2)
        obs = _observability_batch(
            [float(t.ra_deg) for t, _, _ in candidates],
            [float(t.dec_deg) for t, _, _ in candidates],
            observer, window, min_altitude_deg, illum, horizon=horizon)
        candidates = [c for c, o in zip(candidates, obs, strict=True)
                      if o.minutes_above_min_alt < min_usable_minutes]
        if not candidates:
            return []
    out = [
        ReturningTarget(
            safe=t.safe, name=t.name, date=d,
            minutes_above_min_alt=round(float(m), 1),
            total_exposure_s=float(t.total_exposure_s or 0.0),
            field_fulls=t.field_fulls, depth_fulls=t.depth_fulls,
        )
        for t, d, m in candidates
    ]
    # "Then the deepest" is what a *typical part* holds — the figure the line
    # itself quotes (``haveClause``) — not the target total: a 4-field mosaic
    # with 6 h holds 1.5 h per part, and ranking it by its 6 h named it in full
    # ahead of a 3 h single field twice as deep, which went to "Also back".
    out.sort(key=lambda r: (
        r.date,
        -per_pixel_total(r.total_exposure_s,
                         _panel_depth_fulls(r.field_fulls, r.depth_fulls)),
        r.safe))
    return out


def _same_sky_pick(
    usable: list[tuple[LibraryTarget, Observability]],
    considered: list[LibraryTarget],
) -> tuple[LibraryTarget, Observability]:
    """The night's pick from ``usable`` (best-first), settling a same-sky tie.

    Two of the owner's targets on one patch of sky (:data:`WEEK_SAME_SKY_DEG`)
    are placed identically to within rounding, so ranking them by score alone
    named whichever a 0.1-point wobble favoured that night — one twin on six
    rows of the week table and the other on the seventh, with the headline
    following the odd one out. Among the winner's twins that score within
    :data:`WEEK_SAME_SKY_SCORE_TOLERANCE` of it, the pick is the one the owner
    has put the most into: first in ``considered``, which :func:`plan_week`
    already orders by integration — "finish what I've got" answered the same way
    every night. A twin that is genuinely better placed still wins, and a night
    with no twin is untouched.
    """
    best_t, best_o = usable[0]
    rank = {id(t): i for i, t in enumerate(considered)}
    twins = [
        (t, o) for t, o in usable
        if t is best_t
        or (best_o.score - o.score <= WEEK_SAME_SKY_SCORE_TOLERANCE
            and _angular_sep_deg(float(best_t.ra_deg), float(best_t.dec_deg),
                                 float(t.ra_deg), float(t.dec_deg)) <= WEEK_SAME_SKY_DEG)
    ]
    return min(twins, key=lambda p: rank[id(p[0])])


def plan_week(
    observer: Observer,
    library_targets: list[LibraryTarget],
    *,
    start_utc: datetime,
    nights: int = WEEK_NIGHTS,
    min_altitude_deg: float = 30.0,
    horizon: HorizonProfile | None = None,
    min_usable_minutes: float = 45.0,
    max_targets: int = WEEK_MAX_TARGETS,
    field: FrameField | None = None,
) -> WeekPlan:
    """Which of *your own* targets to point at, on which of the next few nights.

    The cross-target, multi-night view the other planners don't give:
    :func:`plan_tonight` ranks everything for tonight, and
    :func:`next_observing_windows` plans one target forward. This walks the same
    nights once and asks, for each, *which of the targets you've already started
    is best placed* — the question a beginner who only gets out on clear weekends
    actually has ("your best shot this week is M31 on Thursday").

    Deliberately the **library only**, never the catalog: this is "finish what
    I've got", and :func:`suggest_targets` already covers discovery. Targets with
    no known position are skipped (they can't be planned), and at most
    ``max_targets`` are scanned — :data:`WEEK_MAX_TARGETS`, reported back on the
    result so the UI can be honest about it.

    When that cap *does* bite, the targets it keeps are the ones with the most
    integration already on them. The library arrives ordered by name
    (``Library.list_targets`` is ``ORDER BY name COLLATE NOCASE``), so a plain head
    slice would plan a big library's week around the first forty objects
    alphabetically and silently drop the project the owner has actually spent
    nights on — "finish what I've got" answered with the wrong "got". Total
    exposure is the honest measure of investment, with the accepted-frame count and
    then ``safe`` breaking ties so the choice is deterministic. Under the cap the
    set is the whole library either way, and the returned lists are sorted by
    placement regardless, so nothing about an ordinary install's answer moves.

    One vectorised observability batch per night over all targets at once, so the
    cost scales with ``nights``, not with the size of the library. Purely offline
    and read-only, like the rest of the planner.

    ``field`` is the owner's own measured single-frame field, used for the one
    thing on a pick that is about the *telescope* rather than the sky — whether
    the object fits one frame, and how big a mosaic it needs. Omit it and the
    module's fallback frame applies, exactly as it does in :func:`plan_tonight`;
    a caller that can measure the owner's own frame should pass it, or the week
    card and the tonight table would judge one object against two telescopes.
    """
    positioned = sorted(
        (t for t in library_targets if t.ra_deg is not None and t.dec_deg is not None),
        key=lambda t: (-(t.total_exposure_s or 0.0), -(t.frames_accepted or 0), t.safe),
    )
    considered = positioned[:max(0, max_targets)]
    plan = WeekPlan(
        generated_utc=start_utc.astimezone(timezone.utc).isoformat(),
        observer=asdict(observer),
        min_altitude_deg=min_altitude_deg,
        horizon_active=horizon is not None and not horizon.is_empty(),
        nights_scanned=max(0, nights),
        n_targets_considered=len(considered),
        n_targets_with_position=len(positioned),
    )
    if not considered:
        return plan

    ras = [float(t.ra_deg) for t in considered]
    decs = [float(t.dec_deg) for t in considered]
    # safe → its best showing so far, as (score, minutes, date, name).
    best_by_target: dict[str, TargetBestNight] = {}
    # safe → (target, its first usable night, minutes that night), in night
    # order — what "It's back" (:func:`_returning_targets`) is read from.
    first_usable: dict[str, tuple[LibraryTarget, str, float]] = {}
    first_evening: str | None = None

    for label, window in upcoming_dark_windows(observer, start_utc, nights):
        if first_evening is None:
            first_evening = label
        illum = moon_illumination(window.start + (window.end - window.start) / 2)
        obs = _observability_batch(ras, decs, observer, window, min_altitude_deg,
                                   illum, horizon=horizon)
        usable = [(t, o) for t, o in zip(considered, obs, strict=True)
                  if o.minutes_above_min_alt >= min_usable_minutes]
        # Best-first by score, then by how long it's up; ``safe`` last so two
        # equally-placed targets order deterministically rather than by dict order.
        usable.sort(key=lambda p: (-p[1].score, -p[1].minutes_above_min_alt, p[0].safe))

        for t, o in usable:
            first_usable.setdefault(t.safe, (t, label, o.minutes_above_min_alt))
            prev = best_by_target.get(t.safe)
            if prev is None or (o.score, o.minutes_above_min_alt) > (
                    prev.score, prev.minutes_above_min_alt):
                best_by_target[t.safe] = TargetBestNight(
                    safe=t.safe, name=t.name, date=label,
                    minutes_above_min_alt=o.minutes_above_min_alt,
                    score=o.score,
                )

        pick = None
        if usable:
            t, o = _same_sky_pick(usable, considered)
            pick = WeekTargetPick(
                safe=t.safe, name=t.name,
                usable_start_utc=o.usable_start_utc.isoformat() if o.usable_start_utc else None,
                usable_end_utc=o.usable_end_utc.isoformat() if o.usable_end_utc else None,
                minutes_above_min_alt=o.minutes_above_min_alt,
                max_altitude_deg=o.max_altitude_deg,
                moon_up_fraction=o.moon_up_fraction,
                score=o.score,
                # The same two calls, with the same ``field``, that
                # :func:`plan_tonight` makes for the row one card above — so the
                # week table and the tonight table cannot badge one object two
                # ways. The stand-down is the same one too: a target already
                # being shot as a mosaic has answered "will it fit?".
                framing=(None if t.canvas_is_mosaic
                         else framing_hint(t.size_arcmin, field=field)),
                mosaic=(None if t.canvas_is_mosaic
                        else mosaic_plan(t.size_arcmin, t.size_minor_arcmin,
                                         field=field)),
                mosaic_companion=(None if t.canvas_is_mosaic
                                  else t.mosaic_companion),
            )
        plan.nights.append(WeekNight(
            date=label,
            dark_start_utc=window.start.isoformat(),
            dark_end_utc=window.end.isoformat(),
            dark_minutes=round(window.duration_minutes, 1),
            moon_illumination=round(illum, 3),
            n_usable=len(usable),
            best=pick,
            dark_in_progress=window.in_progress,
        ))

    plan.targets = sorted(
        best_by_target.values(),
        key=lambda b: (b.date, -b.score, -b.minutes_above_min_alt, b.safe))
    if first_evening is not None and first_usable:
        plan.returning = _returning_targets(
            observer, list(first_usable.values()),
            first_evening=first_evening,
            min_altitude_deg=min_altitude_deg, horizon=horizon,
            min_usable_minutes=min_usable_minutes,
        )
    return plan


# ---- "Shoot these before they're gone" --------------------------------------
#
# :func:`best_months` answers the seasonal question for **one** target, on the
# Target page, for someone who went looking. Nobody goes looking: a target's
# season closes quietly, and the owner (many targets, many nights — AGENTS.md §1)
# finds out next spring that the autumn object he had three hours on is gone for
# eight months. This is the library-wide half — which of the things you have
# already started are about to leave the sky — and it is the one planning answer
# that is worth *interrupting* someone with, because it expires.

#: How far ahead :func:`season_closing` looks, and so how far ahead it is willing
#: to call a season "closing". Two months is the horizon on which the answer is
#: still something to *do* — "your last good nights for this are in about five
#: weeks" is a plan; "in about eleven weeks" is trivia, and a card full of trivia
#: is how a self-hiding card becomes another always-on banner (AGENTS.md §1, the
#: standing information-architecture priority). One number rather than a scan
#: horizon plus a display threshold, so there is nothing for two surfaces to
#: disagree about.
SEASON_HORIZON_WEEKS = 8

#: Days between the nights the scan samples. A target rises about four minutes
#: earlier each night, so a week is the smallest step over which its placement
#: visibly moves — and it is what keeps the whole scan to
#: ``SEASON_HORIZON_WEEKS + 1`` dark-window searches rather than eighty-five.
SEASON_STEP_DAYS = 7

#: How many of the library's positioned targets :func:`season_closing` will
#: scan. Deliberately **not** :data:`WEEK_MAX_TARGETS`, which this used to
#: borrow, and deliberately far larger.
#:
#: This is a **cost** bound, not a filter on which targets are worth answering
#: about, and the measurement says the cost is nearly flat in it: the work per
#: sampled night is one dark-window search, one Moon ephemeris and one
#: vectorised alt/az batch, so on this box the whole scan takes 1.96 s for one
#: target, 1.99 s for 104, 2.18 s for 400 and 2.53 s for 1,000. The cap exists
#: only so a pathological registry cannot turn a landing-page card into a slow
#: request; 400 is past any library a Seestar owner accumulates by hand, and the
#: answer is cached for a quarter of an hour at both ends besides.
SEASON_MAX_TARGETS = 400


@dataclass(frozen=True)
class ClosingTarget:
    """One of your own targets whose observing season ends inside the horizon."""

    safe: str
    name: str
    #: Usable dark minutes on the first night of the scan — how good it is *now*.
    minutes_now: float
    #: Whole weeks until the last sampled night it is still usable on. ``0`` means
    #: this is the last week of its season.
    weeks_left: int
    #: Local calendar date (``"2026-11-15"``) of that last usable sampled night.
    #: The scan samples weekly, so the true last night is within a week *after*
    #: this one — the number is deliberately the conservative end of that range.
    last_night: str
    #: What the owner already has on it, so the UI can say whether this is a
    #: barely-started target or a finished one.
    total_exposure_s: float
    #: Fractional noise cut one more hour would buy (:func:`noise_gain_from_more_time`)
    #: — the same measure "Worth more time" is ranked by, so the two agree.
    noise_gain: float
    #: How many single-frame field-fulls of sky this target's newest stack covers
    #: (:mod:`webapp.field_fulls`), carried straight through from
    #: :attr:`LibraryTarget.field_fulls` so the card can read ``total_exposure_s``
    #: **per panel** instead of per target.
    #:
    #: ``total_exposure_s`` above exists so the card can say "whether this is a
    #: barely-started target or a finished one", and on a mosaic a target total is
    #: not that number: the owner shoots 5x5, 10x10 and 12x8 rasters, where 10 h
    #: totalled is 2.5 h a panel on a 2x2 and about six minutes a panel on a 12x8.
    #: The same substitution has been corrected on the readiness goal, the Stack
    #: form's cautions, the thin-stack badge, the walk-away floor and the Target
    #: page's coaching (:mod:`webapp.field_fulls`,
    #: ``frontend/src/components/target/perPixel.ts``); this is the figure that
    #: lets the one card whose claim *expires* make it too.
    #:
    #: ``None`` for a target with no stacked picture yet, for a single field, and
    #: on an older backend — the line then quotes the total, exactly as it always
    #: did. It is annotation only: it never affects which targets are reported or
    #: the order they come in (see :func:`season_closing` on why the ranking is
    #: already scale-free).
    field_fulls: float | None = None
    #: The measured counterpart (:attr:`LibraryTarget.depth_fulls`, the newest
    #: run's ``n_frames_used ÷ coverage_median_depth``). ``field_fulls`` is an
    #: *area* ratio, so ``total ÷ field_fulls`` is the canvas mean — and on a
    #: grown 2x2→3x3 that is 55 min where the median pixel holds 13, the
    #: flattering direction on the card that asks "can I let this one go?".
    #: The card divides by this where the canvas spans more than one field and
    #: keeps ``field_fulls`` to name how much sky it is
    #: (``closingSeason.haveClause``). ``None`` on a single field, an older run
    #: with no median recorded, and an older backend — the area ratio then
    #: stands, exactly as before.
    depth_fulls: float | None = None


def season_closing(
    observer: Observer,
    library_targets: list[LibraryTarget],
    *,
    start_utc: datetime,
    horizon_weeks: int = SEASON_HORIZON_WEEKS,
    min_altitude_deg: float = 30.0,
    horizon: HorizonProfile | None = None,
    min_usable_minutes: float = 45.0,
    max_targets: int = SEASON_MAX_TARGETS,
) -> list[ClosingTarget]:
    """Which of *your own* targets stop being shootable within the season ahead.

    Samples one night a week from ``start_utc`` out to ``horizon_weeks``, finds
    each of those nights' dark window once (:func:`_find_dark_window` at local
    solar noon, the whole-night anchoring :func:`best_months` uses) and asks the
    whole library at once how long each target clears the altitude floor within
    it (:func:`_observability_batch` — one vectorised batch per sampled night, so
    the cost scales with the horizon, not with the library).

    A target is **closing** when it is usable on the first sampled night and
    *not* usable on the last one it could be — its last usable sample is not the
    final sample. Taking the **last** usable sample rather than the first
    unusable one is what makes the answer robust: a target that dips below the
    floor for a week in the middle and comes back is not leaving, and this
    cannot report it as though it were.

    Returned soonest-first, tie-broken by what another hour would buy
    (:func:`noise_gain_from_more_time`) so the least-finished of two targets
    leaving in the same week is named first, then by ``safe`` for determinism.

    **That tie-break reads a target total and is nevertheless already per-panel,
    which is why ``field_fulls`` annotates the row rather than rescaling the
    key.** An extra hour spent on an ``F``-field mosaic reaches each patch of sky
    as ``h/F``, and each patch already holds ``T/F``, so the fractional cut it
    buys is ``1 - sqrt((T/F) / ((T + h)/F))`` — the ``F`` cancels and the figure
    is exactly the one computed from the totals. The *displayed* "what you
    already have on it" does not cancel, which is what
    :attr:`ClosingTarget.field_fulls` is for. On an **uneven** raster (a grown
    mosaic, a deep field merged with a thin one) the patch holds ``T/D`` with
    ``D`` the measured :attr:`ClosingTarget.depth_fulls`, not ``T/F``, and the
    cancellation fails — so the key is :func:`_panel_noise_gain`, the figure
    "Worth more time" ranks by, which reduces to the totals' figure on every
    even raster and every row with no measured median.

    **Which targets are scanned, and why it is the mirror of :func:`plan_week`.**
    ``max_targets`` is :data:`SEASON_MAX_TARGETS`, a *cost* bound (see there),
    and when it bites the targets kept are the **least**-finished — the exact
    opposite of ``plan_week``, which keeps the most-finished and is right to.
    The two are answering opposite questions. "Which of my projects should I
    push on this week?" is about investment, so the deepest targets are the ones
    worth planning around. "What am I about to lose until next year?" is about
    what the loss *costs*, which is ``noise_gain_from_more_time`` — an hour on a
    45-minute target is worth a third of its noise and an hour on a 20-hour
    target about 2 % — and that is already the key this function *ranks* by.
    Selecting on one key and ranking on its opposite is how this cap came to
    hide the very rows the ranking exists to put first: measured on a
    104-target library, borrowing ``WEEK_MAX_TARGETS`` reported 7 of the 18
    targets that were leaving, every one shown had 12.7-19.1 h on it, every one
    hidden had 0.3-9.4 h, and one of the three targets in its *last week* was
    hidden — the one the Dashboard's "Last chance this year" note would have
    named first.

    **Silent rather than wrong**, in three cases that are all about the *sky*
    rather than about any target: no positioned targets; fewer than two sampled
    nights with any darkness (nothing to compare); and — the one worth stating —
    a final sample with **no darkness at all**. At high latitude the summer takes
    the nights away, not the targets, and a scan that ran into that would report
    the owner's entire library as leaving the sky at once. That is the nights, so
    it says nothing.

    Deterministic, offline and read-only, like the rest of the planner.
    """
    # Least-finished first, the mirror of ``plan_week``'s key and for the reason
    # in the docstring above: if the cost cap bites, keep the targets whose
    # season ending actually costs the owner something.
    positioned = sorted(
        (t for t in library_targets if t.ra_deg is not None and t.dec_deg is not None),
        key=lambda t: ((t.total_exposure_s or 0.0), (t.frames_accepted or 0), t.safe),
    )
    considered = positioned[:max(0, max_targets)]
    weeks = max(1, int(horizon_weeks))
    if not considered:
        return []

    ras = [float(t.ra_deg) for t in considered]
    decs = [float(t.dec_deg) for t in considered]
    # Per sampled night: which week it is, its label, whether each considered
    # target is usable, and for how long. The *week* is carried rather than
    # inferred from the position in this list, because a night with no darkness
    # is absent from it — so an index would quietly mean something else the
    # moment one sample is skipped.
    samples: list[tuple[int, str, list[bool], list[float]]] = []
    final_sample_is_dark = False
    day = start_utc.astimezone(timezone.utc).date()
    for step in range(weeks + 1):
        # Anchor at local solar noon on the sampled date, so ``_find_dark_window``
        # (which takes the darkness *following* its reference) lands on that
        # night — the same anchoring :func:`best_months` uses, and deliberately
        # **not** ``upcoming_dark_windows``, whose clipping of the first window to
        # "now" is right for tonight and wrong here: it would compare a whole
        # night eight weeks out against whatever is left of this one, so opening
        # the app at 3 a.m. would report the entire library as leaving the sky.
        sampled = day + timedelta(days=step * SEASON_STEP_DAYS)
        anchor = datetime(sampled.year, sampled.month, sampled.day, 12, 0, 0,
                          tzinfo=timezone.utc) - timedelta(
            hours=observer.lon_deg / 15.0)
        window = _find_dark_window(observer, anchor)
        if window is None:
            continue                    # no darkness that night — nothing to say
        label = sampled.isoformat()
        illum = moon_illumination(window.start + (window.end - window.start) / 2)
        obs = _observability_batch(ras, decs, observer, window, min_altitude_deg,
                                   illum, horizon=horizon)
        samples.append((
            step,
            label,
            [o.minutes_above_min_alt >= min_usable_minutes for o in obs],
            [float(o.minutes_above_min_alt) for o in obs],
        ))
        final_sample_is_dark = step == weeks
    # Both ends of the scan have to be real nights for the comparison to mean
    # anything: the first is what "usable now" is read from, the last is what
    # "still up at the end of the season" is read from.
    if len(samples) < 2 or not final_sample_is_dark or samples[0][0] != 0:
        return []

    out: list[ClosingTarget] = []
    last_index = len(samples) - 1
    for i, t in enumerate(considered):
        if not samples[0][2][i]:
            continue                    # not usable now — this isn't about it
        last_usable = max((k for k in range(len(samples)) if samples[k][2][i]),
                          default=None)
        if last_usable is None or last_usable >= last_index:
            continue                    # still up at the end of the horizon
        exposure = float(t.total_exposure_s or 0.0)
        out.append(ClosingTarget(
            safe=t.safe,
            name=t.name,
            minutes_now=round(samples[0][3][i], 1),
            weeks_left=samples[last_usable][0],
            last_night=samples[last_usable][1],
            total_exposure_s=exposure,
            # Per typical part (:func:`_panel_noise_gain`), the figure "Worth
            # more time" ranks by: identical to the whole-target cut on an even
            # raster and on every row with no measured median, larger on a
            # grown one whose typical patch holds far less than the mean.
            noise_gain=round(_panel_noise_gain(exposure, t.field_fulls,
                                               t.depth_fulls), 3),
            field_fulls=t.field_fulls,
            depth_fulls=t.depth_fulls,
        ))
    out.sort(key=lambda c: (c.weeks_left, -c.noise_gain, c.safe))
    return out


# ---- Where would a *demo* closing target have to sit? ------------------------
#
# Not a planning answer: nothing in the app asks this. It exists so the dogfood
# tooling can seed a target whose season really is ending, on whatever date the
# pass runs and from whatever site it set — because a season closes as a function
# of the target's RA against the *date*, so no fixture and no observing site can
# make the bundled M 42 sample close, and the card that names closing targets has
# therefore never been rendered in a browser (see ``docs/IMPROVEMENTS.md``).

#: Right-ascension step, in hours, of the grid :func:`closing_sky_position`
#: probes. Half an hour of RA is ~7.5° — finer than the ~1° a week of the Earth's
#: own motion moves the sky, so the grid cannot step over a closing band.
CLOSING_PROBE_RA_STEP_H = 0.5

#: Declinations the probe tries, in degrees. Five samples spanning both
#: hemispheres, so the search works from a southern site as readily as a northern
#: one rather than quietly finding nothing below the equator.
CLOSING_PROBE_DECS_DEG: tuple[float, ...] = (-40.0, -20.0, 0.0, 20.0, 40.0)


def closing_sky_position(
    observer: Observer,
    *,
    start_utc: datetime,
    horizon_weeks: int = SEASON_HORIZON_WEEKS,
    min_altitude_deg: float = 30.0,
    horizon: HorizonProfile | None = None,
) -> tuple[float, float] | None:
    """A sky position that :func:`season_closing` *would* report, or ``None``.

    Probes a grid of right ascensions at :data:`CLOSING_PROBE_DECS_DEG` and asks
    :func:`season_closing` itself which of them are leaving — so the answer cannot
    disagree with the card it exists to light up, whatever either does next.

    Returns the candidate whose season ends nearest the **middle** of the horizon
    and which is highest in the sky right now: a demo wants a comfortably typical
    row, not one balanced on the edge of the scan where a day's drift would make
    it vanish. ``None`` when nothing on the grid closes — from a polar site in
    midsummer there are no dark nights to compare, and no target's RA can fix
    that.

    Deterministic, offline and read-only, like the rest of the planner. Ties break
    on right ascension so two runs on the same date agree.
    """
    weeks = max(1, int(horizon_weeks))
    step = max(0.05, float(CLOSING_PROBE_RA_STEP_H))
    probes: list[LibraryTarget] = []
    n_ra = max(1, int(round(24.0 / step)))
    for dec in CLOSING_PROBE_DECS_DEG:
        for i in range(n_ra):
            ra = (i * step) * 15.0
            probes.append(LibraryTarget(
                # The safe name carries the grid index so ``season_closing``'s own
                # deterministic ``safe`` tie-break is stable and readable, and so
                # the position can be recovered from the row it returns.
                safe=f"probe-{i:03d}-{int(dec):+04d}",
                name="probe", ra_deg=ra, dec_deg=float(dec),
                frames_accepted=0, total_exposure_s=0.0,
            ))
    closing = season_closing(
        observer, probes, start_utc=start_utc, horizon_weeks=weeks,
        min_altitude_deg=min_altitude_deg, horizon=horizon,
    )
    if not closing:
        return None
    by_safe = {t.safe: t for t in probes}
    middle = weeks / 2.0
    best = min(
        closing,
        key=lambda c: (abs(c.weeks_left - middle), -c.minutes_now,
                       by_safe[c.safe].ra_deg, by_safe[c.safe].dec_deg),
    )
    row = by_safe[best.safe]
    return (float(row.ra_deg), float(row.dec_deg))


@dataclass
class SuggestedTarget:
    """A not-yet-captured showpiece that's well-placed tonight (for the API/UI).

    The output of :func:`suggest_targets` — the "what should I shoot *new*
    tonight?" companion to :func:`plan_tonight` (which ranks *everything*,
    including the library) and :func:`next_observing_windows` (which plans *one*
    known target forward). Carries the friendly catalog blurb so the UI can say
    *what* the object is in plain language, plus tonight's observability so it can
    say *when* and *how high*.
    """

    id: str
    name: str
    ra_deg: float
    dec_deg: float
    type: str
    con: str
    blurb: str
    max_altitude_deg: float
    transit_utc: str | None
    minutes_above_min_alt: float
    moon_separation_deg: float
    moon_up_fraction: float | None
    usable_start_utc: str | None
    usable_end_utc: str | None
    score: float
    size_arcmin: float | None = None
    framing: FramingHint | None = None
    # The panel grid this object's span needs, for the same reason the planner
    # row carries one; ``None`` when it fits one frame or has no vetted size.
    mosaic: MosaicPlan | None = None
    # "How hard is this target for a Seestar?" — so the discovery suggestion shows
    # difficulty next to the framing hint. ``None`` for un-vetted objects. See
    # :func:`seestack.target_difficulty.target_difficulty`.
    difficulty: DifficultyHint | None = None


def suggest_targets(
    observer: Observer,
    when_utc: datetime,
    *,
    library_coords: list[tuple[float, float]] | None = None,
    min_altitude_deg: float = 30.0,
    limit: int | None = 3,
    horizon: HorizonProfile | None = None,
    min_usable_minutes: float = 45.0,
    field: FrameField | None = None,
) -> list[SuggestedTarget]:
    """Suggest a few not-yet-captured showpiece targets well-placed tonight.

    Answers the single most common beginner question — "what's a good, easy thing
    to point at tonight?" — that the existing planning surfaces don't: they all
    plan a target you're *already* working. This filters the curated showpiece
    whitelist (:data:`_SHOWPIECE_IDS`) to the famous crowd-pleasers you have **not**
    already captured, keeps only those genuinely well-placed in tonight's dark
    window (clearing ``min_altitude_deg`` for at least ``min_usable_minutes``), and
    returns the best ``limit`` — sorted best-first by the same altitude/window/Moon
    blend the other cards use.

    ``library_coords`` are the ``(ra_deg, dec_deg)`` of targets the user has already
    shot; a showpiece within ~0.75° of any of them is treated as "already have it"
    and dropped (position match, so it's robust to however the user named the
    folder). Purely offline and read-only, like the rest of the planner; returns an
    empty list when the Sun never sets, nothing clears the floor, or every
    showpiece is already in the library — so the UI simply self-hides.
    """
    library_coords = library_coords or []

    def _covered(ra: float, dec: float) -> bool:
        return any(_angular_sep_deg(ra, dec, lra, ldec) < 0.75
                   for lra, ldec in library_coords)

    by_id = {obj.id: obj for obj in load_catalog()}
    candidates = [by_id[cid] for cid in _SHOWPIECE_IDS if cid in by_id]
    candidates = [o for o in candidates if not _covered(o.ra_deg, o.dec_deg)]
    return well_placed_tonight(
        observer, when_utc, candidates,
        min_altitude_deg=min_altitude_deg, limit=limit, horizon=horizon,
        min_usable_minutes=min_usable_minutes, field=field,
    )


def well_placed_tonight(
    observer: Observer,
    when_utc: datetime,
    objects: Sequence[CatalogObject],
    *,
    min_altitude_deg: float = 30.0,
    limit: int | None = None,
    horizon: HorizonProfile | None = None,
    min_usable_minutes: float = 45.0,
    field: FrameField | None = None,
) -> list[SuggestedTarget]:
    """Rank any set of catalog objects by how well-placed they are tonight.

    The shared engine behind :func:`suggest_targets` (which feeds it the curated
    showpieces the user hasn't shot) and any other surface that has *already*
    chosen which objects it cares about and only needs "…and is one of them up
    tonight?" — e.g. the objects missing from a nearly-finished constellation.

    Keeps only objects genuinely usable in tonight's dark window (clearing
    ``min_altitude_deg`` for at least ``min_usable_minutes``) and returns them
    best-first by the same altitude/window/Moon blend every other planning card
    uses. Read from inside the night, only the darkness still to come counts —
    a card opened an hour before dawn does not quote the hours already gone, and
    an object that has sunk under the floor is not suggested. ``limit=None``
    returns all of them. Purely offline and read-only;
    returns an empty list when the Sun never sets, nothing clears the floor, or
    ``objects`` is empty — so a caller's card simply self-hides.
    """
    _configure_iers_offline()
    if not objects:
        return []
    window = _find_dark_window(observer, when_utc)
    if window is None:
        return []  # Sun never sets — nothing to plan.
    # Inside the night, ``_find_dark_window`` hands back the *ongoing* window from
    # its start (that is what lets a post-midnight user plan at all). Every caller
    # here is a "what's up tonight" card read *now*, so score only the darkness
    # still to come — the same clip :func:`upcoming_dark_windows` makes. Without
    # it, an hour before dawn the card said "up about 10.5 h tonight" and kept
    # suggesting objects that had already sunk under the floor.
    when_utc = when_utc.astimezone(timezone.utc)
    if window.start < when_utc:
        window = DarkWindow(start=when_utc, end=window.end,
                            sun_alt_threshold_deg=window.sun_alt_threshold_deg,
                            in_progress=True)
        if window.duration_minutes <= 0:
            return []

    illum = moon_illumination(when_utc)
    obs = _observability_batch(
        [o.ra_deg for o in objects], [o.dec_deg for o in objects],
        observer, window, min_altitude_deg, illum, horizon=horizon,
    )

    out: list[SuggestedTarget] = []
    for obj, o in zip(objects, obs, strict=True):
        if window.in_progress:
            # The 5-minute grid credits its first sample a whole step, so a window
            # clipped to "now" can total a few minutes more than is left. Quote
            # (and gate on) no more than the darkness that remains. The evening's
            # unclipped window is left exactly as the Tonight page computes it.
            o = replace(o, minutes_above_min_alt=min(
                o.minutes_above_min_alt, round(window.duration_minutes, 1)))
        if o.minutes_above_min_alt < min_usable_minutes:
            continue  # not up long enough tonight to be worth suggesting
        out.append(SuggestedTarget(
            id=obj.id, name=obj.name, ra_deg=obj.ra_deg, dec_deg=obj.dec_deg,
            type=obj.type, con=obj.con, blurb=obj.blurb,
            max_altitude_deg=o.max_altitude_deg,
            transit_utc=o.transit_utc.isoformat() if o.transit_utc else None,
            minutes_above_min_alt=o.minutes_above_min_alt,
            moon_separation_deg=o.moon_separation_deg,
            moon_up_fraction=o.moon_up_fraction,
            usable_start_utc=o.usable_start_utc.isoformat() if o.usable_start_utc else None,
            usable_end_utc=o.usable_end_utc.isoformat() if o.usable_end_utc else None,
            score=o.score,
            size_arcmin=obj.size_arcmin,
            framing=framing_hint(obj.size_arcmin, field=field),
            mosaic=mosaic_plan(obj.size_arcmin, obj.size_minor_arcmin,
                               field=field),
            difficulty=target_difficulty(obj.id, obj.type),
        ))
    out.sort(key=lambda s: (-s.score, -s.max_altitude_deg))
    return out if limit is None else out[:max(0, limit)]


@dataclass(frozen=True)
class MonthObservability:
    """How well-placed a target is on a representative night of one month.

    One row of :func:`best_months` — the building block of the "best time of year
    to shoot this" seasonal strip. ``max_transit_alt_deg`` is the target's peak
    altitude *during that night's dark window* (not its physical transit, which
    may fall in daylight — a target that only culminates while the Sun is up reads
    as a poor month here, which is exactly right for "when can I actually get
    it?"). ``usable_dark_minutes`` is the darkness it spends above the altitude
    floor; ``dark_minutes`` is the length of the dark window itself (0 in polar
    day, when there is no darkness to shoot in).
    """

    month: int  # 1..12
    max_transit_alt_deg: float
    usable_dark_minutes: float
    dark_minutes: float


def best_months(
    observer: Observer,
    ra_deg: float,
    dec_deg: float,
    *,
    year: int,
    min_altitude_deg: float = 30.0,
    horizon: HorizonProfile | None = None,
) -> list[MonthObservability]:
    """Which months of ``year`` this target is well-placed from ``observer``.

    Answers the most common *plan-ahead* question a beginner asks about a named
    object — "when *this year* can I actually get it?" — that the short-horizon
    :func:`plan_tonight` / :func:`next_observing_windows` don't: they only look a
    night (or ~two weeks) out. Scans the year at monthly cadence: for a
    representative night near the middle of each month it finds that night's
    astronomical-dark window (:func:`_find_dark_window`) and how observable the
    single target is over it (:func:`_observability_batch`), so a winter target
    lights up Nov–Feb and a summer one Jun–Aug.

    Deterministic and offline like the rest of the planner (the Moon is *not*
    folded in — its phase on one representative night is seasonal noise, so this
    is a pure Sun/geometry answer). Always returns 12 rows, ``month`` 1→12; a row
    with ``dark_minutes == 0`` is a polar-day month (no darkness), and one with
    ``usable_dark_minutes == 0`` means the target never clears the floor during
    that month's darkness (too far south from this site, or only up in daylight).
    """
    _configure_iers_offline()
    rows: list[MonthObservability] = []
    for month in range(1, 13):
        # Anchor at local solar noon on the 15th, so ``_find_dark_window`` (which
        # takes the darkness *following* its reference) lands on that month's
        # night regardless of longitude — the same anchoring the forward planner
        # uses. The 15th is a stable mid-month representative for the season.
        anchor = datetime(year, month, 15, 12, 0, 0, tzinfo=timezone.utc) - timedelta(
            hours=observer.lon_deg / 15.0)
        window = _find_dark_window(observer, anchor)
        if window is None:
            # Sun never sets that night (high-latitude summer) — no darkness.
            rows.append(MonthObservability(month, 0.0, 0.0, 0.0))
            continue
        illum = moon_illumination(window.start + (window.end - window.start) / 2)
        o = _observability_batch([ra_deg], [dec_deg], observer, window,
                                 min_altitude_deg, illum, horizon=horizon)[0]
        rows.append(MonthObservability(
            month=month,
            max_transit_alt_deg=o.max_altitude_deg,
            usable_dark_minutes=o.minutes_above_min_alt,
            dark_minutes=round(window.duration_minutes, 1),
        ))
    return rows


def _angular_sep_deg(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle angular separation (deg) between two RA/Dec points."""
    r1, d1, r2, d2 = map(np.radians, (ra1, dec1, ra2, dec2))
    cos_sep = np.sin(d1) * np.sin(d2) + np.cos(d1) * np.cos(d2) * np.cos(r1 - r2)
    return float(np.degrees(np.arccos(np.clip(cos_sep, -1.0, 1.0))))


# ---- "What's worth pointing at right now?" ----------------------------------
#
# ``plan_tonight`` answers "what's up *tonight*" across the whole catalog. This
# answers the narrower question a beginner actually asks on a suddenly-clear
# evening: *of the targets I already have, which one is up right now and would
# most benefit from another hour?* It only ever ranks the user's own library —
# it's about deepening what you've started, not discovering something new.

# The extra session the recommendation is phrased around. One hour is the unit a
# beginner can actually decide to spend tonight.
_EXTRA_HOURS = 1.0
# A ≥15% noise cut from that extra hour reads as "clearly worth more time"; past
# that the recommendation is already as strong as it gets, so the depth term
# saturates instead of endlessly favouring the emptiest target.
_WORTHWHILE_NOISE_GAIN = 0.15
# Usable dark minutes left that count as a full session's worth of sky. Two hours
# is a good Seestar night; beyond it the window term stops adding.
_FULL_SESSION_MINUTES = 120.0
# Don't suggest starting something with less sky left than this — by the time the
# scope is out and settled the window has closed.
_MIN_USEFUL_MINUTES = 20.0


def noise_gain_from_more_time(total_exposure_s: float,
                              extra_hours: float = _EXTRA_HOURS) -> float:
    """Fractional noise reduction from adding ``extra_hours`` to what's captured.

    Stacked noise falls as ``1/√t``, so going from ``t`` to ``t + h`` multiplies
    the remaining noise by ``√(t / (t + h))`` — a fractional cut of
    ``1 − √(t / (t + h))``. That is the same honest √N language the app already
    uses for "stacking cut your noise ~N×", and it is exactly what makes "would
    more subs help?" answerable in plain words: an hour on a 45-minute target cuts
    its noise by about a third, an hour on a 20-hour target by about 2%.

    Returns 1.0 for a target with nothing usable captured yet (the first hour is
    an unbounded improvement) and clamps into ``[0, 1]``. Pure — no ephemeris, no
    astropy — so the "how much would this help?" half is testable on its own.
    """
    t_h = max(0.0, float(total_exposure_s or 0.0)) / 3600.0
    h = max(0.0, float(extra_hours))
    if h <= 0.0:
        return 0.0
    if t_h <= 0.0:
        return 1.0
    return float(np.clip(1.0 - math.sqrt(t_h / (t_h + h)), 0.0, 1.0))


def _depth_component(total_exposure_s: float) -> float:
    """0..1 "would more subs clearly help?" term (see ``noise_gain_from_more_time``)."""
    return _depth_component_of_gain(noise_gain_from_more_time(total_exposure_s))


def _depth_component_of_gain(gain: float) -> float:
    """:func:`_depth_component` for a gain already computed (per panel, on a mosaic)."""
    return float(np.clip(gain / _WORTHWHILE_NOISE_GAIN, 0.0, 1.0))


def _panel_depth_fulls(field_fulls: float | None,
                       depth_fulls: float | None) -> float | None:
    """The divisor that turns a target total into what a typical part of it holds.

    ``field_fulls`` (an area ratio) is a canvas **mean**: exact for an evenly
    shot raster, but a grown mosaic (2x2 for six hours, then a 3x3 for one) or a
    deep single field merged with a thin raster has most of its picture far
    below it — the planner quoted "about 55 min on a typical part" over a picture
    whose median pixel holds 13. ``depth_fulls`` is the measured counterpart
    (``n_frames_used ÷ coverage_median_depth`` of the same run), so where the
    canvas spans more than one field and the run carries it, it wins.

    A single field, and an older run with no median recorded, return
    ``field_fulls`` unchanged — so every sentence and score on those rows is
    byte-for-byte what it was. A ``depth_fulls`` below one would claim a typical
    pixel holds *more* than every sub ever taken; it is refused the same way.
    """
    if not _spans_more_than_one_field(field_fulls):
        return field_fulls
    if depth_fulls is None:
        return field_fulls
    try:
        d = float(depth_fulls)
    except (TypeError, ValueError):
        return field_fulls
    if not math.isfinite(d) or d < 1.0:
        return field_fulls
    return d


def _panel_noise_gain(total_exposure_s: float, field_fulls: float | None,
                      depth_fulls: float | None,
                      extra_hours: float = _EXTRA_HOURS) -> float:
    """:func:`noise_gain_from_more_time`, read for a typical part of a mosaic.

    Another hour spread over a canvas of ``F`` fields of sky reaches each patch
    as ``h/F``; the patch already holds ``T/D`` (``D`` from
    :func:`_panel_depth_fulls`). On an evenly shot raster ``D ≈ F`` and the
    ``F`` cancels — the figure is exactly the whole-target one, and with no
    measured ``D`` it is that figure by construction. On an uneven raster it
    does not cancel: a grown 3x3 whose typical patch holds 13 min gains far
    more from an hour than its total says, and the total had been sinking it
    to the bottom of "Worth more time".
    """
    scale = _panel_depth_fulls(field_fulls, depth_fulls)
    # Compared by identity, not ``==``: a NaN scale is "one field" too, and NaN
    # never equals itself.
    if scale is None or scale is field_fulls:
        return noise_gain_from_more_time(total_exposure_s, extra_hours)
    have_s = max(0.0, float(total_exposure_s or 0.0)) / scale
    return noise_gain_from_more_time(have_s, extra_hours / float(field_fulls))


def _sky_component(altitude_now_deg: float | None, minutes_left: float,
                   min_altitude_deg: float) -> float:
    """0..1 "is it worth pointing at *now*?" term.

    Half altitude (how high it is at this moment, ramped from the usable floor to
    the 70° above which a small scope gains nothing more) and half remaining
    window (how much of tonight's darkness it still clears the floor for, capped
    at a full session). Zero when it is below the floor now, or when there isn't
    enough sky left to be worth starting.
    """
    if minutes_left < _MIN_USEFUL_MINUTES:
        return 0.0
    if altitude_now_deg is None or altitude_now_deg < min_altitude_deg:
        return 0.0
    alt_cap = 70.0
    if min_altitude_deg >= alt_cap:
        alt_component = 1.0
    else:
        alt_component = float(np.clip(
            (altitude_now_deg - min_altitude_deg) / (alt_cap - min_altitude_deg),
            0.0, 1.0))
    window_component = float(np.clip(minutes_left / _FULL_SESSION_MINUTES, 0.0, 1.0))
    return 0.5 * alt_component + 0.5 * window_component


def _hours_phrase(hours: float) -> str:
    """"45 min" / "1 h 20 m" / "6 h" — a duration a beginner reads at a glance."""
    total_min = int(round(max(0.0, hours) * 60.0))
    if total_min < 60:
        return f"{total_min} min"
    h, m = divmod(total_min, 60)
    return f"{h} h" if m == 0 else f"{h} h {m} m"


@dataclass
class TonightPick:
    """One of the user's own targets, judged as "worth pointing at right now"."""

    safe: str
    name: str
    ra_deg: float
    dec_deg: float
    # Altitude at the moment the ranking was made. None when no location is known
    # (the depth-only fallback) — never a fabricated number.
    altitude_now_deg: float | None
    # Usable dark minutes left tonight during which it clears the altitude floor.
    minutes_usable_left: float
    hours_captured: float
    frames_accepted: int
    # Fractional noise cut one more hour would buy (see ``noise_gain_from_more_time``).
    noise_gain: float
    score: float
    # One plain-language sentence the UI can show verbatim.
    reason: str
    # How many single-frame field-fulls of sky this target's newest stack covers
    # (:mod:`webapp.field_fulls`), carried straight through from
    # :attr:`LibraryTarget.field_fulls` so ``reason`` can read ``hours_captured``
    # **per panel** instead of per target.
    #
    # The sentence is rendered server-side and both cards that show it print it
    # verbatim (``PointHereTonightCard``, ``WorthMoreTimeList``), so neither
    # could correct a target total on its own — and on the owner's rasters the
    # two differ by one to two orders of magnitude. Served alongside the
    # corrected sentence rather than instead of it, the way every other surface
    # of this correction carries the scale it was made with.
    #
    # ``None`` for a target with no stacked picture yet, for a single field, and
    # on an older backend — the sentence then quotes the total, exactly as it
    # always did. It is annotation only: the ranking, the score and the
    # noise-cut percentage never read it (see :func:`_depth_sentence` on why the
    # percentage is already per panel).
    field_fulls: float | None = None


@dataclass
class TonightNow:
    """The "best use of your scope right now" answer for one observer."""

    generated_utc: str
    # None when no observer location could be resolved — the picks are then ranked
    # on depth alone and say so.
    observer: dict | None
    # Whether ``generated_utc`` falls inside tonight's astronomical darkness.
    dark_now: bool
    # Usable darkness left tonight in minutes (0 when unknown / none).
    dark_minutes_left: float
    min_altitude_deg: float
    picks: list[TonightPick] = field(default_factory=list)
    # Why the picks carry no placement, said **once** for the whole answer, or
    # None on the ordinary placed path. It used to be appended to every pick's
    # ``reason`` instead, so a three-pick card printed "Set your location in
    # Settings…" three times under a subtitle that had already said it. The
    # sentence is per-*answer*, not per-target, so it belongs here.
    note: str | None = None


def _altitudes_at(ras_deg, decs_deg, observer: Observer, when_utc: datetime):  # noqa: ANN001, ANN202
    """Altitude (deg) of each target at one instant — the "right now" read."""
    from astropy import units as u
    from astropy.coordinates import AltAz, SkyCoord
    from astropy.time import Time

    t = Time(when_utc.astimezone(timezone.utc).replace(tzinfo=None), scale="utc")
    frame = AltAz(obstime=t, location=observer.earth_location())
    coords = SkyCoord(ra=np.asarray(ras_deg) * u.deg,
                      dec=np.asarray(decs_deg) * u.deg, frame="icrs")
    return np.atleast_1d(np.asarray(coords.transform_to(frame).alt.deg, dtype=float))


def rank_targets_now(
    observer: Observer | None,
    when_utc: datetime,
    library_targets: list[LibraryTarget],
    *,
    min_altitude_deg: float = 30.0,
    horizon: HorizonProfile | None = None,
    limit: int = 3,
) -> TonightNow:
    """Rank the user's *own* targets by "worth pointing at right now".

    The score is ``sky × depth``: how well-placed the target is at this moment
    (:func:`_sky_component` — altitude now, and how much usable darkness it has
    left tonight) multiplied by how much another hour would actually buy
    (:func:`_depth_component`, from the √N noise maths). Both terms matter, and
    multiplying means a target that fails either one drops out rather than being
    averaged up by the other: an already-deep target that's beautifully placed
    isn't tonight's best use of the scope, and neither is a barely-started one
    that's below the trees.

    Degrades rather than erroring:

    * **No observer location** (a fresh install with nothing configured and no
      SITELAT in any header) → the sky term is unavailable, so the list is ranked
      on depth alone, ``altitude_now_deg`` stays ``None``, and each reason says the
      placement isn't known. That's still the useful half of the answer.
    * **No darkness tonight** (high-latitude summer) → the same depth-only
      ranking with ``dark_now`` false.
    * **Before tonight's darkness starts** → ranks against the *whole* coming
      window (there's no "now" altitude worth quoting yet, so the target's best
      altitude in that window is used).

    Read-only and additive: it never starts a capture, changes a setting, or
    writes anything. Returns at most ``limit`` picks, best first, and drops any
    target that scores 0 (below the floor, no usable sky left, or nothing to gain)
    so the caller can simply hide the surface when the list is empty.
    """
    _configure_iers_offline()
    now = when_utc.astimezone(timezone.utc)
    usable = [t for t in library_targets
              if t.ra_deg is not None and t.dec_deg is not None]

    plan = TonightNow(
        generated_utc=now.isoformat(),
        observer=asdict(observer) if observer is not None else None,
        dark_now=False,
        dark_minutes_left=0.0,
        min_altitude_deg=float(min_altitude_deg),
    )
    if not usable:
        return plan

    window = _find_dark_window(observer, now) if observer is not None else None
    if observer is None or window is None:
        # Two different "we can't place these" cases, and the copy must say which:
        # no site configured (fixable in Settings) vs no astronomical darkness at
        # all tonight (high-latitude summer — nothing the user can do about it).
        plan.note = ("Set your location in Settings and this can also tell you "
                     "whether it's up right now."
                     if observer is None else
                     "There's no astronomical darkness where you are tonight, so "
                     "this can't say what's well-placed.")
        plan.picks = _depth_only_picks(usable, limit)
        return plan

    # The part of tonight's darkness that is still ahead. Before dusk this is the
    # whole window ("here's what tonight is for"); mid-night it's what's left.
    rem_start = max(window.start, now)
    plan.dark_now = window.start <= now <= window.end
    plan.dark_minutes_left = round(
        max(0.0, (window.end - rem_start).total_seconds() / 60.0), 1)
    if plan.dark_minutes_left < _MIN_USEFUL_MINUTES:
        return plan  # Night's over (or all but) — nothing worth starting.

    remaining = DarkWindow(start=rem_start, end=window.end,
                           sun_alt_threshold_deg=window.sun_alt_threshold_deg)
    illum = moon_illumination(now)
    ras = [float(t.ra_deg) for t in usable]
    decs = [float(t.dec_deg) for t in usable]
    obs = _observability_batch(ras, decs, observer, remaining, min_altitude_deg,
                               illum, horizon=horizon)
    # "Right now" altitude only means something once it's actually dark; before
    # dusk quote the best altitude the target reaches in the coming window instead.
    alts = _altitudes_at(ras, decs, observer, now) if plan.dark_now else None

    picks: list[TonightPick] = []
    for i, (t, o) in enumerate(zip(usable, obs, strict=True)):
        alt_now = float(alts[i]) if alts is not None else o.max_altitude_deg
        # The same Moon penalty ``/tonight`` applies, so the two surfaces can't
        # disagree: recommending a faint target sitting beside a full Moon over
        # one in clean sky is exactly the advice that loses a beginner's trust.
        spoil = moon_penalty(o.moon_separation_deg, illum,
                             1.0 if o.moon_up_fraction is None else o.moon_up_fraction)
        sky = _sky_component(alt_now, o.minutes_above_min_alt,
                             min_altitude_deg) * (1.0 - spoil)
        gain = _panel_noise_gain(t.total_exposure_s, t.field_fulls, t.depth_fulls)
        depth = _depth_component_of_gain(gain)
        score = round(100.0 * sky * depth, 1)
        if score <= 0.0:
            continue
        hours = max(0.0, float(t.total_exposure_s or 0.0)) / 3600.0
        picks.append(TonightPick(
            safe=t.safe, name=t.name, ra_deg=float(t.ra_deg), dec_deg=float(t.dec_deg),
            altitude_now_deg=round(alt_now, 1),
            minutes_usable_left=o.minutes_above_min_alt,
            hours_captured=round(hours, 2),
            frames_accepted=int(t.frames_accepted or 0),
            noise_gain=round(gain, 3),
            score=score,
            reason=_pick_reason(t.name, alt_now, o.minutes_above_min_alt, hours,
                                gain, placed_now=plan.dark_now, moon_spoil=spoil,
                                field_fulls=t.field_fulls,
                                depth_fulls=t.depth_fulls),
            field_fulls=t.field_fulls,
        ))
    picks.sort(key=lambda p: (-p.score, -(p.altitude_now_deg or 0.0)))
    plan.picks = picks[:max(0, int(limit))]
    return plan


def _depth_only_picks(targets: list[LibraryTarget], limit: int) -> list[TonightPick]:
    """Rank on "would more subs help?" alone — the no-location / no-darkness path.

    Honest about what it doesn't know: ``altitude_now_deg`` stays ``None`` rather
    than implying the target is up. *Why* it can't be placed is one sentence about
    the whole answer, so it lives on :attr:`TonightNow.note` and is said once —
    each pick's ``reason`` stays about that pick.
    """
    picks: list[TonightPick] = []
    for t in targets:
        gain = _panel_noise_gain(t.total_exposure_s, t.field_fulls, t.depth_fulls)
        depth = _depth_component_of_gain(gain)
        if depth <= 0.0:
            continue
        hours = max(0.0, float(t.total_exposure_s or 0.0)) / 3600.0
        picks.append(TonightPick(
            safe=t.safe, name=t.name, ra_deg=float(t.ra_deg), dec_deg=float(t.dec_deg),
            altitude_now_deg=None,
            minutes_usable_left=0.0,
            hours_captured=round(hours, 2),
            frames_accepted=int(t.frames_accepted or 0),
            noise_gain=round(gain, 3),
            score=round(100.0 * depth, 1),
            # No subject: this sentence is the whole reason, rendered on both
            # cards directly beneath the target's own name, so naming it here
            # printed a long catalogue name twice one line apart.
            reason=_depth_sentence(hours, None, gain,
                                   field_fulls=t.field_fulls,
                                   depth_fulls=t.depth_fulls),
            field_fulls=t.field_fulls,
        ))
    # Break the tie on the *unsaturated* gain, so the order agrees with the
    # sentence both cards print above it ("ranked by how much another hour on
    # each would improve it") and with the percentage each row prints.
    #
    # This is not a nicety: ``_depth_component`` saturates at
    # ``_WORTHWHILE_NOISE_GAIN`` (15 %), which every target under ~2.6 h of
    # integration clears — i.e. most of a beginner's library — so on this path
    # *every* pick scores exactly 100.0 and the tiebreak is the whole ranking.
    # Sorting it by ``-hours_captured`` put the deepest target on top, which is
    # the target that gains least: the sample library listed "another hour would
    # cut its noise about 77 %" above "about 87 %". The saturation exists to stop
    # an empty target dominating a *well-placed* one on the ``sky x depth`` path
    # above, where the sky term still separates them; here there is no sky term,
    # so the honest order is the one the number names.
    picks.sort(key=lambda p: (-p.score, -p.noise_gain, p.hours_captured, p.safe))
    return picks[:max(0, int(limit))]


# Above this share of the score lost to the Moon, say so — below it the Moon is a
# detail the beginner doesn't need in a one-sentence recommendation.
_MOON_WORTH_MENTIONING = 0.12


def _pick_reason(name: str, altitude_deg: float, minutes_left: float,
                 hours_captured: float, gain: float, *, placed_now: bool,
                 moon_spoil: float = 0.0,
                 field_fulls: float | None = None,
                 depth_fulls: float | None = None) -> str:
    """The one plain-language sentence the card shows — no jargon, no numbers the
    user can't act on.

    ``field_fulls`` reaches only the "what you already have" clause, and only to
    read it per panel on a mosaic — see :func:`_have_phrase`.
    """
    where = (f"{name} is {round(altitude_deg)}° up right now" if placed_now
             else f"{name} climbs to {round(altitude_deg)}° tonight")
    window = _hours_phrase(minutes_left / 60.0)
    depth = _depth_sentence(hours_captured, "it", gain, capitalise=False,
                            field_fulls=field_fulls, depth_fulls=depth_fulls)
    moon = (" The Moon is fairly close to it tonight, so expect a brighter sky."
            if moon_spoil >= _MOON_WORTH_MENTIONING else "")
    return (f"{where} and stays shootable for another {window}. "
            f"So far {depth}{moon}")


# The per-panel vocabulary, for the one clause in this module that describes a
# *part* of a canvas rather than the whole of it. The arithmetic is
# :func:`seestack.portfolio.per_pixel_total` — imported, never re-derived, so the
# clamp that refuses a scale below 1.0 has exactly one definition — and these are
# the two *words* that go with it, mirrored from
# ``frontend/src/components/target/perPixel`` (``A_TYPICAL_PART`` and
# ``fieldsOfSkyLabel``) and pinned against it by
# ``tests/test_per_panel_phrase_mirror.py``. The planner's sentence and the
# closing card's sentence describe the same quantity about the same target, so
# they must not become two dialects of it.
#
# "A typical part", never "each part": the figure is a canvas mean, and a mosaic
# with one deep panel and eight thin ones has pixels on both sides of it (the
# full argument is in ``perPixel.ts``).
_A_TYPICAL_PART = "a typical part"


def _spans_more_than_one_field(field_fulls: float | None) -> bool:
    """True when a target total and its per-panel share are different numbers, so
    a sentence about "what you have" has to say which of the two it means.

    Asked *through* :func:`per_pixel_total` rather than by repeating its three
    conditions, because they are the same question: a scale that divides a total
    is exactly a scale that makes the total and a part differ. Missing,
    non-finite and ``<= 1.0`` therefore all read as a single field — which is
    every single-field target and every older row that carries no scale.
    """
    return per_pixel_total(1.0, field_fulls) < 1.0


def _fields_of_sky_phrase(field_fulls: float | None) -> str:
    """"about 4 fields of sky" — how much sky the canvas spans, for the clause
    that has to explain why a total and a depth differ.

    Rounded to a whole field, because the precision would read as a measurement
    rather than the rough scale it is — and **just over one field is said in
    words rather than rounded up to two**, exactly as ``fieldsOfSkyLabel`` does
    it in the browser (the two phrases are mirrored by hand and pinned by
    ``tests/test_per_panel_phrase_mirror.py``). The old floor of 2 stated a
    false count of fields on a canvas spanning 1.2 — one pointing with a
    night's drift — which observer issue #1095 measured on 46 of the owner's 50
    single-field pictures. Only reached from behind
    :func:`_spans_more_than_one_field`, so the value is a finite float above 1
    and needs no second clamp.
    """
    fulls = float(field_fulls or 1.0)
    if fulls < 1.5:
        return "a little over one field of sky"
    return f"about {round(fulls)} fields of sky"


def _have_phrase(hours: float, subject: str | None, *,
                 capitalise: bool = True,
                 field_fulls: float | None = None,
                 depth_fulls: float | None = None) -> str:
    """"You've got 45 min on M 31" — or, under a minute, words instead of a "0 min"
    that reads as a bug rather than a fact.

    ``subject`` is ``None`` where the sentence is rendered directly under the
    target's own name (the depth-only picks on the Dashboard's "Worth more time"
    card and the Tonight page's list), so naming it again would print a long
    catalogue name twice, one line apart: *"Sample: Orion Nebula (M42)"* over
    *"You've got 1 min on Sample: Orion Nebula (M42) — …"*. The placed path
    already avoids this the other way round — :func:`_pick_reason` passes
    ``"it"`` because its own opening clause has just said the name.

    **On a mosaic a target total is not "what you have", and the error runs the
    flattering way.** ``field_fulls`` is how many single-frame field-fulls of sky
    the target's newest canvas covers (:attr:`LibraryTarget.field_fulls`,
    :mod:`webapp.field_fulls`). The subs are spread across the raster, so the
    total describes the *sum* of the picture while this clause is read as a claim
    about a patch of it: 10 h is 2.5 h a panel on a 2x2 and, on the 12x8 rasters
    the owner shoots, about six minutes. Without the scale a 12x8 and a single
    field with the same total read the **byte-identical** "you've got 10 h so
    far" on two cards the app shows unasked, and the mosaic — the one actually
    worth another hour — reads as the finished one.

    So where the canvas spans more than one field this leads with the per-panel
    figure and keeps every fact it carried, in the idiom
    :func:`season_closing`'s card already uses: the depth first (what the
    decision needs), the total in parentheses (so the line never looks like the
    app has lost hours the Target page plainly shows), and the scale named. Same
    correction, same words, seventh surface — not a seventh definition.

    A single field, a target with no stacked picture, and an older row that
    carries no scale are **byte-for-byte** what they always were:
    :func:`_spans_more_than_one_field` reads a missing or sub-unity figure as one
    field, and a scale under one would *inflate* the apparent depth, which is the
    direction that hides the bug.
    """
    if hours <= 0.0:
        text = ("you haven't captured anything here yet" if subject is None
                else f"you haven't captured any of {subject} yet")
    elif _spans_more_than_one_field(field_fulls):
        total_s = hours * 3600.0
        # The measured median where the run has one (:func:`_panel_depth_fulls`):
        # the area ratio is a canvas mean, which an uneven raster lifts far
        # above what a typical part holds.
        panel_s = per_pixel_total(total_s,
                                  _panel_depth_fulls(field_fulls, depth_fulls))
        # ``subject or "it"``: the mosaic clause has to name *a part of* something,
        # and where the sentence is rendered under the target's own name "of it"
        # is the pronoun the closing card uses for the same reason.
        part = f"{_A_TYPICAL_PART} of {subject or 'it'}"
        spread = (f" ({format_duration(total_s)} in total, spread over "
                  f"{_fields_of_sky_phrase(field_fulls)})")
        if panel_s < 60.0:
            # The under-a-minute guard below, asked of the number this clause
            # actually quotes: on a 96-field raster a total that clears a minute
            # is a panel that does not, and "about 1 s" is the "0 min" this
            # function exists to avoid. The total still goes in the parentheses,
            # so nothing the line carried is lost.
            text = f"you've barely started on {part}{spread}"
        elif subject is None:
            text = (f"you've got about {format_duration(panel_s)} on {part} "
                    f"so far{spread}")
        else:
            text = f"you've got about {format_duration(panel_s)} on {part}{spread}"
    elif hours * 60.0 < 1.0:
        text = ("you've barely started" if subject is None
                else f"you've barely started on {subject}")
    elif subject is None:
        text = f"you've got {format_duration(hours * 3600.0)} so far"
    else:
        # The app's one integration-time vocabulary (`sharecard.format_duration`,
        # which is what `formatIntegration` says in the browser), not the window
        # countdown's `_hours_phrase` above it. This clause and the Target page's
        # readiness card describe the *same* number — how much light this target
        # has — and used to disagree on how to say it ("1 h 20 m" here against
        # "1.3 h" there). The window really is a different quantity (when to stop
        # tonight), so it keeps its own minutes-precise wording.
        text = f"you've got {format_duration(hours * 3600.0)} on {subject}"
    return text[0].upper() + text[1:] if capitalise else text


def _depth_sentence(hours: float, subject: str | None, gain: float, *,
                    capitalise: bool = True,
                    field_fulls: float | None = None,
                    depth_fulls: float | None = None) -> str:
    """"You've got 45 min on M 31 — another hour would cut its noise about 33%."

    One sentence, both halves: what the user has, and what one more hour buys.
    The percentage is only printed where it *means* something, because
    :func:`noise_gain_from_more_time` is a **ranking** score first and a figure
    second, and at both ends of the curve the figure it returns is not a sentence
    a beginner should be shown:

    * **Nothing captured yet** — the helper returns 1.0 ("the first hour is an
      unbounded improvement", which is the right thing to *sort* on), but printed
      it read *"another hour would cut its noise about 100%"*: an hour does not
      remove all the noise, and "another" is the wrong word for someone who has
      none. The frontend's ``readiness.noiseReductionHint`` already stays silent
      at zero integration; the planner claimed 100%.
    * **Very deeply integrated** — past roughly 200 h one more hour rounds to
      zero, so the same sentence claimed *"about 0%"*, which reads as a bug
      rather than the (true, useful) "you're done here".

    Both ends now say the honest thing in words instead of a number.

    ``field_fulls`` / ``depth_fulls`` scale only the *have* half
    (:func:`_have_phrase`); ``gain`` arrives already per panel from
    :func:`_panel_noise_gain`. An extra hour on an ``F``-field mosaic reaches
    each patch of sky as ``h/F``; on an *evenly* shot raster each patch already
    holds ``T/F``, the ``F`` cancels, and the figure is exactly the one
    :func:`noise_gain_from_more_time` computes from the totals (which is why
    :func:`season_closing` annotates its rows with the scale rather than
    rescaling the key it ranks by). On an uneven raster the measured median
    ``T/D`` replaces ``T/F`` and the cancellation no longer holds.
    """
    have = _have_phrase(hours, subject, capitalise=capitalise,
                        field_fulls=field_fulls, depth_fulls=depth_fulls)
    if hours <= 0.0:
        return f"{have} — its first hour will do more for it than any hour after."
    pct = round(gain * 100)
    if pct <= 0:
        return f"{have} — it's as deep as another hour can meaningfully make it."
    return f"{have} — another hour would cut its noise about {pct}%."
