# Internal remediation candidate for eeab541a

Use synthetic data for verification. No deployment or finding closure is implied.

## Changed operator inputs

- The companion denies browser staging by default. Start it with a local, exact
  `--allow-stage SOURCE ROOT` pair for each authorized operation. Use absolute
  paths with no link components. The signed stage proposal now includes
  `source_path`, `source_sha256` and `staging_root`. Review those fields in
  the external authorizer before enabling the operation.
- Repository artifact routing requires `--repository-root`. The configured
  directory must be a trusted location. Approval of the root belongs to the
  operator. The file must be regular and at most 100 MiB.
- Loopback services reject ambiguous lengths, transfer encoding and request
  bodies above 64 KiB. Failed authentication does not charge the companion quota.

## Storage and analysis

- Intake and family/section review hash and extract the same bounded bytes.
  Staging verifies the source before writing any partial copy. Windows holds
  directory handles without delete sharing. Unix uses directory-relative I/O.
  Stage publication refuses replacement. Rollback rechecks file identity.
  Package writes use exclusive random temporary names.
- Keep destination directories private to the operator. A writer with the same
  access can still race leaf operations. No guarantee against hostile concurrent
  modification of regular files or privileged operations is made.
- PDF extraction stops at 500 pages or the requested character budget, with a
  hard ceiling of two million characters. A single page and parser internals
  can still be expensive. Search may omit text beyond these limits.
- CSV uses a leading apostrophe for formula-like values. XLSX disables formula
  and URL inference. Relationships resolve within an intake root and by hash.
  Lineage inferred independently from the database also constrains dataset
  splits at import and export. Human family labels may only add constraints.
- Verify existing allocations and regenerate exports before use. A lineage
  conflict is a review stop. Never relabel examples just to pass the check.
