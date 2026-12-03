"""Whole-horizon heat-pump pre-heating via linear programming (PuLP/GLPK).

This is the thermal-mass counterpart of ``battery_lp.py``. Where that module treats the house
battery as a store of electricity, this one treats the heated floor slab as a store of *heat*:
one linear program over the whole price horizon decides a room-temperature setpoint trajectory
that pushes heating into the cheapest (and solar) hours and lets the slab coast through the
expensive ones, never crossing the comfort floor that applies at that time of day.

Why an LP (and why the old block/min-gap/max-gap MILP in ``thermal.py`` is the wrong model for a
weather-compensated floor-heating system):

- Floor heating never really turns *off*; it modulates a low flow temperature continuously, and
  the slab has an enormous thermal time constant (days, not minutes). The addon's only real lever
  is the zone *setpoint*. A block scheduler that toggles a device on and off for an hour cannot
  express "carry the house at 20.8 °C overnight on cheap power, then let it drift to 19.5 °C
  through the evening peak".
- Because the time constant far exceeds the optimization horizon, the slab is close to a loss-free
  heat store over a day: concentrating heat into the cheap overnight trough and midday solar, then
  coasting through peaks, costs almost nothing in comfort. The LP finds that automatically from the
  per-slot price / solar / outside-temperature inputs — no thresholds, no seasonal switch.

Physical model (first-order RC, one capacitance):

    C · (T[i+1] - T[i]) = q[i] - UA · (T[i] - Tout[i]) · Δt + G · Δt     (energy balance, kWh)
    0 ≤ q[i] ≤ max(0, Qmax + Qslope · Tout[i]) · Δt                      (pump capacity)

  T[i]    room temperature at the start of slot i (°C)        — decision variable
  q[i]    heat delivered to the house during slot i (kWh_th, ≥ 0) — decision variable
  C       effective heat capacity (kWh_th/°C) — how much heat raises the house 1 °C
  UA      heat-loss coefficient (kW_th/°C) — steady-state loss per °C of inside/outside difference
  G       free heat gains (kW_th) — occupants, appliances, sun, ventilation heat recovery
  Qmax    deliverable heat at 0 °C outside (kW_th); Qslope (kW/°C, ≤ 0) its weather dependence. A
          weather-compensated pump runs a fixed heat curve, so the floor accepts roughly
          k·(flow target − room) — more when it is cold, less when it is mild — and on a cold night
          most of that is already needed just to *hold* the temperature, leaving little to pre-charge.
  Tout[i] forecast outside temperature during slot i (°C)
  Δt      slot length (hours)

All heat quantities are *metered heat* (the pump's yield), so electricity is ``q / COP`` with the
real COP. Calibrate UA/G/C against the pump's heat-output history, not against its electricity
counter (see documentation/heat_pump_preheat.md).

Electrical cost couples in through the COP: the electricity drawn in slot i is ``q[i] / COP[i]``,
split (exactly like the battery's grid/solar charge split) into a grid part priced at the import
price and a solar part priced at the forgone export revenue, with the solar part capped by the
predicted PV surplus in that slot. ``COP[i]`` is derived from the forecast outside temperature.

Actuation: the per-slot ``T`` solution is rounded to the setpoint resolution and emitted as a
setpoint per slot. ``optimizer.recalculate_thermal_setpoints`` groups equal consecutive setpoints
into schedule-doc ranges carrying a ``setpoint`` value; the scheduler writes that value to the
device each range via the device's ``start`` action with ``{setpoint}`` in the payload. The plan is
re-solved every 15 min against the latest *measured* room temperature, the thermal analogue of the
battery re-solving against measured SOC.
"""
import logging
import math
from datetime import datetime, timedelta

import pulp

logger = logging.getLogger(__name__)

# Heat below this (kWh) in a slot is treated as "not heating" when summarising — keeps solver
# round-off from reporting spurious milliwatt-hours.
_EPS_KWH = 1e-4

# Penalty (EUR per °C of unmet comfort floor) on the soft slack that lets the LP stay feasible
# when the comfort floor cannot physically be held (e.g. heat rate too low on the coldest hour).
# Far above any real price so comfort is sacrificed only as a genuine last resort, and then by the
# smallest possible amount.
_COMFORT_SLACK_PENALTY = 1000.0

# Penalty (EUR per °C) on exceeding the pre-heat ceiling. The ceiling is soft because heating can
# only add heat (q >= 0); if the measured room temperature already sits above the ceiling the LP
# must be allowed to coast down at the passive-loss rate rather than becoming infeasible. The
# penalty keeps the solution at or below the ceiling whenever that is physically possible.
_CEILING_SLACK_PENALTY = 500.0


def _build_slot_series(predictions, horizon_start, slot_minutes, n_slots):
    """Project a list of ``{'timestamp', 'predicted_kwh'}`` dicts onto a per-slot kWh array.

    Identical in shape to ``battery_lp._build_slot_series``: values are already per-slot kWh, so
    this only places each prediction at its slot index. Missing slots default to 0.0.
    """
    series = [0.0] * n_slots
    if not predictions:
        return series
    for pred in predictions:
        t = pred['timestamp']
        if isinstance(t, str):
            t = datetime.fromisoformat(t.replace('Z', '+00:00'))
        if hasattr(t, 'replace'):
            t = t.replace(tzinfo=None)
        idx = int((t - horizon_start).total_seconds() / 60 / slot_minutes)
        if 0 <= idx < n_slots:
            series[idx] = max(0.0, float(pred['predicted_kwh']))
    return series


