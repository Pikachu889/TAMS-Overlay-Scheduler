/* Shared formatting, status components, and progress normalization (Phase 32).
 * Reused across both User and Admin workspaces without duplicating transfer logic.
 * Contains zero secrets or provider credentials.
 */
(function (root) {
  'use strict';

  function initializeTheme(storageKey, fallback) {
    const html = root.document.documentElement;
    const systemTheme = root.matchMedia('(prefers-color-scheme: dark)');

    function resolveTheme() {
      const preference = html.dataset.themePreference;
      html.dataset.theme = preference === 'system'
        ? (systemTheme.matches ? 'dark' : 'light')
        : preference;
    }

    function applyTheme(preference) {
      html.dataset.themePreference = ['system', 'light', 'dark'].includes(preference)
        ? preference
        : fallback;
      resolveTheme();
      try { root.localStorage.setItem(storageKey, html.dataset.themePreference); } catch {}
    }

    let cached;
    try { cached = root.localStorage.getItem(storageKey); } catch {}
    applyTheme(cached);
    systemTheme.addEventListener('change', () => {
      if (html.dataset.themePreference === 'system') resolveTheme();
    });
    return applyTheme;
  }

  function prefersReducedMotion() {
    const doc = root.document;
    if (!doc) return false;
    const pref = doc.documentElement.getAttribute('data-reduced-motion');
    if (pref === 'reduce') return true;
    if (pref === 'normal') return false;
    try {
      return Boolean(root.matchMedia && root.matchMedia('(prefers-reduced-motion: reduce)').matches);
    } catch {
      return false;
    }
  }

  const _toggleSquashBound = new WeakSet();
  function bindToggleSquash(rootEl) {
    const target = rootEl || root.document;
    if (!target || _toggleSquashBound.has(target)) return;
    _toggleSquashBound.add(target);
    target.addEventListener('change', (e) => {
      const inp = e.target;
      if (!inp || inp.type !== 'checkbox') return;
      const wrap = inp.closest && inp.closest('.studio-toggle');
      if (!wrap) return;
      if (prefersReducedMotion()) {
        inp.removeAttribute('data-toggle-motion');
        return;
      }
      inp.dataset.toggleMotion = inp.checked ? 'on' : 'off';
      if (inp._tamsToggleTimer) clearTimeout(inp._tamsToggleTimer);
      inp._tamsToggleTimer = setTimeout(() => {
        inp.removeAttribute('data-toggle-motion');
      }, 220);
    });
  }

  const _holdBound = new WeakSet();
  function bindHoldToConfirm(btn, opts) {
    if (!btn || _holdBound.has(btn)) return;
    _holdBound.add(btn);
    const o = opts || {};
    const durationMs = Math.max(400, Number(o.durationMs || 1000));
    const onConfirm = typeof o.onConfirm === 'function' ? o.onConfirm : () => {};
    const onOpenDialog = typeof o.onOpenDialog === 'function' ? o.onOpenDialog : onConfirm;

    btn.classList.add('hold-confirm-btn');
    if (!btn.querySelector('.hold-ring-svg')) {
      const ring = btn.ownerDocument.createElement('span');
      ring.className = 'hold-ring-wrap';
      ring.setAttribute('aria-hidden', 'true');
      ring.innerHTML = '<svg class="hold-ring-svg" viewBox="0 0 20 20" aria-hidden="true">'
        + '<circle class="hold-ring-track" cx="10" cy="10" r="8" fill="none" stroke-width="2.2"/>'
        + '<circle class="hold-ring-progress" cx="10" cy="10" r="8" fill="none" stroke-width="2.2"/>'
        + '</svg>';
      btn.prepend(ring);
    }

    let rafId = null;
    let startedAt = 0;
    let holdFired = false;
    let suppressClickUntil = 0;

    function cancelHold(suppressIfHeld) {
      const elapsed = startedAt > 0 ? (performance.now() - startedAt) : 0;
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
      if (suppressIfHeld && elapsed >= 180) {
        suppressClickUntil = Date.now() + 350;
      }
      startedAt = 0;
      btn.removeAttribute('data-holding');
      btn.style.setProperty('--hold-progress', '0');
    }

    function step(now) {
      if (btn.disabled || !btn.isConnected) {
        cancelHold(false);
        return;
      }
      const p = Math.min(1, Math.max(0, (now - startedAt) / durationMs));
      btn.style.setProperty('--hold-progress', p.toFixed(3));
      if (p >= 1) {
        cancelHold(false);
        holdFired = true;
        suppressClickUntil = Date.now() + 450;
        onConfirm();
        return;
      }
      rafId = requestAnimationFrame(step);
    }

    btn.addEventListener('pointerdown', (e) => {
      if (btn.disabled || e.button !== 0) return;
      holdFired = false;
      startedAt = performance.now();
      btn.dataset.holding = 'true';
      btn.style.setProperty('--hold-progress', '0');
      rafId = requestAnimationFrame(step);
    });
    btn.addEventListener('pointerup', () => cancelHold(true));
    btn.addEventListener('pointerleave', () => cancelHold(true));
    btn.addEventListener('pointercancel', () => cancelHold(true));
    btn.addEventListener('blur', () => cancelHold(false));
    btn.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && rafId !== null) {
        e.preventDefault();
        cancelHold(false);
      }
    });
    btn.addEventListener('click', (e) => {
      if (holdFired || Date.now() < suppressClickUntil) {
        e.preventDefault();
        e.stopPropagation();
        holdFired = false;
        return;
      }
      onOpenDialog(e);
    });
  }

  const _pillObservers = new WeakSet();
  function syncPillGlide(container, activeSelector) {
    if (!container) return;
    const sel = activeSelector || '[aria-pressed="true"], [aria-selected="true"]';
    const active = container.querySelector(sel);
    let ind = container.querySelector(':scope > .pill-glide-indicator');
    if (!active || !active.offsetWidth) {
      if (ind) ind.hidden = true;
      return;
    }
    if (!ind) {
      ind = container.ownerDocument.createElement('span');
      ind.className = 'pill-glide-indicator';
      ind.setAttribute('aria-hidden', 'true');
      container.prepend(ind);
    }
    ind.hidden = false;
    ind.style.width = `${active.offsetWidth}px`;
    ind.style.height = `${active.offsetHeight}px`;
    ind.style.transform = `translate3d(${active.offsetLeft}px, ${active.offsetTop}px, 0)`;
    if (!container.hasAttribute('data-glide-ready')) {
      requestAnimationFrame(() => container.setAttribute('data-glide-ready', 'true'));
    }
  }

  function bindPillGlide(container, activeSelector) {
    if (!container) return;
    container.classList.add('has-pill-glide');
    syncPillGlide(container, activeSelector);
    if (_pillObservers.has(container) || typeof ResizeObserver === 'undefined') return;
    _pillObservers.add(container);
    const ro = new ResizeObserver(() => syncPillGlide(container, activeSelector));
    ro.observe(container);
  }

  function setButtonProgressState(btn, state, opts) {
    if (!btn) return;
    const o = opts || {};
    const st = String(state || 'idle').toLowerCase();
    if (btn._tamsBtnStateTimer) {
      clearTimeout(btn._tamsBtnStateTimer);
      btn._tamsBtnStateTimer = null;
    }
    if (st === 'idle') {
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
      btn.removeAttribute('data-btn-state');
      btn.style.removeProperty('--btn-progress');
      btn.classList.remove('is-loading');
      if (btn.dataset.origLabel) {
        btn.textContent = btn.dataset.origLabel;
        delete btn.dataset.origLabel;
      }
      if (btn.dataset.lockedWidth) {
        btn.style.minWidth = '';
        delete btn.dataset.lockedWidth;
      }
      return;
    }

    if (!btn.dataset.origLabel) btn.dataset.origLabel = btn.textContent;
    if (!btn.dataset.lockedWidth) {
      const w = Math.ceil(btn.getBoundingClientRect().width);
      if (w > 0) {
        btn.dataset.lockedWidth = String(w);
        btn.style.minWidth = `${w}px`;
      }
    }
    btn.dataset.btnState = st;
    if (st === 'pending' || st === 'indeterminate' || st === 'determinate') {
      btn.disabled = true;
      btn.setAttribute('aria-busy', 'true');
      btn.classList.add('is-loading');
      if (o.label) btn.textContent = o.label;
      if (st === 'determinate') {
        const pct = Math.min(100, Math.max(0, Number(o.percent || 0)));
        btn.style.setProperty('--btn-progress', `${pct}%`);
      } else {
        btn.style.removeProperty('--btn-progress');
      }
    } else if (st === 'success') {
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
      btn.classList.remove('is-loading');
      btn.style.setProperty('--btn-progress', '100%');
      if (o.label) btn.textContent = o.label;
      const ms = prefersReducedMotion() ? 0 : Number(o.resetMs || 420);
      if (ms > 0) {
        btn._tamsBtnStateTimer = setTimeout(() => setButtonProgressState(btn, 'idle'), ms);
      }
    } else if (st === 'retry') {
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
      btn.classList.remove('is-loading');
      btn.style.removeProperty('--btn-progress');
      if (o.label) btn.textContent = o.label;
    }
  }

  function animateFlipReorder(container, beforeRects, selector) {
    if (!container || !beforeRects || beforeRects.size === 0 || prefersReducedMotion()) return;
    const sel = selector || '[data-transfer-id]';
    const items = [...container.querySelectorAll(sel)];
    if (items.length === 0 || items.length > 40) return;
    for (const el of items) {
      const id = el.dataset.transferId;
      const prev = beforeRects.get(id);
      if (!prev) continue;
      const next = el.getBoundingClientRect();
      const dx = prev.left - next.left;
      const dy = prev.top - next.top;
      if (Math.abs(dx) < 1 && Math.abs(dy) < 1) continue;
      el.style.transition = 'none';
      el.style.transform = `translate3d(${dx}px, ${dy}px, 0)`;
      void el.offsetWidth;
      el.style.transition = 'transform var(--dur-toggle, 200ms) var(--ease-calm)';
      el.style.transform = '';
      setTimeout(() => {
        if (el.isConnected) {
          el.style.transition = '';
          el.style.transform = '';
        }
      }, 240);
    }
  }

  function renderHeartIcon(filled) {
    const isFilled = Boolean(filled);
    const fill = isFilled ? 'currentColor' : 'none';
    return `<svg class="fav-heart-svg" viewBox="0 0 16 16" fill="${fill}" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">`
      + '<path d="M8 13.4s-5.3-3.2-5.3-7A3.1 3.1 0 0 1 8 4.4a3.1 3.1 0 0 1 5.3 2c0 3.8-5.3 7-5.3 7z"/>'
      + '</svg><span class="fav-ripple" aria-hidden="true"></span>';
  }

  function bindSegmentedTabs(tablist) {
    const tabs = [...tablist.querySelectorAll('[role="tab"]')].filter(tab => !tab.disabled);
    const doc = tablist.ownerDocument;

    function select(selected) {
      for (const tab of tabs) {
        const active = tab === selected;
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
        doc.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
      }
      syncPillGlide(tablist, '[role="tab"][aria-selected="true"]');
    }

    for (const [index, tab] of tabs.entries()) {
      tab.addEventListener('click', () => select(tab));
      tab.addEventListener('keydown', event => {
        const next = {
          ArrowRight: (index + 1) % tabs.length,
          ArrowLeft: (index + tabs.length - 1) % tabs.length,
          Home: 0,
          End: tabs.length - 1,
        }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        select(tabs[next]);
        tabs[next].focus();
      });
    }
    bindPillGlide(tablist, '[role="tab"][aria-selected="true"]');
  }

  function _intlLocale(locale) {
    return locale === 'ur-Latn' ? 'en-PK' : (locale || 'en');
  }

  function formatBytes(n, locale) {
    const num = Number(n || 0);
    try {
      return `${new Intl.NumberFormat(_intlLocale(locale)).format(num)} B`;
    } catch {
      return `${num} B`;
    }
  }

  function formatDate(iso, locale) {
    if (!iso) return '';
    try {
      return new Intl.DateTimeFormat(_intlLocale(locale), {
        dateStyle: 'short',
        timeStyle: 'medium',
      }).format(new Date(iso));
    } catch {
      return iso;
    }
  }

  function formatEta(etaSeconds, unavailableLabel) {
    const fallback = unavailableLabel || 'Unavailable';
    if (etaSeconds === null || etaSeconds === undefined || Number.isNaN(etaSeconds)) {
      return fallback;
    }
    const sec = Math.max(0, Math.round(etaSeconds));
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    return `${m}m ${sec % 60}s`;
  }

  function renderStatusBadge(state) {
    const s = String(state || 'unknown').toLowerCase();
    const cls = ['verified', 'uploaded', 'downloaded', 'available', 'completed'].includes(s)
      ? 'ok'
      : (['failed', 'unavailable', 'cancelled'].includes(s)
          ? 'err'
          : (['queued', 'running', 'splitting', 'uploading', 'downloading', 'verifying', 'in_flight', 'paused'].includes(s) ? 'warn' : ''));
    const cue = cls === 'ok' ? '✓' : (cls === 'err' ? '!' : (cls === 'warn' ? '…' : '•'));
    return `<span class="badge ${cls}"><span class="badge-dot" aria-hidden="true"></span><span class="badge-cue" aria-hidden="true">${cue}</span><span>${s}</span></span>`;
  }

  function renderEmptyState(title, description) {
    const t = String(title || 'Nothing here yet');
    const d = description ? `<span class="empty-state-desc">${description}</span>` : '';
    return `<div class="empty-state"><span class="empty-state-title">${t}</span>${d}</div>`;
  }

  function renderFileRow(item, actionsHtml) {
    const name = String((item && item.filename) || '');
    const sizeLabel = String((item && item.size_label) || '');
    const note = item && item.note
      ? ` <small class="file-row-meta" style="color:var(--warn-ink)">${item.note}</small>`
      : '';
    return `<li class="file-row"><span class="file-row-main"><strong>${name}</strong>${sizeLabel ? ` <small class="file-row-meta">(${sizeLabel})</small>` : ''}${note}</span>${actionsHtml || ''}</li>`;
  }

  function renderLoadingState(message) {
    const msg = String(message || 'Loading…');
    return `<div class="loading-state" role="status" aria-live="polite"><span class="spinner" aria-hidden="true"></span><span>${msg}</span></div>`;
  }

  function normalizeProgress(st) {
    if (!st || !st.active) {
      return {
        active: false,
        state: 'idle',
        percent: null,
        indeterminate: false,
        bytes_uploaded: 0,
        bytes_downloaded: 0,
        bytes_verified: 0,
        throughput_mbps: 0,
        eta_seconds: null,
      };
    }
    const size = Number(st.size_bytes || 0);
    if (size <= 0) {
      return {
        active: true,
        state: st.state || 'idle',
        percent: null,
        indeterminate: true,
        bytes_uploaded: Number(st.bytes_uploaded || 0),
        bytes_downloaded: Number(st.bytes_downloaded || 0),
        bytes_verified: Number(st.bytes_verified || 0),
        throughput_mbps: Number(st.throughput_mbps || 0),
        eta_seconds: st.eta_seconds ?? null,
      };
    }
    const done = st.state === 'downloading'
      ? Number(st.bytes_downloaded || 0)
      : (st.verified ? size : Number(st.bytes_uploaded || 0));
    return {
      active: true,
      state: st.state || 'idle',
      percent: Math.min(100, Math.max(0, Math.round((done / size) * 100))),
      indeterminate: false,
      bytes_uploaded: Number(st.bytes_uploaded || 0),
      bytes_downloaded: Number(st.bytes_downloaded || 0),
      bytes_verified: Number(st.bytes_verified || 0),
      throughput_mbps: Number(st.throughput_mbps || 0),
      eta_seconds: st.eta_seconds ?? null,
    };
  }

  function renderProviderSummaryRows(destinations, usageMap) {
    const grouped = {};
    for (const d of (destinations || [])) {
      const p = d.provider || 'unknown';
      if (!grouped[p]) grouped[p] = { provider: p, total: 0, ready: 0, max_mib: d.max_chunk_mib || '—' };
      grouped[p].total += 1;
      if (d.configured) grouped[p].ready += 1;
    }
    const usage = usageMap || {};
    return Object.values(grouped).map(g => {
      const u = usage[g.provider] || {};
      const chunks = Number(u.chunks_recorded || 0);
      const transfers = Number(u.transfers_using || 0);
      const avail = g.ready > 0 ? 'available' : 'unavailable';
      const usageTxt = (chunks > 0 || transfers > 0)
        ? `${chunks} chunk(s) · ${transfers} transfer(s)`
        : 'No transfers yet';
      return `<tr><td><strong>${_esc(g.provider)}</strong></td><td>${renderStatusBadge(avail)}</td><td>${g.ready}/${g.total}</td><td>${_esc(g.max_mib)} MiB</td><td>${_esc(usageTxt)}</td></tr>`;
    }).join('');
  }

  function renderModeBadge(mode) {
    const m = String(mode || 'unknown').toLowerCase();
    if (m === 'live') {
      return '<span class="badge warn"><span class="badge-dot" aria-hidden="true"></span><span>Live</span></span>';
    }
    if (m === 'simulated') {
      return '<span class="badge"><span class="badge-dot" aria-hidden="true"></span><span>Simulated</span></span>';
    }
    if (m === 'mock') {
      return '<span class="badge"><span class="badge-dot" aria-hidden="true"></span><span>Mock</span></span>';
    }
    return `<span class="badge"><span class="badge-dot" aria-hidden="true"></span><span>${_esc(m)}</span></span>`;
  }

  function summarizeComparison(records) {
    const bucket = () => ({
      runs: 0,
      bytes_uploaded: 0,
      bytes_downloaded: 0,
      bytes_verified: 0,
      http_429s: 0,
      reroutes: 0,
      _durSum: 0,
      _durCount: 0,
    });
    const out = { tams: bucket(), rr: bucket(), liveRuns: 0, simRuns: 0 };
    for (const r of (records || [])) {
      const m = String(r.mode || '').toLowerCase();
      if (m === 'live') out.liveRuns += 1;
      else out.simRuns += 1;
      const pol = String(r.policy || '').toLowerCase() === 'rr' ? 'rr' : 'tams';
      const b = out[pol];
      b.runs += 1;
      if (typeof r.bytes_uploaded === 'number') b.bytes_uploaded += r.bytes_uploaded;
      if (typeof r.bytes_downloaded === 'number') b.bytes_downloaded += r.bytes_downloaded;
      if (typeof r.bytes_verified === 'number') b.bytes_verified += r.bytes_verified;
      if (typeof r.http_429s === 'number') b.http_429s += r.http_429s;
      if (typeof r.reroutes === 'number') b.reroutes += r.reroutes;
      if (typeof r.total_duration_s === 'number' && !Number.isNaN(r.total_duration_s)) {
        b._durSum += r.total_duration_s;
        b._durCount += 1;
      }
    }
    for (const key of ['tams', 'rr']) {
      const b = out[key];
      b.avg_duration_s = b._durCount > 0 ? (b._durSum / b._durCount) : null;
      delete b._durSum;
      delete b._durCount;
    }
    return out;
  }

  function formatActionableError(message, context) {
    const summary = String(message || 'Something went wrong.').trim();
    const low = summary.toLowerCase();
    const ctx = String(context || '').toLowerCase();
    let nextAction = 'Review the details above and retry the action.';
    if (low.includes('source') && (low.includes('empty') || low.includes('required') || low.includes('missing') || low.includes('select') || low.includes('no file'))) {
      nextAction = 'Select one or more files in the dropzone or enter a local path, then try again.';
    } else if (low.includes('destination') || low.includes('no ready') || low.includes('unconfigured')) {
      nextAction = 'Select at least one ready destination under Destinations, then retry.';
    } else if (low.includes('409') || low.includes('already exists') || low.includes('overwrite')) {
      nextAction = 'Choose Overwrite to replace the file or pick a different save folder.';
    } else if (low.includes('missing remote') || low.includes('unavailable') || low.includes('remote copy')) {
      nextAction = 'Check provider readiness in Admin -> Providers, or re-upload from a local copy.';
    } else if (low.includes('traversal') || low.includes('invalid') || ctx === 'settings') {
      nextAction = 'Fix the highlighted field and save again, or use Reset to Defaults.';
    } else if (low.includes('failed to fetch') || low.includes('network') || ctx === 'network') {
      nextAction = 'Confirm the local TAMS service is running, then click Refresh or retry.';
    } else if (ctx === 'import') {
      nextAction = 'Select a valid TAMS manifest JSON export and try importing again.';
    } else if (ctx === 'storage') {
      nextAction = 'Preview cleanup again to verify eligible files before deleting.';
    }
    return { summary, nextAction };
  }

  const _ICON_PATHS = {
    upload: '<path d="M8 10V2M5 5l3-3 3 3"/><path d="M2.5 11v2a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1v-2"/>',
    library: '<path d="M2.5 4.5a1 1 0 0 1 1-1h3l1.5 1.5h4.5a1 1 0 0 1 1 1v6.5a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1z"/>',
    activity: '<polyline points="1.5,8.5 4.5,8.5 6.5,3.5 9.5,12.5 11.5,8.5 14.5,8.5"/>',
    settings: '<circle cx="8" cy="8" r="2.2"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M12.4 3.6l-1.1 1.1M4.7 11.3l-1.1 1.1"/>',
    overview: '<rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/><rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/>',
    providers: '<rect x="2" y="2.5" width="12" height="4" rx="1"/><rect x="2" y="9.5" width="12" height="4" rx="1"/><circle cx="4.5" cy="4.5" r="0.6"/><circle cx="4.5" cy="11.5" r="0.6"/>',
    experiments: '<path d="M6 2h4M6.5 2v4L3 12.5a1 1 0 0 0 .9 1.5h8.2a1 1 0 0 0 .9-1.5L9.5 6V2"/>',
    reports: '<path d="M4 2h5.5L13 5.5V13a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z"/><path d="M9 2v4h4M5.5 9h5M5.5 11.5h3.5"/>',
    brand: '<circle cx="3.5" cy="8" r="1.8"/><circle cx="12.5" cy="3.8" r="1.8"/><circle cx="12.5" cy="12.2" r="1.8"/><path d="M5.2 7.2l5.6-2.6M5.2 8.8l5.6 2.6"/>',
    list: '<path d="M2.5 4h11M2.5 8h11M2.5 12h11"/>',
    grid: '<rect x="2.5" y="2.5" width="4.5" height="4.5" rx="0.8"/><rect x="9" y="2.5" width="4.5" height="4.5" rx="0.8"/><rect x="2.5" y="9" width="4.5" height="4.5" rx="0.8"/><rect x="9" y="9" width="4.5" height="4.5" rx="0.8"/>',
    refresh: '<path d="M13 8a5 5 0 1 1-1.5-3.6"/><polyline points="11.5,1.8 11.5,4.6 8.7,4.6"/>',
    sun: '<circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/>',
    moon: '<path d="M12.8 9.8A5.4 5.4 0 0 1 6.2 3.2a5.5 5.5 0 1 0 6.6 6.6z"/>',
    chevron: '<polyline points="6,3.5 10.5,8 6,12.5"/>',
    menu: '<path d="M3 4h10M3 8h10M3 12h10"/>',
    search: '<circle cx="7" cy="7" r="4"/><path d="m10 10 3.5 3.5"/>',
    check: '<circle cx="8" cy="8" r="6"/><polyline points="5.3,8.1 7.2,10 10.8,6.2"/>',
    alert: '<circle cx="8" cy="8" r="6"/><path d="M8 5v3.5M8 11h.01"/>',
    info: '<circle cx="8" cy="8" r="6"/><path d="M8 7.5v3.8M8 5h.01"/>',
    download: '<path d="M8 2.5v7.5M5 7.5l3 3 3-3"/><path d="M2.5 12v1a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1v-1"/>',
    eye: '<path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8s-2.5 4.5-6.5 4.5S1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/>',
    folder: '<path d="M2 4.5a1 1 0 0 1 1-1h3l1.3 1.5H13a1 1 0 0 1 1 1v5.5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1z"/>',
    folder_plus: '<path d="M2 4.5a1 1 0 0 1 1-1h3l1.3 1.5H13a1 1 0 0 1 1 1v5.5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1z"/><path d="M8 7v3.5M6.25 8.75h3.5"/>',
    transfers: '<path d="M5 13V3M2.5 5.5L5 3l2.5 2.5"/><path d="M11 3v10M8.5 10.5L11 13l2.5-2.5"/>',
    storage: '<ellipse cx="8" cy="4" rx="5.5" ry="2"/><path d="M2.5 4v8c0 1.1 2.5 2 5.5 2s5.5-.9 5.5-2V4"/><path d="M2.5 8c0 1.1 2.5 2 5.5 2s5.5-.9 5.5-2"/>',
    trash: '<path d="M2.5 4.5h11M6 4.5V3a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5M4.5 4.5l.6 8.5a1 1 0 0 0 1 1h3.8a1 1 0 0 0 1-1l.6-8.5"/>',
    visualizer: '<polyline points="1.5,12 5,6.5 8.5,9.5 11.5,4 14.5,7"/><circle cx="5" cy="6.5" r="1"/><circle cx="11.5" cy="4" r="1"/>',
    scheduler: '<circle cx="8" cy="8" r="6"/><polyline points="8,4.5 8,8 10.8,9.5"/>',
    availability: '<path d="M8 1.8l5 2v4.2c0 3.3-2.2 5.4-5 6.2-2.8-.8-5-2.9-5-6.2V3.8z"/><polyline points="5.7,8.1 7.3,9.7 10.5,6.4"/>',
    diagnostics: '<path d="M2 8h3l2-4 2.5 8 2-4H14"/>',
  };

  function renderIcon(name, className) {
    const inner = _ICON_PATHS[name] || '<circle cx="8" cy="8" r="5"/>';
    const cls = className || 'nav-icon';
    return `<svg class="${_esc(cls)}" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
  }

  function renderSkeletonRows(count, cols) {
    const nRows = Math.max(1, Number(count) || 3);
    const nCols = Math.max(1, Number(cols) || 5);
    const rows = [];
    for (let i = 0; i < nRows; i++) {
      const cells = [];
      for (let c = 0; c < nCols; c++) {
        const w = c === 0 ? '72%' : (c === nCols - 1 ? '60%' : '54%');
        cells.push(`<td><span class="skeleton-line" style="width:${w}" aria-hidden="true"></span></td>`);
      }
      rows.push(`<tr class="skeleton-row" aria-hidden="true">${cells.join('')}</tr>`);
    }
    return rows.join('');
  }

  function renderSkeletonCards(count) {
    const nCards = Math.max(1, Number(count) || 4);
    const cards = [];
    for (let i = 0; i < nCards; i++) {
      cards.push(`<div class="skeleton-card" aria-hidden="true"><div class="skeleton-thumb"></div><div class="skeleton-card-body"><span class="skeleton-line" style="width:76%"></span><span class="skeleton-line" style="width:48%"></span><span class="skeleton-line" style="width:36%"></span></div></div>`);
    }
    return cards.join('');
  }

  function renderSkeletonList(count) {
    const nItems = Math.max(1, Number(count) || 3);
    const items = [];
    for (let i = 0; i < nItems; i++) {
      items.push(`<div class="skeleton-item" aria-hidden="true"><span class="skeleton-line" style="width:${60 + (i % 3) * 12}%"></span><span class="skeleton-line" style="width:38%"></span></div>`);
    }
    return `<div class="skeleton-list" role="status" aria-live="polite" aria-label="Loading">${items.join('')}</div>`;
  }

  function _esc(v) {
    return String(v || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function renderTransferCard(job, opts) {
    const j = job || {};
    const fmtB = (opts && opts.formatBytes) || (n => formatBytes(n));
    const openKeys = opts && opts.openDetailsKeys;
    const isDetailsOpen = (key) => {
      if (!openKeys) return false;
      if (typeof openKeys.has === 'function') return openKeys.has(key);
      return Array.isArray(openKeys) && openKeys.includes(key);
    };
    const dispState = String(j.display_state || j.state || 'queued').toLowerCase();
    const rawState = String(j.state || dispState).toLowerCase();
    const jobId = _esc(j.job_id);
    const detailsKey = `job:${String(j.job_id || '')}`;
    const size = Number(j.size_bytes || 0);
    const up = Number(j.bytes_uploaded || 0);
    const doneChunks = Number(j.completed_chunks || 0);
    const totalChunks = Number(j.total_chunks || 0);
    const isActive = ['queued', 'running', 'splitting', 'uploading', 'downloading', 'verifying'].includes(rawState);
    const isIndet = isActive && size <= 0;
    const pct = j.percent !== null && j.percent !== undefined
      ? Math.min(100, Math.max(0, Number(j.percent)))
      : (['uploaded', 'verified', 'completed'].includes(rawState) ? 100 : (size > 0 ? Math.min(100, Math.round((up / size) * 100)) : 0));
    const pd = j.per_destination_chunks || {};
    const pdEntries = Object.entries(pd).map(([k, v]) => `${_esc(k)}: ${v}`).join(', ') || 'none recorded yet';
    const speedTxt = isActive && Number(j.throughput_mbps || 0) > 0
      ? `<span class="studio-metric">${Number(j.throughput_mbps).toFixed(2)} Mbps</span>`
      : '';
    const etaTxt = isActive
      ? `<span class="studio-metric">ETA: ${formatEta(j.eta_seconds, 'Unavailable')}</span>`
      : '';
    const chunksTxt = `<span class="studio-metric">${doneChunks}/${totalChunks} chunks</span>`;
    const btnAttr = (act) => `data-tc-focus-key="job:${jobId}:${act}" onclick="tcJobAction('${jobId}','${act}',this)"`;
    let actions = '';
    if (isActive) {
      actions = `<button class="sec btn-sm" type="button" ${btnAttr('pause')}>Pause</button>`
        + `<button class="danger btn-sm" type="button" ${btnAttr('cancel')}>Cancel</button>`;
    } else if (rawState === 'paused') {
      actions = `<button class="btn-sm" type="button" ${btnAttr('resume')}>Resume</button>`
        + `<button class="danger btn-sm" type="button" ${btnAttr('cancel')}>Cancel</button>`;
    } else if (['failed', 'cancelled'].includes(rawState)) {
      actions = `<button class="btn-sm" type="button" ${btnAttr('retry')}>Retry</button>`;
    } else {
      actions = `<button class="sec btn-sm" type="button" data-tc-focus-key="job:${jobId}:library" onclick="switchView('library')">Open in Library</button>`;
    }
    let errHtml = '';
    if (j.error) {
      const info = formatActionableError(j.error, 'transfer');
      errHtml = `<div class="tx-card-error" role="alert"><strong>${_esc(info.summary)}</strong><span class="tx-card-next">Next: ${_esc(info.nextAction)}</span></div>`;
    }
    const txRef = j.transfer_id ? ` · Transfer: <code>${_esc(j.transfer_id)}</code>` : '';
    const cardCls = rawState === 'failed' ? 'tx-card is-failed' : 'tx-card';
    return `<article class="${cardCls}" data-job-id="${jobId}" data-tc-state="${_esc(rawState)}">
      <div class="tx-card-head">
        <span class="tx-card-title">${_esc(j.filename)}</span>
        ${renderStatusBadge(dispState)}
      </div>
      <div class="prog-track sm" role="progressbar" aria-label="Progress for ${_esc(j.filename)}" aria-valuemin="0" aria-valuemax="100" ${isIndet ? '' : `aria-valuenow="${Math.round(pct)}"`}>
        <div class="prog-fill${isIndet ? ' indeterminate' : ''}" style="width:${isIndet ? 35 : pct}%"></div>
      </div>
      <div class="tx-card-meta">
        <span class="studio-metric">File: ${fmtB(up)} / ${fmtB(size)} (${isIndet ? 'Indeterminate' : `${Math.round(pct)}%`})</span>
        ${chunksTxt}
        ${speedTxt}
        ${etaTxt}
      </div>
      ${errHtml}
      <div class="tx-card-actions">${actions}</div>
      <details class="tx-card-details" data-tc-details-key="${_esc(detailsKey)}"${isDetailsOpen(detailsKey) ? ' open' : ''}>
        <summary>Destination &amp; chunk details (${doneChunks}/${totalChunks} chunks)</summary>
        <div style="margin-top:4px">Job: <code>${jobId}</code>${txRef} · Per destination: ${pdEntries}</div>
      </details>
    </article>`;
  }

  function renderAvailabilityIndicator(item) {
    const it = item || {};
    let tone = it.availability_tone;
    let label = it.availability_label;
    if (!label) {
      const st = String(it.state || 'unknown').toLowerCase();
      const av = String(it.availability_state || 'unknown').toLowerCase();
      if (it.can_retrieve) { tone = 'ok'; label = 'Ready locally'; }
      else if (['created', 'splitting', 'uploading', 'downloading', 'verifying'].includes(st)) { tone = 'warn'; label = 'In progress'; }
      else if (['paused', 'interrupted'].includes(st)) { tone = 'warn'; label = 'Incomplete'; }
      else if (av === 'unavailable') { tone = 'err'; label = 'Unavailable'; }
      else if (av === 'partially_available') { tone = 'warn'; label = 'Partially available'; }
      else if (['failed', 'cancelled'].includes(st)) { tone = 'err'; label = 'Needs attention'; }
      else if (av === 'available') { tone = 'ok'; label = 'Available remotely'; }
      else if (st === 'uploaded') { tone = 'ok'; label = 'Stored remotely'; }
      else { tone = ''; label = 'Status unknown'; }
    }
    const cls = tone ? ` ${tone}` : '';
    const titleParts = [];
    if (it.availability_checked_at) {
      titleParts.push(`Last metadata check: ${formatDate(it.availability_checked_at)}`);
      if (it.availability_is_stale) titleParts.push('Check is stale — consider re-checking.');
      titleParts.push('Metadata check only — does not verify SHA-256.');
    } else if (it.availability_integrity_note) {
      titleParts.push(it.availability_integrity_note);
    }
    const titleAttr = titleParts.length ? ` title="${_esc(titleParts.join(' · '))}"` : '';
    const staleTag = it.availability_is_stale ? ` <span class="avail-stale-pill">Stale</span>` : '';
    return `<span class="badge${cls}"${titleAttr}><span class="badge-dot" aria-hidden="true"></span><span>${_esc(label)}</span></span>${staleTag}`;
  }

  function renderMonitorBadge(item) {
    const it = item || {};
    const status = String(it.availability_monitor_status || it.monitor_status || 'not_checked');
    let label = it.availability_monitor_label || it.monitor_label;
    let tone = it.availability_monitor_tone ?? it.monitor_tone ?? '';
    if (!label) {
      if (status === 'available') { label = 'Available'; tone = it.availability_is_stale ? 'warn' : 'ok'; }
      else if (status === 'partially_available') { label = 'Partially Available'; tone = 'warn'; }
      else if (status === 'unavailable') { label = 'Unavailable'; tone = 'err'; }
      else if (status === 'indeterminate') { label = 'Temporarily Unverifiable'; tone = 'warn'; }
      else { label = 'Not Yet Checked'; tone = ''; }
    }
    const cls = tone ? ` ${tone}` : '';
    const staleTag = (it.availability_is_stale || it.is_stale)
      ? ` <span class="avail-stale-pill">Stale</span>`
      : '';
    return `<span class="badge${cls}"><span class="badge-dot" aria-hidden="true"></span><span>${_esc(label)}</span></span>${staleTag}`;
  }

  function renderLibraryEmptyState(opts) {
    const o = opts || {};
    const t = _esc(o.title || 'No files yet');
    const d = o.description ? `<span class="empty-state-desc">${_esc(o.description)}</span>` : '';
    const act = o.actionHtml ? `<div style="margin-top:var(--space-2)">${o.actionHtml}</div>` : '';
    return `<div class="empty-state"><span class="empty-state-title">${t}</span>${d}${act}</div>`;
  }

  const CHUNK_PROVIDER_STYLES = {
    discord: { label: 'Discord', short: 'DC', color: '#5865f2' },
    r2: { label: 'Cloudflare R2', short: 'R2', color: '#d97706' },
    telegram: { label: 'Telegram', short: 'TG', color: '#0284c7' },
    seaweedfs: { label: 'SeaweedFS', short: 'SW', color: '#7c3aed' },
    mock: { label: 'Local Simulator', short: 'MK', color: '#0f766e' },
    unassigned: { label: 'Unassigned', short: '--', color: '#64748b' },
  };

  const CHUNK_STATE_META = {
    uploaded: { label: 'Uploaded', symbol: '↑' },
    retrieved: { label: 'Retrieved', symbol: '↓' },
    verified: { label: 'Verified', symbol: '✓' },
    failed: { label: 'Failed', symbol: '!' },
    pending: { label: 'Pending', symbol: '…' },
    unknown: { label: 'Unknown', symbol: '?' },
  };

  function handleChunkMapKeydown(event) {
    const key = event && event.key;
    if (!key || !['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(key)) return;
    const grid = event.currentTarget;
    if (!grid) return;
    const tiles = Array.from(grid.querySelectorAll('.cmap-tile'));
    if (!tiles.length) return;
    const idx = tiles.indexOf(document.activeElement);
    if (idx < 0) return;
    let cols = 1;
    if (tiles.length > 1) {
      const top0 = tiles[0].getBoundingClientRect().top;
      let c = 0;
      for (let i = 0; i < tiles.length; i++) {
        if (Math.abs(tiles[i].getBoundingClientRect().top - top0) < 4) c += 1;
        else break;
      }
      cols = Math.max(1, c);
    }
    let nextIdx = idx;
    if (key === 'ArrowRight') nextIdx = Math.min(tiles.length - 1, idx + 1);
    else if (key === 'ArrowLeft') nextIdx = Math.max(0, idx - 1);
    else if (key === 'ArrowDown') nextIdx = Math.min(tiles.length - 1, idx + cols);
    else if (key === 'ArrowUp') nextIdx = Math.max(0, idx - cols);
    else if (key === 'Home') nextIdx = 0;
    else if (key === 'End') nextIdx = tiles.length - 1;
    if (nextIdx !== idx) {
      event.preventDefault();
      tiles[nextIdx].focus();
    }
  }

  function renderChunkMap(cmap, opts) {
    const o = opts || {};
    const mode = o.mode === 'detailed' ? 'detailed' : 'simple';
    const viewMode = o.viewMode === 'table' ? 'table' : 'grid';
    const scopeId = _esc(o.scopeId || 'cmap');
    const selectedId = o.selectedChunkId !== undefined ? o.selectedChunkId : null;
    const showTechnical = mode === 'detailed' && cmap && cmap.include_technical !== false;
    if (!cmap) {
      return renderEmptyState('No chunk map available', 'Recorded manifest data is required to visualize chunk placement.');
    }
    const total = Number(cmap.total_chunks || 0);
    const filtered = Number(cmap.filtered_chunks ?? total);
    const missingCount = Number(cmap.missing_chunk_count || 0);
    const manifestMissing = Boolean(cmap.manifest_missing);
    const manifestError = String(cmap.manifest_error || '');
    const summaryText = _esc(cmap.accessible_summary || `${total} chunk(s).`);

    const missingBanner = manifestMissing
      ? `<div class="cmap-missing-banner" role="alert"><strong>Manifest unavailable.</strong> ${_esc(manifestError || 'Recorded chunk metadata could not be read.')}${missingCount > 0 ? ` ${missingCount} chunk(s) marked Unknown (?).` : ''}</div>`
      : (missingCount > 0
        ? `<div class="cmap-missing-banner" role="alert"><strong>${missingCount} missing chunk record(s).</strong> Marked explicitly as Unknown (?) — totals preserve all declared indices.</div>`
        : '');

    if (total === 0) {
      return `<div class="cmap-wrap" data-mode="${mode}" data-design="adaptive">
        <p class="cmap-summary">${summaryText}</p>
        ${missingBanner}
        ${manifestMissing
          ? renderEmptyState('Chunk data unavailable', 'Manifest could not be loaded. No chunk state is assumed.')
          : renderEmptyState('Empty file (0 chunks)', 'Only manifest metadata was stored — there are no chunks to distribute.')}
      </div>`;
    }

    const provList = Array.isArray(cmap.legend_providers) ? cmap.legend_providers : [];
    const distBarSegs = provList.filter(p => Number(p.chunk_count || 0) > 0).map(p => {
      const pct = total > 0 ? Math.max(0.5, (Number(p.chunk_count) / total) * 100) : 0;
      const segTitle = `${p.label}: ${p.chunk_count} chunk(s) (${Number(p.share_pct ?? pct).toFixed(1)}%)`;
      return `<span class="cmap-dist-seg" style="width:${pct.toFixed(2)}%;background:${_esc(p.color)}" title="${_esc(segTitle)}"></span>`;
    }).join('');
    const distBarHtml = distBarSegs
      ? `<div class="cmap-dist-bar" role="img" aria-label="${_esc(provList.map(p => `${p.label} ${p.chunk_count}`).join(', '))}">${distBarSegs}</div>`
      : '';

    const provLegend = provList.map(p =>
      `<span class="cmap-legend-item"><span class="cmap-swatch" style="background:${_esc(p.color)}" aria-hidden="true"></span><span>${_esc(p.label)} (${_esc(p.short)}) · ${p.chunk_count}${p.share_pct !== undefined ? ` (${Number(p.share_pct).toFixed(1)}%)` : ''}</span></span>`
    ).join('');

    const rawStates = Array.isArray(cmap.legend_states) ? cmap.legend_states : [];
    const statesToShow = mode === 'detailed'
      ? rawStates
      : rawStates.filter(s => Number(s.count || 0) > 0 || (s.state === 'unknown' && missingCount > 0));
    const stateLegend = statesToShow.length
      ? `<div class="cmap-state-legend" aria-label="Chunk states">${statesToShow.map(s => {
          const meta = CHUNK_STATE_META[s.state] || { label: s.label || s.state, symbol: '?' };
          const sym = s.symbol || meta.symbol;
          return `<span class="cmap-state-chip is-${_esc(s.state)}"><span class="cmap-sym" aria-hidden="true">${_esc(sym)}</span> ${_esc(s.label || meta.label)}: ${s.count}</span>`;
        }).join('')}</div>`
      : '';

    const chunks = Array.isArray(cmap.chunks) ? cmap.chunks : [];
    const tileMax = mode === 'simple' && !cmap.is_grouped ? Math.min(chunks.length, 64) : chunks.length;
    const shownChunks = chunks.slice(0, tileMax);

    let groupsHtml = '';
    if (cmap.is_grouped && Array.isArray(cmap.groups) && cmap.groups.length) {
      const activeIdx = Math.max(0, cmap.groups.findIndex(g => cmap.offset >= g.offset_in_filtered && cmap.offset < g.offset_in_filtered + g.chunk_count));
      const activeGrp = cmap.groups[activeIdx] || cmap.groups[0];
      const prevGrp = activeIdx > 0 ? cmap.groups[activeIdx - 1] : null;
      const nextGrp = activeIdx < cmap.groups.length - 1 ? cmap.groups[activeIdx + 1] : null;
      const viewRangeTxt = shownChunks.length
        ? `#${shownChunks[0].chunk_id}–${shownChunks[shownChunks.length - 1].chunk_id} (${shownChunks.length} ch)`
        : `${activeGrp.label} (${activeGrp.chunk_count} ch)`;
      const gTiles = cmap.groups.map((g, gi) => {
        const isActive = gi === activeIdx;
        const domShort = g.dominant_short || ((CHUNK_PROVIDER_STYLES[g.dominant_provider] || {}).short) || '--';
        const flags = `${g.has_failed ? ' !' : ''}${g.has_unknown ? ' ?' : ''}`;
        const gLabel = `${g.label} (${g.chunk_count} chunks, dominant ${g.dominant_label}${g.has_failed ? ', contains failed chunk' : ''}${g.has_unknown ? ', contains unknown/missing chunk' : ''})`;
        const onClick = o.onGroupSelectFn ? `${o.onGroupSelectFn}(${g.offset_in_filtered}, ${g.chunk_count})` : '';
        return `<button type="button" class="cmap-group-tile${isActive ? ' is-selected' : ''}${g.has_failed ? ' is-failed' : ''}${g.has_unknown ? ' is-unknown' : ''}" style="--prov-color:${_esc(g.dominant_color)}" aria-label="${_esc(gLabel)}" aria-pressed="${isActive ? 'true' : 'false'}" title="${_esc(gLabel)}" ${onClick ? `onclick="${onClick}"` : ''}>
          <span class="cmap-group-range">${_esc(g.label)}${flags ? `<span class="cmap-group-flag" aria-hidden="true">${flags}</span>` : ''}</span>
          <span class="cmap-group-meta">${g.chunk_count} ch · ${_esc(domShort)}</span>
        </button>`;
      }).join('');
      const navHtml = o.onGroupSelectFn
        ? `<div class="cmap-group-nav">
            <span class="cmap-group-note">Total: <strong>${filtered}</strong> chunk(s) in ${cmap.groups.length} buckets (${cmap.group_size}/bucket) · Viewing <strong>${_esc(viewRangeTxt)}</strong></span>
            <div class="cmap-group-btns">
              <button type="button" class="sec btn-sm" ${prevGrp ? `onclick="${o.onGroupSelectFn}(${prevGrp.offset_in_filtered}, ${prevGrp.chunk_count})"` : 'disabled'}>← Prev</button>
              <button type="button" class="sec btn-sm" ${nextGrp ? `onclick="${o.onGroupSelectFn}(${nextGrp.offset_in_filtered}, ${nextGrp.chunk_count})"` : 'disabled'}>Next →</button>
            </div>
          </div>`
        : `<div class="cmap-group-note">Total: <strong>${filtered}</strong> chunk(s) grouped into ${cmap.groups.length} buckets (${cmap.group_size}/bucket).</div>`;
      groupsHtml = `${navHtml}<div class="cmap-group-grid" role="list" aria-label="Chunk groups">${gTiles}</div>`;
    }

    const viewToggleHtml = o.onViewModeFn
      ? `<div class="cmap-view-bar">
          <span class="cmap-view-hint">${viewMode === 'table' ? 'Keyboard-accessible table view' : 'Use arrow keys to navigate tiles'}</span>
          <div class="cmap-view-toggle" role="group" aria-label="Chunk map display mode">
            <button type="button" class="cmap-view-btn${viewMode === 'grid' ? ' is-active' : ''}" aria-pressed="${viewMode === 'grid' ? 'true' : 'false'}" onclick="${o.onViewModeFn}('grid')">Grid</button>
            <button type="button" class="cmap-view-btn${viewMode === 'table' ? ' is-active' : ''}" aria-pressed="${viewMode === 'table' ? 'true' : 'false'}" onclick="${o.onViewModeFn}('table')">Table</button>
          </div>
        </div>`
      : '';

    let mainViewHtml = '';
    if (viewMode === 'table') {
      const colSpan = showTechnical ? 7 : 6;
      const rowsHtml = shownChunks.map(c => {
        const isSel = selectedId !== null && Number(selectedId) === Number(c.chunk_id);
        const meta = CHUNK_STATE_META[c.state] || { label: c.state_label || c.state, symbol: '?' };
        const stSym = c.state_symbol || meta.symbol;
        const sizeTxt = c.size_known === false ? 'Unknown' : formatBytes(c.size_bytes);
        const destTxt = c.is_missing_record
          ? 'Missing record'
          : ((c.destinations || []).join(', ') || 'Unassigned');
        const onClick = o.onChunkSelectFn ? `${o.onChunkSelectFn}(${c.chunk_id})` : '';
        return `<tr class="${isSel ? 'is-selected' : ''}${c.state === 'unknown' ? ' is-unknown' : ''}">
          <td><strong>#${c.chunk_id}</strong></td>
          <td>${_esc(sizeTxt)}</td>
          ${showTechnical ? `<td>${c.size_known === false ? 'Unknown' : `${c.offset} – ${c.end_byte}`}</td>` : ''}
          <td><span class="cmap-swatch" style="background:${_esc(c.primary_color)};margin-right:4px" aria-hidden="true"></span>${_esc(destTxt)}</td>
          <td><span class="cmap-state-chip is-${_esc(c.state)}"><span class="cmap-sym" aria-hidden="true">${_esc(stSym)}</span> ${_esc(c.state_label || meta.label)}</span></td>
          <td>${_esc(c.availability_status || 'not_checked')}</td>
          <td>${onClick ? `<button type="button" class="sec btn-sm cmap-row-btn" aria-pressed="${isSel ? 'true' : 'false'}" onclick="${onClick}">${isSel ? 'Selected' : 'Inspect'}</button>` : '—'}</td>
        </tr>`;
      }).join('');
      mainViewHtml = `<div class="cmap-table-wrap">
        <table class="cmap-table">
          <caption class="sr-only">Recorded chunks for ${_esc(cmap.filename || cmap.transfer_id)}</caption>
          <thead>
            <tr>
              <th scope="col">Chunk</th>
              <th scope="col">Size</th>
              ${showTechnical ? '<th scope="col">Byte range</th>' : ''}
              <th scope="col">Destination</th>
              <th scope="col">Status</th>
              <th scope="col">Availability</th>
              <th scope="col">Inspect</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || `<tr><td colspan="${colSpan}" style="color:var(--muted)">No chunks match the current filters.</td></tr>`}</tbody>
        </table>
      </div>`;
    } else {
      const tilesHtml = shownChunks.map(c => {
        const isSel = selectedId !== null && Number(selectedId) === Number(c.chunk_id);
        const meta = CHUNK_STATE_META[c.state] || { label: c.state_label || c.state, symbol: '?' };
        const stIcon = c.state_symbol || meta.symbol;
        const sizeLabel = c.size_known === false ? 'size unknown' : formatBytes(c.size_bytes);
        const destLabel = c.is_missing_record ? 'missing record' : (c.primary_destination || c.primary_label);
        const aria = `Chunk ${c.chunk_id}, ${sizeLabel}, ${destLabel}, ${c.state_label || meta.label} (${stIcon})`;
        const onClick = o.onChunkSelectFn ? `${o.onChunkSelectFn}(${c.chunk_id})` : '';
        return `<button type="button" class="cmap-tile is-${_esc(c.state)}${isSel ? ' is-selected' : ''}" style="--prov-color:${_esc(c.primary_color)}" role="listitem" aria-label="${_esc(aria)}" aria-pressed="${isSel ? 'true' : 'false'}" title="${_esc(aria)}" ${onClick ? `onclick="${onClick}"` : ''}>
          ${mode === 'detailed' ? `<span class="cmap-tile-idx">#${c.chunk_id}</span>` : ''}
          <span class="cmap-tile-code">${_esc(c.primary_short)}</span>
          <span class="cmap-tile-mark" aria-hidden="true">${_esc(stIcon)}</span>
        </button>`;
      }).join('');
      mainViewHtml = `<div class="cmap-grid${mode === 'simple' ? ' is-simple' : ' is-detailed'}" role="list" aria-label="Chunks" onkeydown="window.TamsShared.handleChunkMapKeydown(event)">${tilesHtml || '<span class="note">No chunks match the current filters.</span>'}</div>`;
    }

    const truncNote = filtered > shownChunks.length && !cmap.is_grouped
      ? `<div class="note" style="margin:4px 0 0">Showing ${shownChunks.length} of ${filtered} chunks. Open Admin detailed inspector to browse all chunks.</div>`
      : '';

    const selChunk = selectedId !== null ? chunks.find(c => Number(c.chunk_id) === Number(selectedId)) : null;
    const inspectorHtml = selChunk
      ? (() => {
          const meta = CHUNK_STATE_META[selChunk.state] || { label: selChunk.state_label || selChunk.state, symbol: '?' };
          const stSym = selChunk.state_symbol || meta.symbol;
          const sizeTxt = selChunk.size_known === false ? 'Unknown (missing record)' : formatBytes(selChunk.size_bytes);
          const destTxt = selChunk.is_missing_record
            ? 'Missing record'
            : ((selChunk.destinations || []).join(', ') || 'Unassigned');
          const techHtml = showTechnical
            ? `<div class="details-kv"><span class="details-kv-label">Byte range</span><span class="details-kv-value">${selChunk.size_known === false ? 'Unknown' : `${selChunk.offset} – ${selChunk.end_byte}`}</span></div>
               <div class="details-kv"><span class="details-kv-label">Replicas</span><span class="details-kv-value">${selChunk.replica_count ?? (selChunk.destinations || []).length}</span></div>
               <div class="details-kv"><span class="details-kv-label">Raw state / Attempts</span><span class="details-kv-value">${_esc(selChunk.raw_state ?? '—')} · ${selChunk.attempts ?? 0}</span></div>
               <div class="details-kv"><span class="details-kv-label">SHA-256 prefix</span><span class="details-kv-value"><code>${_esc(selChunk.sha256_prefix || '—')}</code></span></div>
               ${selChunk.availability_message ? `<div class="details-kv" style="grid-column:1 / -1"><span class="details-kv-label">Availability note</span><span class="details-kv-value">${_esc(selChunk.availability_message)}</span></div>` : ''}`
            : '';
          return `<div class="cmap-inspector" id="${scopeId}Inspector" aria-live="polite">
            <div class="cmap-inspector-head">
              <strong>Chunk #${selChunk.chunk_id}${selChunk.is_missing_record ? ' (missing record)' : ''}</strong>
              <span class="cmap-state-chip is-${_esc(selChunk.state)}"><span class="cmap-sym" aria-hidden="true">${_esc(stSym)}</span> ${_esc(selChunk.state_label || meta.label)}</span>
            </div>
            <div class="details-grid" style="margin-top:4px">
              <div class="details-kv"><span class="details-kv-label">Index</span><span class="details-kv-value">${selChunk.chunk_id}</span></div>
              <div class="details-kv"><span class="details-kv-label">Size</span><span class="details-kv-value">${_esc(sizeTxt)}</span></div>
              <div class="details-kv"><span class="details-kv-label">Destination</span><span class="details-kv-value">${_esc(destTxt)}</span></div>
              <div class="details-kv"><span class="details-kv-label">Availability</span><span class="details-kv-value">${_esc(selChunk.availability_status || 'not_checked')}</span></div>
              ${techHtml}
            </div>
          </div>`;
        })()
      : `<div class="cmap-inspector is-empty" id="${scopeId}Inspector" aria-live="polite">${showTechnical
          ? 'Select any chunk cell or table row to inspect its index, size, byte range, destination, status, and technical metadata.'
          : 'Select any chunk cell or table row to inspect its index, size, recorded destination, and status.'}</div>`;

    return `<div class="cmap-wrap" data-mode="${mode}" data-view="${viewMode}" data-design="adaptive">
      <p class="sr-only">${summaryText}</p>
      <p class="cmap-summary">${summaryText}</p>
      ${missingBanner}
      ${distBarHtml}
      <div class="cmap-legend" aria-label="Provider legend">${provLegend}</div>
      ${stateLegend}
      ${groupsHtml}
      ${viewToggleHtml}
      ${mainViewHtml}
      ${truncNote}
      ${inspectorHtml}
    </div>`;
  }

  root.TamsShared = {
    initializeTheme,
    prefersReducedMotion,
    bindToggleSquash,
    bindHoldToConfirm,
    syncPillGlide,
    bindPillGlide,
    setButtonProgressState,
    animateFlipReorder,
    renderHeartIcon,
    bindSegmentedTabs,
    CHUNK_PROVIDER_STYLES,
    CHUNK_STATE_META,
    handleChunkMapKeydown,
    renderChunkMap,
    formatBytes,
    formatDate,
    formatEta,
    renderStatusBadge,
    renderAvailabilityIndicator,
    renderMonitorBadge,
    renderEmptyState,
    renderLibraryEmptyState,
    renderFileRow,
    renderLoadingState,
    normalizeProgress,
    renderProviderSummaryRows,
    renderModeBadge,
    summarizeComparison,
    formatActionableError,
    renderIcon,
    renderTransferCard,
    renderSkeletonRows,
    renderSkeletonCards,
    renderSkeletonList,
  };
})(typeof window !== 'undefined' ? window : globalThis);
