# Engineer dashboard: Head-to-Head intervals and Last-lap delta

Scope: the Head-to-Head panel of the Engineer page (`server/static/session.html`). Client-side presentation only; no new
endpoint, no new persistence, no change to the server's interval computation.

## What the panel shows

For the focus car and its unique neighbours at P-1 (Ahead) and P+1 (Behind):

| Row | Meaning | Unknown when |
| --- | --- | --- |
| Interval to focus | Measured time gap, signed (`-` = ahead of focus). Taken unchanged from the server (`interval`, `interval_preceding_id`) | Not a race session; the server withheld it (see reasons) |
| Last-lap Δ | **Other car's last completed lap minus the focus's last completed lap.** `+` = other car slower, `-` = faster. A lap-time comparison, **not** a measured change of the gap | See below |

The delta is never added to, subtracted from or shown in place of an interval. Its label, tooltip and the panel note say so.

### Why an interval is missing

A line below the values names the reason, only from facts the page already has:

* the server's `interval_reason` of the car that runs behind in the pair (the focus for the Ahead card, the other car for the
  Behind card): `lapped: no reliable time`, `different lap counts`, `no valid gap`, `no unique adjacent position`;
* the visible pit state (`focus in pits`, `other car in pits`, `both cars in pits`);
* `race sessions only` outside a race.

An unknown or unlisted reason code is shown as `not reported`, never as a guessed cause. The server does not report a pit
reason itself; the pit wording only states that a car is currently in the pits.

### When the Last-lap delta is withheld (`Δ: <reason>`)

The provider reports no lap validity, so only exclusions provable from the data are applied:

* `no last lap time`: either time missing, zero, negative or not a finite number;
* `car in pits`: either car is in the pits now;
* `recent pit stop`: either car's persisted stop checkpoint (`last_pit_lap`) is at most two laps before its last completed
  lap. The stop counter is a checkpoint, not the exact entry/exit, so the in-lap and out-lap are excluded with a margin;
* `recent pit stop` also applies when this browser itself saw the car in the pits, or saw its stop counter rise, within two
  completed laps. The persisted checkpoint can trail the live counter (the newest stop may not be in lap history yet), so
  this observation covers that gap. It lives in the page only: after a reload it starts empty and the checkpoint alone applies,
  so a stop made just before the page was opened can still be missed for up to a lap;
* `stop lap unknown`: the car has stops but no known stop lap (for example joined after the first stop).

Shown with a caveat instead of withheld: `different lap counts` (a lapped car's last lap is a different lap number, the pace
comparison is still valid) and `other class` (both classes known, non-blank and different).

What the delta does **not** exclude: yellow flags, traffic, incidents or any slow lap the provider does not flag. It is the
raw last-lap difference outside the pit window.

## Layout

On the stacked layouts (below 1200 px wide, below 800 px high, or below 1800x950; this includes 1366x768 and 1280x800) the
panel now follows the Focus strip directly and the Full field comes after it. Previously it sat below the up-to-65 vh Full
field and was off the first screen. On the desktop grid the Head-to-Head row is 12 px taller to fit the extra row.

## Three-lap gain/loss trend: not implemented

Assessed and deliberately left out for the Daytona race. A trend over three laps needs the last three completed lap times of
both cars. The public API exposes only the latest `last_lap_time` and `total_laps`; a history would have to be built in the
browser from the polling stream, and that cannot be made reliable enough:

* a lap is only observed if a poll lands between two lap completions; a throttled or hidden tab (Chromebook) or a failed poll
  silently loses a lap, and a page reload or late join starts with no history;
* the cars complete laps at different times, and a lapped car's lap numbers differ, so "the same three laps" is not defined;
* pit laps cannot be identified exactly (only the stop checkpoint above), so a trend could contain in/out laps;
* no lap validity is available.

A reliable version needs a server-side lap history exposed through an access-controlled endpoint (not part of this sprint:
no new unauthenticated history API). Until then the single-lap delta above is the supported comparison.

## Verification

* `tests/ui.test.cjs`: helper and rendering cases (sign and rounding, unknown/zero/negative/NaN times, pits, stop margin,
  unknown stop lap, lapped, other class, escaping, reason mapping, no-neighbour, non-race).
* `node tools/engineer_demo.cjs --viewports` (Playwright, synthetic data): `engineer head-to-head gate` checks 1366x768,
  1280x800 and 1920x911 for measured values, withheld values with reasons, no clipping, no horizontal scrolling, no overlap
  with the other panels and (stacked layouts) Head-to-Head fully on the first screen.
