# LWC-500 checkpoint storage candidate

Implementation/review only: original Owner item 579 e11131, current
`msg_1f23e61d0f55` / item 579 e11895, design item 330 e11110, and the merged #257
[adapter contract](lwc-500-actions-adapter.md). No backend, bucket, principal,
policy, capability or deployment is approved or activated here. Original
publisher/issuer/revoker/QA responsibilities and the once-only OAuth exception
remain unchanged.

## Repository reuse and scope

`release_notes_publish.GCSCLIStore` already uses generation-conditioned creates
and updates plus readback. Its fixed Release Notes publication namespace and
gcloud subprocess/authentication are inappropriate for private LWC-500 authority.
The deployment artifact SDK carries immutable snapshots; its latest lookup and
workflow serialization do not supply this independent per-authority lease/CAS
service. Neither transport nor existing bucket/credential is repurposed.

`deploy/engine/isolation_store.py` reuses the generation-precondition pattern,
existing digest/typed UNKNOWN helpers, #257 authority envelope and journal
protocol. It adds a dependency-free JSON API client candidate with two injected
dependencies: independently authenticated custody admission and authenticated
transport. It has no credentials, network implementation, SDK, shell, CLI,
default bucket or normal workflow wiring. Canonical workflows/permissions and
capability activation remain unchanged. The existing CLI still stops UNKNOWN.

One object contains `{schema,binding,authority,version,epoch,lease,state,write_id}`.
The key is fixed to `lwc500/checkpoints/v1/<digest(original-binding)>/authority.json`.
The original binding includes actor/run/attempt/source/executor and request digest
plus canonical caller/reusable workflow paths. `authority` contains the original
engine plan and four qualified subjects. Plan commit is create-only; a later
commit may only read/acknowledge the same envelope. State updates preserve it.
No arbitrary key, listing, DELETE, ACL parameter or target override is admitted.
The document is bounded to 1 MiB; detailed answers/raw expansion are not this
checkpoint store's purpose and remain in the separate protected locator contract.

## Real request/response candidate

The injected transport receives `{api,method,path,query,headers,body}` and returns
exactly `{request,status,body}` with raw bytes. `api` is storage.googleapis.com;
bucket comes only from admitted custody, never env text. Object path parts are
URL encoded. Every request is authenticated, uncached, TLS peer verified, with
redirects and implicit retries disabled by the future transport. No such
transport is supplied in this slice, and a response echo alone proves no auth.

| Operation | JSON API shape and guard |
| --- | --- |
| Metadata | GET `/storage/v1/b/{bucket}/o/{encoded-key}?alt=json`; exact bucket/name and positive generation string required. 403/invalid responses are UNKNOWN. |
| Data | Same GET with `alt=media&ifGenerationMatch={observed-generation}`; then reread latest metadata and require the same generation. No mixed snapshot retry. |
| Initial creation | POST `/upload/storage/v1/b/{bucket}/o?uploadType=media&name={key}&ifGenerationMatch=0`, canonical JSON bytes. |
| Replace state/lease | Same POST with the observed positive generation. No unconditional upload, `predefinedAcl`, resource delete or blind retry. |

