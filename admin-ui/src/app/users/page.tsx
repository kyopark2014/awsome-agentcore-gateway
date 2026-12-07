// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { Suspense } from 'react';
import { fetchAvailablePeriods } from '@/lib/actions/dashboard';
import { fetchUserSpendList } from '@/lib/actions/users-spend';
import { UserSpendTable } from '@/components/users/UserSpendTable';
import { PeriodSelector } from '@/components/dashboard/PeriodSelector';

async function SpendBody({ period }: { period: string }) {
  const rows = await fetchUserSpendList(period).catch((err) => {
    console.error('[UsersPage]', err);
    return [];
  });
  return <UserSpendTable rows={rows} editableCaps={false} />;
}

export default async function UsersPage({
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
          <h1 className="text-2xl font-bold tracking-tight">Users</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            사용자별 사용량·cap 현황입니다. Cap 변경은 Rate Limits 메뉴에서 합니다.
          </p>
        </div>
        <PeriodSelector periods={periods} current={period} />
      </div>

      <Suspense
        key={period}
        fallback={<div className="glass h-48 animate-pulse rounded-apple" />}
      >
        <SpendBody period={period} />
      </Suspense>
    </div>
  );
}
