// @vitest-environment jsdom
//
// #691: the setup wizard must offer the Whisper models the connected subgen
// actually publishes for a live switch, instead of the fixed five-name list.
//
// Covered states:
//  1. pickerModels: the 19 published names come back unchanged, in order.
//  2. pickerModels: entries are trimmed (' small ' -> 'small').
//  3. pickerModels: later duplicates are dropped ('tiny', 'tiny', 'base').
//  4. pickerModels: unusable entries are filtered out ('Systran/x',
//     'large v3', '', 5, null) and usable ones kept.
//  5. pickerModels: every non-published reply shape falls back to
//     FALLBACK_MODELS (undefined, null, 'x', 5, {}, null key, non-array,
//     empty array, array with no usable entry).
//  6. pickerModels: returns fresh arrays, not FALLBACK_MODELS and not the
//     input array.
//  7. Wizard, runtime_models absent: exactly the five fallback rows, in order.
//  8. Wizard, the 19-name list: 19 rows in that order (including the long
//     distil names), and large-v3 carries the recommended chip.
//  9. Wizard, published list missing the selected model: large-v3 comes
//     first as an extra selected row, then the published rows.
// 10. Wizard, clicking turbo: the next /plan POST carries model 'turbo'.
//
// React is vendored (static/v1/vendor), not an npm dependency.
import { describe, it, expect, beforeAll, beforeEach, afterEach } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

let SubgenSetupFlow;
let pickerModels;
let FALLBACK_MODELS;
let calls;
let detectBody;

const PUBLISHED = [
  'tiny.en', 'tiny', 'base.en', 'base', 'small.en', 'small',
  'medium.en', 'medium', 'large-v1', 'large-v2', 'large-v3', 'large',
  'distil-large-v2', 'distil-medium.en', 'distil-small.en', 'distil-large-v3',
  'distil-large-v3.5', 'large-v3-turbo', 'turbo',
];

function loadVendoredReact() {
  for (const name of ['react.production.min.js', 'react-dom.production.min.js']) {
    const url = path.resolve(process.cwd(), 'src/subarr/static/v1/vendor', name);
    (0, eval)(fs.readFileSync(url, 'utf8'));
  }
}

beforeAll(async () => {
  loadVendoredReact();
  ({ SubgenSetupFlow, pickerModels, FALLBACK_MODELS } = await import('../subgen-setup.jsx'));
});

function gpuDetect(runtime_models) {
  const reply = {
    tier: 'smi',
    gpu: { name: 'RTX 3060', vram_total_mb: 12288, compute_cap: 8.6 },
    recommended_model: 'large-v3',
    host_gpu_capable: true,
    subgen_current: null,
    passthrough_snippet: null,
    smi_command: 'x',
  };
  if (runtime_models !== undefined) reply.runtime_models = runtime_models;
  return reply;
}

beforeEach(() => {
  calls = [];
  detectBody = gpuDetect(undefined);
  const stub = (url, init) => {
    const u = String(url);
    calls.push({ url: u, init });
    if (u.includes('/api/subgen-setup/detect')) {
      return Promise.resolve({ ok: true, status: 200, json: async () => detectBody });
    }
    if (u.includes('/api/subgen-setup/plan')) {
      const body = init && init.body ? JSON.parse(init.body) : {};
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          model: body.model,
          device: 'cuda',
          compute_type: 'float16',
          compute_reason: 'r',
          fit: 'fits',
          mode: 'live_apply',
          upsell: null,
          env_additions: {},
        }),
      });
    }
    return Promise.resolve({ ok: false, status: 404, json: async () => ({ detail: 'not found' }) });
  };
  globalThis.fetch = stub;
  window.fetch = stub;
});

const roots = [];
afterEach(() => {
  for (const r of roots.splice(0)) r.unmount();
  document.body.innerHTML = '';
});

async function settle() {
  for (let i = 0; i < 12; i++) await new Promise((r) => setTimeout(r, 0));
}

async function until(pred, { timeout = 2000, every = 10, what = 'condition' } = {}) {
  const t0 = Date.now();
  for (;;) {
    const v = pred();
    if (v) return v;
    if (Date.now() - t0 > timeout) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, every));
  }
}

async function render() {
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);
  roots.push(root);
  root.render(React.createElement(SubgenSetupFlow, {}));
  await settle();
  return container;
}

function modelCard(c) {
  return [...c.querySelectorAll('section')].find((s) => {
    const label = s.querySelector('span.label');
    return label && label.textContent.trim() === 'Whisper model';
  });
}

function modelRows(c) {
  const card = modelCard(c);
  if (!card) return [];
  return [...card.querySelectorAll('div')].filter((d) => d.style.cursor === 'pointer');
}

