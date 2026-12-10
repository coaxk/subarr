// @vitest-environment jsdom
// Renders the real ArenaPage with the vendored React and a stubbed fetch, and
// reads the DOM text, so the stable_ts wiring is tested and not only the helpers.
import { describe, it, expect, beforeAll, afterEach } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

let ArenaPage;
let healthReply;
let healthCalls = 0;

function loadVendoredReact() {
  for (const name of ['react.production.min.js', 'react-dom.production.min.js']) {
    const url = path.resolve(process.cwd(), 'src/subarr/static/v1/vendor', name);
    (0, eval)(fs.readFileSync(url, 'utf8'));
  }
}
const json = (v) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(v) });
beforeAll(async () => {
  loadVendoredReact();
  const f = (url) => {
    const u = String(url);
    if (u.startsWith('/api/integrations/health')) { healthCalls += 1; return healthReply(); }
    if (u.startsWith('/api/arena/runs')) return json({ runs: [] });
    if (u.startsWith('/api/arena/by-language')) return json({ languages: [] });
    if (u.startsWith('/api/arena/leaderboard')) return json({ leaderboard: [] });
    if (u.startsWith('/api/arena/audio-issues')) return json({ issues: [] });
    return json({});
  };
  globalThis.fetch = f; window.fetch = f;
  ({ ArenaPage } = await import('../arena.jsx'));
});
// Poll for the rendered state. A fixed sleep failed on a loaded machine.
async function until(cond, ms = 4000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (cond()) return;
    await new Promise((r) => setTimeout(r, 20));
  }
  throw new Error('timed out waiting for the page to render');
}
const roots = [];
afterEach(() => { for (const r of roots.splice(0)) r.unmount(); document.body.innerHTML = ''; });

async function render(reply, ready = (c) => c.textContent.includes(GROUP)) {
  healthReply = reply;
  healthCalls = 0;
  const c = document.createElement('div');
  document.body.appendChild(c);
  const root = ReactDOM.createRoot(c);
  roots.push(root);
  root.render(React.createElement(ArenaPage));
  await until(() => healthCalls > 0 && ready(c));
  await new Promise((r) => setTimeout(r, 50));
  return c.textContent;
}
const GROUP = 'Advanced Stable-TS engine controls';
const OLD_NOTE = 'The Stable-TS controls apply only to subgen images before 2026.12.4 and are advanced and version-sensitive.';
const NEW_NOTE = 'This subgen runs Faster-Whisper without Stable-TS, so the Stable-TS controls are not listed.';

describe('Tuning Lab reference follows the subgen stable_ts capability', () => {
  it('stable_ts false hides the group and switches the note', async () => {
    const t = await render(() => json({ integrations: [], subgen: { reachable: true, asr_arena: true, stable_ts: false } }), (c) => c.textContent.includes(NEW_NOTE));
    expect(t).toContain('Search & decoding');
    expect(t).not.toContain(GROUP);
    expect(t).not.toContain('Stable-TS regroup DSL/bool');
    expect(t).toContain(NEW_NOTE);
    expect(t).not.toContain(OLD_NOTE);
    expect(t).toContain('VAD threshold 0.35 / min speech 250 ms');
  });
  it('stable_ts true lists the group with the old-image note', async () => {
    const t = await render(() => json({ integrations: [], subgen: { reachable: true, asr_arena: true, stable_ts: true } }));
    expect(t).toContain(GROUP + ' (subgen images before 2026.12.4)');
    expect(t).toContain(OLD_NOTE);
    expect(t).not.toContain(NEW_NOTE);
  });
  it('stable_ts null (unknown) lists the group', async () => {
    const t = await render(() => json({ integrations: [], subgen: { reachable: false, stable_ts: null } }));
    expect(t).toContain(GROUP);
    expect(t).toContain(OLD_NOTE);
  });
  it('key absent (older backend) lists the group', async () => {
    const t = await render(() => json({ integrations: [], subgen: { reachable: true, asr_arena: true } }));
    expect(t).toContain(GROUP);
  });
  it('health request rejects: lists the group', async () => {
    const t = await render(() => Promise.reject(new Error('down')));
    expect(t).toContain(GROUP);
    expect(t).toContain(OLD_NOTE);
  });
  it('health answers non-JSON (login page): lists the group', async () => {
    const t = await render(() => Promise.resolve({ ok: true, status: 200, json: () => Promise.reject(new SyntaxError('bad json')) }));
    expect(t).toContain(GROUP);
  });
});
