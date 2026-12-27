import {
  BedrockRuntimeClient,
  ConverseCommand,
  type Message as BedrockMessage,
} from "@aws-sdk/client-bedrock-runtime";
import { DefaultAzureCredential, getBearerTokenProvider } from "@azure/identity";
import type Anthropic from "@anthropic-ai/sdk";
import { AzureOpenAI } from "openai";

import { prisma } from "@/lib/prisma";

import {
  type ByoCredentialPresence,
  type ByoDataEgressAck,
  emptyByoPresence,
  getByoCredentialPresence,
  type ByoAckBinding,
  decryptByoApiKey,
  getAcknowledgedByoKeyBlob,
  getByoAdminState,
  PROVIDER_LABELS,
} from "./ai-byo-credentials";
import { BYO_COMPLETION_BUDGET, createAnthropicClient, createOpenAiClient } from "./ai-provider-clients";
import {
  type AiEngineId,
  type AiMode,
  AiEngineConfigurationError,
  AiEngineUnavailableError,
  type ApplianceCloud,
  allowedEngines,
  BYO_ENGINES,
  type ByoProvider,
  byoToggleEnabled,
  clean,
  configuredByoAiProviders,
  normalizeAiEngine,
  normalizeAiMode,
  normalizeApplianceCloud,
  resolveEngine,
  SAAS_ENGINE_BY_CLOUD,
  VALID_ENGINES,
} from "./ai-engine-rules";

export {
  AiEngineConfigurationError,
  AiEngineUnavailableError,
  normalizeAiEngine,
  VALID_ENGINES,
};
export type { AiEngineId, AiMode, ApplianceCloud, ByoCredentialPresence };

export const AI_ENGINE_SETTING_KEY = "ai.activeEngine";

export type AiChatMessage = {
  role: "system" | "user" | "assistant";
  content: string;
};

export type AiCompletionOptions = {
  messages: AiChatMessage[];
  maxCompletionTokens: number;
  responseFormat?: "json_object";
};

export type AiEngineStatus = {
  id: AiEngineId;
  label: string;
  description: string;
  configured: boolean;
  active: boolean;
  details: Array<{ label: string; value: string }>;
  missing: string[];
};

export type McpServerStatus = {
  id: string;
  label: string;
  endpoint: string;
  transport: string;
  configured: boolean;
};

const DEFAULT_AZURE_DEPLOYMENT = "gpt-chat-latest";
const DEFAULT_AZURE_API_VERSION = "2024-12-01-preview";
// Model ids are overridable (AppSetting ai.byo.<provider>.model, then env) so a
// deployment never edits code to move models. Keep in sync with chat_agent.py.
const DEFAULT_ANTHROPIC_MODEL = "claude-opus-5";
const DEFAULT_OPENAI_MODEL = "gpt-5.4";

const JSON_ONLY_INSTRUCTION = "Respond with a single valid JSON object and nothing else.";
const BYO_KEY_CONFIGURED_LABEL = "Configured";
const BYO_KEY_NOT_CONFIGURED_LABEL = "Not configured";

function hostOnly(value: string): string {
  if (!value) return "Not configured";
  try {
    return new URL(value).host;
  } catch {
    return value;
  }
}

// ---------------------------------------------------------------------------
// Mode / cloud (env contract set by Terraform from the deploy `ai_mode` input)
// ---------------------------------------------------------------------------

export function getAiMode(): AiMode {
  return normalizeAiMode(process.env.CNA_AI_MODE);
}

export function getApplianceCloud(): ApplianceCloud {
  return normalizeApplianceCloud(process.env.CNA_APPLIANCE_CLOUD);
}

export function getConfiguredDefaultAiEngine(): AiEngineId {
  const mode = getAiMode();
  const byoProviders = mode === "byo-api" ? configuredByoAiProviders() : [];
  const allowed = allowedEngines(mode, getApplianceCloud(), byoProviders);
  const rawDefault = clean(process.env.CNA_AI_ENGINE_DEFAULT);
  const fromEnv = normalizeAiEngine(rawDefault);
  if (mode === "byo-api" && rawDefault && (!fromEnv || !allowed.includes(fromEnv))) {
    throw new AiEngineConfigurationError(
      "CNA_AI_ENGINE_DEFAULT must name a provider enabled by CNA_BYO_AI_PROVIDERS.",
    );
  }
  return fromEnv && allowed.includes(fromEnv) ? fromEnv : allowed[0];
}

