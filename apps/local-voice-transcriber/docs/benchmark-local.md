# Локальный A/B harness

Harness сравнивает один и тот же WAV по независимым профилям, не меняя задания,
SQLite, редактор или активную службу. Результаты моделей никогда не склеиваются.
Каждый профиль запускается последовательно в новом процессе. В отчёт входят
SHA-256 исходного WAV и manifest, версии библиотек, CPU/GPU, параметры,
время ASR с загрузкой и проверкой весов, отдельно время диаризации, полное время,
число пустых и однословных сегментов и отдельные исходные результаты с таймкодами.
При измеренной диаризации `local_speaker_group_count` содержит число
уникальных групп; без измерения это `null`, а при измеренном отсутствии групп —
`0`. Для импортированного noScribe отдельное поле `noscribe_speaker_group_count`
считает уникальные метки HTML. Количество групп не является оценкой точности спикеров.

До импорта runtime каждый отдельный engine worker блокирует Python API
`socket.socket.connect`, `connect_ex` и `socket.create_connection`, дополнительно
включая offline-флаги Hugging Face. Успешный результат фиксирует
`network_policy: blocked_python_sockets`. Это проверка отсутствия обычного
Python TCP fallback, а не системный firewall: native sockets, DNS, UDP `sendto`
и внешние дочерние программы этой проверкой не перехватываются. Защита действует
только внутри benchmark worker и не меняет сетевые функции работающего сервиса.
Для импортированного noScribe эта политика задним числом не заявляется.

Без проверенного человеком текста WER остаётся `null`. Без временной разметки
спикеров DER остаётся `null`. Пунктуацию и целостность разговорных реплик пока
проверяйте прослушиванием на полных встречах.

## Подготовка кандидата WhisperX

Команды ниже выполняет оператор в `apps/local-voice-transcriber`, отдельно от
работающего data root. Они не переключают production-службу. Нужны Python 3.12,
около 3 ГБ загрузки и не менее 7 ГБ свободного места; CUDA необязательна.

```powershell
uv sync --dev --extra whisperx
uv run python deploy/install-whisperx-models.py --models-root ./data/benchmark-models
```

Установщик использует [whisperx-models.lock.json](../deploy/whisperx-models.lock.json):
immutable revisions и SHA-256 для каждого файла. Большие веса закреплены по
upstream LFS SHA-256, маленькие конфигурационные файлы — по SHA-256 полученных
байтов. В состав входят:

