<script setup lang="ts">
import { computed, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useAuthStore } from '../../stores/auth';
import { useSpaceStore } from '../../stores/space';
import { errorMessage } from '../../api/client';
const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const spaces = useSpaceStore();
const username = ref('');
const password = ref('');
const busy = ref(false);
const error = ref('');
const notice = computed(() =>
  route.query.expired
    ? '登录已失效，请重新登录。'
    : route.query.unavailable
      ? '服务暂时无法连接，请稍后重试。'
      : '',
);
async function submit() {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    await auth.signIn(username.value.trim(), password.value);
    password.value = '';
    spaces.clear();
    const target = typeof route.query.redirect === 'string' ? route.query.redirect : '/spaces';
    await router.replace(
      target.startsWith('/') && !target.startsWith('//') && target !== '/login'
        ? target
        : '/spaces',
    );
  } catch (reason) {
    error.value = errorMessage(reason);
    password.value = '';
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <main class="login-page">
    <div class="login-brand">DevPilot</div>
    <section
      class="login-panel"
      aria-labelledby="login-title"
    >
      <h1 id="login-title">登录工作空间</h1>
      <p class="muted">使用你的账号，访问团队的研发协作空间。</p>
      <p
        v-if="notice"
        class="notice"
        role="status"
      >
        {{ notice }}
      </p>
      <p
        v-if="error"
        class="error-message"
        role="alert"
      >
        {{ error }}
      </p>
      <form
        class="stack-form"
        @submit.prevent="submit"
      >
        <label for="username">用户名</label>
        <input
          id="username"
          v-model="username"
          name="username"
          autocomplete="username"
          required
          minlength="3"
          maxlength="64"
          :disabled="busy"
        />
        <label for="password">密码</label>
        <input
          id="password"
          v-model="password"
          name="password"
          type="password"
          autocomplete="current-password"
          required
          maxlength="128"
          :disabled="busy"
        />
        <button
          class="button primary full-width"
          type="submit"
          :disabled="busy"
        >
          {{ busy ? '正在登录…' : '登录' }}
        </button>
      </form>
      <p class="login-help">账号由管理员创建。无法登录时，请联系管理员确认账号状态。</p>
    </section>
  </main>
</template>
