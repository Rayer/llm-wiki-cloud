"""Formal DEV boundary contracts, injected only; no network, SDK or CLI entry.

verified_exchange must independently authenticate issuer, signature, audience,
freshness and provenance BEFORE returning {binding, payload}. Neither a JSON
verified flag nor an Actions environment variable implements that trust boundary.
No real boundary is installed by this module or by the canonical Actions job.
"""
import copy
import re
from contextlib import contextmanager

import query_isolation as q
from support import Breakpoint, digest

WORKFLOW = '.github/workflows/cd.yml'
CALLER = '.github/workflows/deploy-dev.yml'
CLEANUP = ('publisher_grant', 'invoker', 'wif_binding', 'runtime_iam', 'acl', 'synthetic_data')


def job_projection(job, actor):
    q.need(isinstance(job, dict) and set(job) == {'run_id', 'run_attempt', 'job', 'job_id', 'check_run_id'} and
           job['job'] == 'query-isolation' and job['run_id'] == actor['run_id'] and
           job['run_attempt'] == actor['run_attempt'] and
           all(isinstance(job[k], str) and re.fullmatch(r'[1-9][0-9]*', job[k])
               for k in ('run_id', 'run_attempt', 'job_id', 'check_run_id')), 'adapter-job-projection')


def continuation_scope(relation, origin):
    """Validate projections only; an independent verifier must authorize them."""
    q.need(isinstance(relation, dict) and set(relation) == {'origin', 'plan', 'execution'} and
           relation['origin'] == origin and q.sha(relation['plan']), 'adapter-continuation-origin')
    current = relation['execution']
    q.need(isinstance(current, dict) and set(current) == set(origin) | {'operation', 'job'} and
           current['operation'] in ('apply', 'recover'), 'adapter-continuation-operation')
    q.authority(current['actor'])
    q.need({k: v for k, v in current.items() if k not in ('actor', 'operation', 'job')} ==
           {k: v for k, v in origin.items() if k != 'actor'} and
           {k: v for k, v in current['actor'].items() if k not in ('run_id', 'run_attempt')} ==
           {k: v for k, v in origin['actor'].items() if k not in ('run_id', 'run_attempt')},
           'adapter-continuation-scope')
    job_projection(current['job'], current['actor'])


