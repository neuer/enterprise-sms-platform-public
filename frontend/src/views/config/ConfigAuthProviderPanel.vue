<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"

import {
  activateAuthProvider,
  disableAuthProvider,
  getAuthProvider,
  listAuthProviderRoleMappings,
  replaceAuthProviderRoleMappings,
  saveAuthProviderDraft,
  testAuthProvider,
  type AuthProviderAdmin,
  type ExternalRoleMapping,
  type ExternalRoleMappingUpdate,
  type LdapProviderConfig,
} from "../../api/admin"
import LoadErrorAlert from "../../components/LoadErrorAlert.vue"
import type { AdminStepUpController } from "../../composables/useAdminStepUp"
import { useLatestRead } from "../../composables/useLatestRead"
import { isSessionAbortError, useSessionOriginGuard } from "../../composables/useSessionGenerationGuard"
import { exceedsCodePoints } from "../../lib/codePoints"
import { useConfirmActions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { ROLE_LABELS } from "../../lib/labels"

const props = defineProps<{
  adminStepUp: AdminStepUpController
  visible: boolean
}>()

const { confirmAction, confirmAuditedAction } = useConfirmActions()
const captureOrigin = useSessionOriginGuard()
const providerRead = useLatestRead()

const adProvider = ref<AuthProviderAdmin | null>(null)
const providerLoading = ref(false)
const providerSaving = ref(false)
const testing = ref(false)
const providerError = ref("")
const providerDirty = ref(false)
const advancedOpen = ref(false)
const disabledPreserved = ref(false)
const mappingsSaving = ref(false)

/** 可编辑行附本地自增 key：行可增删，index 作 key 会让 el-input 状态串行复用错位。 */
interface EditableRoleMapping extends ExternalRoleMapping {
  rowKey: number
}
let roleMappingKeySeq = 0
const roleMappings = ref<EditableRoleMapping[]>([])
const roleMappingsRevision = ref("")
const adForm = reactive<LdapProviderConfig>({
  server: "",
  base_dn: "",
  bind_dn: "",
  user_search_filter: "(sAMAccountName={username})",
  username_attribute: "sAMAccountName",
  display_name_attribute: "displayName",
  dept_attribute: "department",
  subject_attribute: "objectGUID",
  group_attribute: "memberOf",
  connect_timeout_s: 5,
  receive_timeout_s: 8,
})

const currentDraftTested = computed(
  () =>
    !providerDirty.value &&
    adProvider.value !== null &&
    adProvider.value.tested_version === adProvider.value.draft_version &&
    adProvider.value.last_test_status?.toLowerCase() === "success",
)

const canActivateProvider = computed(
  () =>
    currentDraftTested.value &&
    adProvider.value !== null &&
    (!adProvider.value.enabled || adProvider.value.active_version !== adProvider.value.draft_version),
)

let editGeneration = 0

function hydrateProvider(provider: AuthProviderAdmin): void {
  editGeneration += 1
  adProvider.value = provider
  Object.assign(adForm, provider.draft_config)
  providerDirty.value = false
}

async function loadProvider(): Promise<void> {
  const signal = providerRead.start()
  providerLoading.value = true
  providerError.value = ""
  try {
    const [provider, mappings] = await Promise.all([
      getAuthProvider("ad", signal),
      listAuthProviderRoleMappings("ad", signal),
    ])
    if (signal.aborted) return
    hydrateProvider(provider)
    roleMappingsRevision.value = mappings.revision
    roleMappings.value = mappings.mappings.map((item) => ({ ...item, rowKey: ++roleMappingKeySeq }))
  } catch (error) {
    if (signal.aborted || isSessionAbortError(error)) return
    providerError.value = errorText(error, "认证源配置加载失败")
  } finally {
    if (!signal.aborted) providerLoading.value = false
  }
}

function markProviderDirty(): void {
  editGeneration += 1
  providerDirty.value = true
  disabledPreserved.value = false
}

function providerDraft(): LdapProviderConfig {
  return {
    server: adForm.server.trim(),
    base_dn: adForm.base_dn.trim(),
    bind_dn: adForm.bind_dn.trim(),
    user_search_filter: adForm.user_search_filter.trim(),
    username_attribute: adForm.username_attribute.trim(),
    display_name_attribute: adForm.display_name_attribute.trim(),
    dept_attribute: adForm.dept_attribute.trim(),
    subject_attribute: adForm.subject_attribute.trim(),
    group_attribute: adForm.group_attribute.trim(),
    connect_timeout_s: Number(adForm.connect_timeout_s),
    receive_timeout_s: Number(adForm.receive_timeout_s),
  }
}

async function saveProviderDraft(): Promise<void> {
  if (providerSaving.value || testing.value) return
  const isCurrent = captureOrigin()
  providerSaving.value = true
  try {
    const config = providerDraft()
    const saved = await props.adminStepUp.run(
      { operation: "provider_save_draft", target_id: "ad", parameters: { config } },
      "修改 AD 认证源配置",
      (token) => saveAuthProviderDraft("ad", config, token),
    )
    if (!saved || !isCurrent()) return
    hydrateProvider(saved)
    disabledPreserved.value = false
    ElMessage.success("AD 配置草稿已保存，请测试当前版本 · 本次操作已记入审计")
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "AD 配置草稿保存失败"))
  } finally {
    providerSaving.value = false
  }
}

