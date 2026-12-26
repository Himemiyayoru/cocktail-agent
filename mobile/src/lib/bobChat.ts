export type ChatAccess = { subscribed: boolean; freeChatsRemaining: number };
export type ChatDraft = { text: string; inventory: string[]; useCabinet: boolean };

export function needsSubscription(access: ChatAccess | null): boolean {
  return access !== null && !access.subscribed && access.freeChatsRemaining <= 0;
}

export function chatPayload(draft: ChatDraft) {
  return {
    user_message: draft.text.trim(),
    use_inventory: draft.useCabinet,
    inventory: draft.useCabinet ? draft.inventory : [],
  };
}

export function appendDictation(draft: string, transcript: string): string {
  return [draft.trimEnd(), transcript.trim()].filter(Boolean).join(' ');
}
