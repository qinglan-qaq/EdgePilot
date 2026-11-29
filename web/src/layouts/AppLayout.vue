<script setup lang="ts">
import { computed, onBeforeUnmount, ref, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  Avatar,
  Bell,
  Camera,
  Connection,
  DataLine,
  Odometer,
  Reading,
  Setting,
  Share,
  VideoPlay,
  View,
} from '@element-plus/icons-vue'

import type { UserRole } from '@/api/http'
import BrandMark from '@/components/common/BrandMark.vue'
import { canAccessRoles } from '@/router/access'
import { useAuthStore } from '@/stores/auth'

interface NavChild {
  path: string
  title: string
}

interface NavItem {
  path: string
  title: string
  icon?: Component
  children?: NavChild[]
}

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

const loggingOut = ref(false)

/**
 * 侧边栏形态按可用宽度切换：
 * ≥1280px 展开为带文字的 208px 导航；更窄则收成 64px 图标轨，
 * 把宽度让给数据区。断点用 matchMedia 而不是 resize 事件，
 * 只在跨越阈值时触发一次。
 */
const EXPAND_QUERY = '(min-width: 1280px)'
const mql =
  typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia(EXPAND_QUERY)
    : null

const navExpanded = ref(mql?.matches ?? false)

function syncNavExpanded(event: MediaQueryListEvent | MediaQueryList): void {
  navExpanded.value = event.matches
}

if (mql) {
  if (typeof mql.addEventListener === 'function') {
    mql.addEventListener('change', syncNavExpanded)
    onBeforeUnmount(() => mql.removeEventListener('change', syncNavExpanded))
  } else if (typeof mql.addListener === 'function') {
    // 老版 Safari 只有 addListener
    mql.addListener(syncNavExpanded)
    onBeforeUnmount(() => mql.removeListener(syncNavExpanded))
  }
}

const iconMap: Record<string, Component> = {
  dashboard: Odometer,
  agents: Avatar,
  workflows: Share,
  runs: VideoPlay,
  observability: DataLine,
  vision: View,
  nodes: Connection,
  devices: Camera,
  events: Bell,
  knowledge: Reading,
  settings: Setting,
}

const roleLabels: Record<UserRole, string> = {
  viewer: '查看者',
  operator: '操作员',
  admin: '管理员',
}

const navItems = computed<NavItem[]>(() => {
  const layoutRoute = router.options.routes.find((item) => item.path === '/')
  const items: NavItem[] = []

  for (const child of layoutRoute?.children ?? []) {
    if (!child.meta?.nav || !child.name) {
      continue
    }
    if (!canAccessRoles(child.meta.roles, auth.role)) {
      continue
    }

    const children: NavChild[] = []
    for (const nested of child.children ?? []) {
      if (!nested.meta?.nav || !nested.name) {
        continue
      }
      if (!canAccessRoles(nested.meta.roles, auth.role)) {
        continue
      }
      children.push({
        path: router.resolve({ name: nested.name }).path,
        title: nested.meta.title ?? '未命名页面',
      })
    }

    items.push({
      path: router.resolve({ name: child.name }).path,
      title: child.meta.title ?? '未命名模块',
      icon: child.meta.icon ? iconMap[child.meta.icon] : undefined,
      ...(children.length > 0 ? { children } : {}),
    })
  }

  return items
})

const activeMenu = computed(() => route.meta.activeMenu ?? route.path)
const pageTitle = computed(() => route.meta.title ?? 'EdgePilot')

/** 顶栏只交代“在哪个模块”，页面标题留给各页自己的 PageHeader。 */
const moduleLabel = computed(() => {
  const matched = navItems.value
    .filter(
      (item) => route.path === item.path || route.path.startsWith(`${item.path}/`),
    )
    .sort((left, right) => right.path.length - left.path.length)
  return matched[0]?.title ?? pageTitle.value
})

const displayName = computed(
  () => auth.user?.display_name?.trim() || auth.user?.email || '未登录用户',
)
const roleLabel = computed(() => (auth.role ? roleLabels[auth.role] : '未知角色'))

