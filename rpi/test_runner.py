#!/usr/bin/env python3
"""Раннер стенда проверки портов (Raspberry Pi 4): USB, LAN и COM на одном DUT одним запуском.
Нужны: dnsmasq на Pi (аренды в /var/lib/misc/dnsmasq.leases), для LAN iperf на Pi, для COM pyserial и UPort1150.
Настройка на DUT не нужна (кроме python3, а для LAN ещё iperf и для USB udisks2): вход по паролю через sshpass
на Pi (sudo apt install sshpass), скрипты на DUT запускаются от root через sudo с тем же паролем (polkit, sudoers,
ключи и host key на DUT не нужны). Пароль: --dut-password или переменная DUT_PASSWORD (так он не попадает в историю).
Без пароля - вход по ключу; тогда sudo на DUT берётся только по флагу --sudo (нужен sudo без пароля).

Запуск (тесты идут в порядке usb, lan, com):
  python3 test_runner.py --usb 4 --lan 2 --com "232;1;422;7"
  --usb [N], --lan [N]  - проверка USB / LAN; N - число портов (без N - порты по очереди, в конце Ctrl+C)
  --com ГРУППЫ          - проверка COM, группы "режим;число;режим;число"; режим обязателен (232, 422, 485fd, 485hd),
                          число можно опустить у последней группы ("232;1;422")
  --video-lite [N]      - видео без граббера и без картинки: HPD и EDID по sysfs (video_sysfs_check.py, на DUT автономно)
  --video [N]           - видео с граббером на Pi: DUT выводит тестовую картинку по DRM/KMS, Pi снимает её и анализирует
                          (video_master.py + video_dut.py; нужны ffmpeg и numpy на Pi; --grabber /dev/video0)
  --video-internal      - для обоих видео-тестов: проверять и внутренние панели (eDP, LVDS, DSI)
  Число не задано - группа идёт до Ctrl+C; задано - до этого числа или до Ctrl+C. Ctrl+C завершает текущий
  тест (DUT печатает протокол), раннер переходит к следующему; второй Ctrl+C во время ожидания протокола - выход.
Результаты: каждый DUT-скрипт дописывает итог порта в /tmp/tsr_results_<тест>.jsonl на DUT, раннер забирает файл после теста и
собирает всё в один JSON runner_results/<device_id>_<дата>.json (device_id - имя хоста DUT или --device-id).
Как работает: адрес DUT берётся из аренды dnsmasq (аренда не истекла И ssh отвечает; MAC пишется в протокол),
скрипт копируется на DUT и запускается там отвязанным от ssh (setsid), вывод идёт в файл на DUT, а раннер
читает его по ssh с запомненной позиции. Если связь пропала (при LAN-тесте кабель переставляют, адрес DUT
меняется), раннер ищет DUT заново по имени хоста и продолжает чтение с того же места: тест не прерывается.
Ctrl+C - остановить текущий тест (DUT выдаст итоговый протокол по проверенному); второй Ctrl+C - выход сразу."""
import argparse, json, os, re, shlex, shutil, subprocess, sys, time
from datetime import datetime
import dut_discovery

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = None
SSH = dut_discovery.SSH_BASE + ["-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/tsr-%C", "-o", "ControlPersist=10m"]
LEASES_PATH = dut_discovery.LEASES
LOST_GIVE_UP = 600  # сколько секунд ждать возвращения DUT


def emit(line=""):
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def ssh(rem, cmd, timeout=10, input=None):
    """ssh-вызов на DUT. input - текст для stdin (так передаётся пароль для sudo: он не виден в списке процессов)."""
    pre, env = dut_discovery.auth(rem.password)
    opts = SSH + ([] if rem.password else ["-o", "BatchMode=yes"])
    return subprocess.run([*pre, "ssh", *opts, rem.target, cmd], capture_output=True, timeout=timeout, input=input, env=env)


class Remote:
    """Адрес DUT, который может меняться (LAN-тест: кабель переставляют между портами платы)."""
    def __init__(self, target, dut, password=None, sudo=False):
        self.target, self.host = target, (dut.host if dut else None)
        self.user = target.split("@")[0]
        self.password = password
        self.sudo = (bool(password) or sudo) and self.user != "root"  # запуск от root: пароль или sudo без пароля
        self.macs = [dut.mac] if dut else []  # все MAC, на которых DUT отвечал (у каждого LAN-порта свой)

    def rediscover(self, path):
        d = dut_discovery.find_dut(path, wait=0, prefer_host=self.host, say=lambda m: None)
        if d and f"{self.user}@{d.ip}" != self.target:
            self.target = f"{self.user}@{d.ip}"
            if d.mac not in self.macs:
                self.macs.append(d.mac)
            emit(f"  DUT теперь на {d.ip} (MAC {d.mac}).")
        return bool(d)


