// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * Map Gateway API path → model provider (dialect), per README:
 *   /v1/messages              → Anthropic
 *   /v1/responses             → OpenAI
 *   /v1/chat/completions      → OpenAI
 *   /model/{model}/invoke     → Bedrock
 */

export type ModelProvider = 'Anthropic' | 'OpenAI' | 'Bedrock' | 'Other';

export function normalizeApiPath(apiPath: string): string {
  let p = (apiPath || '').trim();
  if (!p) return '';
  // Strip optional /inference prefix and query/hash.
  p = p.split('?')[0].split('#')[0];
  if (p.startsWith('/inference/')) p = p.slice('/inference'.length);
  if (!p.startsWith('/')) p = `/${p}`;
  return p;
}

export function providerFromApiPath(apiPath: string): ModelProvider {
  const p = normalizeApiPath(apiPath).toLowerCase();
  if (!p || p === '/unknown' || p === 'unknown') return 'Other';

  if (p === '/v1/messages' || p.startsWith('/v1/messages/')) return 'Anthropic';
  if (p === '/v1/responses' || p.startsWith('/v1/responses/')) return 'OpenAI';
  if (p === '/v1/chat/completions' || p.startsWith('/v1/chat/completions/')) return 'OpenAI';
  // Bedrock InvokeModel: /model/{id}/invoke or .../invoke-with-response-stream
  if (p.startsWith('/model/') && (p.includes('/invoke') || p.endsWith('/invoke'))) {
    return 'Bedrock';
  }
  return 'Other';
}
