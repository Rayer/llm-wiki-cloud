"""Offline Actions-context candidate; no token, crypto, network or CLI code.

claims.signature_verified_claims() is a trusted injected verifier, NOT a dict or
caller verified flag. It authenticates GitHub signature/trust roots/algorithm and
issuer/audience/freshness before returning claims. authority independently binds
the reviewed job, protection, effective actor and exact operation/original plan.
REST transport authenticates api.github.com, rejects redirects/retries and parses
complete JSON without duplicate keys. None of these sources is installed here.
"""
import copy
import re

import query_isolation as q
from isolation_adapter import WORKFLOW, CALLER, job_projection
from support import Breakpoint, digest

REPO = 'Rayer/llm-wiki-cloud'
API = 'https://api.github.com/repos/' + REPO


def positive(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*', value) is not None


class ActionsContext:
    def __init__(self, claims, transport, authority, clock, plan=None):
        self.claims, self.transport, self.authority, self.clock = claims, transport, authority, clock
        self.plan = plan  # Selector only; the independent authority must bind it.

    def _get(self, path, query):
        q.need(re.fullmatch(r'/repos/Rayer/llm-wiki-cloud/actions/runs/[1-9][0-9]*/attempts/[1-9][0-9]*(/jobs)?', path) and
               query == ({'per_page': 100, 'page': 1} if path.endswith('/jobs') else {}), 'actions-rest-route')
        request = {'api': 'api.github.com', 'method': 'GET', 'path': path, 'query': query,
                   'headers': {'Accept': 'application/vnd.github+json',
                               'X-GitHub-Api-Version': '2026-03-10', 'Cache-Control': 'no-store'}}
        response = self.transport.exchange(copy.deepcopy(request))
        q.need(isinstance(response, dict) and set(response) == {'request', 'status', 'headers', 'body'} and
               response['request'] == request and response['status'] == 200 and
               isinstance(response['headers'], dict) and isinstance(response['body'], dict) and
               not any(k.lower() == 'link' and v for k, v in response['headers'].items()),
               'actions-rest-incomplete')
        return response['body']

    def verified_exchange(self, kind, binding):
        try:
            return self.context(kind, copy.deepcopy(binding))
        except Breakpoint:
            raise
        except Exception:
            q.need(False, 'actions-evidence-unavailable')

    def context(self, kind, binding):
        q.need(kind == 'actions-context' and isinstance(binding, dict) and set(binding) ==
               {'actor', 'request', 'workflow', 'caller_workflow', 'operation'} and
               binding['workflow'] == WORKFLOW and binding['caller_workflow'] == CALLER and
               q.sha(binding['request']) and binding['operation'] in q.OPERATIONS,
               'actions-request')
        a = binding['actor']
        q.authority(a)
        q.need(all(positive(a[k]) for k in ('repository_id', 'run_id', 'run_attempt')), 'actions-positive-ids')
        q.need((binding['operation'] == 'prepare' and self.plan is None) or
               (binding['operation'] in ('apply', 'recover') and q.sha(self.plan)), 'actions-original-plan')
        c = self.claims.signature_verified_claims()
        q.need(isinstance(c, dict), 'actions-signed-claims')
        expected = {'iss': 'https://token.actions.githubusercontent.com', 'repository': REPO,
                    'repository_id': a['repository_id'], 'run_id': a['run_id'],
                    'run_attempt': a['run_attempt'], 'ref': a['ref'], 'ref_type': 'branch',
                    'event_name': 'workflow_dispatch', 'environment': 'Development',
                    'workflow_ref': REPO + '/' + CALLER + '@' + a['ref'],
                    'workflow_sha': a['executor_sha'],
                    'job_workflow_ref': REPO + '/' + WORKFLOW + '@' + a['ref'],
                    'job_workflow_sha': a['executor_sha']}
        q.need(all(c.get(k) == v for k, v in expected.items()) and
               positive(c.get('check_run_id')) and q.nonempty(c.get('aud')) and q.nonempty(c.get('sub')) and
               q.nonempty(c.get('jti')) and all(type(c.get(k)) is int for k in ('iat', 'nbf', 'exp')) and
               c['iat'] <= self.clock() and c['nbf'] <= self.clock() < c['exp'], 'actions-claims-mismatch')
        base = '/repos/' + REPO + '/actions/runs/' + a['run_id']
        attempt = base + '/attempts/' + a['run_attempt']
        run = self._get(attempt, {})
        q.need(type(run.get('id')) is int and run['id'] == int(a['run_id']) and
               type(run.get('run_attempt')) is int and run['run_attempt'] == int(a['run_attempt']) and
               run.get('event') == c['event_name'] and run.get('head_sha') == a['executor_sha'] and
               run.get('head_branch') == 'develop' and
               run.get('path') in (CALLER, CALLER + '@develop', CALLER + '@' + a['ref']) and
               type(run.get('repository', {}).get('id')) is int and
               run.get('repository', {}).get('id') == int(a['repository_id']) and
               run.get('repository', {}).get('full_name') == REPO, 'actions-run-mismatch')
        referenced = run.get('referenced_workflows')
        q.need(isinstance(referenced, list) and sum(isinstance(row, dict) and
               row.get('path') == c['job_workflow_ref'] and row.get('sha') == c['job_workflow_sha']
               for row in referenced) == 1, 'actions-called-workflow')
        page = self._get(attempt + '/jobs', {'per_page': 100, 'page': 1})
        jobs = page.get('jobs')
        q.need(type(page.get('total_count')) is int and 0 < page['total_count'] <= 100 and
               isinstance(jobs, list) and len(jobs) == page['total_count'] and
               all(isinstance(row, dict) and type(row.get('id')) is int and row['id'] > 0 for row in jobs) and
               len({row['id'] for row in jobs}) == len(jobs), 'actions-jobs-incomplete')
        matches = [row for row in jobs if row.get('check_run_url') == API + '/check-runs/' + c['check_run_id']]
        q.need(len(matches) == 1, 'actions-check-run-ambiguous')
        row = matches[0]
        q.need(type(row.get('run_id')) is int and row['run_id'] == int(a['run_id']) and
               row.get('head_sha') == a['executor_sha'] and
               row.get('run_url') == API + '/actions/runs/' + a['run_id'] and
               row.get('url') == API + '/actions/jobs/' + str(row['id']) and
               row.get('head_branch') == 'develop' and q.nonempty(row.get('name')),
               'actions-job-mismatch')
        job = {'run_id': a['run_id'], 'run_attempt': a['run_attempt'], 'job': 'query-isolation',
               'job_id': str(row['id']), 'check_run_id': c['check_run_id']}
        job_projection(job, a)
        scope = {'execution': binding, 'plan': self.plan, 'claims': digest(c), 'job': job}
        receipt = self.authority.verified_exchange('actions-job-evidence', copy.deepcopy(scope))
        q.need(isinstance(receipt, dict) and set(receipt) == {'binding', 'payload'} and
               receipt['binding'] == scope and isinstance(receipt['payload'], dict), 'actions-authority-binding')
        proof = receipt['payload']
        q.need(set(proof) == {'source', 'evidence', 'issued', 'valid_until', 'audience', 'subject',
                            'protection', 'job_contract'} and
               proof['source'] == 'reviewed-actions-and-plan-authority' and q.sha(proof['evidence']) and
               proof['audience'] == c['aud'] and proof['subject'] == c['sub'] and
               proof['protection'] == {'repository_id': a['repository_id'], 'ref': a['ref'],
                                      'executor_sha': a['executor_sha'], 'protected': True} and
               proof['protection']['protected'] is True and
               proof['job_contract'] == {'caller_workflow': CALLER, 'workflow': WORKFLOW,
                                        'executor_sha': a['executor_sha'], 'job': 'query-isolation',
                                        'display_name': row['name']} and
               type(proof['issued']) is int and type(proof['valid_until']) is int and
               proof['issued'] <= self.clock() < proof['valid_until'] and self.clock() < c['exp'],
               'actions-authority-mismatch')
        payload = {k: c[k] for k in ('event_name', 'workflow_ref', 'workflow_sha',
                                    'job_workflow_ref', 'job_workflow_sha')}
        payload.update(execution=job, plan=scope['plan'], issued=max(c['iat'], c['nbf'], proof['issued']),
                       valid_until=min(c['exp'], proof['valid_until']))
        return {'binding': binding, 'payload': payload}
