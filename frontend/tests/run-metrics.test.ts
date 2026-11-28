// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { mount } from '@vue/test-utils';
import RunMetrics from '../src/components/RunMetrics.vue';
import type { RunTelemetry } from '../src/api/runs';

function telemetry(): RunTelemetry {
  return {
    run_id: 'run-fixture',
    summary: {
      call_count: 1,
      recorded_attempts: 2,
      unknown_calls: 1,
      cost_estimate: null,
      known_cost_subtotal: '0.000240800000',
      known_input_tokens: 100,
      known_output_tokens: 10,
      unknown_usage_attempts: 1,
      currency: 'CNY',
    },
    model_calls: [
      {
        id: 'call-fixture',
        purpose: 'research_result',
        model: 'deepseek-flash',
        provider: 'deepseek',
        specialist: 'research',
        status: 'succeeded',
        duration_ms: 1250,
        created_at: '2026-11-15T06:00:00Z',
        prompt_version: 'research.v1',
        error_code: null,
        usage: {},
        price: {
          version: 'price.fixture',
          input_uncached: '2',
          input_cached: '0.04',
          output: '8',
          unit_tokens: 1000000,
        },
        cost_estimate: null,
        known_cost_subtotal: '0.000240800000',
        unknown_reason: 'MISSING_USAGE',
        attempts: [
          {
            number: 1,
            outcome: 'http_error',
            status_code: 503,
            duration_ms: 5,
            usage: {},
            cost_estimate: null,
            unknown_reason: 'MISSING_USAGE',
          },
          {
            number: 2,
            outcome: 'success',
            status_code: 200,
            duration_ms: 1245,
            usage: { input_tokens: 100, output_tokens: 10, cached_input_tokens: 20 },
            cost_estimate: '0.000240800000',
            provider_request_id: 'provider-fixture',
          },
        ],
      },
    ],
    tools: [
      {
        call_id: 'tool-fixture',
        name: 'read_document_excerpt',
        status: 'failed',
        retries: 1,
        replays: 0,
        error_code: 'TOOL_TIMEOUT',
        arguments: { query: 'private-source-fixture' },
        result: { ok: false },
      },
    ],
    indexing: {
      call_count: 2,
      recorded_attempts: 2,
      unknown_calls: 0,
      cost_estimate: '0.000000000000',
      known_cost_subtotal: '0.000000000000',
      known_input_tokens: 0,
      known_output_tokens: 0,
      unknown_usage_attempts: 2,
      currency: 'CNY',
    },
    visible_index_versions: 1,
    hidden_index_versions: 0,
    source_unavailable: false,
  };
}

describe('调用与费用', () => {
  it('费用未知与已知部分分开，保留失败重试、缓存 token 和价格版本', () => {
    const wrapper = mount(RunMetrics, { props: { telemetry: telemetry() } });
    expect(wrapper.find('.metrics-summary dd').text()).toBe('未知');
    expect(wrapper.text()).toContain('¥0.0002408');
    expect(wrapper.text()).toContain('第 1 次 · HTTP 错误');
    expect(wrapper.text()).toContain('第 2 次 · 成功');
    expect(wrapper.text()).toContain('缓存命中 20');
    expect(wrapper.text()).toContain('price.fixture');
    expect(wrapper.text()).toContain('provider-fixture');
    expect(wrapper.text()).toContain('TOOL_TIMEOUT');
    wrapper.unmount();
  });

  it('本地 CPU 的零 API 费用不被误写为未知，共享索引不并入本次', () => {
    const data = telemetry();
    data.summary.cost_estimate = '10';
    data.summary.unknown_calls = 0;
    const wrapper = mount(RunMetrics, { props: { telemetry: data } });
    expect(wrapper.find('.metrics-summary dd').text()).toBe('¥10');
    expect(wrapper.text()).toContain('费用估算 ¥0');
    expect(wrapper.text()).toContain('不并入本次运行合计');
    wrapper.unmount();
  });

  it('来源失效立即隐藏已缓存的输入与结果，保留调用状态', () => {
    const wrapper = mount(RunMetrics, {
      props: { telemetry: telemetry(), sourceUnavailable: true },
    });
    expect(wrapper.text()).not.toContain('private-source-fixture');
    expect(wrapper.text()).toContain('工具输入与结果正文已隐藏');
    expect(wrapper.text()).toContain('TOOL_TIMEOUT');
    wrapper.unmount();
  });

  it('历史无尝试记录仍可读已保存用量，不能补造价格', () => {
    const data = telemetry();
    data.model_calls[0].attempts = [];
    data.model_calls[0].price = null;
    data.model_calls[0].unknown_reason = 'LEGACY_METERING';
    data.model_calls[0].usage = { input_tokens: 88, output_tokens: 9 };
    const wrapper = mount(RunMetrics, { props: { telemetry: data } });
    expect(wrapper.text()).toContain('历史调用未保存价格快照');
    expect(wrapper.text()).toContain('已保存响应用量：输入 88 / 输出 9');
    expect(wrapper.text()).not.toContain('第 1 次');
    wrapper.unmount();
  });
});