function rowName(row) {
  const span = row.querySelector('span.mono');
  return span ? span.textContent.trim() : '';
}

function rowNames(c) {
  return modelRows(c).map(rowName);
}

function isSelected(row) {
  const span = row.querySelector('span.mono');
  return !!span && String(span.style.fontWeight) === '600';
}

async function click(el) {
  el.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  await settle();
}

describe('pickerModels (#691)', () => {
  it('keeps the 19 published names in order', () => {
    expect(pickerModels({ runtime_models: PUBLISHED })).toEqual(PUBLISHED);
  });

  it('trims entries', () => {
    expect(pickerModels({ runtime_models: [' small ', 'base'] })).toEqual(['small', 'base']);
  });

  it('drops later duplicates', () => {
    expect(pickerModels({ runtime_models: ['tiny', 'tiny', 'base'] })).toEqual(['tiny', 'base']);
  });

  it('filters out unusable entries', () => {
    expect(pickerModels({ runtime_models: ['Systran/x', 'large v3', '', 5, null, 'turbo'] }))
      .toEqual(['turbo']);
  });

  it.each([
    ['undefined', undefined],
    ['null', null],
    ['string', 'x'],
    ['number', 5],
    ['empty object', {}],
    ['null runtime_models', { runtime_models: null }],
    ['string runtime_models', { runtime_models: 'tiny' }],
    ['object runtime_models', { runtime_models: {} }],
    ['empty runtime_models', { runtime_models: [] }],
    ['no usable entries', { runtime_models: ['', ' ', 7] }],
  ])('falls back to FALLBACK_MODELS for %s', (_label, value) => {
    expect(pickerModels(value)).toEqual(FALLBACK_MODELS);
  });

  it('returns fresh arrays', () => {
    const input = ['tiny', 'base'];
    const fromPublished = pickerModels({ runtime_models: input });
    expect(fromPublished).not.toBe(FALLBACK_MODELS);
    expect(fromPublished).not.toBe(input);
    fromPublished.push('mutated');
    expect(FALLBACK_MODELS).toEqual(['tiny', 'base', 'small', 'medium', 'large-v3']);
    expect(input).toEqual(['tiny', 'base']);

    const fallback = pickerModels(null);
    expect(fallback).not.toBe(FALLBACK_MODELS);
    fallback.push('mutated');
    expect(FALLBACK_MODELS).toHaveLength(5);
  });
});

describe('SubgenSetupFlow model list (#691)', () => {
  it('runtime_models absent: exactly the five fallback rows, in order', async () => {
    detectBody = gpuDetect(undefined);
    const c = await render();
    expect(rowNames(c)).toEqual(['tiny', 'base', 'small', 'medium', 'large-v3']);
  });

  it('publishes 19 names: 19 rows in order with the recommended chip on large-v3', async () => {
    detectBody = gpuDetect(PUBLISHED);
    const c = await render();
    await until(() => modelRows(c).length === 19, { what: '19 model rows' });
    expect(rowNames(c)).toEqual(PUBLISHED);
    const large = modelRows(c).find((r) => rowName(r) === 'large-v3');
    expect(large.querySelector('.chip').textContent.trim()).toBe('recommended');
    expect(isSelected(large)).toBe(true);
    const turbo = modelRows(c).find((r) => rowName(r) === 'turbo');
    expect(turbo).toBeTruthy();
  });

  it('selected model missing from the published list: shown first and selected', async () => {
    detectBody = gpuDetect(['turbo', 'distil-large-v3']);
    const c = await render();
    await until(() => modelRows(c).length === 3, { what: '3 model rows' });
    expect(rowNames(c)).toEqual(['large-v3', 'turbo', 'distil-large-v3']);
    expect(isSelected(modelRows(c)[0])).toBe(true);
    expect(isSelected(modelRows(c)[1])).toBe(false);
  });

  it('clicking turbo plans with model turbo', async () => {
    detectBody = gpuDetect(PUBLISHED);
    const c = await render();
    const turbo = await until(
      () => modelRows(c).find((r) => rowName(r) === 'turbo'),
      { what: 'the turbo row' },
    );
    await click(turbo);
    const planCalls = calls.filter((x) => x.url.includes('/api/subgen-setup/plan') && x.init && x.init.method === 'POST');
    await until(() => planCalls.some((x) => JSON.parse(x.init.body).model === 'turbo'), { what: 'the turbo plan POST' });
    const last = planCalls[planCalls.length - 1];
    expect(JSON.parse(last.init.body).model).toBe('turbo');
  });
});
