import {
  BlobSASPermissions,
  BlobServiceClient,
  generateBlobSASQueryParameters,
} from "@azure/storage-blob";
import { DefaultAzureCredential } from "@azure/identity";
import {
  DeleteObjectCommand,
  DeleteObjectsCommand,
  GetObjectCommand,
  ListObjectsV2Command,
  PutObjectCommand,
  S3Client,
} from "@aws-sdk/client-s3";
import { getSignedUrl } from "@aws-sdk/s3-request-presigner";
import { getStorageConfig } from "./storage";

const DEFAULT_DOWNLOAD_TTL_HOURS = 1;
const MAX_DOWNLOAD_TTL_SECONDS = 3600;
/**
 * Lifetime of an object credential minted for an appliance-mediated portal
 * request (board CORE #260). Minutes, not hours: the 30-day thing is the
 * token, and the whole point of the indirection is that what reaches cloud
 * storage is short-lived. Long enough for a browser to follow the redirect and
 * finish a download on a poor connection; short enough that a URL captured
 * from a proxy log is worthless by the time anyone reads it.
 */
export const PORTAL_OBJECT_TTL_SECONDS = 300;
/** Hard ceiling for the same, so a future caller cannot widen it quietly. */
export const MAX_PORTAL_OBJECT_TTL_SECONDS = 900;
/** `portal-<engagement id>` — the scope `deleteContainer` tears down. */
const PORTAL_SCOPE_PREFIX = "portal-";

/**
 * The storage scope one engagement's portal lives in: an Azure container name
 * on Azure, an S3 key prefix on AWS. The api tier computes the same string
 * (`portal_scope` in `cna/delivery_portal/portal_publisher.py`) and records it
 * on the access-token row; `lib/portal-access.ts` reconciles the two before
 * minting anything, so this is the one place the rule is written on this side.
 */
export function portalScope(engagementId: string): string {
  validateEngagement(engagementId);
  return `${PORTAL_SCOPE_PREFIX}${engagementId}`;
}
/**
 * One object name inside a portal scope. A single path segment: no separator,
 * no dot segment, no percent escape, no control character, bounded. The
 * redirect endpoint rebuilds a container+blob or a bucket key from scope and
 * name, so a name carrying a separator would address another engagement's
 * objects.
 */
const PORTAL_OBJECT_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const S3_DELETE_BATCH_SIZE = 1000;
const MARKDOWN_CONTENT_TYPE = "text/markdown; charset=utf-8";
type StorageConfig = ReturnType<typeof getStorageConfig>;

function azureClient(config: StorageConfig): BlobServiceClient {
  if (config.cloud !== "azure") throw new Error("Expected Azure storage configuration");
  return new BlobServiceClient(
    `https://${config.account}.blob.core.windows.net`,
    new DefaultAzureCredential(),
  );
}

function validateEngagement(engagementId: string): void {
  if (!/^[a-zA-Z0-9_-]{1,128}$/.test(engagementId)) {
    throw new Error("Invalid storage engagement ID");
  }
}

