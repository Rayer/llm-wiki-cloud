"""LWC-500 admission/recovery contracts. No live transport or CLI bootstrap.

The canonical Actions branch deliberately stops UNKNOWN until reviewed provider
capabilities exist. Injected providers below are exercised only by synthetic tests.
"""
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from contextlib import closing, contextmanager

from support import Breakpoint, digest, read, write

PARENT = 'projects/llm-wiki-cloud/locations/asia-east1'
SERVICES = tuple(PARENT + '/services/lwc-q500-' + arm for arm in ('df1', 'df3'))
OPERATIONS = ('prepare', 'apply', 'recover')
CAPABILITIES = ('authoritative_identity', 'create_ownership', 'uid_etag_delete',
                'private_receipts', 'atomic_budget', 'cloud_cost_bound', 'product_revocation')
DESIGN = '1c54d8aca37082e60474d1cb2754458e742b548428bdd060e677bc7014d13b5a'


def need(ok, reason):
    if not ok:
        raise Breakpoint('query-isolation-' + reason, 'unknown', False,
                         'retain-evidence-and-handoff')


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def authority(value):
    """Only the canonical job / trusted adapter may supply this projection."""
    need(value.get('repository') == 'Rayer/llm-wiki-cloud' and
         value.get('ref') == 'refs/heads/develop' and value.get('ref_protected') is True and
         value.get('environment') == 'Development' and value.get('actions') is True,
         'authority')
    for key in ('repository_id', 'project_number', 'run_id', 'run_attempt'):
        need(re.fullmatch(r'[1-9][0-9]*', str(value.get(key, ''))) is not None, key)
    need(value.get('project_id') == 'llm-wiki-cloud' and value.get('region') == 'asia-east1',
         'parent')
    for key in ('source_sha', 'executor_sha'):
        need(re.fullmatch(r'[0-9a-f]{40}', value.get(key, '')) is not None, key)
    need(value.get('operator') == 'Rayer', 'operator')
    for key in ('wif_subject', 'runtime', 'caller', 'qa_actor', 'issuer', 'audience'):
        need(nonempty(value.get(key)), key)
    need(value['wif_subject'].startswith('principal://iam.googleapis.com/projects/' +
         str(value['project_number']) + '/locations/global/workloadIdentityPools/') and
         '/subject/' in value['wif_subject'] and
         value.get('wif_repository_ref_environment_verified') is True,
         'wif-subject')
    need(re.fullmatch(r'[a-z][a-z0-9-]+@llm-wiki-cloud\.iam\.gserviceaccount\.com',
                      value['runtime']) is not None and value['runtime'] not in {
                          'lwc-bff-dev@llm-wiki-cloud.iam.gserviceaccount.com',
                          'lwc-auth-dev@llm-wiki-cloud.iam.gserviceaccount.com',
                          'lwc-pipeline-dev@llm-wiki-cloud.iam.gserviceaccount.com'}, 'runtime')
    need(value['caller'] not in ('allUsers', 'allAuthenticatedUsers') and
         value.get('caller_verified') is True and value.get('issuer_audience_verified') is True,
         'caller')


def shared_snapshot(snapshot):
    need(set(snapshot) == {'uid', 'revision', 'traffic', 'image', 'config_digest', 'alias'},
         'shared-prestate-shape')
    need(all(nonempty(snapshot[k]) for k in ('uid', 'revision', 'image', 'config_digest', 'alias'))
         and snapshot['alias'] == 'wiki.dev.rayer.idv.tw' and bool(snapshot['traffic']),
         'shared-prestate-incomplete')


