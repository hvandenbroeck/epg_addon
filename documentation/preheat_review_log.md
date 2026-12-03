# Heat-Pump Pre-Heating — Review Log

A running log of periodic assessments of the thermal pre-heating feature against real operation
data, so each review can build on the last with fresh data. See
[heat_pump_preheat.md](heat_pump_preheat.md) for the feature itself.

## How to run a review

1. From the Advanced SSH add-on shell: `python3 scripts/assess_preheat.py [hours_back]` (read-only;
   uses `$SUPERVISOR_TOKEN` + the add-on web UI on port 8099). It prints a Markdown block of
   comfort / setpoint-chatter / flow / **actual compressor runs** / prediction-accuracy /
   room-dynamics metrics. **Judge the logic on the runs, not the commanded setpoint**: the pump
   fires in fixed ~7 kW-heat bursts (25-min quanta, ~50 min pauses) only once the room is ~0.2 °C
   below the effective setpoint, so a plausible-looking setpoint trace can still put the heat in the
   wrong hours (or a wrong-looking one can cost nothing). Run signal:
   `sensor.ebusd_hmu_currentconsumedpower_2` (kW_el) / `currentyieldpower_2` (kW_th);
   `hmu_targetflowtemp` ≥ 45 °C during a run ⇒ hot water, else space heating.
2. Paste that block below under a new `### Review <date>` heading.
3. Add **Findings**, the **Changes made** (so the next review can attribute cause → effect), and
   update **Open items / next-review checklist**.
4. The feature stores what reviews need in TinyDB: `predictions.thermal_temp` (predicted room-temp
   trajectory), `predictions.thermal_temp_actual` (measured, appended every 15 min + daily HA
   backfill), `schedule.thermal_plan_summary` (economics), and the `wp` schedule ranges carry the
   commanded `setpoint`. Compare `thermal_temp` vs `thermal_temp_actual` for model accuracy.

## Baseline / context

- Feature went live **2026-10-29 ~22:14** (default `wp` device, `wp_preheat_enabled=true`).
- Config: own-setpoint via `z2quickvetotemp` `{setpoint}`; Balanced floors (19.5 asleep / 20.5 home
  06:30–08:30 & 17:00–23:00 + weekends / 19.5 weekday-away); cap 22.0 °C.
- Thermal model defaults (until 2026-12-03): `UA=0.024 kW/°C`, `C=6.0 kWh/°C` (calibrated 2026-11-05 from a clean
  coast; was 1.5), `max_heat=1.0 kW`, COP 3.5 @ 7 °C, slope 0.08.
- House character (from 10-day fit): very high thermal mass, room temp extremely stable.

## Open items / next-review checklist

- [x] **Does the house coast / is the quick-veto strong enough? — RESOLVED 2026-11-05.** Pulled
  `z2quickvetotemp` vs `z2roomtemp` vs `hc2flowtemp` vs `hc2actualflowtempdesired` over a cold night
  (outside 2–5 °C). Authority is **fine**: the pump demands **0 flow all night** when the room sits
  at/above the commanded setpoint (flow temp decays 23 → 21 °C) and jumps to 28 °C within ~25 min of
  the room dropping below it. The lever works; it was never the problem. No escalation to
  `z2sfmode`/heat-curve needed.
- [x] **Model calibration — DONE 2026-11-05.** Clean measured coast (pump off, room 20.81 → 20.25
  over 8 h at ΔT≈17 °C) gives **0.065 °C/h**, vs the model's 0.27 °C/h at `C=1.5` — cooling was
  modelled **~4× too fast**. Refit **`C` 1.5 → 6.0** (τ=C/UA≈250 h). `UA=0.024` and `max_heat=1.0`
  still consistent. See Review 2026-11-05.
- [x] **Evening peak-coast confirmed working 2026-11-06.** The 2026-11-05 evening plan executed:
  `z2quickvetotemp` plateaued at 21.0 midday then stepped back down, exactly as planned.
- [ ] **Confirm the morning pre-position executes (next review, 2026-11-07+).** Review 2026-11-06
  added pre-heating to *meet* a comfort-floor step-up (not just arbitrage buffers). Verify a cold
  morning: `z2quickvetotemp` should step to 20.5 in the cheap pre-dawn hours (e.g. ~23:00–01:00) and
  `z2roomtemp` be ≈20.5 *by* 06:30, so `hc2flowtemp` does **not** spike during the 07:00–09:00 peak.
  (On 2026-11-06, before the fix, the room coasted to 19.9 and the pump hit 27 °C flow during the
  peak — comfort_shortfall 0.56.)
- [x] **Better heat-input signal — RESOLVED 2026-12-03.** `sensor.ebusd_hmu_currentconsumedpower_2`
  (kW_el) and `currentyieldpower_2` (kW_th) change within seconds of the compressor starting/stopping
  — per-run electricity and heat. `assess_preheat.py` now reconstructs every run from them.
- [ ] **Quantify savings.** Now measurable per run (see Review 2026-12-03 b): 10-day space heating paid
  0.246 €/kWh vs 0.256 time-average (−4 %). Still to do: compare against a flat-setpoint baseline.
- [x] **Cold-day pre-charge headroom — FIXED 2026-12-03 (Review c), verify live.** Root cause was
  mostly `_shape_peak_coast` setting back to 19.5 through all-day-expensive runs the house cannot
  coast through, plus a model that thought it could pre-charge. Next cold spell (Tout ≤ 0 °C): check
  with `assess_preheat.py` that the room is ≈20.3–20.5 at 17:00 and 17:00–21:00 kWh_el drops
  (expect ~3 kWh/day instead of 4–6), at ~+€0.5/day more heat in total.
