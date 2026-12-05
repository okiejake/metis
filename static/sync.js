// The header's sync icon: starts an automatic simplefin sync when a page
// loads, spins while it runs, shows a check for two seconds when it finishes
// and an x (until a later sync works) when it fails. Click syncs again. The
// last sync time is the hover text. Without script the button is an ordinary
// form post. When a run adds transactions, `metis:synced` is dispatched so
// partial.js refreshes the page's sections.
(function () {
  'use strict';

  const POLL_MS = 3000;
  const CHECK_MS = 2000;

  function stamp(iso) {
    return String(iso).replace('T', ' ').slice(0, 16);
  }

  function hoverText(status) {
    let text = status.last_success_at ? `last sync ${stamp(status.last_success_at)}` : 'not synced yet';
    if ((status.state === 'failed' || status.state === 'revoked') && status.last_error) {
      text += ` · ${status.last_error}`;
    }
    if (status.next_manual_at) {
      text += ` · sync again at ${String(status.next_manual_at).slice(11, 16)}`;
    }
    return text;
  }

  function iconFor(state, showingCheck) {
    if (state === 'failed' || state === 'revoked') return 'x';
    if (state === 'ok' && showingCheck) return 'check';
    return 'refresh-cw';
  }

  function spins(state) {
    return state === 'running';
  }

  function createDriver(options) {
    const { button, postUrl, statusUrl, render, notify } = options;
    const doFetch = options.fetch;
    let status = { state: button.getAttribute('data-sync-state') || 'ok' };
    let ran = false;
    let showingCheck = false;
    let poll = null;
    let checkTimer = null;

    function draw() {
      render({
        state: status.state,
        icon: iconFor(status.state, showingCheck),
        spinning: spins(status.state),
        title: hoverText(status),
      });
    }

    function settle(next) {
      status = next;
      if (status.state === 'running') {
        ran = true;
        showingCheck = false;
        clearTimeout(poll);
        poll = setTimeout(check, POLL_MS);
      } else if (ran) {
        ran = false;
        if (status.state === 'ok') {
          showingCheck = true;
          clearTimeout(checkTimer);
          checkTimer = setTimeout(() => { showingCheck = false; draw(); }, CHECK_MS);
          if (status.added > 0) notify();
        }
      }
      draw();
    }

    function lost() {
      settle({ state: 'failed', last_success_at: status.last_success_at, last_error: "couldn't reach metis. try again." });
    }

    function check() {
      return doFetch(statusUrl, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then((response) => { if (!response.ok) throw new Error('status'); return response.json(); })
        .then(settle, lost);
    }

    function start(auto) {
      if (status.state === 'running') return Promise.resolve();
      const body = new FormData();
      if (auto) body.set('auto', '1');
      return doFetch(postUrl, { method: 'POST', body, credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then((response) => { if (!response.ok) throw new Error('status'); return response.json(); })
        .then(settle, lost);
    }

    return { start, check, status: () => status };
  }

  const api = { hoverText, iconFor, spins, createDriver };
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (typeof document === 'undefined') {
    return;
  }

  function init() {
    const form = document.querySelector('[data-sync]');
    const button = document.getElementById('sync-button');
    if (!form || !button) return;

    function render(view) {
      button.setAttribute('data-sync-state', view.state);
      button.setAttribute('title', view.title);
      const icon = document.createElement('i');
      icon.setAttribute('data-lucide', view.icon);
      icon.className = view.spinning ? 'menu-icon is-spinning' : 'menu-icon';
      icon.setAttribute('aria-hidden', 'true');
      button.replaceChildren(icon);
      if (window.lucide && typeof window.lucide.createIcons === 'function') window.lucide.createIcons();
    }

    const driver = createDriver({
      button,
      postUrl: form.getAttribute('action'),
      statusUrl: form.dataset.statusUrl,
      fetch: window.fetch.bind(window),
      render,
      notify: () => document.dispatchEvent(new CustomEvent('metis:synced')),
    });

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      driver.start(false);
    });
    if (button.getAttribute('data-sync-state') === 'running') {
      driver.check();
    } else {
      driver.start(true);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
