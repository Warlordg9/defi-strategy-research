"""Build the portable review pack and compare its contents in CI."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .api import PAGE
from .build import bundle
from .core import DEMO, ROOT, digest

ARCHIVE = ROOT / "docs/Strategy_Review.zip"
FILES = (
    PAGE,
    DEMO / "ridge.csv",
    DEMO / "expected.json",
    ROOT / "docs/review-report.pdf",
)
START = """DeFi Strategy Factory   /   Strategy Review

1. Распакуйте архив. Откройте Strategy_Review.html в браузере.
2. Нажмите «Разобрать решение» или выберите «Стратегии».
3. В разделе «Загрузить CSV» выберите ridge.csv. Сверьте результат
   с expected.json. В стрессе расходы за торговлю удваиваются.
4. Для сохранения своего отчёта нажмите «Отчёт» и выберите печать в PDF.
   Пример на одну страницу лежит в review-report.pdf.

Историческая симуляция. Торговых поручений нет. Данные CSV обрабатываются
локально. Программа не проверяет достоверность исходных сделок.

Extract the archive and open Strategy_Review.html in a browser.
Use ridge.csv to reproduce the sample. No server, wallet or keys required.

https://github.com/Warlordg9/defi-strategy-research
"""


def contents():
    files = {path.name: path.read_bytes() for path in FILES}
    if files[PAGE.name] != bundle().encode():
        raise ValueError("Rebuild the application with python -m review build")
    files["START.txt"] = START.encode()
    files["SHA256SUMS"] = "".join(
        f"{digest(data)}  {name}\n" for name, data in files.items()
    ).encode()
    return files


def pack(target: Path = ARCHIVE):
    files = contents()
    with ZipFile(target, "w") as archive:
        for name, data in files.items():
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data, compress_type=ZIP_DEFLATED)


if __name__ == "__main__":
    pack()
    print(ARCHIVE)
