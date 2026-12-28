#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HomeProxy smart-node dashboard: HTTP server + background scheduler."""

import json
import mimetypes
import os
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import collector
import hp_core as hc

APP_DIR = hc.APP_DIR
DASH_DIR = os.path.join(APP_DIR, 'dashboard')
HTTP_PORT = int(os.environ.get('HP_HTTP_PORT', '8666'))

REGION_MAP = [
    ('香港', 'HK', '香港', '🇭🇰'), ('icable', 'HK', '香港', '🇭🇰'), ('hkt', 'HK', '香港', '🇭🇰'),
    ('hkbn', 'HK', '香港', '🇭🇰'), ('hgc', 'HK', '香港', '🇭🇰'),
    ('台湾', 'TW', '台湾', '🇹🇼'), ('taiwan', 'TW', '台湾', '🇹🇼'),
    ('日本', 'JP', '日本', '🇯🇵'), ('东京', 'JP', '日本', '🇯🇵'), ('大阪', 'JP', '日本', '🇯🇵'),
    ('jp', 'JP', '日本', '🇯🇵'),
    ('新加坡', 'SG', '新加坡', '🇸🇬'), ('sg', 'SG', '新加坡', '🇸🇬'),
    ('美国', 'US', '美国', '🇺🇸'), ('us', 'US', '美国', '🇺🇸'), ('gcp', 'US', '美国', '🇺🇸'),
    ('韩国', 'KR', '韩国', '🇰🇷'), ('seoul', 'KR', '韩国', '🇰🇷'), ('kr', 'KR', '韩国', '🇰🇷'),
    ('英国', 'GB', '英国', '🇬🇧'), ('伦敦', 'GB', '英国', '🇬🇧'), ('uk', 'GB', '英国', '🇬🇧'),
    ('德国', 'DE', '德国', '🇩🇪'), ('de', 'DE', '德国', '🇩🇪'),
    ('法国', 'FR', '法国', '🇫🇷'), ('fr', 'FR', '法国', '🇫🇷'),
    ('荷兰', 'NL', '荷兰', '🇳🇱'), ('nl', 'NL', '荷兰', '🇳🇱'),
    ('加拿大', 'CA', '加拿大', '🇨🇦'), ('ca', 'CA', '加拿大', '🇨🇦'),
    ('土耳其', 'TR', '土耳其', '🇹🇷'),
    ('马来西亚', 'MY', '马来西亚', '🇲🇾'),
    ('菲律宾', 'PH', '菲律宾', '🇵🇭'),
]


def region_of(label):
    if not label:
        return {'code': '', 'name': '', 'flag': '🌐'}
    s = label.strip().lower()
    for token, code, name, flag in REGION_MAP:
        if token.lower() in s:
            return {'code': code, 'name': name, 'flag': flag}
    return {'code': '', 'name': '', 'flag': '🌐'}


def node_card(ns, is_current=False, settings=None):
    if not ns:
        return None
    if settings is None:
        settings = hc.get_config()
    target_urls = {t.get('key'): t.get('url') for t in (settings.get('siteTargets') or [])}
    filtered_site = {}
    for k, v in (ns.get('siteLatency') or {}).items():
        if isinstance(v, dict) and k in target_urls and v.get('url') == target_urls[k]:
            filtered_site[k] = v
    label = (ns.get('label') or ns.get('id') or '').strip()
    region = region_of(label)
    return {
        'id': ns.get('id'),
        'label': label,
        'region': region,
        'type': ns.get('type'),
        'server': ns.get('server'),
        'port': ns.get('port'),
        'score': ns.get('score'),
        'grade': ns.get('grade'),
        'state': ns.get('state') or 'untested',
        'latency': ns.get('latency'),
        'jitter': ns.get('jitter'),
        'tcpLatency': ns.get('tcpLatency'),
        'tcpLatencyOk': bool(ns.get('tcpLatencyOk')),
        'tcpLatencyAt': ns.get('tcpLatencyAt'),
        'tcpJitter': ns.get('tcpJitter'),
        'tcpJitterOk': bool(ns.get('tcpJitterOk')),
        'tcpLatencySmooth': ns.get('tcpLatencySmooth'),
        'tcpJitterSmooth': ns.get('tcpJitterSmooth'),
        'tcpSmoothLatencyCount': ns.get('tcpSmoothLatencyCount') or 0,
        'tcpSmoothJitterCount': ns.get('tcpSmoothJitterCount') or 0,
        'tcpAttempts': ns.get('tcpAttempts') or [],
        'tcpSuccesses': ns.get('tcpSuccesses'),
        'tcpAttemptCount': ns.get('tcpAttemptCount'),
        'tcpTimeoutMs': ns.get('tcpTimeoutMs'),
        'availability': ns.get('availability'),
        'checks': ns.get('checks') or 0,
        'success': ns.get('success') or 0,
        'failed': ns.get('failed') or 0,
        'lastAt': ns.get('lastAt'),
        'lastOK': ns.get('lastOK'),
        'download': ns.get('download'),
        'downloadAt': ns.get('downloadAt'),
        'downloadFailed': bool(ns.get('downloadFailed')),
        'provisional': bool(ns.get('provisional')),
        'components': ns.get('components'),
        'siteLatency': filtered_site,
        'bwTier': hc.bandwidth_tier(ns),
        'isCurrent': bool(is_current),
    }


