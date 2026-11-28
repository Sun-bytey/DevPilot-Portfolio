<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import IssueForm from '../../components/IssueForm.vue';
import PriorityBadge from '../../components/PriorityBadge.vue';
import IssueStatusBadge from '../../components/IssueStatusBadge.vue';
import * as api from '../../api/issues';
import { ApiError, errorMessage } from '../../api/client';
import { useSpaceStore } from '../../stores/space';
const spaces = useSpaceStore();
const route = useRoute();
const sid = computed(() => String(route.params.spaceId));
const iid = computed(() => String(route.params.issueId));
const issue = ref<api.Issue | null>(null);
const assignees = ref<api.Assignee[]>([]);
const history = ref<api.Revision[]>([]);
const comments = ref<api.Comment[]>([]);
const historyCursor = ref<number | null>(null);
const commentCursor = ref<string | null>(null);
const loading = ref(false);
const busy = ref(false);
const editing = ref(false);
const error = ref('');
const notice = ref('');
const conflict = ref(false);
const unavailable = ref(false);
const target = ref<api.Status>('in_progress');
const reason = ref('');
const body = ref('');
let generation = 0;
let controller: AbortController | undefined;
const pending = new Map<string, { payload: string; key: string }>();
const allowed = computed(() => (issue.value ? api.transitions[issue.value.status] : []));
function actionKey(scope: string, payload: unknown) {
  const value = JSON.stringify(payload);
  const old = pending.get(scope);
  if (old?.payload === value) return old.key;
  const key = crypto.randomUUID();
  pending.set(scope, { payload: value, key });
  return key;
}
async function load() {
  controller?.abort();
  controller = new AbortController();
  const signal = controller.signal;
  const sequence = ++generation;
  const spaceId = sid.value;
  const issueId = iid.value;
  loading.value = true;
  busy.value = false;
  error.value = '';
  conflict.value = false;
  unavailable.value = false;
  try {
    const [current, revisions, entries, options] = await Promise.all([
      api.getIssue(spaceId, issueId, signal),
      api.listHistory(spaceId, issueId, undefined, signal),
      api.listComments(spaceId, issueId, undefined, signal),
      api.listAssignees(spaceId, signal),
      spaces.items.length ? Promise.resolve() : spaces.load(),
    ]);
    if (sequence !== generation) return;
    issue.value = current;
    history.value = revisions.items;
    comments.value = entries.items;
    assignees.value = options;
    historyCursor.value = revisions.next_cursor ?? null;
    commentCursor.value = entries.next_cursor ?? null;
    target.value = api.transitions[current.status][0] ?? 'open';
    editing.value = false;
  } catch (failure) {
    if (sequence !== generation) return;
    unavailable.value = failure instanceof ApiError && failure.status === 404;
    if (unavailable.value) issue.value = null;
    error.value = errorMessage(failure);
  } finally {
    if (sequence === generation) loading.value = false;
  }
}
function reload() {
  if (editing.value && !window.confirm('重新加载将替换尚未保存的编辑内容，是否继续？')) return;
  void load();
}
async function perform(action: () => Promise<unknown>, message: string, scope?: string) {
  if (busy.value || loading.value) return;
  const sequence = generation;
  busy.value = true;
  error.value = '';
  notice.value = '';
  conflict.value = false;
  try {
    await action();
    if (sequence !== generation) return;
    if (scope) pending.delete(scope);
    const refreshed = generation + 1;
    await load();
    if (generation === refreshed) notice.value = message;
  } catch (failure) {
    if (sequence !== generation) return;
    conflict.value = failure instanceof ApiError && failure.code === 'REVISION_CONFLICT';
    error.value = errorMessage(failure);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
async function save(fields: api.IssueInput) {
  if (!issue.value) return;
  const spaceId = sid.value;
  const issueId = iid.value;
  const revision = issue.value.revision;
  await perform(() => api.updateIssue(spaceId, issueId, fields, revision), '工单已保存。');
}
async function transition() {
  if (!issue.value) return;
  const spaceId = sid.value;
  const issueId = iid.value;
  const revision = issue.value.revision;
  const next = target.value;
  const explanation = reason.value.trim() || null;
  if (next === 'open' && !explanation) {
    error.value = '重新打开工单必须填写原因。';
    return;
  }
  await perform(
    () =>
      api.transitionIssue(
        spaceId,
        issueId,
        next,
        explanation,
        revision,
        actionKey('transition', { next, explanation, revision }),
      ),
    '工单状态已更新。',
    'transition',
  );
  if (!error.value) reason.value = '';
}
async function comment() {
  const spaceId = sid.value;
  const issueId = iid.value;
  const content = body.value.trim();
  if (!content) return;
  await perform(
    () => api.addComment(spaceId, issueId, content, actionKey('comment', content)),
    '评论已添加。',
    'comment',
  );
  if (!error.value) body.value = '';
}
async function more(kind: 'history' | 'comments') {
  const sequence = generation;
  const spaceId = sid.value;
  const issueId = iid.value;
  busy.value = true;
  error.value = '';
  try {
    if (kind === 'history') {
      const result = await api.listHistory(spaceId, issueId, historyCursor.value ?? undefined);
      if (sequence !== generation) return;
      history.value.push(...result.items);
      historyCursor.value = result.next_cursor ?? null;
    } else {
      const result = await api.listComments(spaceId, issueId, commentCursor.value ?? undefined);
      if (sequence !== generation) return;
      comments.value.push(...result.items);
      commentCursor.value = result.next_cursor ?? null;
    }
  } catch (failure) {
    if (sequence === generation) error.value = errorMessage(failure);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
watch(
  () => `${sid.value}/${iid.value}`,
  () => {
    issue.value = null;
    history.value = [];
    comments.value = [];
    editing.value = false;
    notice.value = '';
    body.value = '';
    reason.value = '';
    pending.clear();
    void load();
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  ++generation;
  controller?.abort();
});
const name = (id: string | null) =>
  id ? (assignees.value.find((item) => item.user_id === id)?.username ?? '原空间成员') : '未分配';
const actionLabels = { create: '创建工单', update: '编辑工单', transition: '变更状态' };
</script>
<template>
  <nav
    class="issue-actions issue-page-nav"
    aria-label="工单导航"
  >
    <RouterLink
      :to="`/s/${sid}/issues`"
      class="text-button"
      >返回工单列表</RouterLink
    ><RouterLink
      :to="`/s/${sid}/settings`"
      class="text-button"
      >空间设置</RouterLink
    >
  </nav>
  <p
    v-if="loading"
    role="status"
    class="muted"
  >
    正在加载工单…
  </p>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
  </p>
  <p
    v-if="conflict"
    class="notice"
  >
    编辑内容仍保留在表单中。请先复制需要保留的内容，再重新加载最新工单。
  </p>
  <button
    v-if="error"
    class="button"
    :disabled="busy || loading"
    @click="reload"
  >
    重新加载最新工单
  </button>
  <p
    v-if="notice"
    role="status"
    class="notice"
  >
    {{ notice }}
  </p>
  <section
    v-if="unavailable"
    class="surface issue-section"
  >
    <h1>无法访问这个工单</h1>
    <p>工单不存在，或你已失去当前空间的访问权限。</p>
  </section>
  <template v-if="issue">
    <header class="page-header">
      <div>
        <h1>{{ issue.issue_no }} · {{ issue.title }}</h1>
        <p class="muted">
          <IssueStatusBadge :status="issue.status" /> ·
          <PriorityBadge :priority="issue.priority" /> · 修订
          {{ issue.revision }}
        </p>
      </div>
      <button
        v-if="issue.can_edit && !editing"
        class="button primary"
        :disabled="busy || loading"
        @click="editing = true"
      >
        编辑工单
      </button>
    </header>
    <section
      class="surface issue-section"
      aria-label="工单内容"
    >
      <template v-if="editing"
        ><h2>编辑工单</h2>
        <IssueForm
          :initial="issue"
          :assignees="assignees"
          :busy="busy || loading"
          label="保存工单"
          @submit="save"
          @cancel="editing = false"
      /></template>
      <template v-else
        ><dl class="issue-facts">
          <div>
            <dt>创建者</dt>
            <dd>{{ name(issue.creator_id) }}</dd>
          </div>
          <div>
            <dt>负责人</dt>
            <dd>{{ name(issue.assignee_id) }}</dd>
          </div>
          <div>
            <dt>来源</dt>
            <dd>
              {{
                issue.metadata.origin === 'seed'
                  ? '自建模拟样例'
                  : issue.metadata.origin === 'agent'
                    ? 'Agent 草稿经人工批准'
                    : '人工创建'
              }}
            </dd>
          </div>
          <div>
            <dt>最后更新</dt>
            <dd>{{ new Date(issue.updated_at).toLocaleString() }}</dd>
          </div>
        </dl>
        <h2>问题描述</h2>
        <p class="issue-prose">{{ issue.description }}</p>
        <h2>复现步骤</h2>
        <ol class="issue-prose">
          <li
            v-for="(step, index) in issue.reproduction_steps"
            :key="index"
          >
            {{ step }}
          </li>
        </ol>
        <h2>验收条件</h2>
        <ol class="issue-prose">
          <li
            v-for="(criterion, index) in issue.acceptance_criteria"
            :key="index"
          >
            {{ criterion }}
          </li>
        </ol></template
      >
    </section>
    <section
      v-if="issue.can_edit && !editing"
      class="surface issue-section"
      aria-labelledby="transition-heading"
    >
      <h2 id="transition-heading">推进状态</h2>
      <form
        class="stack-form issue-form"
        @submit.prevent="transition"
      >
        <label for="transition-target">目标状态</label
        ><select
          id="transition-target"
          v-model="target"
          :disabled="busy || loading"
        >
          <option
            v-for="status in allowed"
            :key="status"
            :value="status"
          >
            {{ api.statusLabels[status] }}
          </option></select
        ><label for="transition-reason"
          >变更原因{{ target === 'open' ? '（重新打开必填）' : '（可选）' }}</label
        ><textarea
          id="transition-reason"
          v-model="reason"
          rows="2"
          maxlength="1000"
          :required="target === 'open'"
          :disabled="busy || loading"
        /><button
          class="button fit-content"
          :disabled="busy || loading"
        >
          更新状态
        </button>
      </form>
    </section>
    <section
      class="surface issue-section"
      aria-labelledby="comments-heading"
    >
      <h2 id="comments-heading">评论</h2>
      <p
        v-if="!comments.length"
        class="muted"
      >
        还没有评论。
      </p>
      <ol class="issue-comments">
        <li
          v-for="entry in comments"
          :key="entry.id"
        >
          <p class="row-meta">
            {{ entry.author_username }} · {{ new Date(entry.created_at).toLocaleString() }}
          </p>
          <p class="issue-prose">{{ entry.body }}</p>
        </li>
      </ol>
      <button
        v-if="commentCursor"
        class="button"
        :disabled="busy || loading || editing"
        @click="more('comments')"
      >
        加载更多评论
      </button>
      <form
        v-if="issue.can_comment && !editing"
        class="stack-form issue-form"
        @submit.prevent="comment"
      >
        <label for="comment-body">添加评论</label
        ><textarea
          id="comment-body"
          v-model="body"
          required
          maxlength="5000"
          rows="3"
          :disabled="busy || loading"
        /><button
          class="button fit-content"
          :disabled="busy || loading || !body.trim()"
        >
          发表评论
        </button>
      </form>
      <p
        v-else-if="!issue.can_comment"
        class="muted"
      >
        你当前只能阅读工单与评论。
      </p>
    </section>
    <section
      class="surface issue-section"
      aria-labelledby="history-heading"
    >
      <h2 id="history-heading">修订历史</h2>
      <p class="muted">每次编辑和状态流转都会保留当时的完整工单快照。</p>
      <ol class="issue-history">
        <li
          v-for="entry in history"
          :key="entry.revision"
        >
          <details>
            <summary>
              修订 {{ entry.revision }} · {{ actionLabels[entry.action] }} ·
              <IssueStatusBadge :status="entry.snapshot.status" /> · {{ entry.actor_username }}
            </summary>
            <p class="row-meta">{{ new Date(entry.created_at).toLocaleString() }}</p>
            <p v-if="entry.reason">原因：{{ entry.reason }}</p>
            <h3>{{ entry.snapshot.title }}</h3>
            <p class="issue-prose">{{ entry.snapshot.description }}</p>
            <p>
              <PriorityBadge :priority="entry.snapshot.priority" /> · 负责人：{{
                name(entry.snapshot.assignee_id)
              }}
            </p>
            <h3>复现步骤</h3>
            <ol>
              <li
                v-for="(step, index) in entry.snapshot.reproduction_steps"
                :key="index"
              >
                {{ step }}
              </li>
            </ol>
            <h3>验收条件</h3>
            <ol>
              <li
                v-for="(criterion, index) in entry.snapshot.acceptance_criteria"
                :key="index"
              >
                {{ criterion }}
              </li>
            </ol>
          </details>
        </li>
      </ol>
      <button
        v-if="historyCursor"
        class="button"
        :disabled="busy || loading || editing"
        @click="more('history')"
      >
        加载更多历史
      </button>
    </section>
  </template>
</template>
