<script setup lang="ts">
import type { RunTelemetry } from '../api/runs';
defineProps<{ telemetry: RunTelemetry; sourceUnavailable?: boolean }>();
const purposes: Record<string, string> = {
  document_embedding: '资料索引',
  query_embedding: '查询向量',
  rerank: '检索重排',
  rag_answer: '资料问答',
  rag_repair: '回答修正',
  agent_plan: '任务规划',
  agent_decide: '工具决策',
  agent_answer: '证据合并与回答',
  conversation_summary: '会话摘要',
  memory_proposal: '记忆候选',
  multi_delegate: '协作分工',
  multi_draft: '工单草稿',
  research_decide: '资料研究 · 工具决策',
  research_result: '资料研究 · 结果整理',
  analysis_decide: '证据分析 · 工具决策',
  analysis_result: '证据分析 · 结果整理',
};
const reasons: Record<string, string> = {
  MISSING_PRICE: '没有匹配的供应商、模型及端点价格',
  PRICE_CONFIG_INVALID: '价格配置不可用',
  MISSING_USAGE: '供应商未返回完整用量',
  MISSING_CACHE_USAGE: '供应商未返回缓存用量',
  INVALID_USAGE: '缓存用量与输入用量不一致',
  UNSUPPORTED_REASONING_USAGE: '推理用量尚无计费适配',
  LEGACY_METERING: '历史调用未保存价格快照',
  ATTEMPTS_UNAVAILABLE: '尚无完整尝试记录',
};
const states: Record<string, string> = {
  running: '处理中',
  succeeded: '成功',
  failed: '失败',
  interrupted: '未完成',
  unknown: '状态未知',
  unfinalized: '尝试未结算',
  pending: '等待响应',
  success: '成功',
  http_error: 'HTTP 错误',
  transport_error: '连接错误',
  schema_error: '结果格式错误',
  stream_error: '流中断',
  cancelled: '已取消',
};
const tools: Record<string, string> = {
  search_knowledge: '查询研发资料',
  read_document_excerpt: '读取来源原文',
  search_issues: '查找工单',
  get_issue: '读取工单',
  propose_issue: '校验工单草稿',
  create_approved_issue: '按批准创建工单',
};
function money(value: string | null | undefined) {
  return value == null
    ? '未知'
    : `¥${value.includes('.') ? value.replace(/0+$/, '').replace(/\.$/, '') : value}`;
}
function duration(value: number | null | undefined) {
  return value == null ? '未记录' : `${(value / 1000).toFixed(2)} 秒`;
}
function pretty(value: unknown) {
  return JSON.stringify(value, null, 2);
}
</script>

