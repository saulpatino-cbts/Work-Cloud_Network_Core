# Changelog

All notable changes to the Cloud Network Assessment (CNA) Platform will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Changed

- **The Pillow audit exception now expires on 2027-02-04 UTC, 30 days later than before**
  (CORE #328). Pillow 13.0.0 is still the newest release and still affected by CVE-2026-137940,
  with no fixed version published. The exception stays limited to that advisory and that version,
  and it still fails the audit from the cutoff on. Remove it when a fixed Pillow is locked.

## [1.0.0] - 2026-12-29

### Fixed

- **The release publishes the signed image instead of building a second one (`310-release-version`).**
  The first `v1.0.0` run failed: it also built `linux/arm64`, and the draw.io package in the
  image exists for amd64 only. Had it passed, it would have put an unsigned digest on `latest`,
  because only `200-build-images` signs. `310` now gives the digest `200` built, signed and
  attested for the tagged commit its version tag (`scripts/ci/promote_release_image.sh`) and
  leaves `latest` alone. It refuses a commit `200` has not published and an image whose revision
  label names another commit. Tag a release only after `200` is green on that commit.
- **`310` sets up Buildx before it logs in to Docker Hub.** Setting up Buildx pulls the public
  `moby/buildkit` image. The keyless token covers this repository only, so with the login first
  that pull was refused and the release stopped before it tagged anything.

### Added

- **The trusted engagement bundle for portal publication (CORE #351).** An
  appliance's `320` downloaded the bundle from its own run, which never produced
  one, and nothing proved which workflow made it. The Core now owns the format
  and both ends:
  - `cna bundle create --engagement-id --environment --output-dir` writes a
    deterministic `engagement-bundle-<engagement_id>-<environment>.tar.gz`
    (gzip `mtime` 0, sorted members, `created_at` from `SOURCE_DATE_EPOCH` or
    the newest source file, never the wall clock) holding `bundle-manifest.json`
    (`schema_version` 1, `kind`, `engagement_id`, `environment`, `created_at`,
    `cna_version`, `build_sha`, and a `path`/`sha256`/`size` list),
    `<engagement_id>/reports/deliverable_manifest.json` marked
    `"path_base": "engagement"` with engagement-relative paths, the optional
    `reports/findings_report.json` and the deliverables. It reads the store's
    own layout (working-directory-relative record paths included), refuses a
    deliverable outside the engagement directory, refuses a record naming the
    access record (a hard-link alias included), and refuses inputs over the
    limits `extract` enforces. It prints one
    JSON line with `artifact_name`, `archive`, `sha256` and `file_count`.
  - `cna bundle extract --archive --engagement-id --environment
    --expected-sha256 --dest` checks the digest, lists every member before
    writing, and refuses absolute paths, `..`, backslashes, members outside
    `<engagement_id>/`, symlinks, hard links, devices, FIFOs, duplicates,
    unlisted files, oversize archives, and any engagement, environment,
    schema, size or digest mismatch. It extracts only into an empty root and
    removes what it wrote on refusal. A missing, truncated or corrupt archive
    and a member colliding with another on disk are refusals too. Refusals
    exit 3.
  - `cna publish run` rebases the record paths of a manifest marked
    `"path_base": "engagement"`, so it runs unchanged with `--data-dir <dest>`;
    any other manifest keeps its path format.

  The appliances own the plumbing: one approved producer workflow on
  `refs/heads/main` that uploads and attests the archive, and a `320` that takes
  the producer `run_id`, verifies the attestation, then extracts — all before
  any cloud login (saulpatino-cbts/Work-Cloud_Network_Azure_Appliance#167,
  saulpatino-cbts/Work-Cloud_Network_AWS_Appliance#225). `CLAUDE.md` records it
  as contract item 6.

### Changed

- **Build catalog v2: a digest-only, per-role contract for vendor registries
  (CORE #354).** `latest-build.json` gains `schema_version: 2`,
  `registries.dockerhub` and `evidence{}` (`role_annotation`, `provenance:
  slsaprovenance02`, `sbom: buildkit-spdx`, `signature_storage:
  oci-referrers`). Every v1 key is unchanged, so `390`,
  `370` and the appliances' current readers are unaffected. The schema is
  `.deployment-catalog/latest-build.schema.json`. `CLAUDE.md` contract item 2
  records the rules for the vendor registries:
  - a digest is identical in every registry;
  - signatures and attestations are copied with the digest as OCI referrers
    (the pinned cosign v3 writes Sigstore bundles there; legacy `.sig` / `.att`
    tags of older digests are copied too), never re-signed;
  - an SBOM is required from v2;
  - the Docker Hub fallback is bounded and never automatic;
  - v1 digests can be rollback targets only from Docker Hub.

  The mirror job that copies to vendor ECR and ACR and adds
  `registries.ecr` / `registries.acr` is a follow-up. It needs the vendor
  registries and their push trust first. Appliances:
  saulpatino-cbts/Work-Cloud_Network_AWS_Appliance#174,
  saulpatino-cbts/Work-Cloud_Network_Azure_Appliance#134.

- **DD-019 retention runs from a write-once first-delivery date (CORE #350).**
  `cna publish run` used to anchor the 90-day window on the local access
  record's `issued_at`, which every republish rewrote and which an appliance
  `320` run (a fresh artifact) did not carry. The anchor is now
  `.cna-first-delivery.json` in the publish storage, beside the deliverables
  (`{"schema_version": 1, "engagement_id", "first_delivered_at"}`), created
  once with create-if-absent (S3 `If-None-Match: *`; Azure
  `upload_blob(overwrite=False)`; an S3 409 conflict is retried) and never
  rewritten. A first delivery records it only after the portal page is
  uploaded, so a failed publish starts no window, and retention enforcement
  deletes everything but the marker (and refuses to delete anything while
  the marker is missing, so a legacy delivery needs a reviewed backfill
  first). Every publish checks it after signing is
  prepared and before any upload (and again, with a fresh clock, right before
  uploading), re-reads it before refusing so a concurrent first delivery is
  adopted, and exits **3** with a
  URL-free message when the window has closed, when the marker is unparsable,
  names another engagement or lies more than five minutes in the future, or
  when it is missing although the engagement was delivered before (a remote
  `index.html` or a local access record). The access record and
  `--record-file` gain `first_delivered_at`. Legacy deliveries use the new
  `cna publish backfill-first-delivery`: a dry run proposes the earliest
  trusted `--evidence` instant, refuses missing, unparsable or future evidence,
  and `--apply` needs `--board-decision` and never overwrites; evidence
  earlier than an existing marker is refused for a board decision. The API's own
  publish path already anchored on its earliest, append-only
  `PortalPublication` row and is unchanged. Appliances: `320` passes the CLI's
  exit status through (saulpatino-cbts/Work-Cloud_Network_Azure_Appliance#166,
  saulpatino-cbts/Work-Cloud_Network_AWS_Appliance#225); the publish identity
  needs read on the marker, which blob read grants on Azure. On AWS it also
  needs `s3:ListBucket` on the engagement prefix: without it a missing marker
  reads as 403, which fails closed (exit 3), not as a first delivery. Any
  storage failure on the marker is a sanitized exit-3 refusal, and the
  recorded instant is taken after the portal upload, not at link issuance.

### Removed

- **The unwired AWS security-findings collector (CORE #315).**
  `cna/modules/security/discovery/aws_security.py` (`AWSSecurityDiscovery`:
  Security Hub, GuardDuty and Config findings) had no caller and never had one.
  The AWS appliance withdrew the five actions its role script granted for it
  (saulpatino-cbts/Work-Cloud_Network_AWS_Appliance#151), so the collector, its
  package and its test are deleted, and `cna/modules/security/module.yaml` now
  declares no AWS actions. The `security` module keeps its manifest, which other
  modules depend on. `AWSRegionTopology.security_findings` stays so stored
  topologies still load; nothing fills it. To collect security findings again,
  wire a collector first, settle its data classification, and only then ask the
  appliance for the grant.

### Security

- **Every published digest is signed with its build commit (CORE #361).**
  `scripts/ci/sign_image.sh` now signs `cosign sign -a role=<role> -a
  commit=<GITHUB_SHA>`, so the commit the `*-sha-<7>` tag and the catalog
  `commit` name becomes signed material, as the role did in CORE #207.
  `390-scan-images` re-verifies it with `-a commit=<manifest commit>`
  (`verify_published_image.py` takes the commit as an optional third argument
  and names a commit mismatch as such). This closes, on the core side, the gap
  the appliances' `check_rollback_schema_floor.py` documents: it read the floor
  commit from the tag, which the signature does not bind. Digests published
  before this change carry no commit annotation. The appliances' side is pending,
  tracked in saulpatino-cbts/Work-Cloud_Network_AWS_Appliance#238 and
  saulpatino-cbts/Work-Cloud_Network_Azure_Appliance#193: until those land and
  `REQUIRE_SIGNED_IMAGE_COMMIT` is turned on, the floor check still reads the tag.

- **Stored credentials are written as v2 ciphertext (CORE #304, Phase 2).**
  Both tiers now write `v2:<kid>:<iv>:<tag>:<ct>`, binding the key id into the
  GCM tag. Legacy values stay readable, and the re-encrypt job now also converts
  current-key legacy values; run it (dry run, then `--apply`, then a dry run
  with `stale=0 failed=0`) once every replica runs this release. Safe because
  both appliances' 210/220 rollback floor now refuses any digest older than the
  #306 v2 reader (`9aab3d5`; AWS #229, Azure #186). A rollback below this
  release is still possible down to that floor; nothing older can be deployed.

- **Separate BYO provider keys from cloud credentials (CORE #346).** Web and
  API use the dedicated BYO keyring; the API no longer needs the cloud keyring.
  Existing BYO rows require a quiesced re-encrypt before the new release serves
  traffic. See the runtime inventory for the cutover and rollback constraints.

- **Break-glass stays revoked after a redeploy (CORE #341).** The migrator
  records revocation in the same transaction as credential and session removal.
  Restoring a revoked login requires a separate, audited migrator command with
  an approved change reference; setting the secret on a regular deploy no longer
  restores access.

- **A one-off job removes legacy provider error text from stored rows (CORE
  #324 item 3).** Runs before CORE #312 / #316 stored raw provider exception
  text (account ids, ARNs, request ids) in `DiscoveryJob.errorMessage`,
  `progressLog` and topology `block_reason`, and in blocked-subscription
  `Finding.description`. Display has redacted it since CORE #319; the new
  `node provider-text-tools/scripts/scrub-legacy-provider-text.mjs` in the web
  image rewrites the stored values (`lib/legacy-provider-text-scrub.ts`).
  Error messages and progress logs become what the pages already show, stored
  only when the page shows that unchanged in turn; the one exception is a legacy
  sanitized AWS downstream error, stored as the message the API writes today,
  which the page then shows without its AWS service health advice. A
  `block_reason` becomes a fixed value with the same reason category (or none),
  checked to render the same advice, so the inventory banner's precedence
  across subscriptions is unchanged; a blocked finding becomes the description the
  API writes today, keeping only the subscription id and reason category.
  Dry run unless `--apply`; QUEUED and RUNNING jobs are skipped; each write is
  guarded by the values and `updatedAt` read, and keeps `updatedAt`; it refuses
  without `CNA_APPLIANCE_CLOUD` set to exactly `aws` or `azure`; output is counts and fixed messages
  only. It writes production data, so it runs only in an owner-scheduled window,
  after a backup and a reviewed dry run. `300-test-codebase` smoke-tests it in
  the built web image.

- **Removing `LOCAL_ADMIN_PASSWORD` now revokes break-glass (CORE #322, Azure
  #38).** `.env.example` already said "blank = feature off", but the migrator's
  `prisma/seed-local-admin.js` only skipped when the variable was unset. A local
  admin seeded by an earlier deploy kept its password and its sessions, so
  removing the secret did not turn the feature off. Now a deploy with the
  variable unset or blank clears the password hash of every local admin account
  and deletes their sessions in one transaction, and logs a warning with the
  counts. Where no local admin was ever seeded nothing changes. CORE #341
  supersedes the original secret-and-redeploy re-enable behavior. The `migrations` CI job
  checks the revocation against PostgreSQL 16. Appliance action: none for the
  code. Operators should know that removing the secret and running `210`
  revokes break-glass.

### Security

- **The BYO data-egress acknowledgement is bound to a recorded configuration
  epoch (CORE #318 item 1).** Both tiers record the BYO configuration (the
  enabled providers, `[]` outside `byo-api`, and the optional new
  `CNA_AI_CONFIG_EPOCH`) in the `ai.byo.configEpoch` setting. Every change mints
  a new random epoch and deletes the acknowledgement in the same transaction.
  An acknowledgement is valid only under the epoch it was confirmed in, so a
  provider list whose change was recorded and is then reverted does not restore it. The first
  observation is retried in the background (5 s backoff, doubling to 300 s)
  until the database answers, in every mode including `saas`, so a BYO → SaaS
  change made while the database was down still withdraws consent once it
  recovers. A confirmation re-checks the epoch under a row lock, and a clear or
  a key save mints a new epoch, so a form loaded before a withdrawal can no
  longer recreate consent. Each deletion keeps the `ai.byo-egress-ack.clear`
  audit, with the new reason `config-epoch-change`. Observation then repeats
  every 60 s for the life of each process, so a replica still running an
  older configuration re-withdraws an acknowledgement another one recorded. An
  invalid configuration (malformed `CNA_AI_CONFIG_EPOCH` or provider list)
  records none of its own values but still deletes the acknowledgement, with
  the reason `config-invalid`; when it deletes one, the stored configuration
  gets a fresh epoch, so a form loaded earlier cannot confirm. The destructive PostgreSQL integration test refuses any
  `DATABASE_URL` that is not a loopback, test-named database.
  Both tiers take the same transaction lock before reading or creating the
  epoch row, so a first insert cannot race with a withdrawal that sees no row.
  - **Breaking for operators:** existing acknowledgements carry no epoch, so
    they are retired on the first start of this release, with a best-effort audit row. An
    admin must acknowledge once more.
  - **Limit:** without `CNA_AI_CONFIG_EPOCH`, a configuration that ran only
    while the database was unreachable, in processes that all exited before it
    recovered, leaves no record. A later revert can then make the earlier
    acknowledgement valid again. Closing that gap needs the deployment to
    inject a value that changes on every AI-configuration change, including
    reverts and rollbacks (see `.env.example`).
  - **Rolling deploys:** replicas, or web and api, running different
    configurations keep re-recording their own and deleting the
    acknowledgement. BYO is refused until they agree.

- **Web replicas share rate-limit budgets (CORE #314).** PostgreSQL now
  enforces the same sliding-window limits across all updated web replicas.
  Rate-limited requests are refused if the store is unavailable. Apply the
  additive migration before rolling out the web image; older images can
  still run against the migrated database.

- **Web npm audit clean again (CORE #335).** The lockfile moves the transitive
  `es-toolkit` (via `recharts`) from 1.47.1 to 1.54.0, past the high advisory
  GHSA-mc5p-3gj7-h877 (`>=1.26.0 <1.53.1`), and the `postcss-selector-parser`
  override floor rises from `^7.1.6` to `^7.1.8` (locked 7.2.1), past the
  moderate GHSA-67xj-gfww-g738. `npm audit --audit-level=high` is unchanged.

- **Azure credential saves preserve AWS credentials (CORE #313).** Single and
  bulk saves return a fixed conflict if the label belongs to an AWS credential
  in the same engagement. A conflicting bulk save leaves the entire batch unchanged.
  Bulk writes have a 30-second transaction budget and return a fixed error if
  the transaction cannot finish.

- **Pillow audit exception expires on 2027-01-05 UTC** (CORE #328). The Python
  dependency gate temporarily ignores only CVE-2026-137940 for locked Pillow
  13.0.0, and only when no other Pillow version is in the export. The
  locked rendering libraries require Pillow, but static inspection found no
  call path to the affected ImageMath operations. The audit still checks the
  full hash-pinned export in strict mode. Remove the exception when an
  unaffected Pillow release is locked. `tests/unit/test_pip_audit_exception.py`
  runs the step's own shell body and fails if the exception widens, outlives
  the UTC cutoff, or masks another scanner failure; delete it with the exception.

- **Delivery-portal tokens stay out of `Referer` and the web error log
  (CORE #320, follow-up to AWS appliance #167).** A portal link carries a
  30-day bearer token in its path (`/api/portal/<token>`). `next.config.ts`
  now sends `Referrer-Policy: no-referrer` on every `/api/portal/*` response,
  including what Next.js answers itself (405 for another method, 404 for an
  unmatched sub-path), on top of the header `lib/portal-route.ts` already set
  on its redirect and its uniform 404. Before this change, those
  framework-generated responses got only the blanket
  `strict-origin-when-cross-origin`. `onRequestError` in `instrumentation.ts`
  logged the request path, error message and stack verbatim; all three now go
  through `redactPortalTokens` (`lib/log-redaction.ts`), so an error that
  escapes a portal route writes `/api/portal/[redacted]` instead of the token.
  No tracing SDK is initialised in the core, and the API never receives a
  portal path.
- **An api-tier BYO acknowledgement withdrawal is audited (CORE #318 (part)).**
  When `cna-api` deletes the BYO data-egress acknowledgement because the
  enabled providers changed or BYO was disabled, it now records the same
  `ai.byo-egress-ack.clear` `AuditEvent` row the web tier writes (system actor,
  `reason`, `previousProviders`, `currentProviders`), so the trail is complete
  whichever tier withdraws first. The row is best effort and written
  synchronously after the delete commits, in its own transaction: a failed
  insert is logged by class name only and never undoes the withdrawal. Its
  INSERT runs under the 5 s statement timeout and the pool wait under
  `CNA_DB_POOL_TIMEOUT_SECONDS`; opening a connection and the COMMIT are not
  bounded, except by the 10 s abandonment of the startup check. Metadata
  values are cleaned and capped as the web's `boundString()` does (control
  characters to spaces, 512 code points plus `…[truncated]`). A test pins the
  constants, bounds and metadata keys to `apps/cna-web/lib/ai-byo-credentials.ts`
  and `apps/cna-web/lib/audit.ts`. The durability of a withdrawal while the
  database is down (item 1) remains open.

  The portal URL with a trailing slash (`/api/portal/<token>/`) was still
  answered by Next.js's built-in 308, which no header rule reaches: Next.js
  16 sends every config redirect with `resHeaders: null`. `next.config.ts` now
  sets `skipTrailingSlashRedirect` and re-declares that redirect, unchanged,
  for every path except `/api/portal` and paths with a `%` escape in their
  first two segments. `middleware.ts` answers those with the same 308 and adds
  `Referrer-Policy: no-referrer` to every response whose path is, or decodes
  to, a portal path, such as `/api/porta%6C/<token>`. Before this change,
  those escaped forms got Next.js's 404 with only
  `strict-origin-when-cross-origin`. The only portal responses still without
  the header are the 308s Next.js sends for a repeated slash or a backslash
  (`/api/portal//<token>`): Next.js normalises those before any header rule
  or middleware runs. They have no body and redirect to the canonical URL,
  which carries the header.

  Side effects:
  - A trailing-slash URL under `/_next/` gets a 404 directly instead of a 308
    to the same 404, because Next.js keeps custom redirects off its own
    assets.
  - A non-portal `/api/<segment with %>/` gets a 404 instead of a 308 to a
    404.
  - `<Link>` no longer strips a trailing slash in the browser; no link in the
    app has one.

- **The API job-status endpoint no longer returns stored error text (CORE
  #324).** `GET /discovery/jobs/{job_id}` drops `errorMessage` and
  `progressLog`, which can hold pre-CORE #316 provider text. When the web cannot
  reach `/discovery/start` (single or "start all"), it now stores a fixed "could
  not be reached" message and keeps the thrown error in the server log. A saved
  credential that cannot be decrypted is reported with its own fixed message
  before any request is sent. A start
  failure's backend detail is stored only when it is an allow-listed message,
  so a proxy's error page is stored as the API status text instead. The allow-listed
  `job is …, not QUEUED` message accepts only `DiscoveryJobStatus` values.
  Scrubbing stored rows stays a separate, owner-scheduled task.
- **Pages, reports and exports redact provider text stored before CORE #312
  (CORE #319).** Rows a discovery run wrote before CORE #312 can still hold raw
  AWS / Azure error text (account and subscription ids, ARNs, request ids,
  resource paths) in a topology `block_reason` or a blocked-subscription
  finding's description. Those rows are now redacted when rendered, not
  migrated. A legacy blocked finding is shown as fixed text naming at most its
  category ("see the discovery logs" otherwise). That applies on the findings
  page, which sanitizes on the server so the raw text never reaches the client;
  on the report, executive and technical presentation, traffic, finops and
  resilience pages; and in the encyclopedia report, the technical report and
  the Obsidian vault export. The inventory shows a legacy free-text
  `block_reason` as fixed authorization advice where one applies and as
  "Discovery was blocked; see the discovery logs." otherwise, instead of its
  first line. Category-format reasons, blocked findings written since CORE
  #316 and all other findings render unchanged. The executive report, the HTML
  preview, the `finding_detail.j2` card and the PPTX deck show an observed fact
  through the same `finding_display` filter, whatever produced the report. A
  blocked description is shown as is only when it is exactly one the API
  writes, rebuilt from its fixed fields (`tests/fixtures/blocked_finding_descriptions.json`
  pins the web and Python checks to the same strings), not when it merely starts
  and ends like one. Discovery job rows are redacted too: the connections page
  and `GET /api/discovery-jobs/[jobId]` show a pre-CORE #312 progress-log line
  (`… skipped: <error>`, `WARNING — <collector>: HTTP <status> — <error>`,
  `Metrics: <error>`, `NOT accessible — <error>`, `BLOCKED — <reason>`) with its
  provider text replaced by "see the discovery logs"; an entry's continuation
  lines are redacted with it, so a multi-line error cannot leak a `RequestId:`
  on the next line. A `BLOCKED — ` reason, and a category reason on the
  inventory, is shown as is only when it is a complete canonical reason (the
  category, its fixed remediation and, for Azure, an `Affected collectors:`
  list of known collectors); `other: <provider text>` is rebuilt from the
  category alone. AWS refusal and stored-credential messages must match a whole
  writer template (a role ARN, a credential mode and the fixed remediation
  only), not just their prefix; the role ARN follows the credential validators'
  grammar and limits, so any role they accept still displays. A plain-text
  log entry starts only at the writer's `[hh:mm:ss UTC] ` timestamp, so a
  bracketed continuation such as `[RequestId: …]` stays redacted with its
  entry. The API's `unauthorized` 401 detail displays as is. An `errorMessage` is
  shown as is only when it is on an allow-list of the messages today's code
  writes (`tests/fixtures/discovery_job_error_messages.json`, which a Python
  test pins against every writer in the API, and which also requires every
  `AwsAssumeRoleError` and `CredentialSourceError` to be built from fixed text
  and the role ARN or mode name only); any other value is shown as
  fixed advice or "Discovery failed; see the discovery logs.". Current lines
  and messages are unchanged. Backfilling the
  stored rows is a separate follow-up, as is redacting the internal API's
  `GET /discovery/jobs/{job_id}`, which the web tier does not call.
- **Raw provider error text no longer reaches stored or displayed discovery
  data (CORE #312).** AWS `Error.Message` and Azure `HttpResponseError` text can
  carry account and subscription ids, ARNs, policy fragments and request ids, and
  discovery copied it into a region's or subscription's `block_reason`, into
  `collection_error` on metrics and BGP items, and into progress-log lines the web
  tier shows. Those fields now hold a fixed category (`auth_failed`,
  `access_denied`, `opt_in_required`, `throttled`, `other`) plus static
  remediation text, defined in `cna/modules/network/discovery/provider_errors.py`
  with per-provider remediation constants; the raw text goes to the server-side
  logger only, with CR and LF escaped so it cannot forge log lines; per-item
  metric failures log it at WARNING. Azure 401 and
  `ClientAuthenticationError` are `auth_failed` (fix the credential — a service
  principal secret or certificate, or the managed or workload identity
  `DefaultAzureCredential` resolves to), not an RBAC denial; the AWS region
  throttle codes are the retry wrapper's own list, and an AWS HTTP 429 is
  `throttled` whatever its code. The AWS
  `AuthFailure` exception and the four Azure credential-rejected `CNAAuthError`
  messages no longer quote the provider either: they are fixed texts pointing at
  the discovery logs, with the SDK error chained as the cause, so the CLI's
  `Auth error:` line now shows the fixed text. The web summary decides the advice
  from a reason's leading category only (so mixed 401/403 failures show the
  `auth_failed` advice): Azure `access_denied` maps to the existing
  access-denied advice, every other category shows its stored remediation whole
  (bounded at 1000 characters, which fits the longest reason the backend writes;
  free text keeps the 220-character cap), and
  free-text reasons stored by earlier runs still render. The inventory banner and
  the blocked-subscription finding `apps/cna-api` records are category-aware
  (re-run later when throttled, fix the credential on `auth_failed`, grant Reader
  on `access_denied`, see the logs otherwise); the finding's description names
  the category and never copies the stored reason. Nothing stored reaches an AI
  model: `summarizeTopology` sends a reason's category alone (or `blocked (see
  discovery logs)` for legacy text), and the deliverable, comprehensive-report
  and chat prompts rebuild a blocked-subscription finding's description from
  fixed text and at most its category. Anything extracted from a description
  into a prompt (the report's compliance framework ids, the chat agent's
  inferred `rule_id`) is read from that rebuilt text, never the stored one.
  Backfilling legacy reasons and finding
  descriptions in stored data is a follow-up.

- **Stored credentials can now be re-keyed: versioned keyring and re-encrypt job
  (CORE #165, T-707, DATA-006).** One static `CREDENTIAL_ENCRYPTION_KEY` meant a
  rotation left every stored cloud credential (`CloudCredential.spSecretEnc`,
  `awsSecretEnc`) and BYO AI key (`AppSetting ai.byo.<provider>.apiKey`)
  undecryptable. `lib/crypto.ts` and its Python twin `cna/core/credential_crypto.py`
  now read a keyed format `v2:<kid>:<iv>:<tag>:<ct>`, where `kid` is the first 16 hex
  characters of HKDF-SHA256(key, info `cna:credential-encryption-key-id:v1`), a
  non-secret fingerprint, and `v2:<kid>` is GCM additional authenticated data, so a
  swapped or stripped header fails the tag. Decrypt selects the key by `kid` (an
  unknown one is named, the keyring never is); legacy `iv:tag:ct` values still
  decrypt, trying the current key and then each retired one, so nothing already
  stored breaks on upgrade. **Two-phase rollout:** Phase 1 (this entry,
  `CIPHERTEXT_WRITE_FORMAT = "legacy"` in both tiers) wrote the legacy form
  under the current key, so an incident rollback to an older image could read
  every value. Phase 2 (core #304, the v2 entry above) now writes `v2`; both
  appliances' rollback floor refuses any image older than this reader
  (`9aab3d5`). Rolling the image back during a rotation is
  unsupported (an older image reads only `CREDENTIAL_ENCRYPTION_KEY`). To revert
  safely, and only if the old key is not suspected compromised (if it may be,
  finish re-encryption under the new key instead): first withdraw every
  unexpired portal link issued before the switch, because restoring the old key
  makes links signed under it valid again; then swap the keys (old key back as
  current, new key into PREVIOUS, web and api together), deploy and wait until no
  replica still has the new key current, then re-run `--apply` until the dry run exits 0 with `stale=0` and `failed=0`, and only
  then roll the image back; links issued under the new key are then invalid and
  must be reissued.
  The new optional **`CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS`** holds comma-separated
  base64 32-byte decrypt-only keys. A malformed, empty or duplicate entry fails
  closed on both the encrypt and decrypt paths, and no error contains a key. The
  job `node credential-tools/scripts/reencrypt-credentials.mjs` (in the web image;
  `scripts/reencrypt-credentials.mjs` in a checkout) is a dry run by default and
  rewrites with `--apply`. It covers every encrypted store, declared once in
  `ENCRYPTED_FIELDS` and pinned to the schema and to every caller of `encrypt()` by
  tests. In Phase 1 it moved only values the current key could not open
  (those under a retired key); since Phase 2 it also converts current-key legacy
  values to v2 and leaves current-key v2 values byte-for-byte untouched. It pages by
  keyset, so a row deleted mid-run cannot end the scan early. It is idempotent,
  writes row by row only where the stored value AND the row's `updatedAt` are still
  the ones it read (any concurrent save to the row, even one to the other secret
  or a non-secret field, is counted as a conflict, never clobbered), keeps
  `updatedAt`, decrypts every nonempty value it scans (so a corrupted current-key
  value is counted failed, never current), verifies each new value decrypts, and
  prints counts only. Exit 0 = clean, 1 = failures or conflicts (re-run),
  2 = refused. Runbook in `.env.example`, rolling and decrypt-only first: add the
  new key to PREVIOUS everywhere, deploy and wait until every web and api replica
  runs it; then make it current with the old
  key added to PREVIOUS, keeping any earlier decrypt-only key still protecting
  rows until the final clean scan (web and api together) and deploy; wait until every old-key
  replica is stopped and its in-flight writes have drained; then dry run,
  `--apply`, and a dry run again; remove the old key only when that last run
  exits 0 with `stale=0` and `failed=0`. Client-portal links are signed with a
  key derived from the current key only, so a rotation invalidates them and they
  must be republished; the Client deliverables panel still labels a publication
  from before the switch "Portal live" until it expires (it does not yet record
  the signing key). Node and Python vectors are pinned in both directions, and
  tests pin that what `encrypt_as("legacy", ...)` writes is readable by the
  pre-keyring decrypt logic. The web image smoke test in `300-test-codebase.yml` runs the job's `--help`
  so the image path is exercised, and asserts the job exits 2 (refused) when
  `CREDENTIAL_ENCRYPTION_KEY` is empty. At server start (Node runtime only) the web
  app logs one keyring line: an info line naming the current key id, or an error
  line with a fixed message when the keyring is malformed. It is warn-only (never
  throws, health unchanged) and skipped when no key is configured.
  **Contract item 4 change:** both appliances must inject the new optional variable
  (from an optional `CNA_CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS` secret) into the web
  container, and into the api container in `byo-api` mode; unset keeps today's
  behaviour.

### Changed

- **Regenerating the interactive assessment keeps the published one until the
  replacement completes (CORE #310).** `createInteractiveAssessment` used to
  delete the published assessment before generating its replacement, so a
  failed generation (key not decryptable, acknowledgement withdrawn, provider
  down) left the client with nothing. The replacement is now created
  unpublished; on COMPLETED one lease-guarded transaction
  (`completeAndPublishReplacing` in `lib/job-lease.ts`) publishes it and deletes
  the previous rows, and their blobs are removed after the commit. A failed or
  lost-lease generation changes nothing published, and neither does a
  replacement with failed sections: the orchestrator turns a provider outage
  into placeholder sections rather than an error, so when a published
  assessment exists such a replacement is marked FAILED instead
  (`lib/interactive-assessment-publish.ts`). The client deliverables page
  and the presentation gate now select the published, completed assessment
  first, and the client deliverables page offers **Regenerate** next to a
  published assessment, so regenerating no longer means delete-then-create.
  It also shows a running or failed first generation instead of "No
  interactive assessment created".

- **Web: one live discovery job per credential, Cancel, and deliverables that cannot
  spin forever (CORE #164 / CORE T-706, part 2).** Starting discovery takes a per-credential
  advisory lock, expires a dead job (no heartbeat for 3 minutes, or QUEUED for 3
  minutes) and reuses a live one instead of running the credential twice; a 409 from
  the API means "already running", not a failure. Running jobs get a Cancel button.
  Background deliverable generation (`after()`) now holds the same heartbeat lease: it
  renews `heartbeatAt` every 30 seconds, only the lease owner can complete or fail the
  row, a web restart's orphans are reaped to FAILED with an "interrupted — generate
  again" step when the page or the progress poll loads, and a second live generation of
  the same type is refused. Encyclopedia editions and single-shot generation use the
  same locked claim; a live (leased) deliverable cannot be deleted; the engagement moves
  to REVIEW only when a generation actually completes, in the same transaction; a
  completion write that fails marks the row FAILED and removes its orphaned blob; and
  one credential that cannot be claimed no longer strands the others.

- **API: discovery jobs hold a heartbeat lease and persist in one transaction (CORE
  #164 / CORE T-706, part 1).** `/discovery/start` claims a job only from QUEUED (a repeated
  POST returns 409 and starts nothing), a heartbeat thread renews `heartbeatAt` every 30
  seconds, and every progress, failure and completion write is guarded by the lease
  owner. Findings replacement, the engagement status advance and COMPLETED now commit
  in one transaction under `SELECT … FOR UPDATE`, so a crash or a lost lease leaves
  nothing half-written. A periodic reaper (and the startup and poll reaps) fails a
  RUNNING job whose lease expired after 180 seconds — keyed on the lease, so it is safe
  with two overlapping ECS tasks or Container Apps revisions — and a QUEUED job that
  never started; rows from an older image keep the `CNA_STALE_JOB_MINUTES` rule. SIGTERM
  releases this process's jobs at once. New `POST /discovery/jobs/{id}/cancel`.
  Migration `20261221000020_job_leases` adds five nullable columns and nothing else:
  **rolling the image back is safe** — an older Prisma client never selects columns it
  does not declare (the opposite of CORE #166's dropped columns), and older API code
  falls back to its `updatedAt` reaper. No new runtime variable. Findings replacement also
  takes a per-credential advisory lock, SIGTERM releases jobs before uvicorn drains
  background tasks, and AWS discovery checks the lease between accounts and regions.
  The final shutdown sweep is bounded like the signal path, so a stalled database
  cannot hang exit; discovery workers are daemon threads, so one blocked in a cloud
  call cannot hold the process open, and a second signal never re-enters the cleanup. **Upgrade note (one-time):** during the single rolling deploy that
  introduces this, a still-running older API task writes job rows unconditionally, as
  it does today, so a discovery started in that window is not protected by the lease.
  Start no discovery while the API revision is rolling (both appliances' deploy takes
  minutes); a job caught in the overlap can run twice or end with the older task's
  status, and running it again afterwards restores a clean result. Every later
  deploy is new-on-new and fully guarded.

- **`200-build-images` requests a registry token only on `refs/heads/main` (CORE #175).**
  A `workflow_dispatch` from a feature branch used to build, push by digest and sign
  all four images (only `tag-images` was main-only). `build-images` and `build-web`
  now refuse any other ref in their first step, before checkout and before the
  Docker Hub OIDC login; `tests/unit/test_build_workflow_ref_guard.py` fails if a
  job that logs in has neither a main-only job condition nor a guard ahead of its
  first login. A branch run executes the branch's copy of the file, so this stops an
  accidental dispatch only: the control that holds is the Docker Hub OIDC
  connection's rulesets. The owner action recorded on #175: the push ruleset's
  subject claim becomes
  `repo:saulpatino-cbts@170048591/Work-Cloud_Network_Core@1370837717:ref:refs/heads/main`
  (this repository uses GitHub's immutable subject claims), and because
  `310-release-version` logs in on `v*` tag pushes, a second ruleset
  `…:ref:refs/tags/v*` with Image Push keeps releases working, paired with a GitHub
  tag ruleset restricting who may create `v*` tags (Docker docs,
  <https://docs.docker.com/security/authentication/oidc-connections/rulesets-claims/>,
  checked 2026-12-21).

- **A withdrawn release identity can never be tagged (#185).** `CHANGELOG.md` records
  `## [1.0.0-rc1] - withdrawn`. `310`'s preflight (`scripts/ci/check_release_version.py`)
  now refuses any tag whose version a `withdrawn` heading names, in either pre-release
  spelling (`-rc1` or `-rc.1`), even if a dated heading for it is added later. The
  decision recorded on #185: the first tag is `v1.0.0`, and a further candidate, if
  one is wanted, is `v1.0.0-rc.2`, never `rc.1`. Both are cut by the version-bump
  release pull request, opened once the open High items (#164, #165, #179) are closed.
  The version stays `0.8.0b0` until then.

- **The cosign pin shared by three repositories is recorded once (#257).**
  `scripts/ci/cosign_pin_manifest.py` names the agreed `COSIGN_VERSION` (v3.1.6)
  and the eight files that carry it: two here and three in each appliance.
  `tests/unit/test_cosign_pin_manifest.py` turns red on a core bump that skips the
  manifest, on a pin in any other workflow, on a duplicate `COSIGN_VERSION` key, and on a `cosign-installer` step whose `cosign-release:` is a literal or missing.
  `--sibling <checkout>` reads an appliance's last-fetched `origin/main`. It requires
  `origin` to be exactly that appliance, prints the commit it read, and applies the
  same rules to every workflow there. It is a local step, deliberately not a CI fetch.
  It passed on 2026-12-21 against AWS `a43b80c4` and Azure `6ba5fcb3`.

- **Every published image states one licence, matching `LICENSE`, and no longer ships
  the Aeonik font (#184).** The CLI image was labelled `Proprietary` while the
  repository is Apache-2.0, and the API, web and migrator images had no label. The CLI,
  API and web images also carried the CBTS Aeonik font, and nothing available shows
  that its licence allows redistributing it from a public repository or from these
  images. So the safe option is taken:
  - Both `Aeonik-Regular.ttf` files are removed.
  - The web app no longer loads the font through `next/font/local`, and the report CSS
    has no `@font-face`.
  - The existing font stacks still name Aeonik first, so it renders only where a device
    already has it installed. Everywhere else they fall back to Inter or the system
    sans-serif.
  - Every shipped stage is labelled `org.opencontainers.image.licenses="Apache-2.0"`.

  `LICENSE` is unchanged. `tests/unit/test_image_licence_label.py` pins the labels and
  fails if a font file, an `@font-face` rule or a `next/font/local` import returns. The
  font file remains in git history. Restoring the font needs the owner's confirmation
  of the redistribution right on #184.

- **The retired worker image is no longer a `370-registry-cleanup` target (#177).**
  `worker-sha-*` left `COMPONENT_PATTERNS` and `worker-latest` left `PROTECTED_RAW`,
  so 370 now prunes and protects only the four published roles. Any `worker-*` tag
  still on Docker Hub matches no pattern, so 370 never deletes it, and as a live tag
  it keeps its cosign signature out of the orphan pass; the tags themselves are
  deleted by a human (the exact step is on #177). The control flow of 370 is
  unchanged. `tests/unit/test_shared_list_reconciliation.py` now fails if a retired
  role is pruned or protected again.

- **A release tag must match the tree before anything is built (`310-release-version`).**
  310 used to build and push an image for any `v*.*.*` tag on any commit. A new
  `preflight` job, holding only `contents: read` and no OIDC token, now runs
  `scripts/ci/check_release_version.py` before the release job mints a Docker Hub
  credential, and refuses the tag unless it is strict SemVer (`-alpha.N`, `-beta.N`
  and `-rc.N` are the only pre-releases), equals the version in `pyproject.toml` (as
  canonical PEP 440), the `cna/__init__.py` fallback, `apps/cna-web/package.json` and
  both root versions of its lock, has a dated `## [<version>] - YYYY-MM-DD` heading
  here, and is the checked-out commit, reachable from `refs/remotes/origin/main` (fully
  qualified, so a pushed tag named `origin/main` cannot shadow it). On today's tree a
  `v0.8.0-beta.0` tag would be refused for the missing heading alone (#185 still
  decides the first tag). `tests/unit/test_release_preflight.py` also fails any pull
  request that lets the recorded versions drift apart. What 310 publishes is
  unchanged.

- **`semver` in the web lock moved to 7.8.6 (GHSA-rfgr-cjwv-66j6, Dependabot #115).**
  The four 7.x copies (under `jsonwebtoken`, `sharp`, `is-bun-module` and
  `@typescript-eslint/typescript-estree`) were 7.8.4/7.8.5, inside the ReDoS range;
  the 6.x copy took its patch release. Lock-only, no manifest change.

- **Web dependency audits now gate CI at HIGH.** `300-test-codebase`
  audits the full npm dependency tree after installation, including development
  dependencies, without a warning-only fallback.

- **A transient mirror reset no longer fails an image publish: the build step is
  retried, not the download (#262).** `200-build-images` publishes, signs and attests
  every image, and every shipped stage runs the distribution security upgrade on each
  build, so every publish reaches a Debian or Alpine mirror. One reset from a mirror
  failed the whole thing (`libgvc6`, observed on a green commit during #166). The
  obvious fix is not available: the Dockerfiles pin `Acquire::Retries=0` deliberately,
  because apt below 3.0.4 (CVE-2026-109518, DSA-6607-1) needs a non-zero retry count
  for its HTTP redirect/resume hardlink verification bypass, and 0 is the recommended
  mitigation. That control is untouched, and `tests/unit/test_image_security_upgrade.py`
  still pins it.

  `scripts/ci/retry_image_build.sh` wraps each publishing build instead. Every attempt
  is a fresh `docker buildx build`, so apt starts from a clean state with no partial
  file to resume and no hardlink carried between attempts — the retry the CVE needs is
  an in-protocol one, and re-running the build never offers it. Three attempts, waiting
  15 s then 30 s, and the failure is **classified** before any of that: an integrity or
  signature failure, a `404`, a missing package, a 401/403, a Dockerfile defect or a
  full disk fails on the first attempt, as does anything the classifier does not
  recognise — the default is to fail, not to retry. Only a transient transport error is
  retried. The cost is accepted and stated: an attempt is a full rebuild, because
  `PUBLISH_CACHE_BUST` busts the cache from the upgrade layer onwards.

  A JavaScript action cannot be wrapped in a shell loop and `docker/build-push-action`
  has no retry input, so the four publishing builds are now `docker buildx build`
  commands that spell out what the action supplied — including
  `builder-id=<run URL>` on `--provenance`, which the appliances verify as
  `predicate.builder.id`. Each build now proves that value reached its own provenance
  before the digest is signed, rather than letting a missing builder id surface as a
  refusal in both appliances at deploy time. `crazy-max/ghaction-github-runtime`
  (SHA-pinned) re-exposes the Actions cache runtime the action used to inject, and the
  cache export carries `ignore-error=true` so an unreachable cache cannot fail a
  publish that built and pushed correctly. `tests/unit/test_build_retry_wrapper.py`
  pins the wiring and runs the wrapper for real; `test_image_security_upgrade.py` now
  reads both build forms, so it keeps watching the workflow that publishes.

### Added

- **The credential re-encrypt job now runs against real PostgreSQL in CI (CORE #309).**
  `lib/credential-reencrypt.pg.test.ts`, in the `migrations` job of
  `300-test-codebase` after `migrate.sh`, seeds Azure and AWS `CloudCredential`
  secrets and a BYO key under an old key, runs `--apply` with the real keyring,
  and asserts the plaintext and `updatedAt` are unchanged, a save injected
  between the job's read and write is kept and reported as a conflict, and every
  value still decrypts once the old key is dropped. Same opt-in
  (`CNA_PG_INTEGRATION=1`) and disposable-loopback-database guard as the BYO
  epoch test.

- **The client portal panel flags a link a key switch has invalidated (CORE #308).**
  Portal tokens are signed only with a key derived from the current
  `CREDENTIAL_ENCRYPTION_KEY`, so after a switch every outstanding link fails
  verification while the panel kept saying "Portal live". Each new
  `PortalAccessToken` row now records `signingKeyId`, a non-secret 16-hex HKDF
  fingerprint of the signing key (migration `20261226000022`), and the panel
  shows "Republish needed" when the live link's signer differs from the current
  key. The fingerprint lives on the token row, not `PortalPublication`: the web
  tier holds the key and writes the token; the API, which writes the
  publication row, never sees it. Links issued before this release have no
  signer record and are not flagged.

- **`cna publish run --expires-at <RFC 3339>` and `--record-file <path>`: one real
  expiry per publication (CORE #317, for AWS #165 / Azure #148).** Before, the CLI
  had several clocks: each S3 URL and each Azure SAS expired `TTL` after its own
  signing time, the access record and the portal page's "Expires:" came from yet
  another `now + TTL`, and the Azure delegation key was requested for
  `now − 5 min … now + 168 h` — 168 h 05 m, past Get User Delegation Key's
  seven-day validity — once per blob. Now `AccessManager.resolve_deadline` fixes ONE
  absolute UTC deadline (whole seconds) before any storage call: `now + TTL`, capped
  by the optional `--expires-at` (an offset is required; a naive, malformed or
  already-past value exits 2 before a storage client exists, and the message never
  echoes the value). The deployer's new `prepare_signing` may only lower it — S3 to
  the deployer TTL, Azure to `now + 7 d − 5 min` (so the key keeps its clock-skew
  backdate without its window or expiry passing seven days; a 168 h link therefore
  reads 167 h 55 m) and to the delegation key's returned `SignedExpiry` — and a
  signer that cannot leave at least five minutes, or whose key request fails, fails
  before anything is uploaded; a deadline that passes mid-run exits 1 instead of
  publishing dead links. S3 URLs are signed to the deadline itself: `ExpiresIn` is
  counted from the whole clock second botocore stamps the signature with, and a
  signing call that straddles a second (a role-session refresh) is signed again, up
  to three times, then fails closed — never by parsing the URL. Every object
  URL, the portal page, the stored access record and stdout then carry that same
  instant. `--record-file` writes the URL-free access record as JSON so a workflow
  can read `expires_at` without touching stdout, which carries the bearer portal URL;
  it is written after the URL is printed, so a failed write cannot lose the link.
  The record's `ttl_hours` stays the TTL policy; `expires_at` is authoritative.
  Backward compatible: without the new flags `cna publish run` keeps its TTL; an
  unprepared `S3Deployer` still signs `ExpiresIn = TTL` per URL (the API's AWS path
  is unchanged), while an unprepared `AzureBlobDeployer` now fetches one key on its
  first SAS and signs every blob to that deadline. The API's own access record still
  computes `now + TTL` after its uploads, so on the API's Azure path it can overstate
  the links by the upload time plus the 5-minute skew cap — same direction as
  before, a follow-up, not this item.
  The appliances pass 320's session end through `--expires-at` once an image
  carrying this is published; the 30-day appliance-mediated link (CORE #260) is
  untouched.

- **Opt-in TLS on the ingress → web hop: `CNA_WEB_TLS_MODE` (CORE #251) — a contract
  item 4 change, default off.** Both appliances terminate the browser's TLS at their
  ingress and reached the `cna:web-*` container over plain HTTP, so the session cookie
  crossed the private hop in clear. Setting `CNA_WEB_TLS_MODE=self-signed` makes the
  container serve TLS on the same `PORT` (3000), `/api/health` included. Why it is
  worth doing: defence in depth for the session cookie on that hop, at near-zero cost
  (one ECDSA key generation per start, no new dependency, no new image package), and
  opt-in. `off` — also what an unset or blank value means — loads the standalone
  server exactly as before; any other value makes the container exit 1 at start with
  `CNA_WEB_TLS_MODE must be one of: off, self-signed`, so a typo fails closed rather
  than silently serving HTTP.

  **Where TLS terminates (the decision).** In the container's own Node process, in
  front of Next.js: `apps/cna-web/runtime/start.mjs` (the new `CMD`) moves the
  unmodified standalone `server.js` to `127.0.0.1:3001` and puts a `tls.Server` on
  the original `PORT` that pipes every decrypted connection to it, byte for byte. Not
  a Next.js `https` custom server: Next 16's `startServer` refuses a certificate
  outside `next dev`, and working around that means copying the generated `server.js`
  and calling Next internals. Not a separate reverse proxy (nginx, Caddy) either: a
  second binary and its CVE stream in the final stage for one listener. Because the
  forwarder never parses HTTP, Next sees exactly the request — including the
  ingress's `X-Forwarded-Proto` — it sees with TLS off, so HSTS, secure-cookie and
  redirect behaviour is identical in both modes (checked locally: the same
  `Strict-Transport-Security` header on `/api/health` in both). The rationale is also
  at the top of `runtime/tls.mjs`.

  **The certificate** is generated at every start with `node:crypto` — an ECDSA
  P-256 key and a 30-day self-signed X.509 v3 certificate (CA:FALSE, serverAuth, SAN
  = container host name, `localhost`, `127.0.0.1`), DER-encoded by a short encoder in
  `runtime/tls.mjs` instead of an npm package (`selfsigned` pulls in `node-forge`) or
  `apk add openssl`. It is never baked into the image, committed or written to disk:
  the key and certificate exist only in the process's memory and are handed to
  `tls.createServer` as PEM, so there is no key file for another process, a
  filesystem snapshot or a mounted volume to pick up, and no `/tmp` dependency. The
  key is never logged — the start-up line names only the certificate's SHA-256
  fingerprint, SANs and expiry. Self-signed
  suffices on AWS because the ALB "does not validate these certificates. Therefore,
  you can use self-signed certificates or certificates that have expired" (AWS ELB
  docs, checked 2026-12-12). TLS 1.2 is the floor. The runtime files are root-owned in
  the image, so the `nextjs` user cannot rewrite them. `PORT=3001` is refused in
  `self-signed` mode (it is the loopback port).

  **The forwarder is bounded and transparent.** It is a byte pipe in both directions
  (`stream.pipeline`, half-open sockets): a client that half-closes after its request
  still gets the answer, and sockets are torn down only on error. A handshake must
  finish within 60 s (matching Next's `headersTimeout`) and the socket of any failed
  handshake is destroyed explicitly — Node 26 leaves a timed-out one open otherwise;
  concurrent connections are capped at 2048, so the forwarder refuses new ones
  instead of exhausting descriptors; a listener error after start (`EMFILE` on
  accept, …) is logged, not fatal. Failed handshakes (scanners, plain-HTTP clients)
  are logged as error codes only, aggregated to at most one line a minute. On
  `SIGTERM`/`SIGINT` the forwarder stops accepting at once while Next.js drains open
  requests and exits (143 on `SIGTERM`, as before).

  **Health and smoke.** CORE #251 switched `HEALTHCHECK` to `runtime/healthcheck.mjs`,
  which probes `/api/health` over HTTP, or HTTPS in `self-signed` mode. The original
  pass rule was `status < 500`; see CORE #338 under Fixed for the 503 exception.
  `200-build-images` keeps its default-mode smoke
  test unchanged and adds a `self-signed` one (`curl -k` over HTTPS; plain HTTP on the
  TLS port must get no HTTP answer) before signing; `300-test-codebase`'s pull-request
  web image build now smokes both modes and the fail-closed exit. The new smoke steps
  poll `/api/health` until a deadline instead of sleeping a fixed time, and remove
  their containers through an exit trap. Tests:
  `apps/cna-web/runtime/tls.test.ts`; `tests/unit/test_env_inventory.py` lists `PORT`
  and `HOSTNAME` as image-set, not appliance-injected.

  **Appliance action.** Default off needs no action: no deployed appliance changes
  behaviour on upgrade. **Supported on the AWS appliance only for now.** To opt in, it
  sets `CNA_WEB_TLS_MODE=self-signed` on the web container **and, in the same change**,
  switches its backend to HTTPS: the ALB target group protocol to HTTPS with protocol
  version **HTTP1** (the forwarder offers no ALPN, so an HTTP2 or gRPC target group
  cannot talk to it) and its health check protocol to HTTPS (an ALB target group's
  protocol is fixed at creation, so this means a new target group). Azure — the
  Container Apps ingress/backend as applicable, but *not verified here:* Container
  Apps' HTTP ingress documents only a `targetPort`, and whether it can speak TLS to
  the container was not established, so the variable stays `off` on Azure until the
  Azure appliance confirms it (`.env.example` says so too). Anything
  else that calls the web container over HTTP directly (for example a
  `CNA_DRAWIO_MCP_URL` pointing at it) would also need HTTPS.

- **The client delivery portal link reaches 30 days, and can be withdrawn (#260).**
  The owner needs a deployed appliance's delivery portal reachable for up to 30 days.
  It was hard-capped at 7 days, and that cap was not arbitrary: **neither cloud can
  serve a 30-day object URL.** An Azure user delegation SAS cannot outlive its
  delegation key, which Azure caps at 7 days; an S3 pre-signed URL stops working when
  the credentials that signed it expire, and the appliance's ECS task role hands out
  ~6-hour sessions, so AWS failed sooner than Azure rather than later. A long-lived
  IAM user access key tops out at the same 7 days and reintroduces a static credential.
  CloudFront signed URLs would have solved it on AWS alone — Azure Front Door has no
  signed-URL equivalent — and would have split the platform in two.

  So the link no longer points at storage. It points at **the appliance**, which is
  already internet-reachable through its CDN, and carries a signed portal access
  token. `GET /api/portal/<token>` and `/api/portal/<token>/d/<name>` validate the
  token and mint a **short-lived** SAS or pre-signed URL — five minutes, ceiling
  fifteen — then redirect. The link lives 30 days; the object credential lives
  minutes; and it is one design on both clouds.

  **Revocation is the point, not a bonus.** No SAS, pre-signed URL or CloudFront
  signed URL can be withdrawn before it expires. At seven days that was tolerable; a
  30-day bearer link that stays live after a client relationship ends is a different
  risk. `revokePortalAccess` sets `revokedAt` on every live token for the engagement
  and the redirect endpoint checks it on every exchange, so withdrawal takes effect on
  the next request. The new `PortalAccessToken` table (migration
  `20261214000018_portal_access_token`) holds the token's id, scope, cloud, index
  object, expiry, revocation and a use counter — **and no part of the signature**, so
  a reader of that table can see which links exist but cannot mint or forge one.

  **No new environment variable, and no appliance Terraform change.** The token is
  signed with HMAC-SHA256 under a key derived by HKDF-SHA256 from the existing
  `CREDENTIAL_ENCRYPTION_KEY`, with the `info` label
  `cna:portal-access-token:v1`. That derivation is domain separation, not decoration:
  `lib/crypto.ts` uses the same root secret as an AES-256-GCM key, and using one key
  as both an AEAD key and a MAC key is the classic key-reuse mistake. The link's
  origin comes from `NEXTAUTH_URL`, which both appliances already set, and both CDNs
  already forward `/*` to the web origin, so the route needs no new behaviour there.
  The runtime environment contract (`CLAUDE.md` item 4) is unchanged.

  **`cna publish` and workflow 320 are untouched.** They are not appliance-mediated
  and have no 30-day requirement, so they keep issuing direct signed URLs under the
  storage ceiling. That is enforced structurally rather than by convention:
  `access_manager.py` now has two named ceilings — `DIRECT_LINK_MAX_TTL_HOURS`
  (7 days, the platform limit) and `APPLIANCE_LINK_MAX_TTL_HOURS` (30 days, the
  token's) — and `compute_expiry` **defaults to the storage one**, so a caller that
  has not thought about indirection cannot record an expiry the cloud will not
  honour. `/publish` opts in by supplying `portal_link_base`; without it the handler
  behaves exactly as before, signed URLs and all.

  The portal page's own deliverable links go through the appliance too. A 30-day page
  whose downloads died after six hours would not have been a fix, so `/publish` now
  uploads the deliverables **unsigned** when it is publishing an appliance-mediated
  portal and writes `<base>/d/<name>` links into the generated `index.html` — no
  signing credential is spent on a URL nobody will use.

  Security properties worth stating plainly: the token is **signed, not encrypted**,
  and carries only a token id, an engagement id and an expiry — nothing about storage.
  A holder of the link can read that one engagement's `portal-<id>` scope, read-only,
  until the token expires or is revoked; `generatePortalObjectUrl` builds the
  reference from the token's own scope, so no spelling of the object name reaches
  another engagement. Every refusal — unknown, revoked, expired, tampered, wrong
  engagement — returns the same 404 with the same body, so nothing can be probed. The
  redirect carries `Cache-Control: no-store` and `Referrer-Policy: no-referrer`,
  because the page the client is on contains the token and the target *is* a
  credential. **The token and the minted URL are never logged, returned in an error,
  or written to an audit row.** Each exchange is recorded as `portal.access.use`
  against the token id, with issue and revocation recorded as `portal.access.issue`
  and `portal.access.revoke`; audit writes are budgeted per token so an endpoint
  anyone holding a link can call cannot grow the table without bound, and a token that
  fails its signature is never audited at all.

  Five further properties came out of an adversarial review of the above and are
  tested the same way. Publishing again **supersedes**: the new publication
  overwrites the objects every older link addresses, and the withdraw control only
  ever shows the newest link, so republishing revokes the engagement's live tokens
  and records why. The exchange itself is **budgeted** per token id — a leaked link
  is held outside the organisation with no session in front of it, and each request
  past the signature costs a database read and a paid call to the cloud's control
  plane to mint a credential; because the key is taken from the *signed* payload, no
  caller can invent keys to fill the limiter. The link base the web tier supplies is
  pinned to the redirect **route**, not just to an https origin, so the page that
  leaves the appliance cannot be aimed at any other endpoint of it. The scope
  recorded on a token row is **reconciled** against the one the signer would build,
  rather than being decoration. And the object name the API chooses is now
  ASCII-folded to a name the web tier's reader accepts: a deliverable titled
  "Café Ltd" used to produce `café-ltd.html`, which the redirect endpoint refuses —
  and because every refusal is deliberately identical, that would have looked exactly
  like a revoked link. `tests/unit/test_portal_object_name_contract.py` reads the
  reader's regex out of `apps/cna-web/lib/blob.ts` and applies it to the writer's real
  output, so the two cannot drift apart again.

  One residual risk, which code here cannot close: **the token is in the URL path**,
  so it appears in CDN, load-balancer and ingress access logs. That is inherent to a
  link a client pastes into a browser. Shortening the access-log retention, or
  redacting the path, is appliance-side work and is tracked there.

- **An audit trail, and the plaintext OAuth tokens are gone from the database (#166).**
  Two halves of DATA-009. The appliance kept no record of who performed an
  administrative or destructive action: deleting an engagement removes the engagement
  row and, by cascade, every credential, finding, document and deliverable under it,
  and the only trace was a `console.error` emitted when a blob delete happened to
  fail. Changing a cloud credential or saving a BYO AI provider key left nothing at
  all. The new `AuditEvent` table records who (`actorId`, `actorEmail`, `actorRole`,
  captured at write time), what (`action`, `outcome`), to which row (`engagementId`,
  `targetType`, `targetId`, `targetLabel`) and non-secret detail (`metadata`), written
  by engagement teardown, cloud-credential save and delete, the AI engine switch and
  BYO AI key save and clear. It carries **no foreign keys on purpose**: an
  `onDelete: Cascade` on `engagementId` would delete the record of a teardown along
  with the engagement, and one on `actorId` would do the same when a user is removed,
  erasing exactly the two events the table exists to keep. It has no `updatedAt` and
  nothing updates or deletes a row; database-level append-only enforcement (revoking
  UPDATE and DELETE from the application role) belongs to the appliances, which own
  the database role, and is **not** done here.

  `lib/audit.ts` is the only writer. It never records a secret in any form — not a
  value, not a prefix, not a length, not a hash — and two layers hold that: the static
  one is `lib/audit.guard.test.ts`, which strips string and template literals from
  every shipped file and fails the build if the argument text of a `recordAuditEvent(`
  call names an identifier that holds a plaintext secret (`spClientSecret`,
  `awsSecretAccessKey`, `apiKey`, `spSecretEnc`, …), also refuses any file but
  `lib/audit.ts` touching `prisma.auditEvent`, and reconciles the declared action list
  against the call sites in both directions; the runtime backstop drops secret-named
  metadata keys and bounds every value. Unlike the header allow-list in
  `lib/log-redaction.ts`, a static scan is *complete* here, because metadata keys are
  authored in this repository and never supplied by a caller. `recordAuditEvent` also
  never rejects — it returns whether the row was written — so an audit-table problem
  cannot turn a completed delete into a 500 for an operator who cannot reach the box.
  The trade is stated rather than hidden: the write is outside the action's
  transaction, so this is a best-effort trail, not an evidential ledger.

  The second half **drops `Account.refresh_token`, `Account.access_token` and
  `Account.id_token`** rather than encrypting them. Nothing in this application has
  ever called Entra ID on a user's behalf — the provider establishes identity and
  nothing else — so the NextAuth Prisma adapter wrote three OAuth bearer tokens in
  plaintext at every sign-in and no code path ever read one. Encrypting a credential
  that is never used buys a key to manage and a decryption path to get wrong;
  dropping it buys neither. `@auth/prisma-adapter` 2.11 passes the provider's whole
  token set to `prisma.account.create`, and Prisma rejects an unknown argument rather
  than ignoring it, so `lib/auth.ts` now wraps the adapter and strips those three keys
  before the write — **without that wrapper the first sign-in after the migration
  fails with `Unknown argument 'refresh_token'`.** `prisma/schema.guard.test.ts` fails
  the build if a column or the wrapper goes away. `expires_at`, `token_type`, `scope`
  and `session_state` stay: they describe a grant that is no longer retained and are
  not credentials. Existing sessions are unaffected — session lookup reads `Session`,
  not these columns. The migration
  `20261213000017_audit_event_and_drop_oauth_tokens` is **destructive and
  irreversible** for that column data, which is the intent: the values are bearer
  tokens that expire long before any rollback window could matter. **Deploy ordering
  matters, and not in the obvious direction** — an image built before this change
  carries a Prisma client generated from the old schema, which still declares the
  columns, so it does *not* write NULLs: it names columns the database no longer has
  and Prisma fails the statement. Two call paths, and the second is the one that
  bites: `linkAccount` → `account.create` *writes* them, but `getUserByAccount` →
  `account.findUnique({ include: { user: true } })` *selects every `Account` scalar*
  and runs on **every** OAuth sign-in. So while an older image runs against a migrated
  database, **no sign-in succeeds** — not a new user, and not a returning user who
  already has an `Account` row. Sessions already established keep working, because
  `getSessionAndUser` reads `Session` joined to `User` and never touches `Account`: a
  rollback does not sign anyone out, it stops anyone from signing in. The new image
  must be live before, or together with, the migration, and must not be rolled back
  past it alone. Both appliances run
  the migration on their next migrator pass; it is a schema change inside the images
  and touches no item of the core ↔ appliance contract — no new environment variable,
  no tag or manifest or signing change.

  The first draft of this entry, of the migration comment and of the PR description
  all claimed the older image "would simply write NULLs". An independent read-only
  review caught that it would not, and a second pass over
  `@auth/prisma-adapter`'s own source caught that the review's correction was itself
  still too generous — it named only the write path, and the read path is what breaks
  every sign-in. Both corrections are recorded rather than quietly dropped, because
  the wrong version is the one that would have been read during an incident.

- **The client delivery portal publishes on AWS as well as Azure (#70).** Both clouds have
  had a Phase F deployer since the beginning (`cna/delivery_portal/s3_deployer.py`,
  `azure_blob_deployer.py`), and `cna publish` picked between them from its `--cloud`
  option, but the appliance API's `/publish` handler only ever constructed
  `AzureBlobDeployer`. An AWS appliance therefore had no external client portal at all:
  `isPortalPublishingAvailable()` returned false on AWS and the UI hid the control. The
  handler no longer names a cloud. `cna/delivery_portal/portal_publisher.py` is the one
  place the choice is made: `resolve_portal_storage()` reads `CNA_APPLIANCE_CLOUD`
  through the same normaliser the AI engine rules share with
  `apps/cna-web/lib/ai-engine-rules.ts`, validates that cloud's storage variable with the
  same rules `apps/cna-web/lib/storage.ts` applies, and returns a target;
  `build_portal_publisher()` turns the target into a publisher and imports only that
  cloud's SDK. Because the resolution is pure configuration — no SDK, no credential, no
  network — a misconfigured appliance is rejected with a 503 naming the variable before
  anything is queried or uploaded, and an engagement id that could escape its own storage
  scope is now a 422 rather than a sanitised 500.
  **No new environment variable, and no key material.** The AWS appliance already injects
  `CNA_STORAGE_BUCKET` and `AWS_REGION` into the api task and already grants its task role
  `s3:{Get,Put,Delete}Object` and `s3:ListBucket` on that bucket plus `kms:Decrypt` and
  `kms:GenerateDataKey` on the CMK; the S3 path uses boto3's default credential chain, so
  the task role signs everything and nothing reads an access key. The runtime environment
  contract is unchanged. The portal scope is `portal-<engagement id>` on both clouds — an
  Azure container, the matching S3 key prefix — which is exactly what
  `apps/cna-web/lib/blob.ts` already deletes on engagement teardown, so AWS cleanup was
  waiting for this and needed no change. `S3Deployer` gained
  `configure_cors_on_upload` (default `True`, so the CLI is unchanged) and the appliance
  passes `False`: the artifacts bucket's CORS belongs to the appliance's Terraform and the
  task role deliberately has no `s3:PutBucketCors`, so publishing one engagement's portal
  must not rewrite a bucket every engagement shares. `isPortalPublishingAvailable()` is now
  simply "is storage configured", on either cloud.
  **The scope is exact, after an independent review.** It is `portal-<engagement id>` with
  no case fold and no truncation: both are many-to-one and `blob.ts` applies neither, so
  folding would let two engagements share one scope — the second publish overwriting the
  first behind an already-issued signed URL — while leaving a scope teardown can never
  name, so retention would quietly never complete. An id that cannot make a scope both
  clouds accept is a 422 instead, and the id pattern uses `fullmatch` because Python's `$`
  (unlike the TypeScript regex it mirrors) also matches before a trailing newline.
  `build_portal_publisher` raises on an unrecognised cloud rather than falling back to one,
  and `ttl_hours` gains a floor of 1.
  **One honest non-parity, documented in the module rather than hidden:** an S3 pre-signed
  URL dies with the credentials that signed it, and the ECS task role hands out ~6-hour
  sessions, so a 168-hour portal link on AWS lasts the remainder of the signing session
  while an Azure user delegation SAS really does last its TTL. Closing that gap needs a
  longer-lived signing identity or a CloudFront signed URL, which is appliance-side work.
  **Not verified here:** no S3 bucket and no storage account was contacted — both
  deployers are mocked in `tests/unit/test_portal_publisher.py`, and a live both-cloud
  publish smoke test is still outstanding.

- **The ruff version is declared in one place, and CI runs the version the hook runs
  (#254).** Three declarations, two of them floors, already disagreeing: `rev: v0.15.10`
  in `.pre-commit-config.yaml`, `ruff>=0.17.6` in `pyproject.toml`'s dev group, and
  `pip install "ruff>=0.15.10"` in `300-test-codebase.yml` ahead of the **gating**
  `ruff format --check .`. CI therefore formatted against whatever ruff had released
  that morning while the hook ran exactly 0.15.10, so a formatting change in any ruff
  release failed a build for code nobody touched, detached from the commit that caused
  it, while the local hook kept calling the tree clean — the `COSIGN_VERSION` shape
  `CLAUDE.md` already warns about. `300`'s lint job now runs `pre-commit run ruff` and
  `pre-commit run ruff-format`, the shape the AWS appliance adopted in its own
  `300-validate` (AWS #150): the hook's `rev:` is the version, and the hook a
  contributor runs and the gate that fails the build are the same invocation of the
  same binary. The two spellings were converged on the newer, **0.17.6** — the value
  CI was already effectively running — rather than on the hook's stale 0.15.10, and
  `pyproject.toml` now pins `ruff==0.17.6` exactly, the same reasoning as the `ty` pin
  beside it, so a contributor's own `ruff check .` is that binary too. `ruff format`
  still gates: the `ruff-format` hook reformats in place and pre-commit fails any hook
  that modified a file, so CI fails exactly where `ruff format --check .` did, with the
  diff printed. Given up: `--output-format=github`, so lint findings are in the job log
  rather than as inline annotations — not worth a second version pin.
  `tests/unit/test_shared_list_reconciliation.py` closes the row, measuring every
  spelling against the hook's `rev:` as its one source: the dev-group pin must equal it,
  no other tracked configuration, workflow or Dockerfile may declare a ruff version at
  all, and the lint job must invoke both hooks through pre-commit. Each case was shown
  red against a mutated tree before being relied on. This is a static read of file text:
  it proves the declarations agree, not that a CI run installed what they say. The rest
  of #247's deferred version-pin sweep (the vendored-pack exclusion lists, the `80`
  coverage threshold, the `3.11` floor, `[build-system].requires` and the third
  `detect-secrets` declaration) is untouched and stays on #247.

- **The diagram editor is self-hosted; no customer topology can reach a draw.io-operated
  host any more (#183).** The editor was an iframe of the public draw.io embed service.
  The topology never travelled over HTTP to that service — it was passed by
  `postMessage` — but the code holding a complete customer network topology in the
  operator's browser was third-party JavaScript that cannot be pinned, cannot carry
  Subresource Integrity (SRI does not apply to iframe documents), is served with its own
  Content-Security-Policy rather than ours, and had unrestricted network access from its
  own origin; `libraries=1` also fetched shape libraries from that infrastructure on every
  use. Separately from the privacy question, the feature needed public egress at all, so
  an appliance in a private subnet or behind an egress filter got a spinner that never
  resolved. draw.io is now a static asset bundle of the web image, served at `/drawio` by
  the tier that already serves `public/` — **no new backend, no new container and no
  appliance infrastructure**, which was the owner's condition (2026-12-13) for preferring
  self-hosting. `apps/cna-web/scripts/fetch-drawio-webapp.mjs` downloads release
  **v32.8.3** and its Apache-2.0 licence text, verifies both against sha256 digests pinned
  in `scripts/drawio-webapp.pin.mjs`, and prunes the webapp from ~147 MiB to **45.3 MiB**
  (~18.6 MiB compressed) by dropping the Java servlet layer — dropping `WEB-INF` is the
  point, a static bundle has no backend — the unminified development sources, the sibling
  viewer and integrate applications, and ~60 localisations. A `drawio-webapp` stage in
  `apps/cna-web/Dockerfile` runs it, and the runner copies from that stage rather than
  from the build context, so a locally fetched copy cannot ship unpinned. The bundle is
  gitignored and dockerignored; nothing third-party is committed.
  **Verified rather than assumed:** the pruned bundle was served from a local static
  server and loaded in headless Chromium with all external DNS blocked
  (`--host-resolver-rules="MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"`) under a full netlog
  capture. The editor booted, answered `init`, accepted a topology containing an
  `image=img/lib/azure2/...` Azure icon, rendered it from the bundle, and produced a
  client-side SVG export. Every request went to the bundle, there were no 404s, and the
  netlog held no `diagrams.net`, `draw.io`, Google Fonts or icon-service entry. Three
  upstream properties make that hold rather than being luck, and each is why a version
  bump must repeat the run: `js/PreConfig.js` and `js/PostConfig.js` are loaded only on a
  host that is *not* draw.io-operated and null the export server and icon-search services;
  the error-logging endpoint is set only when the page's hostname ends in `diagrams.net`
  or `draw.io`; and `lockdown=1` plus `stealth=1` null the remaining remote icon caches and
  make the app report itself offline, disabling remote export, the realtime cache and the
  peer-to-peer collaboration script. The embed URL now carries `offline=1&stealth=1&lockdown=1`
  alongside the existing `embed=1&proto=json` handshake.
  Two things only a real build could have caught, and both were: Next.js serves `public/`
  by **exact path** and redirects `/drawio/` rather than resolving it to `index.html`, so
  the iframe names the entry document explicitly — the directory form works behind any
  ordinary static server and 404s in the appliance, the worst kind of difference; and
  `next.config.ts` applies `X-Frame-Options: DENY` to every route, which would have
  stopped the browser rendering the editor at all, so `/drawio/(.*)` gets `SAMEORIGIN`
  and nothing wider. Both were then re-verified by framing the editor from the real
  `output: "standalone"` server with external DNS blocked: the handshake completed, SVG
  came back, no 404 was served and no CSP violation was raised.
  **Enforcement, not just removal.** `middleware.ts` drops `https://embed.diagrams.net`
  from `frame-src` and sends `/drawio` a policy of its own in which *every* directive
  resolves to this origin and no host source appears anywhere — so a future draw.io release
  that grew an outbound call is blocked by the browser, not merely unexpected. draw.io 32.8.3
  was observed booting, loading and exporting under exactly that policy with no violation,
  and with neither `'unsafe-inline'` nor `'unsafe-eval'` in `script-src`. The handshake moved
  into `lib/drawio-embed.ts` as a pure function with both guards intact and now load-bearing
  for a new reason: with the editor same-origin, the origin check alone stops being a filter,
  so the `event.source` check is what distinguishes the editor frame from every other
  same-origin window. `lib/drawio-origin.guard.test.ts` fails the build if *any* shipped file
  under `apps/cna-web` names a draw.io-operated origin — in code, in a comment or in a
  string — with no exemption list, because an exemption list is how this kind of guard dies;
  the cost is that prose says "the public draw.io service" instead of spelling the hostname.
  `lib/drawio-embed.test.ts` exercises the whole host side of the editor path, including the
  URL and every handshake branch, with no network at all. The MCP tool's `embedUrl` and the
  diagram page's "Launch draw.io" link, both of which pointed at draw.io-operated hosts, now
  point at the appliance's own bundle.
  **Licence:** draw.io is Apache-2.0 (`https://github.com/jgraph/drawio/blob/dev/LICENSE`,
  confirmed via the GitHub licence API, 2026-12-12); the licence text is fetched at its
  pinned tag and shipped beside the bundle. The icon sets and stencil libraries carry one
  extra restriction, stated in `img/LICENSE` inside the release: they may not be used in or
  distributed with Atlassian products or anything in the Atlassian marketplace or plugin
  ecosystem. CNA is not an Atlassian product, so it does not bite here, and the upstream
  text says it does not cover end-user diagram output either. The project's README also
  reserves the draw.io logos and trademarks, which this change uses only as the unmodified
  product's own branding inside its own editor. **[REVIEW REQUIRED]** — redistribution of a
  third-party bundle inside a commercial appliance is a legal question, not an engineering
  one; the engineering reading above is offered for Legal to confirm, not relied on.
- **Every list that must agree in several places is now measured against one source
  (#247).** The Azure appliance found this shape in its own CI (AZURE #109): a workflow
  enumerated its Terraform roots while a guard *discovered* them, two authoritative
  lists with nothing comparing them. The sweep that notification asked for found five
  instances in this repository's own scope — the build manifest's schema, written as a
  `<<EOF` heredoc in `200-build-images.yml` and re-spelled in `resolve_scan_targets.py`
  and in two of `370`'s `jq` reads; `370`'s `COMPONENT_PATTERNS` and `PROTECTED_RAW`;
  the tag-class regexes in `200`'s `tag-images` step; the guardrail-script set, written
  out in `.pre-commit-config.yaml`, in `300-test-codebase`'s `repository-guardrails` job
  and in `test_guardrail_scripts.py`; and the Dockerfile lists in `300`'s `FILES=(…)`
  and `.github/dependabot.yml`. `tests/unit/test_shared_list_reconciliation.py` closes
  all five, each against **one** source: `resolve_scan_targets.IMAGE_KEYS` for the roles
  (the module that already fails closed on an unexpected manifest key), and the
  filesystem glob for the scripts and the Dockerfiles, so the new module cannot become
  the next unreconciled copy. The failure these prevent is silent: a fifth image role
  would be published, never scanned by `390`, never pruned by `370` and never protected
  from `370`, with every static check green. `370`'s retired `worker` role is recorded
  in an explicit `RETIRED_ROLES` set rather than deleted — tags pushed under a retired
  role outlive the role, and dropping the pattern would strand them unprunable. These
  are static reads of workflow text: they prove the files agree with one another, not
  that a published image, a registry listing or a Dependabot run behaves as they say.
  The version-pin half of the same class is **not** closed, and one row of it has
  already drifted — `ruff` is pinned at `v0.15.10` in `.pre-commit-config.yaml`,
  floored at `>=0.17.6` in `pyproject.toml`'s dev group and at `>=0.15.10` in
  `300-test-codebase.yml`, so CI runs whatever released that morning while the hook
  runs exactly 0.15.10. It is recorded on #247 for a follow-up rather than fixed here.

- **The unreferenced-module guard now asks *who* reaches a module, not only whether
  anything does (#244).** `tests/unit/test_unreferenced_module_guard.py` computed
  reachability once, from a root set that included `tests/`, and said so in its own
  docstring: "a module whose only caller is its own test still passes". It now
  computes reachability twice over the same import graph — once from production
  roots (entry points plus `cna.*` imports from any searched file outside `cna` and
  outside `tests/`; `apps/` and `scripts/` stay roots, because the API and the CI
  utilities run) and once with `tests/` added back. The difference is the set of
  modules only their own tests reach, and `ALLOWED_TEST_ONLY` ratchets it the way
  `ALLOWED_UNREACHABLE` ratchets the first question: one written reason per entry
  and a pinned count, both moving down only. The two lists are disjoint by
  construction and a test asserts it. Eleven modules are listed, every one read and
  classified rather than taken from the graph; none is reached dynamically, because
  the package has no `importlib.import_module` (only `importlib.metadata` version
  lookups), no `__import__`, no `pkgutil`, no entry-point group beyond
  `cna = "cna.cli.main:cli"` and no name-keyed dispatch, so `cna.core.module_runner`
  — the obvious suspect — is unwired rather than hidden. Being on the list is not an
  acceptance: `cna.modules.security.discovery.aws_security` is on it so the ratchet
  can hold while a human decides about the five IAM actions its manifest declares.

### Removed

- **`cna/core/topology_models.py` was a superseded draft of the topology contract,
  and is deleted (#244).** It declared a parallel set of Pydantic models for the
  discovery-to-diagram boundary ("Discovery engine (Phase C) MUST output these
  models") that Phase C never used: `cna/core/topology_schema.py`, now at version
  1.4.0, is the contract 21 production modules import. Nothing outside the module
  and its own test referenced it — no import, no docstring, no comment, nowhere in
  `apps/`, `scripts/` or the workflows. Removed with `tests/unit/test_topology_models.py`.

- **The AWS Reachability Analyzer collector is gone; discovery is read-only again, and
  now provably so (#192, CORE ARCH-02).** `ReachabilityAnalyzer` in
  `cna/modules/network/discovery/aws_network_depth.py` (BUILD-01 "C6") created a
  `network-insights-path` and an analysis in the customer's own account, tagged both,
  and deleted them again — the only code in the product that wrote to the account it
  was assessing, with a `finally` teardown whose failure was merely logged, so a lost
  delete left a billable resource behind. It had no caller: the only constructions in
  the tree were in its own tests, and `AWSDiscovery._collect_surpass_depth` deliberately
  skipped it. Removed with its five EC2 write actions, the `AWSReachabilityPath` schema
  record and the `AWSRegionTopology.reachability_paths` field it filled, the beehive
  graph branch that turned those records into `kind="reachable"` edges labelled
  "Live-verified", and its tests. Nothing produced that record, so no edge could ever
  carry the claim; checkpoints written earlier still deserialise, because pydantic
  ignores the dropped field. `cna/core/throttle.py`'s billable-call-site note and
  `test_billable_aws_call_sites_declare_themselves_non_idempotent` now cover
  `logs:StartQuery` alone.

### Changed

- **The withdrawn `1.0.0` heading is now `[1.0.0-rc1] - withdrawn` (#185).** The
  `## [1.0.0] - 2026-05-28` section recorded a release that was never cut: no `v*` tag
  exists, and `pyproject.toml` is still `0.8.0b0`, so the heading claimed a version the
  repository never shipped. The heading alone changes. The version bump in
  `pyproject.toml` and `package.json`, and the first `v*` tag, stay open on #185: the
  issue conditions the tag on closing the Critical/High rows of the v1.0 findings
  register, several of which are still open, and a tag triggers `310-release-version`.

- **`370`'s four refusals now say what they mean, and a scheduled run that cleans
  nothing finally tells somebody (#241, following #240).** #240 turned a bad Docker Hub
  listing from a *green* job that pruned the wrong things into a *red* job that prunes
  nothing. That is the right trade — a skipped cleanup costs storage, a wrong one costs
  deployability — but it left a weekly job that can stay red, with tag growth resuming,
  and nobody paged. Three things close that gap:
  - A **refusal-modes block** at the top of `370-registry-cleanup.yml` documents each of
    the four refusals (`no usable integer 'count'`, walked-short-of-`count`, a `digests{}`
    entry missing from the live set, and the `MAX_ORPHAN_DELETIONS` ceiling) with what it
    means, the likely cause, what to DO and what NOT to do. Each `::error::` line now
    carries an `OPERATOR:` pointer back to it, so the run log alone routes the reader.
    It lives in the workflow rather than a document because `CLAUDE.md` permits no new
    markdown file here and because that is where it is read at the moment the run goes
    red; anything longer-form belongs in the Wiki. The catalog cross-check's refusal is
    labelled the likely **false alarm** it is, naming the still-open assumption behind it.
  - A **`report-outcome` job** files, or comments on, one deduplicated issue in this
    repository when a *scheduled* run's cleanup job fails **or is skipped**. The skipped
    case is the one that mattered: with `DOCKERHUB_PERSONAL_USERNAME` unset the job is
    skipped and the run reports *success*, which is how `370` has gone green every week
    since 2026-10-26 without once completing a cleanup (every run before that, back to
    at least 2026-09-21, failed). It uses only the built-in `GITHUB_TOKEN` and
    `issues: write` — no new secret, no external account, no third-party action — and a
    notifier that cannot file is a `::warning::`, never a second red job.
  - **`MAX_ORPHAN_DELETIONS` keeps the value 200 and gains the basis it never had.** The
    live backlog could *not* be measured: `hybridcloudworks/cna` is private, so an
    unauthenticated read of the tag listing returns HTTP 404. What is counted instead,
    from this repository's own history, is that 44 publishes have landed since
    2026-10-26 (the first date cosign signing actually succeeded), each leaving 8 derived
    tags, against a `KEEP_COUNT` of 10 — so the first successful run should find roughly
    `(44 - 10) × 8 = 272` orphans and trip the ceiling. That is a prediction from commit
    history, labelled as one, not an observation of Docker Hub. The ceiling is
    deliberately **not** raised to absorb a one-off backlog: it governs the steady state,
    where the number is tens, and it remains the only backstop against a page set
    truncated at the tail. #233 stays **mitigated and bounded, not provably closed**.

  Still open, and deliberately not claimed: whether Docker Hub's per-tag `digest` equals
  the index digest `docker/build-push-action` records in `digests{}`. Settling it needs
  one `workflow_dispatch` with `dry_run=true`, which only a human can run.

- **`FoundryAgentClient` is migrated to the `azure-ai-projects` 2.x surface, and
  `azure-ai-agents` is gone (#228, closing the dated reprieve CORE #214 recorded).**
  The 1.x transport — create a thread, post a user message, create and poll a run,
  then scan the thread's messages for the latest assistant text, with a best-effort
  thread delete in a `finally` — is "Agents (classic)". Microsoft documents it as
  deprecated and retiring 2027-03-31, `azure-ai-projects` 1.x has shipped nothing
  since 2025-09-12, and nothing would have announced the retirement: every failure
  path here raises `FoundryAgentError`, so `RecommendationEngine` would have degraded
  silently to `MCPRouter` and then to the offline library, on every finding, forever.

  2.x is a protocol replacement, not a rename. `AIProjectClient.agents` still exists
  but is an `AgentsOperations` — agent *management* (`create_version`, `get`, `list`,
  sessions) — with no `threads`, `messages` or `runs` attribute at all. Invocation
  moved to the OpenAI Responses protocol, reached through
  `AIProjectClient.get_openai_client()`. The whole transport is now one
  `responses.create(input=..., extra_body={"agent_reference": {...}}, timeout=...)`:
  no thread, nothing to poll, nothing to clean up, and `_latest_assistant_text` is
  replaced by `_response_text`, which prefers the SDK's `output_text` aggregation and
  falls back to walking `response.output` message blocks. `azure-ai-agents` is removed
  from `pyproject.toml` and `uv.lock`; it was only ever declared because 1.x's
  `AIProjectClient.agents` returned an `azure.ai.agents.AgentsClient`, and nothing
  imports it now. The bound is `azure-ai-projects>=2.3.0,<3` — the floor is 2.3.0, not
  2.0.0, because hosted agents are GA from 2.3.0 and the service stopped requiring the
  `Foundry-Features: HostedAgents=V1Preview` header there, so no preview opt-in is
  needed.

  No model id moved with it, and none was introduced. A prompt agent's model belongs to
  its portal-side definition; naming one in `responses.create` would override server
  configuration from a call site, which this repository forbids. A test asserts the
  call carries no `model` key.

  The agent is named per *request*, not per client. `get_openai_client(agent_name=...)`
  exists in 2.x but points the client at a **hosted** agent's own dedicated endpoint
  (`{endpoint}/agents/{name}/endpoint/protocols/openai`), which a portal-configured
  prompt agent does not have; `extra_body["agent_reference"]` against the project
  endpoint is the documented path for this kind of agent.

  **This is a change to runtime-contract item 4 in `CLAUDE.md`, and both appliances are
  affected.** 2.x has no lookup that accepts an `asst_...` id, so
  `FOUNDRY_RECOMMENDATION_AGENT_ID` stops being an id. The current spelling is
  `FOUNDRY_RECOMMENDATION_AGENT_NAME`; the old name is still read as a deprecated
  alias, so an appliance that has not been redeployed keeps working if its value is
  already a name. A value still *shaped* like an id is rejected with a message naming
  the variable and saying what to put there — rejecting is the only honest option,
  because sending an id where the service expects a name fails server-side with
  something far less legible, and that failure would vanish into the generic fallback
  warning. Sibling issues are open in both appliance repositories.

  Sources read 2026-12-12 and recorded at the bound:
  <https://learn.microsoft.com/azure/foundry/agents/how-to/migrate>,
  <https://learn.microsoft.com/azure/foundry/agents/how-to/migrate-hosted-agent-preview>,
  <https://learn.microsoft.com/azure/foundry-classic/agents/concepts/threads-runs-messages>.

  **Not verified against a live Foundry project.** The agent, its MCP tools and its
  instructions all live server-side, and this repository has no Foundry project to call.
  Everything below is offline: the SDK surface is read off the real installed
  distribution, and the transport shape is asserted against a recording double. Whether
  a real portal agent answers the prompt with the required JSON array is unproven, as it
  was for the 1.x code this replaces.

- **`tests/unit/test_sdk_surface_contract.py` now pins the 2.x surface, in both
  directions (#228).** `_probe_foundry_agents` asserts the positives the call site
  needs — a callable `AIProjectClient.get_openai_client`, and a callable
  `.responses.create` on what it returns — and also that `project.agents` does **not**
  carry `threads`, `messages` or `runs`. The negative half is what keeps the test able
  to fail if the surface moves again: `get_openai_client` exists in 1.x too, so a probe
  that only checked the positive would not notice a downgrade back to the retired
  major. It still builds the real client from the real installed distribution with a
  credential that raises if anything asks it for a token, so a probe that reached the
  network would fail loudly rather than pass slowly. The `azure-ai-agents` row is
  removed from `SDK_SURFACES` with the dependency. Verified against both the locally
  installed 2.10.0 and the locked 2.12.0.

  `tests/unit/test_foundry_agent_client.py` gains the regression guard for the
  transport itself: a recording double in place of `AIProjectClient` asserts that one
  `responses.create` carries the agent *name* in `extra_body["agent_reference"]`, that
  `get_openai_client()` is called with no `agent_name`, and that no `model` is passed.
  Reintroduce a thread, a message and a polled run and there is no `responses.create`
  to record, so it fails.

- **One `# ty: ignore` where there were two, and the reason changed (#228).** The 1.x
  call site carried two `missing-attribute` suppressions on `.agents`. 2.x did not fix
  the upstream packaging defect behind them: `azure/ai/projects/__init__.py` still
  imports `from ._patch import *` only under `if TYPE_CHECKING:`, then rebinds
  `AIProjectClient` unconditionally from `._client`, so a checker resolves the
  generated class and cannot see the patched `get_openai_client` even though
  `_patch.pyi` declares it. One per-line `# ty: ignore[missing-attribute]` remains,
  with the reason at the call site, and the attribute's real existence is asserted
  against the installed distribution by the surface contract test. The rule is spelled
  `missing-attribute`, which is what the **pinned** `ty==0.0.107` calls it; a newer ty
  renamed it to `unresolved-attribute`, and a local checkout running an older or newer
  binary than the pin will disagree about the name. `ty check` is back at "All checks
  passed!" under the pinned version.

- **Both module permission lists are rebuilt from the calls the code actually makes
  (#192).** `cna/modules/network/module.yaml` and `cna/modules/security/module.yaml`
  were stale in both directions. The network list named `ec2:DescribeVpnConnections`,
  `ec2:DescribeCustomerGateways`, `networkmanager:GetNetworkTopology`,
  `cloudwatch:GetMetricData` and `directconnect:DescribeVirtualInterfaces`, none of
  which the code calls, while omitting `sts:AssumeRole`, `sts:GetCallerIdentity`,
  `organizations:ListAccounts`, `ec2:DescribeRegions`, `ec2:DescribeInternetGateways`,
  `network-firewall:ListFirewalls`, `network-firewall:DescribeLoggingConfiguration` and
  `wafv2:ListResourcesForWebACL`, which it does. The security list named nine actions —
  security groups, NACLs, Network Firewall, WAF, Shield — that belong to the *network*
  module's collectors, and omitted `guardduty:ListDetectors` and
  `config:DescribeComplianceByConfigRule`, which `aws_security.py` calls. The lists are
  now generated from the resolved boto3 call sites under each module and from botocore's
  own service models, so the IAM spelling is authoritative rather than guessed
  (`wafv2:ListWebACLs`, not `ListWebAcls`). The Azure list is pinned to
  `cna/modules/network/discovery/azure_permissions.py`, which already resolves Azure's
  RBAC facts at runtime: the built-in Reader role (`*/read`) plus the three optional
  gateway BGP POST actions. The security module declares no Azure permissions, because
  it has no Azure collector.

- **The module reachability guard no longer counts an import that conveys nothing
  (#235).** `tests/unit/test_unreferenced_module_guard.py` (CORE T-714) called
  `aws_cost` live because `aws_discovery` carried
  `from ...aws_cost import AWSNetworkCost  # noqa: F401` — an unused import of a schema
  class `aws_cost` does not define but re-exports from `cna.core.topology_schema`. The
  module was reached for no part of itself, and the collector inside it had no caller at
  all. An edge now has to survive two filters: the importing module must use the name it
  binds, and the edge is attributed to whichever module actually *defines* that name,
  following re-exports to their source — so a pass-through earns no reachability, which
  is the `__init__.py` re-export trap stated as a rule instead of a warning in the
  docstring. Both filters stay permissive where they cannot be sure: `import a.b.c`, a
  star-import, a re-export cycle and an unresolvable name all confer reachability as
  before, and a dropped edge never decides anything on its own — a module stays reached
  if anything else reaches it. No module in the tree changed status, and
  `ALLOWED_UNREACHABLE` is unchanged at six. The guard is still module-granular: a dead
  function inside a live module remains `test_discovery_is_read_only.py`'s business.

### Added

- **A guard that would have caught ARCH-02, and fails if discovery ever gains a mutating
  call again (#192).** `tests/unit/test_discovery_is_read_only.py` walks every `.py`
  under `cna/modules/` and *discovers* the call sites rather than listing them — a listed
  inventory is exactly what went stale here.

  Its primary check needs no knowledge of which variable holds which client: it builds,
  from botocore, every operation of every AWS service this repository uses whose name
  does **not** begin with a read verb, and fails on any attribute of that name, so a
  write cannot hide behind a receiver the resolver fails to type. The read allow-list is
  deliberate: a denylist of mutating verbs cannot be complete, and the gaps are not
  obscure — `securityhub:BatchUpdateFindings`, `guardduty:ArchiveFindings` and
  `organizations:CloseAccount` each start with a verb nobody thinks to add. 1019
  operation names are currently forbidden, with no false positive in the tree. The check
  sees through `get_paginator("...")`, `with_retry()(client.op)` and a literal
  `getattr(client, "create_vpc")`.

  A second check resolves each receiver back to its `.client("<service>")` string —
  through helper parameters, constructor arguments stored on `self`, and inline
  `session.client(...)` — and fails if a manifest drifts from the code in either
  direction. A third refuses to let that one be satisfied by making the code *less*
  analyzable: any attribute that is a known operation name but whose receiver could not
  be traced fails, naming the file and line, so an untraceable client cannot quietly
  shrink the derived list. A fourth vets the IAM prefix of every service in use, because
  the prefix is usually but not always the `boto3.client()` string (`elbv2` is
  `elasticloadbalancing`), and a wrong guess would put a non-existent action into a
  customer's role.

  For Azure, any `begin_*` call that is not one of the three gateway BGP lookups fails.
  That rule needs no receiver typing either, and it is aimed squarely at Azure's
  equivalent of the collector just removed: Network Watcher's `begin_check_connectivity`
  sends live probes and `begin_get_troubleshooting` writes results to a storage account,
  despite the `get`. The allow-list comes from `azure_permissions.py` rather than being
  restated, and a test asserts it is exactly the set of `begin_*` methods the code calls.

  Nine negative self-tests prove the guards can fail: fed the removed collector's write
  path, the guard names `ec2:CreateNetworkInsightsPath` and
  `ec2:DeleteNetworkInsightsPath`; fed ordinary Python (`list.append`, `dict.update`,
  `set.add`), it stays silent; the manifest comparison is exercised against a doctored
  set rather than asserted to differ. Checked end to end as well: with the collector
  restored from the parent commit, the guard names all four write call sites by file and
  line and the manifest check names the five undeclared actions.

  **What it does not prove**, stated in the module docstring so a green tick is not read
  as more than it is: nothing runs against a live AWS account or Azure tenant, so it says
  what the code calls, not what a role grants; it covers `cna/modules/` only, so
  `cna/delivery_portal` (CNA's own S3 bucket) and `cna/ai_engine` (Bedrock in CNA's own
  account) are out of scope and a collector placed outside the module layer escapes; it
  reads names, so a method fetched through a variable or called through
  `client.meta.client._make_api_call(...)` is invisible; boto3's resource API is not
  modelled, because its mutators are single words that collide with ordinary Python; and
  a service the repository never names cannot contribute its operations.

### Fixed

- **The web image stays live when the database is down (CORE #338).** Its Docker
  health check now accepts HTTP 503 from `/api/health`. The endpoint still returns
  503 to readiness probes; other 5xx responses and transport failures still fail
  the Docker check.

- **AWS discovery keeps skipped accounts in offline engagements (CORE #311).**
  `cna discover aws` prints each skipped account and its reason category. The
  latest account scan's list is saved in `discovery/aws-skipped-accounts.json`
  and restored when loading the local topology, even if all selected accounts
  were skipped. Portable batch records still contain only source checkpoints.

- **A batch record's schema versions are gated on semantic-version compatibility, not
  string identity (#246).** `_validate_manifest` in `cna/core/batch_record.py` compared
  both `schema_version` and `topology_schema_version` for exact equality. #245 moved
  `TOPOLOGY_SCHEMA_VERSION` from `1.3.0` to `1.4.0` by adding five `*_not_checked`
  counters to `ObservabilityData`, every one of them defaulting to `0` — a purely
  additive change that a `1.3.0` payload deserialises through perfectly. The data was
  compatible; only the gate said otherwise, so every record exported before the
  appliance took that image was refused at resume time, which is the worst moment to
  find out. Worse than the obstruction: an exact-match gate makes an additive bump as
  fatal as a breaking one, which quietly rewards *not* bumping the minor when fields are
  added, and a `1.3.0` record read by a `1.3.0` reader that disagree about which fields
  exist is a far nastier failure than a clear error. Both gates now parse each side as
  semver and compare on compatibility: a differing MAJOR is refused as a real
  incompatibility; a record MINOR at or below the appliance's is accepted, because the
  appliance knows every field such a record can carry and the fields added since take
  their declared defaults; a record MINOR above the appliance's is refused with a message
  naming the direction ("the record was exported by a newer appliance (1.5.0); this
  appliance reads up to 1.4.0 — upgrade the appliance"), because that record may carry
  fields this reader would silently drop; PATCH is never consulted. The accept-forward
  path logs at INFO so it is distinguishable in logs from the refusal. A version string
  that is not a strict `MAJOR.MINOR.PATCH` — empty, missing, two-part, prefixed,
  pre-release suffixed, non-numeric — **fails closed**: a version the appliance cannot
  reason about is not one it can declare compatible. `BATCH_RECORD_SCHEMA_VERSION`
  (`1.0.0`, unchanged) gets the same treatment on its own merits rather than by
  mirroring: it governs the *envelope* — zip layout, manifest key set, encryption
  framing — and `BatchManifest.from_dict` already reads every top-level manifest key
  through `.get` with a default, so an older envelope genuinely parses; leaving that
  outer gate exact would also have nullified the fix the first time a manifest key was
  added, by rejecting records the inner gate now accepts. An envelope change that cannot
  be read forward is a MAJOR bump, which this gate still refuses.
  `tests/unit/test_batch_record.py::TestSchemaCompatibility` pins every branch,
  including the #245 case itself: a `1.3.0` record whose `observability` block predates
  the counters imports against a `1.4.0` reader and the five counters read `0`.
  `batch_record` is core-internal; none of core ↔ appliance contract items 1–5 are
  touched, so no appliance notification is owed.

- **A denied diagnostic-settings read is reported as "not checked", not as a control
  that is absent (#238, CORE #238).** `_has_la_diagnostic` returned `bool`. #237 made
  three *pre-flight* failures loud — a missing SDK surface, a client without
  `send_request`, and an unusable ARM id each raise `RuntimeError` saying "NOT
  CHECKED" — but an **HTTP** failure got no such treatment: `response.raise_for_status()`
  raises `HttpResponseError`, which **is** an `AzureError`, so a 403 (the assessment
  identity cannot read diagnostic settings on that resource), a 429, or a transient
  5xx landed in the bottom handler and returned `False`. `_obs_tally_diagnostics` had
  already incremented `*_total`, so the resource was published as one *without*
  diagnostics — a control reported missing that was never looked at, and a
  subscription where every read was denied rendered as "0% coverage".

  The third outcome is threaded the whole way. `_has_la_diagnostic` is now
  `_check_la_diagnostic` and returns a `DiagnosticCheck` (`PRESENT` / `ABSENT` /
  `NOT_CHECKED`); the failure handlers answer `NOT_CHECKED` and log at warning rather
  than debug, because the counters carry how many were skipped and the log is the only
  record of *which*. `ObservabilityData` gains `gateways_not_checked`,
  `bastion_not_checked`, `firewalls_not_checked`, `appgw_not_checked` and
  `lb_not_checked` (topology schema 1.3.0 → **1.4.0**; the fields default to 0, but
  `batch_record` matches the version exactly, so existing records need re-exporting).
  The analysis engine computes coverage over `*_total - *_not_checked` and says in the
  finding's own `observed_state.fact` how many were not checked — worded "were NOT
  CHECKED", because `ObservedStateEnforcer` rejects "could not be checked" as hedge
  language. With every read denied the checked denominator is zero and no finding is
  emitted at all. `ch5_resilience.j2` grows a "Not checked" column, the header "Total"
  becomes "Checked", the Gap is counted against the checked column alone, and a note
  under the table says a failed read is not evidence that logging is missing; the web
  tier's `extractObservabilityPosture` does the same for the AI context block. The
  three pre-flight `RuntimeError` guards are deliberately *not* folded into the soft
  outcome: they mean the whole subscription's read is broken, not that one resource
  was denied.

- **One `ResourceManagementClient` per subscription, closed when the scan ends (#239,
  CORE #239).** `_has_la_diagnostic` constructed a client on every call, and its only
  caller loops once per resource across five resource groups per subscription — so the
  count of clients was the count of firewalls, bastion hosts, gateways, application
  gateways and load balancers in the whole engagement. Each holds an `azure.core`
  pipeline with an HTTP transport and its connection pool; none was closed, so the
  sockets were left to the garbage collector. ARM is rate-limited per identity, and
  this grew with exactly the estates where discovery is already slowest. Construction
  moves into `_arm_client_for`, a context manager owned by `_obs_collect_diagnostics`,
  which already has subscription scope; it closes the client on the success path and
  on the error path, and the `hasattr(client, "send_request")` guard moves with the
  construction it checks and stays loud. A subscription owning none of the five
  resource types builds no client at all. `_obs_collect_alert_counts` is context-managed
  too — it was always per subscription, so that is hygiene rather than urgency.

- **Two AWS discovery paths that were declared but could never run (#235).** Both are
  the shape #192 closed — a capability with no caller — and both were found while
  closing it.

  `AWSCostCollector` (BUILD-01 "C4", `cna/modules/network/discovery/aws_cost.py`) was
  constructed only in its own test, while `ce:GetCostAndUsage` stayed in
  `cna/modules/network/module.yaml` and the AWS appliance kept granting it behind
  `-IncludeCostCollection`. The collector was written, tested and documented; what was
  missing was the wiring, and `AWSTopology.network_costs` had been waiting for it with
  a comment saying cost is account-level. It now runs from
  `AWSDiscovery._discover_account` — once per account, not per region, because Cost
  Explorer is a global account-scoped service — behind
  `DiscoveryOptions.collect_cost`, default off, gated separately from
  `collect_surpass_depth` because it is the one depth collector needing an IAM action
  outside EC2/CloudWatch/Logs. The lookback windows
  (`DiscoveryOptions.cost_window_days`, `None` = the collector's own 30/60/90) and the
  Cost Explorer endpoint region (`cost_explorer_endpoint_region`, declared for the same
  partition reason as `region_lookup_endpoint`) are options, not literals at the call
  site. A Cost Explorer fault degrades with a warning and never loses the account.

  `ec2:SearchTransitGatewayRoutes` was granted for a call that could not fire.
  `_collect_surpass_depth` builds its route-table map from
  `TransitGateway.route_table_ids`, and `_collect_tgws` never populated it, so the map
  was always empty, `TransitGatewayRouteAnalyzer` was never constructed, and BUILD-01
  "C3" was silently absent rather than failing. `TGWAttachment.association_route_table_id`
  — declared at the same time and also never populated — is now read from the
  `Association` block `DescribeTransitGatewayAttachments` already returns, and
  `route_table_ids` is derived from it. No new permission: reading the association costs
  nothing the role does not already have, and the route tables reached this way are
  exactly the ones in use, where `DescribeTransitGatewayRouteTables` would have asked a
  customer to grant another action.

### Security

- **An AWS-hosted appliance no longer needs a stored long-lived AWS key to assess AWS (CORE #193).**
  AWS discovery required a scanner-user access key, stored AES-256-GCM encrypted in the
  appliance database and decrypted for every discovery start, while `cna/core/auth.py`
  claimed no long-lived key was ever used and held only unimplemented stubs. **Decision
  (product owner, option 2 of the issue):** on an AWS-hosted appliance the ECS task role
  assumes the client's scanner role itself, so no key is stored; the key stays only for an
  Azure-hosted appliance assessing AWS, and as an explicit fallback on AWS.

  A credential now carries an explicit `awsAuthMode` (`ACCESS_KEY` | `APPLIANCE_IDENTITY`;
  migration `20261221000019_aws_appliance_identity`, existing rows default to `ACCESS_KEY`
  and behave as before). `APPLIANCE_IDENTITY` stores no key and is accepted only when the
  server's own `CNA_APPLIANCE_CLOUD` is exactly `aws`: the server actions
  (`lib/aws-auth-mode.ts`) and the API (`cna/core/auth.py`, `/discovery/start` and
  `/discovery/test-connection-aws`) both enforce it, never the browser. A key sent with the
  keyless mode, or a missing key with `ACCESS_KEY`, is refused; nothing falls back from one
  identity to the other, and the API never accepts the CLI's ambient mode. Discovery assumes
  the management-account role from boto3's default chain (`RoleSessionName` `CNA-Discovery`,
  with the `ExternalId`), lists accounts with it, and assumes each member-account role
  directly from the task role (no role chaining). If that role may not call
  `organizations:ListAccounts`, discovery stops with an authorisation error instead of
  quietly assessing one account. The form defaults to appliance identity on an AWS
  appliance. `cna/core/auth.py` now holds these rules instead of the unused
  `AWSCredentials` / `AzureCredentials` / `KeyVaultCredentialProvider` stubs; the Azure
  service-principal secret is still stored the same way (unchanged, documented there). No
  runtime-contract variable was added. The removed stubs were the only readers of
  `CNA_AWS_ROLE_ARN`, `CNA_AWS_EXTERNAL_ID` and `AZURE_KEY_VAULT_URL`; they stay documented
  in `.env.example` (classified as injected-but-unread by the environment-inventory test)
  because dropping them would change what the appliances inject.

  An independent security review of the first cut returned changes required; all of the
  following are in this release:
  - **The external ID is generated by the appliance, not typed (F1).** AWS's guidance is
    that the external ID is "generated by the third party, not their customers", one per
    customer. Appliance identity now uses `cna-<engagement id>-<128-bit random hex>`,
    generated server-side once per credential ("Generate external ID"), stored in the new
    `awsApplianceExternalId` column (unique index, same unreleased migration), shown
    read-only, and never editable. The web tier and the API both refuse a user-supplied
    value in this mode; user-chosen external IDs remain for `ACCESS_KEY` only.
  - **A role that does not enforce the external ID, or sits in the appliance's own
    account, is refused (F2).** The connection test and every discovery run first try
    `AssumeRole` *without* the external ID (under the same `RoleSessionName` as the real
    assumption) and refuse
    if it succeeds; any other result than `AccessDenied` also refuses (fail closed). A
    management or member role whose account equals the task role's own account (from
    `sts:GetCallerIdentity`) is refused. An appliance-identity credential is saved only by
    "Test and save" after that test passes (`awsVerifiedAt`), and discovery refuses one
    that never passed.
  - **The AWS connection test is engagement-scoped and audited (F3).** It is authorised on
    `credential:manage` for that engagement (refusals recorded), writes a new
    `credential.test` audit event (mode, role ARN, outcome, error category; never the
    external ID or a key), and returns the appliance's own account id to admins only.
  - **Assumed-role sessions refresh (F4)**, so a discovery longer than the one-hour session
    re-assumes the role (with the external ID) instead of failing part-way.
  - **One strict validator in both tiers (F6/F7).** Partition `aws` | `aws-us-gov` |
    `aws-cn`, a 12-digit account, an IAM path and name without wildcards, and an external
    ID of 2-1224 characters from `[A-Za-z0-9_+=,.@:/-]`; in appliance-identity mode member
    ARNs keep the organisation role's partition and path. `CNA_APPLIANCE_CLOUD` matching (trim, then exact `aws`) is
    identical in both tiers. Both are pinned by one shared vector file,
    `tests/fixtures/aws_credential_vectors.json`, read by the Python and the vitest suites.
  - **Audit events store an error category, never AWS's error text (F8)**, and
    `DiscoveryOptions.credential_source` has no default, so every caller states it (F9).
  - **The form shows the complete trust policy document (F12)** with the generated
    external ID, and warns that recreating the task role breaks every client's trust.

  The re-verification of those fixes raised five smaller items, also in this release:
  - **A skipped account is reported, not dropped (R1).** An account discovery does not
    enter because its role could not be used (the appliance's own account, a denied role) is
    recorded as `AWSTopology.skipped_accounts` (account id and reason category, e.g.
    `own_account_refused`, `assume_role_denied`; never AWS's error text) and listed in the
    job's progress log. Topology schema **1.4.0 → 1.5.0** for that additive field; records
    exported at 1.4.0 still import (the field defaults to an empty list). **The AWS account
    hosting the appliance is never assessed in appliance-identity mode**; the form, the
    job log and the refusal message say so. If that account is in scope, add an
    access-key credential for it.
  - **A wildcard external-ID condition is refused (R2).** After the probe without an
    external ID, a second probe presents a fresh, well-formed but wrong `cna-…` external
    ID and must also get `AccessDenied`; a trust policy such as `StringLike` on
    `sts:ExternalId` `"*"` passes the first probe and fails this one.
  - **The stricter validator now applies to existing `ACCESS_KEY` credentials when
    discovery starts (R3).** A stored role ARN or external ID that does not meet the
    rules above is refused with 422, and the message now begins "Re-save this AWS
    credential on Cloud Credentials:" and says which field to fix; the web tier shows it
    on the start action and on the failed job.
  - **"Discover all" names the credentials it skipped (R4).** It returns and logs the
    labels of appliance-identity credentials that have not passed "Test and save", and
    the connections panel lists them.
  - **The trust probes are visible to the client (R5).** Before each `AssumeRole` the
    appliance makes in appliance-identity mode (the management-account role and each member-account role, once per
    discovery run or connection test, and again at each credential refresh in a long run) the client's CloudTrail shows **two expected `AccessDenied`
    `AssumeRole` events under the same session name as the real assumption
    (`CNA-TestConnection` or `CNA-Discovery`)**: one without an external ID and
    one with a wrong one. They are the check working, not an attack; the form says so.

  The PR review of that cut raised the following, also in this release:
  - **The wrong-external-ID probe looks like a real one.** It keeps the credential's
    `cna-<engagement id>-` prefix with a fresh random part (never equal to the real ID),
    so a trust policy with `StringLike` `cna-<engagement id>-*` (or any shorter prefix)
    is refused, not only `"*"`.
  - **The probes use the real request's session name and duration**, so a trust policy
    that restricts `sts:RoleSessionName` is not mistaken for external-ID enforcement.
  - **The trust policy is re-checked before every credential refresh** during a long
    discovery, so loosening it mid-run stops the run instead of being used. After the
    independent security review:
    - Refresh happens only in the last 10 minutes before the credentials expire. Botocore's
      earlier advisory window (15 to 10 minutes) is disabled for these sessions: in that
      window botocore logs and swallows a refresh error and retries on every SDK call, so a
      refusal re-ran both probes on every call for up to about 5 minutes.
    - A refusal is sticky. The probes run once; every later refresh of that session
      re-raises the same refusal without calling STS again.
    - A refusal raised inside the metrics, flow-log, Transit Gateway route, Network
      Firewall, WAF or cost collectors is no longer swallowed by their degrade-on-error
      handling; it fails the discovery job instead of completing it with gaps.
  - **The external-ID condition must be exact.** The form and the refusal's remediation say
    the trust condition must be `StringEquals` on `sts:ExternalId` with exactly the one
    generated external ID: no `StringLike`, no wildcard, no list of values. The probes are
    a heuristic: they cannot detect every partial wildcard (such as `cna-*-0*`) or a
    multi-value list.
  - **The appliance-identity cloud gate is a direct comparison in the web tier.**
    `applianceCloudIsAws` and `serverApplianceCloud` compare `CNA_APPLIANCE_CLOUD`, trimmed,
    with `aws` case-sensitively instead of going through the general AI-engine normaliser,
    and the Connections page uses the same rule to decide whether the form offers appliance
    identity. `AWS` and `Aws` were already refused; this keeps it so if that normaliser
    changes. The help dialog now says to copy the generated, read-only external ID into the
    trust policy's `StringEquals` condition, not to enter one.
  - **Saving a credential cannot change its mode in a race.** Saving an access key no longer
    checks the mode and then upserts. It updates only an existing AWS access-key row, in one
    conditional statement, or else inserts. An insert that loses to a concurrent save of the
    same label hits the label's unique index and is refused as a conflict, so a row that
    became appliance identity meanwhile is never given a key. In the other direction,
    generating an external ID only ever inserts: if an access-key row took the label
    meanwhile, it is refused as a conflict and the key row is left as it is. If a concurrent
    generation took the label, the action returns that generation's ID. Test and save writes
    only to the row it tested, still appliance identity with the same external ID; if that
    row changed during the probe, nothing is saved.
  - **IAM role paths follow IAM's rule** (printable ASCII, `/`-delimited, at most 512
    characters; `*` and `?` still refused) in both tiers, pinned by new shared vectors.
  - **Access-key and CLI configurations keep their member-role behaviour.** With a pathed
    management role ARN, discovery still assumes the member role at the root path first
    and falls back to the management role's path only if that is denied; appliance
    identity uses the management role's path. The discovery job's progress log names the
    member role ARN actually assumed in each account.
  - **A refusal keeps its category and remediation** in the discovery job's error and
    progress log, including a management role that may not call
    `organizations:ListAccounts` (new category `list_accounts_denied`); other errors are
    still sanitised.
  - **The form locks the connection label while it generates the external ID** and drops
    a response for a label that changed since; **"Discover all" / "Re-sync all" count only
    connections discovery would run**, so an unverified draft no longer blocks them.
  - Deferred: persisting `skipped_accounts` for CLI and offline runs (today they are in
    the job log and the in-memory topology only).

  **What the AWS appliance must do:**
  1. Grant the API container's ECS task role `sts:AssumeRole` on the client scanner role
     ARNs only, and always deny it on the appliance's own account. A policy of this shape
     (placeholders in angle brackets; take the real values from the appliance's own
     deployment, never from this file):

     ```json
     {
       "Version": "2012-10-17",
       "Statement": [
         {
           "Sid": "AssumeClientScannerRoles",
           "Effect": "Allow",
           "Action": "sts:AssumeRole",
           "Resource": "arn:<partition>:iam::*:role/<scanner role path and name>"
         },
         {
           "Sid": "NeverAssumeIntoOwnAccount",
           "Effect": "Deny",
           "Action": "sts:AssumeRole",
           "Resource": "*",
           "Condition": { "StringEquals": { "aws:ResourceAccount": "${aws:PrincipalAccount}" } }
         },
         {
           "Sid": "NeverAssumeIntoOwnOrganization",
           "Effect": "Deny",
           "Action": "sts:AssumeRole",
           "Resource": "*",
           "Condition": { "StringEquals": { "aws:ResourceOrgID": "<appliance organization id>" } }
         }
       ]
     }
     ```

     The first two statements always apply. **The third statement
     (`NeverAssumeIntoOwnOrganization`) is conditional.** Add it only when the appliance
     runs in an AWS Organization that is *not* the assessed client's, for example an
     appliance hosted in a vendor account. **Leave it out when the appliance is deployed
     inside the client's own organisation** (the usual customer-hosted case): there it
     would deny every client account, and discovery would assess nothing. Also leave it out
     when the appliance account is not in an AWS Organization at all. In the
     customer-hosted case the own-account statement still keeps the appliance out of its
     hosting account, which is never assessed in this mode.
  2. Do not delete and recreate the task role: a client trust policy names the role's
     unique principal, so a recreated role (even with the same name) is no longer trusted
     and every client must re-save its trust policy.
  3. Have the client create or update the scanner role (management account and every
     member account) with the task role ARN as the trusted principal and the
     `sts:ExternalId` condition set to the value the appliance generated for that
     credential — the form shows the complete document. The role script's
     `-ScannerPrincipalArn` already accepts a role ARN. Add `organizations:ListAccounts` to
     the management-account role, which the scanner user held before.
  4. Treat the setup script's scanner-user key as optional: it is needed only by an
     Azure-hosted appliance assessing AWS, or to use the access-key fallback (including,
     on an AWS appliance, assessing the appliance's own hosting account).
  5. Tell the client to expect two `AccessDenied` `AssumeRole` events (same session name as
     the successful one) before each successful assumption and each hourly refresh (R5),
     so their monitoring does
     not treat them as an incident.

  **Operator note (R3):** after upgrading, an existing AWS access-key credential whose
  role ARN or external ID does not meet the stricter rules is refused when discovery
  starts. Re-save it on Cloud Credentials with a valid value; the error says which.

  Per `CLAUDE.md` both appliance repositories and the board must be notified of this
  change in what the AWS appliance provisions; the product owner is handling that
  notification (review item F5).

- **Bring-your-own AI: pinned provider endpoints, request budgets, throttling and a data-egress acknowledgement (CORE #179).**
  Fixes from the BYO AI key path and provider egress review.
  - **F-07, pinned endpoints.** Every Anthropic and OpenAI client in both tiers (the save-time key probe and completions in `apps/cna-web/lib/ai-provider-clients.ts`, and chat in `cna/ai_engine/chat_agent.py`) now passes a declared base URL (`https://api.anthropic.com`, `https://api.openai.com/v1`). Before this, an `ANTHROPIC_BASE_URL` or `OPENAI_BASE_URL` variable in a container could send an admin-entered key to another host. Tests in each tier set those variables to a hostile host and assert that the constants win.
  - **F-08, request budgets.** The key probe now has a 10 s timeout and no retries. Web completions have a 300 s timeout and one retry, where the SDK default was 10 minutes and two retries. All of these are declared constants. The Python chat path already had a deadline-bounded timeout and `max_retries=0`, and tests now assert both.
  - **F-05, per-user rate limits.** The existing `checkRateLimit` helper now runs on:
    - the copilot chat route, at 20 per minute, returning 429 before `cna-api` is called;
    - both analysis actions, at the default 5 per minute;
    - both compliance-check actions and the interactive assessment, at the default 5 per minute;
    - the BYO key save, at 5 per 15 minutes, checked before the provider probe.
  - **F-01, data-egress acknowledgement.** Admins now record an acknowledgement on the AI Engine page through a server-enforced, audited action that sets or clears it. It is stored in the AppSetting `ai.byo.dataEgressAck` as actor id, email, timestamp and the sorted provider set it covers, with the audit actions `ai.byo-egress-ack.set` and `ai.byo-egress-ack.clear`. No migration is needed. Until the acknowledgement exists, BYO engines are refused in the web tier (`generateAiCompletion`) and in `cna-api` chat (`_load_byo_credentials`), before any key is decrypted, with a message that tells the admin what to do. The byo-api copy now states plainly what is sent (tenant and subscription ids, network ranges, public IPs, firewall rules, findings, document excerpts) and to whom. saas mode never reads the acknowledgement.
    - The acknowledgement is bound to the provider set. Both tiers refuse it unless its providers equal the configured `CNA_BYO_AI_PROVIDERS` once sorted, so adding a provider needs a fresh acknowledgement. Saving or clearing a key also withdraws it, and that withdrawal is audited as `ai.byo-egress-ack.clear` with reason `key-change`.
    - Analysis checks that the engine is ready before it writes anything: for BYO, the acknowledgement and a stored key. `runAllAnalysis` replaces AI findings and updates the engagement in one transaction, and only once at least one focus succeeds. If the engine is not ready or every focus fails, findings and engagement status stay as they were.
    - The interactive assessment and AI deliverable generation run the same check before deleting or creating any deliverable row. A run without the acknowledgement no longer replaces the published interactive assessment with an all-placeholder report. Encyclopedia editions, which make no AI call, are unaffected.
  - **F-06, revocation guidance.** The Replace and Clear UI now tells the admin that the old key must be revoked in the provider's console.
  - **F-09, key hints.** The last-four key hint is shown to admins only. Callers must opt in with `includeKeyHints: true`; hints are redacted by default.
  - **F-11, prompt injection.**
    - Customer-controlled prompt content is wrapped in delimited `<untrusted_customer_data_<nonce>>` blocks, and the model is told to treat them as data. The nonce is random per request in both tiers, so data cannot forge its own closing tag. Content is NFKC-normalised and stripped of Unicode format characters, then tag look-alikes are defanged.
    - This covers the analysis topology summary, existing findings and uploaded documents; the deliverable prompts; the report section and synthesis prompts (snapshot, engagement data, Microsoft Learn reference, section verdicts); and the chat findings, stats summary and topology rationale.
    - Copilot answers render links only for same-origin paths and allowlisted documentation hosts, and never load images.
  - **F-12 and F-13, logging and errors.**
    - Analysis, compliance-check, interactive-assessment, deliverable and report-orchestrator failures log only the error class and HTTP status.
    - Non-admins get a generic message when analysis cannot run because of the engine configuration.
    - `sanitize_downstream_error` masks anything shaped like an Anthropic or OpenAI key in the logged traceback and context.
    - `cna-api` chat configuration refusals log only the exception class.
    - Non-admins get a generic message for an engine configuration error. Admins still see the detail.
  - **Review follow-ups (PR #305).**
    - The acknowledgement now also records a credential version: a SHA-256 over the sorted `provider:<encrypted key blob>` lines. Both tiers recompute it on every read and refuse a mismatch, so an acknowledgement written while a key save was in flight never validates against the new key. The web tier reads the acknowledgement and the key blob in one query and decrypts exactly that blob. Acknowledgements written before this change carry no version, so an admin must acknowledge again once after deploy. Each tier builds the hash input in one canonical-string function (`byoCredentialVersionInput` and `_byo_credential_version_input`). Both test suites pin the same canonical strings, which fix the sort order, de-duplication, trimming and the empty value for a missing key, and check each version against the language's standard SHA-256 of that string.
    - The admin form submits the provider set and credential version it displayed. The server refuses the acknowledgement, and writes no audit row, if the configuration changed after the page loaded. The form's feedback follows the button pressed last, so a failed clear is no longer hidden by an earlier successful set.
    - `runAllAnalysis` deletes only the AI findings that existed before the provider calls, so findings written by a concurrent run survive. When some focuses fail and none return findings, the existing AI findings are kept and the analyst is told so.
    - Both compliance-check actions run the engine readiness check, so an unacknowledged BYO engine reports the refusal rather than a provider connectivity failure.
    - The report orchestrator fails the job when the engine refuses, rather than retrying and completing with placeholder sections. A stored BYO key that no longer decrypts is now such a refusal (`Stored <provider> API key cannot be decrypted…`, with no key material), where before the decrypt error was retried into placeholders. Keeping the published interactive assessment until its replacement completes is tracked in CORE #310.
    - Non-admins see "Configured" for a stored BYO key rather than "Not configured".
    - The admin page builds key presence, hints, the recorded acknowledgement and the acknowledgement binding from one read, so the hint an admin reviews and the credential version they acknowledge describe the same keys. The set-acknowledgement audit row records the credential version as `ackBinding`; it is a SHA-256 of random-IV ciphertext, so it is safe to log, and the name keeps it clear of the audit secret-key filter.
    - `getDecryptedByoApiKey` is removed; completions decrypt only the blob read together with the acknowledgement.
    - The key masking in `sanitize_downstream_error` masks a key-length `sk-…` or `sk-ant-…` run (32+ characters) whatever precedes it, including word characters, escaped `\n`/`\t` in repr text and URL-encoded separators. Shorter runs are masked only after a non-word character, so identifiers such as `disk-encryption-set-prod-01` or `task-ant-…` stay readable. Deliberately, a run of 32+ characters after `sk-` is masked even inside a long resource name (for example `disk-replication-target-westeurope-production-cluster-0001` logs as `disk-***REDACTED***`): the scrubber errs on the side of masking.
    - Microsoft Learn enrichment in report generation (`fetchMsLearnContext`) sends only the fixed keyword query mapped to each known finding category. A category without a mapped query may be customer-derived text, so it is dropped instead of being interpolated into the search URL. The BYO egress notice on the AI Engine page now names Microsoft Learn as a recipient of those category keywords only; the acknowledgement itself is unchanged.
    - A key save racing an acknowledgement is covered by the credential version. A test replays the interleaving: the save's delete finds no acknowledgement, the acknowledgement is inserted with the old version, then the new key commits. Every read then refuses that acknowledgement.
    - `safeErrorFields` logs the constructor name for an `Error` subclass that does not assign `name`, such as `AiEngineUnavailableError`, and keeps an explicitly assigned name.
    - The data-egress acknowledgement form hides a "recorded" success once a key change withdraws the acknowledgement, and a "withdrawn" success once the page shows an acknowledgement again. Errors from the last action always show.
    - An engine refusal raised mid-completion, such as an unreadable stored key, now follows the preflight's admin-only disclosure rule in the compliance checks (single and all, including settled rejections), deliverable generation and analysis. A deliverable that fails for any other reason reports that the error class and status were logged, not "check the server logs".
    - `AiEngineConfigurationError` (an invalid `CNA_BYO_AI_PROVIDERS` or an incompatible default engine) follows the same admin-only rule as `AiEngineUnavailableError` in the AI generation preflight and in analysis.
    - The chat route fails closed for non-admins. Every 503 is replaced by "contact an administrator" unless it carries `Retry-After`, as the busy database pool does; that 503 keeps its retry detail and header. A 503 the chat API marks with `X-CNA-Refusal: engine-configuration` is always replaced, so an older API or a proxy that strips the marker cannot expose configuration detail. The chat API's "DATABASE_URL not configured" 503 now carries the marker too.
    - A provider refusal now fails the completion instead of returning empty text: Anthropic `stop_reason: "refusal"`, OpenAI and Azure OpenAI `refusal` or `finish_reason: "content_filter"`, and Bedrock `content_filtered` / `guardrail_intervened`. Before, a refused focus parsed as "no findings", so a run in which every focus was refused counted as a success and "Run all analyses" deleted the existing AI findings. Refused focuses now count as failures, so the existing guard keeps the findings, and the compliance checks report a failure rather than a run with zero findings. The error names the provider and the stop reason only.
    - A blank completion now fails too. A missing choice, null content, or text that is empty after trimming raises `AiEmptyCompletionError` in `generateAiCompletion`, for every provider. It extends `AiProviderRefusalError`, so callers handle it the same way, and its message names only the provider. A run where every analysis focus or compliance check comes back empty now counts as failed and keeps the existing AI findings, and a deliverable is no longer saved from an empty answer.
    - A malformed findings response now fails as well. `analyzeEngagement` validates the JSON before using it: invalid JSON, a value that is not an object, or a missing or non-array `findings` raises `AiMalformedCompletionError`, a fixed-message subclass of `AiProviderRefusalError` that never quotes the response. Previously `{}` counted as "no findings", so a run where every focus returned it deleted the existing AI findings. Compliance checks share the same parser. `{"findings": []}` is still a valid empty answer. A single surrounding Markdown code fence (` ```json ` or a bare ` ``` `) is removed before parsing. Any unusable item (wrong severity, or a missing, blank or non-string title, category or description) rejects the whole response, so a partly malformed answer is a failed focus rather than a partial success that a replace-style run would act on. The recommendation is optional, matching the nullable `Finding.recommendation` column: a missing or blank one is stored as null and the item is kept.
    - An engine refusal in any parallel call now stops the run. If one analysis focus or compliance check is refused (for example, the acknowledgement was withdrawn while the calls ran), `runAllAnalysis` and `runAllComplianceChecks` return the admin-only refusal message and write nothing, even when other calls succeeded. Previously a mixed run replaced every AI finding with the partial set and reported success. A partial analysis run that fails for any other reason also keeps the existing AI findings when there are any, because the findings are not tagged by focus and replacing them would delete the failed foci's findings. Its message and log line name the failed foci by their fixed labels (`FOCUS_LABELS`), never the error text. With no prior AI findings, the partial set is still written. Compliance checks only add findings, so a non-refusal partial failure still adds the findings that succeeded.
    - The credential re-encryption job keeps a valid BYO data-egress acknowledgement valid. When it rewrites an `ai.byo.<provider>.apiKey` row, it rebinds the acknowledgement to the rewritten ciphertext in the same transaction. The key itself is unchanged, so the consent still means the same thing. An acknowledgement that was already stale stays stale. If the acknowledgement changes during the rewrite, the rewrite rolls back and counts as a conflict for the next run. The `.env.example` rotation runbook says so.
    - The "stored key cannot be decrypted" refusal tells admins to check `CREDENTIAL_ENCRYPTION_KEY` and `CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS` first, set the same on web and api, before saving the provider key again.
    - The data-egress notice on the AI Engine page and the acknowledgement-required message, on web and api, list the customer organisation and engagement names, which the deliverable and report prompts carry.
    - A change to `CNA_BYO_AI_PROVIDERS` now withdraws the acknowledgement for good. Before, an acknowledgement for a different provider set was only ignored, so going from Anthropic to Anthropic+OpenAI and back made the original acknowledgement valid again. Now the first tier that sees an acknowledgement recorded for another provider set deletes it. That happens on every read in web and api, and at web and api startup, where leaving byo-api counts as an empty set. The delete is guarded by the value and `updatedAt` that were read, so an acknowledgement recorded in between is never removed. Both tiers pin the same provider-change vectors. A provider-list or mode change during a rolling deploy can withdraw the acknowledgement from either side; that only ever fails closed. The AI Engine page, `.env.example` and README say a reverted list does not restore it.
    - An automatic withdrawal is now audited. When the web tier's guarded delete removes the acknowledgement, it writes an `ai.byo-egress-ack.clear` audit row with a system actor (`actorRole: "system"`, no actor id). The row records the reason (`provider-change`, or `byo-disabled` when byo-api is off) and the old and new provider lists. The api tier has no audit-trail writer, so it logs the withdrawal with its cause. The web startup check is bounded by `BYO_ACK_STARTUP_TIMEOUT_MS` (5 s) and never throws, so an unreachable database cannot delay boot. The README and `.env.example` now say `CNA_AI_MODE` and `CNA_BYO_AI_PROVIDERS` must be identical on web and api, because a mismatch makes each service withdraw the acknowledgement again on every startup and read.
    - The automatic withdrawal can no longer hang or be skipped by a race. In both tiers the guarded delete runs in one transaction under local `lock_timeout` and `statement_timeout` of 5 s (`BYO_ACK_LOCK_TIMEOUT_MS`, `BYO_ACK_STATEMENT_TIMEOUT_MS`), so a held row lock fails the withdrawal (the ack is still refused) instead of blocking a request. The api startup check now runs off the event loop under a 10 s overall bound (`BYO_ACK_STARTUP_TIMEOUT_SECONDS`), so api startup always proceeds. A guarded delete that matched nothing, for example because the re-encrypt job rebound the ack in between, now re-reads the ack and retries while it still names another provider set, up to `BYO_ACK_WITHDRAW_ATTEMPTS` (3) attempts.
    - Recording the data-egress acknowledgement is now a compare-and-set against the acknowledgement row that the confirmation's snapshot read. With no row it only creates one, and a concurrent insert (P2002) is a conflict. With a row it only updates that exact value and `updatedAt`, and zero rows updated is a conflict. A withdrawal, another acknowledgement or a re-encrypt rebind that lands after the snapshot therefore returns "changed since this page loaded, review and acknowledge again" and writes no audit success row. Before, the upsert could recreate an acknowledgement an admin had just withdrawn.
    - The copilot chat route's missing-backend 503 (`CNA_API_INTERNAL_URL` unset) follows the admin-only disclosure rule. Non-admins get the generic "contact an administrator" message, and admins keep the detail.
    - Tests: the missing-key preflight test keeps the provider configured and asserts the provider-specific refusal. The executive-summary refusal test lets every section complete and refuses only the synthesis. The re-encryption tests cover two keys rewritten in one run, an acknowledgement that does not cover the rewritten provider, an unparsable acknowledgement, and a dry run that opens no transaction.

  **Owner and appliance work that remains:**
  - the F-01 customer data-handling sign-off;
  - the F-02 AWS egress control;
  - the F-03 separation of the BYO key from the shared credential encryption key, together with the keyring and AAD binding (F-04/F-10), which belong to CORE #165;
  - the R-021 deploy flag in the appliances;
  - purging stored `ai.byo.*` settings (keys, hints, acknowledgement) when the mode is switched away from byo-api, as an audited admin action. Today the stored keys stay encrypted at rest and are unused outside byo-api;
  - the analyst-entered client organisation and engagement name, which still appear outside the untrusted blocks in some system prompts.

  Not verified: no live provider call was made.
- **CI secret scanning now reads git history and the two key shapes this platform actually handles (#230).** `pre-commit run detect-secrets --all-files` scans the **working tree only**, so a credential committed and deleted again was caught by nothing; the gitleaks job that nominally covered that gap was removed in #161 for reporting "0 commits scanned", "no leaks found" and exit 0 over a repository it had never read. `scripts/ci/scan_git_history_secrets.py` replaces it with no container, no bind mount and no uid: it materialises every file version reachable from `HEAD` and runs `detect_secrets.scan_file` over it, so history gets exactly the semantics the working-tree gate has. It cannot report a clean result it has not earned — it compares what it read against `git rev-list`, and it plants a fabricated key in its own temp tree and fails if it cannot find it, which is the one thing the gitleaks job got wrong. It takes its plugin set from `.secrets.baseline` and its path scope from the `.pre-commit-config.yaml` `exclude:` regex, so the two gates cannot drift apart. The new `detect-secrets-history` job in `300-test-codebase` runs it with `fetch-depth: 0` and gates; nothing about it is `continue-on-error`.

  On formats, `.secrets.baseline` now arms `Base64HighEntropyString`, the `OpenAIDetector` that detect-secrets 1.5.0 already ships, and a custom `AnthropicKeyDetector` for `sk-ant-api03-` and `sk-ant-admin01-` (1.5.0 has no Anthropic rule; the two patterns are gitleaks', transcribed with their source). Per `CLAUDE.md` the admin-entered Anthropic and OpenAI keys are the only secrets this platform takes through its own UI, and an `sk-ant-…` string is not hex, so until now detection rested on `KeywordDetector` happening to see a keyword on the same line. Arming `Base64HighEntropyString` fired on 757 npm Subresource-Integrity hashes in `apps/cna-web/package-lock.json`; rather than exclude the file the baseline carries a line filter for its `"integrity": "sha…"` rows only, so the file stays in scope. The audited working-tree findings are unchanged at 19 — nothing was added to silence anything.

  The history scan's 76 findings are recorded in `.secrets.history-baseline.json`, which holds a SHA-1 hash and a blob id per row and never a value. Every row was traced to its blob and read before it was accepted, and the file carries that classification in an `audit` block so the next reader does not repeat the work: expression and shell *references* (`${NEXTAUTH_SECRET}`, `secrets: inherit`), Key Vault secret *names*, example-file placeholders, synthetic test fixtures, pinned Action commit SHAs mistaken for entropy, and plain false positives. **No live credential is allowlisted.**

  An adversarial review of the first cut found three things worth recording. The `should_exclude_line` filter for the npm integrity rows has no filename scoping in detect-secrets, so it is anchored to a complete lockfile row rather than left as a substring that would have dropped any source line containing it. The allowlist is excluded **twice** — in the hook's `exclude:` and in `.secrets.baseline`'s own `should_exclude_file` — because the hook's `exclude:` only filters the file list pre-commit builds, and a bare `detect-secrets scan --baseline .secrets.baseline` reported 158 findings against it. And the scanner's coverage assertion now checks what its own docstring promised: a count short of the file versions it selected fails, not only a count of zero. The canary plants one line per armed plugin class rather than one in total, so `Base64HighEntropyString` failing to arm can no longer hide behind the Anthropic plugin loading.
- **A CLIENT now sees the engagement and its published deliverables only (#196).**
  Decision 2 on #196 was ratified but never implemented. `engagement:readInternal` exists
  to separate work in progress from published output and CLIENT does not hold it, but the
  engagement overview and the dashboard list are gated at `engagement:read` — which CLIENT
  does hold — and neither filtered its content. Verified against `origin/main` @ `4cb78dba`
  by reading the server-component data flow: a CLIENT saw per-severity finding counts and
  bars for CRITICAL/HIGH/MEDIUM/LOW/INFORMATIONAL, the `N from discovery` / `N from AI
  analysis` split, a "Total findings" stat card, the document count, the last discovery
  date, every unpublished deliverable title wearing a **"Draft" pill**, and a findings and
  documents count on every dashboard card. The issue also reported staff email addresses on
  the page; that one is **wrong** — `members` was fetched and never rendered. New
  `apps/cna-web/lib/engagement-overview-view.ts` is a pure module (no Prisma, no React, no
  session) that decides what a role may see. Withheld data is **absent from the view model,
  not flagged**: `findings` is `null`, deliverables are filtered to `publishedAt !== null`,
  stat cards and quick links are filtered out. The pages render only from the view model, so
  a withheld value cannot reach a serialised client prop — the property a render test cannot
  establish, which is why `lib/engagement-overview-view.test.ts` drives the builders directly
  across all four roles plus a null role. Each card, link and sidebar item **declares the
  `Capability` the page behind it is gated on** and the module resolves it through `roleCan`,
  so a link cannot drift away from its page's gate; the sidebar's nav capability is typed as
  an `Extract<>` of exactly the two capabilities in use, making a third a compile error.
  Unreachable sidebar items and quick links are hidden rather than answering 404, and the
  Delete and New-engagement controls are no longer offered to roles that are refused on
  click. **No server-side check was relaxed**: every page keeps its `requireEngagement`
  gate, `deleteEngagement` and `createEngagement` keep theirs, and `/engagements/new`
  *gained* a page-level gate on top of the action's. The overview's
  `members: { include: { user: true } }` is gone: nothing read it, but it selected every
  `User` column including `passwordHash` (the break-glass local admin PBKDF2 hash) and
  `isLocalAdmin`, loading credential material into server memory on every request to a page
  a CLIENT may open. Findings, documents and discovery rows are no longer read at all for a
  viewer without `engagement:readInternal`, and unpublished deliverables are excluded in SQL
  for them. A second suite, `lib/engagement-overview-query.guard.test.ts`, drives the real
  overview page with Prisma and the gate mocked and asserts on the *query arguments*, because
  the builder tests cannot see the SQL layer and the two can drift apart silently: it pins
  that a CLIENT causes exactly one engagement query, that its `deliverables.where` is
  `{ publishedAt: { not: null } }`, that findings, documents and the discovery job are not
  queried at all, and — bluntly, for every role — that no Prisma argument the page builds
  mentions `user`, `members` or anything `password`-shaped, so the removed `include` cannot
  come back unnoticed. The dashboard query is an explicit `select` rather than an `include`
  for the same reason. **No contract item changes and no appliance action is required.**

- **The command-line credential guard now covers this repository's own tooling, and the
  signature-pruning pipeline is pinned fail-closed (#225).** Core #225 asked whether the
  core wanted the AWS appliance's `scripts/ci/test_no_secrets_on_command_lines.py`. It
  already has a stronger one: `tests/unit/test_no_secrets_on_command_lines.py` landed four
  commits earlier in #226 (CORE #220) and enforces five shapes to the AWS copy's two,
  with taint tracking and all three option spellings. Porting the AWS file would have added
  a second, weaker, overlapping guard, so the gaps were closed in the guard that exists
  instead. Two were real. **`cosign` and `uv` were not on `SHORT_FLAG_COMMANDS`**, so the
  short-flag spellings of their credential options were invisible: cosign's own documented
  example is `cosign login reg.example.com -u AzureDiamond -p hunter2`
  (<https://github.com/sigstore/cosign/blob/main/doc/cosign_login.md>, read 2026-12-12) and
  `uv publish` takes `-u, --username` / `-p, --password` / `-t, --token`
  (`uv publish --help`, uv 0.12.0). Both are live tooling here — `200-build-images.yml`
  signs every published digest with cosign and every Python image installs with uv — so
  this was an uncovered shape, not a hypothetical one. `-t` is **scoped to `uv`** rather
  than added globally, because it is `--tag` on `docker build` (the exact line
  `300-test-codebase.yml` runs) and `--timeout` on cosign; an unscoped `-t` is the kind of
  wolf-crying that gets a guard exempted into meaninglessness. The Azure original's
  fail-open (Azure #90 — the safe-value exemption tested against the rest of the command,
  so one reference anywhere later excused every plaintext credential flag before it) does
  not exist here, because `_flag_values` pairs each flag with its own next word; that is now
  **asserted rather than assumed**, with three shapes that a return to a whole-remainder
  search would fail.

  An adversarial review of the #220 guard then found six fail-opens in it, all confirmed
  by running the shape through the rule before it was fixed, and all now closed with a
  named fixture. **Every `${{ … }}` expression except `secrets.*` was invisible to all
  four value rules** — `VARIABLE_REF_RE`'s `${NAME}` alternative needs a letter after
  `${`, and `${{` gives it a brace — so `gh auth login --token`
  `"${{ steps.app-token.outputs.token }}"` was a green build, and that is the GitHub App
  installation token #220 itself took off argv (`200-build-images.yml` binds it as
  `GH_TOKEN: ${{ steps.app-token.outputs.token }}`); the expression's path is now read and
  judged by name, so `github.token` falls out for free. **Bundled short options defeated
  both the header and the credential-flag rules**: `curl -sH "Authorization: Bearer
  $TOKEN"` and `curl -su "user:$TOKEN"` are working invocations, and `370`'s house style
  is `curl -s … -H @-`, so collapsing `-s -H` to `-sH` is a one-character tidy-up that
  reverted the whole fix. **Four credential flags on tools this repository runs were
  missing**: curl's `--oauth2-bearer` (its own one-flag replacement for an Authorization
  header), `cosign sign --identity-token`, `--registry-token` and `--proxy-user`.
  **`git -c http.extraHeader="Authorization: …"`** — git's own mechanism, and the form
  `actions/checkout` uses — never goes near `-H`, so the header rule now scans every word
  rather than only `-H`/`--header` values, excluding here-strings by name because
  `<<<"Authorization: …"` is the mandated safe form. **npm's config-as-argv spelling**
  (`npm publish "--//registry.npmjs.org/:_authToken=$NPM_TOKEN"`) carries its credential
  inside the word, and is matched only in the `--` argv form so that the same `key=value`
  written into an `.npmrc` heredoc is not a finding. **A command reached by path**
  (`/usr/local/bin/uv publish -t …`) no longer turns the short-flag gate off. Two limits
  are recorded rather than fixed: a command held in a shell variable (`"$UV" publish`) is
  still not gated, and the gate is body-wide rather than command-position, which errs
  strict. No `run:` body changed: the repository was already clean under the widened
  vocabulary, and still is.

  The second half is unrelated to #225's question and was found while checking it.
  `370-registry-cleanup.yml`'s `orphan_candidates()` fails closed — it `return 1`s rather
  than emit a short list when the tag listing is unusable, because a short list makes live
  images look orphaned and the pass would delete their cosign signatures, which cannot be
  regenerated without re-running the build and which breaks every appliance's pre-deploy
  verification (contract item 5). Both call sites invoke it on the **left-hand side of a
  pipe** (`orphan_candidates "$SNAPSHOT_A" | sort -u > "$CANDIDATES_A"`), and a pipeline's
  exit status is its last command's. `sort` succeeds on empty input, so the only thing
  converting that `return 1` into a failed step is `set -euo pipefail` at the top of the
  same step — and **nothing asserted it was there**. Dropped, the error is swallowed: the
  job goes green and a broken listing is reported as a clean prune. `tests/unit/`
  `test_registry_cleanup_orphans.py` now **discovers** the fail-closed returns and the piped
  call sites (no line numbers, which go stale) and asserts `-e` and `-o pipefail` are in
  effect before the first one. The same review found that the first version read `set`
  lines as a union and so could not see an option being **disabled** — a later
  `set +o pipefail`, the natural thing to write around a command that may legitimately
  return non-zero inside a pipeline, left the guard green with the defect present; options
  are now tracked as state, and `set +e` and a re-enabling `set -o pipefail` are pinned
  too. Stated exactly: this pins the shell options and the call shape, it does not execute
  the pipeline; the behavioural tests beside it still need `jq` and skip on a Windows
  checkout, where a skip is not a pass. The guard also finds only call sites that begin a
  line, so a third call written as `X=$(orphan_candidates … | sort -u)` would go unchecked
  — the existing "exactly two piped call sites" assertion catches a change to either
  current site, not an addition. Both additions are
  mutation-tested — stripping `pipefail`, stripping `-e`, removing the `set` line, turning
  the `return 1` into `return 0`, dropping `cosign`/`uv` from the vocabulary, dropping the
  scoped `-t`, and re-introducing the Azure whole-remainder search each make a named test
  fail. **No appliance action is required and no contract item changes**; #225 was
  record-only and stays that way.

- **`cna-web` can no longer log an inbound request header that was not allow-listed
  (#219).** The AWS appliance's CloudFront distribution now stamps a generated secret onto
  every origin request as a custom header (`x-cna-origin-verify` by default) and the ALB
  403s anything without it (AWS appliance #82, PR #124). An ALB cannot strip a request
  header, so that secret reaches the web container on every request. Nothing in
  `apps/cna-web` serialised inbound headers today — the audit found no request-logging
  middleware, no APM header capture, no echo or debug route — but the exposure was one
  property away: Next.js types `onRequestError`'s request parameter as
  `{ path; method; headers: { [key: string]: string | string[] } }`
  (<https://nextjs.org/docs/app/api-reference/file-conventions/instrumentation>, read
  2026-12-12), and `instrumentation.ts` already logs `path`, `method` and `route` as one
  JSON line. New `apps/cna-web/lib/log-redaction.ts` is the boundary: `safeRequestHeaders`
  emits only the headers in `LOGGABLE_REQUEST_HEADERS` and reports everything else as a
  bare count — no name, no length, no prefix. **Default-deny, not a deny-list**, because
  the AWS header's name is an operator-settable Terraform variable, Azure has not yet
  decided whether it needs an equivalent (Azure appliance #83), and a deny-list fails open
  for exactly the names nobody anticipated. `NEVER_LOGGED_REQUEST_HEADERS` names
  `x-cna-origin-verify`, `authorization`, `cookie` and the rest as a second layer so a
  later widening of the allow-list cannot re-expose one; a test asserts the two sets are
  disjoint. Matching is lower-cased, and redaction is by name, so a rotation changes
  nothing. `instrumentation.ts` now logs the redacted summary, and
  `lib/log-redaction.guard.test.ts` scans every shipped file under `apps/cna-web` and fails
  the build if any `console.*` or `JSON.stringify` call reaches request headers — directly
  or through an alias — without `safeRequestHeaders`. That guard, not the absence of a
  logging line, is what makes the obligation hold. **No appliance action is required and
  no contract item changes**: nothing new is injected, no environment variable is added,
  and renaming the header on the AWS side needs no core change.

- **Every credential in a workflow `run:` body is off the command line (#220).**
  `370-registry-cleanup.yml` put Docker Hub credentials in `argv` four times: the
  long-lived personal access token inside an inline `curl -d "{…}"` auth body, and the
  short-lived Hub JWT in three `-H "Authorization: Bearer ${TOKEN}"` arguments (the paged
  tag listing, the image-tag DELETE and the orphan-referrer DELETE). Issue #220 says five
  and four; the real counts, from `grep -c 'H "Authorization'` on the pre-change file, are
  four and three, and the issue's count was inherited without checking. The audit found a
  fifth site in `200-build-images.yml`: the GitHub App installation token in the
  `repository_dispatch` call. All five now reach curl through stdin — `-d @-` for the body
  and `-H @-` for the header ("This option can take an argument in @filename style, which
  then adds a header for each line in the input file. Using @- makes curl read the header
  file from stdin. (Added in 7.55.0)",
  <https://raw.githubusercontent.com/curl/curl/master/docs/cmdline-opts/header.md>, read
  2026-12-12; ubuntu-latest ships curl 8.x). The auth body is built by `jq -nc` reading
  `env.*` rather than `--arg`, which would have put the value straight back into `argv`,
  and which also means jq does the JSON escaping instead of assuming a PAT contains no `"`
  or `\`. Each here-string gives its curl its own stdin, so a call inside a `while read`
  loop fed by a process substitution cannot eat the loop's input. The
  `-w "\n%{http_code}"` / `sed '$d'` response split is unchanged, byte for byte, because
  the existing guards depend on it. Precisely what this buys, stated rather than
  overclaimed: `/proc/<pid>/cmdline` is world-readable on the runner, so the value was
  visible to every uid on the host for the life of the process and is what a `ps`
  snapshot, a process-auditing agent or a diagnostic collector captures. It is **not** a
  defence against a hostile step in the same job, which runs as the same uid and can read
  the environment too. New `tests/unit/test_no_secrets_on_command_lines.py` parses every
  `run:` body in every workflow and composite action (not just `370`) and rejects five
  shapes: a `${{ secrets.* }}` interpolation, an inline `Authorization` header, a
  credential-shaped value after a credential flag, a credential-shaped variable inside an
  inline request body, and a credential in a URL's userinfo. It understands the separated,
  attached (`-H"…"`) and `=` spellings of an option, skips `\` continuations, and taints a
  shell variable assigned a credential so `AUTH="Authorization: Bearer $TOKEN"; curl -H
  "$AUTH"` is caught; `-u` and `-p` count only on commands where they mean a credential,
  so `mkdir -p "$SECRETS_DIR"` does not cry wolf. **What it enforces, stated exactly:** no
  workflow `run:` body passes a credential through one of those five shapes. It is a
  static scanner, not a proof — taint does not cross a `$(…)` or a called script, and a
  logging form nobody has written yet is not covered. The same shape as the Azure
  appliance's `scripts/ci/test_no_secrets_on_command_lines.py` (Azure PR #89), adapted to
  this repository's `tests/unit` convention, and hardened against eight bypasses an
  independent review found in the first version. A behavioural test executes the
  `while read … done < <(…)` loop shape against a stand-in that really drains stdin, with
  a negative control, because that is the regression the stdin change could introduce and
  the existing fake-curl harness cannot see it.

- **`CNA_APPLIANCE_CLOUD` is documented and pinned as a security-relevant input (#223,
  from AZURE ARCH-17 / Azure appliance #60 action 3).** The variable selects which request
  header `apps/cna-web/lib/trusted-client-ip.ts` trusts as the client address
  (`TRUSTED_EDGE_BY_CLOUD`), and its only consumer is the break-glass local-admin route,
  where that address is the rate-limit bucket key. A wrong or absent value does not open a
  bypass — it fails closed — but it collapses every caller into one shared 3-per-hour
  bucket, which costs the control its per-attacker granularity and lets an outsider lock
  break-glass out. `.env.example`, the authoritative inventory per `CLAUDE.md` contract
  item 4, now says so, names the module, lists the three buckets, and **records the
  decision** that an unset or unrecognised value stays a fail-closed fall-through rather
  than becoming a web-tier startup error: refusing to start would turn one mis-set variable
  into a total outage of the web tier, strictly worse than a degraded break-glass budget,
  and making it fatal would be a runtime-contract change both appliances would have to
  mirror. It is already loud rather than silent — the route logs
  `[local-admin] CNA_APPLIANCE_CLOUD does not name a known cloud` at error level, after
  the limiter so the volume is bounded. A new vector table in
  `apps/cna-web/lib/trusted-client-ip.test.ts` pins the whole chain, raw environment string
  through trusted header to bucket and budget, and asserts it covers every row of the
  table; `tests/unit/test_appliance_cloud_security_note.py` pins the note itself, pins that
  the note is not stale against the module, and confirms (issue action 4) that nothing else
  in the shipped tree reads a client-IP header for an authorization or rate-limit decision
  — so the Azure appliance's Front Door header-strip rule covers the whole surface.
  **No appliance action is required**: no contract item changes and no behaviour changes.

- **Every published digest is now signed with the role it was built as (#207).** All four
  images are pushed by digest into the one Docker Hub repository `<ns>/cna`
  (`push-by-digest=true`, no `tags:`), so the SLSA subject name is identical for `cli`,
  `api`, `web` and `migrator` and only the digest differs; the role tags are applied
  afterwards by the separate `tag-images` job, as registry metadata rather than signed
  material. A signature therefore proved that this repository built the image, never
  *which* image it is. `scripts/ci/verify_image_signature.sh` — byte-identical in both
  appliances and called from six places (`210`, `220`, `320` in each) — does check the role,
  but against the reference's **tag** prefix (`cli` → `sha-`, otherwise `<role>-sha-`), and
  it states that check's limit itself: "a consistency check on the reference, not
  cryptographic proof of the role: a tag is metadata the registry holds, not something the
  core signed. Proving the role needs the core to name it in the material it signs." That is
  what this change does; a role transposition in a caller was already caught, and what is new
  is that the role is now cryptographically bound to the digest rather than to a mutable tag.
  `scripts/ci/sign_image.sh` now takes the role as a second argument, validated
  against exactly `cli|api|web|migrator`, and signs it as a cosign annotation
  (`cosign sign -a role=<role>`); `200-build-images.yml` passes the matrix key for CLI and
  API and the literals `web` and `migrator` in the web job; and `390-scan-images` re-verifies
  each digest with `cosign verify -a role=<manifest key>`, which fails closed on a missing
  or different annotation with `no matching claims: invalid or missing annotation in claim`.
  The annotation route is enforced inside cosign rather than by parsing `--output json`,
  whose key casing the documentation gives inconsistently; and `cosign attest` has no `-a`
  flag, so the attestation neither carries nor asserts the role. Signing a role-*tagged*
  reference would have proved nothing: `critical.identity.docker-reference` "is ignored"
  (all re-verified 2026-12-12 against
  <https://github.com/sigstore/cosign/blob/main/doc/cosign_sign.md>,
  <https://github.com/sigstore/cosign/blob/main/doc/cosign_attest.md>,
  <https://docs.sigstore.dev/cosign/verifying/verify/> and
  <https://github.com/sigstore/cosign/blob/main/specs/SIGNATURE_SPEC.md>).
  **This is phase 1 and the appliances are unchanged on purpose.** Every digest published
  before this change carries no `role` annotation, so an appliance that required one today
  could not deploy or roll back to any of them — closing an unprovable control by causing an
  outage during an incident rollback. Phase 2 adds the requirement to each appliance behind
  an explicit opt-in variable defaulting to off, flipped only once the oldest
  rollback-reachable digest carries the annotation, tracked by
  <https://github.com/saulpatino-cbts/Work-Cloud_Network_AWS_Appliance/issues/125> and
  <https://github.com/saulpatino-cbts/Work-Cloud_Network_Azure_Appliance/issues/86>. Old
  and new images both deploy in the meantime. The role is now part of the core ↔ appliance
  contract (CLAUDE.md item 5). No change to the OIDC signing identity, to `COSIGN_VERSION`
  or to `provenance:`.

- Dependabot alert 83 (low, `minimatch`): the `minimatch@^10` override pinned 11.0.8, which is inside the
  vulnerable range `>= 11.0.6, <= 11.0.9`. Both selector overrides now pin 11.0.12, so every resolved
  `minimatch` 11.x in `apps/cna-web` is patched. The nested 3.1.5 copy that `eslint-config-next` needs is
  untouched; it is outside the advisory's range. `npm audit` reports 0 vulnerabilities and the repository's
  Dependabot alert list is now empty across every ecosystem (CORE T-204).

### Fixed
- **`370` no longer prunes cosign signatures from a Docker Hub listing that is short but
  internally consistent (#233).** The orphan pass took two tag listings and intersected
  them, on the theory that a transient failure would differ between the two. Truncation
  is not that kind of failure: both snapshots hit the same endpoint with the same query,
  so a page set that ends early (`"next": null` before the results run out, or rows
  dropped under load) ends early in both, every tag in it is well-formed, the
  empty-listing and undigested-tag guards stay silent, and `comm -12` agrees on the wrong
  answer. Every tag that fell off the listing then looked deleted and its signature and
  attestation were pruned while the image was still live and deployed — unrecoverable
  without re-running the signing workflow under the same OIDC identity, and it breaks
  both the appliances' pre-deploy verification and this repository's own
  `390-scan-images`, which re-verifies every digest in
  `.deployment-catalog/latest-build.json` (CLAUDE.md contract items 2 and 5). Two
  independent completeness proofs now stand in front of the pass, both fail-closed.
  First, `fetch_all_tags()` corroborates the walk against the listing's own `count` —
  the field Docker Hub's `page` schema documents as the "total number of results
  available across all pages", already present in the response the step parses — and
  refuses when fewer tags were walked than the listing reports, or when no numeric
  `count` was served at all. Walking *more* than `count` stays allowed: a publish
  landing mid-walk is the benign direction. This is weaker corroboration than it looks,
  and the code says so: `count` comes from the same backend as the page data, so
  truncation originating below the pagination layer could shorten both. Second, and the
  real safety property, `orphan_candidates()` requires every digest in
  `.deployment-catalog/latest-build.json`'s `digests{}` to appear in the live set the
  listing resolved, *before* the catalog is allowed to add to that set. The tags carrying
  those digests are in `PROTECTED_DEPLOYED` and `PROTECTED_RAW`, so this step never
  removes one; a listing that does not carry them is incomplete by definition, and
  nothing else it says about what is orphaned can be believed either. That check uses a
  source of truth this repository owns rather than asking the registry to audit itself.
  The issue's suggested fix was not adopted: it proposed a `tag_count` field on
  `GET /v2/repositories/{namespace}/{repository}/`, which is not a documented field of
  that response (the documented counts are `star_count`, `pull_count` and
  `collaborator_count`) on an endpoint Docker has superseded with the namespace-scoped
  form. A fail-closed security control does not rest on an undocumented field of a
  legacy path, and a guard test now fails if `tag_count` appears in the step.
  Neither check is a completeness *proof*, and the code now says where each one ends
  rather than overselling it: `count` comes from the same backend as the page data, and
  the catalog names only the four images of the newest build, which a newest-first
  listing always carries at the head — so a page set truncated at the *tail* passes both.
  A third guard bounds what that can cost instead of pretending to detect it: the new
  `MAX_ORPHAN_DELETIONS` ceiling (200) refuses the pass outright when the intersection
  of the two candidate sets is implausibly large, because hundreds of signatures going
  orphaned at once means the listing changed, not the repository. Four further holes
  found in adversarial review are closed with it: a `count` served as `40.0` or `4e1`
  passed jq's `type == "number"` and then made `[ -lt ]` return 2, which an `if`
  condition does not propagate under `set -e`, so the walk fell through and printed its
  own "corroborated" line — the shape is now checked, not just the JSON type; `walked`
  counted accumulated rows, so one duplicated row could pay for one skipped tag and
  leave `walked == count` with a real hole, and it now counts distinct names; a missing
  manifest or an empty `digests{}` silently skipped the cross-check with a green build,
  and both now refuse; and `fetch_all_tags` joined `FAIL_CLOSED_FUNCTIONS` so its two new
  `exit 1` aborts cannot be eaten by a future piped call site.
  `tests/unit/test_registry_cleanup_orphans.py` grows twenty cases, nine structural and
  eleven behavioural, all twenty failing against the previous workflow; the fake `curl`
  now serves the real `paginated_tags` shape and can serve a snapshot as several pages,
  without which the "`count` is read from the first page and never re-read" property —
  the one a regression would quietly undo — had no test at all.
  PR #232 (#225) pinned the fail-closed pipeline — every new refusal inside
  `orphan_candidates()` is another `return 1` on the same path, so that guard covers
  them unchanged.
- **`diagnosticSettings` is read through generic ARM, so `azure-mgmt-monitor` tracks the current major again (#229).** The bound sat at `>=6.0.2,<7` in both the `api` and `enrichment` extras because 7.0.0 "only targets the latest Api-Version available on Azure and removes APIs of other Api-Version" (CHANGELOG 7.0.0), which deleted the `diagnostic_settings` operation group that `_has_la_diagnostic` needs. "Wait for 8.x GA" was never an exit: `Microsoft.Insights/diagnosticSettings` has no stable ARM api-version at all, only `2021-05-01-preview`, so that package policy keeps dropping it — 8.0.0b3 removed the groups and 8.0.0b4 put them back. The call site moved instead: `_has_la_diagnostic` now issues the documented `GET …/providers/Microsoft.Insights/diagnosticSettings` through `ResourceManagementClient.send_request`, the generic ARM surface of a package that is already a core dependency, so the request still carries the configured credential, the sovereign-cloud endpoint and the retry and logging policies. The bound moves to `>=7.0.0,<8` in both extras, which takes a 2023 release, roughly 1 MB and a Python 3.15 `SyntaxWarning` out of the `cna-api` image. "Not checked" stays distinguishable from "absent", as #214 established: there is still no `except ImportError`, `raise_for_status()` stops a 403 parsing as an empty collection, and a client without `send_request` raises rather than returning `False`.
- **Four declared dependency bounds named a major that does not provide the API the code
  calls, and `ty check cna/` is green and gating as a result (#214).** `pyproject.toml`
  bounded `azure-ai-projects` at `>=2.11.0,<3` while the comment directly above it opened
  "Pinned to 1.x deliberately" and warned that `agents.threads` / `.messages` / `.runs`
  raise `AttributeError` on 2.x — the bound had moved to the major its own comment called
  incompatible. Three more of the same shape sat in the `enrichment` and `api` extras,
  whose comment listed three upstream breakages as the *reason* for bounds that then named
  the broken majors. All seven `ty` diagnostics were real, none was checker noise, and the
  issue's open step 1 — confirm the failure at runtime — is now done: against the locked
  2.11.0, `FoundryAgentClient.get_recommendations()` raises
  `FoundryAgentError: Foundry agent run failed: 'AgentsOperations' object has no attribute
  'threads'` with an `AttributeError` cause, before any network call. Because every failure
  path falls back to `MCPRouter` and then the offline library, the Foundry enrichment
  transport has been silently dead rather than visibly broken.
  Resolved per dependency, each verified against the installed distribution and the vendor
  changelog on 2026-12-12 rather than from memory:
  - `azure-ai-projects` → `>=1.0.0,<2` (bound corrected). 2.x is a protocol replacement, not
    a rename: 2.0.0b1 rebuilt agents on OpenAI's Responses API, dropped the `azure-ai-agents`
    dependency, and addresses an agent by **name** — there is no lookup taking an `asst_...`
    id. Migrating would change `FOUNDRY_RECOMMENDATION_AGENT_ID` from an id to a name, a
    runtime-contract item 4 change, and cannot be exercised without a live Foundry project.
    **This is a dated reprieve:** Microsoft retires that surface on 2027-03-31, tracked as
    #228 along with the appliance notification the migration will require.
  - `azure-mgmt-monitor` → `>=6.0.2,<7` in **both** the `api` and `enrichment` extras (bound
    corrected). 7.0.0 "only targets the latest Api-Version available on Azure and removes
    APIs of other Api-Version", which deleted `diagnostic_settings` outright; there is no
    7.x migration target. 6.0.2 provides all three operation groups the discovery code uses.
    Operators reading an SBOM or Grype diff will see a 2023 package in `cna-api`: that is
    deliberate, it adds roughly 1 MB, it emits a Python 3.15 `SyntaxWarning`, and OSV and
    `pip-audit --strict --require-hashes` both report no advisories for it. The durable fix
    is generic ARM via `azure-mgmt-resource`, tracked as #229.
  - `azure-mgmt-managementgroups` stays on 2.x; the call site moved to the renamed
    `ManagementGroupsMgmtClient`.
  - `azure-mgmt-costmanagement` stays on 5.x; the call site moved to `values_property=`.
    This one was a live defect, not just a type error: `values=` raised `TypeError` on every
    cost query, caught by a handler that logged at debug level and blamed RBAC, so
    `egress_cost_usd_mtd` was silently absent.
  The remaining three diagnostics were fixed rather than recorded: `throttle.py` guarded a
  `float(None)` whose `TypeError` was being swallowed to reach the same `0.0` (behaviour
  unchanged), and `chat_agent.py` narrows caller-supplied messages through a typed
  `_as_turn()` instead of `list[dict]`. The only two suppressions in the tree are per-line
  `# ty: ignore[missing-attribute]` on one upstream packaging defect — `azure-ai-projects`
  1.0.0 re-exports its patched `AIProjectClient` through a star import that `ty` will not
  resolve — and the attribute they hide is asserted at runtime by the new guard.
- **A guard now ties each declared bound to the SDK surface the code calls
  (`tests/unit/test_sdk_surface_contract.py`).** Nothing in the repository compared the two,
  which is how a bound could contradict the comment above it through a major bump. The suite
  builds the real clients from the installed distributions, reads the real operation groups,
  checks the installed version against **every** place `pyproject.toml` declares that package,
  and fails when one package carries different bounds in two extras — the `api`/`enrichment`
  divergence that let this ship. Mutation-proved: reinstating the 2.x bound fails it on both
  the bound and the surface. It is a hand-maintained register of five surfaces, not a
  derivation from the call sites.
- **`370-registry-cleanup` now prunes a cosign signature or attestation together with its
  subject image, and only with it (T-718).** On a registry without the OCI 1.1 Referrers API,
  cosign stores each signature and attestation as its own *tag*, derived from the subject's
  digest: `sha256:<hex>` gains `sha256-<hex>.sig` and `sha256-<hex>.att` (verified 2026-12-12
  against the cosign signature specification,
  <https://github.com/sigstore/cosign/blob/main/specs/SIGNATURE_SPEC.md>, and the worked
  `.att` example on <https://docs.sigstore.dev/cosign/verifying/attestation/>). Nothing that
  lists the repository can tell them from image tags, so every image `370` deleted left two
  behind, permanently.
  A second pass at the end of the prune step now reclaims them. The interesting part is what
  it refuses to do: a keyless signature cannot be regenerated without re-running the build,
  and deleting a live image's signature would break every appliance's pre-deploy verification
  (contract item 5). So a derived tag is deleted only when no remaining non-derived tag
  carries its subject digest, `.deployment-catalog/latest-build.json`'s `digests{}` does not
  name it, it is older than `ORPHAN_GRACE_HOURS` (24), and two independent listings of the
  repository agree on all of that. `200-build-images` pushes a digest, signs it and only then
  tags it, so "a signature whose subject carries no tag" is the normal state of a publish in
  flight; the grace window is what makes that race fail closed. A listing that resolves no
  live digest at all aborts the pass instead of treating every signature as orphaned (the
  listing has to stand on its own before the catalog is allowed to add to it), an image tag
  the listing returned without a digest aborts it too, and an unparseable timestamp keeps
  the tag. The retention loop above is unchanged — its component
  patterns cannot match a derived tag, and a test now pins that.
  `tests/unit/test_registry_cleanup_orphans.py` pins it structurally (the pass runs after the
  deletions, the suffix pattern is the documented one and is anchored, the grace window and
  the two-listing agreement exist, the catalog's digests are treated as live, and the
  component patterns still cannot match a `.sig`) and behaviourally (the shell is extracted
  and run under a real `bash` against a fake Docker Hub and the real `jq`, proving it deletes
  genuine orphans and refuses in each protected case). The behavioural half
  skips without `jq` and is a hard failure under CI. Verified on Linux in CI and in a
  container: 19 tests, all pass, none skipped; six mutations of the guards were each
  caught.
  **No registry was contacted and nothing was deleted.** The first scheduled or dispatched
  run of `370` is what exercises this against Docker Hub; run it with `dry_run: true` first.
- **`200-build-images` now verifies that every tag it applied resolves to the digest that
  was signed (T-722).** `docker buildx imagetools create` exiting 0 says the registry
  accepted the call; it does not say the tag now points where it was asked to. A concurrent
  publish, a retry that landed after a partial write, or a registry that accepted the request
  and applied something else would all have looked like success, and nothing downstream would
  have caught it: the appliances deploy the combined `<tag>@<digest>` form, so the digest
  still decides which bytes run, and `390-scan-images` re-verifies signatures against the
  manifest's `digests{}` rather than its tags. The tag would simply have been a lie about
  what is deployed.
  The tag step now reads every tag back after the last one is written and compares it with
  the built-and-signed digest. Both failure paths fail the job before
  `publish-build-manifest` can run: a mismatch, and a tag that could not be resolved at all —
  an unreadable tag must not pass as a verified one. The read is given the same bounded retry
  as the write.
  `tests/unit/test_tag_digest_verification.py` pins it structurally (the verification exists,
  runs after the last tag is applied, covers every component and every tag including the
  floating ones, and exits non-zero on a mismatch) and behaviourally (the loop is extracted
  and run under `bash` against a fake `docker` and the real `jq`, proving it accepts a
  matching digest and rejects a different one). The behavioural pair skips on a machine with
  no usable `bash` or `jq` and is a hard failure under CI, so the evidence cannot quietly
  vanish. Verified on Linux in a container: 9 tests, all pass, none skipped.
  **No tag was applied and no registry was contacted.** The first run of `200` on `main` is
  what exercises this against Docker Hub. The two legacy CLI tags T-722 also names
  (`3cb68dc`, `18b8752`) are **not** removed — deleting a tag needs registry credentials
  these workflows do not hold; that half stays on the worker-retirement item, which already
  covers deleting Docker Hub tags by hand.

### Removed
- **The gitleaks CI job, which could not fail a build and was not scanning anything
  (#161).** It was `continue-on-error: true` at both the job and the step, so it gated
  nothing while reading as a control. Worse, it was inert: the image runs as root while an
  Actions checkout is owned by another uid, so git refuses the bind-mounted work tree over
  dubious ownership, gitleaks reports "0 commits scanned" and "no leaks found" and exits 0,
  and the summary step then printed "No leaks detected". Reproduced locally 2026-12-12
  against a full clone. It also never uploaded its SARIF anywhere, despite its own header
  claiming "SARIF to Security tab".
  The licensing premise was wrong too, and no spend was involved either way: the key belongs
  to `gitleaks/gitleaks-action`, not the MIT-licensed CLI this job invoked, and it is free
  and keyed to organization ownership rather than repository visibility. `detect-secrets`
  remains the gate. gitleaks still runs as a local pre-commit hook and in CodeRabbit.
  Two gaps this leaves open are now written down in `README.md` and `CLAUDE.md` instead of
  being implied away, and tracked as #230: CI scans the working tree only and never history,
  and `.secrets.baseline` has no `Base64HighEntropyString` or Anthropic/OpenAI plugin, so a
  BYO AI key — the only secret this platform accepts through its UI — is caught only by
  keyword proximity.
- **19 `cna.*` modules that nothing reached are gone, and one is wired to the caller that
  should always have had it** (board
  [CORE T-714](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/169)).
  The import graph was rebuilt with `ast` over `cna/`, `apps/`, `tests/` and `scripts/`,
  plus the `[project.scripts]` entry point, and checked for dynamic reach (`importlib`,
  `__import__`, plugin registries, string-selected names) and for anything named in a
  Dockerfile, a workflow or a setting. There is no dynamic import of a `cna.*` module
  anywhere, so the static graph is the whole story. It found **26** unreachable modules --
  the same total the board item carried, but not the same set. The item's `cna/review`
  package, which it counted at 17 files, does not exist in the tree at all (the only
  "review" left is `cna/cli/review.py`), and two shims that a plain text search credits as
  used are named only in prose inside another module's docstring. Of the 26: 19 deleted,
  1 wired, 6 kept behind a documented allow-list.
  Deleted, by category:
  - **Superseded duplicates** -- `cna/core/observed_state_validator.py` (the live
    hedge-language control is `cna/ai_engine/observed_state_enforcer.py`, which
    `AnalysisEngine` constructs) and `cna/report_engine/knowledge_transfer.py` (a
    docstring-only pointer; the Obsidian vault absorbed the Phase E knowledge-transfer
    package, and `obsidian_vault.py`'s own docstring now says so without naming a deleted
    file).
  - **Re-export and delegation shims for a phase that never shipped** --
    `cna/modules/network/discovery/{aws_network,azure_network}.py` (every consumer imports
    `AWSDiscovery` / `AzureDiscovery` from `aws_discovery` / `azure_discovery` directly) and
    `cna/modules/security/discovery/azure_security.py`, which additionally reached into
    `AzureDiscovery._collect_defender_assessments` from another package while
    `azure_discovery` already calls that method inline.
  - **File-writing diagram wrappers the current architecture routes around** -- the whole of
    `cna/modules/network/diagrams/` (`vpc_topology`, `vnet_topology`, `tgw_topology`,
    `account_hierarchy`) and `cna/modules/landingzone/diagrams/lz_mermaid.py`. The draw.io
    bundle is built in memory by `cna/ai_engine/diagram_authoring.py`, which calls the
    generators directly. The landing-zone wrapper needed a `design_notes` dict no part of
    the platform produces, and `account_hierarchy` could not be revived either: see the
    follow-up below.
  - **`# TODO` files with no code in them** --
    `cna/modules/security/diagrams/{security_overlay,traffic_flow,trust_boundaries}.py` and
    `cna/modules/zerotrust/analysis/zt_scorer.py`, with the empty package `__init__.py`
    files whose directories they were the only contents of. The work they stood for lives on
    the board, not in a placeholder file.
  The `diagrams` (mingrammer) runtime dependency goes with
  `cna/diagram_engine/diagrams_generator.py`, its only importer: `uv.lock` drops `diagrams`
  and its `graphviz` binding. The stale `[tool.ruff.lint.per-file-ignores]` entry and the
  diagram and registry `[tool.coverage.run] omit` entries are removed too, so the code that
  remains is measured rather than excused.
  Two things deliberately **not** done here, each because it is a different change:
  - The `graphviz` **apt** package stays in the three Dockerfiles. Removing it is an image
    change that touches `tests/unit/test_image_security_upgrade.py`'s pinned install line.
  - `cna/modules/network/diagrams/account_hierarchy.py` was deleted rather than wired,
    because the data it needs is not persisted. `AWSDiscovery` populates
    `AWSTopology.accounts` in memory, but only per-region checkpoints are written, and
    `EngagementStore.load_aws_topology` says so itself: "Account and organization metadata
    is not carried by the checkpoints and stays at the model defaults." Rendering the
    hierarchy from the store would therefore have emitted
    `flowchart TD / EMPTY["No accounts discovered"]` for every real engagement, and
    advertised that empty file to the appliances' portal as a deliverable. Restoring the
    AWS account/OU hierarchy needs an organization-metadata checkpoint first; that, and the
    now test-only `generate_aws_account_hierarchy` / `generate_landing_zone_diagram` /
    `generate_tgw_topology` generators, are a follow-up.

### Added
- **`cna module list` shows the real module registry** (CORE T-714). This is the one module
  T-714 wired rather than deleted. `cna/modules/registry.py` had no caller anywhere while
  `cna module list` printed `Phase A: TODO -- module registry display`; it now renders every
  `module.yaml` the registry finds, as a table of name, version, status, dependencies and
  display name, with the status labels declared once in the module rather than spelled out
  at the call site. Because a malformed manifest now reaches an operator's terminal, the
  registry reads manifests as UTF-8 (it previously used the platform locale, so a non-ASCII
  `display_name` would have worked in the Linux image and raised `UnicodeDecodeError` on a
  Windows dev box) and skips anything that is not a mapping with a warning instead of
  raising, and the table coerces and escapes every manifest-supplied value rather than
  trusting YAML's types. `get_stub_modules`, which had no caller either, is gone.
- **A guard so unreachable modules cannot silently come back** (CORE T-714).
  `tests/unit/test_unreferenced_module_guard.py` rebuilds the same `ast` import graph on
  every run and fails, naming the module, when a `cna.*` module is not reachable. It asks
  for reachability, not mentions: roots are the console-script entry points plus every
  `cna.*` module imported from outside the `cna` package, and `cna` -> `cna` edges are
  followed from there. A mention-counting guard would pass two dead modules that import
  each other -- which is exactly the re-export-shim shape this change deleted.
  It is a ratchet in the shape of `test_azure_broad_except_guard.py`: a pinned count
  (`ALLOWED_UNREACHABLE_COUNT = 6`) beside a named allow-list, both of which move only
  downward. The six exceptions are the package markers of the module directories whose
  `module.yaml` is what the registry and `scripts/validate_module_deps.py` actually read --
  `container`, `dns`, `hybrid` and `iam` ship no code at all, and `landingzone` and
  `zerotrust` are manifest-declared analysis layers with no module to import. The guard also
  self-tests its own graph -- three named edges and an edge-count floor -- so a graph that
  silently resolves nothing fails loudly instead of reporting that everything is reachable.
  Known limit, stated in the file: it works at module granularity and counts a reference
  from a test as reaching, so a module whose only caller is its own test still passes.

### Changed
- **`390-scan-images` is green again on the published digests, and the stale notes beside the
  pins it carries are corrected** (board
  [CORE T-719](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/173)).
  The policy violations that kept `390` red from 2026-11-23 to 2026-12-10 were cleared by
  changes already on `main` — most recently `effect` 3.22.6
  ([#189](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/pull/189), clearing HIGH
  `CVE-2026-121707`, the last fixable HIGH, in the migrator image). Every `390` run on `main`
  since
  [48513738008](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/actions/runs/48513738008)
  has passed; the latest,
  [48930168916](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/actions/runs/48930168916),
  scanned all four digests of `latest-build.json` and reported **0 fixable findings at HIGH or
  above** in `cli`, `api`, `web` and `migrator`. No gate was weakened and no finding was
  suppressed: `390` has no suppression mechanism, and needs none today, because its policy
  counts only Grype's `fix.state == "fixed"` matches. The HIGH and CRITICAL alerts still open in
  code scanning have no upstream fix, and the `api` and `cli` images each carry 8 fixable
  findings below HIGH, which gate nothing. This change cannot alter an already published image:
  the next `200` publish from `main` is what re-proves the result.
  It also corrects the comment beside each `COSIGN_VERSION:` pin, which still said "One of SIX
  pins" and omitted each appliance's `320-publish-portal` after `CLAUDE.md` was corrected to
  eight, and replaces the `390` header's retired `TODO.md` references and its "weekly schedule
  trigger NOT yet exercised" note (it has run on its own since 2026-11-09).
  `tests/unit/test_scan_workflow.py` now asserts the count in the file that carries the pin, so
  the next correction to `CLAUDE.md` cannot leave the pin comments behind.
- **Azure discovery discriminates Azure SDK errors instead of catching everything**
  (board [CORE T-404](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/158)).
  `cna/modules/network/discovery/azure_discovery.py` held 42 bare `except Exception`
  handlers where AWS discovery maps `botocore` `ClientError` codes precisely. 30 of them now
  catch the type the guarded call actually raises — `azure.core.exceptions.AzureError` for an
  ARM call, `(OSError, ValueError)` for the private-endpoint DNS resolution,
  `(ValueError, TypeError)` for the VNet address-space arithmetic, and the attribute-access
  errors for the Defender for Cloud model readers. The hierarchy was checked against
  azure-core 1.41.0, the version this repository locks: `HttpResponseError`,
  `ClientAuthenticationError` and `ResourceNotFoundError` descend from `AzureError`, and so
  do the transport errors `ServiceRequestError` and `ServiceResponseError`, so one
  `AzureError` arm covers every SDK failure while a fault in our own mapping code no longer
  disappears into a debug log.
  Three of those handlers change behaviour, all in the same direction — a rejected credential
  is an auth failure, not a missing resource:
  - a collector failing with `ClientAuthenticationError` (401) used to be recorded as that
    one collector's warning, after which discovery carried on and checkpointed an
    all-but-empty topology as a discovered subscription; it now raises `CNAAuthError`,
    matching AWS `_discover_region`, which raises `CNAAuthError` on `AuthFailure`;
  - `ClientAuthenticationError` while building a subscription's ARM clients used to mark that
    one subscription blocked and let the run repeat the same failure for every other
    subscription; it now raises `CNAAuthError`;
  - `ClientAuthenticationError` on the `validate_access` pre-flight `subscriptions.get` used
    to print "subscription … NOT accessible — verify the SP has the Reader role", sending the
    operator after an RBAC assignment when the credential itself had been rejected; it now
    raises `CNAAuthError`.

  The 12 remaining broad handlers are sweep boundaries that must not let one bad item abort a
  run — the generic pager guard, the per-collector and per-subscription boundaries, the five
  optional phase-2 scans, and the Log Analytics row parser — and each now carries a comment
  saying so. Discovery's successful-path output is unchanged. No appliance consumes these
  handlers, so no contract item moves and no mirror is required.
- **`validate_shape_catalog.py` takes its catalogs as arguments**
  (board [CORE T-406](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/159)).
  The three target paths were a module constant with no seam, so the only test the guard could
  have was "it passes against the real tree" — which says nothing about whether the failing
  branch still fails. `main()` now parses positional catalog paths, with the repository's own
  three catalogs as the resolved default (`DEFAULT_CATALOG_PATHS`, built from `__file__`, so a
  bare invocation from any working directory still checks this tree). No call site changed:
  CI and the new hook both invoke it with no arguments.
- **The `ty` hook's comment now records a verified finding count, and the hook stays
  manual-stage**
  (board [CORE T-410](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/160)).
  The comment claimed 2 remaining diagnostics, both an `azure-ai-projects` lazy-import stub
  artifact. Re-run on 2026-12-12 against the locked environment (`uv sync --locked
  --all-extras --all-groups`, ty 0.0.107), `ty check cna/` exits 1 with **10** diagnostics, and
  none of them is that artifact: four are `AgentsOperations` missing `.threads` / `.messages` /
  `.runs` in `foundry_agent_client.py` under the azure-ai-projects **2.x** the lock installs,
  three are the `azure-mgmt-managementgroups` / `-monitor` / `-costmanagement` renames that
  `pyproject.toml`'s own `enrichment` comment already describes, two are `list[dict]` turn
  lists passed to the anthropic and openai SDKs' TypedDict message parameters, and one is a
  mypy-style `# type: ignore` in `throttle.py` that ty does not read. T-410 says to record the
  finding as accepted rather than force a green, so nothing was suppressed and the hook keeps
  `stages: [manual]`.
  Two of those are worse than "accepted type-check noise" and are called out in the comment:
  the comment above the azure-ai-projects pin still opens "Pinned to 1.x deliberately" while
  the constraint below it is `>=2.11.0,<3`, so `FoundryAgentClient` calls an operation surface
  the declared bound does not provide; and `azure-mgmt-monitor` sits in the **`api`** extra as
  well as `enrichment`, so `MonitorManagementClient.diagnostic_settings` is missing in the
  shipped `cna-api` image, not only on a path a user may never install. Neither is fixed here
  — this change only corrects the record — and both are filed for their own change.
- **PyYAML installs as a wheel again; the source-build workaround is gone**
  (board [CORE T-726](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/178)).
  PyYAML shipped no CPython 3.15 wheel until **6.0.4** (2026-11-20, yaml/pyyaml#951), so both
  Python Dockerfiles and the `lockfile` job of `300-test-codebase.yml` built it from its
  hash-checked source archive with `PYYAML_FORCE_LIBYAML=0` (the builder stage has no C
  compiler) and lifted that job's `--only-binary :all:` for PyYAML alone with
  `--no-binary pyyaml --no-build-isolation-package pyyaml`. 6.0.4 publishes 18 cp315 artifacts
  including `manylinux_2_28` wheels for `x86_64` and `aarch64`, which `uv.lock` already
  resolves, so all of that is removed: every package in every install set is now a prebuilt,
  hash-checked wheel, and `--only-binary :all:` has no exception left — the hole that let
  Dependabot's 3.14 → 3.15 base bump pass CI with a lock that had no cp315 wheels is closed.
  Nothing else in the lock moved (`uv lock --upgrade-package pyyaml` changed no bytes;
  `uv lock --check` passes).
  **Behaviour change:** without `PYYAML_FORCE_LIBYAML=0` the wheel's own setting applies, so
  `yaml.__with_libyaml__` is now `True` in the images and `yaml.safe_load` runs libyaml's C
  loader instead of the pure-Python one. This is intended and low risk — the repository's only
  YAML use is `safe_load`/`safe_dump`/`dump` of module manifests and workflow files, and
  nothing names `CLoader`, `CSafeLoader` or the flag. New `tests/unit/test_pyyaml_build.py`
  pins the expectation, forbids any build file from reintroducing the workaround, and requires
  the lock to keep cp315 manylinux wheels for both image architectures.
  Core-only: no appliance-facing contract item changes.
- **Contract item 5: the cosign pin inventory is eight files, not six.** Each appliance's
  `320-publish-portal` became a signature-verification site — it resolves the CLI digest from
  this repository's `latest-build.json` and hands the container a cloud session, so it verifies
  signature, provenance and builder before it runs, exactly as `210` and `220` do — and each
  therefore carries a `COSIGN_VERSION` pin. The inventory is now `200-build-images.yml` and
  `390-scan-images.yml` here, plus `210-deploy.yml`, `220-fast-redeploy.yml` and
  `320-publish-portal.yml` in *each* appliance.
  This is written down because miscounting it has gone wrong twice. It was once documented as
  **four**, which is what you get by counting each appliance once instead of counting files
  (CORE ARCH-05). Then the AWS appliance's `320` pin was written inside a job's `env`, where
  that appliance's inventory guard — which read only the workflow-level `env` — could not see
  it: the platform quietly held seven pins while every `CLAUDE.md` said six, and the cosign
  `v3.1.6` bump moved the six the guards knew about and left `320` on `v3.1.3`. A prod-capable
  workflow spent that window verifying signatures with a release carrying
  [GHSA-m887-h3mp-ww97](https://github.com/sigstore/cosign/security/advisories/GHSA-m887-h3mp-ww97),
  an attack on that very check. Both appliances now read pins at job and step level too, and
  `CLAUDE.md` here says **count files, not workflows and not repositories**.
  `tests/unit/test_scan_workflow.py` asserts the new total, and its check that `CLAUDE.md`
  names each pinned file is anchored at the end of the name — a plain substring test was
  satisfied by `320-publish-portalX`, which mutation testing caught.
  Mirrored in
  [AWS #111](https://github.com/saulpatino-cbts/Work-Cloud_Network_AWS_Appliance/pull/111) and
  [Azure #73](https://github.com/saulpatino-cbts/Work-Cloud_Network_Azure_Appliance/pull/73).

### Added
- **A ratchet over bare `except Exception` in Azure discovery**
  (board [CORE T-404](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/158)).
  `tests/unit/test_azure_broad_except_guard.py` parses the module with `ast` and fails if the
  number of bare handlers differs from the pin (12), or if any remaining one lacks a comment
  marking it deliberate, on its own line or the line above. The pin is lowered when a handler
  is narrowed and never raised. Proven by mutation: adding one uncommented bare handler fails
  both assertions.
- **Characterization tests for Azure discovery error handling**
  (`tests/unit/test_azure_discovery_error_handling.py`). Each pins what one guarded call does
  when the SDK raises a realistic type — a 403 denial, a 404, a 401 credential rejection, a
  `ServiceRequestError`/`ServiceResponseError` transport failure, a 429 throttle — rather than
  the stand-in `RuntimeError` the older tests used. The 12 existing tests that used that
  stand-in now raise the real type too, which is what makes the narrowing meaningful.
- **The three repository guardrails run as pre-commit hooks**
  (board [CORE T-406](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/159)).
  `validate_documentation_model.py`, `validate_module_deps.py` and `validate_shape_catalog.py`
  ran only in CI's `repository-guardrails` job, so a stray `docs/NOTES.md` or a broken
  `depends_on` surfaced after a push. All three are now `repo: local` hooks
  (`language: system`, `always_run`, `pass_filenames: false` — each validates the whole tree,
  and the documentation model reads `git ls-files`, so a staged-file filter would miss the
  deletions and renames they exist to catch). Measured 0.525 s wall for all three on this
  tree, before pre-commit's own per-hook overhead. The hooks need `python` on PATH to be the
  project environment — stated in the config, because a minimal Debian or Ubuntu clone
  without `python-is-python3` has no bare `python`. CI is unaffected: the
  `repository-guardrails` job invokes the scripts directly.
- **Tests that the shape-catalog guard actually fails, and that no guardrail hook can be
  dropped.** `TestShapeCatalog` now runs the guard against fixture catalogs in `tmp_path`:
  the `shape=mxgraph.azure2.*` blue-box regression, a library outside `ALLOWED_LIBS`, a
  list-shaped index entry with no pinned library, a missing file and invalid JSON each exit 1
  with the diagnostic named, and a valid fixture exits 0. `TestPreCommitGuardrailHooks` reads
  `.pre-commit-config.yaml` and fails if any of the three hooks is missing, stops invoking
  exactly `python scripts/<guard>.py`, stops being `always_run` / `pass_filenames: false` /
  `language: system`, or gains a `stages:` key. Both classes were proved non-vacuous against
  mutants of a scratch copy of the config: dropping a hook, repointing an entry, flipping
  each flag and adding `stages: [manual]` are all caught, and the entry assertion is an exact
  match rather than a substring because `echo scripts/validate_module_deps.py` satisfied a
  substring test.
- **A guard over this repository's `COSIGN_VERSION` pins, and the real count in `CLAUDE.md`**
  (board [CORE ARCH-05](https://github.com/saulpatino-cbts/Work-Cloud_Network_Core/issues/198)).
  Contract item 5 said the cosign release is "pinned identically in all three, and again in
  `390-scan-images` (four pins to bump together)". Four is what you get by counting each
  appliance once; the pin lives in **six** files — `200-build-images.yml` and
  `390-scan-images.yml` here, and `210-deploy.yml` and `220-fast-redeploy.yml` in *each*
  appliance. A reader who bumped "all four" would have left two appliance workflows verifying
  with an older cosign release than the one that signed the image. All six read `v3.1.3` when
  that was written, so nothing was broken — the documentation was, and it is the only instruction a
  person bumping the pin follows. `CLAUDE.md`, the `200` comment and the `390` comment now
  name all six files. Two assertions in `tests/unit/test_scan_workflow.py` fail if a workflow
  in this repository gains or loses a pin, or if `CLAUDE.md` stops naming the right count and
  the right files; both were proved non-vacuous against mutants (wording reverted to "four";
  a third pin added to `310-release-version.yml`). **Not covered:** nothing compares the three
  repositories against each other — each guards only its own files, because no repository can
  read another's tree in CI. Keeping the six equal is still a human job, and the appliances
  carry the matching guard under board AWS ARCH-28 and AZURE ARCH-18.
- **The core gains `380-project-board`, and 380 no longer fails an item in any repository**
  (board issue #162).
  The board is user-owned, and a GitHub App installation token cannot write a user-owned
  Projects v2 board: `gh project item-add` exits non-zero with `unknown owner type`. The add
  step let that exit propagate, so every newly opened issue and pull request got a red
  `380 · Project Board` run that said nothing about the item. Every run that reached the add has failed in both appliances — 38 of 38 in AWS, 26 of 26 in Azure, with 74 and 51 more skipped for an unset board variable. 380 is bookkeeping and
  gates nothing, so a board that will not accept the item is now a `::warning::` carrying
  `gh`'s own message, and the run succeeds. The entitlement gap is unchanged and board issue
  #162 stays open; this stops it reporting as a build failure, and it does not file the items.
  A failure that is *not* that gap says so instead of citing #162, a malformed
  `PROJECT_BOARD_URL` still fails the run, and a credential pasted into that variable is
  redacted before it reaches the log (a repository variable is never masked the way a secret
  is). The success line also reported nothing useful: it read `.content.url`, which belongs to
  `item-list`'s shape, while `item-add` exports `{id, title, body, type, url}` — so jq returned
  null and the item URL was silently dropped. Eight cases in `tests/unit/test_project_board_workflow.py` run the step's own shell
  body against a mocked `gh`; reverting the step fails two of them, and the field set is pinned
  separately. The job, its `contents: read` permission and its shell body are byte-identical in all three repositories, the header comment aside. `CLAUDE.md`'s workflow-ownership list is updated: the core now owns `380` as well.
- **Prepared optional Docker Scout review:** `390-scout-review.yml` is a separate
  main-only manual workflow over the five immutable catalog digests, pinned to
  Scout action v1.29.0. It requires approved `SCOUT_DOCKERHUB_USER` /
  `SCOUT_DOCKERHUB_PAT` secrets, reports CVEs for linux/amd64, and fails explicitly
  when access is absent or rejected. It makes no registry changes, builds,
  deployments, PR comments or SARIF uploads. Existing Grype scans are unchanged.
  No Scout run or authentication has been verified; setup and dispatch await owner approval.
- **Prepared AWS S3 web-storage parity** (Core #70 / CR-CORE-01; 2026-11-04, local only).
  The five web blob operations select Azure or S3 via `CNA_APPLIANCE_CLOUD`; S3 uses the
  existing `CNA_STORAGE_BUCKET` and default AWS SDK v3 workload credentials. Documents,
  diagram files and generated deliverables retain relative engagement-scoped paths and metadata.
  Downloads are read-only and capped at one hour; reads/deletes validate the authorized engagement.
  S3 portal cleanup is prefix-delimited, paginated and batched, surfaces partial errors and never
  deletes a bucket. Configuration guards now enable the implemented AWS web features while the
  Python API's Azure-only external portal publisher remains separately disabled on AWS
  (T-709 follow-up). Azure upload/container/delegation behavior is retained. Offline mocked
  storage and caller regressions accompany this change; both-appliance
  IAM/configuration verification remains pending. Independent bounded review found no actionable
  issues and reran 187 focused tests; final web lint/typecheck and 291 tests passed.
  No live storage or deployment was exercised.
- **Batch offline export/import ties a customer's multiple subscriptions together** (`BUILD-03`; spec at `.kiro/specs/batch-offline-import/`). A subscription/tenant/account scanned offline can be exported as a portable **batch record** (`cna batch export`) — a zip of discovery checkpoints plus a manifest with a sha256 per checkpoint — and imported into an online appliance (`cna batch import`), where it drops into the engagement's checkpoint set so the existing topology reassembly (`load_aws_topology`/`load_azure_topology`) includes it as if discovered live. The import is validate-all-then-write-all (a tampered or truncated record is refused with **no partial write**), idempotent on source-id + checksum, newest-by-`discovered_at` on conflict (or `--conflict refuse`), and records imported sources distinctly. A record carries **topology only, never a secret**; optional `--encrypt` wraps it with passphrase-derived AES-256-GCM for transit. This serves the single-customer model: one appliance = one customer, whose multiple subscriptions/tenants are unified into one estate (there is no cross-customer path). `cna/core/batch_record.py`; 14 unit tests (round-trip, idempotency, conflict, integrity/no-partial-write, schema guard, encryption round-trip). Core-only; no appliance change.
- **Obsidian "beehive" network-flow map** (`BUILD-02` beehive mode; spec revised at `.kiro/specs/obsidian-second-brain/`). A second Obsidian vault mode alongside the findings vault, showing the network itself — **ports, IPs, networks, and the connections between them** — as a navigable graph plus a machine-readable `graph.json`. `cna/report_engine/beehive.py` builds a normalized `NetworkGraph` (nodes + edges with ports/protocols/CIDRs, each tagged with its source subscription/account) from `AWSTopology`/`AzureTopology`, so one customer's whole estate — every subscription/account, including sources added by the batch import — unifies in one graph with cross-source peerings drawn as edges. Edges are observed-only (DD-002): an edge asserts live reachability only when it came from the BUILD-01 Reachability Analyzer. Undiscovered edge endpoints (a peering to an unscanned account) get an explicit "external" node so the graph is complete and every link resolves. Selected by `RenderOptions.obsidian_mode` (`findings` | `beehive` | `both`); `both` emits two deliverables; beehive skips cleanly when no topology exists. The shipped findings renderer is unchanged (its shared helpers moved to `obsidian_common.py`). The earlier cross-tenant privacy gate is removed — one customer per appliance makes it moot. 12 beehive unit tests + the refactor keeps the 14 findings tests green. Core-only.
- **AWS network assessment now surpasses Azure's depth** (`BUILD-01`; spec at `.kiro/specs/aws-assessment-surpass/`; origin finding CORE-F-01). The network module gains five collectors on top of topology discovery, all observed-state-only (DD-002), all using `cna.core.throttle` and degrading gracefully when a service is disabled or denied: **C1** CloudWatch metrics (`aws_metrics.py`, configurable set with a mandatory default), **C2** VPC flow-log *analysis* (`FlowLogAnalyzer` — traffic summary via a bounded Logs Insights query, or the gap recorded as a fact when logging is off), **C3** Transit Gateway route analysis (`TransitGatewayRouteAnalyzer` — blackholes and overlapping CIDRs), **C4** Cost Explorer network spend over 30/60/90-day windows (`aws_cost.py`, one bounded call per window), and the **flagship C6** Reachability Analyzer (`ReachabilityAnalyzer` — real endpoint-to-endpoint reachability testing, naming the blocking component when a path fails). C2/C3/C4/C6 are capabilities the Azure network collector has no equivalent of; C1 closes the one depth gap CORE-F-01 identified. The depth collectors run from `AWSDiscovery._discover_region` behind `DiscoveryOptions.collect_surpass_depth` (default off, so existing discovery is unchanged), and a fault in any one degrades that capability with a warning without losing the region's topology. C6 is the only collector that creates a billable resource (a network-insights path + analysis per tested pair); it **always** tears both down in a `finally` block, tags them `Project=cna`, and the teardown is verified by tests on both the success and mid-analysis-error paths. New schema records on `AWSRegionTopology`/`AWSTopology`; new AWS reads (plus the bounded insights create/delete pair) added to `cna/modules/network/module.yaml`. Unit-tested with mocked boto3 (25 new tests across `test_aws_metrics.py` and `test_aws_network_depth.py`, plus 3 orchestration tests); not yet run against a live account (that is the AWS appliance's first-deploy work). The MCP/agent enrichment layer (C5) and the appliance scanner-role grant are follow-ups. Security assessment (Security Hub/GuardDuty/Config) was already present in `aws_security.py` and is unchanged.
- **Obsidian knowledge vault as a deliverable format** (`BUILD-02` phase 1; spec at `.kiro/specs/obsidian-second-brain/`). A new `ObsidianVaultRenderer` (`cna/report_engine/obsidian_vault.py`) turns a reviewed `FindingsReport` into an Obsidian vault — a folder of linked Markdown notes (one per finding, affected resource, recommendation and framework, plus a README entry note) that opens as a navigable knowledge graph and also reads as plain Markdown in any editor. Finding notes carry YAML front-matter (severity, cloud, domain, framework) and keep observed facts separate from recommendations (DD-002); cost figures keep their `[VERIFY]` marker; no secret is ever written. It is a new renderer in the existing pipeline — opt-in via `RenderOptions.render_obsidian` (default off), gated by the same `DD-009` review gate as every other format, recorded in the `DeliverableManifest` as `format="obsidian"`, and shipped as a `<engagement_id>_vault_<ts>.zip` the delivery portal uploads (`.zip` added to the portal's content-type map). The vault absorbs the former Phase E knowledge-transfer package: its README is the how-to-read guide and its `Frameworks/` notes are the framework links per finding (the `knowledge_transfer.py` stub now points at the renderer). 14 unit tests cover structure, front-matter, the observed/recommended split, the cost marker, a wiki-link audit, the zip, the pipeline manifest record, the review-gate block and write-isolation. The AI second-brain half of `BUILD-02` (retrieval from a per-customer vault) is designed but gated on a privacy review and not built. Core-only; no appliance change.

### Security
- **cosign `v3.1.3` → `v3.1.6` in all six pins, and Grype `v0.118.0` → `v0.122.1`.** cosign
  v3.1.6 fixes four advisories, and two of them are about the path this platform's deploy gate
  stands on. [GHSA-m887-h3mp-ww97](https://github.com/sigstore/cosign/security/advisories/GHSA-m887-h3mp-ww97):
  for an attestation in the legacy `sha256-<digest>.att` format — the format `cosign attest`
  writes here — cosign read the DSSE envelope with two different JSON decoders, one
  case-insensitive. An envelope carrying both `"payload"` and `"Payload"` is verified on one
  and type-checked and policy-checked on the other, so whoever can write to the registry can
  make `cosign verify-attestation --type slsaprovenance02` succeed over a predicate the signer
  never signed. The reporter's own proof of concept defeats a policy that pins
  `predicate.builder.id`, which is exactly what the appliances check, and it needs no key: one
  genuine DSSE envelope on the image is enough, and a plain `cosign sign` by this repository
  leaves one.
  [GHSA-vv3j-mww7-7h5p](https://github.com/sigstore/cosign/security/advisories/GHSA-vv3j-mww7-7h5p)
  is the same shape for RFC3161 timestamps on attestations. The other two
  ([GHSA-2x42-5f92-cm4x](https://github.com/sigstore/cosign/security/advisories/GHSA-2x42-5f92-cm4x),
  [GHSA-8984-84r5-8mvx](https://github.com/sigstore/cosign/security/advisories/GHSA-8984-84r5-8mvx))
  cover local OCI layouts and `cosign verify` accepting an image that the trusted identity had
  only attested, never signed; neither is reachable from these workflows, which verify remote
  digests and check the signature and the attestation separately.
  All six pins move together (contract item 5): `200-build-images.yml` and `390-scan-images.yml`
  here, `210-deploy.yml` and `220-fast-redeploy.yml` in each appliance. The appliance pull
  requests are linked to this one; a signature made by v3.1.3 verifies under v3.1.6, and that
  was not assumed — see the verification note below.
  **Grype `v0.118.0` → `v0.122.1`, which also repairs a drift that had already happened.**
  `GRYPE_VERSION` is pinned deliberately rather than left to the action's default, and is
  chosen to equal that default. Dependabot bumped `anchore/scan-action` from v7.4.2 to v7.4.3
  and cannot see `GRYPE_VERSION`, so the pin stayed at v0.118.0 while the action it runs
  through defaults to v0.122.1: the bundled installer and the release the action was asked to
  fetch disagreed, and nothing reported it. The comment in `390` claiming which action release
  the pin tracks is now asserted against the pin itself
  (`tests/unit/test_scan_workflow.py::TestScanner::test_the_action_version_the_grype_pin_claims_is_the_one_actually_pinned`),
  so the next bump of the action alone fails the build instead of drifting. v7.4.3 also removes
  a mutable `install.sh` reference from the action's own supply chain.
- **The migrator image ships production dependencies only** (`TODO.md` → T-716, board `CORE T-716`).
  The stage copied the builder's whole `node_modules`, so `eslint`, `typescript`, `vite`, `vitest`
  and every transitive `minimatch` / `brace-expansion` copy reached Docker Hub inside an image
  whose only job is `prisma migrate deploy` — and `390-scan-images` reported them. A new
  `prod-deps` stage in `apps/cna-web/Dockerfile` runs `npm ci --omit=dev --legacy-peer-deps`
  against the same lockfile, and the migrator copies that tree plus the builder's generated
  Prisma client. `prisma` moved from `devDependencies` to `dependencies` in
  `apps/cna-web/package.json` (and the lockfile was regenerated) because the entrypoint runs
  `node_modules/.bin/prisma`; nothing else moved, and the web runner stage still copies only
  `.prisma` and `@prisma`, so the CLI still never reaches the runtime image. Locally: 497 → 228
  installed packages, `node_modules` 1009.8 MB → 831.0 MB, image 1.57 GB → 1.34 GB, no
  `minimatch` anywhere in the tree, Prisma CLI 6.19.3 still resolves, and the entrypoint applied
  all 16 migrations to a real PostgreSQL 16 and then re-ran as a no-op. Note for reviewers:
  `200`'s `npm audit --omit=dev` now covers the Prisma CLI tree, which is what the image actually
  ships.
- **The four application roles are now enforced** (`CORE ARCH-04`, issue #194). `UserRole`
  (`ANALYST`, `REVIEWER`, `CLIENT`, `ADMIN`) existed on both `User` and `EngagementMember` since the
  first schema, but outside three hand-written platform-`ADMIN` checks (admin AI engine, admin
  updates, engagement teardown) every server action, route handler and page authorized on *"an
  `EngagementMember` row exists"* and never read either role column. A member holding the read-only
  `CLIENT` role could add cloud credentials, start discovery against them, run AI analysis, upload
  and delete documents, edit diagrams, generate and **publish** deliverables, publish the client
  portal, export raw discovery CSVs, query the AI copilot over unpublished findings, and read every
  findings/inventory/report/presentation page. The reported scope was credentials and discovery; the
  audit found the gap was wider — it covered the whole engagement surface, pages included.
  The decision now lives in one declarative table (`apps/cna-web/lib/authz.ts`): ten capabilities
  mapped to roles, typed `Record<Capability, readonly UserRole[]>` so a capability added without a
  policy entry is a compile error, and `roleCan` refuses an unknown or absent role rather than
  defaulting open. No call site names a role; each names the capability it needs.
  `apps/cna-web/lib/engagement-authz.ts` is the single choke point: `authorizeEngagement` resolves
  the caller's membership, elevates a platform `ADMIN`, and returns a discriminated union whose
  identity fields are unreachable until the caller narrows on `ok`; `requireEngagement` is the
  server-component form and answers `notFound()`. Applied to 24 server actions, 4 API routes, 20
  engagement pages and 2 layouts. `CLIENT` now holds `engagement:read` alone — the engagement
  overview plus **published** deliverables, with `/api/deliverables/[id]` refusing an unpublished
  one. `REVIEWER` is a superset of `ANALYST` plus `deliverable:publish` (see the rationale in
  `authz.ts`: the `REVIEW` stage sits after `ANALYSIS`, so a reviewer who cannot regenerate cannot
  act on their own review). Also closed: any signed-in user could create an engagement and take the
  `ADMIN` membership it grants its creator (now `engagement:create`, denied to `CLIENT`), and the
  Azure/AWS credential test probes were behind sign-in alone, letting any account validate stolen
  credentials at an unlimited rate under the appliance's egress identity (now `credential:manage`
  plus a rate limit). Covered by 272 new tests: the full capability×role vector table, every
  protected entry point against every role asserting denied roles reach no write, unauthenticated
  and non-member paths, and a structural guard that fails if an engagement page or layout ships
  without a gate — which caught one ungated layout during development. No schema change (both role
  columns already existed) and no migration. No appliance change: this touches none of the five
  core↔appliance contract items and adds no runtime environment variable. Verified by static
  analysis and the test suite only — nothing was exercised against a running application.
- **Break-glass login is rate-limited on a connection-derived client address per cloud, and fails
  closed** (`CORE T-712`, issue #168). `apps/cna-web/app/api/local-admin/route.ts` keyed its limiter
  on `x-azure-clientip` with a `"unknown"` fallback. Two defects, both on the most sensitive
  endpoint in the product. First, the header is Azure-specific, so on the AWS appliance it is absent
  and **every caller worldwide shared one bucket of 5 attempts per 15 minutes**. Second — found
  during review and confirmed against Microsoft's documentation — **`X-Azure-ClientIP` was never
  trustworthy even on Azure**: Front Door documents it as the client IP "picked from" an inbound
  `X-Forwarded-For` when the viewer sends one, and says plainly that it "can be arbitrarily
  overwritten by a user". The Azure path was therefore spoofable too, for a fresh bucket per request.
  A new pure module, `apps/cna-web/lib/trusted-client-ip.ts`, declares the trusted edge once per
  cloud and resolves it at runtime from `CNA_APPLIANCE_CLOUD`: **`X-Azure-SocketIP`** on Azure (the
  address of the TCP connection Front Door terminated; a comma, meaning two merged header instances,
  is refused rather than guessed), and `X-Forwarded-For` on AWS, where CloudFront appends the viewer
  address and the ALB then appends the CloudFront edge address, making the **second element from the
  right** the only trustworthy one. (`CloudFront-Viewer-Address` is *not* available: the distribution
  uses the `AllViewerExceptHostHeader` managed origin request policy, which adds no
  `CloudFront-Viewer-*` headers. The hop count is also tied to the ALB's default
  `routing.http.xff_header_processing.mode = append`; `preserve` would silently invert the
  selection, so that attribute is now a recorded core ↔ appliance dependency.) Addresses are
  validated with `node:net` rather than a regex, ports and IPv6 brackets stripped, IPv4-mapped IPv6
  unwrapped, and **IPv6 keyed per /64** — a single attacker routinely controls a whole /64, and
  per-address keying would have handed them 2^64 budgets. `CNA_APPLIANCE_CLOUD` is parsed strictly
  here instead of through `normalizeApplianceCloud`, whose silent default to `azure` is harmless for
  an AI engine but would be a bypass or a silent outage for this decision. When the edge cannot
  establish the address, the request falls into one of **two** tight shared buckets instead of a
  per-request free pass or a client-supplied header: `edge-absent` (3/hour) when the edge wrote
  nothing — an outage or misconfiguration, and the path a real operator takes — and `edge-rejected`
  (2/hour) when something arrived in the edge's slot that cannot be believed. They are separate
  because on Azure a viewer *can* reach the second state through Front Door: Microsoft documents
  Front Door as stripping only `X-FD-*` from viewer requests and as *appending* its own
  `X-Azure-SocketIP`, so a viewer who sends that header produces two merged instances, which the
  code refuses rather than guessing between. Sharing one bucket would have let anyone on the
  internet spend the emergency budget three requests an hour, forever, and deny break-glass. A
  successful login clears its key so an operator's typo does not keep eating the allowance.
  The shared in-memory limiter (`apps/cna-web/lib/rate-limit.ts`) is now **bounded and
  partitioned**: each action name gets its own map, each capped at 10,000 keys and denying rather
  than evicting at the cap (eviction would let a caller clear their own exhausted bucket); entries
  are swept against **their own** window, never the window of whoever triggered the sweep, so a
  60-second caller cannot clear a 1-hour break-glass bucket; the two fail-closed keys are marked
  `reserved` and exempt from the cap, so a flood of addresses can never make the emergency path
  itself unavailable, nor deny the authenticated server actions in
  `app/(dashboard)/engagements/` that share this limiter; and a timestamp left in the future by a
  backwards clock step is treated as expired rather than becoming immortal. The per-request 429 log
  line is replaced by one line per key per window on the transition into the limited state — one
  line per blocked request is log volume an attacker controls for free, but logging nothing would
  make the attack silent from the moment it starts working. The warn-level "failed login attempt"
  and "break-glass account in use" lines remain and now record `client` + `trustedEdge` instead of
  `ip`. 83 new unit tests across `apps/cna-web/lib/trusted-client-ip.test.ts` and
  `rate-limit.test.ts`. Core-only; no appliance change and **no schema change**. **Recorded, not fixed here:** the counter is still per-process, so
  every budget is multiplied by the replica count (a shared database-backed counter is a separate
  follow-up); the AWS hop reasoning holds only once the AWS appliance's in-flight ARCH-01 work
  restricts the ALB to CloudFront origin ranges, and fully only with a secret origin header enforced
  at the ALB — until then a caller reaching the ALB directly can still manufacture a two-element
  list, which a test pins deliberately; anyone able to reach the origin *directly* can still hold the
  `edge-absent` bucket at zero and so deny break-glass, which only an origin unreachable except
  through the edge can fix. Nothing was exercised behind a real CloudFront or Front Door: header
  trust is reasoned from documentation and Terraform, not observed.
  **[REVIEW REQUIRED]** three core ↔ appliance dependencies need the `CLAUDE.md` notification issues
  in both appliance repos: (1) **Azure** — a Front Door rules-engine rule deleting inbound
  `X-Azure-SocketIP` and `X-Azure-ClientIP` from viewer requests, the complete fix for the
  `edge-rejected` lockout; (2) **AWS** — pinning the ALB's
  `routing.http.xff_header_processing.mode` to `append`, since `preserve` would silently invert the
  element selection, plus ARCH-01 and the secret origin header; (3) **both** —
  `CNA_APPLIANCE_CLOUD` is now security-relevant to the web tier, not only an AI-engine selector.
  **[VERIFY]** whether Front Door replaces or appends alongside a viewer-supplied `X-Azure-SocketIP`
  is not confirmed; the code fails closed either way. **[REVIEW REQUIRED]** logging client addresses
  (IPv4 in full, IPv6 as a /64) to the appliance container log is a personal-data decision for a
  human to sign off against the CBTS Data Classification Policy.
- **Prepared: base-image CVEs from the 2026-11-12 `390` scan addressed at build time** (`TODO.md` → T-727).
  `cli` and `api`: CVE-2026-119170 in Python 3.14.10 (fixed in 3.14.11, which has no image) by the move to Python
  3.15.2 [VERIFY: no `390` run has scanned a 3.15.2 image yet, so that 3.15.2 is not affected is unconfirmed];
  CVE-2026-76844 and CVE-2026-85091 in `zlib1g` 1:1.3.dfsg+really1.3.1-1+b1 by the `apt-get upgrade` to
  1:1.3.dfsg+really1.3.1-1+deb13u1 from trixie-security. `web` and `migrator`: CRITICAL CVE-2026-4738 in `zlib`
  1.3.2-r1 by the `apk upgrade` to 1.4-r0 from Alpine v3.24/main. The package versions were seen in local builds
  only; the next `200` publish and the `390` scan after it are the proof for the published images.
- **`minimatch` 10.2.6 → 11.0.8 in the web tier's dev tree and the published `migrator` image** (Dependabot
  alert #74, GHSA-g3hv-75wg-m249 / CVE-2026-118764, MEDIUM; vulnerable `>=7.0.0 <11.0.1`). It is a dev dependency,
  but the `migrator` stage copies the builder's whole `node_modules`, so it shipped in that image too (`TODO.md`
  → T-716). `apps/cna-web/package.json` overrides `minimatch@^10` to `11.0.8`, in the style of the existing
  `brace-expansion` overrides; the lockfile adds its new dependency `@isaacs/nonrecursive-glob-match` 1.1.0 (dev).
  It reached the tree through `eslint` 10.14.0, `@eslint/config-array` and
  `@typescript-eslint/typescript-estree`. The `minimatch` 3.1.5 copy under the eslint plugins is outside this
  advisory's range and stays [VERIFY: the 2026-11-04 `390` scan also reported CVE-2026-118764 against 3.1.5;
  whether Grype keeps reporting it is unconfirmed until the next scan].
- **Prepared fail-closed BYO provider authorization.** Web and Python runtime paths
  require `CNA_BYO_AI_PROVIDERS` as a nonempty JSON array of unique `anthropic` /
  `openai` ids in `byo-api`, with a compatible default. Invalid configuration or
  disallowed providers are rejected before credential lookup/decryption, probing,
  or inference; deletion remains available. SaaS selection is unchanged. Paired
  regression coverage was added; Python execution remains dependency-blocked locally.
  Both appliances must inject the matching configuration before adopting these images.
  This authorizes app provider selection, not network egress; R-011/R-021 remain open.
- **Prepared Python runtime remediation for the fresh published-image finding** (`TODO.md` →
  T-719). Scan run `41787325861` found fixable CRITICAL `CVE-2026-115557` in Python 3.14.9
  in CLI/API/worker. All Python stages now pin the verified official Python 3.14.10-slim
  index digest, with a static shared-base regression. Published images have not been rebuilt
  or rescanned; the source update is not an image-level clean-scan claim.
- **Credential ciphertext parsing rejects malformed encodings.** The web AES-256-GCM helper
  validates canonical Base64 and requires the 12-byte IV and 16-byte tag shared with Python.
  The ciphertext format and key remain unchanged; key rotation still requires T-707.
- **API request bodies are capped at 1 MiB** (`TODO.md` → T-717). A pure-ASGI middleware rejects
  oversized declared and chunked bodies with 413 before they reach a route.
- **Customer-controlled draw.io labels are escaped for HTML and XML** (`TODO.md` → T-713,
  SEC-006). Cell and edge labels keep hostile markup as text while preserving intentional line
  breaks.
- **cna-api requires a shared bearer token, and its images fail fast when unconfigured** (v1.0 productization review, findings SEC-001 / ARCH-002 / PY-001 / IMG-011). The API had no authentication and relied on network placement; the AWS appliance's internet-facing load balancer then routed `/reports/*`, `/chat` and `/metrics` to it. Every request except the probes `/health` and `/ready` now needs `Authorization: Bearer <CNA_API_TOKEN>` (compared as bytes with `hmac.compare_digest`; a hostile header is a 401, never a 500; the token is never logged). In appliance mode (`CNA_APPLIANCE_CLOUD` set) a missing `DATABASE_URL` or `CNA_API_TOKEN` is a `SystemExit` naming the variable instead of a green revision that silently discards every write; local development without either keeps working with one warning. `GET /ready` runs `SELECT 1` (200 / 503, no driver text) for readiness and startup probes; `/health` stays a pure liveness probe and reports the package version from `importlib.metadata`. The web tier sends the header on every internal call through one helper (`apps/cna-web/lib/api-client.ts`). Both appliances generate the token in Terraform and inject it into the api and web containers — **apply the appliance release before `230` rolls these images**, or the api will refuse to start. New runtime-contract variables: `CNA_API_TOKEN` (secret, both containers) and optional `CNA_STALE_JOB_MINUTES`.
- **Server actions authorise on the target row, not on the form field** (SEC-002 / SEC-003 / ARCH-006). Deleting a cloud credential (and its findings), deleting or publishing a deliverable, and deleting a document checked the caller's membership against the caller-supplied engagement id but never compared it with the row's, so any analyst could act on another customer's data; every such mutation is now scoped by `{ id, engagementId }` behind a `findFirst` guard. The exported, unauthenticated `getDecryptedCredential` (returned a plaintext service-principal secret for a caller-supplied user id) and the destructive `cleanupExpiredDeliverables` are removed from the `"use server"` modules. Deleting an engagement requires the ADMIN membership role or a platform ADMIN.
- **Request bodies no longer leak into error paths** (PY-011). Pydantic 422 responses omit the `input`/`ctx` fields (the discovery-start body carries plaintext cloud secrets), the two discovery failure paths route `errorMessage` through `sanitize_downstream_error`, and the web's discovery action stops persisting raw API response bodies into `DiscoveryJob.errorMessage`.
- **Markdown deliverables served as HTML carry a Content-Security-Policy and safe links** (SEC-005). `default-src 'none'` with a per-response script nonce (the print button's inline handler became a nonce'd listener), an href allow-list (`http`, `https`, `mailto`, `tel`, relative, anchor — obfuscated `java\tscript:` included), `rel="noopener noreferrer"`, and full attribute escaping (`"`/`'` as well as `&<>`).
- **Images are built and signed before any tag moves** (IMG-001 / RELEASE-002). `200-build-images` pushed `*-sha-<7>` and `*-latest` before anything had checked the image, so a bad image was already what `210`, `220`, `350` and `360` fall back to. Every image is now pushed by digest only and tagged in a `tag-images` job (main only) only after all five were built and signed; the inline Docker Scout gate this entry first introduced was removed again (see Changed, `TODO.md` → T-719); `latest-build.json` gains an additive `digests{}` (`docker.io/<ns>/cna@sha256:…`) next to `images{}` so the appliances can move to deploy-by-digest (`TODO.md` → T-701). Jobs carry minimal `permissions:`; `cancel-in-progress` is off so a cancelled run cannot leave a half-tagged set. Dependabot's docker ecosystem covers all four Dockerfiles.
- **Every published image is signed and carries verifiable provenance** (`TODO.md` → T-703, findings RELEASE-003 / IMG-012). `200-build-images` emitted BuildKit SBOM/provenance attestations that nothing signed or verified, so a tag re-pointed on Docker Hub or an image pushed with the registry credential from anywhere else would have deployed. Each digest that is built (and, for web, passes the smoke test) is now signed with cosign — keyless, under the workflow's own OIDC identity, recorded in the Sigstore transparency log, no key material anywhere — and BuildKit's SLSA v0.2 provenance is re-attached as a cosign attestation whose `builder.id` is asserted to be this run (`scripts/ci/sign_image.sh`). The build jobs gain `id-token: write` and nothing else. Both appliances verify signature, attestation subject and builder against their `IMAGE_SIGNING_IDENTITY` variable before every `210` plan and `220` redeploy; `CLAUDE.md` records the contract (item 5). Keyless signing publishes the repository and workflow name to the public transparency log; nothing else leaves the run. cosign stores the signature and attestation as OCI referrers of the digest (a `sha256-<digest>` index tag where the registry lacks the Referrers API), which `370-registry-cleanup`'s component patterns never match; pruning the ones orphaned by `370` is `TODO.md` → T-718.
- **Python images install a hash-checked lockfile and no longer self-upgrade at build time** (`TODO.md` → T-702, findings PY-020 / IMG-004). `uv.lock` pins the whole resolution (145 packages, universal markers, sha256 per wheel); the CLI, API and worker Dockerfiles export their set from it with `uv export --locked` — which fails the build the moment `pyproject.toml` and the lock disagree — and install with `uv pip install --require-hashes --no-deps`, so an immutable `sha-<7>` image is now reproducible from its commit instead of being whatever PyPI resolved that day (the `openai>=2.45` floor resolved to a different 3.x on different days; it is now one reviewed version until the lock is regenerated). The `cna` wheel is built with `--no-build-isolation` against a hash-checked `build` dependency group (setuptools/wheel), and the worker's two Azure SDKs come from a `worker` group in the same lock instead of an unpinned `pip install`. uv comes from a digest-pinned `FROM ghcr.io/astral-sh/uv:0.12.21 AS uv` stage (a `FROM` line so Dependabot bumps it) and is copied into the builder stage only; the API image no longer needs `gcc`/`libpq-dev` because every wheel is prebuilt for cp314. `apt-get -y upgrade` and `apk upgrade` are removed from every final stage and the `python:3.14-slim` / `node:24-alpine` digests are refreshed — Dependabot's docker ecosystem keeps them current, so a Docker Scout finding on a base-image package is fixed by the digest bump, never by a rebuild that changes the image. `300 · Test Codebase` gains a **Python Lockfile Consistency** job (`uv lock --check` plus a real, hash-verified install of the cli / api / worker / build sets into a throwaway prefix on Python 3.14), `pip-audit` audits the locked export (every extra, `--strict`, zero advisories today), Dependabot's Python ecosystem becomes `uv` so its PRs move `pyproject.toml` and `uv.lock` together, and `detect-secrets` / `check-added-large-files` exclude the lock. Local `pip install -e .[dev]` is unchanged; run `uv lock` after editing a dependency. (Reversed for shipped final stages by T-727; see Changed.)
- **Web dependency advisories closed.** Next.js 16.3.1 → 16.3.6 (GHSA-p293-qw3h-jr36, GHSA-2xp9-vwfh-vxw4 — unauthenticated RCE paths), `sharp` ≥ 0.35.4 (GHSA-rgj7-g3m4-5g8c), `browserslist` ≥ 4.29 and `baseline-browser-mapping` ≥ 2.11 overrides; `npm audit` reports zero advisories. `vite` is declared as a devDependency because vitest 5 lists it only as a peer and `npm install --legacy-peer-deps` (the web Dockerfile's mode) dropped it.
- **The migrator image no longer runs as root** (IMG-002). It executed `prisma migrate deploy` as uid 0 with the database-owner connection string; it now runs as uid 1001 through `prisma/migrate.sh`. The web runner's `HEALTHCHECK` probes `/api/health` instead of rendering `/` (IMG-009), and `apps/cna-web/.dockerignore` fences the build context.

### Fixed
- **The retry layer now retries the errors the SDKs actually raise, and every timeout budget fits
  inside the caller that is waiting** (`CORE T-715`, issue #170). Five defects, each confirmed by
  running the code at base before changing it. (1) `with_retry` caught only `CNARateLimitError`,
  which nothing in the codebase raises — every call site wraps a raw boto3/Azure call that throws
  `ClientError` / `HttpResponseError`, so a real throttle was never retried. `classify_transient`
  now splits transients into **rejected** (the service refused before acting: throttling, HTTP 429,
  connect-phase failures), always retried, and **ambiguous** (may already have been applied: any
  5xx, read timeouts, mid-flight resets), retried only where the caller declares idempotence;
  three billable non-idempotent sites (`create_network_insights_path`,
  `start_network_insights_analysis`, `logs.start_query`) now pass `idempotent=False`. (2) The
  Bedrock client took no botocore `Config`, so it used library defaults; it now takes explicit
  connect/read timeouts and attempt counts from declared constants, never call-site literals.
  (3) The AI path budgeted 60s × 3 attempts + 5s backoff = **185s** against the web's
  `AbortSignal.timeout(90_000)`, so a retry storm always outlived the caller. It is now one
  84s wall-clock deadline that attempts *share* — retries shrink rather than multiply — with an
  import-time guard rejecting a configuration that cannot fit, and a test that reads the `90_000`
  literal out of all three `.ts` call sites so raising one side alone fails. (4) The draw.io export
  timeout did not merely orphan Electron: the surviving grandchild held the stdout pipes, so
  `subprocess.run`'s post-kill `communicate()` blocked and the call **never returned**. The child
  now runs in its own process group and the whole tree is killed. (5) Two `mkdtemp` directories
  were never removed, and a `NamedTemporaryFile(delete=False)` leaked on every failed PDF render;
  all three clean up from `finally`. 82 new tests; coverage 82.39% → 83.22%. The POSIX `killpg`
  branch of (4) is exercised by no test on a Windows developer machine and is unverified in the
  Linux container images.
- **`.env.example` matches the variables the code actually reads, and a test keeps it that way**
  (`TODO.md` → T-711). `CLAUDE.md` makes `.env.example` the authoritative inventory of the runtime
  environment contract, so what it omits or misnames the appliances do not inject. Eight variables
  the shipped code reads were undocumented: `CREDENTIAL_ENCRYPTION_KEY` (named in prose only — the
  GitHub secret is `CNA_CREDENTIAL_ENCRYPTION_KEY`, the container variable is not prefixed),
  `CNA_STORAGE_BUCKET` (the AWS half of the storage contract, read by `lib/storage.ts`),
  `CNA_API_INTERNAL_URL` (documented only in `apps/cna-web/.env.example`), `LOCAL_ADMIN_PASSWORD`,
  `CNA_AWS_ROLE_ARN`, `CNA_AWS_EXTERNAL_ID`, `CNA_DRAWIO_MCP_TIMEOUT` and `AWS_REGION`.
  `AZURE_STORAGE_CONTAINER_ENGAGEMENTS` documented `engagements`, while the Azure appliance injects
  and `lib/storage.ts` expects `raw-artifacts`. Two entries were not runtime variables at all and
  became comments: `CNA_PUBLISH_BUCKET` (`cna publish --cloud aws` takes `--bucket`; the name is a
  GitHub Actions secret for the AWS appliance's workflow 320) and `CNA_VERSION` (a Docker build
  argument; the API reports package metadata). `APPLICATIONINSIGHTS_CONNECTION_STRING` stays
  documented because the Azure appliance injects it, but no telemetry exporter in this repository
  consumes it — a standing follow-up, now recorded in the guard. The web app's own `.env.example`
  gains `CNA_API_TOKEN` and `CREDENTIAL_ENCRYPTION_KEY`. Every change documents a variable the
  appliances already inject under the name they already use; nothing new has to be injected, so the
  core ↔ appliance contract is unchanged. New `tests/unit/test_env_inventory.py` fails when the
  code reads a variable the inventory omits, when the inventory documents one nothing reads, or
  when the web file drifts from the root one. It scans shipped source only (no test files, vendored
  agent directories, `node_modules` or build output) and resolves indirect reads — a name held in a
  string constant, a helper that takes the name or the whole `Mapping`, a computed `process.env[x]`
  — through short named lists; an indirection it cannot resolve is reported and fails the test
  instead of being skipped. Its exceptions (runtime-supplied, dependency-read, injected-but-unread)
  are commented allow-lists that are themselves checked for stale entries, and its own fixtures pin
  both the forms it must catch and the forms it must report.
- **Dependabot is configured to move the python base in one pull request across both Python Dockerfiles**
  (2026-11-12; unverified until its next docker run). PRs #122 and #123 bumped the python digest one directory
  at a time, and each failed `tests/unit/test_image_base_pins.py`, which requires one shared digest.
  `.github/dependabot.yml` gains a `python-base` group (`group-by: dependency-name`) ahead of
  `docker-minor-patch`; the rule that keeps Python minors manual stays, and its comment now says how to move to
  3.16.
- **`uv.lock` moves `httptools` 0.8.0 → 0.9.0, `markupsafe` 3.0.3 → 3.0.4 and `uvloop` 0.22.1 → 0.23.0**, their
  first releases with cp315 wheels (`uv lock --upgrade-package`, uv 0.13.7; no other package moved).
- **`oauthlib` 4.0.0 to 4.0.1 in `uv.lock`** (`300` pip-audit, 2026-11-05). `pip-audit` began failing on
  CVE-2026-49272 in `oauthlib` 4.0.0, fixed in 4.0.1; `main` passed the same check hours earlier, so the
  advisory is new. Bumped with `uv lock --upgrade-package oauthlib` (uv 0.13.7, three lines, lock
  `revision` unchanged).
- **Python images move to the `python:3.14.10-slim` digest that carries `apt` 3.0.4**
  (`390` run #16, 2026-11-05). `390 · Scan Published Images` failed the `cli`, `api` and `worker`
  images on HIGH `CVE-2026-109518` in `apt` and `libapt-pkg7.0` 3.0.3 (fixed in 3.0.4, DSA-6607-1).
  The digest moves from `sha256:930e1abb…` to `sha256:af8a5aa1…` in all eight Python `FROM` lines,
  the same change Dependabot's digest bump makes. The tag stays 3.14.10. The package versions were
  checked in the image's amd64 layer; `390` after the rebuild is the confirmation.
- **`200 · Build Container Images` failed on main after Dependabot PR #104** (run #63,
  2026-11-05). The `docker-minor-patch` group moved all eight Python stages (root, `cna-api`,
  `cna-worker`) from `python:3.14.10-slim` to `python:3.15.0-slim`. `uv.lock` has no cp315 wheels
  for markupsafe, httptools, numpy, contourpy, uvloop or pyyaml, so the hash-pinned install fell
  back to sdists in the compiler-less slim builder. Reverted to `3.14.10-slim@sha256:930e1abb…`,
  which keeps the CVE-2026-115557 fix (T-719); uv stays at 0.13.7. Dependabot now ignores
  semver-minor/major updates of the `python` image, so an interpreter upgrade is made by hand with
  the CI `python-version` and a lock that carries wheels for it; patch updates still arrive.
- **“Generate All Assessments” now runs asynchronously** (`TODO.md` → T-417). All five report
  rows are created atomically as `RUNNING`, dispatched via `after()`, and polled individually;
  each background job marks its row completed or failed.
- **cna-api's blocking handlers no longer run on the event loop** (`TODO.md` → T-705, finding PY-003). `test_connection`, `test_connection_aws` and `start_discovery` performed blocking Azure/AWS SDK and database calls inside `async def`, stalling every concurrent request and the liveness probe for the duration. They are plain `def` now, which FastAPI runs in its threadpool. A new test pins them as sync and guards every route the repository defines (included routers walked, coverage asserted against the OpenAPI path set): an `async def` endpoint that awaits nothing fails the suite.
- **cna-api no longer leaks a database connection per call** (`TODO.md` → T-704, finding PY-002). Every query opened a fresh `psycopg2` connection and left it to the garbage collector; a discovery job's `_log()` opened one per progress line. New `apps/cna-api/db.py` owns one bounded `ThreadedConnectionPool` per process and every `_get_db()` in `main.py` and the routers now yields a pooled connection with psycopg2's `with conn:` semantics (commit on clean exit, rollback on exception), returned to the pool in every case and discarded if the server closed it. The pool is created lazily and closed on shutdown. A request that cannot get a connection within `CNA_DB_POOL_TIMEOUT_SECONDS` (default 10) out of `CNA_DB_POOL_MAX` (default 10) answers 503 with `Retry-After` (new `Outcome.UNAVAILABLE`) instead of piling another connection onto Postgres. Both variables are optional (`.env.example`); no appliance change.
- **Discovery jobs can no longer stay `RUNNING` forever** (DATA-003 / REL-001). Every progress line already bumps `DiscoveryJob.updatedAt`, so it serves as a heartbeat: a job whose heartbeat is older than `CNA_STALE_JOB_MINUTES` (default 30) is reaped to `FAILED` with an actionable message — scoped to the polled job in `GET /discovery/jobs/{id}` and across all `RUNNING` rows at API startup. The durable-queue design remains `TODO.md` → T-706.
- **Deleting an engagement, a document or a portal deliverable removes its blobs** (DATA-001) — every `blobPath` and the `portal-<engagementId>` container (new `deleteContainer` in `lib/blob.ts`) — instead of leaving customer data in storage.
- **Indexes on the hottest query path** (DATA-002): migration `20260923000016_engagement_indexes` adds `engagementId` indexes on `Finding`, `DiscoveryJob`, `Deliverable` and `IngestedDocument`.
- **The API image no longer drifts from the package** (PY-021 / IMG-010). A new `api` extra in `pyproject.toml` (fastapi, uvicorn, psycopg2-binary, the three azure-mgmt packages the API exercises) replaces the 20-entry hand-written pip list and its `--no-deps` install; the image gains the native libraries WeasyPrint and graphviz need explicitly, and the four PDF/PNG fallbacks catch `OSError` as well as `ImportError` so a missing native library degrades instead of raising.
- **The API is actually tested in CI** (TEST-001). `300-test-codebase` installed `.[dev,enrichment]` without fastapi, so the only tests that execute `apps/` were silently skipped; it now installs `.[dev,enrichment,api]`, `--cov=apps` joins the 80 % gate (81.8 % combined), and 19 new TestClient tests pin the auth matrix, the startup matrix, `/ready`, the 422 redaction and the reaper SQL.
- **Accessibility** (UI-001 / UI-003 / UI-004 / UI-005). Section labels move to tokens that pass WCAG AA in both themes; credential-form, local-admin and chat inputs get programmatic labels; a branded `not-found` page replaces the default 404; the service-principal help modal gains dark-mode variants.

### Changed
- **The CLI and API images move to Python 3.15, and every shipped image applies its distro security updates again**
  (`TODO.md` → T-726, T-727, 2026-11-12). **Python:** all six Python `FROM` lines (builder, drawio-fetch and final in
  `Dockerfile` and `apps/cna-api/Dockerfile`) move from `python:3.14.10-slim@sha256:af8a5aa1…` to
  `python:3.15.2-slim-trixie@sha256:65a65fc7…` (Python 3.15.2, Debian 13.7); the tag now names the Debian release, and
  `tests/unit/test_image_base_pins.py` requires that and a floor of 3.15.2. PyYAML 6.0.3 has no cp315 wheel
  ([yaml/pyyaml#951](https://github.com/yaml/pyyaml/issues/951)), so both builders install the hash-checked `build`
  group first and build PyYAML from its hash-checked source archive as plain Python
  (`PYYAML_FORCE_LIBYAML=0 … --no-build-isolation-package pyyaml`; nothing here imports `yaml.CLoader`). Every
  `python-version` in `300-test-codebase.yml` moves to 3.15, and its unit-test job is renamed
  `Unit Tests (Python 3.15)`: `main` has no ruleset and no classic protection (`protected: false`, read 2026-11-12),
  so the rename breaks no required check. The `Python Lockfile Consistency` job installs the build group first and
  keeps `--only-binary :all:` for every package except PyYAML (`--no-binary pyyaml`). **Distro upgrades (policy
  change, reverses T-702's rule):** the shipped final stages run `apt-get upgrade` (Python images, with retries off
  and `--error-on=any`) or `apk upgrade --no-cache` (web `migrator` and `runner`) in a `RUN` that names the new
  `PUBLISH_CACHE_BUST` build argument, which every image build in `200-build-images.yml` (all three `build-args`
  blocks) and in `300` (the CLI smoke build and the pull-request image builds) sets per run
  (`${{ github.run_id }}-${{ github.run_attempt }}`), so the Actions cache never replays an older upgrade result; that
  also rebuilds every later layer of those stages on each run (longer builds, more cache churn). The root image's
  draw.io install is folded into the same `RUN`, so every apt-get in a shipped stage runs with retries off. Two builds
  of one commit can now differ in their distro packages; the controls are `390-scan-images` and the new
  `tests/unit/test_image_security_upgrade.py`, which also fails if a stage is appended after `final` or a workflow
  builds a stage it does not check. The root and API final stages are now named `final` (still the last stage; no
  build target changes). Image names, tags, the catalog, signing, users, ports and settings are unchanged (contract
  items 1–5 untouched).
- **`300 · Test Codebase` builds all four non-CLI images on pull requests** (`TODO.md` → T-724). New
  job `docker-build-images` ("Docker Build Image (api|worker|web|migrator)") builds api, worker, web and
  migrator from the same contexts, files and targets as `200`, with no registry login, no push and no
  signing, and fails if an image runs as root. Until now only the CLI image was built before merge, so a
  base-image or dependency change that broke one of the others reached `main` first. It runs on pull
  requests and manual dispatch; a push to `main` is built by `200`. (The worker leg was removed again
  before release by R-016; see Removed.)
- **`300 · Test Codebase` lockfile job checks the interpreter the images ship.** It read
  neither the Dockerfiles' Python nor their uv release (it hard-coded 3.14 and uv 0.12.21 against
  the images' 0.13.7) and ran on a runner with a C compiler, so PR #104 could not fail it. It now
  reads `python:<major.minor>` and the `astral-sh/uv` release from the three Python Dockerfiles,
  fails when they disagree with each other or with any hard-coded `python-version` in the
  workflow, and installs every set with `--only-binary :all:` so a missing wheel fails on the PR
  as it does in the image (PyYAML excepted since T-726). Verified locally: on 3.15 the `cli` and `api` sets fail (no
  markupsafe/httptools wheels); on 3.14 all four sets install; unit suite 1,421 passed.
- **Prepared publisher race/retry controls and client installation guidance** (`TODO.md` →
  T-722). `200-build-images` checks the current source SHA before tags and manifest publication,
  applies immutable tags before floating tags, and bounds tag retries. Registry behavior remains
  unverified locally. The README separates client deploy/runtime identities from upstream signing
  identity, identifies secret/state handling and single-client isolation, and documents BYO
  credential lifecycle and the remaining security/rotation gates.
- **The backlog loop is a named workflow.** `.claude/orchestration/workflows.md` gains **W12 — Backlog item to reviewed pull request** (select → spec → specialist implements → a *different* agent verifies adversarially → fold → declared checks → record → draft PR, with gates and a verifier-selection table), `handoffs.md` gains the *implementer → verifier* and *verifier → implementer* envelopes, `routing.md` routes "work the next backlog item" to it, and a thin trigger skill `work-backlog-item` fixes the entry conditions and the stopping point. `CLAUDE.md` declares this repository's definition of done (the exact check commands) and the never-list; both appliances point at the same workflow. The pack stays project-neutral; the project facts live in each `CLAUDE.md`.
- **`200-build-images` and `390-scan-images` log in to Docker Hub with keyless OIDC; Docker Scout left the build path.** No `DOCKERHUB_TOKEN` is stored: each job exchanges its GitHub OIDC token (`DOCKERHUB_OIDC_CONNECTIONID` variable, `id-token: write`) for a Docker Hub token scoped to `<ns>/cna`. A Buildx-scoped login (`scope: …@push`) covers the builds; an unscoped login after the last build covers cosign and the web smoke test's `docker run`, which cannot see Buildx-scoped credentials; `DOCKERHUB_OIDC_EXPIREIN=3600` outlasts the 5-minute default that expired mid-job. Docker Scout's backend rejects that identity ("not entitled"), so `200` no longer scans: a published digest is signed and attested, **not CVE-checked** by `200`; `390-scan-images` (next entry) is the CVE check (`TODO.md` → T-719). BuildKit ≥ 0.28 emits SLSA v1 provenance by default; every build step pins `version=v0.2` so the `slsaprovenance02` contract the appliances verify is unchanged (T-720). A `workflow_dispatch` of `200` from a branch builds, pushes by digest and signs but never tags, writes the manifest or notifies the appliances (T-721). `notify-appliances` now reports missing or unusable `GH_APP_ID` / `GH_APP_PRIVATE_KEY` as a warning and skips the dispatch (the appliances poll the manifest) instead of failing the run after the images were tagged; the manifest push retries when `main` moves; the CLI image's immutable tag is `sha-<7>` again (it had no prefix, contradicting the contract and the manifest); `310-release-version` uses the same keyless login instead of the removed `DOCKERHUB_TOKEN`. `370-registry-cleanup` skips its weekly schedule until `DOCKERHUB_PERSONAL_USERNAME` and `DOCKERHUB_PERSONAL_TOKEN` exist (org-scoped tokens, including the OIDC one, cannot delete Hub tags), instead of failing every Monday; a manual dispatch still fails loudly.
- **`390-scout-scan` is now `390-scan-images`: a working Grype vulnerability scan of every published digest** (`TODO.md` → T-719). The weekly, non-blocking Docker Scout reporter could never work with the keyless Docker Hub identity ("not entitled to use Docker Scout") and had never run, so once `200` stopped scanning nothing checked a published image. It now scans exactly what the appliances deploy, the `digests{}` of `.deployment-catalog/latest-build.json` on main (`scripts/ci/resolve_scan_targets.py` validates every reference against `docker.io/<namespace>/cna@sha256:<64>` and treats the pre-first-publish placeholder as nothing to scan: a warned skip on the weekly schedule, a failure when a `200` run or a dispatch expected a scan). It runs after each successful main run of `200` (`workflow_run`; a branch dispatch of `200` publishes nothing and is never scanned), weekly on Mondays 07:00 UTC as a freshness backstop, and on demand. Anchore Grype runs through `anchore/scan-action`, so it needs no Docker entitlement and no stored credential: the same keyless OIDC login as `200`, unscoped so that Grype and cosign can read it. A fixable HIGH or CRITICAL finding fails the job; everything else is reported. `scripts/ci/grype_report.py` computes the verdict from the full JSON report and writes a per-image job summary (severity counts, fixable against not, top findings with package, installed and fixed version, CVE id); an empty, missing or malformed report is an error, never a pass. A second pass over the same digest and the same vulnerability database produces the SARIF, which is uploaded to code scanning with one category per image, even when the policy step failed. Each digest's cosign signature and SLSA provenance are also re-verified against the identity the appliances trust (`scripts/ci/verify_published_image.py`), so a signing problem is red in the core (this does not run the appliances' own verify scripts, and the log records which attestation shape cosign printed); `COSIGN_VERSION` is now a fourth pin to bump with `200` and both appliances, and `GRYPE_VERSION` is pinned explicitly. `390` runs after `200` has published and tagged: it detects, it cannot stop a deploy. The job summary and logs of a public repository are world-readable, and they name unpatched packages in images the appliances run. A branch-only copy of it ran against the published digests on 2026-10-26 and found 15 fixable HIGH/CRITICAL findings in the `cli`, `api` and `worker` images (Python 3.14.7 and OpenSSL 3.5.7-1~deb13u2 in the pinned `python:3.14-slim` base), cleared by bumping that digest. The next `main` publish rebuilt them, and the first `main` scans (a dispatch and a run started by the `workflow_run` trigger itself) found 0 fixable HIGH or CRITICAL findings and uploaded SARIF to code scanning; only the weekly `schedule` trigger is still unexercised (`TODO.md` → T-719, T-723).
- `REVIEW.md` gains R-016 – R-022 (the review's human decisions) and `TODO.md` gains Phase 7, T-701 – T-716 (its open engineering follow-ups). The full findings register, agent ledger and release decision were delivered with the review.

### Added
- **AWS diagrams get their network services band** (`TODO.md` → T-418). `generate_vpc_topology` now draws transit gateways, Direct Connect connections, VPN gateways, Network Firewall and WAF web ACLs as a labelled band of `aws4` icons above the VPCs — the same band the VNet diagram draws for Azure, from a now cloud-neutral `_service_band_cells(title, groups, y)`. The floating "TGW layer" is gone; TGWs are in the band. Covered by `TestAwsServicesBand`.
- **`npm run lint` works again and the web tier is checked in CI** (`TODO.md` → T-419). `apps/cna-web/eslint.config.mjs` (eslint-config-next's flat config, `core-web-vitals` + `typescript`), `lint: eslint .`, ESLint pinned to 9.x (16.3.1's bundled `eslint-plugin-react` crashes under ESLint 10), and a `web` job in `300 · Test Codebase` running `npm ci`, `npm run lint`, `npm run typecheck` and `npm test`. The 24 errors the first run found are fixed at the source — typed `makeStyle` helpers, escaped JSX quotes, `router.push` instead of `window.location.assign`, a ref written in an effect rather than during render (`DrawioEmbed`), the clock read through a `useCoarseNow()` store (`lib/use-clock.ts`) instead of `Date.now()` in render, the sidebar's collapsed flag as a `useSyncExternalStore` over `localStorage`, and both deliverable-progress pollers as effect-owned timer chains (the interactive-assessment one also no longer leaves its spinner up forever when one progress read returns nothing).
- **Admin → Updates: each deployed appliance can see whether a newer image set exists.** Every image now carries the commit it was built from (`CNA_BUILD_SHA`, passed by `200-build-images.yml` as a build argument and exposed by cna-api's `/health` as `build_sha`). The web tier's new Updates page (`apps/cna-web/lib/image-update.ts`, rules in `image-update-rules.ts` with a vitest suite) resolves the newest published build from the registry's floating tag (`web-latest` → platform manifest → `org.opencontainers.image.revision` label) through the standard OCI distribution API, using the same pull-only registry credential the appliance already deploys with, and compares it with the running build. The answer is cached in-process for `CNA_IMAGE_UPDATE_CHECK_INTERVAL_MINUTES` (default 60; `0` disables the check) and an admin can force a re-check. The page explains how an update is applied — dev automatically through the appliance's `230-image-update`, prod through the `update-available` issue and a human `210-deploy` run — and links to those workflows when `CNA_APPLIANCE_REPO` is set. Every deployment checks on its own against its own registry; the core repository, the GitHub App and its private key are never involved, so the check works for any number of customer deployments without sharing a credential across them. Runtime contract additions (mirrored in both appliances' workload Terraform): `CNA_WEB_IMAGE`, `CNA_IMAGE_REGISTRY_USERNAME`, `CNA_IMAGE_REGISTRY_TOKEN` (secret-backed, reusing the pull credential the appliance already deploys with), `CNA_APPLIANCE_REPO`, optional `CNA_IMAGE_UPDATE_CHECK_INTERVAL_MINUTES` and `CNA_GITHUB_SERVER_URL`; inventory in `.env.example`, contract in `CLAUDE.md`.
- **Deploy-time AI mode with SaaS and bring-your-own engines.** Every deploy now selects `ai_mode` in the Run-workflow dialog: `saas` provisions the cloud-native engine (Azure OpenAI/Foundry on Azure, Amazon Bedrock on AWS) exactly as before, while `byo-api` provisions **no cloud AI resources** — for locations where Foundry or Bedrock are unavailable — and the app uses Anthropic Claude and/or OpenAI directly. The engine registry grows from one engine to four (`azure-openai`, `bedrock`, `anthropic`, `openai`); the selection rules are implemented once in the web tier (`apps/cna-web/lib/ai-engine-rules.ts`) and once in cna-api (`cna/ai_engine/chat_agent.py`) and pinned by a single shared vector table on both sides: saas uses the one engine for the appliance's cloud; byo-api uses the only configured key, or — with both keys present — the stored `ai.activeEngine`, then `CNA_AI_ENGINE_DEFAULT`, then `anthropic`, and a stored value from the other mode is skipped rather than fatal. The BYO API keys are **the only secrets entered in the app UI**: the admin AI Engine page gains per-provider Save/Clear key forms (each key is probed against the provider before it is persisted) and a segmented provider toggle that stays greyed out until *both* keys exist; keys are AES-256-GCM encrypted with the existing `lib/crypto.ts` into `AppSetting` rows, and `cna/core/credential_crypto.py` is the byte-compatible Python reader, verified against a Node-generated vector. Transports use the official SDKs (Anthropic Messages API, OpenAI chat completions, Bedrock Converse), with SDK retries disabled in Python so tenacity stays the single retry layer. Bedrock gains real application code for the first time — the AWS Terraform had granted `bedrock:InvokeModel` to nothing. Terraform mirrors all of this: `module "ai"`, the four Foundry role assignments and the Foundry private endpoint carry `count` (with `moved` blocks so a saas environment plans as in-place env updates, never a destroy/purge of the live Foundry account), the platform root opens firewall egress to `api.anthropic.com` / `api.openai.com` only in byo-api, all three apps receive the runtime contract (`CNA_AI_MODE`, `CNA_APPLIANCE_CLOUD`, `CNA_AI_ENGINE_DEFAULT`), cna-api receives `CREDENTIAL_ENCRYPTION_KEY` in byo-api, and `ai_engine_default` validates against `ai_mode`. With `CNA_AI_MODE` unset every tier behaves exactly as before. Validated with 51 Python and 22 web unit tests, `tsc`, a full `next build`, and `terraform validate` on all eight roots.
- **Core ↔ appliance topology.** This repository becomes the **core** — application code and image builds only — and two customer-facing appliance repositories ([Azure](https://github.com/saulpatino-cbts/Work-Cloud_Network_Azure_Appliance), [AWS](https://github.com/saulpatino-cbts/Work-Cloud_Network_AWS_Appliance)) deploy and operate the images, structurally identical to each other except for the enumerated cloud-specific parts. `200-build-images.yml` hands the build manifest to a new `notify-appliances` job that sends a `repository_dispatch` (`cna-image-published`, payload = `latest-build.json`) to every repository in the `APPLIANCE_REPOS` variable, scoped through the existing GitHub App; a failed dispatch is a warning because the appliances also poll the manifest. `211`/`212` gain a `workflow_call` trigger with the same contract as their dispatch inputs so an appliance can run a full release unattended, and the deployment manifest records `ai_mode`, `source_repo` and `source_manifest_run_id` so an image update never flips the AI mode. A root `CLAUDE.md` states the contract for AI coding agents; `README.md` gains a **Repository topology** section; the documentation-model guard allows `CLAUDE.md` alongside the four documents. The appliance trees are generated from this checkout by `scripts/appliance-kit/build.sh azure|aws` — templated `README.md` / `CLAUDE.md` / `CHANGELOG.md` / `REVIEW.md` / `TODO.md`, the shared `230-image-update` and `300-validate` workflows, the `update-available` issue template, the AWS fail-fast scaffolds, and the path rewrites that turn `providers/<cloud>` into `modules/` and `211`/`212` into `210-deploy` — and the result was validated the same way as the core (fmt, validate on four roots per cloud, docs guard, actionlint, detect-secrets). Migration steps for the repository owner and the eventual removal of `infra/terraform/` and the deploy workflows from the core are `TODO.md` → T-503 / T-504.
- The Diagram page now **creates** the drawing instead of handing the consultant a blank canvas. A "Generate from discovery" button builds a multi-page `.drawio` document from the topology already discovered and loads it into the embedded editor, ready to adjust. The engine to do this has existed since Phase B — `cna/diagram_engine/drawio_generator.py` and `cna.ai_engine.diagram_authoring.author_engagement_bundle` — but `author_engagement_bundle` had **zero callers**: its docstring says "the worker hooks it after analysis", and the worker is the run-once placeholder now superseded by `/publish`. A new `POST /diagrams/{engagement_id}/generate` router closes the seam, loading the latest topology per credential (so a multi-subscription engagement is not reduced to whichever job finished last, mirroring `getMergedTopologyJson`) and returning one document with a Context page plus a container page per scope, assembled by a new `merge_diagrams()` helper. The web action persists it through the same path the editor's Save button uses, so the generated diagram becomes the latest `NETWORK_DIAGRAM` document and the editor hydrates from it.
- **Azure icons in generated diagrams were never icons.** The shape catalog pinned styles of the form `shape=mxgraph.azure2.<name>`, but draw.io ships no `mxgraph.azure2` stencil namespace — those styles silently degrade to a plain blue rectangle. Verified by exporting both forms with the headless draw.io CLI and comparing the PNGs: the stencil form renders as blue boxes, the official `image=img/lib/azure2/<category>/<File>.svg` form renders real Azure icons. The Azure catalog is migrated to image paths and widened 15 → 26 entries (firewall, gateways, ExpressRoute, Virtual WAN, bastion, NAT, load balancer, app gateway, WAF policy, Front Door, Traffic Manager, private endpoint/link, private DNS, DNS private resolver, route table, network watcher, DDoS plan, public IP, NIC), each one probe-rendered rather than trusted. AWS was unaffected — the `aws4` stencil set is real — and is widened 9 → 23 entries, with four candidate names (`vpc_peering`, `vpc_router`, `carrier_gateway`, `egress_only_internet_gateway`) dropped after they probe-rendered as blank squares. All **four** enforcement points were carrying the same wrong assumption and are corrected together: `shape_catalog.py`, `lib/drawio-mcp/allow-list.ts`, the image-build filter `scripts/filter-shape-index.mjs`, and the CI guardrail `scripts/validate_shape_catalog.py` — which now rejects `shape=mxgraph.azure2.*` outright, with an error message naming the fix, so the blue-box regression cannot return unnoticed. The MCP shape index is regenerated from the catalogs (25 → 49 entries) so there is one source of truth.
- `generate_vnet_topology` now draws what discovery actually found. It rendered only VNets, subnets and peerings, leaving every firewall, gateway, bastion, NAT gateway, load balancer, app gateway, ExpressRoute circuit, private endpoint, private DNS zone and public IP off the page despite all of them being present in `AzureSubscriptionTopology`. They now render as a labelled "Network services" band of real Azure icons above the VNets, capped at four named icons per resource type with a "+N more" summary so a subscription with 200 private endpoints does not produce 200 icons. Subnets are coloured by their classified `subnet_type` instead of every subnet being painted with the private style — which had been hiding public exposure, the thing the diagram is most often read to check. A subscription with no discovered services lays out exactly as before.
- **Multi-line labels have never rendered in any diagram this generator produced.** Every style sets `html=1`, under which a raw newline collapses to a single space, so labels built as `name\nCIDR\nlocation` came out as one run-on line. Fixed at the two cell builders, with the break written as the `&lt;br&gt;` entity rather than a literal tag: `value` is an XML attribute, where a raw `<` is malformed and makes draw.io drop the cell *and its siblings* — the first attempt at this fix rendered an empty diagram, which is how the constraint was found. Long resource names are truncated so one 40-character private DNS zone cannot blow up the band.
- The client-portal publish story is real (`CNA-0.90-updates.md` §3 backlog: "the worker/publish story"). `POST /publish` — an honest 501 since the 0.9.0 API-hygiene pass — now publishes an engagement's published deliverables to an external, no-login client portal: it loads the `publishedAt` deliverables from Postgres, materializes their content (HTML or markdown, filename slugged from the title), uploads them to a **private per-engagement blob container** (`portal-{engagementId}`, SAS-only access) through the cna package's `AzureBlobDeployer`, renders the download portal `index.html` with `PortalGenerator`, and returns a TTL-capped user-delegation SAS portal URL built by `AccessManager` (7-day hard cap). DD-019 retention is enforced: the clock starts at the first publication and a publish past the 90-day window returns 410. **The signed URL is never persisted** — AccessManager's contract — so the API returns it exactly once; what is recorded is a new `PortalPublication` row (migration `20260828000015`) with cloud, storage location, deliverable count, TTL, and issued/expires timestamps. On the web, the Client Deliverables page gains a "Client portal" panel: publish/re-publish button (disabled until at least one deliverable is published), a one-time portal URL display with copy, and live/expired status from the latest publication record. `azure-storage-blob` joins the API image (imported lazily, so an older image still serves everything else). Proven end-to-end with the blob layer mocked and everything else real: the portal HTML renders with both entries, the per-engagement container and TTL flow through, the publication record is written, the 410 retention gate fires at day 91, and an engagement with nothing published gets a 409 with instructions. **The cna-worker question is settled by this**: `apps/cna-worker` was a run-once placeholder that stubbed exactly this job against a hardcoded `sample-engagement`; the API endpoint supersedes it, and the worker is now dead weight — its container, image build, and Terraform presence are candidates for retirement, left in place pending the repository owner's call (removing deployed infra is not a unilateral cleanup).
- AWS discovery now runs end-to-end through the web platform (`CNA-0.90-updates.md` §3 backlog: "AWS end-to-end", v1 scope — credentials → connection test → discovery → findings). The AWS tab in the connection form was a disabled "coming soon" stub and the API was Azure-only; now: **(web)** the credential form's AWS tab is real — management-account access key + secret (AES-256-GCM encrypted at rest, same scheme as the Azure SP secret), read-only role ARN with optional external ID, and a region filter — backed by new `addAwsCredential`/`testAwsConnection` server actions and two new `CloudCredential` columns (`awsAccessKeyId`, `awsSecretEnc`; migration `20260828000014_aws_credentials`). Both discovery-start actions now build platform-shaped payloads through one `buildStartPayload` helper, and the connections panel shows role/regions for AWS connections instead of a blank tenant. **(API)** `POST /discovery/start` gains a `platform` field dispatching to a new `_run_aws_discovery` background task, and `POST /discovery/test-connection-aws` validates the keys and proves the role assumes (sanitized errors, like its Azure sibling). Findings come from the cna package's tested `AnalysisEngine` AWS rules rather than a second bespoke rule set — the API's ~1,000 lines of `_check_*` helpers are Azure-shaped and stay Azure-only, as do the FinOps/BC-DR generators (typed `AzureTopology`). `boto3` is added to the API image. **(cna)** `DiscoveryOptions` accepts explicit `access_key_id`/`secret_access_key`/`session_token` — the CLI keeps using the ambient boto3 chain, but the API container runs outside AWS and has none. Verified: two new unit tests pin the explicit-vs-ambient session contract, and the full `_run_aws_discovery` path was driven with a mocked cloud — real AWS rules fire (default VPC, missing flow logs, world-open SSH → CRITICAL), traffic-direction tagging applies, findings land in the Prisma shape, and the job completes with `topologyJson`. Deliberately out of v1: the inventory/diagram/FinOps pages remain Azure-shaped (an AWS `topologyJson` is safely ignored there — findings, dashboards, copilot grounding, and reports all carry AWS content), and AWS FinOps/BC-DR signal generators.
- Installed the draw.io CLI into the API and CLI container images so encyclopedia diagrams actually render (`CNA-0.90-updates.md` §3 backlog, second item). The export pipeline (`cna/diagram_engine/export_pipeline.py`) has always degraded to XML-only output when the `drawio` binary is absent — and it was absent from every image, so the encyclopedia's current-state and future-state architecture diagram sections were silently omitted in every deployed environment, while the pipeline's own warning claimed the CLI was available "inside the Docker container". Both `Dockerfile` and `apps/cna-api/Dockerfile` now carry a `drawio-fetch` stage that downloads the pinned draw.io desktop 31.3.2 `.deb` and verifies its SHA-256 before it can reach the final image, which installs it with `xvfb`. Because draw.io desktop is an Electron app, three container realities have to be handled: it needs an X display even for `--export` (`xvfb-run -a`), its sandbox cannot start without a setuid helper or user namespaces (`--no-sandbox`), and it writes config under `$HOME`, which the API's nologin `cna` user does not have (fall back to `/tmp`). All three live in one wrapper script, `scripts/drawio-headless.sh`, installed as `/usr/local/bin/drawio` so `DiagramExporter`'s existing PATH probe finds it with no code change. A `drawio --version` build-time check proves the whole chain (deb dependencies, xvfb, wrapper) at image build rather than at first render. Verified end-to-end in a comparable Debian container, as root and as uid 1001: `DiagramExporter.export()` produces real SVG/PDF, and `generate_diagram_svgs()` returns both encyclopedia SVGs instead of `(None, None)`. Two `TestRealDrawioExport` tests exercise the real chain wherever the CLI is installed and skip in CI, where it is not.
- Implemented the eight missing `EngagementStore` read-side methods and wired the real CLI pipeline (`TODO.md` → T-412, closing the item). `load_aws_topology()` / `load_azure_topology()` reassemble the full topology from the per-region / per-subscription discovery checkpoints — the root models are never persisted, so the readers rebuild them, recovering the Azure tenant id from the first subscription checkpoint. `load_findings_report()` returns the validated model; `load_findings_report_json()` returns the stored file text verbatim, because DD-013 staleness checksums must hash the bytes on disk, not a re-serialisation. `load_deliverable_manifest()`, `write_access_record()` / `load_access_record()` (new `access_record.json` at the engagement root — metadata only, never the signed URL), and `get_delivery_date()` (the recorded publish's `issued_at`; `None` means the DD-019 retention clock has not started) complete the set. Every missing-file path raises `FileNotFoundError` with a "run X first" message — the exact exception type the CLI commands catch for their friendly errors. With the store complete, the five `NotImplementedError` scaffold guards on `cna analyze`, `cna report generate/preview`, and `cna publish run/status` are removed, and `cna/cli/main.py` now registers the real commands instead of the "Phase X: TODO" stubs (which are deleted): real `cna init` (creates the engagement via the store) and a new `cna review complete` (the DD-009 sign-off `cna report` demands: flips `review_complete` on the stored FindingsReport, marks findings human-reviewed, mirrors the flag onto `engagement.json`, and writes an operator-attributed audit event). `diagram` and `module` remain stubs — their engines have no CLI wiring yet. Covered by 13 read-side tests in `test_persistence.py` and a new 14-test `test_cli_pipeline.py` that drives the registered CLI end-to-end against a real store on `tmp_path` — init → seeded checkpoints → analyze → review gate → report → publish status — with no mocks and no network.
- Implemented the approved 0.9.0 polish plan (`CNA-0.90-updates.md` §3), covering the full web app and the API. **Theme repair (A):** the ~12 dark-only pages (all five presentation pages, report, connections, documents, findings, diagram, analysis, deliverables, client-deliverables, cloud-credentials) converted to proper dual-mode using the dashboard/FinOps idiom; the executive risk-gauge score now renders `currentColor` instead of white-on-white; chart grid/label colors moved to theme-aware CSS variables (`--chart-grid`/`--chart-text`); charts inherit Aeonik instead of forcing `sans-serif`; Copilot's nonexistent `text-warm-*` classes corrected to `text-warmgray-*`; the report cover logo swaps dark-teal/bright-teal SVGs per theme; off-brand blue retired from the submit button, spinner, help modal, auth error page, admin AI page, and global error page; the new-engagement form restyled from default Tailwind to the glass system. **Experience upgrades (B):** route-level glass skeleton `loading.tsx` for the dashboard group and engagement journey; `@tailwindcss/typography` installed so Copilot answers render structured; a shared `EmptyState` component (card + inline variants) replaced the drifted empty states; a demo-day runbook was produced as a session deliverable. **Behavioral hazards (C):** confirmation dialogs on the five previously one-click deletes (shared `ConfirmSubmitButton`); the Findings page no longer runs a destructive `deleteMany` dedupe on GET — the cleanup moved to a helper invoked when discovery starts, with a non-destructive in-memory display dedupe; six server actions and two raw mono dumps stopped echoing raw SDK/exception text (full errors now log server-side); generated deliverables get neutral "section pending review" text instead of embedded error messages; FinOps `[VERIFY]` tokens became a single dagger footnote; the dead Future-state toggle was removed; AWS "coming soon" copy softened. **API/Python hygiene (D):** `cna --version` reports the real project version via `importlib.metadata` (was hardcoded 1.0.0); `/intake` and `/publish` return honest 501s; error paths that returned HTTP 200 with an `error` body now use real status codes (422/404/502/503) with sanitized messages; a loud startup warning fires when `DATABASE_URL` is unset. Full Python suite green (705 passed); `next build` and `tsc --noEmit` clean.
- Brought `azure_discovery.py` from 22% to 85% coverage and removed the last `[tool.coverage.run] omit` entry, closing `TODO.md` → T-408. Both discovery orchestrators are now measured by the `fail_under = 80` gate — 1,569 statements that had never been covered by it, in the code T-403 called the highest-risk in the package. Package coverage went **up**, 84% → 87%, because both files landed above the package average; the 13-point shortfall the original estimate predicted assumed they stayed where they were. New tests cover the orchestrator's fault-isolation contract (one failing collector must not lose the subscription), the five phase-2 scans, every resource collector, and the Azure Monitor metrics group.
- Brought `aws_discovery.py` from 46% to 98% coverage and removed it from the `[tool.coverage.run] omit` list (`TODO.md` → T-408). It had been excluded on the stated premise that it "requires live AWS API calls against real tenants", which was false — its tests are fully mocked and make no network call — so the `fail_under = 80` gate had never measured 380 statements in what T-403 called the highest-risk code in the package. 46 new tests cover the collectors that had none. Total package coverage rises 84% → 87.5%, since the file now sits above the package average. `azure_discovery.py` received the same treatment (see the entry above): both discovery orchestrators are now measured by the gate.
- Expanded the Azure resource-provider registration check in `100-validate-prereqs.yml` from 2 namespaces to the 10 the Azure roots actually need (`TODO.md` → T-104). An unregistered provider does not fail the plan — it fails partway through apply, ~20 minutes in, leaving a half-provisioned environment; the check now turns that into a 30-second failure naming the exact `az provider register` command. `Microsoft.Cdn`, `Microsoft.CognitiveServices`, and `Microsoft.DBforPostgreSQL` are the notable additions, none of which is registered by default on a fresh subscription. The list is derived from the declared resource types and lives in one `REQUIRED_PROVIDERS` declaration rather than inline. `Registering` is now distinguished from `NotRegistered`, since advising a re-register on an in-flight registration is wrong. `Microsoft.AlertsManagement` is deliberately absent: the split refactor removed alerting entirely, so `REVIEW.md` → R-007 has been closed — it was asking the subscription owner for something no longer required.
- Implemented `EngagementStore.write_findings_report()` and `.write_deliverable_manifest()` (`TODO.md` → T-412). Both were already called — by `AnalysisEngine.run()` and `RenderPipeline.run()` respectively — against a class that did not define them, so each engine built a complete result and then died with `AttributeError` on its final statement. They write `reports/findings_report.json` and `reports/deliverable_manifest.json` through the existing `_atomic_write`, whose `default=str` covers the enums and datetimes `FindingsReport.model_dump()` leaves in place, and create `reports/` if a caller skipped `init()`. Filenames are class constants alongside the existing ones. The eight read-side methods are still missing, so the five scaffold CLI guards are unchanged; these two writers now pin down the on-disk layout those readers must match. Five tests against a real store on `tmp_path`.
- Declared ten previously-undeclared imports as a `[project.optional-dependencies] enrichment` extra (`TODO.md` → T-414): the eight Azure management SDKs plus `cairosvg` and `mcp`. They were imported lazily but declared nowhere, so a clean install could never activate Log Analytics diagnostics, alert counts, cost queries, private DNS and Compute enrichment, Defender posture, SVG→PNG export, or the MCP clients. An extra rather than core dependencies, matching the existing lazy-import behaviour. Bounds are verified against the code, not just latest-installable — `managementgroups` 2.x, `monitor` 7.x, and `costmanagement` 5.x each break an API this code calls, so upper bounds are set on all ten.
- Added `tests/unit/test_persistence.py` (`TODO.md` → T-410). `EngagementStore` had no test file, which is how three separate signature bugs survived a green suite — the rest of the suite mocks the store, and a `MagicMock` accepts any method name, keyword, or arity. Ten tests against a real store on `tmp_path`, covering init/save/load round-trips, audit events, and discovery checkpoints, with explicit guards that the two previously-wrong call shapes now raise `TypeError`.
- Added `ty` to the `dev` dependency group with a `[tool.ty]` section, and appended a `ty` hook to the existing `.pre-commit-config.yaml` (`TODO.md` → T-402). The hook is `repo: local` / `language: system` so it runs the version pinned in `pyproject.toml`; the 13 hooks already there were left untouched. It is registered at `stages: [manual]` rather than gating, because `ty check cna/` reports 96 diagnostics and T-402 forbids widening ignore lists to force a green first run — the backlog is tracked as T-410 and fixed instead.
- Added a `terraform-checks` job to `300-test-codebase.yml` (`TODO.md` → T-407). The AWS Terraform had no `fmt` or `validate` coverage anywhere — the only `terraform` invocations were in the Azure deploy and drift workflows, and `212-deploy-aws-split.yml` fails fast before Terraform runs, leaving 90 resources across eight modules unlinted. `terraform fmt -check -recursive` now covers both clouds on every push and PR, needing no provider download, no AWS account, and no credentials. Four pre-existing formatting violations were fixed to make the check pass: alignment in both workload `main.tf` files, the `alarm_thresholds` object in the observability module, and `security/locals.tf`. A companion `terraform validate` step was attempted and removed after it failed on its first run — the cause could not be diagnosed (Actions API unreadable to the automation, and `registry.terraform.io` blocked by egress policy, so neither the log nor a local reproduction was available). It is tracked as T-409 with the open question recorded: the AWS roots carry no `.terraform.lock.hcl` while the Azure roots all do.
- Added `TestRun` coverage for both discovery orchestrator entry points (`TODO.md` → T-403), 9 cases in `tests/unit/test_aws_discovery.py` and 10 in `tests/unit/test_azure_discovery.py`. `AWSDiscovery.run()` and `AzureDiscovery.run()` had zero coverage and are now at 100% (21/21 and 44/44 statements). Every cloud SDK collaborator is mocked, so no AWS or ARM call is made. Beyond the happy paths, the tests assert the retry contract (`get_caller_identity` retried on `CNARateLimitError`, then exhausting its budget), `CNAAuthError` propagating rather than returning an empty topology, Azure's network-only-Reader fallback when `subscriptions.get()` fails, `--resume` checkpoint skipping, and blocked subscriptions still being recorded. Filed T-408 for the related finding that `[tool.coverage.run] omit` excludes both files from the `fail_under = 80` gate on a false premise.
- Added `scripts/validate_documentation_model.py` and a `Validate documentation model` step to the `repository-guardrails` job in `300-test-codebase.yml` — CI now fails if a markdown file appears outside the four-document model (`TODO.md` → T-603). Vendored agent configuration (`.claude/`, `.agents/`, `.codex/`) is excluded, and platform-required `.github/` documents are pre-allowed.
- Added `tests/unit/test_guardrail_scripts.py` — regression coverage for the three validators in the `repository-guardrails` CI job, which previously had none (`TODO.md` → T-406). Each case builds a fixture repository in `tmp_path` and invokes the script as a subprocess, so the real entry point is exercised, and includes an explicit cwd-independence test for the `validate_module_deps.py` defect below.
- Added a project-neutral `documentation-curator` agent to the vendored agent pack (`.claude/agents/documentation-curator.md`). It reads the documentation model a repository's `README.md` declares and enforces placement, cross-reference integrity, staleness, and single-source-of-truth on documentation changes — usable here and drop-in reusable elsewhere, per the pack's project-neutrality rule (`TODO.md` → T-604).
- Added Architecture Decision Records ADR-0001 through ADR-0005 to the GitHub Wiki, covering the Anthropic removal, smoke-test removal, Entra redirect-URI ownership, Key Vault network hardening target, and the container image-pull strategy.
- Added `REVIEW.md` — the repository-wide record of blockers that require a human decision, approval, or access grant, with an owner and a required action for each.
- Added `TODO.md` — the authoritative engineering work queue, phased and dependency-ordered for engineer handoff.
- Added AWS Terraform under `infra/terraform/providers/aws/` (eight modules mirroring the Azure module boundaries) and `infra/terraform/environments/aws/{dev,prod}/{platform,workload}/`, declaring ECS Fargate, ALB, RDS PostgreSQL, S3, Secrets Manager, CloudFront + WAFv2, IAM/OIDC, KMS, CloudWatch, X-Ray tracing, Bedrock inference profiles, nine VPC endpoints, and Application Auto Scaling with scale-to-zero. Code generation only — nothing has been applied.
- Made the Foundry/AIServices account region configurable via a `foundry_location` workload variable (default `eastus2`) instead of a hardcoded literal.
- Wired live MCP endpoint defaults for Azure and AWS recommendation enrichment through Terraform variables, `.env.example`, and the existing GitHub variable bootstrap flow.
- Added streamable HTTP JSON-RPC tool-call support for the Azure and AWS MCP clients while preserving offline recommendation fallback when endpoints are unavailable.
- Extended CISA ZTMM v2 mappings for AWS WAF, Azure Application Gateway WAF, and Azure Front Door WAF findings into the `Applications and Workloads` pillar.
- Added regression coverage for live MCP JSON-RPC request shaping and WAF `Applications and Workloads` framework mappings.
- Added a break-glass local admin login (`/local-admin`, isolated from Entra ID SSO), PBKDF2-HMAC-SHA256 password hashing, and the supporting Terraform/Key Vault/migrator wiring so an environment can be signed into if Entra ID SSO is ever unavailable.

### Fixed
- **App / TypeScript area review (production-readiness spec task 5.1) — finding records F-APP-001 – F-APP-003.** Recorded here, not in a document of their own: `apps/cna-web/REVIEW_FINDINGS.md` was outside the documentation model and content determines destination. Each record maps to the `cna.review.model.Finding` shape (`area` = `app-typescript`, all fixable, no `blocker_id`). **F-APP-001 (MEDIUM, `app-typescript:raw-backend-detail-passthrough`)** — raw backend `detail` was forwarded to client surfaces by `app/api/engagements/[id]/chat/route.ts`, `cloud-credentials/actions.ts` (`testAwsConnection`) and `client-deliverables/actions.ts` (`publishClientPortal`); every backend-supplied `detail` now passes through one web-boundary sanitizer, `sanitizeBackendDetail` in `lib/summarize-error.ts`, which collapses raw or multi-line SDK text to a single bounded line and falls back to a generic message when detail is empty (Requirement 2.3). **F-APP-002 (LOW, `app-typescript:sanitizer-azure-only`)** — `summarizeErrorText` recognised only Azure error text; it now also unwraps FastAPI's JSON `detail` envelope alongside `error.message`/`message`, exposes an explicit `MAX_LEN` bound, and keeps the Azure `AuthorizationFailed` hint. **F-APP-003 (LOW, `app-typescript:auth-error-any-cast`)** — `(error as any).type` in `lib/auth.ts` became an `unknown`-narrowed accessor so the logger is type-safe under `strict`. **Verified compliant, no finding recorded:** `app/global-error.tsx` and `app/(dashboard)/error.tsx` exist, log the digest server-side and render a digest-only message; `instrumentation.ts` `onRequestError` emits one JSON line (level, message, digest, stack, route) so a reported digest correlates with the real message in logs; client fire-and-forget calls use `void send(...)` and async server actions are awaited; the AI-generation action paths (`lib/metrics-api.ts`, `analysis/`, `documents/`, `deliverables/`, `client-deliverables/`) log raw errors and return generic messages; `discovery/actions.ts` job error text is always rendered through `summarizeErrorText`; the `makeStyle(...) as any` casts on presentation/findings pages are a localised workaround for `react/forbid-dom-props` on dynamic widths, not a type-safety gap.
- **Default deploys were planning floating image tags.** `211`'s "Resolve image references from build manifest" step existed so the plan always used the immutable SHA tags from `latest-build.json`, but its fallback fired only for an empty input or a literal `:latest` — the defaults are `cna:api-latest` / `worker-latest` / `web-latest` / `migrator-latest`, which never matched, so every default deploy since the step was written planned the floating tag and the release catalog recorded it. The check now matches any `-latest` / `:latest` suffix (and tolerates a manifest missing a key). `350`/`360` had the mirror-image problem — they planned drift against the floating tags and the current repository variables rather than what was deployed, so a SHA-pinned environment always looked drifted; both now read the images and `ai_mode` from `.deployment-catalog/<env>/latest.json`. The stale `deployment-state.json` reference in 211's rollback error message now names the files that actually exist.
- Container image variables in every Terraform root carried `docker.io/example-namespace/...` defaults — a placeholder that plans cleanly and fails at pull time, exactly what the repository's "no default for human-supplied values" convention exists to prevent. Removed; the deploy workflows always pass them.
- cna-api reads `CNA_AI_ENGINE_DEFAULT` but Terraform only ever injected it into the web app; api and worker now receive it too, so the two tiers cannot disagree about the default engine.
- **The Azure dev environment was rebuilt from nothing and is deployed again** (`CNA-0.90-updates.md` §5). It had been deleted out of band around 2026-07-21 — workload *and* tfstate resource groups — which `350-drift-dev` reported daily for five weeks with `ResourceGroupNotFound` and nobody read (`TODO.md` → T-416). `220-fast-redeploy` could not help (nothing to update), so recovery ran `000-bootstrap-backend` → `100-validate-prereqs` → `211-deploy-azure-split`, and the first full apply since the deploy identities were shrunk to RG-scoped least privilege surfaced six permission gaps and two state-recovery artifacts, each fixed in the entries below. Final run **33169632082**: all jobs green, `health_status: healthy`, 100% origin health, images `sha-11eaa7e` (the build carrying the CLI readers, draw.io rendering, AWS end-to-end and portal publishing), migrator applied the full schema including both new migrations to a fresh database. Evidence: `.deployment-catalog/dev/33169632082.json`. Two checks in that evidence remain `required` and are set by no workflow step — the AI Foundry path is still unverified (`TODO.md` → T-415), and protecting the environment from the next sweep is `REVIEW.md` → R-010.
- The bootstrap script's environment-SP role set gains **Container Apps Jobs Contributor** on the workload RG: `211`'s migration step creates and starts a Container Apps *Job* (`Microsoft.App/jobs/*`), a separate resource type from container apps that Container Apps Contributor does not cover (`az containerapp job create` failed with `AuthorizationFailed` on `Microsoft.App/jobs/write`).
- The bootstrap script's environment-SP role set gains **Managed Identity Operator** on the workload RG: creating the Container Apps (and the migrator job) attaches the user-assigned identity, which requires `Microsoft.ManagedIdentity/userAssignedIdentities/assign/action` — an action Managed Identity *Contributor* does not carry (`211` failed with `LinkedAuthorizationFailed` on all three apps).
- Added one-time Terraform import blocks for the four Key Vault secrets the dev rebuild recovered (`infra/terraform/environments/azure/dev/workload/import_recovered_secrets.tf`). The azurerm provider's `recover_soft_deleted_key_vaults` brought `<your-keyvault>` back from the July sweep's soft-delete — including its secrets, at their pre-sweep versions — so the fresh state's create failed with "already exists ... needs to be imported". Deleting the secrets instead would wedge their names for the 90-day retention (the vault has purge protection). Import blocks are declarative, flow through 211's plan/apply, are ignored once the resources are in state, and let the same apply update each secret to its configured value; they can be removed after a clean apply.
- The bootstrap script now also grants the environment deploy SP **`Reader` at subscription scope** — the fourth of six identity gaps the rebuilt dev environment exposed (Managed Identity Operator and Container Apps Jobs Contributor followed; see the entries above). `211` run 33158399925 planned cleanly and applied 27 of 28 platform resources, then failed creating the VNet flow log with `TAUserDoesNotHavePermissions`: enabling Traffic Analytics validates the enabling principal against a wide set of `*/read` actions across network resource types ([Network Watcher RBAC permissions](https://learn.microsoft.com/azure/network-watcher/rbac-permissions#traffic-analytics)), and RG-scoped roles do not satisfy that check. Reader is read-only everywhere; every write Traffic Analytics needs (workspace shared keys, data-collection rules) was already covered by the RG-scoped Log Analytics / Monitoring Contributor roles. *Follow-up, same rebuild:* Reader alone still failed after propagation — the doc table's non-read actions (workspace `sharedkeys/action`, `dataCollectionRules`/`Endpoints` read/write/delete) are also validated at subscription scope, where the RG-scoped roles don't count. The script now additionally creates a `CNA Traffic Analytics Enabler` custom role carrying exactly those eight actions and assigns it to the environment SP at subscription scope.
- The bootstrap script now grants the **environment** deploy SP `Storage Account Contributor` scoped to the tfstate storage account (`Initialize-CnaGitHubSecrets.ps1`, `Confirm-TfstateBackendResources` gains `-EnvClientId`). The second `211` run against the rebuilt dev environment got past the provider-registration fix and then failed in `terraform init`: the backend must read the tfstate storage account and list its keys, but that account lives in the `-tfstate` resource group, outside the workload RG every one of the env SP's least-privilege roles is scoped to — invisible under the old subscription-wide Contributor, exposed by the shrink. The script previously granted tfstate access only to the Main SP (which workflow 000 runs as), while 211's plan/apply jobs authenticate as the environment SP. The same pass adds `Confirm-NetworkWatcherAccess`: the observability module reads the regional Network Watcher and parents the VNet flow log under it in Azure's auto-managed `NetworkWatcherRG` — also outside the workload RG — so the script now ensures that RG and the regional watcher exist and grants the environment SP `Network Contributor` scoped to `NetworkWatcherRG` (the third and final cross-RG dependency; a sweep of the Azure roots found no others).
- Unblocked `211 · Deploy Azure Platform (Split)` under the least-privilege deploy identities (the first full run against the rebuilt dev environment failed in seconds): both the `plan` and `apply` jobs ran an unconditional `az provider register --namespace Microsoft.App --wait`, but provider registration is a subscription-level action (`Microsoft.App/register/action`) that the RG-scoped environment SP intentionally cannot perform — exactly the class of blocker `REVIEW.md` → R-007 documents, and the step only ever worked when the SPs still carried subscription-wide Contributor. The step is now a read-only verification consistent with R-007's "asserted, not assumed" design: `Registered`/`Registering` passes, an unreadable state warns and defers to workflow 100's gating assertion, and `NotRegistered` fails immediately with the exact one-time Owner command. The same subscription-scope wall existed one layer down: the azurerm provider's default auto-registration would attempt the identical action during plan, so all four environment roots (`dev`/`prod` × `platform`/`workload`) now set `resource_provider_registrations = "none"`. Registration remains guaranteed by `100 · Validate Prerequisites`, which checks all ten required namespaces read-only and was green on the rebuilt subscription.
- Diagnosed and fixed the `terraform validate` failure that forced the step's removal from CI (`TODO.md` → T-409). The original check-run's annotations named both AWS **workload** roots and neither platform root, ruling out the suspected registry/egress cause. Two real config errors, reproduced and fixed: the `runtime` module's `name_prefix` variable description embedded an unescaped `${name_prefix}` (HCL parses it as an interpolation inside a variable block — `init` failed with "Variables may not be used here"; now escaped as `$${name_prefix}`), and the `ai` module set `type = "APPLICATION"` on `aws_bedrock_inference_profile`, a read-only attribute (removed — a created profile is APPLICATION by definition). All four AWS roots now validate clean on terraform 1.9.8 with current providers, and the `Terraform validate (AWS roots)` step is restored to `300-test-codebase.yml`. The lock-file half stays open in T-409: generating `.terraform.lock.hcl` needs registry access the authoring environment lacks.
- Fixed the draw.io install layer failing to build on Debian trixie (`Docker Build Smoke Test` red on the drawio commit): `xvfb-run` requires `xauth`, which is only a Recommends of `xvfb`, so `--no-install-recommends` skipped it and the build-time `drawio --version` check died with `xvfb-run: error: xauth command not found` (exit 3) — exactly the failure mode that check exists to catch at build rather than at first render. `xauth` is now installed explicitly in both Dockerfiles. (The original local verification ran on Ubuntu, where xauth was already present — the check working as designed.)
- Cleared the Docker Scout CVE gate that had turned `200 · Build Container Images` red on main since the 2026-08 OpenSSL security release (T-204 pattern): all four images failed on **fixable HIGHs in base-image packages the repo's own code never touched** — `openssl`/`libssl3` (3 HIGHs Debian, 7 HIGHs Alpine, fixed upstream in `3.5.7-1~deb13u2` / `3.5.8-r0`) plus, in the python images, the base's own pip toolchain (`setuptools 70.3.0` → CVE-2025-47273, `msgpack 1.1.2` → 2 HIGHs; verified NOT in this project's dependency tree by resolving `pyproject.toml` fresh under Python 3.14 — 93 packages, neither present). Three-part remediation, per the T-204/#153 precedent: the pinned `python:3.14-slim` and `node:24-alpine` digests are bumped to current; every **shipped** stage now runs the distro security upgrade (`apt-get -y upgrade` / `apk upgrade --no-cache`) so fixes published between digest bumps still land; and **pip is stripped from the three python final images** — the first attempt pinned `pip install` floors for setuptools/msgpack, but the run after proved those findings immune to it: both live *vendored inside pip itself* (`pip/_vendor/bom.cdx.json` declares `msgpack 1.1.2` and `setuptools 70.3.0`, and even the newest pip 26.2.1 still vendors those exact versions), so no installable version can replace them. pip is unused at runtime in all three images, and the web image already strips npm on identical reasoning. The same follow-up run also caught a second undeclared draw.io runtime dependency the way the first caught `xauth`: the Electron binary hard-links `libasound.so.2`, which the deb's Depends omits — `libasound2t64` is now installed explicitly. Builds and pushes had kept succeeding — only the gate and the build manifest publish were blocked, which also meant no image with the drawio layer or boto3 could reach `220-fast-redeploy`. (`TODO.md` → T-412, found by the new CLI pipeline tests): its default output directory was a hardcoded `./engagements`, so `cna report generate --data-dir X` read the report from X but wrote the deliverables and manifest paths relative to the current working directory. The default now derives from `store.engagement_dir()`, matching what its own comment already claimed.
- Removed the last false-positive class from the `cna publish run` upload path (`TODO.md` → T-410 hygiene): the portal upload called signing methods against the `S3Deployer | AzureBlobDeployer` union, where the two classes' signing methods differ. Each branch now keeps its deployer under its own name and exposes one `publish_portal` closure. Together with `str | None` name-guards in the management-group collector (`azure_discovery.py`), `ty check cna/` is down to the 2 documented T-413 SDK stub artifacts.
- Made secret scanning a control that actually gates (`TODO.md` → T-411). Three problems were closed. **(1)** The `detect-secrets` pre-commit hook excluded only `.env.example`, so all 8,480 vendored agent-pack files were in scope and produced 413 of the 446 findings — noise that made the baseline untriageable. `.claude/`, `.agents/`, `.codex/`, and `.deployment-catalog/` are now excluded by path, the same directories already excluded from ruff and the documentation model on the same grounds. That takes the count to 33. **(2)** All 33 were audited by hand and **none is a real secret** — they are `.example` placeholders, Key Vault secret *names*, `${{ secrets.* }}` references, connection strings interpolated from variables, test fixtures, and the SHA-256 checksum of the runner tarball. The 16 "AWS Access Key" and 2 "Private Key" findings that drove the original priority are all in the vendored packs, not in project code. The verdicts are recorded per-finding in `TODO.md`. **(3)** A gating `detect-secrets` job was added to `300-test-codebase.yml`; previously the only secret-scan job was `gitleaks` with `continue-on-error: true`, so no secret scan could fail a build. The new job runs the hook through pre-commit so the exclusion list is not restated and left to drift. Verified working rather than merely quiet: the hook exits 0 against the baseline and exits 1 on a canary file containing an AWS-shaped key. `.env.example` is deliberately no longer excluded — excluding it meant a real credential pasted into the template would never be caught.
- Fixed Transit Gateway attachment types being silently mislabelled (`TODO.md` → T-408). `_collect_tgw_attachments` derived the type as `AttachmentType(raw.replace("-", "_"))`, which mishandled two of the six values AWS actually returns: `direct-connect-gateway` became `direct_connect_gateway` and `tgw-peering` became `tgw_peering`, neither an enum member, so both fell through to `AttachmentType.VPC`. Every Direct Connect gateway attachment on a Transit Gateway was recorded as a VPC attachment — wrong in the topology, the diagrams, and any rule counting VPC attachments. Replaced with a declared `_TGW_ATTACHMENT_TYPES` mapping covering all six wire values; an unmapped value now logs a warning naming itself instead of failing silently. Found by writing the coverage T-408 exists to restore.
- Cleared the `ty` tail from 6 diagnostics to 2 (`TODO.md` → T-410), with no suppressions. `DrawioMCPClient.search_shapes` built an unannotated payload literal that infers `dict[str, str | int]`, which invariance rejects against `_post`'s `dict[str, object]` — now annotated, matching its sibling `create_diagram`. `EncyclopediaReportRenderer.render`, `.render_html`, and `build_encyclopedia_context` declared `findings: list[Finding | dict]` while every caller passes `list[Finding]`; all three take `Sequence[Finding | dict]` now, which is covariant and is all the code needs, since the parameter is only iterated. `RenderPipeline.run()` re-read `self.store.engagement_id` (`str | None`) at five sites instead of the `self.engagement_id: str` its own constructor guard had already narrowed. The two remaining diagnostics are the T-413 SDK stub artifact on `AIProjectClient.agents`, verified working at runtime, so the `ty` pre-commit hook stays non-gating.
- Pinned `azure-ai-projects` back to `>=1.0.0,<2` and declared `azure-ai-agents>=1.1.0,<2` (`TODO.md` → T-413). `FoundryAgentClient` drives `agents.threads`, `.messages`, and `.runs`, which is the 1.x surface; 2.x replaced it entirely, so every call raised `AttributeError` against the previously-declared `>=2.3.0` — disguised as a generic `FoundryAgentError` by a broad `except Exception`. This is live code, reached whenever `RecommendationEngine` builds its own agent client. Pinning alone was insufficient: in 1.x `AIProjectClient.agents` returns an `AgentsClient` from the separate, undeclared `azure-ai-agents` package, which is what actually provides those operations.
- Cleared the remaining Optional-dereference and annotation defects found by `ty` (`TODO.md` → T-410), taking it from 71 to 60 diagnostics. `AzureDiscovery`'s credential and subscription client are narrowed through `_cred`/`_subs` accessors across 17 read sites; `DiagramExporter._drawio_bin` can no longer reach `subprocess.run` as a `None` argv[0]; `AnalysisEngine.run()` gained the same `engagement_id` guard as the discovery paths; and `RenderPipeline` now requires a bound store at construction, because `DeliverableManifest` is an unvalidated dataclass that was writing a `null` engagement id into the manifest. `render_tgw_topology`'s return annotation was corrected — it nests TGW id → format → Path, unlike its single-diagram siblings.
- Hardened three Optional-dereference paths found by `ty` (`TODO.md` → T-410). `AWSDiscovery._mgmt_session` is `Session | None` until `run()` creates it, and every per-account helper dereferenced it directly; a `_mgmt` property now narrows it once and raises a named `RuntimeError` rather than surfacing as `AttributeError` on `NoneType` several frames deeper. Both discovery `run()` methods passed `self.store.engagement_id` (`str | None`) into models requiring `str`, and now fail early with a `ValueError` naming the fix. `PortalGenerator._filesizeformat` divided its own `int` parameter into a float, and now uses a local.
- Fixed an `AttributeError` in the Azure peering/gateway-transit rule (`TODO.md` → T-410). `analysis_engine._check_azure_peering_gateway_transit()` read `gw.vnet_id`, but `AzureVirtualNetworkGateway` has no such field — it carries `subnet_id`. The rule raised for any subscription that actually had a gateway, so it only ever ran clean when the gateway list was empty. It now matches on the ARM id nesting (`<vnet_id>/subnets/<name>`), which is the real link between a gateway and its VNet.
- Fixed a `TypeError` when rendering the technical report (`TODO.md` → T-410). `_build_context()` called `sorted()` over a set of `Finding.account_id`, declared `str | None`, so a single finding without an account id raised "'<' not supported between instances of 'str' and 'NoneType'". Both comprehensions now filter falsy ids.
- Fixed `EngagementStore.init()` and `save()`, which raised `TypeError` and so could never create or persist an engagement (`TODO.md` → T-410). Both called `config.model_dump(mode="json", default=str)`, but Pydantic v2's `model_dump` has no `default` parameter — and the argument was redundant anyway, since `_atomic_write` already passes `default=str` to `json.dump` and `mode="json"` renders datetimes and enums. The full `init` → `save` → `load` cycle now works.
- Fixed a `TypeError` that aborted AWS discovery at the first region (`TODO.md` → T-410). `aws_discovery.py` called `write_discovery_checkpoint(engagement_id, "aws", account_id=..., data=...)`, but that method takes `(engagement_id, platform, account_or_sub_id, data)` — so `account_id=` was an unexpected keyword and the required parameter was missing. The call sits inside the per-region loop, so no AWS checkpoint was ever written. Azure's equivalent call was always correct. Covered by `TestRegionCheckpointWrite` against a real `EngagementStore`.
- Added the missing `subnet_type` field to `AzureSubnet` (`TODO.md` → T-410). The Azure discovery path already passed `subnet_type=_classify_subnet(...)`, but the model had no such field and Pydantic discards extras by default, so every classification that function computed was silently thrown away — and it exists for no other purpose. The AWS `Subnet` model always had the field. Defaulted to `SubnetType.UNKNOWN` so existing checkpoints still deserialise.
- Fixed six type defects found by `ty` (`TODO.md` → T-410), taking it from 98 to 92 diagnostics. `analysis_engine.py` used the builtin `callable` in a type expression and `options: AnalysisOptions = None`; `render_pipeline.py` had the same non-Optional default plus `Path(...) / store.engagement_id` where that value is `str | None`, which now raises a `ValueError` naming the missing input instead of an opaque `TypeError`; `technical_report.py` called `.startswith()` on `Finding.resource_type`, declared `str | None` with default `None`, in two places; and `core/throttle.py` could `raise last_exc` while it was `None`. Verified behaviourally as well as by re-running the checker.
- Fixed a guaranteed `TypeError` in the AWS discovery access-denied path, found by `ty` on its first run (`TODO.md` → T-402). `aws_discovery.py` called `store.write_audit_event(engagement_id, "aws", event={...})`, but that method takes `(engagement_id, event)` — `"aws"` bound to `event`, so the keyword raised `TypeError: got multiple values for argument 'event'`. It was the only call site and sits in the branch that fires whenever an account cannot be assumed, which is routine in org-wide discovery. The cloud label now travels inside the event dict, covered by `TestAccessDeniedAuditEvent` against a real `EngagementStore` rather than a mock.
- Repaired `.secrets.baseline`, which was invalid JSON and had been for some time — a `]` where a `}` belonged on the `TwilioKeyDetector` entry broke the `plugins_used` array, so any tool reading it failed with "Unable to read baseline" (`TODO.md` → T-411).
- Removed the hardcoded AWS region from the discovery path (`TODO.md` → T-404). `_get_enabled_regions()` called `session.client("ec2", region_name="us-east-1")`; that literal does not exist in the `aws-us-gov` or `aws-cn` partitions, so region enumeration could never work there. The endpoint is now resolved by `_region_for_region_lookup()` — session's configured region first, then the first explicitly requested region, then the new declared `DiscoveryOptions.region_lookup_endpoint`, which callers in other partitions can override. A sweep of `cna/` confirms no other inline region literal, hardcoded account ID, or inline Azure location remains. The rule is now recorded in `README.md` → "Repository conventions".
- Corrected the fail-fast messages in `212-deploy-aws-split.yml`, which asserted something untrue (`TODO.md` → T-101). All three jobs claimed `infra/terraform/providers/aws/* has no resources yet`; the eight provider modules in fact declare 90 resources (ai 3, compute 25, database 2, identity 16, observability 22, runtime 10, security 4, storage 8). The real blocker is human account setup, so the messages now name `REVIEW.md` R-001 (AWS account), R-002 (S3 state backend + DynamoDB lock table), and R-003 (OIDC deploy role in CI secrets), and point at T-501 for the implementation. Fail-fast behaviour and the `policy-gates → plan → apply` job shape are unchanged, and the `plan` and `apply` messages are now job-specific rather than three copies of one string.
- Removed the six placeholder defaults from the AWS Terraform GitHub variables (`TODO.md` → T-202). `github_owner` and `github_repository` defaulted to `<GITHUB_OWNER_PLACEHOLDER>` and `<GITHUB_REPO_PLACEHOLDER>` in the identity module and both workload roots — syntactically valid, semantically wrong, and would have applied successfully to produce a deploy role nobody could assume. The defaults are gone, so Terraform now refuses to plan without real values; no literal `PLACEHOLDER` string remains under `infra/`.
- Fixed `deepmerge-ts` stack exhaustion on recursive object graphs, Dependabot alert #30 (GHSA-ggr8-5vv4-36mx / CVE-2026-40345, high, CVSS 4.0 8.2) — `TODO.md` → T-204 follow-up. Pinned to `^8.0.1` via `overrides` (patched in 8.0.0). The package reaches the tree only through `prisma` → `@prisma/config@6.19.3`, which pins it at exactly 7.1.5, and the Prisma 6.20 prerelease still pins 7.1.5, so an override is the only available route. Notably `npm audit` reported 0 vulnerabilities while this advisory was live — it was published the same day and the npm registry advisory database had not yet carried it, so a clean `npm audit` is necessary but not sufficient. Verified with `prisma generate`, `prisma version`, `prisma migrate deploy --help`, `prisma validate`, a full `next build`, and a direct check that the advisory's self-referencing-object case merges without stack exhaustion on 8.0.1.
- Remediated the open Dependabot advisories in the `apps/cna-web` npm tree (`TODO.md` → T-204); `npm audit` goes from 4 vulnerable packages (3 high, 1 moderate) to 0. `next` 16.2.11 → 16.3.1 with `eslint-config-next` to match, and the `postcss` floor raised to `^8.5.23` (resolves 8.5.26), closing the sourceMappingURL path-traversal advisory GHSA-6g55-p6wh-862q and its incomplete-fix follow-up. `nanoid` 3.3.12 → 3.3.18 (infinite loop on zero or negative size) and `brace-expansion` 1.1.16 → 1.1.18 / 5.0.7 → 5.0.9 (unbounded-expansion DoS, CVE-2026-14257 and its mitigation bypass) are pinned through targeted `overrides` rather than a blanket tree refresh. `pip-audit` over `pyproject.toml` reports no known vulnerabilities, so the Python dependency set was not implicated. Verified with `npm ci --legacy-peer-deps`, `tsc --noEmit`, and a full `next build`.
- Fixed `scripts/validate_module_deps.py` silently passing from any working directory other than the repository root (`TODO.md` → T-406): `MODULES_DIR` was the relative path `cna/modules`, so running the guard from elsewhere found no `module.yaml` files and reported `OK: 0 installed modules`. It now resolves from `__file__` and fails when the modules directory is missing or holds zero modules, rather than treating "nothing found" as a pass.
- Fixed `scripts/validate_documentation_model.py` enforcing only half the four-document model (`TODO.md` → T-605): it reported extra documents but never checked the four required ones existed, so deleting `README.md`, `CHANGELOG.md`, `REVIEW.md`, and `TODO.md` in one commit left the guard passing. Missing and extra documents are now both reported in a single run.
- Fixed the same guard missing mixed-case and non-`.md` documentation (`TODO.md` → T-606): the scan was a case-sensitive `rglob("*.md")`, so `docs/ROADMAP.MD`, `NOTES.Md`, `docs/NOTES.markdown`, and `docs/PLAN.rst` all passed. It now matches a case-folded suffix set covering 13 renderable extensions, and compares root allow-list membership case-insensitively.
- Fixed the same guard failing on gitignored build artifacts (`TODO.md` → T-608): it walked the filesystem, so a normal `pytest` run — which writes `.pytest_cache/README.md` — made the guard fail with advice that made no sense for a tool cache. Candidates now come from `git ls-files`, matching the rule being enforced, since untracked scratch is not part of the repository.
- Aligned the same guard's diagnostics with its sibling (`TODO.md` → T-607): violations now print to `stderr`, matching `validate_shape_catalog.py`, so both guards in the same CI job report on the same stream.
- Corrected stale workflow references left over from the workflow renumbering (`TODO.md` → T-102): `.env.example` pointed at a non-existent `110-sync-keys.yml` (now `340-sync-keys.yml`) and listed retired workflow numbers as variable consumers (now 000, 100, 211, 220, 330–360), and `scripts/Initialize-CnaGitHubSecrets.ps1`'s bootstrap report referenced `210-deploy-azure.yml` and `110-sync-keys.yml` (now `211-deploy-azure-split.yml` and `340-sync-keys.yml`).
- Fixed Key Vault Firewall Circumvention in `211-deploy-azure-split.yml` by dynamically adding/removing the GitHub runner's public IP.
- Fixed Missing Azure CLI Version Pinning in `211-deploy-azure-split.yml` by injecting an installation step.
- Removed fragile Private IP guessing script since Terraform now natively manages the PostgreSQL private DNS zone.
- Replaced pipeline `gh variable set` mutation with the Terraform GitHub Provider for managing repository variables.
- Removed out-of-band Key Vault certificate import workflow step since certificates are now rotated natively in Terraform.
- Fixed a rate-limit bypass on the local admin login (`apps/cna-web/app/api/local-admin/route.ts`): the per-IP brute-force guard keyed off the first, client-spoofable hop of `X-Forwarded-For`; it now keys off `X-Azure-ClientIP`, which Azure Front Door sets itself and clients can't override.
- Added `.reports/` to `.gitignore` — the bootstrap script's one-time plaintext local-admin password report was writing to a path that wasn't excluded from version control.

### Changed
- **The original repository, `Work-Cloud_Network_Assessment`, is deleted rather than archived** (`REVIEW.md` → R-014, `TODO.md` → T-509). Before the owner deletes it, everything it held was accounted for: all 8,857 files at its last full commit (`5d3b914`) are in this repository's history; 8,851 are on `main` byte-for-byte or superseded by later edits here, and the other 6 (`.kiro/specs/production-readiness/*` and the unreferenced `run-form.tsx`) were removed deliberately by #20 and #21. It had no open issues or pull requests and no unmerged branches. Its two releases (`v0.1.0`, `v0.8.0`) are recorded in this file; the tags are not recreated because a `v*.*.*` push triggers `310-release-version`. The appliances pull from Docker Hub, so the legacy GHCR packages those releases named are used by nothing current. Links to the original repository's issues and pull requests in this file, `REVIEW.md`, `TODO.md` and `CNA-0.90-updates.md` are reduced to plain numbers, since the targets will no longer exist.
- **The C4 bundle emits context + one container diagram per scope; the COMPONENT layer is dropped** (`TODO.md` → T-418). `author_engagement_bundle` used to emit CONTAINER and COMPONENT with identical XML and the diagrams router filtered the duplicate; neither happens now. A genuine engineer view is future work; `C4Layer.COMPONENT` stays for it. Covered by `TestEngagementBundleLayers`.
- **All four workflows run on GitHub-hosted runners** (`ubuntu-latest`). `200-build-images`, `300-test-codebase` and `310-release-version` ran solely on the self-hosted runner the original repository registered; that runner is retired with the move to this repository, and nothing in those workflows needs a private network or cloud credentials (buildx uses the GitHub Actions cache, pushes use the Docker Hub secret, the manifest commit and appliance dispatch use GitHub tokens). This closes the three self-hosted single-point-of-failure findings the production-readiness review engine recorded: `cna/review/areas/cicd.py` now lists no self-hosted-only workflow and records every workflow as a GitHub-hosted non-SPOF, with the tests updated. `REVIEW.md` R-013 no longer has a runner step. Both appliances moved every workflow of theirs to GitHub-hosted runners in the same change set.
- **The core moved into its own repository, `Work-Cloud_Network_Core`** (`TODO.md` T-509, 2026-09-18). The project began as one repository, `Work-Cloud_Network_Assessment`; after the deployment layer left for the two appliances (T-504 – T-508) that repository held only the core but still carried the original tool's name. The complete history was imported here with a merge, so every commit and pull-request reference in this file still resolves, and the repository-name references were updated: the README badges and Wiki links, `CLAUDE.md`, and the Dockerfile's `org.opencontainers.image.source` label. Nothing in the application code, the image tag scheme, the build manifest, the `cna-image-published` dispatch or the runtime environment contract changed. Both appliances repoint their `CLAUDE.md`/`README.md` and the `CORE_REPO` variable in their own change set (linked pull requests); the original repository is reduced to a pointer and, after the checks recorded under R-014, deleted. The repository-owner cutover steps — secrets, variables, the GitHub App installation, the `CORE_REPO` flip, the Wiki move and the deletion — are `REVIEW.md` R-013 and R-014.
- **The production-readiness review engine now describes the core, not the pre-split repository (`TODO.md` → T-508).** The `terraform-aws` and `terraform-azure` area emitters (`cna/review/areas/terraform_aws.py`, `terraform_aws_verify.py`, `terraform_azure.py`) and their tests were retired: every subject they recorded was an `infra/terraform/...` path that left the core with T-504. The two areas stay in the closed nine-area set and each is represented by one relocation record (`cna/review/areas/terraform_relocated.py`) pointing at the appliance repository that owns the Terraform, so Property 2 (area coverage) still holds; the 27 AWS and five Azure findings they carried were exported verbatim, paths rebased, to the appliances' `TODO.md` (AWS T-111, Azure T-106). `cicd.py`'s `SELF_HOSTED_ONLY_WORKFLOWS` names the three self-hosted core workflows (`200`, `300`, `310`; `370` stays the GitHub-hosted counter-case), the SHA-pin task no longer appends the R-003 escalation for the AWS deploy workflow, the documentation area records the four-workflow tree and the appliance-owned deploy path, and the security-secrets location list is regenerated from the current `.secrets.baseline` (12 files, 21 detections) without the R-006 runtime-secret escalation — its subject was the AWS `runtime`/`database` variables. `EXPECTED_ESCALATION_BLOCKERS` is therefore `{R-005, R-009}` (Bedrock opt-in for live AI-path coverage; Wiki write access); R-001 – R-004, R-006 and R-008 are the appliances' escalations now. Alongside, T-507 transferred the deployment-side backlog to the appliances: TODO items T-201, T-301 – T-305, T-415, T-416, T-502 and REVIEW blockers R-006, R-008, R-010 are pointers here and full items there (commits `7c13b1d` AWS, `f3718aa` Azure, parked on the transport branches for relay). Verified with `pytest tests/unit/`, `ruff`, the docs-model guard and the detect-secrets hook.
- `.kiro/` (Kiro's spec workspace — `requirements.md`, `design.md`, `tasks.md` of the production-readiness spec) is now treated as vendored agent tooling on the same footing as `.claude/`, `.agents/` and `.codex/`: excluded from the documentation model (`scripts/validate_documentation_model.py` `EXCLUDED_DIRS`), from ruff and `ty` (`pyproject.toml`), and from the `detect-secrets` hook (`.pre-commit-config.yaml`); `README.md` → Repository conventions and `CLAUDE.md` name it. Without this the `Repository Guardrails` job failed on the three spec documents.
- The documentation model is "four documents plus `CLAUDE.md`, one wiki": `scripts/validate_documentation_model.py` adds `CLAUDE.md` to its allow-list (still enforced in both directions) and `README.md` → Repository conventions says so. The AWS workload roots drop the dead `OPENAI_ENDPOINT` / `OPENAI_DEPLOYMENT` env vars (read by nothing) in favour of the `CNA_BEDROCK_*` contract the app now consumes. `.env.example` documents `CNA_AI_MODE`, `CNA_APPLIANCE_CLOUD`, the BYO model overrides and the Bedrock variables, and drops the "azure-openai is the only supported engine" wording everywhere it appeared. The cna-api image and `pyproject.toml` declare `anthropic`, `openai` and `cryptography` explicitly (the last was only ever transitive via `azure-identity`).
- Re-measured the `ty` backlog with dependencies actually installed (`TODO.md` → T-410). A bare container reports 49 diagnostics; `pip install -e .` drops that to **24**, since all nine declared-but-uninstalled packages resolve. The remainder is 15 `unresolved-import` — every one an *undeclared* dependency, now tracked as T-414 — and 8 real findings. Two new problems were only visible once the SDKs were present and are filed as T-413 and T-414.
- Guarded five scaffold CLI commands with `NotImplementedError` (`TODO.md` → T-412): `cna analyze`, `cna report generate`, `cna report preview`, `cna publish run`, and `cna publish status`. All five called `EngagementStore` methods that do not exist and died with an unhandled `AttributeError` — in `analyze`'s case inside an `except FileNotFoundError` that could not catch it — with nothing marking them unfinished. Each guard names the exact missing methods, so the failure says what would have to be built.
- Documented why the GitHub OIDC provider carries no `thumbprint_list` (`TODO.md` → T-203). Verified first: no thumbprint value exists anywhere under `infra/` — the legacy placeholder survives only in the superseded `migrate/` root, which T-401 retires. The comment above `aws_iam_openid_connect_provider.github` now records why the omission is correct (AWS provider 5.x validates GitHub's endpoint against its trusted CA store), that the `migrate/` placeholder must not be copied in, and that AWS permits exactly one GitHub OIDC provider per account — with the `terraform import` command for when the target account already has one, since a duplicate create fails the entire apply.
- Refreshed both pinned container base image digests, the Docker half of the dependency surface that neither `npm audit` nor `pip-audit` covers (`TODO.md` → T-204). `node:24-alpine` `a0b9bf06…` → `d32cdf61…` (all four stages of `apps/cna-web/Dockerfile`) and `python:3.14-slim` `cea0e604…` → `ce407646…` (the root `Dockerfile`, `apps/cna-api`, and `apps/cna-worker`) — ten `FROM` lines across four Dockerfiles. Both tags had been rebuilt upstream since the previous pins, and upstream rebuilds of these images are typically OS package updates. Each new digest was resolved from the registry twice and confirmed to be an OCI image index carrying `linux/amd64`.
- Added `.codex` to `[tool.ruff] extend-exclude` in `pyproject.toml` (`TODO.md` → T-607). `README.md` → "Repository conventions" and the guard's docstring both claimed `.claude/`, `.agents/`, and `.codex/` were excluded from lint; only the first two were listed. Adding the exclusion makes both statements true and holds if `.codex/` ever gains Python.
- Moved live Azure prerequisite, image build, deploy, runtime, teardown, beta acceptance, and cost/footprint validation onto the numbered GitHub Actions workflows and their deployment evidence artifacts, rather than a hand-maintained checklist.
- Aligned MCP configuration defaults on `https://mcp.azure.com`, `https://aws-mcp.us-east-1.api.aws/mcp`, and `streamable-http` transport.
- Signed off on the narrowed Front Door WAF `/auth/*` exclusion policy (#111) and the break-glass local admin login (#112); `frontdoor_waf_mode` now defaults to `Prevention` in both dev and prod (previously `Detection`, pending review).
- Renamed `scripts/cleanup-stale-ai-resources.ps1` to `scripts/Remove-CnaStaleAiResources.ps1` to follow PowerShell's Verb-Noun naming convention, matching `scripts/Initialize-CnaGitHubSecrets.ps1`.
- Completed the Python code review that gated issue #110 (#140): `ruff check` and `ruff format --check` are clean across `cna/` with no ignore-list widening, boto3 and azure-mgmt client usage was reviewed for consistency across the AWS and Azure discovery paths, and coverage was assessed against the 80% threshold. A runtime-breaking `with_retry` contract bug in the AWS discovery path was found and fixed; the remaining consistency, typing, and coverage gaps were recorded as engineering work.
- Completed the dead and stale code sweep that gated issue #110 (#139): four verified-dead items were removed from `apps/cna-web/` (221 lines), `cna/` and `infra/` were surveyed without further deletions, and no `TODO`/`FIXME` comment was found referencing a closed issue.
- Consolidated repository documentation onto four authoritative documents — `README.md` (repository purpose), `CHANGELOG.md` (completed work), `REVIEW.md` (human-resolvable blockers), and `TODO.md` (engineering work queue) — with the GitHub Wiki as the destination for all long-form documentation. `README.md` was reduced to purpose, quick start, configuration, and navigation; `AWS_SETUP_TODO.md` and `REVIEW_TASK.md` were absorbed into `REVIEW.md`, `TODO.md`, and this changelog and removed.

### Removed
- **`.kiro/specs/`** (the `aws-assessment-surpass`, `batch-offline-import` and `obsidian-second-brain` Kiro specs; 11 files). They were the only project-specific content left under the vendored agent directories, which `CLAUDE.md` says must carry none, and the repository's documentation model has no home for them (the Wiki it names is not enabled). Their task lists were complete (`batch-offline-import` 7/7, `obsidian-second-brain` 22/22) except one optional item in `aws-assessment-surpass` — task 7, MCP/agent enrichment through `recommendation_engine` and `mcp_client` — which is dropped with the spec; the shipped features are in the `BUILD-01`/`02`/`03` entries below. Git history retains the specs, and the three code comments that pointed at them now say so.
- **`TODO.md`, `REVIEW.md` and the `cna/review` package are retired; the backlog lives on the CNA Total Workboard** (R-018). Every valid open item moved to a GitHub issue on the [CNA Total Workboard](https://github.com/users/saulpatino-cbts/projects/1); the old `T-###` / `R-###` id is the prefix of the matching issue title (`CORE T-###`, `AWS …`, `AZURE …`) and the board's `Finding ID` field, so references in older entries below still resolve. Removed: the two files; the `cna/review/` review engine (it parsed `REVIEW.md`'s blocker table) with its 26 `tests/unit/test_review_*.py` files; the `work-backlog-item` skill and W12 workflow, which worked from `TODO.md`. `scripts/validate_documentation_model.py` now allows only `README.md` and `CHANGELOG.md` at the root (plus `CLAUDE.md`) and fails a tracked `TODO.md` or `REVIEW.md`. `CLAUDE.md`'s cross-repo notification rule now uses board issues in both appliances. The vendored agent-configuration deletions made by the owner ship in the same change.
- **The `apps/cna-worker` placeholder and its image are retired** (`REVIEW.md` → R-016, approved by the owner 2026-11-11). The worker was a run-once script that wrote a placeholder page for a hard-coded `sample-engagement`; `POST /publish` in cna-api does that job for real. Removed here: `apps/cna-worker/` (`main.py`, `Dockerfile`) and `tests/unit/test_cna_api_worker_decision.py`; the worker leg, outputs and tags of `200-build-images`, which now builds, signs and tags four images (`cli`, `api`, `web`, `migrator`); the `worker` keys of `latest-build.json`'s `images{}` and `digests{}` (a core ↔ appliance contract change, items 1 and 2); the worker leg of `300`'s `docker-build-images` ("Docker Build Image (api|web|migrator)") and the `worker` install set of its lockfile job; the `worker` dependency group in `pyproject.toml` and `uv.lock`; `worker` in `resolve_scan_targets.py`'s key list, so `390` scans four digests; and Dependabot's `/apps/cna-worker` directory. `370-registry-cleanup` keeps its worker pattern until the old `worker-*` tags are deleted. Both appliances drop the worker service in the same coordinated change set and merge before this change; their dev worker is then destroyed by the next automatic dev update (`230` → `210-deploy`, `terraform apply -auto-approve`) when `AUTO_UPDATE_DEV` is not `false` (it is `False` in both today, so that is a human `210-deploy` run), and their prod worker only when a human dispatches `210-deploy` for prod — whose `hub` environment does not yet exist in either appliance, so there is no second-person approval until the owner creates it with required reviewers. Progress: `TODO.md` → T-725.
- **Dead code and unused dependencies from the T-405 sweep** (`TODO.md` → T-405): `apps/cna-web/app/(dashboard)/engagements/[id]/analysis/run-form.tsx` (unreferenced since 2026-04-10) and the npm dependencies `@azure/keyvault-secrets`, `clsx` and `tailwind-merge`, none of which the web tier imports. Everything else the sweep flagged is classified in the TODO item: Dockerfile-run scripts knip cannot see, Phase B/C scaffold, and exports awaiting their consuming feature.
- **`.kiro/specs/production-readiness/`** (`TODO.md` → T-604): the completed Kiro spec of the 2026-09-14 production-hardening review was the one project-specific tree under the vendored agent directories, which `CLAUDE.md` says must carry none. Its findings, blockers and outcome already live in the `TODO.md`, `REVIEW.md` and `CHANGELOG.md` files of the three repositories; git history retains the spec.

- **The deployment layer left the core (`TODO.md` → T-504).** With both appliance repositories carrying their trees on `claude/appliance-bootstrap` (Azure `ceafcec`, AWS `6f963c4`), the copies that remained here were removed in one change: `infra/terraform/` (the Azure and AWS providers and all eight environment roots), the deploy and operations workflows `000-bootstrap-backend`, `100-validate-prereqs`, `211-deploy-azure-split`, `212-deploy-aws-split`, `220-fast-redeploy`, `320-publish-portal`, `330-teardown`, `340-sync-keys`, `350-drift-dev`, `360-drift-prod`, the per-run release catalog `.deployment-catalog/dev/` (`latest-build.json` stays — it is contract item 2 in `CLAUDE.md`), the deploy-only scripts (`scripts/ci/*`, `scripts/bootstrap-runner.sh`, `Initialize-CnaGitHubSecrets.ps1`, `New-CnaAssessmentServicePrincipal.ps1`, `Remove-CnaStaleAiResources.ps1`) and `scripts/appliance-kit/`, the generator that produced the appliance trees (still in history at `8bb989d`). Workflow 300 lost the `Terraform Format Check` job added under T-407/T-409 — the appliances' own `300-validate` runs `terraform fmt`/`validate` on their roots — and its remaining sections were renumbered. Two tests that scanned the live workflow tree were retargeted: `test_all_workflow_files_parse_as_yaml` now expects exactly `200`, `300`, `310`, `370`, and the SHA-pin live scan now expects the informational all-pinned record, since the only two unpinned references (`actions/checkout@v4`, `actions/create-github-app-token@v3`) lived in `211`/`212`. `.secrets.baseline` dropped the 18 audited entries that pointed at removed files; the Terraform ignores left `.gitignore`. `README.md` (Repository layout, Deploying an environment, Configuration, Repository conventions), `CLAUDE.md`, `.env.example` and three code comments now point at the appliances instead of local paths. Deployment-side `REVIEW.md` blockers keep their rows (the review engine parses that table) with a redirect: R-001 – R-005 are tracked as the AWS appliance's R-001 – R-005; R-006, R-008 and R-010 have no appliance counterpart yet and, like TODO items T-201, T-301 – T-305, T-415, T-416 and T-502, are marked for transfer under the new `TODO.md` → T-507. T-508 records that the review engine's `cicd`/`terraform-*` areas still describe the pre-split repository. Verified with the docs-model guard, `ruff`, the full `tests/unit/` suite and the detect-secrets hook.
- Retired the superseded `migrate/` standalone AWS Terraform root and its bootstrap script (`TODO.md` → T-401), the repository's largest remaining source-of-truth conflict — two AWS deployment paths with different naming, different IAM, and an obsolete OIDC thumbprint. Verified before deleting: the current `identity` module already attaches all three assessment-level policies the `migrate/` role carried (`ReadOnlyAccess`, `SecurityAudit`, `AWSBillingReadOnlyAccess`, each partition-aware) plus the scoped deploy-write policy, so no access is lost. The stale `.secrets.baseline` entries for the deleted files were pruned and the gating detect-secrets scan re-verified green. `Initialize-Migration.ps1` — the reference for the future AWS bootstrap (R-002) — remains recoverable at commit `7a6b1fa`; T-401's notes record where and what to avoid copying (the T-203 placeholder thumbprint).
- Removed the Anthropic / Foundry-Claude inference path end-to-end (#100): the `foundry-claude` engine and its wire format in `apps/cna-web/lib/ai-engine.ts` and `cna/ai_engine/chat_agent.py`, the `foundry_claude_*` Terraform variables/outputs and `FOUNDRY_CLAUDE_*` container env vars (dev + prod), and the `FOUNDRY_CLAUDE_*` references in `.env.example`, the bootstrap script, and the drift/sync workflows. Azure OpenAI (`gpt-chat-latest`) is now the only supported engine. See ADR-0001 in the GitHub Wiki.
- Removed the Foundry private-access smoke test (#98/#99): `scripts/ci/validate_foundry_private_access.sh`, its `211-deploy-azure-split.yml` step, and the associated evidence wiring. See ADR-0002 in the GitHub Wiki.
- Removed the deploy-time "Sync Entra app web URLs" step (#101); the NextAuth redirect URI is owned by the Graph-capable bootstrap script on the application object, keeping the deploy identity least-privilege. See ADR-0003 in the GitHub Wiki.
- Removed `AWS_SETUP_TODO.md` and `REVIEW_TASK.md` from the repository root after migrating their content into `REVIEW.md`, `TODO.md`, and this changelog.
- Removed `infra/terraform/MIGRATION-workspace-to-platform.md` and the non-root `migrate/README.md` after migrating their content into `TODO.md` — the Log Analytics workspace state-migration runbook into T-304, and the superseded `migrate/` root's assessment-level IAM policy mapping and directory inventory into T-401. Both are queued for the GitHub Wiki, which is their proper destination; `TODO.md` → T-601 publishes them and T-602 trims the inline copies once it has.

---

## [0.8.0-beta] - 2026-06-16

### Added
- Added Azure Front Door Premium private-origin hardening, private endpoint approval automation, Azure Firewall egress control, subnet-specific NSGs, centralized diagnostics, VNet flow logs, and Azure AI Foundry private access validation gates.
- Added network security ADFs for edge ingress, east-west segmentation, north-south egress, private PaaS connectivity, centralized logging, Front Door private origin, private endpoint approval automation, and virtual network flow logs.
- Added post-deploy Foundry validation from the web Container App to verify private DNS resolution and managed-identity inference.

### Changed
- Changed the project release posture from `1.0.0` to `0.8 beta` while beta validation remains open.
- Updated Terraform, workflows, and documentation to use `cna-*` naming, separate tfstate resource groups, and GitHub Secrets/Variables as the deployment source of truth.
- Updated the AI runtime decision model so Foundry Claude is the Terraform-managed private provider and Azure OpenAI remains optional and out-of-band unless promoted to a first-class Terraform-managed provider.
- Merged or manually landed all open Dependabot PRs and closed the remaining conflicted PRs after their exact dependency updates reached `main`.
- Confirmed GitHub has no open PRs and no open Issues for final beta sync.

### Validation
- `npm ci`, `npx prisma generate`, and `npm run build` passed after dependency updates.
- Terraform validation passed for Azure `dev` and `prod` after network hardening changes.
- Live Azure beta validation is handled by the numbered GitHub Actions deployment workflows and deployment evidence artifacts.

---

## [1.0.0-prep] - 2026-06-15

### Changed
- Standardized active Azure deployment naming on `cna-*` resources with `rg-cna-<env>-<region>` workload resource groups.
- Updated Terraform workload resource group naming and generic CNA tag defaults for customer deployments.
- Aligned deployment, workflow, cleanup, and secrets documentation with GitHub Secrets/Variables as the source of truth.
- Migrated the documentation content set to the GitHub Wiki with generated table-of-contents sections.
- Migrated ADRs to the GitHub Wiki, consolidated remaining gap/footprint notes into the release documentation, and removed obsolete local audit artifacts.

---

## [1.0.0-rc1] - withdrawn

### Added
- **AWS Provider Expansion (Phase G)**: Added AWS Network Firewall and WAF v2 collectors; rules `AWS-NET-012` and `AWS-NET-013` are now live.
- **CISA ZTMM v2 Framework Mappings**: All 30 rule emissions now include CISA Zero Trust Maturity Model v2 pillar and control mappings.
- **Defender for Cloud Recommendations**: Added `_collect_defender_assessments()` and mapped defender assessments on the unified topology.
- **App Gateway Capacity Metrics**: Collector #9 in `_collect_network_metrics` and rule `AZ-NET-019` are now active.
- **Client Portal Hardening**: Implemented `deleteBlob()`, `generateSasUrl()`, and `cleanupExpiredDeliverables()` to secure the delivery pipeline.
- **Active Roadmap Priorities**: Integrated the following future tasks into the roadmap:
  - MCP integration
  - Draw.io integration
  - AWS assessment rules expansion
  - UI Update for new badging
  - Replatform to AWS

### Changed
- **Sprint 5 WCAG 2.1 / W3C / OWASP Audit Mitigation**: Resolved all 47 findings across the Next.js frontend:
  - **Accessibiity (WAI)**:
    - [WAI-01] Added `aria-hidden` and `aria-label` tags to navigation SVG icons.
    - [WAI-02] Replaced `title` attributes with descriptive `aria-label`, `aria-expanded`, and `aria-controls` on the sidebar toggle.
    - [WAI-03] Replaced the custom `sp-help-modal.tsx` with a fully accessible native dialog modal.
    - [WAI-04/05] Added `aria-expanded` and `aria-controls` to findings group headers and instances rows.
    - [WAI-06] Replaced label-caps `<p>` elements with semantic `<h2>`/`<h3>` headings.
    - [WAI-07] Added `<caption>`, `scope="col"`, and `scope="row"` markup to risk matrix tables.
    - [WAI-08] Added non-color indicators (border/underline) and `aria-pressed`/`aria-checked` to severity filter toggle buttons.
    - [WAI-09] Fixed color contrast for `text-navy-400` to exceed 4.5:1 ratio on light and dark mode.
    - [WAI-10] Added global `focus-visible` ring indicators to `globals.css` for interactive components.
    - [WAI-11] Implemented `role="progressbar"` and `aria-valuenow` on discovery progress bars.
    - [WAI-12] Fixed `<details>`/`<summary>` accessibility bugs for Firefox and NVDA compatibility.
    - [WAI-13] Injected descriptive `aria-label` properties on proportional severity segments.
    - [WAI-14] Added `(opens in new tab)` accessibility text to links with `target="_blank"`.
    - [WAI-16] Added a hidden skip-to-main-content skip link for screen readers.
    - [WAI-17] Added appropriate `aria-label` descriptors to sidebar `<aside>` and `<nav>` landmarks.
    - [WAI-19] Spinner SVGs marked with `aria-hidden="true"` and paired with `sr-only` live regions.
    - [WAI-20/21/23] Forms and selects updated with standard `autocomplete` fields, thicker focus rings, and step indicators.
  - **Security (OWA)**:
    - [OWA-01] Configured nonce-based Content Security Policy (CSP) headers in `next.config.ts` using middleware.
    - [OWA-02] Added per-user API rate limiting (5 requests / 60s) to Server Actions (AI generation and discovery triggers).
    - [OWA-03] Wrapped `deleteEngagement` trigger inside standard `<form>` to enforce CSRF validation.
    - [OWA-04] Restricted NextAuth development-grade cookie fallbacks to non-production environments.
    - [OWA-05] Mitigated timing attacks on the discovery-jobs API by rejecting unauthenticated requests before database lookup.
    - [OWA-06] Implemented magic-byte validation (validating headers, not just extensions) for uploaded documents.
    - [OWA-08] Hardened `lib/auth.ts` to enforce `useSecureCookies: true` in production.
    - [OWA-09] Replaced default native `confirm()` triggers with custom accessible modal dialog confirmation elements.
    - [OWA-10] Added Zod schemas to parse and validate database progress logs.
    - [OWA-12] Mapped raw Azure SDK exception strings to user-friendly messages.
    - [OWA-13/14] Expanded security headers (modern `Permissions-Policy` controls and Strict-Transport-Security preload directives).
  - **W3C Standards (W3C)**:
    - [W3C-01/12] Replaced dual logo instances with unified `<picture>` tag wrapping `next/image` to prevent CLS and duplicate requests.
    - [W3C-02] Appended `aria-hidden="true" focusable="false"` to all decorative SVGs.
    - [W3C-03] Registered standard CSS scrollbar styles side-by-side with webkit engines.
    - [W3C-04] Scoped font-smoothing parameters to preserve ClearType rendering on Windows.
    - [W3C-05] Injected root `<meta name="color-scheme">` tags to prevent flash on load.
    - [W3C-06] Added `@supports (backdrop-filter: blur(1px))` queries for Firefox glass backfalls.
    - [W3C-08] Augmented TypeScript typings module to handle custom CSS property `--bar-pct`.
    - [W3C-09/10] Set `rel="noopener noreferrer"` and unique `aria-label` tags on all deliverable link forms.
- **Sprint 4 Hardening**:
  - Wired Spoke-VNet peerings to emit `AZ-NET-005` if missing local gateways.
  - Configured `AZ-NET-006` rule to alert when subnets lack Flow Log logging.
  - Added FQDN resolution validation against RFC 1918 ranges for Private Endpoints.
- **Sprint 3 Hardening**:
  - Pinned `node:20-alpine` and `gitleaks-action` references in Dockerfiles and test actions to secure SHA digests.
  - Mapped Azure Front Door WAF Policies and added `AZ-NET-018` for Detection-mode WAF configs.
- **Sprint 2 Hardening**:
  - Collected live firewall rules, SNAT exhaustion levels, gateway bandwidth usage, and VNet IP utilization.
  - Hooked Azure Cost Management API and Log Analytics Traffic Analytics for east-west bandwidth tracking.
  - Integrated compliance mappings for HIPAA, FedRAMP, PCI-DSS, and ISO 27001.
- **Sprint 1 Hardening**:
  - Patched `_collect_private_endpoints()` IP collections and `vpn_client_pools` list manipulation bugs.
  - Implemented Spoke-to-Spoke firewall bypass checks (`AZ-NET-012`) and diagnostic settings checks (`AZ-NET-013`).

---

## [0.1.0] - 2026-04-14

### Added
- **Unified 3-Container Platform**:
  - `cna-web`: Next.js 15 frontend panel.
  - `cna-api`: FastAPI internal processing broker.
  - `cna-worker`: Python background tasks engine.
- **Terraform IaC modules**: Provisioning templates for all Azure networking, AI, databases, and container instances.
- **Automated Workflows (000–031)**: Checklists, OIDC credentials sync, fast-redeploy pipelines, and automatic variable updating.
- **OIDC Identity**: NextAuth v5 linked to Microsoft Entra ID with Analyst, Reviewer, Client, and Admin roles.
- **Sync Groups & Topology Merge**: Run isolated per-subscription discovery jobs; merge resources under one global assessment profile.
- **Unique Findings Count**: Deduplicated findings counting in the portal page.
- **Assessment Deliverables**: Supported 5 distinct deliverable documents, including full self-contained `COMPREHENSIVE_ASSESSMENT` HTML formats.
- **MS Learn Enrichment**: Injected live Microsoft Learn documentation matches into AI analysis pipelines.
- **Presentation Dashboard**: Radar charts, maturity indicators, compliance maps, and interactive topologies.

---
