#!/usr/bin/env python3
"""Минимальная проверка видеовыходов: без графики и без граббера (Debian/Ubuntu, только чтение sysfs, root не нужен).

Оператор по очереди подключает монитор (или заглушку-эмулятор EDID) к видеовыходам платы. Для каждого выхода по данным
ядра (/sys/class/drm/cardN-ТИП-N) проверяется: подключение замечено (HPD), линия HPD стабильна, из монитора по DDC
прочитан EDID - целый, с верными контрольными суммами, одинаковый при повторных чтениях; драйвер показал режимы.
Картинка НЕ выводится и НЕ анализируется: скрипт ловит обрыв HPD или DDC и плохой разъём, но не искажения сигнала
(это задача проверки с граббером). Графическая оболочка не мешает: DRM не открывается, читается только sysfs.
По умолчанию проверяются только внешние выходы; eDP, LVDS и DSI (панели на плате) пропускаются, --internal их включает.
Выходы DisplayPort MST (хабы, док-станции) возникают и пропадают динамически и считаются отдельными разъёмами.

Запуск:  python3 video_sysfs_check.py [число_портов] [--internal]
  без параметра - оператор по очереди подключает монитор к выходам (1/?, 2/?, ...) и в конце жмёт Ctrl+C;
  с параметром  - (1/4, 2/4, ...) тест сам завершается после последнего выхода.
Видеокабель не несёт связи с Raspberry, поэтому его можно отключать сразу после результата.
Прервать можно в любой момент (Ctrl+C или Stop в PyCharm): в лог запишется всё, что успели проверить.
Запускать как обычный Python-скрипт, не через pytest. Из раннера: test_runner.py --video-lite [N]."""
import argparse, glob, json, os, re, signal, sys, time
from datetime import datetime

DRM = os.environ.get("VIDEO_SYSFS_ROOT", "/sys/class/drm/")  # переменная - для отладки на подготовленном каталоге
SKIP = {"Writeback", "Virtual"}  # служебные коннекторы ядра, не разъёмы
INTERNAL = {"eDP", "LVDS", "DSI"}  # панели на плате: без --internal не проверяются
EDID_WAIT = 5     # сколько ждать появления EDID после подключения, с
STABLE_SEC = 3    # длительность проверки стабильности HPD и EDID, с
HINT_SEC = 30     # через сколько секунд без подключений выводить подсказку
POLL = 0.5
LOG = None
INCLUDE_INTERNAL = False
RESULTS = {}    # разъём -> (измерено, статус); измерено = False, если измерить не удалось
CURRENT = None  # разъём, который проверяется прямо сейчас

JSON_OUT = "/tmp/tsr_results_video_lite.jsonl"  # результаты для JSON-протокола раннера (по строке на проверенный порт)


