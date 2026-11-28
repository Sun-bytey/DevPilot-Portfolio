// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, shallowMount } from '@vue/test-utils';
import RunResult from '../src/components/RunResult.vue';
import { cancelRun, retryRun, type Run } from '../src/api/runs';
import { ApiError } from '../src/api/client';

vi.mock('../src/api/runs', async (original) => ({
  ...(await original<typeof import('../src/api/runs')>()),
  cancelRun: vi.fn(),
  retryRun: vi.fn(),
}));
afterEach(() => vi.resetAllMocks());

function run(id: string, status: string): Run {
  return {
    id,
    status,
    created_at: '2026-10-29T00:00:00Z',
    input: '同任务恢复测试',
    config_snapshot: { agent_mode: 'single' },
    corpus_manifest: { product_version: 'v2.1' },
    can_retry: status === 'failed',
    events: [],
    evidence: [],
    result: null,
  } as unknown as Run;
}
describe('切换运行时的在途操作', () => {
  for (const action of ['cancel', 'retry'] as const)
    for (const outcome of ['success', 'error'] as const)
      it(`${action} 的旧 ${outcome} 响应不更新新运行`, async () => {
        let resolve!: (value: Run) => void;
        let reject!: (reason: unknown) => void;
        const pending = new Promise<Run>((done, fail) => {
          resolve = done;
          reject = fail;
        });
        vi.mocked(action === 'cancel' ? cancelRun : retryRun).mockReturnValueOnce(pending);
        const wrapper = shallowMount(RunResult, {
          props: { run: run('a', action === 'cancel' ? 'running' : 'failed') },
          global: { stubs: { RouterLink: true, RunTimeline: true, ApprovalCard: true } },
        });
        const label = action === 'cancel' ? '取消本次任务' : '恢复本次任务';
        await wrapper
          .findAll('button')
          .find((button) => button.text() === label)!
          .trigger('click');
        await wrapper.setProps({ run: run('b', 'succeeded') });
        if (outcome === 'success') resolve(run('a', 'queued'));
        else reject(new ApiError(503, 'OLD_REQUEST', '旧运行的迟到错误'));
        await flushPromises();
        expect(wrapper.emitted('update')).toBeUndefined();
        expect(wrapper.emitted('refresh')).toBeUndefined();
        expect(wrapper.text()).not.toContain('旧运行的迟到错误');
        wrapper.unmount();
      });
});
