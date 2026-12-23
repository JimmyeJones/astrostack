// Tiny typed fetch wrapper around the AstroStack API.

import type { SkyImage, SkyStar } from "../sky/projection";
import type { SiteUnknownReason } from "../siteUnknown";
import type { UniverseData } from "../sky/universe";

/** One target whose most recent stack attempt failed (see webapp/stackfailure.py).
 *  `unattended` means it failed on the walk-away path, where nobody read it. */
export interface StackFailure {
  safe: string;
  name: string;
  message: string;
  kind?: string | null;
  when_utc?: string | null;
  unattended?: boolean;
}

export interface StackFailuresData {
  failures: StackFailure[];
}

export interface SkyData {
  stars: SkyStar[];
  images: SkyImage[];
}

export interface PlannedTarget {
  id: string;
  name: string;
  ra_deg: number;
  dec_deg: number;
  type: string;
  con: string;
  already_targeted: boolean;
  max_altitude_deg: number;
  transit_utc: string | null;
  minutes_above_min_alt: number;
  moon_separation_deg: number;
  score: number;
  // Share (0..1) of this target's usable window the Moon is above the horizon —
  // the overlap that weights its Moon penalty. Lets the UI explain why a
  // bright-Moon night still ranked a target well (the Moon was down while it was
  // up). null/absent when the target has no usable window or on an older backend.
  moon_up_fraction?: number | null;
  // Clock bounds (UTC ISO) of when the target is actually shootable tonight — the
  // first/last moment it clears the floor — complementing the peak transit time.
  // null/absent when never usable or on an older backend.
  usable_start_utc?: string | null;
  usable_end_utc?: string | null;
  target_safe: string | null;
  frames_accepted: number | null;
  total_exposure_s: number | null;
  // The user's own integration goal for this target (seconds), when they set one
  // — so this row's readiness hint uses the same goal as the Target page and the
  // Dashboard overview. null/absent for a catalog row, for a target with no goal
  // set, and on an older backend; the per-object-type default then applies.
  goal_s?: number | null;
  // This target's recent productive pace (median kept integration per clear
  // night, seconds), so the row can say how many more clear nights would finish
  // it instead of only that it's "Nearly there". null/absent for a catalog row,
  // for a target without enough night history, and on an older backend.
  recent_pace_s?: number | null;
  // How many single-frame field-fulls of sky this target's newest stack
  // covers — 1.0 for a single field, ~4.0 for a 2×2 no-overlap mosaic. Lets
  // the row's readiness hint scale the per-object-type goal by the panel
  // count, so a four-panel mosaic at 1 h/panel is judged against 4 × 4 h
  // rather than told "Plenty — try something new" at a quarter of the light
  // it needs. null/absent for a catalog row, for a target with no stacked
  // picture yet, and on an older backend — the readiness code then falls back
  // to the un-scaled goal (today's behaviour).
  field_fulls?: number | null;
  /** The measured counterpart of `field_fulls`: the newest run's
   * `n_frames_used ÷ coverage_median_depth`, what a *typical part* of the
   * picture holds. Readiness scales its goal by it (`perPixel.typicalPartFulls`)
   * because `field_fulls` is an area ratio — a canvas mean a grown mosaic lifts
   * far above its median pixel. Absent / null on a single field, an older run
   * with no median and an older backend; `field_fulls` then stands. */
  depth_fulls?: number | null;
  // "Will it fit in one Seestar frame?" — major-axis size (arcmin) and the
  // verdict, for any row the bundled catalog has a size for. **Library rows
  // carry it too**: the verdict is about the object, not about how far along
  // the owner is, and mosaic mode is set on the scope before a session. Absent
  // when the object has no vetted size, when the target is already being shot
  // as a mosaic (which has answered the question), and on older backends. See
  // FramingHint.
  size_arcmin?: number | null;
  framing?: FramingHint | null;
  // The panel grid this object needs, for one bigger than a single frame;
  // absent/null when it fits, has no vetted size, or is already a mosaic (older
  // backends omit it — treat as "nothing to say").
  mosaic?: MosaicPlan | null;
  // On a single field of an object the library also holds as a mosaic, that
  // mosaic's name — so the framing badge points at the picture being built
  // instead of prescribing it. Absent on catalog rows and older backends.
  mosaic_companion?: string | null;
  // "How hard is this target for a Seestar?" — easy/moderate/challenging, for
  // any row the vetted table/type-rule has a verdict for, already-shot ones
  // included (the same object must not lose its verdict the moment you start
  // shooting it). Absent for un-vetted objects and on older backends (treat as
  // "no verdict").
  difficulty?: DifficultyHint | null;
  // "Last time it landed off-centre — nudge about 1.0° south before you start."
  // The framing advice from this target's newest picture, brought forward to the
  // screen you read while pointing the scope (the card that says it today is
  // read the morning after). null/absent for a catalog row, for a picture that
  // framed well, and on an older backend — never a guessed direction.
  recentre_nudge?: StackRecentreNudge | null;
}

/** One of the user's own targets, judged as "worth pointing at right now". */
export interface TonightPick {
  safe: string;
  name: string;
  ra_deg: number;
  dec_deg: number;
  // Altitude at the moment the ranking was made; null when no location is known
  // (the depth-only fallback) rather than a fabricated number.
  altitude_now_deg: number | null;
  minutes_usable_left: number;
  hours_captured: number;
  frames_accepted: number;
  // Fractional noise cut one more hour of subs would buy (0..1).
  noise_gain: number;
  score: number;
  // One plain-language sentence, shown verbatim.
  reason: string;
  // How many single-frame field-fulls of sky this target's newest stack covers
  // (`webapp/field_fulls.py`) — the scale `reason`'s "what you already have on
  // it" clause was written with.
  //
  // The sentence is built server-side and both cards print it verbatim, so the
  // correction cannot happen here; this is served alongside it so a surface that
  // wants the figure itself need not re-derive it, exactly as `ClosingTarget`
  // carries it. `null`/absent on a single field, on a target with no stacked
  // picture, and on an older backend — the sentence then quotes the total.
  field_fulls?: number | null;
}

/** `GET /api/plan/site` — the location every planner surface is using, plus
 * what the subs' own headers say even while a typed location wins (so
 * Settings can show what "Read it from my photos" would switch to). */
export interface ObservingSite {
  location_source: "settings" | "fits" | "none";
  location_reason: SiteUnknownReason | null;
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  from_photos: { lat_deg: number; lon_deg: number } | null;
  /** The header probe's own verdict: `found`, or why it found nothing. */
  photos_reason: string;
}

/** `GET /api/plan/best-tonight` — "best use of your scope right now". */
export interface BestTonight {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  generated_utc: string;
  dark_now: boolean;
  dark_minutes_left: number;
  min_altitude_deg: number;
  picks: TonightPick[];
  // Why the picks carry no placement, for the whole answer rather than per pick
  // (it used to be repeated inside every `reason`). Absent on the ordinary placed
  // path — and on a backend too old to send it, hence optional.
  note?: string | null;
}

/** One target's showing on one night — `GET /api/plan/week`. */
export interface WeekTargetPick {
  safe: string;
  name: string;
  usable_start_utc: string | null;
  usable_end_utc: string | null;
  minutes_above_min_alt: number;
  max_altitude_deg: number;
  moon_up_fraction: number | null;
  score: number;
  // "Will it fit in one Seestar frame?", and the panel grid it needs if not —
  // the same pair a `PlannedTarget` carries, made by the same two backend calls
  // against the same measured frame. Absent when it fits, has no vetted size, is
  // already being shot as a mosaic, or on an older backend (treat as "nothing to
  // say"). Mosaic mode is set on the scope before a session, so it belongs in the
  // column that says what to point at on each of the nights ahead.
  framing?: FramingHint | null;
  mosaic?: MosaicPlan | null;
  // The same field `PlannedTarget` carries, from the same library row.
  mosaic_companion?: string | null;
}

/** One night of the week ahead, with the best-placed target on it. */
export interface WeekNight {
  // Local calendar date of the *evening* the night belongs to (YYYY-MM-DD).
  date: string;
  dark_start_utc: string;
  dark_end_utc: string;
  dark_minutes: number;
  moon_illumination: number;
  n_usable: number;
  // null when nothing of yours clears the altitude floor for long enough —
  // an honest "skip this one", not a promoted target that never rises.
  best: WeekTargetPick | null;
  // True when the night had already started when the plan was made, so
  // `dark_minutes` is the darkness *left* rather than the length of the night —
  // the planner clips an ongoing window to "now" so it never promises time that
  // has gone. Optional: an older backend omits it, and "how long is this night"
  // is the right reading of every un-flagged row.
  dark_in_progress?: boolean;
}

/** A target's single best night in the range — "M 31: Thursday". */
export interface TargetBestNight {
  safe: string;
  name: string;
  date: string;
  minutes_above_min_alt: number;
  score: number;
}

/** `GET /api/plan/week` — "which of my targets, on which night". */
export interface PlanWeek {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  generated_utc: string;
  min_altitude_deg: number;
  horizon_active: boolean;
  nights_scanned: number;
  nights: WeekNight[];
  targets: TargetBestNight[];
  // How many library targets were actually scanned vs how many could have been
  // (the scan is capped), so the card can be honest about a big library.
  n_targets_considered: number;
  n_targets_with_position: number;
  /** Targets back in the dark hours this week after two months out of reach
   * ("It's back"), soonest night first. Absent on an older backend. */
  returning?: ReturningTarget[];
}

/** One of your own targets that clears the altitude floor again this week
 * after at least two months on which it never did — read from the ephemeris,
 * never from capture dates. A row of `PlanWeek.returning`. */
export interface ReturningTarget {
  safe: string;
  name: string;
  /** Local evening date (YYYY-MM-DD) of its first usable night this week —
   * one of `PlanWeek.nights`' own dates. */
  date: string;
  minutes_above_min_alt: number;
  total_exposure_s: number;
  /** The per-part scale pair `ClosingTarget` carries, read the same way. */
  field_fulls?: number | null;
  depth_fulls?: number | null;
}

/** One of your own targets whose observing season ends soon — a row of
 * `GET /api/plan/closing`. */
export interface ClosingTarget {
  safe: string;
  name: string;
  /** Usable dark minutes on the first night of the scan — how good it is now. */
  minutes_now: number;
  /** Whole weeks until the last sampled night it is still usable on; 0 means
   * this is the last week of its season. */
  weeks_left: number;
  /** Local calendar date (YYYY-MM-DD) of that last usable sampled night. The
   * scan samples weekly, so the true last night is within a week *after* this
   * one — the number is deliberately the conservative end of that range. */
  last_night: string;
  total_exposure_s: number;
  /** Fractional noise cut one more hour would buy — the same measure "Worth
   * more time" is ranked by. */
  noise_gain: number;
  /** How many single-frame field-fulls of sky this target's newest stack covers,
   * so `total_exposure_s` can be read per *panel* rather than per target. Absent
   * / null on a single field, on a target with no stacked picture, and on an
   * older backend — the line then quotes the total, as it always did. */
  field_fulls?: number | null;
  /** The measured counterpart: the newest run's `n_frames_used ÷
   * coverage_median_depth`, what a *typical part* of the picture holds. The
   * line divides by it (`perPixel.typicalPartFulls`) because `field_fulls` is
   * an area ratio — a canvas mean that a grown mosaic lifts far above its
   * median pixel. Absent / null on a single field, an older run with no median
   * and an older backend; `field_fulls` then stands. */
  depth_fulls?: number | null;
}

/** `GET /api/plan/closing` — "shoot these before they're gone". An empty
 * `targets` is the ordinary answer (nothing is leaving) and is also what a
 * site-less install gets, so the card self-hides either way. */
export interface SeasonClosing {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  generated_utc: string;
  min_altitude_deg: number;
  horizon_weeks: number;
  /** How many of your targets are leaving in all. `targets` is bounded (the
   * card must not grow without limit), this is exact — so the headline can say
   * the true number while listing the soonest ones. Absent on an older
   * backend, where the list *is* the total. */
  n_closing?: number;
  targets: ClosingTarget[];
}

export interface NightPlan {
  location_source: "settings" | "fits" | "none";
  /** Why the location isn't known, when it isn't — see `siteUnknown.ts`. Null
   * when the site *is* known (nothing to explain) and absent on an older
   * backend, which is why every reader must cope with both. */
  location_reason?: SiteUnknownReason | null;
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  generated_utc: string;
  dark_window: {
    start_utc: string;
    end_utc: string;
    duration_minutes: number;
    sun_alt_threshold_deg: number;
  } | null;
  moon_illumination: number | null;
  // Whether the Moon is waxing (sets in the evening) or waning (rises after
  // midnight); null when no plan could be computed. Lets the UI say "Waxing
  // gibbous" vs "Waning gibbous" — the fraction alone can't tell them apart.
  moon_waxing?: boolean | null;
  // When the Moon rises/sets during tonight's dark window (concrete UTC times),
  // or that it stays up / down for the whole window. Absent/null when no dark
  // window could be computed. Complements the phase with the actual clock time.
  moon_window?: {
    rise_utc: string | null;
    set_utc: string | null;
    up_all_night: boolean;
    down_all_night: boolean;
  } | null;
  // Tonight's Moon as a **subject** rather than as interference: when it is
  // worth pointing at, and what the phase says it will look like (a full Moon is
  // the *worst* night for crater detail — sunlight comes from behind you and
  // nothing casts a shadow). Null/absent when the Moon never gets usefully high
  // tonight, when no dark window could be computed, and on an older backend —
  // the card then simply shows nothing extra. `text` carries no clock times on
  // purpose: those are composed here, in the viewer's own zone.
  moon_shoot?: {
    illumination: number;
    waxing: boolean | null;
    /** "great" | "good" | "flat" | "thin" — see `tonight.ts::moonShootLabel`. */
    level: string;
    text: string;
    start_utc: string;
    end_utc: string;
    peak_altitude_deg: number;
  } | null;
  min_altitude_deg: number;
  // True when a horizon/tree mask (Settings → Observing site) shaped the usable
  // windows, so the UI can note that low-sky obstructions were accounted for.
  horizon_active?: boolean;
  targets: PlannedTarget[];
  // This owner's *typical* clear-night output (median of the per-target paces,
  // seconds of kept integration), so a row for a target they have not started —
  // an oversized one needing a mosaic — can still say roughly how many clear
  // nights it would take. Null when no target has a measured pace yet; absent on
  // an older backend, and the clause then simply doesn't render.
  usual_pace_s?: number | null;
}

// One upcoming night a target is well-placed in a dark window — the forward-
// looking companion to the retrospective trend cards. All times are UTC ISO.
export interface NextObservingWindow {
  dark_start_utc: string;
  dark_end_utc: string;
  usable_start_utc: string | null;
  usable_end_utc: string | null;
  max_altitude_deg: number;
  minutes_above_min_alt: number;
  moon_illumination: number;
  moon_up_fraction: number | null;
  score: number;
}

export interface NextSession {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  // False when the library has no RA/Dec for this target (never solved) — the
  // card then can't say *when*, only *how much* is left.
  target_has_position: boolean;
  min_altitude_deg: number;
  nights_scanned: number;
  // The next few nights it's shootable, soonest first; empty when no location is
  // set, the target has no position, or nothing clears the floor in the horizon.
  windows: NextObservingWindow[];
}

// One not-yet-captured showpiece that's well-placed tonight — a "try something
// new" discovery suggestion (from /api/plan/suggest). Carries the friendly
// catalog blurb ("what am I looking at?") plus tonight's observability.
export interface SuggestedTarget {
  id: string;
  name: string;
  ra_deg: number;
  dec_deg: number;
  type: string;
  con: string;
  blurb: string;
  max_altitude_deg: number;
  transit_utc: string | null;
  minutes_above_min_alt: number;
  moon_separation_deg: number;
  moon_up_fraction: number | null;
  usable_start_utc: string | null;
  usable_end_utc: string | null;
  score: number;
  size_arcmin?: number | null;
  framing?: FramingHint | null;
  // The panel grid this object needs, when it's bigger than a single frame;
  // absent/null when it fits or has no vetted size (older backends omit it).
  mosaic?: MosaicPlan | null;
  // "How hard is this target for a Seestar?" — shown next to the framing hint on a
  // discovery suggestion; absent for un-vetted objects / older backends.
  difficulty?: DifficultyHint | null;
}

export interface SuggestResponse {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  min_altitude_deg: number;
  // A few famous showpieces the user hasn't captured that are up tonight,
  // best-first; empty when no location is set or nothing new is well-placed.
  suggestions: SuggestedTarget[];
  // This owner's *typical* clear-night output (median of the per-target paces,
  // seconds of kept integration), so a row for a target they have not started —
  // an oversized one needing a mosaic — can still say roughly how many clear
  // nights it would take. Null when no target has a measured pace yet; absent on
  // an older backend, and the clause then simply doesn't render.
  usual_pace_s?: number | null;
}

// One month's observability for a target (from /api/plan/best-months) — the
// building block of the "best time of year" seasonal strip. max_transit_alt_deg
// is the peak altitude *during that month's darkness* (a target that only
// culminates in daylight reads low here — exactly the point).
export interface MonthObservability {
  month: number; // 1..12
  max_transit_alt_deg: number;
  usable_dark_minutes: number;
  dark_minutes: number;
}

export interface BestMonths {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  // False when the library has no RA/Dec for this target (never solved).
  target_has_position: boolean;
  min_altitude_deg: number;
  year: number;
  // Twelve rows, month 1→12; empty when no location is set or the target has no
  // position (the strip self-hides).
  months: MonthObservability[];
}

// "Is the Moon going to wash this out tonight?" (from /api/plan/moon) — one
// honest verdict + sentence for a target, evaluated at tonight's darkest moment.
export interface MoonInterference {
  illumination: number; // 0..1 illuminated fraction of the disk tonight
  waxing: boolean;      // waxing (evening Moon) vs waning (after-midnight)
  phase_name: string;   // "Full Moon" / "waxing crescent" / …
  moon_altitude_deg: number; // < 0 ⇒ below the horizon (can't affect the shot)
  separation_deg: number;    // angular sep between the Moon and this target
  level: "good" | "ok" | "poor"; // coarse verdict
  text: string;         // one plain-language sentence for the card
  at_utc: string;       // the darkest moment used for the readout (UTC ISO)
}

export interface MoonInterferenceResponse {
  location_source: "settings" | "fits" | "none";
  observer: { lat_deg: number; lon_deg: number; elevation_m: number } | null;
  // False when the library has no RA/Dec for this target (never solved).
  target_has_position: boolean;
  // null when no location is set or the target has no position (card self-hides).
  moon: MoonInterference | null;
}

// Plain-language "why were some frames left out?" breakdown (from
/** A plain-language read on how bright the sky was on this target's most recent
 * observing night, relative to its other nights (`/frames/sky-brightness`).
 * Purely relative — the app makes no absolute sky-brightness claim. */
export interface SkyBrightnessRead {
  level: "darker" | "typical" | "brighter" | "much_brighter";
  label: string;
  text: string;
  /** ISO date (YYYY-MM-DD) of the observing night being reported. */
  night: string;
  /** How many of this target's nights the comparison is based on. */
  nights: number;
  /** That night's sky rate divided by the median night's. */
  ratio: number;
}

// /frames/reject-summary). Buckets are non-zero and pre-ordered by the server.
export interface RejectionBucket {
  key: string;
  label: string;
  count: number;
  note: string;
}
export interface RejectionSummary {
  used: number;
  dropped: number;
  dropped_fraction: number;
  // `key` names *which* verdict fired ("unsolved", "solve_timeout", "healthy",
  // "minor", "dominant:<bucket>", "mixed"), so a client can act on the advice
  // without matching on its wording. Optional: an older backend omits it, which
  // reads as "no action to offer".
  verdict: { tone: "good" | "ok" | "warn"; text: string; key?: string };
  buckets: RejectionBucket[];
}

export interface Target {
  safe_name: string;
  name: string;
  ra_deg: number | null;
  dec_deg: number | null;
  n_frames: number;
  n_frames_accepted: number;
  total_exposure_s: number;
  last_activity_utc: string | null;
  has_preview: boolean;
  notes: string | null;
  tags: string[];
  cover_stack_run_id?: number | null;
  // How many single-frame field-fulls of sky this target's newest stack
  // covers — served by the Target detail endpoint (never on the light Library
  // list) so the "Is it enough yet?" card can scale the per-object-type goal
  // by the panel count. null/absent for a target with no stack yet, on an
  // older backend, or on a list-shape response — the card then falls back to
  // the un-scaled goal (today's behaviour).
  field_fulls?: number | null;
  /** The measured counterpart of `field_fulls`: the newest run's
   * `n_frames_used ÷ coverage_median_depth`, what a *typical part* of the
   * picture holds. Readiness scales its goal by it (`perPixel.typicalPartFulls`)
   * because `field_fulls` is an area ratio — a canvas mean a grown mosaic lifts
   * far above its median pixel. Absent / null on a single field, an older run
   * with no median and an older backend; `field_fulls` then stands. */
  depth_fulls?: number | null;
  /** The mosaic of the same object the library already holds, served by the
   * Target detail endpoint for a single field only — so "shoot it in mosaic
   * mode" can point at the mosaic he has already shot. Absent / null on a
   * mosaic, when there is none, on the list endpoint and on an older backend. */
  mosaic_companion?: TargetCompanion | null;
}

/** Just enough of another target to name it and link to it. */
export interface TargetCompanion {
  safe_name: string;
  name: string;
  n_frames_accepted: number;
  total_exposure_s: number;
}

export interface MergeSuggestionTarget {
  safe: string;
  name: string;
  n_frames_accepted: number;
  total_exposure_s: number;
}

// A "these look like the same object — combine them?" suggestion: a cluster of
// ≥2 targets whose plate-solved centres agree. `targets` are ordered
// deepest-integration first, so `targets[0].safe` is the natural merge `into`.
/** What `POST /api/targets/merge` did. `pictures_kept` is the finished stacks
 *  carried out of the source folders the merge then deleted; `picture_pinned`
 *  says the merge pinned the destination's own picture as its cover, so a carried
 *  (newer, thinner) stack could not take its place. Both optional because a
 *  backend older than them simply omits the key, which must read as "unknown",
 *  never as zero or false. */
export interface MergeOutcome {
  into: string;
  frames_added: number;
  pictures_kept?: number;
  picture_pinned?: boolean;
}

export interface MergeSuggestion {
  object_name: string | null;
  center_ra_deg: number;
  center_dec_deg: number;
  max_sep_arcmin: number;
  targets: MergeSuggestionTarget[];
}

export interface CleanupSuggestion {
  safe: string;
  name: string;
  n_frames: number;
  reason:
    | "video"
    | "photo"
    | "on_device_output"
    | "temp_folder"
    | "duplicate_sub"
    | "duplicate_sub_merge"
    | "legacy_mixed_drop";
  detail: string;
  /** Only for `duplicate_sub_merge`: the base target this leftover should be
   *  combined *into*. The leftover also holds the user's own pictures or notes,
   *  so removing it would take them with it — `POST /api/targets/merge` carries
   *  them across first. Null for every other reason. */
  merge_into_safe?: string | null;
  merge_into_name?: string | null;
}

/** A folder in `incoming/` the last scan walked past and could not fully account
 *  for — named like your Seestar's own finished picture, but holding files that
 *  aren't. Remembered by the scan (`webapp/skipped_folders.py`), so the Library
 *  can show it as a standing nudge; empty on a healthy library. Distinct from
 *  the Jobs page's own per-scan `SkippedFolder`, which is parsed out of one job's
 *  result rather than fetched. */
export interface SkippedIncomingFolder {
  name: string;
  path: string;
  n_files: number;
  n_unrecognised: number;
  /** Which rule skipped it — `"device_output"` (the case above) or
   *  `"temp_folder"` (another stacking program's working folder, skipped by
   *  name at scan time). Optional: an older backend sends none, which reads as
   *  the only case it could produce. See `components/skippedFolderCopy.ts`. */
  reason?: string;
}

export interface FramingHint {
  level: "fits" | "tight" | "mosaic";
  text: string;
}

export interface LightTravel {
  distance_ly: number;
  // The friendly duration alone, e.g. "2.5 million years".
  years: string;
  // The ready-to-render sentence.
  text: string;
}

/** "How big is it, really?" — a target's span in full Moons, the one angular
 *  yardstick a non-astronomer already owns. */
export interface AngularSize {
  // The catalog major axis this was built from.
  size_arcmin: number;
  // That size in full-Moon widths, unrounded.
  moons: number;
  // A complete sentence: "In the sky it's about as wide as 6 full Moons."
  text: string;
}

/** "How big a mosaic?" — the panel grid a too-big target's span needs. */
export interface MosaicPlan {
  // Panels along the frame's long edge, and along its short edge.
  cols: number;
  rows: number;
  panels: number;
  // A complete sentence: "About a 3×2 mosaic (6 panels) covers all of it."
  text: string;
}

/** "How much of your frame does it fill?" — the to-scale numbers behind the
 *  identity card's little "here's how it fits" diagram. `frac_long`/`frac_short`
 *  are the object's major/minor axes as fractions of the frame's long/short
 *  edges, deliberately unclamped (above 1 is a real overflow the drawing shows);
 *  the field's own edges ride along so the drawing gets the frame's shape right. */
export interface FieldFill {
  frac_long: number;
  frac_short: number;
  field_long_arcmin: number;
  field_short_arcmin: number;
  // A complete sentence: "It spans about 35% of your frame's width."
  text: string;
}

export interface DifficultyHint {
  level: "easy" | "moderate" | "challenging";
  // One-word badge text, e.g. "Easy".
  label: string;
  text: string;
  // True when the verdict is the hand-curated per-object one rather than the
  // "star clusters and star fields are uniformly easy" type rule — i.e. when it
  // knows something about *this* object that its type does not. The badge reads
  // the same either way; the integration goal only moves on the curated kind
  // (see `goalDifficultyFactor` in `readiness.ts`). Optional: an older backend
  // omits it, which reads as the type rule and leaves the goal untouched.
  curated?: boolean;
}

export interface ObjectInfo {
  id: string;
  name: string;
  type: string;
  constellation: string;
  constellation_abbr: string;
  ra_deg: number;
  dec_deg: number;
  matched_by: "name" | "coords";
  // Major-axis size (arcmin) and the "will it fit in one frame?" verdict, when
  // the catalog records a size for this object; absent otherwise (older backends
  // omit both — treat as "no framing hint").
  size_arcmin?: number | null;
  framing?: FramingHint | null;
  // The panel grid this object needs, for one bigger than a single frame;
  // absent/null when it fits or has no vetted size (older backends omit it —
  // treat as "nothing to say").
  mosaic?: MosaicPlan | null;
  // "How much of the frame does it fill?" — the to-scale numbers for the little
  // diagram beside the framing sentence; absent/null when there is no vetted
  // size (older backends omit it — the card simply draws nothing).
  field_fill?: FieldFill | null;
  // A plain-language, beginner-friendly one-liner about the object ("what am I
  // looking at?"), for the popular targets; absent/"" when the catalog has none
  // (older backends omit it — the card reads fine from type + constellation).
  blurb?: string;
  // "How hard is this target for a Seestar?" — easy/moderate/challenging plus one
  // honest sentence, for the vetted popular objects; absent/null otherwise (older
  // backends omit it — treat as "no difficulty verdict").
  difficulty?: DifficultyHint | null;
  // Which per-frame background-flatten mode suits this target, when its catalog
  // type/size say the default per-channel fit would bend into it; absent/null
  // for everything else (older backends omit it — treat as "no advice").
  background_mode_hint?: BackgroundModeHint | null;
  // "How far did you see?" — the light in this picture left N years ago, from
  // the catalog's vetted distance; absent/null for an object without one (older
  // backends omit it — the card shows nothing either way).
  light_travel?: LightTravel | null;
  // "How big is it, really?" — the object's span in full Moons; absent/null
  // when the catalog has no vetted size or the object is too small for the
  // comparison to help (older backends omit it — the card shows nothing).
  angular_size?: AngularSize | null;
  // Which family a nebula's glow belongs to — "emission" | "reflection" |
  // "both" | "unknown"; "" for everything that isn't a classified nebula. The
  // "does my colour look right?" note is built from this server-side (older
  // backends omit it).
  nebula_class?: string;
  // "This looks like M 31 — use this name?": the display name worth offering for
  // a target still called after its folder, set only when the solved centre sits
  // squarely on this object and the stored name identifies nothing.
  // Absent/null for a target that already has a recognisable name (older
  // backends omit it — the card then simply offers nothing).
  rename_to?: string | null;
}

