(() => {
// Also on a plain http address of a local network, where browsers leave
// crypto.randomUUID out (secure contexts only) and every chat request failed.
const atlasId = () =>
  typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : "10000000-1000-4000-8000-100000000000".replace(/[018]/g, (c) =>
        (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16));
  "use strict";
  // Sovereignty: Open WebUI lets any user pick the browser "Web API" speech engine; in
  // Chrome it streams the microphone to Google. Atlas dictation never uses it, so the
  // browser engine is removed before Open WebUI looks for it (the microphone then stays
  // silent for that setting instead of sending audio away).
  try { delete window.SpeechRecognition; delete window.webkitSpeechRecognition; } catch (error) { /* read-only in some browsers */ }
  // Open WebUI starts from a few hundred code modules. When one download fails while the page
  // starts (a phone switching networks, a reset connection), the app stops on an empty page or
  // on its "500: Internal Error" page, without a composer and without any retry. Reload once,
  // as Vite documents for vite:preloadError (Open WebUI 0.11.3 and 0.13.3 both emit it); the
  // entry modules fail as an unhandled rejection instead. Only while no composer has appeared
  // in the first 20 s, so no draft or open form is lost, and at most once a minute per tab,
  // so a lasting outage stays visible instead of looping.
  const reloadAfterCodeFailure = () => {
    if (document.getElementById("chat-input") || performance.now() > 20000) return;
    try {
      if (Date.now() - Number(sessionStorage.getItem("atlas-code-reload") || 0) < 60000) return;
      sessionStorage.setItem("atlas-code-reload", String(Date.now()));
    } catch { return; }
    if (navigator.onLine === false) window.addEventListener("online", () => location.reload(), { once: true });
    else location.reload();
  };
  window.addEventListener("vite:preloadError", reloadAfterCodeFailure);
  window.addEventListener("unhandledrejection", event => {
    // Chromium, Firefox and Safari wordings of a failed dynamic import.
    if (/dynamically imported module|Importing a module script failed/i.test(String(event.reason?.message || ""))) reloadAfterCodeFailure();
  });
  // Open WebUI stores its selected interface language in "locale" (v0.11.3).
  // Keep this in the shared overlay so the trial and host launcher agree.
  // Set the first-visit language before Open WebUI initializes its i18n store.
  // An explicit user selection always wins over the browser preference.
  if (!localStorage.getItem("locale")) {
    const supported = { fr: "fr-FR", en: "en-US", de: "de-DE", es: "es-ES", it: "it-IT" };
    const preferred = (navigator.languages || [navigator.language]).find(value => supported[value.split("-")[0]]);
    if (preferred) localStorage.setItem("locale", supported[preferred.split("-")[0]]);
  }
  const nativeFetch = window.fetch.bind(window);
  const nearbyIntent = text => {
    const value = text.replace(/<attached_files>[\s\S]*?<\/attached_files>/g, '').replace(/^\[Attachment: [^\n]*\]$/gm, '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    if (/\b(recette|recipe|translate|tradui\w*|definition|explain|explique|histoire)\b/.test(value)) return false;
    const near = /\b(near(?:by|est)?|around me|close(?:st)?|pres|proche\w*|autour|quartier|a pied|dans le coin|cerca|vicino|nahe)\b/.test(value);
    return (/\b(baker\w*|boulanger\w*|pain|bread|backerei|panaderia|panificio|convenience|superette\w*|epicerie\w*|lait|milk|pharmac\w*|medicament\w*|medicine|apotheke\w*|farmacia\w*|supermarket\w*|supermarche\w*|restaurant\w*|cafe\w*|coffee|fuel|essence)\b/.test(value) && (near || /\b(open|ouvert\w*|abiert\w*|offen|aperto|maintenant|now|heure|tout de suite|ou aller)\b/.test(value)));
  };
  const locationIdentity = async () => {
    const headers = new Headers();
    const token = localStorage.getItem('token');
    if (token) headers.set('Authorization', 'Bearer ' + token);
    try {
      const response = await nativeFetch('/api/v1/auths/', { credentials: 'same-origin', headers, cache: 'no-store' });
      if (!response.ok) return null;
      const user = await response.json();
      return typeof user.id === 'string' ? user.id : null;
    } catch { return null; }
  };
  const permissionKey = id => 'atlas-location-permission:' + id;
  const loadLocationStyle = () => {
    if (document.getElementById('atlas-nearby-style')) return;
    const style = document.createElement('link');
    style.id = 'atlas-nearby-style'; style.rel = 'stylesheet'; style.href = '/static/atlas/nearby.css';
    document.head.append(style);
  };
  const locationFrench = () => (localStorage.getItem('locale') || navigator.language).startsWith('fr');
  async function requestLocation(signal) {
    loadLocationStyle();
    const id = await locationIdentity();
    const french = locationFrench();
    const words = french ? ['Partager votre position approximative ?', 'Cette fois seulement', 'Toujours partager', 'Refuser', 'Indiquez un lieu (par exemple près de la place Bellecour)', 'Utiliser ce lieu', 'Annuler', 'Seule la permission est mémorisée. Révocable dans les paramètres. La position approximative sert à cette conversation pendant une heure au plus, sans être enregistrée.'] : ['Share your approximate location?', 'Share this time only', 'Always share', 'Refuse', 'Enter a place (for example near Bellecour square)', 'Use this place', 'Cancel', 'Only permission is remembered. Revoke it in settings. Approximate location is used for this conversation for up to one hour and is not stored.'];
    // Why no position came, shown above the place field and sent to Atlas, which then says it
    // precisely instead of "cannot access your location" (owner report 2026-11-15).
    const failures = french
      ? { unsupported: 'Ce navigateur ne fournit pas la position de l’appareil.', permission: 'Le navigateur refuse l’accès à la position pour ce site (autorisation de localisation désactivée).', unavailable: 'L’appareil n’a pas pu déterminer sa position.', timeout: 'L’appareil n’a pas donné sa position à temps.' }
      : { unsupported: 'This browser does not provide the device position.', permission: 'The browser blocks location access for this site (location permission turned off).', unavailable: 'The device could not determine its position.', timeout: 'The device did not give its position in time.' };
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const locate = mode => new Promise(resolve => {
      if (!navigator.geolocation) { resolve({ failure: 'unsupported' }); return; }
      navigator.geolocation.getCurrentPosition(position => {
        const latitude = Math.round(position.coords.latitude * 1000) / 1000;
        const step = .001 / Math.max(.01, Math.cos(latitude * Math.PI / 180));
        // The accuracy radius lets the server refuse a network/IP estimate instead of using it silently.
        const accuracy = Number.isFinite(position.coords.accuracy) ? Math.min(40000000, Math.max(0, Math.round(position.coords.accuracy))) : undefined;
        resolve({ consent: mode, timezone, accuracy, position: { latitude, longitude: Math.max(-180, Math.min(180, Math.round(position.coords.longitude / step) * step)) } });
      }, error => resolve({ failure: error?.code === 1 ? 'permission' : error?.code === 3 ? 'timeout' : 'unavailable' }), { enableHighAccuracy: true, maximumAge: 0, timeout: 10000 });
    });
    let failed = navigator.geolocation ? '' : 'unsupported';
    if (!failed && id && localStorage.getItem(permissionKey(id)) === 'always') {
      const result = await locate('always');
      if (result.position) return result;
      failed = result.failure;
    }
    return new Promise((resolve, reject) => {
      const dialog = document.createElement('dialog'); dialog.id = 'atlas-location-consent'; dialog.setAttribute('aria-label', words[0]);
      const title = document.createElement('h2'), note = document.createElement('p'), controls = document.createElement('div');
      title.textContent = words[0]; note.textContent = words[7]; dialog.append(title, note, controls);
      const finish = value => { signal?.removeEventListener('abort', abort); dialog.remove(); resolve(value); };
      const abort = () => { dialog.remove(); reject(new DOMException('Aborted', 'AbortError')); };
      const button = (label, action) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.addEventListener('click', action); controls.append(b); return b; };
      const typed = (consent, failure) => {
        controls.replaceChildren(); title.textContent = words[4];
        if (failure) { note.textContent = failures[failure] || failures.unavailable; note.dataset.failure = failure; }
        const reason = consent === 'denied' && failure ? { failure } : {};
        const form = document.createElement('form'), input = document.createElement('input');
        input.required = true; input.minLength = 2; input.maxLength = 200; input.autocomplete = 'off'; input.setAttribute('aria-label', words[4]);
        const submit = document.createElement('button'); submit.type = 'submit'; submit.textContent = words[5];
        form.append(input, submit); controls.append(form); button(words[6], () => finish({ consent, timezone, ...reason }));
        form.addEventListener('submit', event => { event.preventDefault(); finish({ consent, timezone, ...reason, place: input.value.trim() }); }); input.focus();
      };
      for (const [mode, label] of [['once', words[1]], ['always', words[2]]]) {
        const b = button(label, async () => {
          controls.querySelectorAll('button').forEach(control => { control.disabled = true; });
          const result = await locate(mode);
          if (!dialog.isConnected) return;
          if (result.position) { if (mode === 'always' && id) localStorage.setItem(permissionKey(id), 'always'); finish(result); }
          else typed('denied', result.failure);
        });
        if (mode === 'always' && !id) b.disabled = true;
      }
      button(words[3], () => typed('refused'));
      dialog.addEventListener('cancel', event => { event.preventDefault(); finish({ consent: 'refused', timezone }); });
      document.body.append(dialog); dialog.showModal();
      signal?.addEventListener('abort', abort, { once: true });
      if (signal?.aborted) abort(); else if (failed) typed('denied', failed);
    });
  }
  // Owner decision 2026-11-15: when Atlas needs the person's position it asks the device first.
  // The server decides (any wording, any language): its reply carries a LOCATION_REQUEST link
  // (services/orchestrator/location_route.py). For the reply to the message just sent, the
  // stored "always" permission or the consent dialog gets the position, then the same turn is
  // sent again through Open WebUI's own regenerate control, with the position attached, so the
  // question is replaced by the answer. The link stays a button for any later use.
  const LOCATION_REQUEST = '#atlas-location-request';
  let pendingLocation = null, lastChatSend = 0, lastSendLocated = false, locationFlow = null;
  const autoLocation = new Set();
  // A position shared in a conversation answers its follow-ups for up to an hour: Atlas keeps it
  // in memory for that conversation (services/orchestrator/location_memory.py), so the shop
  // pre-check below does not ask again; the server still asks when it no longer has it.
  const sharedChats = new Map();
  const chatKey = body => String(body.chat_id || (location.pathname.match(/\/c\/([\w-]+)/) || [])[1] || '');
  const regenerateControl = message => message.closest('[id^="message-"]')?.querySelector('.regenerate-response-button') || null;
  async function shareLocationFor(link) {
    if (locationFlow) return locationFlow;
    locationFlow = (async () => {
      const location = await requestLocation();
      const regenerate = regenerateControl(link);
      if (!regenerate) return false;
      // One use, by the next chat request only (the regenerate below), and only briefly.
      pendingLocation = { location, expires: Date.now() + 30000 };
      regenerate.click();
      return true;
    })().catch(() => false).finally(() => { locationFlow = null; });
    return locationFlow;
  }
  const locationLinks = () => {
    const links = [...document.querySelectorAll('.chat-assistant a[href$="' + LOCATION_REQUEST + '"]')];
    if (!links.length) return;
    loadLocationStyle();
    for (const link of links) {
      if (!link.dataset.atlasLocation) {
        link.dataset.atlasLocation = 'ready'; link.classList.add('atlas-location-request'); link.setAttribute('role', 'button');
        link.removeAttribute('target');
        link.addEventListener('click', event => { event.preventDefault(); event.stopPropagation(); shareLocationFor(link); }, true);
      }
    }
    const assistants = [...document.querySelectorAll('.chat-assistant')].filter(item => !item.closest('[id^="chat-preview-"]'));
    const last = assistants[assistants.length - 1];
    const link = last && links.find(candidate => last.contains(candidate));
    const message = link?.closest('[id^="message-"]');
    // Automatic only for the answer to a message sent from this tab in the last three minutes,
    // once per message, after Open WebUI shows its controls (the answer is complete), and never
    // again for a reply to a request that already carried a position (no loop).
    if (!link || !message || lastSendLocated || Date.now() - lastChatSend > 180000 || autoLocation.has(message.id) || !regenerateControl(link)) return;
    autoLocation.add(message.id);
    shareLocationFor(link);
  };
  let locationScan = 0;
  new MutationObserver(() => { if (!locationScan) locationScan = requestAnimationFrame(() => { locationScan = 0; locationLinks(); }); }).observe(document.documentElement, { childList: true, subtree: true });
  window.atlasLocation = { needs: nearbyIntent, request: requestLocation, async revoke() { const id = await locationIdentity(); if (id) localStorage.removeItem(permissionKey(id)); } };

  // A link to a file Atlas serves downloads that file where it is. The answers' Markdown links
  // open with target="_blank": a saved file opened a new tab, and in Atlas Desktop a blank window
  // that saved nothing (2026-12-27); project cards already link with `download` and no target.
  // Known by the route alone (same origin): these routes always answer with the file as an
  // attachment named by the server, so an empty `download` keeps the server's file name.
  const FILE_ROUTES = [
    /^\/api\/atlas\/orgs\/[^/]+\/projects\/[^/]+\/deliverables\/[^/]+\/download$/,
    /^\/api\/atlas\/orgs\/[^/]+\/projects\/[^/]+\/files\/[^/]+\/content$/,
    /^\/api\/v1\/terminals\/atlas-files\/files\/serve\/[^?#]+$/,
  ];
  const fileLink = link => {
    let url;
    try { url = new URL(link.getAttribute('href') || '', window.location.href); } catch { return false; }
    if (url.origin !== window.location.origin || !FILE_ROUTES.some(route => route.test(url.pathname))) return false;
    if (!link.hasAttribute('download')) {
      const served = url.pathname.startsWith('/api/v1/terminals/');
      let name = '';
      try { name = served ? decodeURIComponent(url.pathname.split('/').pop()) : ''; } catch { /* the server names it */ }
      link.setAttribute('download', name);
    }
    if (link.hasAttribute('target')) link.removeAttribute('target');
    return true;
  };
  const fileLinks = () => { for (const link of document.querySelectorAll('a[href]:not([download]), a[href][target]')) fileLink(link); };
  // Also at the click itself, for a link rendered between two scans.
  document.addEventListener('click', event => { const link = event.target instanceof Element ? event.target.closest('a[href]') : null; if (link) fileLink(link); }, true);
  let fileScan = 0;
  new MutationObserver(() => { if (!fileScan) fileScan = requestAnimationFrame(() => { fileScan = 0; fileLinks(); }); }).observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['href', 'target'] });

  // A file link of an answer keeps giving the version it was made for. Once the file has a newer one,
  // the link says so and the current version is offered beside it (the project page says it on its cards).
  // One request per file, asked again when a new file is delivered in the page: it may be the next version.
  const DELIVERED = /^\/api\/atlas\/orgs\/[^/]+\/projects\/[^/]+\/deliverables\/([0-9a-f-]{36})\/download$/;
  const VERSION_WORDS = {
    en: ['version {n} of {count}', 'current version'], fr: ['version {n} sur {count}', 'version actuelle'],
    de: ['Version {n} von {count}', 'aktuelle Version'], es: ['versión {n} de {count}', 'versión actual'],
    it: ['versione {n} di {count}', 'versione attuale'],
  };
  const placesOf = new Map();
  const versionPlace = route => {
    if (!placesOf.has(route)) placesOf.set(route, fetch(route, { credentials: 'same-origin' }).then(reply => reply.ok ? reply.json() : null).catch(() => null));
    return placesOf.get(route);
  };
  const sayVersion = (link, route, value) => {
    const beside = link.nextElementSibling?.matches('[data-atlas-file-version]') ? link.nextElementSibling : null;
    const place = value?.version, older = !!place && place.number < place.count;
    const key = older ? `${place.number}/${place.count}` : '';
    if ((beside?.dataset.atlasFileVersion || '') === key) return;
    beside?.remove();
    if (!older) return;
    const language = (localStorage.getItem('locale') || navigator.language || 'en').replaceAll('"', '').split('-')[0];
    const [said, current] = VERSION_WORDS[language] || VERSION_WORDS.en;
    const note = document.createElement('span'), latest = document.createElement('a');
    note.dataset.atlasFileVersion = key; note.className = 'atlas-file-version';
    latest.href = route.replace(/\/deliverables\/.*$/, `/files/${value.file_id}/content`); latest.textContent = current; latest.setAttribute('download', '');
    note.append(` (${said.replace('{n}', place.number).replace('{count}', place.count)} · `, latest, ')');
    link.after(note);
  };
  const fileVersions = () => {
    const found = [];
    for (const link of document.querySelectorAll('.chat-assistant a[href*="/deliverables/"]')) {
      const url = new URL(link.href, window.location.href);
      if (url.origin === window.location.origin && DELIVERED.test(url.pathname)) found.push([link, url.pathname.replace(/\/download$/, '')]);
    }
    if (found.some(([, route]) => !placesOf.has(route))) placesOf.clear();
    for (const [link, route] of found) versionPlace(route).then(value => { if (link.isConnected) sayVersion(link, route, value); });
  };
  let versionScan = 0;
  new MutationObserver(() => { if (!versionScan) versionScan = setTimeout(() => { versionScan = 0; fileVersions(); }, 300); }).observe(document.documentElement, { childList: true, subtree: true });
  window.atlasFileLinks = { scan: fileLinks, routes: FILE_ROUTES, versions: fileVersions };

  let activeCancellation = null;
  const stopMark = () => {
    const messages = [...document.querySelectorAll(".chat-assistant")].filter(item => !item.closest('[id^="chat-preview-"]'));
    const message = messages[messages.length - 1];
    if (!message || message.querySelector(".atlas-stop-mark")) return;
    const mark = document.createElement("p");
    mark.className = "atlas-stop-mark";
    mark.setAttribute("role", "status");
    mark.style.margin = "8px 0 0";
    mark.style.color = "var(--atlas-muted)";
    mark.style.fontSize = ".875em";
    mark.style.fontStyle = "italic";
    mark.textContent = "Stopped.";
    message.append(mark);
  };
  const cancelActive = () => {
    if (!activeCancellation) return;
    const token = activeCancellation;
    activeCancellation = null;
    stopMark();
    nativeFetch(`/atlas/cancel/${token}`, { method: "POST", headers: { Origin: location.origin } }).catch(() => {});
  };
  window.fetch = async (input, options) => {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    if (url.origin === location.origin && /^\/api\/(?:v1\/)?chat\/completions$/.test(url.pathname) && typeof options?.body === "string") {
      const locale = (localStorage.getItem("locale") || document.documentElement.lang || "").toLowerCase().split("-")[0];
      if (["en", "fr", "de", "es", "it", "nl"].includes(locale)) {
        const body = JSON.parse(options.body);
        const cancel_id = atlasId();
        activeCancellation = cancel_id;
        options = { ...options, body: JSON.stringify({ ...body, ui_locale: locale, cancel_id }) };
      }
    }
    if (url.origin === location.origin && /^\/(?:api\/(?:v1\/)?)?chat\/completions$|^\/v1\/chat\/completions$/.test(url.pathname) && typeof options?.body === "string") {
      const body = JSON.parse(options.body);
      body.atlas_ui = true;
      // The person's own zone: Open WebUI keeps its {{CURRENT_TIMEZONE}} for its
      // own prompt templates and forwards none, so "today" was the server's day.
      if (!body.ui_timezone) { try { const zone = Intl.DateTimeFormat().resolvedOptions().timeZone; if (typeof zone === "string" && zone.length <= 80 && /^[A-Za-z][A-Za-z0-9_+\-]*(?:\/[A-Za-z0-9_+\-]+)*$/.test(zone)) body.ui_timezone = zone; } catch { /* no zone: the server's default */ } }
      options = { ...options, body: JSON.stringify(body) };
      const message = body.user_message || [...(body.messages || [])].reverse().find(m => m.role === 'user');
      const text = typeof message?.content === 'string' ? message.content : (message?.content || []).filter(p => p.type === 'text').map(p => p.text).join(' ');
      lastChatSend = Date.now();
      const pending = pendingLocation && pendingLocation.expires > Date.now() ? pendingLocation : null;
      pendingLocation = null; lastSendLocated = Boolean(pending || body.location || body.location_ref);
      // The keyword pre-check only saves a round trip for shop questions; the server decides.
      const chat = chatKey(body);
      const sharedHere = chat && (sharedChats.get(chat) || 0) > Date.now() - 3600000;
      if (!body.location && !body.code_mode && (pending || (!sharedHere && nearbyIntent(text)))) {
        const location = pending ? pending.location : await requestLocation(options.signal);
        if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
        if (url.pathname.startsWith('/api/')) {
          // The host expects a background-task response and persists its body.
          // It receives only an opaque capability, never location metadata.
          // A position that cannot be handed over never stops the answer: the
          // message goes without it and the server asks in text (staging
          // 2026-11-17: an English "Location service unavailable" and an
          // interrupted answer).
          let saved = null;
          try {
            saved = await nativeFetch('/api/atlas/nearby-location', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(location), signal: options.signal});
          } catch (error) {
            if (options.signal?.aborted) throw error;
          }
          const ticket = saved?.ok ? (await saved.json().catch(() => ({}))).location_ref : null;
          if (ticket) {
            body.location_ref = ticket;
            options.signal?.addEventListener('abort', () => { nativeFetch('/api/atlas/nearby-location/' + ticket, {method: 'DELETE', credentials: 'same-origin'}).catch(() => {}); }, {once: true});
          }
          lastSendLocated = Boolean(ticket);
        } else {
          body.location = location;
          lastSendLocated = true;
        }
        if (lastSendLocated && chat && (location.position || location.place)) sharedChats.set(chat, Date.now());
        options = { ...options, body: JSON.stringify(body) };
      }
    }
    return nativeFetch(input, options);
  };
  const prepareStop = () => {
    const button = document.querySelector('#stop-response-button,[aria-label="Stop"]');
    if (!button || button.dataset.atlasStopReady) return;
    button.dataset.atlasStopReady = "true";
    button.id = "stop-response-button";
    button.setAttribute("aria-label", "Stop generating");
    button.title = "Stop generating";
    button.addEventListener("click", cancelActive, { capture: true });
  };
  new MutationObserver(prepareStop).observe(document.documentElement, { childList: true, subtree: true });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && activeCancellation && document.querySelector('#stop-response-button,[aria-label="Stop"]')) {
      event.preventDefault();
      document.querySelector('#stop-response-button,[aria-label="Stop"]').click();
    }
  }, true);
  const key = "atlas-ui";
  const defaults = { style: "arrondi", mode: "system", accent: "green", size: "16" };
  const choices = { style: ["dense", "arrondi", "document"], mode: ["system", "light", "dark"], accent: ["green", "blue", "orange", "violet", "graphite"], size: ["14", "16", "18", "20"] };
  const translations = {
    en: { title: "Display settings", style: "Style", mode: "Mode", accent: "Accent", size: "Text size", dense: "Dense", arrondi: "Rounded", document: "Document", system: "System", light: "Light", dark: "Dark", green: "Green", blue: "Blue", orange: "Orange", violet: "Violet", graphite: "Graphite", showMore: "Show more", showLess: "Show less", copyMessage: "Copy message", copiedMessage: "Message copied", expandDiagram: "Expand diagram", closeDiagram: "Close diagram viewer", zoomIn: "Zoom in", zoomOut: "Zoom out", fitDiagram: "Fit diagram", downloadDiagram: "Download diagram", regenerateDiagram: "Regenerate diagram", copyDiagram: "Copy diagram" },
    fr: { title: "Paramètres d’affichage", style: "Style", mode: "Mode", accent: "Couleur", size: "Taille du texte", dense: "Dense", arrondi: "Arrondi", document: "Document", system: "Système", light: "Clair", dark: "Sombre", green: "Vert", blue: "Bleu", orange: "Orange", violet: "Violet", graphite: "Graphite", showMore: "Afficher plus", showLess: "Afficher moins", copyMessage: "Copier le message", copiedMessage: "Message copié", expandDiagram: "Agrandir le diagramme", closeDiagram: "Fermer la visionneuse de diagramme", zoomIn: "Agrandir", zoomOut: "Réduire", fitDiagram: "Ajuster le diagramme", downloadDiagram: "Télécharger le diagramme", regenerateDiagram: "Régénérer le diagramme", copyDiagram: "Copier le diagramme" },
    de: { title: "Anzeigeeinstellungen", style: "Stil", mode: "Modus", accent: "Akzentfarbe", size: "Textgröße", dense: "Dicht", arrondi: "Abgerundet", document: "Dokument", system: "System", light: "Hell", dark: "Dunkel", green: "Grün", blue: "Blau", orange: "Orange", violet: "Violett", graphite: "Graphit", showMore: "Mehr anzeigen", showLess: "Weniger anzeigen", copyMessage: "Nachricht kopieren", copiedMessage: "Nachricht kopiert", expandDiagram: "Diagramm vergrößern", closeDiagram: "Diagrammansicht schließen", zoomIn: "Vergrößern", zoomOut: "Verkleinern", fitDiagram: "Diagramm einpassen", downloadDiagram: "Diagramm herunterladen", regenerateDiagram: "Diagramm neu erstellen", copyDiagram: "Diagramm kopieren" },
    es: { title: "Ajustes de pantalla", style: "Estilo", mode: "Modo", accent: "Color de acento", size: "Tamaño del texto", dense: "Compacto", arrondi: "Redondeado", document: "Documento", system: "Sistema", light: "Claro", dark: "Oscuro", green: "Verde", blue: "Azul", orange: "Naranja", violet: "Violeta", graphite: "Grafito", showMore: "Mostrar más", showLess: "Mostrar menos", copyMessage: "Copiar mensaje", copiedMessage: "Mensaje copiado", expandDiagram: "Ampliar diagrama", closeDiagram: "Cerrar visor de diagramas", zoomIn: "Acercar", zoomOut: "Alejar", fitDiagram: "Ajustar diagrama", downloadDiagram: "Descargar diagrama", regenerateDiagram: "Regenerar diagrama", copyDiagram: "Copiar diagrama" },
    it: { title: "Impostazioni di visualizzazione", style: "Stile", mode: "Modalità", accent: "Colore principale", size: "Dimensione del testo", dense: "Compatto", arrondi: "Arrotondato", document: "Documento", system: "Sistema", light: "Chiaro", dark: "Scuro", green: "Verde", blue: "Blu", orange: "Arancione", violet: "Viola", graphite: "Grafite", showMore: "Mostra di più", showLess: "Mostra di meno", copyMessage: "Copia messaggio", copiedMessage: "Messaggio copiato", expandDiagram: "Ingrandisci diagramma", closeDiagram: "Chiudi visualizzatore diagrammi", zoomIn: "Ingrandisci", zoomOut: "Riduci", fitDiagram: "Adatta diagramma", downloadDiagram: "Scarica diagramma", regenerateDiagram: "Rigenera diagramma", copyDiagram: "Copia diagramma" }
  };
  const saved = (() => { try { return { ...defaults, ...JSON.parse(localStorage.getItem(key) || "{}") }; } catch { return defaults; } })();
  const apply = value => { ["style", "accent", "size"].forEach(name => document.documentElement.dataset[`atlas${name[0].toUpperCase()}${name.slice(1)}`] = value[name]); };
  apply(saved);
  const persist = value => { Object.assign(saved, value); localStorage.setItem(key, JSON.stringify(saved)); apply(saved); };
  const locale = () => {
    // The interface locale (including document.documentElement.lang) is independent.
    const stored = localStorage.getItem("locale") || localStorage.getItem("atlas-ui-language");
    const candidate = stored || navigator.language || "en";
    const language = candidate.toLowerCase().split("-")[0];
    return translations[language] ? language : "en";
  };
  const messageContent = bubble => bubble.querySelector(".markdown-prose") || bubble.querySelector("[class*='message-content']") || bubble.querySelector(".chat-user > .w-full > .flex");
  const copyTerms = /copy|copier|kopier|copiar|copia/i;
  const copyIcon = () => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("width", "16"); svg.setAttribute("height", "16"); svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "M9 8h10v12H9zM5 4h10v2H7v10H5z"); svg.append(path);
    return svg;
  };
  const checkIcon = () => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("width", "16"); svg.setAttribute("height", "16"); svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "m5 12 4 4L19 6"); path.setAttribute("fill", "none"); path.setAttribute("stroke", "currentColor"); path.setAttribute("stroke-width", "2.5"); path.setAttribute("stroke-linecap", "round"); path.setAttribute("stroke-linejoin", "round"); svg.append(path);
    return svg;
  };
  const copyStatus = bubble => {
    let status = bubble.querySelector(".atlas-user-copy-status");
    if (!status) { status = document.createElement("span"); status.className = "atlas-user-copy-status"; status.setAttribute("aria-live", "polite"); status.setAttribute("aria-atomic", "true"); bubble.append(status); }
    return status;
  };
  const showCopied = (button, bubble) => {
    const words = translations[locale()], status = copyStatus(bubble);
    status.textContent = words.copiedMessage; button.dataset.atlasCopied = "true";
    button.setAttribute("aria-label", words.copiedMessage); button.title = words.copiedMessage;
    if (!button.classList.contains("atlas-user-native-copy")) { button.replaceChildren(checkIcon()); }
    clearTimeout(button.atlasCopyTimer);
    button.atlasCopyTimer = setTimeout(() => {
      status.textContent = ""; delete button.dataset.atlasCopied;
      button.setAttribute("aria-label", translations[locale()].copyMessage); button.title = translations[locale()].copyMessage;
      if (!button.classList.contains("atlas-user-native-copy")) { button.replaceChildren(copyIcon()); }
    }, 1500);
  };
  const nativeCopyButton = bubble => [...bubble.querySelectorAll("button")].find(button => !button.classList.contains("atlas-user-copy-button") && copyTerms.test(`${button.getAttribute("aria-label") || ""} ${button.title || ""} ${button.textContent || ""}`));
  const prepareUserCopy = bubble => {
    const content = messageContent(bubble); if (!content) return;
    const native = nativeCopyButton(bubble);
    const button = native || bubble.querySelector(".atlas-user-copy-button") || document.createElement("button");
    if (!native && !button.isConnected) { button.type = "button"; button.className = "atlas-user-copy-button"; button.append(copyIcon()); bubble.append(button); }
    if (button.dataset.atlasCopyReady) return;
    button.dataset.atlasCopyReady = "true"; button.classList.toggle("atlas-user-native-copy", Boolean(native));
    const words = translations[locale()]; button.setAttribute("aria-label", words.copyMessage); button.title = words.copyMessage;
    button.addEventListener("click", async event => {
      if (!native) { event.preventDefault(); await navigator.clipboard.writeText(content.innerText); }
      showCopied(button, bubble);
    });
  };
  // A sent message collapses only when it is taller than one screen of reading: 25 rendered lines are
  // 600 px at the default 16 px size (two thirds of a 900 px laptop window, the composer stays visible),
  // so a message that fits on one screen is always shown whole (owner report 2026-11-13: a 10-line
  // message was folded). The collapsed view keeps 12 lines (chat-ui.css), so folding always hides
  // at least as much as it shows. Rendered lines, not characters: the same rule holds on a phone.
  const LONG_MESSAGE_LINES = 25;
  const lineHeight = content => {
    const value = parseFloat(getComputedStyle(content).lineHeight);
    return Number.isFinite(value) ? value : parseFloat(getComputedStyle(content).fontSize) * 1.5;
  };
  const setAttachmentTitles = bubble => bubble.querySelectorAll(".chat-user > .mb-1 > .self-end > button .truncate").forEach(name => { if (name.textContent.trim()) name.title = name.textContent.trim(); });
  const diagramHost = svg => svg.closest(".mermaid,[data-mermaid],.diagram") || svg.parentElement;
  const diagramActions = (host, action) => {
    const terms = { download: /download|télécharg|herunterlad|descarg|scarica/i, regenerate: /regener|retry|réess|erneut|reintentar|rigenera/i, copy: /copy|copier|kopier|copiar/i }[action];
    let node = host;
    for (let depth = 0; node && depth < 3; depth += 1, node = node.parentElement) {
      const found = [...node.querySelectorAll("button,[role='button']")].find(button => button !== host.querySelector("[data-atlas-diagram-expand]") && terms.test(`${button.getAttribute("aria-label") || ""} ${button.title || ""} ${button.textContent || ""}`));
      if (found) return found;
    }
    return null;
  };
  const labelButton = (name, label, text) => {
    const button = document.createElement("button");
    button.type = "button"; button.className = `atlas-diagram-${name}`;
    button.setAttribute("aria-label", label); button.title = label; button.textContent = text;
    return button;
  };
  const openDiagram = svg => {
    const host = diagramHost(svg); if (!host || document.querySelector("#atlas-diagram-viewer")) return;
    const words = translations[locale()], priorFocus = document.activeElement;
    const overlay = document.createElement("div"); overlay.id = "atlas-diagram-viewer"; overlay.className = "atlas-diagram-viewer";
    overlay.innerHTML = `<section class="atlas-diagram-dialog" role="dialog" aria-modal="true" aria-label="${words.expandDiagram}" tabindex="-1"><header class="atlas-diagram-toolbar"></header><div class="atlas-diagram-canvas" tabindex="0"></div></section>`;
    const toolbar = overlay.querySelector(".atlas-diagram-toolbar"), canvas = overlay.querySelector(".atlas-diagram-canvas"), clone = svg.cloneNode(true);
    // Mermaid scopes its styles (edge strokes, label backgrounds) to the SVG id: give the copy its own id and rewrite those selectors.
    if (svg.id) { const copyId = `${svg.id}-atlas-viewer`; clone.id = copyId; clone.querySelectorAll("style").forEach(style => { style.textContent = style.textContent.split(`#${svg.id}`).join(`#${copyId}`); }); }
    clone.classList.add("atlas-diagram-full-svg"); canvas.append(clone);
    const close = labelButton("close", words.closeDiagram, "×"), out = labelButton("zoom-out", words.zoomOut, "−"), fit = labelButton("fit", words.fitDiagram, "<>"), inside = labelButton("zoom-in", words.zoomIn, "+");
    const actionButtons = [["download", "↓"], ["regenerate", "↻"], ["copy", "⧉"]].map(([action, text]) => {
      const button = labelButton(action, words[`${action}Diagram`], text);
      button.addEventListener("click", async () => {
        if (action === "download" && host.dataset.atlasMechanical) {
          const link = document.createElement("a"), url = new URL(svg.src); url.searchParams.set("download", "1");
          link.href = url.href; link.download = "diagram.svg"; link.click(); return;
        }
        const native = diagramActions(host, action);
        if (native) { native.click(); return; }
        if (action === "copy" && navigator.clipboard) await navigator.clipboard.writeText(svg.outerHTML);
      });
      return button;
    });
    toolbar.append(close, out, fit, inside, ...actionButtons);
    let zoom = 2;
    const baseWidth = () => Math.max(svg.viewBox?.baseVal.width || 0, svg.naturalWidth || svg.width?.baseVal?.value || 0, svg.getBoundingClientRect().width, 320);
    const setZoom = value => { zoom = Math.max(.5, Math.min(5, value)); clone.style.width = `${baseWidth() * zoom}px`; clone.style.height = "auto"; };
    const closeViewer = () => { overlay.remove(); if (priorFocus && priorFocus.focus) priorFocus.focus(); };
    close.addEventListener("click", closeViewer); out.addEventListener("click", () => setZoom(zoom / 1.25)); inside.addEventListener("click", () => setZoom(zoom * 1.25)); fit.addEventListener("click", () => { clone.style.width = `${Math.max(1, canvas.clientWidth - 32)}px`; clone.style.height = "auto"; zoom = (canvas.clientWidth - 32) / baseWidth(); });
    canvas.addEventListener("wheel", event => { if (!event.ctrlKey) return; event.preventDefault(); setZoom(zoom * (event.deltaY < 0 ? 1.15 : 1 / 1.15)); }, { passive: false });
    overlay.addEventListener("click", event => { if (event.target === overlay) closeViewer(); });
    overlay.addEventListener("keydown", event => { if (event.key === "Escape") { event.preventDefault(); closeViewer(); return; } if (event.key !== "Tab") return; const buttons = [...overlay.querySelectorAll("button")]; const first = buttons[0], last = buttons.at(-1); if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); } });
    document.body.append(overlay); setZoom(zoom); close.focus();
  };
  // Only real diagrams are enhanced: Open WebUI also renders small icon SVGs (chevrons of the activity details, buttons, links).
  const isDiagram = svg => {
    if (svg.closest("summary,button,a,[role='button'],[data-atlas-diagram-expand],.atlas-diagram-toolbar")) return false;
    if (svg.closest(".mermaid,[data-mermaid],.diagram")) return true;
    const box = svg.viewBox && svg.viewBox.baseVal, width = Math.max(box && box.width || 0, svg.width && svg.width.baseVal.value || 0), height = Math.max(box && box.height || 0, svg.height && svg.height.baseVal.value || 0);
    return width >= 160 && height >= 80;
  };
  const prepareDiagrams = bubble => bubble.querySelectorAll(".markdown-prose svg").forEach(svg => {
    if (!isDiagram(svg)) return;
    const host = diagramHost(svg); if (!host || host.dataset.atlasDiagramReady) return;
    host.dataset.atlasDiagramReady = "true"; host.classList.add("atlas-diagram-inline");
    svg.classList.add("atlas-diagram-svg"); svg.setAttribute("preserveAspectRatio", svg.getAttribute("preserveAspectRatio") || "xMidYMid meet");
    const words = translations[locale()], expand = labelButton("expand", words.expandDiagram, "<>"); expand.dataset.atlasDiagramExpand = "true";
    expand.addEventListener("click", event => { event.stopPropagation(); openDiagram(svg); }); svg.addEventListener("click", () => openDiagram(svg)); host.append(expand);
  });
  const prepareMechanicalImages = bubble => bubble.querySelectorAll('.markdown-prose img[src*="/images/svg/"]').forEach(image => {
    if (image.dataset.atlasMechanicalSvg || !/\/images\/svg\/[a-f0-9]{32}(?:$|[?#])/.test(image.src)) return;
    // Keep SVG in the browser's passive image context; never inject fetched markup.
    image.dataset.atlasMechanicalSvg = "ready";
    const host = document.createElement("span"); host.className = "diagram atlas-diagram-inline"; host.dataset.atlasMechanical = "true";
    image.replaceWith(host); host.append(image); image.classList.add("atlas-diagram-svg");
    const expand = labelButton("expand", translations[locale()].expandDiagram, "<>"); expand.dataset.atlasDiagramExpand = "true";
    expand.addEventListener("click", event => { event.stopPropagation(); openDiagram(image); }); image.addEventListener("click", () => openDiagram(image)); host.append(expand);
  });
  const prepareBubble = bubble => {
    const content = messageContent(bubble);
    if (!content) return;
    setAttachmentTitles(bubble);
    prepareUserCopy(bubble);
    prepareDiagrams(bubble);
    prepareMechanicalImages(bubble);
    const toggle = bubble.querySelector(".atlas-message-toggle");
    const wasExpanded = toggle && toggle.getAttribute("aria-expanded") === "true";
    bubble.classList.remove("atlas-message-collapsed");
    const isLong = content.scrollHeight > lineHeight(content) * (LONG_MESSAGE_LINES + 0.1);
    bubble.classList.toggle("atlas-long-message", isLong);
    if (!isLong) { if (toggle) toggle.remove(); return; }
    const words = translations[locale()];
    const button = toggle || document.createElement("button");
    button.type = "button";
    button.className = "atlas-message-toggle";
    button.setAttribute("aria-expanded", String(Boolean(wasExpanded)));
    button.textContent = wasExpanded ? words.showLess : words.showMore;
    if (!toggle) {
      button.addEventListener("click", () => {
        const expanded = button.getAttribute("aria-expanded") !== "true";
        button.setAttribute("aria-expanded", String(expanded));
        button.textContent = expanded ? translations[locale()].showLess : translations[locale()].showMore;
        bubble.classList.toggle("atlas-message-collapsed", !expanded);
      });
      bubble.append(button);
    }
    bubble.classList.toggle("atlas-message-collapsed", !wasExpanded);
  };
  const observeMessages = () => {
    let queued = false;
    const scan = () => { queued = false; document.querySelectorAll(".user-message").forEach(prepareBubble); document.querySelectorAll(".chat-assistant").forEach(bubble => { prepareDiagrams(bubble); prepareMechanicalImages(bubble); }); };
    const schedule = () => { if (!queued) { queued = true; requestAnimationFrame(scan); } };
    new MutationObserver(schedule).observe(document.documentElement, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["data-atlas-size"] });
    window.addEventListener("resize", schedule);
    schedule();
  };
  // Keep the recorded base chat stylesheet intact; these rules own only the
  // guest settings dialogs and theme-aware model images verified by our browser tests.
  const settingsStyle = document.createElement("style");
  settingsStyle.id = "atlas-guest-settings-style";
  settingsStyle.textContent = `
/* Guest settings share the chat palette; native dialogs provide focus trapping. */
.atlas-settings-dialog { margin:auto; width:min(560px,calc(100vw - 32px)); max-height:calc(100dvh - 32px); overflow:auto; padding:24px; border:1px solid var(--atlas-border); border-radius:20px; background:var(--atlas-bg); color:var(--atlas-text); font:14px/1.6 var(--atlas-font); box-shadow:0 24px 80px #0004; }
.atlas-settings-dialog::backdrop { background:#0006; backdrop-filter:blur(3px); }
.atlas-settings-dialog header,.atlas-settings-dialog footer,.atlas-memory-actions { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.atlas-settings-dialog h2 { font-size:22px; font-weight:600; margin:0; }
.atlas-settings-dialog button { min-height:40px; padding:8px 12px; border:1px solid var(--atlas-border); border-radius:10px; background:var(--atlas-bg); color:var(--atlas-text); font:inherit; cursor:pointer; }
.atlas-settings-dialog header button { border:0; font-size:24px; }
.atlas-settings-dialog button:hover { background:var(--atlas-surface); }
.atlas-settings-dialog button:disabled { opacity:.45; cursor:default; }
.atlas-settings-dialog :is(button,input,textarea):focus-visible { outline:2px solid var(--atlas-accent); outline-offset:3px; }
.atlas-settings-description { margin:12px 0 24px; color:var(--atlas-muted); }
.atlas-settings-dialog fieldset { margin:20px 0; }
.atlas-settings-dialog .atlas-options { flex-wrap:wrap; }
.atlas-settings-dialog .atlas-option { flex:1 0 auto; }
.atlas-settings-dialog legend { margin-bottom:8px; color:var(--atlas-muted); }
.atlas-settings-dialog .atlas-option[aria-pressed="true"],.atlas-settings-dialog .atlas-primary { background:var(--atlas-accent); color:var(--atlas-on-accent); }
.atlas-memory-toggle { display:flex; justify-content:space-between; align-items:center; gap:16px; font-weight:600; padding-bottom:20px; }
.atlas-memory-toggle input { appearance:none; flex-shrink:0; width:42px; height:24px; padding:3px; background:var(--atlas-muted); border-radius:20px; cursor:pointer; }
.atlas-memory-toggle input::before { content:""; display:block; width:18px; height:18px; background:white; border-radius:50%; transition:transform .15s; }
.atlas-memory-toggle input:checked { background:var(--atlas-accent); }
.atlas-memory-toggle input:checked::before { transform:translateX(18px); }
.atlas-memory-toggle input:disabled { opacity:.45; cursor:default; }
.atlas-memory-list { margin:0; padding:0; list-style:none; }
.atlas-memory-list li { padding:16px 0; border-top:1px solid var(--atlas-border); }
.atlas-memory-list p { white-space:pre-wrap; overflow-wrap:anywhere; margin:0 0 10px; }
.atlas-memory-actions { justify-content:flex-end; }
.atlas-memory-list textarea { width:100%; min-height:90px; resize:vertical; padding:12px; background:var(--atlas-surface); color:var(--atlas-text); border:1px solid var(--atlas-border); border-radius:10px; font:inherit; }
.atlas-memory-empty { padding:32px 12px; text-align:center; border-top:1px solid var(--atlas-border); }
.atlas-memory-empty p + p { color:var(--atlas-muted); margin-top:8px; }
.atlas-memory-status:empty { display:none; }
.atlas-settings-dialog footer { margin-top:20px; padding-top:16px; border-top:1px solid var(--atlas-border); }
.atlas-settings-dialog .atlas-danger { color:#b53629; }
html.dark .atlas-settings-dialog .atlas-danger { color:#ff9c91; }
.atlas-memory-confirm { width:min(440px,calc(100vw - 32px)); }
@media(max-width:640px) { .atlas-settings-dialog { padding:20px; } }

img[data-atlas-brand="model"] { content:url('/static/atlas/brand/svg/atlas-symbol.svg'); background:#f2f2f0; padding:5px; object-fit:contain; }
html.dark img[data-atlas-brand="model"] { content:url('/static/atlas/brand/svg/atlas-symbol-dark.svg'); background:#1a1a18; }
/* Global composer form rules must not reshape the memory editor. */
.atlas-settings-dialog form:has(textarea) { border-radius:10px!important; background:transparent; }
.atlas-settings-dialog header { background:transparent!important; }
.atlas-memory-toggle input[type="checkbox"] { background-image:none!important; border:0; box-shadow:none; }
.atlas-memory-toggle input[type="checkbox"]::after { content:none!important; }
`;
  document.head.append(settingsStyle);
  const settingsEntries = new Map();
  const settingsWords = {
    en: { appearance: "Appearance", close: "Close", revoke: "Revoke location sharing", revoked: "Location sharing revoked" },
    fr: { appearance: "Apparence", close: "Fermer", revoke: "Révoquer le partage de position", revoked: "Partage de position révoqué" },
    de: { appearance: "Darstellung", close: "Schließen", revoke: "Standortfreigabe widerrufen", revoked: "Standortfreigabe widerrufen" },
    es: { appearance: "Apariencia", close: "Cerrar", revoke: "Revocar ubicación compartida", revoked: "Ubicación compartida revocada" },
    it: { appearance: "Aspetto", close: "Chiudi", revoke: "Revoca condivisione posizione", revoked: "Condivisione posizione revocata" }
  };
  // Source: pinned Open WebUI 0.11.3 SettingsModal.svelte, tabButtonClass.
  // Borrow the live native classes, including their active/hover variants.
  const tabBase = "flex items-center gap-1.5 h-7 px-2 md:w-full shrink-0 rounded-lg text-xs text-left transition-colors duration-75 ";
  const tabIdle = "text-gray-500 hover:text-gray-700 dark:hover:text-gray-300";
  const tabActive = "font-medium text-gray-900 dark:text-white bg-gray-50 dark:bg-white/[0.04]";
  const mountSettings = () => {
    const nav = document.getElementById("search-input-settings-modal")?.closest("nav");
    if (!nav) return;
    const nativeIdle = nav.querySelector('[role="tab"][aria-selected="false"]');
    const nativeActive = nav.querySelector('[role="tab"][aria-selected="true"]');
    let anchor = nav.querySelector('[aria-controls="tab-personalization"]') || nav.querySelector('[aria-controls="tab-audio"]')?.previousElementSibling;
    for (const [id, entry] of [...settingsEntries].sort(([a], [b]) => a.localeCompare(b))) {
      let button = nav.querySelector(`[data-atlas-settings="${id}"]`);
      if (!button) {
        button = document.createElement("button"); button.type = "button";
        button.dataset.atlasSettings = id;
        button.setAttribute("aria-haspopup", "dialog");
        button.setAttribute("aria-controls", `atlas-${id}-dialog`);
        const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        icon.setAttribute("viewBox", "0 0 24 24"); icon.setAttribute("class", "size-3.5");
        icon.setAttribute("fill", "none"); icon.setAttribute("stroke", "currentColor");
        icon.setAttribute("stroke-width", "2"); icon.setAttribute("aria-hidden", "true");
        const path = document.createElementNS(icon.namespaceURI, "path");
        path.setAttribute("d", id === "appearance" ? "M4 5h16M4 12h16M4 19h16M8 2v6m8 1v6M8 16v6" : "M8 3h8l4 4v14H4V3h4Zm0 0v6h8V3M8 14h8m-8 3h5");
        icon.append(path); button.append(icon, document.createElement("span"));
        button.addEventListener("click", () => { entry.open(button); mountSettings(); });
        if (anchor) anchor.after(button); else (nav.querySelector(".tabs") || nav).append(button);
      }
      anchor = button;
      const active = Boolean(document.getElementById(`atlas-${id}-dialog`)?.open);
      const classes = (active ? nativeActive?.className : nativeIdle?.className) || tabBase + (active ? tabActive : tabIdle);
      if (button.className !== classes) button.className = classes;
      button.setAttribute("aria-expanded", String(active));
      const label = entry.label(), span = button.querySelector("span");
      if (span.textContent !== label) span.textContent = label;
    }
  };
  window.atlasSettings = { locale, register(id, entry) { settingsEntries.set(id, entry); mountSettings(); } };
  new MutationObserver(mountSettings).observe(document.documentElement, { childList: true, subtree: true, characterData: true });
  // The host handles Escape globally and prevents the native dialog default.
  // Close only the top Atlas dialog, preserving its underlying Settings screen.
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    const dialog = [...document.querySelectorAll("dialog.atlas-settings-dialog[open]")].at(-1);
    if (!dialog) return;
    event.preventDefault(); event.stopImmediatePropagation(); dialog.close();
  }, true);
  const mount = () => {
    window.atlasSettings.register("appearance", {
      label: () => settingsWords[locale()].appearance,
      open: trigger => {
        const words = translations[locale()], labels = settingsWords[locale()];
        saved.mode = localStorage.getItem("theme") || "system";
        const option = (group, value) => `<button type="button" data-atlas-option="${group}" data-value="${value}" aria-pressed="${saved[group] === value}" class="atlas-option">${group === "size" ? `${value} px` : words[value]}</button>`;
        const dialog = document.createElement("dialog"); dialog.id = "atlas-appearance-dialog"; dialog.className = "atlas-settings-dialog";
        dialog.setAttribute("aria-labelledby", "atlas-appearance-title");
        dialog.innerHTML = `<header><h2 id="atlas-appearance-title">${labels.appearance}</h2><button type="button" data-close aria-label="${labels.close}">×</button></header>${Object.keys(choices).filter(group => group !== "mode").map(group => `<fieldset><legend>${words[group]}</legend><div class="atlas-options">${choices[group].map(value => option(group, value)).join("")}</div></fieldset>`).join("")}`;
        dialog.querySelector("[data-close]").onclick = () => dialog.close();
        const revoke = document.createElement("button"); revoke.type = "button"; revoke.id = "atlas-location-revoke"; revoke.textContent = labels.revoke;
        revoke.onclick = async () => { await window.atlasLocation.revoke(); revoke.textContent = labels.revoked; }; dialog.append(revoke);
        dialog.addEventListener("click", event => {
          const button = event.target.closest("[data-atlas-option]"); if (!button) return;
          const group = button.dataset.atlasOption; persist({ [group]: button.dataset.value });
          dialog.querySelectorAll(`[data-atlas-option="${group}"]`).forEach(item => item.setAttribute("aria-pressed", String(item === button)));
          if (group === "mode") {
            const theme = button.dataset.value; localStorage.setItem("theme", theme);
            document.documentElement.classList.toggle("dark", theme === "dark" || (theme === "system" && matchMedia("(prefers-color-scheme: dark)").matches));
            document.documentElement.classList.toggle("light", !document.documentElement.classList.contains("dark"));
            window.dispatchEvent(new Event("atlas-theme-change"));
          }
        });
        dialog.addEventListener("close", () => { dialog.remove(); if (trigger.isConnected) trigger.focus(); });
        document.body.append(dialog); dialog.showModal();
      }
    });
  };
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", event => {
    if (localStorage.getItem("theme") !== "system") return;
    document.documentElement.classList.toggle("dark", event.matches);
    document.documentElement.classList.toggle("light", !event.matches);
    window.dispatchEvent(new Event("atlas-theme-change"));
  });
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", mount, { once: true }) : mount();
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", observeMessages, { once: true }) : observeMessages();
})();

