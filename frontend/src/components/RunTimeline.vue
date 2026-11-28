<script setup lang="ts">
import type { Run } from '../api/runs';
defineProps<{ run: Run }>();
const labels: Record<string, string> = {
  queued: '问题已保存并排队',
  running: '开始处理',
  retrieved: '资料检索完成',
  succeeded: '回答已保存',
  failed: '处理失败',
  repairing: '正在核对并修正引用',
  planned: '行动计划已整理',
  decision: '已选择下一步动作',
  tool_started: '开始调用工具',
  tool_completed: '工具观察已保存',
  checkpoint_saved: '图执行状态已持久化',
  delegated: '协作分工已安排',
  'specialist.started': '子任务开始处理',
  'specialist.completed': '子任务已完成',
  'specialist.failed': '子任务未完成，继续核对其余证据',
  'approval.required': '草稿已保存，等待人工批准',
  'approval.updated': '审批状态已更新',
  'issue.created': '已按批准内容创建工单',
  cancelled: '任务已结束，未创建工单',
  'run.cancel_requested': '已请求取消，等待正在执行的操作停止',
};
const toolLabels: Record<string, string> = {
  search_knowledge: '查询研发资料',
  read_document_excerpt: '读取来源原文',
  search_issues: '搜索历史工单',
  get_issue: '读取工单详情',
  propose_issue: '校验工单草稿',
};
function record(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
}
</script>

<template>
  <details class="run-timeline">
    <summary>处理记录（{{ (run.events ?? []).length }}）</summary>
    <ol>
      <li
        v-for="event in run.events"
        :key="String(event.seq)"
      >
        <span>{{ labels[String(event.type)] ?? '任务状态已更新' }}</span
        ><small v-if="record(event.payload).specialist">
          · {{ record(event.payload).specialist === 'research' ? '资料研究' : '证据分析' }} </small
        ><small v-if="event.type === 'retrieved'">
          ·
          {{
            event.payload && typeof event.payload === 'object' && 'count' in event.payload
              ? event.payload.count
              : 0
          }}
          个片段</small
        >
        <ul v-if="event.type === 'planned' && Array.isArray(record(event.payload).plan)">
          <li
            v-for="(action, index) in record(event.payload).plan as string[]"
            :key="index"
          >
            {{ action }}
          </li>
        </ul>
        <ul v-if="event.type === 'delegated' && Array.isArray(record(event.payload).tasks)">
          <li
            v-for="(task, index) in record(event.payload).tasks as Record<string, unknown>[]"
            :key="index"
          >
            {{ task.role === 'research' ? '资料研究' : '证据分析' }}：{{ task.task }}
            <small v-if="Array.isArray(task.depends_on) && task.depends_on.length">
              · 等待前序证据</small
            >
          </li>
        </ul>
      </li>
    </ol>
    <section
      v-if="run.tool_observations?.length"
      aria-label="工具观察"
    >
      <h3>工具观察</h3>
      <details
        v-for="(observation, index) in run.tool_observations"
        :key="String(observation.call_id ?? index)"
      >
        <summary>
          {{ toolLabels[String(observation.name)] ?? '工具请求' }} ·
          {{ record(observation.result).ok ? '已完成' : '未完成' }}
        </summary>
        <p v-if="record(observation.arguments).query">
          查询：{{ record(observation.arguments).query }}
        </p>
        <p
          v-if="record(record(observation.result).error).message"
          class="error-message"
        >
          {{ record(record(observation.result).error).message }}
        </p>
        <p
          v-if="record(observation.result).truncated"
          class="muted"
        >
          观察内容已按范围缩减，可继续读取具体来源。
        </p>
        <p v-if="Array.isArray(record(observation.result).evidence_ids)">
          来源：{{
            (record(observation.result).evidence_ids as string[]).join('、') ||
            '本次观察没有新增引用'
          }}
        </p>
        <p v-if="record(record(observation.result).data).revision">
          工单修订：{{ record(record(observation.result).data).revision }}
        </p>
      </details>
    </section>
  </details>
</template>

<style scoped>
.run-timeline {
  border-top: 1px solid #dce1e6;
  margin-top: 24px;
  padding-top: 16px;
}
.run-timeline summary {
  cursor: pointer;
  color: #405166;
}
.run-timeline li {
  margin-block: 8px;
}
</style>
