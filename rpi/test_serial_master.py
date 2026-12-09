#!/usr/bin/env python3
"""Мастер стенда проверки COM-портов: Raspberry Pi 4 + Moxa UPort1150 (по умолчанию /dev/ttyUSB0), LAN к DUT.
Нужен pyserial (sudo apt install python3-serial), ssh по ключу на DUT и sudo без пароля для setserial.

Запуск:  python3 test_serial_master.py "232;1;422;7" [--dut user@host]
  "232;1;422;7" - группы "режим;число портов": 1 порт RS-232, затем 7 портов RS-422 (режимы 232, 422, 485fd, 485hd).
  Число у последней группы можно опустить ("232;1;422"): она идёт, пока оператор не нажмёт Ctrl+C.
  Мастер копирует test_serial_dut.py на DUT и запускает его по ssh: приглашения и результаты выводятся здесь,
  в консоль и в файл лога (com_master_logs/), а оператор отвечает здесь же. Сам мастер служит партнёром DUT:
  по TCP-каналу выполняет его команды (переключить режим UPort1150, скорость, принять или отправить данные, линии).
Настройка DUT не нужна: с паролем (--dut-password или DUT_PASSWORD, нужен sshpass на Pi) вход по ssh и запуск от root
через sudo делает мастер. Адрес DUT по умолчанию определяется сам (аренда dnsmasq + ответ ssh), --dut нужен только если это не получилось.
Остановка: Ctrl+C - DUT напечатает итоговый протокол по уже проверенному.
Отладка на одной машине: --dut local (скрипт DUT запускается как обычный процесс)."""
import argparse, os, random, shlex, socket, subprocess, sys, termios, threading, time
from datetime import datetime
import serial
import dut_discovery

MODE_NUM = {"232": 0, "485hd": 1, "422": 2, "485fd": 3}  # sudo setserial /dev/ttyUSB0 port N
LOG = None


def emit(line=""):
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def rbytes(seed, n):
    return random.Random(seed).randbytes(n)  # DUT генерирует те же данные по seed


def apply(ser, baud, fmt):
    ser.baudrate, ser.bytesize, ser.parity, ser.stopbits = baud, int(fmt[0]), fmt[1], int(fmt[2])


def set_lines(ser, rts, dtr):
    try:
        ser.rts, ser.dtr = bool(rts), bool(dtr)
    except (OSError, serial.SerialException):
        pass  # в режимах 422/485 линий нет


def get_lines(ser):
    """Входы UPort: (CTS, DSR, DCD)."""
    return int(ser.cts), int(ser.dsr), int(ser.cd)


class Partner:
    """UPort1150: режим переключается setserial, скорость и формат - pyserial."""
    def __init__(self, dev, setcmd):
        self.dev, self.setcmd = dev, setcmd
        self.open()

    def open(self):
        self.ser = serial.Serial(self.dev, 9600, timeout=0.2)
        apply(self.ser, 9600, "8N1")
        set_lines(self.ser, 0, 0)

    def mode(self, mode):
        self.ser.close()
        r = subprocess.run(self.setcmd.format(dev=self.dev, n=MODE_NUM[mode]), shell=True, capture_output=True, text=True)
        if r.returncode:
            self.open()
            raise RuntimeError(f"не удалось переключить режим: {r.stderr.strip() or r.stdout.strip()}")
        self.open()


