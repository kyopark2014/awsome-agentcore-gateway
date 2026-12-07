// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { KPICard } from '@/components/common/KPICard';
import { SkeletonCard } from '@/components/common/SkeletonCard';
import { AlertLevel } from '@/types/enums';
import {
  DollarSign,
  Cpu,
  BarChart3,
  Activity,
  Coins,
  Users,
  CalendarClock,
} from 'lucide-react';
import { Suspense } from 'react';
import { getTranslations } from 'next-intl/server';
import {
  fetchDashboardKPI,
  fetchModelShare,
  fetchAnalytics,
  fetchTopUsers,
  fetchAvailablePeriods,
  fetchClientShare,
  type ClientShareResponse,
} from '@/lib/actions/dashboard';
import { ModelShareDonutClient } from '@/components/dashboard/ModelShareDonutClient';
import { ClientShareDonutClient } from '@/components/dashboard/ClientShareDonutClient';
import { CostTrendCard } from '@/components/dashboard/CostTrendCard';
import { TopSpendTable, type TopSpendRow } from '@/components/dashboard/TopSpendTable';
import { PeriodSelector } from '@/components/dashboard/PeriodSelector';
import { kstNowParts } from '@/lib/utils/period';

function calcAlertLevel(utilization: number): (typeof AlertLevel)[keyof typeof AlertLevel] {
  if (utilization >= 95) return AlertLevel.CRITICAL;
  if (utilization >= 80) return AlertLevel.WARNING;
  return AlertLevel.NORMAL;
}