/**
 * 退出登录：清本地状态后回到登录页。
 *
 * 关键节点：`auth.logout()` 内部已保证后端失败也清理本地令牌；
 * loggingOut 防止重复点击触发多次跳转。
 */
async function handleLogout(): Promise<void> {
  if (loggingOut.value) {
    return
  }
  loggingOut.value = true
  try {
    await auth.logout()
    ElMessage.success('已退出登录')
    await router.replace({ name: 'login' })
  } finally {
    loggingOut.value = false
  }
}
</script>

<template>
  <div class="app-shell">
    <nav
      class="app-rail"
      :class="{ 'app-rail--expanded': navExpanded }"
      aria-label="主导航"
    >
      <RouterLink class="app-rail__brand" to="/" aria-label="EdgePilot 首页">
        <BrandMark :size="22" />
        <span v-if="navExpanded" class="app-rail__wordmark">EdgePilot</span>
      </RouterLink>

      <el-menu
        :default-active="activeMenu"
        :collapse="!navExpanded"
        :collapse-transition="false"
        router
        class="app-rail__menu"
      >
        <template v-for="item in navItems" :key="item.path">
          <el-sub-menu v-if="item.children?.length" :index="item.path">
            <template #title>
              <el-icon v-if="item.icon"><component :is="item.icon" /></el-icon>
              <span>{{ item.title }}</span>
            </template>
            <el-menu-item
              v-for="child in item.children"
              :key="child.path"
              :index="child.path"
            >
              {{ child.title }}
            </el-menu-item>
          </el-sub-menu>

          <el-menu-item v-else :index="item.path">
            <el-icon v-if="item.icon"><component :is="item.icon" /></el-icon>
            <template #title>{{ item.title }}</template>
          </el-menu-item>
        </template>
      </el-menu>
    </nav>

    <div class="app-body">
      <header class="app-bar">
        <span class="app-bar__context">{{ moduleLabel }}</span>

        <div class="app-bar__user">
          <span class="app-bar__role">{{ roleLabel }}</span>
          <span class="app-bar__name" :title="displayName">{{ displayName }}</span>
          <span class="app-bar__sep" aria-hidden="true"></span>
          <el-button class="app-bar__logout" text :loading="loggingOut" @click="handleLogout">
            退出登录
          </el-button>
        </div>
      </header>

      <main class="app-main">
        <router-view />
      </main>
    </div>
  </div>
</template>

<style scoped>
.app-shell {
  display: flex;
  /* 不再写死 1024：窄屏时靠栅格回流，而非横向滚动条 */
  height: 100%;
  background-color: var(--ep-bench);
}

/* ---- 侧边导航：宽屏 208px 带文字，窄屏 64px 图标轨 ---------------- */

.app-rail {
  display: flex;
  width: var(--ep-rail-width);
  flex-shrink: 0;
  flex-direction: column;
  overflow: hidden;
  border-right: 1px solid var(--ep-rule);
  background: var(--ep-surface);
  transition: width 0.18s ease;
}

.app-rail--expanded {
  width: 208px;
}

@media (prefers-reduced-motion: reduce) {
  .app-rail {
    transition: none;
  }
}

.app-rail__brand {
  display: flex;
  width: 100%;
  height: 56px;
  flex-shrink: 0;
  align-items: center;
  gap: 10px;
  padding: 0 21px;
  border-bottom: 1px solid var(--ep-rule-soft);
  color: var(--ep-ink);
}

.app-rail__wordmark {
  overflow: hidden;
  color: var(--ep-ink);
  font-size: var(--ep-text-md);
  font-weight: 600;
  letter-spacing: var(--ep-tracking-tight);
  white-space: nowrap;
}

.app-rail__brand :deep(.brand-mark) {
  transition: color 0.15s ease;
}

.app-rail__brand:hover :deep(.brand-mark) {
  color: var(--ep-focus);
}

.app-rail__menu {
  width: 100%;
  flex: 1;
  overflow-x: hidden;
  overflow-y: auto;
  border-right: none;
  background: transparent;
}