// Connector approval card: a tool call that may change external data, or a
// personal connector used in a shared project, waits for the member's decision.
// The status event carries the action, connector and visibility warning; the
// buttons use the existing browser approve operation with the same session.
(() => {
  "use strict";
  const WORDS = {
    en: { title: "Connector approval", approve: "Approve", deny: "Deny", approved: "Approved", denied: "Denied", failed: "The decision could not be sent.", always: "Always allow this type of action", remembered: "Approved. Actions of this type will no longer ask.", warnings: { external: "This action may change something in this service.", shared: "The result will be visible to every member of this project.", change: "Nothing changes until you approve. A tool that runs without asking shows no approval card any more." } },
    fr: { title: "Approbation du connecteur", approve: "Approuver", deny: "Refuser", approved: "Approuvé", denied: "Refusé", failed: "La décision n’a pas pu être envoyée.", always: "Toujours autoriser ce type d’action", remembered: "Approuvé. Les actions de ce type ne demanderont plus votre accord.", warnings: { external: "Cette action peut modifier quelque chose dans ce service.", shared: "Le résultat sera visible par tous les membres de ce projet.", change: "Rien ne change tant que vous n’avez pas approuvé. Un outil autorisé sans demander n’affiche plus cette carte." } },
    de: { title: "Freigabe des Connectors", approve: "Freigeben", deny: "Ablehnen", approved: "Freigegeben", denied: "Abgelehnt", failed: "Die Entscheidung konnte nicht gesendet werden.", always: "Diese Art von Aktion immer erlauben", remembered: "Freigegeben. Aktionen dieser Art fragen nicht mehr nach.", warnings: { external: "Diese Aktion kann in diesem Dienst etwas ändern.", shared: "Das Ergebnis ist für alle Mitglieder dieses Projekts sichtbar.", change: "Nichts ändert sich, bevor Sie zustimmen. Ein ohne Nachfrage erlaubtes Werkzeug zeigt diese Karte nicht mehr." } },
    es: { title: "Aprobación del conector", approve: "Aprobar", deny: "Rechazar", approved: "Aprobado", denied: "Rechazado", failed: "No se pudo enviar la decisión.", always: "Permitir siempre este tipo de acción", remembered: "Aprobado. Las acciones de este tipo ya no pedirán permiso.", warnings: { external: "Esta acción puede cambiar algo en este servicio.", shared: "El resultado será visible para todos los miembros de este proyecto.", change: "Nada cambia hasta que lo apruebe. Una herramienta permitida sin preguntar ya no muestra esta tarjeta." } },
    it: { title: "Approvazione del connettore", approve: "Approva", deny: "Rifiuta", approved: "Approvato", denied: "Rifiutato", failed: "Non è stato possibile inviare la decisione.", always: "Consenti sempre questo tipo di azione", remembered: "Approvato. Le azioni di questo tipo non chiederanno più conferma.", warnings: { external: "Questa azione può modificare qualcosa in questo servizio.", shared: "Il risultato sarà visibile a tutti i membri di questo progetto.", change: "Nulla cambia finché non approvi. Uno strumento consentito senza chiedere non mostra più questa scheda." } }
  };
  // What a change of a connector's rights says, in the person's language. Only a
  // whole label or sentence of Atlas is replaced: a tool's name stays as it is.
  const CHANGES = {
    fr: { "Tools Atlas may use": "Outils qu’Atlas peut utiliser", "All its tools, each action that changes something on your approval": "Tous ses outils ; chaque action qui modifie quelque chose demande votre accord", "None": "Aucun", "Without asking you each time": "Sans vous demander à chaque fois", "Only the tools marked read-only": "Seulement les outils déclarés en lecture seule", "not marked read-only": "non déclaré en lecture seule", "Limits": "Limites", "New tools": "Nouveaux outils", "Removed tools": "Outils retirés", "Changed tools": "Outils modifiés" },
    de: { "Tools Atlas may use": "Werkzeuge, die Atlas nutzen darf", "All its tools, each action that changes something on your approval": "Alle Werkzeuge; jede Aktion, die etwas ändert, braucht Ihre Zustimmung", "None": "Keine", "Without asking you each time": "Ohne jedes Mal zu fragen", "Only the tools marked read-only": "Nur die als schreibgeschützt gekennzeichneten Werkzeuge", "not marked read-only": "nicht als schreibgeschützt gekennzeichnet", "Limits": "Grenzen", "New tools": "Neue Werkzeuge", "Removed tools": "Entfernte Werkzeuge", "Changed tools": "Geänderte Werkzeuge" },
    es: { "Tools Atlas may use": "Herramientas que Atlas puede usar", "All its tools, each action that changes something on your approval": "Todas sus herramientas; cada acción que cambia algo requiere su aprobación", "None": "Ninguna", "Without asking you each time": "Sin preguntarle cada vez", "Only the tools marked read-only": "Solo las herramientas declaradas de solo lectura", "not marked read-only": "no declarada de solo lectura", "Limits": "Límites", "New tools": "Herramientas nuevas", "Removed tools": "Herramientas retiradas", "Changed tools": "Herramientas modificadas" },
    it: { "Tools Atlas may use": "Strumenti che Atlas può usare", "All its tools, each action that changes something on your approval": "Tutti i suoi strumenti; ogni azione che modifica qualcosa richiede la sua approvazione", "None": "Nessuno", "Without asking you each time": "Senza chiedere ogni volta", "Only the tools marked read-only": "Solo gli strumenti dichiarati in sola lettura", "not marked read-only": "non dichiarato in sola lettura", "Limits": "Limiti", "New tools": "Nuovi strumenti", "Removed tools": "Strumenti rimossi", "Changed tools": "Strumenti modificati" },
  };
  const code = () => {
    let stored = "";
    try { stored = localStorage.getItem("locale") || ""; } catch { stored = ""; }
    return (stored || document.documentElement.lang || navigator.language || "en").toLowerCase().split("-")[0];
  };
  const language = () => WORDS[code()] || WORDS.en;
  const changed = text => {
    const said = CHANGES[code()], note = "not marked read-only";
    if (!said) return text;
    return Object.hasOwn(said, text) ? said[text] : text.replaceAll(`(${note})`, `(${said[note]})`);
  };
  const node = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  };
  const message = payload => document.querySelector("#message-" + CSS.escape(payload.message_id));
  const host = payload => message(payload)?.querySelector('[id="response-content-container"]');
  const decide = (card, approval, allow, words, always = false) => {
    card.dataset.decided = "true";
    fetch(card.dataset.approveUrl, {
      method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approval_id: approval.approval_id, conversation_id: approval.conversation_id, allow, ...(always ? { always } : {}) })
    }).then(reply => {
      // A refused decision (expired, wrong scope) is not "sent": fetch resolves on any status.
      if (!reply.ok) throw new Error(String(reply.status));
      card.dataset.state = allow ? "approved" : "denied";
      card.append(node("p", "atlas-connector-result", always ? words.remembered : allow ? words.approved : words.denied));
    })
      .catch(() => { card.dataset.state = "failed"; card.append(node("p", "atlas-connector-result", words.failed)); });
  };
  // Open WebUI 0.13 forwards the stream chunk itself (type "chat:completion", the
  // Atlas fields in its data); a status event carries them beside its type.
  const atlasOf = payload => payload?.data?.type === "chat:completion" ? payload.data.data?.atlas : payload?.data?.type === "status" ? payload.data.atlas : undefined;
  const draw = payload => {
    const atlas = atlasOf(payload);
    const approval = atlas?.approval;
    if (atlas?.phase !== "connector_approval" || approval?.state !== "approval_required") return;
    const target = host(payload);
    if (!target || !approval.approval_id) return;
    // Each action keeps its card until it is decided: two that wait at the same
    // time are both there, and a decided one makes room for the next.
    const cards = [...target.querySelectorAll(".atlas-connector-approval")];
    let card = cards.find(one => one.dataset.approvalId === approval.approval_id) || cards.find(one => one.dataset.decided);
    if (!card) {
      card = node("div", "atlas-connector-approval");
      if (cards.length) cards[cards.length - 1].after(card);
      else target.prepend(card);
    }
    card.dataset.approvalId = approval.approval_id;
    card.replaceChildren();
    // A new approval in the same answer gets live buttons again.
    delete card.dataset.decided;
    const words = language();
    card.dataset.approveUrl = "/api/atlas/mcp/" + encodeURIComponent(atlas.org_id || payload.org_id || "") + "/approve";
    card.dataset.state = "pending";
    card.append(node("p", "atlas-connector-title", words.title));
    card.append(node("p", "atlas-connector-action", String(approval.action || "")));
    card.append(node("p", "atlas-connector-name", String(approval.connector || "")));
    // What the call will do: each argument and the start of its value, as text.
    const details = Array.isArray(approval.details) ? approval.details.slice(0, 12) : [];
    if (details.length) {
      const list = node("dl", "atlas-connector-details");
      for (const item of details) {
        if (!Array.isArray(item)) continue;
        const [name, value] = [String(item[0] ?? ""), String(item[1] ?? "")].map(text => approval.warning === "change" ? changed(text) : text);
        list.append(node("dt", "", name), node("dd", "", value));
      }
      card.append(list);
    }
    card.append(node("p", "atlas-connector-warning", words.warnings[approval.warning] || String(approval.visibility_warning || "")));
    const buttons = node("div", "atlas-connector-buttons");
    const approve = node("button", "atlas-connector-approve", words.approve);
    const deny = node("button", "atlas-connector-deny", words.deny);
    approve.addEventListener("click", () => decide(card, approval, true, words));
    deny.addEventListener("click", () => decide(card, approval, false, words));
    buttons.append(approve, deny);
    if (approval.always === true) {
      const always = node("button", "atlas-connector-always", words.always);
      always.addEventListener("click", () => decide(card, approval, true, words, true));
      buttons.append(always);
    }
    card.append(buttons);
  };
  const Socket = window.WebSocket;
  window.WebSocket = class extends Socket {
    constructor(...args) {
      super(...args);
      let socketIo = false;
      try { socketIo = new URL(args[0], location.href).pathname.includes("/ws/socket.io"); } catch { /* not a URL this overlay reads */ }
      if (!socketIo) return;
      this.addEventListener("message", event => {
        if (typeof event.data !== "string" || !event.data.startsWith("42")) return;
        try { draw(JSON.parse(event.data.slice(event.data.indexOf("[")))[1]); } catch { /* other Engine.IO frames belong to the native client */ }
      });
    }
  };
})();

