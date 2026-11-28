import type { components } from './generated/schema';
import { apiRequest, apiResponse } from './client';

export type Document = components['schemas']['DocumentSummary'];
export type Version = components['schemas']['VersionSummary'];
export type UploadResult = components['schemas']['UploadResult'];
export type Job = components['schemas']['JobSummary'];
export const processing = (version: Version) =>
  ['pending', 'parsing', 'embedding'].includes(version.index_status);
export const getVersion = (sid: string, vid: string, signal?: AbortSignal) =>
  apiRequest<components['schemas']['VersionDetail']>(`${base(sid)}/versions/${vid}`, { signal });
export const getJob = (sid: string, jid: string, signal?: AbortSignal) =>
  apiRequest<Job>(`${base(sid)}/jobs/${jid}`, { signal });
export const retryIndex = (sid: string, vid: string, key: string) =>
  apiRequest<Job>(`${base(sid)}/versions/${vid}/retry-index`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
  });
export const indexError = (code: string) =>
  ({
    BROKER_UNAVAILABLE: '消息队列暂时不可用，系统会自动补投。',
    SOURCE_UNAVAILABLE: '原文无法读取，请重新上传资料。',
    SOURCE_CHECKSUM_MISMATCH: '原文校验失败，请重新上传资料。',
    CHUNK_LIMIT_EXCEEDED: '片段数量超过空间容量，请整理资料后重试。',
    INDEX_CONFIG_MISMATCH: '索引配置已变化，请使用当前配置上传新版本。',
    EMBEDDING_PROFILE_MISMATCH: '向量模型配置与空间不一致，请联系管理员。',
    MODEL_TIMEOUT: '本机向量模型处理超时，可以重试。',
    MODEL_SCHEMA_INVALID: '向量模型返回不完整，可以重试。',
    EMBEDDING_SHAPE_MISMATCH: '向量模型返回数量或维度不匹配，可以重试。',
    RECOVERY_LIMIT: '多次恢复仍未完成，请检查后台服务后重试。',
  })[code] ?? '处理未完成，请检查后台服务后重试。';
export const statusLabels: Record<Version['index_status'], string> = {
  pending: '等待处理',
  parsing: '正在解析',
  embedding: '正在生成索引',
  ready: '可检索',
  failed: '处理失败',
  discarded: '已停止使用',
};
const base = (sid: string) => `/spaces/${sid}`;
export const listDocuments = (sid: string, cursor?: string, signal?: AbortSignal) =>
  apiRequest<components['schemas']['DocumentList']>(
    `${base(sid)}/documents${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`,
    { signal },
  );
export const getDocument = (sid: string, did: string, signal?: AbortSignal) =>
  apiRequest<Document>(`${base(sid)}/documents/${did}`, { signal });
export const listVersions = (sid: string, did: string, cursor?: number, signal?: AbortSignal) =>
  apiRequest<components['schemas']['VersionList']>(
    `${base(sid)}/documents/${did}/versions${cursor ? `?cursor=${cursor}` : ''}`,
    { signal },
  );
export const deleteDocument = (sid: string, did: string, revision: number) =>
  apiRequest<void>(`${base(sid)}/documents/${did}?expected_revision=${revision}`, {
    method: 'DELETE',
  });
export function versionTags(value: string): string[] {
  const tags = [...new Set((value.trim() || '*').split(',').map((item) => item.trim()))].sort();
  if (
    tags.length > 30 ||
    tags.some((tag) => !tag || tag.length > 100) ||
    (tags.includes('*') && tags.length > 1)
  )
    throw new Error('业务版本最多 30 项；通用版本 * 不与其他版本混用。');
  return tags;
}
export function upload(
  sid: string,
  file: File,
  title: string,
  tags: string[],
  key: string,
  did?: string,
) {
  const body = new FormData();
  body.set('file', file);
  body.set('applicable_versions', JSON.stringify(tags));
  if (!did) body.set('title', title.trim());
  return apiRequest<UploadResult>(`${base(sid)}/documents${did ? `/${did}/versions` : ''}`, {
    method: 'POST',
    body,
    headers: { 'Idempotency-Key': key },
    signal: AbortSignal.timeout(120000),
  });
}
export async function download(sid: string, version: Version) {
  const response = await apiResponse(`${base(sid)}/versions/${version.id}/source`);
  const url = URL.createObjectURL(await response.blob());
  try {
    const link = document.createElement('a');
    link.href = url;
    link.download = version.filename;
    link.click();
  } finally {
    URL.revokeObjectURL(url);
  }
}
