<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { type FormInstance, type FormRules } from 'element-plus'

import { ApiError } from '@/api/http'
import BrandMark from '@/components/common/BrandMark.vue'
import { sanitizeRedirect } from '@/router/redirect'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

const formRef = ref<FormInstance>()
const submitting = ref(false)
const errorMessage = ref('')

const form = reactive({
  email: '',
  password: '',
})

const rules: FormRules = {
  email: [
    { required: true, message: '请输入邮箱', trigger: 'blur' },
    { type: 'email', message: '请输入有效的邮箱地址', trigger: ['blur', 'change'] },
  ],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }],
}

function errorToMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.message
  }
  if (error instanceof Error && error.message) {
    return error.message
  }
  return '登录失败，请稍后重试'
}

/**
 * 提交登录：表单校验 → 换令牌并拉取账号 → 跳回来源页。
 *
 * 关键节点：
 * 1. 先 trim 邮箱并做表单校验，避免把空格带进后端；
 * 2. 登录成功后只接受站内 redirect，防止开放重定向；
 * 3. 失败信息来自 ApiError.message，直接展示给用户。
 */
async function handleSubmit(): Promise<void> {
  if (submitting.value) {
    return
  }

  submitting.value = true
  errorMessage.value = ''

  try {
    form.email = form.email.trim()
    const valid = await formRef.value?.validate().catch(() => false)
    if (!valid) {
      return
    }

    await auth.login(form.email, form.password)
    const redirect = sanitizeRedirect(route.query.redirect) ?? '/'
    await router.replace(redirect === '/login' ? '/' : redirect)
  } catch (error) {
    errorMessage.value = errorToMessage(error)
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="login">
    <div class="login-stage">
      <section class="login-ident">
        <BrandMark :size="44" />

        <h1 class="login-wordmark">EdgePilot</h1>
        <p class="login-tagline">边缘智能运维平台</p>

        <div class="login-rule" role="presentation"></div>

        <p class="login-note">
          统一管理边缘节点、视频识别任务与 Agent 工作流；数据全部来自本地部署服务。
        </p>
      </section>

      <section class="login-panel">
        <h2 class="login-title">登录</h2>
        <p class="login-hint">使用分配的账号进入控制台。</p>

        <el-alert
          v-if="errorMessage"
          class="login-alert"
          :title="errorMessage"
          type="error"
          :closable="false"
          show-icon
        />

        <el-form
          ref="formRef"
          :model="form"
          :rules="rules"
          label-position="top"
          hide-required-asterisk
          @submit.prevent="handleSubmit"
        >
          <el-form-item label="邮箱" prop="email">
            <el-input
              v-model="form.email"
              placeholder="请输入邮箱"
              autocomplete="username"
              :disabled="submitting"
              @keyup.enter="handleSubmit"
            />
          </el-form-item>

          <el-form-item label="密码" prop="password">
            <el-input
              v-model="form.password"
              type="password"
              placeholder="请输入密码"
              autocomplete="current-password"
              show-password
              :disabled="submitting"
              @keyup.enter="handleSubmit"
            />
          </el-form-item>

          <el-button
            class="login-submit"
            type="primary"
            native-type="submit"
            :loading="submitting"
          >
            {{ submitting ? '登录中…' : '登录' }}
          </el-button>
        </el-form>
      </section>
    </div>
  </div>
</template>

<style scoped>
.login {
  display: flex;
  min-height: 100%;
  align-items: center;
  justify-content: center;
  padding: 48px 32px;
  background-color: var(--ep-canvas);
  background-image: radial-gradient(
    circle,
    var(--ep-dot) var(--ep-dot-radius),
    transparent var(--ep-dot-radius)
  );
  background-size: var(--ep-dot-size) var(--ep-dot-size);
}

/* 瑞士式非对称栅格：字号与留白承担层级，右侧表单只有一列宽 */
.login-stage {
  display: grid;
  width: 100%;
  max-width: 940px;
  grid-template-columns: minmax(0, 1fr) 392px;
  align-items: center;
  gap: 72px;
}

.login-ident {
  min-width: 0;
  padding-bottom: 6px;
}

.login-wordmark {
  margin: var(--ep-space-5) 0 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-2xl);
  font-weight: 600;
  letter-spacing: -0.035em;
  line-height: 1.05;
}

.login-tagline {
  margin: var(--ep-space-2) 0 0;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-md);
  letter-spacing: var(--ep-tracking-wide);
}

.login-rule {
  width: 64px;
  height: 2px;
  margin: var(--ep-space-5) 0;
  background: var(--ep-ink);
}

.login-note {
  max-width: 34ch;
  margin: 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  line-height: 1.65;
}

/* 面板：2px 圆角 + 一层薄阴影，浮在工作面上但仍是一块硬板 */
.login-panel {
  width: 100%;
  padding: var(--ep-space-5);
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius-panel);
  background: var(--ep-surface);
  box-shadow: var(--ep-shadow-2);
}

.login-title {
  margin: 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-lg);
  font-weight: 600;
  letter-spacing: var(--ep-tracking-tight);
  line-height: var(--ep-leading-tight);
}

.login-hint {
  margin: 4px 0 var(--ep-space-5);
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
}

.login-alert {
  margin-bottom: var(--ep-space-4);
}

.login-submit {
  width: 100%;
  height: 38px;
  margin-top: var(--ep-space-1);
}

@media (max-width: 900px) {
  .login-stage {
    max-width: 420px;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--ep-space-5);
  }

  .login-wordmark {
    font-size: var(--ep-text-xl);
    margin-top: var(--ep-space-4);
  }
}
</style>