DEBUG_PORT = None  # --debug: порт Python Debug Server в IDE на DUT; None - отладка выключена


def priv(rem, cmd):
    """Команда от root. Пароль sudo берётся из переменной PW, которую удалённая оболочка читает из stdin."""
    if not rem.sudo:
        return cmd
    return f"printf '%s\\n' \"$PW\" | sudo -S -p '' {cmd}" if rem.password else f"sudo -n {cmd}"


def run_detached(rem, script, args, name, leases, scripts_dir):
    """Запуск скрипта на DUT отвязанным от ssh и чтение его вывода. Возвращает код возврата скрипта."""
    base = f"/tmp/tsr_{name}"
    out, rc, pid, py = base + ".out", base + ".rc", base + ".pid", base + ".py"
    pre, env = dut_discovery.auth(rem.password)
    r = subprocess.run([*pre, "scp", "-q", *SSH, os.path.join(scripts_dir, script), f"{rem.target}:{py}"], capture_output=True, env=env)
    if r.returncode:
        emit(f"Не удалось скопировать {script} на DUT: {r.stderr.decode(errors='replace').strip() or 'код ' + str(r.returncode)}")
        return 2
    # --debug: скрипт идёт под pydevd и подключается к Python Debug Server IDE на DUT (нужен пакет pydevd-pycharm на DUT)
    py_cmd = f"python3 -u -m pydevd --client 127.0.0.1 --port {DEBUG_PORT} --file {py}" if DEBUG_PORT else f"python3 -u {py}"
    run = priv(rem, f"{py_cmd} {' '.join(shlex.quote(a) for a in args)}")
    inner = f"echo $$ > {pid}; {run} > {out} 2>&1; echo $? > {rc}"
    start = (f"IFS= read -r PW; export PW; rm -f {out} {rc} {pid}; touch {out}; "
             f"setsid sh -c {shlex.quote(inner)} </dev/null >/dev/null 2>&1 &")
    r = ssh(rem, start, input=((rem.password or "") + "\n").encode(), timeout=30)
    if r.returncode:
        emit(f"Не удалось запустить {script} на DUT: {r.stderr.decode(errors='replace').strip()}")
        return 2
    off, lost_since, stopping, stop_sent = 0, None, False, False

    def send_stop():
        """Остановить тест на DUT (SIGTERM: скрипт выдаст итоговый протокол). True - команда доставлена."""
        try:
            cmd = "IFS= read -r PW; " + priv(rem, f"pkill -TERM -P $(cat {pid})")
            return ssh(rem, cmd, input=((rem.password or "") + "\n").encode()).returncode in (0, 1)
        except subprocess.TimeoutExpired:
            return False

    while True:
        try:
            try:
                r = ssh(rem, f"if [ -f {rc} ]; then echo RC=$(cat {rc}) >&2; fi; tail -c +{off + 1} {out}")
                ok = r.returncode != 255
            except subprocess.TimeoutExpired:
                ok = False
            if ok:
                if lost_since:
                    emit("  Связь с DUT восстановлена.")
                    lost_since = None
                if r.stdout:
                    off += len(r.stdout)
                    for line in r.stdout.decode(errors="replace").splitlines():
                        emit(line)
                m = re.search(rb"^RC=(\d+)$", r.stderr, re.M)
                if m:
                    emit("  Протокол получен: кабель можно отключать и переставлять.")
                    return int(m.group(1))
                if stopping and not stop_sent:
                    stop_sent = send_stop()
            else:
                if not lost_since:
                    lost_since = time.time()
                    emit("  Связь с DUT потеряна. Если кабель переставляют - подождите, тест на DUT продолжается. Если тест уже "
                         "закончен и кабель снят - подключите его к любому LAN-порту DUT: раннер дождётся и заберёт протокол "
                         f"(ждёт до {LOST_GIVE_UP // 60} мин).")
                rem.rediscover(leases)
                if time.time() - lost_since > LOST_GIVE_UP:
                    emit(f"DUT не вернулся за {LOST_GIVE_UP} с. Протокол остался на DUT в {out} (и в логе скрипта на DUT).")
                    return 3
            time.sleep(1)
        except KeyboardInterrupt:
            if stopping:
                emit("\nРаннер: выход без ожидания протокола. Вывод теста остаётся на DUT в " + out)
                return 130
            stopping = True
            emit("\nРаннер: остановка теста, жду итоговый протокол DUT (ещё раз Ctrl+C - выйти сразу)...")
            try:
                stop_sent = send_stop()
            except KeyboardInterrupt:
                emit("\nРаннер: выход без ожидания протокола. Вывод теста остаётся на DUT в " + out)
                return 130
            if not stop_sent:
                emit("  Связи с DUT нет: команда остановки уйдёт, как только связь вернётся "
                     "(подключите кабель к любому LAN-порту DUT).")


