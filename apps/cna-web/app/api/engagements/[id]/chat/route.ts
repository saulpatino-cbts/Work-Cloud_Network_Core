import { authorizeEngagement, requireSession } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { checkRateLimit } from "@/lib/rate-limit";
import { sanitizeBackendDetail } from "@/lib/summarize-error";
import { apiHeaders } from "@/lib/api-client";
import { NextResponse } from "next/server";

// Proxy to the cna-api chat router (Phase G). Auth + membership are enforced
// here; the internal API is only reachable server-side via CNA_API_INTERNAL_URL
// (same pattern as lib/metrics-api.ts).

type ChatMessage = { role: "user" | "assistant"; content: string };

/**
 * Each copilot turn is a paid provider call that carries assessment data off
 * the appliance in byo-api mode, so turns are throttled per user (CORE #179,
 * F-05). Generous for a person typing; tight for a script.
 */
const CHAT_RATE_LIMIT = { limit: 20, windowMs: 60_000 } as const;

/**
 * A 503 detail from cna-api is for admins; non-admins get
 * CHAT_UNAVAILABLE_MESSAGE (CORE #179, F-13). This fails closed: every 503 is
 * generalized unless it is retryable (carries Retry-After, like the busy
 * database pool), and a 503 marked as a configuration refusal is generalized
 * even then. An older api or a header-stripping proxy therefore cannot expose
 * configuration detail (PR #305 review). Must match CHAT_REFUSAL_HEADER /
 * CHAT_CONFIG_REFUSAL in apps/cna-api/routers/chat.py.
 */
const CHAT_REFUSAL_HEADER = "X-CNA-Refusal";
const CHAT_CONFIG_REFUSAL = "engine-configuration";
const CHAT_UNAVAILABLE_MESSAGE = "The AI copilot is not available right now. Contact an administrator.";

export async function POST(
  req: Request,
  { params }: { params: Promise<{ id: string }> },
) {
  const caller = await requireSession();
  if (!caller) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  const { id } = await params;

  const engagement = await prisma.engagement.findUnique({
    where: { id },
    select: { id: true },
  });
  if (!engagement) {
    return NextResponse.json({ error: "Not found" }, { status: 404 });
  }

  // The copilot answers over every finding in the engagement, published or not.
  const gate = await authorizeEngagement(id, "engagement:readInternal", caller);
  if (!gate.ok) {
    return NextResponse.json({ error: "Forbidden" }, { status: 403 });
  }

  if (!(await checkRateLimit(caller.id, "copilotChat", CHAT_RATE_LIMIT.limit, CHAT_RATE_LIMIT.windowMs))) {
    return NextResponse.json(
      { error: "Too many copilot requests. Wait a minute and try again." },
      { status: 429 },
    );
  }

  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  if (!apiUrl) {
    // A local configuration refusal: same admin-only disclosure as a 503 from
    // cna-api, so the env var name never reaches non-admins (PR #305 review).
    const error =
      caller.platformRole === "ADMIN"
        ? "Copilot backend is not configured (CNA_API_INTERNAL_URL unset)."
        : CHAT_UNAVAILABLE_MESSAGE;
    return NextResponse.json({ error }, { status: 503 });
  }

  let messages: ChatMessage[];
  try {
    const body = (await req.json()) as { messages?: ChatMessage[] };
    messages = (body.messages ?? []).filter(
      (m) => (m.role === "user" || m.role === "assistant") && typeof m.content === "string",
    );
  } catch {
    return NextResponse.json({ error: "Invalid JSON body" }, { status: 400 });
  }
  if (messages.length === 0) {
    return NextResponse.json({ error: "messages must not be empty" }, { status: 422 });
  }

  try {
    const res = await fetch(`${apiUrl}/chat/${encodeURIComponent(id)}`, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ messages }),
      cache: "no-store",
      signal: AbortSignal.timeout(90_000),
    });

    const data: unknown = await res.json().catch(() => null);
    if (!res.ok) {
      const retryAfter = res.headers.get("Retry-After");
      const isConfigRefusal = res.headers.get(CHAT_REFUSAL_HEADER) === CHAT_CONFIG_REFUSAL;
      const generalize = isConfigRefusal || (res.status === 503 && retryAfter === null);
      if (generalize && caller.platformRole !== "ADMIN") {
        return NextResponse.json(
          { error: CHAT_UNAVAILABLE_MESSAGE },
          { status: res.status, headers: retryAfter ? { "Retry-After": retryAfter } : undefined },
        );
      }
      const rawDetail =
        data && typeof data === "object" && "detail" in data
          ? String((data as { detail: unknown }).detail)
          : null;
      // Never forward raw backend detail verbatim: bound it to a single line.
      const detail = sanitizeBackendDetail(rawDetail, `Copilot request failed (${res.status}).`);
      return NextResponse.json(
        { error: detail },
        { status: res.status, headers: retryAfter ? { "Retry-After": retryAfter } : undefined },
      );
    }
    return NextResponse.json(data, { headers: { "Cache-Control": "no-store" } });
  } catch {
    return NextResponse.json(
      { error: "Copilot backend is unreachable. Try again shortly." },
      { status: 502 },
    );
  }
}