export interface BackgroundModeHint {
  // A StackOptions.background_mode value, so the Stack form's one-click fix can
  // apply it without re-deriving the choice.
  mode: string;
  text: string;
}

export interface SessionQualityDrift {
  kind: string;
  latest_fwhm_px: number;
  baseline_fwhm_px: number;
  n_latest: number;
  n_baseline: number;
}

/** Why the last hands-off scan held this target's stack back because some of
 * its subs had no file on disk right now (`GET /api/targets/{safe}/autostack-hold`;
 * `null` when the newest scan didn't hold it). */
export interface AutoStackHold {
  offered: number;
  readable: number;
  unreadable: number;
  reason?: string | null;
  /** The **mosaic** case: the subs that can still be read are spread over the
   * panels, so the picture they would make is this many subs deep at a typical
   * pixel. 0 on a single field, on the other reasons, and against a backend that
   * predates the measurement. */
  panel_depth?: number;
  panels?: number;
  /** The other **mosaic** case: this many panels have subs but *none* readable,
   * so the stack would have left that part of the mosaic out of the picture the
   * target already has (`panels` is then the mosaic's panel count). 0 on a
   * single field, on the other reasons, and against an older backend. */
  panels_missing?: number;
  /** The same case short of zero: this many panels keep **fewer than half** of
   * their subs readable, so that part of the picture would be much grainier than
   * in the one standing. 0 wherever `panels_missing` is, and against an older
   * backend. */
  panels_thinned?: number;
  when_utc?: string | null;
}

/** Why the last hands-off scan judged this target too thin to publish
 * (`GET /api/targets/{safe}/autostack-thin-hold`; `null` when the newest scan
 * didn't hold it). `panel_depth`/`panels` are the **mosaic** case — the subs are
 * located, they are just spread over the panels, so no one part of the picture
 * is deep enough yet. Both 0 on a single field. */
export interface AutoStackThinHold {
  frames: number;
  min_frames: number;
  panel_depth: number;
  panels: number;
  when_utc?: string | null;
}

/** The newest stack is materially cleaner than the target's pinned cover
 * (`GET /api/targets/{safe}/cleanest-shot`; `null` when there's nothing to say
 * — nothing pinned, the newest already *is* the cover, or the gap is small).
 * Purely a suggestion: taking it goes through the same `setTargetCover` the
 * History page uses, and the app never swaps a cover by itself. */
export interface CleanestShot {
  run_id: number;
  cover_run_id: number;
  noise_sigma: number;
  cover_noise_sigma: number;
  percent_cleaner: number;
  n_frames_used: number;
  cover_n_frames_used: number;
  timestamp_utc: string;
}

/** The newest stack — which, with nothing pinned, *is* the cover — came out
 * materially grainier than an earlier one this target already has
 * (`GET /api/targets/{safe}/grainier-newest`; `null` when there's nothing to say
 * — something is pinned, there's no earlier stack, or the newest is the cleanest).
 * The mirror of `CleanestShot`, and mutually exclusive with it: one needs a pin,
 * this one needs none. Purely a suggestion — the app never pins by itself. */
export interface GrainierNewest {
  run_id: number;
  newest_run_id: number;
  noise_sigma: number;
  newest_noise_sigma: number;
  percent_grainier: number;
  n_frames_used: number;
  newest_n_frames_used: number;
  timestamp_utc: string;
}

export interface SessionRecap {
  n_frames: number;
  n_kept: number;
  n_set_aside: number;
  session_exposure_s: number;
  kept_exposure_s: number;
  total_kept_exposure_s: number;
  start_utc: string | null;
  end_utc: string | null;
  night_date?: string | null;
  reject_buckets: Record<string, number>;
  quality_drift: SessionQualityDrift | null;
  /** "Was the Moon washing this out?" — one plain-language sentence, present only
   *  when a bright Moon was genuinely up and close to this target while it was
   *  being shot. Null/absent on every other night (and on an older backend), so
   *  the card simply doesn't show the line. */
  moon_note?: string | null;
}

/** How the last handful of subs have been going — the rolling "is it working
 *  right now?" read behind "Tonight, live". `verdict` is one of good / mixed /
 *  poor / unknown, and `unknown` means "too few recent subs to say", never bad. */
export interface LiveConditions {
  verdict: string;
  n_recent: number;
  n_recent_kept: number;
  median_fwhm_px: number | null;
  recent_buckets: Record<string, number>;
}

/** The capture session in progress (or the trailing one, if it has gone quiet).
 *  `active` is what separates "tonight, live" from the ordinary recap. */
export interface LiveSession {
  active: boolean;
  n_frames: number;
  n_kept: number;
  n_set_aside: number;
  kept_exposure_s: number;
  session_exposure_s: number;
  total_kept_exposure_s: number;
  start_utc: string | null;
  latest_utc: string | null;
  minutes_since_latest: number | null;
  conditions: LiveConditions;
  reject_buckets: Record<string, number>;
  newest_kept_frame_id: number | null;
  goal_exposure_s: number | null;
  /** "Capture seems to have gone quiet": this session was *mid-run* and the subs
   *  stopped, judged against the cadence this target had been keeping. Narrower
   *  than `!active` — a night finished on purpose never sets it. Optional:
   *  absent on an older backend, which reads as "nothing to say". */
  quiet?: boolean;
  /** The cadence behind that verdict, in minutes between subs. */
  typical_gap_minutes?: number | null;
  /** How long the silence had to run before it was worth mentioning. */
  quiet_after_minutes?: number | null;
}

/** What re-stacking this target's newest picture would *give* the owner.
 *  A picture stacked before the app recorded when its subs were shot can never
 *  say which night it is from — and unlike the coverage share and the seam
 *  figure, that can't be healed from disk. `null` when there is nothing honest
 *  to offer, including when the subs aren't datable enough for a re-stack to
 *  fill the gap. */
export interface RestackGain {
  run_id: number;
  timestamp_utc: string;
  /** How many subs the old picture combined. */
  n_frames_used: number;
  /** How many accepted subs a re-stack would combine — the cost half. */
  n_frames_ready: number;
  missing_capture_window: boolean;
  missing_night_count: boolean;
}

/** Subs the target's **displayed** picture does not contain — accepted and
 *  located, so a re-stack would really fold them in. The one-target reading of
 *  the rule the Dashboard's "you've shot more of these" note and "Bring my
 *  pictures up to date" ask (`webapp/routers/newsubs.py::new_light_since_picture`),
 *  so the three can never name different numbers. The page used to compute this
 *  itself from the frame list — capture time against the newest `reusable` run —
 *  which on a Combined target with the merge's pin was silent while the Dashboard
 *  named the target. `null` when the picture has every sub, or the target has
 *  never been stacked. */
export interface NewLight {
  /** The genuine stack run behind the picture on the wall — the one measured. */
  run_id: number;
  timestamp_utc: string;
  /** How many subs that picture combined, i.e. what a re-stack grows *from*. */
  n_frames_used: number;
  /** How many accepted, located subs it does not contain. */
  n_new_subs: number;
}

/** Subs the app set aside on its own and later put back — *after* this target's
 *  newest picture was stacked, so the picture was made without them. The
 *  counterpart of `NewLight` above for the one thing a *count* cannot say — that a
 *  restoration is why the picture is thin. `null` when nothing came back since,
 *  which is every healthy install. */
export interface RestoredSubs {
  run_id: number;
  timestamp_utc: string;
  /** How many subs the picture on screen combined. */
  n_frames_used: number;
  /** How many came back after it was made, and are ready to stack now. */
  n_restored: number;
}

export interface HealthNote {
  kind: string;
  severity: "good" | "info";
  message: string;
  action: string | null;
}

export interface DarkSpec {
  exposure_s: number | null;
  gain: number | null;
  // The set `exposure_s` is the median of. A target is one *folder*, never one
  // exposure, so a target shot at 10 s one night and 30 s the next has a median
  // of 20 s — a length none of its subs was shot at. Optional: an older backend
  // omits it and the guide keeps its single-length wording.
  exposures_s?: number[] | null;
  // …and the same set for the gain. `gain` above is the setting the *most* subs
  // were shot at; a target shot at gain 80 and gain 200 used to report their
  // median, 140, which is not a setting any camera can be dialled to. Optional:
  // an older backend omits it and the guide keeps its single-gain wording.
  gains?: number[] | null;
}

export interface StackHealth {
  run_id: number | null;
  notes: HealthNote[];
  // The exposure/gain to shoot darks at, for the "How to add darks" guide.
  // Optional — older backends omit it (treat as no pre-filled numbers).
  dark_spec?: DarkSpec | null;
  // Whether this run's own background was measured and measured clean — the
  // same fact the uncalibrated note's wording turns on, so the guide beneath it
  // agrees about the picture above it. Optional: an older backend omits it and
  // the guide keeps its general wording.
  background_clean?: boolean | null;
}

export interface BestFrame {
  frame_id: number | null;
  captured_utc: string | null;
  fwhm_px: number | null;
  star_count: number | null;
  n_accepted: number;
}

export interface TargetNight {
  name: string;
  safe: string;
  n_frames: number;
  n_kept: number;
  n_set_aside: number;
  exposure_s: number;
  kept_exposure_s: number;
}

/** One panel of a mosaic and how much time has landed on it.
 *
 *  `row` 0 is the top (highest Dec) and `col` 0 the left (highest RA), so the
 *  grid draws North-up / East-left — the orientation every astro image is in. */
export interface MosaicPanel {
  row: number;
  col: number;
  n_frames: number;
  exposure_s: number;
  ra_deg: number;
  dec_deg: number;
}

/** "Your mosaic, panel by panel" — where a mosaic is thin.
 *
 *  `null` from the endpoint whenever the target isn't clearly a mosaic (the
 *  engine's own shared panel gate decides), so the card renders nothing at all
 *  for a single-field target. `thin` is set only when one panel is *materially*
 *  behind the rest; on an even mosaic there is nothing to point at. */
export interface MosaicDepthMap {
  panels: MosaicPanel[];
  rows: number;
  cols: number;
  median_exposure_s: number;
  thin?: MosaicPanel | null;
  text: string;
  /** The same fact as `text` in one clause, for a surface with room for a line
   *  rather than a paragraph. `null`/absent on an even mosaic (nothing to aim
   *  at) and on a backend too old to send it. */
  aim_hint?: string | null;
}

export interface NightSummary {
  start_utc: string | null;
  end_utc: string | null;
  // ISO `YYYY-MM-DD` observing night (noon-to-noon local, same bucketing as the
  // imaging calendar). Optional: an older backend doesn't send it.
  night_date?: string | null;
  n_frames: number;
  n_kept: number;
  n_set_aside: number;
  exposure_s: number;
  kept_exposure_s: number;
  median_fwhm_px: number | null;
  verdict: string; // "sharp" | "soft" | "hazy" | "" (too few measured)
  // What the verdict was measured against — the median of the target's OTHER
  // nights' median FWHMs. Optional: an older backend doesn't send it, and it is
  // null when this is the only judgeable night.
  typical_fwhm_px?: number | null;
  is_best: boolean;
  reject_buckets: Record<string, number>;
  // Set on the newest row only, when that night stopped notably earlier than
  // this target's own recent nights. Optional: an older backend doesn't send it.
  ended_early?: NightEarlyStop | null;
  // How bright and how close the Moon was while this night was shot. Optional:
  // an older backend doesn't send it, and it is null when the site or the
  // target's sky position isn't known.
  moon?: NightMoon | null;
}

/** How much the Moon washed out one capture night — the retrospective reading
 *  the "Last night" card carries for the newest session, given per night.
 *
 *  `text` is a finished sentence only on a `poor` night (a bright Moon, up and
 *  close), which is the only case the Nights card marks; `good` and `ok` rows
 *  carry the numbers and say nothing, so this can never become a nag. */
export interface NightMoon {
  /** "good" | "ok" | "poor". */
  level: string;
  /** Illuminated fraction of the Moon's disk, 0..1. */
  illumination: number;
  /** Moon altitude in degrees; below 0 it can't have affected the shot. */
  moon_altitude_deg: number;
  /** Moon-to-target angular distance, degrees. */
  separation_deg: number;
  /** The one plain-language sentence, on a "poor" night only. */
  text?: string | null;
}

/** The Dashboard "Last night" early-stop measurement, as carried on a night row
 *  of a target's own page (so without the name/safe the Dashboard needs). */
export interface NightEarlyStop {
  /** The last sub of that night, ISO 8601 UTC. */
  stopped_utc: string;
  /** How much earlier than this target's usual stop, in minutes. */
  minutes_earlier: number;
  n_nights_compared: number;
}

export interface FocusTrendPoint {
  t_utc: string;
  fwhm_px: number;
}

export interface FocusTrend {
  verdict: string; // "steady" | "softened" | "improved"
  points: FocusTrendPoint[];
  n_points: number;
  median_fwhm_px: number;
  early_fwhm_px: number;
  late_fwhm_px: number;
  start_utc: string | null;
  end_utc: string | null;
  soft_after_utc: string | null;
  // Did the target's newest genuine stack actually count worse subs less?
  // "applied" | "not_applied" | "unstacked" | "unknown" — absent from an older
  // backend, which reads as "unknown" and gets the general wording. The card's
  // "counted less in your stack" reassurance is only earned by "applied".
  weighting?: string;
}

export interface TransparencyTrendPoint {
  t_utc: string;
  transparency: number;
}

export interface TransparencyTrend {
  verdict: string; // "clear" | "degraded" | "cleared"
  points: TransparencyTrendPoint[];
  n_points: number;
  median_transparency: number;
  early_transparency: number;
  late_transparency: number;
  start_utc: string | null;
  end_utc: string | null;
  degraded_after_utc: string | null;
  // The same "did the stack really down-weight them?" datum the focus card
  // carries, for the identical promise this card makes about hazy subs.
  weighting?: string;
  // How many mosaic panels this night's subs split into (0, or absent from an
  // older backend, for the ordinary single-pointing target). A mosaic's panels
  // are different patches of sky, so their star flux differs by pointing rather
  // than by weather — non-zero means the scores above were levelled panel by
  // panel before the verdict was taken.
  n_pointings?: number;
}

export interface LibrarySessionRecap {
  n_targets: number;
  n_frames: number;
  n_kept: number;
  n_set_aside: number;
  session_exposure_s: number;
  kept_exposure_s: number;
  start_utc: string | null;
  end_utc: string | null;
  night_date?: string | null;
  targets: TargetNight[];
  reject_buckets: Record<string, number>;
  /** One target whose newest night stopped notably earlier than its own recent
   *  nights do — the morning form of the live "capture has gone quiet" note,
   *  which self-hides before the owner wakes up. Absent on an ordinary night
   *  and on an older backend, so every read site must tolerate `undefined`. */
  early_stop?: EarlyStop | null;
  /** The window the two lists below cover: the first sub of the night being
   *  recapped. Everything the pipeline finished after it happened while nobody
   *  was watching. Absent on an older backend. */
  since_utc?: string | null;
  /** Pictures the app produced inside that window, newest first, one per
   *  target. Empty on a night nothing was stacked (auto-stack off, or held). */
  new_pictures?: NewPicture[];
  /** Targets the newest hands-off scan deliberately held back. Self-clearing —
   *  it reports the newest scan only. */
  needs_look?: NeedsLook[];
  /** Targets that same scan stacked by itself. `undefined` on an older backend,
   *  which every read site must treat as "nothing to say" rather than zero. */
  auto_stacked?: number;
  /** How many of those it went on to *finish* into a picture. The gap between
   *  the two is what `autoEditNudge` reads. */
  auto_edited?: number;
}

/** One picture the app made while the owner was away. */
export interface NewPicture {
  name: string;
  safe: string;
  run_id: number;
  when_utc: string;
  n_frames: number;
  /** What that target's previous picture was made of, or null when this is its
   *  first — so "deeper than before" is only ever said when it's true. */
  previous_frames?: number | null;
}

/** One target the newest hands-off scan held back, and why. */
export interface NeedsLook {
  name: string;
  safe: string;
  /** `missing_files` — subs with no file on disk (a storage problem the app
   *  cannot fix itself); `too_thin` — too few located subs to publish yet. */
  kind: string;
  /** Subs the hold could actually have used. */
  n_frames: number;
  /** Subs that were missing, or the minimum the setting asks for. */
  n_other: number;
  /** The **mosaic** shape of a `too_thin` hold: how many subs a typical part of
   * the picture has, and how many panels they are spread over. Both 0 (or
   * absent, against an older backend) on a single field — and that is what the
   * copy must key off, because "only 9 of its subs are located, and it needs 3"
   * argues with itself on a mosaic, where every sub is located. */
  panel_depth?: number;
  panels?: number;
}

export interface EarlyStop {
  name: string;
  safe: string;
  /** The last sub of the night just gone, ISO 8601 UTC. */
  stopped_utc: string;
  /** How much earlier than this target's usual stop, in minutes. */
  minutes_earlier: number;
  n_nights_compared: number;
}

export interface TargetProgress {
  safe: string;
  name: string;
  total_exposure_s: number;
  object_type: string | null;
  goal_s: number | null;
  // Median kept integration per clear night over this target's recent nights,
  // or null when there isn't enough history to call it a pace. Optional: an
  // older backend simply doesn't send it, and the card then says nothing about
  // how many more nights a target needs.
  recent_pace_s?: number | null;
  // How many single-frame field-fulls of sky this target's newest stack
  // covers — the readiness verdict scales its per-object-type goal by this, so
  // a mosaic is judged against a per-panel depth rather than told "plenty"
  // when each panel is a fraction of the goal. null/absent for a target with
  // no stacked picture yet, or on an older backend — the card then falls back
  // to the un-scaled goal (today's behaviour).
  field_fulls?: number | null;
  /** The measured counterpart of `field_fulls`: the newest run's
   * `n_frames_used ÷ coverage_median_depth`, what a *typical part* of the
   * picture holds. Readiness scales its goal by it (`perPixel.typicalPartFulls`)
   * because `field_fulls` is an area ratio — a canvas mean a grown mosaic lifts
   * far above its median pixel. Absent / null on a single field, an older run
   * with no median and an older backend; `field_fulls` then stands. */
  depth_fulls?: number | null;
  // This target's vetted "how hard is it for a Seestar?" verdict, when the
  // bundled catalog has one. An input to the goal, not decoration: the per-type
  // goal cannot tell a bright compact galaxy from a large faint one, and the
  // curated half of this verdict is what can. null/absent for an un-vetted
  // object and on an older backend — the goal is then the plain per-type one.
  difficulty?: DifficultyHint | null;
}

export interface NightActivity {
  date: string; // observing-night date, ISO YYYY-MM-DD
  exposure_s: number;
  n_frames: number;
  targets: string[];
  // Typical star size that night (median of the subs QC measured), in pixels.
  // Optional: an older backend doesn't send it.
  median_fwhm_px?: number | null;
  n_measured?: number;
}

export interface ActivityCalendar {
  start_date: string;
  end_date: string;
  months: number;
  nights: NightActivity[];
  n_nights: number;
  total_exposure_s: number;
  nights_this_month: number;
  best_streak_nights: number;
  // "Your best night" — the window's sharpest night, or null/absent when too
  // little was measured to name one honestly (or on an older backend).
  sharpest_night?: NightActivity | null;
  // "Was last night off for you?" — present only when the most recent measured
  // night's stars came out materially fatter than the owner's own usual. Null on
  // a normal night, on a library with too little history, and on an older
  // backend — all of which read the same way: the card says nothing.
  off_night?: OffNight | null;
}

export interface OffNight {
  level: "fatter" | "much_fatter";
  label: string;
  text: string;
  night: string; // ISO date of the night being reported
  baseline_nights: number;
  ratio: number;
  median_fwhm_px: number;
  baseline_fwhm_px: number;
}

export interface SummaryTarget {
  safe: string;
  name: string;
  total_exposure_s: number;
  integration_hours: number;
  n_frames_accepted: number;
  thumbnail_url: string | null;
}

export interface LibrarySummary {
  n_targets_imaged: number;
  n_subs_kept: number;
  total_integration_s: number;
  integration_hours: number;
  first_light_utc: string | null;
  longest_target: SummaryTarget | null;
  most_imaged_target: SummaryTarget | null;
  heroes: SummaryTarget[];
  /** Finished Moon/Sun stills. They aren't library targets, so no other tally
   * here counts them — but they are pictures, and the "download all my
   * pictures" archive includes them. Optional: an older backend omits it. */
  n_finished_stills?: number;
}

/** One target whose accepted subs the library still lists but disk no longer
 * has. Part of `LibraryMissingFiles`; the list is capped worst-first, so it is
 * for *naming* a single-target outage, never for counting. */
export interface MissingFilesTarget {
  safe: string;
  name: string;
  n_missing: number;
}

/** Library-wide storage preflight: are the subs this library lists actually on
 * disk right now? An unmounted drive or an offline share takes out every target
 * at once, and the per-target note on the Target page can only speak for the
 * target you happen to be looking at. */
export interface LibraryMissingFiles {
  n_missing: number;
  n_accepted: number;
  n_targets_missing: number;
  targets: MissingFilesTarget[];
}

/** The shareable "your sky, so far" recap — the poster's own figures plus the
 * copy-paste caption to post beside it. `has_anything` is false until some light
 * has been collected, which is the card's cue to hide. */
export interface LibraryRecap {
  has_anything: boolean;
  caption: string;
  since: string;
  stats: { value: string; label: string }[];
  window_months: number;
  n_nights: number;
  n_targets: number;
  n_subs_kept: number;
  total_integration_s: number;
  top_target_name: string | null;
  top_target_integration_s: number | null;
  /** "Also shot: M 42, NGC 7000 and 5 more" — what else you pointed at, or ""
   * on a one-target library. Optional: an older backend omits it. */
  also_shot?: string;
}

/** A target seen for the first time in a given year. `safe` is null when the
 * registry no longer has it, in which case the chip isn't a link. */
export interface YearFirstLight {
  name: string;
  safe: string | null;
}

/** The year's best picture — the target the page leads with. `note` is the
 * honest caveat when that target was also imaged in another year (the preview
 * is its newest stack), and "" when the year owns it outright. */
export interface YearHero {
  name: string;
  safe: string;
  thumbnail_url: string | null;
  note: string;
}

/** "Your year under the stars" — one calendar year of imaging. `has_anything`
 * is false for a year with no imaged nights; `empty_message` then names the
 * years that do have data, so the page can offer them instead of zeros. */
export interface YearRecap {
  year: number;
  has_anything: boolean;
  headline: string;
  empty_message: string;
  stats: { value: string; label: string }[];
  first_light_line: string;
  /** The copy-paste blurb to post beside the year poster. Optional: an older
   * backend omits it, and the share card then offers the poster alone. */
  caption?: string;
  /** Optional: absent on an older backend, and null for a year whose targets
   * have no readable picture yet. */
  hero?: YearHero | null;
  n_nights: number;
  total_exposure_s: number;
  n_frames: number;
  n_targets: number;
  target_names: string[];
  first_lights: YearFirstLight[];
  longest_night: NightActivity | null;
  sharpest_night: NightActivity | null;
  years_with_data: number[];
}

export interface DashboardStats {
  n_targets: number;
  n_frames: number;
  n_frames_accepted: number;
  total_exposure_s: number;
  integration_hours: number;
  acceptance_rate: number | null;
  n_stack_runs: number;
  n_targets_with_stacks: number;
  active_jobs: number;
  // Finished Moon/Sun stills. Optional: an older backend never sends it, and
  // every reader treats a missing value as 0. These are pictures the deep-sky
  // counters above genuinely cannot see (a video ingests no FITS, solves
  // nothing and creates no stack run).
  n_video_stills?: number;
  // Pictures that have been given a finished look in the editor (a saved
  // recipe), and pictures whose *visible* version is that finished look — an
  // export, or an in-place "Process target" Auto edit whose preview already is
  // the edited render. Optional: an older backend never sends them, and every
  // reader treats a missing value as 0 — i.e. "that step isn't done yet", which
  // is the safe reading.
  n_edited_runs?: number;
  n_finished_pictures?: number;
  recent_stacks: {
    safe: string;
    target_name: string;
    run_id: number;
    output_basename: string;
    timestamp_utc: string;
    n_frames_used: number;
    has_preview: boolean;
    has_fits?: boolean;
    preview_url: string;
    /** The run's own canvas, so the download menu can word the "Full-res PNG"
     *  honestly (that render is capped — see `fullres.ts`). Optional: an older
     *  backend omits them and the copy falls back to the common wording. */
    canvas_w?: number;
    canvas_h?: number;
    /** When this picture's subs were **shot** (observing nights, ISO
     *  `YYYY-MM-DD`) — as opposed to `timestamp_utc`, when the stack ran.
     *  Absent on an older backend or a run with no recorded window. */
    capture_night_start?: string | null;
    capture_night_end?: string | null;
    /** How many observing **nights** those subs came from. The window above
     *  cannot say — 15→18 Nov is equally consistent with two nights and with
     *  four — and the count is what makes a picture sound like the work it was.
     *  Absent for a run recorded before the app tracked it; say nothing then. */
    capture_nights?: number | null;
    /** How many single-frame field-fulls of sky this run's canvas covers, so
     *  the "N frames" badge's thin-stack cue is a claim about one pixel rather
     *  than about the target's total (see `components/target/perPixel.ts`).
     *  Absent on an older backend and on a single field — both read as 1. */
    field_fulls?: number | null;
  }[];
  disk: {
    total_gb?: number; used_gb?: number; free_gb?: number;
    /** Raw counts (additive; absent on an older backend). Prefer these — the
     *  `*_gb` fields are decimal, the rest of the UI is binary. */
    free_bytes?: number; total_bytes?: number;
  };
}

export interface SampleStatus {
  loaded: boolean;
  safe: string | null;
  n_frames: number;
}

export interface TargetStorage {
  safe: string;
  name: string;
  total_bytes: number;
  output_bytes: number;
  cache_bytes: number;
  stage1_bytes: number;
  stage2_bytes: number;
  thumbs_bytes: number;
  /** The editor's live-preview proxies. Optional: an older backend omits it. */
  proxies_bytes?: number;
  n_stack_runs: number;
  /** One of the runs is the pinned cover, which "Prune stacks" always keeps.
   *  Optional: an older backend omits it. */
  cover_pinned?: boolean;
}

export interface StorageInfo {
  targets: TargetStorage[];
  total_bytes: number;
  output_bytes: number;
  cache_bytes: number;
  // The prepared full-size picture archive, if one has been built. Optional:
  // an older backend doesn't report it, and 0 means there is nothing to show.
  exports_bytes?: number;
  /**
   * Your raw subs in `incoming/`, counted from the frame rows the app already
   * wrote (never by reading the folder). `incoming_bytes` sums only the sizes
   * that are known — `incoming_unsized_frames` is how many rows predate the
   * size column, which is why the page says "at least". `incoming_copied`
   * mirrors the `copy_to_cache` setting. All optional: an older backend omits
   * them, and 0 frames is a fresh install with nothing to say.
   */
  incoming_frames?: number;
  incoming_bytes?: number;
  incoming_unsized_frames?: number;
  incoming_copied?: boolean;
  disk: {
    total_gb?: number;
    used_gb?: number;
    free_gb?: number;
    free_bytes?: number;
    // Estimated recent library growth, bytes/night; null when history is too thin.
    nightly_bytes?: number | null;
  };
}