- [x] **Model energy scale — FIXED 2026-12-03 (Review c).** Model now in metered heat (UA 0.173, G 0.79,
  C 52, capacity 4.0 − 0.17·Tout, COP 4.0 flat); re-fit with `scripts/fit_thermal_model.py`. Verify
  `thermal_plan_summary.grid_elec_kwh` now tracks metered kWh_el (expect within ~20 %).
- [ ] **Setpoint → flow-temperature lever not modelled.** The Vaillant shifts its heat curve with the
  setpoint (+0.9…1.4 K flow per +1 °C setpoint, only ~40 samples away from 20.5), so a higher
  pre-charge command delivers ~+0.45 kW more. The planner uses one capacity curve; the round-up of
  pre-charge commands captures part of it. Revisit if more sp=21–22 data shows a clear gain.
- [ ] **Controller hysteresis is not modelled.** The Vaillant only enables heating ~0.2 °C below the
  effective setpoint (2026-12-02: desired 20.5 from 16:15, room 20.375–20.56, no heat until ~20.31 at
  00:10). With setpoint = floor the room therefore sits 0.1–0.2 °C *under* the floor (most of the
  "floor breaches" above). Either accept it or command floor + hysteresis.
- [ ] **Hot water on spike days.** `hw` `max_gap_hours=12` forces a daytime block after a night one:
  2026-12-03 11:35 ran at 0.50 €/kWh (night 0.20), 2026-11-27 07:05 at 0.41. User decision whether
  to relax max gap (tank comfort risk) or add a price-spike exception.
- [ ] Setpoint write race: 2026-12-03 01:40:05 20.5 → 01:40:30 20 → 01:45:00 20.5 (recalc apply vs an
  older scheduled job / verifier). Harmless that time (no run), but check.
- [ ] Confirm the anti-chatter fix held (expect setpoint value-changes to drop from ~70/day to a
  handful, and ebusd to log far fewer setpoint points).

---

### Review 2026-12-03 (c) — model refit on metered heat + coast-feasibility (closed-loop replay)

**Model fit** (10 days, outside −7.5…+10.5 °C; `scripts/fit_thermal_model.py` / scipy cross-check):
24 h-ahead room-temp prediction from the *metered* heat input, 74 windows:

| model | RMSE | @24 h | bias @24 h |
|---|---|---|---|
| previous `UA 0.024, C 6, no gains` (q = heat/4.1, the favourable reading) | 0.443 °C | 0.651 | +0.565 |
| 1-node, heat units: `UA 0.173, G 0.79 kW, C 52` | 0.158 | 0.162 | 0.000 |
| 1-node + PV-proportional gains | 0.144 | 0.161 | −0.001 |
| 2-node slab/air (`Cs 20.5, Ca 17.5, H 6.8, UA 0.177, G 0.67, PV 1.1`) | 0.117 | 0.137 | +0.002 |

Chose the 1-node heat-unit model (most of the gain, no unobserved slab state to estimate live).
Deliverable heat while enabled & below setpoint ≈ `4.0 − 0.17·Tout` kW (≈ 0.45 kW/K × (flow target −
room); flow target ≈ 28.8 − 0.32·Tout at sp 20.5). COP metered ≈ 4.0 flat −8…+10 °C (old model:
3.5 @ 7 °C, slope 0.08 → 2.6 at −4, too pessimistic and too steep).

**Closed-loop replay** (11-23 16:00 → 12-03 00:00, Balanced 20.5 windows): the planner re-solved
every 15 min against a *simulated house* = the 2-node fit + an emulated Vaillant controller (heat
enabled below setpoint − 0.19 °C until setpoint, `min(7.2, 0.45·(sp + 8.34 − 0.32·Tout − T))` kW,
COP 4.0). Simulator validated by driving it with the *actual* setpoint history: €33.09 vs €33.04 real,
29.9 vs 29.4 kWh_el in 17–21 h, room RMSE 0.22 °C free-running over 10 days.

| variant | cost | 17–21 h kWh_el | home shortfall °C·h | room @17:00 | cold days €/short | mild days €/short |
|---|---|---|---|---|---|---|
| A live (old model + old shaping) | €33.14 | 33.3 | 44.1 | 20.09 | 16.97 / 18.6 | 10.02 / 9.9 |
| refit only | €33.08 | 36.1 | 46.1 | 20.05 | 16.97 / 18.6 | 9.96 / 11.9 |
| shaping fix only (old model) | €33.98 | 21.7 | 13.7 | 20.39 | 19.16 / 5.1 | 9.25 / 5.0 |
| **refit + shaping fixes (deployed)** | €33.31 | **19.2** | **11.1** | **20.45** | 19.15 / 5.1 | **8.58 / 2.2** |

Spike day 12-03 with Balanced windows (12-02 23:00 → 12-04 00:00): live €3.11 / short 0.66 °C·h,
deployed €3.13 / 0.54 (room 20.58 at 17:00, no heat in the 0.72–0.85 evening).

**Findings**

1. The refit alone changes nothing on cold days: `_shape_peak_coast` set back to the floor through
   the bridged all-day-expensive run (07:00–21:00) regardless of model, so the LP's own plan (hold
   ~20.0 through the day to protect the 17:00 floor) was overridden by a 19.5 setback → room sagged to
   19.6–19.9 and the pump caught up flat-out in the evening peak. Replay reproduced exactly the real
   11-24..11-27 pattern.
