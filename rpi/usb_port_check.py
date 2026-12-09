#!/usr/bin/env python3
"""Стенд проверки USB-портов (Debian/Ubuntu, без root; нужен udisks2).

Запуск:  python3 usb_port_check.py [число_портов]
  без параметра - оператор по очереди вставляет флешку в порты (1/?, 2/?, ...) и в конце жмёт Ctrl+C;
  с параметром  - (1/7, 2/7, ...) тест сам завершается после последнего порта.
Прервать можно в любой момент (Ctrl+C или Stop в PyCharm): в лог запишется всё, что успели проверить.
Запускать как обычный Python-скрипт, не через pytest."""
import glob, hashlib, json, os, re, signal, subprocess, sys, time
from datetime import datetime

# Пороги для сравнения, МБ/с: (запись, чтение). Эмпирические значения, не стандарт: подберите под свои ТУ.
NORM = {"usb3": (30, 60), "usb2": (8, 25)}
SIZE_MB = 64
SYS = "/sys/bus/usb/devices/"
BLOCK = "/sys/class/block/"
TEST_NAME = "/.usb_port_check.bin"
LOG = None
RESULTS = {}    # разъём -> (запись, чтение, статус); запись и чтение = None, если измерить не удалось
CURRENT = None  # разъём, который проверяется прямо сейчас

JSON_OUT = "/tmp/tsr_results_usb.jsonl"  # результаты разъёмов для JSON-протокола раннера (по строке на разъём)


