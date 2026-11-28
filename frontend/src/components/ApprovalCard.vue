<script setup lang="ts">
import { computed, ref, toRaw, watch } from 'vue';
import type { Approval, IssueDraft } from '../api/runs';
import { useApproval } from '../composables/useApproval';
import PriorityBadge from './PriorityBadge.vue';

const props = defineProps<{ approval: Approval }>();
const emit = defineEmits<{ refresh: []; cite: [label: string] }>();
const { busy, blocked, error, conflict, savedApproval, act } = useApproval(() => emit('refresh'));
const statusOrder: Record<string, number> = {
  preparing: 0,
  pending: 1,
  approved: 2,
  executed: 3,
  rejected: 3,
  expired: 3,
  superseded: 3,
};
const approval = computed(() => {
  const saved = savedApproval.value;
  return saved &&
    saved.approval_group_id === props.approval.approval_group_id &&
    (saved.draft_revision > props.approval.draft_revision ||
      (saved.id === props.approval.id &&
        (statusOrder[saved.status] ?? 0) > (statusOrder[props.approval.status] ?? 0)))
    ? saved
    : props.approval;
});
const editing = ref(false);
const baseline = ref(approval.value);
const draft = ref<IssueDraft>(structuredClone(toRaw(approval.value.payload)));
const steps = ref(draft.value.steps.join('\n'));
const criteria = ref(draft.value.criteria.join('\n'));
const changedElsewhere = computed(() => editing.value && baseline.value.id !== approval.value.id);
const labels: Record<string, string> = {
  preparing: '正在保存审批等待点',
  pending: '等待你审阅',
  approved: '已批准，正在创建',
  executed: '工单已创建',
  rejected: '已拒绝，未创建工单',
  expired: '审批已过期，未创建工单',
  superseded: '草稿已作废，未按此版本创建工单',
};
function reset() {
  baseline.value = approval.value;
  draft.value = structuredClone(toRaw(approval.value.payload));
  steps.value = draft.value.steps.join('\n');
  criteria.value = draft.value.criteria.join('\n');
  conflict.value = false;
  error.value = '';
  editing.value = false;
}
watch(
  () => approval.value.id,
  () => {
    if (!editing.value) reset();
  },
);
async function save() {
  const payload = {
    ...draft.value,
    steps: steps.value
      .split('\n')
      .map((v) => v.trim())
      .filter(Boolean),
    criteria: criteria.value
      .split('\n')
      .map((v) => v.trim())
      .filter(Boolean),
  };
  if (await act(baseline.value, 'approve', payload)) editing.value = false;
}
</script>

<template>
  <section
    class="approval-review"
    aria-label="工单人工审批"
  >
    <h3>工单人工审批</h3>
    <p role="status">
      {{ labels[approval.status] ?? approval.status }} · 草稿修订 {{ approval.draft_revision }}
    </p>
    <p
      v-if="approval.status === 'pending'"
      class="notice"
    >
      批准后将在当前空间创建一张工单。请核对内容与引用；修改需先保存，再批准。
    </p>
    <p class="muted">审批有效期至 {{ new Date(approval.expires_at).toLocaleString() }}</p>
    <p
      v-if="error || changedElsewhere"
      class="error-message"
      role="alert"
    >
      {{
        changedElsewhere
          ? '草稿已在其他页面更新。你的输入已保留，请重新加载并审阅最新版本。'
          : error
      }}
    </p>
    <form
      v-if="editing"
      class="approval-form"
      @submit.prevent="save"
    >
      <label
        >工单标题<input
          v-model="draft.title"
          required
          minlength="5"
          maxlength="120"
      /></label>
      <label
        >问题描述<textarea
          v-model="draft.description"
          required
          maxlength="4000"
          rows="5"
        />
      </label>
      <label
        >优先级<select
          v-model="draft.priority"
          aria-label="草稿优先级"
        >
          <option value="low">低</option>
          <option value="medium">中</option>
          <option value="high">高</option>
          <option value="critical">紧急</option>
        </select></label
      >
      <label
        >复现步骤（每行一项，最多 10 项）<textarea
          v-model="steps"
          required
          rows="4"
        />
      </label>
      <label
        >验收标准（每行一项，最多 10 项）<textarea
          v-model="criteria"
          required
          rows="4"
        />
      </label>
      <div class="issue-actions">
        <button
          class="button primary"
          :disabled="blocked || changedElsewhere || !approval.can_decide"
        >
          {{ busy ? '正在保存…' : '保存修改' }}</button
        ><button
          type="button"
          class="button"
          :disabled="busy"
          @click="reset"
        >
          放弃修改并加载最新草稿
        </button>
      </div>
    </form>
    <template v-else>
      <h4>{{ approval.payload.title }}</h4>
      <PriorityBadge :priority="approval.payload.priority ?? 'medium'" />
      <p class="approval-description">{{ approval.payload.description }}</p>
      <h4>复现步骤</h4>
      <ol>
        <li
          v-for="(item, i) in approval.payload.steps"
          :key="i"
        >
          {{ item }}
        </li>
      </ol>
      <h4>验收标准</h4>
      <ol>
        <li
          v-for="(item, i) in approval.payload.criteria"
          :key="i"
        >
          {{ item }}
        </li>
      </ol>
      <p>
        <button
          v-for="label in approval.payload.evidence_ids"
          :key="label"
          type="button"
          class="citation-button"
          :aria-label="`查看草稿证据 ${label}`"
          @click="emit('cite', label)"
        >
          {{ label }}
        </button>
      </p>
      <div
        v-if="approval.can_decide"
        class="issue-actions"
      >
        <button
          type="button"
          class="button primary"
          :disabled="blocked"
          @click="act(approval, 'approve')"
        >
          {{ busy ? '正在提交…' : '批准并创建工单' }}
        </button>
        <button
          type="button"
          class="button"
          :disabled="blocked"
          @click="editing = true"
        >
          修改草稿
        </button>
        <button
          type="button"
          class="button"
          :disabled="blocked"
          @click="act(approval, 'reject')"
        >
          拒绝草稿
        </button>
      </div>
      <button
        v-if="conflict"
        type="button"
        class="button"
        @click="reset"
      >
        加载最新草稿后重新审阅
      </button>
    </template>
  </section>
</template>

<style scoped>
.approval-review {
  margin-top: 28px;
  padding-top: 24px;
  border-top: 1px solid #dce1e6;
  overflow-wrap: anywhere;
}
.approval-form,
.approval-form label {
  display: grid;
  gap: 10px;
}
.approval-form {
  gap: 18px;
}
.approval-form input,
.approval-form select {
  width: 100%;
  min-width: 0;
}
.approval-description {
  white-space: pre-wrap;
  max-width: 72ch;
}
.approval-review h4 {
  margin-top: 24px;
  margin-bottom: 8px;
}
@media (max-width: 640px) {
  .issue-actions {
    align-items: stretch;
    flex-direction: column;
  }
}
</style>
