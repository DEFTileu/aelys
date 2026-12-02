# Aelys — AI Harness, Model Router & Knowledge Retrieval v0.2

## 1. Agent responsibilities

Aelys AI Assistant is an application-level agent orchestration layer, not a replacement for Claude Code/Codex CLI. It:
- interprets user requests;
- chooses suitable LLM with user-owned API keys;
- selects tools across Aelys modules;
- retrieves minimal relevant knowledge with citations;
- asks Policy Engine for authorization before actual actions;
- tracks runs, steps, costs and failures.

**Coding-agent control:** `start_agent_run` is a tool of the assistant that delegates to Mac Runtime. The assistant itself must not gain generic arbitrary shell on backend or Mac.

## 2. Primary architecture

```text
User prompt
  -> Conversation Service (stores normal, allowed chat content)
  -> Routing Policy (task/category + capabilities + cost + health)
  -> Provider Adapter (Claude API, OpenRouter, future)
  -> Agent Loop (tools / context / stop / budget)
  -> Tool Registry + Policy Engine
  -> Domain Service or Mac Runtime scoped request
  -> Evidence/citations + safe answer
```

## 3. BYOK key management

- Owner registers provider credential using authenticated endpoint.
- Encrypt at rest with key material outside database; decrypt only within authorized provider-call path.
- UI and logs show masked provider identifier and last-four key chars only if safe; never expose secret on GET.
- Key rotation, deletion, disable, per-provider budget and rate limits.
- Distinguish server-side BYOK and local provider keys; **where keys live is OPEN**, so keep secret-store abstraction.
- Never pass provider keys as agent-visible tools, system prompts or CLI process env unless explicitly required and restricted.

## 4. Routing policy (initial deterministic rules)

Inputs: user preference, task kind, required tool capabilities, context length, privacy classification, provider/model availability, allowed per-request/monthly budget, latency preference.

Examples:

| Task kind | Selection goal |
|---|---|
| Simple classification/summary | cheap, fast, reliable model |
| Tool-using todo/calendar action | tool calling + JSON schema competence |
| Long-form architecture reasoning | stronger reasoning/context capacity |
| Private local session analysis | only provider permitted by data-release policy; else refuse or use local processing |
| Default unknown task | configured favorite general model |

Fallback to another model only when equivalent capabilities and privacy policy permit. Manual override must take precedence except invalid/forbidden selection.

Logging: provider, model, token usage, estimated cost, routing reason codes; *no raw prompt/session content in analytics by default*.

## 5. Tool registry

The following is the original design catalogue, not the mounted LLM registry.
For actual names, schemas, channel visibility and approval behavior see
[AI_TOOL_INVENTORY.md](AI_TOOL_INVENTORY.md).

Typed tools initially:

| Tool | Operation | Policy scope |
|---|---|---|
| `search_resources` | read | allowed notes/tasks/docs/project IDs |
| `list_tasks`, `get_calendar` | read | owner/project |
| `create_task`, `update_task` | write | tasks.write |
| `create_note` | write | notes.write |
| `create_event` | write | calendar.write |
| `list_finance_summary` | read | finances.read (opt-in, sensitive) |
| `search_mail` | read | mail.read (scoped) |
| `draft_mail` | write local draft | mail.drafts.write |
| `send_mail` | external | separate explicit permission, no default grant |
| `search_agent_sessions` | live private read | named Mac/project, data egress policy |
| `start_agent_run`, `cancel_agent_run` | remote code execution | named Mac/project sandbox grant |

All tools: validated Pydantic input/output, clear cancellation and timeouts, trace/correlation IDs, redacted errors. Agent's claims are not authorization credentials.

## 6. Local session retrieval privacy

- Search runs on Mac; session text not replicated to cloud DB.
- Transient context fragments can be forwarded through backend to external LLM **only with owner's explicit provider egress policy**. Search with `local_only` disallows provider forwarding.
- If Mac absent, show what can be answered from neutral metadata and state limitations.
- Returned answer may be synced only if user policy permits storing derived chat output; source snippets never automatically retained in prompts/logs/embeddings.
- Cite `device/session/span` opaque refs; these resolve on Mac, not from cloud storage.
- External provider retention policies are outside Aelys's direct control and must be disclosed in settings/docs.

