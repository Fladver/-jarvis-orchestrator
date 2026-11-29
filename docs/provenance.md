# Происхождение решений и исходных материалов

Jarvis Orchestrator — новая реализация внешнего оркестратора на Python. Исходные runtime-модули пяти изученных проектов в этот репозиторий не переносились. Из аудита взяты требования, полезные механизмы и сценарии отказа; код планировщика, хранилища, запуска процессов, Git-интеграции и интерфейсов написан заново.

Это отдельный проект. Работа над ним не означает, что перечисленные ниже upstream-репозитории или их пользовательские форки получили исправления. Здесь также нет объединённой сборки пяти приложений: Codex CLI запускается как отдельно установленный инструмент, а протокол и конфигурация Jarvis принадлежат этому репозиторию.

## Зафиксированные версии

Основа — сравнительный аудит от **29 ноября 2026 года**. Для каждого проекта зафиксирован полный SHA, а не изменяемое имя ветки. Локальные `HEAD` аудитных checkout и файлы `LICENSE` на этих коммитах повторно сверены при подготовке документа. Ссылки на дефекты в [карте аудита](audit-mapping.md) ведут на эти же снимки исходников в форках пользователя.

| Проект и исходный репозиторий | Изученный форк и ветка | Полный SHA | Лицензия корневого `LICENSE` на этом SHA |
| --- | --- | --- | --- |
| [codex-local — Marks20770/codex-local](https://github.com/Marks20770/codex-local) | [Fladver/codex-local](https://github.com/Fladver/codex-local), `local/llms` | [`629c4fa7b74d8deae2cdedadee61ebaa1c447c57`](https://github.com/Fladver/codex-local/tree/629c4fa7b74d8deae2cdedadee61ebaa1c447c57) | [Apache-2.0](https://github.com/Fladver/codex-local/blob/629c4fa7b74d8deae2cdedadee61ebaa1c447c57/LICENSE) |
| [Every Code — just-every/code](https://github.com/just-every/code) | [Fladver/code](https://github.com/Fladver/code), `main` | [`dd8a84a21b04686e4b5c71fecba582d847d2b277`](https://github.com/Fladver/code/tree/dd8a84a21b04686e4b5c71fecba582d847d2b277) | [Apache-2.0](https://github.com/Fladver/code/blob/dd8a84a21b04686e4b5c71fecba582d847d2b277/LICENSE) |
| [Oh My Codex — Yeachan-Heo/oh-my-codex](https://github.com/Yeachan-Heo/oh-my-codex) | [Fladver/oh-my-codex](https://github.com/Fladver/oh-my-codex), `main` | [`cfe486210749386678b564fbd696cce2cae72ad9`](https://github.com/Fladver/oh-my-codex/tree/cfe486210749386678b564fbd696cce2cae72ad9) | [MIT](https://github.com/Fladver/oh-my-codex/blob/cfe486210749386678b564fbd696cce2cae72ad9/LICENSE) |
| [codex-workflows — Blumenwagen/codex-workflows](https://github.com/Blumenwagen/codex-workflows) | [Fladver/codex-workflows](https://github.com/Fladver/codex-workflows), `main` | [`01b46605d2f772382f3f946a78075ebc036a0e9b`](https://github.com/Fladver/codex-workflows/tree/01b46605d2f772382f3f946a78075ebc036a0e9b) | [MIT](https://github.com/Fladver/codex-workflows/blob/01b46605d2f772382f3f946a78075ebc036a0e9b/LICENSE) |
| [LightWorker — ncepuee/LightWorker](https://github.com/ncepuee/LightWorker) | [Fladver/LightWorker](https://github.com/Fladver/LightWorker), `main` | [`469785da6281a06b6dbfabf1f070d06da2e38f27`](https://github.com/Fladver/LightWorker/tree/469785da6281a06b6dbfabf1f070d06da2e38f27) | [MIT](https://github.com/Fladver/LightWorker/blob/469785da6281a06b6dbfabf1f070d06da2e38f27/LICENSE) |

Таблица описывает лицензии исходных проектов на изученных версиях. Она не подменяет лицензию этого репозитория и не утверждает, что все вложенные зависимости upstream имеют ту же лицензию. Тексты чужих лицензий и уведомлений не изменялись в рамках этой работы.

## Какие механизмы повлияли на реализацию

| Источник | Полезный механизм | Решение в Jarvis | Граница заимствования |
| --- | --- | --- | --- |
| codex-local | Дочерние агенты с профилями и обратной связью о результате. Рабочий `spawn_agent` следует отличать от компонентов, существующих только в design document. | Явные роли, выбранная модель и `reasoning_effort` передаются адаптеру CLI; неизвестные поля определения отклоняются. | Не переносились Rust-обработчик, TUI, профили Codex и проектируемые `ContextLedger`/`SummaryJob`. |
| Every Code | Отдельные worker-процессы, рабочие деревья Git, фазы автономной работы, ограничение попыток и проверка завершения. | Отдельные worktree для каждой попытки, сохранение результатов, ограниченный жизненный цикл процесса, независимые команды проверки. | Не переносились Auto Drive coordinator, модельная diagnostics, TUI, CLI других провайдеров и автоматический выбор модели самим координатором. |
| Oh My Codex | Владение задачей, блокировки, явные зависимости, привязка evidence к Git-состоянию, строгий вариант финальной проверки. | Токены владельца и транзакционные переходы в SQLite, блокировка координатора, receipts проверки для конкретного HEAD. | Не переносились auth slots, hotswap, tmux/native runtime, Ultragoal/Ralplan и формат самоотчётов OMX. |
| codex-workflows | Внешний workflow-движок, описание графа, MCP-доступ, повторные попытки и резервирование бюджета. | Строгое JSON-определение, DAG, CLI и stdio MCP, отдельные попытки, учёт наблюдаемого расхода до обработки конечной ошибки. | Не переносились JavaScript runtime, `run.json` persistence, workflow packs и loop/vote/discover/map DSL. |
| LightWorker | Локальный scheduler со SQLite, роли задач, зависимости, worktree и наблюдаемое состояние. | Долговечные run/task/attempt записи, общий лимит активных попыток в одном state directory, итоговая интеграционная ветка. | Не переносились native bridge, dashboard, gateway routing, rewrite proxy, image-задачи и очистка истории с удалением зависимостей. |

Привязка каждого решения к исходному участку и регрессионному сценарию приведена в [audit-mapping.md](audit-mapping.md). Архитектурные сходства не означают идентичность API, форматов состояния или поведения при восстановлении.

## Что служит доказательством

Аудит включал чтение исходников на зафиксированных SHA, штатные тесты там, где среда позволяла их выполнить, и ограниченные воспроизведения на временных репозиториях и фиктивных worker-процессах. Некоторые выводы были статическими; Git-репродукция не выдаётся за запуск собранного Every Code. Для Rust-проектов отсутствие Cargo ограничивало проверку сборки. В выбранных проверках OMX часть сценариев зависела от отсутствующего `omx-runtime`.

Регрессии Jarvis написаны для новой реализации. Они проверяют конкретные свойства, например сохранение staged-файлов или остановку потомка по таймауту. Их успех не является свидетельством исправления чужого кода, прохождения всех upstream-тестов или отсутствия других ошибок. Проверки используют временные Git-репозитории, локальные процессы и fake CLI; настоящие модельные запросы, платная авторизация и Unity/Android pipeline в них не выполняются.

## Граница первой версии

Первая версия — ядро для **Linux/WSL** с Python, Git, SQLite, CLI и stdio MCP. Dashboard, переключение аккаунтов и hotswap не реализованы. Учёт токенов ограничивает допуск новых попыток и учитывает полученные события; он не является денежным лимитом биллинга модели и не управляет серверной квотой подписки. Совместимость установленного Codex CLI и доступность выбранных моделей проверяются отдельно.
