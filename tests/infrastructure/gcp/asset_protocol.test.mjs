import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { CloudRunProtocol, GCSManifestStore, ExecutionConflict, OperationIncomplete, reconcileStoppedStep,
  dispatchManagedTask } from '../../../src/aigear/infrastructure/gcp/function/asset_protocol.js';
import { sealSnapshots } from '../../../src/aigear/infrastructure/gcp/function/snapshot_protocol.js';

// Load the real index.js, replacing only unavailable cloud SDK transports.
registerHooks({ resolve(specifier, context, next) {
  const stubs = {
    googleapis: 'export const google = {auth: {GoogleAuth: class {async getClient() {return {}}}}, storage() {return {objects: globalThis.__assetObjects}}, compute() {return globalThis.__assetCompute}};',
    '@google-cloud/functions-framework': 'export default {cloudEvent(name, handler) {globalThis.__assetHandler = handler}};',
    '@google-cloud/logging': 'export class Logging {log() {return {entry(a,b) {return b}, async write() {}}}}',
  };
  if (specifier in stubs) return { url: `data:text/javascript,${encodeURIComponent(stubs[specifier])}`, shortCircuit: true };
  return next(specifier, context);
} });
const { buildStartupScript, processManagedMessage } = await import('../../../src/aigear/infrastructure/gcp/function/index.js');

const task = { pipeline_version: 'v1', run_id: 'run-a', run_started_at_utc: '2026-11-09T00:00:00.000Z',
  step_name: 'prepare', train_bucket: 'train', docker_image: 'test/image', vm_name: 'worker' };
class Store {
  constructor() { this.manifest = { schema_version: 1, manifest_type: 'workspace', pipeline_version: 'v1',
    revision: 0, updated_at: task.run_started_at_utc, steps: {}, execution: null }; this.generation = '0'; }
  async read() { return { manifest: structuredClone(this.manifest), generation: this.generation }; }
  async write(manifest, generation) {
    if (generation !== this.generation) throw new ExecutionConflict('CAS');
    this.generation = String(BigInt(this.generation) + 1n);
    this.manifest = structuredClone(manifest);
    this.manifest.revision += 1;
    return structuredClone(this.manifest);
  }
  commit() {
    this.manifest.execution.committed_steps.push(this.manifest.execution.current_step);
    this.manifest.execution.status = 'waiting';
    this.manifest.execution.worker_token = null;
    this.manifest.pending_step = null;
  }
}

test('duplicate dispatch reuses attempt/VM, running worker is never dispatched again', async () => {
  const store = new Store(), protocol = new CloudRunProtocol(store), calls = [];
  const create = async (identity, suffix) => calls.push([identity, suffix]);
  await dispatchManagedTask(protocol, task, null, create);
  await dispatchManagedTask(protocol, task, null, create);
  assert.deepEqual(calls[0], calls[1]);
  store.manifest.execution.status = 'running';
  await dispatchManagedTask(protocol, task, null, create);
  assert.equal(calls.length, 2);
});

test('same run cannot claim another step without committed predecessor identity', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const identity = await p.dispatch(task);
  await assert.rejects(p.dispatch({ ...task, step_name: 'train' }), ExecutionConflict);
  await assert.rejects(p.dispatch({ ...task, step_name: 'train' }, identity), ExecutionConflict);
  store.commit();
  const next = await p.dispatch({ ...task, step_name: 'train' }, identity);
  assert.notEqual(next.step_attempt_token, identity.step_attempt_token);
  assert.equal(next.owner_token, identity.owner_token);
  assert.deepEqual(await p.dispatch({ ...task, step_name: 'train' }, identity), next);
  assert.equal(await p.dispatch(task), null);
  await assert.rejects(p.terminal(identity, false, async () => {}), ExecutionConflict);
});

