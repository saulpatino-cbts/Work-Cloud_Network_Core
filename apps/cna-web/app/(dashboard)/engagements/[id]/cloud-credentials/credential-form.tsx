"use client";

import { useState, useTransition, useRef } from "react";
import {
  addAwsCredential,
  addBulkCredentials,
  prepareAwsApplianceCredential,
  testAwsConnection,
  verifyAwsApplianceCredential,
  testAzureConnection,
} from "./actions";
import { SpHelpModal } from "@/components/ui/sp-help-modal";
import type { ApplianceCloud } from "@/lib/ai-engine-rules";
import {
  APPLIANCE_IDENTITY_CLOUD,
  defaultAwsAuthMode,
  type AwsAuthModeValue,
} from "@/lib/aws-auth-mode";

type Platform = "AZURE" | "AWS";

interface Subscription {
  name: string;
  subscriptionId: string;
  tenantId?: string;
}

const GUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const isGuid = (s: string) => GUID_RE.test(s.trim());

function parseSubscriptionCsv(text: string): {
  subs: Subscription[];
  errors: string[];
} {
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (!lines.length) return { subs: [], errors: ["CSV file is empty."] };

  const dataLines = lines[0].toLowerCase().includes("subscription")
    ? lines.slice(1)
    : lines;

  const errors: string[] = [];
  const subs: Subscription[] = [];

  for (let i = 0; i < dataLines.length; i++) {
    const cols = dataLines[i]
      .split(",")
      .map((c) => c.trim().replace(/^"|"$/g, ""));
    const [rawName = "", rawSubId = "", rawTenantId = ""] = cols;

    if (!rawName && !rawSubId) continue;

    if (!isGuid(rawSubId)) {
      errors.push(`Row ${i + 1}: "${rawSubId}" is not a valid subscription ID (expected GUID)`);
      continue;
    }
    if (rawTenantId && !isGuid(rawTenantId)) {
      errors.push(`Row ${i + 1}: "${rawTenantId}" is not a valid tenant ID (expected GUID)`);
      continue;
    }

    subs.push({
      name: rawName.trim() || rawSubId.trim(),
      subscriptionId: rawSubId.trim(),
      tenantId: rawTenantId.trim() || undefined,
    });
  }

  return { subs, errors };
}

