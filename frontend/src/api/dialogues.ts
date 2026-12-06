import { request } from './client'

interface DialogueSummary {
  session_id: string
  task: Record<string, unknown> & { id: string; delivery_mode: string }
}

export function readDialogueSummary(taskId: string, signal?: AbortSignal) {
  return request<DialogueSummary>('/agent-dialogues/' + encodeURIComponent(taskId) + '?summary=true',
    'GET', undefined, signal)
}

export function taskForMode(taskId: string | undefined, mode: unknown) {
  return mode === 'message' ? undefined : taskId
}

export async function resolveDialogueEntry(taskId: string, reference: Record<string, unknown>) {
  const mode = reference.delivery_mode || reference.mode
  if (typeof reference.session_id === 'string' && reference.session_id &&
      (mode === 'message' || mode === 'negotiation')) {
    return { session: reference.session_id, task: taskForMode(taskId, mode) }
  }
  const summary = await readDialogueSummary(taskId)
  return { session: summary.session_id, task: taskForMode(summary.task.id, summary.task.delivery_mode) }
}
