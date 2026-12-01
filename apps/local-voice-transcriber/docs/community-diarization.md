# Community-1: отдельная локальная диаризация

ASR и разделение говорящих — независимые этапы. Manifest может выбрать
`diarization_engine: "community-1"`, не меняя WhisperX/GigaAM для текста.
Обычная и exclusive-разметка Community-1 сохраняются отдельно. Exclusive-выход
не содержит перекрывающихся реплик и используется для согласования слов;
обычный выход сохраняет исходную информацию об одновременной речи.

## Первоначальная доставка с разрешённым доступом

[Официальная модель](https://huggingface.co/pyannote/speaker-diarization-community-1)
имеет gated-доступ. Оператор должен самостоятельно войти в Hugging Face,
прочитать и принять условия, затем предоставить read-only либо fine-grained
read token для этой модели. Просмотр страницы сам по себе не подтверждает
принятие условий. Установщик не обходит gate и не ищет сохранённые credentials.

Веса распространяются по CC-BY-4.0; код pyannote.audio — MIT. При распространении
пакета сохраняйте атрибуцию источника. Подготовлен закреплённый revision
`3533c8cf8e369892e6b79ff1bf80f7b0286a54ee` и его полный набор:

- `config.yaml`;
- `segmentation/pytorch_model.bin`;
- `embedding/pytorch_model.bin`;
- `plda/plda.npz` и `plda/xvec_transform.npz`.

Объём — около 33 МБ. SHA-256 четырёх бинарных файлов заранее закреплены по
upstream LFS metadata в `deploy/community-models.lock.json`. Для gated
`config.yaml` публичный Git blob ID закрепляет точные байты; установщик
проверяет этот ID и размер, затем записывает вычисленную SHA-256 в runtime
manifest. После получения легитимно доступных байтов конфигурации lock можно
дополнить прямой SHA-256 без изменения revision. В runtime каждый файл,
включая config, всегда проверяется по SHA-256; неизвестные файлы запрещены.

Из `apps/local-voice-transcriber` с установленным optional runtime:

```powershell
uv sync --dev --extra whisperx
uv run python deploy/install-community-models.py `
  --models-root ./data/benchmark-models `
  --base-manifest ./data/benchmark-models/whisperx-pack.json
```

При необходимости token запрашивается через `getpass`. Установщик также может
прочитать явно заданный оператором `HF_TOKEN` из окружения текущего процесса;
не передавайте token в аргументах командной строки и не сохраняйте его в
`candidate.env.ps1`. Он не включается в журналы, manifest или launcher.
Authorization не пересылается с Hugging Face на storage-host при redirect.
Ошибка 401/403 требует решения доступа оператором, а не смены endpoint.

Готовый локальный bundle проверяется и загружается в preflight. Только затем
публикуется отдельный `community-whisperx-pack.json`. Базовый manifest,
активная служба, пользователи и задания не переключаются этим установщиком.
Если проверенный bundle уже присутствует, повторная проверка не требует token.
Для production-доставки сначала выполните offline smoke на отдельном data root.

## Runtime и совместимость

Текущий lock optional extra `whisperx` уже содержит pyannote.audio 4.0.7,
Torch/Torchaudio 2.8.0 и TorchCodec 0.7.0. Это тот же закреплённый runtime,
который используется для WhisperX. GPU необязателен; CPU — default.

Adapter загружает pipeline из локального YAML-объекта. Разрешено только имя
`pyannote.audio.pipelines.SpeakerDiarization`; вложенные segmentation,
embedding и PLDA должны ссылаться на `$model/...` внутри проверенного bundle.
До загрузки они заменяются явными локальными checkpoints с `token=False`.
Удалённые model IDs и неподтверждённые дополнительные файлы отклоняются.
Телеметрия выключена; Hugging Face/Transformers работают с offline-флагами.

Параметры adapter: `device`, `threads`, `segmentation_batch_size`,
`embedding_batch_size`, опциональные `num_speakers`, `min_speakers`, `max_speakers`.
Число спикеров задавайте только при наличии достоверного знания. Увеличение
потоков или batch size не гарантирует ускорения; сравнивайте фактические замеры
CPU, памяти и качества на одних и тех же записях.

## ZeusDB остаётся совместимым

Раздел manifest `diarization` сохраняет прежний Sherpa/WeSpeaker pack размерности
256 для общего голосового индекса. Новый `community_diarization` относится
только к разделению текущей записи на анонимные локальные группы.
Внутренние Community-1 embeddings не поступают в существующий ZeusDB index.
Для голосового сопоставления фрагменты снова обрабатываются прежним WeSpeaker
extractor; иначе прежние профили и thresholds стали бы несовместимыми.

`CommunityDiarizationAdapter.diarize()` возвращает exclusive-интервалы.
После успешной обработки `last_result` содержит immutable evidence:
`regular_intervals`, `exclusive_intervals`, `pack_id`, `engine`. После ошибки
evidence очищается, чтобы не опубликовать результат предыдущего запуска.
Имя человека не выводится из анонимной метки модели: назначение имени и
согласованное добавление образцов в общий каталог остаются отдельными действиями.
