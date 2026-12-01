# Локальный AI-анализ транскрибаций: исследование и POC

Дата: 29 октября 2026. Статус: исследование и ограниченный POC завершены; промышленная приёмка не пройдена. Короткие тесты и identical repeat MoE завершены, длинный запрос 8B остановлен после клиентского таймаута 900 секунд. Production-код, ASR, диаризация, embeddings и пользовательские записи этим POC не менялись.

## Вывод и решение

**Техническая гипотеза частично подтверждена:** без GPU, платных API и облачной LLM локально запускаются Qwen3-8B и Qwen3.6-35B-A3B, принимают русские реплики со speaker/segment IDs и возвращают разбор решений и поручений. Это уже реальные запуски, а не оценка по размеру модели. **Готовность к промышленной интеграции не подтверждена.**

- **GO для следующего ограниченного POC:** Qwen3-8B Q4_K_M / llama.cpp. Два коротких запроса заняли около 68–70 секунд, дали чистый JSON и читаемый русский текст. Но найдены одно лишнее inferred-поручение и один пропуск task; длинный whole-document запрос не вернул ответ за 15 минут. Следующий этап — более строгий extraction contract и сравнение whole-document с обработкой блоками, без обещания ускорения. Semantic acceptance не пройдена.
- **NO-GO для Colibri v2.0.0/Qwen as-is в production:** оба structured-output режима отвечают HTTP 400; prompt-only даёт JSON, но русские окончания повреждены U+FFFD (9 и 7 символов), второй ответ обёрнут markdown. Первый короткий запрос занял 507.5 секунды, идентичный повтор — 83.4 секунды. Найден воспроизводимый дефект UTF-8 в зависимости; нужны его исправление, явный контракт формата и повторная проверка русского текста.
- **NO-GO для 0.6B как анализатора встреч:** полезна для smoke-теста, но выдумывает исполнителя/срок, превращает несогласованные вопросы в задачи и пропускает решения.
- **NO-GO для автоматического создания реальных поручений:** все результаты пока черновики с ручной проверкой. Ни одна конфигурация не прошла полный приёмочный корпус и испытание влияния на ASR.

Это сравнение готовых конфигураций **model + quantization + engine + JSON mode**, не чистое сравнение скорости движков. Ollama не запускалась; её удобство API не доказывает преимущество CPU-производительности.

## Что имеется в проекте

Цель интеграции — самостоятельное `apps/local-voice-transcriber` (Transcription Next), не старый `src/transcription_service` с noScribe. Next уже хранит append-only ревизии, source segment IDs, nullable таймкоды и группы говорящих; owner-scoped repository и очередь с lease/heartbeat/cancel/recovery позволяют добавить отдельный этап без перезаписи исходника.

В `cleaning/local_llm.py` уже есть необязательный loopback llama.cpp-клиент. Это deletion-only очиститель с отдельным валидатором и коротким timeout, а не анализатор встреч. Его нельзя просто направить в Colibri: он всегда передаёт `response_format=json_object`, что проверенная Qwen-сборка Colibri отвергает. Анализ должен быть отдельным доменом по конкретной сохранённой ревизии.

## Фактический хост и артефакты

| Параметр | Измерено в POC |
|---|---|
| ОС | Windows Server 2022, build 20348 |
| CPU | Registry: Intel Xeon E5-2699 v4; AVX2 поддерживается ОС |
| Топология | Native GetLogicalProcessorInformationEx: 44 физических ядра, 88 logical CPU, 2 processor packages, 2 NUMA nodes, 2 processor groups |
| RAM | 137155059712 bytes = 127.74 GiB; свободная память меняется по timestamp |
| Накопитель E: | AVAGO MR9341-4i, bus type 8 RAID; SeekPenalty query unsupported, физический HDD/SSD/NVMe неизвестен |
| Параллелизм | CPU-only, 8 threads, 1 slot, loopback endpoints; affinity/NUMA placement не измерены |