def _cop_per_slot(outside_temp, cop_ref, cop_slope, tout_ref, cop_min, cop_max):
    """Linear COP model as a function of outside temperature.

    COP falls as it gets colder (lower source temperature, higher flow temperature demand). A
    simple affine model ``cop_ref + cop_slope·(Tout − tout_ref)`` clamped to a sane band is enough
    here: the absolute level only scales electrical cost, and the *slope* is what makes the LP
    prefer to pre-heat on the milder part of the day. Pre-heating the slab hotter also lowers COP
    (higher flow temperature); that second-order effect is represented by the separate preheat
    penalty rather than making COP depend on the decision variable (which would break linearity).
    """
    out = []
    for t in outside_temp:
        c = cop_ref + cop_slope * (t - tout_ref)
        out.append(min(cop_max, max(cop_min, c)))
    return out


# A slot counts as part of a price "peak" when its price sits in the upper half of the day's
# trough-to-peak range. Peaks narrower than this fraction of the range are ignored.
_PEAK_RANGE_FRACTION = 0.5
# Horizons flatter than this (EUR/kWh trough-to-peak) have no peak worth pre-charging for.
_PEAK_MIN_SPREAD = 0.03
# Bridge single short sub-threshold dips inside an otherwise-elevated run, so one slot that dips
# just under the threshold doesn't fragment the setback into 19.5→20.5→19.5 (a pointless ~15-min
# heat burst mid-coast). A gap of up to this many slots flanked by elevated prices counts as peak.
_PEAK_BRIDGE_SLOTS = 2
# Hard cap on how early a pre-charge may start (safety bound on the adaptive lead below). The actual
# lead is computed just-in-time from the net heat rate; on a very-high-mass house that rate is slow
# (a few tenths of a °C/h, less when it is cold out) so reaching a setpoint before a morning step-up
# can still need a few hours — but never more than this.
_PEAK_PRECHARGE_MAX_LEAD_SLOTS = 28
# A run gets no pre-charge when the house will passively coast into it within this much (°C) of the
# temperature it needs — the gap is rounding noise next to the 0.5 °C setpoint step, not a buffer.
_PRECHARGE_SKIP_TOL_C = 0.05
# A peak setback is only applied when the simulated coast stays within this much (°C) of the comfort
# floor through the whole run (sub-resolution: the pump's own deadband is about this wide).
_COAST_FLOOR_TOL_C = 0.15


class _House:
    """The LP's RC house model, shared by the post-processing helpers so they all simulate the same
    physics as the LP: net passive loss, free gains and the weather-dependent pump capacity."""

    def __init__(self, ua: float, heat_cap: float, gain_kw: float, e_slot: list[float],
                 outside_temp: list[float], slot_hours: float):
        self.ua = ua
        self.cap = heat_cap
        self.gain = gain_kw
        self.e_slot = e_slot
        self.outside = outside_temp
        self.slot_hours = slot_hours

    def tout(self, j: int) -> float:
        if j < len(self.outside):
            return self.outside[j]
        return self.outside[-1] if self.outside else 10.0

    def heat_max(self, j: int) -> float:
        """Most heat (kWh) the pump can deliver in slot ``j``."""
        if j < len(self.e_slot):
            return self.e_slot[j]
        return self.e_slot[-1] if self.e_slot else 0.0

    def loss(self, t: float, j: int) -> float:
        """Net passive heat loss (kWh) over slot ``j`` at room temperature ``t`` (negative = gains win)."""
        return (self.ua * (t - self.tout(j)) - self.gain) * self.slot_hours

    def step(self, t: float, j: int, q: float = 0.0) -> float:
        """Room temperature after slot ``j`` when ``q`` kWh of heat is delivered in it."""
        return t + (q - self.loss(t, j)) / self.cap

    def heat_toward(self, t: float, j: int, target: float) -> float:
        """Heat a maintain-setpoint pump delivers in slot ``j``: enough to reach ``target``, capped."""
        if t >= target:
            return 0.0
        return max(0.0, min(self.heat_max(j), self.cap * (target - t) + self.loss(t, j)))


def _passive_temp(t_now: float, start: int, end: int, house: _House) -> float:
    """Room temperature at boundary ``end`` if no heat is delivered from boundary ``start`` on."""
    t = t_now
    for j in range(start, end):
        t = house.step(t, j)
    return t