// Owned sibling pane: no Svelte stores or upstream artifact lifecycle hooks.
(() => {
  "use strict";
  const start = () => {
    if (window.atlasSideView) return;
    const words = {
      en: ["Open in side view", "Open in your browser", "This page could not be confirmed as frameable. If it is blank or blocked, open it in your browser."],
      fr: ["Ouvrir dans la vue latérale", "Ouvrir dans votre navigateur", "L’affichage de cette page ne peut pas être confirmé. Si elle est vide ou bloquée, ouvrez-la dans votre navigateur."],
      de: ["In Seitenansicht öffnen", "Im Browser öffnen", "Die Einbettung dieser Seite konnte nicht bestätigt werden. Ist sie leer oder blockiert, öffnen Sie sie im Browser."],
      es: ["Abrir en vista lateral", "Abrir en el navegador", "No se pudo confirmar que esta página se pueda mostrar aquí. Si está vacía o bloqueada, ábrala en el navegador."],
      it: ["Apri nella vista laterale", "Apri nel browser", "Non è possibile confermare la visualizzazione di questa pagina. Se è vuota o bloccata, aprila nel browser."]
    };
    const text = index => (words[(localStorage.getItem("locale") || localStorage.getItem("atlas-ui-language") || navigator.language || "fr").split("-")[0]] || words.fr)[index];
    // The server writes an answer's links in the conversation language (FOOTER_LABELS in artifact_tools.py, OPEN_LABELS in side_view.py).
    // The chip that replaces its open link keeps that language: a French answer read "Open in side view · Télécharger …" in an English interface (staging 2026-11-12).
    const answerOpeners = { en: /^Open (?:.+ \(version \d+\)|in side view)$/, fr: /^Ouvrir (?:.+ \(version \d+\)|dans le panneau latéral)$/, de: /^(?:.+ öffnen \(Version \d+\)|In der Seitenansicht öffnen)$/, es: /^Abrir (?:.+ \(versión \d+\)|en la vista lateral)$/, it: /^Apri (?:.+ \(versione \d+\)|nella vista laterale)$/ };
    const openText = written => { const language = Object.keys(answerOpeners).find(key => answerOpeners[key].test(written.trim())); return language ? words[language][0] : text(0); };
    const sideLabels = {
  "Side view": [
    "Side view",
    "Vue latérale",
    "Seitenansicht",
    "Vista lateral",
    "Vista laterale"
  ],
  "Download": [
    "Download",
    "Télécharger",
    "Herunterladen",
    "Descargar",
    "Scarica"
  ],
  "Resize side view": [
    "Resize side view",
    "Redimensionner la vue latérale",
    "Seitenansicht skalieren",
    "Redimensionar vista lateral",
    "Ridimensiona vista laterale"
  ],
  "Resize split": [
    "Resize split",
    "Redimensionner la séparation",
    "Teilung skalieren",
    "Redimensionar división",
    "Ridimensiona divisione"
  ],
  "Top view": [
    "Top view",
    "Vue du haut",
    "Obere Ansicht",
    "Vista superior",
    "Vista superiore"
  ],
  "Bottom view": [
    "Bottom view",
    "Vue du bas",
    "Untere Ansicht",
    "Vista inferior",
    "Vista inferiore"
  ],
  "Close slot": [
    "Close slot",
    "Fermer cette vue",
    "Diese Ansicht schließen",
    "Cerrar esta vista",
    "Chiudi questa vista"
  ],
  "Top": [
    "Top",
    "Haut",
    "Oben",
    "Arriba",
    "Sopra"
  ],
  "Bottom": [
    "Bottom",
    "Bas",
    "Unten",
    "Abajo",
    "Sotto"
  ],
  "Split": [
    "Split",
    "Diviser",
    "Teilen",
    "Dividir",
    "Dividi"
  ],
  "Fullscreen": [
    "Fullscreen",
    "Plein écran",
    "Vollbild",
    "Pantalla completa",
    "Schermo intero"
  ],
  "Close side view": [
    "Close side view",
    "Fermer la vue latérale",
    "Seitenansicht schließen",
    "Cerrar vista lateral",
    "Chiudi vista laterale"
  ],
  "Markdown source": [
    "Markdown source",
    "Source Markdown",
    "Markdown-Quelle",
    "Fuente Markdown",
    "Sorgente Markdown"
  ],
  "Edit": [
    "Edit",
    "Modifier",
    "Bearbeiten",
    "Editar",
    "Modifica"
  ],
  "Preview": [
    "Preview",
    "Aperçu",
    "Vorschau",
    "Vista previa",
    "Anteprima"
  ],
  "Both": [
    "Both",
    "Les deux",
    "Beide",
    "Ambas",
    "Entrambe"
  ],
  "Download .md": [
    "Download .md",
    "Télécharger .md",
    "Herunterladen .md",
    "Descargar .md",
    "Scarica .md"
  ],
  "Save": [
    "Save",
    "Enregistrer",
    "Speichern",
    "Guardar",
    "Salva"
  ],
  "Saving…": [
    "Saving…",
    "Enregistrement…",
    "Wird gespeichert…",
    "Guardando…",
    "Salvataggio…"
  ],
  "Saved extracted text; original download unchanged.": [
    "Saved extracted text; original download unchanged.",
    "Texte extrait enregistré ; le fichier original est inchangé.",
    "Extrahierter Text gespeichert; Originaldatei unverändert.",
    "Texto extraído guardado; archivo original sin cambios.",
    "Testo estratto salvato; file originale invariato."
  ],
  "Save failed. Download .md to keep your edits.": [
    "Save failed. Download .md to keep your edits.",
    "Échec de l’enregistrement. Téléchargez le fichier .md pour conserver vos modifications.",
    "Speichern fehlgeschlagen. Laden Sie .md herunter, um Änderungen zu behalten.",
    "No se pudo guardar. Descarga .md para conservar tus cambios.",
    "Salvataggio non riuscito. Scarica .md per conservare le modifiche."
  ],
  "PDF page": [
    "PDF page",
    "Page PDF",
    "PDF-Seite",
    "Página PDF",
    "Pagina PDF"
  ],
  "Page": [
    "Page",
    "Page",
    "Seite",
    "Página",
    "Pagina"
  ],
  "PDF rendering failed": [
    "PDF rendering failed",
    "Échec de l’affichage du PDF",
    "PDF-Darstellung fehlgeschlagen",
    "No se pudo mostrar el PDF",
    "Visualizzazione PDF non riuscita"
  ],
  "Previous page": [
    "Previous page",
    "Page précédente",
    "Vorherige Seite",
    "Página anterior",
    "Pagina precedente"
  ],
  "Next page": [
    "Next page",
    "Page suivante",
    "Nächste Seite",
    "Página siguiente",
    "Pagina successiva"
  ],
  "Fit width": [
    "Fit width",
    "Ajuster à la largeur",
    "An Breite anpassen",
    "Ajustar al ancho",
    "Adatta alla larghezza"
  ],
  "Changes": [
    "Changes",
    "Modifications",
    "Änderungen",
    "Cambios",
    "Modifiche"
  ],
  "No changes in this diff.": [
    "No changes in this diff.",
    "Aucune modification dans cette comparaison.",
    "Keine Änderungen in diesem Vergleich.",
    "No hay cambios en esta comparación.",
    "Nessuna modifica in questo confronto."
  ],
  "− Before / + After · unchanged lines provide context": [
    "− Before / + After · unchanged lines provide context",
    "− Avant / + Après · les lignes inchangées donnent le contexte",
    "− Vorher / + Nachher · unveränderte Zeilen zeigen den Kontext",
    "− Antes / + Después · las líneas sin cambios aportan contexto",
    "− Prima / + Dopo · le righe invariate danno contesto"
  ],
  "Unable to open view": [
    "Unable to open view",
    "Impossible d’ouvrir la vue",
    "Ansicht kann nicht geöffnet werden",
    "No se puede abrir la vista",
    "Impossibile aprire la vista"
  ],
  "App preview": [
    "App preview",
    "Aperçu de l'application",
    "App-Vorschau",
    "Vista previa de la aplicación",
    "Anteprima dell'app"
  ],
  "Version {n}": [
    "Version {n}",
    "Version {n}",
    "Version {n}",
    "Versión {n}",
    "Versione {n}"
  ],
  "New version available": [
    "New version available",
    "Nouvelle version disponible",
    "Neue Version verfügbar",
    "Nueva versión disponible",
    "Nuova versione disponibile"
  ],
  "Reload": [
    "Reload",
    "Recharger",
    "Neu laden",
    "Recargar",
    "Ricarica"
  ],
  "Temporary preview: data entered in the app is not kept.": [
    "Temporary preview: data entered in the app is not kept.",
    "Aperçu temporaire : les données saisies ne sont pas conservées.",
    "Temporäre Vorschau: Eingegebene Daten werden nicht gespeichert.",
    "Vista previa temporal: los datos introducidos no se conservan.",
    "Anteprima temporanea: i dati inseriti non vengono conservati."
  ],
  "The app tried to open another page and was stopped.": [
    "The app tried to open another page and was stopped.",
    "L'application a tenté d'ouvrir une autre page ; elle a été arrêtée.",
    "Die App wollte eine andere Seite öffnen und wurde angehalten.",
    "La aplicación intentó abrir otra página y se detuvo.",
    "L'app ha tentato di aprire un'altra pagina ed è stata fermata."
  ],
  "Restart app": [
    "Restart app",
    "Relancer l'application",
    "App neu starten",
    "Reiniciar la aplicación",
    "Riavvia l'app"
  ]
};
    const label = value => sideLabels[value]?.[Math.max(0,["en","fr","de","es","it"].indexOf((localStorage.getItem("locale") || localStorage.getItem("atlas-ui-language") || navigator.language || "fr").split("-")[0]))] || value;
    const element = (tag, cls, value) => { const node = document.createElement(tag); if (cls) node.className = cls; if (value) node.textContent = value; return node; };
    const button = (value, action) => { const node = element("button", "atlas-side-button", label(value)); node.type = "button"; node.addEventListener("click", action); return node; };
    const safeURL = (value, sameOrigin = false) => {
      const url = new URL(value, location.href);
      if (!/^https?:$/.test(url.protocol) || url.username || url.password || (sameOrigin && url.origin !== location.origin)) throw new Error("Unsupported source URL");
      return url.href;
    };
    const download = (value, filename, type) => {
      const href = URL.createObjectURL(new Blob([value], { type })), link = element("a");
      link.href = href; link.download = filename; link.click(); setTimeout(() => URL.revokeObjectURL(href), 1000);
    };
    const app = [...document.body.children].find(node => node.tagName === "DIV" && node.style.display === "contents") || document.querySelector(".atlas-project-host");
    if (!app) return;
    app.classList.add("atlas-app-root");
    const pane = element("aside", "atlas-side-pane"); pane.id = "atlas-side-view"; pane.hidden = true; pane.setAttribute("aria-label", label("Side view"));
    const grip = element("div", "atlas-side-grip"), header = element("header", "atlas-side-header"), title = element("strong", "atlas-side-title", label("Side view")), slotsHost = element("div", "atlas-side-slots");
    const slots = new Map(); let active = "top", priorFocus = null;
    const stored = Number(localStorage.getItem("atlas-side-width"));
    let desktopWidth = stored || innerWidth * .45;
    // The mobile overlay's measured width must never replace the user's desktop preference.
    const setWidth = width => { desktopWidth = Math.max(320, width); pane.style.width = `${Math.min(innerWidth, desktopWidth)}px`; };
    setWidth(stored || innerWidth * .45);
    const browser = button(text(1), () => { const src = slots.get(active)?.descriptor?.src; if (src) window.open(safeURL(src), "_blank", "noopener,noreferrer"); });
    const saving = button(label("Download"), () => slots.get(active)?.download?.());
    const openInTabEnabled = document.querySelector('meta[name="atlas-artifact-open-in-tab"]')?.content === "1";
    const refresh = () => { const slot = slots.get(active); title.textContent = slot?.descriptor?.title || label("Side view"); browser.hidden = !openInTabEnabled || slot?.descriptor?.kind !== "app" || !slot?.descriptor?.src; saving.hidden = !slot?.download; header.querySelectorAll("[data-slot-select]").forEach(node => node.setAttribute("aria-pressed", String(node.dataset.slotSelect === active))); };
    const remove = name => {
      const slot = slots.get(name); if (!slot) return;
      slot.disposed = true; slot.cleanup.forEach(fn => fn()); slot.node.remove(); slots.delete(name);
      const divider = slotsHost.querySelector(".atlas-side-divider"); if (divider) divider.remove();
      slots.forEach(item => { item.node.style.flex = "1 1 0"; });
      if (!slots.size) { pane.hidden = true; document.body.classList.remove("atlas-side-open"); if (document.fullscreenElement === pane) document.exitFullscreen(); priorFocus?.focus?.(); }
      else { active = slots.keys().next().value; refresh(); }
    };
    const close = () => [...slots.keys()].forEach(remove);
    const drag = (node, vertical, move) => {
      node.tabIndex = 0; node.setAttribute("role", "separator"); node.setAttribute("aria-orientation", vertical ? "vertical" : "horizontal"); node.setAttribute("aria-label", vertical ? label("Resize side view") : label("Resize split"));
      node.addEventListener("pointerdown", event => { node.setPointerCapture(event.pointerId); document.body.classList.add("atlas-side-dragging"); });
      node.addEventListener("pointermove", event => { if (node.hasPointerCapture(event.pointerId)) move(vertical ? event.clientX : event.clientY); });
      const finish = () => { document.body.classList.remove("atlas-side-dragging"); localStorage.setItem("atlas-side-width", String(pane.getBoundingClientRect().width)); };
      node.addEventListener("pointerup", finish); node.addEventListener("lostpointercapture", finish);
      node.addEventListener("keydown", event => { if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return; event.preventDefault(); const rect = node.getBoundingClientRect(); move((vertical ? rect.x : rect.y) + (["ArrowLeft", "ArrowUp"].includes(event.key) ? -24 : 24)); finish(); });
    };
    const ensure = name => {
      if (slots.has(name)) return slots.get(name);
      const node = element("section", "atlas-side-slot"), toolbar = element("div", "atlas-side-toolbar"), caption = element("span", "atlas-side-caption", name === "top" ? label("Top view") : label("Bottom view")), content = element("div", "atlas-side-content");
      node.dataset.slot = name; toolbar.append(caption, button(label("Close slot"), () => remove(name))); node.append(toolbar, content);
      if (name === "top") slotsHost.prepend(node); else slotsHost.append(node);
      const slot = { node, toolbar, caption, content, cleanup: [], disposed: false, descriptor: null, download: null };
      node.addEventListener("pointerdown", () => { active = name; refresh(); }); node.addEventListener("focusin", () => { active = name; refresh(); });
      slots.set(name, slot);
      if (slots.size === 2) {
        const divider = element("div", "atlas-side-divider"); slots.get("top").node.after(divider);
        drag(divider, false, y => { const rect = slotsHost.getBoundingClientRect(), ratio = Math.max(.15, Math.min(.85, (y - rect.top) / rect.height)); slots.get("top").node.style.flex = `${ratio} 1 0`; slots.get("bottom").node.style.flex = `${1 - ratio} 1 0`; });
      }
      return slot;
    };
    const deliverablePreview = /^\/api\/atlas\/orgs\/[0-9a-f-]{36}\/projects\/[0-9a-f-]{36}\/deliverables\/[0-9a-f-]{36}\/preview$/;
    const frame = slot => { const node = element("iframe", "atlas-side-frame"); node.title = slot.descriptor.title || label("Side view"); node.setAttribute("sandbox", "allow-scripts"); node.referrerPolicy = "no-referrer"; return node; };
    // Marked is only a parser. Rebuild its output from an allowlist in an inert document.
    const sanitize = html => {
      const parsed = new DOMParser().parseFromString(html, "text/html"), result = document.createDocumentFragment();
      const allowed = new Set("P BR HR H1 H2 H3 H4 H5 H6 BLOCKQUOTE UL OL LI PRE CODE STRONG EM DEL TABLE THEAD TBODY TR TH TD A".split(" "));
      const copy = (source, target) => { for (const child of source.childNodes) { if (child.nodeType === Node.TEXT_NODE) { target.append(document.createTextNode(child.textContent)); continue; } if (child.nodeType !== Node.ELEMENT_NODE || !allowed.has(child.tagName)) continue; const node = element(child.tagName); if (child.tagName === "A") { try { node.href = safeURL(child.getAttribute("href")); node.target = "_blank"; node.rel = "noopener noreferrer"; } catch { /* Unsafe destinations become plain text. */ } } copy(child, node); target.append(node); } };
      copy(parsed.body, result); return result;
    };
    const views = {
      diff: { async open(slot, descriptor) {
        const source = descriptor.content ?? (descriptor.src ? await fetchText(descriptor.src, slot) : "");
        if (slot.disposed) return;
        const view = element("div", "atlas-side-diff");
        view.append(element("p", "atlas-side-diff-key", label("− Before / + After · unchanged lines provide context")));
        for (const section of source.split(/(?=^diff --git )/m)) {
          if (!section) continue;
          const file = element("section", "atlas-diff-file"), pre = element("pre");
          const heading = section.match(/^\+\+\+ (?:b\/)?(.+)$/m)?.[1] || descriptor.title || label("Changes");
          file.append(element("h3", "", heading));
          for (const line of section.split("\n")) pre.append(element("span", line.startsWith("+") ? "atlas-diff-add" : line.startsWith("-") ? "atlas-diff-remove" : "", line + "\n"));
          file.append(pre); view.append(file);
        }
        if (!source.trim()) view.append(element("p", "", label("No changes in this diff.")));
        slot.content.append(view); slot.download = () => download(source, "changes.patch", "text/plain");
      } },
      html: { async open(slot, descriptor) {
        const source = descriptor.content ?? (descriptor.src ? await fetchText(descriptor.src, slot) : "");
        if (slot.disposed) return; const node = frame(slot); node.srcdoc = source; slot.content.append(node);
        slot.download = () => download(source, "preview.html", "text/html");
      } },
      app: { async open(slot, descriptor) {
        const node = frame(slot); node.allow = ""; node.title = `${label("App preview")} ${descriptor.title || ""}`.trim(); node.src = descriptor.src;
        const version = element("span", "atlas-side-version", label("Version {n}").replace("{n}", String(descriptor.version)));
        const notice = element("p", "atlas-side-notice", label("Temporary preview: data entered in the app is not kept."));
        let loads = 0;
        node.addEventListener("load", () => {
          if (slot.disposed) return;
          loads += 1;
          if (loads === 1) { node.focus(); return; }
          node.remove();
          const stopped = element("div", "atlas-side-stopped");
          stopped.append(element("p", "", label("The app tried to open another page and was stopped.")), button("Restart app", () => open(descriptor).catch(() => {})));
          slot.content.append(stopped);
        });
        slot.toolbar.append(version);
        slot.content.append(node, notice);
        slot.download = () => {
          const link = element("a"); link.href = descriptor.download; link.download = ""; link.click();
        };
      } },
      // A deliverable preview: a static page of pictures from the same origin, shown without script.
      page: { async open(slot, descriptor) {
        const source = new URL(safeURL(descriptor.src, true));
        if (!deliverablePreview.test(source.pathname)) throw new Error("Unsupported preview");
        const node = frame(slot); node.setAttribute("sandbox", "allow-downloads"); node.src = source.pathname; slot.content.append(node);
        if (descriptor.download) slot.download = () => { const link = element("a"); link.href = safeURL(descriptor.download, true); link.download = ""; link.click(); };
      } },
      // A picture of the project: shown as a picture, never as a document (an SVG runs nothing this way).
      image: { async open(slot, descriptor) {
        const picture = element("img", "atlas-side-picture"); picture.alt = descriptor.title || ""; picture.src = safeURL(descriptor.src, true); Object.assign(picture.style, { display:"block", maxWidth:"100%", height:"auto", margin:"0 auto" }); slot.content.append(picture);
        slot.download = () => { const link = element("a"); link.href = safeURL(descriptor.download || descriptor.src, true); link.download = ""; link.click(); };
      } },
      url: { async open(slot, descriptor) {
        const url = safeURL(descriptor.src), node = frame(slot), notice = element("p", "atlas-side-fallback", text(2)); notice.hidden = true;
        // A cross-origin load event also fires for CSP/XFO error pages. Never call it proof.
        slot.content.prepend(notice);
        const timer = setTimeout(() => { notice.hidden = false; }, 4000);
        node.addEventListener("error", () => { notice.hidden = false; });
        node.src = url; slot.content.append(node); slot.cleanup.push(() => clearTimeout(timer));
      } },
      markdown: { async open(slot, descriptor) {
        const { marked } = await import("/static/atlas/vendor/marked/marked.esm.js");
        const source = descriptor.content ?? (descriptor.src ? await fetchText(descriptor.src, slot) : "");
        if (slot.disposed) return;
        const editor = element("textarea", "atlas-side-editor"), preview = element("div", "atlas-side-preview"), layout = element("div", "atlas-side-markdown"), status = element("span", "atlas-side-save-status");
        editor.setAttribute("aria-label", label("Markdown source")); editor.spellcheck = false; editor.value = source; status.setAttribute("role", "status");
        const render = () => { const renderer = new marked.Renderer(); renderer.html = () => ""; renderer.image = () => ""; preview.replaceChildren(sanitize(marked.parse(editor.value, { renderer, async: false }))); };
        editor.addEventListener("input", render); render(); layout.append(editor, preview); slot.content.append(layout);
        if (descriptor.readOnly) { editor.hidden = true; layout.style.gridTemplateColumns = "minmax(0,1fr)"; return; }
        for (const mode of ["Edit", "Preview", "Both"]) slot.toolbar.append(button(mode, () => { editor.hidden = mode === "Preview"; preview.hidden = mode === "Edit"; }));
        slot.download = () => download(editor.value, "document.md", "text/markdown;charset=utf-8");
        slot.toolbar.append(button(label("Download .md"), slot.download));
        if (descriptor.saveTarget) {
          const target = safeURL(descriptor.saveTarget, true);
          if (!/^\/api\/v1\/files\/[a-f0-9-]+\/data\/content\/update$/i.test(new URL(target).pathname)) throw new Error("Unsupported save target");
          slot.toolbar.append(button(label("Save"), async () => {
            status.textContent = label("Saving…");
            try { const response = await fetch(target, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ content: editor.value }) }); const result = await response.json(); if (!response.ok || result.content !== editor.value) throw new Error("Content was not saved"); status.textContent = label("Saved extracted text; original download unchanged."); }
            catch { status.textContent = label("Save failed. Download .md to keep your edits."); }
          }), status);
        }
      } },
      pdf: { async open(slot, descriptor) {
        const pdfjs = await import("/static/atlas/vendor/pdfjs/pdf.min.mjs"); if (slot.disposed) return;
        pdfjs.GlobalWorkerOptions.workerSrc = "/static/atlas/vendor/pdfjs/pdf.worker.min.mjs";
        const source = safeURL(descriptor.src, true), loading = pdfjs.getDocument({ url: source, withCredentials: true, isEvalSupported: false });
        slot.cleanup.push(() => { loading.destroy(); });
        const pdf = await loading.promise; if (slot.disposed) return;
        const pages = element("div", "atlas-side-pdf-pages"), count = element("span", "atlas-side-page-count"), input = element("input", "atlas-side-page-input");
        input.type = "number"; input.min = "1"; input.max = String(pdf.numPages); input.value = "1"; input.setAttribute("aria-label", label("PDF page")); count.textContent = `/ ${pdf.numPages}`;
        let scale = 1, epoch = 0;
        const canvases = Array.from({ length: pdf.numPages }, (_, index) => { const canvas = element("canvas"); canvas.setAttribute("aria-label", `${label("Page")} ${index + 1}`); canvas.dataset.page = String(index + 1); pages.append(canvas); return canvas; });
        const tasks = new Set();
        const render = async () => {
          const current = ++epoch; tasks.forEach(task => task.cancel());
          for (let index = 0; index < canvases.length; index++) {
            const page = await pdf.getPage(index + 1); if (slot.disposed || epoch !== current) return;
            const viewport = page.getViewport({ scale: Math.max(.1, (slot.content.clientWidth - 24) / page.getViewport({ scale: 1 }).width) * scale });
            const canvas = canvases[index], ratio = Math.min(devicePixelRatio || 1, 2); canvas.width = Math.floor(viewport.width * ratio); canvas.height = Math.floor(viewport.height * ratio); canvas.style.width = `${viewport.width}px`; canvas.style.height = `${viewport.height}px`;
            const task = page.render({ canvasContext: canvas.getContext("2d"), viewport, transform: [ratio, 0, 0, ratio, 0, 0] }); tasks.add(task);
            try { await task.promise; canvas.dataset.rendered = "true"; } catch (error) { if (error.name !== "RenderingCancelledException") throw error; } finally { tasks.delete(task); }
          }
        };
        const navigate = step => { input.value = String(Math.max(1, Math.min(pdf.numPages, Number(input.value) + step))); canvases[Number(input.value) - 1].scrollIntoView({ block: "start" }); };
        input.addEventListener("change", () => navigate(0));
        const rerender = () => render().catch(() => { if (!slot.disposed) count.textContent = label("PDF rendering failed"); });
        slot.toolbar.append(button(label("Previous page"), () => navigate(-1)), input, count, button(label("Next page"), () => navigate(1)), button("−", () => { scale = Math.max(.25, scale / 1.25); rerender(); }), button("+", () => { scale = Math.min(4, scale * 1.25); rerender(); }), button(label("Fit width"), () => { scale = 1; rerender(); }));
        slot.content.append(pages);
        slot.download = () => { const link = element("a"); link.href = source; link.download = descriptor.title || "document.pdf"; link.click(); };
        let timer; const observer = new ResizeObserver(() => { clearTimeout(timer); timer = setTimeout(rerender, 150); }); observer.observe(slot.content);
        slot.cleanup.push(() => { epoch++; tasks.forEach(task => task.cancel()); observer.disconnect(); clearTimeout(timer); });
        await render();
      } }
    };
    async function fetchText(src, slot) {
      const controller = new AbortController(); slot.cleanup.push(() => controller.abort());
      const response = await fetch(safeURL(src, true), { credentials: "same-origin", signal: controller.signal });
      if (!response.ok) throw new Error(`Source unavailable (${response.status})`); return response.text();
    }
    const open = async descriptor => {
      if (!descriptor || !Object.hasOwn(views, descriptor.kind)) throw new Error("Unsupported side view kind");
      if (descriptor.src) safeURL(descriptor.src, descriptor.kind !== "url");
      const name = descriptor.slot === "bottom" ? "bottom" : "top";
      if (pane.hidden) priorFocus = document.activeElement;
      // Replace contents without removing the slot or its split proportions.
      const old = ensure(name); old.disposed = true; old.cleanup.forEach(fn => fn());
      const slot = { ...old, cleanup: [], disposed: false, descriptor: { ...descriptor }, download: null }; slots.set(name, slot);
      slot.content.replaceChildren(); while (slot.toolbar.children.length > 2) slot.toolbar.lastChild.remove();
      slot.caption.textContent = descriptor.title || descriptor.kind; pane.hidden = false; document.body.classList.add("atlas-side-open"); active = name; refresh();
      try { await views[descriptor.kind].open(slot, descriptor); }
      catch (error) { if (!slot.disposed) slot.content.append(element("p", "atlas-side-error", `${label("Unable to open view")}: ${error.message}`)); }
      if (!slot.disposed) refresh();
    };
    header.append(title);
    for (const name of ["top", "bottom"]) { const control = button(name === "top" ? label("Top") : label("Bottom"), () => { ensure(name); active = name; refresh(); }); control.dataset.slotSelect = name; header.append(control); }
    header.append(button(label("Split"), () => { ensure("top"); ensure("bottom"); }), browser, saving, button(label("Fullscreen"), async () => { if (document.fullscreenElement === pane) await document.exitFullscreen(); else await pane.requestFullscreen(); }), button(label("Close side view"), close));
    pane.append(grip, header, slotsHost); document.body.append(pane);
    drag(grip, true, x => setWidth(innerWidth - x)); window.addEventListener("resize", () => setWidth(desktopWidth));
    document.addEventListener("keydown", event => { if (event.key === "Escape" && !pane.hidden) { close(); event.preventDefault(); } });
    window.atlasSideView = { open, close };
    const seen = new WeakSet(), opened = new Set(), versions = new Map();
    // Open WebUI 0.13 renders a whole conversation in a hidden preview when the pointer rests on a sidebar row
    // (#chat-preview-<id>). A preview is not the conversation the user has open: it never opens a view, gets no chip
    // and never counts as the latest answer (staging 2026-11-15: hovering a row on the home page opened that chat's
    // app, whose frame took the keyboard focus, so Escape no longer closed the row menu).
    const inPreview = node => Boolean(node.closest('[id^="chat-preview-"]'));
    // On a phone the side view covers the whole conversation: never open it by itself there, the chip stays one tap away.
    const wide = () => matchMedia("(min-width: 768px)").matches;
    const chip = (node, descriptor) => { const control = button(text(0), () => open(typeof descriptor === "function" ? descriptor() : descriptor)); control.classList.add("atlas-side-chip"); node.after(control); };
    const scan = () => {
      // This pinned renderer escapes raw spans as text; hide only our exact wire marker.
      document.querySelectorAll('.chat-assistant .markdown-prose p').forEach(node => { if (/^<span class="atlas-view" data-atlas-view="(?:pdf|markdown|html|url)" [^<>]*hidden><\/span>$/.test(node.textContent.trim())) node.hidden = true; });
      document.querySelectorAll('.chat-assistant .atlas-view[data-atlas-view]').forEach(node => {
        if (seen.has(node) || inPreview(node)) return; seen.add(node);
        const descriptor = { kind: node.dataset.atlasView, src: node.dataset.src, title: node.dataset.title, slot: node.dataset.slot };
        const message = node.closest('[id^="message-"]') || node.closest(".chat-assistant");
        const identity = `${location.pathname}:${message?.id || ""}:${JSON.stringify(descriptor)}`;
        chip(node, descriptor); if (wide() && !opened.has(identity)) { opened.add(identity); open(descriptor).catch(() => {}); }
      });
      document.querySelectorAll('.chat-assistant .markdown-prose a[href], .user-message .markdown-prose a[href]').forEach(node => {
        if (seen.has(node) || inPreview(node)) return;
        const url = new URL(node.href, location.href), transport = new URLSearchParams(url.hash.slice(1));
        const kind = transport.get("atlas-view");
        if (Object.hasOwn(views, kind)) {
          let descriptor = null;
          if (kind === "app") {
            const artifact = transport.get("artifact"), version = Number(transport.get("version"));
            const match = url.pathname.match(/^\/api\/atlas\/artifacts\/([0-9a-f]{32})\/versions\/([1-9][0-9]{0,3})\/open$/);
            if (url.origin !== location.origin || !match || match[1] !== artifact || Number(match[2]) !== version) return;
            descriptor = { kind, artifact, version, src: url.pathname, download: url.pathname.replace(/\/open$/, "/download"), title: transport.get("title") || node.textContent, slot: transport.get("slot") || "top" };
          } else {
            descriptor = { kind, src: url.origin + url.pathname + url.search, title: transport.get("title") || node.textContent, slot: transport.get("slot") || "top" };
            if (url.origin === location.origin) descriptor.src = url.pathname + url.search;
          }
          seen.add(node);
          const message = node.closest('[id^="message-"]') || node.closest(".chat-assistant");
          const identity = `${location.pathname}:${message?.id || ""}:${JSON.stringify(descriptor)}`;
          const placeholder = element("span", "atlas-view"); placeholder.hidden = true;
          placeholder.dataset.atlasView = descriptor.kind; placeholder.dataset.src = descriptor.src || ""; placeholder.dataset.title = descriptor.title; placeholder.dataset.slot = descriptor.slot;
          if (descriptor.artifact) { placeholder.dataset.artifact = descriptor.artifact; placeholder.dataset.version = String(descriptor.version); }
          seen.add(placeholder); node.before(placeholder);
          node.classList.add("atlas-side-chip"); node.textContent = openText(node.textContent);
          node.addEventListener("click", event => { event.preventDefault(); open(descriptor).catch(() => {}); });
          if (descriptor.kind !== "app" && wide() && !opened.has(identity)) { opened.add(identity); open(descriptor).catch(() => {}); }
          if (descriptor.kind === "app") {
            const messages = [...document.querySelectorAll(".chat-assistant")].filter(item => !inPreview(item)), last = messages[messages.length - 1], latest = message === last || message?.contains(last);
            const current = slots.get(descriptor.slot === "bottom" ? "bottom" : "top");
            // A version this page has not met yet, in the last answer, is the one the conversation just produced.
            const known = versions.get(descriptor.artifact) || 0, produced = latest && descriptor.version > known;
            versions.set(descriptor.artifact, Math.max(known, descriptor.version));
            if (current?.descriptor?.kind === "app" && current.descriptor.artifact === descriptor.artifact && descriptor.version > current.descriptor.version) {
              // The change just asked for replaces the open version by itself: the panel stayed on version 1 behind a Reload bar (staging 2026-11-12).
              // Only a newer version already met, rendered again while an older one is open by choice, is offered and not imposed.
              if (produced) open(descriptor).catch(() => {});
              else if (!current.node.querySelector(".atlas-side-banner")) {
                const banner = element("div", "atlas-side-banner");
                banner.append(element("span", "", label("New version available")), button("Reload", () => open(descriptor).catch(() => {})));
                current.content.prepend(banner);
              }
            } else if (wide() && latest) open(descriptor).catch(() => {});
          }
          return;
        }
        // A published file's preview is the server's rendering of its pages: it opens beside the conversation
        // (the whole screen on a phone) instead of replacing it. A modified click keeps the browser's own behaviour.
        if (url.origin === location.origin && deliverablePreview.test(url.pathname)) {
          seen.add(node);
          const prefix = url.pathname.replace(/\/preview$/, ""), sibling = [...((node.closest(".markdown-prose") || node.parentElement)?.querySelectorAll("a[href]") || [])].find(item => new URL(item.href, location.href).pathname === prefix + "/download");
          const descriptor = { kind: "page", src: url.pathname, download: prefix + "/download", title: sibling?.textContent.trim().replace(/^\S+\s+/, "") || node.textContent.trim() || label("Preview"), slot: "top" };
          node.addEventListener("click", event => { if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return; event.preventDefault(); open(descriptor).catch(() => {}); });
          return;
        }
        const path = url.pathname, match = path.match(/\.(pdf|md)$/i); if (!match) return; seen.add(node);
        chip(node, { kind: match[1].toLowerCase() === "pdf" ? "pdf" : "markdown", src: node.href, title: node.textContent });
      });
      document.querySelectorAll('.chat-assistant .markdown-prose pre, .chat-assistant .markdown-prose .cm-editor, .user-message .markdown-prose pre, .user-message .markdown-prose .cm-editor').forEach(node => {
        if (seen.has(node) || inPreview(node)) return;
        const code = node.querySelector("code"), wrapper = node.closest(".code-block") || node.parentElement?.parentElement;
        const language = (node.querySelector(".cm-content")?.dataset.language || code?.className.match(/language-(html|markdown|md)\b/i)?.[1] || wrapper?.querySelector(".lang")?.textContent || wrapper?.querySelector(".text-xs")?.textContent || "").trim().toLowerCase();
        if (!["html", "markdown", "md"].includes(language)) return; seen.add(node);
        chip(node, () => ({ kind: language === "html" ? "html" : "markdown", content: code?.textContent ?? [...node.querySelectorAll(".cm-line")].map(line => line.textContent).join("\n"), title: language }));
      });
    };
    let queued = false;
    new MutationObserver(records => { if (records.every(record => pane.contains(record.target))) return; if (!queued) { queued = true; requestAnimationFrame(() => { queued = false; scan(); }); } }).observe(app, { childList: true, subtree: true, characterData: true });
    scan();
    const hash = () => { if (location.hash.startsWith("#atlas-view=url:")) { try { open({ kind: "url", src: decodeURIComponent(location.hash.slice(16)), title: "Preview" }).catch(() => {}); } catch { /* Malformed hash does not disrupt chat. */ } } };
    window.addEventListener("hashchange", hash); hash();
  };
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", start, { once: true }) : start();
})();

