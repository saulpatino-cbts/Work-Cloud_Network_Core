// @ts-check
// Opt-in TLS on the ingress → web hop (board CORE #251).
//
// WHERE TLS TERMINATES, AND WHY HERE. Both appliances terminate the browser's TLS
// at their ingress (AWS ALB, Azure Container Apps) and used to reach this container
// over plain HTTP. With CNA_WEB_TLS_MODE=self-signed the container also speaks TLS
// on that private hop: defence in depth for the session cookie, at near-zero cost.
//
// TLS terminates in this process, in front of Next.js, as a byte-level forwarder:
// a `tls.Server` on the public PORT whose every decrypted connection is piped,
// unparsed, to the unmodified Next.js standalone server, which is moved to the
// loopback interface. Not a Next.js custom `https` server: Next 16's `startServer`
// throws "Using a self signed certificate is only supported with `next dev`" in
// production, so an in-Next listener would mean copying the generated server.js
// and calling Next internals that change between releases. The forwarder relies
// only on the PORT/HOSTNAME contract of server.js, needs no new dependency and no
// extra package in the image, and — because it never parses HTTP — passes every
// header through byte-for-byte: Next sees exactly the request (including the
// ingress's X-Forwarded-Proto/-For/-Host) it sees with TLS off, so cookie flags,
// HSTS and redirects are identical in both modes.
//
// THE CERTIFICATE is generated here at every start (never baked into the image,
// never committed) with Node's own crypto: an ECDSA P-256 key and a short-lived
// self-signed X.509 v3 certificate, DER-encoded below. A self-signed certificate
// is enough because the AWS ALB does not validate target certificates ("The load
// balancer does not validate these certificates. Therefore, you can use
// self-signed certificates or certificates that have expired." — AWS ELB docs,
// load-balancer-target-groups, checked 2026-12-12). The key lives only in this
// process's memory: it is handed to `tls.createServer` as PEM and never written to
// disk (no file for another process, a core dump of the filesystem or a mounted
// volume to pick up) and never logged.
//
// The forwarder is a transparent byte pipe: both directions use stream.pipeline
// with half-open sockets, so a client that half-closes after sending its request
// still receives Next's answer; sockets are destroyed only on error.
import { generateKeyPairSync, randomBytes, sign, X509Certificate } from "node:crypto";
import net from "node:net";
import os from "node:os";
import { pipeline } from "node:stream";
import tls from "node:tls";

/** Runtime-contract variable (contract item 4, `.env.example`). */
export const TLS_MODE_ENV = "CNA_WEB_TLS_MODE";
export const TLS_MODE_OFF = "off";
export const TLS_MODE_SELF_SIGNED = "self-signed";
/** @typedef {"off" | "self-signed"} TlsMode */
/** @type {readonly TlsMode[]} */
export const TLS_MODES = [TLS_MODE_OFF, TLS_MODE_SELF_SIGNED];

/** The same defaults the generated Next.js standalone server.js applies. */
export const DEFAULT_LISTEN_PORT = 3000;
export const DEFAULT_LISTEN_HOST = "0.0.0.0";

/** Where Next.js listens when TLS is on: loopback only, never reachable from outside. */
export const TLS_UPSTREAM_HOST = "127.0.0.1";
export const TLS_UPSTREAM_PORT = 3001;

/** Certificate lifetime. The key is regenerated on every start; the ALB ignores expiry. */
export const CERT_VALIDITY_DAYS = 30;
/** notBefore is backdated by this much to tolerate clock skew between hosts. */
export const CERT_BACKDATE_MS = 5 * 60 * 1000;
export const CERT_COMMON_NAME = "cna-web";
export const CERT_LOOPBACK_DNS = "localhost";
export const CERT_LOOPBACK_IP = "127.0.0.1";
export const TLS_MIN_VERSION = "TLSv1.2";
/**
 * A client that has not finished its TLS handshake by then is dropped. 60 s matches
 * the Node/Next.js `headersTimeout` the loopback server applies after it.
 */