// ---------------------------------------------------------------------------
// Status
// ---------------------------------------------------------------------------

function bedrockModelId(): string {
  return clean(process.env.CNA_BEDROCK_INFERENCE_PROFILE_ARN) || clean(process.env.CNA_BEDROCK_MODEL_ID);
}

function byoModel(provider: "anthropic" | "openai", byo: ByoCredentialPresence): string {
  const fallback = provider === "anthropic" ? DEFAULT_ANTHROPIC_MODEL : DEFAULT_OPENAI_MODEL;
  const envName = provider === "anthropic" ? "CNA_ANTHROPIC_MODEL" : "CNA_OPENAI_MODEL";
  return byo[provider].model || clean(process.env[envName]) || fallback;
}

/** Engines usable right now — SaaS engines from env, BYO engines from stored keys. */
export function getConfiguredEngines(byo: ByoCredentialPresence): Set<AiEngineId> {
  const configured = new Set<AiEngineId>();
  if (clean(process.env.AZURE_OPENAI_ENDPOINT)) configured.add("azure-openai");
  if (bedrockModelId()) configured.add("bedrock");
  for (const provider of BYO_ENGINES) {
    if (byo[provider].configured) configured.add(provider);
  }
  return configured;
}

export function getMcpServerStatuses(): McpServerStatus[] {
  const azureEndpoint = clean(process.env.CNA_AZURE_MCP_ENDPOINT ?? process.env.AZURE_MCP_SERVER_URL);
  const awsEndpoint = clean(process.env.CNA_AWS_MCP_ENDPOINT ?? process.env.AWS_MCP_SERVER_URL);
  const drawioEndpoint = clean(process.env.CNA_DRAWIO_MCP_URL);

  return [
    {
      id: "azure-mcp",
      label: "Azure MCP",
      endpoint: azureEndpoint || "Not configured",
      transport: clean(process.env.CNA_AZURE_MCP_TRANSPORT) || "streamable-http",
      configured: Boolean(azureEndpoint),
    },
    {
      id: "aws-mcp",
      label: "AWS MCP",
      endpoint: awsEndpoint || "Not configured",
      transport: clean(process.env.CNA_AWS_MCP_TRANSPORT) || "streamable-http",
      configured: Boolean(awsEndpoint),
    },
    {
      id: "drawio-mcp",
      label: "draw.io MCP",
      endpoint: drawioEndpoint || "Not configured",
      transport: "http",
      configured: Boolean(drawioEndpoint),
    },
  ];
}

/**
 * API-key detail for a BYO status card. Non-admin callers get presence with the
 * hint redacted (CORE #179, F-09), so a configured key must still read as
 * configured rather than `Not configured`.
 */
export function byoKeyLabel(key: { configured: boolean; hint: string | null }): string {
  if (key.hint) return `••••${key.hint}`;
  return key.configured ? BYO_KEY_CONFIGURED_LABEL : BYO_KEY_NOT_CONFIGURED_LABEL;
}

/**
 * Status cards for the engines the current mode allows. `byo` is pre-fetched
 * (see getByoCredentialPresence) so this stays synchronous and testable.
 */
