# DeFi Strategy Factory

[![Strategy Review](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/review.yml/badge.svg?branch=main)](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/review.yml)
[![CI](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/ci.yml)
[![Paper ETH](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/paper-v4.yml/badge.svg?branch=main)](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/paper-v4.yml)
[English overview](docs/overview.en.md)

**Стоило ли рисковать капиталом?** Strategy Review показывает, сколько заработала торговля после расходов, какую часть результата дал резерв и что изменится, если убрать лучший месяц. Можно проверить встроенную историю или открыть свой журнал локально.

**[Скачать демо · ZIP](https://github.com/Warlordg9/defi-strategy-research/raw/refs/heads/main/docs/Strategy_Review.zip)** · [Отчёт на одной странице](docs/review-report.pdf) · [Пример CSV](examples/review/ridge.csv) · [Сценарий защиты](docs/defense.md) · [Пилот для заказчика](docs/pilot.md)

[![Панель Strategy Review с результатом Ridge, сравнением с ориентиром и проверкой устойчивости](docs/review.png)](docs/review-report.pdf)

## Одна минута на проверку

Распакуйте архив и откройте `Strategy_Review.html` в браузере. Внутри уже есть данные. Установка, подключение кошелька и доступ к сети не требуются.

1. Нажмите **Разобрать решение**. В карточке 5 февраля видны вклады семи признаков в сигнал Ridge, час задержки, обе цены и расходы. Нажмите **Далее** и проверьте, почему следующую сделку пропустили.
2. Перейдите в **Стратегии → Фабрика с контролем риска**. Без лучшего месяца преимущество меняет знак. Откройте **Разобрать решение → Что выбрали четыре алгоритма**, чтобы сравнить решения на одинаковых данных.
3. Откройте **Загрузить CSV**, скачайте пример и выберите его в окне импорта. Измените один расход и повторите проверку. Кнопка **Отчёт** открывает печать с возможностью сохранить PDF. Файл обрабатывается в памяти браузера.

## Что показал эксперимент

При положительном сигнале Ridge модель покупает ETH на 500 USDC через час после расчёта. Через 120 часов от сигнала позиция закрывается. При пропуске весь капитал остаётся в резерве. В эксперименте сравниваются 20 вариантов, включая сам ориентир, на одних и тех же 89 окнах.

| Вариант | Итог, USDC | Сверх ориентира | Сверх ориентира без лучшего месяца |
|---|---:|---:|---:|
| Весь капитал по ставке DGS3MO | +484,27 | 0,00 | 0,00 |
| Ridge и покупка ETH | +735,75 | +251,47 | +172,59 |
| Фабрика с контролем риска | +659,59 | +175,32 | −27,16 |

Модельный капитал 10 000 USDC. Из прибыли Ridge 476,03 дали проценты на резерв, 259,72 — торговля за вычетом расходов. При удвоенных расходах осталось +232,38 сверх ориентира. Суммы округляются после расчёта.

**Границы вывода.** С июня 2025 по ноябрь 2026 года в расчёт вошли 445 дней без реинвестирования. На 44 окнах выбирали гипотезу. У Ridge всего 15 входов. Проценты по ставке DGS3MO и исполнение сделок смоделированы. Независимая будущая доходность пока неизвестна. [Бумажный мониторинг](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/paper-v4.yml) не отправляет ордера.

## Проверка без сети

После клонирования репозитория из его корня на Python 3.10 или 3.12 без дополнительных пакетов выполните

```bash
python3 -m review verify
python3 -m review explain 2025-06-20
python3 -m review audit examples/review/ridge.csv | diff -u examples/review/expected.json -
python3 -m review serve
```

Команда `verify` повторяет расчёт Ridge из сохранённых признаков и проверяет 356 решений четырёх алгоритмов по опубликованным оценкам. При совпадении отчётов `diff` ничего не выводит. Последняя команда запускает интерфейс и API на [127.0.0.1:8090](http://127.0.0.1:8090).

| Для кого | С чего начать |
|---|---|
| Аналитик | [Данные и ограничения](docs/engineering.md) · [Контрольный результат](examples/review/expected.json) |
| Разработчик | [Архитектура, Docker, API и приёмка](docs/engineering.md) · [Код](review/) · [Тесты](tests/) |
| Исследователь | [Стратегии, периоды и стресс-тесты](docs/v4.md) · [Протокол](docs/v4-protocol.md) · [Журнал решений](docs/v4/ledger.jsonl) |
| Преподаватель | [Демонстрация за пять минут](docs/defense.md) · [Материалы курсовой и дополнительные баллы](docs/deliverables.md) |

## Курсовая работа и история экспериментов

<details>
<summary>Fractal, Uniswap V3, spot–perpetual, perpetual–perpetual и прежние версии фабрики</summary>

### Материалы для проверки

- [Whitepaper курсовой версии в PDF](docs/DeFi_Strategy_Factory_Whitepaper.pdf) · [Текст работы](docs/whitepaper.md)
- [Активная проверка: 30 окон, контроль времени перестроек и чувствительность к издержкам](docs/active-validation-results.md)
- [Что меняется по периодам и режимам, казначейский ориентир, риск и цена резерва](docs/review-validation.md)
- [Стресс-тест LP, funding, срочного базиса и резерва Aave](docs/route-stress-test.md)
- [Financial ML: работа маршрутизатора и проверка доходности на новых месяцах](docs/fml-router-results.md)
- [Итоговые метрики активной проверки](docs/active-validation-results.json) · [Прежние метрики фабрики](docs/replay-results.json)
- [Как воспроизвести результаты и собрать материалы для сдачи](docs/deliverables.md)
- [Основания для дополнительных +1, +2 и +3](docs/deliverables.md#основания-для-дополнительных-баллов)
- [Заявка на согласование собственной стратегии](docs/custom-strategy-approval.md)
- [Проверки GitHub Actions](https://github.com/Warlordg9/defi-strategy-research/actions/workflows/course-submission.yml)

### Запуск курсовой версии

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

</details>
