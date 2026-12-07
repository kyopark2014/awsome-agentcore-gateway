'use server';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * D1 monitoring — DynamoDB UsageTable aggregates (no admin-api).
 */

import {
  aggregateModels,
  aggregateOverview,
  aggregateTopUsers,
  listUsageSince,
  toMonitoringEvents,
} from '@/lib/monitoring-ledger';
import { resolveUserLabels } from '@/lib/cognito-directory';
import { listSpendRows } from '@/lib/ledger';

export interface MonitoringOverviewResponse {
  timestamp: string;
  active_models: number;
  last_1h: {
    total_requests: number;
    error_count: number;
    error_rate_pct: number;
    avg_latency_ms: number;
    p95_latency_ms: number;
    total_cost_usd: number;
  };
}

export type MonitoringModelStatus = 'ACTIVE' | 'INACTIVE' | 'UNREGISTERED';

export interface MonitoringModelItem {
  alias: string;
  status: MonitoringModelStatus;
  last_1h_requests: number;
  avg_latency_ms: number;
  error_rate_pct: number;
  last_request_at: string | null;
}

export interface MonitoringModelsResponse {
  models: MonitoringModelItem[];
}

export type MonitoringEventTypeFilter =
  | 'all'
  | 'success'
  | 'error'
  | 'timeout'
  | 'slow'
  | 'abnormal';

export interface MonitoringEvent {
  timestamp: string;
  user_id: string;
  model_alias: string;
  downgraded_from?: string | null;
  event_type: string;
  ttft_ms?: number | null;
  latency_ms?: number;
  detail: string;
}

export interface MonitoringEventsResponse {
  events: MonitoringEvent[];
}

export interface MonitoringUserItem {
  user_id: string;
  email: string;
  display_name: string;
  requests: number;
  tokens: number;
  cost_usd: number;
  error_rate_pct: number;
  last_request_at: string | null;
}

export interface MonitoringUsersResponse {
  users: MonitoringUserItem[];
}

const HOUR = 3600;
const DAY = 86400;

export async function fetchMonitoringOverview(): Promise<MonitoringOverviewResponse> {
  const since = Math.floor(Date.now() / 1000) - HOUR;
  const rows = await listUsageSince(since);
  const agg = aggregateOverview(rows);
  return {
    timestamp: new Date().toISOString(),
    active_models: agg.active_models,
    last_1h: {
      total_requests: agg.total_requests,
      error_count: agg.error_count,
      error_rate_pct: agg.error_rate_pct,
      avg_latency_ms: agg.avg_latency_ms,
      p95_latency_ms: agg.p95_latency_ms,
      total_cost_usd: agg.total_cost_usd,
    },
  };
}

export async function fetchMonitoringModels(): Promise<MonitoringModelsResponse> {
  const since = Math.floor(Date.now() / 1000) - HOUR;
  const rows = await listUsageSince(since);
  const models = await aggregateModels(rows);
  return { models };
}

export async function fetchMonitoringEvents(
  limit = 50,
  eventType: MonitoringEventTypeFilter = 'all',
): Promise<MonitoringEventsResponse> {
  const since = Math.floor(Date.now() / 1000) - DAY;
  const rows = await listUsageSince(since);
  return { events: toMonitoringEvents(rows, eventType, limit) };
}

export async function fetchMonitoringUsers(limit = 10): Promise<MonitoringUsersResponse> {
  const since = Math.floor(Date.now() / 1000) - HOUR;
  const rows = await listUsageSince(since);
  const top = aggregateTopUsers(rows, limit);
  const spend = await listSpendRows().catch(() => []);
  const spendEmail = new Map(spend.map((s) => [s.user_id, s.email]));
  const need = top.map((u) => u.user_id).filter((id) => !spendEmail.get(id));
  const labels = need.length ? await resolveUserLabels(need) : new Map<string, string>();

  return {
    users: top.map((u) => {
      const email = spendEmail.get(u.user_id) || labels.get(u.user_id) || u.user_id;
      return {
        user_id: u.user_id,
        email,
        display_name: email,
        requests: u.requests,
        tokens: u.tokens,
        cost_usd: u.cost_usd,
        error_rate_pct: u.error_rate_pct,
        last_request_at: u.last_request_at,
      };
    }),
  };
}
