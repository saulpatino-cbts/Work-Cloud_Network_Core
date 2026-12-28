# ── Stage 0: drawio-webapp ───────────────────────────────────────────────────
# The diagram editor, self-hosted (CORE #183). The appliance must never hand a
# customer's network topology to third-party code it cannot pin, and must keep
# working with no public egress, so draw.io is a static asset bundle of this
# image instead of an iframe of the public embed service.
#
# No new tier: these are files under public/, served by the web container that
# already exists. The fetch is pinned by release tag AND sha256 in
# scripts/drawio-webapp.pin.mjs and aborts on a digest mismatch, the same control
# the API and CLI images already apply to the draw.io desktop .deb. Pruned from
# ~147 MiB to ~46 MiB; the script fails if any file the editor actually
# requests went missing.
#
# Deliberately NOT given PUBLISH_CACHE_BUST: the artifact is immutable at its
# digest, so rebuilding the layer every run would re-download 54 MiB for a
# byte-identical result.
FROM node:26.15.1-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS drawio-webapp
WORKDIR /src
COPY scripts/drawio-webapp.pin.mjs scripts/fetch-drawio-webapp.mjs ./scripts/
RUN node scripts/fetch-drawio-webapp.mjs /drawio

# ── Stage 1: deps ────────────────────────────────────────────────────────────
FROM node:26.15.1-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS deps
WORKDIR /app

# Install native build tools (needed by some optional Prisma packages).
RUN apk add --no-cache libc6-compat

COPY package.json package-lock.json* ./
RUN npm ci --legacy-peer-deps

# ── Stage 2: prod-deps ───────────────────────────────────────────────────────
# The same lockfile, resolved without the dev set: `npm ci --omit=dev` installs
# exactly package-lock.json's production tree, so the migrator image below
# carries no eslint, typescript, vite or vitest — and none of their transitive
# minimatch/brace-expansion copies, which 390-scan-images kept reporting against
# an image that never runs a linter (TODO.md T-716). `prisma` is a production
# dependency in package.json precisely because of this stage: the migrator's
# entrypoint runs `node_modules/.bin/prisma migrate deploy`, so the CLI and its
# whole hoisted tree (@prisma/config, @prisma/engines, c12, effect, …) must
# survive the prune. Nothing else moved: the web runner stage copies only
# .prisma and @prisma, so the CLI still never reaches the runtime image.
#
# --legacy-peer-deps as in the deps stage above; `npm ci` is lockfile-only and
# fails rather than silently re-resolving, so this tree and the deps tree are
# the same resolution minus the dev set.
FROM node:26.15.1-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS prod-deps
WORKDIR /app

RUN apk add --no-cache libc6-compat

COPY package.json package-lock.json* ./
RUN npm ci --omit=dev --legacy-peer-deps

# ── Stage 3: builder ─────────────────────────────────────────────────────────
FROM node:26.15.1-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS builder
WORKDIR /app

COPY --from=deps /app/node_modules ./node_modules
COPY . .

# Generate Prisma client before building.
RUN npx prisma generate

# Pin draw.io shape catalog to ALLOWED_LIBS (azure2 + aws4) at build time.
# This is layer #1 of the triple-enforced icon-library pinning; the route
# handler and the Python client re-filter on every call.
RUN node scripts/filter-shape-index.mjs lib/drawio-mcp/shape-index.json

ENV NEXT_TELEMETRY_DISABLED=1

RUN npm run build

# ── Stage 4: migrator ─────────────────────────────────────────────────────────
# Standalone image used exclusively to run `prisma migrate deploy` once per
# deployment (via workflow 210). Keeping CLI deps out of the runtime image avoids
# chasing Prisma's transitive dep tree (effect, fast-check, etc.) across upgrades.
FROM node:26.15.1-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS migrator
# Licence statement (board CORE #184; tests/unit/test_image_licence_label.py): Apache-2.0, the repository LICENSE.
LABEL org.opencontainers.image.licenses="Apache-2.0"
WORKDIR /app

