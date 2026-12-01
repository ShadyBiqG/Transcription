# Implementation and validation tasks

Реализация разрешена пользователем и внесена в рабочее дерево под выключенным feature flag. Выполненные пункты ниже имеют ссылки на код и проверочные артефакты; они не означают production-приёмку. Состояние синтетического POC и приёмка на реальном русском gold-корпусе учитываются отдельно.

## Проверка документов

- [x] Выполнить официальную строгую валидацию change в OpenSpec; [результат CLI](../../../data/tools/openspec/v1.15.0/validation-local-meeting-analysis.json), [версия CLI, команда и хеши проверенных документов](../../../data/tools/openspec/v1.15.0/verification.json). Это завершение проверки документации, не реализации или приёмки на целевом сервере.

Программные проверки: [общий протокол](../../../data/analysis-development/verification/verification.json), [JUnit](../../../data/analysis-development/verification/pytest.xml), [UI](../../../data/analysis-development/verification/ui.log). Изолированный [native runtime smoke](../../../data/analysis-development/runtime-smoke-result.json) подтверждает только технический lifecycle, tokenizer и schema probe на синтетическом тексте.

Результат реализации и оставшиеся ограничения: [отчёт](../../../apps/local-voice-transcriber/docs/meeting-analysis-implementation.md).

## 1. Подтвердить гипотезу

