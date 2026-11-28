<script setup lang="ts">
import { ref, watch } from 'vue';
import {
  formInput,
  priorityLabels,
  type Assignee,
  type IssueInput,
  type IssueSnapshot,
  type Priority,
} from '../api/issues';
const props = defineProps<{
  initial?: IssueSnapshot;
  assignees: Assignee[];
  busy: boolean;
  label: string;
}>();
const emit = defineEmits<{ submit: [body: IssueInput]; cancel: [] }>();
const title = ref('');
const description = ref('');
const steps = ref('');
const criteria = ref('');
const priority = ref<Priority>('medium');
const assignee = ref('');
const error = ref('');
watch(
  () => props.initial,
  (value) => {
    title.value = value?.title ?? '';
    description.value = value?.description ?? '';
    steps.value = value?.reproduction_steps.join('\n') ?? '';
    criteria.value = value?.acceptance_criteria.join('\n') ?? '';
    priority.value = value?.priority ?? 'medium';
    assignee.value = value?.assignee_id ?? '';
    error.value = '';
  },
  { immediate: true },
);
function submit() {
  error.value = '';
  try {
    emit(
      'submit',
      formInput(
        title.value,
        description.value,
        steps.value,
        criteria.value,
        priority.value,
        assignee.value,
      ),
    );
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '请检查工单内容。';
  }
}
</script>
<template>
  <form
    class="stack-form issue-form"
    @submit.prevent="submit"
  >
    <p
      v-if="error"
      class="error-message"
      role="alert"
    >
      {{ error }}
    </p>
    <label for="issue-title">工单标题</label
    ><input
      id="issue-title"
      v-model="title"
      required
      minlength="5"
      maxlength="120"
      :disabled="busy"
    />
    <label for="issue-description">问题描述</label
    ><textarea
      id="issue-description"
      v-model="description"
      required
      maxlength="10000"
      rows="5"
      :disabled="busy"
    />
    <label for="issue-steps">复现步骤</label
    ><textarea
      id="issue-steps"
      v-model="steps"
      required
      rows="4"
      :disabled="busy"
      aria-describedby="issue-lines-help"
    />
    <label for="issue-criteria">验收条件</label
    ><textarea
      id="issue-criteria"
      v-model="criteria"
      required
      rows="3"
      :disabled="busy"
      aria-describedby="issue-lines-help"
    />
    <p
      id="issue-lines-help"
      class="field-hint"
    >
      每行一项，空行会忽略；各需 1–20 项，每项最多 500 字。
    </p>
    <label for="issue-priority">优先级</label
    ><select
      id="issue-priority"
      v-model="priority"
      :disabled="busy"
    >
      <option
        v-for="(name, key) in priorityLabels"
        :key="key"
        :value="key"
      >
        {{ name }}
      </option>
    </select>
    <label for="issue-assignee">负责人</label
    ><select
      id="issue-assignee"
      v-model="assignee"
      :disabled="busy"
    >
      <option value="">未分配</option>
      <option
        v-if="assignee && !assignees.some((item) => item.user_id === assignee)"
        :value="assignee"
        disabled
      >
        原负责人已不可分配，请重新选择
      </option>
      <option
        v-for="item in assignees"
        :key="item.user_id"
        :value="item.user_id"
      >
        {{ item.username }}
      </option>
    </select>
    <div class="issue-actions">
      <button
        class="button primary"
        :disabled="busy"
      >
        {{ busy ? '正在保存…' : label }}</button
      ><button
        class="button"
        type="button"
        :disabled="busy"
        @click="emit('cancel')"
      >
        取消
      </button>
    </div>
  </form>
</template>