export function getAiEngineStatuses(
  activeEngine: AiEngineId | null,
  byo: ByoCredentialPresence,
): AiEngineStatus[] {
  const configured = getConfiguredEngines(byo);
  const statuses: Record<AiEngineId, () => AiEngineStatus> = {
    "azure-openai": () => {
      const endpoint = clean(process.env.AZURE_OPENAI_ENDPOINT);
      const deployment = clean(process.env.AZURE_OPENAI_DEPLOYMENT) || DEFAULT_AZURE_DEPLOYMENT;
      return {
        id: "azure-openai",
        label: "Azure OpenAI",
        description:
          "SaaS engine on the Azure appliance. Terraform provisions the deployment, private networking, RBAC, and env vars; the app authenticates with its managed identity.",
        configured: configured.has("azure-openai"),
        active: activeEngine === "azure-openai",
        details: [
          { label: "Endpoint", value: hostOnly(endpoint) },
          { label: "Deployment", value: deployment },
          { label: "API version", value: clean(process.env.AZURE_OPENAI_API_VERSION) || DEFAULT_AZURE_API_VERSION },
          { label: "Authentication", value: "Managed identity" },
        ],
        missing: endpoint ? [] : ["AZURE_OPENAI_ENDPOINT"],
      };
    },
    bedrock: () => {
      const profile = clean(process.env.CNA_BEDROCK_INFERENCE_PROFILE_ARN);
      const model = clean(process.env.CNA_BEDROCK_MODEL_ID);
      return {
        id: "bedrock",
        label: "Amazon Bedrock",
        description:
          "SaaS engine on the AWS appliance. Terraform grants the task role bedrock:InvokeModel and provisions the inference profile; the app authenticates with the task role.",
        configured: configured.has("bedrock"),
        active: activeEngine === "bedrock",
        details: [
          { label: "Model", value: model || "Not configured" },
          { label: "Inference profile", value: profile || "None" },
          { label: "Region", value: clean(process.env.AWS_REGION ?? process.env.AWS_DEFAULT_REGION) || "SDK default" },
          { label: "Authentication", value: "Task role" },
        ],
        missing: bedrockModelId() ? [] : ["CNA_BEDROCK_MODEL_ID"],
      };
    },
    anthropic: () => ({
      id: "anthropic",
      label: PROVIDER_LABELS.anthropic,
      description: "Bring-your-own Anthropic API key, entered here by an admin and stored encrypted.",
      configured: configured.has("anthropic"),
      active: activeEngine === "anthropic",
      details: [
        { label: "API key", value: byoKeyLabel(byo.anthropic) },
        { label: "Model", value: byoModel("anthropic", byo) },
        { label: "Authentication", value: "API key (admin-entered)" },
      ],
      missing: byo.anthropic.configured ? [] : ["Anthropic API key"],
    }),
    openai: () => ({
      id: "openai",
      label: PROVIDER_LABELS.openai,
      description: "Bring-your-own OpenAI API key, entered here by an admin and stored encrypted.",
      configured: configured.has("openai"),
      active: activeEngine === "openai",
      details: [
        { label: "API key", value: byoKeyLabel(byo.openai) },
        { label: "Model", value: byoModel("openai", byo) },
        { label: "Authentication", value: "API key (admin-entered)" },
      ],
      missing: byo.openai.configured ? [] : ["OpenAI API key"],
    }),
  };

  const mode = getAiMode();
  const byoProviders = mode === "byo-api" ? configuredByoAiProviders() : [];
  return allowedEngines(mode, getApplianceCloud(), byoProviders).map((id) => statuses[id]());
}

// ---------------------------------------------------------------------------
// Resolution
// ---------------------------------------------------------------------------

async function readStoredEngine(): Promise<string | null> {
  const setting = await prisma.appSetting.findUnique({
    where: { key: AI_ENGINE_SETTING_KEY },
    select: { value: true },
  });
  return setting?.value ?? null;
}

async function readByoPresence(): Promise<ByoCredentialPresence> {
  return getAiMode() === "byo-api" ? getByoCredentialPresence() : emptyByoPresence();
}

/** Active engine, or null when the mode allows nothing configured yet (byo-api with no key). */
export async function resolveActiveAiEngine(): Promise<AiEngineId | null> {
  const [stored, byo] = await Promise.all([readStoredEngine(), readByoPresence()]);
  try {
    return resolveEngine({
      mode: getAiMode(),
      cloud: getApplianceCloud(),
      byoProviders: getAiMode() === "byo-api" ? configuredByoAiProviders() : [],
      stored,
      envDefault: process.env.CNA_AI_ENGINE_DEFAULT,
      configured: getConfiguredEngines(byo),
    });
  } catch (error) {
    if (error instanceof AiEngineUnavailableError) return null;
    throw error;
  }
}

