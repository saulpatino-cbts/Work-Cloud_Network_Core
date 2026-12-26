import { describe, expect, it } from "vitest";

import { pgIntegrationTargetProblem } from "./pg-integration-target";

// Credentials are assembled at runtime: fake values, and no literal user:password@ URL for secret scanners.
const PW = ["s3cret", "pw"].join("-");
const withAuth = (user: string, rest: string) => `postgresql://${user}:${PW}@${rest}`;

describe("pgIntegrationTargetProblem (PR #332 review, F1)", () => {
  it.each([
    "postgresql://postgres@127.0.0.1:5432/cna_migrations",
    // The exact URL the 300-test-codebase migrations job sets.
    "postgresql://postgres@127.0.0.1:5432/cna_migrations?sslmode=disable",
    "postgres://postgres@localhost/cna_migrations",
    withAuth("u", "[::1]:5432/cna_test"),
    "postgresql://u@LOCALHOST:5433/web_byo_test?schema=public",
  ])("allows the disposable local target %s", (url) => {
    expect(pgIntegrationTargetProblem(url)).toBeNull();
  });

  it.each([
    [undefined, "requires DATABASE_URL"],
    ["", "requires DATABASE_URL"],
    ["not a url", "postgres:// or postgresql://"],
    ["mysql://root@127.0.0.1/cna_test", "postgres:// or postgresql://"],
    [withAuth("app", "db.internal:5432/cna"), "loopback host"],
    [withAuth("app", "10.0.0.5:5432/cna_test"), "loopback host"],
    ["postgresql://app@127.0.0.2/cna_test", "loopback host"],
    ["postgresql://app@localhost.example.com/cna_test", "loopback host"],
    ["postgresql://app@127.0.0.1/cna_test?host=db.internal", "host override"],
    ["postgresql://app@127.0.0.1/cna_test?hostaddr=10.0.0.5", "host override"],
    [withAuth("app", "127.0.0.1:5432/cna"), '"cna_migrations" or end in "_test"'],
    ["postgresql://app@127.0.0.1/cna_migrations_prod", '"cna_migrations" or end in "_test"'],
    ["postgresql://app@127.0.0.1/_test", '"cna_migrations" or end in "_test"'],
    ["postgresql://app@127.0.0.1/", '"cna_migrations" or end in "_test"'],
  ])("refuses %s, naming the rule", (url, rule) => {
    const problem = pgIntegrationTargetProblem(url);
    expect(problem).toContain(rule);
  });

  it("never echoes the URL, host, user or password", () => {
    for (const url of [
      withAuth("appuser", "db.internal:5432/cna"),
      withAuth("appuser", "127.0.0.1:5432/prod_db"),
      withAuth("appuser", "127.0.0.1:5432/cna_test?host=db.internal"),
    ]) {
      const problem = pgIntegrationTargetProblem(url) ?? "";
      expect(problem).not.toBe("");
      for (const secret of ["appuser", PW, "db.internal", "prod_db", url]) {
        expect(problem).not.toContain(secret);
      }
    }
  });
});