def _latest_precharge_start(target: float, a: int, cur: int, t_now: float, house: _House,
                            cap: int) -> int:
    """Latest slot at which a pre-charge to ``target`` can start and still arrive by slot ``a``.

    The house is slow, so "pre-heat before the peak" must start early enough — but no earlier, or it
    just carries the room warm (and slightly lossy) for no reason, and overnight that means warming
    the bedroom sooner than the sleep setback wants. This walks the passive coast forward from the
    measured room temperature ``t_now``, then for each candidate start (latest first) simulates the
    rate-limited climb to ``target`` and returns the latest start that still reaches it by ``a``.
    Because the net rate falls as it gets colder, the lead this returns is automatically longer on a
    cold night and shorter on a mild one. Bounded below by ``a - cap``.
    """
    lo = max(cur, a - cap)
    if lo >= a:
        return a
    # Passive coast temperature at each boundary from now (no heat delivered).
    coast = {cur: t_now}
    t = t_now
    for j in range(cur, a):
        t = house.step(t, j)
        coast[j + 1] = t
    for t_start in range(a - 1, lo - 1, -1):          # try the latest start first
        temp = coast[t_start]
        for j in range(t_start, a):
            if temp < target - 0.02:
                q = house.heat_toward(temp, j, target)
            else:
                q = max(0.0, house.loss(temp, j))       # hold
            temp = house.step(temp, j, q)
        if temp >= target - 0.03:
            return t_start
    return lo


def _cap_to_reachable(setpoints: list[float], t0: float, cur: int, n: int, comfort_floor: list[float],
                      house: _House, resolution: float) -> list[float]:
    """Cap each commanded setpoint at the warmest the slow house could possibly be by that slot.

    Simulates the upper-bound trajectory — heating flat out from the measured temperature every slot
    — and caps each setpoint to just above it (rounded up a step, never below the comfort floor). On
    an all-day-expensive day the raw buffer/LP target can sit well above what a few hours of heating
    actually delivers, so the setpoint would read e.g. 21.5 °C while the room tops out near 20.9.
    Capping keeps behaviour identical (the pump still heats flat out below the cap) but the command —
    and the graph — stay truthful.
    """
    out = list(setpoints)
    t = t0
    for i in range(cur, n):
        t = house.step(t, i, house.heat_max(i))                        # temp if heating flat out
        cap = math.ceil(t / resolution - 1e-9) * resolution
        floor_cmd = math.ceil(comfort_floor[i] / resolution - 1e-9) * resolution
        out[i] = min(out[i], max(floor_cmd, cap))
    return out


def _simulate_commanded_temps(setpoints: list[float], t0: float, cur: int, n: int,
                              house: _House) -> list[float]:
    """Predicted room-temperature trajectory under the *commanded* setpoints (for display).

    Models the real zone controller: in each slot heat (capped at the pump's capacity for that
    slot) toward the commanded setpoint when the room is below it, otherwise let the room coast on
    passive loss. Returns ``[None]*cur`` then one temperature per boundary ``cur..n`` (length
    ``n+1``), so the predicted line never shows a temperature the setpoint is not asking for.
    """
    temps: list = [None] * cur
    t = t0
    temps.append(round(t, 3))
    for i in range(cur, n):
        t = house.step(t, i, house.heat_toward(t, i, setpoints[i]))
        temps.append(round(t, 3))
    return temps


def _coast_holds_floor(t_now: float, cur: int, a: int, b: int, raises: dict, setpoints: list[float],
                       comfort_floor: list[float], resolution: float,
                       house: _House) -> bool:
    """Would setting the elevated run ``[a, b)`` back to its comfort floor keep the room on the floor?

    Simulates the house from the measured temperature: the commands up to the run (including the
    pre-charge ``raises`` for it), then the setback commands through the run, with the pump heating
    toward each command at its weather-dependent capacity. Returns False if the room would end up
    more than ``_COAST_FLOOR_TOL_C`` below the floor anywhere in the run — the coast is not physically
    available, so a setback would only defer heat into the peak and still miss comfort.
    """
    t = t_now
    for j in range(cur, a):
        cmd = max(setpoints[j], raises.get(j, setpoints[j]))
        t = house.step(t, j, house.heat_toward(t, j, cmd))
    for j in range(a, b):
        floor_cmd = math.ceil(comfort_floor[j] / resolution - 1e-9) * resolution
        t = house.step(t, j, house.heat_toward(t, j, floor_cmd))
        if t < comfort_floor[min(j + 1, len(comfort_floor) - 1)] - _COAST_FLOOR_TOL_C:
            return False
    return True


