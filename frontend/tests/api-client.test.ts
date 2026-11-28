import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ApiError,
  apiRequest,
  apiResponse,
  setCsrfToken,
  setUnauthorizedHandler,
} from '../src/api/client';

afterEach(() => {
  vi.unstubAllGlobals();
  setCsrfToken(null);
  setUnauthorizedHandler(() => {});
});

describe('同源 API 客户端', () => {
  it('文件上传保留浏览器生成的 multipart 边界和 CSRF', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('{}', { status: 201 }));
    vi.stubGlobal('fetch', fetchMock);
    setCsrfToken('upload-csrf');
    const body = new FormData();
    body.set('file', new Blob(['# source']), 'source.md');
    await apiRequest('/spaces/s/documents', { method: 'POST', body });
    const options = fetchMock.mock.calls[0][1];
    expect(options.body).toBe(body);
    expect(options.headers.has('Content-Type')).toBe(false);
    expect(options.headers.get('X-CSRF-Token')).toBe('upload-csrf');
  });
  it('原文下载保留二进制正文并沿用统一鉴权错误', async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(new Response('%PDF-1.7'))
        .mockResolvedValueOnce(new Response('{}', { status: 401 })),
    );
    expect(await (await apiResponse('/source')).text()).toBe('%PDF-1.7');
    await expect(apiResponse('/source')).rejects.toMatchObject({ status: 401 });
    expect(handler).toHaveBeenCalledOnce();
  });
  it('写请求带会话 CSRF 和操作幂等标识', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('{"id":"space-1"}', { status: 201 }));
    vi.stubGlobal('fetch', fetchMock);
    setCsrfToken('test-csrf');
    const result = await apiRequest<{ id: string }>('/spaces', {
      method: 'POST',
      body: '{}',
      headers: { 'Idempotency-Key': 'operation-1' },
    });
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/spaces');
    expect(options.credentials).toBe('same-origin');
    expect(options.headers.get('X-CSRF-Token')).toBe('test-csrf');
    expect(options.headers.get('Idempotency-Key')).toBe('operation-1');
    expect(result.id).toBe('space-1');
  });
  it('会话失效通知和错误请求编号均被保留', async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: {
              code: 'AUTH_REQUIRED',
              message: '请登录',
              request_id: 'request-1',
            },
          }),
          { status: 401 },
        ),
      ),
    );
    try {
      await apiRequest('/spaces');
      expect.unreachable();
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).requestId).toBe('request-1');
    }
    expect(handler).toHaveBeenCalledOnce();
  });
  it('登录失败留在登录页，不触发全局跳转', async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 401 })));
    await expect(apiRequest('/auth/login', { method: 'POST', body: '{}' })).rejects.toBeInstanceOf(
      ApiError,
    );
    expect(handler).not.toHaveBeenCalled();
  });
  it('支持无正文退出与外部取消信号', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();
    await expect(
      apiRequest('/auth/logout', { method: 'POST', signal: controller.signal }),
    ).resolves.toBeUndefined();
    expect(fetchMock.mock.calls[0][1].signal).toBe(controller.signal);
  });
  it('网络错误转换为可恢复的客户端错误', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('failed')));
    await expect(apiRequest('/spaces')).rejects.toMatchObject({ code: 'NETWORK_ERROR', status: 0 });
  });
});
