// @ts-check
// Container entrypoint of the web image (CMD in apps/cna-web/Dockerfile; CORE #251).
//
// CNA_WEB_TLS_MODE unset/blank/`off` (the default): loads the Next.js standalone
// server.js exactly as `node app/server.js` did before — same PORT, same HOSTNAME,
// same plain HTTP. `self-signed`: generates a key and certificate in memory (never
// written to disk), moves Next.js to loopback, and serves TLS on the original
// PORT through the forwarder in ./tls.mjs (the design note is there). Any other
// value fails closed: the container exits non-zero before anything listens.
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
} from "./tls.mjs";

/** The standalone server, relative to this file (/app/runtime → /app/app/server.js). */
const STANDALONE_SERVER = "../app/server.js";
const LOG_PREFIX = "[cna-web]";
/** Signals on which the forwarder stops accepting (Next.js drains on the same ones). */
const SHUTDOWN_SIGNALS = /** @type {const} */ (["SIGTERM", "SIGINT"]);
/** 128 + signal number: the exit status a default signal death would give. */
const SIGNAL_EXIT_CODES = { SIGTERM: 143, SIGINT: 130 };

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

  // Next.js reads PORT/HOSTNAME when server.js loads: loopback only from here on.
  process.env.PORT = String(TLS_UPSTREAM_PORT);
  process.env.HOSTNAME = TLS_UPSTREAM_HOST;
  require(STANDALONE_SERVER);

  const forwarder = await startTlsForwarder({
    key: material.keyPem,
    cert: material.certPem,
    listenHost,
    listenPort,
    upstreamHost: TLS_UPSTREAM_HOST,
    upstreamPort: TLS_UPSTREAM_PORT,
    log,
  });
  // On shutdown, stop accepting TLS connections at once; open ones keep flowing
  // while Next.js drains. Next.js (16.5.1, start-server.js) installs its own
  // SIGTERM/SIGINT handlers once it is ready, closes its server and exits — 143
  // on SIGTERM, as with `node app/server.js`. If a signal arrives before Next.js
  // has installed them, this handler is the only one and would otherwise swallow
  // the signal, so it exits with the default signal status itself.
  for (const signal of SHUTDOWN_SIGNALS) {
    process.once(signal, () => {
      forwarder.close();
      if (process.listenerCount(signal) === 0) process.exit(SIGNAL_EXIT_CODES[signal]);
    });
  }
  log(
    `${TLS_MODE_ENV}=${mode}: TLS on ${listenHost}:${listenPort} → Next.js on ${TLS_UPSTREAM_HOST}:${TLS_UPSTREAM_PORT}; ` +
      `in-memory certificate ${certificateFingerprint(material.certPem)} for ${material.dnsNames.join(", ")}, ` +
      `valid until ${material.notAfter.toISOString()}`,
  );
}

main().catch((err) => {
  console.error(`${LOG_PREFIX} refusing to start: ${err instanceof Error ? err.message : String(err)}`);
  process.exit(1);
});
