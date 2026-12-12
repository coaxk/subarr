// #692: surface a slow or failed subgen model load on the Queue page. While a
// model loads (a first-run download can take minutes) subgen accepts jobs but
// does not start them; without this the queue just looks stuck.

export const MODEL_LOAD_ERROR_MAX = 300;

function isPlainObject(v) {
  if (typeof v !== 'object' || v === null || Array.isArray(v)) return false;
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null;
}

export function modelLoadStatus(queueData) {
  if (!isPlainObject(queueData)) return null;
  const load = queueData.model_load;
  if (!isPlainObject(load)) return null;
  const state = load.state;
  if (typeof state !== 'string' || state === 'idle') return null;
  if (state === 'loading') {
    return {
      state: 'loading',
      tone: 'info',
      title: 'Subgen is loading the model',
      body: 'Jobs start when the load finishes.',
    };
  }
  if (state === 'downloading') {
    return {
      state: 'downloading',
      tone: 'info',
      title: 'Subgen is downloading the model',
      body: 'First run of this model: the download can take several minutes. Jobs start when it finishes.',
    };
  }
  if (state === 'failed') {
    let body = 'subgen gave no reason.';
    if (typeof load.error === 'string' && load.error.trim()) {
      body = load.error.trim().slice(0, MODEL_LOAD_ERROR_MAX);
    }
    return {
      state: 'failed',
      tone: 'error',
      title: 'Subgen could not load the model',
      body,
    };
  }
  return null;
}

export function modelLoadWaitText(status) {
  if (!status) return null;
  if (status.state === 'loading') return 'waiting for subgen to load the model';
  if (status.state === 'downloading') return 'waiting for subgen to download the model';
  return null;
}