async function runProviderTest(): Promise<void> {
  if (testing.value || providerSaving.value) return
  const isCurrent = captureOrigin()
  const testedGeneration = editGeneration
  testing.value = true
  try {
    const result = await testAuthProvider("ad")
    if (!isCurrent() || editGeneration !== testedGeneration || providerDirty.value) return
    const latest = await getAuthProvider("ad")
    if (!isCurrent() || editGeneration !== testedGeneration || providerDirty.value) return
    hydrateProvider(latest)
    if (result.success) {
      ElMessage.success("AD 当前草稿连接测试通过")
    } else {
      ElMessage.error(`连接测试失败：${result.result_code}`)
    }
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "AD 连接测试失败"))
  } finally {
    testing.value = false
  }
}

async function activateProvider(): Promise<void> {
  if (providerSaving.value || testing.value) return
  const isCurrent = captureOrigin()
  providerSaving.value = true
  try {
    if (!adProvider.value) return
    const saved = await props.adminStepUp.run(
      {
        operation: "provider_enable_disable",
        target_id: "ad",
        parameters: { enabled: true, draft_version: adProvider.value.draft_version },
      },
      "变更 AD 认证源启用状态",
      (token) => activateAuthProvider("ad", token),
    )
    if (!saved || !isCurrent()) return
    hydrateProvider(saved)
    disabledPreserved.value = false
    ElMessage.success("AD 认证源已启用 · 本次操作已记入审计")
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "AD 认证源启用失败"))
  } finally {
    providerSaving.value = false
  }
}

async function disableProvider(): Promise<void> {
  if (providerSaving.value || testing.value) return
  const provider = adProvider.value
  if (!provider) return
  const isCurrent = captureOrigin()
  if (
    !(await confirmAuditedAction({
      title: "确认停用 AD",
      isCurrent: () => adProvider.value === provider,
      body: "停用后登录页不再显示 AD，已有 AD 会话也将在后续认证校验时失效，无法继续访问或刷新；草稿、生效配置与角色映射继续保留，可随时重新测试并启用。",
      auditNote: "停用行为与操作人将写入审计日志。",
      confirmText: "停用 AD",
    }))
  )
    return
  try {
    providerSaving.value = true
    if (!adProvider.value || !isCurrent()) return
    const saved = await props.adminStepUp.run(
      {
        operation: "provider_enable_disable",
        target_id: "ad",
        parameters: { enabled: false, draft_version: provider.draft_version },
      },
      "变更 AD 认证源启用状态",
      (token) => disableAuthProvider("ad", token),
    )
    if (!saved || !isCurrent()) return
    hydrateProvider(saved)
    disabledPreserved.value = true
    ElMessage.success("AD 已停用，配置与角色映射均已保留 · 本次操作已记入审计")
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "AD 认证源停用失败"))
  } finally {
    providerSaving.value = false
  }
}

