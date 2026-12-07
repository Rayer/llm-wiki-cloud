"""Offline-review GCS JSON API checkpoint candidate; no installed transport/auth.

The injected attestor authenticates Actions/store custody. The injected transport
must authenticate storage.googleapis.com, prohibit retries/redirects and return
uncached responses. This module never obtains credentials or performs network IO.
"""
import copy
import json
import re
import uuid
from urllib.parse import quote

import query_isolation as q
from isolation_adapter import WORKFLOW, CALLER, continuation_scope
from support import Breakpoint, digest

PREFIX = 'lwc500/checkpoints/v1/'
KINDS = ('plan-commit', 'plan-read', 'checkpoint-acquire', 'checkpoint-cas', 'checkpoint-release')
BASE_KEYS = {'actor', 'request', 'workflow', 'caller_workflow'}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def parse(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            q.need(key not in result, 'store-duplicate-key')
            result[key] = value
        return result
    try:
        q.need(isinstance(data, bytes) and len(data) <= 1024 * 1024, 'store-body-bound')
        return json.loads(data, object_pairs_hook=unique,
                          parse_constant=lambda _: q.need(False, 'store-nonfinite'))
    except (ValueError, TypeError, UnicodeError):
        q.need(False, 'store-json')


class CheckpointStore:
    def __init__(self, binding, attestor, transport, clock):
        q.need(isinstance(binding, dict) and set(binding) in (BASE_KEYS, BASE_KEYS | {'continuation', 'custody'}) and q.sha(binding.get('request')) and
               binding.get('workflow') == WORKFLOW and binding.get('caller_workflow') == CALLER,
               'store-origin')
        q.authority(binding['actor'])  # Shape only, not an attestation substitute.
        self.access_binding = copy.deepcopy(binding)
        self.binding = {k: copy.deepcopy(binding[k]) for k in BASE_KEYS}
        if 'continuation' in binding:
            continuation_scope(binding['continuation'], self.binding)
        self.attestor, self.transport, self.clock = attestor, transport, clock
        self.scope = None
        self.admission()

    def admission(self):
        try:
            receipt = self.attestor.verified_exchange('checkpoint-store-admission', copy.deepcopy(self.access_binding))
        except Exception:
            q.need(False, 'store-attestation-unavailable')
        q.need(isinstance(receipt, dict) and set(receipt) == {'binding', 'payload'} and
               receipt['binding'] == self.access_binding, 'store-attestation-binding')
        value = receipt['payload']
        q.need(isinstance(value, dict) and set(value) == {'bucket', 'prefix', 'principal', 'holder',
               'evidence', 'issued', 'valid_until'} and
               isinstance(value['bucket'], str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,220}[a-z0-9]', value['bucket']) and
               value['prefix'] == PREFIX and q.nonempty(value['principal']) and q.nonempty(value['holder']) and
               q.sha(value['evidence']) and type(value['issued']) is int and type(value['valid_until']) is int and
               value['issued'] <= self.clock() < value['valid_until'], 'store-attestation-scope')
        scope = {k: value[k] for k in ('bucket', 'prefix', 'principal', 'holder')}
        if 'continuation' in self.access_binding:
            q.need(self.access_binding['custody'] == {k: scope[k] for k in ('bucket', 'prefix', 'principal')},
                   'store-original-custody')
        q.need(self.scope is None or self.scope == scope, 'store-custody-changed')
        self.scope = scope
        return value

    @property
    def name(self):
        return PREFIX + digest(self.binding) + '/authority.json'

    def request(self, method, query, body=None):
        self.admission()
        q.need(isinstance(query, dict) and (
               (method == 'GET' and body is None and (query == {'alt': 'json'} or
                (set(query) == {'alt', 'ifGenerationMatch'} and query['alt'] == 'media' and
                 isinstance(query['ifGenerationMatch'], str) and
                 re.fullmatch(r'[1-9][0-9]*', query['ifGenerationMatch'])))) or
               (method == 'POST' and set(query) == {'uploadType', 'name', 'ifGenerationMatch'} and
                query['uploadType'] == 'media' and query['name'] == self.name and
                isinstance(query['ifGenerationMatch'], str) and
                re.fullmatch(r'0|[1-9][0-9]*', query['ifGenerationMatch']) and isinstance(body, bytes))),
               'store-request-scope')
        bucket = quote(self.scope['bucket'], safe='')
        path = ('/upload/storage/v1/b/' + bucket + '/o' if method == 'POST' else
                '/storage/v1/b/' + bucket + '/o/' + quote(self.name, safe=''))
        request = {'api': 'storage.googleapis.com', 'method': method, 'path': path,
                   'query': query, 'headers': {'Cache-Control': 'no-store', 'Content-Type': 'application/json'},
                   'body': body}
        result = self.transport.exchange(copy.deepcopy(request))
        q.need(isinstance(result, dict) and set(result) == {'request', 'status', 'body'} and
               result['request'] == request and type(result['status']) is int and
               isinstance(result['body'], bytes), 'store-response')
        return result

    def metadata(self, response):
        q.need(response['status'] == 200, 'store-metadata-status')
        value = parse(response['body'])
        q.need(isinstance(value, dict) and value.get('bucket') == self.scope['bucket'] and
               value.get('name') == self.name and isinstance(value.get('generation'), str) and
               re.fullmatch(r'[1-9][0-9]*', value['generation']), 'store-metadata-identity')
        return int(value['generation'])

    def validate(self, value):
        q.need(isinstance(value, dict) and set(value) == {'schema', 'binding', 'custody', 'authority', 'version',
               'epoch', 'lease', 'state', 'write_id'} and value['schema'] == 1 and
               value['binding'] == self.binding and type(value['version']) is int and value['version'] >= 0 and
               type(value['epoch']) is int and value['epoch'] >= 0 and q.nonempty(value['write_id']),
               'store-document')
        q.need(value['custody'] == {k: self.scope[k] for k in ('bucket', 'prefix', 'principal')},
               'store-original-custody')
        authority = value['authority']
        q.need(isinstance(authority, dict) and set(authority) == {'plan', 'subjects'}, 'store-authority')
        plan, subjects = authority['plan'], authority['subjects']
        q.need(isinstance(plan, dict) and plan.get('authority') == self.binding['actor'] and
               plan.get('digest') == digest({k: v for k, v in plan.items() if k != 'digest'}) and
               digest(plan.get('request')) == self.binding['request'] and
               isinstance(subjects, dict) and set(subjects) == {'publisher', 'issuer', 'revoker', 'qa'} and
               all(q.nonempty(s) for s in subjects.values()), 'store-original-authority')
        q.request_contract(plan['request'])
        if 'continuation' in self.access_binding:
            q.need(self.access_binding['continuation']['plan'] == plan['digest'], 'store-continuation-plan')
        state = value['state']
        q.need(isinstance(state, dict) and state.get('plan') == plan['digest'] and
               set(state) <= {'plan', 'services', 'events', 'grant_verification', 'issuance_receipt'} and
               isinstance(state.get('services'), dict) and set(state['services']) <= set(q.SERVICES) and
               isinstance(state.get('events'), list), 'store-state')
        for name, row in state['services'].items():
            q.need(isinstance(row, dict) and {'intent', 'status'} <= set(row) and set(row) <=
                   {'intent', 'status', 'record', 'pending_operation', 'delete_intent', 'delete_operation',
                    'delete_receipt'} and q.sha(row['intent']) and row['status'] in
                   ('create-unconfirmed', 'ready', 'delete-unconfirmed', 'deleted'), 'store-service-state')
            if row['status'] != 'create-unconfirmed' or 'record' in row:
                q.owned(row.get('record'), plan, name, row['intent'])
            for key in ('pending_operation', 'delete_operation'):
                if key in row:
                    q.need(isinstance(row[key], str) and re.fullmatch(re.escape(q.PARENT) +
                           r'/operations/[A-Za-z0-9_-]+', row[key]), 'store-operation')
            deletion = row.get('delete_intent')
            if deletion is not None or row['status'] in ('delete-unconfirmed', 'deleted'):
                record = row.get('record', {})
                q.need(isinstance(deletion, dict) and set(deletion) ==
                       {'name', 'uid', 'etag', 'plan', 'create_operation'} and deletion['name'] == name and
                       deletion['plan'] == plan['digest'] and deletion['uid'] == record.get('uid') and
                       deletion['etag'] == record.get('etag') and
                       deletion['create_operation'] == record.get('operation'), 'store-delete-intent')
            if 'delete_receipt' in row or row['status'] == 'deleted':
                receipt = row.get('delete_receipt')
                q.need(q.nonempty(row.get('delete_operation')) and isinstance(receipt, dict) and
                       set(receipt) == {'terminal', 'operation', 'deleted_uid'} and
                       receipt['terminal'] is True and receipt['operation'] == row.get('delete_operation') and
                       receipt['deleted_uid'] == row.get('record', {}).get('uid'), 'store-delete-receipt')
        lease = value['lease']
        q.need(lease is None or (isinstance(lease, dict) and set(lease) == {'id', 'holder', 'expires'} and
               q.nonempty(lease['id']) and q.nonempty(lease['holder']) and type(lease['expires']) is int),
               'store-lease')
        return value

    def read(self):
        try:
            metadata = self.request('GET', {'alt': 'json'})
            if metadata['status'] == 404:
                return None, 0
            generation = self.metadata(metadata)
            data = self.request('GET', {'alt': 'media', 'ifGenerationMatch': str(generation)})
            q.need(data['status'] == 200, 'store-read-race')
            value = self.validate(parse(data['body']))
            q.need(self.metadata(self.request('GET', {'alt': 'json'})) == generation, 'store-read-race')
            return value, generation
        except Breakpoint:
            raise
        except Exception:
            q.need(False, 'store-read-unknown')

    def write(self, value, generation):
        value = self.validate(copy.deepcopy(value))
        value['write_id'] = uuid.uuid4().hex
        data = encode(value)
        q.need(len(data) <= 1024 * 1024, 'store-body-bound')
        acknowledged = None
        try:
            response = self.request('POST', {'uploadType': 'media', 'name': self.name,
                                    'ifGenerationMatch': str(generation)}, data)
            if response['status'] == 200:
                acknowledged = self.metadata(response)
        except Exception:
            pass  # Never resend: reconcile one possibly accepted conditional write.
        current, actual = self.read()
        q.need(current is not None and encode(current) == data and actual != generation and
               (acknowledged is None or actual == acknowledged), 'store-write-unconfirmed')
        return current

    def advance(self, before, after, plan):
        """Only append evidence/arms and advance the existing engine lifecycle."""
        for key in ('plan', 'issuance_receipt', 'grant_verification'):
            if key in before:
                q.need(key in after and encode(after[key]) == encode(before[key]), 'store-evidence-regression')
        q.need(set(before['services']) <= set(after['services']), 'store-arm-regression')
        history = before['events']
        q.need(len(after['events']) >= len(history) and encode(after['events'][:len(history)]) == encode(history),
               'store-history-regression')
        transitions = {'create-unconfirmed': {'create-unconfirmed', 'ready'},
                       'ready': {'ready', 'delete-unconfirmed'},
                       'delete-unconfirmed': {'delete-unconfirmed', 'deleted'}, 'deleted': {'deleted'}}
        for name, row in after['services'].items():
            old = before['services'].get(name)
            if old is None:
                intent = digest({'plan': plan['digest'], 'attempt': plan['authority']['run_attempt'], 'name': name})
                q.need(row == {'intent': intent, 'status': 'create-unconfirmed'}, 'store-create-intent-required')
                continue
            q.need(row['status'] in transitions[old['status']], 'store-status-regression')
            # Once observed, intents, owned UID/etag and operation/receipt fields
            # cannot disappear or change, even at a current CAS version.
            q.need(all(key in row and encode(row[key]) == encode(value)
                       for key, value in old.items() if key != 'status'), 'store-owned-history-regression')
            if 'record' in row:
                q.need(row.get('pending_operation', row['record']['operation']) == row['record']['operation'],
                       'store-create-operation-mismatch')
                if 'record' not in old:
                    q.need(row['status'] == 'ready', 'store-ready-receipt-required')
            if any(key in row for key in ('delete_intent', 'delete_operation', 'delete_receipt')):
                q.need(row['status'] in ('delete-unconfirmed', 'deleted'), 'store-delete-intent-required')
            if 'delete_receipt' in row:
                q.need(row['status'] == 'deleted', 'store-deleted-receipt-required')

    def verified_exchange(self, kind, binding):
        self.admission()
        extra = {'plan-commit': {'plan', 'subjects'}, 'plan-read': set(),
                 'checkpoint-acquire': {'plan'}, 'checkpoint-cas': {'plan', 'lease', 'version', 'state', 'state_digest'},
                 'checkpoint-release': {'plan', 'lease'}}
        keys = set(self.access_binding)
        q.need(kind in KINDS and isinstance(binding, dict) and set(binding) == keys | extra[kind] and
               {k: binding[k] for k in keys} == self.access_binding and
               not (kind == 'plan-commit' and 'continuation' in keys), 'store-request-binding')
        value, generation = self.read()
        if kind == 'plan-commit':
            authority = {k: copy.deepcopy(binding[k]) for k in ('plan', 'subjects')}
            if value is None:
                value = {'schema': 1, 'binding': self.binding,
                         'custody': {k: self.scope[k] for k in ('bucket', 'prefix', 'principal')},
                         'authority': authority, 'version': 0,
                         'epoch': 0, 'lease': None, 'state': {'plan': authority['plan']['digest'],
                         'services': {}, 'events': []}, 'write_id': 'initial'}
                value = self.write(value, 0)
            q.need(value['authority'] == authority, 'store-immutable-authority')
            payload = {'digest': digest(authority), 'durability': 'committed'}
        else:
            q.need(value is not None, 'store-authority-missing')
            if kind == 'plan-read':
                return {'binding': copy.deepcopy(binding), 'payload': value['authority']}
            q.need(binding['plan'] == value['authority']['plan']['digest'], 'store-plan')
            if kind == 'checkpoint-acquire':
                # No automatic expiry takeover: GCS does not fence a paused Cloud
                # sender. An abandoned lease needs a separately proven recovery.
                q.need(value['lease'] is None, 'store-lease-held-or-abandoned')
                value['epoch'] += 1
                value['lease'] = {'id': str(value['epoch']) + '-' + uuid.uuid4().hex,
                                  'holder': self.scope['holder'],
                                  'expires': min(int(self.clock()) + 60, self.admission()['valid_until'])}
                value = self.write(value, generation)
                q.need(self.clock() < value['lease']['expires'], 'store-lease-expired-after-commit')
                payload = {'lease': value['lease']['id'], 'version': value['version'], 'state': value['state']}
            else:
                lease = value['lease']
                q.need(lease is not None and lease['id'] == binding['lease'] and
                       lease['holder'] == self.scope['holder'], 'store-stale-lease')
                if kind == 'checkpoint-cas':
                    q.need(self.clock() < lease['expires'] and type(binding['version']) is int and
                           binding['version'] == value['version'] and
                           binding['state_digest'] == digest(binding['state']), 'store-stale-cas')
                    candidate = self.validate(dict(value, state=copy.deepcopy(binding['state'])))
                    self.advance(value['state'], candidate['state'], value['authority']['plan'])
                    value['state'] = copy.deepcopy(binding['state'])
                    value['version'] += 1
                    value = self.write(value, generation)
                    q.need(self.clock() < value['lease']['expires'], 'store-lease-expired-after-commit')
                    payload = {'version': value['version'], 'state_digest': digest(value['state']),
                               'durability': 'committed'}
                else:
                    value['lease'] = None
                    self.write(value, generation)
                    payload = {'released': True}
        return {'binding': copy.deepcopy(binding), 'payload': payload}
