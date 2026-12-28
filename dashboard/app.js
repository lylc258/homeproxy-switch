(function () {
  'use strict';

  const { createApp, ref, reactive, computed, onMounted, onUnmounted } = Vue;
  const ElMessage = ElementPlus.ElMessage;

  const STAT_ICONS = {
    conns: '<svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h10" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
    down: '<svg viewBox="0 0 24 24"><path d="M12 4v13m0 0-5-5m5 5 5-5M5 20h14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    up: '<svg viewBox="0 0 24 24"><path d="M12 20V7m0 0L7 12m5-5 5 5M5 4h14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    traffic: '<svg viewBox="0 0 24 24"><path d="M4 19V5m0 14h16M8 15l3-4 3 2 4-6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    node: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 3v3m0 12v3M3 12h3m12 0h3M5.6 5.6l2.1 2.1m8.6 8.6 2.1 2.1m0-12.8-2.1 2.1M7.7 16.3l-2.1 2.1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>'
  };

  const SITE_COLORS = { google: '#3b82f6', github: '#8b5cf6', facebook: '#2563eb', youtube: '#ef4444', telegram: '#0ea5e9', cn1: '#10b981', cn2: '#059669', intl1: '#3b82f6', intl2: '#8b5cf6' };
  const DEFAULT_SITE_TARGETS = [
    { key: 'google', name: 'Google', url: 'https://www.google.com/favicon.ico' },
    { key: 'github', name: 'GitHub', url: 'https://github.com/favicon.ico' },
    { key: 'facebook', name: 'Facebook', url: 'https://www.facebook.com/favicon.ico' },
    { key: 'youtube', name: 'YouTube', url: 'https://www.youtube.com/favicon.ico' }
  ];
  const DEFAULT_SCORE_WEIGHTS = { handshake: 30, handshakeJitter: 30, siteLatency: 20, download: 20 };
  const SCORE_WEIGHT_DEFS = [
    { key: 'handshake', label: '握手延迟', color: '#3b82f6' },
    { key: 'handshakeJitter', label: '握手抖动', color: '#8b5cf6' },
    { key: 'siteLatency', label: '站点延迟', color: '#10b981' },
    { key: 'download', label: '站点下载', color: '#f59e0b' }
  ];

  const MAP_W = 1000;
  const MAP_H = 400;
  const MAP_LAT_TOP = 84;
  const MAP_LAT_BOTTOM = -60;

  function projectGeo(lat, lon) {
    const la = Math.max(MAP_LAT_BOTTOM, Math.min(MAP_LAT_TOP, Number(lat) || 0));
    const lo = Math.max(-180, Math.min(180, Number(lon) || 0));
    return {
      x: (lo + 180) / 360 * MAP_W,
      y: (MAP_LAT_TOP - la) / (MAP_LAT_TOP - MAP_LAT_BOTTOM) * MAP_H
    };
  }

  function arcPath(a, b) {
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const dist = Math.hypot(dx, dy);
    if (dist < 4) return `M ${a.x.toFixed(1)} ${a.y.toFixed(1)} L ${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
    const lift = Math.min(130, Math.max(22, dist * 0.32));
    const nx = -dy / dist;
    const ny = dx / dist;
    const sign = ny > 0 ? -1 : 1;
    const cx = (a.x + b.x) / 2 + nx * lift * sign;
    const cy = (a.y + b.y) / 2 + ny * lift * sign;
    return `M ${a.x.toFixed(1)} ${a.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
  }

  function pad2(n) { return String(n).padStart(2, '0'); }

  function fmtBytes(n, digits) {
    n = Number(n) || 0;
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    const d = digits == null ? (i === 0 ? 0 : (n >= 100 ? 0 : n >= 10 ? 1 : 2)) : digits;
    return n.toFixed(d) + ' ' + units[i];
  }
  function fmtRate(bps) {
    bps = Number(bps) || 0;
    if (bps < 1024) return Math.round(bps) + ' B/s';
    if (bps < 1024 * 1024) return (bps / 1024).toFixed(1) + ' KB/s';
    return (bps / 1024 / 1024).toFixed(2) + ' MB/s';
  }
  function fmtNum(n, digits) {
    if (n == null || !Number.isFinite(Number(n))) return '—';
    const v = Number(n);
    if (Math.abs(v) >= 100) return v.toFixed(digits == null ? 0 : digits);
    return v.toFixed(digits == null ? 1 : digits);
  }
  function fmtDateTime(ts) {
    if (!ts) return '—';
    const d = new Date(ts);
    if (isNaN(d.getTime())) return '—';
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }
  function fmtShortTime(ts) {
    if (!ts) return '—';
    const d = new Date(ts);
    if (isNaN(d.getTime())) return '—';
    const now = new Date();
    if (d.toDateString() === now.toDateString()) return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }
  function fmtRelative(ts) {
    if (!ts) return '—';
    const diff = Math.max(0, Date.now() - ts);
    if (diff < 5000) return '刚刚';
    if (diff < 60000) return Math.floor(diff / 1000) + ' 秒前';
    if (diff < 3600000) return Math.floor(diff / 60000) + ' 分钟前';
    if (diff < 86400000) return Math.floor(diff / 3600000) + ' 小时前';
    return Math.floor(diff / 86400000) + ' 天前';
  }
  function fmtDuration(sec) {
    sec = Number(sec) || 0;
    if (sec < 60) return sec + ' 秒';
    if (sec < 3600) return Math.floor(sec / 60) + ' 分 ' + (sec % 60) + ' 秒';
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (h < 24) return h + ' 小时 ' + m + ' 分';
    return Math.floor(h / 24) + ' 天 ' + (h % 24) + ' 小时';
  }
  function gradeClass(score) {
    if (score == null) return 'none';
    if (score >= 70) return 'good';
    if (score >= 30) return 'fair';
    return 'poor';
  }
  function gradeLabel(score) {
    if (score == null) return '未评分';
    if (score >= 85) return '极佳';
    if (score >= 70) return '良好';
    if (score >= 30) return '一般';
    return '较差';
  }
  function stateInfo(state) {
    switch (state) {
      case 'healthy': return { cls: 'state-healthy', label: '健康' };
      case 'degraded': return { cls: 'state-degraded', label: '可用率偏低' };
      case 'down': return { cls: 'state-down', label: '不可用' };
      default: return { cls: 'state-untested', label: '未探测' };
    }
  }
  function latencyClass(ms) {
    if (ms == null) return 'none';
    if (ms <= 100) return 'low';
    if (ms <= 300) return 'mid';
    return 'high';
  }
  function bwInfo(n) {
    if (!n) return { main: '—', sub: '', failed: false };
    if (n.downloadFailed) return { main: '测速失败', sub: '已扣分', failed: true };
    if (n.download != null) return { main: fmtNum(n.download, 1) + ' Mbps', sub: n.provisional ? '估算' : '实测', failed: false };
    return { main: '未测', sub: '使用估算分', failed: false };
  }
  function eventKindLabel(kind) {
    return kind === 'switch' ? '切换' : kind === 'error' ? '错误' : kind === 'probe' ? '探测' : kind === 'config' ? '配置' : (kind || '日志');
  }

  async function api(path, opts, timeoutMs) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs || 15000);
    try {
      const res = await fetch(path, Object.assign({ signal: ctrl.signal, headers: { 'Content-Type': 'application/json' } }, opts || {}));
      const text = await res.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch (e) { data = { error: text }; }
      if (!res.ok) throw new Error((data && (data.error || data.message)) || ('HTTP ' + res.status));
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  const App = {
    setup() {
      const overview = ref(null);
      const nodesData = ref(null);
      const siteData = ref(null);
      const connsData = ref(null);
      const clock = ref('');
      const tick = ref(Date.now());

      const autoSelect = ref(false);
      const savingAuto = ref(false);
      const showPublicIp = ref(false);
      const flightMapOn = ref(true);
      const probeLocalUntil = ref(0);
      const switchBusyId = ref(null);

      const nodeSearch = ref('');
      const nodeFilter = ref('all');
      const nodeSort = ref('score');
      const activeTab = ref('overview');

      const settingsVisible = ref(false);
      const savingSettings = ref(false);
      const settingsForm = reactive({});
      const probeIntervalMin = computed({
        get: () => Math.max(1, Math.round((Number(settingsForm.probeIntervalSec) || 0) / 60)),
        set: (v) => {
          const n = Math.max(1, Math.round(Number(v) || 1));
          settingsForm.probeIntervalSec = n * 60;
        }
      });
      const probeIntervalMaxMin = computed(() => Math.max(1, Math.floor((Number(settingsForm.scoreWindowMinutes) || 60) / 3)));
      const probeIntervalInvalid = computed(() => Math.round((Number(settingsForm.probeIntervalSec) || 0) / 60) > probeIntervalMaxMin.value);

      function weightValue(key) {
        const w = settingsForm.scoreWeights;
        const v = (w && typeof w === 'object') ? Number(w[key]) : NaN;
        return Number.isFinite(v) ? Math.round(v) : DEFAULT_SCORE_WEIGHTS[key];
      }
      const weightSegments = computed(() => SCORE_WEIGHT_DEFS.map(d => Object.assign({}, d, { value: weightValue(d.key) })));
      const weightHandles = computed(() => {
        const vals = SCORE_WEIGHT_DEFS.map(d => weightValue(d.key));
        let acc = 0;
        const out = [];
        for (let i = 0; i < 3; i++) {
          acc += vals[i];
          out.push({
            index: i,
            left: acc,
            leftLabel: SCORE_WEIGHT_DEFS[i].label,
            rightLabel: SCORE_WEIGHT_DEFS[i + 1].label
          });
        }
        return out;
      });
      let weightDrag = null;

      function startWeightDrag(index, ev) {
        if (!settingsForm.scoreWeights || typeof settingsForm.scoreWeights !== 'object') {
          settingsForm.scoreWeights = Object.assign({}, DEFAULT_SCORE_WEIGHTS);
        }
        const bar = document.getElementById('scoreWeightBar');
        if (!bar) return;
        ev.preventDefault();
        weightDrag = { index, rect: bar.getBoundingClientRect() };
        window.addEventListener('pointermove', onWeightDragMove);
        window.addEventListener('pointerup', endWeightDrag, { once: true });
      }
      function onWeightDragMove(ev) {
        if (!weightDrag || !settingsForm.scoreWeights) return;
        const idx = weightDrag.index;
        const leftKey = SCORE_WEIGHT_DEFS[idx].key;
        const rightKey = SCORE_WEIGHT_DEFS[idx + 1].key;
        const vals = SCORE_WEIGHT_DEFS.map(d => weightValue(d.key));
        const beforeSum = vals.slice(0, idx).reduce((a, b) => a + b, 0);
        const pairSum = vals[idx] + vals[idx + 1];
        const minW = 0;
        let pct = (ev.clientX - weightDrag.rect.left) / weightDrag.rect.width * 100;
        pct = Math.max(beforeSum + minW, Math.min(beforeSum + pairSum - minW, pct));
        let leftW = Math.round(pct - beforeSum);
        leftW = Math.max(minW, Math.min(pairSum - minW, leftW));
        settingsForm.scoreWeights[leftKey] = leftW;
        settingsForm.scoreWeights[rightKey] = pairSum - leftW;
      }
      function endWeightDrag() {
        weightDrag = null;
        window.removeEventListener('pointermove', onWeightDragMove);
      }
      const scoreFormulaText = computed(() => {
        const ov = overview.value;
        const w = (ov && ov.settings && ov.settings.scoreWeights) || DEFAULT_SCORE_WEIGHTS;
        const v = k => {
          if (w && w[k] != null) return w[k];
          if (k === 'handshakeJitter' && w && w.siteJitter != null) return w.siteJitter;
          return DEFAULT_SCORE_WEIGHTS[k];
        };
        return `握手延迟 ${v('handshake')}% · 握手抖动 ${v('handshakeJitter')}% · 站点延迟 ${v('siteLatency')}% · 站点下载 ${v('download')}%`;
      });

      const loading = { overview: false, nodes: false, site: false, conns: false };
      let prevProbeRunning = false;
      let intervals = [];

      const hpRunning = computed(() => !!(overview.value && overview.value.service && overview.value.service.homeproxyRunning));
      const probeBusy = computed(() => {
        const ov = overview.value;
        if (!ov) return false;
        return !!(ov.service.probeRunning || (nodesData.value && nodesData.value.probeRunning) || tick.value < probeLocalUntil.value);
      });
      const probeProgress = computed(() => {
        if (!probeBusy.value) return '';
        const lp = (overview.value && overview.value.lastProbe) || {};
        const total = Number(lp.total) || 0;
        if (total <= 0) return '';
        const tested = Math.max(0, Math.min(total, Number(lp.tested) || 0));
        return `(${tested}/${total})`;
      });
      const current = computed(() => (overview.value && overview.value.current) || {});
      const alternatives = computed(() => (overview.value && overview.value.alternatives) || []);
      const ringDash = computed(() => {
        const s = current.value.score;
        return s == null ? 0 : Math.max(0, Math.min(100, s)) / 100 * 251.327;
      });
      const summary = computed(() => (overview.value && overview.value.summary) || {});
      const traffic = computed(() => (overview.value && overview.value.traffic) || { today: { up: 0, down: 0 }, hourly: [], daily: [] });

      const statCards = computed(() => {
        const ov = overview.value || {};
        const conns = ov.connections || {};
        const pt = ov.proxyTraffic || { up: 0, down: 0 };
        const today = (ov.traffic && ov.traffic.today) || { up: 0, down: 0 };
        const s = ov.summary || {};
        return [
          { icon: 'conns', cls: 'blue', label: '活跃连接', value: conns.count || 0, unit: '条', sub: `累计 ${fmtBytes((conns.downloadTotal || 0) + (conns.uploadTotal || 0))}` },
          { icon: 'down', cls: 'cyan', label: '实时下载', value: fmtRate(pt.down), unit: '', sub: 'HomeProxy 代理流量' },
          { icon: 'up', cls: 'green', label: '实时上传', value: fmtRate(pt.up), unit: '', sub: 'HomeProxy 代理流量' },
          { icon: 'traffic', cls: 'blue', label: '今日下行', value: fmtBytes(today.down), unit: '', sub: '今日累计接收' },
          { icon: 'traffic', cls: 'purple', label: '今日上行', value: fmtBytes(today.up), unit: '', sub: '今日累计发送' },
          { icon: 'node', cls: 'orange', label: '可用节点', value: s.usable == null ? '—' : String(s.usable), unit: `/ ${s.total == null ? '—' : s.total}`, sub: `综合评分 ${s.score == null ? '—' : s.score} · 失败 ${s.failed || 0}` }
        ];
      });

      function sparkData(history) {
        const pts = (history || []).slice(-36);
        const vals = pts.map(p => p.delay).filter(v => v != null);
        if (!vals.length) return { path: '', last: null };
        const min = Math.min.apply(null, vals);
        const max = Math.max.apply(null, vals);
        const span = Math.max(1, max - min);
        const stepX = pts.length > 1 ? 116 / (pts.length - 1) : 0;
        let path = '';
        let last = null;
        pts.forEach((p, i) => {
          if (p.delay == null) return;
          const x = 2 + i * stepX;
          const y = 30 - ((p.delay - min) / span) * 24;
          path += (path ? ' L ' : 'M ') + x.toFixed(1) + ' ' + y.toFixed(1);
          last = { x: x.toFixed(1), y: y.toFixed(1) };
        });
        return { path, last };
      }

      const siteCards = computed(() => {
        const ov = overview.value;
        const sites = (ov && ov.site && ov.site.sites) || (siteData.value && siteData.value.sites) || [];
        const hist = (ov && ov.site && ov.site.history) || (siteData.value && siteData.value.history) || {};
        return sites.map(s => {
          const sp = sparkData(hist[s.id]);
          return Object.assign({}, s, {
            ok: !s.error && s.ms != null,
            sparkPath: sp.path,
            sparkLast: sp.last,
            sparkColor: SITE_COLORS[s.id] || '#3b82f6'
          });
        });
      });
      const siteUpdatedText = computed(() => {
        const ts = (overview.value && overview.value.site && overview.value.site.testedAt) || (siteData.value && siteData.value.testedAt);
        return ts ? `最近测试 ${fmtShortTime(ts)}` : '--';
      });

      const networkItems = computed(() => {
        const ov = overview.value || {};
        const net = ov.network || {};
        const ex = ov.exit || {};
        const routingNames = {
          bypass_mainland_china: '绕过中国大陆', gfwlist: 'GFW 列表', global: '全局代理',
          proxy_mainland_china: '代理中国大陆', custom: '自定义'
        };
        const proxyNames = { redirect_tproxy: 'Redirect + TProxy', redirect: 'Redirect', tproxy: 'TProxy', tun: 'TUN', redirect_tun: 'Redirect + TUN' };
        const exitText = ex.ip ? `${ex.ip}${ex.country ? ' · ' + ex.country : ''}${ex.colo ? ' · ' + ex.colo : ''}` : '检测中…';
        return [
          ['WAN IPv4', net.wanIp || '—'],
          ['WAN IPv6', net.wanIp6 || '—'],
          ['默认网关', net.gateway || '—'],
          ['内网地址', net.lanIp || '—'],
          ['代理出口', exitText],
          ['代理模式', proxyNames[net.proxyMode] || net.proxyMode || '—'],
          ['分流模式', routingNames[net.routingMode] || net.routingMode || '—'],
          ['监听端口', `mixed ${net.mixedPort || 5330} · dns ${net.dnsPort || 5333}${net.tproxyPort ? ' · tproxy ' + net.tproxyPort : ''}`]
        ];
      });

      const summaryText = computed(() => {
        const s = summary.value;
        return `可用 ${s.usable == null ? 0 : s.usable}/${s.total == null ? 0 : s.total} · 综合评分 ${s.score == null ? '—' : s.score}`;
      });
      const siteTargets = computed(() => {
        const s = (nodesData.value && nodesData.value.settings) || (overview.value && overview.value.settings) || {};
        return s.siteTargets || [];
      });

      const nodeList = computed(() => {
        const base = (nodesData.value && nodesData.value.nodes) || [];
        let arr = base.slice();
        const q = nodeSearch.value.trim().toLowerCase();
        if (q) {
          arr = arr.filter(n => (n.label || '').toLowerCase().includes(q) || (n.server || '').toLowerCase().includes(q) || (n.id || '').toLowerCase().includes(q));
        }
        if (nodeFilter.value === 'healthy') {
          arr = arr.filter(n => n.state === 'healthy' || n.state === 'degraded');
        } else if (nodeFilter.value === 'measured') {
          arr = arr.filter(n => n.download != null && !n.downloadFailed);
        }
        const nullLast = v => v == null ? 1 : 0;
        if (nodeSort.value === 'latency') {
          arr.sort((a, b) => nullLast(a.latency) - nullLast(b.latency) || (a.latency || 0) - (b.latency || 0));
        } else if (nodeSort.value === 'bandwidth') {
          arr.sort((a, b) => nullLast(a.download) - nullLast(b.download) || (b.download || 0) - (a.download || 0));
        } else if (nodeSort.value === 'name') {
          arr.sort((a, b) => (a.label || '').localeCompare(b.label || '', 'zh-CN'));
        } else {
          arr.sort((a, b) => nullLast(a.score) - nullLast(b.score) || (b.score || -1) - (a.score || -1) || (a.latency == null ? 999999 : a.latency) - (b.latency == null ? 999999 : b.latency));
        }
        return arr;
      });

      const scoreBars = computed(() => {
        const hist = ((nodesData.value && nodesData.value.history) || []).slice(-60);
        return hist.map(h => ({
          score: h.score,
          cls: gradeClass(h.score),
          height: h.score == null ? 4 : Math.max(6, Math.min(100, h.score)),
          tip: `${fmtDateTime(h.at)} · 评分 ${h.score == null ? '—' : h.score} · 可用 ${h.usable}/${h.total}`
        }));
      });
      const scoreHistoryInfo = computed(() => {
        const hist = ((nodesData.value && nodesData.value.history) || []).slice(-60);
        if (!hist.length) return '--';
        const last = hist[hist.length - 1];
        return `最近 ${hist.length} 次 · 最新 ${last.score == null ? '—' : last.score} 分 · ${fmtShortTime(last.at)}`;
      });

      const hourlyBars = computed(() => {
        const hourly = (traffic.value && traffic.value.hourly) || [];
        if (!hourly.length) return [];
        const W = 720, H = 196, padL = 6, padR = 6, padT = 14, padB = 26;
        const maxVal = Math.max(1, ...hourly.map(h => Math.max(h.down || 0, h.up || 0)));
        const n = hourly.length;
        const slot = (W - padL - padR) / n;
        const w = Math.max(3, slot * 0.32);
        const chartH = H - padT - padB;
        const baseY = H - padB;
        return hourly.map((h, i) => {
          const x = padL + i * slot;
          const downH = (h.down || 0) / maxVal * chartH;
          const upH = (h.up || 0) / maxVal * chartH;
          return {
            key: h.key || i,
            label: h.label || '',
            cx: +(x + slot / 2).toFixed(1),
            x: +(x + slot * 0.12).toFixed(1),
            w: +w.toFixed(1),
            downY: +(baseY - Math.max(1, downH)).toFixed(1),
            downH: +Math.max(0.5, downH).toFixed(1),
            upX: +(x + slot * 0.12 + w + 1).toFixed(1),
            upY: +(baseY - Math.max(0.5, upH)).toFixed(1),
            upH: +Math.max(0.5, upH).toFixed(1),
            tip: `${h.label || h.key} · 下行 ${fmtBytes(h.down)} · 上行 ${fmtBytes(h.up)}`
          };
        });
      });

      const speedPaths = computed(() => {
        const hist = ((overview.value && overview.value.speedHistory) || []);
        if (hist.length < 2) return null;
        const W = 640, H = 180, pad = 8;
        const maxV = Math.max(1024, ...hist.map(p => Math.max(p.down || 0, p.up || 0)));
        const n = hist.length;
        const pathFor = key => hist.map((p, i) => {
          const x = pad + i * (W - pad * 2) / (n - 1);
          const y = H - pad - (p[key] || 0) / maxV * (H - pad * 2);
          return `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`;
        }).join(' ');
        const downPath = pathFor('down');
        const upPath = pathFor('up');
        const last = hist[hist.length - 1];
        return {
          downPath,
          upPath,
          downArea: downPath + ` L ${W - pad} ${H - pad} L ${pad} ${H - pad} Z`,
          upArea: upPath + ` L ${W - pad} ${H - pad} L ${pad} ${H - pad} Z`,
          lastDownY: +(H - pad - (last.down || 0) / maxV * (H - pad * 2)).toFixed(1),
          lastUpY: +(H - pad - (last.up || 0) / maxV * (H - pad * 2)).toFixed(1)
        };
      });

      const connRows = computed(() => ((connsData.value && connsData.value.connections) || []).slice(0, 40));

      let flightRaf = 0;
      let flightAnimStart = 0;

      const flightModel = computed(() => {
        const f = (overview.value && overview.value.flight) || {};
        const home = f.home;
        const proxy = f.proxy;
        const rawConns = f.connections || [];
        const arcs = [];
        const movers = [];
        const nodes = [];
        if (!home || home.lat == null || home.lon == null) {
          return { arcs, movers, nodes, hasDest: false };
        }
        const hp = projectGeo(home.lat, home.lon);
        nodes.push({ id: 'home', x: hp.x, y: hp.y, color: '#34d399', proxy: false, label: '我的位置', sub: home.label || '', full: '' });
        const palette = ['#f472b6', '#a78bfa', '#fb923c', '#4ade80', '#60a5fa', '#facc15'];
        let origin = hp;
        if (proxy && proxy.lat != null && proxy.lon != null) {
          const pp = projectGeo(proxy.lat, proxy.lon);
          origin = pp;
          nodes.push({ id: 'proxy', x: pp.x, y: pp.y, color: '#fbbf24', proxy: true, label: '代理节点', sub: proxy.label || proxy.node || '', full: proxy.node || '' });
          arcs.push({ id: 'trunk', d: arcPath(hp, pp), color: '#38bdf8' });
          movers.push({ id: 'trunk', color: '#7dd3fc' });
        }
        const grouped = [];
        const seenLoc = {};
        rawConns.forEach(c => {
          if (c.lat == null || c.lon == null) return;
          const key = Number(c.lat).toFixed(1) + ',' + Number(c.lon).toFixed(1);
          if (seenLoc[key]) {
            seenLoc[key].count += 1;
            if (seenLoc[key].hosts.length < 4) seenLoc[key].hosts.push(c.host);
            return;
          }
          const item = Object.assign({}, c, { count: 1, hosts: [c.host] });
          seenLoc[key] = item;
          grouped.push(item);
        });
        grouped.slice(0, 6).forEach((c, i) => {
          const tp = projectGeo(c.lat, c.lon);
          const color = palette[i % palette.length];
          const id = 't' + i;
          const from = (c.viaProxy && proxy) ? origin : hp;
          arcs.push({ id, d: arcPath(from, tp), color });
          movers.push({ id, color });
          const extra = c.count > 1 ? ' +' + (c.count - 1) : '';
          const rawLabel = (c.hosts[0] || c.host || '') + extra;
          const label = rawLabel.length > 26 ? rawLabel.slice(0, 24) + '…' : rawLabel;
          nodes.push({ id: 'n' + i, x: tp.x, y: tp.y, color, proxy: false, label, sub: c.label || c.country || '', full: c.hosts.join(', ') });
        });
        return { arcs, movers, nodes, hasDest: grouped.length > 0 };
      });

      function updateFlightDot(id, p) {
        const pathEl = document.getElementById('flight-path-' + id);
        const dotEl = document.getElementById('flight-dot-' + id);
        if (!pathEl || !dotEl) return;
        if (!(p >= 0 && p <= 1)) {
          dotEl.setAttribute('opacity', '0');
          return;
        }
        let len = 0;
        try { len = pathEl.getTotalLength(); } catch (e) { return; }
        if (!len) {
          dotEl.setAttribute('opacity', '0');
          return;
        }
        const pt = pathEl.getPointAtLength(len * Math.min(1, p));
        dotEl.setAttribute('cx', pt.x.toFixed(1));
        dotEl.setAttribute('cy', pt.y.toFixed(1));
        dotEl.setAttribute('opacity', p >= 0.985 ? '0' : '1');
      }

      function flightTick(now) {
        if (!flightAnimStart) flightAnimStart = now;
        const t = ((now - flightAnimStart) % 4200) / 1000;
        if (flightMapOn.value && overview.value) {
          const fm = flightModel.value;
          const hasTrunk = fm.arcs.some(a => a.id === 'trunk');
          if (hasTrunk) updateFlightDot('trunk', Math.min(1, t / 1.3));
          const targetIds = fm.movers.filter(m => m.id !== 'trunk').map(m => m.id);
          targetIds.forEach((id, i) => {
            const start = hasTrunk ? (1.0 + i * 0.22) : (i * 0.14);
            updateFlightDot(id, (t - start) / 1.7);
          });
        }
        flightRaf = requestAnimationFrame(flightTick);
      }

      function onFlightMapToggle(val) {
        try { localStorage.setItem('hp.flightMapOn', val ? '1' : '0'); } catch (e) {}
        flightAnimStart = performance.now();
      }

      function ranked(items, maxKey, limit) {
        const arr = (items || []).map(it => Object.assign({}, it, {
          total: (it.up || 0) + (it.down || 0)
        }));
        const max = Math.max(1, ...arr.map(it => maxKey ? it[maxKey] : it.total));
        return arr.slice(0, limit || 8).map(it => Object.assign(it, { pct: Math.max(4, (maxKey ? it[maxKey] : it.total) / max * 100) }));
      }
      const topDevices = computed(() => ranked(connsData.value && connsData.value.topDevices));
      const topHosts = computed(() => ranked(connsData.value && connsData.value.topHosts, null, 10));
      const topChains = computed(() => ranked(connsData.value && connsData.value.topChains, 'conns'));

      const eventsDesc = computed(() => ((overview.value && overview.value.events) || []).slice().reverse());
      const lastProbeText = computed(() => {
        const lp = (overview.value && overview.value.lastProbe) || {};
        if (lp.startedAt && !lp.finishedAt) {
          const total = Number(lp.total) || 0;
          const tested = Number(lp.tested) || 0;
          return total > 0 ? `正在探测 ${tested}/${total}` : '正在探测';
        }
        if (!lp.finishedAt) return '尚未探测';
        return `最近探测 ${fmtDateTime(lp.finishedAt)} · ${lp.ok ? '成功' : '失败'}${lp.ok ? ` · ${lp.succeeded || 0}/${lp.tested || 0}` : ''}`;
      });

      function componentsTip(row) {
        const c = row.components || {};
        return `站点延迟 ${c.latency == null ? '—' : c.latency} · 握手抖动 ${c.jitter == null ? '—' : c.jitter} · 站点下载 ${c.download == null ? '—' : c.download} · 握手延迟 ${c.handshake == null ? '—' : c.handshake}`;
      }
      function tcpHandshakeTip(row) {
        const raw = (row.tcpAttempts || []).map(x => x == null ? '失败' : (Math.round(Number(x)) + 'ms')).join(' / ') || '—';
        const lat = row.tcpLatencySmooth != null ? row.tcpLatencySmooth : row.tcpLatency;
        const jit = row.tcpJitterSmooth != null ? row.tcpJitterSmooth : row.tcpJitter;
        return `本轮 3 次串行握手：${raw}；本轮平均 ${row.tcpLatency == null ? '—' : fmtNum(row.tcpLatency, 1) + 'ms'}，抖动 ${row.tcpJitter == null ? '—' : fmtNum(row.tcpJitter, 1) + 'ms'}；评分使用近 60 分钟内平滑中位数（延迟 ${row.tcpSmoothLatencyCount || 0} 次 / 抖动 ${row.tcpSmoothJitterCount || 0} 次）：${lat == null ? '—' : fmtNum(lat, 1) + 'ms'} / ±${jit == null ? '—' : fmtNum(jit, 1) + 'ms'}`;
      }
      function nodeRowClass({ row }) {
        return row.isCurrent ? 'current-row' : '';
      }
      function chainText(row) {
        const curLabel = (current.value && current.value.label) || '代理节点';
        const chains = (row.chains && row.chains.length) ? row.chains.slice() : (row.outbound ? [row.outbound] : []);
        const mapped = chains.map(c => {
          if (c === 'main-out') return curLabel;
          if (c === 'main-udp-out') return curLabel + ' (UDP)';
          if (c === 'direct-out') return '直连';
          if (c === 'block-out') return '拦截';
          return c;
        });
        return mapped.join(' → ') || '—';
      }
      function chainIsDirect(row) {
        return /直连/.test(chainText(row));
      }
      function isSensitiveNetItem(label) {
        return ['WAN IPv4', 'WAN IPv6', '默认网关', '内网地址'].includes(label);
      }
      function onPublicIpToggle(val) {
        try { localStorage.setItem('hp.showPublicIp', val ? '1' : '0'); } catch (e) {}
      }
      function siteTargetShort(t) {
        if (!t) return '';
        const shortMap = { google: 'G', github: 'GH', facebook: 'FB', youtube: 'YT', telegram: 'TG' };
        if (shortMap[t.key]) return shortMap[t.key];
        if (t.key === 'cn1') return '内1';
        if (t.key === 'cn2') return '内2';
        if (t.key === 'intl1') return '外1';
        if (t.key === 'intl2') return '外2';
        return (t.name || t.key || '').slice(0, 2);
      }
      function siteLatText(row, t) {
        const e = row && row.siteLatency && row.siteLatency[t.key];
        if (e && e.ms != null) return Math.round(e.ms) + 'ms';
        if (e && e.at && !e.ok) return e.skipped ? '—' : '×';
        return '—';
      }
      function siteLatClass(row, t) {
        const e = row && row.siteLatency && row.siteLatency[t.key];
        if (!e || e.ms == null || !e.ok) return 'none';
        return latencyBand(e.ms, 1);
      }
      function latencyBand(ms, scale) {
        if (ms == null) return 'none';
        const s = scale == null ? 1 : scale;
        if (ms <= 350 * s) return 'low';
        if (ms <= 800 * s) return 'mid';
        return 'high';
      }
      function latencyTextClass(ms, scale) {
        const b = latencyBand(ms, scale);
        return b === 'none' ? 'lat-none' : ('lat-' + b);
      }
      function siteDefaultName(idx) {
        const d = DEFAULT_SITE_TARGETS[idx] || DEFAULT_SITE_TARGETS[0];
        return '留空默认：' + d.name;
      }
      function siteDefaultUrl(idx) {
        const d = DEFAULT_SITE_TARGETS[idx] || DEFAULT_SITE_TARGETS[0];
        return '留空默认：' + d.url;
      }

      async function loadOverview() {
        if (loading.overview) return;
        loading.overview = true;
        try {
          const ov = await api('/api/overview');
          overview.value = ov;
          autoSelect.value = !!(ov.settings && ov.settings.autoSelect);
          const nowRunning = !!(ov.service && ov.service.probeRunning);
          if (prevProbeRunning && !nowRunning) {
            probeLocalUntil.value = 0;
            loadNodes();
            loadSite();
            loadConns();
          }
          if (nowRunning) probeLocalUntil.value = 0;
          prevProbeRunning = nowRunning;
        } catch (e) {
          console.warn('overview', e);
        } finally {
          loading.overview = false;
        }
      }
      async function loadNodes() {
        if (loading.nodes) return;
        loading.nodes = true;
        try {
          nodesData.value = await api('/api/nodes');
        } catch (e) {
          console.warn('nodes', e);
        } finally {
          loading.nodes = false;
        }
      }
      async function loadSite() {
        if (loading.site) return;
        loading.site = true;
        try {
          siteData.value = await api('/api/site');
        } catch (e) {
          console.warn('site', e);
        } finally {
          loading.site = false;
        }
      }
      async function loadConns() {
        if (loading.conns) return;
        loading.conns = true;
        try {
          connsData.value = await api('/api/connections');
        } catch (e) {
          console.warn('connections', e);
        } finally {
          loading.conns = false;
        }
      }

      async function triggerProbe() {
        try {
          const r = await api('/api/action/probe', { method: 'POST', body: '{}' });
          if (r.ok) {
            probeLocalUntil.value = Date.now() + 180000;
            if (overview.value) {
              overview.value.service.probeRunning = true;
              if (overview.value.lastProbe) {
                overview.value.lastProbe.finishedAt = null;
                overview.value.lastProbe.startedAt = Date.now();
                overview.value.lastProbe.tested = 0;
              }
            }
            ElMessage.success('已开始节点探测，视节点数量和超时情况约需 2–3 分钟');
          } else {
            ElMessage.warning(r.error || '探测已在运行中');
          }
        } catch (e) {
          ElMessage.error('触发探测失败：' + e.message);
        }
      }

      async function switchNode(row) {
        if (!row || !row.id || switchBusyId.value || row.isCurrent) return;
        switchBusyId.value = row.id;
        ElMessage.info('正在切换至 ' + (row.label || row.id) + '…');
        try {
          const r = await api('/api/action/select', { method: 'POST', body: JSON.stringify({ id: row.id }) }, 95000);
          if (r.ok) ElMessage.success(r.message || ('已切换到 ' + (row.label || row.id)));
          else ElMessage.error(r.error || r.message || '切换失败');
        } catch (e) {
          ElMessage.error('切换失败：' + e.message);
        } finally {
          switchBusyId.value = null;
          await Promise.allSettled([loadOverview(), loadNodes()]);
        }
      }

      async function onAutoToggle(val) {
        savingAuto.value = true;
        try {
          const r = await api('/api/action/settings', { method: 'POST', body: JSON.stringify({ autoSelect: val }) });
          if (r.ok) ElMessage.success(val ? '已开启自动优选' : '已关闭自动优选（仅保留手动切换）');
          else {
            autoSelect.value = !val;
            ElMessage.error(r.error || '保存失败');
          }
        } catch (e) {
          autoSelect.value = !val;
          ElMessage.error('保存失败：' + e.message);
        } finally {
          savingAuto.value = false;
          loadOverview();
        }
      }

      function openSettings() {
        const s = (overview.value && overview.value.settings) || {};
        Object.keys(s).forEach(k => {
          const v = s[k];
          settingsForm[k] = (Array.isArray(v) || (v && typeof v === 'object')) ? JSON.parse(JSON.stringify(v)) : v;
        });
        if (!Array.isArray(settingsForm.siteTargets) || settingsForm.siteTargets.length !== 4) {
          settingsForm.siteTargets = DEFAULT_SITE_TARGETS.map((d, i) => ({
            key: d.key,
            name: d.name,
            url: d.url
          }));
        }
        const sw = (settingsForm.scoreWeights && typeof settingsForm.scoreWeights === 'object') ? settingsForm.scoreWeights : {};
        settingsForm.scoreWeights = {
          handshake: Number.isFinite(Number(sw.handshake)) ? Math.round(Number(sw.handshake)) : DEFAULT_SCORE_WEIGHTS.handshake,
          handshakeJitter: Number.isFinite(Number(sw.handshakeJitter != null ? sw.handshakeJitter : sw.siteJitter)) ? Math.round(Number(sw.handshakeJitter != null ? sw.handshakeJitter : sw.siteJitter)) : DEFAULT_SCORE_WEIGHTS.handshakeJitter,
          siteLatency: Number.isFinite(Number(sw.siteLatency)) ? Math.round(Number(sw.siteLatency)) : DEFAULT_SCORE_WEIGHTS.siteLatency,
          download: Number.isFinite(Number(sw.download)) ? Math.round(Number(sw.download)) : DEFAULT_SCORE_WEIGHTS.download
        };
        settingsVisible.value = true;
      }
      async function saveSettings() {
        if (probeIntervalInvalid.value) {
          ElMessage.warning('探测间隔不能超过评分窗口的 1/3（当前最多 ' + probeIntervalMaxMin.value + ' 分钟，需保证评分窗口 ≥ 3×探测间隔）');
          return;
        }
        savingSettings.value = true;
        try {
          const r = await api('/api/action/settings', { method: 'POST', body: JSON.stringify(settingsForm) });
          if (r.ok) {
            ElMessage.success('设置已保存');
            settingsVisible.value = false;
            await Promise.allSettled([loadOverview(), loadNodes()]);
          } else {
            ElMessage.error(r.error || '保存失败');
          }
        } catch (e) {
          ElMessage.error('保存失败：' + e.message);
        } finally {
          savingSettings.value = false;
        }
      }

      function updateClock() {
        const d = new Date();
        clock.value = `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
        tick.value = Date.now();
      }

      function setTab(tab) {
        if (!['overview', 'nodes', 'logs'].includes(tab)) return;
        activeTab.value = tab;
        try {
          if (tab === 'overview') history.replaceState(null, '', location.pathname + location.search);
          else history.replaceState(null, '', '#' + tab);
        } catch (e) {}
        if (tab === 'nodes' && !nodesData.value) loadNodes();
      }

      onMounted(async () => {
        const initialTab = (location.hash || '').replace('#', '');
        if (['overview', 'nodes', 'logs'].includes(initialTab)) activeTab.value = initialTab;
        try { showPublicIp.value = localStorage.getItem('hp.showPublicIp') === '1'; } catch (e) {}
        try {
          flightMapOn.value = localStorage.getItem('hp.flightMapOn') !== '0';
        } catch (e) {}
        updateClock();
        flightRaf = requestAnimationFrame(flightTick);
        intervals.push(setInterval(updateClock, 1000));
        await Promise.allSettled([loadOverview(), loadNodes(), loadSite(), loadConns()]);
        intervals.push(setInterval(() => {
          if (document.hidden) return;
          loadOverview();
          if (probeBusy.value) loadNodes();
        }, 2000));
        intervals.push(setInterval(() => { if (!document.hidden) loadConns(); }, 2000));
        intervals.push(setInterval(() => { if (!document.hidden) loadSite(); }, 10000));
        intervals.push(setInterval(() => { if (!document.hidden) loadNodes(); }, 15000));
      });
      onUnmounted(() => {
        intervals.forEach(clearInterval);
        intervals = [];
        if (flightRaf) cancelAnimationFrame(flightRaf);
        endWeightDrag();
      });

      return {
        overview, nodesData, siteData, connsData, clock, tick,
        autoSelect, savingAuto, showPublicIp, onPublicIpToggle, isSensitiveNetItem, probeBusy, probeProgress, hpRunning,
        flightMapOn, onFlightMapToggle, flightModel,
        current, alternatives, ringDash, summary, traffic,
        statCards, statIcons: STAT_ICONS,
        siteCards, siteUpdatedText, networkItems,
        siteTargets,
        weightSegments, weightHandles, startWeightDrag, scoreFormulaText,
        summaryText, nodeSearch, nodeFilter, nodeSort, nodeList, scoreBars, scoreHistoryInfo,
        hourlyBars, speedPaths, connRows, topDevices, topHosts, topChains,
        eventsDesc, lastProbeText, switchBusyId,
        activeTab, setTab,
        settingsVisible, savingSettings, settingsForm,
        probeIntervalMin, probeIntervalMaxMin, probeIntervalInvalid,
        fmtNum, fmtBytes, fmtRate, fmtDateTime, fmtShortTime, fmtRelative, fmtDuration,
        gradeClass, gradeLabel, stateInfo, latencyClass, bwInfo, eventKindLabel,
        componentsTip, tcpHandshakeTip, nodeRowClass, chainText, chainIsDirect,
        siteTargetShort, siteLatText, siteLatClass, latencyTextClass,
        siteDefaultName, siteDefaultUrl,
        triggerProbe, switchNode, onAutoToggle, openSettings, saveSettings
      };
    }
  };

  const app = createApp(App);
  app.use(ElementPlus, { locale: ElementPlusLocaleZhCn });
  app.mount('#app');
})();
