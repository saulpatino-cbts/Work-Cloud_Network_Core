// The AWS refusal messages a DiscoveryJob.errorMessage can hold, as complete
// templates (CORE #319 review). Every AwsAssumeRoleError and CredentialSourceError
// the backend raises is pinned here and in
// tests/fixtures/discovery_job_error_messages.json, and
// tests/unit/test_discovery_job_error_messages.py checks each construction in
// aws_discovery.py, cna/core/auth.py and apps/cna-api/main.py renders to one of
// them. A message is shown only when it matches a whole template; its only
// variable fields are the operator's own role ARN and a credential mode name.
import { AWS_NAME_CHARS, AWS_PARTITIONS, AWS_ROLE_PATH_CHARS, AWS_ROLE_PATH_MAX_LENGTH } from "./aws-auth-mode";
import { MAX_LEN } from "./summarize-error";

// The role ARN a refusal names: the operator's own input, already validated by
// parse_aws_role_arn, so the same grammar and limits (aws-auth-mode.ts). A
// path is "/" or "/<printable ASCII>/" of at most 512 characters, a name at most
// 64. Neither allows a space, so the slot cannot carry a sentence of provider text.
export const AWS_ROLE_ARN_PATTERN =
  `arn:(?:${AWS_PARTITIONS.join("|")}):iam::[0-9]{12}:role` +
  `/(?:[${AWS_ROLE_PATH_CHARS}]{1,${AWS_ROLE_PATH_MAX_LENGTH - 2}}/)?[${AWS_NAME_CHARS}]{1,64}`;
// AwsCredentialSource values in cna/core/auth.py.
export const AWS_CREDENTIAL_MODES = ["ACCESS_KEY", "APPLIANCE_IDENTITY", "AMBIENT"] as const;
const ROLE_FIELD = "{role}";
const MODE_FIELD = "{mode}";

// AwsAssumeRoleError by category: its messages and its one remediation.
export const AWS_REFUSALS: Readonly<Record<string, { messages: readonly string[]; remediation: string }>> = {
  own_account_refused: {
    messages: ["{role} is in this appliance's own AWS account; refusing to assume it."],
    remediation:
      "Use the scanner role in the client's account. The appliance's hosting account is not assessed in appliance-identity mode; use an access-key credential for it.",
  },
  trust_probe_failed: {
    messages: ["Could not verify that {role} requires the external ID; refusing to use it."],
    remediation: "Retry; if it persists, check STS availability from the appliance.",
  },
  external_id_not_enforced: {
    messages: [
      "{role} trusts this appliance without an sts:ExternalId condition; refusing to use it.",
      "{role} accepts an external ID other than this credential's (a wildcard sts:ExternalId condition); refusing to use it.",
    ],
    remediation:
      "Use StringEquals on sts:ExternalId with exactly the one external ID shown on the credential form: no StringLike, no wildcard, no list of values. The appliance's check is a heuristic; it cannot detect every partial wildcard (such as cna-*-0*) or a multi-value list, so set the condition exactly.",
  },
  assume_role_denied: {
    messages: ["AssumeRole failed for {role}: access denied."],
    remediation: "Check the role's trust policy names this identity and, when set, the external ID.",
  },
  list_accounts_denied: {
    messages: ["{role} may not call organizations:ListAccounts."],
    remediation:
      "Grant organizations:ListAccounts to the scanner role in the management account (appliance-identity mode).",
  },
};

// CredentialSourceError as /discovery/start words it: "<message> <remediation>".
export const AWS_CREDENTIAL_REFUSALS: readonly string[] = [
  "AWS account IDs are exactly 12 digits. Check the account list returned by AWS Organizations.",
  "Role ARN must look like arn:aws:iam::<12-digit account>:role/<path/><name>, in partition aws / aws-us-gov / aws-cn, with no wildcards. Copy the role ARN from the IAM console.",
  "A trust probe needs the external ID this appliance generated. Recreate the credential on the form and use the generated external ID in the trust policy.",
  "ACCESS_KEY mode needs both an access key ID and a secret access key. Re-enter the key pair on the credential form.",
  "{mode} mode must not be given an access key; refusing to choose between the key and the ambient identity. Save the credential in ACCESS_KEY mode, or remove the key.",
  "APPLIANCE_IDENTITY mode needs CNA_APPLIANCE_CLOUD=aws; this appliance has no AWS identity of its own. Use ACCESS_KEY mode on an Azure-hosted appliance.",
  "APPLIANCE_IDENTITY mode requires an external ID (confused-deputy protection). Generate the external ID on the credential form and add it to the sts:ExternalId condition of the scanner role's trust policy.",
  "APPLIANCE_IDENTITY mode accepts only the external ID this appliance generated; a user-chosen value is refused. Recreate the credential on the form and use the generated external ID in the trust policy.",
  "External ID must be 2-1224 characters of letters, digits and _+=,.@:/-. Use the value from the sts:ExternalId condition of the trust policy.",
];
// _refuse_aws_credential_source in apps/cna-api/main.py, for a non-API mode.
export const AWS_CREDENTIAL_MODE_REFUSED = "AWS credential mode {mode} is not accepted by the API.";
// STORED_AWS_CREDENTIAL_REFUSED_PREFIX in apps/cna-api/main.py.
export const STORED_AWS_CREDENTIAL_REFUSED_PREFIX = "Re-save this AWS credential on Cloud Credentials:";

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

// _aws_refusal_message: "AWS discovery refused (<category>): <message>" and,
// when the error has one, " Fix: <remediation>" — that category's own.
const AWS_REFUSAL = new RegExp(
  `^(?:${Object.entries(AWS_REFUSALS)
    .map(
      ([category, { messages, remediation }]) =>
        `${escapeRegExp(`AWS discovery refused (${category}): `)}` +
        `(?:${messages.map((m) => escapeRegExp(m).split(escapeRegExp(ROLE_FIELD)).join(AWS_ROLE_ARN_PATTERN)).join("|")})` +
        `(?:${escapeRegExp(` Fix: ${remediation}`)})?`,
    )
    .join("|")})$`,
);

export function isAwsRefusalMessage(message: string): boolean {
  return AWS_REFUSAL.test(message);
}

// Every /discovery/start credential refusal the web can store, each mode filled in.
const CREDENTIAL_REFUSED_MESSAGES: readonly string[] = [...AWS_CREDENTIAL_REFUSALS, AWS_CREDENTIAL_MODE_REFUSED]
  .flatMap((body) => (body.includes(MODE_FIELD) ? AWS_CREDENTIAL_MODES.map((mode) => body.split(MODE_FIELD).join(mode)) : [body]))
  .map((body) => `${STORED_AWS_CREDENTIAL_REFUSED_PREFIX} ${body}`);

// True for a stored credential refusal: one whole message, or the same message
// as the web stored it when it exceeded the free-text bound (its first MAX_LEN
// characters and "…", from summarizeErrorText). A prefix of fixed text is fixed.
export function isAwsCredentialRefusedMessage(message: string): boolean {
  return CREDENTIAL_REFUSED_MESSAGES.some(
    (full) => message === full || (full.length > MAX_LEN && message === `${full.slice(0, MAX_LEN)}…`),
  );
}
