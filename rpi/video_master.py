#!/usr/bin/env python3
"""Мастер стенда проверки видеовыходов: Raspberry Pi 4 + HDMI-граббер (UVC, по умолчанию /dev/video0), LAN к DUT.
Нужны: ffmpeg и numpy (sudo apt install ffmpeg python3-numpy); v4l2-ctl (v4l-utils) - необязательно.

Запуск:  python3 video_master.py [число_выходов] [--dut user@host] [--grabber /dev/video0] [--internal]
  Мастер копирует video_dut.py на DUT и запускает его по ssh (как test_serial_master.py): приглашения и результаты
  выводятся здесь, в консоль и в файл лога (video_master_logs/). DUT сам выводит тестовую картинку на проверяемый выход
  (DRM/KMS), а по команде SHOWN мастер снимает кадры граббером и анализирует их: 8 цветных полос (каналы R, G, B,
  уровни белого и чёрного определяются по самой картинке, поэтому диапазон 16-235, усиление и масштаб граббера не мешают),
  16 ступеней серого, границы полос (геометрия: обрезка, сдвиг, масштаб), равномерность полос (шум), стабильность
  кадров (мерцание, потеря синхронизации). Анализ не зависит от разрешения кадра: все области заданы долями кадра.
Что анализ НЕ делает: не проверяет разрешение на входе граббера (USB-граббер его масштабирует; если граббер сообщает
входные тайминги через v4l2-ctl --query-dv-timings, они сверяются с режимом) и не оценивает резкость.
Граббер вместе с переходником - часть измерительной цепочки: ложное FAIL на VGA/DP может дать сам конвертер. Допуски - в
константах ниже; откалибруйте цепочку на заведомо исправном выходе.
Настройка DUT не нужна: с паролем (--dut-password или DUT_PASSWORD, нужен sshpass на Pi) вход по ssh и запуск от root через
sudo делает мастер. Адрес DUT по умолчанию определяется сам (аренда dnsmasq + ответ ssh).
Остановка: Ctrl+C - DUT напечатает итоговый протокол по уже проверенному и вернёт графическую оболочку.
Отладка на одной машине: --dut local (скрипт DUT запускается как обычный процесс)."""
import argparse, os, re, shlex, shutil, socket, subprocess, sys, tempfile, threading, time
from datetime import datetime
import numpy as np
import dut_discovery

# --- макет тестовой картинки (тот же, что в video_dut.py) ---
BARS = np.array([(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0), (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0)], float)
BAR_NAMES = ["белая", "жёлтая", "голубая", "зелёная", "пурпурная", "красная", "синяя", "чёрная"]
CH = "RGB"
BAR_END, STAIR_END, STEPS = 0.60, 0.80, 16
# --- допуски (доли размаха между белым и чёрным) ---
NOSIGNAL_SPAN = 40     # меньший размах белое-чёрное (из 255) - нет картинки
BAR_TOL = 0.25         # цвет полосы по каналу
UNIF_TOL = 0.08        # разброс внутри полосы или ступени (шум, муар)
STAIR_TOL = 0.15       # отклонение ступени серого от линейной
STAIR_MONO = 0.04      # допустимый "откат" соседних ступеней
GRAY_TOL = 0.15        # перекос каналов на сером
GEOM_TOL_X = 0.015     # смещение границ полос по горизонтали, доля ширины
GEOM_TOL_Y = 0.02      # то же по вертикали, доля высоты
STAB_TOL = 0.10        # нестабильность между кадрами
# --- захват ---
GRAB_SKIP, GRAB_USE, GRAB_FPS = 2, 5, 5  # первые кадры после открытия граббера бывают тёмными/недоэкспонированными
GRAB_WAIT_FIRST = 60   # то же для первого режима выхода, пока на граббере вообще нет сигнала: оператор мог ещё не подключить кабель адаптера
PROBE_WAIT = 15       # проба выхода, подключённого ещё до старта (граббер или монитор DUT?): сколько секунд ждать сигнал на граббере
NOSIG_HINT = 8         # через сколько секунд без сигнала напомнить оператору про кабель
GRAB_WAIT = 12         # сколько секунд повторять захват, пока картинка не станет правильной (граббер ловит синхронизацию)
NOGRAB_HOLD = 8        # --no-grab: сколько секунд держать картинку на экране
LOG = None