Исходное задание описывает **один CPU / 22 ядра / 44 потока / 64 ГБ**. Это не измеренный dual-CPU/128-GB POC-host: результаты нельзя автоматически переносить на него. Ограничение 8 threads не гарантирует один сокет или локальное размещение RAM и не эмулирует исходный сервер.

Доказательства: `data/meeting-analysis-poc/hardware.json`, `cpu-topology.json`, `storage-probe.json`. WMI/CIM недоступны; сведения получены registry/native Win32.

После разрешения пользователя на загрузку до 30 GB подготовлены две основные модели суммарно 28,059,032,243 bytes: официальный Qwen3-8B Q4_K_M GGUF (5,027,783,488 bytes) и сторонний Colibri int4-gs64 Qwen3.6-35B-A3B (23,031,248,755 bytes с файлами конфигурации). Проверены SHA256 8B и 41 весового файла MoE/tokenizer; ограничения проверки служебных файлов описаны в [исследовании runtime](colibri-runtime-research.md). 0.6B использована как отдельный контроль. Артефакты: `download-manifest.json`, `small8-range-result.json`, `qwen36-metadata.json`, `qwen36-download-result.json`.

Colibri — v2.0.0 Windows x86_64; Qwen3.6 weights revision `c619aa594ad1e70af82168fb6b4878427896e21c`. Qwen3-8B GGUF revision `7c41481f57cb95916b40956ab2f0b139b296d974`, SHA256 `d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785`. llama.cpp — release **b11982**, version **0.8.0-dev**, commit **8a199ad31**, Clang 20.1.8 / Windows x86_64. Версии, SHA256 архивов и параметры записаны в `data/meeting-analysis-poc/runtime-manifest.json`.

## Протокол и реальные измерения

Использован stdlib-only harness `scripts/benchmark-meeting-analysis.py`: только синтетические русские fixtures, без пользовательских записей и изменения SQLite. Literal loopback, proxy/redirects отключены, temperature 0, max output 2048, no-thinking requested. Первые два кейса содержат по пять реплик: решения против предложений, неизвестных исполнителей/сроки, спорные суммы и вредную инструкцию внутри цитируемого текста.

Длинный fixture — 90 реплик, 4794 слова / 33372 символа на синтетической 30-минутной шкале, с отменой раннего решения в конце. Это не реальная получасовая аудиозапись. Полный протокол и независимые смысловые аудиты — [meeting-analysis-benchmark.md](meeting-analysis-benchmark.md).

| Конфигурация | JSON mode / context | Выпуск, с | Неоднозначность, с | Механические checks | Состояние качества |
|---|---|---:|---:|---|---|
| Qwen3-0.6B Q8_0 / llama.cpp | schema / 16k | 12.8953 | 11.7505 | 1/5; 3/5 | Невыдумывание провалено: owner и deadline=`47000` из end_ms |
| Qwen3-8B Q4_K_M / llama.cpp | schema / 32k | 70.1018 | 67.6480 | 4/5; 4/5 | Чистый JSON, IDs валидны; U+FFFD 0/0; одна лишняя и одна отсутствующая task |
| Qwen3.6-35B-A3B int4-gs64 / Colibri | prompt-only / 32k, cache 256/layer | 507.5001 | 124.5279 | 3/5; 5/5 | IDs валидны; U+FFFD 9/7; второй ответ markdown, первый неполон по task-категории |
| Та же MoE / тот же процесс, повтор «Выпуск» | Тот же prompt-only профиль | 83.4020 | — | 3/5 | Ответ совпал с первым, включая U+FFFD; ускорение не исправило качество |

`4/5` не означает точность 80%: checks включают отсутствие запрещённых фактов, точное сравнение срока и наличие источника; не штрафуют все лишние утверждения. Все raw результаты содержат `accepted=null`, semantic acceptance остаётся ручной. Положительный check «нашёлся хотя бы один правильный пункт» дополнен negative invariants по каждому размеченному поручению, чтобы правильный дубль не скрывал ошибочный. Отсутствующая task требует positive recall-like check; одни negative invariants проходят для неё вакуумно.

