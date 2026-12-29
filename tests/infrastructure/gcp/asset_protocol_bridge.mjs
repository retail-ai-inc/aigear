// Real JS transition invoked by Python to check the shared wire contract.
import { GCSManifestStore, CloudRunProtocol, requestDigest, canonicalSummary, validateWorkspaceV2 } from '../../../src/aigear/infrastructure/gcp/function/asset_protocol.js';
let input = '';
for await (const chunk of process.stdin) input += chunk;
const request = JSON.parse(input);
let manifest = request.manifest;
const store = {
  async read() { return { manifest: structuredClone(manifest), generation: '1' }; },
  async write(next) { manifest = structuredClone(next); manifest.revision += 1; return manifest; },
};
store.archive = async () => {};
const protocol = new CloudRunProtocol(store);
if (request.action === 'dispatch') {
  const steps = ['prepare', 'train'];
  Object.assign(request.task, { runtime_project: 'project', runtime_zones: ['zone-a'], vm_name: 'job',
    runtime_message: request.task.step_name, expected_steps: steps,
    runtime_plan: { scope: 'full', requested_steps: steps, step_digests: steps.map(requestDigest),
      digest: 'fixed', attempt_no: 0 } });
}
let archived;
store.version = manifest?.pipeline_version;
store.createRecord = async (name, data) => archived = request.record ?? data;
const result = request.action === 'archive'
  ? await GCSManifestStore.prototype.archive.call(store, manifest).then(() => archived)
  : request.action === 'validate'
  ? request.cases.map(item => {
    try { return item.schema_version ? validateWorkspaceV2(item) : canonicalSummary(item); }
    catch { return null; }
  })
  : request.action === 'terminal'
  ? await protocol.terminal(request.identity, request.succeeded, async () => {})
  : await protocol.dispatch(request.task, request.previous);
process.stdout.write(JSON.stringify({ manifest, result }));