export const TLS_HANDSHAKE_TIMEOUT_MS = 60_000;
/**
 * Concurrent forwarded connections; further ones are refused at accept. Each one
 * holds three descriptors (client, upstream, Next's side), so this keeps the
 * forwarder well inside the container's descriptor limit instead of failing
 * `accept` with EMFILE.
 */
export const TLS_MAX_CONNECTIONS = 2048;
/** Failed handshakes are logged as one aggregated line at most this often. */
export const TLS_ERROR_LOG_INTERVAL_MS = 60_000;
/** Distinct error codes kept per aggregated line; the rest are counted as "other". */
const MAX_ERROR_CODES_PER_LINE = 16;
const OTHER_ERROR_CODE = "other";
/** How much of an invalid value is echoed in the start-up error. */
const MAX_ECHOED_VALUE_LENGTH = 64;
const MS_PER_DAY = 24 * 60 * 60 * 1000;

/**
 * Parse CNA_WEB_TLS_MODE. Unset or blank is `off` (the default: nothing deployed
 * changes on upgrade). Anything other than `off` / `self-signed` throws, so a typo
 * fails the container at start instead of silently serving plain HTTP.
 * @param {string | undefined} raw
 * @returns {TlsMode}
 */
export function parseTlsMode(raw) {
  const value = (raw ?? "").trim();
  if (value === "") return TLS_MODE_OFF;
  if (value === TLS_MODE_OFF || value === TLS_MODE_SELF_SIGNED) return value;
  const shown = JSON.stringify(value.slice(0, MAX_ECHOED_VALUE_LENGTH));
  throw new Error(`${TLS_MODE_ENV} must be one of: ${TLS_MODES.join(", ")} (got ${shown}).`);
}

/**
 * The port the container listens on, resolved exactly as server.js resolves it.
 * @param {string | undefined} raw
 */
export function resolveListenPort(raw) {
  return Number.parseInt(raw ?? "", 10) || DEFAULT_LISTEN_PORT;
}

// ── Minimal DER encoder: only what one X.509 v3 certificate needs ───────────

/** @param {number} length */
function derLength(length) {
  if (length < 0x80) return Buffer.from([length]);
  const bytes = [];
  for (let n = length; n > 0; n = Math.floor(n / 256)) bytes.unshift(n % 256);
  return Buffer.from([0x80 | bytes.length, ...bytes]);
}

/** @param {number} tag @param {Buffer[]} parts */
function der(tag, ...parts) {
  const body = Buffer.concat(parts);
  return Buffer.concat([Buffer.from([tag]), derLength(body.length), body]);
}

/** @param {Buffer[]} parts */
const sequence = (...parts) => der(0x30, ...parts);
/** @param {Buffer[]} parts */
const set = (...parts) => der(0x31, ...parts);
/** @param {Buffer} bytes */
const octetString = (bytes) => der(0x04, bytes);
const booleanTrue = () => der(0x01, Buffer.from([0xff]));

/** @param {string} dotted */
function objectId(dotted) {
  const [first, second, ...rest] = dotted.split(".").map(Number);
  const out = [40 * first + second];
  for (const arc of rest) {
    const chunk = [arc & 0x7f];
    for (let v = Math.floor(arc / 128); v > 0; v = Math.floor(v / 128)) chunk.unshift((v & 0x7f) | 0x80);
    out.push(...chunk);
  }
  return der(0x06, Buffer.from(out));
}

/** Unsigned big-endian bytes → minimal non-negative DER INTEGER. @param {Buffer} bytes */
function unsignedInteger(bytes) {
  let start = 0;
  while (start < bytes.length - 1 && bytes[start] === 0) start++;
  const trimmed = bytes.subarray(start);
  return der(0x02, trimmed[0] & 0x80 ? Buffer.concat([Buffer.from([0]), trimmed]) : trimmed);
}