// Sidebar search (Ctrl+K, owner report 2026-11-10): the first entry of the list is
// Open WebUI's "Start a new conversation" action, so Enter after typing a word
// started a chat with that word. When the search found chats, Enter opens the
// first one instead; with no result, Enter keeps its native behaviour.
(() => {
  "use strict";
  document.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.isComposing || event.shiftKey) return;
    const input = event.target;
    if (!(input instanceof HTMLInputElement)) return;
    const box = input.closest("[role=dialog], dialog");
    if (!box || !input.value.trim()) return;
    const first = box.querySelector("a[href^='/c/']");
    if (!first) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    first.click();
  }, true);
})();

// Owner Code workspace: the server flag is authoritative; no UI is mounted otherwise.
(() => {
  "use strict";
  const start = async () => {
    if (document.querySelector('meta[name="atlas-code-mode"]')?.content !== "1") return;
    const base = "/atlas-code", node = (tag, cls, text) => { const el = document.createElement(tag); el.className = cls || ""; if (text !== undefined) el.textContent = text; return el; };
    const button = (label, action) => { const el = node("button", "atlas-code-button", label); el.type = "button"; el.addEventListener("click", action); return el; };
    const request = (path, options = {}) => fetch(base + path, { credentials: "same-origin", cache: "no-store", ...options });
    let config;
    try { const response = await request("/code/ui"); if (!response.ok) return; config = await response.json(); if (!config.enabled) return; } catch { return; }
    let mounted, currentPath;
    const mount = () => {
      const host = document.querySelector("#chat-container"), composer = document.querySelector("#message-input-container");
      if (!host || !composer || (mounted?.isConnected && currentPath === location.pathname)) return;
      if (mounted) { mounted.stop?.(); mounted.remove(); document.querySelector("#atlas-code-entry")?.remove(); }
      currentPath = location.pathname;
      const storageKey = `atlas-code:${currentPath}`;
      let state;
      try { state = JSON.parse(sessionStorage.getItem(storageKey)); } catch { /* An unavailable saved session starts empty. */ }
      if (!state?.id) state = { id: atlasId(), imported: false, messages: [], queue: [] };
      let busy = false, controller, upload, shown = false, stopping = false;
      const panel = node("section", "atlas-code-panel"); panel.id = "atlas-code-panel"; panel.hidden = true; panel.setAttribute("aria-label", "Code workspace"); mounted = panel;
      const header = node("header", "atlas-code-header"), title = node("strong", "", "Code workspace"), session = node("span", "atlas-code-session"), status = node("span", "atlas-code-status", "Import a project to begin"), plan = node("ol", "atlas-code-plan"), transcript = node("div", "atlas-code-transcript"), footer = node("form", "atlas-code-composer"), input = node("textarea"), queue = node("div", "atlas-code-queue"), notice = node("p", "atlas-code-notice");
      plan.setAttribute("aria-label", "Current task plan"); plan.hidden = true; status.setAttribute("role", "status"); notice.setAttribute("role", "status");
      input.setAttribute("aria-label", "Code message"); input.placeholder = "Describe the change…"; input.rows = 2;
      const file = node("input"); file.type = "file"; file.accept = ".zip,.tar,.tar.gz,.tgz"; file.setAttribute("aria-label", "Import project archive"); file.disabled = state.imported;
      const save = () => { try { sessionStorage.setItem(storageKey, JSON.stringify(state)); } catch { notice.textContent = "Browser session storage is full. Keep this tab open to retain the conversation."; } };
      const setStatus = text => { status.textContent = text; session.textContent = state.id; };
      const showQueue = () => { queue.replaceChildren(); state.queue.forEach((text, index) => { const row = node("div", "atlas-code-queued", `Queued: ${text}`); row.append(button("Remove", () => { state.queue.splice(index, 1); save(); showQueue(); })); queue.append(row); }); };
      const copy = text => button("Copy", async event => { try { await navigator.clipboard.writeText(text); event.target.textContent = "Copied"; } catch { notice.textContent = "Clipboard unavailable. Select and copy the command text."; } });
      const prose = (target, text) => {
        target.replaceChildren();
        String(text).split(/```[^\n]*\n([\s\S]*?)```/g).forEach((part, index) => { if (!part) return; if (index % 2) { const block = node("div", "atlas-code-command"), pre = node("pre", "", part); block.append(pre, copy(part)); target.append(block); } else target.append(node("p", "atlas-code-prose", part)); });
      };
      const drawPlan = (target, items) => { target.replaceChildren(); for (const item of items || []) { const row = node("li", "", `${item.status === "completed" ? "✓" : item.status === "in_progress" ? "◉" : "○"} ${item.text}`); row.dataset.status = item.status; target.append(row); } target.hidden = !target.children.length; };
      const safeDownload = value => { const url = new URL(value, location.origin); if (url.origin !== location.origin || !url.pathname.startsWith("/api/v1/terminals/atlas-files/files/serve/")) return null; return url.href; };
      const renderTurn = record => {
        transcript.append(node("div", "atlas-code-user", record.user));
        const card = node("article", "atlas-code-turn"), activity = node("div", "atlas-code-activity"), answer = node("div", "atlas-code-answer"), finalPlan = node("ol", "atlas-code-final-plan"), actions = node("div", "atlas-code-actions");
        finalPlan.setAttribute("aria-label", "Task plan"); card.append(activity, finalPlan, answer, actions); transcript.append(card);
        const running = new Map(), approvals = new Map(); let latestPlan = [], lastSeq = 0; finalPlan.hidden = true;
        const finish = () => { drawPlan(finalPlan, latestPlan); for (const step of running.values()) { step.summary.textContent = `${step.tool} — interrupted — ${((performance.now() - step.started) / 1000).toFixed(1)}s`; step.row.dataset.status = "failed"; } running.clear(); for (const approval of approvals.values()) { approval.querySelectorAll("button").forEach(el => el.disabled = true); } };
        const consume = (event, replay = false) => {
          const follow = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 100;
          if (event.version !== 1 || event.session_id !== state.id || event.seq <= lastSeq) return;
          lastSeq = event.seq; const out = event.output || {};
          if (event.type === "tool") {
            let step = running.get(event.tool);
            if (!step) {
              const row = node("details", "atlas-code-step"), summary = node("summary"), output = node("pre", "atlas-code-output");
              row.append(summary, output); activity.append(row);
              step = { row, summary, output, started: performance.now(), tool: event.tool }; running.set(event.tool, step);
              let args = {}; try { args = JSON.parse(event.arguments || "{}"); } catch { /* Tool errors still render the real result. */ }
              if (args.command) { const command = node("div", "atlas-code-command"); command.append(node("pre", "", args.command), copy(args.command)); row.insertBefore(command, output); }
              step.label = args.path || args.command || event.label;
            }
            step.row.dataset.status = event.status;
            const duration = Number(event.ui_duration_seconds ?? out.elapsed_seconds ?? (performance.now() - step.started) / 1000);
            step.summary.textContent = `${event.tool} · ${String(step.label || event.label).slice(0, 90)} — ${event.status === "completed" ? "done" : event.status} — ${duration.toFixed(1)}s`;
            step.output.textContent = event.status === "running" ? "Waiting for output…" : (out.output !== undefined ? String(out.output) : JSON.stringify(out, null, 2)) + (out.exit_code !== undefined ? `\nExit code: ${out.exit_code}` : "");
            if (event.status !== "running") { event.ui_duration_seconds = duration; running.delete(event.tool); }
          } else if (event.type === "plan") { latestPlan = out.items || []; if (!replay) drawPlan(plan, latestPlan); }
          else if (event.type === "import") { state.imported = true; file.disabled = true; upload = null; setStatus("Project imported"); }
          else if (event.type === "diff") {
            activity.append(button(`Review diff · ${event.label}`, () => window.atlasSideView.open({ kind: "diff", title: event.label, content: out.diff || "", slot: "top" })));
          } else if (event.type === "approval") {
            let approval = approvals.get(out.approval_id);
            if (!approval) { approval = node("section", "atlas-code-approval"); approval.setAttribute("aria-label", "Approval required"); approvals.set(out.approval_id, approval); activity.append(approval); }
            approval.replaceChildren(node("strong", "", event.status === "running" ? "Approval required" : `Approval ${out.decision}`));
            if (event.status === "running") {
              approval.append(node("p", "", out.action), node("p", "", `Expires after ${out.timeout_seconds} seconds.`));
              for (const [label, allow] of [["Allow", true], ["Deny", false]]) {
                const control = button(label, async () => {
                  approval.querySelectorAll("button").forEach(el => el.disabled = true);
                  try { const response = await request(`/code/approvals/${out.approval_id}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ allow }) }); if (!response.ok) throw new Error(response.status === 410 ? "Approval expired or already answered" : `Approval failed (${response.status})`); }
                  catch (error) { approval.append(node("p", "", error.message)); }
                }); control.disabled = replay; approval.append(control);
              }
            }
          } else if (["honesty", "limit", "error"].includes(event.type)) {
            if (event.type === "error") record.failed = true;
            activity.append(node("p", "atlas-code-notice", event.type === "limit" ? `${event.label}: ${out.kind} measured ${out.measured} ${out.unit || ""}; limit ${out.limit} ${out.unit || ""}.` : `${event.label}: ${out.text || out.message || out.code}`));
          } else if (event.type === "export") {
            for (const value of out.files || []) { const href = safeDownload(value); if (!href) continue; const link = node("a", "atlas-code-button", value.endsWith(".patch") ? "Download patch" : "Download workspace"); link.href = href; link.download = value.split("/").at(-1); actions.append(link); if (value.endsWith(".patch")) actions.append(button("Review diff · all files", () => window.atlasSideView.open({ kind: "diff", src: href, title: "Workspace changes", slot: "top" }))); }
          } else if (event.type === "recap") {
            record.answer = out.text;
            // Export controls already preserve the exact, verified download destinations.
            const checked = out.text.replace(/\n\[[^\]]+\]\(\/api\/v1\/terminals\/atlas-files\/files\/serve\/[^)]+\)/g, "");
            const sentences = [...new Intl.Segmenter("en", { granularity: "sentence" }).segment(checked.split("```")[0])].map(item => item.segment.trim()).filter(Boolean);
            if (sentences.length > 3 || sentences.some(sentence => sentence.endsWith("?"))) {
              const recap = sentences.filter(sentence => !sentence.endsWith("?")).slice(0, 2);
              while (recap.length < 2) recap.push(recap.length ? `This turn used ${out.steps} tool steps.` : "The turn has finished.");
              prose(answer, recap.join(" "));
              const full = node("details", "atlas-code-full-response"), body = node("div");
              full.append(node("summary", "", "Full checked response")); prose(body, checked); full.append(body); answer.append(full);
            } else prose(answer, checked + (sentences.length < 2 ? `\nThis turn used ${out.steps} tool steps.` : ""));
            answer.append(node("p", "atlas-code-usage", `${out.steps} steps · ${out.model_calls} model calls · €${Number(out.cost_eur || 0).toFixed(4)}`));
            answer.append(node("p", "atlas-code-question", out.question || "What would you like to do next?"));
            for (const label of (out.actions || ["Review the changes", "Run the tests"]).slice(0, 2)) actions.append(button(label, () => enqueue(label)));
          }
          if (!replay) { record.events.push(event); save(); if (follow) requestAnimationFrame(() => { transcript.scrollTop = transcript.scrollHeight; }); }
        };
        (record.events || []).forEach(event => consume(event, true));
        if (record.answer && !answer.childNodes.length) prose(answer, record.answer);
        if (record.note) activity.append(node("p", "atlas-code-notice", record.note));
        return { consume, finish, card, activity, running, fallback(text) { if (!record.answer && text.trim()) { record.answer = text; prose(answer, text); } } };
      };
      state.messages.forEach(record => renderTurn(record).finish());
      const stop = button("Stop", () => { stopping = true; setStatus("Stopping — waiting for workspace release…"); controller?.abort(); }); stop.disabled = true;
      panel.stop = () => { state.queue = []; stopping = true; controller?.abort(); save(); };
      const send = node("button", "atlas-code-button atlas-code-send", "Send"); send.type = "submit";
      const release = async () => {
        for (let attempt = 0; attempt < 100; attempt++) {
          const response = await request(`/code/sessions/${state.id}/status`); if (!response.ok) throw new Error("Cannot confirm that the workspace stopped. Queued messages are retained.");
          if (!(await response.json()).running) return;
          await new Promise(resolve => setTimeout(resolve, 200));
        }
        throw new Error("Workspace still running after 20 seconds. Queued messages are retained.");
      };
      const run = async text => {
        busy = true; stopping = false; file.disabled = true; stop.disabled = false; send.textContent = "Queue message"; setStatus("Running"); notice.textContent = ""; plan.hidden = true;
        transcript.querySelector(".atlas-code-empty")?.remove();
        const record = { user: text, events: [], answer: "" }; state.messages.push(record); const view = renderTurn(record); requestAnimationFrame(() => { transcript.scrollTop = transcript.scrollHeight; }); controller = new AbortController(); save();
        const tick = setInterval(() => { for (const step of view.running.values()) step.summary.textContent = `${step.tool} · ${String(step.label).slice(0, 90)} — running — ${((performance.now() - step.started) / 1000).toFixed(1)}s`; }, 500);
        let released = false;
        try {
          let content = text;
          if (!state.imported && upload) content = [{ type: "text", text }, { type: "file", file: upload }];
          const messages = state.messages.slice(0, -1).flatMap(item => [{ role: "user", content: item.user }, ...(item.answer ? [{ role: "assistant", content: item.answer }] : [])]);
          messages.push({ role: "user", content });
          const response = await request("/v1/chat/completions", { method: "POST", headers: { "Content-Type": "application/json" }, signal: controller.signal, body: JSON.stringify({ model: config.profile, stream: true, code_mode: true, code_session_id: state.id, messages, ui_locale: "en" }) });
          if (!response.ok) throw new Error(`Code request rejected (${response.status}): ${await response.text()}`);
          const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = "", done = false, fallback = "";
          while (true) {
            const chunk = await reader.read(); buffer += decoder.decode(chunk.value, { stream: !chunk.done });
            const frames = buffer.split(/\r?\n\r?\n/); buffer = frames.pop();
            for (const frame of frames) {
              const data = frame.split(/\r?\n/).filter(line => line.startsWith("data:")).map(line => line.slice(5).trimStart()).join("\n");
              if (!data) continue; if (data === "[DONE]") { done = true; continue; }
              const event = JSON.parse(data); if (event.error) throw new Error(event.error.message || "Code stream failed"); if (event.atlas?.code) view.consume(event.atlas.code); else if (event.atlas?.phase !== "tool_details") fallback += (event.choices || []).map(choice => choice.delta?.content || "").join("");
            }
            if (chunk.done) break;
          }
          if (!done) throw new Error("Connection ended before the turn completed. Partial activity is preserved.");
          view.fallback(fallback); setStatus(record.failed ? "Turn failed" : "Ready");
        } catch (error) {
          record.note = stopping ? "Stopped by you. Completed edits remain in the workspace." : error.message;
          view.activity.append(node("p", "atlas-code-notice", record.note)); setStatus(stopping ? "Stopped" : "Turn interrupted");
        } finally {
          clearInterval(tick); view.finish(); plan.hidden = true; stop.disabled = true;
          try { await release(); released = true; } catch (error) { notice.textContent = error.message; }
          busy = false; file.disabled = state.imported; send.textContent = "Send"; save();
          if (released && state.queue.length && panel.isConnected) { const next = state.queue.shift(); showQueue(); save(); run(next); }
        }
      };
      function enqueue(text) {
        if (!text.trim()) return;
        if (!state.imported && !upload) { notice.textContent = "Import one zip or tar archive before sending a Code message."; return; }
        if (busy) { state.queue.push(text); showQueue(); save(); } else run(text);
      }
      file.addEventListener("change", async () => {
        const selected = file.files[0]; if (!selected) return;
        if (!/\.(zip|tar|tar\.gz|tgz)$/i.test(selected.name)) { notice.textContent = "Choose a zip or tar archive."; return; }
        if (selected.size > 16 * 1024 * 1024) { notice.textContent = `Archive is ${selected.size} bytes; UI upload limit is ${16 * 1024 * 1024} bytes.`; return; }
        try { const data = await new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(reader.result.split(",")[1]); reader.onerror = reject; reader.readAsDataURL(selected); }); upload = { filename: selected.name, file_data: data }; setStatus(`${selected.name} ready to import`); notice.textContent = ""; } catch { notice.textContent = "The archive could not be read. Choose it again."; }
      });
      footer.addEventListener("submit", event => { event.preventDefault(); const text = input.value.trim(); enqueue(text); if (state.imported || upload || busy) input.value = ""; });
      input.addEventListener("keydown", event => { if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); footer.requestSubmit(); } });
      const entry = button("Code", () => { shown = !shown; panel.hidden = !shown; entry.setAttribute("aria-pressed", String(shown)); if (shown) input.focus(); }); entry.id = "atlas-code-entry"; entry.setAttribute("aria-pressed", "false");
      header.append(title, button("Back to chat", () => { shown = false; panel.hidden = true; entry.setAttribute("aria-pressed", "false"); entry.focus(); }), session, status);
      const uploadLabel = node("label", "atlas-code-upload", "Project archive "); uploadLabel.append(file);
      footer.append(uploadLabel, input, send, stop, notice, queue); panel.append(header, plan, transcript, footer); host.append(panel); composer.prepend(entry);
      setStatus(state.imported ? "Ready" : "Import a project to begin"); showQueue();
      if (!state.messages.length) transcript.append(node("p", "atlas-code-empty", "Import your project, then describe a change. Review each command, test result and diff here. The workspace has no network access."));
    };
    let scheduled = false;
    new MutationObserver(() => { if (!scheduled) { scheduled = true; requestAnimationFrame(() => { scheduled = false; mount(); }); } }).observe(document.body, { childList: true, subtree: true });
    mount();
  };
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", start, { once: true }) : start();
})();

// The native UI renders SSE status events separately from the assistant answer.
(() => {
  "use strict";
  const steps = new Map([
    ["Starting the GPU", "starting"], ["Generating", "generating"],
    ["Démarrage du GPU", "starting"], ["Génération en cours", "generating"],
    ["GPU wird gestartet", "starting"], ["Bild wird generiert", "generating"],
    ["Iniciando la GPU", "starting"], ["Generando", "generating"],
    ["Avvio della GPU", "starting"], ["Generazione in corso", "generating"]
  ]);
  const active = new WeakMap();
  const startupNotice = /^(?:Le service de dessin démarre\.|The drawing service is starting\.|Der Zeichendienst startet\.|El servicio de dibujo está arrancando\.|Il servizio di disegno si sta avviando\.)/;
  const refresh = () => {
    document.querySelectorAll('.chat-assistant').forEach(bubble => {
      const prose = bubble.querySelector('.markdown-prose');
      const status = [...bubble.querySelectorAll('*')].find(node => !node.children.length && !node.closest('.markdown-prose,.atlas-image-waiting') && steps.has(node.textContent.trim().replace(/ \([\d.]+s \/ [\d.]+s\)$/, '')));
      let pending = active.get(bubble), card = bubble.querySelector('.atlas-image-waiting');
      if (status) {
        const label = status.textContent.trim().replace(/ \([\d.]+s \/ [\d.]+s\)$/, '');
        pending = { state: steps.get(label), label }; active.set(bubble, pending);
      }
      if (!pending) return;
      const delivered = prose && [...prose.querySelectorAll('img')].some(img => /\/images\//.test(img.src));
      // Mark only our service notice while an image status is active. The original
      // content remains available to API clients and returns after delivery.
      if (prose) prose.querySelectorAll('p').forEach(paragraph => {
        if (startupNotice.test(paragraph.textContent.trim())) {
          paragraph.dataset.atlasImageNotice = 'true'; paragraph.hidden = !delivered;
        }
      });
      if (delivered) { card?.remove(); active.delete(bubble); return; }
      const answer = prose && [...prose.children].filter(node => !node.classList.contains('atlas-image-waiting') && !node.dataset.atlasImageNotice).map(node => node.textContent.trim()).join(' ').trim();
      if (answer) pending = { state: 'failed', label: answer };
      if (!card) {
        card = document.createElement('div'); card.className = 'atlas-image-waiting';
        card.setAttribute('role', 'status'); card.setAttribute('aria-live', 'polite');
        const spinner = document.createElement('span'); spinner.className = 'atlas-image-spinner'; spinner.setAttribute('aria-hidden', 'true');
        const label = document.createElement('span'); label.className = 'atlas-image-step'; card.append(spinner, label);
        // The native status is a horizontal button; reserve space in the answer column.
        const host = prose || bubble.querySelector('[id="response-content-container"]') || bubble;
        host.append(card);
      }
      if (card.dataset.state !== pending.state) { card.dataset.state = pending.state; card.setAttribute('aria-busy', String(pending.state !== 'failed')); }
      const label = card.querySelector('.atlas-image-step');
      if (label.textContent !== pending.label) label.textContent = pending.label;
      if (pending.state === 'failed' && prose) prose.querySelectorAll('p').forEach(paragraph => { if (paragraph.textContent.trim() === pending.label) paragraph.hidden = true; });
    });
  };
  let scheduled = false;
  const schedule = () => { if (!scheduled) { scheduled = true; requestAnimationFrame(() => { scheduled = false; refresh(); }); } };
  const start = () => { new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true, characterData: true }); schedule(); };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();

// Plan of a long turn (work_plan.py, design note 2026-11-16): a turn handed to Work, or an
// app being built, sends its plan with the status events (data.atlas_plan: title with the
// estimate, numbered steps and their states). Open WebUI draws only the description of the
// last status (StatusHistory) and keeps its other data unread, so the plan is drawn as a card
// at the top of the message (#response-content-container) and updated live. The card stays
// for the whole turn: the tool details the turn writes into the message content (a web
// search, a page read) are drawn below it, and the status that marks the start of the answer
// only freezes it. Staging 2026-11-20: the first search detail made the content non-empty,
// which removed the card; it came back only as a plain list at the end of the answer. The
// answer ends with the checked plan as Markdown (ChatPlan.markdown, stored with the message
// and read by API clients); that list is drawn by the same card, in place of the live one,
// also when the conversation is opened again, and the Markdown copy is hidden. A turn that
// ends without it (a failed app, a plan withdrawn) loses the card when its completion ends.
// The Socket.IO frames are only read, never changed or consumed (as guest-chat.js does);
// nothing touches the composer.
(() => {
  "use strict";
  const live = new Map();
  const counters = new Map();
  const SYMBOLS = { completed: "✓", in_progress: "◉", pending: "○", failed: "✗", skipped: "⊘" };
  const STATUS_OF = new Map(Object.entries(SYMBOLS).map(([status, symbol]) => [symbol, status]));
  // The state in words for screen readers when the plan is read back from the answer; the
  // live plan carries the service's own words (work_progress.PLAN_LABELS, same texts).
  const STATES = {
    en: { completed: "done", in_progress: "in progress", pending: "to do", failed: "failed", skipped: "not done" },
    fr: { completed: "fait", in_progress: "en cours", pending: "à faire", failed: "échoué", skipped: "non fait" },
    de: { completed: "erledigt", in_progress: "läuft", pending: "offen", failed: "fehlgeschlagen", skipped: "nicht erledigt" },
    es: { completed: "hecho", in_progress: "en curso", pending: "pendiente", failed: "fallido", skipped: "no hecho" },
    it: { completed: "fatto", in_progress: "in corso", pending: "da fare", failed: "non riuscito", skipped: "non fatto" }
  };
  const states = () => {
    let locale = "";
    try { locale = localStorage.getItem("locale") || ""; } catch { /* storage blocked: the page language */ }
    return STATES[(locale || document.documentElement.lang || navigator.language || "en").toLowerCase().split("-")[0]] || STATES.en;
  };
  // A completion that ended without the checked plan: the card waits this long for the final
  // content to be drawn before it goes away.
  const END_GRACE_MS = 1500;
  const COUNTER_SILENCE_MS = 60000;
  const COUNTER_WORDS = {
    en: { thinking: "thinking", searching: "searching", writing: "writing", checking: "checking", tokens: "tokens" },
    fr: { thinking: "réflexion", searching: "recherche", writing: "rédaction", checking: "vérification", tokens: "jetons" },
    de: { thinking: "Denken", searching: "Suche", writing: "Schreiben", checking: "Prüfung", tokens: "Token" },
    es: { thinking: "pensando", searching: "buscando", writing: "escribiendo", checking: "comprobando", tokens: "tokens" },
    it: { thinking: "pensando", searching: "ricerca", writing: "scrittura", checking: "verifica", tokens: "token" }
  };
  const counterWords = () => {
    let stored = "";
    try { stored = localStorage.getItem("locale") || ""; } catch { /* storage blocked: the page language */ }
    return COUNTER_WORDS[(stored || document.documentElement.lang || navigator.language || "en").toLowerCase().split("-")[0]] || COUNTER_WORDS.en;
  };
  const valid = plan => plan && typeof plan === "object" && Array.isArray(plan.steps) && plan.steps.length > 0 && plan.steps.length <= 7;
  let ticking = 0;
  const tick = () => {
    if (ticking) return;
    ticking = setInterval(() => {
      // A turn whose end never arrives (a closed connection) stops counting after a while.
      for (const [id, progress] of [...counters]) if (performance.now() - progress.received > COUNTER_SILENCE_MS) { document.getElementById("message-" + id)?.querySelector(".atlas-progress")?.remove(); counters.delete(id); }
      if (counters.size) schedule(); else { clearInterval(ticking); ticking = 0; }
    }, 1000);
  };
  const received = payload => {
    const id = payload?.message_id, event = payload?.data;
    if (typeof id !== "string" || !/^[\w-]{1,80}$/.test(id)) return;
    if (event?.type === "chat:completion" && event.data?.done === true) {
      const entry = live.get(id);
      if (entry) { entry.ended = performance.now(); schedule(); setTimeout(schedule, END_GRACE_MS + 100); }
      const counter = document.getElementById("message-" + id)?.querySelector(".atlas-progress");
      counter?.remove();
      counters.delete(id);
      return;
    }
    if (event?.type !== "status") return;
    const data = event.data || {};
    if (data.action !== "atlas_activity") return;
    if (data.progress) {
      counters.set(id, { ...data.progress, received: performance.now() });
      tick();
      schedule();
    }
    // A status without a plan (the first one of a turn, a search, the start of the answer)
    // leaves the card as it is. Kept as an empty plan, the first one made every later plan
    // fail its version check, without a trace.
    if (!data.atlas_plan) return;
    const entry = live.get(id);
    // A plan sent again for a page opened late never brings back an older state.
    if (entry && Number(data.atlas_plan.version) < Number(entry.plan.version)) return;
    live.set(id, { plan: data.atlas_plan, ended: 0 });
    schedule();
  };
  const Socket = window.WebSocket;
  window.WebSocket = class extends Socket {
    constructor(...args) {
      super(...args);
      let socketIo = false;
      try { socketIo = new URL(args[0], location.href).pathname.includes("/ws/socket.io"); } catch { /* not a URL this overlay reads */ }
      if (!socketIo) return;
      this.addEventListener("message", event => {
        if (typeof event.data !== "string" || !event.data.startsWith("42")) return;
        try {
          const [name, payload] = JSON.parse(event.data.slice(event.data.indexOf("[")));
          if (name === "events") received(payload);
        } catch { /* other Engine.IO frames belong to the native client */ }
      });
    }
  };
  const node = (tag, className, text) => { const element = document.createElement(tag); if (className) element.className = className; if (text !== undefined) element.textContent = text; return element; };
  const draw = (card, plan) => {
    const title = node("p", "atlas-plan-title", String(plan.title || "Plan").slice(0, 80));
    const list = node("ol", "atlas-plan-steps");
    list.setAttribute("aria-label", String(plan.title || "Plan").slice(0, 80));
    for (const step of plan.steps.slice(0, 7)) {
      const status = Object.hasOwn(SYMBOLS, step?.status) ? step.status : "pending";
      const row = node("li"); row.dataset.status = status;
      const mark = node("span", "atlas-plan-mark", SYMBOLS[status]); mark.setAttribute("aria-hidden", "true");
      // The state in words for screen readers (service text, in the conversation language).
      const state = node("span", "atlas-plan-state", String(step?.state || "").slice(0, 30) + " ");
      row.append(mark, node("span", "atlas-plan-text"));
      row.lastChild.append(state, String(step?.text || "").slice(0, 120));
      list.append(row);
    }
    card.replaceChildren(title, list);
    card.dataset.version = String(plan.version);
  };
  // The checked plan that ends the answer (ChatPlan.markdown): a paragraph led by the bold
  // heading, then a list of at most seven items, each led by a step symbol. The last such
  // list of the message is the plan (a file footer may follow it).
  const finalPlan = host => {
    const lists = [...host.querySelectorAll(".markdown-prose ul")].filter(list => !list.closest(".atlas-plan"));
    for (const list of lists.reverse()) {
      const items = [...list.children];
      if (!items.length || items.length > 7 || items.some(item => item.tagName !== "LI")) continue;
      const steps = items.map(item => {
        const text = item.textContent.trim(), status = STATUS_OF.get(text.charAt(0));
        return status && /\s/.test(text.charAt(1)) ? { status, text: text.slice(1).trim() } : null;
      });
      if (steps.some(step => !step)) continue;
      const heading = list.previousElementSibling, bold = heading?.querySelector("strong");
      // "**Plan** (done in 3 min)": the bold heading, then the time in brackets.
      const line = heading?.textContent.trim() || "";
      if (heading?.tagName !== "P" || !bold || !line.startsWith(bold.textContent.trim()) || !/\(.+\)$/.test(line)) continue;
      return { heading, list, title: line, steps };
    }
    return null;
  };
  const cardOf = host => {
    let card = [...host.children].find(child => child.classList.contains("atlas-plan"));
    if (!card) {
      card = node("div", "atlas-plan");
      card.setAttribute("role", "status"); card.setAttribute("aria-live", "polite");
    }
    if (host.id === "response-content-container") { if (host.firstElementChild !== card) host.prepend(card); }
    else if (card.parentElement !== host) host.append(card);
    return card;
  };
  const render = () => {
    // The final plan, in every message on the page: the turn just ended or a chat opened again.
    for (const host of document.querySelectorAll('[id="response-content-container"]')) {
      const found = finalPlan(host);
      if (!found) continue;
      found.heading.hidden = true; found.list.hidden = true;
      const words = states();
      const plan = {
        title: found.title,
        version: "final " + found.title + " " + found.steps.map(step => step.status + ":" + step.text).join("|"),
        steps: found.steps.map(step => ({ ...step, state: words[step.status] }))
      };
      const card = cardOf(host);
      card.dataset.final = "true";
      if (card.dataset.version !== plan.version) draw(card, plan);
    }
    const now = performance.now();
    for (const [id, progress] of [...counters]) {
      // During a long reasoning or a held answer the reply container may not exist yet:
      // the counter then sits on the message itself, so something is always visible.
      const message = document.getElementById("message-" + id);
      const host = message?.querySelector('[id="response-content-container"]') || message;
      if (!host) continue;
      if (host !== message) [...message.children].find(child => child.classList.contains("atlas-progress"))?.remove();
      let counter = [...host.children].find(child => child.classList.contains("atlas-progress"));
      if (!counter) {
        counter = node("div", "atlas-progress");
        counter.setAttribute("role", "status");
        counter.setAttribute("aria-live", "off");
        host.append(counter);
      }
      // Tokens only: the interface's own status line already counts the seconds, and the
      // person asked for the token count (owner 2026-12-22, "a duplicate of the time").
      // While a call streams the count is an estimate, marked "≈", until the provider's.
      const words = counterWords();
      const input = Math.max(0, Math.floor(Number(progress.input_tokens) || 0));
      const output = Math.max(0, Math.floor(Number(progress.output_tokens) || 0));
      const tokens = input + output;
      counter.hidden = tokens <= 0;
      counter.textContent = tokens > 0 ? `${progress.estimated ? "≈ " : ""}${tokens.toLocaleString()} ${words.tokens}` : "";
    }
    for (const [id, entry] of [...live]) {
      const message = document.getElementById("message-" + id);
      const content = message?.querySelector('[id="response-content-container"]');
      // Before the answer starts its container does not exist yet: the plan is then shown
      // on the message itself, as the counter is, and moves when the container appears.
      const early = message && [...message.children].find(child => child.classList.contains("atlas-plan"));
      if (early && content) early.remove();
      const host = content || message;
      if (!host) { if (entry.ended) live.delete(id); continue; }
      const drawn = [...host.children].find(child => child.classList.contains("atlas-plan"));
      if (drawn?.dataset.final === "true") { live.delete(id); continue; }
      if (entry.ended && now - entry.ended >= END_GRACE_MS) { drawn?.remove(); live.delete(id); continue; }
      // A plan without steps (an ordinary chat turn) draws no card.
      if (!entry.plan?.steps?.length) { drawn?.remove(); continue; }
      const card = cardOf(host);
      if (card.dataset.version !== String(entry.plan.version)) draw(card, entry.plan);
    }
  };
  let scheduled = false;
  const schedule = () => { if (!scheduled) { scheduled = true; requestAnimationFrame(() => { scheduled = false; render(); }); } };
  const start = () => { new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true }); schedule(); };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, { once: true }); else start();
})();

