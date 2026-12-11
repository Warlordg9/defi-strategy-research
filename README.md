# DeFi Strategy Factory

Исследовательский проект на `fractal-defi`. Фабрика проверяет три подхода на ETH и USDC: τ-reset в Uniswap V3, spot–perpetual и perpetual–perpetual. Агенты оценивают режим рынка, ожидаемый результат после издержек и риск открытых позиций. Фабрика может сохранить позицию, перейти на другой маршрут или оставить торговый бюджет в USDC. Внешний резерв учитывается отдельно.

## Материалы для проверки

- [Whitepaper в PDF](docs/DeFi_Strategy_Factory_Whitepaper.pdf) · [Текст работы](docs/whitepaper.md)
- [Активная проверка: 30 окон, контроль времени перестроек и чувствительность к издержкам](docs/active-validation-results.md)
- [Что меняется по периодам и режимам, казначейский ориентир, риск и цена резерва](docs/review-validation.md)
- [Стресс-тест LP, funding, срочного базиса и резерва Aave](docs/route-stress-test.md)
- [Financial ML: работа маршрутизатора и проверка доходности на новых месяцах](docs/fml-router-results.md)
- [Итоговые метрики активной проверки](docs/active-validation-results.json) · [Прежние метрики фабрики](docs/replay-results.json)
- [Как воспроизвести результаты и собрать материалы для сдачи](docs/deliverables.md)
- [Основания для дополнительных +1, +2 и +3](docs/deliverables.md#основания-для-дополнительных-баллов)
- [Заявка на согласование собственной стратегии](docs/custom-strategy-approval.md)
- [Проверки GitHub Actions](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/course-submission.yml)

## Первый запуск

На Python 3.12:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/run_course_factory.py --check
python scripts/run_course_factory.py --demo
```

Проверка сверяет размеры ног хеджа, начисления funding, выход после изолированной ликвидации, временную причинность и учёт резерва. Демонстрация использует искусственные котировки. В исторических прогонах данные и итоговая стоимость модельного закрытия отражены в журнале и отчёте.

- [Предыдущие результаты и развитие трёх стратегий](docs/course-strategies.md)
- [Архитектура, правило и исторический запуск](docs/lp-engine.md)
- [Фабрика стратегий, статистика переключений и панель](docs/strategy-factory.md)
- [Спецификация данных](docs/data.md)
- [Задачи проекта](https://github.com/Warlordg9/defi-strategy-research/issues)
