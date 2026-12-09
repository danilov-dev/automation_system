#!/usr/bin/env python3
"""Стенд проверки Ethernet-портов (Debian/Ubuntu, без root; нужен iperf 2: sudo apt install iperf).

Партнёр: другой ПК с адресом 192.168.1.1, DHCP-сервером и запущенным `iperf -s`. Оператор по очереди
подключает кабель к LAN-портам проверяемого ПК; скрипт ждёт подъёма линка и адреса по DHCP, затем
меряет скорость iperf в обе стороны (передача, затем приём) и сравнивает с нормой.
Требования к проверяемому ПК: ОС сама настраивает проводные порты по DHCP (NetworkManager и т.п.) и не
блокирует входящие подключения на TCP 5001 (в режиме iperf -r сервер подключается обратно к проверяемому ПК).

Запуск:  python3 eth_port_check.py [число_портов]
  без параметра - порты по очереди (1/?, 2/?, ...), в конце жмёте Ctrl+C;
  с параметром  - (1/4, 2/4, ...) тест сам завершается после последнего порта.
Прервать можно в любой момент (Ctrl+C или Stop в PyCharm): в лог запишется всё, что успели проверить.
Запускать как обычный Python-скрипт, не через pytest."""
import fcntl, json, os, shutil, signal, socket, struct, subprocess, sys, time
from datetime import datetime

SERVER = "192.168.1.1"  # ПК-партнёр с запущенным iperf -s
TEST_SEC = 10           # длительность измерения в каждую сторону, с
NORM_MBPS = 900         # минимум в каждую сторону, Мбит/с (для гигабитных портов; подберите под свои ТУ)
DHCP_SEC = 30           # сколько ждать адрес по DHCP после подъёма линка, с
NET = "/sys/class/net/"
LOG = None
RESULTS = {}    # порт -> (передача, приём, статус); передача и приём = None, если измерить не удалось
CURRENT = None  # порт, который проверяется прямо сейчас

JSON_OUT = "/tmp/tsr_results_lan.jsonl"  # результаты для JSON-протокола раннера (по строке на проверенный порт)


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
        return open(path).read().strip()
    except OSError:
        return ""


def tag(iface):
    """'enp3s0' -> 'LAN-1 (enp3s0)'. Номер - по порядку проверки."""
    ports = list(RESULTS)
    return f"LAN-{ports.index(iface) + 1 if iface in ports else len(ports) + 1} ({iface})"


def ethernet_ports():
    """Физические проводные интерфейсы: есть устройство (не виртуальный), не Wi-Fi, тип Ethernet."""
    return sorted(n for n in os.listdir(NET)
                  if os.path.exists(f"{NET}{n}/device") and rd(f"{NET}{n}/type") == "1"
                  and not any(os.path.exists(f"{NET}{n}/{w}") for w in ("wireless", "phy80211")))


def link_up(iface):
    return rd(f"{NET}{iface}/carrier") == "1"  # у выключенного интерфейса файл не читается -> линка нет


def state(iface):
    if not int(rd(f"{NET}{iface}/flags") or "0", 16) & 1:
        return "выключен"
    return "линк есть" if link_up(iface) else "нет линка"


