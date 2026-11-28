<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import * as api from '../../api/spaces';
import { ApiError, errorMessage } from '../../api/client';
import { useAuthStore } from '../../stores/auth';
import { useSpaceStore } from '../../stores/space';
const route = useRoute();
const auth = useAuthStore();
const spaces = useSpaceStore();
const space = ref<api.Space | null>(null);
const members = ref<api.Member[]>([]);
const memberCursor = ref<string | null>(null);
const loading = ref(true);
const busy = ref(false);
const error = ref('');
const notice = ref('');
const unavailable = ref(false);
const name = ref('');
const version = ref('');
const username = ref('');
const role = ref<api.AssignableRole>('member');
const targetOwner = ref('');
const sid = computed(() => String(route.params.spaceId));
const manager = computed(() => space.value && ['owner', 'maintainer'].includes(space.value.role));
const writable = computed(() => manager.value && !space.value?.archived_at);
const transferable = computed(() =>
  members.value.filter((member) => member.user_id !== auth.user?.id && member.is_active),
);
const pending = new Map<string, { payload: string; key: string }>();
let loadSequence = 0;
function actionKey(scope: string, payload: unknown) {
  const value = JSON.stringify(payload);
  const old = pending.get(scope);
  if (old?.payload === value) return old.key;
  const key = crypto.randomUUID();
  pending.set(scope, { payload: value, key });
  return key;
}
async function loadMembers(more = false, id = sid.value, sequence = loadSequence) {
  const result = await api.listMembers(id, more ? (memberCursor.value ?? undefined) : undefined);
  if (sequence !== loadSequence) return;
  members.value = more
    ? [...new Map([...members.value, ...result.items].map((item) => [item.user_id, item])).values()]
    : result.items;
  memberCursor.value = result.next_cursor ?? null;
}
async function load() {
  const sequence = ++loadSequence;
  const id = sid.value;
  loading.value = true;
  unavailable.value = false;
  error.value = '';
  try {
    const result = await api.getSpace(id);
    if (sequence !== loadSequence) return;
    space.value = result;
    name.value = space.value.name;
    version.value = space.value.default_product_version ?? '';
    members.value = [];
    memberCursor.value = null;
    if (manager.value) await loadMembers(false, id, sequence);
    if (!spaces.items.length) await spaces.load();
  } catch (reason) {
    if (sequence !== loadSequence) return;
    unavailable.value = reason instanceof ApiError && reason.status === 404;
    if (unavailable.value) {
      space.value = null;
      await spaces.load().catch(() => {});
    }
    error.value = errorMessage(reason);
  } finally {
    if (sequence === loadSequence) loading.value = false;
  }
}
async function moreMembers() {
  busy.value = true;
  error.value = '';
  try {
    await loadMembers(true);
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
async function run(action: () => Promise<unknown>, message: string, scope?: string) {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  notice.value = '';
  try {
    await action();
    if (scope) pending.delete(scope);
    await spaces.load();
    await load();
    notice.value = message;
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
async function save() {
  if (!space.value) return;
  const body = {
    name: name.value.trim(),
    default_product_version: version.value.trim() || null,
    expected_revision: space.value.revision,
  };
  await run(() => api.updateSpace(sid.value, body), '空间信息已保存。');
}
async function add() {
  const account = username.value.trim();
  const assigned = role.value;
  await run(
    () => api.addMember(sid.value, account, assigned, actionKey('add', { account, assigned })),
    '成员已添加。',
    'add',
  );
  if (!error.value) username.value = '';
}
async function change(member: api.Member, event: Event) {
  const selected = (event.target as HTMLSelectElement).value as api.AssignableRole;
  await run(
    () => api.updateMember(sid.value, member.user_id, selected, member.revision),
    '成员角色已更新。',
  );
  if (error.value) (event.target as HTMLSelectElement).value = member.role;
}
async function remove(member: api.Member) {
  if (
    !window.confirm(
      `确认从“${space.value?.name}”移除 ${member.username}？该账号将立即失去空间访问权限。`,
    )
  )
    return;
  await run(() => api.removeMember(sid.value, member.user_id, member.revision), '成员已移除。');
}
async function transfer() {
  if (!space.value || !targetOwner.value) return;
  const target = members.value.find((member) => member.user_id === targetOwner.value);
  if (!window.confirm(`确认将“${space.value.name}”转移给 ${target?.username}？你将成为维护者。`))
    return;
  const id = targetOwner.value;
  const revision = space.value.revision;
  await run(
    () => api.transferOwner(sid.value, id, revision, actionKey('transfer', { id, revision })),
    '空间所有权已转移。',
    'transfer',
  );
}
async function archive() {
  if (
    !space.value ||
    !window.confirm(`确认归档“${space.value.name}”？归档后空间和成员设置将只读。`)
  )
    return;
  const revision = space.value.revision;
  await run(
    () => api.archiveSpace(sid.value, revision, actionKey('archive', { revision })),
    '空间已归档。',
    'archive',
  );
}
watch(
  sid,
  () => {
    space.value = null;
    notice.value = '';
    targetOwner.value = '';
    pending.clear();
    void load();
  },
  { immediate: true },
);
</script>

<template>
  <RouterLink
    to="/spaces"
    class="breadcrumb"
    >返回空间总览</RouterLink
  >
  <p
    v-if="loading && !space"
    role="status"
  >
    正在加载空间…
  </p>
  <p
    v-if="error"
    role="alert"
    class="error-message"
  >
    {{ error }}
    <button
      class="text-button"
      :disabled="loading || busy"
      @click="load"
    >
      刷新空间
    </button>
  </p>
  <p
    v-if="notice"
    role="status"
    class="notice"
  >
    {{ notice }}
  </p>
  <section
    v-if="unavailable"
    class="surface empty-state"
  >
    <h1>无法访问这个空间</h1>
    <p>空间不存在，或你的成员权限已被移除。</p>
    <RouterLink
      to="/spaces"
      class="button"
      >查看我的空间</RouterLink
    >
  </section>
  <template v-else-if="space">
    <header class="page-header">
      <div>
        <h1>{{ space.name }}</h1>
        <p class="muted">空间设置与团队访问权限</p>
      </div>
      <span class="badge">{{ api.roleLabel[space.role] }}</span>
    </header>
    <p
      v-if="space.archived_at"
      class="notice"
      role="status"
    >
      这个空间已归档，所有设置均为只读。
    </p>
    <p
      v-else-if="!manager"
      class="notice"
    >
      你可以查看空间信息。设置和成员管理由空间所有者或维护者操作。
    </p>
    <div
      class="surface settings-body"
      :aria-busy="busy || loading"
    >
      <section
        class="settings-section"
        aria-labelledby="basic-title"
      >
        <h2 id="basic-title">基本信息</h2>
        <form
          class="stack-form form-width"
          @submit.prevent="save"
        >
          <label for="settings-name">空间名称</label
          ><input
            id="settings-name"
            v-model="name"
            required
            maxlength="100"
            :disabled="!writable || busy || loading"
          />
          <label for="product-version">默认业务版本</label
          ><input
            id="product-version"
            v-model="version"
            maxlength="100"
            placeholder="未设置"
            :disabled="!writable || busy || loading"
          />
          <p class="field-hint">用于区分空间资料适用的业务版本，可以留空。</p>
          <button
            v-if="writable"
            class="button primary fit-content"
            :disabled="busy || loading || !name.trim()"
          >
            {{ busy ? '正在处理…' : '保存空间信息' }}
          </button>
        </form>
      </section>
      <section
        v-if="manager"
        class="settings-section"
        aria-labelledby="members-title"
      >
        <div class="list-heading">
          <h2 id="members-title">团队成员</h2>
          <span class="muted">{{ members.length }} 位已加载成员</span>
        </div>
        <form
          v-if="writable"
          class="member-form"
          @submit.prevent="add"
        >
          <div>
            <label for="member-username">已有账号的用户名</label
            ><input
              id="member-username"
              v-model="username"
              required
              minlength="3"
              maxlength="64"
              :disabled="busy"
            />
          </div>
          <div>
            <label for="member-role">空间角色</label
            ><select
              id="member-role"
              v-model="role"
              :disabled="busy"
            >
              <option value="maintainer">维护者</option>
              <option value="member">成员</option>
              <option value="viewer">只读成员</option>
            </select>
          </div>
          <button
            class="button"
            :disabled="busy || !username.trim()"
          >
            添加成员
          </button>
        </form>
        <p class="mobile-table-hint">左右滑动查看完整成员信息与操作。</p>
        <div
          class="table-scroll"
          tabindex="0"
          role="region"
          aria-label="成员表格，可横向滚动"
        >
          <table>
            <caption class="sr-only">
              当前空间成员与角色
            </caption>
            <thead>
              <tr>
                <th scope="col">账号</th>
                <th scope="col">角色</th>
                <th scope="col">账号状态</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="member in members"
                :key="member.user_id"
              >
                <td>
                  {{ member.username }}
                  <span
                    v-if="member.user_id === auth.user?.id"
                    class="muted"
                    >（你）</span
                  >
                </td>
                <td>
                  <select
                    v-if="writable && member.role !== 'owner'"
                    :value="member.role"
                    :aria-label="`${member.username}的角色`"
                    :disabled="busy || loading"
                    @change="change(member, $event)"
                  >
                    <option value="maintainer">维护者</option>
                    <option value="member">成员</option>
                    <option value="viewer">只读成员</option></select
                  ><span v-else>{{ api.roleLabel[member.role] }}</span>
                </td>
                <td>{{ member.is_active ? '正常' : '已停用' }}</td>
                <td>
                  <button
                    v-if="writable && member.role !== 'owner'"
                    class="text-button danger-text"
                    :aria-label="`移除 ${member.username}`"
                    :disabled="busy || loading"
                    @click="remove(member)"
                  >
                    移除</button
                  ><span
                    v-else
                    class="muted"
                    >{{ member.role === 'owner' ? '所有者受保护' : '只读' }}</span
                  >
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <button
          v-if="memberCursor"
          class="button"
          :disabled="busy || loading"
          @click="moreMembers"
        >
          加载更多成员
        </button>
        <p class="field-hint">
          维护者可管理成员；成员可参与协作；只读成员可查看内容。所有者只能通过转移操作变更。
        </p>
      </section>
      <section
        v-if="space.role === 'owner' && !space.archived_at"
        class="settings-section"
        aria-labelledby="ownership-title"
      >
        <h2 id="ownership-title">所有权与归档</h2>
        <form
          class="transfer-form"
          @submit.prevent="transfer"
        >
          <label for="owner-target">将所有权转移给</label>
          <div class="input-action">
            <select
              id="owner-target"
              v-model="targetOwner"
              required
              :disabled="busy"
            >
              <option
                value=""
                disabled
              >
                选择一个有效成员
              </option>
              <option
                v-for="member in transferable"
                :key="member.user_id"
                :value="member.user_id"
              >
                {{ member.username }}
              </option></select
            ><button
              class="button"
              :disabled="busy || !targetOwner"
            >
              转移所有权
            </button>
          </div>
          <p class="field-hint">转移成功后，你将成为维护者。空间始终保留一名所有者。</p>
        </form>
        <div class="archive-row">
          <div>
            <h3>归档空间</h3>
            <p class="muted">保留空间资料，将当前空间与成员管理设为只读。</p>
          </div>
          <button
            class="button danger"
            :disabled="busy || loading"
            @click="archive"
          >
            归档空间
          </button>
        </div>
      </section>
    </div>
  </template>
</template>
