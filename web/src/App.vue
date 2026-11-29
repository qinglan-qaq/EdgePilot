<script setup lang="ts">
import zhCn from 'element-plus/es/locale/lang/zh-cn.mjs'
</script>

<template>
  <!-- 组件库文案统一中文：分页、空态、日期选择器等默认都是英文 -->
  <el-config-provider :locale="zhCn">
    <router-view />
  </el-config-provider>
</template>
