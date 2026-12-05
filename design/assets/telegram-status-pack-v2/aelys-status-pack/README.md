# Aelys Telegram — operation emoji v2

User-requested revision of the artwork under Phase 3 / task 5 (Telegram).
Based on the actual personal dialogue pipeline, not generic mood names.
No production bot code changed and no account/token accessed.

## Operation mapping

| Asset | Label | Code operation |
|---|---|---|
| thinking | Думаю… | Awaiting model completion in `run_tool_turn`; not evidence of a separate reasoning stream |
| typing | Пишу ответ… | `_LiveDraft.__call__`, partial response text via `sendMessageDraft` |
| searching | Ищу в интернете… | `ai.tool.requested` for `web_search`; existing web search notice |
| reading | Читаю данные… | `list_tasks`, `read_note`, `search_notes`, `read_calendar` |
| working | Выполняю действие… | `create_task`, `create_note`, `update_task`, `complete_task`, `create_event`, `create_reminder` |
| memory | Обновляю память… | `remember`, `forget` on explicit owner request |
| voice | Распознаю голос… | `transcribe_audio`, voice/audio before model turn |
| file | Разбираю файл… | `download_media`, text decoding or photo/PDF model input |

Sources inspected: `backend/app/integrations/telegram_personal_dialogue.py`,
`telegram_transport.py`, `backend/app/ai/turn.py`, `personal_tools.py`,
`personal_memory_tools.py`, `api.py`.

The current bot shows native typing, streams draft text, and sends a web-search
notice. Other rows describe real operations, but are not currently displayed as
dedicated statuses. `ai.run.started` is emitted AFTER the first completion, so
it must not be treated as the beginning of model waiting. `ai.tool.requested`
means a requested attempt, not a successful write. Show completion only after
the corresponding result and commit. Tool failures may be recoverable within
the turn; terminal errors already have specific Russian explanations.

Removed from the pack: idle/ready, generic Needs attention, done, waiting.
No separate knowledge-search indicator: the registry contains search_knowledge,
but the inspected Telegram context does not grant knowledge.read.
Business secretary does not run this personal tool loop; do not reuse these
operation transitions there without separate integration.

## Use

Upload `adaptive/*.tgs` as one animated custom emoji set through @Stickers,
using `/adaptive` so icons follow text color. Upload `violet/*.tgs` as a separate
non-adaptive set if desired. Fallback emoji are in manifest.json.
After publication retrieve custom_emoji_id values using getStickerSet.
No IDs are invented; all manifest IDs remain null.

Files are 512×512 transparent TGS, 60 FPS, 3-second loops. JSON files are editable
Lottie sources. preview.gif shows actual rlottie renders and inline-size samples.
Run build.py in an isolated environment with Pillow and rlottie-python to rebuild.

The pack is prepared artwork, NOT deployed bot behavior. Upload, server acceptance,
custom emoji eligibility and actual bot integration remain unverified.
Current requirements: https://core.telegram.org/stickers and
https://core.telegram.org/bots/api#formatting-options (checked 2026-11-20).
