import { defineStore } from 'pinia';
import { ref } from 'vue';
import * as api from '../api/auth';
import { ApiError, setCsrfToken } from '../api/client';

export const useAuthStore = defineStore('auth', () => {
  const user = ref<api.User | null>(null);
  const loaded = ref(false);
  function clear() {
    user.value = null;
    loaded.value = true;
    setCsrfToken(null);
  }
  async function load() {
    if (loaded.value) return;
    try {
      const result = await api.me();
      user.value = result.user;
      setCsrfToken(result.csrf_token);
      loaded.value = true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) clear();
      else throw error;
    }
  }
  async function signIn(username: string, password: string) {
    const result = await api.login(username, password);
    user.value = result.user;
    loaded.value = true;
    setCsrfToken(result.csrf_token);
  }
  async function signOut() {
    await api.logout();
    clear();
  }
  return { user, loaded, load, clear, signIn, signOut };
});