def jsave(rec, reset=False):
    """Дописывает результат разъёма в JSON_OUT (reset - начать файл заново). Раннер забирает файл после теста;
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
        return open(path).read().strip()
    except OSError:
        return ""


def tag(conn):
    """'usb1-port3/usb2-port3' -> 'USB3-1 (usb1-port3/usb2-port3)'.
    Тип: USB3, если у разъёма есть пара USB2/USB3, иначе USB2. Номер - по порядку проверки среди своего типа."""
    same = [c for c in RESULTS if ("/" in c) == ("/" in conn)]
    n = same.index(conn) + 1 if conn in same else len(same) + 1
    return f"{'USB3' if '/' in conn else 'USB2'}-{n} ({conn})"


def port_of(dev):
    """1-9.2 -> 1-9-port2; 2-3 -> usb2-port3 (порт хаба, к которому подключено устройство)."""
    if "." not in dev:
        bus, n = dev.split("-")
        return f"usb{bus}-port{n}"
    parent, last = dev.rsplit(".", 1)
    return f"{parent}-port{last}"


def connector(port):
    """Разъём = порт + его пара USB2/USB3 (peer), например 'usb1-port3/usb2-port3'."""
    for p in glob.glob(f"{SYS}*:1.0/{port}/peer"):
        return "/".join(sorted([port, os.path.basename(os.path.realpath(p))]))
    return port


def flash_drives():
    """Подключённые USB-накопители: порт, разъём, скорость линка, блочное устройство (None, пока нет диска)."""
    out = []
    for d in glob.glob(SYS + "[0-9]*-*"):
        name = os.path.basename(d)
        if not re.fullmatch(r"(\d+)-(\d+)(\.\d+)*", name) or \
                "08" not in [rd(f) for f in glob.glob(d + "/*:*/bInterfaceClass")]:
            continue
        disks = [os.path.basename(b) for b in glob.glob(d + "/*:*/host*/target*/*/block/*")
                 if rd(f"{BLOCK}{os.path.basename(b)}/size") not in ("", "0")]
        port = port_of(name)
        out.append(dict(name=name, port=port, conn=connector(port), disk=disks[0] if disks else None,
                        speed=int(float(rd(d + "/speed") or 0)), ver=float(rd(d + "/version") or 0)))
    return out


def block_device(disk):
    """Первый раздел флешки. Он появляется в системе с задержкой после самого диска, поэтому ждём его до 5 с.
    Раздела нет (флешка без таблицы разделов) - берём весь диск."""
    for _ in range(10):
        parts = sorted(p for p in os.listdir(BLOCK) if p.startswith(disk) and p != disk)
        if parts:
            return "/dev/" + parts[0]
        time.sleep(0.5)
    return "/dev/" + disk


def mountpoint(dev):
    real = os.path.realpath(dev)
    for line in open("/proc/mounts"):
        a = line.split()
        if a[0].startswith("/dev/") and os.path.realpath(a[0]) == real:
            return a[1].replace("\\040", " ")


def udisks(cmd, dev):
    return subprocess.run(["udisksctl", cmd, "-b", dev, "--no-user-interaction"],
                          capture_output=True, text=True)


def mount(dev):
    """udisks узнаёт о новой флешке с задержкой, поэтому монтируем с повторами. Если флешку уже
    смонтировала оболочка (автомонтирование), берём её точку монтирования."""
    for _ in range(5):
        if mountpoint(dev):
            return mountpoint(dev)
        r = udisks("mount", dev)
        if mountpoint(dev):
            return mountpoint(dev)
        time.sleep(1)
    err = r.stderr.strip()
    if "NotAuthorized" in err:
        err += ("\nПохоже, скрипт запущен без локального сеанса (по ssh), и polkit не разрешает монтирование. Разрешите один раз на DUT:\n"
                "  echo 'polkit.addRule(function(a, s) { if (a.id.indexOf(\"org.freedesktop.udisks2.\") == 0 && s.user == \""
                + (os.environ.get("USER") or "USER") + "\") return polkit.Result.YES; });' | sudo tee /etc/polkit-1/rules.d/50-udisks-remote.rules")
    raise RuntimeError("не смонтировалось: " + err)


def umount(dev):
    for _ in range(5):
        if not mountpoint(dev):
            return
        os.sync()
        udisks("unmount", dev)
        time.sleep(1)


def check_port(d):
    """Возвращает (запись МБ/с, чтение МБ/с, данные совпали). Если измерить не удалось - исключение."""
    dev = block_device(d["disk"])
    data = [os.urandom(4 << 20) for _ in range(SIZE_MB // 4)]
    digest = hashlib.sha256(b"".join(data)).hexdigest()
    path = None
    try:
        path = mount(dev) + TEST_NAME
        t = time.perf_counter()
        with open(path, "wb") as f:
            for c in data:
                f.write(c)
            f.flush()
            os.fsync(f.fileno())
        w = SIZE_MB / (time.perf_counter() - t)
        umount(dev)  # перемонтирование сбрасывает кэш - читаем с самой флешки
        path = mount(dev) + TEST_NAME
        t = time.perf_counter()
        with open(path, "rb") as f:
            got = f.read()
        r = SIZE_MB / (time.perf_counter() - t)
        return w, r, hashlib.sha256(got).hexdigest() == digest
    finally:  # отрабатывает и при прерывании: тестовый файл удаляется, диск отмонтируется
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        umount(dev)


def report(total, aborted=False):
    end = "" if not aborted else " (ЗАВЕРШЁН ОПЕРАТОРОМ)" if total is None else " (ПРЕРВАН ОПЕРАТОРОМ)"
    log("\n" + "=" * 50 + f"\nИТОГОВЫЙ ПРОТОКОЛ{end}\n" + "=" * 50)
    for i, (conn, (w, r, status)) in enumerate(RESULTS.items(), 1):
        speed = f"запись {w:.1f}, чтение {r:.1f} МБ/с - " if w is not None else ""
        log(f"{i}. {tag(conn)}: {speed}{status}")
    if CURRENT:
        log(f"ПРЕРВАН НА ПОРТУ {tag(CURRENT)}: результат не получен")
    untested = total - sum(1 for w, _, _ in RESULTS.values() if w is not None) if total else 0
    if untested > 0:
        log(f"НЕ ПРОВЕРЕНО РАЗЪЁМОВ: {untested} из {total}")
    if total is None:
        log("Число разъёмов не задано: полнота проверки не контролируется.")
    ok = bool(RESULTS) and all(s == "OK" for _, _, s in RESULTS.values()) and not CURRENT and untested <= 0
    log("ИТОГ: " + (("ВСЕ ПОРТЫ OK" if total else "ВСЕ ПРОВЕРЕННЫЕ ПОРТЫ OK") if ok else "ЕСТЬ ЗАМЕЧАНИЯ"))
    return 0 if ok else 1


def main(total):
    global LOG, CURRENT
    logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usb_test_logs")
    os.makedirs(logdir, exist_ok=True)
    LOG = open(os.path.join(logdir, f"usb_{datetime.now():%Y%m%d_%H%M%S}.log"), "w", encoding="utf-8")
    log("СТЕНД USB-ДИАГНОСТИКИ. " + (f"Разъёмов к проверке: {total}. Ctrl+C - прервать тест." if total else
        "Число разъёмов не задано: проверяйте порты по очереди, в конце нажмите Ctrl+C."))
    log(f"Лог: {LOG.name}")
    jsave(None, reset=True)

    # Проверенный разъём -> номер шага. Сюда попадают только разъёмы, на которых измерение выполнено
    # (результат может быть и FAIL). Если измерить не удалось (ошибка), разъём можно проверить повторно.
    done = {}
    while total is None or len(done) < total:
        step = len(done) + 1
        log(f"\n[ОЖИДАНИЕ] Разъём {step}/{total or '?'}: вставьте флешку в ещё не проверенный порт...")
        warned, since = set(), {}
        while True:
            drives = flash_drives()  # один снимок sysfs на итерацию: и выбор порта, и подсказки считаются по нему
            present = {x["name"] for x in drives}
            warned &= present  # флешку вынули - при следующей вставке предупреждаем заново
            since = {n: t for n, t in since.items() if n in present}
            fresh = [x for x in drives if x["disk"] and x["conn"] not in done]
            if fresh:
                break
            for x in drives:
                if x["name"] in warned:
                    continue
                if x["disk"]:  # флешка в уже проверенном разъёме
                    warned.add(x["name"])
                    log(f"  Флешка на {x['port']} (устройство {x['name']}): разъём {tag(x['conn'])} "
                        f"уже проверен на шаге {done[x['conn']]} - вставьте в другой.")
                elif time.time() - since.setdefault(x["name"], time.time()) > 8:  # нормальная инициализация 1-3 с
                    warned.add(x["name"])
                    log(f"  Накопитель на {x['port']} (устройство {x['name']}) 8 с без диска: "
                        f"нет носителя или сбой инициализации.")
            time.sleep(0.5)

        d = fresh[0]
        CURRENT = d["conn"]
        thr_w, thr_r = NORM["usb3" if d["speed"] >= 5000 else "usb2"]
        log(f"[ТЕСТ] {tag(CURRENT)}, линк {d['speed']} Мбит/с, {SIZE_MB} МБ...")
        try:
            w, r, ok = check_port(d)
            done[CURRENT] = step  # измерение получено - разъём проверен, даже если результат FAIL
            notes = []
            if not ok:
                notes.append("ДАННЫЕ ПРИ ЧТЕНИИ НЕ СОВПАЛИ")
            if w < thr_w:
                notes.append("низкая скорость записи")
            if r < thr_r:
                notes.append("низкая скорость чтения")
            if d["ver"] >= 3 and d["speed"] < 5000:
                notes.append("USB3-флешка работает на скорости USB2")
            status = "OK" if not notes else "FAIL: " + "; ".join(notes)
            log(f"  запись {w:.1f} МБ/с (норма {thr_w}), чтение {r:.1f} МБ/с (норма {thr_r})  >>>  {status}")
        except Exception as e:
            w = r = None
            status = f"FAIL: ошибка, измерение не выполнено: {e}"
            log(f"  >>>  {status}\n  Разъём не засчитан - повторите проверку этого или другого порта.")
        RESULTS[CURRENT] = (w, r, status)  # повторная проверка заменяет прежний результат разъёма
        jsave({"port": CURRENT, "speed": {"read": None if r is None else round(r, 1), "write": None if w is None else round(w, 1)},
               "comment": status, "result": status == "OK"})
        CURRENT = None
        if total is not None and len(done) >= total:
            break  # последний порт заданного числа: сразу итоговый протокол
        log("  Диск отключён в ОС, извлеките флешку.")
        while any(x["name"] == d["name"] for x in flash_drives()):
            time.sleep(0.5)
    return report(total)


def _on_signal(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _on_signal)  # кнопка Stop в PyCharm тоже даёт итоговый протокол
    total = int(sys.argv[1]) if len(sys.argv) > 1 else None
    try:
        sys.exit(main(total))
    except KeyboardInterrupt:
        log("\nТест остановлен оператором.")
        sys.exit(report(total, aborted=True))
