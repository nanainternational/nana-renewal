const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const ts = require('../client/node_modules/typescript');
require.extensions['.ts'] = (module, file) => module._compile(ts.transpileModule(fs.readFileSync(file, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true }
}).outputText, file);
const queries = [];
let compatible = true;
let workerVersion = '0.5.6';
let stored;
const pool = {
  async connect() { return { query: this.query.bind(this), release() {} }; },
  async query(sql, params = []) {
    queries.push({ sql, params });
    if (sql.startsWith('SELECT version FROM public.collector_workers')) return { rows: compatible ? [{version: workerVersion}] : [] };
    if (sql.startsWith('UPDATE public.collector_workers SET display_name')) return { rows: params[0] === 'test-pc' ? [{worker_id: params[0], worker_name: params[1]}] : [] };
    if (sql.startsWith('INSERT INTO public.collector_settings')) stored = JSON.parse(params[1]);
    if (sql.startsWith('INSERT INTO public.collector_jobs')) return { rows: [{ id: 'job', settings: JSON.parse(params[2]) }] };
    return { rows: [] };
  }
};
const originalLoad = Module._load;
Module._load = function(name, parent, main) {
  if (name === './credits' && parent.filename.endsWith('collector-service.ts')) return { getPgPool: () => pool };
  return originalLoad.apply(this, arguments);
};
const { registerCollectorRoutes, validateWorkerMetrics, claimCollectorJobSql } = require('../server/collector-service.ts');
Module._load = originalLoad;
const { defaultCollectorSettings, validateCollectorSettings } = require('../shared/collector-settings.ts');
const routes = new Map();
let role = 'OWNER';
const app = Object.fromEntries(['get', 'post', 'put', 'delete'].map(method => [method, (path, handler) => routes.set(method + path, handler)]));
process.env.SESSION_SECRET = 's'.repeat(40);
process.env.COLLECTOR_WORKER_TOKEN = 't'.repeat(40);
registerCollectorRoutes(app, async () => ({ admin: role ? { role } : null, email: 'admin@example.test' }));
const request = (method, path, body = {}, params = {}) => new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('Route timed out')), 2000);
  const req = { body, params, query: {}, method: method.toUpperCase(), header(name) {
    return { origin: 'https://nanainter.com', 'x-collector-worker-token': process.env.COLLECTOR_WORKER_TOKEN }[name];
  }};
  const res = { statusCode: 200, headersSent: false,
    status(code) { this.statusCode = code; return this; },
    json(data) { clearTimeout(timer); this.headersSent = true; resolve({ code: this.statusCode, data }); }
  };
  routes.get(method + path)(req, res);
});
(async () => {
  const metrics = { cpu_percent: 0, memory_percent: 55.1, memory_total_gb: 16, memory_used_gb: 8.8, sampled_at: new Date().toISOString(), ignored: 'drop' };
  assert.equal(validateWorkerMetrics(metrics).cpu_percent, 0, 'Zero CPU is a valid sample');
  assert.equal(validateWorkerMetrics(metrics).ignored, undefined);
  for (const patch of [{ cpu_percent: NaN }, { memory_percent: 101 }, { memory_used_gb: 17 }, { sampled_at: 'invalid' }, { sampled_at: new Date(Date.now()-61000).toISOString() }]) {
    assert.equal(validateWorkerMetrics({ ...metrics, ...patch }), null, 'Invalid/stale telemetry must not appear live');
  }
  const valid = { ...defaultCollectorSettings('ably'), url: 'https://m.a-bly.com/search?keyword=dress' };
  const ranked = { ...valid, url: '', ablyTop10: true };
  assert.equal(validateCollectorSettings('ably', ranked).ablyTop10, true);
  assert.throws(() => validateCollectorSettings('ably', { ...ranked, ablyTop10: 'true' }));
  for (const url of ['http://m.a-bly.com/', 'https://a-bly.com.evil.test/', 'https://127.0.0.1/', 'https://user:secret@m.a-bly.com/']) {
    assert.throws(() => validateCollectorSettings('ably', { ...valid, url }));
  }
  for (const limit of [0, 10001, 1.2, '10', true]) assert.throws(() => validateCollectorSettings('ably', { ...valid, limit }));
  assert.throws(() => validateCollectorSettings('domeggook', defaultCollectorSettings('domeggook')));
  role = 'VIEWER';
  assert.equal((await request('put', '/api/admin/collector/settings/:platform', valid, { platform: 'ably' })).code, 403);
  assert.equal(queries.length, 0, 'Forbidden users must not reach database');
  role = 'OWNER';
  assert.equal((await request('put', '/api/admin/collector/settings/:platform', { ...valid, command: 'ignored' }, { platform: 'ably' })).code, 200);
  assert.equal(stored.url, valid.url);
  assert.equal(stored.command, undefined);
  assert(queries.some(q => q.sql.includes('collector_settings ENABLE ROW LEVEL SECURITY')));
  assert(queries.some(q => q.sql.includes('collector_settings FROM anon, authenticated')));
  await request('post', '/api/internal/collector/heartbeat', { worker_id: 'test-pc', metrics, max_parallel: 4 });
  assert.equal(JSON.parse(queries.at(-1).params[5]).memory_percent, 55.1);
  assert.equal(queries.at(-1).params[6], 4);
  role = 'VIEWER';
  assert.equal((await request('put', '/api/admin/collector/workers/:id/name', {name:'renamed'}, {id:'test-pc'})).code,403);
  role = 'OWNER';
  for (const name of ['', '  ', 'x'.repeat(101), 'bad\nname', 123]) {
    assert.equal((await request('put', '/api/admin/collector/workers/:id/name', {name}, {id:'test-pc'})).code,400);
  }
  assert.equal((await request('put', '/api/admin/collector/workers/:id/name', {name:'PC'}, {id:'missing'})).code,404);
  const renamed = await request('put', '/api/admin/collector/workers/:id/name', {name:'  사무실 메인 PC  '}, {id:'test-pc'});
  assert.equal(renamed.data.worker.worker_name,'사무실 메인 PC');
  await request('post', '/api/internal/collector/heartbeat', {worker_id:'test-pc',worker_name:'ORIGINAL-HOST',metrics,max_parallel:4});
  assert(!queries.at(-1).sql.includes('display_name'), 'Heartbeat must preserve the custom display name');
  await request('get', '/api/admin/collector/overview');
  assert(queries.at(-1).sql.includes('COALESCE(display_name,worker_name)'), 'Overview must prefer the saved display name');
  const created = await request('post', '/api/admin/collector/jobs', { platform: 'ably', settings: valid });
  assert.equal(created.code, 201);
  workerVersion = '0.5.5';
  assert.equal((await request('post', '/api/admin/collector/jobs', {platform:'ably', settings:ranked})).data.error, 'ably_top10_agent_update_required');
  workerVersion = '0.5.6';
  assert.equal((await request('post', '/api/admin/collector/jobs', {platform:'ably', settings:ranked})).code, 201);
  valid.url = 'https://m.a-bly.com/search?keyword=changed';
  assert.notEqual(created.data.job.settings.url, valid.url, 'Queued settings must be a snapshot');
  compatible = false;
  assert.equal((await request('post', '/api/admin/collector/jobs', { platform: 'ably', settings: valid })).data.error, 'agent_update_required');
  assert.equal((await request('post', '/api/admin/collector/jobs', { platform: 'ably' })).code, 400);
  await request('post', '/api/internal/collector/next', { worker_id: 'old-agent' });
  assert.equal(queries.findLast(q => q.sql === claimCollectorJobSql).params[1], false, 'Old agents cannot claim web-configured jobs');
  await request('post', '/api/internal/collector/next', { worker_id: 'parallel-agent', web_settings: true, platforms: ['domeggook', 'zigzag'] });
  assert.deepEqual(queries.findLast(q => q.sql === claimCollectorJobSql).params[2], ['domeggook', 'zigzag']);
  assert(claimCollectorJobSql.includes('platform=ANY($3::text[])'));
  assert.equal((await request('post', '/api/internal/collector/next', { worker_id: 'parallel-agent', platforms: ['other'] })).code, 400);
  await request('post', '/api/internal/collector/next', { worker_id: 'new-agent', web_settings: true });
  assert.equal(queries.findLast(q => q.sql === claimCollectorJobSql).params[1], true);
  assert(claimCollectorJobSql.includes('j.settings'));
  const transactionStart = queries.findLastIndex(q => q.sql === 'BEGIN');
  const transaction = queries.slice(transactionStart).map(q => q.sql === claimCollectorJobSql ? 'CLAIM' : q.sql.split(' ')[0]);
  assert.equal(transaction[0], 'BEGIN');
  assert.deepEqual(transaction.slice(-3), ['UPDATE', 'CLAIM', 'COMMIT']);
  await request('post', '/api/internal/collector/jobs/:id/report', { worker_id: 'new-agent', status: 'failed', progress: null },
    { id: '01ef4a33-1513-4fd1-9b3c-748871cd1063' });
  const reportUpdate = queries.findLast(q => q.sql.startsWith('UPDATE public.collector_jobs SET '));
  assert.equal(reportUpdate.params[3], null, 'A missing progress value must preserve previous progress, not reset it to zero');
  console.log('Collector API and settings checks passed (validation, access, snapshots, old-agent isolation).');
})().catch(error => { console.error(error); process.exitCode = 1; });