def handle(p, line, reply):
    """Один запрос DUT; ответы - через reply."""
    cmd, *a = line.split()
    ser = p.ser
    if cmd == "MODE":
        p.mode(a[0])
        reply("OK")
    elif cmd == "SET":
        apply(ser, int(a[0]), a[1])
        reply("OK")
    elif cmd == "RX":  # принять n байт от DUT и сравнить с ожидаемыми по seed
        n, seed, sec = int(a[0]), int(a[1]), float(a[2])
        ser.reset_input_buffer()
        reply("READY")  # только теперь DUT начинает передачу
        ser.timeout = sec
        got = ser.read(n)
        ser.timeout = 0.2
        want = rbytes(seed, n)
        reply(f"RXRES {len(got)} {abs(n - len(got)) + sum(x != y for x, y in zip(want, got))}")
    elif cmd == "TX":  # отправить DUT n байт
        ser.write(rbytes(int(a[1]), int(a[0])))
        ser.flush()
        reply("OK")
    elif cmd == "LISTEN":  # слушать и вернуть всё принятое (метки портов DUT)
        ser.reset_input_buffer()
        reply("READY")
        buf, end = b"", time.time() + float(a[0])
        while time.time() < end:
            buf += ser.read(ser.in_waiting or 1)
        reply("DATA " + buf.hex())
    elif cmd == "TOGGLE":  # качать RTS/DTR, по этому DUT находит подключённый порт RS-232
        reply("READY")
        end, i = time.time() + float(a[0]), 0
        while time.time() < end:
            set_lines(ser, i & 1, (i >> 1) & 1)
            i += 1
            time.sleep(0.1)
        set_lines(ser, 0, 0)
        reply("OK")
    elif cmd == "LINES":  # выставить RTS/DTR и сообщить входы CTS/DSR/DCD
        set_lines(ser, int(a[0]), int(a[1]))
        time.sleep(0.05)
        reply("LINES %d %d %d" % get_lines(ser))
    else:
        reply("ERR неизвестная команда " + cmd)


def serve(conn, partner):
    f = conn.makefile("rw", encoding="utf-8", newline="\n")

    def reply(text):
        f.write(text + "\n")
        f.flush()
    try:
        for line in f:
            if line.strip():
                try:
                    handle(partner, line.strip(), reply)
                except (OSError, ValueError, IndexError, RuntimeError, termios.error, serial.SerialException) as e:
                    reply(f"ERR {e}")  # например, адаптер не поддерживает формат кадра
    except OSError:
        pass  # DUT отключился


def main(args):
    global LOG
    logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "com_master_logs")
    os.makedirs(logdir, exist_ok=True)
    LOG = open(os.path.join(logdir, f"com_{datetime.now():%Y%m%d_%H%M%S}.log"), "w", encoding="utf-8")
    emit(f"Мастер: UPort {args.uport}. Лог: {LOG.name}")
    try:
        partner = Partner(args.uport, args.setserial_cmd)
    except serial.SerialException as e:
        emit(f"Не открывается {args.uport}: {e}")
        return 2
    local = args.dut == "local"
    target, _ = (args.dut, None) if local else dut_discovery.resolve(args.dut, args.dut_user, args.leases, args.wait, emit)
    if not target:
        return 2
    args.dut = target
    srv = socket.socket()
    srv.bind(("", 0))
    srv.listen(1)
    if local:
        myip = "127.0.0.1"
    else:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((args.dut.split("@")[-1], 22))  # какой свой адрес видит DUT
            myip = s.getsockname()[0]
    dut_args = [args.groups, "--master", f"{myip}:{srv.getsockname()[1]}"] + \
               (["--ports", args.dut_ports] if args.dut_ports else []) + (["--soft-mode"] if args.soft_mode else [])
    script = args.dut_script
    # Общее ssh-соединение: пароль (если нет ключа) спрашивает scp в этом терминале один раз, а ssh, запущенный
    # без терминала, подключается через уже открытое соединение.
    ssh_opts = dut_discovery.SSH_BASE + ["-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/tsm-%C", "-o", "ControlPersist=10m"]
    pw = args.dut_password
    pre, env = dut_discovery.auth(pw)
    if not dut_discovery.check_sshpass(pw, emit):
        return 2
    user = args.dut.split("@")[0] if "@" in args.dut else ""
    use_sudo = (bool(pw) or args.sudo) and user != "root"  # скрипт DUT от root: порты и setserial без sudoers/dialout
    if local:
        cmd = [sys.executable, "-u", script] + dut_args
    else:
        remote = f"/tmp/{os.path.basename(script)}"
        r = subprocess.run([*pre, "scp", "-q", *ssh_opts, script, f"{args.dut}:{remote}"], capture_output=True, text=True, env=env)
        if r.returncode:
            emit(f"Не удалось скопировать скрипт на DUT: {r.stderr.strip() or r.returncode}"
                 + ("" if pw else " (нужен вход по ключу или пароль: --dut-password / переменная DUT_PASSWORD)"))
            return 2
        # --debug: DUT-скрипт идёт под pydevd и подключается к Python Debug Server IDE на DUT (нужен pydevd-pycharm на DUT)
        py_cmd = ["python3", "-u", "-m", "pydevd", "--client", "127.0.0.1", "--port", str(args.debug), "--file", remote] \
            if args.debug else ["python3", "-u", remote]
        run = " ".join(shlex.quote(x) for x in py_cmd + dut_args)
        if use_sudo:
            run = ("sudo -S -p '' " if pw else "sudo -n ") + run  # пароль sudo - первой строкой stdin
        cmd = [*pre, "ssh", *ssh_opts, args.dut, run]
    # отдельная сессия: Ctrl+C попадает только в мастер, а DUT успевает напечатать итоговый протокол
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            bufsize=1, start_new_session=True, env=env)
    if not local and use_sudo and pw:
        proc.stdin.write(pw + "\n")
        proc.stdin.flush()

    def pump_out():
        for line in proc.stdout:
            emit(line.rstrip("\n"))

    def pump_in():  # ввод оператора передаём DUT
        try:
            # sys.__stdin__ - настоящий stdin: отладчик IDE подменяет sys.stdin своей обёрткой, которая в потоке падает
            for line in (sys.__stdin__ or sys.stdin):
                proc.stdin.write(line)
                proc.stdin.flush()
            proc.stdin.close()
        except (OSError, ValueError):
            pass
    out = threading.Thread(target=pump_out, daemon=True)
    out.start()
    threading.Thread(target=pump_in, daemon=True).start()
    conn = None
    try:
        srv.settimeout(1)
        t0 = time.time()
        while conn is None:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                if proc.poll() is not None or time.time() - t0 > 60:
                    emit("DUT не подключился к мастеру (если выше ошибка ssh - настройте вход по ключу: ssh-copy-id " + args.dut + ").")
                    return 1
        serve(conn, partner)
    except KeyboardInterrupt:
        emit("\nМастер: остановлено оператором, ждём протокол DUT...")
    finally:
        if conn:
            conn.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        out.join(5)
        if not local:
            subprocess.run(["ssh", *ssh_opts, "-O", "exit", args.dut], capture_output=True, env=env)  # закрыть общее соединение
    return proc.returncode