export interface SeestarTelemetry {
  device_name: string | null;
  model: string | null;
  firmware: string | null;
  temp_c: number | null;
  battery_pct: number | null;
  charging: boolean | null;
  charger_status: string | null;
  free_storage_mb: number | null;
  total_storage_mb: number | null;
  mode: string | null;
  state: string | null;
  stage: string | null;
  target_name: string | null;
  stacked_frames: number | null;
  dropped_frames: number | null;
  ra_hours: number | null;
  dec_deg: number | null;
  /** Seconds per sub and total integration of the running stack (slice 3);
   *  optional — an older backend omits them. */
  exposure_s?: number | null;
  integration_s?: number | null;
  /** The newest picture the scope itself holds (slice 3), fetched through
   *  `seestarImageUrl`. `thumb`/`full` are its paths on the scope. */
  latest_image?: SeestarLatestImage | null;
}

export interface SeestarLatestImage {
  name: string | null;
  count: number | null;
  stacked: boolean;
  thumb: string;
  full: string;
}

export interface SeestarDevice {
  id: string;
  ip: string;
  device_name: string | null;
  model: string | null;
  firmware: string | null;
  reachable: boolean;
  connected: boolean;
  reconnecting?: boolean;
  last_seen_utc: string | null;
  telemetry: SeestarTelemetry | null;
  error: string | null;
  /** The firmware 7.18+ key handshake's outcome (⭐ Seestar-page upgrade,
   *  slice 2); null while not connected or not yet tried. Optional: an older
   *  backend omits it. */
  auth?: SeestarAuth | null;
}

export type SeestarAuth = "verified" | "not_needed" | "key_needed" | "rejected" | "failed";

/** `GET /api/seestar/key` — whether the interop key is installed. The key itself is never sent back. */
export interface SeestarKeyStatus {
  installed: boolean;
  /** Plain words when a stored key can no longer be read, else null. */
  problem: string | null;
}

export interface SeestarDevices {
  enabled: boolean;
  control_enabled: boolean;
  devices: SeestarDevice[];
}

export interface Frame {
  id: number;
  name: string;
  timestamp_utc: string | null;
  /** The observing night this sub belongs to (`YYYY-MM-DD`), bucketed
   *  noon-to-noon in the observer's local time — the same night the picture
   *  above the table is dated by. Optional: an older backend omits it. */
  night_date?: string | null;
  exposure_s: number | null;
  gain: number | null;
  width_px: number | null;
  height_px: number | null;
  /** The plate solve's measured scale (″/px); optional — an older backend
   *  omits it. */
  pixscale_arcsec?: number | null;
  bayer_pattern: string | null;
  solved: boolean;
  ra_center_deg: number | null;
  dec_center_deg: number | null;
  ra_hint_deg: number | null;
  dec_hint_deg: number | null;
  fwhm_px: number | null;
  star_count: number | null;
  sky_adu_median: number | null;
  eccentricity_median: number | null;
  transparency_score: number | null;
  streak_detected: boolean;
  accept: boolean;
  reject_reason: string | null;
  user_override: boolean;
}

export interface GradeReason {
  metric: string;
  label: string;
  value: number;
  typical: number;
  z: number;
}

export interface GradeRecommendation {
  frame_id: number;
  name: string;
  reasons: GradeReason[];
}

export interface GradeReport {
  sensitivity: string;
  n_accepted: number;
  n_considered: number;
  recommendations: GradeRecommendation[];
  metrics_used: string[];
  metrics_skipped: Record<string, string>;
  capped: boolean;
  /** Which of the two 25% rails truncated the list. `capped` is their union and
   * cannot tell them apart, and they want opposite advice: the target-wide rail
   * really is "a rough session", while the per-panel rail is a count limit on
   * one patch of sky that a conservative pass cannot release. Absent on an older
   * backend, where `capped` alone keeps today's meaning. */
  capped_overall?: boolean;
  /** Mosaic panels that hit their own rail, and how many frames they held back
   * between them. */
  capped_panels?: number;
  withheld_per_panel?: number;
  /** Mosaic panels graded against themselves rather than against the whole
   * target (panels are different patches of sky, so a star-poor one is not
   * cloud). 0 — or absent, on an older backend — means ordinary target-wide
   * grading. */
  pointing_groups?: number;
  changed_ids: number[] | null;
}

/** `GET …/stack-runs/{id}/full-res-png/size` — the Full-res PNG's own size. */
export interface FullResPngSize {
  width: number | null;
  height: number | null;
  /** True when it is smaller because the ragged mosaic border was trimmed. */
  trimmed: boolean;
}

export interface StackRun {
  id: number;
  timestamp_utc: string;
  output_basename: string;
  n_frames_used: number;
  canvas_w: number;
  canvas_h: number;
  coverage_min: number;
  coverage_max: number;
  has_fits: boolean;
  has_tiff: boolean;
  has_preview: boolean;
  // True when this run recorded *where* outlier rejection dropped samples (the
  // `_rejected.fits` sibling), so the card can offer "show what was removed".
  // Absent on an older backend, which reads the same as false — nothing to offer.
  has_rejection_map?: boolean;
  is_cover?: boolean;
  // True when a Combine brought this picture in from another folder of the same
  // object. It keeps the date it was stacked on, so it can be the newest row
  // without being a stack made of this target (`latestStackFirst`). Absent on an
  // older backend, which reads as false.
  carried_in?: boolean;
  notes: string | null;
  total_exposure_s?: number | null;
  reusable?: boolean;
  // When this picture's subs were **shot** — the observing nights (ISO
  // `YYYY-MM-DD`) of its first and last sub, bucketed server-side with the same
  // noon-to-noon rule the Nights card uses. Equal when the whole stack came from
  // one night. Null/absent for a run recorded before the app knew (schema < 18)
  // or whose subs carry no capture time, and callers then drop the clause —
  // never falling back to `timestamp_utc`, which is when the stack *ran*.
  capture_night_start?: string | null;
  capture_night_end?: string | null;
  /** How many observing **nights** those subs came from. The window above
   *  cannot say — 15→18 Nov is equally consistent with two nights and with
   *  four — and the count is what makes a picture sound like the work it was.
   *  Absent for a run recorded before the app tracked it; say nothing then. */
  capture_nights?: number | null;
  transparency_ratio?: number | null;
  /** Whether that figure may be *read* as haze: "hazy", or null when there
   *  is nothing honest to say — no measurement, a clear night, or a mosaic
   *  run whose figure predates the v0.304.2 per-panel estimator and is on a
   *  different scale from the bar it would be read through. `undefined` is an
   *  older backend, where the badge falls back to reading the ratio. */
  hazy_verdict?: string | null;
  noise_sigma?: number | null;
  // This stack's own measured median star size (FWHM) in native-frame pixels,
  // lower = sharper. Null for runs recorded before the column existed (schema
  // < 14) or when too few stars to fit. Comparable across a target's runs.
  stack_fwhm_px?: number | null;
  // The North-up rotation (degrees) baked into this run's *stored preview PNG*
  // by a previous "Adjust" save — 0/null when it was saved un-rotated. The
  // object pins and scale bar are measured on the un-rotated FITS grid, so they
  // can't be drawn on a picture that was saved turned.
  preview_north_up_deg?: number | null;
  // What the *stored preview PNG* shows of the stack canvas when the one-click
  // "Process target" auto-edit trimmed its ragged border: fractional bounds of
  // the canvas, or null/absent (the common case) for a plain full-canvas
  // downscale. The object pins and the scale bar are measured on the un-cropped
  // FITS grid, so they have to be shifted into this rectangle to land right.
  preview_crop?: { x0: number; y0: number; x1: number; y1: number } | null;
  // True when the stored preview came out of a recipe whose geometry can't be
  // reduced to a crop of the canvas, so nothing measured on the FITS grid can
  // honestly be placed on it — hide the pins/bar rather than mis-plot them.
  preview_geometry_unknown?: boolean;
  // How flat this *mosaic's* panel joins came out, read for us by the backend:
  // "flat" (the sky matches across the joins), "check" (a step big enough to show
  // once stretched), or null/absent when there's nothing honest to say — a
  // single-field stack, a pre-schema-15 run, or the ambiguous middle band. The
  // verdict is computed server-side from the same thresholds the "How's my
  // stack?" seam notes use, so the chip and the note can never disagree.
  seam_verdict?: string | null;
  // The second verdict on the same picture: "uneven" when a substantial part of
  // the canvas was shot with fewer subs than the rest and measures grainier for
  // it. A mosaic can be perfectly level and still show a rectangle, so the chip
  // reads both and says which of the two it is looking at. Absent on an older
  // backend, which reads as "not measured" — today's wording.
  grain_verdict?: string | null;
  // ...and whether that grainier part is the canvas's ragged perimeter — the
  // thing "Trim border" crops away — rather than a panel that is simply behind.
  // Decided server-side by `seestack.stackhealth.has_ragged_border`, the same
  // predicate the "How's my stack?" notes choose between "crop it" and "go and
  // shoot that panel" with. Absent on an older backend, which reads as false.
  ragged_border?: boolean;
  calstat?: string | null;
  options?: Record<string, unknown>;
  engine_version?: string | null;
  // True when an edit was saved for this run in the editor but never exported —
  // so the preview shown here (and on History and the Gallery) is still the plain
  // auto-stretch of the linear stack, not the picture the user made. Absent on an
  // older backend, which reads as "no unfinished edit" and shows nothing.
  unexported_edit?: boolean;
  // The run whose picture the file this row names actually *is*, or null/absent
  // (the normal case) when this run owns its own. Set only for a row written
  // before the v0.81.7–0.81.8 overwrite guard, which still points at a *newer*
  // run's master because nothing ever migrated it — so this card's frame count
  // and integration time sit beside somebody else's image. The id is in this same
  // list, so the card can name that run's date without another request. Absent on
  // an older backend, which reads as "this run owns its picture" — today's
  // behaviour.
  picture_owned_by_run_id?: number | null;
  // True when the *unattended* walk-away pass finished this run into a picture
  // for the user (rather than a hand-driven Auto click). Absent on an older
  // backend, which reads as "you made this one", the safe answer. Lets the hero
  // offer "leave this target's pictures alone" exactly where someone meets a
  // picture they did not make.
  auto_edited?: boolean;
  // How many single-frame **field-fulls of sky** this run's subs were spread
  // over — 1.0 for a single field, ~4.0 for a 2×2 mosaic. A mosaic's canvas
  // grows as its panels are shot, so `total_exposure_s` alone can't say whether
  // a target got deeper or merely wider between two runs; `integrationTrend`
  // divides by this to fit its noise falloff against per-pixel depth. On an
  // **editor export** it is the canvas of the stack it was rendered from, not
  // the (cropped) one in `canvas_w`/`canvas_h` — see
  // `webapp/derived_light.stacking_field_fulls`. Null/absent on a target with
  // no measured frame shape and on an older backend — read as 1.0, which
  // reproduces the pre-field behaviour exactly.
  field_fulls?: number | null;
}

/** The per-target answer to "should the app finish my pictures of this one?" */
export interface AutoEditPref {
  /** The override: `null` = follow the library setting. */
  auto_edit: boolean | null;
  /** What the Settings switch currently says. */
  library_default: boolean;
  /** What will actually happen — the override if set, else the setting. */
  effective: boolean;
}

export interface StackInfoCard {
  key: string;
  value: string | number | boolean;
  comment: string | null;
}

export interface ReprocessStatus {
  current_version: string;
  outdated: number;      // targets whose current image was made by an older version
  up_to_date: number;    // targets already stacked on the running version
  total_targets: number;
  /**
   * How many targets currently *display* a finished (edited) picture. A
   * reprocess saves each restack as a new run, and the newest run is the one
   * every wall shows — so with "also auto-edit each result" off, all of these
   * go back to showing a flat linear stack until they are edited or re-run.
   * The edits themselves are untouched (they stay on their own runs, reachable
   * in History); it is the *displayed* picture that changes.
   *
   * `_stale_only` is the same count restricted to the targets a "only targets
   * not already stacked on this version" batch would actually restack.
   *
   * Optional: an older backend sends neither, and the dialog then says nothing
   * about it — exactly what it did before.
   */
  finished_pictures?: number;
  finished_pictures_stale_only?: number;
  /** The same count restricted to a "only targets with new light" batch. */
  finished_pictures_new_light_only?: number;
  /**
   * Of each `finished_pictures*` count, how many the owner finished *by hand*
   * (a finished picture the app did not bake). A batch keeps those on the wall
   * — pinned, with the deeper restack in History — rather than replacing them,
   * so the dialog says so instead of warning about a flat stack that will not
   * happen. Optional: an older backend sends none, and the dialog is silent.
   */
  hand_finished?: number;
  hand_finished_stale_only?: number;
  hand_finished_new_light_only?: number;
  /**
   * The "Bring my pictures up to date" scope's own size: how many targets have
   * shot accepted-and-solved subs since their picture was made, and how many
   * such subs there are in all. The confirm dialog quotes both before it queues
   * hours of CPU. Optional for the same reason as the pair above — an older
   * backend sends neither and the scope simply offers nothing to do.
   */
  new_light?: number;
  new_light_subs?: number;
}

export interface AutoCastSummary {
  measured: number;                  // auto-edited runs with a usable sky-cast reading
  neutral: number;                   // of those, how many landed background-neutral
  cast: number;                      // of those, how many carried a residual colour cast
  by_cast: Record<string, number>;   // dominant-tint counts among the cast runs
  median_deviation: number | null;   // median largest per-channel departure from grey
}

export interface AutoHighlightSummary {
  measured: number;                       // auto-edited runs with a highlight reading
  blown: number;                          // of those, how many had a recoverable blown core
  median_strength: number | null;         // "Hold back highlights" strength that would fix them
  median_flat_fraction: number | null;    // median share of the core rendering flat white
  max_flat_fraction: number | null;       // the worst one seen
}

export interface StackWeightingSummary {
  mode: string;
  n_downweighted?: number;
  min?: number;
  max?: number;
  median?: number;
}

// Quality weighting was on, but the method that ran ignored it (min/max is an
// order statistic, so it combines by rank rather than by weight). Present only
// on such a run — its absence means either weighting was off or it applied.
export interface StackWeightingSkipped {
  reason: string;
  // True when min/max was picked automatically from the frame count (so it
  // switches back to weight-respecting sigma clipping at `min_frames` subs),
  // false when the user ticked "Min/max rejection" themselves.
  auto?: boolean;
  min_frames?: number;
}

export interface StackPhotometricSummary {
  mode: string;
  n_adjusted?: number;
  min?: number;
  max?: number;
  median?: number;
  // True when the mosaic path turned normalization on itself rather than the
  // user ticking the box. Absent on masters written before v0.271.0.
  auto?: boolean;
  // How many mosaic panels were matched against their own subs rather than
  // against each other. Absent on single-field runs and older masters.
  n_panels?: number;
}

// Cross-panel gain matching, measured in a mosaic's panel overlaps. Separate
// from StackPhotometricSummary because it answers a different question on
// different evidence: that one gain-matches each sub to its own panel, this one
// matches whole panels to each other through the sky they share. Absent on
// single-field runs, on mosaics whose overlaps couldn't be measured, and on
// every master written before the feature.
export interface StackPanelGainSummary {
  mode: string;
  n_panels?: number;
  n_pairs?: number;
  min?: number;
  max?: number;
}

export interface StackDarkScalingSummary {
  mode: string;
  dark_exposure?: number;
  light_exposure?: number;
  /** Already-worded sub lengths ("10s and 30s") on a target shot at more than
   *  one — where the scaling is per frame and there is no single exposure the
   *  dark was scaled *to*. Absent on a single-exposure run (which carries
   *  `light_exposure` instead) and on any run recorded before v0.459.2. */
  light_exposures?: string;
}

export interface StackRejectionSummary {
  mode: string;
  n_rejected?: number;
  n_contributed?: number;
  fraction?: number;
  // Whether this run also kept the *spatial* record of those drops beside the
  // picture (`StackOptions.record_rejection_map`, off by default), so the card
  // can offer "show me what was removed". Absent on every run recorded before
  // the option existed, which reads the same as false — no overlay to offer.
  has_map?: boolean;
  // Whether the pass could have dropped a *lone* satellite/plane at all, and the
  // two numbers behind that verdict: the samples on the deepest pixel of the
  // canvas (`peak_depth`) against the samples that method needs (`min_depth`).
  // `fraction` alone can't tell "your sky was clean" from "this pass was
  // mathematically blind" — a κ·σ clip tests each sample against statistics that
  // still contain it, so it reaches nothing until ~11 samples land on one pixel
  // (at the default κ=3), which a thin mosaic panel rarely has. All three are
  // absent on runs stacked before the engine stamped them, which reads as "no
  // verdict" rather than as a reassurance.
  reaches?: boolean;
  peak_depth?: number;
  min_depth?: number;
  // The same verdict asked of the depth at least *half* the picture is at or
  // below (`half_depth`), because `reaches` above is a claim about the DEEPEST
  // pixel — which on a mosaic is the corner where four panels meet. A 2×2 mosaic
  // six subs a panel has a peak of 12 against the κ=3 bound of 11, so it reads
  // as protected while over most of that canvas six samples provably cannot clip
  // anything, and "How's my stack?" says so on the same page. Absent on runs
  // whose canvas depth isn't recorded, which reads as "no verdict".
  reaches_half?: boolean;
  half_depth?: number;
}

export interface PrintSize {
  // The paper size, e.g. "A4" or "10×8 in" — what the user picks.
  name: string;
  // The DPI this picture would actually be printed at on that paper.
  dpi: number;
  // "A4 · 240 DPI", built server-side so one voice describes it everywhere.
  label: string;
  width_in: number;
  height_in: number;
}

/** The next print size up, and what it would take to reach it. */
export interface BiggerPrint {
  /** The next paper size up, e.g. "A3". */
  name: string;
  /** Times more pixels per side than the picture has now. */
  scale: number;
  width_px: number;
  height_px: number;
  /** The finished sentence — names *resolution* as the lever, never more subs. */
  text: string;
}

export interface PrintSizes {
  // Largest first, so the head of the list is the recommended print.
  sizes: PrintSize[];
  // One plain-language line: "Best print size for this picture: up to A4 at
  // 240 DPI." — or, for a picture too small to print well, why not yet.
  advice: string;
  // The motivating half: how close the picture is to the next size up and which
  // lever gets it there. Absent/null when it already prints at the largest size
  // offered, when the gap is too big to be worth naming, or on an older backend.
  bigger?: BiggerPrint | null;
}

/** What a hands-off run decided about drizzling *itself*, and what it decided
 *  from — the owner's "Auto, when worth it". Present on every unattended run
 *  that was asked the question, including the ones that said no: a picture that
 *  came back at the sensor's own resolution is the case he asked about. */
export interface StackAutoDrizzle {
  /** Did it drizzle? */
  drizzled: boolean;
  /** Stable code from `seestack.stack.autodrizzle` — `"deep_and_dithered"`,
   *  `"too_few_samples"`, `"too_little_dither"`, `"dither_unknown"`,
   *  `"no_room_in_budget"`. A newer engine may add one. */
  reason: string;
  /** Subs that landed on one *output pixel* — never the target's frame total,
   *  which on a mosaic is the whole bug this bar exists to avoid. */
  samples_per_pixel?: number;
  /** The bar that number was judged against, carried by the run itself so the
   *  sentence cannot quote a different one from the decision. */
  bar?: number;
  /** The subs' sub-pixel phase spread, in output pixels. Absent when the depth
   *  already answered it (measuring it costs a WCS read per sub). */
  dither_px?: number;
  /** How many pointing groups that spread was measured inside (1 = a single
   *  field; a mosaic is measured panel by panel). */
  panels?: number;
  /** The super-resolution scale it chose, when it chose to drizzle. */
  scale?: number;
}

/** An unattended run that lowered its drizzle scale to fit the memory budget. */
export interface StackDrizzleDegraded {
  reason: string;
  /** The super-resolution scale the run actually used. */
  applied?: number;
  /** The scale it was asked for, when the run recorded it. */
  requested?: number;
}

/** A run whose *outlier removal* was cut back to fit the memory budget — the two
 *  levers the guard can pull that leave the picture's size and shape alone.
 *  `kind` discriminates them; they cannot co-occur (one needs drizzle off, the
 *  other needs it on). */
export interface StackRejectionDegraded {
  reason: string;
  /** `"fewer_extremes"` — min/max dropped fewer samples per side than asked for.
   *  `"drizzle_reject_skipped"` — the drizzle outlier pass didn't run at all. */
  kind: string;
  /** Extremes per side the run actually dropped (`fewer_extremes` only). */
  applied?: number;
  /** Extremes per side it was set to, when the run recorded it. */
  requested?: number;
}

export interface StackFrameAccounting {
  // Subs the stacker attempted to combine (after lucky/mosaic-outlier filtering).
  n_offered: number;
  // Of those, how many couldn't be aligned (load failure or a footprint that
  // missed the canvas — usually a stray sub or a bad plate-solve).
  n_align_failed?: number;
  // Of `n_align_failed`, how many had no file on disk at all when the stack ran
  // (neither the Stage-1 cache nor the original source) — a cleared cache with
  // the originals on an offline share, an unmounted drive, moved files. Absent
  // on masters stacked before this was recorded.
  n_unreadable?: number;
  // Subs whose file *was* on disk and then failed mid-read (a flaking network
  // share, a bad sector, a half-written file). Counted per sub, not per error
  // line, so a sub that failed both passes counts once. Absent on masters
  // stacked before this was recorded.
  n_read_errors?: number;
  // Of `n_read_errors`, how many a two-pass run read fine on its *other* pass
  // and combined anyway — so their light is in the picture after all.
  n_read_recovered?: number;
  // How many contributing subs sub-pixel refine had to leave *only roughly*
  // aligned (its measured shift exceeded the cap, so the frame stacked
  // unshifted → possibly soft/doubled stars). Present only when refine ran.
  n_roughly_aligned?: number;
  // How many reference patches sub-pixel refine built — one for a single field,
  // one per substantial panel on a mosaic — and how many contributing subs fell
  // outside all of them (so they stacked at whole-pixel alignment). Present only
  // when refine ran; absent on masters stacked before this was recorded.
  n_refine_patches?: number;
  n_refine_out_of_reach?: number;
}

export interface StackProcessingStep {
  op: string;
  label: string;
}

/** One catalog deep-sky object that falls inside a stack's field. */
export interface FieldObject {
  catalog_id: string;   // catalog designation, e.g. "M31" / "NGC 891"
  name: string;         // friendly name when the catalog has one, else ""
  type: string;         // "galaxy" / "nebula" / …
  ra_deg: number;
  dec_deg: number;
  x_px: number;         // 0-based pixel x on the FITS grid (width_px below)
  y_px: number;         // 0-based pixel y on the FITS grid (height_px below)
}

/** "How big is this in the sky?" — a round angular scale bar for a run. */
export interface ScaleBar {
  arcsec: number;          // the bar's length in arcseconds (a round number)
  label: string;           // a friendly label ("30′" / "2°" / "45″")
  fraction: number;        // bar length as a fraction of the image width (0–1)
  frame_arcmin: number;    // the whole frame's width in arcminutes
  moon_comparison: string; // one plain sentence comparing the frame to the Moon
}

/** "Which way is up?" — where North and East point on a run's own pixel grid.
 *  Angles are degrees counter-clockwise from screen-right with screen-up
 *  positive (the engine's `seestack.skymarks` convention), so "North is up" is
 *  `north_deg === 90`. The shared JPEG bakes the same two numbers. */
export interface SkyDirections {
  north_deg: number;
  east_deg: number;
}

/** "What's in this picture?" — objects + the grid their pixel coords live on. */
export interface StackAnnotations {
  width: number;        // the run's FITS pixel width (x_px domain)
  height: number;       // the run's FITS pixel height (y_px domain)
  objects: FieldObject[];
  // The scale bar for this run, or null when it has no usable celestial WCS
  // (older/edited runs) — the overlay then simply doesn't offer it. Measured on
  // the full FITS canvas, which is what the *live* Adjust render shows.
  scale_bar: ScaleBar | null;
  // The same bar measured on the part of the canvas the *stored preview* shows,
  // for runs the auto-edit trimmed — so the drawn bar, the frame width and the
  // "N full Moons wide" sentence all describe the picture on screen rather than
  // the larger canvas behind it. On a preview a past "North up → Save" turned,
  // the `fraction` is re-based onto the grown canvas (so the drawn length is
  // still the right piece of sky) while the sentence keeps answering for the
  // field, not for the black wedges the turn added. null when the preview is
  // neither cropped nor turned (use `scale_bar`) or the run has no usable WCS;
  // absent on an older backend, same meaning.
  preview_scale_bar?: ScaleBar | null;
  // Where North/East point on the *stored preview's* own grid — `directions`
  // carried through the turn a past save baked in. null unless a save really did
  // turn the picture (use `directions`); absent on an older backend, same
  // meaning — the rose then steps aside on a turned preview as it used to.
  preview_directions?: SkyDirections | null;
  // The same objects placed on the *stored preview's* own grid — its crop, then
  // the North-up turn a past "Adjust → North up → Save" baked into those bytes.
  // A crop this side can compose exactly (it's a shift); a turn it cannot (a
  // rotate-with-expand's canvas is a ceil/floor bounding box, and a near-square
  // angle snaps to a lossless rot90), so the server answers that one rather than
  // a second copy of the geometry living here and drifting. null unless a save
  // really did turn the picture; absent on an older backend, same meaning — the
  // pins then step aside on a turned preview, exactly as they used to.
  preview_objects?: FieldObject[] | null;
  // The grid `preview_objects` live on. Present together with it, or not at all.
  preview_width?: number | null;
  preview_height?: number | null;
  // Where North/East point, or null when the run has no usable orientation.
  // Absent on an older backend, which reads as "no rose" and shows nothing.
  directions?: SkyDirections | null;
  // How far a `?north_up=true` render would actually turn this picture, or null
  // when it wouldn't turn it at all (no usable WCS, or a correction below the
  // renderer's threshold). A surface offers the "North up" *view* only when this
  // is a number — otherwise the toggle would do visibly nothing. Absent on an
  // older backend, which reads the same way: no toggle.
  north_up_deg?: number | null;
}

/** "Did I frame it well?" — the post-stack verdict on how a finished picture
 *  actually caught its target, from the run's own WCS and the object's catalog
 *  size. The endpoint returns null (never a guess) when the target isn't in the
 *  catalog, carries no vetted size, or the run has no usable celestial WCS. */
/** The crop that would bring an off-centre object back to the middle of its own
 *  picture — fractional (0..1) bounds in the editor's `geometry.crop` convention,
 *  plus the fraction of the frame's area it keeps. Only ever present on an
 *  `off_centre` verdict, and only when it's honestly worth offering (cropping
 *  can't un-clip an object, and a crop that gutted the picture isn't offered). */
export interface StackRecentreCrop {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
  kept: number;
}

/** Why there is no re-centring crop on a picture the verdict *did* call
 *  off-centre. `reason` is the engine's stable token (`too_destructive` is the
 *  only one worth saying out loud — see `recentreRefusalLine`); `kept` is the
 *  fraction of the frame that refused crop would have left. */
export interface StackRecentreRefusal {
  reason: string;
  kept?: number | null;
}

