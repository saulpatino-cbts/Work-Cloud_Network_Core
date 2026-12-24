import { execFile } from "node:child_process";
import { once } from "node:events";
import http from "node:http";
import https from "node:https";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { generateSelfSignedCertificate } from "./tls.mjs";

const PROBE_SCRIPT = fileURLToPath(new URL("./healthcheck.mjs", import.meta.url));
const LOOPBACK_HOST = "127.0.0.1";
const CHILD_TIMEOUT_MS = 10_000;
const TEST_TIMEOUT_MS = 15_000;

function runProbe(port: number, mode: string): Promise<number> {
  return new Promise((resolve, reject) => {
    execFile(process.execPath, [PROBE_SCRIPT], {
      env: { NODE_ENV: "test", SystemRoot: process.env.SystemRoot, PORT: String(port), CNA_WEB_TLS_MODE: mode },
      timeout: CHILD_TIMEOUT_MS,
      killSignal: "SIGKILL",
    }, (error, _stdout, stderr) => {
      if (!error) resolve(0);
      else if (typeof error.code === "number" && !stderr) resolve(error.code);
      else reject(error);
    });
  });
}

describe.each(["off", "self-signed"])("web healthcheck (TLS mode %s)", (mode) => {
  const material = mode === "self-signed" ? generateSelfSignedCertificate() : undefined;

  it.each([
    { status: 200, exitCode: 0 },
    { status: 404, exitCode: 0 },
    { status: 503, exitCode: 0 },
    { status: 500, exitCode: 1 },
    { status: 502, exitCode: 1 },
    { status: 504, exitCode: 1 },
    { status: "no response", exitCode: 1 },
  ])("exits $exitCode for $status", async ({ status, exitCode }) => {
    const requests: string[] = [];
    const handler: http.RequestListener = (req, res) => {
      requests.push(`${req.method} ${req.url}`);
      if (typeof status !== "number") {
        req.socket.destroy(); // Close before sending response headers.
        return;
      }
      res.writeHead(status).end();
    };
    const server = material
      ? https.createServer({ key: material.keyPem, cert: material.certPem }, handler)
      : http.createServer(handler);

    await once(server.listen({ host: LOOPBACK_HOST, port: 0 }), "listening");
    try {
      const address = server.address();
      if (!address || typeof address === "string") throw new Error("Expected a bound TCP server");

      const result = await runProbe(address.port, mode);
      expect(requests).toEqual(["GET /api/health"]);
      expect(result).toBe(exitCode);
    } finally {
      await new Promise<void>((resolve, reject) => {
        server.close((error) => (error ? reject(error) : resolve()));
        server.closeAllConnections();
      });
    }
  }, TEST_TIMEOUT_MS);
});
