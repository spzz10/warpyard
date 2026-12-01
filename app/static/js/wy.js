/* wy.js: Warpyard shared behaviours. Contract: design/DESIGN-SYSTEM.md, section 5.
 * Plain ES2018, strict mode, no dependencies, no build step, no globals besides `wy`:
 * window.wy = { init(root), toast(message, tone, opts) }. The product is dark only: no theme API, no toggle.
 * Hooks: [data-wy-copy], [data-wy-tabs] (+ data-wy-tabs-hash), [data-wy-menu], [data-wy-open] (an opener may carry
 * data-wy-name and data-wy-action to fill a shared confirm dialog's [data-wy-confirm-name] / [data-wy-confirm-label]
 * and its form action), [data-wy-close], [data-wy-confirm-name] with [data-wy-confirm-submit], [data-wy-toast],
 * [data-wy-poll], [data-wy-close-on-done], [data-wy-redirect-on-success], [data-wy-autosubmit] (htmx and forms without eval),
 * [data-wy-sidebar-toggle] (+ data-wy-sidebar-sheet, default wy-sidebar-sheet), [data-wy-scroll-cue].
 * The template sets data-wy-sprite="{{ asset('icons.svg') }}" on <html>; the fallback is /static/icons.svg.
 * State written for wy.css: html.wy-scroll-lock while a dialog is open; .is-open and .is-up on [data-wy-menu];
 * .wy-sidebar--rail on #wy-sidebar; the data-wy-ready, data-copied and data-more attributes.
 */
