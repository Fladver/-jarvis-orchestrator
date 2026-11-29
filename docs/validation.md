# Выполненная проверка версии 0.1.1

Дата: **29 ноября 2026 года**. Проверялся Jarvis Orchestrator после повторного аудита; исходная версия — commit `9891bb7b8139580da1725d6af7ad802a12378129`. Локальная среда: Linux, **Python 3.12.14**, **Git 2.56.1**. Находки и изменения сведены в [audit-report.md](audit-report.md).

## Полный регрессионный набор

```text
python -m unittest discover -s tests -v

Ran 209 tests in 35.295s
OK
```

Фактический вывод последнего локального запуска — [test-results.txt](test-results.txt). Нет пропущенных или ожидаемо проваленных тестов. До аудита было 163 теста; добавлено **46**. Тесты используют временные Git-репозитории, реальные локальные процессы, SQLite и fake Codex без вызовов модели.

| Область | Проверенные сценарии |
| --- | --- |
| Схема и политики | Строгие поля и типы, DAG, роли, repair, обязательные checks, ограничения sandbox и env, запрет случайной рекурсии |
| Git и артефакты | Сохранность ignored и dirty файлов, hidden index flags, submodule config, двусоставная identity дельты, legacy receipts, необычные пути, binary/rename/symlink/executable patch round trip, атомарный export без перезаписи |
| Процессы | Gate до durable PID, crash before release, timeout/cancel при завершении, потомки, закрепление PID до cleanup, отказ при внешнем reaping, ограничения stdout/stderr и строгого JSONL |
| Приёмка Codex | Terminal failure при exit zero, незавершённый turn, отсутствие completion, восстановившийся stream error, повреждённый terminal JSON и сохранение usage |
| Состояние и бюджеты | Конкурирующие подключения, slots, fencing, unknown usage, ограниченные попытки, безопасный pre-dispatch refund, неоднозначный submit, guards PID receipt, неизменность неизвестной SQLite-схемы |
| Recovery | Настоящий SIGKILL, cleanup записанной группы, новый checkout retry, точные Git/SQLite crash receipts, отмена prepared result и продолжение без нового worker |
| CLI/MCP | SIGTERM, JSON errors, EPIPE, повторные launch из разных сеансов, accepted/live CLI runs, reaping при idle stdio, bounded реальная SQLite-история и компактная отмена |
| Итоговая проверка | Exact argv/HEAD, source неизменён до/после check, bounded final repair, поздние cancellation/deadline/usage overrun |

Один предшествующий общий запуск обнаружил гонку в старом тесте при чтении `/proc/PID/stat` уже исчезнувшего процесса. Fixture дополнена обработкой `ProcessLookupError`, соответствующей runtime; проверка отсутствия исполнения target сохранена. Последний полный набор выше выполнен после этой поправки.

## Сборка и установленный пакет

Собран wheel `jarvis_orchestrator-0.1.1-py3-none-any.whl` без runtime dependencies. Он установлен в новое виртуальное окружение. Проверка запущена **из `/tmp`**, с `python -I` и импортом из `site-packages`, чтобы исходный checkout не мог скрыть ошибку упаковки:

```text
python -I /absolute/path/to/tests/installed_smoke.py
{"version":"0.1.1", "status":"accepted", "source_preserved":true, ...}
```

Этот smoke выполняет реальный command worker через упакованный `_exec_gate.py`, создаёт Git snapshot, запускает final check и экспортирует patch. Он также добавлен в GitHub CI для каждой версии Python.

Установленная команда `doctor` успешно проверила Python, Linux, Git и **Codex CLI 0.172.0-alpha.2**, включая наличие обязательных exec-флагов. `doctor` читает версии/справку и не проверяет авторизацию или доступ к модели.

## Offline DAG demo

`python examples/demo.py` завершился со следующими результатами:

```json
{
  "status": "accepted",
  "retry_observed": true,
  "source_preserved": true
}
```

Выполнено **пять попыток**: два независимых producer, consumer с намеренно неудачным первым результатом и успешным retry, затем read-only review. Task/final checks прошли на итоговом результате, исходный checkout сохранился, patch экспортирован, артефакты неудачной попытки остались доступны. Наблюдаемый, оценённый и зарезервированный token usage равны нулю: это локальный command backend.

## GitHub CI

[Workflow Tests](../.github/workflows/test.yml) запускает установку пакета, проверку console script, установленный smoke, полный unittest-набор и offline demo на **Python 3.11, 3.12 и 3.13**. Результаты опубликованных коммитов доступны в [GitHub Actions](https://github.com/Fladver/-jarvis-orchestrator/actions).

Для исправлений **0.1.1**, commit `38c7b6e00e0d2a30d294bdce1ed55c6a5dc0ccbc`, обе удалённые проверки завершились успешно: [pull-request CI 46283381434](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46283381434) и [push CI 46283331695](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46283331695). Во всех трёх версиях Python прошли установка, установленный smoke, регрессионный набор и offline demo. После этого [PR №1](https://github.com/Fladver/-jarvis-orchestrator/pull/1) объединён в `main` коммитом `21798fa6a2828f36cd6049ef1ab09267be8621aa`. Дерево объединённого результата совпало с проверенным деревом `01979f8996f90322732b2872131d3c80069b889a`.

Историческая версия 0.1.0 также прошла эту матрицу: [run 46279580183](https://github.com/Fladver/-jarvis-orchestrator/actions/runs/46279580183), commit `9891bb7b8139580da1725d6af7ad802a12378129`. Этот старый результат не подменяет проверку исправлений 0.1.1.

## Практические границы

- Реальный model call, OAuth, доступность аккаунта/моделей и server-side квоты не проверялись. Успех fake CLI не выдаётся за проверку провайдера.
- Текущие автоматические MCP-проверки используют настоящий transport/процессы и локальные fixtures. Подключение официального SDK-клиента было дополнительно проверено для исходной версии 0.1.0; для 0.1.1 отдельный новый запуск SDK не заявляется.
- Не проверялись production-нагрузка, сетевые файловые системы, macOS/Windows без WSL, cgroup-изоляция и намеренный выход потомка из собственной process group.
- Git и SQLite не являются единой файловой транзакцией; recovery проверяет сохранённые receipts. Произвольные внешние эффекты команд требуют собственной идемпотентности.
- Успех выбранного checker не доказывает все свойства проекта; результаты привязаны к конкретным командам и commit.

Следующие изменения требуют проверки соответствующих рисков по [AGENTS.md](../AGENTS.md). Полные контракты и ограничения находятся в [architecture.md](architecture.md).
