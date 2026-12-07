// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { SkeletonCard } from '@/components/common/SkeletonCard';
import { SkeletonTable } from '@/components/common/SkeletonTable';

export default function Loading() {
  return (
    <div className="space-y-6">
      <SkeletonCard count={3} />
      <div className="glass rounded-apple p-5">
        <div className="h-4 w-2/3 animate-pulse rounded bg-muted" />
      </div>
      <SkeletonTable rows={8} columns={7} />
    </div>
  );
}
