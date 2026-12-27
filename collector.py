#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Live collectors for the HomeProxy dashboard.

Collects WAN counters, Clash API connections, site latency tests, exit IP and
basic network/service information. Writes runtime.json + traffic.json.
"""

import json
import ipaddress
import os
import re
import subprocess
import threading
import time
import urllib.request
import urllib.parse
from datetime import datetime, timedelta

import hp_core as hc

RUNTIME_LOCK = threading.RLock()
TRAFFIC_LOCK = threading.RLock()

RUNTIME = {}
TRAFFIC = {}
EXTERNAL_LOCK = threading.Lock()
EXTERNAL_PENDING = {'up': 0, 'down': 0}
DHCP_LEASES = {}
MAC_NAMES = {}
IP_MAC = {}
IP_NAMES = {}
ROUTER_IPS = {'127.0.0.1', '::1'}
ROUTER_MACS = set()
DHCP_AT = 0
GEO_FILE = os.path.join(hc.DATA_DIR, 'geo_cache.json')
GEO_LOCK = threading.RLock()
GEO_CACHE = {'ips': {}, 'hosts': {}}
IP2_DB4_PATH = os.path.join(hc.DATA_DIR, 'IP2LOCATION-LITE-DB5.BIN')
IP2_DB6_PATH = os.path.join(hc.DATA_DIR, 'IP2LOCATION-LITE-DB5.IPV6.BIN')
IP2_STATE = {'loaded': False, 'db4': None, 'db6': None}
IP2_LOCK = threading.Lock()
PREV_CONNS = {}
LAST_TRAFFIC_SAVE = 0
SPEED_HISTORY_SECONDS = 30 * 60
SPEED_HISTORY_MAX_POINTS = 1200
STOP_EVENT = threading.Event()

SITES = [
    {'id': 'baidu', 'name': '百度', 'url': 'https://www.baidu.com/favicon.ico', 'mode': 'direct'},
    {'id': 'google', 'name': 'Google', 'url': 'https://www.google.com/generate_204', 'mode': 'proxy'},
    {'id': 'openai', 'name': 'OpenAI', 'url': 'https://api.openai.com/v1/models', 'mode': 'proxy'},
    {'id': 'telegram', 'name': 'Telegram', 'url': 'https://telegram.org/favicon.ico', 'mode': 'proxy'},
]


def _now_ms():
    return int(time.time() * 1000)


def _local_day(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time()).strftime('%Y-%m-%d')


def _local_hour(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time()).strftime('%Y-%m-%dT%H')


def _default_runtime():
    return {
        'at': 0,
        'wan': {'up': 0, 'down': 0, 'rxTotal': 0, 'txTotal': 0, 'ifname': ''},
        'connections': {'count': 0, 'list': [], 'downloadTotal': 0, 'uploadTotal': 0},
        'topDevices': [],
        'topHosts': [],
        'topChains': [],
        'site': {'sites': [], 'history': {}, 'testedAt': 0},
        'exit': {'ip': None, 'country': None, 'colo': None, 'at': 0},
        'network': {
            'wanIp': None, 'wanIp6': None, 'lanIp': None, 'gateway': None,
            'dns': [], 'routingMode': None, 'proxyMode': None, 'ipv6Support': None,
            'mixedPort': 5330, 'redirectPort': 5331, 'tproxyPort': 5332, 'dnsPort': 5333,
        },
        'homeproxy': {'running': False, 'pid': None, 'uptimeSec': None},
        'traffic': {'today': {'up': 0, 'down': 0}, 'hourly': [], 'daily': []},
    }


def _default_traffic():
    return {
        'hourly': {},
        'daily': {},
        'devices': {},
        'hosts': {},
        'last': {'rx': None, 'tx': None, 'at': 0},
    }


def init():
    hc.ensure_dirs()
    with RUNTIME_LOCK:
        RUNTIME.clear()
        loaded = hc.load_json(hc.RUNTIME_PATH, None)
        base = _default_runtime()
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if k in base and isinstance(base[k], dict) and isinstance(v, dict):
                    base[k].update(v)
                else:
                    base[k] = v
        RUNTIME.update(base)
    with TRAFFIC_LOCK:
        TRAFFIC.clear()
        loaded = hc.load_json(hc.TRAFFIC_PATH, None)
        base = _default_traffic()
        if isinstance(loaded, dict):
            base.update(loaded)
        TRAFFIC.update(base)
    with GEO_LOCK:
        geo = hc.load_json(GEO_FILE, {})
        if isinstance(geo, dict):
            GEO_CACHE['ips'] = geo.get('ips') if isinstance(geo.get('ips'), dict) else {}
            GEO_CACHE['hosts'] = geo.get('hosts') if isinstance(geo.get('hosts'), dict) else {}


def save_runtime():
    with RUNTIME_LOCK:
        data = json.loads(json.dumps(RUNTIME))
    hc.save_json(hc.RUNTIME_PATH, data)


def _save_traffic(force=False):
    global LAST_TRAFFIC_SAVE
    now = time.time()
    if not force and now - LAST_TRAFFIC_SAVE < 20:
        return
    LAST_TRAFFIC_SAVE = now
    with TRAFFIC_LOCK:
        data = json.loads(json.dumps(TRAFFIC))
    hc.save_json(hc.TRAFFIC_PATH, data)


def _prune_traffic():
    now = time.time()
    hour_cut = _local_hour(now - 72 * 3600)
    day_cut = _local_day(now - 35 * 86400)
    with TRAFFIC_LOCK:
        TRAFFIC['hourly'] = {k: v for k, v in TRAFFIC.get('hourly', {}).items() if k >= hour_cut}
        TRAFFIC['daily'] = {k: v for k, v in TRAFFIC.get('daily', {}).items() if k >= day_cut}
        TRAFFIC['devices'] = {k: v for k, v in TRAFFIC.get('devices', {}).items() if k >= day_cut}
        TRAFFIC['hosts'] = {k: v for k, v in TRAFFIC.get('hosts', {}).items() if k >= day_cut}


def _find_wan_ifname():
    try:
        with open(os.path.join(hc.HOST_ROOT, 'proc/net/dev'), 'r', encoding='utf-8', errors='ignore') as f:
            names = []
            for line in f:
                if ':' not in line:
                    continue
                name = line.split(':', 1)[0].strip()
                if name and name != 'lo' and not name.startswith(('br-', 'veth', 'docker', 'openbox', 'singtun', 'wg')):
                    names.append(name)
        for pref in ('pppoe-wan', 'eth0', 'eth1'):
            if pref in names:
                return pref
        return names[0] if names else 'pppoe-wan'
    except Exception:
        return 'pppoe-wan'


def _read_wan_counters(ifname):
    try:
        with open(os.path.join(hc.HOST_ROOT, 'proc/net/dev'), 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                if ':' not in line:
                    continue
                name, rest = line.split(':', 1)
                if name.strip() != ifname:
                    continue
                cols = rest.split()
                if len(cols) >= 9:
                    return int(cols[0]), int(cols[8])  # rx bytes, tx bytes
    except Exception:
        pass
    return None, None


def _norm_ip(ip):
    ip = (ip or '').strip()
    return ip.lower() if ':' in ip else ip


def _clean_name(name):
    name = (name or '').strip()
    if not name or name == '*':
        return ''
    if name.lower().endswith('.lan'):
        name = name[:-4]
    return name


def _parse_uci_flat(path):
    """Small UCI parser for config sections (enough for dhcp/maofan)."""
    sections = []
    cur = None
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('config '):
                    parts = line.split(None, 2)
                    cur = {'_type': parts[1] if len(parts) > 1 else ''}
                    if len(parts) > 2:
                        cur['_name'] = parts[2].strip("'\"")
                    sections.append(cur)
                elif cur is not None and line.startswith('option '):
                    rest = line[len('option '):].strip()
                    parts = rest.split(None, 1)
                    if len(parts) == 2:
                        val = parts[1].strip()
                        if len(val) >= 2 and val[0] in "'\"" and val[-1] == val[0]:
                            val = val[1:-1].replace("'\\''", "'")
                        cur[parts[0]] = val
    except Exception:
        pass
    return sections


def _refresh_clients(force=False):
    """Read client names from OpenWrt sources: maofan custom names, static
    DHCP hosts, luci-rpc getHostHints, DHCP leases and kernel neighbors."""
    global DHCP_LEASES, MAC_NAMES, IP_MAC, IP_NAMES, DHCP_AT, ROUTER_IPS, ROUTER_MACS
    now = time.time()
    if not force and now - DHCP_AT < 15:
        return
    leases = {}
    lease_names = {}
    static_names = {}
    static_ip_names = {}
    custom_names = {}
    hint_names = {}
    hint_ip_names = {}
    ip_mac = {}
    ip_names = {}

    # 1) /tmp/dhcp.leases
    try:
        with open(os.path.join(hc.HOST_ROOT, 'tmp/dhcp.leases'), 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4:
                    ip = _norm_ip(parts[2])
                    name = _clean_name(parts[3])
                    mac = parts[1].lower()
                    leases[ip] = {'name': name or ip, 'mac': mac}
                    if name:
                        lease_names[mac] = name
                        ip_names[ip] = name
                    ip_mac[ip] = mac
    except Exception:
        pass

    # 2) OpenWrt static DHCP host entries
    for sec in _parse_uci_flat(os.path.join(hc.HOST_ROOT, 'etc/config/dhcp')):
        if sec.get('_type') != 'host':
            continue
        name = _clean_name(sec.get('name'))
        if name:
            for mac in (sec.get('mac') or '').split():
                static_names[mac.lower()] = name
        if name and sec.get('ip'):
            static_ip_names[_norm_ip(sec.get('ip'))] = name

    # 3) Custom names configured in OpenWrt "Clients" (maofan dashboard)
    for sec in _parse_uci_flat(os.path.join(hc.HOST_ROOT, 'etc/config/maofan')):
        if sec.get('_type') != 'device':
            continue
        mac = (sec.get('mac') or '').strip().lower()
        name = _clean_name(sec.get('name'))
        if mac and name:
            custom_names[mac] = name

    # 4) luci-rpc getHostHints (same data OpenWrt LuCI uses for clients)
    try:
        r = hc.host_run(['/bin/ubus', 'call', 'luci-rpc', 'getHostHints'], timeout=5)
        if r.returncode == 0 and (r.stdout or '').strip():
            hints = json.loads(r.stdout)
            if isinstance(hints, dict):
                for mac_key, info in hints.items():
                    if not isinstance(info, dict):
                        continue
                    mac = mac_key.lower()
                    name = _clean_name(info.get('name'))
                    if name:
                        hint_names[mac] = name
                    for ip in (info.get('ipaddrs') or []) + (info.get('ip6addrs') or []):
                        nip = _norm_ip(ip)
                        if not nip:
                            continue
                        ip_mac.setdefault(nip, mac)
                        if name:
                            hint_ip_names[nip] = name
    except Exception:
        pass

    # 5) neighbor table for IPv4 / IPv6 -> MAC
    try:
        for fam in ('-4', '-6'):
            r = hc.host_run(['/sbin/ip', fam, 'neigh', 'show'], timeout=5)
            for line in (r.stdout or '').splitlines():
                parts = line.split()
                if len(parts) >= 2 and 'lladdr' in parts:
                    ip = _norm_ip(parts[0])
                    try:
                        mac = parts[parts.index('lladdr') + 1].lower()
                    except Exception:
                        continue
                    ip_mac.setdefault(ip, mac)
    except Exception:
        pass

    # 6) router own addresses / MACs, so router traffic aggregates under one entry
    try:
        with RUNTIME_LOCK:
            net = RUNTIME.get('network') or {}
        for k in ('wanIp', 'wanIp6', 'lanIp'):
            if net.get(k):
                ROUTER_IPS.add(_norm_ip(net[k]))
        for dev in ('br-lan', 'pppoe-wan', 'eth0', 'eth1'):
            try:
                with open(os.path.join(hc.HOST_ROOT, 'sys/class/net', dev, 'address'), 'r', encoding='utf-8') as f:
                    m = f.read().strip().lower()
                    if m and m != '00:00:00:00:00:00':
                        ROUTER_MACS.add(m)
            except Exception:
                pass
    except Exception:
        pass

    # resolve display names (priority: maofan custom name > static host > host hints > DHCP lease)
    mac_names = {}
    all_macs = set(custom_names) | set(static_names) | set(hint_names) | set(lease_names)
    for mac in all_macs:
        name = custom_names.get(mac) or static_names.get(mac) or hint_names.get(mac) or lease_names.get(mac)
        if name:
            mac_names[mac] = name
    for ip, name in static_ip_names.items():
        ip_names.setdefault(ip, name)
    for ip, name in hint_ip_names.items():
        ip_names.setdefault(ip, name)

    DHCP_LEASES = leases
    MAC_NAMES = mac_names
    IP_MAC = ip_mac
    IP_NAMES = ip_names
    DHCP_AT = now
    return leases


def _device_identity(source):
    """Return (canonical_key, display_name, mac, ip) for a source address/key."""
    src = (source or '').strip()
    if not src:
        return 'unknown', '未知', '', ''
    if src.startswith('mac:'):
        mac = src[4:].lower()
        ip = ''
    elif src.startswith('ip:'):
        ip = _norm_ip(src[3:])
        mac = IP_MAC.get(ip)
    elif src == 'router':
        return 'router', '路由器本机', '', ''
    else:
        ip = _norm_ip(src)
        mac = IP_MAC.get(ip)
    if ip in ROUTER_IPS or (mac and mac in ROUTER_MACS):
        return 'router', '路由器本机', mac or '', ip
    if mac:
        name = MAC_NAMES.get(mac) or IP_NAMES.get(ip) or ('未知设备')
        return 'mac:' + mac, name, mac, ip
    name = IP_NAMES.get(ip) or ip or '未知设备'
    return ('ip:' + ip if ip else 'unknown'), name, '', ip


def _device_label(ip):
    _refresh_clients()
    return _device_identity(ip)[1]


def _fetch_connections():
    try:
        with urllib.request.urlopen(hc.CLASH_API + '/connections', timeout=1.5) as r:
            return json.loads(r.read().decode('utf-8', 'ignore'))
    except Exception:
        return None


def _add_usage(map_key, day, key, up, down):
    if not key:
        return
    with TRAFFIC_LOCK:
        day_map = TRAFFIC.setdefault(map_key, {}).setdefault(day, {})
        entry = day_map.get(key)
        if not isinstance(entry, dict):
            entry = {'up': 0, 'down': 0, 'conns': 0}
        entry['up'] = int(entry.get('up', 0) + max(0, up))
        entry['down'] = int(entry.get('down', 0) + max(0, down))
        day_map[key] = entry
        if len(day_map) > 400:
            # keep top 300 by total bytes
            items = sorted(day_map.items(), key=lambda kv: -(kv[1].get('up', 0) + kv[1].get('down', 0)))[:300]
            TRAFFIC[map_key][day] = dict(items)


def _bump_conns(map_key, day, key):
    if not key:
        return
    with TRAFFIC_LOCK:
        day_map = TRAFFIC.setdefault(map_key, {}).setdefault(day, {})
        entry = day_map.get(key)
        if not isinstance(entry, dict):
            entry = {'up': 0, 'down': 0, 'conns': 0}
        entry['conns'] = int(entry.get('conns', 0)) + 1
        day_map[key] = entry


def _parse_start_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp() * 1000
    except Exception:
        return None


def _collect_connections(now_ms, dt):
    global PREV_CONNS
    data = _fetch_connections()
    day = _local_day(now_ms / 1000.0)
    _refresh_clients()
    if not data or not isinstance(data, dict):
        PREV_CONNS = {}
        return {
            'available': False,
            'count': 0,
            'list': [],
            'downloadTotal': 0,
            'uploadTotal': 0,
        }
    raw = data.get('connections') or []
    now_t = time.time()
    current_ids = set()
    out = []
    prev_new = {}
    for c in raw:
        cid = str(c.get('id') or '')
        if cid:
            current_ids.add(cid)
        meta = c.get('metadata') or {}
        chains = c.get('chains') or []
        source = meta.get('sourceIP') or ''
        host = meta.get('host') or meta.get('destinationIP') or ''
        up = int(c.get('upload') or 0)
        down = int(c.get('download') or 0)
        dev_key, dev_name, dev_mac, _dev_ip = _device_identity(source)
        prev = PREV_CONNS.get(cid)
        if prev:
            du = max(0, up - prev[0])
            dd = max(0, down - prev[1])
            edt = max(0.2, now_t - prev[2])
            up_speed = du / edt
            down_speed = dd / edt
        else:
            du = up
            dd = down
            up_speed = 0.0
            down_speed = 0.0
            if cid:
                _bump_conns('devices', day, dev_key)
                _bump_conns('hosts', day, host)
        prev_new[cid] = (up, down, now_t)
        if du or dd:
            _add_usage('devices', day, dev_key, du, dd)
            _add_usage('hosts', day, host, du, dd)
        start_ms = _parse_start_ts(c.get('start'))
        item = {
            'id': cid,
            'host': host,
            'sourceIP': source,
            'sourcePort': meta.get('sourcePort') or '',
            'device': dev_name,
            'deviceKey': dev_key,
            'mac': dev_mac,
            'destinationIP': meta.get('destinationIP') or '',
            'destinationPort': meta.get('destinationPort') or '',
            'network': meta.get('network') or '',
            'type': meta.get('type') or '',
            'chains': chains,
            'outbound': chains[0] if chains else '',
            'rule': c.get('rule') or '',
            'rulePayload': c.get('rulePayload') or '',
            'start': start_ms,
            'durationMs': int(now_ms - start_ms) if start_ms else None,
            'upload': up,
            'download': down,
            'upSpeed': round(up_speed, 1),
            'downSpeed': round(down_speed, 1),
        }
        out.append(item)

    # account for closed connections' remaining bytes
    for cid, prev in PREV_CONNS.items():
        if cid not in current_ids:
            # no reliable metadata left; skip (deltas were accumulated while active)
            pass
    PREV_CONNS = prev_new

    out.sort(key=lambda x: -(x['downSpeed'] + x['upSpeed'] + (x['download'] + x['upload']) * 0.00001))
    list_out = out[:80]
    # top chains by active connection count + traffic
    chain_map = {}
    for x in out:
        key = ' → '.join(x['chains']) if x['chains'] else (x['outbound'] or '—')
        e = chain_map.setdefault(key, {'key': key, 'conns': 0, 'up': 0, 'down': 0})
        e['conns'] += 1
        e['up'] += x['upload']
        e['down'] += x['download']
    top_chains = sorted(chain_map.values(), key=lambda e: (-e['conns'], -(e['up'] + e['down'])))[:8]
    return {
        'available': True,
        'count': len(raw),
        'list': list_out,
        'downloadTotal': int(data.get('downloadTotal') or 0),
        'uploadTotal': int(data.get('uploadTotal') or 0),
        'topChains': top_chains,
    }


def _top_today(map_key, limit=8):
    _refresh_clients()
    day = _local_day()
    with TRAFFIC_LOCK:
        day_map = dict(TRAFFIC.get(map_key, {}).get(day, {}))
    items = []
    if map_key == 'devices':
        merged = {}
        for key, v in day_map.items():
            if not isinstance(v, dict):
                continue
            ck, name, mac, ip = _device_identity(key)
            ent = merged.get(ck)
            if not ent:
                ent = {'key': ck, 'name': name, 'up': 0, 'down': 0, 'conns': 0, '_ips': set()}
                merged[ck] = ent
            ent['up'] += int(v.get('up', 0))
            ent['down'] += int(v.get('down', 0))
            ent['conns'] += int(v.get('conns', 0))
            if ip:
                ent['_ips'].add(ip)
        for ent in merged.values():
            ips = sorted(ent.pop('_ips'))
            ent['ips'] = ips
            ent['ip'] = next((x for x in ips if ':' not in x), ips[0] if ips else '')
            items.append(ent)
    else:
        for key, v in day_map.items():
            if not isinstance(v, dict):
                continue
            items.append({
                'key': key,
                'name': key,
                'up': int(v.get('up', 0)),
                'down': int(v.get('down', 0)),
                'conns': int(v.get('conns', 0)),
            })
    items.sort(key=lambda x: -(x['up'] + x['down']))
    return items[:limit]


def _hourly_series(hours=24):
    now = datetime.now()
    keys = []
    labels = []
    for i in range(hours - 1, -1, -1):
        dt = now - timedelta(hours=i)
        keys.append(dt.strftime('%Y-%m-%dT%H'))
        labels.append(dt.strftime('%H:00'))
    with TRAFFIC_LOCK:
        hourly = TRAFFIC.get('hourly', {})
        res = []
        for k, lab in zip(keys, labels):
            v = hourly.get(k) or {}
            res.append({'key': k, 'label': lab, 'up': int(v.get('up', 0)), 'down': int(v.get('down', 0))})
    return res


def _daily_series(days=30):
    today = datetime.now().date()
    keys = []
    labels = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        keys.append(d.strftime('%Y-%m-%d'))
        labels.append(d.strftime('%m-%d'))
    with TRAFFIC_LOCK:
        daily = TRAFFIC.get('daily', {})
        res = []
        for k, lab in zip(keys, labels):
            v = daily.get(k) or {}
            res.append({'key': k, 'label': lab, 'up': int(v.get('up', 0)), 'down': int(v.get('down', 0))})
    return res


def _update_traffic_summary():
    day = _local_day()
    with TRAFFIC_LOCK:
        today = TRAFFIC.get('daily', {}).get(day) or {}
        today_copy = {'up': int(today.get('up', 0)), 'down': int(today.get('down', 0))}
    hourly = _hourly_series(24)
    daily = _daily_series(30)
    return {'today': today_copy, 'hourly': hourly, 'daily': daily}


def traffic_series():
    return _update_traffic_summary()


def _collect_network_info():
    info = {}
    # use WAN resolv files from the host (symlink targets are relative to host root)
    dns = []
    for rel in ('tmp/resolv.conf.auto', 'tmp/resolv.conf.d/resolv.conf.auto', 'tmp/resolv.conf.ppp'):
        path = os.path.join(hc.HOST_ROOT, rel)
        try:
            if not os.path.isfile(path):
                continue
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('nameserver '):
                        v = line.split(None, 1)[1].strip()
                        if v and v not in dns:
                            dns.append(v)
            if dns:
                break
        except Exception:
            continue
    wan4 = wan6 = lan = gw = None
    try:
        r = hc.host_run(['/sbin/ip', '-4', '-o', 'addr', 'show', 'dev', 'pppoe-wan'], timeout=5)
        m = re.search(r'inet\s+([0-9.]+)', r.stdout or '')
        if m:
            wan4 = m.group(1)
        r = hc.host_run(['/sbin/ip', '-6', '-o', 'addr', 'show', 'dev', 'pppoe-wan', 'scope', 'global'], timeout=5)
        m = re.search(r'inet6\s+([0-9a-fA-F:]+)', r.stdout or '')
        if m:
            wan6 = m.group(1)
        r = hc.host_run(['/sbin/ip', '-4', '-o', 'addr', 'show', 'dev', 'br-lan'], timeout=5)
        m = re.search(r'inet\s+([0-9.]+)', r.stdout or '')
        if m:
            lan = m.group(1)
        r = hc.host_run(['/sbin/ip', 'route', 'show', 'default'], timeout=5)
        m = re.search(r'default\s+via\s+([0-9.]+)', r.stdout or '')
        if m:
            gw = m.group(1)
    except Exception:
        pass
    sections, _ = hc.parse_homeproxy_uci()
    cfg = sections.get('config', {}).get('_options', {})
    infra = sections.get('infra', {}).get('_options', {})
    info.update({
        'wanIp': wan4,
        'wanIp6': wan6,
        'lanIp': lan,
        'gateway': gw,
        'dns': dns,
        'routingMode': cfg.get('routing_mode'),
        'proxyMode': cfg.get('proxy_mode'),
        'ipv6Support': cfg.get('ipv6_support'),
        'mixedPort': hc.opt_int(infra, 'mixed_port', 5330),
        'redirectPort': hc.opt_int(infra, 'redirect_port', 5331),
        'tproxyPort': hc.opt_int(infra, 'tproxy_port', 5332),
        'dnsPort': hc.opt_int(infra, 'dns_port', 5333),
    })
    global ROUTER_IPS
    for k in ('wanIp', 'wanIp6', 'lanIp'):
        if info.get(k):
            ROUTER_IPS.add(_norm_ip(info[k]))
    return info


def _service_status():
    pid = hc.find_homeproxy_pid()
    uptime_sec = None
    if pid:
        try:
            with open(os.path.join(hc.HOST_ROOT, 'proc', str(pid), 'stat'), 'r', encoding='utf-8', errors='ignore') as f:
                stat = f.read()
            # field 22 (starttime), comm may contain spaces/parens: split after last ')'
            after = stat[stat.rfind(')') + 2:].split()
            start_ticks = float(after[19])
            with open(os.path.join(hc.HOST_ROOT, 'proc/uptime'), 'r', encoding='utf-8', errors='ignore') as f:
                host_uptime = float(f.read().split()[0])
            uptime_sec = max(0, int(host_uptime - start_ticks / 100.0))
        except Exception:
            uptime_sec = None
    return {'running': bool(pid), 'pid': pid, 'uptimeSec': uptime_sec}


def _run_curl(args, timeout=8):
    try:
        return subprocess.run(['curl'] + args, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def _current_node_label():
    try:
        st = hc.load_state()
        cur = st.get('current') or {}
        return cur.get('label') or '当前节点'
    except Exception:
        return '当前节点'


def test_sites_once():
    sites = []
    history = None
    with RUNTIME_LOCK:
        history = dict(RUNTIME.get('site', {}).get('history') or {})
        node_label = _current_node_label()
    current_label = 'HomeProxy → ' + node_label
    for s in SITES:
        ms = None
        err = None
        code = '000'
        if s['mode'] == 'direct':
            r = _run_curl(['--noproxy', '*', '-s', '-o', '/dev/null', '-m', '5',
                           '--interface', 'pppoe-wan', '-w', '%{http_code} %{time_total}', s['url']], timeout=8)
            node = '国内 → 直连'
        else:
            r = _run_curl(['--noproxy', '', '-s', '-o', '/dev/null', '-m', '5',
                           '-x', 'http://127.0.0.1:5330', '-w', '%{http_code} %{time_total}', s['url']], timeout=8)
            node = current_label
        if r is None or r.returncode != 0:
            err = (r.stderr or '').strip()[-120:] if r is not None else 'curl unavailable'
        else:
            parts = (r.stdout or '').strip().split()
            if len(parts) >= 2:
                code = parts[0]
                try:
                    t = float(parts[1])
                    ms = int(round(t * 1000))
                except Exception:
                    ms = None
            if code == '000':
                err = err or '连接失败'
        at = _now_ms()
        entry = {'id': s['id'], 'name': s['name'], 'url': s['url'], 'ms': ms, 'node': node,
                 'error': err, 'code': code, 'at': at}
        sites.append(entry)
        h = history.setdefault(s['id'], [])
        h.append({'at': at, 'delay': ms, 'node': node})
        if len(h) > 120:
            del h[:-120]
    with RUNTIME_LOCK:
        RUNTIME.setdefault('site', {})
        RUNTIME['site'] = {'sites': sites, 'history': history, 'testedAt': _now_ms()}


def check_exit_once():
    r = _run_curl(['--noproxy', '', '-s', '-m', '8', '-x', 'http://127.0.0.1:5330',
                   'https://www.cloudflare.com/cdn-cgi/trace'], timeout=10)
    if r is None or r.returncode != 0:
        return
    kv = {}
    for line in (r.stdout or '').splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            kv[k.strip()] = v.strip()
    if kv.get('ip'):
        with RUNTIME_LOCK:
            RUNTIME['exit'] = {
                'ip': kv.get('ip'),
                'country': kv.get('loc'),
                'colo': kv.get('colo'),
                'at': _now_ms(),
            }


def _live_loop():
    ifname = _find_wan_ifname()
    last_t = time.time()
    speed_hist = []
    with RUNTIME_LOCK:
        cutoff_ms = _now_ms() - SPEED_HISTORY_SECONDS * 1000
        for p in (RUNTIME.get('speedHistory') or []):
            if not isinstance(p, dict):
                continue
            try:
                at = int(p.get('at') or 0)
            except Exception:
                at = 0
            if at >= cutoff_ms:
                speed_hist.append({
                    'at': at,
                    'up': p.get('up', 0) or 0,
                    'down': p.get('down', 0) or 0,
                })
    # restore proxy traffic baseline if valid
    prev_down = prev_up = None
    with TRAFFIC_LOCK:
        last = TRAFFIC.get('proxy_last') or {}
        if last.get('down') is not None and last.get('up') is not None:
            prev_down, prev_up = int(last['down']), int(last['up'])
            last_t = float(last.get('at') or time.time())
    while not STOP_EVENT.is_set():
        t0 = time.time()
        now_ms = _now_ms()
        conn_info = _collect_connections(now_ms, 2.0)
        cur_down = int(conn_info.get('downloadTotal') or 0)
        cur_up = int(conn_info.get('uploadTotal') or 0)
        ddown = dup = 0
        if conn_info.get('available'):
            if prev_down is not None and prev_up is not None:
                if cur_down >= prev_down and cur_up >= prev_up:
                    ddown = cur_down - prev_down
                    dup = cur_up - prev_up
                # else: HomeProxy restarted -> cumulative counters reset; start a fresh baseline
            prev_down, prev_up = cur_down, cur_up
        dt = max(0.5, t0 - last_t)
        last_t = t0
        with EXTERNAL_LOCK:
            ext_up = int(EXTERNAL_PENDING.get('up') or 0)
            ext_down = int(EXTERNAL_PENDING.get('down') or 0)
            EXTERNAL_PENDING['up'] = 0
            EXTERNAL_PENDING['down'] = 0
        total_up = dup + ext_up
        total_down = ddown + ext_down
        proxy_up_speed = round(total_up / dt, 1)
        proxy_down_speed = round(total_down / dt, 1)
        if total_up or total_down:
            hour_key = _local_hour(t0)
            day_key = _local_day(t0)
            with TRAFFIC_LOCK:
                h = TRAFFIC.setdefault('hourly', {}).setdefault(hour_key, {'up': 0, 'down': 0})
                h['up'] = int(h.get('up', 0) + total_up)
                h['down'] = int(h.get('down', 0) + total_down)
                d = TRAFFIC.setdefault('daily', {}).setdefault(day_key, {'up': 0, 'down': 0})
                d['up'] = int(d.get('up', 0) + total_up)
                d['down'] = int(d.get('down', 0) + total_down)
        with TRAFFIC_LOCK:
            TRAFFIC['proxy_last'] = {'down': cur_down, 'up': cur_up, 'at': t0}
        speed_hist.append({'at': now_ms, 'up': proxy_up_speed, 'down': proxy_down_speed})
        cutoff_ms = now_ms - SPEED_HISTORY_SECONDS * 1000
        speed_hist = [p for p in speed_hist if (p.get('at') or 0) >= cutoff_ms]
        if len(speed_hist) > SPEED_HISTORY_MAX_POINTS:
            del speed_hist[:-SPEED_HISTORY_MAX_POINTS]

        service = _service_status()
        traffic_summary = _update_traffic_summary()
        with RUNTIME_LOCK:
            RUNTIME['at'] = now_ms
            RUNTIME['proxyTraffic'] = {
                'up': proxy_up_speed,
                'down': proxy_down_speed,
                'totalDown': cur_down,
                'totalUp': cur_up,
            }
            RUNTIME['connections'] = {
                'count': conn_info['count'],
                'list': conn_info['list'],
                'downloadTotal': conn_info['downloadTotal'],
                'uploadTotal': conn_info['uploadTotal'],
            }
            RUNTIME['topChains'] = conn_info.get('topChains') or []
            RUNTIME['topDevices'] = _top_today('devices')
            RUNTIME['topHosts'] = _top_today('hosts', 10)
            RUNTIME['homeproxy'] = service
            RUNTIME['traffic'] = traffic_summary
            # preserve site/exit/network keys
            RUNTIME.setdefault('site', {'sites': [], 'history': {}, 'testedAt': 0})
            RUNTIME.setdefault('exit', {'ip': None, 'country': None, 'colo': None, 'at': 0})
            RUNTIME.setdefault('network', {})
            RUNTIME['speedHistory'] = speed_hist
        # write runtime every loop (2s) ; small file
        try:
            save_runtime()
        except Exception:
            pass
        _save_traffic()
        if int(t0) % 60 < 2:
            _prune_traffic()
        elapsed = time.time() - t0
        STOP_EVENT.wait(max(0.5, 2.0 - elapsed))


def _slow_loop():
    last_site = 0.0
    last_exit = 0.0
    last_net = 0.0
    last_switch_seen = 0
    while not STOP_EVENT.is_set():
        now = time.time()
        settings = hc.get_config()
        try:
            sw = (hc.load_state().get('lastSwitch') or {}).get('at') or 0
            if sw and sw != last_switch_seen and now - sw / 1000.0 > 3:
                last_switch_seen = sw
                # node just changed: refresh exit IP and site latency shortly after
                last_exit = 0.0
                last_site = 0.0
        except Exception:
            pass
        if settings.get('legacySiteCurl', False) and now - last_site >= settings.get('siteTestIntervalSec', 60):
            last_site = now
            try:
                test_sites_once()
            except Exception:
                pass
        if now - last_exit >= settings.get('exitCheckIntervalSec', 600):
            last_exit = now
            try:
                check_exit_once()
            except Exception:
                pass
        if now - last_net >= 30:
            last_net = now
            try:
                net = _collect_network_info()
                with RUNTIME_LOCK:
                    RUNTIME['network'] = net
            except Exception:
                pass
        STOP_EVENT.wait(1.0)


# ---------------------------------------------------------------------------
# Geo / flight map data for active connections
# ---------------------------------------------------------------------------

def _is_public_ip(ip):
    try:
        ip = (ip or '').strip()
        if not ip:
            return False
        obj = ipaddress.ip_address(ip)
        return bool(obj.is_global)
    except Exception:
        return False


def _curl_proxy(args, timeout=6):
    try:
        r = subprocess.run(
            ['curl', '--noproxy', '', '-s', '-m', str(timeout),
             '-x', 'http://127.0.0.1:5330'] + list(args),
            capture_output=True, text=True, timeout=timeout + 2)
        if r.returncode == 0:
            return r.stdout or ''
    except Exception:
        pass
    return ''


def _save_geo_cache():
    try:
        with GEO_LOCK:
            data = json.loads(json.dumps(GEO_CACHE))
        hc.save_json(GEO_FILE, data)
    except Exception:
        pass


def _get_ip2_dbs():
    if IP2_STATE['loaded']:
        return IP2_STATE['db4'], IP2_STATE['db6']
    with IP2_LOCK:
        if IP2_STATE['loaded']:
            return IP2_STATE['db4'], IP2_STATE['db6']
        try:
            import IP2Location
        except Exception:
            IP2_STATE['loaded'] = True
            IP2_STATE['db4'] = None
            IP2_STATE['db6'] = None
            return None, None
        def open_db(path):
            if not os.path.isfile(path):
                return None
            try:
                return IP2Location.IP2Location(path)
            except Exception:
                return None
        IP2_STATE['db4'] = open_db(IP2_DB4_PATH)
        IP2_STATE['db6'] = open_db(IP2_DB6_PATH)
        IP2_STATE['loaded'] = True
        return IP2_STATE['db4'], IP2_STATE['db6']


def _ip2_clean(v):
    if v is None:
        return ''
    v = str(v).strip()
    if v in ('-', '', 'This parameter is unavailable in selected .BIN data file'):
        return ''
    return v


def _ip2_lookup(ip):
    db4, db6 = _get_ip2_dbs()
    db = db6 if (':' in ip and db6 is not None) else (db4 or db6)
    if db is None:
        return None
    try:
        rec = db.get_all(ip)
    except Exception:
        return None
    if not rec:
        return None
    country = _ip2_clean(getattr(rec, 'country_long', '')) or _ip2_clean(getattr(rec, 'country_short', ''))
    region = _ip2_clean(getattr(rec, 'region', ''))
    city = _ip2_clean(getattr(rec, 'city', ''))
    try:
        lat = float(getattr(rec, 'latitude', None))
        lon = float(getattr(rec, 'longitude', None))
    except Exception:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    if not country and not region and not city:
        return None
    return {
        'ok': True,
        'ip': ip,
        'country': country,
        'region': region,
        'city': city,
        'lat': lat,
        'lon': lon,
        'isp': '',
        'source': 'ip2location',
        'at': time.time(),
    }


def _geo_ip(ip):
    ip = (ip or '').strip()
    if not _is_public_ip(ip):
        return None
    now = time.time()
    with GEO_LOCK:
        ent = GEO_CACHE['ips'].get(ip)
        if isinstance(ent, dict):
            age = now - float(ent.get('at') or 0)
            ttl = 30 * 86400 if ent.get('source') == 'ip2location' else 12 * 3600
            if ent.get('ok') and age < ttl:
                return ent
            if not ent.get('ok') and age < 300:
                return None
    # Prefer local IP2Location database when available
    local = _ip2_lookup(ip)
    if local:
        with GEO_LOCK:
            GEO_CACHE['ips'][ip] = local
        _save_geo_cache()
        return local
    url = 'http://ip-api.com/json/%s?lang=zh-CN&fields=status,message,country,regionName,city,lat,lon,isp,query' % urllib.parse.quote(ip, safe='')
    out = _curl_proxy([url], timeout=6).strip()
    ent = None
    try:
        data = json.loads(out) if out else None
        if isinstance(data, dict) and data.get('status') == 'success':
            ent = {
                'ok': True,
                'ip': data.get('query') or ip,
                'country': data.get('country') or '',
                'region': data.get('regionName') or '',
                'city': data.get('city') or '',
                'lat': float(data.get('lat')),
                'lon': float(data.get('lon')),
                'isp': data.get('isp') or '',
                'at': now,
            }
    except Exception:
        ent = None
    if ent is None:
        ent = {'ok': False, 'ip': ip, 'at': now}
    with GEO_LOCK:
        GEO_CACHE['ips'][ip] = ent
    _save_geo_cache()
    return ent if ent.get('ok') else None


def _resolve_host_ip(host):
    host = (host or '').strip()
    if not host:
        return None
    if _is_public_ip(host):
        return host
    now = time.time()
    with GEO_LOCK:
        ent = GEO_CACHE['hosts'].get(host)
        if isinstance(ent, dict):
            age = now - float(ent.get('at') or 0)
            if ent.get('ok') and age < 6 * 3600:
                return ent.get('ip')
            if not ent.get('ok') and age < 600:
                return None
    url = 'https://dns.google/resolve?name=%s&type=A' % urllib.parse.quote(host, safe='')
    out = _curl_proxy([url], timeout=6).strip()
    ip = None
    try:
        data = json.loads(out) if out else None
        if isinstance(data, dict):
            for ans in (data.get('Answer') or []):
                if ans.get('type') == 1:
                    cand = str(ans.get('data') or '').strip()
                    if _is_public_ip(cand):
                        ip = cand
                        break
    except Exception:
        ip = None
    ent = {'ok': bool(ip), 'ip': ip, 'at': now}
    with GEO_LOCK:
        GEO_CACHE['hosts'][host] = ent
    _save_geo_cache()
    return ip


def _geo_label(geo):
    if not geo:
        return ''
    region = (geo.get('region') or '').strip()
    city = (geo.get('city') or '').strip()
    country = (geo.get('country') or '').strip()
    if region and city:
        if region.lower() == city.lower() or city in region:
            return region
        if re.search(r'[A-Za-z]', region + city):
            return region + ' ' + city
        return region + city
    return city or region or country or ''


def collect_flight_once():
    with RUNTIME_LOCK:
        net = json.loads(json.dumps(RUNTIME.get('network') or {}))
        exit_info = json.loads(json.dumps(RUNTIME.get('exit') or {}))
        conns = json.loads(json.dumps((RUNTIME.get('connections') or {}).get('list') or []))
    st = hc.load_state()
    cur = st.get('current') or {}
    node_label = cur.get('label') or ''

    home = None
    wan_ip = net.get('wanIp') or ''
    if wan_ip:
        geo = _geo_ip(wan_ip)
        if geo:
            home = {
                'ip': wan_ip,
                'label': _geo_label(geo) or geo.get('country') or wan_ip,
                'city': geo.get('city') or '',
                'region': geo.get('region') or '',
                'country': geo.get('country') or '',
                'lat': geo.get('lat'),
                'lon': geo.get('lon'),
            }
    proxy = None
    exit_ip = exit_info.get('ip') or ''
    if exit_ip:
        geo = _geo_ip(exit_ip)
        if geo:
            proxy = {
                'ip': exit_ip,
                'label': geo.get('city') or geo.get('country') or _geo_label(geo) or node_label,
                'city': geo.get('city') or '',
                'country': geo.get('country') or '',
                'lat': geo.get('lat'),
                'lon': geo.get('lon'),
                'node': node_label,
            }

    targets = []
    seen = set()
    for c in conns:
        host = c.get('host') or c.get('destinationIP') or ''
        if not host or host in seen:
            continue
        chains = c.get('chains') or []
        outbound = c.get('outbound') or ''
        chain_text = ' '.join(list(chains) + [outbound]).lower()
        is_direct = ('direct' in chain_text) or ('直连' in chain_text)
        if 'block' in chain_text:
            continue
        ip = c.get('destinationIP') or ''
        if not _is_public_ip(ip):
            ip = _resolve_host_ip(host) or ''
        if not _is_public_ip(ip):
            continue
        geo = _geo_ip(ip)
        if not geo:
            continue
        seen.add(host)
        targets.append({
            'id': c.get('id') or host,
            'host': host,
            'ip': ip,
            'city': geo.get('city') or '',
            'country': geo.get('country') or '',
            'label': _geo_label(geo) or geo.get('country') or '',
            'lat': geo.get('lat'),
            'lon': geo.get('lon'),
            'viaProxy': not is_direct,
            'downSpeed': c.get('downSpeed') or 0,
            'upSpeed': c.get('upSpeed') or 0,
            'chains': chains,
        })
        if len(targets) >= 6:
            break
    flight = {
        'at': _now_ms(),
        'home': home,
        'proxy': proxy,
        'nodeLabel': node_label,
        'connections': targets,
    }
    with RUNTIME_LOCK:
        RUNTIME['flight'] = flight
    return flight


def _geo_loop():
    while not STOP_EVENT.is_set():
        t0 = time.time()
        try:
            collect_flight_once()
        except Exception:
            pass
        STOP_EVENT.wait(max(2.0, 4.0 - (time.time() - t0)))


def add_external_traffic(down, up):
    """Traffic generated outside the live HomeProxy core (e.g. probe downloads)."""
    try:
        with EXTERNAL_LOCK:
            EXTERNAL_PENDING['down'] = int(EXTERNAL_PENDING.get('down', 0)) + max(0, int(down or 0))
            EXTERNAL_PENDING['up'] = int(EXTERNAL_PENDING.get('up', 0)) + max(0, int(up or 0))
    except Exception:
        pass


def start():
    init()
    with RUNTIME_LOCK:
        RUNTIME['at'] = _now_ms()
    # initial network info quickly
    try:
        with RUNTIME_LOCK:
            RUNTIME['network'] = _collect_network_info()
            RUNTIME['homeproxy'] = _service_status()
    except Exception:
        pass
    t1 = threading.Thread(target=_live_loop, name='hp-live', daemon=True)
    t2 = threading.Thread(target=_slow_loop, name='hp-slow', daemon=True)
    t3 = threading.Thread(target=_geo_loop, name='hp-geo', daemon=True)
    t1.start()
    t2.start()
    t3.start()
    return t1, t2, t3


def snapshot():
    with RUNTIME_LOCK:
        rt = json.loads(json.dumps(RUNTIME))
    return rt


def get_traffic_series():
    return traffic_series()
