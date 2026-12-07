// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { NextRequest, NextResponse } from 'next/server';
import { fetchModelShare } from '@/lib/actions/dashboard';

export async function GET(req: NextRequest) {
  const sp = req.nextUrl.searchParams;
  const period = sp.get('period') ?? undefined;
  const teamId = sp.get('team_id') ?? 'all';
  const client = sp.get('client') ?? undefined;

  try {
    const data = await fetchModelShare(period, teamId, client ?? undefined);
    return NextResponse.json(data);
  } catch (err) {
    console.error('[api/dashboard/model-share]', err);
    return NextResponse.json(
      { error: '모델별 비용 점유율 조회 실패' },
      { status: 500 },
    );
  }
}