export async function getActiveAiEngine(): Promise<AiEngineId> {
  const engine = await resolveActiveAiEngine();
  if (!engine) {
    throw new AiEngineUnavailableError(
      "No enabled bring-your-own AI API key is configured. Add a key for a provider enabled by CNA_BYO_AI_PROVIDERS on the admin AI Engine page.",
    );
  }
  return engine;
}

export async function setActiveAiEngine(engine: AiEngineId, updatedBy?: string): Promise<void> {
  if (!VALID_ENGINES.has(engine)) {
    throw new Error(`Unsupported AI engine: ${engine}`);
  }
  getConfiguredDefaultAiEngine();
  const mode = getAiMode();
  const byoProviders = mode === "byo-api" ? configuredByoAiProviders() : [];
  const allowed = allowedEngines(mode, getApplianceCloud(), byoProviders);
  if (!allowed.includes(engine)) {
    throw new Error(`${engine} is not available in ${getAiMode()} mode on this appliance.`);
  }

  const byo = await readByoPresence();
  const status = getAiEngineStatuses(engine, byo).find((item) => item.id === engine);
  if (!status?.configured) {
    throw new Error(`${status?.label ?? engine} is not fully configured.`);
  }

  await prisma.appSetting.upsert({
    where: { key: AI_ENGINE_SETTING_KEY },
    create: {
      key: AI_ENGINE_SETTING_KEY,
      value: engine,
      updatedBy,
    },
    update: {
      value: engine,
      updatedBy,
    },
  });
}

/**
 * Strips the last-four key hints (CORE #179, F-09). Only admins manage keys,
 * so only admins see the hint; everyone else sees configured/not configured.
 */
export function redactByoHints(presence: ByoCredentialPresence): ByoCredentialPresence {
  return {
    anthropic: { ...presence.anthropic, hint: null },
    openai: { ...presence.openai, hint: null },
  };
}

export async function getAiEngineDashboardState(
  options: { includeKeyHints?: boolean } = {},
): Promise<{
  mode: AiMode;
  cloud: ApplianceCloud;
  saasEngine: AiEngineId;
  activeEngine: AiEngineId | null;
  defaultEngine: AiEngineId;
  engines: AiEngineStatus[];
  byo: ByoCredentialPresence;
  byoDataEgressAck: ByoDataEgressAck | null;
  /** Admin only: the configuration the ack form binds to (CORE #179). */
  byoAckBinding: ByoAckBinding | null;
  byoToggleEnabled: boolean;
  mcpServers: McpServerStatus[];
}> {
  const isByo = getAiMode() === "byo-api";
  const includeKeyHints = options.includeKeyHints === true;
  // BYO: presence, hints, ack and ack binding come from one read, so the hint
  // an admin reviews and the credentialVersion the form submits agree.
  const [activeEngine, byoState] = await Promise.all([
    resolveActiveAiEngine(),
    isByo ? getByoAdminState() : Promise.resolve(null),
  ]);
  const presence = byoState?.presence ?? emptyByoPresence();
  const byoDataEgressAck = byoState?.ack ?? null;
  const byoAckBinding = includeKeyHints ? (byoState?.binding ?? null) : null;
  // Key hints are opt-in (CORE #179, L-4): only an admin caller asks for them.
  const byo = includeKeyHints ? presence : redactByoHints(presence);
  const cloud = getApplianceCloud();
  return {
    mode: getAiMode(),
    cloud,
    saasEngine: SAAS_ENGINE_BY_CLOUD[cloud],
    activeEngine,
    defaultEngine: getConfiguredDefaultAiEngine(),
    engines: getAiEngineStatuses(activeEngine, byo),
    byo,
    byoDataEgressAck,
    byoAckBinding,
    byoToggleEnabled: byoToggleEnabled(getConfiguredEngines(byo)),
    mcpServers: getMcpServerStatuses(),
  };
}

// ---------------------------------------------------------------------------
// Transports
// ---------------------------------------------------------------------------