Official grounding: [request preconditions](https://docs.cloud.google.com/storage/docs/request-preconditions),
[objects.insert](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/insert),
[objects.get](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/get),
and [consistency](https://docs.cloud.google.com/storage/docs/consistency).
Generation-match 0 permits creation only without a live object; conflicting
conditional writes fail when the current generation differs from the expected
generation. [Generation IDs](https://docs.cloud.google.com/storage/docs/metadata#generation-number)
are unique opaque versions and need not increase; the client uses equality, not
numeric ordering. These are
documented semantics, not live validation by this task. Publicly cached download
URLs are not a substitute for the private authenticated JSON API reads.

Each write has a fresh internal nonce, then a coherent authoritative readback.
The complete canonical document including its nonce must match, with a valid
generation distinct from the prior one (and the exact acknowledged generation
when available). A decreasing unique generation is valid; unchanged generation,
wrong acknowledgement or different bytes remain UNKNOWN. Lost/malformed acknowledgement never
causes another POST: one readback either proves that exact commit or returns
UNKNOWN. A stale logical CAS replay is rejected rather than issuing a fresh
authorization acknowledgement. If a write may have committed but readback is
unavailable, the engine receives no committed acknowledgement and sends no
provider mutation. A later job must recover authority/state, not replay a READY
snapshot or infer that the timeout meant not-issued.

## Lease/CAS behavior and limits

Acquisition atomically advances an epoch and stores an opaque lease handle,
attested job holder and bounded expiry, without resetting the engine version.
CAS requires the exact holder/lease/version/state digest and a still-valid lease
before and after the confirmed write; version increases by one. Release also
uses a generation precondition. Independent clients share only the backend;
neither a local lock nor a cached generation is treated as cross-job authority.
The test server lock models provider atomicity and is not used by the client.
This logical CAS version is separate from the opaque backend generation.

A current lease/version does not permit rolling state back. Before POST, CAS
retains every committed arm, immutable intent, owned record (UID/etag and create
operation), known pending/delete operation and completed deletion evidence.
Issuance/verification fields already committed cannot disappear or change;
history is append-only. New arms start with the original create intent, and
status moves only create-unconfirmed → ready → delete-unconfirmed → deleted,
with same-status saves allowed. Original receipts/IDs must remain coherent:
create-unconfirmed may become ready through its owned create receipt;
delete-unconfirmed may become deleted through the original bound deletion receipt.
Invalid transitions leave object bytes, version and provider calls unchanged.

[Same-name write limits](https://docs.cloud.google.com/storage/quotas) document
one write per second, with possible throttling above that rate. This candidate
performs several durable saves per engine operation and has not been qualified
against that live pacing limit. Its current 60-second lease and original plan
deadline may expire while persistence is unavailable. No pre-send save is skipped,
and no sleep, delay or automatic retry is added to fit a quota. Ambiguous writes
still require exact authoritative readback or UNKNOWN; real scheduling/fencing
and pacing qualification remain integration dependencies, not a readiness claim.

An expired held lease is **not automatically stolen**. GCS object preconditions
cannot fence a paused Cloud Run sender. A committed write that completes after
lease expiry is retained, but returns UNKNOWN rather than authorizing a send.
An abandoned lease, lost acquisition handle across a different job, safe renewal
or takeover and fencing at the actual provider send remain technical recovery
integration gaps. Owner release of the exact lease is possible; it is not proof
that another paused process stopped. No new human or QA approval gate is added.

Conditional writes are not WORM or protection from privileged out-of-band
rewrite/delete, object lifecycle deletion, rollback or unauthorized writers.
Actual custody must restrict and attest the writer gateway, original authority,
private read/write scope, non-recreation/replay protection and retention over
the required audit lifetime. No such bucket/policy evidence is established here.
If that authority cannot be proven, this candidate must remain UNKNOWN; hashes
and a `verified` flag cannot supply it.

## Attestation input and platform handoff

Actions attestation stays separate. The #257 adapter still requires its original
protected develop/Development/manual workflow, caller/job refs and exact SHA,
repository/run/attempt, effective identities and input binding. No environment
variable is promoted to trust. Store admission uses the existing injected
`verified_exchange` interface with kind `checkpoint-store-admission`, exact
original binding and payload `{bucket,prefix,principal,holder,evidence,issued,valid_until}`.
The verifier must authenticate those facts and existing authority, including
actual effective custody/private permissions and trusted clock bounds, before
returning them. Renewed evidence may retain the same scope; mid-client bucket,
prefix, principal or holder substitution is rejected. These fields are nonsecret
projections, not OAuth tokens, credentials, new subject assignments or approval.

Coordinator supplement `msg_c75e231881d6` reports Majordomo's readonly platform
evidence: the isolation job has only contents/actions read, no id-token/WIF and
no verified private checkpoint API; develop is reported unprotected with no
branch rules, and Development has no protection rules or deployment branch
policy. This writer did not independently query those live resources. Preserve
the existing protected-ref guard, never borrow shared release WIF or change
protection settings to make the candidate pass. Real admission therefore remains
unavailable. Majordomo's custody work, GateAuth-Dev issuer/revoker evidence
`msg_734df8226c60` and Orchestrator publication evidence `msg_2f226c2d35b0` are
separate handoffs; local implementation does not wait for or replace them.

## Local replay and evidence classification

```sh
python3.14 -W error::ResourceWarning -m unittest discover -s deploy/engine/tests -p test_isolation_store.py -k minimal_replay -v
python3.14 -W error::ResourceWarning -m unittest discover -s deploy/engine/tests -p '*isolation*.py' -v
```

The minimal replay creates no cloud resources: a local object simulator persists
across new clients for prepare/apply/recover, retaining exact provider operation
IDs in the synthetic engine state. Tests exercise competing clients, restarts,
stale lease/version/generation, lost acknowledgements, unreadable or uncommitted
intent (zero mocked creates), malformed/foreign/duplicate JSON, authority/subject
substitution and expiry during commit. The synthetic `.invalid` bucket and
principal are fixtures, never proposed production values.

Source evidence establishes the existing repo transport limitations and unchanged
Actions gates. Official docs establish only JSON API shape/version semantics.
Local tests establish only client behavior against modeled storage/auth. Missing
real facts include approved target/custody/authenticated transport, durable
cross-job platform qualification, trusted clock/fencing/crash recovery,
private retention/lifecycle/replay controls, storage costs and the original
provider/issuer/publisher/budget/receipt dependencies. No live access, policy
change, storage authentication, payment or deployment was performed.
