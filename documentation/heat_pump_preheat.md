# Heat Pump Thermal Pre-Heating

Thermal pre-heating is an opt-in heat-pump planning mode that treats your heated floor slab as a
**heat battery**: it pushes heating into the cheapest (and solar) hours and lets the slab coast
through price peaks, while never letting the room fall below a comfort floor that depends on the
time of day. It replaces the block/min-gap/max-gap scheduler (see
[Heat Pump Runtime](heat_pump_runtime.md)) for the devices that enable it.

It is the thermal counterpart of the [Battery Optimization](battery_optimization.md) LP, and works
the same way: one linear program over the whole price horizon, re-solved every 15 minutes against
the latest **measured room temperature** (the thermal "state of charge").

## When to use it

Use it for weather-compensated, continuously-modulating systems with high thermal mass —
underfloor heating in particular. Such systems never really turn *off*; they modulate a low flow
temperature around the clock, and the slab holds heat for many hours. The only useful control lever
is the **zone setpoint**, and a block on/off scheduler cannot express "carry the house warm on
cheap power overnight, then drift down through the evening peak". The block scheduler remains the
right choice for genuinely on/off heat sources.

## How it works

For each enabled device the planner solves, over every slot of the horizon:

- **Decision:** a room-temperature trajectory `T[i]` and the useful heat `q[i] ≥ 0` delivered each
  slot, linked by a first-order RC thermal model

  ```
  C · (T[i+1] − T[i]) = q[i] − UA · (T[i] − Tout[i]) · Δt + G · Δt
  0 ≤ q[i] ≤ (Qmax + Qslope · Tout[i]) · Δt
  ```

  where `C` is the house's heat capacity (kWh/°C), `UA` the heat-loss coefficient (kW/°C), `G` the
  free heat gains (people, appliances, sun, ventilation heat recovery), `Tout` the forecast outside
  temperature and `Δt` the slot length in hours. All of these are in **metered heat** (the pump's
  heat output), so electricity is `q / COP`. The capacity line is the pump's *weather-dependent*
  limit: a weather-compensated pump runs a fixed heat curve, so the floor only accepts so much heat
  at that flow temperature — more when it is cold, less when it is mild. On a cold night most of it
  is already needed just to hold the temperature, which is why pre-charging is a mild-weather tool.
- **Comfort:** `T[i]` is kept within `[comfort_floor[i], preheat_max_setpoint]`. The floor varies by
  time of day from your occupancy windows. A soft slack keeps the problem feasible when the floor
  physically cannot be held (e.g. the coldest hour at a low heat rate), sacrificing comfort only as
  a last resort and by the smallest possible amount.
- **Cost:** electricity drawn is `q[i] / COP[i]`, split (exactly like the battery's grid/solar
  split) into a grid part priced at the import price and a solar part priced at the forgone export
  revenue and capped by the predicted PV surplus that slot. `COP[i]` is derived from the forecast
  outside temperature. A terminal credit on the heat left in the slab stops the plan dumping heat in
  the final slots, and an optional `preheat_penalty_per_c` discourages carrying the slab hotter than
  the arbitrage justifies (a linear stand-in for the lower COP of a higher flow temperature).

