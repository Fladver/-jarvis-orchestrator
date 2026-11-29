# Проверка Jarvis Orchestrator 0.2.0

Дата обновления: **29 ноября 2026 года**. Этот документ отделяет текущие проверки версии 0.2.0 от исторического аудита 0.1.1. Реализованный контракт описан в [architecture.md](architecture.md), связь рисков с регрессиями — в [audit-mapping.md](audit-mapping.md). Успешный тест с fake executable не означает успешный вызов настоящей модели или установленного SDK.

## Текущий локальный checkpoint

Среда: Linux, **Python 3.12.14**, **Git 2.56.1**. После исправлений, обнаруженных native CI, и сквозных проверок обычного project/MCP сценария выполнен полный набор:

```text
python -m unittest discover -s tests -v

Ran 414 tests in 64.235s
OK (skipped=40)
```

Полный журнал: [test-results-0.2.0.txt](test-results-0.2.0.txt). Это результат локального release-кандидата, включая исправления Windows paths, CRLF, metadata и cleanup; он не приписывается ранее опубликованному commit. Пропуски относятся к реальным Windows/Darwin API и недоступному на этой машине PowerShell. Они не считаются успешной проверкой другой ОС. Linux-проверки прежнего ядра сохранены; переносимые Engine/Store/Git/MCP сценарии не отключены целиком на Windows/macOS.

Тесты используют временные Git-репозитории и application homes, SQLite, реальные локальные процессы, HTTP/stdio transport и fake Codex/SDK executables. Они не обращаются к model account, не изменяют реальную авторизацию и не устанавливают зависимости пользовательского проекта.

| Область | Проверенный контракт и основные регрессии |
| --- | --- |
| Подключение проекта и план | Read-only discovery, неизменяемый plan с profile digest/base SHA, отсутствие worker при prepare, запрет произвольных argv/permission/model полей, обязательность всех profile final checks. [test_product_service.py](../tests/test_product_service.py), [test_project.py](../tests/test_project.py). |
| Регистрация и применение | Повторная/конкурентная регистрация одного plan даёт один run; stale HEAD/profile требует нового плана; apply работает только с accepted result и чистым exact base; repeated apply распознаёт уже применённый exact result. [test_product_service.py](../tests/test_product_service.py). |
| Review и независимая проверка | Отдельный read-only reviewer, строгая JSON-схема и verdict gate, отрицательный review блокирует acceptance даже при успешных project tests; checks обязаны подтвердить неизменённый итоговый tree. [test_product_service.py](../tests/test_product_service.py), [test_engine.py](../tests/test_engine.py). |
| Адаптеры | Python unittest/pytest, JavaScript scripts/package managers, Cargo, .NET TRX, Unity NUnit XML и Gradle JUnit/build. Проверяются свежие bounded reports, положительное число реально выполненных тестов, ошибки, zero-tests и skipped-only outcomes; build/static check не выдаётся за tests. [test_project.py](../tests/test_project.py), [test_validation_adapters.py](../tests/test_validation_adapters.py). |
| Контекст, режимы и сравнение | Bounded tracked context, secret/path exclusions и provenance; routing по role/mode без выдуманных моделей; поддерживаемый effort и budget ceiling; сравнение совместимых запусков без выдуманной цены/quality score. [test_context.py](../tests/test_context.py), [test_routing.py](../tests/test_routing.py), [test_benchmark.py](../tests/test_benchmark.py). |
| Capability catalog | Fake app-server handshake/pagination, bounded output, timeout/cancel, проверка cache context и возраста, сохранение старых данных при ошибке, отсутствие автоматического live probe при status. Catalog не становится entitlement или подтверждённой ценой. [test_capabilities.py](../tests/test_capabilities.py). |
| Локальная панель | Loopback binding, bearer token, Host/Origin checks, ограниченный API сохранённых run и отмена через настоящие HTTP-запросы. [test_dashboard.py](../tests/test_dashboard.py). |
| Установка и удаление | Owned files/config, idempotence, отказ для edited/unowned paths, rollback при неудачном update, сохранение истории/auth/чужой конфигурации; fake homes и executables. [test_integration.py](../tests/test_integration.py), [test_installers.py](../tests/test_installers.py). |
| Git и артефакты | Dirty/ignored/unmerged данные, index flags, submodule state, patch identity, exact receipts, concurrent integration и export без перезаписи. Новые Windows layout-регрессии сохраняют полные длинные identifiers, читают legacy receipts и не меняют пользовательский Git config. [test_git_workspace.py](../tests/test_git_workspace.py), [test_git_audit.py](../tests/test_git_audit.py). |
| Процессы и locks | Gate до durable PID, timeout/cancel, bounded stdout/stderr/JSON, identity-safe cleanup, same-process и cross-process взаимное исключение, owner death. Linux использует настоящие process groups; Windows/Darwin native cases запускаются только на их ОС. [test_process.py](../tests/test_process.py), [test_locks.py](../tests/test_locks.py), [test_runtime_audit.py](../tests/test_runtime_audit.py). |
| Состояние и recovery | Slots, fencing, bounded attempts, token reservations/unknown usage, guards неснятых receipts, unknown-schema rejection, crash recovery и сохранение подготовленного результата. [test_storage.py](../tests/test_storage.py), [test_engine_recovery.py](../tests/test_engine_recovery.py). |
| CLI/MCP | Строгие inputs, компактные replies, bounded history, повторный launch и owned coordinator, worker/operator boundary, сохранённый low-level API и новые project tools. [test_cli_mcp.py](../tests/test_cli_mcp.py), [test_interfaces_audit.py](../tests/test_interfaces_audit.py). |

