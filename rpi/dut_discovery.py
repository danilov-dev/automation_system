#!/usr/bin/env python3
"""Поиск адреса DUT на Raspberry Pi: по арендам DHCP-сервера dnsmasq и ответу ssh. Общий модуль мастера COM и раннера.

Формат строки /var/lib/misc/dnsmasq.leases: <конец аренды, unix-время (0 - бессрочно)> <MAC> <IP> <имя хоста или *> <client-id>.
Кандидат = в аренде есть хост, на котором отвечает ssh (баннер SSH на порту 22). Срок аренды на отбор НЕ влияет:
у Raspberry нет часов реального времени, после включения время может скакнуть (NTP), и действующие аренды
выглядят истёкшими. Устаревшие записи от прошлых плат отсекает ответ ssh. Срок используется только для порядка:
если кандидатов несколько, берётся аренда с самым поздним сроком, выбор печатается вместе с MAC."""
import getpass, os, shutil, socket, time
from collections import namedtuple

LEASES = "/var/lib/misc/dnsmasq.leases"
SSH_PORT = int(os.environ.get("DUT_SSH_PORT", 22))  # переменная - для отладки
Dut = namedtuple("Dut", "ip mac host")


def read_leases(path=LEASES):
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.split()
            if len(p) >= 4 and p[0].isdigit():
                out.append((int(p[0]), p[1].lower(), p[2], p[3]))
    return out


def ssh_answers(ip, port=None, timeout=1.0):
    try:
        with socket.create_connection((ip, port or SSH_PORT), timeout=timeout) as s:
            s.settimeout(timeout)
            return s.recv(4).startswith(b"SSH")  # баннер ssh: порт открыт и за ним действительно sshd
    except OSError:
        return False


def candidates(path=LEASES, prefer_host=None, now=None):
    now = now or time.time()
    live = read_leases(path)
    live.sort(key=lambda x: (x[0] == 0, x[0]), reverse=True)  # самые поздние выданные - первыми
    found = [Dut(ip, mac, host) for _, mac, ip, host in live if ssh_answers(ip)]
    if prefer_host and prefer_host != "*":
        same = [d for d in found if d.host == prefer_host]
        found = same or found
    return found


def explain(path=LEASES):
    """Что в арендах и почему хост не подошёл (для диагностики)."""
    now = time.time()
    try:
        leases = read_leases(path)
    except OSError as e:
        return [f"  файл аренд не читается: {e}"]
    if not leases:
        return ["  файл аренд пуст"]
    return [f"  {ip} ({mac}, {host}): аренда по часам Pi {'действует' if exp == 0 or exp > now else 'истекла'}, "
            f"ssh {'отвечает' if ssh_answers(ip) else 'не отвечает (DUT выключен, отключён или sshd не запущен)'}"
            for exp, mac, ip, host in leases]


def find_dut(path=LEASES, wait=60, prefer_host=None, say=print, poll=2.0):
    """Ждёт до wait секунд появления DUT. None - не нашли (или файл аренд недоступен)."""
    end, told = time.time() + wait, False
    while True:
        try:
            found = candidates(path, prefer_host)
        except OSError as e:
            say(f"Не читается {path}: {e}")
            return None
        if found:
            if len(found) > 1:
                say("Несколько хостов с ssh в арендах: " + ", ".join(f"{d.ip} ({d.mac})" for d in found) + f" - беру {found[0].ip}.")
            return found[0]
        if time.time() >= end:
            return None
        if not told and wait:
            told = True
            say(f"Жду DUT: в арендах {path} нет хоста с ответом ssh (подключите DUT к Raspberry, питание, LAN). Сейчас в арендах:")
            for line in explain(path):
                say(line)
        time.sleep(poll)


def resolve(dut="auto", user=None, path=LEASES, wait=60, say=print):
    """'user@host' для ssh. dut='auto' - искать по арендам; иначе адрес задан явно (host или user@host).
    Возвращает (цель, Dut или None); цель None, если определить не удалось."""
    user = user or os.environ.get("DUT_USER") or getpass.getuser()
    if dut and dut not in ("auto", ""):
        return (dut if "@" in dut or dut == "local" else f"{user}@{dut}"), None
    d = find_dut(path, wait, say=say)
    if not d:
        say("Адрес DUT определить не удалось. Проверьте, что DUT подключён и включён, "
            "либо задайте адрес явно: --dut user@адрес.")
        return None, None
    say(f"DUT найден по аренде: {d.ip}, MAC {d.mac}, имя {d.host}.")
    return f"{user}@{d.ip}", d


# Подключение к DUT без какой-либо настройки на DUT: пароль хранится на Raspberry (sshpass), ключи и host key
# не нужны (адрес DUT меняется при смене LAN-порта), скрипты запускаются от root через sudo -S с тем же паролем.
SSH_BASE = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=5"]


def auth(password):
    """(префикс команды, окружение) для ssh/scp: с паролем - через sshpass."""
    if not password:
        return [], None
    return ["sshpass", "-e"], {**os.environ, "SSHPASS": password}


def check_sshpass(password, say=print):
    if password and not shutil.which("sshpass"):
        say("Для входа по паролю нужен sshpass на Raspberry: sudo apt install sshpass")
        return False
    return True