def _shape_peak_coast(setpoints: list[float], temps: list, prices: list[float],
                      comfort_floor: list[float], cur: int, n: int, *,
                      resolution: float, max_setpoint: float, house: _House) -> list[float]:
    """Rewrite the commands around price peaks so a real (deadband "maintain-setpoint") heat pump
    reaches the right temperature *before* a peak and coasts *through* it, instead of heating during
    the peak.

    The LP already decides, per slot, the economically optimal room temperature, and its trajectory
    ``temps`` ramps up to meet each comfort floor and to carry any buffer it judged worthwhile. The
    trouble is that ramp is sub-resolution per slot (a fraction of the 0.5 °C step), so the per-slot
    command rounds it away to a flat value and, on a receding horizon, keeps deferring the climb —
    a real deadband pump then does nothing until the comfort floor actually steps up, by which point
    the slow house is already below it and the pump heats hard *through* the price peak to catch up
    (and still falls short). The symptom: the setpoint rises to meet comfort exactly as prices rise.

    This pass commits the climb. For each run of elevated-price slots it picks the temperature to
    enter the peak at — the binding comfort floor during the run, plus any extra buffer the LP's own
    ``temps[a]`` carried above it — and commands that setpoint in the cheap slots *before* the run
    (cheaper than the peak, and only where it lifts above the floor that already applies there), so
    the slow house is at that temperature by the time the peak/floor-step arrives. Through the run it
    commands a setback to the comfort floor, so a pump that reached a buffer above the floor coasts
    down with no heat, and one that only reached the floor merely holds it. The pre-charge starts
    just-in-time (``_latest_precharge_start`` — as late as the slow house can still make it, which is
    later on a mild night and earlier on a cold one), so it does not warm the room sooner than
    needed. Pre-charging only into slots cheaper than the peak keeps it a genuine saving: the comfort
    heat that must be spent anyway is shifted to the cheapest hours.
    """
    out = list(setpoints)
    future = prices[cur:n]
    if len(future) < 4:
        return out
    plo, phi = min(future), max(future)
    if phi - plo < _PEAK_MIN_SPREAD:          # ~flat horizon: nothing to arbitrage
        return out
    thr = plo + _PEAK_RANGE_FRACTION * (phi - plo)

    # Elevated-price mask, with short interior dips bridged so a single slot dipping just under the
    # threshold does not split one coast into two (which would read as 19.5→20.5→19.5 on the chart).
    peak = [p >= thr for p in prices]
    i = cur + 1
    while i < n:
        if not peak[i] and peak[i - 1]:       # a gap opens right after an elevated slot
            g0 = i
            while i < n and not peak[i]:
                i += 1
            if i < n and (i - g0) <= _PEAK_BRIDGE_SLOTS:   # short gap, elevated again on the far side
                for k in range(g0, i):
                    peak[k] = True
        else:
            i += 1

    # Collect the pre-charge/setback edits first; apply setbacks last so that, where a later peak's
    # pre-charge would overlap an earlier peak's coast, coasting wins (never heat through a peak).
    raises: dict[int, float] = {}
    setbacks: dict[int, float] = {}
    i = cur
    while i < n:
        if not peak[i]:
            i += 1
            continue
        a = i
        while i < n and peak[i]:
            i += 1
        b = i                                 # elevated-price run [a, b)
        floor_entry = max(comfort_floor[a:b])
        # Head start needed to coast through the run with the pump off while staying above the
        # binding comfort floor: the passive temperature drop over the run's length. A long expensive
        # run that overlaps a comfort window (e.g. the evening, home 17:00–23:00 at the price peak)
        # needs a real buffer above the floor so the house can coast down through it; a short bump
        # (a 2 h morning window) needs almost none, so it just meets the floor without over-warming.
        coast_loss = 0.0
        for j in range(a, b):
            coast_loss += max(0.0, house.loss(floor_entry, j) / house.cap)
        entry = temps[a] if a < len(temps) and temps[a] is not None else floor_entry
        # Enter at the binding floor plus that head start — or higher if the LP itself wanted more.
        desired = min(max_setpoint, max(entry, floor_entry + coast_loss))
        # Command *up* to the next step: a deadband pump only starts ~0.2 °C below its setpoint, so a
        # pre-charge to 20.66 commanded as round(20.66) = 20.5 with the room at 20.47 never runs — the
        # heat then lands in the peak instead. (Within _PRECHARGE_SKIP_TOL_C of a step counts as it.)
        target = min(max_setpoint,
                     math.ceil((desired - _PRECHARGE_SKIP_TOL_C) / resolution - 1e-9) * resolution)
        t_now = temps[cur] if cur < len(temps) and temps[cur] is not None else floor_entry
        # Skip the pre-charge when the house will coast into the run at the temperature it needs
        # anyway. When the LP plans no heat, ``temps[a]`` is just the passive coast from a warm
        # room; rounding that up a step (20.3 → 20.5) would otherwise command a pre-heat the LP never
        # planned, in the slots right before the peak — often already pricey.
        if _passive_temp(t_now, cur, a, house) < desired - _PRECHARGE_SKIP_TOL_C:
            # Pre-charge the non-peak slots before the run, starting just-in-time for the slow house,
            # only where it lifts the command above the floor that already applies there (a genuine
            # pre-heat into otherwise-idle slots). Gate on the *peak mask* rather than a razor-thin
            # "cheaper than the run's minimum price": when the pre-run slots are nearly flat and
            # straddle that minimum, a per-slot price test cherry-picks every other slot and paints a
            # 21↔floor sawtooth. The mask gives one contiguous pre-charge block that cleanly stops at
            # any genuinely elevated slot (a preceding peak), which already has its own setback.
            # ``temps[cur]`` is the measured room now.
            # Time the start from the real need (``desired``), not the rounded-up command, so the
            # higher command does not also start the pre-charge earlier than necessary.
            lo = _latest_precharge_start(desired, a, cur, t_now, house, _PEAK_PRECHARGE_MAX_LEAD_SLOTS)
            for j in range(lo, a):
                local_floor = math.ceil(comfort_floor[j] / resolution - 1e-9) * resolution
                if not peak[j] and target > local_floor + 1e-9:
                    raises[j] = max(raises.get(j, out[j]), target)
        # Setback to the comfort floor through the peak so the pump sheds load and coasts — but only
        # when the house can actually coast through it. On a cold day the pump has no headroom to
        # pre-charge, so a setback through a long elevated run (e.g. an all-day-expensive weekday:
        # 19.5 away, then the 20.5 home floor at 17:00) just lets the room sag all afternoon and
        # forces a flat-out catch-up *in* the evening peak that still misses the floor. There the
        # LP's own commands (which heat in the run's cheapest slots to protect the floor) stand.
        if _coast_holds_floor(t_now, cur, a, b, raises, out, comfort_floor, resolution, house):
            for j in range(a, b):
                floor_cmd = math.ceil(comfort_floor[j] / resolution - 1e-9) * resolution
                setbacks[j] = min(setbacks.get(j, out[j]), floor_cmd)
    for j, v in raises.items():
        out[j] = max(out[j], v)
    for j, v in setbacks.items():             # coast wins over any overlapping pre-charge
        out[j] = min(out[j], v)
    return out