.app-rail__menu :deep(.el-menu-item),
.app-rail__menu :deep(.el-sub-menu__title) {
  position: relative;
  height: 44px;
  padding: 0 21px !important;
  color: var(--ep-ink-2);
}

/* 折叠态：图标居中，文字交给 el-tooltip 浮层 */
.app-rail:not(.app-rail--expanded) .app-rail__menu :deep(.el-menu-item),
.app-rail:not(.app-rail--expanded) .app-rail__menu :deep(.el-sub-menu__title) {
  padding: 0 !important;
  justify-content: center;
}

.app-rail__menu :deep(.el-menu-item:hover),
.app-rail__menu :deep(.el-sub-menu__title:hover) {
  background: var(--ep-surface-2);
  color: var(--ep-ink);
}

.app-rail__menu :deep(.el-menu-item.is-active) {
  background: var(--ep-surface-2);
  color: var(--ep-ink);
  font-weight: 500;
}

/* 选中态用 2px 墨条标记，不用整块高亮色 */
.app-rail__menu :deep(.el-menu-item.is-active)::before {
  content: '';
  position: absolute;
  top: 10px;
  bottom: 10px;
  left: 0;
  width: 2px;
  background: var(--ep-ink);
}

.app-rail__menu :deep(.el-menu-item .el-icon),
.app-rail__menu :deep(.el-sub-menu__title .el-icon) {
  margin-right: 10px;
  font-size: 18px;
}

.app-rail:not(.app-rail--expanded)
  .app-rail__menu
  :deep(.el-menu-item .el-icon),
.app-rail:not(.app-rail--expanded)
  .app-rail__menu
  :deep(.el-sub-menu__title .el-icon) {
  margin: 0;
}

/* 子菜单内的叶子项：展开态缩进，折叠态由浮层承载 */
.app-rail__menu :deep(.el-menu--inline) {
  background: transparent;
}

.app-rail__menu :deep(.el-sub-menu .el-menu-item) {
  padding-left: 49px !important;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
}

.app-rail__menu :deep(.el-sub-menu.is-active > .el-sub-menu__title) {
  color: var(--ep-ink);
}

/* ---- 顶栏：只交代模块上下文与账号 --------------------------------- */

.app-body {
  display: flex;
  min-width: 0;
  flex: 1;
  flex-direction: column;
}

.app-bar {
  display: flex;
  height: var(--ep-header-height);
  flex-shrink: 0;
  align-items: center;
  justify-content: space-between;
  gap: var(--ep-space-4);
  padding: 0 clamp(var(--ep-space-3), 1.6vw, var(--ep-space-5));
  border-bottom: 1px solid var(--ep-rule);
  background: var(--ep-surface);
}

.app-bar__context {
  overflow: hidden;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.app-bar__user {
  display: flex;
  flex-shrink: 0;
  align-items: center;
  gap: var(--ep-space-2);
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
}

.app-bar__role {
  color: var(--ep-ink-3);
}

.app-bar__name {
  max-width: 220px;
  overflow: hidden;
  color: var(--ep-ink);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.app-bar__sep {
  width: 1px;
  height: 14px;
  background: var(--ep-rule);
}

.app-bar__logout {
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
}

.app-main {
  min-width: 0;
  flex: 1;
  padding: var(--ep-main-pad);
  overflow: auto;
  /* 内容区是独立的一块面：比页头色带更浅，并承载点阵 */
  background-color: var(--ep-canvas);
  background-image: radial-gradient(
    circle,
    var(--ep-dot) var(--ep-dot-radius),
    transparent var(--ep-dot-radius)
  );
  background-size: var(--ep-dot-size) var(--ep-dot-size);
}

/* 窄屏：顶栏让出空间，账号只留姓名首段 */
@media (max-width: 720px) {
  .app-bar__role,
  .app-bar__sep {
    display: none;
  }

  .app-bar__name {
    max-width: 132px;
  }
}

@media (max-width: 520px) {
  .app-bar__name {
    display: none;
  }
}
</style>
