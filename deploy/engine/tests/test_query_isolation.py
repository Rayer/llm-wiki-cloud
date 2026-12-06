"""TEST ONLY: no SDK, network, credentials, real grant, data or Cloud service."""
from contextlib import closing
import concurrent.futures
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import sqlite3
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'deploy/engine'))
import query_isolation as q
from support import Breakpoint, digest, read


def fixture():
    actor = {'actions': True, 'repository': 'Rayer/llm-wiki-cloud', 'repository_id': '123',
             'ref': 'refs/heads/develop', 'ref_protected': True, 'environment': 'Development',
             'project_id': 'llm-wiki-cloud', 'project_number': '123456789', 'region': 'asia-east1',
             'source_sha': 'a' * 40, 'executor_sha': 'b' * 40, 'run_id': '123', 'run_attempt': '1',
             'operator': 'Rayer', 'wif_subject': 'principal://iam.googleapis.com/projects/123456789/locations/global/workloadIdentityPools/fixture/subject/repo:Rayer/llm-wiki-cloud:environment:Development',
             'wif_repository_ref_environment_verified': True,
             'runtime': 'synthetic-test-only@llm-wiki-cloud.iam.gserviceaccount.com',
             'caller': 'serviceAccount:synthetic-caller@example.invalid', 'qa_actor': 'synthetic-qa',
             'issuer': 'https://issuer.invalid', 'audience': 'synthetic-product',
             'caller_verified': True, 'issuer_audience_verified': True}
    projection = {'K': 24, 'N': 3, 'rare_df': 1, 'seed': 7, 'limit': 10, 'packing': 'fixture',
                  'model': 'FAKE_ONLY', 'route': 'FAKE_ONLY', 'prompt': 'fixture'}
    configs = [{'revision': 'fixture-df1', 'file_digest': '1' * 64,
                'seal_receipt': 'synthetic-seal-only', 'projection': projection},
               {'revision': 'fixture-df3', 'file_digest': '3' * 64,
                'seal_receipt': 'synthetic-seal-only', 'projection': dict(projection, rare_df=3)}]
    request = {'services': list(q.SERVICES), 'image': 'asia-east1-docker.pkg.dev/llm-wiki-cloud/cloud-run-images/fixture@sha256:' + 'a' * 64,
               'configs': configs, 'data': {'project': 'synthetic-project', 'generation': 'synthetic-generation',
               'corpus': 'c' * 64, 'id_map': 'd' * 64, 'citation_map': 'e' * 64, 'scope': 'fixture-scope'},
               'budget': {'approved': True, 'price_evidence': 'f' * 64, 'cloud_bound_evidence': 'b' * 64,
               'bounded_residual_storage': True, 'bounded_build_cleanup_egress': True, 'calls': 96,
               'input': 442368, 'output': 73728, 'provider_micro_usd': 5000000, 'cloud_micro_usd': 5000000},
               'allowed_actions': ['create', 'observe', 'delete-owned'], 'question_ids': ['q%02d' % i for i in range(1, 13)],
               'manifest_digest': '9' * 64, 'deadline': 9000}
    return actor, request


