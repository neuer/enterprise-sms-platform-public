import { PASSWORD_AUTH_REQUEST_TIMEOUT_MS } from "./auth"
import { apiRequest } from "./client"
import type { components } from "./types.gen"

type StepUpRequest = components["schemas"]["AdminStepUpRequest"]
export type AdminOperation = StepUpRequest["operation"]
export type AdminIntent = Pick<StepUpRequest, "operation" | "target_id" | "parameters">

export async function issueAdminStepUp(intent: AdminIntent, password: string): Promise<string> {
  const result = await apiRequest<components["schemas"]["AdminStepUpResponse"]>(
    "/admin/step-up",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...intent, password }),
    },
    PASSWORD_AUTH_REQUEST_TIMEOUT_MS,
  )
  return result.token
}
export function adminStepUpHeaders(token?: string): Record<string, string> {
  return token ? { "X-Admin-Step-Up": token } : {}
}
