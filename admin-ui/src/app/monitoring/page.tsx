// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { Suspense } from 'react';
import { getTranslations } from 'next-intl/server';
import { SkeletonCard } from '@/components/common/SkeletonCard';
import {
  fetchMonitoringOverview,
  fetchMonitoringModels,
  fetchMonitoringEvents,
  fetchMonitoringUsers,
} from '@/lib/actions/monitoring';
import { MonitoringOverview } from '@/components/monitoring/MonitoringOverview';
import { ModelHealthTable } from '@/components/monitoring/ModelHealthTable';
import { UserTopTable } from '@/components/monitoring/UserTopTable';
import { EventLog } from '@/components/monitoring/EventLog';
import { MonitoringAutoRefresh } from '@/components/monitoring/MonitoringAutoRefresh';
import { RegisterScreenContext } from '@/components/chat/RegisterScreenContext';

async function OverviewSection() {
  const data = await fetchMonitoringOverview();
  return (
    <>
      <RegisterScreenContext
        page="실시간 모니터링"
        period="최근 1시간"
        data={{ last_1h: data.last_1h, active_models: data.active_models }}
      />
      <MonitoringOverview data={data} />
    </>
  );
}

async function ModelsSection() {
  const data = await fetchMonitoringModels();
  return <ModelHealthTable data={data} />;
}

async function UsersSection() {
  const data = await fetchMonitoringUsers(10);
  return <UserTopTable data={data} />;
}

async function EventsSection() {
  const data = await fetchMonitoringEvents();
  return <EventLog data={data} />;
}

export default async function MonitoringPage() {
  const t = await getTranslations('monitoring');
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <h1 className="text-2xl font-bold">{t('title')}</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            UsageTable 기반 최근 1시간 집계 · Event Log는 24시간
          </p>
        </div>
        <MonitoringAutoRefresh intervalMs={15_000} />
      </div>

      <Suspense fallback={<SkeletonCard count={6} />}>
        <OverviewSection />
      </Suspense>

      <Suspense fallback={<SkeletonCard count={1} />}>
        <ModelsSection />
      </Suspense>

      <Suspense fallback={<SkeletonCard count={1} />}>
        <UsersSection />
      </Suspense>

      <Suspense fallback={<SkeletonCard count={1} />}>
        <EventsSection />
      </Suspense>
    </div>
  );
}