function addRoleMapping(): void {
  if (mappingsSaving.value) return
  roleMappings.value.push({ external_group: "", role: "viewer", dept: "", rowKey: ++roleMappingKeySeq })
}

function removeRoleMapping(index: number): void {
  if (mappingsSaving.value) return
  roleMappings.value.splice(index, 1)
}

async function reloadRoleMappings(): Promise<void> {
  if (mappingsSaving.value) return
  const isCurrent = captureOrigin()
  if (!(await confirmAction({ title: "重新加载角色映射", body: "将丢弃本页未保存的映射草稿，读取最新映射。" }))) return
  mappingsSaving.value = true
  try {
    const result = await listAuthProviderRoleMappings("ad")
    if (!isCurrent()) return
    roleMappingsRevision.value = result.revision
    roleMappings.value = result.mappings.map((item) => ({ ...item, rowKey: ++roleMappingKeySeq }))
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "角色映射加载失败"))
  } finally {
    mappingsSaving.value = false
  }
}

const EMBEDDED_PHONE_RE = /(?:^|\P{Nd})1\p{Nd}{10}(?:\P{Nd}|$)/u

/** 二次认证前本地预检角色映射草稿，避免无效输入消耗一次性 Step-Up 令牌。 */
function validateRoleMappings(items: EditableRoleMapping[]): ExternalRoleMappingUpdate[] | string {
  if (items.length > 100) return "目录组角色映射不能超过 100 条"
  const seenGroups = new Set<string>()
  const normalized: ExternalRoleMappingUpdate[] = []
  for (let index = 0; index < items.length; index += 1) {
    const item = items[index]
    const external_group = item.external_group.trim()
    const dept = item.dept?.trim() || ""
    const rowLabel = `第 ${index + 1} 条角色映射`
    if (!external_group) return `${rowLabel}的目录组不能为空`
    if (exceedsCodePoints(external_group, 255)) return `${rowLabel}的目录组长度不能超过 255 个字符`
    if (EMBEDDED_PHONE_RE.test(external_group)) return `${rowLabel}的目录组不得包含手机号`
    const groupKey = external_group.toLowerCase()
    if (seenGroups.has(groupKey)) return `目录组「${external_group}」存在重复映射（不区分大小写）`
    seenGroups.add(groupKey)
    if (!dept) return `${rowLabel}的授权部门不能为空`
    if (exceedsCodePoints(dept, 128)) return `${rowLabel}的授权部门长度不能超过 128 个字符`
    if (EMBEDDED_PHONE_RE.test(dept)) return `${rowLabel}的授权部门不得包含手机号`
    normalized.push({ external_group, role: item.role, dept })
  }
  return normalized
}

async function saveRoleMappings(): Promise<void> {
  if (mappingsSaving.value || !roleMappingsRevision.value) return
  const mappings = validateRoleMappings(roleMappings.value)
  if (typeof mappings === "string") {
    ElMessage.error(mappings)
    return
  }
  const isCurrent = captureOrigin()
  mappingsSaving.value = true
  try {
    const expectedRevision = roleMappingsRevision.value
    const result = await props.adminStepUp.run(
      {
        operation: "provider_role_mapping_change",
        target_id: "ad",
        parameters: { mappings, expected_revision: expectedRevision },
      },
      "替换 AD 目录组角色映射",
      (token) => replaceAuthProviderRoleMappings("ad", mappings, expectedRevision, token),
    )
    if (!result || !isCurrent()) return
    roleMappingsRevision.value = result.revision
    roleMappings.value = result.mappings.map((item) => ({ ...item, rowKey: ++roleMappingKeySeq }))
    ElMessage.success("AD 目录组角色映射已更新 · 本次操作已记入审计")
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "角色映射保存失败"))
  } finally {
    mappingsSaving.value = false
  }
}

onMounted(() => {
  void loadProvider()
})
</script>