def json_path(t):
    return f"/tmp/tsr_results_{t}.jsonl"  # сюда DUT-скрипты дописывают результат каждого порта (по строке JSON)


def clear_json(rem, t):
    """Перед тестом удаляем файл результатов прошлого запуска (он может принадлежать root: удаляем с теми же правами)."""
    try:
        ssh(rem, "IFS= read -r PW; " + priv(rem, f"rm -f {json_path(t)}"), input=((rem.password or "") + "\n").encode(), timeout=20)
    except subprocess.TimeoutExpired:
        pass


def fetch_json(rem, t):
    """Забирает с DUT результаты теста: список записей. Повторная проверка порта заменяет прежнюю запись о нём."""
    for _ in range(3):
        try:
            r = ssh(rem, f"cat {json_path(t)}", timeout=20)
        except subprocess.TimeoutExpired:
            r = None
        if r is not None and r.returncode == 0:
            break
        rem.rediscover(LEASES_PATH)
        time.sleep(2)
    else:
        emit(f"  Результаты {t} в JSON не получены: нет связи с DUT (файл остался на DUT: {json_path(t)}).")
        return None
    out = {}
    for line in r.stdout.decode(errors="replace").splitlines():
        try:
            rec = json.loads(line)
            out[rec["port"]] = rec  # dict сохраняет порядок первой проверки порта
        except (ValueError, KeyError, TypeError):
            continue
    return list(out.values())