class FakeProvider:
    """Authoritative operations are simulated; this is not Cloud Run evidence."""
    def __init__(self, actor, request):
        self.actor, self.request = copy.deepcopy(actor), copy.deepcopy(request)
        self.resources, self.creates, self.deletes, self.cleaned = {}, [], [], []
        self.shared_state = {'uid': 'fixture-shared-uid', 'revision': 'fixture-shared-revision',
            'traffic': {'fixture-shared-revision': 100}, 'image': 'fixture-shared-image',
            'config_digest': 'fixture-df1', 'alias': 'wiki.dev.rayer.idv.tw'}
        self.caps = dict.fromkeys(q.CAPABILITIES, True)
        self.lose_create = self.lose_delete = self.concurrent_update = False
        self.audit_available, self.delete_results = True, {}
        self.drift_on_create = False
        self.pending_create = False
        self.issuance_status = 'issued'
        self.issuance_binding = None
        self.cleanup_grant = 'valid'

    def grant_issuance(self, plan):
        return {'plan': plan['digest'], 'status': self.issuance_status,
                'binding': copy.deepcopy(self.issuance_binding or revocation(plan)['binding'])
                           if self.issuance_status == 'issued' else None}

    def cleanup_authorization(self, plan, now):
        if self.cleanup_grant != 'valid':
            return self.cleanup_grant
        return {'plan': plan['digest'], 'operator': self.actor['operator'],
                'actions': ['cleanup-owned', 'delete-owned'], 'issued': 0, 'valid_until': 20000}

    def identity(self): return copy.deepcopy(self.actor)
    def verify_inputs(self, request): return request == self.request
    def capabilities(self): return copy.deepcopy(self.caps)
    def shared(self): return copy.deepcopy(self.shared_state)
    def observe(self, name):
        return copy.deepcopy(self.resources.get(name, {'authoritative_absent': True}))

    def create(self, name, plan, intent):
        self.creates.append(name)
        if name in self.resources:
            raise RuntimeError('synthetic already exists race')
        record = {'name': name, 'plan': plan['digest'], 'intent': intent, 'creator': self.actor['wif_subject'],
                  'ownership_authority': 'provider-operation-or-audit', 'uid': 'uid-' + str(len(self.creates)),
                  'etag': 'etag-1', 'operation': 'synthetic-create-op-' + str(len(self.creates)),
                  'image': plan['request']['image'], 'config': plan['request']['configs'][q.SERVICES.index(name)]['file_digest'],
                  'data': plan['request']['data'], 'runtime': self.actor['runtime'], 'caller': self.actor['caller'],
                  'public_aliases': [], 'ready': True}
        self.resources[name] = copy.deepcopy(record)
        if self.pending_create:
            self.pending_create = False
            return {'operation': record['operation'], 'ready': False}
        if self.drift_on_create:
            self.shared_state['revision'] = 'unrelated-synthetic-drift'
        if self.lose_create:
            self.lose_create = False
            raise TimeoutError('synthetic lost create response')
        return record

    def reconcile(self, name, intent, retained):
        if not self.audit_available and not (retained and retained.get('operation') ==
                                            self.resources.get(name, {}).get('operation')):
            return {'name': name, 'labels': {'plan': 'not-ownership-proof'}}
        return copy.deepcopy(self.resources.get(name, {}))

    def cleanup(self, kind, plan):
        self.cleaned.append(kind)
        return {'kind': kind, 'plan': plan['digest'], 'owned_only': True, 'readback': 'complete'}

    def delete_owned(self, deletion):
        self.deletes.append(copy.deepcopy(deletion))
        current = self.resources.get(deletion['name'], {})
        if self.concurrent_update:
            current['etag'] = 'concurrent-new-etag'
        if current.get('uid') != deletion['uid'] or current.get('etag') != deletion['etag']:
            raise RuntimeError('synthetic provider conditional rejection')
        del self.resources[deletion['name']]
        result = {'terminal': True, 'deleted_uid': deletion['uid'], 'operation': 'synthetic-delete-' + deletion['uid']}
        self.delete_results[digest(deletion)] = result
        if self.lose_delete:
            self.lose_delete = False
            raise TimeoutError('synthetic lost delete result')
        return result

    def reconcile_delete(self, deletion, operation):
        result = self.delete_results.get(digest(deletion), {'terminal': False})
        if not self.audit_available and (not operation or result.get('operation') != operation):
            return {'terminal': False}
        return result


