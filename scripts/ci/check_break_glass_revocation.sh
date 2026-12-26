#!/usr/bin/env bash
# CORE #322: removing LOCAL_ADMIN_PASSWORD must revoke break-glass.
#
# Run from apps/cna-web against a disposable, migrated database (the
# `migrations` job of 300-test-codebase). Seeds a local admin and a session for
# it, then runs the seed again with the variable unset, as a deploy after the
# secret was removed does, and fails unless the password hash is cleared and
# the session is gone. The seeded value is a placeholder, not a credential:
# nothing verifies it.
set -euo pipefail

placeholder="ci-placeholder-not-a-hash"
LOCAL_ADMIN_PASSWORD="$placeholder" node prisma/seed-local-admin.js

node -e '
  const { PrismaClient } = require("@prisma/client");
  const p = new PrismaClient();
  (async () => {
    const u = await p.user.findFirstOrThrow({ where: { isLocalAdmin: true } });
    await p.session.create({
      data: { sessionToken: "ci-break-glass-session", userId: u.id, expires: new Date(Date.now() + 3600e3) },
    });
  })().finally(() => p.$disconnect());'

env -u LOCAL_ADMIN_PASSWORD node prisma/seed-local-admin.js

node -e '
  const { PrismaClient } = require("@prisma/client");
  const p = new PrismaClient();
  (async () => {
    const u = await p.user.findFirstOrThrow({ where: { isLocalAdmin: true } });
    const sessions = await p.session.count({ where: { userId: u.id } });
    if (u.passwordHash !== null || sessions !== 0) {
      console.error("FAIL: break-glass survived an unset LOCAL_ADMIN_PASSWORD", {
        hashKept: u.passwordHash !== null,
        sessions,
      });
      process.exit(1);
    }
    console.log("OK: password cleared and sessions deleted");
  })().finally(() => p.$disconnect());'
