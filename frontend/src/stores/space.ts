import { defineStore } from 'pinia';
import { ref } from 'vue';
import { listSpaces, type Space } from '../api/spaces';

export const useSpaceStore = defineStore('space', () => {
  const items = ref<Space[]>([]);
  const nextCursor = ref<string | null>(null);
  async function load(more = false) {
    const result = await listSpaces(more ? (nextCursor.value ?? undefined) : undefined);
    items.value = more
      ? [...new Map([...items.value, ...result.items].map((item) => [item.id, item])).values()]
      : result.items;
    nextCursor.value = result.next_cursor ?? null;
  }
  function clear() {
    items.value = [];
    nextCursor.value = null;
  }
  return { items, nextCursor, load, clear };
});
