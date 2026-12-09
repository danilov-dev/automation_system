#!/usr/bin/env python3
"""Проверка COM-портов на DUT. Запускается мастером (test_serial_master.py) по ssh, сам по себе не работает.
Нужен pyserial: sudo apt install python3-serial (пользователь в группе dialout).

Параметр - группы "режим;число_портов;режим;число_портов": например "232;1;422;7".
Режимы: 232, 422, 485fd (4 провода), 485hd (2 провода). Режим порта выставляется перемычками на плате ДО запуска;
скрипт его не переключает и не определяет, а проверяет порт именно в этом режиме.
Для каждой группы мастер переключает UPort1150 в нужный режим, скрипт просит подключить нужный кабель к любому
ещё не проверенному порту, находит ответивший порт, проверяет его и просит отключить кабель.
  RS-232: линии RTS, DTR (выходы) и CTS, DSR, DCD, RI (входы) + данные;  остальные режимы: только данные.
  Данные: случайные байты в каждую сторону отдельно на 9600, 115200 (8N1 и 8E1) и 921600, ноль ошибок.
Распайка кабеля1 (RS-232, DUT <-> UPort1150), чтобы проверялись все линии включая RI. Кабель НЕсимметричный:
у разъёма DUT - 9 жил, а у UPort1150 всего 8 сигналов (RI нет), поэтому на стороне UPort жилы коммутируются так:
  GND-GND, TXD DUT -> RXD UPort, RXD DUT <- TXD UPort,
  RTS DUT -> CTS UPort, CTS DUT <- RTS UPort,
  DTR DUT -> DSR UPort (DCD UPort не используется),
  DSR, DCD и RI DUT <- DTR UPort (одна линия DTR UPort питает три входа DUT).
Следствие: DSR, DCD и RI DUT различаются между собой только по обрыву; замыкание этих трёх пинов друг с другом не видно.
Нет ответа на порту - это либо не тот кабель/порт/перемычки, либо мёртвый порт; по логу различить нельзя:
через 20 с скрипт выводит подсказку, через 40 с предлагает ввести метку порта (FAIL "нет обмена").
Ctrl+C у мастера или остановка мастера - итоговый протокол по уже проверенному."""
import argparse, glob, json, os, random, re, select, signal, socket, subprocess, sys, time
from datetime import datetime
import serial, serial.rs485

BASE = (9600, "8N1")
POINTS = [(9600, "8N1"), (115200, "8N1"), (115200, "8E1"), (921600, "8N1")]  # (скорость, формат)
MODES = {"232": "RS-232", "422": "RS-422", "485fd": "RS-485 4W", "485hd": "RS-485 2W"}
CABLES = {"232": "кабель1 (DB9)", "422": "кабель2 (клеммная колодка)", "485fd": "кабель2 (клеммная колодка)",
          "485hd": "кабель3 (клеммная колодка)"}
SETSERIAL_MODE = {"232": 0, "485hd": 1, "422": 2, "485fd": 3}  # для --soft-mode (setserial ... port N)
HINT_SEC, ASK_SEC = 20, 40  # через сколько секунд молчания: подсказка / вопрос оператору
# Шаги проверки линий RS-232: ((RTS, DTR) DUT, (RTS, DTR) партнёра). У каждой стороны проходят все 4 комбинации.
LINE_STEPS = [((0, 0), (0, 0)), ((1, 0), (0, 1)), ((0, 1), (1, 0)), ((1, 1), (1, 1))]
RESULTS = {}    # порт -> (измерено, режим, статус); ключ "?метка" - порт, не ответивший, по словам оператора
CURRENT = None  # порт, который проверяется прямо сейчас
STDIN_OPEN = True
DETAIL = {}     # порт -> {"control_lines": ..., "data_lines": [...]}: подробности для JSON

JSON_OUT = "/tmp/tsr_results_com.jsonl"  # результаты для JSON-протокола раннера (по строке на порт)


