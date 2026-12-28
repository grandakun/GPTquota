import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1] / 'guard/plugins/usage-guard'
sys.path.insert(0, str(PLUGIN))
import guard
import monitor
import server
import weekly


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.db = guard.state(self.path)
        self.addCleanup(self.db.close)
        self.src = sqlite3.connect(self.path / 'cc-switch.db')
        self.addCleanup(self.src.close)
        self.src.executescript("""
        CREATE TABLE providers(id, name, app_type, category, meta);
        CREATE TABLE proxy_request_logs(provider_id,app_type,data_source,created_at,
          model,input_tokens,cache_read_tokens,cache_creation_tokens,output_tokens,input_token_semantics,
          session_id, total_cost_usd);
        """)
        self.now = int(time.mktime((2026,10,20,12,0,0,0,0,-1)))
        self.a, self.b = guard.key('account-a'), guard.key('account-b')
        self.login('account-a')
        for pid, acc in [('p1','account-a'),('p2','account-b'),('p3','account-a')]:
            self.src.execute("INSERT INTO providers VALUES(?,?,'codex','official',?)",
                             (pid,'amy@example.test', self.meta(acc)))
        for pid, source, age, semantics in [('p1','proxy',0,1),('p2','proxy',0,1),
             ('p3','proxy',0,0),('p1','codex_session',0,1),('unknown','proxy',0,1),
             ('p1','proxy',3,1),('p1','proxy',15,1),('p1','proxy',35,1)]:
            self.src.execute("""INSERT INTO proxy_request_logs VALUES(?,'codex',?,?,
                         'model',100,60,10,20,?,'codex_thread',1.5)""",(pid,source,self.now-86400*age,semantics))
        self.src.commit()

    @staticmethod
    def meta(aid):
        return json.dumps({'authBinding':{'accountId':aid}})

    def login(self, aid):
        (self.path / 'codex_managed_oauth_live_auth.json').write_text(json.dumps(
            {'account_id':aid,'chatgpt_account_id':'workspace-'+aid}),encoding='utf-8')

    def read(self, **opts):
        return guard.ledger(self.db, self.path, now=self.now, **opts)

    def quota(self, aid='account-a'):
        return {'accountId':'workspace-'+aid,'rateLimits':{'primary':{
            'usedPercent':88, 'windowDurationMins':10080, 'resetsAt':self.now+800}}}

    def snap(self, **opts):
        return monitor.snapshot(self.db,self.path,now=self.now,**opts)

    def test_isolation_and_input_semantics(self):
        data = self.read()
        self.assertEqual(data['chosen'], self.a)
        self.assertNotIn('amy@',json.dumps(data))
        self.assertNotIn('account-a',json.dumps(data))
        a = next(a for a in data['accounts'] if a['id']==self.a)
        self.assertEqual(a['usage']['parts'],[130,120,20,40])
        self.assertEqual(a['usage']['requests'],2)
        for days, total in [(1,310),(7,430),(30,550)]:
            self.assertEqual(self.read(days=days)['accounts'][0]['usage']['tokens'], total)
        self.assertEqual(self.read(selected=self.b)['accounts'][1]['usage']['tokens'],120)

    def test_rebinding_does_not_migrate_old_usage(self):
        self.read()
        self.src.execute("UPDATE providers SET meta=? WHERE id='p1'",(self.meta('account-b'),))
        self.src.commit()
        b = next(a for a in self.read(selected=self.b)['accounts'] if a['id']==self.b)
        self.assertTrue(b['rebound'])
        self.assertEqual(b['usage']['tokens'],120)

    def test_missing_account_does_not_aggregate(self):
        self.src.execute("DELETE FROM providers")
        self.src.commit()
        self.assertEqual(self.read()['accounts'],[])
        with self.assertRaises(ValueError):
            self.read(selected=self.a, save=guard.DEFAULT)

    def test_quota_identity_single_window_and_cache(self):
        reader = Mock(return_value=self.quota())
        self.assertEqual(self.snap(read=reader)['accounts'][0]['windows'][0]['mins'],10080)
        self.snap(read=reader)
        reader.assert_called_once()
        self.login('account-b')
        b = self.snap(read=reader)['accounts'][1]
        self.assertEqual(b['windows'],[])
        self.assertTrue(b['unavailable'])

    def test_change_during_refresh(self):
        def switch():
            self.login('account-b')
            return self.quota()
        data = self.snap(read=switch)
        self.assertFalse(any(a['active'] for a in data['accounts']))
        self.assertFalse(monitor.cached(self.db,1))

    def test_failed_or_expired_quota(self):
        self.assertTrue(self.snap(read=Mock(side_effect=OSError()))['accounts'][0]['unavailable'])
        r = self.quota()
        self.assertEqual(monitor.windows(r,guard.key(r['accountId']),self.now+801)['windows'],[])

    def test_rules_and_invalid_values(self):
        self.read(selected=self.b,save=dict(guard.DEFAULT,daily=100))
        a,b = self.read()['accounts']
        self.assertEqual((a['rule']['daily'],b['rule']['daily']),(0,100))
        for bad in [[101], [0], [80,70], [60,60], [True], '90', [1,2,3,4,5,6]]:
            with self.assertRaises(ValueError):
                self.read(selected=self.b,save=dict(guard.DEFAULT,local=bad))

    def test_thresholds_retry_disable_and_reset(self):
        data = self.snap(read=self.quota,monitor=True,selected=self.a,save=dict(guard.DEFAULT,daily=400,week=[70,85,95]))
        a = data['accounts'][0]
        notify = Mock(return_value=False)
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,2)
        notify.return_value = True
        guard.alerts(self.db,data,notify)
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,4)
        self.assertEqual(notify.call_args.args[-1],85)
        a['windows'][0]['used']=97
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,5)
        a['windows'][0]['reset']+=1000
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,6)
        a['rule']['enabled']=False
        a['daily']=399
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,6)
        data['at']+=86400
        a['rule']['enabled']=True
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,7)

    def test_mcp_boundary(self):
        self.assertIn('Usage Guard', server.dispatch('resources/read',{'uri':server.URI})['contents'][0]['text'])
        for bad in [{'save':guard.DEFAULT},{'cc':'other'},{'monitor':True}]:
            with self.assertRaises(ValueError):
                server.dispatch('tools/call',{'name':'usage_refresh','arguments':bad})
        with patch.object(server,'state',lambda:guard.state(self.path)), patch.object(server,'snapshot',
              lambda db,**opts:monitor.snapshot(db,self.path,read=self.quota,now=self.now,**opts)):
            result=server.dispatch('tools/call',{'name':'guard_save','arguments':{
                'selected':self.a,'save':dict(guard.DEFAULT,daily=99)}})
            self.assertEqual(result['structuredContent']['accounts'][0]['rule']['daily'],99)

    def seed_meter(self, db):
        # Previous window, four observed percentage changes. Each full point
        # corresponds to ten $1 cost units. No manual baseline is supplied.
        t = self.now - 8*86400
        with db, self.src:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?)',
                           [(self.a,t+i*60,t+10000,i) for i in range(5)])
            self.src.executemany("""INSERT INTO proxy_request_logs VALUES
                ('p1','codex','proxy',?,'model',100,60,10,20,1,'codex_thread',1)""",
                [(t+i*6,) for i in range(1,41)])

    def test_three_device_budgets(self):
        # Same official reading for all three devices. Only B crosses a local threshold.
        for share, amount, expected in [(50,300,60),(30,300,100),(20,100,50)]:
            with self.subTest(share=share), tempfile.TemporaryDirectory() as home:
                db=guard.state(Path(home))
                try:
                    self.src.execute("DELETE FROM proxy_request_logs WHERE created_at<?",(self.now-7*86400,))
                    self.seed_meter(db)
                    self.src.execute("UPDATE proxy_request_logs SET total_cost_usd=? WHERE created_at>=?",
                                     (amount/3,self.now-7*86400))
                    self.src.commit()
                    result=self.quota()
                    result['rateLimits']['primary']['usedPercent']=67
                    opts=dict(selected=self.a,save=dict(guard.DEFAULT,share=share,dayShare=0))
                    data=monitor.snapshot(db,self.path,now=self.now,read=lambda:result,monitor=True,**opts)
                    self.assertAlmostEqual(data['accounts'][0]['device']['used'],expected)
                    notify=Mock(return_value=True)
                    for _ in range(2):
                        guard.alerts(db,data,notify)
                    self.assertEqual(notify.call_count,int(share==30))
                    if share==30:
                        self.assertEqual(notify.call_args.args[1:],('device',30,30))
                finally:
                    db.close()

    def test_local_only_defaults_ignore_account_and_partial_use(self):
        self.seed_meter(self.db)
        with self.src:
            self.src.execute("UPDATE proxy_request_logs SET total_cost_usd=34.99 WHERE created_at=?",(self.now,))
        data=self.snap(read=self.quota,monitor=True)
        a=data['accounts'][0]
        self.assertEqual((a['rule']['share'],a['rule']['dayShare']),(35,7))
        self.assertGreater(a['dayDevice']['used'],99)
        self.assertLess(a['dayDevice']['accountPct'],7)
        notify=Mock(return_value=True)
        guard.alerts(self.db,data,notify)
        notify.assert_not_called()

    def test_two_caps_use_whole_account_and_distinct_alerts(self):
        self.seed_meter(self.db)
        with self.src:
            self.src.execute("UPDATE proxy_request_logs SET total_cost_usd=35 WHERE created_at=?",(self.now,))
        quota=self.quota()
        quota['rateLimits']['primary']['usedPercent']=8
        data=self.snap(read=lambda:quota,monitor=True,selected=self.a,
                       save=guard.DEFAULT.copy())
        a=data['accounts'][0]
        self.assertEqual(a['device']['budget'],350)
        self.assertEqual(a['dayDevice']['budget'],70)
        self.assertEqual(a['dayDevice']['used'],100)
        self.assertAlmostEqual(a['device']['used'],71.5/350*100)
        notify=Mock(return_value=True)
        guard.alerts(self.db,data,notify)
        guard.alerts(self.db,data,notify)
        self.assertEqual(notify.call_count,1)
        self.assertEqual(notify.call_args.args[1:],('dayDevice',7,7))
        self.assertEqual(data['accounts'][1]['rule']['dayShare'],7)
        with self.src:
            self.src.execute("UPDATE proxy_request_logs SET total_cost_usd=210 WHERE created_at=?",
                             (self.now-3*86400,))
        self.now+=150
        quota['rateLimits']['primary']['usedPercent']=30
        guard.alerts(self.db,self.snap(read=lambda:quota,monitor=True),notify)
        self.assertEqual(notify.call_count,1)  # 28% is below the 35% weekly limit.
        with self.src:
            self.src.execute("UPDATE proxy_request_logs SET total_cost_usd=280 WHERE created_at=?",
                             (self.now-3*86400-150,))
        self.now+=150
        quota['rateLimits']['primary']['usedPercent']=35
        guard.alerts(self.db,self.snap(read=lambda:quota,monitor=True),notify)
        self.assertEqual(notify.call_count,2)
        self.assertEqual(notify.call_args.args[1:],('device',35,35))

    def test_midday_week_reset_and_local_midnight(self):
        self.seed_meter(self.db)
        self.now+=3600
        quota=self.quota()
        quota['rateLimits']['primary'].update(usedPercent=0,resetsAt=self.now+weekly.WEEK-60)
        a=self.snap(read=lambda:quota,selected=self.a,
                    save=dict(guard.DEFAULT,share=35,dayShare=7))['accounts'][0]
        self.assertEqual(a['device']['amount'],0)
        self.assertEqual(a['dayDevice']['amount'],3)
        self.assertEqual(a['dayDevice']['budget'],70)
        self.now=a['dayDevice']['reset']
        b=self.snap(read=lambda:quota)['accounts'][0]
        self.assertEqual(b['dayDevice']['amount'],0)
        self.assertEqual(b['device']['reset'],a['device']['reset'])

    def test_legacy_rule_and_invalid_daily_percent(self):
        with self.db:
            old={k:v for k,v in guard.DEFAULT.items() if k!='dayShare'}
            self.db.execute('INSERT INTO prefs VALUES(?,?)',(self.a,json.dumps(old)))
        self.assertEqual(self.read()['accounts'][0]['rule']['dayShare'],7)
        for bad in (-1, 101, True, 0.001):
            with self.assertRaises(ValueError):
                self.read(selected=self.a,save=dict(guard.DEFAULT,dayShare=bad))

    def test_window_jitter_and_early_reset(self):
        opts=dict(selected=self.a,save=dict(guard.DEFAULT,share=25))
        first=self.snap(read=self.quota,**opts)
        window=first['accounts'][0]['device']
        self.assertEqual(window['amount'],4.5)
        self.now+=120
        second=self.snap(read=self.quota)
        self.assertEqual(second['accounts'][0]['device']['reset'],window['reset'])
        self.now+=120
        result=self.quota()
        result['rateLimits']['primary']['resetsAt']=self.now+weekly.WEEK-10
        changed=self.snap(read=lambda:result)
        self.assertEqual(changed['accounts'][0]['device']['amount'],0)

    def test_no_cross_account_fallback(self):
        opts=dict(selected=self.a,save=dict(guard.DEFAULT,share=30))
        data=self.snap(read=lambda:self.quota('account-b'),**opts)
        self.assertTrue(all('device' not in a and '_providers' not in a for a in data['accounts']))
        with self.assertRaises(ValueError):
            self.read(selected=self.a,save=dict(guard.DEFAULT, share=50,capacity=35))
        with self.assertRaises(ValueError):
            self.read(selected=self.a,save=dict(guard.DEFAULT,share=101))

    def test_exclusive_start_excludes_older_samples_and_keeps_share(self):
        self.snap(read=self.quota,selected=self.a,save=dict(guard.DEFAULT,share=40))
        self.now+=180
        data=self.snap(read=self.quota,begin=True)
        self.assertEqual(data['accounts'][0]['reference']['started'],self.now)
        self.assertEqual(data['accounts'][0]['reference']['points'],1)
        self.assertIsNone(data['accounts'][0]['device']['budget'])
        self.assertEqual(data['accounts'][0]['rule']['share'],40)
        with self.assertRaises(ValueError):
            self.snap(read=self.quota,begin=True,selected=self.b)

    def test_early_reset_cannot_form_a_cross_window_interval(self):
        self.snap(read=self.quota,begin=True)
        self.now+=180
        result=self.quota()
        result['rateLimits']['primary'].update(resetsAt=self.now+weekly.WEEK,usedPercent=0)
        data=self.snap(read=lambda:result)
        self.assertEqual(data['accounts'][0]['reference']['count'],0)

    def test_upgrade_preserves_preferences(self):
        old={k:v for k,v in guard.DEFAULT.items() if k not in ('share','capacity','device')}
        old['daily']=300
        with self.db:
            self.db.execute('INSERT INTO prefs VALUES(?,?)',(self.a,json.dumps(old)))
        rule=self.read()['accounts'][0]['rule']
        self.assertEqual((rule['daily'],rule['share']),(300,35))

    def test_calibration_and_missing_cost(self):
        points=[(self.now+i,self.now+1000+i%4,i//10) for i in range(101)]
        rows=[(self.now+i,2.) for i in range(101)]
        self.assertEqual(weekly.summarize(points,rows)['value'],2000)
        self.assertEqual(weekly.summarize(points[:20],rows)['value'],0)
        self.assertEqual(weekly.summarize(points[:41],rows+[(self.now+23,0)])['value'],0)
        divided=[(t,reset+(10000 if i>=20 else 0),v) for i,(t,reset,v) in enumerate(points[:41])]
        self.assertEqual(weekly.summarize(divided,rows)['value'],0)

    def test_migrate_spurious_alerts_once(self):
        with self.db:
            self.db.execute('INSERT INTO prefs VALUES(?,?)',
                            (self.a,json.dumps(dict(guard.DEFAULT,share=7,capacity=35))))
            self.db.executemany('INSERT INTO sent VALUES(?,?,?,?,?)',
                [(self.a,kind,'1',70,self.now+400) for kind in ('week','device','local')])
        guard.state(self.path).close()
        rule = self.read()['accounts'][0]['rule']
        self.assertEqual(rule['share'],7)
        self.assertNotIn('capacity',rule)
        self.assertEqual({x[0] for x in self.db.execute('SELECT kind FROM sent')},{'local','week'})
        with self.db:
            self.db.execute('INSERT INTO sent VALUES(?,?,?,?,?)',(self.a,'device','1',85,self.now+400))
        guard.state(self.path).close()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM sent').fetchone()[0],3)

    def test_first_run_and_mismatched_estimate_never_alert(self):
        result = self.quota()
        result['rateLimits']['primary']['usedPercent']=6
        with self.src:
            self.src.execute("UPDATE proxy_request_logs SET total_cost_usd=113")
        opt=dict(monitor=True,read=lambda:result,selected=self.a,save=dict(guard.DEFAULT,share=7))
        data=self.snap(**opt)
        dev=data['accounts'][0]['device']
        self.assertEqual(dev['amount'],339)
        self.assertEqual(dev['reason'],'sampling')
        self.assertIsNone(dev['used'])
        self.seed_meter(self.db)
        data=self.snap(**opt)
        self.assertEqual(data['accounts'][0]['device']['reason'],'conflict')
        notify=Mock(return_value=True)
        guard.alerts(self.db,data,notify)
        notify.assert_not_called()
        self.assertIsNone(weekly.device_usage(339,1,1000,7,5500,6)['used'])
        self.assertIsNone(weekly.device_usage(339,0,1000,7,35,6)['used'])

    def test_reject_remote_jumps_gaps_and_scattered_prices(self):
        t=self.now
        points=[(t+60*i,t+3600,i) for i in range(5)]
        rows=[(t+6*i,1.) for i in range(1,41)]
        self.assertEqual(weekly.summarize(points,rows)['count'],3)
        self.assertEqual(weekly.summarize(points,rows[:20])['value'],0)
        self.assertEqual(weekly.summarize(points[:-1]+[(t+240,t+3600,9)],rows)['value'],0)
        self.assertEqual(weekly.summarize(points[:-1]+[(t+800,t+3600,4)],rows)['value'],0)
        self.assertEqual(weekly.summarize(points,rows+[(t+110,500)])['value'],0)

    def test_scanner_matches_session_time_and_usage(self):
        from datetime import datetime
        folder=self.path / datetime.fromtimestamp(self.now).strftime('%Y/%m/%d')
        folder.mkdir(parents=True)
        sid='a'*36
        record=dict(type='event_msg',timestamp=datetime.fromtimestamp(self.now).isoformat(),
            payload=dict(type='token_count',info=dict(last_token_usage=dict(input_tokens=100,
                cached_input_tokens=10,output_tokens=2)),rate_limits=dict(limit_id='codex',
                primary=dict(window_minutes=10080,resets_at=self.now+100,used_percent=32))))
        (folder/f'rollout-test-{sid}.jsonl').write_text(json.dumps(record),encoding='utf-8')
        def read(t=self.now,session=sid,i=100):
            return weekly.history([(t,'codex_'+session,i,10,2,1)],self.now,self.path)[0]
        self.assertEqual(read(),[(self.now,self.now+100,32)])
        self.assertEqual(read(i=99),[])
        self.assertEqual(read(session='b'*36),[])
        self.assertEqual(read(t=self.now-30),[])


if __name__ == '__main__':
    unittest.main()
