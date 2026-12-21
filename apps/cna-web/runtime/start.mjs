// @ts-check
// Container entrypoint of the web image (CMD in apps/cna-web/Dockerfile; CORE #251).
//
// CNA_WEB_TLS_MODE unset/blank/`off` (the default): loads the Next.js standalone
// server.js exactly as `node app/server.js` did before — same PORT, same HOSTNAME,
// same plain HTTP. `self-signed`: generates a key and certificate into a fresh
// mode-0700 directory under the OS temp dir, moves Next.js to loopback, and
// serves TLS on the original PORT through the forwarder in ./tls.mjs (the design
// note is there). Any other value fails closed: the container exits non-zero
// before anything listens.
import { createRequire } from "node:module";
import {
  DEFAULT_LISTEN_HOST,
  TLS_MODE_ENV,
  TLS_MODE_OFF,
  TLS_UPSTREAM_HOST,
  TLS_UPSTREAM_PORT,
  certificateFingerprint,
  generateSelfSignedCertificate,
  parseTlsMode,
  resolveListenPort,
  startTlsForwarder,
  writeTlsMaterial,
} from "./tls.mjs";

/** The standalone server, relative to this file (/app/runtime → /app/app/server.js). */
const STANDALONE_SERVER = "../app/server.js";
const LOG_PREFIX = "[cna-web]";

const require = createRequire(import.meta.url);

/** @param {string} message */
const log = (message) => console.log(`${LOG_PREFIX} ${message}`);

async function main() {
  const mode = parseTlsMode(process.env.CNA_WEB_TLS_MODE);
  if (mode === TLS_MODE_OFF) {
    require(STANDALONE_SERVER);
    return;
  }

  const listenPort = resolveListenPort(process.env.PORT);
  const listenHost = process.env.HOSTNAME || DEFAULT_LISTEN_HOST;
  if (listenPort === TLS_UPSTREAM_PORT) {
    throw new Error(`PORT ${listenPort} is reserved for the loopback Next.js server when ${TLS_MODE_ENV}=${mode}.`);
  }

  const material = generateSelfSignedCertificate();
  const files = writeTlsMaterial(material);
  // Best effort: runs on a normal exit. A SIGTERM ends the process by default
  // (exit 143, as with `node app/server.js`) and skips it; /tmp is container
  // scratch space and goes with the container either way.
  process.on("exit", files.cleanup);

  // Next.js reads PORT/HOSTNAME when server.js loads: loopback only from here on.
  process.env.PORT = String(TLS_UPSTREAM_PORT);
  process.env.HOSTNAME = TLS_UPSTREAM_HOST;
  require(STANDALONE_SERVER);

  await startTlsForwarder({
    key: material.keyPem,
    cert: material.certPem,
    listenHost,
    listenPort,
    upstreamHost: TLS_UPSTREAM_HOST,
    upstreamPort: TLS_UPSTREAM_PORT,
    log,
  });
  log(
    `${TLS_MODE_ENV}=${mode}: TLS on ${listenHost}:${listenPort} → Next.js on ${TLS_UPSTREAM_HOST}:${TLS_UPSTREAM_PORT}; ` +
      `certificate ${certificateFingerprint(material.certPem)} for ${material.dnsNames.join(", ")}, ` +
      `valid until ${material.notAfter.toISOString()}, written to ${files.dir}`,
  );
}

main().catch((err) => {
  console.error(`${LOG_PREFIX} refusing to start: ${err instanceof Error ? err.message : String(err)}`);
  process.exit(1);
});
