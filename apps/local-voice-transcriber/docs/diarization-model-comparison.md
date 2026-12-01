# Кандидаты диаризации: проверка на 28 октября 2026

`pyannote.audio: 4.0.0` внутри YAML означает зависимость библиотеки, а не возраст
или версию весов модели. Нужно отдельно фиксировать модель, revision, checksum
и runtime. Сравнение ниже относится к полностью локальной обработке без GPU.

| Кандидат | Проверенная дата | Применимость |
|---|---|---|
| pyannote Community-1 | Последнее изменение HF repository: 29.09.2025; это не утверждение о дате релиза | Локальная CPU pipeline, regular и exclusive outputs; gated доступ к весам |
| NVIDIA Sortformer 4spk v2.1 | HF repository создан 22.10.2025 | Максимум четыре спикера; его собственная карточка уже указывает на Nemotron 3 |
| NVIDIA Nemotron 3 Diarization | Официально выпущена 23.09.2026 | Восемь анонимных speaker slots, обычная и потоковая обработка; открытый ungated repository |
| Rev Reverb Diarization V2 | Последнее изменение HF repository: 10.10.2024 | Старее Community-1; reference runtime требует pyannote.audio 3.3.1, авторы рекомендуют GPU |

Источники: [Community-1](https://huggingface.co/pyannote/speaker-diarization-community-1),
[Sortformer v2.1](https://huggingface.co/nvidia/diar_streaming_sortformer_4spk-v2.1),
[Nemotron 3](https://huggingface.co/nvidia/Nemotron-3-Diarization),
[Reverb](https://huggingface.co/Revai/reverb-diarization-v2),
[reference dependencies Reverb](https://github.com/revdotcom/reverb/blob/main/diarization/requirements.txt).
Даты изменений получены из публичного HF metadata API; их нельзя считать датами
обучения или доказательством качества. Precision-2 в примере pyannote запускается
на серверах pyannoteAI и не является поставляемым здесь локальным bundle.

## Изолированный Nemotron CPU smoke

Официальный [NeMo-Speech.cpp v0.2.0](https://github.com/NVIDIA/NeMo-Speech.cpp/releases/tag/v0.2.0)
от 2 октября 2026 поддерживает Nemotron 3. Проверен опубликованный Windows x64
CPU archive с SHA-256
`82c80451086e86194aba9af19f800da77cd66d1c28d993d0efceffd6cdb49bb8`.

Использован официальный `Nemotron-3-Diarization.q8_0.gguf`, revision
`f667ed73aee57d40cc39428eb768b4fd87a0a29e`, размер 107012128 байт, SHA-256
`08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1`.
Runtime и модель находятся только в игнорируемом `data/nemotron-test`.
Работающий сервис, его Python и Transformers не обновлялись.

| Тот же WAV 16kHz mono, 30 секунд | Время нового процесса с загрузкой | Интервалы | Найденные метки |
|---|---:|---:|---:|
| meeting-a-148-178.wav | 2.102 с | 10 | 3 |
| meeting-b-148-178.wav | 2.209 с | 6 | 1 |

OS file cache не очищался. Использованы vendor default CPU threads и
`--preset v3-offline`; сравнение потоков не выполнялось. Эти числа доказывают
работоспособность CPU runtime на двух отрезках, но не точность разделения.
Ручного эталона DER пока нет. В первом результате один интервал заканчивается
на 30.010 с при длительности WAV 30.000 с; исходный вывод сохранён без правки.
Одновременные спикеры также сохранены, а не принудительно сведены к одному.

Полная запись «Обработка по проверки…» также проверена в том же изолированном
CPU runtime: 1182.2735 секунд аудио обработаны за 97.100 секунд, RTF 0.08213.
Получены 258 regular-интервалов и три анонимные метки; выходов за длительность
исходника не обнаружено. Это замер задержки, а не оценка DER: ручного эталона
по-прежнему нет.

Команда, реально проверенная с этим binary:

```powershell
& '<путь-к-nemo-speech.exe>' diarize '<meeting.wav>' `
  --model '<абсолютный-путь-к-Nemotron-3-Diarization.q8_0.gguf>' `
  --device cpu --preset v3-offline --format json --output '<result.json>'
```

Можно выбрать `--format rttm` для стандартной оценки. Существующий локальный
GGUF передаётся явно: автоматическая загрузка дефолтной модели не запрашивается.
Для длительных встреч используется stateful chunked pass. **Не добавляйте
`--offline` для 20-минутной встречи**: этот отдельный флаг включает full-attention
обработку с документированным ограничением около 6.6 минут. `v3-offline` — имя
более крупного streaming preset, а не тот же режим, что `--offline`.
[Документация CLI](https://github.com/NVIDIA/NeMo-Speech.cpp/blob/v0.2.0/docs/cli.md).

## Следующий эксперимент

Сравнивать Nemotron и Community-1 нужно на тех же полных русскоязычных встречах
с одинаковой разметкой спикеров, collar и учётом overlap. Публичные DER разных
производителей не являются гарантией результата на нашем корпусе. Не следует
переносить GPU throughput или CPU ASR benchmark из README на CPU-диаризацию.

Словарное назначение спикеров по таймкодам остаётся независимым от выбранного
backend. Сохранение regular evidence, проверка границ, неизвестных назначений и
перекрытий нужны для обоих. Имена людей и ZeusDB продолжают использовать отдельный
совместимый voice extractor, а не анонимные channels или внутренние embeddings
новой модели.
