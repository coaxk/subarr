/**
 * #684: Coverage shows a via Bazarr chip and a show or hide toggle for
 * those rows. The helpers live in a pure module; normalizeRow is exercised
 * through coverage.jsx because deriveReason is not exported. The component
 * wiring is asserted against the source text because the components are
 * not exported.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, it, expect, vi, afterEach } from 'vitest';
import {
  SHOW_VIA_BAZARR_KEY,
  viaBazarrCount,
  showViaBazarr,
  setShowViaBazarr,
  viaBazarrSub,
  viaBazarrChipLabel,
  reasonTip,
} from '../coverage-via-bazarr.mjs';
import { normalizeRow } from '../coverage.jsx';

const here = path.dirname(fileURLToPath(import.meta.url));
const coverageSource = fs.readFileSync(path.join(here, '..', 'coverage.jsx'), 'utf8');

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('viaBazarrCount (#684)', () => {
  it('reads the count when it is a non-negative integer', () => {
    expect(viaBazarrCount({ totals: { via_bazarr: 3 } })).toBe(3);
  });

  it('reads 0', () => {
    expect(viaBazarrCount({ totals: { via_bazarr: 0 } })).toBe(0);
  });

  it('reads 0 when totals is missing', () => {
    expect(viaBazarrCount({})).toBe(0);
  });

  it('reads 0 for null data', () => {
    expect(viaBazarrCount(null)).toBe(0);
  });

  it('reads 0 for a negative count', () => {
    expect(viaBazarrCount({ totals: { via_bazarr: -1 } })).toBe(0);
  });

  it('reads 0 for a numeric string', () => {
    expect(viaBazarrCount({ totals: { via_bazarr: '3' } })).toBe(0);
  });

  it('reads 0 for a fractional count', () => {
    expect(viaBazarrCount({ totals: { via_bazarr: 2.5 } })).toBe(0);
  });
});

describe('viaBazarrSub (#684)', () => {
  it('returns the base sub unchanged when the count is 0', () => {
    expect(viaBazarrSub('rows in the table below', 0, false)).toBe('rows in the table below');
  });

  it('appends the hidden count', () => {
    expect(viaBazarrSub('rows in the table below', 2, false))
      .toBe('rows in the table below · 2 via Bazarr hidden');
  });

  it('appends the shown count', () => {
    expect(viaBazarrSub('rows in the table below', 2, true))
      .toBe('rows in the table below · 2 via Bazarr shown');
  });
});

describe('viaBazarrChipLabel (#684)', () => {
  it('labels a hidden chip', () => {
    expect(viaBazarrChipLabel(4, false)).toBe('via Bazarr: 4 hidden');
  });

  it('labels a shown chip', () => {
    expect(viaBazarrChipLabel(4, true)).toBe('via Bazarr: 4 shown');
  });
});

describe('showViaBazarr / setShowViaBazarr (#684)', () => {
  function memoryStorage() {
    const store = new Map();
    return {
      store,
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => { store.set(k, String(v)); },
      removeItem: (k) => { store.delete(k); },
    };
  }

  it('a stored 1 reads as on', () => {
    vi.stubGlobal('localStorage', memoryStorage());
    setShowViaBazarr(true);
    expect(showViaBazarr()).toBe(true);
    expect(localStorage.store.get(SHOW_VIA_BAZARR_KEY)).toBe('1');
  });

  it('setting off removes the stored preference', () => {
    vi.stubGlobal('localStorage', memoryStorage());
    setShowViaBazarr(true);
    setShowViaBazarr(false);
    expect(showViaBazarr()).toBe(false);
    expect(localStorage.store.has(SHOW_VIA_BAZARR_KEY)).toBe(false);
  });

  it('a throwing localStorage reads off and setting it does not throw', () => {
    vi.stubGlobal('localStorage', {
      getItem() { throw new Error('denied'); },
      setItem() { throw new Error('denied'); },
      removeItem() { throw new Error('denied'); },
    });
    expect(showViaBazarr()).toBe(false);
    expect(() => setShowViaBazarr(true)).not.toThrow();
    expect(() => setShowViaBazarr(false)).not.toThrow();
  });
});

describe('reasonTip (#684)', () => {
  const prefix = 'A .srt file sits next to the video with no language code in its filename. Bazarr records it as ';
  const suffix = ', not English, so the movie still needs an English subtitle.';

  it('names the language when Bazarr sent a name', () => {
    const row = { reason: 'sidecar-no-lang', sidecar_bazarr_lang: { code2: 'he', name: 'Hebrew' } };
    expect(reasonTip(row)).toBe(prefix + 'Hebrew' + suffix);
  });

  it('falls back to code2 when only code2 is present', () => {
    const row = { reason: 'sidecar-no-lang', sidecar_bazarr_lang: { code2: 'he' } };
    expect(reasonTip(row)).toBe(prefix + 'he' + suffix);
  });

  it('returns undefined when the language is null', () => {
    expect(reasonTip({ reason: 'sidecar-no-lang', sidecar_bazarr_lang: null })).toBeUndefined();
  });

  it('returns undefined for another reason even with a language', () => {
    expect(reasonTip({ reason: 'no-track', sidecar_bazarr_lang: { code2: 'he', name: 'Hebrew' } }))
      .toBeUndefined();
  });

  it('returns undefined when name and code2 are empty strings', () => {
    expect(reasonTip({ reason: 'sidecar-no-lang', sidecar_bazarr_lang: { code2: '', name: '' } }))
      .toBeUndefined();
  });
});

describe('normalizeRow via Bazarr marking (#684)', () => {
  const base = {
    media_type: 'movie',
    title: 'Movie A (2001)',
    canonical_path: 'Movies/Movie A (2001)',
    verification_state: 'verified',
    monitored: true,
  };

  it('a via_bazarr item with a plain sidecar reads via-bazarr and is marked', () => {
    const row = normalizeRow({ ...base, via_bazarr: true, sidecar_no_lang: ['Movie A (2001).srt'] }, 0, 0);
    expect(row.reason).toBe('via-bazarr');
    expect(row.via_bazarr).toBe(true);
  });

  it('an unmonitored via_bazarr item reads unmonitored', () => {
    const row = normalizeRow({ ...base, monitored: false, via_bazarr: true }, 0, 0);
    expect(row.reason).toBe('unmonitored');
  });

  it('the string "true" is not marked', () => {
    const row = normalizeRow({ ...base, via_bazarr: 'true' }, 0, 0);
    expect(row.reason).toBe('no-track');
    expect(row.via_bazarr).toBe(false);
  });

  it('carries sidecar_bazarr_lang', () => {
    const lang = { code2: 'he', name: 'Hebrew' };
    const row = normalizeRow({ ...base, sidecar_no_lang: ['Movie A (2001).srt'], sidecar_bazarr_lang: lang }, 0, 0);
    expect(row.sidecar_bazarr_lang).toEqual(lang);
  });
});

describe('coverage.jsx via Bazarr wiring (#684)', () => {
  it('asks the API for marked rows when the preference is on', () => {
    expect(coverageSource).toContain("params.set('hide_via_bazarr', 'false')");
  });

  it('renders the toggle chip from the filter bar', () => {
    expect(coverageSource).toContain('<ViaBazarrChip count={viaBazarr} />');
  });

  it('wraps the open-gaps tile sub with viaBazarrSub', () => {
    expect(coverageSource).toContain('viaBazarrSub(');
  });

  it('passes the row-specific reason tip to ReasonChip', () => {
    expect(coverageSource).toContain('tip={reasonTip(r)}');
  });
});

describe('storage that refuses the write', () => {
  it('keeps the choice for this page so the chip, the tile and the request agree', async () => {
    vi.resetModules();
    vi.stubGlobal('localStorage', {
      getItem: () => null,
      setItem: () => { throw new Error('quota'); },
      removeItem: () => { throw new Error('quota'); },
    });
    const m = await import('../coverage-via-bazarr.mjs');
    expect(m.showViaBazarr()).toBe(false);
    m.setShowViaBazarr(true);
    expect(m.showViaBazarr()).toBe(true);
    m.setShowViaBazarr(false);
    expect(m.showViaBazarr()).toBe(false);
    vi.unstubAllGlobals();
    vi.resetModules();
  });
});
