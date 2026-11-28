<script setup lang="ts">
import { priorityLabels, type Priority } from '../api/issues';

defineProps<{ priority: Priority }>();
</script>

<template>
  <span
    class="badge priority-badge"
    :data-priority="priority"
  >
    优先级：{{ priorityLabels[priority] }}
  </span>
</template>

<style scoped>
.priority-badge {
  display: inline-flex;
  vertical-align: middle;
  font-weight: 600;
  line-height: 1.5;
}
.priority-badge[data-priority='low'] {
  color: #475569;
  background: #f1f5f9;
  border-color: #cbd5e1;
}
.priority-badge[data-priority='medium'] {
  color: #1e40af;
  background: #eff6ff;
  border-color: #bfdbfe;
}
.priority-badge[data-priority='high'] {
  color: #9a3412;
  background: #fff7ed;
  border-color: #fed7aa;
}
.priority-badge[data-priority='critical'] {
  color: #991b1b;
  background: #fef2f2;
  border-color: #fecaca;
}
</style>
