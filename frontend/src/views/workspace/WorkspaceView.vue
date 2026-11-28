<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { ApiError, errorMessage } from '../../api/client';
import * as conversations from '../../api/conversations';
import * as api from '../../api/runs';
import { getSpace, type Space } from '../../api/spaces';
import CitationDrawer from '../../components/CitationDrawer.vue';
import RunResult from '../../components/RunResult.vue';
import { useSpaceStore } from '../../stores/space';
import { useRunEvents } from '../../composables/useRunEvents';
import { mergeRunSnapshot } from '../../stores/run';

const route = useRoute();
const router = useRouter();
const spaces = useSpaceStore();
const sid = computed(() => String(route.params.spaceId));
const cid = computed(() =>
  route.params.conversationId ? String(route.params.conversationId) : undefined,
);
const space = ref<Space | null>(null);
const items = ref<conversations.Conversation[]>([]);
const conversationCursor = ref<string | null>(null);
const runs = ref<api.Run[]>([]);
const runCursor = ref<string | null>(null);
const current = ref<api.Run | null>(null);
const context = ref<conversations.ConversationDetail | null>(null);
const clearing = ref(false);
const clearConfirm = ref(false);
let clearKey = crypto.randomUUID();
const question = ref('');
const version = ref('');
const title = ref('');
const mode = ref<api.RetrievalConfig['mode']>('hybrid');
const agentMode = ref<'rag' | 'single' | 'multi'>('rag');
const loading = ref(false);
const busy = ref(false);
const error = ref('');
const refreshError = ref('');
const selectedEvidence = ref<string>();
const { error: streamError } = useRunEvents(current, () => void refresh());
let controller: AbortController | undefined;
let generation = 0;
let timer: ReturnType<typeof setTimeout> | undefined;
let alive = true;
let pending: { payload: string; key: string } | null = null;
let conversationKey = crypto.randomUUID();
let conversationPayload = '';
function conversationToken(value: string) {
  if (conversationPayload !== value) {
    conversationKey = crypto.randomUUID();
    conversationPayload = value;
  }
  return conversationKey;
}
const selectedTitle = computed(
  () => items.value.find((item) => item.id === cid.value)?.title ?? '新的资料问答',
);
const blocked = computed(
  () =>
    busy.value ||
    loading.value ||
    Boolean(space.value?.archived_at) ||
    Boolean(current.value && api.activeRun(current.value)),
);
function schedule() {
  clearTimeout(timer);
  if (alive && current.value)
    timer = setTimeout(() => void refresh(), refreshError.value ? 5000 : 2000);
}
async function refresh() {
  if (!current.value || loading.value || busy.value || window.document.hidden) {
    schedule();
    return;
  }
  const sequence = generation;
  try {
    const response = await api.getRun(current.value.id, controller?.signal);
    if (sequence === generation) {
      const finished = api.activeRun(current.value) && !api.activeRun(response);
      current.value = mergeRunSnapshot(current.value, response);
      runs.value = runs.value.map((item) => (item.id === response.id ? response : item));
      refreshError.value = '';
      if (finished && cid.value) {
        const detail = await conversations.conversation(cid.value, controller?.signal);
        if (sequence === generation) context.value = detail;
      }
    }
  } catch (reason) {
    if (sequence === generation) {
      if (reason instanceof ApiError && [403, 404].includes(reason.status)) {
        current.value = null;
        runs.value = [];
        selectedEvidence.value = undefined;
      }
      refreshError.value = errorMessage(reason);
    }
  } finally {
    if (sequence === generation) schedule();
  }
}
async function load() {
  controller?.abort();
  controller = new AbortController();
  clearTimeout(timer);
  const sequence = ++generation;
  loading.value = true;
  error.value = '';
  refreshError.value = '';
  selectedEvidence.value = undefined;
  current.value = null;
  context.value = null;
  clearConfirm.value = false;
  clearing.value = false;
  runs.value = [];
  try {
    const [nextSpace, list] = await Promise.all([
      getSpace(sid.value),
      conversations.listConversations(sid.value, undefined, controller.signal),
      spaces.load(),
    ]);
    if (sequence !== generation) return;
    space.value = nextSpace;
    items.value = list.items;
    conversationCursor.value = list.next_cursor ?? null;
    if (cid.value) {
      const [response, detail] = await Promise.all([
        api.listRuns(sid.value, cid.value, undefined, controller.signal),
        conversations.conversation(cid.value, controller.signal),
      ]);
      if (sequence !== generation) return;
      context.value = detail;
      runs.value = response.items;
      runCursor.value = response.next_cursor ?? null;
      const selected =
        typeof route.query.run === 'string' ? route.query.run : response.items[0]?.id;
      if (selected) {
        const snapshot = await api.getRun(selected, controller.signal);
        if (snapshot.space_id !== sid.value || snapshot.conversation_id !== cid.value)
          throw new Error('此运行不属于当前会话。');
        if (sequence === generation) {
          current.value = snapshot;
          if (!question.value.trim() && !pending) {
            const selected = snapshot.config_snapshot.agent_mode;
            agentMode.value = selected === 'single' || selected === 'multi' ? selected : 'rag';
            version.value = String(snapshot.corpus_manifest.product_version ?? '');
            const savedMode = snapshot.config_snapshot.mode;
            if (savedMode === 'vector' || savedMode === 'hybrid' || savedMode === 'hybrid_rerank')
              mode.value = savedMode;
          }
        }
      }
    }
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) {
      loading.value = false;
      schedule();
    }
  }
}
async function moreConversations() {
  if (!conversationCursor.value || loading.value) return;
  try {
    const result = await conversations.listConversations(sid.value, conversationCursor.value);
    items.value = [
      ...new Map([...items.value, ...result.items].map((item) => [item.id, item])).values(),
    ];
    conversationCursor.value = result.next_cursor ?? null;
  } catch (reason) {
    error.value = errorMessage(reason);
  }
}
async function moreRuns() {
  if (!runCursor.value || loading.value) return;
  try {
    const result = await api.listRuns(sid.value, cid.value, runCursor.value);
    runs.value = [
      ...new Map([...runs.value, ...result.items].map((item) => [item.id, item])).values(),
    ];
    runCursor.value = result.next_cursor ?? null;
  } catch (reason) {
    error.value = errorMessage(reason);
  }
}
async function newConversation() {
  if (busy.value || !title.value.trim()) return;
  busy.value = true;
  error.value = '';
  try {
    const item = await conversations.createConversation(
      sid.value,
      title.value.trim(),
      conversationToken(title.value.trim()),
    );
    conversationKey = crypto.randomUUID();
    title.value = '';
    await router.push(`/s/${sid.value}/workspace/${item.id}`);
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
async function clearContext() {
  if (!cid.value || !context.value || blocked.value || clearing.value) return;
  const sequence = generation,
    id = cid.value;
  clearing.value = true;
  error.value = '';
  try {
    await conversations.clearContext(id, context.value.context_revision, clearKey);
    const detail = await conversations.conversation(id, controller?.signal);
    if (sequence !== generation || id !== cid.value) return;
    context.value = detail;
    clearConfirm.value = false;
    clearKey = crypto.randomUUID();
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) clearing.value = false;
  }
}
async function send() {
  if (blocked.value || !question.value.trim()) return;
  const id = sid.value;
  const input = question.value.trim();
  const payload = JSON.stringify({
    cid: cid.value,
    input,
    version: version.value,
    mode: mode.value,
    agentMode: agentMode.value,
  });
  if (!pending || pending.payload !== payload) pending = { payload, key: crypto.randomUUID() };
  busy.value = true;
  error.value = '';
  try {
    let target = cid.value;
    if (!target) {
      const item = await conversations.createConversation(
        id,
        input.slice(0, 60),
        conversationToken(input.slice(0, 60)),
      );
      target = item.id;
      conversationKey = crypto.randomUUID();
      await router.replace(`/s/${id}/workspace/${target}`);
    }
    pending.payload = JSON.stringify({
      cid: target,
      input,
      version: version.value,
      mode: mode.value,
      agentMode: agentMode.value,
    });
    const response = await api.createRun(
      target,
      input,
      version.value,
      mode.value,
      pending.key,
      agentMode.value,
    );
    if (sid.value !== id) return;
    question.value = '';
    pending = null;
    await router.replace({ path: `/s/${id}/workspace/${target}`, query: { run: response.id } });
    current.value = response;
    schedule();
  } catch (reason) {
    if (sid.value === id) error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
watch(
  () => [sid.value, cid.value, route.query.run],
  () => void load(),
  { immediate: true },
);
onBeforeUnmount(() => {
  alive = false;
  ++generation;
  controller?.abort();
  clearTimeout(timer);
});
</script>

<template>
  <div class="page-header">
    <div>
      <h1>问答工作台</h1>
      <p class="muted">{{ space?.name }} · 根据资料回答，保留每次运行与引用。</p>
    </div>
    <RouterLink :to="`/s/${sid}/search`">先搜索原文</RouterLink>
  </div>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
  </p>
  <p
    v-if="space?.archived_at"
    class="notice"
  >
    空间已归档，仍可查看自己的问答历史。
  </p>
  <div class="rag-workbench">
    <aside
      class="surface rag-section conversation-list"
      aria-label="我的会话"
    >
      <h2>我的会话</h2>
      <form
        class="new-conversation"
        @submit.prevent="newConversation"
      >
        <label
          >会话名称<input
            v-model="title"
            maxlength="120"
            placeholder="新问题或排障主题" /></label
        ><button
          :disabled="busy || !title.trim() || Boolean(space?.archived_at)"
          class="button"
        >
          新建会话
        </button>
      </form>
      <p
        v-if="!items.length && !loading"
        class="muted"
      >
        发送第一个问题时会自动创建会话。
      </p>
      <nav
        class="conversation-links"
        aria-label="私有会话目录"
      >
        <RouterLink
          v-for="item in items"
          :key="item.id"
          :to="`/s/${sid}/workspace/${item.id}`"
          :aria-current="item.id === cid ? 'page' : undefined"
          >{{ item.title }}</RouterLink
        >
      </nav>
      <button
        v-if="conversationCursor"
        type="button"
        class="button"
        @click="moreConversations"
      >
        更多会话
      </button>
      <p class="muted">会话与运行仅自己可见。</p>
    </aside>
    <div class="question-column">
      <section class="surface rag-section">
        <h2>{{ selectedTitle }}</h2>
        <details
          v-if="context"
          class="conversation-context"
        >
          <summary>会话上下文</summary>
          <p class="muted">
            后续任务使用最近最多 6
            轮用户消息、可用的历史摘要和本空间已确认记忆。本次明确要求优先，资料与工单事实仍需核验。
          </p>
          <p
            v-if="context.context_start_message_id"
            class="notice"
          >
            已清空此前上下文。旧运行仍可查看，新的问题从清空后的消息开始。
          </p>
          <template v-if="context.summary">
            <h3>历史摘要</h3>
            <p>{{ context.summary.summary }}</p>
            <p class="muted">
              版本条件：{{
                (context.summary.version_conditions as string[]).join('；') || '摘要未记录额外条件'
              }}
            </p>
            <details>
              <summary>摘要覆盖范围与来源</summary>
              <p class="muted">
                覆盖到消息 {{ context.summary_source_manifest?.through_message_id }}
              </p>
              <ul>
                <li
                  v-for="id in context.summary_source_manifest?.source_run_ids as string[]"
                  :key="id"
                >
                  <RouterLink :to="`/s/${sid}/runs/${id}`"
                    >查看来源运行 {{ id.slice(0, 8) }}</RouterLink
                  >
                </li>
              </ul>
            </details>
          </template>
          <p
            v-else
            class="muted"
          >
            当前没有可用历史摘要；历史达到预算后会在新任务中生成。
          </p>
          <div class="issue-actions">
            <RouterLink :to="`/s/${sid}/memory`">管理我的记忆</RouterLink
            ><button
              type="button"
              class="button"
              :disabled="blocked || clearing"
              @click="clearConfirm = !clearConfirm"
            >
              清空会话上下文
            </button>
          </div>
          <div
            v-if="clearConfirm"
            class="notice"
          >
            <p>
              清空后，后续任务不再载入此前消息和摘要，已确认记忆仍可使用。旧运行和工单记录会保留。
            </p>
            <div class="issue-actions">
              <button
                type="button"
                class="button danger"
                :disabled="blocked || clearing"
                @click="clearContext"
              >
                {{ clearing ? '正在清空…' : '确认清空上下文' }}</button
              ><button
                type="button"
                class="button"
                :disabled="clearing"
                @click="clearConfirm = false"
              >
                保留当前上下文
              </button>
            </div>
          </div>
        </details>
        <form
          class="question-form"
          @submit.prevent="send"
        >
          <label
            >本次问题<textarea
              v-model="question"
              required
              maxlength="2000"
              rows="4"
              placeholder="例如：v2.1 的领取接口如何处理重复请求？"
            />
          </label>
          <div class="question-options">
            <label
              >处理方式<select
                v-model="agentMode"
                aria-label="处理方式"
              >
                <option value="rag">固定资料问答</option>
                <option value="single">单 Agent 分析</option>
                <option value="multi">多 Agent 协作</option>
              </select></label
            >
            <label
              >业务版本<input
                v-model="version"
                maxlength="100"
                placeholder="留空使用空间默认" /></label
            ><label v-if="agentMode === 'rag'"
              >检索方式<select v-model="mode">
                <option value="vector">向量检索</option>
                <option value="hybrid">混合检索</option>
                <option value="hybrid_rerank">混合检索并重排</option>
              </select></label
            >
          </div>
          <p
            v-if="agentMode === 'single' || agentMode === 'multi'"
            class="muted"
          >
            根据任务查询资料与工单，展示工具观察和分析依据；拟定的工单会作为草稿候选供你审阅。
          </p>
          <p
            v-if="agentMode === 'multi'"
            class="muted"
          >
            最多由资料研究与证据分析两个子任务协作，共享本次预算；部分任务失败时会说明尚未核验的内容。
          </p>
          <p class="muted">每个问题独立检索本次资料；重排会额外调用模型。发送失败会保留输入。</p>
          <button
            class="button primary"
            :disabled="blocked || !question.trim()"
          >
            {{
              busy
                ? '正在提交…'
                : current && api.activeRun(current)
                  ? '等待当前任务结束'
                  : '发送问题'
            }}
          </button>
        </form>
      </section>
      <p
        v-if="loading"
        role="status"
      >
        正在读取会话…
      </p>
      <section
        v-if="current"
        class="surface rag-section"
      >
        <div class="result-tools">
          <RouterLink :to="`/s/${sid}/runs/${current.id}`">独立打开本次运行</RouterLink
          ><button
            type="button"
            class="button"
            @click="refresh"
          >
            刷新结果
          </button>
        </div>
        <RunResult
          :run="current"
          @cite="selectedEvidence = $event"
          @refresh="refresh"
          @update="current = mergeRunSnapshot(current, $event)"
        />
        <p
          v-if="streamError"
          class="notice"
          role="status"
        >
          {{ streamError }}
        </p>
      </section>
      <p
        v-if="refreshError"
        class="error-message"
        role="alert"
      >
        状态刷新失败：{{ refreshError }}
        <button
          type="button"
          class="button"
          @click="refresh"
        >
          重试刷新
        </button>
      </p>
      <section
        v-if="runs.length"
        class="surface rag-section"
      >
        <h2>本会话的运行历史</h2>
        <ul class="run-history">
          <li
            v-for="item in runs"
            :key="item.id"
          >
            <RouterLink :to="{ path: `/s/${sid}/workspace/${cid}`, query: { run: item.id } }">{{
              item.input
            }}</RouterLink
            ><span class="muted"
              >{{ api.statusLabels[item.status] ?? item.status }} ·
              {{ new Date(item.created_at).toLocaleString() }}</span
            >
          </li>
        </ul>
        <button
          v-if="runCursor"
          type="button"
          class="button"
          @click="moreRuns"
        >
          更多运行
        </button>
      </section>
    </div>
  </div>
  <CitationDrawer
    :space-id="sid"
    :run-id="current?.id"
    :evidence-id="selectedEvidence"
    @close="selectedEvidence = undefined"
  />
</template>

<style scoped>
.page-header a {
  flex-shrink: 0;
  white-space: nowrap;
}
.rag-workbench {
  display: grid;
  grid-template-columns: 220px minmax(0, 1fr);
  gap: 24px;
  align-items: start;
}
.question-column {
  min-width: 0;
}
.new-conversation,
.question-form,
.new-conversation label,
.question-form label {
  display: grid;
  gap: 10px;
}
.new-conversation {
  margin-bottom: 20px;
}
.conversation-links {
  display: grid;
  gap: 4px;
}
.conversation-links a {
  padding: 10px 8px;
  color: #34445a;
  overflow-wrap: anywhere;
}
.conversation-links a[aria-current] {
  background: #e8edf2;
  font-weight: 600;
  border-radius: 6px;
}
.question-options {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}
.result-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  border-bottom: 1px solid #dce1e6;
  padding-bottom: 16px;
}
.run-history {
  padding-left: 20px;
}
.run-history li {
  padding-block: 12px;
  overflow-wrap: anywhere;
}
.run-history span {
  display: block;
  margin-top: 4px;
}
@media (max-width: 1100px) {
  .rag-workbench {
    grid-template-columns: 1fr;
  }
  .conversation-links {
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  }
}
@media (max-width: 640px) {
  .question-options {
    grid-template-columns: 1fr;
  }
}
</style>
