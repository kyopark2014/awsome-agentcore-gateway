'use server';

// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { revalidatePath } from 'next/cache';
import { z } from 'zod';
import { ModelCreateSchema, ModelDeactivateSchema } from '@/types/api';
import type { AwsPricePreviewResponse, AwsPriceSyncResponse } from '@/types/api';
import type { ActionResult } from './types';
import type { ModelListItem } from '@/types/entities';
import {
  getModel,
  listModels,
  putModel,
  setModelStatus,
} from '@/lib/models-store';

function toErrorMessage(err: unknown): string {
  if (err instanceof z.ZodError) {
    return err.issues[0]?.message ?? 'Validation error';
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'An unexpected error occurred';
}

export async function createModelAction(formData: unknown): Promise<ActionResult<void>> {
  const parsed = ModelCreateSchema.safeParse(formData);
  if (!parsed.success) {
    const fieldErrors: Record<string, string> = {};
    for (const issue of parsed.error.issues) {
      fieldErrors[issue.path.join('.')] = issue.message;
    }
    return { success: false, error: 'Validation failed', fieldErrors };
  }

  try {
    const d = parsed.data;
    const existing = await getModel(d.alias);
    if (existing) {
      return { success: false, error: `Alias already exists: ${d.alias}` };
    }
    await putModel({
      alias: d.alias,
      provider: d.provider.toUpperCase(),
      model_id: d.model_id,
      endpoint_url: d.endpoint_url || null,
      description: d.description || null,
      display_name: d.display_name || null,
      input_price_per_1k: d.input_price_per_1k,
      output_price_per_1k: d.output_price_per_1k,
      cache_creation_5m_price_per_1k: d.cache_creation_5m_price_per_1k,
      cache_creation_1h_price_per_1k: d.cache_creation_1h_price_per_1k,
      cache_read_price_per_1k: d.cache_read_price_per_1k,
      is_active: true,
    });
    revalidatePath('/models');
    return { success: true, data: undefined };
  } catch (err) {
    return { success: false, error: toErrorMessage(err) };
  }
}

export async function updateModelAction(
  alias: string,
  formData: unknown,
): Promise<ActionResult<void>> {
  if (!alias) {
    return { success: false, error: 'Model alias is required' };
  }
  const parsed = ModelCreateSchema.safeParse(formData);
  if (!parsed.success) {
    const fieldErrors: Record<string, string> = {};
    for (const issue of parsed.error.issues) {
      fieldErrors[issue.path.join('.')] = issue.message;
    }
    return { success: false, error: 'Validation failed', fieldErrors };
  }

  try {
    const d = parsed.data;
    const existing = await getModel(alias);
    await putModel({
      alias,
      provider: d.provider.toUpperCase(),
      model_id: d.model_id,
      endpoint_url: d.endpoint_url || null,
      description: d.description || null,
      display_name: d.display_name || null,
      input_price_per_1k: d.input_price_per_1k,
      output_price_per_1k: d.output_price_per_1k,
      cache_creation_5m_price_per_1k: d.cache_creation_5m_price_per_1k,
      cache_creation_1h_price_per_1k: d.cache_creation_1h_price_per_1k,
      cache_read_price_per_1k: d.cache_read_price_per_1k,
      is_active: existing?.is_active ?? true,
    });
    revalidatePath('/models');
    return { success: true, data: undefined };
  } catch (err) {
    return { success: false, error: toErrorMessage(err) };
  }
}

export async function deactivateModelAction(formData: unknown): Promise<ActionResult<void>> {
  const parsed = ModelDeactivateSchema.safeParse(formData);
  if (!parsed.success) {
    const fieldErrors: Record<string, string> = {};
    for (const issue of parsed.error.issues) {
      fieldErrors[issue.path.join('.')] = issue.message;
    }
    return { success: false, error: 'Validation failed', fieldErrors };
  }
  try {
    await setModelStatus(parsed.data.alias, false);
    revalidatePath('/models');
    return { success: true, data: undefined };
  } catch (err) {
    return { success: false, error: toErrorMessage(err) };
  }
}

export async function activateModelAction(alias: string): Promise<ActionResult<void>> {
  if (!alias) {
    return { success: false, error: 'Model alias is required' };
  }
  try {
    await setModelStatus(alias, true);
    revalidatePath('/models');
    return { success: true, data: undefined };
  } catch (err) {
    return { success: false, error: toErrorMessage(err) };
  }
}

export async function listActiveModelsAction(): Promise<ActionResult<ModelListItem[]>> {
  try {
    const models = (await listModels()).filter((m) => m.is_active);
    return { success: true, data: models };
  } catch (err) {
    return { success: false, error: toErrorMessage(err) };
  }
}

/** AWS Price List sync is out of scope for D1 (no admin-api). */
export async function previewAwsPricingAction(
  _regionCode = 'us-east-1',
): Promise<ActionResult<AwsPricePreviewResponse>> {
  return {
    success: false,
    error: 'AWS Price List sync is not available on AgentCore D1 dashboard.',
  };
}

export async function syncAwsPricingAction(
  _aliases: string[] = [],
  _regionCode = 'us-east-1',
): Promise<ActionResult<AwsPriceSyncResponse>> {
  return {
    success: false,
    error: 'AWS Price List sync is not available on AgentCore D1 dashboard.',
  };
}

export async function getTeamAllowedModelsAction(
  _teamId = '',
): Promise<ActionResult<{ team_id: string; model_aliases: string[] }>> {
  return { success: false, error: 'Team model ACL is out of scope for D1.' };
}

export async function setTeamAllowedModelsAction(
  _teamId = '',
  _modelAliases: string[] = [],
): Promise<ActionResult<{ team_id: string; model_aliases: string[] }>> {
  return { success: false, error: 'Team model ACL is out of scope for D1.' };
}

export async function clearTeamAllowedModelsAction(
  _teamId = '',
): Promise<ActionResult<{ team_id: string; model_aliases: string[] }>> {
  return { success: false, error: 'Team model ACL is out of scope for D1.' };
}
