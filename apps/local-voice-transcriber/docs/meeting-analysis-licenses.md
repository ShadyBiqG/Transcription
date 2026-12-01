# Лицензии конфигурации локального анализа v1

Проверка: 29 октября 2026 года. Область — управляемый CPU `llama-server` и официальные
Qwen GGUF из проведённого эксперимента. Это проверка конкретных источников и
содержимого архива, а не полная юридическая приёмка приложения, датасетов модели
или всех транзитивных компонентов бинарной поставки. Ничего не устанавливалось.

## Зафиксированное происхождение

| Компонент | Версия / revision | Артефакт и проверка |
|---|---|---|
| llama.cpp | release `b11982`; полный commit `8a199ad31a7eb27d5a46a6b08026176d82bc9894` | Windows CPU x64 ZIP; SHA256 `20cd898fafc269657df8de946b06ef37dcf6b783dfa43d28ac6d187bb6ebfe1e` |
| Qwen3-8B GGUF | официальный `Qwen/Qwen3-8B-GGUF`, revision `7c41481f57cb95916b40956ab2f0b139b296d974` | `Qwen3-8B-Q4_K_M.gguf`, 5 027 783 488 bytes; SHA256 `d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785` |
| Qwen3-0.6B GGUF | официальный `Qwen/Qwen3-0.6B-GGUF`, revision `23749fefcc72300e3a2ad315e1317431b06b590a` | контрольный `Qwen3-0.6B-Q8_0.gguf`, 639 446 688 bytes; upstream SHA256 `9465e63a22add5354d9bb4b99e90117043c7124007664907259bd16d043bb031` |