## Установленный пакет и GitHub CI

[Workflow Tests](../.github/workflows/test.yml) содержит Linux Python **3.11, 3.12, 3.13**, а также **native Windows и macOS с Python 3.12**. Linux/Windows устанавливают пакет без runtime dependencies; macOS явно устанавливает extra `[macos]` с `psutil`. Native regression step исполняется также после сбоя smoke, чтобы первая ошибка не скрывала остальные platform failures.

[installed_smoke.py](../tests/installed_smoke.py) запускается с `python -I` и проверяет, что импорт идёт из установленного пакета. Он проверяет наличие skill/UI/validation resources, выполняет command worker, snapshot, final check и patch export. Затем fake Codex проходит проектный путь: enrollment → plan → registration → implement/review → final tests → explicit apply. Source остаётся неизменённым до отдельного apply.

Локально заново собран wheel 0.2.0 и установлен в отдельное venv. Installed smoke вернул `accepted` для low-level и project сценариев, `source_preserved_until_apply: true`, `resources: present`. Offline DAG/retry demo также завершился `accepted`. [test_product_interfaces.py](../tests/test_product_interfaces.py) дополнительно проходит настоящий background MCP путь до apply, повторный execute из другого сеанса, malformed/null arguments, русский контекст и закрытие stdout без traceback.

| Проверка версии 0.2.0 | Наблюдаемый результат |
| --- | --- |
| Первый опубликованный [CI 46294652628](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46294652628), commit `e28039b6` | Linux Python 3.11/3.12/3.13 прошли установку, installed smoke, unittest и offline demo. Этот результат относится к указанному commit, не к последующим исправлениям. |
| Второй [CI 46295765135](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46295765135), commit `c7dc7fb7` | Installed smoke прошёл на Linux, Windows и macOS. Linux matrix прошла полностью. Native Windows прошёл 26 специализированных process-тестов; общий набор обнаружил дополнительные ошибки CRLF/metadata/cleanup и fixtures. macOS обнаружил проверки неканонических путей и неподдерживаемого имени файла. Эти результаты относятся к указанному commit. |
| Третий [CI 46297840673, attempt 1](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46297840673/attempts/1), commit `2eebaef5` | Linux Python 3.11/3.12/3.13: 411 tests, OK, 39 skips. macOS: 411 tests, 324.525s, OK, 55 skips. Windows: 411 tests, 1065.718s, 8 failures, 46 skips; все Git и 27 native process-регрессий прошли. Семь failures связаны с короткими fixture deadlines/readiness, один — с 5s npm-probe budget. Убраны повторные Git config queries для metadata; увеличены только Windows success-fixture budgets, сохранены короткие специальные timeout tests. |
| Финальная матрица release-кандидата | [CI 46300626643](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46300626643), commit `59265226eaf5953f2b2ca14e88e2e6ac3404b0b0`: **успешно завершены все пять jobs**. Installed smoke прошёл на всех ОС; подробности ниже. После этой проверки обновлён только настоящий отчёт, без изменений runtime и тестов. |

| Среда финального CI | Набор | Пропуски | Время unittest | Итог |
| --- | ---: | ---: | ---: | --- |
| Linux, Python 3.11 | 414 | 39 | 66.585s | OK |
| Linux, Python 3.12 | 414 | 39 | 71.467s | OK |
| Linux, Python 3.13 | 414 | 39 | 72.526s | OK |
| Windows, Python 3.12 | 414 | 46 | 589.914s | OK |
| macOS, Python 3.12 | 414 | 55 | 222.032s | OK |

Пропуски относятся к чужим platform-specific API и поддерживаемым файловой системой возможностям. Все **27 Windows process-тестов**, native PowerShell installer fixtures и предназначенные macOS native проверки исполнились на своих runner. Два исходных low-level и product installed-smoke сценария вернули `accepted` на каждой ОС. Поддержка macOS остаётся **experimental** после успешного CI; эти результаты не расширяют перечисленные ниже границы.