// Real-time dictation (ATLAS_REALTIME_DICTATION): the Atlas voice button replaces the native
// microphone, as in other assistants' dictation: a click starts, a
// second click stops and leaves the text in the field, Enter stops and sends what was
// recognised (the send arrow too), Escape cancels. The button shows its state itself
// (colour, pulse, stop icon) and a waveform beside it follows the microphone; the elapsed
// time and where the audio goes are in its tooltip. The words appear in the text field
// itself while the person speaks (owner, 2026-12-01: never in a frame above it). There is no
// panel: only a failure opens a small bubble above the composer, never over the text field.
// Everything Atlas adds lives in document.body: the button is laid over the native
// microphone's place (hidden by chat-ui.css, kept in the layout), and the Svelte composer is
// only read (positions) between writes. No observer inserts nodes into Open WebUI's trees
// (#334 and #335 froze the page twice). Each pause closes a piece (``commit``): the server's
// final pass of that piece replaces, at the cursor, the live text shown for it, through the
// composer's own editing path, while the dictation goes on; stop closes the last piece. The
// live text (the open utterance) is shown at the same place and replaced as it grows, at
// most every LIVE_EVERY ms; text before the dictation cursor is never changed and no piece
// is dropped.
(() => {
  "use strict";
  const WORDS = {
    en: { dictate: "Dictate", stop: "Stop dictation", starting: "Starting the microphone…", listening: "Listening", finishing: "Finishing…", local: "Transcribed on Atlas servers", partner: "Transcribed by a partner speech recognition service", partnerText: "Transcribed and corrected by partner services", localText: "Transcribed on Atlas servers, corrected by a partner service", fallback: "Atlas engine busy", strict: "Strict privacy: audio stays in Atlas", enhanced: "Enhanced privacy: audio stays in Atlas", hintEnter: "Enter: stop and send", hintEscape: "Esc: cancel", cancelled: "Dictation cancelled", stopped: "Dictation stopped", insert: "Insert the text", close: "Close", limit: "Maximum dictation length reached.", permission: "Microphone access was refused. Allow it in the browser's site settings, then try again.", noMic: "No microphone was found on this device.", micBusy: "The microphone is used by another application.", insecure: "This browser cannot record here: dictation needs a secure connection and a recent browser.", busy: "The dictation engine is busy. Try again in a moment.", strictBusy: "The dictation engine is busy, and strict privacy keeps audio in Atlas. Try again in a moment.", sessionOpen: "A dictation is already running in another tab or window.", budget: "Your usage limit is reached, so dictation is not available for now.", provider: "The transcription service has reached its usage limit. Try again later.", network: "The connection to Atlas was lost. Check the network and try again.", idle: "No sound came from the microphone.", noComposer: "The message box is not available here: open a conversation, then insert the text.", unavailable: "Dictation is not available right now." },
    fr: { dictate: "Dicter", stop: "Arrêter la dictée", starting: "Démarrage du micro…", listening: "À l’écoute", finishing: "Finalisation…", local: "Transcrit sur les serveurs Atlas", partner: "Transcrit par un service de reconnaissance vocale partenaire", partnerText: "Transcrit et corrigé par des services partenaires", localText: "Transcrit sur les serveurs Atlas, corrigé par un service partenaire", fallback: "Moteur Atlas occupé", strict: "Confidentialité stricte : l’audio reste dans Atlas", enhanced: "Confidentialité renforcée : l’audio reste dans Atlas", hintEnter: "Entrée : arrêter et envoyer", hintEscape: "Échap : annuler", cancelled: "Dictée annulée", stopped: "Dictée arrêtée", insert: "Insérer le texte", close: "Fermer", limit: "Durée maximale de dictée atteinte.", permission: "L’accès au micro a été refusé. Autorisez-le dans les réglages du site du navigateur, puis réessayez.", noMic: "Aucun micro n’a été trouvé sur cet appareil.", micBusy: "Le micro est utilisé par une autre application.", insecure: "Ce navigateur ne peut pas enregistrer ici : la dictée demande une connexion sécurisée et un navigateur récent.", busy: "Le moteur de dictée est occupé. Réessayez dans un instant.", strictBusy: "Le moteur de dictée est occupé, et la confidentialité stricte garde l’audio dans Atlas. Réessayez dans un instant.", sessionOpen: "Une dictée est déjà en cours dans un autre onglet ou une autre fenêtre.", budget: "Votre limite d’usage est atteinte : la dictée n’est pas disponible pour le moment.", provider: "Le service de transcription a atteint sa limite d’usage. Réessayez plus tard.", network: "La connexion à Atlas a été perdue. Vérifiez le réseau et réessayez.", idle: "Aucun son n’est venu du micro.", noComposer: "La zone de message n’est pas disponible ici : ouvrez une conversation, puis insérez le texte.", unavailable: "La dictée n’est pas disponible pour le moment." },
    de: { dictate: "Diktieren", stop: "Diktat stoppen", starting: "Mikrofon wird gestartet…", listening: "Hört zu", finishing: "Wird abgeschlossen…", local: "Auf Atlas-Servern transkribiert", partner: "Von einem Partnerdienst für Spracherkennung transkribiert", partnerText: "Von Partnerdiensten transkribiert und korrigiert", localText: "Auf Atlas-Servern transkribiert, von einem Partnerdienst korrigiert", fallback: "Atlas-Engine ausgelastet", strict: "Strikter Datenschutz: Audio bleibt in Atlas", enhanced: "Erweiterter Datenschutz: Audio bleibt in Atlas", hintEnter: "Eingabe: stoppen und senden", hintEscape: "Esc: abbrechen", cancelled: "Diktat abgebrochen", stopped: "Diktat gestoppt", insert: "Text einfügen", close: "Schließen", limit: "Maximale Diktatdauer erreicht.", permission: "Der Mikrofonzugriff wurde verweigert. Erlauben Sie ihn in den Website-Einstellungen des Browsers und versuchen Sie es erneut.", noMic: "Auf diesem Gerät wurde kein Mikrofon gefunden.", micBusy: "Das Mikrofon wird von einer anderen Anwendung verwendet.", insecure: "Dieser Browser kann hier nicht aufnehmen: Das Diktat braucht eine sichere Verbindung und einen aktuellen Browser.", busy: "Die Diktat-Engine ist ausgelastet. Versuchen Sie es gleich noch einmal.", strictBusy: "Die Diktat-Engine ist ausgelastet, und strikter Datenschutz hält Audio in Atlas. Versuchen Sie es gleich noch einmal.", sessionOpen: "In einem anderen Tab oder Fenster läuft bereits ein Diktat.", budget: "Ihr Nutzungslimit ist erreicht, das Diktat ist vorerst nicht verfügbar.", provider: "Der Transkriptionsdienst hat sein Nutzungslimit erreicht. Versuchen Sie es später erneut.", network: "Die Verbindung zu Atlas wurde unterbrochen. Prüfen Sie das Netzwerk und versuchen Sie es erneut.", idle: "Vom Mikrofon kam kein Ton.", noComposer: "Das Nachrichtenfeld ist hier nicht verfügbar: Öffnen Sie eine Unterhaltung und fügen Sie den Text dann ein.", unavailable: "Das Diktat ist gerade nicht verfügbar." },
    es: { dictate: "Dictar", stop: "Detener el dictado", starting: "Iniciando el micrófono…", listening: "Escuchando", finishing: "Finalizando…", local: "Transcrito en los servidores de Atlas", partner: "Transcrito por un servicio de reconocimiento de voz asociado", partnerText: "Transcrito y corregido por servicios asociados", localText: "Transcrito en los servidores de Atlas, corregido por un servicio asociado", fallback: "Motor de Atlas ocupado", strict: "Privacidad estricta: el audio se queda en Atlas", enhanced: "Privacidad reforzada: el audio se queda en Atlas", hintEnter: "Intro: detener y enviar", hintEscape: "Esc: cancelar", cancelled: "Dictado cancelado", stopped: "Dictado detenido", insert: "Insertar el texto", close: "Cerrar", limit: "Se alcanzó la duración máxima del dictado.", permission: "Se denegó el acceso al micrófono. Permítalo en los ajustes del sitio del navegador y vuelva a intentarlo.", noMic: "No se encontró ningún micrófono en este dispositivo.", micBusy: "Otra aplicación está usando el micrófono.", insecure: "Este navegador no puede grabar aquí: el dictado necesita una conexión segura y un navegador reciente.", busy: "El motor de dictado está ocupado. Vuelva a intentarlo en un momento.", strictBusy: "El motor de dictado está ocupado y la privacidad estricta mantiene el audio en Atlas. Vuelva a intentarlo en un momento.", sessionOpen: "Ya hay un dictado en curso en otra pestaña o ventana.", budget: "Se alcanzó su límite de uso: el dictado no está disponible por ahora.", provider: "El servicio de transcripción alcanzó su límite de uso. Vuelva a intentarlo más tarde.", network: "Se perdió la conexión con Atlas. Compruebe la red y vuelva a intentarlo.", idle: "No llegó ningún sonido del micrófono.", noComposer: "El cuadro de mensaje no está disponible aquí: abra una conversación y luego inserte el texto.", unavailable: "El dictado no está disponible en este momento." },
    it: { dictate: "Detta", stop: "Ferma la dettatura", starting: "Avvio del microfono…", listening: "In ascolto", finishing: "Completamento…", local: "Trascritto sui server di Atlas", partner: "Trascritto da un servizio di riconoscimento vocale partner", partnerText: "Trascritto e corretto da servizi partner", localText: "Trascritto sui server di Atlas, corretto da un servizio partner", fallback: "Motore di Atlas occupato", strict: "Privacy rigorosa: l’audio resta in Atlas", enhanced: "Privacy rafforzata: l’audio resta in Atlas", hintEnter: "Invio: ferma e invia", hintEscape: "Esc: annulla", cancelled: "Dettatura annullata", stopped: "Dettatura fermata", insert: "Inserisci il testo", close: "Chiudi", limit: "Durata massima della dettatura raggiunta.", permission: "L’accesso al microfono è stato negato. Consentilo nelle impostazioni del sito del browser, poi riprova.", noMic: "Nessun microfono trovato su questo dispositivo.", micBusy: "Il microfono è usato da un’altra applicazione.", insecure: "Questo browser non può registrare qui: la dettatura richiede una connessione sicura e un browser recente.", busy: "Il motore di dettatura è occupato. Riprova tra un momento.", strictBusy: "Il motore di dettatura è occupato e la privacy rigorosa mantiene l’audio in Atlas. Riprova tra un momento.", sessionOpen: "Una dettatura è già in corso in un’altra scheda o finestra.", budget: "Il tuo limite di utilizzo è stato raggiunto: la dettatura non è disponibile per ora.", provider: "Il servizio di trascrizione ha raggiunto il suo limite di utilizzo. Riprova più tardi.", network: "La connessione ad Atlas si è interrotta. Controlla la rete e riprova.", idle: "Dal microfono non è arrivato alcun suono.", noComposer: "La casella del messaggio non è disponibile qui: apri una conversazione, poi inserisci il testo.", unavailable: "La dettatura non è disponibile in questo momento." },
    nl: { dictate: "Dicteren", stop: "Dicteren stoppen", starting: "Microfoon wordt gestart…", listening: "Luistert", finishing: "Wordt afgerond…", local: "Getranscribeerd op Atlas-servers", partner: "Getranscribeerd door een partnerdienst voor spraakherkenning", partnerText: "Getranscribeerd en gecorrigeerd door partnerdiensten", localText: "Getranscribeerd op Atlas-servers, gecorrigeerd door een partnerdienst", fallback: "Atlas-engine bezet", strict: "Strikte privacy: audio blijft in Atlas", enhanced: "Verscherpte privacy: audio blijft in Atlas", hintEnter: "Enter: stoppen en verzenden", hintEscape: "Esc: annuleren", cancelled: "Dicteren geannuleerd", stopped: "Dicteren gestopt", insert: "Tekst invoegen", close: "Sluiten", limit: "Maximale dicteerduur bereikt.", permission: "Toegang tot de microfoon is geweigerd. Sta die toe in de site-instellingen van de browser en probeer het opnieuw.", noMic: "Er is geen microfoon gevonden op dit apparaat.", micBusy: "De microfoon wordt door een andere toepassing gebruikt.", insecure: "Deze browser kan hier niet opnemen: dicteren vereist een beveiligde verbinding en een recente browser.", busy: "De dicteerengine is bezet. Probeer het zo meteen opnieuw.", strictBusy: "De dicteerengine is bezet en strikte privacy houdt audio in Atlas. Probeer het zo meteen opnieuw.", sessionOpen: "Er loopt al een dictaat in een ander tabblad of venster.", budget: "Uw gebruikslimiet is bereikt: dicteren is voorlopig niet beschikbaar.", provider: "De transcriptiedienst heeft zijn gebruikslimiet bereikt. Probeer het later opnieuw.", network: "De verbinding met Atlas is verbroken. Controleer het netwerk en probeer het opnieuw.", idle: "Er kwam geen geluid van de microfoon.", noComposer: "Het berichtvak is hier niet beschikbaar: open een gesprek en voeg de tekst daarna in.", unavailable: "Dicteren is op dit moment niet beschikbaar." }
  };
  const locale = () => {
    let stored = "";
    try { stored = localStorage.getItem("locale") || ""; } catch { stored = ""; }
    return (stored || document.documentElement.lang || navigator.language || "en").toLowerCase().split("-")[0];
  };
  const language = () => (WORDS[locale()] ? locale() : "en");
  const t = key => WORDS[language()][key] || WORDS.en[key];
  const ERRORS = { session_open: "sessionOpen", busy: "busy", local_busy: "busy", strict_privacy_unavailable: "strictBusy", privacy_feature_refused: "unavailable", budget_limit: "budget", provider_limit: "provider", idle_timeout: "idle" };
  // A click on the button waits for the final pass of the last piece (30 s at most on the
  // server); Enter sends, so it waits only a moment, then sends the live text.
  const STOP_WAIT = 40000, SEND_WAIT = 6000;
  const svg = (paths, filled) => {
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24"); icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("fill", filled ? "currentColor" : "none"); icon.setAttribute("stroke", filled ? "none" : "currentColor"); icon.setAttribute("stroke-width", "1.5");
    for (const [tag, attributes] of paths) {
      const part = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [name, value] of Object.entries(attributes)) part.setAttribute(name, value);
      icon.append(part);
    }
    return icon;
  };
  const micIcon = () => svg([["rect", { x: "9", y: "2", width: "6", height: "12", rx: "3" }], ["path", { "stroke-linecap": "round", "stroke-linejoin": "round", d: "M5 10v1a7 7 0 0 0 14 0v-1M12 18v4m0 0H9m3 0h3" }]], false);
  const stopIcon = () => svg([["rect", { x: "7", y: "7", width: "10", height: "10", rx: "2" }]], true);
  const make = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className; if (text) node.textContent = text; return node; };

  // button: the voice button; note: the small error bubble (failures only); status: the
  // screen reader's live region. All three live in document.body.
  let button = null, note = null, ui = null, status = null, observed = null, resize = null, queued = false, lastPlace = "", config = null, nextConfig = 0;
  const fresh = () => ({ state: "idle", socket: null, audio: null, stream: null, finals: [], partial: "", closed: [], live: null, transcript: "", started: 0, ticker: 0, finishing: 0, deadline: 0, engine: "", fallback: false, privacy: "standard", audioOut: false, textOut: false, error: "", note: "", field: null, place: null, leave: null, writing: false, ready: false, base: 0, carry: "", send: false, shown: false, shownText: "", analyser: null, levels: [], wave: 0, partialAt: 0, liveAt: 0 });
  let s = fresh();

  // --- text: stable (cleaned or final) and the open utterance ---
  // From s.base: the finals before it belong to pieces already written into the composer.
  const pieces = (to = s.finals.length, withOpen = true) => {
    const stable = []; let open = ""; let i = s.base;
    while (i < to) {
      const closed = s.closed.find(range => range.from === i && range.to > i);
      if (closed && closed.to <= to) { stable.push(closed.text); i = closed.to; continue; }
      const live = s.live;
      if (withOpen && live && live.from === i && live.to === s.finals.length) {
        if (!live.partial) { stable.push(live.text); i = live.to; continue; }
        // The cleaned text of the open utterance comes at each clean-up call, every
        // few seconds; the raw partial comes every fraction of a second. Newer raw
        // words are shown until the clean-up catches up (owner, 2026-12-01: words
        // arrived in bursts of 2.5 to 3 s).
        if (s.partial) { open = s.partialAt > s.liveAt ? clean([...s.finals.slice(i), s.partial].join(" ")) : live.text; i = live.to; break; }
      }
      stable.push(s.finals[i] || ""); i += 1;
    }
    if (withOpen && !open && s.partial) open = s.live && s.live.partial && s.live.from === s.finals.length && s.liveAt >= s.partialAt ? s.live.text : s.partial;
    return { stable: stable.filter(Boolean).join(" "), open };
  };
  const clean = text => text.replace(/\s+/g, " ").trim();
  const liveText = () => { const { stable, open } = pieces(); return clean([stable, open].filter(Boolean).join(" ")); };
  // The final pass's text when the server sent one, else the live text; a piece that found
  // no composer to go into (carry) is kept in front of it.
  const finalText = () => clean([s.carry, s.transcript || liveText()].filter(Boolean).join(" "));

  // --- placement: over the native microphone, which keeps its layout box ---
  const composer = mic => mic.closest("#message-input-container") || mic.parentElement;
  const uncovered = (rect, mic) => {
    const stack = document.elementsFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
    const top = stack.find(node => node !== button && !button.contains(node) && !(note && note.contains(node)));
    return !top || top === mic || composer(mic).contains(top);
  };
  const place = () => {
    queued = false;
    const mic = document.getElementById("voice-input-button");
    let visible = false;
    if (mic) {
      if (mic !== observed && resize) { resize.disconnect(); resize.observe(mic); resize.observe(composer(mic)); observed = mic; }
      const rect = mic.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth) {
        visible = uncovered(rect, mic);
        const key = [rect.left, rect.top, rect.width, rect.height].map(Math.round).join(",");
        if (key !== lastPlace) {
          lastPlace = key;
          const [left, top, width, height] = key.split(",");
          button.style.left = left + "px"; button.style.top = top + "px"; button.style.width = width + "px"; button.style.height = height + "px";
          if (wave) placeWave(mic, Number(left), Number(top), Number(width), Number(height));
        }
        if (note && !note.hidden) placeNote(composer(mic).getBoundingClientRect());
      }
    }
    // An open session keeps its button (the user must be able to stop) even if the composer moved away.
    const show = visible || s.state !== "idle";
    if (button.hidden === show) button.hidden = !show;
  };
  // The waveform takes the free room between the composer's text field and the controls
  // actually present (selector, send, stop, any future control): it shrinks, then hides.
  const placeWave = (mic, micLeft, micTop, micWidth, micHeight) => {
    const editor = document.getElementById("chat-input");
    const editorRect = editor ? editor.getBoundingClientRect() : null;
    const column = mic.closest(".justify-between")?.lastElementChild || mic.parentElement;
    let leftEdge = micLeft;
    if (column) for (const node of column.querySelectorAll("*")) {
      if (node === mic || node.closest("#voice-input-button") || node === wave || wave.contains(node) || !node.offsetParent) continue;
      const rect = node.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0 && rect.right <= micLeft && rect.top < micTop + micHeight && rect.bottom > micTop) leftEdge = Math.min(leftEdge, rect.left);
    }
    const gap = 8, full = 62, minimum = 24;
    // The room kept for it while listening is the text field's own right padding.
    const kept = editor ? parseFloat(getComputedStyle(editor).paddingRight) || 0 : 0;
    const available = editorRect ? leftEdge - (editorRect.right - kept) - gap : 0;
    const width = available >= full ? full : available >= minimum ? available : 0;
    waveRoom = width > 0;
    showWave();
    if (width > 0) {
      wave.style.width = width + "px";
      wave.style.left = (leftEdge - width - gap) + "px";
      wave.style.top = (micTop + micHeight / 2 - 12) + "px";
    }
  };
  // The error bubble sits above the composer, on its right edge: it never covers the text field.
  const placeNote = box => {
    const width = Math.min(360, innerWidth - 16);
    const left = Math.max(8, Math.min(box.right - width, innerWidth - width - 8));
    const bottom = Math.max(8, innerHeight - box.top + 8);
    const style = `${Math.round(left)},${Math.round(width)},${Math.round(bottom)}`;
    if (note.dataset.place === style) return;
    note.dataset.place = style;
    note.style.left = Math.round(left) + "px"; note.style.width = Math.round(width) + "px"; note.style.bottom = Math.round(bottom) + "px";
  };
  const schedule = () => { if (!queued) { queued = true; requestAnimationFrame(place); } };

  // --- the state on the button itself, its tooltip, the error bubble ---
  const buildNote = () => {
    note = make("div", "atlas-dictation-note"); note.hidden = true;
    const message = make("p", "atlas-dictation-message"); message.setAttribute("role", "alert");
    const actions = make("div", "atlas-dictation-actions");
    const insert = make("button", "atlas-dictation-insert"); insert.type = "button"; insert.hidden = true;
    const close = make("button", "atlas-dictation-close"); close.type = "button";
    for (const control of [insert, close]) control.addEventListener("mousedown", event => event.preventDefault());
    insert.addEventListener("click", () => deliver());
    close.addEventListener("click", () => reset());
    actions.append(insert, close);
    note.append(message, actions);
    document.body.append(note);
    ui = { message, insert, close };
  };
  const elapsed = () => {
    const seconds = s.started ? Math.floor((performance.now() - s.started) / 1000) : 0;
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  };
  // Where audio and text are processed, as the server reported it for this session.
  const where = () => {
    if (s.privacy === "strict" || s.privacy === "enhanced") return [t(s.privacy)];
    const place = s.audioOut ? t(s.textOut ? "partnerText" : "partner") : t(s.textOut ? "localText" : "local");
    return s.fallback ? [t("fallback"), place] : [place];
  };
  // The tooltip: elapsed time, where the audio goes and the keys, refreshed by the clock.
  const tip = () => {
    if (!button) return;
    let value = t("dictate");
    if (s.state === "starting") value = [t("stop"), elapsed(), t("starting"), t("hintEnter"), t("hintEscape")].join(" · ");
    else if (s.state === "live") value = [t("stop"), elapsed(), t("listening"), ...where(), t("hintEnter"), t("hintEscape")].join(" · ");
    else if (s.state === "finishing") value = t("finishing");
    if (button.title !== value) button.title = value;
    const time = s.state === "starting" || s.state === "live" ? elapsed() : "";
    if (button.dataset.time !== time) button.dataset.time = time;
  };
  // Announced once per change of state (never the ticking time).
  const announce = text => { if (status && status.textContent !== text) status.textContent = text; };
  const render = () => {
    const listening = s.state === "starting" || s.state === "live";
    button.setAttribute("aria-pressed", String(listening));
    button.setAttribute("aria-busy", String(s.state === "finishing"));
    const active = s.state === "starting" || s.state === "live" || s.state === "finishing";
    if (active) document.documentElement.dataset.atlasDictating = ""; else delete document.documentElement.dataset.atlasDictating;
    // Placed again at each start: the controls beside it are not those of the idle composer.
    if (listening && !button.dataset.state?.match(/^(starting|live)$/)) { lastPlace = ""; schedule(); }
    showWave();
    button.dataset.state = s.state;
    const label = listening ? t("stop") : s.state === "finishing" ? t("finishing") : t("dictate");
    if (button.getAttribute("aria-label") !== label) button.setAttribute("aria-label", label);
    const icon = listening ? "stop" : "mic";
    if (button.dataset.icon !== icon) { button.dataset.icon = icon; button.replaceChildren(icon === "stop" ? stopIcon() : micIcon()); }
    tip();
    if (s.state === "starting") announce(t("starting"));
    else if (s.state === "live") announce(s.note || t("listening"));
    else if (s.state === "finishing") announce(t("finishing"));
    const message = s.state === "error" ? s.error : "";
    if (message && !note) buildNote();
    if (note) {
      note.hidden = !message;
      if (message) {
        ui.message.textContent = message;
        ui.insert.textContent = t("insert"); ui.insert.hidden = !finalText();
        ui.close.textContent = t("close");
      }
    }
    schedule();
  };

  // The place of the dictation in the composer: s.place, the text from ``from`` to ``to``. It is
  // known by its position, moved along with every other change of the content, and never found
  // again by its text: the editor rewrites what it is given (typographic quotes, dashes, lists),
  // and a text compared with the one sent was then not found, and written twice.
  //
  // Open WebUI's editor (Tiptap) is written through its own transactions: it maps the place
  // through each change itself, and its typing rules, meant for a keyboard, do not run.
  const richEditor = node => (node.editor && node.editor.view && node.editor.state && !node.editor.isDestroyed ? node.editor : null);
  const lastPlaceOf = doc => { let end = 0; doc.descendants((node, at) => { if (node.isTextblock) end = at + node.nodeSize - 1; }); return end; };
  const richField = editor => ({
    node: editor,
    begin: () => {
      const { from, to, $from, $to } = editor.state.selection, end = lastPlaceOf(editor.state.doc);
      return editor.isFocused && $from.parent.isTextblock && $to.parent.isTextblock ? { from, to } : { from: end, to: end };
    },
    spaced: at => { const point = editor.state.doc.resolve(at); return !point.parentOffset || /^\s?$/.test(point.parent.textBetween(point.parentOffset - 1, point.parentOffset, null, " ")); },
    replace: (place, value) => {
      const change = editor.state.tr, after = change.doc.content.size - place.to;
      if (value) change.insertText(value, place.from, place.to); else change.delete(place.from, place.to);
      editor.view.dispatch(change.scrollIntoView());
      const to = Math.max(place.from, editor.state.doc.content.size - after);
      if (!editor.view.hasFocus()) { editor.commands.setTextSelection(to); editor.view.dom.focus({ preventScroll: true }); }
      return { from: place.from, to };
    },
    follow: () => {
      const moved = ({ transaction }) => {
        if (s.writing || !s.place || !transaction.docChanged) return;
        const { from, to } = s.place, before = transaction.before.content.size, size = transaction.doc.content.size;
        let whole = false;
        transaction.mapping.maps.forEach(map => map.forEach((start, end) => { if (start <= 0 && end >= before) whole = true; }));
        // The content drawn again as a whole: the place is what lies between what was before it
        // and what was after it (nothing, when it was drawn without the text just written).
        if (whole) { const end = lastPlaceOf(transaction.doc), start = Math.min(from, end); s.place = { from: start, to: Math.max(start, Math.min(size - (before - to), end)) }; return; }
        // Typed right before or right after it: the person's words, never part of it.
        const start = transaction.mapping.map(from, 1);
        s.place = { from: start, to: Math.max(start, transaction.mapping.map(to, from === to ? 1 : -1)) };
      };
      editor.on("transaction", moved);
      return () => editor.off("transaction", moved);
    },
  });
  // A plain field, or an editor that does not say how its content changes: places are counted in
  // its text, from the start for what is before the dictation and from the end for what is after.
  const nodeAt = (editor, place) => {
    const walker = document.createTreeWalker(editor, NodeFilter.SHOW_TEXT); let left = place, last = null;
    while (walker.nextNode()) { last = walker.currentNode; if (left <= last.length) return [last, left]; left -= last.length; }
    return last ? [last, last.length] : [editor, 0];
  };
  const plainField = node => {
    const area = node instanceof HTMLTextAreaElement;
    const text = () => (area ? node.value : node.textContent);
    const caret = () => {
      if (area) return [node.selectionStart, node.selectionEnd];
      const selection = getSelection();
      if (!selection.rangeCount || !node.contains(selection.anchorNode)) return null;
      const range = selection.getRangeAt(0), upto = range.cloneRange();
      upto.selectNodeContents(node); upto.setEnd(range.startContainer, range.startOffset);
      const start = upto.toString().length;
      return [start, start + range.toString().length];
    };
    // What the editor changed by itself in the text it was given stays inside the place.
    const settle = () => {
      const place = s.place, end = Math.max(0, text().length - place.after);
      place.from = place.from === place.to ? end : Math.min(place.from, end); place.to = end;
    };
    return {
      node,
      begin: () => { const at = node.contains(document.activeElement) && caret(), end = text().length; return at ? { from: at[0], to: at[1], after: end - at[1] } : { from: end, to: end, after: 0 }; },
      spaced: at => /^\s?$/.test(text().slice(Math.max(0, at - 1), at)),
      settle,
      replace: (place, value) => {
        node.focus({ preventScroll: true });
        if (area) node.setSelectionRange(place.from, place.to);
        else getSelection().setBaseAndExtent(...nodeAt(node, place.from), ...nodeAt(node, place.to));
        const before = text();
        if (!value) { if (place.to > place.from) document.execCommand("delete"); }
        // Open WebUI's state follows the field's own input handling.
        else if (!document.execCommand("insertText", false, value) || (text() === before && before.slice(place.from, place.to) !== value)) {
          if (area) {
            node.setRangeText(value, place.from, place.to, "end");
            node.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: value }));
          } else {
            const data = new DataTransfer(); data.setData("text/plain", value);
            node.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
          }
        }
        return { from: place.from, to: text().length - place.after, after: place.after };
      },
      follow: () => {
        let length = text().length;
        const moved = () => {
          const place = s.place, size = text().length, more = size - length; length = size;
          const at = caret();
          if (s.writing || !place || !at || !more) return;
          // The person's own change ends at the caret: before the place, inside it or after it.
          const start = at[0] - Math.max(0, more), empty = place.from === place.to;
          if (start < place.from || (empty && start === place.from)) place.from = Math.max(at[0], place.from + more);
          else if (start >= place.to) place.after = Math.max(0, place.after + more);
          place.to = Math.max(place.from, size - place.after);
        };
        node.addEventListener("input", moved);
        return () => node.removeEventListener("input", moved);
      },
    };
  };
  // The composer, with the place of the dictation in it; another composer starts at its end.
  const field = () => {
    const node = document.getElementById("chat-input");
    if (!node) return null;
    const rich = richEditor(node);
    if (!s.field || s.field.node !== (rich || node)) {
      leaveField();
      s.field = rich ? richField(rich) : plainField(node);
      s.place = s.field.begin(); s.shown = false; s.leave = s.field.follow();
    }
    return s.field;
  };
  const leaveField = () => { if (s.leave) s.leave(); s.leave = null; s.field = null; s.place = null; };

  // Each write into the composer: this text takes the place of the live text shown so far. An empty
  // text removes it. ``closed``: the next text goes right after this one.
  const write = (text, closed = false) => {
    const target = field();
    if (!target) return false;
    window.dispatchEvent(new CustomEvent("atlas:dictation-insert"));
    if (target.settle) target.settle();
    s.writing = true;
    try { s.place = target.replace(s.place, text ? (target.spaced(s.place.from) ? "" : " ") + text : ""); }
    catch { return false; }
    finally { s.writing = false; }
    s.shown = Boolean(text) && !closed;
    if (!s.shown) s.place = { ...s.place, from: s.place.to };
    return true;
  };
  // One piece of the dictation (closed at a pause), written once; the session goes on.
  const insertPiece = (text, to) => {
    const upto = Number.isInteger(to) ? Math.max(s.base, Math.min(to, s.finals.length)) : s.finals.length;
    const { stable } = pieces(upto, false);
    const value = clean(text || stable);
    s.base = upto; s.closed = s.closed.filter(range => range.to > s.base);
    if (s.live && s.live.from < s.base) s.live = null;
    if (!value) { if (s.shown && write("")) s.shownText = ""; return; }
    // Without a composer the piece is kept, in front of the rest: never dropped.
    if (s.carry || !write(value, true)) s.carry = clean(s.carry + " " + value);
    else s.shownText = "";
    showLive();
  };
  // The open text, shown where the dictation writes and replaced as it grows.
  const LIVE_EVERY = 180;
  let liveTimer = 0, liveAt = 0;
  const showLive = () => {
    if (liveTimer) return;
    liveTimer = setTimeout(() => requestAnimationFrame(() => {
      liveTimer = 0; liveAt = performance.now();
      if (s.state !== "live" || s.carry) return;
      const text = liveText();
      if (text === s.shownText) return;
      if ((text || s.shown) && write(text)) s.shownText = text;
    }), Math.max(0, LIVE_EVERY - (performance.now() - liveAt)));
  };
  // Enter: Open WebUI's own send button, once its state has the text (a few frames later).
  const submit = () => {
    let tries = 0;
    const attempt = () => {
      const send = document.getElementById("send-message-button");
      if (send && !send.disabled) { send.click(); return; }
      tries += 1;
      if (tries < 20) setTimeout(attempt, 50);
    };
    requestAnimationFrame(() => setTimeout(attempt, 0));
  };

  // --- session ---
  // --- the waveform: the microphone's level, drawn beside the button while listening ---
  let wave = null, waveRoom = true;
  // Shown only while listening, and only where it fits.
  const showWave = () => { if (wave) wave.hidden = !(waveRoom && (s.state === "starting" || s.state === "live")); };
  const WAVE_BARS = 22;
  const drawWave = () => {
    s.wave = 0;
    if (!wave || !s.analyser || (s.state !== "live" && s.state !== "starting")) return;
    const samples = new Float32Array(s.analyser.fftSize);
    s.analyser.getFloatTimeDomainData(samples);
    let sum = 0; for (const value of samples) sum += value * value;
    const level = Math.min(1, Math.sqrt(sum / samples.length) * 6);
    s.levels.push(level); if (s.levels.length > WAVE_BARS) s.levels.shift();
    const ratio = devicePixelRatio || 1, width = wave.clientWidth, height = wave.clientHeight;
    if (wave.width !== Math.round(width * ratio)) { wave.width = Math.round(width * ratio); wave.height = Math.round(height * ratio); }
    const context = wave.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0); context.clearRect(0, 0, width, height);
    context.fillStyle = getComputedStyle(wave).color;
    const step = width / WAVE_BARS, bar = Math.max(2, step * 0.55);
    s.levels.forEach((value, index) => {
      const h = Math.max(2, value * (height - 2));
      const x = width - (s.levels.length - index) * step + (step - bar) / 2;
      context.beginPath(); context.roundRect(x, (height - h) / 2, bar, h, bar / 2); context.fill();
    });
    s.wave = requestAnimationFrame(drawWave);
  };
  const release = () => {
    if (s.wave) { cancelAnimationFrame(s.wave); s.wave = 0; }
    s.analyser = null;
    if (s.stream) s.stream.getTracks().forEach(track => track.stop());
    if (s.audio) s.audio.close().catch(() => {});
    s.stream = null; s.audio = null;
  };
  const closeSocket = () => {
    const socket = s.socket; s.socket = null;
    if (socket) { socket.onmessage = socket.onclose = socket.onerror = null; try { socket.close(); } catch { /* already closed */ } }
  };
  // A session whose text is written lets the server finish (metering, done) in the
  // background; a new dictation waits for it (one session per user).
  let draining = null;
  const detach = () => {
    const socket = s.socket; s.socket = null;
    if (!socket) return;
    draining = new Promise(resolve => {
      const end = () => { clearTimeout(timer); try { socket.close(); } catch { /* already closed */ } resolve(); };
      const timer = setTimeout(end, 15000);
      socket.onmessage = event => { try { const data = JSON.parse(event.data); if (data.type === "done" || data.type === "error") end(); } catch { end(); } };
      socket.onclose = socket.onerror = () => { clearTimeout(timer); resolve(); };
    }).then(() => { draining = null; });
  };
  const stopAll = () => { release(); closeSocket(); clearInterval(s.ticker); clearTimeout(s.finishing); };
  const reset = () => { stopAll(); leaveField(); s = fresh(); render(); };
  // Escape: the microphone stops and the live text not yet closed is removed. Pieces already in
  // the composer stay (written text is never changed); the server gets no stop, so no final pass.
  const cancel = () => { if (s.state === "idle") return; stopAll(); if (s.shown) write(""); leaveField(); s = fresh(); render(); announce(t("cancelled")); };
  const fail = key => {
    if (s.state === "idle") return;
    stopAll();
    if (s.shown) { s.finals = []; s.partial = ""; s.closed = []; s.live = null; s.transcript = ""; s.shown = false; s.shownText = ""; }
    leaveField();
    s.state = "error"; s.error = t(key); render();
  };
  // The rest of the text is written once; without a composer it waits in the bubble.
  const deliver = () => {
    const value = finalText(), send = s.send;
    stopAll();
    if (!value ? (!s.shown || write("")) : write(value, true)) { leaveField(); s = fresh(); render(); announce(t("stopped")); if (send) submit(); return; }
    s.state = "error"; s.error = t("noComposer"); render();
  };
  const complete = () => {
    if (s.state === "idle" || s.state === "error") return;
    deliver();
  };
  const finish = (wait = STOP_WAIT) => {
    if (s.state === "starting" && (!s.socket || s.socket.readyState !== WebSocket.OPEN)) { const send = s.send; reset(); if (send) submit(); return; }
    if (s.state !== "starting" && s.state !== "live") return;
    s.state = "finishing"; render();
    try { s.socket.send(JSON.stringify({ type: "stop" })); } catch { /* the close handler completes */ }
    release();
    // The server sends the last final, the final pass, then done; never wait forever for it.
    s.deadline = performance.now() + wait;
    s.finishing = setTimeout(complete, wait);
  };
  // Enter while dictating: stop, then send everything recognised as soon as it is written.
  const sendNow = () => {
    s.send = true;
    if (s.state === "starting" || s.state === "live") { finish(SEND_WAIT); return; }
    if (s.state === "finishing" && s.deadline - performance.now() > SEND_WAIT) {
      clearTimeout(s.finishing); s.deadline = performance.now() + SEND_WAIT; s.finishing = setTimeout(complete, SEND_WAIT);
    }
  };
  const onMessage = event => {
    let data;
    try { data = JSON.parse(event.data); } catch { return; }
    if (data.type === "ready") {
      s.ready = true; s.engine = data.engine; s.fallback = Boolean(data.fallback); s.privacy = data.privacy === "strict" || data.privacy === "enhanced" ? data.privacy : "standard";
      // Unknown means it may leave: an older server did not say.
      s.audioOut = data.audio_out !== false; s.textOut = data.text_out !== false && Boolean(data.cleanup);
      if (s.state === "starting") s.state = "live";
    } else if (data.type === "partial") { s.partial = data.text || ""; s.partialAt = performance.now(); }
    else if (data.type === "final") {
      s.finals[data.index] = data.text || ""; s.partial = "";
      if (s.live && !s.live.final) s.live = null;
    } else if (data.type === "revised") {
      // The language was corrected: these segments take the place of those from there on. None of
      // them is in a piece yet, so the live text shown for them is replaced in one write.
      s.finals.length = Math.max(s.base, data.from); s.finals.push(...data.texts);
      s.closed = s.closed.filter(range => range.to <= data.from); s.live = null;
      s.partial = data.partial || ""; s.partialAt = performance.now();
    } else if (data.type === "engine") {
      s.engine = data.engine; s.audioOut = data.audio_out !== false;
    } else if (data.type === "cleaned") {
      if (data.final) { s.closed.push(data); s.live = null; } else { s.live = data; s.liveAt = performance.now(); }
    } else if (data.type === "transcript") {
      const text = typeof data.text === "string" ? clean(data.text) : "";
      if (data.last === false) insertPiece(text, data.to);
      else {
        s.transcript = text;
        // The text to write is here: written now, without waiting for the server's end.
        if (text && s.state === "finishing") { detach(); deliver(); return; }
      }
    } else if (data.type === "turn" && data.event === "end") {
      // Each pause closes a piece: its text goes into the composer while the microphone stays open.
      if (s.state === "live" && liveText() && s.socket && s.socket.readyState === WebSocket.OPEN) {
        try { s.socket.send(JSON.stringify({ type: "commit" })); } catch { /* the close handler reports it */ }
      }
    } else if (data.type === "limit") s.note = t("limit");
    else if (data.type === "error") { fail((data.code === "local_busy" && data.privacy === "strict") ? "strictBusy" : ERRORS[data.code] || "unavailable"); return; }
    else if (data.type === "done") {
      // The language heard: the next dictation starts writing in it, and still listens.
      if (/^[a-z]{2}$/.test(data.language || "")) try { localStorage.setItem("atlas-dictation-heard", data.language); } catch { /* the next one starts by listening */ }
      complete(); return;
    }
    render();
    if (data.type === "partial" || data.type === "final" || data.type === "revised" || data.type === "cleaned") showLive();
  };
  const microphoneError = error => {
    const name = error && error.name;
    if (name === "NotAllowedError" || name === "SecurityError") return "permission";
    if (name === "NotFoundError" || name === "OverconstrainedError") return "noMic";
    if (name === "NotReadableError" || name === "AbortError") return "micBusy";
    if (name === "NotSupportedError") return "insecure";
    return "unavailable";
  };
  const scope = () => {
    const query = new URLSearchParams(location.search);
    return query.get("org") && query.get("project") ? { org: query.get("org"), project: query.get("project") } : null;
  };
  const begin = async () => {
    leaveField();
    s = fresh();
    // Where the user was typing: the text goes there (the button keeps the focus in the editor).
    field();
    s.state = "starting"; s.started = performance.now(); render();
    s.ticker = setInterval(tip, 500);
    const current = s;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.AudioWorkletNode || !window.WebSocket) { fail("insecure"); return; }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    } catch (error) { if (s === current) fail(microphoneError(error)); return; }
    if (s !== current || s.state !== "starting") { stream.getTracks().forEach(track => track.stop()); return; }
    s.stream = stream;
    let capture;
    try {
      try { s.audio = new AudioContext({ sampleRate: 16000 }); } catch { s.audio = new AudioContext(); }
      await s.audio.audioWorklet.addModule("/api/atlas/dictation/dictation-worklet.js");
      if (s !== current) return;
      capture = new AudioWorkletNode(s.audio, "dictation-capture");
      const source = s.audio.createMediaStreamSource(stream);
      source.connect(capture);
      s.analyser = s.audio.createAnalyser(); s.analyser.fftSize = 1024; source.connect(s.analyser);
      if (!s.wave) s.wave = requestAnimationFrame(drawWave);
    } catch { if (s === current) fail("unavailable"); return; }
    if (draining) { await draining; if (s !== current) return; }
    const socket = new WebSocket(`${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/api/atlas/dictation/stream`);
    socket.binaryType = "arraybuffer"; s.socket = socket;
    socket.onmessage = onMessage;
    socket.onclose = () => { if (s !== current) return; if (s.state === "finishing") complete(); else fail(s.ready ? "network" : "unavailable"); };
    socket.onopen = () => {
      if (s !== current) return;
      // A dictation language only when the user chose one; never the interface language
      // (English interface, French speech: the provider returned nothing). Else detected:
      // the languages of the interface and the browser only help when the engine is unsure.
      let chosen = "";
      try { chosen = localStorage.getItem("atlas-dictation-language") || ""; } catch { chosen = ""; }
      const code = /^[a-z]{2}$/.test(chosen) ? chosen : null;
      let expected = null;
      try { expected = localStorage.getItem("atlas-dictation-heard"); } catch { expected = null; }
      // The conversation id lets the server apply the level chosen for this conversation.
      const chat = (location.pathname.match(/^\/c\/([A-Za-z0-9:_-]{1,120})$/) || [])[1] || "";
      // The level the privacy selector shows: the server never goes below it (a new
      // conversation has no id yet; its level is the pending choice).
      const shown = document.documentElement.dataset.atlasPrivacy;
      const privacy = shown === "strict" || shown === "enhanced" || shown === "standard" ? shown : null;
      socket.send(JSON.stringify({ type: "start", engine: "auto", dictation_language: code, expected_language: expected, languages: [locale(), ...(navigator.languages || [])], scope: scope(), chat, privacy, cleanup: true }));
      // Audio is sent from the start: the server reads it once its engine is ready.
      capture.port.onmessage = ({ data }) => { if (s === current && (s.state === "starting" || s.state === "live") && socket.readyState === WebSocket.OPEN) socket.send(data.pcm); };
    };
  };
  // A click: start, or stop and keep the text in the field.
  const toggle = () => {
    if (s.state === "starting" || s.state === "live") finish();
    else if (s.state === "error") { reset(); begin().catch(() => fail("unavailable")); }
    else if (s.state === "idle") begin().catch(() => fail("unavailable"));
  };
  // Enter is taken from the composer (or the page) only: other fields and buttons keep it.
  const takesEnter = target => {
    if (target === button) return false;
    const editor = document.getElementById("chat-input");
    if (editor && target instanceof Node && editor.contains(target)) return true;
    return !(target instanceof Element) || target === document.body || target === document.documentElement || !target.closest("input, textarea, select, button, a, [contenteditable], [role='dialog']");
  };

  // --- mounting: only once the installation enables it and the user is signed in ---
  const mount = () => {
    button = make("button", "atlas-dictation-button"); button.type = "button"; button.hidden = true;
    // The editor keeps its focus and cursor: the text goes where the user was typing.
    button.addEventListener("mousedown", event => event.preventDefault());
    button.addEventListener("click", toggle);
    document.body.append(button);
    wave = make("canvas", "atlas-dictation-wave"); wave.hidden = true; wave.setAttribute("aria-hidden", "true");
    document.body.append(wave);
    status = make("span", "atlas-dictation-status"); status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
    document.body.append(status);
    document.documentElement.dataset.atlasDictation = "on";
    resize = new ResizeObserver(schedule);
    addEventListener("resize", schedule, { passive: true });
    addEventListener("scroll", schedule, { passive: true, capture: true });
    document.addEventListener("transitionend", schedule, { passive: true, capture: true });
    // Captured before Open WebUI's editor: Enter stops and sends, Escape cancels.
    addEventListener("keydown", event => {
      if (s.state === "idle" || event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault(); event.stopImmediatePropagation();
        if (s.state === "error") reset(); else cancel();
        return;
      }
      if (event.key !== "Enter" || event.shiftKey || s.state === "error" || !takesEnter(event.target)) return;
      event.preventDefault(); event.stopImmediatePropagation();
      sendNow();
    }, true);
    // The send arrow while dictating does what Enter does: nothing recognised is left behind.
    addEventListener("click", event => {
      if (s.state !== "starting" && s.state !== "live" && s.state !== "finishing") return;
      if (!(event.target instanceof Element) || !event.target.closest("#send-message-button")) return;
      event.preventDefault(); event.stopImmediatePropagation();
      sendNow();
    }, true);
    render();
  };
  const probe = () => {
    // A cheap check: one element lookup, then one rectangle once mounted.
    if (button) { schedule(); return; }
    if (config === false || performance.now() < nextConfig || !document.getElementById("voice-input-button")) return;
    nextConfig = performance.now() + 15000;
    fetch("/api/atlas/dictation/config", { credentials: "same-origin", cache: "no-store" })
      .then(response => (response.ok ? response.json() : null))
      .then(value => {
        if (!value) return; // signed out or unavailable: tried again later
        config = Boolean(value.enabled);
        if (config && !button) mount();
      })
      .catch(() => {});
  };
  const start = () => { setInterval(probe, 400); probe(); };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, { once: true }); else start();
})();