2. With the realistic (slower) model, pre-charge buffers are small (e.g. 20.66 for a 6 h evening
   coast); `round()` to 0.5 made that 20.5, and with the room at 20.47 the deadband pump never
   started — heat moved into the evening peak (spike-day replay €4.34 before the round-up fix).
3. Cold days now cost ~+€0.55/day (≈ +12 % heat, keeping the house ~0.5 °C warmer through the
   evening) — that is the comfort floor being honoured, not inefficiency (€/kWh paid unchanged).

**Changes made**

- `thermal_preheat.py`: free gains `G` in the energy balance; per-slot capacity
  `max(0, thermal_max_heat_kw + thermal_max_heat_slope_kw_per_c·Tout)`; a `_House` helper so the LP
  and all post-processing simulate the same physics; `_coast_holds_floor` gate on the peak setback;
  pre-charge target rounded *up* (timing still from the unrounded need). With `G=0, slope=0` and the
  old parameters the refactor reproduced the previous planner exactly on all 8 replay scenarios.
- `devices_config.py` defaults: UA 0.173, C 52, G 0.79, capacity 4.0 − 0.17·Tout, COP 4.0 flat.
- New `scripts/fit_thermal_model.py` (pure Python, read-only) to re-fit from HA history.

---

### Review 2026-12-03 (b) — re-evaluated on *actual compressor runs* ("are you looking at when it ran?")

Earlier reviews judged the logic on the commanded setpoint, the `hc2flowtemp` proxy and the RC model's
predicted temperature. This one uses the per-run electricity/heat signal (`hmu_currentconsumedpower_2`
/ `currentyieldpower_2`), last 254 h (`python3 scripts/assess_preheat.py 254`; prices are
`sensor.nordpool` = planner price + 6 % VAT):

```
- Compressor — space heating: 77 runs, 82.0 h, 144.0 kWh_el → 583.3 kWh_th (COP 4.1); paid 0.246 €/kWh
  vs window time-average 0.256 (-4 %); kWh_el by daily price quartile cheap→dear: 33% / 27% / 21% / 19%
- Compressor — hot water: 14 runs, 9.6 h, 29.1 kWh_el → 64.9 kWh_th (COP 2.2); paid 0.263 €/kWh (+3 %)

| day       | HC h | HC kWh_el | HC €/kWh | HWC kWh_el | HWC €/kWh | day avg | day p25 |
| Tue 11-24 | 10.2 | 17.49     | 0.261    | 1.46       | 0.230     | 0.262   | 0.225   |
| Wed 11-25 |  9.3 | 15.98     | 0.254    | 1.51       | 0.286     | 0.269   | 0.228   |
| Thu 11-26 | 10.5 | 18.78     | 0.293    | 1.55       | 0.327     | 0.308   | 0.233   |
| Fri 11-27 |  9.2 | 16.52     | 0.282    | 4.68       | 0.380     | 0.314   | 0.248   |
| Sat 11-28 | 10.9 | 19.24     | 0.210    | 1.42       | 0.183     | 0.212   | 0.198   |
| Sun 11-29 |  7.5 | 13.59     | 0.199    | 4.86       | 0.208     | 0.209   | 0.178   |
| Mon 11-30 |  4.6 |  7.49     | 0.213    | 2.68       | 0.190     | 0.232   | 0.198   |
| Tue 12-01 |  6.8 | 11.73     | 0.222    | 2.97       | 0.223     | 0.229   | 0.202   |
| Wed 12-02 |  3.3 |  5.68     | 0.221    | 3.72       | 0.223     | 0.249   | 0.200   |
| Thu 12-03 |  2.1 |  3.55     | 0.249    | 1.42       | 0.500     | 0.381   | 0.244   |  (to 12:30)

Room at window edges / where the space-heating kWh_el landed (avg € in brackets):
day        06:30  17:00 | night 23-06  | 17-21 peak
Tue 11-24  20.19  20.19 | 6.9 (0.219)  | 4.5 (0.305)
Wed 11-25  20.25  19.75 | 7.2 (0.219)  | 4.4 (0.312)
Thu 11-26  20.13  19.88 | 6.1 (0.221)  | 5.1 (0.386)
Fri 11-27  20.25  19.81 | 8.2 (0.234)  | 5.9 (0.356)
Sun 11-29  20.56  20.69 | 4.9 (0.177)  | 0.0 (0.257)
Mon 11-30  20.44  20.56 | 3.0 (0.200)  | 0.0 (0.276)
Wed 12-02  20.50  20.50 | 3.7 (0.193)  | 0.0 (0.331)
```

**Findings**

1. **Pump behaviour:** fixed bursts of ~7.3 kW_th / 1.5–1.7 kW_el (COP ~4), 25/50/75/100 min, ~50 min
   pauses; it only enables once the room is ~0.2 °C below the *effective* setpoint
   (`z2actualroomtempdesired`). A setpoint above the room therefore does not mean heat in that slot.