def request_contract(request):
    need(set(request) == {'services', 'image', 'configs', 'data', 'budget', 'allowed_actions',
                          'question_ids', 'manifest_digest', 'deadline'}, 'request-shape')
    need(request['services'] == list(SERVICES) and
         request['allowed_actions'] == ['create', 'observe', 'delete-owned'], 'target-or-operation')
    need(re.fullmatch(r'asia-east1-docker\.pkg\.dev/llm-wiki-cloud/cloud-run-images/[a-z0-9-]+@sha256:[0-9a-f]{64}',
                      request['image']) is not None, 'immutable-image')
    configs = copy.deepcopy(request['configs'])
    need(len(configs) == 2, 'config-count')
    for df, config in zip((1, 3), configs):
        need(set(config) == {'revision', 'file_digest', 'seal_receipt', 'projection'} and
             sha(config['file_digest']) and nonempty(config['revision']) and
             nonempty(config['seal_receipt']), 'sealed-config')
        projection = config['projection']
        need(projection.get('K') == 24 and projection.get('N') == 3 and
             projection.get('rare_df') == df, 'config-arm')
        projection.pop('rare_df')
    need(configs[0]['projection'] == configs[1]['projection'], 'non-df-config-difference')
    data = request['data']
    need(set(data) == {'project', 'generation', 'corpus', 'id_map', 'citation_map', 'scope'} and
         all(nonempty(data[k]) for k in ('project', 'generation', 'scope')) and
         all(sha(data[k]) for k in ('corpus', 'id_map', 'citation_map')), 'published-data')
    ids = request['question_ids']
    need(len(ids) == 12 and len(set(ids)) == 12 and all(nonempty(x) for x in ids) and
         sha(request['manifest_digest']), 'planned-denominator')
    budget = request['budget']
    # Proposed numbers confer no authority. No default approval/prices/TTL.
    need(budget.get('approved') is True and sha(budget.get('price_evidence')) and
         sha(budget.get('cloud_bound_evidence')) and budget.get('bounded_residual_storage') is True and
         budget.get('bounded_build_cleanup_egress') is True, 'unapproved-cost-bound')
    for key, maximum in (('calls', 96), ('input', 442368), ('output', 73728),
                         ('provider_micro_usd', 5000000), ('cloud_micro_usd', 5000000)):
        need(type(budget.get(key)) is int and 0 < budget[key] <= maximum, 'budget-' + key)
    need(type(request['deadline']) is int and request['deadline'] > 0, 'deadline')


def validate(plan, actor, provider, now, *, recovery=False):
    authority(actor)
    content = {k: v for k, v in plan.items() if k != 'digest'}
    need(plan.get('digest') == digest(content), 'plan-integrity')
    need(set(content) == {'schema', 'design', 'authority', 'request', 'shared', 'prestate',
                          'capabilities', 'admission'}, 'plan-shape')
    need(plan['schema'] == 1 and plan['design'] == DESIGN and plan['authority'] == actor,
         'plan-authority-binding')
    request_contract(plan['request'])
    need(recovery or now < plan['request']['deadline'], 'expired')
    need(provider.identity() == actor, 'effective-identity')
    need(provider.verify_inputs(plan['request']) is True, 'source-config-data-identity')
    need(plan['admission'] == 'READY' and all(provider.capabilities().get(k) is True and
         plan['capabilities'].get(k) is True for k in CAPABILITIES), 'capabilities-unverified')
    shared_snapshot(plan['shared'])
    need(set(plan['prestate']) == set(SERVICES) and all(
        row == {'authoritative_absent': True} for row in plan['prestate'].values()), 'prestate')


def prepare(actor, request, provider, now):
    authority(actor)
    request_contract(request)
    need(now < request['deadline'] and provider.identity() == actor and
         provider.verify_inputs(request) is True, 'prepare-identity')
    shared = provider.shared()
    shared_snapshot(shared)
    prestate = {}
    for name in SERVICES:
        need(provider.observe(name) == {'authoritative_absent': True}, 'not-authoritatively-absent')
        prestate[name] = {'authoritative_absent': True}
    need(provider.shared() == shared, 'prepare-shared-drift')
    capabilities = provider.capabilities()
    plan = {'schema': 1, 'design': DESIGN, 'authority': copy.deepcopy(actor),
            'request': copy.deepcopy(request), 'shared': copy.deepcopy(shared),
            'prestate': prestate, 'capabilities': capabilities,
            'admission': 'READY' if all(capabilities.get(k) is True for k in CAPABILITIES) else 'HOLD'}
    plan['digest'] = digest(plan)
    return plan


