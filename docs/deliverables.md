# Материалы для сдачи и воспроизведения

Whitepaper содержит пять страниц. Текстовая версия находится в [репозитории](whitepaper.md). Методика, статистика результатов и библиография также входят в PDF, который подаётся отдельно.

| Пункты PDF | Материалы для преподавателя |
| --- | --- |
| 1–3. Постановка, формулы, данные | Whitepaper, код модели и SHA-256 входных наборов в CI. |
| 4–7. Улучшение, калибровка и протокол | `run_course_factory.py`: обучение перед каждым окном, проверка хронологии, тест совпадения префикса, учёт расходов и симуляция Fractal. |
| 8–9. Контроли и метрики | В основном прогоне статические стратегии и Aave. В повторных окнах — сравнение со средним преимуществом, одинаковым стопом, статическими маршрутами и USDC. Buy & hold и V2 рассчитаны в отдельном LP-пилоте. |
| 10. Источники | Библиография whitepaper и манифесты выгрузок. |
| 11–13. Дополнительные баллы | Учитываются после проверки вклада в Fractal или согласования custom-стратегии. Вариант для согласования описан в документации. |
| 14. Работа с LLM | Полный транскрипт выбранных проектных чатов передаётся преподавателю отдельно. |

## Воспроизведение

Используй артефакты `submission-february`, `submission-november` и `submission-october` из завершённого прогона [Course submission replay](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/course-submission.yml). В артефактах находятся входы, SHA-256, `commit.txt`, `dependencies.txt`, `summary.json`, `folds.json` и журнал `decisions.jsonl`. Для каждого прогона используй указанную ревизию. У GitHub Actions ограничен срок хранения артефактов. Сохрани использованные наборы локально вместе с отправляемой работой.

После распаковки проверьте артефакт с помощью сохранённого в репозитории эталона. Каталог должен содержать `commit.txt`, исходные файлы, манифесты, `folds.json`, `summary.json` и `decisions.jsonl`.

```bash
python scripts/verify_submission.py november runs/input
```

Допустимые периоды — `february`, `october` и `november`. Команда сверяет SHA-256 входов, ревизию, сводные результаты, опубликованные метрики каждого окна и всю цепочку записей в журнале. Это проверка подлинности относительно эталона в текущем checkout. Повторное исполнение самой стратегии выполняется отдельной командой ниже.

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

Возьми официальный экспорт данных через [настройки ChatGPT](https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data). Локальный скрипт выбирает только указанные диалоги и сохраняет видимые сообщения активных ветвей. Прикрепи получившийся файл к сдаче отдельным приложением.

```bash
python scripts/export_project_transcript.py export.zip --list DeFi
python scripts/export_project_transcript.py export.zip --id PROJECT_CHAT_ID \
  --out transcripts/de-fi-project.md
```

При необходимости создай каталог `transcripts/` заранее и укажи `--id` для каждого проектного диалога. Ключи, одноразовые коды, личные данные и экспорт всего аккаунта к публичному проекту не прикладываются.