function getAzureClient(): AzureOpenAI {
  const endpoint = clean(process.env.AZURE_OPENAI_ENDPOINT);
  if (!endpoint) throw new Error("AZURE_OPENAI_ENDPOINT is not set");

  const credential = new DefaultAzureCredential();
  const azureADTokenProvider = getBearerTokenProvider(
    credential,
    "https://cognitiveservices.azure.com/.default",
  );

  return new AzureOpenAI({
    endpoint,
    azureADTokenProvider,
    apiVersion: clean(process.env.AZURE_OPENAI_API_VERSION) || DEFAULT_AZURE_API_VERSION,
    deployment: clean(process.env.AZURE_OPENAI_DEPLOYMENT) || DEFAULT_AZURE_DEPLOYMENT,
  });
}

/**
 * The provider declined to answer: a safety refusal or a content filter.
 * Thrown, never returned as "", so a refused completion is a failure: an
 * empty answer would parse as "no findings" and let a replace-style run
 * delete the existing AI findings (PR #305 review). Not an engine refusal:
 * the configuration is fine, this one request was declined. The message
 * names the provider and the stop reason only, never prompt or output text.
 */
export class AiProviderRefusalError extends Error {
  constructor(provider: string, reason: string) {
    super(`${provider} declined to complete the request (${reason}).`);
  }
}

/**
 * The provider returned no text: a missing choice, null content, or only
 * whitespace (PR #305 review). Handled exactly like a refusal, which it
 * extends: "" would parse as "no findings" and let a replace-style run delete
 * the existing AI findings. The message names the provider and a fixed reason
 * only.
 */
export class AiEmptyCompletionError extends AiProviderRefusalError {
  constructor(provider: string) {
    super(provider, "empty completion");
    this.message = `${provider} returned an empty completion.`;
  }
}

/**
 * The completion was not the JSON shape the caller asked for (PR #305 review):
 * invalid JSON, not an object, or no `findings` array. Handled exactly like a
 * refusal, which it extends: `{}` would otherwise parse as "no findings" and
 * let a replace-style run delete the existing AI findings. The message is
 * fixed and never quotes the response.
 */
export class AiMalformedCompletionError extends AiProviderRefusalError {
  constructor() {
    super("The AI provider", "malformed response");
    this.message = "The AI response did not match the expected findings format.";
  }
}

/** Provider name used in completion errors; never configuration detail. */
const COMPLETION_PROVIDER_LABEL: Record<AiEngineId, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  bedrock: "Amazon Bedrock",
  "azure-openai": "Azure OpenAI",
};

type OpenAiStyleChoice = {
  finish_reason?: string | null;
  message?: { content?: string | null; refusal?: string | null } | null;
};

/** Text of an OpenAI-style chat completion; throws on a refusal or content filter. */
function openAiStyleText(provider: string, choice: OpenAiStyleChoice | undefined): string {
  if (choice?.message?.refusal) throw new AiProviderRefusalError(provider, "refusal");
  if (choice?.finish_reason === "content_filter") throw new AiProviderRefusalError(provider, "content_filter");
  return choice?.message?.content ?? "";
}

/** Bedrock Converse stop reasons that mean the answer was withheld. */
const BEDROCK_REFUSAL_STOP_REASONS: ReadonlySet<string> = new Set(["content_filtered", "guardrail_intervened"]);

async function completeWithAzure(options: AiCompletionOptions): Promise<string> {
  const client = getAzureClient();
  const deployment = clean(process.env.AZURE_OPENAI_DEPLOYMENT) || DEFAULT_AZURE_DEPLOYMENT;

  const response = await client.chat.completions.create({
    model: deployment,
    messages: options.messages,
    response_format: options.responseFormat ? { type: options.responseFormat } : undefined,
    max_completion_tokens: options.maxCompletionTokens,
  });

  return openAiStyleText("Azure OpenAI", response.choices[0]);
}

async function completeWithOpenAi(
  options: AiCompletionOptions,
  byo: ByoCredentialPresence,
  apiKey: string,
): Promise<string> {
  const client = createOpenAiClient(apiKey, BYO_COMPLETION_BUDGET);
  const response = await client.chat.completions.create({
    model: byoModel("openai", byo),
    messages: options.messages,
    response_format: options.responseFormat ? { type: options.responseFormat } : undefined,
    max_completion_tokens: options.maxCompletionTokens,
  });

  return openAiStyleText("OpenAI", response.choices[0]);
}

