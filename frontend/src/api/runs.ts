export {};
import { apiRequest } from './client';
import type { components } from './generated/schema';

export type Run = components['schemas']['RunSummary'];
export type RunTelemetry = components['schemas']['RunTelemetry'];
export type Approval = components['schemas']['ApprovalSummary'];
export type IssueDraft = components['schemas']['IssueDraft'];
export type Analysis = components['schemas']['AnalysisResult'];
export type RetrievalConfig = components['schemas']['RetrievalConfig'];
export type Evidence = components['schemas']['EvidenceDetail'];
export type SearchHit = components['schemas']['SearchHit'];
export type SearchResult = components['schemas']['SearchResult'];
export type IssueEvidence = {
  kind: 'issue';
  issue_id: string;
  issue_no: string;
  title: string;
  revision: number;
  current_revision: number;
  source_stale: boolean;
  observed_at: string;
  excerpt: string;
  locator: Record<string, unknown>;
  content_hash: string;
};
export type EvidenceSource = SearchHit | IssueEvidence;
export const statusLabels: Record<string, string> = {
  queued: '排队中',
  running: '正在分析',
  succeeded: '已完成',
  failed: '处理失败',
  cancelled: '已取消',
  cancelling: '正在取消',
  waiting_approval: '等待批准',
};
export const activeRun = (run: Run) =>
  ['queued', 'running', 'cancelling', 'waiting_approval'].includes(run.status);
export function getRun(rid: string, signal?: AbortSignal) {
  return apiRequest<Run>(`/runs/${rid}`, { signal });
}
export function getRunTelemetry(rid: string, signal?: AbortSignal) {
  return apiRequest<RunTelemetry>(`/runs/${rid}/telemetry`, { signal });
}
export function editApproval(approval: Approval, payload: IssueDraft) {
  return apiRequest<Approval>(`/approvals/${approval.id}`, {
    method: 'PATCH',
    body: JSON.stringify({ expected_revision: approval.draft_revision, payload }),
  });
}
export function decideApproval(approval: Approval, decision: 'approve' | 'reject', key: string) {
  return apiRequest<Run>(`/approvals/${approval.id}/decision`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({
      decision,
      expected_revision: approval.draft_revision,
      payload_hash: approval.payload_hash,
    }),
  });
}
export function cancelRun(rid: string) {
  return apiRequest<Run>(`/runs/${rid}/cancel`, { method: 'POST' });
}
export function retryRun(rid: string, key: string) {
  return apiRequest<Run>(`/runs/${rid}/retry`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
  });
}
export function listRuns(sid: string, cid?: string, cursor?: string, signal?: AbortSignal) {
  const params = new URLSearchParams();
  if (cid) params.set('conversation_id', cid);
  if (cursor) params.set('cursor', cursor);
  return apiRequest<components['schemas']['RunList']>(`/spaces/${sid}/runs?${params}`, { signal });
}
export function createRun(
  cid: string,
  input: string,
  productVersion: string,
  mode: RetrievalConfig['mode'],
  key: string,
  agentMode: 'rag' | 'single' | 'multi' = 'rag',
) {
  return apiRequest<Run>(`/conversations/${cid}/runs`, {
    method: 'POST',
    body: JSON.stringify({
      input,
      product_version: productVersion.trim() || null,
      config: { mode },
      agent_mode: agentMode,
    }),
    headers: { 'Idempotency-Key': key },
  });
}
export function search(
  sid: string,
  query: string,
  productVersion: string,
  mode: RetrievalConfig['mode'],
  signal?: AbortSignal,
) {
  return apiRequest<SearchResult>(`/spaces/${sid}/search`, {
    method: 'POST',
    body: JSON.stringify({
      query,
      product_version: productVersion.trim() || null,
      config: { mode },
    }),
    signal: signal ?? AbortSignal.timeout(90000),
  });
}
export function getEvidence(rid: string, eid: string, signal?: AbortSignal) {
  return apiRequest<Evidence>(`/runs/${rid}/evidence/${eid}`, { signal });
}
export function locatorText(locator: Record<string, unknown>): string {
  if (locator.page_start)
    return `物理页 ${locator.page_start}–${locator.page_end ?? locator.page_start}`;
  if (locator.line_start)
    return `行 ${locator.line_start}–${locator.line_end ?? locator.line_start}`;
  return '来源定位';
}