2. **Today (spike day) holds up on run data:** all space heating ran overnight (00:18–01:08, 01:58–02:48,
   04:29–04:54; 3.55 kWh_el → 15.6 kWh_th at 0.249 €/kWh), **none** from 04:54 through the spike. The
   room coasted 20.375 → 20.25 in 7 h pump-off (−0.02 °C/h; the model predicts −0.04 — the slab
   releases stored heat the room sensor never showed rising). The 06:45–08:00 bogus 20.5 did raise the
   effective setpoint to 20.5 at 06:54 but produced no run — only because the room (20.31–20.375) was
   just above the ~20.31 switch-on point. The fix earlier today was needed. The night bursts were not in
   the very cheapest night slots (00:18 at 0.25 vs 04:00–06:00 at 0.20–0.22): with 20.5 held from 16:15
   the controller fires whenever the room crosses its hysteresis — ~€0.10, minor.
3. **Mild days (Tout 3–8 °C) work as designed:** zero space heating in the 17:00–21:00 peak on 11-29,
   11-30 and 12-02, room 20.4–20.8 through the home windows.
4. **Cold days (Tout −1…−7 °C) do not:** the pump runs ~2/3 of the night just holding ~20.2 °C, the
   room never reaches the 20.5 floor, sits at 19.7–19.9 by 17:00, and 4.4–5.9 kWh_el of catch-up lands in
   the evening peak at 0.31–0.39 €/kWh (vs ~0.22 at night). The setpoint trace looked reasonable
   (19.5 by day, 20.5 from 17:00); only the run data shows where the heat went. Root cause in the model:
   heat demand fitted from metered yield is `≈ 0.183·ΔT − 1.0 kW` (free gains ~1 kW) vs the model's
   `0.098·ΔT` (heat units) — equal at ΔT≈12.6, ~35 % low at ΔT≈23 — plus a constant `max_heat`, so the
   LP believes there is pre-charge headroom on cold nights that the pump does not have.
5. **Plan energy is ~4–6× below metered** (plan 0.55 kWh_el vs actual 3.55 overnight) — `UA` was fitted
   on the electric counter while the LP divides by COP again.
6. **Hot water:** today's only daytime compressor run (11:35, 1.42 kWh_el at 0.50 €/kWh) came from the
   add-on's own `hw` block 11:15–12:15, forced by `max_gap_hours=12`; the 23:00 and 04:00 night blocks
   produced no reheat (tank still warm).

**Changes made**

- `scripts/assess_preheat.py` reconstructs every compressor run (HC vs HWC), prices it per 15 min,
  and reports runtime / kWh_el / kWh_th / COP, €/kWh paid vs the time-average, the split over each
  day's price quartiles, a per-day table and the last 15 runs (with setpoint/room/outside at start).
  The coarse `prenergysumhc` line is gone.
- No planner changes in this review — see Review 2026-12-03 (c) for the refit.

---

### Review 2026-12-03 — "thermostat still at 20.5 though it should be 19.5"

Context: price spike day (07:00–21:00 at 0.45–0.87 €/kWh); all comfort windows temporarily lowered
20.5 → 19.5 the evening before, so the floor was a flat 19.5.

**Findings**

1. Overnight 20.5 (23:00–06:10) was intended: the LP pre-charged the slab on 0.20–0.24 €/kWh night
   power to coast through the day. Room 20.19–20.38 overnight; pump off from 06:18.
2. **Bug:** from 06:25 every recalc commanded **20.5 for 06:45–08:00** (`z2quickvetotemp` flipped
   19.5→20.5 at 06:45/07:00, back to 19.5 at 08:00), although the LP planned **0 kWh** of heat. Cause
   in `_shape_peak_coast`: the run's entry target is `max(temps[a], floor + coast_loss)`; with no
   heat planned `temps[a]` is just the passive coast (~20.3), which `round(·/0.5)` lifted to 20.5,
   so it "pre-charged" to 20.5 in the slots right before the 08:00 run (0.29–0.56 €/kWh). Same
   mechanism produced a one-slot 20.0 at 14:15 (0.56 €/kWh). No energy was actually spent — the room
   (20.31–20.38) stayed inside the pump's hysteresis (valve 0, flow-desired 0 throughout).

**Changes made**

- `_shape_peak_coast` skips a run's pre-charge when the passive coast from the measured temperature
  already reaches the unrounded entry temperature (within 0.05 °C). Replayed on the live horizon:
  06:40 and 09:20 plans become a flat 19.5; six scenarios with genuine pre-charges (overnight
  arbitrage, cold-morning floor step-up, evening buffers under the normal windows) are unchanged
  slot-for-slot.

---

### Review 2026-11-30 — "does it run in the cheap hours? the temp jumps look weird"

~3 weeks live. **Verdict: working, gently.**

```
- Runs in cheap hours: YES (modestly). Over 5 days, hc2flowtemp (heating proxy) averaged 26.1 °C in
  the cheapest price quartile vs 24.3 °C in the most expensive; active-heating hours (flow > 25)
  skewed below the median price. The shift is gentle because the house is slow + well-insulated so
  demand is low and spread out — but it's clearly in the right direction. Comfort held.
```

**The "temp jumps" — two different things:**
1. *Measured* temp (green) sawtooth = the `z2roomtemp` sensor's **0.0625 °C (1/16) quantization**
   plus the pump's own ±0.1 °C deadband cycling. The room is actually stable to within ±0.1 °C; the
   zoomed y-axis just makes it look jagged. Not a logic issue, nothing to fix.
2. *Commanded* setpoint (blue) **choppiness** — a real artifact. A single slot dipping just under the
   peak threshold (e.g. 2026-11-30 16:00 at 0.221 vs thr 0.233) split one coast into
   19.5 → 20.5 → 19.5, a pointless ~15-min heat burst mid-coast.

