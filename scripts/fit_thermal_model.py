#!/usr/bin/env python3
"""Fit the heat-pump planner's thermal model to the house from metered heat (read-only).

Run from the Advanced SSH add-on shell (uses ``$SUPERVISOR_TOKEN``; pure Python, no numpy):

    python3 scripts/fit_thermal_model.py [days_back]     # default 10 (the recorder's default retention)

It pulls the room/outside temperatures and the heat pump's *metered* heat output from Home Assistant
history and fits the single-node RC model the planner uses (src/optimization/thermal_preheat.py):

    C · dT/dt = q − UA · (T − Tout) + G          q = metered space-heating heat (kW_th)

by minimising the error of 24 h open-loop room-temperature predictions (started every 3 h from the
measured temperature, driven by the heat the pump actually delivered). It also measures the pump's
deliverable heat while heating is enabled vs outside temperature (→ ``thermal_max_heat_kw`` at 0 °C
and ``thermal_max_heat_slope_kw_per_c``) and the metered COP. Prints the device fields to set.

Fit on a window that includes cold days if you can — the cold end is where the planner most needs
to be right (it decides whether a pre-charge is physically possible). Hot-water runs are excluded.
"""
import os
import sys
import bisect
import datetime as dt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from assess_preheat import (_ha_history, ROOM, OUTSIDE, CONSUMED, YIELD, TARGET_FLOW,  # noqa: E402
                            HWC_FLOW_MIN)

HC_DISABLED = 'sensor.ebusd_hmu_setmode_disablehc'   # 0 = space heating enabled by the controller
DESIRED = 'sensor.ebusd_700_z2actualroomtempdesired'  # the controller's effective room setpoint
SLOT_H = 0.25
WIN = 96          # 24 h prediction windows (15-min slots)
STEP = 12         # start a window every 3 h


def _at(series, t, default=None):
    i = bisect.bisect_right([p[0] for p in series], t) - 1
    return series[i][1] if i >= 0 else default


def _num(v, default=0.0):
    return v if isinstance(v, float) else default


def build_slots(hist, start, end):
    """15-min grid: room, outside, HC heat (kWh_th), HC electricity (kWh_el), enabled fraction, HWC flag."""
    keys = {k: [p[0] for p in hist[k]] for k in hist}

    def at(k, t, default=None):
        i = bisect.bisect_right(keys[k], t) - 1
        return hist[k][i][1] if i >= 0 else default

    rows, t = [], start
    while t + dt.timedelta(minutes=15) <= end:
        q = e = en = 0.0
        hwc = False
        for m in range(15):
            u = t + dt.timedelta(minutes=m)
            flow = _num(at(TARGET_FLOW, u))
            if flow >= HWC_FLOW_MIN:
                hwc = True
                continue
            q += _num(at(YIELD, u)) / 60
            e += _num(at(CONSUMED, u)) / 60
            en += (_num(at(HC_DISABLED, u), 1.0) == 0.0) / 15
        mid = t + dt.timedelta(minutes=7)
        room, out, sp = at(ROOM, mid), at(OUTSIDE, mid), at(DESIRED, mid)
        if isinstance(room, float) and isinstance(out, float):
            rows.append({'t': t, 'room': room, 'out': out, 'q': q, 'e': e, 'en': en, 'hwc': hwc,
                         'sp': sp if isinstance(sp, float) else None})
        else:
            rows.append(None)
        t += dt.timedelta(minutes=15)
    return rows


def window_starts(rows):
    """Window starts whose 24 h ahead have complete data."""
    starts = []
    for i in range(0, len(rows) - WIN - 1, STEP):
        if all(rows[k] is not None for k in range(i, i + WIN + 1)):
            starts.append(i)
    return starts


def sim_error(params, rows, starts):
    ua, g, c = params
    if ua <= 0 or c <= 1:
        return 1e9
    sq, n = 0.0, 0
    for i0 in starts:
        t = rows[i0]['room']
        for k in range(WIN):
            r = rows[i0 + k]
            t += SLOT_H * (r['q'] / SLOT_H - ua * (t - r['out']) + g) / c
            d = t - rows[i0 + k + 1]['room']
            sq += d * d
            n += 1
    return sq / n if n else 1e9


