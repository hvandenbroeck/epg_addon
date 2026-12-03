# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

Home Assistant addon that optimizes heat pumps, hot water, batteries, and EV chargers against
Nordpool/ENTSO-E day-ahead electricity prices, plus load management to avoid grid overload. See
[README.md](README.md) and [documentation/index.md](documentation/index.md) for user-facing docs
(device configuration reference, expressions syntax, battery optimization strategy, etc.) — read
those before touching device-config or optimization logic, they describe behavior this file won't
repeat.

## Running / building

There is no test suite, linter, or build step configured (no `requirements.txt`, `pyproject.toml`,
or pytest config) — dependencies are installed straight into the Dockerfile via `pip install`, and
verification is manual (run the addon, watch `/data/logs/epg_addon.log`, check the web UI).

- **Docker (real deployment path):** `Dockerfile` + `run.sh`. Entrypoint reads `SUPERVISOR_TOKEN`
  and `config.json`, deploys the HA package (`homeassistant/packages/ev_deadline.yaml` →
  `/homeassistant/packages/`, mounted via `map: homeassistant_config:rw` in `config.yaml`), starts
  the Flask UI in the background, then execs `optimization_plan.py --token <token>`. Everything
  Home Assistant needs for a feature (helpers, scripts, REST/template sensors, dashboard card)
  lives under [homeassistant/](homeassistant/) and is shipped with the image — don't tell users
  to hand-create helpers that belong in that package.
- **Local run:** `python3 optimization_plan.py --token <HA_long_lived_token>` — requires
  `config.json` (HA URL, ENTSO-E token, tuning options) at the repo root and `/data/options.json`
  (per-device config, see `DEVICES_CONFIG_EXAMPLE.json`) to exist on disk, since both are read from
  hardcoded absolute paths (`/app/config.json` in [src/config.py](src/config.py), `/data/options.json`
  in [src/devices_config.py](src/devices_config.py)).
- **Web UI standalone:** `python3 -c "from web.server import run_server; run_server()"` — Flask app
  on port 8099.
- `test_expressions.py` is a standalone manual demo script for the expression evaluator (not
  pytest, not wired into CI) — run directly with `python3 test_expressions.py`; note its `sys.path`
  hack points at `/root/addons/epg_addon/src`, so fix that path if running from elsewhere.

## Architecture

**Entrypoint:** [optimization_plan.py](optimization_plan.py) wires everything together and owns
all APScheduler cron jobs: daily optimization (16:05 Europe/Brussels), the 15-minute recalc
(EV deadline plans *then* battery SOC limits, in that order, in one job), load watcher + EV solar
charge controller (every `load_watcher_interval_minutes`), the EV charging-state refresh (same interval), and
periodic device verification (every 5 min). It also serves the manual EV-deadline trigger on port 8100 (POST
`/trigger/ev_deadline_recalc`, answers with the plan summary). Read this file first when
tracing what runs when.

**Two-tier configuration**, both pydantic/JSON-backed, loaded once at import time as module-level
globals (not re-read per request — restart the process to pick up changes):
- [src/config.py](src/config.py) — `CONFIG` dict from `/app/config.json`: HA connection, ENTSO-E
  token, load-watcher/battery tuning numbers.
- [src/devices_config.py](src/devices_config.py) — `devices_config` (pydantic `DevicesConfig`)
  from `/data/options.json`: the list of `Device` objects (type `wp`/`hw`/`battery`/`ev`), each
  carrying its MQTT/entity start-stop `ActionSet`s and type-specific tuning fields. This is the
  single source of truth for what devices exist; almost every module calls
  `devices_config.get_devices_by_type(...)`.

