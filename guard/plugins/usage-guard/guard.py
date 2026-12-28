"""Account-scoped, read-only CC Switch ledger and local alert state."""
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import weekly

CC = Path.home() / '.cc-switch'
HOME = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'CodexUsageGuard'
DEFAULT = dict(enabled=True, daily=0, local=[70, 85, 95], five=[], week=[],
               share=35, dayShare=7)


def key(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def state(home=HOME):
    home.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / 'guard.sqlite', timeout=3)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS prefs (aid TEXT PRIMARY KEY, body TEXT);
    CREATE TABLE IF NOT EXISTS bindings (pid TEXT PRIMARY KEY, aid TEXT, since INTEGER);
    CREATE TABLE IF NOT EXISTS sent (aid TEXT, kind TEXT, cycle TEXT, level INTEGER,
        expires INTEGER, PRIMARY KEY(aid,kind,cycle,level));
    CREATE TABLE IF NOT EXISTS cache (id INTEGER PRIMARY KEY, body TEXT);
    """)
    weekly.setup(db)
    # v1.1 stored a manual dollar capacity. Retire only its device alerts,
    # otherwise a bogus overrun would suppress real alerts for the whole week.
    with db:
        for aid, body in db.execute("SELECT aid,body FROM prefs WHERE body LIKE '%\"capacity\"%'").fetchall():
            rule = json.loads(body)
            rule.pop('capacity', None)
            if db.execute('UPDATE prefs SET body=? WHERE aid=? AND body=?',
                          (json.dumps(rule), aid, body)).rowcount:
                db.execute("DELETE FROM sent WHERE aid=? AND kind='device'", (aid,))
                db.execute('DELETE FROM reference WHERE aid=?', (aid,))
    return db


def validate(rule):
    if not isinstance(rule, dict) or set(rule) != set(DEFAULT):
        raise ValueError
    if type(rule['enabled']) is not bool or type(rule['daily']) is not int or not 0 <= rule['daily'] <= 10**13:
        raise ValueError
    for field in ('share', 'dayShare'):
        value = rule[field]
        if type(value) not in (int,float) or not 0<=value<=100 or not math.isfinite(value) or (0<value<0.01):
            raise ValueError
    for name in ('local', 'five', 'week'):
        levels = rule[name]
        if (not isinstance(levels, list) or len(levels) > 5 or
                any(type(v) is not int or not 1 <= v <= 100 for v in levels) or
                levels != sorted(set(levels))):
            raise ValueError
    return rule


def live(cc=CC):
    try:
        item = json.loads((cc / 'codex_managed_oauth_live_auth.json').read_text(encoding='utf-8'))
        a, b = item['account_id'], item['chatgpt_account_id']
        if isinstance(a, str) and a and isinstance(b, str) and b:
            return key(a), key(b)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None, None


def bindings(src, db, now):
    accounts = {}
    # Read only the binding, never settings_config, API keys or OAuth credentials.
    rows = src.execute("""SELECT id,name,CASE WHEN category='official'
        AND json_valid(meta) THEN json_extract(meta,'$.authBinding.accountId') END
        FROM providers WHERE app_type='codex'""")
    with db:
        db.execute('BEGIN IMMEDIATE')
        old = {p: (a, t) for p, a, t in db.execute('SELECT * FROM bindings')}
        seen = set()
        for pid, name, raw in rows:
            hashed = key(pid)
            seen.add(hashed)
            aid = key(raw) if isinstance(raw, str) and raw else ''
            prior, since = old.get(hashed, (aid, 0))
            if prior != aid:
                since = now + 1
            if hashed not in old or prior != aid:
                db.execute('INSERT OR REPLACE INTO bindings VALUES(?,?,?)', (hashed, aid, since))
            if aid:
                match = re.search(r'([\w.+-])[\w.+-]*@([\w.-]+)', name or '')
                label = (match[1] + '•••@' + match[2][:25]) if match else 'Codex'
                account = accounts.setdefault(aid, dict(id=aid, label=label+' · '+aid[:5], providers=[]))
                account['providers'].append((pid, since))
        for gone in old.keys() - seen:
            db.execute("UPDATE bindings SET aid='' WHERE pid=?", (gone,))
    return accounts


def midnight(day):
    return int(time.mktime(day.timetuple()))


def usage(src, providers, start, now):
    # Always query indexed time ranges. Imported sessions have no stable account ID.
    clause = ' OR '.join('(provider_id=? AND created_at>=?)' for _ in providers)
    params = [start, now] + [x for pair in providers for x in pair]
    rows = src.execute(f"""SELECT model, COUNT(*),
        SUM(CASE WHEN input_token_semantics=1
            THEN MAX(0,input_tokens-cache_read_tokens-cache_creation_tokens)
            ELSE input_tokens END),
        SUM(cache_read_tokens),SUM(cache_creation_tokens),SUM(output_tokens)
        FROM proxy_request_logs WHERE app_type='codex' AND data_source='proxy'
        AND created_at BETWEEN ? AND ? AND ({clause})
        AND (input_tokens+cache_read_tokens+cache_creation_tokens+output_tokens)>0
        GROUP BY model""", params)
    totals = [0]*5
    models = []
    for model, *parts in rows:
        totals = [a+b for a,b in zip(totals, parts)]
        models.append([str(model or 'unknown')[:72], sum(parts[1:])])
    return dict(requests=totals[0], parts=totals[1:], tokens=sum(totals[1:]),
                models=sorted(models, key=lambda x: -x[1]))


def ledger(db, cc=CC, selected='', days=1, save=None, monitor=False, now=None, internal=False):
    now = int(time.time()) if now is None else now
    today = date.fromtimestamp(now)
    if type(days) is not int or days not in (1, 7, 30) or not isinstance(selected, str):
        raise ValueError
    path = (cc / 'cc-switch.db').resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(path, uri=True, timeout=2)) as src:
        src.execute('BEGIN')
        accounts = bindings(src, db, now)
        active, _ = live(cc)
        if save is not None:
            if selected not in accounts:
                raise ValueError
            validate(save)
            with db:
                old = db.execute('SELECT body FROM prefs WHERE aid=?', (selected,)).fetchone()
                previous = json.loads(old[0]) if old else {}
                for field, kind in [('share','device'), ('dayShare','dayDevice')]:
                    if previous.get(field,0) != save[field]:
                        db.execute('DELETE FROM sent WHERE aid=? AND kind=?', (selected,kind))
                db.execute('INSERT OR REPLACE INTO prefs VALUES (?,?)',
                           (selected, json.dumps(save)))
        rules = dict(db.execute('SELECT aid,body FROM prefs'))
        for aid, item in accounts.items():
            item['active'] = aid == active
            stored = json.loads(rules[aid]) if aid in rules else {}
            stored.pop('device', None)  # Legacy relative thresholds.
            item['rule'] = validate({**DEFAULT, **stored})
        chosen = selected or (active if active in accounts else next(iter(accounts), ''))
        for aid, item in accounts.items():
            providers = item.pop('providers')
            if internal:
                item['_providers'] = providers
            item['rebound'] = any(since > midnight(today-timedelta(days=days-1)) for _,since in providers)
            if monitor and item['rule']['enabled'] and item['rule']['daily']:
                item['daily'] = usage(src, providers, midnight(today), now)['tokens']
            if not monitor and aid == chosen:
                item['usage'] = usage(src, providers, midnight(today-timedelta(days=days-1)), now)
                item['daily'] = item['usage']['tokens'] if days == 1 else usage(src, providers, midnight(today), now)['tokens']
    return dict(accounts=list(accounts.values()), chosen=chosen, at=now, days=days)


def alerts(db, data, notify):
    now = data['at']
    today = date.fromtimestamp(now)
    with db:
        db.execute('DELETE FROM sent WHERE expires<=?', (now,))
    for account in data['accounts']:
        rule, aid = account['rule'], account['id']
        if not rule['enabled']:
            continue
        checks = []
        if rule['daily'] and 'daily' in account:
            checks.append(('local', today.isoformat(), account['daily']*100/rule['daily'],
                           midnight(today+timedelta(days=1))))
        if account['active']:
            device = account.get('device')
            if device and device['used'] is not None and device['reset']>now:
                checks.append(('device',str(device['reset']),device['accountPct'],device['reset']))
            day = account.get('dayDevice')
            if day and day['used'] is not None and day['reset']>now:
                checks.append(('dayDevice',today.isoformat(),day['accountPct'],day['reset']))
            for w in account.get('windows', []):
                kind = {300:'five', 10080:'week'}.get(w['mins'])
                if kind and w['reset'] > now:
                    checks.append((kind, str(w['reset']), w['used'], w['reset']))
        for kind, cycle, used, expires in checks:
            if kind in ('device','dayDevice'):
                limit = rule['share' if kind=='device' else 'dayShare']
                levels = [limit] if limit and used+1e-10>=limit else []
            else:
                levels = [v for v in rule[kind] if v <= used]
            if not levels:
                continue
            with db:
                fresh = [v for v in levels if db.execute('INSERT OR IGNORE INTO sent VALUES(?,?,?,?,?)',
                         (aid, kind, cycle, v, expires)).rowcount]
            if fresh and not notify(account['label'], kind, used, max(fresh)):
                with db:
                    db.executemany('DELETE FROM sent WHERE aid=? AND kind=? AND cycle=? AND level=?',
                                   [(aid,kind,cycle,v) for v in fresh])
