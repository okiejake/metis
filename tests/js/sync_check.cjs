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

// Pure functions: the server sends title and icon; the script adds the check.
check('icon from server', s.iconFor({ state: 'failed', icon: 'x' }, false), 'x');
check('icon ok shown', s.iconFor({ state: 'ok', icon: 'refresh-cw' }, true), 'check');
check('icon ok settled', s.iconFor({ state: 'ok', icon: 'refresh-cw' }, false), 'refresh-cw');
check('check never hides an x', s.iconFor({ state: 'failed', icon: 'x' }, true), 'x');
check('spins', [s.spins({ state: 'running' }), s.spins({ state: 'ok' })], [true, false]);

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
      const reply = replies.shift();
      if (reply === 'fail') throw new Error('offline');
      return { ok: true, json: async () => reply };
    },
    render: (view) => { button.icon = view.icon; button.attrs['data-sync-state'] = view.state; button.spinning = view.spinning; button.title = view.title; },
    notify: () => events.push('metis:synced'),
  });

  replies.push({ result: 'started', state: 'running', icon: 'refresh-cw', title: 'not synced yet', added: 0 });
  driver.start(true);
  await flush();
  check('auto post', calls[0], { url: '/simplefin/sync', method: 'POST', auto: '1' });
  check('running spins', [button.icon, button.spinning, button.attrs['data-sync-state']], ['refresh-cw', true, 'running']);

  replies.push({ state: 'running', icon: 'refresh-cw', title: 'x', added: 0 });
  advance(3000);
  await flush();
  check('polls status after 3s', calls[1].url, '/simplefin/status');
  check('still spinning', button.spinning, true);

  replies.push({ state: 'ok', icon: 'refresh-cw', title: 'last sync', added: 2 });
  advance(3000);
  await flush();
  check('ok shows check', [button.icon, button.spinning], ['check', false]);
  check('added dispatches synced', events, ['metis:synced']);
  advance(1999);
  check('check holds under 2s', button.icon, 'check');
  advance(1);
  check('back to refresh after 2s', button.icon, 'refresh-cw');

  // A failure stays an x, and nothing is dispatched.
  replies.push({ result: 'started', state: 'running', icon: 'refresh-cw', title: 'x', added: 0 });
  driver.start(false);
  await flush();
  check('manual post has no auto', calls[calls.length - 1].auto, null);
  replies.push({ state: 'failed', icon: 'x', title: 'boom', added: 0 });
  advance(3000);
  await flush();
  check('failed shows x', button.icon, 'x');
  advance(60000);
  check('x persists', button.icon, 'x');
  check('failure does not dispatch', events.length, 1);

  // A later ok clears the x, and with nothing added nothing is dispatched.
  replies.push({ result: 'started', state: 'running', icon: 'refresh-cw', title: 'x', added: 0 });
  driver.start(false);
  await flush();
  replies.push({ state: 'ok', icon: 'refresh-cw', title: 'last sync', added: 0 });
  advance(3000);
  await flush();
  check('ok after failure shows check', button.icon, 'check');
  check('no added, no event', events.length, 1);

  // A fresh result with an ok state is not a run: no check.
  replies.push({ result: 'fresh', state: 'ok', icon: 'refresh-cw', title: 'last sync', added: 0 });
  advance(2000);
  driver.start(true);
  await flush();
  check('fresh shows no check', button.icon, 'refresh-cw');

  // Polling stops once a run is over.
  const run = { result: 'started', state: 'running', icon: 'refresh-cw', title: 't', added: 0 };
  for (const end of [
    { state: 'ok', icon: 'refresh-cw', title: 't', added: 0 },
    { state: 'failed', icon: 'x', title: 't', added: 0 },
    { state: 'revoked', icon: 'x', title: 't', added: 0 },
  ]) {
    advance(60000);
    replies.push(run);
    driver.start(false);
    await flush();
    replies.push(end);
    advance(3000);
    await flush();
    const count = calls.length;
    advance(60000);
    await flush();
    check(`polling stops after ${end.state}`, calls.length, count);
    check(`${end.state} icon`, button.icon, end.state === 'ok' ? 'refresh-cw' : 'x');
  }

  // One or two failed polls keep the spinner; a later ok resumes normally.
  advance(60000);
  replies.push(run);
  driver.start(false);
  await flush();
  replies.push('fail', 'fail', { state: 'ok', icon: 'refresh-cw', title: 'last sync', added: 0 });
  for (let i = 0; i < 2; i += 1) {
    advance(3000);
    await flush();
    check(`spinner kept after ${i + 1} failed poll(s)`, [button.icon, button.spinning], ['refresh-cw', true]);
  }
  advance(3000);
  await flush();
  check('ok after failed polls shows check', [button.icon, button.spinning], ['check', false]);
  advance(2000);

  // Three failed polls in a row show the x.
  replies.push(run);
  driver.start(false);
  await flush();
  replies.push('fail', 'fail', 'fail');
  for (let i = 0; i < 3; i += 1) {
    advance(3000);
    await flush();
  }
  check('three failed polls show x', [button.icon, button.spinning], ['x', false]);
  const settled = calls.length;
  advance(60000);
  await flush();
  check('no polling after the x', calls.length, settled);

  if (failures) process.exit(1);
  console.log('sync.js: all checks passed');
})();