- [x] Зафиксировать POC host: Windows Server 2022 build 20348, registry E5-2699 v4, AVX2=true, 88 logical CPU. RAM всего **127.74 GiB**, свободно **109910474752 байт** на **2026-10-29 16:40:30 +03:00** ([hardware.json](../../../data/meeting-analysis-poc/hardware.json)). Это снимок POC, не целевого сервера.
- [x] Измерить topology native Win32: 44 physical cores, 2 processor packages, 2 NUMA nodes, 2 processor groups ([cpu-topology.json](../../../data/meeting-analysis-poc/cpu-topology.json)).
- [x] Выполнить native storage probe: E: за AVAGO MR9341-4i, bus 8 RAID; SeekPenalty unsupported, физический media type неизвестен ([storage-probe.json](../../../data/meeting-analysis-poc/storage-probe.json)).
- [ ] Подтвердить фактический целевой сервер: заявлены один CPU, 22 ядра / 44 потока и RAM **64 ГБ** (требование исходного задания, не измерение; время измерения отсутствует). Не переносить результаты POC на цель. При необходимости проверить affinity отдельно.
- [x] Загрузить и проверить hashes двух основных моделей: [8B result](../../../data/meeting-analysis-poc/small8-range-result.json), [MoE result](../../../data/meeting-analysis-poc/qwen36-download-result.json). Эта отметка не подтверждает полноту инвентаря контрольной модели.
- [x] Зафиксировать полученное разрешение пользователя на загрузку до 30 GB и согласованный основной набор 28.059 GB ([POC-отчёт, раздел «Фактический хост и артефакты»](../../../apps/local-voice-transcriber/docs/local-meeting-analysis-poc.md#фактический-хост-и-артефакты)). Не запрашивать повторно то же разрешение.
- [ ] Для воспроизведения свести runtime versions/launch settings и hashes всех использованных моделей, включая контрольную 0.6B, в единый run manifest; согласовать budgets RAM/CPU и допустимую регрессию ASR. [runtime-manifest.json](../../../data/meeting-analysis-poc/runtime-manifest.json) и отдельные model artifacts не закрывают согласование бюджетов.
- [ ] **Синтетический корпус — не приёмочный:** подготовка fixtures выполнена, проведён ручной аудит короткой части; длинная часть не имеет завершённой семантической приёмки. Артефакты: [fixtures](../../../apps/local-voice-transcriber/tests/fixtures/meeting-analysis/), [ручной аудит](../../../apps/local-voice-transcriber/docs/meeting-analysis-benchmark.md). Общую задачу корпуса не считать выполненной по этим артефактам.
- [ ] **Реальный русский gold-корпус — не создан:** собрать допустимые к использованию реальные русские транскрипции, закрепить версии и эталонную разметку решений, поручений, сроков и evidence. Приёмку качества проводить только на этом корпусе; синтетические fixtures его не заменяют.
- [ ] Проверить лицензии конкретных runtime, моделей и сторонних квантований; сохранить тексты лицензий, происхождение артефактов и выводы об ограничениях использования/распространения. Наличие обзора лицензий не означает завершённую проверку набора. [Аудит](../../../apps/local-voice-transcriber/docs/meeting-analysis-licenses.md) подтвердил основные лицензии, но комплектность notices/SBOM бинарного архива остаётся открытой.
- [ ] Выполнить сравнение движков на одной модели, затем моделей на выбранном движке; отразить ограничения сравнения форматов/квантований.
- [ ] Замерить cold/warm input/decode/end-to-end/RAM/CPU, long-context, качество русского JSON, recall решений и задач, unsupported facts.
- [ ] Проверить нагрузку ASR, unload/preemption, headroom и отсутствие paging. Отдельно согласовать победителя и go/no-go.

## 2. Реализовать только после согласования

Разрешение на реализацию получено; включение в production не выполнялось.

- [x] **До включения анализа:** общий SQLite-арбитр и атомарный ASR admission hook, heartbeat/release, preemption и runtime identity guard; cleaner наследует lease или ждёт отдельного допуска. Ошибка cleanup не скрывается fallback. Код: [resources](../../../apps/local-voice-transcriber/src/local_voice_transcriber/resources.py), [ASR repository](../../../apps/local-voice-transcriber/src/local_voice_transcriber/jobs/repository.py), [dispatcher](../../../apps/local-voice-transcriber/src/local_voice_transcriber/jobs/dispatcher.py), [cleaner](../../../apps/local-voice-transcriber/src/local_voice_transcriber/cleaning/local_llm.py). Проверки: [resource tests](../../../apps/local-voice-transcriber/tests/unit/test_resource_arbiter.py), [managed cleaner](../../../apps/local-voice-transcriber/tests/unit/test_managed_cleaner.py).
- [x] Независимые настройки и миграции analysis, feature flag off: [config](../../../apps/local-voice-transcriber/src/local_voice_transcriber/config.py), [repository](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/repository.py), [config tests](../../../apps/local-voice-transcriber/tests/unit/test_analysis_config_integration.py). Операционные defaults не утверждают пороги приёмки.
- [x] Owner-scoped repository, immutable revision snapshot, idempotency и безопасные артефакты: [service](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/service.py), [domain tests](../../../apps/local-voice-transcriber/tests/unit/test_analysis_domain.py).
- [x] Literal-loopback client без proxies/redirects/fallback/download, точный tokenizer и синтетический schema probe: [client](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/local_api.py), [управляемый runtime](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/runtime.py), [native smoke](../../../data/analysis-development/runtime-smoke-result.json).
- [x] Persistent worker с claim/heartbeat/cancel/recovery, ограниченными retries и checkpoint reuse по hashes: [worker](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/worker.py), [domain tests](../../../apps/local-voice-transcriber/tests/unit/test_analysis_domain.py).
- [x] Token-aware chunking, map/reconcile/reduce с полным покрытием блоков, сохранением evidence, статусов отмены и разных owner/due сочетаний: [chunking](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/chunking.py), [domain tests](../../../apps/local-voice-transcriber/tests/unit/test_analysis_domain.py). Невмещающийся reduce завершается ошибкой, не неполным completed; качество на реальном корпусе не подтверждено.
- [x] Строгая schema, неизвестные значения null, серверные таймкоды, атомарные immutable publications и digest verification: [validation](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/validation.py), [publisher](../../../apps/local-voice-transcriber/src/local_voice_transcriber/analysis/publisher.py), [Windows long paths test](../../../apps/local-voice-transcriber/tests/unit/test_analysis_long_paths.py).
- [x] Owner/CSRF API и UI запуска/прогресса/просмотра/отмены/повтора, pinned revision и historical evidence без изменения draft: [routes](../../../apps/local-voice-transcriber/src/local_voice_transcriber/routes/analysis.py), [panel](../../../apps/local-voice-transcriber/src/local_voice_transcriber/static/analysis.js), [HTTP tests](../../../apps/local-voice-transcriber/tests/contract/test_analysis_contract.py), [UI integration](../../../apps/local-voice-transcriber/tests/ui/test_analysis_integration.cjs).

## 3. Проверка и приёмка

- [x] Контрактные тесты ownership/CSRF/idempotency/feature-disabled; чужой run возвращает 404: [HTTP tests](../../../apps/local-voice-transcriber/tests/contract/test_analysis_contract.py), [readiness](../../../apps/local-voice-transcriber/tests/contract/test_analysis_readiness.py), [JUnit](../../../data/analysis-development/verification/pytest.xml).
- [ ] Интеграционные fake-runtime тесты timeout/invalid JSON/disconnect/unknown evidence/injection; без реальных сетевых моделей в CI.
- [x] Программные проверки atomic reserve/claim/rollback, live/unknown/reused PID, потеря heartbeat, preemption, cancel, immutable publication и наследование lease cleaner: [resource tests](../../../apps/local-voice-transcriber/tests/unit/test_resource_arbiter.py), [cleaner tests](../../../apps/local-voice-transcriber/tests/unit/test_managed_cleaner.py), [domain tests](../../../apps/local-voice-transcriber/tests/unit/test_analysis_domain.py), [остаточная блокировка при выключении](../../../apps/local-voice-transcriber/tests/contract/test_analysis_readiness.py). Это fake/tempDB проверки, не нагрузочная приёмка ASR.
- [ ] Полностью подтвердить неизменность source/revisions/embeddings и предыдущего результата. [HTTP→worker→publication smoke](../../../apps/local-voice-transcriber/tests/contract/test_analysis_contract.py) проверяет ревизию и сохранность старого успешного JSON/HTML; отдельная полная проверка embeddings остаётся открытой.
- [ ] Проверить большие входы, длинную реплику, overlap duplicate, решение с последующей отменой и провал одного чанка.
- [ ] Ручная приёмка **только на реальном русском gold-корпусе** после его создания и фиксации разметки: структурно валидный JSON во всех принятых результатах, все evidence IDs валидны, нет выдуманных ответственных/сроков/решений; измерить пропуски отдельно. Ручной аудит синтетической короткой части не закрывает эту задачу.
- [ ] Повторить agreed benchmark на подтверждённом целевом сервере; сохранить сырые измерения и конфигурацию. Для RAM указывать единицы, момент наблюдения и артефакт. Отсутствующий замер явно пометить, POC не переносить на целевую конфигурацию и не объявлять приёмку пройденной.
- [ ] Проверить отключение analysis и smoke ASR/UI; описать rollback и retention/delete артефактов.

## Открытые решения

- [ ] Выбрать конкретный runtime build и модель/квантование после отдельной проверки лицензий из раздела 1.
- [ ] Согласовать параметры ниже; пустое значение означает «не определено», а не ноль или значение по умолчанию. Никакие значения POC не становятся приёмочными порогами автоматически.

| Параметр | Единицы / способ фиксации | Значение |
|---|---|---|
| Допустимое время анализа | секунды; указать длительность и тип входа | |
| Запас RAM | GiB; определить на целевом сервере с timestamped baseline | |
| Grace для preemption | секунды | |
| Лимит повторов | число повторов | |
| Минимальное качество корпуса | метрики, пороги и версия реального русского gold-корпуса | |

- [ ] Решить необходимость отдельной будущей функции редактирования полного текста; в первом релизе её нет.
