import { afterEach, describe, expect, it, vi } from 'vitest';
import { effectScope, nextTick, ref } from 'vue';
import { useRunEvents } from '../src/composables/useRunEvents';
import type { Run } from '../src/api/runs';
import { getRun } from '../src/api/runs';
import { ApiError } from '../src/api/client';
import { mergeRunSnapshot } from '../src/stores/run';

vi.mock('../src/api/runs', async (original) => ({
  ...(await original<typeof import('../src/api/runs')>()),
  getRun: vi.fn(),
}));

const cleanup = vi.hoisted(() => [] as Array<() => void>);
vi.mock('vue', async (original) => ({
  ...(await original<typeof import('vue')>()),
  onBeforeUnmount: (fn: () => void) => cleanup.push(fn),
}));
class Events {
  static all: Events[] = [];
  listeners = new Map<string, (event: unknown) => void>();
  onopen?: () => void;
  onerror?: () => void;
  closed = false;
  constructor(public url: string) {
    Events.all.push(this);
  }
  addEventListener(type: string, fn: (event: unknown) => void) {
    this.listeners.set(type, fn);
  }
  close() {
    this.closed = true;
  }
  send(type: string, id: number, rid: string) {
    this.listeners.get(type)?.({
      lastEventId: String(id),
      data: JSON.stringify({ run_id: rid, seq: id }),
    });
  }
}
afterEach(() => {
  cleanup.splice(0).forEach((fn) => fn());
  Events.all = [];
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.mocked(getRun).mockReset();
});
describe('运行事件连接', () => {
  it('从快照游标补读并对重复事件去重，完成后关闭', () => {
    vi.stubGlobal('EventSource', Events);
    const scope = effectScope();
    const run = ref({ id: 'a', status: 'running', last_seq: 3 } as Run);
    const refresh = vi.fn();
    scope.run(() => useRunEvents(run, refresh));
    const stream = Events.all[0];
    expect(stream.url).toContain('after_seq=3');
    stream.send('issue.created', 4, 'a');
    stream.send('issue.created', 4, 'a');
    expect(refresh).toHaveBeenCalledOnce();
    stream.send('run.completed', 5, 'a');
    expect(stream.closed).toBe(true);
    scope.stop();
  });
  it('切换任务关闭旧连接并忽略旧事件，卸载清理当前连接', async () => {
    vi.stubGlobal('EventSource', Events);
    const scope = effectScope();
    const run = ref({ id: 'a', status: 'running', last_seq: 0 } as Run);
    const refresh = vi.fn();
    scope.run(() => useRunEvents(run, refresh));
    const old = Events.all[0];
    run.value = { id: 'b', status: 'queued', last_seq: 1 } as Run;
    await nextTick();
    expect(old.closed).toBe(true);
    old.send('issue.created', 10, 'a');
    expect(refresh).not.toHaveBeenCalled();
    cleanup.splice(0).forEach((fn) => fn());
    expect(Events.all[1].closed).toBe(true);
    scope.stop();
  });
  it('连接失败后从新快照游标补读，不重新创建任务', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', Events);
    const scope = effectScope();
    const run = ref({
      id: 'a',
      status: 'running',
      last_seq: 3,
      revision: 1,
      events_min_seq: 1,
    } as Run);
    vi.mocked(getRun).mockResolvedValue({ ...run.value, revision: 2, last_seq: 6 });
    scope.run(() => useRunEvents(run, vi.fn()));
    Events.all[0].onerror?.();
    expect(Events.all[0].closed).toBe(true);
    await vi.advanceTimersByTimeAsync(1000);
    expect(getRun).toHaveBeenCalledOnce();
    expect(Events.all[1].url).toContain('after_seq=6');
    scope.stop();
  });
  it('持续网络错误按1、2、5、10秒退避，卸载停止重试', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', Events);
    const scope = effectScope();
    const run = ref({ id: 'a', status: 'running', last_seq: 0 } as Run);
    vi.mocked(getRun).mockRejectedValue(new ApiError(0, 'NETWORK_ERROR', 'offline'));
    scope.run(() => useRunEvents(run, vi.fn()));
    Events.all[0].onerror?.();
    for (const [index, delay] of [1000, 2000, 5000, 10000].entries()) {
      await vi.advanceTimersByTimeAsync(delay - 1);
      expect(getRun).toHaveBeenCalledTimes(index);
      await vi.advanceTimersByTimeAsync(1);
      expect(getRun).toHaveBeenCalledTimes(index + 1);
    }
    cleanup.splice(0).forEach((fn) => fn());
    await vi.advanceTimersByTimeAsync(20000);
    expect(getRun).toHaveBeenCalledTimes(4);
    scope.stop();
  });
  it('事件历史缺口从完整快照恢复并标明历史不完整', async () => {
    vi.stubGlobal('EventSource', Events);
    const scope = effectScope();
    const run = ref({
      id: 'a',
      status: 'running',
      revision: 1,
      last_seq: 3,
      events_min_seq: 1,
    } as Run);
    vi.mocked(getRun).mockResolvedValue({
      ...run.value,
      revision: 2,
      last_seq: 9,
      events_min_seq: 6,
      history_truncated: true,
    });
    const state = scope.run(() => useRunEvents(run, vi.fn()))!;
    Events.all[0].send('tool.completed', 7, 'a');
    await vi.waitFor(() => expect(Events.all).toHaveLength(2));
    expect(state.historyMissing.value).toBe(true);
    expect(Events.all[1].url).toContain('after_seq=9');
    scope.stop();
  });
  it('权限失效清除当前运行并关闭连接', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', Events);
    const scope = effectScope();
    const run = ref<Run | null>({ id: 'a', status: 'running', last_seq: 0 } as Run);
    vi.mocked(getRun).mockRejectedValue(new ApiError(404, 'RESOURCE_NOT_FOUND', 'removed'));
    scope.run(() => useRunEvents(run, vi.fn()));
    Events.all[0].onerror?.();
    await vi.advanceTimersByTimeAsync(1000);
    expect(run.value).toBeNull();
    expect(Events.all).toHaveLength(1);
    scope.stop();
  });
  it('旧快照不会覆盖较新的审批和终态', () => {
    const current = { id: 'a', revision: 10, status: 'succeeded' } as Run;
    expect(mergeRunSnapshot(current, { id: 'a', revision: 9, status: 'running' } as Run)).toBe(
      current,
    );
  });
});
