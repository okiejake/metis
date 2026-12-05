// The header's sync icon: starts an automatic simplefin sync when a page
// loads, spins while it runs, shows a check for two seconds when it finishes
// and an x (until a later sync works) when it fails. Click syncs again. The
// last sync time is the hover text. Without script the button is an ordinary
// form post. When a run adds transactions, `metis:synced` is dispatched so
// partial.js refreshes the page's sections.
(function () {
  'use strict';

  const POLL_MS = 3000;
  const MAX_FAILED_POLLS = 3;
  const CHECK_MS = 2000;

  // The server decides the hover text and the icon (status.title, status.icon);
  // this script only shows them, plus the check after a run it watched.
  function iconFor(status, showingCheck) {
    return status.state === 'ok' && showingCheck ? 'check' : status.icon || 'refresh-cw';
  }

  function spins(status) {
    return status.state === 'running';
  }

  function createDriver(options) {
    const { button, postUrl, statusUrl, render, notify } = options;
    const doFetch = options.fetch;
    let status = { state: button.getAttribute('data-sync-state') || 'ok', title: button.getAttribute('title') || '', icon: 'refresh-cw' };
    let ran = false;
    let showingCheck = false;
    let poll = null;
    let failedPolls = 0;
    let checkTimer = null;

    function draw() {
      render({
        state: status.state,
        icon: iconFor(status, showingCheck),
        spinning: spins(status),
        title: status.title,
      });
    }

    function settle(next) {
      failedPolls = 0;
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
      settle({ state: 'failed', icon: 'x', added: 0, title: "couldn't reach metis. try again." });
    }

    // One failed poll says nothing: keep the spinner and ask again.
    function pollLost() {
      failedPolls += 1;
      if (failedPolls >= MAX_FAILED_POLLS) { lost(); return; }
      clearTimeout(poll);
      poll = setTimeout(check, POLL_MS);
    }

    function check() {
      return doFetch(statusUrl, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then((response) => { if (!response.ok) throw new Error('status'); return response.json(); })
        .then(settle, pollLost);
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

  const api = { iconFor, spins, createDriver };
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
