import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';
import { join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { load as parseYaml } from 'js-yaml';

const repoRoot = new URL('../../..', import.meta.url).pathname;
const workflowDirectory = join(repoRoot, '.github/workflows');

function workflow(name) {
  return readFile(join(workflowDirectory, name), 'utf8');
}

function collectRunBlocks(value, blocks = []) {
  if (Array.isArray(value)) value.forEach((item) => collectRunBlocks(item, blocks));
  else if (value && typeof value === 'object') {
    Object.entries(value).forEach(([key, item]) => {
      if (key === 'run' && typeof item === 'string') blocks.push(item);
      else collectRunBlocks(item, blocks);
    });
  }
  return blocks;
}

test('r2 registered release and recovery workflows use explicit artifact inputs', async () => {
  const files = (await readdir(workflowDirectory)).filter((file) => file.endsWith('.yml')).sort();
  assert.deepEqual(files, ['cd-auth-image-diagnostic.yml', 'cd.yml', 'ci.yml', 'cli-release.yml', 'deploy-dev.yml', 'generate-frontend-config.yml', 'prepare-release-notes-package.yml', 'promote-production.yml', 'provision-exportjob-dev.yml', 'recover-deployment.yml', 'verify-request-id-trace-dev.yml']);
  for (const [file, environment, branch] of [['deploy-dev.yml', 'development', 'develop'], ['promote-production.yml', 'production', 'main']]) {
    const parsed = parseYaml(await workflow(file));
    assert.deepEqual(Object.keys(parsed.on), ['workflow_dispatch']);
    const expectedInputs = ['components', 'release_tag', 'release_version', 'artifact_id', 'release_notes_artifact_id',
      'release_notes_action', 'release_notes_result_artifact_id', 'release_notes_operation',
      'dev_artifact_id', 'frontend_config_artifact_id'];
    if (file === 'deploy-dev.yml') expectedInputs.push('source_sha', 'force', 'operation');
    else expectedInputs.push('operation');
    expectedInputs.push('pipeline_run_timeout_seconds');
    expectedInputs.push('release_source_mode');
    if (file === 'deploy-dev.yml') {
      expectedInputs.push('auth_schema_version');
      expectedInputs.push('auth_repository_id', 'auth_revision', 'auth_tree_sha256',
        'auth_artifact_id', 'auth_run_id', 'auth_run_attempt');
    } else {
      expectedInputs.push('auth_schema_version');
    }
    expectedInputs.push('prepare_release_notes_package', 'package_zip_base64',
      'release_notes_package_request_id');
    assert.deepEqual(Object.keys(parsed.on.workflow_dispatch.inputs), expectedInputs);
    const noteInputs = parsed.on.workflow_dispatch.inputs;
    assert.deepEqual(noteInputs.release_notes_artifact_id, {
      description: 'Exact retained TPM-authored private Release Notes package artifact ID',
      type: 'string',
      default: '',
    });
    assert.deepEqual(noteInputs.release_version, {
      description: 'Explicit public product release version; included in the immutable release plan and never inferred from the tag or BFF build',
      required: false,
      type: 'string',
      default: '',
    });
    assert.equal(parsed.jobs.release.with.release_version, '${{ inputs.release_version }}');
    assert.deepEqual(noteInputs.release_notes_action, {
      description: 'Explicit Notes subphase choice; retry/skip are bound to this release plan, stop ends before product mutation',
      required: true,
      type: 'choice',
      options: ['run', 'retry', 'skip', 'stop'],
      default: 'run',
    });
    assert.deepEqual(noteInputs.release_notes_result_artifact_id, {
      description: file === 'deploy-dev.yml'
        ? 'Exact retained release result artifact ID for operation notes-resend or historical Notes package preparation'
        : 'Exact retained release result artifact ID for operation notes-resend',
      type: 'string',
      default: '',
    });
    assert.deepEqual(noteInputs.release_notes_operation, file === 'deploy-dev.yml'
      ? {
        description: 'Original retained runtime operation used by notes-resend or historical Notes package preparation',
        required: false,
        type: 'choice',
        options: ['release', 'deploy', 'rollback', 'reactivate', 'promote'],
        default: 'release',
      }
      : {
        description: 'Original retained runtime operation used only by notes-resend',
        type: 'string',
        default: 'release',
      });
    for (const name of ['release_notes_artifact_id', 'release_notes_action',
      'release_notes_result_artifact_id', 'release_notes_operation']) {
      assert.equal(parsed.jobs.release.with[name], '$' + '{{ inputs.' + name + ' }}');
    }
    assert.equal(parsed.jobs.release.with.environment, environment);
    assert.equal(parsed.jobs.release.if, file === 'deploy-dev.yml'
      ? `github.ref == 'refs/heads/${branch}' && inputs.prepare_release_notes_package != true && inputs.operation != 'diagnose-auth-image' && inputs.operation != 'frontend-config-generate'`
      : `github.ref == 'refs/heads/${branch}' && inputs.prepare_release_notes_package != true && inputs.operation != 'frontend-config-generate'`);
    assert.equal(parsed.jobs.release.with.source_sha, file === 'deploy-dev.yml'
      ? "${{ inputs.operation == 'release' && (inputs.source_sha || github.sha) || inputs.source_sha }}"
      : '${{ github.sha }}');
    assert.equal(parsed.jobs.release.with.executor_sha, '${{ github.sha }}');
    assert.equal(parsed.jobs.release.secrets, 'inherit');
    assert.equal(parsed.jobs.release.with.frontend_config_artifact_id, '${{ inputs.frontend_config_artifact_id }}');
    assert.equal(parsed.jobs.release.with.release_source_mode, '${{ inputs.release_source_mode }}');
    assert.equal(parsed.jobs.release.with.auth_schema_version, '${{ inputs.auth_schema_version }}');
    assert.equal(parsed.on.workflow_dispatch.inputs.release_source_mode.type, 'choice');
    assert.deepEqual(parsed.on.workflow_dispatch.inputs.release_source_mode.options,
      ['independent', 'legacy_monorepo']);
    if (file === 'deploy-dev.yml') {
      assert.deepEqual(parsed.on.workflow_dispatch.inputs.auth_schema_version, {
        description: 'Auth runtime input schema for DEV; schema 3 is limited to independent Auth-only DEV or BFF-only staging with a retained schema-3 Auth receipt',
        required: true,
        type: 'choice',
        options: ['4', '3'],
        default: '4',
      });
      for (const [name, type] of Object.entries({
        auth_repository_id: 'number', auth_revision: 'string', auth_tree_sha256: 'string',
        auth_artifact_id: 'number', auth_run_id: 'number', auth_run_attempt: 'number',
      })) {
        assert.equal(parsed.on.workflow_dispatch.inputs[name].type, type);
        const forwarding = type === 'number'
          ? `\${{ fromJSON(inputs.${name}) }}`
          : `\${{ inputs.${name} }}`;
        assert.equal(parsed.jobs.release.with[name], forwarding);
      }
    } else {
      assert.deepEqual(parsed.on.workflow_dispatch.inputs.auth_schema_version, {
        description: 'Auth runtime input schema for Production; schema 3 is limited to independent Auth-only releases',
        required: false,
        type: 'string',
        default: '4',
      });
    }
    if (file === 'deploy-dev.yml') assert.equal(parsed.jobs.release.with.operation, '${{ inputs.operation }}');
    const generation = parsed.jobs['frontend-config-generate'];
    assert.equal(generation.if, file === 'deploy-dev.yml'
      ? "github.ref == 'refs/heads/develop' && inputs.prepare_release_notes_package != true && inputs.operation == 'frontend-config-generate'"
      : "github.ref == 'refs/heads/develop' && inputs.prepare_release_notes_package != true && inputs.operation == 'frontend-config-generate'");
    assert.equal(generation.permissions.contents, 'read');
    assert.equal(generation.uses, './.github/workflows/generate-frontend-config.yml');
    assert.deepEqual(generation.with, { environment: file === 'deploy-dev.yml' ? 'dev' : 'prod' });
    assert.equal(generation.secrets, undefined);
    assert.doesNotMatch(JSON.stringify(generation), /id-token|secrets/);
    assert.deepEqual(noteInputs.prepare_release_notes_package, {
      description: file === 'deploy-dev.yml'
        ? 'Prepare a TPM-authored private Notes package from an exact retained Ready or successful historical DEV result; skips every deployment operation'
        : 'Prepare a TPM-authored private Notes package from an exact current Production Ready artifact; skips every deployment operation',
      required: false, type: 'boolean', default: false,
    });
    assert.deepEqual(noteInputs.package_zip_base64, {
      description: 'Private bounded base64 ZIP of the existing TPM-authored Notes package; consumed from this dispatch event file only',
      required: false, type: 'string', default: '',
    });
    assert.deepEqual(noteInputs.release_notes_package_request_id, {
      description: 'Unique lowercase 32-hex correlation value for private package preparation',
      required: false, type: 'string', default: '',
    });
    const packageEntry = parsed.jobs['prepare-release-notes-package'];
    assert.equal(packageEntry.if, file === 'deploy-dev.yml'
      ? "inputs.prepare_release_notes_package == true && !startsWith(inputs.operation, 'query-isolation-')"
      : "github.ref == 'refs/heads/main' && inputs.prepare_release_notes_package == true");
    assert.equal(packageEntry.uses, './.github/workflows/prepare-release-notes-package.yml');
    assert.deepEqual(packageEntry.permissions, { contents: 'read', actions: 'write' });
    assert.equal(packageEntry.with.ready_artifact_id, '${{ inputs.artifact_id }}');
    assert.equal(packageEntry.with.retention_days, '90');
    assert.equal(packageEntry.with.request_id, '${{ inputs.release_notes_package_request_id }}');
    assert.deepEqual(packageEntry.with.history_result_artifact_id, file === 'deploy-dev.yml'
      ? '${{ inputs.release_notes_result_artifact_id }}' : '');
    assert.deepEqual(packageEntry.with.history_operation, file === 'deploy-dev.yml'
      ? "${{ inputs.release_notes_result_artifact_id != '' && inputs.release_notes_operation || '' }}" : '');
    assert.doesNotMatch(JSON.stringify(packageEntry.with), /package_zip_base64/);
    assert.equal(packageEntry.secrets, undefined);
    assert.doesNotMatch(JSON.stringify(packageEntry), /id-token|secrets: inherit/);
  }
  const deployDev = parseYaml(await workflow('deploy-dev.yml'));
  const deployInputs = deployDev.on.workflow_dispatch.inputs;
  assert.equal(Object.keys(deployInputs).length, 25);
  assert.equal(deployDev['run-name'], "${{ inputs.prepare_release_notes_package && format('Prepare Release Notes package {0}', inputs.release_notes_package_request_id) || github.ref_name }}");
  assert.deepEqual(deployInputs.prepare_release_notes_package, {
    description: 'Prepare a TPM-authored private Notes package from an exact retained Ready or successful historical DEV result; skips every deployment operation',
    required: false, type: 'boolean', default: false,
  });
  assert.deepEqual(deployInputs.package_zip_base64, {
    description: 'Private bounded base64 ZIP of the existing TPM-authored Notes package; consumed from this dispatch event file only',
    required: false, type: 'string', default: '',
  });
  assert.deepEqual(deployInputs.release_notes_package_request_id, {
    description: 'Unique lowercase 32-hex correlation value for private package preparation',
    required: false, type: 'string', default: '',
  });
  const packageWorkflow = parseYaml(await workflow('prepare-release-notes-package.yml'));
  assert.deepEqual(Object.keys(packageWorkflow.on), ['workflow_call']);
  assert.deepEqual(Object.keys(packageWorkflow.on.workflow_call.inputs), [
    'ready_artifact_id', 'history_result_artifact_id', 'history_operation', 'retention_days', 'request_id',
  ]);
  assert.equal(packageWorkflow.jobs.package.permissions.contents, 'read');
  assert.equal(packageWorkflow.jobs.package.permissions.actions, 'write');
  assert.ok(packageWorkflow.jobs.package.steps.find((step) => step.name === 'Validate package-only inputs and original event payload')
    .run.includes('validate-package-event'));
  assert.ok(packageWorkflow.jobs.package.steps.find((step) => step.name === 'Resolve the registered wrapper from authenticated workflow context')
    .run.includes('resolve-caller'));
  assert.doesNotMatch(JSON.stringify(packageWorkflow.jobs.package), /secrets: inherit|id-token|VERCEL_|WIF_|gcloud/i);
  const operation = deployDev.on.workflow_dispatch.inputs.operation;
  assert.equal(operation.type, 'choice');
  assert.equal(operation.default, 'release');
  assert.deepEqual(operation.options, ['release', 'config-only', 'frontend-config-only', 'frontend-config-generate', 'deploy', 'rollback', 'reactivate', 'tag', 'readback', 'notes-resend', 'diagnose-auth-image', 'query-isolation-prepare', 'query-isolation-apply', 'query-isolation-recover']);
  const promoteProduction = parseYaml(await workflow('promote-production.yml'));
  assert.deepEqual(promoteProduction.on.workflow_dispatch.inputs.operation.options,
    ['release', 'config-only', 'frontend-config-only', 'frontend-config-generate', 'notes-resend']);
  assert.equal(deployDev.on.workflow_dispatch.inputs.source_sha.default, '');
  assert.deepEqual(deployDev.on.workflow_dispatch.inputs.force, { description: 'Explicitly accept duplicate-mutation risk to deploy a new ready attempt past another attempt\'s unresolved target status', type: 'boolean', default: false });
  assert.deepEqual(Object.keys(deployDev.jobs).sort(), ['auth-image-diagnostic', 'frontend-config-generate', 'main-fast-forward-eligible', 'prepare-release-notes-package', 'release']);
  const eligibility = deployDev.jobs['main-fast-forward-eligible'];
  assert.equal(eligibility.name, 'main-fast-forward-eligible');
  assert.equal(eligibility.needs, 'release');
  assert.ok(eligibility.if.includes("inputs.operation != 'readback'"));
  assert.ok(eligibility.if.includes("inputs.operation != 'frontend-config-only'"));
  assert.ok(eligibility.if.includes("inputs.operation != 'frontend-config-generate'"));
  assert.ok(eligibility.if.includes("inputs.operation != 'notes-resend'"));
  assert.ok(eligibility.if.includes('inputs.prepare_release_notes_package != true'));
  assert.deepEqual(eligibility.permissions, { contents: 'read', actions: 'read', statuses: 'write' });
  assert.equal(eligibility.steps.find((step) => step.name === 'Download this DEV attempt result').with.name,
    'lwc-result-development-${{ github.run_id }}-${{ github.run_attempt }}');
  const diagnostic = deployDev.jobs['auth-image-diagnostic'];
  for (const condition of [
    "inputs.operation == 'diagnose-auth-image'", 'inputs.prepare_release_notes_package != true', "github.ref == 'refs/heads/develop'",
    "inputs.components == 'auth'", "inputs.release_tag == 'diagnostic-36992147920'",
    "inputs.artifact_id == 'diagnostic-no-receipt'", "inputs.dev_artifact_id == ''",
  ]) assert.ok(diagnostic.if.includes(condition), `missing diagnostic constraint: ${condition}`);
  assert.equal(diagnostic.uses, './.github/workflows/cd-auth-image-diagnostic.yml');
  assert.equal(diagnostic.secrets, 'inherit');
  assert.equal(diagnostic.env, undefined);
  assert.doesNotMatch(JSON.stringify(diagnostic), /GH_TOKEN|VERCEL_TOKEN/);
  assert.deepEqual(diagnostic.permissions, { contents: 'read', actions: 'read', 'id-token': 'write' });
  assert.deepEqual(diagnostic.with, { source_sha: '${{ github.sha }}' });
  const generator = parseYaml(await workflow('generate-frontend-config.yml'));
  assert.deepEqual(Object.keys(generator.on), ['workflow_call', 'workflow_dispatch']);
  assert.deepEqual(generator.on.workflow_call.inputs.environment, { required: true, type: 'string' });
  assert.deepEqual(generator.on.workflow_dispatch.inputs.environment.options, ['dev', 'prod']);
  assert.deepEqual(generator.permissions, { contents: 'read' });
  assert.doesNotMatch(JSON.stringify(generator), /google-github-actions\/auth|id-token|gcloud storage/i);
  assert.match(JSON.stringify(generator), /CONFIG_TARGET=frontend/);
  const recovery = parseYaml(await workflow('recover-deployment.yml'));
  assert.deepEqual(recovery.on.workflow_dispatch.inputs.operation.options, ['rollback', 'reactivate', 'deploy', 'tag', 'readback', 'diagnose-auth-image']);
  assert.equal(recovery.jobs.recovery.uses, './.github/workflows/cd.yml');
  assert.equal(recovery.jobs.recovery.if, "inputs.operation != 'diagnose-auth-image'");
  assert.deepEqual(recovery.jobs.recovery.with, {
    environment: '${{ inputs.environment }}', source_sha: '${{ inputs.source_sha }}',
    executor_sha: '${{ github.sha }}',
    components: '${{ inputs.components }}', release_tag: '${{ inputs.release_tag }}',
    release_source_mode: '${{ inputs.release_source_mode }}',
    operation: '${{ inputs.operation }}', artifact_id: '${{ inputs.artifact_id }}',
    rejection_artifact_id: '${{ inputs.rejection_artifact_id }}',
  });
  const diagnosticRecovery = recovery.jobs['auth-image-diagnostic'];
  assert.match(diagnosticRecovery.if, /inputs\.operation == 'diagnose-auth-image'/);
  for (const condition of [
    "github.ref == 'refs/heads/develop'", "inputs.environment == 'development'",
    'inputs.source_sha == github.sha', "inputs.components == 'auth'",
    "inputs.release_tag == 'diagnostic-36992147920'",
    "inputs.artifact_id == 'diagnostic-no-receipt'",
  ]) assert.ok(diagnosticRecovery.if.includes(condition), `missing diagnostic constraint: ${condition}`);
  assert.equal(diagnosticRecovery.uses, './.github/workflows/cd-auth-image-diagnostic.yml');
  assert.deepEqual(diagnosticRecovery.permissions, { contents: 'read', actions: 'read', 'id-token': 'write' });
  assert.deepEqual(diagnosticRecovery.with, { source_sha: '${{ inputs.source_sha }}' });
  const diagnosticWorkflow = parseYaml(await workflow('cd-auth-image-diagnostic.yml'));
  assert.deepEqual(Object.keys(diagnosticWorkflow.on.workflow_call.inputs), ['source_sha']);
  assert.deepEqual(diagnosticWorkflow.on.workflow_call.inputs.source_sha, { required: true, type: 'string' });
  assert.deepEqual(Object.keys(diagnosticWorkflow.jobs), ['auth-image-diagnostic']);
  assert.deepEqual(diagnosticWorkflow.permissions, { contents: 'read', actions: 'read', 'id-token': 'write' });
  const standalone = diagnosticWorkflow.jobs['auth-image-diagnostic'];
  assert.equal(standalone.if, "github.ref == 'refs/heads/develop' && inputs.source_sha == github.sha");
  assert.deepEqual(standalone.permissions, { contents: 'read', actions: 'read', 'id-token': 'write' });
  assert.deepEqual(standalone.with, undefined);
  assert.equal(standalone.env.TARGET, 'development');
  assert.equal(standalone.env.COMPONENTS, 'auth');
  assert.equal(standalone.env.OPERATION, 'diagnose-auth-image');
  assert.equal(standalone.env.RELEASE_TAG, 'diagnostic-36992147920');
  assert.equal(standalone.env.ARTIFACT_ID, 'diagnostic-no-receipt');
  assert.equal(standalone.env.REUSE_ID, 'diagnostic-no-receipt');
  assert.equal(standalone.env.DEV_ID, '');
  assert.doesNotMatch(JSON.stringify(standalone), /GH_TOKEN|VERCEL_TOKEN|VERCEL_PROJECT_ID|VERCEL_TEAM_ID|artifacts\.cjs|checkpoint/i);
  assert.doesNotMatch(JSON.stringify(standalone.steps), /artifacts\.cjs|checkpoint|receipt/i);
  const permissionRank = { none: 0, read: 1, write: 2 };
  for (const call of [diagnostic, diagnosticRecovery]) {
    assert.equal(call.uses, './.github/workflows/cd-auth-image-diagnostic.yml');
    for (const [scopeName, scope] of [
      ['workflow', diagnosticWorkflow.permissions],
      ...Object.entries(diagnosticWorkflow.jobs).map(([name, value]) => [name, value.permissions]),
    ]) {
      for (const [permission, level] of Object.entries(scope)) {
        const ceiling = call.permissions[permission] ?? 'none';
        assert.ok(permissionRank[level] <= permissionRank[ceiling], `${scopeName} requests ${level} ${permission} beyond caller ${ceiling}`);
      }
    }
  }
});

test('DEV provisioning uses the existing auth identity and preserves hidden evidence', async () => {
  const source = await workflow('provision-exportjob-dev.yml');
  const provision = parseYaml(source).jobs.provision;
  const auth = provision.steps.find((step) => step.uses?.startsWith('google-github-actions/auth@'));
  const evidence = provision.steps.find((step) => step.uses?.startsWith('actions/upload-artifact@'));
  assert.equal(auth.with.workload_identity_provider, '${{ secrets.WIF_PROVIDER }}');
  assert.equal(auth.with.service_account, '${{ secrets.WIF_SERVICE_ACCOUNT }}');
  assert.equal(evidence.with['include-hidden-files'], true);
  assert.equal(evidence.with['retention-days'], 90);
  assert.match(source, /if: github\.ref == 'refs\/heads\/develop'/);
  assert.doesNotMatch(source, /concurrency:/);
  assert.doesNotMatch(source, /refs\/heads\/main|production\.yaml|run jobs execute/);
});

test('shared engine has one approval and one serialized runtime authority', async () => {
  const parsed = parseYaml(await workflow('cd.yml'));
  assert.deepEqual(Object.keys(parsed.jobs), ['query-isolation', 'release', 'notes-resend', 'pipeline-config-only', 'frontend-config-only']);
  assert.deepEqual(parsed.jobs['query-isolation'].permissions, { contents: 'read', actions: 'read' });
  assert.doesNotMatch(JSON.stringify(parsed.jobs['query-isolation']), /secrets\.|google-github-actions|id-token|upload-artifact/);
  assert.equal(parsed.concurrency.group, 'lwc-engine-${{ inputs.environment }}');
  assert.equal(parsed.concurrency['cancel-in-progress'], false);
  const job = parsed.jobs.release;
  assert.deepEqual(parsed.on.workflow_call.inputs.executor_sha, { required: true, type: 'string' });
  assert.deepEqual(parsed.on.workflow_call.inputs.force, { type: 'boolean', default: false });
  assert.deepEqual(parsed.on.workflow_call.inputs.auth_schema_version, {
    required: false,
    type: 'string',
    default: '4',
    description: 'Auth runtime input schema; schema 3 is limited to independent Auth-only DEV/Production or BFF-only DEV staging with a retained schema-3 Auth receipt',
  });
  assert.equal(parsed.jobs.release.env.EXECUTOR_SHA, '${{ inputs.executor_sha }}');
  assert.equal(parsed.jobs.release.env.FORCE, '${{ inputs.force }}');
  assert.equal(job.if, "inputs.operation != 'diagnose-auth-image' && inputs.operation != 'config-only' && inputs.operation != 'frontend-config-only' && inputs.operation != 'notes-resend' && !startsWith(inputs.operation, 'query-isolation-')");
  assert.equal(parsed.jobs['pipeline-config-only'].if, "inputs.operation == 'config-only'");
  assert.equal(parsed.jobs['pipeline-config-only'].permissions['id-token'], 'write');
  const frontend = parsed.jobs['frontend-config-only'];
  assert.equal(frontend.if, "inputs.operation == 'frontend-config-only'");
  assert.deepEqual(frontend.permissions, { contents: 'read', actions: 'read', 'id-token': 'write' });
  const frontendNames = frontend.steps.map((step) => step.name ?? step.uses ?? '');
  assert.ok(frontendNames.indexOf('Inspect exact selected artifact and successful generator run') < frontendNames.indexOf('Download exact artifact ID from its generation run'));
  assert.ok(frontendNames.indexOf('Validate selected artifact metadata and public JSON bytes') < frontendNames.findIndex((name) => name.startsWith('google-github-actions/auth@')));
  assert.ok(frontendNames.findIndex((name) => name.startsWith('google-github-actions/auth@')) < frontendNames.indexOf('Publish only the selected public config and verify exact readback'));
  assert.equal(frontend.steps.find((step) => step.uses?.startsWith('actions/download-artifact@')).with['artifact-ids'], '${{ inputs.frontend_config_artifact_id }}');
  assert.equal(frontend.steps.find((step) => step.uses?.startsWith('actions/download-artifact@')).with['run-id'], '${{ steps.inspect.outputs.run_id }}');
  assert.equal(frontend.steps.some((step) => /make |vercel build/.test(step.run ?? '')), false);
  assert.equal(frontend.steps.some((step) => step.uses === './.github/actions/deployment-engine'), false);
  assert.doesNotMatch(JSON.stringify(frontend), /VERCEL_TOKEN|VERCEL_PROJECT_ID|VERCEL_TEAM_ID/);
  assert.equal(job.environment, "${{ inputs.environment == 'production' && 'Production' || 'Development' }}");
  const steps = job.steps;
  const prepare = steps.findIndex(step => step.with?.operation === 'prepare');
  const barrier = steps.findIndex(step => step.id === 'ready');
  const runtimeAuthorities = Object.entries(parsed.jobs).flatMap(([jobName, candidate]) =>
    candidate.steps.flatMap((step, index) => step.with?.operation === 'runtime' ? [{ jobName, index, step }] : []));
  assert.equal(runtimeAuthorities.length, 1);
  assert.equal(runtimeAuthorities[0].jobName, 'release');
  assert.equal(runtimeAuthorities[0].step.uses, './.github/actions/deployment-engine');
  const runtime = runtimeAuthorities[0].index;
  assert.ok(prepare >= 0 && prepare < barrier && barrier < runtime);
  const resumeSource = steps.find(step => step.name === 'Validate retained Stage 1 source input');
  assert.equal(resumeSource.if, "inputs.operation == 'release' && inputs.environment == 'development' && inputs.source_sha != github.sha");
  assert.equal(resumeSource.env.ARTIFACT_ID, '${{ inputs.artifact_id }}');
  assert.match(resumeSource.run, /test -n \"\$ARTIFACT_ID\"/);
  assert.equal(job.env.SOURCE, '${{ inputs.source_sha }}');
  assert.equal(job.env.EXECUTOR_SHA, '${{ inputs.executor_sha }}');
  assert.equal(steps[prepare].if, "inputs.operation == 'release'");
  assert.equal(steps[prepare].with['auth-schema-version'], '${{ inputs.auth_schema_version }}');
  const preflight = steps.find(step => step.with?.operation === 'auth-preflight');
  assert.equal(preflight.with['auth-schema-version'], '${{ inputs.auth_schema_version }}');
  const action = parseYaml(await readFile(join(repoRoot, '.github/actions/deployment-engine/action.yml'), 'utf8'));
  assert.deepEqual(action.inputs['auth-schema-version'], {
    required: false,
    default: '',
    description: 'Optional Auth runtime input schema pinned during initial admission',
  });
  assert.equal(steps.find(step => step.uses?.startsWith('actions/checkout@')).with.ref, '${{ inputs.executor_sha }}');
  assert.equal(steps[runtime].uses, './.github/actions/deployment-engine');
  assert.equal(job.permissions.contents, 'write');
  assert.equal(job.permissions['id-token'], 'write');
});

test('frontend CI runs the receipt and exact config artifact contract tests in its existing test job', async () => {
  const ci = parseYaml(await workflow('ci.yml'));
  const testJob = ci.jobs.test;
  assert.equal(testJob.name, 'frontend-test');
  const contractStep = testJob.steps.find((step) => step.name === 'Validate Frontend receipt and artifact handoff contracts');
  assert.ok(contractStep);
  assert.match(contractStep.run, /python3 \.\.\/\.\.\/scripts\/test_frontend_build_config\.py/);
  assert.match(contractStep.run, /python3 \.\.\/\.\.\/scripts\/test_frontend_config_artifacts\.py/);
});

test('Notes resend has exact workflow inputs, a no-deploy authority, and retained recovery evidence', async () => {
  const parsed = parseYaml(await workflow('cd.yml'));
  const inputs = parsed.on.workflow_call.inputs;
  assert.deepEqual(inputs.release_notes_artifact_id, {
    required: false,
    type: 'string',
    default: '',
    description: 'Exact retained TPM-authored private Release Notes package artifact ID',
  });
  assert.deepEqual(inputs.release_notes_result_artifact_id, {
    required: false,
    type: 'string',
    default: '',
    description: 'Exact retained deployment result artifact ID for an independent Notes resend',
  });
  assert.deepEqual(inputs.release_notes_action, {
    required: false,
    type: 'string',
    default: 'run',
    description: 'Explicit Owner disposition; run/retry performs Notes work, while skip/stop in notes-resend records a no-deploy choice',
  });
  assert.deepEqual(inputs.release_notes_operation, {
    required: false,
    type: 'string',
    default: 'release',
    description: 'Original retained operation identity used only by Notes resend',
  });
  const job = parsed.jobs['notes-resend'];
  assert.equal(job.if, "inputs.operation == 'notes-resend'");
  assert.equal(job.environment, parsed.jobs.release.environment);
  assert.deepEqual(job.permissions, { contents: 'read', actions: 'read', 'id-token': 'write' });
  assert.equal(job.env.RELEASE_NOTES_ARTIFACT_ID, '$' + '{{ inputs.release_notes_artifact_id }}');
  assert.equal(job.env.RELEASE_NOTES_RESULT_ARTIFACT_ID, '$' + '{{ inputs.release_notes_result_artifact_id }}');
  assert.equal(job.env.RELEASE_NOTES_ACTION, '$' + '{{ inputs.release_notes_action }}');
  assert.equal(job.env.RELEASE_NOTES_OPERATION, '$' + '{{ inputs.release_notes_operation }}');
  assert.equal(Object.hasOwn(job, 'needs'), false);
  assert.equal(job.steps.some((step) => step.uses === './.github/actions/deployment-engine'), false);
  const steps = job.steps;
  const upload = steps.find((step) => step.name === 'Retain independent Notes resend evidence');
  assert.ok(upload);
  assert.equal(upload.if, 'always()');
  assert.equal(upload.with['retention-days'], 90);
  assert.equal(upload.with['if-no-files-found'], 'warn');
  const runnerTemp = String.fromCharCode(36) + '{{ runner.temp }}';
  assert.equal(upload.with.path, runnerTemp + '/release');
  const auth = steps.find((step) => step.uses?.startsWith('google-github-actions/auth@'));
  assert.equal(auth.if, "inputs.release_notes_action == 'run' || inputs.release_notes_action == 'retry'");
  const packageInspection = steps.find((step) => step.name === 'Inspect exact TPM Release Notes artifact');
  assert.ok(packageInspection.run.includes('validate-resend-package-artifact'));
  assert.ok(packageInspection.run.includes('--result-artifact-id "$RELEASE_NOTES_RESULT_ARTIFACT_ID"'));
  const packageDownload = steps.find((step) => step.name === 'Download exact TPM Release Notes artifact');
  assert.equal(packageDownload.with['run-id'], '${{ steps.notes-package.outputs.run_id }}');
  const resend = steps.find((step) => step.name === 'Resend Notes without product deployment');
  assert.equal(resend.env.NOTES_ARTIFACT_NAME, '${{ steps.notes-package.outputs.artifact_name }}');
  assert.equal(resend.env.NOTES_PACKAGE_RUN_ID, '${{ steps.notes-package.outputs.package_run_id }}');
  assert.equal(resend.env.NOTES_PACKAGE_RUN_ATTEMPT, '${{ steps.notes-package.outputs.package_run_attempt }}');
  assert.ok(resend.run.includes('--artifact-name "$NOTES_ARTIFACT_NAME"'));
  assert.ok(resend.run.includes('--package-run-id "$NOTES_PACKAGE_RUN_ID"'));
  assert.ok(resend.run.includes('--package-run-attempt "$NOTES_PACKAGE_RUN_ATTEMPT"'));
  for (const name of ['Record explicit Notes skip without product deployment',
    'Record explicit Notes stop without product deployment']) {
    assert.ok(steps.some((step) => step.name === name));
  }
});

test('ready and result artifacts have bounded retention and always retain failure evidence', async () => {
  const parsed = parseYaml(await workflow('cd.yml'));
  const uploads = parsed.jobs.release.steps.filter(step => step.uses?.startsWith('actions/upload-artifact@'));
  assert.equal(uploads.length, 2);
  const runnerTemp = String.fromCharCode(36) + '{{ runner.temp }}';
  assert.equal(uploads[0].with['retention-days'], 90);
  assert.deepEqual(uploads[0].with.path.split(String.fromCharCode(10)).filter(Boolean), [runnerTemp + '/release']);
  assert.equal(uploads[1].with['retention-days'], 90);
  assert.equal(uploads[1].with.path, runnerTemp + '/release');
  assert.equal(uploads[1].if, 'always()');
  const adapter = await readFile(join(repoRoot, 'deploy/engine/providers.py'), 'utf8');
  assert.match(adapter, /'--prebuilt'/);
  assert.match(adapter, /'--prod', '--skip-domain'/);
  assert.match(adapter, /'--target=preview'/);
  const prepare = adapter.slice(adapter.indexOf('    def prepare('), adapter.indexOf('    def usable('));
  assert.doesNotMatch(prepare, /'deploy'|'aliases'/);
});

test('all shared run blocks are shell-valid and production consumes, not rebuilds, cloud images', async () => {
  const text = await workflow('cd.yml');
  const parsed = parseYaml(text);
  const runs = collectRunBlocks(parsed);
  assert.ok(runs.length > 0);
  for (const run of runs) {
    const checked = run.replace(/\$\{\{[\s\S]*?\}\}/g, 'workflow-expression');
    const result = spawnSync('bash', ['-n'], { input: checked, encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
  }
  const engine = await readFile(join(repoRoot, 'deploy/engine/engine.py'), 'utf8');
  assert.match(engine, /explicit-dev-provenance-required/);
  assert.match(engine, /dev-source-config-incompatible/);
});
