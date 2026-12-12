// @vitest-environment jsdom
//
// States covered:
//   no model_load key / idle  -> page unchanged: no banner, no wait line, the
//                                queued dot keeps today's title
//   loading                   -> status banner plus a wait line on processing
//                                and queued rows
//   downloading               -> banner plus the download wait line
//   failed                    -> alert banner with the error and a Settings
//                                link, and no wait line
//   failed with HTML in error -> escaped text, no injected element
import { describe, it, expect, beforeAll, beforeEach, afterEach } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

let QueuePage;
let calls;
let payload;

function loadVendoredReact() {
  for (const name of ['react.production.min.js', 'react-dom.production.min.js']) {
    const url = path.resolve(process.cwd(), 'src/subarr/static/v1/vendor', name);
    (0, eval)(fs.readFileSync(url, 'utf8'));
  }
}

beforeAll(async () => {
  loadVendoredReact();
  ({ QueuePage } = await import('../queue.jsx'));
});

const basePayload = () => ({
  processing: [], queued: [], idle: false, history: [], history_counts: {},
});

const reply = (status, body = {}) => ({
  ok: status < 400, status, json: async () => body, text: async () => JSON.stringify(body),
});

beforeEach(() => {
  calls = [];
  payload = basePayload();
  const stub = async (url, opts = {}) => {
    const u = String(url);
    calls.push({ url: u, method: (opts.method || 'GET').toUpperCase() });
    if (u === '/api/queue') return reply(200, payload);
    if (u.startsWith('/api/queue/pending')) return reply(200, { jobs: [], counts: {} });
    return reply(200, {});
  };
  globalThis.fetch = stub; window.fetch = stub;
  window.alert = () => {};
  window.confirm = () => true;
});

const roots = [];
afterEach(() => {
  for (const r of roots.splice(0)) r.unmount();
  document.body.innerHTML = '';
});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function until(pred, { timeout = 4000, what = 'condition' } = {}) {
  const t0 = Date.now();
  for (;;) {
    const v = pred();
    if (v) return v;
    if (Date.now() - t0 > timeout) throw new Error(`timed out waiting for ${what}`);
    await sleep(10);
  }
}

async function renderQueue(waitFor) {
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);
  roots.push(root);
  root.render(React.createElement(QueuePage));
  await until(() => container.textContent.includes(waitFor), { what: waitFor });
  return container;
}

const QUEUED = '/media/TV/A/a.mkv';
const PROCESSING = '/media/TV/A/b.mkv';

function rows(container) {
  return [...container.querySelectorAll('[data-testid="queue-row"]')];
}

describe('Queue model load banner (#692)', () => {
  it('renders exactly as today when model_load is absent', async () => {
    payload.queued = [{ path: QUEUED }];
    const container = await renderQueue(QUEUED);

    expect(container.querySelector('[data-testid="model-load-banner"]')).toBeNull();
    expect(container.querySelectorAll('[data-testid="queue-row-wait"]').length).toBe(0);
    const row = rows(container)[0];
    expect(row.getAttribute('data-queue-kind')).toBe('queued');
    expect(row.querySelector('[title="Queued — waiting for subgen to start"]')).not.toBeNull();
  });

  it('renders exactly as today when model_load is idle', async () => {
    payload.model_load = { state: 'idle', error: null };
    payload.queued = [{ path: QUEUED }];
    const container = await renderQueue(QUEUED);

    expect(container.querySelector('[data-testid="model-load-banner"]')).toBeNull();
    expect(container.querySelectorAll('[data-testid="queue-row-wait"]').length).toBe(0);
    expect(rows(container)[0].querySelector('[title="Queued — waiting for subgen to start"]')).not.toBeNull();
  });

  it('shows the loading banner and a wait line on both rows', async () => {
    payload.model_load = { state: 'loading', error: null };
    payload.processing = [{ path: PROCESSING, type: 'transcribing', progress: { pct: 40 } }];
    payload.queued = [{ path: QUEUED }];
    const container = await renderQueue(QUEUED);

    const banner = container.querySelector('[data-testid="model-load-banner"]');
    expect(banner).not.toBeNull();
    expect(banner.getAttribute('data-state')).toBe('loading');
    expect(banner.getAttribute('role')).toBe('status');
    expect(banner.textContent).toContain('Subgen is loading the model');

    const all = rows(container);
    expect(all.length).toBe(2);
    for (const row of all) {
      const wait = row.querySelector('[data-testid="queue-row-wait"]');
      expect(wait).not.toBeNull();
      expect(wait.textContent).toBe('waiting for subgen to load the model');
      expect(row.querySelector('[title="waiting for subgen to load the model"]')).not.toBeNull();
    }
  });

  it('shows the downloading banner and the download wait line', async () => {
    payload.model_load = { state: 'downloading', error: null };
    payload.queued = [{ path: QUEUED }];
    const container = await renderQueue(QUEUED);

    const banner = container.querySelector('[data-testid="model-load-banner"]');
    expect(banner).not.toBeNull();
    expect(banner.getAttribute('data-state')).toBe('downloading');
    expect(banner.textContent).toContain('several minutes');

    const wait = rows(container)[0].querySelector('[data-testid="queue-row-wait"]');
    expect(wait).not.toBeNull();
    expect(wait.textContent).toBe('waiting for subgen to download the model');
  });

  it('shows the failed banner with the error, a settings link, and no wait line', async () => {
    payload.model_load = { state: 'failed', error: 'CUDA out of memory' };
    payload.queued = [{ path: QUEUED }];
    const container = await renderQueue(QUEUED);

    const banner = container.querySelector('[data-testid="model-load-banner"]');
    expect(banner).not.toBeNull();
    expect(banner.getAttribute('data-state')).toBe('failed');
    expect(banner.getAttribute('role')).toBe('alert');
    expect(banner.textContent).toContain('Subgen could not load the model');
    expect(banner.textContent).toContain('CUDA out of memory');

    const link = banner.querySelector('a');
    expect(link).not.toBeNull();
    expect(link.getAttribute('href').endsWith('/settings#subgen')).toBe(true);

    expect(rows(container)[0].querySelector('[data-testid="queue-row-wait"]')).toBeNull();
  });

  it('escapes HTML in the failed error text', async () => {
    const error = '<img src=x onerror=alert(1)>';
    payload.model_load = { state: 'failed', error };
    payload.queued = [{ path: QUEUED }];
    const container = await renderQueue(QUEUED);

    const banner = container.querySelector('[data-testid="model-load-banner"]');
    expect(banner).not.toBeNull();
    expect(banner.querySelector('img')).toBeNull();
    expect(banner.textContent).toContain(error);
  });
});