// Privacy level of the conversation (packages/privacy.py, conversation_privacy.py): a compact
// pill above the composer shows it, and a click opens the three-choice selector, one line per
// level saying what leaves Atlas. Atlas stores the choice against the conversation id; a new
// conversation's choice is kept until its first message. Like the voice button, everything
// lives in document.body and is only positioned from the composer's rectangle: nothing is
// inserted into Open WebUI's trees, and only structure is read (#message-input-container).
(() => {
  "use strict";
  const WORDS = {
    en: { label: "Privacy", title: "Privacy of this conversation", standard: "Standard", enhanced: "Enhanced", strict: "Strict", standardText: "Messages are processed by the European AI providers Atlas uses.", enhancedText: "Names and identifiers are replaced by Atlas before anything leaves it.", strictText: "Nothing leaves machines operated by Atlas or your organisation. No web search.", organisation_minimum: "Your organisation requires a higher level.", no_owned_server: "Not available here: no model operated by Atlas is configured.", no_pseudonymiser: "Not available on this server yet.", conversation_started: "This conversation already has messages: start a new one to use this level.", failed: "The level could not be changed. Try again.", current: "current" },
    fr: { label: "Confidentialité", title: "Confidentialité de cette conversation", standard: "Standard", enhanced: "Renforcée", strict: "Stricte", standardText: "Les messages sont traités par les fournisseurs d’IA européens qu’utilise Atlas.", enhancedText: "Les noms et identifiants sont remplacés par Atlas avant tout envoi.", strictText: "Rien ne sort des machines exploitées par Atlas ou par votre organisation. Pas de recherche web.", organisation_minimum: "Votre organisation impose un niveau plus élevé.", no_owned_server: "Indisponible ici : aucun modèle exploité par Atlas n’est configuré.", no_pseudonymiser: "Pas encore disponible sur ce serveur.", conversation_started: "Cette conversation contient déjà des messages : ouvrez-en une nouvelle pour ce niveau.", failed: "Le niveau n’a pas pu être changé. Réessayez.", current: "actuel" },
    de: { label: "Datenschutz", title: "Datenschutz dieses Gesprächs", standard: "Standard", enhanced: "Erweitert", strict: "Streng", standardText: "Nachrichten werden von den europäischen KI-Anbietern verarbeitet, die Atlas nutzt.", enhancedText: "Namen und Kennungen ersetzt Atlas, bevor etwas Atlas verlässt.", strictText: "Nichts verlässt die von Atlas oder Ihrer Organisation betriebenen Rechner. Keine Websuche.", organisation_minimum: "Ihre Organisation verlangt eine höhere Stufe.", no_owned_server: "Hier nicht verfügbar: kein von Atlas betriebenes Modell ist eingerichtet.", no_pseudonymiser: "Auf diesem Server noch nicht verfügbar.", conversation_started: "Dieses Gespräch enthält bereits Nachrichten: Beginnen Sie ein neues für diese Stufe.", failed: "Die Stufe konnte nicht geändert werden. Bitte erneut versuchen.", current: "aktuell" },
    es: { label: "Privacidad", title: "Privacidad de esta conversación", standard: "Estándar", enhanced: "Reforzada", strict: "Estricta", standardText: "Los mensajes los procesan los proveedores de IA europeos que usa Atlas.", enhancedText: "Atlas sustituye nombres e identificadores antes de que nada salga.", strictText: "Nada sale de las máquinas operadas por Atlas o por su organización. Sin búsqueda web.", organisation_minimum: "Su organización exige un nivel más alto.", no_owned_server: "No disponible aquí: no hay ningún modelo operado por Atlas configurado.", no_pseudonymiser: "Aún no disponible en este servidor.", conversation_started: "Esta conversación ya tiene mensajes: abra una nueva para usar este nivel.", failed: "No se pudo cambiar el nivel. Inténtelo de nuevo.", current: "actual" },
    it: { label: "Privacy", title: "Privacy di questa conversazione", standard: "Standard", enhanced: "Rafforzata", strict: "Rigorosa", standardText: "I messaggi sono elaborati dai fornitori di IA europei usati da Atlas.", enhancedText: "Atlas sostituisce nomi e identificativi prima che qualcosa esca.", strictText: "Nulla esce dalle macchine gestite da Atlas o dalla tua organizzazione. Nessuna ricerca web.", organisation_minimum: "La tua organizzazione richiede un livello più alto.", no_owned_server: "Non disponibile qui: nessun modello gestito da Atlas è configurato.", no_pseudonymiser: "Non ancora disponibile su questo server.", conversation_started: "Questa conversazione contiene già messaggi: aprine una nuova per questo livello.", failed: "Impossibile cambiare il livello. Riprova.", current: "attuale" },
    nl: { label: "Privacy", title: "Privacy van dit gesprek", standard: "Standaard", enhanced: "Verscherpt", strict: "Strikt", standardText: "Berichten worden verwerkt door de Europese AI-aanbieders die Atlas gebruikt.", enhancedText: "Atlas vervangt namen en kenmerken voordat er iets naar buiten gaat.", strictText: "Niets verlaat de machines die Atlas of uw organisatie beheert. Geen zoeken op het web.", organisation_minimum: "Uw organisatie vereist een hoger niveau.", no_owned_server: "Hier niet beschikbaar: er is geen door Atlas beheerd model ingesteld.", no_pseudonymiser: "Nog niet beschikbaar op deze server.", conversation_started: "Dit gesprek bevat al berichten: begin een nieuw gesprek voor dit niveau.", failed: "Het niveau kon niet worden gewijzigd. Probeer het opnieuw.", current: "huidig" }
  };
  const locale = () => {
    let stored = "";
    try { stored = localStorage.getItem("locale") || ""; } catch { stored = ""; }
    return (stored || document.documentElement.lang || navigator.language || "en").toLowerCase().split("-")[0];
  };
  const t = key => (WORDS[locale()] || WORDS.en)[key] || WORDS.en[key];
  const make = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className; if (text) node.textContent = text; return node; };
  const shield = () => {
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24"); icon.setAttribute("aria-hidden", "true"); icon.setAttribute("fill", "none"); icon.setAttribute("stroke", "currentColor"); icon.setAttribute("stroke-width", "1.6");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("stroke-linejoin", "round"); path.setAttribute("d", "M12 3l7 3v5c0 4.5-3 8.3-7 10-4-1.7-7-5.5-7-10V6l7-3z");
    icon.append(path);
    return icon;
  };
  // Open WebUI's own conversation id (the one it forwards to Atlas); none on a new conversation.
  const chatId = () => (location.pathname.match(/^\/c\/([A-Za-z0-9:_-]{1,120})$/) || [])[1] || "";
  // Project conversations follow their project's level, not this selector.
  const inProject = () => { const query = new URLSearchParams(location.search); return Boolean(query.get("org") && query.get("project")); };
  let pill = null, menu = null, state = null, loadedFor = null, loading = false, error = "", queued = false, enabled = null, nextTry = 0;

  const load = () => {
    const chat = chatId();
    if (loading) return;
    loading = true;
    fetch("/api/atlas/privacy?chat=" + encodeURIComponent(chat), { credentials: "same-origin", cache: "no-store" })
      .then(response => (response.ok ? response.json() : null))
      .then(value => {
        loading = false;
        if (!value) { enabled = false; nextTry = performance.now() + 15000; return; }
        enabled = true; loadedFor = chat; state = value; render();
      })
      .catch(() => { loading = false; nextTry = performance.now() + 15000; });
  };
  const choose = level => {
    if (!state || level === state.level) { close(); return; }
    error = "";
    fetch("/api/atlas/privacy", { method: "PUT", credentials: "same-origin", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ chat: chatId(), level }) })
      .then(response => (response.ok ? response.json() : Promise.reject(new Error(String(response.status)))))
      .then(value => { state = value; close(); render(); })
      .catch(() => { error = t("failed"); renderMenu(); });
  };
  const close = () => { if (menu) menu.hidden = true; if (pill) pill.setAttribute("aria-expanded", "false"); };
  const renderMenu = () => {
    if (!menu || !state) return;
    menu.replaceChildren(make("p", "atlas-privacy-title", t("title")));
    for (const row of state.levels) {
      const item = make("button", "atlas-privacy-choice");
      item.type = "button"; item.setAttribute("role", "menuitemradio");
      item.setAttribute("aria-checked", String(row.id === state.level));
      item.dataset.level = row.id;
      const name = make("span", "atlas-privacy-name", t(row.id));
      const text = make("span", "atlas-privacy-text", t(row.id + "Text"));
      item.append(name, text);
      if (!row.available && row.id !== state.level) {
        item.disabled = true; item.setAttribute("aria-disabled", "true");
        item.append(make("span", "atlas-privacy-reason", t(row.reason) || ""));
      }
      item.addEventListener("click", () => choose(row.id));
      menu.append(item);
    }
    if (error) { const note = make("p", "atlas-privacy-error", error); note.setAttribute("role", "alert"); menu.append(note); }
  };
  const render = () => {
    if (!pill || !state) return;
    pill.dataset.level = state.level;
    // Read by the voice button: dictation never runs below the level shown here.
    document.documentElement.dataset.atlasPrivacy = state.level;
    const name = t(state.level);
    pill.querySelector(".atlas-privacy-pill-text").textContent = name;
    pill.setAttribute("aria-label", t("label") + (locale() === "fr" ? " : " : ": ") + name);
    pill.title = t(state.level + "Text");
    if (menu && !menu.hidden) renderMenu();
    place();
  };
  const mount = () => {
    pill = make("button", "atlas-privacy-pill"); pill.type = "button"; pill.hidden = true;
    pill.setAttribute("aria-haspopup", "menu"); pill.setAttribute("aria-expanded", "false");
    pill.append(shield(), make("span", "atlas-privacy-pill-text"));
    menu = make("div", "atlas-privacy-menu"); menu.hidden = true; menu.setAttribute("role", "menu");
    pill.addEventListener("mousedown", event => event.preventDefault());
    pill.addEventListener("click", () => {
      if (!menu.hidden) { close(); return; }
      error = ""; renderMenu(); menu.hidden = false; pill.setAttribute("aria-expanded", "true"); place();
      load();
    });
    document.addEventListener("pointerdown", event => { if (menu && !menu.hidden && !menu.contains(event.target) && !pill.contains(event.target)) close(); }, true);
    addEventListener("keydown", event => { if (event.key === "Escape" && menu && !menu.hidden) { event.stopPropagation(); close(); pill.focus(); } }, true);
    document.body.append(pill, menu);
    addEventListener("resize", schedule, { passive: true });
    addEventListener("scroll", schedule, { passive: true, capture: true });
  };
  const place = () => {
    queued = false;
    if (!pill) return;
    const composer = document.getElementById("message-input-container");
    // The pill gets its own room above the composer, outside the message list, so it never covers the last message line.
    // Over the project pages the native composer stays in the page but invisible: no pill there (it covered card buttons).
    const room = Boolean(state && composer && getComputedStyle(composer).visibility === "visible" && !inProject());
    if (document.documentElement.classList.contains("atlas-privacy-room") !== room) document.documentElement.classList.toggle("atlas-privacy-room", room);
    const rect = composer ? composer.getBoundingClientRect() : null;
    // The dictation's failure bubble takes the room above the composer while it is shown.
    const dictationNote = document.querySelector(".atlas-dictation-note:not([hidden])");
    const show = Boolean(room && rect && rect.width > 0 && rect.height > 0 && rect.top > 40 && rect.bottom <= innerHeight + 1 && !dictationNote);
    if (pill.hidden === show) pill.hidden = !show;
    if (!show) { close(); return; }
    const height = pill.offsetHeight || 28;
    pill.style.left = Math.round(Math.max(8, rect.left + 12)) + "px";
    pill.style.top = Math.round(rect.top - height - 6) + "px";
    if (!menu.hidden) {
      const width = Math.min(340, innerWidth - 16);
      menu.style.width = width + "px";
      menu.style.left = Math.round(Math.max(8, Math.min(rect.left + 12, innerWidth - width - 8))) + "px";
      menu.style.bottom = Math.round(innerHeight - rect.top + height + 12) + "px";
    }
  };
  const schedule = () => { if (!queued) { queued = true; requestAnimationFrame(place); } };
  const probe = () => {
    if (enabled === false && performance.now() < nextTry) return;
    if (!document.getElementById("message-input-container")) { if (pill) schedule(); return; }
    if (!pill) mount();
    if (loadedFor !== chatId()) { close(); load(); }
    schedule();
  };
  const start = () => { setInterval(probe, 500); probe(); };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, { once: true }); else start();
})();

