import { createApp } from 'vue';
import { createPinia } from 'pinia';
import App from './App.vue';
import './styles/tokens.css';
import { router } from './router';
import { setUnauthorizedHandler } from './api/client';
import { useAuthStore } from './stores/auth';
import { useSpaceStore } from './stores/space';

const application = createApp(App).use(createPinia());
application.use(router);
setUnauthorizedHandler(() => {
  useAuthStore().clear();
  useSpaceStore().clear();
  void router.replace({ name: 'login', query: { expired: '1' } });
});
application.mount('#app');
