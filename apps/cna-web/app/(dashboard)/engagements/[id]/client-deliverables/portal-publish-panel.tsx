"use client";

import { useState, useTransition } from "react";
import { publishClientPortal, revokePortalAccess } from "./actions";

interface LatestPublication {
  issuedAt: string;
  expiresAt: string;
  deliverableCount: number;
}

/** One line on the latest publication: live, expired, or invalidated by a key switch (CORE #308). */
function PublicationStatus({
  publication,
  isLive,
  republishNeeded,
}: {
  publication: LatestPublication;
  isLive: boolean;
  republishNeeded: boolean;
}) {
  const expires = new Date(publication.expiresAt).toLocaleString();
  let message: string;
  if (isLive && republishNeeded) {
    message =
      "Republish needed — the portal link was signed with a key this appliance no longer uses, " +
      "so it no longer opens. Re-publish to issue a new link.";
  } else if (isLive) {
    message =
      `Portal live — ${publication.deliverableCount} deliverable(s), expires ${expires}. ` +
      "Re-publish to issue a fresh link.";
  } else {
    message = `Last portal link expired ${expires}. Re-publish to issue a new one.`;
  }
  return <p className="mt-2 text-xs text-navy-500">{message}</p>;
}

export function PortalPublishPanel({
  engagementId,
  storageAvailable,
  hasPublishedDeliverables,
  republishNeeded = false,
  latestPublication,
}: {
  engagementId: string;
  storageAvailable: boolean;
  hasPublishedDeliverables: boolean;
  /** The live link was signed with a retired key and no longer opens (CORE #308). */
  republishNeeded?: boolean;
  latestPublication: LatestPublication | null;
}) {
  const [isPublishing, startPublish] = useTransition();
  const [result, setResult] = useState<{
    error?: string;
    portalUrl?: string;
    expiresAt?: string;
    deliverableCount?: number;
  } | null>(null);
  const [copied, setCopied] = useState(false);
  // Board CORE #260. A portal link now lives up to 30 days and can be
  // withdrawn, which no signed storage URL can be — so the control for doing
  // it has to be on this panel, next to the one that issues it.
  const [isRevoking, startRevoke] = useTransition();
  const [revoked, setRevoked] = useState<{ error?: string; revokedCount?: number } | null>(null);

  // A retired-key state outranks a URL cached from an earlier publish: that
  // link no longer opens, so it must not stay on screen to copy (CORE #308).
  const portalUrl = republishNeeded ? undefined : result?.portalUrl;

  const isLive =
    latestPublication !== null && new Date(latestPublication.expiresAt) > new Date();

  function handlePublish() {
    setResult(null);
    setRevoked(null);
    setCopied(false);
    startPublish(async () => {
      const r = await publishClientPortal(engagementId);
      setResult(r);
    });
  }

  function handleRevoke() {
    setRevoked(null);
    startRevoke(async () => {
      const r = await revokePortalAccess(engagementId);
      // The link that was on screen is dead now; clear it so it cannot be
      // copied out of a stale panel.
      if (!r.error) {
        setResult(null);
        setCopied(false);
      }
      setRevoked(r);
    });
  }

  async function handleCopy() {
    if (!portalUrl) return;
    try {
      await navigator.clipboard.writeText(portalUrl);
      setCopied(true);
    } catch {
      // Selection fallback: the URL is visible in the input below.
    }
  }

  return (
    <section className="glass p-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h3 className="text-base font-semibold text-navy-800 dark:text-navy-100">
            Client portal
          </h3>
          <p className="mt-1 max-w-xl text-sm text-navy-400">
            Publishes the published deliverables to a private storage container and issues a
            time-limited link the client can open without signing in. The link points at
            this appliance, which mints a short-lived storage credential for each request,
            so it can be withdrawn at any time. It expires automatically and is shown only
            once — copy it now. Publishing again withdraws the previous link.
          </p>
          {latestPublication && !portalUrl && (
            <PublicationStatus
              publication={latestPublication}
              isLive={isLive}
              republishNeeded={republishNeeded}
            />
          )}
        </div>
        {/* CR-CORE-01 / AWS-F-04: the portal upload needs the appliance's object
            storage, which both clouds now provide (board CORE #70). When it is
            not configured at all, show a short disabled-state note instead of a
            button that would fail. */}
        <PublishControl
          storageAvailable={storageAvailable}
          isPublishing={isPublishing}
          hasPublishedDeliverables={hasPublishedDeliverables}
          republish={latestPublication !== null}
          onPublish={handlePublish}
        />
      </div>

      {storageAvailable && (isLive || portalUrl) && (
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={handleRevoke}
            disabled={isRevoking}
            className="inline-flex items-center rounded-lg border border-red-800/40 px-3 py-1.5 text-xs font-medium text-red-600 hover:bg-red-100/60 disabled:cursor-not-allowed disabled:opacity-50 dark:text-red-400 dark:hover:bg-red-900/30"
          >
            {isRevoking ? "Withdrawing…" : "Withdraw portal link"}
          </button>
          <span className="text-xs text-navy-500">
            Stops every live link for this engagement immediately. Downloads already
            in flight finish; nothing new opens.
          </span>
        </div>
      )}

      <OutcomeNotices revoked={revoked} publishError={result?.error} />

      {portalUrl && (
        <PublishedLink
          portalUrl={portalUrl}
          deliverableCount={result?.deliverableCount}
          expiresAt={result?.expiresAt}
          copied={copied}
          onCopy={handleCopy}
        />
      )}
    </section>
  );
}

