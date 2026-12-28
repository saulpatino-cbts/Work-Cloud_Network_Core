// Shared by the bare-Node migrator and the web sign-in route.
const LOCAL_ADMIN_EMAIL = "local-admin@cna.local";
const LOCAL_ADMIN_DISABLED_KEY = "auth.local-admin.disabled";

/** @param {import("@prisma/client").Prisma.TransactionClient} tx */
async function lockLocalAdminLifecycle(tx) {
  await tx.$executeRaw`SELECT pg_advisory_xact_lock(hashtext(${LOCAL_ADMIN_DISABLED_KEY}))`;
}

module.exports = { LOCAL_ADMIN_EMAIL, LOCAL_ADMIN_DISABLED_KEY, lockLocalAdminLifecycle };