export interface StackFraming {
  level: "centred" | "off_centre" | "clipped" | "partial";
  text: string;           // the sentence, prefixed by the caller with the name
  coverage: number;       // 0–1: how much of the object landed in the frame
  // Additive: the same fraction as the friendly integer already baked into
  // `text` ("about 55%"), so a second card can name the shortfall without
  // rounding it differently. Omitted by an older backend.
  coverage_pct?: number;
  off_centre: number;     // 0 = dead centre, 1 = on the frame's edge
  object_name: string;    // the catalog's friendly name ("Orion Nebula")
  size_arcmin: number;
  // Additive (an older backend omits it entirely — read as "no offer").
  recentre?: StackRecentreCrop | null;
  // Additive: why the offer above is absent (older backend → omitted).
  recentre_refused?: StackRecentreRefusal | null;
  // Additive: which way (and how far) to move the mount so the object lands in
  // the middle next session — the missing half of "re-centre it next time".
  // Null/omitted when the correction is too small to act on, or the verdict
  // isn't one a better pointing fixes.
  nudge?: StackRecentreNudge | null;
  // Additive: which shape of picture the sentence is about. A mosaic canvas is
  // several frames wide, so calling it "your frame" — or telling an owner who
  // already shot a mosaic to shoot one — is wrong. Omitted by an older backend,
  // which read as a single frame, so `undefined` means "frame".
  canvas?: "frame" | "mosaic";
}

/** "Next time, nudge your Seestar about 0.4° west…" — the actionable half of a
 *  re-centre verdict. `direction` is one of eight plain compass words and
 *  `degrees` the angular move; `text` is the ready-to-render sentence, and
 *  `short` the same move as a chip-sized phrase ("0.4° west") for a surface with
 *  no room for it. Absent on an older backend. */
export interface StackRecentreNudge {
  direction: string;
  degrees: number;
  text: string;
  short?: string;
}

export interface StackRunInfo {
  run_id: number;
  integration_s: number | null;
  n_frames: number | null;
  weighting: StackWeightingSummary | null;
  weighting_skipped?: StackWeightingSkipped | null;
  photometric?: StackPhotometricSummary | null;
  panel_gain?: StackPanelGainSummary | null;
  dark_scaling?: StackDarkScalingSummary | null;
  // How many broken photosites the (off-by-default) "repair hot/dead pixels
  // from the dark" option fixed in every sub. Present only when the repair ran
  // *and* found something; absent on every run before the feature and on a
  // spotless sensor, both of which read as "no repair to report".
  sensor_defects?: number | null;
  rejection?: StackRejectionSummary | null;
  // Honest per-run frame accounting — how many subs the stacker attempted to
  // combine and how many couldn't be aligned. Absent on older masters.
  frame_accounting?: StackFrameAccounting | null;
  // Present only when an *unattended* run's drizzle canvas didn't fit the memory
  // budget and the engine stepped the super-resolution scale down to the largest
  // one that did — instead of refusing to make a picture at all with advice
  // nobody was there to read. Absent on every run that fitted.
  // What a hands-off run decided about drizzling itself, and the numbers it
  // decided from. Absent on an attended run (the posture only ever reaches a
  // walk-away stack) and on masters written before the feature.
  auto_drizzle?: StackAutoDrizzle | null;
  drizzle_degraded?: StackDrizzleDegraded | null;
  // The same story for outlier removal rather than the canvas: the guard cut the
  // pass back (fewer extremes per side) or dropped it entirely (drizzle) so the
  // run could still make a picture. Nothing about the picture's size changed,
  // which is why it needs saying. Absent on every run that fitted.
  rejection_degraded?: StackRejectionDegraded | null;
  // Plain-language "what the unattended auto-edit did (and why)" note, present
  // only on runs an autonomous job auto-edited (Process-target / reprocess /
  // watcher auto-stack). Absent on manual/un-edited runs.
  auto_edit?: string | null;
  // The finished picture's residual sky-background colour cast (r/g/b sky medians
  // + a neutral/colour verdict), measured on the auto-edited render an unattended
  // job produced. Present only on auto-edited runs; lets History show whether the
  // hands-off Auto path landed the background neutral. Absent on older runs.
  sky_cast?: SkyCast | null;
  // Which colour-calibration (white-balance) path the auto-edit's Auto recipe
  // actually ran and on how many stars — the star-based gray-star/Gaia solve, the
  // background-neutral fallback (too few stars), or a no-op. Present only on
  // auto-edited runs; lets History tell the user whether their hands-off image was
  // really white-balanced (and by which route). Absent on older/manual runs.
  color_cal?: AutoColorCal | null;
  // A specific, actionable hint for *why* a stack that carries provenance came out
  // uncalibrated (e.g. "you have a master dark at a different exposure — build a
  // master bias and it'll be reused automatically"). Present only when the library
  // holds a master that's usable but for one concrete, fixable thing; the generic
  // "build or pick a master" copy is used otherwise.
  calibration_advice?: string | null;
  // Plain-language reasons this run had to *skip* a calibration master the user
  // explicitly saved for the target — e.g. one deleted since it was saved, or one
  // built for another camera. Recorded by the run itself (not inferred), so it's
  // the only signal that can explain a dropped pick; empty/absent on runs that
  // skipped nothing and on runs from before this was recorded.
  calibration_skipped?: string[] | null;
  // The mirror image of `calibration_skipped`: plain-language mismatches between a
  // master this run *did* apply and the subs it calibrated — a dark shot at another
  // exposure (its pedestal is over/under-subtracted on every frame) or at a very
  // different sensor temperature. Measured by the engine at stack time and recorded
  // on the run; empty/absent when the masters matched and on runs from before this
  // was recorded.
  calibration_warnings?: string[] | null;
  processing?: StackProcessingStep[];
  cards: StackInfoCard[];
  // What this run's *stored preview PNG* is, relative to its canvas — the same
  // three facts the per-target run listing carries (`StackRun`), served here too
  // because the Gallery lists runs across every target and has no run row of its
  // own. Anything measured on the un-cropped FITS grid (the scale bar, and so the
  // "about N full Moons wide" sentence a shared caption ends on) has to be placed
  // through them or it describes a picture nobody is looking at. Optional: an
  // older backend omits them and a caller then says nothing rather than guessing.
  preview_north_up_deg?: number | null;
  preview_crop?: { x0: number; y0: number; x1: number; y1: number } | null;
  preview_geometry_unknown?: boolean;
}

export interface StackEstimate {
  n_frames: number;
  canvas_w: number;
  canvas_h: number;
  output_w: number;
  output_h: number;
  is_mosaic: boolean;
  // The **thinnest** substantial pointing cluster's depth (`auto_reject_depth`)
  // — the number the rejection answers on this response are computed from,
  // because "can this method bite *anywhere*?" is a question about the thinnest
  // part of the raster. null on a single field. Deliberately NOT what the form's
  // sentences are worded from: see `pixel_depth`.
  panel_depth?: number | null;
  // How many subs land on one *spot* of this canvas — the denominator every
  // per-pixel caution on the Stack form is about (drizzle's dither samples, the
  // per-pixel σ κ-σ estimates, min/max's `2k+1` frames per pixel). Canvas area ÷
  // frame footprint, the same measure `perPixel.ts` uses after a run. null when
  // the canvas is no bigger than one frame (a single field, or a mosaic forced
  // onto the reference canvas), where the frame count already is that number.
  // Optional so an older backend falls back to `panel_depth`, as before.
  pixel_depth?: number | null;
  peak_bytes: number;
  peak_gb: number;
  budget_bytes: number;
  budget_gb: number;
  would_exceed: boolean;
  suggested_drizzle_scale: number | null;
  suggested_reference_canvas: boolean;
  // The single least-destructive one-click fix + the memory it lands at, matching
  // the run-time refusal message. null when the run fits or no one lever obviously
  // does. `kind` names the lever: "drizzle_scale" (set drizzle_scale to `value`),
  // "reduce_outlier_passes" (set min_max_reject_count to 1), or "reference_canvas"
  // (set mosaic_canvas to "reference"). `value` is the target drizzle scale for
  // "drizzle_scale", null otherwise.
  memory_fix: {
    kind: "drizzle_scale" | "reduce_outlier_passes" | "reference_canvas";
    value: number | null;
    peak_bytes: number;
    peak_gb: number;
  } | null;
  // What this stack would *print* at, in the unit a human wants, while the knob
  // that sets it is still on screen. `bigger_*` are null whenever there is
  // nothing honest to offer (the canvas already fills the largest paper, the gap
  // needs more super-resolution than pays off, or the bigger canvas would bust
  // the memory budget — that verdict is the one above's to give, not this one's).
  // Optional so an older backend simply says nothing.
  print_plan?: {
    name: string | null;
    dpi: number | null;
    text: string;
    bigger_name: string | null;
    bigger_drizzle_scale: number | null;
    bigger_text: string | null;
  } | null;
  // What "Auto outlier removal" resolves to for this many frames — the engine
  // overrides the sigma-clip / min-max toggles when it's on, so the form reads
  // the truth from here rather than re-deriving the rule. null means those
  // toggles really are live (auto off, or drizzle on — drizzle keeps its own
  // two-pass rejection and auto leaves the toggles alone).
  auto_reject_resolved: {
    method: "sigma_clip" | "min_max";
    // The frame count at which auto switches from min/max to sigma clipping.
    switch_at_frames: number;
    // The accepted+solved frames this answer was computed for.
    n_frames: number;
    // Subs on one spot of a mosaic — the number the method was actually chosen
    // from, since every threshold in that decision is about samples per pixel.
    // null on a single field, where it *is* the frame count. Optional so an
    // older backend simply leaves the note worded in frames.
    panel_depth?: number | null;
  } | null;
  // Whether the rejection this stack is configured for can actually drop a lone
  // satellite/plane/cosmic-ray hit at this frame count. Sigma clipping runs from
  // 4 frames but is mathematically blind to a single outlier until
  // `lone_outlier_min_frames` (11 at the default κ=3), so in between it runs and
  // clips nothing — which is the opposite of what a beginner assumes. Optional so
  // an older backend simply says nothing.
  rejection_reach?: {
    // The combine that will actually run, on the resolved options.
    method: "drizzle" | "min-max-reject" | "sigma-clip" | "mean";
    n_frames: number;
    // Smallest frame count at which `method` could drop a lone extreme; null
    // when no rejection pass runs at any count.
    lone_outlier_min_frames: number | null;
    reaches: boolean;
    // The same answer for the *best available* rejection — the app choosing the
    // method (and, on the drizzle path, its own two-pass rejection) instead of
    // the toggles as they stand. What a form needs to know before advising
    // someone with rejection switched off: `reaches` false means no setting on
    // the form can take a lone trail out at this depth. Optional so an older
    // backend simply stays quiet.
    best_available?: {
      method: "drizzle" | "min-max-reject" | "sigma-clip" | "mean";
      lone_outlier_min_frames: number | null;
      reaches: boolean;
    } | null;
  } | null;
  // "Would turning Drizzle on fit the memory budget?" — sized off the same canvas
  // as the numbers above, at a fixed modest scale, so the proactive drizzle nudge
  // costs no extra request. It used to be a second `stackEstimate` call, which
  // re-read every sub's WCS to rebuild the identical canvas. `is_mosaic` is a
  // property of that shared canvas, so read it off the estimate itself. Optional
  // so an older backend simply withholds the nudge.
  drizzle_probe?: {
    drizzle_scale: number;
    peak_bytes: number;
    peak_gb: number;
    would_exceed: boolean;
  } | null;
  // About how long a run of these settings would take, measured from this
  // target's own comparable finished stacks — never modelled. null when nothing
  // comparable has been timed (a target stacked for the first time, a library
  // upgraded from before runs recorded their duration, or settings whose shape
  // this target has never run), and the form then says nothing at all. Optional
  // so an older backend simply stays quiet.
  time_estimate?: {
    seconds: number;
    // How many past runs the median rate came from, so the form can say what it
    // is standing on rather than presenting a guess as a fact.
    basis_runs: number;
    // The largest sub count among them — a rate learned on 40 subs projected
    // onto 4,000 deserves a softer word than one learned on 3,000.
    basis_frames: number;
    // Whether the build about to run the stack is the one that measured the
    // rate. `false` means every basis run was timed by a different version, so
    // the sentence has to say where the number came from. Optional: an older
    // backend doesn't send it, and "not said" reads as "nothing to say".
    same_engine?: boolean;
  } | null;
}

/** What the *unattended* chain's outlier rejection will be able to do.
 *
 * `StackEstimate.rejection_reach` answers this for the values on the Stack form;
 * this answers it for the settings the watcher's auto-stack and the one-click
 * **Process target** button will actually use — the target's saved defaults,
 * with the chain's own "the user chose nothing" injection applied. Sized by a
 * mosaic's per-pixel `panel_depth`, not by its frame count.
 */
export interface RejectionOutlook {
  method?: "drizzle" | "min-max-reject" | "sigma-clip" | "mean";
  n_frames?: number;
  /** Subs on one spot of a mosaic; null on a single field, where it is `n_frames`. */
  panel_depth?: number | null;
  lone_outlier_min_frames?: number | null;
  /** null = no verdict (nothing solved yet, or an older backend). */
  reaches: boolean | null;
  /** True when the method came from the user's own saved defaults. */
  user_chose: boolean;
}

/** One saved stack option holding a target away from the global defaults.
 *
 * "Save as defaults" persists the *whole* Stack form, so a target saved months
 * ago pins every option that existed that day — and its blob wins over the
 * global `default_stack_options` in both readers (this form's seed and the
 * unattended auto-stack). A switch flipped globally afterwards therefore never
 * reaches that target, silently and for ever, unless something says so.
 */
export interface PinnedStackOption {
  key: string;
  label: string;
  /** What this target will actually stack with. */
  saved: unknown;
  /** What it would use if it had never pressed "Save as defaults". */
  global_value: unknown;
}

export interface PinnedStackDefaults {
  /** Whether this target has a saved blob at all (it may still pin nothing). */
  has_saved: boolean;
  pinned: PinnedStackOption[];
}

/** `GET …/compare-placement` — A drawn over B by sky, in one frame measured in
 *  B's displayed pixels. `a.matrix` is SVG `matrix(a b c d e f)` order, taking
 *  A's displayed pixels into the frame; B is drawn unscaled at (`b.x`, `b.y`). */
export interface ComparePlacement {
  placeable: boolean;
  frame_w?: number;
  frame_h?: number;
  a?: { width: number; height: number; matrix: number[] };
  b?: { width: number; height: number; x: number; y: number };
}

export interface GalleryItem {
  safe: string;
  target_name: string;
  run_id: number;
  output_basename: string;
  timestamp_utc: string;
  n_frames_used: number;
  canvas_w: number;
  canvas_h: number;
  total_exposure_s: number | null;
  notes?: string | null;
  has_preview: boolean;
  has_fits: boolean;
  has_tiff: boolean;
  preview_url: string;
  options: Record<string, unknown>;
  reusable?: boolean;
  // When this picture's subs were **shot** (observing nights, ISO `YYYY-MM-DD`,
  // bucketed server-side) — as opposed to `timestamp_utc`, when the stack ran.
  // Null/absent for a run recorded before the app knew; a caller then drops the
  // date rather than passing off a processing stamp as a capture date.
  capture_night_start?: string | null;
  capture_night_end?: string | null;
  /** How many observing **nights** those subs came from. The window above
   *  cannot say — 15→18 Nov is equally consistent with two nights and with
   *  four — and the count is what makes a picture sound like the work it was.
   *  Absent for a run recorded before the app tracked it; say nothing then. */
  capture_nights?: number | null;
  transparency_ratio?: number | null;
  /** Whether that figure may be *read* as haze: "hazy", or null when there
   *  is nothing honest to say — no measurement, a clear night, or a mosaic
   *  run whose figure predates the v0.304.2 per-panel estimator and is on a
   *  different scale from the bar it would be read through. `undefined` is an
   *  older backend, where the badge falls back to reading the ratio. */
  hazy_verdict?: string | null;
  noise_sigma?: number | null;
  calstat?: string | null;
  /** False when this run's picture is still a flat linear stack rather than a
   *  finished one — the per-run form of the Library wall's "Not stretched yet"
   *  chip, off the same shared server-side definition. `undefined`/`null` is
   *  "the backend didn't say" (an older build), never "linear": the chip renders
   *  only on an explicit `false`. */
  finished?: boolean | null;
  // Panel-flatness verdict for a mosaic run ("flat" | "check"), or null/absent
  // when there's nothing honest to say. Resolved server-side from the same
  // thresholds the "How's my stack?" seam notes use — see `StackRun`.
  seam_verdict?: string | null;
  // Grain-evenness verdict beside it ("uneven" | null) — see `StackRun`.
  grain_verdict?: string | null;
  // True when an edit was saved for this run but never exported, so this card's
  // thumbnail isn't the user's version. Same server-side decision as `StackRun`;
  // absent on an older backend, which reads as "no unfinished edit".
  unexported_edit?: boolean;
  // True when this run recorded the "what stacking removed" map beside its FITS,
  // so the full-screen viewer can offer the tint. Same server-side stat as
  // `StackRun.has_rejection_map`; absent on an older backend, which reads as
  // "no overlay for this one" — the correct answer for every run that didn't
  // record one.
  has_rejection_map?: boolean;
  /** How many single-frame field-fulls of sky this run's canvas covers, so the
   *  card's "N frames" badge asks its thin-stack question of one pixel rather
   *  than of the target's total (see `components/target/perPixel.ts`). Absent
   *  on an older backend and on a single field — both read as 1. */
  field_fulls?: number | null;
  /** Was this stacked onto a union-of-footprints **mosaic** canvas (the run's
   *  own recorded flag)? The card's settings list is a verbatim dump of the
   *  stored options, and two passes are turned on by the *canvas* rather than
   *  by the user — see `stackSettings.ts`. Absent/null on an older backend, on
   *  a pre-column run and on an editor export, all of which read as "claim
   *  nothing", i.e. today's behaviour. */
  is_mosaic?: boolean | null;
  /** The offline catalogue's designation for this picture's object ("M42"),
   *  resolved server-side per target. Compare reads it to tell two targets of
   *  one object (`M 42` against `M 42 (mosaic)`) from two different objects.
   *  `""` when the catalogue doesn't know the target; absent on an older
   *  backend — both read as "unknown". */
  object_id?: string;
}

// A finished Moon/Sun still, as the Gallery lists it alongside stack runs. It is
// not a stack run — no target, no run id, no stacking options — so it carries
// only what a plain card needs, plus the framing fields behind the one-click
// crop, and links back to the Moon & Sun page for anything else.
export interface VideoStill {
  capture_id: string;
  label: string;
  kind: "lunar" | "solar" | "other";
  created_utc: string;
  width: number;
  height: number;
  n_stacked: number;
  source_name: string;
  preview_url: string;
  // The 16-bit TIFF of the same picture, when the backend found one on disk —
  // the full-quality copy to open elsewhere. Optional/nullable: an older backend
  // omits it and the viewer simply doesn't offer the download.
  tiff_url?: string | null;
  // Framing — the same four fields `VideoResult` carries, so both surfaces read
  // one decision. Optional: an older backend omits them and the card simply
  // offers nothing.
  crop_applied?: boolean;
  crop_available?: boolean;
  crop_trim_fraction?: number;
  source_width?: number;
  source_height?: number;
  crop_restorable?: boolean;
  // Anything the stack wants said about this picture (frames that couldn't be
  // aligned, a truncated tail frame). The same engine strings the Moon & Sun
  // card shows, so one picture reads the same on both. Optional: an older
  // backend omits them and the card simply says nothing extra.
  warnings?: string[];
  // How hard this picture was sharpened (0 = not at all), so the card can say so
  // in the same words the Moon & Sun page does. Optional: an older backend omits
  // it and a still made before sharpening existed reads as unsharpened.
  sharpen_amount?: number;
  // Whether that strength can still be changed without re-stacking. Optional:
  // an older backend omits it and the card simply offers no sharpening control,
  // which is what it did before this field existed.
  sharpen_editable?: boolean;
}

// "My life list" — one bundled catalog object and whether it has been captured.
// Matched server-side against the library's plate-solved target centres, so a
// captured tile can link straight to the picture.
export interface LifeListItem {
  catalog_id: string;
  /** Popular name, or "" for the many catalog entries without one. */
  name: string;
  type: string;
  con: string;
  blurb: string;
  size_arcmin: number | null;
  captured: boolean;
  safe_name: string | null;
  target_name: string | null;
  sep_deg: number | null;
  /** null for an object never captured, and for one captured but not yet stacked. */
  thumbnail_url: string | null;
}

export interface LifeListCounts {
  messier_captured: number;
  messier_total: number;
  other_captured: number;
  other_total: number;
}

export interface LifeList {
  messier: LifeListItem[];
  other: LifeListItem[];
  counts: LifeListCounts;
}

/** Which catalog objects are genuinely shootable tonight (`GET
 *  /api/life-list/tonight`) — ids only, because the page already holds every
 *  object's name, blurb and thumbnail and a second copy could only drift from
 *  the first.
 *
 *  `ids` is **best-first** in the planner's own ranking, so the order is worth
 *  keeping: in this view catalog order says nothing. Empty when no observing
 *  location is known, when the Sun never sets, or when nothing clears the floor
 *  — `location_source` says which. */
export interface LifeListTonight {
  ids: string[];
  /** "settings" | "fits" | "none". */
  location_source: string;
  /** The altitude floor the answer was measured against. */
  min_altitude_deg: number;
}

/** One entry of the app's glossary — a heading, the prose under it, and a
 *  stable anchor so `/glossary#fwhm` lands on it. `body` is markdown (a couple
 *  of entries need a bullet list), rendered by `glossaryMarkdown.tsx`. The
 *  heading carries every spelling of the term, including the expansion in its
 *  brackets, so searching it as a substring needs no separate alias list. */
export interface GlossaryTerm {
  slug: string;
  term: string;
  body: string;
}

export interface Glossary {
  /** The page's own lead paragraph, written in the same file as the terms. */
  intro: string;
  terms: GlossaryTerm[];
}

/** One object still missing from a nearly-finished constellation. The
 *  observability fields are set only on the one that's best placed tonight
 *  (`tonight_catalog_id`); every other row leaves them null. */
export interface NearlyThereObject {
  catalog_id: string;
  name: string;
  type: string;
  blurb: string;
  max_altitude_deg: number | null;
  minutes_above_min_alt: number | null;
  usable_start_utc: string | null;
  usable_end_utc: string | null;
}

/** "You're one away from finishing Orion — and it's up tonight."
 *  (`GET /api/life-list/nearly-there`; `null` when no constellation is close,
 *  so the card self-hides.) */
export interface NearlyThere {
  con: string;
  /** Full constellation name ("Orion"), or the abbreviation when unknown. */
  constellation: string;
  captured: number;
  total: number;
  missing: NearlyThereObject[];
  tonight_catalog_id: string | null;
  /** "settings" | "fits" | "none" — lets the card explain a missing tonight pick. */
  location_source: string;
}

// "My wishlist" — an object the owner explicitly saved as "I want to shoot this".
// Distinct from the life list (a *fixed* catalogue of famous objects) and from
// the planner's generic suggestions: this is the list they built themselves.
export interface WishlistItem {
  catalog_id: string;
  /** Popular name, or "" for the many catalog entries without one. */
  name: string;
  type: string;
  con: string;
  blurb: string;
  size_arcmin: number | null;
  added_utc: string;
  /** Same match as the life list, so the two screens can never disagree. */
  captured: boolean;
  safe_name: string | null;
  target_name: string | null;
  /** null for an object not captured, and for one captured but not yet stacked. */
  thumbnail_url: string | null;
}

export interface WishlistCounts {
  saved: number;
  captured: number;
}

export interface Wishlist {
  items: WishlistItem[];
  counts: WishlistCounts;
}

/** One wishlisted object genuinely usable in tonight's dark window
 *  (`GET /api/wishlist/tonight`). Scored by the same altitude/window/Moon blend
 *  every other planning card uses. */
export interface WishlistTonightObject {
  catalog_id: string;
  name: string;
  type: string;
  con: string;
  blurb: string;
  captured: boolean;
  safe_name: string | null;
  max_altitude_deg: number;
  minutes_above_min_alt: number;
  moon_separation_deg: number;
  moon_up_fraction: number | null;
  usable_start_utc: string | null;
  usable_end_utc: string | null;
  transit_utc: string | null;
  score: number;
}

/** `up` is empty — and the card self-hides — when nothing saved is up, the list
 *  is empty, or no location is known; `saved`/`location_source` say which. */
export interface WishlistTonight {
  saved: number;
  up: WishlistTonightObject[];
  location_source: string;
}

export interface BestPicture {
  safe: string;
  target_name: string;
  run_id: number;
  output_basename: string;
  timestamp_utc: string;
  n_frames_used: number;
  canvas_w: number;
  canvas_h: number;
  total_exposure_s: number | null;
  noise_sigma: number | null;
  has_preview: boolean;
  has_fits: boolean;
  has_tiff: boolean;
  preview_url: string;
  // Quality-blend score in [0, 1], relative to this Library's own collection.
  score: number;
  // When this picture's subs were **shot** (observing nights, ISO `YYYY-MM-DD`,
  // bucketed server-side) — as opposed to `timestamp_utc`, when the stack ran.
  // Null/absent for a run recorded before the app knew; a caller then drops the
  // date rather than passing off a processing stamp as a capture date.
  capture_night_start?: string | null;
  capture_night_end?: string | null;
  /** How many observing **nights** those subs came from. The window above
   *  cannot say — 15→18 Nov is equally consistent with two nights and with
   *  four — and the count is what makes a picture sound like the work it was.
   *  Absent for a run recorded before the app tracked it; say nothing then. */
  capture_nights?: number | null;

  // True when this is the picture the user pinned as its target's cover ("Set as
  // cover" in History): it represents that target here instead of the newest
  // stack, and is floated above the ranked tail so the automatic ranking can't
  // hide it. Absent from an older backend, which never pinned anything.
  pinned?: boolean;
  // "What am I looking at?" — the offline catalog's plain-language type
  // ("galaxy") and one-line blurb, so a surface that shows this picture away
  // from its target page (the slideshow) can caption it in the app's own words.
  // Optional: an older backend omits both, and the caption then just names the
  // target.
  object_type?: string;
  blurb?: string;
  // The other half of the same already-resolved catalogue match: the designation
  // ("M42") and the common name ("Orion Nebula"). The type and the blurb
  // *describe* the object; these two *name* it, which is what the viewer's
  // ready-to-post share caption opens on. Optional/"" for an unmatched target and
  // on an older backend — the caption then falls back to the target's own name,
  // exactly as it did before.
  object_id?: string;
  object_name?: string;
  /** How many single-frame field-fulls of sky this picture's canvas covers
   *  (`webapp/field_fulls.py`) — the same per-run figure the Gallery card and
   *  the History listing carry. `total_exposure_s` and `n_frames_used` above are
   *  the *target's* totals; on a mosaic they are spread across the raster, so a
   *  caption quoting them describes the sum of the picture rather than the part
   *  on the wall. Absent / null / ≤1 on a single field and on an older backend,
   *  which reads as "no scaling" — exactly today's wording. */
  field_fulls?: number | null;
}

export interface UnexportedEditItem {
  safe: string;
  target_name: string;
  run_id: number;
  timestamp_utc: string;
}

// One target whose displayed picture no longer includes every sub it has: subs
// accepted and located that the stack does not contain — shot after it ran, or set
// aside while it was being made and since put back by the app itself. Exactly the
// number the target's own page shows (`NewLight`), because both come off one
// server-side rule; the reasoning is on `/api/new-subs-waiting`. Every field is
// optional-safe (defaulted server-side) so an older backend simply reports nothing.
export interface NewSubsWaitingItem {
  safe: string;
  target_name: string;
  run_id?: number | null;
  stacked_utc?: string;
  n_frames_used?: number;
  n_new_subs: number;
}

