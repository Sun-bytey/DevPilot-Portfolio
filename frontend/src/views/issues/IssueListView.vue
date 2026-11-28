<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import IssueForm from '../../components/IssueForm.vue';
import PriorityBadge from '../../components/PriorityBadge.vue';
import IssueStatusBadge from '../../components/IssueStatusBadge.vue';
import * as api from '../../api/issues';
import { getSpace, type Space } from '../../api/spaces';
import { errorMessage } from '../../api/client';
import { useSpaceStore } from '../../stores/space';
const spaces = useSpaceStore();
const route = useRoute();
const router = useRouter();
const sid = computed(() => String(route.params.spaceId));
const space = ref<Space | null>(null);
const items = ref<api.IssueSummary[]>([]);
const assignees = ref<api.Assignee[]>([]);
const cursor = ref<string | null>(null);
const filters = reactive<api.Filters>({ query: '', status: '', priority: '', assignee_id: '' });
let applied: api.Filters = { ...filters };
const loading = ref(false);
const busy = ref(false);
const error = ref('');
const creating = ref(false);
const writable = computed(
  () => space.value && !space.value.archived_at && space.value.role !== 'viewer',
);
let controller: AbortController | undefined;
let generation = 0;
let pending: { payload: string; key: string } | null = null;
async function load(more = false) {
  controller?.abort();
  controller = new AbortController();
  const signal = controller.signal;
  const sequence = ++generation;
  const id = sid.value;
  loading.value = true;
  error.value = '';
  try {
    const [current, result, options] = await Promise.all([
      getSpace(id),
      api.listIssues(id, applied, more ? (cursor.value ?? undefined) : undefined, signal),
      api.listAssignees(id, signal),
      spaces.items.length ? Promise.resolve() : spaces.load(),
    ]);
    if (sequence !== generation) return;
    space.value = current;
    items.value = more ? [...items.value, ...result.items] : result.items;
    cursor.value = result.next_cursor ?? null;
    assignees.value = options;
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) loading.value = false;
  }
}
function search() {
  applied = { ...filters };
  void load();
}
async function create(body: api.IssueInput) {
  if (busy.value) return;
  const id = sid.value;
  const sequence = generation;
  const payload = JSON.stringify(body);
  if (!pending || pending.payload !== payload) pending = { payload, key: crypto.randomUUID() };
  busy.value = true;
  error.value = '';
  try {
    const result = await api.createIssue(id, body, pending.key);
    if (sequence !== generation) return;
    pending = null;
    await router.push(`/s/${id}/issues/${result.id}`);
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
watch(
  sid,
  () => {
    space.value = null;
    items.value = [];
    creating.value = false;
    busy.value = false;
    pending = null;
    cursor.value = null;
    Object.assign(filters, { query: '', status: '', priority: '', assignee_id: '' });
    applied = { ...filters };
    void load();
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  ++generation;
  controller?.abort();
});
const assigneeName = (id: string | null) =>
  id ? (assignees.value.find((item) => item.user_id === id)?.username ?? '原负责人') : '未分配';
</script>
<template>
  <header class="page-header">
    <div>
      <p
        v-if="space"
        class="muted"
      >
        {{ space.name }}
      </p>
      <h1>工单</h1>
      <p class="muted">记录问题、推进处理，并保留每次变更。</p>
    </div>
    <button
      v-if="writable"
      class="button primary"
      :disabled="loading || busy"
      :aria-expanded="creating"
      @click="creating = !creating"
    >
      新建工单
    </button>
  </header>
  <nav
    class="issue-actions issue-page-nav"
    aria-label="当前空间"
  >
    <RouterLink
      :to="`/s/${sid}/settings`"
      class="text-button"
      >空间设置</RouterLink
    ><RouterLink
      to="/spaces"
      class="text-button"
      >返回空间总览</RouterLink
    >
  </nav>
  <p
    v-if="space?.archived_at"
    class="notice"
  >
    这个空间已归档，工单只能查看。
  </p>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
    <button
      class="text-button"
      :disabled="loading"
      @click="load()"
    >
      重新加载列表
    </button>
  </p>
  <section
    v-if="creating && writable"
    class="surface issue-section"
    aria-labelledby="create-issue-heading"
  >
    <h2 id="create-issue-heading">新建工单</h2>
    <IssueForm
      :assignees="assignees"
      :busy="busy"
      label="创建工单"
      @submit="create"
      @cancel="creating = false"
    />
  </section>
  <section
    class="surface issue-section"
    aria-label="工单列表"
    :aria-busy="loading"
  >
    <form
      class="issue-filters"
      @submit.prevent="search"
    >
      <div>
        <label for="issue-search">关键词</label
        ><input
          id="issue-search"
          v-model="filters.query"
          maxlength="200"
          placeholder="编号、标题或描述"
        />
      </div>
      <div>
        <label for="status-filter">状态</label
        ><select
          id="status-filter"
          v-model="filters.status"
        >
          <option value="">全部状态</option>
          <option
            v-for="(label, key) in api.statusLabels"
            :key="key"
            :value="key"
          >
            {{ label }}
          </option>
        </select>
      </div>
      <div>
        <label for="priority-filter">优先级筛选</label
        ><select
          id="priority-filter"
          v-model="filters.priority"
        >
          <option value="">全部优先级</option>
          <option
            v-for="(label, key) in api.priorityLabels"
            :key="key"
            :value="key"
          >
            {{ label }}
          </option>
        </select>
      </div>
      <div>
        <label for="assignee-filter">负责人筛选</label
        ><select
          id="assignee-filter"
          v-model="filters.assignee_id"
        >
          <option value="">全部负责人</option>
          <option
            v-for="item in assignees"
            :key="item.user_id"
            :value="item.user_id"
          >
            {{ item.username }}
          </option>
        </select>
      </div>
      <button
        class="button"
        :disabled="loading || busy"
      >
        筛选工单
      </button>
    </form>
    <p
      v-if="loading"
      role="status"
      class="muted"
    >
      正在加载工单…
    </p>
    <p
      v-else-if="!items.length && !error"
      class="empty-state"
    >
      {{
        writable
          ? '当前没有符合条件的工单，可以新建工单或调整筛选。'
          : '当前没有符合条件的工单，可以调整筛选。'
      }}
    </p>
    <ul
      v-if="items.length"
      class="issue-list"
    >
      <li
        v-for="item in items"
        :key="item.id"
        class="issue-list-row"
      >
        <div>
          <RouterLink
            :to="`/s/${sid}/issues/${item.id}`"
            class="issue-title-link"
            ><span class="muted">{{ item.issue_no }}</span> {{ item.title }}</RouterLink
          >
          <p class="row-meta">
            负责人：{{ assigneeName(item.assignee_id) }} · 修订 {{ item.revision }} ·
            {{ new Date(item.updated_at).toLocaleString() }}
          </p>
        </div>
        <IssueStatusBadge :status="item.status" /><PriorityBadge :priority="item.priority" />
      </li>
    </ul>
    <button
      v-if="cursor"
      class="button"
      :disabled="loading || busy"
      @click="load(true)"
    >
      加载更多工单
    </button>
  </section>
</template>