**Change 1: bridge short dips** (`_PEAK_BRIDGE_SLOTS = 2`). Before detecting elevated-price runs,
a morphological close fills interior sub-threshold gaps of ≤ 2 slots (30 min) flanked by elevated
prices, so one cheap slot no longer fragments the *setback*. Validated: clean 19.5 block; a ≥3-slot
dip still splits into two genuine peaks.

**Change 2 (the real culprit — found after the user showed a worse midday sawtooth): contiguous
pre-charge.** Between two peaks the cheap gap gets pre-charged for the later peak. The pre-charge
filter was `prices[j] < run_min` (cheaper than the peak's own minimum price). When that gap is nearly
flat and straddles `run_min` (e.g. midday 0.208–0.214 vs run_min 0.212), the per-slot test
cherry-picks every other slot → a 21.0↔19.5 sawtooth across the whole midday. **Fix: gate the
pre-charge on the bridged peak mask (`not peak[j]`) instead of `run_min`**, giving one contiguous
pre-charge block that stops cleanly at any genuinely elevated slot (a preceding peak, which has its
own setback). Validated on the live plan: the midday collapsed from ~8 rapid flips to a single clean
21.0 block (10:30–14:00); whole-horizon setpoint changes dropped ~15 → 9; edge cases clean, no
breaches.

(Note: both are symptoms of the deeper "buffer sized/timed over a whole long run spanning away+home"
behaviour — the pre-charge lands in the cheapest window, which is economically right but can be far
from the home window it serves. The contiguous fix makes it clean; a full comfort-window decoupling
remains a possible future refactor, not needed now.)

---

### Review 2026-11-10 — logic re-evaluation ("is it sound? more performant?")

Empirical check of 3 days live (Nov 8–10) + code review. **Verdict: working well.**

```
- Comfort held: room 20.3–20.9 °C throughout; evenings coast (hc2flowtemp ~22 °C through the
  17:00–20:00 peak on Nov 9 & 10 → pump off during the peak). Morning ~met 20.5 (±0.1).
- Arbitrage working: Nov 10 was an all-day-expensive day (prices ≥ peak-thr 08:00–20:00). It
  pre-charged OVERNIGHT (flow 27–31 °C, room 20.3→20.6) and the pump was OFF all day incl. the 0.40
  evening peak — exactly the intended behaviour. Room coasted 20.9→20.3 over ~15 h, pump off.
- Computationally: a non-issue. GLPK solve (~110 slots) is well under 1 s; the shaping/lead/cap
  helpers are microseconds; recalc only runs every 15 min. Nothing to speed up.
```

**Finding 1 (flagged, kept): all-day-expensive overnight pre-charge is cost-optimal but commands a
cosmetically-high setpoint.** On Nov 10/11 the whole day 08:00–20:00 is one long "peak" run, so
`coast_loss` over the run sizes the buffer to ~0.8 °C → target 21.5, pre-charged 01:00–08:00. The
slow house only *reaches* ~20.6–20.9, so 21.5 is a misleading number. **User asked (AskUserQuestion)
to keep the cost-first behaviour** (cheap overnight heat, pump off all day — the overnight warming to
~20.6 is mild and beats reheating at the 0.40 evening peak) **but make the command honest.**

**Change made: `_cap_to_reachable`** — a final pass that caps every commanded setpoint at the
warmest the house could be by that slot (simulating flat-out heating from the measured temp, rounded
up a step, never below the comfort floor). Behaviour is identical (the pump already heats flat out
below the cap) but the command/graph stop showing unreachable values. Validated: flat→20.5, long
peak→21 buffer, short peak→20.5 meet, cold morning→20.5, no floor breaches; all-day overnight now
caps 21.5→21.0 early (and rises with the room as it actually climbs).

**Finding 2 (flag only, NOT changed): `thermal_max_heat_kw=1.0` may be slightly high.** Nov 10's
overnight pre-charge (pump heating, room 20.31→20.56 over ~4 h at ΔT≈16) implies an *effective*
heat rate of only ~0.65–0.8 kW, vs the modelled 1.0. The pump may have been modulating (flow
27–31 °C, not clearly max), so this isn't conclusive — but it makes the predicted-temp line and the
reachability cap a touch optimistic, and the morning occasionally lands ~0.1 °C under 20.5. **Next
review: get a clean "pump flat-out" heat-rate observation (a deliberate cold-start recovery) and, if
it confirms ~0.8, lower `thermal_max_heat_kw` — that would start the morning pre-heat a bit earlier
and make commands/predictions more honest.**

**Minor (noted, not changed):** `coast_loss` uses the constant `floor_entry` (not the warmer entry
temp), so the buffer under-sizes slightly → an occasional ~0.1 °C predicted dip below floor at a
coast tail; the reported `import_cost` is the LP's, not the shaped commands'. Both cosmetic.

---

### Review 2026-11-06 — "setpoint rose to meet comfort *as* prices rose" (comfort-floor pre-positioning)

User: *"the temperature increased from 20 → 20.5 at ~06:30, exactly when prices started rising to the
morning peak; I'd expect the increase to happen BEFORE prices go up, to avoid the HP running during
elevated prices."* Validated — and worse than it looked: it was a **comfort failure**, not just bad
timing.

```
- Nov 6 cold morning: outside 0–1.6 °C. Overnight command 20.0; room coasted 20.6 → 19.9 by 06:55.
- Floor steps to 20.5 at 06:30; room 19.9 → 0.56 °C comfort_shortfall. hc2flowtemp 27 °C at 07:00+
  (pump heating HARD through the 0.32–0.34 peak), recovering only ~0.15 °C/h → still below floor.
- Morning price trough ~0.22 (03:00–05:00) vs peak ~0.34 (08:00): the comfort heat was delivered at
  the most expensive time instead of the cheapest.
```

**Root cause (replayed the live LP + faithful 15-min command roll):** the LP's *plan* pre-heats
correctly (commands 20.5 from ~02:00, reaches 20.5 by 06:00, shortfall 0) — but its pre-heat ramp is
**sub-resolution** (~0.09 °C/slot ≪ the 0.5 °C step), so the per-slot command rounds it away to a
flat 20.0 and, on the receding horizon, keeps deferring the climb. A real deadband pump therefore
does nothing until the floor actually steps up at 06:30, by which point the slow cold house is below
it and can't catch up without hammering through the peak. `_shape_peak_coast` only committed an
*arbitrage buffer above* the floor (Review 2026-11-05), so this "reach the floor on time" case fell
through — the LP's own buffer here was sub-resolution, so the gate skipped it.

**Change made (this review):** generalised `_shape_peak_coast` from "buffer above the floor for
arbitrage" to "**reach the right temperature before the peak**". For each elevated-price run it now
enters at `max(LP's chosen entry temp, the binding comfort floor)` and **commits that setpoint in the
cheap slots before the run** (bounded 6 h lead, only slots cheaper than the peak and above the floor
already applying there), with a setback to the floor through the run. So:
- A **floor step-up into a peak** (cold morning): pre-heats to *meet* 20.5 in the cheap pre-dawn
  hours and holds it through the peak (the LP's own plan, finally actionable) — comfort heat shifted
  to the cheapest time. It does **not** over-warm to a buffer (honours the 19.5 sleep floor).
- A **clearly-expensive peak** (evening): still pre-charges to the LP's buffer (21.0) and coasts.

**Validated:** faithful overnight roll now commands **20.5 continuously from 23:00** (was 20.0 →
coast → 06:30 scramble); clean energy accounting shows holding comfort costs ~0.41 either way and the
pre-heat delivers it at the cheapest hours (the old "cheap" path was only cheap because it left the
house 0.5 °C cold). Evening still pre-charges+coasts (0 peak-heat). Edge cases pass; never commands
below the floor; `peak_coast_enabled=false` reverts.

**Still residual:** on the *meet-the-floor* morning the pump does a few slots of gentle maintenance
*holding* 20.5 through the peak (vs the old hard catch-up) — fully eliminating that needs a buffer,
which would over-warm the bedroom overnight, so it is deliberately not done. The bulk of the heating
is now before the peak.

**Follow-ups same day (chart feedback):**

1. *"Pre-dawn isn't 23:00–01:00, more like 04:00–06:00, right?"* — the first cut used a fixed 6 h
   lead, so the pre-heat started ~00:30 (too early — warms the bedroom before the sleep setback
   wants). Checked the physics: at ~0 °C outside the pump nets only ~0.09 °C/h, so to reach 20.5 by
   06:30 it must start by **~02:30** (starting at 04:00 → only 20.25 by 06:30, a 0.25 °C miss; 05:00
   → 20.09). So 04:00–06:00 is actually *too late* for a cold night, but the fixed 6 h was too early.
   **Replaced the fixed lead with `_latest_precharge_start`** — walks the passive coast forward from
   the measured temperature and returns the latest start that still reaches the setpoint in time.
   Adaptive: ~02:15 cold, ~03:30 mild. Faithful roll: command now steps to 20.5 at **02:30** (was
   00:30), coasting cooler until then.
2. *"Why does the predicted temp go to 21 while the setpoint is 20.5?"* — the predicted-temp line was
   the LP's *continuous* optimum, which rounding + the peak-coast reshaping move the real commands
   off, so it drew a temperature the setpoint never asked for. **Added `_simulate_commanded_temps`**:
   after shaping, re-predict the trajectory from the commands actually sent (deadband "heat toward
   the setpoint, else coast"), so the predicted line tracks the commanded setpoint (climbs toward 21
   only when 21 is commanded; otherwise rises to 20.5 and holds).
3. Web Gantt: a **dashed vertical gridline + clock-time label at every setpoint change**, plus the
   change time in the hover, so the timing of each step is readable.
4. *"The setpoint comes back up to 20.5 at 17:00 in the middle of the evening peak (comfort window) —
   shouldn't it go up to 21 instead?"* — correct. The evening home window (17:00–23:00, floor 20.5)
   overlaps the price peak, so maintaining 20.5 runs the pump through the expensive hours. The buffer
   that avoids this was knife-edge (it depended on `round(temps[a])` at the run start, which rounded
   to 20.5 on a day where the house was behind). **Replaced the entry target with
   `floor + coast_loss_over_the_run`** — the passive temperature drop across the elevated-price run,
   so the buffer scales with how *long* the expensive period is: a long evening → enter at 21 and
   coast down through the whole peak with the pump off; a short morning bump → just meet 20.5 (no
   bedroom over-warming). Validated: evening pre-charges to 21 and coasts (predicted 20.86 → 20.5,
   pump off 17:00–21:00) on both a caught-up and a behind house; a short 1 h peak stays at 20.5; an
   8 h peak buffers to 21.

---

### Review 2026-11-05 — "started when prices rose instead of before" (calibration + peak-coast shaping)

User flagged: *"this morning the heatpump started when high prices began, instead of starting
earlier — before the high prices — and then stopping when prices got high."* Validated and fixed at
the root.

```
- This morning (2026-11-05): overnight prices ~0.20, morning peak 06:30–09:00 climbing 0.25→0.31.
- Room COASTED down overnight 20.69 → 20.31 (pump off), arriving BELOW the 06:30 floor (20.5).
- Plan commanded a flat 20.5 across the whole morning → pump heated up to the floor DURING the peak
  (hc2flowtemp jumped 21 → 28 °C at ~06:52). comfort_shortfall 0.25, peak_coast 0.0.
```

**Two root causes (diagnosed by replaying the live LP + pulling ebusd history):**

1. **Heat capacity `C` was ~4× too low** (`1.5` vs a fitted `~6.0`; see checklist). The model
   believed the slab leaks heat fast, so (a) its predicted temps swung ~4× more than reality, and
   (b) it wanted to pre-charge *as late as possible* (least standing loss) — which on a receding
   15-min horizon made the pre-charge slide 15 min later every re-solve until it collided with the
   peak and never executed early. Classic procrastination.
2. **A real "maintain-setpoint" deadband pump can't execute the LP's sub-resolution buffer.** With
   correct `C` the economically-optimal buffer for a *modest* peak is only ~0.1 °C — below the
   0.5 °C setpoint step — so it rounds to a flat floor command, and the pump then cycles around the
   floor, heating whenever the room sags *inside* the peak. A flat floor command cannot produce
   "coast through the peak" on a deadband actuator: you must command a buffer *above* the floor
   before the peak and a setback *below* the room during it.

**Changes made (this review):**

- **Recalibrated `thermal_heat_capacity_kwh_per_c` 1.5 → 6.0** from the clean measured coast
  (0.065 °C/h). Predictions now match reality; the plan no longer procrastinates or over-buffers
  (evening pre-charge ceiling dropped 22.0 → 21.0 °C on its own).
- **Added peak-coast command shaping** (`_shape_peak_coast` in `optimization/thermal_preheat.py`,
  new `preheat_peak_coast_enabled`, default on). For each run of elevated-price slots it rounds the
  LP's *own* chosen entry temperature `temps[a]` to the setpoint grid; if that rounds **above** the
  binding comfort floor (a genuinely profitable buffer) it commits a pre-charge to that setpoint in
  the cheap slots just before the peak and a setback to the floor through the peak; if it rounds
  away (a modest peak) the run is left as a gentle hold. Nearest-rounding **is** the gate, so the
  behaviour is "pre-charge-and-coast **only when it saves money**" (the user's explicit choice) and
  tracks the price signal with no extra threshold.

**Validated** (closed-loop replay with a deadband-pump plant model at the fitted `C=6`, and the live
08:58 recalc):
```
- Evening peak (0.20→0.35, big gap): pre-charge to 21.0 at 12:15–15:15, pump OFF through the whole
  15:30–21:00 peak (room coasts 20.8→20.5). peak(>=0.30) heat slots 7 → 0; electricity cost −24%.
- Morning peak (0.20→0.31, modest gap): left as a gentle hold at 20.5 (no pre-charge — wouldn't pay);
  the old hard peak-heating is gone. Cost ~unchanged.
- Edge cases pass: flat day → no pre-charge; clear peak → pre-charge; negative prices feasible;
  no command ever below the comfort floor; toggle off reverts to the raw per-slot optimum.
```

**What to watch next:** confirm the *real* pump executes it tonight (checklist item 3) — authority is
proven so it should, but verify `z2roomtemp` reaches ~21 by 15:15 and the pump stays off through the
evening peak.

---

### Review 2026-11-03 (~4 days after go-live) — "heating during expensive hours"

User flagged: *"the heatpump was still running during expensive times. Remember it's a slow system."*
Validated — the user is right.

```
- Window: last 72 h (2026-10-31 → 11-03). Colder spell: outside 2.3–13.1 °C (mean 8.2).
- Comfort: room 20.94–21.62 °C (mean 21.34); 0 floor breaches — but running WARM (floor is 20.5).
- Setpoint: distinct values only [21.0, 21.5, 22.0] — NEVER reached the 20.5/19.5 floor in 3 days.
- Room temp drifted UP 21.0 → 21.6 over the window; flow temp 23–29 °C through every peak.
- Evening peaks (Sun/Mon/Tue 17–20h @ 0.31–0.34): setpoint 21.5 (flat or rising) — did NOT coast.
```

**Root cause (diagnosed by running the live LP and inspecting it):** the command was
`setpoint = round(T[i+1])` — the *next-slot* temperature. On a slow, weather-compensated system the
next-slot temp during a coast is ~the current room temp, so each slot commanded ≈ the current
temperature (21.5) — i.e. "hold the status quo", which keeps the pump heating. Because the slow
house never actually cooled, every 15-min re-solve restarted from 21.5 and re-commanded 21.5. The
planned coast-to-floor only ever applied to far-future slots that never arrived, so **it never
issued a real setback and never shed load** — it heated straight through the peaks, and even
over-heated (pre-charging to 22 added heat the house couldn't usefully store).

**Change made (this review):** command *control intent* instead of the next-slot temp
(`optimization/thermal_preheat.py`): when the LP delivers heat in a slot → command the target it is
heating toward; when it coasts (q≈0) → command a genuine **setback to the comfort floor** so the
pump stops and the (slow) house drifts down as fast as it can. Verified on live inputs: the plan now
commands 20.5/19.5 (floor) through expensive hours and only bumps up to pre-charge in the cheapest
slots. Hysteresis/anti-chatter retained; all edge-case tests still pass.

**Follow-up same day (user: "the chart looks strange"):** after the setback fix, the setpoint showed
sharp isolated 1-slot spikes to 22 °C and the predicted temp a matching sawtooth. Cause: the
over-optimistic `max_heat_kw=5.0` (with `C=1.5`) let the model believe one 15-min slot raises the
room ~0.8 °C (3.1 °C/h), so the LP pre-charged in minimal single-slot bursts at the cheapest
instants — physically wrong (the house moves ~0.1–0.2 °C/h) and ugly. **Lowered `thermal_max_heat_kw`
default 5.0 → 1.0 kW** (modelled heat-rate ~0.4 °C/h; coast rate UA/C unchanged). Verified on live
inputs: pre-charge is now a gradual multi-hour ramp (19.5→20.0→20.5…) instead of spikes. This is a
first calibration step — if the house proves even slower, lower further / raise `C` next review.

**Follow-up 2026-11-04 (user: "it toggles 19.5↔20.5 in flat periods — bad for the heat pump"):**
confirmed — in near-flat-price windows (overnight prices within ~0.015 €/kWh) the setpoint switched
on/off every few slots. Cause: LP degeneracy — with a linear objective and flat prices the solver
is indifferent between steady heating and bang-bang, and arbitrarily picked bang-bang; the
floor/target command mapping turned that into 19.5↔20.5 toggling. **Fix: L1 smoothing penalty on the
slot-to-slot heat-rate change** (`smoothing_weight`, new field `preheat_smoothing_weight`,
default 0.1 €/kWh). A sustained setback only pays the penalty at its two edges, so genuine
price-driven coasts survive, but high-frequency cycling (which saves nothing) is removed — the
optimum becomes a *unique* steady solution. Verified on live inputs: overnight is now a flat line,
morning/evening peaks still coast to the floor and pre-charge; ~3 % cost vs the most aggressive
(no-smoothing) setting. All regression tests pass.

**Caveat / what to watch:** the setback+smoothing give the quick-veto its best shot, but whether the
*real* house coasts depends on the lever's authority (see checklist #1). Confirm at next review.

---

### Review 2026-10-30 (~1 day after go-live)

```
- Data window: 2026-10-29T13:45Z → 2026-10-30T19:45Z (UTC); samples: room 27, setpoint 72, flow 69
- Comfort: room 20.56–21.19 °C (mean 20.84); floor breaches: 0 (comfort held)
- Setpoint: 72 writes / 25.9 h = 2.8 per h; 71 value-changes, 63 reversals (A→B→A = chatter);
  distinct values [20.0, 20.5, 21.0, 21.5, 22.0]
- Veto mode: last = 'veto' at Thu 22:14 (add-on in control)
- Outside: 5.4–15.3 °C (mean 9.4)
- Flow temp: 21.6–28.4 °C (mean 23.6) — continuously circulating
- Heating energy counter: 11332 → 11338 kWh (Δ6 kWh; only 2 points — too coarse)
- Room dynamics: observed dT/dt range −0.150…+0.150 °C/h (weak/slow control authority)
```

**Findings**

1. **Control works end-to-end.** Veto engaged at go-live; setpoints are written; comfort held all
   day (room 20.56–21.19, never below floor); the room did gently coast overnight
   (20.88 → 20.56 by 04:37) and warm through the day — the intended shape.
2. **Severe setpoint chatter (main defect).** 63 of 71 setpoint changes were A→B→A reversals,
   flipping 20.5 ↔ 21.0 every few minutes. Cause: the continuous optimum sits near a 0.5 °C
   rounding boundary (~20.7), so nearest-rounding flips both between adjacent slots and between
   15-min re-solves; the 5-min verifier + per-recalc re-apply amplify the write rate. Cosmetic +
   perturbs the HP's weather-comp + blunts the strategy.
3. **Weak control authority / model over-optimistic.** Room moved only ~0.6 °C across a day while
   setpoints spanned 19.5–22.0; a sustained 22 °C command (13:15–15:00) barely moved it. Predicted
   swings are larger than reality. Model `C`/`max_heat` need recalibration — deferred (data
   contaminated by chatter; no clean heat-input signal).

**Changes made (this review)**

- **Anti-chatter hysteresis** in `optimization/thermal_preheat.py`: sticky-staircase rounding with a
  0.375 °C deadband, seeded from the setpoint currently commanded (`previous_setpoint`, read from the
  live schedule in `optimizer.recalculate_thermal_setpoints`). Unit-tested: 12 boundary flips → 0,
  while genuine drifts still step cleanly. Expect setpoint changes to drop sharply.
- **Measured room temperature now logged + charted.** `recalculate_thermal_setpoints` appends the
  measured temp to `predictions.thermal_temp_actual` every 15 min and backfills from HA history at
  the daily run (new `HomeAssistantClient.get_history_series`, which passes `end_time`). The web
  Gantt's Heat-Pump row now plots **measured vs predicted** room temp alongside the setpoint command.
- **This review infrastructure**: `scripts/assess_preheat.py` + this log.

**Not changed (deferred, see checklist):** thermal `C` / `max_heat` calibration, savings
quantification — both need the cleaner data the above changes will now produce.