/** Split the OpenAI-style message list into a system prompt + alternating turns. */
function splitSystem(options: AiCompletionOptions): { system: string; turns: Array<{ role: "user" | "assistant"; content: string }> } {
  const systemParts = options.messages.filter((m) => m.role === "system").map((m) => m.content);
  if (options.responseFormat === "json_object") systemParts.push(JSON_ONLY_INSTRUCTION);
  const turns = options.messages
    .filter((m): m is AiChatMessage & { role: "user" | "assistant" } => m.role !== "system")
    .map((m) => ({ role: m.role, content: m.content }));
  if (turns.length === 0) turns.push({ role: "user", content: "" });
  return { system: systemParts.join("\n\n"), turns };
}

async function completeWithAnthropic(
  options: AiCompletionOptions,
  byo: ByoCredentialPresence,
  apiKey: string,
): Promise<string> {
  const { system, turns } = splitSystem(options);
  const client = createAnthropicClient(apiKey, BYO_COMPLETION_BUDGET);
  const response = await client.messages.create({
    model: byoModel("anthropic", byo),
    max_tokens: options.maxCompletionTokens,
    system: system || undefined,
    messages: turns,
  });

  if (response.stop_reason === "refusal") throw new AiProviderRefusalError("Anthropic", "refusal");
  return response.content
    .filter((block): block is Anthropic.TextBlock => block.type === "text")
    .map((block) => block.text)
    .join("");
}

async function completeWithBedrock(options: AiCompletionOptions): Promise<string> {
  const modelId = bedrockModelId();
  if (!modelId) throw new AiEngineUnavailableError("CNA_BEDROCK_MODEL_ID is not set");

  const { system, turns } = splitSystem(options);
  const client = new BedrockRuntimeClient({});
  const response = await client.send(
    new ConverseCommand({
      modelId,
      system: system ? [{ text: system }] : undefined,
      messages: turns.map((turn): BedrockMessage => ({ role: turn.role, content: [{ text: turn.content }] })),
      inferenceConfig: { maxTokens: options.maxCompletionTokens },
    }),
  );

  if (response.stopReason && BEDROCK_REFUSAL_STOP_REASONS.has(response.stopReason)) {
    throw new AiProviderRefusalError("Amazon Bedrock", response.stopReason);
  }
  return (response.output?.message?.content ?? []).map((block) => block.text ?? "").join("");
}

/**
 * What a BYO completion carries off the appliance (CORE #179, F-01): the list
 * the AI Engine page shows above the acknowledgement. The customer
 * organisation and engagement names are in the deliverable and report
 * prompts (lib/openai.ts), so they are listed (PR #305 review).
 */
export const BYO_EGRESS_DATA = [
  "Customer organisation name and engagement name",
  "Cloud tenant, subscription, and account identifiers",
  "VNet/VPC and subnet address ranges, and public IP addresses",
  "NSG, firewall, and security-group rules, and route tables",
  "Assessment findings, topology summaries, and statistics",
  "Excerpts of uploaded documents (up to 8,000 characters each)",
  "Copilot chat questions and answers",
] as const;

/**
 * Refuses a BYO completion until an admin has recorded the data-egress
 * acknowledgement (CORE #179, F-01). Only called for BYO engines, so saas
 * engines never read the setting.
 */
export const BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE =
  "Bring-your-own AI is blocked until an admin acknowledges on the AI Engine page that assessment data (customer organisation and engagement names, tenant and subscription ids, network ranges, public IPs, firewall rules, findings, and document excerpts) will be sent to the selected third-party provider. Saving or clearing a key, or changing the enabled providers, requires a new acknowledgement.";

const BYO_KEY_MISSING_MESSAGE: Record<ByoProvider, string> = {
  anthropic: "Anthropic API key is not configured.",
  openai: "OpenAI API key is not configured.",
};

