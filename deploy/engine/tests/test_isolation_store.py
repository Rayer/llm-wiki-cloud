"""Local-only JSON API simulator; NOT Cloud Storage/authentication qualification."""
import copy
import json
import threading
import unittest

from test_isolation_adapter import Boundary
import query_isolation as q
from isolation_adapter import ActionsAdapter, execute, WORKFLOW, CALLER
from isolation_store import CheckpointStore, KINDS, PREFIX, encode
from support import Breakpoint, digest


class Objects:
    def __init__(self):
        self.value, self.generation = None, 0
        self.calls, self.loss, self.unreadable = [], None, False
        self.lock = threading.Lock()  # Models server atomicity, never a client lock.
        self.before_post = None
        self.next_generation = None

    def exchange(self, request):
        self.calls.append(copy.deepcopy(request))
        if request['method'] == 'POST' and self.before_post:
            hook, self.before_post = self.before_post, None
            hook()
        with self.lock:
            query = request['query']
            status, body = 200, b''
            if request['method'] == 'GET':
                if self.unreadable: raise OSError('synthetic unavailable read')
                if self.value is None: status = 404
                elif query.get('alt') == 'media':
                    if query['ifGenerationMatch'] != str(self.generation): status = 412
                    else: body = self.value
                else:
                    body = encode({'bucket': 'synthetic-checkpoint-only.invalid',
                                   'name': self.name, 'generation': str(self.generation)})
            else:
                if int(query['ifGenerationMatch']) != self.generation:
                    status = 412
                else:
                    if self.loss != 'before':
                        self.name = query['name']
                        self.value = request['body']
                        self.generation = self.next_generation if self.next_generation is not None else self.generation + 1
                        self.next_generation = None
                        body = encode({'bucket': 'synthetic-checkpoint-only.invalid', 'name': self.name,
                                       'generation': str(self.generation)})
                    if self.loss:
                        loss, self.loss = self.loss, None
                        if loss == 'after-unreadable': self.unreadable = True
                        raise TimeoutError('synthetic lost write acknowledgement')
            return {'request': request, 'status': status, 'body': body}


class Attestor:
    def __init__(self, binding, holder, clock):
        self.binding, self.holder, self.clock = copy.deepcopy(binding), holder, clock
        self.available = True

    def verified_exchange(self, kind, binding):
        if not self.available or kind != 'checkpoint-store-admission' or binding != self.binding:
            raise RuntimeError('synthetic unverified custody')
        return {'binding': copy.deepcopy(binding), 'payload': {
            'bucket': 'synthetic-checkpoint-only.invalid', 'prefix': PREFIX,
            'principal': 'synthetic-storage-principal', 'holder': self.holder, 'evidence': 'a' * 64,
            'issued': 0, 'valid_until': 30000}}