def ensure_state_baseline():
    sections, nodes = hc.parse_homeproxy_uci()
    if not nodes:
        return

    def init(state):
        state.setdefault('nodes', {})
        valid = set()
        for n in nodes:
            nid = n['id']
            valid.add(nid)
            ns = state['nodes'].get(nid) or {}
            ns.setdefault('samples', [])
            ns.setdefault('bwSamples', [])
            ns.setdefault('download', None)
            ns.setdefault('downloadAt', None)
            ns.setdefault('downloadFailed', False)
            ns['id'] = nid
            ns['label'] = (n['opts'].get('label') or nid).strip()
            ns['type'] = n['opts'].get('type')
            ns['server'] = n['opts'].get('address')
            ns['port'] = hc.opt_int(n['opts'], 'port')
            state['nodes'][nid] = ns
        for old in list(state['nodes'].keys()):
            if old not in valid:
                del state['nodes'][old]
        hc.sync_current_with_uci(state, sections)
        state['summary'] = hc.compute_subscription_summary(state, hc.get_config())
    hc.mutate_state(init)


UCI_SYNC_SIG = None


def ensure_nodes_synced(force=False):
    """Watch HomeProxy UCI file changes and refresh node list / summary immediately."""
    global UCI_SYNC_SIG
    try:
        st = os.stat(hc.UCI_PATH)
        sig = (st.st_mtime_ns, st.st_size)
    except Exception:
        return
    if not force and sig == UCI_SYNC_SIG:
        return
    sections, nodes = hc.parse_homeproxy_uci()
    if not nodes:
        return
    def _sync(state):
        hc.sync_nodes_with_uci(state, sections, nodes)
        state['summary'] = hc.compute_subscription_summary(state, hc.get_config())
    hc.mutate_state(_sync)
    UCI_SYNC_SIG = sig