test('different runs conflict, replay watermark survives terminal', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const identity = await p.dispatch(task);
  await assert.rejects(p.dispatch({ ...task, run_id: 'run-b' }), ExecutionConflict);
  await p.terminal(identity, false, async () => {});
  for (const replay of [task, { ...task, run_id: 'run-b' }, { ...task, run_started_at_utc: '2027-01-01T00:00:00Z' }]) {
    await assert.rejects(p.dispatch(replay), ExecutionConflict);
  }
  const next = await p.dispatch({ ...task, run_id: 'run-b', run_started_at_utc: '2026-11-10T00:00:00Z' });
  await assert.rejects(p.terminal(identity, false, async () => {}), ExecutionConflict);
  assert.equal(store.manifest.execution.owner_token, next.owner_token);
});

for (const success of [true, false]) {
  test(`terminal ${success}: interrupted seal retains owner, retry and duplicate converge`, async () => {
    const store = new Store(), p = new CloudRunProtocol(store);
    const identity = await p.dispatch(task);
    if (success) store.commit();
    await assert.rejects(p.terminal(identity, success, async () => { throw new Error('seal interrupted'); }));
    assert.equal(store.manifest.execution.status, 'finalizing');
    await assert.rejects(p.dispatch({ ...task, run_id: 'run-b' }), ExecutionConflict);
    await p.terminal(identity, success, async () => {});
    const generation = store.generation;
    await p.terminal(identity, success, async () => { throw new Error('duplicate must not reseal'); });
    assert.equal(store.generation, generation);
    await assert.rejects(p.terminal(identity, !success, async () => {}), ExecutionConflict);
  });
}

test('pending writes and uncommitted success cannot be discarded', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const identity = await p.dispatch(task);
  await assert.rejects(p.terminal(identity, true, async () => {}), ExecutionConflict);
  store.manifest.pending_step = { writes_started: true };
  await assert.rejects(p.terminal(identity, false, async () => {}), OperationIncomplete);
  assert.equal(store.manifest.pending_step.writes_started, true);
  await p.terminal(identity, false, async () => {}, async () => { store.manifest.pending_step = null; });
  assert.equal(store.manifest.execution.status, 'failed');
});

test('GCS uses fixed generation reads and conditional uploads without number conversion', async () => {
  const store = new Store();
  const calls = [], generation = '9223372036854775807';
  const google = { storage: () => ({ objects: {
    async get(args) { calls.push(args); return { data: args.alt ? store.manifest : { generation } }; },
    async insert(args) { calls.push(args); },
  } }) };
  const gcs = new GCSManifestStore(google, {}, 'train', 'v1');
  const read = await gcs.read();
  await gcs.write(read.manifest, read.generation);
  assert.deepEqual(calls[1], { bucket: 'train', object: 'running/v1/manifest.json', alt: 'media',
    generation, ifGenerationMatch: generation });
  assert.equal(calls[2].ifGenerationMatch, generation);
  assert.equal(JSON.parse(calls[2].media.body).revision, 1);
});

test('GCS distinguishes missing manifest, fixed-read disappearance, permissions and CAS', async () => {
  let phase = 'missing';
  const google = { storage: () => ({ objects: {
    async get(args) {
      if (phase === 'missing' || args.alt) throw Object.assign(new Error('missing'), { code: 404 });
      if (phase === 'permission') throw Object.assign(new Error('denied'), { code: 403 });
      return { data: { generation: '9' } };
    },
    async insert() { throw Object.assign(new Error('CAS'), { code: 412 }); },
  } }) };
  const gcs = new GCSManifestStore(google, {}, 'train', 'v1');
  assert.equal((await gcs.read()).generation, '0');
  phase = 'fixed';
  await assert.rejects(gcs.read(), { code: 404 });
  phase = 'permission';
  await assert.rejects(gcs.read(), { code: 403 });
  await assert.rejects(gcs.write(new Store().manifest, '0'), e => e instanceof ExecutionConflict && e.cause.code === 412);
});

test('concurrent dispatch CAS allows one reservation', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const results = await Promise.allSettled([p.dispatch(task), p.dispatch(task)]);
  assert.equal(results.filter(r => r.status === 'fulfilled').length, 1);
  assert.equal(results.filter(r => r.status === 'rejected').length, 1);
});

