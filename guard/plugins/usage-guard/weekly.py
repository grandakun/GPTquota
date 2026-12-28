"""Weekly device budgets. CC Switch costs are weights, never a subscription bill."""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import datetime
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
    if not detail:
        fields = """SUM(MAX(0,CAST(total_cost_usd AS REAL))),
                    SUM(CASE WHEN COALESCE(CAST(total_cost_usd AS REAL),0)<=0 THEN 1 ELSE 0 END)"""
    return src.execute(f"""SELECT {fields} FROM proxy_request_logs
        WHERE app_type='codex' AND data_source='proxy' AND created_at BETWEEN ? AND ?
        AND ({clause}) AND (input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens)>0""",
        [start,end]+[v for pair in providers for v in pair])


def summarize(points, entries):
    # Compare only within a reset cycle. Never use missing local activity to
    # silently assign another device's usage to this machine.
    stamps, cumulative, gaps = [], [0.0], [0]
    for stamp, value in sorted(entries):
        stamps.append(stamp)
        cumulative.append(cumulative[-1]+value)
        gaps.append(gaps[-1]+int(value <= 0))
    cycles = defaultdict(list)
    for t, reset, used in sorted(points):
        if not (0 < reset-t <= WEEK+DRIFT and 0 <= used <= 100):
            continue
        anchor = next((r for r in cycles if abs(reset-r)<=DRIFT), reset)
        cycles[anchor].append((t,used))
    estimates = []
    excluded = 0
    for samples in cycles.values():
        first, last = samples[0], samples[-1]
        # A single coarse step, a backwards meter, or a gap in pricing cannot
        # establish an equivalent weekly capacity.
        delta = last[1]-first[1]
        if delta < 10 or len({p for t,p in samples}) < 6:
            continue
        if any(b[1]+1<a[1] for a,b in zip(samples,samples[1:])):
            excluded += 1
            continue
        left, right = (bisect_right(stamps,t) for t in (first[0],last[0]))
        if gaps[right] != gaps[left] or right-left < 20:
            excluded += 1
            continue
        estimate = 100*(cumulative[right]-cumulative[left])/delta
        if math.isfinite(estimate) and estimate>0:
            estimates.append((round(estimate,2),delta))
    values = [v for v,_ in estimates]
    return dict(count=len(values), points=len(points), excluded=excluded,
                span=round(max((max(u for t,u in p)-min(u for t,u in p) for p in cycles.values()),default=0),2),
                value=round(median(values),2) if values else 0,
                low=min(values,default=0), high=max(values,default=0))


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


def calibrate(db, src, aid, providers, now, scan):
    start = now-WEEK
    baseline = db.execute('SELECT stamp,reset FROM baseline WHERE aid=?',(aid,)).fetchone()
    if baseline and not scan:
        start=max(start,baseline[0])
    points = list(db.execute('SELECT stamp,reset,used FROM readings WHERE aid=? AND stamp>=?',(aid,start)))
    if baseline and not scan:
        points = [p for p in points if p[1]==baseline[1]]
    entries = list(costs(src, providers, start, now, True)) if scan or len(points)>=6 else []
    if scan:
        extra, limited = history(entries, now)
        if limited:
            return dict(value=0,count=0,limited=True,points=len(extra),span=0)
        points.extend(extra)
    result = summarize(points, [(r[0],float(r[-1] or 0)) for r in entries])
    result['scanned'] = scan
    if baseline and not scan:
        changed = db.execute('SELECT 1 FROM readings WHERE aid=? AND stamp>? AND reset<>? LIMIT 1',
                             (aid,baseline[0],baseline[1])).fetchone()
        result['started'],result['expired']=baseline[0],baseline[1]<=now or bool(changed)
    with db:
        db.execute('INSERT OR REPLACE INTO reference VALUES (?,?,?)',(aid,json.dumps(result),now))
    return result


def attach(db, cc, data, monitor=False, scan=False, begin=False):
    now = data['at']
    chosen = data['chosen']
    with closing(sqlite3.connect((cc/'cc-switch.db').resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as src:
        for a in data['accounts']:
            providers = a.pop('_providers')
            aid, rule = a['id'], a['rule']
            showing = not monitor and aid==chosen
            weekly = next((w for w in a.get('windows',[]) if w['mins']==10080),None)
            if a['active'] and weekly and 0 < weekly['reset']-now <= WEEK+DRIFT:
                reset = normalize(db,aid,weekly['reset'])
                if reset<=now:
                    continue
                weekly['reset'] = reset
                with db:
                    db.execute('DELETE FROM readings WHERE stamp<?',(now-2*WEEK,))
                    db.execute('INSERT OR IGNORE INTO readings VALUES(?,?,?,?)',
                               (aid,a['quotaAt'],reset,weekly['used']))
                    if showing and begin:
                        db.execute('INSERT OR REPLACE INTO baseline VALUES(?,?,?)',(aid,a['quotaAt'],reset))
                if showing or (rule['enabled'] and rule['share'] and rule['capacity']):
                    amount, missing = costs(src,providers,reset-WEEK,now).fetchone()
                    amount = float(amount or 0)
                    if not math.isfinite(amount):
                        raise ValueError
                    budget = rule['share']*rule['capacity']/100
                    a['device'] = dict(reset=reset,amount=round(amount,3),missing=missing or 0,
                                       budget=round(budget,3),used=amount*100/budget if budget else None)
            if showing:
                if begin and 'device' not in a:
                    raise ValueError
                ref = db.execute('SELECT body,updated FROM reference WHERE aid=?',(aid,)).fetchone()
                if begin or scan or not ref or now-ref[1] >= (86400 if json.loads(ref[0]).get('scanned') else 60):
                    a['reference'] = calibrate(db,src,aid,providers,now,scan)
                else:
                    a['reference'] = json.loads(ref[0])
