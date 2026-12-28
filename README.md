# Очередь разбора D:\ai-queue

Репозиторий: https://github.com/elips0675-web/Aiqueue (ветка `master`).

Локальная очередь: `feed.ps1` берёт входящие `.txt` из `inbox\`, запускает
OpenCode в режиме только чтения и раскладывает результат по папкам.

## Структура

- `agent-prompt.txt` — системный промт разбора: компактный английский с
  обязательным ответом на русском (`Always write the response content in
  Russian.`), маркерами `===VERDICT===`/`===GOOGLE_PROMPT===`/`===END===` и
  точными фразами «поиск по базе не вызывался», «не проверено», «теория»
  (UTF-8 без BOM; P4.035).
- `feed.ps1` — раздатчик очереди (UTF-8 с BOM, Windows PowerShell 5.1):
  межпроцессная блокировка `feed.lock` — эксклюзивно открытый файл
  (`FileMode.OpenOrCreate`, `FileShare.None`); занято дольше `-LockWaitSeconds`
  (по умолчанию 30 с) → exit 75, а пустой `feed.lock` остаётся на диске после
  завершения и сам по себе не значит, что прогон идёт; запись `state.tsv` через `state.tsv.<PID>.tmp`
  и атомарную замену `[System.IO.File]::Replace` (резервный `.bak` удаляется;
  при первом создании — `Move-Item`), с повтором до 10 попыток по 150 мс при
  sharing violation (читатель `ui.py` может держать файл открытым); строка
  состояния фиксируется до переноса файла в `done\`/`failed\`, `Resolve-Opencode`
  берёт только `CommandType Application` (функция/алиас `opencode` не подменяет
  CLI), вход всегда передаётся
  через `--file` (без inline-ветки: нет лимита командной строки и риска
  cmd-метасимволов при `.cmd`-шиме opencode),
  `-OnlyFile <имя>` обрабатывает только указанный файл `inbox\`, при повторе
  файла с тем же SHA-256 обновляет `file`/`updated_at`, а для уже успешного
  дубля добавляет строку-ссылку на существующие вердикт, промт и лог без
  повторного вызова OpenCode. Пустые (0 байт) и меняющиеся за 150 мс файлы
  пропускаются (`Test-StableFile`) и в `-SyncOnly`, и в полном прогоне — без
  строки в `state.tsv` и без вызова LLM. Сбой одного файла (залочка, отказ
  ФС) ловится per-file `try/catch`: лог `Сбой обработки файла`, статус
  `ошибка(1)`, попытка переноса в `failed\`, остальные файлы обрабатываются.
  Маркеры `===VERDICT===`/`===GOOGLE_PROMPT===`/`===END===` разбираются
  только в начале строки (`(?ms)`), `Remove-FenceLines` снимает лишь внешнюю
  обёртку ```...```, только если она одна на весь ответ: отдельные блоки
  (например, ```text ... ``` и следом ```json ... ```) сохраняются, внутренние
  блоки кода тоже. Логи `logs\` ротируются
  по `-LogMaxFiles` (по умолчанию 200, 0 отключает): после записи нового лога
  самые старые `*.log` сверх лимита удаляются.
- `test-feed.ps1` — автотест очереди с подменным `opencode.cmd` (UTF-8 с BOM):
  синтаксис, `-SyncOnly`, маркеры и markdown-обёртка, `-` вместо промта,
  `input_mode: file` (вход всегда через `--file`), дубликат по SHA-256
  (строка-ссылка), `-OnlyFile` и дубль в другом раунде без обработки чужих
  файлов, повтор после ошибки, занятый `feed.lock` (exit 75), retry
  `Write-State` при открытом читателем `state.tsv`, ротация `state.tsv` →
  `state-archive.tsv` при `-StateMaxRows` и дедупликация по вытесненным
  строкам (`$archiveRows`: второй дубль уходит в `done\` без вызова LLM),
  пустой файл (пропуск без строки и LLM), залоченный файл (`ошибка(1)` + лог
  `Сбой обработки файла`, прогон не обрывается), внутренний блок ```python и
  цитата трёх маркеров одной строкой (разбор только по началу строки),
  `НЕТ_МАРКЕРОВ`, `ошибка(2)` без `agent-prompt.txt`, `ошибка(127)` без CLI
  (функция `opencode` не подменяет CLI), коллизия имён `_2` (вердикт, промт,
  `done\`), файл с UTF-8 BOM, `-OnlyFile` несуществующего имени, ротация
  `logs\` по `-LogMaxFiles`; работает во временном каталоге и не вызывает LLM.
- `test-ui.py` — HTTP-проверки `ui.py` без LLM (stdlib): временный
  `AI_QUEUE_ROOT`, подменный `opencode.cmd`, реальный `feed.ps1`; экраны,
  коды 200/202/400/403/404/409/411/413/415/500, чужой `Origin` и чужой `Host`,
  фоновые задачи и `/api/job`, раунды, анализы по раундам, карантин,
  зарезервированные имена Windows, подбор лога по суффиксу, убийство дерева
  процессов при таймауте `run_feed`, облегчённый и постраничный
  `/api/archive` с `/api/archive/detail`, `node --check` JS обоих экранов,
  непарная `"` в начале `verdict_short` не склеивает строки `state.tsv`
  (`QUOTE_NONE` в `read_state`), ротация логов диалога по
  `DIALOG_LOG_MAX_FILES`, отсутствие `*.tmp`. Сценарии волны 3: заголовки
  безопасности всех ответов (`Content-Security-Policy` без сторонних
  источников, `X-Content-Type-Options: nosniff`), `Sec-Fetch-Site`
  `cross-site`/`same-site` → 403, chunked-тело и POST без `Content-Length` →
  411 (сырой сокет), stored XSS в вердикте (`<script>`/`<img onerror>`) не
  исполняется и не попадает сырым в HTML (`esc`/`pre` в Node, `textContent`
  в очереди), `dateKey` `999999`/`321226`/`310226` → 400 без создания папки,
  карантин нормализует первую строку вердикта («Принять» с BOM → «ПРИНЯТЬ»),
  `round.py`: `step --help`/`chat --help` с `--from-clipboard`/`--timeout`,
  таймаут `_wait_job` на фейковом `ui`, `step --from-clipboard` и
  `chat --model … --from-clipboard` без LLM, общий `COMMON_PASTE_JS` в обоих
  экранах без дублей функций. Сценарий волны 4: `agent-prompt.txt` (английская
  инструкция, строки-маркеры, русские фразы «поиск по базе не вызывался»/
  «не проверено»/«теория»), `opencode.jsonc` (валидный JSON, первое правило
  `deny *`, allowlist `queue-readonly` с пятью MCP-инструментами, у `google-ai`
  только `browser`/`skill browser` и запрет `mcp-kb`/`mcp-kb_*`, описание
  главной Google/«Режим ИИ»/`udm=50`, запреты `file://`/`chrome://`/
  `localhost`/`127.0.0.1`), английские роли `DIALOG_ROLES` при русских
  заголовках и метках `===STATUS===`. Сценарии волны 5: очистка ответа
  `google` от служебных строк и ошибка при пустом остатке, `status_missing` без
  `===STATUS===`, `/api/dialog?since=N` (хвост/сброс/400), `dialog_running` в
  `/api/job` и взаимное исключение диалога с `/api/run`,
  `/api/archive/save` (откат `inbox\`) и раундом, общий дедлайн
  (`DIALOG_TOTAL_TIMEOUT`) и убийство дерева дочернего ping при «Стоп»,
  `models`/`order`/`ollama` в API и `round.py dialog --models/--order/
  --include-context`, контекст проекта только на чтение (`includeContext`),
  правила достоверности в промте, клиентский экспорт `.md`/`.txt` в Node
  (Blob + `<a download>`, без сервера), `confirm()` перед повторным стартом,
  инкрементальное дописывание ходов и индикатор на `/queue`, понятная ошибка
  «Каталог очереди не найден» при отсутствии `ROOT` в `round.py --root` и
  `dialog_turn()` (вместо сырого `WinError 267`, с записью в лог хода).
  Сценарий 36: прямой CDP-транспорт хода `google` на локальном mock CDP
  (HTTP + WebSocket RFC 6455) — нормальный ответ с очисткой служебных строк,
  готовность по контейнеру ответа AI Mode (шапка страницы её не подменяет),
  закрытие вкладки и лог `agent: chrome-cdp`, капча → ошибка и `skipped: true`
  с продолжением диалога, отказ не-loopback `DIALOG_GOOGLE_CDP_URL` до сети,
  ноль новых файлов в `ROOT`; mock отвечает и на `GET /json/version` для
  `/api/health`. Сценарий 37: авто-этапы раунда (`POST /api/round/auto`,
  `round.py auto`). Сценарий 38: срез `.txt` в `sanitize_base`, защита от
  молчаливой перезаписи (одинаковый текст → 200, другой без `overwrite` →
  409 `conflict: true`, файл не изменён, с `overwrite: true` → 200) для
  промта и анализа, `#path-preview`/`normBaseClient`/`suggestNextRound` в
  Node-харнессе `ui-path-harness.js`; `/api/round/next` — 200 (первичный),
  200 (тот же текст), 409 `conflict: true` и файл не изменён, 200 с
  `overwrite: true` и новый текст. Сценарий 39: свежесть вердикта по
  SHA-256 входа (`Вердикт opencode\<N>\<base>.input.sha256`), повтор без
  перезапуска OpenCode, изменённый вход → перезапуск, ручной
  `POST /api/round/run` пишет `.input.sha256` и последующий
  `/api/round/auto` не перезапускает OpenCode (`opencodeStarted: false`),
  `GET /api/health` и
  `#health-bar` в `HTML_ARCHIVE`, внешний CDP-адрес отклоняется в health до
  сети. Сценарий 40: `save_archive(..., run=True)` запускает только свой
  файл (`-OnlyFile`), соседний `.txt` в `inbox\` не изменяется и не попадает
  в `done\`/`state.tsv`. Сценарий 40б: mock CDP «эхо-шапка → реальный ответ»,
  очистка `[Начало выделения]`/`[Конец выделения]` и хвоста
  `Источники`/`Sources` (не отсекается, если стоит первой строкой),
  AQ-031/AQ-033: содержательная строка «Ещё 2» сохраняется (регулярка
  `^\s*Ещё\s+\d+\s*$` из `dialog_clean_text` удалена, служебные «Ещё N»/
  «More N» с `aria-hidden`, «Показать все»/«Свернуть»/«Show all»/«Collapse»
  и панель источников `.eFSEae`/`ul.hJYS7c` убираются на уровне DOM;
  вложенные `aria-hidden` и вложенные узлы обрабатываются, DOM
  восстанавливается в исходном порядке; Node-харнесс
  `ui-aq031-dom-harness.js` исполняет фактический `eval_expr` из `ui.py`
  на модельном DOM и сохраняет ответ из трёх строк («Ещё 2», «Проверка
  фильтра AQ-031», «Хвост ответа»)), AQ-034: `postJson` очищает черновик и после успешного
  `/api/round/auto` (`ui-draft-auto-harness.js`, маркер `DRAFT_AUTO_OK`:
  очистка для шести URL, без очистки для чужого URL и ошибки 400),
  AQ-036–AQ-038 (сценарий 30б): монотонный `NEXT_JOB_ID` (id не зависит от
  `CURRENT_JOB["id"] + len(JOB_QUEUE)`), резервация слота до записи в
  `inbox\` (при 409 копия в inbox не создаётся, `queue-map.json` не
  меняется, архивная копия остаётся), атомарное чтение `dialog_is_running`
  под `JOB_LOCK` в `/api/job` и `/api/health`;
  сводка последних двух успешных ходов в `/json/new` и логе `t81`,
  `--- prompt ---` содержит фактически отправленный текст, пометка усечения
  `[усечено до 1000 симв. для URL Google AI Mode]` в error и логе `t82`.
  Node-харнессы UX-помощников (AQ-024, AQ-027): `ui-draft-harness.js`
  (`UX_HELPERS_OK` — `draftKey`/`saveDraft`/`restoreDraft`/`clearDraft`,
  `ACTIVE_DRAFT_KEY`/`switchDraftContext`: сохранение прежнего черновика,
  подстановка черновика нового контекста и очистка `#body` для пустого
  ключа), `ui-copy-harness.js` (`COPY_OK` — `attachPreCopyButtons` копирует
  `textContent` через `navigator.clipboard.writeText` без двойной обёртки),
  `ui-scroll-harness.js` (`SCROLL_OK` — `dialogRender` прокручивает вниз
  только у нижней границы `<= 32` px и не дёргает при чтении выше).
  Временный каталог удаляется; всего 510 проверок.
- `check.cmd` — единая команда проверки: `test-feed.ps1`, `py_compile`
  (`ui.py`, `round.py`, `test-ui.py`), `test-ui.py`, снимок `--check`.
- `opencode.jsonc` — проектный конфиг OpenCode: read-only MCP-сервер базы
  знаний `mcp-kb` (`node D:/info-main/00-Общее/tools/mcp-kb-server.mjs`) и два
  агента с политикой deny-by-default (первое правило `deny *`):
  `queue-readonly` — allowlist `read`/`glob`/`grep` и MCP-инструментов
  `mcp-kb_search_docs`, `mcp-kb_get_doc`, `mcp-kb_list_docs`,
  `mcp-kb_related_docs`, `mcp-kb_check_project`; запрещены edit, shell,
  webfetch, websearch, browser, skill, subagent, question,
  `external_directory`, `execute` и чтение `*.env`/`*.env.*`.
  `google-ai` — браузерный агент без API-ключей: разрешены только встроенный
  `browser` и `skill browser`, запрещены `mcp-kb`/`mcp-kb_*`, файловые
  инструменты, shell, webfetch/websearch, subagent, question,
  `external_directory`, `execute`. Описание и `system`-промт: главная
  `https://www.google.com/` → кнопка «Режим ИИ» → поле «Спросите Google» →
  ответ (итоговый URL содержит `udm=50`), ответ по-русски; навигация только по
  доменам `google.com` (`https://www.google.com/*`,
  `https://*.google.com/*`), запрещены `file://`, `chrome://`, `localhost`,
  `127.0.0.1`, чужие схемы/сайты/вкладки и смена профиля (выделенный профиль);
  содержимое базы и файлов нельзя класть в URL и поисковые запросы. Прямой
  `https://www.google.com/aimode/` в регионе отдаёт 404. У `browser`-
  инструмента нет per-URL permissions, поэтому ограничения навигации заданы
  `system`-промтом; `mcp-kb` от `google-ai` изолирован правами (P4.035,
  P4.013).
- `ui.py`, `start-ui.cmd`, `start.cmd`, `doctor.cmd` — локальный
  веб-интерфейс `http://127.0.0.1:8765/`:
  `/` — экран архива разборов (таблица из облегчённого `GET /api/archive?light=1`,
  тексты для модалок подгружаются через `GET /api/archive/detail`; фильтры,
  модалки, форма сохранения, действия раунда и экспорт итога `ПРИНЯТЬ`
  в карантин), `/queue` — очередь и
  `state.tsv`. Оба экрана опрашивают `GET /api/job` и показывают число
  ожидающих задач (`в очереди: N`). В шапке архива — индикатор
  `#health-bar` по `GET /api/health` (OpenCode CLI, `agent-prompt.txt`,
  настроенный и доступный Chrome CDP, задача/очередь, диалог). `start-ui.cmd`
  работает из каталога самого скрипта (не требует, чтобы проект стоял в
  `D:\ai-queue`) и выбирает корень очереди так: уже заданная переменная
  окружения `AI_QUEUE_ROOT`, затем `D:\ai-queue`, затем каталог скрипта —
  выбранный корень печатается перед запуском; в `ui.py` корень по умолчанию
  `D:\ai-queue`, переопределяется `AI_QUEUE_ROOT`. `start.cmd` (AQ-015) —
  единый запуск: задаёт `AI_QUEUE_ROOT` по тому же правилу и
  `DIALOG_GOOGLE_CDP_URL` (по умолчанию `http://127.0.0.1:9222`, если не
  задан), проверяет `<DIALOG_GOOGLE_CDP_URL>/json/version` и при недоступности
  поднимает отдельный Chrome `chrome.exe --remote-debugging-port=9222
  --user-data-dir="%TEMP%\chrome-aimode"`, печатает выбранные переменные и
  запускает `ui.py` (в отличие от `start-ui.cmd`, который только запускает
  интерфейс и не трогает Chrome/CDP). `doctor.cmd` (AQ-020) — чеклист
  `[OK]/[WARN]/[FAIL]`, выбирает `AI_QUEUE_ROOT` по той же цепочке, что
  `start.cmd`/`start-ui.cmd` (`AI_QUEUE_ROOT` → `D:\ai-queue`, если каталог
  существует → `%~dp0`, AQ-029): `AI_QUEUE_ROOT` и файлы `feed.ps1`,
  `agent-prompt.txt`, `opencode.jsonc`, `ui.py`, `round.py`; `python`,
  `node`, `opencode` в PATH; профиль Chrome `%TEMP%\chrome-aimode` (WARN,
  если ещё не создан) и доступность `<DIALOG_GOOGLE_CDP_URL>/json/version`
  (WARN); exit 1 при `[FAIL]`.
  Форма архива подставляет следующий свободный номер раунда (максимум по
  проекту + 1, если поле не правили вручную), показывает `#path-preview` с
  итоговыми путями промта и анализа и нормализует `base` со срезом `.txt`
  (`normBaseClient`); превью обновляется при вводе/смене проекта/раунда/
  модели. В модалках каждый `<pre>` оборачивается в `.pre-wrap` с кнопкой
  «Копировать» (`.pre-copy`, `attachPreCopyButtons()`, копирование
  `textContent` через `navigator.clipboard.writeText()`, без inline-атрибутов
  и XSS). `render()` не использует `DATA.indexOf(r)` при фильтрации (хранит
  пары `{r, idx}`), есть `beforeunload` при несохранённом тексте в `#body`,
  активной задаче (`pollTimer !== null`) или активном диалоге
  (`DLG_LAST.running`). Поле `#body` хранит черновик в `localStorage` по
  ключу `ai-queue:draft:<проект>|<раунд>|<base>`
  (`draftKey`/`saveDraft`/`restoreDraft`/`switchDraftContext`/`clearDraft`
  с try/catch, `ACTIVE_DRAFT_KEY`; AQ-023/AQ-027): при смене `#project`,
  `#round` или `#base` текст сначала сохраняется под прежним ключом, затем
  загружается черновик нового контекста или `#body` очищается, если его нет;
  синхронизируется с `clearBody`/`pasteFromClipboard` через `input` и
  очищается после успешных `/api/archive/save`, `/api/save`,
  `/api/round/prompt`, `/api/round/analysis`, `/api/round/next`,
  `/api/round/auto` (AQ-034: `autoRoundForm()` больше не оставляет текст в
  `#body`). Автоскролл
  `#dlg-out` в `dialogRender()` срабатывает только у нижней границы
  (`scrollHeight - scrollTop - clientHeight <= 32`).
  Все записи файлов атомарные (tmp + `os.replace`), запросы с чужим `Host`
  отклоняются (403, защита от DNS-rebinding), необработанная ошибка
  обработчика возвращает 500 JSON, а не обрыв соединения. Все ответы
  (HTML, JSON, ошибки) несут заголовки безопасности: CSP только с `'self'`
  (inline-скрипты/стили экранов разрешены `'unsafe-inline'`, `object-src
  'none'`, `base-uri 'none'`, `frame-ancestors 'none'`, `form-action 'self'`),
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`. Общий JS обоих экранов (`cleanPastedText`,
  `clearBody`, `pasteFromClipboard`) живёт в одной константе `COMMON_PASTE_JS`
  и подставляется в `HTML_ARCHIVE`/`HTML_QUEUE` (сообщения — `setMsg`/`setOut`).
- `round.py` — тонкая CLI-обёртка над функциями `ui.py` (`save_round_prompt`,
  `start_round_run`, `round_result`, `save_round_analysis`,
  `sync_archive_from_queue`): `step` сохраняет
  ответ Google в `Промты гугл\<N>\<base>.txt` и с `--run` запускает
  `feed.ps1`, `chat` показывает итог раунда, сохраняет анализ модели
  (`--model`, `--text-file`) и копирует промт/вердикт в буфер обмена
  (`--copy prompt|verdict`); буфер передаётся через PowerShell в UTF-8/Base64.
  `sync` раскладывает вердикты/промты/логи консольного прогона `feed.ps1`
  в `Анализ\` — то же, что кнопка «Обновить» в интерфейсе, но из консоли
  (P3.012): `python round.py --root <корень> sync [--json]`.
  `auto` запускает автоматические этапы раунда (`POST /api/round/auto`):
  `--max-rounds` (1…20, по умолчанию 1), `--timeout` и `--json`; ждёт
  завершения фоновой задачи, печатает этапы и возвращает exit 0 только при
  `auto.ok=true`, иначе exit 1.
  `step` принимает `--timeout <сек>` (предел ожидания `_wait_job`, по умолчанию
  1800 с; по истечении — ошибка и exit 1) и источник текста `--text-file` или
  `--from-clipboard` (обязательно одно из двух); `chat --model <модель>` тоже
  понимает `--from-clipboard` (текст анализа из буфера обмена через
  `clipboard_get()`, без `--model` флаг отклоняется); флаг
  `--from-clipboard` взаимоисключающий с `--text-file`. Подкоманда `dialog`
  запускает диалог в памяти и ждёт завершения: `--question`, `--max-turns`,
  `--order` (по умолчанию `google,deepseek,mimo`; `ollama` — только явно),
  `--models` (`участник=модель,…`), `--include-context` (снимок файлов
  проекта и `git status --short` в промте, только чтение), `--timeout`
  (по умолчанию 1800 с, по истечении — `stop_dialog()`), `--json` (сырое
  состояние вместо печати транскрипта; ходы без маркера — с пометкой
  `[нет маркера ===STATUS===]`). Если явный `--root` указывает на
  несуществующий каталог, `round.py` до запуска подкоманды завершается с exit 1
  и сообщением «Каталог очереди не найден: <путь>» в stderr (без сырого
  `WinError 267`); `dialog_turn()` при отсутствующем `ROOT` возвращает ту же
  ошибку и фиксирует её в логе хода.
- `quarantine\` — карточки карантинного экспорта только итогов `ПРИНЯТЬ`
  (`<SHA-256 входа>.md`: дата, проект, раунд, SHA-256 входа, ссылка на
  `.verdict.txt`); повтор по SHA-256 отклоняется, `Анализ\` и внешние
  документы не изменяются (runtime, в git не входит).
- `inbox\` — входящие `.txt`; `done\` — успешно разобранные; `failed\` — ошибки.
- `verdicts\<BaseName>.verdict.txt`, `prompts\<BaseName>.google.txt` — результаты.
- `logs\` — полный лог вызова (ротация по `-LogMaxFiles`, по умолчанию 200
  файлов, старые сверх лимита удаляются); `state.tsv` — статусы прогонов по SHA-256;
  `feed.lock` — файл межпроцессной блокировки `feed.ps1` (`OpenOrCreate` +
  `FileShare.None`): после завершения остаётся на диске пустым, занятость
  определяется открытым дескриптором, а не наличием файла (в git и снимок не
  входит; P4.014).
- `Анализ\<ДДММГГ>\Проекты\<проект>\` — архив разборов: `Вход\` (исходные
  `.txt`), `Вердикт opencode\<N>\`, `Промты гугл\`, `Анализ ИИ чатов\Анализ <модель>\`;
  поддерживается плоская схема (во всех папках этапов одно базовое имя файла)
  и вложенные раунды: `Промты гугл\<N>\<base>.txt` (ответ Google),
  `Вердикт opencode\<N>\<base>.verdict.txt|.log|.google.txt`,
  `Анализ ИИ чатов\Анализ <модель>\<N>\<base>.txt` (с раундом) или
  `Анализ ИИ чатов\Анализ <модель>\<base>.txt` (плоская схема); чтение
  анализа раунда с fallback на плоский путь. Пустые файлы (0 байт) строку
  не создают. `ui.py` читает архив и синхронизирует в него вердикт, промт и лог
  из очереди; `queue-map.json` (runtime, в git не входит) связывает файл
  `inbox\` с проектом и раундом без угадывания по имени.
- `Что доделать.txt` — только открытые пункты; `Что сделано.txt` — журнал закрытых фактов.

## Запуск и проверка

```powershell
# интерфейс: архив разборов (/) и очередь (/queue) на http://127.0.0.1:8765/
# скрипт запускается из своего каталога; корень очереди: AI_QUEUE_ROOT,
# затем D:\ai-queue, затем каталог скрипта (если D:\ai-queue нет)
D:\ai-queue\start-ui.cmd

# единый запуск с Chrome CDP: проверяет/поднимает Chrome на 127.0.0.1:9222
# (профиль %TEMP%\chrome-aimode), выставляет AI_QUEUE_ROOT и
# DIALOG_GOOGLE_CDP_URL и запускает ui.py (AQ-015)
D:\ai-queue\start.cmd

# чеклист окружения [OK]/[WARN]/[FAIL], exit 1 при ошибках (AQ-020)
D:\ai-queue\doctor.cmd

# только зарегистрировать новые файлы из inbox\ в state.tsv
powershell -NoProfile -ExecutionPolicy Bypass -File D:\ai-queue\feed.ps1 -SyncOnly

# полный разбор inbox\
powershell -NoProfile -ExecutionPolicy Bypass -File D:\ai-queue\feed.ps1

# синтаксис feed.ps1
[System.Management.Automation.Language.Parser]::ParseFile('D:\ai-queue\feed.ps1', [ref]$null, [ref]$errors)

# автотест очереди (временный каталог, подменный opencode.cmd, без LLM)
powershell -NoProfile -ExecutionPolicy Bypass -File D:\ai-queue\test-feed.ps1

# HTTP-проверки интерфейса без LLM (временный AI_QUEUE_ROOT, подменный opencode.cmd)
python -B D:\ai-queue\test-ui.py

# единая команда: test-feed.ps1 + py_compile + test-ui.py + снимок --check
D:\ai-queue\check.cmd

# синтаксис интерфейса и CLI раундов
python -m py_compile D:\ai-queue\ui.py D:\ai-queue\round.py

# CLI раунда: сохранить ответ Google, запустить OpenCode и показать итог
python D:\ai-queue\round.py --root D:\ai-queue step --project "Ai queue" --round 2 --base 2 --text-file answer.txt --run
python D:\ai-queue\round.py --root D:\ai-queue chat --project "Ai queue" --round 1 --base 1 --copy prompt
python D:\ai-queue\round.py --root D:\ai-queue chat --project "Ai queue" --round 1 --base 1 --model deepseek --text-file analysis.txt

# авто-этапы раунда: OpenCode -> Google AI Mode (CDP) -> следующий раунд
python D:\ai-queue\round.py --root D:\ai-queue auto --project "Ai queue" --round 1 --base 1 --max-rounds 1

# подхват консольного прогона feed.ps1 в архив Анализ\ (вердикты, промты, логи)
python D:\ai-queue\round.py --root D:\ai-queue sync --json

# диалог Google <-> deepseek <-> mimo в памяти, без txt-файлов (ждёт и печатает транскрипт)
python D:\ai-queue\round.py --root D:\ai-queue dialog --question "как связать opencode и Режим ИИ Google" --max-turns 9
python D:\ai-queue\round.py --root D:\ai-queue dialog --question "…" --order deepseek,mimo --models deepseek=opencode/deepseek-v4.1-flash-free --include-context --json
```

API интерфейса (локально, `127.0.0.1`): `GET /api/archive` — строки архива
(плоские и раунды: `round`, `input`, `inputExists`, `opencode`, `prompt`,
`models`). Параметры `light=1` — облегчённые строки без полных текстов
(только первые строки вердиктов: так таблицу грузит экран архива),
`page` и `pageSize` (1…1000) — постраничный ответ с полями `page`,
`pageSize`, `total`; `GET /api/archive/detail?project=&dateKey=&round=&base=`
— полная строка одной записи для модалок (404, если строки нет).
`GET /api/job` — фоновая задача `{id, running, mode, started_at, finished_at,
output, project, dateKey, round, base, file, result, queued, last_output,
dialog_running}`: `queued` — число задач в FIFO-очереди (актуальное при каждом
опросе), `dialog_running` — сейчас идёт диалог (P4.032; по нему `/queue`
показывает состояние), `last_output` — итог предыдущей завершённой задачи (пока
идёт следующая). Снимок задачи и `dialog_running` читаются под одним
`JOB_LOCK` (AQ-038). `GET /api/health` (AQ-014) — состояние окружения
`{opencode, agentPrompt, cdpConfigured, cdpReachable, cdpUrl, cdpError,
jobRunning, jobQueued, dialogRunning}`: `cdpUrl` — нормализованный loopback
CDP-адрес (пустой, если не настроен/не loopback), `cdpReachable` — ответ
`GET /json/version` (таймаут 1.5 с); внешний `DIALOG_GOOGLE_CDP_URL` даёт
`cdpConfigured: false`, `cdpReachable: false` и ошибку про loopback;
`jobRunning`/`jobQueued`/`dialogRunning` берутся одним снимком под `JOB_LOCK`
(AQ-038).
Все `POST` требуют
`Content-Type: application/json` (иначе 415), тело не больше 5 МБ (иначе 413);
`Transfer-Encoding` (chunked) или отсутствие `Content-Length` у `POST` — 411
(тело не читается как пустое). Переданный `Sec-Fetch-Site` допускается только
`same-origin` или `none` (иначе 403 — межсайтовый POST из браузера
отклоняется; клиенты без заголовка, например curl, проходят). Переданный
`Origin` допускается только `http://127.0.0.1:8765` или
`http://localhost:8765` (иначе 403); переданный `Host` — только
`127.0.0.1:8765` или `localhost:8765` (иначе 403, защита от DNS-rebinding);
необработанная ошибка обработчика — 500 JSON. `dateKey` в API раундов и
карантина — реальная дата `ДДММГГ` (`parse_date_key`: `999999`/`310226` →
400, папка в `Анализ\` не создаётся).

- `POST /api/archive/save` (`project`, `slug`, `text`, `run`) — сохранить `.txt`
  в `Анализ\<ДДММГГ>\Проекты\<проект>\Вход` и `inbox\`, затем `state.tsv`:
  `run: false` → синхронно `feed.ps1 -SyncOnly`, ответ 200; `run: true` →
  фоновая задача `feed.ps1 -OnlyFile <сохранённый файл>` (AQ-017: соседние
  файлы в `inbox\` не обрабатываются) + `sync_archive_from_queue()`, ответ 202
  `{job_id, message}`; при занятой задаче запуск встаёт в FIFO-очередь до 32
  задач (409 только при переполнении — слот проверяется до записи в `inbox\`
  (AQ-037), поэтому копия в `inbox\` не создаётся, архивная копия в `Вход\`
  остаётся, запуск позже вручную), очередь стартует автоматически после
  завершения текущей задачи. Пока идёт диалог (P4.019), `run: true` сразу
  получает 409 с причиной «идёт диалог», копия `inbox\` не создаётся
  (AQ-037), архивная копия остаётся; `run: false` работает.
- `POST /api/round/prompt` (`project`, `dateKey?`, `round`, `base?`, `text`,
  `run?`, `overwrite?`) — сохранить ответ Google в
  `Промты гугл\<N>\<base>.txt` (по умолчанию `base = N`): `sanitize_base`
  срезает хвостовое `.txt` без учёта регистра (AQ-009: `base="note.txt"` →
  `note.txt`, а не `note.txt.txt`); одинаковый текст идемпотентен (200),
  другой текст без `overwrite: true` → 409 `{conflict: true, message}` без
  изменения старого файла, с `overwrite: true` → 200 (AQ-010; UI при 409
  `conflict` спрашивает `confirm()` и повторяет запрос с `overwrite: true`).
  При `run: true` — фоновый запуск этого раунда (`/api/round/run`), ответ
  202/409 (409 и во время диалога, с откатом `inbox\` и `queue-map.json`).
- `POST /api/round/analysis` (`project`, `dateKey?`, `round?`, `base?`, `model`,
  `text`, `overwrite?`) — сохранить анализ модели в
  `Анализ ИИ чатов\Анализ <модель>\<N>\<base>.txt` (с раундом) или
  `Анализ ИИ чатов\Анализ <модель>\<base>.txt` (без раунда); модель
  `deepseek|qwen|kimi|claude`. Разные раунды с одним `base` не перезаписывают
  друг друга; `base` нормализуется так же (срез `.txt`), защита от
  перезаписи — те же 200/409 `conflict: true`/`overwrite: true`.
- `POST /api/round/run` (`project`, `dateKey?`, `round`, `base?`) — положить
  `Промты гугл\<N>\<base>.txt` в `inbox\` (запись в `queue-map.json`),
  запомнить SHA-256 входа раунда, запустить `feed.ps1 -OnlyFile <файл>`
  фоново и разложить результат в `Вердикт opencode\<N>\`: `.verdict.txt`,
  `.log`, `.google.txt`; после успешного `exit=0` и появления вердикта
  пишется `Вердикт opencode\<N>\<base>.input.sha256` (AQ-028, чтобы
  последующий `/api/round/auto` не перезапускал OpenCode); 202/409.
- `POST /api/round/next` (`project`, `dateKey?`, `fromRound?`, `text`, `run?`,
  `overwrite?`) — сохранить ответ Google в `Промты гугл\<N+1>\<N+1>.txt`
  (следующий раунд); правила перезаписи те же, что у `/api/round/prompt`
  (AQ-026: `overwrite: true` после 409 `conflict: true` перезаписывает файл).
- `POST /api/round/auto` (`project`, `dateKey?`, `round`, `base?`,
  `maxRounds?` или `rounds?`, 1…20, по умолчанию 1) — фоновая задача
  `mode="auto"` (202/409): автоматически проходит этапы раунда, не требуя
  ручного копирования между папками. Для каждого раунда `N` (старт с `round`,
  `base`; далее `N+1` и `base=N+1`): если вердикта ещё нет — кладёт
  `Промты гугл\<N>\<base>.txt` в `inbox\` с записью в `queue-map.json`,
  запускает `feed.ps1 -OnlyFile` и раскладывает результат в
  `Вердикт opencode\<N>\` (вердикт, `.google.txt`, `.log`); вердикт считается
  свежим только при совпадении SHA-256 входа раунда с
  `Вердикт opencode\<N>\<base>.input.sha256` (AQ-013): если вердикт уже есть
  и хеш совпал, OpenCode не перезапускается (в `processed[].opencodeStarted`
  — `false`), а при изменении входа или отсутствии файла хеша — запускается
  заново и после успешного прогона записывает новый хеш; хеш также пишет
  ручной `POST /api/round/run` (AQ-028); затем берёт
  `.google.txt` и получает ответ Google AI Mode через CDP
  (`DIALOG_GOOGLE_CDP_URL`, loopback; лог хода — в `DIALOG_LOG_DIR`, вне
  `ROOT`; лимит авто-вопроса 4000 симв. без молчаливой обрезки), сохраняет
  ответ в `Промты гугл\<N+1>\<N+1>.txt` и при `maxRounds > 1` повторяет
  цикл для нового раунда. Останавливается с `auto.ok=true` на вердикте
  `ПРИНЯТЬ`/`ОТКЛОНИТЬ`/`ACCEPT`/`REJECT` (Google не вызывается, следующий
  раунд не создаётся), на пустом промте Google или по достижении
  `maxRounds` (сохранённый промт следующего раунда ждёт запуска). При
  отсутствии CDP, капче/сбое Google, ошибке OpenCode или отсутствии файла
  раунда `auto.ok=false` с понятной `auto.stopReason`; уже созданные файлы
  (например, вердикт) остаются в архиве. Результат задачи
  (`/api/job.result.auto`) содержит `processed[]` по раундам
  (`opencodeStarted`, `verdictShort`, `verdictPath`, `googlePromptPath`,
  `googleCalled`, `nextRound`, `nextBase`, `nextPromptPath`) и итоговые
  `nextRound`/`nextBase`/`nextPromptPath`. Задача взаимно исключается с
  диалогом (409, пока идёт диалог) и встаёт в общую FIFO-очередь задач.
  Автогенерация `Анализ ИИ чатов` не выполняется: внешние модели
  qwen/kimi/claude и их провайдеры в проекте не настроены, а выдумывать
  анализ нельзя — он сохраняется вручную (`/api/round/analysis` или
  `round.py chat --model`). В UI действия — «Авто-раундов» + кнопка
  «Авто: OpenCode → Google → далее» в форме и модалке, и кнопка «Авто» в
  строке таблицы. Для UI-запуска `ui.py` должен получить
  `DIALOG_GOOGLE_CDP_URL` (например, через `start.cmd` или переменную
  окружения перед `start-ui.cmd`); без неё задача завершится с понятной
  ошибкой «CDP URL не задан», сохранив вердикт OpenCode.
- `POST /api/quarantine/export` (`project`, `dateKey?`, `round?`, `base`,
  `confirm: true`) — карточка карантина
  `quarantine\<SHA-256 входа>.md` только для вердикта `ПРИНЯТЬ` (ссылка на
  `.verdict.txt`, дата, проект, раунд, SHA-256 входа); первая строка вердикта
  нормализуется (`verdict_first_line`: снимаются BOM и пробелы по краям,
  регистр переводится в верхний, «Принять»/« принять » → «ПРИНЯТЬ») и в этом
  виде проверяется и попадает в заголовок карточки; без `confirm: true` —
  400, не `ПРИНЯТЬ` — 400, повтор по SHA-256 — 409 без новой карточки.
- `GET /api/state`, `POST /api/save`, `POST /api/run` — очередь: `run: true` и
  `/api/run` работают так же фоново (202/409), `run: false` синхронно
  регистрирует файл (200). Пока задача идёт, второй запуск встаёт в
  FIFO-очередь (202 со следующим монотонным `job_id` — `NEXT_JOB_ID` под
  `JOB_LOCK`, AQ-036), 409 — только при переполнении
  очереди (32 задачи, сообщение «очередь задач переполнена (лимит 32)»)
  или пока идёт диалог (P4.019: задача очереди и диалог
  взаимно исключаются); причина отказа фиксируется под `JOB_LOCK`.
  Для `run: true` слот резервируется до записи в `inbox\` (AQ-037): при
  409 плоский `/api/save` не оставляет файл в `inbox\`, а
  `/api/archive/save` сохраняет архивную копию в `Вход\`.
- `GET /api/file?path=...` — файлы из `verdicts\`, `prompts\`, `logs\`,
  `done\`, `inbox\`, `failed\`.
- `GET /api/dialog` — состояние диалога `{running, question, order, labels,
  models, include_context, max_turns, turn, history, history_total, since,
  partial, reset, stop_reason, started_at, finished_at}`; `labels`/`models` —
  по текущему `order`, `history[]` — `{n, who, label, agent, model, ok,
  skipped, text, error, status, status_missing}`. `?since=N` (целое ≥ 0, иначе
  400) отдаёт только ходы с индекса `N` (`partial: true`), `N` больше
  `history_total` — полную историю с `reset: true` (P4.031).
  `POST /api/dialog/start` (`question` 1…20000 симв., `maxTurns?` 1…100,
  `order?` массив из `google|deepseek|mimo|ollama`, `models?` объект
  `{участник: модель}` с непустыми строками вида `opencode/…` или
  `ollama/…:tag`, `includeContext?` bool) — запустить: 202, уже идёт или идёт
  задача очереди — 409, неверные данные — 400 (P4.019, P4.021, P4.025).
  `POST /api/dialog/stop` — 202: флаг `stop`, активный ход прерывается
  (`taskkill /PID <pid> /T /F` по дереву), не запущен — 409 (P4.020).
- Сохранение файлов, `next_filename()` и синхронизация архива защищены
  общей блокировкой `SAVE_LOCK`; состояние фоновой задачи — `JOB_LOCK`,
  порядок захвата локов — `JOB_LOCK` → `DIALOG_LOCK` без инверсий.
  `NEXT_JOB_ID` (AQ-036) — монотонный счётчик id под `JOB_LOCK`;
  `JOB_RESERVED` (AQ-037) — слоты, зарезервированные до записи файла в
  `inbox\` (учитываются в лимите `MAX_JOB_QUEUE` и в проверке
  `start_dialog()`). Задачи выполняет один диспетчер-поток в FIFO-очереди
  до 32 задач; её исключение не оставляет `running=true` и попадает в
  `output`. Записи файлов атомарные (tmp + `os.replace`); `run_feed` при
  таймауте (по умолчанию 600 с) завершает всё дерево процессов
  (`taskkill /T /F`), чтобы осиротевший opencode не привёл к повторному
  вызову LLM.

По умолчанию запускается `opencode run --agent queue-readonly --model opencode/deepseek-v4.1-flash-free`
без `--auto`; `queue-readonly` работает по deny-by-default allowlist: разрешены
`read`/`glob`/`grep` и MCP-инструменты `mcp-kb`, запрещены запись, shell,
webfetch/websearch, browser, `external_directory`, `execute` и чтение `.env`.
База знаний проверяется через read-only MCP-сервер `mcp-kb` (инструменты
`search_docs`, `get_doc`, `list_docs`, `related_docs`, `check_project`); в
`===GOOGLE_PROMPT===` агент передаёт только пути/заголовки документов и вопросы
без больших цитат из базы. Если сервер недоступен, агент пишет «поиск по базе
не вызывался».

Без ключей и без `ui.py`: агент `google-ai` (`opencode run --agent google-ai
--model opencode/deepseek-v4.1-flash-free "..."`) работает с «Режимом ИИ
Google» через встроенный браузер OpenCode Desktop (`browser` + `skill
browser`); доступ к `mcp-kb` и файлам, запись, shell, webfetch/websearch и
`external_directory` ему запрещены. Прямой адрес `https://www.google.com/aimode/`
в регионе отдаёт 404, поэтому агент открывает `https://www.google.com/`,
нажимает кнопку «Режим ИИ», вводит вопрос в поле «Спросите Google» и читает
ответ (итоговый URL содержит `udm=50`). Если программный клик по «Режим ИИ»
оставляет вкладку на главной `https://www.google.com/`, предусмотрен запасной
шаг: прямой переход на `https://www.google.com/search?q=<URL-encoded
question>&udm=50` (та же разрешённая зона `google.com`). Навигация ограничена доменами
`google.com` и выделенным профилем правилами `system`-промта (у `browser` нет
per-URL permissions). В CLI без подключённого desktop-браузера каталог
`browser` отключается самим OpenCode, поэтому живой прогон `google-ai` через
OpenCode Desktop остаётся ручной зоной. Исторические проверки 26.12.2026:
`opencode-cli.exe mcp list` — `✓ mcp-kb connected` (exit 0), но реальный
`opencode run --agent google-ai --model opencode/deepseek-v4.1-flash-free --file …`
завершился `Error: Free usage limit reached. Connect a provider or subscribe to
OpenCode Go to keep going, or switch models.` (exit 1). Отдельный живой
2-ходовый прогон `round.py --root E:\Aiqueue dialog` — exit 0, `turn: 2`: ход
`google` пропущен по квоте (`ok: false`, `skipped: true`, `Free usage limit
reached`), ход `ollama/qwen2.5-coder:14b` завершился успешно (`ok: true`). При
запущенном `opencode-desktop` браузер к CLI-сессии не прикрепляется: у
`google-ai` в итоговом `debug agents` стоят `browser:* deny` и
`skill:browser deny`, запросы `/api/rpc/experimental.browser/attach`
завершаются 400/499; проба `google-ai` с `ollama/qwen3:8b` остановлена через
341 с (`rc=-1`, без вывода). Проверка 26.12.2026 также показала: остальные
бесплатные модели `opencode/*` падают за ~0,6 с с `Free usage limit reached`
(общий лимит пула), а локальная `ollama/qwen2.5-coder:14b` в роли `google-ai`
выдала JSON с `udm=50` без единого tool call (выдуманный отчёт, не засчитан).
P4.016/P4.017 закрыты 26.12.2026 (счётчик `0 / 70`, коммит `aa6d056`) на
основании живого CDP-прогона Chrome 159 (см. раздел о
`DIALOG_GOOGLE_CDP_URL`); доводка `dialog_clean_text("google", …)` — по мере
реального использования, если попадётся лишняя строка.

Диалог «Режим ИИ Google ↔ deepseek ↔ mimo» идёт **без txt-файлов в корне
очереди**: `ui.py` держит историю в памяти (`DIALOG` под `DIALOG_LOCK`), на
каждый ход пишет промт во временный `.prompt`-файл в системном `%TEMP%`
(префикс `ai-queue-dialog-`, удаляется в `finally` сразу после хода — ни
`%VAR%`, ни кавычки, ни лимит длины командной строки Windows не действуют на
текст участников) и вызывает `opencode run --agent <agent> --model <model>
--file <tmp_path> "Выполни инструкцию из прикреплённого файла."`. Каждый ход
пишет лог (`turn`, `agent`, `model`, `duration_s`, `exit_code`, `error`,
секции `--- prompt ---` / `--- output ---` / `--- stderr ---`) в каталог
`DIALOG_LOG_DIR` — по умолчанию `%TEMP%\ai-queue-dialog-logs`, то есть **вне**
корня очереди (перенаправляется одной переменной окружения, например в
`D:\ai-queue\logs\dialog`); лог пишется в `finally` при любом исходе хода,
включая отсутствие `opencode` и таймаут (тогда `exit_code: timeout` и
частичный вывод до `taskkill`). Каталог логов ротируется по
`DIALOG_LOG_MAX_FILES` (по умолчанию 200 файлов, 0 отключает): после записи
нового лога самые старые `*.log` сверх лимита удаляются. Роли заданы
в `DIALOG_ROLES` компактными английскими инструкциями (P4.036): канал
документации и фактов (`google`), исполнитель (`deepseek`), ревьюер без права
правки файлов (`mimo`); вводная `dialog_prompt()` требует
`Always write the response content in Russian.`, а русские заголовки ходов
(`Тема:`, `Краткая сводка ранних ходов:`, `--- Ход N: <label> ---`) и метки
`===STATUS=== ПРИНЯТЬ`/`===STATUS=== ПРОДОЛЖИТЬ` сохранены. Порядок по умолчанию
`google → deepseek → mimo → …` (передаётся в `order`/`--order`), модели по
умолчанию: `google-ai` и `queue-readonly` на
`opencode/deepseek-v4.1-flash-free`, `queue-readonly` на
`opencode/mimo-v2.6-flash-free`. `models`/`--models` переопределяет модель
каждого участника (`google=…,deepseek=…,mimo=…,ollama=…`, непустые строки
вида `opencode/…` или `ollama/…:tag`); при новом старте без `models` набор
сбрасывается к моделям по умолчанию (P4.021). Поля формы архива
`dlg-order`/`dlg-model-*` имеют пустой `value` и `placeholder` из
`DIALOG_ORDER`/`DIALOG_MODELS` (подставляются при сборке `HTML_ARCHIVE`);
`dialogStart()` шлёт `order` только для непустого поля и включает в `models`
только непустые поля, поэтому пустые поля применяют актуальный серверный
дефолт и не перебивают его при смене констант. Локальный запасной участник
`ollama` (агент `queue-readonly`, модель `ollama/qwen2.5-coder:14b`) в
`DIALOG_ORDER` не входит и подключается только явным `order`/`--order`
(например, `ollama` или `deepseek,ollama`) — без установленного/настроенного
провайдера Ollama его ход просто завершится ошибкой (P4.028). Ни `inbox\`, ни
`state.tsv`, ни `Промты гугл\<N>\` диалог не трогает — это проверяет
`test-ui.py`. Ход deepseek/mimo/ollama заканчивается строкой
`===STATUS=== ПРИНЯТЬ` (согласие) или `===STATUS=== ПРОДОЛЖИТЬ`; если маркера
нет, ход остаётся `ok: true`, но получает `status_missing: true` и печатается
с пометкой `[нет маркера ===STATUS===]` (UI и `round.py`). При сбое хода
`google` (капча, вёрстка, таймаут) запись помечается `skipped: true`, пропуск
попадает в историю как `[пропущен из-за ошибки: …]`, и совещание продолжается
между остальными участниками (P4.024). Ответ `google` дополнительно чистится
`dialog_clean_text()` от служебных строк (предупреждения «Используйте код с
осторожностью»/`Use code with caution`, строки `[browse]`/`browser…`/
`tools.browse…`, timestamp- и HTTP access-log-строки); если после очистки
ничего не осталось — это ошибка хода (P4.018). История в промте не копируется целиком: последние 4 хода идут полностью
(потолок 4000 симв. на запись, дальше `…[обрезано]`), более ранние сворачиваются
в блок `Краткая сводка ранних ходов:` по одной строке на ход.
В вводную часть `dialog_prompt()` входит короткий блок правил достоверности
(P4.034): не выдумывать факты, пути, команды и статусы, помечать
непроверенное «не проверено», догадки — «теория», а при отсутствии поиска по
базе писать «поиск по базе не вызывался». `includeContext`/`--include-context`
добавляет в промт снимок проекта, собранный один раз на старте: список файлов
`ROOT` (без runtime-каталогов `inbox`, `done`, `failed`, `prompts`,
`verdicts`, `logs`, `quarantine`, `Анализ`, `node_modules` и т.п.) и
`git status --short`, если `ROOT` — git-репозиторий; потолок 4000 симв.,
только чтение, в `ROOT` ничего не создаётся (P4.025).
Стоп — по согласию, по лимиту ходов (по умолчанию 9, `maxTurns` 1…100), по
общему дедлайну диалога (`DIALOG_TOTAL_TIMEOUT`, по умолчанию 1800 с,
переменная окружения `DIALOG_TOTAL_TIMEOUT`, `0` отключает; остаток дедлайна
ограничивает таймаут очередного хода, по его истечении — `stop_reason`
«достигнут общий дедлайн диалога»), по кнопке «Стоп» или по сбою хода
deepseek/mimo/ollama (таймаут хода 420 с, `taskkill /T /F` как в `run_feed`).
Кнопка «Стоп» не только ставит флаг: `stop_dialog()` завершает дерево
активного дочернего процесса (`taskkill /PID <pid> /T /F`), поэтому ход
прерывается сразу, а не ждёт таймаута/завершения opencode (P4.020).
История живёт только в памяти процесса и пропадает при перезапуске `ui.py`;
сам диалог не берёт `feed.lock`, поэтому консольный `feed.ps1` он не
блокирует и может идти одновременно с ним — это осознанное ограничение
(P4.019). Внутри `ui.py` диалог и фоновые задачи очереди (`/api/run`,
`/api/archive/save` с `run: true`, `/api/round/prompt|run|next` с `run`,
`/api/round/auto`, `/api/save` с `run: true`) взаимно исключаются: пока идёт диалог, запуск
задачи очереди получает 409 «идёт диалог…» (слот не резервируется, копия
`inbox\` не создаётся — AQ-037, архивная копия остаётся), а пока идёт задача
очереди, в `JOB_QUEUE` есть ожидающие или активна резервация `JOB_RESERVED`,
`POST /api/dialog/start` получает 409 «Идёт задача очереди…»; порядок локов
всегда `JOB_LOCK` → `DIALOG_LOCK`, а `/api/job` и `/api/health` читают
`dialog_is_running()` под `JOB_LOCK` (AQ-038). На `/queue` и в `/api/job`
видно `dialog_running` (индикатор `#dlg-state`, опрос `/api/job` каждые 3 с),
а в `/api/dialog` — `running` (P4.032). Экран архива показывает ход диалога
через `GET /api/dialog?since=<уже отрисовано>` и дописывает только новые ходы
в `<pre>` инкрементально, не перерисовывая историю целиком (P4.031). Кнопки
«Скачать .md»/«Скачать .txt» формируют транскрипт целиком на клиенте
(`Blob` + `URL.createObjectURL` + `<a download>`), ничего не отправляя на
сервер и не записывая в `ROOT` (P4.022). Если в памяти клиента уже есть
история диалога, повторный «Старт диалога» сначала спрашивает `confirm()`,
так как новый старт обнуляет историю на сервере (P4.033). Запуск из консоли:
`python round.py --root <корень> dialog --question "…" [--max-turns N]
[--order google,deepseek,mimo,ollama] [--models google=…,deepseek=…]
[--include-context] [--timeout 1800] [--json]` — ждёт завершения и
печатает транскрипт (пропуски — строкой `ПРОПУЩЕНО:`, ходы без маркера — с
пометкой `[нет маркера ===STATUS===]`).

**Прямой CDP-транспорт хода google (`DIALOG_GOOGLE_CDP_URL`).** Если задана
переменная окружения `DIALOG_GOOGLE_CDP_URL` (например,
`http://127.0.0.1:9222`), ход `google` в `dialog_turn()` идёт не через
`opencode run --agent google-ai`, а напрямую в отдельном Chrome по Chrome
DevTools Protocol: Python (только stdlib — минимальный клиент RFC 6455 поверх
`socket`) сам открывает страницу Google AI Mode, ждёт стабилизации текста и
кладёт очищенный ответ в историю `DIALOG`. Ни `.prompt`/`.txt` в `ROOT`, ни
облачной квоты, ни tool calling для этого хода не нужно; при пустой переменной
сохраняется прежний путь через `opencode run --agent google-ai`.
Отдельный профиль Chrome с отладочным портом запускается один раз (и при
необходимости в нём входят в Google):
`chrome.exe --remote-debugging-port=9222 --user-data-dir="%TEMP%\chrome-aimode"`
(это делает `start.cmd`; `start-ui.cmd` Chrome не поднимает).
Вопрос для CDP-хода формирует `dialog_google_cdp_query()` (AQ-016): к тексту
`question` добавляется краткая сводка последних двух успешных ходов
(`label: первая строка текста[:180]`, без файлов и контекста проекта в URL);
если запрос длиннее 1000 символов, он усекается, а пометка
`[усечено до 1000 симв. для URL Google AI Mode]` попадает в `error` хода и
в лог; в `--- prompt ---` лога пишется фактически отправленный текст, а не
шаблон `dialog_prompt()`. `dialog_clean_text("google", …)` (AQ-011)
отбрасывает эхо-строку `Ответ в режиме ИИ, исходный запрос: …`, маркеры
`[Начало выделения]`/`[Конец выделения]` и хвостовой блок
`Источники`/`Sources` (хвост отсекается только при наличии содержательного
текста выше, чтобы не срезать ответ целиком); строки `Ещё <N>` в тексте
больше не фильтруются, чтобы не удалять содержательный ответ вида «Ещё 2»
(AQ-031). Служебные элементы Google (подписи «Ещё N»/«More N» с
`aria-hidden="true"` на любой глубине, в том числе с вложенными тегами;
кнопки «Показать все»/«Свернуть»/«Show all»/«Collapse», включая
`role="button"`; панель карточек источников `.eFSEae`/`ul.hJYS7c`)
вырезаются в `Runtime.evaluate` на уровне DOM перед чтением `innerText`
контейнера ответа; вложенные кандидаты исключаются, а после чтения DOM
восстанавливается в исходном порядке с учётом соседних удалённых узлов
(AQ-033). Готовность ответа в `dialog_google_cdp_turn()`
проверяется по уже очищенному тексту (>= 20 символов), чтобы эхо-шапка
запроса не засчиталась за ответ.
Ограничения: `DIALOG_GOOGLE_CDP_URL` принимается только loopback —
`http://127.0.0.1:<port>` или `http://localhost:<port>` (внешние хосты,
`https`, не-http схемы, путь/query/fragment отклоняются до сетевого запроса);
целевой URL строится из текста темы `question` (в диалоге до 1000 символов;
в авто-этапах раунда — до 4000 символов без молчаливой обрезки; содержимое
файлов и базы знаний в URL не кладётся) и базы `DIALOG_GOOGLE_SEARCH_BASE` (по
умолчанию `https://www.google.com/search`, `?q=<encoded question>&udm=50`);
при стандартной базе разрешены только `https://www.google.com/*` и
`https://*.google.com/*`, а `file://`, `chrome://` и чужие домены запрещены.
Клиент делает `PUT /json/new?<encoded target>` (fallback на `GET` для старых
Chrome), подключается к `webSocketDebuggerUrl` (тоже только loopback), раз в
0.5 с в пределах таймаута вызывает `Runtime.evaluate` с
`returnByValue: true` (`location.href`, `document.body.innerText` и текст
контейнера ответа `#aim-chrome-initial-inline-async-container`), при
признаках капчи/согласия (`/sorry/`, `unusual traffic`, `recaptcha`,
`Before you continue`, «Прежде чем перейти») сразу возвращает ошибку «Google
запросил капчу или подтверждение согласия», ждёт непустой текст контейнера
ответа длиной >= 20 символов, совпавший в двух замерах подряд с интервалом
>= 3.0 с (`DIALOG_GOOGLE_STABLE_SEC`, AQ-031: между вступлением и
потоковым ответом AI Mode бывает пауза до ~2 с), и чистит его через
`dialog_clean_text("google", raw_text)`; пустой
остаток — ошибка хода. Готовность определяется именно по контейнеру ответа:
на живом Chrome 159 шапка/меню Google (`body.innerText`) стабилизируются
раньше самого ответа AI Mode.
Созданная вкладка всегда закрывается в `finally` через
`<cdp_base>/json/close/<id>`. Лог хода пишется штатно в `DIALOG_LOG_DIR` с
`agent: chrome-cdp`, `model: <cdp_base>` и `exit_code: 0` или `cdp_error`; при
сбое хода `google` (включая капчу) запись в диалоге получает `skipped: true`,
и диалог продолжается к следующему участнику (P4.024). Живой прогон 26.12.2026
на Chrome 159 (`--remote-debugging-port=9222`, профиль
`%TEMP%\chrome-aimode`, `DIALOG_GOOGLE_CDP_URL=http://127.0.0.1:9222`):
`round.py dialog --order google,ollama --max-turns 2 --json` завершился с
exit 0, `history[0]` (`agent: chrome-cdp`, `model: http://127.0.0.1:9222`,
`ok: true`) содержит реальный ответ Google AI Mode, `history[1]` —
`ollama/qwen2.5-coder:14b`; в `ROOT` новых `.txt`/`.prompt` не появилось.
P4.016/P4.017 закрыты 26.12.2026 (счётчик `0 / 70`, коммит `aa6d056`):
живой CDP-прогон Chrome 159 и сценарий 36 `test-ui.py` (локальный mock CDP
без интернета и без реального Chrome) подтвердили нормальный ответ,
готовность по контейнеру при уже стабилизировавшейся шапке, капчу с
`skipped: true` и продолжением диалога, закрытие вкладки, лог и отказ
не-loopback URL до сети. Фильтр `dialog_clean_text("google", …)` (AQ-011)
дополнен отсечкой эхо-шапки «Ответ в режиме ИИ, исходный запрос: …»,
маркеров «[Начало выделения]»/«[Конец выделения]» и хвоста
«Источники»/«Sources»; регулярка «Ещё <N>» удалена (AQ-031), а служебные
элементы Google вырезаются из DOM. Живой прогон 28.12.2026 на Chrome
159.0.8154.113: `doctor.cmd` — CDP `http://127.0.0.1:9222` `[OK]` (общий
`[FAIL] opencode not found in PATH` не помешал CDP-ходу); `round.py dialog
--order google --max-turns 1` на вопросе про строку «Ещё 2» дал в свежем
`*_t01_google.log` секцию `--- output ---` с обеими строками («Ещё 2» и
«Проверка фильтра AQ-031»); полный очищенный ответ на промт раунда 2
(7 475 символов после стабилизации 3.0 с, без панели источников) сохранён
через `POST /api/round/prompt` с `overwrite: true` в
`Анализ\261226\Проекты\Ai queue\Промты гугл\2\2.txt` (7 476 символов с
переводом строки, эхо-шапки и карточек источников нет); AQ-031 закрыт (на
тот момент 489 проверок, `0 / 94`), затем по срезу `7.txt` закрыты
AQ-033–AQ-035, а по срезу `8.txt` — AQ-036–AQ-038 (монотонный `job_id`,
резервация слота до записи в `inbox\`, атомарный снимок `dialog_running`
под `JOB_LOCK`): `test-ui.py` — 510 проверок, `check.cmd` — exit 0, счётчик
`0 / 100`.

## Модель угроз и приватность

- **Loopback-сервер `ui.py` без аутентификации (P4.014).** Интерфейс слушает
  только `127.0.0.1:8765`; входа по логину, токена и TLS нет. Защита от атак
  из браузера — проверки `Host`, `Origin`, `Sec-Fetch-Site`, JSON-only
  `Content-Type`, заголовки CSP/`nosniff` — не является аутентификацией:
  любой локальный процесс или пользователь с доступом к loopback может
  вызывать API (читать архив и `state.tsv`, писать в очередь, запускать
  `feed.ps1` и диалог). Не публикуйте порт в LAN/интернет и не делайте
  проброс портов; на многопользовательской машине нужен внешний прокси с
  аутентификацией или отдельная учётная запись/изоляция.
- **Ключи и `.env`.** В `opencode.jsonc` обоим агентам запрещено читать
  `*.env` и `*.env.*`; `google-ai` вообще лишён файловых инструментов.
  Ключи провайдеров хранятся в профиле OpenCode вне репозитория и в снимок
  не входят.
- **Неофициальные веб-прокси и несколько облаков (P4.027).** Неофициальные
  веб-прокси (`qwen-web-proxy`, `web-to-api` и аналоги), превращающие
  веб-чат в API, могут нарушать правила обслуживания, работать нестабильно и
  получают весь отправляемый им текст; не пропускайте через них приватный код
  и ключи. Отправка кода в несколько облачных моделей (совещание
  Google AI Mode ↔ deepseek ↔ mimo) расширяет утечку: каждый провайдер
  получает свой контекст, а хранение и обучение зависят от его правил.
  Секреты в промты не передавайте; для чувствительных задач используйте
  локальную модель: запасной участник `ollama` (`opencode run --model
  ollama/…` через локальный Ollama) подключается только явным `order`/
  `--order` и без настроенного провайдера не работает (P4.028), а
  `includeContext`/`--include-context` отправляет список файлов проекта и
  `git status --short` **всем** участникам, включая облачных — включайте его
  осознанно (P4.025).
- **Эксфильтрация через браузер.** `google-ai` изолирован от `mcp-kb` и
  файлов, а его `system`-промт запрещает класть содержимое базы/файлов в URL
  и поисковые запросы и открывать `file://`, `chrome://`, `localhost`,
  `127.0.0.1` и чужие сайты. У инструмента `browser` нет per-URL разрешений,
  поэтому ограничения навигации держатся на инструкции и отдельном профиле
  браузера; prompt injection со страницы остаётся остаточным риском. Ответы
  Google считаются внешними: `agent-prompt.txt` требует проверки и пометок
  «не проверено»/«теория».

## Ведение документации

Правило: один источник правды без дублей.

- Правила и команды — в `README.md` (этот файл).
- Открытые задачи по скрипту — в `Что доделать.txt`.
- Закрытые факты с доказательством — в `Что сделано.txt`.
- Статусы прогона входных `.txt` — только в `state.tsv`; каждый входной файл
  не дублируется в бэклоге и журнале.

Формат бэклога: `- [ ] P1.001 — <короткая задача> | доказательство: <команда или файл>`.
В шапке `Что доделать.txt` — дата среза и счётчик `открыто / закрыто`; закрытые
пункты в бэклоге не копятся. Формат журнала: `ДД.ММ.ГГГГ — ID — короткий факт (доказательство)`.

Ритуал закрытия пункта:

1. Сначала зелёная проверка: `check.cmd` (единая команда: `test-feed.ps1`,
   `py_compile ui.py round.py test-ui.py`, `test-ui.py` — HTTP-проверки без
   вызова LLM с кодами 200/202/400/403/404/409/413/415/500 и `/api/job`,
   снимок `--check`; временные артефакты удаляются, рабочий `state.tsv`
   не затрагивается).
2. Затем перенос пункта из `Что доделать.txt` в верх `Что сделано.txt` с датой,
   ID, фактическим выводом команды и проверкой.
3. Пункт удаляется из `Что доделать.txt` целиком, счётчик в его шапке пересчитывается.
4. Критерии приёмки не пишутся в прошедшем времени до реального выполнения
   и вывода команды (урок инцидента AG-2026-003).