/** UTCTime before 2050, GeneralizedTime from 2050 (RFC 5280 §4.1.2.5). @param {Date} date */
function x509Time(date) {
  const digits = date.toISOString().slice(0, 19).replace(/[-:T]/g, "") + "Z"; // YYYYMMDDHHMMSSZ
  return date.getUTCFullYear() < 2050
    ? der(0x17, Buffer.from(digits.slice(2), "ascii"))
    : der(0x18, Buffer.from(digits, "ascii"));
}

const OID = {
  ecdsaWithSha256: "1.2.840.10045.4.3.2",
  commonName: "2.5.4.3",
  subjectAltName: "2.5.29.17",
  basicConstraints: "2.5.29.19",
  keyUsage: "2.5.29.15",
  extKeyUsage: "2.5.29.37",
  serverAuth: "1.3.6.1.5.5.7.3.1",
};

/** RFC 1123 host name; anything else is left out of the SAN rather than encoded. */
const DNS_NAME = /^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$/i;

/**
 * SAN DNS names: the container's host name (when it is a valid DNS name) and localhost.
 * @param {string} hostname
 */
export function certificateDnsNames(hostname) {
  const names = [CERT_LOOPBACK_DNS];
  const host = hostname.trim().toLowerCase();
  if (DNS_NAME.test(host) && !names.includes(host)) names.unshift(host);
  return names;
}

/**
 * Generate an ECDSA P-256 key and a self-signed X.509 v3 server certificate.
 * In memory only: nothing is written and nothing is logged.
 * @param {{ hostname?: string, now?: Date, validityDays?: number }} [options]
 */
export function generateSelfSignedCertificate(options = {}) {
  const now = options.now ?? new Date();
  const validityDays = options.validityDays ?? CERT_VALIDITY_DAYS;
  const dnsNames = certificateDnsNames(options.hostname ?? os.hostname());

  const { privateKey, publicKey } = generateKeyPairSync("ec", { namedCurve: "prime256v1" });
  const signatureAlgorithm = sequence(objectId(OID.ecdsaWithSha256));
  const name = sequence(set(sequence(objectId(OID.commonName), der(0x0c, Buffer.from(CERT_COMMON_NAME, "utf8")))));
  const serial = randomBytes(16);
  serial[0] = (serial[0] & 0x7f) | 0x01; // positive and non-zero (RFC 5280 §4.1.2.2)

  const notBefore = new Date(now.getTime() - CERT_BACKDATE_MS);
  const notAfter = new Date(now.getTime() + validityDays * MS_PER_DAY);

  const subjectAltNames = sequence(
    ...dnsNames.map((n) => der(0x82, Buffer.from(n, "ascii"))), // [2] dNSName
    der(0x87, Buffer.from(CERT_LOOPBACK_IP.split(".").map(Number))), // [7] iPAddress
  );
  const extensions = der(
    0xa3, // [3] EXPLICIT extensions
    sequence(
      sequence(objectId(OID.basicConstraints), booleanTrue(), octetString(sequence())), // critical, CA:FALSE
      sequence(objectId(OID.keyUsage), booleanTrue(), octetString(der(0x03, Buffer.from([0x07, 0x80])))), // digitalSignature
      sequence(objectId(OID.extKeyUsage), octetString(sequence(objectId(OID.serverAuth)))),
      sequence(objectId(OID.subjectAltName), octetString(subjectAltNames)),
    ),
  );

  const tbsCertificate = sequence(
    der(0xa0, unsignedInteger(Buffer.from([2]))), // [0] version: v3
    unsignedInteger(serial),
    signatureAlgorithm,
    name, // issuer
    sequence(x509Time(notBefore), x509Time(notAfter)),
    name, // subject
    publicKey.export({ type: "spki", format: "der" }),
    extensions,
  );
  const signature = sign("sha256", tbsCertificate, { key: privateKey, dsaEncoding: "der" });
  const certificateDer = sequence(tbsCertificate, signatureAlgorithm, der(0x03, Buffer.from([0]), signature));

  const certPem = new X509Certificate(certificateDer).toString();
  const keyPem = /** @type {string} */ (privateKey.export({ type: "pkcs8", format: "pem" }));
  return { keyPem, certPem, dnsNames, notAfter };
}

