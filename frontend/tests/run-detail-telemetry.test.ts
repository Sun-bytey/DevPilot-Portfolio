// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { reactive, ref } from 'vue';
import { flushPromises, shallowMount } from '@vue/test-utils';
import RunDetailView from '../src/views/runs/RunDetailView.vue';
import RunMetrics from '../src/components/RunMetrics.vue';
import RunResult from '../src/components/RunResult.vue';
import { getRun, getRunTelemetry, type Run, type RunTelemetry } from '../src/api/runs';
import { getSpace, type Space } from '../src/api/spaces';

const route = reactive({ params: { spaceId: 's', runId: 'a' } });
vi.mock('vue-router', async (original) => ({
  ...(await original<typeof import('vue-router')>()),
  useRoute: () => route,
}));
vi.mock('../src/api/runs', async (original) => ({
  ...(await original<typeof import('../src/api/runs')>()),
  getRun: vi.fn(),
  getRunTelemetry: vi.fn(),
}));
vi.mock('../src/api/spaces', () => ({ getSpace: vi.fn() }));
vi.mock('../src/stores/space', () => ({ useSpaceStore: () => ({ load: async () => [] }) }));
vi.mock('../src/composables/useRunEvents', () => ({ useRunEvents: () => ({ error: ref('') }) }));

let wrapper: ReturnType<typeof shallowMount> | undefined;
afterEach(() => {
  wrapper?.unmount();
  wrapper = undefined;
  vi.resetAllMocks();
  route.params.runId = 'a';
});
function metrics(id: string, value: string) {
  return { run_id: id, summary: { cost_estimate: value } } as RunTelemetry;
}
function setup() {
  vi.mocked(getRun).mockImplementation(
    async (id) =>
      ({
        id,
        space_id: 's',
        conversation_id: 'c',
        status: 'succeeded',
        revision: 1,
        last_seq: 0,
        config_snapshot: {},
        corpus_manifest: {},
        created_at: '2026-11-15T00:00:00Z',
        result: null,
      }) as Run,
  );
  vi.mocked(getSpace).mockResolvedValue({ id: 's', name: 'space-fixture' } as Space);
}

describe('运行详情的计量请求顺序', () => {
  it('同一运行的旧费用响应不能覆盖已收到的新费用', async () => {
    setup();
    let finish!: (value: RunTelemetry) => void;
    vi.mocked(getRunTelemetry)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      )
      .mockResolvedValueOnce(metrics('a', '0.2'));
    wrapper = shallowMount(RunDetailView);
    await flushPromises();
    wrapper.findComponent(RunResult).vm.$emit('refresh');
    await flushPromises();
    expect(wrapper.findComponent(RunMetrics).props('telemetry').summary.cost_estimate).toBe('0.2');
    finish(metrics('a', '0.1'));
    await flushPromises();
    expect(wrapper.findComponent(RunMetrics).props('telemetry').summary.cost_estimate).toBe('0.2');
  });

  it('切换运行后忽略旧私有计量响应', async () => {
    setup();
    let finish!: (value: RunTelemetry) => void;
    vi.mocked(getRunTelemetry)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      )
      .mockResolvedValueOnce(metrics('b', '0.3'));
    wrapper = shallowMount(RunDetailView);
    await flushPromises();
    route.params.runId = 'b';
    await flushPromises();
    finish(metrics('a', '0.1'));
    await flushPromises();
    expect(wrapper.findComponent(RunMetrics).props('telemetry').run_id).toBe('b');
  });
});
