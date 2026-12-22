/* Autonomous Knowledge Engine — 6-Tab Controller, Smart Polling & Audit Center */

(function () {
  const VALID_MAIN_TABS = ['overview', 'projects', 'queue', 'audit', 'approvals', 'knowledge', 'settings'];

  let activeMainTab = 'overview';
  let auditFilesCache = [];
  let auditSummaryCache = { total: 0, audited: 0, pending: 0, modified: 0, forced: 0 };
  let auditSelectedSet = new Set();
  let lastAuditFetchAt = 0;
  let lastPacksFetchAt = 0;
  let lastGitFetchAt = 0;
  let lastProjectsFetchAt = 0;

  window.getActiveMainTab = function () {
    return activeMainTab;
  };

  function safeEsc(s) {
    if (typeof window.esc === 'function') return window.esc(s);
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function formatShortDate(iso) {
    if (!iso) return '—';
    try {
      const d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso).slice(0, 16).replace('T', ' ');
      return d.toLocaleString('tr-TR', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      });
    } catch (e) {
      return String(iso).slice(0, 16);
    }
  }

  function parseMainTabFromHash() {
    const raw = (window.location.hash || '').replace(/^#/, '').trim();
    if (!raw) return null;
    if (VALID_MAIN_TABS.includes(raw)) return raw;
    const params = new URLSearchParams(raw);
    const t = params.get('tab');
    if (t && VALID_MAIN_TABS.includes(t)) return t;
    return null;
  }

  function switchMainTab(tabId, skipHashUpdate) {
    const target = VALID_MAIN_TABS.includes(tabId) ? tabId : 'overview';
    activeMainTab = target;
    window.activeMainTab = target;

    document.querySelectorAll('.main-tab-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.maintab === target);
    });
    document.querySelectorAll('.main-tab-pane').forEach(pane => {
      pane.classList.toggle('active', pane.id === 'tabPane_' + target);
    });

    try {
      localStorage.setItem('ake_main_tab', target);
    } catch (e) {}

    if (!skipHashUpdate) {
      const desired = '#' + target;
      if (window.location.hash !== desired) {
        try {
          history.replaceState(null, '', desired);
        } catch (e) {
          window.location.hash = desired;
        }
      }
    }

    // Smart immediate load for the newly activated tab
    refreshActiveTabData(true);
  }
  window.switchMainTab = switchMainTab;

  async function refreshActiveTabData(force) {
    const now = Date.now();
    try {
      if (activeMainTab === 'audit') {
        if (force || now - lastAuditFetchAt > 4500) {
          await refreshAuditCenter(force);
        }
      } else if (activeMainTab === 'approvals') {
        if (typeof window.refreshPhase3Panels === 'function') {
          await window.refreshPhase3Panels();
        }
        if (typeof window.refreshReviewQueue === 'function') {
          await window.refreshReviewQueue();
        }
      } else if (activeMainTab === 'knowledge') {
        if (force || now - lastPacksFetchAt > 8000) {
          await refreshExamPacks();
        }
        if (force || now - lastGitFetchAt > 8000) {
          lastGitFetchAt = now;
          if (typeof window.refreshGitPanelStandalone === 'function') {
            await window.refreshGitPanelStandalone();
          } else if (typeof window.refreshPhase3Panels === 'function') {
            await window.refreshPhase3Panels();
          }
        }
      } else if (activeMainTab === 'projects') {
        if (force || now - lastProjectsFetchAt > 10000) {
          await refreshProjects(force);
        }
      } else if (activeMainTab === 'settings') {
        if (typeof window.refreshPhase5Metrics === 'function') {
          await window.refreshPhase5Metrics(Boolean(force));
        }
      }
    } catch (e) {
      console.warn('refreshActiveTabData error:', e);
    }
  }
  window.refreshActiveTabData = refreshActiveTabData;

  // -------------------------------------------------------------------------
  // Projeler: faz / aşama takibi, limitler, elle ilerletme (INC-038)
  // -------------------------------------------------------------------------
  const pe = (v) => (typeof window.esc === 'function' ? window.esc(v) : String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'));

  function projFmtTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return pe(iso);
    const pad = (n) => String(n).padStart(2, '0');
    const left = d.getTime() - Date.now();
    let rel = '';
    if (left > 0) {
      const h = Math.floor(left / 3600000), m = Math.floor((left % 3600000) / 60000);
      rel = h >= 24 ? ` (${Math.floor(h / 24)} g ${h % 24} sa sonra)` : ` (${h} sa ${m} dk sonra)`;
    }
    return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}${rel}`;
  }

  function projPctBar(pct, minPct) {
    if (pct == null) return '<div class="card-val">—</div>';
    const low = minPct != null && pct < minPct;
    const color = low ? 'var(--red)' : (pct < 35 ? 'var(--yellow)' : 'var(--green)');
    return `<div class="card-val" style="color:${color};">%${pe(pct)} <span style="font-size:12px; color:var(--muted); font-weight:500;">kalan</span></div>
      <div style="height:6px; background:var(--border); border-radius:3px; overflow:hidden; margin:4px 0 6px;">
        <div style="width:${Math.max(0, Math.min(100, pct))}%; height:100%; background:${color};"></div></div>`;
  }

  function projStatusBadge(st) {
    const s = String(st || '').toLowerCase();
    if (s === 'tamamlandi') return '<span class="badge badge-green">✅ Tamamlandı</span>';
    if (s === 'calisiyor') return '<span class="badge badge-blue">⚙️ Çalışıyor</span>';
    if (s === 'devam_ediyor') return '<span class="badge badge-blue">🔄 Devam ediyor</span>';
    if (s === 'aktif') return '<span class="badge badge-blue">🔄 Aktif</span>';
    if (s === 'bekliyor') return '<span class="badge badge-muted">⏳ Bekliyor</span>';
    if (s === 'foy_bekleniyor') return '<span class="badge badge-yellow">📄 Föy bekleniyor</span>';
    return `<span class="badge badge-muted">${pe(st || '—')}</span>`;
  }

  function projModelBadge(m) {
    const v = String(m || '');
    if (!v) return '<span class="badge badge-muted">—</span>';
    if (v.toLowerCase().startsWith('claude:')) return `<span class="badge" style="background:rgba(168,85,247,0.16); color:#9333ea; border:1px solid rgba(168,85,247,0.35);">🟣 ${pe(v)} · Claude Code</span>`;
    return `<span class="badge badge-green">⚡ ${pe(v)} · agy</span>`;
  }

  function renderProjects(data) {
    const lim = data.limits || {};
    const cl = lim.claude || {};
    const ag = lim.agyGemini || {};
    const cards = [
      ['Claude Code · 5 saatlik', cl.sessionRemainingPct, cl.minSessionPct, cl.sessionResetIso],
      ['Claude Code · haftalık', cl.weeklyRemainingPct, cl.minWeeklyPct, cl.weeklyResetIso],
      ['agy Gemini · 5 saatlik', (ag.fiveHour || {}).remainingPct, ag.minPct, (ag.fiveHour || {}).resetIso],
      ['agy Gemini · haftalık', (ag.weekly || {}).remainingPct, ag.minPct, (ag.weekly || {}).resetIso],
    ];
    document.getElementById('projLimitCards').innerHTML = cards.map(([label, pct, minPct, reset]) => `
      <div class="card"><div class="card-label">${pe(label)}</div>${projPctBar(pct, minPct)}
        <div class="card-sub">Yenilenme: ${projFmtTime(reset)}<br>Zamanlayıcı alt sınırı: %${pe(minPct)}</div></div>`).join('')
      + `<div class="card-sub" style="grid-column:1/-1; margin-top:-4px;">Kota verisi: ${pe(lim.updatedAt || '—')} (önbellek; asıl kontrol başlatma anında tekrar yapılır)</div>`;

    const sc = data.scheduler || {};
    const badge = document.getElementById('projSchedBadge');
    badge.className = 'badge ' + (sc.loopRunning ? 'badge-blue' : 'badge-muted');
    badge.textContent = sc.loopRunning ? 'tur çalışıyor' : (sc.state || '—');
    document.getElementById('projSchedBody').innerHTML = `
      <div style="display:flex; flex-wrap:wrap; gap:18px; font-size:13px;">
        <div>Son tur: <b>${pe(sc.lastRun || '—')}</b></div>
        <div>Sıradaki otomatik tur: <b>${pe(sc.nextRun || '—')}</b></div>
        <div style="color:var(--muted);">Saatte bir çalışır. Bir aşama bitince sonraki aşama ya bu turda ya da aşağıdaki düğmeyle elle başlar.</div>
      </div>`;
    document.getElementById('projLogTail').textContent = (sc.logTail || []).join('\n');

    const projects = data.projects || [];
    let activeCount = 0;
    document.getElementById('projProjects').innerHTML = projects.map(pr => {
      const nx = pr.next || {};
      const blockers = pr.blockers || [];
      const hasNext = !nx.none && nx.phaseNo != null;
      if (hasNext || pr.running) activeCount++;
      let nextHtml;
      if (pr.running) {
        nextHtml = '<div class="badge badge-blue">🔄 Şu anda bu ders için çalışan bir iş var</div>';
      } else if (!hasNext) {
        const r = nx.reason === 'tum_fazlar_tamamlandi' ? 'Tüm fazlar tamamlandı.'
          : (String(nx.reason || '').startsWith('faz_') ? 'Sıradaki faz hazır değil: ' + pe(nx.reason) : pe(nx.reason || '—'));
        nextHtml = `<div style="color:var(--muted); font-size:13px;">${r}</div>`;
      } else {
        const what = nx.stageNo != null ? `Faz ${pe(nx.phaseNo)} · Aşama ${pe(nx.stageNo)} — ${pe(nx.stageName)}` : `Faz ${pe(nx.phaseNo)}`;
        const ok = blockers.length === 0;
        nextHtml = `
          <div style="display:flex; flex-wrap:wrap; align-items:center; gap:10px;">
            <div style="font-size:13.5px;"><b>Sıradaki:</b> ${what}</div>
            ${projModelBadge(nx.model)}
            <span class="badge ${ok ? 'badge-green' : 'badge-red'}">${ok ? '✓ Başlatılabilir' : '✕ Şu an başlamaz'}</span>
            <button class="btn-sm" ${ok ? '' : 'disabled'} style="background:#f3e8ff; border-color:#a855f7; color:#581c87; font-weight:600;"
              onclick="startNextProjectStage('${pe(pr.course)}', '${pe(what).replace(/'/g, '')}', '${pe(nx.model)}', this)">▶ Şimdi başlat</button>
          </div>
          ${blockers.length ? '<ul style="margin:8px 0 0 18px; font-size:12.5px; color:var(--red);">' + blockers.map(b => `<li>${pe(b)}</li>`).join('') + '</ul>' : ''}`;
      }

      const phases = (pr.phases || []).map(ph => {
        const stages = ph.stages || [];
        const stRows = stages.length ? `<table style="margin-top:6px;"><thead><tr><th>Aşama</th><th>Ad</th><th>Model</th><th>Durum</th><th>Başlatılma</th><th>Özet / Rapor</th></tr></thead><tbody>${
          stages.map(s => `<tr>
            <td style="white-space:nowrap;"><b>${pe(s.no)}</b></td>
            <td>${pe(s.name)}</td>
            <td style="white-space:nowrap;">${projModelBadge(s.dispatchedModel || s.model)}</td>
            <td style="white-space:nowrap;">${projStatusBadge(s.status)}</td>
            <td style="white-space:nowrap;">${s.startedAt ? projFmtTime(s.startedAt).replace(/ \(.*\)$/, '') : '—'}</td>
            <td style="font-size:12px;">${pe((s.summary || '').slice(0, 220))}${s.reportExists ? ` <a href="#" data-path="${pe(s.reportPath)}" onclick="openProjectReport(this.dataset.path); return false;">rapor</a>` : ''}</td>
          </tr>`).join('')}</tbody></table>` : '';
        return `<div style="padding:8px 0; border-top:1px solid var(--border);">
          <div style="display:flex; flex-wrap:wrap; gap:8px; align-items:center;">
            <code>Faz ${pe(ph.no)}</code> ${projStatusBadge(ph.status)}
            <span style="font-size:13px;">${pe(ph.title)}</span>
            ${ph.completedAt ? `<span style="font-size:11.5px; color:var(--muted);">bitiş ${pe(ph.completedAt)}</span>` : ''}
            ${!stages.length && ph.model ? projModelBadge(String(ph.model).split(' ')[0]) : ''}
          </div>${stRows}</div>`;
      }).join('');

      return `<div class="panel" style="margin-bottom:16px;">
        <div class="panel-head">
          <div style="display:flex; align-items:center; gap:8px;">
            <span><b>${pe(pr.course)}</b></span>
            <span class="badge badge-muted">Haftalık pay %${pe(pr.usedPct)} / %${pe(pr.capPct)}</span>
            <span class="badge ${pr.autoEnabled ? 'badge-green' : 'badge-muted'}">${pr.autoEnabled ? 'Otomatik açık' : 'Otomatik kapalı'}</span>
          </div>
        </div>
        <div class="panel-body">${nextHtml}<div style="margin-top:10px;">${phases}</div></div>
      </div>`;
    }).join('') || '<div class="empty">Proje bulunamadı.</div>';
    const tb = document.getElementById('tabBadge_projects');
    if (tb) tb.textContent = String(activeCount);
  }

  async function refreshProjects(force, btnEl) {
    lastProjectsFetchAt = Date.now();
    if (btnEl) btnEl.disabled = true;
    try {
      const res = await fetch('/api/projects');
      const data = await res.json();
      if (!data.ok) {
        document.getElementById('projProjects').innerHTML = `<div class="empty">${pe(data.message || 'Proje durumu alınamadı.')}</div>`;
        return;
      }
      renderProjects(data);
    } catch (e) {
      console.warn('refreshProjects error:', e);
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }
  window.refreshProjects = refreshProjects;

  window.startNextProjectStage = async function (course, what, model, btnEl) {
    if (!confirm(`${course} — ${what}\nModel: ${model}\n\nŞimdi başlatılsın mı? (Kota kapıları başlatma anında yeniden kontrol edilir.)`)) return;
    if (typeof window.runAction === 'function') {
      await window.runAction('run_project_loop', btnEl);
    }
    await refreshProjects(true);
  };

  window.openProjectReport = function (path) {
    if (path && typeof window.openInAppFile === 'function') window.openInAppFile(path);
  };

  // -------------------------------------------------------------------------
  // Gece Denetimi (Audit Center)
  // -------------------------------------------------------------------------

  function auditStatusBadge(item) {
    if (item.status === 'audited') {
      if (item.result === 'fixed') {
        return '<span class="badge badge-yellow">⚠️ Düzeltildi</span>';
      }
      return '<span class="badge badge-green">✅ Geçti</span>';
    }
    if (item.status === 'modified_needs_reaudit') {
      return '<span class="badge badge-yellow">🔄 Değişti</span>';
    }
    return '<span class="badge badge-muted">⏳ Bekliyor</span>';
  }

  function updateAuditSelectedCounter() {
    const el = document.getElementById('auditSelectedCount');
    if (el) el.textContent = `${auditSelectedSet.size} dosya seçili`;
    const allCb = document.getElementById('auditSelectAllCb');
    const visibleCbs = document.querySelectorAll('.audit-row-cb');
    if (allCb && visibleCbs.length > 0) {
      const checkedCnt = Array.from(visibleCbs).filter(c => c.checked).length;
      allCb.checked = checkedCnt === visibleCbs.length;
      allCb.indeterminate = checkedCnt > 0 && checkedCnt < visibleCbs.length;
    }
  }

  function renderAuditTable() {
    const tbody = document.getElementById('auditTableBody');
    if (!tbody) return;

    const courseVal = (document.getElementById('auditCourseFilter')?.value || 'all').toLowerCase();
    const statusVal = (document.getElementById('auditStatusFilter')?.value || 'all').toLowerCase();
    const qVal = (document.getElementById('auditSearchInput')?.value || '').trim().toLowerCase();

    const filtered = auditFilesCache.filter(item => {
      if (courseVal !== 'all' && item.course.toLowerCase() !== courseVal) return false;
      if (statusVal === 'pending' && item.status !== 'pending') return false;
      if (statusVal === 'audited' && item.status !== 'audited') return false;
      if (statusVal === 'modified' && item.status !== 'modified_needs_reaudit') return false;
      if (statusVal === 'forced' && !item.forceNextAudit) return false;
      if (statusVal === 'term_pending' && item.terminologyStatus === 'audited') return false;
      if (statusVal === 'term_audited' && item.terminologyStatus !== 'audited') return false;
      if (qVal) {
        const hay = `${item.fileName} ${item.relPath} ${item.course} ${item.category} ${item.model}`.toLowerCase();
        if (!hay.includes(qVal)) return false;
      }
      return true;
    });

    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty" style="text-align:center; padding:18px;">Filtreye uyan dosya bulunamadı.</td></tr>';
      updateAuditSelectedCounter();
      return;
    }

    const termStatusBadge = (it) => {
      const ts = String(it.terminologyStatus || 'pending').toLowerCase();
      if (ts === 'audited') {
        const fx = it.terminologyFixedCount ? ` (${it.terminologyFixedCount})` : '';
        return `<span class="badge badge-green" title="Son terminoloji denetimi: ${safeEsc(formatShortDate(it.terminologyAuditedAt))}">✅ Denetlendi${fx}</span>`;
      }
      if (ts === 'modified') {
        return '<span class="badge badge-red" title="Son terminoloji denetiminden sonra dosya değişti">🔄 Değişti</span>';
      }
      return '<span class="badge badge-yellow">⏳ Bekliyor</span>';
    };

    tbody.innerHTML = filtered
      .map(item => {
        const checked = auditSelectedSet.has(item.relPath) ? 'checked' : '';
        const rowCls = item.forceNextAudit ? 'row-forced' : '';
        const forcePill = item.forceNextAudit
          ? '<span class="badge badge-purple" style="margin-left:5px;">🌙 Geceye Seçili</span>'
          : '';
        const safeRel = safeEsc(item.relPath);
        const safeAbs = safeEsc(item.absPath);
        return `<tr class="${rowCls}">
          <td style="width:32px; text-align:center;">
            <input type="checkbox" class="audit-row-cb" data-rel="${safeRel}" ${checked} onchange="toggleAuditRow(this.dataset.rel, this.checked)" />
          </td>
          <td>
            <a class="audit-file-link" onclick="if(window.previewFile) previewFile('${safeAbs.replace(/'/g, "\\'")}', '${safeEsc(item.fileName).replace(/'/g, "\\'")}')">${safeEsc(item.fileName)}</a>${forcePill}
            <div class="audit-subpath">${safeRel}</div>
          </td>
          <td><span class="badge badge-blue">${safeEsc(item.course)}</span></td>
          <td>${safeEsc(item.category)}</td>
          <td>${auditStatusBadge(item)}</td>
          <td>${termStatusBadge(item)}</td>
          <td style="white-space:nowrap;">${safeEsc(formatShortDate(item.lastAuditedAt))}</td>
          <td>${item.model ? `<code>${safeEsc(item.model)}</code>` : '<span style="color:var(--muted);">—</span>'}</td>
        </tr>`;
      })
      .join('');

    updateAuditSelectedCounter();
  }
  window.renderAuditTable = renderAuditTable;

  window.toggleAuditRow = function (relPath, checked) {
    if (!relPath) return;
    if (checked) auditSelectedSet.add(relPath);
    else auditSelectedSet.delete(relPath);
    updateAuditSelectedCounter();
  };

  window.toggleAuditSelectAll = function (checked) {
    document.querySelectorAll('.audit-row-cb').forEach(cb => {
      cb.checked = checked;
      const rel = cb.dataset.rel;
      if (rel) {
        if (checked) auditSelectedSet.add(rel);
        else auditSelectedSet.delete(rel);
      }
    });
    updateAuditSelectedCounter();
  };

  async function refreshAuditCenter(force) {
    lastAuditFetchAt = Date.now();
    try {
      const r = await fetch('/api/audit/files', { cache: 'no-store' });
      const data = await r.json();
      if (!data || !data.ok) return;

      auditFilesCache = Array.isArray(data.files) ? data.files : [];
      auditSummaryCache = data.summary || { total: 0, audited: 0, pending: 0, modified: 0, forced: 0 };

      // Populate course filter once or if courses changed
      const sel = document.getElementById('auditCourseFilter');
      if (sel && Array.isArray(data.courses)) {
        const prev = sel.value || 'all';
        const opts = ['<option value="all">Tüm Dersler</option>']
          .concat(data.courses.map(c => `<option value="${safeEsc(c)}">${safeEsc(c)}</option>`))
          .join('');
        if (sel.dataset.loaded !== String(data.courses.join(','))) {
          sel.innerHTML = opts;
          sel.value = prev;
          sel.dataset.loaded = data.courses.join(',');
        }
      }

      const setTxt = (id, v) => {
        const el = document.getElementById(id);
        if (el) el.textContent = String(v);
      };
      setTxt('auditKpiTotal', auditSummaryCache.total);
      setTxt('auditKpiAudited', auditSummaryCache.audited);
      setTxt('auditKpiPending', auditSummaryCache.pending);
      setTxt('auditKpiModified', auditSummaryCache.modified);
      setTxt('auditKpiForced', auditSummaryCache.forced);

      const needCnt = (auditSummaryCache.pending || 0) + (auditSummaryCache.modified || 0);
      const pill = document.getElementById('tabBadge_audit');
      if (pill) pill.textContent = String(needCnt);

      renderAuditTable();
      if (typeof window.refreshTerminologyStatus === 'function') window.refreshTerminologyStatus();
    } catch (e) {
      console.warn('refreshAuditCenter error:', e);
    }
  }
  window.refreshAuditCenter = refreshAuditCenter;

  window.auditSelectAction = async function (forceVal, btnEl) {
    const files = Array.from(auditSelectedSet);
    if (!files.length) {
      if (typeof window.showToast === 'function') {
        window.showToast('Lütfen önce tablodan en az bir dosya seçin.', true);
      }
      return;
    }
    const orig = btnEl ? btnEl.textContent : '';
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = '⏳ Kaydediliyor...';
    }
    try {
      const r = await fetch('/api/audit/select', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ files, force: Boolean(forceVal) }),
      });
      const res = await r.json();
      if (typeof window.showToast === 'function') {
        window.showToast(res.message || (res.ok ? 'Güncellendi.' : 'Hata oluştu.'), !res.ok);
      }
      if (res.ok) {
        auditSelectedSet.clear();
        await refreshAuditCenter(true);
      }
    } catch (e) {
      if (typeof window.showToast === 'function') window.showToast('İstek başarısız: ' + e.message, true);
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = orig;
      }
    }
  };

  window.auditRunSelectedNow = async function (btnEl) {
    const files = Array.from(auditSelectedSet);
    const orig = btnEl ? btnEl.textContent : '';
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = '⏳ Başlatılıyor...';
    }
    try {
      const r = await fetch('/api/audit/run-selected', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ files }),
      });
      const res = await r.json();
      if (typeof window.showToast === 'function') {
        window.showToast(res.message || (res.ok ? 'Denetim başlatıldı.' : 'Başlatılamadı.'), !res.ok);
      }
      if (res.ok) {
        auditSelectedSet.clear();
        await refreshAuditCenter(true);
        if (typeof window.fetchStatus === 'function') window.fetchStatus(true);
      }
    } catch (e) {
      if (typeof window.showToast === 'function') window.showToast('Denetim başlatılamadı: ' + e.message, true);
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = orig;
      }
    }
  };

  window.refreshTerminologyStatus = async function () {
    try {
      const r = await fetch('/api/terminology/status', { cache: 'no-store' });
      const data = await r.json();
      if (!data || !data.ok) return;
      const f = data.files || {};
      const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = String(v); };
      setVal('termKpiRules', data.activeRulesCount ?? 0);
      setVal('termKpiIgnore', data.ignoreCount ?? 0);
      setVal('termKpiAudited', f.audited ?? 0);
      setVal('termKpiPending', f.pending ?? 0);
      setVal('termKpiModified', f.modified ?? 0);
      const badge = document.getElementById('termStatusBadge');
      if (badge) {
        const rem = (f.pending || 0) + (f.modified || 0);
        badge.className = rem > 0 ? 'badge badge-yellow' : 'badge badge-green';
        badge.textContent = rem > 0 ? `${rem} dosya bekliyor` : 'Tümü güncel';
      }
    } catch (_) { }
  };

  window.auditRunTerminologySelected = async function (btnEl) {
    const files = Array.from(auditSelectedSet);
    const courseEl = document.getElementById('auditCourseFilter');
    const course = (courseEl && courseEl.value && courseEl.value !== 'all') ? courseEl.value : '';
    const orig = btnEl ? btnEl.textContent : '';
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = '⏳ Başlatılıyor...';
    }
    try {
      const r = await fetch('/api/audit/run-terminology', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ files, course }),
      });
      const res = await r.json();
      if (typeof window.showToast === 'function') {
        window.showToast(res.message || (res.ok ? 'Terminoloji denetimi başlatıldı.' : 'Başlatılamadı.'), !res.ok);
      }
      if (res.ok) {
        auditSelectedSet.clear();
        if (typeof window.fetchStatus === 'function') window.fetchStatus(true);
        if (typeof window.refreshTerminologyStatus === 'function') window.refreshTerminologyStatus();
      }
    } catch (e) {
      if (typeof window.showToast === 'function') window.showToast('Terminoloji denetimi başlatılamadı: ' + e.message, true);
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = orig;
      }
    }
  };

  // -------------------------------------------------------------------------
  // Exam Packs (exam-pack.py) in Knowledge Tab
  // -------------------------------------------------------------------------

  async function refreshExamPacks() {
    lastPacksFetchAt = Date.now();
    const box = document.getElementById('examPacksBox');
    if (!box) return;
    try {
      const r = await fetch('/api/exam-packs', { cache: 'no-store' });
      const data = await r.json();
      const packs = Array.isArray(data?.packs) ? data.packs : [];
      const badge = document.getElementById('examPacksBadge');
      if (badge) badge.textContent = String(packs.length);

      if (!packs.length) {
        box.innerHTML = '<div class="empty">Henüz sınav paketi planı (.md) bulunamadı.</div>';
        return;
      }
      box.innerHTML = packs
        .map(p => {
          const safePlan = safeEsc(p.planRelPath).replace(/'/g, "\\'");
          const pdfBtn = p.hasPdf && p.pdfAbsPath
            ? `<button class="btn-sm" onclick="if(window.openExternalPath) openExternalPath('${safeEsc(p.pdfAbsPath).replace(/'/g, "\\'")}', this)">📄 PDF Aç</button>`
            : '<span class="badge badge-muted">PDF Yok</span>';
          return `<div class="exam-pack-row">
            <div>
              <span class="badge badge-blue" style="margin-right:6px;">${safeEsc(p.course)}</span>
              <strong>${safeEsc(p.name)}</strong>
              <span style="font-size:11.5px; color:var(--muted); margin-left:8px;">✓ ${p.checkedSections} seçili / ${p.uncheckedSections} hariç</span>
            </div>
            <div style="display:flex; gap:6px; align-items:center;">
              ${pdfBtn}
              <button class="btn-sm primary" onclick="buildExamPack('${safePlan}', this)">🔨 Derle (PDF)</button>
            </div>
          </div>`;
        })
        .join('');
    } catch (e) {
      box.innerHTML = '<div class="empty">Sınav paketleri yüklenemedi.</div>';
    }
  }
  window.refreshExamPacks = refreshExamPacks;

  window.buildExamPack = async function (planRelPath, btnEl) {
    const orig = btnEl ? btnEl.textContent : '';
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = '⏳ Derleniyor...';
    }
    try {
      const r = await fetch('/api/exam-packs/build', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ planPath: planRelPath }),
      });
      const res = await r.json();
      if (typeof window.showToast === 'function') {
        window.showToast(res.message || (res.ok ? 'Derlendi.' : 'Derleme hatası.'), !res.ok);
      }
      await refreshExamPacks();
    } catch (e) {
      if (typeof window.showToast === 'function') window.showToast('Derleme başarısız: ' + e.message, true);
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = orig;
      }
    }
  };

  window.openExternalPath = async function (absPath, btnEl) {
    try {
      const r = await fetch('/api/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'open_file', path: absPath }),
      });
      const res = await r.json();
      if (typeof window.showToast === 'function') {
        window.showToast(res.message || (res.ok ? 'Açıldı.' : 'Açılamadı.'), !res.ok);
      }
    } catch (e) {
      if (typeof window.showToast === 'function') window.showToast('Açılamadı: ' + e.message, true);
    }
  };

  // -------------------------------------------------------------------------
  // Overview Recent 5 Sessions + Live Tab Badges Hook
  // -------------------------------------------------------------------------

  window.updateMainTabBadgesFromStatus = function (data) {
    if (!data || typeof data !== 'object') return;
    const qCnt = Array.isArray(data.queue) ? data.queue.length : 0;
    const qEl = document.getElementById('tabBadge_queue');
    if (qEl) qEl.textContent = String(qCnt);

    const appCnt =
      (Number(data.stagingPendingCount) || 0) +
      (Number(data.reviewPendingCount) || 0) +
      (Number(data.quarantineCount) || 0);
    const appEl = document.getElementById('tabBadge_approvals');
    if (appEl) appEl.textContent = String(appCnt);

    // Render recent 5 sessions in Overview tab
    const box = document.getElementById('overviewRecentSessions');
    if (box) {
      const sessions = Array.isArray(data.sessions) ? data.sessions.slice(0, 5) : [];
      if (!sessions.length) {
        box.innerHTML = '<div class="empty">Henüz tamamlanmış oturum kaydı yok.</div>';
      } else {
        box.innerHTML = sessions
          .map(s => {
            const ok = Number(s.ExitCode) === 0;
            const badge = ok
              ? '<span class="badge badge-green">Başarılı</span>'
              : `<span class="badge badge-red">Kod ${safeEsc(s.ExitCode)}</span>`;
            const dur = s.DurationSec != null ? `${s.DurationSec}s` : '—';
            const cid = s.ConversationId ? safeEsc(s.ConversationId) : '';
            const openBtn = cid
              ? `<button class="btn-sm" onclick="if(window.openConversation) openConversation('${cid}')">💬 İncele</button>`
              : '';
            return `<div class="overview-session-item">
              <div style="min-width:0; flex:1;">
                <strong>${safeEsc(s.Target || 'Bilinmeyen')}</strong>
                <div style="font-size:11.5px; color:var(--muted);">${safeEsc(s.Timestamp || '')} · ${s.sourceKind === 'project' ? '🚀 Proje' : s.sourceKind === 'telegram' ? '📱 Telegram' : '🤖 Otonom'} · ${s.engine === 'claude' ? '🟣' : '🔷'} <code>${safeEsc(s.Model || '')}</code> · ${dur}</div>
              </div>
              <div style="display:flex; align-items:center; gap:6px;">
                ${badge}
                ${openBtn}
              </div>
            </div>`;
          })
          .join('');
      }
    }
  };

  // Init on DOMContentLoaded / script load
  function initMainTabs() {
    const hashTab = parseMainTabFromHash();
    let savedTab = 'overview';
    try {
      savedTab = localStorage.getItem('ake_main_tab') || 'overview';
    } catch (e) {}
    const initial = hashTab || (VALID_MAIN_TABS.includes(savedTab) ? savedTab : 'overview');
    switchMainTab(initial, !hashTab);

    // Preload lightweight audit count once so badge shows immediately
    setTimeout(() => {
      if (lastAuditFetchAt === 0) refreshAuditCenter(false);
    }, 600);
  }

  window.addEventListener('hashchange', () => {
    const h = parseMainTabFromHash();
    if (h && h !== activeMainTab) {
      switchMainTab(h, true);
    }
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initMainTabs);
  } else {
    initMainTabs();
  }
})();