def nelder_mead(f, x0, steps, iters=400, tol=1e-9):
    pts = [list(x0)] + [[x0[j] + (steps[j] if j == i else 0.0) for j in range(len(x0))] for i in range(len(x0))]
    vals = [f(p) for p in pts]
    for _ in range(iters):
        order = sorted(range(len(pts)), key=lambda i: vals[i])
        pts, vals = [pts[i] for i in order], [vals[i] for i in order]
        if abs(vals[-1] - vals[0]) < tol:
            break
        cen = [sum(p[j] for p in pts[:-1]) / (len(pts) - 1) for j in range(len(x0))]
        refl = [cen[j] + (cen[j] - pts[-1][j]) for j in range(len(x0))]
        fr = f(refl)
        if fr < vals[0]:
            exp = [cen[j] + 2 * (cen[j] - pts[-1][j]) for j in range(len(x0))]
            fe = f(exp)
            pts[-1], vals[-1] = (exp, fe) if fe < fr else (refl, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = refl, fr
        else:
            con = [cen[j] + 0.5 * (pts[-1][j] - cen[j]) for j in range(len(x0))]
            fc = f(con)
            if fc < vals[-1]:
                pts[-1], vals[-1] = con, fc
            else:
                for i in range(1, len(pts)):
                    pts[i] = [pts[0][j] + 0.5 * (pts[i][j] - pts[0][j]) for j in range(len(x0))]
                    vals[i] = f(pts[i])
    best = min(range(len(pts)), key=lambda i: vals[i])
    return pts[best], vals[best]


def linfit(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    return my - slope * mx, slope


def main():
    token = os.environ.get('SUPERVISOR_TOKEN')
    if not token:
        print('SUPERVISOR_TOKEN not set — run from the SSH add-on shell.')
        sys.exit(1)
    days = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    now = dt.datetime.now(dt.timezone.utc)
    s_utc = (now - dt.timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')
    e_utc = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    ents = [ROOM, OUTSIDE, CONSUMED, YIELD, TARGET_FLOW, HC_DISABLED, DESIRED]
    hist = {e: _ha_history(e, s_utc, e_utc, token) for e in ents}
    first = max(h[0][0] for h in hist.values() if h)
    start = first.replace(minute=first.minute - first.minute % 15, second=0, microsecond=0) + dt.timedelta(minutes=15)
    end = dt.datetime.now().replace(second=0, microsecond=0)
    rows = build_slots(hist, start, end)
    valid = [r for r in rows if r]
    starts = window_starts(rows)
    if len(starts) < 8:
        print(f'Not enough complete data ({len(valid)} slots, {len(starts)} windows).')
        sys.exit(1)

    # Initial guess from the daily energy balance: heat ≈ UA·(Tin − Tout) − G.
    by_day = {}
    for r in valid:
        d = by_day.setdefault(r['t'].date(), [0.0, 0.0, 0])
        d[0] += r['q']
        d[1] += r['room'] - r['out']
        d[2] += 1
    full = [(v[0] / 24, v[1] / v[2]) for v in by_day.values() if v[2] >= 90]
    g0, ua0 = (-linfit([x for _, x in full], [y for y, _ in full])[0], linfit([x for _, x in full], [y for y, _ in full])[1]) \
        if len(full) >= 3 else (0.5, 0.15)
    (ua, g, c), mse = nelder_mead(lambda p: sim_error(p, rows, starts),
                                  [max(0.05, ua0), max(0.0, g0), 40.0], [0.03, 0.3, 10.0])

    # Deliverable heat while heating is enabled and the room stays clearly below the setpoint (so the
    # pump is capacity-limited, not idling at a satisfied thermostat), contiguous ≥ 2 h, no hot water.
    pts, run = [], []
    for r in rows + [None]:
        if r and r['en'] >= 0.99 and not r['hwc'] and r['sp'] is not None and r['room'] < r['sp'] - 0.1:
            run.append(r)
            continue
        if len(run) >= 8:
            h = len(run) * SLOT_H
            pts.append((sum(x['out'] for x in run) / len(run), sum(x['q'] for x in run) / h, h))
        run = []
    cap0 = slope = None
    if len(pts) >= 3:   # hours-weighted (each period counted once per 15-min slot)
        xs = [p[0] for p in pts for _ in range(int(p[2] * 4))]
        ys = [p[1] for p in pts for _ in range(int(p[2] * 4))]
        cap0, slope = linfit(xs, ys)
    heat = sum(r['q'] for r in valid)
    elec = sum(r['e'] for r in valid)

    print(f'\nThermal model fit — {len(valid) / 96:.1f} days of data, {len(starts)} × 24 h prediction windows')
    print(f'  outside {min(r["out"] for r in valid):.1f}…{max(r["out"] for r in valid):.1f} °C, '
          f'space-heating heat {heat:.0f} kWh_th from {elec:.0f} kWh_el')
    print(f'  24 h-ahead room-temp RMSE with the fit: {mse ** 0.5:.3f} °C '
          f'(sensor resolution 0.0625 °C)')
    for label, p in (('shipped defaults (0.173 / 0.79 / 52)', (0.173, 0.79, 52.0)),
                     ('pre-2026-12 set (0.024 / 0 / 6)', (0.024, 0.0, 6.0))):
        print(f'  … for comparison, {label}: {sim_error(p, rows, starts) ** 0.5:.3f} °C')
    if pts:
        print(f'  enabled-heating periods used for capacity: {len(pts)} '
              f'({", ".join(f"{o:+.0f}°C→{q:.1f}kW" for o, q, _ in pts[:8])}{" …" if len(pts) > 8 else ""})')
    print('\nDevice fields:')
    print(f'  "thermal_heat_loss_kw_per_c": {ua:.3f},')
    print(f'  "thermal_free_gain_kw": {g:.2f},')
    print(f'  "thermal_heat_capacity_kwh_per_c": {c:.1f},')
    if cap0 is not None:
        print(f'  "thermal_max_heat_kw": {cap0:.2f},')
        print(f'  "thermal_max_heat_slope_kw_per_c": {slope:.3f},')
    if elec > 0:
        print(f'  "thermal_cop_ref": {heat / elec:.2f},          # metered seasonal COP (set thermal_cop_slope 0 unless it clearly varies)')
    print('\n(Sanity: τ = C/UA = %.0f h; balance point ≈ %.1f °C outside at 20.5 °C inside.)' % (c / ua, 20.5 - g / ua))


if __name__ == '__main__':
    main()
