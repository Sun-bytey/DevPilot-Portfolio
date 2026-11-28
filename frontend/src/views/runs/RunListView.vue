<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import { errorMessage } from '../../api/client';
import { listRuns, statusLabels, type Run } from '../../api/runs';
import { getSpace, type Space } from '../../api/spaces';
import { useSpaceStore } from '../../stores/space';
const route = useRoute();
const spaces = useSpaceStore();
const sid = computed(() => String(route.params.spaceId));
const space = ref<Space | null>(null);
const items = ref<Run[]>([]);
const cursor = ref<string | null>(null);
const error = ref('');
const loading = ref(false);
let generation = 0;
let controller: AbortController | undefined;
async function load(more = false) {
  controller?.abort();
  controller = new AbortController();
  const sequence = ++generation;
  loading.value = true;
  error.value = '';
  if (!more) items.value = [];
  try {
    const [current, result] = await Promise.all([
      getSpace(sid.value),
      listRuns(
        sid.value,
        undefined,
        more ? (cursor.value ?? undefined) : undefined,
        controller.signal,
      ),
      spaces.load(),
    ]);
    if (sequence !== generation) return;
    space.value = current;
    items.value = more ? [...items.value, ...result.items] : result.items;
    cursor.value = result.next_cursor ?? null;
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) loading.value = false;
  }
}
watch(sid, () => void load(), { immediate: true });
onBeforeUnmount(() => {
  ++generation;
  controller?.abort();
});
</script>

<template>
  <div class="page-header">
    <div>
      <h1>我的运行历史</h1>
      <p class="muted">{{ space?.name }} · 只有你自己的问题、结果和处理记录。</p>
    </div>
    <RouterLink :to="`/s/${sid}/workspace`">发起新的问答</RouterLink>
  </div>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
    <button
      type="button"
      class="button"
      @click="load()"
    >
      重试加载
    </button>
  </p>
  <p
    v-if="loading"
    role="status"
  >
    正在读取历史…
  </p>
  <section
    class="surface rag-section"
    aria-label="运行记录"
  >
    <p v-if="!items.length && !loading">还没有问答记录。发送第一个问题后，可以在这里重新打开。</p>
    <article
      v-for="item in items"
      :key="item.id"
      class="history-row"
    >
      <RouterLink :to="`/s/${sid}/runs/${item.id}`">{{ item.input }}</RouterLink>
      <p class="muted">
        {{ statusLabels[item.status] ?? item.status }} ·
        {{ new Date(item.created_at).toLocaleString() }} ·
        {{ item.corpus_manifest.product_version ?? '当前可用资料' }}
      </p>
      <p
        v-if="item.source_unavailable"
        class="muted"
      >
        引用来源已不可用，回答正文已隐藏。
      </p>
    </article>
    <button
      v-if="cursor"
      type="button"
      :disabled="loading"
      class="button"
      @click="load(true)"
    >
      加载更多运行
    </button>
  </section>
</template>

<style scoped>
.history-row {
  padding-block: 20px;
  border-bottom: 1px solid #dce1e6;
  overflow-wrap: anywhere;
}
.history-row:last-of-type {
  border-bottom: 0;
}
</style>
