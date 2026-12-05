// Checks static/sync.js: the pure state functions and the driver, with a fake
// fetch, fake timers and a fake button. Run by tests/test_simplefin_header.py.
const s = require('../../static/sync.js');
let failures = 0;
function check(label, actual, expected) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    failures += 1;
    console.error(`FAIL ${label}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
}

// Pure functions.
check('title never synced', s.hoverText({ state: 'none', last_success_at: null }), 'not synced yet');
check('title ok', s.hoverText({ state: 'ok', last_success_at: '2026-12-01T09:30:00' }), 'last sync 2026-12-01 09:30');
check('title failed', s.hoverText({ state: 'failed', last_success_at: '2026-12-01T09:30:00', last_error: 'boom' }),
  'last sync 2026-12-01 09:30 · boom');
check('title waiting', s.hoverText({ state: 'ok', last_success_at: '2026-12-01T09:30:00', next_manual_at: '2026-12-01T09:45:10' }),
  'last sync 2026-12-01 09:30 · sync again at 09:45');
check('icon running', s.iconFor('running', false), 'refresh-cw');
check('icon ok shown', s.iconFor('ok', true), 'check');
check('icon ok settled', s.iconFor('ok', false), 'refresh-cw');
check('icon failed', s.iconFor('failed', false), 'x');
check('icon revoked', s.iconFor('revoked', false), 'x');
check('spins', [s.spins('running'), s.spins('ok')], [true, false]);

// Driver.
const timers = [];
let now = 0;
global.setTimeout = (fn, ms) => { const t = { fn, at: now + ms, live: true }; timers.push(t); return t; };
global.clearTimeout = (t) => { if (t) t.live = false; };
function advance(ms) {
  now += ms;
  timers.filter((t) => t.live && t.at <= now).forEach((t) => { t.live = false; t.fn(); });
}
const flush = () => new Promise((resolve) => setImmediate(resolve));

function fakeButton() {
  const attrs = {};
  const classes = new Set();
  return {
    attrs, classes, icon: null,
    setAttribute: (k, v) => { attrs[k] = v; },
    getAttribute: (k) => attrs[k],
    classList: { toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)), contains: (c) => classes.has(c) },
  };
}

(async () => {
  const replies = [];
  const calls = [];
  const events = [];
  const button = fakeButton();
  const driver = s.createDriver({
    button,
    postUrl: '/simplefin/sync',
    statusUrl: '/simplefin/status',
    fetch: async (url, opts) => {
      calls.push({ url, method: (opts && opts.method) || 'GET', auto: opts && opts.body ? opts.body.get('auto') : null });
      return { ok: true, json: async () => replies.shift() };
    },
    render: (view) => { button.icon = view.icon; button.attrs['data-sync-state'] = view.state; button.spinning = view.spinning; button.title = view.title; },
    notify: () => events.push('metis:synced'),
  });

  replies.push({ result: 'started', state: 'running', last_success_at: null, added: 0 });
  driver.start(true);
  await flush();
  check('auto post', calls[0], { url: '/simplefin/sync', method: 'POST', auto: '1' });
  check('running spins', [button.icon, button.spinning, button.attrs['data-sync-state']], ['refresh-cw', true, 'running']);

  replies.push({ state: 'running', added: 0 });
  advance(3000);
  await flush();
  check('polls status after 3s', calls[1].url, '/simplefin/status');
  check('still spinning', button.spinning, true);

  replies.push({ state: 'ok', last_success_at: '2026-12-01T09:30:00', added: 2 });
  advance(3000);
  await flush();
  check('ok shows check', [button.icon, button.spinning], ['check', false]);
  check('added dispatches synced', events, ['metis:synced']);
  advance(1999);
  check('check holds under 2s', button.icon, 'check');
  advance(1);
  check('back to refresh after 2s', button.icon, 'refresh-cw');

  // A failure stays an x, and nothing is dispatched.
  replies.push({ result: 'started', state: 'running', added: 0 });
  driver.start(false);
  await flush();
  check('manual post has no auto', calls[calls.length - 1].auto, null);
  replies.push({ state: 'failed', last_error: 'boom', last_success_at: null, added: 0 });
  advance(3000);
  await flush();
  check('failed shows x', button.icon, 'x');
  advance(60000);
  check('x persists', button.icon, 'x');
  check('failure does not dispatch', events.length, 1);

  // A later ok clears the x, and with nothing added nothing is dispatched.
  replies.push({ result: 'started', state: 'running', added: 0 });
  driver.start(false);
  await flush();
  replies.push({ state: 'ok', last_success_at: '2026-12-02T09:30:00', added: 0 });
  advance(3000);
  await flush();
  check('ok after failure shows check', button.icon, 'check');
  check('no added, no event', events.length, 1);

  // A fresh result with an ok state is not a run: no check.
  replies.push({ result: 'fresh', state: 'ok', last_success_at: '2026-12-02T09:30:00', added: 0 });
  advance(2000);
  driver.start(true);
  await flush();
  check('fresh shows no check', button.icon, 'refresh-cw');

  if (failures) process.exit(1);
  console.log('sync.js: all checks passed');
})();
