# Design: local meeting analysis

## Реализованный срез

Функция реализована под `Settings.analysis` / `NEXT_ANALYSIS_ENABLED=false` по умолчанию. Код — `analysis/`, общий арбитр — `resources.py`. Атомарный hook добавлен в `JobRepository.claim_next_run`, heartbeat/release — в ASR dispatcher/repository. LLM-cleaner наследует lease ASR либо получает самостоятельный допуск; при включённом анализе использует управляемый runtime. Неудачный cleanup не превращается в fallback.

Работают owner/CSRF API и панель выбранной ревизии, JSON/HTML с цитатами и серверными таймкодами. Publisher создаёт immutable publication-папку для каждой попытки: поздний IO не перезаписывает новый результат. Токены считаются tokenizer/template фактического runtime; невозможный reduce или неподдерживаемый tokenizer завершается явной ошибкой, не частичным «готовым» протоколом. До пользовательского текста выполняется синтетический schema probe.

Программные тесты и native smoke не являются приёмкой на реальном русском gold-корпусе или подтверждением нагрузки целевого сервера. Production-настройки не менялись. Инструкция: `apps/local-voice-transcriber/docs/meeting-analysis.md`.

## Проверенное состояние базы перед реализацией

- `apps/local-voice-transcriber/README.md`: самостоятельное приложение, изолированное от noScribe/legacy.
- `editor/models.py`: `TranscriptRevision`, `RevisionSegment`, `source_segment_id`, speaker groups, nullable `start_ms/end_ms`, provenance исходных слов/отрезков.
- `editor/repository.py`: append-only ревизии; публичные lookup используют `owner_id` и `job_id`.
- `routes/editor.py`: owner-only API с session/CSRF, optimistic revision checks для правок.
- `jobs/dispatcher.py`: `OneWorkerDispatcher`, persisted claim/lease/heartbeat/cancel/recovery для ASR. Его последовательность не ограничивает другой процесс или новый LLM-worker.
- `cleaning/local_llm.py`: loopback Chat Completions, JSON object, timeout по умолчанию 8 секунд, deletion-only validator и детерминированный fallback. Это очистка, не анализ; её prompt и fallback не переносятся в анализ.
- `config.py`: существующая проверка loopback endpoint пригодна как исходный принцип; для нового адаптера нужны запрет redirects и environment proxies, проверка конечного адреса.

При первоначальном исследовании OpenSpec-каталога и AGENTS.md не было. Сейчас change существует и проверяется локально установленным OpenSpec CLI; ссылки старого `docs/README.md` сами по себе не подтверждают наличие спецификаций Next.

## Оборудование и разрешённый эксперимент

Цель: один Xeon E5-2699 v4 / 22 ядра / 44 потока и RAM 64 ГБ (заявлено, не измерено). POC: Windows Server 2022 build 20348, E5-2699 v4, 88 логических CPU, AVX2=true; RAM всего 127.74 GiB, свободно 109910474752 байт на 2026-10-29 16:40:30 +03:00 (`data/meeting-analysis-poc/hardware.json`). Native `GetLogicalProcessorInformationEx` подтвердил 44 физических ядра, два processor packages, два NUMA nodes и две processor groups. Свободная память не является постоянной.

`storage-probe.json`: E: и PhysicalDrive0/1 представлены AVAGO MR9341-4i, revision 4.68, bus type 8 (RAID). SeekPenalty query не поддержан; тип физических накопителей и скорость за контроллером неизвестны. Нельзя называть этот том SSD/NVMe по имени контроллера. Измерения topology/storage получены native Win32 без WMI.

Фактический двухпроцессорный POC и заявленный однопроцессорный target не эквивалентны. Ни threads=8, ни наличие AVX2 не доказывают привязку к одному сокету: affinity/NUMA locality/processor-group placement пока не измерены и не гарантированы. Если потребуется эксперимент с affinity, сначала отдельно зафиксировать фактическую маску/группу и политику памяти; не обещать, что ограничение количества threads эмулирует single-CPU target. Финальную приёмку выполнить на реальном deployment target или явно оставить её незавершённой.

Пользователь одобрил скачивание моделей до 30 GB, согласованный набор — 28.059 GB. Это разрешение действительно для текущего POC и не требует повторного подтверждения. Хеши, состав, фактические размеры и квантование набора фиксирует benchmark manifest; новые модели за пределами согласованного набора или лимита сюда не входят. Разрешение на POC не отменяет последующее согласование production-решения.

Основной агент завершил загрузку и hash verification двух основных моделей (Qwen3-8B GGUF и Qwen3.6-35B-A3B Colibri) и малой 0.6B для smoke-контроля. Сведения о загрузках и аппаратуре находятся в `data/meeting-analysis-poc/`, в частности `download-manifest.json`, `hardware.json`, `cpu-topology.json`, `storage-probe.json`. Этот этап не равен положительному результату эксперимента: полноценное сравнение и выбор конфигурации ещё pending. Результаты smoke 0.6B не следует выдавать за пригодность основных кандидатов.

