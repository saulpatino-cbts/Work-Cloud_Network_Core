import { X509Certificate, createPrivateKey, createPublicKey } from "node:crypto";
import { readFileSync } from "node:fs";
import http from "node:http";
import https from "node:https";
import type { AddressInfo } from "node:net";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CERT_VALIDITY_DAYS,
  TLS_HANDSHAKE_TIMEOUT_MS,
  TLS_MAX_CONNECTIONS,
  TLS_MODE_ENV,
  createHandshakeErrorLog,
  certificateDnsNames,
  generateSelfSignedCertificate,
  parseTlsMode,
  resolveListenPort,
  startTlsForwarder,
} from "./tls.mjs";

const RUNTIME_DIR = __dirname;

describe("parseTlsMode (CNA_WEB_TLS_MODE)", () => {
  it("defaults to off when unset or blank", () => {
    expect(parseTlsMode(undefined)).toBe("off");
    expect(parseTlsMode("")).toBe("off");
    expect(parseTlsMode("   ")).toBe("off");
  });

  it("accepts exactly off and self-signed", () => {
    expect(parseTlsMode("off")).toBe("off");
    expect(parseTlsMode("self-signed")).toBe("self-signed");
    expect(parseTlsMode(" self-signed\n")).toBe("self-signed");
  });

  it.each(["on", "true", "1", "Self-Signed", "SELF-SIGNED", "selfsigned", "https", "acme", "off,self-signed"])(
    "fails closed on %j",
    (value) => {
      expect(() => parseTlsMode(value)).toThrow(TLS_MODE_ENV);
      expect(() => parseTlsMode(value)).toThrow(/off, self-signed/);
    },
  );

  it("does not echo an unbounded value", () => {
    const err = (() => {
      try {
        parseTlsMode("x".repeat(10_000));
      } catch (e) {
        return e as Error;
      }
    })();
    expect(err?.message.length).toBeLessThan(200);
  });
});

describe("resolveListenPort", () => {
  it("mirrors server.js: PORT, else 3000", () => {
    expect(resolveListenPort("8443")).toBe(8443);
    expect(resolveListenPort(undefined)).toBe(3000);
    expect(resolveListenPort("not-a-port")).toBe(3000);
  });
});

describe("generateSelfSignedCertificate", () => {
  const now = new Date("2026-12-21T12:00:00Z");
  const material = generateSelfSignedCertificate({ hostname: "ip-10-0-1-2.ec2.internal", now });
  const cert = new X509Certificate(material.certPem);

  it("produces a parseable P-256 key that matches the certificate", () => {
    const key = createPrivateKey(material.keyPem);
    expect(key.asymmetricKeyType).toBe("ec");
    expect(key.asymmetricKeyDetails?.namedCurve).toBe("prime256v1");
    expect(cert.checkPrivateKey(key)).toBe(true);
  });

  it("is self-signed, not a CA, and short-lived", () => {
    expect(cert.verify(createPublicKey(material.certPem))).toBe(true);
    expect(cert.ca).toBe(false);
    expect(cert.subject).toBe(cert.issuer);
    const days = (new Date(cert.validTo).getTime() - new Date(cert.validFrom).getTime()) / 86_400_000;
    expect(days).toBeGreaterThan(CERT_VALIDITY_DAYS - 1);
    expect(days).toBeLessThan(CERT_VALIDITY_DAYS + 1);
    expect(new Date(cert.validFrom).getTime()).toBeLessThanOrEqual(now.getTime());
  });

  it("names the host, localhost and 127.0.0.1 in the SAN", () => {
    expect(cert.checkHost("ip-10-0-1-2.ec2.internal")).toBe("ip-10-0-1-2.ec2.internal");
    expect(cert.checkHost("localhost")).toBe("localhost");
    expect(cert.checkIP("127.0.0.1")).toBe("127.0.0.1");
    expect(cert.checkHost("example.com")).toBeUndefined();
  });

  it("uses GeneralizedTime from 2050 on", () => {
    const late = new X509Certificate(generateSelfSignedCertificate({ now: new Date("2049-12-20T00:00:00Z") }).certPem);
    expect(new Date(late.validTo).getUTCFullYear()).toBe(2050);
  });

  it("generates a fresh key every time", () => {
    expect(generateSelfSignedCertificate().keyPem).not.toBe(material.keyPem);
  });

  it("leaves an invalid host name out of the SAN", () => {
    expect(certificateDnsNames("bad_host name")).toEqual(["localhost"]);
    expect(certificateDnsNames("LOCALHOST")).toEqual(["localhost"]);
  });
});

