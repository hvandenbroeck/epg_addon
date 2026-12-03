#!/usr/bin/env python3
"""Assess the heat-pump thermal pre-heating feature against real operation data.

Run this from the Advanced SSH add-on shell (it uses ``$SUPERVISOR_TOKEN`` to read Home Assistant
history and the EPG add-on's web UI on port 8099 for the current plan). It pulls the relevant
ebusd sensors, the committed plan and the predicted/measured temperature series, and prints a
Markdown-ready review block: comfort, setpoint chatter, *actual compressor runs* (when the heat pump
really ran, for space heating vs hot water, at what price), and prediction accuracy.

Judge the logic on the runs, not on the commanded setpoint alone: the Vaillant fires in fixed ~7 kW
bursts (25-min quanta, ~50 min pauses) whenever the room drops below its own hysteresis, so a slot
commanded above the room may get no heat and the heat may land in a different slot than planned.

    python3 scripts/assess_preheat.py [hours_back]     # default 30

Workflow for a periodic review:
  1. Run it, read the printed block.
  2. Append the block (plus your findings and any changes made) to
     documentation/preheat_review_log.md.
  3. Implement improvements; note them under "Changes made" so the next review can attribute.

It makes no changes to Home Assistant or the add-on — read-only.
"""
import os
import sys
import json
import bisect
import urllib.request
import urllib.parse
import datetime as dt

# ebusd entities for the zone-2 heat pump (match the default wp device in src/devices_config.py).
ROOM = 'sensor.ebusd_700_z2roomtemp'
SETPOINT = 'sensor.ebusd_700_z2quickvetotemp'
SFMODE = 'sensor.ebusd_700_z2sfmode'
FLOW = 'sensor.ebusd_700_hc2flowtemp'
OUTSIDE = 'sensor.ebusd_700_displayedoutsidetemp'
ENERGY = 'sensor.ebusd_700_prenergysumhc'
# Actual compressor operation (updates within seconds of a change — this is the run signal).
CONSUMED = 'sensor.ebusd_hmu_currentconsumedpower_2'   # electrical input, kW
YIELD = 'sensor.ebusd_hmu_currentyieldpower_2'         # heat output, kW
TARGET_FLOW = 'sensor.ebusd_hmu_targetflowtemp'        # >= HWC_FLOW_MIN during a run => hot-water run
PRICE = 'sensor.nordpool'                              # day-ahead €/kWh (planner price + VAT; same shape)
HWC_FLOW_MIN = 45.0
ENTITIES = [ROOM, SETPOINT, SFMODE, FLOW, OUTSIDE, ENERGY, CONSUMED, YIELD, TARGET_FLOW, PRICE]

# Balanced comfort config (keep in step with the wp device's preheat_comfort_windows).
COMFORT_DEFAULT = 19.5
COMFORT_WINDOWS = [
    ('23:00', '06:30', 19.5, None),            # asleep
    ('06:30', '08:30', 20.5, None),            # home morning
    ('17:00', '23:00', 20.5, None),            # home evening
    ('08:30', '17:00', 20.5, {5, 6}),          # home weekends (sat/sun)
]
LOCAL_OFFSET_H = 1  # CET; informational only (history is converted via astimezone equivalent below)


def _ha_history(entity, start_utc, end_utc, token):
    q = urllib.parse.urlencode({'filter_entity_id': entity, 'end_time': end_utc, 'minimal_response': ''})
    url = f'http://supervisor/core/api/history/period/{start_utc}?{q}'
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    data = json.loads(urllib.request.urlopen(req, timeout=120).read())
    pts = []
    if data:
        for x in data[0]:
            s = x['state']
            if s in ('unknown', 'unavailable', None):
                continue
            t = dt.datetime.fromisoformat(x['last_changed'].replace('Z', '+00:00')).astimezone().replace(tzinfo=None)
            try:
                pts.append((t, float(s)))
            except (ValueError, TypeError):
                pts.append((t, s))
    return pts


def _value_at(series, t, default=None):
    """Value of a step series at time ``t`` (last change at or before ``t``)."""
    i = bisect.bisect_right([p[0] for p in series], t) - 1
    return series[i][1] if i >= 0 else default


def _num(v):
    return v if isinstance(v, float) else 0.0


