import { X509Certificate, createPrivateKey, createPublicKey } from "node:crypto";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import http from "node:http";
import https from "node:https";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CERT_VALIDITY_DAYS,
  TLS_DIR_PREFIX,
  TLS_MODE_ENV,
  certificateDnsNames,
  generateSelfSignedCertificate,
  parseTlsMode,
  resolveListenPort,
  startTlsForwarder,
  writeTlsMaterial,
} from "./tls.mjs";

const APP_DIR = path.resolve(__dirname, "..");
const POSIX = process.platform !== "win32";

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

describe("writeTlsMaterial", () => {
  let base: string | undefined;
  afterEach(() => {
    if (base) rmSync(base, { recursive: true, force: true });
    base = undefined;
  });

  it("writes into a fresh temp directory, outside the app directory", () => {
    base = mkdtempSync(path.join(os.tmpdir(), "cna-web-tls-test-"));
    const material = generateSelfSignedCertificate();
    const files = writeTlsMaterial(material, base);
    expect(path.basename(files.dir).startsWith(TLS_DIR_PREFIX)).toBe(true);
    expect(path.dirname(files.dir)).toBe(base);
    expect(path.relative(APP_DIR, files.dir).startsWith("..")).toBe(true);
    expect(readFileSync(files.keyPath, "utf8")).toBe(material.keyPem);
    expect(readFileSync(files.certPath, "utf8")).toBe(material.certPem);
    files.cleanup();
    expect(existsSync(files.dir)).toBe(false);
  });

  it("defaults to the OS temp directory", () => {
    const files = writeTlsMaterial(generateSelfSignedCertificate());
    try {
      expect(path.dirname(files.dir)).toBe(path.resolve(os.tmpdir()));
    } finally {
      files.cleanup();
    }
  });

  it.skipIf(!POSIX)("uses mode 0700 for the directory and 0600 for the key", () => {
    base = mkdtempSync(path.join(os.tmpdir(), "cna-web-tls-test-"));
    const files = writeTlsMaterial(generateSelfSignedCertificate(), base);
    expect(statSync(files.dir).mode & 0o777).toBe(0o700);
    expect(statSync(files.keyPath).mode & 0o777).toBe(0o600);
    expect(statSync(files.certPath).mode & 0o022).toBe(0);
  });

  it("refuses an unparseable key before writing anything", () => {
    base = mkdtempSync(path.join(os.tmpdir(), "cna-web-tls-test-"));
    expect(() => writeTlsMaterial({ keyPem: "not a key", certPem: "x" }, base)).toThrow();
    expect(readdirSync(base)).toEqual([]);
  });
});

describe("startTlsForwarder", () => {
  const closers: Array<() => Promise<void>> = [];
  afterEach(async () => {
    while (closers.length) await closers.pop()!();
  });
  const close = (s: http.Server | import("node:tls").Server) =>
    closers.push(() => new Promise<void>((r) => s.close(() => r())));

  it("serves the upstream over TLS, passing headers through unchanged and never logging the key", async () => {
    const upstream = http.createServer((req, res) => {
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ path: req.url, proto: req.headers["x-forwarded-proto"] ?? null }));
    });
    await new Promise<void>((r) => upstream.listen(0, "127.0.0.1", () => r()));
    close(upstream);

    const material = generateSelfSignedCertificate();
    const log = vi.fn();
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
    const port = (server.address() as AddressInfo).port;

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

    // A plain-HTTP client gets no response from the TLS port.
    await new Promise<void>((resolve) => {
      const req = http.get({ host: "127.0.0.1", port, path: "/" }, () => resolve());
      req.on("error", () => resolve());
    });
    const keyBody = material.keyPem.split("\n")[1];
    for (const call of log.mock.calls) expect(String(call[0])).not.toContain(keyBody);
  });
});