<template>
  <section
    v-show="visible"
    id="config-panel-providers"
    v-loading="providerLoading"
    class="provider-panel"
    role="tabpanel"
    aria-labelledby="config-tab-providers"
  >
    <header class="provider-panel-head">
      <div><p class="eyebrow">AUTHENTICATION SOURCES</p><strong>认证源</strong></div>
      <span>登录时由用户明确选择，不自动回退</span>
    </header>

    <LoadErrorAlert :message="providerError" @retry="loadProvider" />

    <article data-testid="local-provider" class="provider-local-row">
      <div class="provider-mark local">LOCAL</div>
      <div><strong>本地账号</strong><p>管理员创建和维护；临时密码首次登录必须修改。</p></div>
      <div class="provider-fixed-state"><el-tag type="success">始终启用</el-tag><small>系统内置，不可修改</small></div>
    </article>

    <article v-if="adProvider" class="provider-ad-workbench">
      <header class="provider-ad-header">
        <div class="provider-mark ad">AD</div>
        <div>
          <strong>{{ adProvider.name }}</strong>
          <p>{{ adProvider.enabled ? "AD 当前已启用" : "AD 当前已停用" }}</p>
        </div>
        <div class="provider-version-state">
          <span>草稿版本 v{{ adProvider.draft_version }}</span>
          <span v-if="adProvider.active_version !== null">生效版本 v{{ adProvider.active_version }}</span>
          <span v-else>尚无生效版本</span>
        </div>
      </header>

      <div class="provider-readiness">
        <span :class="{ ready: adProvider.bind_secret_available }"
          ><i></i>Bind Secret {{ adProvider.bind_secret_available ? "已就绪" : "未就绪" }}</span
        >
        <span :class="{ ready: adProvider.ca_available }"
          ><i></i>CA 证书{{ adProvider.ca_available ? "已就绪" : "未就绪" }}</span
        >
        <span v-if="providerDirty" class="stale"><i></i>配置已修改，需保存并重新测试</span>
        <span v-else-if="currentDraftTested" class="ready"><i></i>当前草稿测试通过</span>
        <span v-else-if="adProvider.last_test_status" class="stale"
          ><i></i>当前草稿尚未通过测试 · {{ adProvider.last_test_status }}</span
        >
        <span v-else class="stale"><i></i>当前草稿尚未通过测试</span>
      </div>
      <p v-if="disabledPreserved" class="provider-preserved">配置与角色映射均已保留，可随时重新测试并启用。</p>

      <el-form
        class="provider-form"
        :disabled="testing || providerSaving"
        label-position="top"
        @submit.prevent="saveProviderDraft"
      >
        <div class="provider-field-grid">
          <el-form-item label="LDAP 服务地址" required>
            <el-input
              v-model="adForm.server"
              data-testid="ad-server"
              placeholder="ldaps://ad.example.com:636"
              @input="markProviderDirty"
            />
          </el-form-item>
          <el-form-item label="Base DN" required>
            <el-input v-model="adForm.base_dn" placeholder="DC=example,DC=com" @input="markProviderDirty" />
          </el-form-item>
          <el-form-item label="Bind DN" required>
            <el-input v-model="adForm.bind_dn" placeholder="CN=sms-bind,OU=Service,..." @input="markProviderDirty" />
            <small>Bind 密码只从 Docker secret 读取，本页不录入、不回显。</small>
          </el-form-item>
          <el-form-item label="用户搜索过滤器" required>
            <el-input
              v-model="adForm.user_search_filter"
              placeholder="(sAMAccountName={username})"
              @input="markProviderDirty"
            />
          </el-form-item>
          <el-form-item label="连接超时（秒）">
            <el-input-number
              v-model="adForm.connect_timeout_s"
              :min="0.1"
              :max="30"
              :step="0.5"
              @change="markProviderDirty"
            />
          </el-form-item>
          <el-form-item label="接收超时（秒）">
            <el-input-number
              v-model="adForm.receive_timeout_s"
              :min="0.1"
              :max="30"
              :step="0.5"
              @change="markProviderDirty"
            />
          </el-form-item>
        </div>

        <button
          type="button"
          class="provider-advanced-toggle"
          :aria-expanded="advancedOpen"
          @click="advancedOpen = !advancedOpen"
        >
          <span>高级属性映射</span><small>{{ advancedOpen ? "收起" : "展开" }} LDAP 属性字段</small>
        </button>
        <div v-if="advancedOpen" class="provider-field-grid advanced">
          <el-form-item label="用户名属性"
            ><el-input v-model="adForm.username_attribute" @input="markProviderDirty"
          /></el-form-item>
          <el-form-item label="显示名称属性"
            ><el-input v-model="adForm.display_name_attribute" @input="markProviderDirty"
          /></el-form-item>
          <el-form-item label="部门属性"
            ><el-input v-model="adForm.dept_attribute" @input="markProviderDirty"
          /></el-form-item>
          <el-form-item label="稳定主体属性"
            ><el-input v-model="adForm.subject_attribute" @input="markProviderDirty"
          /></el-form-item>
          <el-form-item label="目录组属性"
            ><el-input v-model="adForm.group_attribute" @input="markProviderDirty"
          /></el-form-item>
        </div>
      </el-form>

      <div class="provider-actions">
        <el-button data-testid="save-ad-draft" :loading="providerSaving" @click="saveProviderDraft">保存草稿</el-button>
        <el-button
          data-testid="test-ad"
          type="primary"
          plain
          :loading="testing"
          :disabled="providerDirty"
          @click="runProviderTest"
          >测试连接</el-button
        >
        <el-button
          data-testid="activate-ad"
          type="primary"
          :loading="providerSaving"
          :disabled="!canActivateProvider"
          @click="activateProvider"
          >启用配置</el-button
        >
        <el-button
          v-if="adProvider.enabled"
          data-testid="disable-ad"
          type="danger"
          plain
          :loading="providerSaving"
          @click="disableProvider"
          >停用 AD</el-button
        >
      </div>

      <section class="role-mapping-panel">
        <header
          ><div
            ><strong>目录组角色映射</strong
            ><p>AD 账号未人工覆盖时，按最近同步的目录组计算平台角色。每条映射均须填写授权部门，最多 100 条。</p></div
          ><el-button :disabled="mappingsSaving" @click="addRoleMapping">添加映射</el-button></header
        >
        <div v-if="roleMappings.length" class="role-mapping-list">
          <div v-for="(mapping, index) in roleMappings" :key="mapping.rowKey" class="role-mapping-row">
            <el-input
              v-model="mapping.external_group"
              :disabled="mappingsSaving"
              :data-testid="`mapping-group-${index}`"
              :aria-label="`目录组映射第 ${index + 1} 行目录组 DN`"
              placeholder="CN=SMS-Operators,OU=Groups,..."
            />
            <el-input
              v-model="mapping.dept"
              :disabled="mappingsSaving"
              :data-testid="`mapping-dept-${index}`"
              :aria-label="`目录组映射第 ${index + 1} 行授权部门`"
              placeholder="授权部门"
            />
            <el-select
              v-model="mapping.role"
              :disabled="mappingsSaving"
              :data-testid="`mapping-role-${index}`"
              :aria-label="`目录组映射第 ${index + 1} 行平台角色`"
            >
              <el-option v-for="(label, role) in ROLE_LABELS" :key="role" :label="label" :value="role" />
            </el-select>
            <el-button :disabled="mappingsSaving" type="danger" link @click="removeRoleMapping(index)">移除</el-button>
          </div>
        </div>
        <p v-else class="role-mapping-empty">尚未配置目录组映射；AD 用户不会自动获得平台角色。</p>
        <footer
          ><el-button :disabled="mappingsSaving" data-testid="reload-role-mappings" @click="reloadRoleMappings"
            >重新加载</el-button
          ><el-button
            :disabled="!roleMappingsRevision"
            data-testid="save-role-mappings"
            type="primary"
            :loading="mappingsSaving"
            @click="saveRoleMappings"
            >保存角色映射</el-button
          ></footer
        >
      </section>
    </article>
  </section>
</template>
