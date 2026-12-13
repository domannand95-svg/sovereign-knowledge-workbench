# Staging authorization candidate

No stage copy or rollback is permitted without an explicit signed approval for that operation. An authenticated denial never authorizes an effect. CLI and companion send the same proposal fields. The staging module rebuilds the proposal from the verified plan and checks the signature, decision, lifetime and proposal digest before consuming a unique grant and claiming the effect. Failed requests can still produce diagnostic or audit records.

## Deployment dependency

The existing Sovereign OS v3 signer is incompatible with staging in this branch. Keep staging disabled until a reviewed signer enforces the source, source SHA-256, destination, staging root, plan identity and operation. Including a field in the proposal hash does not prove policy assessed it. Do not fall back to v3. Review package output remains on its existing v3 contract.

## Proposed staging receipt v4

For stage_copy and rollback_stage_copy use contract_version sovereign.authorization.receipt.v4. Sign the ASCII domain SOVEREIGN_AUTHORIZATION_RECEIPT_V4, one byte 0x01 for approval or 0x00 for denial, and the existing v3 sequence of length-prefixed fields. The JSON authorized field must be a boolean. The proposal digest is SHA-256 of compact sorted UTF-8 JSON including operation, target, source_path, source_sha256, staging_root, report_sha256 (plan ID), requester_identity and authorization_nonce. A grant for one operation is never a rollback grant. Use a persistent, protected SKW_GRANT_LEDGER shared by the clients.

## Local filesystem prerequisites

Use a dedicated directory owned by the operator, with no writable access for
other users. The state database, staging journal, grant ledger and their
SQLite sidecars need trusted parents and single-link regular files. Use a
private staging root. Windows trusts the operator, SYSTEM, administrators
and TrustedInstaller. On POSIX, trusted root-owned sticky ancestors such as
/tmp are allowed above a user-owned directory.

New staging subdirectories and copies are private at creation (protected
operator-only DACL on Windows, including Python 3.11 and 3.12, or modes no
broader than 0700 and 0600 on POSIX). Legacy copies with different permissions
can be refused on rollback. Inspect these separately. Workbench does not
change permissions on existing user files.

WB1 remains open. Permission checks cannot establish stable file identity
between checking a path and using it. Keep directories quiescent and
exclude untrusted processes running as the same user.

On Windows each directory component is pinned with traverse access while it
is used, sharing read and write but not delete, so a pinned directory cannot
be renamed, removed or replaced by a junction. Attributes are read from the
pinned handle. Later lookups still pass through these pinned paths rather
than being handle-relative. Locations without traverse access on every
ancestor are refused. On POSIX the stage check inspects the pinned
descriptor that receives the copy.

### Compatibility and limits

Existing group-writable directories (for example mode 0775 under umask 002)
and Windows paths containing reparse points (including some OneDrive layouts)
can be refused. Older staging copies may fail rollback if their permissions
do not meet the new checks. Inspect them separately before upgrading.

Search uses a separate path-based read-only database opener. It does not
apply the state writer's trust checks. Its Windows fallback enables SQLite
query-only mode after opening. Use trusted locations even for search.

The companion allows 16 simultaneous connections. Headers and the declared
POST body share one 10-second input deadline. Authentication does not reset
it. Incomplete bodies are refused even when their prefix is valid JSON.
Service work after input completes is outside that deadline.

All holders of the companion's bearer token share one authenticated
request ceiling (`--rate-limit-per-minute`, default 120). Loopback source
addresses are chosen by the client and are not treated as separate
clients. Requests refused before authentication do not count. The token
gives no per-client identity, so this ceiling cannot stop one token holder
from using the whole allowance; separating clients would need distinct
credentials.
