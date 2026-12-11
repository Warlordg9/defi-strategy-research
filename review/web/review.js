"use strict";
const $ = (id) => document.getElementById(id);
const names = {
  ridge: "Ridge · покупка ETH",
  risk: "Фабрика с контролем риска",
  fixed: "Фиксированное правило",
  ucb: "LinUCB",
  thompson: "Thompson Sampling",
  geometry: "Геометрия рынка",
  reserve: "Казначейский ориентир",
  delay: "Ridge · задержка входа",
  dynamic: "Ridge · переменный размер",
  lp_signal: "Ridge · ликвидность Uniswap",
  eth: "ETH в каждом окне",
  btc: "BTC в каждом окне",
  vol_target: "Целевая волатильность",
  trend: "Тренд",
  pair: "Парная сделка ETH/BTC",
  lending: "Aave и Compound",
  basis: "Спот и фьючерс",
  lp: "Ликвидность Uniswap",
  hedged: "LP с хеджем",
  call_proxy: "Опцион · модель",
  client: "Свой журнал CSV",
};
const keys = Object.keys(names).filter((k) => k !== "client");
const fmt = (n, sign = false) =>
  (sign && n >= 0.005 ? "+" : "") +
  (Math.abs(n) < 0.005 ? 0 : n)
    .toLocaleString("ru-RU", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })
    .replace("-", "−");
const color = (v) => (v < -0.005 ? "negative" : v > 0.005 ? "positive" : "");
const signed = (v) => '<b class="' + color(v) + '">' + fmt(v, true) + "</b>";
const iso = (t) => new Date(t * 1000).toISOString();
const date = (t) => iso(t).slice(0, 10).split("-").reverse().join(".");
const dt = (t) => date(t) + " · " + iso(t).slice(11, 16);
const month = (t) => iso(t).slice(0, 7);
const labelMonth = (s) => s.slice(5) + "." + s.slice(0, 4);
const sum = (list, fn) => list.reduce((v, r) => v + fn(r), 0);
const kv = (label, value) =>
  '<div class="line"><span>' + label + "</span><b>" + value + "</b></div>";
let strategy = "ridge",
  scenario = "base",
  page = "overview",
  entriesOnly = false,
  custom = null,
  size = 10000;
let rows = source.rows,
  chartState;
