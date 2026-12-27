# CLAUDE.md — Cloud Network Core

Instructions for AI coding agents working in this repository. `README.md` is the
human intro page; this file states the rules an agent must not infer wrongly.

## What this repository is

This is the **core** of the Cloud Network Assessment (CNA) platform: the single
source of application code — `apps/cna-web`, `apps/cna-api` and the `cna` Python
package — and the pipeline that builds and publishes their container images
(`200-build-images.yml` → Docker Hub `<namespace>/cna`).

It is **internal, never customer-facing**: customers consume an appliance, not this
repository. The project's original repository, `Work-Cloud_Network_Assessment`, held this
code until 2026-09-18; its complete history is imported here and the repository has since
been deleted. Never open work there. Its issue and pull-request numbers survive
in the documents as historical references only — they name threads that no longer exist.

Deployment is not this repository's job. Each cloud has its own customer-facing
**appliance repository** that deploys and operates these images:

- Azure: <https://github.com/saulpatino-cbts/Work-Cloud_Network_Azure_Appliance>
- AWS: <https://github.com/saulpatino-cbts/Work-Cloud_Network_AWS_Appliance>

The appliances contain only their cloud's Terraform and deploy/update workflows.
They are structurally identical to each other; a feature lands **once, here**, in
the images, and both appliances pick it up. There is no Terraform and no deploy
workflow in this repository; the core keeps only `200-build-images`,
`300-test-codebase`, `310-release-version`, `370-registry-cleanup`,
`380-project-board` and `390-scan-images`. A deployment fix belongs in the
appliance (and its sibling), never here.

## Cross-repo change notification (mandatory)

The CNA platform is three repositories under `saulpatino-cbts`: this **core**,
the **AWS appliance**, and the **Azure appliance**. Any change here that touches
the core ↔ appliance contract below, the runtime contract, the image/catalog
schema, or anything both appliances consume **MUST notify BOTH appliances** — a
core change reaches both clouds. Notification is not optional and not implied:

1. Open (or update) a GitHub issue in **each** appliance repository describing
   the change, why it matters to that appliance, and the exact action it needs
   (numbered steps). Whoever works an appliance does the same back toward the
   core and the sibling.
2. Put every such issue on the shared board, **CNA Total Workboard**
   (`https://github.com/users/saulpatino-cbts/projects/1`), and link the sibling
   issues to each other.
3. Then do the mirror itself (link the sibling PRs) or leave the linked issues
   open, naming the repos and the exact change.

The direction of notification: **core → both appliances**; **one appliance →
the sibling appliance AND the core** when the change is shared-surface. Never
land a shared change in one repo silently.

> Board write note: the board is owned by the `saulpatino-cbts` *user* account.
> The `cna-workboard-bot` GitHub App can create issues but **cannot** write a
> user-owned Projects v2 board; board writes use the owner's own token. The
> backlog lives on this board; `TODO.md` and `REVIEW.md` no longer exist.

## The core ↔ appliance contract

Changing any of the following changes both appliances. Mirror the change into
**both** appliance repositories in the same change set (link the sibling PRs),
or leave linked board issues open naming them — never leave one side implied.

1. **Image tag scheme** on Docker Hub: `cna:{api,web,migrator}-sha-<7>`
   immutable tags plus floating `*-latest`; the CLI image is `cna:sha-<7>` /
   `cna:latest`.