def revocation(plan):
    a = plan['authority']
    binding = {'plan': plan['digest'], 'grant': 'synthetic-exact-grant',
               'project': plan['request']['data']['project'], 'actor': a['qa_actor'], 'caller': a['caller'],
               'issuer': a['issuer'], 'audience': a['audience'], 'route': 'same-fixture-product-path',
               'scopes': ['mcp:query', 'mcp:content:read'], 'issued': 0, 'valid_until': 3600,
               'auth_operator': 'synthetic-auth-operator'}
    common = {k: binding[k] for k in ('grant', 'project', 'actor', 'caller', 'issuer', 'audience', 'route')}
    events = {'usable': dict(common, time=1, identity_verified=True, product='allowed'),
              'stop': {'time': 2, 'new_tests_stopped': True},
              'revoke': dict(common, time=3, identity_verified=True, authority_readback='revoked',
                             refresh_residue='none', operator=binding['auth_operator']),
              'probe': dict(common, time=4, identity_verified=True, network='allowed', product='grant_revoked')}
    return {'binding': binding, 'events': events}


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.actor, self.request = fixture()
        self.provider = FakeProvider(self.actor, self.request)
        self.plan = q.prepare(self.actor, self.request, self.provider, 0)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = q.Journal(self.tmp.name)

    def test_hold1_independent_issuance_blocks_consistent_substitution(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        for field, replacement in [('grant', 'another-same-actor-project-grant'),
                                   ('route', 'another-route'), ('issued', -1), ('valid_until', 9999)]:
            rev = revocation(self.plan)
            rev['binding'][field] = replacement
            for event in rev['events'].values():
                if field in event:
                    event[field] = replacement
            with self.subTest(field=field), self.assertRaises(Breakpoint):
                q.recover(self.plan, self.actor, self.provider, self.journal, rev, 5)
        self.assertFalse(self.provider.cleaned or self.provider.deletes)

    def test_hold1_unknown_issuance_blocks_even_valid_looking_events(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.provider.issuance_status = 'unknown'
        with self.assertRaises(Breakpoint):
            q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertFalse(self.provider.cleaned or self.provider.deletes)

    def test_missing_adapter_receipts_remain_unknown(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        for method in ('grant_issuance', 'cleanup_authorization'):
            original = getattr(self.provider, method)
            setattr(self.provider, method, None)
            with self.subTest(method=method), self.assertRaises(Breakpoint):
                q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
            setattr(self.provider, method, original)
        self.assertFalse(self.provider.cleaned or self.provider.deletes)

    def test_hold1_verified_not_issued_recovers_without_revocation_events(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.provider.issuance_status = 'verified-not-issued'
        state = q.recover(self.plan, self.actor, self.provider, self.journal, {}, 5)
        self.assertEqual(state['grant_verification']['status'], 'verified-not-issued')
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        self.assertFalse(any('product_revocation_verified' in e for e in state['events']))

    def test_hold2_late_read_accepts_historical_denial_and_narrow_cleanup(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        state = q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 10000)
        self.assertTrue(state['grant_verification']['product_revocation_verified'])
        self.assertEqual(len(self.provider.deletes), 2)
        with self.assertRaises(Breakpoint):
            q.apply(self.plan, self.actor, self.provider, self.journal, 10000)

    def test_hold2_current_cleanup_authority_required(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        good = self.provider.cleanup_authorization(self.plan, 5)
        for bad in (None, dict(good, plan='other'), dict(good, valid_until=5),
                    dict(good, issued=6), dict(good, operator='other'),
                    dict(good, actions=good['actions'] + ['build', 'query', 'issue-grant'])):
            self.provider.cleanup_grant = bad
            with self.subTest(grant=bad), self.assertRaises(Breakpoint):
                q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertFalse(self.provider.cleaned or self.provider.deletes)

    def test_hold2_denial_must_be_inside_original_window(self):
        rev = revocation(self.plan)
        self.assertTrue(q.verify_revocation(**rev, now=10000)['product_revocation_verified'])
        for when in (3600, 3601):
            rev['events']['probe']['time'] = when
            with self.subTest(when=when), self.assertRaises(Breakpoint):
                q.verify_revocation(**rev, now=10000)

    def test_late_cleanup_cannot_renew_or_replace_resources(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.provider.cleanup_grant = None
        with self.assertRaises(Breakpoint):
            q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 10000)
        self.assertFalse(self.provider.cleaned or self.provider.deletes)
        self.provider.cleanup_grant = 'valid'
        record = self.provider.resources[q.SERVICES[1]]
        for field in ('uid', 'etag'):
            self.provider.resources[q.SERVICES[1]] = dict(record, **{field: 'replacement'})
            with self.subTest(field=field), self.assertRaises(Breakpoint):
                q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 10000)
        self.assertFalse(self.provider.deletes)
        self.assertEqual(len(self.provider.creates), 2)

    def test_hold3_reservation_deadline_before_at_after(self):
        ledger = q.Budget(str(Path(self.tmp.name) / 'deadline.db'), self.plan)
        calls = [dict(arm='df1', stage='fast', input=1, output=1,
                      reasoning_included=True, max_attempts=1)]
        price = dict(evidence='f' * 64, valid_until=20000, input_rate=1, output_rate=1)
        ledger.reserve('before', calls, price, 8999)
        for when in (9000, 9001):
            with self.subTest(when=when), self.assertRaises(Breakpoint):
                ledger.reserve(str(when), calls, price, when)
        with closing(sqlite3.connect(ledger.path)) as db:
            self.assertEqual(db.execute('SELECT key FROM reservations').fetchall(), [('before',)])

    def test_prepare_readonly_and_capability_hold(self):
        self.assertFalse(self.provider.creates or self.provider.deletes)
        self.provider.caps['uid_etag_delete'] = False
        held = q.prepare(self.actor, self.request, self.provider, 0)
        self.assertEqual(held['admission'], 'HOLD')
        with self.assertRaises(Breakpoint): q.apply(held, self.actor, self.provider, self.journal, 5)
        self.assertFalse(self.provider.creates)

    def test_each_stage_rejects_identity_target_source_and_operation_tampering(self):
        for field, value in [('environment', 'Production'), ('ref', 'refs/heads/main'), ('ref_protected', False),
                             ('project_number', '999'), ('region', 'us-east1'), ('operator', 'other'),
                             ('runtime', 'lwc-bff-dev@llm-wiki-cloud.iam.gserviceaccount.com'),
                             ('caller', 'allUsers'), ('executor_sha', 'c' * 40), ('source_sha', 'c' * 40)]:
            actor = dict(self.actor, **{field: value})
            for operation in ('prepare', 'apply', 'recover'):
                with self.subTest(field=field, stage=operation), self.assertRaises(Breakpoint):
                    if operation == 'prepare': q.prepare(actor, self.request, self.provider, 0)
                    elif operation == 'apply': q.apply(self.plan, actor, self.provider, self.journal, 5)
                    else: q.recover(self.plan, actor, self.provider, self.journal, revocation(self.plan), 5)
        for names in ([q.PARENT + '/services/llm-wiki-bff-dev', q.SERVICES[1]],
                      [q.PARENT + '/services/llm-wiki-auth-dev', q.SERVICES[1]],
                      list(q.SERVICES) + [q.PARENT + '/services/third'],
                      ['projects/elsewhere/locations/asia-east1/services/lwc-q500-df1', q.SERVICES[1]]):
            request = dict(self.request, services=names)
            with self.assertRaises(Breakpoint): q.prepare(self.actor, request, self.provider, 0)
            plan = copy.deepcopy(self.plan)
            plan['request'] = request
            plan['digest'] = digest({k: v for k, v in plan.items() if k != 'digest'})
            for operation in ('apply', 'recover'):
                with self.assertRaises(Breakpoint):
                    if operation == 'apply': q.apply(plan, self.actor, self.provider, self.journal, 5)
                    else: q.recover(plan, self.actor, self.provider, self.journal, revocation(plan), 5)
        self.assertFalse(self.provider.creates or self.provider.deletes)

    def test_same_image_data_and_only_df_config(self):
        for key, change in [('image', 'mutable:latest'), ('allowed_actions', ['update-shared']), ('override', True)]:
            request = copy.deepcopy(self.request)
            request[key] = change
            with self.assertRaises(Breakpoint): q.prepare(self.actor, request, self.provider, 0)
        request = copy.deepcopy(self.request)
        request['configs'][1]['projection']['model'] = 'other'
        with self.assertRaises(Breakpoint): q.prepare(self.actor, request, self.provider, 0)
        request = copy.deepcopy(self.request)
        request['data']['generation'] = 'other'
        with self.assertRaises(Breakpoint): q.prepare(self.actor, request, self.provider, 0)

    def test_lost_create_has_intent_and_resumes_without_resend(self):
        self.provider.lose_create = True
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        state = read(Path(self.tmp.name) / 'checkpoint.json')
        self.assertEqual(state['services'][q.SERVICES[0]]['status'], 'create-unconfirmed')
        self.assertEqual(len(self.provider.creates), 1)
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.assertEqual(self.provider.creates, list(q.SERVICES))

    def test_concurrent_apply_serializes_the_same_owned_attempt(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: q.apply(self.plan, self.actor, self.provider, self.journal, 5), range(2)))
        self.assertEqual(self.provider.creates, list(q.SERVICES))

    def test_pending_create_operation_is_retained_before_readiness(self):
        self.provider.pending_create = True
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        state = read(Path(self.tmp.name) / 'checkpoint.json')
        self.assertTrue(state['services'][q.SERVICES[0]]['pending_operation'])
        self.provider.audit_available = False
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.assertEqual(self.provider.creates, list(q.SERVICES))

    def test_unowned_or_unknown_create_never_claims_or_deletes(self):
        self.provider.lose_create = True
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.provider.audit_available = False
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertEqual(len(self.provider.creates), 1)
        self.assertFalse(self.provider.deletes)
        self.assertFalse(self.provider.cleaned)

    def test_existing_resource_or_concurrent_name_race_is_not_owned(self):
        self.provider.resources[q.SERVICES[0]] = {'uid': 'other-plan'}
        with self.assertRaises(Breakpoint): q.prepare(self.actor, self.request, self.provider, 0)
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.assertFalse(self.provider.creates or self.provider.deletes)

    def test_owned_ready_state_rejects_alias_and_configuration_drift(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        for key, value in [('public_aliases', ['public.invalid']), ('image', 'other-image'),
                           ('uid', 'replacement'), ('etag', 'new-etag')]:
            original = copy.deepcopy(self.provider.resources[q.SERVICES[0]])
            self.provider.resources[q.SERVICES[0]][key] = value
            with self.subTest(key=key), self.assertRaises(Breakpoint):
                q.apply(self.plan, self.actor, self.provider, self.journal, 5)
            self.provider.resources[q.SERVICES[0]] = original

    def test_shared_drift_is_retained_and_not_attributed_or_rolled_back(self):
        self.provider.drift_on_create = True
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        state = read(Path(self.tmp.name) / 'checkpoint.json')
        self.assertTrue(state['events'][-1]['independent_drift_review'])
        self.assertFalse(self.provider.deletes)
        self.assertEqual(self.provider.shared_state['revision'], 'unrelated-synthetic-drift')

    def test_conditional_delete_loss_resumes_original_operation(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.provider.lose_delete = True
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        state = q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        self.assertEqual(len(self.provider.deletes), 2)
        q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertEqual(len(self.provider.deletes), 2)

    def test_stale_etag_provider_rejects_and_unknown_is_not_retried(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.provider.concurrent_update = True
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.provider.concurrent_update = False
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertEqual(len(self.provider.deletes), 1)
        self.assertEqual(len(self.provider.resources), 2)

    def test_replaced_uid_and_external_delete_are_not_name_fallbacks(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        original = self.provider.resources[q.SERVICES[1]]
        self.provider.resources[q.SERVICES[1]] = dict(original, uid='replacement')
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        del self.provider.resources[q.SERVICES[1]]
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 5)
        self.assertFalse(self.provider.deletes)

    def test_oauth_failures_keep_verification_entry_and_do_not_cleanup(self):
        q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.assertTrue(q.verify_revocation(**revocation(self.plan), now=5)['product_revocation_verified'])
        mutations = [('probe', 'network', '403'), ('probe', 'product', 'expired'),
                     ('probe', 'identity_verified', False), ('probe', 'actor', 'other'),
                     ('probe', 'issuer', 'other'), ('probe', 'audience', 'other'),
                     ('revoke', 'grant', 'other-grant'), ('revoke', 'refresh_residue', 'unknown'),
                     ('revoke', 'authority_readback', 'unknown'), ('stop', 'new_tests_stopped', False)]
        for stage, field, value in mutations:
            rev = revocation(self.plan)
            rev['events'][stage][field] = value
            with self.subTest(stage=stage, field=field), self.assertRaises(Breakpoint):
                q.recover(self.plan, self.actor, self.provider, self.journal, rev, 5)
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, revocation(self.plan), 20000)
        with self.assertRaises(Breakpoint): q.recover(self.plan, self.actor, self.provider, self.journal, {}, 5)
        self.assertFalse(self.provider.cleaned or self.provider.deletes)

    def test_atomic_cross_arm_budget_and_unknown_reservations_never_refund(self):
        ledger = q.Budget(str(Path(self.tmp.name) / 'budget.db'), self.plan)
        price = {'evidence': 'f' * 64, 'valid_until': 9000, 'input_rate': 1000000, 'output_rate': 1000000}
        calls = [dict(arm=arm, stage=stage, input=inp, output=out, reasoning_included=True, max_attempts=1)
                 for arm in ('df1', 'df3') for stage, inp, out in
                 [('fast', 2048, 512)] * 3 + [('heavy', 12288, 1536)]]
        def reserve(i):
            try:
                return ledger.reserve(str(i), calls, price, 5)
            except Breakpoint:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            accepted = [x for x in pool.map(reserve, range(20)) if x]
        self.assertEqual(len(accepted), 12)
        self.assertEqual(sum(x['calls'] for x in accepted), 96)
        self.assertEqual(sum(x['input'] for x in accepted), 442368)
        self.assertEqual(sum(x['output'] for x in accepted), 73728)
        with self.assertRaises(Breakpoint): ledger.reserve('0', calls, price, 5)
        with self.assertRaises(Breakpoint): ledger.reserve('new', calls, price, 9000)
        calls[0]['reasoning_included'] = False
        with self.assertRaises(Breakpoint): ledger.reserve('reasoning', calls, price, 5)
        calls[0]['reasoning_included'], calls[0]['max_attempts'] = True, 2
        with self.assertRaises(Breakpoint): ledger.reserve('retry', calls, price, 5)

    def test_unapproved_costs_and_missing_capabilities_do_not_default(self):
        for field, value in [('approved', False), ('price_evidence', ''),
                             ('bounded_residual_storage', False), ('cloud_bound_evidence', '')]:
            request = copy.deepcopy(self.request)
            request['budget'][field] = value
            with self.subTest(field=field), self.assertRaises(Breakpoint): q.prepare(self.actor, request, self.provider, 0)
        self.provider.caps = {}
        with self.assertRaises(Breakpoint): q.apply(self.plan, self.actor, self.provider, self.journal, 5)
        self.assertFalse(self.provider.creates)

    def test_private_actual_answer_and_full_denominator_no_cherry_picking(self):
        receipts, store = [], {}
        for question in self.request['question_ids']:
            for arm in ('df1', 'df3'):
                locator = question + arm
                store[locator] = {'answer': 'SYNTHETIC ANSWER ONLY', 'actual_expansion': 'actual fixture raw',
                    'normalized_plan': {'fixture': True}, 'candidates': [], 'pack': ['fixture source sentence'],
                    'citations': ['fixture target'], 'models_routes_fallback': {'requested_expand': 'fake', 'returned_expand': 'fake',
                    'requested_synthesis': 'fake', 'returned_synthesis': 'fake', 'fast_route': 'fake-fast', 'heavy_route': 'fake-heavy', 'fallback': False},
                    'scores': {'necessary': [], 'counter': [], 'hard': [], 'wrong_citation': False, 'refusal': False,
                               'unsupported_positive': False, 'correctness': 'SYNTHETIC_ONLY'},
                    'usage': {'input': 1, 'output': 1, 'reasoning': 0}, 'latency': {'start': 1, 'end': 2},
                    'image': self.request['image'], 'data': self.request['data'],
                    'profile_prompt_packing_seed': {'seed': 7, 'profile': 'fixture', 'prompt': 'fixture', 'packing': 'fixture'}, 'error': None,
                    'request_id': locator, 'question': question, 'arm': arm, 'plan': self.plan['digest'], 'attempt': '1',
                    'config': self.request['configs'][('df1', 'df3').index(arm)]['file_digest']}
                receipts.append({'question': question, 'arm': arm, 'plan': self.plan['digest'],
                                 'request_id': locator, 'private_locator': locator})
        self.assertEqual(q.comparison(self.plan, receipts, store.get)['classification'], 'SAME_EXPANSION_MATERIAL_FOR_QA')
        store['q01df3']['actual_expansion'] = 'different'
        result = q.comparison(self.plan, receipts, store.get)
        self.assertEqual(result['classification'], 'END_TO_END_OBSERVATIONS_ONLY')
        self.assertIsNone(result['winner'])
        self.assertNotIn('SYNTHETIC ANSWER', json.dumps(result))
        self.assertEqual(q.comparison(self.plan, receipts[:-1], store.get)['planned_questions'], 12)
        with self.assertRaises(Breakpoint): q.comparison(self.plan, receipts, lambda _: {'hash': 'a' * 64})
        store['q01df3']['error'], store['q01df3']['answer'] = 'timeout', None
        self.assertEqual(q.comparison(self.plan, receipts, store.get)['failures'], 1)

    def test_cli_cannot_authenticate_or_mutate_and_always_holds(self):
        clean = {'PATH': os.environ['PATH'], 'PYTHONDONTWRITEBYTECODE': '1'}
        for operation in q.OPERATIONS:
            result = subprocess.run([sys.executable, str(ROOT / 'deploy/engine/query_isolation.py'), operation],
                                    env=clean, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stdout)['status'], 'UNKNOWN')
        env = dict(clean, GITHUB_ACTIONS='true', GITHUB_REPOSITORY='Rayer/llm-wiki-cloud',
                   GITHUB_REF='refs/heads/develop', GITHUB_REF_PROTECTED='true',
                   GITHUB_SHA='b' * 40, EXECUTOR_SHA='b' * 40, SOURCE_SHA='a' * 40,
                   ISOLATION_ENVIRONMENT='Development')
        result = subprocess.run([sys.executable, str(ROOT / 'deploy/engine/query_isolation.py'), 'apply'],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['reason'], 'query-isolation-live-capabilities-unavailable')

    def test_canonical_workflow_is_manual_readonly_hold_without_legacy_fallback(self):
        import yaml
        workflow = yaml.safe_load((ROOT / '.github/workflows/cd.yml').read_text())
        dev = yaml.safe_load((ROOT / '.github/workflows/deploy-dev.yml').read_text())
        self.assertEqual(set(dev.get('on', dev.get(True))), {'workflow_dispatch'})
        self.assertEqual(set(workflow.get('on', workflow.get(True))), {'workflow_call'})
        job = workflow['jobs']['query-isolation']
        self.assertEqual(job['environment'], 'Development')
        self.assertEqual(job['permissions'], {'contents': 'read', 'actions': 'read'})
        self.assertIn("!startsWith(inputs.operation, 'query-isolation-')", workflow['jobs']['release']['if'])
        for name in ('main-fast-forward-eligible', 'prepare-release-notes-package'):
            self.assertIn("!startsWith(inputs.operation, 'query-isolation-')", dev['jobs'][name]['if'])
        text = json.dumps(job)
        for forbidden in ('secrets.', 'google-github-actions', 'gcloud', 'id-token', 'upload-artifact', 'workflow_dispatch'):
            self.assertNotIn(forbidden, text)


if __name__ == '__main__':
    unittest.main()
