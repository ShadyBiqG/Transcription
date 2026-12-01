# Установка и восстановление Speakr

Инструкция описывает подготовку чистой установки и параметры действующего сервера. Список моделей и порядок работы с голосовыми профилями приведены в [руководстве Speakr](README.md).

## Что установлено на сервере

| Компонент | Действующая конфигурация |
| --- | --- |
| Хост | Windows Server 2022 Standard, сборка 20348. Docker Desktop `4.96.3.244472` с WSL 2, Docker Engine `29.9.2`, Docker Compose `5.6.1`. Для запуска нужен PowerShell 7.2 или новее. |
| Веб-приложение | Speakr `0.11.3`, образ `transcription-speakr-voice-check:0.11.3-2` с поправкой проверки голосовых профилей. Доступ на сервере по `http://127.0.0.1:8020`. Адрес в локальной сети задаётся отдельным файлом. |
| ASR | WhisperX ASR Service `0.5.0`, локальный образ `transcription-speakr-whisperx-gigaam:0.5.0-3`. В образ добавлены `onnx-asr==0.12.0`, GigaAM v4 и Linux CPU-сборка NeMo-Speech.cpp `0.3.0`. |
| База | PostgreSQL `17.12`, `C.UTF-8` для сортировки и преобразования регистра, в том числе имён с кириллицей. |

