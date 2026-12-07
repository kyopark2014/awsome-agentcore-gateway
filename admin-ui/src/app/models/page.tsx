// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { getTranslations } from 'next-intl/server';
import { listModels } from '@/lib/models-store';
import { ModelsTable } from '@/components/models/ModelsTable';
import { CreateModelButton } from '@/components/models/CreateModelButton';

export default async function ModelsPage() {
  const t = await getTranslations('models');
  const models = await listModels().catch((err) => {
    console.error('[ModelsPage]', err);
    return [];
  });

  return (
    <div className="space-y-8">
      <div>
        <div className="flex items-center justify-between mb-2">
          <h1 className="text-2xl font-bold">{t('title')}</h1>
          <CreateModelButton accounts={[]} models={models} />
        </div>
        <p className="mb-6 text-sm text-muted-foreground">
          federated와 동일한 짧은 alias(`claude-sonnet-5` 등)를 등록합니다. ACTIVE 모델만
          `/v1/models` 와 Cowork 피커에 노출되며, 요청 시 Bedrock provider_model_id 로
          라우팅됩니다.
        </p>
        <ModelsTable models={models} accounts={[]} />
      </div>
    </div>
  );
}