Окончательный release gate требует успешных Linux и native jobs. Release workflow не должен выпускать новую версию по одному только локальному результату. Актуальные отдельные запуски доступны в [GitHub Actions](https://github.com/Fladver/-jarvis-orchestrator/actions).

### Что должны доказать native проверки

Windows [test_windows_process.py](../tests/test_windows_process.py) проверяет настоящий `CreateProcessW` с suspended target и Job assignment, durable callback до resume, cancel/deadline до исполнения, смерть координатора до/после release, cleanup потомков, отказ по неверному creation token/Job, saturation pipes, ограничение вывода, literal argv и изоляцию handles параллельных запусков. Отдельно исполняются portable FileLock/Store/Engine/Git сценарии и установленный smoke. Эти проверки не заявляют формального доказательства любого момента прерывания внутри kernel API.

Экспериментальный macOS [test_macos_process.py](../tests/test_macos_process.py) объединяет mocked `psutil` ошибки/identity reuse с native gate, pipes, exit status, cancellation и descendants. Zombie и `AccessDenied` должны отличаться от доказанного отсутствия процесса. Dependency проверяется до запуска target. Настоящий `wait()` выполняется после cleanup группы, а не вместо проверки ownership.

## Практические границы 0.2.0

- **Live AI не проверялся:** не выполнялись model call, OAuth/login, entitlement, server-side quota или billing check. Список моделей и rate-limit metadata не доказывают доступ к конкретной модели, а local token limit не является денежным потолком провайдера.
- **Реальные Unity/SDK-проекты не проверялись:** fake executables и report fixtures подтверждают контракт adapter, но не наличие лицензии, SDK/toolchain, package restore, successful Unity import, Android device/emulator или качество тестов пользователя. Generic JavaScript `test` script остаётся доверенной проектной командой; exit zero сам по себе не раскрывает её семантику.
- **Процессное управление не является security sandbox:** Linux/macOS process group не удерживает намеренный `setsid()` escape; Windows Job не изолирует файлы/сеть от кода с правами пользователя. Git worktree тоже не заменяет sandbox Codex.
- **Среда ограничена:** не подтверждены production-нагрузка, сетевые файловые системы, все старые Windows/macOS версии, необычные ACL, любой антивирус/EDR или произвольная длина paths в стороннем SDK. Windows применяется per-command `core.longpaths`, однако это не отменяет все внутренние лимиты Git.
- **Результат связан с проверками:** acceptance доказывает успешность настроенных команд на конкретном итоговом commit. Это не доказательство отсутствия всех ошибок. Review дополняет tests и не заменяет их; сравнение двух запусков не устанавливает статистическое превосходство над обычным Codex.
- **Recovery имеет границы:** Git и SQLite не составляют единую файловую транзакцию; восстановление сверяет receipts и точные commits. Произвольные внешние эффекты команды требуют собственной идемпотентности. Apply не синхронизирует сторонний редактор, меняющий проект без Jarvis lock.
- **UI и конфигурация:** панель предназначена для локального пользователя с token; удалённый hosting и многопользовательская авторизация не реализованы. Автоматические MCP tests проверяют настоящий transport и fake workers; отдельный новый официальный SDK-клиент/GUI smoke для 0.2.0 не заявляется.

## Историческое доказательство: 0.1.1

[audit-report.md](audit-report.md) сохранён как отчёт повторного аудита **0.1.1**. Он не переписан в отчёт о новых product/native возможностях 0.2.0. Старый [test-results.txt](test-results.txt) также относится к 0.1.1: **209 tests, 35.295s, OK, без skips**; до того аудита было 163 теста, добавлено 46.

Для 0.1.1 собран и установлен wheel без runtime dependencies, smoke выполнен из `/tmp` с isolated imports. Тогда `doctor` проверил Python, Linux, Git и версии/exec flags **Codex CLI 0.172.0-alpha.2**, не обращаясь к модели. Offline demo сохранил source и patch, выполнил пять command attempts с намеренным retry и read-only review; checks прошли. Эти отдельные наблюдения не объявляются заново выполненными live проверками 0.2.0.

Commit `38c7b6e00e0d2a30d294bdce1ed55c6a5dc0ccbc` прошёл [pull-request CI 46283381434](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46283381434) и [push CI 46283331695](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46283331695): Linux Python 3.11/3.12/3.13, установка, smoke, unittest и demo. [PR №1](https://github.com/Fladver/-jarvis-orchestrator/pull/1) объединён в `main` commit `21798fa6a2828f36cd6049ef1ab09267be8621aa`; проверенное дерево — `01979f8996f90322732b2872131d3c80069b889a`.

Исходная 0.1.0 прошла [CI 46279580183](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46279580183), commit `9891bb7b8139580da1725d6af7ad802a12378129`. Подключение официального SDK-клиента дополнительно проверялось только для той версии. Исторические результаты не подменяют проверку текущего commit или новых платформ.

Следующие изменения требуют проверки соответствующих рисков по [AGENTS.md](../AGENTS.md) и [CONTRIBUTING.md](../CONTRIBUTING.md).
