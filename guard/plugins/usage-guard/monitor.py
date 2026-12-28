"""Codex app-server client, local cache and Windows notifications."""
import base64
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard import CC, HOME, alerts, key, ledger, live, state
import weekly

HIDDEN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def query():
    exe = os.environ.get('GUARD_CODEX')
    if not exe or not Path(exe).is_file():
        exe = shutil.which('codex.exe') or shutil.which('codex')
    if not exe:
        raise OSError
    with subprocess.Popen([exe, 'app-server', '--listen', 'stdio://'], stdin=-1,
                          stdout=-1, stderr=subprocess.DEVNULL, creationflags=HIDDEN) as proc:
        def rpc(method, params, seq=None):
            msg = dict(jsonrpc='2.0', method=method, params=params)
            if seq:
                msg['id'] = seq
            proc.stdin.write(json.dumps(msg).encode()+b'\n')
            proc.stdin.flush()
            if seq:
                for line in proc.stdout:
                    response = json.loads(line)
                    if response.get('id') == seq:
                        return response['result']
                raise OSError
        timeout = threading.Timer(12, proc.kill)
        timeout.start()
        try:
            rpc('initialize', {'clientInfo': {'name':'usage_guard','version':'1.3.1'}}, 1)
            rpc('initialized', {})
            return rpc('account/rateLimits/read', {}, 2)
        finally:
            timeout.cancel()
            proc.stdin.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()


def windows(result, account, now):
    actual = result.get('accountId')
    if not actual or key(actual) != account:
        raise ValueError
    limits = (result.get('rateLimitsByLimitId') or {}).get('codex') or result['rateLimits']
    out = []
    for name in ('primary', 'secondary'):
        win = limits.get(name) or {}
        used, mins, reset = (win.get(x) for x in ('usedPercent','windowDurationMins','resetsAt'))
        if (type(used) in (float,int) and math.isfinite(used) and 0 <= used <= 100 and
                type(mins) is int and mins>0 and type(reset) is int and reset>now):
            out.append(dict(used=used, mins=mins, reset=reset))
    return dict(windows=out, plan=str(limits.get('planType') or '')[:32])


def cached(db, idx):
    row = db.execute('SELECT body FROM cache WHERE id=?', (idx,)).fetchone()
    return json.loads(row[0]) if row else {}


def write(db, idx, value):
    with db:
        db.execute('INSERT OR REPLACE INTO cache VALUES(?,?)', (idx,json.dumps(value)))


def snapshot(db, cc=CC, force=False, read=query, scan=False, begin=False, **options):
    data = ledger(db, cc, internal=True, **options)
    now = data['at']
    beat = cached(db, 2)
    data['watching'] = 0 <= now-beat.get('at',0) < 160
    data['warning'] = beat.get('warning','') if data['watching'] else ''
    active, chat = live(cc)
    for account in data['accounts']:
        if not account['active'] or account['id'] != active:
            account['active'] = False
            continue
        if options.get('monitor') and not account['rule']['enabled'] and not (account['rule']['share'] or account['rule']['dayShare']):
            continue
        quota = cached(db, 1)
        age = now-quota.get('at',0)
        if (begin or quota.get('id') != active or quota.get('chat') != chat or age<0 or
                age >= (12 if force or quota.get('error') else 90) or
                any(w['reset']<=now for w in quota.get('windows',[]))):
            quota = dict(id=active, chat=chat, at=now, windows=[])
            try:
                quota.update(windows(read(), chat, now))
            except (AttributeError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
                quota['error'] = True
            if live(cc) != (active, chat):
                account['active'] = False
                continue
            write(db, 1, quota)
        account.update(windows=quota['windows'], plan=quota.get('plan',''),
                       quotaAt=quota['at'], unavailable=bool(quota.get('error')))
    weekly.attach(db,cc,data,monitor=options.get('monitor',False),scan=scan,begin=begin)
    return data


def toast(label, kind, used, level):
    title = {'local':'本机每日预算', 'five':'5 小时额度', 'week':'账号每周额度',
             'device':'本机每周上限（估算）','dayDevice':'本机每日上限（估算）'}[kind]
    # Dynamic text is data, never a PowerShell command or XML fragment.
    if kind in ('device','dayDevice'):
        period = '今日' if kind=='dayDevice' else '本周'
        text = f'{label} · 本机{period}用量约 {used:.2f}%，已达到 {level:g}% 预警线'
    else:
        text = f'{label} · {title}已用 {used:.1f}%（预警线 {level}%）'
    env = dict(os.environ, GUARD_TEXT=text)
    script = r"""
$ErrorActionPreference='Stop'
[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] | Out-Null
$xml=New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>Codex Usage Guard</text><text/></binding></visual></toast>')
$xml.GetElementsByTagName('text').Item(1).InnerText=$env:GUARD_TEXT
try {
    $sender=[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe')
    $setting=$sender.get_Setting()
    if ($setting -ne 'Enabled') {exit 2}
    $sender.Show([Windows.UI.Notifications.ToastNotification]::new($xml))
} catch {
    # A packaged PowerShell or a missing Start Menu identity can lack a ToastNotifier.
    Add-Type -AssemblyName System.Windows.Forms
    $icon=New-Object System.Windows.Forms.NotifyIcon
    try {
        $icon.Icon=[System.Drawing.SystemIcons]::Information
        $icon.Visible=$true
        $icon.ShowBalloonTip(6000,'Codex Usage Guard',$env:GUARD_TEXT,'Info')
        Start-Sleep -Seconds 7
    } finally { $icon.Dispose() }
}
"""
    try:
        exe = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        cmd = [str(exe), '-NoProfile', '-NonInteractive', '-EncodedCommand',
               base64.b64encode(script.encode('utf-16le')).decode()]
        return subprocess.run(cmd, env=env, timeout=15, creationflags=HIDDEN,
                              stdout=-3, stderr=-3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def watch():
    import msvcrt
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / 'watch.lock').open('a+b') as lock, closing(state()) as db:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        stop = HOME / 'stop'
        stop.unlink(missing_ok=True)
        while not stop.exists():
            failures = []
            def notify(*args):
                ok = toast(*args)
                if not ok:
                    failures.append('系统通知提交失败，请检查 Windows 通知权限')
                return ok
            try:
                data = snapshot(db, monitor=True)
                alerts(db, data, notify)
            except (OSError, ValueError, sqlite3.Error):
                failures.append('后台读取失败，请检查 CC Switch 数据库')
            write(db, 2, dict(at=int(time.time()), warning=' · '.join(set(failures))))
            for _ in range(60):
                if stop.exists():
                    break
                time.sleep(1)
        write(db, 2, {})


if __name__ == '__main__':
    if len(sys.argv) == 2:
        os.environ['GUARD_CODEX'] = sys.argv[1]
    watch()