def ipv4(iface):
    """Адрес интерфейса (SIOCGIFADDR) или None, если адреса ещё нет."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            return socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", iface.encode()[:15]))[20:24])
        except OSError:
            return None


def run_iperf():
    """Возвращает (передача, приём) в Мбит/с. -r: сначала клиент -> сервер, затем сервер -> клиент;
    -y C: результат строками CSV, скорость (бит/с) - последнее поле."""
    try:
        r = subprocess.run(["iperf", "-c", SERVER, "-t", str(TEST_SEC), "-r", "-y", "C"],
                           capture_output=True, text=True, timeout=2 * TEST_SEC + 30)
    except subprocess.TimeoutExpired:
        raise RuntimeError("iperf не завершился вовремя (сервер не отвечает или блокируется TCP 5001)")
    speeds = []
    for line in r.stdout.splitlines():
        fields = line.split(",")
        try:
            if len(fields) >= 9:
                speeds.append(float(fields[-1]) / 1e6)
        except ValueError:
            pass
    if len(speeds) < 2:
        raise RuntimeError("iperf не вернул результат в обе стороны: " + " ".join((r.stderr or r.stdout).split())[:200])
    return speeds[0], speeds[1]


def check_port(iface):
    """Возвращает (линк Мбит/с, передача Мбит/с, приём Мбит/с). Если измерить не удалось - исключение."""
    for _ in range(DHCP_SEC * 2):  # ждём адрес по DHCP
        ip = ipv4(iface)
        if ip and not ip.startswith("169.254."):  # 169.254.* - заглушка без DHCP
            break
        if not link_up(iface):
            raise RuntimeError("линк пропал до получения адреса")
        time.sleep(0.5)
    else:
        raise RuntimeError(f"адрес по DHCP не получен за {DHCP_SEC} с")
    link = max(int(rd(f"{NET}{iface}/speed") or 0), 0)
    log(f"  Линк {link} Мбит/с, адрес {ip}, измерение iperf (около {2 * TEST_SEC} с)...")
    return (link, *run_iperf())


def report(total, aborted=False):
    end = "" if not aborted else " (ЗАВЕРШЁН ОПЕРАТОРОМ)" if total is None else " (ПРЕРВАН ОПЕРАТОРОМ)"
    log("\n" + "=" * 50 + f"\nИТОГОВЫЙ ПРОТОКОЛ{end}\n" + "=" * 50)
    for i, (iface, (tx, rx, status)) in enumerate(RESULTS.items(), 1):
        speed = f"передача {tx:.0f}, приём {rx:.0f} Мбит/с - " if tx is not None else ""
        log(f"{i}. {tag(iface)}: {speed}{status}")
    if CURRENT:
        log(f"ПРЕРВАН НА ПОРТУ {tag(CURRENT)}: результат не получен")
    untested = total - sum(1 for tx, _, _ in RESULTS.values() if tx is not None) if total else 0
    if untested > 0:
        log(f"НЕ ПРОВЕРЕНО ПОРТОВ: {untested} из {total}")
    if total is None:
        log("Число портов не задано: полнота проверки не контролируется.")
    ok = bool(RESULTS) and all(s == "OK" for _, _, s in RESULTS.values()) and not CURRENT and untested <= 0
    log("ИТОГ: " + (("ВСЕ ПОРТЫ OK" if total else "ВСЕ ПРОВЕРЕННЫЕ ПОРТЫ OK") if ok else "ЕСТЬ ЗАМЕЧАНИЯ"))
    return 0 if ok else 1


def main(total):
    global LOG, CURRENT
    if not shutil.which("iperf"):
        print("Не найден iperf. Установите: sudo apt install iperf")
        return 2
    logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eth_test_logs")
    os.makedirs(logdir, exist_ok=True)
    LOG = open(os.path.join(logdir, f"eth_{datetime.now():%Y%m%d_%H%M%S}.log"), "w", encoding="utf-8")
    log("СТЕНД ETHERNET-ДИАГНОСТИКИ. " + (f"Портов к проверке: {total}. Ctrl+C - прервать тест." if total else
        "Число портов не задано: проверяйте порты по очереди, в конце нажмите Ctrl+C."))
    log(f"Лог: {LOG.name}")
    jsave(None, reset=True)
    ports = ethernet_ports()
    if not ports:
        log("Проводных сетевых интерфейсов в системе нет - проверять нечего.")
        return 1
    log("Сетевые интерфейсы: " + ", ".join(f"{n} ({state(n)})" for n in ports))
    log(f"Партнёр: iperf-сервер {SERVER}. Норма: не менее {NORM_MBPS} Мбит/с в каждую сторону.")

    # Проверенный порт -> номер шага. Сюда попадают только порты, на которых измерение выполнено
    # (результат может быть и FAIL). Если измерить не удалось (ошибка), порт можно проверить повторно.
    done = {}
    while total is None or len(done) < total:
        step = len(done) + 1
        log(f"\n[ОЖИДАНИЕ] LAN-порт {step}/{total or '?'}: подключите кабель к ещё не проверенному порту...")
        warned = set()
        while True:
            up = {n for n in ethernet_ports() if link_up(n)}
            warned &= up  # кабель отключили - при следующем подключении предупреждаем заново
            fresh = sorted(up - set(done))
            if fresh:
                break
            for n in sorted(up - warned):  # линк на уже проверенном порту
                warned.add(n)
                log(f"  Кабель на {n}: порт {tag(n)} уже проверен на шаге {done[n]} - подключите к другому.")
            time.sleep(0.5)

        iface = fresh[0]
        CURRENT = iface
        log(f"[ТЕСТ] {tag(iface)}: линк поднялся.")
        try:
            link, tx, rx = check_port(iface)
            done[iface] = step  # измерение получено - порт проверен, даже если результат FAIL
            notes = []
            if tx < NORM_MBPS:
                notes.append(f"низкая скорость передачи {tx:.0f} < {NORM_MBPS} Мбит/с")
            if rx < NORM_MBPS:
                notes.append(f"низкая скорость приёма {rx:.0f} < {NORM_MBPS} Мбит/с")
            if 0 < link < NORM_MBPS:
                notes.append(f"линк согласован на {link} Мбит/с")
            status = "OK" if not notes else "FAIL: " + "; ".join(notes)
            log(f"  передача {tx:.0f} Мбит/с, приём {rx:.0f} Мбит/с (норма {NORM_MBPS})  >>>  {status}")
        except Exception as e:
            tx = rx = None
            status = f"FAIL: ошибка, измерение не выполнено: {e}"
            log(f"  >>>  {status}\n  Порт не засчитан - повторите проверку этого или другого порта.")
        RESULTS[iface] = (tx, rx, status)  # повторная проверка заменяет прежний результат порта
        jsave({"port": iface, "speed": {"read": None if rx is None else round(rx, 1), "write": None if tx is None else round(tx, 1)},
               "comment": status, "result": status == "OK"})  # read - приём, write - передача
        CURRENT = None
        if total is not None and len(done) >= total:
            # Последний порт: сразу итоговый протокол. При запуске через раннер он уходит на Raspberry по этому же
            # кабелю, поэтому отключать его до получения протокола нельзя.
            log("  Все порты проверены. Кабель пока не отключайте: протокол передаётся по нему же.")
            break
        if total is None:
            log("  Если это был последний порт - кабель НЕ отключайте, нажмите Ctrl+C: протокол придёт по этому же кабелю. "
                "Иначе отключите кабель и подключите к следующему порту.")
        else:
            log("  Отключите кабель и подключите к следующему порту (связь с Raspberry на время пропадёт - это нормально).")
        while link_up(iface):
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