def save_json(path, device_id, data):
    """Протокол целиком: пишется заново после каждого теста (через временный файл, чтобы не получить обрезанный JSON)."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"device_id": device_id, "tests": data}, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def iperf_server():
    """iperf -s на Pi для LAN-теста. Возвращает процесс, если запустили сами."""
    if not shutil.which("iperf"):
        emit("На Pi не найден iperf: sudo apt install iperf")
        return False
    if subprocess.run(["pgrep", "-x", "iperf"], capture_output=True).returncode == 0:
        emit("iperf -s на Pi уже запущен.")
        return None
    emit("Запускаю iperf -s на Pi.")
    return subprocess.Popen(["iperf", "-s"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def main(a):
    global LOG, DEBUG_PORT
    DEBUG_PORT = a.debug
    os.makedirs(os.path.join(HERE, "runner_logs"), exist_ok=True)
    LOG = open(os.path.join(HERE, "runner_logs", f"runner_{datetime.now():%Y%m%d_%H%M%S}.log"), "w", encoding="utf-8")
    tests = [t for t in ("usb", "lan", "com", "video_lite", "video") if getattr(a, t) is not None]
    if not tests:
        emit("Не выбрано ни одного теста: --usb, --lan, --com, --video-lite, --video (см. --help).")
        return 2
    emit(f"Раннер: тесты {', '.join(tests)}. Лог: {LOG.name}")
    if DEBUG_PORT:
        emit(f"Отладка: DUT-скрипты подключаются к Python Debug Server на DUT (127.0.0.1:{DEBUG_PORT}); IDE должна ждать.")
    need = {"usb": ["usb_port_check.py"], "lan": ["eth_port_check.py"], "com": ["test_serial_master.py", "test_serial_dut.py"],
            "video_lite": ["video_sysfs_check.py"], "video": ["video_master.py", "video_dut.py"]}
    missing = [f for t in tests for f in need[t] if not os.path.exists(os.path.join(a.scripts_dir, f))]
    if missing:
        emit(f"Нет файлов в {a.scripts_dir}: {', '.join(missing)}. Положите их рядом с раннером (или укажите --scripts-dir).")
        return 2
    if a.com == "":
        emit('Для COM нужно указать хотя бы режимы портов: --com 422 (все порты RS-422, до Ctrl+C) или --com "232;1;422" '
             '(1 порт RS-232, затем RS-422 до Ctrl+C). Режимы: 232, 422, 485fd, 485hd. Число портов можно опустить, режим - нет: '
             "UPort1150 должен знать, в какой режим переключиться.")
        return 2
    target, dut = dut_discovery.resolve(a.dut, a.dut_user, a.leases, a.wait, emit)
    if not target:
        return 2
    emit(f"DUT: {target}" + (f", MAC {dut.mac}" if dut else ""))
    if not dut_discovery.check_sshpass(a.dut_password, emit):
        return 2
    rem, results, server, data = Remote(target, dut, a.dut_password, a.sudo), {}, None, {}
    emit("Скрипты на DUT запускаются " + ("от root через sudo." if rem.sudo else "от пользователя " + rem.user + "."))
    try:
        if ssh(rem, "true").returncode:
            emit("Не удаётся войти на DUT по ssh" + ("." if a.dut_password else
                 ": укажите пароль (--dut-password или переменная DUT_PASSWORD) либо настройте вход по ключу."))
            return 2
    except subprocess.TimeoutExpired:
        emit("DUT не ответил по ssh.")
        return 2
    global LEASES_PATH
    LEASES_PATH = a.leases
    device_id = a.device_id or ssh(rem, "hostname").stdout.decode(errors="replace").strip() or rem.target
    os.makedirs(os.path.join(HERE, "runner_results"), exist_ok=True)
    safe_id = re.sub(r"[^\w.-]", "_", device_id)
    json_file = os.path.join(HERE, "runner_results", f"{safe_id}_{datetime.now():%Y%m%d_%H%M%S}.json")
    emit(f"Идентификатор устройства: {device_id}. Результаты в JSON: {json_file}")
    try:
        for t in tests:
            emit(f"\n{'=' * 50}\nТЕСТ {t.upper()}\n{'=' * 50}")
            clear_json(rem, t)
            if t == "usb":
                rc = run_detached(rem, "usb_port_check.py", [a.usb] if a.usb else [], "usb", a.leases, a.scripts_dir)
            elif t == "lan":
                server = iperf_server()
                if server is False:
                    results[t] = 2
                    continue
                rc = run_detached(rem, "eth_port_check.py", [a.lan] if a.lan else [], "lan", a.leases, a.scripts_dir)
            elif t == "video_lite":  # минимальная проверка видеовыходов по sysfs (без картинки), см. video_sysfs_check.py
                rc = run_detached(rem, "video_sysfs_check.py", ([a.video_lite] if a.video_lite else []) +
                                  (["--internal"] if a.video_internal else []), "video", a.leases, a.scripts_dir)
            elif t == "video":  # проверка видеовыходов с граббером, см. video_master.py (запускается как мастер COM)
                cmd = [sys.executable, "-u", os.path.join(a.scripts_dir, "video_master.py")] + ([a.video] if a.video else []) + \
                      ["--dut", rem.target, "--grabber", a.grabber] + (["--sudo"] if rem.sudo else []) + \
                      (["--debug", str(DEBUG_PORT)] if DEBUG_PORT else []) + \
                      (["--internal"] if a.video_internal else []) + (["--no-grab"] if a.video_no_grab else []) + \
                      (["--session", a.video_session] if a.video_session != "vt" else [])
                emit("Мастер видео запускается отдельно (его лог - в video_master_logs/).")
                proc = subprocess.Popen(cmd, env={**os.environ, "DUT_PASSWORD": a.dut_password or ""})
                try:
                    rc = proc.wait()
                except KeyboardInterrupt:  # DUT ещё возвращает графическую оболочку
                    try:
                        rc = proc.wait(timeout=120)
                    except (KeyboardInterrupt, subprocess.TimeoutExpired):
                        proc.kill()
                        rc = 130
            else:
                cmd = [sys.executable, "-u", os.path.join(a.scripts_dir, "test_serial_master.py"), a.com, "--dut", rem.target]
                cmd += (["--sudo"] if rem.sudo else [])
                cmd += (["--debug", str(DEBUG_PORT)] if DEBUG_PORT else [])
                cmd += ["--uport", a.uport] + (["--dut-ports", a.dut_ports] if a.dut_ports else []) + (["--soft-mode"] if a.soft_mode else [])
                emit("Мастер COM запускается отдельно (его лог - в com_master_logs/).")
                proc = subprocess.Popen(cmd, env={**os.environ, "DUT_PASSWORD": a.dut_password or ""})  # Ctrl+C получит и мастер: он сам выведет итоговый протокол
                try:
                    rc = proc.wait()
                except KeyboardInterrupt:
                    try:
                        rc = proc.wait(timeout=60)
                    except (KeyboardInterrupt, subprocess.TimeoutExpired):
                        proc.kill()
                        rc = 130
            results[t] = rc
            recs = fetch_json(rem, t)
            if recs is not None:
                data[t] = recs
                save_json(json_file, device_id, data)
            if rc == 130:
                break
    finally:
        if server:
            server.terminate()
        subprocess.run(["ssh", *SSH, "-O", "exit", rem.target], capture_output=True, env=dut_discovery.auth(a.dut_password)[1])
    if data:
        emit(f"\nРезультаты в JSON: {json_file}")
    emit(f"\n{'=' * 50}\nИТОГ РАННЕРА (DUT {rem.target}" + (", MAC " + ", ".join(rem.macs) if rem.macs else "") + ")\n" + "=" * 50)
    for t in tests:
        emit(f"{t.upper()}: " + ("не запускался" if t not in results else "ВСЕ ПОРТЫ OK" if results[t] == 0 else f"ЕСТЬ ЗАМЕЧАНИЯ (код {results[t]})"))
    return 0 if all(results.get(t) == 0 for t in tests) else 1


def cli(argv=None):
    ap = argparse.ArgumentParser(description="Раннер стенда проверки портов (USB, LAN, COM)")
    ap.add_argument("--usb", nargs="?", const="", default=None, metavar="N", help="проверить USB-порты (N - число портов)")
    ap.add_argument("--lan", nargs="?", const="", default=None, metavar="N", help="проверить LAN-порты (N - число портов)")
    ap.add_argument("--com", nargs="?", const="", default=None, metavar="ГРУППЫ",
                    help='проверить COM-порты: режимы и (необязательно) число портов, например "232;1;422;7" или "422"')
    ap.add_argument("--video-lite", nargs="?", const="", default=None, metavar="N", dest="video_lite",
                    help="минимальная проверка видеовыходов без картинки: HPD и EDID по sysfs (N - число разъёмов)")
    ap.add_argument("--video", nargs="?", const="", default=None, metavar="N",
                    help="проверка видеовыходов с граббером на Pi: режимы и анализ картинки (N - число физических выходов)")
    ap.add_argument("--video-internal", action="store_true", help="видео: проверять и внутренние панели (eDP, LVDS, DSI)")
    ap.add_argument("--grabber", default="/dev/video0", help="видео: устройство граббера на Pi")
    ap.add_argument("--video-session", choices=("vt", "stop"), default="vt",
                    help="видео: как освободить DRM у оболочки DUT: vt - переключить консоль (сессия жива, по умолчанию); "
                         "stop - остановить display-manager (сессия ЗАВЕРШАЕТСЯ)")
    ap.add_argument("--video-no-grab", action="store_true",
                    help="видео без граббера (отладка): картинка выводится на монитор, не анализируется, итог - НЕ ПРОВЕРЕНО")
    ap.add_argument("--debug", nargs="?", const=5678, type=int, default=None, metavar="ПОРТ",
                    help="отладка: DUT-скрипты идут под pydevd и подключаются к Python Debug Server "
                         "IDE на DUT (порт по умолчанию 5678)")
    ap.add_argument("--dut", default="auto", help="user@host; по умолчанию auto - поиск по арендам dnsmasq")
    ap.add_argument("--dut-user", default=None, help="пользователь ssh на DUT (по умолчанию текущий)")
    ap.add_argument("--dut-password", default=os.environ.get("DUT_PASSWORD"),
                    help="пароль пользователя DUT (ssh и sudo); по умолчанию переменная DUT_PASSWORD")
    ap.add_argument("--sudo", action="store_true", help="без пароля: запускать скрипты на DUT через sudo -n")
    ap.add_argument("--leases", default=dut_discovery.LEASES)
    ap.add_argument("--wait", type=int, default=60, help="сколько секунд ждать DUT")
    ap.add_argument("--uport", default="/dev/ttyUSB0", help="COM: порт UPort1150 на Pi")
    ap.add_argument("--dut-ports", default="", help="COM: маски портов на DUT")
    ap.add_argument("--soft-mode", action="store_true", help="COM: программное переключение режима портов DUT (стенд)")
    ap.add_argument("--device-id", default=None, help="идентификатор устройства в JSON (по умолчанию имя хоста DUT)")
    ap.add_argument("--scripts-dir", default=HERE, help="папка со скриптами для DUT")
    try:
        sys.exit(main(ap.parse_args(argv)))
    except KeyboardInterrupt:
        print("\nПрервано оператором.")
        sys.exit(130)


if __name__ == "__main__":
    cli()
