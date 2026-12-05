/* -*- coding: utf-8 -*-
 * 串口扫描共用逻辑：配置页与标定页都走这一份。
 *
 * 后端只有一个扫描任务（/api/calibration/scan，独立线程 + 取消位），
 * 所以这里也只维护一份状态；两个页面各自提供进度条 DOM 与回填回调。
 *
 * 为什么要抽出来：原先配置页只调 /api/serial_ports 列设备名，标定页才做
 * 逐口逐波特率的协议嗅探。用户在配置页"扫"完只得到一串 COM 号，不知道
 * 哪个口在播 RTCM、波特率是多少，还要再去标定页扫一遍。两页共用同一套
 * 扫描后，配置页点结果行就能把串口 + 波特率一起带进表单。
 */
(function (global) {
  'use strict';

  var STATE = {
    running: false,
    ports: [],
    progress: [],
    available: [],
    summary: null,
    cancelled: false,
    error: ''
  };
  var pollTimer = null;
  var pollBusy = false;

  // 两个接口的端口名**字段名不一样**，是个真坑：
  //   GET /api/serial_ports           → ports[].device
  //   GET /api/calibration/scan/status → ports[].port
  function portName(p) {
    if (!p) return '';
    return String(p.device || p.port || '').trim();
  }

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  // 把后端一帧状态 assimilation 进本地状态。结果按端口名索引替换，
  // 重扫时不追加旧结果 —— 拔掉一个口后它不该还留在表里。
  function absorb(data) {
    data = data || {};
    STATE.running = !!data.running;
    STATE.ports = data.ports || [];
    STATE.progress = data.progress || [];
    STATE.summary = data.summary || null;
    // 系统串口清单首帧就有，配置页按它估进度条分母。
    STATE.available = data.available || STATE.available || [];
    STATE.cancelled = !!data.cancelled;
    STATE.error = data.error || '';
  }

  function clearPoll() {
    if (pollTimer !== null) {
      global.clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function familyLabel(family, t) {
    var key = 'cal.scan.fam.' + family;
    var text = t(key);
    return (text === key) ? (family || '—') : text;
  }

  // 判定列优先用后端给的 class（rtk / gnss），没有才退回 family。
  // family 只回答"是不是 GNSS 设备"，class 才回答"能不能差分"。
  function verdictLabel(p, t) {
    var cls = p && p.class;
    if (cls) {
      var key = 'cal.scan.class.' + cls;
      var text = t(key);
      if (text !== key) return text;
    }
    return familyLabel(p && p.family, t);
  }

  function verdictTip(p, t) {
    var cls = p && p.class;
    if (!cls) return '';
    var key = 'cal.scan.class.' + cls + '.tip';
    var text = t(key);
    return (text === key) ? '' : text;
  }

  function kindLabel(kind, t) {
    if (!kind) return '';
    var key = 'cal.scan.kind.' + kind;
    var text = t(key);
    return (text === key) ? '' : text;
  }

  // USB CDC 口没有波特率概念，显示"直连"而不是一个假数字。
  // 置信度低的扫值挂一个 ? 让人复核，别把猜测包装成定论。
  function baudCellHtml(p, t) {
    if (p.baud_fixed === false) {
      return '<span class="scan-ratefree">' + escapeHtml(t('cal.scan.baud.ratefree')) + '</span>';
    }
    if (!p.baud) return '—';
    var html = escapeHtml(String(p.baud));
    if ((p.confidence || 'low') !== 'high') {
      html += ' <span class="scan-warn" title="'
        + escapeHtml(t('cal.scan.confirm.tip')) + '">?</span>';
    }
    return html;
  }

  function vendorTip(p, t) {
    var lines = (p.vendor_evidence || []).slice();
    if (!lines.length) lines = [t('cal.scan.vendor.novidence')];
    var conf = p.vendor_confidence || '';
    if (conf === 'low') lines.push(t('cal.scan.vendor.low'));
    else if (conf === 'medium') lines.push(t('cal.scan.vendor.medium'));
    return lines.join('\n');
  }

  function vendorCellHtml(p, t) {
    var vendor = p.vendor || '';
    if (!vendor) {
      return '<span class="scan-vendor is-unknown" title="'
        + escapeHtml(t('cal.scan.vendor.unknown.tip')) + '">—</span>';
    }
    var html = '<span class="scan-vendor" title="' + escapeHtml(vendorTip(p, t)) + '">'
      + escapeHtml(vendor) + '</span>';
    var model = p.model || '';
    if (model) {
      // 型号常自带厂名前缀（RTCM-1033 的 `Quectel  LG290P`），去掉重复。
      var short = model.replace(
        new RegExp('^' + vendor.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*', 'i'), '');
      if (short && short !== model) model = short;
      html += '<div class="scan-model">' + escapeHtml(model) + '</div>';
    }
    return html;
  }

  // 进度事件 → 一行人话。phase: start / passive / fallback / active。
  function formatEvent(ev, t) {
    if (!ev) return '';
    if (typeof ev === 'string') return ev;
    var port = ev.port || '';
    var baud = ev.baud ? String(ev.baud) : '';
    if (ev.phase === 'start') return t('cal.scan.ev.start', { port: port });
    if (ev.phase === 'fallback') return t('cal.scan.ev.fallback', { port: port });
    if (ev.phase === 'active') return t('cal.scan.ev.active', { port: port, baud: baud });
    return t('cal.scan.ev.passive', { port: port, baud: baud });
  }

  /** 结果表 HTML。t 由调用页注入（两页共用 i18n.js，签名一致）。 */
  function tableHtml(ports, current, t) {
    ports = ports || [];
    if (!ports.length) {
      return '<p class="scan-note">' + escapeHtml(t('cal.scan.empty_row')) + '</p>';
    }
    var rows = ports.map(function (p, idx) {
      var feats = (p.features || []).map(function (f, i) {
        var key = 'cal.scan.feature.' + f;
        var label = t(key);
        if (label === key) label = f;
        return '<span class="scan-feat' + (i === 0 ? ' is-primary' : '') + '">'
          + escapeHtml(label) + '</span>';
      }).join('');
      var detail = (p.description || '');
      if (p.vid && p.pid) detail += (detail ? ' · ' : '') + p.vid + ':' + p.pid;
      var kind = kindLabel(p.kind, t);
      if (kind) detail += (detail ? ' · ' : '') + kind;
      var rowClass = 'scan-row scan-fam-' + escapeHtml(p.class || p.family || 'unknown');
      if ((p.confidence || 'low') !== 'high' && p.family === 'gnss') rowClass += ' is-unverified';
      if (portName(p) === current) rowClass += ' is-current';
      return ''
        + '<tr class="' + rowClass + '" data-idx="' + idx + '" title="'
        + escapeHtml(t('cal.scan.row.tip')) + '">'
        + '<td><span class="scan-dev"><span class="scan-dot"></span>'
        + escapeHtml(portName(p)) + '</span></td>'
        + '<td class="scan-baud">' + baudCellHtml(p, t) + '</td>'
        + '<td class="scan-verdict" title="' + escapeHtml(verdictTip(p, t)) + '">'
        + escapeHtml(verdictLabel(p, t)) + '</td>'
        + '<td class="scan-vendor-cell">' + vendorCellHtml(p, t) + '</td>'
        + '<td><div class="scan-feats">' + (feats || '<span class="scan-note">—</span>') + '</div></td>'
        + '<td class="scan-note">' + escapeHtml(p.note || '') + '</td>'
        + '<td class="scan-desc">' + escapeHtml(detail) + '</td>'
        + '</tr>';
    }).join('');
    var head = ['port', 'baud', 'family', 'vendor', 'features', 'note', 'desc'];
    return '<table class="scan-table"><thead><tr>'
      + head.map(function (k) {
        return '<th>' + escapeHtml(t('cal.scan.col.' + k)) + '</th>';
      }).join('')
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
  }

  /**
   * 点行回填。onPick(portInfo) 由页面提供，负责写自己的输入框。
   * getPorts 可选：配置页的数传扫描要把 GNSS 口从表里剔除，行索引必须跟
   * 它实际渲染的那份数组一致，不能再用全局 STATE.ports。
   */
  function bindTable(wrap, onPick, afterPick, getPorts) {
    if (!wrap) return;
    wrap.addEventListener('click', function (ev) {
      var tr = ev.target.closest ? ev.target.closest('.scan-row') : null;
      if (!tr) return;
      var idx = parseInt(tr.dataset.idx, 10);
      var list = (typeof getPorts === 'function') ? getPorts() : (STATE.ports || []);
      var p = list[idx];
      if (!p) return;
      if (typeof onPick === 'function') onPick(p);
      if (typeof afterPick === 'function') afterPick(tr, p);
    });
  }

  /** 快速枚举系统串口（只列名字，不做嗅探）。 */
  function enumerate() {
    return fetch('/api/serial_ports', { credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (data) {
        if (data && data.ports) {
          data.ports = data.ports.map(function (p) {
            return { device: portName(p), description: p.description || '' };
          });
        }
        return data;
      });
  }

  /**
   * 启动协议嗅探。POST 返回 202 后按 1 秒轮询推进，直到 running=false。
   * 回调：onFrame(data) 每帧；onDone(data) 结束；onError(message) 失败。
   * 只发一个请求：后端是全局单例任务，重复点会拿到 409。
   */
  function start(opts) {
    opts = opts || {};
    if (STATE.running) {
      // 已在运行：接管现有状态并继续轮询，不能把第一次扫描改成错误。
      if (typeof opts.onFrame === 'function') opts.onFrame(STATE);
      poll(opts);
      return Promise.resolve(true);
    }
    clearPoll();
    pollBusy = false;
    STATE = {
      running: true, ports: [], progress: [], available: [], summary: null,
      cancelled: false, error: ''
    };
    var body = { ports: [], active: opts.active !== false };
    if (opts.bauds && opts.bauds.length) body.bauds = opts.bauds;
    return fetch('/api/calibration/scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify(body)
    })
      .then(function (r) {
        if (r.status === 401) { global.location.href = '/login'; throw new Error('unauth'); }
        return r.json().then(function (data) { return { status: r.status, data: data }; });
      })
      .then(function (r) {
        // 页面刷新、另一标签页或双击竞态都会拿到 409。响应里有当前扫描
        // 快照时必须接回它，否则会清空正在跑的进度并隐藏“停止扫描”。
        if (r.status === 409 && r.data && r.data.scan && r.data.scan.running) {
          absorb(r.data.scan);
          if (typeof opts.onFrame === 'function') opts.onFrame(STATE);
          poll(opts);
          return true;
        }
        if (!r.data || !r.data.ok) {
          throw new Error((r.data && r.data.error) || ('HTTP ' + r.status));
        }
        if (r.data.scan) {
          absorb(r.data.scan);
          if (typeof opts.onFrame === 'function') opts.onFrame(STATE);
        }
        poll(opts);
        return true;
      })
      .catch(function (err) {
        if (err && err.message === 'unauth') return false;
        clearPoll();
        pollBusy = false;
        STATE.running = false;
        STATE.error = err.message;
        if (typeof opts.onError === 'function') opts.onError(err.message);
        return false;
      });
  }

  function poll(opts) {
    if (!STATE.running || pollBusy) return;
    // 接管已有扫描时可能已有一个定时器待触发，先清掉再发本轮请求。
    clearPoll();
    pollBusy = true;
    fetch('/api/calibration/scan/status', { credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (res) {
        pollBusy = false;
        if (!res || !res.ok) return;
        absorb(res.scan || {});
        if (typeof opts.onFrame === 'function') opts.onFrame(STATE);
        if (STATE.running) {
          pollTimer = global.setTimeout(function () { poll(opts); }, 1000);
          return;
        }
        clearPoll();
        if (typeof opts.onDone === 'function') opts.onDone(STATE);
      })
      .catch(function (err) {
        pollBusy = false;
        clearPoll();
        STATE.running = false;
        STATE.error = err.message;
        if (typeof opts.onError === 'function') opts.onError(err.message);
      });
  }

  function cancel(opts) {
    if (!STATE.running) return Promise.resolve(false);
    return fetch('/api/calibration/scan/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin'
    })
      .then(function (r) {
        if (r.status === 401) { global.location.href = '/login'; throw new Error('unauth'); }
        return r.json();
      })
      .then(function (data) {
        // 真值仍以轮询拿到的 running 为准：后端只置取消位，线程可能还在
        // 收尾最后一档。这里不把 running 改假，避免按钮先亮起来撞 409。
        if (data && data.scan) {
          absorb(data.scan);
          if (opts && typeof opts.onFrame === 'function') opts.onFrame(STATE);
        }
        return true;
      })
      .catch(function (err) {
        if (err && err.message === 'unauth') return false;
        if (opts && typeof opts.onError === 'function') opts.onError(err.message);
        return false;
      });
  }

  global.SerialScan = {
    portName: portName,
    escapeHtml: escapeHtml,
    formatEvent: formatEvent,
    tableHtml: tableHtml,
    bindTable: bindTable,
    absorb: absorb,
    enumerate: enumerate,
    start: start,
    cancel: cancel,
    stopPolling: clearPoll,
    state: function () { return STATE; }
  };
})(window);
