// Break-glass local admin seed step, run once per deploy from the migrator
// image (see Dockerfile "migrator" stage) right after `prisma migrate deploy`.
//
// Reads LOCAL_ADMIN_PASSWORD (a PBKDF2 hash string, never the plaintext —
// see lib/local-admin.ts and the appliance repositories'
// scripts/Initialize-CnaGitHubSecrets.ps1). Ordinary deploys may seed a
// never-seeded database or update an enabled account, but cannot un-revoke it.
//
// An unset or blank variable means the feature is off (CORE #322, Azure #38):
// any previously seeded local admin loses its password hash and every open
// session, so removing the secret and redeploying revokes break-glass instead
// of leaving the last seeded login working. Where no local admin was ever
// seeded there is nothing to revoke; first-time bootstrap remains possible.
//
// Plain CommonJS (not TypeScript): the migrator image only carries
// prisma/ + node_modules/, not a compiled lib/ tree, so this script must be
// self-contained and runnable directly with `node`.
const { PrismaClient } = require("@prisma/client");
const {
  LOCAL_ADMIN_EMAIL,
  LOCAL_ADMIN_DISABLED_KEY,
  lockLocalAdminLifecycle,
} = require("./local-admin-lifecycle");

const DISABLED = { key: LOCAL_ADMIN_DISABLED_KEY };
const USAGE = "Usage: node prisma/seed-local-admin.js [--reenable --change-ref=<reference>]";
const CHANGE_REF = /^--change-ref=([A-Za-z0-9][A-Za-z0-9._:/@-]{0,127})$/;
const HASH_FORMAT = /^pbkdf2\$sha256\$210000\$[A-Za-z0-9+/]{22}==\$[A-Za-z0-9+/]{43}=$/;

class Refusal extends Error {}

// The migrator does not load the web audit module. This path intentionally
// fails the transaction on an audit error. There is no authenticated app actor:
// the manual reference is operator-supplied, not a verified identity.
async function recordLocalAdminAudit(tx, action, metadata) {
  await tx.auditEvent.create({
    data: {
      action,
      outcome: "success",
      targetType: "AppSetting",
      targetId: LOCAL_ADMIN_DISABLED_KEY,
      targetLabel: LOCAL_ADMIN_EMAIL,
      metadata,
    },
  });
}

async function revoke(tx, disabled) {
  const admins = await tx.user.findMany({
    where: { isLocalAdmin: true },
    select: { id: true },
  });
  if (!admins.length) return;

  const scope = { id: { in: admins.map((admin) => admin.id) }, isLocalAdmin: true };
  const cleared = await tx.user.updateMany({
    where: { ...scope, passwordHash: { not: null } },
    data: { passwordHash: null },
  });
  const removed = await tx.session.deleteMany({ where: { user: scope } });
  if (!disabled) {
    await tx.appSetting.create({ data: { ...DISABLED, value: "true" } });
  }
  if (!disabled || cleared.count || removed.count) {
    await recordLocalAdminAudit(tx, "local-admin.revoke", {
      source: "migrator",
      credentialsCleared: cleared.count,
      sessionsDeleted: removed.count,
    });
  }
}

async function writeLocalAdminCredential(tx, user, passwordHash, changeRef) {
  if (user && (!user.isLocalAdmin || user.role !== "ADMIN" || user._count.accounts !== 0)) {
    throw new Refusal("Reserved local admin address belongs to an unexpected identity; refusing to modify it.");
  }
  if (!user && await tx.user.count({ where: { isLocalAdmin: true } })) {
    throw new Refusal("Unexpected local admin identity; refusing to provision another one.");
  }
  if (!HASH_FORMAT.test(passwordHash)) {
    throw new Refusal("LOCAL_ADMIN_PASSWORD must contain the supported PBKDF2 hash, not plaintext.");
  }
  if (user) {
    if (changeRef) await tx.session.deleteMany({ where: { userId: user.id } });
    if (user.passwordHash !== passwordHash) {
      await tx.user.update({ where: { id: user.id }, data: { passwordHash } });
    }
  } else {
    await tx.user.create({
      data: { email: LOCAL_ADMIN_EMAIL, name: "Local Admin", role: "ADMIN", isLocalAdmin: true, passwordHash },
    });
  }
}

async function reconcile(tx, passwordHash, changeRef) {
  await lockLocalAdminLifecycle(tx);
  const disabled = await tx.appSetting.findUnique({ where: DISABLED, select: { key: true } });
  if (!passwordHash) {
    await revoke(tx, disabled);
    return "Break-glass is disabled.";
  }

  const user = await tx.user.findUnique({
    where: { email: LOCAL_ADMIN_EMAIL },
    select: { id: true, isLocalAdmin: true, passwordHash: true, role: true, _count: { select: { accounts: true } } },
  });
  // Also recognize rows revoked by older migrator images, before the marker
  // existed. Never claim the reserved address if it belongs to an SSO user.
  const wasRevoked = disabled || (user?.isLocalAdmin && user.passwordHash === null);
  if (!changeRef && wasRevoked) {
    await revoke(tx, disabled);
    return "Break-glass remains disabled; ordinary deploy cannot re-enable it.";
  }
  if (changeRef && !wasRevoked) throw new Refusal("Break-glass is not disabled.");
  await writeLocalAdminCredential(tx, user, passwordHash, changeRef);
  if (changeRef) {
    if (disabled) await tx.appSetting.delete({ where: DISABLED });
    await recordLocalAdminAudit(tx, "local-admin.reenable", { source: "manual-cli", changeRef });
    return "Break-glass re-enabled and audited.";
  }
  return "Local admin account is up to date.";
}

async function main() {
  const args = process.argv.slice(2);
  const changeRef = args[0] === "--reenable" && args.length === 2 ? CHANGE_REF.exec(args[1])?.[1] : undefined;
  if (args.length && !changeRef) throw new Refusal(USAGE);
  const passwordHash = (process.env.LOCAL_ADMIN_PASSWORD || "").trim();
  if (changeRef && !passwordHash) throw new Refusal("Re-enable requires LOCAL_ADMIN_PASSWORD.");

  const prisma = new PrismaClient();
  try {
    const message = await prisma.$transaction((tx) => reconcile(tx, passwordHash, changeRef), {
      isolationLevel: "ReadCommitted",
    });
    console.log(`[seed-local-admin] ${message}`);
  } finally {
    await prisma.$disconnect();
  }
}

main().catch((err) => {
  // Prisma errors can echo query arguments. Never print a credential or URL.
  console.error("[seed-local-admin] Failed:", err instanceof Refusal ? err.message : "Database operation did not complete.");
  process.exitCode = 1;
});
