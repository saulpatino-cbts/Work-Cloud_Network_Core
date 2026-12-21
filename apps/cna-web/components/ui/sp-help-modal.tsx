"use client";

import { useState, useRef, useEffect } from "react";
import type { ApplianceCloud } from "@/lib/ai-engine-rules";

import {
  AZURE_BGP_CUSTOM_ROLE_NAME,
  AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE,
  AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING,
  AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS,
  AZURE_DISCOVERY_REQUIRED_ROLE,
  AZURE_SUBSCRIPTION_ID_PLACEHOLDER,
  buildBgpCustomRoleDefinition,
  describeMissingWithoutBgpActions,
} from "@/lib/azure-discovery-permissions";

export function SpHelpModal({ cloud = "azure" }: { cloud?: ApplianceCloud }) {
  const isAws = cloud === "aws";
  const [open, setOpen] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      if (dialog.open) {
        dialog.close();
      }
    }
  }, [open]);

  const handleBackdropClick = (e: React.MouseEvent<HTMLDialogElement>) => {
    const dialog = dialogRef.current;
    if (e.target === dialog) {
      setOpen(false);
    }
  };

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="text-xs text-teal-700 dark:text-teal-400 hover:underline"
      >
        How do I create these?
      </button>

      <dialog
        ref={dialogRef}
        onClose={() => setOpen(false)}
        onClick={handleBackdropClick}
        aria-labelledby="sp-modal-title"
        className="m-auto w-full max-w-2xl max-h-[90vh] overflow-y-auto rounded-xl bg-white dark:bg-navy-900 shadow-2xl border-0 p-0 outline-none backdrop:bg-black/40"
      >
        <div className="relative z-10 w-full bg-white dark:bg-navy-900">
            {/* Header */}
            <div className="sticky top-0 flex items-center justify-between border-b border-gray-200 dark:border-navy-700 bg-white dark:bg-navy-900 px-6 py-4">
              <div>
                <h2 id="sp-modal-title" className="text-base font-semibold text-gray-900 dark:text-navy-50">
                  {isAws ? "Setting up AWS Discovery Access" : "Creating an Azure Service Principal"}
                </h2>
                <p className="mt-0.5 text-xs text-gray-500 dark:text-navy-400">
                  {isAws
                    ? "CNA assumes a read-only discovery role in the target account, using the appliance's own AWS identity or an access key."
                    : "A Service Principal lets CNA read your Azure tenant without using a personal account."}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                aria-label="Close dialog"
                className="rounded-lg p-1.5 text-gray-400 dark:text-navy-500 hover:bg-gray-100 dark:hover:bg-navy-800 hover:text-gray-600 dark:hover:text-navy-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500"
              >
                <svg
                  className="h-5 w-5"
                  fill="none"
                  viewBox="0 0 24 24"
                  stroke="currentColor"
                  strokeWidth={2}
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    d="M6 18L18 6M6 6l12 12"
                  />
                </svg>
              </button>
            </div>

            {/* Body */}
            {isAws ? (
              <div className="space-y-4 px-6 py-5 text-sm text-gray-700 dark:text-navy-200">
                <ol className="list-decimal space-y-2 pl-5">
                  <li>
                    In the target account, use an IAM role with the read permissions needed for discovery.
                    Its trust policy must allow the caller to assume it, and the caller needs permission
                    to call <code>sts:AssumeRole</code> for that role.
                  </li>
                  <li>
                    <span className="font-medium">Appliance identity</span> (AWS-hosted appliance,
                    recommended): the caller is the appliance&apos;s ECS task role, so no key is stored. Put
                    that role&apos;s ARN (from the appliance administrator) as the trust policy&apos;s
                    principal. The form generates this connection&apos;s external ID and shows it read-only;
                    copy that value into the trust policy as a <code>StringEquals</code> condition on{" "}
                    <code>sts:ExternalId</code>, exactly as shown. The management-account role also needs{" "}
                    <code>organizations:ListAccounts</code>.
                  </li>
                  <li>
                    <span className="font-medium">Access key</span> (Azure-hosted appliance, or fallback):
                    ask your AWS administrator for a dedicated scanner-user key, never a root user key, and
                    enter the access key ID and secret. An external ID is recommended.
                  </li>
                  <li>Enter the role ARN and use Test Connection before saving.</li>
                </ol>
                <ExternalLink href="https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_common-scenarios_third-party.html">
                  AWS IAM documentation: access to accounts owned by third parties (external ID)
                </ExternalLink>
                <ExternalLink href="https://docs.aws.amazon.com/IAM/latest/UserGuide/tutorial_cross-account-with-roles.html">
                  AWS IAM documentation: access across AWS accounts using roles
                </ExternalLink>
              </div>
            ) : (
            <div className="space-y-6 px-6 py-5 text-sm text-gray-700 dark:text-navy-200">

              {/* What is an SP */}
              <div className="rounded-lg bg-teal-50 dark:bg-teal-900/20 px-4 py-3 text-xs text-teal-900 dark:text-teal-200">
                <p className="font-semibold">Why is this needed?</p>
                <p className="mt-1">
                  CNA needs access to your Azure environment to discover network
                  topology, NSG rules, VNets, and firewall configurations. A
                  Service Principal acts like a dedicated &quot;robot user&quot; — it only
                  gets the permissions you explicitly grant (minimum:{" "}
                  <strong>{AZURE_DISCOVERY_REQUIRED_ROLE}</strong> on each subscription,
                  a read-only role). No personal account credentials are ever stored.
                </p>
              </div>

              {/* Step 1 */}
              <Step number={1} title="Register the application in Entra ID">
                <ol className="list-decimal space-y-1.5 pl-5 text-gray-600 dark:text-navy-300">
                  <li>
                    Open the{" "}
                    <ExternalLink href="https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade">
                      Azure Portal → App registrations
                    </ExternalLink>
                  </li>
                  <li>
                    Click <Kbd>+ New registration</Kbd>
                  </li>
                  <li>
                    <strong>Name:</strong> something descriptive, e.g.{" "}
                    <Code>cna-discovery-sp</Code>
                  </li>
                  <li>
                    <strong>Supported account types:</strong> leave as
                    &quot;Accounts in this organizational directory only&quot;
                  </li>
                  <li>
                    Click <Kbd>Register</Kbd>
                  </li>
                </ol>
              </Step>

              {/* Step 2 */}
              <Step number={2} title="Copy your Tenant ID and SP Client ID">
                <p className="mb-2 text-gray-600 dark:text-navy-300">
                  On the app&apos;s Overview page you&apos;ll see two important values:
                </p>
                <div className="space-y-2 rounded-lg border border-gray-200 dark:border-navy-700 bg-gray-50 dark:bg-navy-800/60 p-3">
                  <FieldRow
                    label="Application (client) ID"
                    target="SP Client ID field"
                    note="Identifies this specific app registration"
                  />
                  <FieldRow
                    label="Directory (tenant) ID"
                    target="Tenant ID field"
                    note="Identifies your Azure Active Directory tenant"
                  />
                </div>
              </Step>

              {/* Step 3 */}
              <Step number={3} title="Create a client secret">
                <ol className="list-decimal space-y-1.5 pl-5 text-gray-600 dark:text-navy-300">
                  <li>
                    In the left menu select{" "}
                    <strong>Certificates &amp; secrets</strong>
                  </li>
                  <li>
                    Click <Kbd>+ New client secret</Kbd>
                  </li>
                  <li>
                    Enter a description (e.g. <Code>cna-discovery</Code>) and
                    choose an expiry (24 months is typical)
                  </li>
                  <li>
                    Click <Kbd>Add</Kbd>
                  </li>
                  <li>
                    Copy the <strong>Value</strong> column immediately —{" "}
                    <span className="font-medium text-red-600 dark:text-red-400">
                      it is only shown once.
                    </span>{" "}
                    Paste it into the <strong>SP Client Secret</strong> field.
                  </li>
                </ol>
                <p className="mt-2 rounded bg-amber-50 dark:bg-amber-900/20 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
                  If you navigate away before copying, you must delete the
                  secret and create a new one. The ID column is not the secret —
                  only the Value column is.
                </p>
              </Step>

              {/* Step 4 */}
              <Step
                number={4}
                title={`Grant ${AZURE_DISCOVERY_REQUIRED_ROLE} access to your subscriptions`}
              >
                <p className="mb-2 text-gray-600 dark:text-navy-300">
                  Repeat for each subscription you want CNA to discover:
                </p>
                <ol className="list-decimal space-y-1.5 pl-5 text-gray-600 dark:text-navy-300">
                  <li>
                    Go to{" "}
                    <ExternalLink href="https://portal.azure.com/#view/Microsoft_Azure_Billing/SubscriptionsBlade">
                      Subscriptions
                    </ExternalLink>{" "}
                    and open the target subscription
                  </li>
                  <li>
                    Select <strong>Access control (IAM)</strong> in the left
                    menu
                  </li>
                  <li>
                    Click <Kbd>+ Add</Kbd> → <Kbd>Add role assignment</Kbd>
                  </li>
                  <li>
                    <strong>Role:</strong> search for and select{" "}
                    <Code>{AZURE_DISCOVERY_REQUIRED_ROLE}</Code>
                  </li>
                  <li>
                    <strong>Members:</strong> click &quot;+ Select members&quot; and
                    search for your app registration name (e.g.{" "}
                    <Code>cna-discovery-sp</Code>)
                  </li>
                  <li>
                    Click <Kbd>Review + assign</Kbd> twice to confirm
                  </li>
                </ol>
                <p className="mt-2 text-xs text-gray-500 dark:text-navy-400">
                  Tip: if you have hundreds of subscriptions, assign{" "}
                  {AZURE_DISCOVERY_REQUIRED_ROLE} at the Management Group level and it
                  propagates to all child subscriptions automatically.
                </p>
              </Step>

              {/* Minimum permissions callout. Keyed on `open` so transient copy
                  state does not survive a close/reopen of the dialog. */}
              <PermissionsCallout key={open ? "open" : "closed"} />

              {/* Microsoft docs link */}
              <p className="text-xs text-gray-500 dark:text-navy-400">
                Microsoft documentation:{" "}
                <ExternalLink href="https://learn.microsoft.com/en-us/entra/identity-platform/howto-create-service-principal-portal">
                  Create a service principal in the Azure portal
                </ExternalLink>
              </p>
            </div>
            )}

            {/* Footer */}
            <div className="sticky bottom-0 flex justify-end border-t border-gray-200 dark:border-navy-700 bg-white dark:bg-navy-900 px-6 py-3">
              <button
                type="button"
                onClick={() => setOpen(false)}
                className="rounded-lg bg-teal-500 px-4 py-2 text-sm font-bold text-navy-800 hover:bg-[#00c9a2] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500"
              >
                Got it
              </button>
            </div>
          </div>
        </dialog>
      </>
    );
  }

