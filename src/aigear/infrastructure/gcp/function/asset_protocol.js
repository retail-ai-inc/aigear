// Internal PR-04 protocol. PR-05 wires this to the deployed event handler.
// All generations remain strings: GCS counters can exceed Number.MAX_SAFE_INTEGER.
import crypto from 'node:crypto';

export class ExecutionConflict extends Error {}
export class OperationIncomplete extends Error {}
const occupied = new Set(['running', 'waiting', 'finalizing']);
const clone = value => structuredClone(value);

function safeId(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(value)
      || /[. ]$/.test(value) || /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(value)
      || ['running', 'assets', 'trash', 'backup', '_aigear', 'manifest.json'].includes(value.toLowerCase())) {
    throw new ExecutionConflict('Invalid pipeline/run identity');
  }
  return value;
}

export function requestDigest(value) {
  const canonical = JSON.stringify(value, (_, item) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return item;
    return Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]]));
  });
  return crypto.createHash('sha256').update(canonical).digest('hex');
}

export function businessMessage({ run_id, run_started_at_utc, idempotency_key, owner_token, worker_token, step_attempt_token, ...message }) {
  return message;
}

export function validateEnvelope(value) {
  if (Array.isArray(value)) {
    if (!value.length || value.some(task => !task?.step_name || !task.pipeline_version || !task.train_bucket
        || !['full', 'single'].includes(task.scope) || !names(task.expected_steps)
        || ['run_id', 'run_started_at_utc', 'owner_token', 'worker_token', 'step_attempt_token',
          'asset_context', 'runtime_plan', 'runtime_v2'].some(key => Object.hasOwn(task, key)))) {
      throw new ExecutionConflict('Invalid initial task');
    }
    return value;
  }
  const identity = value?.asset_context;
  const fields = value?.done === true ? ['done', 'asset_context', 'next_tasks']
    : ['error', 'asset_context', 'failure_stage', 'worker_stopped', 'exit_code', 'command_exit_code',
       'error_message', 'error_output_truncated', 'run_id', 'run_started_at_utc', 'pipeline_version',
       'step_name', 'project_name', 'docker_image', 'cancelled_steps'];
  if (!value || Object.keys(value).some(key => !fields.includes(key))) throw new ExecutionConflict('Unexpected callback field');
  if (!identity?.pipeline_version || !identity.train_bucket || !identity.run_started_at_utc
      || !identity.owner_token || !identity.step_attempt_token || !identity.run_id || !identity.step_name
      || !(value.done === true && Array.isArray(value.next_tasks) && !('error' in value) && !('failure_stage' in value)
        || value.error && value.failure_stage && !('done' in value) && !('next_tasks' in value))) {
    throw new ExecutionConflict('Invalid callback');
  }
  return value;
}

const names = values => Array.isArray(values)
  && values.every(value => typeof value === 'string' && value.length > 0)
  && new Set(values).size === values.length;

function validatePrefix(plan, run) {
  const steps = plan.requested_steps;
  if (!names(steps) || !steps.length || !['single', 'full'].includes(plan.scope)
      || (plan.scope === 'single' && steps.length !== 1)
      || !names(run.committed_steps) || run.committed_steps.some((step, i) => step !== steps[i])
      || ((run.status === 'succeeded' || run.terminal_status === 'succeeded')
          && steps.length !== run.committed_steps.length)) {
    throw new ExecutionConflict('Invalid runtime prefix');
  }
}

function evidenceFields(value, required, optional = []) {
  if (value == null) return;
  if (typeof value !== 'object' || Array.isArray(value)
      || required.some(key => !Object.hasOwn(value, key))
      || Object.entries(value).some(([key, field]) => {
        if (!required.includes(key) && !optional.includes(key)) return true;
        if (key === 'required_inputs') return !field || typeof field !== 'object' || Array.isArray(field)
          || Object.values(field).some(items => !names(items));
        if (key === 'sources') return !field || typeof field !== 'object' || Array.isArray(field)
          || Object.entries(field).some(([name, id]) => !name || typeof id !== 'string' || !id);
        if (optional.includes(key) && field === null) return false;
        return typeof field !== 'string' || !field;
      })) throw new ExecutionConflict('Invalid runtime evidence');
}

