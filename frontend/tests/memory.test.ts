// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import MemoryView from '../src/views/memory/MemoryView.vue';
import * as api from '../src/api/memory';
import { ApiError } from '../src/api/client';

vi.mock('vue-router', async (original) => ({
  ...(await original<typeof import('vue-router')>()),
  useRoute: () => ({ params: { spaceId: 'space-a' } }),
}));
vi.mock('../src/stores/space', () => ({
  useSpaceStore: () => ({ load: vi.fn().mockResolvedValue(undefined) }),
}));
vi.mock('../src/api/spaces', () => ({
  getSpace: vi.fn().mockResolvedValue({ id: 'space-a', name: '研发资料' }),
}));
vi.mock('../src/api/memory', () => ({
  listMemories: vi.fn(),
  createMemory: vi.fn(),
  updateMemory: vi.fn(),
  confirmMemory: vi.fn(),
  deleteMemory: vi.fn(),
}));
const item = {
  id: 'memory-a',
  space_id: 'space-a',
  content: '回答使用中文',
  kind: 'preference',
  revision: 1,
  status: 'candidate',
  source_run_id: 'run-a',
  confirmed_at: null,
  created_at: '2026-10-29T00:00:00Z',
};
beforeEach(() => {
  vi.mocked(api.listMemories).mockResolvedValue({ items: [item], memory_revision: 0 });
});
afterEach(() => vi.resetAllMocks());
const open = () => mount(MemoryView, { global: { stubs: { RouterLink: true } } });
describe('个人记忆操作', () => {
  it('候选需主动确认，保存采用服务端新修订', async () => {
    const wrapper = open();
    await flushPromises();
    vi.mocked(api.confirmMemory).mockResolvedValue({ ...item, status: 'confirmed', revision: 2 });
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '确认这条记忆')!
      .trigger('click');
    await flushPromises();
    expect(api.confirmMemory).toHaveBeenCalledWith(
      'space-a',
      expect.objectContaining({ revision: 1 }),
    );
    expect(wrapper.text()).toContain('修订 2');
    expect(wrapper.findAll('button').some((button) => button.text() === '确认这条记忆')).toBe(
      false,
    );
    wrapper.unmount();
  });
  it('冲突保留修改并阻止旧修订继续提交', async () => {
    const wrapper = open();
    await flushPromises();
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '修改')!
      .trigger('click');
    await wrapper.get('#edit-content-memory-a').setValue('需要详细验收步骤');
    vi.mocked(api.updateMemory).mockRejectedValue(
      new ApiError(409, 'REVISION_CONFLICT', '记忆已更新'),
    );
    await wrapper.findAll('form')[1].trigger('submit');
    await flushPromises();
    expect((wrapper.get('#edit-content-memory-a').element as HTMLTextAreaElement).value).toBe(
      '需要详细验收步骤',
    );
    expect(
      wrapper
        .findAll('button')
        .find((button) => button.text() === '保存修改')!
        .attributes('disabled'),
    ).toBeDefined();
    expect(wrapper.text()).toContain('放弃修改并加载最新记忆');
    wrapper.unmount();
  });
  it('网络失败保留新增内容和幂等键', async () => {
    const wrapper = open();
    await flushPromises();
    await wrapper.get('#memory-content').setValue('工单列出验收标准');
    vi.mocked(api.createMemory)
      .mockRejectedValueOnce(new ApiError(0, 'NETWORK_ERROR', '网络中断'))
      .mockResolvedValueOnce({ ...item, status: 'confirmed' });
    await wrapper.findAll('form')[0].trigger('submit');
    await flushPromises();
    expect((wrapper.get('#memory-content').element as HTMLTextAreaElement).value).toBe(
      '工单列出验收标准',
    );
    await wrapper.findAll('form')[0].trigger('submit');
    await flushPromises();
    expect(vi.mocked(api.createMemory).mock.calls[0][2]).toBe(
      vi.mocked(api.createMemory).mock.calls[1][2],
    );
    wrapper.unmount();
  });
});