export interface LogEntry {
  seq: number;
  ts: string;
  level: string;
  levelno: number;
  logger: string;
  message: string;
}

export interface Job {
  id: string;
  kind: string;
  target: string | null;
  state: string;
  phase: string;
  done: number;
  total: number;
  detail: string;
  created_utc: string | null;
  started_utc: string | null;
  finished_utc: string | null;
  error: string | null;
  /** Stable canonical failure category set server-side (webapp/jobs.py), preferred
   * over string-matching the raw `error`. Absent on an older backend. */
  error_kind?: string | null;
  result: Record<string, unknown> | null;
  /** What the automatic drizzle this job chose will cost, once it has chosen —
   * absent on every other job, and on an older backend. The owner asked to be
   * told the estimate before an automatic drizzle runs and then left alone
   * (sign-off item 19); `autoDrizzleCostLine` turns this into that sentence. */
  auto_drizzle?: AutoDrizzleCost | null;
}

/** The numbers behind "Drizzling ×1.5 — about 14 h (a plain stack would take
 * about 2 h)", measured from this target's own past runs (`webapp/drizzletime.py`). */
export interface AutoDrizzleCost {
  /** Super-resolution scale the run chose (1.2–1.5). */
  scale: number;
  /** Estimated seconds for the drizzled run — `null` with no timed history. */
  drizzle_seconds: number | null;
  /** …and for the plain stack it replaces. `null` together with the above. */
  plain_seconds: number | null;
  /** How many of the target's past runs the rate was taken over. */
  basis_runs: number;
  /** `false` when every basis run was timed by a different build. */
  same_engine: boolean;
}

/** An import job that has been sitting in the queue too long, and the job holding
 * the single serial worker. See `webapp/jobqueue.py` — `null` on a healthy queue,
 * which is the ordinary answer. */
export interface ImportWaiting {
  job_id: string;
  queued_utc: string;
  waiting_hours: number;
  n_waiting: number;
  holder_id?: string | null;
  holder_kind?: string | null;
  holder_target?: string | null;
  holder_hours?: number | null;
}

export interface JobQueueHealth {
  waiting?: ImportWaiting | null;
}

export interface StackOptionField {
  key: string;
  label: string;
  type: "bool" | "int" | "float" | "str" | "enum" | "curve";
  group: "simple" | "advanced";
  default: unknown;
  min: number | null;
  max: number | null;
  step: number | null;
  options: string[] | null;
  option_labels?: Record<string, string> | null;
  help: string | null;
  depends_on: string | null;
  // Display units, when the engine's own unit is not what a beginner should be
  // typing. "percent" = the stored value is a fraction in (0, 1] that the form
  // shows and accepts as 0–100 with a "%" suffix; the stored value is unchanged.
  // Absent/null on every other field, which renders the raw number as before.
  unit?: "percent" | null;
  // The bundled glossary entry explaining the *concept* this control acts on
  // ("sigma-clipping"), so the label can link at `/glossary#sigma-clipping`.
  // `help` says what the control does; this says what the word means. Absent on
  // most fields and on every backend older than it — then nothing is rendered.
  glossary?: string | null;
}

export interface SystemInfo {
  version: string;
  data_root: string;
  cpu_count: number | null;
  cpu_workers: number | null;
  gpu_available: boolean;
  astap: {
    found: boolean;
    path: string | null;
    star_db_found?: boolean;
    star_db_dir?: string | null;
    star_db_count?: number;
    runs?: boolean;
    version?: string | null;
    hint?: string;
    error?: string;
  };
  disk: {
    total_gb?: number; used_gb?: number; free_gb?: number;
    /** Raw counts (additive; absent on an older backend). Prefer these — the
     *  `*_gb` fields are decimal, the rest of the UI is binary. */
    free_bytes?: number; total_bytes?: number;
  };
  memory: {
    total_gb?: number; available_gb?: number;
    /** The ceiling one stack is priced against right now, and which control set
     *  it — `env` (ASTROSTACK_MAX_STACK_GB, which overrides the Settings field),
     *  `setting`, `available` (~70 % of free RAM — the default, and the only one
     *  that changes between days) or `fallback`. Additive; absent on an older
     *  backend, where the page keeps its old wording. */
    stack_budget_gb?: number;
    stack_budget_source?: string;
  };
  folders?: {
    incoming: { path: string; exists: boolean; writable: boolean };
    library: { path: string; exists: boolean; writable: boolean };
    /** The unsafe nested-folder layout's plain sentence, or null. While set the
     *  server refuses every delete, merge, cache clear and scan (§10). Optional:
     *  an older backend omits it. */
    layout_conflict?: string | null;
  };
  watcher_enabled: boolean;
  /** The single job worker: alive, and how long its job has gone without
   *  progress (seconds). Additive; absent on an older backend. */
  worker?: {
    alive: boolean;
    current: {
      id: string; kind: string; target: string | null;
      running_s: number; since_progress_s: number; stuck: boolean;
    } | null;
  };
}

export type Settings = Record<string, unknown> & {
  resolved_incoming_dir: string;
  resolved_library_root: string;
};

// --- editor ---------------------------------------------------------------

export interface EditOp {
  id: string;
  label: string;
  group: string;
  stage: string;
  proxy_safe: boolean;
  is_stretch: boolean;
  heavy?: boolean;
  help: string | null;
  /** The glossary entry for what this op *is* ("stretching", "scnr") — see
   *  `StackOptionField.glossary`. Absent on most ops and on an older backend. */
  glossary?: string | null;
  params: StackOptionField[];
}

export interface OpInstance {
  uid: string;
  id: string;
  enabled: boolean;
  params: Record<string, unknown>;
}

export interface Recipe {
  version?: number;
  base_run_id?: number | null;
  updated_utc?: string | null;
  ops: OpInstance[];
}

/** The most recent *other* run's saved editor recipe, offered for one-click
 * carry-over onto a re-stacked run. `run_id` is null when none exists. */
export interface PreviousRecipe {
  run_id: number | null;
  ops: OpInstance[];
  count: number;
}

/** The user's library-wide default editor recipe ("my house style"), offered as
 * a one-click seed on any run with no saved edit. `count` is 0 when unset. */
export interface DefaultRecipe {
  ops: OpInstance[];
  count: number;
}

export interface Preset {
  id: string;
  label: string;
  group: string;
  ops: { id: string; params: Record<string, unknown>; enabled?: boolean; uid?: string }[];
}

/** The library's Adaptive-Auto "taste" profile: the active per-parameter `biases`
 * the owner built up by giving Auto plain-language feedback, a plain-language
 * `note` explaining how Auto shifted (`null` when neutral), and a `neutral` flag.
 * An unset profile reads as neutral — Auto then behaves exactly as its data-driven
 * default. Served by `…/editor/auto-preferences`. */
export interface AutoPreferences {
  biases: Record<string, number>;
  note: string | null;
  neutral: boolean;
  /** Said only when recency decay has actually eased a taste back toward the
   * measured default (`null` otherwise), so the fade is never silent. */
  fade_note?: string | null;
  /** Said only in answer to a feedback tap that left Auto's recipe for this run
   * **byte-for-byte unchanged** because the stored taste had nowhere to go — a
   * bias already at its cap (so the fourth identical tap on any chip), or the
   * one-sided "Core looks flat" on a picture Auto is not holding back. `null`
   * whenever the tap moved something, on a tap with no run context, and on
   * every read endpoint. */
  limit_note?: string | null;
  /** `{cue: why}` for the chips that cannot move **this** picture, so the row can
   * mark them before they are tapped: the stored taste is at its limit, or the
   * value Auto measured for this image already is (a deep clean mosaic has no
   * smoothing to ease back; a very noisy one has none left to add). Only the
   * run-scoped GET answers about a picture, so it is `{}` on the library-wide
   * read and on the feedback POST. A marked chip is still worth tapping — the
   * profile is library-wide — which is what each sentence says. */
  inert_cues?: Record<string, string>;
}

/** The measured cues Auto-process read from a run's own data to build its recipe
 * (the *causal inputs* behind the ops), served by `…/editor/auto-analysis`. Every
 * field is nullable so it degrades gracefully: sky/noise are null when the proxy
 * can't be measured, `median_fwhm`/`sharpen_radius` are null with no solved stars,
 * and `trim_fraction` is null on a single-field (non-trimmed) stack. */
export interface AutoAnalysis {
  sky: number | null;            // measured normalized sky level (0..1)
  sky_sigma: number | null;      // robust background noise σ
  noisy: boolean | null;         // coarse noisy verdict
  noise_fraction: number | null; // 0..1 denoise/sharpen crossfade weight
  median_fwhm: number | null;    // target's median star FWHM (px)
  sharpen_radius: number | null; // unsharp radius Auto sized from the stars (px)
  is_mosaic: boolean;
  trim_fraction: number | null;  // fraction of frame trimmed as ragged mosaic edge
  // What the trim *would* remove, even when auto-crop is off — so the UI can offer
  // the crop without claiming it happened. Optional: an older backend omits both.
  trim_fraction_available?: number | null;
  auto_crop?: boolean;           // whether this recipe trimmed the border at all
}

/** A coarse content-classification hint served by `…/editor/preset-suggestion`:
 * "this looks like a star cluster / nebula / galaxy — try the matching preset?".
 * `preset_id` is null when nothing is clearly one archetype (no chip shown). */
export interface PresetSuggestion {
  preset_id: string | null;  // a BUILTIN_PRESETS id, or null when unsure
  label: string | null;      // that preset's display label
  reason: string | null;     // short plain-language "why" (e.g. "mostly point-like stars…")
  confidence: number;        // 0..1 (0 when declined)
}

/** Whether "check it at full size" can answer for a run + recipe, and what it
 *  would show. `available: false` always carries a plain-language `reason` — the
 *  preview is already 1:1, or the recipe's geometry makes "which part of the
 *  picture is this?" unanswerable. Absent on an older backend, which the caller
 *  reads as "don't offer it". */
/** Which source pixels a rendered full-size window actually covers, as the
 *  server clamped it — `x`/`y`/`width`/`height` in the **full canvas**'s own
 *  pixels, alongside that canvas's size. The browser can only ever report a
 *  fraction of the preview it clicked, and with a crop in the recipe that maps to
 *  somewhere it cannot compute, so this is the one authoritative answer to "which
 *  part of my picture am I looking at?". Comes back on the loupe response's
 *  `X-Loupe-Window` header; `null` on an older backend that doesn't send it. */
export interface LoupeWindow {
  x: number;
  y: number;
  width: number;
  height: number;
  canvas_width: number;
  canvas_height: number;
  proxy_scale: number;
  /** The same rectangle as 0..1 fractions of the **rendered preview**, which is a
   *  different frame whenever the recipe crops. Deliberately not clamped: a
   *  window clamped inside the canvas can hang over a crop's edge, and saying so
   *  lets the marker be drawn clipped rather than slid inward. Absent on a
   *  backend older than v0.329.6, and on a degenerate crop. */
  preview_x?: number;
  preview_y?: number;
  preview_width?: number;
  preview_height?: number;
}

export interface LoupeInfo {
  available: boolean;
  reason: string | null;
  /** Whether `reason` names something the user can undo to get the check back
   *  (a rotation, a geometry op ahead of a background pass) as opposed to a
   *  refusal nothing can be done about (the picture is already shown whole).
   *  Optional: a backend that predates it simply doesn't say, and the editor
   *  then stays as quiet as it always was. */
  fixable?: boolean;
  /** Labels of this recipe's enabled ops whose full-size *window* is not the
   *  picture — they measure the whole image through a channel the window can't
   *  carry, so the strength they show there isn't the export's. See
   *  `windowFidelity.ts`. Absent on a backend older than v0.493.7. */
  unvouched_ops?: string[];
  proxy_scale: number;
  size_px: number;
  canvas_width: number | null;
  canvas_height: number | null;
}

export interface Histogram {
  bins: number;
  edges: number[];
  r: number[];
  g: number[];
  b: number[];
  empty?: boolean;
  errors?: string[];
  // Live preview runs on a downscaled proxy of the (possibly huge) master.
  // proxy_scale = full_width / proxy_width (>=1); proxy_width is the proxy's
  // pixel width. Surfaced so the editor can tell the user the preview is
  // downscaled and set expectations vs the full-res export.
  proxy_scale?: number;
  proxy_width?: number;
  proxy_height?: number;
  // Dims of the *rendered* preview after the recipe's geometry ops (crop/rotate/
  // resize) reshape the frame — what the preview PNG actually measures. The editor
  // sizes its image box from these so a cropped preview fills the box instead of
  // letterboxing inside the un-cropped aspect (which mis-aligns overlays). Equal to
  // proxy_width/height when the recipe has no reshaping geometry op; absent on an
  // older backend (fall back to the proxy dims).
  render_width?: number;
  render_height?: number;
  // True when this run is a mosaic (uneven panel overlap → coverage spans a
  // range). The "Coverage leveling" op only does something on a mosaic, so the
  // editor uses this to tell the user when the control is a no-op here.
  is_mosaic?: boolean;
  // True when an enabled Deconvolution op's PSF collapses on the decimated
  // preview proxy, so the live preview understates the effect the full-res
  // export applies. Surfaced as an honest advisory (the sub-pixel blur simply
  // isn't representable on the proxy grid — see deconvUnderstatesCaption).
  deconv_preview_understates?: boolean;
  // True when an enabled Star-reduction op runs on a decimated preview, where its
  // erosion footprint rounds to whole proxy pixels and the stars themselves are
  // partly decimated away — so the preview's star reduction is not the export's
  // (measured 0.63x–1.58x, no consistent direction). Surfaced as an honest
  // advisory (see starReduceDiffersCaption). Key name kept for compatibility.
  star_reduce_preview_overstates?: boolean;
  // True when an enabled Sharpen op's radius, shrunk by proxy_scale, goes
  // sub-pixel on the decimated preview, so the unsharp mask collapses towards the
  // identity and the live preview shows only a fraction of the local contrast the
  // full-res export adds (see sharpenUnderstatesCaption). Absent on an older backend.
  sharpen_preview_understates?: boolean;
  // True when an enabled Noise-reduction op is set to **bilateral** on a proxy
  // decimated enough that its physically-matched window reaches far fewer samples
  // than the export's — so the preview leaves visibly more grain than the saved
  // picture will (measured up to 2x). Wavelet and TV match their export and are
  // never flagged (see denoiseUnderstatesCaption). Absent on an older backend.
  denoise_preview_understates?: boolean;
  // True when an enabled Hot-pixel removal op is *skipped* on the decimated
  // preview: striding turns a real star into a lone isolated pixel, which is the
  // signature the op treats as a defect, so previewing it erased stars the export
  // never touches. The preview leaves the image alone and says so (see
  // hotPixelsSkippedCaption); the export still cleans the frame. Absent on an
  // older backend.
  hot_pixels_preview_skipped?: boolean;
  // Robust per-channel sky-background medians + colour-cast verdict over the
  // finished display image (sky population only, so stars/target don't pull it),
  // so the editor can show whether the background ended up neutral (see
  // skyCastCaption). Absent on an older backend.
  sky_cast?: SkyCast;
  // "Does my colour look right?" — the same finished display image, measured over
  // the *object* population instead of the sky and compared against what this
  // object's catalog family (emission / reflection nebula) actually looks like.
  // `null` far more often than not: only a catalog-identified emission or
  // reflection nebula whose colour is clearly right, or clearly wrong, says
  // anything at all. Absent on an older backend.
  colour_check?: ColourCheck | null;
  // True when this run is already in display space (a re-opened editor export, so
  // no default stretch runs). The one-click "Neutralize background" fix only lands
  // in display space — where the cast is measured — when an explicit stretch is
  // enabled OR the run is already display-space, so the editor only offers it then.
  // Absent on an older backend (treated as false).
  already_display?: boolean;
  // Which white-balance path an enabled colour-calibration op ran on this live
  // preview (the one-click Auto recipe includes one), so the editor can show the
  // same read-out the History Info panel shows for the autonomous auto-edit (see
  // autoColorCalCaption). null/absent when no colour-cal op ran or on an older
  // backend. On the decimated proxy Gaia falls back to gray-star, so mode_used
  // here reflects what the preview actually applied.
  color_cal?: AutoColorCal | null;
}

export interface SkyCast {
  r: number | null;
  g: number | null;
  b: number | null;
  neutral: boolean;
  cast: string;
  deviation: number;
}

// One plain-language line about the finished picture's colour, built server-side
// (seestack/colourcheck.py) from the object's catalog family plus the measured
// colour of the object pixels. `ok` picks a reassuring vs advisory tone; the
// text is already phrased for a beginner and names the fix when there is one.
export interface ColourCheck {
  ok: boolean;
  family: string;    // "emission" | "reflection"
  expected: string;  // "red-pink" | "blue"
  text: string;
}

// Which white-balance path the unattended auto-edit ran. `mode_used` is one of
// "gray_star" | "gaia" (star-based), "background_neutral" (the too-few-stars
// fallback), or "none" (couldn't balance at all).
export interface AutoColorCal {
  mode_used: string;
  n_stars_used: number;
  notes?: string;
  // True only on a *live preview* whose decimated proxy held too few resolvable
  // stars for the star-based balance the full-res export will manage — i.e. the
  // colour on screen is genuinely not the colour that gets saved. Absent on a
  // full-res render and on an older backend.
  proxy_fallback?: boolean;
}

export interface PsfSuggestion {
  fwhm_px: number | null;
  psf_sigma: number | null;
  /** The same star on the edited run's master grid — what the value was
   *  derived from. `fwhm_px` stays in the frames' own QC units. Absent on an
   *  older backend. */
  master_fwhm_px?: number | null;
}

export interface DenoiseSuggestion {
  noise_sigma: number | null;
  strength: number | null;
}

export interface SharpenSuggestion {
  fwhm_px: number | null;
  radius: number | null;
  /** As on `PsfSuggestion`. */
  master_fwhm_px?: number | null;
}

export interface StarSizeSuggestion {
  fwhm_px: number | null;
  size: number | null;
  /** As on `PsfSuggestion`. */
  master_fwhm_px?: number | null;
}

export interface LevelsSuggestion {
  /** Data-driven black/white points for the Levels op, or null when there's no
   * useful suggestion (too few finite pixels / a near-empty range). */
  black: number | null;
  white: number | null;
  /** Optional midtone (gamma) lift that lands the typical tone at a pleasant grey
   * after the black/white points; null when no meaningful lift exists. */
  gamma?: number | null;
  /** The display-space grey (0..1) the gamma lift aims for, so the UI can name the
   * goal the number solves for; null when there's no gamma suggestion. */
  gamma_target?: number | null;
}

export interface StretchSuggestion {
  /** Data-driven asinh Strength + Black point for the tone.stretch op, or null
   * when there's no useful suggestion (too few finite pixels / no dynamic range). */
  stretch: number | null;
  black: number | null;
  /** The display-space grey (0..1) the strength lands the sky median at, so the UI
   * can name the goal the number solves for; null when there's no suggestion. */
  target_bg?: number | null;
}

export interface HighlightSuggestion {
  /** The smallest "Hold back highlights" step that reopens the run's blown-out
   * bright core, or null when there's no suggestion — no bright core, one too
   * small to be anything but a star, one barely clipped, one already saturated
   * at capture (nothing to bring back), or one the knob can't meaningfully
   * reopen. The button hides on null rather than implying a problem. */
  strength: number | null;
  /** Share (0..1) of that core rendering flat white today while still carrying
   * structure in the linear data — the severity the button can name. */
  flat_fraction?: number | null;
  /** Size of the measured core in proxy pixels. */
  core_px?: number | null;
}

export interface CurveSuggestion {
  /** Ordered [x, y] control points for a gentle starting tone curve, or null when
   * there's no useful suggestion (too few finite pixels / degenerate range /
   * typical tone already at or above the target grey). */
  points: [number, number][] | null;
  /** The display-space grey (0..1) the midtone lift aims for, so the UI can name
   * the goal the curve solves for; null when there's no suggestion. */
  target_bg?: number | null;
}

export interface TrimSuggestion {
  is_mosaic: boolean;
  /** Fractional (0..1) crop rectangle for the largest well-covered area, or null
   * when there's nothing worth trimming (single-field / uniform / full-frame). */
  crop: { x0: number; y0: number; x1: number; y1: number } | null;
}

/** Whether a run's **saved** recipe still carries a crop an older build's border
 * trim got wrong — see `/api/…/editor/crop-health` and `webapp/stale_crop.py`.
 *
 * The D1 fixes re-derive the *trim*; nothing re-derives a crop already written
 * into a stored recipe, and that recipe is what the editor, the hero image, the
 * Library card and the share sheet all replay. Read-only: a small crop may be the
 * owner's own framing, so this only ever reports. */
export interface CropHealth {
  stale: boolean;
  /** Share of the canvas the saved crop keeps (0..1), or null if it has none. */
  stored_keep_fraction: number | null;
  /** Share the current border rule would keep, or null when it can't be measured
   * (no coverage map beside the run) — which is never reported as stale. */
  suggested_keep_fraction: number | null;
  /** The crop a one-click re-seed would write; null means "remove the crop
   * entirely" (the rule wants the full frame). Only meaningful when `stale`. */
  suggested_crop: { x0: number; y0: number; x1: number; y1: number } | null;
}

/** One target whose newest saved edit carries an older build's over-trim —
 * see `/api/over-trimmed-pictures`. */
export interface OverTrimmedItem {
  safe: string;
  target_name: string;
  run_id: number;
  stored_keep_fraction?: number | null;
  suggested_keep_fraction?: number | null;
}

/** One target whose *displayed* picture is still a flat linear stack — see
 * `/api/unstretched-pictures`. `run_id` is the run whose linear preview is the
 * picture being shown, so a caller can link straight to it in the editor. */
export interface UnstretchedItem {
  safe: string;
  target_name: string;
  run_id: number;
  /** True when that run carries an edit its owner saved and never exported, so
   * the card is unstretched *and* their work is invisible on it. The standing
   * hint's advice ("press Auto") is the one thing to withhold there — Auto
   * replaces a saved recipe. Optional: an older backend omits it, and the wall
   * then says exactly what it said before. */
  unexported_edit?: boolean;
}

/** One target whose *displayed* picture is only a few subs deep on any one patch
 * of sky — see `/api/unstretched-pictures`.
 *
 * The count and the field-fulls scale travel rather than the quotient, because
 * `thinStackWarning` names *both* on a mosaic ("your 30 subs are spread across
 * about 9 fields of sky, so a typical part …"), and that is the same function the
 * Gallery card's badge already asks. */
export interface ThinPictureItem {
  safe: string;
  target_name: string;
  run_id: number;
  n_frames_used: number;
  /** How many single-frame field-fulls of sky the run's canvas covers. Null on a
   *  single field and wherever the shape can't be measured — the depth is then
   *  the frame count, exactly as every other consumer of this figure reads it. */
  field_fulls?: number | null;
}

/** One folder of `incoming/` holding subs the library has no frame row for —
 * see `/api/incoming-lag`. Every field is defaulted server-side, so an older
 * backend that has no such endpoint simply reports nothing. */
export interface IncomingLagItem {
  folder: string;
  target_name: string;
  n_on_disk: number;
  n_imported: number;
  n_waiting: number;
  /** Of `n_waiting`, how many the last whole-library scan opened and could not
   *  read. Optional: an older backend omits it and the reader sees 0, which is
   *  what every healthy folder reports anyway. */
  n_unreadable?: number;
  newest_utc: string;
  /** How long the folder has sat unchanged — i.e. how long these have waited. */
  still_hours: number;
}

/** `checked: false` means *nobody has looked* (no watcher listing to judge
 * against), which is a different statement from "nothing is waiting" and has to
 * stay tellable apart: the note renders nothing either way, but only one of them
 * is evidence. */
export interface IncomingLagResponse {
  n_waiting: number;
  n_folders: number;
  /** Of `n_waiting`, how many are files the app has opened and cannot read —
   *  damaged or headerless, so no scan will ever import them. When this equals
   *  `n_waiting`, nothing is actually waiting and offering a scan would be a
   *  promise nothing can keep. Optional, for an older backend. */
  n_unreadable?: number;
  checked_utc: string;
  checked: boolean;
  items: IncomingLagItem[];
}

export interface CalibrationMaster {
  id: number;
  name: string;
  kind: "dark" | "flat" | "bias";
  filename: string;
  n_frames: number;
  method: string;
  exposure_s: number | null;
  gain: number | null;
  sensor_temp_c: number | null;
  bayer_pattern: string | null;
  width_px: number;
  height_px: number;
  created_utc: string;
  exists: boolean;
  // What the source frames' own `IMAGETYP` cards said, and the server's
  // plain-language verdict on whether that agrees with the kind of master this
  // is. Both absent on masters built before v0.356.0, and `header_note` is null
  // whenever no frame carried a card we recognise — a camera that doesn't write
  // one is silent, not suspect.
  header_kinds?: Record<string, number> | null;
  header_note?: { severity: "ok" | "warn"; message: string } | null;
  // The coldest and warmest source frame, and the server's sentence for a
  // master dark whose own frames straddle two nights. `sensor_temp_c` alone is
  // a *median*, so a dark built from a cold night and a warm one is stamped
  // with a temperature no frame was shot at — and a median that happens to land
  // on your subs makes the mismatch check report a perfect match. All three are
  // absent on masters built before the range was recorded, and `temp_note` is
  // null whenever there is nothing to say (an ordinary one-night folder, a
  // camera that writes no `CCD-TEMP`, and every flat and bias).
  sensor_temp_min_c?: number | null;
  sensor_temp_max_c?: number | null;
  temp_note?: { severity: "ok" | "warn"; message: string } | null;
}

// A Seestar Moon/Sun video capture sitting in the incoming folder (a `*_video/`
// folder the deep-sky scanner skips), and its finished lucky-imaging still if
// one has been made.
export interface VideoFile {
  name: string;
  size_bytes: number;
}

// What one "how picky should we be?" setting would give you on this capture,
// measured from the grading pass's own per-frame scores.
export interface VideoKeepOption {
  percent: number;
  n_frames: number;
  // Median sharpness of the kept frames ÷ that of a typical frame in the capture.
  sharpness_vs_typical: number;
  // √N — roughly how much cleaner than a single frame the average is.
  noise_gain: number;
}

// "How steady was your capture?" — optional, because a still stacked by an older
// version didn't keep the scores. Absent → the panel simply doesn't render.
export interface VideoSharpnessProfile {
  // Frame scores sharpest-first, rescaled so the best frame is 1.0.
  curve: number[];
  // Where the setting used falls along that curve, 0..1.
  cut_fraction: number;
  options: VideoKeepOption[];
  suggested_percent: number;
  spread: "steady" | "mixed" | "variable";
  summary: string;
}

// The sharpest single frame a "Check this capture" pass found. It answers "is
// this capture worth stacking at all?" — a cloud, a drift out of frame, a soft
// focus — in a couple of seconds rather than a couple of minutes. `note` is the
// backend's own sentence, and it says plainly that this is one noisy frame and
// the stack is the picture.
export interface VideoQuickLook {
  url: string;
  frame_number: number;
  n_graded: number;
  note: string;
}