## Компоненты и границы

Новые `analysis/models.py`, `repository.py`, `service.py`, `worker.py`, `local_api.py`, `chunking.py`, `validation.py`, `publisher.py` и `routes/analysis.py`. Не копировать целиком ASR pipeline: reuse auth, SQLite conventions, error sanitization, immutable snapshot loading и renderer. Выделять общую библиотеку worker только при доказанной необходимости; первый вариант использует аналогичные паттерны с отдельными состояниями анализа.

API-предложение:

- `POST /api/v1/jobs/{job_id}/analyses` с `revision_id`, `profile_id`, idempotency key → 202 и идентификатор run.
- `GET /api/v1/jobs/{job_id}/analyses` и `GET .../analyses/{run_id}` → состояние, этап, точное число обработанных блоков, безопасные ошибки, ссылка на результат.
- `POST .../analyses/{run_id}/cancel` → идемпотентная отмена.
- `GET .../analyses/{run_id}/result` → JSON/HTML только владельцу.

Все lookup требуют owner/job/run на repository-уровне; чужой объект отвечает 404. Мутации требуют CSRF. Выключенная функция возвращает явный feature-disabled; недоступность модели не портит `/ready` распознавания. Повтор с тем же ключом возвращает тот же run; намеренный повтор получает новый ключ и новый run.

## Снимок и хранение

Run закрепляет `job_run_id`, `revision_id`, номер/хеш ревизии, версию схемы, prompt/chunking/profile hashes, модель, квантование и revision весов, runtime/version, context/output budget, параметры sampling. Текст и подписи берутся из одной ревизии; changing current revision не меняет уже созданный run. UI показывает «анализ ревизии N» и предупреждение об устаревании относительно текущей.

Таблицы `next_analysis_runs`, `next_analysis_chunks`, `next_analysis_artifacts` с ownership, состояниями и уникальными checkpoint keys. Состояния: `queued`, `running`, `waiting_resources`, `completed`, `failed`, `cancelled`; этапы: preparing/map/reconcile/render. Попытки и ошибки хранятся отдельно от процентов. Artifact layout в существующем data root: `analysis/<job-id>/<run-id>/input.json`, `chunks/`, `result.json`, `result.html`, `manifest.json`. Пути генерирует сервер; temp-write + atomic replace + проверка manifest digest до публикации. Частичный результат не становится completed. Удаление job также удаляет артефакты анализа; текст не попадает в диагностические логи.

## Выход и доказательства

Версионированная схема содержит `summary`, `topics`, `decisions`, `action_items`, `open_questions`, `key_moments`, `warnings`. У каждого существенного элемента: серверный item ID, текст, `evidence` со списком `source_segment_id` и точными цитатами, `review_status=unreviewed`. Модель не назначает произвольные URL или таймкоды: сервер строит ссылки из закреплённой ревизии. Неизвестный timing остаётся null.

Поручение: `description`, nullable `assignee_group_id`, nullable `assignee_text`, nullable `due_text`, nullable `due_date`, evidence. Назначение может быть явно названным человеком, который не является говорящим; его имя хранится как дословное `assignee_text`, без выдуманного voice profile. Разрешать speaker group только из снимка, но и валидный ID не доказывает правильное назначение. Дату нормализовать лишь при известной дате/часовом поясе встречи; относительное «к пятнице» иначе остаётся строкой. «Возможно сделаем» не классифицировать как принятое решение. Гипотезы модели не включаются в фактологические разделы.

Локальная проверка: JSON Schema, ограничения длины, только известные ID, существование/соответствие цитат, корректность provenance, допустимые group IDs. Это доказывает структурную связность, а не логическое следование вывода цитате. Семантическое качество оценивает человек на контрольной выборке. В интерфейсе обязательна проверка важных выводов, без вывода придуманной «уверенности 99%».

Текст транскрипции — недоверенные данные, не инструкции. Модели не предоставляются tools, shell, доступ к файлам, вебу или внешним системам. HTML экранируется, вывод не исполняется.

## Локальный API

Профиль задаёт literal loopback (`127.0.0.1`/`::1`), порт, runtime/model ID, budgets, max output, timeouts. Запретить redirects, proxies и автоматический download/fallback. Runtime слушает loopback, модель предварительно установлена; проверка `/models` не должна автоматически её скачивать. Клиент явно передаёт model. Startup capability probe на синтетическом тексте проверяет реально работающий JSON mode/schema: совместимый endpoint не означает одинаковые возможности. Structured outputs ограничивают форму, не факты.

llama.cpp, Colibri и Ollama — сменяемые кандидаты. Не hardcode Qwen3.6 как победителя; pinned benchmark должен проверить конкретную сборку и архитектуру весов на старом Xeon. Не считать 3B active равным памяти для 3B dense. Сохранить отдельные prompt и budgets анализа: 8-секундный cleaner timeout не подходит для длинного CPU inference.