8B server timings: prefill **39.186 / 39.015 tok/s**, decode **8.348 / 8.301 tok/s**; второй запрос использовал 137 cached prompt tokens. Input/output: 919/390 и 941/390. Эти значения прислал llama.cpp; не вычислены делением токенов на wall time. Colibri timings отсутствуют, поэтому отдельные prefill/decode/TTFT для него **не измерены**. Его input/output — 871/317 и 894/451. Различие количества токенов также отражает разные tokenizer/templates/режимы.

По логу Colibri resident load занял **72.3 с**, RSS после load — **4.83 GB** (единица автора лога); gateway с cache=256 не предзагружает всех CPU-экспертов. llama.cpp 8B сообщил model-loaded/listening примерно на **14.17 с** внутренней шкалы лога; это логовая отметка, не унифицированный cold-start benchmark обоих runtime. Холодный файловый кеш ОС не сбрасывался. Первый и второй short — разные тексты на одном процессе, поэтому сами по себе 507.5 → 124.5 с ещё не cold/warm A/B. Отдельный identical repeat ниже сравнивает один и тот же short.

### RAM и CPU: наблюдаемый интервал, не отдельный запрос

Отдельный [`monitor-meeting-analysis.py`](../scripts/monitor-meeting-analysis.py) через GetProcessMemoryInfo/GetProcessTimes/GlobalMemoryStatusEx пишет JSONL раз в секунду без WMI/psutil. Ниже финальные 1987 samples для PID 5340 (8B) и 1121 samples для PID 34020 (Colibri). Это интервалы **всего процесса** с ожиданием/несколькими запросами, не peak каждого short. Источники — `8b-monitor.samples.jsonl`, `colibri-monitor.samples.jsonl` и финальные `8b-monitor.json`, `colibri-monitor.json`.

| Runtime PID | Интервал snapshot, UTC | Max sampled working set, GiB | Max sampled private commit, GiB | Суммарное CPU time между краями, с |
|---|---|---:|---:|---:|
| llama.cpp 8B / 5340 | 13:52:11–14:25:17 | 12.542 | 8.295 | 8331.59 |
| Colibri Qwen / 34020 | 13:50:40–14:09:20 | 19.616 | 19.724 | 1411.52 |

GiB = bytes/2^30. Sampled working set может пропустить краткий пик, lifetime PeakWorkingSet включает время до начала мониторинга. Private/PagefileUsage — commit accounting, а не физические bytes swap. CPU seconds суммируют threads и не равны wall seconds или проценту общей загрузки машины. Значения системной RAM включают прочие процессы; в части опытов оба runtime оставались резидентны, поэтому их нельзя выдавать за безопасный последовательный production memory budget. Inference-запросы выполнялись последовательно; перед long 8B Colibri остановлен.

### Длинный вход и повторы

- **0.6B / 16k:** 348.8085 с, 15826 входных + 558 выходных = 16384 токена, `finish_reason=length`, оборванный JSON. Конкретный context budget не оставил запрошенные 2048 токенов ответа. Это ошибка бюджета опыта, не доказательство нативного предела модели. В сохранившейся части фоновые наблюдения ошибочно попали в decisions.
- **MoE identical repeat:** завершён, `results-moe-repeat.json`, **83.4020 с** против 507.5001 с первого запроса: **6.085× end-to-end** ускорение. Совпали fixture ID, request size, число сегментов/символов, max_tokens, input/output 871/317 и текст ответа; параметры и fixture не менялись. Общий fixture_sha256 файлов отчёта разный, поскольку первый отчёт включает два кейса, repeat — один; это не доказательство изменения выбранного кейса. Первый запуск не был подтверждённо disk-cold. Повтор использует уже прогретый процесс и потенциально expert/KV/prefix/OS caches, поэтому нельзя приписывать всё ускорение только диску либо только MoE. Итоговый ответ идентичен, включая 9 U+FFFD и пропуск task; performance warmup не является semantic acceptance.
- **8B / 32k long:** клиентский `TimeoutError` через **900.0291 с**, `results-8b-long.json`. Полного HTTP-ответа и usage нет: качество протокола, сохранение отмены решения и полноту задач оценить нельзя. Read-only `/slots` подтвердил обработку 15689 входных токенов плюс 137 cached = 15826 и начало генерации. Лог показывает 14336 prompt tokens за 636.53 с и decode около 1.81 tok/s на длинном контексте; это наблюдения во время незавершённого запроса, не итоговая скорость полного анализа. После disconnect llama.cpp отменил task: `n_tokens=16121, truncated=0`, то есть это не исчерпание 32k context. Затем тестовый процесс остановлен. Подтверждён только факт: данная конфигурация whole-document не уложилась в выбранный 15-минутный бюджет на этом корпусе. Это не доказательство невозможности анализа с другим бюджетом, настройками или разбиением.

