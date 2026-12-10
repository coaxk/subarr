import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  settingGroupsFor,
  engineNote,
  stableTsFromHealth,
  ENGINE_NOTE_STABLE_TS,
  ENGINE_NOTE_NO_STABLE_TS,
} from '../arena-settings-util.mjs';
import { SETTING_GROUPS } from '../arena.jsx';

const here = path.dirname(fileURLToPath(import.meta.url));
const arenaSource = fs.readFileSync(path.join(here, '..', 'arena.jsx'), 'utf8');
const setupSource = fs.readFileSync(path.join(here, '..', 'subgen-setup.jsx'), 'utf8');

describe('arena settings util', () => {
  it('B1 settingGroupsFor(groups, true) returns the same array object', () => {
    const groups = [{ label: 'a' }, { label: 'b', stableTsOnly: true }];
    expect(settingGroupsFor(groups, true)).toBe(groups);
  });

  it('B2 settingGroupsFor with null or undefined returns the same array object', () => {
    const groups = [{ label: 'a' }, { label: 'b', stableTsOnly: true }];
    expect(settingGroupsFor(groups, null)).toBe(groups);
    expect(settingGroupsFor(groups, undefined)).toBe(groups);
  });

  it('B3 settingGroupsFor(groups, false) drops the flagged group only, leaving the input intact', () => {
    const groups = [
      { label: 'a' },
      { label: 'b', stableTsOnly: true },
      { label: 'c' },
    ];
    const result = settingGroupsFor(groups, false);
    expect(result).toHaveLength(2);
    expect(result[0]).toBe(groups[0]);
    expect(result[1]).toBe(groups[2]);
    expect(groups).toHaveLength(3);
  });

  it("B4 settingGroupsFor with 'false' or 0 returns the same array object", () => {
    const groups = [{ label: 'a' }, { label: 'b', stableTsOnly: true }];
    expect(settingGroupsFor(groups, 'false')).toBe(groups);
    expect(settingGroupsFor(groups, 0)).toBe(groups);
  });

  it('B5 settingGroupsFor([], false) returns []', () => {
    expect(settingGroupsFor([], false)).toEqual([]);
  });

  it('B6 engineNote picks the note for a definite false only', () => {
    expect(engineNote(false)).toBe(ENGINE_NOTE_NO_STABLE_TS);
    expect(engineNote(true)).toBe(ENGINE_NOTE_STABLE_TS);
    expect(engineNote(null)).toBe(ENGINE_NOTE_STABLE_TS);
    expect(engineNote(undefined)).toBe(ENGINE_NOTE_STABLE_TS);
  });

  it('B7 stableTsFromHealth accepts only real booleans and treats everything else as unknown', () => {
    expect(stableTsFromHealth({ subgen: { stable_ts: true } })).toBe(true);
    expect(stableTsFromHealth({ subgen: { stable_ts: false } })).toBe(false);
    expect(stableTsFromHealth({ subgen: {} })).toBe(null);
    expect(stableTsFromHealth({ subgen: { stable_ts: null } })).toBe(null);
    expect(stableTsFromHealth({ subgen: { stable_ts: 'false' } })).toBe(null);
    expect(stableTsFromHealth({})).toBe(null);
    expect(stableTsFromHealth(null)).toBe(null);
    expect(stableTsFromHealth(undefined)).toBe(null);
  });

  it('B8 the real SETTING_GROUPS has exactly one stableTsOnly group with the expected rows', () => {
    const flagged = SETTING_GROUPS.filter((g) => g.stableTsOnly === true);
    expect(flagged).toHaveLength(1);
    expect(flagged[0].label.startsWith('Advanced Stable-TS engine controls')).toBe(true);
    expect(flagged[0].rows.map((r) => r[0])).toEqual([
      'regroup',
      'suppress_silence / suppress_word_ts / use_word_position',
      'q_levels / k_size',
      'vad / vad_threshold',
      'min_word_dur / min_silence_dur / nonspeech_error',
      'only_voice_freq',
      'denoiser / denoiser_options',
      'check_sorted',
    ]);
  });

  it('B9 with a definite false the remaining groups carry no Stable-TS text except the vad_filter row', () => {
    const remaining = settingGroupsFor(SETTING_GROUPS, false);
    for (const group of remaining) {
      expect(group.label).not.toContain('Stable-TS');
      for (const [name, type, desc] of group.rows) {
        if (name === 'vad_filter') continue;
        expect(type).not.toContain('Stable-TS');
        expect(desc).not.toContain('Stable-TS');
      }
    }
  });

  it('B10 arena.jsx source wires the helper and the new baseline text', () => {
    expect(arenaSource).toContain('settingGroupsFor(SETTING_GROUPS, stableTs)');
    expect(arenaSource).toContain('<KnobReference stableTs={stableTs} />');
    expect(arenaSource).toContain('setStableTs(stableTsFromHealth(d))');
    expect(arenaSource).toContain('VAD threshold 0.35');
    expect(arenaSource).not.toContain('VAD threshold 0.5 /');
    expect(arenaSource).not.toContain('Stable-TS remains the current shipped path');
    expect(arenaSource).not.toContain('Current shipped subgen still uses Stable-TS');
  });

  it('B11 subgen-setup.jsx source no longer mentions regroup', () => {
    expect(setupSource).not.toContain('regroup');
  });
});