def emit(line=""):
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


class GrabError(Exception):
    pass


# --------------------------------------------------------------------------------------------------------- захват
def parse_ppm(data):
    """Поток P6 PPM от ffmpeg (image2pipe) -> список массивов (H, W, 3) uint8."""
    frames, pos = [], 0
    while pos + 2 <= len(data) and data[pos:pos + 2] == b"P6":
        m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s", data[pos:pos + 64])
        if not m:
            break
        w, h, maxval = (int(x) for x in m.groups())
        start = pos + m.end()
        if maxval != 255 or start + w * h * 3 > len(data):
            break
        frames.append(np.frombuffer(data, np.uint8, w * h * 3, start).reshape(h, w, 3))
        pos = start + w * h * 3
    return frames


def capture(dev, fmt=None, size=None, source=None, timeout=25):
    """Кадры с граббера. source - свои входные параметры ffmpeg (отладка); по умолчанию v4l2 на dev."""
    src = source or (["-f", "v4l2"] + (["-input_format", fmt] if fmt else []) + (["-video_size", size] if size else []) + ["-i", dev])
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", *src, "-vf", f"fps={GRAB_FPS}", "-frames:v", str(GRAB_SKIP + GRAB_USE),
           "-f", "image2pipe", "-vcodec", "ppm", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GrabError("ffmpeg не получил кадры от граббера за %d с" % timeout)
    frames = parse_ppm(r.stdout)
    if len(frames) < GRAB_SKIP + 3:
        err = " ".join(r.stderr.decode(errors="replace").split())[:200]
        raise GrabError(f"граббер отдал {len(frames)} кадров из {GRAB_SKIP + GRAB_USE}" + (f": {err}" if err else ""))
    return frames[GRAB_SKIP:]


class Stream:
    """Постоянно открытый граббер: ffmpeg непрерывно отдаёт кадры и не закрывает устройство между измерениями.
    Дешёвые граббера выставляют HPD и EDID только пока устройство открыто на Pi: закрытый граббер DUT не видит
    (подключение не определяется или дрожит). Кадры складываются в короткую очередь, измерение берёт свежие."""
    KEEP, SKIP = 12, 1  # длина очереди; сколько первых свежих кадров пропустить (граббер отдаёт кадр, снятый раньше запроса)

    def __init__(self, src):
        self.cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", *src, "-vf", f"fps={GRAB_FPS}", "-f", "image2pipe", "-vcodec", "ppm", "-"]
        self.frames, self.cond, self.proc, self.stopping = [], threading.Condition(), None, False
        self.errf = tempfile.TemporaryFile()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stopping:
            try:
                self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=self.errf)
                f = self.proc.stdout
                while not self.stopping:
                    if f.readline().strip() != b"P6":
                        break
                    dims = f.readline().split()
                    f.readline()  # maxval
                    w, h = int(dims[0]), int(dims[1])
                    data = f.read(w * h * 3)
                    if len(data) < w * h * 3:
                        break
                    a = np.frombuffer(data, np.uint8).reshape(h, w, 3)
                    with self.cond:
                        self.frames = (self.frames + [(time.time(), a)])[-self.KEEP:]
                        self.cond.notify_all()
            except (OSError, ValueError, IndexError):
                pass
            finally:
                if self.proc:
                    self.proc.kill()
                    self.proc.wait()
            if not self.stopping:
                time.sleep(1)  # граббер пропал или ffmpeg упал: открываем заново

    def error(self):
        try:
            self.errf.seek(0)
            return " ".join(self.errf.read().decode(errors="replace").split())[-200:]
        except OSError:
            return ""

    def grab(self, timeout=25):
        """GRAB_USE свежих кадров (снятых после вызова)."""
        t0 = time.time()
        with self.cond:
            while True:
                fresh = [a for t, a in self.frames if t > t0]
                if len(fresh) >= self.SKIP + GRAB_USE:
                    return fresh[self.SKIP:self.SKIP + GRAB_USE]
                left = t0 + timeout - time.time()
                if left <= 0:
                    err = self.error()
                    raise GrabError(f"граббер отдал {len(fresh)} свежих кадров за {timeout} с" + (f": {err}" if err else ""))
                self.cond.wait(min(left, 1))

    def close(self):
        self.stopping = True
        if self.proc:
            self.proc.kill()
        self.thread.join(3)


