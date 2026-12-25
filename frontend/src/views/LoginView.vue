<script setup lang="ts">
import { onBeforeUnmount, onMounted } from "vue"

import { EGRET_PATHS, EGRET_SYMBOL_ID, EGRET_VIEWBOX } from "../assets/brand/egretPaths"
import LoginChatHead from "../components/LoginChatHead.vue"
import LoginEgret from "../components/LoginEgret.vue"
import LoginHero from "../components/LoginHero.vue"
import LoginPeekButton from "../components/LoginPeekButton.vue"
import LoginThreadItem from "../components/LoginThreadItem.vue"
import type { ProviderCode } from "../lib/loginConversation"
import { recallLoginProvider, rememberLoginProvider } from "../lib/loginProvider"
import { useLoginController } from "./login/useLoginController"
import { useLoginDisplay } from "./login/useLoginDisplay"

/** 本期固定目录：始终画出 local / AD，服务端未返回的标未开通。 */
const PROVIDER_CATALOG: Record<ProviderCode, { name: string; ask: string; offHint: string }> = {
  local: { name: "本地账号", ask: "账号", offHint: "本地账号尚未开通，暂时只能用 AD 账号登录。" },
  ad: { name: "AD 账号", ask: "企业 AD 账号", offHint: "企业目录尚未开通，暂时只能用本地账号登录。" },
}
/** 密码气泡固定圆点数，不暴露真实长度。 */
const SECRET_DOTS = "••••••••"

const {
  step,
  mood,
  typing,
  netWarn,
  providerCode,
  username,
  password,
  capsLock,
  reveal,
  policy,
  rules,
  ruleState,
  nod,
  usernameInput,
  passwordInput,
  items,
  threadRef,
  leadsGroup,
  openConversation,
  runChip,
  editFrom,
  submit,
  onPasswordInput,
  onAccountInput,
  onPasswordKey,
  dispose,
} = useLoginController({
  catalog: PROVIDER_CATALOG,
  secretDots: SECRET_DOTS,
  recallProvider: () => recallLoginProvider(),
  rememberProvider: (code) => rememberLoginProvider(code),
})

const {
  secretStep,
  composerOff,
  editable,
  fieldLabel,
  statusText,
  sayLines,
  poseClass,
  progress,
  fieldTag,
  secretTag,
  openedAt,
} = useLoginDisplay({ step, mood, typing, netWarn, providerCode, nod }, (code) => PROVIDER_CATALOG[code].ask)

onMounted(() => {
  void openConversation()
})

onBeforeUnmount(() => {
  dispose()
})
</script>

<template>
  <main class="login-screen" :data-mood="mood" :class="{ 'is-net-warn': netWarn }">
    <svg class="login-defs" width="0" height="0" aria-hidden="true" focusable="false">
      <defs>
        <symbol :id="EGRET_SYMBOL_ID" :viewBox="EGRET_VIEWBOX">
          <path :d="EGRET_PATHS.wing" fill="var(--egret-wing)" />
          <path :d="EGRET_PATHS.line" fill="var(--egret-line)" />
          <path :d="EGRET_PATHS.gold" fill="var(--egret-gold)" />
        </symbol>
      </defs>
    </svg>
    <h1 class="sr-only">企业短信管理平台登录</h1>
    <i class="login-sky" aria-hidden="true"></i>

    <LoginHero :mood="mood" :say-lines="sayLines" :pose-class="poseClass" />

    <section class="login-chat" aria-label="登录会话">
      <LoginChatHead
        :typing="typing"
        :status-text="statusText"
        :progress="progress"
        :restart-disabled="step === 'loading' || step === 'verifying' || step === 'changing' || step === 'done'"
        @restart="openConversation"
      />

      <div
        ref="threadRef"
        class="login-thread"
        role="log"
        aria-live="polite"
        aria-label="登录对话"
        :data-edit="editable ? 'on' : 'off'"
      >
        <div class="login-intro" aria-hidden="true">
          <span class="login-intro-disc">
            <span class="login-flip"><LoginEgret /></span>
          </span>
          <b class="login-intro-name">青鸾</b>
          <small>企业短信管理平台 · 仅限授权人员访问</small>
        </div>
        <p class="login-divider">今天 {{ openedAt }}</p>

        <LoginThreadItem
          v-for="(item, index) in items"
          :key="item.id"
          :item="item"
          :ghost="!leadsGroup(index)"
          :editable="editable"
          :rules="rules"
          :rule-state="ruleState"
          :policy-description="policy.description"
          @edit="editFrom(index)"
          @chip="runChip"
        />

        <div v-if="typing" class="login-row" data-testid="login-typing">
          <span :class="['login-mini', { 'is-ghost': !leadsGroup(items.length) }]"><LoginEgret /></span>
          <div class="login-bubble login-typing" aria-label="青鸾正在输入"><i></i><i></i><i></i></div>
        </div>
      </div>

      <p v-if="capsLock && secretStep" class="login-caps" role="status">大写锁定已开启</p>
      <form class="login-composer" autocomplete="on" @submit.prevent="submit">
        <label class="login-field">
          <span id="login-field-label" class="sr-only">{{ fieldLabel }}</span>
          <span
            :class="['login-field-tag', { 'is-secret': secretTag }]"
            aria-hidden="true"
            data-testid="login-field-tag"
          >
            {{ fieldTag }}
          </span>
          <input
            ref="usernameInput"
            v-model="username"
            data-testid="login-username"
            name="username"
            autocomplete="username"
            autocapitalize="off"
            spellcheck="false"
            aria-labelledby="login-field-label"
            :class="{ 'is-parked': secretStep }"
            :aria-hidden="secretStep || undefined"
            :tabindex="secretStep ? -1 : 0"
            :placeholder="fieldLabel"
            :disabled="composerOff"
            @input="onAccountInput"
          />
          <input
            ref="passwordInput"
            v-model="password"
            data-testid="login-password"
            name="password"
            :type="reveal ? 'text' : 'password'"
            autocapitalize="off"
            spellcheck="false"
            aria-labelledby="login-field-label"
            :autocomplete="step === 'new-password' || step === 'confirm-password' ? 'new-password' : 'current-password'"
            :class="{ 'is-parked': !secretStep }"
            :aria-hidden="!secretStep || undefined"
            :tabindex="secretStep ? 0 : -1"
            :placeholder="fieldLabel"
            :disabled="composerOff"
            @input="onPasswordInput"
            @keydown="onPasswordKey"
            @keyup="onPasswordKey"
          />
          <LoginPeekButton v-if="secretStep && !composerOff" v-model="reveal" />
          <button class="login-send" data-testid="login-send" type="submit" aria-label="发送" :disabled="composerOff">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5M6 11l6-6 6 6" /></svg>
          </button>
        </label>
      </form>
    </section>
  </main>
</template>