export function validateWorkspaceV2(manifest) {
  const { runtime: plan, execution: run, pending_step: pending } = manifest;
  if (manifest.schema_version !== 2 || manifest.manifest_type !== 'workspace'
      || Boolean(plan) !== Boolean(run) || (pending && run?.status !== 'running')) {
    throw new ExecutionConflict('Invalid V2 workspace');
  }
  if (typeof manifest.pipeline_version !== 'string' || !safeId(manifest.pipeline_version)
      || !Number.isSafeInteger(manifest.revision) || manifest.revision < 0
      || !Number.isFinite(Date.parse(manifest.updated_at))
      || !manifest.steps || typeof manifest.steps !== 'object' || Array.isArray(manifest.steps)
      || !names(manifest.reader_tokens ?? [])
      || (manifest.reader_tokens?.length && (manifest.pending_operation || pending || occupied.has(run?.status)))) {
    throw new ExecutionConflict('Invalid workspace metadata');
  }
  if (!plan) return manifest;
  validatePrefix(plan, run);
  evidenceFields(plan.versions, [], ['input_version', 'code_revision', 'config_digest', 'sources', 'required_inputs']);
  if (plan.recovery_audit) {
    const { details, ...audit } = plan.recovery_audit;
    evidenceFields(audit, ['operation_id', 'previous_owner_digest', 'plan_id', 'taken_at'], ['attempt_id', 'previous_operation']);
    if (details != null && typeof details !== 'object') throw new ExecutionConflict('Bad audit');
  }
  if (pending?.deployment) {
    const { targets, apply_result, ...intent } = pending.deployment;
    evidenceFields(intent, ['project', 'cluster', 'namespace', 'resource', 'manifest_digest',
      'location', 'run_id', 'attempt_id']);
    if (!Array.isArray(targets) || !targets.length || intent.run_id !== run.run_id
        || (apply_result != null && !['applied', 'unknown'].includes(apply_result))) {
      throw new ExecutionConflict('Invalid deployment targets');
    }
    for (const { images, ...target } of targets) {
      evidenceFields(target, ['namespace', 'resource', 'config_digest']);
      if (!Array.isArray(images) || images.some(image => typeof image !== 'string' || !image))
        throw new ExecutionConflict('Invalid deployment images');
    }
  }
  const terminal = ['succeeded', 'failed'];
  safeId(run.run_id);
  const index = run.committed_steps.length;
  const positions = plan.requested_steps.slice(index, index + 1);
  if (run.status !== 'running') positions.push(...run.committed_steps.slice(-1));
  const executor = plan.executor;
  if (!executor || (executor.vm_name
      ? !executor.project || !names(executor.zones) || !executor.zones.length
        || !['reserved', 'submitted', 'created'].includes(executor.phase)
      : !executor.host || !Number.isSafeInteger(executor.pid) || executor.pid < 1
        || !Number.isFinite(executor.boot) || !Number.isFinite(executor.created)
        || (plan.scope === 'full' && plan.requested_steps.some(step => !run.expected_steps?.includes(step))))) {
    throw new ExecutionConflict('Invalid executor');
  }
  if (!run.owner_token || !Number.isFinite(Date.parse(run.run_started_at))
      || (run.current_step == null) !== (run.step_attempt_token == null)
      || (run.current_step != null && !positions.includes(run.current_step))
      || (run.keep_latest != null && (!Number.isInteger(run.keep_latest) || run.keep_latest < 1))
      || !names(plan.replayable_steps ?? [])
      || Object.hasOwn(run, "requested_steps") || Object.hasOwn(run, "step_digests") || !plan.digest || !plan.executor
      || !names(run.expected_steps ?? []) || !names(run.output_steps ?? [])
      || run.output_steps?.some(step => !run.committed_steps.includes(step))
      || plan.replayable_steps?.some(step => !plan.requested_steps.includes(step))
      || (plan.queue?.length && requestDigest(plan.queue.map(t => t.step_name)) !== requestDigest(plan.requested_steps))
      || (plan.step_digests?.length && plan.step_digests.length !== plan.requested_steps.length)
      || (!occupied.has(run.status) && !terminal.includes(run.status))
      || (terminal.includes(run.status) && run.status !== run.terminal_status)
      || (run.status === 'finalizing' && !terminal.includes(run.terminal_status))
      || (['waiting', 'running'].includes(run.status) && run.terminal_status === 'succeeded' && plan.action !== 'recover')
      || (run.status === 'running' && (!pending || pending.run_id !== run.run_id
          || pending.step_name !== run.current_step || pending.step_attempt_token !== run.step_attempt_token))) {
    throw new ExecutionConflict('Inconsistent runtime plan');
  }
  return manifest;
}