<template>
  <section
    id="run-metrics"
    class="surface rag-section call-metrics"
    aria-label="调用与费用"
  >
    <h2>调用与费用</h2>
    <dl class="metrics-summary">
      <div>
        <dt>本次费用估算</dt>
        <dd>{{ money(telemetry.summary.cost_estimate) }}</dd>
      </div>
      <div>
        <dt>已知部分费用</dt>
        <dd>{{ money(telemetry.summary.known_cost_subtotal) }}</dd>
      </div>
      <div>
        <dt>调用 / 已记录尝试</dt>
        <dd>{{ telemetry.summary.call_count }} / {{ telemetry.summary.recorded_attempts }}</dd>
      </div>
      <div>
        <dt>已知输入 / 输出 token</dt>
        <dd>
          {{ telemetry.summary.known_input_tokens }} / {{ telemetry.summary.known_output_tokens }}
        </dd>
      </div>
    </dl>
    <p
      v-if="telemetry.summary.unknown_calls"
      class="notice"
    >
      {{ telemetry.summary.unknown_calls }} 项调用费用未知，已知部分费用仅包含可计算记录。
    </p>
    <p
      v-if="telemetry.summary.unknown_usage_attempts"
      class="muted"
    >
      {{ telemetry.summary.unknown_usage_attempts }} 条记录的输入或输出 token 未完整提供，以上 token
      仅汇总已知部分。
    </p>
    <p class="muted">
      按各次调用保存的价格与实际用量估算；峰时费率为估算上限，实际账单可能因时段等因素不同。本地 CPU
      向量的供应商 API 费用为 0，不代表运行资源免费。
    </p>
    <p
      v-if="!telemetry.model_calls.length"
      class="muted"
    >
      本次运行尚无模型调用记录。
    </p>
    <ol class="call-list">
      <li
        v-for="call in telemetry.model_calls"
        :key="call.id"
      >
        <div class="call-title">
          <h3>{{ purposes[call.purpose] ?? call.purpose }}</h3>
          <span>{{ states[call.status] ?? call.status }} · {{ money(call.cost_estimate) }}</span>
        </div>
        <p class="muted">
          {{ call.model }} · {{ call.provider || '供应商未记录' }} · {{ duration(call.duration_ms)
          }}<template v-if="call.specialist">
            · {{ call.specialist === 'research' ? '资料研究' : '证据分析' }}</template
          >
        </p>
        <p v-if="call.unknown_reason">
          费用未知：{{ reasons[call.unknown_reason] ?? call.unknown_reason }}
        </p>
        <p
          v-if="call.error_code"
          class="error-message"
        >
          {{ call.error_code }}
        </p>
        <details>
          <summary>查看用量与尝试（{{ call.attempts.length }}）</summary>
          <p
            v-if="call.price"
            class="muted"
          >
            价格版本：{{ call.price.version
            }}<template v-if="call.price.input_uncached !== undefined"
              >；每 {{ call.price.unit_tokens }} token：输入未命中
              {{ call.price.input_uncached }} 元、缓存命中 {{ call.price.input_cached }} 元、输出
              {{ call.price.output }} 元。</template
            >
          </p>
          <p
            v-else
            class="muted"
          >
            没有可用的价格快照。
          </p>
          <p
            v-if="call.prompt_version"
            class="muted"
          >
            提示词版本：{{ call.prompt_version }}
          </p>
          <p class="muted">记录时间：{{ new Date(call.created_at).toLocaleString() }}</p>
          <p
            v-if="!call.attempts.length"
            class="muted"
          >
            没有完整尝试记录，无法确认费用。
          </p>
          <p
            v-if="!call.attempts.length"
            class="muted"
          >
            已保存响应用量：输入 {{ call.usage.input_tokens ?? '未知' }} / 输出
            {{ call.usage.output_tokens ?? '未知' }} token。
          </p>
          <ul class="attempt-list">
            <li
              v-for="attempt in call.attempts"
              :key="attempt.number"
            >
              <p>
                第 {{ attempt.number }} 次 · {{ states[attempt.outcome] ?? attempt.outcome }} ·
                {{ duration(attempt.duration_ms) }} · {{ money(attempt.cost_estimate)
                }}<template v-if="attempt.status_code"> · HTTP {{ attempt.status_code }}</template>
              </p>
              <p class="muted">
                输入 {{ attempt.usage?.input_tokens ?? '未知' }} / 输出
                {{ attempt.usage?.output_tokens ?? '未知' }} / 缓存命中
                {{ attempt.usage?.cached_input_tokens ?? '未知' }} / 推理
                {{ attempt.usage?.reasoning_tokens ?? '未知' }} token
              </p>
              <p
                v-if="attempt.unknown_reason"
                class="muted"
              >
                {{ reasons[attempt.unknown_reason] ?? attempt.unknown_reason }}
              </p>
              <p
                v-if="attempt.provider_request_id"
                class="muted"
              >
                供应商请求标识：{{ attempt.provider_request_id }}
              </p>
            </li>
          </ul>
        </details>
      </li>
    </ol>
    <h3>资料索引费用（共享）</h3>
    <p>
      当前可见的 {{ telemetry.visible_index_versions }} 份资料版本，{{
        telemetry.indexing.call_count
      }}
      次索引调用，费用估算 {{ money(telemetry.indexing.cost_estimate) }}；已知部分
      {{ money(telemetry.indexing.known_cost_subtotal) }}。
    </p>
    <p class="muted">
      索引会被多次问答复用，以上费用单独列出，不并入本次运行合计。<template
        v-if="telemetry.hidden_index_versions"
      >
        {{ telemetry.hidden_index_versions }} 份来源已不可访问，其索引记录不展示。</template
      >
    </p>
    <h3>工具调用</h3>
    <p class="muted">
      工具时间为已保存的开始、完成记录间隔，可能包含恢复等待；没有完整记录时不估算耗时。
    </p>
    <p
      v-if="sourceUnavailable || telemetry.source_unavailable"
      class="notice"
    >
      部分来源已不可访问，工具输入与结果正文已隐藏。
    </p>
    <p
      v-if="!telemetry.tools.length"
      class="muted"
    >
      本次运行没有工具调用记录。
    </p>
    <ol class="call-list">
      <li
        v-for="tool in telemetry.tools"
        :key="tool.call_id"
      >
        <div class="call-title">
          <h4>{{ tools[tool.name] ?? tool.name }}</h4>
          <span
            >{{ states[tool.status] ?? tool.status }} · 记录间隔
            {{ duration(tool.duration_ms) }}</span
          >
        </div>
        <p class="muted">
          {{ tool.call_id }} · 重试 {{ tool.retries }} 次 / 记录复用 {{ tool.replays }} 次<template
            v-if="tool.specialist"
          >
            · {{ tool.specialist === 'research' ? '资料研究' : '证据分析' }}</template
          >
        </p>
        <p
          v-if="tool.error_code"
          class="error-message"
        >
          {{ tool.error_code }}
        </p>
        <details v-if="!sourceUnavailable && !telemetry.source_unavailable && tool.arguments">
          <summary>查看已授权的输入与结果</summary>
          <pre>{{ pretty({ arguments: tool.arguments, result: tool.result }) }}</pre>
        </details>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.metrics-summary {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 18px 32px;
  margin: 24px 0;
}
.metrics-summary dt {
  color: #52647a;
  font-size: 14px;
}
.metrics-summary dd {
  margin: 6px 0 0;
  font-weight: 600;
}
.call-list {
  list-style: none;
  padding: 0;
  margin: 24px 0 32px;
}
.call-list > li {
  padding: 20px 0;
  border-top: 1px solid #d7dfe8;
}
.call-title {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  align-items: baseline;
}
.call-title h3,
.call-title h4 {
  margin: 0;
  font-size: 16px;
}
.call-metrics p {
  overflow-wrap: anywhere;
}
.call-metrics summary {
  cursor: pointer;
}
.call-metrics pre {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 13px;
}
.attempt-list {
  padding-left: 22px;
}
@media (max-width: 640px) {
  .metrics-summary {
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
  }
}
</style>
