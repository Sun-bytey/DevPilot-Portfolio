export {};
import { apiRequest } from './client';
import type { components } from './generated/schema';

export type Memory = components['schemas']['MemorySummary'];
export type MemoryInput = components['schemas']['MemoryCreate'];
export function listMemories(sid: string, cursor?: string, signal?: AbortSignal) {
  return apiRequest<components['schemas']['MemoryList']>(
    `/spaces/${sid}/memories${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`,
    { signal },
  );
}
export function createMemory(sid: string, data: MemoryInput, key: string) {
  return apiRequest<Memory>(`/spaces/${sid}/memories`, {
    method: 'POST',
    body: JSON.stringify(data),
    headers: { 'Idempotency-Key': key },
  });
}
export function updateMemory(sid: string, memory: Memory, data: MemoryInput) {
  return apiRequest<Memory>(`/spaces/${sid}/memories/${memory.id}`, {
    method: 'PATCH',
    body: JSON.stringify({ ...data, expected_revision: memory.revision }),
  });
}
export function confirmMemory(sid: string, memory: Memory) {
  return apiRequest<Memory>(`/spaces/${sid}/memories/${memory.id}/confirm`, {
    method: 'POST',
    body: JSON.stringify({ expected_revision: memory.revision }),
  });
}
export function deleteMemory(sid: string, memory: Memory) {
  return apiRequest<Memory>(
    `/spaces/${sid}/memories/${memory.id}?expected_revision=${memory.revision}`,
    { method: 'DELETE' },
  );
}
