// @vitest-environment jsdom
// Renders the real CoveragePage with the vendored React and a stubbed fetch, and
// reads the DOM, so the via Bazarr wiring is tested and not only the helpers.
import { describe, it, expect, beforeAll, afterEach } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

let CoveragePage;
let coverageReply;
let coverageUrls = [];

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
    if (u === '/api/coverage' || u.startsWith('/api/coverage?')) {
      coverageUrls.push(u);
      return json(coverageReply(u));
    }
    return json({});
  };
  globalThis.fetch = f; window.fetch = f;
  ({ CoveragePage } = await import('../coverage.jsx'));
});

const roots = [];
afterEach(() => {
  for (const r of roots.splice(0)) r.unmount();
  document.body.innerHTML = '';
  localStorage.clear();
  coverageUrls = [];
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

async function render(reply) {
  coverageReply = reply;
  const c = document.createElement('div');
  document.body.appendChild(c);
  const root = ReactDOM.createRoot(c);
  roots.push(root);
  root.render(React.createElement(CoveragePage));
  await until(() => coverageUrls.length > 0 && c.textContent.includes('(200'));
  return c;
}

const gap = {
  media_type: 'movie', title: 'Movie B (2002)', canonical_path: 'Movies/Movie B (2002)',
  file_canonical_path: 'Movies/Movie B (2002)/Movie B (2002).mkv',
  verification_state: 'verified', monitored: true, score: 300,
  bazarr: { radarr_id: 8, episode_id: null, missing_subtitles: [] },
};
const marked = {
  media_type: 'movie', title: 'Movie A (2001)', canonical_path: 'Movies/Movie A (2001)',
  file_canonical_path: 'Movies/Movie A (2001)/Movie A (2001).mkv',
  verification_state: 'verified', monitored: true, score: -4700,
  via_bazarr: true, sidecar_no_lang: ['Movie A (2001).srt'],
  bazarr: { radarr_id: 7, episode_id: null, missing_subtitles: [] },
};
const hebrew = {
  media_type: 'movie', title: 'Movie C (2003)', canonical_path: 'Movies/Movie C (2003)',
  file_canonical_path: 'Movies/Movie C (2003)/Movie C (2003).mkv',
  verification_state: 'verified', monitored: true, score: -4700,
  sidecar_no_lang: ['Movie C (2003).srt'], sidecar_bazarr_lang: { code2: 'he', name: 'Hebrew' },
  bazarr: { radarr_id: 9, episode_id: null, missing_subtitles: [] },
};

function body(items, viaTotal) {
  const verified = items.length;
  const totals = { items: verified, verification: { verified, unprobed: 0, probe_failed: 0, unsupported: 0 } };
  if (viaTotal !== undefined) totals.via_bazarr = viaTotal;
  return { generated_at: 1, cached: true, cache_age_s: 1, items, totals, sources: {}, settle_minutes: 0 };
}
// What the backend does: marked rows are left out unless hide_via_bazarr=false.
const backend = (u) => (u.includes('hide_via_bazarr=false') ? body([gap, marked], 1) : body([gap], 1));

describe('Coverage page and rows Bazarr vouches for', () => {
  it('default: asks without the parameter, hides the row, says how many are hidden', async () => {
    const c = await render(backend);
    expect(coverageUrls[0]).toBe('/api/coverage');
    const t = c.textContent;
    expect(t).toContain('Movie B (2002)');
    expect(t).not.toContain('Movie A (2001)');
    expect(t).toContain('via Bazarr: 1 hidden');
    expect(t).toContain('1 via Bazarr hidden');
  });

  it('clicking the chip stores the choice, refetches with hide_via_bazarr=false and lists the row', async () => {
    const c = await render(backend);
    const chip = [...c.querySelectorAll('span')].find(
      (s) => s.getAttribute('title') && s.textContent === 'via Bazarr: 1 hidden',
    );
    expect(chip).toBeTruthy();
    chip.click();
    await until(() => c.textContent.includes('Movie A (2001)') && c.textContent.includes('via Bazarr: 1 shown'));
    expect(localStorage.getItem('subarr.show_via_bazarr')).toBe('1');
    expect(coverageUrls[coverageUrls.length - 1]).toContain('hide_via_bazarr=false');
    const t = c.textContent;
    expect(t).toContain('Movie A (2001)');
    expect(t).toContain('via Bazarr: 1 shown');
    expect(t).toContain('1 via Bazarr shown');
    const rowChip = [...c.querySelectorAll('span.mono')].find((s) => s.textContent === 'via Bazarr');
    expect(rowChip).toBeTruthy();
    expect(rowChip.getAttribute('title')).toContain('Bazarr records the plain .srt beside this movie as English');
  });

  it('a stored choice is used on the first request', async () => {
    localStorage.setItem('subarr.show_via_bazarr', '1');
    const c = await render(backend);
    expect(coverageUrls[0]).toContain('hide_via_bazarr=false');
    expect(c.textContent).toContain('via Bazarr: 1 shown');
  });

  it('no marked rows: no chip and no tile text', async () => {
    const c = await render(() => body([gap], 0));
    expect(c.textContent).toContain('Movie B (2002)');
    expect(c.textContent).not.toContain('via Bazarr');
  });

  it('an older backend without totals.via_bazarr: no chip and no tile text', async () => {
    const c = await render(() => body([gap], undefined));
    expect(c.textContent).toContain('Movie B (2002)');
    expect(c.textContent).not.toContain('via Bazarr');
  });

  it('a plain .srt Bazarr records as Hebrew keeps its chip and names the language in the tooltip', async () => {
    const c = await render(() => body([hebrew], 0));
    const rowChip = [...c.querySelectorAll('span.mono')].find((s) => s.textContent === 'srt no-lang');
    expect(rowChip).toBeTruthy();
    expect(rowChip.getAttribute('title')).toContain('Bazarr records it as Hebrew, not English');
  });
});