export interface VideoResult {
  created_utc: string;
  source_name: string;
  width: number;
  height: number;
  keep_percent: number;
  n_graded: number;
  n_kept: number;
  n_stacked: number;
  n_align_failed: number;
  stride: number;
  warnings: string[];
  preview_url: string;
  tiff_url: string;
  sharpness?: VideoSharpnessProfile | null;
  // Framing. `crop_applied` — the still was trimmed to the disk, so width/height
  // are the cropped size and `source_*` the stack's own. `crop_available` — it
  // wasn't, and there is enough empty sky around the disk to be worth offering.
  // All optional: an older backend sends none of them and nothing is claimed.
  crop_applied?: boolean;
  crop_available?: boolean;
  // Fraction of the frame the crop trims, or would trim (0..1).
  crop_trim_fraction?: number;
  source_width?: number;
  source_height?: number;
  // How hard this picture was sharpened (0 = not at all). Optional: a still
  // stacked before sharpening existed sends nothing and reads as unsharpened.
  sharpen_amount?: number;
  // True when that strength can still be changed from the saved picture, with no
  // second decode. Optional/false from an older backend, which then simply
  // doesn't offer the control.
  sharpen_editable?: boolean;
  // True when the still was cropped in place and its full frame is still saved
  // beside it, so the crop can be undone in one click.
  crop_restorable?: boolean;
  // True when the picture was stacked before AstroStack could read the camera's
  // colour filter, from a capture that needs it — so it is grey and carries the
  // sensor mosaic as a fine mesh, and re-stacking would fix it. Optional: an
  // older backend sends nothing and nothing is claimed.
  colour_stale?: boolean;
  // 1 = camera resolution; 1.5 = the stack drizzled onto a finer grid, with
  // `drizzle_note` the one sentence saying which and why. Optional: an older
  // backend sends neither and nothing is claimed.
  drizzle_scale?: number;
  drizzle_note?: string;
  // True when the clip this picture was stacked from has changed on disk since
  // (most often: stacked while it was still copying in). Optional: an older
  // backend, or a still stacked before the stamp existed, claims nothing.
  source_changed?: boolean;
}

export interface VideoCapture {
  id: string;
  label: string;
  kind: "lunar" | "solar" | "other";
  folder_name: string;
  // The night folder, set only when another capture shares this folder name
  // (a per-night layout repeats `Lunar_video`). Optional: older backends omit it.
  night?: string;
  files: VideoFile[];
  total_bytes: number;
  result: VideoResult | null;
  // The grade-only pass ("Check this capture"), when one has been run. Optional:
  // an older backend never sends it and the panel simply doesn't appear.
  sharpness?: VideoSharpnessProfile | null;
  // The sharpest frame that same pass found. Optional and independent of
  // `sharpness`: a grade recorded before the quick look existed has the scores
  // but no picture, and nothing renders.
  quicklook?: VideoQuickLook | null;
}

export interface VideoList {
  // False when the container has no ffmpeg — the page shows `hint` instead of
  // offering a button that could only fail.
  available: boolean;
  hint: string | null;
  incoming_dir: string;
  captures: VideoCapture[];
}

// A folder under `incoming/` whose *frames' own* `IMAGETYP` cards say they are
// calibration frames. Nothing is inferred from a folder's name: a folder whose
// frames don't declare a kind is never listed, so on a camera that writes no
// card this list is simply empty and the card self-hides.
export interface IncomingCalibrationFolder {
  /** Path-safe id; the server re-resolves the folder from it (no path from us). */
  id: string;
  name: string;
  rel_path: string;
  kind: "dark" | "flat" | "bias";
  /** What the sampled frames said, e.g. `{ dark_flat: 4 }` in the dark slot. */
  declared: Record<string, number>;
  n_frames: number;
  n_sampled: number;
  exposure_s: number | null;
  gain: number | null;
  sensor_temp_c: number | null;
  width_px: number | null;
  height_px: number | null;
  suggested_name: string;
  /** The master already covering these frames, if any — so we can say "you
   * already have this one" instead of inviting a duplicate. */
  have_master: { id: number; name: string } | null;
}

export interface IncomingCalibration {
  incoming_dir: string;
  folders: IncomingCalibrationFolder[];
}

// "Do my masters actually cover my targets?" — for each master, how many of the
// library's targets the *unattended* binder would apply it to (so the roll-up
// promises exactly what the app does on its own), plus the targets no master
// covers at all.
export interface CalibrationCoverage {
  n_targets: number;
  masters: {
    id: number;
    name: string;
    kind: string;
    n_covered: number;
    covered: string[];
    missed: string[];
    // Why each missed target misses, in one plain-language clause ("your subs are
    // 10s, this dark is 30s"). Optional: an older backend sends only `missed`, so
    // the tooltip falls back to the bare name list.
    missed_detail?: { name: string; reason: string }[];
    // Targets this master IS bound to but only reaches *part* of — a dark
    // against a target shot at two different sub lengths. `covered`/`missed` are
    // still the binder's own answer; this is the half the roll-up used to be
    // silent about. Optional: an older backend omits both.
    n_partial?: number;
    partial_detail?: { name: string; reason: string }[];
  }[];
  uncovered: string[];
  // The acquisition numbers each uncovered target would need a dark shot at —
  // what turns "build a matching dark" into something a beginner can act on.
  // Optional: an older backend omits it and the nudge stays generic.
  // `exposures_s` is the set `exposure_s` is the median of: a target shot at
  // 10 s one night and 30 s the next has a median of 20 s, and a night of 20 s
  // darks matches nothing the owner owns.
  uncovered_detail?: {
    name: string; exposure_s: number | null; gain: number | null;
    exposures_s?: number[] | null;
    // …and which *nights* those subs were shot on, as the same `[[°C, how many]]`
    // tally `calibration-suggestions` serves. "Shoot a dark at 10 s, gain 80" is
    // a complete instruction for a cooled camera; this one is uncooled, so the
    // temperature is set by when you go out — and it is what the finished run's
    // advisory judges the dark by. Optional: an older backend omits it and the
    // hint keeps today's wording.
    sensor_temps_c?: [number, number][] | null;
  }[];
  // Whether auto-calibration is actually switched on. With it off (the default) a
  // "covered" master is one the app *can* apply — the user still picks it on the
  // Stack form — so the page must not promise it will be used automatically.
  // Optional: an older backend omits it (treated as off).
  auto_apply?: boolean;
}

// "Does my camera have broken pixels?" — a census of the photosites each
// *pedestal* master (dark/bias) says are hot or stuck dark, plus the server's
// one-line verdict. Only masters that could be read appear, so a row with no
// entry simply shows nothing.
export interface CalibrationDefects {
  masters: {
    id: number;
    n_defects: number;
    n_pixels: number;
    fraction: number;
    // True when the count is too large to be credible as sensor defects, so no
    // repair map would be built from this master — a different thing from a
    // clean sensor, and the note says which.
    refused: boolean;
    measurable: boolean;
    // Null on a clean sensor: there is nothing to act on, and a "0 broken
    // pixels" line would be one more row of copy for no gain.
    note: { severity: "ok" | "warn"; message: string; detail: string } | null;
  }[];
  // The action beside the measurement: one click that turns the repair on for
  // every future stack (the Stack form's own switch, written into the global
  // stack defaults so the hands-off chain gets it too). Null when there is
  // nothing repairable to offer it for — a clean sensor, or a map the ceiling
  // refused, where turning it on would do nothing.
  repair: {
    state: "on" | "off";
    message: string;
    detail: string;
    action: string;
  } | null;
}

export interface CalibrationSuggestions {
  params: {
    exposure_s: number | null; gain: number | null; sensor_temp_c: number | null;
    // The target's *distinct* sub lengths, shortest first, grouped by the
    // engine's own tolerance. `exposure_s` above is their median, which is a
    // claim that there is only one — false on a target shot at 10 s one night
    // and 30 s the next, where it names a length no sub was shot at. The
    // finished run judges a dark against all of them, so the form does too.
    // Optional: an older backend omits it and the form keeps the single number.
    exposures_s?: number[] | null;
    // The subs' temperatures tallied as `[°C, how many]`, coldest first, rounded
    // to the tenth of a degree a `CCD-TEMP` card carries. `sensor_temp_c` above
    // is their median, which is the same claim of uniformity `exposures_s` exists
    // to disprove — and an *uncooled* sensor follows the ambient, so a target
    // shot across two seasons holds a 20 °C spread against a 5 °C tolerance. The
    // finished run judges a dark against every sub's temperature, so the form
    // does too. Optional: an older backend omits it and the form keeps the
    // single number.
    sensor_temps_c?: [number, number][] | null;
    // The target's *distinct* gains, lowest first. `gain` above is their median,
    // and gain is the one acquisition number with no correction behind it — a
    // dark carries the gain-dependent readout pedestal, so a gain-mismatched
    // dark mis-subtracts at a perfectly matched exposure and temperature and
    // nothing rescales it. A short list rather than a tally because gain is a
    // discrete setting. Optional: an older backend omits it and the form keeps
    // the single number.
    gains?: number[] | null;
    // The target's modal raw frame size, so the form can flag a master built
    // for a different camera/binning (which would fail the stack outright).
    // Optional: an older backend omits them.
    width_px?: number | null; height_px?: number | null;
    // The subs' modal colour-filter phase (`BAYERPAT`), so the form can flag a
    // *flat* built on a different one — the engine refuses it, because dividing
    // the raw Bayer mosaic by a flat one phase out corrects red photosites with
    // green values and tints every frame. Optional: an older backend omits it.
    bayer_pattern?: string | null;
  };
  dark_master_id: number | null;
  flat_master_id: number | null;
  flat_dark_master_id: number | null;
  bias_master_id: number | null;
  scores: Record<string, number>;
  n_frames: number;
  // The engine's own exposure/temperature/gain mismatch thresholds, so the
  // Stack form's pick-time warnings fire on exactly the pairs the run will
  // complain about. Optional: an older backend omits it and the form falls back
  // to its mirrored constants (see `calibrationFit.ts`).
  tolerances?: {
    exposure_frac?: number | null;
    temp_c?: number | null;
    temp_min_share?: number | null;
    gain_frac?: number | null;
  } | null;
  // What the *unattended* stack would bind for these same subs — the stricter
  // "best master we're confident about", as opposed to the fields above, which
  // are the best master of each kind you own. The two can disagree, so the form
  // prefers these where they exist and its "Use recommended" then lands on the
  // masters a walk-away stack would have used. Absent on an older backend, and
  // an empty object means "nothing confident" — in both cases the form keeps its
  // best-available recommendation and its existing cautions.
  confident?: {
    dark_master_id?: number | null;
    flat_master_id?: number | null;
    flat_dark_master_id?: number | null;
    bias_master_id?: number | null;
    scale_dark_to_light?: boolean | null;
  } | null;
}

export interface UploadResult {
  target: string;   // folder the files landed in ("" = Unsorted)
  saved: { name: string; bytes: number }[];
  skipped: { name: string; bytes: number }[];   // already present
  rejected: { name: string; reason: string }[]; // not FITS / unsafe / no room
  bytes_written: number;
  job_id: string | null;
  folders?: string[];  // top-level folders kept from a folder drop (may be absent)
}

/** The folders under `incoming/` that already hold subs, and the target each one
 *  became — so the upload form can offer "add to a target you already have"
 *  instead of a blank box. See `webapp.routers.upload.upload_destinations`. */
export interface UploadDestinationsResult {
  destinations: { target: string; folder: string; n_frames: number }[];
}

function encodeRecipe(recipe: Recipe): string {
  const bytes = new TextEncoder().encode(JSON.stringify(recipe));
  let bin = "";
  bytes.forEach((b) => (bin += String.fromCharCode(b)));
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_");
}

