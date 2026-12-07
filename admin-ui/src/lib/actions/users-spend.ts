'use server';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { listSpendRows, listUsageForPeriod, type SpendRow } from '@/lib/ledger';
import { updateSpendCaps } from '@/lib/ddb';
import { resolveUserLabels } from '@/lib/cognito-directory';
import { currentCalendarMonth } from '@/lib/utils/period';
import { revalidatePath } from 'next/cache';

export interface UserSpendView extends SpendRow {
  period_cost_usd: number;
  period_requests: number;
  period_tokens: number;
  /** Cognito email (or username) when resolvable; else same as user_id. */
  display_name: string;
}

export async function fetchUserSpendList(period?: string): Promise<UserSpendView[]> {
  const p = period || currentCalendarMonth();
  const [spend, events] = await Promise.all([listSpendRows(), listUsageForPeriod(p)]);
  const byUser = new Map<string, { cost: number; requests: number; tokens: number }>();
  for (const e of events) {
    const cur = byUser.get(e.user_id) || { cost: 0, requests: 0, tokens: 0 };
    cur.cost += e.cost_usd;
    cur.requests += 1;
    cur.tokens += e.total_tokens;
    byUser.set(e.user_id, cur);
  }

  const userIds = new Set<string>([
    ...spend.map((s) => s.user_id),
    ...byUser.keys(),
  ]);

  const spendMap = new Map(spend.map((s) => [s.user_id, s]));
  // Prefer SpendTable.email (seeded at account create); Cognito ListUsers as fallback.
  const needCognito = Array.from(userIds).filter((id) => !spendMap.get(id)?.email);
  const labels = needCognito.length
    ? await resolveUserLabels(needCognito)
    : new Map<string, string>();

  return Array.from(userIds)
    .map((id) => {
      const s = spendMap.get(id) || {
        user_id: id,
        email: null,
        daily_spend_usd: 0,
        monthly_spend_usd: 0,
        daily_cap_usd: null,
        monthly_cap_usd: null,
        updated_at: null,
      };
      const u = byUser.get(id) || { cost: 0, requests: 0, tokens: 0 };
      return {
        ...s,
        period_cost_usd: u.cost || s.monthly_spend_usd,
        period_requests: u.requests,
        period_tokens: u.tokens,
        display_name: s.email || labels.get(id) || id,
      };
    })
    .sort((a, b) => b.period_cost_usd - a.period_cost_usd);
}

export async function updateUserCapsAction(formData: FormData): Promise<{ ok: boolean; error?: string }> {
  const userId = String(formData.get('user_id') || '').trim();
  if (!userId) return { ok: false, error: 'user_id required' };

  const dailyRaw = String(formData.get('daily_cap_usd') ?? '').trim();
  const monthlyRaw = String(formData.get('monthly_cap_usd') ?? '').trim();

  try {
    await updateSpendCaps(userId, {
      daily_cap_usd: dailyRaw === '' ? null : Number(dailyRaw),
      monthly_cap_usd: monthlyRaw === '' ? null : Number(monthlyRaw),
    });
    revalidatePath('/users');
    revalidatePath('/rate-limits');
    revalidatePath('/');
    return { ok: true };
  } catch (err) {
    console.error('[updateUserCapsAction]', err);
    return { ok: false, error: err instanceof Error ? err.message : 'update failed' };
  }
}
