<script setup lang="ts">
import { ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { useAuthStore } from '../stores/auth';
import { useSpaceStore } from '../stores/space';
import { errorMessage } from '../api/client';
const auth = useAuthStore();
const spaces = useSpaceStore();
const router = useRouter();
const route = useRoute();
const open = ref(false);
const busy = ref(false);
const error = ref('');
watch(
  () => route.fullPath,
  () => {
    open.value = false;
  },
);
async function signOut() {
  busy.value = true;
  error.value = '';
  try {
    await auth.signOut();
    spaces.clear();
    await router.replace('/login');
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="workspace">
    <a
      class="skip-link"
      href="#workspace-content"
      >跳转到主要内容</a
    >
    <aside class="sidebar">
      <div class="brand-row">
        <RouterLink
          to="/spaces"
          class="brand"
          >DevPilot</RouterLink
        >
        <button
          class="nav-toggle"
          :aria-expanded="open"
          aria-controls="space-navigation"
          @click="open = !open"
        >
          空间导航
        </button>
      </div>
      <nav
        id="space-navigation"
        aria-label="空间导航"
        class="side-nav"
        :class="{ 'is-open': open }"
      >
        <RouterLink
          to="/spaces"
          class="nav-item"
          active-class="is-active"
          exact-active-class="is-active"
          >空间总览</RouterLink
        >
        <p class="nav-label">我的空间</p>
        <RouterLink
          v-for="space in spaces.items"
          :key="space.id"
          :to="`/s/${space.id}/issues`"
          class="nav-item"
          :class="{ 'is-active': route.params.spaceId === space.id }"
          active-class="is-active"
        >
          <span>{{ space.name }}</span
          ><small v-if="space.archived_at">已归档</small>
        </RouterLink>
        <p
          v-if="!spaces.items.length"
          class="nav-hint"
        >
          创建或加入空间后，将在这里显示。
        </p>
        <template v-if="route.params.spaceId">
          <p class="nav-label">当前空间</p>
          <RouterLink
            :to="`/s/${route.params.spaceId}/workspace`"
            class="nav-item"
            :class="{ 'is-active': route.name === 'workspace' }"
            :aria-current="route.name === 'workspace' ? 'page' : undefined"
            active-class="is-active"
            >问答工作台</RouterLink
          >
          <RouterLink
            :to="`/s/${route.params.spaceId}/search`"
            class="nav-item"
            active-class="is-active"
            >资料搜索</RouterLink
          >
          <RouterLink
            :to="`/s/${route.params.spaceId}/runs`"
            class="nav-item"
            :class="{ 'is-active': route.name === 'runs' || route.name === 'run-detail' }"
            active-class="is-active"
            >我的运行</RouterLink
          >
          <RouterLink
            :to="`/s/${route.params.spaceId}/memory`"
            class="nav-item"
            active-class="is-active"
            >我的记忆</RouterLink
          >
          <RouterLink
            :to="`/s/${route.params.spaceId}/knowledge`"
            class="nav-item"
            active-class="is-active"
            >资料</RouterLink
          >
          <RouterLink
            :to="`/s/${route.params.spaceId}/issues`"
            class="nav-item"
            active-class="is-active"
            >工单</RouterLink
          >
          <RouterLink
            :to="`/s/${route.params.spaceId}/settings`"
            class="nav-item"
            active-class="is-active"
            >空间设置</RouterLink
          >
        </template>
      </nav>
      <div class="account-box">
        <span class="account-name">{{ auth.user?.username }}</span>
        <button
          :disabled="busy"
          class="sidebar-button"
          @click="signOut"
        >
          {{ busy ? '正在退出…' : '退出登录' }}
        </button>
        <p
          v-if="error"
          role="alert"
          class="sidebar-error"
        >
          {{ error }}
        </p>
      </div>
    </aside>
    <main
      id="workspace-content"
      class="workspace-main"
      tabindex="-1"
    >
      <slot />
    </main>
  </div>
</template>
