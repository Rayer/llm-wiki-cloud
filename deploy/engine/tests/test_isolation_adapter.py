"""SYNTHETIC ONLY: authenticated boundary, CAS and provider are in memory."""
import copy
import json
import unittest
from unittest.mock import patch

from test_query_isolation import FakeProvider, fixture, revocation
import query_isolation as q
from isolation_adapter import ActionsAdapter, execute, WORKFLOW, CALLER
from support import Breakpoint, digest


class Boundary:
    def __init__(self):
        self.actor, self.request = fixture()
        self.provider = FakeProvider(self.actor, self.request)
        self.plan, self.state, self.version, self.lease = None, None, 0, None
        self.subjects = None
        self.calls, self.receipts, self.operations = [], [], {}
        self.fail, self.tamper = None, None
        self.now, self.pending = 5, False
        self.pending_delete = False
        self.context_overrides = {}
        self.roles = {role: {'subject': 'fixture-' + role, 'evidence': 'a' * 64,
                      'data': self.request['data'], 'qa_actor': self.actor['qa_actor'],
                      'issuer': self.actor['issuer'], 'audience': self.actor['audience']}
                      for role in ('publisher', 'issuer', 'revoker', 'qa')}
        self.roles['revoker']['subject'] = 'synthetic-auth-operator'

    def verified_exchange(self, kind, binding):
        self.receipts.append((kind, copy.deepcopy(binding)))
        if self.fail == kind:
            raise RuntimeError('synthetic unavailable/unqualified authority')
        # Independently held values, not values adopted from the request.
        if (binding['actor'] != self.actor or binding['request'] != digest(self.request) or
                binding['workflow'] != WORKFLOW or binding['caller_workflow'] != CALLER):
            raise RuntimeError('synthetic attestation mismatch')
        p = self.provider
        if kind == 'actions-context':
            payload = {'event_name': 'workflow_dispatch', 'workflow_ref':
                       'Rayer/llm-wiki-cloud/' + CALLER + '@' + self.actor['ref'],
                       'workflow_sha': self.actor['executor_sha'], 'job_workflow_ref':
                       'Rayer/llm-wiki-cloud/' + WORKFLOW + '@' + self.actor['ref'],
                       'job_workflow_sha': self.actor['executor_sha'],
                       'issued': 0, 'valid_until': 30000}
            payload.update(self.context_overrides)
        elif kind == 'sealed-inputs': payload = {'request': self.request, 'data': self.request['data']}
        elif kind == 'qualified-subjects': payload = self.roles
        elif kind == 'capabilities': payload = p.caps
        elif kind == 'shared-dev': payload = p.shared()
        elif kind == 'service-absence': payload = {'authoritative_absent': True}
        elif kind == 'plan-commit':
            if self.plan is not None and (self.plan != binding['plan'] or self.subjects != binding['subjects']):
                raise RuntimeError('synthetic immutable plan conflict')
            self.plan = copy.deepcopy(binding['plan'])
            self.subjects = copy.deepcopy(binding['subjects'])
            payload = {'digest': digest({'plan': self.plan, 'subjects': self.subjects}), 'durability': 'committed'}
        elif kind == 'plan-read': payload = {'plan': self.plan, 'subjects': self.subjects}
        elif kind == 'checkpoint-acquire':
            if self.lease or binding['plan'] != self.plan['digest']:
                raise RuntimeError('synthetic lease conflict')
            self.lease = 'synthetic-lease'
            if self.state is None:
                self.state = {'plan': self.plan['digest'], 'services': {}, 'events': []}
            payload = {'lease': self.lease, 'version': self.version, 'state': self.state}
        elif kind == 'checkpoint-cas':
            if self.lease != binding['lease'] or self.version != binding['version']:
                raise RuntimeError('synthetic CAS conflict')
            self.state = copy.deepcopy(binding['state'])
            self.version += 1
            payload = {'version': self.version, 'state_digest': digest(self.state), 'durability': 'committed'}
        elif kind == 'checkpoint-release':
            self.lease = None
            payload = {'released': True}
        elif kind == 'create-body':
            payload = {'template': {'serviceAccount': self.actor['runtime'],
                       'containers': [{'image': self.request['image']}]}}
        elif kind == 'create-ownership': payload = p.resources[binding['name']]
        elif kind == 'create-audit':
            if not p.audit_available: raise RuntimeError('synthetic audit unavailable')
            payload = {'operation': p.resources[binding['name']]['operation']}
        elif kind == 'conditional-delete-qualified':
            payload = {'qualification': 'a' * 64, 'uid': binding['deletion']['uid'],
                       'etag': binding['deletion']['etag']}
        elif kind == 'delete-ownership':
            payload = {'terminal': True, 'operation': binding['operation'],
                       'deleted_uid': binding['deletion']['uid']}
        elif kind == 'grant-issuance': payload = p.grant_issuance(self.plan)
        elif kind == 'revocation-events':
            payload = {} if p.issuance_status == 'verified-not-issued' else revocation(self.plan)
        elif kind == 'cleanup-authority': payload = p.cleanup_authorization(self.plan, self.now)
        elif kind == 'cleanup-complete': payload = p.cleanup(binding['kind'], self.plan)
        else: raise AssertionError(kind)
        result = {'binding': copy.deepcopy(binding), 'payload': copy.deepcopy(payload)}
        if self.tamper == kind: result['binding']['request'] = 'other'
        return result

    def exchange(self, request):
        self.calls.append(copy.deepcopy(request))
        method, path = request['method'], request['path']
        p = self.provider
        status, body = 200, {}
        if method == 'GET':
            if '/operations/' in path:
                body = self.operations[path]
            elif path in p.resources:
                body = {k: p.resources[path][k] for k in ('name', 'uid', 'etag')}
            else: status = 404
        elif method == 'POST':
            name = q.PARENT + '/services/' + request['query']['serviceId']
            intent = digest({'plan': self.plan['digest'], 'attempt': self.actor['run_attempt'], 'name': name})
            try:
                p.create(name, self.plan, intent)
            finally:
                if name in p.resources:
                    op = q.PARENT + '/operations/create-' + p.resources[name]['uid']
                    p.resources[name]['operation'] = op
                    self.operations[op] = {'name': op, 'done': True}
            body = dict(self.operations[op], done=not self.pending)
            self.pending = False
        elif method == 'DELETE':
            row = self.state['services'][path]
            deletion = row['delete_intent']
            if request['query'] != {'etag': deletion['etag']}: raise AssertionError('missing etag')
            p.delete_owned(deletion)
            op = q.PARENT + '/operations/delete-' + deletion['uid']
            self.operations[op] = {'name': op, 'done': True}
            body = dict(self.operations[op], done=not self.pending_delete)
            self.pending_delete = False
        else: raise AssertionError(method)
        return {'request': request, 'status': status, 'body': copy.deepcopy(body)}


