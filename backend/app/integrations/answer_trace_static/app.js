/* The server authenticates initData and owns all access checks. This page is read-only. */
(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  let telegram;
  const dialog = byId('step-dialog');
  let returnFocus = null;
  let fetching = false;
  let runId;
  const pageCursors = [null];
  let nextCursor = null;
  let fromJournal = false;
  let answerText = '';
  const diagnostics = byId('diagnostics');
  const diagnosticsLog = byId('diagnostics-log');
  const diagnosticEntries = [];
  const startedAt = performance.now();
  const platforms = new Set(['ios', 'android', 'tdesktop', 'macos', 'web', 'weba', 'webk', 'unigram', 'unknown']);

  function recordDiagnostic(entry) {
    diagnosticEntries.push(`+${Math.round(performance.now() - startedAt)} мс · ${entry}`);
    if (diagnosticEntries.length > 20) diagnosticEntries.shift();
    diagnosticsLog.textContent = diagnosticEntries.join('\n');
  }

  function parseRunId(value) {
    return typeof value === 'string'
      ? /^run__([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i.exec(value)?.[1]
      : undefined;
  }

  function describeCandidate(value) {
    if (value == null) return 'отсутствует';
    if (typeof value !== 'string') return `тип ${typeof value}`;
    const id = parseRunId(value);
    return `строка; длина ${value.length}; ${id ? `UUID ${id}` : 'неверный формат'}`;
  }

  function snapshotLaunch(sdkStatus = '') {
    const { platform, version, initData, initDataUnsafe } = telegram || {};
    const safePlatform = platforms.has(platform) ? platform : 'unknown';
    const safeVersion = typeof version === 'string' && version.length <= 11
      && /^[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}$/.test(version) ? version : 'неизвестна';
    recordDiagnostic(telegram
      ? `SDK: да; платформа: ${safePlatform}; версия: ${safeVersion}`
      : `SDK: нет${sdkStatus ? `; ${sdkStatus}` : ''}`);
    const authLength = typeof initData === 'string' ? initData.length : 0;
    recordDiagnostic(`initData: ${authLength ? 'есть' : 'нет'}; длина ${authLength}`);
    const candidates = [
      ['Подписанный start_param', new URLSearchParams(authLength ? initData : '').get('start_param')],
      ['Непроверенный start_param', initDataUnsafe?.start_param],
      ['URL query', new URLSearchParams(window.location.search).get('tgWebAppStartParam')],
      ['URL hash', new URLSearchParams(window.location.hash.slice(1)).get('tgWebAppStartParam')],
      ['Параметр SDK', window.Telegram?.WebView?.initParams?.tgWebAppStartParam],
    ];
    for (const [label, value] of candidates) recordDiagnostic(`${label}: ${describeCandidate(value)}`);
    // Select by launch precedence before validating the UUID. Only the server verifies access.
    const selected = candidates.find(([, value]) => value);
    recordDiagnostic(`Источник: ${selected?.[0] ?? 'отсутствует'}`);
    return selected ? parseRunId(selected[1]) || 'invalid' : null;
  }

  function clearLaunchCopies() {
    // Run only after the official SDK has copied launch data into WebApp.initData.
    // Keep authentication in memory, but remove its SDK cache and URL copy.
    try {
      const key = '__telegram__initParams';
      const cached = window.sessionStorage.getItem(key);
      if (cached) {
        try {
          const params = JSON.parse(cached);
          delete params.tgWebAppData;
          window.sessionStorage.setItem(key, JSON.stringify(params));
        } catch {
          window.sessionStorage.removeItem(key);
        }
      }
    } catch {
      // Storage can be unavailable in restricted WebViews; auth remains in memory.
    }
    const launchUrl = new URL(window.location.href);
    const launchHash = new URLSearchParams(launchUrl.hash.slice(1));
    if (launchHash.has('tgWebAppData') || launchUrl.searchParams.has('tgWebAppData')) {
      launchHash.delete('tgWebAppData');
      launchUrl.searchParams.delete('tgWebAppData');
      launchUrl.hash = launchHash.toString();
      window.history.replaceState(window.history.state, '', launchUrl);
    }
  }

  const text = (value, limit = 2000) => typeof value === 'string' ? value.slice(0, limit) : '';
  const items = (value, limit) => Array.isArray(value) ? value.slice(0, limit) : [];
  const element = (tag, content, className) => {
    const node = document.createElement(tag);
    if (content !== undefined) node.textContent = content;
    if (className) node.className = className;
    return node;
  };

  function applyTheme() {
    // The page keeps its own black and purple look, whatever theme Telegram uses.
    document.documentElement.dataset.theme = 'dark';
    for (const call of ['setHeaderColor', 'setBackgroundColor', 'setBottomBarColor']) {
      try { telegram?.[call]?.('#09070f'); } catch { /* older clients lack these calls */ }
    }
  }

  function safeSources(value, limit = 10) {
    const result = [];
    const seen = new Set();
    for (const source of items(value, 1000)) {
      if (!source || typeof source.url !== 'string' || source.url.length > 2048) continue;
      try {
        const url = new URL(source.url);
        if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) continue;
        if (seen.has(url.href)) continue;
        seen.add(url.href);
        result.push({ url: url.href, domain: url.hostname.replace(/^www\./, ''), title: text(source.title, 300) });
        if (result.length === limit) break;
      } catch {
        // Malformed URLs never become links.
      }
    }
    return result;
  }

  function domainTile(domain) {
    const tile = element('span', domain.charAt(0).toLocaleUpperCase('ru'), 'domain-letter');
    tile.setAttribute('aria-hidden', 'true');
    // A stable hue per domain stands in for favicons, which would leak the viewer to third parties.
    let hash = 0;
    for (const char of domain) hash = (hash * 31 + char.charCodeAt(0)) % 360;
    tile.style.setProperty('--hue', String(hash));
    return tile;
  }

  function renderSources(target, sources, emptyMessage) {
    target.replaceChildren();
    if (!sources.length) {
      target.append(element('li', emptyMessage, 'empty secondary'));
      return;
    }
    for (const source of sources) {
      const row = element('li');
      const link = element('a', undefined, 'source-link');
      link.href = source.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.referrerPolicy = 'no-referrer';
      const letter = domainTile(source.domain);
      const copy = element('span', undefined, 'source-copy');
      copy.append(element('span', source.title || source.domain, 'source-title'),
        element('span', source.domain, 'source-domain secondary'));
      const arrow = element('span', '↗', 'source-arrow');
      arrow.setAttribute('aria-hidden', 'true');
      link.append(letter, copy, arrow);
      row.append(link);
      target.append(row);
    }
  }

  function statusLabel(status) {
    return ({ completed: 'Завершено', succeeded: 'Завершено', success: 'Завершено',
      failed: 'Ошибка', error: 'Ошибка', denied: 'Не разрешено', cancelled: 'Отменено',
      skipped: 'Пропущено', running: 'Выполняется', pending: 'В ожидании',
      requested: 'Запрошено', approved: 'Разрешено' })[status] || 'Статус не указан';
  }

  const DONE = new Set(['completed', 'succeeded', 'success']);

  // Closed enums from the server. Unknown values are dropped, never shown raw.
  const OUTCOMES = {
    reply: ['Выполнен', 'ok'], completed: ['Выполнен', 'ok'], blocked: ['Заблокирован локально', 'danger'],
    failed: ['Ошибка', 'danger'], handoff: ['Передан владельцу', 'warn'], no_reply: ['Без ответа', 'muted'],
    cancelled: ['Отменён', 'muted'], running: ['Выполняется', 'info'],
    unknown: ['Статус неизвестен', 'muted'],
  };
  const OUTCOME_NOTES = {
    handoff: ['Передан владельцу', 'Автоответчик не стал отвечать сам и передал переписку вам.'],
    no_reply: ['Без ответа', 'Модель решила, что это сообщение не требует ответа.'],
    cancelled: ['Отменён', 'Запуск остановлен до готового ответа. Уже выполненные действия сохранены.'],
    running: ['Выполняется', 'Запуск ещё не завершён. Откройте карточку позже.'],
  };
  const CATEGORIES = {
    api_key: 'API-ключ', token: 'Токен доступа', private_key: 'Приватный ключ', bearer_token: 'Bearer-токен',
    jwt: 'JWT-токен', credential: 'Пароль или секрет', url_credentials: 'Логин и пароль в ссылке',
    email: 'Адрес почты', phone: 'Номер телефона', id_document: 'Номер документа (ИИН, паспорт)',
    iban: 'Номер счёта IBAN', payment_card: 'Номер банковской карты',
    redacted_marker: 'Метка скрытого секрета [REDACTED]', known_secret: 'Ключ AI-провайдера',
  };
  const SOURCES = {
    incoming_message: 'Входящее сообщение', chat_history: 'История чата', quoted_message: 'Цитируемое сообщение',
    instructions: 'Инструкции автоответчика', owner_name: 'Имя владельца', active_status: 'Ваш статус',
    prompt: 'Ваш запрос', conversation_history: 'История диалога', tool_output: 'Результат инструмента',
    tool_arguments: 'Аргументы инструмента', tool_schema: 'Описание инструментов', system_context: 'Системный контекст',
  };
  const SETTINGS_SOURCES = new Set(['instructions', 'owner_name', 'active_status']);
  const HISTORY_SOURCES = new Set(['chat_history', 'conversation_history', 'quoted_message']);

  function sensitiveHint(sources) {
    if (sources.some((source) => SETTINGS_SOURCES.has(source))) {
      return 'Уберите эти данные из настроек Telegram-ассистента и дождитесь нового сообщения.';
    }
    if (sources.some((source) => HISTORY_SOURCES.has(source))) {
      return 'Данные остались в переписке. Удалите это сообщение или начните новый диалог, затем повторите запрос.';
    }
    return 'Уберите эти данные из запроса и повторите его. Найденные значения не сохраняются и здесь не показываются.';
  }

  function outcomeOf(data) {
    if (Object.hasOwn(OUTCOMES, data.outcome)) return data.outcome;
    return data.status === 'failed' ? 'failed' : data.status === 'completed' ? 'completed' : 'unknown';
  }

  function chips(target, values, labels) {
    target.replaceChildren(...items(values, 20).filter((value) => Object.hasOwn(labels, value))
      .map((value) => element('li', labels[value], 'chip')));
    return target.children.length;
  }

  function providerCalledText(value) {
    return value === true ? 'Отправлен провайдеру'
      : value === false ? 'Не отправлялся — остановлен локально' : 'Не указано';
  }

  function renderRun(data) {
    const outcome = outcomeOf(data);
    const [label, tone] = OUTCOMES[outcome];
    const status = byId('run-status');
    status.textContent = label;
    status.className = `pill pill-${tone}`;
    byId('run-channel').textContent = text(data.channel, 80) || 'AI';
    const chat = text(data.chat_title, 200);
    byId('run-chat').textContent = chat ? `Чат: ${chat}` : '';
    byId('run-chat').hidden = !chat;
    byId('run-provider').textContent = text(data.provider, 160) || 'Не указан';
    byId('run-provider-called').textContent = providerCalledText(data.provider_called);

    const error = data.error && typeof data.error === 'object' ? data.error : null;
    byId('error-card').hidden = !error;
    if (error) {
      byId('error-code').textContent = text(error.code, 80) || 'AI_ERROR';
      byId('error-notice').textContent = text(error.message, 500);
      const found = chips(byId('sensitive-categories'), error.sensitive_categories, CATEGORIES);
      const where = chips(byId('sensitive-sources'), error.sensitive_sources, SOURCES);
      byId('sensitive-hint').textContent = sensitiveHint(items(error.sensitive_sources, 20));
      byId('sensitive').hidden = !found && !where;
    }

    const note = OUTCOME_NOTES[outcome];
    const showOutcome = Boolean(note) && !text(data.answer);
    byId('outcome-card').hidden = !showOutcome;
    if (showOutcome) {
      byId('outcome-title').textContent = note[0];
      byId('outcome-text').textContent = note[1];
      const ownerNote = outcome === 'handoff' ? text(data.outcome_note, 2000) : '';
      byId('outcome-note').textContent = ownerNote;
      byId('outcome-note').hidden = !ownerNote;
    }
  }

  function stepLabel(step) {
    return text(step.label, 300) || ({ web_search: 'Поиск в интернете',
      read_chat_history: 'Чтение истории чата', read_group_history: 'Чтение истории группы',
      inspect_group_photo: 'Просмотр фото группы', send_group_photo: 'Фото для ответа',
      find_web_photo: 'Поиск фото в интернете', send_web_photo: 'Фото из интернета' })[step.kind] || 'Шаг ответа';
  }

  function closeDetails() {
    if (dialog.open) dialog.close();
  }

  function showDetails(step, button) {
    returnFocus = button;
    byId('detail-title').textContent = stepLabel(step);
    byId('detail-status').textContent = statusLabel(step.status);
    const query = text(step.query);
    byId('query-section').hidden = !query;
    byId('detail-query').textContent = query;
    renderSources(byId('detail-sources'), safeSources(step.sources), 'Источники для этого шага не сохранены.');
    dialog.showModal();
    byId('detail-title').focus();
    telegram?.BackButton?.show();
  }

  function plural(count, one, few, many) {
    const tens = count % 100;
    const units = count % 10;
    if (tens > 10 && tens < 20) return many;
    return units === 1 ? one : units > 1 && units < 5 ? few : many;
  }

  // Minimal Markdown for the saved reply: paragraphs, lists, headings, bold, code.
  // Every piece is inserted as text, so the reply can never inject markup.
  function renderInline(node, value) {
    for (const part of value.split(/(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)\s]+\))/)) {
      if (!part) continue;
      if (/^\*\*[^*]+\*\*$/.test(part)) node.append(element('b', part.slice(2, -2)));
      else if (/^`[^`]+`$/.test(part)) node.append(element('code', part.slice(1, -1)));
      else if (/^\[[^\]]+\]\(/.test(part)) node.append(part.slice(1, part.indexOf('](')));
      else node.append(part);
    }
  }

  function renderAnswer(target, value) {
    target.replaceChildren();
    let list = null;
    for (const line of value.split('\n')) {
      if (!line.trim()) { list = null; continue; }
      const item = /^\s*([-*•]|\d+[.)])\s+(.*)$/.exec(line);
      if (item) {
        const tag = /\d/.test(item[1]) ? 'ol' : 'ul';
        if (list?.tagName.toLowerCase() !== tag) { list = element(tag); target.append(list); }
        const row = element('li');
        renderInline(row, item[2]);
        list.append(row);
        continue;
      }
      list = null;
      const heading = /^#{1,6}\s+(.*)$/.exec(line);
      const block = element(heading ? 'h3' : 'p');
      renderInline(block, heading ? heading[1] : line);
      target.append(block);
    }
  }

  function renderHeader(data) {
    const name = text(telegram?.initDataUnsafe?.user?.first_name, 64).trim() || 'Вы';
    byId('asker-avatar').textContent = name.charAt(0).toLocaleUpperCase('ru');
    byId('asker-name').textContent = name;
    const asked = typeof data.asked_at === 'string' ? new Date(data.asked_at) : null;
    const valid = asked && !Number.isNaN(asked.getTime());
    byId('asked-at').textContent = valid
      ? `· ${asked.toLocaleString('ru', asked.toDateString() === new Date().toDateString()
        ? { hour: '2-digit', minute: '2-digit' } : { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}`
      : '';
    if (valid) byId('asked-at').dateTime = asked.toISOString();
    const question = text(data.question, 4000);
    const quote = text(data.quote, 4000);
    byId('question').textContent = question;
    byId('quote').textContent = quote;
    byId('quote').hidden = !quote;
    byId('question-bubble').hidden = !question && !quote;
  }

  function renderTrace(data) {
    renderRun(data);
    renderHeader(data);
    byId('duration').textContent = typeof data.duration_ms === 'number' && Number.isFinite(data.duration_ms) && data.duration_ms >= 0
      ? `${new Intl.NumberFormat('ru', { maximumFractionDigits: 1 }).format(data.duration_ms / 1000)} с`
      : 'Время не указано';
    byId('model').textContent = text(data.model, 160) || 'Модель не указана';
    byId('usage').textContent = data.usage && typeof data.usage === 'object' ? usageText(data.usage) : 'Не указано';
    const steps = byId('steps');
    steps.replaceChildren();
    for (const step of items(data.steps, 100)) {
      if (!step || typeof step !== 'object') continue;
      const row = element('li');
      const button = element('button', undefined, 'step-button');
      button.type = 'button';
      button.setAttribute('aria-haspopup', 'dialog');
      button.setAttribute('aria-controls', 'step-dialog');
      const icon = element('span', ({ web_search: '⌕', read_chat_history: '☰', read_group_history: '☰',
        inspect_group_photo: '▣', send_group_photo: '▣', find_web_photo: '⌕', send_web_photo: '▣' })[step.kind] || '•', 'step-icon');
      icon.setAttribute('aria-hidden', 'true');
      const copy = element('span', undefined, 'step-copy');
      copy.append(element('span', stepLabel(step), 'step-label'));
      const query = text(step.query, 300);
      if (query) copy.append(element('span', `«${query}»`, 'step-query'));
      if (!DONE.has(step.status)) copy.append(element('span', statusLabel(step.status), 'step-status secondary'));
      button.append(icon, copy);
      const stepSources = safeSources(step.sources);
      if (stepSources.length) {
        const stack = element('span', undefined, 'source-stack');
        stack.append(...stepSources.slice(0, 3).map((source) => domainTile(source.domain)),
          element('span', String(stepSources.length), 'source-stack-count'));
        button.append(stack);
      }
      button.addEventListener('click', () => showDetails(step, button));
      row.append(button);
      steps.append(row);
    }
    if (!steps.children.length) steps.append(element('li', 'Шаги этого ответа не сохранены.', 'empty secondary'));
    const count = data.history_message_count;
    byId('history-count').textContent = Number.isSafeInteger(count) && count >= 0
      ? `Сообщений в контексте: ${count}`
      : 'Число сообщений истории не сохранено для этого ответа.';
    const memory = byId('memory-facts');
    memory.replaceChildren();
    for (const fact of items(data.memory_facts, 200)) {
      if (!fact || !text(fact.text)) continue;
      const row = element('li', text(fact.text));
      if (Number.isSafeInteger(fact.version) && fact.version > 0) row.title = `Версия ${fact.version}`;
      memory.append(row);
    }
    if (!memory.children.length) memory.append(element('li', 'Актуальные факты памяти не использовались.', 'empty secondary'));
    const sources = safeSources(data.sources, 1000);
    byId('source-count').textContent = `Источники ${sources.length}`;
    byId('sources-stack').replaceChildren(...sources.slice(0, 3).map((source) => domainTile(source.domain)));
    renderSources(byId('sources'), sources, 'Источники для этого ответа не сохранены.');
    const stepCount = steps.querySelectorAll('.step-button').length;
    byId('summary-title').textContent = sources.length
      ? `Проверил ${sources.length} ${plural(sources.length, 'источник', 'источника', 'источников')}`
      : stepCount ? `${stepCount} ${plural(stepCount, 'шаг', 'шага', 'шагов')}`
        : text(data.answer) ? 'Ответил без поиска' : 'Шаги запуска';
    answerText = text(data.answer, 20000);
    renderAnswer(byId('answer'), answerText);
    byId('answer').hidden = !answerText;
    byId('copy-answer').hidden = !answerText;
    byId('trace').hidden = false;
  }

  function showError(title, message, retry = false) {
    byId('trace').hidden = true;
    byId('error-title').textContent = title;
    byId('error-message').textContent = message;
    byId('retry').hidden = !retry;
    byId('error').hidden = false;
    diagnostics.open = true;
  }

  function showLoadError() {
    showError('Не удалось загрузить шаги', 'Проверьте подключение к интернету и повторите попытку.', true);
  }

  function usageText(run) {
    const amountLabel = run.budget_kind === 'reserved_estimate' ? 'Резерв по оценке, USD' : 'Учтено в бюджете, USD (включая резерв)';
    const count = (value) => Number.isSafeInteger(value) && value >= 0 ? String(value) : '—';
    const amount = typeof run.budget_amount === 'string' && /^\d{1,20}(?:\.\d{1,12})?$/.test(run.budget_amount) ? run.budget_amount : '—';
    if (count(run.input_tokens) === '—' && count(run.output_tokens) === '—' && amount === '—') return 'Расход не записан';
    return `Токены по записи: вход ${count(run.input_tokens)}, выход ${count(run.output_tokens)} · ${amountLabel}: ${amount}`;
  }

  function journalOutcome(run) {
    if (run.error_code === 'SENSITIVE_DATA_BLOCKED') return 'blocked';
    if (run.error_code) return 'failed';
    return ({ completed: 'completed', failed: 'failed', cancelled: 'cancelled', running: 'running' })[run.status] || 'unknown';
  }

  function renderSessions(page) {
    const list = byId('sessions-list');
    list.replaceChildren();
    for (const run of items(page.items, 50)) {
      const id = run && parseRunId(`run__${run.run_id}`);
      if (!id) continue;
      const item = element('li');
      const open = element('button', undefined, 'journal-entry');
      open.type = 'button';
      const [label, tone] = OUTCOMES[journalOutcome(run)];
      const head = element('span', undefined, 'run-head');
      head.append(element('span', text(run.channel, 80) || 'AI', 'run-channel'), element('span', label, `pill pill-${tone}`));
      const errorCode = text(run.error_code, 80);
      if (errorCode) head.append(element('code', errorCode, 'pill pill-danger'));
      const created = new Date(run.created_at);
      open.append(head,
        element('span', `${text(run.provider, 160) || '—'} / ${text(run.model, 160) || '—'}`, 'journal-model'),
        element('span', Number.isNaN(created.getTime()) ? 'Время не указано' : created.toLocaleString('ru'), 'journal-meta secondary'),
        element('span', usageText(run), 'journal-meta secondary'));
      open.addEventListener('click', () => {
        runId = id;
        fromJournal = true;
        load();
      });
      item.append(open);
      list.append(item);
    }
    if (!list.children.length) list.append(element('li', 'Сохранённых сеансов пока нет.'));
    nextCursor = page.next_cursor;
    byId('previous-page').hidden = pageCursors.length === 1;
    byId('next-page').hidden = !nextCursor;
    byId('sessions').hidden = false;
  }

  byId('back-sessions').addEventListener('click', () => {
    if (fetching) return;
    runId = null;
    fromJournal = false;
    load();
  });
  byId('next-page').addEventListener('click', () => { pageCursors.push(nextCursor); load(); });
  byId('previous-page').addEventListener('click', () => { pageCursors.pop(); load(); });

  async function load() {
    if (fetching) return;
    fetching = true;
    byId('sessions').hidden = true;
    byId('trace').hidden = true;
    byId('back-sessions').hidden = !runId || runId === 'invalid';
    byId('page-title').textContent = runId ? 'Как я ответил' : 'Журнал запусков ИИ';
    byId('error').hidden = true;
    byId('loading').hidden = false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    let readingResponse = false;
    try {
      const initData = telegram?.initData;
      if (typeof initData !== 'string' || !initData) {
        showError('Откройте из Telegram', 'Откройте ссылку под ответом бота в Telegram.');
        return;
      }
      if (runId === 'invalid') {
        showError('Нет ссылки на ответ', 'Откройте ссылку под конкретным ответом бота в Telegram.');
        return;
      }
      recordDiagnostic('Запрос отправлен');
      const cursor = pageCursors.at(-1);
      const route = runId || ('sessions' + (cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''));
      const response = await fetch(`/api/v1/telegram/answer-trace/${route}`, {
        method: 'GET', headers: { Authorization: `tma ${initData}`, Accept: 'application/json' },
        cache: 'no-store', credentials: 'omit', redirect: 'error', referrerPolicy: 'no-referrer', signal: controller.signal,
      });
      recordDiagnostic(`HTTP ${response.status}`);
      if (response.status === 401 || response.status === 403) {
        showError('Вход через Telegram истёк или недоступен', 'Закройте окно и откройте ссылку заново в Telegram из чата владельца с ботом.');
        return;
      }
      if (response.status === 404) {
        if (!runId && cursor) {
          pageCursors.splice(1);
          showError('Страница журнала изменилась', 'Обновите журнал, чтобы увидеть последние сеансы.', true);
          return;
        }
        if (fromJournal) {
          showError('Карточка недоступна', 'Источник этого запуска удалён, изменён или больше не привязан к боту.');
          return;
        }
        showError('Ответ не найден', 'Проверьте, что открыли ссылку из своего чата с ботом.');
        return;
      }
      if (!response.ok) {
        showLoadError();
        return;
      }
      readingResponse = true;
      const data = await response.json();
      if (!runId) {
        renderSessions(data);
        return;
      }
      if (!data || typeof data !== 'object' || typeof data.run_id !== 'string' || data.run_id.toLowerCase() !== runId.toLowerCase()
        || !Array.isArray(data.steps) || !Array.isArray(data.sources) || !Array.isArray(data.memory_facts)) {
        throw new Error('Invalid trace');
      }
      renderTrace(data);
      recordDiagnostic(`Загружено: шагов ${data.steps.length}, источников ${data.sources.length}`);
    } catch {
      recordDiagnostic(controller.signal.aborted ? 'Время ожидания запроса истекло'
        : readingResponse ? 'Некорректный ответ' : 'Ошибка сети');
      showLoadError();
    } finally {
      clearTimeout(timeout);
      fetching = false;
      byId('loading').hidden = true;
    }
  }

  byId('retry').addEventListener('click', () => telegram ? load() : window.location.reload());
  byId('close-detail').addEventListener('click', closeDetails);
  const summary = byId('summary-toggle');
  summary.addEventListener('click', () => {
    const open = summary.getAttribute('aria-expanded') !== 'true';
    summary.setAttribute('aria-expanded', String(open));
    byId('trace-panel').hidden = !open;
  });
  const sourcesToggle = byId('sources-toggle');
  const popover = byId('sources-popover');
  const setSources = (open) => {
    popover.hidden = !open;
    sourcesToggle.setAttribute('aria-expanded', String(open));
  };
  sourcesToggle.addEventListener('click', () => setSources(popover.hidden));
  document.addEventListener('click', (event) => {
    if (!popover.hidden && !event.target.closest?.('.sources-anchor')) setSources(false);
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !popover.hidden) { setSources(false); sourcesToggle.focus(); }
  });
  const copy = byId('copy-answer');
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(answerText);
      copy.textContent = '✓';
      setTimeout(() => { copy.textContent = '⧉'; }, 1500);
    } catch {
      // Clipboard can be blocked inside a WebView; the text stays selectable.
    }
  });
  dialog.addEventListener('click', (event) => {
    if (event.target !== dialog) return;
    const bounds = dialog.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right
      || event.clientY < bounds.top || event.clientY > bounds.bottom) closeDetails();
  });
  dialog.addEventListener('close', () => {
    telegram?.BackButton?.hide();
    returnFocus?.focus();
  });
  function start() {
    if (telegram) return;
    telegram = window.Telegram?.WebApp;
    runId = snapshotLaunch();
    if (!telegram) {
      showError('Откройте из Telegram', 'Откройте ссылку под ответом бота в Telegram.');
      byId('loading').hidden = true;
      return;
    }
    clearLaunchCopies();
    telegram.BackButton?.onClick(closeDetails);
    telegram.BackButton?.hide();
    telegram.onEvent?.('themeChanged', applyTheme);
    applyTheme();
    telegram.ready();
    telegram.expand();
    byId('loading').textContent = runId ? 'Загружаю шаги ответа…' : 'Загружаю журнал…';
    load();
  }
  applyTheme();
  recordDiagnostic('Сборка trace-v2');
  const sdk = byId('telegram-sdk');
  byId('loading').textContent = 'Подключаю Telegram…';
  if (window.Telegram?.WebApp) {
    start();
  } else {
    const unavailable = (status) => {
      snapshotLaunch(status);
      byId('loading').hidden = true;
      showError('Не удалось подключить Telegram', 'Проверьте подключение и откройте ссылку заново в Telegram.', true);
    };
    const timeout = setTimeout(() => unavailable('время ожидания истекло'), 15000);
    sdk.addEventListener('load', () => {
      clearTimeout(timeout);
      start();
    }, { once: true });
    sdk.addEventListener('error', () => {
      clearTimeout(timeout);
      unavailable('ошибка загрузки');
    }, { once: true });
  }
})();
