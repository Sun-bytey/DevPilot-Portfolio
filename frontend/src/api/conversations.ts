export {};
import { apiRequest } from './client';
import type { components } from './generated/schema';

export type Conversation = components['schemas']['ConversationSummary'];
export type ConversationDetail = components['schemas']['ConversationDetail'];
export function listConversations(sid: string, cursor?: string, signal?: AbortSignal) {
  return apiRequest<components['schemas']['ConversationList']>(
    `/spaces/${sid}/conversations${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`,
    { signal },
  );
}
export function createConversation(sid: string, title: string, key: string) {
  return apiRequest<Conversation>(`/spaces/${sid}/conversations`, {
    method: 'POST',
    body: JSON.stringify({ title }),
    headers: { 'Idempotency-Key': key },
  });
}
export function conversation(cid: string, signal?: AbortSignal) {
  return apiRequest<ConversationDetail>(`/conversations/${cid}`, { signal });
}
export function clearContext(cid: string, revision: number, key: string) {
  return apiRequest<Conversation>(`/conversations/${cid}/clear-context`, {
    method: 'POST',
    body: JSON.stringify({ expected_context_revision: revision }),
    headers: { 'Idempotency-Key': key },
  });
}