function downloadTemplate() {
  const csv = [
    "subscription_name,subscription_id,tenant_id",
    "Production,xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx,xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "Staging,yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy,xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
  ].join("\n");
  const blob = new Blob([csv], { type: "text/csv" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "subscription_import_template.csv";
  a.click();
  URL.revokeObjectURL(url);
}

// Board CORE #193 (security review F12): the complete trust policy document
// the client sets on the scanner role for appliance-identity mode. The task
// role ARN is a placeholder — it comes from the appliance's deployment
// outputs, never from this code. The external ID is the one this appliance
// generated for the credential.
const IAM_POLICY_VERSION = "2012-10-17";
const TASK_ROLE_ARN_PLACEHOLDER = "<this appliance's ECS task role ARN>";
// Session names of the appliance's sign-ins (and of the trust probes before
// each one); mirror AWS_TEST_CONNECTION_SESSION_NAME and
// AWS_DISCOVERY_SESSION_NAME in cna/core/auth.py so the CloudTrail note names
// exactly what clients will see.
const AWS_TEST_CONNECTION_SESSION_NAME = "CNA-TestConnection";
const AWS_DISCOVERY_SESSION_NAME = "CNA-Discovery";
const EXTERNAL_ID_PLACEHOLDER = "<generate the external ID first>";

function applianceTrustPolicy(externalId: string | null): string {
  return JSON.stringify(
    {
      Version: IAM_POLICY_VERSION,
      Statement: [
        {
          Effect: "Allow",
          Principal: { AWS: TASK_ROLE_ARN_PLACEHOLDER },
          Action: "sts:AssumeRole",
          Condition: { StringEquals: { "sts:ExternalId": externalId ?? EXTERNAL_ID_PLACEHOLDER } },
        },
      ],
    },
    null,
    2,
  );
}

const INPUT_CLS =
  "mt-1 block w-full rounded-lg border border-navy-600/50 bg-white/60 dark:bg-navy-800/60 px-3 py-2 text-sm text-navy-800 dark:text-navy-100 placeholder-navy-500 focus:border-teal-500 focus:outline-none focus:ring-1 focus:ring-teal-500";

export function CredentialForm({ engagementId, cloud }: { engagementId: string; cloud: ApplianceCloud }) {
  const [platform, setPlatform] = useState<Platform>(cloud === "aws" ? "AWS" : "AZURE");

  const [tenantId, setTenantId] = useState("");
  const [spClientId, setSpClientId] = useState("");
  const [spClientSecret, setSpClientSecret] = useState("");

  const [subscriptions, setSubscriptions] = useState<Subscription[]>([]);
  const [manualName, setManualName] = useState("");
  const [manualSubId, setManualSubId] = useState("");
  const [manualSubIdError, setManualSubIdError] = useState("");
  const [csvErrors, setCsvErrors] = useState<string[]>([]);

  const [testResult, setTestResult] = useState<{
    ok: boolean;
    subscriptions?: string[];
    error?: string;
  } | null>(null);
  const [saveResult, setSaveResult] = useState<{
    error?: string;
    success?: boolean;
    count?: number;
  } | null>(null);

  const [awsLabel, setAwsLabel] = useState("");
  const [awsRoleArn, setAwsRoleArn] = useState("");
  const [awsExternalId, setAwsExternalId] = useState("");
  const [awsRegions, setAwsRegions] = useState("");
  const [awsAccessKeyId, setAwsAccessKeyId] = useState("");
  const [awsSecretAccessKey, setAwsSecretAccessKey] = useState("");
  // Appliance identity is offered only on an AWS-hosted appliance; the server
  // re-checks this against its own CNA_APPLIANCE_CLOUD on every request.
  const applianceIdentityAvailable = cloud === APPLIANCE_IDENTITY_CLOUD;
  const [awsAuthMode, setAwsAuthMode] = useState<AwsAuthModeValue>(defaultAwsAuthMode(cloud));
  // Appliance identity: the external ID the server generated for this label.
  // Shown read-only; there is no way to type or edit it.
  const [awsApplianceExternalId, setAwsApplianceExternalId] = useState<string | null>(null);
  const [awsGenerateError, setAwsGenerateError] = useState<string | null>(null);
  const [isGenerating, startGenerate] = useTransition();
  // The label as typed now, for discarding a generate response that was
  // requested for an earlier label (the input is also locked while pending).
  const awsLabelRef = useRef(awsLabel);
  const usesAwsKey = awsAuthMode === "ACCESS_KEY";
  const [awsTestResult, setAwsTestResult] = useState<{
    ok: boolean;
    callerAccount?: string;
    assumedRoleArn?: string;
    error?: string;
  } | null>(null);
  const [awsSaveResult, setAwsSaveResult] = useState<{
    error?: string;
    success?: boolean;
  } | null>(null);

  const [isTesting, startTest] = useTransition();
  const [isSaving, startSave] = useTransition();
  const fileInputRef = useRef<HTMLInputElement>(null);

  function handleCsvUpload(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (ev) => {
      const text = ev.target?.result as string;
      const { subs, errors } = parseSubscriptionCsv(text);
      setCsvErrors(errors);
      setSaveResult(null);
      if (subs.length > 0) {
        if (!tenantId && subs[0].tenantId) setTenantId(subs[0].tenantId);
        setSubscriptions((prev) => {
          const existing = new Set(prev.map((s) => s.subscriptionId));
          return [...prev, ...subs.filter((s) => !existing.has(s.subscriptionId))];
        });
      }
    };
    reader.readAsText(file);
    e.target.value = "";
  }

  function addManual() {
    const subId = manualSubId.trim();
    if (!subId) return;
    if (!isGuid(subId)) {
      setManualSubIdError("Must be a GUID (xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx)");
      return;
    }
    if (subscriptions.some((s) => s.subscriptionId === subId)) {
      setManualSubIdError("This subscription ID is already in the list.");
      return;
    }
    setManualSubIdError("");
    setSubscriptions((prev) => [
      ...prev,
      { name: manualName.trim() || subId, subscriptionId: subId },
    ]);
    setManualName("");
    setManualSubId("");
    setSaveResult(null);
  }

  function removeSubscription(subscriptionId: string) {
    setSubscriptions((prev) => prev.filter((s) => s.subscriptionId !== subscriptionId));
    setSaveResult(null);
  }

  function handleTest() {
    setTestResult(null);
    startTest(async () => {
      const result = await testAzureConnection({ tenantId, spClientId, spClientSecret });
      setTestResult(result);
    });
  }

  function handleSave() {
    setSaveResult(null);
    startSave(async () => {
      const result = await addBulkCredentials({
        engagementId,
        tenantId,
        spClientId,
        spClientSecret,
        subscriptions,
      });
      setSaveResult(result);
      if (result.success) {
        setSubscriptions([]);
        setManualName("");
        setManualSubId("");
        setCsvErrors([]);
        setTestResult(null);
      }
    });
  }

  const canTest = !!tenantId && !!spClientId && !!spClientSecret;
  const canSave = canTest && subscriptions.length > 0 && !isSaving;

  function handleAwsTest() {
    setAwsTestResult(null);
    startTest(async () => {
      const result = await testAwsConnection({
        engagementId,
        roleArn: awsRoleArn,
        externalId: awsExternalId || undefined,
        authMode: "ACCESS_KEY",
        accessKeyId: awsAccessKeyId,
        secretAccessKey: awsSecretAccessKey,
      });
      setAwsTestResult(result);
    });
  }

  function handleAwsGenerate() {
    setAwsGenerateError(null);
    startGenerate(async () => {
      const requestedLabel = awsLabel;
      const result = await prepareAwsApplianceCredential({ engagementId, label: requestedLabel });
      // The external ID belongs to the label it was generated for; never show
      // it under a label that has changed since.
      if (awsLabelRef.current !== requestedLabel) return;
      if (result.ok && result.externalId) setAwsApplianceExternalId(result.externalId);
      else setAwsGenerateError(result.error ?? "Could not generate the external ID.");
    });
  }

  // Appliance identity saves only after a successful test (security review F2).
  function handleAwsVerify() {
    setAwsTestResult(null);
    setAwsSaveResult(null);
    startSave(async () => {
      const result = await verifyAwsApplianceCredential({
        engagementId,
        label: awsLabel,
        roleArn: awsRoleArn,
        regions: awsRegions.split(","),
      });
      if (result.ok) {
        setAwsTestResult({ ok: true, callerAccount: result.callerAccount, assumedRoleArn: awsRoleArn });
        setAwsSaveResult({ success: true });
      } else {
        setAwsTestResult({ ok: false, error: result.error });
      }
    });
  }

  function handleAwsSave() {
    setAwsSaveResult(null);
    startSave(async () => {
      const fd = new FormData();
      fd.set("engagementId", engagementId);
      fd.set("label", awsLabel);
      fd.set("awsRoleArn", awsRoleArn);
      fd.set("awsExternalId", awsExternalId);
      fd.set("awsRegions", awsRegions);
      fd.set("awsAuthMode", "ACCESS_KEY");
      fd.set("awsAccessKeyId", awsAccessKeyId);
      fd.set("awsSecretAccessKey", awsSecretAccessKey);
      const result = await addAwsCredential(null, fd);
      setAwsSaveResult(result);
      if (result.success) setAwsTestResult(null);
    });
  }

  const canTestAws = usesAwsKey && !!awsRoleArn && !!awsAccessKeyId && !!awsSecretAccessKey;
  const canSaveAws = canTestAws && !!awsLabel && !isSaving;
  const canGenerateAws = !usesAwsKey && !!awsLabel.trim() && !awsApplianceExternalId && !isGenerating;
  const canVerifyAws = !usesAwsKey && !!awsApplianceExternalId && !!awsRoleArn && !isSaving;

  return (
    <div className="space-y-5">
      {/* Platform tabs */}
      <div className="flex gap-2">
        <button
          type="button"
          onClick={() => setPlatform("AZURE")}
          className={`rounded-lg px-4 py-1.5 text-sm font-medium transition-colors ${
            platform === "AZURE"
              ? "bg-teal-700 text-white"
              : "bg-navy-100/60 dark:bg-navy-700/60 text-navy-400 dark:text-navy-300 hover:bg-navy-200 dark:hover:bg-navy-700"
          }`}
        >
          Azure
        </button>
        <button
          type="button"
          onClick={() => setPlatform("AWS")}
          className={`rounded-lg px-4 py-1.5 text-sm font-medium transition-colors ${
            platform === "AWS"
              ? "bg-teal-700 text-white"
              : "bg-navy-100/60 dark:bg-navy-700/60 text-navy-400 dark:text-navy-300 hover:bg-navy-200 dark:hover:bg-navy-700"
          }`}
        >
          AWS
        </button>
      </div>

      {platform === "AZURE" && (
        <div className="space-y-6">
          {/* ── Authentication ── */}
          <div>
            <div className="mb-3 flex items-center justify-between">
              <p className="label-caps text-navy-400">Authentication</p>
              <SpHelpModal cloud="azure" />
            </div>
            <div className="grid gap-4 sm:grid-cols-3">
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-azure-tenant-id">Tenant ID</label>
                <input
                  type="text"
                  id="cred-azure-tenant-id" value={tenantId}
                  onChange={(e) => setTenantId(e.target.value)}
                  placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-azure-sp-client-id">SP Client ID</label>
                <input
                  type="text"
                  id="cred-azure-sp-client-id" value={spClientId}
                  onChange={(e) => setSpClientId(e.target.value)}
                  placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-azure-sp-client-secret">SP Client Secret</label>
                <input
                  type="password"
                  id="cred-azure-sp-client-secret" value={spClientSecret}
                  onChange={(e) => setSpClientSecret(e.target.value)}
                  placeholder="••••••••••••••••"
                  autoComplete="new-password"
                  className={INPUT_CLS}
                />
              </div>
            </div>
          </div>

          {/* ── Subscriptions ── */}
          <div>
            <div className="mb-3 flex items-center justify-between">
              <p className="label-caps text-navy-400">
                Subscriptions
                {subscriptions.length > 0 && (
                  <span className="ml-1.5 font-normal normal-case text-navy-500">
                    ({subscriptions.length} pending)
                  </span>
                )}
              </p>
              <div className="flex items-center gap-4 text-xs">
                <button type="button" onClick={downloadTemplate} className="text-teal-700 dark:text-teal-400 hover:underline">
                  Download template
                </button>
                <label className="cursor-pointer text-teal-700 dark:text-teal-400 hover:underline">
                  Import CSV
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept=".csv,text/csv"
                    onChange={handleCsvUpload}
                    className="sr-only"
                  />
                </label>
              </div>
            </div>

            {csvErrors.length > 0 && (
              <div className="mb-3 rounded-lg border border-amber-800/40 bg-amber-50 dark:bg-amber-900/20 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                {csvErrors.map((err, i) => <p key={i}>{err}</p>)}
              </div>
            )}

            {subscriptions.length > 0 && (
              <div className="mb-3 flex flex-wrap gap-2">
                {subscriptions.map((sub) => (
                  <span
                    key={sub.subscriptionId}
                    className="inline-flex items-center gap-1.5 rounded-full border border-teal-800/40 bg-teal-50 dark:bg-teal-900/20 px-3 py-1 text-xs text-teal-700 dark:text-teal-300"
                  >
                    <span className="font-medium">{sub.name}</span>
                    <span className="text-teal-700 dark:text-teal-500">{sub.subscriptionId.slice(0, 8)}…</span>
                    <button
                      type="button"
                      onClick={() => removeSubscription(sub.subscriptionId)}
                      className="ml-0.5 rounded-full p-0.5 text-teal-700 dark:text-teal-400 hover:bg-teal-50 dark:hover:bg-teal-800/40"
                      title={`Remove ${sub.name}`}
                    >
                      ✕
                    </button>
                  </span>
                ))}
              </div>
            )}

            <div className="flex gap-2">
              <input
                type="text"
                id="cred-azure-sub-name" aria-label="Subscription name" value={manualName}
                onChange={(e) => setManualName(e.target.value)}
                placeholder="Subscription name"
                autoComplete="off"
                className="w-48 shrink-0 rounded-lg border border-navy-600/50 bg-white/60 dark:bg-navy-800/60 px-3 py-2 text-sm text-navy-800 dark:text-navy-100 placeholder-navy-500 focus:border-teal-500 focus:outline-none focus:ring-1 focus:ring-teal-500"
              />
              <div className="flex flex-1 flex-col">
                <input
                  type="text"
                  id="cred-azure-sub-id" aria-label="Subscription ID" value={manualSubId}
                  onChange={(e) => { setManualSubId(e.target.value); setManualSubIdError(""); }}
                  onKeyDown={(e) => e.key === "Enter" && addManual()}
                  placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                  autoComplete="off"
                  className={`block w-full rounded-lg border px-3 py-2 text-sm text-navy-800 dark:text-navy-100 placeholder-navy-500 focus:outline-none focus:ring-1 bg-white/60 dark:bg-navy-800/60 ${
                    manualSubIdError
                      ? "border-red-700/60 focus:border-red-500 focus:ring-red-500"
                      : "border-navy-600/50 focus:border-teal-500 focus:ring-teal-500"
                  }`}
                />
                {manualSubIdError && (
                  <p className="mt-1 text-xs text-red-600 dark:text-red-400">{manualSubIdError}</p>
                )}
              </div>
              <button
                type="button"
                onClick={addManual}
                disabled={!manualSubId.trim()}
                className="shrink-0 rounded-lg border border-navy-600/50 bg-navy-100/60 dark:bg-navy-700/40 px-3 py-2 text-sm font-medium text-navy-500 dark:text-navy-200 hover:bg-navy-100/60 dark:hover:bg-navy-700/60 disabled:cursor-not-allowed disabled:opacity-40"
              >
                Add
              </button>
            </div>
            <p className="mt-1.5 text-xs text-navy-500">
              Add subscriptions individually or import a CSV. Tenant ID from CSV auto-fills above if blank.
            </p>
          </div>

          {testResult && (
            <div className={`rounded-lg px-3 py-2 text-sm ${testResult.ok ? "border border-teal-800/40 bg-teal-50 dark:bg-teal-900/20 text-teal-700 dark:text-teal-300" : "border border-red-800/40 bg-red-50 dark:bg-red-900/20 text-red-600 dark:text-red-400"}`}>
              {testResult.ok ? (
                <>
                  <p className="font-medium">Connection successful</p>
                  {testResult.subscriptions && testResult.subscriptions.length > 0 && (
                    <ul className="mt-1 list-disc pl-4 text-xs">
                      {testResult.subscriptions.slice(0, 10).map((s) => <li key={s}>{s}</li>)}
                      {testResult.subscriptions.length > 10 && (
                        <li>+{testResult.subscriptions.length - 10} more</li>
                      )}
                    </ul>
                  )}
                </>
              ) : (
                <p>{testResult.error}</p>
              )}
            </div>
          )}

          {saveResult && (
            <div className={`rounded-lg px-3 py-2 text-sm ${saveResult.success ? "border border-teal-800/40 bg-teal-50 dark:bg-teal-900/20 text-teal-700 dark:text-teal-300" : "border border-red-800/40 bg-red-50 dark:bg-red-900/20 text-red-600 dark:text-red-400"}`}>
              {saveResult.success
                ? `${saveResult.count} subscription${saveResult.count !== 1 ? "s" : ""} saved.`
                : saveResult.error}
            </div>
          )}

          <div className="flex items-center justify-end gap-3 pt-1">
            <button
              type="button"
              onClick={handleTest}
              disabled={isTesting || !canTest}
              className="inline-flex items-center rounded-lg border border-navy-600/50 bg-navy-100/60 dark:bg-navy-700/40 px-4 py-2 text-sm font-medium text-navy-500 dark:text-navy-200 hover:bg-navy-100/60 dark:hover:bg-navy-700/60 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isTesting ? "Testing…" : "Test connection"}
            </button>
            <button
              type="button"
              onClick={handleSave}
              disabled={!canSave}
              className="inline-flex items-center rounded-lg bg-teal-700 px-4 py-2 text-sm font-medium text-white hover:bg-teal-600 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isSaving
                ? "Saving…"
                : subscriptions.length > 1
                  ? `Save ${subscriptions.length} subscriptions`
                  : "Save connection"}
            </button>
          </div>
        </div>
      )}

      {platform === "AWS" && (
        <div className="space-y-6">
          {/* ── Authentication ── */}
          <div>
            <div className="mb-3 flex items-center justify-between">
              <p className="label-caps text-navy-400">Authentication</p>
              <SpHelpModal cloud="aws" />
            </div>
            {applianceIdentityAvailable && (
              <fieldset className="mb-4 space-y-2">
                <legend className="sr-only">How the appliance signs in to AWS</legend>
                <label className="flex items-start gap-2 text-sm text-navy-600 dark:text-navy-200">
                  <input
                    type="radio"
                    name="cred-aws-auth-mode"
                    value="APPLIANCE_IDENTITY"
                    checked={awsAuthMode === "APPLIANCE_IDENTITY"}
                    onChange={() => setAwsAuthMode("APPLIANCE_IDENTITY")}
                    className="mt-1"
                  />
                  <span>
                    <span className="font-medium">Appliance identity (recommended)</span> — this
                    appliance&apos;s own AWS role assumes the read-only role. No access key is stored.
                  </span>
                </label>
                <label className="flex items-start gap-2 text-sm text-navy-600 dark:text-navy-200">
                  <input
                    type="radio"
                    name="cred-aws-auth-mode"
                    value="ACCESS_KEY"
                    checked={awsAuthMode === "ACCESS_KEY"}
                    onChange={() => setAwsAuthMode("ACCESS_KEY")}
                    className="mt-1"
                  />
                  <span>
                    <span className="font-medium">Access key (fallback)</span> — a long-lived scanner-user
                    key, stored encrypted. Use only if the role cannot trust this appliance.
                  </span>
                </label>
              </fieldset>
            )}
            <div className="grid gap-4 sm:grid-cols-2">
              {usesAwsKey && (
              <>
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-access-key-id">Access Key ID</label>
                <input
                  type="text"
                  id="cred-aws-access-key-id" value={awsAccessKeyId}
                  onChange={(e) => setAwsAccessKeyId(e.target.value)}
                  placeholder="AKIA…"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-secret-access-key">Secret Access Key</label>
                <input
                  type="password"
                  id="cred-aws-secret-access-key" value={awsSecretAccessKey}
                  onChange={(e) => setAwsSecretAccessKey(e.target.value)}
                  placeholder="••••••••••••••••"
                  autoComplete="new-password"
                  className={INPUT_CLS}
                />
              </div>
              </>
              )}
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-role-arn">Read-only Role ARN</label>
                <input
                  type="text"
                  id="cred-aws-role-arn" value={awsRoleArn}
                  onChange={(e) => setAwsRoleArn(e.target.value)}
                  placeholder="arn:aws:iam::123456789012:role/CNA-ReadOnly"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
              {usesAwsKey ? (
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-external-id">
                  External ID <span className="font-normal text-navy-500">(optional)</span>
                </label>
                <input
                  type="text"
                  id="cred-aws-external-id" value={awsExternalId}
                  onChange={(e) => setAwsExternalId(e.target.value)}
                  placeholder="client-chosen external ID"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
              ) : (
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-appliance-external-id">
                  External ID <span className="font-normal text-navy-500">(generated by this appliance)</span>
                </label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    id="cred-aws-appliance-external-id"
                    value={awsApplianceExternalId ?? ""}
                    readOnly
                    placeholder="Enter a connection label, then generate"
                    className={INPUT_CLS}
                  />
                  <button
                    type="button"
                    onClick={handleAwsGenerate}
                    disabled={!canGenerateAws}
                    className="mt-1 whitespace-nowrap rounded-lg border border-navy-600/50 px-3 py-2 text-sm font-medium text-navy-500 dark:text-navy-200 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {isGenerating ? "Generating…" : "Generate external ID"}
                  </button>
                </div>
                {awsGenerateError && (
                  <p className="mt-1 text-xs text-red-600 dark:text-red-400">{awsGenerateError}</p>
                )}
              </div>
              )}
            </div>
            {usesAwsKey ? (
              <p className="mt-2 text-xs text-navy-500">
                The access key authenticates against the management account; discovery then assumes the
                read-only role (with the external ID, when set) in each member account. The secret is
                stored encrypted.
                {applianceIdentityAvailable &&
                  " Prefer appliance identity: a stored long-lived key is a standing credential to rotate and protect."}
              </p>
            ) : (
              <div className="mt-2 space-y-2 text-xs text-navy-500">
                <p>
                  This appliance&apos;s ECS task role assumes the read-only role in the management
                  account, and the same role (same path and name) in each member account, presenting
                  the external ID this appliance generated for this connection. No key is entered or
                  stored. Each of those roles must have this trust policy — ask the appliance
                  administrator for the task role ARN:
                </p>
                <pre className="overflow-x-auto rounded-lg bg-navy-100/60 dark:bg-navy-800/60 p-2 font-mono">
                  {applianceTrustPolicy(awsApplianceExternalId)}
                </pre>
                <p>
                  The external ID is unique to this connection and cannot be changed; do not reuse it
                  elsewhere. The condition must be StringEquals on sts:ExternalId with
                  exactly this one value: no StringLike, no wildcard, no list of values. The
                  management-account role also needs organizations:ListAccounts. Test and save
                  refuses a role that can be assumed without this external ID or with a different
                  one, and a role in this appliance&apos;s own AWS account. That check is a
                  heuristic: it cannot detect every partial wildcard (such as cna-*-0*) or a
                  multi-value list, so set the condition exactly as shown.
                </p>
                <p>
                  The AWS account hosting this appliance is not assessed in this mode: discovery
                  skips it and reports it as skipped. If that account is in scope, add an
                  access-key connection for it.
                </p>
                <p>
                  Before each sign-in, and each hourly credential refresh during discovery, the
                  appliance checks the trust policy, so the client&apos;s CloudTrail shows two
                  expected AccessDenied AssumeRole events (no external ID, then a different one)
                  before each successful one, under the same session name:
                  {AWS_TEST_CONNECTION_SESSION_NAME} for Test and save,
                  {AWS_DISCOVERY_SESSION_NAME} for discovery.
                </p>
                <p>
                  The trust policy names the task role itself. If the appliance&apos;s task role is
                  ever deleted and recreated (even with the same name), AWS no longer matches it and
                  every client trust policy must be saved again.
                </p>
              </div>
            )}
          </div>

          {/* ── Scope ── */}
          <div>
            <p className="label-caps mb-3 text-navy-400">Scope</p>
            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-label">Connection label</label>
                <input
                  type="text"
                  id="cred-aws-label" value={awsLabel}
                  disabled={isGenerating}
                  onChange={(e) => {
                    awsLabelRef.current = e.target.value;
                    setAwsLabel(e.target.value);
                    // The generated external ID belongs to the label it was made for.
                    setAwsApplianceExternalId(null);
                  }}
                  placeholder="ACME Corp AWS Org"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-navy-400 dark:text-navy-300" htmlFor="cred-aws-regions">
                  Regions <span className="font-normal text-navy-500">(comma-separated; empty = all enabled)</span>
                </label>
                <input
                  type="text"
                  id="cred-aws-regions" value={awsRegions}
                  onChange={(e) => setAwsRegions(e.target.value)}
                  placeholder="us-east-1, eu-west-1"
                  autoComplete="off"
                  className={INPUT_CLS}
                />
              </div>
            </div>
          </div>

          {awsTestResult && (
            <div className={`rounded-lg px-3 py-2 text-sm ${awsTestResult.ok ? "border border-teal-800/40 bg-teal-50 dark:bg-teal-900/20 text-teal-700 dark:text-teal-300" : "border border-red-800/40 bg-red-50 dark:bg-red-900/20 text-red-600 dark:text-red-400"}`}>
              {awsTestResult.ok ? (
                <>
                  <p className="font-medium">Connection successful</p>
                  <p className="mt-1 text-xs">
                    {awsTestResult.callerAccount
                      ? `Caller account ${awsTestResult.callerAccount} can assume ${awsTestResult.assumedRoleArn ?? "the role"}`
                      : `This appliance can assume ${awsTestResult.assumedRoleArn ?? "the role"}`}
                  </p>
                </>
              ) : (
                <p>{awsTestResult.error}</p>
              )}
            </div>
          )}

          {awsSaveResult && (
            <div className={`rounded-lg px-3 py-2 text-sm ${awsSaveResult.success ? "border border-teal-800/40 bg-teal-50 dark:bg-teal-900/20 text-teal-700 dark:text-teal-300" : "border border-red-800/40 bg-red-50 dark:bg-red-900/20 text-red-600 dark:text-red-400"}`}>
              {awsSaveResult.success ? "AWS connection saved." : awsSaveResult.error}
            </div>
          )}

          {!usesAwsKey && (
          <div className="flex items-center justify-end gap-3 pt-1">
            <button
              type="button"
              onClick={handleAwsVerify}
              disabled={!canVerifyAws}
              className="inline-flex items-center rounded-lg bg-teal-700 px-4 py-2 text-sm font-medium text-white hover:bg-teal-600 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isSaving ? "Testing…" : "Test and save"}
            </button>
          </div>
          )}

          {usesAwsKey && (
          <div className="flex items-center justify-end gap-3 pt-1">
            <button
              type="button"
              onClick={handleAwsTest}
              disabled={isTesting || !canTestAws}
              className="inline-flex items-center rounded-lg border border-navy-600/50 bg-navy-100/60 dark:bg-navy-700/40 px-4 py-2 text-sm font-medium text-navy-500 dark:text-navy-200 hover:bg-navy-100/60 dark:hover:bg-navy-700/60 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isTesting ? "Testing…" : "Test connection"}
            </button>
            <button
              type="button"
              onClick={handleAwsSave}
              disabled={!canSaveAws}
              className="inline-flex items-center rounded-lg bg-teal-700 px-4 py-2 text-sm font-medium text-white hover:bg-teal-600 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isSaving ? "Saving…" : "Save connection"}
            </button>
          </div>
          )}
        </div>
      )}
    </div>
  );
}
