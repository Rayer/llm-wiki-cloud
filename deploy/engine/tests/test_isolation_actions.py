"""Synthetic evidence sources, not signature, GitHub or protection qualification."""
import copy
import unittest

from test_isolation_continuation import ContinuationBoundary
from test_query_isolation import fixture
from isolation_adapter import ActionsAdapter, CheckpointJournal, execute, WORKFLOW, CALLER
from isolation_actions import ActionsContext, REPO, API
from isolation_store import parse
from support import Breakpoint, digest


class Evidence:
    def __init__(self, actor=None, request=None, operation='apply', plan='a' * 64):
        a, r = fixture()
        a, r = actor or a, request or r
        self.binding = {'actor': copy.deepcopy(a), 'request': digest(r), 'workflow': WORKFLOW,
                        'caller_workflow': CALLER, 'operation': operation}
        self.plan, self.now = plan, 5
        self.claims = {'iss': 'https://token.actions.githubusercontent.com',
            'aud': 'synthetic-isolation-audience', 'sub': 'repo:' + REPO + ':environment:Development',
            'jti': 'synthetic-signed-token-id', 'iat': 0, 'nbf': 0, 'exp': 100,
            'repository': REPO, 'repository_id': a['repository_id'], 'run_id': a['run_id'],
            'run_attempt': a['run_attempt'], 'ref': a['ref'], 'ref_type': 'branch',
            'environment': 'Development', 'event_name': 'workflow_dispatch',
            'workflow_ref': REPO + '/' + CALLER + '@' + a['ref'], 'workflow_sha': a['executor_sha'],
            'job_workflow_ref': REPO + '/' + WORKFLOW + '@' + a['ref'],
            'job_workflow_sha': a['executor_sha'], 'check_run_id': '901'}
        self.run = {'id': int(a['run_id']), 'run_attempt': int(a['run_attempt']),
            'repository': {'id': int(a['repository_id']), 'full_name': REPO},
            'event': 'workflow_dispatch', 'head_sha': a['executor_sha'], 'head_branch': 'develop',
            'path': CALLER, 'referenced_workflows': [
                {'path': self.claims['job_workflow_ref'], 'sha': a['executor_sha'], 'ref': a['ref']}]}
        self.row = {'id': 801, 'run_id': int(a['run_id']), 'head_sha': a['executor_sha'],
            'run_url': API + '/actions/runs/' + a['run_id'], 'url': API + '/actions/jobs/801',
            'head_branch': 'develop', 'name': 'deploy / query-isolation',
            'check_run_url': API + '/check-runs/901'}
        self.page = {'total_count': 1, 'jobs': [self.row]}
        job = {'run_id': a['run_id'], 'run_attempt': a['run_attempt'], 'job': 'query-isolation',
               'job_id': '801', 'check_run_id': '901'}
        # Independent registry initialized separately, never adopted from an
        # incoming request or mutated claim/REST result.
        self.authorized = {'execution': copy.deepcopy(self.binding), 'plan': plan,
                           'claims': digest(self.claims), 'job': job}
        self.proof = {'source': 'reviewed-actions-and-plan-authority', 'evidence': 'e' * 64,
            'issued': 0, 'valid_until': 80, 'audience': self.claims['aud'], 'subject': self.claims['sub'],
            'protection': {'repository_id': a['repository_id'], 'ref': a['ref'],
                           'executor_sha': a['executor_sha'], 'protected': True},
            'job_contract': {'caller_workflow': CALLER, 'workflow': WORKFLOW,
                'executor_sha': a['executor_sha'], 'job': 'query-isolation', 'display_name': self.row['name']}}
        self.calls = []
        self.headers, self.status, self.tamper, self.unavailable = {}, 200, False, None
        self.context = ActionsContext(self, self, self, lambda: self.now, plan)

    def signature_verified_claims(self):
        if self.unavailable == 'signature': raise RuntimeError('no authenticated claims')
        return copy.deepcopy(self.claims)

    def exchange(self, request):
        self.calls.append(copy.deepcopy(request))
        if self.unavailable == 'rest': raise RuntimeError('no authenticated REST transport')
        body = self.page if request['path'].endswith('/jobs') else self.run
        return {'request': {} if self.tamper else copy.deepcopy(request), 'status': self.status,
                'headers': copy.deepcopy(self.headers), 'body': copy.deepcopy(body)}

    def verified_exchange(self, kind, binding):
        if self.unavailable == 'authority' or kind != 'actions-job-evidence' or binding != self.authorized:
            raise RuntimeError('no independent job/protection/exact plan-operation authorization')
        return {'binding': copy.deepcopy(binding), 'payload': copy.deepcopy(self.proof)}

    def read(self): return self.context.verified_exchange('actions-context', self.binding)