STREAM_SRC = None  # входные параметры ffmpeg постоянного захвата; None - постоянного захвата нет
STREAM = None  # постоянный захват (Stream); None - снимать кадры одиночным запуском ffmpeg


def stream_set(on):
    """Команда DUT GRABBER ON/OFF: на секунды закрыть граббер, чтобы увидеть, какие выходы DUT держит его HPD."""
    global STREAM
    if STREAM_SRC is None:
        return
    if on and STREAM is None:
        STREAM = Stream(STREAM_SRC)
    elif not on and STREAM is not None:
        STREAM.close()
        STREAM = None


def grab_frames(args):
    if STREAM:
        return STREAM.grab()
    return capture(args.grabber, args.grab_format, args.grab_size, args.grab_source)


def input_timings(dev):
    """(ширина, высота) на входе граббера по v4l2-ctl --query-dv-timings; None, если граббер не сообщает."""
    if not shutil.which("v4l2-ctl"):
        return None
    try:
        out = subprocess.run(["v4l2-ctl", "-d", dev, "--query-dv-timings"], capture_output=True, text=True, timeout=5).stdout
    except (subprocess.TimeoutExpired, OSError):
        return None
    w, h = re.search(r"Active width:\s*(\d+)", out), re.search(r"Active height:\s*(\d+)", out)
    return (int(w.group(1)), int(h.group(1))) if w and h else None


# -------------------------------------------------------------------------------------------------------- анализ
def regions(f):
    """Средние и разброс цветов в центрах 8 полос и 16 ступеней серого; f - (H, W, 3) float."""
    h, w, _ = f.shape
    r0, r1 = int(0.12 * h), int(0.48 * h)
    cells = [f[r0:r1, int((i + 0.25) * w / len(BARS)):int((i + 0.75) * w / len(BARS))].reshape(-1, 3) for i in range(len(BARS))]
    s0, s1 = int(0.64 * h), int(0.76 * h)
    steps = [f[s0:s1, int((k + 0.25) * w / STEPS):int((k + 0.75) * w / STEPS)].reshape(-1, 3) for k in range(STEPS)]
    return (np.array([c.mean(0) for c in cells]), np.array([c.std(0) for c in cells]),
            np.array([c.mean(0) for c in steps]), np.array([c.std(0) for c in steps]))


def edge(profile, expected, window):
    """Положение наибольшего перепада в profile вокруг expected (+-window). profile (N,) или (N, 3)."""
    d = np.abs(profile[4:] - profile[:-4])
    d = d.sum(1) if d.ndim > 1 else d
    lo, hi = max(int(expected - window), 2), min(int(expected + window), len(profile) - 3)
    return lo + int(np.argmax(d[lo - 2:hi - 2]))