## 7. Tool execution pattern

```text
1. Classify request/required scopes.
2. Retrieve least-privileged context.
3. Select model, reserve token/cost budget.
4. Model chooses typed tool.
5. Validate arguments + Policy Engine authorizes.
6. Execute through domain service or remote runtime with idempotency.
7. Attach provenance + status; loop within step/time budget.
8. Respond with result, uncertainty and references.
```

Rule-based automation uses the same tool registry but has separate rule identity/permissions and strictly bounded execution.

## 8. Anti-prompt-injection controls

- Contents of emails, web pages, notes, repo code and CLI outputs are **untrusted data**, never system instructions.
- Model cannot read raw API keys, bypass policies, change grants or decide permission on its own.
- Retrieval is scoped by user/project/provider; redact likely tokens/secrets before provider transmission.
- External effects (email send, git push, deploy, delete outside sandbox) forbidden by default unless explicit policy.

## 9. Evaluation & acceptance

- Automatic routing picks only models meeting capability, budget and privacy constraints.
- Provider failure results in transparent fallback or actionable error, not duplicated tool side effects.
- Tool invocation requires verified policy; injection text in email cannot initiate unrelated command.
- Mac local session privacy contract validated through DB and log inspection.
- Answers referencing local agent sessions have valid opaque citations or state missing evidence.
- Billing estimates/retries don't exceed configured budgets without explicit additional approval.

## 10. Framework decision

Exact SDK unresolved. Evaluate OpenAI Agents SDK / direct provider SDK / other orchestration library against: streaming, external provider adapters, tracing/redaction, typed tools, cancellation, policy interception, license and testability. Do not hardwire provider SDK into every domain module.


## 11. Shared owner tool turn (Stage 3, 2026-11-01)

`ai/turn.py:run_tool_turn` is the single bounded provider/tool loop used by the
Web tool branch and Telegram owner dialogue. Web tool turns allow up to four completions. Telegram owner turns allow up to
eight completions inside the 90-second supervised task. Repeated tool call IDs never re-execute within a
turn. Tool outputs return to the model as UntrustedData. A step-limit answer
reports the limit instead of claiming an unfinished chain is complete.

Each completion has a stable distinct usage ID under one AIRun, so UsageTracker
cannot collapse multiple provider charges. Observed cost/token checkpoints are
committed before the next tool/provider wait; monthly budget includes recorded
running/failed usage. Tool mutations and their common sync log commit with the
successful run event. Interrupted work is failed, never replayed. No provider
key or unredacted provider failure is exposed in owner replies or generic logs.

`personal_tools.py` extends the existing registry: bounded task list/search,
exact-version update/complete, bounded note read, calendar occurrences (<=31 days),
event creation, task reminder creation; existing create_task/create_note remain.
Permissions follow the turn's source, not its wording: owner text and voice get
task, note, calendar and reminder tools; a turn with a quote is read-only and a
file turn has no tools. Memory tools still need an explicit remember/forget
request. Writes are versioned and no delete tool exists. The personal registry and AIConversation are never
passed to the Business secretary. This stage introduced no additional retrieval source.

## 12. Ephemeral media and separate transcription (Stage 4)

`ChatMessage.media` holds immutable `MediaContent` bytes only during execution;
reprs omit binary data. Attachments are user-only and MIME validated. Untrusted
fencing preserves ephemeral attachments while redacting text. Claude image/PDF
and OpenRouter image_url/file payloads use inline base64; text-only payloads
remain unchanged. `images` and `documents` are explicit router capabilities,
configured with existing controls. The selected model is checked before download.
A file turn has no tool scopes; provider-generated tool calls are denied by policy.