Все три контейнера используют проект Compose `transcription-speakr-pilot`. Базовые образы закреплены по SHA-256 в [Compose](compose.yaml), [Dockerfile ASR](asr/Dockerfile) и [Dockerfile Speakr](speakr/Dockerfile). Docker Desktop уже работает на этом сервере. Docker поддерживает Desktop на клиентских версиях Windows. Для нового серверного хоста используйте Linux Docker Engine с Compose и адаптируйте привязки каталогов и способ передачи секретов к целевой ОС. [Требования Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/#system-requirements)

## Подготовка файлов моделей

На сервере корень моделей — `E:\TranscriptionData\models`. Если нужен другой каталог, задайте `$env:SPEAKR_PILOT_MODELS_ROOT` перед запуском. Перенесите из резервной копии или скачайте указанные файлы и сохраните их в точности по следующим путям относительно корня моделей.

| Каталог | Файлы | Источник |
| --- | --- | --- |
| `asr/gigaam-v3-e2e-ctc-322c3b29` | `config.json`, `v3_e2e_ctc.onnx`, `v3_e2e_ctc_vocab.txt` | [ONNX-пакет GigaAM v3, ревизия 322c3b29](https://huggingface.co/istupakov/gigaam-v3-onnx/tree/322c3b29492673eb7d0b434bfa9dfb8653e34d02) |
| `asr/gigaam-v4-rnnt-e9bbf2e7` | `v4_rnnt.ckpt`, `v4_rnnt_raw_tokenizer.model`, `v4_rnnt_e2e_tokenizer.model`, `vad.ckpt` | [Официальный CDN](https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM/) · [Код GigaAM, ревизия e9bbf2e7](https://github.com/salute-developers/GigaAM/tree/e9bbf2e773eedd217c6f0d3b89b9728c41332b7d) |
| `vad/silero-v6-b3e3ee3c` | `silero_vad.onnx` | [Silero VAD v6.2, ONNX-файл](https://github.com/snakers4/silero-vad/blob/v6.2/src/silero_vad/data/silero_vad.onnx) |
| `diarization/nemotron-3-f667ed73-cpu-0.2.0` | `model.gguf` | Скачайте `Nemotron-3-Diarization.q8_0.gguf` и сохраните под именем `model.gguf`. [Nemotron 3, ревизия f667ed73](https://huggingface.co/nvidia/Nemotron-3-Diarization/tree/f667ed73aee57d40cc39428eb768b4fd87a0a29e) |

Сверьте SHA-256 командой `Get-FileHash -Algorithm SHA256`. Суммы для GigaAM и Silero находятся в [манифесте](asr/model-pack.json). Для `model.gguf` ожидается `08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1`. ASR также проверяет эти суммы при использовании моделей. Имя каталога Nemotron сохранилось от первоначальной Windows-сборки `0.2.0`. В контейнере выполняется Linux-сборка `0.3.0`, которую сценарий берёт из `.local/nemotron-linux` или скачивает из закреплённого релиза. [NeMo-Speech.cpp 0.3.0](https://github.com/NVIDIA/NeMo-Speech.cpp/releases/tag/v0.3.0)

Whisper, Podlodka и pyannote скачивают веса в Docker-том `whisperx-cache` при первом использовании. Для диаризации и голосовых профилей подготовьте [доступ к моделям Hugging Face](README.md#голосовые-профили).

## Первый запуск на Windows

1. Откройте PowerShell от имени оператора Docker. Перейдите в `apps/local-voice-transcriber/deploy/speakr` в рабочей копии проекта. Убедитесь, что Docker использует Linux-движок (`docker info --format '{{.OSType}}'` выводит `linux`).
2. Для доступа из локальной сети создайте `.local/compose.lan.yaml` рядом с `Start-SpeakrPilot.ps1`. Подставьте адрес сервера вместо адреса из примера. Сценарий подключит этот файл к основной конфигурации Compose.
3. Загрузите образы, сохраните токен Hugging Face и запустите контейнеры.

```powershell
docker pull learnedmachine/speakr:0.11.3@sha256:e97f9362a5b2b96ddc0e2a7d646fbf535994b80b70021c97438d84b46d68d35e
docker pull learnedmachine/whisperx-asr-service:0.5.0@sha256:d7369c946aa14fbc316357a95d6378fcd2e20ec2144a37a7676c9f7981ef7059
docker pull postgres:17.12-bookworm@sha256:837bed18782820fe967067cb5328b02b0d9992c1be9a37ee0c9c492cfc03af3b
.\Start-SpeakrPilot.ps1 -SetHuggingFaceToken
.\Start-SpeakrPilot.ps1
```

Пример `.local/compose.lan.yaml` с адресом для документации.

```yaml
services:
  speakr:
    ports:
      - "192.0.2.10:8020:8899"
    environment:
      APP_BASE_URL: http://192.0.2.10:8020
```

Сценарий генерирует начальный пароль администратора, ключ сессии и пароль PostgreSQL. Секреты лежат в `.local` и зашифрованы Windows DPAPI для текущей учётной записи и машины. Для входа в новую базу выполните `.\Start-SpeakrPilot.ps1 -ShowAdminPassword` в локальном терминале. Если пароль уже меняли через Speakr, используйте действующий пароль.

При переносе на чистый Windows-хост создайте входящее правило из PowerShell администратора. Для действующего IP и подсети применили следующие параметры.

```powershell
$speakrLanAddress = Read-Host 'IP сервера Speakr в локальной сети'
$speakrClientSubnet = Read-Host 'Разрешённая подсеть клиентов в формате CIDR'
New-NetFirewallRule -DisplayName 'Speakr Pilot LAN TCP 8020' -Direction Inbound `
    -Action Allow -Profile Private -Protocol TCP -LocalPort 8020 `
    -LocalAddress $speakrLanAddress -RemoteAddress $speakrClientSubnet
```

## Настройки в Speakr

После первого входа откройте админку и выставьте настройки рабочей базы.

- В **Моделях транскрипции** выберите **GigaAM v4 RNN‑T + Nemotron** (`gigaam-v4-rnnt-nemotron`) по умолчанию. Оставьте в списке профили из [таблицы моделей](README.md#выбор-модели-распознавания). Для ручного выбора числа спикеров при загрузке или повторной обработке выберите вариант с Community‑1. Внутренний параметр `DEFAULT_MODEL=large-v3-turbo` в ASR используется для прямых запросов без указания модели. При работе из интерфейса модель определяет Speakr.
- В системных настройках задайте таймаут ASR `3600` секунд. В действующей базе самостоятельная регистрация включена, подтверждение почты выключено, список разрешённых доменов пуст. Начальное значение `ALLOW_REGISTRATION` в Compose выключено. Регистрацию включили после запуска через Speakr.
- Для групповых папок включите `enable_folders` в системных настройках. Создайте группу и добавьте её администратора, затем создайте папку с автоматическим доступом для этой группы. На действующем сервере группа и папка называются **Командные встречи**. Подсказки логинов включены через `USER_SEARCH_SCOPE=everyone` в Compose и одноимённую настройку в рабочей базе.
- Для воспроизведения настройки Ambrose и резюме выполните `.\Start-SpeakrPilot.ps1 -OpenAIModel 'gpt-4o-mini'` и введите ключ в скрытое приглашение. В действующем контейнере включены Ambrose и многошаговый режим, автоматическое резюме для новых пользователей по умолчанию выключено. Поисковые эмбеддинги вычисляются локально. При запросе к текстовой модели Speakr передаёт необходимый текст в OpenAI. [Конфигурация моделей Speakr](https://murtaza-nasir.github.io/speakr/admin-guide/model-configuration/)

При обновлении существующей базы [register_models.sql](asr/register_models.sql) добавляет недостающие варианты GigaAM в сохранённый список моделей. Из каталога развёртывания выполните команду, проверьте список в интерфейсе и выставьте модель по умолчанию в **Моделях транскрипции**.

```powershell
Get-Content -Raw -Encoding utf8 .\asr\register_models.sql |
    docker exec -i transcription-speakr-pilot-postgres-1 psql -X -U speakr -d speakr `
        --single-transaction -v ON_ERROR_STOP=1 -f -
```

## Восстановление данных и проверка

Для восстановления существующего экземпляра нужен дамп PostgreSQL, копии томов загрузок и рабочих файлов, модельные пакеты и доступ к секретам. Сохраните имя Compose-проекта, если подключаете его к существующим томам. При переносе на другую машину подготовьте секреты заново. Восстановите логический дамп в пустую базу с паролем из нового локального конфига до первого запуска веб-приложения. Для подключения прежнего физического тома PostgreSQL требуется соответствующий ему пароль. Имена томов перечислены в [руководстве](README.md#хранение-и-эксплуатация).

```powershell
docker ps --filter 'label=com.docker.compose.project=transcription-speakr-pilot'
(Invoke-WebRequest -Uri 'http://127.0.0.1:8020/login').StatusCode
```

Ожидаются три запущенных контейнера, статус `healthy` у PostgreSQL и ASR и HTTP `200` на странице входа. С компьютера в разрешённой подсети проверьте LAN-адрес. Для сквозной проверки загрузите короткую русскую запись с двумя голосами, проверьте текст, таймкоды и спикеров. Затем сохраните имя и проверьте подсказку на отдельной записи того же голоса. Проверку Nemotron выполняйте с пустыми полями количества спикеров.
