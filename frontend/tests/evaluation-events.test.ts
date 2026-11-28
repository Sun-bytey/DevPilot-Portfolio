import { readFileSync } from 'node:fs';
import { afterEach, expect, it, vi } from 'vitest';
import { effectScope, nextTick, ref } from 'vue';
import type { Run } from '../src/api/runs';
import { getRun } from '../src/api/runs';
import { useRunEvents } from '../src/composables/useRunEvents';

const cleanup = vi.hoisted(() => [] as Array<() => void>);
vi.mock('../src/api/runs', async (original) => ({
  ...(await original<typeof import('../src/api/runs')>()),
  getRun: vi.fn(),
}));
vi.mock('vue', async (original) => ({
  ...(await original<typeof import('vue')>()),
  onBeforeUnmount: (fn: () => void) => cleanup.push(fn),
}));

class Events {
  static current: Events;
  listeners = new Map<string, (event: unknown) => void>();
  closed = false;
  constructor() {
    Events.current = this;
  }
  addEventListener(type: string, fn: (event: unknown) => void) {
    this.listeners.set(type, fn);
  }
  close() {
    this.closed = true;
  }
}

afterEach(() => {
  cleanup.splice(0).forEach((fn) => fn());
  vi.unstubAllGlobals();
  vi.mocked(getRun).mockReset();
});

it('将捕获的SSE或明确的确定性夹具回放给生产客户端，逐事件重复不重复刷新', async () => {
  const path = process.env.DEVPILOT_EVAL_EVENTS_PATH;
  const fixture = path
    ? JSON.parse(readFileSync(path, 'utf8'))
    : {
        initial: { id: 'deterministic-fixture', status: 'running', last_seq: 0 },
        final: { id: 'deterministic-fixture', status: 'cancelled', last_seq: 8, revision: 2 },
        events: [
          { type: 'run.started', seq: 1 },
          { type: 'planner.schema_invalid', seq: 2 },
          { type: 'specialist.tool_batch_rejected', seq: 3 },
          { type: 'specialist.schema_invalid', seq: 4 },
          { type: 'merge.schema_invalid', seq: 5 },
          { type: 'draft.preparation_reviewed', seq: 6 },
          { type: 'approval.required', seq: 7 },
          { type: 'run.cancelled', seq: 8 },
        ],
      };
  vi.stubGlobal('EventSource', Events);
  vi.mocked(getRun).mockResolvedValue(fixture.final as Run);
  const scope = effectScope();
  const run = ref(fixture.initial as Run);
  const refresh = vi.fn();
  scope.run(() => useRunEvents(run, refresh));
  const stream = Events.current;
  for (const event of fixture.events as Array<{ type: string; seq: number; data?: unknown }>) {
    const message = {
      lastEventId: String(event.seq),
      data: JSON.stringify(event.data ?? { run_id: run.value.id, seq: event.seq }),
    };
    if (!path) expect(stream.listeners.has(event.type)).toBe(true);
    stream.listeners.get(event.type)?.(message);
    const count = refresh.mock.calls.length;
    stream.listeners.get(event.type)?.(message);
    expect(refresh.mock.calls.length).toBe(count);
    await nextTick();
  }
  await nextTick();
  expect(run.value.last_seq).toBe(fixture.events.at(-1).seq);
  expect(stream.closed).toBe(true);
  scope.stop();
});
