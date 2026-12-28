#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Core control logic for HomeProxy smart node scoring and selection.

Runs inside a small Docker container with the host root bind-mounted at /host.
It reads the HomeProxy UCI configuration from the host, runs a temporary
sing-box probe instance for latency/jitter/bandwidth measurement, stores
rolling node quality state, and switches HomeProxy's main node when needed.
"""

import concurrent.futures
import json
import math
import os
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HOST_ROOT = os.environ.get('HP_HOST_ROOT', '/host')
APP_DIR = os.environ.get('HP_APP_DIR', '/app')
def _detect_host_app_dir():
    env_path = os.environ.get('HP_HOST_APP_PATH')
    if env_path:
        return env_path
    for cand in ('/opt/homeproxy-switch', '/opt/homeproxy-control'):
        if os.path.isdir(os.path.join(HOST_ROOT, cand.lstrip('/'))):
            return cand
    return '/opt/homeproxy-switch'

HOST_APP_DIR = _detect_host_app_dir()
DATA_DIR = os.path.join(APP_DIR, 'data')
VAR_DIR = os.path.join(APP_DIR, 'var')
STATE_PATH = os.path.join(DATA_DIR, 'state.json')
CONFIG_PATH = os.path.join(DATA_DIR, 'config.json')
TRAFFIC_PATH = os.path.join(DATA_DIR, 'traffic.json')
RUNTIME_PATH = os.path.join(DATA_DIR, 'runtime.json')
UCI_PATH = os.path.join(HOST_ROOT, 'etc/config/homeproxy')
PROBE_CONFIG_PATH = os.path.join(VAR_DIR, 'probe-config.json')
PROBE_CONFIG_HOST_PATH = HOST_APP_DIR + '/var/probe-config.json'
PROBE_DATA_HOST_PATH = HOST_APP_DIR + '/var/probe-data'
PROBE_LOG_PATH = os.path.join(VAR_DIR, 'probe.log')
PROBE_PORTS_PATH = os.path.join(VAR_DIR, 'probe-ports.json')

CLASH_API = 'http://127.0.0.1:9096'
PROBE_API = 'http://127.0.0.1:19096'
PROBE_SECRET = 'hp-probe'
PROBE_PORT_BASE = 19300
TCP_HANDSHAKE_TIMEOUT_MS = 3000
TCP_HANDSHAKE_ATTEMPTS = 3
TCP_HANDSHAKE_GAP_SEC = 0.1
TCP_HANDSHAKE_HISTORY_MINUTES = 60

CHROOT_BIN = shutil.which('chroot') or '/usr/sbin/chroot'
STATE_LOCK = threading.RLock()
PROBE_LOCK = threading.Lock()
TRAFFIC_SINK = None

DEFAULT_SITE_TARGETS = [
    {'key': 'google', 'name': 'Google', 'url': 'https://www.google.com/favicon.ico'},
    {'key': 'github', 'name': 'GitHub', 'url': 'https://github.com/favicon.ico'},
    {'key': 'facebook', 'name': 'Facebook', 'url': 'https://www.facebook.com/favicon.ico'},
    {'key': 'youtube', 'name': 'YouTube', 'url': 'https://www.youtube.com/favicon.ico'},
]

DEFAULT_SCORE_WEIGHTS = {
    'handshake': 30,
    'handshakeJitter': 30,
    'siteLatency': 20,
    'download': 20,
}
SCORE_WEIGHT_KEYS = ('handshake', 'handshakeJitter', 'siteLatency', 'download')

LEGACY_SITE_KEYS = {'cn1', 'cn2', 'intl1', 'intl2'}
STATE_SCHEMA_VERSION = 3
AVAIL_WINDOW_MINUTES = 24 * 60

DEFAULT_CONFIG = {
    'autoSelect': True,
    'probeIntervalSec': 1200,
    'scoreWindowMinutes': 60,
    'margin': 5,
    'minDwellSec': 600,
    'manualHoldSec': 3600,
    'bandwidthEnabled': True,
    'bandwidthIntervalHours': 6,
    'bandwidthCandidates': 6,
    'bandwidthSizeMB': 2,
    'bandwidthRetrySec': 1800,
    'siteTargets': DEFAULT_SITE_TARGETS,
    'scoreWeights': DEFAULT_SCORE_WEIGHTS,
    'siteProbeTimeoutMs': 5000,
    'siteTestIntervalSec': 60,
    'exitCheckIntervalSec': 600,
}


def now_ms():
    return int(time.time() * 1000)


def bandwidth_interval_sec(settings):
    try:
        hours = max(1, min(720, int(float(settings.get('bandwidthIntervalHours', 6)))))
    except Exception:
        hours = 6
    return hours * 3600


def bandwidth_size_bytes(settings):
    try:
        mb = max(1, min(10, int(float(settings.get('bandwidthSizeMB', 2)))))
    except Exception:
        mb = 2
    return mb * 1024 * 1024


def normalize_score_weights(weights):
    """Normalize the 4 scoring weights to integers summing to 100 (each 0..100)."""
    base = DEFAULT_SCORE_WEIGHTS
    src = weights if isinstance(weights, dict) else {}
    vals = {}
    for k in SCORE_WEIGHT_KEYS:
        raw = src.get(k)
        if raw is None and k == 'handshakeJitter':
            # Migrate the old site-jitter weight key.
            raw = src.get('siteJitter')
        if raw is None:
            raw = base[k]
        try:
            v = int(round(float(raw)))
        except Exception:
            v = base[k]
        vals[k] = max(0, min(100, v))
    if sum(vals.values()) <= 0:
        return dict(base)
    for _ in range(400):
        total = sum(vals.values())
        if total == 100:
            break
        if total < 100:
            cands = [k for k in SCORE_WEIGHT_KEYS if vals[k] < 100]
            if not cands:
                break
            k = max(cands, key=lambda kk: vals[kk])
            vals[k] += 1
        else:
            cands = [k for k in SCORE_WEIGHT_KEYS if vals[k] > 0]
            if not cands:
                break
            k = max(cands, key=lambda kk: vals[kk])
            vals[k] -= 1
    return vals


def clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def strip_none(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            v = strip_none(v)
            if v is None or v == '' or v == [] or v == {}:
                continue
            out[k] = v
        return out
    if isinstance(obj, list):
        return [strip_none(v) for v in obj if v is not None]
    return obj


def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(VAR_DIR, exist_ok=True)


def load_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    ensure_dirs()
    tmp = path + '.tmp.%d' % os.getpid()
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def _is_legacy_site_targets(targets):
    if not isinstance(targets, list):
        return False
    for t in targets:
        if not isinstance(t, dict):
            continue
        if t.get('scope') or t.get('key') in LEGACY_SITE_KEYS:
            return True
    return False


def normalize_site_targets(targets):
    """Keep exactly 4 targets (name + url); legacy domestic/international slots are dropped."""
    out = []
    src = targets if isinstance(targets, list) else []
    for i, base in enumerate(DEFAULT_SITE_TARGETS):
        t = src[i] if i < len(src) and isinstance(src[i], dict) else {}
        raw_url = str(t.get('url') or '').strip()
        if base['key'] == 'youtube' and (
                str(t.get('key') or '') == 'telegram' or 'telegram.org' in raw_url.lower()):
            out.append(dict(base))
            continue
        name = str(t.get('name') or base['name']).strip()[:40] or base['name']
        if not raw_url:
            url = base['url']
        else:
            # 用户填了地址就使用用户的值；缺协议时自动补 https://
            if not re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://', raw_url):
                raw_url = 'https://' + raw_url
            url = raw_url[:500]
        out.append({
            'key': base['key'],
            'name': name,
            'url': url,
        })
    return out


def get_config():
    cfg = dict(DEFAULT_CONFIG)
    stored = load_json(CONFIG_PATH, {})
    if isinstance(stored, dict):
        for k, v in stored.items():
            if k in cfg:
                cfg[k] = v
    raw_targets = cfg.get('siteTargets')
    if _is_legacy_site_targets(raw_targets):
        raw_targets = None
    cfg['siteTargets'] = normalize_site_targets(raw_targets)
    cfg['scoreWeights'] = normalize_score_weights(cfg.get('scoreWeights'))
    return cfg


def save_config(patch):
    cfg = get_config()
    for k, v in (patch or {}).items():
        if k not in DEFAULT_CONFIG:
            continue
        if k == 'siteTargets':
            cfg[k] = normalize_site_targets(v)
        elif k == 'scoreWeights':
            cfg[k] = normalize_score_weights(v)
        elif isinstance(DEFAULT_CONFIG[k], bool):
            cfg[k] = bool(v)
        elif isinstance(DEFAULT_CONFIG[k], int):
            try:
                cfg[k] = int(v)
            except Exception:
                pass
        elif isinstance(DEFAULT_CONFIG[k], float):
            try:
                cfg[k] = float(v)
            except Exception:
                pass
        else:
            cfg[k] = str(v)
    # sanity limits
    cfg['probeIntervalSec'] = max(60, min(14400, int(cfg['probeIntervalSec'])))  # 1 min ~ 4 h
    cfg['scoreWindowMinutes'] = max(5, min(720, int(cfg.get('scoreWindowMinutes', 60))))  # 5 min ~ 12 h
    cfg['margin'] = max(0.0, min(50.0, float(cfg['margin'])))
    cfg['minDwellSec'] = max(0, min(86400, int(cfg['minDwellSec'])))
    cfg['manualHoldSec'] = max(0, min(86400, int(cfg['manualHoldSec'])))
    cfg['bandwidthIntervalHours'] = max(1, min(720, int(float(cfg.get('bandwidthIntervalHours', 6)))))
    cfg['bandwidthCandidates'] = max(0, min(20, int(cfg['bandwidthCandidates'])))
    cfg['bandwidthSizeMB'] = max(1, min(10, int(float(cfg.get('bandwidthSizeMB', 2)))))
    cfg['bandwidthRetrySec'] = max(60, min(86400, int(cfg['bandwidthRetrySec'])))
    cfg['siteProbeTimeoutMs'] = max(1000, min(20000, int(cfg.get('siteProbeTimeoutMs', 5000))))
    cfg['scoreWeights'] = normalize_score_weights(cfg.get('scoreWeights'))
    cfg['siteTestIntervalSec'] = max(15, min(1800, int(cfg['siteTestIntervalSec'])))
    cfg['exitCheckIntervalSec'] = max(60, min(3600, int(cfg['exitCheckIntervalSec'])))
    save_json(CONFIG_PATH, cfg)
    return cfg


def load_state():
    state = load_json(STATE_PATH, None)
    if not isinstance(state, dict):
        state = {}
    state.setdefault('version', 1)
    state.setdefault('nodes', {})
    state.setdefault('history', [])
    state.setdefault('events', [])
    state.setdefault('current', {})
    state.setdefault('lastProbe', {})
    state.setdefault('lastSwitch', None)
    state.setdefault('hasProbed', False)
    state.setdefault('probeRunning', False)
    if state.get('schemaVersion') != STATE_SCHEMA_VERSION:
        # Probe model changed: latency now comes from 4 site targets (trimmed mean),
        # not from the old gstatic base probe. Drop stale samples/scores once.
        for ns in (state.get('nodes') or {}).values():
            if not isinstance(ns, dict):
                continue
            for key in ('samples', 'siteLatency', 'siteHistory',
                        'latency', 'jitter', 'checks', 'success', 'failed',
                        'failStreak', 'lastOK', 'lastAt', 'lastFailAt',
                        'availability', 'state', 'score', 'grade', 'components',
                        'provisional', 'scoreAt', 'tcpLatency', 'tcpLatencyOk', 'tcpLatencyAt',
                        'tcpJitter', 'tcpJitterOk', 'tcpAttempts', 'tcpSuccesses',
                        'tcpAttemptCount', 'tcpTimeoutMs', 'tcpHistory',
                        'tcpLatencySmooth', 'tcpJitterSmooth',
                        'tcpSmoothLatencyCount', 'tcpSmoothJitterCount'):
                ns.pop(key, None)
            ns['samples'] = []
        state['summary'] = None
        state['history'] = []
        state['hasProbed'] = False
        state['schemaVersion'] = STATE_SCHEMA_VERSION
    return state


def save_state(state):
    with STATE_LOCK:
        save_json(STATE_PATH, state)


def mutate_state(fn):
    with STATE_LOCK:
        state = load_state()
        fn(state)
        save_json(STATE_PATH, state)
        return state


def add_event(state, kind, msg, **extra):
    ev = {'at': now_ms(), 'kind': kind, 'msg': msg}
    ev.update(extra)
    events = state.setdefault('events', [])
    events.append(ev)
    if len(events) > 120:
        del events[:-120]


def parse_uci_value(s):
    try:
        parts = shlex.split(s, posix=True)
        return parts[0] if parts else ''
    except Exception:
        s = s.strip()
        if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
            return s[1:-1].replace("'\\''", "'")
        return s


def parse_homeproxy_uci():
    """Parse /etc/config/homeproxy into sections and node list."""
    sections = {}
    nodes = []
    current = None
    current_kind = None
    try:
        with open(UCI_PATH, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except Exception:
        return sections, nodes
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('config '):
            rest = line[len('config '):].strip()
            try:
                parts = shlex.split(rest)
            except Exception:
                parts = rest.split()
            if not parts:
                current = None
                continue
            stype = parts[0]
            sname = parts[1] if len(parts) > 1 else None
            if not sname:
                sname = '@%s[%d]' % (stype, len(nodes) if stype == 'node' else len(sections))
            current = {'_type': stype, '_name': sname, '_options': {}, '_lists': {}}
            current_kind = stype
            if stype == 'node':
                nodes.append({'id': sname, 'opts': current['_options']})
            else:
                sections[sname] = current
        elif current is not None and line.startswith('option '):
            rest = line[len('option '):].strip()
            try:
                parts = shlex.split(rest, posix=True)
            except Exception:
                parts = rest.split(None, 1)
            if len(parts) >= 1:
                key = parts[0]
                val = parts[1] if len(parts) > 1 else ''
                current['_options'][key] = val
        elif current is not None and line.startswith('list '):
            rest = line[len('list '):].strip()
            try:
                parts = shlex.split(rest, posix=True)
            except Exception:
                parts = rest.split(None, 1)
            if len(parts) >= 1:
                key = parts[0]
                val = parts[1] if len(parts) > 1 else ''
                current['_lists'].setdefault(key, []).append(val)
        elif current is not None and line.startswith('option'):
            pass
    return sections, nodes


def opt_str(opts, key, default=None):
    v = opts.get(key)
    if v is None or v == '' or v == 'nil':
        return default
    return v


def opt_int(opts, key, default=None):
    v = opt_str(opts, key)
    if v is None:
        return default
    try:
        return int(v)
    except Exception:
        return default


def opt_bool(opts, key):
    return opts.get(key) == '1'


def build_consumer_outbound(node_id, opts, self_mark=None):
    """Convert HomeProxy UCI node options to a sing-box outbound object."""
    ntype = opt_str(opts, 'type')
    if not ntype or ntype == 'wireguard':
        return None
    out = {
        'type': ntype,
        'tag': 'cfg-%s-out' % node_id,
        'server': opt_str(opts, 'address'),
        'server_port': opt_int(opts, 'port'),
    }
    if self_mark is not None:
        out['routing_mark'] = self_mark
    if ntype in ('vmess', 'vless'):
        out['uuid'] = opt_str(opts, 'uuid')
        if ntype == 'vmess':
            out['alter_id'] = opt_int(opts, 'vmess_alterid', 0)
            out['security'] = opt_str(opts, 'vmess_encrypt', 'auto')
            if opt_bool(opts, 'vmess_global_padding'):
                out['global_padding'] = True
            if opt_bool(opts, 'vmess_authenticated_length'):
                out['authenticated_length'] = True
        if ntype == 'vless' and opt_str(opts, 'vless_flow'):
            out['flow'] = opt_str(opts, 'vless_flow')
    elif ntype in ('trojan', 'hysteria2', 'tuic', 'shadowsocks', 'socks', 'http', 'ssh'):
        if ntype == 'shadowsocks':
            out['method'] = opt_str(opts, 'shadowsocks_encrypt_method')
            out['password'] = opt_str(opts, 'password')
            if opt_str(opts, 'shadowsocks_plugin'):
                out['plugin'] = opt_str(opts, 'shadowsocks_plugin')
                if opt_str(opts, 'shadowsocks_plugin_opts'):
                    out['plugin_opts'] = opt_str(opts, 'shadowsocks_plugin_opts')
        elif ntype == 'trojan':
            out['password'] = opt_str(opts, 'password')
        elif ntype == 'hysteria2':
            out['password'] = opt_str(opts, 'password')
            if opt_str(opts, 'hysteria_hopping_port'):
                out['server_ports'] = [opt_str(opts, 'hysteria_hopping_port')]
            if opt_str(opts, 'hysteria_hop_interval'):
                out['hop_interval'] = opt_str(opts, 'hysteria_hop_interval') + 's'
            if opt_int(opts, 'hysteria_up_mbps') is not None:
                out['up_mbps'] = opt_int(opts, 'hysteria_up_mbps')
            if opt_int(opts, 'hysteria_down_mbps') is not None:
                out['down_mbps'] = opt_int(opts, 'hysteria_down_mbps')
            if opt_str(opts, 'hysteria_obfs_type'):
                out['obfs'] = {
                    'type': opt_str(opts, 'hysteria_obfs_type'),
                    'password': opt_str(opts, 'hysteria_obfs_password'),
                }
            elif opt_str(opts, 'hysteria_obfs_password'):
                out['obfs'] = opt_str(opts, 'hysteria_obfs_password')
        elif ntype == 'tuic':
            out['uuid'] = opt_str(opts, 'uuid')
            out['password'] = opt_str(opts, 'password')
            if opt_str(opts, 'tuic_congestion_control'):
                out['congestion_control'] = opt_str(opts, 'tuic_congestion_control')
            if opt_str(opts, 'tuic_udp_relay_mode'):
                out['udp_relay_mode'] = opt_str(opts, 'tuic_udp_relay_mode')
            if opt_bool(opts, 'tuic_udp_over_stream'):
                out['udp_over_stream'] = True
            if opt_bool(opts, 'tuic_enable_zero_rtt'):
                out['zero_rtt_handshake'] = True
        elif ntype in ('socks', 'http'):
            out['server_port'] = opt_int(opts, 'port')
            if opt_str(opts, 'username'):
                out['username'] = opt_str(opts, 'username')
            if opt_str(opts, 'password'):
                out['password'] = opt_str(opts, 'password')
            if ntype == 'socks' and opt_str(opts, 'socks_version'):
                try:
                    out['version'] = int(opt_str(opts, 'socks_version'))
                except Exception:
                    pass
        elif ntype == 'ssh':
            out['user'] = opt_str(opts, 'username')
            out['password'] = opt_str(opts, 'password')
            if opt_str(opts, 'ssh_priv_key'):
                out['private_key'] = opt_str(opts, 'ssh_priv_key')
            if opt_str(opts, 'ssh_priv_key_pp'):
                out['private_key_passphrase'] = opt_str(opts, 'ssh_priv_key_pp')
    else:
        # Let sing-box validate unknown types if they match built-in outbounds.
        pass

    if opt_str(opts, 'packet_encoding'):
        out['packet_encoding'] = opt_str(opts, 'packet_encoding')
    if opt_bool(opts, 'tcp_fast_open'):
        out['tcp_fast_open'] = True
    if opt_bool(opts, 'tcp_multi_path'):
        out['tcp_multi_path'] = True
    if opt_bool(opts, 'udp_fragment'):
        out['udp_fragment'] = True
    if opt_bool(opts, 'multiplex') or opts.get('multiplex') == '1':
        mux = {'enabled': True}
        if opt_str(opts, 'multiplex_protocol'):
            mux['protocol'] = opt_str(opts, 'multiplex_protocol')
        for a, b in (('multiplex_max_connections', 'max_connections'),
                     ('multiplex_min_streams', 'min_streams'),
                     ('multiplex_max_streams', 'max_streams')):
            if opt_str(opts, a):
                try:
                    mux[b] = int(opt_str(opts, a))
                except Exception:
                    pass
        if opt_bool(opts, 'multiplex_padding'):
            mux['padding'] = True
        if opts.get('multiplex_brutal') == '1':
            mux['brutal'] = {
                'enabled': True,
                'up_mbps': opt_int(opts, 'multiplex_brutal_up', 0),
                'down_mbps': opt_int(opts, 'multiplex_brutal_down', 0),
            }
        out['multiplex'] = mux

    if opt_bool(opts, 'tls'):
        tls = {'enabled': True}
        if opt_str(opts, 'tls_sni'):
            tls['server_name'] = opt_str(opts, 'tls_sni')
        if opt_bool(opts, 'tls_insecure'):
            tls['insecure'] = True
        if opt_str(opts, 'tls_alpn'):
            tls['alpn'] = opt_str(opts, 'tls_alpn').split(',')
        if opt_str(opts, 'tls_min_version'):
            tls['min_version'] = opt_str(opts, 'tls_min_version')
        if opt_str(opts, 'tls_max_version'):
            tls['max_version'] = opt_str(opts, 'tls_max_version')
        if opt_str(opts, 'tls_cert_path'):
            tls['certificate_path'] = opt_str(opts, 'tls_cert_path')
        if opt_bool(opts, 'tls_ech'):
            ech = {'enabled': True}
            if opt_str(opts, 'tls_ech_config'):
                ech['config'] = opt_str(opts, 'tls_ech_config')
            if opt_str(opts, 'tls_ech_config_path'):
                ech['config_path'] = opt_str(opts, 'tls_ech_config_path')
            tls['ech'] = ech
        if opt_str(opts, 'tls_utls'):
            tls['utls'] = {'enabled': True, 'fingerprint': opt_str(opts, 'tls_utls')}
        if opt_bool(opts, 'tls_reality'):
            tls['reality'] = {
                'enabled': True,
                'public_key': opt_str(opts, 'tls_reality_public_key'),
                'short_id': opt_str(opts, 'tls_reality_short_id'),
            }
        out['tls'] = tls

    tr_type = opt_str(opts, 'transport')
    if tr_type:
        tr = {'type': tr_type}
        host = opt_str(opts, 'http_host') or opt_str(opts, 'httpupgrade_host')
        path = opt_str(opts, 'http_path') or opt_str(opts, 'ws_path')
        if host:
            tr['host'] = host
        if path:
            tr['path'] = path
        if opt_str(opts, 'ws_host'):
            tr['headers'] = {'Host': opt_str(opts, 'ws_host')}
        if opt_str(opts, 'http_method'):
            tr['method'] = opt_str(opts, 'http_method')
        if opt_str(opts, 'websocket_early_data'):
            try:
                tr['max_early_data'] = int(opt_str(opts, 'websocket_early_data'))
            except Exception:
                pass
        if opt_str(opts, 'websocket_early_data_header'):
            tr['early_data_header_name'] = opt_str(opts, 'websocket_early_data_header')
        if opt_str(opts, 'grpc_servicename'):
            tr['service_name'] = opt_str(opts, 'grpc_servicename')
        out['transport'] = tr

    return strip_none(out)


def write_probe_config(nodes, sections):
    """Write a temporary sing-box config containing all HomeProxy nodes."""
    infra = sections.get('infra', {}).get('_options', {})
    main_cfg = sections.get('config', {}).get('_options', {})
    self_mark = None
    if opt_str(infra, 'self_mark'):
        try:
            self_mark = int(opt_str(infra, 'self_mark'))
        except Exception:
            self_mark = None
    direct_out = {'type': 'direct', 'tag': 'direct-out'}
    if self_mark is not None:
        direct_out['routing_mark'] = self_mark
    outbounds = [direct_out]
    inbounds = []
    rules = []
    ports = {}
    idx = 0
    for n in nodes:
        out = build_consumer_outbound(n['id'], n['opts'], self_mark)
        if not out:
            continue
        outbounds.append(out)
        port = PROBE_PORT_BASE + idx
        idx += 1
        ports[n['id']] = port
        tag = 'bw-%s' % n['id']
        inbounds.append({
            'type': 'mixed',
            'tag': tag,
            'listen': '127.0.0.1',
            'listen_port': port,
        })
        rules.append({
            'inbound': [tag],
            'action': 'route',
            'outbound': out['tag'],
        })
    dns_host = opt_str(main_cfg, 'china_dns_server', '223.5.5.5')
    if not re.match(r'^[0-9a-fA-F:.]+$', dns_host or ''):
        dns_host = '223.5.5.5'
    cfg = {
        'log': {'level': 'error'},
        'dns': {
            'servers': [
                {'tag': 'local', 'type': 'udp', 'server': dns_host, 'detour': 'direct-out'},
            ],
        },
        'experimental': {
            'clash_api': {
                'external_controller': '127.0.0.1:19096',
                'secret': PROBE_SECRET,
                'default_mode': 'rule',
            },
        },
        'inbounds': inbounds,
        'outbounds': outbounds,
        'route': {
            'default_domain_resolver': {'server': 'local'},
            'rules': rules,
            'final': 'direct-out',
        },
    }
    ensure_dirs()
    save_json(PROBE_CONFIG_PATH, cfg)
    save_json(PROBE_PORTS_PATH, ports)
    return ports


def host_run(args, timeout=30):
    """Run a command inside the host root filesystem via chroot."""
    cmd = [CHROOT_BIN, HOST_ROOT, '/bin/sh', '-c', 'cd / && exec "$@"', 'sh'] + list(args)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 127, '', str(e))


def start_host_process(args, log_fd):
    """Start a host-root command in background, exec-style (single pid)."""
    cmd = [CHROOT_BIN, HOST_ROOT, '/bin/sh', '-c', 'cd / && exec "$@"', 'sh'] + list(args)
    return subprocess.Popen(cmd, stdout=log_fd, stderr=subprocess.STDOUT)


def stop_process(proc):
    if not proc:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
                proc.wait(timeout=2)
    except Exception:
        pass


def find_homeproxy_pid():
    proc_root = os.path.join(HOST_ROOT, 'proc')
    try:
        names = os.listdir(proc_root)
    except Exception:
        return None
    fallback = None
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, 'cmdline'), 'rb') as f:
                cmd = f.read().replace(b'\x00', b' ').decode('utf-8', 'ignore')
            if 'sing-box' in cmd and '/var/run/homeproxy/sing-box-c.json' in cmd:
                if cmd.strip().startswith('/usr/bin/sing-box '):
                    return int(name)
                if fallback is None:
                    fallback = int(name)
        except Exception:
            continue
    return fallback


def homeproxy_running():
    pid = find_homeproxy_pid()
    if pid:
        return True
    try:
        req = urllib.request.Request(CLASH_API + '/version', headers={'Authorization': 'Bearer '})
        with urllib.request.urlopen(req, timeout=1.0) as r:
            return r.status == 200
    except Exception:
        return False


def clash_get(path, timeout=2.0):
    try:
        with urllib.request.urlopen(CLASH_API + path, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8', 'ignore'))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def compute_node_score(ns, settings):
    """Recompute rolling metrics and score for one node dict in-place."""
    now = now_ms()
    window_minutes = int(settings.get('scoreWindowMinutes', 60))
    window_ms = window_minutes * 60 * 1000
    avail_window_ms = AVAIL_WINDOW_MINUTES * 60 * 1000
    samples = ns.get('samples') or []
    samples = [s for s in samples if isinstance(s, list) and len(s) == 2 and s[0] >= now - avail_window_ms]
    # keep 24h availability history; enough capacity for the shortest probe interval
    max_samples = max(24, int(AVAIL_WINDOW_MINUTES * 60 / max(30, settings['probeIntervalSec'])) + 10)
    if len(samples) > max_samples:
        samples = samples[-max_samples:]
    ns['samples'] = samples

    checks = len(samples)
    ok_samples = [s for s in samples if s[1] is not None]
    failures = checks - len(ok_samples)
    success = len(ok_samples)

    last_ok = bool(samples and samples[-1][1] is not None)
    fail_streak = 0
    for s in reversed(samples):
        if s[1] is None:
            fail_streak += 1
        else:
            break

    availability = round(success * 100.0 / checks, 1) if checks else None
    # Latency/jitter only use the newer score window; availability uses 24h.
    ok_lat = [s[1] for s in samples if s[0] >= now - window_ms and s[1] is not None]
    latency = round(float(statistics.median(ok_lat)), 1) if ok_lat else None
    if len(ok_lat) >= 3:
        # Median absolute deviation around the median latency: robust to a
        # short spike/regime change, measures regular latency dispersion.
        med = float(statistics.median(ok_lat))
        devs = [abs(v - med) for v in ok_lat]
        jitter = round(float(statistics.median(devs)), 1)
    else:
        jitter = None

    # Handshake latency/jitter are smoothed over the score window to avoid a
    # single probe round's transient TCP retransmission dominating the score.
    tcp_hist = ns.get('tcpHistory')
    if not isinstance(tcp_hist, list):
        tcp_hist = []
        if ns.get('tcpLatencyOk') and ns.get('tcpLatency') is not None:
            tcp_hist.append({
                'at': ns.get('tcpLatencyAt') or ns.get('lastAt') or now,
                'latency': float(ns.get('tcpLatency')),
                'jitter': float(ns.get('tcpJitter')) if ns.get('tcpJitterOk') and ns.get('tcpJitter') is not None else float(TCP_HANDSHAKE_TIMEOUT_MS),
                'ok': True,
            })
        ns['tcpHistory'] = tcp_hist
    hist_min_at = now - AVAIL_WINDOW_MINUTES * 60 * 1000
    tcp_hist = [h for h in tcp_hist if isinstance(h, dict) and float(h.get('at') or 0) >= hist_min_at]
    if len(tcp_hist) > 64:
        tcp_hist = tcp_hist[-64:]
    ns['tcpHistory'] = tcp_hist
    # Handshake smoothing is capped at 1 hour even if the score window is larger.
    tcp_hist_window_ms = min(window_ms, TCP_HANDSHAKE_HISTORY_MINUTES * 60 * 1000)
    recent_hist = [h for h in tcp_hist if float(h.get('at') or 0) >= now - tcp_hist_window_ms]
    lat_vals = [float(h['latency']) for h in recent_hist if h.get('latency') is not None]
    jit_vals = [float(h['jitter']) for h in recent_hist if h.get('jitter') is not None]
    if not lat_vals and ns.get('tcpLatencyOk') and ns.get('tcpLatency') is not None:
        lat_vals = [float(ns['tcpLatency'])]
    if not jit_vals and ns.get('tcpJitterOk') and ns.get('tcpJitter') is not None:
        jit_vals = [float(ns['tcpJitter'])]
    smooth_tcp_latency = round(float(statistics.median(lat_vals)), 1) if lat_vals else None
    smooth_tcp_jitter = round(float(statistics.median(jit_vals)), 1) if jit_vals else None

    if checks == 0:
        state = 'untested'
    elif fail_streak >= 2 or success == 0:
        state = 'down'
    elif last_ok and (availability or 0) >= 80:
        state = 'healthy'
    elif last_ok:
        state = 'degraded'
    else:
        state = 'down'

    bw = ns.get('download')
    bw_failed = bool(ns.get('downloadFailed'))
    provisional = True
    components = None
    score = None
    grade = None

    if state not in ('untested', 'down') and latency is not None:
        l_score = clamp(100.0 - 0.12 * max(0.0, latency - 80.0))
        tcp_latency = smooth_tcp_latency
        if ns.get('tcpLatencyOk') and tcp_latency is not None:
            t_score = clamp(100.0 - 0.24 * max(0.0, float(tcp_latency) - 40.0))
        else:
            t_score = 0.0
        tcp_jitter = smooth_tcp_jitter
        if tcp_jitter is not None:
            j_score = clamp(100.0 - 0.35 * float(tcp_jitter) - 0.008 * max(0.0, float(tcp_jitter) - 20.0) ** 2)
        elif ns.get('tcpAttempts'):
            # Fewer than 2 successful handshakes: no stable jitter measurement.
            j_score = 0.0
        else:
            # Legacy state before the first serial-handshake probe: neutral.
            j_score = 70.0
        if bw is not None and not bw_failed:
            # 5 Mbps = 0, 20 Mbps ~ 60, 50 Mbps+ = 100 (thresholds match Open-Box defaults)
            if float(bw) <= 5.0:
                d_score = 0.0
            else:
                d_score = clamp(100.0 * math.log(min(float(bw), 50.0) / 5.0) / math.log(10.0))
            provisional = False
        elif bw is not None and bw_failed:
            if float(bw) <= 5.0:
                d_score = 0.0
            else:
                d_score = clamp(100.0 * math.log(min(float(bw), 50.0) / 5.0) / math.log(10.0)) * 0.3
            provisional = False
        else:
            d_score = 88.0  # provisional bandwidth estimate, mirrors Open-Box unmeasured state
            provisional = True
        w = normalize_score_weights(settings.get('scoreWeights'))
        raw = (
            w['handshake'] * t_score
            + w['handshakeJitter'] * j_score
            + w['siteLatency'] * l_score
            + w['download'] * d_score
        ) / 100.0
        av = availability or 0.0
        factor = 1.0 if av >= 80 else (max(0.0, av) / 80.0) ** 1.5
        score = int(round(clamp(raw * factor, 0.0, 100.0)))
        grade = 'good' if score >= 70 else ('fair' if score >= 30 else 'poor')
        components = {
            'latency': round(l_score, 1),
            'jitter': round(j_score, 1),
            'download': round(d_score, 1),
            'handshake': round(t_score, 1),
        }

    ns.update({
        'checks': checks,
        'success': success,
        'failed': failures,
        'failStreak': fail_streak,
        'lastOK': last_ok,
        'availability': availability,
        'tcpLatencySmooth': smooth_tcp_latency,
        'tcpJitterSmooth': smooth_tcp_jitter,
        'tcpSmoothLatencyCount': len(lat_vals),
        'tcpSmoothJitterCount': len(jit_vals),
        # A down node (e.g. current handshake failed) must not show stale
        # window latency/jitter; keep the raw samples for recovery.
        'latency': latency if state != 'down' else None,
        'jitter': jitter if state != 'down' else None,
        'state': state,
        'score': score,
        'grade': grade,
        'provisional': provisional,
        'components': components,
        'scoreAt': ns.get('lastAt') if score is not None else None,
    })
    return ns


def recompute_all_scores(state, settings=None):
    settings = settings or get_config()
    for ns in state.get('nodes', {}).values():
        compute_node_score(ns, settings)
    state['summary'] = compute_subscription_summary(state, settings)
    return state


def compute_subscription_summary(state, settings):
    nodes = list(state.get('nodes', {}).values())
    total = len(nodes)
    usable = 0
    failed = 0
    assessed = 0
    total_checks = 0
    total_success = 0
    lat_sum = 0.0
    lat_n = 0
    jit_sum = 0.0
    jit_n = 0
    score_sum = 0.0
    for ns in nodes:
        st = ns.get('state')
        if st == 'down':
            failed += 1
        if ns.get('score') is not None:
            assessed += 1
            score_sum += ns['score']
        if st in ('healthy', 'degraded') and ns.get('score') is not None:
            usable += 1
        c = ns.get('checks') or 0
        total_checks += c
        total_success += ns.get('success') or 0
        if ns.get('latency') is not None:
            lat_sum += ns['latency']
            lat_n += 1
        if ns.get('jitter') is not None:
            jit_sum += ns['jitter']
            jit_n += 1
    measured_bw = [ns.get('download') for ns in nodes if ns.get('download') is not None and not ns.get('downloadFailed')]
    summary = {
        'total': total,
        'usable': usable,
        'failed': failed,
        'assessed': assessed,
        'unknown': max(0, total - assessed - failed),
        'checks': total_checks,
        'availability': round(total_success * 100.0 / total_checks, 2) if total_checks else None,
        'latency': round(lat_sum / lat_n, 1) if lat_n else None,
        'jitter': round(jit_sum / jit_n, 1) if jit_n else None,
        'download': round(max(measured_bw), 1) if measured_bw else None,
        'score': int(round(score_sum / assessed)) if assessed else None,
        'scoreStale': False,
    }
    return summary


def bandwidth_tier(ns):
    if ns.get('downloadFailed'):
        return 0
    if ns.get('download') is not None:
        return 2
    return 1


def selection_sort_key(ns):
    return (
        -(ns.get('score') if ns.get('score') is not None else -1),
        -bandwidth_tier(ns),
        ns.get('latency') if ns.get('latency') is not None else 999999,
        ns.get('label') or '',
    )


def best_candidates(state, include_non_healthy=False):
    nodes = state.get('nodes', {})
    healthy = [ns for ns in nodes.values() if ns.get('state') == 'healthy' and ns.get('score') is not None]
    if not healthy and include_non_healthy:
        healthy = [ns for ns in nodes.values() if ns.get('state') == 'degraded' and ns.get('score') is not None]
    return sorted(healthy, key=selection_sort_key)


def sync_current_with_uci(state, sections):
    main_node = sections.get('config', {}).get('_options', {}).get('main_node')
    cur = state.setdefault('current', {})
    if main_node and cur.get('id') != main_node:
        nodes = state.get('nodes', {})
        label = nodes.get(main_node, {}).get('label')
        if not label:
            for n in sections:
                pass
        cur['id'] = main_node
        cur['label'] = label or ('HomeProxy urltest' if main_node == 'urltest' else main_node)
        cur['since'] = now_ms()
        cur['manual'] = False
        cur['manualAt'] = 0
        cur['reason'] = '检测到 HomeProxy 配置变更'
    elif main_node is None:
        cur.setdefault('id', None)


def sync_nodes_with_uci(state, sections, nodes):
    """Merge current UCI node list into state: add new, refresh meta, remove deleted."""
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
        ns.setdefault('bwFailAt', 0)
        ns.setdefault('bwConsecutiveFails', 0)
        ns['id'] = nid
        ns['label'] = (n['opts'].get('label') or nid).strip()
        ns['type'] = n['opts'].get('type')
        ns['server'] = n['opts'].get('address')
        ns['port'] = opt_int(n['opts'], 'port')
        state['nodes'][nid] = ns
    removed = []
    for old in list(state['nodes'].keys()):
        if old not in valid:
            del state['nodes'][old]
            removed.append(old)
    sync_current_with_uci(state, sections)
    if removed:
        add_event(state, 'config', '检测到节点列表变化：移除 %d 个节点，当前 %d 个' % (len(removed), len(valid)))
    return removed


def do_switch_to(state, node_id, reason, manual=False):
    """Write UCI main_node and restart HomeProxy. Returns (ok, message)."""
    sections, nodes = parse_homeproxy_uci()
    node_map = {n['id']: n for n in nodes}
    if node_id not in node_map:
        return False, '节点不存在: %s' % node_id
    label = (node_map[node_id]['opts'].get('label') or node_id).strip()
    old = state.get('current', {})
    r = host_run(['/sbin/uci', '-q', 'set', 'homeproxy.config.main_node=%s' % node_id], timeout=15)
    if r.returncode != 0:
        return False, 'uci set 失败: %s' % (r.stderr or r.stdout or '').strip()
    r = host_run(['/sbin/uci', '-q', 'commit', 'homeproxy'], timeout=15)
    if r.returncode != 0:
        return False, 'uci commit 失败: %s' % (r.stderr or r.stdout or '').strip()
    restarted = False
    if homeproxy_running():
        r = host_run(['/etc/init.d/homeproxy', 'restart'], timeout=90)
        restarted = (r.returncode == 0)
        if not restarted:
            msg = (r.stderr or r.stdout or '').strip()
            # init scripts on OpenWrt can return non-zero from procd quirks; check actual state
            restarted = homeproxy_running()
            if not restarted:
                return False, 'HomeProxy 重启失败: %s' % msg[-300:]
    at = now_ms()
    old_id = old.get('id')
    old_score = state.get('nodes', {}).get(old_id, {}).get('score')
    new_ns = state.get('nodes', {}).get(node_id, {})
    state['current'] = {
        'id': node_id,
        'label': label,
        'since': at,
        'manual': bool(manual),
        'manualAt': at if manual else 0,
        'reason': reason,
    }
    state['lastSwitch'] = {
        'at': at,
        'from': old_id,
        'fromLabel': old.get('label'),
        'fromScore': old_score,
        'to': node_id,
        'toLabel': label,
        'toScore': new_ns.get('score'),
        'reason': reason,
        'manual': bool(manual),
    }
    add_event(state, 'switch', '%s → %s（%s）' % (old.get('label') or old_id or '无', label, reason),
              **{'from': old_id, 'to': node_id})
    return True, '已切换到 %s' % label


def auto_select(reason='auto-probe'):
    settings = get_config()
    sections, nodes = parse_homeproxy_uci()
    state = load_state()
    with STATE_LOCK:
        state = load_state()
        sync_current_with_uci(state, sections)
        cur = state.setdefault('current', {})
        cur_id = cur.get('id')
        cur_ns = state.get('nodes', {}).get(cur_id)
        now = now_ms()
        result = {'switched': False, 'reason': ''}

        healthy = best_candidates(state)
        degraded = best_candidates(state, include_non_healthy=True) if not healthy else []
        pool = healthy or degraded
        if not pool:
            result['reason'] = '暂无可用节点'
            save_json(STATE_PATH, state)
            return result
        best = pool[0]

        if not settings.get('autoSelect', True):
            save_json(STATE_PATH, state)
            result['reason'] = '自动优选已关闭'
            return result

        if best['id'] == cur_id and cur_ns and cur_ns.get('state') == 'healthy':
            save_json(STATE_PATH, state)
            result['reason'] = '当前节点已是最优'
            return result

        first_select = not state.get('hasProbed', False)
        manual_hold = bool(cur.get('manual')) and (now - int(cur.get('manualAt') or 0) < settings['manualHoldSec'] * 1000)

        # Hard failover: current node missing / down / no score
        must_switch = False
        switch_reason = reason
        if not cur_ns or cur_ns.get('state') == 'down' or cur_ns.get('score') is None:
            must_switch = True
            switch_reason = '当前节点不可用，自动故障转移'
        elif cur_ns.get('state') == 'degraded' and best.get('state') == 'healthy':
            must_switch = True
            switch_reason = '当前节点可用率偏低，自动切换'
        elif first_select and best['id'] != cur_id:
            must_switch = True
            switch_reason = '首次自动优选'
        elif not manual_hold and best['id'] != cur_id:
            cur_score = cur_ns.get('score') or 0
            best_score = best.get('score') or 0
            dwell_ok = (cur.get('since') or 0) == 0 or (now - int(cur.get('since') or now)) >= settings['minDwellSec'] * 1000
            score_gain = best_score - cur_score
            if dwell_ok and score_gain >= settings['margin']:
                must_switch = True
                switch_reason = '评分更优（%s 分 → %s 分）' % (cur_score, best_score)
        elif manual_hold:
            result['reason'] = '手动选择保持期内'

        if must_switch and best['id'] != cur_id:
            ok, msg = do_switch_to(state, best['id'], switch_reason, manual=False)
            result = {'switched': ok, 'reason': msg, 'nodeId': best['id']}
            if ok:
                state['hasProbed'] = True
        else:
            result['reason'] = result.get('reason') or '保持当前节点'
        save_json(STATE_PATH, state)
        return result


def switch_node_manual(node_id):
    sections, nodes = parse_homeproxy_uci()
    if node_id not in {n['id'] for n in nodes}:
        return False, '节点不存在'
    with STATE_LOCK:
        state = load_state()
        sync_current_with_uci(state, sections)
        ok, msg = do_switch_to(state, node_id, '手动切换', manual=True)
        save_json(STATE_PATH, state)
        return ok, msg


# ---------------------------------------------------------------------------
# Probe runner
# ---------------------------------------------------------------------------

def site_trimmed_delay(values):
    """Drop fastest and slowest of the site results, average the middle samples."""
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    if len(vals) >= 3:
        middle = vals[1:-1]
        return round(sum(middle) / len(middle), 1)
    return round(sum(vals) / len(vals), 1)


def _tcp_handshake_once(host, port, timeout_ms=TCP_HANDSHAKE_TIMEOUT_MS, mark=None):
    """Perform one real TCP 3-way handshake; return (ok, elapsed_ms)."""
    if not host or not port:
        return False, None
    timeout = max(0.2, float(timeout_ms) / 1000.0)
    try:
        infos = socket.getaddrinfo(str(host), int(port), type=socket.SOCK_STREAM)
    except Exception:
        infos = []
    seen = set()
    for family, socktype, proto, _canon, sockaddr in infos:
        key = (family, sockaddr)
        if key in seen:
            continue
        seen.add(key)
        s = None
        try:
            s = socket.socket(family, socktype, proto)
            if mark:
                # Bypass HomeProxy's own output redirect (it returns on self_mark),
                # otherwise ports like 443/8443 would be intercepted locally and
                # report a bogus ~0ms handshake time.
                try:
                    s.setsockopt(socket.SOL_SOCKET, getattr(socket, 'SO_MARK', 36), int(mark))
                except Exception:
                    pass
            s.settimeout(timeout)
            t0 = time.perf_counter()
            s.connect(sockaddr)
            dt = time.perf_counter() - t0
            return True, max(1, int(round(dt * 1000)))
        except Exception:
            continue
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    return False, None


def _tcp_handshake_serial(host, port, timeout_ms=TCP_HANDSHAKE_TIMEOUT_MS, mark=None,
                          attempts=TCP_HANDSHAKE_ATTEMPTS):
    """Always run all attempts serially; keep every result (ms or None for failure)."""
    vals = []
    attempts = max(1, int(attempts))
    for i in range(attempts):
        ok, ms = _tcp_handshake_once(host, port, timeout_ms, mark)
        vals.append(int(ms) if ok and ms is not None else None)
        if i + 1 < attempts:
            time.sleep(TCP_HANDSHAKE_GAP_SEC)
    return vals


def summarize_tcp_attempts(attempts, timeout_ms=TCP_HANDSHAKE_TIMEOUT_MS):
    """Aggregate 3 serial handshake attempts.

    - Latency: (sum of successful ms + timeout_ms for each failure) / total attempts
      so a failure stretches the reported latency instead of being ignored.
    - Jitter: max(successes) - min(successes) over successful attempts; requires >= 2.
    """
    vals = []
    for v in (attempts or []):
        if v is None:
            vals.append(None)
        else:
            try:
                vals.append(max(1, int(round(float(v)))))
            except Exception:
                vals.append(None)
    succ = [v for v in vals if v is not None]
    total_attempts = len(vals)
    if not succ or not total_attempts:
        return {
            'latency': None,
            'ok': False,
            'jitter': None,
            'jitterOk': False,
            'successes': 0,
            'attempts': total_attempts,
        }
    elapsed_sum = sum(succ) + (total_attempts - len(succ)) * int(timeout_ms)
    latency = round(elapsed_sum / float(total_attempts), 1)
    jitter = round(float(max(succ) - min(succ)), 1) if len(succ) >= 2 else None
    return {
        'latency': latency,
        'ok': True,
        'jitter': jitter,
        'jitterOk': len(succ) >= 2,
        'successes': len(succ),
        'attempts': total_attempts,
    }


def _probe_http(node_id, settings, url, timeout_ms=None):
    tag = 'cfg-%s-out' % node_id
    test_url = url
    if not test_url:
        return False, None
    timeout = int(timeout_ms or settings.get('siteProbeTimeoutMs', 5000))
    url_q = urllib.parse.quote(test_url, safe='')
    delay_url = '%s/proxies/%s/delay?url=%s&timeout=%d' % (
        PROBE_API, urllib.parse.quote(tag, safe=''), url_q, timeout)
    req = urllib.request.Request(delay_url, headers={'Authorization': 'Bearer ' + PROBE_SECRET})
    try:
        with urllib.request.urlopen(req, timeout=timeout / 1000.0 + 2.5) as r:
            data = json.loads(r.read().decode('utf-8', 'ignore'))
            delay = data.get('delay')
            if isinstance(delay, (int, float)) and delay > 0:
                return True, int(round(delay))
    except Exception:
        pass
    return False, None


def _probe_wait_api(proc, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            return False
        try:
            req = urllib.request.Request(PROBE_API + '/version',
                                         headers={'Authorization': 'Bearer ' + PROBE_SECRET})
            with urllib.request.urlopen(req, timeout=1.0) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def _bandwidth_test_port(port, nbytes):
    proxy_url = 'http://127.0.0.1:%d' % port
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({'http': proxy_url, 'https': proxy_url}))
    url = 'https://speed.cloudflare.com/__down?bytes=%d' % nbytes
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (HomeProxy-Control)',
        'Cache-Control': 'no-cache',
    })
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=15.0) as r:
            if getattr(r, 'status', 200) != 200:
                return False, None
            t1 = time.monotonic()
            total = 0
            while total < nbytes:
                chunk = r.read(min(65536, nbytes - total))
                if not chunk:
                    break
                total += len(chunk)
            elapsed = max(0.001, time.monotonic() - t1)
            if total < nbytes * 0.85 or elapsed <= 0:
                return False, None
            mbps = total * 8.0 / elapsed / 1e6
            return True, mbps
    except Exception:
        return False, None


def _pick_bw_candidates(state, settings, exclude_ids=None):
    now = now_ms()
    excl = exclude_ids or set()
    bw_interval_ms = bandwidth_interval_sec(settings) * 1000
    nodes = list(state.get('nodes', {}).values())
    healthy = []
    for ns in nodes:
        if ns.get('id') in excl:
            continue
        if ns.get('state') != 'healthy' or ns.get('score') is None:
            continue
        # Handshake-failed nodes are eliminated from bandwidth testing.
        if not ns.get('tcpLatencyOk') or ns.get('tcpLatency') is None:
            continue
        healthy.append(ns)

    def bw_sort_key(ns):
        # Oldest download time first; if tied, lowest last download speed first
        # (gives previously-throttled nodes another chance, fast nodes already had theirs).
        last_dl = int(ns.get('downloadAt') or 0)
        dl = ns.get('download')
        speed = -1.0 if dl is None else float(dl)
        return (last_dl, speed)

    healthy.sort(key=bw_sort_key)
    picks = []
    for ns in healthy:
        if len(picks) >= settings['bandwidthCandidates']:
            break
        last_ok = int(ns.get('downloadAt') or 0)
        last_fail = int(ns.get('bwFailAt') or 0)
        if last_fail and now - last_fail < settings['bandwidthRetrySec'] * 1000:
            continue
        if last_ok and now - last_ok < bw_interval_ms:
            continue
        if ns.get('downloadFailed') and now - last_fail < bw_interval_ms:
            continue
        picks.append(ns)
    return picks


def run_probe(reason='scheduled'):
    """Run one full probe cycle. Serialized by PROBE_LOCK."""
    if not PROBE_LOCK.acquire(blocking=False):
        return {'ok': False, 'error': 'probe already running'}
    started = now_ms()
    proc = None
    logf = None
    try:
        settings = get_config()
        sections, nodes = parse_homeproxy_uci()
        if not nodes:
            raise RuntimeError('未在 /etc/config/homeproxy 中找到节点')

        def init_state(state):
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
                ns.setdefault('bwFailAt', 0)
                ns.setdefault('bwConsecutiveFails', 0)
                ns['id'] = nid
                ns['label'] = (n['opts'].get('label') or nid).strip()
                ns['type'] = n['opts'].get('type')
                ns['server'] = n['opts'].get('address')
                ns['port'] = opt_int(n['opts'], 'port')
                state['nodes'][nid] = ns
            for old in list(state['nodes'].keys()):
                if old not in valid:
                    del state['nodes'][old]
            sync_current_with_uci(state, sections)
            state['probeRunning'] = True
            state['lastProbe'] = {
                'startedAt': started,
                'finishedAt': None,
                'ok': False,
                'reason': reason,
                'total': len(nodes),
                'tested': 0,
                'succeeded': 0,
                'failed': 0,
                'stage': 'starting',
                'error': '',
            }
        mutate_state(init_state)

        ports = write_probe_config(nodes, sections)
        if not ports:
            raise RuntimeError('没有可测试的节点')

        r = host_run(['/usr/bin/sing-box', 'check', '-c', PROBE_CONFIG_HOST_PATH], timeout=15)
        if r.returncode != 0:
            raise RuntimeError('probe 配置校验失败: %s' % ((r.stderr or r.stdout or '').strip()[-500:]))

        logf = open(PROBE_LOG_PATH, 'ab', buffering=0)
        logf.write(('\n===== probe start %s =====\n' % time.strftime('%Y-%m-%d %H:%M:%S')).encode())
        proc = start_host_process(['/usr/bin/sing-box', 'run', '-c', PROBE_CONFIG_HOST_PATH,
                                   '-D', PROBE_DATA_HOST_PATH], logf)
        if not _probe_wait_api(proc, timeout=10.0):
            tail = ''
            try:
                with open(PROBE_LOG_PATH, 'r', encoding='utf-8', errors='ignore') as f:
                    tail = f.read()[-600:]
            except Exception:
                pass
            raise RuntimeError('probe sing-box 启动失败: %s' % tail)

        # Per-node serial probe: handshake (3 attempts, 3s timeout) then that
        # node's site tests; persist each node's result and progress immediately
        # before moving to the next node.
        site_timeout = int(settings.get('siteProbeTimeoutMs', 5000))
        node_endpoints = {}
        self_mark = None
        infra_opts = sections.get('infra', {}).get('_options', {})
        if opt_str(infra_opts, 'self_mark'):
            try:
                self_mark = int(opt_str(infra_opts, 'self_mark'))
            except Exception:
                self_mark = None
        for n in nodes:
            if n['id'] in ports:
                node_endpoints[n['id']] = (opt_str(n['opts'], 'address'), opt_int(n['opts'], 'port'))

        site_targets = settings.get('siteTargets') or []
        target_keys = {t['key'] for t in site_targets}
        nids = list(ports.keys())

        def set_probe_total(state):
            lp = state.setdefault('lastProbe', {})
            lp['total'] = len(nids)
            lp['tested'] = 0
            lp['succeeded'] = 0
            lp['failed'] = 0
            lp['stage'] = 'handshake'
        mutate_state(set_probe_total)

        node_latency_results = {}
        progress = {'done': 0, 'ok': 0}
        site_tested_nodes = set()

        def apply_node_result(state, nid, attempts, summary, node_site, node_at, tcp_at,
                              delay, ok_sample, handshake_ok):
            ns = state['nodes'].get(nid)
            if not ns:
                return
            sl = ns.get('siteLatency')
            if isinstance(sl, dict):
                for k in list(sl.keys()):
                    if k not in target_keys:
                        sl.pop(k, None)
            else:
                ns['siteLatency'] = {}
            sh = ns.get('siteHistory')
            if isinstance(sh, dict):
                for k in list(sh.keys()):
                    if k not in target_keys:
                        sh.pop(k, None)
            else:
                ns['siteHistory'] = {}
            if handshake_ok:
                for t in site_targets:
                    key = t['key']
                    prev = ns['siteLatency'].get(key) or {}
                    if prev and prev.get('url') != t.get('url'):
                        ns['siteHistory'][key] = []
                    ok, res_delay = node_site.get(key, (False, None))
                    ms = int(res_delay) if ok and res_delay else None
                    ns['siteLatency'][key] = {
                        'ms': ms,
                        'ok': bool(ok and ms is not None),
                        'at': node_at,
                        'url': t.get('url'),
                    }
                    hist = ns['siteHistory'].setdefault(key, [])
                    hist.append([node_at, ms])
                    if len(hist) > 24:
                        del hist[:-24]
            else:
                for t in site_targets:
                    ns['siteLatency'][t['key']] = {
                        'ms': None,
                        'ok': False,
                        'at': node_at,
                        'skipped': True,
                        'url': t.get('url'),
                    }
            ns.setdefault('samples', []).append([node_at, delay])
            ns['lastAt'] = node_at
            ns['lastOK'] = delay is not None
            if delay is None:
                ns['lastFailAt'] = node_at

            ns['tcpLatency'] = summary['latency']
            ns['tcpLatencyOk'] = bool(summary['ok'])
            ns['tcpJitter'] = summary['jitter']
            ns['tcpJitterOk'] = bool(summary['jitterOk'])
            ns['tcpAttempts'] = list(attempts)
            ns['tcpSuccesses'] = int(summary['successes'])
            ns['tcpAttemptCount'] = int(summary['attempts'])
            ns['tcpTimeoutMs'] = TCP_HANDSHAKE_TIMEOUT_MS
            ns['tcpLatencyAt'] = tcp_at
            hist = ns.get('tcpHistory')
            if not isinstance(hist, list):
                hist = []
            hist.append({
                'at': tcp_at,
                'latency': float(summary['latency']) if summary['ok'] and summary['latency'] is not None else float(TCP_HANDSHAKE_TIMEOUT_MS),
                'jitter': float(summary['jitter']) if summary['jitterOk'] and summary['jitter'] is not None else float(TCP_HANDSHAKE_TIMEOUT_MS),
                'ok': bool(summary['ok']),
                'jitterOk': bool(summary['jitterOk']),
                'successes': int(summary['successes']),
                'attempts': int(summary['attempts']),
                'rawAttempts': list(attempts),
            })
            if len(hist) > 64:
                del hist[:-64]
            ns['tcpHistory'] = hist
            compute_node_score(ns, settings)
            state['summary'] = compute_subscription_summary(state, settings)
            lp = state.setdefault('lastProbe', {})
            lp['total'] = len(nids)
            lp['tested'] = progress['done']
            lp['succeeded'] = progress['ok']
            lp['failed'] = max(0, progress['done'] - progress['ok'])
            lp['stage'] = 'nodes'

        site_ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        try:
            for nid in nids:
                host, ep_port = node_endpoints.get(nid, (None, None))
                attempts = _tcp_handshake_serial(
                    host, ep_port, TCP_HANDSHAKE_TIMEOUT_MS, self_mark, TCP_HANDSHAKE_ATTEMPTS)
                summary = summarize_tcp_attempts(attempts, TCP_HANDSHAKE_TIMEOUT_MS)
                tcp_at = now_ms()
                handshake_ok = bool(summary.get('ok'))
                node_site = {}
                if handshake_ok and site_targets:
                    futures = {}
                    for t in site_targets:
                        if t.get('url'):
                            futures[site_ex.submit(_probe_http, nid, settings, t['url'], site_timeout)] = t['key']
                    for fut, key in futures.items():
                        try:
                            ok, res_delay = fut.result()
                        except Exception:
                            ok, res_delay = False, None
                        node_site[key] = (ok, res_delay)
                    if futures:
                        site_tested_nodes.add(nid)
                if not handshake_ok:
                    delay = None
                    ok_sample = False
                else:
                    vals = []
                    for t in site_targets:
                        ok, res_delay = node_site.get(t['key'], (False, None))
                        if ok and res_delay:
                            vals.append(res_delay)
                    delay = site_trimmed_delay(vals)
                    ok_sample = delay is not None
                node_latency_results[nid] = (ok_sample, delay)
                node_at = now_ms()
                progress['done'] += 1
                if ok_sample:
                    progress['ok'] += 1
                mutate_state(lambda state, nid=nid, attempts=attempts, summary=summary,
                             node_site=node_site, node_at=node_at, tcp_at=tcp_at,
                             delay=delay, ok_sample=ok_sample, handshake_ok=handshake_ok:
                             apply_node_result(state, nid, attempts, summary, node_site, node_at,
                                               tcp_at, delay, ok_sample, handshake_ok))
        finally:
            site_ex.shutdown(wait=True)

        # Bandwidth tests (serial, one node at a time)
        bw_results = {}
        if settings.get('bandwidthEnabled', True) and settings.get('bandwidthCandidates', 0) > 0:
            state_now = load_state()
            bw_picks = _pick_bw_candidates(state_now, settings)
            for bws in bw_picks:
                nid = bws['id']
                port = ports.get(nid)
                if not port:
                    bw_results[nid] = (False, None)
                    continue
                try:
                    ok, mbps = _bandwidth_test_port(port, bandwidth_size_bytes(settings))
                except Exception:
                    ok, mbps = False, None
                bw_results[nid] = (ok, mbps)

        bw_at = now_ms()
        if bw_results:
            def apply_bw(state):
                for nid, (ok, mbps) in bw_results.items():
                    ns = state['nodes'].get(nid)
                    if not ns:
                        continue
                    if ok and mbps and mbps > 0:
                        ns.setdefault('bwSamples', []).append([bw_at, round(float(mbps), 2)])
                        ns['bwSamples'] = ns['bwSamples'][-5:]
                        # exponentially weighted recent average (newest weight 1, 0.65, ...)
                        vals = [x[1] for x in reversed(ns['bwSamples'])]
                        w = 1.0
                        sw = 0.0
                        sv = 0.0
                        for v in vals:
                            sv += v * w
                            sw += w
                            w *= 0.65
                        ns['download'] = round(sv / sw, 2) if sw else round(float(mbps), 2)
                        ns['downloadAt'] = bw_at
                        ns['downloadFailed'] = False
                        ns['bwConsecutiveFails'] = 0
                        ns['bwFailAt'] = 0
                    else:
                        ns['bwConsecutiveFails'] = int(ns.get('bwConsecutiveFails') or 0) + 1
                        ns['bwFailAt'] = bw_at
                        if ns['bwConsecutiveFails'] >= 3:
                            ns['downloadFailed'] = True
                for ns in state['nodes'].values():
                    compute_node_score(ns, settings)
            mutate_state(apply_bw)

        # Collect traffic consumed by the temporary probe instance (latency/site/bandwidth tests)
        probe_traffic = None
        try:
            req = urllib.request.Request(PROBE_API + '/connections',
                                         headers={'Authorization': 'Bearer ' + PROBE_SECRET})
            with urllib.request.urlopen(req, timeout=2.0) as r:
                td = json.loads(r.read().decode('utf-8', 'ignore'))
            probe_traffic = (int(td.get('downloadTotal') or 0), int(td.get('uploadTotal') or 0))
        except Exception:
            pass
        # Stop probe instance before switching HomeProxy
        stop_process(proc)
        proc = None
        if logf:
            try:
                logf.close()
            except Exception:
                pass
            logf = None
        if probe_traffic and (probe_traffic[0] or probe_traffic[1]) and TRAFFIC_SINK:
            try:
                TRAFFIC_SINK(probe_traffic[0], probe_traffic[1])
            except Exception:
                pass

        # Selection
        sel = auto_select(reason='自动探测')

        def finalize(state):
            summary = compute_subscription_summary(state, settings)
            state['summary'] = summary
            hist = state.setdefault('history', [])
            hist.append({
                'at': bw_at,
                'score': summary['score'],
                'availability': summary['availability'],
                'latency': summary['latency'],
                'jitter': summary['jitter'],
                'download': summary['download'],
                'usable': summary['usable'],
                'total': summary['total'],
                'failed': summary['failed'],
            })
            # keep 24h history (but at least 60 points)
            cutoff = now_ms() - 24 * 3600 * 1000
            old_hist = [h for h in hist if h['at'] >= cutoff]
            if len(old_hist) < 60:
                old_hist = hist[-60:]
            state['history'] = old_hist
            state['hasProbed'] = True
            state['probeRunning'] = False
            tested = len(node_latency_results)
            succeeded = sum(1 for ok, _ in node_latency_results.values() if ok)
            state['lastProbe'] = {
                'startedAt': started,
                'finishedAt': now_ms(),
                'ok': True,
                'reason': reason,
                'total': len(node_latency_results),
                'tested': tested,
                'succeeded': succeeded,
                'failed': tested - succeeded,
                'bandwidthTested': len(bw_results),
                'siteTested': len(site_tested_nodes),
                'stage': 'done',
                'error': '',
                'switch': sel,
            }
            add_event(state, 'probe',
                      '完成节点探测：%d/%d 成功，综合评分 %s' % (succeeded, tested, summary.get('score')),
                      **{'ok': succeeded, 'tested': tested})
        mutate_state(finalize)
        return {'ok': True, 'tested': len(node_latency_results),
                'succeeded': sum(1 for ok, _ in node_latency_results.values() if ok),
                'switch': sel}
    except Exception as e:
        msg = str(e) if str(e) else e.__class__.__name__
        def mark_error(state):
            state['probeRunning'] = False
            lp = state.setdefault('lastProbe', {})
            lp.update({'startedAt': started, 'finishedAt': now_ms(), 'ok': False, 'error': msg,
                       'reason': reason, 'stage': 'error'})
            add_event(state, 'error', '节点探测失败: %s' % msg)
        mutate_state(mark_error)
        return {'ok': False, 'error': msg}
    finally:
        stop_process(proc)
        if logf:
            try:
                logf.close()
            except Exception:
                pass
        try:
            PROBE_LOCK.release()
        except Exception:
            pass


_probe_thread = None
_probe_pending = False


def trigger_probe_async(reason='manual'):
    global _probe_thread, _probe_pending
    if not PROBE_LOCK.acquire(blocking=False):
        return False
    _probe_pending = True
    PROBE_LOCK.release()
    def worker():
        global _probe_pending
        try:
            run_probe(reason)
        finally:
            _probe_pending = False
    t = threading.Thread(target=worker, name='hp-probe', daemon=True)
    t.start()
    _probe_thread = t
    return True


def probe_is_running():
    return _probe_pending or PROBE_LOCK.locked()
