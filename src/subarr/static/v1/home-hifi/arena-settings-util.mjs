// Which Tuning Lab reference groups to list for the connected subgen.
// stableTs is the `stable_ts` value from /api/integrations/health:
// true, false, or null when subarr cannot tell. Groups marked stableTsOnly
// are dropped only on a definite false.
export function settingGroupsFor(groups, stableTs) {
  if (stableTs !== false) return groups;
  return groups.filter((g) => !g.stableTsOnly);
}

export const ENGINE_NOTE_STABLE_TS =
  'Faster-Whisper VAD and Stable-TS vad are different systems. The Stable-TS controls apply only to subgen images before 2026.12.4 and are advanced and version-sensitive.';
export const ENGINE_NOTE_NO_STABLE_TS =
  'This subgen runs Faster-Whisper without Stable-TS, so the Stable-TS controls are not listed.';

export function engineNote(stableTs) {
  return stableTs === false ? ENGINE_NOTE_NO_STABLE_TS : ENGINE_NOTE_STABLE_TS;
}

// Normalise the health payload value: only real booleans count.
export function stableTsFromHealth(health) {
  const v = health && health.subgen ? health.subgen.stable_ts : undefined;
  return v === true || v === false ? v : null;
}
