// @ts-check
// Docker HEALTHCHECK of the web image (CORE #251). Probes the purpose-built
// /api/health on the container's own PORT (never "/", which runs a full auth()
// session lookup and RSC render: IMG-009), over HTTP or — when
// CNA_WEB_TLS_MODE=self-signed — HTTPS, so the probe exercises the listener the
// ingress uses. Passes on status < 500 or exactly 503 (DB down): this is
// liveness, not readiness. Certificate verification is off for this loopback
// probe only: the certificate is self-signed and there is no trust anchor.
import http from "node:http";
import https from "node:https";
import { TLS_MODE_SELF_SIGNED, parseTlsMode, resolveListenPort } from "./tls.mjs";

const PROBE_HOST = "127.0.0.1";
const PROBE_PATH = "/api/health";
const PROBE_TIMEOUT_MS = 8000;
const UNHEALTHY_STATUS = 500;
const SERVICE_UNAVAILABLE_STATUS = 503;

/** @param {number} code */
const finish = (code) => process.exit(code);

let tlsOn = false;
try {
  tlsOn = parseTlsMode(process.env.CNA_WEB_TLS_MODE) === TLS_MODE_SELF_SIGNED;
} catch {
  finish(1);
}

const options = { host: PROBE_HOST, port: resolveListenPort(process.env.PORT), path: PROBE_PATH, timeout: PROBE_TIMEOUT_MS };
/** @param {http.IncomingMessage} res */
const onResponse = (res) => {
  res.resume();
  const status = res.statusCode ?? UNHEALTHY_STATUS;
  finish(status < UNHEALTHY_STATUS || status === SERVICE_UNAVAILABLE_STATUS ? 0 : 1);
};
const request = tlsOn ? https.get({ ...options, rejectUnauthorized: false }, onResponse) : http.get(options, onResponse);
request.on("timeout", () => request.destroy(new Error("timeout")));
request.on("error", () => finish(1));