def analyze(frames):
    """Возвращает (True/False, пояснение)."""
    if len({f.shape for f in frames}) > 1:
        return False, "размер кадра менялся при захвате (сигнал нестабилен)"
    h, w, _ = frames[0].shape
    size = f"захват {w}x{h}"
    if h < 120 or w < 160:
        return False, f"кадр слишком мал ({w}x{h})"
    fl = [f.astype(np.float32) for f in frames]
    reg = [regions(f) for f in fl]
    mid = len(fl) // 2
    bars, stds, stairs, sstds = reg[mid]
    white, black = bars[0], bars[7]
    span = white - black
    if span.mean() < NOSIGNAL_SPAN:
        return False, f"нет картинки: белая и чёрная полосы почти не отличаются (размах {span.mean():.0f} из 255), " \
                      f"граббер показывает «нет сигнала» или тестовая картинка не выведена ({size})"
    dead = [CH[c] for c in range(3) if span[c] < 0.5 * span.max()]
    if dead:
        return False, f"канал {', '.join(dead)} не передаётся: белая и чёрная полосы не различаются в этом канале ({size})"
    notes = []
    norm = (bars - black) / span
    err = np.abs(norm - BARS / 255)
    for c in range(3):
        bad = [BAR_NAMES[i] for i in range(len(BARS)) if err[i, c] > BAR_TOL]
        if bad:
            notes.append(f"канал {CH[c]} неверен в полосах: {', '.join(bad)}")
    unif = float(max((stds / span).max(), (sstds / span).max()))  # ступени серого - не у края диапазона: шум там не срезается
    if unif > UNIF_TOL:
        notes.append(f"шум или муар на полосах/ступенях (разброс {unif:.0%} размаха)")
    # ступени серого
    sn = (stairs - black) / span
    g = sn.mean(1)
    lin = np.arange(STEPS) / (STEPS - 1)
    if np.abs(g - lin).max() > STAIR_TOL:
        notes.append(f"ступени серого отклоняются от линейных до {np.abs(g - lin).max():.0%}")
    if (np.diff(g) < -STAIR_MONO).any():
        notes.append("ступени серого не монотонны (ошибка старших разрядов)")
    if (sn.max(1) - sn.min(1)).max() > GRAY_TOL:
        notes.append(f"на сером цветной оттенок (перекос каналов {(sn.max(1) - sn.min(1)).max():.0%})")
    # геометрия: горизонтальные границы полос и вертикальные границы зон
    f = fl[mid]
    prof = (f[int(0.12 * h):int(0.48 * h)].mean(0) - black) / span
    bad = [i for i in range(1, len(BARS))
           if abs(edge(prof, i * w / len(BARS), 0.4 * w / len(BARS)) - i * w / len(BARS)) / w > GEOM_TOL_X]
    if bad:
        notes.append("границы цветных полос смещены или масштаб неверный (границы №" + ", ".join(map(str, bad)) +
                     "): картинка обрезана, сдвинута или растянута")
    for name, a, b in (("слева", 0.02, 0.10), ("справа", 0.90, 0.98)):
        col = ((f[:, int(a * w):int(b * w)].mean(1) - black) / span).mean(1)
        for ye in (BAR_END * h, STAIR_END * h):
            if abs(edge(col, ye, 0.08 * h) - ye) / h > GEOM_TOL_Y:
                notes.append(f"горизонтальные границы зон {name} смещены (картинка обрезана или сдвинута по вертикали)")
                break
    # стабильность: полосы во всех кадрах
    allbars = np.stack([r[0] for r in reg])
    dev = float((np.abs(allbars - allbars.mean(0)) / span).max())
    if dev > STAB_TOL:
        notes.append(f"картинка нестабильна между кадрами (мерцание или потеря синхронизации, до {dev:.0%} размаха)")
    if notes:
        return False, "; ".join(notes) + f" ({size})"
    return True, f"цвета полос, ступени серого и геометрия в норме ({size})"


def show(args, w, h, rate, first=False, probe=False):
    """Команда SHOWN: снимает кадры и анализирует; повторяет, пока граббер ловит синхронизацию. (вердикт, текст).
    probe - проба: DUT спрашивает, видит ли граббер сигнал на выходе, подключённом ещё до старта; без сигнала за PROBE_WAIT ответ NOSIGNAL.
    first - первый режим выхода: если сигнала нет совсем, ждёт дольше (GRAB_WAIT_FIRST): с активным адаптером (VGA, DP) DUT видит
    выход, как только подключён сам адаптер, а кабель адаптер-граббер оператор может подключить позже."""
    t0 = time.time()
    sig_at, told, last = None, False, None  # sig_at - когда на граббере появилась картинка (пусть и неверная)
    while True:
        try:
            ok, text = analyze(grab_frames(args))
        except GrabError as e:
            ok, text = None, str(e)
        if ok:
            break
        last = (ok, text)
        now = time.time()
        nosig = ok is None or text.startswith("нет картинки")
        if not nosig and sig_at is None:
            sig_at = now
        if first and nosig and not told and now - t0 >= NOSIG_HINT:
            told = True
            emit(f"  Граббер не видит сигнала: подключите кабель от адаптера/переходника к граббер (жду до {GRAB_WAIT_FIRST} с).")
        if now >= (sig_at + GRAB_WAIT if sig_at else t0 + (PROBE_WAIT if probe else GRAB_WAIT_FIRST if first else GRAB_WAIT)):
            ok, text = last
            break
        time.sleep(1)
    if probe and (ok is None or text.startswith("нет картинки")):
        return "NOSIGNAL", text
    if ok is None:
        return "ERR", text
    timings = input_timings(args.grabber)
    if timings and not all(timings):
        timings = None  # граббер ответил, но размер входа не сообщает (0x0): сверять нечего
    if ok and timings and timings != (w, h):
        return "FAIL", f"граббер видит на входе {timings[0]}x{timings[1]}, а DUT вывел {w}x{h}"
    return ("OK" if ok else "FAIL"), text + (f"; вход граббера {timings[0]}x{timings[1]}" if timings else "")