const strategies = () => (custom ? ["client"] : keys);
function dataRow(r, k, which) {
  const active = !!r.flags[k],
    benchmark = r.benchmark,
    edge = r.excess[which][k],
    net = benchmark + edge;
  const interest = k === "client" ? r.interest : benchmark * (active ? 0.9 : 1);
  return { r, active, edge, net, benchmark, interest, trade: net - interest };
}
function summary(k, which) {
  const total = (list, fn) =>
    k === "client"
      ? sum(list, (x) => Math.round(fn(x) * 1e6)) / 1e6
      : sum(list, fn);
  const list = rows.map((r) => dataRow(r, k, which)),
    months = new Map();
  let nav = size,
    peak = size,
    dd = 0;
  for (const x of list) {
    const m = month(x.r.signal);
    months.set(
      m,
      (months.get(m) || 0) +
        (k === "client" ? Math.round(x.edge * 1e6) : x.edge),
    );
    nav += x.net;
    peak = Math.max(peak, nav);
    dd = Math.max(dd, 1 - nav / peak);
  }
  const best = [...months].sort((a, b) => b[1] - a[1])[0];
  const edge = total(list, (x) => x.edge);
  return {
    list,
    edge,
    net: total(list, (x) => x.net),
    trade: total(list, (x) => x.trade),
    interest: total(list, (x) => x.interest),
    benchmark: total(list, (x) => x.benchmark),
    count: list.filter((x) => x.active).length,
    wins: list.filter((x) => x.active && x.edge > 1e-8).length,
    dd,
    best: best[0],
    without: total(
      list.filter((x) => month(x.r.signal) !== best[0]),
      (x) => x.edge,
    ),
    months: months.size,
  };
}
function chart() {
  if (page !== "overview") return;
  const svg = $("plot"),
    { list } = summary(strategy, scenario);
  const width = svg.clientWidth || 660,
    height = svg.clientHeight || 236;
  svg.setAttribute("viewBox", [0, 0, width, height].join(" "));
  svg.setAttribute("preserveAspectRatio", "none");
  const path = [0],
    bm = [0];
  for (const x of list) {
    path.push(path.at(-1) + x.net);
    bm.push(bm.at(-1) + x.benchmark);
  }
  const low = Math.min(...path, ...bm),
    high = Math.max(0, ...path, ...bm);
  const range = high - low || 1;
  const factor = 10 ** Math.floor(Math.log10(range / 4));
  const step =
    [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((x) => x * factor >= range / 4) *
    factor;
  const lo = Math.floor(low / step) * step,
    hi = Math.ceil(high / step) * step || (low < 0 ? 0 : step * 4);
  const left = width < 420 ? 45 : 57,
    right = width - 15,
    bottom = height - 27;
  const X = (i) => left + ((right - left) * i) / list.length,
    Y = (n) => bottom - ((bottom - 12) * (n - lo)) / (hi - lo);
  const content = [
    '<defs><linearGradient id="wash" x1="0" x2="0" y1="0" y2="1"><stop stop-color="#3471ec" stop-opacity=".17"/><stop offset="1" stop-color="#3471ec" stop-opacity=".01"/></linearGradient></defs>',
  ];
  const axis = (n) =>
    Math.abs(n) >= 10000
      ? Intl.NumberFormat("en", {
          notation: "compact",
          maximumFractionDigits: 1,
        }).format(n)
      : String(+n.toPrecision(4)).replace(".", ",");
  for (let i = 0; i < 10 && lo + i * step <= hi + step * 0.001; i++) {
    const v = lo + i * step,
      y = Y(v);
    content.push(
      '<path d="M' +
        left +
        " " +
        y +
        "H" +
        right +
        '" stroke="#e1e8f1"/><text x="' +
        (left - 9) +
        '" y="' +
        (y + 4) +
        '" text-anchor="end">' +
        axis(v) +
        "</text>",
    );
  }
  const ticks = Math.min(width < 350 ? 2 : width < 470 ? 3 : 6, list.length);
  for (let j = 0; j <= ticks; j++) {
    const i = Math.round((j * list.length) / ticks),
      t = i === 0 ? list[0].r.signal : list[i - 1].r.end;
    const label = rows.length > 15 ? labelMonth(month(t)) : date(t).slice(0, 5);
    content.push(
      '<text x="' +
        X(i) +
        '" y="' +
        (bottom + 21) +
        '" text-anchor="' +
        (j === 0 ? "start" : j === ticks ? "end" : "middle") +
        '">' +
        label +
        "</text>",
    );
  }
  const line = (values) =>
    "M" + values.map((v, i) => X(i) + "," + Y(v)).join("L");
  content.push(
    '<path d="' +
      line(path) +
      "L" +
      right +
      "," +
      bottom +
      "H" +
      left +
      'Z" fill="url(#wash)"/>',
    '<path d="' +
      line(path) +
      '" stroke="#285fe1" stroke-width="2.7" fill="none" stroke-linejoin="round"/>',
    '<path d="' +
      line(bm) +
      '" stroke="#7e8da5" stroke-dasharray="6 5" stroke-width="1.9" fill="none"/>',
  );
  for (const [values, c] of [
    [bm, "#7e8da5"],
    [path, "#285fe1"],
  ])
    content.push(
      '<circle cx="' +
        right +
        '" cy="' +
        Y(values.at(-1)) +
        '" r="4.6" fill="' +
        c +
        '" stroke="white" stroke-width="1.8"/>',
    );
  content.push('<g id="cross"></g>');
  svg.innerHTML = content.join("");
  chartState = { left, right, path, bm, X, Y, bottom, width, list };
}
function hover(event, click) {
  const { left, right, path, bm, X, Y, bottom, width, list } = chartState;
  const x = event.clientX - $("plot").getBoundingClientRect().left;
  const i = Math.max(
    1,
    Math.min(
      list.length,
      Math.round(((x - left) / (right - left)) * list.length),
    ),
  );
  const y = Y(path[i]),
    r = list[i - 1].r;
  if (click) {
    detail(r);
    return;
  }
  $("cross").innerHTML =
    '<path d="M' +
    X(i) +
    " 8V" +
    bottom +
    '" stroke="#8ba2cd" stroke-dasharray="3 3"/><circle cx="' +
    X(i) +
    '" cy="' +
    y +
    '" r="4" fill="#285fe1"/>';
  $("tip").hidden = false;
  $("tip").style.left =
    Math.max(
      0,
      Math.min(width - 175, X(i) > width * 0.5 ? X(i) - 174 : X(i) + 9),
    ) + "px";
  $("tip").innerHTML =
    "<b>На " +
    date(r.end) +
    "</b><br>Стратегия " +
    fmt(path[i], true) +
    "<br>Ориентир " +
    fmt(bm[i], true);
}
function metric(label, value, sub, style = "") {
  return (
    '<div class="metric"><div class="label">' +
    label +
    '</div><div class="value ' +
    style +
    '">' +
    value +
    '</div><div class="muted">' +
    sub +
    "</div></div>"
  );
}
function render() {
  rows =
    custom ||
    source.rows.filter(
      (r) => $("period").value === "all" || r.group === $("period").value,
    );
  const k = strategy,
    s = summary(k, scenario),
    base = summary(k, "base"),
    stress = summary(k, "stress");
  const count = rows.length;
  $("title").textContent = names[k];
  $("strategy").value = k;
  $("dates").textContent = date(rows[0].signal) + " — " + date(rows.at(-1).end);
  $("base").setAttribute("aria-pressed", scenario === "base");
  $("stress").setAttribute("aria-pressed", scenario === "stress");
  $("mode").textContent = custom
    ? "Свой журнал · локально"
    : "Историческая симуляция";
  $("reset").hidden = !custom;
  $("bmLabel").textContent = custom
    ? "Ориентир из CSV"
    : "Весь капитал по ставке векселей";
  $("period").hidden = !!custom;
  $("strategy").disabled = !!custom;
  document.querySelector(".picker span").hidden = !!custom;
  document.querySelectorAll("nav button").forEach((b) => {
    b.hidden = !!custom && b.dataset.page === "compare";
    b.classList.toggle("selected", page === b.dataset.page);
  });
  for (const id of ["overview", "compare", "log"]) $(id).hidden = page !== id;
  $("caption").textContent =
    "Капитал " +
    fmt(size).replace(/,00$/, "") +
    " USDC   ·   " +
    count +
    (custom
      ? " " +
        { one: "интервал", few: "интервала", many: "интервалов" }[
          new Intl.PluralRules("ru").select(count)
        ]
      : " окон по 5 дней") +
    "   ·   " +
    (scenario === "base" ? "Базовые издержки" : "Стресс издержек") +
    (k === "ridge" ? "   ·   500 USDC на вход" : "");
  $("metrics").innerHTML =
    metric(
      "Сверх ориентира",
      fmt(s.edge, true),
      "USDC за выборку",
      color(s.edge),
    ) +
    metric(
      "Прибыль портфеля",
      fmt(s.net, true),
      fmt((100 * s.net) / size, true) + "% на капитал",
    ) +
    metric("Входы", s.count + " / " + count, "Выше ориентира · " + s.wins) +
    metric("Просадка¹", fmt(100 * s.dd) + "%", "По закрытиям окон");
  if (page === "overview") {
    const tests = [
      ["Базовый результат", base.edge],
      ["Стресс издержек", stress.edge],
      ["Без лучшего месяца", s.without],
    ];
    const max = Math.max(0.001, ...tests.map((x) => Math.abs(x[1])));
    $("riskLabel").textContent = "Разница с ориентиром, USDC";
    $("tests").innerHTML = tests
      .map(
        ([label, v]) =>
          '<div class="test"><div class="line"><span>' +
          label +
          "</span>" +
          signed(v) +
          '</div><div class="meter"><div class="' +
          (v < 0 ? "bad" : "") +
          '" style="width:' +
          Math.abs((100 * v) / max) +
          '%"></div></div></div>',
      )
      .join("");
    const stable = stress.edge > 0 && s.without > 0 && s.edge > 0;
    const message =
      s.months === 1
        ? "Для проверки нужен ещё один месяц"
        : s.edge <= 0
          ? "Нет превышения над ориентиром"
          : s.without <= 0
            ? "Результат зависит от одного месяца"
            : stress.edge <= 0
              ? "Расходы съедают преимущество"
              : "Преимущество сохранилось";
    $("verdict").className = stable ? "" : "warn";
    $("verdict").innerHTML =
      "<b>" +
      message +
      "</b>" +
      (s.months === 1
        ? "В выборке только один месяц."
        : "Если исключить " +
          labelMonth(s.best) +
          ", разница составит " +
          fmt(s.without, true) +
          " USDC.");
    $("unit").textContent = custom
      ? "Один шаг — один интервал"
      : "Один шаг — одно окно · " + count * 5 + " дней";
    $("breakdown").innerHTML = [
      ["Торговля за вычетом затрат", s.trade],
      ["Проценты на резерв", s.interest],
      ["Итого по стратегии", s.net],
      ["Итого по ориентиру", s.benchmark],
    ]
      .map(
        ([label, v]) =>
          '<div><span class="label">' +
          label +
          "</span><b>" +
          fmt(v, true) +
          "</b></div>",
      )
      .join("");
    chart();
  }
  if (page === "compare") {
    $("rank").innerHTML = keys
      .map((key) => [key, summary(key, scenario)])
      .sort((a, b) => b[1].edge - a[1].edge)
      .map(
        ([key, v]) =>
          '<tr data-key="' +
          key +
          '" class="' +
          (key === k ? "current" : "") +
          '"><td><button class="link">' +
          names[key] +
          "</button></td><td>" +
          v.count +
          "</td><td>" +
          fmt(v.net, true) +
          "</td><td>" +
          signed(v.edge) +
          "</td><td>" +
          signed(v.without) +
          "</td><td>" +
          fmt(100 * v.dd) +
          "%</td></tr>",
      )
      .join("");
  }
  if (page === "log") {
    $("only").textContent = entriesOnly ? "Все окна" : "Только входы";
    $("records").innerHTML =
      s.list
        .map((x, i) =>
          entriesOnly && !x.active
            ? ""
            : '<tr data-row="' +
              i +
              '"><td><button class="link">' +
              dt(x.r.signal) +
              "</button></td><td>" +
              route(x) +
              "</td><td>" +
              fmt(x.trade, true) +
              "</td><td>" +
              fmt(x.interest, true) +
              "</td><td>" +
              fmt(x.net, true) +
              "</td><td>" +
              signed(x.edge) +
              "</td></tr>",
        )
        .join("") || "<tr><td>Нет входов в выборке</td></tr>";
  }
  $("proof").textContent = custom
    ? custom.digest
      ? "SHA-256 файла · " + custom.digest.slice(0, 12)
      : "Файл обработан в браузере"
    : "SHA-256 журнала · " + source.hash.slice(0, 12);
  $("limitations").textContent =
    "¹ Просадка измерена между закрытиями окон. Внутри окна убыток может быть больше. " +
    (custom
      ? "Ориентир и процентный доход взяты из CSV. В стрессе расходы удвоены."
      : "В качестве ориентира использована ставка DGS3MO. Результат включает модельные проценты на резерв. Реинвестирования нет. Из 89 окон 44 использованы при выборе гипотезы. Будущая доходность неизвестна.") +
    (k === "call_proxy"
      ? " Для опциона использована теоретическая премия."
      : "");
}
function route(x) {
  return !x.active
    ? "Резерв"
    : custom
      ? "Вход"
      : names[x.r.decisions[strategy]?.[0] || strategy];
}
function modal(title, html) {
  $("modalTitle").textContent = title;
  $("dialogBody").innerHTML = html;
  if (!$("modal").open) $("modal").showModal();
}
function detail(r) {
  const x = dataRow(r, strategy, scenario);
  const i = rows.indexOf(r);
  let html =
    '<p class="muted">' +
    dt(r.signal) +
    " UTC · " +
    (scenario === "stress" ? "Стресс" : "База") +
    "</p><h2>" +
    route(x) +
    "</h2>";
  if (strategy === "ridge") {
    const terms = r.proof.terms;
    html +=
      "<p>" +
      (terms
        ? "Сигнал Ridge " +
          fmt(r.score, true) +
          (x.active
            ? " выше нуля. Модель допускает покупку ETH через час."
            : " не выше нуля. Весь капитал остаётся в резерве.")
        : "Недостаточно завершённых долларовых баров. Вход пропущен.") +
      "</p>";
    if (terms)
      html +=
        '<details><summary>Как получен сигнал</summary><p class="muted">Сумма вкладов признаков и константы. Модель обучена на результате LP. Знак определяет вход, величина не прогнозирует доход ETH.</p>' +
        kv("Константа", fmt(r.proof.bias, true)) +
        Object.entries(terms)
          .map(([key, val]) =>
            kv(
              {
                fee_rate: "Комиссии на ликвидность",
                volatility: "Волатильность",
                direction: "Направление",
                turnover: "Оборот",
                basis: "Разница цен",
                age: "Возраст данных",
                stress_probability: "Вероятность стресса",
              }[key],
              signed(val),
            ),
          )
          .join("") +
        "</details>";
    if (x.active)
      html +=
        kv("Вход · " + dt(r.signal + 3600), fmt(r.entry_price)) +
        kv("Выход · " + dt(r.end), fmt(r.exit_price)) +
        kv("ETH до расходов", fmt(r.proof.gross, true)) +
        kv("Затраты", fmt(-r.proof.cost * (scenario === "stress" ? 2 : 1)));
  }
  if (!custom && r.decisions[strategy])
    html +=
      "<p>Выбран маршрут с максимальной оценкой среди допущенных вариантов. Индикаторов риска с превышением порога — " +
      r.warning +
      " из 4.</p>";
  if (custom)
    html +=
      kv("До расходов", fmt(r.gross, true)) +
      kv("Затраты", fmt(-r.cost * (scenario === "stress" ? 2 : 1)));
  html +=
    kv("Закрытие UTC", dt(r.end)) +
    kv("Торговля после расходов", fmt(x.trade, true)) +
    kv("Проценты", fmt(x.interest, true)) +
    kv("Прибыль портфеля", fmt(x.net, true)) +
    kv("Ориентир", fmt(x.benchmark, true)) +
    kv("Сверх ориентира, USDC", signed(x.edge));
  if (!custom)
    html +=
      '<p class="muted">DGS3MO ' +
      r.rate.toFixed(2) +
      "% · " +
      r.rate_date +
      ". Расчёт до округления.</p>";
  if (!custom) {
    html +=
      '<details id="agents"><summary>Что выбрали четыре алгоритма</summary><p class="muted">У каждого правила своя шкала. Побеждает максимальная оценка, у резерва она равна нулю. Справа показан итог за окно сверх ориентира в USDC.</p>';
    for (const [agent, [winner, scores]] of Object.entries(r.decisions)) {
      html +=
        '<div class="agent">' +
        kv(names[agent], signed(r.excess[scenario][agent])) +
        "<b>" +
        (winner === "reserve" ? "Резерв" : names[winner]) +
        "</b>" +
        '<p class="muted">' +
        Object.entries(scores)
          .sort((a, b) => b[1] - a[1])
          .map(
            ([k, v]) =>
              (k === "reserve" ? "Резерв" : names[k]) + " " + fmt(v, true),
          )
          .join(" · ") +
        "</p></div>";
    }
    html += "</details>";
  }
  html +=
    '<div class="line"><button class="link" id="prev" ' +
    (i === 0 ? "disabled" : "") +
    ">← Назад</button><span>" +
    (i + 1) +
    " / " +
    rows.length +
    '</span><button class="link" id="next" ' +
    (i === rows.length - 1 ? "disabled" : "") +
    ">Далее →</button></div>";
  modal("Разбор решения", html);
  $("modal").scrollTop = 0;
  $("prev").onclick = () => detail(rows[i - 1]);
  $("next").onclick = () => detail(rows[i + 1]);
}
function parseCsv(text) {
  const lines = text
    .replace(/^\uFEFF/, "")
    .replace(/\r\n/g, "\n")
    .replace(/\n$/, "")
    .split("\n");
  if (lines.shift() !== source.csv.split("\n")[0])
    throw Error("Заголовок не совпадает с шаблоном.");
  if (!lines.length || lines.length > 1000)
    throw Error("Нужно от 1 до 1 000 интервалов.");
  let last = "",
    capital;
  return lines.map((line, i) => {
    const fail = (msg) => {
      throw Error("Строка " + (i + 2) + ". " + msg);
    };
    const dt = (s) => {
      const t = Date.parse(s);
      if (
        s.length !== 20 ||
        !Number.isFinite(t) ||
        new Date(t).toISOString().replace(".000Z", "Z") !== s ||
        s < "2000" ||
        s >= "2101"
      )
        fail("Нужна дата UTC как в шаблоне.");
      return t / 1000;
    };
    const num = (s) => {
      if (
        !/^-?(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,6})?$/.test(s) ||
        Math.abs(Number(s)) > 1e6
      )
        fail("Проверьте число и десятичную точку.");
      return Math.round(Number(s) * 1e6);
    };
    const cells = line.split(",");
    if (cells.length !== 8) fail("Должно быть восемь полей.");
    const [a, b, c, flag, g, f, r, h] = cells;
    const signal = dt(a),
      end = dt(b),
      cap = num(c),
      gross = num(g),
      cost = num(f),
      interest = num(r),
      benchmark = num(h);
    if (a < last || a >= b) fail("Интервалы пересекаются или нарушен порядок.");
    last = b;
    if (cap <= 0 || (i && cap !== capital))
      fail("Капитал должен быть положительным и постоянным.");
    capital = cap;
    if (
      !["0", "1"].includes(flag) ||
      cost < 0 ||
      (flag === "0" && (cost || gross))
    )
      fail("Проверьте признак входа, расходы и результат.");
    const base = gross - cost + interest - benchmark;
    return {
      signal,
      end,
      cap: cap / 1e6,
      gross: gross / 1e6,
      cost: cost / 1e6,
      interest: interest / 1e6,
      benchmark: benchmark / 1e6,
      flags: { client: flag === "1" },
      excess: {
        base: { client: base / 1e6 },
        stress: { client: (base - cost) / 1e6 },
      },
    };
  });
}
function download(file, data, type) {
  const a = document.createElement("a"),
    url = URL.createObjectURL(new Blob([data], { type }));
  a.href = url;
  a.download = file;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}
