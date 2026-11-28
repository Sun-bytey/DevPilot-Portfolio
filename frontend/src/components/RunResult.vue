<script setup lang="ts">
import type { Run } from '../api/runs';
import { statusLabels } from '../api/runs';
import RunTimeline from './RunTimeline.vue';
import PriorityBadge from './PriorityBadge.vue';
import ApprovalCard from './ApprovalCard.vue';
import { RouterLink } from 'vue-router';
import { ref } from 'vue';
import { activeRun, cancelRun, retryRun } from '../api/runs';
import { errorMessage } from '../api/client';
const props = defineProps<{ run: Run }>();
const emit = defineEmits<{ cite: [id: string]; refresh: []; update: [run: Run] }>();
const cancelling = ref(false);
const cancelError = ref('');
async function cancel() {
  const runId = props.run.id;
  cancelling.value = true;
  cancelError.value = '';
  try {
    const updated = await cancelRun(runId);
    if (props.run.id !== runId) return;
    emit('update', updated);
    emit('refresh');
  } catch (reason) {
    if (props.run.id === runId) cancelError.value = errorMessage(reason);
  } finally {
    cancelling.value = false;
  }
}
const retrying = ref(false);
let retryKey = '';
async function retry() {
  const runId = props.run.id;
  retrying.value = true;
  cancelError.value = '';
  if (!retryKey) retryKey = crypto.randomUUID();
  try {
    const updated = await retryRun(runId, retryKey);
    if (props.run.id !== runId) return;
    emit('update', updated);
    retryKey = '';
  } catch (reason) {
    if (props.run.id === runId) cancelError.value = errorMessage(reason);
  } finally {
    retrying.value = false;
  }
}
function cite(label: string) {
  const item = (props.run.evidence ?? []).find((value) => value.label === label);
  if (item && typeof item.id === 'string') emit('cite', item.id);
}
</script>

