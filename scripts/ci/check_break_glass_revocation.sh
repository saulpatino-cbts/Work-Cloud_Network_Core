#!/usr/bin/env bash
# CORE #322/#341: a deploy revokes break-glass durably; only a manual
# invocation can re-enable it.
#
# Run from apps/cna-web against a disposable, migrated database (the
# `migrations` job of 300-test-codebase). This owns synthetic rows on that DB.
set -euo pipefail

fixture_hash="$(node -e '
  const { randomBytes } = require("node:crypto");
  console.log(["pbkdf2", "sha256", 210000, randomBytes(16).toString("base64"),
    randomBytes(32).toString("base64")].join("$"));
')"
seed() { node prisma/seed-local-admin.js "$@"; }
expect_refusal() {
  if "$@"; then
    echo "FAIL: expected local admin operation to refuse" >&2
    exit 1
  fi
}

check_state() {
  TEST_PHASE="$1" FIXTURE_HASH="$fixture_hash" node -e '
  const assert = require("node:assert/strict");
  const { PrismaClient } = require("@prisma/client");
  const { LOCAL_ADMIN_EMAIL: email, LOCAL_ADMIN_DISABLED_KEY: key } = require("./prisma/local-admin-lifecycle");
  const p = new PrismaClient();
  const phase = process.env.TEST_PHASE;
  (async () => {
    const user = await p.user.findUnique({ where: { email } });
    if (phase === "collision-fixture") {
      assert.equal(user, null, "CI requires a fresh migrated database");
      await p.user.create({ data: { email } });
      return;
    }
    if (phase === "check-collision") {
      assert.equal(user?.isLocalAdmin, false);
      assert.equal(user.role, "ANALYST");
      assert.equal(user.passwordHash, null);
      await p.user.delete({ where: { id: user.id } });
      return;
    }

    assert.equal(user?.isLocalAdmin, true);
    assert.equal(user.role, "ADMIN");
    const disabled = phase === "revoked" || phase === "revoked-again";
    // Boolean checks avoid echoing stored hashes in assertion failures.
    assert.ok(disabled ? user.passwordHash === null : user.passwordHash === process.env.FIXTURE_HASH);
    assert.equal(Boolean(await p.appSetting.findUnique({ where: { key } })), disabled);
    const events = await p.auditEvent.findMany({ where: { targetId: key } });
    const revocations = events.filter((event) => event.action === "local-admin.revoke");
    const reactivations = events.filter((event) => event.action === "local-admin.reenable");
    assert.equal(revocations.length, phase === "seeded" ? 0 : phase === "revoked-again" ? 2 : 1);
    assert.equal(reactivations.length, phase === "enabled" || phase === "revoked-again" ? 1 : 0);
    for (const event of events) {
      assert.equal(event.outcome, "success");
      assert.equal(event.actorId, null);
      assert.equal(event.targetLabel, email);
    }
    if (revocations.length) {
      assert.ok(revocations.some((event) => event.metadata.source === "migrator" &&
        event.metadata.credentialsCleared === 1 && event.metadata.sessionsDeleted === 1));
    }
    if (phase === "revoked-again") {
      assert.ok(revocations.some((event) => event.metadata.source === "migrator" &&
        event.metadata.credentialsCleared === 0 && event.metadata.sessionsDeleted === 1));
    }
    if (reactivations.length) {
      assert.deepEqual(reactivations[0].metadata, { source: "manual-cli", changeRef: "CI-341" });
    }
    assert.equal(await p.session.count({ where: { userId: user.id } }), 0);
    if (phase === "seeded" || phase === "enabled") await p.session.create({
      data: { sessionToken: `ci-break-glass-${phase}`, userId: user.id, expires: new Date(Date.now() + 3600e3) },
    });
    if (phase === "enabled") {
      // Older revocation may have cleared the hash without clearing every
      // session. Blank deploy must still remove sessions for a null hash.
      await p.user.update({ where: { id: user.id }, data: { passwordHash: null } });
    }
  })().finally(() => p.$disconnect());'
}

check_state collision-fixture
LOCAL_ADMIN_PASSWORD="$fixture_hash" expect_refusal seed
check_state check-collision

LOCAL_ADMIN_PASSWORD="$fixture_hash" seed
check_state seeded
env -u LOCAL_ADMIN_PASSWORD node prisma/seed-local-admin.js &
first_revoke=$!
LOCAL_ADMIN_PASSWORD="   " seed &
second_revoke=$!
wait "$first_revoke"
wait "$second_revoke"
check_state revoked

LOCAL_ADMIN_PASSWORD="$fixture_hash" seed
LOCAL_ADMIN_PASSWORD="$fixture_hash" expect_refusal seed --reenable
LOCAL_ADMIN_PASSWORD="" expect_refusal seed --reenable --change-ref=CI-341
check_state revoked

LOCAL_ADMIN_PASSWORD="$fixture_hash" seed --reenable --change-ref=CI-341
LOCAL_ADMIN_PASSWORD="$fixture_hash" expect_refusal seed --reenable --change-ref=CI-341
check_state enabled
LOCAL_ADMIN_PASSWORD="$fixture_hash" seed
check_state revoked-again
LOCAL_ADMIN_PASSWORD="  " seed
check_state revoked-again
echo "OK: break-glass bootstrap, audit, revocation, reseed prevention and explicit re-enable"