test('real managed route dispatches, hands off committed step and finalizes', async () => {
  const store = new Store(), created = [], options = { store, seal: async () => {},
    createVM: async (task, suffix) => { created.push(task); return suffix; } };
  const schedulerTask = { ...task, run_started_at_utc: '2026-11-09T00:00:00+00:00' };
  await processManagedMessage([schedulerTask, { ...schedulerTask, step_name: 'train' }], {}, options);
  const first = created[0];
  store.commit();
  await processManagedMessage({ done: true, asset_context: first, next_tasks: [{ ...schedulerTask, step_name: 'train' }] }, {}, options);
  store.commit();
  await processManagedMessage({ done: true, asset_context: created[1], next_tasks: [] }, {}, options);
  assert.equal(store.manifest.execution.status, 'succeeded');
  assert.deepEqual(store.manifest.execution.committed_steps, ['prepare', 'train']);
});

test('known VM failure finalizes, ambiguous network failure retains reservation for retry', async () => {
  for (const definitelyNotStarted of [true, false]) {
    const store = new Store();
    const options = { store, seal: async () => {}, createVM: async () => {
      throw Object.assign(new Error('insert failed'), { definitelyNotStarted });
    } };
    if (definitelyNotStarted) await processManagedMessage([task], {}, options);
    else await assert.rejects(processManagedMessage([task], {}, options));
    assert.equal(store.manifest.execution.status, definitelyNotStarted ? 'failed' : 'waiting');
  }
});

test('startup script passes capabilities, structured handoff and errors without logging tokens', () => {
  const assetContext = { ...task, owner_token: "owner-'quoted", step_attempt_token: 'attempt' };
  const script = buildStartupScript({ dockerImage: 'test/image', gpuFlag: '', pipelineCommand: 'run',
    yamlPathInImage: '', nextMessage: '[]', topicName: 'topic', gkeCluster: '', gkeZone: '',
    runId: task.run_id, runStartedAtUtc: task.run_started_at_utc, pipelineVersion: 'v1',
    projectName: 'test', stepName: 'prepare', assetContext });
  assert.ok(script.includes("AIGEAR_OWNER_TOKEN='owner-'\\''quoted'"));
  assert.ok(script.includes("AIGEAR_STEP_ATTEMPT_TOKEN='attempt'"));
  assert.ok(script.includes('"next_tasks":[]'));
  assert.ok(script.includes('"asset_context":'));
  assert.ok(!script.includes('echo "$error_payload"'));
  assert.ok(script.includes('"error":true'));
});

test('managed route requires seal and homogeneous queue before any mutation', async () => {
  const store = new Store();
  await assert.rejects(processManagedMessage([task], {}, { store }));
  await assert.rejects(processManagedMessage([task, { ...task, train_bucket: 'other' }], {}, { store, seal: async () => {} }));
  assert.equal(store.generation, '0');
});

