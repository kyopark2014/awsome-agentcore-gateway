'use server';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * D1 dashboard actions — DynamoDB ledger (no Aurora admin-api).
 */

import {
  aggregatePeriod,
  dailyTrends,
  listSpendRows,
  listUsageForPeriod,
  listUsagePeriods,
  shareByKey,
  topUsersFromEvents,
} from '@/lib/ledger';
import { currentCalendarMonth, monthsAgo } from '@/lib/utils/period';

export interface DashboardKPI {
  period: string;
  total_requests: number;
  total_tokens: number;
  total_cost_usd: number;
  active_users: number;
  cost_per_user_usd: number;
  budget_used_usd: number;
  budget_limit_usd: number;
  budget_utilization_pct: number | null;
  active_keys: number;
  active_models: number;
}

export interface ModelShareItem {
  model_alias: string;
  display_name?: string | null;
  cost_usd: number;
  share_pct: number;
}

export interface ModelShareResponse {
  period: string;
  team_id: string;
  total_cost_usd: number;
  models: ModelShareItem[];
}

/** Reuse client-share UI shape with api_path as `client`. */
export interface ClientShareItem {
  client: string;
  cost_usd: number;
  share_pct: number;
  call_count: number;
  web_search_count: number;
}

export interface ClientShareResponse {
  period: string;
  total_cost_usd: number;
  clients: ClientShareItem[];
}

export interface TeamOption {
  id: string;
  name: string;
}

export interface AvailablePeriods {
  periods: string[];
  latest: string;
}

export interface TrendItem {
  date: string;
  cost_usd: number;
  requests: number;
}

export interface AnalyticsResponse {
  period: string;
  currency: string;
  by_team: never[];
  trends: TrendItem[];
}

export interface TopUserItem {
  name: string;
  email: string;
  cost_usd: number;
  call_count: number;
}

export interface TopTeamItem {
  team_id: string;
  name: string;
  cost_usd: number;
  call_count: number;
}

export interface BudgetSummaryItem {
  target_type: string;
  target_id: string;
  target_name: string | null;
  team_id: string | null;
  used_usd: string;
  limit_usd: string | null;
  usage_pct: string | null;
}

export async function fetchAvailablePeriods(): Promise<AvailablePeriods> {
  const thisMonth = currentCalendarMonth();
  const lastMonth = monthsAgo(1);
  try {
    const periods = await listUsagePeriods();
    const withData = periods.filter(Boolean);
    return {
      latest: withData[0] ?? thisMonth,
      periods: Array.from(new Set([thisMonth, lastMonth, ...withData])).sort().reverse(),
    };
  } catch (err) {
    console.error('[fetchAvailablePeriods]', err);
    return { periods: [thisMonth, lastMonth], latest: thisMonth };
  }
}

export async function fetchDashboardKPI(period?: string, _client?: string): Promise<DashboardKPI> {
  const p = period || currentCalendarMonth();
  const [events, spend] = await Promise.all([listUsageForPeriod(p), listSpendRows()]);
  const agg = aggregatePeriod(events, spend);
  return {
    period: p,
    total_requests: agg.total_requests,
    total_tokens: agg.total_tokens,
    total_cost_usd: agg.total_cost_usd,
    active_users: agg.active_users,
    cost_per_user_usd: agg.cost_per_user_usd,
    budget_used_usd: agg.budget_used_usd,
    budget_limit_usd: agg.budget_limit_usd,
    budget_utilization_pct: agg.budget_utilization_pct,
    active_keys: 0, // VK not used in B/D1
    active_models: agg.active_models,
  };
}

export async function fetchDashboardSummary(period?: string, client?: string) {
  const kpi = await fetchDashboardKPI(period, client);
  return {
    period: kpi.period,
    total_requests: kpi.total_requests,
    total_tokens: kpi.total_tokens,
    total_cost_usd: kpi.total_cost_usd,
    active_users: kpi.active_users,
    cost_per_user_usd: kpi.cost_per_user_usd,
  };
}

