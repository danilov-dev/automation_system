#!/usr/bin/env python3
"""Проверка видеовыходов на DUT с граббером на мастере. Запускается мастером (video_master.py) по ssh, сам по себе не работает.
Нужны: Python 3 и root (DRM master, остановка графической оболочки). Пакеты не нужны: DRM/KMS - через ctypes и штатный драйвер.

Оператор по очереди подключает граббер (через переходник на нужный тип выхода) к видеовыходам платы. Для каждого выхода:
  1. HPD и EDID по sysfs: линия стабильна, EDID читается по DDC, целый, одинаковый при повторных чтениях.
  2. Режимы из EDID граббера (предпочтительный, 1920x1080@60, 1280x720@60 - те, что есть): DUT сам выставляет режим
     (DRM/KMS, legacy SETCRTC) и выводит тестовую картинку, мастер снимает кадры граббером и анализирует их:
     8 цветных полос, 16 ступеней серого, границы полос (геометрия), стабильность кадров.
Тестовая картинка (доли ширины W и высоты H): 0-60% H - 8 вертикальных полос (белая, жёлтая, голубая, зелёная, пурпурная,
красная, синяя, чёрная); 60-80% H - 16 ступеней серого; 80-100% H - левая половина белая, правая чёрная.
Выходы DP и HDMI с общим энкодером (у Intel это один разъём DDI с двумя коннекторами DP-N и HDMI-A-N) считаются ОДНИМ
физическим выходом: он проверен, когда проверен через любой из них.
Графическая оболочка (gdm, lightdm...) держит DRM master. По умолчанию (--session vt) скрипт переключается на свободную
виртуальную консоль: система приостанавливает сессию оболочки, DRM освобождается, а при возврате оболочка сама восстанавливает
экран, сессия и приложения остаются живыми. На время теста экран рабочей сессии неактивен (чёрный или замороженный).
Вернуться вручную, если скрипт убит жёстко (kill -9): Ctrl+Alt+F<номер консоли оболочки> или `sudo chvt <номер>`; номер печатается.
--session stop - запасной вариант: останавливает display-manager (сессия и приложения ЗАВЕРШАЮТСЯ), запускает снова при выходе.
Параметр - число физических выходов (без него - до Ctrl+C); --internal - проверять и eDP, LVDS, DSI.
Видеокабель связи с мастером не несёт, поэтому его можно отключать сразу после результата порта."""
import argparse, ctypes, errno, fcntl, glob, json, mmap, os, re, select, signal, socket, struct, subprocess, sys, time
from datetime import datetime

SYS = os.environ.get("VIDEO_SYSFS_ROOT", "/sys/class/drm/")  # переменные - для отладки на подготовленных каталогах
DRI = os.environ.get("VIDEO_DRI_DIR", "/dev/dri/")
TTY0_ACTIVE = "/sys/class/tty/tty0/active"  # активная виртуальная консоль: "tty2"
TEST_MODES = [(1920, 1080, 60), (1280, 720, 60)]  # кроме предпочтительного режима монитора; берутся те, что есть в EDID
MAX_MODES = 3
SETTLE_SEC = 3.0  # пауза после modeset: граббер должен захватить синхронизацию
EDID_WAIT, STABLE_SEC, HINT_SEC, POLL = 5, 3, 30, 0.5
SETTLE_LINK, SETTLE_MAX = 1.5, 8  # после подключения кабеля: сколько секунд HPD должен держаться подряд и сколько ждать этого
GRAB_OFF_SEC = 3  # на сколько секунд мастер закрывает граббер при старте, чтобы отличить выходы с граббером от остальных
KICK_SEC = 2  # как часто принудительно опрашивать отключённые выходы (у VGA и мостов нет сигнала подключения)
SKIP_TYPES = {"Writeback", "Virtual"}
INTERNAL_TYPES = {"eDP", "LVDS", "DSI", "DPI"}
RESULTS = {}      # физический выход -> (измерено, статус)
JSON_OUT = "/tmp/tsr_results_video.jsonl"  # результаты для JSON-протокола раннера (по строке на порт)


