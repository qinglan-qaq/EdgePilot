import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'

// 字体与设计令牌必须先于组件库样式载入；变量覆盖写在 main.css，故排在最后
import '@fontsource-variable/archivo/wght.css'
import './styles/tokens.css'
import 'element-plus/dist/index.css'

import App from './App.vue'
import router from './router'
import { sanitizeRedirect } from './router/redirect'
import { useAuthStore } from './stores/auth'
import './styles/main.css'

const app = createApp(App)
const pinia = createPinia()

app.use(pinia)
app.use(router)
app.use(ElementPlus)

// 令牌刷新失败时统一退出，避免页面继续停留在需要登录的界面
window.addEventListener('auth:unauthorized', () => {
  const auth = useAuthStore(pinia)
  auth.reset()

  const current = router.currentRoute.value
  if (current.path === '/login') {
    return
  }

  const redirect = sanitizeRedirect(current.fullPath)
  void router.replace({
    name: 'login',
    query: redirect && redirect !== '/' ? { redirect } : {},
  })
})

app.mount('#app')
