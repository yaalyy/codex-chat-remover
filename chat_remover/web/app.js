'use strict';

const state = {
  snapshot: null,
  tab: 'threads',
  q: '',
  filter: 'all',
  sort: 'updated',
  order: 'desc',
  selectedThreads: new Set(),
  selectedDirs: new Set(),
  selectedProjects: new Set(),
  selectedGroups: new Map(),
  dirQuery: '',
  dirSort: 'count',
  modal: null,
  previewContext: null,
  preview: null,
  deleteBusy: false,
  options: {
    include_logs: false,
    include_memories: false,
    include_artifacts: false,
    cascade_threads: false,
    include_directory_threads: false,
    delete_projects: true,
  },
  confirmText: '',
  confirmChecked: false,
  loading: false,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function fmtBytes(n) {
  let v = Number(n || 0);
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return i === 0 ? `${Math.round(v)} B` : `${v.toFixed(1)} ${units[i]}`;
}

function fmtTime(ms) {
  if (!ms) return '—';
  try {
    return new Date(ms).toLocaleString('zh-CN', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  } catch (err) {
    return '—';
  }
}

function toast(message, kind) {
  const el = $('#toast');
  if (!el) return;
  el.textContent = message;
  el.className = `toast${kind === 'error' ? ' error' : ''}`;
  el.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => {
    el.hidden = true;
  }, 3600);
}

async function api(path, body) {
  const opts = body === undefined
    ? {}
    : {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      };
  const res = await fetch(path, opts);
  let data = null;
  try {
    data = await res.json();
  } catch (err) {
    data = null;
  }
  if (!res.ok) {
    const err = new Error((data && data.message) || `请求失败 (${res.status})`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function appRunning() {
  return !!(state.snapshot && state.snapshot.app_running && state.snapshot.app_running.running);
}

async function loadAll(force) {
  state.loading = true;
  const status = $('#app-status');
  if (status) status.textContent = '扫描中…';
  try {
    const snap = await api(`/api/all${force ? `?force=1&t=${Date.now()}` : ''}`);
    state.snapshot = snap;
    pruneSelections();
    renderAll();
  } catch (err) {
    toast(`扫描失败：${err.message}`, 'error');
    if (status) status.textContent = '扫描失败';
  } finally {
    state.loading = false;
  }
}

function pruneSelections() {
  const snap = state.snapshot;
  if (!snap) return;
  const liveThreads = new Set(snap.threads.map((t) => t.id));
  state.selectedThreads = new Set(
    [...state.selectedThreads].filter((id) => liveThreads.has(id))
  );
  const dirKeys = new Set((snap.directories || []).map((d) => d.key));
  state.selectedDirs = new Set(
    [...state.selectedDirs].filter((key) => dirKeys.has(key))
  );
  const projectIds = new Set(snap.projects.map((p) => p.id));
  state.selectedProjects = new Set(
    [...state.selectedProjects].filter((id) => projectIds.has(id))
  );
  const groups = new Map((snap.orphans.groups || []).map((g) => [g.key, g]));
  const next = new Map();
  for (const [key, ids] of state.selectedGroups.entries()) {
    const group = groups.get(key);
    if (!group || !group.deletable) continue;
    const valid = new Set((group.items || []).map((it) => it.id));
    const kept = new Set([...ids].filter((id) => valid.has(id)));
    if (kept.size) next.set(key, kept);
  }
  state.selectedGroups = next;
}

// ---------------------------------------------------------------------------
// Rendering: shell
// ---------------------------------------------------------------------------
function renderAll() {
  renderHeader();
  renderStats();
  renderTabs();
  renderPanel();
  renderFooter();
  renderModal();
}

function renderHeader() {
  const el = $('#app-status');
  if (!el || !state.snapshot) return;
  if (appRunning()) {
    el.className = 'pill danger';
    el.textContent = '应用运行中 · 删除前请退出';
  } else {
    el.className = 'pill ok';
    el.textContent = '应用未运行 · 可安全删除';
  }
  const notice = $('#app-notice');
  if (!notice) return;
  if (appRunning()) {
    notice.hidden = false;
    notice.className = 'notice danger';
    notice.innerHTML =
      `<span>⚠️</span><span>${esc(state.snapshot.app_running.detail)} 浏览与预览不受影响；执行彻底删除前请先从应用菜单或系统托盘完全退出应用。</span>`;
  } else {
    notice.hidden = true;
  }
}

function statCard(label, value, hint) {
  return `<div class="stat">
    <div class="label">${esc(label)}</div>
    <div class="value">${esc(value)}</div>
    <div class="hint">${esc(hint || '')}</div>
  </div>`;
}

function renderStats() {
  const el = $('#stats');
  const snap = state.snapshot;
  if (!el || !snap) return;
  const t = snap.totals;
  const archived = snap.threads.filter((x) => x.archived).length;
  const noProject = snap.threads.filter((x) => !x.project_id).length;
  el.innerHTML = [
    statCard('本地会话', t.thread_count, `${archived} 个已归档 · ${noProject} 个未归类`),
    statCard('本地占用', fmtBytes(t.local_bytes), '数据目录 + 支持目录'),
    statCard('孤儿残留', t.orphan_items, `${fmtBytes(t.orphan_bytes)} 可释放`),
    statCard('空项目', t.empty_project_count, '已无关联会话的项目'),
    statCard('应用报告占用', fmtBytes(t.storage_reported_bytes), 'storage-cache totalBytes'),
  ].join('');
}

function renderTabs() {
  const snap = state.snapshot;
  if (!snap) return;
  $('#tab-threads-count').textContent = snap.totals.thread_count;
  const dirCountEl = $('#tab-directories-count');
  if (dirCountEl) dirCountEl.textContent = snap.totals.directory_count || 0;
  $('#tab-projects-count').textContent = snap.totals.project_count;
  $('#tab-orphans-count').textContent = snap.totals.orphan_items;
  $$('#tabs .tab').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tab === state.tab);
  });
}

function renderFooter() {
  const el = $('#footer');
  const snap = state.snapshot;
  if (!el || !snap) return;
  el.innerHTML = `
    <span>数据目录：<code>${esc(snap.roots.codex_home)}</code> · 支持目录：<code>${esc(snap.roots.support_dir)}</code></span>
    <span>仅监听 127.0.0.1 · 扫描于 ${esc(fmtTime(snap.generated_at_ms))}</span>
  `;
}

// ---------------------------------------------------------------------------
// Threads
// ---------------------------------------------------------------------------
function filteredThreads() {
  const snap = state.snapshot;
  if (!snap) return [];
  const q = state.q.trim().toLowerCase();
  const list = snap.threads.filter((t) => {
    if (state.filter === 'archived' && !t.archived) return false;
    if (state.filter === 'active' && t.archived) return false;
    if (state.filter === 'project' && !t.project_id) return false;
    if (state.filter === 'no_project' && t.project_id) return false;
    if (state.filter === 'missing' && t.rollout_exists !== false) return false;
    if (q) {
      const hay = [t.title, t.preview, t.cwd, t.id, t.project_name]
        .join(' ')
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  const dir = state.order === 'asc' ? 1 : -1;
  return list.sort((a, b) => {
    let ka;
    let kb;
    if (state.sort === 'size') {
      ka = a.breakdown.total_bytes;
      kb = b.breakdown.total_bytes;
    } else if (state.sort === 'created') {
      ka = a.created_at_ms;
      kb = b.created_at_ms;
    } else if (state.sort === 'title') {
      ka = a.title;
      kb = b.title;
    } else {
      ka = a.updated_at_ms;
      kb = b.updated_at_ms;
    }
    if (ka < kb) return -1 * dir;
    if (ka > kb) return 1 * dir;
    return a.id < b.id ? -1 : 1;
  });
}

function selectedThreadBytes() {
  if (!state.snapshot) return 0;
  let sum = 0;
  for (const t of state.snapshot.threads) {
    if (state.selectedThreads.has(t.id)) sum += t.breakdown.total_bytes || 0;
  }
  return sum;
}

function threadsTableInner() {
  const visible = filteredThreads();
  if (!visible.length) {
    return `<div class="empty"><div class="big">没有匹配的会话</div><div>试试清空搜索或切换筛选条件。</div></div>`;
  }
  const rows = visible.map((t) => {
    const checked = state.selectedThreads.has(t.id);
    const tags = [];
    if (t.archived) tags.push('<span class="tag archived">已归档</span>');
    if (t.rollout_exists === false) tags.push('<span class="tag danger">缺失文件</span>');
    if (t.segments && t.segments.length) tags.push(`<span class="tag">含 ${t.segments.length} 段</span>`);
    if (!t.project_id) tags.push('<span class="tag">未归类</span>');
    const reported = t.reported_bytes != null
      ? `应用报告：${fmtBytes(t.reported_bytes)}`
      : '无应用报告数据';
    return `<tr class="${checked ? 'selected' : ''}">
      <td class="check"><input type="checkbox" data-change="thread" data-id="${esc(t.id)}" ${checked ? 'checked' : ''} aria-label="选择会话"></td>
      <td>
        <div class="title-cell">
          <button class="linklike" type="button" data-action="detail-thread" data-id="${esc(t.id)}">${esc(t.title)}</button>
          <div class="sub" title="${esc(t.cwd || t.id)}">${esc(t.cwd || t.id)}</div>
        </div>
      </td>
      <td class="nowrap">${t.project_name ? esc(t.project_name) : '<span class="muted">—</span>'}</td>
      <td class="nowrap muted" title="${esc(fmtTime(t.updated_at_ms))}">${esc(fmtTime(t.updated_at_ms))}</td>
      <td class="nowrap" title="${esc(reported)}">${esc(fmtBytes(t.breakdown.total_bytes))}</td>
      <td>${tags.join('')}</td>
    </tr>`;
  });
  return `<div class="table-wrap"><table>
    <thead><tr>
      <th class="check"></th><th>标题 / 路径</th><th>项目</th><th>更新时间</th><th>本地大小</th><th>状态</th>
    </tr></thead>
    <tbody>${rows.join('')}</tbody>
  </table></div>`;
}

function threadsSummaryInner() {
  const visible = filteredThreads();
  const n = state.selectedThreads.size;
  return `<span>已选 <strong>${n}</strong> 个会话 · 约 <strong>${esc(fmtBytes(selectedThreadBytes()))}</strong></span>
    <span>显示 ${visible.length} / ${state.snapshot.totals.thread_count} 个会话</span>`;
}

function threadsPanelInner() {
  const n = state.selectedThreads.size;
  const select = (id, value, options) => {
    const opts = options.map(([v, label]) =>
      `<option value="${esc(v)}" ${v === value ? 'selected' : ''}>${esc(label)}</option>`
    ).join('');
    return `<select class="select" id="${id}">${opts}</select>`;
  };
  return `
    <div class="toolbar">
      <input class="input search" id="thread-search" type="search" placeholder="搜索标题、路径、ID…" value="${esc(state.q)}">
      ${select('thread-filter', state.filter, [
        ['all', '全部会话'],
        ['active', '未归档'],
        ['archived', '已归档'],
        ['project', '有项目'],
        ['no_project', '未归类'],
        ['missing', '缺失 rollout 文件'],
      ])}
      ${select('thread-sort', state.sort, [
        ['updated', '按更新时间'],
        ['created', '按创建时间'],
        ['size', '按本地大小'],
        ['title', '按标题'],
      ])}
      <button class="btn btn-ghost" type="button" data-action="toggle-order">${state.order === 'desc' ? '降序 ↓' : '升序 ↑'}</button>
      <span class="spacer"></span>
      <button class="btn btn-ghost" type="button" data-action="select-all-visible">全选当前</button>
      <button class="btn btn-ghost" type="button" data-action="clear-threads" ${n ? '' : 'disabled'}>清除选择</button>
      <button class="btn btn-danger" type="button" data-action="preview-threads" ${n ? '' : 'disabled'}>预览删除 <span class="badge">${n}</span></button>
    </div>
    <div class="bulk-bar" id="threads-summary">${threadsSummaryInner()}</div>
    <div id="threads-table">${threadsTableInner()}</div>
  `;
}

function refreshThreadsView() {
  const table = $('#threads-table');
  if (table) table.innerHTML = threadsTableInner();
  const summary = $('#threads-summary');
  if (summary) summary.innerHTML = threadsSummaryInner();
}

// ---------------------------------------------------------------------------
// Project directories (grouped by thread cwd)
// ---------------------------------------------------------------------------
function filteredDirectories() {
  const list = (state.snapshot && state.snapshot.directories) || [];
  const q = state.dirQuery.trim().toLowerCase();
  const arr = list.filter((d) => {
    if (!q) return true;
    const hay = [d.key, d.label, ...(d.project_refs || []).map((p) => p.name)]
      .join(' ')
      .toLowerCase();
    return hay.includes(q);
  });
  return arr.sort((a, b) => {
    if (state.dirSort === 'path') {
      if (!a.key) return 1;
      if (!b.key) return -1;
      return a.key < b.key ? -1 : a.key > b.key ? 1 : 0;
    }
    if (state.dirSort === 'size') {
      return (b.thread_bytes - a.thread_bytes) || (b.thread_count - a.thread_count);
    }
    return (b.thread_count - a.thread_count) || (b.thread_bytes - a.thread_bytes) || (a.key < b.key ? -1 : 1);
  });
}

function selectedDirBytes() {
  const map = new Map(
    ((state.snapshot && state.snapshot.directories) || []).map((d) => [d.key, d])
  );
  let sum = 0;
  for (const key of state.selectedDirs) {
    sum += (map.get(key) || {}).thread_bytes || 0;
  }
  return sum;
}

function dirsSummaryInner() {
  const visible = filteredDirectories();
  return `<span>已选 <strong>${state.selectedDirs.size}</strong> 个目录 · 约 <strong>${esc(fmtBytes(selectedDirBytes()))}</strong></span>
    <span>显示 ${visible.length} / ${state.snapshot.totals.directory_count || 0} 个目录</span>`;
}

function dirsListInner() {
  const list = filteredDirectories();
  if (!list.length) {
    return `<div class="empty"><div class="big">没有匹配的项目目录</div><div>试试清空搜索。</div></div>`;
  }
  return list.map((d) => {
    const checked = state.selectedDirs.has(d.key);
    const refs = (d.project_refs || [])
      .map((p) => `<span class="tag accent">项目：${esc(p.name)}</span>`)
      .join('');
    const threadRows = (d.threads || []).map((t) => `<div class="dir-thread">
        <button class="linklike" type="button" data-action="detail-thread" data-id="${esc(t.id)}">${esc(t.title)}</button>
        <span class="muted nowrap">${esc(fmtTime(t.updated_at_ms))}</span>
        <span class="muted nowrap">${esc(fmtBytes(t.total_bytes))}</span>
      </div>`).join('');
    const tags = [
      `<span class="tag">${d.thread_count} 个会话</span>`,
      `<span class="tag">${esc(fmtBytes(d.thread_bytes))}</span>`,
      d.archived_count ? `<span class="tag archived">${d.archived_count} 个归档</span>` : '',
      refs || '<span class="tag">无项目记录</span>',
      d.orphan_session_files ? `<span class="tag danger">孤立会话文件 ${d.orphan_session_files}</span>` : '',
      d.orphan_catalog_rows ? `<span class="tag danger">过期目录条目 ${d.orphan_catalog_rows}</span>` : '',
      d.last_updated_ms ? `<span class="muted">最近更新 ${esc(fmtTime(d.last_updated_ms))}</span>` : '',
    ].filter(Boolean).join('');
    return `<div class="dir-card ${checked ? 'selected' : ''}">
      <div class="dir-head">
        <input type="checkbox" data-change="dir" data-id="${esc(d.key)}" ${checked ? 'checked' : ''} aria-label="选择目录">
        <div class="dir-main">
          <div class="dir-path">${esc(d.key || '（未记录工作目录）')}</div>
          <div class="dir-tags">${tags}</div>
        </div>
      </div>
      ${d.thread_count
        ? `<details class="dir-details"><summary>展开 ${d.thread_count} 个会话</summary><div class="dir-threads">${threadRows}</div></details>`
        : '<div class="dir-empty muted">该目录暂无现存会话（仅项目路径记录）</div>'}
    </div>`;
  }).join('');
}

function directoriesPanelInner() {
  const n = state.selectedDirs.size;
  return `
    <p class="panel-intro muted">按会话的工作目录（cwd）汇总本地记录。即使项目已从 ChatGPT 桌面端消失，只要本地还有会话或项目根路径，就会列在这里；勾选目录可以一次删除该目录下的全部会话及关联记录。</p>
    <div class="toolbar">
      <input class="input search" id="dir-search" type="search" placeholder="搜索目录或项目名…" value="${esc(state.dirQuery)}">
      <select class="select" id="dir-sort">
        <option value="count" ${state.dirSort === 'count' ? 'selected' : ''}>按会话数</option>
        <option value="size" ${state.dirSort === 'size' ? 'selected' : ''}>按体积</option>
        <option value="path" ${state.dirSort === 'path' ? 'selected' : ''}>按路径</option>
      </select>
      <span class="spacer"></span>
      <button class="btn btn-ghost" type="button" data-action="select-all-dirs">全选当前</button>
      <button class="btn btn-ghost" type="button" data-action="clear-dirs" ${n ? '' : 'disabled'}>清除选择</button>
      <button class="btn btn-danger" type="button" data-action="preview-dirs" ${n ? '' : 'disabled'}>预览删除目录 <span class="badge">${n}</span></button>
    </div>
    <div class="bulk-bar" id="dirs-summary">${dirsSummaryInner()}</div>
    <div id="dirs-list" class="dir-list">${dirsListInner()}</div>
  `;
}

function refreshDirsView() {
  const summary = $('#dirs-summary');
  if (summary) summary.innerHTML = dirsSummaryInner();
  const list = $('#dirs-list');
  if (list) list.innerHTML = dirsListInner();
}

// ---------------------------------------------------------------------------
// Projects
// ---------------------------------------------------------------------------
function projectsPanelInner() {
  const projects = state.snapshot.projects;
  if (!projects.length) {
    return `<div class="empty"><div class="big">没有项目记录</div><div>state_5.projects 为空。</div></div>`;
  }
  const n = state.selectedProjects.size;
  const rows = projects.map((p) => {
    const checked = state.selectedProjects.has(p.id);
    return `<tr class="${checked ? 'selected' : ''}">
      <td class="check"><input type="checkbox" data-change="project" data-id="${esc(p.id)}" ${checked ? 'checked' : ''} aria-label="选择项目"></td>
      <td>
        <div class="title-cell">
          <div class="title">${esc(p.name)}</div>
          <div class="sub">${esc(p.id)}</div>
        </div>
      </td>
      <td>${p.roots && p.roots.length
        ? p.roots.map((r) => `<div class="mono">${esc(r)}</div>`).join('')
        : '<span class="muted">—</span>'}</td>
      <td class="nowrap">${p.thread_count}</td>
      <td class="nowrap">${p.matched_thread_count || 0} <span class="muted">· ${esc(fmtBytes(p.matched_thread_bytes || 0))}</span></td>
      <td>${p.empty ? '<span class="tag archived">空项目</span>' : '<span class="tag ok">有会话</span>'}</td>
      <td class="nowrap">${p.dir_keys && p.dir_keys.length
        ? `<button class="btn btn-sm" type="button" data-action="preview-project-dir" data-id="${esc(p.id)}">删除目录全部记录</button>`
        : '<span class="muted">—</span>'}</td>
    </tr>`;
  }).join('');
  return `
    <div class="toolbar">
      <span class="muted">“项目”是应用内的项目记录；“目录匹配”是按会话 cwd 与项目根目录匹配的会话数。要删掉同一项目目录的全部记录，请用「项目目录」页或每行的「删除目录全部记录」。</span>
      <span class="spacer"></span>
      <button class="btn btn-ghost" type="button" data-action="select-all-projects">全选</button>
      <button class="btn btn-ghost" type="button" data-action="clear-projects" ${n ? '' : 'disabled'}>清除选择</button>
      <button class="btn btn-danger" type="button" data-action="preview-projects" ${n ? '' : 'disabled'}>预览删除项目 <span class="badge">${n}</span></button>
    </div>
    <div class="bulk-bar"><span>已选 <strong>${n}</strong> 个项目</span><span>${projects.filter((p) => p.empty).length} 个空项目</span></div>
    <div class="table-wrap"><table>
      <thead><tr><th class="check"></th><th>项目</th><th>路径</th><th>关联会话</th><th>目录匹配</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
  `;
}

// ---------------------------------------------------------------------------
// Orphans
// ---------------------------------------------------------------------------
function groupSelectedSet(key) {
  return state.selectedGroups.get(key) || new Set();
}

function orphanSelectionSummary() {
  let count = 0;
  let bytes = 0;
  for (const [key, ids] of state.selectedGroups.entries()) {
    const g = (state.snapshot.orphans.groups || []).find((x) => x.key === key);
    if (!g) continue;
    for (const item of g.items || []) {
      if (ids.has(item.id)) {
        count += 1;
        bytes += item.bytes || 0;
      }
    }
  }
  return { count, bytes };
}

function orphansPanelInner() {
  const groups = state.snapshot.orphans.groups || [];
  const sel = orphanSelectionSummary();
  const cards = groups.map((g) => {
    const ids = groupSelectedSet(g.key);
    const allSelected = g.count > 0 && ids.size === g.count;
    const head = `<div class="orphan-head">
      <label>
        <input type="checkbox" data-change="group-all" data-group="${esc(g.key)}" ${allSelected ? 'checked' : ''} ${g.deletable ? '' : 'disabled'}>
        <span>${esc(g.label)}</span>
      </label>
      <span class="meta">${g.count} 项 · ${esc(fmtBytes(g.bytes))}</span>
    </div>`;
    let body = `<p class="orphan-desc">${esc(g.description)}</p>`;
    if (g.deletable && g.items && g.items.length) {
      const scrollable = g.items.length > 30 ? ' scrollable' : '';
      body += `<div class="orphan-items${scrollable}">${g.items.map((it) => {
        const checked = ids.has(it.id);
        const roots = Array.isArray(it.roots) ? it.roots : [];
        const matched = it.matched_thread_count || 0;
        const tags = [];
        if (matched) {
          tags.push(`<span class="tag accent">按路径匹配 ${matched} 个会话 · ${esc(fmtBytes(it.matched_thread_bytes || 0))}</span>`);
        }
        const rootsHtml = roots.length
          ? `<div class="orphan-roots">${roots.map((r) => `<span class="root-path">${esc(r)}</span>`).join('')}</div>`
          : '';
        const detailHtml = it.detail
          ? `<div class="orphan-detail muted">${esc(it.detail)}</div>`
          : '';
        const dirBtn = g.key === 'empty_projects'
          ? `<div class="orphan-item-actions"><button class="btn btn-sm" type="button" data-action="preview-project-dir" data-id="${esc(it.id)}">删除该目录全部记录</button></div>`
          : '';
        return `<div class="orphan-item">
          <input type="checkbox" data-change="group-item" data-group="${esc(g.key)}" data-id="${esc(it.id)}" ${checked ? 'checked' : ''}>
          <div class="orphan-item-body">
            <div class="orphan-item-title">
              <span class="name">${esc(it.label)}</span>
              ${tags.join('')}
              <span class="meta">${esc(fmtBytes(it.bytes))}</span>
            </div>
            ${rootsHtml}${detailHtml}${dirBtn}
          </div>
        </div>`;
      }).join('')}</div>`;
    }
    return `<div class="orphan-card">${head}${body}</div>`;
  }).join('');
  return `
    <div class="toolbar">
      <span class="muted">孤儿 = 不属于任何现存会话的数据。rollout 文件名中的延续段 ID 已归入对应会话，不会误判为孤儿。</span>
      <span class="spacer"></span>
      <button class="btn btn-ghost" type="button" data-action="select-all-orphans">全选可清理项</button>
      <button class="btn btn-ghost" type="button" data-action="clear-orphans" ${sel.count ? '' : 'disabled'}>清除选择</button>
      <button class="btn btn-danger" type="button" data-action="preview-orphans" ${sel.count ? '' : 'disabled'}>预览清理 <span class="badge">${sel.count}</span></button>
    </div>
    <div class="bulk-bar"><span>已选 <strong>${sel.count}</strong> 项 · 约 <strong>${esc(fmtBytes(sel.bytes))}</strong></span><span>${groups.length} 个分类</span></div>
    <div class="orphan-grid">${cards || '<div class="empty">没有发现孤儿残留。</div>'}</div>
  `;
}

// ---------------------------------------------------------------------------
// Panel dispatch
// ---------------------------------------------------------------------------
function renderPanel() {
  const el = $('#panel');
  if (!el || !state.snapshot) return;
  if (state.tab === 'threads') el.innerHTML = threadsPanelInner();
  else if (state.tab === 'directories') el.innerHTML = directoriesPanelInner();
  else if (state.tab === 'projects') el.innerHTML = projectsPanelInner();
  else el.innerHTML = orphansPanelInner();
}

// ---------------------------------------------------------------------------
// Preview flow
// ---------------------------------------------------------------------------
function buildPayload(ctx) {
  const options = { ...state.options };
  if (ctx.kind === 'directories' && ctx.projectIds && ctx.projectIds.length) {
    options.delete_projects = false;
    options.project_ids = ctx.projectIds;
  }
  const payload = { kind: ctx.kind, options };
  if (ctx.kind === 'threads' || ctx.kind === 'projects' || ctx.kind === 'directories') {
    payload.ids = ctx.ids;
  } else if (ctx.kind === 'orphans') {
    payload.groups = ctx.groups;
  }
  return payload;
}

function previewTitle(ctx) {
  if (ctx.kind === 'threads') return `预览删除 · ${ctx.ids.length} 个会话`;
  if (ctx.kind === 'projects') return `预览删除 · ${ctx.ids.length} 个项目`;
  if (ctx.kind === 'directories') return ctx.title || `预览删除 · ${ctx.ids.length} 个项目目录`;
  return '预览清理 · 孤儿残留';
}

async function openPreview(ctx) {
  state.previewContext = ctx;
  state.preview = null;
  state.confirmChecked = false;
  state.confirmText = '';
  state.modal = { type: 'preview' };
  renderModal();
  await refreshPreview();
}

async function refreshPreview() {
  const ctx = state.previewContext;
  if (!ctx) return;
  try {
    const res = await api('/api/preview', buildPayload(ctx));
    state.preview = res;
    if (state.modal && state.modal.type === 'preview') renderModal();
  } catch (err) {
    toast(`生成预览失败：${err.message}`, 'error');
    closeModal();
  }
}

function canConfirm() {
  if (state.deleteBusy || !state.preview) return false;
  const t = state.preview.plan && state.preview.plan.totals;
  if (!t) return false;
  if ((t.rows || 0) + (t.paths || 0) + (t.json_entries || 0) === 0) return false;
  const running = !!(state.preview.app_running && state.preview.app_running.running);
  return !running && state.confirmChecked && state.confirmText === 'DELETE';
}

function updateConfirmState() {
  const btn = $('[data-action="start-delete"]');
  if (btn) btn.disabled = !canConfirm();
}

function planGroupsHtml(plan) {
  const groups = plan.groups || [];
  if (!groups.length) {
    return '<div class="empty"><div>没有可删除的内容（目标可能已经不存在）。</div></div>';
  }
  return groups.map((g) => {
    const items = g.items || [];
    const limit = g.kind === 'files' ? 120 : 200;
    const shown = items.slice(0, limit);
    const rows = shown.map((it) => {
      if (g.kind === 'db') {
        return `<div class="plan-row">
          <span>${esc(it.label)} <span class="muted">(${esc(it.table)})</span></span>
          <span class="n">${it.rows} 行</span>
        </div>`;
      }
      if (g.kind === 'files') {
        return `<div class="plan-row">
          <span><span class="tag">${esc(it.label)}</span> <span class="path">${esc(it.path)}</span></span>
          <span class="n">${it.files} 个文件 · ${esc(fmtBytes(it.bytes))}</span>
        </div>`;
      }
      const detail = g.kind === 'json'
        ? `${it.count} 项${it.bytes ? ` · ${esc(fmtBytes(it.bytes))}` : ''}`
        : `${it.count} 项`;
      return `<div class="plan-row">
        <span>${esc(it.label)} <span class="path">${esc(it.path)}</span></span>
        <span class="n">${detail}</span>
      </div>`;
    }).join('');
    const more = items.length > shown.length
      ? `<div class="plan-row"><span class="muted">还有 ${items.length - shown.length} 项未列出…</span></div>`
      : '';
    const meta = g.kind === 'db'
      ? `${g.rows} 行`
      : g.kind === 'files'
        ? `${g.files} 个文件 · ${fmtBytes(g.bytes)}`
        : `${g.entries} 项`;
    return `<div class="plan-group">
      <h3>${esc(g.label)} · ${esc(meta)}</h3>
      <div class="plan-list">${rows}${more}</div>
    </div>`;
  }).join('');
}

function previewOptionsHtml(ctx) {
  const opt = (key, label, hint) => `<label class="check-row">
    <input type="checkbox" data-change="opt" data-opt="${key}" ${state.options[key] ? 'checked' : ''}>
    <span>${esc(label)}<span class="hint">${esc(hint)}</span></span>
  </label>`;
  const advanced = [
    opt('include_logs', '同时清理 logs_2.sqlite 中该会话的日志', '日志库可能较大，清理更彻底但耗时更长。'),
    opt('include_memories', '同时清理 memories_1.sqlite 中的记忆导出', '仅删除以该 thread_id 存储的 stage1 输出。'),
    opt('include_artifacts', '同时清理 artifact-sessions 中该会话的产物', '删除产物登记以及只被该会话引用的文档与载荷。'),
  ].join('');

  if (ctx.kind === 'orphans') {
    const emptyIds = ctx.groups && Array.isArray(ctx.groups.empty_projects) ? ctx.groups.empty_projects : [];
    if (!emptyIds.length) return '';
    return `<div class="options-box">
      <div class="title">目录清理选项</div>
      <label class="check-row">
        <input type="checkbox" data-change="opt" data-opt="include_directory_threads" ${state.options.include_directory_threads ? 'checked' : ''}>
        <span>同时删除这些空项目根目录下的全部会话<span class="hint">按会话 cwd 与项目根目录匹配；勾选后会彻底删除这些会话的全部本地记录，而不仅仅是项目记录本身。</span></span>
      </label>
      ${advanced}
    </div>`;
  }

  if (ctx.kind === 'directories') {
    const specific = ctx.projectIds && ctx.projectIds.length;
    const projectToggle = specific
      ? '<div class="muted" style="font-size:12px;margin:4px 0 8px">将同时删除指定项目记录（仅该项目本身）。</div>'
      : `<label class="check-row">
          <input type="checkbox" data-change="opt" data-opt="delete_projects" ${state.options.delete_projects ? 'checked' : ''}>
          <span>同时删除根路径全部位于所选目录中的项目记录<span class="hint">只删除所有根路径都被选中的项目；仍有其他根目录的项目记录会保留。</span></span>
        </label>`;
    return `<div class="options-box">
      <div class="title">清理范围选项</div>
      ${projectToggle}
      ${advanced}
    </div>`;
  }

  const cascade = ctx.kind === 'projects'
    ? `<label class="check-row">
        <input type="checkbox" data-change="opt" data-opt="cascade_threads" ${state.options.cascade_threads ? 'checked' : ''}>
        <span>连同项目内的会话一起彻底删除<span class="hint">默认只删项目；勾选后项目内会话及其全部本地记录也会被删除。</span></span>
      </label>`
    : '';
  return `<div class="options-box">
    <div class="title">高级清理选项（默认关闭）</div>
    ${cascade}
    ${advanced}
  </div>`;
}

function previewModalInner() {
  const ctx = state.previewContext;
  if (!ctx) return '';
  if (!state.preview) {
    return modalShell(previewTitle(ctx), `
      <div class="empty"><span class="spinner"></span> 正在生成删除预览…</div>
    `, `<button class="btn btn-ghost" data-action="close-modal">取消</button>`);
  }
  const plan = state.preview.plan;
  const running = !!(state.preview.app_running && state.preview.app_running.running);
  const totals = plan.totals || {};
  const hasWork = (totals.rows || 0) + (totals.paths || 0) + (totals.json_entries || 0) > 0;
  const warnings = (plan.warnings || []).map((w) => `<div class="notice">${esc(w)}</div>`).join('');
  const runningBanner = running
    ? `<div class="notice danger">
        <span>⚠️</span>
        <span>${esc((state.preview.app_running && state.preview.app_running.detail) || 'ChatGPT/Codex 正在运行，请先完全退出应用。')}
        <button class="btn btn-sm" type="button" data-action="refresh-preview">重新检测</button></span>
      </div>`
    : '';
  const summary = `<div class="summary-strip">
    ${ctx.kind === 'directories' ? `<span>会话：<strong>${(plan.affected_thread_ids || []).length}</strong> 个</span>` : ''}
    <span>数据库：<strong>${totals.rows || 0}</strong> 行</span>
    <span>文件：<strong>${totals.files || 0}</strong> 个 / <strong>${totals.paths || 0}</strong> 个路径</span>
    <span>释放空间：<strong>${esc(fmtBytes(totals.bytes || 0))}</strong></span>
    <span>索引更新：<strong>${totals.json_entries || 0}</strong> 项</span>
  </div>`;
  const confirmBox = hasWork ? `
    <div class="confirm-box">
      <div class="title">此操作不可恢复，且不会创建备份</div>
      <label class="check-row">
        <input type="checkbox" data-change="confirm-check" ${state.confirmChecked ? 'checked' : ''} ${running ? 'disabled' : ''}>
        <span>我已确认上述删除内容，知晓删除后无法恢复。</span>
      </label>
      <div class="confirm-row">
        <span>输入 <strong>DELETE</strong> 以确认：</span>
        <input class="input" id="confirm-input" type="text" placeholder="DELETE" value="${esc(state.confirmText)}" autocomplete="off" ${running ? 'disabled' : ''}>
      </div>
    </div>` : '';
  const deleteBtn = `<button class="btn btn-danger" type="button" data-action="start-delete" ${canConfirm() ? '' : 'disabled'}>
    ${state.deleteBusy ? '<span class="spinner"></span> 正在删除…' : '彻底删除'}
  </button>`;
  return modalShell(previewTitle(ctx), `
    ${runningBanner}
    ${summary}
    ${warnings}
    ${planGroupsHtml(plan)}
    ${previewOptionsHtml(ctx)}
    ${confirmBox}
  `, `<button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>${hasWork ? deleteBtn : ''}`);
}

// ---------------------------------------------------------------------------
// Thread detail / result modals
// ---------------------------------------------------------------------------
function detailModalInner() {
  const id = state.modal.id;
  const t = state.snapshot && state.snapshot.threads.find((x) => x.id === id);
  if (!t) return modalShell('会话详情', '<div class="empty">会话已不存在。</div>', '<button class="btn" data-action="close-modal">关闭</button>');
  const b = t.breakdown;
  const files = (t.session_files || []).map((f) =>
    `<div class="plan-row"><span class="path">${esc(f.path)}</span><span class="n">${esc(fmtBytes(f.bytes))}</span></div>`
  ).join('') || '<div class="plan-row"><span class="muted">无 rollout 文件</span></div>';
  const body = `
    <dl class="detail-grid">
      <dt>标题</dt><dd>${esc(t.title)}</dd>
      <dt>会话 ID</dt><dd class="mono">${esc(t.id)}</dd>
      <dt>项目</dt><dd>${t.project_name ? esc(t.project_name) : '<span class="muted">未归类</span>'}</dd>
      <dt>状态</dt><dd>${t.archived ? '<span class="tag archived">已归档</span>' : '<span class="tag ok">正常</span>'}${t.rollout_exists === false ? '<span class="tag danger">缺失 rollout 文件</span>' : ''}</dd>
      <dt>创建时间</dt><dd>${esc(fmtTime(t.created_at_ms))}</dd>
      <dt>更新时间</dt><dd>${esc(fmtTime(t.updated_at_ms))}</dd>
      <dt>模型 / 来源</dt><dd>${esc(t.model || '—')} · ${esc(t.source || '—')}</dd>
      <dt>工作目录</dt><dd class="mono">${esc(t.cwd || '—')}</dd>
      <dt>本地计算大小</dt><dd><strong>${esc(fmtBytes(b.total_bytes))}</strong>${t.reported_bytes != null ? `（应用报告 ${esc(fmtBytes(t.reported_bytes))}）` : ''}</dd>
    </dl>
    <div class="detail-section">
      <h3>体积构成</h3>
      <div class="plan-list">
        <div class="plan-row"><span>历史内容（${b.history_rows} 行，${b.history_turns} turns）</span><span class="n">${esc(fmtBytes(b.history_bytes))}</span></div>
        <div class="plan-row"><span>rollout 文件（${b.session_file_count} 个）</span><span class="n">${esc(fmtBytes(b.session_bytes))}</span></div>
        <div class="plan-row"><span>计划文件（${b.plan_files} 个）</span><span class="n">${esc(fmtBytes(b.plan_bytes))}</span></div>
        <div class="plan-row"><span>附件（${b.attachment_files} 个文件）</span><span class="n">${esc(fmtBytes(b.attachment_bytes))}</span></div>
        <div class="plan-row"><span>应用日志（${b.logs_rows} 行）</span><span class="n">${esc(fmtBytes(b.logs_bytes))}</span></div>
        <div class="plan-row"><span>记忆导出（${b.memories_rows} 行）</span><span class="n">${esc(fmtBytes(b.memories_bytes))}</span></div>
        <div class="plan-row"><span>产物文件（${b.artifact_count} 个）</span><span class="n">${esc(fmtBytes(b.artifact_bytes))}</span></div>
        <div class="plan-row"><span>turn 元数据 / goals / queue 行数</span><span class="n">${b.turn_rows} / ${b.goals_rows} / ${b.queue_rows}</span></div>
      </div>
    </div>
    ${(t.segments && t.segments.length) ? `<div class="detail-section">
      <h3>延续段 ID（${t.segments.length}）</h3>
      <div class="plan-list">${t.segments.map((s) => `<div class="plan-row"><span class="path">${esc(s)}</span></div>`).join('')}</div>
    </div>` : ''}
    <div class="detail-section">
      <h3>rollout 文件（${t.session_files.length}）</h3>
      <div class="plan-list">${files}</div>
    </div>
  `;
  return modalShell(`会话详情`, body, `
    <button class="btn btn-ghost" type="button" data-action="close-modal">关闭</button>
    <button class="btn btn-danger" type="button" data-action="delete-single" data-id="${esc(t.id)}">仅删除此会话</button>
  `);
}

function resultModalInner() {
  const r = state.modal.result || {};
  const ok = r.ok !== false;
  const errors = r.errors || [];
  let verification = '';
  if (r.verification) {
    const v = r.verification;
    verification = v.clean
      ? `<div class="notice ok">已确认：${v.checked_threads} 个目标会话在本地索引、历史库与文件中已无残留。</div>`
      : `<div class="notice danger">仍有残留引用：${esc((v.remaining_threads || []).join(', '))} ${esc((v.remaining_refs || []).map((x) => `${x.thread_id}:${x.kind}`).join(', '))}</div>`;
  }
  const body = `
    <div class="summary-strip">
      <span>数据库删除：<strong>${r.rows_deleted || 0}</strong> 行</span>
      <span>文件删除：<strong>${r.files_deleted || 0}</strong> 个</span>
      <span>释放空间：<strong>${esc(fmtBytes(r.bytes_freed || 0))}</strong></span>
      <span>索引条目：<strong>${r.json_entries_removed || 0}</strong> 项</span>
    </div>
    ${verification}
    ${errors.length ? `<div class="detail-section"><h3>错误</h3><ul class="error-list">${errors.map((e) => `<li>${esc(e.message || JSON.stringify(e))}</li>`).join('')}</ul></div>` : ''}
    <p class="muted">${ok ? '删除已完成。' : '删除过程中出现错误，请查看上方信息。'}</p>
  `;
  return modalShell(
    ok ? '<span class="result-ok">删除完成</span>' : '<span class="result-bad">删除未完成</span>',
    body,
    `<button class="btn btn-primary" type="button" data-action="result-done">完成</button>`
  );
}

function modalShell(title, body, footer) {
  return `<div class="modal-backdrop" data-action="backdrop-close">
    <div class="modal" role="dialog" aria-modal="true">
      <div class="modal-head">
        <h2>${title}</h2>
        <button class="btn btn-sm btn-ghost" type="button" data-action="close-modal" aria-label="关闭">✕</button>
      </div>
      <div class="modal-body">${body}</div>
      <div class="modal-foot">${footer || ''}</div>
    </div>
  </div>`;
}

function renderModal() {
  const root = $('#modal-root');
  if (!root) return;
  if (!state.modal) {
    root.innerHTML = '';
    return;
  }
  if (state.modal.type === 'preview') root.innerHTML = previewModalInner();
  else if (state.modal.type === 'detail') root.innerHTML = detailModalInner();
  else if (state.modal.type === 'result') root.innerHTML = resultModalInner();
  else root.innerHTML = '';
}

function closeModal() {
  state.modal = null;
  state.preview = null;
  state.previewContext = null;
  state.confirmChecked = false;
  state.confirmText = '';
  renderModal();
}

async function startDelete() {
  if (!canConfirm()) return;
  state.deleteBusy = true;
  renderModal();
  const ctx = state.previewContext;
  try {
    const payload = { ...buildPayload(ctx), confirm: 'DELETE' };
    const result = await api('/api/delete', payload);
    state.deleteBusy = false;
    state.modal = { type: 'result', result };
    state.selectedThreads = new Set();
    state.selectedDirs = new Set();
    state.selectedProjects = new Set();
    state.selectedGroups = new Map();
    renderModal();
    loadAll(true);
  } catch (err) {
    state.deleteBusy = false;
    if (err.status === 409 && err.data && err.data.error === 'app_running') {
      toast(err.message, 'error');
      await refreshPreview();
      return;
    }
    const result = err.data && typeof err.data === 'object'
      ? err.data
      : { ok: false, errors: [{ message: err.message }] };
    state.modal = { type: 'result', result: { ...result, ok: false } };
    renderModal();
  }
}

// ---------------------------------------------------------------------------
// Events
// ---------------------------------------------------------------------------
function openThreadPreview(ids) {
  if (!ids.length) return;
  openPreview({ kind: 'threads', ids, title: `删除 ${ids.length} 个会话` });
}

function openProjectPreview(ids) {
  if (!ids.length) return;
  openPreview({ kind: 'projects', ids, title: `删除 ${ids.length} 个项目` });
}

function openOrphanPreview() {
  const groups = {};
  for (const [key, ids] of state.selectedGroups.entries()) {
    if (ids.size) groups[key] = [...ids];
  }
  if (!Object.keys(groups).length) return;
  openPreview({ kind: 'orphans', groups, title: '清理孤儿残留' });
}

function openDirsPreview() {
  const ids = [...state.selectedDirs];
  if (!ids.length) return;
  openPreview({
    kind: 'directories',
    ids,
    title: `预览删除 · ${ids.length} 个项目目录`,
  });
}

function openProjectDirPreview(projectId) {
  const projects = (state.snapshot && state.snapshot.projects) || [];
  const project = projects.find((p) => p.id === projectId);
  if (!project) return;
  const dirs = project.dir_keys || [];
  if (!dirs.length) {
    toast('该项目没有记录任何根目录，无法按目录删除。', 'error');
    return;
  }
  openPreview({
    kind: 'directories',
    ids: dirs,
    projectIds: [project.id],
    title: `预览删除 · 项目「${project.name}」全部目录记录`,
  });
}

document.addEventListener('click', async (ev) => {
  const el = ev.target.closest('[data-action]');
  if (!el) return;
  const action = el.dataset.action;

  if (action === 'backdrop-close') {
    if (ev.target === el) closeModal();
    return;
  }
  if (action === 'close-modal') {
    closeModal();
    return;
  }
  if (action === 'refresh') {
    await loadAll(true);
    return;
  }
  if (action === 'toggle-order') {
    state.order = state.order === 'desc' ? 'asc' : 'desc';
    renderPanel();
    return;
  }
  if (action === 'select-all-visible') {
    for (const t of filteredThreads()) state.selectedThreads.add(t.id);
    renderPanel();
    return;
  }
  if (action === 'clear-threads') {
    state.selectedThreads = new Set();
    renderPanel();
    return;
  }
  if (action === 'preview-threads') {
    openThreadPreview([...state.selectedThreads]);
    return;
  }
  if (action === 'detail-thread') {
    state.modal = { type: 'detail', id: el.dataset.id };
    renderModal();
    return;
  }
  if (action === 'delete-single') {
    const id = el.dataset.id;
    state.modal = null;
    openThreadPreview([id]);
    return;
  }
  if (action === 'select-all-dirs') {
    for (const d of filteredDirectories()) state.selectedDirs.add(d.key);
    renderPanel();
    return;
  }
  if (action === 'clear-dirs') {
    state.selectedDirs = new Set();
    renderPanel();
    return;
  }
  if (action === 'preview-dirs') {
    openDirsPreview();
    return;
  }
  if (action === 'preview-project-dir') {
    openProjectDirPreview(el.dataset.id);
    return;
  }
  if (action === 'select-all-projects') {
    for (const p of state.snapshot.projects) state.selectedProjects.add(p.id);
    renderPanel();
    return;
  }
  if (action === 'clear-projects') {
    state.selectedProjects = new Set();
    renderPanel();
    return;
  }
  if (action === 'preview-projects') {
    openProjectPreview([...state.selectedProjects]);
    return;
  }
  if (action === 'select-group-all') {
    const g = (state.snapshot.orphans.groups || []).find((x) => x.key === el.dataset.group);
    if (g && g.deletable) {
      state.selectedGroups.set(g.key, new Set((g.items || []).map((it) => it.id)));
      renderPanel();
    }
    return;
  }
  if (action === 'select-all-orphans') {
    for (const g of state.snapshot.orphans.groups || []) {
      if (g.deletable && g.count > 0) {
        state.selectedGroups.set(g.key, new Set((g.items || []).map((it) => it.id)));
      }
    }
    renderPanel();
    return;
  }
  if (action === 'clear-orphans') {
    state.selectedGroups = new Map();
    renderPanel();
    return;
  }
  if (action === 'preview-orphans') {
    openOrphanPreview();
    return;
  }
  if (action === 'refresh-preview') {
    await loadAll(true);
    await refreshPreview();
    return;
  }
  if (action === 'start-delete') {
    await startDelete();
    return;
  }
  if (action === 'result-done') {
    closeModal();
    await loadAll(true);
    return;
  }
});

document.addEventListener('change', async (ev) => {
  const el = ev.target;
  if (el.id === 'thread-filter') {
    state.filter = el.value;
    refreshThreadsView();
    return;
  }
  if (el.id === 'thread-sort') {
    state.sort = el.value;
    refreshThreadsView();
    return;
  }
  if (el.id === 'dir-sort') {
    state.dirSort = el.value;
    refreshDirsView();
    return;
  }
  if (el.id === 'confirm-input') {
    state.confirmText = el.value.trim().toUpperCase();
    updateConfirmState();
    return;
  }
  const type = el.dataset && el.dataset.change;
  if (!type) return;

  if (type === 'thread') {
    if (el.checked) state.selectedThreads.add(el.dataset.id);
    else state.selectedThreads.delete(el.dataset.id);
    renderPanel();
    return;
  }
  if (type === 'dir') {
    if (el.checked) state.selectedDirs.add(el.dataset.id);
    else state.selectedDirs.delete(el.dataset.id);
    renderPanel();
    return;
  }
  if (type === 'project') {
    if (el.checked) state.selectedProjects.add(el.dataset.id);
    else state.selectedProjects.delete(el.dataset.id);
    renderPanel();
    return;
  }
  if (type === 'group-all') {
    const key = el.dataset.group;
    const g = (state.snapshot.orphans.groups || []).find((x) => x.key === key);
    if (!g || !g.deletable) return;
    if (el.checked) state.selectedGroups.set(key, new Set((g.items || []).map((it) => it.id)));
    else state.selectedGroups.delete(key);
    renderPanel();
    return;
  }
  if (type === 'group-item') {
    const key = el.dataset.group;
    const id = el.dataset.id;
    let set = state.selectedGroups.get(key);
    if (!set) {
      set = new Set();
      state.selectedGroups.set(key, set);
    }
    if (el.checked) set.add(id);
    else set.delete(id);
    if (!set.size) state.selectedGroups.delete(key);
    renderPanel();
    return;
  }
  if (type === 'opt') {
    const key = el.dataset.opt;
    state.options[key] = el.checked;
    await refreshPreview();
    return;
  }
  if (type === 'confirm-check') {
    state.confirmChecked = el.checked;
    updateConfirmState();
    return;
  }
});

document.addEventListener('input', (ev) => {
  const el = ev.target;
  if (el.id === 'thread-search') {
    state.q = el.value;
    refreshThreadsView();
  } else if (el.id === 'dir-search') {
    state.dirQuery = el.value;
    refreshDirsView();
  } else if (el.id === 'confirm-input') {
    state.confirmText = el.value.trim().toUpperCase();
    updateConfirmState();
  }
});

document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape' && state.modal) closeModal();
});

document.addEventListener('DOMContentLoaded', () => {
  const refreshBtn = $('#refresh-btn');
  if (refreshBtn) refreshBtn.addEventListener('click', () => loadAll(true));
  $$('#tabs .tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.tab = btn.dataset.tab;
      renderTabs();
      renderPanel();
    });
  });
  loadAll(false);
});
