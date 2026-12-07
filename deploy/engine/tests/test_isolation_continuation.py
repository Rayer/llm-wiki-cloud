"""Offline only: independently held dispatch/continuation registry, no OIDC/GCS."""
import copy
import unittest

from test_isolation_store import StoredBoundary, Attestor
import query_isolation as q
from isolation_adapter import ActionsAdapter, execute
from isolation_store import CheckpointStore, KINDS, parse, encode
from support import Breakpoint, digest


class ContinuationBoundary(StoredBoundary):
    def __init__(self):
        self.current = self.job = self.approved = None
        self.operation = None
        self.context_fault = self.relation_fault = None
        super().__init__()

    def dispatch(self, plan, operation, run='456', attempt='1', job='789', check='790'):
        # Models a separate authenticated authority's registry, never a receipt
        # generated from the adapter's supplied historical IDs/hash.
        committed = parse(self.objects.value)
        if plan != committed['authority']['plan']:
            raise RuntimeError('independent registry has no such committed plan')
        self.current = dict(self.actor, run_id=run, run_attempt=attempt)
        self.operation = operation
        self.job = {'run_id': run, 'run_attempt': attempt, 'job': 'query-isolation',
                    'job_id': job, 'check_run_id': check}
        self.approved = {'origin': copy.deepcopy(self.origin), 'plan': plan['digest'],
                         'execution': dict(self.origin, actor=self.current,
                                           operation=operation, job=self.job)}
        self.original_custody = copy.deepcopy(committed['custody'])
        access = dict(self.origin, continuation=copy.deepcopy(self.approved), custody=self.original_custody)
        self.attestor = Attestor(access, run + '/' + attempt + '/' + job, lambda: self.now)
        self.store = CheckpointStore(access, self.attestor, self.objects, lambda: self.now)

    def verified_exchange(self, kind, binding):
        if self.current is not None and kind == 'actions-context':
            expected = dict(self.origin, actor=self.current, operation=self.operation)
            if binding != expected: raise RuntimeError('independent current dispatch mismatch')
            result = super().verified_exchange(kind, dict(self.origin, operation=self.operation))
            result['binding'] = copy.deepcopy(binding)
            result['payload']['execution'] = copy.deepcopy(self.job)
            result['payload']['plan'] = self.approved['plan']
            if self.context_fault:
                self.context_fault(result)
            return result
        if kind == 'plan-continuation':
            if self.fail == kind or binding != self.approved:
                raise RuntimeError('independent continuation missing or mismatched')
            result = {'binding': copy.deepcopy(binding), 'payload': {
                'source': 'committed-plan-authority', 'evidence': 'd' * 64,
                'custody': copy.deepcopy(self.original_custody),
                'issued': 0, 'valid_until': 30000}}
            if self.relation_fault:
                self.relation_fault(result)
            return result
        if kind in KINDS:
            return super().verified_exchange(kind, binding)
        original = {k: v for k, v in binding.items() if k not in ('continuation', 'custody')}
        result = super().verified_exchange(kind, original)
        result['binding'] = copy.deepcopy(binding)
        return result


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.b = ContinuationBoundary()
        self.plan = execute(self.adapter('prepare'))

    def adapter(self, operation, actor=None, request=None):
        return ActionsAdapter(self.b, actor or self.b.current or self.b.actor,
                              request or self.b.request, operation, lambda: self.b.now)

    def snapshot(self):
        return (self.b.objects.value, self.b.objects.generation,
                len(self.b.objects.calls), len(self.b.calls),
                copy.deepcopy(self.b.provider.creates), copy.deepcopy(self.b.provider.deletes))

    def test_review_prepare_rejects_explicit_invalid_job_before_any_io(self):
        valid = {'run_id': '123', 'run_attempt': '1', 'job': 'query-isolation',
                 'job_id': '789', 'check_run_id': '790'}
        invalid = [None, {}, dict(valid, job='release'), dict(valid, run_id='456'),
                   dict(valid, run_attempt='2'), dict(valid, job_id=''),
                   dict(valid, check_run_id='0'), dict(valid, job_id=789),
                   dict(valid, check_run_id=True), dict(valid, extra='unknown')]
        for job in invalid:
            with self.subTest(job=job):
                b = StoredBoundary()
                b.context_overrides = {'execution': job}
                with self.assertRaises(Breakpoint):
                    execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
                self.assertFalse(b.calls)
                self.assertFalse(b.objects.calls)
                self.assertIsNone(b.objects.value)

    def test_review_valid_explicit_prepare_and_later_run_release_normally(self):
        self.b.pending = True
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
        self.assertIsNone(parse(self.b.objects.value)['lease'])
        execute(self.adapter('apply'), self.plan)
        self.assertIsNone(parse(self.b.objects.value)['lease'])
        b = ContinuationBoundary()
        b.context_overrides = {'execution': {'run_id': '123', 'run_attempt': '1',
            'job': 'query-isolation', 'job_id': '789', 'check_run_id': '790'}}
        plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
        self.assertEqual(parse(b.objects.value)['authority']['plan'], plan)
        b.dispatch(plan, 'apply')
        b.pending = True
        with self.assertRaises(Breakpoint):
            execute(ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now), plan)
        self.assertIsNone(parse(b.objects.value)['lease'])
        b.dispatch(plan, 'apply', attempt='2', job='791', check='792')
        execute(ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now), plan)
        self.assertIsNone(parse(b.objects.value)['lease'])
        self.assertEqual(len(b.provider.creates), 2)

    def test_review_lost_continuation_after_acquire_retains_lease_without_release_write(self):
        for fault in ('unavailable', 'mismatched', 'expired', 'actions'):
            with self.subTest(fault=fault):
                b = ContinuationBoundary()
                plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
                b.dispatch(plan, 'apply')
                before_calls = copy.deepcopy(b.calls)
                original = b.verified_exchange
                acquired = {}

                def exchange(kind, binding):
                    result = original(kind, binding)
                    if kind == 'checkpoint-acquire':
                        acquired.update(value=b.objects.value, generation=b.objects.generation,
                            posts=sum(r['method'] == 'POST' for r in b.objects.calls),
                            lease=copy.deepcopy(parse(b.objects.value)['lease']))
                        if fault == 'unavailable': b.fail = 'plan-continuation'
                        if fault == 'mismatched': b.relation_fault = lambda r: r.update(binding={})
                        if fault == 'expired':
                            b.relation_fault = lambda r: r['payload'].update(valid_until=b.now)
                        if fault == 'actions': b.fail = 'actions-context'
                    return result

                b.verified_exchange = exchange
                with self.assertRaises(Breakpoint):
                    execute(ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now), plan)
                self.assertTrue(acquired['lease'])
                self.assertEqual(b.objects.value, acquired['value'])
                self.assertEqual(b.objects.generation, acquired['generation'])
                self.assertEqual(parse(b.objects.value)['lease'], acquired['lease'])
                self.assertEqual(sum(r['method'] == 'POST' for r in b.objects.calls), acquired['posts'])
                self.assertEqual(b.calls, before_calls)
                self.assertFalse(b.provider.creates)
                self.assertFalse(b.provider.deletes)

    def test_original_plan_applies_in_an_independently_authorized_later_run(self):
        original = parse(self.b.objects.value)
        self.b.dispatch(self.plan, 'apply')
        result = execute(self.adapter('apply'), self.plan)
        self.assertEqual(len(self.b.provider.creates), 2)
        self.assertEqual(set(result['services']), set(q.SERVICES))
        stored = parse(self.b.objects.value)
        for key in ('binding', 'authority', 'custody'):
            self.assertEqual(stored[key], original[key])

    def test_distinct_runs_attempts_jobs_keep_original_authority_and_resume_operations(self):
        original = parse(self.b.objects.value)['authority']
        key = self.b.store.name
        self.b.dispatch(self.plan, 'apply')
        self.assertEqual(self.b.store.name, key)
        self.b.pending = True
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
        first = parse(self.b.objects.value)['state']['services'][q.SERVICES[0]]
        operation = first['pending_operation']
        self.b.dispatch(self.plan, 'apply', attempt='2', job='791', check='792')
        ready = execute(self.adapter('apply'), self.plan)
        self.assertEqual(ready['services'][q.SERVICES[0]]['record']['operation'], operation)
        self.assertEqual(len(self.b.provider.creates), 2)
        records = {k: v['record'] for k, v in ready['services'].items()}
        self.b.dispatch(self.plan, 'recover', run='800', job='801', check='802')
        self.b.pending_delete = True
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), self.plan)
        pending = parse(self.b.objects.value)['state']['services'][q.SERVICES[1]]['delete_operation']
        self.b.dispatch(self.plan, 'recover', run='803', attempt='2', job='804', check='805')
        state = execute(self.adapter('recover'), self.plan)
        self.assertEqual(len(self.b.provider.deletes), 2)
        self.assertEqual(state['services'][q.SERVICES[1]]['delete_receipt']['operation'], pending)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        self.assertEqual({k: v['record'] for k, v in state['services'].items()}, records)
        stored = parse(self.b.objects.value)
        self.assertEqual(stored['authority'], original)
        self.assertEqual(stored['binding'], self.b.origin)
        self.assertEqual(self.b.store.name, key)
        self.assertIsNone(stored['lease'])
        self.assertGreater(stored['epoch'], 3)

    def test_current_projection_mismatch_blocks_before_storage_and_provider(self):
        for key in ('run_id', 'run_attempt', 'job', 'job_id', 'check_run_id'):
            with self.subTest(key=key):
                self.b.dispatch(self.plan, 'apply')
                self.b.context_fault = lambda r, k=key: r['payload']['execution'].update({k: '999'})
                before = self.snapshot()
                with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
                self.assertEqual(self.snapshot(), before)
        self.b.context_fault = None
        self.b.dispatch(self.plan, 'apply')
        self.b.context_fault = lambda r: r['payload'].pop('execution')
        before = self.snapshot()
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
        self.assertEqual(self.snapshot(), before)

    def test_authenticated_current_identity_still_cannot_replace_original_scope(self):
        for key in ('wif_subject', 'runtime', 'qa_actor', 'source_sha', 'executor_sha'):
            with self.subTest(key=key):
                self.b.dispatch(self.plan, 'apply')
                # Current context independently accepts this identity, but the
                # continuation cannot widen the immutable original projection.
                self.b.current[key] = ('f' * 40 if key.endswith('_sha') else self.b.current[key] + '-other')
                before = self.snapshot()
                with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
                self.assertEqual(self.snapshot(), before)

    def test_unavailable_unbound_wrong_source_and_expired_relation_block_before_io(self):
        faults = [lambda r: r.update(binding={}),
                  lambda r: r['payload'].update(source='caller-environment'),
                  lambda r: r['payload'].update(evidence=True),
                  lambda r: r['payload'].update(valid_until=self.b.now),
                  lambda r: r.update(payload={})]
        for fault in [None] + faults:
            with self.subTest(fault=fault):
                self.b.dispatch(self.plan, 'apply')
                self.b.fail = 'plan-continuation' if fault is None else None
                self.b.relation_fault = fault
                before = self.snapshot()
                with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
                self.assertEqual(self.snapshot(), before)

    def test_replay_cross_plan_operation_and_current_identity_are_not_authorized(self):
        for fault in ('plan', 'operation', 'run', 'attempt', 'identity', 'source', 'request', 'scope'):
            with self.subTest(fault=fault):
                self.b.dispatch(self.plan, 'apply')
                plan, actor, request = copy.deepcopy(self.plan), copy.deepcopy(self.b.current), copy.deepcopy(self.b.request)
                operation = 'apply'
                if fault == 'plan':
                    plan['shared']['uid'] = 'another-original-plan'
                    plan['digest'] = digest({k: v for k, v in plan.items() if k != 'digest'})
                if fault == 'operation': operation = 'recover'
                if fault == 'run': actor['run_id'] = '999'
                if fault == 'attempt': actor['run_attempt'] = '9'
                if fault == 'identity': actor['wif_subject'] += '-different'
                if fault == 'source': actor['executor_sha'] = 'e' * 40
                if fault == 'request': request['deadline'] += 1
                if fault == 'scope': actor['project_number'] = '987654321'
                before = self.snapshot()
                with self.assertRaises(Breakpoint): execute(self.adapter(operation, actor, request), plan)
                self.assertEqual(self.snapshot(), before)

    def test_store_admission_binds_current_relation_without_changing_key_or_custodian(self):
        self.b.dispatch(self.plan, 'apply')
        access = copy.deepcopy(self.b.store.access_binding)
        for fault in ('missing', 'plan', 'job', 'request', 'origin'):
            with self.subTest(fault=fault):
                bad = copy.deepcopy(access)
                if fault == 'missing':
                    del bad['continuation']
                    del bad['custody']
                if fault == 'plan': bad['continuation']['plan'] = 'e' * 64
                if fault == 'job': bad['continuation']['execution']['job']['check_run_id'] = '999'
                if fault == 'request': bad['continuation']['execution']['request'] = 'e' * 64
                if fault == 'origin': bad['continuation']['origin']['actor']['run_id'] = '999'
                before = self.snapshot()
                with self.assertRaises(Breakpoint):
                    CheckpointStore(bad, self.b.attestor, self.b.objects, lambda: self.b.now)
                self.assertEqual(self.snapshot(), before)

    def test_new_run_cannot_reuse_previous_holders_lease_or_skip_save(self):
        self.b.dispatch(self.plan, 'apply')
        binding = dict(self.b.store.access_binding, plan=self.plan['digest'])
        held = self.b.store.verified_exchange('checkpoint-acquire', binding)['payload']
        self.b.dispatch(self.plan, 'apply', attempt='2', job='791', check='792')
        before = self.snapshot()
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
        self.assertEqual(self.b.objects.value, before[0])
        self.assertFalse(self.b.provider.creates)
        with self.assertRaises(Breakpoint):
            self.b.store.verified_exchange('checkpoint-cas', dict(self.b.store.access_binding,
                plan=self.plan['digest'], lease=held['lease'], version=held['version'],
                state=held['state'], state_digest=digest(held['state'])))
        self.assertFalse(self.b.provider.creates)

    def test_cross_client_custody_substitution_rejected_before_storage(self):
        self.b.dispatch(self.plan, 'apply')
        execute(self.adapter('apply'), self.plan)
        for key in ('bucket', 'prefix', 'principal'):
            with self.subTest(key=key):
                self.b.dispatch(self.plan, 'recover', run='800')
                access = copy.deepcopy(self.b.store.access_binding)
                trusted = self.b.attestor

                class Substituted:
                    def verified_exchange(self, kind, binding):
                        result = trusted.verified_exchange(kind, binding)
                        result['payload'][key] = 'another-private-custody'
                        return result

                before = self.snapshot()
                with self.assertRaises(Breakpoint):
                    CheckpointStore(access, Substituted(), self.b.objects, lambda: self.b.now)
                self.assertEqual(self.snapshot(), before)
        # Even a new legacy client with copied bytes must match committed custody.
        self.b.restart('other-holder')
        original = self.b.attestor.verified_exchange
        def different_principal(kind, binding):
            result = original(kind, binding)
            result['payload']['principal'] = 'different-custodian'
            return result
        self.b.attestor.verified_exchange = different_principal
        before = self.b.objects.value, self.b.objects.generation
        with self.assertRaises(Breakpoint): self.b.store.read()
        self.assertEqual((self.b.objects.value, self.b.objects.generation), before)
        self.assertFalse(self.b.provider.deletes)

    def test_legacy_document_without_original_custody_is_unknown_and_never_backfilled(self):
        old = parse(self.b.objects.value)
        del old['custody']
        self.b.objects.value = encode(old)
        before = self.snapshot()
        posts = sum(r['method'] == 'POST' for r in self.b.objects.calls)
        self.b.restart('later-client')
        with self.assertRaises(Breakpoint): self.b.store.read()
        with self.assertRaises(Breakpoint):
            self.b.store.verified_exchange('plan-read', self.b.origin)
        self.assertEqual((self.b.objects.value, self.b.objects.generation), before[:2])
        self.assertEqual(sum(r['method'] == 'POST' for r in self.b.objects.calls), posts)
        self.assertFalse(self.b.provider.creates)
        self.assertFalse(self.b.provider.deletes)

    def test_relation_never_extends_deadline_or_cleanup_and_unknown_recovery(self):
        self.b.dispatch(self.plan, 'apply')
        self.b.now = self.plan['request']['deadline']
        before = self.snapshot()
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), self.plan)
        self.assertFalse(self.b.provider.creates)
        self.assertEqual(self.b.objects.value, before[0])
        self.b.now = 5
        execute(self.adapter('apply'), self.plan)
        for bad in ('relation', 'cleanup', 'issuance', 'expired-cleanup'):
            with self.subTest(bad=bad):
                self.b.dispatch(self.plan, 'recover', run='800')
                self.b.fail = 'plan-continuation' if bad == 'relation' else None
                self.b.provider.cleanup_grant = ({'plan': self.plan['digest'], 'operator': 'Rayer',
                    'actions': ['cleanup-owned', 'delete-owned'], 'issued': 0, 'valid_until': 5}
                    if bad == 'expired-cleanup' else 'valid')
                if bad == 'cleanup': self.b.fail = 'cleanup-authority'
                if bad == 'issuance': self.b.provider.issuance_status = 'unknown'
                else: self.b.provider.issuance_status = 'issued'
                before = self.b.objects.value, self.b.objects.generation
                with self.assertRaises(Breakpoint): execute(self.adapter('recover'), self.plan)
                self.assertEqual((self.b.objects.value, self.b.objects.generation), before)
                self.assertFalse(self.b.provider.deletes)
                self.assertFalse(self.b.provider.cleaned)
if __name__ == '__main__': unittest.main()
