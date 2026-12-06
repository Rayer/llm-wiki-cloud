# LWC-501 bootstrap diagnostic slice receipt

Base: `5bea6b0e1ff973b6be2be62fa6fdced8191d257c` (develop).
The original clean worktree was fast-forwarded from `8e3e59b9a8c5cd195cb3fbb025fc4e89b0bb2750`; upstream `ProfileSnapshot` storage/readback is retained.

Reviewed r1 SHA256: `aeabb24357da5c9fc1f4526a08a0cbad3b2647d1d95ab1b41160e2f7be088118`.
Read-only issue export SHA256: `06246a51fadd42b2d2db730fef4d884c32fbb847734195e937f5403deb674f06`.
Session home was verified against the authorized Personal managed account before this implementation turn; no account switch or credential reads were performed by this worker.

## Behavior

Only a preparing reservation failing with `bootstrap_output_validate/model_accounting_invalid` can gain `bootstrap_accounting_diagnostic`. It contains one of six fixed reasons; only `guidance_over_limit` includes paired integer `actual_scalars` and `max_scalars`, extracted from a typed compile-guidance violation. Unknown errors are not parsed as text.

The dispatcher passes this optional value to the existing failure/release transaction. Existing identity, status and settlement fences precede the write. Terminal replay preserves the first receipt, including absence of metadata. The internal reader omits malformed/unknown metadata. Generic JSON serialization excludes this reservation field, and public DTOs/project failure projections retain their existing fields.

Validation predicates, row-by-row short-circuit order, messages, prompts, quota rules and retry policy are unchanged. The small dependency-free `profileaccounting` value package avoids a Firestore → profilederive → wikiindex/cache/GCS test import cycle discovered during broad compilation.

## RED → GREEN

On 2026-12-07, after adding the typed value contract and tests but before wiring validator branches, dispatcher or storage, ran from `apps/bff`:

```sh
FIRESTORE_EMULATOR_HOST=127.0.0.1:8787 go test ./internal/profilederive ./internal/handler/v1 -count=1 -run 'TestBootstrapAccountingDiagnostic|TestPipelineBootstrapAccountingDiagnostic'
```

RED: all six reason mappings and the combined-error priority cases returned nil metadata. Both actual preparation failures (row identity and 6001 Unicode scalars) reached failed/released with unchanged stage/class, but the terminal diagnostic assertion failed. The 6000-scalar control passed preparation. Raw RED output was retained locally in `/tmp/lwc501-red.log`.

After implementation, the final targeted race command is:

```sh
FIRESTORE_EMULATOR_HOST=127.0.0.1:8787 go test ./internal/profilederive ./internal/firestore ./internal/handler/v1 -count=1 -race -run 'TestBootstrapAccountingDiagnostic|TestPipelineBootstrapAccountingDiagnostic|TestQuotaReservationAccountingDiagnosticReadback|TestBootstrapAndManualGuidanceOutputBoundaries|TestPipelineIntentFreezesInputAndRetryUsesSameSnapshot|TestProfileRuntimeDurablySettlesOverLimitDerivationFailures'
```

GREEN: all three packages passed. Actual Firestore emulator transactions exercised preparation → failed/released and internal readback, manual refund, replay without mutation/second release, owner/attempt/status zero-write fences, optional legacy records, and source-commit project projections. The existing fake provider and runtime fixture were reused. The synthetic marker was checked against bounded diagnostic values, public DTOs, project projection, captured logs and trace attributes/events. Existing bootstrap/manual 6000/6001 controls and lifecycle tests also passed. Output: `/tmp/lwc501-green.log`.

Emulator: cached Firestore v1.19.8, loopback `127.0.0.1:8787`, launched with `/opt/homebrew/opt/openjdk@21/bin/java`. The system Java shim had no runtime; the installed JDK resolved that local tooling issue. These are local transaction checks, not Production evidence.

Broad check: `PATH=/tmp/lwc501-test-env/bin:$PATH env -u FIRESTORE_EMULATOR_HOST go test ./... -race -count=1` passed, exit 0. The isolated temporary Python environment supplies PyYAML required by existing workflow tests. Its initial run exposed the import cycle (fixed) and absent PyYAML (environment corrected). Final output: `/tmp/lwc501-bff-suite-final.log`. Emulator-dependent tests are skipped in this broad command; the focused emulator command above runs the slice's transaction checks explicitly. No storage emulator suite was run.

Additional emulator regression passed with `-race -count=1`: `TestScheduledAcceptedInvocationWith503RemainsClaimedAndReconcilesEmulator`, `TestScheduledConfirmedNotInvokedMarkerCannotReleaseReusedDailyReservationEmulator`, `TestProfileDispatcherDoesNotLetReleasedAttemptStartReplacementEmulator`, and `TestQuotaReservationAttemptReaderUsesExactArchiveEmulator`. Output: `/tmp/lwc501-emulator-regression.log`. `git diff --check` passed.

## Limits

This slice produces future receipts only. Historical validator predicates, the manual attempt's authorization/source linkage, publication and same-question citation acceptance remain UNKNOWN or outstanding under the original issue. No historical record was filled in, and no Production retry, merge, deployment, IAM or data change was performed.