export function canonicalSummary(record) {
  validatePrefix(record, record);
  if (!['failed', 'succeeded'].includes(record.status) || !Number.isSafeInteger(record.attempt_no)
      || record.attempt_no < 0 || typeof record.started_at !== 'string'
      || !/(Z|[+]00:00)$/.test(record.started_at)) throw new ExecutionConflict('Invalid summary');
  const fields = ['run_id', 'scope', 'requested_steps', 'committed_steps', 'started_at', 'status',
    'current_step', 'attempt_no', 'delivery_operations'];
  const operations = record.delivery_operations;
  if (Object.keys(record).some(key => !fields.includes(key))
      || (record.current_step != null && (typeof record.current_step !== 'string' || !record.current_step))
      || (operations !== undefined && (!operations || typeof operations !== 'object' || Array.isArray(operations)
          || Object.entries(operations).some(([key, id]) => !key || !safeId(id))))) {
    throw new ExecutionConflict('Invalid summary fields');
  }
  safeId(record.run_id);
  const result = { ...record, current_step: record.current_step ?? null,
    started_at: new Date(record.started_at).toISOString() };
  if (!Object.keys(result.delivery_operations ?? {}).length) delete result.delivery_operations;
  return result;
}

function cloudPlan(manifest) {
  if (manifest.runtime && !manifest.runtime.executor?.vm_name) {
    throw new ExecutionConflict('Local runtime owns this workspace');
  }
  return manifest.runtime;
}

function owned(manifest, identity) {
  cloudPlan(manifest);
  const e = manifest.execution;
  if (!e || e.run_id !== identity.run_id || e.owner_token !== identity.owner_token
      || e.current_step !== identity.step_name || e.step_attempt_token !== identity.step_attempt_token) {
    throw new ExecutionConflict('Run or attempt does not match');
  }
  return e;
}

export function identityOf(task, execution) {
  return { run_id: execution.run_id, run_started_at_utc: execution.run_started_at,
    pipeline_version: task.pipeline_version, step_name: execution.current_step,
    owner_token: execution.owner_token, step_attempt_token: execution.step_attempt_token,
    train_bucket: task.train_bucket };
}