# Alpine's security updates first (`apk upgrade`, deliberate: TODO.md T-727, which reverses T-702's "no upgrade"
# rule). The base is pinned by digest, but a fix reaches Alpine's main repository before the official node image
# is rebuilt with it: on 2026-11-12 390-scan-images failed this image and the runner on CRITICAL CVE-2026-4738 in
# zlib 1.3.2-r1, fixed in 1.4-r0 in Alpine v3.24/main, which no node:26-alpine digest carried. Dependabot's
# digest bump still moves the base; the cost is that two builds of one commit on different days can differ in
# their Alpine packages, and the controls are 390-scan-images and tests/unit/test_image_security_upgrade.py.
# PUBLISH_CACHE_BUST is a per-run value 200-build-images.yml and the pull-request builds in 300-test-codebase.yml
# pass (run id and attempt); naming it in the command changes this RUN's cache key on every run, so a rebuild of
# the same commit cannot reuse an older upgrade result from the Actions build cache. BuildKit then also rebuilds
# every later layer of the stage (build time and Actions cache churn, accepted). Unset on a local build (cached).
ARG PUBLISH_CACHE_BUST=
RUN printf 'upgrade run: %s\n' "${PUBLISH_CACHE_BUST}" \
 && apk upgrade --no-cache \
 && apk add --no-cache libc6-compat

# The bundled npm CLI is unused here (prisma is invoked directly via
# node_modules/.bin) and periodically carries fixable CVEs in its own
# vendored deps (tar, brace-expansion, undici) — strip it.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack

# Non-root user for the migrator (IMG-002). This container receives the DB-owner
# connection string and the local-admin hash, so it must not run as uid 0.
# Mirror the runner stage's uid/gid 1001.
RUN addgroup --system --gid 1001 nodejs \
 && adduser --system --uid 1001 nextjs

# `prisma migrate deploy` needs the full Prisma CLI dependency tree, not just the
# prisma/@prisma/.prisma directories: prisma@6.19.3 depends on @prisma/config
# (c12, effect, deepmerge-ts, empathic) and @prisma/engines (fetch-engine,
# get-platform, debug), and npm hoists all of those to the top-level
# node_modules rather than nesting them under prisma/ or @prisma/. Copying only a
# hand-picked subset breaks the CLI at runtime, so take a whole tree — but the
# PRODUCTION tree from prod-deps, not the builder's, so the dev set stays out
# (TODO.md T-716). seed-local-admin.js also needs @prisma/client from this tree.
COPY --from=builder --chown=nextjs:nodejs /app/prisma ./prisma
COPY --from=prod-deps --chown=nextjs:nodejs /app/node_modules ./node_modules

# The generated Prisma client, over the production tree. `npm ci` in prod-deps
# runs @prisma/client's postinstall with no schema in the context, so it leaves
# only a stub; the real client is what `npx prisma generate` produced in the
# builder from prisma/schema.prisma. `migrate deploy` does not need it,
# seed-local-admin.js (`require("@prisma/client")`) does.
#
# The stub is removed rather than copied over: COPY of a directory merges, so a
# file the stub wrote and the real client does not would survive and could
# shadow resolution. Two stages' trees meet here, so leave nothing ambiguous.
RUN rm -rf ./node_modules/.prisma
COPY --from=builder --chown=nextjs:nodejs /app/node_modules/.prisma ./node_modules/.prisma

# Small, reviewable entrypoint copied executable, replacing the inline sh -c.
COPY --chmod=755 prisma/migrate.sh ./prisma/migrate.sh

# Prisma CLI checkpoint telemetry would try to write under $HOME, which the
# migrator user does not have; disable it explicitly.
ENV CHECKPOINT_DISABLE=1
USER nextjs

CMD ["./prisma/migrate.sh"]

# ── Stage 5: runner ──────────────────────────────────────────────────────────
FROM node:26.15.1-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS runner
# Licence statement (board CORE #184; tests/unit/test_image_licence_label.py): Apache-2.0, the repository LICENSE; no font file ships.
LABEL org.opencontainers.image.licenses="Apache-2.0"
WORKDIR /app

ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
ENV PORT=3000
ENV HOSTNAME="0.0.0.0"

# Alpine's security updates (`apk upgrade`, TODO.md T-727): see the migrator stage above for why, and for the
# per-run PUBLISH_CACHE_BUST, which makes this RUN and every later layer of the stage rebuild on each CI run.
ARG PUBLISH_CACHE_BUST=
RUN printf 'upgrade run: %s\n' "${PUBLISH_CACHE_BUST}" \
 && apk upgrade --no-cache

# Add a non-root user for Container Apps security best practices.
RUN addgroup --system --gid 1001 nodejs
RUN adduser --system --uid 1001 nextjs

# The bundled npm CLI is unused here (CMD invokes node directly) and
# periodically carries fixable CVEs in its own vendored deps (tar,
# brace-expansion, undici) — strip it.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack

