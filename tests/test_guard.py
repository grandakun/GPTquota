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
          model,input_tokens,cache_read_tokens,cache_creation_tokens,output_tokens,input_token_semantics);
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
                         'model',100,60,10,20,?)""",(pid,source,self.now-86400*age,semantics))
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
        data = self.snap(read=self.quota,monitor=True,selected=self.a,save=dict(guard.DEFAULT,daily=400))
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


if __name__ == '__main__':
    unittest.main()
