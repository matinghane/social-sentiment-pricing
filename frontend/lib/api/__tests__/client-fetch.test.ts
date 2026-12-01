// frontend/lib/api/__tests__/client-fetch.test.ts
//
// Verifies apiFetch attaches Shopify Bearer + credentials like apiClient.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'fs';
import path from 'path';

const mockGetBearerToken = vi.fn<() => string | null>(() => null);

vi.mock('@/lib/auth/token', () => ({
  getBearerToken: () => mockGetBearerToken(),
  setToken: vi.fn(),
  setRefreshToken: vi.fn(),
  removeAllTokens: vi.fn(),
}));

import { apiFetch } from '@/lib/api/client';

describe('apiFetch', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    mockGetBearerToken.mockReset();
    mockGetBearerToken.mockReturnValue(null);
    globalThis.fetch = vi.fn().mockResolvedValue(new Response('ok'));
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it('sends credentials include and Authorization when bearer is set', async () => {
    mockGetBearerToken.mockReturnValue('shopify-session-token');

    await apiFetch('/api/v1/trends-visual/analyze/stream', {
      params: { product: 'earbuds', category: 'electronics', simulate_trend: 'neutral' },
    });

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    const [url, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain('/api/v1/trends-visual/analyze/stream?');
    expect(String(url)).toContain('product=earbuds');
    expect(init.credentials).toBe('include');
    expect(init.headers.Authorization).toBe('Bearer shopify-session-token');
  });

  it('omits Authorization when no bearer token (cookie auth only)', async () => {
    mockGetBearerToken.mockReturnValue(null);

    await apiFetch('/api/v1/trends-visual/analyze/stream', { method: 'GET' });

    const [, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(init.credentials).toBe('include');
    expect(init.headers.Authorization).toBeUndefined();
  });

  it('does not force Content-Type for FormData bodies', async () => {
    const formData = new FormData();
    formData.append('product', 'earbuds');

    await apiFetch('/api/v1/trends-visual/analyze/stream', {
      method: 'POST',
      body: formData,
    });

    const [, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(init.body).toBe(formData);
    expect(init.headers['Content-Type']).toBeUndefined();
  });
});

describe('trends page stream auth', () => {
  it('routes analyze/stream through apiFetch (no raw unauthenticated fetch)', () => {
    const pagePath = path.resolve(
      __dirname,
      '../../../app/(dashboard)/trends/page.tsx'
    );
    const source = readFileSync(pagePath, 'utf8');

    expect(source).toContain('apiFetch');
    expect(source).toContain('/api/v1/trends-visual/analyze/stream');
    expect(source).not.toMatch(
      /fetch\s*\(\s*[`'"].*trends-visual\/analyze\/stream/
    );
  });
});