class Journal:
    """Existing CD private atomic writer + local lock; no remote store claim."""
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def locked(self, plan):
        with (self.directory / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.directory / 'checkpoint.json'
            state = read(path) if path.exists() else {'plan': plan['digest'], 'services': {}, 'events': []}
            need(state.get('plan') == plan['digest'], 'checkpoint-plan')
            def save():
                write(path, state)
                os.chmod(path, 0o600)
            yield state, save


def owned(record, plan, name, intent):
    need(isinstance(record, dict) and record.get('name') == name and
         record.get('plan') == plan['digest'] and record.get('intent') == intent and
         record.get('creator') == plan['authority']['wif_subject'] and
         record.get('ownership_authority') == 'provider-operation-or-audit' and
         all(nonempty(record.get(k)) for k in ('uid', 'etag', 'operation')),
         'ownership-unverified')
    arm = SERVICES.index(name)
    need(record.get('image') == plan['request']['image'] and
         record.get('config') == plan['request']['configs'][arm]['file_digest'] and
         record.get('data') == plan['request']['data'] and
         record.get('runtime') == plan['authority']['runtime'] and
         record.get('caller') == plan['authority']['caller'] and
         record.get('public_aliases') == [] and record.get('ready') is True,
         'owned-resource-configuration')


def shared_guard(plan, provider, state, save, stage):
    post = provider.shared()
    state['events'].append({'stage': stage, 'shared_pre': plan['shared'], 'shared_post': post,
                            'independent_drift_review': post != plan['shared']})
    save()
    need(post == plan['shared'], 'shared-drift')


def apply(plan, actor, provider, journal, now):
    validate(plan, actor, provider, now)
    with journal.locked(plan) as (state, save):
        for name in SERVICES:
            shared_guard(plan, provider, state, save, 'before-create')
            row = state['services'].get(name)
            if row is None:
                need(provider.observe(name) == {'authoritative_absent': True}, 'create-race')
                intent = digest({'plan': plan['digest'], 'attempt': actor['run_attempt'], 'name': name})
                row = {'intent': intent, 'status': 'create-unconfirmed'}
                state['services'][name] = row
                save()  # immutable intent precedes send, even if response is lost
                try:
                    record = provider.create(name, plan, intent)
                except Exception:
                    state['events'].append({'name': name, 'outcome': 'create-unknown'})
                    save()
                    need(False, 'create-unconfirmed')
            else:
                need(row['status'] != 'deleted', 'cannot-recreate-deleted-arm')
                # Never retry create, claim labels, or fall back to the name.
                retained = row.get('record') or ({'operation': row['pending_operation']}
                                               if row.get('pending_operation') else None)
                record = provider.reconcile(name, row['intent'], retained)
            if isinstance(record, dict) and nonempty(record.get('operation')):
                # Retain an acknowledged LRO even before readiness/UID is known.
                row['pending_operation'] = record['operation']
                save()
            owned(record, plan, name, row['intent'])
            if row.get('record'):
                need(record['uid'] == row['record']['uid'] and
                     record['etag'] == row['record']['etag'], 'uid-or-etag-replaced')
            row.update(record=record, status='ready')
            save()
        shared_guard(plan, provider, state, save, 'after-apply')
        return copy.deepcopy(state)


def recover(plan, actor, provider, journal, revocation, now):
    validate(plan, actor, provider, now, recovery=True)
    # This read is independent of caller-supplied revocation events. A future
    # real adapter must attest the actual run's issuance, including absence.
    issuance = adapter_receipt(provider, 'grant_issuance', plan)
    need(isinstance(issuance, dict) and set(issuance) == {'plan', 'status', 'binding'} and
         issuance['plan'] == plan['digest'] and
         issuance['status'] in ('issued', 'verified-not-issued'), 'issuance-unknown')
    verification = {'plan': plan['digest'], 'status': issuance['status']}
    if issuance['status'] == 'issued':
        need(set(revocation) == {'binding', 'events'}, 'product-revocation-required')
        binding = issuance['binding']
        need(isinstance(binding, dict) and binding == revocation['binding'], 'issued-grant-mismatch')
        need(binding.get('plan') == plan['digest'] and binding.get('project') == plan['request']['data']['project'] and
             all(binding.get(k) == actor[k] for k in ('caller', 'issuer', 'audience')) and
             binding.get('actor') == actor['qa_actor'], 'grant-plan-binding')
        verification.update(verify_revocation(binding, revocation['events'], now))
    else:
        need(issuance['binding'] is None and revocation == {}, 'not-issued-conflict')
    cleanup_authority(plan, actor, provider, now)
    with journal.locked(plan) as (state, save):
        need('issuance_receipt' not in state or state['issuance_receipt'] == issuance,
             'issuance-receipt-changed')
        state['grant_verification'] = verification
        state['issuance_receipt'] = issuance
        save()
        need(all(row.get('record') is not None for row in state['services'].values()),
             'create-ownership-unresolved')
        # Adapter must prove each exact newly-owned binding/data operation and
        # preserve all preexisting grants/ACLs. Empty or partial lists fail shut.
        for kind in ('publisher_grant', 'invoker', 'wif_binding', 'runtime_iam', 'acl', 'synthetic_data'):
            cleanup_authority(plan, actor, provider, now)
            shared_guard(plan, provider, state, save, 'before-cleanup-' + kind)
            try:
                receipt = provider.cleanup(kind, plan)
            except Exception:
                state['events'].append({'stage': kind, 'outcome': 'cleanup-unknown'})
                save()
                need(False, 'cleanup-unconfirmed')
            state['events'].append(receipt)
            save()
            need(receipt.get('plan') == plan['digest'] and receipt.get('kind') == kind and
                 receipt.get('owned_only') is True and receipt.get('readback') == 'complete',
                 'cleanup-' + kind)
        for name in reversed(SERVICES):
            cleanup_authority(plan, actor, provider, now)
            shared_guard(plan, provider, state, save, 'before-delete')
            row = state['services'].get(name)
            if row is None:
                need(provider.observe(name) == {'authoritative_absent': True}, 'untracked-service')
                continue
            if row['status'] == 'deleted':
                need(provider.observe(name) == {'authoritative_absent': True}, 'post-delete-replacement')
                continue
            need(row.get('record') is not None, 'create-ownership-unresolved')
            if row['status'] == 'delete-unconfirmed':
                outcome = provider.reconcile_delete(row['delete_intent'], row.get('delete_operation'))
            else:
                current = provider.reconcile(name, row['intent'], row['record'])
                owned(current, plan, name, row['intent'])
                need(current['uid'] == row['record']['uid'] and
                     current['etag'] == row['record']['etag'], 'uid-or-etag-replaced')
                deletion = {'name': name, 'uid': current['uid'], 'etag': current['etag'],
                            'plan': plan['digest'], 'create_operation': current['operation']}
                row.update(status='delete-unconfirmed', delete_intent=deletion)
                save()
                try:
                    outcome = provider.delete_owned(deletion)  # MUST be provider-side conditional
                except Exception:
                    save()
                    need(False, 'delete-unconfirmed')
            if isinstance(outcome, dict) and nonempty(outcome.get('operation')):
                row['delete_operation'] = outcome['operation']
                save()
            need(outcome.get('terminal') is True and outcome.get('deleted_uid') == row['record']['uid'] and
                 nonempty(outcome.get('operation')) and provider.observe(name) == {'authoritative_absent': True},
                 'delete-terminal-unverified')
            row.update(status='deleted', delete_receipt=outcome)
            save()
        shared_guard(plan, provider, state, save, 'after-recover')
        return copy.deepcopy(state)


def adapter_receipt(provider, method, *args):
    reader = getattr(provider, method, None)
    need(callable(reader), method + '-unavailable')
    try:
        return reader(*args)
    except Exception:
        need(False, method + '-unknown')


def cleanup_authority(plan, actor, provider, now):
    receipt = adapter_receipt(provider, 'cleanup_authorization', plan, now)
    need(isinstance(receipt, dict) and
         set(receipt) == {'plan', 'operator', 'actions', 'issued', 'valid_until'} and
         receipt['plan'] == plan['digest'] and receipt['operator'] == actor['operator'] and
         receipt['actions'] == ['cleanup-owned', 'delete-owned'] and
         type(receipt['issued']) is int and type(receipt['valid_until']) is int and
         receipt['issued'] <= now < receipt['valid_until'], 'cleanup-authority-unknown')
    return receipt


def verify_revocation(binding, events, now):
    """Product-level denial while original authorization could still be used."""
    need(set(events) == {'usable', 'stop', 'revoke', 'probe'}, 'revocation-events')
    need(set(binding) == {'plan', 'grant', 'project', 'actor', 'caller', 'issuer', 'audience',
                          'route', 'scopes', 'issued', 'valid_until', 'auth_operator'}, 'grant-binding')
    need(binding['scopes'] == ['mcp:query', 'mcp:content:read'] and
         all(nonempty(binding[k]) for k in ('plan', 'grant', 'project', 'actor', 'caller',
                                          'issuer', 'audience', 'route', 'auth_operator')), 'grant-identity')
    usable, stop, revoke, probe = (events[k] for k in ('usable', 'stop', 'revoke', 'probe'))
    need(binding['issued'] <= usable['time'] < stop['time'] <= revoke['time'] < probe['time'] <= now and
         probe['time'] < min(binding['valid_until'], binding['issued'] + 3600), 'revocation-window')
    for event in (usable, revoke, probe):
        need(all(event.get(k) == binding[k] for k in ('grant', 'project', 'actor', 'caller',
                                                     'issuer', 'audience', 'route')) and
             event.get('identity_verified') is True, 'revocation-subject')
    need(usable.get('product') == 'allowed' and stop.get('new_tests_stopped') is True and
         revoke.get('authority_readback') == 'revoked' and revoke.get('refresh_residue') == 'none' and
         revoke.get('operator') == binding['auth_operator'] and
         probe.get('network') == 'allowed' and probe.get('product') == 'grant_revoked',
         'revocation-not-proven')
    return {'plan': binding['plan'], 'product_revocation_verified': True}


class Budget:
    """Synthetic/local transactional ledger; NOT a durable cross-job cloud cap.

    Reservations never refund unknown or completed sends. A repeated key never
    authorizes another send. Production needs a reviewed durable authority.
    """
    def __init__(self, path, plan):
        need(plan['digest'] == digest({k: v for k, v in plan.items() if k != 'digest'}), 'budget-plan-integrity')
        request_contract(plan['request'])
        self.path, self.plan = path, copy.deepcopy(plan)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY, plan TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS reservations (key TEXT PRIMARY KEY, calls INTEGER, inputs INTEGER, outputs INTEGER, cost INTEGER)')
            db.execute('INSERT OR IGNORE INTO meta VALUES (1, ?)', (plan['digest'],))
            need(db.execute('SELECT plan FROM meta WHERE id=1').fetchone()[0] == plan['digest'], 'budget-plan')

    def reserve(self, key, calls, price, now):
        need(now < self.plan['request']['deadline'], 'reservation-expired')
        need(nonempty(key) and calls and sha(price.get('evidence')) and price['evidence'] ==
             self.plan['request']['budget']['price_evidence'] and now < price.get('valid_until', 0),
             'price-unverified')
        need(type(price.get('input_rate')) is int and price['input_rate'] > 0 and
             type(price.get('output_rate')) is int and price['output_rate'] > 0, 'price-rate')
        total = [len(calls), 0, 0, 0]
        for call in calls:
            need(set(call) == {'arm', 'stage', 'input', 'output', 'reasoning_included', 'max_attempts'} and
                 call['arm'] in ('df1', 'df3') and call['stage'] in ('fast', 'heavy') and
                 call['max_attempts'] == 1 and call['reasoning_included'] is True, 'send-bound-unverified')
            limit = (2048, 512) if call['stage'] == 'fast' else (12288, 1536)
            need(type(call['input']) is int and type(call['output']) is int and
                 0 < call['input'] <= limit[0] and 0 < call['output'] <= limit[1], 'token-bound')
            total[1] += call['input']
            total[2] += call['output']
            total[3] += (call['input'] * price['input_rate'] + call['output'] * price['output_rate'] + 999999) // 1000000
        limits = self.plan['request']['budget']
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            need(not db.execute('SELECT 1 FROM reservations WHERE key=?', (key,)).fetchone(), 'send-already-reserved')
            used = db.execute('SELECT coalesce(sum(calls),0),coalesce(sum(inputs),0),coalesce(sum(outputs),0),coalesce(sum(cost),0) FROM reservations').fetchone()
            need(all(a + b <= limits[k] for a, b, k in zip(used, total,
                 ('calls', 'input', 'output', 'provider_micro_usd'))), 'budget-exhausted')
            db.execute('INSERT INTO reservations VALUES (?,?,?,?,?)', (key, *total))
        return dict(zip(('calls', 'input', 'output', 'maximum_micro_usd'), total))


def comparison(plan, receipts, resolve_private):
    """No public answer/expansion output; hash alone is not recoverability."""
    ids = plan['request']['question_ids']
    indexed, paired, failures = {}, True, 0
    for receipt in receipts:
        key = (receipt.get('question'), receipt.get('arm'))
        need(key[0] in ids and key[1] in ('df1', 'df3') and key not in indexed, 'receipt-key')
        need(receipt.get('plan') == plan['digest'] and nonempty(receipt.get('request_id')), 'receipt-plan')
        payload = resolve_private(receipt.get('private_locator'))
        need(isinstance(payload, dict) and set(payload) == {'answer', 'actual_expansion', 'normalized_plan',
             'candidates', 'pack', 'citations', 'models_routes_fallback', 'scores', 'usage', 'latency',
             'image', 'data', 'profile_prompt_packing_seed', 'error', 'request_id', 'question', 'arm',
             'plan', 'attempt', 'config'}, 'private-recoverability')
        need(all(payload.get(k) == receipt.get(k) for k in ('request_id', 'question', 'arm', 'plan')) and
             payload['attempt'] == plan['authority']['run_attempt'] and
             payload['config'] == plan['request']['configs'][('df1', 'df3').index(key[1])]['file_digest'],
             'receipt-request-config-binding')
        need(payload['image'] == plan['request']['image'] and payload['data'] == plan['request']['data'],
             'receipt-data-image')
        need(bool(payload['error']) or all(payload[k] is not None for k in ('answer', 'actual_expansion', 'normalized_plan',
             'pack', 'citations', 'models_routes_fallback', 'scores', 'usage', 'latency')), 'receipt-incomplete')
        if not payload['error']:
            need(isinstance(payload['answer'], str) and payload['answer'].strip() and
                 set(payload['models_routes_fallback']) == {'requested_expand', 'returned_expand',
                    'requested_synthesis', 'returned_synthesis', 'fast_route', 'heavy_route', 'fallback'} and
                 all(nonempty(payload['models_routes_fallback'][k]) for k in
                     ('requested_expand', 'returned_expand', 'requested_synthesis', 'returned_synthesis',
                      'fast_route', 'heavy_route')), 'model-route-metadata')
            need(set(payload['usage']) == {'input', 'output', 'reasoning'} and
                 all(type(v) is int and v >= 0 for v in payload['usage'].values()), 'usage')
            timing = payload['latency']
            need(set(timing) == {'start', 'end'} and all(type(v) in (int, float) for v in timing.values()) and
                 0 <= timing['start'] <= timing['end'], 'latency')
            need(set(payload['scores']) == {'necessary', 'counter', 'hard', 'wrong_citation', 'refusal',
                 'unsupported_positive', 'correctness'}, 'qa-score-fields')
        failures += bool(payload['error'])
        indexed[key] = payload
    for question in ids:
        left, right = (indexed.get((question, arm)) for arm in ('df1', 'df3'))
        if left is None or right is None:
            paired = False
            continue
        paired = paired and all(left[k] == right[k] for k in
                 ('actual_expansion', 'normalized_plan', 'models_routes_fallback', 'profile_prompt_packing_seed'))
    return {'planned_questions': len(ids), 'expected_receipts': len(ids) * 2,
            'observed_receipts': len(receipts), 'failures': failures,
            'classification': 'SAME_EXPANSION_MATERIAL_FOR_QA' if paired and not failures else
                              'END_TO_END_OBSERVATIONS_ONLY', 'winner': None}


def main():
    operation = sys.argv[1] if len(sys.argv) == 2 else ''
    try:
        need(operation in OPERATIONS and os.environ.get('GITHUB_ACTIONS') == 'true' and
             os.environ.get('GITHUB_REPOSITORY') == 'Rayer/llm-wiki-cloud' and
             os.environ.get('GITHUB_REF') == 'refs/heads/develop' and
             os.environ.get('GITHUB_REF_PROTECTED') == 'true' and
             os.environ.get('ISOLATION_ENVIRONMENT') == 'Development' and
             os.environ.get('EXECUTOR_SHA') == os.environ.get('GITHUB_SHA') and
             re.fullmatch(r'[0-9a-f]{40}', os.environ.get('EXECUTOR_SHA', '')) is not None and
             re.fullmatch(r'[0-9a-f]{40}', os.environ.get('SOURCE_SHA', '')) is not None,
             'canonical-actions-only')
        from providers import Providers
        # No auth, SDK, cloud invocation or substitution for missing evidence.
        need(all(Providers.query_isolation_capabilities().get(k) is True for k in CAPABILITIES),
             'live-capabilities-unavailable')
        need(False, 'live-transport-not-implemented')
    except Breakpoint as exc:
        print(json.dumps({'status': 'UNKNOWN', 'reason': exc.reason,
                          'operation': operation if operation in OPERATIONS else 'invalid',
                          'mutation_attempted': False, 'design': DESIGN}))
        return 2


if __name__ == '__main__':
    sys.exit(main())
