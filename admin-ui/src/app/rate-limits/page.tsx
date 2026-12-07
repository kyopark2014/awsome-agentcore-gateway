// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { Gauge, ShieldAlert, Users } from 'lucide-react';
import { fetchAvailablePeriods } from '@/lib/actions/dashboard';
import { fetchUserSpendList } from '@/lib/actions/users-spend';
import { UserSpendTable } from '@/components/users/UserSpendTable';
import { PeriodSelector } from '@/components/dashboard/PeriodSelector';
import { KPICard } from '@/components/common/KPICard';

function fmtUsd2(n: number): string {
  return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

async function LimitsBody({ period }: { period: string }) {
  const rows = await fetchUserSpendList(period).catch((err) => {
    console.error('[RateLimitsPage]', err);
    return [];
  });

  const configuredUsers = rows.filter(
    (r) => r.daily_cap_usd != null || r.monthly_cap_usd != null,
  ).length;
  const cappedMonthly = rows.reduce((s, r) => s + (r.monthly_cap_usd ?? 0), 0);
  const spentMonthly = rows.reduce((s, r) => s + r.monthly_spend_usd, 0);

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <KPICard
          title="Configured users"
          value={configuredUsers.toLocaleString()}
          icon={<Users size={18} aria-hidden="true" />}
          description="Users with daily/monthly caps in SpendTable"
        />
        <KPICard
          title="Monthly cap sum"
          value={fmtUsd2(cappedMonthly)}
          icon={<Gauge size={18} aria-hidden="true" />}
          description="Current configured monthly caps"
        />
        <KPICard
          title="Monthly spend"
          value={fmtUsd2(spentMonthly)}
          icon={<ShieldAlert size={18} aria-hidden="true" />}
          description="Used by REQUEST/RESPONSE interceptors"
        />
      </div>

      <div className="glass rounded-apple p-5 text-sm text-muted-foreground">
        D1 기준 limits 화면입니다. 현재는 사용자별 일/월 cap을 DynamoDB `SpendTable`
        에서 직접 관리합니다. 분당 RPM/TPM의 독립 편집 UI는 다음 단계에서
        추가하며, 지금은 interceptor 기반 예산 차단과 월간 사용량 원장이 우선입니다.
      </div>

      <UserSpendTable rows={rows} />
    </div>
  );
}

export default async function RateLimitsPage({
  searchParams,
}: {
  searchParams: { period?: string };
}) {
  const { periods, latest } = await fetchAvailablePeriods();
  const requested = searchParams?.period;
  const period = requested && periods.includes(requested) ? requested : latest;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Limits</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            AgentCore Gateway REQUEST interceptor가 참조하는 사용자 cap 구성입니다.
          </p>
        </div>
        <PeriodSelector periods={periods} current={period} />
      </div>

      <LimitsBody period={period} />
    </div>
  );
}