// ── Small helpers ─────────────────────────────────────────────────────────────

/**
 * What the required role does and does not cover, and the two ways to add the
 * optional extras. Every role name and action string comes from
 * `lib/azure-discovery-permissions`, never from text typed here.
 */
function PermissionsCallout() {
  const roleJson = buildBgpCustomRoleDefinition();
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const copyTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (copyTimer.current !== null) clearTimeout(copyTimer.current);
    },
    [],
  );

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(roleJson);
      setCopied(true);
      setCopyFailed(false);
      if (copyTimer.current !== null) clearTimeout(copyTimer.current);
      copyTimer.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
      setCopyFailed(true);
    }
  };

  return (
    <div className="rounded-lg border border-amber-100 dark:border-amber-900/40 bg-amber-50 dark:bg-amber-900/20 px-4 py-3 text-xs">
      <p className="mb-1.5 font-semibold text-amber-800 dark:text-amber-300">
        Why {AZURE_DISCOVERY_REQUIRED_ROLE} is enough
      </p>
      <p className="mb-2 text-amber-700 dark:text-amber-300">
        CNA only reads — it never creates, modifies, or deletes anything. The{" "}
        {AZURE_DISCOVERY_REQUIRED_ROLE} role grants <Code>*/read</Code> across its scope,
        which covers every call discovery makes: VNets and subnets, NSG rules, route
        tables, firewalls, virtual network gateways, load balancers, private DNS,
        peerings, and month-to-date network cost.
      </p>

      <p className="mb-1 font-semibold text-gray-700 dark:text-navy-200">
        Three optional extras
      </p>
      <p className="mb-2 text-gray-600 dark:text-navy-300">
        BGP lookups on virtual network gateways are POST operations, which{" "}
        <Code>*/read</Code> does not match. Discovery still completes without them — only{" "}
        {describeMissingWithoutBgpActions()} are left empty. To collect them, create a
        small custom role named <Code>{AZURE_BGP_CUSTOM_ROLE_NAME}</Code> with exactly
        these actions:
      </p>
      <ul className="mb-2 space-y-0.5 text-gray-500 dark:text-navy-400">
        {AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS.map((a) => (
          <li key={a.action}>
            <Code>{a.action}</Code>
          </li>
        ))}
      </ul>

      <div className="mb-1 flex items-center gap-2">
        <button
          type="button"
          onClick={handleCopy}
          className="rounded border border-gray-300 dark:border-navy-600 bg-white dark:bg-navy-800 px-2 py-1 text-[11px] font-medium text-gray-700 dark:text-navy-200 hover:bg-gray-100 dark:hover:bg-navy-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500"
        >
          Copy role definition JSON
        </button>
        <span aria-live="polite" className="text-[11px] text-gray-500 dark:text-navy-400">
          {copied ? "Copied" : copyFailed ? "Copy failed — select the text below" : ""}
        </span>
      </div>
      <pre
        tabIndex={0}
        aria-label={`${AZURE_BGP_CUSTOM_ROLE_NAME} custom role definition, JSON`}
        className="mb-2 max-h-48 overflow-auto rounded bg-gray-100 dark:bg-navy-800 p-2 font-mono text-[11px] text-gray-700 dark:text-navy-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500"
      >
        {roleJson}
      </pre>
      <p className="mb-3 text-gray-600 dark:text-navy-300">
        Replace <Code>{AZURE_SUBSCRIPTION_ID_PLACEHOLDER}</Code> with each subscription
        GUID, save as <Code>bgp-role.json</Code>, then run{" "}
        <Code>az role definition create --role-definition bgp-role.json</Code> and assign
        the role to the app registration alongside {AZURE_DISCOVERY_REQUIRED_ROLE}.
      </p>

      <p className="text-gray-600 dark:text-navy-300">
        If your organization prefers a built-in role,{" "}
        <strong>{AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE}</strong> also includes these three
        actions — but it {AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING}, far more than
        discovery uses. {AZURE_DISCOVERY_REQUIRED_ROLE} on its own, or{" "}
        {AZURE_DISCOVERY_REQUIRED_ROLE} plus the custom role above, is the recommended
        path.
      </p>
    </div>
  );
}