**Orchestration flow** (`HeatpumpOptimizer.run_optimization` in
[src/optimizer.py](src/optimizer.py), the largest and most central module):
1. Fetch ENTSO-E prices for a rolling horizon ([src/price_fetcher.py](src/price_fetcher.py)).
2. Per device type, delegate to [src/optimization/](src/optimization/):
   - `thermal.py` — MILP via PuLP/GLPK for `wp`/`hw` block scheduling (respects min/max gap,
     locked slots already committed within `lock_hours`, and optional expected-daily-runtime from
     `runtime_calculator.py`). Used for `hw` always, and for `wp` only when `wp_preheat_enabled`
     is **off**.
   - `thermal_preheat.py` — **whole-horizon LP** (PuLP/GLPK) for `wp` devices with
     `wp_preheat_enabled=True`, the thermal twin of `battery_lp.py`: the floor slab is a heat
     battery. A first-order RC model (`C·ΔT = q − UA·(T−Tout)·Δt`) lets one LP choose a room
     setpoint per slot that pre-charges the slab in cheap/solar hours and coasts through price
     peaks down to a time-of-day comfort floor (`build_comfort_floor` expands occupancy windows),
     with a soft slack so comfort can never make it infeasible. Electricity `q/COP` is split into
     grid/solar parts exactly like the battery's charge split; `COP` comes from the forecast
     outside temp. It runs in `HeatpumpOptimizer.recalculate_thermal_setpoints` (**not** in
     `run_optimization`, like the battery LP): `is_daily=True` at the end of the daily run and
     `is_daily=False` every 15 min, re-solving against the *measured* room temperature
     (`inside_temp_sensor`) — the thermal analogue of the battery re-solving against measured SOC.
     It runs *before* the battery recalc in both sequences so that recalc's trailing
     `schedule_actions()` schedules the heat-pump entries too. Output is a setpoint per slot,
     grouped into schedule-doc ranges carrying a `setpoint` value; `scheduler.py` writes it via the
     device's `start` action with `{setpoint}` in the payload (no per-range stop — the next range
     overrides and the device verifier holds it between). Outside-temp forecast is fetched once
     (daily) via `forecasting/weather.py` and cached in the schedule doc as `outside_temp_forecast`.
     After the LP, `_shape_peak_coast` (on by `preheat_peak_coast_enabled`) rewrites the commands so a
     real deadband "maintain-setpoint" pump reaches the right temperature *before* each elevated-price
     run and coasts/holds *through* it, instead of heating during the peak. For each run it enters at
     `max(LP entry temp temps[a], binding comfort floor + coast_loss)` — where `coast_loss` is the
     passive temperature drop over the run, so the buffer scales with the run length (a long evening
     home-window peak → enter at 21 and coast down through it pump-off; a short morning bump → just
     meet the floor, no bedroom over-warming) — and commits that setpoint in the cheap slots before
     the run (only slots cheaper than the peak and above the floor already applying there), with a
     setback to the floor through the run. A run gets **no** pre-charge when the house will passively
     coast into it at that (unrounded) entry temperature anyway — otherwise, on a day the LP plans
     no heat, rounding its coast temperature up a 0.5 step (20.3 → 20.5) invents a pre-heat right
     before the peak. The pre-charge starts just-in-time
     (`_latest_precharge_start`: as late as the slow house can still reach the setpoint, ~02:30 on a
     cold morning, later when milder), not a fixed lead. A final `_cap_to_reachable` pass caps every
     command at the warmest the house could physically be by that slot (flat-out heating from the
     measured temp), so on all-day-expensive days it never commands an unreachable value (e.g. 21.5
     when the slow house tops out ~20.9) — behaviour is unchanged, only the command stays truthful.
     The predicted-temp trajectory returned for the UI is re-simulated from the final commands
     (`_simulate_commanded_temps`), not the LP's raw continuous optimum, so the displayed line never
     shows a temperature the setpoint isn't asking for. This covers both a floor step-up
     into a peak (cold morning → pre-heat to *meet* 20.5 in cheap pre-dawn hours; the LP's own plan,
     which the raw sub-resolution command otherwise defers until the pump hammers through the peak)
     and a clearly-expensive peak (evening → buffer above the floor, then coast). The pre-charge
     command is rounded *up* (a deadband pump only starts ~0.2 °C below its setpoint, so rounding
     20.66 down to 20.5 left it idle and the heat landed in the peak), and the setback through a
     run is skipped when `_coast_holds_floor` says the house can't coast through it without
     dropping below the floor (cold all-day-expensive weekdays: a 19.5 afternoon setback just
     forced a flat-out evening catch-up that still missed 20.5). The model is in **metered heat**:
     `UA`/`C`/free gains `G`/weather-dependent capacity `thermal_max_heat_kw + slope·Tout` are fitted
     against the pump's heat output with `scripts/fit_thermal_model.py`, never against the
     electricity counter (the pre-2026-12 `UA 0.024 / C 6` set was, and under-stated cold-day
     demand). Validate planner changes on actual compressor runs (`scripts/assess_preheat.py`), not
     the commanded setpoint.
     See [documentation/heat_pump_preheat.md](documentation/heat_pump_preheat.md).
   - `battery_lp.py` — **whole-horizon linear program** (PuLP/GLPK) that decides each slot's
     battery mode in one global optimization: grid-charge, discharge-to-load, or hold. It honours
     SOC dynamics, round-trip efficiency, charge/discharge rate, predicted load/solar, and prices,
     with a terminal value on leftover SOC so it doesn't dump the battery at horizon end. This
     replaced the old percentile-threshold selection (`battery.py`) **and** the greedy SOC limiter
     (`battery_limiter.py`) — both files are now dead and unimported. Slot selection and
     SOC-awareness are the *same* step: there is no separate "limiting" pass and no whole-day
     solar-only switch (seasonal behaviour — store midday solar in summer, arbitrage from the grid
     in winter — falls out of the per-slot inputs). The LP runs in
     `HeatpumpOptimizer.recalculate_battery_limits` (not in `run_optimization`, which precedes the
     prediction cache the LP needs): `is_daily=True` at the end of the daily run (also records the
     `original_battery_schedule` plan reference for the dashboard) and `is_daily=False` every 15
     min to re-solve against the latest measured SOC. Exported solar is valued at the day-ahead
     price (zeroed where `grid_export_block_threshold` blocks export); tuning is just
     `battery_round_trip_efficiency` and `battery_cycle_cost_per_kwh` — the percentile / time-%
     / price-difference / buffer knobs are gone.
   - `ev_deadline.py` — pure cheapest-slot planner for `ev_deadline_charge_enabled` EVs,
     returning an `EvDeadlinePlan` (full plan + in-progress slot + energy/status). Slot
     *selection* only happens from `recalculate_ev_deadline_plans(full_replan=True)` — the daily
     16:05 optimization and the dashboard "Recalculate now" button (`/trigger/ev_deadline_recalc`)
     — so the plan is fixed once you press the button, rather than drifting every cycle as actual
     SOC falls behind (or ahead of) the prediction. The 15-minute background job calls it with
     `full_replan=False`, which skips `plan_ev_deadline_charge`'s slot search (`lock_plan=True`)
     and only re-*gates* the already-committed plan on `ev_ready_to_charge_condition`: not ready →
     only the in-progress slot stays scheduled, the rest is held back but still written to the
     `"ev_deadline"` TinyDB doc so the UI/HA can show it. Scheduled (EV-ready) plan energy is
     added to predicted usage in the battery solar-only decision (`_scheduled_ev_deadline_kwh`).
     The absolute deadline itself (`input_datetime.ev_deadline_target_time`) is written by the
     `ev_deadline_sync_target_time` automation in
     [homeassistant/packages/ev_deadline.yaml](homeassistant/packages/ev_deadline.yaml); its
     midnight/startup resync only re-fires for a recurring "Today" deadline, never for a one-off
     "Tomorrow" pick, otherwise a "Tomorrow" deadline would re-evaluate relative to "now" every
     night and drift forward a day at a time.