def build_overview():
    ensure_nodes_synced()
    settings = hc.get_config()
    state = hc.load_state()
    rt = collector.snapshot()
    nodes = state.get('nodes', {})
    cur = state.get('current') or {}
    cur_id = cur.get('id')
    cur_ns = nodes.get(cur_id)
    current = node_card(cur_ns, True)
    if current is None:
        current = {
            'id': cur_id or '',
            'label': cur.get('label') or (cur_id or '未选择'),
            'region': region_of(cur.get('label') or ''),
            'state': 'unknown',
            'score': None,
            'grade': None,
            'latency': None,
            'jitter': None,
            'tcpLatency': None,
            'tcpLatencyOk': False,
            'tcpLatencyAt': None,
            'tcpJitter': None,
            'tcpJitterOk': False,
            'tcpLatencySmooth': None,
            'tcpJitterSmooth': None,
            'tcpSmoothLatencyCount': 0,
            'tcpSmoothJitterCount': 0,
            'tcpAttempts': [],
            'availability': None,
            'download': None,
            'provisional': False,
            'isCurrent': True,
        }
    current.update({
        'since': cur.get('since'),
        'manual': bool(cur.get('manual')),
        'reason': cur.get('reason'),
    })
    # alternatives: top healthy candidates excluding current
    pool = hc.best_candidates(state)
    if not pool:
        pool = [ns for ns in nodes.values() if ns.get('score') is not None]
    pool = sorted(pool, key=hc.selection_sort_key)
    alternatives = [node_card(ns) for ns in pool if ns.get('id') != cur_id][:3]
    summary = state.get('summary')
    if not summary:
        summary = hc.compute_subscription_summary(state, settings)
    site_payload = current_site_payload()
    hp = rt.get('homeproxy') or {'running': False, 'pid': None, 'uptimeSec': None}
    probe_running = hc.probe_is_running() or bool(state.get('probeRunning'))
    now = hc.now_ms()
    return {
        'now': now,
        'service': {
            'homeproxyRunning': bool(hp.get('running')),
            'homeproxyPid': hp.get('pid'),
            'homeproxyUptimeSec': hp.get('uptimeSec'),
            'probeRunning': probe_running,
            'autoSelect': bool(settings.get('autoSelect')),
        },
        'settings': settings,
        'current': current,
        'alternatives': alternatives,
        'summary': summary,
        'site': site_payload,
        'wan': rt.get('wan') or {},
        'proxyTraffic': rt.get('proxyTraffic') or {'up': 0, 'down': 0},
        'connections': {
            'count': (rt.get('connections') or {}).get('count', 0),
            'downloadTotal': (rt.get('connections') or {}).get('downloadTotal', 0),
            'uploadTotal': (rt.get('connections') or {}).get('uploadTotal', 0),
        },
        'speedHistory': rt.get('speedHistory') or [],
        'traffic': rt.get('traffic') or collector.get_traffic_series(),
        'topChains': rt.get('topChains') or [],
        'exit': rt.get('exit') or {},
        'network': rt.get('network') or {},
        'lastProbe': state.get('lastProbe') or {},
        'lastSwitch': state.get('lastSwitch'),
        'events': (state.get('events') or [])[-80:],
        'flight': rt.get('flight') or {},
    }


def build_nodes():
    ensure_nodes_synced()
    state = hc.load_state()
    settings = hc.get_config()
    cur_id = (state.get('current') or {}).get('id')
    nodes = []
    for ns in state.get('nodes', {}).values():
        card = node_card(ns, is_current=(ns.get('id') == cur_id), settings=settings)
        nodes.append(card)
    nodes.sort(key=lambda n: (
        -(n['score'] if n['score'] is not None else -1),
        n['state'] != 'healthy',
        n['latency'] if n['latency'] is not None else 999999,
        n['label'],
    ))
    summary = state.get('summary') or hc.compute_subscription_summary(state, settings)
    return {
        'now': hc.now_ms(),
        'nodes': nodes,
        'history': state.get('history') or [],
        'summary': summary,
        'currentId': cur_id,
        'current': state.get('current') or {},
        'lastSwitch': state.get('lastSwitch'),
        'settings': settings,
        'probeRunning': hc.probe_is_running() or bool(state.get('probeRunning')),
    }


def build_connections():
    rt = collector.snapshot()
    conns = rt.get('connections') or {}
    return {
        'now': hc.now_ms(),
        'count': conns.get('count', 0),
        'downloadTotal': conns.get('downloadTotal', 0),
        'uploadTotal': conns.get('uploadTotal', 0),
        'connections': conns.get('list') or [],
        'topDevices': rt.get('topDevices') or [],
        'topHosts': rt.get('topHosts') or [],
        'topChains': rt.get('topChains') or [],
        'homeproxy': rt.get('homeproxy') or {},
    }


def build_site():
    return current_site_payload()


