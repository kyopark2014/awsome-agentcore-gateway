// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { DynamoDBClient } from '@aws-sdk/client-dynamodb';
import {
  DynamoDBDocumentClient,
  ScanCommand,
  QueryCommand,
  UpdateCommand,
  type NativeAttributeValue,
} from '@aws-sdk/lib-dynamodb';
import { getAppConfig } from '@/lib/config';

let doc: DynamoDBDocumentClient | null = null;

export function getDocClient(): DynamoDBDocumentClient {
  if (doc) return doc;
  const { region } = getAppConfig();
  const client = new DynamoDBClient({ region });
  doc = DynamoDBDocumentClient.from(client, {
    marshallOptions: { removeUndefinedValues: true },
  });
  return doc;
}

export type DdbItem = Record<string, NativeAttributeValue>;

/** Full table scan with pagination (MVP; fine for modest user counts). */
export async function scanAll(
  tableName: string,
  opts?: {
    filterExpression?: string;
    expressionAttributeNames?: Record<string, string>;
    expressionAttributeValues?: Record<string, NativeAttributeValue>;
  },
): Promise<DdbItem[]> {
  if (!tableName) return [];
  const client = getDocClient();
  const items: DdbItem[] = [];
  let ExclusiveStartKey: Record<string, NativeAttributeValue> | undefined;
  do {
    const page = await client.send(
      new ScanCommand({
        TableName: tableName,
        ExclusiveStartKey,
        FilterExpression: opts?.filterExpression,
        ExpressionAttributeNames: opts?.expressionAttributeNames,
        ExpressionAttributeValues: opts?.expressionAttributeValues,
      }),
    );
    if (page.Items) items.push(...page.Items);
    ExclusiveStartKey = page.LastEvaluatedKey;
  } while (ExclusiveStartKey);
  return items;
}

export async function queryPk(
  tableName: string,
  pk: string,
  opts?: { skBeginsWith?: string },
): Promise<DdbItem[]> {
  if (!tableName) return [];
  const client = getDocClient();
  const items: DdbItem[] = [];
  let ExclusiveStartKey: Record<string, NativeAttributeValue> | undefined;
  const values: Record<string, NativeAttributeValue> = { ':pk': pk };
  let keyExpr = 'pk = :pk';
  if (opts?.skBeginsWith) {
    keyExpr += ' AND begins_with(sk, :sk)';
    values[':sk'] = opts.skBeginsWith;
  }
  do {
    const page = await client.send(
      new QueryCommand({
        TableName: tableName,
        KeyConditionExpression: keyExpr,
        ExpressionAttributeValues: values,
        ExclusiveStartKey,
      }),
    );
    if (page.Items) items.push(...page.Items);
    ExclusiveStartKey = page.LastEvaluatedKey;
  } while (ExclusiveStartKey);
  return items;
}

export async function updateSpendCaps(
  userId: string,
  caps: { daily_cap_usd?: number | null; monthly_cap_usd?: number | null },
): Promise<void> {
  const { spend_table } = getAppConfig();
  if (!spend_table) throw new Error('SPEND_TABLE not configured');

  const names: Record<string, string> = {};
  const values: Record<string, NativeAttributeValue> = {
    ':ts': Math.floor(Date.now() / 1000),
  };
  const sets: string[] = ['updated_at = :ts'];
  const removes: string[] = [];

  if (caps.daily_cap_usd === null) {
    removes.push('daily_cap_usd');
  } else if (caps.daily_cap_usd !== undefined) {
    names['#d'] = 'daily_cap_usd';
    values[':d'] = caps.daily_cap_usd;
    sets.push('#d = :d');
  }
  if (caps.monthly_cap_usd === null) {
    removes.push('monthly_cap_usd');
  } else if (caps.monthly_cap_usd !== undefined) {
    names['#m'] = 'monthly_cap_usd';
    values[':m'] = caps.monthly_cap_usd;
    sets.push('#m = :m');
  }

  let UpdateExpression = `SET ${sets.join(', ')}`;
  if (removes.length) UpdateExpression += ` REMOVE ${removes.join(', ')}`;

  await getDocClient().send(
    new UpdateCommand({
      TableName: spend_table,
      Key: { pk: `USER#${userId}` },
      UpdateExpression,
      ExpressionAttributeNames: Object.keys(names).length ? names : undefined,
      ExpressionAttributeValues: values,
    }),
  );
}
