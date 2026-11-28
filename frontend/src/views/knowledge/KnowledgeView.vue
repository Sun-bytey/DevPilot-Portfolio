<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import * as api from '../../api/knowledge';
import { ApiError, errorMessage } from '../../api/client';
import { getSpace, type Space } from '../../api/spaces';
import { useSpaceStore } from '../../stores/space';

const route = useRoute();
const router = useRouter();
const spaces = useSpaceStore();
const sid = computed(() => String(route.params.spaceId));
const selected = computed(() =>
  typeof route.query.document === 'string' ? route.query.document : '',
);
const space = ref<Space | null>(null);
const items = ref<api.Document[]>([]);
const document = ref<api.Document | null>(null);
const versions = ref<api.Version[]>([]);
const cursor = ref<string | null>(null);
const versionCursor = ref<number | null>(null);
const loading = ref(false);
const busy = ref(false);
const error = ref('');
const notice = ref('');
const form = ref<'new' | 'version' | null>(null);
const title = ref('');
const tags = ref('*');
const file = ref<File | null>(null);
const fileInput = ref<HTMLInputElement | null>(null);
const confirming = ref(false);
const detailHeading = ref<HTMLHeadingElement | null>(null);
const directoryHeading = ref<HTMLHeadingElement | null>(null);
const jobs = ref<Record<string, api.Job>>({});
const jobErrors = ref<Record<string, string>>({});
const refreshError = ref('');
const manager = computed(() => space.value && ['owner', 'maintainer'].includes(space.value.role));
let pollTimer: ReturnType<typeof setTimeout> | undefined;
let active = true;
const retryKeys = new Map<string, string>();
const writable = computed(
  () =>
    space.value && !space.value.archived_at && ['owner', 'maintainer'].includes(space.value.role),
);
let controller: AbortController | undefined;
let generation = 0;
let pending: { file: File; payload: string; key: string } | null = null;