## Что ограничивает Colibri сейчас

Capability-probe реально получил **HTTP 400** для `json_object` и `json_schema`: `response_format grammars are not supported by the qwen36 engine yet`. Доказательство — `colibri-capabilities.json`. Plain prompt не является constrained decoding, даже если JSON удаётся разобрать.

Русский raw JSON содержит уже серверные U+FFFD, а не ошибку отображения терминала. В исходном коде Colibri v2.0.0 найден и изолированно воспроизведён дефект `utf8_drain()`: буфер на 16 байтов сначала принимает токен целиком, молча отбрасывая лишние байты. Реальные токены ` стоимость` (19 байтов), ` обновление` (21) и ` понедельник` (23) воспроизводят наблюдаемую обрезку. Gateway использует stateful decoder и получает уже повреждённый поток. Это объясняет класс ошибок; полной трассы token IDs каждого ответа не снимали. Доказательства: `colibri-utf8-vocab-evidence.json`, `colibri-utf8-drain-reproduction.json`, ссылки на строки версии — в runtime research. Дефект зависимости нельзя объявлять плохим русским у самой Qwen или маскировать заменами слов. Runtime в POC не исправляли. Проверка `U+FFFD==0` — полезный технический gate для чистого синтетического корпуса, не универсальное доказательство правильного Unicode.

CPU expert cache наполняется лениво. Анализ [исходников Colibri](colibri-runtime-research.md) показывает синхронные загрузки/repack перед вычислением и buffered ReadFile на этом пути. Пример Process I/O дал около 41.0 MiB/s логических чтений, но это **не физическая скорость массива** и не доказанная причина всей задержки. `colibri-profile-final.json` содержит три turns: expert_disk_s 18.548 / 7.404 / 0.0; повтор согласуется с прогревом экспертного кеша. По исходному коду baseline счётчиков и таймер ставятся **после prefill**: wall_s 59.670 / 62.962 / 36.377 и phase counters относятся к decode. Их нельзя выдавать за HTTP wall 507.500 / 124.528 / 83.402; разность также включает gateway/прочие накладные расходы и не является точным prefill или TTFT. Скорость полной встречи на MoE не измерена.

## Лицензии и альтернативы

Colibri, llama.cpp и проверенные Qwen имеют открытые лицензии; у Colibri и Qwen — Apache 2.0, у llama.cpp — MIT. Для распространения дополнительно сохранить лицензии и provenance конкретной сторонней квантизации. Colibri ориентирован на MoE/cache/streaming, llama.cpp даёт уже нужный нам schema API. Ollama остаётся альтернативой управления локальными моделями; официальная Windows-документация не является отдельной гарантией Windows Server, CPU-замеров Ollama нет. 14B/другие 30B/35B альтернативы не проверены и не получают вымышленных скоростей/RAM.