(function () {
  'use strict';
  if (window.wy) return;

  var doc = document;
  var html = doc.documentElement;
  var READY = 'data-wy-ready';
  var TOAST_ICON = { success: 'circle-check', danger: 'circle-alert', warning: 'triangle-alert', info: 'info' };
  var FOCUSABLE = 'a[href], button, input, select, textarea, summary, [tabindex]';
  var MENUITEM = '[role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"]';
  var wide = window.matchMedia ? window.matchMedia('(min-width: 1024px)') : null;
  var cues = [];

  // helpers
  function all(scope, selector) { return Array.prototype.slice.call(scope.querySelectorAll(selector)); }
  function sprite() { return html.getAttribute('data-wy-sprite') || '/static/icons.svg'; }
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; }); }
  function load(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function store(key, value) {
    try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch (e) { /* blocked */ }
  }
  function icon(el, name) { // point the first sprite <use> inside el at #name; returns the previous href
    var use = el.querySelector('use');
    if (!use) return '';
    var old = use.getAttribute('href') || '';
    use.setAttribute('href', (old.split('#')[0] || sprite()) + '#' + name);
    return old;
  }
  function each(scope, selector, name, fn) { // run fn once per matching element (scope itself included)
    var list = all(scope, selector);
    if (scope.matches && scope.matches(selector)) list.unshift(scope);
    list.forEach(function (el) {
      var done = el._wyReady || (el._wyReady = {});
      if (done[name]) return;
      done[name] = true;
      fn(el);
      el.setAttribute(READY, Object.keys(done).join(' '));
    });
  }
  function focusables(scope) {
    return all(scope, FOCUSABLE).filter(function (el) { return !el.disabled && el.tabIndex >= 0 && el.getClientRects().length > 0; });
  }
  function announce(text) { // #wy-live: one visually hidden polite live region, created on first use
    var live = doc.getElementById('wy-live');
    if (!live) {
      live = doc.createElement('div');
      live.id = 'wy-live';
      live.className = 'wy-visually-hidden';
      live.setAttribute('aria-live', 'polite');
      doc.body.appendChild(live);
    }
    live.textContent = '';
    setTimeout(function () { live.textContent = text; }, 50);
  }

  // copy: [data-wy-copy="#id"] copies that element's text, else the button's data-copy, else its own text
  function copySource(btn) {
    var ref = btn.getAttribute('data-wy-copy');
    if (ref) { var el = doc.querySelector(ref); return el ? el.textContent.trim() : null; }
    if (btn.hasAttribute('data-copy')) return btn.getAttribute('data-copy');
    return btn.textContent.trim();
  }
  function execCopy(text) { // fallback when the async Clipboard API is missing or denied
    var ta = doc.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.setAttribute('aria-hidden', 'true');
    ta.className = 'wy-visually-hidden';
    doc.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = doc.execCommand('copy'); } catch (e) { ok = false; }
    doc.body.removeChild(ta);
    return ok;
  }
  function copy(btn) {
    var text = copySource(btn);
    if (text === null) return;
    var done = function (ok) { if (ok) copied(btn); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(execCopy(text)); });
    } else done(execCopy(text));
  }
  function copied(btn) {
    clearTimeout(btn._wyTimer);
    if (!btn.hasAttribute('data-copied')) btn._wyIcon = icon(btn, 'circle-check');
    btn.setAttribute('data-copied', '');
    announce('Copied');
    btn._wyTimer = setTimeout(function () {
      var use = btn.querySelector('use');
      btn.removeAttribute('data-copied');
      if (use && btn._wyIcon) use.setAttribute('href', btn._wyIcon);
    }, 1500);
  }

  // tabs: [data-wy-tabs] root, [role=tab][data-tab] buttons, panels found by aria-controls or [role=tabpanel][data-tab]
  function tabsOf(root) { return all(root, '[role="tab"]'); }
  function tabByKey(root, key) {
    return tabsOf(root).filter(function (t) { return key && t.getAttribute('data-tab') === key; })[0] || null;
  }
  function panelOf(root, tab) {
    var id = tab.getAttribute('aria-controls'), scope = root.parentNode || doc;
    return (id && doc.getElementById(id)) || scope.querySelector('[role="tabpanel"][data-tab="' + tab.getAttribute('data-tab') + '"]');
  }
  function showTab(root, tab, focus, push) {
    tabsOf(root).forEach(function (t) {
      var on = t === tab, panel = panelOf(root, t);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.setAttribute('tabindex', on ? '0' : '-1');
      if (panel) panel.hidden = !on;
    });
    if (focus) tab.focus();
    var key = tab.getAttribute('data-tab');
    if (push && key && root.hasAttribute('data-wy-tabs-hash')) history.replaceState(null, '', '#' + key);
    root.dispatchEvent(new CustomEvent('wy:tabshow', { bubbles: true, detail: { tab: key } }));
  }
  function initTabs(root) {
    var tabs = tabsOf(root);
    if (!tabs.length) return;
    var fromHash = root.hasAttribute('data-wy-tabs-hash') ? tabByKey(root, location.hash.slice(1)) : null;
    var selected = tabs.filter(function (t) { return t.getAttribute('aria-selected') === 'true'; })[0];
    showTab(root, fromHash || selected || tabs[0], false, false);
  }
  function tabKey(e, tab) { // arrow keys wrap, like the tab strips this replaces; returns the tab to activate
    var tabs = tabsOf(tab.closest('[data-wy-tabs]')), i = tabs.indexOf(tab), n = tabs.length;
    if (e.key === 'ArrowRight') return tabs[(i + 1) % n];
    if (e.key === 'ArrowLeft') return tabs[(i - 1 + n) % n];
    if (e.key === 'Home') return tabs[0];
    if (e.key === 'End') return tabs[n - 1];
    return null;
  }

  // menu: [data-wy-menu] root with a trigger ([aria-haspopup]) and a [role=menu] list of [role=menuitem]
  function menuParts(root) {
    return { trigger: root.querySelector('[aria-haspopup]') || root.querySelector('button'), list: root.querySelector('[role="menu"]') };
  }
  function menuItems(list) { return all(list, MENUITEM).filter(function (i) { return !i.disabled; }); }
  function openMenu(root, at) { // at: index of the item to focus, -1 for the last
    var p = menuParts(root);
    if (!p.list || !p.trigger) return;
    closeMenus(root);
    p.list.hidden = false;
    root.classList.add('is-open');
    p.trigger.setAttribute('aria-expanded', 'true');
    var box = p.trigger.getBoundingClientRect(), h = p.list.offsetHeight;
    root.classList.toggle('is-up', box.bottom + h > window.innerHeight && box.top - h >= 0);
    var items = menuItems(p.list);
    if (items.length) items[at < 0 ? items.length - 1 : at].focus();
  }
  function closeMenu(root, refocus) {
    var p = menuParts(root);
    if (!p.list || p.list.hidden) return;
    p.list.hidden = true;
    root.classList.remove('is-open', 'is-up');
    if (p.trigger) p.trigger.setAttribute('aria-expanded', 'false');
    if (p.trigger && refocus) p.trigger.focus();
  }
  function closeMenus(except) {
    all(doc, '[data-wy-menu].is-open').forEach(function (m) { if (m !== except) closeMenu(m, false); });
  }
  function initMenu(root) { // the server renders menus closed; make the attributes agree
    var p = menuParts(root);
    if (p.list && !p.list.hidden) p.list.hidden = true;
    if (p.trigger && !p.trigger.hasAttribute('aria-expanded')) p.trigger.setAttribute('aria-expanded', 'false');
  }
  function menuKey(e, root, target) {
    var p = menuParts(root), onTrigger = p.trigger && p.trigger.contains(target);
    if (e.key === 'Escape') {
      if (p.list && !p.list.hidden) { e.preventDefault(); closeMenu(root, true); }
      return;
    }
    if (e.key === 'Tab') { closeMenu(root, false); return; } // focus then lands after the trigger, as in the APG pattern
    if (onTrigger) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); openMenu(root, e.key === 'ArrowDown' ? 0 : -1); }
      return;
    }
    if (!p.list) return;
    var items = menuItems(p.list), i = items.indexOf(target.closest(MENUITEM)), n = items.length, next = null;
    if (e.key === 'ArrowDown') next = items[(i + 1) % n];
    else if (e.key === 'ArrowUp') next = items[(i - 1 + n) % n];
    else if (e.key === 'Home') next = items[0];
    else if (e.key === 'End') next = items[n - 1];
    if (next) { e.preventDefault(); next.focus(); }
  }

  // dialog: native <dialog>; [data-wy-open="id"] opens it modally, [data-wy-close] closes the nearest one
  function openDialog(id, opener) {
    var d = id ? doc.getElementById(id) : null;
    if (!d || d.open) return;
    d._wyOpener = opener || doc.activeElement;
    var name = opener && opener.getAttribute ? opener.getAttribute('data-wy-name') : null, action = name && opener.getAttribute('data-wy-action');
    if (name) all(d, '[data-wy-confirm-name]').forEach(function (i) { i.setAttribute('data-wy-confirm-name', name); syncConfirm(i); });
    if (name) all(d, '[data-wy-confirm-label]').forEach(function (el) { el.textContent = name; });
    if (action && d.querySelector('form')) d.querySelector('form').setAttribute('action', action);
    if (typeof d.showModal === 'function') d.showModal(); else d.setAttribute('open', '');
    html.classList.add('wy-scroll-lock');
    var body = d.querySelector('.wy-dialog__body');
    var first = d.querySelector('[autofocus]') || (body && focusables(body)[0]) || focusables(d)[0] || d;
    if (first === d) d.setAttribute('tabindex', '-1');
    first.focus();
  }
  function initDialog(d) { // per element because "close" does not bubble
    d.addEventListener('close', function () {
      all(d, '[data-wy-confirm-name]').forEach(function (input) { input.value = ''; syncConfirm(input); });
      if (!doc.querySelector('dialog[open]')) html.classList.remove('wy-scroll-lock');
      var opener = d._wyOpener, menu = opener && opener.closest ? opener.closest('[data-wy-menu]') : null;
      d._wyOpener = null;
      if (menu && opener.getClientRects().length === 0) opener = menuParts(menu).trigger; // item hidden with its menu
      if (opener && doc.contains(opener) && opener.focus) opener.focus();
    });
  }
  function closeNearest(el) { // [data-wy-close]: a toast's dismiss button, else the nearest dialog
    var t = el.closest('.wy-toast'), d = el.closest('dialog');
    if (t) { if (t._wyDismiss) t._wyDismiss(); else t.parentNode.removeChild(t); }
    else if (d && d.open) d.close();
  }
  function syncConfirm(input) { // type-the-name confirm: the submit in the same dialog enables only on an exact match
    var scope = input.closest('dialog') || input.closest('form') || doc;
    var btn = scope.querySelector('[data-wy-confirm-submit]');
    if (btn) btn.disabled = input.value !== input.getAttribute('data-wy-confirm-name');
  }

  // toast: wy.toast(message, tone, { timeout }) appends into #wy-toasts; danger persists, hover and focus pause
  function svgIcon(name) {
    return '<svg class="wy-icon" width="16" height="16" aria-hidden="true"><use href="' + esc(sprite()) + '#' + name + '"></use></svg>';
  }
  function toastRegion() {
    var region = doc.getElementById('wy-toasts');
    if (!region) {
      region = doc.createElement('div');
      region.id = 'wy-toasts';
      region.className = 'wy-toasts';
      region.setAttribute('aria-live', 'polite');
      region.setAttribute('aria-atomic', 'false');
      doc.body.appendChild(region);
    }
    return region;
  }
  function toast(message, tone, opts) {
    tone = TOAST_ICON[tone] ? tone : 'info';
    opts = opts || {};
    var el = doc.createElement('div');
    el.className = 'wy-toast wy-toast--' + tone;
    el.setAttribute('role', 'status');
    el.innerHTML = svgIcon(TOAST_ICON[tone]) + '<span class="wy-toast__text"></span>' +
      '<button class="wy-toast__close" type="button" data-wy-close aria-label="Dismiss">' + svgIcon('x') + '</button>';
    el.querySelector('span').textContent = message;
    var left = opts.timeout !== undefined ? opts.timeout : (tone === 'danger' ? 0 : 6000), timer = null, since = 0;
    function dismiss() { clearTimeout(timer); if (el.parentNode) el.parentNode.removeChild(el); }
    function pause() { if (timer) { clearTimeout(timer); timer = null; left -= Date.now() - since; } }
    function resume() { if (left > 0 && !timer) { since = Date.now(); timer = setTimeout(dismiss, left); } }
    el.addEventListener('mouseenter', pause);
    el.addEventListener('focusin', pause);
    el.addEventListener('mouseleave', resume);
    el.addEventListener('focusout', resume);
    el._wyDismiss = dismiss;
    toastRegion().appendChild(el);
    resume();
    return el;
  }
  function flash(el) { // server-rendered <div data-wy-toast="tone" hidden>message</div> becomes a live toast
    var text = el.textContent.trim(), tone = el.getAttribute('data-wy-toast');
    if (el.parentNode) el.parentNode.removeChild(el);
    if (text) toast(text, tone);
  }


  // sidebar: at >= 1024 px the toggle collapses #wy-sidebar to a rail (remembered); below, it opens the sheet dialog
  function setRail(on) {
    var sidebar = doc.getElementById('wy-sidebar');
    if (sidebar) sidebar.classList.toggle('wy-sidebar--rail', on);
    all(doc, '[data-wy-sidebar-toggle][aria-expanded]').forEach(function (b) { b.setAttribute('aria-expanded', on ? 'false' : 'true'); });
  }
  function toggleSidebar(btn) {
    var sidebar = doc.getElementById('wy-sidebar');
    if (wide && wide.matches) {
      var on = !(sidebar && sidebar.classList.contains('wy-sidebar--rail'));
      setRail(on);
      store('wy-sidebar', on ? 'rail' : 'full');
    } else openDialog(btn.getAttribute('data-wy-sidebar-sheet') || 'wy-sidebar-sheet', btn);
  }
  function initSidebar() { if (wide && wide.matches && load('wy-sidebar') === 'rail') setRail(true); }

  // scroll cue: data-more while content is hidden past the right edge (wy.css turns it into a fade)
  function cue(el) {
    if (el.scrollWidth - el.clientWidth - el.scrollLeft > 4) el.setAttribute('data-more', ''); else el.removeAttribute('data-more');
  }
  function initCue(el) {
    cues.push(el);
    el.addEventListener('scroll', function () { cue(el); }, { passive: true });
    cue(el);
  }
  function recue() {
    cues = cues.filter(function (el) { return doc.contains(el); });
    cues.forEach(cue);
  }

  // init: idempotent per element; delegated listeners below cover content htmx swaps in later
  function init(scope) {
    scope = scope && scope.querySelectorAll ? scope : doc;
    each(scope, '[data-wy-tabs]', 'tabs', initTabs);
    each(scope, '[data-wy-menu]', 'menu', initMenu);
    each(scope, 'dialog', 'dialog', initDialog);
    each(scope, '[data-wy-confirm-name]', 'confirm', syncConfirm);
    each(scope, '[data-wy-toast]', 'flash', flash);
    each(scope, '#wy-sidebar', 'sidebar', initSidebar);
    each(scope, '[data-wy-scroll-cue]', 'cue', initCue);
  }

  doc.addEventListener('click', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var menu = t.closest('[data-wy-menu]');
    closeMenus(menu);
    if (menu) {
      var p = menuParts(menu);
      if (p.trigger && p.trigger.contains(t)) {
        if (p.list && p.list.hidden) openMenu(menu, 0); else closeMenu(menu, false);
        return;
      }
      if (t.closest('[role="menuitem"]')) closeMenu(menu, false); // activation closes; the item's own action proceeds
    }
    var tab = t.closest('[data-wy-tabs] [role="tab"]');
    if (tab) { showTab(tab.closest('[data-wy-tabs]'), tab, false, true); return; }
    var hit = t.closest('[data-wy-copy], [data-wy-open], [data-wy-close], [data-wy-sidebar-toggle]');
    if (!hit) return;
    if (hit.hasAttribute('data-wy-copy')) copy(hit);
    else if (hit.hasAttribute('data-wy-open')) { e.preventDefault(); openDialog(hit.getAttribute('data-wy-open'), hit); }
    else if (hit.hasAttribute('data-wy-close')) closeNearest(hit);
    else toggleSidebar(hit);
  });
  doc.addEventListener('keydown', function (e) {
    var t = e.target;
    if (!t || !t.closest || e.altKey || e.ctrlKey || e.metaKey) return;
    var menu = t.closest('[data-wy-menu]');
    if (menu) { menuKey(e, menu, t); return; }
    var tab = t.closest('[data-wy-tabs] [role="tab"]'), next = tab ? tabKey(e, tab) : null;
    if (next) { e.preventDefault(); showTab(tab.closest('[data-wy-tabs]'), next, true, true); }
  });
  doc.addEventListener('focusout', function (e) { // focus leaving an open menu (Tab, or a click elsewhere) closes it
    var menu = e.target && e.target.closest ? e.target.closest('[data-wy-menu].is-open') : null;
    if (menu && !(e.relatedTarget && menu.contains(e.relatedTarget))) closeMenu(menu, false);
  });
  doc.addEventListener('input', function (e) {
    if (e.target && e.target.matches && e.target.matches('[data-wy-confirm-name]')) syncConfirm(e.target);
  });
  window.addEventListener('hashchange', function () {
    all(doc, '[data-wy-tabs][data-wy-tabs-hash]').forEach(function (root) {
      var tab = tabByKey(root, location.hash.slice(1));
      if (tab && tab.getAttribute('aria-selected') !== 'true') showTab(root, tab, false, false);
    });
  });
  window.addEventListener('resize', recue);
  if (doc.fonts && doc.fonts.ready) doc.fonts.ready.then(recue);
  if (wide && wide.addEventListener) wide.addEventListener('change', function (e) { if (e.matches) setRail(load('wy-sidebar') === 'rail'); });
  doc.addEventListener('htmx:afterSettle', function (e) { init(e.target); });
  doc.addEventListener('htmx:load', function (e) { init(e.target); });

  // htmx without eval (the CSP forbids it): polls marked [data-wy-poll] skip while the tab is hidden,
  // [data-wy-close-on-done] closes its dialog after any response, [data-wy-redirect-on-success]
  // navigates only when the request succeeded, and a failed request shows the server's message.
  doc.addEventListener('htmx:beforeRequest', function (e) {
    var elt = e.detail && e.detail.elt;
    if (elt && elt.hasAttribute && elt.hasAttribute('data-wy-poll') && doc.visibilityState !== 'visible') e.preventDefault();
  });
  doc.addEventListener('htmx:afterRequest', function (e) {
    var elt = e.detail && e.detail.elt;
    if (!elt || !elt.closest) return;
    if (elt.hasAttribute('data-wy-close-on-done')) { var d = elt.closest('dialog'); if (d && d.open) d.close(); }
    var to = elt.getAttribute('data-wy-redirect-on-success');
    if (to && e.detail.successful) location.href = to;
  });
  doc.addEventListener('htmx:responseError', function (e) {
    var xhr = e.detail && e.detail.xhr, text = xhr && xhr.responseText ? xhr.responseText.trim() : '';
    if (!text || text.charAt(0) === '<' || text.length > 300) text = 'That didn\'t work. Reload the page and try again.';
    toast(text, 'danger');
  });
  doc.addEventListener('htmx:sendError', function () {
    toast('Couldn\'t reach Warpyard. Check your connection and try again.', 'danger');
  });
  // [data-wy-autosubmit]: a setting that saves as soon as it changes (its help text says so)
  doc.addEventListener('change', function (e) {
    var t = e.target;
    if (!t || !t.matches || !t.matches('[data-wy-autosubmit]') || !t.form) return;
    if (t.form.requestSubmit) t.form.requestSubmit(); else t.form.submit();
  });
  if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', function () { init(doc); }); else init(doc);

  window.wy = { init: init, toast: toast };
})();
