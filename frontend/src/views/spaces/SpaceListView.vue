<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { RouterLink, useRouter } from 'vue-router';
import { createSpace, roleLabel } from '../../api/spaces';
import { errorMessage } from '../../api/client';
import { useSpaceStore } from '../../stores/space';
const spaces = useSpaceStore();
const router = useRouter();
const name = ref('');
const error = ref('');
const loading = ref(true);
const creating = ref(false);
const showCreate = ref(false);
let pending: { name: string; key: string } | null = null;
async function load(more = false) {
  loading.value = true;
  error.value = '';
  try {
    await spaces.load(more);
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    loading.value = false;
  }
}
async function create() {
  if (creating.value) return;
  creating.value = true;
  error.value = '';
  const payload = name.value.trim();
  if (!pending || pending.name !== payload) pending = { name: payload, key: crypto.randomUUID() };
  try {
    const result = await createSpace(payload, pending.key);
    pending = null;
    await spaces.load();
    await router.push(`/s/${result.id}/settings`);
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    creating.value = false;
  }
}
onMounted(() => {
  void load();
});
</script>

<template>
  <header class="page-header">
    <div>
      <h1>我的空间</h1>
      <p class="muted">在独立空间中管理协作成员与访问权限。</p>
    </div>
    <button
      class="button primary"
      :aria-expanded="showCreate"
      @click="showCreate = !showCreate"
    >
      创建空间
    </button>
  </header>
  <p
    v-if="error"
    role="alert"
    class="error-message"
  >
    {{ error }}
    <button
      class="text-button"
      :disabled="loading"
      @click="load()"
    >
      重新加载
    </button>
  </p>
  <section
    v-if="showCreate"
    class="surface create-form"
    aria-labelledby="create-title"
  >
    <h2 id="create-title">创建一个新空间</h2>
    <form @submit.prevent="create">
      <label for="space-name">空间名称</label>
      <div class="input-action">
        <input
          id="space-name"
          v-model="name"
          required
          maxlength="100"
          placeholder="例如：研发知识库"
          :disabled="creating"
        />
        <button
          class="button primary"
          :disabled="creating || !name.trim()"
        >
          {{ creating ? '正在创建…' : '确认创建' }}
        </button>
      </div>
      <p class="field-hint">创建后你将成为空间所有者，可以添加已有账号。</p>
    </form>
  </section>
  <section
    class="surface"
    aria-label="空间列表"
    :aria-busy="loading"
  >
    <div class="list-heading">
      <h2>可访问的空间</h2>
      <button
        class="text-button"
        :disabled="loading"
        @click="load()"
      >
        刷新列表
      </button>
    </div>
    <p
      v-if="loading && !spaces.items.length"
      role="status"
      class="empty-state"
    >
      正在加载空间…
    </p>
    <div
      v-else-if="!spaces.items.length && !error"
      class="empty-state"
    >
      <h3>还没有可访问的空间</h3>
      <p class="muted">创建一个空间，或请空间管理者将你的账号加入团队。</p>
    </div>
    <ul
      v-else
      class="space-list"
    >
      <li
        v-for="space in spaces.items"
        :key="space.id"
      >
        <RouterLink
          :to="`/s/${space.id}/settings`"
          class="space-row"
          ><div>
            <strong>{{ space.name }}</strong>
            <p class="row-meta">
              {{
                space.default_product_version
                  ? `默认业务版本 ${space.default_product_version}`
                  : '尚未设置默认业务版本'
              }}
            </p>
          </div>
          <span class="badge">{{ roleLabel[space.role] }}</span
          ><span class="space-status">{{
            space.archived_at ? '已归档' : '使用中'
          }}</span></RouterLink
        >
      </li>
    </ul>
    <div
      v-if="spaces.nextCursor"
      class="list-footer"
    >
      <button
        class="button"
        :disabled="loading"
        @click="load(true)"
      >
        {{ loading ? '正在加载…' : '加载更多空间' }}
      </button>
    </div>
  </section>
</template>
