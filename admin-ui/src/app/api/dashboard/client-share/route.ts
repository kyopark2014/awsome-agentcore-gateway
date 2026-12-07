// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { NextRequest, NextResponse } from 'next/server';
import { fetchClientShare } from '@/lib/actions/dashboard';

/** Returns provider share from api_path dialect (D1) using the client-share response shape. */
export async function GET(req: NextRequest) {
  const period = req.nextUrl.searchParams.get('period') ?? undefined;
  try {
    const data = await fetchClientShare(period);
    return NextResponse.json(data);
  } catch (err) {
    console.error('[api/dashboard/client-share]', err);
    return NextResponse.json({ error: 'path share 조회 실패' }, { status: 500 });
  }
}