def plan_thermal_setpoints(
    prices: list[float],
    slot_minutes: int,
    horizon_start: datetime,
    current_temp: float | None,
    outside_temp: list[float],
    comfort_floor: list[float],
    max_setpoint: float,
    ua_kw_per_c: float,
    heat_capacity_kwh_per_c: float,
    max_heat_kw: float,
    predicted_solar: list[dict] | None = None,
    predicted_power_usage: list[dict] | None = None,
    free_gain_kw: float = 0.0,
    max_heat_slope_kw_per_c: float = 0.0,
    cop_ref: float = 3.5,
    cop_slope: float = 0.08,
    tout_ref: float = 7.0,
    cop_min: float = 1.8,
    cop_max: float = 5.0,
    preheat_penalty_per_c: float = 0.0,
    smoothing_weight: float = 0.1,
    peak_coast_enabled: bool = True,
    setpoint_resolution: float = 0.5,
    previous_setpoint: float | None = None,
    export_prices: list[float] | None = None,
    export_block_threshold: float = 0.0,
    terminal_value_price: float | None = None,
    device_name: str = "wp",
) -> dict:
    """Optimize a heat-pump setpoint trajectory over the whole horizon with a single LP.

    Args:
        prices: import price per slot (EUR/kWh), one entry per horizon slot.
        slot_minutes: slot length in minutes.
        horizon_start: datetime of slot 0 (naive local time, as elsewhere in the codebase).
        current_temp: measured room temperature now (°C); ``None`` falls back to the first slot's
            comfort floor. This is the thermal "state of charge" the future is solved from.
        outside_temp: forecast outside temperature per slot (°C). Short series are padded with the
            last value; this must be at least length 1.
        comfort_floor: minimum acceptable room temperature per slot (°C), already expanded from the
            occupancy windows by the caller.
        max_setpoint: hard upper bound on the commanded setpoint (°C) — the pre-heat ceiling.
        ua_kw_per_c: heat-loss coefficient (kW_th/°C).
        heat_capacity_kwh_per_c: effective slab heat capacity (kWh_th/°C).
        max_heat_kw: heat the pump can deliver (kW_th) — at 0 °C outside when
            ``max_heat_slope_kw_per_c`` is non-zero, otherwise at any temperature. Caps how fast it
            pre-charges.
        predicted_solar, predicted_power_usage: per-slot kWh prediction dicts; their difference is
            the PV surplus available to cover heating at ~zero marginal cost.
        free_gain_kw: free heat gains (kW_th) from occupants, appliances, sun and ventilation heat
            recovery — offsets the passive loss. 0 reproduces the pre-2026-12 model.
        max_heat_slope_kw_per_c: change in deliverable heat per °C of outside temperature (kW_th/°C,
            normally negative: the heat curve runs a hotter flow when it is colder). 0 = constant.
        cop_ref, cop_slope, tout_ref, cop_min, cop_max: parameters of the outside-temperature COP
            model (see ``_cop_per_slot``).
        preheat_penalty_per_c: extra cost (EUR per °C above the comfort floor, per slot) charged for
            carrying the slab hotter than needed — a linear stand-in for the COP loss of a higher
            flow temperature. 0 disables it.
        smoothing_weight: L1 penalty (EUR per kWh of slot-to-slot heat-rate change) that suppresses
            bang-bang on/off cycling of the heat pump in flat-price windows. Higher = steadier
            operation and only coasts on larger price gaps; 0 disables it.
        peak_coast_enabled: when True, reshape the commands around price peaks (see
            ``_shape_peak_coast``) so a real deadband pump pre-heats before a profitable peak and
            coasts through it, rather than cycling at the comfort floor during the peak. Only fires
            where the LP's own chosen buffer is worth a discrete setpoint step, so it never heats on
            a peak too modest to pay for it.
        setpoint_resolution: rounding step for the commanded setpoint (°C), e.g. 0.5.
        previous_setpoint: the setpoint currently commanded for the slot in progress (°C), used to
            seed the anti-chatter hysteresis so the live command does not flip between re-solves.
        export_prices: revenue per exported kWh (EUR/kWh). Defaults to ``prices`` (dynamic
            injection ≈ day-ahead), clamped to 0 where below ``export_block_threshold``.
        export_block_threshold: price below which grid export is blocked.
        terminal_value_price: value credited per kWh of heat stored in the slab above the final
            comfort floor at the horizon end, so the plan does not dump heat in the last slots.
            Defaults to ``25th-percentile price / cop_ref`` — roughly the electrical cost to refill.
        device_name: for logging.

    Returns:
        dict with:
            setpoints: list of commanded setpoints per slot (°C), full horizon length; the entries
                before "now" are the applicable comfort floor (they are already in the past and are
                not scheduled, but keep the array aligned to slot indices).
            temps: predicted room-temperature trajectory per slot boundary (°C), length n+1, for UI.
            feasible: whether the LP solved to optimality.
            economics: summary numbers for logging / display.
    """
    n = len(prices)
    if n == 0:
        return {'setpoints': [], 'temps': [], 'feasible': False, 'economics': {}}

    slot_hours = slot_minutes / 60.0

    # Normalise per-slot input series to length n (pad outside temp / floor with their last value).
    def _pad(series, fallback):
        s = list(series or [])
        if not s:
            s = [fallback]
        if len(s) < n:
            s = s + [s[-1]] * (n - len(s))
        return s[:n]

    outside_temp = _pad(outside_temp, 10.0)
    comfort_floor = _pad(comfort_floor, min_floor := min(comfort_floor) if comfort_floor else 19.0)

    cop = _cop_per_slot(outside_temp, cop_ref, cop_slope, tout_ref, cop_min, cop_max)

    # Export revenue per slot: dynamic day-ahead by default, zeroed where export is blocked.
    if export_prices is None:
        export_prices = list(prices)
    export_prices = _pad([p if p > export_block_threshold else 0.0 for p in export_prices], 0.0)

    # Terminal value of heat left in the slab (anti-myopia; mirrors the battery LP). Clamped at 0
    # so a negative lower-quartile price (which happens on high-renewable days) can never flip the
    # terminal term into a penalty that would make the plan dump heat at the horizon end.
    if terminal_value_price is None:
        ordered = sorted(prices)
        p25 = ordered[max(0, int(0.25 * (len(ordered) - 1)))]
        terminal_value_price = max(0.0, p25) / cop_ref if cop_ref else max(0.0, p25)

    solar = _build_slot_series(predicted_solar, horizon_start, slot_minutes, n)
    usage = _build_slot_series(predicted_power_usage, horizon_start, slot_minutes, n)
    surplus = [max(0.0, solar[i] - usage[i]) for i in range(n)]

    # Solve from the current slot forward; the past is already executed and reflected in current_temp.
    now = datetime.now().replace(tzinfo=None)
    cur = max(0, int((now - horizon_start).total_seconds() / 60 / slot_minutes))

    def i2t(i):
        tot = i * slot_minutes
        return f"{tot // 60:02d}:{tot % 60:02d}"

    # Setpoints before "now" are not actionable; fill them with the comfort floor for alignment.
    setpoints = [round(comfort_floor[i] / setpoint_resolution) * setpoint_resolution for i in range(n)]

    if cur >= n:
        return {'setpoints': setpoints, 'temps': [], 'feasible': True,
                'economics': {'note': 'horizon elapsed'}}

    t0 = current_temp if current_temp is not None else comfort_floor[cur]

    # Max heat per slot (kWh): the pump's weather-dependent capacity.
    e_slot = [max(0.0, max_heat_kw + max_heat_slope_kw_per_c * outside_temp[i]) * slot_hours
              for i in range(n)]
    C = heat_capacity_kwh_per_c
    UA = ua_kw_per_c
    G = free_gain_kw
    house = _House(UA, C, G, e_slot, outside_temp, slot_hours)

    model = pulp.LpProblem(f"{device_name}_thermal", pulp.LpMinimize)
    F = range(cur, n)                 # slots whose heat we decide
    B = range(cur, n + 1)             # temperature boundaries cur..n

    # Boundary temperatures. The first is pinned to the measurement (which may sit above the
    # ceiling if the house is already warm). Both bounds are soft — a slack below the comfort floor
    # (``under``) and one above the ceiling (``over``) — so the LP is always feasible even when the
    # measurement starts outside the band and heating (q >= 0) cannot bring it back within one slot.
    T = {i: pulp.LpVariable(f"T_{i}", lowBound=0, upBound=max(max_setpoint, t0) + 5) for i in B}
    q = {i: pulp.LpVariable(f"q_{i}", lowBound=0, upBound=e_slot[i]) for i in F}
    under = {i: pulp.LpVariable(f"u_{i}", lowBound=0) for i in B}   # comfort shortfall below floor (°C)
    over = {i: pulp.LpVariable(f"o_{i}", lowBound=0) for i in B}    # excess above the ceiling (°C)
    e_grid = {i: pulp.LpVariable(f"eg_{i}", lowBound=0) for i in F}
    e_solar = {i: pulp.LpVariable(f"es_{i}", lowBound=0, upBound=max(surplus[i], 0.0)) for i in F}
    # Ramp magnitude |q[i] - q[i-1]| between consecutive future slots, for the L1 smoothing penalty
    # that stops the LP from bang-bang cycling the heat on/off in flat-price windows.
    ramp = {i: pulp.LpVariable(f"rp_{i}", lowBound=0) for i in range(cur + 1, n)}

    # Comfort floor at a temperature boundary i (cur..n); the terminal boundary reuses the last
    # slot's floor since ``comfort_floor`` is indexed per slot (0..n-1).
    def cf(i):
        return comfort_floor[min(i, n - 1)]

    model += T[cur] == t0
    for i in F:
        # RC energy balance over the slot (heat in, passive loss out, free gains in).
        model += C * (T[i + 1] - T[i]) == q[i] - UA * (T[i] - outside_temp[i]) * slot_hours + G * slot_hours
        # Electricity drawn = heat / COP, split into grid and solar-covered parts.
        model += e_grid[i] + e_solar[i] == q[i] / cop[i]
    for i in B:
        model += T[i] + under[i] >= cf(i)               # soft comfort floor
        if i > cur:
            model += T[i] <= max_setpoint + over[i]     # soft pre-heat ceiling (future only)
    for i in range(cur + 1, n):
        model += ramp[i] >= q[i] - q[i - 1]             # ramp[i] >= |q[i] - q[i-1]|
        model += ramp[i] >= q[i - 1] - q[i]

    model += (
        pulp.lpSum(prices[i] * e_grid[i] + export_prices[i] * e_solar[i]
                   + preheat_penalty_per_c * (T[i] - comfort_floor[i]) for i in F)
        + pulp.lpSum(_COMFORT_SLACK_PENALTY * under[i] + _CEILING_SLACK_PENALTY * over[i] for i in B)
        # L1 smoothing: penalise changing the heat rate. A sustained setback only pays this at its
        # two edges, so genuine price-driven coasts survive, but high-frequency on/off cycling in a
        # flat-price window (which saves nothing) is suppressed in favour of steady operation.
        + smoothing_weight * pulp.lpSum(ramp[i] for i in range(cur + 1, n))
        - terminal_value_price * C * T[n]
    )

    model.solve(pulp.GLPK(msg=0))
    feasible = pulp.LpStatus[model.status] == 'Optimal'
    if not feasible:
        logger.warning(f"⚠️ {device_name}: thermal LP not optimal "
                       f"(status={pulp.LpStatus[model.status]}); holding comfort floor this cycle")
        return {'setpoints': setpoints, 'temps': [], 'feasible': False, 'economics': {}}

    # Extract the trajectory and command a setpoint per future slot.
    temps = [None] * cur + [round(pulp.value(T[i]) or 0.0, 3) for i in B]
    grid_elec = solar_elec = heat_kwh = import_cost = 0.0
    peak_coast_c = 0.0
    # Command *control intent*, not the next-slot temperature. A weather-compensated heat pump keeps
    # delivering heat unless it is given a genuine setback: if a coasting slot commands ~the current
    # room temperature (which is what round(T[i+1]) is during a slow coast), the pump just holds the
    # status quo and never sheds load — so on a slow house the planned coast never happens and it
    # heats straight through price peaks. Instead: when the LP delivers heat in a slot, command the
    # temperature it is heating toward; when it coasts (q≈0), command a real setback to the comfort
    # floor so the pump stops and the house drifts down as fast as it physically can.
    #
    # Hysteresis (0.375 °C deadband, seeded from the live command ``previous_setpoint``) still damps
    # rounding chatter when holding steady in one mode; mode switches are ≥ one resolution step and
    # cross the band, so they pass through.
    band = setpoint_resolution * 0.75
    running = previous_setpoint
    for i in F:
        heat_eps = e_slot[i] * 0.02                          # >2% of a full-rate slot counts as heating
        qi = pulp.value(q[i]) or 0.0
        eg = pulp.value(e_grid[i]) or 0.0
        es = pulp.value(e_solar[i]) or 0.0
        heat_kwh += qi
        grid_elec += eg
        solar_elec += es
        import_cost += prices[i] * eg
        floor_q = math.ceil(comfort_floor[i] / setpoint_resolution - 1e-9) * setpoint_resolution
        if qi > heat_eps:
            # Heating: command the temperature it is heating toward (clamped, rounded, ≥ floor).
            tgt = min(max_setpoint, max(comfort_floor[i], pulp.value(T[i + 1]) or comfort_floor[i]))
            target_sp = min(max_setpoint, max(round(tgt / setpoint_resolution) * setpoint_resolution, floor_q))
        else:
            # Coasting: command the comfort floor so the pump sheds load and the house drifts down.
            target_sp = floor_q
        if running is not None and abs(target_sp - running) < band and floor_q <= running <= max_setpoint:
            sp = running                                    # within the deadband — hold steady
        else:
            sp = target_sp
        setpoints[i] = sp
        running = sp
        # Diagnostics: temperature given up by coasting (not heating) during an expensive slot.
        if prices[i] >= 0.40 and qi <= _EPS_KWH:
            drop = (pulp.value(T[i]) or 0.0) - (pulp.value(T[i + 1]) or 0.0)
            if drop > 0:
                peak_coast_c += drop

    # Reshape the commands so a real deadband pump pre-heats before profitable peaks and coasts
    # through them (see _shape_peak_coast). Keyed off the LP's own temperature trajectory, so it
    # only pre-charges where the LP judged a buffer worth carrying.
    if peak_coast_enabled and cur < n:
        setpoints = _shape_peak_coast(
            setpoints, temps, prices, comfort_floor, cur, n,
            resolution=setpoint_resolution, max_setpoint=max_setpoint, house=house,
        )
        # Keep the command truthful: never ask for a temperature the slow house physically cannot
        # reach by that slot (all-day peaks can push the raw target well above what a few hours of
        # heating delivers). Behaviour is unchanged — the pump still heats flat out below the cap.
        setpoints = _cap_to_reachable(setpoints, t0, cur, n, comfort_floor, house, setpoint_resolution)
        # Re-predict the room-temperature trajectory from the *commands we will actually send*, not
        # the LP's internal continuous optimum. Rounding and the peak-coast reshaping move the real
        # commands off that optimum, so the raw LP trajectory would draw a predicted temperature the
        # setpoint never asks for (e.g. a line rising to 21 °C while the command holds 20.5). This
        # simulates the same deadband "heat toward the setpoint, else coast" response the house has,
        # so the predicted line always matches the commanded setpoint.
        temps = _simulate_commanded_temps(setpoints, t0, cur, n, house)

    comfort_shortfall = max((pulp.value(under[i]) or 0.0) for i in B) if n >= cur else 0.0
    end_temp = pulp.value(T[n]) or 0.0
    economics = {
        'heat_delivered_kwh': round(heat_kwh, 3),
        'grid_elec_kwh': round(grid_elec, 3),
        'solar_elec_kwh': round(solar_elec, 3),
        'import_cost_eur': round(import_cost, 3),
        'avg_import_price': round(import_cost / grid_elec, 4) if grid_elec > _EPS_KWH else None,
        'end_temp_c': round(end_temp, 2),
        'min_setpoint_c': round(min(setpoints[cur:]), 2) if cur < n else None,
        'max_setpoint_c': round(max(setpoints[cur:]), 2) if cur < n else None,
        'peak_coast_c': round(peak_coast_c, 2),
        'comfort_shortfall_c': round(comfort_shortfall, 3),
        'terminal_value_price': round(terminal_value_price, 4),
    }
    logger.info(
        f"🔥 {device_name}: thermal LP plan — deliver {heat_kwh:.1f} kWh heat "
        f"({grid_elec:.1f} kWh grid @ {economics['avg_import_price']}, {solar_elec:.1f} kWh solar), "
        f"setpoint {economics['min_setpoint_c']}–{economics['max_setpoint_c']} °C, "
        f"coast through peaks {peak_coast_c:.2f} °C, end {end_temp:.1f} °C"
        + (f", ⚠️ comfort short by {comfort_shortfall:.2f} °C" if comfort_shortfall > 0.05 else "")
    )
    return {'setpoints': setpoints, 'temps': temps, 'feasible': True, 'economics': economics}


