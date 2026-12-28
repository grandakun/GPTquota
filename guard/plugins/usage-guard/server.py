"""Codex Usage Guard. All data and HTML are delivered over the local MCP pipe."""
from pathlib import Path
import json
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from contextlib import closing
from monitor import state, snapshot

URI = 'ui://usage-guard/usage.html'
MIME = 'text/html;profile=mcp-app'
PANEL = (HERE / 'panel.html').read_text(encoding='utf-8')
RESOURCE = {'uri': URI, 'name': 'Codex Usage Guard', 'mimeType': MIME}
INFO = {'name': 'usage-guard', 'version': '1.1.0', 'title': 'Codex Usage Guard'}
FIELDS = {'selected': {'type': 'string', 'maxLength': 24}, 'days': {'type': 'integer', 'enum':[1,7,30]},
          'force': {'type': 'boolean'}}
OPTIONS = {'type':'object', 'properties':FIELDS, 'additionalProperties':False}
LEVELS = dict(type='array', items=dict(type='integer', minimum=1, maximum=100), maxItems=5)
RULE = dict(type='object', properties=dict(enabled=dict(type='boolean'), daily=dict(type='integer', minimum=0),
            local=LEVELS, five=LEVELS, week=LEVELS, device=LEVELS,
            share=dict(type='number',minimum=0,maximum=100), capacity=dict(type='number',minimum=0,maximum=10**9)),
            required=['enabled','daily','local','five','week','share','capacity','device'],
            additionalProperties=False)
SAVE = dict(type='object', properties={**FIELDS, 'save':RULE}, required=['selected','save'], additionalProperties=False)
READ_ONLY = {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': True, 'idempotentHint': True}
TOOLS = [dict(name='usage_panel', title='Codex Usage Guard', description='本机 Token 与账号额度',
              inputSchema=OPTIONS, annotations=READ_ONLY,
              _meta={'ui': {'resourceUri': URI, 'visibility': ['app']},
                     'openai/ui': {'entrypoints': [{'type': 'global'}, {'type': 'thread'}]}}),
         dict(name='usage_refresh', title='刷新用量', description='更新本机用量汇总',
              inputSchema=OPTIONS, annotations=READ_ONLY, _meta={'ui': {'visibility': ['app']}}),
         dict(name='guard_begin', title='从现在起校准', description='以当前账号的官方读数作为新样本起点，保留预算设置',
              inputSchema=OPTIONS, annotations={**READ_ONLY,'readOnlyHint':False,'idempotentHint':False},
              _meta={'ui': {'visibility':['app']}}),
         dict(name='guard_scan', title='校准周容量', description='本地匹配近七天会话用量与 CC Switch 路由记录',
              inputSchema=OPTIONS, annotations=READ_ONLY, _meta={'ui': {'visibility':['app']}}),
         dict(name='guard_save', title='保存此账号预警设置', description='仅更新本机选定账号的预警阈值和预算',
              inputSchema=SAVE, annotations={**READ_ONLY,'readOnlyHint':False},
              _meta={'ui': {'visibility':['app']}})]


def dispatch(method, params):
    if method in ('initialize', 'server/discover'):
        return dict(protocolVersion=params.get('protocolVersion','2025-11-25'), serverInfo=INFO,
                    capabilities={'tools': {}, 'resources': {}, 'extensions': {'io.modelcontextprotocol/ui': {}}})
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': TOOLS}
    if method == 'resources/list':
        return {'resources': [RESOURCE]}
    if method == 'resources/templates/list':
        return {'resourceTemplates': []}
    if method == 'resources/read' and params.get('uri') == URI:
        return {'contents': [dict(uri=URI, mimeType=MIME, text=PANEL, _meta={
            'ui': {'prefersBorder': False, 'csp': {'connectDomains': [], 'resourceDomains': []}}})]}
    if method == 'tools/call' and params.get('name') in ('usage_panel', 'usage_refresh', 'guard_save','guard_scan','guard_begin'):
        args = params.get('arguments') or {}
        save = params['name'] == 'guard_save'
        if not isinstance(args, dict) or set(args) - (SAVE if save else OPTIONS)['properties'].keys():
            raise ValueError
        if save and (not args.get('selected') or not args.get('save')):
            raise ValueError
        with closing(state()) as db:
            data = snapshot(db, scan=params['name']=='guard_scan',begin=params['name']=='guard_begin', **args)
        return {'content': [], 'structuredContent': data}
    raise LookupError


def serve():
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or 'id' not in message:
                continue
        except ValueError:
            continue
        resp = dict(jsonrpc='2.0', id=message['id'])
        try:
            resp['result'] = dispatch(message.get('method'), message.get('params') or {})
        except LookupError:
            resp['error'] = {'code': -32601, 'message': 'Unknown method or resource'}
        except Exception:
            resp['error'] = {'code': -32603, 'message': 'Local statistics unavailable'}
        print(json.dumps(resp, ensure_ascii=False, separators=(',', ':')), flush=True)


if __name__ == '__main__':
    serve()