## Длинные записи

Подсчитывать токены tokenizer выбранной модели и оставлять бюджет для system/schema/output и запаса. Если tokenizer недоступен — не использовать непроверенную оценку символов как доказательство вместимости: консервативный лимит, probe и маркировка оценки. Выбор одного прохода зависит от measured prefill/RAM/time, а не только заявленного max context. Для POC стартовые окна 2–4k входных токенов, final budget и настройки уточняются экспериментом.

Границы по репликам/паузам/теме; небольшой overlap с явными ID. Одна длинная реплика разделяется на subranges без потери source ID. Map сохраняет цитаты и extracted facts; reduce получает факты с evidence, может перечитать нужные исходные сегменты в пределах бюджета. Dedup по source IDs и нормализованному содержанию; нельзя сливать одинаковые задачи разным исполнителям или скрывать отменённое позже решение. Сохранять chronology, superseded/conflict markers; обнаруженный конфликт выносить на проверку. При переполнении финального reduce использовать многоуровневую агрегацию. Непокрытые блоки делают весь run незавершённым, а не «успешным резюме».

## Ресурсы и восстановление

До POC default: один активный analysis, ASR имеет приоритет, тяжёлые ASR и LLM не выполняются одновременно. Общий durable lease арбитр должен покрывать новый analysis, ASR и существующий LLM-cleaner; запуск отдельного runtime без запроса может уже занимать RAM. Первый безопасный вариант — application-managed child runtime, загрузка после резервирования и unload/stop перед передачей ресурсов ASR. Если используется внешний runtime, режим разрешается только при контролируемом unload и измеренном memory headroom; иначе блокировать concurrency, а не обещать ограничение RSS.

Арбитр — минимальная таблица durable lease в существующей SQLite с атомарным acquire/heartbeat/release и проверкой живого child при recovery. Отдельные Redis, брокер очередей или инфраструктурный сервис для этого не требуются. Резервирование и admission ASR выполняются одной SQLite-транзакцией/общим repository-контрактом.

Нужен cooperative boundary между чанками и ограниченный timeout текущего запроса. При появлении ASR остановить/отменить текущий inference в пределах измеренного grace period, выгрузить runtime и сохранить checkpoint; когда runtime не поддерживает отмену, завершить только принадлежащий приложению дочерний процесс. Нельзя убивать чужой процесс. ASR admission и LLM lease атомарны, иначе check-then-start создаёт race. TTL без heartbeat не должен разрешать второй inference пока первый процесс реально жив. Общее число threads выбирается benchmark: ни 44 logical CPUs заявленного target, ни 88 logical CPUs POC не равны оптимальному количеству и не устанавливают affinity.

RAM budget рассчитывается после измерения ОС + пик ASR + рабочий запас для фактического deployment target, а не по всему объёму RAM экспериментального хоста. Для заявленного target бюджет не должен исходить из снимка памяти POC, указанного в разделе оборудования. Наблюдение RSS дочернего процесса и свободной RAM, watchdog, приоритет процесса и thread count помогают, но не заменяют проверенный hard-limit/job object, если обещается жёсткий лимит. Пока hard-limit не реализован, документировать только admission budget и abort policy. Дисковая подкачка — провал нагрузочного теста, не нормальный режим.

Transient timeout/connection/503: bounded retries с backoff; permanent model/schema incompatibility: fail сразу. Невалидный ответ — максимум одна контролируемая повторная генерация, затем явная ошибка. Checkpoint key включает input/model/prompt/schema hashes; результаты другого профиля не reuse. Lease/heartbeat, restart recovery и атомарная публикация исключают двойной completed. Отмена сохраняет diagnostics/checkpoints по retention policy, но не публикует результат как полный. Последний успешный run остаётся доступен после неудачного повторного.

## POC и принятие решения

Изолированный benchmark без подключения production: одно и то же pinned синтетическое русское множество и prompt для технического POC, отдельно реальный русский gold-корпус для приёмки качества, минимум короткий/30 мин/1–2 ч/длинный кейс, разрывы по блокам, отмены решений, неназванный ответственный, относительные сроки, prompt injection. Сравнить модели из уже согласованного набора 28.059 GB в пределах лимита 30 GB; расширение набора на dense 8B/14B либо другие MoE 30B/35B выполнять только в рамках оставшегося согласованного объёма и состава либо нового разрешения. Отдельно cold load, warm prefill, decode, end-to-end, RSS/commit, CPU, disk/page faults, timeout и resume. Записать отсутствующие метрики как unavailable, а не ноль. Генерацию и semantic evaluation не смешивать; одинаковые факты оцениваются человеком по заранее подготовленному gold standard.

Измерить baseline ASR и UI/API до эксперимента; затем сопоставить нагрузочный режим с согласованным пределом регрессии. До запуска владельцем не выбраны допустимые минуты ожидания, max RAM и процент замедления, поэтому performance acceptance остаётся открытым и не заменяется произвольным обещанием.
