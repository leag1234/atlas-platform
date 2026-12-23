(() => {
  // Open WebUI keeps the sidebar closed until a stored preference opens it. On a
  // computer, Atlas opens it on the first visit only; the user's later choice stays.
  if (!localStorage.getItem('atlas-sidebar-default')) {
    localStorage.setItem('atlas-sidebar-default', '1');
    if (window.innerWidth >= 1024) localStorage.setItem('sidebar', 'true');
  }
  // The first visit takes the browser's language, as the interface names it (fr-FR, not fr).
  // Another language is left to the interface itself: never French by default.
  if (!localStorage.getItem('locale')) {
    const supported = { fr: 'fr-FR', en: 'en-US', de: 'de-DE', es: 'es-ES', it: 'it-IT' };
    const preferred = (navigator.languages || [navigator.language]).find(value => supported[String(value).split('-')[0]]);
    if (preferred) localStorage.setItem('locale', supported[preferred.split('-')[0]]);
  }
  const sourcePaths = new Set([
    '/favicon.png',
    '/static/favicon.png',
    '/static/favicon-96x96.png',
    '/static/favicon.svg',
    '/static/logo.png',
    '/static/splash.png',
    '/static/splash-dark.png'
  ]);
  const light = '/static/atlas/brand/svg/atlas-symbol.svg';
  const dark = '/static/atlas/brand/svg/atlas-symbol-dark.svg';
  const lightLogotype = '/static/atlas/brand/svg/atlas-logotype.svg';
  const darkLogotype = '/static/atlas/brand/svg/atlas-logotype-dark.svg';
  const systemDark = window.matchMedia('(prefers-color-scheme: dark)');

  function isDark() {
    const theme = localStorage.getItem('theme');
    if (theme === 'dark') return true;
    if (theme === 'light') return false;
    if (theme === 'system') return systemDark.matches;
    return document.documentElement.classList.contains('dark');
  }

  function replaceLogo(image) {
    const url = new URL(image.src, location.href);
    const path = url.pathname;
    // Keep the native HTTP avatar URL: Open WebUI validates model image URLs.
    // CSS paints the appropriate local SVG over the raster response in both sizes.
    if (url.origin === location.origin && path === '/api/v1/models/model/profile/image' && /^atlas(-|$)/.test(url.searchParams.get('id') || '')) {
      image.dataset.atlasBrand = 'model';
      return;
    }
    if (image.dataset.atlasBrand === 'model') delete image.dataset.atlasBrand;
    const logotype = path === lightLogotype || path === darkLogotype || image.dataset.atlasBrand === 'logotype';
    if (!logotype && !sourcePaths.has(path) && image.dataset.atlasBrand !== 'symbol') return;
    image.dataset.atlasBrand = logotype ? 'logotype' : 'symbol';
    const source = logotype ? (isDark() ? darkLogotype : lightLogotype) : (isDark() ? dark : light);
    if (image.getAttribute('src') !== source) image.src = source;
    image.alt = 'Atlas';
  }

  // Owner rule 2026-10-31: a Beta badge sits next to the Atlas name and logo until version 1.0.
  // Shown by default; hidden only once atlas-version.json reports a major version of 1 or more.
  let beta = true;
  fetch('/static/atlas/atlas-version.json', {cache:'no-cache', credentials:'same-origin'})
    .then(response => response.ok ? response.json() : null)
    .then(data => {
      const major = /^(\d+)\./.exec(data?.version || '');
      beta = !major || Number(major[1]) < 1;
      refresh();
    })
    .catch(() => {});

  function markBeta(anchor) {
    const label = (localStorage.getItem('locale') || '').startsWith('fr') ? 'Bêta' : 'Beta';
    const next = anchor.nextElementSibling;
    const badge = next && next.classList.contains('atlas-beta') ? next : null;
    if (!beta) { if (badge) badge.remove(); return; }
    if (badge) { if (badge.textContent !== label) badge.textContent = label; return; }
    const created = document.createElement('span');
    created.className = 'atlas-beta';
    created.textContent = label;
    anchor.after(created);
  }

  // The version and build this instance runs, as the account menu's last line
  // (owner 2026-12-23: automated testers read which build they are testing).
  let versionLine = '';
  fetch('/api/atlas/version', {cache:'no-cache', credentials:'same-origin'})
    .then(response => response.ok ? response.json() : null)
    .then(data => {
      if (!data || !data.version) return;
      versionLine = 'Atlas ' + data.version + (data.build ? ' · ' + data.build : '');
      refresh();
    })
    .catch(() => {});

  function markVersion() {
    if (!versionLine) return;
    for (const menu of document.querySelectorAll('[role=menu][aria-labelledby]')) {
      // The account menu: opened from the sidebar entry that shows the profile picture.
      const trigger = document.getElementById(menu.getAttribute('aria-labelledby') || '');
      if (!trigger || !trigger.closest('#sidebar') || !trigger.querySelector('img')) continue;
      let line = menu.querySelector(':scope > .atlas-menu-version');
      if (!line) {
        line = document.createElement('div');
        line.className = 'atlas-menu-version';
        line.setAttribute('role', 'none');
        menu.append(line);
      }
      if (line.textContent !== versionLine) line.textContent = versionLine;
    }
  }

  let accountName = '';
  async function loadAccountName() {
    try {
      const response = await fetch('/api/v1/auths/', {credentials:'same-origin'});
      if (response.ok) {
        const account = await response.json();
        accountName = typeof account.name === 'string' ? account.name : '';
        refresh();
      }
    } catch { /* The host owns sign-in and account error handling. */ }
  }

  // An account offered more than one model (the comparison profiles an
  // administrator sees on staging) keeps the native model selector beside
  // send; everyone else is offered one model, Atlas, and sees no selector.
  async function markModelChoice() {
    try {
      const response = await fetch('/api/models', {credentials:'same-origin'});
      if (!response.ok) return;
      const listed = await response.json();
      const models = Array.isArray(listed) ? listed : listed.data || [];
      const offered = models.filter(model => !model?.info?.meta?.hidden);
      if (offered.length > 1) document.documentElement.dataset.atlasModelChoice = '';
      else delete document.documentElement.dataset.atlasModelChoice;
    } catch { /* No list, no selector: the default model answers. */ }
  }

  // Closed sidebar: only the logo opened it (owner report 2026-11-09). An explicit
  // button with the panel icon of the close button sits under the logo.
  const panelIcon = '<svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" width="18" height="18" aria-hidden="true"><rect x="3.75" y="4.5" width="16.5" height="15" rx="2.25"/><path stroke-linecap="round" d="M9.75 4.5v15"/></svg>';
  // Insert after the item of the rail's vertical stack that holds an element,
  // never inside a horizontal row.
  function stackItem(element, rail) {
    let item = element;
    while (item.parentElement && item.parentElement !== rail) {
      const style = getComputedStyle(item.parentElement);
      if (style.display === 'block' || (style.display.includes('flex') && style.flexDirection.startsWith('column'))) return item;
      item = item.parentElement;
    }
    return item;
  }
  function railOpenButton() {
    const rail = document.querySelector('#sidebar');
    if (!rail) return;
    // The logo is the first labelled button holding an image (the account button comes later).
    const logo = [...rail.querySelectorAll('button[aria-label]')].find(button => button.querySelector('img') && !button.dataset.atlasOpenSidebar);
    if (!logo) return;
    let open = rail.querySelector('[data-atlas-open-sidebar]');
    if (!open) {
      open = document.createElement('button');
      open.type = 'button';
      open.dataset.atlasOpenSidebar = '';
      open.className = 'atlas-rail-open';
      open.innerHTML = panelIcon;
      const label = logo.getAttribute('aria-label') || 'Open sidebar';
      open.setAttribute('aria-label', label);
      open.title = label;
      // Svelte may have re-rendered the logo since: find the current one at click time.
      open.addEventListener('click', event => {
        // The rail's own containers also react to clicks: keep this one to ourselves.
        event.stopPropagation();
        const current = [...document.querySelectorAll('#sidebar button[aria-label]')].find(button => button.querySelector('img') && !button.dataset.atlasOpenSidebar);
        current?.click();
      });
      stackItem(logo, rail).insertAdjacentElement('afterend', open);
      new ResizeObserver(entries => { open.hidden = entries[0].contentRect.width > 100; }).observe(rail);
    }
  }

  function refresh() {
    document.querySelectorAll('img').forEach(replaceLogo);
    document.querySelectorAll('#sidebar-webui-name').forEach(markBeta);
    for (const name of document.querySelectorAll('main .text-2xl span.line-clamp-1')) {
      if (name.textContent.trim() === 'Atlas') markBeta(name);
    }
    if (location.pathname.startsWith('/auth')) {
      document.querySelectorAll('img[data-atlas-brand=logotype], img[data-atlas-brand=symbol]').forEach(markBeta);
    }
    const title = document.title.replace(/Atlas \(Open WebUI\)|Open WebUI/g,'Atlas');
    if (document.title !== title) document.title = title;
    railOpenButton();
    markVersion();
    for (const container of document.querySelectorAll('nav, header, [role=dialog], #sidebar, #pinned-menu-items-list, #sidebar-webui-name')) {
      const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const text = walker.currentNode;
        if (accountName && text.textContent.trim() === 'User' && container.matches('#sidebar, nav')) text.textContent = accountName;
        if (text.textContent.includes('Atlas (Open WebUI)')) text.textContent = text.textContent.replaceAll('Atlas (Open WebUI)','Atlas');
      }
    }
  }

  new MutationObserver(refresh).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['class', 'src'],
    childList: true,
    subtree: true
  });
  document.addEventListener('DOMContentLoaded', refresh, { once: true });
  window.addEventListener('atlas-theme-change', refresh);
  window.addEventListener('storage', event => {
    if (event.key === 'theme') refresh();
  });
  systemDark.addEventListener('change', refresh);
  loadAccountName();
  markModelChoice();
  refresh();
})();
