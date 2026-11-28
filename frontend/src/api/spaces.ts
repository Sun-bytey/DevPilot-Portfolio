import type { components } from './generated/schema';
import { apiRequest } from './client';

export type Space = components['schemas']['SpaceSummary'];
export type Member = components['schemas']['MemberSummary'];
export type Role = components['schemas']['Role'];
export type AssignableRole = components['schemas']['MemberCreate']['role'];
export const roleLabel: Record<Role, string> = {
  owner: '所有者',
  maintainer: '维护者',
  member: '成员',
  viewer: '只读成员',
};
export const listSpaces = (cursor?: string) =>
  apiRequest<components['schemas']['SpaceList']>(
    `/spaces${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`,
  );
export const getSpace = (id: string) => apiRequest<Space>(`/spaces/${id}`);
export const createSpace = (name: string, key: string) =>
  apiRequest<Space>('/spaces', {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ name }),
  });
export const updateSpace = (id: string, body: components['schemas']['SpaceUpdate']) =>
  apiRequest<Space>(`/spaces/${id}`, { method: 'PATCH', body: JSON.stringify(body) });
export const listMembers = (id: string, cursor?: string) =>
  apiRequest<components['schemas']['MemberList']>(
    `/spaces/${id}/members${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`,
  );
export const addMember = (id: string, username: string, role: AssignableRole, key: string) =>
  apiRequest<Member>(`/spaces/${id}/members`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ username, role }),
  });
export const updateMember = (id: string, userId: string, role: AssignableRole, revision: number) =>
  apiRequest<Member>(`/spaces/${id}/members/${userId}`, {
    method: 'PATCH',
    body: JSON.stringify({ role, expected_revision: revision }),
  });
export const removeMember = (id: string, userId: string, revision: number) =>
  apiRequest<void>(`/spaces/${id}/members/${userId}?expected_revision=${revision}`, {
    method: 'DELETE',
  });
export const archiveSpace = (id: string, revision: number, key: string) =>
  apiRequest<Space>(`/spaces/${id}/archive`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ expected_revision: revision }),
  });
export const transferOwner = (id: string, userId: string, revision: number, key: string) =>
  apiRequest<Space>(`/spaces/${id}/transfer-owner`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ target_user_id: userId, expected_revision: revision }),
  });