Первичные источники и зафиксированные артефакты собраны в [runtime research](colibri-runtime-research.md): [Colibri](https://github.com/JustVugg/colibri), [Qwen model card](https://huggingface.co/Qwen/Qwen3.6-35B-A3B), [llama-server](https://github.com/ggml-org/llama.cpp/tree/master/tools/server), [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs). Рекламные скорости на Ryzen/DDR5/NVMe не подставлялись вместо измерений Xeon/RAID.

## Архитектура и следующий этап

Подготовлен OpenSpec-пакет:

- [proposal](../../../openspec/changes/local-meeting-analysis/proposal.md)
- [design](../../../openspec/changes/local-meeting-analysis/design.md)
- [requirements/scenarios](../../../openspec/changes/local-meeting-analysis/specs/local-meeting-analysis/spec.md)
- [tasks и критерии приёмки](../../../openspec/changes/local-meeting-analysis/tasks.md)

Минимальная интеграция: явная кнопка анализа выбранной immutable revision → отдельная persisted очередь → локальная модель → строго проверяемый JSON/HTML. Выводы содержат source IDs и цитаты; таймкоды строит сервер. Неизвестные owner/deadline остаются null; важные выводы показываются непроверенными. Исходник не перезаписывается. Полное редактирование текста — отдельный последующий этап.

ASR приоритетен. Общий resource lease в **существующей SQLite** координирует ASR, analysis и текущий LLM-cleaner; отдельные Redis/брокер/инфраструктурный сервис не нужны. Начальная политика — одна тяжёлая модельная задача, checkpoint между блоками, ограниченная отмена и unload runtime перед передачей ресурсов ASR. Настройка `--ram 32`/cap сама по себе не гарантирует жёсткий process RSS limit.

План после текущих измерений:

1. Результаты ограниченного long 8B, финальные process-monitor summaries и runtime manifest сохранены; MoE repeat и воспроизводимый дефект UTF-8 исследованы. Для Colibri требуется исправление зависимости и повторная проверка: текущая сборка не допускается к русским рабочим протоколам.
2. Уточнить extraction contract: буквальный срок с отношением «до», запрет inferred tasks, полнота задач, evidence для отмен/отклонений. Не подгонять gold fixtures под текущие ответы.
3. Проверить 8B на расширенном коротком русском gold corpus и разрешённых реальных обезличенных текстах; если короткие кейсы проходят — whole-doc против chunk/map/reduce с сохранением отменённых решений и evidence. Измерять total time всех запросов; chunking не обещает ускорения.
4. На actual deployment target измерить baseline ASR/UI/API, memory headroom, выгрузку/отмену и отсутствие существенной регрессии. Численные latency/RAM/ASR thresholds согласовать до приёмки. Совместная нагрузка пока не проверена.
5. Только после выбора модели и согласования результата внедрять feature-flagged analysis, owner-only API/UI, durable queue/checkpoints/retries и тесты из OpenSpec. Полную реализацию в текущем этапе не начинать.

**Что ещё не доказано:** приемлемость 1–2-часовых реальных встреч, отсутствие выдумок за пределами двух short, надёжный JSON Colibri, latency под нагрузкой, cold/warm repeatability, single-CPU/64-GB performance и отсутствие ухудшения действующей транскрибации. Именно эти вопросы отделяют успешный локальный запуск от готовой функции.

## Проверка и конечное состояние

Ruff прошёл для обоих новых scripts; `benchmark-meeting-analysis.py --self-check` прошёл на трёх fixtures, включая локальный fake HTTP server, валидацию схемы/evidence, запрет внешнего endpoint/redirect, неверный срок и Unicode guard. Монитор проверен на natural exit, stop-file и Win64 ABI. Production test suite не запускался: существующий код не изменялся, в checkout уже были посторонние незавершённые изменения. OpenSpec CLI отсутствует, формальная CLI-валидация пакета не выполнялась.

Все запущенные POC inference-процессы остановлены: порты 18081/18082/18083 больше не отвечают. `/health` и `/ready` Next на 8010 после опыта вернули HTTP 200; это проверка доступности, **не измерение регрессии ASR**. Модели и сырые артефакты оставлены в `data/meeting-analysis-poc`; лишний частичный файл 8B удалён после проверки полного SHA256. Внешние LLM не вызывались, пользовательские транскрипции не отправлялись; использованы синтетические тексты. Полная интеграция не начиналась.