class AdapterTests(unittest.TestCase):
    def setUp(self): self.b = Boundary()

    def adapter(self, op, boundary=None):
        b = boundary or self.b
        return ActionsAdapter(b, b.actor, b.request, op, lambda: b.now)

    def prepare(self): return execute(self.adapter('prepare'))

    def test_three_operations_across_new_jobs_use_same_authority_and_checkpoint(self):
        plan = self.prepare()
        self.assertFalse(self.b.provider.creates)
        state = execute(self.adapter('apply'), plan)
        self.assertEqual(len(state['services']), 2)
        version = self.b.version
        state = execute(self.adapter('recover'), plan)
        self.assertGreater(self.b.version, version)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        self.assertEqual(len(self.b.provider.deletes), 2)
        posts = [r for r in self.b.calls if r['method'] == 'POST']
        self.assertEqual([r['query'] for r in posts], [{'serviceId': 'lwc-q500-df1'}, {'serviceId': 'lwc-q500-df3'}])
        self.assertTrue(all(r['body'] is None and set(r['query']) == {'etag'}
                            for r in self.b.calls if r['method'] == 'DELETE'))
        stages = [x[0] for x in self.b.receipts]
        self.assertLess(stages.index('revocation-events'), stages.index('cleanup-complete'))

    def test_missing_or_tampered_actions_attestation_never_calls_provider(self):
        for field in ('fail', 'tamper'):
            setattr(self.b, field, 'actions-context')
            with self.assertRaises(Breakpoint): self.adapter('apply')
            setattr(self.b, field, None)
        self.assertFalse(self.b.calls)
        for key in ('event_name', 'workflow_ref', 'workflow_sha', 'job_workflow_ref', 'job_workflow_sha'):
            self.b.context_overrides = {key: 'wrong-route-or-executor'}
            with self.subTest(claim=key), self.assertRaises(Breakpoint): self.adapter('apply')
        self.b.context_overrides = {}
        self.assertFalse(self.b.calls)

    def test_unknown_capabilities_and_unqualified_generation_or_subject_fail_closed(self):
        self.b.provider.caps = {}
        plan = self.prepare()
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertFalse(self.b.provider.creates)
        self.b.roles['publisher']['data'] = dict(self.b.request['data'], generation='other')
        with self.assertRaises(Breakpoint): self.prepare()

    def test_attested_plan_cannot_be_replaced_even_with_consistent_digest(self):
        plan = self.prepare()
        plan['shared']['uid'] = 'caller-substitute'
        plan['digest'] = digest({k: v for k, v in plan.items() if k != 'digest'})
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertFalse(self.b.provider.creates)

    def test_checkpoint_commit_failure_blocks_create_before_send(self):
        plan = self.prepare()
        self.b.fail = 'checkpoint-cas'
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertFalse(self.b.provider.creates)

    def test_pending_create_retains_operation_and_never_resends(self):
        plan = self.prepare()
        self.b.pending = True
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertIn('/operations/', self.b.state['services'][q.SERVICES[0]]['pending_operation'])
        execute(self.adapter('apply'), plan)
        self.assertEqual(len(self.b.provider.creates), 2)

    def test_lost_create_without_audit_is_unknown_then_reconciles_without_retry(self):
        plan = self.prepare()
        self.b.provider.lose_create = True
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.b.provider.audit_available = False
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertEqual(len(self.b.provider.creates), 1)
        self.b.provider.audit_available = True
        execute(self.adapter('apply'), plan)
        self.assertEqual(len(self.b.provider.creates), 2)

    def test_no_delete_without_independent_conditional_qualification(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        self.b.fail = 'conditional-delete-qualified'
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertFalse(self.b.provider.deletes)

    def test_pending_delete_resumes_only_the_retained_operation(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        self.b.pending_delete = True
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertIn('/operations/', self.b.state['services'][q.SERVICES[1]]['delete_operation'])
        execute(self.adapter('recover'), plan)
        self.assertEqual(len(self.b.provider.deletes), 2)

    def test_review_acknowledged_terminal_delete_retains_lro_when_receipt_unavailable(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        name = q.SERVICES[1]
        operation = q.PARENT + '/operations/delete-' + self.b.provider.resources[name]['uid']
        self.b.fail = 'delete-ownership'
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertTrue(self.b.operations[operation]['done'])
        self.assertEqual(self.b.state['services'][name]['delete_operation'], operation)
        self.b.provider.cleanup_grant = None
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.b.provider.cleanup_grant = 'valid'
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertEqual(self.b.state['services'][name]['status'], 'delete-unconfirmed')
        self.assertEqual(self.b.state['services'][name]['delete_operation'], operation)
        self.assertEqual(len(self.b.provider.deletes), 1)
        self.assertTrue(any(r['method'] == 'GET' and r['path'] == operation for r in self.b.calls))
        self.b.fail = None
        state = execute(self.adapter('recover'), plan)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        self.assertEqual(len([r for r in self.b.provider.deletes if r['name'] == name]), 1)
        self.assertEqual(len(self.b.provider.deletes), 2)

    def test_review_terminal_delete_receipt_cannot_replace_original_operation(self):
        for phase in ('synchronous', 'reconcile'):
            with self.subTest(phase=phase):
                b = Boundary()
                plan = execute(self.adapter('prepare', b))
                execute(self.adapter('apply', b), plan)
                name = q.SERVICES[1]
                operation = q.PARENT + '/operations/delete-' + b.provider.resources[name]['uid']
                if phase == 'reconcile':
                    b.pending_delete = True
                    with self.assertRaises(Breakpoint): execute(self.adapter('recover', b), plan)
                original = b.verified_exchange
                def substituted(kind, binding):
                    result = original(kind, binding)
                    if kind == 'delete-ownership':
                        result['payload']['operation'] = q.PARENT + '/operations/substituted'
                    return result
                with patch.object(b, 'verified_exchange', side_effect=substituted):
                    for _ in range(2):
                        with self.assertRaises(Breakpoint): execute(self.adapter('recover', b), plan)
                        self.assertEqual(b.state['services'][name]['status'], 'delete-unconfirmed')
                        self.assertEqual(b.state['services'][name]['delete_operation'], operation)
                    self.assertEqual(len(b.provider.deletes), 1)
                state = execute(self.adapter('recover', b), plan)
                self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
                self.assertEqual(len([r for r in b.provider.deletes if r['name'] == name]), 1)
                self.assertEqual(len(b.provider.deletes), 2)

    def test_review_original_subjects_cannot_change_or_disappear_at_operation_entry(self):
        for role in ('publisher', 'issuer', 'revoker', 'qa'):
            for operation in ('apply', 'recover'):
                for change in ('different', 'missing'):
                    with self.subTest(role=role, operation=operation, change=change):
                        b = Boundary()
                        plan = execute(self.adapter('prepare', b))
                        if operation == 'recover': execute(self.adapter('apply', b), plan)
                        before = (len(b.provider.creates), len(b.provider.cleaned), len(b.provider.deletes))
                        start = len(b.receipts)
                        if change == 'different':
                            b.roles[role].update(subject='another-' + role, evidence='b' * 64)
                        else:
                            del b.roles[role]
                        with self.assertRaises(Breakpoint): execute(self.adapter(operation, b), plan)
                        self.assertEqual((len(b.provider.creates), len(b.provider.cleaned),
                                          len(b.provider.deletes)), before)
                        self.assertFalse(any(kind in ('revocation-events', 'checkpoint-acquire', 'cleanup-complete')
                                             for kind, _ in b.receipts[start:]))

    def test_review_fresh_qualification_for_original_subjects_is_accepted(self):
        plan = self.prepare()
        for row in self.b.roles.values(): row['evidence'] = 'b' * 64
        execute(self.adapter('apply'), plan)
        for row in self.b.roles.values(): row['evidence'] = 'c' * 64
        state = execute(self.adapter('recover'), plan)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))

    def test_review_missing_committed_subject_mapping_is_not_adopted_from_current_roles(self):
        plan = self.prepare()
        self.b.subjects = None
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertFalse(self.b.provider.creates or self.b.provider.cleaned or self.b.provider.deletes)

    def test_lost_delete_without_operation_stays_unknown_without_resend(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        self.b.provider.lose_delete = True
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertEqual(len(self.b.provider.deletes), 1)

    def test_malformed_authority_is_typed_unknown_without_provider_calls(self):
        def invalid(kind, binding):
            return {'binding': binding, 'payload': None}
        with patch.object(self.b, 'verified_exchange', side_effect=invalid):
            with self.assertRaises(Breakpoint): self.adapter('apply')
        self.assertFalse(self.b.calls)

    def test_unexpected_private_record_fields_do_not_leak_or_lose_acknowledged_lro(self):
        plan = self.prepare()
        original = self.b.verified_exchange
        def with_extra_field(kind, binding):
            result = original(kind, binding)
            if kind == 'create-ownership':
                result['payload']['credential'] = 'SYNTHETIC_NOT_A_CREDENTIAL'
            return result
        with patch.object(self.b, 'verified_exchange', side_effect=with_extra_field):
            with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.assertNotIn('SYNTHETIC_NOT_A_CREDENTIAL', json.dumps(self.b.state))
        self.assertIn('/operations/', self.b.state['services'][q.SERVICES[0]]['pending_operation'])
        execute(self.adapter('apply'), plan)
        self.assertEqual(len(self.b.provider.creates), 2)

    def test_exact_revoker_and_original_grant_are_independently_bound(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        self.b.roles['revoker']['subject'] = 'another-qualified-person'
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertFalse(self.b.provider.cleaned or self.b.provider.deletes)

    def test_original_plan_expiry_needs_current_narrow_cleanup_not_renewal(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        self.b.now = 10000
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.b.provider.cleanup_grant = None
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertFalse(self.b.provider.cleaned or self.b.provider.deletes)
        self.b.provider.cleanup_grant = 'valid'
        execute(self.adapter('recover'), plan)
        self.assertEqual(len(self.b.provider.deletes), 2)

    def test_not_issued_needs_no_invented_revocation_and_shared_drift_stops(self):
        plan = self.prepare()
        execute(self.adapter('apply'), plan)
        self.b.provider.issuance_status = 'verified-not-issued'
        self.b.provider.shared_state['revision'] = 'unrelated-release'
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.assertFalse(self.b.provider.cleaned or self.b.provider.deletes)
        self.assertEqual(self.b.state['grant_verification']['status'], 'verified-not-issued')

    def test_arbitrary_routes_methods_and_expired_attestation_are_rejected(self):
        a = self.adapter('prepare')
        for method, path in [('POST', q.PARENT + '/services'), ('PATCH', q.SERVICES[0]),
                             ('GET', 'projects/other/locations/x/services/shared')]:
            with self.assertRaises(Breakpoint): a._send(method, path)
        self.b.now = 30000
        with self.assertRaises(Breakpoint): a.identity()
        self.assertFalse(self.b.calls)


if __name__ == '__main__': unittest.main()