/** `?run_id=N` for a finite positive run id, else nothing (server default). */
function runQuery(runId?: number): string {
  return typeof runId === "number" && Number.isFinite(runId) && runId > 0
    ? `?run_id=${runId}` : "";
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      detail = (await res.json()).detail ?? detail;
    } catch {
      /* ignore */
    }
    throw new Error(`${res.status}: ${detail}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

/** Body for the two Auto endpoints' optional per-run "trim the ragged border?"
 * override. `undefined` sends no body at all, which the backend reads as "use the
 * saved `auto_crop_border` setting" — so the default call is byte-identical to
 * what every earlier build sent. */
function autoCropBody(autoCrop?: boolean): { body?: string } {
  return autoCrop === undefined ? {} : { body: JSON.stringify({ auto_crop: autoCrop }) };
}

/** `GET /api/updates` — what the NAS update helper last reported. */
export interface UpdatesStatus {
  running_version: string;
  helper: "missing" | "ok" | "stale";
  helper_seen_at: number | null;
  state: "idle" | "checking" | "updating" | "rolling_back";
  job: { id: string; action: string; started_at: number } | null;
  pending: { id: string; action: string } | null;
  checked_at: number | null;
  available: { version: string | null; commit?: string; committed_at?: number } | null;
  update_available: boolean;
  rollback: { to_version: string | null; needs_restore_data: boolean; backup: string | null } | null;
  last_result: {
    id: string | null; action: string | null; ok: boolean; message: string;
    finished_at: number; log_tail: string[];
  } | null;
  /** The app's own running and queued jobs — what an update or a rollback
   *  would stop (running first). Absent from an older server. */
  jobs_in_progress?: {
    id: string; kind: string; target: string | null; state: string; started_utc: string | null;
  }[];
}

export const api = {
  // targets
  listTargets: () => req<Target[]>("/api/targets"),
  getTarget: (safe: string) => req<Target>(`/api/targets/${safe}`),
  createTarget: (name: string) =>
    req<Target>("/api/targets", { method: "POST", body: JSON.stringify({ name }) }),
  patchTarget: (
    safe: string,
    body: { notes?: string | null; tags?: string[]; name?: string },
  ) =>
    req<Target>(`/api/targets/${safe}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteTarget: (safe: string, removeFiles: boolean) =>
    req(`/api/targets/${safe}?remove_files=${removeFiles}`, { method: "DELETE" }),
  mergeTargets: (into: string, sources: string[]) =>
    req<MergeOutcome>("/api/targets/merge",
      { method: "POST", body: JSON.stringify({ into, sources }) }),
  mergeSuggestions: () =>
    req<MergeSuggestion[]>("/api/targets/merge-suggestions"),
  cleanupSuggestions: () =>
    req<CleanupSuggestion[]>("/api/targets/cleanup-suggestions"),
  skippedFolders: () =>
    req<SkippedIncomingFolder[]>("/api/targets/skipped-folders"),
  targetThumbnailUrl: (safe: string) => `/api/targets/${safe}/thumbnail`,
  identifyTarget: (safe: string) =>
    req<ObjectInfo | null>(`/api/targets/${safe}/identify`),
  sessionRecap: (safe: string) =>
    req<SessionRecap | null>(`/api/targets/${safe}/session-recap`),
  // "Tonight, live" — the session happening right now (or the trailing one, with
  // `active` false). Polled while the page is open, so it stays cheap: a
  // read-only aggregation of the frames table, no pixels touched.
  liveSession: (safe: string) =>
    req<LiveSession | null>(`/api/targets/${safe}/live-session`),
  autoStackHold: (safe: string) =>
    req<AutoStackHold | null>(`/api/targets/${safe}/autostack-hold`),
  autoStackThinHold: (safe: string) =>
    req<AutoStackThinHold | null>(`/api/targets/${safe}/autostack-thin-hold`),
  cleanestShot: (safe: string) =>
    req<CleanestShot | null>(`/api/targets/${safe}/cleanest-shot`),
  grainierNewest: (safe: string) =>
    req<GrainierNewest | null>(`/api/targets/${safe}/grainier-newest`),
  // "This picture was made by an older AstroStack" — what a re-stack would give
  // back, named as a gain. `null` (the common case) means say nothing.
  restackGain: (safe: string) =>
    req<RestackGain | null>(`/api/targets/${safe}/restack-gain`),
  // "Some of your subs came back after this picture was made" — automation put
  // set-aside subs back after the newest stack ran. `null` means say nothing.
  restoredSubs: (safe: string) =>
    req<RestoredSubs | null>(`/api/targets/${safe}/restored-subs`),
  // "Your picture doesn't include everything you've shot" — the subs the
  // *displayed* picture is missing, through the same rule the Dashboard note and
  // the catch-up batch ask. `null` means say nothing.
  targetNewLight: (safe: string) =>
    req<NewLight | null>(`/api/targets/${safe}/new-light`),
  stackHealth: (safe: string, runId?: number) =>
    req<StackHealth | null>(
      `/api/targets/${safe}/stack-health` +
        (runId != null ? `?run_id=${runId}` : ""),
    ),
  bestFrame: (safe: string) =>
    req<BestFrame>(`/api/targets/${safe}/best-frame`),
  targetNights: (safe: string) =>
    req<NightSummary[]>(`/api/targets/${safe}/nights`),
  mosaicMap: (safe: string) =>
    req<MosaicDepthMap | null>(`/api/targets/${safe}/mosaic-map`),
  focusTrend: (safe: string) =>
    req<FocusTrend | null>(`/api/targets/${safe}/focus-trend`),
  transparencyTrend: (safe: string) =>
    req<TransparencyTrend | null>(`/api/targets/${safe}/transparency-trend`),
  // `want` asks for more than the default three windows — the finish forecast
  // counts to the n-th window for an n-night goal, so a 5-night goal needs 5.
  // The 14-night scan behind it is unchanged, so this is a bigger slice of the
  // same search; omit it and the response is byte-for-byte what it always was.
  nextSession: (safe: string, want?: number) =>
    req<NextSession>(`/api/plan/next-session/${safe}`
      + (want ? `?want=${encodeURIComponent(String(want))}` : "")),
  // Download URL for the next-session windows as a .ics calendar file (one-tap
  // "Add to calendar"). A plain href/download, not a fetch — the browser hands
  // the file to the OS calendar.
  nextSessionIcsUrl: (safe: string) =>
    `/api/plan/next-session/${safe}/calendar.ics`,
  // "Best time of year to shoot this" — twelve months of observability for a
  // known target (empty months ⇒ the strip self-hides).
  bestMonths: (safe: string) =>
    req<BestMonths>(`/api/plan/best-months/${safe}`),
  // "Is the Moon going to wash this out tonight?" — a Moon-interference readout
  // for a known target (null moon ⇒ the card self-hides).
  moonInterference: (safe: string) =>
    req<MoonInterferenceResponse>(`/api/plan/moon/${safe}`),
  // "Try something new tonight" — famous showpieces the user hasn't captured
  // that are well-placed tonight (empty list ⇒ the card self-hides).
  suggestTargets: () => req<SuggestResponse>(`/api/plan/suggest`),
  // Download URL for a *suggested* (not-yet-captured) showpiece's next windows as
  // a .ics calendar file. Catalog ids can contain spaces ("NGC 7000"), so encode.
  suggestIcsUrl: (catalogId: string) =>
    `/api/plan/suggest/${encodeURIComponent(catalogId)}/calendar.ics`,
  // Download URL for "Your imaging log" — a plain CSV record of every finished
  // stack (date, target, subs, integration, sharpness, calibration, noise). A
  // href/download, not a fetch: the browser saves the file.
  imagingLogUrl: () => `/api/imaging-log.csv`,
  // Whether the unattended pass finishes this target's new stacks into a
  // picture: the per-target override (`null` = follow the library setting), the
  // library setting, and the effective answer — resolved server-side so a
  // screen and the pipeline cannot disagree about one target.
  getAutoEditPref: (safe: string) =>
    req<AutoEditPref>(`/api/targets/${safe}/auto-edit`),
  setAutoEditPref: (safe: string, autoEdit: boolean | null) =>
    req<AutoEditPref>(`/api/targets/${safe}/auto-edit`, {
      method: "PUT",
      body: JSON.stringify({ auto_edit: autoEdit }),
    }),
  getIntegrationGoal: (safe: string) =>
    req<{ goal_s: number | null }>(`/api/targets/${safe}/integration-goal`),
  setIntegrationGoal: (safe: string, goalS: number | null) =>
    req<{ goal_s: number | null }>(`/api/targets/${safe}/integration-goal`, {
      method: "PUT",
      body: JSON.stringify({ goal_s: goalS }),
    }),

  // frames
  // Page through the whole target rather than capping at one request: one good
  // S30 night is ~2,100 × 10 s subs, so a fixed limit silently hid the newest
  // frames from the table, keyboard grading, "Reject worst" ordering and the
  // Stack pre-flight guards. We fetch fixed-size pages until a short page proves
  // we've reached the end, so callers always receive the complete, consistently
  // sorted list.
  listFrames: async (safe: string, sort = "id", order = "asc"): Promise<Frame[]> => {
    const pageSize = 2000;
    const all: Frame[] = [];
    for (let offset = 0; ; offset += pageSize) {
      const page = await req<Frame[]>(
        `/api/targets/${safe}/frames?sort=${sort}&order=${order}&limit=${pageSize}&offset=${offset}`,
      );
      all.push(...page);
      if (page.length < pageSize) break;
    }
    return all;
  },
  patchFrame: (safe: string, id: number, body: Record<string, unknown>) =>
    req<Frame>(`/api/targets/${safe}/frames/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  bulkFrames: (safe: string, body: Record<string, unknown>) =>
    req<{ changed: number; changed_ids: number[]; note?: string | null }>(
      `/api/targets/${safe}/frames/bulk`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  // Opt-in "set this night aside": reject the accepted subs of one capture night
  // (bounded by a NightSummary's start/end). Returns the touched ids for undo.
  setAsideNight: (safe: string, start_utc: string, end_utc: string) =>
    req<{ changed: number; changed_ids: number[] }>(
      `/api/targets/${safe}/frames/set-aside-night`,
      { method: "POST", body: JSON.stringify({ start_utc, end_utc }) },
    ),
  // "Those subs are gone — carry on without them." Database-only and undone
  // automatically by the next scan if the files come back.
  setMissingAside: (safe: string) =>
    req<{ changed: number; changed_ids: number[] }>(
      `/api/targets/${safe}/frames/set-missing-aside`, { method: "POST" },
    ),
  rejectSummary: (safe: string) =>
    req<{
      counts: Record<string, number>;
      total: number;
      // Server-side plate-solve *setup* classification (v0.84.1+). Reliable for
      // the star-database case too; older backends omit it and the frontend
      // falls back to detecting it from `counts`.
      solve_setup_problem?: { kind: "astap" | "database" | "scratch"; frames: number; cannot_run?: boolean } | null;
      // Plain-language grouped "why were some frames left out?" breakdown
      // (v0.159.2+). Older backends omit it, so it's optional.
      summary?: RejectionSummary;
      // Storage preflight (v0.232.0+): accepted subs whose files aren't on disk
      // right now, and the accepted total they were counted over. Older backends
      // omit both, so the callout self-hides.
      n_missing_files?: number;
      n_accepted?: number;
      // True when the on-demand deep-image rescue would actually engage on this
      // target — the server's own answer, so the "Try harder to locate these"
      // button is never offered where the job would stand down. Older backends
      // omit it, which reads as false and shows no button (today's behaviour).
      deep_rescue_offered?: boolean;
      // Up to three example frames per reject bucket whose cause is *visible* in
      // the sub (trailed / clouds / soft), keyed by the same bucket keys as
      // `summary.buckets`. Older backends omit it, which reads as "no strip".
      examples?: Record<string, { frame_id: number; name: string }[]>;
    }>(
      `/api/targets/${safe}/frames/reject-summary`,
    ),
  // Was the sky on this target's latest night brighter than usual? Derived from
  // the sky level QC already measures on every sub. `read` is null whenever the
  // data can't support an honest answer, so the card self-hides.
  skyBrightness: (safe: string) =>
    req<{ read: SkyBrightnessRead | null }>(
      `/api/targets/${safe}/frames/sky-brightness`,
    ),
  autoGradePreview: (safe: string, sensitivity?: string) =>
    req<GradeReport>(
      `/api/targets/${safe}/frames/auto-grade${sensitivity ? `?sensitivity=${sensitivity}` : ""}`,
    ),
  autoGradeApply: (safe: string, sensitivity?: string) =>
    req<GradeReport>(
      `/api/targets/${safe}/frames/auto-grade/apply${sensitivity ? `?sensitivity=${sensitivity}` : ""}`,
      { method: "POST" },
    ),
  framePreviewUrl: (safe: string, id: number, size = 640, bayer?: string) =>
    `/api/targets/${safe}/frames/${id}/preview?size=${size}${bayer ? `&bayer=${bayer}` : ""}`,

  // stack
  optionsSchema: () => req<StackOptionField[]>("/api/stack/options/schema"),
  getStackDefaults: (safe: string) =>
    req<Record<string, unknown>>(`/api/targets/${safe}/stack-defaults`),
  pinnedStackDefaults: (safe: string) =>
    req<PinnedStackDefaults>(`/api/targets/${safe}/stack-defaults/pinned`),
  putStackDefaults: (safe: string, body: Record<string, unknown>) =>
    req<Record<string, unknown>>(`/api/targets/${safe}/stack-defaults`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** "Don't auto-drizzle this target" — merges `drizzle: false` into the
   * target's saved defaults, which the unattended chain reads as a choice and
   * never overrules. Reversible from the Stack form; nothing else is touched. */
  autoDrizzleOff: (safe: string) =>
    req<{ drizzle: boolean; saved: Record<string, unknown> }>(
      `/api/targets/${safe}/auto-drizzle-off`, { method: "POST" }),
  triggerStack: (safe: string, options: Record<string, unknown>) =>
    req<{ job_id: string }>(`/api/targets/${safe}/stack`, {
      method: "POST",
      body: JSON.stringify(options),
    }),
  listStackRuns: (safe: string) => req<StackRun[]>(`/api/targets/${safe}/stack-runs`),
  deleteStackRun: (safe: string, id: number) =>
    req(`/api/targets/${safe}/stack-runs/${id}`, { method: "DELETE" }),
  // Pin a run as the target's showcase "cover" (or clear with run_id null).
  setTargetCover: (safe: string, run_id: number | null) =>
    req<Target>(`/api/targets/${safe}/cover`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run_id }),
    }),
  updateStackRunNotes: (safe: string, id: number, notes: string) =>
    req<{ id: number; notes: string | null }>(
      `/api/targets/${safe}/stack-runs/${id}`,
      { method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ notes }) }),
  stackRunInfo: (safe: string, id: number) =>
    req<StackRunInfo>(`/api/targets/${safe}/stack-runs/${id}/info`),
  stackRunOptions: (safe: string, id: number) =>
    req<{ run_id: number; options: Record<string, unknown> }>(
      `/api/targets/${safe}/stack-runs/${id}/options`),
  stackEstimate: (
    safe: string,
    opts: {
      drizzle?: boolean; drizzle_scale?: number; drizzle_reject?: boolean;
      mosaic_canvas?: string; min_max_reject?: boolean; min_max_reject_count?: number;
      auto_reject?: boolean; sigma_kappa?: number; sigma_clip?: boolean;
    },
  ) => {
    const p = new URLSearchParams();
    if (opts.drizzle) p.set("drizzle", "true");
    if (opts.drizzle_scale != null) p.set("drizzle_scale", String(opts.drizzle_scale));
    if (opts.drizzle_reject) p.set("drizzle_reject", "true");
    if (opts.mosaic_canvas) p.set("mosaic_canvas", opts.mosaic_canvas);
    // Rejection knobs affect memory (extra min/max passes hold 2k canvas planes),
    // so pass them through to keep the pre-submit peak honest for a k>1 reject.
    if (opts.min_max_reject) p.set("min_max_reject", "true");
    if (opts.min_max_reject_count != null) p.set("min_max_reject_count", String(opts.min_max_reject_count));
    if (opts.auto_reject) p.set("auto_reject", "true");
    if (opts.sigma_kappa != null) p.set("sigma_kappa", String(opts.sigma_kappa));
    // Not a sizing knob — the backend defaults it to true (StackOptions' own
    // default) and reads it only for `rejection_reach`, so an unticked sigma
    // clip has to be said explicitly or the reach answer describes a stack the
    // user isn't running.
    if (opts.sigma_clip != null) p.set("sigma_clip", opts.sigma_clip ? "true" : "false");
    return req<StackEstimate>(`/api/targets/${safe}/stack-estimate?${p.toString()}`);
  },
  rejectionOutlook: (safe: string) =>
    req<RejectionOutlook>(`/api/targets/${safe}/rejection-outlook`),
  stackArtifactUrl: (
    safe: string, id: number, kind: "preview" | "jpeg" | "fits" | "tiff",
    northUp = false, nameplate = false, keepsake = false, scale = false,
    labelObjects = false, moon = false,
  ) => {
    const base = `/api/targets/${safe}/stack-runs/${id}/${kind}`;
    if (kind !== "jpeg") return base;
    // Only the share-friendly JPEG honours north_up (rotate so North is up),
    // nameplate (bake the acquisition-data caption over the picture), keepsake
    // (mat the picture on a dark card with its name and acquisition data set
    // beneath it, for printing or posting), scale (draw the angular scale bar
    // and the North/East compass onto the picture, from the run's own solve) and
    // label_objects (draw the named catalog objects in the field — the same pins
    // the "What's in it?" overlay shows, baked in so they travel with the file).
    // moon adds the "Moon for scale" disc to the scale marks — a faint circle
    // the true angular size of the full Moon. It is an *addition* to `scale`,
    // measured off the same bar, so the server ignores it on its own.
    const params: string[] = [];
    if (northUp) params.push("north_up=true");
    if (nameplate) params.push("nameplate=true");
    if (keepsake) params.push("keepsake=true");
    if (scale) params.push("scale=true");
    if (labelObjects) params.push("label_objects=true");
    if (moon) params.push("moon=true");
    return params.length ? `${base}?${params.join("&")}` : base;
  },
  // The run's *stored* preview PNG, turned so celestial North is up — the saved
  // bytes rotated on the way out, not a re-render. Deliberately its own helper
  // rather than a flag on `stackArtifactUrl`: the bare artifact URLs stay
  // WCS-aligned for every surface that embeds them, and only a caller that wants
  // to *look at* a turn on a picture it must not replace asks for this.
  stackPreviewNorthUpUrl: (safe: string, id: number) =>
    `/api/targets/${safe}/stack-runs/${id}/preview?north_up=true`,
  // "See what stacking removed" — a transparent PNG tinting where outlier
  // rejection dropped samples, sized to the run's stored preview so it lays
  // straight over it. Only runs whose `rejection.has_map` is true have one.
  // `northUp` composes the same on-the-fly turn `stackPreviewNorthUpUrl` applies
  // to the picture underneath, so the tint stays in register with a North-up
  // *view* instead of having to step aside; off by default, so the bare URL is
  // unchanged for every surface that already embeds it.
  stackRejectionOverlayUrl: (safe: string, id: number, northUp = false) =>
    `/api/targets/${safe}/stack-runs/${id}/rejection-overlay` +
    (northUp ? "?north_up=true" : ""),
  // "Make it your wallpaper" — the finished preview cropped to a device aspect
  // (phone/desktop/square), auto-centred on the target, downloaded as a JPEG.
  stackWallpaperUrl: (
    safe: string, id: number, aspect: "phone" | "desktop" | "square",
    northUp = false,
  ) => `/api/targets/${safe}/stack-runs/${id}/wallpaper?aspect=${aspect}` +
    (northUp ? "&north_up=true" : ""),
  // "Zoom clip" — a short looping push-in on the finished picture and back out,
  // for posting somewhere that rewards motion. Built and cached server-side from
  // the run's own picture (the same native render the wallpaper and share JPEG
  // come off, falling back to the stored preview where that would be a different
  // picture); a run with no preview simply has none.
  stackZoomClipUrl: (safe: string, id: number) =>
    `/api/targets/${safe}/stack-runs/${id}/zoom-clip`,
  // "What's in this picture?" — catalog objects that fall inside a run's field.
  stackAnnotations: (safe: string, id: number) =>
    req<StackAnnotations>(`/api/targets/${safe}/stack-runs/${id}/annotations`),
  stackFraming: (safe: string, id: number) =>
    req<StackFraming | null>(`/api/targets/${safe}/stack-runs/${id}/framing`),
  // The finished picture as a native-resolution PNG (same look as the preview
  // thumbnail, just full-size instead of the 1024px preview cap) — the direct
  // answer to "why is my downloaded picture low-res?".
  stackFullResPngUrl: (safe: string, id: number, northUp = false) =>
    `/api/targets/${safe}/stack-runs/${id}/full-res-png` +
    (northUp ? "?north_up=true" : ""),
  // How big that download will be, without rendering it — the menus print the
  // file's size, which an unedited mosaic's border trim and an edit's crop make
  // differ from the canvas. width/height are null when it can't be said exactly.
  stackFullResPngSize: (safe: string, id: number, northUp = false) =>
    req<FullResPngSize>(
      `/api/targets/${safe}/stack-runs/${id}/full-res-png/size` +
      (northUp ? "?north_up=true" : "")),
  stackRenderUrl: (
    safe: string, id: number, stretch: number, black: number, northUp = false,
  ) =>
    `/api/targets/${safe}/stack-runs/${id}/render?stretch=${stretch}&black=${black}` +
    (northUp ? "&north_up=true" : ""),
  stackRenderSuggestion: (safe: string, id: number) =>
    req<{
      stretch: number | null; black: number | null; target_bg?: number;
      // The rotation (deg) that puts celestial North up, or null when the run has
      // no usable WCS / the correction is trivial (so no "North up" toggle).
      north_up_deg?: number | null;
      // True when the picture on screen is a *processed* one (the one-click
      // "Process target" Auto edit), so a plain slider save would replace it
      // with a flat stretch of the raw stack — the panel warns before the fact.
      processed_preview?: boolean;
      // …and true when that run's recipe is still on disk, so the save can
      // re-bake the processed picture instead (rotation and all).
      can_keep_processed?: boolean;
    }>(`/api/targets/${safe}/stack-runs/${id}/render-suggestion`),
  // "One frame vs your stack" reveal — a single raw sub next to the finished
  // stack, so a beginner sees what stacking bought them.
  oneSubVsStack: (safe: string, id: number) =>
    req<{
      available: boolean;
      n_frames: number | null;
      sub_exposure_s: number | null;
      integration_s: number | null;
      // How the two halves were made comparable: "stretch" (a plain linear run,
      // both rendered through the same tone curve) or "recipe" (a "Process
      // target" Auto edit, both put through that run's own edit). Optional so an
      // older backend that doesn't send it still reads as the plain case.
      matched_by?: string | null;
    }>(`/api/targets/${safe}/stack-runs/${id}/one-sub-vs-stack`),
  // The concrete "stacking cut your noise ~N×" number (lazy, best-effort — null
  // for an edited/older run or an unmeasurable image).
  // `expected_verdict` is the engine's reading of the ratio against √N
  // ("expected" | "low" | null, from `seestack.stackhealth.noise_vs_expected`) —
  // the same judgement the "How's my stack?" note uses, so the threshold lives
  // in one place rather than being re-typed here.
  // `expected_frames` is the N that verdict was made against and
  // `expected_basis` says which count it is: "stack" (the run's own frames) or
  // "mosaic_centre" (the depth at the crop the ratio was measured over, the only
  // honest yardstick on a mosaic canvas). Both optional, so an older backend
  // still reads as the plain single-field case.
  oneSubVsStackNoise: (safe: string, id: number) =>
    req<{
      ratio: number | null;
      expected_verdict?: string | null;
      expected_frames?: number | null;
      expected_basis?: string | null;
      // The run's own canvas flag, served beside the basis so the celebratory
      // badge can drop its sub count on a mosaic even when no verdict resolved.
      is_mosaic?: boolean | null;
    }>(
      `/api/targets/${safe}/stack-runs/${id}/one-sub-vs-stack/noise`),
  // "Did it get better?" as a picture: one patch of sky from two of a target's
  // stacks, side by side at full resolution under one shared stretch. `a` is the
  // newest run and `b` the one before it, the same way round as /compare.
  // `available: false` (never an error) on an editor export either side, a canvas
  // too small for a patch, or no patch covered in both. `noise_ratio` is
  // sigma_previous / sigma_newest and is **null** unless `pixel_exact` — a resize
  // lowers the resampled side's per-pixel grain for reasons that have nothing to
  // do with stacking, so the number is withheld rather than guessed.
  noiseDeltaInfo: (safe: string, a: number, b: number) =>
    req<{
      available: boolean;
      patch_px?: number | null;
      pixel_exact?: boolean | null;
      noise_ratio?: number | null;
    }>(`/api/targets/${safe}/noise-delta/info?a=${a}&b=${b}`),
  noiseDeltaUrl: (safe: string, a: number, b: number) =>
    `/api/targets/${safe}/noise-delta?a=${a}&b=${b}`,
  // Where run `a`'s displayed preview sits on run `b`'s, by both masters' WCS —
  // what Compare's Split and Blink need once the two canvases differ (a mosaic
  // that grew). `northUpA`/`northUpB` say which side is showing the on-the-fly
  // North-up view, so the placement describes the bytes actually on screen.
  // `placeable: false` (never an error) when either side has no usable WCS, a
  // preview's geometry can't be reconciled, or the two share no sky.
  comparePlacement: (safe: string, a: number, b: number, northUpA = false,
    northUpB = false) =>
    req<ComparePlacement>(
      `/api/targets/${safe}/compare-placement?a=${a}&b=${b}`
      + `&north_up_a=${northUpA}&north_up_b=${northUpB}`),
  stackReferenceSubUrl: (safe: string, id: number) =>
    `/api/targets/${safe}/stack-runs/${id}/reference-sub`,
  // "Share your glow-up" — the reveal composed into one labelled, captioned
  // JPEG you can post. 404s on exactly the runs the reveal itself hides on, so
  // the button only ever appears where the card does.
  stackBeforeAfterUrl: (safe: string, id: number) =>
    `/api/targets/${safe}/stack-runs/${id}/before-after.jpg`,
  // "Watch your picture come together" progress reel (opt-in save_progress).
  stackProgressInfo: (safe: string, id: number) =>
    req<{ available: boolean; frames: number; format?: string }>(
      `/api/targets/${safe}/stack-runs/${id}/progress-info`),
  stackProgressUrl: (safe: string, id: number) =>
    `/api/targets/${safe}/stack-runs/${id}/progress`,
  // "Night after night" cross-run deepening reel (per target, ≥2 stacks).
  deepeningReelInfo: (safe: string) =>
    req<{
      available: boolean;
      n_stacks: number;
      first_subs?: number;
      last_subs?: number;
      first_utc?: string | null;
      last_utc?: string | null;
      /** "capture" when the series is ordered/dated by when its subs were shot,
       * "stack" when it falls back to when the stacks ran (see `deepeningReel`). */
      dated_by?: "capture" | "stack" | null;
      /** False when some step of the reel holds fewer subs than the one before
       * it — the series is ordered by when the subs were shot, not by depth, so
       * a single night stacked on its own can land last (see `deepeningReel`). */
      depth_monotone?: boolean | null;
      /** Running night count per step when the existing stacks already nest
       * ("night 1; nights 1–2; …"); null when they cannot be shown to. */
      night_steps?: number[] | null;
      /** Only on the unavailable branch: a target stacked once across several
       * nights, and what a re-stack with the clip switch on would give it. */
      reel_offer?: {
        run_id: number; nights: number; subs: number;
        last_duration_s?: number | null;
      } | null;
      format?: string;
    }>(`/api/targets/${safe}/deepening-reel/info`),
  deepeningReelUrl: (safe: string) => `/api/targets/${safe}/deepening-reel`,
  saveStackPreview: (
    safe: string, id: number, stretch: number, black: number, northUp = false,
    keepProcessed = false,
  ) =>
    // border_trimmed: the saved picture is an unedited mosaic's border-trimmed
    // rectangle (absent on the keep_processed path and on older servers).
    req<{ ok: boolean; border_trimmed?: boolean }>(`/api/targets/${safe}/stack-runs/${id}/preview`, {
      // north_up saves the image rotated so North is up, matching what the user
      // sees on screen when they save with the History "North up" toggle on.
      // keep_processed re-bakes a processed run's own saved edit instead of the
      // sliders, so rotating a finished picture doesn't flatten it (default
      // false — the plain stretch save, unchanged).
      method: "POST",
      body: JSON.stringify({ stretch, black, north_up: northUp,
                             ...(keepProcessed ? { keep_processed: true } : {}) }),
    }),

  // pipeline
  // `root` scans just that one folder, as its own target — the "bring this
  // skipped folder in anyway" path. Omitted (the Scan button) means the whole
  // incoming folder, exactly as before. The server confines the path to
  // incoming either way; it is never a way to name an arbitrary directory.
  scan: (root?: string) => req<{ job_id: string }>("/api/scan", {
    method: "POST",
    body: JSON.stringify(root ? { root } : {}),
  }),
  uploadDestinations: () =>
    req<UploadDestinationsResult>("/api/upload-destinations"),
  uploadFits: (
    fileList: File[],
    target: string,
    onProgress?: (loaded: number, total: number) => void,
    preserveFolders = false,
  ) => {
    // Multipart upload via XHR (not fetch) so we can report *upload* progress —
    // fetch exposes no upload-progress event, and a beginner sending several GB
    // over the browser needs to see it moving. The browser still sets the
    // multipart boundary Content-Type from the FormData body.
    const form = new FormData();
    if (target.trim()) form.append("target", target.trim());
    // Ask the server to keep the dropped folder's *directories* rather than
    // flattening them into filenames, so the scanner's Seestar folder convention
    // makes the real targets (M 31_sub → "M 31") instead of one Unsorted pile.
    // Only sent when we actually have folder paths, so a plain multi-file pick
    // posts exactly the body it always did.
    if (preserveFolders) form.append("preserve_folders", "true");
    // Send the file's folder-relative path when we have one (a folder drop bakes
    // it into ``name``; a ``webkitdirectory`` input exposes ``webkitRelativePath``)
    // so the server can keep two same-named subs from different session folders
    // distinct instead of dropping one as a duplicate.
    for (const f of fileList) form.append("files", f, f.webkitRelativePath || f.name);
    return new Promise<UploadResult>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/upload");
      if (onProgress) {
        xhr.upload.onprogress = (e) => {
          if (e.lengthComputable) onProgress(e.loaded, e.total);
        };
      }
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            resolve(JSON.parse(xhr.responseText) as UploadResult);
          } catch {
            reject(new Error("The server sent back a response we couldn't read."));
          }
          return;
        }
        let detail = xhr.statusText;
        try {
          detail = JSON.parse(xhr.responseText).detail ?? detail;
        } catch {
          /* ignore — keep the status text */
        }
        reject(new Error(`${xhr.status}: ${detail}`));
      };
      xhr.onerror = () =>
        reject(new Error("Upload failed — check your connection and try again."));
      xhr.send(form);
    });
  },
  qcSolve: (safe: string) =>
    req<{ job_id: string }>(`/api/targets/${safe}/qc-solve`, { method: "POST" }),
  // "Try harder to locate these subs": combine the un-located subs of a faint
  // target into one deeper image, plate-solve that once, and copy the position
  // back to each sub so the whole night can stack. Runs the rescue only — not
  // the per-sub solve ladder that already failed on every one of them.
  rescueUnsolved: (safe: string) =>
    req<{ job_id: string }>(
      `/api/targets/${safe}/rescue-unsolved`, { method: "POST" },
    ),
  processTarget: (safe: string) =>
    // `already_queued`: this target's process job was still waiting its turn, so
    // the server handed that one back instead of queuing a duplicate (absent on
    // an older backend).
    req<{ job_id: string; already_queued?: boolean }>(
      `/api/targets/${safe}/process`, { method: "POST" }),

  // jobs
  // Ask for the whole retained history (up to the backend's hard 2000 cap), not
  // the endpoint's silent default of 100 — otherwise the "Job history to keep"
  // setting (default 200) has no visible effect and "Clear finished" looks like
  // it deletes fewer jobs than it actually does (it clears DB-wide). Callers must
  // invoke it with no args (or an explicit number); never pass it straight as a
  // TanStack `queryFn`, which would hand the query context in as `limit`.
  listJobs: (limit = 2000) => req<Job[]>(`/api/jobs?limit=${limit}`),
  clearJobs: () => req<{ removed: number }>("/api/jobs/clear", { method: "POST" }),
  jobQueueHealth: () => req<JobQueueHealth>("/api/jobs/queue-health"),
  getJob: (id: string) => req<Job>(`/api/jobs/${id}`),
  /** "Create a report for Claude": re-run every library diagnostic as one job
   *  (`webapp.diagnostics.submit_report`). */
  startDiagnosticsReport: () =>
    req<{ job_id: string; state: string }>("/api/diagnostics/report", { method: "POST" }),
  cancelJob: (id: string) => req(`/api/jobs/${id}/cancel`, { method: "POST" }),

  // settings / system
  getSettings: () => req<Settings>("/api/settings"),
  putSettings: (patch: Record<string, unknown>) =>
    req<Settings>("/api/settings", { method: "PUT", body: JSON.stringify(patch) }),
  settingsExportUrl: () => "/api/settings/export",
  importSettings: (config: Record<string, unknown>) =>
    req<Settings>("/api/settings/import", {
      method: "POST",
      body: JSON.stringify(config),
    }),
  getSystem: () => req<SystemInfo>("/api/system"),
  astapTest: () => req<{
    ok: boolean; detail?: string | null; solved?: boolean; target?: string;
    frame?: string; ra_deg?: number | null; dec_deg?: number | null; elapsed_s?: number;
  }>("/api/system/astap-test", { method: "POST" }),
  reprocessAll: (staleOnly = false, deepRescan = false, autoEdit = false,
                 newLightOnly = false) =>
    req<{ job_id: string; already_running: boolean }>("/api/reprocess-all", {
      method: "POST",
      body: JSON.stringify({
        stale_only: staleOnly, deep_rescan: deepRescan, auto_edit: autoEdit,
        new_light_only: newLightOnly,
      }),
    }),
  reprocessStatus: () => req<ReprocessStatus>("/api/reprocess-status"),
  autoCastSummary: () => req<AutoCastSummary>("/api/auto-cast-summary"),
  autoHighlightSummary: () =>
    req<AutoHighlightSummary>("/api/auto-highlight-summary"),

  // sky viewer
  getSky: () => req<SkyData>("/api/sky"),
  /** The all-sky "My map" PNG, built server-side from the owner's own pictures. */
  myMapUrl: () => "/api/sky/my-map.png",
  /**
   * How much sky those pictures actually cover, measured from each run's own
   * WCS — never by counting pixels on the map, which is a non-equal-area
   * projection that also draws every picture larger than life. Pictures that
   * overlap on the sky are counted once; `summed_deg2` is what plain addition
   * would have said (absent on an older backend).
   */
  skyCoverage: () =>
    req<{
      deg2: number; sky_fraction: number; n_pictures: number;
      whole_sky_deg2: number; summed_deg2?: number;
    }>("/api/sky/coverage"),
  /** "Your universe" — the captured objects placed in depth by catalog distance. */
  getUniverse: () => req<UniverseData>("/api/sky/universe"),

  /** Targets whose most recent stack attempt failed, with nothing since. */
  getStackFailures: () => req<StackFailuresData>("/api/stack-failures"),

  // tonight — night planner. `date` (YYYY-MM-DD) plans an upcoming night instead
  // of tonight; omit it for tonight.
  getTonight: (opts?: { minAlt?: number; date?: string }) => {
    const qs = new URLSearchParams();
    if (opts?.minAlt != null) qs.set("min_alt", String(opts.minAlt));
    if (opts?.date) qs.set("date", opts.date);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return req<NightPlan>(`/api/plan/tonight${suffix}`);
  },
  getSite: () => req<ObservingSite>("/api/plan/site"),
  // "Best use of your scope right now": the user's *own* targets ranked by how
  // well-placed they are at this moment × how much another hour would help.
  // Read-only; returns an empty `picks` when there's nothing worth suggesting.
  getBestTonight: (limit?: number) =>
    req<BestTonight>(
      `/api/plan/best-tonight${limit != null ? `?limit=${limit}` : ""}`,
    ),

  // "Plan my week": which of your own targets to point at, on which of the next
  // few nights — the cross-target, multi-night view `getTonight` (one night, all
  // targets) and `nextSession` (one target, many nights) don't give. Read-only;
  // an empty `nights` means the card self-hides.
  getPlanWeek: (opts?: { nights?: number; minAlt?: number }) => {
    const qs = new URLSearchParams();
    if (opts?.nights != null) qs.set("nights", String(opts.nights));
    if (opts?.minAlt != null) qs.set("min_alt", String(opts.minAlt));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return req<PlanWeek>(`/api/plan/week${suffix}`);
  },
  // "Shoot these before they're gone": which of your own targets stop being
  // shootable within the season ahead. The library-wide half of
  // `/best-months/{safe}` — read-only, offline, and an empty `targets` means the
  // card says nothing.
  getSeasonClosing: (opts?: { weeks?: number; minAlt?: number }) => {
    const qs = new URLSearchParams();
    if (opts?.weeks != null) qs.set("weeks", String(opts.weeks));
    if (opts?.minAlt != null) qs.set("min_alt", String(opts.minAlt));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return req<SeasonClosing>(`/api/plan/closing${suffix}`);
  },
  // Download URL for the planned week as a .ics calendar file — one event per
  // night that has a pick, so "Saturday is your M 31 night" survives closing the
  // tab. Takes the same options as `getPlanWeek` so the file matches the card
  // that offers it. A plain href/download, not a fetch.
  planWeekIcsUrl: (opts?: { nights?: number; minAlt?: number }) => {
    const qs = new URLSearchParams();
    if (opts?.nights != null) qs.set("nights", String(opts.nights));
    if (opts?.minAlt != null) qs.set("min_alt", String(opts.minAlt));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return `/api/plan/week/calendar.ics${suffix}`;
  },

  // life list
  // The famous objects you've captured and the ones still to get. Read-only and
  // offline: the catalog ships with the app and the match reads only the target
  // registry, so it is cheap enough to ask on every visit.
  // The plain-language term reference the /glossary page renders. Bundled
  // markdown parsed server-side (`seestack/glossary.py`) — no library read, no
  // network, and the same file the historical desktop GUI's F1 key opened.
  getGlossary: () => req<Glossary>("/api/glossary"),
  getLifeList: () => req<LifeList>("/api/life-list"),
  // Just the tally, for the Dashboard's one-line nudge: the same counts block
  // `getLifeList` carries, without the ~160 catalog rows and the per-target
  // preview stat that decides their thumbnail URLs.
  lifeListCounts: () => req<LifeListCounts>("/api/life-list/counts"),
  // Which of those catalog objects are above the horizon long enough tonight —
  // the other half of the page's own "pick one and point the scope at it
  // tonight". Its own route because it costs an ephemeris pass over the whole
  // catalog where `getLifeList` is a registry walk.
  lifeListTonight: () => req<LifeListTonight>("/api/life-list/tonight"),
  nearlyThere: () => req<NearlyThere | null>("/api/life-list/nearly-there"),
  // Download URL for tonight's window on the object that would finish a
  // constellation, as a .ics calendar file. No id in the URL on purpose — the
  // server calendars the object it picked, so the file can never describe a
  // different night from the card.
  nearlyThereIcsUrl: () => `/api/life-list/nearly-there/calendar.ics`,
  // Download URL for "my Messier grid" — the whole life list as one shareable
  // JPEG, your pictures in the squares you have and dim numbered squares in the
  // ones you haven't. A href/download like the montage and the recap poster:
  // the browser saves the image, and the server writes nothing.
  lifeListGridUrl: () => "/api/life-list/grid.jpg",

  // wishlist — the objects the owner saved for themselves. Each toggle returns
  // the whole new list, so the star's answer *is* the refreshed state.
  getWishlist: () => req<Wishlist>("/api/wishlist"),
  addToWishlist: (catalogId: string) =>
    req<Wishlist>(`/api/wishlist/${encodeURIComponent(catalogId)}`, { method: "POST" }),
  removeFromWishlist: (catalogId: string) =>
    req<Wishlist>(`/api/wishlist/${encodeURIComponent(catalogId)}`, { method: "DELETE" }),
  wishlistTonight: (params?: { when?: string; minAlt?: number }) => {
    const q = new URLSearchParams();
    if (params?.when) q.set("when", params.when);
    if (params?.minAlt !== undefined) q.set("min_alt", String(params.minAlt));
    const qs = q.toString();
    return req<WishlistTonight>(`/api/wishlist/tonight${qs ? `?${qs}` : ""}`);
  },

  // gallery
  // `videos` is additive — an older backend doesn't send it, so read it as `?? []`.
  getGallery: () =>
    req<{ items: GalleryItem[]; videos?: VideoStill[] }>("/api/gallery"),
  // "My best pictures": the newest finished stack of every target, auto-ranked
  // best-first. Self-hides (empty items) until there are ≥2 finished pictures —
  // `minTargets` lowers that floor for a caller that only wants to *play* them
  // (the slideshow), and must come with its own query key so the two answers
  // never share a cache entry.
  getGalleryBest: (limit?: number, minTargets?: number) => {
    const q = [
      limit != null ? `limit=${limit}` : "",
      minTargets != null ? `min_targets=${minTargets}` : "",
    ].filter(Boolean).join("&");
    return req<{ items: BestPicture[]; n_finished?: number }>(
      `/api/gallery/best${q ? `?${q}` : ""}`,
    );
  },
  // How many pictures library-wide carry an edit that was saved and never
  // exported. Its own endpoint on purpose: it is deliberately cheap (one indexed
  // meta scan per target, no run listing), because the Dashboard asks it and
  // `/api/gallery` lists every run of every target.
  getUnexportedEdits: () =>
    req<{ count: number; items: UnexportedEditItem[] }>("/api/gallery/unexported-edits"),
  // Finish all of them in one cancellable job. The server re-scans and exports
  // exactly what the count above describes, so the browser never sends a list
  // that could have gone stale between the note rendering and the click.
  exportUnexportedEdits: () =>
    req<{ job_id: string; count: number }>("/api/gallery/unexported-edits/export",
      { method: "POST" }),
  // Which targets have light their newest picture doesn't include yet. Its own
  // endpoint for the same reason as the one above: the Dashboard asks it, and
  // the only other surface that knows is the per-target page you'd have to visit
  // to find out. Read-only — it never starts a stack.
  getNewSubsWaiting: () =>
    req<{ count: number; total_new_subs: number; items: NewSubsWaitingItem[] }>(
      "/api/new-subs-waiting"),

  // Which targets' saved edits still carry an older version's over-trim. Its own
  // endpoint for the same reason as the two above: a saved recipe is replayed on
  // the Library card and the share sheet, not only in the editor, so the question
  // "which pictures do I need to look at" had no surface at all. Read-only — it
  // never rewrites a recipe.
  getOverTrimmedPictures: () =>
    req<{ count: number; items: OverTrimmedItem[] }>("/api/over-trimmed-pictures"),

  // Which targets are showing a flat linear stack instead of a finished picture,
  // and which are showing one only a few subs deep. A linear master and a
  // finished auto-edit are both a dark-ish square on a 160px card, so the wall
  // could not tell them apart and neither can a beginner — and the only number
  // on the card is a target total, which on a mosaic says nothing about what one
  // patch of sky actually got. The app can answer both, and this is where it
  // says so. One endpoint because it is one wall on one visit: a second would
  // open every project a second time. Read-only; it never writes a recipe.
  // `thin`/`thin_count` are optional so an older backend reads as "nothing to
  // chip", which is what the wall did before they existed.
  // Settings → App updates. The page only asks; the NAS helper
  // (scripts/update_agent.py) does the work and reports back. See
  // webapp/routers/updates.py.
  getUpdates: () => req<UpdatesStatus>("/api/updates"),
  // Both send a JSON body on purpose: it is the CSRF guard (see the router).
  checkUpdates: () =>
    req<{ id: string; action: string }>("/api/updates/check", { method: "POST", body: "{}" }),
  // ``force``: go ahead although jobs are running or queued (the server
  // refuses with 409 otherwise, naming the job).
  applyUpdate: (version: string, force = false) =>
    req<{ id: string; action: string }>("/api/updates/apply", {
      method: "POST", body: JSON.stringify(force ? { version, force: true } : { version }),
    }),
  rollbackUpdate: (restoreData: boolean, force = false) =>
    req<{ id: string; action: string }>("/api/updates/rollback", {
      method: "POST",
      body: JSON.stringify({
        ...(restoreData ? { restore_data: true, confirm: "RESTORE" } : {}),
        ...(force ? { force: true } : {}),
      }),
    }),

  // The owner-requested #903 repair: which flat pictures the app had finished
  // with Auto before a restack flattened them (and which it leaves alone), and
  // the job that gives them back. See webapp/refinish.py.
  refinishPreview: () =>
    req<{
      refinish: { safe_name: string; name: string }[];
      left_alone: Record<string, { safe_name: string; name: string }[]>;
    }>("/api/unstretched-pictures/refinish"),
  startRefinish: () =>
    req<{ job_id: string; already_running: boolean }>(
      "/api/unstretched-pictures/refinish", { method: "POST" }),
  // The owner's 2026-10-28 ask: every picture nobody ever edited (no saved
  // recipe at all), finished with Auto in one go — and which flat ones it
  // leaves alone. See webapp/finishunedited.py.
  finishUneditedPreview: () =>
    req<{
      finish: { safe_name: string; name: string }[];
      left_alone: Record<string, { safe_name: string; name: string }[]>;
    }>("/api/unstretched-pictures/finish-unedited"),
  startFinishUnedited: () =>
    req<{ job_id: string; already_running: boolean }>(
      "/api/unstretched-pictures/finish-unedited", { method: "POST" }),
  getUnstretchedPictures: () =>
    req<{
      count: number;
      items: UnstretchedItem[];
      thin_count?: number;
      thin?: ThinPictureItem[];
    }>("/api/unstretched-pictures"),

  // Which folders of `incoming/` hold subs that never reached the library. Its
  // own endpoint for the same reason as the three above, and a different
  // question from `/api/jobs/queue-health`: that one asks whether an import is
  // *queued*, this one asks whether the frames are *there*, which is the only
  // signal that catches an import that was never queued at all. Read-only — it
  // never scans, and nothing it touches writes to `incoming/`.
  getIncomingLag: () => req<IncomingLagResponse>("/api/incoming-lag"),

  // logs
  getLogs: (level?: string, limit = 1000) =>
    req<{ logs: LogEntry[]; last_seq: number }>(
      `/api/logs?limit=${limit}${level ? `&level=${level}` : ""}`,
    ),

  // dashboard
  getStats: () => req<DashboardStats>("/api/stats"),
  getLastNight: () => req<LibrarySessionRecap | null>("/api/last-night"),
  getActivityCalendar: (months = 12) =>
    req<ActivityCalendar>(`/api/activity-calendar?months=${months}`),
  getLibraryProgress: () => req<TargetProgress[]>("/api/library-progress"),
  getLibrarySummary: () => req<LibrarySummary>("/api/library/summary"),
  getLibraryMissingFiles: () => req<LibraryMissingFiles>("/api/library/missing-files"),
  getLibraryRecap: () => req<LibraryRecap>("/api/recap"),
  // Download URL for the recap poster — a square, social-ready JPEG rendered
  // from the same figures over the user's own best picture. A href/download,
  // not a fetch: the browser saves the image.
  recapPosterUrl: () => `/api/recap.jpg`,
  // "Your year under the stars" — the same nights the heatmap folds, clipped to
  // one calendar year. A year with nothing in it is a normal 200 whose
  // `years_with_data` says where the nights actually are.
  getYearRecap: (year: number) => req<YearRecap>(`/api/recap/year/${year}`),
  // Download URL for one year's poster — the same square JPEG the all-time
  // recap renders, over that year's own best picture. A href/download, not a
  // fetch: the browser saves the image.
  yearPosterUrl: (year: number) => `/api/recap/year/${year}.jpg`,
  galleryMontageUrl: (limit?: number) =>
    `/api/gallery/montage.jpg${limit ? `?limit=${limit}` : ""}`,
  // Download URL for "all my pictures" — every target's current picture (its
  // pinned cover, else its newest stack) as one streamed .zip. Like the montage
  // and the recap poster this is a href/download, not a fetch: the browser saves
  // the archive, and nothing is written on the server.
  galleryPicturesZipUrl: () => `/api/gallery/pictures.zip`,
  // The same pictures at **full resolution**. Not a href/download: a target's
  // native-resolution picture has no file on disk (it is rendered from the
  // master FITS on demand), so the archive is built by a job first — start it,
  // poll `getJob`, then send the browser to `galleryPicturesArchiveUrl`.
  startPicturesArchive: () =>
    req<{ job_id: string; already_running: boolean }>(
      "/api/gallery/pictures-archive", { method: "POST" }),
  galleryPicturesArchiveUrl: (jobId: string) =>
    `/api/gallery/pictures-archive/${encodeURIComponent(jobId)}`,
  // Throw the prepared archive away. It is a *cache* — building it again costs
  // only time — so the Storage page can offer the space back like any other.
  clearPicturesArchive: () =>
    req<{ removed: boolean; freed_bytes: number }>(
      "/api/gallery/pictures-archive", { method: "DELETE" }),

  // "Try it with a sample image" onboarding demo
  getSampleStatus: () => req<SampleStatus>("/api/sample"),
  loadSample: () => req<SampleStatus>("/api/sample", { method: "POST" }),
  removeSample: () => req<SampleStatus>("/api/sample", { method: "DELETE" }),

  // storage / housekeeping
  getStorage: () => req<StorageInfo>("/api/storage"),
  clearCache: (safe: string, stage: "stage1" | "stage2" | "thumbs" | "proxies" | "all") =>
    req<{ cleared: string[] }>(`/api/targets/${safe}/cache/clear?stage=${stage}`, {
      method: "POST",
    }),
  pruneStackRuns: (safe: string, body: { keep?: number; ids?: number[] }) =>
    req<{ deleted: number[] }>(`/api/targets/${safe}/stack-runs/prune`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // seestar telescope
  getSeestarDevices: () => req<SeestarDevices>("/api/seestar/devices"),
  getSeestarKey: () => req<SeestarKeyStatus>("/api/seestar/key"),
  uploadSeestarKey: (pem: string) =>
    req<SeestarKeyStatus>("/api/seestar/key", { method: "POST", body: JSON.stringify({ pem }) }),
  removeSeestarKey: () =>
    req<SeestarKeyStatus & { removed: boolean }>("/api/seestar/key", { method: "DELETE" }),
  seestarScan: () => req<{ scanning: boolean }>("/api/seestar/scan", { method: "POST" }),
  seestarConnect: (ip: string) =>
    req<{ connected: string }>(`/api/seestar/${ip}/connect`, { method: "POST" }),
  seestarDisconnect: (ip: string) =>
    req<{ disconnected: string }>(`/api/seestar/${ip}/disconnect`, { method: "POST" }),
  seestarGoto: (ip: string, body: { ra_hours: number; dec_deg: number; target_name?: string }) =>
    req(`/api/seestar/${ip}/goto`, { method: "POST", body: JSON.stringify(body) }),
  seestarStop: (ip: string) => req(`/api/seestar/${ip}/stop`, { method: "POST" }),
  seestarPark: (ip: string) => req(`/api/seestar/${ip}/park`, { method: "POST" }),
  // ⭐ Seestar-page slice 4 — only the controls Seestar Studio verified on the real scope.
  seestarStopStack: (ip: string) => req(`/api/seestar/${ip}/stop-stack`, { method: "POST" }),
  seestarResume: (ip: string) => req(`/api/seestar/${ip}/resume`, { method: "POST" }),
  seestarAutofocus: (ip: string) => req(`/api/seestar/${ip}/autofocus`, { method: "POST" }),
  seestarFocus: (ip: string, steps: number) =>
    req<{ ok: boolean; result: { from: number; to: number } }>(
      `/api/seestar/${ip}/focus`, { method: "POST", body: JSON.stringify({ steps }) }),
  seestarSolve: (ip: string) => req(`/api/seestar/${ip}/solve`, { method: "POST" }),
  /** The scope's newest picture, relayed from its own HTTP server. `version`
   *  (the picture's path) changes the URL only when the picture does, so the
   *  browser re-fetches it only then. */
  seestarImageUrl: (ip: string, kind: "thumb" | "full", version: string) =>
    `/api/seestar/${ip}/image?kind=${kind}&v=${encodeURIComponent(version)}`,

  // editor
  editorOps: () => req<EditOp[]>("/api/editor/ops/schema"),
  // `runId` puts the suggestion on that run's master grid (a drizzled run's
  // pixels are finer); omitted, the server uses the target's newest run.
  psfSuggestion: (safe: string, runId?: number) =>
    req<PsfSuggestion>(`/api/targets/${safe}/editor/psf-suggestion${runQuery(runId)}`),
  sharpenSuggestion: (safe: string, runId?: number) =>
    req<SharpenSuggestion>(`/api/targets/${safe}/editor/sharpen-suggestion${runQuery(runId)}`),
  starSizeSuggestion: (safe: string, runId?: number) =>
    req<StarSizeSuggestion>(`/api/targets/${safe}/editor/star-size-suggestion${runQuery(runId)}`),
  // With no recipe/uid the bare proxy is measured (the stack's inherent noise —
  // used by the "Your data" chip + bulk apply). Passing the selected denoise op's
  // recipe+uid measures the *linear image entering that op* (any prior linear ops
  // applied), so the per-op "From your image" button reflects an upstream
  // gradient/colour op instead of ignoring it — mirroring levels/stretch/curve.
  denoiseSuggestion: (safe: string, runId: number, recipe?: Recipe, uid?: string) =>
    req<DenoiseSuggestion>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/denoise-suggestion` +
      (recipe && uid
        ? `?recipe=${encodeRecipe(recipe)}&uid=${encodeURIComponent(uid)}`
        : ""),
    ),
  trimSuggestion: (safe: string, runId: number) =>
    req<TrimSuggestion>(`/api/targets/${safe}/stack-runs/${runId}/editor/trim-suggestion`),
  // Does this run's *saved* recipe still carry an older build's over-trim? The
  // sibling of `trimSuggestion` above: that one says what the border rule wants
  // now, this one says whether what was stored disagrees with it.
  cropHealth: (safe: string, runId: number) =>
    req<CropHealth>(`/api/targets/${safe}/stack-runs/${runId}/editor/crop-health`),
  levelsSuggestion: (safe: string, runId: number, recipe: Recipe, uid: string) =>
    req<LevelsSuggestion>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/levels-suggestion` +
      `?recipe=${encodeRecipe(recipe)}&uid=${encodeURIComponent(uid)}`,
    ),
  stretchSuggestion: (safe: string, runId: number, recipe: Recipe, uid: string) =>
    req<StretchSuggestion>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/stretch-suggestion` +
      `?recipe=${encodeRecipe(recipe)}&uid=${encodeURIComponent(uid)}`,
    ),
  highlightSuggestion: (safe: string, runId: number, recipe: Recipe, uid: string) =>
    req<HighlightSuggestion>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/highlight-suggestion` +
      `?recipe=${encodeRecipe(recipe)}&uid=${encodeURIComponent(uid)}`,
    ),
  curveSuggestion: (safe: string, runId: number, recipe: Recipe, uid: string) =>
    req<CurveSuggestion>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/curve-suggestion` +
      `?recipe=${encodeRecipe(recipe)}&uid=${encodeURIComponent(uid)}`,
    ),
  getRecipe: (safe: string, runId: number) =>
    req<Recipe>(`/api/targets/${safe}/stack-runs/${runId}/editor/recipe`),
  previousRecipe: (safe: string, runId: number) =>
    req<PreviousRecipe>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/previous-recipe`),
  autoNote: (safe: string, runId: number) =>
    req<{ note: string | null }>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/auto-note`),
  putRecipe: (safe: string, runId: number, recipe: Recipe) =>
    req<Recipe>(`/api/targets/${safe}/stack-runs/${runId}/editor/recipe`, {
      method: "PUT", body: JSON.stringify(recipe),
    }),
  editPreviewUrl: (safe: string, runId: number, recipe: Recipe, bust = 0) =>
    `/api/targets/${safe}/stack-runs/${runId}/editor/preview?recipe=${encodeRecipe(recipe)}`
    + (bust ? `&v=${bust}` : ""),
  // "Check it at full size": whether one window of this picture can be rendered
  // at 1:1 for the current recipe, and the window itself. See LoupeInfo.
  loupeInfo: (safe: string, runId: number, recipe: Recipe) =>
    req<LoupeInfo>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/loupe-info`
      + `?recipe=${encodeRecipe(recipe)}`),
  editLoupeUrl: (safe: string, runId: number, recipe: Recipe,
                 fx: number, fy: number, size: number) =>
    `/api/targets/${safe}/stack-runs/${runId}/editor/loupe?recipe=${encodeRecipe(recipe)}`
    + `&fx=${fx.toFixed(4)}&fy=${fy.toFixed(4)}&size=${Math.round(size)}`,
  /** The full-size window as a blob URL **and** the source rectangle it covers.
   *  Fetched rather than hung off an `<img src>` because the rectangle only
   *  exists as a response header — the same blob-URL shape the live preview
   *  already uses, so the caller must revoke the URL when it changes. */
  fetchLoupe: async (safe: string, runId: number, recipe: Recipe,
                     fx: number, fy: number, size: number,
                     signal?: AbortSignal): Promise<{
                       url: string; window: LoupeWindow | null }> => {
    const res = await fetch(
      api.editLoupeUrl(safe, runId, recipe, fx, fy, size), { signal });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try { detail = (await res.json()).detail ?? detail; } catch { /* ignore */ }
      throw new Error(detail);
    }
    let win: LoupeWindow | null = null;
    try {
      const raw = res.headers.get("X-Loupe-Window");
      if (raw) win = JSON.parse(raw) as LoupeWindow;
    } catch { /* an unreadable header just means "don't say where" */ }
    return { url: URL.createObjectURL(await res.blob()), window: win };
  },
  editStarMaskUrl: (safe: string, runId: number, sizePx?: number,
                    recipe?: Recipe, uid?: string) => {
    const q = new URLSearchParams();
    if (sizePx) q.set("size_px", String(sizePx));
    // The star ops gate on the display-space image at their pipeline position, so
    // pass the recipe + selected star op uid to mask that (not the linear proxy).
    if (recipe) q.set("recipe", encodeRecipe(recipe));
    if (uid) q.set("uid", uid);
    const s = q.toString();
    return `/api/targets/${safe}/stack-runs/${runId}/editor/star-mask${s ? `?${s}` : ""}`;
  },
  editCoverageMapUrl: (safe: string, runId: number, recipe?: Recipe) => {
    // Pass the recipe so the backend applies its enabled geometry ops
    // (crop/rotate/resize) to the coverage map — then the overlay tracks the
    // reshaped preview instead of the raw full frame.
    const s = recipe ? `?recipe=${encodeRecipe(recipe)}` : "";
    return `/api/targets/${safe}/stack-runs/${runId}/editor/coverage-map${s}`;
  },
  // The histogram of the picture *entering* the op `uid` (every op before it
  // applied) — the axis a Levels or Curves op's own numbers live on.
  opInputHistogram: (safe: string, runId: number, recipe: Recipe, uid: string,
    signal?: AbortSignal) =>
    req<Histogram>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/op-input-histogram` +
      `?recipe=${encodeRecipe(recipe)}&uid=${encodeURIComponent(uid)}`,
      { signal }),
  getHistogram: (safe: string, runId: number, recipe: Recipe, signal?: AbortSignal) =>
    req<Histogram>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/histogram?recipe=${encodeRecipe(recipe)}`,
      { signal }),
  // `autoCrop` overrides the library's "Auto-crop ragged border" setting for this
  // call only (the editor's per-run switch); omit it to use the saved setting.
  autoProcess: (safe: string, runId: number, autoCrop?: boolean) =>
    req<Recipe>(`/api/targets/${safe}/stack-runs/${runId}/editor/auto`,
      { method: "POST", ...autoCropBody(autoCrop) }),
  autoAnalysis: (safe: string, runId: number, autoCrop?: boolean) =>
    req<AutoAnalysis>(`/api/targets/${safe}/stack-runs/${runId}/editor/auto-analysis`,
      { method: "POST", ...autoCropBody(autoCrop) }),
  // `autoCrop` as above: the chip classifies the picture Auto is about to make, so
  // it has to see the same per-run border-trim override Auto does.
  presetSuggestion: (safe: string, runId: number, autoCrop?: boolean) =>
    req<PresetSuggestion>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/preset-suggestion`,
      { method: "POST", ...autoCropBody(autoCrop) }),
  exportPng: (safe: string, runId: number, recipe: Recipe) =>
    req<{ job_id: string }>(`/api/targets/${safe}/stack-runs/${runId}/editor/export-png`, {
      method: "POST", body: JSON.stringify({ recipe }),
    }),
  editPngUrl: (safe: string, runId: number, jobId: string) =>
    `/api/targets/${safe}/stack-runs/${runId}/editor/png/${jobId}`,
  exportShare: (safe: string, runId: number, recipe: Recipe, nameplate = false) =>
    req<{ job_id: string }>(`/api/targets/${safe}/stack-runs/${runId}/editor/share`, {
      method: "POST", body: JSON.stringify({ recipe, nameplate }),
    }),
  editShareUrl: (safe: string, runId: number, jobId: string) =>
    `/api/targets/${safe}/stack-runs/${runId}/editor/share/${jobId}`,
  /** Which standard paper sizes this picture can print *sharply*, largest first,
   *  plus one plain-language recommendation. Cheap (sized from the run's canvas,
   *  no render), so the menu can offer only sizes that will look good. Pass the
   *  recipe (its geometry ops are enough) to size the *cropped* picture — what
   *  the print export will actually render. */
  printSizes: (safe: string, runId: number, recipe?: Recipe) =>
    req<PrintSizes>(`/api/targets/${safe}/stack-runs/${runId}/editor/print-sizes`
      + (recipe ? `?recipe=${encodeRecipe(recipe)}` : "")),
  /** Render a print-ready, DPI-tagged JPEG fitted to `sizeName` (omit it for the
   *  largest size this picture can fill sharply). */
  exportPrint: (safe: string, runId: number, recipe: Recipe,
                sizeName?: string, nameplate = false) =>
    req<{ job_id: string }>(`/api/targets/${safe}/stack-runs/${runId}/editor/print`, {
      method: "POST",
      body: JSON.stringify({ recipe, size_name: sizeName ?? null, nameplate }),
    }),
  editPrintUrl: (safe: string, runId: number, jobId: string) =>
    `/api/targets/${safe}/stack-runs/${runId}/editor/print/${jobId}`,
  /** Export the edited picture as a new image.
   *
   *  `tiffMode` is still sent — the endpoint has always taken it and a run's
   *  `options_json` may record it — but an editor export writes its TIFF with
   *  `already_display=True`, which returns before `mode` is read, so the value
   *  cannot change the file. It defaults to the same `"linear"` the sibling
   *  `exportSavedEdit` has always hardcoded, and the editor no longer asks. */
  exportRun: (safe: string, runId: number, recipe: Recipe, outputName: string,
              tiffMode = "linear") =>
    req<{ job_id: string }>(`/api/targets/${safe}/stack-runs/${runId}/editor/export`, {
      method: "POST",
      body: JSON.stringify({ recipe, output_name: outputName, tiff_mode: tiffMode }),
    }),
  /** Export the run's own *saved* recipe — "finish the edit I already saved",
   *  for someone who pressed Save in the editor and closed it. Omitting `recipe`
   *  makes the server use the stored one, so the browser never has to fetch and
   *  round-trip a recipe it isn't editing. */
  exportSavedEdit: (safe: string, runId: number, outputName: string) =>
    req<{ job_id: string }>(`/api/targets/${safe}/stack-runs/${runId}/editor/export`, {
      method: "POST",
      body: JSON.stringify({ output_name: outputName, tiff_mode: "linear" }),
    }),
  getAutoPreferences: () => req<AutoPreferences>("/api/editor/auto-preferences"),
  /** The profile scoped to a run's archetype (galaxy/nebula/cluster), so the
   * editor's "why Auto shifted" note reflects the target being edited.
   * `autoCrop` carries the editor's per-run border-trim override into that
   * classification — a query param here because this is a GET. Omit it to use the
   * saved setting, which is what every earlier build asked for. */
  getRunAutoPreferences: (safe: string, runId: number, autoCrop?: boolean) =>
    req<AutoPreferences>(
      `/api/targets/${safe}/stack-runs/${runId}/editor/auto-preferences`
      + (autoCrop === undefined ? "" : `?auto_crop=${autoCrop}`)),
  /** `autoCrop` is sent for the same reason: the bucket a cue is filed under must
   * be the archetype Auto keys on, and with the trim off Auto keys on the whole
   * canvas. Omitted (and on an unscoped tap) the server uses the saved setting. */
  sendAutoFeedback: (
    cue: string, ctx?: { safe: string; runId: number }, autoCrop?: boolean,
  ) =>
    req<AutoPreferences>("/api/editor/auto-preferences/feedback", {
      method: "POST",
      body: JSON.stringify(
        ctx
          ? {
            cue, safe: ctx.safe, run_id: ctx.runId,
            ...(autoCrop === undefined ? {} : { auto_crop: autoCrop }),
          }
          : { cue }),
    }),
  resetAutoPreferences: () =>
    req<AutoPreferences>("/api/editor/auto-preferences", { method: "DELETE" }),
  getDefaultRecipe: () => req<DefaultRecipe>("/api/editor/default-recipe"),
  putDefaultRecipe: (ops: OpInstance[]) =>
    req<DefaultRecipe>("/api/editor/default-recipe", {
      method: "PUT", body: JSON.stringify({ ops }),
    }),
  deleteDefaultRecipe: () =>
    req<DefaultRecipe>("/api/editor/default-recipe", { method: "DELETE" }),
  listPresets: () => req<{ builtin: Preset[]; user: Preset[] }>("/api/editor/presets"),
  createPreset: (label: string, ops: OpInstance[]) =>
    req<Preset>("/api/editor/presets", { method: "POST", body: JSON.stringify({ label, ops }) }),
  deletePreset: (id: string) => req(`/api/editor/presets/${id}`, { method: "DELETE" }),
  batchApply: (body: {
    items: { safe: string; run_id: number }[];
    recipe?: Recipe; preset_id?: string; output_name?: string;
  }) => req<{ job_id: string }>("/api/editor/batch", { method: "POST", body: JSON.stringify(body) }),

  // channel combine (LRGB / RGB from mono stacks)
  channelCombine: (safe: string, body: {
    items: { safe: string; run_id: number; channel: string }[];
    output_name?: string; weights?: Record<string, number>;
  }) => req<{ job_id: string }>(`/api/targets/${safe}/channel-combine`, {
    method: "POST", body: JSON.stringify(body),
  }),

  // access control (optional HTTP Basic auth)
  // `readonly_enabled` / `readonly_username` are additive and optional: an older
  // backend omits them, which reads as "no read-only token", the right answer for
  // an install that has never minted one.
  authStatus: () => req<{
    enabled: boolean; username: string;
    readonly_enabled?: boolean; readonly_username?: string;
  }>("/api/auth/status"),
  setAuthPassword: (body: { password: string; username?: string }) =>
    req<{ enabled: boolean; username: string }>("/api/auth/password", {
      method: "POST", body: JSON.stringify(body),
    }),
  // Mint (or rotate) the read-only token. The token comes back **once** — only a
  // hash is stored — so whatever shows it has to be the thing that keeps it.
  mintReadonlyToken: () =>
    req<{ token: string; username: string; readonly_enabled: boolean }>(
      "/api/auth/readonly-token", { method: "POST" }),
  clearReadonlyToken: () =>
    req<{ readonly_enabled: boolean }>("/api/auth/readonly-token", { method: "DELETE" }),

  // calibration masters (library-level dark/flat frames)
  listCalibrationMasters: () => req<CalibrationMaster[]>("/api/calibration/masters"),
  calibrationCoverage: () => req<CalibrationCoverage>("/api/calibration/coverage"),
  calibrationDefects: () => req<CalibrationDefects>("/api/calibration/defects"),
  // Turn "Repair hot/dead pixels from the dark" on (or off) for future stacks.
  // The read-modify-write of the stack defaults happens server-side, so this
  // click can never clobber another setting the user changed elsewhere.
  setDefectRepair: (enabled: boolean) =>
    req<{ enabled: boolean }>("/api/calibration/defects/repair", {
      method: "POST", body: JSON.stringify({ enabled }),
    }),
  calibrationSuggestions: (safe: string) =>
    req<CalibrationSuggestions>(`/api/targets/${safe}/calibration-suggestions`),
  buildCalibrationMaster: (body: {
    kind: string; source_dir: string; name?: string; method?: string; sigma?: number;
  }) => req<{ job_id: string }>("/api/calibration/masters", {
    method: "POST", body: JSON.stringify(body),
  }),
  deleteCalibrationMaster: (id: number) =>
    req<{ deleted: number }>(`/api/calibration/masters/${id}`, { method: "DELETE" }),
  // "You already have darks" — calibration frames found sitting in incoming/.
  calibrationIncoming: () => req<IncomingCalibration>("/api/calibration/incoming"),
  buildMasterFromIncoming: (folderId: string) =>
    req<{ job_id: string }>(
      `/api/calibration/incoming/${encodeURIComponent(folderId)}/build`,
      { method: "POST" }),

  // Moon & Sun — lucky-imaging stacks of the Seestar's *_video captures
  listVideoCaptures: () => req<VideoList>("/api/videos"),
  gradeVideoCapture: (
    id: string,
    body: { file_name?: string } = {},
  ) => req<{ job_id: string }>(`/api/videos/${encodeURIComponent(id)}/grade`, {
    method: "POST", body: JSON.stringify(body),
  }),
  stackVideoCapture: (
    id: string,
    body: {
      keep_percent: number; file_name?: string; align?: boolean; crop?: boolean;
      // How hard to sharpen the finished picture (0 = not at all, the default).
      // Omitted by an older client, which then gets exactly the picture it
      // always got.
      sharpen?: number;
      // Drizzle onto a finer grid when enough frames moved sub-pixel. Omitted
      // (an older client) means off — the picture it always got.
      drizzle?: boolean;
    },
  ) => req<{ job_id: string }>(`/api/videos/${encodeURIComponent(id)}/stack`, {
    method: "POST", body: JSON.stringify(body),
  }),
  // Trim the empty sky off a still that already exists. Not a job: it slices
  // the saved picture, so it returns the updated result straight away instead
  // of decoding the capture a second time.
  cropVideoStill: (id: string) =>
    req<VideoResult>(`/api/videos/${encodeURIComponent(id)}/crop`, { method: "POST" }),
  restoreVideoStill: (id: string) =>
    req<VideoResult>(`/api/videos/${encodeURIComponent(id)}/uncrop`, { method: "POST" }),
  // Change how sharp a finished still is, for the same reason and in the same
  // way as the crop: it re-renders from the copy kept beside the picture, so it
  // is instant, never compounds, and `amount: 0` puts the soft picture back.
  sharpenVideoStill: (id: string, amount: number) =>
    req<VideoResult>(`/api/videos/${encodeURIComponent(id)}/sharpen`, {
      method: "POST", body: JSON.stringify({ amount }),
    }),
};

/** Where the finished report downloads from (one JSON file, numbers only). */
export const DIAGNOSTICS_REPORT_URL = "/api/diagnostics/report";