/** The publish button, or a note when this appliance has no object storage. */
function PublishControl({
  storageAvailable,
  isPublishing,
  hasPublishedDeliverables,
  republish,
  onPublish,
}: {
  storageAvailable: boolean;
  isPublishing: boolean;
  hasPublishedDeliverables: boolean;
  republish: boolean;
  onPublish: () => void;
}) {
  if (!storageAvailable) {
    return (
      <span className="inline-flex items-center rounded-lg border border-navy-700/40 bg-navy-50 px-4 py-2 text-sm font-medium text-navy-500 dark:bg-navy-800/20">
        Not available on this appliance
      </span>
    );
  }
  let label = republish ? "Re-publish portal" : "Publish portal";
  if (isPublishing) label = "Publishing…";
  return (
    <button
      type="button"
      onClick={onPublish}
      disabled={isPublishing || !hasPublishedDeliverables}
      title={hasPublishedDeliverables ? undefined : "Publish at least one deliverable first"}
      className="inline-flex items-center rounded-lg bg-teal-700 px-4 py-2 text-sm font-medium text-white hover:bg-teal-600 disabled:cursor-not-allowed disabled:opacity-50"
    >
      {label}
    </button>
  );
}

const ERROR_NOTICE =
  "mt-4 rounded-lg border border-red-800/40 bg-red-50 px-3 py-2 text-sm text-red-600 dark:bg-red-900/20 dark:text-red-400";

/** Results of the last withdraw and publish attempts. */
function OutcomeNotices({
  revoked,
  publishError,
}: {
  revoked: { error?: string; revokedCount?: number } | null;
  publishError?: string;
}) {
  const count = revoked?.revokedCount;
  return (
    <>
      {revoked?.error && <div className={ERROR_NOTICE}>{revoked.error}</div>}
      {count !== undefined && (
        <div className="mt-4 rounded-lg border border-navy-700/40 bg-navy-50 px-3 py-2 text-sm text-navy-600 dark:bg-navy-800/30 dark:text-navy-300">
          {count === 0
            ? "No live portal link to withdraw."
            : `Withdrawn — ${count} portal link(s) no longer open.`}
        </div>
      )}
      {publishError && <div className={ERROR_NOTICE}>{publishError}</div>}
    </>
  );
}

/** The one-time display of a freshly issued portal link. */
function PublishedLink({
  portalUrl,
  deliverableCount,
  expiresAt,
  copied,
  onCopy,
}: {
  portalUrl: string;
  deliverableCount?: number;
  expiresAt?: string;
  copied: boolean;
  onCopy: () => void;
}) {
  return (
    <div className="mt-4 rounded-lg border border-teal-800/40 bg-teal-50 px-3 py-3 text-sm text-teal-700 dark:bg-teal-900/20 dark:text-teal-300">
      <p className="font-medium">
        Portal published — {deliverableCount} deliverable(s). Expires{" "}
        {expiresAt ? new Date(expiresAt).toLocaleString() : "in 7 days"}.
      </p>
      <div className="mt-2 flex items-center gap-2">
        <input
          type="text"
          readOnly
          value={portalUrl}
          onFocus={(e) => e.target.select()}
          className="w-full rounded-lg border border-teal-800/30 bg-white/70 px-3 py-1.5 text-xs text-navy-800 dark:bg-navy-800/60 dark:text-navy-100"
        />
        <button
          type="button"
          onClick={onCopy}
          className="shrink-0 rounded-lg border border-teal-800/40 px-3 py-1.5 text-xs font-medium hover:bg-teal-100/60 dark:hover:bg-teal-900/40"
        >
          {copied ? "Copied" : "Copy link"}
        </button>
      </div>
      <p className="mt-2 text-xs opacity-80">
        This link is not stored anywhere — if it is lost, re-publish to issue a new one.
      </p>
    </div>
  );
}
