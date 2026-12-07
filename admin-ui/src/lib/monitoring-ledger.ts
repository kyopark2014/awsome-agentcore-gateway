// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * Near-realtime monitoring aggregates from UsageTable (D1 SoT).
 * MVP: Scan + created_at filter (fine for modest traffic).
 */

import { getAppConfig } from '@/lib/config';
import { scanAll, type DdbItem } from '@/lib/ddb';
import { listModels } from '@/lib/models-store';

export interface MonitoringUsageRow {
  user_id: string;
  model: string;
  api_path: string;
  cost_usd: number;
  total_tokens: number;
  status_code: number;
  ok: boolean;
  latency_ms: number;
  created_at: number;
  request_id: string;
  detail: string;
  sk: string;
}

function num(v: unknown, fallback = 0): number {
  if (v == null) return fallback;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function str(v: unknown, fallback = ''): string {
  return v == null ? fallback : String(v);
}

export function parseMonitoringItem(item: DdbItem): MonitoringUsageRow | null {
  const user_id = str(item.user_id) || str(item.pk).replace(/^USER#/, '');
  if (!user_id) return null;
  const status_code = num(item.status_code, 200);
  const okAttr = item.ok;
  const ok =
    okAttr == null ? status_code < 400 : num(okAttr, status_code < 400 ? 1 : 0) === 1;
  return {
    user_id,
    model: str(item.model, 'unknown'),
    api_path: str(item.api_path, 'unknown'),
    cost_usd: num(item.cost_usd),
    total_tokens: num(item.total_tokens),
    status_code,
    ok,
    latency_ms: num(item.latency_ms),
    created_at: num(item.created_at),
    request_id: str(item.request_id),
    detail: str(item.detail),
    sk: str(item.sk),
  };
}

export async function listUsageSince(sinceEpochSec: number): Promise<MonitoringUsageRow[]> {
  const { usage_table } = getAppConfig();
  if (!usage_table) return [];
  // Filter on created_at when present; older rows without the attr are excluded
  // from monitoring windows (they still appear on monthly Overview via period).
  const items = await scanAll(usage_table, {
    filterExpression: 'attribute_exists(created_at) AND created_at >= :since',
    expressionAttributeValues: { ':since': sinceEpochSec },
  });
  return items
    .map(parseMonitoringItem)
    .filter((r): r is MonitoringUsageRow => r != null)
    .sort((a, b) => b.created_at - a.created_at);
}

function percentile(sorted: number[], p: number): number {
  if (!sorted.length) return 0;
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
  return sorted[idx];
}

export function aggregateOverview(rows: MonitoringUsageRow[]) {
  const total = rows.length;
  const errors = rows.filter((r) => !r.ok).length;
  const latencies = rows.map((r) => r.latency_ms).filter((n) => n > 0).sort((a, b) => a - b);
  const avg =
    latencies.length === 0 ? 0 : latencies.reduce((s, n) => s + n, 0) / latencies.length;
  const cost = rows.reduce((s, r) => s + r.cost_usd, 0);
  const models = new Set(rows.map((r) => r.model).filter((m) => m && m !== 'unknown'));
  return {
    total_requests: total,
    error_count: errors,
    error_rate_pct: total > 0 ? (errors / total) * 100 : 0,
    avg_latency_ms: Math.round(avg),
    p95_latency_ms: Math.round(percentile(latencies, 95)),
    total_cost_usd: cost,
    active_models: models.size,
  };
}

export async function aggregateModels(rows: MonitoringUsageRow[]) {
  const byModel = new Map<
    string,
    { requests: number; errors: number; latencySum: number; lastAt: number }
  >();
  for (const r of rows) {
    const cur = byModel.get(r.model) || { requests: 0, errors: 0, latencySum: 0, lastAt: 0 };
    cur.requests += 1;
    if (!r.ok) cur.errors += 1;
    cur.latencySum += r.latency_ms;
    cur.lastAt = Math.max(cur.lastAt, r.created_at);
    byModel.set(r.model, cur);
  }

  let registered = new Map<string, boolean>();
  try {
    const models = await listModels();
    registered = new Map(models.map((m) => [m.alias, m.is_active]));
  } catch {
    registered = new Map();
  }

  return Array.from(byModel.entries())
    .map(([alias, v]) => {
      let status: 'ACTIVE' | 'INACTIVE' | 'UNREGISTERED' = 'UNREGISTERED';
      if (registered.has(alias)) {
        status = registered.get(alias) ? 'ACTIVE' : 'INACTIVE';
      }
      return {
        alias,
        status,
        last_1h_requests: v.requests,
        avg_latency_ms: v.requests ? Math.round(v.latencySum / v.requests) : 0,
        error_rate_pct: v.requests ? (v.errors / v.requests) * 100 : 0,
        last_request_at: v.lastAt ? new Date(v.lastAt * 1000).toISOString() : null,
      };
    })
    .sort((a, b) => b.last_1h_requests - a.last_1h_requests);
}

export function aggregateTopUsers(rows: MonitoringUsageRow[], limit = 10) {
  const byUser = new Map<
    string,
    { requests: number; errors: number; tokens: number; cost: number; lastAt: number }
  >();
  for (const r of rows) {
    const cur = byUser.get(r.user_id) || {
      requests: 0,
      errors: 0,
      tokens: 0,
      cost: 0,
      lastAt: 0,
    };
    cur.requests += 1;
    if (!r.ok) cur.errors += 1;
    cur.tokens += r.total_tokens;
    cur.cost += r.cost_usd;
    cur.lastAt = Math.max(cur.lastAt, r.created_at);
    byUser.set(r.user_id, cur);
  }
  return Array.from(byUser.entries())
    .map(([user_id, v]) => ({
      user_id,
      requests: v.requests,
      tokens: v.tokens,
      cost_usd: v.cost,
      error_rate_pct: v.requests ? (v.errors / v.requests) * 100 : 0,
      last_request_at: v.lastAt ? new Date(v.lastAt * 1000).toISOString() : null,
    }))
    .sort((a, b) => b.cost_usd - a.cost_usd)
    .slice(0, limit);
}

export function toMonitoringEvents(
  rows: MonitoringUsageRow[],
  filter: 'all' | 'success' | 'error' | 'timeout' | 'slow' | 'abnormal',
  limit = 50,
) {
  const SLOW_MS = 3000;
  const mapped = rows.map((r) => {
    let event_type = 'SUCCESS';
    if (!r.ok) {
      event_type = r.status_code === 408 || r.status_code === 504 ? 'TIMEOUT' : 'ERROR';
    } else if (r.latency_ms >= SLOW_MS) {
      event_type = 'SLOW_REQUEST';
    }
    return {
      timestamp: r.created_at
        ? new Date(r.created_at * 1000).toISOString()
        : new Date().toISOString(),
      user_id: r.user_id,
      model_alias: r.model,
      downgraded_from: null as string | null,
      event_type,
      ttft_ms: null as number | null,
      latency_ms: r.latency_ms,
      detail:
        r.detail ||
        `${r.api_path} · HTTP ${r.status_code}` +
          (r.latency_ms ? ` · ${Math.round(r.latency_ms)}ms` : ''),
      _ok: r.ok,
      _slow: r.latency_ms >= SLOW_MS,
    };
  });

  const filtered = mapped.filter((e) => {
    switch (filter) {
      case 'success':
        return e.event_type === 'SUCCESS';
      case 'error':
        return e.event_type === 'ERROR';
      case 'timeout':
        return e.event_type === 'TIMEOUT';
      case 'slow':
        return e.event_type === 'SLOW_REQUEST';
      case 'abnormal':
        return e.event_type !== 'SUCCESS';
      default:
        return true;
    }
  });

  return filtered.slice(0, limit).map(({ _ok, _slow, ...rest }) => {
    void _ok;
    void _slow;
    return rest;
  });
}