test('generated Bash executes success, step/startup failure, and retains VM on publish failure', () => {
  const bash = process.platform === 'win32' ? 'C:/Program Files/Git/bin/bash.exe' : '/bin/bash';
  assert.ok(existsSync(bash), 'Bash is required to verify the startup protocol');
  const directory = mkdtempSync(path.join(tmpdir(), 'aigear-script-'));
  try {
    const script = buildStartupScript({ dockerImage: 'test/image', gpuFlag: '', pipelineCommand: 'run',
      yamlPathInImage: '', nextMessage: '[]', topicName: 'topic', gkeCluster: '', gkeZone: '',
      runId: task.run_id, runStartedAtUtc: task.run_started_at_utc, pipelineVersion: 'v1',
      projectName: 'test', stepName: 'prepare', assetContext: { ...task, owner_token: 'owner', step_attempt_token: 'attempt' } });
    const syntax = spawnSync(bash, ['-n'], { input: script, encoding: 'utf8' });
    assert.equal(syntax.status, 0, syntax.stderr);
    // All network, Docker, metadata and delete calls are intercepted as shell functions.
    const prelude = `
gcloud() {
  if [ "$1 $2 $3" = "pubsub topics publish" ]; then
    echo "PUBSUB:$6"
    [ "$FAIL_PUBLISH" = 0 ] || return 1
  elif [ "$1 $2 $3" = "compute instances delete" ]; then echo DELETED; fi
}
docker() { [ "$1" != "$FAIL_STAGE" ] || { echo simulated_error; return 7; }; }
curl() { echo projects/test/zones/zone-a; }
sleep() { :; }
hostname() { echo worker.test; }
python3() { "$AIGEAR_TEST_PYTHON" "$@"; }
`;
    for (const fail of ['', 'pull', 'run']) {
      for (const publishFailure of [false, true]) {
        const result = spawnSync(bash, ['--noprofile', '--norc'], { input: prelude + script,
          encoding: 'utf8', cwd: directory, env: { ...process.env, FAIL_STAGE: fail,
            FAIL_PUBLISH: publishFailure ? '1' : '0', AIGEAR_TEST_PYTHON: process.env.AIGEAR_TEST_PYTHON || 'python' } });
        const line = result.stdout.split(/\r?\n/).find(line => line.startsWith('PUBSUB:'));
        assert.ok(line, result.stderr + result.stdout);
        const payload = JSON.parse(line.slice(7));
        assert.equal(payload.asset_context.owner_token, 'owner');
        assert.equal(payload.asset_context.step_attempt_token, 'attempt');
        assert.equal(!!payload.error, !!fail);
        if (fail) assert.equal(payload.command_exit_code, 7);
        else assert.deepEqual(payload.next_tasks, []);
        assert.equal(result.stdout.includes('DELETED'), !publishFailure);
        assert.equal(result.status === 0, !fail && !publishFailure);
      }
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('terminal persistence failure leaves finalizing state and repeats only idempotent seal', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const identity = await p.dispatch(task);
  const original = store.write.bind(store);
  store.write = async (manifest, generation) => {
    if (manifest.execution.status === 'failed') throw new Error('release interrupted');
    return original(manifest, generation);
  };
  await assert.rejects(p.terminal(identity, false, async () => {}));
  assert.equal(store.manifest.execution.status, 'finalizing');
  store.write = original;
  await p.terminal(identity, false, async () => {});
  assert.equal(store.manifest.execution.status, 'failed');
});

test('unfinished checkpoint operation prevents release after seal callback', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const identity = await p.dispatch(task);
  await assert.rejects(p.terminal(identity, false, async () => {
    store.manifest.pending_operation = { operation_id: 'seal-incomplete' };
  }), OperationIncomplete);
  assert.equal(store.manifest.execution.status, 'finalizing');
  await p.terminal(identity, false, async () => { store.manifest.pending_operation = null; });
  assert.equal(store.manifest.execution.status, 'failed');
});

test('unknown execution status cannot be interpreted as an unoccupied workspace', async () => {
  const manifest = new Store().manifest;
  manifest.execution = { status: 'unknown' };
  const gcs = new GCSManifestStore({ storage: () => ({ objects: {
    async get(args) { return { data: args.alt ? manifest : { generation: '1' } }; },
  } }) }, {}, 'train', 'v1');
  await assert.rejects(gcs.read(), ExecutionConflict);
});

test('registered handler dispatches managed scheduler delivery and terminal without legacy fallthrough', async () => {
  const store = new Store(), instances = new Map(), inserted = [];
  globalThis.__assetObjects = {
    async get(args) { return { data: args.alt ? store.manifest : { generation: store.generation } }; },
    async insert(args) { await store.write(JSON.parse(args.media.body), args.ifGenerationMatch); return { data: {} }; },
    async list() { return { data: { items: [] } }; },
  };
  globalThis.__assetCompute = { instances: {
    async get(args) { if (!instances.has(args.instance)) throw Object.assign(new Error('missing'), { code: 404 }); return { data: {} }; },
    async insert(args) { inserted.push(args.requestBody); instances.set(args.requestBody.name, args.requestBody); return { data: { name: 'operation', status: 'DONE' } }; },
  } };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => ({ ok: true, text: async () => 'service@project.iam.gserviceaccount.com' });
  const event = payload => ({ data: { message: { data: Buffer.from(JSON.stringify(payload)).toString('base64'), publishTime: task.run_started_at_utc } } });
  try {
    const scheduler = { ...task };
    delete scheduler.run_id;
    delete scheduler.run_started_at_utc;
    await globalThis.__assetHandler(event([scheduler]));
    await globalThis.__assetHandler(event([scheduler]));
    assert.equal(inserted.length, 1);
    const startup = inserted[0].metadata.items.find(item => item.key === 'startup-script').value;
    assert.ok(startup.includes('AIGEAR_OWNER_TOKEN='));
    const e = store.manifest.execution;
    const identity = { ...task, run_id: e.run_id, owner_token: e.owner_token, step_attempt_token: e.step_attempt_token };
    store.commit();
    await globalThis.__assetHandler(event({ done: true, asset_context: identity, next_tasks: [] }));
    assert.equal(store.manifest.execution.status, 'succeeded');
  } finally { globalThis.fetch = originalFetch; }
});

test('stopped-worker reconciliation removes only owned versions, preserves manifest on conflict', async () => {
  const store = new Store(), p = new CloudRunProtocol(store), deleted = [];
  const identity = await p.dispatch(task);
  store.manifest.execution.status = 'running';
  store.manifest.pending_step = { run_id: identity.run_id, step_name: identity.step_name,
    step_attempt_token: identity.step_attempt_token, inputs: [], outputs: [], writes_started: true,
    writes: [{ path: 'feature/x', expected_generation: '0', write_id: 'write' }] };
  store.bucket = 'train'; store.version = 'v1';
  store.storage = { objects: {
    async get() { return { data: { generation: '20', size: '4', crc32c: 'check', metadata: { aigear_write_id: 'write' } } }; },
    async delete(args) { deleted.push(args); },
  } };
  await assert.rejects(reconcileStoppedStep(store, identity, async () => false), ExecutionConflict);
  assert.equal(deleted.length, 0);
  await reconcileStoppedStep(store, identity, async () => true);
  assert.equal(deleted[0].ifGenerationMatch, '20');
  assert.equal(store.manifest.pending_step, null);
  assert.equal(store.manifest.steps.prepare.status, 'failed');
});

test('cloud dispatch respects a Python workspace reader reservation', async () => {
  const store = new Store(), calls = [];
  store.manifest.reader_tokens = ['external-reader'];
  const protocol = new CloudRunProtocol(store);
  const create = async identity => calls.push(identity);
  await assert.rejects(dispatchManagedTask(protocol, task, null, create), /active readers/);
  assert.equal(store.manifest.execution, null);
  assert.equal(calls.length, 0);
  store.manifest.reader_tokens = [];
  await dispatchManagedTask(protocol, task, null, create);
  assert.equal(calls.length, 1);
});

test('cloud dispatch loses CAS if a reader registers after its manifest read', async () => {
  const store = new Store();
  const write = store.write.bind(store);
  store.write = async (manifest, generation) => {
    store.manifest.reader_tokens = ['external-reader'];
    store.generation = '1';
    return write(manifest, generation);
  };
  const create = async () => assert.fail('VM must not be created');
  await assert.rejects(dispatchManagedTask(new CloudRunProtocol(store), task, null, create), /CAS/);
  assert.deepEqual(store.manifest.reader_tokens, ['external-reader']);
  assert.equal(store.manifest.execution, null);
});

test('native model service commits after deployment and before publishing success', () => {
  const identity = { ...task, step_name: 'model_service', owner_token: 'owner', step_attempt_token: 'attempt' };
  const script = buildStartupScript({
    dockerImage: 'test/image', gpuFlag: '', pipelineCommand: '', yamlPathInImage: '/model.yml',
    nextMessage: '[]', topicName: 'topic', gkeCluster: 'cluster', gkeZone: 'zone',
    runId: task.run_id, runStartedAtUtc: task.run_started_at_utc, pipelineVersion: 'v1',
    projectName: 'test', stepName: identity.step_name, assetContext: identity,
  });
  const claim = script.indexOf('management_worker=$(management_transition claim)');
  const deploy = script.indexOf('run_logged_command kubectl apply');
  const commit = script.indexOf('management_transition commit "$management_worker"');
  const success = script.indexOf('# ── Notify next step');
  assert.ok(claim >= 0 && claim < deploy && deploy < commit && commit < success);
  assert.match(script, /management_transition commit "\$management_worker"[^\n]*\|\|\s+management_transition commit/);
});

test('v2 keeps receipts outside worker CAS and archives only complete runs', async () => {
  const store = new Store(), created = [], records = new Map();
  store.version = 'v1';
  store.archive = GCSManifestStore.prototype.archive;
  store.createRecord = async (key, data) => {
    if (!records.has(key)) records.set(key, data);
    return records.get(key);
  };
  const options = { store, seal: async () => {}, createVM: async item => {
    created.push(item);
    return { zone: 'zone-a', operation: 'op', instanceId: '123' };
  } };
  const first = { ...task, runtime_v2: true, input_version: 'batch', expected_steps: ['prepare', 'train'],
    docker_image: 'test/image@sha256:' + 'a'.repeat(64) };
  const next = { ...first, step_name: 'train' };
  await processManagedMessage([first, next], {}, options);
  assert.equal(store.manifest.schema_version, 2);
  assert.equal(store.manifest.runtime.queue.length, 2);
  assert.equal(records.size, 1);
  store.commit();
  const done = { done: true, asset_context: created[0], next_tasks: [] };
  await assert.rejects(processManagedMessage(done, {}, options), ExecutionConflict);
  await processManagedMessage({ ...done, next_tasks: [next] }, {}, options);
  store.commit();
  await processManagedMessage({ ...done, asset_context: created[1] }, {}, options);
  const summary = records.get('runtime/v1/runs/run-a/summary.json');
  assert.equal(summary.status, 'succeeded');
  assert.equal(summary.attempt_no, 2);
  assert.ok(!JSON.stringify(summary).includes(store.manifest.execution.owner_token));
});

test('same business key across deliveries binds one run and rejects input drift', async () => {
  const store = new Store(), records = new Map(), calls = [];
  store.createRecord = async (key, data) => {
    if (!records.has(key)) records.set(key, data);
    return records.get(key);
  };
  store.summary = async () => null;
  const options = { store, seal: async () => {}, createVM: async item => calls.push(item) };
  const first = { ...task, runtime_v2: true, input_version: 'batch', idempotency_key: 'daily',
    docker_image: 'test/image@sha256:' + 'a'.repeat(64) };
  await processManagedMessage([first], {}, options);
  const again = { ...first, run_id: 'new-delivery', run_started_at_utc: '2026-12-01T00:00:00Z' };
  const result = await processManagedMessage([again], {}, options);
  assert.equal(result.run_id, task.run_id);
  assert.equal(calls.length, 1);
  await assert.rejects(processManagedMessage([{ ...again, input_version: 'other' }], {}, options));
});

test('Node sealing preserves pending Python registration metadata and ownership', async () => {
  const store = new Store();
  const pending = { kind: 'register', operation_id: 'register-01', phase: 'metadata',
    registration_data: { description: 'baseline', tags: { algorithm: 'lr' }, metrics: {} } };
  store.manifest.pending_operation = structuredClone(pending);
  await assert.rejects(sealSnapshots(store, store.manifest), OperationIncomplete);
  assert.equal(store.generation, '0');
  assert.deepEqual(store.manifest.pending_operation, pending);
});