def current_site_payload():
    """Configured 4-site latencies for the currently selected node (measured via probe Clash API)
    plus the router <-> node TCP handshake latency."""
    settings = hc.get_config()
    state = hc.load_state()
    cur_id = (state.get('current') or {}).get('id')
    ns = (state.get('nodes') or {}).get(cur_id) or {}
    label = (ns.get('label') or (state.get('current') or {}).get('label') or '').strip()
    node_text = ('HomeProxy → ' + label) if label else 'HomeProxy'
    targets = settings.get('siteTargets') or []
    sl = ns.get('siteLatency') or {}
    sh = ns.get('siteHistory') or {}
    sites = []
    history = {}
    tested = 0
    for t in targets:
        key = t.get('key')
        ent = sl.get(key) or {}
        if not isinstance(ent, dict) or ent.get('url') != t.get('url'):
            ent = {}
        ms = ent.get('ms')
        ok = bool(ent.get('ok')) and ms is not None
        at = int(ent.get('at') or 0)
        if at > tested:
            tested = at
        err = None
        if at and not ok:
            err = '未测' if ent.get('skipped') else '访问超时或失败'
        elif not at:
            err = '等待下一次节点探测'
        sites.append({
            'id': key,
            'name': t.get('name') or key,
            'url': t.get('url'),
            'ms': ms,
            'ok': ok,
            'error': err,
            'at': at,
            'node': node_text,
        })
        hist = []
        if ent:
            for pt in (sh.get(key) or []):
                if isinstance(pt, list) and len(pt) == 2:
                    hist.append({'at': pt[0], 'delay': pt[1], 'node': node_text})
        history[key] = hist[-36:]
    return {
        'now': hc.now_ms(),
        'sites': sites,
        'history': history,
        'testedAt': tested,
        'nodeLabel': node_text,
        'currentId': cur_id,
        'tcpLatency': ns.get('tcpLatency'),
        'tcpLatencyOk': bool(ns.get('tcpLatencyOk')),
        'tcpLatencyAt': ns.get('tcpLatencyAt'),
        'tcpJitter': ns.get('tcpJitter'),
        'tcpJitterOk': bool(ns.get('tcpJitterOk')),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = 'HomeProxyControl/1.0'

    def log_message(self, fmt, *args):
        # keep container logs quiet for normal 2-second polling requests
        pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _send_file(self, path):
        if not os.path.isfile(path):
            self._send_json({'error': 'not found'}, 404)
            return
        ctype = mimetypes.guess_type(path)[0] or 'application/octet-stream'
        if ctype.startswith('text/') or ctype in ('application/javascript', 'application/json'):
            ctype += '; charset=utf-8'
        try:
            with open(path, 'rb') as f:
                body = f.read()
        except Exception:
            self._send_json({'error': 'read failed'}, 500)
            return
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == '/api/overview':
                return self._send_json(build_overview())
            if path == '/api/nodes':
                return self._send_json(build_nodes())
            if path == '/api/connections':
                return self._send_json(build_connections())
            if path == '/api/site':
                return self._send_json(build_site())
            if path == '/api/health':
                return self._send_json({'ok': True, 'now': hc.now_ms()})
            if path in ('/', '/index.html'):
                return self._send_file(os.path.join(DASH_DIR, 'index.html'))
            if path == '/app.js':
                return self._send_file(os.path.join(DASH_DIR, 'app.js'))
            if path == '/style.css':
                return self._send_file(os.path.join(DASH_DIR, 'style.css'))
            if path == '/theme.css':
                return self._send_file(os.path.join(DASH_DIR, 'theme.css'))
            if path.startswith('/vendor/'):
                rel = os.path.normpath(path[len('/vendor/'):])
                if rel.startswith('..') or os.path.isabs(rel):
                    return self._send_json({'error': 'bad path'}, 400)
                return self._send_file(os.path.join(DASH_DIR, 'vendor', rel))
            if path.startswith('/static/'):
                rel = os.path.normpath(path[len('/static/'):])
                if rel.startswith('..') or os.path.isabs(rel):
                    return self._send_json({'error': 'bad path'}, 400)
                return self._send_file(os.path.join(DASH_DIR, rel))
            return self._send_json({'error': 'not found'}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._send_json({'error': str(e)}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length > 0 else b''
        try:
            body = json.loads(raw.decode('utf-8')) if raw else {}
        except Exception:
            body = {}
        try:
            if path == '/api/action/probe':
                if hc.probe_is_running():
                    return self._send_json({'ok': False, 'error': '节点探测正在进行中'})
                started = hc.trigger_probe_async('manual')
                return self._send_json({'ok': started, 'started': started})
            if path == '/api/action/select':
                node_id = body.get('id') or urllib.parse.parse_qs(parsed.query).get('id', [''])[0]
                if not node_id:
                    return self._send_json({'ok': False, 'error': '缺少节点 id'}, 400)
                if hc.probe_is_running():
                    return self._send_json({'ok': False, 'error': '节点探测进行中，请稍后再切换'})
                ok, msg = hc.switch_node_manual(node_id)
                return self._send_json({'ok': ok, 'message': msg, 'id': node_id})
            if path == '/api/action/settings':
                before = hc.get_config()
                probe_sec = body.get('probeIntervalSec', before.get('probeIntervalSec'))
                window_min = body.get('scoreWindowMinutes', before.get('scoreWindowMinutes'))
                try:
                    probe_sec = int(float(probe_sec))
                    window_min = int(float(window_min))
                except Exception:
                    return self._send_json({'ok': False, 'error': '探测间隔或评分窗口格式不正确'})
                if probe_sec < 60 or probe_sec > 14400:
                    return self._send_json({'ok': False, 'error': '探测间隔必须在 1～240 分钟之间'})
                if window_min < 5 or window_min > 720:
                    return self._send_json({'ok': False, 'error': '评分窗口必须在 5～720 分钟之间（最大 12 小时）'})
                max_probe_min = max(1, window_min // 3)
                if probe_sec > window_min * 60 // 3:
                    return self._send_json({
                        'ok': False,
                        'error': '探测间隔不能超过评分窗口的 1/3（评分窗口 %d 分钟，探测间隔最多 %d 分钟）' % (window_min, max_probe_min)
                    })
                cfg = hc.save_config(body)
                weights_changed = before.get('scoreWeights') != cfg.get('scoreWeights')
                before_urls = {t.get('key'): t.get('url') for t in (before.get('siteTargets') or [])}
                changed_keys = []
                for t in (cfg.get('siteTargets') or []):
                    if before_urls.get(t.get('key')) != t.get('url'):
                        changed_keys.append(t.get('key'))
                triggered = False
                if changed_keys:
                    def clear_site(state):
                        for ns in state.get('nodes', {}).values():
                            sl = ns.get('siteLatency')
                            sh = ns.get('siteHistory')
                            if isinstance(sl, dict):
                                for k in changed_keys:
                                    sl.pop(k, None)
                            if isinstance(sh, dict):
                                for k in changed_keys:
                                    sh.pop(k, None)
                        hc.add_event(state, 'probe', '站点延迟地址已变更，清除旧数据并重新探测')
                    hc.mutate_state(clear_site)
                    if not hc.probe_is_running():
                        triggered = hc.trigger_probe_async('站点配置变更')
                if weights_changed or changed_keys:
                    def recompute_scores(state):
                        hc.recompute_all_scores(state, cfg)
                    hc.mutate_state(recompute_scores)
                return self._send_json({'ok': True, 'settings': cfg, 'siteProbeTriggered': triggered,
                                        'weightsChanged': weights_changed})
            if path == '/api/action/probe-now-sync':
                res = hc.run_probe('manual')
                return self._send_json(res)
            return self._send_json({'error': 'not found'}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._send_json({'ok': False, 'error': str(e)}, 500)


def probe_scheduler():
    # wait a little for service startup
    time.sleep(2.0)
    while True:
        try:
            settings = hc.get_config()
            interval_ms = int(settings.get('probeIntervalSec', 300)) * 1000
            state = hc.load_state()
            last_started = int((state.get('lastProbe') or {}).get('startedAt') or 0)
            busy = hc.probe_is_running() or bool(state.get('probeRunning'))
            if not busy and hc.now_ms() - last_started >= interval_ms:
                hc.trigger_probe_async('定时探测')
        except Exception:
            traceback.print_exc()
        time.sleep(2.0)


def main():
    hc.ensure_dirs()
    hc.TRAFFIC_SINK = collector.add_external_traffic
    ensure_state_baseline()
    # Recover from a container restart during an in-flight probe.
    def _recover_probe(state):
        state['probeRunning'] = False
        lp = state.get('lastProbe') or {}
        if lp and not lp.get('finishedAt'):
            lp['finishedAt'] = hc.now_ms()
            lp['ok'] = False
            lp['error'] = '服务重启导致探测中断'
            state['lastProbe'] = lp
    hc.mutate_state(_recover_probe)
    # Re-apply the current score weights/formula to existing samples after start/upgrade.
    hc.mutate_state(lambda state: hc.recompute_all_scores(state, hc.get_config()))
    collector.start()
    threading.Thread(target=probe_scheduler, name='hp-probe-scheduler', daemon=True).start()
    server = ThreadingHTTPServer(('0.0.0.0', HTTP_PORT), Handler)
    print('HomeProxy Control listening on :%d' % HTTP_PORT, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
