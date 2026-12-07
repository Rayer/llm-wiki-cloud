# LWC-500: guarded Actions admission and synthetic contracts

**Implementation/review only. Deployment and all live validation remain HOLD.**
The next injected provider/Actions boundary and durable-authority protocol is
documented in [formal adapter and operator contract](lwc-500-actions-adapter.md).
It is exercised only by synthetic fixtures; the canonical live capability and
transport gates below remain unchanged.
Owner item 579 e11131 permits implementation and review, not resource creation,
IAM/ACL changes, OAuth actions, data publication, live Query or a disposable test.
Basis: item 330 e11110 design v2, SHA256
`1c54d8aca37082e60474d1cb2754458e742b548428bdd060e677bc7014d13b5a`,
review `msg_8d98d33655a9`, and [LWC-500 / original one-OAuth exception](https://irisnode.youtrack.cloud/issue/LWC-500#focus=Comments-4-6067.0-0).

## What this change implements

The existing Deploy Development wrapper exposes `query-isolation-prepare`,
`query-isolation-apply`, `query-isolation-recover` through canonical `cd.yml`.
They enter a **Development, contents/read + actions/read** job with no WIF,
provider, credentials, build, deploy, artifact body transport or model call.
The provider abstraction reports no verified isolation capabilities, so all
three return exit 2 / `UNKNOWN`. There is no enable flag or generic target
override. They cannot fall through to shared release, Notes transport or main
fast-forward eligibility. No new event trigger was added; all CD entry remains
manual workflow_dispatch / workflow_call. Do not dispatch them under this grant.

`query_isolation.py` defines a testable admission/checkpoint contract using the
engine's existing `Breakpoint`, `digest`, private atomic writer and provider
abstraction. Its injected fake providers are **not production adapters**:

| Contract exercised locally | Real capability still missing |
| --- | --- |
| Read-only prepare; strict repo, protected develop, Development, source/executor, run/attempt, subject, project ID/number, region, exact services, immutable image/config/data, operation binding | Attested Actions identity, protected-environment/WIF evidence, real service absence and actual same-generation readback |
| Intent saved before create; uncertain response never retried; only provider operation/audit ownership can resume; labels/name/time are insufficient | Durable canonical cross-job checkpoint transport, actual create operation/audit adapter and permissions |
| Exact UID/etag retained; replaced UID/changed etag fail; delete passes both to conditional provider API; lost deletion reconciles its retained intent, no name fallback | Real Cloud Run stale-etag/replaced-UID/concurrent update/delete tests; the existence of an etag parameter is not proof |
| Shared DEV UID/revision/traffic/image/config/alias snapshots around mutation; drift preserved for independent review, never automatically blamed or rolled back | Authoritative shared DEV readers, independent concurrent-release evidence, actual pre/post snapshots |
| Stop tests → same grant revoke/readback → original-validity product denial → cleanup; reject network 403, expiration, wrong subject/issuer/audience, refresh residue/unknown or cancellation | Product-layer exact grant and refresh revocation API, verified caller/invoker access, named Auth cleanup/audit operator |
| Each publisher grant/invoker/WIF/runtime IAM/ACL/data cleanup must return an owned-only readback; preserve preexisting access | Exact per-binding/prestate/provider receipts and real data-retention/removal adapters; synthetic booleans do not authorize IAM |
| Recoverable private per-request answer/raw expansion/normalized plan/candidates/pack/targets/model/route/fallback/scores/usage/timing; same-DF-only config and full denominator | Real protected locator store/access/retention, actual query instrumentation, pricing/usage/codec and real model receipts |
| Local SQLite transaction reserves calls/input/output/max cost across both arms; duplicate sends and unbounded retries/reasoning fail; unknowns never refund | Durable shared cross-job/model-call reservation authority, send interceptor and verified SDK max-attempt enforcement; this local ledger is not a cloud budget |

No Query provider transport, build, real service create/update/delete, runtime
image config construction, IAM, data publisher, OAuth or live receipt transport
is implemented. The exported fake-contract functions are not an alternate CLI
deployment API. The Actions CLI has no path to these operations or to shared BFF
rollback. A future implementation needs separate reviewed changes; changing a
capability boolean alone still reaches `live-transport-not-implemented`.

## Immutable scope

The only service names accepted are:

- `projects/llm-wiki-cloud/locations/asia-east1/services/lwc-q500-df1`
- `projects/llm-wiki-cloud/locations/asia-east1/services/lwc-q500-df3`

No shared BFF/Auth/Worker/Production/third service or public alias is admitted.
Prepare requires authoritative absence. Apply/recover revalidate the original
sealed plan and effective adapter identity; they cannot change target, actions,
source/executor, image, config, actor, caller or parent. The actual project number
and runtime/caller identities are **not configured or approved here**. Fixture
values are synthetic, not suggested principals. Config seal references must come
from the existing Go queryconfig validator through a future trusted adapter;
the Python projection itself does not validate Go's canonical seal.

`queryconfig.VerifyLWC500SealedPair` is an offline reusable byte verifier, with no
runtime/CLI/workflow wiring. Callers must independently authenticate the approved
bundle's per-arm raw SHA-256 (`sha256:` plus lowercase hex) and exact ConfigRevision,
and publication evidence for the synthetic project/generation/**ConceptsDigest**.
ConceptsDigest is not inferred from this experiment's generic corpus digest;
paths locate files and confer no identity or bundle approval. Arbitrary self-sealed
files with caller-invented pins do not establish that external authority.

The helper securely loads each bounded descriptor once via LoadFileCanonicalBytes,
requires exact CanonicalJSON bytes/raw pins/revisions and existing seal/profile/
prompt integrity, and uses NewResolver/Resolve with ExactBinding. Missing or
default-fallback binding and wrong publication identity remain UNKNOWN. Actual
resolved options must be KeywordsPerAttempt=24, Attempts=3 and DF1=1/DF3=3.
It compares the complete canonical Config (including unused catalog/bindings),
excluding only the independently pinned revision, its derived config digest and
intended DF. Retrieval-policy list order is retained. Existing Go fields for
profile/prompt, models/providers/implementations, selection, SeedPolicy and routing
remain equal; Go has no arbitrary numeric seed/packing/experiment model-route
fields to invent here. Unsupported SeedPolicy values fail existing seal validation.
Success returns only deterministic per-arm revision/raw and semantic config digests,
resolved K/N/DF and bound data identity; every failure returns zero projection and
ErrSealedPairUnknown, with no paths/config/text/nested diagnostics. It proves no
approved bundle origin, image contents, live runtime/data, Actions/platform,
provider, publication or role authority; those independent sources remain UNKNOWN.
A future renderer must bind its consumed bytes to these exact hashes; rereading
the same path later does not establish that identity or image inclusion.

The common image contains immutable DF1 and research-only DF3 configuration.
Synthetic Go tests verify the actual sealed-byte pair and runtime resolution;
the Python projection tests remain a separate contract, not a deployable runtime
profile. The existing DF1/DF3 sealed research artifacts were not copied,
staged, resealed or made release sources. The old 1/9 panel and pressure cohorts
were not rerun and are not model answers.

## IAM and data-plane authorization delta (ungranted)

| Principal / operation | Provider scope and residual exposure |
| --- | --- |
| Actions WIF deployer: `run.services.create` | Checked at project/location parent. Exact names are **program constraints**, not provider IAM name isolation; the holder can attempt other child names. Real project number, pool, subject and binding need authoritative proof and Owner acceptance. |
| Same deployer: observe/create-operation/audit reads and conditional service delete | Only retained plan-owned two arms in program policy. Conditional UID/etag behavior and permission resource attachment remain unverified. No blanket update/traffic role is added. |
| Deployer: `iam.serviceAccounts.actAs` | One separately approved exact experimental runtime SA only. Ability to deploy code as that SA grants access to its effective runtime permissions. It is not a harmless metadata permission; never reuse shared BFF/Auth/Worker runtime SA. |
| Experimental runtime | Only frozen synthetic Project/generation/config reads plus separately justified cache/quota writes. Cross-arm writes, shared cache/quota/reminder state, Firestore/storage scopes and actual model credential delivery are unverified. Same image alone does not isolate data. |
| QA caller | Invoker on the two exact services, verified product QA actor/issuer/audience and synthetic Project mapping. No public invoker or broader audience. Standard QA login does not prove these bindings. |
| Publisher / Auth operator | Named publisher owns synthetic import/publication/retention; separate qualified operator revokes the same OAuth grant and audits refresh residue. Rayer is the proposed operator, not evidence of these permissions. |

None of the above is applied by this change. Parent create exposure, actAs and
data-write differences must be accepted explicitly. If the existing parent is
unacceptable, a different real parent requires a separate authority decision;
there is no override here.

## OAuth, stop and recovery semantics

The original one-OAuth exception is not reapproved: the same synthetic Project,
QA actor, existing `mcp:query` + `mcp:content:read`, Query/citation business use.
The 60-minute window is a manual ceiling, **not grant TTL**. Contract evidence
requires the same caller/path to be usable before revocation, explicit stopped
test traffic, qualified same-grant authoritative revocation and no refresh
residue, then product `grant_revoked` while the original grant is still valid.
No token is stored. A network 403, closing the endpoint, expired grant, unknown
actor/audience/issuer, canceled sequence or unproven refresh state stops UNKNOWN
before tearing down the verification route. The named Auth operator must resolve
the handoff under a separately authorized emergency boundary.

Recovery uses retained ownership and original operation, never resource names
alone. Unknown create with no ownership proof preserves the resource; unknown
delete does not resend. Cleanup failures preserve checkpoints. The shared DEV
poststate is separately recorded and drift is not automatically attributed.
Recovery reads an independent trusted adapter issuance receipt for this plan/run:
`issued` binds the exact grant, route and original validity to every event;
`verified-not-issued` accepts no revocation events and records verified absence;
unknown or missing issuance stops before any cleanup. Caller-consistent replacement
of the binding and all events cannot substitute for that receipt. The receipt is
retained in the private checkpoint and cannot change across recovery attempts.
The product denial's event time must be within original validity and the manual
ceiling; later receipt reads are allowed. Every recovery also requires a current,
same-plan adapter authorization limited to `cleanup-owned` and `delete-owned`.
That authorization cannot admit apply/build/Query/issuance or refresh UID/etag.
Missing, expired or broader authorization remains UNKNOWN, even before plan expiry.
The 120-minute proposal is **not deletion or stop-billing assurance**; an expired
or unknown authorization may require a named further cleanup decision. Existing
permissions/data are preserved. Real per-item cleanup receipts/order, retained
versus removed data and audit retention remain prerequisites, not fake success.

## Cost and relative validity

The v2 proposals remain separately unapproved: at most 72 Fast + 24 Heavy calls,
442,368 input + 73,728 output tokens, US$5 provider and US$5 cloud. Reservations
use maximum billable output including reasoning and validated input measurement,
account for every attempt and remain charged when in flight/unknown. No refund,
timeout, max-instance setting or timer is treated as a hard dollar guarantee.
Verified conservative prices and enforceable build/cleanup-failure/storage/
egress bounds are required before paid work. No real values/default prices were
invented. Do not blindly delete an unowned resource to satisfy cost proposals.
The local ledger rejects every reservation at or after the plan deadline,
independently of price validity; rejected attempts add no reservation row.

Every planned question stays in the denominator, including failures, missing
receipts, mismatched actual expansion/model/route or generation. Protected
locators must reconstruct actual answers and expansion, not only hashes.
Without full same-expansion pairing the validator reports end-to-end observations
only and never a winner. Synthetic score/answer/latency/usage values test shape
and binding, not product ability or performance.

## Local checks

```sh
# Exclude opt-in authentic historical carrier qualifications on developer hosts.
unset LWC478_AUTHENTIC_ARTIFACT_HANDOFF LWC478_AUTHENTIC_NATIVE_COUNTEREXAMPLE
unset LWC478_AUTHENTIC_A58_ARTIFACT_METADATA LWC478_AUTHENTIC_A58_WORKFLOW_RUN LWC478_AUTHENTIC_A58_RESULT_DIRECTORY
export LWC478_R10_CARRIER_DIR=/dev/null/lwc500-no-authentic-carrier
export LWC478_R10_AUTHENTIC_METADATA_DIR=/dev/null/lwc500-no-authentic-metadata
python3.14 -W error::ResourceWarning -m unittest discover -s deploy/engine/tests -p test_query_isolation.py -v
python3.14 -m unittest discover -s deploy/engine/tests -p 'test_*.py'
python3.14 scripts/test_engine_workflow.py
python3.14 scripts/test_cd_contract.py
actionlint .github/workflows/cd.yml .github/workflows/deploy-dev.yml
make workflow-yaml
```

Only synthetic fixtures/in-process fake adapters/local stubs are used. Full
execution receipts and base/head/diff are handed to the item 330 coordinator for
TPM/Reviewer routing. Merge, dispatch, disposable etag validation and all live
work require separate authorization.
