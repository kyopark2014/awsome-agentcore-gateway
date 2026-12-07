'use client';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';

/** Soft refresh the monitoring page every `intervalMs` (default 15s). */
export function MonitoringAutoRefresh({ intervalMs = 15_000 }: { intervalMs?: number }) {
  const router = useRouter();

  useEffect(() => {
    const id = window.setInterval(() => {
      router.refresh();
    }, intervalMs);
    return () => window.clearInterval(id);
  }, [router, intervalMs]);

  return (
    <p className="text-xs text-muted-foreground">
      UsageTable 기준 · 약 {Math.round(intervalMs / 1000)}초마다 자동 새로고침
    </p>
  );
}