def handle(args, line, reply):
    cmd, *a = line.split()
    if cmd == "HELLO" and args.no_grab:
        reply("OK БЕЗ ГРАББЕРА (--no-grab): картинка выводится, но не анализируется - оценивайте её на мониторе глазами")
    elif cmd == "SHOWN" and args.no_grab:
        time.sleep(NOGRAB_HOLD)  # картинка остаётся на экране, чтобы её можно было рассмотреть
        reply("RES SKIP картинка выведена, но не анализировалась (режим без граббера): оцените её на мониторе")
    elif cmd == "HELLO":
        frames = grab_frames(args)
        reply(f"OK {args.grabber}, кадр {frames[0].shape[1]}x{frames[0].shape[0]}")
    elif cmd == "GRABBER" and a[:1] in (["ON"], ["OFF"]):
        stream_set(a[0] == "ON")
        reply("OK")
    elif cmd == "SHOWN":  # DUT вывел картинку режима w h rate
        w, h, rate = (int(x) for x in a[:3])
        verdict, text = show(args, w, h, rate, "FIRST" in a[3:], "PROBE" in a[3:])
        reply(f"RES {verdict} {text}")
    else:
        reply("ERR неизвестная команда " + cmd)


def serve(conn, args):
    f = conn.makefile("rw", encoding="utf-8", newline="\n")

    def reply(text):
        f.write(text + "\n")
        f.flush()
    try:
        for line in f:
            if line.strip():
                try:
                    handle(args, line.strip(), reply)
                except (OSError, ValueError, IndexError, GrabError) as e:
                    reply(f"ERR {e}")
    except OSError:
        pass  # DUT отключился


def main(args):
    global LOG
    logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_master_logs")
    os.makedirs(logdir, exist_ok=True)
    LOG = open(os.path.join(logdir, f"video_{datetime.now():%Y%m%d_%H%M%S}.log"), "w", encoding="utf-8")
    emit(f"Мастер: граббер {args.grabber}. Лог: {LOG.name}")
    if args.no_grab:
        emit("РЕЖИМ БЕЗ ГРАББЕРА: DUT выведет картинку на подключённый монитор, анализа нет, результат будет «НЕ ПРОВЕРЕНО».")
    elif not args.grab_source and not os.path.exists(args.grabber):
        emit(f"Граббера {args.grabber} нет: подключите граббер к USB Pi (список: v4l2-ctl --list-devices) или задайте --grabber "
             "(для проверки вывода картинки на обычный монитор без граббера: --no-grab).")
        return 2
    elif not shutil.which("ffmpeg"):
        emit("Не найден ffmpeg: sudo apt install ffmpeg")
        return 2
    global STREAM, STREAM_SRC
    if not args.no_grab and not args.grab_oneshot:
        src = args.grab_source or (["-f", "v4l2"] + (["-input_format", args.grab_format] if args.grab_format else []) +
                                   (["-video_size", args.grab_size] if args.grab_size else []) + ["-i", args.grabber])
        STREAM_SRC = src
        STREAM = Stream(src)  # граббер открыт всё время: HPD и EDID у дешёвых граббера есть, только пока он открыт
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
    dut_args = ([str(args.total)] if args.total else []) + ["--master", f"{myip}:{srv.getsockname()[1]}"] + \
               (["--internal"] if args.internal else []) + (["--session", args.session] if args.session != "vt" else [])
    script = args.dut_script
    ssh_opts = dut_discovery.SSH_BASE + ["-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/tsv-%C", "-o", "ControlPersist=10m"]
    pw = args.dut_password
    pre, env = dut_discovery.auth(pw)
    if not dut_discovery.check_sshpass(pw, emit):
        return 2
    user = args.dut.split("@")[0] if "@" in args.dut else ""
    use_sudo = (bool(pw) or args.sudo) and user != "root"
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
    # отдельная сессия: Ctrl+C попадает только в мастер, а DUT успевает напечатать итоговый протокол и вернуть оболочку
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            bufsize=1, start_new_session=True, env=env)
    if not local and use_sudo and pw:
        proc.stdin.write(pw + "\n")
        proc.stdin.flush()

    def pump_out():
        for line in proc.stdout:
            emit(line.rstrip("\n"))
    out = threading.Thread(target=pump_out, daemon=True)
    out.start()
    conn = None
    try:
        srv.settimeout(1)
        t0 = time.time()
        while conn is None:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                if proc.poll() is not None or time.time() - t0 > 60:
                    emit("DUT не подключился к мастеру (если выше ошибка ssh - проверьте пароль или вход по ключу: ssh-copy-id " + args.dut + ").")
                    return 1
        serve(conn, args)
    except KeyboardInterrupt:
        emit("\nМастер: остановлено оператором, ждём протокол DUT...")
    finally:
        if conn:
            conn.close()
        try:
            proc.wait(timeout=90)  # DUT ещё возвращает графическую оболочку
        except subprocess.TimeoutExpired:
            proc.kill()
        out.join(5)
        if STREAM:
            STREAM.close()
            STREAM = None
        if not local:
            subprocess.run(["ssh", *ssh_opts, "-O", "exit", args.dut], capture_output=True, env=env)
    return proc.returncode


