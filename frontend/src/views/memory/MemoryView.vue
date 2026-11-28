<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import { ApiError, errorMessage } from '../../api/client';
import * as api from '../../api/memory';
import { getSpace, type Space } from '../../api/spaces';
import { useSpaceStore } from '../../stores/space';

const route = useRoute();
const spaces = useSpaceStore();
const sid = computed(() => String(route.params.spaceId));
const space = ref<Space | null>(null);
const items = ref<api.Memory[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const busy = ref(false);
const error = ref('');
const notice = ref('');
const content = ref('');
const kind = ref<api.MemoryInput['kind']>('preference');
const editing = ref<api.Memory | null>(null);
const editContent = ref('');
const editKind = ref<api.MemoryInput['kind']>('preference');
const conflict = ref(false);
let controller: AbortController | undefined;
let generation = 0;
let pending: { payload: string; key: string } | null = null;
const groups = computed(() =>
  [
    { title: '待确认', status: 'candidate', empty: '暂无待确认记忆。' },
    { title: '已确认', status: 'confirmed', empty: '确认后的记忆会用于你在本空间的新任务。' },
  ].map((group) => ({
    ...group,
    items: items.value.filter((item) => item.status === group.status),
  })),
);
const blocked = computed(() => busy.value || loading.value || Boolean(space.value?.archived_at));
async function load(more = false) {
  const token = ++generation;
  controller?.abort();
  controller = new AbortController();
  loading.value = true;
  error.value = '';
  try {
    const [result, currentSpace] = await Promise.all([
      api.listMemories(
        sid.value,
        more ? (cursor.value ?? undefined) : undefined,
        controller.signal,
      ),
      getSpace(sid.value),
      spaces.load(),
    ]);
    if (token !== generation) return;
    items.value = more
      ? [...new Map([...items.value, ...result.items].map((item) => [item.id, item])).values()]
      : result.items;
    cursor.value = result.next_cursor ?? null;
    space.value = currentSpace;
  } catch (reason) {
    if (token !== generation) return;
    error.value = errorMessage(reason);
    if (reason instanceof ApiError && [403, 404].includes(reason.status)) {
      items.value = [];
      space.value = null;
      editing.value = null;
    }
  } finally {
    if (token === generation) loading.value = false;
  }
}
function edit(item: api.Memory) {
  editing.value = item;
  editContent.value = item.content;
  editKind.value = item.kind === 'project_rule' ? 'project_rule' : 'preference';
  conflict.value = false;
  notice.value = '';
}
async function reload() {
  if (editing.value && !window.confirm('重新加载会放弃尚未保存的修改，是否继续？')) return;
  editing.value = null;
  conflict.value = false;
  await load();
}
async function mutate(action: 'create' | 'edit' | 'confirm' | 'delete', item?: api.Memory) {
  if (blocked.value) return;
  if (
    action === 'delete' &&
    !window.confirm(
      item?.status === 'candidate'
        ? '拒绝这条候选记忆？它不会用于后续任务。'
        : '删除这条记忆？后续任务将不再使用它，旧运行仍保留为历史。',
    )
  )
    return;
  const token = generation,
    id = sid.value;
  busy.value = true;
  error.value = '';
  notice.value = '';
  try {
    let result: api.Memory;
    if (action === 'create') {
      const data = { content: content.value.trim(), kind: kind.value };
      const payload = JSON.stringify(data);
      if (!pending || pending.payload !== payload) pending = { payload, key: crypto.randomUUID() };
      result = await api.createMemory(id, data, pending.key);
    } else {
      if (!item) return;
      result =
        action === 'edit'
          ? await api.updateMemory(id, item, {
              content: editContent.value.trim(),
              kind: editKind.value,
            })
          : action === 'confirm'
            ? await api.confirmMemory(id, item)
            : await api.deleteMemory(id, item);
    }
    if (token !== generation || id !== sid.value) return;
    items.value = [result, ...items.value.filter((value) => value.id !== result.id)].filter(
      (value) => value.status !== 'deleted',
    );
    if (action === 'create') {
      content.value = '';
      pending = null;
    }
    if (action === 'edit' || editing.value?.id === result.id) editing.value = null;
    notice.value =
      action === 'delete'
        ? '这条记忆已移除，后续任务不再使用。'
        : result.status === 'candidate'
          ? '修改已保存，仍需确认后才会使用。'
          : '记忆已确认，将用于本空间的后续任务。';
  } catch (reason) {
    if (token !== generation) return;
    error.value = errorMessage(reason);
    if (reason instanceof ApiError && reason.code === 'REVISION_CONFLICT') conflict.value = true;
    if (reason instanceof ApiError && [403, 404].includes(reason.status)) {
      items.value = [];
      editing.value = null;
    }
  } finally {
    if (token === generation) busy.value = false;
  }
}
watch(
  sid,
  () => {
    items.value = [];
    editing.value = null;
    content.value = '';
    notice.value = '';
    busy.value = false;
    pending = null;
    void load();
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  ++generation;
  controller?.abort();
});
</script>

<template>
  <div class="page-header">
    <div>
      <h1>我的记忆</h1>
      <p class="muted">{{ space?.name }} · 仅你本人可见，按空间分别保存。</p>
    </div>
    <RouterLink :to="`/s/${sid}/workspace`">返回问答工作台</RouterLink>
  </div>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
  </p>
  <p
    v-if="notice"
    class="notice"
    role="status"
  >
    {{ notice }}
  </p>
  <p
    v-if="space?.archived_at"
    class="notice"
  >
    空间已归档，记忆仅供查看。
  </p>
  <section class="surface issue-section">
    <h2>新增已确认记忆</h2>
    <p class="muted">
      保存你希望长期采用的回答偏好或项目约定。人工新增即表示确认；任务中提取的候选需要你单独确认。本次问题的明确要求优先。
    </p>
    <form
      class="issue-form memory-form"
      @submit.prevent="mutate('create')"
    >
      <label for="memory-kind">类型</label
      ><select
        id="memory-kind"
        v-model="kind"
        :disabled="blocked"
      >
        <option value="preference">回答偏好</option>
        <option value="project_rule">项目约定</option>
      </select>
      <label for="memory-content">具体内容</label
      ><textarea
        id="memory-content"
        v-model="content"
        required
        maxlength="1000"
        rows="3"
        :disabled="blocked"
        placeholder="例如：工单需要列出验收步骤。"
      />
      <p class="field-hint">
        请勿保存密码、密钥或访问令牌。删除只影响后续使用；需要排除旧会话文本时，可在工作台清空会话上下文。
      </p>
      <button
        class="button primary"
        :disabled="blocked || !content.trim()"
      >
        {{ busy ? '正在保存…' : '保存并确认' }}
      </button>
    </form>
  </section>
  <p
    v-if="loading"
    class="muted"
    role="status"
  >
    正在读取记忆…
  </p>
  <section
    v-for="group in groups"
    :key="group.status"
    class="surface issue-section"
  >
    <h2>{{ group.title }}</h2>
    <p
      v-if="!group.items.length && !loading"
      class="muted"
    >
      {{ group.empty }}
    </p>
    <ul class="memory-list">
      <li
        v-for="item in group.items"
        :key="item.id"
        class="memory-row"
      >
        <p class="memory-content">{{ item.content }}</p>
        <p class="muted">
          {{ item.kind === 'project_rule' ? '项目约定' : '回答偏好' }} · 修订 {{ item.revision
          }}<template v-if="item.source_run_id">
            ·
            <RouterLink :to="`/s/${sid}/runs/${item.source_run_id}`"
              >查看提取来源</RouterLink
            ></template
          >
        </p>
        <form
          v-if="editing?.id === item.id"
          class="memory-form"
          @submit.prevent="mutate('edit', editing)"
        >
          <label :for="`edit-kind-${item.id}`">类型</label
          ><select
            :id="`edit-kind-${item.id}`"
            v-model="editKind"
            :disabled="blocked"
          >
            <option value="preference">回答偏好</option>
            <option value="project_rule">项目约定</option>
          </select>
          <label :for="`edit-content-${item.id}`">修改内容</label
          ><textarea
            :id="`edit-content-${item.id}`"
            v-model="editContent"
            required
            maxlength="1000"
            rows="3"
            :disabled="blocked"
          />
          <p
            v-if="conflict"
            class="notice"
          >
            内容已有新修订，当前输入已保留。请重新加载后再修改。
          </p>
          <div class="issue-actions">
            <button
              class="button"
              :disabled="blocked || conflict || !editContent.trim()"
            >
              保存修改</button
            ><button
              type="button"
              class="button"
              :disabled="busy"
              @click="editing = null"
            >
              取消修改</button
            ><button
              v-if="conflict"
              type="button"
              class="button"
              :disabled="busy"
              @click="reload"
            >
              放弃修改并加载最新记忆
            </button>
          </div>
        </form>
        <div
          v-else
          class="issue-actions"
        >
          <button
            v-if="item.status === 'candidate'"
            class="button primary"
            :disabled="blocked || conflict"
            @click="mutate('confirm', item)"
          >
            确认这条记忆</button
          ><button
            class="button"
            :disabled="blocked"
            @click="edit(item)"
          >
            修改</button
          ><button
            class="button danger"
            :disabled="blocked || conflict"
            @click="mutate('delete', item)"
          >
            {{ item.status === 'candidate' ? '拒绝候选' : '删除' }}
          </button>
        </div>
      </li>
    </ul>
  </section>
  <div class="issue-actions">
    <button
      v-if="cursor"
      class="button"
      :disabled="blocked"
      @click="load(true)"
    >
      加载更多记忆</button
    ><button
      class="button"
      :disabled="blocked"
      @click="reload"
    >
      重新加载记忆
    </button>
  </div>
</template>

<style scoped>
.memory-list {
  padding: 0;
  margin: 0;
  list-style: none;
}
.memory-row {
  border-top: 1px solid #e1e5e9;
  padding: 20px 0;
}
.memory-content {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-width: 75ch;
}
.memory-form {
  display: grid;
  gap: 10px;
  max-width: 780px;
}
.memory-form select {
  min-width: 0;
  max-width: 100%;
}
.memory-form > button {
  justify-self: start;
}
@media (max-width: 640px) {
  .memory-row .issue-actions {
    align-items: stretch;
    flex-direction: column;
  }
}
</style>
