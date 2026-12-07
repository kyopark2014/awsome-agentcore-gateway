// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

/**
 * Runtime config for D1 dashboard (ECS injects APP_CONFIG_JSON).
 */

export interface AppConfig {
  region: string;
  spend_table: string;
  usage_table: string;
  context_table?: string;
  models_table?: string;
  gateway_url?: string;
  inference_base_url?: string;
  project_name?: string;
  daily_budget_usd?: number;
  monthly_budget_usd?: number;
  /** Cognito pool for resolving SpendTable USER#sub → email. */
  cognito_user_pool_id?: string;
  cognito_region?: string;
}

let cached: AppConfig | null = null;

export function getAppConfig(): AppConfig {
  if (cached) return cached;

  const raw = process.env.APP_CONFIG_JSON;
  if (raw) {
    try {
      const parsed = JSON.parse(raw) as Partial<AppConfig>;
      cached = {
        region: parsed.region || process.env.AWS_REGION || 'us-west-2',
        spend_table: parsed.spend_table || process.env.SPEND_TABLE || '',
        usage_table: parsed.usage_table || process.env.USAGE_TABLE || '',
        context_table: parsed.context_table,
        models_table: parsed.models_table || process.env.MODELS_TABLE || '',
        gateway_url: parsed.gateway_url,
        inference_base_url: parsed.inference_base_url,
        project_name: parsed.project_name,
        daily_budget_usd: parsed.daily_budget_usd ?? Number(process.env.DAILY_BUDGET_USD || 500),
        monthly_budget_usd:
          parsed.monthly_budget_usd ?? Number(process.env.MONTHLY_BUDGET_USD || 5000),
        cognito_user_pool_id:
          parsed.cognito_user_pool_id || process.env.COGNITO_USER_POOL_ID || '',
        cognito_region: parsed.cognito_region || process.env.COGNITO_REGION || '',
      };
      return cached;
    } catch (err) {
      console.error('[getAppConfig] APP_CONFIG_JSON parse failed', err);
    }
  }

  cached = {
    region: process.env.AWS_REGION || process.env.AWS_DEFAULT_REGION || 'us-west-2',
    spend_table: process.env.SPEND_TABLE || '',
    usage_table: process.env.USAGE_TABLE || '',
    models_table: process.env.MODELS_TABLE || '',
    daily_budget_usd: Number(process.env.DAILY_BUDGET_USD || 500),
    monthly_budget_usd: Number(process.env.MONTHLY_BUDGET_USD || 5000),
    cognito_user_pool_id: process.env.COGNITO_USER_POOL_ID || '',
    cognito_region: process.env.COGNITO_REGION || '',
  };
  return cached;
}