def cli(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Мастер стенда проверки видеовыходов (Pi + граббер)")
    ap.add_argument("total", nargs="?", type=int, help="число физических видеовыходов (без него - до Ctrl+C)")
    ap.add_argument("--dut", default="auto", help="user@host DUT по ssh; по умолчанию auto - поиск по арендам dnsmasq; local - отладка")
    ap.add_argument("--dut-password", default=os.environ.get("DUT_PASSWORD") or None,
                    help="пароль пользователя DUT (ssh и sudo); по умолчанию переменная DUT_PASSWORD; без него - вход по ключу")
    ap.add_argument("--sudo", action="store_true", help="без пароля: запускать скрипт DUT через sudo -n")
    ap.add_argument("--dut-user", default=None, help="пользователь ssh на DUT при auto (по умолчанию - текущий)")
    ap.add_argument("--leases", default=dut_discovery.LEASES, help="файл аренд dnsmasq")
    ap.add_argument("--wait", type=int, default=60, help="сколько секунд ждать DUT при auto")
    ap.add_argument("--grabber", default="/dev/video0", help="устройство граббера на Pi")
    ap.add_argument("--grab-format", default=None, help="входной формат ffmpeg (mjpeg, yuyv422): по умолчанию выбирает ffmpeg")
    ap.add_argument("--grab-size", default=None, help="размер кадра граббера, например 1920x1080 (по умолчанию - как у граббера)")
    ap.add_argument("--grab-source", nargs="+", default=None, help=argparse.SUPPRESS)  # отладка: свои входные параметры ffmpeg
    ap.add_argument("--grab-oneshot", action="store_true", help=argparse.SUPPRESS)  # снимать кадры отдельным запуском ffmpeg, без постоянного захвата
    ap.add_argument("--internal", action="store_true", help="проверять и внутренние панели (eDP, LVDS, DSI)")
    ap.add_argument("--session", choices=("vt", "stop"), default="vt",
                    help="как освободить DRM у графической оболочки DUT: vt - переключить консоль (сессия остаётся живой, по умолчанию); "
                         "stop - остановить display-manager (сессия ЗАВЕРШАЕТСЯ)")
    ap.add_argument("--no-grab", action="store_true",
                    help="без граббера (отладка DUT-части): картинка выводится на подключённый монитор и не анализируется; итог - НЕ ПРОВЕРЕНО")
    ap.add_argument("--debug", nargs="?", const=5678, type=int, default=None, metavar="ПОРТ",
                    help="отладка: DUT-скрипт идёт под pydevd и подключается к Python Debug Server IDE на DUT (порт по умолчанию 5678)")
    ap.add_argument("--dut-script", default=os.path.join(here, "video_dut.py"))
    try:
        sys.exit(main(ap.parse_args(argv)))
    except KeyboardInterrupt:
        print("\nПрервано оператором.")
        sys.exit(130)


if __name__ == "__main__":
    cli()
