<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import CitationDrawer from '../../components/CitationDrawer.vue';
import { errorMessage } from '../../api/client';
import {
  locatorText,
  search,
  type SearchHit,
  type SearchResult,
  type RetrievalConfig,
} from '../../api/runs';
import { getSpace, type Space } from '../../api/spaces';
import { useSpaceStore } from '../../stores/space';

const route = useRoute();
const sid = computed(() => String(route.params.spaceId));
const spaces = useSpaceStore();
const space = ref<Space | null>(null);
const query = ref('');
const version = ref('');
const mode = ref<RetrievalConfig['mode']>('hybrid');
const result = ref<SearchResult | null>(null);
const selected = ref<SearchHit>();
const error = ref('');
const busy = ref(false);
let controller: AbortController | undefined;
let generation = 0;
watch(
  sid,
  async () => {
    controller?.abort();
    ++generation;
    result.value = null;
    selected.value = undefined;
    error.value = '';
    try {
      [space.value] = await Promise.all([getSpace(sid.value), spaces.load()]);
    } catch (reason) {
      error.value = errorMessage(reason);
    }
  },
  { immediate: true },
);
async function submit() {
  if (busy.value || !query.value.trim()) return;
  controller?.abort();
  controller = new AbortController();
  const sequence = ++generation;
  busy.value = true;
  error.value = '';
  result.value = null;
  selected.value = undefined;
  try {
    const response = await search(
      sid.value,
      query.value.trim(),
      version.value,
      mode.value,
      controller.signal,
    );
    if (sequence === generation) result.value = response;
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
onBeforeUnmount(() => {
  ++generation;
  controller?.abort();
});
</script>

<template>
  <div class="page-header">
    <div>
      <h1>资料搜索</h1>
      <p class="muted">{{ space?.name }} · 按问题和业务版本查找原文证据。</p>
    </div>
    <RouterLink :to="`/s/${sid}/workspace`">进入问答工作台</RouterLink>
  </div>
  <form
    class="surface rag-section search-form"
    @submit.prevent="submit"
  >
    <label class="search-query"
      >搜索问题<input
        v-model="query"
        required
        maxlength="2000"
        placeholder="例如：领取接口的幂等键应保存多久？"
    /></label>
    <label
      >业务版本<input
        v-model="version"
        maxlength="100"
        placeholder="留空使用空间默认"
    /></label>
    <label
      >检索方式<select v-model="mode">
        <option value="vector">向量检索</option>
        <option value="hybrid">混合检索</option>
        <option value="hybrid_rerank">混合检索并重排</option>
      </select></label
    >
    <button
      class="button primary"
      :disabled="busy || !query.trim()"
    >
      {{ busy ? '正在搜索…' : '搜索资料' }}
    </button>
    <p class="muted form-help">只搜索你有权访问的有效资料。重排会调用模型，可能增加等待和费用。</p>
  </form>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }} 可以保留当前问题后重试。
  </p>
  <p
    v-if="busy"
    role="status"
  >
    正在检索资料…
  </p>
  <section
    v-if="result"
    class="surface rag-section"
    aria-label="搜索结果"
  >
    <h2>搜索结果（{{ result.hits.length }}）</h2>
    <p
      v-if="result.warnings?.length"
      class="notice"
    >
      重排暂不可用，已使用混合检索结果。
    </p>
    <p v-if="!result.hits.length">没有找到当前范围的资料。请检查业务版本，或先上传并完成索引。</p>
    <article
      v-for="item in result.hits"
      :key="item.chunk_id"
      class="search-hit"
    >
      <button
        class="text-button"
        type="button"
        @click="selected = item"
      >
        {{ item.title }}
      </button>
      <p class="muted">
        文档版本 {{ item.version_no }} · 适用 {{ item.applicable_versions.join('、') }} ·
        {{ locatorText(item.locator) }}
      </p>
      <p class="hit-excerpt">{{ item.excerpt }}</p>
      <button
        type="button"
        class="button"
        @click="selected = item"
      >
        查看来源片段
      </button>
    </article>
  </section>
  <p
    v-else-if="!busy && !error"
    class="muted"
  >
    输入问题开始搜索；这里展示原文片段，问答工作台会进一步组织带引用的回答。
  </p>
  <CitationDrawer
    :space-id="sid"
    :hit="selected"
    @close="selected = undefined"
  />
</template>

<style scoped>
.search-form {
  display: grid;
  grid-template-columns: minmax(200px, 1fr) 180px 180px auto;
  align-items: end;
  gap: 16px;
}
.search-form label {
  display: grid;
  gap: 8px;
}
.form-help {
  grid-column: 1 / -1;
  margin: 0;
}
.search-hit {
  padding-block: 20px;
  border-top: 1px solid #dce1e6;
}
.text-button {
  background: transparent;
  border: 0;
  padding: 0;
  text-align: left;
  color: #34445a;
  font-weight: 600;
  font-size: 16px;
  text-decoration: underline;
}
.hit-excerpt {
  max-width: 75ch;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
@media (max-width: 1100px) {
  .search-form {
    grid-template-columns: 1fr 1fr;
  }
  .search-query {
    grid-column: 1 / -1;
  }
}
@media (max-width: 640px) {
  .search-form {
    grid-template-columns: 1fr;
  }
}
</style>