export async function fetchModelShare(
  period?: string,
  _teamId?: string,
  _client?: string,
): Promise<ModelShareResponse> {
  const p = period || currentCalendarMonth();
  const events = await listUsageForPeriod(p);
  const models = shareByKey(events, 'model').map((m) => ({
    model_alias: m.key,
    display_name: m.key,
    cost_usd: m.cost_usd,
    share_pct: m.share_pct,
  }));
  const total_cost_usd = models.reduce((s, m) => s + m.cost_usd, 0);
  return { period: p, team_id: 'all', total_cost_usd, models };
}

/**
 * Provider share — api_path dialect → Anthropic / OpenAI / Bedrock.
 * Surfaced through ClientShareResponse for the existing donut.
 */
export async function fetchClientShare(period?: string): Promise<ClientShareResponse> {
  const p = period || currentCalendarMonth();
  const events = await listUsageForPeriod(p);
  const { providerFromApiPath } = await import('@/lib/utils/providerFromPath');

  const map = new Map<string, { cost_usd: number; call_count: number }>();
  let total = 0;
  for (const e of events) {
    const provider = providerFromApiPath(e.api_path);
    const cur = map.get(provider) || { cost_usd: 0, call_count: 0 };
    cur.cost_usd += e.cost_usd;
    cur.call_count += 1;
    total += e.cost_usd;
    map.set(provider, cur);
  }

  const clients = Array.from(map.entries())
    .map(([provider, v]) => ({
      client: provider,
      cost_usd: v.cost_usd,
      share_pct: total > 0 ? (v.cost_usd / total) * 100 : 0,
      call_count: v.call_count,
      web_search_count: 0,
    }))
    .sort((a, b) => b.cost_usd - a.cost_usd);

  return { period: p, total_cost_usd: total, clients };
}

export async function fetchTeamOptions(): Promise<TeamOption[]> {
  return [];
}

export async function fetchAnalytics(
  period: string,
  _groupBy: 'team' | 'user' | 'model' = 'team',
): Promise<AnalyticsResponse> {
  const events = await listUsageForPeriod(period);
  return {
    period,
    currency: 'USD',
    by_team: [],
    trends: dailyTrends(events),
  };
}

export async function fetchBudgetSummary(period: string): Promise<BudgetSummaryItem[]> {
  const spend = await listSpendRows();
  void period;
  return spend.map((r) => {
    const used = r.monthly_spend_usd;
    const limit = r.monthly_cap_usd;
    const pct =
      limit != null && limit > 0 ? ((used / limit) * 100).toFixed(1) : null;
    return {
      target_type: 'user',
      target_id: r.user_id,
      target_name: r.user_id,
      team_id: null,
      used_usd: used.toFixed(4),
      limit_usd: limit == null ? null : String(limit),
      usage_pct: pct,
    };
  });
}

export async function fetchTopUsers(
  period?: string,
  limit = 5,
  _client?: string,
): Promise<TopUserItem[]> {
  const p = period || currentCalendarMonth();
  const events = await listUsageForPeriod(p);
  let rows = topUsersFromEvents(events, limit);
  if (rows.length === 0) {
    // Fallback to spend table for current counters
    const spend = await listSpendRows();
    rows = spend
      .filter((s) => s.monthly_spend_usd > 0)
      .slice(0, limit)
      .map((s) => ({
        user_id: s.user_id,
        cost_usd: s.monthly_spend_usd,
        call_count: 0,
        tokens: 0,
      }));
  }
  const { resolveUserLabels } = await import('@/lib/cognito-directory');
  const labels = await resolveUserLabels(rows.map((u) => u.user_id));
  return rows.map((u) => {
    const label = labels.get(u.user_id) || u.user_id;
    return {
      name: label,
      email: label,
      cost_usd: u.cost_usd,
      call_count: u.call_count,
    };
  });
}

export async function fetchTopTeams(
  _period?: string,
  _limit = 5,
  _client?: string,
): Promise<TopTeamItem[]> {
  return [];
}
