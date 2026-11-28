import type { components } from './generated/schema';
import { apiRequest } from './client';

export type Issue = components['schemas']['IssueDetail'];
export type IssueSnapshot = components['schemas']['IssueSnapshot'];
export type IssueSummary = components['schemas']['IssueSummary'];
export type IssueInput = components['schemas']['IssueCreate'];
export type Status = components['schemas']['IssueStatus'];
export type Priority = components['schemas']['Priority'];
export type Assignee = components['schemas']['AssigneeOption'];
export type Revision = components['schemas']['RevisionSummary'];
export type Comment = components['schemas']['CommentSummary'];
export const statusLabels: Record<Status, string> = {
  open: '待处理',
  in_progress: '处理中',
  resolved: '已解决',
  closed: '已关闭',
};
export const priorityLabels: Record<Priority, string> = {
  low: '低',
  medium: '中',
  high: '高',
  critical: '紧急',
};
export const transitions: Record<Status, Status[]> = {
  open: ['in_progress'],
  in_progress: ['resolved'],
  resolved: ['closed', 'open'],
  closed: ['open'],
};
export type Filters = {
  query: string;
  status: Status | '';
  priority: Priority | '';
  assignee_id: string;
};
const base = (sid: string) => `/spaces/${sid}/issues`;
export function listIssues(sid: string, filters: Filters, cursor?: string, signal?: AbortSignal) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters))
    if (value.trim()) params.set(key, value.trim());
  if (cursor) params.set('cursor', cursor);
  return apiRequest<components['schemas']['IssueList']>(`${base(sid)}?${params}`, { signal });
}
export const getIssue = (sid: string, iid: string, signal?: AbortSignal) =>
  apiRequest<Issue>(`${base(sid)}/${iid}`, { signal });
export const createIssue = (sid: string, body: IssueInput, key: string) =>
  apiRequest<Issue>(base(sid), {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify(body),
  });
export const updateIssue = (sid: string, iid: string, body: IssueInput, revision: number) =>
  apiRequest<Issue>(`${base(sid)}/${iid}`, {
    method: 'PATCH',
    body: JSON.stringify({ ...body, expected_revision: revision }),
  });
export const transitionIssue = (
  sid: string,
  iid: string,
  target: Status,
  reason: string | null,
  revision: number,
  key: string,
) =>
  apiRequest<Issue>(`${base(sid)}/${iid}/transition`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ target_status: target, reason, expected_revision: revision }),
  });
export const listHistory = (sid: string, iid: string, cursor?: number, signal?: AbortSignal) =>
  apiRequest<components['schemas']['RevisionList']>(
    `${base(sid)}/${iid}/revisions${cursor ? `?cursor=${cursor}` : ''}`,
    { signal },
  );
export const listComments = (sid: string, iid: string, cursor?: string, signal?: AbortSignal) =>
  apiRequest<components['schemas']['CommentList']>(
    `${base(sid)}/${iid}/comments${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`,
    { signal },
  );
export const addComment = (sid: string, iid: string, body: string, key: string) =>
  apiRequest<Comment>(`${base(sid)}/${iid}/comments`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ body }),
  });
export async function listAssignees(sid: string, signal?: AbortSignal): Promise<Assignee[]> {
  const items: Assignee[] = [];
  let cursor: string | null | undefined;
  do {
    const result = await apiRequest<components['schemas']['AssigneeList']>(
      `${base(sid)}/assignees?limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`,
      { signal },
    );
    items.push(...result.items);
    cursor = result.next_cursor;
  } while (cursor);
  return items;
}
export function formInput(
  title: string,
  description: string,
  steps: string,
  criteria: string,
  priority: Priority,
  assignee: string,
): IssueInput {
  const lines = (value: string) =>
    value
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  const result: IssueInput = {
    title: title.trim(),
    description: description.trim(),
    reproduction_steps: lines(steps),
    acceptance_criteria: lines(criteria),
    priority,
    assignee_id: assignee || null,
  };
  if (result.title.length < 5 || result.title.length > 120)
    throw new Error('标题需要 5–120 个字符。');
  if (!result.description || result.description.length > 10000)
    throw new Error('描述需要 1–10000 个字符。');
  for (const [name, values] of [
    ['复现步骤', result.reproduction_steps],
    ['验收条件', result.acceptance_criteria],
  ] as const) {
    if (!values.length || values.length > 20 || values.some((value) => value.length > 500))
      throw new Error(`${name}需要 1–20 项，每项不超过 500 个字符。`);
  }
  return result;
}