2. **`.deployment-catalog/latest-build.json`** — fields `sha_tag`, `commit`,
   `built_at`, `run_id`, `images{cli,api,web,migrator}` (immutable tags)
   and `digests{cli,api,web,migrator}` (`docker.io/<ns>/cna@sha256:<64>`).
   Written and committed by `200-build-images.yml` (main only) after every image was
   built, pushed by digest, signed and attested. `200` runs **no vulnerability
   scan** — Docker Scout's backend needs an entitlement its keyless OIDC login lacks.
   `390-scan-images` scans every digest in this manifest with Grype after each main
   publish (and weekly) and fails on a fixable HIGH or CRITICAL finding, but it runs
   *after* `200` has published and tagged, so it detects rather than gates: it
   cannot stop a deploy. It also re-verifies each digest's signature and provenance
   against the identity item 5 describes, so it reads this manifest's `digests{}`
   — a change to that key or its form is a change to `390` too. Read by the
   appliances' image-update workflow, which deploys the combined form
   `docker.io/<ns>/cna:<role>-sha-<7>@sha256:<64>` — tag for people and for the
   web tier's image-update check, digest as the authoritative pull. Floating
   `*-latest` tags are never deployed.
   **Catalog v2** (board CORE #354; schema `.deployment-catalog/latest-build.schema.json`)
   adds `schema_version: 2`, `registries{}` and `evidence{}` without changing any
   v1 key. The `sha256` in `digests.<role>` is the role's identity in every
   registry. `registries.dockerhub` is the source. `registries.ecr` and
   `registries.acr` (vendor-owned) appear only once a mirror has copied each
   digest byte-for-byte, *copying* its OCI referrers with it and re-reading
   each destination digest. The pinned cosign (v3) stores the signature and
   attestation as Sigstore bundles attached as OCI 1.1 referrers
   (`evidence.signature_storage`: through the Referrers API, or the
   referrers-tag fallback `sha256-<hex>` index on a registry without it), so
   the mirror copies with referrers (e.g. `oras cp -r`, `regctl image copy
   --referrers`) and also copies any legacy `sha256-<hex>.sig` / `.att` tags an
   older digest carries. Nothing is re-signed, so one signer identity (item 5)
   covers every registry. A consumer pulls `<registry>@<digest>` and compares
   the digest it resolves. `evidence{}` states that every v2 digest carries the
   signed role annotation, SLSA v0.2 provenance and BuildKit's SPDX SBOM inside
   the signed index, and where the signature is stored; consumers require all
   of it from v2 on. Docker Hub is a
   fallback only when no registry is listed for the appliance's cloud or an
   explicit per-run fallback flag is set — never automatically after a failed
   vendor pull. A rollback target must be a digest `200` published (git
   history of this file). A v1 entry is served from Docker Hub only, and it is
   deployable only while the appliance's role requirement is off. The catalog
   is data, never a trust root.
3. **`repository_dispatch` event `cna-image-published`** with the manifest as
   `client_payload`, sent by `200-build-images.yml` to every repository listed in
   the `APPLIANCE_REPOS` variable (comma-separated names under this owner). It is
   a fast path only — the appliances also poll the manifest, so a failed dispatch
   is a warning, never a failed build.
4. **Runtime environment contract** the images read, injected by the appliances'
   Terraform: `CNA_AI_MODE` (`saas` | `byo-api`), `CNA_APPLIANCE_CLOUD`
   (`azure` | `aws`), `CNA_AI_ENGINE_DEFAULT`, `CNA_BYO_AI_PROVIDERS` (required
   in `byo-api`: a nonempty JSON array of unique `anthropic` / `openai` ids,
   with a compatible default; ignored in `saas`), the SaaS engine variables
   (`AZURE_OPENAI_*` on Azure, `CNA_BEDROCK_*` on AWS), and
   `CREDENTIAL_ENCRYPTION_KEY` and the optional decrypt-only keyring
   `CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS` (web only), and the independent
   `CNA_BYO_KEY_ENCRYPTION_KEY` and optional `CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS`
   (web and API in `byo-api`, CORE #346). Do not give the API the cloud keyring.
   For either keyring, roll a new key out decrypt-only to every
   consuming replica before making it current, or a replica cannot read what
   another wrote; a rotation is finished only when every old-key replica is
   drained and a re-encrypt dry run started after that exits 0 with `stale=0`
   and `failed=0`. Existing BYO rows require a quiesced re-encrypt from the cloud
   keyring before resuming service; see `.env.example` for the runbooks. The
   runtime contract also includes the image-update
   check inputs the web tier reads (`CNA_WEB_IMAGE`, `CNA_IMAGE_REGISTRY_USERNAME`,
   `CNA_IMAGE_REGISTRY_TOKEN`, `CNA_APPLIANCE_REPO`, optional
   `CNA_IMAGE_UPDATE_CHECK_INTERVAL_MINUTES`), and the web tier's opt-in
   `CNA_WEB_TLS_MODE` (`off` default | `self-signed`; CORE #251). `CNA_BUILD_SHA` is baked into every
   image by `200-build-images.yml`, never injected. The authoritative inventory is
   `.env.example`.
5. **Image signatures and provenance.** `200-build-images.yml` signs every
   published digest with cosign, keyless, under its own OIDC identity
   `https://github.com/<owner>/<this repo>/.github/workflows/200-build-images.yml@refs/heads/main`
   (issuer `https://token.actions.githubusercontent.com`), and attaches
   BuildKit's SLSA v0.2 provenance as a cosign attestation (type
   `slsaprovenance02`, `predicate.builder.id` = the run URL). It also signs the
   image's **role** as a cosign annotation, `cosign sign -a role=<cli|api|web|
   migrator>` (CORE #207). All four images are pushed by digest into the one
   repository, so the signed subject name is identical for every role and the
   role tags are applied afterwards by `tag-images` — registry metadata, not
   signed material. Without the annotation a signature proves only that this
   repository built *something*. The appliances do check the role, against the
   reference's **tag** prefix, and `verify_image_signature.sh` states that
   check's limit itself: "a consistency check on the reference, not
   cryptographic proof of the role: a tag is metadata the registry holds, not
   something the core signed." The annotation makes the role signed material.
   `cosign attest` has no `-a` flag, so `sign` is the only carrier; the
   attestation cannot assert the role. The core's own `390-scan-images`
   re-verifies with `cosign verify -a role=<manifest key>`, which fails closed.
   Since CORE #361 `200` also signs `-a commit=<full core sha>` (the commit the
   `*-sha-<7>` tag and the catalog `commit` name), and `390` re-verifies it with
   `-a commit=<manifest commit>`, so an appliance can bind its schema-floor check
   to the signed commit instead of the tag. Like the role, an appliance requires
   the commit only behind an opt-in variable (`REQUIRE_SIGNED_IMAGE_COMMIT`,
   default off; AWS #238, Azure #193) until every rollback-reachable digest
   carries the annotation, because pre-#361 digests have none.
   **Requiring the role in an appliance is a separate, opt-in phase.** Every
   digest published before CORE #207 carries no annotation, so an appliance that
   demanded one could not deploy or roll back to any of them — an unprovable
   control turned into an outage during an incident rollback. Each appliance
   gains the requirement behind a variable defaulting to off, flipped only once
   the oldest rollback-reachable digest carries the annotation. Both appliances
   verify all three — signature, attestation, builder — before any deploy
   (`210`, `220`) and before the portal publish runs the CLI image (`320`),
   against their `IMAGE_SIGNING_IDENTITY` variable. Renaming or
   moving this repository, this workflow file, or its default branch changes
   the identity and breaks every appliance until that variable is updated; the
   cosign release (`COSIGN_VERSION`) is pinned in **eight** workflow files that
   must be bumped together: this repository's `200-build-images.yml` (signs)
   and `390-scan-images.yml` (re-verifies), and `210-deploy.yml`,
   `220-fast-redeploy.yml` and `320-publish-portal.yml` in *each* appliance
   (verify before deploy, and before the publish container gets a cloud
   session). Each
   repository guards its own pins — `tests/unit/test_scan_workflow.py` here,
   `scripts/ci/test_workflow_regressions.py` in both appliances — asserting
   that its files agree with one another and that this file still names the
   right number. Nothing in CI compares the three repositories against each
   other, so a bump is a human job in all three.
   `scripts/ci/cosign_pin_manifest.py` (board CORE #257) records the agreed
   release and all eight files: a core bump is red until its `COSIGN_RELEASE`
   moves too, and `--sibling <appliance checkout>` (twice) checks every
   workflow at each appliance's last-fetched `origin/main` locally. That is
   reviewability plus a one-command local parity check, not CI proof. Count **files**, not workflows and
   not repositories: the count was once documented as four (each appliance
   counted once), and the AWS appliance's `320` pin then sat unnoticed in a
   job's `env` and drifted a release behind while every guard stayed green.
6. **Portal publication inputs (`320`).** The engagement bundle is
   `engagement-bundle-<engagement_id>-<environment>.tar.gz` from `cna bundle
   create`, run by one approved producer workflow on `refs/heads/main` in each
   appliance, uploaded as the artifact of that name and attested with
   `actions/attest-build-provenance`. `320` takes the producer `run_id`,
   downloads only from that run, runs `gh attestation verify --signer-workflow
   … --source-ref refs/heads/main`, then `cna bundle extract --expected-sha256`
   before any cloud login (board CORE #351). `cna publish run` then reads the
   write-once DD-019 anchor `.cna-first-delivery.json` in the publish storage
   and exits 3 on any refusal (board CORE #350). The bundle schema
   (`bundle-manifest.json`, `schema_version` 1; the deliverable manifest at
   `<engagement_id>/reports/deliverable_manifest.json`, marked
   `"path_base": "engagement"`), the command names and exit status are the
   contract; `cna/delivery_portal/engagement_bundle.py`,
   `bundle_extract.py` and
   `first_delivery.py` are authoritative.

## AI engine rules

- Engine ids are `azure-openai`, `bedrock`, `anthropic`, `openai`. The selection
  rules live in `apps/cna-web/lib/ai-engine-rules.ts` and
  `cna/ai_engine/chat_agent.py` and are pinned by **one shared vector table**
  (`ai-engine-rules.test.ts`, `tests/unit/test_chat_agent.py`). Change both
  files and both tests together.
- `saas` mode uses the cloud-native engine for the appliance's cloud. `byo-api`
  mode uses admin-entered Anthropic/OpenAI keys. Those keys are the **only**
  secrets entered in the app UI; they are AES-256-GCM encrypted
  (`apps/cna-web/lib/crypto.ts` ↔ `cna/core/credential_crypto.py`, kept
  byte-compatible by a Node-generated test vector) and stored as `AppSetting`
  rows `ai.byo.<provider>.{apiKey,keyHint,model}`. Never log, return, or
  persist a decrypted key anywhere else; never accept one through env,
  Terraform, or a workflow input.
- Model ids are settings/variables with code defaults, never inline literals at
  call sites. Verify current ids before changing a default.

## Repository conventions that agents get wrong

- **Documents:** `README.md`, `CHANGELOG.md` and this `CLAUDE.md` are the only
  markdown files (plus at most one temporary release-push document).
  `scripts/validate_documentation_model.py` enforces this in CI. Long-form docs
  go to the GitHub Wiki. Content determines destination, not filename. The
  backlog and every human decision live on the CNA Total Workboard, not in
  files; a bare `T-###` / `R-###` in a code comment or the CHANGELOG is an id
  from this repository's retired `TODO.md` / `REVIEW.md`, and the matching board
  issue title starts with `CORE T-###` / `CORE R-###`.
- **Never hardcode a value at a call site.** Declare it (`DiscoveryOptions`
  field, module-level constant, setting) and resolve at runtime.
- **Python dependencies are locked.** `uv.lock` is the resolution every Python
  image installs (`uv export --locked` + `--require-hashes`); after editing a
  dependency, extra or dependency group in `pyproject.toml`, run `uv lock` and
  commit both files — `300-test-codebase` fails on drift. Never edit `uv.lock`
  by hand, and never add a package to a Dockerfile with a bare `pip install`.
  Every shipped final stage runs the distro security upgrade (`apt-get upgrade`
  in the Python images, `apk upgrade` in the web and migrator images) on top of
  the digest-pinned base, behind the per-run `PUBLISH_CACHE_BUST` build argument
  every image build in `200-build-images` and `300-test-codebase` passes, and
  keeps it: a security fix reaches the Debian and
  Alpine mirrors before the official image is rebuilt with it, and a digest bump
  clears a `390-scan-images` (Grype) finding on a base package only after that
  rebuild, which can lag days or weeks (`TODO.md` T-727, reversing T-702's rule;
  the same policy as `saulpatinojr/HCW-NetworkEyes_App` T-741). Dependabot's
  digest bump still moves the base; `tests/unit/test_image_security_upgrade.py`
  fails if a shipped stage drops the upgrade. The uv
  version is pinned in the `FROM ghcr.io/astral-sh/uv:… AS uv` stage of each
  Python Dockerfile and the `uv==` steps of `300-test-codebase.yml`; when
  Dependabot bumps the stage, move the workflow pins with it.
- **Workflows are numbered in bands** (`000` bootstrap, `100` validation, `200`
  build/deploy, `300` test/release/ops). Numbers are stable across core and
  both appliances; never renumber, reference by filename. The core owns `200`,
  `300`, `310`, `370`, `380`, `390`; every other number belongs to the
  appliances. `380-project-board` is the one workflow all three repositories
  share: same number, same job, same shell body, differing only in the header
  comment, because each repository files its own issues and pull requests on
  the one shared board. It gates nothing and must never fail an item.
- **Every GitHub Action is pinned to a SHA digest.** Secret scanning in CI is
  **two gating detect-secrets jobs**, both in `300-test-codebase`, and neither
  is `continue-on-error`:
  - `pre-commit run detect-secrets --all-files` over the **working tree**,
    failing on any finding not in `.secrets.baseline`;
  - `python3 scripts/ci/scan_git_history_secrets.py` over **git history**
    (board CORE #230), with `fetch-depth: 0`, failing on any finding not in
    `.secrets.history-baseline.json`.

  The two share one plugin set (both read `.secrets.baseline`) and one path
  scope (both read the `exclude:` regex of the detect-secrets hook in
  `.pre-commit-config.yaml`), so arming a plugin arms both and they cannot
  drift. The plugin set includes `Base64HighEntropyString`, `OpenAIDetector`
  and a custom `AnthropicKeyDetector` (`scripts/secret_plugins/`) — a BYO AI
  key is no longer caught only by keyword proximity.

  **Never add a row to either baseline to make a build green.** A real
  credential in history is rotated by the owner first; only then is it
  recorded, with `python scripts/ci/scan_git_history_secrets.py
  --write-baseline`, and the `audit` block in
  `.secrets.history-baseline.json` says what every class of row is. Both
  baselines hold SHA-1 hashes and never a value, and the history one is out of
  scope for both gates (named in the hook's `exclude:` **and** in the
  baseline's own `should_exclude_file`, because the hook's `exclude:` only
  filters the file list pre-commit builds and a bare `detect-secrets scan`
  would otherwise feed its hashes back as findings).

  `gitleaks` runs as a local pre-commit hook and in CodeRabbit
  (`.coderabbit.yaml`) — its CI job was deleted (board CORE #161): it was
  `continue-on-error` at both job and step, and the container ran as root over
  a checkout owned by another uid, so git refused the work tree and it
  reported "no leaks found" after scanning zero commits. Do not reinstate it,
  and do not loosen the history scanner's coverage assertion: it fails rather
  than passes when it reads nothing, reads less than it selected, or cannot
  find the canaries it plants for each armed plugin.
- **Secrets** travel as GitHub secrets → OIDC / Key Vault / Secrets Manager →
  container secrets (injected by the appliances' Terraform). Never on a command
  line, never in a `workflow_dispatch` input, never committed.
- **Vendored agent configuration** under `.claude/`, `.agents/`, `.codex/`, `.kiro/` is
  not project source and must never contain project-specific facts.
- Start with the CNA Total Workboard when picking up work; an item whose
  **Waiting on** is `Human decision` needs a human before work starts.
- **Working a backlog item** (a board issue): spec → a specialist implements → a
  *different* agent verifies adversarially → findings folded → checks → docs →
  draft PR; humans merge. Definition of done in this repository, on the final
  tree — the gates `300-test-codebase` runs: `pre-commit run ruff --all-files`
  and `pre-commit run ruff-format --all-files` (board CORE #254 — 300 runs ruff
  *through* pre-commit, so the hook's `rev:` in `.pre-commit-config.yaml` is the
  one place the ruff version is declared and `pyproject.toml`'s dev group pins
  exactly that; `ruff check .` / `ruff format --check .` from the dev
  environment is the same binary and still fine to run);
  `ty check` (gating since board CORE #214 — it must
  stay at "All checks passed!", and it runs in the `test` job because every
  finding it has produced was a dependency-surface mismatch that only appears
  with the azure-* SDKs installed); `pytest tests/unit/ --cov=cna --cov=apps
  --cov-fail-under=80`; `pre-commit run detect-secrets --all-files` (the hook
  rewrites line numbers in `.secrets.baseline` — stage it and re-run);
  `python scripts/ci/scan_git_history_secrets.py` (the history gate; it needs a
  real `.git` directory and full history, so run it from a clone, not a
  worktree with a shallow or borrowed object store);
  `scripts/validate_documentation_model.py`, `scripts/validate_module_deps.py`
  and `scripts/validate_shape_catalog.py`; `uv lock --check` and `pip-audit
  --strict --require-hashes` on the locked export when `pyproject.toml` or
  `uv.lock` changed; `npm run lint`, `npm run typecheck` and `npm test` in
  `apps/cna-web` when it changed. Local only (not CI gates): `actionlint` on
  every changed workflow; the Docker build smoke test runs in CI alone. A
  change to contract items 1–5 above lands in both appliances in the same
  change set, byte-identical in the shared files. Never merge; when the session
  also holds an appliance checkout, never `terraform apply` or flip `ai_mode`.