// Commands (slash_commands.py): "/" typed first in a composer lists them, in the chat and in a
// project alike. Choosing one writes its name in the composer; the person sends it. A word of the
// list is matched by its own letters; anything else after "/" is ordinary text and closes the list.
// Open WebUI and OpenAtelierUI open their own list there for saved prompts: when it shows, ours
// stands above it and leaves it the keyboard.
(() => {
  "use strict";
  const WORDS = {
    en: { title: "Commands", status: "What is running, what waits for you, what was spent", connections: "Connected services and computers, and what each may do", schedule: "See the scheduled tasks, or prepare one", plan: "Propose a plan before any work", verify: "Check the last result again" },
    fr: { title: "Commandes", status: "Ce qui tourne, ce qui attend votre réponse, ce qui a été dépensé", connections: "Services et ordinateurs reliés, et leurs droits", schedule: "Voir les tâches planifiées, ou en préparer une", plan: "Proposer un plan avant de travailler", verify: "Contrôler de nouveau le dernier résultat" },
    de: { title: "Befehle", status: "Was läuft, was auf Sie wartet, was ausgegeben wurde", connections: "Verbundene Dienste und Computer und ihre Rechte", schedule: "Geplante Aufgaben ansehen oder eine vorbereiten", plan: "Vor der Arbeit einen Plan vorschlagen", verify: "Das letzte Ergebnis noch einmal prüfen" },
    es: { title: "Comandos", status: "Lo que está en curso, lo que espera su respuesta, lo gastado", connections: "Servicios y ordenadores conectados, y sus permisos", schedule: "Ver las tareas programadas o preparar una", plan: "Proponer un plan antes de trabajar", verify: "Comprobar de nuevo el último resultado" },
    it: { title: "Comandi", status: "Che cosa è in corso, che cosa attende la tua risposta, che cosa è stato speso", connections: "Servizi e computer collegati, e i loro diritti", schedule: "Vedere le attività pianificate o prepararne una", plan: "Proporre un piano prima di lavorare", verify: "Controllare di nuovo l’ultimo risultato" },
  };
  const NAMES = ["status", "connections", "schedule", "plan", "verify"];
  const FIELD = "#chat-input, .atlas-project-composer textarea";
  const NATIVE = "#commands-container, #suggestions-container";
  const words = () => {
    let stored = "";
    try { stored = localStorage.getItem("locale") || ""; } catch { stored = ""; }
    return WORDS[(stored || document.documentElement.lang || navigator.language || "en").toLowerCase().split("-")[0]] || WORDS.en;
  };
  let list = null, field = null, shown = [], chosen = 0, dismissed = "";
  const textOf = node => (node instanceof HTMLTextAreaElement ? node.value : node.innerText.replace(/\n$/, ""));
  const open = () => Boolean(list && !list.hidden);
  const close = () => { if (list) list.hidden = true; if (field) { field.removeAttribute("aria-controls"); field.removeAttribute("aria-activedescendant"); } };
  const place = () => {
    if (!open()) return;
    const composer = field.closest("#message-input-container, form") || field, rect = composer.getBoundingClientRect();
    if (!field.isConnected || !rect.width) { close(); return; }
    const native = document.querySelector(NATIVE), top = native ? Math.min(rect.top, native.getBoundingClientRect().top) : rect.top;
    const width = Math.min(460, rect.width, innerWidth - 16);
    list.style.width = width + "px";
    list.style.left = Math.round(Math.max(8, Math.min(rect.left, innerWidth - width - 8))) + "px";
    list.style.bottom = Math.round(innerHeight - top + 8) + "px";
    list.style.maxHeight = Math.max(120, Math.round(top - 16)) + "px";
  };
  // The whole field is the command word being written: its name takes its place.
  const write = name => {
    const text = "/" + name + " ", node = field, editor = node.editor;
    if (editor && editor.view && editor.state && !editor.isDestroyed) {
      const end = editor.state.doc.content.size - 1;
      editor.view.dispatch(editor.state.tr.insertText(text, 1, end));
      editor.view.focus();
    } else {
      node.focus({ preventScroll: true });
      if (node instanceof HTMLTextAreaElement) node.select(); else getSelection().selectAllChildren(node);
      document.execCommand("insertText", false, text);
    }
    close();
  };
  const render = () => {
    const say = words();
    if (!list) {
      list = document.createElement("div"); list.id = "atlas-commands"; list.className = "atlas-commands"; list.setAttribute("role", "listbox");
      // The composer keeps the focus.
      list.addEventListener("mousedown", event => event.preventDefault());
      document.body.append(list);
    }
    list.setAttribute("aria-label", say.title);
    list.replaceChildren(...shown.map((name, index) => {
      const row = document.createElement("button"); row.type = "button"; row.tabIndex = -1; row.id = "atlas-command-" + name;
      row.setAttribute("role", "option"); row.setAttribute("aria-selected", String(index === chosen));
      const label = document.createElement("span"); label.className = "atlas-command-name"; label.textContent = "/" + name;
      const text = document.createElement("span"); text.className = "atlas-command-text"; text.textContent = say[name];
      row.append(label, text);
      row.addEventListener("click", () => write(name));
      row.addEventListener("mousemove", () => { if (chosen !== index) { chosen = index; mark(); } });
      return row;
    }));
    list.hidden = false; field.setAttribute("aria-controls", list.id); mark(); place();
  };
  const mark = () => {
    [...list.children].forEach((row, index) => row.setAttribute("aria-selected", String(index === chosen)));
    list.children[chosen]?.scrollIntoView({ block: "nearest" });
    field.setAttribute("aria-activedescendant", "atlas-command-" + shown[chosen]);
  };
  const read = target => {
    const node = target instanceof Element ? target.closest(FIELD) : null;
    if (!node) return;
    field = node;
    const text = textOf(node);
    if (text !== dismissed) dismissed = "";
    const names = text.startsWith("/") && text !== dismissed ? NAMES.filter(name => ("/" + name).startsWith(text)) : [];
    if (!names.length) { close(); return; }
    if (names.join() !== shown.join() || !open()) { shown = names; chosen = 0; render(); } else place();
  };
  document.addEventListener("input", event => { const target = event.target; requestAnimationFrame(() => read(target)); }, true);
  document.addEventListener("focusout", event => { if (open() && event.target === field) close(); });
  document.addEventListener("keydown", event => {
    if (!open() || event.isComposing || !(event.target instanceof Element) || event.target.closest(FIELD) !== field) return;
    const take = () => { event.preventDefault(); event.stopImmediatePropagation(); };
    if (event.key === "Escape") { dismissed = textOf(field); take(); close(); return; }
    if (document.querySelector(NATIVE)) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      take(); chosen = (chosen + (event.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length; mark();
    } else if (event.key === "Tab" && !event.shiftKey) { take(); write(shown[chosen]); }
    else if (event.key === "Enter" && !event.shiftKey) {
      // A name written whole is sent as it is.
      if (textOf(field) === "/" + shown[chosen]) close(); else { take(); write(shown[chosen]); }
    }
  }, true);
  addEventListener("resize", place, { passive: true });
})();