function formatTokens(n: number): string {
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)}B`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

function fmtUsd2(n: number): string {
  return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function computeDailyAvg(period: string, totalCost: number): {
  dailyAvg: number;
  projection: number | null;
} {
  const [y, m] = period.split('-').map(Number);
  const daysInMonth = new Date(y, m, 0).getDate();
  const kstNow = kstNowParts();
  const isCurrentMonth = y === kstNow.y && m === kstNow.m;
  const elapsedDays = isCurrentMonth ? kstNow.d : daysInMonth;
  const dailyAvg = elapsedDays > 0 ? totalCost / elapsedDays : 0;
  const projection = isCurrentMonth ? dailyAvg * daysInMonth : null;
  return { dailyAvg, projection };
}

async function DashboardKPIs({ period }: { period: string }) {
  const t = await getTranslations('dashboard');
  const kpi = await fetchDashboardKPI(period).catch(() => null);

  const budgetUtilization = kpi?.budget_utilization_pct ?? null;
  const alertLevel = budgetUtilization != null ? calcAlertLevel(budgetUtilization) : undefined;
  const { dailyAvg, projection } = kpi
    ? computeDailyAvg(period, kpi.total_cost_usd)
    : { dailyAvg: 0, projection: null };

  return (
    <div className="space-y-6">
      <section className="space-y-3">
        <h2 className="px-1 text-xs font-bold uppercase tracking-[0.12em] text-muted-foreground">
          {t('costAndBudget')}
        </h2>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
          <KPICard
            title={t('usageThisMonth')}
            value={kpi ? fmtUsd2(kpi.total_cost_usd) : '—'}
            icon={<DollarSign size={18} aria-hidden="true" />}
            description={kpi ? t('usageThisMonthDesc') : t('fetchFailed')}
          />
          <KPICard
            title={t('budgetUtilization')}
            value={budgetUtilization != null ? `${budgetUtilization.toFixed(1)}%` : '—'}
            icon={<BarChart3 size={18} aria-hidden="true" />}
            alertLevel={alertLevel}
            description={budgetUtilization != null ? t('budgetUtilizationDesc') : t('fetchFailed')}
          />
          <KPICard
            title={t('avgCostPerUser')}
            value={kpi ? fmtUsd2(kpi.cost_per_user_usd) : '—'}
            icon={<Users size={18} aria-hidden="true" />}
            description={kpi ? t('avgCostPerUserDesc', { count: kpi.active_users }) : t('fetchFailed')}
          />
          <KPICard
            title={t('dailyAvg')}
            value={kpi ? fmtUsd2(dailyAvg) : '—'}
            icon={<CalendarClock size={18} aria-hidden="true" />}
            description={
              projection != null
                ? t('dailyAvgProjection', { amount: fmtUsd2(projection) })
                : t('dailyAvgDesc')
            }
          />
        </div>
      </section>

      <section className="space-y-3">
        <h2 className="px-1 text-xs font-bold uppercase tracking-[0.12em] text-muted-foreground">
          {t('usageAndSystem')}
        </h2>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
          <KPICard
            title={t('totalRequests')}
            value={kpi ? kpi.total_requests.toLocaleString() : '—'}
            icon={<Activity size={18} aria-hidden="true" />}
            description={t('totalRequestsDesc')}
          />
          <KPICard
            title={t('totalTokens')}
            value={kpi ? formatTokens(kpi.total_tokens) : '—'}
            icon={<Coins size={18} aria-hidden="true" />}
            description={t('totalTokensDesc')}
          />
          <KPICard
            title="Active users"
            value={kpi ? kpi.active_users.toLocaleString() : '—'}
            icon={<Users size={18} aria-hidden="true" />}
            description="JWT sub / user claim"
          />
          <KPICard
            title={t('activeModels')}
            value={kpi ? kpi.active_models.toLocaleString() : '—'}
            icon={<Cpu size={18} aria-hidden="true" />}
            description={kpi ? t('activeModelsDesc') : t('fetchFailed')}
          />
        </div>
      </section>
    </div>
  );
}

async function TrendAndDistribution({ period }: { period: string }) {
  const t = await getTranslations('dashboard');
  const [analyticsResult, shareResult] = await Promise.allSettled([
    fetchAnalytics(period, 'model'),
    fetchModelShare(period, 'all'),
  ]);

  const analytics =
    analyticsResult.status === 'fulfilled' ? analyticsResult.value : { trends: [] };
  const initialShare =
    shareResult.status === 'fulfilled'
      ? shareResult.value
      : { period, team_id: 'all', total_cost_usd: 0, models: [] };

  return (
    <section className="space-y-3">
      <h2 className="px-1 text-xs font-bold uppercase tracking-[0.12em] text-muted-foreground">
        {t('trendAndDistribution')}
      </h2>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1.6fr_1fr]">
        <CostTrendCard trends={analytics.trends ?? []} />
        <ModelShareDonutClient initialData={initialShare} teams={[]} period={period} client="all" />
      </div>
    </section>
  );
}

async function UserRanking({ period }: { period: string }) {
  const t = await getTranslations('dashboard');
  const topUsers = await fetchTopUsers(period, 10).catch(() => []);
  const userRows: TopSpendRow[] = topUsers.map((u) => ({
    id: u.email,
    name: u.name || u.email,
    usedUsd: u.cost_usd,
    usagePct: null,
  }));

  return (
    <section className="space-y-3">
      <h2 className="px-1 text-xs font-bold uppercase tracking-[0.12em] text-muted-foreground">
        Top users
      </h2>
      <TopSpendTable
        title={t('topUserByCost')}
        subtitle="user × cost (UsageTable / SpendTable)"
        rows={userRows}
        accentVar="var(--chart-2)"
      />
    </section>
  );
}

async function PathDistribution({ period }: { period: string }) {
  const share = await fetchClientShare(period).catch(() => null);
  const data: ClientShareResponse = share ?? { period, total_cost_usd: 0, clients: [] };
  return (
    <section className="space-y-3">
      <h2 className="px-1 text-xs font-bold uppercase tracking-[0.12em] text-muted-foreground">
        API path share
      </h2>
      <div className="glass glass-hover rounded-apple p-5">
        <ClientShareDonutClient data={data} />
      </div>
    </section>
  );
}

export default async function DashboardPage({
  searchParams,
}: {
  searchParams: { period?: string };
}) {
  const { periods, latest } = await fetchAvailablePeriods();
  const requested = searchParams?.period;
  const period = requested && periods.includes(requested) ? requested : latest;
  const t = await getTranslations('dashboard');

  return (
    <div className="space-y-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-bold tracking-tight">{t('title')}</h1>
        <PeriodSelector periods={periods} current={period} />
      </div>

      <Suspense
        key={`kpi-${period}`}
        fallback={
          <div className="space-y-4">
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
              <SkeletonCard count={4} />
            </div>
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
              <SkeletonCard count={4} />
            </div>
          </div>
        }
      >
        <DashboardKPIs period={period} />
      </Suspense>

      <Suspense
        key={`trend-${period}`}
        fallback={<div className="glass h-72 animate-pulse rounded-apple" />}
      >
        <TrendAndDistribution period={period} />
      </Suspense>

      <Suspense
        key={`rank-${period}`}
        fallback={<div className="glass h-64 animate-pulse rounded-apple" />}
      >
        <UserRanking period={period} />
      </Suspense>

      <Suspense
        key={`path-${period}`}
        fallback={<div className="glass h-64 animate-pulse rounded-apple" />}
      >
        <PathDistribution period={period} />
      </Suspense>
    </div>
  );
}
