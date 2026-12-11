# DeFi Strategy Factory

Когда стоит покупать ETH, предоставлять ликвидность или оставить капитал в резерве? Фабрика сравнивает варианты после издержек и проверяет, окупается ли переключение. На 89 исторических окнах модель Ridge с покупкой ETH обогнала ориентир на 251,47 USDC при капитале 10 000. У фабрики с контролем риска превышение составило 175,32 и исчезло при исключении лучшего месяца. Реальные средства не используются.

[Исследование и стресс-тест](docs/v4.md) · [Скачать панель для браузера](https://raw.githubusercontent.com/Warlordg9/defi-strategy-research/main/docs/v4/DeFi_Factory.html) · [Бумажный мониторинг ETH](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/paper-v4.yml)

Для проверки опубликованных результатов установите зависимости из `requirements-fml.txt` и выполните `python scripts/check_v4.py`. Исходная курсовая работа на Fractal, расчёты LP, spot–perpetual и perpetual–perpetual приведены ниже.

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
