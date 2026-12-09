export const SHOW_VIA_BAZARR_KEY = 'subarr.show_via_bazarr';

export function viaBazarrCount(data) {
  const n = data && data.totals ? data.totals.via_bazarr : undefined;
  return Number.isInteger(n) && n >= 0 ? n : 0;
}

// Set only when storage refused the write, so the toggle still works for this page.
let memoryChoice = null;

export function showViaBazarr() {
  if (memoryChoice !== null) return memoryChoice;
  try {
    return localStorage.getItem(SHOW_VIA_BAZARR_KEY) === '1';
  } catch {
    return false;
  }
}

export function setShowViaBazarr(on) {
  try {
    if (on) localStorage.setItem(SHOW_VIA_BAZARR_KEY, '1');
    else localStorage.removeItem(SHOW_VIA_BAZARR_KEY);
    memoryChoice = null;
  } catch {
    memoryChoice = !!on;
  }
}

export function viaBazarrSub(baseSub, count, shown) {
  return count > 0 ? `${baseSub} · ${count} via Bazarr ${shown ? 'shown' : 'hidden'}` : baseSub;
}

export function viaBazarrChipLabel(count, shown) {
  return shown ? `via Bazarr: ${count} shown` : `via Bazarr: ${count} hidden`;
}

export function reasonTip(row) {
  const lang = row.sidecar_bazarr_lang;
  if (row.reason === 'sidecar-no-lang' && lang && typeof lang === 'object') {
    const name = typeof lang.name === 'string' ? lang.name : '';
    const code2 = typeof lang.code2 === 'string' ? lang.code2 : '';
    if (name || code2) {
      return `A .srt file sits next to the video with no language code in its filename. Bazarr records it as ${name || code2}, not English, so the movie still needs an English subtitle.`;
    }
  }
  return undefined;
}

export const VIA_BAZARR_TIP =
  'Bazarr records the plain .srt beside this movie as English (same folder, same file size), so subarr takes its word and never queues the movie on its own. If that is wrong, rename the file with its real language code, or queue the row by hand.';