class ActionsEvidenceTests(unittest.TestCase):
    def test_distinct_job_check_run_ids_and_exact_attempt_requests(self):
        e = Evidence()
        result = e.read()
        job = result['payload']['execution']
        self.assertEqual(job['job_id'], '801')
        self.assertEqual(job['check_run_id'], '901')
        self.assertNotEqual(job['job_id'], job['check_run_id'])
        self.assertEqual(result['binding'], e.binding)
        self.assertEqual(result['payload']['plan'], e.plan)
        self.assertEqual(result['payload']['valid_until'], 80)
        self.assertEqual([r['path'] for r in e.calls], [
            '/repos/' + REPO + '/actions/runs/123/attempts/1',
            '/repos/' + REPO + '/actions/runs/123/attempts/1/jobs'])
        self.assertEqual([r['query'] for r in e.calls], [{}, {'per_page': 100, 'page': 1}])
        self.assertTrue(all(r['api'] == 'api.github.com' and r['method'] == 'GET' for r in e.calls))

    def test_claim_mismatches_and_stale_projection_reject_before_rest(self):
        faults = {'iss': 'https://foreign.invalid', 'repository': 'foreign/repo', 'repository_id': '999',
            'run_id': '456', 'run_attempt': '2', 'ref': 'refs/heads/main', 'ref_type': 'tag',
            'environment': 'Production', 'event_name': 'push', 'workflow_ref': 'other-workflow',
            'workflow_sha': 'c' * 40, 'job_workflow_ref': 'shared-release',
            'job_workflow_sha': 'd' * 40, 'check_run_id': '../901', 'exp': 5, 'iat': 6, 'nbf': 6}
        for key, value in faults.items():
            with self.subTest(key=key):
                e = Evidence()
                e.claims[key] = value
                with self.assertRaises(Breakpoint): e.read()
                self.assertFalse(e.calls)
        for missing in ('jti', 'exp', 'environment', 'check_run_id', 'job_workflow_sha'):
            e = Evidence()
            del e.claims[missing]
            with self.assertRaises(Breakpoint): e.read()
            self.assertFalse(e.calls)
        e = Evidence()
        e.binding['actor']['ref_protected'] = False
        with self.assertRaises(Breakpoint): e.read()
        self.assertFalse(e.calls)

    def test_run_attempt_repo_sha_workflow_and_job_correlations_fail_closed(self):
        changes = [lambda e: e.run.update(id=999), lambda e: e.run.update(run_attempt=2),
            lambda e: e.run['repository'].update(id=999),
            lambda e: e.run['repository'].update(full_name='foreign/repo'),
            lambda e: e.run.update(head_sha='d' * 40), lambda e: e.run.update(event='push'),
            lambda e: e.run.update(path=WORKFLOW), lambda e: e.run.update(referenced_workflows=[]),
            lambda e: e.row.update(check_run_url=API + '/check-runs/999'),
            lambda e: e.row.update(check_run_url='https://foreign.invalid/check-runs/901'),
            lambda e: e.row.update(name='deploy / release'), lambda e: e.row.update(id=802),
            lambda e: e.row.update(id=802, url=API + '/actions/jobs/802'),
            lambda e: e.claims.update(check_run_id='902'), lambda e: e.claims.update(aud='foreign-audience'),
            lambda e: e.row.update(run_id=456), lambda e: e.row.update(head_sha='c' * 40),
            lambda e: e.row.update(run_url=API + '/actions/runs/456'),
            lambda e: e.row.update(url='https://foreign.invalid/job/801')]
        for index, change in enumerate(changes):
            with self.subTest(case=index):
                e = Evidence()
                change(e)
                with self.assertRaises(Breakpoint): e.read()
                self.assertTrue(all(r['method'] == 'GET' for r in e.calls))

    def test_incomplete_ambiguous_redirected_or_unavailable_response_is_unknown(self):
        faults = [lambda e: e.page.update(total_count=2), lambda e: e.page.update(total_count=101),
            lambda e: e.page.update(jobs=[]), lambda e: e.page.update(total_count=None),
            lambda e: e.page.update(total_count=2, jobs=[e.row, dict(e.row, id=802)]),
            lambda e: e.page.update(total_count=2, jobs=[e.row, copy.deepcopy(e.row)]),
            lambda e: e.headers.update(Link='<https://foreign.invalid>; rel="next"'),
            lambda e: setattr(e, 'status', 302), lambda e: setattr(e, 'status', 404),
            lambda e: setattr(e, 'tamper', True)]
        for index, fault in enumerate(faults):
            with self.subTest(case=index):
                e = Evidence()
                fault(e)
                with self.assertRaises(Breakpoint): e.read()
                self.assertLessEqual(len(e.calls), 2)
        for source in ('signature', 'rest', 'authority'):
            e = Evidence()
            e.unavailable = source
            with self.assertRaises(Breakpoint): e.read()

    def test_exact_plan_operation_protection_and_reviewed_job_require_independent_source(self):
        changes = [lambda e: setattr(e.context, 'plan', 'f' * 64),
            lambda e: setattr(e.context, 'plan', None),
            lambda e: e.binding.update(operation='recover'),
            lambda e: e.proof['protection'].update(protected=False),
            lambda e: e.proof['protection'].update(executor_sha='d' * 40),
            lambda e: e.proof['job_contract'].update(job='release'),
            lambda e: e.proof.update(evidence=True), lambda e: e.proof.update(valid_until=5),
            lambda e: e.proof.update(audience='wrong-audience'),
            lambda e: e.proof.update(subject='wrong-subject'), lambda e: e.proof.update(source='environment')]
        for index, change in enumerate(changes):
            with self.subTest(case=index):
                e = Evidence()
                change(e)
                with self.assertRaises(Breakpoint): e.read()
        # Raw decoded fields / flags have no signature-verifier interface.
        e = Evidence()
        e.context.claims = dict(e.claims, verified=True)
        with self.assertRaises(Breakpoint): e.read()
        self.assertFalse(e.calls)

    def test_expiry_during_rest_cannot_emit_a_fresh_attestation(self):
        e = Evidence()
        exchange = e.exchange
        def slow_rest(request):
            result = exchange(request)
            if request['path'].endswith('/jobs'): e.now = 100
            return result
        e.exchange = slow_rest
        with self.assertRaises(Breakpoint): e.read()

    def test_candidate_composes_with_prepare_apply_and_existing_continuation(self):
        b = ContinuationBoundary()
        original = b.verified_exchange
        evidence = Evidence(b.actor, b.request, 'prepare', None)

        def boundary(kind, binding):
            if kind == 'actions-context': return evidence.context.verified_exchange(kind, binding)
            return original(kind, binding)

        b.verified_exchange = boundary
        plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
        saved = parse(b.objects.value)['authority']
        b.dispatch(plan, 'apply')
        evidence = Evidence(b.current, b.request, 'apply', plan['digest'])
        # The existing continuation authority must independently name these exact
        # distinct job/check-run IDs; context evidence alone cannot replace it.
        b.dispatch(plan, 'apply', job='801', check='901')
        state = execute(ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now), plan)
        self.assertEqual(len(b.provider.creates), 2)
        self.assertEqual(len(state['services']), 2)
        self.assertEqual(parse(b.objects.value)['authority'], saved)
        self.assertIsNone(parse(b.objects.value)['lease'])
        b.dispatch(plan, 'recover', run='800', job='801', check='901')
        evidence = Evidence(b.current, b.request, 'recover', plan['digest'])
        state = execute(ActionsAdapter(b, b.current, b.request, 'recover', lambda: b.now), plan)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        self.assertEqual(len(b.provider.deletes), 2)
        self.assertEqual(parse(b.objects.value)['authority'], saved)
        self.assertIsNone(parse(b.objects.value)['lease'])

    def test_context_failure_prevents_storage_and_provider_even_for_prepare(self):
        faults = [lambda e: e.row.update(name='deploy / release'),
            lambda e: e.row.update(check_run_url=API + '/check-runs/999'),
            lambda e: e.run.update(run_attempt=2), lambda e: e.page.update(total_count=2),
            lambda e: e.proof['protection'].update(protected=False),
            lambda e: e.proof['job_contract'].update(job='release'),
            lambda e: e.claims.update(exp=5), lambda e: e.claims.update(environment='Production')]
        for index, fault in enumerate(faults):
            with self.subTest(case=index):
                b = ContinuationBoundary()
                evidence = Evidence(b.actor, b.request, 'prepare', None)
                fault(evidence)
                original = b.verified_exchange
                def boundary(kind, binding):
                    if kind == 'actions-context': return evidence.context.verified_exchange(kind, binding)
                    return original(kind, binding)
                b.verified_exchange = boundary
                with self.assertRaises(Breakpoint):
                    execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
                self.assertFalse(b.objects.calls)
                self.assertFalse(b.calls)
                self.assertIsNone(b.objects.value)

    def test_wrong_original_plan_cannot_reach_existing_store_or_change_roles(self):
        b = ContinuationBoundary()
        plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
        b.dispatch(plan, 'apply', job='801', check='901')
        evidence = Evidence(b.current, b.request, 'apply', plan['digest'])
        evidence.context.plan = 'f' * 64
        original = b.verified_exchange
        def boundary(kind, binding):
            if kind == 'actions-context': return evidence.context.verified_exchange(kind, binding)
            return original(kind, binding)
        b.verified_exchange = boundary
        before = b.objects.value, b.objects.generation, len(b.objects.calls), copy.deepcopy(b.calls)
        with self.assertRaises(Breakpoint):
            execute(ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now), plan)
        self.assertEqual((b.objects.value, b.objects.generation, len(b.objects.calls), b.calls), before)
        self.assertFalse(b.provider.creates)

    def test_review_two_valid_authorities_with_different_plans_stop_before_plan_read(self):
        for operation in ('apply', 'recover'):
            with self.subTest(operation=operation):
                b = ContinuationBoundary()
                plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
                if operation == 'recover':
                    execute(ActionsAdapter(b, b.actor, b.request, 'apply', lambda: b.now), plan)
                b.dispatch(plan, operation, job='801', check='901')
                other = dict(plan, shared=dict(plan['shared'], uid='different-original-plan'))
                other['digest'] = digest({k: v for k, v in other.items() if k != 'digest'})
                evidence = Evidence(b.current, b.request, operation, other['digest'])
                # Both independent sources accept their own exact original plan;
                # neither is unavailable, tampered or internally inconsistent.
                self.assertEqual(evidence.read()['binding'], evidence.binding)
                self.assertEqual(b.verified_exchange('plan-continuation', b.approved)['binding'], b.approved)
                original = b.verified_exchange
                plan_reads = []
                def boundary(kind, binding):
                    if kind == 'actions-context': return evidence.context.verified_exchange(kind, binding)
                    if kind == 'plan-read': plan_reads.append(copy.deepcopy(binding))
                    return original(kind, binding)
                b.verified_exchange = boundary
                before = b.objects.value, b.objects.generation, len(b.objects.calls), copy.deepcopy(b.calls)
                caught = None
                try: execute(ActionsAdapter(b, b.current, b.request, operation, lambda: b.now), plan)
                except Breakpoint as exc: caught = exc
                self.assertIsNotNone(caught, 'disagreeing valid plans passed: plan-reads=%d provider-delta=%d' %
                                     (len(plan_reads), len(b.calls) - len(before[3])))
                self.assertFalse(plan_reads)
                self.assertEqual((b.objects.value, b.objects.generation, len(b.objects.calls), b.calls), before)

    def test_review_candidate_missing_plan_cannot_fall_back_to_legacy_context(self):
        b = ContinuationBoundary()
        plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
        b.dispatch(plan, 'apply', job='801', check='901')
        evidence = Evidence(b.current, b.request, 'apply', plan['digest'])
        original = b.verified_exchange
        reads = []
        def boundary(kind, binding):
            if kind == 'actions-context':
                result = evidence.context.verified_exchange(kind, binding)
                result['payload'].pop('plan', None)
                return result
            if kind == 'plan-read': reads.append(kind)
            return original(kind, binding)
        b.verified_exchange = boundary
        before = b.objects.value, b.objects.generation, len(b.objects.calls), copy.deepcopy(b.calls)
        with self.assertRaises(Breakpoint):
            execute(ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now), plan)
        self.assertFalse(reads)
        self.assertEqual((b.objects.value, b.objects.generation, len(b.objects.calls), b.calls), before)

    def test_review_fresh_context_plan_change_after_acquire_retains_lease(self):
        for operation in ('apply', 'recover'):
            with self.subTest(operation=operation):
                b = ContinuationBoundary()
                plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
                if operation == 'recover':
                    execute(ActionsAdapter(b, b.actor, b.request, 'apply', lambda: b.now), plan)
                b.dispatch(plan, operation, job='801', check='901')
                evidence = Evidence(b.current, b.request, operation, plan['digest'])
                original = b.verified_exchange
                acquired = {}
                def boundary(kind, binding):
                    nonlocal evidence
                    if kind == 'actions-context': return evidence.context.verified_exchange(kind, binding)
                    result = original(kind, binding)
                    if kind == 'checkpoint-acquire':
                        acquired.update(value=b.objects.value, generation=b.objects.generation,
                            calls=len(b.objects.calls), provider=copy.deepcopy(b.calls))
                        evidence = Evidence(b.current, b.request, operation, 'f' * 64)
                        evidence.read()  # Newly refreshed, independently accepted job authority.
                    return result
                b.verified_exchange = boundary
                with self.assertRaises(Breakpoint):
                    execute(ActionsAdapter(b, b.current, b.request, operation, lambda: b.now), plan)
                self.assertTrue(parse(acquired['value'])['lease'])
                self.assertEqual((b.objects.value, b.objects.generation, len(b.objects.calls), b.calls),
                    (acquired['value'], acquired['generation'], acquired['calls'], acquired['provider']))

    def test_review_release_alone_rechecks_the_same_execution_plan(self):
        b = ContinuationBoundary()
        plan = execute(ActionsAdapter(b, b.actor, b.request, 'prepare', lambda: b.now))
        b.dispatch(plan, 'apply', job='801', check='901')
        evidence = Evidence(b.current, b.request, 'apply', plan['digest'])
        original = b.verified_exchange
        def boundary(kind, binding):
            if kind == 'actions-context': return evidence.context.verified_exchange(kind, binding)
            return original(kind, binding)
        b.verified_exchange = boundary
        adapter = ActionsAdapter(b, b.current, b.request, 'apply', lambda: b.now)
        adapter.bind_plan(plan)
        with self.assertRaises(Breakpoint):
            with CheckpointJournal(adapter).locked(plan):
                held = b.objects.value, b.objects.generation, len(b.objects.calls), copy.deepcopy(b.calls)
                evidence = Evidence(b.current, b.request, 'apply', 'f' * 64)
                evidence.read()
        self.assertTrue(parse(held[0])['lease'])
        self.assertEqual((b.objects.value, b.objects.generation, len(b.objects.calls), b.calls), held)


if __name__ == '__main__': unittest.main()