function Step({
  number,
  title,
  children,
}: {
  number: number;
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div>
      <div className="mb-2 flex items-center gap-2">
        <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-teal-500 text-xs font-bold text-navy-800">
          {number}
        </span>
        <h3 className="font-semibold text-gray-900 dark:text-navy-50">{title}</h3>
      </div>
      <div className="ml-8">{children}</div>
    </div>
  );
}

function FieldRow({
  label,
  target,
  note,
}: {
  label: string;
  target: string;
  note: string;
}) {
  return (
    <div className="flex items-start justify-between gap-4 text-xs">
      <span className="font-medium text-gray-700 dark:text-navy-200">{label}</span>
      <span className="text-right text-gray-500 dark:text-navy-400">
        → paste into <span className="font-medium text-gray-800 dark:text-navy-100">{target}</span>
        <br />
        <span className="text-gray-500 dark:text-navy-400">{note}</span>
      </span>
    </div>
  );
}

function Code({ children }: { children: React.ReactNode }) {
  return (
    <code className="rounded bg-gray-100 dark:bg-navy-800 px-1 py-0.5 font-mono text-[11px] text-gray-700 dark:text-navy-200">
      {children}
    </code>
  );
}

function Kbd({ children }: { children: React.ReactNode }) {
  return (
    <kbd className="rounded border border-gray-300 dark:border-navy-600 bg-gray-100 dark:bg-navy-800 px-1.5 py-0.5 font-sans text-[11px] text-gray-700 dark:text-navy-200">
      {children}
    </kbd>
  );
}

function ExternalLink({
  href,
  children,
}: {
  href: string;
  children: React.ReactNode;
}) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1 text-teal-700 dark:text-teal-400 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500"
    >
      {children}
      <span className="sr-only">(opens in new tab)</span>
      <svg
        aria-hidden="true"
        focusable="false"
        className="h-3 w-3"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2}
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14"
        />
      </svg>
    </a>
  );
}
