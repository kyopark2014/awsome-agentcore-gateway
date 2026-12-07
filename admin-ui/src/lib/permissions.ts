// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import type { PagePermissionMap } from '@/types/api';
import { UserRole } from '@/types/enums';

/**
 * D1 page permissions — Overview / Users / Models / Limits.
 * Team governance, VK keys, chat, monitoring, apps are out of scope.
 */
export const PAGE_PERMISSIONS: PagePermissionMap = {
  '/': [UserRole.ADMIN, UserRole.TEAM_LEADER],
  '/users': [UserRole.ADMIN],
  '/models': [UserRole.ADMIN],
  '/rate-limits': [UserRole.ADMIN],
};