describe("key material stays in memory", () => {
  it.each(["tls.mjs", "start.mjs"])("%s never touches the filesystem", (file) => {
    const source = readFileSync(path.join(RUNTIME_DIR, file), "utf8");
    expect(source).not.toMatch(/from "node:fs(\/promises)?"|require\("(node:)?fs/);
    expect(source).not.toMatch(/writeFile|mkdtemp|tmpdir/);
  });
});

describe("createHandshakeErrorLog", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("logs the first failure at once, then at most one aggregated line per interval", () => {
    vi.useFakeTimers();
    const log = vi.fn();
    const record = createHandshakeErrorLog(log, 1_000);
    record("ERR_SSL_HTTP_REQUEST");
    expect(log).toHaveBeenCalledTimes(1);
    expect(log.mock.calls[0][0]).toBe("TLS handshake failed 1 time(s): ERR_SSL_HTTP_REQUEST×1");

    for (let i = 0; i < 500; i++) record(i % 2 ? "ECONNRESET" : "ERR_SSL_HTTP_REQUEST");
    expect(log).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1_000);
    expect(log).toHaveBeenCalledTimes(2);
    expect(log.mock.calls[1][0]).toBe("TLS handshake failed 500 time(s): ERR_SSL_HTTP_REQUEST×250, ECONNRESET×250");

    vi.advanceTimersByTime(5_000); // a quiet interval logs nothing…
    expect(log).toHaveBeenCalledTimes(2);
    record("ECONNRESET"); // …and the next failure is logged at once again
    expect(log).toHaveBeenCalledTimes(3);
  });

  it("bounds the number of distinct codes per line", () => {
    vi.useFakeTimers();
    const log = vi.fn();
    const record = createHandshakeErrorLog(log, 1_000);
    record("FIRST");
    for (let i = 0; i < 100; i++) record(`CODE_${i}`);
    vi.advanceTimersByTime(1_000);
    const line = String(log.mock.calls[1][0]);
    expect(line).toContain("other×");
    expect(line.split(",").length).toBeLessThanOrEqual(17);
  });
});

