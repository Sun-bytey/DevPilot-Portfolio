import { describe, expect, it } from 'vitest';
import { versionTags } from '../src/api/knowledge';

describe('资料适用业务版本', () => {
  it('统一默认通用版本、去重和排序', () => {
    expect(versionTags(' ')).toEqual(['*']);
    expect(versionTags(' v2.1, v1,v2.1 ')).toEqual(['v1', 'v2.1']);
  });
  it('拒绝混用通用版本、空项和超限输入', () => {
    for (const value of [
      '*,v1',
      'v1,',
      'x'.repeat(101),
      Array.from({ length: 31 }, (_, index) => `v${index}`).join(','),
    ])
      expect(() => versionTags(value)).toThrow();
  });
});