def cli(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Мастер стенда проверки COM-портов (Pi + UPort1150)")
    ap.add_argument("groups", help='группы "режим;число;режим;число", например "232;1;422;7"')
    ap.add_argument("--dut", default="auto", help="user@host DUT по ssh; по умолчанию auto - поиск по арендам dnsmasq; local - отладка на одной машине")
    ap.add_argument("--dut-password", default=os.environ.get("DUT_PASSWORD") or None,
                    help="пароль пользователя DUT (ssh и sudo); по умолчанию переменная DUT_PASSWORD; без него - вход по ключу")
    ap.add_argument("--sudo", action="store_true", help="без пароля: запускать скрипт DUT через sudo -n")
    ap.add_argument("--dut-user", default=None, help="пользователь ssh на DUT при auto (по умолчанию - текущий)")
    ap.add_argument("--leases", default=dut_discovery.LEASES, help="файл аренд dnsmasq")
    ap.add_argument("--wait", type=int, default=60, help="сколько секунд ждать DUT при auto")
    ap.add_argument("--uport", default="/dev/ttyUSB0", help="порт UPort1150 на Pi")
    ap.add_argument("--dut-ports", default="", help="маски портов на DUT (по умолчанию /dev/ttyS*)")
    ap.add_argument("--soft-mode", action="store_true", help="стенд: DUT переключает режим своих портов программно")
    ap.add_argument("--setserial-cmd", default="sudo setserial {dev} port {n}", help="команда смены режима UPort1150")
    ap.add_argument("--debug", nargs="?", const=5678, type=int, default=None, metavar="ПОРТ",
                    help="отладка: DUT-скрипт идёт под pydevd и подключается к Python Debug Server IDE на DUT (порт по умолчанию 5678)")
    ap.add_argument("--dut-script", default=os.path.join(here, "test_serial_dut.py"))
    try:
        sys.exit(main(ap.parse_args(argv)))
    except KeyboardInterrupt:
        print("\nПрервано оператором.")
        sys.exit(130)


if __name__ == "__main__":
    cli()