def jsave(rec, reset=False):
    """Дописывает результат порта в JSON_OUT (reset - начать файл заново). Раннер забирает файл после теста;
    при автономном запуске файл просто лежит в /tmp. Ошибка записи тест не прерывает."""
    try:
        with open(JSON_OUT, "w" if reset else "a", encoding="utf-8") as f:
            if rec:
                f.write(json.dumps({"timestamp": int(time.time()), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


class Aborted(Exception):
    """Мастер закрыл соединение или перестал отвечать."""


def log(msg=""):
    print(f"[{datetime.now():%H:%M:%S}] {msg}" if msg else "", flush=True)


class Link:
    """TCP-канал к мастеру: текстовые команды, ответы по строкам."""
    def __init__(self, addr):
        host, port = addr.rsplit(":", 1)
        self.f = socket.create_connection((host, int(port)), timeout=60).makefile("rw", encoding="utf-8", newline="\n")

    def send(self, text):
        try:
            self.f.write(text + "\n")
            self.f.flush()
        except OSError:
            raise Aborted("соединение с мастером потеряно")

    def expect(self, prefix):
        try:
            line = self.f.readline()
        except OSError:
            raise Aborted("мастер не отвечает")
        if not line:
            raise Aborted("мастер закрыл соединение")
        line = line.strip()
        if line.startswith("ERR"):
            raise RuntimeError("мастер: " + line[3:].strip())
        if not line.startswith(prefix):
            raise RuntimeError(f"неожиданный ответ мастера: {line}")
        return line

    def cmd(self, text, prefix="OK"):
        self.send(text)
        return self.expect(prefix)


def rbytes(seed, n):
    return random.Random(seed).randbytes(n)  # обе стороны получают одинаковые "случайные" данные по seed


def errors(want, got):
    return abs(len(want) - len(got)) + sum(a != b for a, b in zip(want, got))


def apply(ser, baud, fmt):
    ser.baudrate, ser.bytesize, ser.parity, ser.stopbits = baud, int(fmt[0]), fmt[1], int(fmt[2])


def set_lines(ser, rts, dtr):
    ser.rts, ser.dtr = bool(rts), bool(dtr)


def get_lines(ser):
    """Входы порта: (CTS, DSR, DCD, RI)."""
    try:
        return int(ser.cts), int(ser.dsr), int(ser.cd), int(ser.ri)
    except (OSError, serial.SerialException):
        return 0, 0, 0, 0


def set_mode(ser, mode):
    """485hd: просим драйвер управлять направлением (TIOCSRS485). Возвращает пояснение, если не вышло."""
    try:
        ser.rs485_mode = serial.rs485.RS485Settings(rts_level_for_tx=True, rts_level_for_rx=False,
                                                    loopback=False) if mode == "485hd" else None
    except (ValueError, OSError, serial.SerialException) as e:
        try:
            ser.rs485_mode = None  # pyserial запоминает неудачный режим и потом ломает любую настройку порта
        except (ValueError, OSError, serial.SerialException):
            pass
        return f"драйвер не принял TIOCSRS485 ({e}): направление RS-485 должно переключаться аппаратно" \
            if mode == "485hd" else ""
    return ""


def tag(key):
    """'/dev/ttyS2' -> 'COM-1 (ttyS2, RS-232)'. Номер - по порядку проверки."""
    keys = list(RESULTS)
    n = keys.index(key) + 1 if key in keys else len(keys) + 1
    name = f"метка {key[1:]}" if key.startswith("?") else os.path.basename(key)
    mode = RESULTS[key][1] if key in RESULTS else "?"
    return f"COM-{n} ({name}, {MODES.get(mode, mode)})"


def candidates(globs):
    """Порты-кандидаты. У ttyS* берём только зарегистрированные ядром UART (type != 0), часть из них может быть
    ни к чему не подключена."""
    out = []
    for g in globs:
        for p in glob.glob(g):
            if p.startswith("/dev/ttyS"):
                try:
                    if open(f"/sys/class/tty/{os.path.basename(p)}/type").read().strip() == "0":
                        continue
                except OSError:
                    continue
            out.append(p)
    return sorted(set(out), key=lambda p: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", p)])


EXCLUDED = set()  # порты, на которых была ошибка записи: возвращаются в работу, когда устройство пропадёт и появится снова


def open_ports(cands, mode, soft):
    ports, notes = {}, set()
    for tty in cands:
        if soft:  # стенд: "виртуальные перемычки" - режим порта DUT переключается программно
            r = subprocess.run(([] if os.geteuid() == 0 else ["sudo", "-n"]) + ["setserial", tty, "port", str(SETSERIAL_MODE[mode])], capture_output=True, text=True)
            if r.returncode:
                log(f"  {os.path.basename(tty)}: НЕ УДАЛОСЬ переключить режим на {MODES[mode]} "
                    f"({(r.stderr or r.stdout).strip() or 'код ' + str(r.returncode)}). Порт останется в прежнем режиме. "
                    "Нужен sudo без пароля для setserial (файл в /etc/sudoers.d/).")
        try:
            ser = serial.Serial(tty, BASE[0], timeout=0.2)
            apply(ser, *BASE)
        except (serial.SerialException, OSError, ValueError) as e:
            log(f"  {os.path.basename(tty)} недоступен ({e}) - пропущен")
            continue
        notes.add(set_mode(ser, mode))
        if mode == "232":
            set_lines(ser, 0, 0)
        ports[tty] = ser
    for note in notes - {""}:
        log("  " + note)
    return ports


def refresh_ports(ports, globs, mode, soft):
    """Подхватывает порты, появившиеся после старта (USB-адаптеры), и убирает пропавшие."""
    for t in list(ports):
        if not os.path.exists(t):
            try:
                ports[t].close()
            except Exception:
                pass
            del ports[t]
            log(f"  {os.path.basename(t)}: порт пропал из системы.")
    EXCLUDED.intersection_update(p for p in EXCLUDED if os.path.exists(p))
    new = [t for t in candidates(globs) if t not in ports and t not in EXCLUDED]
    if new:
        got = open_ports(new, mode, soft)
        ports.update(got)
        if got:
            log("  Появились порты: " + ", ".join(os.path.basename(t) for t in got))


def operator_line():
    """Строка, введённая оператором (None - ничего нет). Не блокируется."""
    global STDIN_OPEN
    if not STDIN_OPEN:
        return None
    try:
        if not select.select([sys.stdin.fileno()], [], [], 0)[0]:
            return None
        data = os.read(sys.stdin.fileno(), 4096).decode(errors="ignore")
    except (OSError, ValueError):
        STDIN_OPEN = False
        return None
    if not data:
        STDIN_OPEN = False
        return None
    return next((x.strip() for x in data.splitlines() if x.strip()), None)


def scan(m, ports, mode):
    """Какие порты сейчас подключены к партнёру. По данным: во все порты уходит метка '#номер;', партнёр
    сообщает, что принял. В RS-232 ещё по линиям: партнёр качает RTS/DTR, на подключённом порту входы меняются."""
    found = set()
    names = list(ports)
    if mode == "232":
        m.send("TOGGLE 0.6")
        m.expect("READY")
        seen = {t: set() for t in names}
        end = time.time() + 0.6
        while time.time() < end:
            for t in names:
                seen[t].add(get_lines(ports[t]))
            time.sleep(0.02)
        m.expect("OK")
        found |= {t for t in names if len(seen[t]) > 1}
    m.send("LISTEN 0.4")
    m.expect("READY")
    for i, t in enumerate(names):
        try:
            ports[t].write(f"#{i};".encode())
            ports[t].flush()
        except (OSError, serial.SerialException) as e:
            log(f"  {os.path.basename(t)}: ошибка записи ({e}) - порт исключён до переподключения устройства "
                f"(если это USB-адаптер - вытащите и вставьте его снова; причину смотрите в dmesg).")
            try:
                ports[t].close()
            except Exception:
                pass
            del ports[t]
            EXCLUDED.add(t)
    data = bytes.fromhex(m.expect("DATA")[4:].strip())
    found |= {names[int(i)] for i in re.findall(rb"#(\d+);", data) if int(i) < len(names)}
    return {t for t in found if t in ports}


def wait_port(m, ports, mode, done, step, total, got, count, globs, soft):
    """Ждёт подключения к ещё не проверенному порту. Возвращает порт, либо '?метка' - если порт не ответил и оператор
    подтвердил, что кабель подключён (FAIL 'нет обмена')."""
    log(f"\n[ОЖИДАНИЕ] Порт {step}/{total or '?'} ({MODES[mode]}, {got + 1}-й из {count or '?'}): подключите {CABLES[mode]} "
        f"к любому ещё не проверенному порту этого режима...")
    warned, t0, hinted, asked = set(), time.time(), False, False
    while True:
        refresh_ports(ports, globs, mode, soft)
        present = scan(m, ports, mode)
        if present:
            t0 = time.time()  # молчание отсчитываем с момента, когда ни один порт не отвечает
        warned &= present  # кабель отключили - при следующем подключении предупреждаем заново
        fresh = sorted(present - set(done))
        if fresh:
            return fresh[0]
        for t in sorted(present - warned):  # партнёр отвечает на уже проверенном порту
            warned.add(t)
            log(f"  Партнёр отвечает на {os.path.basename(t)}: порт {tag(t)} уже проверен на шаге {done[t]} - подключите к другому.")
        silent = time.time() - t0
        if not present and not hinted and silent > HINT_SEC:
            hinted = True
            log(f"  Ответа нет {HINT_SEC} с: проверьте {CABLES[mode]}, перемычки порта (нужен {MODES[mode]}), питание порта. "
                f"Слушаю порты: {', '.join(os.path.basename(t) for t in ports) or 'нет ни одного'} (другие порты задаются --dut-ports)."
                + ("" if soft else " Режим портов DUT скрипт сам НЕ переключает (предполагаются перемычки на плате); "
                   "для стенда с USB-адаптерами запускайте с --soft-mode."))
        if not present and not asked and silent > ASK_SEC:
            asked = True
            log(f"  Ответа нет {ASK_SEC} с. Если {CABLES[mode]} подключён к порту режима {MODES[mode]}, введите метку "
                f"порта (например COM3) и Enter - будет записан FAIL «нет обмена»; иначе продолжайте искать.")
        if asked:
            label = operator_line()
            if label:
                return "?" + label


def check_lines(m, ser):
    """RS-232: проверка линий. Возвращает список плохих линий."""
    bad = set()
    for (drts, ddtr), (mrts, mdtr) in LINE_STEPS:
        set_lines(ser, drts, ddtr)
        cts, dsr, _ = map(int, m.cmd(f"LINES {mrts} {mdtr}", "LINES").split()[1:])  # DCD UPort в кабеле не задействован
        c, d, cd, ri = get_lines(ser)
        # CTS DUT <- RTS партнёра; DSR, DCD, RI DUT <- DTR партнёра; RTS DUT -> CTS партнёра; DTR DUT -> DSR партнёра
        bad |= {n for n, (got, want) in {"CTS": (c, mrts), "DSR": (d, mdtr), "DCD": (cd, mdtr), "RI": (ri, mdtr),
                                         "RTS": (cts, drts), "DTR": (dsr, ddtr)}.items() if got != want}
    set_lines(ser, 0, 0)
    return sorted(bad)


def point(m, ser, baud, fmt):
    """Одна точка матрицы: данные в каждую сторону отдельно. Возвращает (n, ошибок передачи, ошибок приёма)."""
    n = min(max(baud // 5, 512), 32768)  # около 2 с на каждое направление, но не больше буфера приёма порта
    m.cmd(f"SET {baud} {fmt}")
    apply(ser, baud, fmt)
    sec = n * 10 / baud + 3
    ser.reset_input_buffer()
    seed = random.getrandbits(32)  # DUT -> партнёр
    m.send(f"RX {n} {seed} {sec:.1f}")
    m.expect("READY")
    ser.write(rbytes(seed, n))
    ser.flush()
    tx_err = int(m.expect("RXRES").split()[2])
    seed = random.getrandbits(32)  # партнёр -> DUT
    quiet = 0  # собственное эхо (RS-485 без отключения приёма) может прийти с задержкой: сбрасываем до тишины
    while quiet < 2:
        time.sleep(0.05)
        if ser.in_waiting:
            ser.reset_input_buffer()
            quiet = 0
        else:
            quiet += 1
    ser.timeout = sec
    m.send(f"TX {n} {seed}")
    got = ser.read(n)
    ser.timeout = 0.2
    m.expect("OK")
    return n, tx_err, errors(rbytes(seed, n), got)


def check_port(m, key, ser, mode):
    """'OK' или 'FAIL: ...'. Если измерить не удалось (ошибка, потеря связи с мастером) - исключение."""
    bad = []
    DETAIL[key] = det = {"control_lines": None, "data_lines": []}
    try:
        if mode == "232":
            lines = check_lines(m, ser)
            det["control_lines"] = {"comment": "OK" if not lines else "ошибки: " + ", ".join(lines), "result": not lines}
            log("  RS-232 линии RTS DTR CTS DSR DCD RI: " + ("OK" if not lines else "ошибки: " + ", ".join(lines)))
            if lines:
                bad.append("линии " + ", ".join(lines))
        for i, (baud, fmt) in enumerate(POINTS, 1):
            n, tx, rx = point(m, ser, baud, fmt)
            res = ([f"передача: ошибок {tx} из {n}"] if tx else []) + ([f"приём: ошибок {rx} из {n}"] if rx else [])
            if res:
                bad.append(f"{baud} {fmt}: " + "; ".join(res))
            status = "OK" if not bad else "FAIL: " + "; ".join(bad)
            RESULTS[key] = (False, mode, f"не завершён ({i} из {len(POINTS)} точек" + (", ошибок нет)" if not bad else "; " + "; ".join(bad) + ")"))
            det["data_lines"].append({"baudrate": baud, "framing": fmt, "comment": "; ".join(res) or f"OK ({n} байт в каждую сторону)", "result": not res})
            log(f"  {MODES[mode]} {baud} {fmt}: " + ("; ".join(res) or f"OK ({n} байт в каждую сторону)")
                + (f"  >>>  {status}" if i == len(POINTS) else ""))
        return status
    finally:  # возвращаем порт и партнёра на базовые настройки, чтобы продолжать поиск следующего порта
        try:
            apply(ser, *BASE)
            m.cmd(f"SET {BASE[0]} {BASE[1]}")
        except (Aborted, OSError, RuntimeError, serial.SerialException):
            pass


def jsave_port(key, mode, status, det):
    """Запись порта в JSON. Метка оператора (\"?COM3\" - порт не ответил) идёт в поле port как есть."""
    det = det or {"control_lines": None, "data_lines": []}
    jsave({"port": key[1:] if key.startswith("?") else os.path.basename(key), "mode": mode, **det,
           "comment": status, "result": status == "OK"})


def total_of(groups):
    """Общее число портов; None, если у какой-то группы число не задано (идёт до Ctrl+C)."""
    return None if any(n is None for _, n in groups) else sum(n for _, n in groups)


def report(total, groups, aborted=False):
    end = "" if not aborted else " (ПРЕРВАН)"
    log("\n" + "=" * 50 + f"\nИТОГОВЫЙ ПРОТОКОЛ{end}\n" + "=" * 50)
    for i, (key, (_, mode, status)) in enumerate(RESULTS.items(), 1):
        log(f"{i}. {tag(key)}: {status}")
    if CURRENT:
        log(f"ПРЕРВАН НА ПОРТУ {tag(CURRENT)}: проверка не завершена")
    ok = bool(RESULTS) and not CURRENT and all(measured and s == "OK" for measured, _, s in RESULTS.values())
    for mode in dict.fromkeys(m for m, _ in groups):
        need = sum(n or 0 for m_, n in groups if m_ == mode)
        have = sum(1 for measured, m_, _ in RESULTS.values() if measured and m_ == mode)
        if have < need:
            ok = False
            log(f"НЕ ПРОВЕРЕНО: {MODES[mode]} - {need - have} из {need}")
    log("ИТОГ: " + ("ВСЕ ПОРТЫ OK" if ok else "ЕСТЬ ЗАМЕЧАНИЯ"))
    return 0 if ok else 1


def main(groups, addr, globs, soft):
    global CURRENT
    total = total_of(groups)
    log("СТЕНД COM-ДИАГНОСТИКИ. Группы: " + "; ".join(f"{MODES[m]} x{n or '(до Ctrl+C)'}" for m, n in groups) + f". Всего портов: {total or '?'}.")
    log("Матрица: " + ", ".join(f"{b} {f}" for b, f in POINTS) + ". Норма: ноль потерянных и искажённых байт.")
    m = Link(addr)
    jsave(None, reset=True)
    done = {}  # порт -> номер шага; только порты с выполненным измерением (результат может быть и FAIL)
    for gi, (mode, count) in enumerate(groups, 1):
        log(f"\n=== Группа {gi}/{len(groups)}: {MODES[mode]}, портов {count or 'сколько подключите, до Ctrl+C'}, {CABLES[mode]} ===")
        m.cmd(f"MODE {mode}")
        ports = open_ports(candidates(globs), mode, soft)
        if not ports:
            log("  Пока нет ни одного последовательного порта - жду их появления (USB-адаптеры подхватываются на лету).")
        else:
            log("  Порты-кандидаты: " + ", ".join(os.path.basename(t) for t in ports)
            + ("" if soft else f"  (режим {MODES[mode]} на DUT должен быть выставлен перемычками; --soft-mode - переключать программно)"))
        try:
            got = 0
            while count is None or got < count:
                step = len(done) + 1
                key = wait_port(m, ports, mode, done, step, total, got, count, globs, soft)
                if key in done:  # оператор ввёл метку, которая уже записана
                    log(f"  Метка {key[1:]} уже записана на шаге {done[key]}.")
                    continue
                CURRENT = key
                RESULTS[key] = (False, mode, "не завершён")  # повторная проверка заменяет прежний результат порта
                if key.startswith("?"):
                    status = f"FAIL: нет обмена в режиме {MODES[mode]} (порт указан оператором)"
                    log(f"[ТЕСТ] {tag(key)}: {status}")
                    RESULTS[key] = (True, mode, status)
                    jsave_port(key, mode, status, {"control_lines": None, "data_lines": []})
                    done[key] = step
                    got += 1
                else:
                    log(f"[ТЕСТ] {tag(key)}: партнёр ответил.")
                    try:
                        status = check_port(m, key, ports[key], mode)
                        RESULTS[key] = (True, mode, status)
                        jsave_port(key, mode, status, DETAIL.get(key))
                        done[key] = step  # измерение получено - порт проверен, даже если результат FAIL
                        got += 1
                    except Aborted:
                        raise
                    except Exception as e:
                        status = f"FAIL: ошибка, измерение не выполнено: {e}"
                        RESULTS[key] = (False, mode, status)
                        jsave_port(key, mode, status, DETAIL.get(key))
                        log(f"  >>>  {status}\n  Порт не засчитан - повторите проверку этого или другого порта.")
                    if count is None or got < count or gi < len(groups):  # после самого последнего порта тест завершается сразу
                        log("  Отключите кабель от порта.")
                    if count is None or got < count:  # внутри группы ждём отключения; на стыке групп не ждём - дальше другой режим и кабель
                        while key in scan(m, ports, mode):
                            pass
                CURRENT = None
        finally:
            for ser in ports.values():
                ser.close()
    return report(total, groups)


def _on_signal(*_):
    raise KeyboardInterrupt


def cli(argv=None):
    signal.signal(signal.SIGTERM, _on_signal)
    ap = argparse.ArgumentParser(description="Проверка COM-портов на DUT (запускается мастером)")
    ap.add_argument("groups", help='группы "режим;число;режим;число", например "232;1;422;7" (режимы 232, 422, 485fd, 485hd); число у последней группы можно опустить - она идёт до Ctrl+C')
    ap.add_argument("--master", required=True, help="host:port TCP-канала мастера")
    ap.add_argument("--ports", default="/dev/ttyS*", help="маски портов DUT через запятую (по умолчанию /dev/ttyS*)")
    ap.add_argument("--soft-mode", action="store_true",
                    help="стенд: режим порта DUT переключать программно (setserial), вместо перемычек")
    args = ap.parse_args(argv)
    parts, groups, i = [x for x in args.groups.split(";") if x != ""], [], 0
    while i < len(parts):
        if parts[i] not in MODES:
            ap.error("groups: ожидается 'режим;число;режим;число' (число можно опустить), режимы: " + ", ".join(MODES))
        if i + 1 < len(parts) and parts[i + 1].isdigit() and 0 < int(parts[i + 1]) <= 99:  # 232 и 422 - режимы, не числа портов
            groups.append((parts[i], int(parts[i + 1])))
            i += 2
        else:
            groups.append((parts[i], None))
            i += 1
    if not groups:
        ap.error("groups: не задан ни один режим")
    if any(n is None for _, n in groups[:-1]):
        ap.error("groups: число портов можно опустить только у последней группы (она идёт до Ctrl+C)")
    try:
        sys.exit(main(groups, args.master, args.ports.split(","), args.soft_mode))
    except (KeyboardInterrupt, Aborted) as e:
        log(f"\nТест остановлен: {e or 'оператором'}.")
        sys.exit(report(total_of(groups), groups, aborted=True))


if __name__ == "__main__":
    cli()
