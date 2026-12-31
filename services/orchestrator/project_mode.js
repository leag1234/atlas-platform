// Also on a plain http address of a local network, where browsers leave
// crypto.randomUUID out (secure contexts only) and every chat request failed.
const atlasId = () =>
  typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : "10000000-1000-4000-8000-100000000000".replace(/[018]/g, (c) =>
        (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16));
/* REQ-PROJ-08: canonical scoped state; no host transcript or Svelte stores. */
(() => {
  'use strict';
  if (window.atlasProjectMounted) return;
  window.atlasProjectMounted = true;
  const t = key => window.atlasProjectLocale.text(key);
  const countLabel = (count, singular, plural) => {
    const language = window.atlasProjectLocale.language();
    const key = new Intl.PluralRules(language).select(count) === 'one' ? singular : plural;
    return `${count} ${t(key).toLocaleLowerCase(language)}`;
  };
  const node = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  const uuid = value => /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(value || '');
  const owned = location.pathname === '/project-mode';
  let root, left, center, right, notice, identity = '', scope, lifecycle, polling, generation = 0;
  let memberships = [], projects = [], conversations = [], files = [], folders = [], selected = new Set(), turns = [], events = new Map(), session = null, action = 'chat', sending = false;
  let transcript, activity, composer, input, send, stop, uploads, sessionLabel, projectInfo, unsent;
  let projectTab = 'mine', projectSearch = '', projectSort = 'recent';
  let supervised = false, supervision = null, supervisionTimer;
  let archivedConversations = [], showArchived = false, conversationSearch = '', searchResults = null, searchTimer, searchSequence = 0;
  let booting = false;
  // The organization of the chat sidebar (project list, "Move to project"). Unlike `scope`, the project view's
  // selection, it survives closing the view; `projectsOrg` names the organization `projects` was read for.
  let homeOrg = '', projectsOrg = '';
  // The project the Scheduled tasks page was opened from: its new-task dialog preselects it.
  let taskOrigin = null, zoneLists = 0;
  const hostOrg = () => scope?.org || homeOrg;
  let replayAfter = 0, configuring = false, uploading = false;
  const liveRequests = new Set();
  const selections = () => new URLSearchParams(location.search);
  const base = () => {
    if (!scope || !uuid(scope.org) || !uuid(scope.project)) throw new Error(t('selectionError'));
    return `/api/atlas/orgs/${scope.org}/projects/${scope.project}`;
  };
  const storageKey = () => `atlas-project:${identity}`;
  const say = message => { if (notice) notice.textContent = message; };
  function errorNotice(target, error, key = 'failure') {
    const message = [401,403,404].includes(error.status) ? 'accessFailure' : [402,413,429].includes(error.status) ? 'limitFailure' : error.status >= 500 ? 'serviceFailure' : key;
    target.replaceChildren(node('span', t(message)));
    // The service says which limit, and until when: its own sentence, after ours.
    if (message === 'limitFailure' && error.said) target.append(node('span', ' ' + error.said));
  }
  function failure(error) {
    if (error.name === 'AbortError') return;
    // A failure raised from an open dialog is shown in that dialog: the page notice is behind it.
    const dialog = [...document.querySelectorAll('dialog.atlas-project-dialog[open]')].pop();
    if (dialog) {
      let target = dialog.querySelector('.atlas-project-dialog-error');
      if (!target) { target = node('p', null, 'atlas-project-dialog-error'); target.setAttribute('role', 'alert'); dialog.append(target); }
      errorNotice(target, error);
      dialog.querySelectorAll('button[type=submit]').forEach(control => { control.disabled = false; });
      return;
    }
    if (notice) errorNotice(notice, error);
  }
  // Confirmations use an Atlas dialog like the rest of the interface, never the browser's own prompt.
  function confirmDialog(message, detail, actionKey) {
    return new Promise(resolve => {
      const dialog = node('dialog', null, 'atlas-project-dialog atlas-project-confirm');
      const actions = node('div', null, 'atlas-project-dialog-actions');
      let answer = false;
      const accept = node('button', t(actionKey)); accept.type = 'button'; accept.dataset.confirm = '';
      accept.addEventListener('click', () => { answer = true; dialog.close(); });
      const cancel = node('button', t('cancel')); cancel.type = 'button'; cancel.addEventListener('click', () => dialog.close());
      actions.append(accept, cancel);
      dialog.append(node('h2', message)); if (detail) dialog.append(node('p', detail)); dialog.append(actions);
      dialog.addEventListener('close', () => { dialog.remove(); resolve(answer); }, {once:true});
      document.body.append(dialog); dialog.showModal(); cancel.focus();
    });
  }
  function locator(value) {
    if (!value) return t('unknown');
    if (value.kind === 'text') return `${t('text')}, ${t('characters')} ${value.start}–${value.end}`;
    if (value.kind === 'page') return `${t('page')} ${value.page}`;
    if (value.kind === 'paragraph') return `${t('paragraph')} ${value.paragraph}`;
    if (value.kind === 'sheet_range') return `${t('sheet')} ${value.sheet}, ${value.range}`;
    if (value.kind === 'table_cell') return `${t('table')} ${value.table}, ${t('row')} ${value.row}, ${t('column')} ${value.column}`;
    return t('unknown');
  }
  // A failure is shown in the project view, or in the open Atlas dialog when the action came from the chat
  // sidebar (renaming a project there while a chat is open has no project view to report into).
  const guarded = fn => async event => { try { await fn(event); } catch (error) { if (error.name !== 'AbortError' && (root?.isConnected || document.querySelector('dialog.atlas-project-dialog[open]'))) failure(error); } };
  function checkScope(current) { if (current !== generation) throw new DOMException('Scope changed', 'AbortError'); }
  function button(key, fn, cls) { const b = node('button', t(key), cls); b.type = 'button'; b.addEventListener('click', guarded(fn)); return b; }
  function field(key, control) { const label = node('label', t(key)); label.append(control); control.setAttribute('aria-label', t(key)); return label; }
  // `kept` is the stop signal of a message being sent: its requests belong to the message, not to the
  // view, so leaving the view neither aborts them nor discards their answers.
  async function request(path, { kept, ...options } = {}) {
    const headers = new Headers(options.headers);
    if (options.method && options.method !== 'GET') headers.set('Idempotency-Key', atlasId());
    if (options.body && !(options.body instanceof FormData)) { headers.set('Content-Type', 'application/json'); options.body = JSON.stringify(options.body); }
    const current = generation, owner = kept || lifecycle?.signal;
    const response = await fetch(path, { credentials: 'same-origin', signal: owner ? AbortSignal.any([owner, AbortSignal.timeout(30000)]) : AbortSignal.timeout(30000), ...options, headers });
    if (!kept && current !== generation) throw new DOMException('Scope changed', 'AbortError');
    if (!response.ok) {
      const error = await response.json().catch(() => ({})); if (!kept) checkScope(current);
      const detail = `${t('failure')} (${response.status}): ${error.message || error.error || response.statusText}`;
      if (response.status === 401) { sessionStorage.removeItem(storageKey()); cleanup(); root?.remove(); }
      const said = error.message || error.error?.message;
      throw Object.assign(new Error(detail), { status: response.status, said: /\s/.test(said || '') ? said : '' });
    }
    return response;
  }
  async function jsonResponse(response, current) { const value = await response.json(); checkScope(current); return value; }
  const api = async (path, method = 'GET', body, kept) => { const current = generation, response = await request(path, { method, body, kept }); return kept ? response.json() : jsonResponse(response, current); };
  async function list(path, kept) {
    const current = generation, items = []; let cursor = null;
    do { const result = await api(path + (cursor ? (path.includes('?') ? '&' : '?') + 'cursor=' + encodeURIComponent(cursor) : ''), 'GET', undefined, kept); if (!kept) checkScope(current); items.push(...result.items); cursor = result.next_cursor; } while (cursor);
    return items;
  }
  function saveRoute() {
    const url = new URL(location.href);
    for (const key of ['org', 'project', 'conversation', 'session', 'tasks', 'supervisor']) scope?.[key] ? url.searchParams.set(key, scope[key]) : url.searchParams.delete(key);
    history.replaceState(null, '', url);
    if (identity && scope) sessionStorage.setItem(storageKey(), JSON.stringify(scope));
  }
  function cleanup() {
    generation++; sideResize?.disconnect(); hostResize?.disconnect(); observedHost = null; lifecycle?.abort(); clearTimeout(polling); clearTimeout(searchTimer);
    window.atlasSideView?.close(); document.body.classList.remove('atlas-project-open');
    document.querySelector('[data-atlas-project-host-main]')?.removeAttribute('inert');
    projectSummaries.clear(); openedApps.clear(); events.clear(); liveRequests.clear(); replayAfter = 0; configuring = uploading = false; turns = []; selected.clear(); session = null; sending = false; pendingTurn = null; panelData = undefined;
  }
  function picker(key, values, selectedID, change) {
    const select = node('select'); select.append(new Option('—', ''));
    values.forEach(value => { const option = new Option(value.name || value.title || value.org_id, value.id || value.org_id); option.title = value.id || value.org_id; select.append(option); });
    select.value = selectedID || ''; select.addEventListener('change', guarded(() => change(select.value)));
    return field(key, select);
  }
  async function nameDialog(key, submit, initial = '', maxLength = 120) {
    const dialog = node('dialog', null, 'atlas-project-dialog'), form = node('form'), name = node('input');
    name.required = true; name.maxLength = maxLength; name.value = initial;
    const create = node('button', t(key.startsWith('rename') ? 'save' : 'create')); create.type = 'submit';
    form.append(node('h2', t(key)), field('name', name), create, button('cancel', () => dialog.close())); dialog.append(form); (root?.isConnected ? root : document.body).append(dialog);
    dialog.addEventListener('close', () => dialog.remove(), { once: true });
    form.addEventListener('submit', guarded(async event => { event.preventDefault(); create.disabled = true; try { await submit(name.value.trim()); dialog.close(); } finally { create.disabled = false; } }));
    dialog.showModal(); name.focus();
  }
  function ordinary() {
    const url = new URL(location.href); url.searchParams.delete('atlas_projects'); history.replaceState(null,'',url);
    cleanup(); scope = null; sessionStorage.removeItem(storageKey()); saveRoute(); root?.remove();
    if (owned) location.href = '/';
  }
  async function createProject() {
    if (!root?.isConnected) await mount();
    return nameDialog('newProject', async name => {
      try {
        const project = await api(`/api/atlas/orgs/${scope.org}/projects`, 'POST', { name, instructions: '', default_action: 'chat' });
        await choose({ org: scope.org, project: project.id });
      } catch (error) {
        if (error.status !== 429) throw error;
        const advice = node('p', t('quotaProjectAdvice'));
        const grid = button('viewProjects', () => choose({org:scope.org}));
        root.append(advice, grid);
      }
    });
  }
  function navigation() {
    left.replaceChildren();
    if (owned) {
      const logo = node('img'); logo.src = '/static/atlas/brand/svg/atlas-logotype.svg'; logo.alt = 'Atlas'; logo.className = 'atlas-project-logo';
      left.append(logo, button('ordinary', ordinary));
      const row = node('div', null, 'atlas-project-nav-row');
      row.append(button('projects', () => choose({org:scope.org})), iconButton('newProject', '+', createProject)); left.append(row);
      const scheduled = button('taskHeading', () => { taskOrigin = scope?.project || null; return choose({org:scope.org,tasks:true}); }, 'atlas-project-sidebar-row');
      if (scope?.tasks) scheduled.setAttribute('aria-current', 'page');
      left.append(scheduled);
      if (supervised) { const watching = supervisorEntry('atlas-project-sidebar-row'); if (scope?.supervisor) watching.setAttribute('aria-current', 'page'); left.append(watching); }
    }
    if (owned && memberships.length > 1) left.append(picker('organization', memberships, scope?.org, org => choose({org})));
    if (owned && scope?.org) {
      const projectList = node('section', null, 'atlas-project-sidebar-projects');
      projectList.append(node('h2', t('projects')));
      const recent = [...projects].sort((a, b) => (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0)).slice(0, 8);
      for (const value of recent) {
        const row = node('button', value.name, 'atlas-project-sidebar-row'); row.type = 'button'; row.dataset.sidebarProject = value.id;
        if (value.id === scope.project) row.setAttribute('aria-current', 'page');
        row.addEventListener('click', guarded(() => choose({org:scope.org,project:value.id})));
        projectList.append(row);
        if (value.id === scope.project && conversations.length) {
          const chats = node('div', null, 'atlas-project-sidebar-conversations');
          for (const conversation of conversations) {
            const chat = node('button', shortTitle(conversation.title), 'atlas-project-sidebar-row'); chat.type = 'button'; chat.dataset.sidebarConversation = conversation.id;
            if (conversation.id === scope.conversation) chat.setAttribute('aria-current', 'page');
            chat.addEventListener('click', guarded(() => choose({org:scope.org,project:value.id,conversation:conversation.id})));
            chats.append(chat);
          }
          projectList.append(chats);
        }
      }
      const all = button('allProjects', () => choose({org:scope.org}), 'atlas-project-sidebar-all');
      projectList.append(all); left.append(projectList);
    }
  }
  function iconButton(key, symbol, fn) {
    const value = button(key, fn); value.textContent = symbol; value.setAttribute('aria-label', t(key)); value.title = t(key); if (key === 'remove') value.dataset.remove = ''; if (key === 'upload') value.dataset.uploadControl = ''; return value;
  }
  function relativeTime(value) {
    const seconds = Math.round((Date.parse(value) - Date.now()) / 1000);
    if (!Number.isFinite(seconds)) return '';
    const unit = Math.abs(seconds) < 3600 ? 'minute' : Math.abs(seconds) < 86400 ? 'hour' : 'day';
    return new Intl.RelativeTimeFormat(window.atlasProjectLocale.language(), {numeric:'auto'}).format(Math.round(seconds / ({minute:60,hour:3600,day:86400}[unit])), unit);
  }
  function projectsPage() {
    root.dataset.view = 'projects'; right.replaceChildren(); center.replaceChildren();
    const header = node('div', null, 'atlas-project-page-heading');
    header.append(node('h1', t('projects')), button('newProject', createProject, 'atlas-project-primary')); center.append(header);
    const toolbar = node('div', null, 'atlas-project-list-toolbar'), tabs = node('div', null, 'atlas-project-tabs'); tabs.setAttribute('role','tablist');
    const available = [['mine','yourProjects'],['shared','sharedProjects'],['archived','archived']];
    if (projects.some(p => p.visibility === 'organization')) available.push(['organization','organization']);
    if (!available.some(([key]) => key === projectTab)) projectTab = 'mine';
    for (const [key,label] of available) {
      const tab = button(label, () => { projectTab = key; projectsPage(); }); tab.setAttribute('role','tab'); tab.setAttribute('aria-selected', String(key === projectTab)); tabs.append(tab);
    }
    const search = node('input'); search.type = 'search'; search.placeholder = t('searchProjects'); search.setAttribute('aria-label',t('searchProjects')); search.value = projectSearch;

    const searchButton = iconButton('searchProjects', '⌕', () => search.focus()); searchButton.className = 'atlas-project-search-button';
    search.addEventListener('input', () => { projectSearch = search.value; renderCards(); });
    const sort = node('select'); sort.setAttribute('aria-label', t('sortProjects')); sort.append(new Option(t('recentActivity'),'recent'), new Option(t('name'),'name')); sort.value = projectSort;
    sort.addEventListener('change', () => { projectSort = sort.value; renderCards(); });
    toolbar.append(tabs, searchButton, search, sort);
    if (!owned && memberships.length > 1) toolbar.append(picker('organization',memberships,scope.org,org => choose({org})));
    center.append(toolbar);
    const grid = node('div', null, 'atlas-project-grid'); grid.setAttribute('role','tabpanel'); center.append(grid);
    function renderCards() {
      grid.replaceChildren();
      const values = projects.filter(p => !p.hidden && (projectTab === 'archived' ? p.state === 'archived' : p.state !== 'archived' && (projectTab === 'organization' ? p.visibility === 'organization' : projectTab === 'shared' ? p.shared_with_me === true : p.shared_with_me !== true && p.visibility !== 'organization')) && (p.name + ' ' + (p.description || '')).toLocaleLowerCase().includes(projectSearch.toLocaleLowerCase()));
      values.sort((a,b) => projectSort === 'name' ? a.name.localeCompare(b.name) : (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0));
      for (const project of values) {
        const card = node('button', null, 'atlas-project-card'); card.type = 'button'; card.dataset.projectCard = project.id;
        const top = node('div', null, 'atlas-project-card-top'), lock = node('span', '', 'atlas-project-lock'); lock.setAttribute('aria-label',t('privateProject')); lock.title = t('privateProject');
        top.append(node('h2', project.name), lock); card.append(top);
        const summary = node('p', (project.description || '').split('\n')[0], 'atlas-project-card-description'); card.append(summary);
        const counts = node('p', '', 'atlas-project-card-counts'); card.append(counts);
        loadProjectSummary(project, summary, counts);
        card.append(node('small', relativeTime(project.updated_at || project.created_at)));
        const menu = node('span', null, 'atlas-project-card-menu');
        if (project.role === 'owner' || !project.role) {
          menu.append(button(project.state === 'archived' ? 'restore' : 'archive', event => { event.stopPropagation(); projectAction(project, project.state === 'archived' ? 'active' : 'archived'); }));
          // The server refuses to delete an archived project (read and chat only): offer it on active projects, after a restore.
          if (project.state !== 'archived') menu.append(button('deleteProject', event => { event.stopPropagation(); deleteProject(project); }));
        }
        card.append(menu); card.addEventListener('click', guarded(() => choose({org:scope.org,project:project.id}))); grid.append(card);
      }
      if (!values.length) { const empty = node('div', null, 'atlas-project-empty'); empty.append(node('h2', t(projectTab === 'shared' ? 'noSharedProjects' : 'noProjects')), node('p', t(projectSearch ? 'noSearchResults' : 'projectIntro'))); grid.append(empty); }
    }
    renderCards();
  }
  const taskPath = value => `/api/atlas/orgs/${scope.org}/projects/${value.project_id}/scheduled-tasks/${value.id}`;
  const taskTemplates = () => [
    {name:t('taskTemplateDigest'),instruction:t('taskTemplateDigestInstruction'),schedule:{frequency:'weekly',weekday:0,time:'08:00'}},
    {name:t('taskTemplateReport'),instruction:t('taskTemplateReportInstruction'),schedule:{frequency:'weekly',weekday:4,time:'09:00'}},
    {name:t('taskTemplateFiles'),instruction:t('taskTemplateFilesInstruction'),schedule:{frequency:'daily',time:'09:00'}}
  ];
  function taskScheduleWords(value) {
    const schedule = value.schedule, weekday = new Intl.DateTimeFormat(window.atlasProjectLocale.language(), {weekday:'long',timeZone:'UTC'}).format(new Date(Date.UTC(2026,0,5+(schedule.weekday || 0))));
    const cadence = schedule.frequency === 'daily' ? t('taskDaily') : schedule.frequency === 'weekly' ? t('taskWeekly').replace('{day}',weekday) : t('taskEvery').replace('{n}',schedule.days);
    return `${cadence} · ${schedule.time}`;
  }
  // A searchable list of the IANA zones this browser knows, defaulting to the browser's own zone.
  function zonePicker(initial) {
    const input = node('input'), datalist = node('datalist'), browser = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const known = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
    const zones = [...new Set([...known, browser, 'UTC'].filter(Boolean))].sort();
    datalist.id = `atlas-task-zones-${++zoneLists}`;
    for (const zone of zones) datalist.append(new Option(zone.replaceAll('_', ' '), zone));
    input.setAttribute('list', datalist.id); input.required = true; input.autocomplete = 'off'; input.spellcheck = false; input.dataset.taskZone = '';
    input.value = initial || browser;
    const check = () => input.setCustomValidity(!known.length || zones.includes(input.value) ? '' : t('taskZoneInvalid'));
    input.addEventListener('input', check); input.addEventListener('change', check); input.addEventListener('focus', () => input.select());
    check();
    return {input, datalist};
  }
  function taskNextText(value) {
    if (!value.enabled || value.proposal) return t(value.proposal ? 'proposed' : 'taskPaused');
    return new Intl.DateTimeFormat(window.atlasProjectLocale.language(),{dateStyle:'medium',timeStyle:'short',timeZone:value.schedule.timezone}).format(new Date(value.next_run));
  }
  function taskResultText(result) {
    const label = t(result.status === 'budget_cap' ? 'taskCapReached' : 'taskResult_' + result.status);
    const at = Date.parse(result.at || '');
    return Number.isNaN(at) ? label : `${label} · ${new Intl.DateTimeFormat(window.atlasProjectLocale.language(),{dateStyle:'medium',timeStyle:'short'}).format(new Date(at))}`;
  }
  // Next run, last result and pause reason of a task card.
  function taskStatusLines(value) {
    const lines = [node('p', `${t('taskNext')}: ${taskNextText(value)}`, 'atlas-project-detail atlas-project-task-next')];
    if (value.last_result) { const line = node('p', `${t('taskLast')}: ${taskResultText(value.last_result)}`, 'atlas-project-detail atlas-project-task-last'); line.dataset.status = value.last_result.status; lines.push(line); }
    if (value.pause_reason) lines.push(node('p', t('taskReason_' + value.pause_reason), 'atlas-project-detail atlas-project-task-reason'));
    return lines;
  }
  function globalTaskDialog(value, template) {
    const dialog=node('dialog',null,'atlas-project-dialog atlas-project-task-dialog'), form=node('form'); dialog.dataset.taskDialog='';
    const project=node('select'), name=node('input'), instruction=node('textarea'), frequency=node('select'), days=node('input'), time=node('input'), picker=zonePicker(value?.schedule.timezone), zone=picker.input, weekday=node('select'), target=node('input'), cap=node('input');
    // Archived projects accept no new task: they are not offered.
    const writable = projects.filter(item => item.role !== 'viewer' && (item.state !== 'archived' || item.id === value?.project_id));
    // No silent default: the project the page was opened from, or an explicit choice.
    const placeholder=new Option(t('taskChooseProjectPlaceholder'),''); placeholder.disabled=true; project.append(placeholder);
    for (const item of writable) project.append(new Option(item.name,item.id)); project.required=true; project.value=value?.project_id || (writable.some(item => item.id === taskOrigin) ? taskOrigin : '');
    project.disabled=Boolean(value); name.required=true;name.maxLength=120;name.value=value?.name || template?.name || '';
    instruction.required=true;instruction.maxLength=8000;instruction.rows=4;instruction.value=value?.instruction || template?.instruction || '';
    for (const key of ['daily','every','weekly']) frequency.append(new Option(t('taskFrequency_'+key),key));frequency.value=value?.schedule.frequency || template?.schedule.frequency || 'daily';
    days.type='number';days.min='1';days.max='365';days.value=value?.schedule.days || template?.schedule.days || 3;
    time.type='time';time.required=true;time.value=value?.schedule.time || template?.schedule.time || '09:00';
    for(let i=0;i<7;i++) weekday.append(new Option(new Intl.DateTimeFormat(window.atlasProjectLocale.language(),{weekday:'long',timeZone:'UTC'}).format(new Date(Date.UTC(2026,0,5+i))),i));weekday.value=value?.schedule.weekday ?? template?.schedule.weekday ?? 0;
    target.maxLength=240;target.value=value?.target_file || '';cap.type='number';cap.min='0.01';cap.max='2';cap.step='0.01';cap.required=true;cap.value=value?.daily_cap_eur ?? .5;
    const daysField=field('taskDays',days), weekdayField=field('taskWeekday',weekday); function cadence(){daysField.hidden=frequency.value!=='every';weekdayField.hidden=frequency.value!=='weekly';} frequency.addEventListener('change',cadence);cadence();
    const submit=node('button',t(value?'save':'create'));submit.type='submit'; const actions=node('div',null,'atlas-project-task-actions');actions.append(submit,button('cancel',()=>dialog.close()));
    form.append(node('h2',t(value?'taskEdit':'taskNew')),field('taskChooseProject',project),field('name',name),field('taskInstruction',instruction),field('taskFrequency',frequency),daysField,weekdayField,field('taskTime',time),field('taskZone',zone),picker.datalist,field('taskTarget',target),field('taskCap',cap),actions);
    form.addEventListener('submit',guarded(async event=>{event.preventDefault();submit.disabled=true;try { const body={name:name.value.trim(),instruction:instruction.value.trim(),schedule:{frequency:frequency.value,days:Number(days.value),weekday:Number(weekday.value),time:time.value,timezone:zone.value,anchor:value?.schedule.anchor || null},target_file:target.value.trim()||null,enabled:value?.enabled ?? true,daily_cap_eur:Number(cap.value),locale:window.atlasProjectLocale.language()}; const path=`/api/atlas/orgs/${scope.org}/projects/${project.value}/scheduled-tasks`; if(value) await request(taskPath(value),{method:'PUT',headers:{'If-Match':`"${value.revision}"`},body});else await api(path,'POST',body); dialog.close(); tasksPage();} finally {submit.disabled=false;}}));
    dialog.append(form);root.append(dialog);dialog.addEventListener('close',()=>dialog.remove(),{once:true});dialog.showModal();(project.value ? name : project).focus();
  }
  async function tasksPage() {
    root.dataset.view='tasks'; right.replaceChildren(); center.replaceChildren();
    const result=await api(`/api/atlas/orgs/${scope.org}/scheduled-tasks?limit=100`), items=result.items;
    const header=node('div',null,'atlas-project-page-heading');header.append(node('h1',t('taskHeading')),button('taskNew',()=>globalTaskDialog(),'atlas-project-primary'));center.append(header);
    const tabs=node('div',null,'atlas-project-tabs');tabs.setAttribute('role','tablist');let tab='yours';
    const toolbar=node('div',null,'atlas-project-list-toolbar'), search=node('input'), project=node('select'), status=node('select'), sort=node('select'); search.type='search';search.placeholder=t('taskSearch');search.setAttribute('aria-label',t('taskSearch')); project.setAttribute('aria-label',t('taskFilterProject'));status.setAttribute('aria-label',t('taskFilterStatus'));sort.setAttribute('aria-label',t('taskSort'));
    project.append(new Option(t('taskAll'),''),...projects.map(item=>new Option(item.name,item.id))); status.append(new Option(t('taskAll'),''),new Option(t('taskActive'),'active'),new Option(t('taskPaused'),'paused'),new Option(t('taskFailing'),'failing'));sort.append(new Option(t('taskSortNext'),'next'),new Option(t('taskSortName'),'name'),new Option(t('taskSortLast'),'last'));
    const grid=node('div',null,'atlas-project-grid atlas-project-task-grid'); const render=()=>{grid.replaceChildren();if(tab==='templates'){for(const template of taskTemplates()){const card=node('article',null,'atlas-project-task-card');card.append(node('h2',template.name),node('p',template.instruction),node('p',taskScheduleWords(template),'atlas-project-detail'),button('taskNew',()=>globalTaskDialog(null,template)));grid.append(card);}return;} let values=items.filter(item=>(item.name+' '+item.instruction+' '+item.project_name).toLocaleLowerCase().includes(search.value.toLocaleLowerCase())&&(!project.value||item.project_id===project.value)&&(!status.value||(status.value==='active'?item.enabled:status.value==='paused'?!item.enabled:['failed','budget_cap'].includes(item.last_result?.status))));values.sort((a,b)=>sort.value==='name'?a.name.localeCompare(b.name):sort.value==='last'?Date.parse(b.last_result?.at||0)-Date.parse(a.last_result?.at||0):Date.parse(a.next_run)-Date.parse(b.next_run));for(const item of values){const card=node('article',null,'atlas-project-task-card');card.dataset.taskId=item.id;const seen=Number(localStorage.getItem(`atlas-task-seen:${item.id}`)||0), fresh=Date.parse(item.last_result?.at||0)>seen;const title=node('button',item.name);title.className='atlas-project-task-title';title.addEventListener('click',guarded(()=>globalTaskDialog(item)));const chip=node('span',item.project_name,'atlas-project-task-project');card.append(title,chip,node('p',item.instruction,'atlas-project-task-excerpt'));const footer=node('p',`${item.enabled?t('taskActive'):t('taskPaused')} · ${taskScheduleWords(item)}`,'atlas-project-detail');if(fresh){const dot=node('span','', 'atlas-project-task-dot');dot.title=t('taskNewOutput');footer.prepend(dot);}card.append(footer,...taskStatusLines(item));const actions=node('div',null,'atlas-project-task-actions');if(item.project_role!=='viewer'){actions.append(button('taskEdit',()=>globalTaskDialog(item)),button(item.enabled?'taskPause':'taskResume',async()=>{await request(taskPath(item),{method:'PUT',headers:{'If-Match':`"${item.revision}"`},body:{...taskInput(item),enabled:!item.enabled}});tasksPage();}),button('taskRun',async()=>{await api(taskPath(item)+'/run','POST',{});tasksPage();}),button('remove',async()=>{if(await confirmDialog(t('taskDelete'),item.title||item.name||null,'remove')){await request(taskPath(item),{method:'DELETE',headers:{'If-Match':`"${item.revision}"`}});tasksPage();}}));}if(item.last_result?.conversation_id)actions.append(button('taskConversation',()=>choose({org:scope.org,project:item.project_id,conversation:item.last_result.conversation_id})));card.append(actions);grid.append(card);}if(!values.length)grid.append(node('p',t('taskEmpty'),'atlas-project-empty'));for(const item of items) localStorage.setItem(`atlas-task-seen:${item.id}`,String(Date.now()));};
    for(const [key,label] of [['yours','taskYours'],['templates','taskTemplates']]){const control=button(label,()=>{tab=key;render();});control.setAttribute('role','tab');control.setAttribute('aria-selected',String(key===tab));tabs.append(control);} search.addEventListener('input',render);project.addEventListener('change',render);status.addEventListener('change',render);sort.addEventListener('change',render);toolbar.append(tabs,search,project,status,sort);center.append(toolbar);if(items.some(item=>!item.enabled&&item.pause_reason==='three_failures'))center.append(node('p',t('taskPausedBanner'),'atlas-project-task-banner'));center.append(grid);render();
  }
  // The permanent supervisor (project_supervision.py): what it follows, what it did and said. It reads the
  // stored state, so this page and its badge ask the server, never a model.
  const supervisionPath = () => `/api/atlas/orgs/${hostOrg() || scope?.org || memberships[0]?.org_id}/supervisor`;
  function supervisorEntry(cls) {
    const entry = button('supervisor', () => openView({org:hostOrg() || scope?.org || memberships[0]?.org_id,supervisor:true}), cls), badge = node('span', null, 'atlas-project-supervisor-badge');
    entry.dataset.supervisor = ''; entry.append(badge); supervisorBadge(badge); return entry;
  }
  function supervisorBadge(badge) {
    const count = supervision?.unread || 0; badge.hidden = !count; badge.textContent = count > 9 ? '9+' : String(count);
    badge.setAttribute('aria-label', `${count} ${t('supervisorUnread')}`);
  }
  function showSupervision(value) {
    const before = JSON.stringify(supervision?.journal.map(entry => entry.id)); supervision = value;
    document.querySelectorAll('.atlas-project-supervisor-badge').forEach(supervisorBadge);
    if (scope?.conversation && transcript?.isConnected && before !== JSON.stringify(value.journal.map(entry => entry.id)) && turns.length) renderTurns();
  }
  async function readSupervision() {
    clearTimeout(supervisionTimer);
    try {
      if (!document.hidden) {
        const response = await fetch(supervisionPath(), {credentials:'same-origin', signal:AbortSignal.timeout(20000)});
        if (response.ok) showSupervision(await response.json()); else if (response.status < 500) return;
      }
    } catch { /* The next reading says it. */ }
    // Switched off, nothing can change until this page switches it on.
    if (!supervision || supervision.on) supervisionTimer = setTimeout(readSupervision, 60000);
  }
  function supervisorSwitch(label, on, project, lead) {
    const row = node('label', null, 'atlas-project-supervisor-switch'), control = node('input'); control.type = 'checkbox'; control.setAttribute('role', 'switch'); control.checked = on; if (lead) row.dataset.lead = '';
    row.append(node('span', label), control);
    control.addEventListener('change', guarded(async () => {
      control.disabled = true;
      try { const language = window.atlasProjectLocale.language(); await supervisorView(await api(supervisionPath(), 'PUT', {enabled:lead || control.checked,...(lead ? {lead:control.checked} : {}),project_id:project,locale:['en','fr','de','es','it'].includes(language) ? language : 'en'})); readSupervision(); }
      catch (error) { control.checked = !control.checked; throw error; } finally { control.disabled = false; }
    }));
    return row;
  }
  async function supervisorPage() {
    root.dataset.view = 'supervisor'; right.replaceChildren();
    const value = await api(supervisionPath()); await supervisorView(value);
    if (value.unread) showSupervision(await api(supervisionPath() + '/read', 'POST', {}));
  }
  async function supervisorView(value) {
    showSupervision(value); center.replaceChildren();
    const heading = node('div', null, 'atlas-project-page-heading'); heading.append(node('h1', t('supervisor'))); center.append(heading, node('p', t('supervisorIntro'), 'atlas-project-supervisor-intro'));
    const page = node('div', null, 'atlas-project-supervisor'), follow = node('section'), state = node('section'), journal = node('section');
    follow.append(node('h2', t('supervisorFollows')), supervisorSwitch(t('supervisorAll'), value.everywhere, null), ...value.projects.flatMap(project => [supervisorSwitch(project.name, project.enabled, project.id), ...(project.enabled && project.lead != null ? [supervisorSwitch(t('supervisorLead'), project.lead, project.id, true)] : [])]));
    const open = entry => { const link = node('button', shortTitle(entry.title), 'atlas-project-supervisor-title'); link.type = 'button'; link.addEventListener('click', guarded(() => choose({org:scope.org,project:entry.project_id,conversation:entry.conversation_id}))); return link; };
    state.append(node('h2', t('supervisorNow')));
    const order = ['waiting','stalled','over_budget','failed','moving','finished'], going = value.activity.map(row => row.awaits_reply ? {...row, situation:'waiting'} : row).sort((a, b) => order.indexOf(a.situation) - order.indexOf(b.situation));
    for (const row of going) {
      const item = node('article', null, 'atlas-project-supervisor-row'); item.dataset.situation = row.situation;
      item.append(open(row), node('span', t('supervisor_' + row.situation), 'atlas-project-supervisor-state'), node('small', [row.project_name, row.steps_total ? `${t('steps')} ${row.steps_done}/${row.steps_total}` : '', relativeTime(row.progress_at)].filter(Boolean).join(' · '))); state.append(item);
    }
    if (!going.length) state.append(node('p', t(value.on ? 'supervisorQuiet' : 'supervisorOff'), 'atlas-project-detail'));
    journal.append(node('h2', t('supervisorJournal')));
    const amount = new Intl.NumberFormat(window.atlasProjectLocale.language(), {style:'currency',currency:'EUR',maximumFractionDigits:4});
    for (const entry of value.journal) {
      const item = node('article', null, 'atlas-project-supervisor-row'); if (!entry.read) item.dataset.unread = '';
      item.append(open(entry), node('p', t('supervisor_' + entry.kind + '_' + (entry.kind === 'answer' ? 'finished' : entry.state))));
      // Error codes are said by the sentence above; the rest is the model's or the person's own words.
      if (entry.detail && (entry.kind === 'answer' || ['question','unfinished','drift','ready','stuck','spent'].includes(entry.state) || ['correct','stage'].includes(entry.kind))) item.append(node('p', entry.kind === 'answer' ? `“${entry.detail}”` : entry.detail, 'atlas-project-supervisor-detail'));
      item.append(node('small', [entry.project_name, relativeTime(entry.at), entry.cost_eur ? amount.format(entry.cost_eur) : ''].filter(Boolean).join(' · '))); journal.append(item);
    }
    if (!value.journal.length) journal.append(node('p', t('supervisorNothing'), 'atlas-project-detail'));
    journal.append(node('small', t('supervisorSpent') + ' ' + amount.format(value.spent_eur) + ' / ' + amount.format(value.day_eur), 'atlas-project-supervisor-spent'));
    // Off, the switches are what there is to do; on, what it says comes first.
    page.append(...(value.on ? [state, journal, follow] : [follow, state, journal])); center.append(page);
  }
  const projectSummaries = new Map();
  async function loadProjectSummary(project, description, counts) {
    const current = generation, path = `/api/atlas/orgs/${scope.org}/projects/${project.id}`;
    try {
      if (!projectSummaries.has(path)) projectSummaries.set(path, Promise.all([api(path + '/instructions'), list(path + '/files'), list(path + '/conversations')]));
      const [instructions, projectFiles, projectConversations] = await projectSummaries.get(path); checkScope(current);
      description.textContent = (project.description || instructions.text || '').trim().split('\n')[0];
      counts.textContent = `${countLabel(projectFiles.length, 'file', 'files')} · ${countLabel(projectConversations.length, 'conversation', 'conversations')}`;
    } catch(error) { projectSummaries.delete(path); if (error.name !== 'AbortError') errorNotice(counts,error); }
  }
  async function renameProject() {
    await nameDialog('renameProject', async name => {
      projectInfo = await jsonResponse(await request(base(), {method:'PATCH', headers:{'If-Match':`"${projectInfo.revision}"`},body:{name}}), generation);
      projects = projects.map(p => p.id === scope.project ? projectInfo : p); projectHeading(); navigation();
    }, projectInfo.name);
  }
  async function projectAction(project, state) {
    if (state === 'archived' && !await confirmDialog(t('confirmArchiveProject'), project.name, 'archive')) return;
    const value = await jsonResponse(await request(`/api/atlas/orgs/${scope.org}/projects/${project.id}`, {method:'PATCH', headers:{'If-Match':`"${project.revision}"`}, body:{state}}), generation);
    projects = projects.map(item => item.id === project.id ? value : item); navigation();
    if (scope.project === project.id && state === 'archived') await choose({org:scope.org}); else projectsPage();
  }
  async function deleteProject(project) {
    if (!await confirmDialog(t('confirmDeleteProject'), project.name, 'deleteProject')) return;
    await request(`/api/atlas/orgs/${scope.org}/projects/${project.id}`, {method:'DELETE', headers:{'If-Match':`"${project.revision}"`}});
    projects = projects.filter(item => item.id !== project.id); projectSummaries.clear();
    await choose({org:scope.org});
  }
  function projectHeading() {
    center.querySelector('.atlas-project-heading')?.remove();
    const heading = node('div', null, 'atlas-project-heading');
    const breadcrumb = button('projects', () => choose({org:scope.org}), 'atlas-project-breadcrumb'); heading.append(breadcrumb);
    if (scope.conversation) {
      heading.append(node('span', ' / '), button('project', () => choose({org:scope.org,project:scope.project}), 'atlas-project-breadcrumb'));
      heading.lastChild.textContent = projectInfo.name;
    } else {
      const title = node('div', null, 'atlas-project-page-heading'); title.append(node('h1',projectInfo.name), iconButton('renameProject','✎',renameProject));
      if (projectInfo.role === 'owner' || !projectInfo.role) title.append(button(projectInfo.state === 'archived' ? 'restore' : 'archive', () => projectAction(projectInfo, projectInfo.state === 'archived' ? 'active' : 'archived')), ...(projectInfo.state === 'archived' ? [] : [button('deleteProject', () => deleteProject(projectInfo))]));
      heading.append(title);
      if (projectInfo.description) heading.append(node('p', projectInfo.description, 'atlas-project-description'));
    }
    center.prepend(heading);
  }
  function shortTitle(value) {
    const text = (value || '').replace(/\s+/g, ' ').trim();
    if (text.length <= 60) return text;
    const prefix = text.slice(0, 60), end = prefix.lastIndexOf(' ');
    return (end > 0 ? prefix.slice(0, end) : '') + '…';
  }
  // A private conversation is listed only to its author, so it names the caller.
  function manageable(conversation) {
    const author = [...conversations, ...archivedConversations].find(item => item.visibility !== 'shared')?.owner_member_id;
    return conversation.visibility !== 'shared' || !author || conversation.owner_member_id === author;
  }
  function conversationQuery(value) { return base() + '/conversations?' + (showArchived ? 'archived=1&' : '') + 'q=' + encodeURIComponent(value); }
  async function refreshConversations() {
    const current = generation;
    const [active, archived] = await Promise.all([list(base() + '/conversations'), showArchived ? list(base() + '/conversations?archived=1') : []]);
    const results = conversationSearch ? await list(conversationQuery(conversationSearch)) : null;
    checkScope(current); conversations = active; archivedConversations = archived; searchResults = results;
    navigation(); renderConversationRows();
  }
  async function changeConversation(conversation, method, body) {
    await request(base() + '/conversations/' + conversation.id, {method, headers:{'If-Match':`"${conversation.revision}"`}, body});
    await refreshConversations();
  }
  function conversationList() {
    const section = node('section', null, 'atlas-project-conversations'), heading = node('div', null, 'atlas-project-conversations-heading');
    const search = node('input'); search.type = 'search'; search.maxLength = 200; search.value = conversationSearch; search.placeholder = t('searchConversations'); search.setAttribute('aria-label', t('searchConversations')); search.dataset.conversationSearch = '';
    search.addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(guarded(async () => {
        const value = search.value.trim(), current = generation, sequence = ++searchSequence;
        const results = value ? await list(conversationQuery(value)) : null;
        if (current !== generation || sequence !== searchSequence) return;
        conversationSearch = value; searchResults = results; renderConversationRows();
      }), 250);
    });
    const toggle = button(showArchived ? 'conversations' : 'archived', async () => { showArchived = !showArchived; conversationSearch = ''; searchResults = null; conversationList(); await refreshConversations(); });
    toggle.setAttribute('aria-pressed', String(showArchived)); toggle.dataset.conversationArchived = '';
    heading.append(node('h2', t(showArchived ? 'archived' : 'conversations')), search, toggle);
    section.append(heading, node('div', null, 'atlas-project-conversation-rows'));
    const previous = center.querySelector('.atlas-project-conversations');
    if (previous) previous.replaceWith(section); else center.append(section);
    renderConversationRows();
  }
  function renderConversationRows() {
    const rows = center?.querySelector('.atlas-project-conversation-rows'); if (!rows) return;
    rows.replaceChildren();
    const source = showArchived ? archivedConversations : conversations;
    const items = searchResults ? searchResults.map(result => ({...source.find(item => item.id === result.id), ...result})) : source;
    for (const conversation of items) {
      const row = node('div', null, 'atlas-project-conversation-row');
      const open = node('button', null, 'atlas-project-conversation'); open.type = 'button'; open.dataset.conversation = conversation.id; open.title = conversation.title;
      open.append(node('span', shortTitle(conversation.title)), node('small', relativeTime(conversation.updated_at || conversation.created_at)));
      open.addEventListener('click', guarded(() => choose({org:scope.org,project:scope.project,conversation:conversation.id}))); row.append(open);
      if (conversation.revision !== undefined && manageable(conversation)) {
        const menu = node('details', null, 'atlas-project-conversation-menu'), summary = node('summary', '⋯'), actions = node('div', null, 'atlas-project-card-menu');
        summary.setAttribute('aria-label', t('conversationActions')); summary.title = t('conversationActions');
        actions.append(
          button('renameConversation', () => nameDialog('renameConversation', name => changeConversation(conversation, 'PATCH', {title:name}), conversation.title, 200)),
          button(conversation.archived ? 'restore' : 'archive', () => changeConversation(conversation, 'PATCH', {archived:!conversation.archived})),
          button('deleteConversation', async () => { if (await confirmDialog(t('confirmDeleteConversation'), conversation.title, 'deleteConversation')) await changeConversation(conversation, 'DELETE'); }));
        menu.append(summary, actions); row.append(menu);
      }
      if (conversation.snippet) row.append(node('p', conversation.snippet, 'atlas-project-detail atlas-project-conversation-snippet'));
      rows.append(row);
    }
    if (!items.length) rows.append(node('p', t(searchResults ? 'noConversationMatch' : 'noConversations')));
  }
  async function choose(value) {
    cleanup(); lifecycle = new AbortController(); const current = generation;
    // The project list stays until the new one arrives: emptying it removed the sidebar list during every load.
    scope = value; conversations = []; files = []; folders = []; archivedConversations = []; showArchived = false; conversationSearch = ''; searchResults = null; center.replaceChildren(loadingState()); right.replaceChildren(); say('');
    for (const key of ['org', 'project', 'conversation', 'session']) if (value[key] && !uuid(value[key])) throw new Error(t('selectionError'));
    if ((value.tasks || value.supervisor) && value.project) throw new Error(t('selectionError'));
    if (value.org && !memberships.some(m => m.org_id === value.org)) throw new Error(t('selectionError'));
    if (value.org) homeOrg = value.org;
    // Everything the page needs is requested at once: these reads do not depend on each other, and in
    // sequence each round trip added its full latency before the first message showed (14 s measured
    // on staging under load). The selection is still checked against the project list before use.
    const early = value.org && value.project ? prefetch(value) : null;
    if (value.org) { projects = await list(`/api/atlas/orgs/${value.org}/projects`); projectsOrg = value.org; }
    if (current !== generation) return;
    if (value.project) {
      if (!projects.some(p => p.id === value.project)) throw new Error(t('selectionError'));
      projectInfo = {...projects.find(p => p.id === value.project), ...await early.info}; action = 'chat';
      conversations = await early.conversations;
      // An archived conversation stays readable; it is only hidden from the default list.
      if (value.conversation && !conversations.some(c => c.id === value.conversation) && !(await list(base() + '/conversations?archived=1')).some(c => c.id === value.conversation)) throw new Error(t('selectionError'));
    }
    if (current !== generation) return;
    saveRoute(); navigation();
    const side = document.getElementById('atlas-side-view'); if (side && sideResize) sideResize.observe(side);
    document.body.classList.add('atlas-project-open');
    hostMain()?.setAttribute('inert', '');
    say('');
    if (value.project) await mountConversation(current, early); else if (value.tasks) await tasksPage(); else if (value.supervisor) await supervisorPage(); else projectsPage();
  }
  // The independent reads of a project page, started together. Each promise also gets a no-op handler so a
  // read that fails while an earlier one is awaited is not reported as unhandled; awaiting it still throws.
  function prefetch(value) {
    const path = `/api/atlas/orgs/${value.org}/projects/${value.project}`;
    const reads = {
      info: api(path), conversations: list(path + '/conversations'), files: list(path + '/files'), folders: list(path + '/folders'),
      turns: value.conversation ? list(path + '/conversations/' + value.conversation + '/turns') : null,
      proposals: value.conversation ? list(path + '/approvals') : null,
      panels: Promise.all([api(path + '/instructions'), list(path + '/memory'), list(path + '/deliverables'), api(path + '/scheduled-tasks?limit=100')])
    };
    for (const read of Object.values(reads)) read?.catch(() => {});
    return reads;
  }
  // Shown at once in the project pane until its content arrives (it stayed empty for seconds).
  function loadingState() {
    const state = node('div', null, 'atlas-project-loading'); state.setAttribute('role', 'status');
    state.append(node('span', null, 'atlas-project-loading-mark'), node('span', t('loading')));
    return state;
  }
  const eligible = (items, places, instructions) => items.filter(f => f.locality !== 'local_only' && f.availability !== 'not_retained' && f.id !== instructions && places.some(folder => folder.id === f.folder_id && folder.model_use === 'allow'));
  const eligibleFiles = () => eligible(files, folders, projectInfo.instructions_file_id);
  async function mountConversation(current, early = null) {
    proposals = null; proposalsAt = 0;
    [files, folders] = await Promise.all(early ? [early.files, early.folders] : [list(base() + '/files'), list(base() + '/folders')]);
    if (current !== generation) return;
    center.replaceChildren(); root.dataset.view = scope.conversation ? 'conversation' : 'project'; projectHeading();
    eligibleFiles().forEach(f => selected.add(f.version_id));
    transcript = node('div', null, 'atlas-project-transcript'); transcript.setAttribute('role', 'log'); transcript.setAttribute('aria-label', t('conversations'));
    activity = node('div'); activity.className = 'atlas-project-activity';
    composer = node('form', null, 'atlas-project-composer');
    input = node('textarea'); input.maxLength = 32000; input.required = true; input.setAttribute('aria-label', t('message'));
    sessionLabel = node('p', '', 'atlas-project-detail');
    uploads = node('input'); uploads.type = 'file'; uploads.multiple = true;
    uploads.addEventListener('change', guarded(() => upload()));
    // Same send control as the chat composer: a round arrow button, named for assistive technology.
    send = node('button'); send.type = 'submit'; send.dataset.send = ''; send.setAttribute('aria-label', t('send')); send.title = t('send');
    const arrow = document.createElementNS('http://www.w3.org/2000/svg','svg'); arrow.setAttribute('viewBox','0 0 24 24'); arrow.setAttribute('fill','none'); arrow.setAttribute('stroke','currentColor'); arrow.setAttribute('stroke-width','2'); arrow.setAttribute('aria-hidden','true');
    const shaft = document.createElementNS('http://www.w3.org/2000/svg','path'); shaft.setAttribute('stroke-linecap','round'); shaft.setAttribute('stroke-linejoin','round'); shaft.setAttribute('d','M12 19V5m0 0-6 6m6-6 6 6');
    arrow.append(shaft); send.append(arrow);
    stop = button('stop', cancel); stop.disabled = true; stop.dataset.stop = '';
    input.placeholder = t('composerPlaceholder');
    // Said above a text given back because the server never accepted it; the person sends it again or discards it.
    unsent = node('p', null, 'atlas-project-unsent'); unsent.dataset.unsent = ''; unsent.setAttribute('role', 'status'); unsent.hidden = true;
    unsent.append(node('span', t('unsentNotice')), button('unsentDiscard', discardUnsent));
    input.addEventListener('input', () => { if (!unsent.hidden && !input.value.trim()) discardUnsent(); });
    const tools = node('div', null, 'atlas-project-composer-tools');
    uploads.setAttribute('aria-label',t('upload')); uploads.hidden = true;
    const mic = iconButton('dictate', '', () => dictate());
    // Same microphone glyph and round control as the chat composer.
    const glyph = document.createElementNS('http://www.w3.org/2000/svg','svg'); glyph.setAttribute('viewBox','0 0 24 24'); glyph.setAttribute('fill','none'); glyph.setAttribute('stroke','currentColor'); glyph.setAttribute('stroke-width','1.6'); glyph.setAttribute('width','18'); glyph.setAttribute('height','18'); glyph.setAttribute('aria-hidden','true');
    const capsule = document.createElementNS('http://www.w3.org/2000/svg','path'); capsule.setAttribute('stroke-linecap','round'); capsule.setAttribute('stroke-linejoin','round');
    capsule.setAttribute('d','M12 18.75a6 6 0 0 0 6-6v-1.5m-6 7.5a6 6 0 0 1-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 0 1-3-3V4.5a3 3 0 1 1 6 0v8.25a3 3 0 0 1-3 3Z');
    glyph.append(capsule); mic.append(glyph);
    mic.dataset.voice = ''; mic.hidden = true;
    tools.append(iconButton('upload','+', () => uploads.click()), uploads, mic, sessionLabel, stop, send);
    composer.append(unsent, input, tools);
    composer.addEventListener('submit', guarded(submit));
    input.addEventListener('keydown', event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); if (!send.disabled) composer.requestSubmit(); } });
    const history = node('div', null, 'atlas-project-history'); history.append(transcript, activity); center.append(history, composer);
    // The side panels load with the conversation, not after its events.
    const sidePanels = panels(early?.panels); sidePanels.catch(() => {});
    if (!scope.conversation) { history.hidden = true; conversationList(); controls(); restoreUnsent(); await sidePanels; return; }
    // A message of this conversation still being sent or answered is shown again, wherever the person was meanwhile.
    const active = [...sends].find(outgoing => outgoing.conversation === scope.conversation); if (active) attach(active);
    // What waits for the person is read with the turns, never after the events of the whole project.
    await Promise.all([loadProposals(early?.proposals), refreshTurns(early?.turns)]); renderEvents(); toEnd();
    restoreUnsent();
    if (scope.session) {
      session = await api(base() + '/work-sessions/' + scope.session);
      if (session.conversation_id !== scope.conversation) throw new Error(t('selectionError'));
      action = 'work';
      selected.clear();
      for (const version of session.base_file_versions) if (files.some(f => f.version_id === version.version_id)) selected.add(version.version_id);
    }
    await setAction();
    await replay(); await restoreSession(); await sidePanels;
    if (current === generation) { input.focus(); schedule(current); loadVoiceConfig(); }
  }
  // The turn being produced: re-renders from the server list must not erase it (the transcript
  // stayed empty for tens of seconds while a turn ran).
  let pendingTurn = null;
  function keepPendingTurn() {
    if (!pendingTurn || !transcript) return;
    const last = turns[turns.length - 1];
    const listed = !!last && last.content_refs.some(ref => ref.kind === 'question' && ref.text === pendingTurn.text) && !last.content_refs.some(ref => ref.kind !== 'question' && ref.text);
    pendingTurn.question.hidden = listed;
    transcript.append(pendingTurn.article);
  }
  // What a turn gives is shown as one card per file, whatever way the file reached the project: the
  // turn's own deliverables (of one file written twice, the last), those its answer links, and the
  // project files its answer links by their own route.
  const over = turn => ['completed','failed','cancelled','stale'].includes(turn.state);
  const answerTexts = turn => turn.content_refs.filter(ref => ref.kind !== 'question' && ref.text).map(ref => ref.text);
  const fileRoute = /\/files\/([0-9a-f-]{36})\/content(?:\?version=([0-9a-f-]{36}))?(?:#atlas-file=([a-z]+))?$/;
  function fileLinked(href) {
    let url; try { url = new URL(href, location.origin); } catch { return null; }
    const match = url.origin === location.origin && url.pathname.startsWith(base() + '/') && (url.pathname + url.search + url.hash).match(fileRoute);
    return match ? {file:match[1], version:match[2] || null, state:match[3] || null} : null;
  }
  const answerLinks = text => [...text.matchAll(/\[([^\[\]]+)\]\(([^)\s]+)\)/g)];
  function cardsOf(turn) {
    const listed = panelData?.deliverables || [], texts = answerTexts(turn), latest = new Map();
    for (const item of listed) if (item.turn_id === turn.request_id || item.request_id === turn.request_id) {
      const key = item.file_id || item.id, held = latest.get(key);
      if (!held || (item.version?.number || 0) >= (held.version?.number || 0)) latest.set(key, item);
    }
    const superseded = listed.filter(item => (item.turn_id === turn.request_id || item.request_id === turn.request_id) && ![...latest.values()].includes(item));
    const cards = listed.filter(item => [...latest.values()].includes(item) || (!superseded.includes(item) && texts.some(text => text.includes(item.download_route))));
    for (const text of texts) for (const [, , href] of answerLinks(text)) {
      const linked = fileLinked(href), file = linked && !linked.state && files.find(f => f.id === linked.file);
      if (!file) continue;
      const version = linked.version || file.version_id;
      if (cards.some(card => card.file_version_id === version)) continue;
      cards.push(listed.find(item => item.file_version_id === version) || {id:file.id, file_id:file.id, file_version_id:version, relative_path:file.relative_path, mime:file.mime, size_bytes:version === file.version_id ? file.size_bytes : null, download_route:`${base()}/files/${file.id}/content?version=${version}`});
    }
    return cards;
  }
  // The overwrites asked in this conversation: of each turn and file, the last one.
  function overwrites() {
    const found = new Map();
    for (const event of [...events.values()].sort((a,b) => a.seq - b.seq)) {
      const value = event.version && event.output?.approval;
      if (!value || value.action_kind !== 'overwrite' || (event.conversation_id && event.conversation_id !== scope.conversation)) continue;
      const file = value.version_refs?.[0]?.file_id || value.paths[0];
      found.set(`${event.request_id} ${file}`, {request:event.request_id, file, value});
    }
    return [...found.values()];
  }
  const fileLink = (name, id) => files.some(file => file.id === id) ? `[${name.replace(/[\[\]]/g, '')}](${base()}/files/${id}/content)` : '`' + name + '`';
  // The changes of project files the store keeps for this person (GET approvals): they wait for days, with no
  // turn behind them. Of each turn and file, the last one; null until they were read once.
  let proposals = null, proposalsAt = 0;
  async function loadProposals(prefetched = null) {
    const current = generation; let listed;
    try { listed = await (prefetched || list(base() + '/approvals')); } catch (error) { if (current !== generation) throw error; proposalsAt = Date.now(); return false; }
    checkScope(current);
    const before = new Map((proposals || []).map(item => [item.id, item.state])), changed = !proposals || listed.some(item => before.get(item.id) !== item.state);
    const written = !!proposals && listed.some(item => item.state === 'allowed' && before.get(item.id) !== 'allowed');
    proposals = listed; proposalsAt = Date.now();
    // What was accepted here, or on another device, is the current version of its file.
    if (written) { files = await list(base() + '/files'); await panels(); }
    return changed;
  }
  const proposalsOf = turn => (proposals || []).filter((item, at, all) => item.request_id === turn.request_id && all.findIndex(other => other.request_id === item.request_id && other.file_id === item.file_id) === at);
  // What happened later in the conversation to a file a turn did not save, or null.
  function laterState(turn, file, name, asked) {
    const later = new Set(turns.slice(turns.indexOf(turn) + 1).map(next => next.request_id));
    const saved = (panelData?.deliverables || []).filter(item => item.file_id === file && later.has(item.turn_id)).sort((a,b) => (b.version?.number || 0) - (a.version?.number || 0))[0];
    if (saved) return t('fileSavedLater').replace('{file}', fileLink(name, file)).replace('{n}', saved.version?.number || '');
    return asked.some(ask => ask.file === file && later.has(ask.request)) || (proposals || []).some(item => item.file_id === file && later.has(item.request_id)) ? t('fileAskedLater').replace('{file}', fileLink(name, file)) : null;
  }
  // A line that says a file was not saved holds until a later turn saves it or proposes it again. A change
  // the store keeps has its own card (proposalCard), which says how it stands now: the line goes.
  function withFileStates(text, turn, asked) {
    const own = proposalsOf(turn);
    return text.split('\n').filter(line => !answerLinks(line).some(([, , href]) => { const linked = fileLinked(href); return linked?.state && own.some(item => item.file_id === linked.file); })).map(line => {
      for (const [, name, href] of answerLinks(line)) {
        const linked = fileLinked(href);
        if (!linked?.state) continue;
        const later = laterState(turn, linked.file, name, asked);
        if (later) return later;
        // Older than what the store lists: it waits no more.
        if (linked.state === 'waiting' && proposals) return cardsOf(turn).some(card => card.file_id === linked.file) ? '' : t('fileExpired').replace('{file}', fileLink(name, linked.file));
      }
      return line;
    }).join('\n');
  }
  // What a finished turn had asked and its answer does not say (the turn was stopped, or failed).
  function unsaidStates(turn, asked, cards) {
    if (!over(turn)) return [];
    const texts = answerTexts(turn), said = new Set([...proposalsOf(turn).map(item => item.file_id), ...texts.flatMap(answerLinks).map(([, , href]) => fileLinked(href)?.file)].filter(Boolean));
    const named = path => turn.state === 'completed' && texts.some(text => text.includes(path.split('/').pop()));
    return asked.filter(ask => ask.request === turn.request_id && !said.has(ask.file) && !named(ask.value.paths[0]) && !cards.some(card => card.file_id === ask.file)).map(({file, value}) => {
      const decision = approvalDecision(value, true);
      return ['allowed','pending','waiting'].includes(decision) ? '' : t(decision === 'denied' ? 'fileDeclined' : 'fileExpired').replace('{file}', fileLink(value.paths[0], file)).replace(/\)\./, `#atlas-file=${decision === 'denied' ? 'declined' : 'expired'}).`);
    }).filter(Boolean);
  }
  function renderTurns() {
    const read = new Set([...transcript.querySelectorAll('details[data-change][open]')].map(shown => shown.dataset.change));
    transcript.replaceChildren();
    const asked = overwrites();
    for (const turn of turns) {
      const questions = turn.content_refs.filter(ref => ref.kind === 'question' && ref.text);
      if (questions.length) {
        const userArticle = node('article', null, 'atlas-project-turn'); userArticle.dataset.turn = turn.id;
        questions.forEach(ref => userArticle.append(prose(ref.text, 'question')));
        if (supervision?.journal.some(entry => entry.turn_id === turn.id && ['relaunch','answer','correct','stage'].includes(entry.kind))) userArticle.append(node('small', t('supervisorSent'), 'atlas-project-supervised'));
        transcript.append(userArticle);
      }
      const article = node('article', null, 'atlas-project-turn'); article.dataset.turn = turn.id;
      const answers = turn.content_refs.filter(ref => ref.kind !== 'question' && ref.text);
      if (answers.length) article.append(node('small', `Atlas · ${t(turn.awaits_reply && turn === turns[turns.length - 1] ? 'awaitsReply' : turn.state)}${proposalsOf(turn).some(item => item.state === 'waiting') ? ` · ${t('proposalAwaits')}` : ''}`));
      // An imported app link repeats the link already written in the answer text: show it once.
      const appTarget = ref => ref.text.match(/\]\((\/api\/atlas\/artifacts\/[0-9a-f]{32}\/versions\/\d+\/open)[#)]/)?.[1];
      const repeated = ref => ref.kind === 'artifact_link' && appTarget(ref) && answers.some(other => other.kind !== 'artifact_link' && other.text.includes(appTarget(ref)));
      const cards = cardsOf(turn);
      for (const text of [...answers.filter(ref => !repeated(ref)).map(ref => ref.text), ...unsaidStates(turn, asked, cards)]) article.append(prose(withFileStates(withoutFileLinks(text, cards), turn, asked), 'answer'));
      const steps = [...events.values()].filter(e => e.version && e.request_id === turn.request_id && (!e.conversation_id || e.conversation_id === scope.conversation));
      if (steps.length) {
        const group = node('details', null, 'atlas-project-disclosure'); group.dataset.steps = turn.request_id;
        group.append(node('summary', `${t('steps')} (${steps.length})`));
        const terminal = over(turn);
        for (const step of steps.sort((a,b) => a.seq - b.seq)) {
          const state = step.status || step.state || 'running';
          group.append(node('p', t(terminal && ['running','ready','awaiting_approval'].includes(state) ? turn.state : state)));
        }
        article.append(group);
      }
      for (const item of cards) article.append(fileCard(item));
      for (const item of proposalsOf(turn)) { const card = proposalCard(item, turn, asked, cards); if (card) article.append(card); }
      if (turn.usage) {
        // Amounts are rounded in the user's locale (a raw float showed 0.018945800000000002).
        // A call the provider never measured was set aside at its highest price: the cost is then
        // a range, never the measured part alone.
        const amount = new Intl.NumberFormat(window.atlasProjectLocale.language(), {minimumFractionDigits:2, maximumFractionDigits:3, useGrouping:false});
        const least = Number(turn.usage.cost_eur) || 0, most = least + (Number(turn.usage.unknown_eur) || 0);
        if (most) article.append(detail('cost', most > least ? amount.format(least) + ' – ' + amount.format(most) : amount.format(least)));
      }
      const lastContext = turn.usage?.context;
      if (lastContext?.layers) {
        const used = node('details', null, 'atlas-project-disclosure'); used.dataset.contextUsed = ''; used.append(node('summary',t('contextUsed')));
        for (const [layer,count] of Object.entries(lastContext.layers)) used.append(detail(layer,count)); article.append(used);
      }
      transcript.append(article);
    }
    for (const task of panelData?.scheduled?.items || []) if (task.proposal && task.conversation_id === scope.conversation) {
      const card=node('section',null,'atlas-project-approval');card.dataset.scheduleProposal=task.id;
      card.append(node('h3',task.name),node('p',task.instruction),node('p',scheduleWords(task)),detail('taskCap',task.daily_cap_eur));
      if(task.target_file) card.append(detail('taskTarget',task.target_file));
      if(panelData.scheduled.can_manage && task.can_confirm !== false) card.append(button('taskConfirm',async () => {await api(base()+'/scheduled-tasks/'+task.id+'/confirm','POST',{});await panels();}));
      transcript.append(card);
    }
    transcript.querySelectorAll('details[data-change]').forEach(shown => { shown.open = read.has(shown.dataset.change); });
    keepPendingTurn();
    openLatestApp();
  }
  function withoutFileLinks(text, shown) {
    // A project file linked by its own route has its card under the answer: a line that only
    // introduces the link goes with it, a sentence keeps the name.
    text = text.split('\n').flatMap(line => {
      const links = answerLinks(line).filter(([, , href]) => { const linked = fileLinked(href); return linked && !linked.state && shown.some(card => card.file_id === linked.file); });
      if (!links.length) return [line];
      const rest = links.reduce((left, [whole]) => left.replace(whole, ''), line).trim();
      return !rest || rest.endsWith(':') ? [] : [links.reduce((left, [whole, name]) => left.replace(whole, name), line)];
    }).join('\n');
    const cards = panelData?.deliverables || [];
    const routes = new Set(cards.flatMap(item => [item.download_route, item.download_route?.replace(/\/download$/, '/preview')]));
    const ids = new Set(cards.map(item => item.id));
    const names = cards.flatMap(item => [item.relative_path, files.find(file => file.version_id === item.file_version_id)?.relative_path, item.filename]).filter(Boolean).map(name => name.split('/').pop().replace(/[*_`]/g,''));
    return text.replace(/\bchunk\s+`?[a-f0-9]{32,64}`?\s*:\s*/gi, '').replace(/^.*(?:mémoire|memory|record|identifiant).*\b[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\b.*$/gim, '').replace(/\[([^\[\]]+)\]\(([^)]+)\)/g, (match, label, href) => {
      try {
        const path = new URL(href,location.origin).pathname, artifact = path.match(/\/deliverables\/([^/]+)\/(?:download|preview)$/);
        return routes.has(path) || (artifact && ids.has(artifact[1])) ? '' : match;
      } catch { return match; }
    }).split('\n').filter(line => {
      const plain = line.replace(/[*_`]/g,'').trim().replace(/^#{1,6}\s+/, '').replace(/^[-•]\s*/, '');
      if (/^\s*(?:[#*_`]+\s*)?(?:La\s+)?(?:validation|vérification|verification)\b.*\b(?:package_readable|requested_content|source_coverage)\b/i.test(line)) return false;
      if (cards.length && names.some(name => plain.startsWith(name) && /^[\s·|:—–-]*(?:\([\d\s]+ (?:octets|bytes)\))?[\s·|:—–-]*$/i.test(plain.slice(name.length)))) return false;
      return !(/^(?:(?:Lien de )?(?:téléchargement|prévisualisation)|(?:Download|Preview)(?: link)?)\s*:\s*[·|—–-]*$/i.test(plain) || (cards.length && /^(?:Fichier produit|File produced)(?:\s*:|\s*$)/i.test(plain)) || (cards.length && /^(?:Fichier|File)(?:\s+(?:DOCX|XLSX|PDF|PPTX))?\s*:\s*[·|—–-]*$/i.test(plain)) || plain === '·');
    }).join('\n').trim();
  }
  let markdownModule;
  function scopedLink(label, href) {
    const link = node('a',label); link.href = projectURL(href);
    if (new URL(link.href).pathname.includes('/sources/')) link.addEventListener('click', guarded(async event => {
      event.preventDefault(); const source = await api(link.href);
      await window.atlasSideView.open({kind:'markdown',content:source.text,title:`${files.find(file => file.id === source.file_id)?.relative_path || t('files')} · ${locator(source.locator)}`,readOnly:true});
    }));
    return link;
  }
  // A conversation moved from the chat keeps the chat's own links (owner report 2026-11-13: its drawings were gone
  // in the project). An app or drawing link opens the side view as in the chat; a download link stays a download.
  // Both are the user's artifact routes, which the server authorises by owner, not by conversation.
  const artifactRoute = /^\/api\/atlas\/artifacts\/([0-9a-f]{32})\/versions\/([1-9][0-9]{0,3})\/(open|download)$/;
  function artifactApp(href, label) {
    let url; try { url = new URL(href, location.origin); } catch { return null; }
    const match = url.pathname.match(artifactRoute);
    if (url.origin !== location.origin || url.username || url.password || url.search || !match) return null;
    const transport = new URLSearchParams(url.hash.slice(1));
    return {route:match[3], path:url.pathname, descriptor:{kind:'app', artifact:match[1], version:Number(match[2]), src:url.pathname, download:url.pathname.replace(/\/open$/, '/download'), title:transport.get('title') || label, slot:transport.get('slot') === 'bottom' ? 'bottom' : 'top'}};
  }
  function answerLink(label, href) {
    const app = artifactApp(href, label);
    if (!app) return scopedLink(label, href);
    const link = node('a', label); link.href = app.path;
    if (app.route === 'download') { link.download = ''; return link; }
    link.dataset.atlasApp = `${app.descriptor.artifact}:${app.descriptor.version}`;
    link.addEventListener('click', event => { if (!window.atlasSideView) return; event.preventDefault(); window.atlasSideView.open(app.descriptor).catch(() => {}); });
    return link;
  }
  // Generated images and verified Work previews are served by this instance; the chat shows them inline.
  const generatedImage = /^\/images\/(?:svg\/)?[a-f0-9]{32}$/;
  const deliverablePreview = /^\/api\/atlas\/orgs\/[0-9a-f-]{36}\/projects\/[0-9a-f-]{36}\/deliverables\/[0-9a-f-]{36}\/preview$/;
  function answerImage(source, alt) {
    let url; try { url = new URL(source, location.origin); } catch { return null; }
    if (url.username || url.password || url.origin !== location.origin || !(generatedImage.test(url.pathname) || deliverablePreview.test(url.pathname))) return null;
    const image = node('img'); image.src = url.pathname; image.alt = alt || ''; image.loading = 'lazy'; image.decoding = 'async';
    return image;
  }
  // The newest app or drawing of an opened conversation opens in the side view on a wide screen, as in the chat.
  const openedApps = new Set();
  function openLatestApp() {
    if (!window.atlasSideView || !matchMedia('(min-width: 768px)').matches || !scope?.conversation) return;
    let latest = null;
    for (const turn of turns) for (const ref of turn.content_refs) if (ref.kind !== 'question' && ref.text) for (const match of ref.text.matchAll(/\[([^\[\]]+)\]\(([^)\s]+)\)/g)) {
      const app = artifactApp(match[2], match[1]);
      if (app?.route === 'open') latest = app.descriptor;
    }
    const identity = latest && `${scope.conversation}:${latest.artifact}:${latest.version}`;
    if (!identity || openedApps.has(identity)) return;
    openedApps.add(identity); window.atlasSideView.open(latest).catch(() => {});
  }
  function prose(text, cls) {
    const content = node('div', null, cls), plain = node('pre'); content.append(plain);
    // Safe text remains usable if the optional local Markdown asset cannot load.
    const pattern = /\[([^\[\]]+)\]\(([^)]+)\)/g;
    let offset = 0;
    for (const match of text.matchAll(pattern)) {
      plain.append(document.createTextNode(text.slice(offset,match.index)));
      try {plain.append(answerLink(match[1],match[2]));} catch {plain.append(document.createTextNode(match[0]));}
      offset = match.index + match[0].length;
    }
    plain.append(document.createTextNode(text.slice(offset)));
    if (cls === 'question') return content;
    const current = generation;
    markdownModule ||= import('/static/atlas/vendor/marked/marked.esm.js');
    markdownModule.then(({marked}) => {
      if (current !== generation || !content.isConnected) return;
      const renderer = new marked.Renderer(); renderer.html = () => '';
      const parsed = new DOMParser().parseFromString(marked.parse(text,{renderer,async:false}),'text/html');
      const allowed = new Set('P BR HR H1 H2 H3 H4 H5 H6 BLOCKQUOTE UL OL LI PRE CODE STRONG EM DEL TABLE THEAD TBODY TR TH TD A IMG'.split(' '));
      const fragment = document.createDocumentFragment();
      const copy = (source,target) => {
        for (const child of source.childNodes) {
          if (child.nodeType === Node.TEXT_NODE) {target.append(document.createTextNode(child.textContent)); continue;}
          if (child.nodeType !== Node.ELEMENT_NODE || !allowed.has(child.tagName)) continue;
          // Only this instance's generated images are shown; any other image keeps its description as text.
          if (child.tagName === 'IMG') { const image = answerImage(child.getAttribute('src') || '', child.getAttribute('alt')); target.append(image || document.createTextNode(child.getAttribute('alt') || '')); continue; }
          if (child.tagName === 'A') {
            try {target.append(answerLink(child.textContent,child.getAttribute('href')));} catch {target.append(document.createTextNode(child.textContent));}
          } else {const element = node(child.tagName); copy(child,element); target.append(element);}
        }
      };
      copy(parsed.body,fragment); content.replaceChildren(fragment); content.dataset.format = 'markdown';
    }).catch(() => {content.dataset.format = 'text';});
    return content;
  }
  // The connection dropped while a message was sent (a phone changing network): the failure is said until the
  // turns show that the server has the message, which it carries out without the page.
  let lost = null;
  function settleLost() {
    if (!lost || !served(lost)) return;
    if (notice?.firstChild === lost.said) notice.replaceChildren();
    lost = null;
  }
  async function refreshTurns(prefetched = null) {
    const current = generation;
    const result = await (prefetched || list(base() + '/conversations/' + scope.conversation + '/turns')); checkScope(current); turns = result; settleUnsent(); settleLost(); if (!sending) renderTurns(); renderEvents();
  }
  let recorder = null, micStream = null, micChunks = [];
  async function dictate() {
    const label = t('dictate');
    if (recorder) { recorder.stop(); return; }
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) { say(t('voiceUnavailable')); return; }
    try { micStream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
    catch { say(t('voiceUnavailable')); return; }
    micChunks = []; recorder = new MediaRecorder(micStream);
    recorder.ondataavailable = event => { if (event.data.size) micChunks.push(event.data); };
    recorder.onstop = async () => {
      micStream?.getTracks().forEach(track => track.stop()); micStream = null; recorder = null;
      root?.querySelector('[data-voice]')?.setAttribute('aria-pressed', 'false');
      const form = new FormData();
      form.append('file', new Blob(micChunks, { type: 'audio/webm' }), 'dictation.webm');
      form.append('model', 'atlas-stt');
      try {
        const response = await fetch('/api/atlas/voice/transcriptions', { method: 'POST', credentials: 'same-origin', body: form });
        const data = await response.json().catch(() => ({}));
        const text = (data.text || '').trim();
        if (response.ok && text) { input.value = input.value ? input.value.replace(/\s+$/, '') + ' ' + text : text; input.focus(); }
        else say(t('voiceUnavailable'));
      } catch { say(t('voiceUnavailable')); }
    };
    recorder.start();
    // The control shows that it is listening, like the chat microphone.
    root?.querySelector('[data-voice]')?.setAttribute('aria-pressed', 'true');
  }
  async function loadVoiceConfig() {
    try {
      const response = await fetch('/api/atlas/voice/config', { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) return;
      const value = await response.json();
      const mic = root?.querySelector('[data-voice]');
      if (mic) mic.hidden = !value.stt;
    } catch { /* dictation stays off */ }
  }
  function controls() {
    const activeWork = action === 'work' && ['running','awaiting_approval','cancelling'].includes(session?.state);
    send.disabled = sending || configuring || uploading || activeWork; input.disabled = sending;
    uploads.disabled = sending || configuring || uploading || activeWork; stop.disabled = !sending && !['running','awaiting_approval','cancelling'].includes(session?.state);
    stop.hidden = stop.disabled;
    refreshApprovals();
    root.querySelectorAll('[data-upload-control],.atlas-project-drop').forEach(control => {control.disabled = uploads.disabled;});
  }
  async function setAction() {
    const current = generation;
    if (action === 'work' && !session) {
      configuring = true; controls();
      try {
      const chosen = files.filter(f => selected.has(f.version_id));
      session = await api(base() + '/work-sessions', 'POST', { conversation_id: scope.conversation, folder_ids: [...new Set(chosen.map(f => f.folder_id))], base_versions: chosen.map(f => ({ file_id: f.id, version_id: f.version_id })) });
      scope.session = session.id; saveRoute();
      } finally { if (current === generation) { configuring = false; controls(); } }
    }
    sessionLabel.textContent = sending ? t('running') : 'Atlas';
    controls();
  }
  async function upload(incoming = [...uploads.files]) {
    const current = generation; uploading = true; controls();
    try {
      let folder = folders.find(f => f.locality === 'server' && f.model_use === 'allow' && f.id !== projects.find(p => p.id === scope.project)?.deliverables_folder_id);
      if (!folder) folder = await api(base() + '/folders', 'POST', { name: t('files'), locality: 'server', model_use: 'allow' });
      for (const file of incoming) {
        folder = (await list(base() + '/folders')).find(value => value.id === folder.id);
        const data = new FormData(); data.append('file', file); data.append('path', file.name); data.append('expected_parent_revision', String(folder.revision));
        const result = await jsonResponse(await request(base() + '/files?folder_id=' + folder.id, { method: 'POST', body: data }), current); selected.add(result.file.version_id);
      }
      [files, folders] = await Promise.all([list(base() + '/files'), list(base() + '/folders')]);
      session = null; delete scope.session; saveRoute(); await setAction(); await panels();
      say(t('saved'));
    } finally { if (current === generation) { uploads.value = ''; uploading = false; controls(); } }
  }
  async function consume(response, callback, kept = false) {
    const current = generation, reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = '';
    try {
      while (true) {
        const part = await reader.read(); if (!kept) checkScope(current); buffer += decoder.decode(part.value || new Uint8Array(), { stream: !part.done });
        buffer = buffer.replace(/\r\n/g, '\n');
        if (buffer.length > 1048576) throw new Error(t('failure'));
        let end;
        while ((end = buffer.indexOf('\n\n')) >= 0) {
          const frame = buffer.slice(0, end); buffer = buffer.slice(end + 2);
          const data = frame.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
          if (data && data !== '[DONE]') await callback(JSON.parse(data));
        }
        if (part.done) break;
      }
    } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
  }
  // A caller that reads many events draws them once, when it has them all.
  function eventRecord(event, draw = true) {
    if (!scope || event.org_id !== scope.org || event.project_id !== scope.project || !Number.isSafeInteger(event.seq)) return;
    if (events.has(event.seq)) return;
    events.set(event.seq, event);
    if (event.output?.approval?.action_kind === 'overwrite') proposalsAt = 0;
    if (draw) renderEvents();
  }
  // A conversation opens on its latest answer, and stays at its end while the person is there: what
  // arrives (an answer, a change to approve) is seen. Whoever reads further up is not moved.
  function atEnd() { return !!activity?.isConnected && activity.getBoundingClientRect().bottom <= Math.min(composer.getBoundingClientRect().top, innerHeight) + 120; }
  // On a phone the composer lies over the conversation: its height is kept free.
  function toEnd() { activity.style.scrollMarginBottom = composer.offsetHeight + 24 + 'px'; activity.scrollIntoView({block:'end'}); }
  function renderEvents() {
    const follow = atEnd();
    const opened = new Set([...transcript.querySelectorAll('details[data-steps][open]')].map(n => n.dataset.steps));
    renderTurns();
    transcript.querySelectorAll('details[data-steps]').forEach(n => {n.open = opened.has(n.dataset.steps);});
    activity.replaceChildren();
    const approvals = new Map(), asked = new Map(), last = overwrites(), kept = new Set((proposals || []).map(item => item.id));
    for (const event of [...events.values()].sort((a,b) => a.seq - b.seq)) {
      if (!turns.some(turn => turn.request_id === event.request_id) && !liveRequests.has(event.request_id)) continue;
      if (event.conversation_id && event.conversation_id !== scope.conversation) continue;
      if (event.version && event.output?.approval) { approvals.set(event.output.approval.id, event.output.approval); asked.set(event.output.approval.id, event.request_id); if (event.output.approval.decision === 'waiting') kept.add(event.output.approval.id); }
    }
    for (const [id, value] of approvals) {
      if (kept.has(id)) continue;
      const finished = turns.some(turn => turn.request_id === asked.get(id) && over(turn));
      // The change of a file has one card, the last asked, while it can be answered. Then its turn says
      // it: the card of the version saved, or one line (withFileStates).
      if (value.action_kind === 'overwrite' && (!last.some(ask => ask.value.id === id) || (finished && approvalDecision(value, finished) !== 'pending'))) continue;
      activity.append(approval(value, finished));
    }
    // A change that waits is shown in its turn. One whose turn is not listed yet, or is far above, is reached from here.
    const waiting = (proposals || []).filter(item => item.state === 'waiting' && item.conversation_id === scope.conversation), last_turn = turns[turns.length - 1];
    for (const item of waiting) if (!turns.some(turn => turn.request_id === item.request_id) && liveRequests.has(item.request_id)) activity.append(proposalCard(item));
    const above = waiting.filter(item => turns.some(turn => turn.request_id === item.request_id && turn !== last_turn));
    if (above.length) { const go = button('proposalAbove', () => root.querySelector(`[data-proposal="${above[0].id}"]`)?.scrollIntoView({block:'center'}), 'atlas-project-above'); go.textContent = t(above.length > 1 ? 'proposalsAbove' : 'proposalAbove').replace('{n}', above.length); activity.append(go); }
    if (follow) toEnd();
  }
  // One change of a project file, as it stands: while it waits, what it changes, until when, and the two answers;
  // then one line, with what can still be asked. Once accepted, the card of the version it made says it.
  function proposalCard(item, turn = null, asked = [], cards = []) {
    const name = item.path.split('/').pop(), waits = item.state === 'waiting';
    const later = turn && !['waiting','allowed'].includes(item.state) ? laterState(turn, item.file_id, item.path, asked) : null;
    if (item.state === 'allowed') {
      if (cards.some(card => card.file_id === item.file_id)) return null;
      return prose(t('fileUpdated').replace('{file}', fileLink(item.path, item.file_id)), 'answer');
    }
    const card = node('section', null, 'atlas-project-approval atlas-project-proposal'); card.dataset.proposal = item.id; card.dataset.state = item.state;
    if (!waits) {
      const said = {denied:'fileDeclined', expired:'fileExpired', file_changed:'proposalFileChanged', rights_changed:'proposalRightsChanged'}[item.state] || 'proposalReplaced';
      card.append(prose(later || t(said).replace('{file}', fileLink(item.path, item.file_id)), 'answer'));
      if (!later && ['expired','file_changed','rights_changed'].includes(item.state)) card.append(button('proposalAskAgain', () => { input.value = t('proposalAskText').replace('{file}', item.path); input.dispatchEvent(new Event('input')); input.focus(); }));
      return card;
    }
    const until = new Date(item.approval.expires_at), day = {day:'numeric', month:'long', ...(until.getFullYear() === new Date().getFullYear() ? {} : {year:'numeric'})};
    card.append(node('strong', t('proposalTitle')), node('p', item.path, 'atlas-project-proposal-file'), node('p', t('proposalUntil').replace('{date}', new Intl.DateTimeFormat(window.atlasProjectLocale.language(), day).format(until))));
    const change = item.change;
    card.append(node('p', Number.isInteger(change.added) ? t('proposalLines').replace('{added}', change.added).replace('{removed}', change.removed) : `${fileSize(change.size_before)} → ${fileSize(change.size_after)}`, 'atlas-project-detail'));
    for (const [key, before] of [['proposalBroke', true], ['proposalOpen', false]]) {
      const found = (item.open_checks || []).filter(check => check.met_before === before);
      if (!found.length) continue;
      const list = node('ul', null, 'atlas-project-proposal-checks'); list.dataset.checks = before ? 'broken' : 'open';
      for (const check of found) list.append(node('li', check.statement));
      card.append(node('p', t(key)), list);
    }
    if (change.diff) {
      const shown = node('details', null, 'atlas-project-disclosure'), lines = node('pre', null, 'atlas-project-diff'); shown.dataset.change = item.id;
      for (const line of change.diff.split('\n')) { const row = node('span', line + '\n'); row.dataset.line = {'+':'added', '-':'removed', '@':'place'}[line[0]] || 'same'; lines.append(row); }
      shown.append(node('summary', t('proposalShow')), lines); if (change.cut) shown.append(node('p', t('proposalCut'), 'atlas-project-detail')); card.append(shown);
    }
    const actions = node('div', null, 'atlas-project-proposal-actions'), link = node('a', t('proposalDownload')); link.href = `${base()}/approvals/${item.id}/content`; link.download = name;
    for (const allow of [true, false]) actions.append(button(allow ? 'proposalAccept' : 'deny', () => answerProposal(item, allow)));
    actions.append(link); card.append(actions); return card;
  }
  async function answerProposal(item, allow) {
    root.querySelectorAll(`[data-proposal="${item.id}"] button`).forEach(control => { control.disabled = true; });
    let refused = null;
    try { await api(base() + '/approvals/' + item.id + '/decision', 'POST', {allow, action_digest:item.approval.action_digest}); } catch (error) { refused = error; }
    // Accepted or not, the store says how the change stands now: its card says why nothing was written.
    await loadProposals(); renderEvents();
    if (refused && (proposals || []).find(other => other.id === item.id)?.state === 'waiting') throw refused;
  }
  // A card shows the decision as recorded: the latest event's, else the work
  // session's record. A request no longer pending in its own session, once its
  // turn has finished, is closed: a card kept "pending" with dead buttons after
  // the person had answered (production 2026-12-27).
  function approvalDecision(value, finished) {
    if (value.decision !== 'pending') return value.decision;
    const recorded = session && session.id === value.session_id ? (session.pending_approvals || []).find(a => a.id === value.id) : undefined;
    if (recorded && recorded.decision !== 'pending') return recorded.decision;
    if (Date.parse((recorded || value).expires_at) <= Date.now()) return 'expired';
    return recorded || !finished || !session ? 'pending' : 'approvalClosed';
  }
  function refreshApprovals() {
    if (!root) return;
    const pending = new Set((session?.pending_approvals || []).filter(value => value.decision === 'pending' && Date.parse(value.expires_at) > Date.now()).map(value => value.id));
    root.querySelectorAll('[data-approval]').forEach(card => card.querySelectorAll('button').forEach(control => { control.disabled = card.dataset.decided === 'true' || !pending.has(card.dataset.approval); }));
  }
  function approval(value, finished = false) {
    const decision = approvalDecision(value, finished), decided = decision !== 'pending';
    const card = node('section', null, 'atlas-project-approval'); card.dataset.approval = value.id; card.dataset.decision = decision;
    if (decided) card.dataset.decided = 'true';
    card.append(node('strong', decided ? `${t(value.action_kind)} · ${t(decision === 'allowed' ? 'approved' : decision)}` : t('approvals')), node('p', `${t(value.action_kind)} · ${value.paths.join(', ')}`), node('p', `${t(value.destination.kind)} · ${value.maximum_bytes} ${t('bytes')}`), node('p', `${t('expires')}: ${new Intl.DateTimeFormat(window.atlasProjectLocale.language(),{dateStyle:'short',timeStyle:'short'}).format(new Date(value.expires_at))}`));
    let alwaysAllow;
    if (value.remote) {
      const remote = value.remote;
      card.append(node('p', `${t('target')}: ${remote.target_name}`), node('pre', remote.command), node('p', `${t('directory')}: ${remote.cwd} · ${t('timeout')}: ${remote.timeout_s}s`), node('p', `${t('codeDigest')}: ${remote.code_digest}`));
      if (remote.code_egress) card.append(node('p', t('codeTransfer')));
      alwaysAllow = node('input'); alwaysAllow.type = 'checkbox'; alwaysAllow.dataset.runnerAlways = '';
      const label = node('label', t('alwaysAllow')); label.prepend(alwaysAllow); card.append(label);
    }
    if (value.publication) {
      const publication = value.publication;
      for (const [label, text] of [['Branch', publication.branch], ['Target', publication.target], ['Commit message', publication.message], ['PR title', publication.title], ['PR body', publication.body], ['Base commit', publication.base_commit]]) card.append(node('p', `${t(label)}: ${text}`));
      if (publication.verification) card.append(node('p', `${t('Tests')}: ${t(publication.verification.status)}`));
      if (publication.pull_request_url) { const link = node('a', publication.pull_request_url); link.href = publication.pull_request_url; link.target = '_blank'; link.rel = 'noreferrer'; card.append(link); }
      const changes = node('ul');
      for (const change of publication.diff) {
        const item = node('li', `${t(change.status)}: ${change.path}`);
        if (change.diff) item.append(node('pre', change.diff));
        changes.append(item);
      }
      card.append(changes);
    }
    if (decided) return card;
    for (const allow of [true, false]) {
      const b = button(allow ? 'accept' : 'deny', async () => {
        root.querySelectorAll('[data-approval]').forEach(other => { if (other.dataset.approval === value.id) { other.dataset.decided = 'true'; other.querySelectorAll('button').forEach(control => { control.disabled = true; }); } });
        try { await api(base() + '/approvals/' + value.id + '/decision', 'POST', { allow, action_digest: value.action_digest, ...(value.remote ? { always_allow: allow && alwaysAllow.checked } : {}) }); card.append(node('p', t('approveRecorded'))); }
        catch (error) { card.append(node('p', t('failure'))); throw error; }
      });
      b.disabled = !(session?.pending_approvals || []).some(a => a.id === value.id && a.decision === 'pending' && Date.parse(a.expires_at) > Date.now()); card.append(b);
    }
    return card;
  }
  async function replay() {
    let count;
    do {
      const current = generation, after = replayAfter; count = 0;
      await consume(await request(base() + '/events?after=' + after), event => { checkScope(current); count++; replayAfter = Math.max(replayAfter, event.seq); eventRecord(event, false); });
      if (count) renderEvents();
    } while (count === 100);
  }
  async function restoreSession() {
    if (session || !scope?.conversation) return;
    const latest = [...events.values()].filter(e => e.conversation_id === scope.conversation && (e.session_id || e.output?.approval?.session_id)).sort((a,b) => b.seq - a.seq)[0];
    const id = latest?.session_id || latest?.output?.approval?.session_id;
    if (!uuid(id)) return;
    const value = await api(base() + '/work-sessions/' + id);
    if (value.conversation_id !== scope.conversation) throw new Error(t('selectionError'));
    session = value; scope.session = id; action = 'work'; selected.clear();
    for (const version of session.base_file_versions) if (files.some(f => f.version_id === version.version_id)) selected.add(version.version_id);
    saveRoute(); controls();
  }
  function schedule(current) {
    polling = setTimeout(async () => {
      try {
        await replay(); await restoreSession();
        if (session) { const id = session.id, value = await api(base() + '/work-sessions/' + id); if (session?.id === id) { session = value; controls(); } }
        const running = turns.filter(turn => !over(turn)).map(turn => turn.id);
        if (Date.now() - proposalsAt > 15000) await loadProposals();
        await refreshTurns();
        // A turn this page only watches has ended: what it saved is read again.
        if (!sending && running.some(id => turns.some(turn => turn.id === id && over(turn)))) { files = await list(base() + '/files'); await panels(); }
        if(panelData && !root.querySelector('dialog[open]') && (!panelData.scheduledAt || Date.now()-panelData.scheduledAt>15000)) {
          panelData.scheduled=await api(base()+'/scheduled-tasks?limit=100');panelData.scheduledAt=Date.now();renderPanels();renderTurns();
        }
      } catch (error) { if (current === generation) failure(error); }
      if (current === generation) schedule(current);
    }, 1500);
  }
  async function cancel() {
    const current = generation, active = [...sends].find(shown);
    // A message the server has not accepted yet stops at once; a running turn once the server was told.
    if (active) { active.stopped = true; if (!active.accepted) active.control.abort(); }
    try {
      if (action === 'work' && session) {
        const live = await api(base() + '/work-sessions/' + session.id);
        if (live.lease?.request_id) await api(base() + '/work-sessions/' + live.id + '/cancel', 'POST', { request_id: live.lease.request_id });
      }
    } finally { active?.control.abort(); }
    checkScope(current); say(t('stopped'));
  }
  // A message being sent belongs to its conversation, not to the view. It runs on the values captured
  // when the person pressed send and its requests are `kept`: opening another conversation or project
  // only detaches its display (`view` is the generation of the view showing it), and coming back
  // attaches it again. Only the person's stop ends it.
  const sends = new Set();
  const shown = outgoing => outgoing.view === generation;
  function attach(outgoing) {
    outgoing.view = generation; sending = true; pendingTurn = outgoing.turn; sessionLabel.textContent = t('running');
    outgoing.requests.forEach(id => liveRequests.add(id));
    if (outgoing.session) { scope.session = outgoing.session.id; saveRoute(); }
    controls();
  }
  // From the moment a message is sent until the server has accepted it, its text is also kept in the
  // browser's storage, under its conversation (under its project while the conversation does not exist
  // yet). After a reload or a closed page in between, it comes back in the composer, said not sent;
  // nothing is sent again without the person. Bounded: the ten latest messages, none above the composer's size.
  const unsentKey = () => `atlas-project-unsent:${identity}`;
  const unsentId = value => `${value.org}/${value.project}/${value.conversation || ''}`;
  function unsentItems() { try { const value = JSON.parse(localStorage.getItem(unsentKey())); return Array.isArray(value) ? value : []; } catch { return []; } }
  function unsentWrite(items) {
    try { if (items.length) localStorage.setItem(unsentKey(), JSON.stringify(items.slice(-10))); else localStorage.removeItem(unsentKey()); }
    catch { /* storage refused or full: the message is sent without its copy */ }
  }
  function keepUnsent(id, text, after) { const others = unsentItems().filter(item => item.id !== id); unsentWrite(text.length > 32000 ? others : [...others, {id, text, after}]); }
  // With `text`, only that message's own copy is removed, never a later one kept under the same place.
  function dropUnsent(id, text) { const items = unsentItems(); if (items.some(item => item.id === id && (text == null || item.text === text))) unsentWrite(items.filter(item => item.id !== id)); }
  // The server lists the message among the turns that came after those known when it was sent: it has it.
  const served = kept => turns.slice(kept.after || 0).some(turn => turn.content_refs.some(ref => ref.kind === 'question' && ref.text === kept.text));
  const sendingFrom = id => [...sends].some(outgoing => unsentId(outgoing) === id);
  function restoreUnsent() {
    const id = unsentId(scope), kept = unsentItems().find(item => item.id === id);
    if (!kept || sendingFrom(id)) return;
    if (scope.conversation && served(kept)) { dropUnsent(id); return; }
    if (input.value.trim() && input.value.trim() !== kept.text) return;
    input.value = kept.text; unsent.hidden = false;
  }
  // A copy the server turns out to have (the page was reloaded after the request left) is not a draft.
  function settleUnsent() {
    const id = unsentId(scope), kept = unsentItems().find(item => item.id === id);
    if (!kept || sendingFrom(id) || !served(kept)) return;
    dropUnsent(id); if (!unsent.hidden) { if (input.value.trim() === kept.text) input.value = ''; unsent.hidden = true; }
  }
  function discardUnsent() {
    const id = unsentId(scope), kept = unsentItems().find(item => item.id === id);
    dropUnsent(id); if (kept && input.value.trim() === kept.text) input.value = ''; unsent.hidden = true; input.focus();
  }
  // The requests of one message, in order: its conversation when it opens one, the file versions and the
  // work session it stands on, then the message itself. Every value comes from `outgoing`.
  async function deliver(outgoing) {
    const kept = outgoing.control.signal;
    if (!outgoing.conversation) {
      const place = unsentId(outgoing), conversation = await api(outgoing.path + '/conversations', 'POST', {title:shortTitle(outgoing.text)}, kept);
      outgoing.conversation = conversation.id; dropUnsent(place, outgoing.text); keepUnsent(unsentId(outgoing), outgoing.text, 0);
      // The view follows only where the person still is; the message goes on in either case.
      if (shown(outgoing)) await choose({org:outgoing.org,project:outgoing.project,conversation:outgoing.conversation}).catch(error => { if (error.name !== 'AbortError') failure(error); });
      else if (root?.isConnected && scope?.project === outgoing.project && !scope.conversation) refreshConversations().catch(() => {});
    }
    const [listed, places] = await Promise.all([list(outgoing.path + '/files', kept), list(outgoing.path + '/folders', kept)]);
    const versions = eligible(listed, places, outgoing.instructions).map(file => file.version_id);
    // The scoped agent can answer directly or call tools; no user mode selection. Its work session is
    // kept while it stands on the same file versions.
    let work = outgoing.session;
    if (work && (['failed','cancelled'].includes(work.state) || work.base_file_versions.length !== versions.length || work.base_file_versions.some(file => !versions.includes(file.version_id)))) work = null;
    if (!work) {
      const chosen = listed.filter(file => versions.includes(file.version_id));
      work = await api(outgoing.path + '/work-sessions', 'POST', { conversation_id: outgoing.conversation, folder_ids: [...new Set(chosen.map(f => f.folder_id))], base_versions: chosen.map(f => ({ file_id: f.id, version_id: f.version_id })) }, kept);
    }
    outgoing.session = work;
    if (shown(outgoing)) { files = listed; folders = places; selected = new Set(versions); if (session?.id !== work.id) session = work; scope.session = work.id; action = 'work'; saveRoute(); controls(); }
    const body = { atlas_ui: true, model: window.atlasProjectWorkProfile || window.atlasProjectProfile, ui_locale: window.atlasProjectLocale.language(), ui_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, org_id: outgoing.org, project_id: outgoing.project, conversation_id: outgoing.conversation, project_action: 'work', file_version_ids: versions, messages: [{ role: 'user', content: outgoing.text }], stream: true, work_session_id: work.id };
    const response = await request('/v1/chat/completions', { method: 'POST', body, kept, signal: kept });
    // The server has the message and lists its turn from now on: the browser's copy has done its work.
    outgoing.accepted = true; dropUnsent(unsentId(outgoing), outgoing.text);
    await consume(response, chunk => {
      if (chunk.project_id) { outgoing.requests.add(chunk.request_id); if (shown(outgoing)) { liveRequests.add(chunk.request_id); eventRecord(chunk); } }
      const delta = chunk.choices?.[0]?.delta?.content;
      if (delta) outgoing.answer.textContent += delta;
      if (chunk.error) throw new Error(typeof chunk.error === 'string' ? chunk.error : chunk.error.message);
    }, true);
  }
  async function submit(event) {
    event.preventDefault(); if (sending || configuring || uploading || !input.value.trim()) return;
    const text = input.value.trim();
    const outgoing = { org: scope.org, project: scope.project, conversation: scope.conversation || null, path: base(), text, session: scope.conversation ? session : null, instructions: projectInfo.instructions_file_id, after: scope.conversation ? turns.length : 0, control: new AbortController(), view: generation, requests: new Set(), accepted: false, stopped: false };
    const pending = node('article', null, 'atlas-project-turn atlas-project-turn-running'); outgoing.answer = node('pre', '', 'answer');
    const thinking = node('div', null, 'atlas-project-thinking'); thinking.dataset.running = '';
    const elapsed = node('span', '', 'atlas-project-elapsed'); const started = Date.now();
    thinking.append(node('strong', 'Atlas'), node('span', t('thinking')), elapsed);
    const timer = setInterval(() => { const seconds = Math.floor((Date.now() - started) / 1000); elapsed.textContent = seconds >= 10 ? ` · ${seconds} ${t('seconds')}` : ''; }, 1000);
    const asked = node('pre', text, 'question');
    pending.append(asked, thinking, outgoing.answer);
    outgoing.turn = {article: pending, question: asked, text};
    sends.add(outgoing); keepUnsent(unsentId(outgoing), text, outgoing.after); unsent.hidden = true;
    sending = true; sessionLabel.textContent = t('running');
    // In a conversation the message moves to the transcript at once; the first message of a new
    // conversation stays in the composer until that conversation opens.
    if (outgoing.conversation) { input.value = ''; pendingTurn = outgoing.turn; transcript.append(pending); toEnd(); }
    controls();
    try { await deliver(outgoing); }
    catch (error) {
      if (shown(outgoing)) {
        failure(error);
        // fetch and its body reject with a TypeError when the network fails, never when the service answers.
        lost = error instanceof TypeError && notice?.firstChild ? {text, after: outgoing.after, said: notice.firstChild} : null;
      }
    }
    finally {
      clearInterval(timer); thinking.remove(); pending.classList.remove('atlas-project-turn-running'); sends.delete(outgoing);
      if (outgoing.stopped && !outgoing.accepted) dropUnsent(unsentId(outgoing), text);
      if (shown(outgoing)) {
        const current = generation;
        if (pendingTurn === outgoing.turn) pendingTurn = null;
        sending = false;
        // A message the server never accepted is given back: said not sent after a failure, without a word after the person's own stop.
        if (!outgoing.accepted) { if (!outgoing.stopped) restoreUnsent(); else if (!input.value.trim()) input.value = text; }
        if (!scope.conversation) { sessionLabel.textContent = 'Atlas'; controls(); }
        else {
          configuring = true; controls();
          try { await refreshTurns(); await replay(); if (session) session = await api(base() + '/work-sessions/' + session.id); [files, folders] = await Promise.all([list(base() + '/files'), list(base() + '/folders')]); await panels(); }
          finally { if (current === generation) { configuring = false; sessionLabel.textContent = 'Atlas'; controls(); input.focus(); } }
        }
      }
    }
  }
  let panelData, sideResize, hostResize, observedHost;
  const detail = (key, value) => node('p', `${t(key)}: ${value == null ? t('unknown') : value}`, 'atlas-project-detail');
  async function panels(prefetched = null) {
    const current = generation;
    const [instructions, memory, deliverables, scheduled] = await (prefetched || Promise.all([api(base() + '/instructions'),list(base() + '/memory'),list(base() + '/deliverables'),api(base()+'/scheduled-tasks?limit=100')]));
    checkScope(current); panelData = {instructions,memory,deliverables,scheduled}; renderPanels(); renderTurns();
  }
  // What a member writes or removes here is done at once, by them: no conversation, no model.
  async function saveInstructions(text, version) {
    const current = generation, file = await api(base() + '/files/' + projectInfo.instructions_file_id);
    await jsonResponse(await request(base() + '/instructions', {method:'PUT', body:{text, base_version:version}, headers:{'If-Match':`"${file.revision}"`}}), current);
    files = await list(base() + '/files'); await panels(); say(t('saved'));
  }
  async function removeItem(kind, item, name) {
    if (!await confirmDialog(t('confirmRemove'), name, 'remove')) return;
    const current = generation;
    await jsonResponse(await request(base() + kind + item.id, {method:'DELETE', headers:{'If-Match':`"${item.revision}"`}}), current);
    selected.delete(item.version_id); [files, folders] = await Promise.all([list(base() + '/files'), list(base() + '/folders')]);
    await panels(); say(t('saved'));
  }
  function fileSize(bytes) {
    const [value, unit] = bytes < 1000 ? [bytes,'byte'] : bytes < 1e6 ? [bytes / 1000,'kilobyte'] : [bytes / 1e6,'megabyte'];
    return new Intl.NumberFormat(window.atlasProjectLocale.language(), {style:'unit', unit, unitDisplay:unit === 'byte' ? 'long' : 'short', maximumFractionDigits:1}).format(value);
  }
  // A card holds one version of a file. Once the project has a newer one the card says so, and offers
  // the current version first; the version it was made for stays downloadable.
  function fileCard(item) {
    const file = files.find(f => f.version_id === item.file_version_id), current = files.find(f => f.id === item.file_id);
    const card = node('section', null, 'atlas-project-file-card'); card.dataset.deliverable = item.id;
    const name = (item.relative_path || file?.relative_path || item.filename || t('files')).split('/').pop();
    card.append(node('span', name.split('.').pop().toUpperCase(), 'atlas-project-file-type'), node('strong',name)); card.querySelector('strong').title = item.relative_path || name;
    const {number, count, current_at} = item.version || {}, older = !!current && (number < count || current.version_id !== item.file_version_id);
    const fill = text => text.replaceAll('{n}', number).replaceAll('{count}', count).replace('{when}', () => new Intl.DateTimeFormat(window.atlasProjectLocale.language(), {dateStyle:'long', timeStyle:'short'}).format(new Date(current_at)));
    const facts = [older ? fill(t(number < count ? 'versionEarlier' : 'versionReplaced')) : count > 1 ? fill(t('versionCurrent')) : '', !older && Number.isFinite(item.size_bytes) ? fileSize(item.size_bytes) : ''].filter(Boolean).join(' · ');
    if (facts) card.append(node('small', facts, 'atlas-project-file-version'));
    if (item.version) card.dataset.version = `${number}/${count}`;
    if (older) card.dataset.older = '';
    const actions = node('div');
    const download = (key, href, cls) => { const link = node('a', fill(t(key)), cls); link.href = projectURL(href); link.download = name; return link; };
    if (older) actions.append(button('previewCurrent', () => previewFile(files.find(f => f.id === item.file_id))), download('downloadCurrent', `${base()}/files/${item.file_id}/content`), download(number ? 'downloadVersion' : 'downloadEarlier', item.download_route, 'atlas-project-file-earlier'));
    else actions.append(button('preview', () => file && item.id === file.id ? previewFile(file) : previewDeliverable(item)), download('download', item.download_route));
    card.append(actions); return card;
  }
  function scheduleWords(value) {
    const s = value.schedule, weekday = new Intl.DateTimeFormat(window.atlasProjectLocale.language(), {weekday:'long',timeZone:'UTC'}).format(new Date(Date.UTC(2026,0,5+s.weekday)));
    const cadence = s.frequency === 'daily' ? t('taskDaily') : s.frequency === 'weekly' ? t('taskWeekly').replace('{day}',weekday) : t('taskEvery').replace('{n}',s.days);
    return `${cadence} · ${s.time} (${s.timezone})`;
  }
  function taskInput(value) {
    return Object.fromEntries(['name','instruction','schedule','target_file','enabled','daily_cap_eur','locale'].map(key => [key,value[key]]));
  }
  async function changeTask(value, enabled) {
    await apiTask(value, 'PUT', {...taskInput(value),enabled}); await panels();
  }
  async function apiTask(value, method, body) {
    const current = generation;
    return jsonResponse(await request(base()+'/scheduled-tasks/'+value.id,{method,body,headers:{'If-Match':`"${value.revision}"`}}),current);
  }
  function scheduledPanel(data) {
    const panel = node('section',null,'atlas-project-panel'); panel.dataset.panel = 'scheduled';
    const heading = node('div',null,'atlas-project-panel-heading'); heading.append(node('h2',t('taskHeading')));
    if (data.can_manage) heading.append(iconButton('taskCreate','+',() => taskDialog()));
    panel.append(heading);
    if (!data.items.length) panel.append(node('p',t('taskEmpty'),'atlas-project-detail'));
    for (const value of data.items) {
      const row = node('article',null,'atlas-project-scheduled-task'); row.dataset.taskId=value.id;
      row.append(node('strong',value.name),node('p',scheduleWords(value),'atlas-project-detail'));
      row.append(node('p',`${t('taskNext')}: ${taskNextText(value)}`,'atlas-project-detail'));
      if (value.pause_reason) row.append(node('p',t('taskReason_'+value.pause_reason),'atlas-project-detail'));
      if (value.last_result) {
        const result = value.last_result, label = t('taskLast')+': '+taskResultText(result);
        if (result.conversation_id) {
          const link = node('a',label); link.href = `?atlas_projects=1&org=${encodeURIComponent(scope.org)}&project=${encodeURIComponent(scope.project)}&conversation=${encodeURIComponent(result.conversation_id)}`;
          link.addEventListener('click',guarded(async event => {event.preventDefault();await choose({org:scope.org,project:scope.project,conversation:result.conversation_id});})); row.append(link);
        } else row.append(node('p',label,'atlas-project-detail'));
      }
      if (data.can_manage) {
        const actions = node('div',null,'atlas-project-task-actions');
        if (value.proposal && value.can_confirm !== false) actions.append(button('taskConfirm',async () => {await api(base()+'/scheduled-tasks/'+value.id+'/confirm','POST',{});await panels();}));
        else if (!value.proposal) actions.append(button(value.enabled ? 'taskPause' : 'taskResume',() => changeTask(value,!value.enabled)));
        actions.append(button('taskEdit',() => taskDialog(value)));
        if (value.enabled && value.last_result?.status !== 'running') actions.append(button('taskRun',async () => {await api(base()+'/scheduled-tasks/'+value.id+'/run','POST',{});await panels();}));
        actions.append(button('remove',() => deleteTask(value))); row.append(actions);
      }
      panel.append(row);
    }
    return panel;
  }
  function deleteTask(value) {
    const dialog=node('dialog',null,'atlas-project-dialog'); dialog.dataset.taskDelete='';
    dialog.append(node('h2',t('taskDelete')),node('p',value.name),button('remove',async () => {await apiTask(value,'DELETE');dialog.close();await panels();}),button('cancel',() => dialog.close()));
    dialog.addEventListener('close',() => dialog.remove(),{once:true});root.append(dialog);dialog.showModal();
  }
  function taskDialog(value) {
    const dialog=node('dialog',null,'atlas-project-dialog atlas-project-task-dialog'), form=node('form'); dialog.dataset.taskDialog='';
    const name=node('input'), instruction=node('textarea'), frequency=node('select'), days=node('input'), time=node('input'), picker=zonePicker(value?.schedule.timezone), zone=picker.input, weekday=node('select'), target=node('input'), cap=node('input');
    name.required=true; name.maxLength=120; name.value=value?.name || '';
    instruction.required=true;instruction.maxLength=8000;instruction.rows=4;instruction.value=value?.instruction || '';
    for (const key of ['daily','every','weekly']) frequency.append(new Option(t('taskFrequency_'+key),key));frequency.value=value?.schedule.frequency || 'daily';
    days.type='number';days.min='1';days.max='365';days.value=value?.schedule.days || 3;
    time.type='time';time.required=true;time.value=value?.schedule.time || '09:00';
    for (let i=0;i<7;i++) weekday.append(new Option(new Intl.DateTimeFormat(window.atlasProjectLocale.language(),{weekday:'long',timeZone:'UTC'}).format(new Date(Date.UTC(2026,0,5+i))),i));weekday.value=value?.schedule.weekday ?? 0;
    target.maxLength=240;target.value=value?.target_file || '';target.placeholder='Summary.docx';
    cap.type='number';cap.min='0.01';cap.max='2';cap.step='0.01';cap.required=true;cap.value=value?.daily_cap_eur ?? 0.5;
    const daysField=field('taskDays',days), weekdayField=field('taskWeekday',weekday);
    function cadence() {daysField.hidden=frequency.value!=='every';weekdayField.hidden=frequency.value!=='weekly';}frequency.addEventListener('change',cadence);cadence();
    const submit=node('button',t(value ? 'save' : 'create'));submit.type='submit';
    const actions=node('div',null,'atlas-project-task-actions');actions.append(submit,button('cancel',() => dialog.close()));
    form.append(node('h2',t(value ? 'taskEdit' : 'taskCreate')),field('name',name),field('taskInstruction',instruction),field('taskFrequency',frequency),daysField,weekdayField,field('taskTime',time),field('taskZone',zone),picker.datalist,field('taskTarget',target),field('taskCap',cap),actions);
    form.addEventListener('submit',guarded(async event => {event.preventDefault();submit.disabled=true;try {
      const body={name:name.value.trim(),instruction:instruction.value.trim(),schedule:{frequency:frequency.value,days:Number(days.value),weekday:Number(weekday.value),time:time.value,timezone:zone.value,anchor:value?.schedule.anchor || null},target_file:target.value.trim() || null,enabled:value?.enabled ?? true,daily_cap_eur:Number(cap.value),locale:window.atlasProjectLocale.language()};
      if(value) await apiTask(value,'PUT',body);else await api(base()+'/scheduled-tasks','POST',body);
      dialog.close();await panels();
    } finally {submit.disabled=false;}}));
    dialog.append(form);root.append(dialog);dialog.addEventListener('close',() => dialog.remove(),{once:true});dialog.showModal();name.focus();
  }

  function renderPanels() {
    if (!panelData) return;
    const {instructions,memory,deliverables} = panelData; right.replaceChildren();
    const panels = node('div', null, 'atlas-project-panels'); right.append(panels);
    const instructionsPanel = node('section', null, 'atlas-project-panel'); instructionsPanel.dataset.panel = 'instructions';
    const text = node('textarea'); text.value = instructions.text || ''; text.setAttribute('aria-label',t('instructions')); text.placeholder = t('instructionsPlaceholder'); text.maxLength = 4000;
    const change = button('save', () => saveInstructions(text.value, instructions.version)); change.hidden = true;
    text.addEventListener('input', () => {change.hidden = text.value === (instructions.text || '');});
    instructionsPanel.append(node('h2',t('instructions')),text,change); panels.append(instructionsPanel);
    const filePanel = node('section',null,'atlas-project-panel'); filePanel.dataset.panel = 'files';
    const title = node('div',null,'atlas-project-panel-heading'); title.append(node('h2',t('files')),iconButton('upload','+',() => uploads.click())); filePanel.append(title);
    const drop = node('button',t('dropFiles'),'atlas-project-drop'); drop.type = 'button'; drop.addEventListener('click',() => uploads.click());
    drop.addEventListener('dragover', event => {event.preventDefault(); drop.classList.add('dragging');});
    drop.addEventListener('dragleave', () => drop.classList.remove('dragging'));
    drop.addEventListener('drop',guarded(async event => {event.preventDefault();drop.classList.remove('dragging'); if (!uploads.disabled) await upload([...event.dataTransfer.files]);})); filePanel.append(drop);
    for (const file of files.filter(f => f.id !== projectInfo.instructions_file_id)) {
      const item = deliverables.find(d => d.file_version_id === file.version_id);
      if (item) {const card = fileCard(item); card.append(iconButton('remove','×',() => removeItem('/files/', file, file.relative_path))); filePanel.append(card);continue;}
      const row = node('div',null,'atlas-project-file'); row.dataset.fileId = file.id;
      const open = button('preview',() => previewFile(file)); open.textContent = file.relative_path; open.title = file.relative_path; row.append(open,iconButton('remove','×',() => removeItem('/files/', file, file.relative_path)));
      if (file.origin) row.append(node('p', `${t('Source')}: ${file.origin}`, 'atlas-project-detail'));
      filePanel.append(row);
    }
    // The panel shows the project as it is: each file once, in its current version.
    for (const item of deliverables.filter(d => !files.some(f => f.version_id === d.file_version_id || f.id === d.file_id))) filePanel.append(fileCard(item));
    const repositorySection = node('section',null,'atlas-project-panel'); repositorySection.dataset.panel = 'repository';
    const repositoryHeading = node('div',null,'atlas-project-panel-heading'); repositoryHeading.append(node('h2',t('repository')));
    if (projectInfo.role === 'owner' || projectInfo.role === 'editor') repositoryHeading.append(button('repository',repositoryPanel));
    repositorySection.append(repositoryHeading);
    panels.append(filePanel, repositorySection, scheduledPanel(panelData.scheduled));
    if (memory.length) {
      const memoryPanel = node('section',null,'atlas-project-panel'); memoryPanel.dataset.panel = 'memory'; memoryPanel.append(node('h2',t('memory')));
      for (const entry of memory) { const row = node('div',null,'atlas-project-memory'); row.append(node('p',entry.text),iconButton('remove','×',() => removeItem('/memory/', entry, entry.text))); memoryPanel.append(row); } panels.append(memoryPanel);
    }
    controls();
  }
  function projectURL(value) {
    const url = new URL(value, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith(base() + '/') || url.username || url.password) throw new Error(t('selectionError'));
    return url.href;
  }
  // Source code and data files are shown as they are, in a code block. Rendered as Markdown they lost
  // their indentation and their underscores (__name__ read "name").
  const sourceSuffixes = new Set('py js mjs cjs ts jsx tsx json jsonl css scss sh bash zsh yml yaml toml ini cfg conf sql rb go rs java kt c h cpp hpp cs php swift lua r pl xml csv tsv log env dockerfile makefile gitignore'.split(' '));
  async function previewSource(file, src) {
    const current = generation, response = await request(src);
    const text = await response.text(); checkScope(current);
    await showSource(text, file.relative_path);
  }
  async function showSource(text, title) {
    const longest = Math.max(0, ...(text.match(/`+/g) || []).map(run => run.length));
    const fence = '`'.repeat(Math.max(3, longest + 1));
    await window.atlasSideView.open({ kind:'markdown', content:`${fence}\n${text}\n${fence}`, title, readOnly:true });
  }
  async function previewFile(file) {
    const src = projectURL(base() + '/files/' + file.id + '/content?version=' + file.version_id);
    const suffix = file.relative_path.split('.').pop().toLowerCase();
    if (sourceSuffixes.has(suffix)) { await previewSource(file, src); return; }
    const kind = ({ pdf:'pdf', md:'markdown', markdown:'markdown', html:'html', htm:'html', diff:'diff', patch:'diff', txt:'markdown' })[suffix];
    if (kind) { await window.atlasSideView.open({ kind, src, title:file.relative_path }); return; }
    const item = panelData?.deliverables.find(item => item.file_version_id === file.version_id);
    if (item) { await previewDeliverable(item); return; }
    if (/^(?:png|jpe?g|webp|gif|svg)$/.test(suffix)) { await window.atlasSideView.open({ kind:'image', src, title:file.relative_path }); return; }
    say(t('previewUnavailable'));
    const link = node('a', t('download')); link.href = src; link.download = file.relative_path; notice.append(' ', link);
  }
  async function previewDeliverable(item) {
    // An HTML deliverable is a page or an app: show the file itself in the sandboxed frame. Its
    // derived preview is a text extract, which displayed a fragment of the source instead.
    const produced = files.find(file => file.version_id === item.file_version_id);
    if (produced && /\.html?$/i.test(produced.relative_path)) { await previewFile(produced); return; }
    if (produced && sourceSuffixes.has(produced.relative_path.split('.').pop().toLowerCase())) { await previewFile(produced); return; }
    const src = projectURL(base() + '/deliverables/' + item.id + '/preview'), title = produced?.relative_path || item.relative_path || t('preview');
    if ((item.mime || '').startsWith('image/')) { await window.atlasSideView.open({ kind:'image', src, download:projectURL(item.download_route), title }); return; }
    const current = generation, response = await request(src);
    const type = response.headers.get('content-type') || '';
    if (type.startsWith('application/pdf')) await window.atlasSideView.open({ kind:'pdf', src, title:t('preview') });
    // An HTML deliverable is a page or an app: run it in the sandboxed frame, not as Markdown text.
    else if (type.startsWith('text/html')) { const content = await response.text(); checkScope(current); await window.atlasSideView.open({ kind:'html', content, title:item.relative_path || t('preview') }); }
    // A file of no known format is kept as the text it is: shown as such, never read as Markdown.
    else if (item.mime === 'text/plain' && produced && !/\.txt$/i.test(produced.relative_path)) { const content = await response.text(); checkScope(current); await showSource(content, title); }
    else { const content = await response.text(); checkScope(current); await window.atlasSideView.open({ kind:'markdown', content, title:t('preview'), readOnly:true }); }
  }
  function hostMain() {
    const input = document.querySelector('#chat-input');
    const main = document.querySelector('#chat-container') || input?.closest('main') || input?.closest('#chat');
    if (main) main.dataset.atlasProjectHostMain = '';
    return main;
  }
  const moveLabels = {
    en:{move:'Move to project',newProject:'+ New project',confirm:'This conversation has files. Move it?',failed:'The conversation was not moved; the original was kept.',choose:'Choose a project'},
    fr:{move:'Déplacer vers un projet',newProject:'+ Nouveau projet',confirm:'Cette conversation contient des fichiers. La déplacer ?',failed:'La conversation n’a pas été déplacée ; l’original est conservé.',choose:'Choisissez un projet'},
    de:{move:'In Projekt verschieben',newProject:'+ Neues Projekt',confirm:'Diese Unterhaltung enthält Dateien. Verschieben?',failed:'Die Unterhaltung wurde nicht verschoben; das Original bleibt erhalten.',choose:'Projekt auswählen'},
    es:{move:'Mover al proyecto',newProject:'+ Nuevo proyecto',confirm:'Esta conversación tiene archivos. ¿Moverla?',failed:'La conversación no se movió; se conserva el original.',choose:'Elige un proyecto'},
    it:{move:'Sposta nel progetto',newProject:'+ Nuovo progetto',confirm:'Questa conversazione contiene file. Spostarla?',failed:'La conversazione non è stata spostata; l’originale è conservato.',choose:'Scegli un progetto'}
  };
  const moveText = key => (moveLabels[(window.atlasProjectLocale.language() || 'en').slice(0,2)] || moveLabels.en)[key];
  const nativeChatId = () => (location.pathname.match(/^\/c\/([^/?#]+)$/) || [])[1] || null;
  let pendingMoveMenu = null;
  const sidebarChatId = target => {
    if (!(target instanceof Element) || target.closest('#chat-context-menu-button')) return null;
    const button = target.closest('button');
    if (!button || button.closest('a[href^="/c/"]')) return null;
    for (let row = button.parentElement; row && row !== document.body; row = row.parentElement) {
      if (row.id === 'sidebar') return null;
      const links = row.querySelectorAll('a[href^="/c/"]');
      if (!links.length) continue;
      if (links.length !== 1) return null;
      return decodeURIComponent(new URL(links[0].href).pathname.match(/^\/c\/([^/?#]+)$/)?.[1] || '');
    }
    return null;
  };
  const recordMoveMenuTrigger = event => {
    const target = event.target;
    if (target instanceof Element && target.closest('#chat-context-menu-button')) pendingMoveMenu = {chatId:nativeChatId(),at:Date.now()};
    else {
      const chatId = sidebarChatId(target);
      pendingMoveMenu = chatId ? {chatId,at:Date.now()} : null;
    }
  };
  document.addEventListener('pointerdown', recordMoveMenuTrigger, true);
  // On a phone the native sidebar closes after opening a chat; Atlas entries (projects, a project,
  // its conversations, scheduled tasks) do the same instead of staying over the page they opened.
  const closePhoneSidebar = () => {
    if (!matchMedia('(max-width: 767px)').matches) return;
    const sidebar = document.getElementById('sidebar');
    if (!sidebar || sidebar.getAttribute('aria-hidden') === 'true' || sidebar.getBoundingClientRect().right <= 0) return;
    sidebar.querySelector('button[class*="cursor-[w-resize]"]')?.click();
  };
  document.addEventListener('click', event => {
    if (event.target instanceof Element && event.target.closest('#atlas-project-navigation button:not([aria-label="' + t('newProject') + '"]), #atlas-project-sidebar-list :is(.atlas-project-sidebar-row,.atlas-project-sidebar-all)')) setTimeout(closePhoneSidebar, 0);
  });
  // Atlas dialogs close like the chat's modals: Escape, or a tap that starts and ends on the backdrop
  // (on a phone the move dialog could only be closed with its Cancel button).
  let backdropDown = null;
  const openDialog = () => [...document.querySelectorAll('dialog.atlas-project-dialog[open]')].pop();
  const outside = (dialog, event) => { const r = dialog.getBoundingClientRect(); return event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom; };
  document.addEventListener('keydown', event => { if (event.key !== 'Escape') return; const dialog = openDialog(); if (dialog) { event.preventDefault(); event.stopPropagation(); dialog.close(); } }, true);
  document.addEventListener('pointerdown', event => { const dialog = openDialog(); backdropDown = dialog && event.target === dialog && outside(dialog, event) ? dialog : null; }, true);
  document.addEventListener('click', event => { const dialog = openDialog(); if (dialog && dialog === backdropDown && event.target === dialog && outside(dialog, event)) dialog.close(); backdropDown = null; }, true);
  document.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') recordMoveMenuTrigger(event); }, true);
  function nativeBranch(chat) {
    const history = chat?.chat?.history || chat?.history || {};
    const messages = history.messages || {};
    let current = history.currentId || chat?.chat?.history?.currentId;
    const branch = [];
    while (current && messages[current]) { branch.unshift(messages[current]); current = messages[current].parentId; }
    return branch.filter(message => ['user','assistant','system'].includes(message.role) && typeof message.content === 'string' && message.content.trim());
  }
  function nativeFiles(message, chat) {
    const values = [...(message.files || []), ...(chat.files || [])];
    return [...new Set(values.map(value => typeof value === 'string' ? value : value?.id).filter(value => typeof value === 'string'))];
  }
  function nativeParts(message, chat) {
    const parts = [];
    const pattern = /\[([^\]]+)\]\((\/api\/atlas\/artifacts\/([0-9a-f]{32})\/versions\/(\d+)\/open)#([^)]+)\)/g;
    for (const match of message.content.matchAll(pattern)) {
      const params = new URLSearchParams(match[5]);
      parts.push({type:'artifact_link', artifact:match[3], version:Number(match[4]), title:params.get('title') || match[1], slot:params.get('slot') || 'top'});
    }
    for (const id of nativeFiles(message, chat)) parts.push({type:'file', file_id:id});
    return parts;
  }
  async function importNativeChat(project, chatId) {
    const original = await fetch('/api/v1/chats/' + encodeURIComponent(chatId), {credentials:'same-origin'});
    if (!original.ok) throw Object.assign(new Error('native_chat'), {status:original.status});
    const chat = await original.json(), branch = nativeBranch(chat);
    if (!branch.length || branch.length > 500) throw new Error('native_chat_shape');
    const allFiles = [...new Set(branch.flatMap(message => nativeFiles(message, chat)))];
    if (allFiles.length && !await confirmDialog(moveText('confirm'), null, 'accept')) return;
    const org = hostOrg(), projectBase = `/api/atlas/orgs/${org}/projects/${project.id}`;
    let folders = await list(projectBase + '/folders');
    let folder = folders.find(value => value.locality === 'server' && value.model_use === 'allow' && value.id !== project.deliverables_folder_id);
    if (!folder) { await api(projectBase + '/folders','POST',{name:t('files'),locality:'server',model_use:'allow'}); folders = await list(projectBase + '/folders'); folder = folders.find(value => value.locality === 'server' && value.model_use === 'allow' && value.id !== project.deliverables_folder_id); }
    if (!folder) throw new Error('project_folder');
    const transferred = new Map();
    for (const id of allFiles) {
      const content = await fetch('/api/v1/files/' + encodeURIComponent(id) + '/content',{credentials:'same-origin'});
      if (!content.ok) throw Object.assign(new Error('native_file'), {status:content.status});
      const blob = await content.blob();
      folder = (await list(projectBase + '/folders')).find(value => value.id === folder.id);
      const data = new FormData(); data.append('file', blob, 'attachment-' + id); data.append('path','attachment-' + id); data.append('expected_parent_revision',String(folder.revision));
      const uploaded = await jsonResponse(await request(projectBase + '/files?folder_id=' + folder.id,{method:'POST',body:data}),generation);
      transferred.set(id,uploaded.file.id);
    }
    let previousCreatedAt = 0;
    const messages = branch.map((message,index) => {
      const raw = message.timestamp || message.created_at || Date.now() + index;
      let createdAt = typeof raw === 'number' ? (raw < 1e12 ? raw * 1000 : raw) : Date.parse(raw);
      if (Number.isNaN(createdAt)) createdAt = Date.now() + index;
      if (createdAt <= previousCreatedAt) createdAt = previousCreatedAt + 1;
      previousCreatedAt = createdAt;
      return {role:message.role,content:message.content.trim(),created_at:new Date(createdAt).toISOString(),attachment_file_ids:nativeFiles(message,chat).map(id => transferred.get(id)).filter(Boolean),parts:nativeParts(message,chat).map(part => part.type === 'file' ? {...part, file_id: transferred.get(part.file_id)} : part).filter(part => part.type !== 'file' || part.file_id).map(part => part.type === 'file' ? {type:'file', file_id:transferred.get(part.file_id)} : part).filter(part => part.type !== 'file' || part.file_id)};
    });
    const imported = await api(projectBase + '/conversations/import','POST',{title:(chat.title || branch[0].content).trim().slice(0,120),messages});
    const deleted = await fetch('/api/v1/chats/' + encodeURIComponent(chatId),{method:'DELETE',credentials:'same-origin'});
    if (!deleted.ok) throw Object.assign(new Error('native_delete'), {status:deleted.status});
    location.assign(`/?atlas_projects=1&org=${encodeURIComponent(org)}&project=${encodeURIComponent(project.id)}&conversation=${encodeURIComponent(imported.id)}`);
  }
  async function moveMenu(chatId) {
    if (!chatId) return;
    const org = hostOrg();
    projects = await list(`/api/atlas/orgs/${org}/projects`); projectsOrg = org;
    const editable = projects.filter(project => !project.hidden && (!project.shared_with_me || project.role === 'owner' || project.role === 'editor'));
    const recent = editable.sort((a,b)=>(Date.parse(b.updated_at)||0)-(Date.parse(a.updated_at)||0));
    const chooseProject = project => importNativeChat(project, chatId);
    const createAndMove = async () => {
      return nameDialog('newProject', async name => {
      try {
        const project = await api(`/api/atlas/orgs/${org}/projects`, 'POST', {name, instructions:'', default_action:'chat'});
        await importNativeChat(project, chatId);
      } catch (error) {
        if (error.status !== 429) throw error;
        const advice = node('p', t('quotaProjectAdvice'));
        root.append(advice, button('viewProjects', () => choose({org})));
      }
      });
    };
    const projectControls = target => {
      const form = node('form', null, 'atlas-project-move-form');
      if (recent.length > 8) {
        const search = node('input'); search.type = 'search'; search.placeholder = t('searchProjects');
        search.addEventListener('input', () => {
          const value = search.value.trim().toLowerCase();
          for (const child of [...form.children]) if (child.dataset.projectId) child.hidden = !!value && !child.textContent.toLowerCase().includes(value);
        });
        form.append(search);
      }
      for (const project of recent) {
        const item = node('button', project.name); item.type = 'button'; item.dataset.projectId = project.id;
        item.addEventListener('click', guarded(() => chooseProject(project))); form.append(item);
      }
      const create = node('button', moveText('newProject')); create.type = 'button';
      create.addEventListener('click', guarded(() => {
        if (target.tagName === 'DIALOG') target.close(); else target.remove();
        return createAndMove();
      })); form.append(create);
      target.append(form);
    };
    if (window.innerWidth <= 480) {
      const dialog = node('dialog',null,'atlas-project-dialog atlas-project-move-dialog');
      dialog.append(node('h2', moveText('choose'))); projectControls(dialog);
      const cancel = button('cancel', () => dialog.close()); dialog.append(cancel);
      dialog.addEventListener('close', () => dialog.remove(), {once:true}); document.body.append(dialog); dialog.showModal();
      // Opening the list does not focus its search field: on a phone that raised the keyboard over the projects.
      dialog.tabIndex = -1; dialog.focus();
      return;
    }
    const panel = node('div', null, 'atlas-project-move-menu');
    panel.setAttribute('role', 'menu'); panel.append(node('h2', moveText('choose'))); projectControls(panel);
    document.body.append(panel);
    const rect = panel.getBoundingClientRect(), itemRect = document.querySelector('[data-atlas-move-project]')?.getBoundingClientRect();
    if (itemRect) {
      panel.style.left = Math.max(8, Math.min(itemRect.right + 4, window.innerWidth - rect.width - 8)) + 'px';
      panel.style.top = Math.max(8, Math.min(itemRect.bottom + 4, window.innerHeight - rect.height - 8)) + 'px';
    }
    const close = event => { if (!panel.contains(event.target) && !event.target.closest?.('[data-atlas-move-project]')) { panel.remove(); document.removeEventListener('click', close, true); } };
    setTimeout(() => document.addEventListener('click', close, true), 0);
  }
  // Native menu entries that the bundled Open WebUI locales leave in English.
  const nativeLabels = {'Mark as unread': {fr:'Marquer comme non lu', de:'Als ungelesen markieren', es:'Marcar como no leído', it:'Segna come non letto'}};
  function translateNativeMenus() {
    const language = window.atlasProjectLocale?.language?.();
    if (!language || language === 'en') return;
    for (const menu of document.querySelectorAll('.app-dropdown-menu,[role=menu]')) {
      const walker = document.createTreeWalker(menu, NodeFilter.SHOW_TEXT);
      for (let text = walker.nextNode(); text; text = walker.nextNode()) {
        const label = nativeLabels[text.nodeValue.trim()]?.[language];
        if (label) text.nodeValue = text.nodeValue.replace(text.nodeValue.trim(), label);
      }
    }
  }
  function installMoveMenuItems() {
    translateNativeMenus();
    if (owned || !identity || !hostOrg()) return;
    if (!pendingMoveMenu || Date.now() - pendingMoveMenu.at >= 1500) return;
    for (const menu of document.querySelectorAll('.app-dropdown-menu')) {
      if (menu.querySelector('[data-atlas-move-project]')) continue;
      const chatId = pendingMoveMenu.chatId;
      // Same look as the native entries beside it: their classes, an icon of the same size, the label in the same wrapper.
      const sample = [...menu.querySelectorAll('button,[role=menuitem]')].find(entry => entry.querySelector('svg'));
      const item = node('button', null, sample?.className || ''); item.type = 'button'; item.dataset.atlasMoveProject = '';
      const icon = document.createElementNS('http://www.w3.org/2000/svg','svg');
      icon.setAttribute('viewBox','0 0 24 24'); icon.setAttribute('fill','none'); icon.setAttribute('stroke','currentColor'); icon.setAttribute('stroke-width','1.5'); icon.setAttribute('aria-hidden','true');
      icon.setAttribute('class', sample?.querySelector('svg')?.getAttribute('class') || 'size-4');
      const path = document.createElementNS('http://www.w3.org/2000/svg','path'); path.setAttribute('stroke-linecap','round'); path.setAttribute('stroke-linejoin','round');
      path.setAttribute('d','M2.25 12.75V12A2.25 2.25 0 0 1 4.5 9.75h15A2.25 2.25 0 0 1 21.75 12v.75m-8.69-6.44-2.12-2.12a1.5 1.5 0 0 0-1.061-.44H4.5A2.25 2.25 0 0 0 2.25 6v12a2.25 2.25 0 0 0 2.25 2.25h15A2.25 2.25 0 0 0 21.75 18V9a2.25 2.25 0 0 0-2.25-2.25h-5.379a1.5 1.5 0 0 1-1.06-.44Z');
      icon.append(path);
      const label = node('div', moveText('move'), sample?.querySelector('svg + div, div')?.className || '');
      item.append(icon, label);
      item.addEventListener('click', guarded(() => moveMenu(chatId))); menu.append(item);
      pendingMoveMenu = null;
      break;
    }
  }
  // Project actions from the chat sidebar: the same requests as the project page and cards, usable while a chat is open
  // (no project view mounted), so they refresh the sidebar and only re-route a project view that shows the changed project.
  const projectPath = project => `/api/atlas/orgs/${hostOrg()}/projects/${project.id}`;
  function sidebarProjectActions(project) {
    const actions = [];
    if (project.role !== 'viewer') actions.push(['rename', () => renameSidebarProject(project)]);
    if (project.role === 'owner' || !project.role) actions.push(['archive', () => archiveSidebarProject(project)], ['deleteProject', () => deleteSidebarProject(project)]);
    return actions;
  }
  async function afterSidebarChange(project) {
    if (root?.isConnected && center && (scope.project === project.id || root.dataset.view === 'projects')) { await choose({org:scope.org}); return; }
    if (owned && left) navigation();
    installNavigation();
  }
  function renameSidebarProject(project) {
    return nameDialog('renameProject', async name => {
      const value = await jsonResponse(await request(projectPath(project), {method:'PATCH', headers:{'If-Match':`"${project.revision}"`}, body:{name}}), generation);
      projects = projects.map(item => item.id === value.id ? {...item, ...value} : item);
      if (projectInfo?.id === value.id) projectInfo = {...projectInfo, ...value};
      if (root?.isConnected && center && scope.project === value.id) projectHeading();
      if (owned && left) navigation();
      installNavigation();
    }, project.name);
  }
  async function archiveSidebarProject(project) {
    if (!await confirmDialog(t('confirmArchiveProject'), project.name, 'archive')) return;
    const value = await jsonResponse(await request(projectPath(project), {method:'PATCH', headers:{'If-Match':`"${project.revision}"`}, body:{state:'archived'}}), generation);
    projects = projects.map(item => item.id === value.id ? {...item, ...value} : item);
    await afterSidebarChange(project);
  }
  async function deleteSidebarProject(project) {
    if (!await confirmDialog(t('confirmDeleteProject'), project.name, 'deleteProject')) return;
    await request(projectPath(project), {method:'DELETE', headers:{'If-Match':`"${project.revision}"`}});
    projects = projects.filter(item => item.id !== project.id); projectSummaries.clear();
    await afterSidebarChange(project);
  }
  // The "..." control and its menu follow Open WebUI's chat rows: shown on hover or focus, a small menu under the control.
  let rowMenu = null;
  function closeRowMenu() {
    if (!rowMenu) return;
    const {trigger, panel, outside, key} = rowMenu; rowMenu = null;
    trigger.setAttribute('aria-expanded', 'false'); panel.remove();
    document.removeEventListener('pointerdown', outside, true); document.removeEventListener('keydown', key, true);
  }
  function openRowMenu(trigger, actions) {
    const reopened = rowMenu?.trigger === trigger; closeRowMenu(); if (reopened) return;
    const panel = node('div', null, 'atlas-project-row-menu'); panel.setAttribute('role', 'menu');
    for (const [key, action] of actions) {
      const entry = node('button', t(key)); entry.type = 'button'; entry.setAttribute('role', 'menuitem');
      entry.addEventListener('click', guarded(async () => { closeRowMenu(); await action(); }));
      panel.append(entry);
    }
    document.body.append(panel);
    const box = trigger.getBoundingClientRect(), size = panel.getBoundingClientRect();
    panel.style.left = Math.max(8, Math.min(box.left, innerWidth - size.width - 8)) + 'px';
    panel.style.top = (box.bottom + 4 + size.height <= innerHeight - 8 ? box.bottom + 4 : Math.max(8, box.top - size.height - 4)) + 'px';
    const outside = event => { if (!panel.contains(event.target) && !trigger.contains(event.target)) closeRowMenu(); };
    const key = event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeRowMenu(); trigger.focus(); } };
    document.addEventListener('pointerdown', outside, true); document.addEventListener('keydown', key, true);
    rowMenu = {trigger, panel, outside, key}; trigger.setAttribute('aria-expanded', 'true'); panel.querySelector('button')?.focus();
  }
  function rowMenuButton(name, actions) {
    const control = node('button', null, 'atlas-project-sidebar-menu-button'); control.type = 'button';
    control.setAttribute('aria-label', `${t('projectActions')}: ${name}`); control.title = t('projectActions');
    control.setAttribute('aria-haspopup', 'menu'); control.setAttribute('aria-expanded', 'false');
    const icon = document.createElementNS('http://www.w3.org/2000/svg','svg'); icon.setAttribute('viewBox','0 0 24 24'); icon.setAttribute('fill','currentColor'); icon.setAttribute('width','16'); icon.setAttribute('height','16'); icon.setAttribute('aria-hidden','true');
    for (const x of [5, 12, 19]) { const dot = document.createElementNS('http://www.w3.org/2000/svg','circle'); dot.setAttribute('cx', String(x)); dot.setAttribute('cy', '12'); dot.setAttribute('r', '1.6'); icon.append(dot); }
    control.append(icon);
    control.addEventListener('click', event => { event.stopPropagation(); openRowMenu(control, actions); });
    return control;
  }
  function installNavigation() {
    if (owned || !identity || /^\/(auth|admin)/.test(location.pathname)) return;
    const sidebar = document.querySelector('#pinned-menu-items-list') || document.querySelector('#sidebar');
    if (!sidebar) return;
    if (!document.getElementById('atlas-project-entry')) {
      const row = node('div',null,'atlas-project-nav-row'); row.id = 'atlas-project-navigation';
      const entry = button('projects',() => openView({org:hostOrg() || memberships[0]?.org_id})); entry.id = 'atlas-project-entry';
      row.append(entry,iconButton('newProject','+',createProject),button('taskHeading',() => { taskOrigin = root?.isConnected && scope?.project ? scope.project : null; return openView({org:hostOrg() || memberships[0]?.org_id,tasks:true}); }));
      if (supervised) row.append(supervisorEntry());
      const anchor = sidebar.id === 'pinned-menu-items-list' ? null : sidebar.querySelector('a[href="/notes"],a[href="/workspace"],a[href="/"]');
      if (anchor) (anchor.parentElement === sidebar ? anchor : anchor.parentElement).insertAdjacentElement('afterend',row); else sidebar.prepend(row);
    }
    // The eight most recent active projects, and always the open one (it carries the current conversation).
    const listedProjects = projects.filter(value => !value.hidden && value.state !== 'archived').sort((a,b) => (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0)).slice(0,8);
    const openProject = projects.find(value => value.id === scope?.project);
    if (openProject && !listedProjects.includes(openProject)) listedProjects.push(openProject);
    // Shown on every page once the organization's projects are read, the project view open or not: a reload of an
    // ordinary chat used to leave it out until the projects page was visited (the list was only read there).
    const org = hostOrg(), shown = Boolean(org && projectsOrg === org && projects.length);
    const signature = JSON.stringify({
      org,
      projects: listedProjects.map(value => [value.id, value.name, value.revision, value.role]),
      project: scope?.project,
      conversations: conversations.map(value => [value.id, shortTitle(value.title)]),
      conversation: scope?.conversation
    });
    const previous = document.getElementById('atlas-project-sidebar-list');
    if (shown && (!previous || previous.dataset.signature !== signature)) {
      previous?.remove();
      const list = node('section', null, 'atlas-project-host-projects'); list.id = 'atlas-project-sidebar-list';
      list.dataset.signature = signature;
      list.append(node('h2', t('projects')));
      for (const value of listedProjects) {
        // A project row is an Open WebUI sidebar row: the selected pill when its page is open, a "..." menu on hover.
        const item = node('div', null, 'atlas-project-sidebar-item');
        const row = node('button', value.name, 'atlas-project-sidebar-row'); row.type = 'button'; row.dataset.sidebarProject = value.id;
        // With one of its conversations open, the project is the current location, not the current page.
        if (value.id === scope?.project) row.setAttribute('aria-current', scope.conversation ? 'true' : 'page');
        row.addEventListener('click', guarded(() => openView({org,project:value.id}))); item.append(row);
        const actions = sidebarProjectActions(value);
        if (actions.length) item.append(rowMenuButton(value.name, actions));
        list.append(item);
        if (value.id === scope?.project) for (const conversation of conversations) {
          const chat = node('button', shortTitle(conversation.title), 'atlas-project-sidebar-row atlas-project-host-conversation'); chat.type = 'button';
          if (conversation.id === scope.conversation) chat.setAttribute('aria-current','page');
          chat.addEventListener('click', guarded(() => openView({org,project:value.id,conversation:conversation.id}))); list.append(chat);
        }
      }
      list.append(button('allProjects', () => openView({org}), 'atlas-project-sidebar-all'));
      document.getElementById('atlas-project-navigation')?.insertAdjacentElement('afterend', list);
    } else if (previous && !shown) {
      previous.remove();
    }
    if (!document.body.classList.contains('atlas-project-enabled')) document.body.classList.add('atlas-project-enabled');
    const rail = document.querySelector('#sidebar');
    if (sidebar.id === 'pinned-menu-items-list' && rail && !rail.querySelector('[data-project-rail]')) {
      const entry = iconButton('projects','', () => openView({org:hostOrg() || memberships[0]?.org_id})); entry.dataset.projectRail = ''; entry.innerHTML = '<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" width="18" height="18" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M2.25 12.75V12A2.25 2.25 0 0 1 4.5 9.75h15A2.25 2.25 0 0 1 21.75 12v.75m-8.69-6.44-2.12-2.12a1.5 1.5 0 0 0-1.061-.44H4.5A2.25 2.25 0 0 0 2.25 6v12a2.25 2.25 0 0 0 2.25 2.25h15A2.25 2.25 0 0 0 21.75 18V9a2.25 2.25 0 0 0-2.25-2.25h-5.379a1.5 1.5 0 0 1-1.06-.44Z"/></svg>'; /* Same place as in the open sidebar: under search, not at the bottom (owner report 2026-11-09). */ const newChat = rail.querySelector('a[aria-label]'); const search = newChat && [...rail.querySelectorAll('button[aria-label]')].find(button => newChat.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING); if (search) { let item = search; while (item.parentElement && item.parentElement !== rail) { const style = getComputedStyle(item.parentElement); if (style.display === 'block' || (style.display.includes('flex') && style.flexDirection.startsWith('column'))) break; item = item.parentElement; } item.insertAdjacentElement('afterend', entry); } else rail.append(entry);
      new ResizeObserver(entries => {entry.hidden = entries[0].contentRect.width > 100;}).observe(rail);
    }
    // The folders header row, not only the toggle's parent: Open WebUI 0.13 wraps the toggle in a heading, which left the "+" alone in the row.
    document.querySelectorAll('[aria-controls="sidebar-folders-content"]').forEach(control => {let row = control.parentElement; while (row?.parentElement && row.children.length === 1) row = row.parentElement; if (row && !row.hidden) row.hidden = true;});
    const title = document.title.replace(/Atlas \(Open WebUI\)|Open WebUI/g,'Atlas');
    if (document.title !== title) document.title = title;
    installMoveMenuItems();
    if (root?.isConnected && !owned) {
      const main = hostMain();
      if (main) {
        const align = () => {if (root?.isConnected) root.style.left = Math.max(0,main.getBoundingClientRect().left) + 'px';};
        if (observedHost !== main) {
          hostResize?.disconnect(); observedHost = main;
          hostResize = new ResizeObserver(align); hostResize.observe(main);
        }
        align();
      }
    }
  }
  async function adminEntry() {
    if (!location.pathname.startsWith('/admin/settings') || document.getElementById('atlas-project-admin')) return;
    lifecycle = new AbortController();
    const me = await api('/api/atlas/me');
    memberships = me.memberships.filter(m => m.role === 'admin');
    if (!memberships.length) return;
    scope = {org:memberships[0].org_id};
    projects = await list(`/api/atlas/orgs/${scope.org}/projects`);
    root = node('div',null,'atlas-project-admin'); root.id = 'atlas-project-admin';
    root.append(button('Remote targets',runnerAdmin));
    (document.querySelector('#main-content') || document.body).append(root);
  }
  async function runnerAdmin() {
    const current = generation, orgBase = `/api/atlas/orgs/${scope.org}/runner-targets`;
    const dialog = node('dialog', null, 'atlas-project-dialog'), panel = node('section'), form = node('form');
    dialog.dataset.runnerAdmin = ''; panel.append(node('h2', t("Remote execution targets")));
    panel.append(node('p', t("Register a dedicated Linux or macOS account. Host key fingerprints must be verified independently. Private keys stay in the runner broker.")));
    const entries = node('div'), status = node('p'); status.setAttribute('role', 'status');
    async function reload() {
      const targets = await api(orgBase); checkScope(current); entries.replaceChildren();
      for (const target of targets.items) {
        const row = node('section'); row.append(node('strong', target.name), node('p', `${target.os} · ${target.permission_mode} · ${target.status}`));
        const probe = node('button', t("Probe")); probe.type = 'button'; probe.addEventListener('click', guarded(async () => { const result = await api(`${orgBase}/${target.id}/probe`, 'POST', {}); status.textContent = JSON.stringify(result.last_probe); await reload(); })); row.append(probe);
        for (const enabled of [true, false]) { const grant = node('button', t(enabled ? 'Grant to this project' : 'Revoke from this project')); grant.type = 'button'; grant.disabled = !scope.project; grant.addEventListener('click', guarded(async () => { await api(base() + `/runner-targets/${target.id}/grant`, 'PUT', { enabled }); status.textContent = t(enabled ? 'Target granted to this project.' : 'Grant and egress permission revoked.'); })); row.append(grant); }
        const audit = node('button', t("Command audit")); audit.type = 'button'; audit.disabled = !scope.project; audit.addEventListener('click', guarded(async () => { const result = await api(base() + `/runner-targets/${target.id}/commands`); const detail = node('pre', JSON.stringify(result.items, null, 2)); row.append(detail); })); row.append(audit);
        const mode = node('select'); for (const value of ['ask','rules','auto']) mode.append(new Option(t(value), value)); mode.value = target.permission_mode; mode.setAttribute('aria-label', `${t('Permission mode')}: ${target.name}`);
        mode.addEventListener('change', guarded(async () => {
          const fields = ['name','os','arch','shell','host','port','user','work_root','credential_ref','credential_fingerprint','host_key_fingerprints','jump_target_id','capabilities','permission_mode','allow_rules','deny_rules','sensitive_rules','max_parallel_sessions','disk_quota_bytes','monthly_minutes','same_locality'];
          const body = Object.fromEntries(fields.map(key => [key, key === 'permission_mode' ? mode.value : target[key]]));
          await request(`${orgBase}/${target.id}`, { method:'PUT', headers:{'If-Match':`"${target.revision}"`}, body }); await api(`${orgBase}/${target.id}/probe`, 'POST', {}); await reload();
        })); row.append(mode); entries.append(row);
      }
    }
    const controls = {};
    for (const [key, label, value] of [['name','Name',''],['host','Host',''],['port','SSH port','22'],['user','SSH user','runner'],['work_root','Working root','/home/runner/work'],['host_key_fingerprints','Pinned host key SHA256 fingerprints (one per line)',''],['credential_ref','Credential reference',''],['credential_fingerprint','Credential public key fingerprint',''],['allow_rules','Allow command rules (one per line)','make *\npython3 -m unittest *'],['deny_rules','Deny command rules (one per line)','sudo *']]) {
      const input = node(key.endsWith('rules') || key === 'host_key_fingerprints' ? 'textarea' : 'input'); input.name = key; input.value = value; input.setAttribute('aria-label', t(label)); if (!key.endsWith('rules')) input.required = true;
      const labelNode = node('label', t(label)); labelNode.append(input); form.append(labelNode); controls[key] = input;
    }
    const targetOS = node('select'); targetOS.name = 'os'; targetOS.setAttribute('aria-label',t('Target operating system')); for (const os of ['linux','macos']) targetOS.append(new Option(os,os)); form.append(targetOS);
    const permission = node('select'); permission.name = 'permission_mode'; permission.setAttribute('aria-label',t('Permission mode')); for (const mode of ['rules','ask','auto']) permission.append(new Option(t(mode),mode)); form.append(permission);
    const publicKey = node('pre'), generate = node('button', t("Generate a key pair")); generate.type = 'button';
    generate.addEventListener('click', guarded(async () => { generate.disabled = true; try { const key = await api(orgBase + '/credentials', 'POST', {}); controls.credential_ref.value = key.credential_ref; controls.credential_fingerprint.value = key.fingerprint; publicKey.textContent = `${t('Install this public key in the target account. It is shown once:')}\n${key.public_key}\n${key.fingerprint}`; } finally { generate.disabled = false; } }));
    const submit = node('button', t("Register target")); submit.type = 'submit';
    form.addEventListener('submit', guarded(async event => {
      event.preventDefault(); submit.disabled = true;
      try { const value = Object.fromEntries(Object.entries(controls).map(([key, control]) => [key, control.value.trim()])); value.port = Number(value.port); for (const key of ['allow_rules','deny_rules','host_key_fingerprints']) value[key] = value[key].split('\n').map(s => s.trim()).filter(Boolean); value.permission_mode = permission.value; value.os = targetOS.value;
        const target = await api(orgBase, 'POST', value); const probed = await api(`${orgBase}/${target.id}/probe`, 'POST', {}); status.textContent = JSON.stringify(probed.last_probe); await reload();
      } finally { submit.disabled = false; }
    }));
    form.append(generate, publicKey, submit); panel.append(picker('project',projects,scope.project,async project => {scope.project = project; await reload();}), entries, form, status, button('close', () => dialog.close())); dialog.append(panel); root.append(dialog); dialog.addEventListener('close', () => { publicKey.textContent = ''; dialog.remove(); }, {once:true}); dialog.showModal(); await reload();
  }

  async function repositoryPanel() {
    const current = generation;
    const dialog = node('dialog', null, 'atlas-project-dialog'), panel = node('section');
    dialog.dataset.repositoryPanel = '';
    panel.append(node('h2', t('repository')));
    const status = node('p'); status.setAttribute('role', 'status');
    const form = node('form');
    const connector = node('select'); connector.name = 'connector_id'; connector.required = true;
    const folder = node('select'); folder.name = 'folder_id'; folder.required = true;
    for (const [key, control] of [['Connector', connector], ['Folder', folder]]) form.append(field(key, control));
    const issue = node('button', t('Approve import')); issue.type = 'submit'; form.append(issue);
    const cancel = node('button', t('cancel')); cancel.type = 'button'; cancel.addEventListener('click', () => dialog.close()); form.append(cancel);
    const approvalCard = node('section'); let connectors = [];
    panel.append(form, status, approvalCard);
    async function reload() {
      let repositories; [repositories, connectors] = await Promise.all([list(base() + '/repositories'), list(base() + '/repositories/connectors')]); checkScope(current);
      connector.replaceChildren();
      for (const item of connectors) connector.append(new Option(item.repository, item.id));
      folder.replaceChildren();
      for (const item of folders.filter(value => value.locality === 'server' && value.model_use === 'allow')) folder.append(new Option(item.name, item.id));
      approvalCard.replaceChildren();
      for (const repository of repositories) {
        const row = node('article'); row.dataset.repositoryId = repository.id;
        row.append(node('strong', repository.remote_ref || repository.name || repository.id), node('p', `${t('Branch')}: ${repository.branch || t('unknown')}`, 'atlas-project-detail'));
        approvalCard.append(row);
      }
    }
    form.addEventListener('submit', guarded(async event => {
      event.preventDefault(); issue.disabled = true; status.textContent = t('loading');
      try {
        const data = Object.fromEntries(new FormData(form));
        const selected = connectors.find(item => item.id === data.connector_id); data.remote_ref = selected?.remote_ref;
        const approval = await api(base() + '/repositories/import-approvals', 'POST', data); checkScope(current);
        const card = node('article'); card.dataset.importApproval = approval.id;
        card.append(node('h3', t('Import approval')), node('p', `${t('repository')}: ${selected?.repository || data.connector_id}`), node('p', `${t('Branch')}: ${approval.branch || t('unknown')}`), node('p', `${t('files')}: ${approval.paths.length}`));
        const approve = node('button', t('accept')); approve.type = 'button';
        approve.addEventListener('click', guarded(async () => {
          approve.disabled = cancel.disabled = true;
          try { await api(base() + '/repositories', 'POST', {...data, approval_id: approval.id}); status.textContent = t('Saved'); dialog.close(); [files, folders] = await Promise.all([list(base() + '/files'), list(base() + '/folders')]); await panels(); }
          catch (error) { approve.disabled = cancel.disabled = false; throw error; }
        }));
        card.append(approve, cancel); approvalCard.replaceChildren(card); status.textContent = '';
      } catch (error) {
        const key = error.status === 403 ? 'connectorNotAllowed' : error.status === 409 ? 'revisionConflict' : error.status >= 502 ? 'forgeUnavailable' : 'failure';
        status.textContent = t(key); throw error;
      } finally { issue.disabled = false; }
    }));
    dialog.append(panel); root.append(dialog); dialog.addEventListener('close', () => dialog.remove(), {once: true}); dialog.showModal(); connector.focus();
    await reload();
  }
  async function boot() {
    if (location.pathname.startsWith('/admin/settings')) {try {await adminEntry();} catch(error) {showFailure(error);} return;}
    if (/^\/(auth|admin)/.test(location.pathname)) return;
    if (booting) return; booting = true;
    try {
      // Both identities are read together: in sequence they delayed the project page by a round trip.
      const [me, host] = await identityReads();
      if (!me.ok) {if (projectRoute()) throw Object.assign(new Error(`${t('failure')} (${me.status})`), {status:me.status}); pendingState(false); return;}
      const mine = await me.json(); memberships = mine.memberships; supervised = Boolean(mine.capabilities?.supervisor);
      if (!scope && memberships[0]?.org_id) scope = {org: memberships[0].org_id};
      if (!memberships.some(m => m.org_id === homeOrg)) homeOrg = memberships.some(m => m.org_id === scope?.org) ? scope.org : memberships[0]?.org_id || '';
      if (!host.ok) {if (!owned && !selections().has('project')) { pendingState(false); return; } throw new Error(t('signIn'));}
      identity = (await host.json()).id; if (!identity) throw new Error(t('signIn'));
      document.getElementById('atlas-project-failure')?.remove();
      for (let i = sessionStorage.length - 1; i >= 0; i--) { const key = sessionStorage.key(i); if (key.startsWith('atlas-project:') && key !== storageKey()) sessionStorage.removeItem(key); }
      // Unsent messages kept for another account do not stay in this browser.
      for (let i = localStorage.length - 1; i >= 0; i--) { const key = localStorage.key(i); if (key.startsWith('atlas-project-unsent:') && key !== unsentKey()) localStorage.removeItem(key); }
      installNavigation(); if (supervised) readSupervision();
      if (owned || selections().has('project') || selections().has('tasks') || selections().has('supervisor') || selections().has('atlas_projects')) await mount(); else loadSidebarProjects();
    } catch(error) {showFailure(error);} finally {booting = false;}
  }
  // The sidebar's project list on an ordinary chat page: read once per page load, outside the project view's
  // request generation (a route change during the read would otherwise drop it). A network error or a 5xx
  // is retried twice; the project view, when it opens, reads the same list and makes this one moot.
  async function loadSidebarProjects() {
    for (let attempt = 0; attempt < 3; attempt++) {
      const org = hostOrg();
      if (!uuid(org) || projectsOrg === org) return;
      try {
        const items = []; let cursor = null;
        do {
          const response = await fetch(`/api/atlas/orgs/${org}/projects` + (cursor ? '?cursor=' + encodeURIComponent(cursor) : ''), {credentials:'same-origin', signal:AbortSignal.timeout(30000)});
          if (!response.ok) throw Object.assign(new Error(String(response.status)), {status:response.status});
          const page = await response.json(); items.push(...page.items); cursor = page.next_cursor;
        } while (cursor);
        if (projectsOrg !== org && hostOrg() === org) { projects = items; projectsOrg = org; installNavigation(); }
        return;
      } catch (error) {
        if (error.status && error.status < 500) return;
        await new Promise(resolve => setTimeout(resolve, 1500 * (attempt + 1)));
      }
    }
  }
  // A project page opened while the service is briefly unreachable (a network error or a 5xx on these two
  // reads, seen once right after a move) retries twice before reporting; the reads change nothing.
  async function identityReads() {
    for (let attempt = 0; ; attempt++) {
      try {
        const reads = await Promise.all([fetch('/api/atlas/me', {credentials:'same-origin'}), fetch('/api/v1/auths/', {credentials:'same-origin'})]);
        if (attempt < 2 && projectRoute() && reads.some(read => read.status >= 500)) throw Object.assign(new Error('transient'), {transient:true});
        return reads;
      } catch (error) {
        if (attempt >= 2 || !projectRoute() || !(error instanceof TypeError || error.transient)) throw error;
        await new Promise(resolve => setTimeout(resolve, 1500 * (attempt + 1)));
      }
    }
  }
  const projectRoute = () => owned || selections().has('project') || selections().has('tasks') || selections().has('supervisor') || selections().has('atlas_projects');
  // A project address shows its loading state as soon as this script runs, before the chat shell has
  // finished starting (the pane stayed empty for seconds); the project view replaces it once mounted.
  function pendingState(show) {
    document.getElementById('atlas-project-pending')?.remove();
    if (!show) return;
    const pending = node('div', null, 'atlas-project-pending'); pending.id = 'atlas-project-pending'; pending.append(loadingState());
    document.body.append(pending);
  }
  function showFailure(error) {
    pendingState(false); cleanup(); root?.remove(); document.getElementById('atlas-project-failure')?.remove();
    const warning = node('aside','','atlas-project-failure'); errorNotice(warning,error,'shellFailure'); warning.id = 'atlas-project-failure'; warning.setAttribute('role','alert');
    warning.append(button('close',() => warning.remove())); document.body.append(warning);
  }
  // Opens the project view on a selection: from a chat page (view not mounted) the view starts on it directly.
  const openView = value => root?.isConnected ? choose(value) : mount(value);
  async function mount(initial = null) {
    if (root?.isConnected) return;
    root = node('section',null,'atlas-project'); root.id = 'atlas-project'; root.lang = window.atlasProjectLocale.language(); root.setAttribute('aria-label',t('projects')); root.dataset.owned = String(owned);
    left = node('nav',null,'atlas-project-left'); left.setAttribute('aria-label',t('projects'));
    center = node('main',null,'atlas-project-center'); right = node('aside',null,'atlas-project-right'); right.setAttribute('aria-label',t('context'));
    notice = node('div','','atlas-project-notice'); notice.setAttribute('role','status');
    const mobile = node('header',null,'atlas-project-mobile-header');
    const home = button('ordinary',ordinary), logo = node('img'); logo.src = '/static/atlas/brand/svg/atlas-logotype.svg'; logo.alt = 'Atlas'; home.replaceChildren(logo);
    // Same sidebar button as the chat header on a phone: the project view otherwise had no way to the conversations.
    const toggle = document.getElementById('sidebar-toggle-button');
    const menu = node('button', null, 'atlas-project-sidebar-open'); menu.type = 'button';
    menu.setAttribute('aria-label', toggle?.getAttribute('aria-label') || t('projects'));
    const icon = document.createElementNS('http://www.w3.org/2000/svg','svg'); icon.setAttribute('viewBox','0 0 24 24'); icon.setAttribute('fill','none'); icon.setAttribute('stroke','currentColor'); icon.setAttribute('stroke-width','1.6'); icon.setAttribute('width','22'); icon.setAttribute('height','22'); icon.setAttribute('aria-hidden','true');
    const frame = document.createElementNS('http://www.w3.org/2000/svg','rect'); frame.setAttribute('x','3.5'); frame.setAttribute('y','4.5'); frame.setAttribute('width','17'); frame.setAttribute('height','15'); frame.setAttribute('rx','3');
    const rail = document.createElementNS('http://www.w3.org/2000/svg','path'); rail.setAttribute('d','M9 4.5v15');
    icon.append(frame, rail); menu.append(icon);
    menu.addEventListener('click', () => document.getElementById('sidebar-toggle-button')?.click());
    mobile.append(menu,home,button('projects',() => choose({org:scope.org})));
    root.append(mobile,left,center,right,notice); document.body.append(root); pendingState(false);
    const side = document.getElementById('atlas-side-view');
    if (side) {sideResize = new ResizeObserver(() => root.style.setProperty('--atlas-side-width',side.getBoundingClientRect().width+'px')); sideResize.observe(side);}
    const q = selections(); const value = initial || {org:q.get('org') || memberships[0]?.org_id,project:q.get('project'),conversation:q.get('conversation'),session:q.get('session'),tasks:q.get('tasks') === 'true',supervisor:q.get('supervisor') === 'true'};
    try {await choose(value); installNavigation();} catch(error) {if (error.name !== 'AbortError') showFailure(error);}
  }
  let route = location.pathname;
  const watch = new MutationObserver(() => {
    installNavigation();
    installMoveMenuItems();
    if (!identity && !booting && document.querySelector('#chat-input')) boot();
    if (location.pathname !== route) {
      const prior = route; route = location.pathname; cleanup(); root?.remove();
      if (route.startsWith('/admin/settings')) guarded(adminEntry)();
      if (/^\/(auth|admin)/.test(prior) && !/^\/(auth|admin)/.test(route)) boot();
      // Signing out may hand the page to another account: its projects are read again after the next sign-in.
      if (/^\/(auth|admin)/.test(route)) { pendingState(false); if (identity) sessionStorage.removeItem(storageKey()); homeOrg = projectsOrg = ''; projects = []; document.getElementById('atlas-project-navigation')?.remove(); document.getElementById('atlas-project-sidebar-list')?.remove(); }
    }
  });
  window.addEventListener('popstate', () => { cleanup(); root?.remove(); if (owned || selections().has('project') || selections().has('tasks') || selections().has('supervisor') || selections().has('atlas_projects')) guarded(mount)(); });
  document.addEventListener('click', event => {const link = event.target.closest?.('#sidebar a, a#sidebar-new-chat-button, #pinned-menu-items-list a'); if (link && root?.isConnected) ordinary();});
  window.addEventListener('resize', installNavigation);
  window.addEventListener('pagehide', cleanup);
  const start = () => { if (projectRoute() && !/^\/(auth|admin)/.test(location.pathname)) pendingState(true); watch.observe(document.body, { childList: true, subtree: true }); boot(); };
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', start, { once: true }) : start();
})();