export class GCSManifestStore {
  constructor(google, auth, bucket, version) {
    if (typeof bucket !== 'string' || !bucket || /[/?#\\]/.test(bucket)) throw new ExecutionConflict('Invalid bucket');
    this.storage = google.storage({ version: 'v1', auth });
    this.bucket = bucket;
    this.version = safeId(version);
    this.key = `running/${version}/manifest.json`;
  }

  async read() {
    let meta;
    try {
      ({ data: meta } = await this.storage.objects.get({ bucket: this.bucket, object: this.key }));
    } catch (err) {
      if ((err.response?.status ?? err.code) !== 404) throw err;
      return { manifest: { schema_version: 2, manifest_type: 'workspace', pipeline_version: this.version,
        revision: 0, updated_at: new Date().toISOString(), steps: {}, pending_operation: null,
        pending_step: null, execution: null }, generation: '0' };
    }
    const { data } = await this.storage.objects.get({ bucket: this.bucket, object: this.key,
      alt: 'media', generation: String(meta.generation), ifGenerationMatch: String(meta.generation) });
    const manifest = typeof data === 'string' ? JSON.parse(data) : data;
    if (manifest.schema_version !== 2
        || manifest.manifest_type !== 'workspace'
        || manifest.pipeline_version !== this.version || !Number.isSafeInteger(manifest.revision)
        || manifest.revision < 0 || !manifest.steps || Array.isArray(manifest.steps)
        || !Array.isArray(manifest.execution?.committed_steps ?? [])) {
      throw new ExecutionConflict('Invalid workspace manifest');
    }
    const e = manifest.execution;
    validateWorkspaceV2(manifest);
    const readers = manifest.reader_tokens === undefined ? [] : manifest.reader_tokens;
    if (!Array.isArray(readers) || new Set(readers).size !== readers.length
        || readers.some(token => typeof token !== 'string' || !token)
        || (readers.length && (manifest.pending_operation || manifest.pending_step || occupied.has(e?.status)))) {
      throw new ExecutionConflict('Invalid workspace readers');
    }
    if (e && (!['running', 'waiting', 'finalizing', 'succeeded', 'failed'].includes(e.status)
        || typeof e.owner_token !== 'string' || !e.owner_token || !e.run_id
        || Number.isNaN(new Date(e.run_started_at).getTime())
        || !Array.isArray(e.committed_steps) || e.committed_steps.some(step => typeof step !== 'string' || !step)
        || new Set(e.committed_steps).size !== e.committed_steps.length
        || (e.current_step == null) !== (e.step_attempt_token == null))) {
      throw new ExecutionConflict('Invalid execution manifest');
    }
    return { manifest, generation: String(meta.generation) };
  }

  async createRecord(name, value) {
    const objects = this.storage.objects;
    try {
      await objects.insert({ bucket: this.bucket, name, ifGenerationMatch: '0',
        requestBody: { contentType: 'application/json' },
        media: { mimeType: 'application/json', body: JSON.stringify(value) } });
      return value;
    } catch (error) {
      if ((error.response?.status ?? error.code) !== 412) throw error;
      const { data } = await objects.get({ bucket: this.bucket, object: name, alt: 'media' });
      return typeof data === 'string' ? JSON.parse(data) : data;
    }
  }

  async record(object) {
    try {
      const { data } = await this.storage.objects.get({ bucket: this.bucket, object, alt: 'media' });
      return typeof data === 'string' ? JSON.parse(data) : data;
    } catch (error) {
      if ((error.response?.status ?? error.code) !== 404) throw error;
      return null;
    }
  }

  async summary(runId) {
    return this.record(`runtime/${this.version}/runs/${safeId(runId)}/summary.json`);
  }

  async archive(manifest) {
    const plan = manifest.runtime;
    if (!plan) return;
    validateWorkspaceV2(manifest);
    const e = manifest.execution;
    const record = { run_id: e.run_id, status: e.status, started_at: new Date(e.run_started_at).toISOString(),
      scope: plan.scope, requested_steps: plan.requested_steps, committed_steps: e.committed_steps,
      current_step: e.current_step, attempt_no: plan.attempt_no };
    if (Object.keys(e.delivery_operations || {}).length) record.delivery_operations = e.delivery_operations;
    canonicalSummary(record);
    const stored = await this.createRecord(`runtime/${this.version}/runs/${safeId(e.run_id)}/summary.json`, record);
    if (requestDigest(canonicalSummary(record)) !== requestDigest(canonicalSummary(stored))) {
      throw new ExecutionConflict('Conflicting run summary');
    }
  }

  async write(manifest, generation) {
    cloudPlan(manifest);
    validateWorkspaceV2(manifest);
    const next = clone(manifest);
    next.revision += 1;
    next.updated_at = new Date().toISOString();
    try {
      await this.storage.objects.insert({ bucket: this.bucket, name: this.key,
        ifGenerationMatch: String(generation), requestBody: { contentType: 'application/json' },
        media: { mimeType: 'application/json', body: JSON.stringify(next) } });
    } catch (err) {
      if ((err.response?.status ?? err.code) === 412) {
        throw new ExecutionConflict('Workspace changed concurrently', { cause: err });
      }
      throw err;
    }
    return next;
  }
}

export async function reconcileStoppedStep(store, identity, confirmStopped) {
  if (!await confirmStopped()) throw new ExecutionConflict('Worker is not confirmed stopped');
  let { manifest, generation } = await store.read();
  const e = owned(manifest, identity);
  const pending = manifest.pending_step;
  if (!pending) return;
  if (pending.deployment || manifest.pending_operation || pending.delivery_operation || pending.reference_intents?.length) {
    throw new OperationIncomplete("Python recovery required for " + e.run_id + "/" +
      (manifest.pending_operation?.operation_id ?? pending.delivery_operation ?? "unconfirmed step"));
  }
  if (pending.run_id !== e.run_id || pending.step_name !== e.current_step
      || pending.step_attempt_token !== e.step_attempt_token) throw new ExecutionConflict('Pending attempt changed');
  const objects = store.storage.objects;
  const key = path => `running/${store.version}/${path}`;
  for (const intent of pending.writes || []) {
    let meta;
    try { ({ data: meta } = await objects.get({ bucket: store.bucket, object: key(intent.path) })); }
    catch (err) { if ((err.response?.status ?? err.code) === 404 && intent.expected_generation === '0') continue; throw err; }
    if (meta.metadata?.aigear_write_id === intent.write_id) {
      pending.outputs = pending.outputs.filter(o => o.path !== intent.path);
      pending.outputs.push({ path: intent.path, generation: String(meta.generation), size: Number(meta.size), crc32c: meta.crc32c });
    } else if (String(meta.generation) !== intent.expected_generation) throw new ExecutionConflict('Interrupted output changed');
  }
  pending.writes = [];
  await store.write(manifest, generation);
  ({ manifest, generation } = await store.read());
  owned(manifest, identity);
  for (const output of manifest.pending_step.outputs) {
    try { await objects.delete({ bucket: store.bucket, object: key(output.path), ifGenerationMatch: output.generation }); }
    catch (err) { if ((err.response?.status ?? err.code) !== 404) throw err; }
  }
  const affected = new Set([e.current_step]);
  let changed;
  do {
    changed = false;
    for (const [name, step] of Object.entries(manifest.steps)) {
      if (!affected.has(name) && (step.inputs || []).some(input => input.kind === 'managed' && affected.has(input.step_name))) {
        affected.add(name); changed = true;
      }
    }
  } while (changed);
  for (const name of affected) if (manifest.steps[name]) manifest.steps[name].status = 'stale';
  if (manifest.steps[e.current_step]) manifest.steps[e.current_step].status = 'failed';
  else manifest.steps[e.current_step] = { status: 'failed', inputs: [], outputs: [] };
  manifest.pending_step = null;
  manifest.execution.status = 'waiting';
  manifest.execution.terminal_status = 'failed';
  await store.write(manifest, generation);
}

export class CloudRunProtocol {
  constructor(store, observe = async () => {}) { this.store = store; this.observe = observe; }

  async archive(manifest) {
    try {
      await this.store.archive(manifest);
    } catch (error) {
      await this.observe(manifest, 'managed_run_' + manifest.execution.status, 'archive_pending');
      throw error;
    }
    await this.observe(manifest, 'managed_run_' + manifest.execution.status, 'archived');
  }

  async dispatch(task, previous = null) {
    safeId(task.run_id);
    safeId(task.pipeline_version);
    if (typeof task.step_name !== 'string' || !task.step_name) throw new ExecutionConflict('Missing step');
    const started = new Date(task.run_started_at_utc);
    if (Number.isNaN(started.getTime())) throw new ExecutionConflict('Invalid run start');
    const { manifest, generation } = await this.store.read();
    if (occupied.has(manifest.execution?.status)) cloudPlan(manifest);
    if (manifest.pipeline_version !== task.pipeline_version) throw new ExecutionConflict('Pipeline mismatch');
    if (manifest.reader_tokens?.length) throw new ExecutionConflict('Workspace has active readers');
    let e = manifest.execution;
    if (manifest.runtime && occupied.has(e?.status)) {
      const plan = manifest.runtime;
      if (task.runtime_plan && task.runtime_plan.digest !== plan.digest) {
        throw new ExecutionConflict('Runtime queue changed');
      }
      const index = plan.requested_steps.indexOf(task.step_name);
      if (index < 0 || requestDigest(task.runtime_message) !== plan.step_digests[index]) {
        throw new ExecutionConflict('Runtime step changed');
      }
    }
    if (!e || !occupied.has(e.status)) {
      if (previous || manifest.pending_operation || manifest.pending_step
          || task.run_id === manifest.latest_run_id
          || (manifest.latest_run_started_at && started <= new Date(manifest.latest_run_started_at))) {
        throw new ExecutionConflict('Run rejected by replay watermark or pending work');
      }
      if (!task.runtime_plan) throw new ExecutionConflict('Missing RuntimePlan');
      if (manifest.execution) await this.store.archive(manifest);
      manifest.runtime = clone(task.runtime_plan);
      manifest.latest_run_id = manifest.last_run_id = task.run_id;
      manifest.latest_run_started_at = manifest.last_run_started_at = started.toISOString();
      e = manifest.execution = { run_id: task.run_id, run_started_at: started.toISOString(),
        owner_token: crypto.randomUUID(), status: 'waiting', current_step: null,
        step_attempt_token: null, committed_steps: [], worker_token: null, terminal_status: null };
      e.training_step = task.training_step ?? 'training';
      e.output_steps = [];
      e.expected_steps = task.expected_steps || [];
    } else {
      if (e.run_id !== task.run_id || new Date(e.run_started_at).getTime() !== started.getTime()) {
        throw new ExecutionConflict('Workspace is occupied by another run');
      }
      if (e.committed_steps.includes(task.step_name)) return null;
      if (e.status === "running" && previous && e.current_step === task.step_name
          && e.previous_step_attempt_token === previous.step_attempt_token && e.owner_token === previous.owner_token) return null;
      if (previous) {
        if (e.current_step === task.step_name) {
          if (e.owner_token !== previous.owner_token || e.previous_step_name !== previous.step_name
              || e.previous_step_attempt_token !== previous.step_attempt_token || e.run_id !== previous.run_id) {
            throw new ExecutionConflict('Previous attempt does not match handoff');
          }
        } else owned(manifest, previous);
        if (!e.committed_steps.includes(previous.step_name) || manifest.pending_step) {
          throw new ExecutionConflict('Previous step has not committed');
        }
      } else if (e.current_step !== task.step_name) {
        throw new ExecutionConflict('Continuation requires previous attempt identity');
      }
      if (e.status === 'running' || e.worker_token || e.terminal_status) return null;
      if (e.status !== 'waiting') throw new ExecutionConflict('Run is finalizing');
      if (e.current_step === task.step_name) return identityOf(task, e);
    }
    if (manifest.pending_operation || manifest.pending_step) throw new ExecutionConflict('Workspace has pending work');
    e.previous_step_name = previous?.step_name ?? null;
    e.previous_step_attempt_token = previous?.step_attempt_token ?? null;
    e.current_step = task.step_name;
    e.step_attempt_token = crypto.randomUUID();
    if (manifest.runtime) {
      const plan = manifest.runtime;
      if (plan.requested_steps[e.committed_steps.length] !== task.step_name) {
        throw new ExecutionConflict('Unexpected successor');
      }
      plan.recovery_executor = null;
      plan.attempt_no += 1;
      const suffix = crypto.createHash('sha256').update(e.step_attempt_token).digest('hex').slice(0, 12);
      plan.executor = { project: task.runtime_project, zones: task.runtime_zones,
        vm_name: `${task.vm_name}-${suffix}`, phase: 'reserved' };
    }
    e.worker_token = null;
    e.native_commit_worker = null;
    const next = await this.store.write(manifest, generation);
    if (!previous) await this.observe(next, "run_context_initialized");
    return identityOf(task, next.execution);
  }

  async terminal(identity, succeeded, seal, reconcileFailure) {
    let { manifest, generation } = await this.store.read();
    let e = owned(manifest, identity);
    const outcome = succeeded ? 'succeeded' : 'failed';
    if (['succeeded', 'failed'].includes(e.status)) {
      if (e.status !== outcome) throw new ExecutionConflict('Terminal outcome changed');
      if (manifest.runtime) await this.archive(manifest);
      return manifest;
    }
    if (succeeded && manifest.runtime
        && JSON.stringify(e.committed_steps) !== JSON.stringify(manifest.runtime.requested_steps)) {
      throw new ExecutionConflict('Incomplete execution plan');
    }
    if (e.terminal_status && e.terminal_status !== outcome) throw new ExecutionConflict('Terminal outcome changed');
    if (succeeded && (!e.committed_steps.includes(identity.step_name) || manifest.pending_step)) {
      throw new ExecutionConflict('Success requires committed step');
    }
    if (manifest.pending_step && manifest.pending_operation) {
      throw new OperationIncomplete('Reconcile operation before step cleanup: ' + manifest.pending_operation.operation_id);
    }
    if (manifest.pending_step) {
      // PR-05 must reconcile outputs after confirming the container has stopped.
      // Never discard pending output versions just to make a terminal succeed.
      if (!reconcileFailure) throw new OperationIncomplete('Failure requires step reconciliation');
      await reconcileFailure(identity);
      return this.terminal(identity, succeeded, seal);
    }
    if (e.status !== 'finalizing') {
      e.status = 'finalizing';
      e.terminal_status = outcome;
      manifest = await this.store.write(manifest, generation);
    }
    await seal(manifest); // mandatory, idempotent PR-06 boundary; failures retain ownership
    ({ manifest, generation } = await this.store.read());
    e = owned(manifest, identity);
    if (e.status === outcome) return manifest;
    if (e.status !== 'finalizing' || e.terminal_status !== outcome) throw new ExecutionConflict('Finalization changed');
    if (manifest.pending_operation || manifest.pending_step) throw new OperationIncomplete('Pending work prevents release');
    e.status = outcome;
    const released = await this.store.write(manifest, generation);
    await this.archive(released);
    return released;
  }
}

export async function dispatchManagedTask(protocol, task, previous, createVM, lookupVM) {
  let identity = await protocol.dispatch(task, previous);
  const repairOnly = !identity;
  if (repairOnly) {
    const { manifest } = await protocol.store.read();
    const run = manifest.execution;
    if (!run || run.run_id !== task.run_id || run.current_step !== task.step_name
        || manifest.runtime.executor.phase !== 'submitted'
        || !['running', 'waiting'].includes(run.status)
        || (previous && (previous.owner_token !== run.owner_token
          || previous.step_name !== run.previous_step_name
          || previous.step_attempt_token !== run.previous_step_attempt_token))) return null;
    identity = identityOf(task, run);
  }
  // Deterministic per attempt, across function retries and VM zones.
  const vmSuffix = crypto.createHash('sha256').update(identity.step_attempt_token).digest('hex').slice(0, 12);
  // Recheck immediately before VM creation; worker claim provides the final CAS fence.
  const { manifest, generation } = await protocol.store.read();
  const e = owned(manifest, identity);
  if (e.terminal_status || !['waiting', 'running'].includes(e.status)) return null;
  const attempt = crypto.createHash('sha256').update(identity.step_attempt_token).digest('hex');
  const path = 'runtime/' + task.pipeline_version + '/runs/' + identity.run_id + '/dispatch/' + attempt + '.json';
  const executor = manifest.runtime.executor;
  let receipt;
  if (executor.phase === 'reserved') {
    if (repairOnly || e.status !== 'waiting' || e.committed_steps.includes(identity.step_name)) return null;
    executor.phase = 'submitted';
    await protocol.store.write(manifest, generation);
    receipt = await createVM({ ...task, ...identity }, vmSuffix);
    if (receipt?.execution) return receipt;
  } else {
    const stored = await protocol.store.record(path);
    if (stored) {
      if (!stored.instance_id || !stored.operation || stored.vm_name !== executor.vm_name
          || stored.project !== executor.project || !executor.zones.includes(stored.zone)
          || requestDigest(stored.zones) !== requestDigest(executor.zones)) {
        throw new ExecutionConflict('Dispatch identity changed');
      }
      return { run_id: e.run_id, status: e.status, deduplicated: true };
    }
    receipt = await lookupVM(executor, identity);
  }
  if (!executor.zones.includes(receipt?.zone) || !receipt.operation || !receipt.instanceId) {
    throw new OperationIncomplete('Incomplete dispatch receipt');
  }
  const record = { ...executor, zone: receipt.zone, phase: receipt.operationPending ? 'submitted' : 'created',
    operation: receipt.operation, instance_id: String(receipt.instanceId) };
  const stored = await protocol.store.createRecord(path, record);
  if (requestDigest(stored) !== requestDigest(record)) throw new ExecutionConflict('Conflicting dispatch receipt');
  return receipt;
}
