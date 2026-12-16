// States covered:
//   absent / non-object payload / non-object model_load / non-string state /
//   idle / unknown state  -> modelLoadStatus returns null
//   loading               -> info status object
//   downloading           -> info status object
//   failed                -> error status, with error text trimmed, capped at
//                            300 chars, or "subgen gave no reason.", and with
//                            unknown extra keys tolerated
//   modelLoadWaitText     -> loading text, downloading text, null otherwise
import { describe, it, expect } from 'vitest';
import {
  MODEL_LOAD_ERROR_MAX,
  modelLoadStatus,
  modelLoadWaitText,
} from '../subgen-model-load.mjs';

describe('modelLoadStatus (#692)', () => {
  it.each([
    ['undefined payload', undefined],
    ['null payload', null],
    ['key absent', {}],
    ['model_load null', { model_load: null }],
    ['model_load string', { model_load: 'loading' }],
    ['model_load array', { model_load: [] }],
    ['model_load empty object', { model_load: {} }],
    ['state not a string', { model_load: { state: 5 } }],
    ['state idle', { model_load: { state: 'idle', error: null } }],
    ['state warming', { model_load: { state: 'warming' } }],
    ['state empty string', { model_load: { state: '' } }],
    ['state uppercase', { model_load: { state: 'LOADING' } }],
  ])('returns null for %s', (_label, payload) => {
    expect(modelLoadStatus(payload)).toBeNull();
  });

  it('maps loading to an info status', () => {
    expect(modelLoadStatus({ model_load: { state: 'loading', error: null } })).toEqual({
      state: 'loading',
      tone: 'info',
      title: 'Subgen is loading the model',
      body: 'Jobs start when the load finishes.',
    });
  });

  it('maps downloading to an info status', () => {
    expect(modelLoadStatus({ model_load: { state: 'downloading', error: null } })).toEqual({
      state: 'downloading',
      tone: 'info',
      title: 'Subgen is downloading the model',
      body: 'First run of this model: the download can take several minutes. Jobs start when it finishes.',
    });
  });

  it('maps failed to an error status with the error text', () => {
    const s = modelLoadStatus({ model_load: { state: 'failed', error: 'CUDA out of memory' } });
    expect(s.body).toBe('CUDA out of memory');
    expect(s.tone).toBe('error');
    expect(s.state).toBe('failed');
    expect(s.title).toBe('Subgen could not load the model');
  });

  it('trims the error text', () => {
    expect(modelLoadStatus({ model_load: { state: 'failed', error: '  boom  ' } }).body).toBe('boom');
  });

  it('caps the error text at MODEL_LOAD_ERROR_MAX characters', () => {
    const body = modelLoadStatus({ model_load: { state: 'failed', error: 'x'.repeat(1000) } }).body;
    expect(MODEL_LOAD_ERROR_MAX).toBe(300);
    expect(body.length).toBe(300);
  });

  it('falls back when the error text is missing or unusable', () => {
    for (const error of [null, '', '   ', 42, undefined]) {
      const load = { state: 'failed' };
      if (error !== undefined) load.error = error;
      expect(modelLoadStatus({ model_load: load }).body).toBe('subgen gave no reason.');
    }
  });

  it('tolerates extra keys on model_load', () => {
    const s = modelLoadStatus({ model_load: { state: 'failed', error: 'e', since: 1 } });
    expect(s.body).toBe('e');
    expect(s.tone).toBe('error');
  });
});

describe('modelLoadWaitText (#692)', () => {
  it('returns the wait text for loading and downloading, null otherwise', () => {
    expect(modelLoadWaitText({ state: 'loading' })).toBe('waiting for subgen to load the model');
    expect(modelLoadWaitText({ state: 'downloading' })).toBe('waiting for subgen to download the model');
    expect(modelLoadWaitText({ state: 'failed' })).toBeNull();
    expect(modelLoadWaitText(null)).toBeNull();
    expect(modelLoadWaitText({ state: 'other' })).toBeNull();
  });
});
