// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { mount } from '@vue/test-utils';
import RunTimeline from '../src/components/RunTimeline.vue';
import { createRun, type Run } from '../src/api/runs';
import { apiRequest } from '../src/api/client';

vi.mock('../src/api/client', async (original) => ({
  ...(await original<typeof import('../src/api/client')>()),
  apiRequest: vi.fn(),
}));

describe('受限协作的请求与记录', () => {
  it('显式选择 multi 后把模式与原幂等键一并提交', async () => {
    await createRun('conversation', '核验两个独立问题', 'v2.1', 'hybrid', 'same-key', 'multi');
    const options = vi.mocked(apiRequest).mock.calls.at(-1)![1]!;
    expect(JSON.parse(String(options.body)).agent_mode).toBe('multi');
    expect(options.headers).toEqual({ 'Idempotency-Key': 'same-key' });
  });

  it('保留成功与失败子任务的实际状态和依赖，不把局部失败显示为完成', () => {
    const run = {
      events: [
        {
          seq: 1,
          type: 'delegated',
          payload: {
            tasks: [
              { role: 'research', task: '读取领取规范', depends_on: [] },
              { role: 'analysis', task: '核验边界', depends_on: ['research'] },
            ],
          },
        },
        { seq: 2, type: 'specialist.completed', payload: { specialist: 'research' } },
        { seq: 3, type: 'specialist.failed', payload: { specialist: 'analysis' } },
      ],
      tool_observations: [],
    } as unknown as Run;
    const wrapper = mount(RunTimeline, { props: { run } });
    expect(wrapper.text()).toContain('资料研究：读取领取规范');
    expect(wrapper.text()).toContain('等待前序证据');
    const states = wrapper.findAll('ol > li');
    expect(states[1].text()).toContain('子任务已完成');
    expect(states[2].text()).toContain('子任务未完成');
    expect(states[2].text()).toContain('证据分析');
    wrapper.unmount();
  });
});
