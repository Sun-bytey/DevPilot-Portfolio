import type { components } from './generated/schema';
import { apiRequest } from './client';

export type User = components['schemas']['UserSummary'];
export const me = () => apiRequest<components['schemas']['MeResponse']>('/auth/me');
export const login = (username: string, password: string) =>
  apiRequest<components['schemas']['LoginResponse']>('/auth/login', {
    method: 'POST',
    body: JSON.stringify({ username, password }),
  });
export const logout = () => apiRequest<void>('/auth/logout', { method: 'POST' });
