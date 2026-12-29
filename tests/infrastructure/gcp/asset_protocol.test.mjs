import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { CloudRunProtocol, GCSManifestStore, ExecutionConflict, OperationIncomplete, reconcileStoppedStep,
  dispatchManagedTask, validateWorkspaceV2 } from '../../../src/aigear/infrastructure/gcp/function/asset_protocol.js';
import { sealSnapshots } from '../../../src/aigear/infrastructure/gcp/function/snapshot_protocol.js';

// Load the real index.js, replacing only unavailable cloud SDK transports.
registerHooks({ resolve(specifier, context, next) {
  const stubs = {
    googleapis: 'export const google = {auth: {GoogleAuth: class {async getClient() {return {}}}}, storage() {return {objects: globalThis.__assetObjects}}, compute() {return globalThis.__assetCompute}};',
    '@google-cloud/functions-framework': 'export default {cloudEvent(name, handler) {globalThis.__assetHandler = handler}};',
    '@google-cloud/logging': 'export class Logging {log() {return {entry(a,b) {return b}, async write(entry) {globalThis.__capture?.(entry)}}}}',
  };
  if (specifier in stubs) return { url: `data:text/javascript,${encodeURIComponent(stubs[specifier])}`, shortCircuit: true };
  return next(specifier, context);
} });
const { buildStartupScript, processManagedMessage, validateQueue } = await import('../../../src/aigear/infrastructure/gcp/function/index.js');

const task = { pipeline_version: 'v1', run_id: 'run-a', run_started_at_utc: '2026-11-09T00:00:00.000Z',
  step_name: 'prepare', train_bucket: 'train', docker_image: 'test/image', vm_name: 'worker' };
const publication = { id: 'event-a', time: task.run_started_at_utc };
const message = { ...businessMessage(task), scope: 'full', expected_steps: ['prepare', 'train'] };
const receipt = { zone: '{{REGION}}-a', operation: 'op', instanceId: '123' };
Object.assign(task, { runtime_project: 'project', runtime_zones: [receipt.zone], runtime_message: message,
  runtime_plan: { scope: 'full', digest: 'fixed', requested_steps: ['prepare'], attempt_no: 0,
    step_digests: [requestDigest(message)] } });
