# Закреплённая локальная Nemotron 3

`diarization_engine: "nemotron-3"` выбирает отдельный native CPU процесс
NVIDIA NeMo-Speech.cpp 0.2.0 и Nemotron 3 Diarization Q8_0. WhisperX и GigaAM
сохраняются как независимые ASR-профили. Transformers и Torch для этого
backend не обновляются; Community-1 остаётся отдельным необязательным вариантом.

## Доставка оператором

`deploy/nemotron-models.lock.json` закрепляет официальный Windows x64 CPU archive,
revision GGUF, SHA-256 модели и каждого извлечённого exe/DLL/notice. Пакет
содержит все соседние vendor DLL и лицензионные notices. Установщик сначала
проверяет архив, затем каждый файл, публикует immutable каталог и проверяет
версию CLI. Существующий повреждённый каталог на месте не исправляется.

Из `apps/local-voice-transcriber`:

```powershell
uv run python deploy/install-nemotron-models.py `
  --models-root '<data-root>/models' `
  --base-manifest '<data-root>/models/whisperx-pack.json' `
  --output-manifest whisperx-nemotron3.json --profile-id whisperx-nemotron3

uv run python deploy/install-nemotron-models.py `
  --models-root '<data-root>/models' `
  --base-manifest '<data-root>/models/asr-pack.json' `
  --output-manifest gigaam-nemotron3.json --profile-id gigaam-nemotron3
```

Для офлайн-доставки добавьте `--source-directory '<каталог-проверенных-артефактов>'`.
В нём должны находиться исходные `nemo-speech-0.2.0-windows-x86_64-cpu.zip`
и `Nemotron-3-Diarization.q8_0.gguf`; SHA-256 проверяется заново. В этом режиме
отсутствующий файл приводит к ошибке, а не к сетевой загрузке.

Скрипт создаёт отдельный manifest, не меняет активную службу или её настройки.
Перед постоянным переключением оператор проверяет фактическое распознавание
через новый bundle, сохраняет backup и явно задаёт активный и разрешённый
manifest. Запускать два приложения с одним рабочим data root нельзя.

## Runtime без загрузки моделей

Adapter проверяет весь bundle перед выполнением. Native process получает
только абсолютный путь проверенного локального `model.gguf`, `--device cpu`
и один из stateful presets: `v3-offline` или `v3-streaming`. Model IDs,
автоматическая загрузка и `--offline` full-attention режим не используются.
Вызов имеет `shell=False`, ограниченный timeout, скрытую Windows-консоль и
санитизированное окружение без inherited `NEMO_SPEECH_*` overrides и HF token.
Рабочий каталог — проверенный каталог executable; неизвестные соседние DLL
отклоняются. Сетевой downloader не вызывается. Это не установка системного
firewall: абсолютный локальный путь исключает стандартную CLI auto-pull ветку.

Ошибки CLI, неверный JSON, несовместимая версия и timeout приводят к ошибке
run. Автоматического переключения на Sherpa или Community-1 нет. Технический
stderr с private путями не включается в публичную ошибку.

Native CLI 0.2.0 не предоставляет `--diar.threads`: используется vendor default,
а `NEXT_ASR_THREADS` не объявляется настройкой его native kernels. Параметры
adapter: `device="cpu"`, `preset="v3-offline"`, `timeout_seconds=1800`.
Этот CPU bundle не поддерживает переключение на CUDA.

## Regular evidence и производная exclusive-проекция

JSON native модели содержит regular интервалы с возможным overlap. Adapter
сохраняет их, ограничивая timestamps длительностью проверенного WAV.
`boundary_clamp_count` показывает число изменённых интервалов. Некорректные
числа, speaker slots вне 1–8 и обратные интервалы отклоняются.

Для согласования текста создаётся отдельная детерминированная exclusive
проекция. В перекрытии выигрывает раньше начавшийся активный интервал, при
равенстве — стабильная метка. Это **производная эвристика, не native confidence**:
evidence имеет `exclusive_policy: "derived_earliest_active_turn_then_label"`.
Regular overlap сохраняется для отметок неопределённости; тишина не заполняется
ближайшим говорящим. `last_result` содержит обе шкалы, pack ID, engine и policy;
после ошибки оно очищается. Эти данные нельзя заменять только exclusive-выходом.

ZeusDB продолжает использовать отдельный прежний WeSpeaker 256 из раздела
`diarization`. Ни анонимные Nemotron slots, ни внутренние embeddings модели
не считаются именами пользователей и не подменяют совместимый голосовой индекс.

Native CPU замеры и ограничения приведены в
[сравнении моделей](diarization-model-comparison.md). Выбор окончательного
качества требует одинакового русского корпуса и ручного эталона, независимо
от скорости или даты выпуска модели.