function selectDataset(dataset) {
  custom = dataset;
  page = "overview";
  entriesOnly = false;
  scenario = "base";
  strategy = custom ? "client" : "ridge";
  size = custom ? custom[0].cap : 10000;
  $("period").value = "all";
  $("strategy").innerHTML = strategies()
    .map((k) => '<option value="' + k + '">' + names[k] + "</option>")
    .join("");
  render();
}
$("upload").onclick = () => {
  modal(
    "Проверить свой журнал",
    '<p>CSV обрабатывается в этой вкладке. Данные не отправляются на сервер и исчезнут после перезагрузки.</p><button class="link" id="example">Скачать пример CSV · 89 окон ↓</button><p>Одна строка на непересекающийся интервал. Введите капитал, признак входа 0 или 1, торговый результат до расходов, расходы, проценты и доход ориентира. Все суммы в USDC.</p><input type="file" id="file" accept=".csv,text/csv"><p class="muted">UTF-8 · разделитель запятая · точка для дробной части · до 6 знаков после точки · до 1 000 строк · 512 КиБ</p><p role="alert" class="negative" id="error"></p>',
  );
  $("example").onclick = () => download("ridge.csv", source.csv, "text/csv");
  $("file").onchange = async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    try {
      if (file.size > 524288) throw Error("Размер файла превышает 512 КиБ.");
      const raw = await file.arrayBuffer();
      const parsed = parseCsv(
        new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(raw),
      );
      if (window.crypto?.subtle) {
        const hash = await crypto.subtle.digest("SHA-256", raw);
        parsed.digest = Array.from(new Uint8Array(hash), (b) =>
          b.toString(16).padStart(2, "0"),
        ).join("");
      }
      if (!$("modal").open || e.target !== $("file")) return;
      selectDataset(parsed);
      $("modal").close();
    } catch (error) {
      if ($("error")) $("error").textContent = error.message;
      e.target.value = "";
    }
  };
};
$("reset").onclick = () => selectDataset(null);
$("close").onclick = () => $("modal").close();
$("guide").onclick = () =>
  modal(
    "Как читать отчёт",
    (custom
      ? "<p>Расчёты основаны на загруженном журнале. Его исходные данные требуют независимой проверки.</p>"
      : "") +
      "<p><b>Сверх ориентира</b> — разница между доходом всего портфеля и альтернативой на тот же капитал. Сравнение включает пропущенные входы.</p><p><b>Торговля</b> — результат после расходов без процентов на резерв. <b>Просадка</b> считается от предыдущего пика по закрытиям окон.</p><p><b>Без лучшего месяца</b> — удалены все интервалы с сигналом в месяце наибольшего превышения. Этот тест показывает концентрацию результата.</p><p><b>Стресс</b> удваивает издержки спота. Для LP начисления ниже на 30%. Для своих данных удваивается только столбец расходов.</p><p>Исторический пример включает 44 окна, на которых выбрали гипотезу, 28 более ранних и 17 на конец месяца. Нажмите точку на графике для разбора одного решения.</p>",
  );