class ActionsAdapter:
    def __init__(self, boundary, actor, request, operation, clock):
        q.authority(actor)
        q.request_contract(request)
        q.need(operation in q.OPERATIONS, 'adapter-operation')
        self.boundary, self.clock = boundary, clock
        self.actor, self.request = copy.deepcopy(actor), copy.deepcopy(request)
        self.operation = operation
        self.binding = {'actor': self.actor, 'request': digest(request),
                        'workflow': WORKFLOW, 'caller_workflow': CALLER}
        self.execution_binding = copy.deepcopy(self.binding)
        self.job, self.continuation, self.custody = None, None, None
        self.validated_plan = None
        self.context()

    def receipt(self, kind, binding):
        try:
            result = self.boundary.verified_exchange(kind, copy.deepcopy(binding))
        except Exception:
            q.need(False, 'adapter-' + kind + '-unknown')
        q.need(isinstance(result, dict) and set(result) == {'binding', 'payload'} and
               result['binding'] == binding, 'adapter-' + kind + '-binding')
        q.need(isinstance(result['payload'], dict), 'adapter-' + kind + '-payload')
        return copy.deepcopy(result['payload'])

    def context(self):
        value = self.receipt('actions-context', dict(self.execution_binding, operation=self.operation))
        actor = self.execution_binding['actor']
        q.need(value.get('event_name') == 'workflow_dispatch' and
               value.get('workflow_ref') == 'Rayer/llm-wiki-cloud/' + CALLER + '@' + actor['ref'] and
               value.get('workflow_sha') == actor['executor_sha'] and
               value.get('job_workflow_ref') == 'Rayer/llm-wiki-cloud/' + WORKFLOW + '@' + actor['ref'] and
               value.get('job_workflow_sha') == actor['executor_sha'] and type(value.get('issued')) is int and
               type(value.get('valid_until')) is int and
               value['issued'] <= self.clock() < value['valid_until'], 'adapter-actions-attestation')
        job = value.get('execution')
        if 'execution' in value:
            job_projection(job, actor)
        if 'plan' in value or job is not None:
            q.need((self.operation == 'prepare' and value.get('plan') is None) or
                   (self.operation != 'prepare' and q.sha(value.get('plan')) and
                    (self.validated_plan is None or value['plan'] == self.validated_plan)),
                   'adapter-actions-plan-mismatch')
        q.need(self.job is None or self.job == job, 'adapter-actions-job-changed')
        self.job = copy.deepcopy(job)
        if self.continuation is not None:
            self.authorize_continuation()

    def authorize_continuation(self):
        value = self.receipt('plan-continuation', self.continuation)
        q.need(set(value) == {'source', 'custody', 'evidence', 'issued', 'valid_until'} and
               value['source'] == 'committed-plan-authority' and q.sha(value['evidence']) and
               type(value['issued']) is int and type(value['valid_until']) is int and
               value['issued'] <= self.clock() < value['valid_until'], 'adapter-continuation-unknown')
        custody = value['custody']
        q.need(isinstance(custody, dict) and set(custody) == {'bucket', 'prefix', 'principal'} and
               all(q.nonempty(v) for v in custody.values()) and
               (self.custody is None or self.custody == custody), 'adapter-continuation-custody')
        self.custody = copy.deepcopy(custody)

    def bind_plan(self, plan):
        q.need(plan.get('digest') == digest({k: v for k, v in plan.items() if k != 'digest'}) and
               plan.get('request') == self.request, 'adapter-continuation-plan')
        q.authority(plan['authority'])
        q.need(self.validated_plan in (None, plan['digest']), 'adapter-execution-plan-changed')
        self.validated_plan = plan['digest']
        self.context()  # Bind fresh job evidence to the actual plan before plan-read.
        origin = dict(self.execution_binding, actor=copy.deepcopy(plan['authority']))
        if origin != self.execution_binding or self.job is not None:
            relation = {'origin': origin, 'plan': plan['digest'],
                        'execution': dict(self.execution_binding, operation=self.operation, job=self.job)}
            continuation_scope(relation, origin)
            self.continuation = copy.deepcopy(relation)
            self.authorize_continuation()  # Before plan-read or any storage access.
            self.binding = dict(origin, continuation=self.continuation, custody=self.custody)
            # The engine's immutable ownership projection stays original. The
            # current authenticated executor is separately retained above.
            self.actor = copy.deepcopy(plan['authority'])

    def scoped(self, plan):
        self.context()
        q.need(plan['authority'] == self.actor and plan['request'] == self.request and
               (self.job is None or self.validated_plan == plan['digest']),
               'adapter-plan-scope')
        return dict(self.binding, plan=plan['digest'])

    def identity(self):
        self.context()
        return copy.deepcopy(self.actor)

    def verify_inputs(self, request):
        q.need(request == self.request, 'adapter-input-change')
        evidence = self.receipt('sealed-inputs', self.binding)
        # Independent publisher/service readers attest the SAME generation.
        q.need(evidence.get('request') == request and evidence.get('data') == request['data'],
               'adapter-inputs-unverified')
        self.roles = self.receipt('qualified-subjects', self.binding)
        q.need(set(self.roles) == {'publisher', 'issuer', 'revoker', 'qa'}, 'adapter-subjects')
        for role, row in self.roles.items():
            q.need(isinstance(row, dict) and
                   set(row) == {'subject', 'evidence', 'data', 'qa_actor', 'issuer', 'audience'} and
                   q.nonempty(row['subject']) and q.sha(row['evidence']) and
                   row['data'] == request['data'] and row['qa_actor'] == self.actor['qa_actor'] and
                   row['issuer'] == self.actor['issuer'] and row['audience'] == self.actor['audience'],
                   'adapter-qualified-' + role)
        if hasattr(self, 'subjects'):
            q.need(self.subjects == {role: row['subject'] for role, row in self.roles.items()},
                   'adapter-original-subjects-changed')
        return True

    def capabilities(self):
        value = self.receipt('capabilities', self.binding)
        q.need(set(value) <= set(q.CAPABILITIES) and all(type(v) is bool for v in value.values()),
               'adapter-capabilities-shape')
        return value

    def shared(self):
        value = self.receipt('shared-dev', self.binding)
        q.shared_snapshot(value)
        return value

    def _send(self, method, path, query=None, body=None):
        self.context()
        operation_path = re.fullmatch(re.escape(q.PARENT) + r'/operations/[A-Za-z0-9_-]+', path)
        q.need((method == 'GET' and (path in q.SERVICES or operation_path)) or
               (method == 'POST' and self.operation == 'apply' and path == q.PARENT + '/services' and
                query in ({'serviceId': name.rsplit('/', 1)[1]} for name in q.SERVICES)) or
               (method == 'DELETE' and self.operation == 'recover' and path in q.SERVICES and
                isinstance(query, dict) and set(query) == {'etag'} and q.nonempty(query['etag'])),
               'adapter-provider-route')
        request = {'api': 'run.googleapis.com/v2', 'method': method, 'path': path,
                   'query': query or {}, 'body': body}
        # All callers construct paths; there is no arbitrary target/URL argument.
        try:
            result = self.boundary.exchange(copy.deepcopy(request))
        except Exception:
            q.need(False, 'adapter-provider-response-unknown')
        q.need(isinstance(result, dict) and set(result) == {'request', 'status', 'body'} and
               result['request'] == request and type(result['status']) is int and
               isinstance(result['body'], dict), 'adapter-provider-response-binding')
        return result

    def observe(self, name):
        q.need(name in q.SERVICES, 'adapter-target')
        result = self._send('GET', name)
        if result['status'] == 404:
            # An HTTP 404 alone may hide permissions or an incorrect parent.
            absence = self.receipt('service-absence', dict(self.binding, name=name))
            q.need(absence == {'authoritative_absent': True}, 'adapter-absence')
            return absence
        q.need(result['status'] == 200 and result['body'].get('name') == name,
               'adapter-service-read')
        return result['body']

    def operation_result(self, value):
        name = value.get('name', '')
        q.need(q.nonempty(name) and
               re.fullmatch(re.escape(q.PARENT) + r'/operations/[A-Za-z0-9_-]+', name) is not None,
               'adapter-operation-ref')
        return name

    def record(self, plan, name, intent, operation):
        raw = self.observe(name)
        record = self.receipt('create-ownership', dict(self.scoped(plan), name=name,
                              intent=intent, operation=operation, service=digest(raw)))
        q.need(set(record) == {'name', 'plan', 'intent', 'creator', 'ownership_authority',
                              'uid', 'etag', 'operation', 'image', 'config', 'data',
                              'runtime', 'caller', 'public_aliases', 'ready'},
               'adapter-private-record-shape')
        q.owned(record, plan, name, intent)
        q.need(record['uid'] == raw.get('uid') and record['etag'] == raw.get('etag') and
               record['operation'] == operation, 'adapter-provider-uid-etag')
        return record

    def create(self, name, plan, intent):
        q.need(self.operation == 'apply' and name in q.SERVICES, 'adapter-create-route')
        q.need(self.clock() < plan['request']['deadline'], 'adapter-create-expired')
        # The reviewed renderer/seal validator is external, never inferred from
        # labels or an image alone. Its exact body is independently attested.
        body = self.receipt('create-body', dict(self.scoped(plan), name=name, intent=intent))
        response = self._send('POST', q.PARENT + '/services',
                             {'serviceId': name.rsplit('/', 1)[1]}, body)
        q.need(response['status'] == 200, 'adapter-create-unconfirmed')
        operation = self.operation_result(response['body'])
        if response['body'].get('done') is not True or response['body'].get('error'):
            return {'operation': operation, 'ready': False}
        try:
            return self.record(plan, name, intent, operation)
        except Breakpoint:
            # Preserve the acknowledged LRO even when readback/ownership fails.
            return {'operation': operation, 'ready': False}

    def reconcile(self, name, intent, retained):
        q.need(name in q.SERVICES, 'adapter-target')
        # No retained operation: only authoritative create audit may recover it.
        operation = retained.get('operation') if retained else None
        if not operation:
            audit = self.receipt('create-audit', dict(self.binding, name=name, intent=intent))
            operation = audit.get('operation')
        self.operation_result({'name': operation})
        response = self._send('GET', operation)
        q.need(response['status'] == 200 and self.operation_result(response['body']) == operation and
               response['body'].get('done') is True and not response['body'].get('error'),
               'adapter-create-pending')
        # The checkpoint plan is bound by the durable journal before reconciliation.
        return self.record(self.plan, name, intent, operation)

    def delete_owned(self, deletion):
        q.need(self.operation == 'recover' and deletion['name'] in q.SERVICES and
               deletion['plan'] == self.plan['digest'], 'adapter-delete-route')
        self.cleanup_authorization(self.plan, self.clock())
        # Cloud Run has etag but NO UID request parameter. A verified exact-UID
        # qualification is mandatory; documentation alone cannot satisfy it.
        proof = self.receipt('conditional-delete-qualified', dict(self.scoped(self.plan),
                             deletion=deletion))
        q.need(q.sha(proof.get('qualification')) and proof.get('uid') == deletion['uid'] and
               proof.get('etag') == deletion['etag'], 'adapter-delete-fencing-unverified')
        response = self._send('DELETE', deletion['name'], {'etag': deletion['etag']})
        q.need(response['status'] == 200, 'adapter-delete-unconfirmed')
        operation = self.operation_result(response['body'])
        if response['body'].get('done') is not True or response['body'].get('error'):
            return {'operation': operation, 'terminal': False}
        try:
            return self.deletion_receipt(deletion, operation)
        except Breakpoint:
            # Retain the provider's acknowledged LRO, never a substituted receipt.
            return {'operation': operation, 'terminal': False}

    def deletion_receipt(self, deletion, operation):
        value = self.receipt('delete-ownership', dict(self.scoped(self.plan),
                             deletion=deletion, operation=operation))
        q.need(set(value) == {'terminal', 'operation', 'deleted_uid'}, 'adapter-delete-receipt-shape')
        q.need(value['terminal'] is True and value['operation'] == operation and
               value['deleted_uid'] == deletion['uid'], 'adapter-delete-receipt-binding')
        return value

    def reconcile_delete(self, deletion, operation):
        q.need(operation is not None, 'adapter-delete-operation-unknown')
        self.operation_result({'name': operation})
        response = self._send('GET', operation)
        q.need(response['status'] == 200 and self.operation_result(response['body']) == operation and
               response['body'].get('done') is True and not response['body'].get('error'),
               'adapter-delete-pending')
        return self.deletion_receipt(deletion, operation)

    def grant_issuance(self, plan):
        value = self.receipt('grant-issuance', dict(self.scoped(plan), issuer=self.roles['issuer']))
        if value.get('status') == 'issued':
            q.need(value.get('binding', {}).get('auth_operator') == self.roles['revoker']['subject'],
                   'adapter-revoker-binding')
        return value

    def revocation(self, plan):
        # External stop/revoke/probe operators retain the route until exact
        # product denial; no token, issuer mutation or probe transport here.
        return self.receipt('revocation-events', dict(self.scoped(plan), roles=self.roles))

    def cleanup_authorization(self, plan, now):
        value = self.receipt('cleanup-authority', self.scoped(plan))
        q.need(value.get('plan') == plan['digest'] and value.get('operator') == self.actor['operator'] and
               value.get('actions') == ['cleanup-owned', 'delete-owned'] and
               type(value.get('issued')) is int and type(value.get('valid_until')) is int and
               value['issued'] <= self.clock() < value['valid_until'],
               'adapter-cleanup-expired')
        return value

    def cleanup(self, kind, plan):
        q.need(self.operation == 'recover' and kind in CLEANUP, 'adapter-cleanup-route')
        self.cleanup_authorization(plan, self.clock())
        # Exact per-binding delta/prestate/retention removal remains external.
        # A verified completion receipt is not an instruction to mutate IAM.
        value = self.receipt('cleanup-complete', dict(self.scoped(plan), kind=kind, roles=self.roles))
        q.need(set(value) == {'kind', 'plan', 'owned_only', 'readback'}, 'adapter-cleanup-receipt-shape')
        return value