class Store {
  version = 'v1';
  records = new Map();
  async record(path) { return this.records.get(path); }
  async summary(id) { return this.record('runtime/v1/runs/' + id + '/summary.json'); }
  async createRecord(path, data) {
    if (!this.records.has(path)) this.records.set(path, structuredClone(data));
    return this.record(path);
  }
  archive = GCSManifestStore.prototype.archive;
  constructor() { this.manifest = { schema_version: 2, manifest_type: 'workspace', pipeline_version: 'v1',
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
  const create = async (identity, suffix) => { calls.push([identity, suffix]); return receipt; };
  await dispatchManagedTask(protocol, task, null, create);
  await dispatchManagedTask(protocol, task, null, create);
  assert.equal(calls.length, 1);
  store.manifest.execution.status = 'running';
  await dispatchManagedTask(protocol, task, null, create);
  assert.equal(calls.length, 1);
});

test('same run cannot claim another step without committed predecessor identity', async () => {
  const store = new Store(), p = new CloudRunProtocol(store);
  const train = { ...task, step_name: 'train', runtime_message: { ...message, step_name: 'train' } };
  const initial = { ...task, runtime_plan: { ...task.runtime_plan, requested_steps: ['prepare', 'train'],
    step_digests: [requestDigest(message), requestDigest(train.runtime_message)] } };
  const identity = await p.dispatch(initial);
  await assert.rejects(p.dispatch(train), ExecutionConflict);
  await assert.rejects(p.dispatch(train, identity), ExecutionConflict);
  store.commit();
  const next = await p.dispatch(train, identity);
  assert.notEqual(next.step_attempt_token, identity.step_attempt_token);
  assert.equal(next.owner_token, identity.owner_token);
  assert.deepEqual(await p.dispatch(train, identity), next);
  assert.equal(await p.dispatch(initial), null);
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
  const store = new Store(), created = [], options = { store, publication, seal: async () => {},
    createVM: async (task, suffix) => { created.push(task); return receipt; } };
  const schedulerTask = message;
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
    const options = { store, publication, seal: async () => {}, createVM: async () => {
      throw Object.assign(new Error('insert failed'), { definitelyNotStarted });
    } };
    if (definitelyNotStarted) await processManagedMessage([message], {}, options);
    else await assert.rejects(processManagedMessage([message], {}, options));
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
  elif [ "$1 $2 $3" = "storage cat gs://train/running/v1/manifest.json" ]; then
    echo '{"execution":{"keep_latest":2}}'
  elif [ "$1 $2 $3" = "compute instances delete" ]; then echo DELETED; fi
}
docker() {
  if [[ "$*" == *aigear.management.retention* ]]; then echo RETIRE; return 9; fi
  [ "$1" != "$FAIL_STAGE" ] || { echo simulated_error; return 7; }
}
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
        assert.equal(result.stdout.includes('RETIRE'), !fail && !publishFailure);
        if (!fail && !publishFailure) {
          assert.ok(result.stdout.indexOf('RETIRE') > result.stdout.indexOf('PUBSUB:'));
          assert.match(result.stderr, /asset_auto_retire_failed/);
        }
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
    async get(args) {
      if (args.object.startsWith('runtime/')) {
        if (!store.records.has(args.object)) throw Object.assign(new Error('missing'), { code: 404 });
        return { data: store.records.get(args.object) };
      }
      return { data: args.alt ? store.manifest : { generation: store.generation } };
    },
    async insert(args) {
      const value = JSON.parse(args.media.body);
      if (args.name.startsWith('runtime/')) {
        if (store.records.has(args.name)) throw Object.assign(new Error('CAS'), { code: 412 });
        store.records.set(args.name, value);
      } else await store.write(value, args.ifGenerationMatch);
      return { data: {} };
    },
    async list() { return { data: { items: [] } }; },
  };
  globalThis.__assetCompute = { instances: {
    async get(args) { if (!instances.has(args.instance)) throw Object.assign(new Error('missing'), { code: 404 }); return { data: {} }; },
    async insert(args) { inserted.push(args.requestBody); instances.set(args.requestBody.name, args.requestBody); return { data: { name: 'operation', targetId: '123', status: 'DONE' } }; },
  } };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => ({ ok: true, text: async () => 'service@project.iam.gserviceaccount.com' });
  const event = payload => ({ data: { message: { data: Buffer.from(JSON.stringify(payload)).toString('base64'), messageId: 'event', publishTime: task.run_started_at_utc } } });
  try {
    const scheduler = { ...message };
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
  const create = async identity => { calls.push(identity); return receipt; };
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
  const options = { store, publication, seal: async () => {}, createVM: async item => {
    created.push(item);
    return receipt;
  } };
  const first = { ...message, input_version: 'batch', expected_steps: ['prepare', 'train'],
    docker_image: 'test/image@sha256:' + 'a'.repeat(64) };
  const next = { ...first, step_name: 'train' };
  await processManagedMessage([first, next], {}, options);
  assert.equal(store.manifest.schema_version, 2);
  assert.equal(store.manifest.runtime.queue.length, 2);
  assert.equal(records.size, 2);
  store.commit();
  const done = { done: true, asset_context: created[0], next_tasks: [] };
  await assert.rejects(processManagedMessage(done, {}, options), ExecutionConflict);
  await processManagedMessage({ ...done, next_tasks: [next] }, {}, options);
  store.commit();
  await processManagedMessage({ ...done, asset_context: created[1] }, {}, options);
  const summary = records.get('runtime/v1/runs/' + created[0].run_id + '/summary.json');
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
  const options = { store, publication, seal: async () => {}, key: "daily", createVM: async item => { calls.push(item); return receipt; } };
  const first = { ...message, input_version: 'batch',
    docker_image: 'test/image@sha256:' + 'a'.repeat(64) };
  await processManagedMessage([first], {}, options);
  const again = { ...first };
  store.record = async path => records.get(path);
  const result = await processManagedMessage([again], {}, { ...options, publication: { ...publication, id: 'new' } });
  assert.equal(result.run_id, calls[0].run_id);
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

import fixture from './runtime-v2.json' with { type: 'json' };
import { validateEnvelope, businessMessage, requestDigest, canonicalSummary }
  from '../../../src/aigear/infrastructure/gcp/function/asset_protocol.js';

test('V2 messages separate business data, callbacks and trusted identity', () => {
  const { tasks, success, failure } = fixture;
  for (const value of [tasks, success, failure]) validateEnvelope(value);
  for (const bad of [[{ ...tasks[0], owner_token: 'fake' }], { ...success, ...failure },
    { ...success, next_tasks: undefined }]) assert.throws(() => validateEnvelope(bad));
  const hash = task => requestDigest(businessMessage(task));
  assert.equal(hash(tasks[0]), hash({ ...tasks[0], run_id: 'other' }));
  for (const key of ['training_step', 'input_version']) {
    assert.notEqual(hash(tasks[0]), hash({ ...tasks[0], [key]: 'other' }));
  }
  const record = { run_id: 'run-a', scope: 'full', started_at: '2026-01-01T00:00:00.123456+00:00',
    requested_steps: ['a'], committed_steps: ['a'], status: 'succeeded', attempt_no: 1 };
  assert.equal(canonicalSummary(record).started_at, '2026-01-01T00:00:00.123Z');
});


test('ordinary four-step delivery checks the entire suffix before dispatch', async () => {
  const store = new Store(), created = [], logs = [];
  globalThis.__capture = event => logs.push(event);
  const tasks = fixture.tasks.map(({ input_version, ...item }) => ({ ...item, docker_image: 'image:latest' }));
  const options = { store, publication, seal: async () => {}, createVM: async item => { created.push(item); return receipt; } };
  const send = data => processManagedMessage(data, {}, options);
  for (const bad of [{ run_id: 'bad' }, { train_bucket: 'wrong' }, { unknown: true }, { vm_name: '' }]) {
    await assert.rejects(send([...tasks.slice(0, 3), { ...tasks[3], ...bad }]));
    assert.equal(store.records.size, 0);
  }
  await send(tasks);
  await send(tasks);
  assert.deepEqual(store.manifest.runtime.queue, []);
  for (const [i, task] of tasks.entries()) {
    assert.equal(created[i].step_name, task.step_name);
    store.commit();
    const done = { done: true, asset_context: created[i], next_tasks: tasks.slice(i + 1) };
    if (done.next_tasks.length) {
      const before = store.generation;
      await assert.rejects(send({ ...done, next_tasks: done.next_tasks.slice(0, -1) }));
      const modified = structuredClone(done);
      modified.next_tasks.at(-1).docker_image = 'other';
      await assert.rejects(send(modified));
      assert.equal(store.generation, before);
    }
    await send(done);
    await send(done);
    await assert.rejects(send({ error: true, asset_context: created[i], failure_stage: 'late' }));
  }
  delete globalThis.__capture;
  assert.equal(new Set(logs.map(e => e.event_id)).size, 2);
  if (process.env.AIGEAR_EXPORT_TEST_EVENTS === '1') {
    writeFileSync(new URL('./run-events.json', import.meta.url), JSON.stringify(logs.slice(0, 2), null, 2) + '\n');
  }
  assert.equal(created.length, 4);
  assert.equal(store.manifest.execution.status, 'succeeded');
});

test('missing receipt requires verified insert identity and never repeats insert', async () => {
  const { lookupDispatch, insertRequestId } = await import('../../../src/aigear/infrastructure/gcp/function/index.js');
  const store = new Store();
  let calls = 0, worker;
  const options = { store, publication, seal: async () => {}, createVM: async item => {
    worker = item; calls++; throw new Error('response lost');
  }};
  const send = () => processManagedMessage([message], {}, options);
  const events = [];
  globalThis.__capture = entry => events.push(entry.event);
  try { await assert.rejects(send()); }
  finally { delete globalThis.__capture; }
  assert.deepEqual(events, ['run_context_initialized', 'managed_vm_dispatch_unconfirmed']);
  const exec = store.manifest.runtime.executor, zone = exec.zones[0];
  const selfLink = '/projects/' + exec.project + '/zones/' + zone + '/instances/' + exec.vm_name;
  const vm = { id: '123', selfLink, labels: {} };
  const op = { operationType: 'insert', name: 'op', status: 'DONE', targetLink: selfLink, targetId: '123' };
  const compute = { instances: { async get(args) {
    if (args.zone !== zone) throw Object.assign(new Error('missing'), { code: 404 });
    return { data: vm };
  } }, zoneOperations: { async list() { return { data: { items: [op] } }; } } };
  options.lookupVM = (executor, identity) => lookupDispatch(compute, executor, identity);
  await assert.rejects(send(), OperationIncomplete);
  vm.labels.aigear_attempt = requestDigest(['v1', worker.run_id, 'prepare', worker.step_attempt_token]).slice(0, 48);
  vm.id = '124';
  await assert.rejects(send(), OperationIncomplete);
  vm.id = '123';
  op.clientOperationId = insertRequestId({ ...worker, step_attempt_token: 'replacement' }, zone);
  await assert.rejects(send(), OperationIncomplete);
  op.clientOperationId = insertRequestId(worker, zone);
  await send();
  await send();
  assert.equal(calls, 1);
  assert.equal([...store.records.values()].at(-1).instance_id, '123');
});


test('generated scheduler payload crosses the real JS validation boundary', () => {
  assert.deepEqual(validateQueue(fixture.tasks), fixture.tasks.map(task => task.step_name));
  if (process.env.AIGEAR_TEST_QUEUE) {
    const tasks = JSON.parse(process.env.AIGEAR_TEST_QUEUE);
    assert.deepEqual(validateQueue(tasks), tasks.map(task => task.step_name));
  }
});


test('confirmed run events survive archive faults, log faults and duplicate delivery', async () => {
  const store = new Store(), logs = [], created = [];
  const options = { store, publication, seal: async () => {}, createVM: async item => {
    created.push(item); return receipt;
  } };
  globalThis.__capture = entry => logs.push(entry);
  try {
    await processManagedMessage([message], {}, options);
    assert.equal(logs[0].event, 'run_context_initialized');
    store.commit();
    const done = { done: true, asset_context: created[0], next_tasks: [] };
    store.archive = async () => { throw new Error('lost'); };
    await assert.rejects(processManagedMessage(done, {}, options));
    assert.equal(store.manifest.execution.status, 'succeeded');
    assert.equal(logs.at(-1).archive_status, 'archive_pending');
    store.archive = GCSManifestStore.prototype.archive;
    await processManagedMessage(done, {}, options);
    assert.equal(logs.at(-1).archive_status, 'archived');
    assert.equal(logs.at(-1).event_id, logs.at(-2).event_id);
    assert.ok(logs.every(e => e.runtime_schema_version === 2 && e.event_time && e.event_id));
    assert.ok(!JSON.stringify(logs).includes(created[0].owner_token));
    globalThis.__capture = () => { throw new Error('no permission'); };
    await processManagedMessage(done, {}, options);
    assert.equal(created.length, 1);
  } finally { delete globalThis.__capture; }
});

test('definite dispatch failure emits a terminal event only after release', async () => {
  const store = new Store(), events = [];
  globalThis.__capture = entry => events.push([entry.event, store.manifest.execution?.status]);
  try {
    await processManagedMessage([message], {}, { store, publication, seal: async () => {}, createVM: async () => {
      throw Object.assign(new Error('no capacity'), { definitelyNotStarted: true });
    } });
    assert.deepEqual(events, [['run_context_initialized', 'waiting'], ['managed_vm_dispatch_failed', 'waiting'],
      ['managed_run_failed', 'failed']]);
  } finally { delete globalThis.__capture; }
});


test('native startup emits only claimed and confirmed transitions when logging fails', () => {
  const bash = process.platform === 'win32' ? 'C:/Program Files/Git/bin/bash.exe' : '/bin/bash';
  const tmp = mkdtempSync(path.join(tmpdir(), 'aigear-native-'));
  const context = { ...message, ...fixture.success.asset_context, project_name: 'test' };
  const script = buildStartupScript({ dockerImage: 'image', gpuFlag: '', pipelineCommand: '',
    yamlPathInImage: '/x.yaml', nextMessage: '[]', topicName: 'topic', gkeCluster: 'test',
    gkeZone: 'zone', runId: context.run_id, runStartedAtUtc: context.run_started_at_utc,
    pipelineVersion: 'v1', projectName: 'test', stepName: 'model_service', assetContext: context });
  const prelude = `
gcloud() { if [ "$1" = "logging" ]; then echo "$4" >> events; return 1; fi; return 0; }
docker() { echo cid; }
kubectl() { if [ "$1" = apply ]; then echo apply >> actions; [ "$FAIL_STAGE" != apply ]; else echo '{}'; fi; }
curl() { echo projects/test/zones/zone-a; }
sleep() { :; }
hostname() { echo worker.test; }
python3() {
  case "$2" in
    claim|intent|applied|unknown|commit) [ "$FAIL_STAGE" != "$2" ] || return 1; echo worker; return 0 ;;
  esac
  "$AIGEAR_TEST_PYTHON" "$@"
}
`;
  try {
    for (const fail of ['claim', 'intent', 'apply', 'applied', 'commit', '']) {
      for (const name of ['events', 'actions']) writeFileSync(path.join(tmp, name), '');
      const result = spawnSync(bash, ['--noprofile', '--norc'], { cwd: tmp, encoding: 'utf8',
        input: prelude + script.replaceAll('/tmp/', './'), env: { ...process.env, FAIL_STAGE: fail,
        AIGEAR_TEST_PYTHON: process.env.AIGEAR_TEST_PYTHON || 'python' } });
      const logs = readFileSync(path.join(tmp, 'events'), 'utf8').split(/\r?\n/).filter(Boolean).map(JSON.parse);
      assert.equal(result.status === 0, !fail, result.stderr + result.stdout);
      assert.equal(readFileSync(path.join(tmp, 'actions'), 'utf8').trim(), ['claim', 'intent'].includes(fail) ? '' : 'apply');
      assert.deepEqual(logs.map(e => e.event), fail === 'claim' ? [] :
        ['pipeline_step_started', fail ? 'pipeline_step_unconfirmed' : 'pipeline_step_finished'], result.stderr);
      assert.ok(logs.every(e => e.attempt_id && e.log_source === 'native_deployment'));
      assert.ok(!JSON.stringify(logs).includes(context.owner_token));
      if (!fail && process.env.AIGEAR_EXPORT_TEST_EVENTS === '1') {
        writeFileSync(new URL('./native-events.json', import.meta.url), JSON.stringify(logs, null, 2) + '\n');
      }
    }
  } finally { rmSync(tmp, { recursive: true, force: true }); }
});


test('original, recovered and delayed failure notifications race for one successor', async () => {
  const store = new Store(), created = [];
  const options = { store, publication, seal: async () => {}, createVM: async item => {
    created.push(item); return receipt;
  } };
  const send = payload => processManagedMessage(payload, {}, options);
  const tasks = fixture.tasks.slice(0, 2);
  await send(tasks);
  store.commit();
  const original = { done: true, asset_context: created[0], next_tasks: tasks.slice(1) };
  store.manifest.execution.owner_token = 'rotated';
  const recovered = { ...original, asset_context: { ...created[0], owner_token: 'rotated' } };
  const late = { error: true, failure_stage: 'pipeline_step', asset_context: created[0] };
  const results = await Promise.allSettled([send(original), send(recovered), send(late), send(recovered)]);
  assert.equal(results[0].status, 'rejected');
  assert.equal(results[2].status, 'rejected');
  assert.equal(created.length, 2);
  assert.equal(store.manifest.execution.current_step, 'preprocessing');
  store.commit();
  await send({ done: true, asset_context: created[1], next_tasks: [] });
  assert.deepEqual(store.manifest.execution.committed_steps, ['fetch_data', 'preprocessing']);
  assert.equal(store.manifest.execution.status, 'succeeded');
});


test('receipt repair after worker claim and commit never changes ownership', async () => {
  for (const phase of ['running', 'committed']) {
    const store = new Store();
    let calls = 0, lookups = 0;
    const options = { store, publication, seal: async () => {}, createVM: async () => {
      calls++; throw new Error('lost insert response');
    }, lookupVM: async () => { lookups++; return receipt; } };
    const send = () => processManagedMessage([message], {}, options);
    await assert.rejects(send());
    if (phase === 'running') store.manifest.execution.status = 'running';
    else store.commit();
    const before = structuredClone(store.manifest);
    await send();
    await send();
    assert.equal(calls, 1);
    assert.equal(lookups, 1);
    assert.deepEqual(store.manifest, before);
    assert.equal([...store.records.values()].at(-1).instance_id, '123');
  }
});

test('GCE source image rejection archives only a confirmed bad request', async () => {
  const reason = "Invalid value for field 'resource.disks[0].initializeParams.sourceImage': " +
    "'projects/sample/global/images/missing'. The referenced image resource cannot be found.";
  for (const status of [400, 403, 429, 503, undefined]) {
    const store = new Store();
    const options = { store, publication, seal: async () => {}, createVM: async () => {
      throw Object.assign(new Error(reason), {response: {status}});
    } };
    if (status === 400) await processManagedMessage([message], {}, options);
    else await assert.rejects(processManagedMessage([message], {}, options));
    const run = store.manifest.execution;
    assert.deepEqual(run.committed_steps, []);
    assert.equal(run.status, status === 400 ? 'failed' : 'waiting');
    assert.equal(Boolean(await store.summary(run.run_id)), status === 400);
  }
});

test('workspace validation failure leaves request records untouched', async () => {
  const store = new Store();
  store.read = async () => { throw new ExecutionConflict('Invalid workspace manifest'); };
  await assert.rejects(processManagedMessage([message], {}, {
    store, publication, seal: async () => {}, createVM: assert.fail,
  }), ExecutionConflict);
  assert.equal(store.records.size, 0);
});

test('retention hook is restricted to the managed final VM and its selected environment', () => {
  const params = { dockerImage: 'test/image', gpuFlag: '', pipelineCommand: 'run',
    yamlPathInImage: '', nextMessage: '[]', topicName: 'topic', gkeCluster: '', gkeZone: '',
    runId: task.run_id, runStartedAtUtc: task.run_started_at_utc, pipelineVersion: 'v1',
    projectName: 'test', stepName: 'prepare' };
  const assetContext = { ...task, venv: 'pl', owner_token: 'owner', step_attempt_token: 'attempt' };
  assert.doesNotMatch(buildStartupScript(params), /management.retention/);
  assert.doesNotMatch(buildStartupScript({ ...params, assetContext, nextMessage: '[{}]' }), /management.retention/);
  const script = buildStartupScript({ ...params, assetContext });
  assert.match(script, /pl\/bin\/python -m aigear\.management\.retention/);
  assert.ok(script.indexOf('storage cat') > script.lastIndexOf('pubsub topics publish'));
});

test('cloud workspace rejects invalid retention settings before terminal release', async () => {
  const store = new Store(), protocol = new CloudRunProtocol(store);
  await protocol.dispatch(task);
  store.commit();
  validateWorkspaceV2(store.manifest);
  for (const value of [true, 0, -3, 1.5, '5']) {
    store.manifest.execution.keep_latest = value;
    assert.throws(() => validateWorkspaceV2(store.manifest), ExecutionConflict);
  }
});