$("strategy").onchange = (e) => {
  strategy = e.target.value;
  render();
};
$("period").onchange = render;
$("base").onclick = () => {
  scenario = "base";
  render();
};
$("stress").onclick = () => {
  scenario = "stress";
  render();
};
$("print").onclick = () => {
  page = "overview";
  render();
  window.print();
};
$("only").onclick = () => {
  entriesOnly = !entriesOnly;
  render();
};
$("rank").onclick = (e) => {
  const tr = e.target.closest("tr[data-key]");
  if (tr) {
    strategy = tr.dataset.key;
    page = "overview";
    render();
    window.scrollTo(0, 0);
  }
};
$("records").onclick = (e) => {
  const tr = e.target.closest("tr[data-row]");
  if (tr) detail(rows[Number(tr.dataset.row)]);
};
$("explore").onclick = () =>
  detail(
    rows.find(
      (r) =>
        !custom &&
        ((strategy === "ridge" && iso(r.signal).startsWith("2026-02-05")) ||
          (r.decisions[strategy] && iso(r.signal).startsWith("2025-06-20"))),
    ) ||
      rows.find((r) => r.flags[strategy]) ||
      rows[0],
  );
document.querySelectorAll("nav button").forEach(
  (b) =>
    (b.onclick = () => {
      page = b.dataset.page;
      render();
    }),
);
$("plot").onpointermove = (e) => hover(e, false);
$("plot").onclick = (e) => hover(e, true);
$("plot").onpointerleave = () => {
  $("tip").hidden = true;
  if ($("cross")) $("cross").innerHTML = "";
};
addEventListener("resize", chart);
addEventListener("beforeprint", chart);
addEventListener("afterprint", chart);
selectDataset(null);