async function load(more = false, focus = false) {
  controller?.abort();
  controller = new AbortController();
  const signal = controller.signal;
  const sequence = ++generation;
  const id = sid.value;
  const did = selected.value;
  loading.value = true;
  error.value = '';
  try {
    const [current, result, detail, history] = await Promise.all([
      getSpace(id),
      api.listDocuments(id, more ? (cursor.value ?? undefined) : undefined, signal),
      did ? api.getDocument(id, did, signal) : Promise.resolve(null),
      did ? api.listVersions(id, did, undefined, signal) : Promise.resolve(null),
      spaces.items.length ? Promise.resolve() : spaces.load(),
    ]);
    if (sequence !== generation) return;
    space.value = current;
    items.value = more ? [...items.value, ...result.items] : result.items;
    cursor.value = result.next_cursor ?? null;
    document.value = detail;
    versions.value = history?.items ?? [];
    versionCursor.value = history?.next_cursor ?? null;
    refreshError.value = '';
    if (focus && detail) {
      await nextTick();
      if (sequence === generation && window.matchMedia('(max-width: 760px)').matches)
        focusHeading(detailHeading.value);
    }
  } catch (reason) {
    if (sequence === generation) {
      space.value = null;
      items.value = [];
      document.value = null;
      versions.value = [];
      error.value = errorMessage(reason);
    }
  } finally {
    if (sequence === generation) {
      loading.value = false;
      schedulePoll();
    }
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  if (
    active &&
    (items.value.some((item) => item.latest_version && api.processing(item.latest_version)) ||
      versions.value.some(api.processing))
  )
    pollTimer = setTimeout(() => void poll(), refreshError.value ? 5000 : 2000);
}
async function poll() {
  if (loading.value || busy.value || form.value || window.document.hidden) {
    schedulePoll();
    return;
  }
  const sequence = generation;
  const id = sid.value;
  const pendingVersions = versions.value.filter(api.processing);
  const docIds = new Set(
    items.value
      .filter((item) => item.latest_version && api.processing(item.latest_version))
      .map((item) => item.id),
  );
  if (document.value && pendingVersions.length) docIds.add(document.value.id);
  try {
    const [documents, updated, details] = await Promise.all([
      Promise.all([...docIds].map((did) => api.getDocument(id, did, controller?.signal))),
      Promise.all(
        pendingVersions.map((version) => api.getVersion(id, version.id, controller?.signal)),
      ),
      Promise.all(
        manager.value
          ? pendingVersions
              .filter((version) => jobs.value[version.id] && version.job_id)
              .map(
                async (version) =>
                  [version.id, await api.getJob(id, version.job_id!, controller?.signal)] as const,
              )
          : [],
      ),
    ]);
    if (sequence !== generation) return;
    const changed = new Map(documents.map((item) => [item.id, item]));
    items.value = items.value.map((item) => changed.get(item.id) ?? item);
    if (document.value) document.value = changed.get(document.value.id) ?? document.value;
    const changedVersions = new Map(updated.map((item) => [item.id, item]));
    versions.value = versions.value.map((item) => changedVersions.get(item.id) ?? item);
    for (const [vid, job] of details) jobs.value[vid] = job;
    refreshError.value = '';
  } catch (reason) {
    if (sequence === generation) {
      if (reason instanceof ApiError && [403, 404].includes(reason.status)) {
        await load();
        return;
      }
      refreshError.value = '状态暂时无法更新，将自动重试，也可以手动刷新。';
    }
  } finally {
    if (sequence === generation) schedulePoll();
  }
}
async function inspectJob(version: api.Version, event: Event) {
  if (!(event.target as HTMLDetailsElement).open || !version.job_id) return;
  const sequence = generation;
  try {
    const result = await api.getJob(sid.value, version.job_id, controller?.signal);
    if (sequence === generation) {
      jobs.value[version.id] = result;
      delete jobErrors.value[version.id];
    }
  } catch (reason) {
    if (sequence === generation) jobErrors.value[version.id] = errorMessage(reason);
  }
}
async function retry(version: api.Version) {
  if (busy.value) return;
  const sequence = generation;
  const key = retryKeys.get(version.id) ?? crypto.randomUUID();
  retryKeys.set(version.id, key);
  busy.value = true;
  error.value = '';
  try {
    await api.retryIndex(sid.value, version.id, key);
    if (sequence !== generation) return;
    retryKeys.delete(version.id);
    delete jobs.value[version.id];
    notice.value = `版本 ${version.version_no} 已提交重试。`;
    busy.value = false;
    await load();
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
function focusHeading(heading: HTMLHeadingElement | null) {
  heading?.focus({ preventScroll: true });
  heading?.scrollIntoView({ block: 'start' });
}

function openForm(mode: 'new' | 'version') {
  form.value = mode;
  title.value = mode === 'version' ? (document.value?.title ?? '') : '';
  tags.value = '*';
  file.value = null;
  if (fileInput.value) fileInput.value.value = '';
  pending = null;
  error.value = '';
  notice.value = '';
}
function chooseFile(event: Event) {
  file.value = (event.target as HTMLInputElement).files?.[0] ?? null;
}
async function upload() {
  if (busy.value || !file.value) return;
  let applicable: string[];
  try {
    applicable = api.versionTags(tags.value);
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '业务版本填写有误。';
    return;
  }
  if (file.value.size > 20 * 1024 * 1024) {
    error.value = '单文件不能超过 20 MiB。';
    return;
  }
  const id = sid.value;
  const did = form.value === 'version' ? document.value?.id : undefined;
  if (form.value === 'version' && !did) return;
  const sequence = generation;
  const payload = JSON.stringify([id, did, title.value.trim(), applicable]);
  if (!pending || pending.file !== file.value || pending.payload !== payload)
    pending = { file: file.value, payload, key: crypto.randomUUID() };
  busy.value = true;
  error.value = '';
  try {
    const result = await api.upload(id, file.value, title.value, applicable, pending.key, did);
    if (sequence !== generation) return;
    pending = null;
    form.value = null;
    file.value = null;
    busy.value = false;
    notice.value = result.reused
      ? `内容与配置一致，已复用历史版本 ${result.version.version_no}。`
      : `版本 ${result.version.version_no} 的原文已保存，处理状态见版本记录。`;
    if (selected.value !== result.document.id)
      await router.push({ query: { document: result.document.id } });
    else await load();
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
async function remove() {
  if (busy.value || !document.value) return;
  const sequence = generation;
  const target = document.value;
  busy.value = true;
  error.value = '';
  try {
    await api.deleteDocument(sid.value, target.id, target.revision);
    if (sequence !== generation) return;
    notice.value = '资料已删除，所有版本的原文均已停止对外提供。';
    busy.value = false;
    await router.push({ query: {} });
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
async function download(version: api.Version) {
  if (busy.value) return;
  const sequence = generation;
  busy.value = true;
  error.value = '';
  try {
    await api.download(sid.value, version);
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
async function moreVersions() {
  if (!document.value || !versionCursor.value || busy.value) return;
  const sequence = generation;
  busy.value = true;
  try {
    const result = await api.listVersions(
      sid.value,
      document.value.id,
      versionCursor.value,
      controller?.signal,
    );
    if (sequence !== generation) return;
    versions.value.push(...result.items);
    versionCursor.value = result.next_cursor ?? null;
  } catch (reason) {
    if (sequence === generation) error.value = errorMessage(reason);
  } finally {
    if (sequence === generation) busy.value = false;
  }
}
watch(
  [sid, selected],
  () => {
    items.value = [];
    document.value = null;
    versions.value = [];
    space.value = null;
    form.value = null;
    confirming.value = false;
    busy.value = false;
    pending = null;
    clearTimeout(pollTimer);
    jobs.value = {};
    jobErrors.value = {};
    retryKeys.clear();
    refreshError.value = '';
    void load(false, Boolean(selected.value));
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  active = false;
  clearTimeout(pollTimer);
  ++generation;
  controller?.abort();
});
const size = (bytes: number) => (bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KiB`);
</script>

<template>
  <header class="page-header">
    <div>
      <h1>
        资料<span
          v-if="space"
          class="page-context"
        >
          · {{ space.name }}</span
        >
      </h1>
      <p class="muted">保存团队规范与排障手册，让每个版本都有可核对的原文。</p>
    </div>
    <div class="issue-actions">
      <button
        class="button"
        :disabled="loading || busy"
        @click="load()"
      >
        刷新状态</button
      ><button
        v-if="writable"
        class="button primary"
        :disabled="loading || busy"
        :aria-expanded="form === 'new'"
        @click="openForm('new')"
      >
        上传资料
      </button>
    </div>
  </header>
  <nav
    class="issue-actions issue-page-nav"
    aria-label="当前空间"
  >
    <RouterLink
      :to="`/s/${sid}/issues`"
      class="text-button"
      >空间工单</RouterLink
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
    这个空间已归档，资料只能查看和下载。
  </p>
  <p
    v-if="notice"
    class="notice"
    role="status"
  >
    {{ notice }}
  </p>
  <p
    v-if="refreshError"
    class="notice"
    role="status"
  >
    {{ refreshError }}
  </p>
  <p
    v-if="error"
    class="error-message"
    role="alert"
  >
    {{ error }}
    <button
      class="text-button"
      :disabled="busy || loading"
      @click="load()"
    >
      重新加载资料
    </button>
  </p>
  <section
    v-if="form && writable"
    class="surface issue-section"
    aria-labelledby="upload-heading"
  >
    <h2 id="upload-heading">{{ form === 'new' ? '上传新资料' : '上传新版本' }}</h2>
    <form
      class="stack-form document-upload-form"
      @submit.prevent="upload"
    >
      <div>
        <label for="document-title">资料标题</label
        ><input
          id="document-title"
          v-model="title"
          required
          maxlength="200"
          :disabled="busy || form === 'version'"
        />
      </div>
      <div>
        <label for="document-file">原文文件</label
        ><input
          id="document-file"
          ref="fileInput"
          type="file"
          accept=".md,.markdown,.pdf"
          required
          :disabled="busy"
          aria-describedby="file-help"
          @change="chooseFile"
        />
        <p
          id="file-help"
          class="field-help"
        >
          UTF-8 Markdown 或文本 PDF，单文件不超过 20 MiB；PDF 最多 300 页。扫描件和加密 PDF
          暂不支持。
        </p>
      </div>
      <div>
        <label for="document-tags">适用业务版本</label
        ><input
          id="document-tags"
          v-model="tags"
          maxlength="3030"
          :disabled="busy"
          aria-describedby="tags-help"
        />
        <p
          id="tags-help"
          class="field-help"
        >
          例如 v2, v2.1；使用英文逗号分隔。填写 * 表示通用资料。
        </p>
      </div>
      <div class="issue-actions">
        <button
          class="button primary"
          :disabled="busy || !file"
        >
          {{ busy ? '正在保存…' : '保存原文' }}</button
        ><button
          type="button"
          class="button"
          :disabled="busy"
          @click="form = null"
        >
          取消上传
        </button>
      </div>
    </form>
  </section>
  <p
    v-if="loading"
    class="muted"
    role="status"
  >
    正在加载资料…
  </p>
  <div class="knowledge-layout">
    <section
      class="surface issue-section"
      aria-labelledby="document-list-heading"
      :aria-busy="loading"
    >
      <h2
        id="document-list-heading"
        ref="directoryHeading"
        tabindex="-1"
      >
        资料目录
      </h2>
      <p
        v-if="!loading && !items.length && !error"
        class="empty-state"
      >
        {{ writable ? '还没有资料，上传一份规范或排障手册开始积累。' : '这个空间暂时没有资料。' }}
      </p>
      <ul
        v-if="items.length"
        class="document-list"
      >
        <li
          v-for="item in items"
          :key="item.id"
          :class="{ 'document-selected': selected === item.id }"
        >
          <RouterLink
            :to="{ query: { document: item.id } }"
            class="issue-title-link"
            :aria-current="selected === item.id ? 'page' : undefined"
            >{{ item.title }}</RouterLink
          >
          <p class="row-meta">
            版本 {{ item.latest_version?.version_no ?? '—' }} ·
            {{
              item.latest_version ? api.statusLabels[item.latest_version.index_status] : '暂无版本'
            }}
          </p>
          <p
            v-if="item.latest_version"
            class="row-meta"
          >
            {{ item.latest_version.applicable_versions.join('、') }} ·
            {{ size(item.latest_version.size_bytes) }}
          </p>
        </li>
      </ul>
      <button
        v-if="cursor"
        class="button"
        :disabled="loading || busy"
        @click="load(true)"
      >
        加载更多资料
      </button>
    </section>
    <section
      v-if="document"
      class="surface issue-section knowledge-detail"
      aria-labelledby="document-heading"
    >
      <div class="document-heading">
        <div>
          <h2
            id="document-heading"
            ref="detailHeading"
            tabindex="-1"
          >
            {{ document.title }}
          </h2>
        </div>
        <button
          v-if="writable"
          class="button"
          :disabled="busy || loading"
          @click="openForm('version')"
        >
          上传新版本
        </button>
      </div>
      <button
        class="text-button document-directory-return"
        @click="focusHeading(directoryHeading)"
      >
        返回资料目录
      </button>
      <p
        v-if="!document.current_version_id"
        class="notice"
      >
        原文已保存，尚无可检索版本。
      </p>
      <p
        v-else
        class="notice"
      >
        当前检索使用已就绪版本；上传新版本不会覆盖现有检索内容。
      </p>
      <h3>版本记录</h3>
      <ol class="document-versions">
        <li
          v-for="version in versions"
          :key="version.id"
        >
          <div class="document-heading">
            <strong>版本 {{ version.version_no }}</strong
            ><span class="badge">{{ api.statusLabels[version.index_status] }}</span>
          </div>
          <p
            v-if="version.id === document.current_version_id"
            class="field-help"
          >
            当前检索版本
          </p>
          <p
            v-if="version.id === document.requested_version_id"
            class="field-help"
          >
            最近提交的版本
          </p>
          <p class="document-filename">{{ version.filename }}</p>
          <p class="row-meta">
            适用：{{ version.applicable_versions.join('、') }} · {{ size(version.size_bytes)
            }}<br />{{ new Date(version.created_at).toLocaleString() }}
          </p>
          <p
            v-if="version.error_code"
            class="error-message"
          >
            {{ api.indexError(version.error_code) }}
          </p>
          <div
            v-if="version.total_chunks > 0"
            class="index-progress"
          >
            <p class="row-meta">
              已生成 {{ version.indexed_chunks }} / {{ version.total_chunks }} 个片段
            </p>
            <progress
              :value="version.indexed_chunks"
              :max="version.total_chunks"
              :aria-label="`版本 ${version.version_no} 索引进度`"
            />
          </div>
          <button
            v-if="writable && version.index_status === 'failed'"
            class="button"
            :disabled="busy || loading"
            :aria-label="`重试版本 ${version.version_no} 索引`"
            @click="retry(version)"
          >
            重试处理
          </button>
          <details
            v-if="manager && version.job_id"
            class="document-integrity"
            @toggle="inspectJob(version, $event)"
          >
            <summary>处理详情</summary>
            <p
              v-if="jobErrors[version.id]"
              role="alert"
            >
              {{ jobErrors[version.id] }}
            </p>
            <template v-else-if="jobs[version.id]">
              <p>
                执行次数：{{ jobs[version.id]!.attempts }} · 已生成
                {{ jobs[version.id]!.completed_chunks }} /
                {{ jobs[version.id]!.total_chunks }} 个片段
              </p>
              <p v-if="jobs[version.id]!.last_error">
                {{ api.indexError(jobs[version.id]!.last_error!) }}
                <code>{{ jobs[version.id]!.last_error }}</code>
              </p>
            </template>
            <p v-else>正在读取处理详情…</p>
          </details>
          <p
            v-for="warning in version.warnings"
            :key="warning"
            class="field-help"
          >
            {{ warning }}
          </p>
          <button
            class="text-button"
            :disabled="busy || loading"
            :aria-label="`下载版本 ${version.version_no} 原文`"
            @click="download(version)"
          >
            下载原文
          </button>
          <details class="document-integrity">
            <summary>原文校验信息</summary>
            <p>SHA-256</p>
            <code>{{ version.sha256 }}</code>
          </details>
        </li>
      </ol>
      <button
        v-if="versionCursor"
        class="button"
        :disabled="busy || loading"
        @click="moreVersions"
      >
        加载更多版本
      </button>
      <div
        v-if="writable"
        class="document-delete"
      >
        <button
          v-if="!confirming"
          class="text-button danger-text"
          :disabled="busy || loading"
          @click="confirming = true"
        >
          删除资料
        </button>
        <div
          v-else
          role="group"
          aria-label="删除资料确认"
        >
          <p>删除“{{ document.title }}”后，所有版本将无法查看或下载。确认删除？</p>
          <div class="issue-actions">
            <button
              class="button danger"
              :disabled="busy"
              @click="remove"
            >
              确认删除资料</button
            ><button
              class="button"
              :disabled="busy"
              @click="confirming = false"
            >
              保留资料
            </button>
          </div>
        </div>
      </div>
    </section>
    <section
      v-else-if="items.length && !loading"
      class="surface issue-section"
    >
      <h2>查看原文与版本</h2>
      <p class="muted">从资料目录选择一份资料，查看版本记录或下载原文。</p>
    </section>
  </div>
</template>

<style scoped>
.index-progress progress {
  width: min(100%, 320px);
  height: 8px;
  accent-color: #405166;
}
</style>
