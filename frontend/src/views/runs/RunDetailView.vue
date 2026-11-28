<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import { ApiError, errorMessage } from '../../api/client';
import { activeRun, getRun, getRunTelemetry, type Run, type RunTelemetry } from '../../api/runs';
import { getSpace, type Space } from '../../api/spaces';
import CitationDrawer from '../../components/CitationDrawer.vue';
import RunResult from '../../components/RunResult.vue';
import RunMetrics from '../../components/RunMetrics.vue';
import { useSpaceStore } from '../../stores/space';
import { useRunEvents } from '../../composables/useRunEvents';
import { mergeRunSnapshot } from '../../stores/run';
const route = useRoute();
const spaces = useSpaceStore();
const sid = computed(() => String(route.params.spaceId));
const rid = computed(() => String(route.params.runId));
const run = ref<Run | null>(null);
const telemetry = ref<RunTelemetry | null>(null);
const telemetryError = ref('');
const space = ref<Space | null>(null);
const error = ref('');
const loading = ref(false);
const selected = ref<string>();
const { error: streamError } = useRunEvents(run, () => void load());
let controller: AbortController | undefined;
let generation = 0;
let metricsRequest = 0;
let settledMetricsRequest = 0;
let timer: ReturnType<typeof setTimeout> | undefined;
let alive = true;
async function load(initial = false) {
  if (window.document.hidden && !initial) {
    schedule();
    return;
  }
  if (initial) {
    controller?.abort();
    controller = new AbortController();
    ++generation;
    run.value = null;
    telemetry.value = null;
    telemetryError.value = '';
    selected.value = undefined;
    loading.value = true;
  }
  const sequence = generation;
  const request = ++metricsRequest;
  try {
    const response = await getRun(rid.value, controller?.signal);
    if (response.space_id !== sid.value) throw new Error('运行不属于当前空间。');
    if (sequence !== generation) return;
    run.value = mergeRunSnapshot(run.value, response);
    error.value = '';
    try {
      const metrics = await getRunTelemetry(rid.value, controller?.signal);
      if (sequence !== generation) return;
      if (request >= settledMetricsRequest) {
        settledMetricsRequest = request;
        telemetry.value = metrics;
        telemetryError.value = '';
      }
    } catch (reason) {
      if (sequence !== generation) return;
      if (request >= settledMetricsRequest) {
        settledMetricsRequest = request;
        telemetry.value = null;
        telemetryError.value = errorMessage(reason);
      }
    }
    if (initial) {
      [space.value] = await Promise.all([getSpace(sid.value), spaces.load()]);
    }
  } catch (reason) {
    if (sequence === generation) {
      error.value = errorMessage(reason);
      if (reason instanceof ApiError && [403, 404].includes(reason.status)) {
        run.value = null;
        telemetry.value = null;
        selected.value = undefined;
      }
    }
  } finally {
    if (sequence === generation) {
      loading.value = false;
      schedule();
    }
  }
}
function schedule() {
  clearTimeout(timer);
  if (alive && run.value)
    timer = setTimeout(() => void load(), error.value ? 5000 : activeRun(run.value) ? 2000 : 4000);
}
watch(
  () => [sid.value, rid.value],
  () => void load(true),
  { immediate: true },
);
onBeforeUnmount(() => {
  alive = false;
  ++generation;
  clearTimeout(timer);
  controller?.abort();
});
</script>

<template>
  <div class="page-header">
    <div>
      <h1>运行详情</h1>
      <p class="muted">{{ space?.name }} · 已持久化的本次问答与证据。</p>
    </div>
    <button
      type="button"
      :disabled="loading"
      class="button"
      @click="load()"
    >
      刷新运行
    </button>
  </div>
  <p>
    <RouterLink :to="`/s/${sid}/runs`">返回我的运行历史</RouterLink
    ><template v-if="run">
      ·
      <RouterLink
        :to="{ path: `/s/${sid}/workspace/${run.conversation_id}`, query: { run: run.id } }"
        >返回所属会话</RouterLink
      ></template
    >
    <template v-if="telemetry"> · <a href="#run-metrics">查看调用与费用</a></template>
  </p>
  <p
    v-if="loading"
    role="status"
  >
    正在读取运行…
  </p>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
  </p>
  <div
    v-if="run"
    class="surface rag-section"
  >
    <RunResult
      :run="run"
      @cite="selected = $event"
      @refresh="load()"
      @update="run = mergeRunSnapshot(run, $event)"
    />
    <p
      v-if="streamError"
      class="notice"
      role="status"
    >
      {{ streamError }}
    </p>
  </div>
  <p
    v-if="run && telemetryError"
    class="error-message"
    role="alert"
  >
    调用记录读取失败：{{ telemetryError }} 可刷新运行重试。
  </p>
  <RunMetrics
    v-if="run && telemetry"
    :telemetry="telemetry"
    :source-unavailable="run.source_unavailable"
  />
  <CitationDrawer
    :space-id="sid"
    :run-id="run?.id"
    :evidence-id="selected"
    @close="selected = undefined"
  />
</template>