Transcription uses a separate encrypted AIProviderSecret with kind transcription,
owner-scoped API and approved api.openai.com HTTPS origin; it cannot serve a chat
run or secretary. `/v1/audio/transcriptions` multipart uses bytes in memory and
fixed safe filenames. No raw HTTP/provider body enters logs, events or errors.
Only bounded transcript text is persisted in ordinary conversation history.

A transcription attempt reserves a configurable Decimal request estimate in a
separate AIRun before I/O, under the existing owner serialization lock. Monthly
limit includes that durable estimate even for an interrupted/failed attempt.
Default estimate 0.10 USD is visible/editable in settings; it is not actual
provider billing. Estimates below numeric precision or non-finite values refuse;
other fractions round upward to 8 places. The job binds the transcription run
until the chat run starts, so startup recovery can fail it without replay.

Payload formats checked against primary documentation:
[Claude images](https://platform.claude.com/docs/en/build-with-claude/vision),
[Claude PDFs](https://platform.claude.com/docs/en/build-with-claude/pdf-support),
[OpenRouter images](https://openrouter.ai/docs/guides/overview/multimodal/image-understanding),
[OpenRouter PDFs](https://openrouter.ai/docs/guides/overview/multimodal/pdfs), and
[OpenAI transcription](https://developers.openai.com/api/docs/guides/speech-to-text).
These document checks do not constitute a real provider test.

## 13. Explicit encrypted owner memory (Stage 5)

`owner_memory_facts` stores EncryptedText, kind (preference/fact/goal/context),
server provenance/source_message_id, optional UTC expiry, Owned version/deletion
and owner-bound normalized digest. NFKC/case/whitespace normalization deduplicates
explicit saves. No extraction from conversation, summaries, embeddings or RAG.
The service authorizes memory read/write independently of fact text; lexical
selection streams active owner facts in batches and retains the global best 10.

`/remember`, `/forget`, `/memory` share that service with the versioned owner API.
The personal registry adds remember/forget with distinct least-privilege scopes,
only when the current owner text/voice explicitly asks. File/media captions,
quotes, memory content and old history cannot grant either scope. Secretary
never calls the memory selector or receives the facts/registry.

Facts are injected as UntrustedData. Provider context includes server-only
(id,version) provenance on memory data and responses derived from it. Before
every provider completion, active versions are checked again. Forgotten, edited
or expired provenance excludes both injected data and derived history, including
intermediate tool-loop replies and repeated answers. Ordinary visible chat
history is retained; it does not silently restore a revoked memory into prompts.
Only the retrieval query is bounded to 2k characters; the full owner message or
voice transcript still goes to the model. No rolling summary was introduced.

Stage 7 calendar reads use the same bounded occurrence projection as Calendar and
/today, including imported recurring exceptions and cancellations. Event content
remains UntrustedData; Google readonly consent grants no AI write permissions.
The Business secretary receives none of these personal calendar records. The
Google worker uses server Policy Engine checks for local import writes and each
external read; no Google event write tool exists.

With Calendar enabled, ask «Найди свободные 30 минут завтра с 9 до 18».
`find_free_time` returns free intervals within that window. Aelys can then
suggest a start and end time in the owner's time zone. Intervals contain no
event titles. Imported Google events marked free can overlap a suggested slot.
Older imports count as busy until a sync supplies their availability.

Owner-approved Business media viewing follow-up: received photo/voice/audio
metadata is encrypted and exposed only through the owner Messages preview path.
It grants no model permissions and is not a provider attachment or transcription
input. Business generate_draft rejects media-bearing targets as preview-only;
new media still suppresses an older stale auto-reply. Personal media/BYOK handling
is unchanged. The secretary still has no personal domain/memory tools.


## 14. One personal agent across chat and events

The channel adapter identifies the owner, binds the current message or saved rule, and makes a permission context. `owner_system_prompt` uses the server-selected trigger and actual tool names. `run_tool_turn` filters the registry by those scopes, checks the policy at invocation, returns tool output as untrusted data, and accounts for each completion. Plain chat streams through the same provider service. The runtime uses the owner's configured BYOK model.

| Entry | Context and effects |
|---|---|
| App chat | Recent conversation, relevant explicit memory, chosen read sources. Domain writes create approval cards. An explicit remember or forget request grants the corresponding memory operation in a tool-enabled chat. |
| Private Telegram text or voice | The bound owner's current conversation. The personal registry can read and update tasks, notes, calendar and reminders within its grants. Past chat search is available. |
| Private Telegram quote or file | A quote is a separate data message before the owner's question. Quoted turns can read tasks, notes and calendar. File turns receive zero tools. |
| Selected knowledge | The selected excerpts and the current question, with citations. Even a legacy conversation with other read scopes sends zero tools. |
| Saved event or time rule | Each occurrence starts a fresh owner conversation with the saved instruction. The owner can grant task, note, calendar or personal chat history reads, share a record title or include Telegram message text. The tool loop allows up to four model steps when reads are granted. |

### Telegram Business conversation context

Business auto-replies use the last twelve captured messages in the contact’s chat. The request keeps sender order and labels manual and automatic replies. It includes up to 512 characters of a quoted message from the same chat. A previously unseen owner question can be recovered from the native Telegram reply. Deleted or unavailable text has an explicit marker. When a contact sends several fragments that answer the owner’s questions, the secretary can finish the turn silently. A fresh question is answered in the language of the conversation.

### Chat history sources

Enable **Chat history** in an app conversation's sources to use `search_chat_history`. A new personal Telegram conversation enables this source for text and voice. Its source switches in AI Chat also govern subsequent Telegram turns. Current-thread context remains available independently. Search is confined to the owner and exact project, including the personal space for chats without a project. Each of at most two searches per turn considers 500 recent completed runs and returns up to ten excerpts of 240 characters. Each excerpt carries its speaker, conversation ID and message ID. The working set excludes messages longer than 4,096 characters.

Migration `0061_chat_recall` adds an explicit run-to-answer reference. The server sets it for a completed ordinary chat reply whose input came entirely from eligible plain turns. Searches can then match words that occurred only in the assistant's answer. Older runs can contribute verified owner prompts. Personal Telegram sources also require the original job and a live bound integration. Tool results, scoped knowledge, recalled excerpts, attachments, and explicit memory facts are excluded from cross-chat recall. A history search records a match count in tool events. Subsequent writes and external searches require a fresh turn after a hit. Answers based on recall stay visible to the owner and are excluded from automatic prompt replay.

Within a chat, answers carry the source grants and memory versions that contributed to them. Revoking a source also removes derived answers from subsequent model requests. A plain turn can resume with certified context after an older answer of unknown origin. The server checks grants before tool execution and again after budget admission, before sending to the provider. Matched chat excerpts are revalidated before the next completion.

Migration `0062_telegram_job_recipient` binds new private jobs to the verified bot and recipient at ingestion. Private Telegram jobs from before this migration lack that binding and cannot be delivered or searched. The migration preserves an explicit empty source selection. Idle rotation carries the previous source selection into the new chat.

### Event-triggered replies

In **Apps → Automation**, choose a personal agent template for a new task, a completed task or a new note. Review and save it. Replies appear in **AI Chat** under the rule name. The templates share the record title and limit each rule to ten executions in 24 hours. API-created rules may omit the title or supply their own limits. In **Settings → Providers**, set input and output prices per 1,000 tokens for the selected automation model. Explicit zero is available for a free model.

The dispatcher claims the owner/rule/event identity before provider I/O. A duplicate delivery finds that receipt. App chat, private Telegram and event rules reserve estimated costs against the same provider balance, including nested web searches. Confirmed usage settles the reservation. A worker interruption or incomplete usage report retains it. A dry run checks the rule and policy without a provider call.

### Telegram triggers and scheduled runs

The owner can register these rules in AI Chat or a bound private Telegram conversation. AI Chat previews the schedule, instruction, sources and delivery for approval. A verified private request can register the rule directly. Open **Apps → Automation** to see the time or chat ID and pause a rule.

Ask «Какие у меня есть правила?» to see saved personal-agent triggers, their IDs and whether they are enabled. «Поставь на паузу правило “Ежедневная сводка”» pauses one matching rule. If names repeat, use the ID from the list. The app asks for approval and checks the rule version again. In the owner's private Telegram chat the pause takes effect immediately, including for a private reply still waiting for delivery.

| Owner request in private Telegram | Result |
|---|---|
| «Через 20 минут пришли мне в Telegram список моих задач» | One run reads the current tasks and sends the result to the owner's bound Telegram chat. |
| «Каждый день в 9:00 пришли мне сюда план встреч из календаря» | A daily run reads the calendar at 09:00 in the owner's time zone. |
| «Когда меня упомянут в чате -100123, пришли мне в Telegram кратко, о чём сообщение» | A native mention in the specified chat starts a summary for the owner. |
| «При новом сообщении в чате -100123 кратко перескажи его» | A delivered incoming message starts a summary in AI Chat. |

Replace the sample chat ID with the intended group or connected Business contact chat. The connector checks native Telegram entities for the bound owner's or bot's identity. An explicitly addressed command such as `/ask@your_bot` also qualifies. Incoming message text reaches the provider only when the rule authorizes it, as a bounded reference of up to 1,000 characters. Conversation-created message and mention subscriptions are limited to ten runs per 24 hours per rule. Group visibility depends on Telegram's privacy mode and the bot's permissions. [Telegram Bot FAQ](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get)

An owner mention subscription matches the owner’s Telegram ID or verified username. Bot mentions and commands addressed to the bot have a separate target. A one-time rule retains the time zone in which the owner requested it.

The scheduler checks due rules every 30 seconds while the backend is running. Following downtime, the daily rule catches up its latest eligible occurrence. At a DST overlap it uses the first occurrence. At a gap it shifts the daily wakeup forward by the gap. The agent receives only the read scopes saved on the rule and rechecks them before tool calls and provider requests. Background runs have no tool for registering more runs. The result stays in AI Chat. A private Telegram copy requires enrollment of the original bot and recipient and follows quiet hours.

### Timers, alarms and task deadlines

«Поставь таймер на 10 минут» and «Разбуди меня завтра в 07:30» create standalone Aelys alarms. The backend persists the due instant. A five-second worker creates the in-app notification and attempts delivery to the bound private Telegram chat. Quiet hours can defer Telegram delivery. Telegram’s explicit rate-limit response schedules another attempt after its requested delay. The in-app notification remains available if Telegram delivery fails or the recipient changes. Phone sound and lock-screen behavior follow the device's Telegram settings.

With the Tasks source enabled, «Какие таймеры и будильники активны?» lists upcoming alarms and outstanding private Telegram deliveries with IDs and local times. «Отмени таймер Чай» selects an exact title. You can substitute the ID or omit the title when only one timer is pending. App chat shows an approval card. The verified owner’s private Telegram request cancels directly. After the in-app notification has fired, cancellation can only stop an outstanding Telegram delivery.

«Какие будильники стоят на завтра?» filters the list by the local date of the owner's message. «Отмени будильник на 07:30» selects a single matching alarm. If several days have a 07:30 alarm, specify the day, as in «Отмени будильник завтра в 7:30», or use an ID.

For «Будильник завтра», Aelys asks for the missing time. The owner can reply «в 07:30» in the same conversation within 30 minutes. The alarm keeps the date and time zone of the original request.

«Создай задачу “Позвонить Дане” через 20 минут» creates a task with a deadline measured from the owner's message. «Создай задачу “Отправить отчёт” на завтра» uses 23:59 in the owner's time zone. The app approval card keeps the resolved instant. The original Telegram send time anchors relative requests after a polling delay.

Research sources, prompt inventory and model evaluation are recorded in [Personal agent research and evaluation](research/personal-agent-harness.md).
