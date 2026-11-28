import { computed, ref } from 'vue';
import { ApiError, errorMessage } from '../api/client';
import { decideApproval, editApproval, type Approval, type IssueDraft } from '../api/runs';

export function useApproval(refresh: () => void) {
  const busy = ref(false);
  const error = ref('');
  const conflict = ref(false);
  const savedApproval = ref<Approval>();
  let pending: { payload: string; key: string } | undefined;
  const blocked = computed(() => busy.value || conflict.value);
  async function act(approval: Approval, decision: 'approve' | 'reject', payload?: IssueDraft) {
    if (blocked.value) return;
    busy.value = true;
    error.value = '';
    try {
      if (payload) {
        savedApproval.value = await editApproval(approval, payload);
      } else {
        const signature = JSON.stringify([
          approval.id,
          approval.draft_revision,
          approval.payload_hash,
          decision,
        ]);
        if (pending?.payload !== signature)
          pending = { payload: signature, key: crypto.randomUUID() };
        const response = await decideApproval(approval, decision, pending.key);
        if (response.approval) savedApproval.value = response.approval;
        pending = undefined;
      }
      refresh();
      return true;
    } catch (reason) {
      error.value = errorMessage(reason);
      if (reason instanceof ApiError && reason.status === 409) {
        conflict.value = true;
        refresh();
      }
    } finally {
      busy.value = false;
    }
  }
  return { busy, blocked, error, conflict, savedApproval, act };
}