3. Persist the merged schedule to **TinyDB** (`db.json`, at repo root) under doc id `"schedule"` —
   this file is the handoff point between optimization and scheduling/UI; also stores
   `"predictions"`, `"load_watcher"`, `"device_limitations"`, `"ev_deadline"` docs.
4. [src/scheduler.py](src/scheduler.py) reads the TinyDB schedule and creates APScheduler
   `DateTrigger` jobs per start/stop event, resolving battery entries by suffix
   (`_charge`/`_discharge`/`_solar_only`/`_block_grid_export`) back to the right `ActionSet` on the
   `Device` config.

**Device action execution:** [src/devices/_core.py](src/devices/_core.py) (`Devices` class) is the
only place that calls Home Assistant services (`mqtt/publish`, entity services) — everything else
goes through it. Numeric fields in actions (`value`, `option`, MQTT `payload`) support the
`{expression}` mini-language evaluated by `evaluate_expression` in
[src/utils.py](src/utils.py) (safe AST subset: arithmetic + `round/int/float/abs/min/max/sqrt`,
context vars substituted by name — see [documentation/expressions.md](documentation/expressions.md)).
Every executed start/stop action registers with
[src/device_verifier.py](src/device_verifier.py), which re-checks entity/MQTT state on a fixed
schedule (6 checks over 3 minutes) and retries on mismatch, plus runs an independent periodic
sweep of all devices.

**EV charging state:** [src/ev_charging_state.py](src/ev_charging_state.py) is the single
definition of "is this EV charging right now?" — `ev_charging_condition` when configured, else
`load_management.instantaneous_load_entity` above the load watcher's threshold (device's own
`charge_sign`), unreadable always meaning *not* charging. Both the battery-discharge guard and
the UI/dashboard status read it, so they can't disagree. `HeatpumpOptimizer.refresh_ev_charging_state()`
rewrites just the charging fields (and the charging half of `headline`; `plan_headline` keeps the
plan half) of the `"ev_deadline"` doc on the load-watcher interval, so the badge doesn't wait for
the 15-minute plan recalculation.

