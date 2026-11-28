import { createRouter, createWebHistory } from 'vue-router';
import { useAuthStore } from '../stores/auth';
import LoginView from '../views/auth/LoginView.vue';
import SpaceListView from '../views/spaces/SpaceListView.vue';
import SpaceSettingsView from '../views/spaces/SpaceSettingsView.vue';
import IssueListView from '../views/issues/IssueListView.vue';
import IssueDetailView from '../views/issues/IssueDetailView.vue';
import KnowledgeView from '../views/knowledge/KnowledgeView.vue';
import SearchView from '../views/knowledge/SearchView.vue';
import WorkspaceView from '../views/workspace/WorkspaceView.vue';
import RunListView from '../views/runs/RunListView.vue';
import RunDetailView from '../views/runs/RunDetailView.vue';
import MemoryView from '../views/memory/MemoryView.vue';

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/spaces' },
    { path: '/login', name: 'login', component: LoginView },
    { path: '/spaces', name: 'spaces', component: SpaceListView },
    { path: '/s/:spaceId/settings', name: 'space-settings', component: SpaceSettingsView },
    { path: '/s/:spaceId/issues', name: 'issues', component: IssueListView },
    { path: '/s/:spaceId/issues/:issueId', name: 'issue-detail', component: IssueDetailView },
    { path: '/s/:spaceId/knowledge', name: 'knowledge', component: KnowledgeView },
    { path: '/s/:spaceId/search', name: 'search', component: SearchView },
    { path: '/s/:spaceId/workspace/:conversationId?', name: 'workspace', component: WorkspaceView },
    { path: '/s/:spaceId/runs', name: 'runs', component: RunListView },
    { path: '/s/:spaceId/runs/:runId', name: 'run-detail', component: RunDetailView },
    { path: '/s/:spaceId/memory', name: 'memory', component: MemoryView },
    { path: '/:pathMatch(.*)*', redirect: '/spaces' },
  ],
});

router.beforeEach(async (to) => {
  const auth = useAuthStore();
  if (to.name === 'login') return auth.user ? { name: 'spaces' } : true;
  try {
    await auth.load();
  } catch {
    return { name: 'login', query: { unavailable: '1', redirect: to.fullPath } };
  }
  if (!auth.user) return { name: 'login', query: { redirect: to.fullPath } };
});
