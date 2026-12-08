export interface TelegramBusinessConnection {
  readonly id: string; readonly enabled: boolean; readonly can_reply: boolean; readonly telegram_user_id: number;
}
export interface TelegramStatus {
  readonly timezone: string; readonly digest_time: string | null; readonly reply_delay_seconds: number;
  readonly deadline_reminders: boolean; readonly quiet_start: string | null; readonly quiet_end: string | null;
  readonly status_text: string | null; readonly status_until: string | null;
  readonly configured: boolean; readonly id: string | null; readonly version: number | null;
  readonly bot_username: string | null; readonly bot_name: string | null; readonly business_capable: boolean;
  readonly enabled: boolean; readonly auto_reply: boolean; readonly owner_telegram_id: number | null;
  readonly provider_id: string | null; readonly model: string | null; readonly instructions: string;
  readonly last_polled_at: string | null; readonly last_error_code: string | null;
  readonly connections: readonly TelegramBusinessConnection[];
  /** Whether a write-only Serper key is saved; the key itself never reaches the client. */
  readonly serper_configured?: boolean;
}
export interface TelegramSettingsPatch {
  readonly timezone?: string; readonly digest_time?: string | null; readonly reply_delay_seconds?: number;
  readonly deadline_reminders?: boolean; readonly quiet_start?: string | null; readonly quiet_end?: string | null;
  readonly version: number; readonly auto_reply?: boolean; readonly enabled?: boolean; readonly instructions?: string;
  readonly provider_id?: string | null; readonly model?: string | null;
  /** Write-only: a new key replaces the saved one, null clears it. */
  readonly serper_api_key?: string | null;
}
export interface TelegramBusinessMessage {
  readonly id: string; readonly version: number; readonly business_connection_id: string; readonly chat_id: number;
  readonly telegram_message_id: number; readonly sender_id: number | null; readonly chat_title: string;
  readonly text: string; readonly sent_at: string; readonly direction: string; readonly draft_text: string | null;
  readonly media?: { readonly kind: 'photo' | 'voice' | 'audio' | 'sticker'; readonly file_size: number | null; readonly emoji?: string | null; readonly animated?: boolean } | null;
  /** Emoji of the draft's sticker; null without one, "" when the sticker has no emoji. The file reference never reaches the client. */
  readonly draft_sticker_emoji?: string | null;
  readonly reply_message_id?: number | null;
  readonly reply_to_telegram_message_id?: number | null;
  readonly owner_note: string | null; readonly draft_status: string; readonly draft_error_code: string | null; readonly deleted_at: string | null;
}

/** Fresh server snapshot; send rechecks Telegram rights before its durable claim. */
export interface TelegramChatAvailability {
  readonly business_connection_id: string;
  readonly chat_id: number;
  readonly can_send: boolean;
  readonly send_disabled_code: string | null;
  readonly reply_window_expires_at: string | null;
}
export interface TelegramChatSendIn {
  readonly reply_to_message_id?: number | null;
  readonly business_connection_id: string;
  readonly chat_id: number;
  readonly text: string;
}
