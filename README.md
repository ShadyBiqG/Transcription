# Speakr

Основная ветка проекта содержит конфигурацию развёртывания Speakr. Рабочая связка — **GigaAM v4 RNN-T + Nemotron**. В списке моделей доступны варианты с pyannote Community‑1. Транскрибация, диаризация и голосовые эмбеддинги рассчитываются локально.

- [Настройка и эксплуатация Speakr](apps/local-voice-transcriber/deploy/speakr/README.md)
- [Установка и восстановление](apps/local-voice-transcriber/deploy/speakr/INSTALL.md)
- [Docker Compose](apps/local-voice-transcriber/deploy/speakr/compose.yaml)
- [Шаблон протокола встречи](apps/local-voice-transcriber/deploy/speakr/meeting-summary-prompt.txt)

## Прежние приложения

- [Transcription Next](https://github.com/ShadyBiqG/Transcription/tree/codex/transcription-next/apps/local-voice-transcriber) — отдельное локальное приложение с собственной установкой.
- [Сервис noScribe](https://github.com/ShadyBiqG/Transcription/tree/codex/legacy-noscribe) — прежний многопользовательский сервис для Windows.