/** SHA-256 fingerprint of a PEM certificate, for the start-up log (public data). @param {string} certPem */
export function certificateFingerprint(certPem) {
  return new X509Certificate(certPem).fingerprint256;
}

/** @param {unknown} err */
const errorCode = (err) => /** @type {NodeJS.ErrnoException} */ (err)?.code ?? "unknown";

/**
 * Aggregate failed-handshake codes (scanners, plain-HTTP clients) into at most one
 * log line per `intervalMs`: the first failure after a quiet period is logged at
 * once, later ones are counted and summarised when the interval ends. Only error
 * codes are logged — never peer data. The map is bounded.
 * @param {(msg: string) => void} log
 * @param {number} [intervalMs]
 * @returns {(code: string) => void}
 */
export function createHandshakeErrorLog(log, intervalMs = TLS_ERROR_LOG_INTERVAL_MS) {
  /** @type {Map<string, number>} */
  const pending = new Map();
  /** @type {NodeJS.Timeout | null} */
  let timer = null;
  const flush = () => {
    timer = null;
    if (pending.size === 0) return; // quiet interval: the next failure logs at once
    let total = 0;
    const parts = [];
    for (const [code, count] of pending) {
      total += count;
      parts.push(`${code}×${count}`);
    }
    pending.clear();
    log(`TLS handshake failed ${total} time(s): ${parts.join(", ")}`);
    timer = setTimeout(flush, intervalMs);
    timer.unref();
  };
  return (code) => {
    const key = pending.has(code) || pending.size < MAX_ERROR_CODES_PER_LINE ? code : OTHER_ERROR_CODE;
    pending.set(key, (pending.get(key) ?? 0) + 1);
    if (timer === null) flush();
  };
}

/**
 * Accept TLS on `listenHost:listenPort` and pipe each decrypted connection, byte
 * for byte and in both directions independently (half-close preserved), to the
 * plain-HTTP server on `upstreamHost:upstreamPort`.
 * @param {{ key: string | Buffer, cert: string | Buffer, listenHost: string, listenPort: number,
 *           upstreamHost: string, upstreamPort: number, log?: (msg: string) => void,
 *           maxConnections?: number, handshakeTimeoutMs?: number, errorLogIntervalMs?: number }} options
 * @returns {Promise<tls.Server>}
 */
export function startTlsForwarder(options) {
  const log = options.log ?? (() => {});
  const server = tls.createServer(
    {
      key: options.key,
      cert: options.cert,
      minVersion: TLS_MIN_VERSION,
      handshakeTimeout: options.handshakeTimeoutMs ?? TLS_HANDSHAKE_TIMEOUT_MS,
      allowHalfOpen: true,
    },
    (client) => {
      const upstream = net.connect({ host: options.upstreamHost, port: options.upstreamPort, allowHalfOpen: true });
      // Each direction ends its destination when its source ends (a half-close is
      // forwarded, not turned into a reset); only an error tears both down.
      /** @param {Error | null | undefined} err */
      const onDone = (err) => {
        if (!err) return;
        client.destroy();
        upstream.destroy();
      };
      pipeline(client, upstream, onDone);
      pipeline(upstream, client, onDone);
    },
  );
  server.maxConnections = options.maxConnections ?? TLS_MAX_CONNECTIONS;
  const handshakeFailed = createHandshakeErrorLog(log, options.errorLogIntervalMs);
  // A failed handshake (scanner, plain-HTTP client, handshake timeout) is counted,
  // and its socket destroyed explicitly: on a handshake timeout Node emits
  // 'tlsClientError' but leaves the TCP connection open (observed on Node 26).
  server.on("tlsClientError", (err, socket) => {
    socket.destroy();
    handshakeFailed(errorCode(err));
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(options.listenPort, options.listenHost, () => {
      server.off("error", reject);
      // After listen, an error (EMFILE on accept, …) is logged; it must not crash
      // the process through an unhandled 'error' event.
      server.on("error", (err) => log(`TLS listener error: ${errorCode(err)}`));
      resolve(server);
    });
  });
}