function validatePath(path: string): void {
  // Accept canonical relative keys only. Never normalize a URL, percent escape,
  // backslash or dot segment into an apparently authorized engagement prefix.
  if (
    !path || /[\\%?#:\u0000-\u001f\u007f]/.test(path) ||
    path.split("/").some((part) => !part || part === "." || part === "..")
  ) {
    throw new Error("Invalid storage path");
  }
}

function scopedPath(blobPath: string, engagementId: string, config: StorageConfig) {
  validateEngagement(engagementId);
  validatePath(blobPath);
  const [container, owner, ...file] = blobPath.split("/");
  if (
    (container !== config.engagements && container !== "deliverables") ||
    owner !== engagementId || file.length === 0
  ) {
    throw new Error("Storage path does not belong to the expected engagement");
  }
  return { container, blobName: [owner, ...file].join("/") };
}

async function upload(
  config: StorageConfig,
  container: string,
  engagementId: string,
  fileName: string,
  buffer: Buffer,
  contentType: string,
): Promise<string> {
  validateEngagement(engagementId);
  validatePath(fileName);
  const blobName = `${engagementId}/${fileName}`;
  const key = `${container}/${blobName}`;
  if (Buffer.byteLength(key, "utf8") > 1024) throw new Error("Storage path is too long");
  if (config.cloud === "aws") {
    // No static credentials or custom endpoint: use the SDK workload chain.
    const client = new S3Client({});
    try {
      await client.send(new PutObjectCommand({
        Bucket: config.bucket, Key: key, Body: buffer, ContentType: contentType,
      }));
    } finally {
      client.destroy();
    }
  } else {
    await azureClient(config).getContainerClient(container).getBlockBlobClient(blobName)
      .upload(buffer, buffer.length, { blobHTTPHeaders: { blobContentType: contentType } });
  }
  return key;
}

/** Persist the same relative container/engagement/file path on either cloud. */
export async function uploadEngagementFile(
  engagementId: string,
  fileName: string,
  buffer: Buffer,
  contentType: string,
): Promise<string> {
  const config = getStorageConfig();
  return upload(config, config.engagements, engagementId, fileName, buffer, contentType);
}

export async function uploadDeliverable(
  engagementId: string,
  fileName: string,
  content: string,
): Promise<string> {
  return upload(getStorageConfig(), "deliverables", engagementId, fileName,
    Buffer.from(content, "utf-8"), MARKDOWN_CONTENT_TYPE);
}

function isAzureNotFound(error: unknown): boolean {
  return typeof error === "object" && error !== null &&
    "statusCode" in error && error.statusCode === 404;
}

/** Caller must authorize engagementId first. Missing objects are success. */
export async function deleteBlob(blobPath: string, engagementId: string): Promise<void> {
  const config = getStorageConfig();
  const { container, blobName } = scopedPath(blobPath, engagementId, config);
  if (config.cloud === "aws") {
    const client = new S3Client({});
    try {
      await client.send(new DeleteObjectCommand({ Bucket: config.bucket, Key: blobPath }));
    } finally {
      client.destroy();
    }
    return;
  }
  try {
    await azureClient(config).getContainerClient(container).getBlockBlobClient(blobName).delete();
  } catch (error: unknown) {
    if (!isAzureNotFound(error)) throw error;
  }
}

/**
 * Delete only the authorized engagement's portal: an Azure container, or a
 * slash-delimited S3 prefix inside the configured bucket. Never delete a bucket.
 * Unversioned/current objects only; version retention is an appliance policy.
 */
export async function deleteContainer(containerName: string, engagementId: string): Promise<void> {
  validateEngagement(engagementId);
  if (containerName !== `portal-${engagementId}`) throw new Error("Invalid portal container scope");
  const config = getStorageConfig();
  if (config.cloud === "azure") {
    try {
      await azureClient(config).getContainerClient(containerName).delete();
    } catch (error: unknown) {
      if (!isAzureNotFound(error)) throw error;
    }
    return;
  }
  const client = new S3Client({});
  const prefix = `${containerName}/`;
  let token: string | undefined;
  const seenTokens = new Set<string>();
  try {
    do {
      const page = await client.send(new ListObjectsV2Command({
        Bucket: config.bucket, Prefix: prefix, ContinuationToken: token,
      }));
      const objects = (page.Contents ?? []).map(({ Key }) => {
        if (!Key?.startsWith(prefix)) throw new Error("S3 returned an object outside the portal scope");
        return { Key };
      });
      for (let offset = 0; offset < objects.length; offset += S3_DELETE_BATCH_SIZE) {
        const result = await client.send(new DeleteObjectsCommand({
          Bucket: config.bucket,
          Delete: { Objects: objects.slice(offset, offset + S3_DELETE_BATCH_SIZE), Quiet: true },
        }));
        if (result.Errors?.length) throw new Error("S3 portal cleanup failed for one or more objects");
      }
      token = page.IsTruncated ? page.NextContinuationToken : undefined;
      if (page.IsTruncated && (!token || seenTokens.has(token))) {
        throw new Error("S3 returned invalid portal pagination");
      }
      if (token) seenTokens.add(token);
    } while (token);
  } finally {
    client.destroy();
  }
}

/**
 * Mint a short-lived read-only URL for ONE object in ONE engagement's portal
 * scope (board CORE #260).
 *
 * The caller must already have validated a portal access token for
 * `engagementId`; this function performs no authorization of its own. What it
 * does guarantee is CONFINEMENT: the reference it signs is built from
 * `portal-<engagementId>` and a single validated name, so a token for one
 * engagement cannot be pointed at another engagement's objects however the
 * name is spelled. `..`, `/`, `\`, `%2e%2e` and a dot segment are all refused
 * by `PORTAL_OBJECT_NAME` before anything is signed.
 *
 * Deliberately separate from `generateSasUrl`: that one is for the
 * `raw-artifacts` / `deliverables` containers reached by a signed-in user, and
 * its `scopedPath` would reject a portal scope. Overloading it would have made
 * one function serve an authenticated and an unauthenticated caller, which is
 * where a confused-deputy bug comes from.
 */
export async function generatePortalObjectUrl(
  engagementId: string,
  objectName: string,
  ttlSeconds: number = PORTAL_OBJECT_TTL_SECONDS,
): Promise<string> {
  validateEngagement(engagementId);
  if (!PORTAL_OBJECT_NAME.test(objectName)) {
    throw new Error("Invalid portal object name");
  }
  const expiresIn = Math.floor(ttlSeconds);
  if (!Number.isFinite(expiresIn) || expiresIn < 1 || expiresIn > MAX_PORTAL_OBJECT_TTL_SECONDS) {
    throw new Error("Portal object URL lifetime is out of range");
  }
  const scope = portalScope(engagementId);
  const config = getStorageConfig();
  if (config.cloud === "aws") {
    const client = new S3Client({});
    try {
      return await getSignedUrl(
        client,
        new GetObjectCommand({ Bucket: config.bucket, Key: `${scope}/${objectName}` }),
        { expiresIn },
      );
    } finally {
      client.destroy();
    }
  }
  const client = azureClient(config);
  const startsOn = new Date();
  const expiresOn = new Date(startsOn.getTime() + expiresIn * 1000);
  const userDelegationKey = await client.getUserDelegationKey(startsOn, expiresOn);
  const sasParams = generateBlobSASQueryParameters(
    {
      containerName: scope,
      blobName: objectName,
      permissions: BlobSASPermissions.parse("r"),
      startsOn,
      expiresOn,
    },
    userDelegationKey,
    config.account,
  );
  return `https://${config.account}.blob.core.windows.net/${scope}/${encodeURIComponent(objectName)}?${sasParams.toString()}`;
}

/** Read-only URL, 1 second–1 hour. Caller must authorize engagementId first. */
export async function generateSasUrl(
  blobPath: string,
  engagementId: string,
  ttlHours: number = DEFAULT_DOWNLOAD_TTL_HOURS,
): Promise<string> {
  const expiresIn = Math.floor(ttlHours * 3600);
  if (!Number.isFinite(ttlHours) || ttlHours > DEFAULT_DOWNLOAD_TTL_HOURS ||
    expiresIn < 1 || expiresIn > MAX_DOWNLOAD_TTL_SECONDS) {
    throw new Error("Download URL lifetime must be between 1 second and 1 hour");
  }
  const config = getStorageConfig();
  const { container, blobName } = scopedPath(blobPath, engagementId, config);
  if (config.cloud === "aws") {
    const client = new S3Client({});
    try {
      return await getSignedUrl(client, new GetObjectCommand({
        Bucket: config.bucket, Key: blobPath,
      }), { expiresIn });
    } finally {
      client.destroy();
    }
  }
  const client = azureClient(config);
  const startsOn = new Date();
  const expiresOn = new Date(startsOn.getTime() + expiresIn * 1000);
  const userDelegationKey = await client.getUserDelegationKey(startsOn, expiresOn);
  const sasParams = generateBlobSASQueryParameters(
    { containerName: container, blobName, permissions: BlobSASPermissions.parse("r"), startsOn, expiresOn },
    userDelegationKey,
    config.account,
  );
  const encodedPath = blobPath.split("/").map(encodeURIComponent).join("/");
  return `https://${config.account}.blob.core.windows.net/${encodedPath}?${sasParams.toString()}`;
}
