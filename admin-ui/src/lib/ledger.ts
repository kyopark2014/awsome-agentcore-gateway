// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * D1 usage ledger readers — DynamoDB SpendTable + UsageTable.
 */

import { getAppConfig } from '@/lib/config';
import { scanAll, type DdbItem } from '@/lib/ddb';
import { currentCalendarMonth, monthsAgo } from '@/lib/utils/period';

export interface UsageEvent {
  user_id: string;
  period: string;
  date: string;
  api_path: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost_usd: number;
  request_id: string;
  sk: string;
}

export interface SpendRow {
  user_id: string;
  /** Seeded by add_user.py (or Cognito backfill); preferred Users display label. */
  email: string | null;
  daily_spend_usd: number;
  monthly_spend_usd: number;
  daily_cap_usd: number | null;
  monthly_cap_usd: number | null;
  updated_at: number | null;
}

function num(v: unknown, fallback = 0): number {
  if (v == null) return fallback;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function str(v: unknown, fallback = ''): string {
  return v == null ? fallback : String(v);
}

export function parseSpendItem(item: DdbItem): SpendRow | null {
  const pk = str(item.pk);
  if (!pk.startsWith('USER#')) return null;
  const user_id = pk.slice('USER#'.length);
  const dailyDefault = getAppConfig().daily_budget_usd ?? 500;
  const monthlyDefault = getAppConfig().monthly_budget_usd ?? 5000;
  const emailRaw = str(item.email).trim();
  return {
    user_id,
    email: emailRaw || null,
    daily_spend_usd: num(item.daily_spend_usd),
    monthly_spend_usd: num(item.monthly_spend_usd),
    daily_cap_usd:
      item.daily_cap_usd == null ? dailyDefault : num(item.daily_cap_usd),
    monthly_cap_usd:
      item.monthly_cap_usd == null ? monthlyDefault : num(item.monthly_cap_usd),
    updated_at: item.updated_at == null ? null : num(item.updated_at),
  };
}

export function parseUsageItem(item: DdbItem): UsageEvent | null {
  const user_id = str(item.user_id) || str(item.pk).replace(/^USER#/, '');
  if (!user_id) return null;
  return {
    user_id,
    period: str(item.period),
    date: str(item.date),
    api_path: str(item.api_path, 'unknown'),
    model: str(item.model, 'unknown'),
    input_tokens: num(item.input_tokens),
    output_tokens: num(item.output_tokens),
    total_tokens: num(item.total_tokens),
    cost_usd: num(item.cost_usd),
    request_id: str(item.request_id),
    sk: str(item.sk),
  };
}

export async function listSpendRows(): Promise<SpendRow[]> {
  const { spend_table } = getAppConfig();
  const items = await scanAll(spend_table);
  return items
    .map(parseSpendItem)
    .filter((x): x is SpendRow => x != null)
    .sort((a, b) => b.monthly_spend_usd - a.monthly_spend_usd);
}

export async function listUsageForPeriod(period: string): Promise<UsageEvent[]> {
  const { usage_table } = getAppConfig();
  if (!usage_table) return [];
  // MVP: scan + filter by period attribute (add GSI later if needed).
  const items = await scanAll(usage_table, {
    filterExpression: '#p = :period',
    expressionAttributeNames: { '#p': 'period' },
    expressionAttributeValues: { ':period': period },
  });
  return items.map(parseUsageItem).filter((x): x is UsageEvent => x != null);
}

export async function listUsagePeriods(): Promise<string[]> {
  const { usage_table } = getAppConfig();
  const thisMonth = currentCalendarMonth();
  const lastMonth = monthsAgo(1);
  if (!usage_table) return [thisMonth, lastMonth];

  const items = await scanAll(usage_table);
  const set = new Set<string>([thisMonth, lastMonth]);
  for (const item of items) {
    const p = str(item.period);
    if (p) set.add(p);
  }
  return Array.from(set).sort().reverse();
}

export function aggregatePeriod(events: UsageEvent[], spend: SpendRow[]) {
  const total_cost_usd = events.reduce((s, e) => s + e.cost_usd, 0);
  const total_tokens = events.reduce((s, e) => s + e.total_tokens, 0);
  const total_requests = events.length;
  const users = new Set(events.map((e) => e.user_id));
  // Fallback: if no usage events yet, use spend table monthly counters for "this" view.
  const spendCost = spend.reduce((s, r) => s + r.monthly_spend_usd, 0);
  const active_users = users.size || spend.filter((r) => r.monthly_spend_usd > 0).length;
  const cost =
    total_requests > 0 ? total_cost_usd : spendCost;
  const tokens = total_requests > 0 ? total_tokens : 0;
  const requests = total_requests > 0 ? total_requests : 0;

  const budget_used_usd = spend.reduce((s, r) => s + r.monthly_spend_usd, 0);
  const budget_limit_usd = spend.reduce((s, r) => s + (r.monthly_cap_usd ?? 0), 0);
  const budget_utilization_pct =
    budget_limit_usd > 0 ? (budget_used_usd / budget_limit_usd) * 100 : null;

  const models = new Set(events.map((e) => e.model).filter(Boolean));

  return {
    total_cost_usd: cost,
    total_tokens: tokens,
    total_requests: requests,
    active_users,
    cost_per_user_usd: active_users > 0 ? cost / active_users : 0,
    budget_used_usd,
    budget_limit_usd,
    budget_utilization_pct,
    active_models: models.size,
  };
}

export function dailyTrends(events: UsageEvent[]): { date: string; cost_usd: number; requests: number }[] {
  const map = new Map<string, { cost_usd: number; requests: number }>();
  for (const e of events) {
    const d = e.date || 'unknown';
    const cur = map.get(d) || { cost_usd: 0, requests: 0 };
    cur.cost_usd += e.cost_usd;
    cur.requests += 1;
    map.set(d, cur);
  }
  return Array.from(map.entries())
    .map(([date, v]) => ({ date, ...v }))
    .sort((a, b) => a.date.localeCompare(b.date));
}

export function shareByKey(
  events: UsageEvent[],
  key: 'model' | 'api_path',
): { key: string; cost_usd: number; share_pct: number; call_count: number }[] {
  const map = new Map<string, { cost_usd: number; call_count: number }>();
  let total = 0;
  for (const e of events) {
    const k = e[key] || 'unknown';
    const cur = map.get(k) || { cost_usd: 0, call_count: 0 };
    cur.cost_usd += e.cost_usd;
    cur.call_count += 1;
    total += e.cost_usd;
    map.set(k, cur);
  }
  return Array.from(map.entries())
    .map(([k, v]) => ({
      key: k,
      cost_usd: v.cost_usd,
      call_count: v.call_count,
      share_pct: total > 0 ? (v.cost_usd / total) * 100 : 0,
    }))
    .sort((a, b) => b.cost_usd - a.cost_usd);
}

export function topUsersFromEvents(
  events: UsageEvent[],
  limit = 10,
): { user_id: string; cost_usd: number; call_count: number; tokens: number }[] {
  const map = new Map<string, { cost_usd: number; call_count: number; tokens: number }>();
  for (const e of events) {
    const cur = map.get(e.user_id) || { cost_usd: 0, call_count: 0, tokens: 0 };
    cur.cost_usd += e.cost_usd;
    cur.call_count += 1;
    cur.tokens += e.total_tokens;
    map.set(e.user_id, cur);
  }
  return Array.from(map.entries())
    .map(([user_id, v]) => ({ user_id, ...v }))
    .sort((a, b) => b.cost_usd - a.cost_usd)
    .slice(0, limit);
}
