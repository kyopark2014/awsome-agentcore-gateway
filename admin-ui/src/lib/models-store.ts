// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * DynamoDB-backed model alias catalog (federated-compatible aliases).
 */

import {
  DeleteCommand,
  GetCommand,
  PutCommand,
  ScanCommand,
  UpdateCommand,
} from '@aws-sdk/lib-dynamodb';
import { getAppConfig } from '@/lib/config';
import { getDocClient, type DdbItem } from '@/lib/ddb';
import type { ModelListItem } from '@/types/entities';

function num(v: unknown, fallback = 0): number {
  if (v == null) return fallback;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function str(v: unknown, fallback = ''): string {
  return v == null ? fallback : String(v);
}

export function parseModelItem(item: DdbItem): ModelListItem | null {
  const alias = str(item.alias);
  if (!alias) return null;
  return {
    alias,
    provider: str(item.provider, 'BEDROCK'),
    model_id: str(item.provider_model_id),
    endpoint_url: item.endpoint_url == null ? null : str(item.endpoint_url),
    is_active: str(item.status, 'ACTIVE') === 'ACTIVE',
    input_price_per_1k: num(item.input_price_per_1k),
    output_price_per_1k: num(item.output_price_per_1k),
    cache_creation_5m_price_per_1k: num(item.cache_creation_5m_price_per_1k),
    cache_creation_1h_price_per_1k: num(item.cache_creation_1h_price_per_1k),
    cache_read_price_per_1k: num(item.cache_read_price_per_1k),
    max_tokens: 0,
    context_window: 0,
    description: item.description == null ? null : str(item.description),
    display_name: item.display_name == null ? null : str(item.display_name),
    account_name: null,
    account_role_arn: null,
  };
}

function modelsTable(): string {
  const { models_table } = getAppConfig();
  if (!models_table) throw new Error('MODELS_TABLE not configured');
  return models_table;
}

export async function listModels(): Promise<ModelListItem[]> {
  const table = getAppConfig().models_table;
  if (!table) return [];
  const client = getDocClient();
  const items: DdbItem[] = [];
  let ExclusiveStartKey: Record<string, unknown> | undefined;
  do {
    const page = await client.send(
      new ScanCommand({
        TableName: table,
        ExclusiveStartKey,
      }),
    );
    if (page.Items) items.push(...page.Items);
    ExclusiveStartKey = page.LastEvaluatedKey;
  } while (ExclusiveStartKey);
  return items
    .map(parseModelItem)
    .filter((x): x is ModelListItem => x != null)
    .sort((a, b) => a.alias.localeCompare(b.alias));
}

export async function getModel(alias: string): Promise<ModelListItem | null> {
  const table = modelsTable();
  const res = await getDocClient().send(
    new GetCommand({ TableName: table, Key: { alias } }),
  );
  return res.Item ? parseModelItem(res.Item) : null;
}

export interface ModelWriteInput {
  alias: string;
  provider: string;
  model_id: string;
  endpoint_url?: string | null;
  description?: string | null;
  display_name?: string | null;
  input_price_per_1k: number;
  output_price_per_1k: number;
  cache_creation_5m_price_per_1k?: number;
  cache_creation_1h_price_per_1k?: number;
  cache_read_price_per_1k?: number;
  is_active?: boolean;
}

export async function putModel(input: ModelWriteInput): Promise<void> {
  const table = modelsTable();
  await getDocClient().send(
    new PutCommand({
      TableName: table,
      Item: {
        alias: input.alias,
        provider: input.provider.toUpperCase(),
        provider_model_id: input.model_id,
        endpoint_url: input.endpoint_url || null,
        description: input.description || null,
        display_name: input.display_name || null,
        status: input.is_active === false ? 'INACTIVE' : 'ACTIVE',
        input_price_per_1k: input.input_price_per_1k,
        output_price_per_1k: input.output_price_per_1k,
        cache_creation_5m_price_per_1k: input.cache_creation_5m_price_per_1k ?? 0,
        cache_creation_1h_price_per_1k: input.cache_creation_1h_price_per_1k ?? 0,
        cache_read_price_per_1k: input.cache_read_price_per_1k ?? 0,
        updated_at: Math.floor(Date.now() / 1000),
      },
    }),
  );
}

export async function setModelStatus(alias: string, active: boolean): Promise<void> {
  const table = modelsTable();
  await getDocClient().send(
    new UpdateCommand({
      TableName: table,
      Key: { alias },
      UpdateExpression: 'SET #s = :s, updated_at = :ts',
      ExpressionAttributeNames: { '#s': 'status' },
      ExpressionAttributeValues: {
        ':s': active ? 'ACTIVE' : 'INACTIVE',
        ':ts': Math.floor(Date.now() / 1000),
      },
    }),
  );
}

export async function deleteModel(alias: string): Promise<void> {
  const table = modelsTable();
  await getDocClient().send(
    new DeleteCommand({ TableName: table, Key: { alias } }),
  );
}
