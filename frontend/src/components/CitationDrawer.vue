<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { errorMessage } from '../api/client';
import {
  getEvidence,
  locatorText,
  type SearchHit,
  type EvidenceSource,
  type IssueEvidence,
} from '../api/runs';
import { download, getVersion } from '../api/knowledge';
import { RouterLink } from 'vue-router';

const props = defineProps<{
  spaceId: string;
  runId?: string;
  evidenceId?: string;
  hit?: SearchHit;
}>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement | null>(null);
const source = ref<EvidenceSource | null>(null);
const issueSource = computed(() =>
  source.value && 'issue_id' in source.value ? (source.value as IssueEvidence) : null,
);
const documentSource = computed(() =>
  source.value && !('issue_id' in source.value) ? (source.value as SearchHit) : null,
);
const issueSnapshot = computed(() =>
  issueSource.value
    ? (JSON.parse(issueSource.value.excerpt) as {
        description: string;
        reproduction_steps: string[];
        acceptance_criteria: string[];
      })
    : null,
);
const loading = ref(false);
const busy = ref(false);
const error = ref('');
const unavailable = ref(false);
const label = ref('来源证据');
let controller: AbortController | undefined;
let generation = 0;
const open = computed(() => Boolean(props.evidenceId || props.hit));
watch(
  () => [props.evidenceId, props.runId, props.hit, props.spaceId],
  async () => {
    controller?.abort();
    const sequence = ++generation;
    source.value = null;
    error.value = '';
    unavailable.value = false;
    await nextTick();
    if (!open.value) {
      dialog.value?.close();
      return;
    }
    if (!dialog.value?.open) dialog.value?.showModal();
    loading.value = true;
    controller = new AbortController();
    try {
      if (props.runId && props.evidenceId) {
        const result = await getEvidence(props.runId, props.evidenceId, controller.signal);
        if (sequence !== generation) return;
        label.value = result.label;
        unavailable.value = result.source_unavailable;
        source.value = result.source as EvidenceSource | null;
      } else if (props.hit) {
        await getVersion(props.spaceId, props.hit.version_id, controller.signal);
        if (sequence !== generation) return;
        label.value = '搜索来源';
        source.value = props.hit;
      }
    } catch (reason) {
      if (sequence === generation) error.value = errorMessage(reason);
    } finally {
      if (sequence === generation) loading.value = false;
    }
  },
  { immediate: true },
);
async function original() {
  if (!documentSource.value) return;
  busy.value = true;
  error.value = '';
  try {
    await download(props.spaceId, await getVersion(props.spaceId, documentSource.value.version_id));
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
onBeforeUnmount(() => {
  controller?.abort();
  dialog.value?.close();
});
</script>

<template>
  <dialog
    ref="dialog"
    class="citation-drawer"
    aria-labelledby="citation-title"
    @cancel.prevent="emit('close')"
    @close="emit('close')"
  >
    <header class="drawer-header">
      <h2 id="citation-title">{{ label }}</h2>
      <button
        type="button"
        class="button"
        @click="emit('close')"
      >
        关闭证据
      </button>
    </header>
    <p
      v-if="loading"
      role="status"
    >
      正在核对来源权限…
    </p>
    <p
      v-else-if="unavailable"
      class="notice"
      role="status"
    >
      来源已删除或不可访问，正文已隐藏。
    </p>
    <p
      v-if="error"
      class="error-message"
      role="alert"
    >
      {{ error }}
    </p>
    <template v-if="source && !loading">
      <h3>{{ source.title }}</h3>
      <p
        v-if="documentSource"
        class="muted"
      >
        文档版本 {{ documentSource.version_no }} · 适用
        {{ documentSource.applicable_versions.join('、') }} ·
        {{ locatorText(documentSource.locator) }}
      </p>
      <p
        v-if="documentSource?.heading_path.length"
        class="muted"
      >
        {{ documentSource.heading_path.join(' / ') }}
      </p>
      <template v-if="issueSource && issueSnapshot">
        <p class="muted">
          {{ issueSource.issue_no }} · 修订 {{ issueSource.revision }} · 观察于
          {{ new Date(issueSource.observed_at).toLocaleString() }}
        </p>
        <p
          v-if="issueSource.source_stale"
          class="notice"
        >
          工单已更新到修订 {{ issueSource.current_revision }}，下方保留本次分析观察到的修订
          {{ issueSource.revision }}。
        </p>
        <p>{{ issueSnapshot.description }}</p>
        <h4>复现步骤</h4>
        <ol>
          <li
            v-for="(step, index) in issueSnapshot.reproduction_steps"
            :key="index"
          >
            {{ step }}
          </li>
        </ol>
        <h4>验收标准</h4>
        <ol>
          <li
            v-for="(criterion, index) in issueSnapshot.acceptance_criteria"
            :key="index"
          >
            {{ criterion }}
          </li>
        </ol>
        <RouterLink :to="`/s/${spaceId}/issues/${issueSource.issue_id}`">查看当前工单</RouterLink>
      </template>
      <pre
        v-else
        class="source-excerpt"
        >{{ source.excerpt }}</pre>
      <button
        v-if="documentSource"
        type="button"
        :disabled="busy"
        class="button"
        @click="original"
      >
        {{ busy ? '正在下载…' : '下载此版本原文' }}
      </button>
      <p class="muted">引用有效表示来源存在，结论是否得到支持仍需核对原文。</p>
    </template>
  </dialog>
</template>

<style scoped>
.citation-drawer {
  box-sizing: border-box;
  position: fixed;
  margin: 0 0 0 auto;
  height: 100dvh;
  max-height: 100dvh;
  width: min(620px, 100%);
  max-width: 100%;
  border: 0;
  border-left: 1px solid #dce1e6;
  padding: 24px;
  background: #fff;
  color: #20262d;
}
.citation-drawer::backdrop {
  background: rgb(32 38 45 / 35%);
}
.drawer-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.source-excerpt {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-family: inherit;
  line-height: 1.7;
  border-block: 1px solid #dce1e6;
  padding-block: 20px;
}
@media (max-width: 640px) {
  .citation-drawer {
    padding: 18px;
  }
}
</style>
