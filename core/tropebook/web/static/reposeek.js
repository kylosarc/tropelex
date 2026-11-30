/**
 * Repo Seek — Scan for similar repositories, drill into a result as its
 * own seed (bounded to 3 item-scans per batch, 2 rounds deep), exclude
 * unwanted matches permanently, or bookmark one as a citation.
 */
(function () {
  'use strict';

  const SCAN_ENDPOINT = '/api/reposeek/scan';
  const SEED_ENDPOINT = '/api/reposeek/seed';
  const DESCRIBE_ENDPOINT = '/api/reposeek/describe';
  const MAX_DEPTH = 2;
  const MAX_ITEM_SCANS_PER_BATCH = 3;

  /** Current batch being viewed: {batch_id, depth, parent_batch_id, source_item, item_scans_used, repos}. */
  let currentBatch = null;
  /** Breadcrumb trail from the initial scan down to the current batch: [{label, batchId}]. batchId is null for the project root (not clickable -- re-scan via the Scan button instead). */
  let breadcrumbTrail = [];
  /** The row data behind whichever "Add Citation" click opened the modal. */
  let pendingCitationItem = null;

  /** Escape HTML to prevent XSS when rendering user-supplied strings. */
  function escapeHtml(str) {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = String(str);
    return div.innerHTML;
  }

  /** Escape a value for use inside an HTML attribute. */
  function escapeAttr(str) {
    return escapeHtml(str).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function formatSavedTime(value) {
    if (!value) return 'never';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
  }

  /** Format a number with locale separators (e.g. 1234 → "1,234"). */
  function formatNumber(n) {
    if (n == null) return '—';
    return Number(n).toLocaleString();
  }

  function getProject() {
    return (typeof state !== 'undefined' && state.currentProject) || (typeof currentProject !== 'undefined' && currentProject) || null;
  }

  /** Read the result-filter controls. */
  function getFilters() {
    const updated = document.getElementById('rs-filter-updated')?.value || '';
    const minStars = parseInt(document.getElementById('rs-filter-min-stars')?.value || '0', 10);
    return {
      min_stars: Number.isFinite(minStars) && minStars > 0 ? minStars : 0,
      pushed_within_days: updated ? parseInt(updated, 10) : null,
      license_mode: document.getElementById('rs-filter-license')?.value || 'any',
      include_archived: !!document.getElementById('rs-filter-archived')?.checked,
      include_forks: !!document.getElementById('rs-filter-forks')?.checked,
    };
  }

  /** Render a single match-reason tag. */
  function renderReason(reason) {
    return `<span class="inline-block bg-accent-sky/10 text-accent-sky border border-accent-sky/20 px-2 py-0.5 rounded font-code-sm text-code-sm">${escapeHtml(reason)}</span>`;
  }

  /** Human labels for the raw score signals returned by the scoring engine. */
  const BREAKDOWN_LABELS = {
    language: 'lang',
    topics: 'topics',
    stars: 'stars',
    description: 'desc',
    dependency: 'deps',
    readme: 'readme',
    file_tree: 'shape',
  };

  /** Render the per-signal score breakdown (raw 0-1 signals). */
  function renderBreakdown(repo) {
    const breakdown = repo.score_breakdown || {};
    const parts = Object.entries(BREAKDOWN_LABELS)
      .filter(([key]) => Number(breakdown[key] || 0) > 0)
      .map(([key, label]) => {
        const value = Number(breakdown[key]).toFixed(2);
        return `<span class="inline-block bg-surface-raised/60 text-outline border border-glass-border px-1.5 py-0.5 rounded font-code-sm text-code-sm" title="Raw ${escapeHtml(key)} signal (0-1)">${label} ${value}</span>`;
      });
    return parts.length ? parts.join(' ') : '<span class="text-outline">—</span>';
  }

  /** Render the seed fingerprint summary above the results, if this batch has one. */
  function renderSeedSummary(seed, cacheStats) {
    const el = document.getElementById('rs-seed-summary');
    if (!el) return;
    if (!seed || !seed.repo) {
      el.classList.add('hidden');
      el.innerHTML = '';
      return;
    }

    const chips = [];
    const repoUrl = `https://github.com/${seed.repo}`;
    chips.push(`<a href="${escapeHtml(repoUrl)}" target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-accent-lavender/15 text-accent-lavender border border-accent-lavender/30 font-mono text-xs hover:underline"><span class="material-symbols-outlined text-[14px]">target</span>${escapeHtml(seed.repo)}</a>`);
    if (seed.language) {
      chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-surface-raised/60 text-on-surface-variant border border-glass-border font-mono text-xs">${escapeHtml(seed.language)}</span>`);
    }
    if (seed.license) {
      chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-surface-raised/60 text-on-surface-variant border border-glass-border font-mono text-xs">${escapeHtml(seed.license)}</span>`);
    }
    const depCount = Array.isArray(seed.dependencies) ? seed.dependencies.length : 0;
    const scoredCount = Number.isFinite(seed.scored_dependency_count) ? seed.scored_dependency_count : depCount;
    const depLabel = scoredCount !== depCount
      ? `${depCount} dependencies (${scoredCount} scored)`
      : `${depCount} dependenc${depCount === 1 ? 'y' : 'ies'}`;
    chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-accent-sky/10 text-accent-sky border border-accent-sky/20 font-mono text-xs" title="Ubiquitous dev tooling is excluded from the overlap score">${depLabel}</span>`);
    const topicCount = Array.isArray(seed.topics) ? seed.topics.length : 0;
    if (topicCount) {
      chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-surface-raised/60 text-on-surface-variant border border-glass-border font-mono text-xs">${topicCount} topic${topicCount === 1 ? '' : 's'}</span>`);
    }
    for (const [key, label] of [['has_tests', 'tests'], ['has_ci', 'CI'], ['has_docker', 'Docker']]) {
      if (seed[key]) {
        chips.push(`<span class="inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-accent-lime/10 text-accent-lime border border-accent-lime/20 font-mono text-xs">${label}</span>`);
      }
    }
    if (cacheStats && (cacheStats.hits || cacheStats.misses)) {
      chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-surface-raised/60 text-outline border border-glass-border font-mono text-xs" title="GitHub lookups served from / missing the 24h cache">cache ${cacheStats.hits || 0} hit${cacheStats.hits === 1 ? '' : 's'} / ${cacheStats.misses || 0} miss${cacheStats.misses === 1 ? '' : 'es'}</span>`);
    }

    el.classList.remove('hidden');
    el.innerHTML = `<div class="flex items-center gap-2 flex-wrap">
      <span class="text-xs font-mono uppercase tracking-wider text-outline">Seed fingerprint</span>
      ${chips.join('')}
    </div>`;
  }

  /** Render the description summary above the results, if this batch has one. */
  function renderDescribeSummary(describe) {
    const el = document.getElementById('rs-describe-summary');
    if (!el) return;
    if (!describe || !describe.description) {
      el.classList.add('hidden');
      el.innerHTML = '';
      return;
    }

    const text = describe.description.length > 120
      ? `${describe.description.slice(0, 117)}…`
      : describe.description;
    const chips = [
      `<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-accent-lime/15 text-accent-lime border border-accent-lime/30 font-mono text-xs max-w-full break-words">“${escapeHtml(text)}”</span>`,
    ];
    if (describe.language) {
      chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-surface-raised/60 text-on-surface-variant border border-glass-border font-mono text-xs">${escapeHtml(describe.language)}</span>`);
    }
    const topicCount = Array.isArray(describe.topics) ? describe.topics.length : 0;
    if (topicCount) {
      chips.push(`<span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-surface-raised/60 text-on-surface-variant border border-glass-border font-mono text-xs">${topicCount} topic${topicCount === 1 ? '' : 's'}</span>`);
    }

    el.classList.remove('hidden');
    el.innerHTML = `<div class="flex items-center gap-2 flex-wrap">
      <span class="text-xs font-mono uppercase tracking-wider text-outline">Description search</span>
      ${chips.join('')}
    </div>`;
  }

  /** Render the saved-search list. */
  function renderSavedSearches(items) {
    const el = document.getElementById('rs-saved-list');
    if (!el) return;
    if (!Array.isArray(items) || items.length === 0) {
      el.innerHTML = '<p class="text-outline/70">No saved searches yet. Run a scan, choose an interval, then save it.</p>';
      return;
    }

    el.innerHTML = items.map((item) => {
      const id = escapeAttr(item.id || '');
      const name = escapeHtml(item.name || 'untitled');
      const nameAttr = escapeAttr(item.name || 'untitled');
      const mode = escapeHtml(item.mode || 'project');
      const interval = escapeHtml(item.interval || 'manual');
      const last = item.last_run_at ? `last run ${escapeHtml(formatSavedTime(item.last_run_at))}` : 'never run';
      const newCount = Number(item.last_new_count || 0);
      const newText = newCount > 0 ? ` · ${newCount} new` : '';
      const next = item.next_run_at ? ` · next ${escapeHtml(formatSavedTime(item.next_run_at))}` : '';
      const disabled = item.enabled === false ? ' · paused' : '';
      const status = item.last_status === 'error' ? ' · <span class="text-red-400">error</span>' : '';
      return `<div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 p-2.5 rounded-lg border border-glass-border/70">
        <div class="min-w-0">
          <div class="text-on-surface text-xs font-mono truncate">${name} <span class="text-outline">(${mode} · ${interval})</span></div>
          <div class="text-[11px] text-outline/70 mt-0.5">${last}${newText}${next}${disabled}${status}</div>
        </div>
        <div class="flex items-center gap-1.5 shrink-0">
          <button class="rs-saved-run-btn px-2 py-1 rounded border border-accent-lime/30 text-accent-lime text-[11px] hover:bg-accent-lime/10 cursor-pointer" data-id="${id}" data-name="${nameAttr}">Run now</button>
          <button class="rs-saved-delete-btn px-2 py-1 rounded border border-red-400/30 text-red-400 text-[11px] hover:bg-red-400/10 cursor-pointer" data-id="${id}">Delete</button>
        </div>
      </div>`;
    }).join('');
  }

  async function loadSavedSearches() {
    const project = getProject();
    if (!project) return;
    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/saved`);
      if (!res.ok) return;
      const data = await res.json();
      renderSavedSearches(data.saved || []);
    } catch (_) {
      /* saved searches are optional; keep the panel quiet on failure */
    }
  }

  async function saveCurrentSearch() {
    const project = getProject();
    if (!project) {
      renderError('No project selected. Select a project in the Memory tab first.');
      return;
    }
    if (!currentBatch) {
      renderError('Run a scan first, then save it.');
      return;
    }

    let mode = 'project';
    const params = {};
    let defaultName = `${project} similar repos`;
    if (currentBatch.seed && currentBatch.seed.repo) {
      mode = 'seed';
      params.repo_url = `https://github.com/${currentBatch.seed.repo}`;
      defaultName = `Like ${currentBatch.seed.repo}`;
    } else if (currentBatch.describe && currentBatch.describe.description) {
      mode = 'describe';
      params.description = currentBatch.describe.description;
      params.language = currentBatch.describe.language || null;
      params.topics = currentBatch.describe.topics || [];
      defaultName = currentBatch.describe.description.slice(0, 50);
    }

    const name = (window.prompt('Name this saved search', defaultName) || '').trim();
    if (!name) return;
    const interval = document.getElementById('rs-save-interval')?.value || 'manual';
    const filters = currentBatch.filters || getFilters();
    if (mode !== 'seed' && filters.license_mode === 'same_as_seed') {
      if (typeof showToast === 'function') showToast('Same-as-seed filtering requires a seed search.');
      return;
    }

    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/saved`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, mode, interval, ...params, ...filters }),
      });
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (typeof showToast === 'function') showToast(`Save failed: ${detail}`);
        return;
      }
      if (typeof showToast === 'function') showToast(`Saved “${name}”`);
      await loadSavedSearches();
    } catch (err) {
      if (typeof showToast === 'function') showToast(`Network error: ${err.message}`);
    }
  }

  async function runSavedSearchNow(savedId, name) {
    const project = getProject();
    if (!project) {
      renderError('No project selected. Select a project in the Memory tab first.');
      return;
    }

    clearState();
    setLoading(true);

    try {
      const res = await fetch(
        `/api/reposeek/${encodeURIComponent(project)}/saved/${encodeURIComponent(savedId)}/run`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            refresh: !!document.getElementById('rs-seed-refresh')?.checked,
          }),
        }
      );
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        renderError(apiErrorMessage(res, detail));
        return;
      }

      const data = await res.json();
      const batch = data.batch || {};
      currentBatch = {
        ...batch,
        batch_id: data.batch_id,
        repos: data.repos || batch.results || [],
      };
      breadcrumbTrail = [{ label: `saved: ${name}`, batchId: null }];
      renderLineage();
      renderResults(currentBatch);
      if (typeof showToast === 'function') {
        showToast(data.new_count > 0 ? `${data.new_count} new result${data.new_count === 1 ? '' : 's'}` : 'No new results');
      }
      await loadSavedSearches();
    } catch (err) {
      renderError(`Network error: ${err.message || 'Could not reach the server.'}`);
    } finally {
      setLoading(false);
    }
  }

  async function deleteSavedSearch(savedId) {
    const project = getProject();
    if (!project) return;
    if (!window.confirm('Delete this saved search? Existing batches are kept.')) return;

    try {
      const res = await fetch(
        `/api/reposeek/${encodeURIComponent(project)}/saved/${encodeURIComponent(savedId)}`,
        { method: 'DELETE' }
      );
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (typeof showToast === 'function') showToast(`Delete failed: ${detail}`);
        return;
      }
      await loadSavedSearches();
    } catch (err) {
      if (typeof showToast === 'function') showToast(`Network error: ${err.message}`);
    }
  }

  /** Render the lineage breadcrumb strip above the results table. */
  function renderLineage() {
    const el = document.getElementById('rs-lineage');
    if (!el) return;
    if (breadcrumbTrail.length <= 1) {
      el.classList.add('hidden');
      el.innerHTML = '';
      return;
    }
    el.classList.remove('hidden');
    el.innerHTML = breadcrumbTrail.map((crumb, i) => {
      const isLast = i === breadcrumbTrail.length - 1;
      const arrow = i > 0 ? '<span class="text-outline/50">→</span>' : '';
      const label = escapeHtml(crumb.label);
      if (isLast || !crumb.batchId) {
        return `${arrow}<span class="${isLast ? 'text-accent-lavender' : ''}">${label}</span>`;
      }
      return `${arrow}<button class="rs-breadcrumb-btn hover:underline hover:text-accent-lavender transition-colors cursor-pointer" data-batch-id="${escapeHtml(crumb.batchId)}">${label}</button>`;
    }).join(' ');
  }

  /** Render the full results table from a batch response. */
  function renderResults(batch) {
    const tbody = document.getElementById('rs-results-body');
    const wrapper = document.getElementById('rs-results-wrapper');
    const empty = document.getElementById('rs-empty');
    const exportControls = document.getElementById('rs-export-controls');
    if (!tbody || !wrapper) return;

    const repos = batch.repos || [];
    if (exportControls) exportControls.classList.remove('hidden');
    renderSeedSummary(batch.seed, batch.cache);
    renderDescribeSummary(batch.describe);

    if (!Array.isArray(repos) || repos.length === 0) {
      wrapper.classList.add('hidden');
      if (empty) {
        empty.classList.remove('hidden');
        empty.innerHTML = batch.depth > 0
          ? '<p class="text-on-surface-variant font-body-sm">No new matches — everything found here was already excluded or already in the batch this was derived from. This branch stops here.</p>'
          : '<p class="text-on-surface-variant font-body-sm">No similar repositories found.</p>';
      }
      return;
    }

    if (empty) empty.classList.add('hidden');
    wrapper.classList.remove('hidden');

    // The 3-per-batch cap applies to the whole batch, not per-row -- once
    // hit (or once this batch is already the terminal depth-2 round),
    // every row's Scan Item action is disabled uniformly.
    const scanItemBlocked = batch.depth >= MAX_DEPTH || (batch.item_scans_used || 0) >= MAX_ITEM_SCANS_PER_BATCH;

    tbody.innerHTML = repos.map((repo) => {
      const title = escapeHtml(repo.title || repo.name || repo.full_name || 'Untitled');
      const url = repo.url || repo.html_url || repo.repo_url || '#';
      const safeUrl = escapeHtml(url);
      const language = escapeHtml(repo.language || repo.lang || '—');
      const license = escapeHtml(repo.license || '');
      const stars = formatNumber(repo.stars ?? repo.stargazers_count ?? repo.score_stars);
      const score = repo.similarity_score != null ? Number(repo.similarity_score).toFixed(2) : (repo.score != null ? Number(repo.score).toFixed(1) : '—');
      const reasons = repo.match_reasons || repo.reasons || [];
      const reasonsHtml = Array.isArray(reasons) && reasons.length > 0
        ? reasons.map(renderReason).join(' ')
        : '<span class="text-outline">—</span>';
      const hasBreakdown = repo.score_breakdown && Object.keys(repo.score_breakdown).length > 0;
      const breakdownHtml = hasBreakdown
        ? `<div class="flex flex-wrap gap-1 mt-1.5">${renderBreakdown(repo)}</div>`
        : '';
      const clusterChips = [];
      if (repo.duplicate_of) {
        clusterChips.push(`<span class="inline-block bg-amber-400/10 text-amber-300 border border-amber-400/20 px-2 py-0.5 rounded font-code-sm text-code-sm">duplicate of ${escapeHtml(repo.duplicate_of)}</span>`);
      } else if (repo.cluster_size > 1) {
        clusterChips.push(`<span class="inline-block bg-amber-400/10 text-amber-300 border border-amber-400/20 px-2 py-0.5 rounded font-code-sm text-code-sm">+${repo.cluster_size - 1} similar</span>`);
      }
      const clusterHtml = clusterChips.length
        ? `<div class="flex flex-wrap gap-1 mt-1.5">${clusterChips.join(' ')}</div>`
        : '';
      const description = repo.description || '';

      return `<tr class="border-b border-glass-border hover:bg-surface-container/30 transition-colors" data-url="${safeUrl}">
        <td class="py-3 px-3 md:px-4">
          <a href="${safeUrl}" target="_blank" rel="noopener noreferrer"
             class="text-accent-lavender hover:underline font-body-sm break-all">${title}</a>
        </td>
        <td class="py-3 px-3 md:px-4 font-code-sm text-on-surface-variant whitespace-nowrap">${language}${license ? `<div class="text-[11px] text-outline/70">${license}</div>` : ''}</td>
        <td class="py-3 px-3 md:px-4 font-code-sm text-on-surface-variant text-right whitespace-nowrap">${stars}</td>
        <td class="py-3 px-3 md:px-4 font-code-sm text-accent-lime text-right whitespace-nowrap">${score}</td>
        <td class="py-3 px-3 md:px-4">
          <div class="flex flex-wrap gap-1">${reasonsHtml}</div>
          ${breakdownHtml}
          ${clusterHtml}
        </td>
        <td class="py-3 px-3 md:px-4">
          <div class="flex items-center gap-1.5 flex-wrap">
            <button class="rs-cite-btn px-2 py-1 rounded border border-glass-border text-outline font-code-sm hover:bg-surface-raised transition-all cursor-pointer"
                    data-title="${escapeHtml(title)}" data-url="${safeUrl}" data-description="${escapeHtml(description)}">Add Citation</button>
            <button class="rs-exclude-btn px-2 py-1 rounded border border-red-400/30 text-red-400 font-code-sm hover:bg-red-400/10 transition-all cursor-pointer"
                    data-title="${escapeHtml(title)}" data-url="${safeUrl}">Exclude</button>
            ${scanItemBlocked ? '' : `<button class="rs-scan-item-btn px-2 py-1 rounded border border-accent-lavender/30 text-accent-lavender font-code-sm hover:bg-accent-lavender/10 transition-all cursor-pointer" data-title="${escapeHtml(title)}" data-url="${safeUrl}">Scan Item</button>`}
            <button class="rs-research-item-btn px-2 py-1 rounded border border-accent-sky/30 text-accent-sky font-code-sm hover:bg-accent-sky/10 transition-all cursor-pointer" data-title="${escapeHtml(title)}" data-url="${safeUrl}" title="Run a lightweight Deep Research pass on this repo and import findings as citations">Research</button>
          </div>
        </td>
      </tr>`;
    }).join('');
  }

  /** Render an error message in the error area. */
  function renderError(message) {
    const el = document.getElementById('rs-error');
    const empty = document.getElementById('rs-empty');
    const wrapper = document.getElementById('rs-results-wrapper');
    if (!el) return;

    if (wrapper) wrapper.classList.add('hidden');
    if (empty) empty.classList.add('hidden');

    el.classList.remove('hidden');
    el.innerHTML = `<div class="flex items-center gap-2 text-error bg-error-container/10 border border-error/30 rounded p-3">
      <span class="material-symbols-outlined text-[18px]">error</span>
      <span class="font-body-sm">${escapeHtml(message)}</span>
    </div>`;
  }

  /** Clear all result/error/empty states. */
  function clearState() {
    const error = document.getElementById('rs-error');
    const empty = document.getElementById('rs-empty');
    const wrapper = document.getElementById('rs-results-wrapper');
    const tbody = document.getElementById('rs-results-body');
    const seedSummary = document.getElementById('rs-seed-summary');
    const describeSummary = document.getElementById('rs-describe-summary');

    if (error) { error.classList.add('hidden'); error.innerHTML = ''; }
    if (empty) { empty.classList.add('hidden'); empty.innerHTML = ''; }
    if (wrapper) wrapper.classList.add('hidden');
    if (tbody) tbody.innerHTML = '';
    if (seedSummary) { seedSummary.classList.add('hidden'); seedSummary.innerHTML = ''; }
    if (describeSummary) { describeSummary.classList.add('hidden'); describeSummary.innerHTML = ''; }
  }

  /** Set loading state — spinner visible, buttons disabled, scan line active. */
  function setLoading(loading) {
    const btn = document.getElementById('rs-scan-btn');
    const spinner = document.getElementById('rs-spinner');
    const btnText = document.getElementById('rs-btn-text');
    const seedBtn = document.getElementById('rs-seed-btn');
    const seedSpinner = document.getElementById('rs-seed-spinner');
    const describeBtn = document.getElementById('rs-describe-btn');
    const describeSpinner = document.getElementById('rs-describe-spinner');

    if (btn) {
      btn.disabled = loading;
      btn.classList.toggle('scanning', loading);
    }
    if (spinner) spinner.classList.toggle('hidden', !loading);
    if (btnText) btnText.classList.toggle('hidden', loading);
    if (seedBtn) seedBtn.disabled = loading;
    if (seedSpinner) seedSpinner.classList.toggle('hidden', !loading);
    if (describeBtn) describeBtn.disabled = loading;
    if (describeSpinner) describeSpinner.classList.toggle('hidden', !loading);
  }

  function apiErrorMessage(res, detail) {
    if (res.status === 404) return 'Repo Seek endpoint not found. The feature may not be enabled yet.';
    if (res.status === 409) return detail || `Request blocked (${res.status})`;
    if (res.status === 429) return `Rate limited: ${detail}`;
    if (res.status >= 500) return `Server error: ${detail}`;
    return `Request failed (${res.status}): ${detail}`;
  }

  async function extractErrorDetail(res) {
    let detail = `Server returned ${res.status}`;
    try {
      const body = await res.json();
      detail = body.detail || body.error || detail;
    } catch (_) { /* non-JSON body */ }
    return detail;
  }

  /** Main scan handler — the initial, project-level scan. */
  async function runScan() {
    const project = getProject();

    if (!project) {
      renderError('No project selected. Select a project in the Memory tab first.');
      return;
    }

    const filters = getFilters();
    if (filters.license_mode === 'same_as_seed') {
      renderError('“Same as seed” license filtering is only available for seed scans.');
      return;
    }

    clearState();
    setLoading(true);

    try {
      const params = new URLSearchParams({
        project,
        min_stars: String(filters.min_stars),
        license_mode: filters.license_mode,
        include_archived: String(filters.include_archived),
        include_forks: String(filters.include_forks),
      });
      if (filters.pushed_within_days != null) {
        params.set('pushed_within_days', String(filters.pushed_within_days));
      }
      const res = await fetch(`${SCAN_ENDPOINT}?${params.toString()}`);

      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (res.status === 503) {
          renderError(`Rate limited: ${detail}`);
        } else {
          renderError(apiErrorMessage(res, detail));
        }
        return;
      }

      const data = await res.json();
      currentBatch = data;
      breadcrumbTrail = [{ label: project, batchId: null }];
      renderLineage();
      renderResults(data);
    } catch (err) {
      renderError(`Network error: ${err.message || 'Could not reach the server.'}`);
    } finally {
      setLoading(false);
    }
  }

  /** "Find Similar to Seed" — build a fingerprint from a repo URL and scan from it. */
  async function runSeedScan() {
    const project = getProject();
    if (!project) {
      renderError('No project selected. Select a project in the Memory tab first.');
      return;
    }

    const input = document.getElementById('rs-seed-url');
    const repoUrl = (input?.value || '').trim();
    if (!repoUrl) {
      renderError('Paste a GitHub repository URL or owner/repo first.');
      return;
    }

    clearState();
    setLoading(true);

    try {
      const res = await fetch(SEED_ENDPOINT, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project,
          repo_url: repoUrl,
          refresh: !!document.getElementById('rs-seed-refresh')?.checked,
          ...getFilters(),
        }),
      });

      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (res.status === 503) {
          renderError(`Rate limited: ${detail}`);
        } else {
          renderError(apiErrorMessage(res, detail));
        }
        return;
      }

      const data = await res.json();
      currentBatch = data;
      breadcrumbTrail = [{ label: `seed: ${(data.seed && data.seed.repo) || repoUrl}`, batchId: null }];
      renderLineage();
      renderResults(data);
    } catch (err) {
      renderError(`Network error: ${err.message || 'Could not reach the server.'}`);
    } finally {
      setLoading(false);
    }
  }

  /** "Describe Search" — find repos from a free-text description. */
  async function runDescribeScan() {
    const project = getProject();
    if (!project) {
      renderError('No project selected. Select a project in the Memory tab first.');
      return;
    }

    const description = (document.getElementById('rs-describe-input')?.value || '').trim();
    if (description.length < 3) {
      renderError('Describe what you want in at least a few words.');
      return;
    }
    const language = (document.getElementById('rs-describe-language')?.value || '').trim();
    const topics = (document.getElementById('rs-describe-topics')?.value || '')
      .split(',')
      .map((topic) => topic.trim())
      .filter(Boolean);

    clearState();
    setLoading(true);

    try {
      const res = await fetch(DESCRIBE_ENDPOINT, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project,
          description,
          language: language || null,
          topics,
          refresh: !!document.getElementById('rs-seed-refresh')?.checked,
          ...getFilters(),
        }),
      });

      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (res.status === 503) {
          renderError(`Rate limited: ${detail}`);
        } else {
          renderError(apiErrorMessage(res, detail));
        }
        return;
      }

      const data = await res.json();
      currentBatch = data;
      breadcrumbTrail = [{ label: `describe: ${description.slice(0, 40)}`, batchId: null }];
      renderLineage();
      renderResults(data);
    } catch (err) {
      renderError(`Network error: ${err.message || 'Could not reach the server.'}`);
    } finally {
      setLoading(false);
    }
  }

  /** "Scan Item" — profile one result as its own project, search from it, replace the view with the new (child) batch. */
  async function scanItem(itemUrl, itemTitle) {
    const project = getProject();
    if (!project || !currentBatch) return;

    clearState();
    setLoading(true);

    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/batches/${encodeURIComponent(currentBatch.batch_id)}/items/scan`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ item_url: itemUrl }),
      });

      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        renderError(apiErrorMessage(res, detail));
        return;
      }

      const data = await res.json();
      currentBatch = data;
      breadcrumbTrail.push({ label: itemTitle, batchId: data.batch_id });
      renderLineage();
      renderResults(data);
    } catch (err) {
      renderError(`Network error: ${err.message || 'Could not reach the server.'}`);
    } finally {
      setLoading(false);
    }
  }

  /** "Research" — run a lightweight Deep Research pass on this repo and
   * import findings as citations tagged repo:<title>. Unlike Scan Item,
   * this is a one-shot side effect (citations written elsewhere), not a
   * new lineage node -- the current batch view doesn't change. */
  async function researchItem(itemUrl, itemTitle, btn) {
    const project = getProject();
    if (!project || !currentBatch) return;

    if (btn) { btn.disabled = true; btn.textContent = 'Researching…'; }

    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/batches/${encodeURIComponent(currentBatch.batch_id)}/items/research`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ item_url: itemUrl }),
      });

      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (typeof showToast === 'function') showToast(`Research failed: ${detail}`);
        return;
      }

      const data = await res.json();
      if (typeof showToast === 'function') {
        showToast(data.imported > 0
          ? `Imported ${data.imported} citation${data.imported === 1 ? '' : 's'} from researching "${itemTitle}"`
          : `No new sources found researching "${itemTitle}"`);
      }
    } catch (err) {
      if (typeof showToast === 'function') showToast(`Network error: ${err.message}`);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = 'Research'; }
    }
  }

  /** Click a breadcrumb segment — reload a historical batch without re-scanning. */
  async function loadBatch(batchId) {
    const project = getProject();
    if (!project) return;

    clearState();
    setLoading(true);

    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/batches/${encodeURIComponent(batchId)}`);
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        renderError(apiErrorMessage(res, detail));
        return;
      }
      const batch = await res.json();
      currentBatch = { ...batch, repos: batch.results };
      // Trim the trail back to (and including) the clicked crumb.
      const idx = breadcrumbTrail.findIndex((c) => c.batchId === batchId);
      if (idx !== -1) breadcrumbTrail = breadcrumbTrail.slice(0, idx + 1);
      renderLineage();
      renderResults(currentBatch);
    } catch (err) {
      renderError(`Network error: ${err.message || 'Could not reach the server.'}`);
    } finally {
      setLoading(false);
    }
  }

  /** "Exclude" — permanently hide this repo from future scans, remove its row now. */
  async function excludeItem(url, title, rowEl) {
    const project = getProject();
    if (!project) return;

    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/exclude`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url, title }),
      });
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (typeof showToast === 'function') showToast(`Exclude failed: ${detail}`);
        return;
      }
      if (rowEl) rowEl.remove();
      if (currentBatch && Array.isArray(currentBatch.repos)) {
        currentBatch.repos = currentBatch.repos.filter((r) => (r.url || r.html_url) !== url);
      }
      if (typeof showToast === 'function') showToast('Excluded — won\'t appear in future scans.');
    } catch (err) {
      if (typeof showToast === 'function') showToast(`Network error: ${err.message}`);
    }
  }

  // ── Add Citation modal ──────────────────────────────────────────────

  function openCitationModal(title, url, description) {
    pendingCitationItem = { title, url, description };
    const modal = document.getElementById('rs-citation-modal');
    const titleEl = document.getElementById('rs-citation-title');
    const urlEl = document.getElementById('rs-citation-url');
    const summaryEl = document.getElementById('rs-citation-summary');
    if (titleEl) titleEl.value = title || '';
    if (urlEl) urlEl.value = url || '';
    if (summaryEl) summaryEl.value = description || '';
    if (modal) { modal.classList.remove('hidden'); modal.classList.add('flex'); }
  }

  function closeCitationModal() {
    pendingCitationItem = null;
    const modal = document.getElementById('rs-citation-modal');
    if (modal) { modal.classList.add('hidden'); modal.classList.remove('flex'); }
  }

  async function submitCitation() {
    const title = (document.getElementById('rs-citation-title')?.value || '').trim();
    const url = (document.getElementById('rs-citation-url')?.value || '').trim();
    const summary = (document.getElementById('rs-citation-summary')?.value || '').trim();
    if (!title || !url) {
      if (typeof showToast === 'function') showToast('Title and URL are required');
      return;
    }
    try {
      const res = await fetch('/api/citations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title, url, summary, source: 'reposeek', tags: ['reposeek'] }),
      });
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (typeof showToast === 'function') showToast(`Citation failed: ${detail}`);
        return;
      }
      if (typeof showToast === 'function') showToast('Citation added');
      closeCitationModal();
      // Row deliberately stays in results -- Add Citation doesn't remove it.
    } catch (err) {
      if (typeof showToast === 'function') showToast(`Network error: ${err.message}`);
    }
  }

  // ── Export ───────────────────────────────────────────────────────────

  function copyToClipboard(text, successMessage) {
    navigator.clipboard.writeText(text).then(() => {
      if (typeof showToast === 'function') showToast(successMessage);
    }).catch((err) => {
      if (typeof showToast === 'function') showToast(`Copy failed: ${err.message}`);
    });
  }

  function copyCurrentBatchAsJson() {
    if (!currentBatch) return;
    copyToClipboard(JSON.stringify(currentBatch, null, 2), 'Copied batch as JSON');
  }

  function copyCurrentBatchAsMarkdown() {
    if (!currentBatch) return;
    const repos = currentBatch.repos || [];
    const lines = [`# Repo Seek — ${getProject() || ''}`, ''];
    if (currentBatch.describe) {
      lines.push(`Description: ${currentBatch.describe.description}`);
    } else if (currentBatch.seed) {
      const deps = (currentBatch.seed.dependencies || []).length;
      lines.push(`Seed: ${currentBatch.seed.repo} (${deps} dependenc${deps === 1 ? 'y' : 'ies'})`);
    } else if (currentBatch.source_item) {
      lines.push(`Derived from: ${currentBatch.source_item.title} (round ${currentBatch.depth})`);
    } else {
      lines.push('Initial scan');
    }
    lines.push('');
    if (!repos.length) {
      lines.push('_No results._');
    }
    repos.forEach((r) => {
      let clusterNote = '';
      if (r.duplicate_of) {
        clusterNote = ` — duplicate of ${r.duplicate_of}`;
      } else if (r.cluster_size > 1) {
        clusterNote = ` — +${r.cluster_size - 1} similar`;
      }
      lines.push(`- [${r.title}](${r.url}) — ${r.language || 'unknown'}, ${r.stars || 0} stars, score ${(r.similarity_score ?? 0).toFixed(2)}${clusterNote}`);
    });
    copyToClipboard(lines.join('\n'), 'Copied batch as Markdown');
  }

  async function exportAll() {
    const project = getProject();
    if (!project) return;
    try {
      const res = await fetch(`/api/reposeek/${encodeURIComponent(project)}/export?format=markdown`);
      if (!res.ok) {
        const detail = await extractErrorDetail(res);
        if (typeof showToast === 'function') showToast(`Export failed: ${detail}`);
        return;
      }
      const text = await res.text();
      const blob = new Blob([text], { type: 'text/markdown' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `reposeek-${project}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (err) {
      if (typeof showToast === 'function') showToast(`Network error: ${err.message}`);
    }
  }

  // ── Event wiring ─────────────────────────────────────────────────────

  function init() {
    const scanBtn = document.getElementById('rs-scan-btn');
    if (scanBtn) scanBtn.addEventListener('click', runScan);

    const seedBtn = document.getElementById('rs-seed-btn');
    if (seedBtn) seedBtn.addEventListener('click', runSeedScan);
    const seedInput = document.getElementById('rs-seed-url');
    if (seedInput) {
      seedInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') runSeedScan();
      });
    }

    const describeBtn = document.getElementById('rs-describe-btn');
    if (describeBtn) describeBtn.addEventListener('click', runDescribeScan);
    const describeInput = document.getElementById('rs-describe-input');
    if (describeInput) {
      describeInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) runDescribeScan();
      });
    }

    const lineageEl = document.getElementById('rs-lineage');
    if (lineageEl) {
      lineageEl.addEventListener('click', (e) => {
        const btn = e.target.closest('.rs-breadcrumb-btn');
        if (btn) loadBatch(btn.dataset.batchId);
      });
    }

    const tbody = document.getElementById('rs-results-body');
    if (tbody) {
      tbody.addEventListener('click', (e) => {
        const citeBtn = e.target.closest('.rs-cite-btn');
        if (citeBtn) {
          openCitationModal(citeBtn.dataset.title, citeBtn.dataset.url, citeBtn.dataset.description);
          return;
        }
        const excludeBtn = e.target.closest('.rs-exclude-btn');
        if (excludeBtn) {
          const row = excludeBtn.closest('tr');
          excludeItem(excludeBtn.dataset.url, excludeBtn.dataset.title, row);
          return;
        }
        const scanItemBtn = e.target.closest('.rs-scan-item-btn');
        if (scanItemBtn) {
          scanItem(scanItemBtn.dataset.url, scanItemBtn.dataset.title);
          return;
        }
        const researchItemBtn = e.target.closest('.rs-research-item-btn');
        if (researchItemBtn) {
          researchItem(researchItemBtn.dataset.url, researchItemBtn.dataset.title, researchItemBtn);
        }
      });
    }

    const cancelBtn = document.getElementById('rs-citation-cancel-btn');
    if (cancelBtn) cancelBtn.addEventListener('click', closeCitationModal);
    const submitBtn = document.getElementById('rs-citation-submit-btn');
    if (submitBtn) submitBtn.addEventListener('click', submitCitation);
    const modal = document.getElementById('rs-citation-modal');
    if (modal) {
      modal.addEventListener('click', (e) => {
        if (e.target === modal) closeCitationModal(); // click on the backdrop
      });
    }

    const copyJsonBtn = document.getElementById('rs-copy-json-btn');
    if (copyJsonBtn) copyJsonBtn.addEventListener('click', copyCurrentBatchAsJson);
    const copyMdBtn = document.getElementById('rs-copy-md-btn');
    if (copyMdBtn) copyMdBtn.addEventListener('click', copyCurrentBatchAsMarkdown);
    const exportAllBtn = document.getElementById('rs-export-all-btn');
    if (exportAllBtn) exportAllBtn.addEventListener('click', exportAll);

    const saveCurrentBtn = document.getElementById('rs-save-current-btn');
    if (saveCurrentBtn) saveCurrentBtn.addEventListener('click', saveCurrentSearch);
    const savedList = document.getElementById('rs-saved-list');
    if (savedList) {
      savedList.addEventListener('click', (e) => {
        const runBtn = e.target.closest('.rs-saved-run-btn');
        if (runBtn) {
          runSavedSearchNow(runBtn.dataset.id, runBtn.dataset.name);
          return;
        }
        const deleteBtn = e.target.closest('.rs-saved-delete-btn');
        if (deleteBtn) deleteSavedSearch(deleteBtn.dataset.id);
      });
    }
    loadSavedSearches();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