Источники: [llama release](https://github.com/ggml-org/llama.cpp/releases/tag/b11982),
[дерево точного commit](https://github.com/ggml-org/llama.cpp/tree/8a199ad31a7eb27d5a46a6b08026176d82bc9894),
[Qwen8B pinned files](https://huggingface.co/Qwen/Qwen3-8B-GGUF/tree/7c41481f57cb95916b40956ab2f0b139b296d974),
[Qwen0.6B pinned files](https://huggingface.co/Qwen/Qwen3-0.6B-GGUF/tree/23749fefcc72300e3a2ad315e1317431b06b590a).
Размеры и модельные SHA взяты из HF metadata; контроль 8B ранее подтвердился
локальным SHA. Версия исполняемого llama ранее измерена как
`0.8.0-dev (build 11982, commit 8a199ad31)`, Clang 20.1.8 / Windows x86_64.

Сохранённые доказательства находятся в `data/analysis-development/licenses/`:
`source-manifest.json` содержит URL, размер, SHA256 скачанных текстов и ошибки
запросов; `llama-tree.json` — pinned дерево; `llama-binary-inventory.json` — все
52 файла ZIP, SHA256 распакованных файлов и статические PE imports. Лицензии
скачивались отдельно, исходный ZIP не изменён. Неудачный запрос к несуществующему
`build.yml` не используется: реальный workflow — `release.yml`.

## Подтверждённые основные лицензии

**llama.cpp: MIT**, Copyright (c) 2023–2026 The ggml authors. Лицензия разрешает
использование, изменение и распространение, включая коммерческое; при передаче
копий или существенных частей требуется сохранить copyright и текст разрешения.
Сохраняется отказ от гарантий. Специальной лицензии на веса модельный runtime не
выдаёт: её нужно проверять отдельно. [LICENSE точного commit](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/LICENSE).

**Оба официальных GGUF Qwen: Apache-2.0**, Copyright 2025 Alibaba Cloud.
Получены полные `LICENSE` из обоих pinned model repositories; это проверка
самих GGUF-репозиториев, а не перенос лицензии только с базовой модели. Отдельного
`NOTICE` в списках файлов этих revisions нет. Для распространения сохранить
лицензию и релевантные атрибуции; отмечать собственные изменения и сохранять
уведомления, если они появляются в поставляемом производном наборе. Apache-2.0
содержит условия патентного разрешения и его прекращения, не даёт права на товарные
знаки и не предоставляет гарантий. В проверенных текстах нет отдельного ограничения
«только некоммерчески» или порога числа пользователей. Полные условия:
[8B LICENSE](https://huggingface.co/Qwen/Qwen3-8B-GGUF/blob/7c41481f57cb95916b40956ab2f0b139b296d974/LICENSE),
[0.6B LICENSE](https://huggingface.co/Qwen/Qwen3-0.6B-GGUF/blob/23749fefcc72300e3a2ad315e1317431b06b590a/LICENSE).

Это позволяет обосновать выбранный тип локального использования по основным
лицензиям. Проверка не устанавливает права на каждую запись для анализа, исходные
обучающие данные или каждый сгенерированный результат. Контрольная 0.6B не становится
рекомендованной моделью по качеству только из-за подтверждённой лицензии.

## Что находится в Windows runtime и что ещё не закрыто

В ZIP присутствует `libomp.dll` и файл `LICENSE-LLVM-OpenMP`. Последний сохранён
без изменений как `bundled-LICENSE-LLVM-OpenMP.txt`, SHA256
`fdad1758a9e1f9d5a81e18879b3406772115edc92c24bfa36b70c654f325e8e4`.
Он содержит Apache-2.0 с LLVM Exceptions и legacy LLVM/Intel уведомления. Его нужно
передавать вместе с бинарником, сохраняя весь текст. Нельзя автоматически переносить
исключение для встроенных object-code фрагментов на отдельно поставляемую DLL.
Точная ревизия исходников собранной `libomp.dll` из архива не доказана одним лишь
именем лицензии; подтверждён фактически приложенный текст.

Отдельного корневого MIT `LICENSE` и полного набора third-party notices в ZIP нет.
Поэтому сам факт официального download не делает ZIP завершённым notice bundle.
MIT-текст проекта получен отдельно; при формировании своей поставки его следует
приложить. Текущий v1 указывает на заранее установленный runtime, а не встраивает
модели и ZIP в пакет приложения.

Статические PE imports подтверждают зависимости `llama-server.exe` →
`llama-server-impl.dll` → `llama-common.dll`, `mtmd.dll`, `llama.dll`, `ggml*`;
CPU haswell backend импортирует `libomp.dll`. Также используются Windows DLL,
`VCRUNTIME140.dll`, `VCRUNTIME140_1.dll`, `MSVCP140.dll` и UCRT. Они не лежат в
проверенном ZIP. Условия Windows/Visual C++ Runtime независимы от MIT llama.
При необходимости собственной поставки MS DLL нужны отдельные права и подходящий
Redistributable, а не копирование найденных системных DLL.
[Microsoft о распространении VC++ runtime](https://learn.microsoft.com/cpp/windows/redistributing-visual-cpp-files).
Проверка PE не охватывает delay-load, динамический LoadLibrary, статически
включённый код и наличие прав на установленную ОС.

Проверены следующие уведомления vendored-кода в точном llama commit:

| Компонент | Подтверждённый текст | Действие при своей поставке |
|---|---|---|
| nlohmann/json | MIT, Niels Lohmann | Сохранить copyright и MIT |
| cpp-httplib | MIT, yhirose | Сохранить copyright и MIT |
| rotate-bits | MIT, William Casarin | Сохранить copyright и MIT, если компонент входит в сборку |
| xxHash | BSD-2-Clause, Yann Collet | Сохранить copyright, условия и disclaimer в сопроводительных материалах |
| sha256 | Public domain, Igor Pavlov | Сохранён исходный текст; не объявлять его лицензией всего хеширующего кода |
| sha1 | Public domain, Steve Reid | Подтверждено уведомлением в `sha1.c` |
| sheredom/subprocess.h | Unlicense / public-domain dedication | Сохранить полный текст уведомления |
| stb_image.h | выбор MIT или public domain | Для notice bundle можно выбрать MIT и сохранить его текст |

Источники: [json license](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/licenses/LICENSE-jsonhpp),
[httplib license](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/vendor/cpp-httplib/LICENSE),
[hash sources](https://github.com/ggml-org/llama.cpp/tree/8a199ad31a7eb27d5a46a6b08026176d82bc9894/vendor/hash),
[subprocess header](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/vendor/sheredom/subprocess.h),
[stb header](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/vendor/stb/stb_image.h).
Это проверенные тексты, а не доказательство точного перечня включённых object files.

**BoringSSL требует отдельного учёта.** Windows CPU release workflow включает
`LLAMA_BUILD_BORINGSSL=ON`; pinned httplib CMake задаёт версию `0.20261020.0` и
подключает её LICENSE через механизм embedded licenses. Из первичного Google
repository получен LICENSE именно этого tag: Apache-2.0 плюс раздел о поддерживающем
тестовом коде, который сам текст исключает из libcrypto/libssl. Однако наличие
нужного уведомления в готовой DLL и точное соответствие build provenance этой
сборки не подтверждены исчерпывающей аттестацией. Отсутствие внешней TLS DLL в PE
не доказывает отсутствие статического TLS-кода.
[Windows workflow](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/.github/workflows/release.yml),
[httplib CMake](https://github.com/ggml-org/llama.cpp/blob/8a199ad31a7eb27d5a46a6b08026176d82bc9894/vendor/cpp-httplib/CMakeLists.txt),
[BoringSSL LICENSE tag 0.20261020.0](https://boringssl.googlesource.com/boringssl/+/refs/tags/0.20261020.0/LICENSE).

**Встроенный llama web UI не полностью проверен.** Workflow загружает отдельно
собранные UI assets, а server CMake линкует `llama-ui`. В pinned `tools/ui/package.json`
есть дополнительные frontend зависимости. Полный license/SBOM этих assets, всех
транзитивных npm-компонентов, а также иных статических зависимостей ZIP здесь не
получен. То, что v1 обращается к loopback API и не пользуется web UI, не удаляет
встроенные assets из распространяемого бинарника. Также не выполнен полный аудит
Python/ASR-зависимостей уже существующего приложения.

## Отклонённые исследовательские кандидаты

Colibri v2.0.0 и `Kreuzzelg/qwen36-35b-a3b-colibri-i4-gs64` не поддерживаются runtime
v1; выводы об их лицензиях не являются разрешением включить их вместо llama/GGUF.

Для [Colibri v2.0.0](https://github.com/JustVugg/colibri/tree/v2.0.0) получены
`LICENSE` Apache-2.0, `NOTICE` Vincenzo Fornaro и `THIRD_PARTY_NOTICES.md` с отдельными
компонентами и условиями. Полный состав Windows-бинарников и всех включённых
backend-зависимостей этой поставки не проверен; root Apache не покрывает их
автоматически.

У [Kreuzzelg pinned revision](https://huggingface.co/Kreuzzelg/qwen36-35b-a3b-colibri-i4-gs64/tree/c619aa594ad1e70af82168fb6b4878427896e21c)
README metadata заявляет `apache-2.0` и базовую модель Qwen. В списке файлов этой
сторонней квантизации отдельного LICENSE/NOTICE нет. Это подтверждённое заявление
упаковщика, а не завершённая проверка его прав и notice obligations. Не заменять
этот пробел ссылкой только на лицензию исходной Qwen.

## Условия использования и статус проверки

Для текущего локального v1: сохранять идентичность runtime/model и их лицензии;
использовать модель с подтверждённым происхождением; не подменять модель в конфиге
без повторной проверки. Собственная модификация/квантизация должна явно отмечаться.
Коммерческое использование не запрещено проверенными основными MIT/Apache текстами,
но условия сторонней бинарной поставки остаются отдельной частью проверки.

Перед передачей своей готовой поставки runtime/весов другому лицу требуется собрать
полный notice bundle для фактически включённых компонентов и проверить Microsoft
Redistributable/OS условия, embedded UI и статические зависимости. При появлении
нового upstream NOTICE сохранять его; отсутствие такого файла в текущем pinned
model repository не разрешает удалять уведомления из других поставляемых частей.
Оригинальные copyright/disclaimer и текст лицензий не заменять этим пересказом.

Можно обоснованно считать **проверенными основные лицензии llama source и двух
официальных GGUF, наличие OpenMP notice и перечисленные vendor-тексты**. Нельзя
считать закрытой полную юридическую приёмку Windows ZIP, стороннего Colibri/MoE,
встроенного web UI, ОС/VC runtime и всего существующего приложения. Статус OpenSpec
tasks этим документом не изменяется.
