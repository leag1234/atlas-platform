"""Open one app file in headless Chromium and report what a person would hit.

Runs on its own (standard library and Playwright only), inside the render
container or, for development, on the host: services/orchestrator/app_render.py
passes this file's source to ``python -I -c``, the settings as the first
argument (JSON) and the HTML file on standard input. It prints one JSON object
per line: {"stage": "launched"}, {"stage": "loaded"}, then {"result": {...}}.

The page is served at a fixed https address by request interception with the
side view's headers (CSP with sandbox, Permissions-Policy); every other request
is aborted and recorded. Nothing reaches the network.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import mimetypes
import os
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import unquote, urlsplit

APP_URL = "https://app.atlas-render.invalid/app.html"
BUTTONS = "button, [role=button], input[type=button], input[type=submit]"
MAX_ITEMS = 8
MAX_TEXT = 160

# The page records its own policy violations, listeners and sound starts.
# A sound started before the person's first press or key is blocked by the
# browser's autoplay rule ("The AudioContext was not allowed to start"): the
# check's own evaluate() calls count as a gesture for the browser, so the page
# notes trusted presses itself.
INIT_SCRIPT = """
(() => {
  const s = (window.__atlasRender = { violations: [], listeners: {}, gesture: false, audio: [], sounds: 0 });
  // A fixed sequence for Math.random: the same file shows the same states
  // (questions, levels) at each check, so a repair is judged on the same run.
  let seed = 0x2f6b4c1d;
  Math.random = () => {
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  for (const type of ['pointerdown', 'mousedown', 'keydown', 'touchstart', 'click']) {
    window.addEventListener(type, (e) => { if (e.isTrusted) s.gesture = true; }, true);
  }
  const early = (what) => {
    if (!s.gesture && s.audio.length < 4 && !s.audio.includes(what)) s.audio.push(what);
  };
  for (const name of ['AudioContext', 'webkitAudioContext']) {
    const Original = window[name];
    if (typeof Original !== 'function') continue;
    const Wrapped = function (...args) {
      early(name);
      return new Original(...args);
    };
    Wrapped.prototype = Original.prototype;
    try { Object.defineProperty(window, name, { value: Wrapped, configurable: true, writable: true }); } catch (e) {}
  }
  // Sounds started, for the checks of the expectations ledger ("sound").
  try {
    const Source = window.AudioScheduledSourceNode && AudioScheduledSourceNode.prototype;
    if (Source) {
      const start = Source.start;
      Source.start = function (...args) { s.sounds += 1; return start.apply(this, args); };
    }
  } catch (e) {}
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    s.sounds += 1;
    if (!this.muted) early(this.tagName.toLowerCase() + '.play()');
    return play.apply(this, args);
  };
  document.addEventListener('securitypolicyviolation', (e) => {
    s.violations.push({
      directive: String(e.effectiveDirective || e.violatedDirective || ''),
      uri: String(e.blockedURI || '').slice(0, 120),
    });
  }, true);
  const add = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function (type, fn, options) {
    try { s.listeners[type] = (s.listeners[type] || 0) + 1; } catch (e) {}
    return add.call(this, type, fn, options);
  };
})();
"""

INSPECT = """
() => {
  const s = window.__atlasRender || { violations: [], listeners: {} };
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || r.bottom <= 0 || r.right <= 0) return false;
    if (r.left >= innerWidth) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && Number(st.opacity) > 0.05;
  };
  const body = document.body;
  let visible = false;
  if (body) {
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    while (!visible && walker.nextNode()) {
      const node = walker.currentNode;
      visible = !!(node.textContent.trim() && node.parentElement && shown(node.parentElement));
    }
    const all = body.querySelectorAll('*');
    for (let i = 0; !visible && i < all.length && i < 5000; i++) {
      const el = all[i];
      const tag = el.tagName.toLowerCase();
      if (['canvas', 'svg', 'img', 'video', 'input', 'select', 'textarea', 'button', 'progress', 'meter'].includes(tag)) {
        visible = shown(el);
        continue;
      }
      const st = getComputedStyle(el);
      const painted = (st.backgroundColor !== 'rgba(0, 0, 0, 0)' && st.backgroundColor !== 'transparent')
        || st.backgroundImage !== 'none' || parseFloat(st.borderTopWidth) > 0;
      if (painted) {
        const r = el.getBoundingClientRect();
        visible = r.width >= 16 && r.height >= 16 && shown(el);
      }
    }
  }
  const events = ['click', 'pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart',
    'touchend', 'submit', 'change', 'input', 'keydown', 'keyup', 'keypress'];
  let handlers = events.some((t) => s.listeners[t] > 0);
  const props = events.map((t) => 'on' + t);
  if (!handlers) {
    const targets = [window, document, ...(body ? body.querySelectorAll('*') : [])];
    handlers = targets.some((el) => props.some((p) => typeof el[p] === 'function'));
  }
  const buttons = body ? [...body.querySelectorAll(%s)].filter(shown).length : 0;
  return { visible, buttons, handlers, violations: s.violations.slice(0, 20) };
}
""" % json.dumps(BUTTONS)

# Every <img> of the page, shown or not: one without a source, or whose source
# did not decode, is a broken picture in the side view.
IMAGES = """
() => [...document.images].map((img) => {
  const src = (img.getAttribute('src') || '').trim();
  const srcset = (img.getAttribute('srcset') || '').trim();
  const name = img.id ? '#' + img.id : (img.alt ? 'alt="' + img.alt.slice(0, 40) + '"' : 'img');
  if (!src && !srcset) return { name, src: '', reason: 'empty' };
  if (img.complete && img.naturalWidth === 0) return { name, src: src.slice(0, 60), reason: 'unloadable' };
  return null;
}).filter(Boolean).slice(0, 8)
"""
AUDIO = "() => ((window.__atlasRender || {}).audio || []).slice(0, 4)"

# The checks of the expectations ledger (services/orchestrator/expectations.py):
# find the element a requirement names (by a pinned id, else by role and
# words in its label, text, id, title or aria-label), act on it, and compare
# what the page shows, stores and plays before and after.
MAX_ASSERTIONS = 24
# An element that only shows in a later state of the app (a replay button at
# the end of a game, a panel a press opens, a message after a countdown) is
# not missing when the page opens: the check plays the app forward to reach
# it, pressing its visible controls in turn and running its clock, at most
# REACH_STEPS steps and REACH_MS of real time. Staging -151: a quiz's
# "Replay" button, hidden until the last question, was reported as not
# working in three versions that had it.
REACH_STEPS = 60
REACH_MS = 2500
# Page time a step runs after a press (the next question shows), and when
# nothing can be pressed (a countdown runs out).
REACH_PRESS_MS = 1500
REACH_IDLE_MS = 5000
PRESS = r"""
(step) => {
  const target = window.__atlasTarget;
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && Number(st.opacity) > 0.05;
  };
  const controls = [...document.querySelectorAll(
    'button,[role=button],input[type=button],input[type=submit]'
  )].slice(0, 400).filter((el) => el !== target && !el.disabled && shown(el));
  if (!controls.length) return false;
  controls[step % controls.length].click();
  return true;
}
"""
FIND = r"""
(spec) => {
  const fold = (t) => String(t || '').normalize('NFKD').replace(/[̀-ͯ]/g, '')
    .toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  const ROLES = {
    button: 'button,[role=button],input[type=button],input[type=submit],summary',
    slider: 'input[type=range],[role=slider],input[type=number]',
    input: 'input:not([type=button]):not([type=submit]):not([type=hidden]),textarea,select,[contenteditable=true]',
    select: 'select,[role=listbox],[role=radiogroup]',
    drawing: 'canvas,svg',
    any: 'body *',
  };
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && Number(st.opacity) > 0.05;
  };
  const text = (node, limit) => {
    const t = node ? (node.textContent || '') : '';
    return t.length <= limit ? t : '';
  };
  const names = (el) => {
    const parts = ['id', 'aria-label', 'title', 'placeholder', 'name', 'value', 'alt']
      .map((a) => el.getAttribute(a));
    parts.push(text(el, 120));
    if (el.id) {
      for (const label of document.querySelectorAll('label[for="' + CSS.escape(el.id) + '"]')) parts.push(label.textContent);
    }
    const label = el.closest('label');
    if (label) parts.push(text(label, 120));
    const by = el.getAttribute('aria-labelledby');
    if (by) for (const id of by.split(/\s+/)) parts.push(text(document.getElementById(id), 120));
    parts.push(text(el.previousElementSibling, 60));
    if (el.parentElement && el.parentElement !== document.body) parts.push(text(el.parentElement, 80));
    return fold(parts.filter(Boolean).join(' '));
  };
  const words = (spec.words || []).map(fold).filter(Boolean);
  const pool = [];
  if (spec.bound) {
    const el = document.getElementById(spec.bound);
    if (el) pool.push(el);
  }
  const all = [...document.querySelectorAll(ROLES[spec.role] || ROLES.any)].slice(0, 4000);
  const matching = all.filter((el) => !words.length || words.some((w) => names(el).includes(w)));
  if (spec.role === 'any' || !spec.role) {
    // The innermost element first, not the container around it.
    matching.sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
  }
  pool.push(...matching);
  const el = pool.find(shown) || pool[0];
  if (!el) return null;
  window.__atlasTarget = el;
  return { id: el.id || '', visible: shown(el), tag: el.tagName.toLowerCase() };
}
"""
SET_VALUE = r"""
() => {
  const t = window.__atlasTarget;
  if (!t) return false;
  const type = String(t.type || '').toLowerCase();
  if (t.tagName === 'SELECT') {
    if (t.options.length > 1) t.selectedIndex = (t.selectedIndex + 1) % t.options.length;
  } else if (type === 'checkbox' || type === 'radio') {
    t.click();
    return true;
  } else if (type === 'range' || type === 'number') {
    const min = t.min !== '' ? Number(t.min) : 0;
    const max = t.max !== '' ? Number(t.max) : 100;
    const now = Number(t.value || min);
    let next = now + (max - min) / 4;
    if (next > max) next = now - (max - min) / 4;
    t.value = String(Math.round(next));
  } else if (type === 'color') {
    t.value = t.value === '#ff0000' ? '#0000ff' : '#ff0000';
  } else if ('value' in t) {
    t.value = String(t.value || '') + '1';
  } else if (t.isContentEditable) {
    t.textContent += '1';
  } else if (t.getAttribute('role') === 'slider') {
    t.focus();
    return 'key';
  }
  t.dispatchEvent(new Event('input', { bubbles: true }));
  t.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
}
"""
# What the page shows (text, classes, styles, values but the acted-on
# element's own, drawings), stores and plays.
FINGERPRINT = r"""
() => {
  const s = window.__atlasRender || {};
  const target = window.__atlasTarget;
  let h = 0;
  const add = (t) => { t = String(t); for (let i = 0; i < t.length; i++) h = (Math.imul(h, 31) + t.charCodeAt(i)) | 0; };
  const body = document.body;
  if (body) {
    add(body.innerText.slice(0, 20000));
    const all = body.querySelectorAll('*');
    for (let i = 0; i < all.length && i < 4000; i++) {
      const e = all[i];
      const c = e.getAttribute('class');
      if (c) add(c);
      const st = e.getAttribute('style');
      if (st) add(st);
      if (e !== target && typeof e.value === 'string') add(e.value);
      if (e !== target && e.checked) add('checked');
      if (e.tagName === 'CANVAS') { try { add(e.toDataURL()); } catch (x) {} }
    }
  }
  let store = '';
  for (const name of ['localStorage', 'sessionStorage']) {
    try {
      const area = window[name];
      for (let i = 0; i < area.length; i++) { const k = area.key(i); store += name + ':' + k + '=' + area.getItem(k) + ';'; }
    } catch (x) {}
  }
  return { page: h, store: store.slice(0, 20000), sounds: s.sounds || 0 };
}
"""
# The main colours of the page, by painted area.
PALETTE = r"""
() => {
  const area = {};
  const add = (c, a) => { if (!c || c === 'rgba(0, 0, 0, 0)' || c === 'transparent' || c === 'none') return; area[c] = (area[c] || 0) + a; };
  const page = innerWidth * innerHeight;
  if (document.body) {
    add(getComputedStyle(document.documentElement).backgroundColor, page);
    add(getComputedStyle(document.body).backgroundColor, page);
    const all = document.body.querySelectorAll('*');
    for (let i = 0; i < all.length && i < 3000; i++) {
      const e = all[i];
      const r = e.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      const st = getComputedStyle(e);
      if (st.display === 'none' || st.visibility === 'hidden') continue;
      const a = Math.min(r.width * r.height, page);
      add(st.backgroundColor, a);
      if (e instanceof SVGElement) add(st.fill, a / 2);
      if ([...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) add(st.color, a / 10);
    }
  }
  return Object.entries(area).sort((x, y) => y[1] - x[1]).slice(0, 6).map((x) => x[0]);
}
"""


def emit(payload: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def short(text: object) -> str:
    return " ".join(str(text).split())[:MAX_TEXT]


def reach(
    page: Any, spec: dict[str, Any], clock: bool, run_later: Any, budget_ms: int
) -> tuple[dict[str, Any] | None, int]:
    """Play the app forward until the element shows (REACH_STEPS, REACH_MS).

    Each step presses the next visible control (in turn, never the element
    itself) and runs the page's clock. Returns what FIND found last and the
    number of steps that showed the element (0: it never showed).
    """
    ends = time.monotonic() + max(0, min(REACH_MS, budget_ms)) / 1000
    found: dict[str, Any] | None = None
    for step in range(REACH_STEPS):
        if time.monotonic() > ends:
            break
        pressed = bool(page.evaluate(PRESS, step))
        if clock:
            run_later(REACH_PRESS_MS if pressed else REACH_IDLE_MS)
        elif pressed:
            page.wait_for_timeout(60)
        else:
            # Nothing to press and no clock to run: no later state is reachable.
            break
        value = page.evaluate(FIND, spec)
        found = value if isinstance(value, dict) else None
        if found is not None and found.get("visible"):
            return found, step + 1
    return found, 0


def run_assertion(
    page: Any,
    spec: dict[str, Any],
    clock: bool,
    run_later: Any,
    reach_ms: int = 0,
) -> dict[str, Any]:
    """One requirement check: find the element, act on it, compare the page.

    reach_ms: when the element is missing or hidden as the page opens, the
    time to play the app forward to a state that shows it (on a page of its
    own). "explored" then says it was tried and "reached" after how many
    steps; an element still not shown is never acted on.
    """
    from playwright.sync_api import Error

    entry: dict[str, Any] = {
        "id": str(spec.get("id") or "")[:16],
        "found": False,
        "visible": False,
        "matched_id": "",
        "met": [],
    }
    try:
        found = page.evaluate(FIND, spec)
        if not (isinstance(found, dict) and found.get("visible")) and reach_ms > 0:
            entry["explored"] = True
            later, steps = reach(page, spec, clock, run_later, reach_ms)
            if later is not None:
                found = later
            if steps:
                entry["reached"] = steps
    except Error as error:
        entry["error"] = short(error)[:80]
        return entry
    if not isinstance(found, dict):
        return entry
    entry.update(
        found=True,
        visible=bool(found.get("visible")),
        matched_id=str(found.get("id") or "")[:60],
    )
    expects = [name for name in spec.get("expect") or [] if isinstance(name, str)]
    if entry["visible"] and "present" in expects:
        entry["met"].append("present")
    if not any(name != "present" for name in expects) or not entry["visible"]:
        return entry
    action = spec.get("action")
    try:
        before = page.evaluate(FINGERPRINT)
        if action == "click":
            handle = page.evaluate_handle("() => window.__atlasTarget").as_element()
            if handle is not None:
                handle.click(timeout=1000, no_wait_after=True)
        elif action == "set":
            if page.evaluate(SET_VALUE) == "key":
                page.keyboard.press("ArrowRight")
        elif action == "key":
            page.evaluate(
                "() => { const t = window.__atlasTarget; if (t && t.focus) t.focus(); }"
            )
            page.keyboard.press(str(spec.get("key") or "Space"))
        if clock:
            run_later(1500)
        page.wait_for_timeout(150)
        after = page.evaluate(FINGERPRINT)
    except Error as error:
        entry["error"] = short(error)[:80]
        return entry
    if after.get("page") != before.get("page"):
        entry["met"].append("changes")
    if after.get("store") != before.get("store"):
        entry["met"].append("stores")
    if int(after.get("sounds") or 0) > int(before.get("sounds") or 0):
        entry["met"].append("sound")
    return entry


# use_app: the agent uses the delivered page as the person will, opened from
# the file itself (no side-view sandbox, so its storage is real and survives a
# reload). Each step is an action the agent chose; after each one the worker
# reports what the page shows, stores and throws.
USE_STEP_TEXT = 800
USE_FINAL_TEXT = 4000
USE_FIELDS = 30
USE_STORAGE_VALUE = 400
USE_STORAGE_KEYS = 50
USE_WAIT_MS = 5000
# A click or a key again and again in one step: a limit is passed by going past it.
USE_TIMES = 100
USE_SETTLE_MS = 250
OBSERVE = r"""
(limits) => {
  const body = document.body;
  const out = { title: String(document.title || '').slice(0, 200) };
  if (limits.text) {
    out.text = body ? body.innerText.replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim().slice(0, limits.text) : '';
    const fields = [];
    for (const el of document.querySelectorAll('input,select,textarea,output,[contenteditable=true]')) {
      if (fields.length >= limits.fields) break;
      const type = String(el.type || '').toLowerCase();
      if (type === 'hidden' || type === 'password') continue;
      const name = el.id || el.getAttribute('name') || el.getAttribute('aria-label')
        || el.getAttribute('placeholder')
        || (el.labels && el.labels[0] && el.labels[0].innerText.split('\n')[0].trim())
        || el.tagName.toLowerCase();
      let value;
      if (type === 'checkbox' || type === 'radio') value = !!el.checked;
      else if (el.tagName === 'OUTPUT' || el.isContentEditable) value = String(el.textContent || '').slice(0, 200);
      else value = String(el.value == null ? '' : el.value).slice(0, 200);
      fields.push({ name: String(name).slice(0, 60), value });
    }
    out.fields = fields;
  }
  if (limits.storage) {
    out.storage = {};
    for (const n of ['localStorage', 'sessionStorage']) {
      try {
        const area = window[n];
        const items = {};
        for (let i = 0; i < area.length && i < limits.keys; i++) {
          const k = area.key(i);
          items[k] = String(area.getItem(k)).slice(0, limits.value);
        }
        out.storage[n] = items;
      } catch (e) {
        out.storage[n] = null;
      }
    }
  }
  return out;
}
"""


def use_locator(page: Any, target: str, action: str) -> tuple[Any, str]:
    """The element a step names: a CSS selector, else by accessible name,
    label, placeholder or visible text (exact before partial). Returns the
    locator and how it was found, or (None, "")."""
    from playwright.sync_api import Error

    def role(name: str, exact: bool) -> Any:
        return lambda: page.get_by_role(name, name=target, exact=exact)

    def typing() -> Any:
        yield "label", lambda: page.get_by_label(target, exact=True)
        yield "placeholder", lambda: page.get_by_placeholder(target, exact=True)
        for name in ("textbox", "spinbutton", "combobox", "slider"):
            yield name, role(name, True)
        yield "label_partial", lambda: page.get_by_label(target)
        yield "placeholder_partial", lambda: page.get_by_placeholder(target)

    def pressing() -> Any:
        for name in ("button", "link", "checkbox", "radio", "tab"):
            yield name, role(name, True)
        yield "text", lambda: page.get_by_text(target, exact=True)
        yield "button_partial", role("button", False)
        yield "text_partial", lambda: page.get_by_text(target)

    def ways() -> Any:
        selector = ("selector", lambda: page.locator(target))
        groups = (typing, pressing) if action == "set" else (pressing, typing)
        named = [way for group in groups for way in group()]
        if not target.isalpha():
            return [selector, *named]
        # One word alone is a name before it is a tag: a field called Label, a
        # button called Menu were looked for among the tags of the page.
        whole = [way for way in named if not way[0].endswith("_partial")]
        return [*whole, selector, *(way for way in named if way not in whole)]

    for how, make in ways():
        try:
            locator = make()
            count = locator.count()
        except Error:
            continue
        if not count:
            continue
        for index in range(min(count, 5)):
            candidate = locator.nth(index)
            try:
                if candidate.is_visible():
                    return candidate, how
            except Error:
                continue
        return locator.first, how
    return None, ""


SET_ANY = r"""
(el, value) => {
  el.value = String(value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return String(el.value);
}
"""
DESCRIBE = "(el) => [el.tagName.toLowerCase(), String(el.type || '').toLowerCase(), !!el.isContentEditable]"


# What the page plays, read on its way out: the speakers are muted here, and a page
# that played nothing, or played it distorted, looked the same as one that worked.
# Two readings overlap, so that no sample is missed.
EAR = """(() => {
  if (!window.AudioNode || !window.AudioDestinationNode) return;
  const join = AudioNode.prototype.connect, part = AudioNode.prototype.disconnect;
  const ears = new Map();
  let peak = 0;
  const listen = () => {
    for (const ear of ears.values()) {
      const wave = new Float32Array(ear.fftSize);
      ear.getFloatTimeDomainData(wave);
      for (const one of wave) { const size = Math.abs(one); if (size > peak) peak = size; }
    }
  };
  const ear = (to) => {
    if (!(to instanceof AudioDestinationNode)) return to;
    if (window.OfflineAudioContext && to.context instanceof OfflineAudioContext) return to;
    if (!ears.has(to.context)) {
      const made = to.context.createAnalyser();
      made.fftSize = 8192;
      join.call(made, to);
      ears.set(to.context, made);
      if (ears.size === 1) setInterval(listen, 60);
    }
    return ears.get(to.context);
  };
  AudioNode.prototype.connect = function (to, ...rest) {
    const real = ear(to);
    const back = join.call(this, real, ...rest);
    return real === to ? back : to;
  };
  AudioNode.prototype.disconnect = function (to, ...rest) {
    return to === undefined ? part.call(this) : part.call(this, typeof to === "object" ? ear(to) : to, ...rest);
  };
  window.__atlasHeard = () => {
    if (!ears.size) return null;
    listen();
    const heard = Math.round(peak * 100) / 100;
    peak = 0;
    return heard;
  };
})()"""
# What can be pressed on the page, and how each one is named in a step. A grid made
# of plain boxes has no label: whoever used the page saw that it was there, found
# nothing to press and took a working app for a dead one (2026-12-31).
PRESSED = """(() => {
  const add = EventTarget.prototype.addEventListener, pressed = new WeakSet();
  const kinds = new Set(['click','mousedown','pointerdown','touchstart','mouseup','pointerup']);
  EventTarget.prototype.addEventListener = function (kind, ...rest) {
    if (kinds.has(kind) && this instanceof Element) pressed.add(this);
    return add.call(this, kind, ...rest);
  };
  window.__atlasPressed = pressed;
})()"""
# What a control says it is, as someone who sees the page reads it.
LABELLED = r"""(el) => String(el.getAttribute('aria-label') || el.innerText || el.title || el.placeholder || (el.labels && el.labels[0] && el.labels[0].innerText) || el.name || '').replace(/\s+/g, ' ').trim().slice(0, 40)"""
# Whether someone looking at the screen sees it, without scrolling the page or what
# holds it. The browser scrolls by itself before each step, and said nothing of it: a
# product whose main button is under the edge was told to be easy to use.
ON_SCREEN = """(el) => {
  const box = el.getBoundingClientRect();
  let left = Math.max(0, box.left), right = Math.min(innerWidth, box.right);
  let top = Math.max(0, box.top), bottom = Math.min(innerHeight, box.bottom);
  for (let up = el.parentElement; up && up !== document.body && up !== document.documentElement; up = up.parentElement) {
    const style = getComputedStyle(up), frame = up.getBoundingClientRect();
    if (style.overflowX !== 'visible') { left = Math.max(left, frame.left); right = Math.min(right, frame.right); }
    if (style.overflowY !== 'visible') { top = Math.max(top, frame.top); bottom = Math.min(bottom, frame.bottom); }
  }
  const seen = Math.max(0, right - left) * Math.max(0, bottom - top);
  const whole = Math.min(box.width, innerWidth) * Math.min(box.height, innerHeight);
  return !whole || seen >= whole / 2;
}"""
CONTROLS = (
    r"""
(limits) => {
  const labelled = """
    + LABELLED
    + r""";
  const NATIVE = 'button,a[href],input:not([type=hidden]),select,textarea,summary,canvas,[role=button],[role=tab],[role=checkbox],[role=switch],[role=slider],[tabindex]';
  const pressed = window.__atlasPressed || new WeakSet();
  const clean = (text) => String(text || '').replace(/\s+/g, ' ').trim();
  const shown = (el) => { const box = el.getBoundingClientRect(); return box.width > 0 && box.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
  const found = [];
  for (const el of document.body ? document.body.querySelectorAll('*') : []) {
    if (found.length >= limits.most) break;
    const box = el.getBoundingClientRect();
    if (box.width < 4 || box.height < 4) continue;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none') continue;
    const above = el.parentElement ? getComputedStyle(el.parentElement).cursor : '';
    const pointer = style.cursor === 'pointer' && above !== 'pointer';
    if (!(el.matches(NATIVE) || pressed.has(el) || el.onclick || el.onpointerdown || el.onmousedown || pointer)) continue;
    if (el.contains(document.activeElement) && el === document.body) continue;
    // A frame that holds other controls and only listens for them is not one.
    if (!el.matches(NATIVE) && box.width * box.height > innerWidth * innerHeight * 0.5) continue;
    found.push({ el, box, style });
  }
  const often = new Map();
  for (const { el } of found) for (const name of el.classList) often.set(name, (often.get(name) || 0) + 1);
  const groups = new Map(), looks = {};
  for (const { el, box, style } of found) {
    let css = el.tagName.toLowerCase();
    if (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1) css = '#' + CSS.escape(el.id);
    else {
      const named = [...el.classList].sort((a, b) => often.get(b) - often.get(a))[0];
      if (named) css += '.' + CSS.escape(named);
    }
    if (!groups.has(css)) groups.set(css, { target: css, count: 0, tops: [], named: [], all: [...document.querySelectorAll(css)].filter(shown), at: [] });
    const group = groups.get(css);
    const label = labelled(el);
    group.tops.push(Math.round(box.top / 4));
    const place = group.all.indexOf(el);
    group.at.push(place);
    if (label && group.named.length < limits.labels) group.named.push([place, label]);
    group.kind = el.tagName.toLowerCase() + (el.type && el.tagName === 'INPUT' ? ':' + el.type : '');
    looks[css + (group.count ? ' #' + group.count : '')] = [clean(el.className && el.className.baseVal === undefined ? el.className : ''), style.backgroundColor, style.opacity, el.getAttribute('aria-pressed') || '', el.checked ? 'checked' : ''].filter((part) => part && part !== '1').join(' ');
    group.count += 1;
  }
  const list = [];
  for (const group of groups.values()) {
    const rows = {};
    for (const top of group.tops) rows[top] = (rows[top] || 0) + 1;
    const sizes = Object.values(rows);
    const entry = { target: group.target, kind: group.kind };
    if (group.count > 1) {
      entry.count = group.count;
      if (sizes.length > 1 && sizes.every((size) => size === sizes[0] && size > 1)) entry.laid_out = sizes.length + ' rows of ' + sizes[0];
    }
    // Others match the same words: each one is named by its own place.
    if (group.all.length > 1) entry.places = group.at.length > limits.labels ? [group.at[0], group.at[group.at.length - 1]] : group.at;
    if (group.named.length) entry.named = group.named;
    list.push(entry);
  }
  return { list: list.slice(0, limits.groups), looks };
}
"""
)
CONTROL_LIMITS = {"most": 600, "groups": 40, "labels": 16}
LOOKS_TOLD = 6
# Where things are and what is drawn: the place of every element, and the largest
# drawings to take a picture of. Never the whole page: a click on a control that does
# nothing still moves its focus ring and lights what the mouse is over.
DRAWING = """() => {
  const places = [], drawn = [];
  for (const element of [...document.body.querySelectorAll('*')].slice(0, 1500)) {
    const box = element.getBoundingClientRect();
    if (!box.width || !box.height) continue;
    if (!element.closest(':hover') || element.matches('canvas,svg,img,video')) {
      if (!element.closest('button:hover,a:hover,label:hover,[role=button]:hover'))
        places.push([box.x, box.y, box.width, box.height].map(Math.round).join());
    }
    if (element.matches('canvas,svg,img,video') && !element.closest('button,a,label')) {
      const x = Math.max(0, box.x), y = Math.max(0, box.y);
      const width = Math.min(innerWidth, box.right) - x;
      const height = Math.min(innerHeight, box.bottom) - y;
      if (width >= 8 && height >= 8) drawn.push({x, y, width, height});
    }
  }
  drawn.sort((a, b) => b.width * b.height - a.width * a.height);
  return {places: places.join(';'), boxes: drawn.slice(0, 4)};
}"""
NOT_RUN = "not_run: the time of this call was used up before it, not by the page"
HIDDEN = "hidden now: it is on the page, open what holds it first"
HEARD = "() => (window.__atlasHeard ? window.__atlasHeard() : null)"


def step_text_limit(use: dict[str, Any]) -> int:
    """How much visible text is reported after each step: the caller's own
    bound when it asks for one (use.step_text: a caller that compares the
    steps reads more of the page), never under USE_STEP_TEXT nor over what is
    reported of the last state."""
    try:
        asked = int(use.get("step_text") or 0)
    except (TypeError, ValueError):
        asked = 0
    return min(USE_FINAL_TEXT, max(USE_STEP_TEXT, asked))


# A value no longer than this is typed, one key after the other; a longer one
# arrives at once, as a paste does.
TYPED_CHARACTERS = 200


def chosen_file(
    value: Any,
    beside: dict[str, tuple[str, bytes]],
    saved: list[tuple[int, Any]],
    text: Any = None,
) -> dict[str, Any]:
    """The file a person picks: one written for the trial when its text is given
    (an older save, a damaged file), one the page gave them to download, the last
    of that name (the last of all without a name), or one that lies beside it."""
    wanted = str(value or "")
    if isinstance(text, str):
        name = os.path.basename(wanted) or "file.txt"
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return {"name": name, "mimeType": kind, "buffer": text.encode()}
    for _, file in reversed(saved):
        if wanted in ("", file.suggested_filename):
            name = file.suggested_filename
            with open(file.path(), "rb") as held:
                content = held.read()
            break
    else:
        if wanted not in beside:
            known = [file.suggested_filename for _, file in saved] + sorted(beside)
            raise LookupError(
                "no_such_file: each trial starts from a fresh page, so save the file "
                "earlier in these steps, or give its content; known now: "
                + short(", ".join(known) or "none")
            )
        name, content = os.path.basename(wanted), beside[wanted][1]
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"name": name, "mimeType": kind, "buffer": content}


def use_set(
    locator: Any, value: Any, files: Callable[[Any], dict[str, Any]] | None = None
) -> str | None:
    """Give a field its value as a person does. Returns what the field shows
    when that is something else."""
    tag, kind, editable = locator.evaluate(DESCRIBE)
    if kind == "file" and files is not None:
        locator.set_input_files(files(value), timeout=2000)
    elif tag == "select":
        try:
            locator.select_option(label=str(value), timeout=2000)
        except Exception:  # noqa: BLE001 - not a label: try the option value
            locator.select_option(value=str(value), timeout=2000)
    elif kind in ("checkbox", "radio"):
        locator.set_checked(value if isinstance(value, bool) else True, timeout=2000)
    elif (tag == "textarea" or editable or tag == "input") and kind not in (
        "range",
        "color",
        "date",
        "time",
        "datetime-local",
        "month",
        "week",
    ):
        text = "" if value is None else str(value)
        typed = tag != "textarea" and not editable
        if typed and 0 < len(text) <= TYPED_CHARACTERS:
            # Filled in one go, a field that corrects itself at each key looked
            # right in every trial, and nobody could type a tempo of 90 in it.
            locator.focus(timeout=2000)
            locator.select_text(timeout=2000)
            locator.press_sequentially(text, timeout=5000)
        else:
            locator.fill(text, timeout=2000)
        # A person leaves the field: the page's change handlers run.
        locator.dispatch_event("change")
        if typed and (shown := locator.input_value(timeout=1000)) != text:
            return str(shown)
    else:
        locator.evaluate(SET_ANY, "" if value is None else value)
    return None


def unpack(
    manifest: object, received: bytes
) -> tuple[bytes, dict[str, tuple[str, bytes]]]:
    """The page, then the files beside it, sent one after the other."""
    sizes = [(str(name), int(size)) for name, size in manifest or []]  # type: ignore[attr-defined]
    at = len(received) - sum(size for _, size in sizes)
    document, files = received[:at], {}
    for name, size in sizes:
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if kind.startswith("text/") or kind.endswith(("javascript", "json")):
            kind += "; charset=utf-8"
        files[name] = (kind, received[at : at + size])
        at += size
    return document, files


def from_disk(
    browser: Any, document: bytes, beside: dict[str, tuple[str, bytes]], load_ms: int
) -> dict[str, Any]:
    """The page opened from its folder, as a double-click on the file does.

    Served from an address, a page may load what a browser refuses to a file
    (a module, a fetched data file): it worked in every trial and stayed empty
    at the person's. Returns what the browser reported and the number of
    controls the page shows.
    """
    reported: list[str] = []

    def note(text: object) -> None:
        line = short(text)
        if line not in reported and len(reported) < 5:
            reported.append(line)

    with tempfile.TemporaryDirectory() as folder:
        root = os.path.realpath(folder)
        for name, content in {"app.html": ("", document), **beside}.items():
            place = os.path.realpath(os.path.join(root, name))
            if not place.startswith(root + os.sep):
                continue
            os.makedirs(os.path.dirname(place), exist_ok=True)
            with open(place, "wb") as file:
                file.write(content[1])
        context = browser.new_context(viewport={"width": 1024, "height": 768})
        try:
            page = context.new_page()
            page.on("pageerror", note)
            page.on(
                "console",
                lambda line: note(line.text) if line.type == "error" else None,
            )
            page.on("dialog", lambda opened: opened.accept())
            page.goto("file://" + root + "/app.html", timeout=load_ms)
            page.wait_for_timeout(USE_SETTLE_MS)
            shown = page.evaluate(CONTROLS, CONTROL_LIMITS)
            return {
                "controls": len(shown["list"]),
                "errors": [line.replace(root, "") for line in reported],
            }
        finally:
            context.close()


def from_disk_finding(shown: int, served: int) -> str:
    """What the person meets, said so that it cannot pass for a success: the bare
    counts were read six times in one examination as a page that works."""
    less = (
        f"it shows {shown} kinds of controls instead of the {served} of these trials"
        if shown < served
        else "the browser refuses files it loads"
    )
    return (
        "DOUBLE-CLICKED BY THE PERSON, THE FILE DOES NOT GIVE THIS PAGE: " + less + ". "
        "The trials above were served from an address, which the person does not have."
    )


def seen(locator: Any) -> bool:
    try:
        return bool(locator.is_visible())
    except Exception:  # noqa: BLE001 - the element left the page
        return False


def looks_changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """The controls whose look a step changed (a cell lit, a button held in)."""
    changed = [
        f"{name}: {before[name]} -> {after[name]}"
        for name in after
        if name in before and before[name] != after[name]
    ]
    told = changed[:LOOKS_TOLD]
    if len(changed) > len(told):
        told.append(f"and {len(changed) - len(told)} more")
    return told


def gesture(page: Any, locator: Any, action: str, value: Any) -> None:
    """A press held for some milliseconds, or a finger that slides over the
    element through points given in percent of its width and height."""
    locator.scroll_into_view_if_needed(timeout=2000)
    box = locator.bounding_box()
    if not box:
        raise LookupError("target_not_visible")
    points = [(50.0, 50.0)]
    if action == "drag":
        points = [
            (float(across), float(down))
            for across, down in (
                point.split(",") for point in str(value or "20,50>80,50").split(">")
            )
        ]

    def at(point: tuple[float, float]) -> tuple[float, float]:
        across, down = (min(99.0, max(1.0, part)) / 100 for part in point)
        return box["x"] + box["width"] * across, box["y"] + box["height"] * down

    page.mouse.move(*at(points[0]))
    page.mouse.down()
    try:
        if action == "hold":
            page.wait_for_timeout(max(0, min(USE_WAIT_MS, int(float(value or 500)))))
        for point in points[1:]:
            page.mouse.move(*at(point), steps=8)
            page.wait_for_timeout(120)
    finally:
        page.mouse.up()


# What is shown of a file the page gave: its beginning, and its end, where totals are.
GIVEN_HEAD, GIVEN_TAIL = 1500, 1000


def given_text(content: bytes) -> str | None:
    """What a file the page gave says, its middle left out when it is long; None
    when it is not text."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if "\0" in text:
        return None
    left = len(text) - GIVEN_HEAD - GIVEN_TAIL
    if left <= 0:
        return text
    return (
        text[:GIVEN_HEAD]
        + f"\n[... {left} characters not shown ...]\n"
        + text[-GIVEN_TAIL:]
    )


def given_file(file: Any) -> dict[str, Any]:
    """The size of a file the page gave to the person and what it says, or why it
    has none: an export without the totals asked for had only a size."""
    try:
        with open(file.path(), "rb") as held:
            content = held.read()
        text = given_text(content)
        return {
            "size_bytes": len(content),
            **({} if text is None else {"text": text}),
        }
    except Exception as error:  # noqa: BLE001 - a download that failed is told
        return {"error": short(error)[:120]}


def use_main(settings: dict[str, Any], document: bytes) -> int:
    """Open the page, run the agent's steps, report the state after each."""
    from playwright.sync_api import ConsoleMessage, Error, Route, sync_playwright

    use = settings["use"]
    document, beside = unpack(settings.get("files"), document)
    origin = APP_URL.rsplit("/", 1)[0] + "/"
    read = [str(item) for item in use.get("read") or []]
    steps = [step for step in use.get("steps") or [] if isinstance(step, dict)]
    load_ms = int(settings.get("load_ms", 6000))
    budget = time.monotonic() + int(use.get("budget_ms", 20000)) / 1000
    headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
    errors: list[dict[str, Any]] = []
    console_lines: list[dict[str, Any]] = []
    blocked: list[str] = []
    dialogs: list[dict[str, Any]] = []
    saved: list[tuple[int, Any]] = []
    at: dict[str, Any] = {"step": 0, "answer": None}
    started = time.monotonic()

    def limits(final: bool) -> dict[str, Any]:
        return {
            "text": (USE_FINAL_TEXT if final else step_text_limit(use))
            if "text" in read
            else 0,
            "fields": USE_FIELDS,
            "storage": "storage" in read,
            "keys": USE_STORAGE_KEYS,
            "value": USE_STORAGE_VALUE,
        }

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--mute-audio",
                # The person's microphone and camera, simulated: a tone, a test
                # picture. Without them a recording could never be tried.
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                "--js-flags=--max-old-space-size=192",
            ],
        )
        emit({"stage": "launched"})
        context = browser.new_context(
            viewport={"width": 1024, "height": 768},
            permissions=["microphone", "camera"],
        )
        context.add_init_script(EAR)
        context.add_init_script(PRESSED)
        page = context.new_page()
        page.set_default_timeout(2000)

        def route(request_route: Route) -> None:
            url = request_route.request.url
            if url == APP_URL:
                request_route.fulfill(status=200, headers=headers, body=document)
                return
            if url.startswith(origin):
                # A file of the app itself, as it is in its folder.
                own = beside.get(unquote(urlsplit(url).path).lstrip("/"))
                if own is not None:
                    request_route.fulfill(
                        status=200,
                        headers={"Content-Type": own[0], "Cache-Control": "no-store"},
                        body=own[1],
                    )
                    return
            if len(blocked) < MAX_ITEMS:
                blocked.append(short(url)[:120])
            request_route.abort()

        def console(message: ConsoleMessage) -> None:
            if message.type in ("error", "warning") and len(console_lines) < 20:
                console_lines.append(
                    {
                        "step": at["step"],
                        "type": message.type,
                        "text": short(message.text),
                    }
                )

        def dialog(opened: Any) -> None:
            # A person answers an alert or a confirmation with OK, and types what a
            # question asks for. Who takes the steps answers with the value of the
            # click: answered with nothing, and not told, a question looked like a
            # part of the product that never ends.
            answer, asks = at["answer"], opened.type == "prompt"
            if answer is False:
                said = "cancelled"
            elif not asks:
                said = "answered OK"
            elif answer in (None, True):
                said = "left as it opened, with OK: give the click a value to answer"
            else:
                said = "answered " + short(str(answer))
            if len(dialogs) < MAX_ITEMS:
                dialogs.append(
                    {
                        "step": at["step"],
                        "type": opened.type,
                        "message": short(opened.message),
                        "answer": said,
                    }
                )
            if answer is False:
                opened.dismiss()
            elif asks:
                typed = opened.default_value if answer in (None, True) else str(answer)
                opened.accept(typed)
            else:
                opened.accept()

        page.route("**/*", route)
        page.on(
            "pageerror",
            lambda error: errors.append({"step": at["step"], "message": short(error)})
            if len(errors) < 20
            else None,
        )
        page.on("console", console)
        page.on(
            "download",
            lambda file: saved.append((at["step"], file))
            if len(saved) < MAX_ITEMS
            else None,
        )
        page.on("dialog", dialog)

        controls: dict[str, Any] = {"list": None, "looks": {}}

        drawing = {"last": b""}

        def drawn() -> str:
            """Whether the page looks otherwise than after the step before:
            "changed", "moves" when it does by itself, or nothing. A curve, a
            game or a wave drawn on a canvas changes no text and no field."""

            def shot() -> bytes:
                seen_now = page.evaluate(DRAWING)
                digest = hashlib.sha256(str(seen_now["places"]).encode())
                for box in seen_now["boxes"]:
                    digest.update(page.screenshot(clip=box, timeout=2000))
                return digest.digest()

            before, now = drawing["last"], shot()
            drawing["last"] = now
            if not before or now == before:
                return ""
            page.wait_for_timeout(60)
            drawing["last"] = shot()
            return "changed" if drawing["last"] == now else "moves"

        def observe(final: bool = False) -> dict[str, Any]:
            try:
                state = dict(page.evaluate(OBSERVE, limits(final)))
                if "text" in read and not final:
                    now = page.evaluate(CONTROLS, CONTROL_LIMITS)
                    changed = looks_changed(controls["looks"], now["looks"])
                    if changed:
                        state["looks_changed"] = changed
                    # Told once, then when the page shows others.
                    if now["list"] != controls["list"]:
                        state["controls"] = now["list"]
                    controls.update(now)
                if not final and use.get("step_text"):
                    with suppress(Error):
                        if how := drawn():
                            state["drawn"] = how
                peak = None if final else page.evaluate(HEARD)
                if isinstance(peak, (int, float)):
                    state["sound"] = {"peak": peak}
                    if peak > 1:
                        state["sound"]["distorted"] = True
                return state
            except Error as error:
                return {"error": short(error)}

        loaded = True
        try:
            page.goto(APP_URL, wait_until="load", timeout=load_ms)
            page.wait_for_timeout(USE_SETTLE_MS)
        except Error as error:
            loaded = False
            errors.append({"step": 0, "message": "not_loaded: " + short(error)})
        emit({"stage": "loaded"})
        first = observe()
        reports: list[dict[str, Any]] = [
            {"step": 0, "action": "open", "ok": loaded, "state": first}
        ]
        # Only what differs is told: an error the trial shows too is there.
        disk: dict[str, Any] = {}
        if loaded and beside:
            with suppress(Error, OSError):
                disk = from_disk(browser, document, beside, load_ms)
                known = {item["message"] for item in errors}
                known |= {line["text"] for line in console_lines}
                disk["errors"] = [e for e in disk["errors"] if e not in known]
        for number, step in enumerate(steps, 1):
            at["step"] = number
            action = str(step.get("action") or "")
            target = str(step.get("target") or "")
            value = step.get("value")
            times = max(1, min(USE_TIMES, int(step.get("times") or 1)))
            at["answer"] = value if action == "click" else None
            entry: dict[str, Any] = {"step": number, "action": action}
            if target:
                entry["target"] = target[:200]
            if not loaded or time.monotonic() > budget:
                entry.update(ok=False, error=NOT_RUN)
                reports.append(entry)
                continue
            before = len(errors)
            locator = None
            try:
                if action == "reload":
                    page.reload(wait_until="load", timeout=load_ms)
                elif action == "wait":
                    if target:
                        page.get_by_text(target).first.wait_for(
                            state="visible", timeout=USE_WAIT_MS
                        )
                    else:
                        page.wait_for_timeout(
                            max(0, min(USE_WAIT_MS, int(float(value or 500))))
                        )
                else:
                    if target:
                        locator, how = use_locator(page, target, action)
                        if locator is None:
                            raise LookupError("target_not_found")
                        entry["found_by"] = how
                        # Told before it is used: a place among others says
                        # nothing of which one it is, and it may not stay.
                        with suppress(Error):
                            said = locator.evaluate(LABELLED, timeout=1000)
                            if said and said != target:
                                entry["named"] = said
                        with suppress(Error):
                            if action != "key" and seen(locator):
                                if not locator.evaluate(ON_SCREEN, timeout=1000):
                                    entry["off_screen"] = True
                    if action == "click":
                        if locator is None:
                            raise LookupError("click_needs_a_target")
                        for done in range(times):
                            if time.monotonic() > budget:
                                raise LookupError(f"stopped_after_{done}_times")
                            locator.click(timeout=2000)
                    elif action == "set":
                        if locator is None:
                            raise LookupError("set_needs_a_target")
                        shown = use_set(
                            locator,
                            value,
                            functools.partial(
                                chosen_file,
                                beside=beside,
                                saved=saved,
                                text=step.get("content"),
                            ),
                        )
                        if shown is not None:
                            entry["field_shows"] = shown[:200]
                    elif action in {"hold", "drag"}:
                        if locator is None:
                            raise LookupError(action + "_needs_a_target")
                        gesture(page, locator, action, value)
                    elif action == "key":
                        if locator is not None:
                            locator.focus(timeout=2000)
                        for _ in range(times):
                            page.keyboard.press(str(value or "Enter"))
                    else:
                        raise LookupError("unknown_action")
                page.wait_for_timeout(USE_SETTLE_MS)
                entry["ok"] = True
            except LookupError as error:
                entry.update(ok=False, error=str(error))
            except (Error, ValueError) as error:
                entry.update(ok=False, error=short(error))
                if locator is not None and not seen(locator):
                    entry["error"] = HIDDEN
            entry["state"] = observe()
            if len(errors) > before:
                entry["page_errors"] = [item["message"] for item in errors[before:]]
            reports.append(entry)
        final = observe(final=True)
        picture = ""
        if "picture" in read:
            with suppress(Error):
                picture = base64.b64encode(
                    page.screenshot(type="jpeg", quality=70)
                ).decode()
        downloads = [
            {"step": step, "name": short(file.suggested_filename), **given_file(file)}
            for step, file in saved
        ]
        browser.close()
    result: dict[str, Any] = {
        "loaded": loaded,
        "steps": reports,
        "final": final,
        "page_errors": errors,
        "blocked_requests": blocked,
        "dialogs": dialogs,
        "downloads": downloads,
        "ms": int((time.monotonic() - started) * 1000),
    }
    if disk.get("errors"):
        served = len((reports[0].get("state") or {}).get("controls") or [])
        result["opened_by_double_click"] = dict(
            disk, served=served, finding=from_disk_finding(disk["controls"], served)
        )
    if "console" in read:
        result["console"] = console_lines
    if picture:
        result["picture"] = picture
    emit({"result": result})
    return 0


def main() -> int:
    settings: dict[str, Any] = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    document = sys.stdin.buffer.read()
    if isinstance(settings.get("use"), dict):
        return use_main(settings, document)
    headers = {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": str(settings.get("csp", "")),
        "Permissions-Policy": str(settings.get("permissions", "")),
        "Cache-Control": "no-store",
    }
    load_ms = int(settings.get("load_ms", 6000))
    settle_ms = int(settings.get("settle_ms", 800))
    clicks = int(settings.get("clicks", 3))
    # Timers run forward on the page's clock (a countdown, a turn timer, a
    # sound at the end of a question): what happens after a while with nobody
    # touching the page is checked too, in little real time.
    later_ms = int(settings.get("later_ms", 0))
    later_budget_ms = int(settings.get("later_budget_ms", 2500))
    from playwright.sync_api import ConsoleMessage, Error, Route, sync_playwright

    errors: list[dict[str, str]] = []
    blocked: list[str] = []
    refused: list[str] = []
    phase = {"name": "load"}
    started = time.monotonic()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--mute-audio",
                "--js-flags=--max-old-space-size=192",
            ],
        )
        emit({"stage": "launched"})

        def console(message: ConsoleMessage) -> None:
            text = short(message.text)
            if message.type == "error" and text.startswith("Refused"):
                refused.append(text)

        def route(request_route: Route) -> None:
            url = request_route.request.url
            if url == APP_URL:
                request_route.fulfill(status=200, headers=headers, body=document)
                return
            blocked.append(short(url)[:120])
            request_route.abort()

        def open_page() -> Any:
            opened = browser.new_page(viewport={"width": 480, "height": 720})
            opened.set_default_timeout(2000)
            opened.add_init_script(INIT_SCRIPT)
            if later_ms > 0:
                opened.clock.install()
            opened.on(
                "pageerror",
                lambda error: errors.append(
                    {"phase": phase["name"], "message": short(error)}
                ),
            )
            opened.on("console", console)
            opened.on("dialog", lambda dialog: dialog.dismiss())
            opened.route("**/*", route)
            return opened

        page = open_page()
        loaded = True
        try:
            page.goto(APP_URL, wait_until="load", timeout=load_ms)
        except Error as error:
            loaded = False
            errors.append({"phase": "load", "message": "not_loaded: " + short(error)})
        emit({"stage": "loaded"})
        page.wait_for_timeout(settle_ms)
        state: dict[str, Any] = page.evaluate(INSPECT) if loaded else {}
        images: list[dict[str, str]] = []

        def note_images() -> None:
            for image in page.evaluate(IMAGES):
                if isinstance(image, dict) and image not in images:
                    images.append(image)

        def run_later(step: int, target: Any = None) -> None:
            try:
                (target or page).clock.run_for(step)
            except Error as error:
                # A timer callback that throws surfaces here, not as a
                # pageerror: the fake clock calls it from evaluate().
                first = str(error).split("\n", 1)[0]
                message = first.removeprefix("Clock.run_for: ")
                entry = {"phase": "later", "message": short(message)}
                if entry not in errors and len(errors) < MAX_ITEMS:
                    errors.append(entry)

        if loaded:
            note_images()
        palette: list[str] = []
        if loaded and settings.get("palette"):
            try:
                palette = [str(colour) for colour in page.evaluate(PALETTE)][:6]
            except Error:
                palette = []

        def fresh_assertion(spec: dict[str, Any], reach_ms: int) -> dict[str, Any]:
            """An interaction on a page of its own, as the person opens it:
            what an earlier check started (a sequencer playing) cannot make
            a later one pass, and playing the app forward to reach an element
            leaves the page the render check reports on untouched."""
            extra = open_page()
            try:
                extra.goto(APP_URL, wait_until="load", timeout=load_ms)
                extra.wait_for_timeout(min(settle_ms, 300))
                return run_assertion(
                    extra,
                    spec,
                    later_ms > 0,
                    lambda step: run_later(step, extra),
                    reach_ms,
                )
            except Error as error:
                return {
                    "id": str(spec.get("id") or "")[:16],
                    "found": False,
                    "visible": False,
                    "matched_id": "",
                    "met": [],
                    "error": short(error)[:80],
                }
            finally:
                try:
                    extra.close()
                except Error:
                    pass

        checks: list[dict[str, Any]] = []
        specs = settings.get("assertions") or []
        if loaded and isinstance(specs, list):
            phase["name"] = "click"
            ends = time.monotonic() + int(settings.get("assert_budget_ms", 6000)) / 1000
            for spec in specs[:MAX_ASSERTIONS]:
                if not isinstance(spec, dict) or time.monotonic() > ends:
                    # Not run: the ledger checks it another way (expectations.py).
                    continue
                before = len(errors)
                acts = any(name != "present" for name in spec.get("expect") or [])
                left_ms = int((ends - time.monotonic()) * 1000)
                entry = (
                    fresh_assertion(spec, left_ms)
                    if acts
                    else run_assertion(page, spec, later_ms > 0, run_later)
                )
                if not acts and not entry.get("visible") and "error" not in entry:
                    # Not shown as the page opens: played forward on a page
                    # of its own.
                    entry = fresh_assertion(spec, left_ms)
                checks.append(entry)
                for entry in errors[before:]:
                    entry.setdefault("control", " ".join(spec.get("words") or [])[:40])
            phase["name"] = "load"
        waited = 0
        if loaded and later_ms > 0:
            phase["name"] = "later"
            spent = time.monotonic()
            while (
                waited < later_ms
                and (time.monotonic() - spent) * 1000 < later_budget_ms
            ):
                step = min(1000, later_ms - waited)
                run_later(step)
                waited += step
            note_images()
        clicked: list[str] = []
        if loaded and clicks > 0:
            phase["name"] = "click"
            for handle in page.query_selector_all(BUTTONS)[: clicks * 3]:
                if len(clicked) >= clicks:
                    break
                try:
                    if not handle.is_visible() or not handle.is_enabled():
                        continue
                    label = short(handle.inner_text() or handle.get_attribute("value"))
                    before = len(errors)
                    handle.click(timeout=1000, no_wait_after=True)
                    page.wait_for_timeout(200)
                    clicked.append(label)
                    for entry in errors[before:]:
                        entry["control"] = label[:40]
                except Error:
                    continue
            if clicked:
                if later_ms > 0:
                    # What the presses scheduled (the next question) is shown.
                    run_later(2000)
                final = page.evaluate("() => (window.__atlasRender||{}).violations||[]")
                state["violations"] = final[:20]
                note_images()
        audio = list(page.evaluate(AUDIO)) if loaded else []
        browser.close()
    emit(
        {
            "result": {
                "loaded": loaded,
                "visible": bool(state.get("visible")),
                "buttons": int(state.get("buttons") or 0),
                "handlers": bool(state.get("handlers")),
                "errors": errors[:MAX_ITEMS],
                "violations": list(state.get("violations") or [])[:MAX_ITEMS],
                "refused": refused[:MAX_ITEMS],
                "blocked": blocked[:MAX_ITEMS],
                "clicked": clicked,
                "images": images[:MAX_ITEMS],
                "audio": audio,
                "assertions": checks,
                "palette": palette,
                "waited_ms": waited,
                "ms": int((time.monotonic() - started) * 1000),
            }
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