- CT2 [Whisper large-v3-turbo](https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo/tree/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf);
- русское выравнивание [wav2vec2](https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-russian/tree/2329100508896c6d9b157019803ab5601e6f3406);
- локальный VAD из [WhisperX 3.8.4](https://github.com/m-bain/whisperX/tree/095b36b5573ae2b6b7d0711d36c0e0c09df088d1);
- английский и русский `punkt_tab` из закреплённого
  [NLTK data](https://github.com/nltk/nltk_data/tree/550b6625bcef1f2abff2ff770a5a0d272c9c6b2a).

Файлы сначала проходят проверку в staging-каталоге. Готовые версии моделей
не исправляются на месте. Затем выполняется локальный `preflight`; только его
успех публикует отдельный `whisperx-pack.json`. Основной `asr-pack.json` и
активный профиль службы установщик не меняет. Восстановление после ошибки:
устраните причину и повторите команду; полностью проверенные пакеты используются
повторно. Неполный либо повреждённый уже опубликованный каталог версии требует
отдельного решения оператора и автоматически не перезаписывается.

Если нужна та же локальная диаризация, что у GigaAM, передайте
`--base-manifest <путь-к-asr-pack.json>`. Команда переносит только раздел
`diarization`; соответствующие относительные пути должны существовать в новом
model root. Для сравнения чистого ASR это не требуется. Runtime запускает только
локальные файлы; доставка моделей относится исключительно к установщику.

## Один исходный отрезок для всех профилей

### Опциональная доставка для установленного Windows-кандидата

Вместо изменения основной `.venv` оператор может подготовить отдельный runtime:

```powershell
.\deploy\install-whisperx-profile.ps1 -DataRoot E:\TranscriptionData
```

Wrapper ставит закреплённый extra `whisperx` в `runtimes/whisperx`, использует
отдельный Python из `python-runtime`, доставляет модели в `models` и выполняет
локальный preflight. Существующие `candidate.env.ps1`, стандартный launcher,
основная `.venv` и Windows-служба не изменяются. Скрипт не запускает приложение.
Перед подготовкой завершите текущую обработку и остановите основную службу либо
ручной процесс. Wrapper и готовый launcher проверяют состояние основной службы
и занятость настроенного порта до синхронизации зависимостей и до входа в Python.
При активном процессе они завершаются с ошибкой, не трогая runtime и voice index.
Для GPU явно передайте `-Device cuda -ComputeType float16`; драйверы и CUDA
оператор готовит отдельно.

После успешной подготовки появится `launch-whisperx.ps1`. Это явный запуск
WhisperX с прежними пользователями, заданиями и настройками data root:

```powershell
# После завершения активной обработки:
Stop-Service TranscriptionNextCandidateService
& E:\TranscriptionData\launch-whisperx.ps1
# После завершения ручного процесса возврат к основной службе:
Start-Service TranscriptionNextCandidateService
```

Не запускайте основной и optional процессы одновременно с одним data root.
Основная служба не переключается автоматически, в том числе при перезагрузке
Windows. Сначала выполните A/B-проверку; постоянное включение профиля является
отдельным операторским решением.

Чтобы разрешить оба проверенных движка в одном runtime с extra `whisperx`,
оператор оставляет `NEXT_ASR_MANIFEST=asr-pack.json` и задаёт
`NEXT_ALLOWED_ASR_MANIFESTS=whisperx-pack.json`. Пути относятся к `NEXT_MODELS_DIR`;
в обоих manifests должен быть один и тот же раздел `diarization`. Пользователь
выбирает только профиль из серверного списка; одновременной обработки несколькими
worker нет. Не разрешайте профиль до успешного локального preflight и A/B-проверки.

### Подготовка одинакового WAV

Сначала один раз извлеките 2:28–2:58. Пример использует уже установленный FFmpeg:

```powershell
New-Item -ItemType Directory -Force ./data/bench-input | Out-Null
& '<путь-к-ffmpeg.exe>' -nostdin -i '<запись.webm>' -ss 148 -t 30 -vn -ac 1 -ar 16000 -c:a pcm_s16le ./data/bench-input/meeting-148-178.wav
```

Передайте этот WAV всем сравниваемым движкам. Файл нельзя перезаписывать между
запусками. Для полной записи уберите `-ss` и `-t`. Исходные записи, выгрузки,
эталоны и отчёты храните внутри игнорируемого `data/`, а не в Git.

```powershell
uv run python scripts/benchmark-local.py `
  --wav ./data/bench-input/meeting-148-178.wav `
  --profile gigaam=E:/TranscriptionData/models/asr-pack.json `
  --profile whisperx=./data/benchmark-models/whisperx-pack.json `
  --output ./data/benchmark-001
```

По умолчанию model root каждого профиля — каталог его manifest. При другом
расположении используйте `--profile-root имя=каталог`; общий fallback задаётся
через `--models-root`. `--device cpu --compute-type int8 --threads 4 --batch-size 4`
явно фиксируют параметры WhisperX. GigaAM использует собственный ONNX CPU
runtime; одинаковый `--device` не означает одинаковые native kernels.
`--diarize` дополнительно измеряет движок из `diarization_engine` в manifest.
Поддерживаются Sherpa, Community-1 и Nemotron. Для Community-1 и Nemotron
измеряется обычная дорожка с наложениями. Если пакет отсутствует, время и оценка
диаризации остаются `null`.

Для WER добавьте `--reference ./data/bench-input/reference.txt`. Эталон должен
дословно соответствовать тому же отрезку. Нормализация WER: Unicode NFKC,
нижний регистр и слова без пунктуации; пунктуацию и вопросы сравнивайте отдельно.
Профиль с отсутствующим manifest отмечается `unavailable`; ошибка runtime и
превышение лимита времени — `failed` и `timeout`, с отдельным журналом. Уже
существующий каталог отчёта не перезаписывается.

## noScribe

noScribe остаётся независимым baseline. Запустите установленный noScribe на том
же WAV, сохраните HTML и отдельно измерьте полное время. Harness импортирует
его timestamp anchors без зависимости от legacy-сервиса:

```powershell
$sourceHash = (Get-FileHash ./data/bench-input/meeting-148-178.wav -Algorithm SHA256).Hash.ToLowerInvariant()
uv run python scripts/benchmark-local.py `
  --wav ./data/bench-input/meeting-148-178.wav `
  --profile gigaam=E:/TranscriptionData/models/asr-pack.json `
  --profile whisperx=./data/benchmark-models/whisperx-pack.json `
  --noscribe-html ./data/bench-input/noscribe.html `
  --noscribe-source-sha256 $sourceHash `
  --noscribe-seconds 42.5 `
  --reference ./data/bench-input/reference.txt `
  --output ./data/benchmark-002
```

`42.5` — пример: замените фактическим измерением либо уберите параметр.
Импорт получает статус `imported` и явную отметку, что совпадение исходника
подтвердил оператор. SHA-256 HTML тоже сохраняется. Время не выводится из
таймкодов транскрипта. Отсутствие noScribe обозначается
`unavailable`, а не нулевым временем или успешным распознаванием.

## Эталон голосов и внешний контроль

Для DER передайте `--speaker-reference reference-speakers.json` и
`--speaker-reference-source-sha256 <SHA-256 WAV>`. Эталон — JSON-массив
интервалов полной встречи с целыми `start_ms`, `end_ms` и строковым `speaker`.
Наложения задаются несколькими интервалами, тишина — отсутствием интервалов.
Для клипов целиком без речи используйте `[]`. DER там не определён, а
`false_alarm_in_silence_ms` показывает время ложной речи. Отчёт считает пропуски,
ложную речь и путаницу спикеров после глобального сопоставления меток. Расчёт
повторяется без допуска и с 250 мс вокруг границ, по 125 мс в каждую сторону.
[Определение допуска в pyannote.metrics](https://pyannote.github.io/pyannote-metrics/reference.html)

Для сравнения с ElevenLabs сохраните готовый JSON пакетного Scribe на том же WAV
и передайте `--scribe-json <файл> --scribe-source-sha256 <SHA-256 WAV>`.
`--scribe-seconds` можно указать, если время измерено отдельно. Скрипт читает
готовый JSON с таймкодами слов и метками спикеров. Он не загружает аудио и не
вызывает API. DER этого варианта считается по интервалам слов, поэтому пропуски
между словами отличаются от обычных дорожек моделей. [Формат пакетного ответа Scribe](https://elevenlabs.io/docs/api-reference/speech-to-text/convert)

## Решение по результатам

Просмотрите `report.json` и отдельные `gigaam.json`, `whisperx.json`,
`noscribe.json`. Сравните слова, вопросы, границы фраз, перемотку и короткие
реплики в исходном аудио. Зафиксируйте победителя на нескольких встречах;
отдельно решите, подходит ли задержка диаризации. Прежде чем менять активный
профиль службы, сохраните прежний manifest и возможность возврата к GigaAM.
