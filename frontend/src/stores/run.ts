import type { Run } from '../api/runs';

export function mergeRunSnapshot(current: Run | null, incoming: Run): Run {
  return current?.id === incoming.id && current.revision > incoming.revision ? current : incoming;
}
