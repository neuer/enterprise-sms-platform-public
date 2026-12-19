import { adminStepUpHeaders } from "./adminStepUp"
import { apiRequest } from "./client"
import type { components, paths } from "./types.gen"

export type FrequencyOverride = components["schemas"]["FrequencyOverride"]

const frequencyOverrideKeys = new Set<keyof FrequencyOverride>([
  "verify_per_minute",
  "verify_per_day",
  "market_per_day",
])

export function parseFrequencyOverride(input: string): FrequencyOverride | null {
  if (!input.trim()) return null
  const parsed = JSON.parse(input) as unknown
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("频控覆盖必须是 JSON 对象")
  }
  const entries = Object.entries(parsed as Record<string, unknown>)
  if (entries.some(([key]) => !frequencyOverrideKeys.has(key as keyof FrequencyOverride))) {
    throw new Error("频控覆盖包含未支持的配置键")
  }
  if (entries.some(([, value]) => !Number.isInteger(value) || Number(value) < 1)) {
    throw new Error("频控覆盖值必须是正整数")
  }
  return Object.fromEntries(entries) as FrequencyOverride
}

type AppRecord = components["schemas"]["App"]
type AppUpdate = paths["/api/v1/web/admin/apps/{id}"]["put"]["requestBody"]["content"]["application/json"]

// 页面按运行时响应读取全部字段，只有迁移标志允许缺省，不能作为可写字段。
export type ManagedApp = Required<Omit<AppRecord, "catalog_unrestricted_source">> & {
  catalog_unrestricted_source?: boolean
}

// 表单总是提交完整配置。名称只在新建时必填，状态可省略。
export type AppPayload = Required<Omit<AppUpdate, "status">> & Pick<AppUpdate, "status"> & { name?: string }

const MAX_RECIPIENTS_PER_REQUEST = 10_000

export function estimateWorstCaseCapacity(input: {
  rate_limit_per_min: number
  recipient_limit_per_min: number
  segment_limit_per_min: number
  daily_quota: number
}): { recipientsPerMin: number; segmentsPerMin: number; dailySegments: number | null } {
  return {
    recipientsPerMin: Math.min(input.recipient_limit_per_min, input.rate_limit_per_min * MAX_RECIPIENTS_PER_REQUEST),
    segmentsPerMin: input.segment_limit_per_min,
    dailySegments: input.daily_quota > 0 ? input.daily_quota : null,
  }
}

export const listApps = (signal?: AbortSignal) => apiRequest<ManagedApp[]>("/admin/apps", { method: "GET", signal })

export const getApp = (id: number) => apiRequest<ManagedApp>(`/admin/apps/${id}`, { method: "GET" })

export interface AppWriteAuthorization {
  token: string
  expectedUpdatedAt: string
}

function writeHeaders(authorization: AppWriteAuthorization): Record<string, string> {
  return { ...adminStepUpHeaders(authorization.token), "X-App-Revision": authorization.expectedUpdatedAt }
}

export const createApp = (payload: AppPayload & { name: string }, token: string) =>
  apiRequest<{ id: number; api_key: string; callback_secret: string | null }>("/admin/apps", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...adminStepUpHeaders(token) },
    body: JSON.stringify(payload),
  })

export const updateApp = (id: number, payload: AppPayload, authorization: AppWriteAuthorization) =>
  apiRequest<ManagedApp>(`/admin/apps/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json", ...writeHeaders(authorization) },
    body: JSON.stringify(payload),
  })

export const disableApp = (id: number, authorization: AppWriteAuthorization) =>
  apiRequest<void>(`/admin/apps/${id}`, { method: "DELETE", headers: writeHeaders(authorization) })

export const rotateAppKey = (id: number, authorization: AppWriteAuthorization) =>
  apiRequest<{ api_key: string; old_key_expires_at: string }>(`/admin/apps/${id}/rotate-key`, {
    method: "POST",
    headers: writeHeaders(authorization),
  })

export const revokeOldAppKey = (id: number, authorization: AppWriteAuthorization) =>
  apiRequest<void>(`/admin/apps/${id}/revoke-old-key`, { method: "POST", headers: writeHeaders(authorization) })

export const rotateCallbackSecret = (id: number, authorization: AppWriteAuthorization) =>
  apiRequest<{ callback_secret: string }>(`/admin/apps/${id}/rotate-callback-secret`, {
    method: "POST",
    headers: writeHeaders(authorization),
  })
