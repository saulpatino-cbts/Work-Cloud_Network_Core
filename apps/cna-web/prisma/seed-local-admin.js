// Break-glass local admin seed step, run once per deploy from the migrator
// image (see Dockerfile "migrator" stage) right after `prisma migrate deploy`.
//
// Reads LOCAL_ADMIN_PASSWORD (a PBKDF2 hash string, never the plaintext —
// see lib/local-admin.ts and the appliance repositories'
// scripts/Initialize-CnaGitHubSecrets.ps1) and
// upserts the single local admin User row.
//
// An unset or blank variable means the feature is off (CORE #322, Azure #38):
// any previously seeded local admin loses its password hash and every open
// session, so removing the secret and redeploying revokes break-glass instead
// of leaving the last seeded login working. Where no local admin was ever
// seeded this changes nothing.
//
// Plain CommonJS (not TypeScript): the migrator image only carries
// prisma/ + node_modules/, not a compiled lib/ tree, so this script must be
// self-contained and runnable directly with `node`.
const { PrismaClient } = require("@prisma/client");

const LOCAL_ADMIN_EMAIL = "local-admin@cna.local";

async function main() {
  const passwordHash = (process.env.LOCAL_ADMIN_PASSWORD || "").trim();

  const prisma = new PrismaClient();
  try {
    if (!passwordHash) {
      const revoked = await prisma.$transaction(async (tx) => {
        const admins = await tx.user.findMany({
          where: { isLocalAdmin: true, passwordHash: { not: null } },
          select: { id: true },
        });
        if (admins.length === 0) return { users: 0, sessions: 0 };
        const ids = admins.map((a) => a.id);
        const sessions = await tx.session.deleteMany({ where: { userId: { in: ids } } });
        await tx.user.updateMany({ where: { id: { in: ids } }, data: { passwordHash: null } });
        return { users: ids.length, sessions: sessions.count };
      });
      if (revoked.users > 0) {
        console.warn(
          `[seed-local-admin] LOCAL_ADMIN_PASSWORD not set — break-glass revoked: cleared the password of ${revoked.users} local admin account(s) and deleted ${revoked.sessions} session(s).`
        );
      } else {
        console.log("[seed-local-admin] LOCAL_ADMIN_PASSWORD not set — break-glass is off; no local admin to revoke.");
      }
      return;
    }

    await prisma.user.upsert({
      where: { email: LOCAL_ADMIN_EMAIL },
      create: {
        email: LOCAL_ADMIN_EMAIL,
        name: "Local Admin",
        role: "ADMIN",
        isLocalAdmin: true,
        passwordHash,
      },
      update: {
        passwordHash,
        isLocalAdmin: true,
        role: "ADMIN",
      },
    });
    console.log("[seed-local-admin] Local admin account is up to date.");
  } finally {
    await prisma.$disconnect();
  }
}

main().catch((err) => {
  console.error("[seed-local-admin] Failed:", err);
  process.exit(1);
});