def jsave(rec, reset=False):
    """Дописывает результат порта в JSON_OUT (reset - начать файл заново). Раннер забирает файл после теста;
    при автономном запуске файл просто лежит в /tmp. Ошибка записи тест не прерывает."""
    try:
        with open(JSON_OUT, "w" if reset else "a", encoding="utf-8") as f:
            if rec:
                f.write(json.dumps({"timestamp": int(time.time()), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


PORT_CONN = {}    # физический выход -> коннектор, на котором его проверяли (для имени в протоколе)
CURRENT = None
CTX = None        # Display: открытые карты и состояние display-manager (для восстановления при выходе)

BARS = ((255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0), (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0))
BAR_END, STAIR_END, STEPS = 0.60, 0.80, 16  # границы полос по высоте; число ступеней серого (тот же макет - в video_master.py)


class Aborted(Exception):
    """Мастер закрыл соединение или перестал отвечать."""


def log(msg=""):
    print(f"[{datetime.now():%H:%M:%S}] {msg}" if msg else "", flush=True)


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


# ----------------------------------------------------------------------------------------------- канал к мастеру
class Link:
    """TCP-канал к мастеру: текстовые команды, ответы по строкам."""
    def __init__(self, addr):
        host, port = addr.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=120)
        self.f = self.sock.makefile("rw", encoding="utf-8", newline="\n")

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

    def alive(self):
        """Мастер ещё на связи? Вызывается в ожидании оператора: иначе обрыв ssh прошёл бы незамеченным."""
        try:
            if select.select([self.sock], [], [], 0)[0] and not self.sock.recv(1, socket.MSG_PEEK):
                raise Aborted("мастер закрыл соединение")
        except OSError:
            raise Aborted("соединение с мастером потеряно")


# -------------------------------------------------------------------------------------------------------- DRM/KMS
def _ioc(direction, nr, size):
    return (direction << 30) | (size << 16) | (ord("d") << 8) | nr  # linux/ioctl.h: dir:2 size:14 type:8 nr:8


class ModeInfo(ctypes.Structure):  # struct drm_mode_modeinfo
    _fields_ = [("clock", ctypes.c_uint32), ("hdisplay", ctypes.c_uint16), ("hsync_start", ctypes.c_uint16),
                ("hsync_end", ctypes.c_uint16), ("htotal", ctypes.c_uint16), ("hskew", ctypes.c_uint16),
                ("vdisplay", ctypes.c_uint16), ("vsync_start", ctypes.c_uint16), ("vsync_end", ctypes.c_uint16),
                ("vtotal", ctypes.c_uint16), ("vscan", ctypes.c_uint16), ("vrefresh", ctypes.c_uint32),
                ("flags", ctypes.c_uint32), ("type", ctypes.c_uint32), ("name", ctypes.c_char * 32)]


class CardRes(ctypes.Structure):  # struct drm_mode_card_res
    _fields_ = [("fb_id_ptr", ctypes.c_uint64), ("crtc_id_ptr", ctypes.c_uint64), ("connector_id_ptr", ctypes.c_uint64),
                ("encoder_id_ptr", ctypes.c_uint64), ("count_fbs", ctypes.c_uint32), ("count_crtcs", ctypes.c_uint32),
                ("count_connectors", ctypes.c_uint32), ("count_encoders", ctypes.c_uint32), ("min_width", ctypes.c_uint32),
                ("max_width", ctypes.c_uint32), ("min_height", ctypes.c_uint32), ("max_height", ctypes.c_uint32)]


class GetConnector(ctypes.Structure):  # struct drm_mode_get_connector
    _fields_ = [("encoders_ptr", ctypes.c_uint64), ("modes_ptr", ctypes.c_uint64), ("props_ptr", ctypes.c_uint64),
                ("prop_values_ptr", ctypes.c_uint64), ("count_modes", ctypes.c_uint32), ("count_props", ctypes.c_uint32),
                ("count_encoders", ctypes.c_uint32), ("encoder_id", ctypes.c_uint32), ("connector_id", ctypes.c_uint32),
                ("connector_type", ctypes.c_uint32), ("connector_type_id", ctypes.c_uint32), ("connection", ctypes.c_uint32),
                ("mm_width", ctypes.c_uint32), ("mm_height", ctypes.c_uint32), ("subpixel", ctypes.c_uint32),
                ("pad", ctypes.c_uint32)]


class GetEncoder(ctypes.Structure):  # struct drm_mode_get_encoder
    _fields_ = [("encoder_id", ctypes.c_uint32), ("encoder_type", ctypes.c_uint32), ("crtc_id", ctypes.c_uint32),
                ("possible_crtcs", ctypes.c_uint32), ("possible_clones", ctypes.c_uint32)]


class Crtc(ctypes.Structure):  # struct drm_mode_crtc
    _fields_ = [("set_connectors_ptr", ctypes.c_uint64), ("count_connectors", ctypes.c_uint32), ("crtc_id", ctypes.c_uint32),
                ("fb_id", ctypes.c_uint32), ("x", ctypes.c_uint32), ("y", ctypes.c_uint32), ("gamma_size", ctypes.c_uint32),
                ("mode_valid", ctypes.c_uint32), ("mode", ModeInfo)]


class CreateDumb(ctypes.Structure):  # struct drm_mode_create_dumb
    _fields_ = [("height", ctypes.c_uint32), ("width", ctypes.c_uint32), ("bpp", ctypes.c_uint32), ("flags", ctypes.c_uint32),
                ("handle", ctypes.c_uint32), ("pitch", ctypes.c_uint32), ("size", ctypes.c_uint64)]


class MapDumb(ctypes.Structure):  # struct drm_mode_map_dumb
    _fields_ = [("handle", ctypes.c_uint32), ("pad", ctypes.c_uint32), ("offset", ctypes.c_uint64)]


class FbCmd(ctypes.Structure):  # struct drm_mode_fb_cmd
    _fields_ = [("fb_id", ctypes.c_uint32), ("width", ctypes.c_uint32), ("height", ctypes.c_uint32), ("pitch", ctypes.c_uint32),
                ("bpp", ctypes.c_uint32), ("depth", ctypes.c_uint32), ("handle", ctypes.c_uint32)]


class U32(ctypes.Structure):  # unsigned int (RMFB), struct drm_mode_destroy_dumb
    _fields_ = [("v", ctypes.c_uint32)]


IO_SET_MASTER, IO_DROP_MASTER = _ioc(0, 0x1E, 0), _ioc(0, 0x1F, 0)
IOWR = 3
IO_GETRESOURCES = _ioc(IOWR, 0xA0, ctypes.sizeof(CardRes))
IO_SETCRTC = _ioc(IOWR, 0xA2, ctypes.sizeof(Crtc))
IO_GETENCODER = _ioc(IOWR, 0xA6, ctypes.sizeof(GetEncoder))
IO_GETCONNECTOR = _ioc(IOWR, 0xA7, ctypes.sizeof(GetConnector))
IO_ADDFB = _ioc(IOWR, 0xAE, ctypes.sizeof(FbCmd))
IO_RMFB = _ioc(IOWR, 0xAF, ctypes.sizeof(U32))
IO_CREATE_DUMB = _ioc(IOWR, 0xB2, ctypes.sizeof(CreateDumb))
IO_MAP_DUMB = _ioc(IOWR, 0xB3, ctypes.sizeof(MapDumb))
IO_DESTROY_DUMB = _ioc(IOWR, 0xB4, ctypes.sizeof(U32))
MODE_TYPE_PREFERRED, MODE_FLAG_INTERLACE = 1 << 3, 1 << 4
CONNECTED = 1
TYPE_NAMES = {1: "VGA", 2: "DVI-I", 3: "DVI-D", 4: "DVI-A", 5: "Composite", 6: "SVIDEO", 7: "LVDS", 8: "Component", 9: "DIN",
              10: "DP", 11: "HDMI-A", 12: "HDMI-B", 13: "TV", 14: "eDP", 15: "Virtual", 16: "DSI", 17: "DPI", 18: "Writeback",
              19: "SPI", 20: "USB"}
_libc = ctypes.CDLL(None, use_errno=True)
_libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]


class Card:
    """Один /dev/dri/cardN."""
    def __init__(self, path):
        self.path = path
        self.index = int(re.search(r"card(\d+)$", path).group(1))
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        self.master = False

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def ioctl(self, req, st=None):
        while True:
            if _libc.ioctl(self.fd, req, ctypes.byref(st) if st is not None else None) == 0:
                return
            e = ctypes.get_errno()
            if e not in (errno.EINTR, errno.EAGAIN):
                raise OSError(e, os.strerror(e))

    def set_master(self):
        self.ioctl(IO_SET_MASTER)
        self.master = True

    def drop_master(self):
        if self.master:
            try:
                self.ioctl(IO_DROP_MASTER)
            except OSError:
                pass
            self.master = False

    def resources(self):
        """(crtc_id[], connector_id[]); порядок CRTC - это номера битов в possible_crtcs энкодеров."""
        for _ in range(3):
            r = CardRes()
            self.ioctl(IO_GETRESOURCES, r)
            crtcs, conns = (ctypes.c_uint32 * r.count_crtcs)(), (ctypes.c_uint32 * r.count_connectors)()
            encs = (ctypes.c_uint32 * r.count_encoders)()
            r2 = CardRes(crtc_id_ptr=ctypes.addressof(crtcs), connector_id_ptr=ctypes.addressof(conns),
                         encoder_id_ptr=ctypes.addressof(encs), count_crtcs=r.count_crtcs,
                         count_connectors=r.count_connectors, count_encoders=r.count_encoders)
            self.ioctl(IO_GETRESOURCES, r2)
            if (r2.count_crtcs, r2.count_connectors) == (r.count_crtcs, r.count_connectors):  # иначе изменилось на лету
                return list(crtcs), list(conns)
        raise RuntimeError("список ресурсов DRM нестабилен")

    def connector(self, cid):
        """dict: id, name ('card0-HDMI-A-1', как в sysfs), connected, modes (list[ModeInfo]), encoders (list[int])."""
        c = GetConnector(connector_id=cid)
        self.ioctl(IO_GETCONNECTOR, c)  # первый вызов с нулями: драйвер опрашивает коннектор и сообщает числа
        modes, encs = (ModeInfo * c.count_modes)(), (ctypes.c_uint32 * c.count_encoders)()
        c2 = GetConnector(connector_id=cid, count_modes=c.count_modes, modes_ptr=ctypes.addressof(modes),
                          count_encoders=c.count_encoders, encoders_ptr=ctypes.addressof(encs))
        self.ioctl(IO_GETCONNECTOR, c2)
        n = min(c2.count_modes, c.count_modes)
        return dict(id=cid, type=TYPE_NAMES.get(c2.connector_type, f"type{c2.connector_type}"),
                    name=f"card{self.index}-{TYPE_NAMES.get(c2.connector_type, f'type{c2.connector_type}')}-{c2.connector_type_id}",
                    connected=c2.connection == CONNECTED, modes=list(modes)[:n],
                    encoders=list(encs)[:min(c2.count_encoders, c.count_encoders)])

    def encoder(self, eid):
        e = GetEncoder(encoder_id=eid)
        self.ioctl(IO_GETENCODER, e)
        return dict(id=eid, crtc_id=e.crtc_id, possible_crtcs=e.possible_crtcs)

    def create_fb(self, w, h):
        """Dumb buffer XRGB8888 + framebuffer. Возвращает (fb_id, handle, mmap, pitch)."""
        cd = CreateDumb(width=w, height=h, bpp=32)
        self.ioctl(IO_CREATE_DUMB, cd)
        try:
            fb = FbCmd(width=w, height=h, pitch=cd.pitch, bpp=32, depth=24, handle=cd.handle)
            self.ioctl(IO_ADDFB, fb)
            try:
                md = MapDumb(handle=cd.handle)
                self.ioctl(IO_MAP_DUMB, md)
                mm = mmap.mmap(self.fd, cd.size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=md.offset)
            except Exception:
                self.ioctl(IO_RMFB, U32(fb.fb_id))
                raise
        except Exception:
            self.ioctl(IO_DESTROY_DUMB, U32(cd.handle))
            raise
        return fb.fb_id, cd.handle, mm, cd.pitch

    def free_fb(self, fb_id, handle, mm):
        for fn in (lambda: mm.close(), lambda: self.ioctl(IO_RMFB, U32(fb_id)), lambda: self.ioctl(IO_DESTROY_DUMB, U32(handle))):
            try:
                fn()
            except (OSError, ValueError):
                pass

    def set_mode(self, crtc_id, fb_id, conn_id, mode):
        conns = (ctypes.c_uint32 * 1)(conn_id)
        self.ioctl(IO_SETCRTC, Crtc(crtc_id=crtc_id, fb_id=fb_id, set_connectors_ptr=ctypes.addressof(conns),
                                    count_connectors=1, mode_valid=1, mode=mode))

    def disable(self, crtc_id):
        try:
            self.ioctl(IO_SETCRTC, Crtc(crtc_id=crtc_id))
        except OSError:
            pass


def mode_label(m):
    return f"{m.hdisplay}x{m.vdisplay}@{m.vrefresh}" + ("i" if m.flags & MODE_FLAG_INTERLACE else "")


def pick_modes(modes):
    """Предпочтительный режим монитора (EDID граббера), затем TEST_MODES, которые есть в списке. Не более MAX_MODES."""
    if not modes:
        return []
    out = [next((m for m in modes if m.type & MODE_TYPE_PREFERRED), modes[0])]
    for w, h, r in TEST_MODES:
        m = next((m for m in modes if (m.hdisplay, m.vdisplay) == (w, h) and abs(m.vrefresh - r) <= 1
                  and not m.flags & MODE_FLAG_INTERLACE), None)
        if m and all((m.hdisplay, m.vdisplay, m.vrefresh) != (o.hdisplay, o.vdisplay, o.vrefresh) for o in out):
            out.append(m)
    return out[:MAX_MODES]


def render(w, h, pitch):
    """Тестовая картинка: список (y0, y1, строка XRGB8888 длиной pitch) для трёх горизонтальных зон."""
    def px(c):
        return bytes((c[2], c[1], c[0], 0))  # little-endian XRGB8888: B, G, R, X

    def row(colors, edges):
        r = b"".join(px(c) * (edges[i + 1] - edges[i]) for i, c in enumerate(colors))
        return r + bytes(pitch - len(r))
    white, black = (255, 255, 255), (0, 0, 0)
    bars = row(BARS, [round(i * w / len(BARS)) for i in range(len(BARS) + 1)])
    gray = [(round(k * 255 / (STEPS - 1)),) * 3 for k in range(STEPS)]
    stairs = row(gray, [round(i * w / STEPS) for i in range(STEPS + 1)])
    bottom = row([white, black], [0, w // 2, w])
    yb, ys = round(BAR_END * h), round(STAIR_END * h)
    return [(0, yb, bars), (yb, ys, stairs), (ys, h, bottom)]


def paint(mm, pitch, rows):
    for y0, y1, r in rows:
        mm[y0 * pitch:y1 * pitch] = r * (y1 - y0)


# ------------------------------------------------------------------------------------------------ дисплей и оболочка
VT_OPENQRY, VT_ACTIVATE = 0x5600, 0x5606  # linux/vt.h
VT_SWITCH_SEC = 10


class Vt:
    """Переключение на свободную виртуальную консоль. Сессия оболочки при этом не завершается, а приостанавливается:
    система забирает у неё DRM master, а при возврате на её консоль возвращает, и оболочка сама перерисовывает экран."""
    def __init__(self):
        self.back = self.mine = None

    @staticmethod
    def current():
        m = re.fullmatch(r"tty(\d+)", rd(TTY0_ACTIVE))
        return int(m.group(1)) if m else None

    def _activate(self, tty0, n):
        fcntl.ioctl(tty0, VT_ACTIVATE, n)
        end = time.time() + VT_SWITCH_SEC
        while self.current() != n:
            if time.time() > end:
                raise RuntimeError(f"консоль tty{n} не стала активной за {VT_SWITCH_SEC} с (оболочка не отпустила экран)")
            time.sleep(0.2)

    def switch_away(self):
        """Переходит на свободную консоль, возвращает её номер. RuntimeError с причиной, если не вышло."""
        cur = self.current()
        if cur is None:
            raise RuntimeError(f"не удалось определить активную консоль ({TTY0_ACTIVE}): виртуальных консолей нет")
        try:
            tty0 = os.open("/dev/tty0", os.O_RDWR | os.O_NOCTTY)
        except OSError as e:
            raise RuntimeError(f"нет доступа к /dev/tty0 ({e})")
        try:
            n = struct.unpack("i", fcntl.ioctl(tty0, VT_OPENQRY, struct.pack("i", 0)))[0]
            if n <= 0:
                raise RuntimeError("нет свободной виртуальной консоли")
            # Режим консоли НЕ меняем (KD_GRAPHICS): ядро не даёт уйти с такой консоли ни по Ctrl+Alt+F, ни через chvt, и после
            # жёстко убитого скрипта возврат был бы невозможен. В обычном режиме вернуться на сессию можно с клавиатуры всегда.
            try:
                self._activate(tty0, n)
            except Exception:
                try:
                    fcntl.ioctl(tty0, VT_ACTIVATE, cur)
                except OSError:
                    pass
                raise
        except OSError as e:
            raise RuntimeError(f"ioctl виртуальной консоли не удался ({e})")
        finally:
            os.close(tty0)
        self.back, self.mine = cur, n
        return n

    def switch_back(self):
        """Возврат на консоль оболочки. Вызывать ПОСЛЕ освобождения DRM master."""
        if self.back is None:
            return
        tty0 = os.open("/dev/tty0", os.O_RDWR | os.O_NOCTTY)
        try:
            self._activate(tty0, self.back)
        finally:
            os.close(tty0)
            self.back = None


class Display:
    """Открытые карты DRM. method 'vt': занятый оболочкой DRM освобождается переключением консоли, сессия и приложения
    остаются живыми (по умолчанию). 'stop': останавливается display-manager (сессия ЗАВЕРШАЕТСЯ); в close() он запускается снова."""
    def __init__(self, method="vt"):
        self.method, self.vt = method, Vt()
        self.cards, self.stopped_dm = {}, False

    def card(self, index, master=False):
        c = self.cards.get(index)
        if c is None:
            c = self.cards[index] = Card(f"{DRI}card{index}")
        if master and not c.master:
            self.become_master(c)
        return c

    def retry_master(self, c):
        for _ in range(20):
            time.sleep(0.5)
            try:
                c.set_master()
                return True
            except OSError:
                pass
        return False

    def become_master(self, c):
        try:
            c.set_master()
            return
        except OSError as e:
            first = e
        if self.method == "vt":
            if self.vt.back is None:
                try:
                    n = self.vt.switch_away()
                except RuntimeError as e:
                    raise RuntimeError(f"DRM занят оболочкой, переключиться на свободную консоль не удалось: {e}. Сессия не тронута; "
                                       "если сессия на DUT не нужна - запустите с --video-session stop (остановит display-manager)")
                log(f"  DRM занят оболочкой: перехожу на свободную консоль tty{n}; сессия не завершается, а приостанавливается. "
                    f"Вернусь на tty{self.vt.back} сам (вручную: Ctrl+Alt+F{self.vt.back} или sudo chvt {self.vt.back}).")
            if self.retry_master(c):
                return
            raise RuntimeError(f"не удалось стать DRM master на {c.path} после переключения консоли ({first}): другой процесс держит DRM. "
                               "Сессия не тронута; --video-session stop остановит display-manager")
        if not self.stopped_dm and subprocess.run(["systemctl", "is-active", "--quiet", "display-manager"]).returncode == 0:
            log("  DRM занят графической оболочкой: останавливаю display-manager (сессия пользователя ЗАВЕРШАЕТСЯ), по окончании запущу снова.")
            self.stopped_dm = True
            subprocess.run(["systemctl", "stop", "display-manager"], timeout=60)
        if self.retry_master(c):
            return
        raise RuntimeError(f"не удалось стать DRM master на {c.path} ({first})"
                           + ("" if self.stopped_dm else ": display-manager не запущен - другой процесс держит DRM"))

    def release(self):
        """Вернуть оболочке экран между выходами: DRM master отпускается, консоль возвращается на сессию."""
        for c in self.cards.values():
            c.drop_master()
        if self.vt.back is not None:
            try:
                self.vt.switch_back()
            except (RuntimeError, OSError) as e:
                log(f"  Не удалось вернуться на консоль: {e}. Вручную: Ctrl+Alt+F{self.vt.back} или sudo chvt {self.vt.back}")

    def close(self):
        for c in self.cards.values():
            c.drop_master()
            c.close()
        self.cards.clear()
        if self.vt.back is not None:
            back = self.vt.back
            log(f"Возвращаюсь на консоль tty{back}.")
            try:
                self.vt.switch_back()
            except (RuntimeError, OSError) as e:
                log(f"Не удалось вернуться на консоль: {e}. Вручную: Ctrl+Alt+F{back} или sudo chvt {back}")
        if self.stopped_dm:
            log("Запускаю display-manager.")
            subprocess.run(["systemctl", "start", "display-manager"], timeout=60)
            self.stopped_dm = False


def inventory(display, internal):
    """Физические выходы по данным драйвера: {ключ: [имена коннекторов sysfs]}, плюс карта имя -> (карта, dict коннектора).
    DP и HDMI с одинаковым непустым набором энкодеров - один разъём DDI (у Intel), поэтому объединяются."""
    conns = {}
    for path in sorted(glob.glob(f"{DRI}card[0-9]*"), key=natural):
        if not re.search(r"card\d+$", path):
            continue
        try:
            card = display.card(int(path.rsplit("card", 1)[1]))
            for cid in card.resources()[1]:
                c = card.connector(cid)
                if c["type"] in SKIP_TYPES or (c["type"] in INTERNAL_TYPES and not internal):
                    continue
                conns[c["name"]] = (card, c)
        except OSError as e:
            log(f"  {path}: не читается ({e}) - пропущена")
    groups = {}
    for name, (_, c) in conns.items():
        key = ("enc", c["name"].split("-")[0], tuple(sorted(c["encoders"]))) \
            if c["type"] in ("DP", "HDMI-A", "HDMI-B") and c["encoders"] else ("one", name)
        groups.setdefault(key, []).append(name)
    ports = {}
    for names in groups.values():
        names = sorted(names, key=natural)
        ports["/".join(names)] = names
    return dict(sorted(ports.items(), key=lambda kv: natural(kv[0]))), conns


def label(name):
    t = name.split("-", 1)[1].rsplit("-", 1)[0]
    return "HDMI" if t.startswith("HDMI") else t


def tag(key):
    """Физический выход -> 'HDMI-1 (card0-HDMI-A-1)'. Номер - по порядку проверки среди выходов того же типа."""
    conn = PORT_CONN.get(key) or key.split("/")[0]
    same = [k for k in RESULTS if label(PORT_CONN.get(k) or k.split("/")[0]) == label(conn)]
    n = same.index(key) + 1 if key in same else len(same) + 1
    return f"{label(conn)}-{n} ({conn})"


def status(conn):
    return rd(f"{SYS}{conn}/status")


def kick(conn):
    """Принудительный опрос выхода (запись detect в status): без сигнала подключения ядро само не обновит состояние."""
    try:
        with open(f"{SYS}{conn}/status", "w") as f:
            f.write("detect")
    except OSError:
        pass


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
    name = ""
    for off in (54, 72, 90, 108):
        d = b[off:off + 18]
        if not (d[0] or d[1]) and d[3] == 0xFC:
            name = d[5:18].split(b"\n")[0].decode("ascii", "replace").strip()
    return "".join(chr(((v >> s) & 31) + 64) for s in (10, 5, 0)) + (" " + name if name else "")


def wait_settled(conn):
    """Кабель только что воткнули: контакт дребезжит, а граббер и переходник успокаиваются не сразу. Ждём, пока HPD держится
    SETTLE_LINK секунд подряд (не дольше SETTLE_MAX); дрожание, которое не прекращается, считается дефектом уже в check_link."""
    t0 = t_ok = time.time()
    while time.time() - t0 < SETTLE_MAX:
        if status(conn) != "connected":
            t_ok = time.time()
        elif time.time() - t_ok >= SETTLE_LINK:
            return
        time.sleep(POLL / 2)


def check_link(conn):
    """HPD и EDID по sysfs. Возвращает (описание, замечания)."""
    base = f"{SYS}{conn}/"
    wait_settled(conn)
    t0 = time.time()
    while not rd_bin(base + "edid") and time.time() - t0 < EDID_WAIT:  # EDID появляется с задержкой
        time.sleep(POLL)
    reads, drops = [], 0
    for _ in range(int(STABLE_SEC / POLL)):
        if status(conn) != "connected":
            drops += 1
        reads.append(rd_bin(base + "edid"))
        time.sleep(POLL)
    notes = []
    if drops:
        notes.append(f"линия HPD пропадала ({drops} из {len(reads)} проверок за {STABLE_SEC} с)")
    good = [r for r in reads if r]
    if good and len(good) < len(reads):
        notes.append(f"EDID читается с перебоями ({len(reads) - len(good)} пустых чтений из {len(reads)})")
    if len(set(good)) > 1:
        notes.append("EDID меняется между чтениями")
    text = ""
    if good:
        try:
            text = "EDID: " + parse_edid(good[0])
        except ValueError as e:
            notes.append(str(e))
    else:
        notes.append("EDID не прочитан (DDC не отвечает)")
    return text, notes


def pick_crtc(card, conn):
    """CRTC для коннектора: текущий (если уже назначен) или первый допустимый по possible_crtcs его энкодеров."""
    crtcs = card.resources()[0]
    for eid in conn["encoders"]:
        enc = card.encoder(eid)
        for i, crtc in enumerate(crtcs):
            if enc["possible_crtcs"] & (1 << i):
                return crtc
    raise RuntimeError("для коннектора нет допустимого CRTC")


def check_modes(m, display, conn_name, conns):
    """Режимы: modeset + картинка + анализ на мастере. Возвращает список замечаний. Ошибка измерения - исключение."""
    card, c = conns[conn_name]
    for _ in range(int(EDID_WAIT / 0.5) + 1):  # режимы появляются после чтения EDID, у граббера это бывает не сразу
        c = card.connector(c["id"])  # свежие режимы: EDID граббера читается при подключении
        modes = pick_modes(c["modes"])
        if modes:
            break
        time.sleep(0.5)
    if not modes:
        return ["драйвер не показал ни одного режима"], [], []
    card = display.card(card.index, master=True)
    crtc = pick_crtc(card, c)
    log("  Режимы к проверке: " + ", ".join(mode_label(x) for x in modes) + f" (всего в EDID: {len(c['modes'])})")
    shown = False  # первый показанный режим выхода идёт с пометкой FIRST: мастер ждёт сигнала дольше (кабель адаптера мог быть ещё не подключён)
    notes, skipped, mres = [], [], []  # mres - результаты по режимам для JSON; skipped - режимы, выведенные без анализа картинки (мастер без граббера)
    for mode in modes:
        lab = mode_label(mode)
        fb = None
        try:
            fb = card.create_fb(mode.hdisplay, mode.vdisplay)
            paint(fb[2], fb[3], render(mode.hdisplay, mode.vdisplay, fb[3]))
            card.set_mode(crtc, fb[0], c["id"], mode)
        except OSError as e:
            msg = f"{lab}: modeset не удался ({e})"
            log(f"  {msg}")
            notes.append(msg)
            mres.append({"mode": lab, "comment": msg, "result": False})
            if fb:
                card.free_fb(fb[0], fb[1], fb[2])
            continue
        try:
            time.sleep(SETTLE_SEC)
            if status(conn_name) != "connected":
                notes.append(f"{lab}: HPD пропал после modeset")
                mres.append({"mode": lab, "comment": "HPD пропал после modeset", "result": False})
                log(f"  {notes[-1]}")
                continue
            m.alive()
            res = m.cmd(f"SHOWN {mode.hdisplay} {mode.vdisplay} {mode.vrefresh}" + ("" if shown else " FIRST"), "RES").split(None, 2)
            shown = True
            verdict, text = res[1], res[2] if len(res) > 2 else ""
            if verdict == "ERR":
                raise RuntimeError("мастер: " + text)
            log(f"  {lab}: {text}  >>>  {'OK' if verdict == 'OK' else 'НЕ ПРОВЕРЕНО' if verdict == 'SKIP' else 'FAIL'}")
            mres.append({"mode": lab, "comment": text, "result": True if verdict == "OK" else None if verdict == "SKIP" else False})
            if verdict == "SKIP":
                skipped.append(lab)
            elif verdict != "OK":
                notes.append(f"{lab}: {text}")
        finally:
            card.disable(crtc)
            card.free_fb(fb[0], fb[1], fb[2])
    return notes, skipped, mres


def probe_target(m, display, conn_name, conns):
    """Выход подключён ещё до старта: граббер это или монитор DUT? Выводит один режим на несколько секунд и спрашивает мастера,
    видит ли граббер сигнал. True - видит (или проверить не удалось: пусть решит обычный путь), False - не видит."""
    card, c = conns[conn_name]
    wait_settled(conn_name)
    try:
        c = card.connector(c["id"])
        modes = pick_modes(c["modes"])
        if not modes:
            return True
        mode = modes[0]
        card = display.card(card.index, master=True)
        crtc = pick_crtc(card, c)
        fb = card.create_fb(mode.hdisplay, mode.vdisplay)
    except (OSError, RuntimeError, ValueError):
        return True
    try:
        paint(fb[2], fb[3], render(mode.hdisplay, mode.vdisplay, fb[3]))
        card.set_mode(crtc, fb[0], c["id"], mode)
        time.sleep(SETTLE_SEC)
        m.alive()
        res = m.cmd(f"SHOWN {mode.hdisplay} {mode.vdisplay} {mode.vrefresh} PROBE", "RES").split(None, 2)
        return res[1] != "NOSIGNAL"
    except OSError:
        return True
    finally:
        card.disable(crtc)
        card.free_fb(fb[0], fb[1], fb[2])


def report(total, aborted=False):
    end = "" if not aborted else " (ЗАВЕРШЁН ОПЕРАТОРОМ)" if total is None else " (ПРЕРВАН)"
    log("\n" + "=" * 50 + f"\nИТОГОВЫЙ ПРОТОКОЛ{end}\n" + "=" * 50)
    for i, (key, (_, st)) in enumerate(RESULTS.items(), 1):
        log(f"{i}. {tag(key)}: {st}")
    if CURRENT:
        log(f"ПРЕРВАН НА ВЫХОДЕ {tag(CURRENT)}: проверка не завершена")
    untested = total - sum(1 for ms, _ in RESULTS.values() if ms) if total else 0
    if untested > 0:
        log(f"НЕ ПРОВЕРЕНО ВЫХОДОВ: {untested} из {total}")
    if total is None:
        log("Число выходов не задано: полнота проверки не контролируется.")
    ok = bool(RESULTS) and all(ms and s == "OK" for ms, s in RESULTS.values()) and not CURRENT and untested <= 0
    log("ИТОГ: " + (("ВСЕ ПОРТЫ OK" if total else "ВСЕ ПРОВЕРЕННЫЕ ПОРТЫ OK") if ok else "ЕСТЬ ЗАМЕЧАНИЯ"))
    return 0 if ok else 1


def main(total, addr, internal, session="vt"):
    global CURRENT, CTX
    log("СТЕНД ВИДЕО-ДИАГНОСТИКИ (граббер). " + (f"Выходов к проверке: {total}. Ctrl+C - прервать тест." if total else
        "Число выходов не задано: проверяйте выходы по очереди, в конце нажмите Ctrl+C."))
    m = Link(addr)
    jsave(None, reset=True)
    hello = m.cmd("HELLO")
    log("Граббер на мастере: " + hello[2:].strip())
    dev = "монитор" if "БЕЗ ГРАББЕРА" in hello else "граббер"  # --no-grab: к выходу подключают обычный монитор
    CTX = display = Display(session)
    ports, conns = inventory(display, internal)
    if not ports:
        log(f"Видеоразъёмов (DRM) в {DRI} нет: нет драйвера KMS - проверять нечего.")
        return 1
    log(f"Физических видеовыходов по данным драйвера: {len(ports)}: " + ", ".join(ports))
    if total and len(ports) < total:
        log(f"ВНИМАНИЕ: драйвер показывает выходов {len(ports)}, а к проверке задано {total}. "
            "Выход, которого нет в списке, не зарегистрирован ядром и проверен не будет.")
    log("Тестовый режим: " + ", ".join(f"{w}x{h}@{r}" for w, h, r in TEST_MODES) + " (если есть в EDID) и предпочтительный режим монитора.")

    done = {}  # физический выход -> номер шага; только выходы с выполненным измерением (результат может быть и FAIL)
    # Выходы, к которым что-то подключено ещё до старта: граббер или монитор DUT? Граббер выставляет HPD, только пока мастер его читает:
    # на несколько секунд просим мастера закрыть граббер. Выходы, у которых HPD пропал, - это граббер (после ON они сами появятся
    # как новое подключение, и проверка начнётся сразу). Оставшиеся (монитор DUT, активный адаптер со своим питанием) проверяются
    # пробой (probe_target): без сигнала на граббере такой выход пропускается (occupied), пока кабель не отключат.
    pre = {k for k, names in ports.items() if any(status(c) == "connected" for c in names)} if dev == "граббер" else set()
    probing, occupied = set(pre), set()
    if pre:
        log("К выходам уже что-то подключено: " + ", ".join(sorted(c for k in pre for c in ports[k] if status(c) == "connected"))
            + ". Определяю, какие из них - граббер (мастер на несколько секунд закроет граббер).")
        if display.method == "vt":
            # HPD граббера пропадает и возвращается: пока сессия на экране, оболочка отреагирует на эти подключения и может
            # перенастроить выходы. Поэтому сначала уходим на свободную консоль (как и при первой проверке): оболочка спит
            # и разберёт все изменения разом при возврате.
            try:
                n = display.vt.switch_away()
                log(f"  Перехожу на свободную консоль tty{n}: сессия приостанавливается, вернусь на tty{display.vt.back} в конце.")
            except RuntimeError as e:
                log(f"  Уйти на свободную консоль заранее не удалось ({e}): продолжаю на экране сессии.")
        try:
            m.cmd("GRABBER OFF", "OK")
            end = time.time() + GRAB_OFF_SEC
            while time.time() < end:
                m.alive()
                for k in pre:
                    for c in ports[k]:
                        kick(c)
                time.sleep(0.5)
            probing = {k for k in pre if any(status(c) == "connected" for c in ports[k])}
            m.cmd("GRABBER ON", "OK")
            end = time.time() + 8  # HPD граббера возвращается не сразу: ждём, чтобы проверка начиналась с него, а не с пробы монитора
            while time.time() < end and not all(any(status(c) == "connected" for c in ports[k]) for k in pre - probing):
                m.alive()
                for k in pre - probing:
                    for c in ports[k]:
                        kick(c)
                time.sleep(0.3)
        except RuntimeError:  # старый мастер без этой команды: проверять пробой все подключённые выходы
            probing = set(pre)
        for k in sorted(pre - probing):
            log(f"  Выход {k}: HPD пропал вместе с граббером - это граббер, проверка начнётся сразу.")
        for k in sorted(probing):
            c = next(c for c in ports[k] if status(c) == "connected")
            try:
                what = parse_edid(rd_bin(f"{SYS}{c}/edid"))
            except ValueError:
                what = "EDID не прочитан"
            log(f"  Выход {c} ({what}) остался подключён и без граббера: монитор DUT или адаптер со своим питанием; проверю, граббер ли это.")
    while total is None or len(done) < total:
        step = len(done) + 1
        log(f"\n[ОЖИДАНИЕ] Видеовыход {step}/{total or '?'}: подключите {dev} (через переходник на нужный тип выхода) "
            "к ещё не проверенному выходу...")
        warned, t0, hinted, last_kick = set(), time.time(), False, 0.0
        while True:
            m.alive()
            if time.time() - last_kick >= KICK_SEC:
                last_kick = time.time()
                for names in ports.values():
                    for c in names:
                        if status(c) != "connected":
                            kick(c)
            up = {}
            for k, names in ports.items():
                hit = next((c for c in names if status(c) == "connected"), None)
                if hit:
                    up[k] = hit
            occupied &= set(up)  # кабель отключили - выход снова считается свободным
            probing &= set(up)
            warned &= set(up)  # кабель отключили - при следующем подключении предупреждаем заново
            fresh = [k for k in up if k not in done and k not in occupied]
            if fresh:
                break
            for k in sorted((set(up) & set(done)) - warned):
                warned.add(k)
                log(f"  Кабель на {up[k]}: выход {tag(k)} уже проверен на шаге {done[k]} - подключите к другому.")
            if not (set(up) - occupied) and not hinted and time.time() - t0 > HINT_SEC:
                hinted = True
                log(f"  Подключения не видно {HINT_SEC} с: проверьте кабель и переходник, питание ({dev}). Выходы: "
                    + ", ".join(f"{c} ({status(c) or '?'})" for names in ports.values() for c in names) + ".")
            time.sleep(POLL)

        key = next((k for k in fresh if k not in probing), fresh[0])  # сначала то, что точно граббер: пробы выводят картинку на монитор DUT
        conn = up[key]
        if key in probing:
            probing.discard(key)
            log(f"[ПРОБА] {conn}: подключено до старта, проверяю, видит ли граббер сигнал...")
            if not probe_target(m, display, conn, conns):
                occupied.add(key)  # консоль не возвращаем: сессия остаётся приостановленной до конца теста, как при обычной проверке
                log(f"  Граббер сигнала не видит: это монитор DUT или кабель к граббер не подключён. Выход пропущен; "
                    f"если это граббер - переподключите кабель.")
                continue
        CURRENT, PORT_CONN[key] = key, conn
        log(f"[ТЕСТ] {tag(key)}: {dev} обнаружен" + (f" (выход {key} - один физический разъём)" if "/" in key else "") + ".")
        try:
            text, notes = check_link(conn)
            log(f"  HPD и EDID: {text or 'нет данных'}  >>>  {'OK' if not notes else 'FAIL: ' + '; '.join(notes)}")
            more, skipped, mres = check_modes(m, display, conn, conns)
            notes += more
            done[key] = step  # измерение получено - выход проверен, даже если результат FAIL
            st = ("FAIL: " + "; ".join(notes) if notes else "OK" if not skipped else
                  "НЕ ПРОВЕРЕНО: картинка не анализировалась (мастер без граббера): " + ", ".join(skipped))
            RESULTS[key] = (True, st)
            jsave({"port": conn, "modes": mres, "comment": st, "result": st == "OK"})
            log(f"  Итог выхода: {st}")
        except Aborted:
            raise
        except Exception as e:
            st = f"FAIL: ошибка, измерение не выполнено: {e}"
            RESULTS[key] = (False, st)  # повторная проверка заменяет прежний результат выхода
            jsave({"port": conn, "modes": [], "comment": st, "result": False})
            log(f"  >>>  {st}\n  Выход не засчитан - повторите проверку этого или другого выхода.")
        CURRENT = None
        if total is not None and len(done) >= total:
            break  # последний выход заданного числа: сразу итоговый протокол
        log(f"  Отключите {dev} от этого выхода" + ("." if total is not None else "; если это был последний - нажмите Ctrl+C."))
        while status(conn) == "connected":
            m.alive()
            time.sleep(POLL)
    return report(total)


def _on_signal(*_):
    raise KeyboardInterrupt


def cli(argv=None):
    signal.signal(signal.SIGTERM, _on_signal)
    ap = argparse.ArgumentParser(description="Проверка видеовыходов на DUT (запускается мастером)")
    ap.add_argument("total", nargs="?", type=int, help="число физических видеовыходов (без него - до Ctrl+C)")
    ap.add_argument("--master", required=True, help="host:port TCP-канала мастера")
    ap.add_argument("--internal", action="store_true", help="проверять и eDP, LVDS, DSI")
    ap.add_argument("--session", choices=("vt", "stop"), default="vt",
                    help="если DRM занят оболочкой: vt - переключиться на свободную консоль (сессия остаётся живой, по умолчанию); "
                         "stop - остановить display-manager (сессия и приложения ЗАВЕРШАЮТСЯ)")
    args = ap.parse_args(argv)
    total = args.total or None
    try:
        rc = main(total, args.master, args.internal, args.session)
    except (KeyboardInterrupt, Aborted) as e:
        log(f"\nТест остановлен: {e or 'оператором'}.")
        rc = report(total, aborted=True)
    except Exception as e:
        log(f"\nОшибка: {e}")
        rc = report(total, aborted=True) if RESULTS else 2
    finally:
        if CTX:
            try:
                CTX.close()
            except Exception as e:
                log(f"Не удалось вернуть графическую оболочку: {e}. Вручную: sudo systemctl start display-manager или Ctrl+Alt+F<номер консоли оболочки>")
    sys.exit(rc)


if __name__ == "__main__":
    cli()