<template>
  <section
    aria-label="本次问答结果"
    class="run-result"
  >
    <div class="run-heading">
      <h2>{{ statusLabels[run.status] ?? run.status }}</h2>
      <span class="muted">{{ new Date(run.created_at).toLocaleString() }}</span>
    </div>
    <p class="question-text">{{ run.input }}</p>
    <button
      v-if="activeRun(run)"
      type="button"
      class="button"
      :disabled="cancelling || run.status === 'cancelling'"
      @click="cancel"
    >
      {{ cancelling || run.status === 'cancelling' ? '正在取消…' : '取消本次任务' }}
    </button>
    <p
      v-if="cancelError"
      class="error-message"
      role="alert"
    >
      {{ cancelError }}
    </p>
    <p class="muted">
      {{
        run.config_snapshot.agent_mode === 'multi'
          ? '多 Agent 协作'
          : run.config_snapshot.agent_mode === 'single'
            ? '单 Agent 分析'
            : '固定资料问答'
      }}
    </p>
    <p
      v-if="run.context_changed && activeRun(run)"
      class="notice"
    >
      本次任务使用的会话上下文或记忆已变化，请结束当前任务后重新提问。旧运行仍保留为历史。
    </p>
    <p
      v-if="run.recovery_count || run.status === 'failed'"
      class="muted"
    >
      恢复 {{ run.recovery_count ?? 0 }}/3 次 · 累计活跃 {{ Math.ceil(run.active_seconds ?? 0) }} 秒
    </p>
    <p
      v-if="run.history_truncated"
      class="notice"
    >
      部分早期进度记录已过期，当前状态、结果和工单回执仍可查看。
    </p>
    <p
      v-if="run.error === 'RECOVERY_REQUIRES_OPERATOR'"
      class="notice"
    >
      旧执行者的状态尚未确认，请管理员检查后再恢复此任务。
    </p>
    <button
      v-if="run.can_retry"
      type="button"
      class="button"
      :disabled="retrying"
      @click="retry"
    >
      {{ retrying ? '正在恢复…' : '恢复本次任务' }}
    </button>
    <p class="muted">
      业务范围：{{ run.corpus_manifest.product_version ?? '当前可用资料' }} ·
      使用本次任务保存的资料版本
    </p>
    <p
      v-if="run.corpus_changed"
      class="notice"
    >
      资料库已更新。本次分析保留开始时的版本；重新提问将使用当前版本。
      <template v-if="run.status === 'waiting_approval'"
        >本次草稿已不能批准，请取消当前任务后重新分析。</template
      >
    </p>
    <p
      v-if="run.source_unavailable"
      class="notice"
      role="status"
    >
      引用来源已删除或不可访问，回答正文已隐藏。
    </p>
    <p
      v-else-if="run.status === 'failed'"
      class="error-message"
      role="alert"
    >
      <template v-if="run.can_retry"
        >本次处理暂时中断，可恢复同一任务，已用额度会继续累计。</template
      >
      <template v-else-if="run.error === 'RECOVERY_REQUIRES_OPERATOR'"
        >任务已停止，正在等待管理员确认执行者状态。</template
      >
      <template v-else-if="run.error === 'TIME_BUDGET_EXCEEDED'"
        >本次任务的累计执行时间已耗尽，请缩小范围后重新提问。</template
      >
      <template v-else-if="run.error === 'PIPELINE_VERSION_MISMATCH'"
        >任务使用的程序版本已变化，请重新提问。</template
      >
      <template v-else-if="run.error === 'RECOVERY_LIMIT'"
        >本次任务已达到恢复次数上限，请重新提问。</template
      >
      <template v-else>本次处理未完成（{{ run.error }}），可以重新提问。</template>
    </p>
    <p
      v-else-if="['queued', 'running'].includes(run.status)"
      role="status"
    >
      {{
        run.status === 'queued' ? '问题已保存，等待后台处理。' : '正在检索资料并生成带来源的回答。'
      }}
    </p>
    <div
      v-if="run.result && !run.source_unavailable"
      class="answer-body"
    >
      <p
        v-if="run.result.status === 'insufficient_evidence'"
        class="notice"
      >
        证据不足，当前资料无法完整回答。
      </p>
      <p class="answer-summary">{{ run.result.summary }}</p>
      <template
        v-for="section in [
          { title: '资料中的事实', items: run.result.observed_facts },
          { title: '待验证的假设', items: run.result.hypotheses },
          { title: '冲突与版本条件', items: run.result.conflicts },
        ]"
        :key="section.title"
      >
        <section
          v-if="section.items?.length"
          class="answer-section"
        >
          <h3>{{ section.title }}</h3>
          <div
            v-for="(item, index) in section.items"
            :key="index"
            class="fact-row"
          >
            <p>
              {{ item.text }}
              <button
                v-for="label in item.evidence_ids"
                :key="label"
                type="button"
                class="citation-button"
                :aria-label="`查看证据 ${label}`"
                @click="cite(label)"
              >
                {{ label }}
              </button>
            </p>
            <p
              v-if="'verification' in item"
              class="muted"
            >
              验证方式：{{ item.verification }}
            </p>
          </div>
        </section>
      </template>
      <section
        v-if="run.result.recommended_checks?.length"
        class="answer-section"
      >
        <h3>建议检查</h3>
        <ul>
          <li
            v-for="(item, index) in run.result.recommended_checks"
            :key="index"
          >
            {{ item }}
          </li>
        </ul>
      </section>
      <section
        v-if="run.result.missing_information?.length"
        class="answer-section"
      >
        <h3>还缺少的信息</h3>
        <ul>
          <li
            v-for="(item, index) in run.result.missing_information"
            :key="index"
          >
            {{ item }}
          </li>
        </ul>
      </section>
      <section
        v-if="run.result.issue_draft && !run.approval"
        class="answer-section"
        aria-label="工单草稿候选"
      >
        <h3>工单草稿候选</h3>
        <p class="notice">这是历史版本保留的工单候选。如需审批创建，请发起新的单 Agent 任务。</p>
        <h4>{{ run.result.issue_draft.title }}</h4>
        <PriorityBadge :priority="run.result.issue_draft.priority ?? 'medium'" />
        <p class="question-text">{{ run.result.issue_draft.description }}</p>
        <h4>复现步骤</h4>
        <ol>
          <li
            v-for="(step, index) in run.result.issue_draft.steps"
            :key="index"
          >
            {{ step }}
          </li>
        </ol>
        <h4>验收标准</h4>
        <ol>
          <li
            v-for="(criterion, index) in run.result.issue_draft.criteria"
            :key="index"
          >
            {{ criterion }}
          </li>
        </ol>
        <p>
          <button
            v-for="label in run.result.issue_draft.evidence_ids"
            :key="label"
            type="button"
            class="citation-button"
            :aria-label="`查看草稿证据 ${label}`"
            @click="cite(label)"
          >
            {{ label }}
          </button>
        </p>
      </section>
      <p class="muted">请打开引用核对原文；有出处不代表结论已自动得到验证。</p>
    </div>
    <section
      v-if="run.evidence?.length && !run.source_unavailable"
      class="answer-section"
      aria-label="本次取得的证据"
    >
      <h3>本次取得的证据</h3>
      <p class="muted">打开来源，核对本次分析过程。</p>
      <button
        v-for="item in run.evidence"
        :key="String(item.id)"
        type="button"
        class="citation-button"
        :aria-label="`查看来源 ${item.label}`"
        @click="cite(String(item.label))"
      >
        {{ item.label }}
      </button>
    </section>
    <ApprovalCard
      v-if="run.approval && !run.source_unavailable"
      :key="run.id"
      :approval="run.approval"
      @refresh="emit('refresh')"
      @cite="cite"
    />
    <p
      v-if="run.result?.issue_receipt"
      class="notice"
      role="status"
    >
      已创建工单
      <RouterLink :to="`/s/${run.space_id}/issues/${run.result.issue_receipt.issue_id}`"
        >{{ run.result.issue_receipt.issue_no }} · 查看工单</RouterLink
      >
    </p>
    <RunTimeline :run="run" />
  </section>
</template>

<style scoped>
.run-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.question-text {
  font-weight: 600;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.answer-body {
  max-width: 75ch;
  line-height: 1.8;
}
.answer-summary {
  white-space: pre-wrap;
}
.answer-section {
  margin-top: 24px;
}
.fact-row {
  margin-block: 16px;
  overflow-wrap: anywhere;
}
.citation-button {
  font-size: 12px;
  padding: 1px 7px;
  margin: 2px;
  border-radius: 4px;
  color: #34445a;
}
</style>
