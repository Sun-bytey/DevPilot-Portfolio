import { onBeforeUnmount, ref, watch, type Ref } from 'vue';
import { ApiError } from '../api/client';
import { activeRun, getRun, type Run } from '../api/runs';
import { mergeRunSnapshot } from '../stores/run';

const types = [
  'run.queued',
  'run.started',
  'run.completed',
  'run.failed',
  'run.cancelled',
  'run.cancel_requested',
  'plan.updated',
  'planner.schema_invalid',
  'specialist.schema_invalid',
  'merge.schema_invalid',
  'decision',
  'retrieved',
  'repairing',
  'checkpoint_saved',
  'tool_started',
  'tool_completed',
  'tool.started',
  'tool.completed',
  'tool.failed',
  'specialist.tool_batch_rejected',
  'draft.preparation_reviewed',
  'draft.preparation_review_skipped',
  'approval.required',
  'approval.updated',
  'issue.created',
  'answer.delta',
  'answer.final',
];
const delays = [1000, 2000, 5000, 10000];
export function useRunEvents(run: Ref<Run | null>, refresh: () => void) {
  const connected = ref(false);
  const error = ref('');
  const historyMissing = ref(false);
  let source: EventSource | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let cursor = 0;
  let selected = '';
  let generation = 0;
  let attempts = 0;
  let controller: AbortController | undefined;
  function close() {
    source?.close();
    source = undefined;
    connected.value = false;
  }
  function cleanup() {
    ++generation;
    close();
    clearTimeout(timer);
    timer = undefined;
    controller?.abort();
  }
  function schedule() {
    clearTimeout(timer);
    if (!run.value || !activeRun(run.value)) return;
    error.value = '连接中断，正在重新读取运行并补读进度。';
    timer = setTimeout(
      () => {
        timer = undefined;
        void resync();
      },
      delays[Math.min(attempts++, delays.length - 1)],
    );
  }
  async function resync() {
    const token = generation,
      id = selected;
    controller?.abort();
    controller = new AbortController();
    try {
      const snapshot = await getRun(id, controller.signal);
      if (token !== generation || run.value?.id !== id) return;
      if (cursor < snapshot.events_min_seq - 1) historyMissing.value = true;
      run.value = mergeRunSnapshot(run.value, snapshot);
      cursor = run.value.last_seq;
      error.value = '';
      if (activeRun(run.value)) connect();
    } catch (reason) {
      if (token !== generation) return;
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) {
        cleanup();
        run.value = null;
        refresh();
        return;
      }
      schedule();
    }
  }
  function connect() {
    close();
    const next = new EventSource(`/api/v1/runs/${selected}/events?after_seq=${cursor}`);
    const token = generation;
    source = next;
    next.onopen = () => {
      if (source === next) {
        connected.value = true;
        attempts = 0;
        error.value = '';
      }
    };
    next.onerror = () => {
      if (source === next) {
        close();
        schedule();
      }
    };
    for (const type of types)
      next.addEventListener(type, (event) => {
        if (source !== next || token !== generation) return;
        const message = event as MessageEvent<string>;
        try {
          const value: unknown = JSON.parse(message.data);
          if (
            !value ||
            typeof value !== 'object' ||
            !('run_id' in value) ||
            value.run_id !== selected
          )
            return;
          const seq = Number(message.lastEventId);
          if (!Number.isSafeInteger(seq) || seq <= cursor) return;
          if (seq !== cursor + 1) {
            close();
            void resync();
            return;
          }
          cursor = seq;
          refresh();
          if (['run.completed', 'run.failed', 'run.cancelled'].includes(type)) {
            close();
            void resync();
          }
        } catch {
          close();
          void resync();
        }
      });
    next.addEventListener('access.closed', () => {
      if (source === next) {
        close();
        void resync();
      }
    });
  }
  watch(
    () => [run.value?.id, run.value?.status],
    () => {
      const current = run.value;
      if (!current) {
        cleanup();
        selected = '';
        return;
      }
      if (!activeRun(current)) {
        cleanup();
        selected = current.id;
        error.value = '';
        return;
      }
      if (selected === current.id && (source || timer)) return;
      if (selected !== current.id) {
        cleanup();
        selected = current.id;
        cursor = current.last_seq;
        attempts = 0;
        historyMissing.value = current.history_truncated ?? false;
        error.value = '';
      }
      connect();
    },
    { immediate: true },
  );
  onBeforeUnmount(cleanup);
  return { connected, error, historyMissing };
}
