"""Weekly device budgets. CC Switch costs are weights, never a subscription bill."""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
import json
import math
import os
import sqlite3
import time

WEEK = 7 * 86400
DRIFT = 900  # Codex reset estimates can vary by seconds between observations.


def setup(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS readings (
        aid TEXT, stamp INTEGER, reset INTEGER, used REAL, PRIMARY KEY(aid, stamp));
    CREATE TABLE IF NOT EXISTS reference (
        aid TEXT PRIMARY KEY, body TEXT, updated INTEGER);
    CREATE TABLE IF NOT EXISTS baseline (
        aid TEXT PRIMARY KEY, stamp INTEGER, reset INTEGER);
    """)


def normalize(db, aid, reset):
    row = db.execute("""SELECT reset FROM readings WHERE aid=? AND reset BETWEEN ? AND ?
                        ORDER BY stamp LIMIT 1""", (aid, reset-DRIFT, reset+DRIFT)).fetchone()
    return row[0] if row else reset


def costs(src, providers, start, end, detail=False):
    clause = ' OR '.join('(provider_id=? AND created_at>=?)' for _ in providers)
    fields = 'created_at, session_id, input_tokens, cache_read_tokens, output_tokens, total_cost_usd'
    if detail == 'weights':
        fields = 'created_at, CAST(total_cost_usd AS REAL)'
    if not detail:
        fields = """SUM(MAX(0,CAST(total_cost_usd AS REAL))),
                    SUM(CASE WHEN COALESCE(CAST(total_cost_usd AS REAL),0)<=0 THEN 1 ELSE 0 END)"""
    return src.execute(f"""SELECT {fields} FROM proxy_request_logs
        WHERE app_type='codex' AND data_source='proxy' AND created_at BETWEEN ? AND ?
        AND ({clause}) AND (input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens)>0""",
        [start,end]+[v for pair in providers for v in pair])


def summarize(points, entries):
    """Measure complete one-point intervals between two observed meter advances."""
    stamps, cumulative, gaps = [], [0.0], [0]
    for stamp, value in sorted(entries):
        valid = math.isfinite(value) and value > 0
        stamps.append(stamp)
        cumulative.append(cumulative[-1]+(value if valid else 0))
        gaps.append(gaps[-1]+int(not valid))
    cycles = defaultdict(list)
    for t, reset, used in sorted(points):
        if 0 < reset-t <= WEEK+DRIFT and 0 <= used <= 100:
            anchor = next((r for r in cycles if abs(reset-r)<=DRIFT), reset)
            cycles[anchor].append((t,used))
    units = []
    for samples in cycles.values():
        edge = None
        for (t0,p0),(t1,p1) in zip(samples,samples[1:]):
            if t1-t0 > 300 or p1 < p0 or p1-p0 > 1:
                edge = None
                continue
            if p1 == p0:
                continue
            right = bisect_right(stamps,t1)
            if p1-p0 != 1 or right == bisect_right(stamps,t0):
                edge = None  # No matching local activity at this transition.
                continue
            if edge is not None and right-edge >= 5 and gaps[right] == gaps[edge]:
                units.append(cumulative[right]-cumulative[edge])
            edge = right
    # Prefer recent local activity. An isolated jump or a mixed set of
    # inconsistent samples cannot establish a price for 1% of the plan.
    recent = units[-12:]
    center = median(recent) if recent else 0
    stable = [u for u in recent if u>0 and abs(u-center)<=center*0.20]
    ready = len(stable)>=3 and len(stable)*3>=len(recent)*2
    return dict(points=len(points), count=len(stable), excluded=len(recent)-len(stable),
                value=round(median(stable)*100,6) if ready else 0)


def history(entries, now, folder=None):
    """On demand only. Match session, counters and time before reading a weekly point."""
    folder = folder or Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex') / 'sessions'
    lookup = defaultdict(dict)
    for t,sid,i,c,o,_ in entries:
        if sid and o:
            name = sid.removeprefix('codex_')
            k = (i,c,o)
            lookup[name][k] = t if k not in lookup[name] else None
    points = {}
    deadline = time.monotonic()+10
    limited = False
    for day in range(8):
        sub = folder / datetime.fromtimestamp(now-86400*day).strftime('%Y/%m/%d')
        for file in sub.glob('rollout-*.jsonl'):
            matches = lookup.get(file.stem[-36:])
            if not matches or file.is_symlink():
                continue
            try:
                with file.open('rb') as stream:
                    for line in stream:
                        if time.monotonic() > deadline:
                            return list(points.values()), True
                        if b'"token_count"' not in line[:190] or len(line)>65536:
                            continue
                        try:
                            msg = json.loads(line)
                            p = msg['payload']
                            if msg.get('type')!='event_msg' or p.get('type')!='token_count':
                                continue
                            info = p['info']['last_token_usage']
                            stamp = matches.get((info['input_tokens'],info.get('cached_input_tokens',0),
                                                 info['output_tokens']))
                            if not stamp or abs(datetime.fromisoformat(msg['timestamp']).timestamp()-stamp)>10:
                                continue
                            rate = p['rate_limits']
                            if rate.get('limit_id') not in ('codex', None):
                                continue
                            for win in (rate.get('primary'),rate.get('secondary')):
                                if win and win.get('window_minutes')==10080:
                                    points[stamp] = stamp,int(win['resets_at']),float(win['used_percent'])
                        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                            continue
            except OSError:
                limited = True
    return list(points.values()), limited


def calibrate(db, src, aid, providers, now, scan, begin, plan):
    # Cache only for this account, plan and set of bindings. A fresh manual
    # baseline supersedes all older observations, even after the weekly reset.
    row = db.execute('SELECT body,updated FROM reference WHERE aid=?',(aid,)).fetchone()
    previous = json.loads(row[0]) if row else {}
    baseline = db.execute('SELECT stamp FROM baseline WHERE aid=?',(aid,)).fetchone()
    since = baseline[0] if baseline else 0
    if begin or (plan and previous.get('plan') and previous['plan'] != plan):
        since = now
        with db:
            db.execute('INSERT OR REPLACE INTO baseline VALUES(?,?,?)',(aid,since,0))
    start = max(now-2*WEEK,since,max(t for _,t in providers))
    limited = False
    if scan:
        records = list(costs(src, providers, max(start,now-WEEK), now, True))
        extra, limited = history(records, now)
        if not limited:
            with db:
                db.executemany('INSERT OR IGNORE INTO readings VALUES(?,?,?,?)',
                               [(aid,t,r,u) for t,r,u in extra if start<=t<=now and 0<r-t<=WEEK+DRIFT and 0<=u<=100])
    points = list(db.execute('SELECT stamp,reset,used FROM readings WHERE aid=? AND stamp BETWEEN ? AND ? ORDER BY stamp',
                             (aid,start,now)))
    if (not scan and not begin and previous.get('auto') and 0<=now-row[1]<300
            and previous.get('points')==len(points) and previous.get('started')==since):
        return previous
    entries = []
    if len(points)>=5:
        # Scan just the cost column. Session identifiers are needed only for a manual import.
        entries = [(t,float(v or 0)) for t,v in costs(src,providers,points[0][0],points[-1][0],'weights')]
    result = summarize(points,entries)
    result.update(auto=True, plan=plan or previous.get('plan',''), started=since, limited=limited)
    with db:
        db.execute('INSERT OR REPLACE INTO reference VALUES (?,?,?)',(aid,json.dumps(result),now))
    return result


def device_usage(amount, missing, reset, share, capacity, official):
    budget = capacity*share/100
    if not math.isfinite(amount) or amount<0:
        raise ValueError
    reason = ''
    if not share:
        reason = 'off'
    elif missing:
        reason = 'unpriced'
    elif not budget:
        reason = 'sampling'
    elif official is not None and (amount > capacity or amount*100/capacity > official+1):
        # Integer meter readings and refresh lag can account for a small gap.
        # Do not clamp, or replace the local fraction with the account reading.
        reason = 'conflict'
    return dict(reset=reset,amount=round(amount,3),missing=missing or 0,reason=reason,
                budget=None if reason else round(budget,3),
                accountPct=None if reason else amount*100/capacity,
                used=None if reason else amount*100/budget)


def attach(db, cc, data, monitor=False, scan=False, begin=False):
    now = data['at']
    with closing(sqlite3.connect((cc/'cc-switch.db').resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as src:
        for a in data['accounts']:
            providers = a.pop('_providers')
            aid, rule = a['id'], a['rule']
            showing = not monitor and aid==data['chosen']
            week = next((w for w in a.get('windows',[]) if w['mins']==10080),None)
            active = a['active'] and week and 0 < week['reset']-now <= WEEK+DRIFT
            if showing and begin and not active:
                raise ValueError
            if active:
                reset = normalize(db,aid,week['reset'])
                if reset<=now:
                    continue
                week['reset'] = reset
                with db:
                    db.execute('DELETE FROM readings WHERE stamp<?',(now-2*WEEK,))
                    db.execute('INSERT OR IGNORE INTO readings VALUES(?,?,?,?)',
                               (aid,a['quotaAt'],reset,week['used']))
            if not showing and not (active and (rule['share'] or rule['dayShare'])):
                continue
            ref = calibrate(db,src,aid,providers,now,showing and scan,showing and begin,a.get('plan',''))
            if showing:
                a['reference'] = ref
            if active:
                amount, missing = costs(src,providers,reset-WEEK,now).fetchone()
                a['device'] = device_usage(float(amount or 0),missing,reset,rule['share'],ref['value'],week['used'])
                if rule['dayShare']:
                    # Both caps use the full weekly capacity. A mid-day weekly reset
                    # must not erase spending since local midnight.
                    day = datetime.fromtimestamp(now).replace(hour=0,minute=0,second=0,microsecond=0)
                    start, end = int(day.timestamp()), int((day+timedelta(days=1)).timestamp())
                    amount, missing = costs(src,providers,start,now).fetchone()
                    official = week['used'] if start >= reset-WEEK else None
                    daily = device_usage(float(amount or 0),missing,end,rule['dayShare'],ref['value'],official)
                    if a['device']['reason']=='conflict':
                        daily.update(reason='conflict',used=None,accountPct=None,budget=None)
                    a['dayDevice'] = daily
