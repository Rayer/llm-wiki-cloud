# LWC-500 formal DEV adapter and operator contract

Implementation/review only under Owner item 579 e11131, continued by handoff
`msg_43162d7ff9b4` / item 579 e11851. Deployment remains separately authorized.
Baseline design: item 330 e11110, SHA256
`1c54d8aca37082e60474d1cb2754458e742b548428bdd060e677bc7014d13b5a`,
Reviewer `msg_8d98d33655a9`, and the merged #252 recovery fixes. The original
[4-6067 once-only OAuth exception](https://irisnode.youtrack.cloud/issue/LWC-500#focus=Comments-4-6067.0-0)
is preserved; this slice does not approve another grant or broaden its scopes.

## Operational boundary

`deploy/engine/isolation_adapter.py` implements an injected boundary adapter for
the existing `query-isolation-prepare/apply/recover` operation contract. Its
`execute` function is a testable library contract, not a command, dispatcher or
new operational entrypoint. Neither workflow permissions, inputs, triggers nor
provider capability defaults change. Canonical `cd.yml` still exits UNKNOWN,
without WIF/auth/bootstrap, because no real verified boundary is installed.
Changing a capabilities boolean still cannot make this a live adapter.

An eventual reviewed integration belongs only in the existing Development job
called from Deploy Development. It must obtain authenticated Actions identity
and exact provider authority there. This slice never reads a credential,
authenticates, uses an SDK, sends HTTP, invokes a shell/provider CLI, issues a
grant, publishes data, builds, queries, or mutates IAM. The test boundary is
in-memory and synthetic; it does not establish durable storage or Cloud Run
behavior. Actual project number, service accounts and product subjects are not
configured by this change.

## Two injected boundary methods

`verified_exchange(kind, binding)` must independently authenticate the evidence
issuer, signature/audience, freshness, permission scope and original provenance,
then return exactly `{binding, payload}` for the requested kind and binding.
It is also the authority protocol for plan commits, lease acquisition and CAS;
those payloads are acknowledgements of committed writes, not optimistic local
hashes. Missing/unreadable/mismatched evidence stops UNKNOWN. A JSON
`verified: true`, request echo, operator name, env var, hash or role label is
not an implementation of this trust boundary. There is no generic fallback.

Every binding includes the immutable actor and input-request digest plus exact
`.github/workflows/cd.yml` and caller `.github/workflows/deploy-dev.yml`.
The attestation requires the original manual event, protected develop,
Development, repository ID, source/executor, run/attempt, effective WIF,
runtime/caller and QA actor/issuer/audience, with an unexpired executor-qualified
job workflow reference. Caller and reusable workflow refs retain protected
`@refs/heads/develop`; their separate `workflow_sha` / `job_workflow_sha` claims
must both equal the executor, as defined in the
[GitHub OIDC claim reference](https://docs.github.com/en/actions/reference/security/oidc).
Job transitions within that original run/attempt are
supported. A different run/attempt or changed executor is not silently adopted;
cross-run continuation attestation is still an explicit unimplemented mapping.

`exchange(request)` is a future authenticated Cloud Run v2 transport. The adapter
constructs bounded requests; responses must preserve the exact request binding
and return `{request,status,body}`. The transport must authenticate the provider,
disable implicit mutation retries, reject redirects/alternate hosts and avoid
logging bodies. No such transport is installed. Only these shapes are admitted:

| Action | Exact provider request | Receipt/recovery rule |
| --- | --- | --- |
| Observe | GET one of the original two service names | A 404 also needs independent authoritative absence; denial/hidden parent is not absence. |
| Create | POST original project/location `/services`, `serviceId=lwc-q500-df1` or `lwc-q500-df3` | Exact body comes from the independently verified sealed-input renderer. The adapter never manufactures deployable config or changes targets. Intent is committed before send. |
| Read operation | GET original parent `/operations/{id}` | Preserve acknowledged LRO before readiness; require terminal success and the same operation. Missing operation needs independent create audit, never labels/name/time. |
| Delete | DELETE original exact name, query `etag`, empty body | Original UID/etag are compared with current ownership readback. A separately verified exact-UID conditional-delete qualification is mandatory. No name-only fallback. |

Create ownership combines the operation/audit receipt, observed UID/etag and the
plan/intent/creator/image/config/data/runtime/caller checks in the existing
engine. Raw Service responses alone do not prove creator or data identity.
An acknowledged DELETE LRO is retained even if its terminal ownership receipt
is unavailable or invalid. Both immediate completion and later reconciliation
require the terminal receipt's operation to equal that exact original LRO, with
the original deleted UID; a replacement operation cannot enter the checkpoint.
Unknown create never resends. Unknown delete only reads the retained operation;
if its response was lost before any operation ref was retained, this adapter
stays UNKNOWN instead of inventing a deletion audit API or resending.

API grounding: Cloud Run documents [create](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services/create),
[operation get](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.operations/get)
and [delete](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.services/delete).
Delete has an etag parameter and no UID parameter. These request shapes are
documented support only. Their stale-etag/replaced-UID/concurrent-update/delete
semantics require future authorized exact DEV qualification; this slice performs
none and does not claim that an etag guarantees UID fencing. Qualification
receipts must reference independently authenticated original negative controls,
not caller-supplied booleans. Parent create permission and exact runtime actAs
exposure remain as disclosed in the design, with no IAM changes here.

## Durable authority/checkpoint protocol

Prepare still performs no resource or grant mutation. After read-only admission,
`plan-commit` binds `{plan, subjects}` and acknowledges the digest of that entire
authority envelope as committed. `subjects` maps publisher/issuer/revoker/QA to
their original independently qualified subjects. `plan-read` must return that
same envelope; the engine plan schema itself stays unchanged. A caller cannot
replace shared prestate or role identity and recompute a consistent hash.
The commit/read authority must key the original run/input binding immutably.
At apply/recover entry, fresh qualification must still identify the same four
subjects before any mutation or external revocation/cleanup read. Its evidence
may be renewed for those original subjects under the existing validation rules;
old signed receipts are not required to stay valid. Missing original mapping
(including an older unbound authority record) is UNKNOWN, never filled from
current role labels. This adds no people selection or Owner/QA approval gate.

`CheckpointJournal` implements the existing journal interface with this protocol:

1. `checkpoint-acquire` returns an exclusive lease, monotonically increasing
   version and latest private state for the exact sealed plan. Authority must
   fence simultaneous holders; artifact ID or local file locks are insufficient.
2. Every engine save uses `checkpoint-cas` with lease, expected version, full
   private state and its digest. Only a matching next version/digest and
   `durability=committed` permits the engine to continue. Uncertain CAS is
   UNKNOWN; create intent must be retained before any provider send.
3. Release the lease after the operation. A new job uses the latest committed
   state and original operation references, rather than an older READY artifact.

The in-memory fixture models lease/CAS across new adapter instances. It is not
proof of crash persistence, a multi-run lock, private artifact transport, retention
or server-side replay protection. Those remain missing real dependencies.
State and evidence require private ACLs and bounded retention. Store no OAuth
token/refresh material or plaintext model credentials. Detailed answers/raw
expansions remain in the existing private receipt locator contract, never in a
public result or PR log. No public answer/expansion transport was added.

## Publisher, issuer, revoker and independent verification

The authority below comes from the cited Owner/design history; these roles are
coordination responsibilities, not provider subjects or grants of IAM/OAuth
permission. No new Owner/QA approval gate is introduced.

| Existing responsibility | Established authority | Provider subject status |
| --- | --- | --- |
| Rayer | Owner-selected prospective operator, item 579 e11076 | Human selection is known; effective WIF, actAs, publisher, issuer or revoker permission is not inferred. |
| LWC-Dev | Isolation and cleanup planning, design v2 / item 579 | Plans exact deltas/retention/fencing; does not appoint a publisher or impersonate runtime. |
| LWC-Orchestrator | Publication coordination, design v2 / item 579 | Coordinates existing publication work; is not the publisher service account or issuer. |
| LWC-QA | Independent verification and revoked product-denial readback, design v2 / item 579 | Requires original QA actor/caller mapping; role name is not an invoker principal or a new approval condition. |

`qualified-subjects` independently binds each exact publisher, issuer, revoker and
QA subject to nonsecret evidence digest, full synthetic Project/generation/
corpus/ID/citation/scope, QA actor, issuer and audience. The same person may hold
multiple qualified roles if existing evidence proves it; no separation-of-person
policy or new app permission is invented. A qualification kind means evidence
of that specific operation, not general project membership:

| Kind | Exact operation responsibility and independent evidence |
| --- | --- |
| Publisher | Existing lawful synthetic import/publication and data retention/removal for this frozen generation; authoritative publication readback must match both arms. Issuing a plan is not publication evidence. |
| Issuer | Original once-only issuance and original validity/route/refresh policy for the exact grant; `grant-issuance` is separately read, not supplied by the revoke caller. Actual issue/sign API remains external. |
| Revoker | Qualified exact-grant revocation plus authoritative readback and no refresh residue; its subject must equal the independently recorded original auth_operator. Actual revoke API remains external. |
| QA | Same original actor/caller/issuer/audience/path, prior usable result and subsequent product `grant_revoked` while original validity holds; no new grant or broader probe. |

The only subjects in local tests are explicitly synthetic. No existing nonsecret
evidence in this handoff confirms actual publisher, issuer or revoker principals;
these exact IDs/qualifications are operations handoff fields, not a blocker to
implementing this contract and not appointments by this writer.

`revocation-events` consumes externally performed stop → exact revoke/readback →
same-path product-denial evidence. It does not issue a revoke or disable a route.
The independent original issuance is compared with every event, including exact
grant/route/validity; issuer/revoker qualification is separately bound. Historical
valid denial may be read later. Verified-not-issued consumes no invented events;
unknown issuance remains UNKNOWN. Only then may per-item cleanup completion
receipts be consumed and original owned services conditionally removed.

Before each cleanup/delete, a fresh, same-plan authorization is read and checked
against the adapter clock. It permits only cleanup-owned/delete-owned, never
build, issue, Query, new UID or etag. The original probe route must remain
reachable until product denial is proved. A network 403/route teardown or natural
grant expiry is not revocation. Missing revocation or authority causes no cleanup.
Per-item IAM/ACL/data mutation remains external: `cleanup-complete` must attest
exact newly owned deltas/prestates, preserved preexisting bindings and owned-only
readback/retention; the adapter does not implement a general IAM cleanup API.

## Remaining dependencies and local verification

| Dependency | This slice proves | Still UNKNOWN / how to verify later |
| --- | --- | --- |
| Actions/WIF | Strict attested binding and routing checks | Real OIDC/protection/effective-subject verification and reviewed canonical job integration; no env-only attestation. |
| Durable authority/receipt transport | Immutable plan, lease/CAS protocol and save-before-send fixtures | Private authenticated durable transport, concurrency/crash/replay/retention qualification. |
| Cloud create/ownership/delete | Bounded request/LRO/UID/etag/audit handling | Approved renderer, real API/audit adapter and authorized conditional-delete negative controls, then independently signed qualification. |
| Frozen data/config | Exact same-generation and role binding | Go seal validator, actual publication and per-arm startup/per-request generation evidence. |
| OAuth/operator APIs | Independent issuance/revoker/event binding and cleanup ordering | Exact actual subjects and lawful issue/revoke/refresh/readback/probe APIs; no invented endpoints. |
| Cost/model/receipt accounting | Existing local deadline, no retry/refund, audit and private locator contracts retained | Durable budget/send interceptor, enforced SDK attempts, verified pricing/codecs/cloud residual bounds and protected actual response receipts. |

The 72 Fast/24 Heavy, token and US$5/US$5 proposals remain separately unapproved;
capability fixtures cannot create a cloud budget. Apply cannot run after its
original deadline; recover requires fresh narrow cleanup authority. The 60-minute
manual OAuth ceiling and 120-minute resource proposal remain distinct from real
TTL or deletion/stop-billing assurance.

Run `python3.14 -W error::ResourceWarning -m unittest discover -s deploy/engine/tests -p test_isolation_adapter.py -v`
and the original `test_query_isolation.py`; broader commands remain in the
[baseline contract](lwc-500-isolation-contract.md#local-checks). All tests are
local/in-memory fixtures, not observations of deployed services or product ability.