# Because outputFileTracingRoot is set to the repo root (two levels above the
# app dir), Next.js mirrors the /app path inside .next/standalone — so the
# server entry point lands at .next/standalone/app/server.js, not
# .next/standalone/server.js.  All assets must be placed relative to server.js.
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/public          ./app/public
# The self-hosted draw.io editor, from the pinned stage above rather than from
# the build context: a developer who ran fetch-drawio-webapp.mjs locally must
# not be able to ship an unpinned copy (.dockerignore also excludes it).
COPY --from=drawio-webapp --chown=nextjs:nodejs /drawio ./app/public/drawio
COPY --from=builder --chown=nextjs:nodejs /app/.next/static    ./app/.next/static

# Prisma runtime only — @prisma/client + generated query engine.
# The Prisma CLI is intentionally excluded; migrations run from the
# migrator stage in workflow 210 before this container is deployed.
# Node.js walks the directory tree, so modules at /app/node_modules are
# found by the server running from /app/app/server.js.
COPY --from=builder /app/node_modules/.prisma ./node_modules/.prisma
COPY --from=builder /app/node_modules/@prisma ./node_modules/@prisma

# Entrypoint, opt-in TLS and health probe (CORE #251). Owned by root and not
# writable by the nextjs user: the process that serves requests cannot rewrite
# the code that decides whether it speaks TLS. No certificate or key is baked
# in; one is generated at container start when CNA_WEB_TLS_MODE=self-signed.
COPY --from=builder /app/runtime/start.mjs /app/runtime/tls.mjs /app/runtime/healthcheck.mjs ./runtime/

RUN chown -R nextjs:nodejs ./node_modules/.prisma ./node_modules/@prisma

# Credential re-encrypt job (CORE #165, DATA-006), run after a key rotation as a
# one-off container on this image with the web container's env:
#   node credential-tools/scripts/reencrypt-credentials.mjs           (dry run)
#   node credential-tools/scripts/reencrypt-credentials.mjs --apply   (rewrite)
# It runs here, not in the migrator, because this image already holds the
# keyring and the app's DATABASE_URL, while the migrator holds the DB-owner
# credential and no key. Node runs lib/crypto.ts directly (type stripping), so
# the job uses the very module the app encrypts with. Root-owned: readable, but
# not writable, by the nextjs user.
COPY --from=builder /app/lib/crypto.ts /app/lib/credential-reencrypt.ts ./credential-tools/lib/
COPY --from=builder /app/scripts/reencrypt-credentials.mjs ./credential-tools/scripts/

# Legacy provider error text scrub (CORE #324), a one-off data job the owner
# schedules after a database backup, with the web container's env:
#   node provider-text-tools/scripts/scrub-legacy-provider-text.mjs           (dry run)
#   node provider-text-tools/scripts/scrub-legacy-provider-text.mjs --apply   (rewrite)
# It rewrites stored legacy text with exactly the redaction the pages already
# apply, so it ships those very modules: the scrub module's runtime import
# closure, pinned by lib/legacy-provider-text-scrub.test.ts. Root-owned.
COPY --from=builder /app/lib/legacy-provider-text-scrub.ts /app/lib/legacy-provider-text-values.ts /app/lib/discovery-block.ts /app/lib/discovery-job-display.ts /app/lib/summarize-error.ts /app/lib/aws-refusal-messages.ts /app/lib/aws-auth-mode.ts /app/lib/azure-discovery-permissions.ts ./provider-text-tools/lib/
COPY --from=builder /app/scripts/scrub-legacy-provider-text.mjs ./provider-text-tools/scripts/

# Commit the image was built from (200-build-images passes github.sha). The web
# tier compares it with the newest published build (Admin → Updates); empty
# for local builds, which report the running build as unknown.
ARG CNA_BUILD_SHA=
ENV CNA_BUILD_SHA=${CNA_BUILD_SHA}

USER nextjs

EXPOSE 3000

# Liveness for orchestrators (Container Apps/ECS/AKS): probe the purpose-built
# /api/health endpoint rather than "/", which triggers a full auth() DB session
# lookup and RSC render on every check (IMG-009). Pass on status < 500 or
# exactly 503 (DB down), which still counts as live. Uses node (no curl in
# the runtime image), over HTTP — or HTTPS when CNA_WEB_TLS_MODE=self-signed, so
# the probe exercises the listener the ingress uses (CORE #251).
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD ["node", "runtime/healthcheck.mjs"]

# runtime/start.mjs loads the standalone server (/app/app/server.js, due to
# outputFileTracingRoot path mirroring) unchanged when CNA_WEB_TLS_MODE is unset
# or `off`; with `self-signed` it generates a per-start certificate in memory and
# terminates TLS on PORT in front of it (design note in runtime/tls.mjs, CORE #251).
CMD ["node", "runtime/start.mjs"]