/**
 * A stored key that no longer decrypts (corrupt row, rotated encryption key)
 * is an engine configuration failure, not a transient provider error: it must
 * fail the run rather than be retried into placeholder sections. The message
 * names the provider only — never the blob or the decrypt error text. It sends
 * the admin to the dedicated BYO keyring and cutover check first. Resaving a
 * provider key does not repair a misconfigured keyring or a missing migration.
 */
const BYO_KEY_UNREADABLE_REMEDY =
  "An admin should first check that CNA_BYO_KEY_ENCRYPTION_KEY and any needed CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS match on the web and api containers, then verify the BYO cutover or rotation with --verify. Only if the configuration is correct and this key is confirmed unrecoverable should an admin save the key again on the AI Engine page.";

export const BYO_KEY_UNREADABLE_MESSAGE: Record<ByoProvider, string> = {
  anthropic: `Stored Anthropic API key cannot be decrypted. ${BYO_KEY_UNREADABLE_REMEDY}`,
  openai: `Stored OpenAI API key cannot be decrypted. ${BYO_KEY_UNREADABLE_REMEDY}`,
};

const AZURE_NOT_CONFIGURED_MESSAGE =
  "Azure OpenAI is not configured. Set AZURE_OPENAI_ENDPOINT (and AZURE_OPENAI_DEPLOYMENT) before running analysis.";

type ReadyEngine = {
  engine: AiEngineId;
  byo: ByoCredentialPresence;
  /** BYO only: the encrypted key read in the same query as the ack it is bound to. */
  encryptedKey: string | null;
};

async function resolveReadyEngine(): Promise<ReadyEngine> {
  const engine = await getActiveAiEngine();
  const byo = await readByoPresence();
  let encryptedKey: string | null = null;
  switch (engine) {
    case "anthropic":
    case "openai": {
      // Ack and key come from one snapshot (CORE #179): a key saved after the
      // ack was read can never be the one sent to the provider.
      const credential = await getAcknowledgedByoKeyBlob(engine);
      if (!credential.ack) throw new AiEngineUnavailableError(BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE);
      if (!credential.encryptedKey) throw new AiEngineUnavailableError(BYO_KEY_MISSING_MESSAGE[engine]);
      encryptedKey = credential.encryptedKey;
      break;
    }
    case "bedrock":
      if (!bedrockModelId()) throw new AiEngineUnavailableError("CNA_BEDROCK_MODEL_ID is not set");
      break;
    default:
      if (!clean(process.env.AZURE_OPENAI_ENDPOINT)) {
        throw new AiEngineUnavailableError(AZURE_NOT_CONFIGURED_MESSAGE);
      }
  }
  return { engine, byo, encryptedKey };
}

/**
 * Preflight for callers that must not change state when no completion can run
 * (CORE #179, M-1): resolves the active engine and, for BYO engines, requires
 * the data-egress acknowledgement and a stored key. Throws
 * AiEngineUnavailableError otherwise. Never decrypts or returns a key.
 */
export async function assertAiEngineReady(): Promise<AiEngineId> {
  return (await resolveReadyEngine()).engine;
}

function byoApiKey(engine: ByoProvider, encryptedKey: string | null): string {
  if (!encryptedKey) throw new AiEngineUnavailableError(BYO_KEY_MISSING_MESSAGE[engine]);
  try {
    return decryptByoApiKey(encryptedKey);
  } catch {
    throw new AiEngineUnavailableError(BYO_KEY_UNREADABLE_MESSAGE[engine]);
  }
}

export async function generateAiCompletion(options: AiCompletionOptions): Promise<string> {
  const { engine, byo, encryptedKey } = await resolveReadyEngine();

  let text: string;
  switch (engine) {
    case "anthropic":
      text = await completeWithAnthropic(options, byo, byoApiKey(engine, encryptedKey));
      break;
    case "openai":
      text = await completeWithOpenAi(options, byo, byoApiKey(engine, encryptedKey));
      break;
    case "bedrock":
      text = await completeWithBedrock(options);
      break;
    default:
      text = await completeWithAzure(options);
  }
  // Central for every provider: a blank answer is a failure, never "".
  if (!text.trim()) throw new AiEmptyCompletionError(COMPLETION_PROVIDER_LABEL[engine]);
  return text;
}
