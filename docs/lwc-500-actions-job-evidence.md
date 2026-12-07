# Offline Actions job evidence candidate

Implementation/review scope: item 579 e11131/e12003, msg_e09eb82ef0e3, fixed design
item 330 e11110; baseline develop 24cd8608b912e0ad53b5dadd21c0c3b37354785b.
`deploy/engine/isolation_actions.py` supplies only an injected candidate for the
existing #259 `actions-context` exchange. Canonical workflows, permissions, CLI
UNKNOWN behavior, original continuation/custody and operator/QA responsibilities
are unchanged. It installs no token acquisition, credentials, cryptography,
authenticated transport, network entry or authority. No operational activation.

## Three independent sources

1. `claims.signature_verified_claims()` must be a configured trusted verifier
   that authenticates GitHub signature, algorithms, trust roots/key rotation,
   issuer, configured audience and token freshness before returning a claims
   projection. The candidate does not accept a JWT, decode base64, read environment
   variables or consume a caller's verified flag. Injecting arbitrary code is not
   qualification of this source. Subject/audience policy and effective actor
   mapping must also be checked against the independent authority below.
   Its caller/channel provenance, token replay and freshness policy remain part
   of formal verifier qualification; a cached decoded projection is not enough.
2. `transport.exchange(request)` must authenticate api.github.com with TLS,
   credentials scoped to the intended repository read, fresh uncached complete
   responses, strict JSON parsing and redirects/implicit retries disabled. This
   module constructs only two GET requests, not a URL from received metadata.
3. `authority.verified_exchange('actions-job-evidence', scope)` independently
   qualifies the exact current execution, original plan/request authorization,
   original continuation source, protection and reviewed job-to-ID mapping.
   Display name matching alone is insufficient. This interface has no installed
   backend or new approval gate; it describes required evidence, not availability.

## Documented correlation

The [GitHub OIDC reference](https://docs.github.com/en/actions/reference/security/oidc)
documents `check_run_id`, repository/run/attempt, environment/event/ref,
caller workflow ref/SHA and reusable `job_workflow_ref`/SHA claims, plus issuer,
audience, subject and validity times. The candidate requires these exact signed
values for the existing manual protected develop/Development route. It rechecks
time bounds and emits an expiry bounded by both signature and authority evidence.
The actual isolation job has no id-token permission, so this source is currently
unavailable; that permission is not changed here. No `ref_protected`, workflow
input, operation or plan claim is invented.

The [workflow run-attempt endpoint](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run-attempt)
documents GET `/repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}`.
The response's run/attempt, repository identity, head SHA/branch, event, caller
path and referenced reusable workflow must match. Allowed caller path spellings
are the exact canonical file, or that file at develop/refs/heads/develop; the
signed caller ref/SHA remains mandatory in every case. The called workflow
reference must occur exactly once at the signed ref/SHA; missing/incompatible
representations remain UNKNOWN until qualified, without falling back to latest.

The [attempt jobs endpoint](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)
documents GET of that same attempt path plus `/jobs`, `per_page`/`page`,
`total_count`, job ID and `check_run_url`. The candidate requests page 1 with
per_page=100 and requires a complete result of at most 100 jobs, matching count,
unique job IDs and no Link header. Pagination/partial/ambiguous results are
explicit UNKNOWN; it never follows a link or assumes a partial list is unique.
Exactly one job must match the canonical API check-run URL derived from the signed
check-run ID. Its separately returned job ID, run identity, head SHA/branch and
canonical URLs are checked. Job ID need not equal check-run ID. Attempt membership
comes from the exact attempt endpoint, not an invented per-job run_attempt field.

Requests use pinned repository `Rayer/llm-wiki-cloud`, canonical positive decimal
IDs, `Accept: application/vnd.github+json`, API version `2026-03-10` shown in the
current docs, and no-store. Responses are `{request,status,headers,body}` with
parsed JSON body; status must be 200 and request echo exact. Response echo is a
correlation guard; authentication is the transport's independent responsibility.

## Required external authorization contract

The evidence request scope is `{execution,plan,claims,job}`. `execution` is the
exact existing actions-context binding including actor, request digest, canonical
workflows and operation. `plan` is the original immutable plan digest for apply
or recover; prepare uses null and still requires exact request/operation authority.
It is a selector checked by the independent authority, not a caller authorization.
`claims` is a digest of the signature-verified projection; `job` holds the existing
run/attempt, canonical `query-isolation` job key and separately pinned job/check IDs.

The authority must return `{binding:scope,payload}` with exactly:

```text
source: reviewed-actions-and-plan-authority
evidence: private evidence digest
issued, valid_until: trusted time bounds
audience, subject: the qualified signed OIDC audience and subject
protection: {repository_id, ref, executor_sha, protected:true}
job_contract: {caller_workflow, workflow, executor_sha,
               job:query-isolation, display_name}
```

Protection is independently attested for this exact repo/ref/SHA; a signed
environment subject or run/job metadata cannot establish it. Reviewed workflow
content at the pinned executor SHA plus job key must independently bind the
selected job/check-run IDs to the isolation job and its canonical caller, guards,
Development and read-only permissions. REST examples expose a display name, not
the YAML job key or exact input values. Actual reusable-job display expansion
and that structural ID mapping are therefore required external evidence; the
synthetic display name is not a qualified real value. The source must also bind
effective actor/project/pool scope and the exact operation/original plan through
the original authority; claims alone do not grant these permissions.

The successful result has the existing `{binding,payload}` shape with workflow
refs/SHAs, event, bounded `issued`/`valid_until` and `execution` job projection.
It also carries `plan` from the independently authorized scope: null for prepare,
the exact original digest for apply/recover. The adapter requires this field for
explicit non-prepare job projections, validates it against the actual execute plan
before plan-read/storage, and checks the same digest on every fresh context,
including release. Two independently valid receipts for different plans cannot
satisfy separate gates. Missing plan on a job-evidence response is UNKNOWN;
genuinely absent legacy same-run job projections retain their prior contract.
It does not replace #259 plan-continuation, committed roles/custody, lease/CAS,
fresh release authorization or service/grant cleanup checks. A missing verifier,
transport, job/protection or plan source stays typed UNKNOWN.

## Local acceptance and remaining qualification

```sh
python3.14 -W error::ResourceWarning -m unittest discover -s deploy/engine/tests -p test_isolation_actions.py -v
python3.14 -W error::ResourceWarning -m unittest discover -s deploy/engine/tests -p '*isolation*.py' -v
```

Fixtures model independent signed-claim, REST and authority registries. A positive
uses distinct job/check IDs and composes with prepare and a different apply run,
retaining original plan/subjects/custody. Negative fixtures cover workflow/shared
release, check-run, run/attempt/repository/SHA/environment/event, stale or missing
claims, unknown/partial/duplicate/paginated/redirected responses, operation/plan,
protection and job-contract mismatches. Integration controls assert no checkpoint
or provider access on context failure and unchanged existing plan/role bytes.

No signature was verified or token obtained against live GitHub, no formal
repository API was called for validation, and no cloud/storage/provider action
was performed. Public documentation supports shapes; local tests support only
modeled client behavior. Actual verifier keys/policy, authenticated read transport,
job structural mapping, original plan authorization and protected-ref evidence
still need formal sources. Prior readonly evidence reports develop unprotected
and unavailable isolation-job attestation; the guard remains intact and this
candidate does not claim live readiness. Existing provider/issuer/publisher/
storage/fencing dependencies and the original once-only OAuth exception remain.
