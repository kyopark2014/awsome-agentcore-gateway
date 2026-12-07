// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * Resolve Cognito `sub` (SpendTable USER# key) → email / username for dashboard display.
 * Access tokens often expose only `sub`/`username`(=UUID); email lives on the user profile.
 */

import {
  AdminGetUserCommand,
  CognitoIdentityProviderClient,
  ListUsersCommand,
  type UserType,
} from '@aws-sdk/client-cognito-identity-provider';
import { getAppConfig } from '@/lib/config';

export interface CognitoUserLabel {
  sub: string;
  email: string | null;
  username: string | null;
  /** Preferred label for UI (email → username → sub). */
  label: string;
}

type CacheEntry = { expires: number; bySub: Map<string, CognitoUserLabel> };

const CACHE_TTL_MS = 5 * 60 * 1000;
let cache: CacheEntry | null = null;

function attr(user: UserType, name: string): string | null {
  const hit = (user.Attributes || []).find((a) => a.Name === name);
  const v = hit?.Value?.trim();
  return v || null;
}

function toLabel(user: UserType): CognitoUserLabel | null {
  const sub = attr(user, 'sub');
  if (!sub) return null;
  const email = attr(user, 'email');
  const username = user.Username || null;
  return {
    sub,
    email,
    username,
    label: email || username || sub,
  };
}

function clientFor(region: string): CognitoIdentityProviderClient {
  return new CognitoIdentityProviderClient({ region });
}

async function listAllUsers(poolId: string, region: string): Promise<Map<string, CognitoUserLabel>> {
  const client = clientFor(region);
  const bySub = new Map<string, CognitoUserLabel>();
  let paginationToken: string | undefined;
  do {
    const out = await client.send(
      new ListUsersCommand({
        UserPoolId: poolId,
        Limit: 60,
        PaginationToken: paginationToken,
      }),
    );
    for (const u of out.Users || []) {
      const label = toLabel(u);
      if (label) bySub.set(label.sub, label);
    }
    paginationToken = out.PaginationToken;
  } while (paginationToken);
  return bySub;
}

/** Full directory map keyed by Cognito sub. Empty if Cognito is not configured. */
export async function getCognitoDirectory(): Promise<Map<string, CognitoUserLabel>> {
  const cfg = getAppConfig();
  const poolId = (cfg.cognito_user_pool_id || process.env.COGNITO_USER_POOL_ID || '').trim();
  if (!poolId) return new Map();

  const region = (
    cfg.cognito_region ||
    process.env.COGNITO_REGION ||
    process.env.AWS_REGION ||
    cfg.region ||
    'ap-northeast-2'
  ).trim();

  const now = Date.now();
  if (cache && cache.expires > now) return cache.bySub;

  try {
    const bySub = await listAllUsers(poolId, region);
    cache = { expires: now + CACHE_TTL_MS, bySub };
    return bySub;
  } catch (err) {
    console.error('[cognito-directory] ListUsers failed', err);
    return cache?.bySub ?? new Map();
  }
}

/** Resolve one user_id (usually Cognito sub) to a display label. */
export async function resolveUserLabel(userId: string): Promise<string> {
  const dir = await getCognitoDirectory();
  return dir.get(userId)?.label || userId;
}

async function adminGetLabel(
  client: CognitoIdentityProviderClient,
  poolId: string,
  userId: string,
): Promise<CognitoUserLabel | null> {
  try {
    // In this pool Username == sub (UUID); email is an attribute.
    const out = await client.send(
      new AdminGetUserCommand({ UserPoolId: poolId, Username: userId }),
    );
    const attrs = (out.UserAttributes || []).map((a) => ({
      Name: a.Name,
      Value: a.Value,
    }));
    return toLabel({ Username: out.Username, Attributes: attrs });
  } catch {
    return null;
  }
}

export async function resolveUserLabels(
  userIds: Iterable<string>,
): Promise<Map<string, string>> {
  const dir = await getCognitoDirectory();
  const out = new Map<string, string>();
  const missing: string[] = [];
  for (const id of userIds) {
    const hit = dir.get(id);
    if (hit) out.set(id, hit.label);
    else missing.push(id);
  }

  if (missing.length) {
    const cfg = getAppConfig();
    const poolId = (cfg.cognito_user_pool_id || process.env.COGNITO_USER_POOL_ID || '').trim();
    if (poolId) {
      const region = (
        cfg.cognito_region ||
        process.env.COGNITO_REGION ||
        process.env.AWS_REGION ||
        cfg.region ||
        'ap-northeast-2'
      ).trim();
      const client = clientFor(region);
      for (const id of missing) {
        const label = await adminGetLabel(client, poolId, id);
        if (label) {
          dir.set(label.sub, label);
          out.set(id, label.label);
        } else {
          out.set(id, id);
        }
      }
      if (cache) cache.bySub = dir;
    } else {
      for (const id of missing) out.set(id, id);
    }
  }
  return out;
}