The per-slot `T` solution is rounded to `preheat_setpoint_resolution` and written to the device as a
**setpoint per slot** via the device's `start` action, using the `{setpoint}` expression (see
below). There is no "stop" action per range — the next range's setpoint overrides the previous one,
and the [device verifier](device_configuration.md#action-sets) holds the current setpoint in
between. The plan is recomputed at the daily 16:05 optimization and re-solved every 15 minutes
against the measured room temperature, so it tracks reality as the house warms or cools.

### Example behaviour

With a sharp evening price peak (17:00–21:00) the planner pre-heats the slab in the cheaper hours
just before (commanding a setpoint a step above the comfort floor), then commands a **setback
through the peak** so the pump stays off and the room coasts down along the comfort floor — buying
the same comfort for roughly a third less, with the heat stored before the expensive window.

The same command shaping (`preheat_peak_coast_enabled`) also handles a **comfort-floor step-up that
lands on a price rise** — e.g. the morning floor jumping to 20.5 °C at 06:30 just as prices climb to
a morning peak. Because this is a very-high-mass house, reaching the new floor takes hours, so the
planner commits the climb in the cheap pre-dawn hours and arrives at the floor *before* the peak,
rather than heating hard *through* the peak to catch up (and still falling short). The amount of
pre-heat tracks the price signal: it only ever commands into slots cheaper than the peak, so the
comfort heat that must be spent anyway is simply shifted to the cheapest hours. A genuinely
expensive peak additionally gets a buffer above the floor (so the pump fully coasts through it); a
floor step-up into a milder peak is pre-heated just to *meet* the floor, without over-warming.

The setback through a peak is only applied when the model says the house **can** coast through it
without dropping below the floor. On a cold weekday where prices are high from morning to night,
the pump cannot pre-charge enough, and a 19.5 °C setback all afternoon would just let the room sag
and force a flat-out catch-up *in* the evening peak that still misses 20.5 °C. In that case the
planner keeps heating in the run's cheapest hours instead — comfort first, then cost.

## Configuration

Set `wp_preheat_enabled: true` on a `wp` device and point the planner at the room-temperature
sensor it should track. The device's `start` action must set the zone to the planned value using
the `{setpoint}` expression; the `stop` action is used only as a fallback revert and is otherwise
unused in this mode.

```json
{
  "name": "wp",
  "type": "wp",
  "inside_temp_sensor": "sensor.ebusd_700_z2roomtemp",
  "outside_temp_sensor": "sensor.ebusd_700_displayedoutsidetemp",
  "wp_preheat_enabled": true,
  "preheat_max_setpoint": 22.0,
  "preheat_comfort_default_min_temp": 19.5,
  "preheat_comfort_windows": [
    { "start": "23:00", "end": "06:30", "min_temp": 19.5 },
    { "start": "06:30", "end": "08:30", "min_temp": 20.5 },
    { "start": "17:00", "end": "23:00", "min_temp": 20.5 },
    { "start": "08:30", "end": "17:00", "min_temp": 20.5, "days": ["sat", "sun"] }
  ],
  "thermal_heat_loss_kw_per_c": 0.173,
  "thermal_heat_capacity_kwh_per_c": 52.0,
  "thermal_free_gain_kw": 0.79,
  "thermal_max_heat_kw": 4.0,
  "thermal_max_heat_slope_kw_per_c": -0.17,
  "start": {
    "mqtt": [
      { "topic": "ebusd/700/z2sfmode/set", "payload": "veto" },
      { "topic": "ebusd/700/z2quickvetotemp/set", "payload": "{setpoint}" }
    ]
  },
  "stop": {
    "mqtt": [
      { "topic": "ebusd/700/z2sfmode/set", "payload": "auto" },
      { "topic": "ebusd/700/z2quickvetotemp/set", "payload": "20" }
    ]
  }
}
```

### Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `wp_preheat_enabled` | bool | `false` | Use the thermal setpoint LP instead of the block scheduler for this heat pump |
| `inside_temp_sensor` | string | — | **Required.** Room-temperature sensor the plan tracks (the thermal "SOC") |
| `outside_temp_sensor` | string | — | Fallback outside-temperature sensor if the weather forecast is unavailable |
| `preheat_max_setpoint` | number | `22.0` | Highest room setpoint the planner may command when pre-heating (°C) |
| `preheat_comfort_default_min_temp` | number | `19.5` | Minimum room temperature when no comfort window matches (the "away"/default floor) |
| `preheat_comfort_windows` | list | `[]` | Occupancy windows raising the minimum room temperature at certain times/days (see below) |
| `preheat_setpoint_resolution` | number | `0.5` | Rounding step for the commanded setpoint (°C) |
| `preheat_penalty_per_c` | number | `0.0` | Extra cost per °C above the comfort floor per slot (€); raise to discourage carrying the slab hotter than needed |
| `preheat_smoothing_weight` | number | `0.1` | L1 penalty (€ per kWh of slot-to-slot heat-rate change) keeping a consistent temperature in flat-price periods instead of on/off cycling; higher = steadier, only coasts on bigger price gaps; 0 disables |
| `preheat_peak_coast_enabled` | bool | `true` | Reshape commands around price peaks so a real (deadband) pump reaches the right temperature in the cheap slots **before** a peak and coasts/holds **through** it, instead of heating during the peak. It pre-heats to *meet* a comfort-floor step-up that lands on a price rise (cold morning), and to a *buffer above* the floor for a clearly-expensive peak (so the pump fully coasts). Only ever pre-charges into slots cheaper than the peak, so it shifts mandatory comfort heat to the cheapest hours rather than heating for no saving — and skips the pre-charge entirely when the house will coast into the peak warm enough on its own. The pre-charge setpoint is rounded *up* (the pump only starts ~0.2 °C below its setpoint), and the setback through the peak is skipped when the house cannot coast through it without dropping below the floor. Set `false` to command the raw per-slot optimum |
| `thermal_heat_loss_kw_per_c` | number | `0.173` | Heat-loss coefficient UA (kW of heat per °C inside/outside difference) |
| `thermal_heat_capacity_kwh_per_c` | number | `52.0` | Effective heat capacity (kWh of heat per °C) — energy to raise the house 1 °C. With UA it sets the coast rate (τ = C/UA). Larger = slower to heat/cool |
| `thermal_free_gain_kw` | number | `0.79` | Free heat gains (kW) — occupants, appliances, sun, ventilation heat recovery. Heat demand ≈ UA·(Tin−Tout) − gains; `0` = none |
| `thermal_max_heat_kw` | number | `4.0` | Heat the pump delivers on average while heating is enabled (kW) — at 0 °C outside when `thermal_max_heat_slope_kw_per_c` is set, otherwise always. Caps the pre-charge rate |
| `thermal_max_heat_slope_kw_per_c` | number | `-0.17` | Change in deliverable heat per °C of outside temperature (kW/°C); negative because the heat curve runs a hotter flow when it is colder. `0` = constant |
| `thermal_cop_ref` | number | `4.0` | Reference heating COP at `thermal_cop_tout_ref` outside temperature (metered heat ÷ electricity) |
| `thermal_cop_slope` | number | `0.0` | COP change per °C of outside temperature (higher when milder); ≈ 0 for a low-flow-temperature floor system |
| `thermal_cop_tout_ref` | number | `7.0` | Outside temperature (°C) at which COP equals `thermal_cop_ref` |

#### Comfort windows

Each window is `{ "start": "HH:MM", "end": "HH:MM", "min_temp": <°C>, "days": [..] }`:

- `start`/`end` are local times; a window may wrap past midnight (`end` ≤ `start`, e.g. a sleep
  window `23:00`–`06:30`).
- `days` restricts the window to certain weekdays (`mon`..`sun`); omit it for every day.
- Slots matched by several windows take the **highest** `min_temp`; unmatched slots use
  `preheat_comfort_default_min_temp`.

### Tuning the thermal model

The defaults were fitted (2026-12-03) to 10 days of a well-insulated underfloor house, outside
−7…+10 °C, and are a reasonable starting point, but they are house-specific. **Fit them against the
pump's metered heat output, not its electricity counter** — the planner works in heat and divides by
the COP itself, so a UA fitted on electricity under-states demand ~4× and, worse, gets the cold-day
slope wrong (the planner then believes it can pre-charge on cold nights when the pump has no
headroom).

```
python3 scripts/fit_thermal_model.py [days_back]     # from the SSH add-on shell, read-only
```

pulls room/outside temperature and the pump's heat output (`sensor.ebusd_hmu_currentyieldpower_2`)
from Home Assistant history, fits `UA`, `G` and `C` by minimising 24 h-ahead room-temperature
prediction error, measures the deliverable heat while heating is enabled vs outside temperature, and
prints the fields to set. For this house: RMSE 0.16 °C with the fit vs 0.44 °C (+0.57 °C bias) for
the previous `UA 0.024 / C 6 / no gains` set. Re-run it after a much colder spell — the cold end is
where the planner most needs to be right.

- **`UA`, `G`, `C`** trade off along a ridge (a slightly higher UA with higher gains predicts almost
  the same); what matters is the predicted demand `UA·(Tin−Tout) − G` and the coast rate τ = C/UA
  (≈ 300 h here). A pump-off coast alone only measures τ, not the scale.
- **`thermal_max_heat_kw` / `thermal_max_heat_slope_kw_per_c`** — from periods when heating was
  enabled and the room stayed below the setpoint (the pump was capacity-limited, not idling).
- **`preheat_max_setpoint`** — the pre-heat ceiling. Higher allows more load shifting but runs the
  slab (and flow temperature) hotter, which lowers COP; raise it only if your comfort allows.

## Interaction with other features

- **Solar:** the planner reads the same cached PV-surplus prediction as the battery LP and prefers
  to cover heating from surplus first. The two optimizers see the surplus independently (they do not
  co-schedule it), so on very sunny days the same kWh may be counted as available to both — a
  first-order approximation.
- **Load management:** unchanged. If the heat pump participates in load management, its power limit
  is still applied independently of the setpoint plan.

## Verifying it is working

- Logs: look for `🔥 wp: thermal LP plan — deliver … kWh heat …` at 16:05 and every 15 minutes, and
  `📅 Scheduled WP SETPOINT <value>°C at …` from the scheduler.
- Check when the compressor **actually ran**, not just the commanded setpoint: the pump only starts
  once the room is a little below the setpoint and then runs in fixed bursts, so heat can land in
  other slots than the plan's. `python3 scripts/assess_preheat.py [hours]` (from the SSH add-on)
  reconstructs every run from `sensor.ebusd_hmu_currentconsumedpower_2` /
  `currentyieldpower_2`, splits space heating from hot water, and shows the price paid per run and
  per day — see [preheat_review_log.md](preheat_review_log.md).
- The schedule doc (`db.json`, and the web UI Gantt) shows `wp` ranges carrying a `setpoint` value;
  `thermal_plan_summary` records the economics and `predictions.thermal_temp` the predicted room
  temperature trajectory.
- To revert to the block scheduler, set `wp_preheat_enabled: false` (and restore a fixed
  `z2quickvetotemp` payload) and restart the addon.
