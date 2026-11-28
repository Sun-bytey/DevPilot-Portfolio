import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../src/api/client';
import { useApproval } from '../src/composables/useApproval';
import { decideApproval, editApproval, type Approval } from '../src/api/runs';

vi.mock('../src/api/runs', () => ({ decideApproval: vi.fn(), editApproval: vi.fn() }));
const approval = {
  id: 'approval-2',
  draft_revision: 2,
  payload_hash: 'new-hash',
  payload: { title: '最终载荷' },
} as Approval;
afterEach(() => vi.resetAllMocks());
describe('人工审批动作', () => {
  it('批准只提交审阅版本，网络错误重试复用同一幂等键', async () => {
    vi.mocked(decideApproval)
      .mockRejectedValueOnce(new ApiError(0, 'NETWORK_ERROR', '请求中断'))
      .mockResolvedValueOnce({} as never);
    const refresh = vi.fn();
    const state = useApproval(refresh);
    await state.act(approval, 'approve');
    expect(state.error.value).toContain('请求中断');
    await state.act(approval, 'approve');
    const calls = vi.mocked(decideApproval).mock.calls;
    expect(calls[0][0]).toBe(approval);
    expect(calls[0][2]).toBe(calls[1][2]);
    expect(refresh).toHaveBeenCalledOnce();
  });
  it('旧草稿冲突保留错误并阻止继续批准，触发重新加载', async () => {
    vi.mocked(decideApproval).mockRejectedValue(
      new ApiError(409, 'APPROVAL_CONFLICT', '草稿已变化'),
    );
    const refresh = vi.fn();
    const state = useApproval(refresh);
    await state.act(approval, 'approve');
    await state.act(approval, 'approve');
    expect(state.conflict.value).toBe(true);
    expect(decideApproval).toHaveBeenCalledOnce();
    expect(refresh).toHaveBeenCalledOnce();
  });
  it('保存修改独立于批准，不隐式调用决策接口', async () => {
    vi.mocked(editApproval).mockResolvedValue(approval);
    const state = useApproval(vi.fn());
    await state.act(approval, 'approve', approval.payload);
    expect(editApproval).toHaveBeenCalledWith(approval, approval.payload);
    expect(decideApproval).not.toHaveBeenCalled();
    expect(state.savedApproval.value).toEqual(approval);
  });
  it('后台刷新尚未完成时仍保留保存接口返回的新修订', async () => {
    const updated = {
      ...approval,
      id: 'approval-3',
      draft_revision: 3,
      payload_hash: 'latest-hash',
    };
    vi.mocked(editApproval).mockResolvedValue(updated);
    const state = useApproval(() => {});
    await state.act(approval, 'approve', approval.payload);
    expect(state.savedApproval.value).toEqual(updated);
    expect(state.busy.value).toBe(false);
  });
});