describe("startTlsForwarder", () => {
  const closers: Array<() => Promise<void>> = [];
  afterEach(async () => {
    while (closers.length) await closers.pop()!();
  });
  const close = (s: http.Server | import("node:tls").Server) =>
    closers.push(() => new Promise<void>((r) => s.close(() => r())));

  async function startPair(handler: http.RequestListener, log = vi.fn()) {
    const upstream = http.createServer(handler);
    await new Promise<void>((r) => upstream.listen(0, "127.0.0.1", () => r()));
    close(upstream);
    const material = generateSelfSignedCertificate();
    const server = await startTlsForwarder({
      key: material.keyPem,
      cert: material.certPem,
      listenHost: "127.0.0.1",
      listenPort: 0,
      upstreamHost: "127.0.0.1",
      upstreamPort: (upstream.address() as AddressInfo).port,
      log,
    });
    close(server);
    return { server, material, log, port: (server.address() as AddressInfo).port };
  }

  it("serves the upstream over TLS, passing headers through unchanged and never logging the key", async () => {
    const { material, log, port } = await startPair((req, res) => {
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ path: req.url, proto: req.headers["x-forwarded-proto"] ?? null }));
    });

    const { body, peerFingerprint } = await new Promise<{ body: string; peerFingerprint: string }>((resolve, reject) => {
      const req = https.get(
        { host: "127.0.0.1", port, path: "/api/health", rejectUnauthorized: false, headers: { "x-forwarded-proto": "https" } },
        (res) => {
          const fp = (res.socket as import("node:tls").TLSSocket).getPeerCertificate().fingerprint256;
          let data = "";
          res.on("data", (c) => (data += c));
          res.on("end", () => resolve({ body: data, peerFingerprint: fp }));
        },
      );
      req.on("error", reject);
    });
    expect(JSON.parse(body)).toEqual({ path: "/api/health", proto: "https" });
    expect(peerFingerprint).toBe(new X509Certificate(material.certPem).fingerprint256);

    const keyBody = material.keyPem.split("\n")[1];
    for (const call of log.mock.calls) expect(String(call[0])).not.toContain(keyBody);
  });

  it("gives a plain-HTTP client no HTTP response, and logs only the error code", async () => {
    const { port, log } = await startPair((_req, res) => res.end("must not be reached"));
    const outcome = await new Promise<{ status?: number; error?: string }>((resolve) => {
      const req = http.get({ host: "127.0.0.1", port, path: "/" }, (res) => resolve({ status: res.statusCode }));
      req.on("error", (err: NodeJS.ErrnoException) => resolve({ error: err.code ?? err.message }));
    });
    expect(outcome.status).toBeUndefined();
    expect(outcome.error).toBeDefined();
    await vi.waitFor(() => expect(log).toHaveBeenCalled());
    expect(String(log.mock.calls[0][0])).toMatch(/^TLS handshake failed 1 time\(s\): [A-Z_]+×1$/);
  });

  it("forwards a client half-close and still delivers the answer (a transparent byte pipe)", async () => {
    // A raw upstream that answers only after it has seen the client's half-close.
    // (Next.js's own http server does not keep half-open connections — it has
    // `httpAllowHalfOpen` off — so it behaves the same with TLS on or off.)
    const net = await import("node:net");
    const upstream = net.createServer({ allowHalfOpen: true }, (sock) => {
      let request = "";
      sock.on("data", (c) => (request += c));
      sock.on("end", () => setTimeout(() => sock.end(`echo:${request.length}:late answer`), 50));
    });
    await new Promise<void>((r) => upstream.listen(0, "127.0.0.1", () => r()));
    closers.push(() => new Promise<void>((r) => upstream.close(() => r())));
    const material = generateSelfSignedCertificate();
    const server = await startTlsForwarder({
      key: material.keyPem,
      cert: material.certPem,
      listenHost: "127.0.0.1",
      listenPort: 0,
      upstreamHost: "127.0.0.1",
      upstreamPort: (upstream.address() as AddressInfo).port,
    });
    close(server);
    const port = (server.address() as AddressInfo).port;

    const tlsMod = await import("node:tls");
    const payload = "GET /half HTTP/1.1\r\nHost: test\r\n\r\n";
    const reply = await new Promise<string>((resolve, reject) => {
      const socket = tlsMod.connect({ host: "127.0.0.1", port, rejectUnauthorized: false }, () => {
        socket.write(payload);
        socket.end(); // half-close: no more bytes from the client
      });
      let data = "";
      socket.on("data", (c) => (data += c));
      socket.on("end", () => resolve(data));
      socket.on("error", reject);
    });
    expect(reply).toBe(`echo:${payload.length}:late answer`);
  });

  it("bounds connections and handshakes, and survives a listener error", async () => {
    const { server, log } = await startPair((_req, res) => res.end());
    expect(server.maxConnections).toBe(TLS_MAX_CONNECTIONS);
    expect(TLS_HANDSHAKE_TIMEOUT_MS).toBe(60_000);
    const err = Object.assign(new Error("accept failed"), { code: "EMFILE" });
    expect(() => server.emit("error", err)).not.toThrow();
    expect(log).toHaveBeenCalledWith("TLS listener error: EMFILE");
  });

  it("drops a client that never completes its handshake", async () => {
    const net = await import("node:net");
    const log = vi.fn();
    const material = generateSelfSignedCertificate();
    const server = await startTlsForwarder({
      key: material.keyPem,
      cert: material.certPem,
      listenHost: "127.0.0.1",
      listenPort: 0,
      upstreamHost: "127.0.0.1",
      upstreamPort: 1,
      handshakeTimeoutMs: 200,
      log,
    });
    close(server);
    const started = Date.now();
    await new Promise<void>((resolve) => {
      const idle = net.connect((server.address() as AddressInfo).port, "127.0.0.1"); // sends nothing
      idle.on("error", () => {});
      idle.on("close", () => resolve());
    });
    expect(Date.now() - started).toBeLessThan(5_000);
    await vi.waitFor(() =>
      expect(log).toHaveBeenCalledWith("TLS handshake failed 1 time(s): ERR_TLS_HANDSHAKE_TIMEOUT×1"),
    );
  });
});
