import { describe, expect, it } from "vitest";
import type { UserRole } from "@prisma/client";

import {
  CAPABILITIES,
  type Capability,
  effectiveEngagementRole,
  roleCan,
  rolesWith,
} from "./authz";

const ALL_ROLES: UserRole[] = ["ANALYST", "REVIEWER", "CLIENT", "ADMIN"];

// CORE ARCH-04 vector table. Every capability is listed against every role, so a
// future change that widens or drops a grant has to edit this table too.
// `true` = the role holds the capability.
const MATRIX: Record<Capability, Record<UserRole, boolean>> = {
  "engagement:read": { CLIENT: true, ANALYST: true, REVIEWER: true, ADMIN: true },
  "engagement:readInternal": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "credential:manage": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "discovery:run": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "analysis:run": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "document:manage": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "diagram:edit": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "deliverable:generate": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
  "deliverable:publish": { CLIENT: false, ANALYST: false, REVIEWER: true, ADMIN: true },
  "engagement:delete": { CLIENT: false, ANALYST: false, REVIEWER: false, ADMIN: true },
  "engagement:create": { CLIENT: false, ANALYST: true, REVIEWER: true, ADMIN: true },
};

describe("role capability matrix", () => {
  it("covers every declared capability, so a new capability cannot skip the table", () => {
    expect(Object.keys(MATRIX).sort()).toEqual([...CAPABILITIES].sort());
  });

  for (const capability of CAPABILITIES) {
    for (const role of ALL_ROLES) {
      const expected = MATRIX[capability][role];
      it(`${role} ${expected ? "holds" : "is denied"} ${capability}`, () => {
        expect(roleCan(role, capability)).toBe(expected);
      });
    }
  }

  it("agrees with rolesWith for every capability", () => {
    for (const capability of CAPABILITIES) {
      const expected = ALL_ROLES.filter((r) => MATRIX[capability][r]).sort();
      expect([...rolesWith(capability)].sort()).toEqual(expected);
    }
  });
});

describe("the read-only CLIENT role", () => {
  it("holds nothing beyond reading the engagement and its published deliverables", () => {
    const held = CAPABILITIES.filter((c) => roleCan("CLIENT", c));
    expect(held).toEqual(["engagement:read"]);
  });

  it("cannot manage credentials, run discovery, generate or publish — the ARCH-04 defect", () => {
    expect(roleCan("CLIENT", "credential:manage")).toBe(false);
    expect(roleCan("CLIENT", "discovery:run")).toBe(false);
    expect(roleCan("CLIENT", "deliverable:generate")).toBe(false);
    expect(roleCan("CLIENT", "deliverable:publish")).toBe(false);
  });
});

describe("REVIEWER extends ANALYST", () => {
  it("holds every capability ANALYST holds", () => {
    for (const capability of CAPABILITIES) {
      if (roleCan("ANALYST", capability)) {
        expect(roleCan("REVIEWER", capability)).toBe(true);
      }
    }
  });

  it("adds publishing, which ANALYST does not hold", () => {
    expect(roleCan("ANALYST", "deliverable:publish")).toBe(false);
    expect(roleCan("REVIEWER", "deliverable:publish")).toBe(true);
  });

  it("still cannot tear down an engagement", () => {
    expect(roleCan("REVIEWER", "engagement:delete")).toBe(false);
  });
});

describe("ADMIN", () => {
  it("holds every capability", () => {
    for (const capability of CAPABILITIES) {
      expect(roleCan("ADMIN", capability)).toBe(true);
    }
  });
});

describe("roleCan fails closed", () => {
  it.each([null, undefined])("denies every capability for a %s role", (role) => {
    for (const capability of CAPABILITIES) {
      expect(roleCan(role, capability)).toBe(false);
    }
  });

  it("denies a role value this build does not know about", () => {
    const unknown = "SUPERUSER" as unknown as UserRole;
    for (const capability of CAPABILITIES) {
      expect(roleCan(unknown, capability)).toBe(false);
    }
  });
});

describe("effectiveEngagementRole", () => {
  it("uses the engagement membership role for a non-admin platform role", () => {
    for (const membership of ALL_ROLES) {
      for (const platform of ["ANALYST", "REVIEWER", "CLIENT"] as UserRole[]) {
        expect(effectiveEngagementRole(platform, membership)).toBe(membership);
      }
    }
  });

  it("elevates a platform ADMIN to ADMIN whatever the membership role says", () => {
    for (const membership of ALL_ROLES) {
      expect(effectiveEngagementRole("ADMIN", membership)).toBe("ADMIN");
    }
    expect(effectiveEngagementRole("ADMIN", null)).toBe("ADMIN");
  });

  it("never lets a platform role narrow a membership role", () => {
    // A CLIENT on the platform who is an ANALYST on this engagement acts as ANALYST.
    expect(effectiveEngagementRole("CLIENT", "ANALYST")).toBe("ANALYST");
    expect(roleCan(effectiveEngagementRole("CLIENT", "ANALYST"), "discovery:run")).toBe(true);
  });

  it("returns null when there is no membership and no platform elevation", () => {
    expect(effectiveEngagementRole("ANALYST", null)).toBeNull();
    expect(effectiveEngagementRole("ANALYST", undefined)).toBeNull();
    expect(effectiveEngagementRole(null, null)).toBeNull();
  });
});
