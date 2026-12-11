# Материалы для сдачи и воспроизведения

Whitepaper содержит пять страниц. Текстовая версия находится в [репозитории](whitepaper.md). Методика, статистика результатов и библиография также входят в PDF, который подаётся отдельно.

| Пункты PDF | Материалы для преподавателя |
| --- | --- |
| 1–3. Постановка, формулы, данные | Whitepaper, код модели и SHA-256 входных наборов в CI. |
| 4–7. Улучшение, калибровка и протокол | `run_course_factory.py`: обучение перед каждым окном, проверка хронологии, тест совпадения префикса, учёт расходов и симуляция Fractal. |
| 8–9. Контроли и метрики | В основном прогоне статические стратегии и Aave. В повторных окнах — сравнение со средним преимуществом, одинаковым стопом, статическими маршрутами и USDC. Buy & hold и V2 рассчитаны в отдельном LP-пилоте. |
| 10. Источники | Библиография whitepaper и манифесты выгрузок. |
| 11–13. Дополнительные баллы | [Исправление RPC (+1)](https://github.com/Logarithm-Labs/fractal-defi/pull/172), [симуляторы Fractal (+2)](https://github.com/Logarithm-Labs/fractal-defi/pull/171) и [заявка на согласование стратегии (+3)](custom-strategy-approval.md). |
| 14. Работа с LLM | Полный транскрипт выбранных проектных чатов передаётся преподавателю отдельно. |

## Основания для дополнительных баллов

Подготовлены три самостоятельных основания на +1, +2 и +3. Начисление и возможность суммирования подтверждают авторы задания.

- **Пункт 11 (+1).** В отдельном [PR №172](https://github.com/Logarithm-Labs/fractal-defi/pull/172) исправлено избыточное дробление диапазонов `eth_getLogs` из [задачи Fractal №160](https://github.com/Logarithm-Labs/fractal-defi/issues/160). В семи сценариях отказа число вызовов `get_logs` снизилось с шести до одного. При явном лимите запроса диапазон по-прежнему дробится. [Независимый прогон на базовом и исправленном коммитах](https://github.com/Warlordg9/defi-strategy-research/actions/runs/48750847846).
- **Пункт 12 (+2).** Вклад добавляет в публичный API Fractal два генератора стресс-сценариев цены. Merton моделирует независимые скачки с пуассоновской интенсивностью. Markov переключает режимы с разными распределениями доходности и оценивает параметры на размеченных данных. Код, автономные тесты, инструкции и статус ревью находятся в [PR №171](https://github.com/Logarithm-Labs/fractal-defi/pull/171). Отдельно доступен [прогон проверок коммита `810ee8ba4532`](https://github.com/Warlordg9/defi-strategy-research/actions/runs/48741438549).
- **Пункт 13 (+3).** [Заявка](custom-strategy-approval.md) описывает собственное правило выбора маршрута, синтетическую проверку переключения и границы исторических результатов. Для зачёта требуется подтверждение авторов задания.

## Воспроизведение

[Financial ML и маршрутизатор](fml-router-results.md) содержит новый контрольный период, журнал решений и команды бумажного запуска.

Разбор [периодов, атрибуции PnL, оценки прогноза и размеров резерва](review-validation.md) воспроизводится [отдельным workflow](../.github/workflows/review-validation.yml). Краткие агрегаты опубликованы в [review-validation-results.json](review-validation-results.json). Архив `review-evidence` содержит ставки DGS3MO, их SHA-256, 30 записей по окнам и версии окружения.

Актуальная проверка LP на шести месяцах, код, метрики, хеши и данные описаны в [результатах активной проверки](active-validation-results.md). Ниже размещены команды для исходного эксперимента из USDC, который также используется в диагностике отсутствия сделок.

Используй артефакты `submission-february`, `submission-november` и `submission-october` из завершённого прогона [Course submission replay](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/course-submission.yml). В артефактах находятся входы, SHA-256, `commit.txt`, `dependencies.txt`, `summary.json`, `folds.json` и журнал `decisions.jsonl`. Для каждого прогона используй указанную ревизию. У GitHub Actions ограничен срок хранения артефактов. Сохрани использованные наборы локально вместе с отправляемой работой.

Пример для ноября. Для февраля замени `history.csv` на `combined.csv` и дату на `2025-02-01`. Для октября дата `2026-10-17`.

```bash
python -m pip install -r requirements.txt
python scripts/run_course_factory.py --check
python scripts/run_course_factory.py \
  --history runs/input/history.csv --basis runs/input/basis.csv \
  --execution runs/input/execution.csv --execution-manifest runs/input/execution_manifest.json \
  --lending runs/input/lending.json --test-start 2026-11-16 \
  --start-cash --fold-days 5 --upstream-reference --out runs/reproduced
```

Если есть независимо полученные часовые `mark` и `oracle` Hyperliquid, передай их с `--context` в `get_course_execution.py`. CSV задаёт `timestamp,mark,oracle`, где UTC timestamp — конец закрытого часа. Для принятия файла нужны все часы набора. Основной исторический прогон указывает используемые приближения в выходном манифесте.

## Приложение с транскриптом

Подготовленный транскрипт передаётся приватно отдельным файлом. Для обновления можно использовать экспорт данных через [настройки ChatGPT](https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data). Локальный скрипт выбирает только указанные диалоги и сохраняет видимые сообщения активных ветвей. Прикрепи получившийся файл к сдаче отдельным приложением.

```bash
python scripts/export_project_transcript.py export.zip --list DeFi
python scripts/export_project_transcript.py export.zip --id PROJECT_CHAT_ID \
  --out transcripts/de-fi-project.md
```

При необходимости создай каталог `transcripts/` заранее и укажи `--id` для каждого проектного диалога. Ключи, одноразовые коды, личные данные и экспорт всего аккаунта к публичному проекту не прикладываются.
