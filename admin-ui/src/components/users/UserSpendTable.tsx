'use client';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { useTransition } from 'react';
import { updateUserCapsAction } from '@/lib/actions/users-spend';
import type { UserSpendView } from '@/lib/actions/users-spend';

function fmtUsd(n: number): string {
  return `$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`;
}

function fmtTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

interface Props {
  rows: UserSpendView[];
  /** When true (Rate Limits), show editable daily/monthly cap inputs. Users page stays read-only. */
  editableCaps?: boolean;
}

export function UserSpendTable({ rows, editableCaps = false }: Props) {
  const [pending, startTransition] = useTransition();

  if (rows.length === 0) {
    return (
      <div className="glass rounded-apple p-8 text-center text-sm text-muted-foreground">
        아직 사용량 데이터가 없습니다. Gateway로 inference를 호출하면 여기에 표시됩니다.
      </div>
    );
  }

  return (
    <div className="glass overflow-hidden rounded-apple">
      <table className="w-full text-sm">
        <thead className="border-b border-border bg-muted/40 text-left text-xs uppercase tracking-wide text-muted-foreground">
          <tr>
            <th className="px-4 py-3 font-semibold">User</th>
            <th className="px-4 py-3 font-semibold">Period cost</th>
            <th className="px-4 py-3 font-semibold">Requests</th>
            <th className="px-4 py-3 font-semibold">Tokens</th>
            <th className="px-4 py-3 font-semibold">Daily spend / cap</th>
            <th className="px-4 py-3 font-semibold">Monthly spend / cap</th>
            {editableCaps ? <th className="px-4 py-3 font-semibold">Caps</th> : null}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.user_id} className="border-b border-border/60 last:border-0">
              <td className="px-4 py-3">
                <div className="text-sm font-medium text-foreground">{r.display_name}</div>
                {r.display_name !== r.user_id ? (
                  <div className="mt-0.5 font-mono text-[10px] text-muted-foreground">{r.user_id}</div>
                ) : null}
              </td>
              <td className="px-4 py-3">{fmtUsd(r.period_cost_usd)}</td>
              <td className="px-4 py-3">{r.period_requests.toLocaleString()}</td>
              <td className="px-4 py-3">{fmtTokens(r.period_tokens)}</td>
              <td className="px-4 py-3">
                {fmtUsd(r.daily_spend_usd)}
                <span className="text-muted-foreground">
                  {' '}
                  / {r.daily_cap_usd == null ? '—' : fmtUsd(r.daily_cap_usd)}
                </span>
              </td>
              <td className="px-4 py-3">
                {fmtUsd(r.monthly_spend_usd)}
                <span className="text-muted-foreground">
                  {' '}
                  / {r.monthly_cap_usd == null ? '—' : fmtUsd(r.monthly_cap_usd)}
                </span>
              </td>
              {editableCaps ? (
                <td className="px-4 py-3">
                  <form
                    className="flex flex-wrap items-end gap-2"
                    action={(fd) => {
                      startTransition(async () => {
                        await updateUserCapsAction(fd);
                      });
                    }}
                  >
                    <input type="hidden" name="user_id" value={r.user_id} />
                    <label className="flex flex-col gap-0.5 text-[10px] text-muted-foreground">
                      daily
                      <input
                        name="daily_cap_usd"
                        type="number"
                        step="0.01"
                        min="0"
                        defaultValue={r.daily_cap_usd ?? ''}
                        className="w-20 rounded border border-border bg-background px-2 py-1 text-xs"
                      />
                    </label>
                    <label className="flex flex-col gap-0.5 text-[10px] text-muted-foreground">
                      monthly
                      <input
                        name="monthly_cap_usd"
                        type="number"
                        step="0.01"
                        min="0"
                        defaultValue={r.monthly_cap_usd ?? ''}
                        className="w-24 rounded border border-border bg-background px-2 py-1 text-xs"
                      />
                    </label>
                    <button
                      type="submit"
                      disabled={pending}
                      className="rounded bg-primary px-2 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50"
                    >
                      Save
                    </button>
                  </form>
                </td>
              ) : null}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
