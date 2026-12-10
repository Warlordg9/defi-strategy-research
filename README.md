# Управление ликвидностью Uniswap V3 при ограничении риска

Исследовательский проект на `fractal-defi`. На WETH/USDC проверяем, когда сохранение диапазона даёт лучший результат, чем его перестройка после выхода цены. Рискованная позиция финансируется из ограниченного бюджета, внешний резерв учитывается отдельно.

## Первый запуск

На Python 3.12:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/run_lp_project.py --check
```

Проверка воспроизводит оба решения, HOLD и RESET, и сверяет временную причинность и неизменность резерва. Для исторического прогона и сравнения с V2 скачай входы из GitHub Actions либо подготовь их по инструкции.

- [Архитектура, правило и исторический запуск](docs/lp-engine.md)
- [Фабрика стратегий, статистика переключений и панель](docs/strategy-factory.md)
- [Спецификация данных](docs/data.md)
- [Требования к сдаче](docs/deliverables.md)
- [Задачи проекта](https://github.com/Warlordg9/defi-strategy-research/issues)