def jsave(rec, reset=False):
    """Дописывает результат порта в JSON_OUT (reset - начать файл заново). Раннер забирает файл после теста;
    при автономном запуске файл просто лежит в /tmp. Ошибка записи тест не прерывает."""
    try:
        with open(JSON_OUT, "w" if reset else "a", encoding="utf-8") as f:
            if rec:
                f.write(json.dumps({"timestamp": int(time.time()), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def log(msg=""):
    line = f"[{datetime.now():%H:%M:%S}] {msg}" if msg else ""
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def rd(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def rd_bin(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def natural(s):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]


def kind(conn):
    """'card0-HDMI-A-1' -> 'HDMI-A'."""
    return conn.split("-", 1)[1].rsplit("-", 1)[0] if "-" in conn else conn


def label(conn):
    k = kind(conn)
    return "HDMI" if k.startswith("HDMI") else k


def tag(conn):
    """'card0-HDMI-A-1' -> 'HDMI-1 (card0-HDMI-A-1)'. Номер - по порядку проверки среди выходов своего типа."""
    same = [c for c in RESULTS if label(c) == label(conn)]
    n = same.index(conn) + 1 if conn in same else len(same) + 1
    return f"{label(conn)}-{n} ({conn})"


def connectors():
    out = []
    for p in glob.glob(DRM + "card*-*"):
        name = os.path.basename(p)
        k = kind(name)
        if k in SKIP or (k in INTERNAL and not INCLUDE_INTERNAL):
            continue
        out.append(name)
    return sorted(out, key=natural)


def status(conn):
    """connected / disconnected / unknown. Чтение файла заставляет драйвер заново опросить разъём."""
    return rd(f"{DRM}{conn}/status")


def parse_edid(b):
    """Разбор EDID. ValueError с описанием, если он повреждён."""
    if not b:
        raise ValueError("EDID пуст")
    if len(b) % 128:
        raise ValueError(f"длина EDID {len(b)} байт не кратна 128")
    if b[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        raise ValueError("неверный заголовок EDID")
    bad = [i for i in range(len(b) // 128) if sum(b[i * 128:(i + 1) * 128]) % 256]
    if bad:
        raise ValueError("неверная контрольная сумма блоков EDID: " + ", ".join(map(str, bad)))
    v = (b[8] << 8) | b[9]
    info = {"vendor": "".join(chr(((v >> s) & 31) + 64) for s in (10, 5, 0)), "digital": bool(b[20] & 0x80),
            "name": "", "serial": "", "pref": "", "hdmi": False}
    for off in (54, 72, 90, 108):
        d = b[off:off + 18]
        if d[0] or d[1]:  # детальный режим; первый из них - предпочтительный
            if off == 54:
                clk = (d[0] | (d[1] << 8)) * 10000
                ha, hb = d[2] | ((d[4] & 0xF0) << 4), d[3] | ((d[4] & 0x0F) << 8)
                va, vb = d[5] | ((d[7] & 0xF0) << 4), d[6] | ((d[7] & 0x0F) << 8)
                total = (ha + hb) * (va + vb)
                info["pref"] = f"{ha}x{va}" + (f"@{clk / total:.0f}" if total else "")
        elif d[3] in (0xFC, 0xFF):  # текстовый дескриптор: имя монитора / серийный номер
            text = d[5:18].split(b"\n")[0].decode("ascii", "replace").strip()
            info["name" if d[3] == 0xFC else "serial"] = text
    for i in range(1, len(b) // 128):  # блок расширения CEA-861: ищем HDMI vendor-specific (OUI 00-0C-03)
        e = b[i * 128:(i + 1) * 128]
        if e[0] == 0x02:
            j = 4
            while j < min(e[2], 127):
                code, n = e[j] >> 5, e[j] & 31
                if code == 3 and e[j + 1:j + 4] == b"\x03\x0c\x00":
                    info["hdmi"] = True
                j += n + 1
    return info


def check_port(conn):
    """Возвращает (описание, список замечаний). Если измерить не удалось - исключение."""
    base = f"{DRM}{conn}/"
    notes = []
    t0 = time.time()
    while not rd_bin(base + "edid") and time.time() - t0 < EDID_WAIT:  # EDID появляется с задержкой
        time.sleep(POLL)
    reads, drops = [], 0
    for _ in range(int(STABLE_SEC / POLL)):
        if status(conn) != "connected":
            drops += 1
        reads.append(rd_bin(base + "edid"))
        time.sleep(POLL)
    if drops:
        notes.append(f"линия HPD пропадала ({drops} из {len(reads)} проверок за {STABLE_SEC} с)")
    good = [r for r in reads if r]
    if good and len(good) < len(reads):
        notes.append(f"EDID читается с перебоями ({len(reads) - len(good)} пустых чтений из {len(reads)})")
    if len(set(good)) > 1:
        notes.append("EDID меняется между чтениями")
    modes = list(dict.fromkeys(rd(base + "modes").split()))
    info = None
    if good:
        try:
            info = parse_edid(good[0])
        except ValueError as e:
            notes.append(str(e))
    else:
        notes.append("EDID не прочитан (DDC не отвечает или у монитора нет EDID)")
    if not modes:
        notes.append("драйвер не показал ни одного режима")
    parts = []
    if info:
        who = " ".join(x for x in (info["vendor"], info["name"]) if x)
        parts.append(who + (f" (s/n {info['serial']})" if info["serial"] else ""))
        parts.append("цифровой вход" if info["digital"] else "аналоговый вход")
        if info["hdmi"]:
            parts.append("есть блок HDMI")
        parts.append(f"EDID {len(good[0])} байт")
        if info["pref"]:
            parts.append(f"предпочтительный {info['pref']}")
    parts.append(f"режимов {len(modes)}")
    return ", ".join(parts), notes


def report(total, aborted=False):
    end = "" if not aborted else " (ЗАВЕРШЁН ОПЕРАТОРОМ)" if total is None else " (ПРЕРВАН ОПЕРАТОРОМ)"
    log("\n" + "=" * 50 + f"\nИТОГОВЫЙ ПРОТОКОЛ{end}\n" + "=" * 50)
    for i, (conn, (_, st)) in enumerate(RESULTS.items(), 1):
        log(f"{i}. {tag(conn)}: {st}")
    if CURRENT:
        log(f"ПРЕРВАН НА РАЗЪЁМЕ {tag(CURRENT)}: результат не получен")
    untested = total - sum(1 for m, _ in RESULTS.values() if m) if total else 0
    if untested > 0:
        log(f"НЕ ПРОВЕРЕНО РАЗЪЁМОВ: {untested} из {total}")
    try:
        rest = [c for c in connectors() if c not in RESULTS or not RESULTS[c][0]]
    except OSError:
        rest = []
    if rest:
        log("Видны драйверу, но не проверены: " + ", ".join(rest))
    if total is None:
        log("Число разъёмов не задано: полнота проверки не контролируется.")
    ok = bool(RESULTS) and all(m and s == "OK" for m, s in RESULTS.values()) and not CURRENT and untested <= 0
    log("ИТОГ: " + (("ВСЕ ПОРТЫ OK" if total else "ВСЕ ПРОВЕРЕННЫЕ ПОРТЫ OK") if ok else "ЕСТЬ ЗАМЕЧАНИЯ"))
    return 0 if ok else 1


def main(total):
    global LOG, CURRENT
    logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_test_logs")
    os.makedirs(logdir, exist_ok=True)
    LOG = open(os.path.join(logdir, f"video_{datetime.now():%Y%m%d_%H%M%S}.log"), "w", encoding="utf-8")
    log("СТЕНД ВИДЕО-ДИАГНОСТИКИ (минимальный, без картинки). " + (f"Разъёмов к проверке: {total}. Ctrl+C - прервать тест." if total else
        "Число разъёмов не задано: проверяйте выходы по очереди, в конце нажмите Ctrl+C."))
    log(f"Лог: {LOG.name}")
    jsave(None, reset=True)
    conns = connectors()
    if not conns:
        log(f"DRM-коннекторов в {DRM} нет: нет драйвера KMS (или это виртуальная машина без видеоустройства) - проверять нечего.")
        return 1
    log("Видеоразъёмы по данным драйвера: " + ", ".join(f"{c} ({status(c) or '?'})" for c in conns))
    if total and len(conns) < total:
        log(f"ВНИМАНИЕ: драйвер показывает разъёмов {len(conns)}, а к проверке задано {total}. "
            "Разъём, которого нет в списке, не зарегистрирован ядром (нет драйвера или неисправен) и проверен не будет.")

    # Проверенный разъём -> номер шага. Сюда попадают только разъёмы, на которых измерение выполнено
    # (результат может быть и FAIL). Если измерить не удалось (ошибка), разъём можно проверить повторно.
    done = {}
    while total is None or len(done) < total:
        step = len(done) + 1
        log(f"\n[ОЖИДАНИЕ] Видеоразъём {step}/{total or '?'}: подключите монитор (или заглушку EDID) к ещё не проверенному выходу...")
        warned, t0, hinted = set(), time.time(), False
        while True:
            conns = connectors()
            up = {c for c in conns if status(c) == "connected"}
            warned &= up  # монитор отключили - при следующем подключении предупреждаем заново
            fresh = sorted(up - set(done), key=natural)
            if fresh:
                break
            for c in sorted(up - warned, key=natural):  # подключение на уже проверенном разъёме
                warned.add(c)
                log(f"  Монитор на {c}: разъём {tag(c)} уже проверен на шаге {done[c]} - подключите к другому.")
            if not up and not hinted and time.time() - t0 > HINT_SEC:
                hinted = True
                log(f"  Подключения не видно {HINT_SEC} с: проверьте кабель и питание монитора. Разъёмы по данным драйвера: "
                    + ", ".join(f"{c} ({status(c) or '?'})" for c in conns) + ".")
            time.sleep(POLL)

        conn = fresh[0]
        CURRENT = conn
        log(f"[ТЕСТ] {tag(conn)}: монитор обнаружен, проверка HPD и EDID (около {EDID_WAIT + STABLE_SEC} с)...")
        try:
            text, notes = check_port(conn)
            done[conn] = step  # измерение получено - разъём проверен, даже если результат FAIL
            st = "OK" if not notes else "FAIL: " + "; ".join(notes)
            RESULTS[conn] = (True, st)
            jsave({"port": conn, "comment": st, "result": st == "OK"})
            log(f"  {text}  >>>  {st}")
        except Exception as e:
            st = f"FAIL: ошибка, измерение не выполнено: {e}"
            RESULTS[conn] = (False, st)  # повторная проверка заменяет прежний результат разъёма
            jsave({"port": conn, "comment": st, "result": False})
            log(f"  >>>  {st}\n  Разъём не засчитан - повторите проверку этого или другого выхода.")
        CURRENT = None
        if total is not None and len(done) >= total:
            break  # последний разъём заданного числа: сразу итоговый протокол
        log("  Отключите монитор от этого разъёма" + ("." if total is not None else
            "; если это был последний - нажмите Ctrl+C."))
        while status(conn) == "connected":
            time.sleep(POLL)
    return report(total)


def _on_signal(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _on_signal)  # кнопка Stop в PyCharm тоже даёт итоговый протокол
    ap = argparse.ArgumentParser(description="Минимальная проверка видеовыходов (sysfs, без картинки)")
    ap.add_argument("total", nargs="?", type=int, help="число видеоразъёмов к проверке (без него - до Ctrl+C)")
    ap.add_argument("--internal", action="store_true", help="проверять и внутренние панели (eDP, LVDS, DSI)")
    args = ap.parse_args()
    INCLUDE_INTERNAL = args.internal
    try:
        sys.exit(main(args.total or None))
    except KeyboardInterrupt:
        log("\nТест остановлен оператором.")
        sys.exit(report(args.total or None, aborted=True))