class CheckpointJournal:
    """Remote lease + CAS protocol; the backing authority is NOT implemented."""
    def __init__(self, adapter):
        self.adapter = adapter

    @contextmanager
    def locked(self, plan):
        a = self.adapter
        binding = a.scoped(plan)
        a.plan = plan
        value = a.receipt('checkpoint-acquire', binding)
        q.need(q.nonempty(value.get('lease')) and type(value.get('version')) is int and
               value['version'] >= 0, 'adapter-checkpoint-lease')
        state, version, lease = value.get('state'), value['version'], value['lease']
        q.need(isinstance(state, dict) and state.get('plan') == plan['digest'], 'checkpoint-plan')
        try:
            def save():
                nonlocal version
                a.context()
                ack = a.receipt('checkpoint-cas', dict(binding, lease=lease, version=version,
                                state=state, state_digest=digest(state)))
                q.need(ack == {'version': version + 1, 'state_digest': digest(state),
                              'durability': 'committed'}, 'adapter-checkpoint-uncommitted')
                version += 1
            yield state, save
        finally:
            q.need(a.scoped(plan) == binding, 'adapter-checkpoint-release-binding')
            a.receipt('checkpoint-release', dict(binding, lease=lease))


def execute(adapter, plan=None):
    """Injected operation contract for the existing job; not a dispatch/CLI API."""
    a = adapter
    a.context()
    if a.operation == 'prepare':
        plan = q.prepare(a.actor, a.request, a, a.clock())
        authority = {'plan': plan, 'subjects': {role: row['subject'] for role, row in a.roles.items()}}
        ack = a.receipt('plan-commit', dict(a.binding, **authority))
        q.need(ack == {'digest': digest(authority), 'durability': 'committed'},
               'adapter-plan-uncommitted')
        return plan
    q.need(isinstance(plan, dict), 'adapter-retained-plan-required')
    a.bind_plan(plan)
    authority = a.receipt('plan-read', a.binding)
    q.need(set(authority) == {'plan', 'subjects'} and authority['plan'] == plan,
           'adapter-retained-plan-mismatch')
    a.subjects = authority['subjects']
    q.need(isinstance(a.subjects, dict) and set(a.subjects) == {'publisher', 'issuer', 'revoker', 'qa'} and
           all(q.nonempty(subject) for subject in a.subjects.values()), 'adapter-original-subjects-missing')
    a.plan = plan
    journal = CheckpointJournal(a)
    if a.operation == 'apply':
        return q.apply(plan, a.actor, a, journal, a.clock())
    # validate before reading any issuer/publisher receipt.
    q.validate(plan, a.actor, a, a.clock(), recovery=True)
    return q.recover(plan, a.actor, a, journal, a.revocation(plan), a.clock())
