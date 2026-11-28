<script setup lang="ts">
import { statusLabels, type Status } from '../api/issues';

defineProps<{ status: Status }>();
</script>

<template>
  <span
    class="badge issue-status-badge"
    :data-status="status"
  >
    {{ statusLabels[status] }}
  </span>
</template>

<style scoped>
.issue-status-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border-radius: 999px;
  vertical-align: middle;
  font-weight: 600;
  line-height: 1.5;
}
.issue-status-badge::before {
  content: '';
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: currentColor;
}
.issue-status-badge[data-status='open'] {
  color: #6b21a8;
  background: #faf5ff;
  border-color: #e9d5ff;
}
.issue-status-badge[data-status='in_progress'] {
  color: #0f766e;
  background: #f0fdfa;
  border-color: #99f6e4;
}
.issue-status-badge[data-status='resolved'] {
  color: #166534;
  background: #f0fdf4;
  border-color: #bbf7d0;
}
.issue-status-badge[data-status='closed'] {
  color: #5c4033;
  background: #f5efeb;
  border-color: #d8c9bf;
}
</style>