**Conditional gating:** [src/conditions.py](src/conditions.py) evaluates user-configured
`ConditionGroup`/`EntityCondition` trees against live HA state with an "unknown counts as false"
safety rule (`evaluate_condition_group`). Used for EV-readiness overrides of price-based
grid-export blocking (`ev_ready_to_charge_condition` on a `Device`) — both the scheduler's
grid-export-block start job and `Devices.execute_grid_export_block_start` consult `any_ev_ready()`
before blocking export, so an EV that needs the sun always wins over the price signal — and for
the optional `ev_charging_condition` read via `src/ev_charging_state.py`.

**Battery-discharge guard** ([src/devices/battery_discharge_guard.py](src/devices/battery_discharge_guard.py))
blocks house-battery discharge while an EV charges (`block_battery_discharge_while_charging` on
an EV `Device`), independent of charge mode because it keys off the EV's *observed* charging
state. One instance is shared by every path that can open or close a session — the solar
controller (inline), scheduled price/deadline slots (`Devices.execute_ev_action`, wired in by
[src/scheduler.py](src/scheduler.py)), and a `reconcile()` sweep on the load-watcher interval for
everything else. `device_verifier.run_periodic_verification` asks the guard which batteries are
held so it doesn't "repair" a discharge slot the guard is deliberately holding off.

**EV solar charging** ([src/devices/ev_solar_charge.py](src/devices/ev_solar_charge.py), the
largest device module) is a separate control loop from price-based EV scheduling — active only
when a device has `solar_charge_only=True`; it dynamically sets charge current from live solar
surplus, handles phase switching/balancing, and the battery-first lockout (discharge blocking now
lives in the shared battery-discharge guard below). It shares the same `Devices` instance and HA
client as the optimizer rather than owning its own connection.

**Load management** ([src/load_watcher/](src/load_watcher/)) is independent of the price
optimizer: it watches instantaneous grid load every `load_watcher_interval_minutes`, computes
available headroom against `max_peak_kW`, and applies per-device power limits
(`energy_monitor.py` → `peak_calculator.py` → `limit_calculator.py` → `limit_applier.py`), ordered
by each device's `load_management.load_priority`.

**Forecasting** ([src/forecasting/](src/forecasting/)) produces the ML usage/solar predictions
consumed by battery SOC limiting and the UI: `statistics_loader.py`/`weather.py` gather HA history
and weather, `prediction.py` runs the LightGBM models, `curtailment_history.py` excludes hours
where grid export was blocked from solar training (so curtailment doesn't get misread as low
production), `battery_soc_prediction.py` projects SOC forward from the finalized schedule.
(`price_history.py` still caches ENTSO-E history and exposes `get_price_percentiles`, but the
battery LP no longer uses percentile thresholds, so nothing in the optimizer calls it now.)
Predictions are cached in TinyDB by `_calculate_and_cache_predictions()` (run once at optimization
time) rather than recomputed on every 15-minute SOC recalculation — the battery LP reads this cache.

**Web UI** ([web/server.py](web/server.py), Flask + Plotly, port 8099) reads only from TinyDB —
it has no write path back into optimization state. `/api/gantt` server-renders a Plotly figure
(schedule Gantt + price histogram + usage/solar/SOC predictions on shared x-axis) as an HTML
fragment consumed by [web/templates/index.html](web/templates/index.html). `/api/ev_deadline`
is also polled by the HA package's REST sensor, so its shape (`devices`, always-present
`primary`) is an external contract — keep it stable.

## Conventions worth knowing

- Slot size is 15 minutes by default (`slot_minutes` in `config.json`); most time math flows
  through `slot_to_time`/`time_to_slot`/`slots_to_iso_ranges`/`merge_sequential_timeslots` in
  [src/utils.py](src/utils.py) — reuse these rather than re-deriving slot arithmetic.
  Battery/EV schedule-doc keys are built as `f"{device.name}_{suffix}"`
  (`_charge`, `_discharge`, `_solar_only`, `_block_grid_export`); the suffix table is duplicated
  between [src/scheduler.py](src/scheduler.py) and [src/device_verifier.py](src/device_verifier.py)
  — keep both in sync if it changes.
- Multiple devices of the same `type` are supported everywhere (the codebase iterates
  `devices_config.get_devices_by_type(...)`, not single named devices) — don't reintroduce
  single-device assumptions.
- TinyDB (`db.json`) is the only persistence layer and the sole handoff between the optimizer,
  scheduler, load watcher, and web UI — there is no other IPC between the daily optimization
  process and the Flask process beyond this file.
