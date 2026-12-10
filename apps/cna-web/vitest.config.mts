import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// Vitest does not read the `paths` mapping in tsconfig.json, so until now every
// `@/…` import reachable from a test had to be neutralised with `vi.mock` or the
// run failed with "Cannot find package '@/lib/…'". That made adding an import to
// an already-tested module break unrelated suites. Resolve the alias the same way
// tsconfig.json and Next.js do; `vi.mock` still takes precedence over it, so the
// existing suites keep mocking exactly what they mocked before.
export default defineConfig({
  resolve: {
    alias: {
      "@": fileURLToPath(new URL(".", import.meta.url)),
    },
  },
});