class StoredBoundary(Boundary):
    def __init__(self):
        super().__init__()
        self.objects = Objects()
        self.origin = {'actor': self.actor, 'request': digest(self.request),
                       'workflow': WORKFLOW, 'caller_workflow': CALLER}
        self.restart('prepare-job')

    def restart(self, holder):
        clock = lambda: self.now
        self.attestor = Attestor(self.origin, holder, clock)
        self.store = CheckpointStore(self.origin, self.attestor, self.objects, clock)

    def verified_exchange(self, kind, binding):
        if kind not in KINDS: return super().verified_exchange(kind, binding)
        result = self.store.verified_exchange(kind, binding)
        # Cloud fixture has independent durable resources/operations, just as in
        # adapter tests; these aliases are not the checkpoint authority.
        if kind == 'plan-commit': self.plan = copy.deepcopy(binding['plan'])
        if kind == 'plan-read': self.plan = copy.deepcopy(result['payload']['plan'])
        if kind == 'checkpoint-acquire': self.state = copy.deepcopy(result['payload']['state'])
        if kind == 'checkpoint-cas': self.state = copy.deepcopy(binding['state'])
        return result


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.b = StoredBoundary()

    def adapter(self, operation):
        return ActionsAdapter(self.b, self.b.actor, self.b.request, operation, lambda: self.b.now)

    def prepare(self): return execute(self.adapter('prepare'))

    def call(self, kind, **extra):
        return self.b.store.verified_exchange(kind, dict(self.b.origin, **extra))['payload']

    def acquire(self, plan): return self.call('checkpoint-acquire', plan=plan['digest'])

    def cas(self, plan, lease, version, state):
        return self.call('checkpoint-cas', plan=plan['digest'], lease=lease, version=version,
                         state=state, state_digest=digest(state))

    def test_minimal_replay_new_clients_prepare_apply_recover_preserves_provider_ids(self):
        plan = self.prepare()
        self.b.restart('apply-job')
        execute(self.adapter('apply'), plan)
        self.b.restart('recover-job')
        state = execute(self.adapter('recover'), plan)
        self.assertTrue(all(row['status'] == 'deleted' for row in state['services'].values()))
        for row in state['services'].values():
            self.assertEqual(row['delete_operation'], row['delete_receipt']['operation'])
        self.assertEqual(len(self.b.provider.creates), 2)
        self.assertEqual(len(self.b.provider.deletes), 2)
        posts = [r for r in self.b.objects.calls if r['method'] == 'POST']
        self.assertEqual(posts[0]['query']['ifGenerationMatch'], '0')
        self.assertTrue(all('ifGenerationMatch' in r['query'] for r in posts))
        self.assertTrue(all(r['api'] == 'storage.googleapis.com' for r in self.b.objects.calls))

    def test_independent_clients_cannot_acquire_same_lease_or_use_old_cas(self):
        plan = self.prepare()
        held = self.acquire(plan)
        self.b.restart('other-job')
        with self.assertRaises(Breakpoint): self.acquire(plan)
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])
        self.b.restart('prepare-job')
        self.assertEqual(self.cas(plan, held['lease'], 0, held['state'])['version'], 1)
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])
        self.call('checkpoint-release', plan=plan['digest'], lease=held['lease'])
        new = self.acquire(plan)
        self.assertNotEqual(new['lease'], held['lease'])
        self.assertEqual(new['version'], 1)
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 1, held['state'])

    def test_generation_race_issues_one_conditional_write_and_stays_unknown(self):
        plan = self.prepare()
        held = self.acquire(plan)
        def interleave(): self.b.objects.generation += 1
        self.b.objects.before_post = interleave
        before = len([r for r in self.b.objects.calls if r['method'] == 'POST'])
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])
        self.assertEqual(len([r for r in self.b.objects.calls if r['method'] == 'POST']), before + 1)
        self.assertEqual(self.b.store.read()[0]['version'], 0)

    def test_interleaved_independent_acquire_only_one_holder_wins(self):
        plan = self.prepare()
        first = self.b.store
        second = CheckpointStore(self.b.origin, Attestor(self.b.origin, 'second-job', lambda: self.b.now),
                                 self.b.objects, lambda: self.b.now)
        acquired = []
        def other_client():
            acquired.append(second.verified_exchange('checkpoint-acquire',
                            dict(self.b.origin, plan=plan['digest']))['payload'])
        self.b.objects.before_post = other_client
        with self.assertRaises(Breakpoint): first.verified_exchange('checkpoint-acquire',
                                           dict(self.b.origin, plan=plan['digest']))
        self.assertEqual(len(acquired), 1)
        self.assertEqual(self.b.store.read()[0]['lease']['holder'], 'second-job')

    def test_generation_change_between_metadata_and_media_is_unknown(self):
        self.prepare()
        original = self.b.objects.exchange
        changed = False
        def race(request):
            nonlocal changed
            result = original(request)
            if request['method'] == 'GET' and request['query'] == {'alt': 'json'} and not changed:
                changed = True
                self.b.objects.generation += 1
            return result
        self.b.objects.exchange = race
        with self.assertRaises(Breakpoint): self.call('plan-read')

    def test_lost_ack_reconciles_exact_committed_bytes_without_resend(self):
        plan = self.prepare()
        held = self.acquire(plan)
        self.b.objects.loss = 'after'
        before = len([r for r in self.b.objects.calls if r['method'] == 'POST'])
        ack = self.cas(plan, held['lease'], 0, held['state'])
        self.assertEqual(ack['version'], 1)
        self.assertEqual(len([r for r in self.b.objects.calls if r['method'] == 'POST']), before + 1)
        self.b.restart('prepare-job')
        self.assertEqual(self.b.store.read()[0]['version'], 1)
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])

    def test_review_unique_decreasing_generation_commits(self):
        plan = self.prepare()
        held = self.acquire(plan)
        self.b.objects.generation = 100
        self.b.objects.next_generation = 99
        before = len([r for r in self.b.objects.calls if r['method'] == 'POST'])
        self.assertEqual(self.cas(plan, held['lease'], 0, held['state'])['version'], 1)
        self.assertEqual(self.b.objects.generation, 99)
        posts = [r for r in self.b.objects.calls if r['method'] == 'POST']
        self.assertEqual(len(posts), before + 1)
        self.assertEqual(posts[-1]['query']['ifGenerationMatch'], '100')

    def test_review_generation_confirmation_still_requires_new_exact_content_and_ack(self):
        for fault in ('same-generation', 'incorrect-ack', 'different-bytes'):
            with self.subTest(fault=fault):
                self.b = StoredBoundary()
                plan = self.prepare()
                held = self.acquire(plan)
                self.b.objects.generation = 100
                self.b.objects.next_generation = 100 if fault == 'same-generation' else 99
                original = self.b.objects.exchange
                def corrupt(request):
                    result = original(request)
                    if request['method'] == 'POST':
                        if fault == 'incorrect-ack':
                            metadata = json.loads(result['body'])
                            metadata['generation'] = '98'
                            result['body'] = encode(metadata)
                        elif fault == 'different-bytes':
                            value = json.loads(self.b.objects.value)
                            value['write_id'] = 'different-nonce'
                            self.b.objects.value = encode(value)
                    return result
                self.b.objects.exchange = corrupt
                before = len([r for r in self.b.objects.calls if r['method'] == 'POST'])
                with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])
                self.assertEqual(len([r for r in self.b.objects.calls if r['method'] == 'POST']), before + 1)
                self.assertFalse(self.b.provider.creates)

    def test_review_current_version_cas_cannot_erase_or_replace_committed_state(self):
        cases = ('disappear', 'intent', 'pending-operation', 'record-operation', 'uid', 'etag', 'status',
                 'deleted-status', 'delete-intent', 'delete-operation', 'delete-receipt',
                 'issuance', 'verification', 'history-drop', 'history-rewrite')
        for fault in cases:
            with self.subTest(fault=fault):
                self.b = StoredBoundary()
                plan = self.prepare()
                execute(self.adapter('apply'), plan)
                if fault in cases[7:]: execute(self.adapter('recover'), plan)
                held = self.acquire(plan)
                state = copy.deepcopy(held['state'])
                row = state['services'][q.SERVICES[0]]
                if fault == 'disappear': state['services'] = {}
                elif fault == 'intent':
                    row['intent'] = row['record']['intent'] = 'b' * 64
                elif fault == 'pending-operation': row['pending_operation'] = q.PARENT + '/operations/substitute'
                elif fault == 'record-operation': row['record']['operation'] = q.PARENT + '/operations/substitute'
                elif fault == 'uid': row['record']['uid'] = 'substitute-uid'
                elif fault == 'etag': row['record']['etag'] = 'substitute-etag'
                elif fault == 'status': row['status'] = 'create-unconfirmed'
                elif fault == 'deleted-status': row['status'] = 'delete-unconfirmed'
                elif fault == 'delete-intent':
                    del row['delete_intent']
                    del row['delete_operation']
                    del row['delete_receipt']
                    row['status'] = 'ready'
                elif fault == 'delete-operation':
                    row['delete_operation'] = row['delete_receipt']['operation'] = q.PARENT + '/operations/substitute'
                elif fault == 'delete-receipt':
                    del row['delete_receipt']
                    row['status'] = 'delete-unconfirmed'
                elif fault == 'issuance': del state['issuance_receipt']
                elif fault == 'verification': del state['grant_verification']
                elif fault == 'history-drop': state['events'] = []
                else: state['events'][0]['stage'] = 'rewritten'
                before = (self.b.objects.value, self.b.objects.generation,
                          len([r for r in self.b.objects.calls if r['method'] == 'POST']),
                          len(self.b.provider.creates), len(self.b.provider.deletes))
                with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], held['version'], state)
                self.assertEqual((self.b.objects.value, self.b.objects.generation,
                                  len([r for r in self.b.objects.calls if r['method'] == 'POST']),
                                  len(self.b.provider.creates), len(self.b.provider.deletes)), before)

    def test_review_pending_and_reconciled_operations_remain_legal_across_clients(self):
        plan = self.prepare()
        self.b.pending = True
        with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
        self.b.restart('resume-create')
        execute(self.adapter('apply'), plan)
        self.b.pending_delete = True
        with self.assertRaises(Breakpoint): execute(self.adapter('recover'), plan)
        self.b.restart('resume-delete')
        state = execute(self.adapter('recover'), plan)
        self.assertTrue(all(r['status'] == 'deleted' for r in state['services'].values()))
        self.assertEqual(len(self.b.provider.creates), 2)
        self.assertEqual(len(self.b.provider.deletes), 2)
        held = self.acquire(plan)
        self.assertEqual(self.cas(plan, held['lease'], held['version'], held['state'])['version'], held['version'] + 1)

    def test_terminal_receipt_requires_stored_original_parent_delete_operation(self):
        for fault in ('missing', 'null', 'empty', 'foreign', 'wrong-receipt', 'null-receipt'):
            with self.subTest(fault=fault):
                self.b = StoredBoundary()
                plan = self.prepare()
                execute(self.adapter('apply'), plan)
                held = self.acquire(plan)
                state = copy.deepcopy(held['state'])
                name = q.SERVICES[0]
                row = state['services'][name]
                record = row['record']
                row.update(status='delete-unconfirmed', delete_intent={
                    'name': name, 'uid': record['uid'], 'etag': record['etag'],
                    'plan': plan['digest'], 'create_operation': record['operation']})
                pending = self.cas(plan, held['lease'], held['version'], state)
                operation = q.PARENT + '/operations/delete-fixture'
                if fault in ('missing', 'null'): operation = None
                elif fault == 'empty': operation = ''
                elif fault == 'foreign': operation = 'projects/foreign/locations/elsewhere/operations/delete'
                if fault != 'missing': row['delete_operation'] = operation
                receipt_operation = q.PARENT + '/operations/substitute' if fault == 'wrong-receipt' else operation
                if fault == 'null-receipt': receipt_operation = None
                row.update(status='deleted', delete_receipt={
                    'terminal': True, 'operation': receipt_operation, 'deleted_uid': record['uid']})
                before = (self.b.objects.value, self.b.objects.generation,
                          len([r for r in self.b.objects.calls if r['method'] == 'POST']))
                with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], pending['version'], state)
                self.assertEqual((self.b.objects.value, self.b.objects.generation,
                                  len([r for r in self.b.objects.calls if r['method'] == 'POST'])), before)
                self.assertEqual(self.b.store.read()[0]['version'], pending['version'])
                self.assertEqual(self.b.store.read()[0]['state']['services'][name]['status'], 'delete-unconfirmed')
                self.assertFalse(self.b.provider.deletes)

    def test_unconfirmed_or_unreadable_commit_never_authorizes_provider_send(self):
        for loss in ('before', 'after-unreadable'):
            with self.subTest(loss=loss):
                self.b = StoredBoundary()
                plan = self.prepare()
                original = self.b.objects.exchange
                writes = 0
                def lose_intent(request):
                    nonlocal writes
                    if request['method'] == 'POST':
                        writes += 1
                        # acquire is first, before-create snapshot second, intent third.
                        if writes == 3: self.b.objects.loss = loss
                    return original(request)
                self.b.objects.exchange = lose_intent
                with self.assertRaises(Breakpoint): execute(self.adapter('apply'), plan)
                self.assertFalse(self.b.provider.creates)

    def test_original_plan_and_subjects_cannot_be_substituted_even_with_fresh_client(self):
        plan = self.prepare()
        subjects = copy.deepcopy(self.b.roles)
        self.b.restart('new-job')
        for change in ('plan', 'subjects'):
            authority = {'plan': copy.deepcopy(plan), 'subjects': {k: v['subject'] for k, v in subjects.items()}}
            if change == 'plan':
                authority['plan']['shared']['uid'] = 'substituted'
                authority['plan']['digest'] = digest({k: v for k, v in authority['plan'].items() if k != 'digest'})
            else: authority['subjects']['publisher'] = 'different-publisher'
            before = self.b.objects.generation
            with self.assertRaises(Breakpoint): self.call('plan-commit', **authority)
            self.assertEqual(self.b.objects.generation, before)

    def test_malformed_foreign_and_duplicate_json_are_unknown(self):
        self.prepare()
        original = self.b.objects.value
        for change in ('foreign', 'version', 'state', 'duplicate'):
            value = json.loads(original)
            if change == 'foreign': value['binding']['request'] = 'b' * 64
            elif change == 'version': value['version'] = True
            elif change == 'state': value['state']['services'][q.SERVICES[0]] = None
            data = b'{"schema":1,"schema":1}' if change == 'duplicate' else encode(value)
            self.b.objects.value = data
            with self.subTest(change=change), self.assertRaises(Breakpoint): self.call('plan-read')
        self.b.objects.value = original

    def test_missing_admission_and_foreign_request_stop_before_storage(self):
        self.b.attestor.available = False
        with self.assertRaises(Breakpoint): self.call('plan-read')
        self.assertFalse(self.b.objects.calls)
        self.b.attestor.available = True
        foreign = dict(self.b.origin, request='c' * 64)
        with self.assertRaises(Breakpoint): self.b.store.verified_exchange('plan-read', foreign)
        self.assertFalse(self.b.objects.calls)
        for method, query in [('DELETE', {}), ('GET', {'alt': 'media'}),
                              ('POST', {'uploadType': 'media', 'name': 'other/object', 'ifGenerationMatch': '0'})]:
            with self.subTest(method=method), self.assertRaises(Breakpoint):
                self.b.store.request(method, query, b'{}' if method == 'POST' else None)
        self.assertFalse(self.b.objects.calls)

    def test_expired_lease_cannot_write_or_be_implicitly_stolen(self):
        plan = self.prepare()
        held = self.acquire(plan)
        self.b.now = 65
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])
        self.b.restart('other-job')
        with self.assertRaises(Breakpoint): self.acquire(plan)

    def test_expiry_during_commit_returns_unknown_even_when_bytes_committed(self):
        plan = self.prepare()
        held = self.acquire(plan)
        original = self.b.objects.exchange
        def slow_write(request):
            result = original(request)
            if request['method'] == 'POST': self.b.now = 65
            return result
        self.b.objects.exchange = slow_write
        with self.assertRaises(Breakpoint): self.cas(plan, held['lease'], 0, held['state'])
        self.assertEqual(self.b.store.read()[0]['version'], 1)


if __name__ == '__main__': unittest.main()