def build_comfort_floor(horizon_start: datetime, n_slots: int, slot_minutes: int,
                        windows: list[dict] | None, default_min_temp: float) -> list[float]:
    """Expand occupancy windows into a per-slot comfort-floor array.

    Each window is ``{'start': 'HH:MM', 'end': 'HH:MM', 'min_temp': float, 'days': [..]}`` where
    ``days`` is an optional list of weekday names (``mon``..``sun``; omitted / empty = every day).
    A window may wrap past midnight (``end`` ≤ ``start``, e.g. sleep 23:00–06:30). Slots matched by
    several windows take the **highest** ``min_temp``; unmatched slots get ``default_min_temp``.
    """
    days_map = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6}
    floor = [default_min_temp] * n_slots
    for w in (windows or []):
        try:
            sh, sm = map(int, str(w['start']).split(':'))
            eh, em = map(int, str(w['end']).split(':'))
        except Exception:
            logger.warning(f"⚠️ thermal: skipping comfort window with bad time: {w}")
            continue
        start_min = sh * 60 + sm
        end_min = eh * 60 + em
        want_days = {days_map[d.lower()[:3]] for d in (w.get('days') or []) if d.lower()[:3] in days_map}
        mt = float(w.get('min_temp', default_min_temp))
        for i in range(n_slots):
            slot_dt = horizon_start + timedelta(minutes=i * slot_minutes)
            minute_of_day = slot_dt.hour * 60 + slot_dt.minute
            if start_min < end_min:
                in_win = start_min <= minute_of_day < end_min
                day_ref = slot_dt
            elif minute_of_day >= start_min:
                in_win = True            # evening part of a window that wraps past midnight
                day_ref = slot_dt
            elif minute_of_day < end_min:
                in_win = True            # morning tail — belongs to the day the window *started*
                day_ref = slot_dt - timedelta(days=1)
            else:
                in_win = False
                day_ref = slot_dt
            # ``days`` names the weekday the window starts on, so a "Fri 23:00–06:30" window raises
            # Friday night into Saturday morning (not the tail of Thursday night).
            if in_win and (not want_days or day_ref.weekday() in want_days):
                floor[i] = max(floor[i], mt)
    return floor
