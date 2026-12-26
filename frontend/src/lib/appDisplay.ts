import type { ManagedApp } from "../api/apps"
import { CATEGORY_LABELS } from "./labels"

/** 停用后保留的前缀只用于提示轮换，旧 Key 是否可作废仍由服务端返回的宽限信息决定。 */
export function showRotationHint(app: ManagedApp): boolean {
  return app.status === 1 && app.api_key_prefix === "revoked0" && !app.old_key_prefix
}

/** 按到期时刻推导展示值和下次变化的延迟。实际密钥校验由服务端执行。 */
export function oldKeyGrace(app: ManagedApp, now = Date.now()): { hours: number; nextMs: number } | null {
  if (app.status !== 1 || !app.old_key_prefix || !app.old_key_expires_at) return null
  const ms = Date.parse(app.old_key_expires_at) - now
  if (!Number.isFinite(ms) || ms <= 0) return null
  const hour = 3_600_000
  return { hours: Math.floor((ms - 1) / hour) + 1, nextMs: ((ms - 1) % hour) + 1 }
}

/** 回调列只展示 host+path，完整 URL 收进 title。 */
export function callbackDisplay(url: string): string {
  try {
    const parsed = new URL(url)
    return `${parsed.host}${parsed.pathname === "/" ? "" : parsed.pathname}`
  } catch {
    return url
  }
}

export function categoriesText(app: ManagedApp): string {
  return app.allowed_categories.map((category) => CATEGORY_LABELS[category]).join(" · ") || "无发送权限"
}

export function freqOverrideText(app: ManagedApp): string {
  const override = app.freq_override
  if (!override) return "未覆盖"
  const parts: string[] = []
  if (override.verify_per_minute) parts.push(`验证码 ${override.verify_per_minute}/分`)
  if (override.verify_per_day) parts.push(`验证码 ${override.verify_per_day}/日`)
  return parts.join(" · ") || "未覆盖"
}

/** 配额占用百分比；配额 0（不限量）或用量不可用（consumed 为 null）时不渲染进度条。 */
export function quotaPercent(consumed: number | null, dailyQuota: number): number | null {
  if (consumed === null || dailyQuota <= 0) return null
  return Math.min(100, (consumed / dailyQuota) * 100)
}

/** 进度条色阶：>80% 琥珀、≥100% 朱红，其余 verdi。 */
export function quotaTone(percent: number | null): "" | "warn" | "over" {
  if (percent === null) return ""
  if (percent >= 100) return "over"
  if (percent > 80) return "warn"
  return ""
}
