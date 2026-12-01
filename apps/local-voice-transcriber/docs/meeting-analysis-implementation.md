# Локальный анализ встречи: результат реализации

Реализация внесена в рабочее дерево. `NEXT_ANALYSIS_ENABLED=false` по умолчанию.
Production-служба и её действующая конфигурация не обновлялись и не перезапускались.

## Что реализовано

- Отдельный анализ выбранной immutable-ревизии, owner/CSRF API, идемпотентный запуск,
  повтор, отмена, прогресс и просмотр JSON/HTML. Старый успешный результат сохраняется.
- Снимок текста, говорящих и таймкодов; резюме, темы, решения, поручения, открытые
  вопросы и ключевые моменты с дословными evidence. Результаты помечены `unreviewed`.
- Durable SQLite-очередь, checkpoints по hashes, bounded retries/recovery и
  token-aware map/reconcile/reduce. Неполный анализ не публикуется как completed.
- Общий SQLite-арбитр ASR/analysis/LLM-cleaner: атомарный claim, ASR priority,
  heartbeat, preemption, проверка PID/creation identity. Живой или непроверяемый
  runtime блокирует несовместимый запуск даже после TTL или выключения анализа.
- Управляемый CPU-only llama-server на literal loopback без proxy/redirect/cloud
  fallback. Синтетический schema probe выполняется до пользовательского текста;
  токены считаются реальным tokenizer/chat template. Настроенный SHA256 модели
  проверяется до запуска процесса.
- Runtime останавливается до освобождения lease. Ошибка cleanup не скрывается
  обычным fallback очистителя. Publication-папки уникальны; поздний IO не может
  перезаписать уже опубликованную попытку. Windows long paths проверены отдельно.
- Панель встроена в редактор. Историческая цитата открывается отдельно от текущего
  черновика; при выходе диалоги и аудио очищаются. Старый backend без маршрутов
  анализа оставляет новую панель скрытой.

## Проверка

Финальный полный Python-прогон: **474 passed, 2 skipped, failures=0, errors=0**.
UI: **20 passed**. Ruff: без замечаний. Строгая проверка OpenSpec: `valid=true`,
`issues=[]`. Пропуски и существующее предупреждение FastAPI перечислены в логе.

- [Общий протокол и хеши проверенных исходников](../../../data/analysis-development/verification/verification.json).
- [Python JUnit](../../../data/analysis-development/verification/pytest.xml),
  [лог](../../../data/analysis-development/verification/pytest.log).
- [UI](../../../data/analysis-development/verification/ui.log),
  [Ruff](../../../data/analysis-development/verification/ruff.log).
- [OpenSpec strict](../../../data/tools/openspec/v1.15.0/validation-local-meeting-analysis.json),
  [команда и хеши документов](../../../data/tools/openspec/v1.15.0/verification.json).

Отдельный [native Windows smoke](../../../data/analysis-development/runtime-smoke-result.json)
на контрольной Qwen 0.6B подтвердил настоящий owned-process startup, loopback health,
точный tokenizer, JSON Schema probe, stop, release и закрытие тестового порта.
Использован только синтетический текст. Это техническая проверка lifecycle,
не новый benchmark производительности и не подтверждение качества модели.

Сквозной тест HTTP → настоящий worker с fake runtime/client → реальные артефакты →
повтор подтверждает сохранность исходной ревизии и предыдущего результата.
Большинство программных проверок используют временные БД и fake runtimes, а не
пользовательские записи. Существовавшие до реализации изменения сохранены;
снимок исходного состояния — `data/analysis-development/baseline/manifest.json`.

## Что остаётся открытым

Промышленная приёмка не выполнена: целевой сервер ещё не подтверждён, реальный
русский gold-корпус не создан, пороги качества/задержки/запаса памяти/preemption
не согласованы. Нет нагрузочного подтверждения отсутствия регрессии ASR.
Полная проверка embeddings, расширенная матрица отказов и политика retention/delete
остаются в checklist. Срок хранения результатов автоматически не ограничивается.

[Аудит лицензий](meeting-analysis-licenses.md) подтверждает основные лицензии
runtime и официальных Qwen GGUF; комплектность notices/SBOM распространяемого
Windows-архива требует дополнительной проверки. Модели и runtime не включаются
в дистрибутив автоматически. Colibri из POC не является поддерживаемым runtime
этой версии.

Следующие действия оператора описаны в [руководстве](meeting-analysis.md).
Операционные defaults не являются утверждёнными критериями приёмки; включение
в production в рамках этой реализации не выполнялось.

OpenSpec: [proposal](../../../openspec/changes/local-meeting-analysis/proposal.md),
[design](../../../openspec/changes/local-meeting-analysis/design.md),
[spec](../../../openspec/changes/local-meeting-analysis/specs/local-meeting-analysis/spec.md),
[tasks](../../../openspec/changes/local-meeting-analysis/tasks.md).
