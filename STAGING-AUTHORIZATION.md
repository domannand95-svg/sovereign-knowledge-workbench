# Staging authorization candidate

No stage copy or rollback is permitted without an explicit signed approval for that operation. An authenticated denial never authorizes an effect. CLI and companion send the same proposal fields. The staging module rebuilds the proposal from the verified plan and checks the signature, decision, lifetime and proposal digest before consuming a unique grant and claiming the effect. Failed requests can still produce diagnostic or audit records.

## Deployment dependency

The existing Sovereign OS v3 signer is incompatible with staging in this branch. Keep staging disabled until a reviewed signer enforces the source, source SHA-256, destination, staging root, plan identity and operation. Including a field in the proposal hash does not prove policy assessed it. Do not fall back to v3. Review package output remains on its existing v3 contract.

## Proposed staging receipt v4

For stage_copy and rollback_stage_copy use contract_version sovereign.authorization.receipt.v4. Sign the ASCII domain SOVEREIGN_AUTHORIZATION_RECEIPT_V4, one byte 0x01 for approval or 0x00 for denial, and the existing v3 sequence of length-prefixed fields. The JSON authorized field must be a boolean. The proposal digest is SHA-256 of compact sorted UTF-8 JSON including operation, target, source_path, source_sha256, staging_root, report_sha256 (plan ID), requester_identity and authorization_nonce. A grant for one operation is never a rollback grant. Use a persistent, protected SKW_GRANT_LEDGER shared by the clients.