def _integrate(series, a, b):
    """Integral of a numeric step series over [a, b], in value·hours (non-numeric counts as 0)."""
    total, t, v = 0.0, a, _num(_value_at(series, a, 0.0))
    for ts, x in series:
        if ts <= a:
            continue
        if ts >= b:
            break
        total += v * (ts - t).total_seconds() / 3600
        t, v = ts, _num(x)
    return total + v * (b - t).total_seconds() / 3600


def _compressor_runs(consumed, target_flow, end):
    """Maximal intervals with electrical input > 0, labelled 'HC' (space heating) or 'HWC' (hot water)."""
    runs, start = [], None
    for t, v in consumed:
        on = _num(v) > 0
        if on and start is None:
            start = t
        elif not on and start is not None:
            runs.append((start, t))
            start = None
    if start is not None:
        runs.append((start, end))
    out = []
    for a, b in runs:
        flows = [_num(v) for t, v in target_flow if a - dt.timedelta(minutes=10) <= t <= b]
        flows.append(_num(_value_at(target_flow, a, 0.0)))
        out.append((a, b, 'HWC' if max(flows) >= HWC_FLOW_MIN else 'HC'))
    return out


def _run_report(hist, start, end):
    """Markdown lines describing when the compressor actually ran and what it cost."""
    cons, yld, price = hist[CONSUMED], hist[YIELD], hist[PRICE]
    if not cons:
        return ['- **Compressor runs:** no `currentconsumedpower` data in the window']
    runs = _compressor_runs(cons, hist[TARGET_FLOW], end)

    # Per-local-day price quartile thresholds, to say *where in the day's price range* the energy went.
    # Sample every 15 min (HA only records a *change*, so equal consecutive prices would be dropped).
    day_prices, t = {}, start.replace(minute=start.minute - start.minute % 15, second=0, microsecond=0)
    while t < end:
        v = _value_at(price, t)
        if isinstance(v, float):
            day_prices.setdefault(t.date(), []).append(v)
        t += dt.timedelta(minutes=15)
    quart = {d: sorted(v)[len(v) // 4::len(v) // 4][:3] for d, v in day_prices.items() if len(v) >= 8}

    lines, per_day, rows = [], {}, []
    tot = {k: {'n': 0, 'h': 0.0, 'el': 0.0, 'th': 0.0, 'cost': 0.0, 'q': [0.0] * 4} for k in ('HC', 'HWC')}
    for a, b, kind in runs:
        el, th = _integrate(cons, a, b), _integrate(yld, a, b)
        x = tot[kind]
        x['n'] += 1
        x['h'] += (b - a).total_seconds() / 3600
        x['el'] += el
        x['th'] += th
        # Walk the run in <=15-min pieces so energy is priced (and quartiled) where it was drawn.
        t = a
        while t < b:
            u = min(b, t + dt.timedelta(minutes=15))
            e = _integrate(cons, t, u)
            p = _value_at(price, t)
            if isinstance(p, float):
                x['cost'] += e * p
                th_q = quart.get(t.date())
                if th_q:
                    x['q'][sum(p >= q for q in th_q)] += e
                d = per_day.setdefault(t.date(), {'HC': [0.0, 0.0, 0.0], 'HWC': [0.0, 0.0, 0.0]})
                d[kind][0] += (u - t).total_seconds() / 3600
                d[kind][1] += e
                d[kind][2] += e * p
            t = u
        rows.append((a, b, kind, el, th, _value_at(price, a), _value_at(hist[SETPOINT], a, '-'),
                     _value_at(hist[ROOM], a, '-'), _value_at(hist[OUTSIDE], a, '-')))

    avg_price = _integrate(price, start, end) / ((end - start).total_seconds() / 3600)
    for kind, label in (('HC', 'space heating'), ('HWC', 'hot water')):
        x = tot[kind]
        if not x['n']:
            lines.append(f'- **Compressor — {label}:** no runs')
            continue
        paid = x['cost'] / x['el'] if x['el'] else 0.0
        qs = sum(x['q']) or 1.0
        lines.append(
            f'- **Compressor — {label}:** {x["n"]} runs, {x["h"]:.1f} h, {x["el"]:.1f} kWh_el → '
            f'{x["th"]:.1f} kWh_th (COP {x["th"] / x["el"] if x["el"] else 0:.1f}); paid **{paid:.3f} €/kWh** vs '
            f'window time-average {avg_price:.3f} ({(paid / avg_price - 1) * 100:+.0f} %); kWh_el by daily price '
            f'quartile cheap→dear: ' + ' / '.join(f'{100 * q / qs:.0f}%' for q in x['q']))

    if len(per_day) > 1:
        lines.append('')
        lines.append('| day | HC h | HC kWh_el | HC €/kWh | HWC kWh_el | HWC €/kWh | day avg €/kWh | day p25 |')
        lines.append('|---|---|---|---|---|---|---|---|')
        for d in sorted(per_day):
            hc, hw = per_day[d]['HC'], per_day[d]['HWC']
            ps = sorted(day_prices.get(d, [0.0]))
            lines.append(f'| {d:%a %m-%d} | {hc[0]:.1f} | {hc[1]:.2f} | {hc[2] / hc[1] if hc[1] else 0:.3f} | '
                         f'{hw[1]:.2f} | {hw[2] / hw[1] if hw[1] else 0:.3f} | {sum(ps) / len(ps):.3f} | '
                         f'{ps[len(ps) // 4]:.3f} |')

    recent = rows[-15:]
    if recent:
        lines.append('')
        lines.append(f'Last {len(recent)} runs (local time; setpoint/room/outside at run start):')
        lines.append('')
        lines.append('| start | end | min | type | kWh_el | kWh_th | €/kWh | setpoint | room | outside |')
        lines.append('|---|---|---|---|---|---|---|---|---|---|')
        for a, b, kind, el, th, p, sp, rm, out in recent:
            fmt = lambda v, f: format(v, f) if isinstance(v, float) else str(v)
            lines.append(f'| {a:%a %H:%M} | {b:%H:%M} | {(b - a).total_seconds() / 60:.0f} | {kind} | {el:.2f} | '
                         f'{th:.2f} | {fmt(p, ".3f")} | {fmt(sp, ".1f")} | {fmt(rm, ".2f")} | {fmt(out, ".1f")} |')
    return lines


def _comfort_floor(when):
    mod = when.hour * 60 + when.minute
    floor = COMFORT_DEFAULT
    for start, end, mt, days in COMFORT_WINDOWS:
        sh, sm = map(int, start.split(':')); eh, em = map(int, end.split(':'))
        s = sh * 60 + sm; e = eh * 60 + em
        if start < end:
            inw, ref = s <= mod < e, when
        elif mod >= s:
            inw, ref = True, when
        elif mod < e:
            inw, ref = True, when - dt.timedelta(days=1)
        else:
            inw, ref = False, when
        if inw and (days is None or ref.weekday() in days):
            floor = max(floor, mt)
    return floor


def main():
    token = os.environ.get('SUPERVISOR_TOKEN')
    if not token:
        print('SUPERVISOR_TOKEN not set — run from the SSH add-on shell.'); sys.exit(1)
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
    now = dt.datetime.now(dt.timezone.utc)
    start_utc = (now - dt.timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
    end_utc = now.strftime('%Y-%m-%dT%H:%M:%SZ')

    hist = {e: _ha_history(e, start_utc, end_utc, token) for e in ENTITIES}

    # Current plan + predicted/measured temp from the add-on.
    plan = {}
    try:
        with urllib.request.urlopen('http://local-epg-addon:8099/download/db.json', timeout=20) as r:
            db = json.loads(r.read())['_default']
        plan['schedule'] = next(v for v in db.values() if isinstance(v, dict) and v.get('id') == 'schedule')
        plan['pred'] = next(v for v in db.values() if isinstance(v, dict) and v.get('id') == 'predictions')
    except Exception as e:
        print(f'(could not read add-on db.json: {e})')

    room = hist[ROOM]
    sp = hist[SETPOINT]
    rv = [v for _, v in room]
    out = [v for _, v in hist[OUTSIDE]]
    flow = [v for _, v in hist[FLOW]]

    print(f'\n## Review {dt.datetime.now().strftime("%Y-%m-%d %H:%M")}  (last {hours:.0f} h)\n')
    print(f'- Data window: {start_utc} → {end_utc} (UTC); samples: room {len(room)}, setpoint {len(sp)}, flow {len(flow)}')

    # Comfort
    if rv:
        breaches = [(t, v, _comfort_floor(t)) for t, v in room if v < _comfort_floor(t) - 0.01]
        print(f'- **Comfort:** room {min(rv):.2f}–{max(rv):.2f} °C (mean {sum(rv)/len(rv):.2f}); '
              f'floor breaches: {len(breaches)}'
              + (f' — e.g. {breaches[0][1]:.2f} < {breaches[0][2]:.1f} at {breaches[0][0]:%a %H:%M}' if breaches else ' (comfort held)'))

    # Setpoint chatter
    if len(sp) > 1:
        span_h = (sp[-1][0] - sp[0][0]).total_seconds() / 3600 or 1
        changes = sum(1 for i in range(1, len(sp)) if sp[i][1] != sp[i - 1][1])
        reversals = sum(1 for i in range(2, len(sp)) if sp[i][1] == sp[i - 2][1] and sp[i][1] != sp[i - 1][1])
        distinct = sorted({v for _, v in sp})
        print(f'- **Setpoint:** {len(sp)} writes / {span_h:.1f} h = {len(sp)/span_h:.1f} per h; '
              f'{changes} value-changes, {reversals} reversals (A→B→A = chatter); '
              f'distinct values {distinct}')

    # sfmode
    modes = hist[SFMODE]
    if modes:
        print(f'- **Veto mode:** last = {modes[-1][1]!r} at {modes[-1][0]:%a %H:%M} '
              f'(veto means the add-on is in control)')

    # Load shift proxy: outside temp context + flow stats
    if out:
        print(f'- **Outside:** {min(out):.1f}–{max(out):.1f} °C (mean {sum(out)/len(out):.1f})')
    if flow:
        print(f'- **Flow temp:** {min(flow):.1f}–{max(flow):.1f} °C (mean {sum(flow)/len(flow):.1f}) '
              f'— >~18 means continuously circulating')

    # Actual compressor runs — the ground truth for "did it heat in the cheap hours?".
    win_start = dt.datetime.fromisoformat(start_utc.replace('Z', '+00:00')).astimezone().replace(tzinfo=None)
    win_end = dt.datetime.fromisoformat(end_utc.replace('Z', '+00:00')).astimezone().replace(tzinfo=None)
    for line in _run_report(hist, win_start, win_end):
        print(line)

    # Prediction accuracy: compare stored predicted vs measured where timestamps overlap.
    pred = plan.get('pred', {})
    tp = (pred.get('thermal_temp') or {}).get('wp', [])
    ta = (pred.get('thermal_temp_actual') or {}).get('wp', [])
    if tp and ta:
        pa = {p['timestamp']: p['temp'] for p in tp}
        errs = []
        for p in ta:
            # nearest predicted within 15 min
            at = dt.datetime.fromisoformat(p['timestamp'])
            best = None
            for ts, tv in pa.items():
                d = abs((dt.datetime.fromisoformat(ts) - at).total_seconds())
                if d <= 900 and (best is None or d < best[0]):
                    best = (d, tv)
            if best:
                errs.append(p['temp'] - best[1])
        if errs:
            rmse = (sum(e * e for e in errs) / len(errs)) ** 0.5
            bias = sum(errs) / len(errs)
            print(f'- **Prediction accuracy (this horizon so far):** {len(errs)} overlaps, '
                  f'RMSE {rmse:.2f} °C, bias {bias:+.2f} °C (measured − predicted)')
    elif ta:
        print(f'- **Measured-temp log:** {len(ta)} points stored this horizon '
              f'(predicted-vs-measured accrues as the horizon plays out)')

    # Simple RC sanity: observed max |dT/dt| of room (control authority).
    if len(room) >= 3:
        rates = []
        for i in range(1, len(room)):
            dh = (room[i][0] - room[i - 1][0]).total_seconds() / 3600
            if 0.2 < dh < 4:
                rates.append((room[i][1] - room[i - 1][1]) / dh)
        if rates:
            print(f'- **Room dynamics:** observed dT/dt range {min(rates):+.3f}…{max(rates):+.3f} °C/h '
                  f'(small magnitude ⇒ weak/slow control authority; informs thermal C / max_heat tuning)')

    print('\n_(Paste this block into documentation/preheat_review_log.md with your findings and changes.)_\n')


if __name__ == '__main__':
    main()
