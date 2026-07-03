#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dji_web.py — DJI Goggles 2 / Integra (O3/O4) -> HDMI Raspberry Pi
с веб-интерфейсом: настройки, запись, RTSP-рестрим, менеджер записей,
системная панель.

Возможности:
  * Вывод живого видео на HDMI (GStreamer/kmssink или ffplay)
  * RTSP-рестрим в сеть без перекодирования (нужен MediaMTX, см. README)
  * Запись в .mp4 без перекодирования, сегментами; автоочистка по лимиту места
  * Менеджер записей: скачать / удалить из браузера
  * Системная панель: температура CPU, нагрузка, диск, перезагрузка/выключение
  * Превью потока в браузере (MJPEG, опционально)
  * Настройки в /opt/dji/config.json, применяются без перезапуска

Зависимости:
  sudo apt install python3-usb python3-flask ffmpeg \
       gstreamer1.0-tools gstreamer1.0-plugins-good \
       gstreamer1.0-plugins-bad gstreamer1.0-libav

Запуск:  sudo python3 dji_web.py
Веб:     http://<IP-адрес-Pi>:8080
"""

import hmac
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime

import usb.core
import usb.util
from flask import (Flask, Response, abort, jsonify, redirect,
                   render_template_string, request, send_file)

# ----------------------------------------------------------------------------
# Конфигурация
# ----------------------------------------------------------------------------

CONFIG_PATH = os.environ.get("DJI_CONFIG", "/opt/dji/config.json")

DEFAULT_CONFIG = {
    "player": "gst",            # gst | ffplay | off
    "gst_sync": False,
    # --- запись ---
    "record_dir": "/opt/dji/records",
    "record_on_start": False,   # автозапись при появлении потока
    "record_segment_min": 5,    # длина сегмента, мин (0 = один файл)
    "record_max_gb": 0,         # лимит места под записи, ГБ (0 = без лимита)
    # --- RTSP ---
    "rtsp_enabled": False,
    "rtsp_push_url": "rtsp://127.0.0.1:8554/dji",  # куда пушим (MediaMTX)
    "rtsp_public_port": 8554,   # порт для ссылки зрителям
    # --- превью ---
    "preview": False,
    "preview_fps": 10,
    "preview_width": 640,
    # --- веб ---
    "web_port": 8080,
    "web_password": "",         # пусто = без пароля (Basic Auth, логин любой)
    # --- GPIO (0 = не используется), нумерация BCM ---
    "gpio_record_button": 0,    # кнопка: старт/стоп записи
    "gpio_record_led": 0,       # LED: горит = запись, мигает = есть поток
}

DJI_VID = 0x2CA3
MAGIC = b"RMVT"
READ_SIZE = 512 * 1024
READ_TIMEOUT_MS = 1000
CONSUMERS = ("player_proc", "record_proc", "preview_proc", "rtsp_proc")


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[cfg] Ошибка чтения конфига: {e}", file=sys.stderr)
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


# ----------------------------------------------------------------------------
# Ядро: USB-поток + потребители (HDMI, запись, RTSP, превью)
# ----------------------------------------------------------------------------

class Streamer:
    def __init__(self):
        self.cfg = load_config()
        self.lock = threading.Lock()
        self.logbuf = deque(maxlen=200)

        self.goggles_connected = False
        self.stream_active = False
        self.bytes_total = 0
        self.bitrate_bps = 0

        self.player_proc = None
        self.record_proc = None
        self.record_file = None      # имя файла/шаблона текущей записи
        self.preview_proc = None
        self.rtsp_proc = None
        self.preview_frame = None

        self.rate_history = deque(maxlen=300)   # ~5 минут по 1 точке/с
        self._tail = deque()                    # хвост потока для скриншотов
        self._tail_bytes = 0

        self._restart_flag = threading.Event()
        self._stop = threading.Event()
        self._last_revive = 0.0

    # ---------------- лог ----------------
    def log(self, msg):
        line = f"{datetime.now().strftime('%H:%M:%S')}  {msg}"
        self.logbuf.append(line)
        print(f"[dji] {msg}", file=sys.stderr, flush=True)

    # ---------------- потребители ----------------
    def _start_player(self):
        mode = self.cfg["player"]
        if mode == "off" or self.player_proc:
            return
        if mode == "gst":
            sync = "true" if self.cfg.get("gst_sync") else "false"
            cmd = ["gst-launch-1.0", "-q", "fdsrc", "fd=0", "!",
                   "decodebin", "!", "videoconvert", "!",
                   "kmssink", f"sync={sync}"]
        else:
            cmd = ["ffplay", "-loglevel", "error", "-fflags", "nobuffer",
                   "-flags", "low_delay", "-probesize", "65536",
                   "-analyzeduration", "0", "-framedrop", "-fs", "-i", "pipe:0"]
        try:
            self.player_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            self.log(f"HDMI-плеер запущен ({mode}).")
        except FileNotFoundError:
            self.log(f"Плеер '{mode}' не найден — HDMI-вывод отключён.")

    def _start_rtsp(self):
        if not self.cfg.get("rtsp_enabled") or self.rtsp_proc:
            return
        url = self.cfg["rtsp_push_url"]
        cmd = ["ffmpeg", "-loglevel", "error", "-fflags", "nobuffer",
               "-i", "pipe:0", "-c", "copy",
               "-f", "rtsp", "-rtsp_transport", "tcp", url]
        try:
            self.rtsp_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            self.log(f"RTSP-рестрим запущен -> {url}")
        except FileNotFoundError:
            self.log("ffmpeg не найден — RTSP недоступен.")

    def start_record(self):
        with self.lock:
            if self.record_proc:
                return
            d = self.cfg["record_dir"]
            os.makedirs(d, exist_ok=True)
            seg_min = int(self.cfg.get("record_segment_min") or 0)
            base = ["ffmpeg", "-loglevel", "error", "-fflags", "+genpts",
                    "-i", "pipe:0", "-c", "copy"]
            if seg_min > 0:
                name = "flight_%Y%m%d_%H%M%S.mp4"   # strftime-шаблон ffmpeg
                cmd = base + ["-f", "segment",
                              "-segment_time", str(seg_min * 60),
                              "-segment_format", "mp4",
                              "-reset_timestamps", "1", "-strftime", "1",
                              os.path.join(d, name)]
                shown = f"сегменты по {seg_min} мин"
            else:
                name = datetime.now().strftime("flight_%Y%m%d_%H%M%S.mp4")
                cmd = base + ["-movflags", "+faststart", os.path.join(d, name)]
                shown = name
            self.record_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            self.record_file = shown
            self.log(f"Запись начата: {shown}")

    def stop_record(self):
        with self.lock:
            p, self.record_proc = self.record_proc, None
            f, self.record_file = self.record_file, None
        if p:
            try:
                p.stdin.close()
                p.wait(timeout=10)
            except Exception:
                p.terminate()
            self.log(f"Запись остановлена ({f or '?'}).")

    def _start_preview(self):
        if not self.cfg.get("preview") or self.preview_proc:
            return
        cfg = self.cfg
        cmd = ["ffmpeg", "-loglevel", "error",
               "-fflags", "nobuffer", "-flags", "low_delay",
               "-i", "pipe:0",
               "-vf", f"fps={cfg['preview_fps']},scale={cfg['preview_width']}:-2",
               "-q:v", "7", "-f", "mjpeg", "pipe:1"]
        self.preview_proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        threading.Thread(target=self._preview_reader, daemon=True).start()
        self.log("Превью включено (MJPEG).")

    def _preview_reader(self):
        p = self.preview_proc
        buf = b""
        while p and p.poll() is None:
            chunk = p.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                s = buf.find(b"\xff\xd8")
                e = buf.find(b"\xff\xd9", s + 2) if s != -1 else -1
                if s == -1 or e == -1:
                    if len(buf) > 4 * 1024 * 1024:
                        buf = b""
                    break
                self.preview_frame = buf[s:e + 2]
                buf = buf[e + 2:]

    def _kill(self, name):
        p = getattr(self, name)
        setattr(self, name, None)
        if p:
            try:
                p.stdin.close()
            except Exception:
                pass
            p.terminate()

    def _stop_consumers(self):
        self.stop_record()
        for n in ("preview_proc", "rtsp_proc", "player_proc"):
            self._kill(n)

    def _feed(self, data):
        for name in CONSUMERS:
            p = getattr(self, name)
            if not p or p.stdin is None:
                continue
            try:
                p.stdin.write(data)
                p.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                self.log(f"Потребитель {name} отвалился.")
                # Захватываем блокировку, чтобы не затереть свежезапущенный процесс,
                # который мог быть записан в атрибут из другого потока.
                with self.lock:
                    if getattr(self, name) is p:
                        setattr(self, name, None)
                        if name == "record_proc":
                            self.record_file = None
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except Exception:
                    pass

    def _revive_consumers(self):
        """Периодически поднимаем упавших потребителей (например,
        RTSP-пуш, если MediaMTX запустили позже)."""
        now = time.time()
        if now - self._last_revive < 5:
            return
        self._last_revive = now
        self._start_player()
        self._start_rtsp()
        self._start_preview()

    def restart_stream(self):
        self._restart_flag.set()

    # ---------------- скриншот ----------------
    def snapshot(self):
        """Полнокадровый JPEG: декодируем первый ключевой кадр из хвоста
        потока. Если не вышло — берём кадр превью (если оно включено)."""
        raw = b"".join(self._tail)
        jpg = None
        if len(raw) > 50_000:
            try:
                r = subprocess.run(
                    ["ffmpeg", "-loglevel", "error", "-i", "pipe:0",
                     "-frames:v", "1", "-q:v", "2", "-f", "image2", "pipe:1"],
                    input=raw, capture_output=True, timeout=20)
                jpg = r.stdout or None
            except Exception as e:
                self.log(f"Скриншот: ffmpeg: {e}")
        if not jpg:
            jpg = self.preview_frame
        if not jpg:
            self.log("Скриншот: нет данных потока.")
            return None
        os.makedirs(self.cfg["record_dir"], exist_ok=True)
        name = datetime.now().strftime("photo_%Y%m%d_%H%M%S.jpg")
        with open(os.path.join(self.cfg["record_dir"], name), "wb") as f:
            f.write(jpg)
        self.log(f"Скриншот сохранён: {name}")
        return name

    # ---------------- автоочистка записей ----------------
    def cleanup_loop(self):
        while not self._stop.is_set():
            try:
                limit_gb = float(self.cfg.get("record_max_gb") or 0)
                d = self.cfg["record_dir"]
                if limit_gb > 0 and os.path.isdir(d):
                    files = sorted(
                        (os.path.join(d, f) for f in os.listdir(d)
                         if f.endswith(".mp4")),
                        key=os.path.getmtime)
                    total = 0
                    for f in files:
                        try:
                            total += os.path.getsize(f)
                        except FileNotFoundError:
                            pass
                    limit = limit_gb * 1024 ** 3
                    while files and total > limit and len(files) > 1:
                        victim = files.pop(0)   # самый старый; новейший не трогаем
                        try:
                            sz = os.path.getsize(victim)
                            os.remove(victim)
                            total -= sz
                            self.log(f"Автоочистка: удалён {os.path.basename(victim)}")
                        except FileNotFoundError:
                            pass
            except Exception as e:
                self.log(f"Автоочистка: {e}")
            time.sleep(60)

    # ---------------- USB ----------------
    def _usb_session(self):
        dev = usb.core.find(idVendor=DJI_VID)
        if dev is None:
            self.goggles_connected = False
            return
        self.goggles_connected = True
        self.log(f"Очки найдены: {hex(dev.idVendor)}:{hex(dev.idProduct)}")

        ep_out = ep_in = intf = None
        try:
            dev.set_configuration()
            cfg_desc = dev.get_active_configuration()
            for i in cfg_desc:
                try:
                    if dev.is_kernel_driver_active(i.bInterfaceNumber):
                        dev.detach_kernel_driver(i.bInterfaceNumber)
                except (usb.core.USBError, NotImplementedError):
                    pass
                o = usb.util.find_descriptor(
                    i, custom_match=lambda e:
                    usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
                    and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK)
                n = usb.util.find_descriptor(
                    i, custom_match=lambda e:
                    usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
                    and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK)
                if o is not None and n is not None:
                    usb.util.claim_interface(dev, i.bInterfaceNumber)
                    ep_out, ep_in, intf = o, n, i.bInterfaceNumber
                    break
            if ep_out is None:
                self.log("Bulk endpoints не найдены.")
                return

            ep_out.write(MAGIC)
            self._start_player()
            self._start_rtsp()
            self._start_preview()
            if self.cfg.get("record_on_start"):
                self.start_record()

            last_rate_t = time.time()
            rate_bytes = 0
            while not self._stop.is_set():
                if self._restart_flag.is_set():
                    self._restart_flag.clear()
                    self.log("Применяю настройки: перезапуск потребителей.")
                    was_recording = self.record_proc is not None
                    self._stop_consumers()
                    self._start_player()
                    self._start_rtsp()
                    self._start_preview()
                    if was_recording:
                        self.start_record()
                self._revive_consumers()
                try:
                    data = ep_in.read(READ_SIZE, READ_TIMEOUT_MS)
                except usb.core.USBTimeoutError:
                    self.stream_active = False
                    self.bitrate_bps = 0
                    now = time.time()
                    if now - last_rate_t >= 1.0:
                        self.rate_history.append({"t": int(now), "mbps": 0})
                        last_rate_t = now
                    try:
                        ep_out.write(MAGIC)
                    except usb.core.USBError:
                        break
                    continue
                except usb.core.USBError as e:
                    self.log(f"USB: {e}")
                    break

                if data:
                    if not self.stream_active:
                        self.stream_active = True
                        self.log("Видеопоток пошёл.")
                        if self.cfg.get("record_on_start"):
                            self.start_record()
                    b = bytes(data)
                    self.bytes_total += len(b)
                    rate_bytes += len(b)
                    # хвост потока для скриншотов (~8 МБ)
                    self._tail.append(b)
                    self._tail_bytes += len(b)
                    while self._tail_bytes > 8 * 1024 * 1024 and len(self._tail) > 1:
                        self._tail_bytes -= len(self._tail.popleft())
                    now = time.time()
                    if now - last_rate_t >= 1.0:
                        self.bitrate_bps = int(rate_bytes * 8 / (now - last_rate_t))
                        self.rate_history.append(
                            {"t": int(now), "mbps": round(self.bitrate_bps / 1e6, 1)})
                        rate_bytes, last_rate_t = 0, now
                    self._feed(b)
        finally:
            self.stream_active = False
            self.goggles_connected = False
            self.bitrate_bps = 0
            self._stop_consumers()
            self._tail.clear()
            self._tail_bytes = 0
            try:
                if intf is not None:
                    usb.util.release_interface(dev, intf)
            except Exception:
                pass
            usb.util.dispose_resources(dev)
            self.log("USB-сессия завершена.")

    def run_forever(self):
        self.log("Ожидание очков DJI на USB...")
        while not self._stop.is_set():
            try:
                self._usb_session()
            except Exception as e:
                self.log(f"Ошибка сессии: {e}")
            time.sleep(1.5)

    def status(self):
        return {
            "goggles_connected": self.goggles_connected,
            "stream_active": self.stream_active,
            "bitrate_mbps": round(self.bitrate_bps / 1e6, 1),
            "total_mb": round(self.bytes_total / 1e6, 1),
            "recording": self.record_file is not None,
            "record_file": self.record_file,
            "rtsp": bool(self.cfg.get("rtsp_enabled")) and self.rtsp_proc is not None,
        }


# ----------------------------------------------------------------------------
# GPIO: физическая кнопка записи + светодиод статуса (опционально)
# ----------------------------------------------------------------------------

def setup_gpio(s):
    btn_pin = int(s.cfg.get("gpio_record_button") or 0)
    led_pin = int(s.cfg.get("gpio_record_led") or 0)
    if not btn_pin and not led_pin:
        return
    try:
        from gpiozero import LED, Button
    except ImportError:
        s.log("gpiozero не установлен (sudo apt install python3-gpiozero) — GPIO выключено.")
        return

    if btn_pin:
        btn = Button(btn_pin, pull_up=True, bounce_time=0.05)

        def toggle():
            if s.record_proc:
                s.stop_record()
            else:
                s.start_record()
        btn.when_pressed = toggle
        s._gpio_btn = btn                       # держим ссылку
        s.log(f"GPIO: кнопка записи на пине GPIO{btn_pin} (на GND).")

    if led_pin:
        led = LED(led_pin)
        s._gpio_led = led
        s.log(f"GPIO: светодиод статуса на пине GPIO{led_pin}.")

        def led_loop():
            state = False
            while not s._stop.is_set():
                if s.record_proc:               # запись — горит постоянно
                    led.on()
                elif s.stream_active:           # поток есть — мигает
                    state = not state
                    led.on() if state else led.off()
                else:                           # потока нет — погашен
                    led.off()
                time.sleep(0.5)
        threading.Thread(target=led_loop, daemon=True).start()


# ----------------------------------------------------------------------------
# Системная информация
# ----------------------------------------------------------------------------

def system_info(record_dir):
    info = {}
    try:
        info["cpu_temp"] = round(
            int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
    except Exception:
        info["cpu_temp"] = None
    try:
        info["load"] = round(os.getloadavg()[0], 2)
    except Exception:
        info["load"] = None
    try:
        du = shutil.disk_usage(record_dir if os.path.isdir(record_dir) else "/")
        info["disk_free_gb"] = round(du.free / 1024 ** 3, 1)
        info["disk_total_gb"] = round(du.total / 1024 ** 3, 1)
    except Exception:
        info["disk_free_gb"] = info["disk_total_gb"] = None
    try:
        up = float(open("/proc/uptime").read().split()[0])
        h, m = int(up // 3600), int(up % 3600 // 60)
        info["uptime"] = f"{h} ч {m} мин"
    except Exception:
        info["uptime"] = None
    return info


# ----------------------------------------------------------------------------
# Веб-интерфейс
# ----------------------------------------------------------------------------

streamer = Streamer()
app = Flask(__name__)

PAGE = """
<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>DJI → HDMI</title>
<style>
 body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:16px;max-width:760px;margin:auto}
 h1{font-size:1.3em} .card{background:#1c1c1e;border-radius:12px;padding:14px;margin:12px 0}
 .row{display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid #2a2a2c}
 .row:last-child{border:none}
 .ok{color:#4cd964}.bad{color:#ff453a}.warn{color:#ffd60a}.dim{color:#888}
 button{background:#0a84ff;color:#fff;border:none;border-radius:8px;padding:10px 16px;font-size:1em;margin:4px 4px 4px 0;cursor:pointer}
 button.red{background:#ff453a} button.gray{background:#3a3a3c} button.small{padding:4px 10px;font-size:.85em}
 select,input{background:#2c2c2e;color:#eee;border:1px solid #444;border-radius:6px;padding:6px;font-size:1em}
 label{display:flex;justify-content:space-between;align-items:center;padding:6px 0;gap:8px}
 pre{background:#000;border-radius:8px;padding:10px;font-size:.8em;max-height:220px;overflow:auto;white-space:pre-wrap}
 img.preview{width:100%;border-radius:8px;background:#000}
 table{width:100%;border-collapse:collapse;font-size:.9em}
 td,th{padding:6px 4px;border-bottom:1px solid #2a2a2c;text-align:left}
 a{color:#0a84ff;text-decoration:none} code{background:#000;padding:2px 6px;border-radius:6px}
</style></head><body>
<h1>🎥 DJI Goggles → HDMI</h1>

<div class=card id=status>Загрузка…</div>

<div class=card>
 <b>Управление</b><br>
 <button onclick="api('/api/record/start')">⏺ Начать запись</button>
 <button class=red onclick="api('/api/record/stop')">⏹ Остановить запись</button>
 <button class=gray onclick="snap()">📸 Скриншот</button>
 <button class=gray onclick="api('/api/restart')">🔄 Перезапустить вывод</button>
</div>

<div class=card><b>Качество линка</b> <span class=dim>(битрейт, Мбит/с, ~5 мин)</span><br><br>
 <canvas id=graph width=700 height=120 style="width:100%;background:#000;border-radius:8px"></canvas>
</div>

{% if cfg.rtsp_enabled %}
<div class=card><b>RTSP для зрителей</b><br><br>
 Открыть в VLC / OBS:<br>
 <code>rtsp://{{host_ip}}:{{cfg.rtsp_public_port}}/dji</code>
 <p class=dim>Требуется запущенный MediaMTX на Pi (см. README).</p>
</div>
{% endif %}

{% if cfg.preview %}
<div class=card><b>Превью</b><br><br>
 <img class=preview src="/preview.mjpg" alt="нет потока">
</div>
{% endif %}

<div class=card><b>Записи</b> <span class=dim id=diskline></span>
 <table><thead><tr><th>Файл</th><th>Размер</th><th></th></tr></thead>
 <tbody id=recs><tr><td colspan=3 class=dim>загрузка…</td></tr></tbody></table>
</div>

<div class=card><b>Система</b>
 <div id=sysinfo class=dim>…</div><br>
 <button class=gray onclick="power('reboot')">🔄 Перезагрузить Pi</button>
 <button class=red onclick="power('poweroff')">⏻ Выключить Pi</button>
</div>

<div class=card><b>Настройки</b>
 <form method=post action="/settings">
  <label>Вывод на HDMI
   <select name=player>
    <option value=gst {{'selected' if cfg.player=='gst'}}>GStreamer (мин. задержка)</option>
    <option value=ffplay {{'selected' if cfg.player=='ffplay'}}>ffplay</option>
    <option value=off {{'selected' if cfg.player=='off'}}>выключен</option>
   </select></label>
  <label>RTSP-рестрим в сеть
   <input type=checkbox name=rtsp_enabled {{'checked' if cfg.rtsp_enabled}}></label>
  <label>Превью в браузере (нагружает CPU)
   <input type=checkbox name=preview {{'checked' if cfg.preview}}></label>
  <label>FPS превью
   <input type=number name=preview_fps value="{{cfg.preview_fps}}" min=1 max=30 style="width:70px"></label>
  <label>Автозапись при появлении потока
   <input type=checkbox name=record_on_start {{'checked' if cfg.record_on_start}}></label>
  <label>Сегмент записи, мин (0 — один файл)
   <input type=number name=record_segment_min value="{{cfg.record_segment_min}}" min=0 max=60 style="width:70px"></label>
  <label>Лимит места под записи, ГБ (0 — без лимита)
   <input type=number name=record_max_gb value="{{cfg.record_max_gb}}" min=0 step=0.5 style="width:80px"></label>
  <label>Папка записей
   <input type=text name=record_dir value="{{cfg.record_dir}}" style="width:60%"></label>
  <label>Пароль веб-интерфейса (пусто — без пароля)
   <input type=text name=web_password value="{{cfg.web_password}}" style="width:40%" autocomplete=off></label>
  <br><button type=submit>💾 Сохранить и применить</button>
 </form>
</div>

<div class=card><b>Лог</b><pre id=log></pre></div>

<script>
async function refresh(){
 try{
  const s = await (await fetch('/api/status')).json();
  const y=(v,t,f)=>v?`<span class=ok>${t}</span>`:`<span class=bad>${f}</span>`;
  document.getElementById('status').innerHTML =
   `<div class=row><span>Очки (USB)</span>${y(s.goggles_connected,'подключены','нет')}</div>`+
   `<div class=row><span>Видеопоток</span>${y(s.stream_active,'идёт','нет')}</div>`+
   `<div class=row><span>Битрейт</span><span>${s.bitrate_mbps} Мбит/с</span></div>`+
   `<div class=row><span>RTSP</span>${s.rtsp?'<span class=ok>вещает</span>':'<span class=dim>выкл/нет сервера</span>'}</div>`+
   `<div class=row><span>Запись</span>${s.recording?`<span class=warn>⏺ ${s.record_file}</span>`:'<span class=dim>нет</span>'}</div>`;
  const l = await (await fetch('/api/log')).text();
  const pre=document.getElementById('log'); pre.textContent=l; pre.scrollTop=pre.scrollHeight;
 }catch(e){}
}
function esc(s){const d=document.createElement('div');d.appendChild(document.createTextNode(s));return d.innerHTML;}
async function refreshRecs(){
 try{
  const r = await (await fetch('/api/records')).json();
  document.getElementById('recs').innerHTML = r.files.length ?
   r.files.map(f=>`<tr><td>${esc(f.name)}</td><td>${f.size_mb} МБ</td>`+
    `<td><a href="/records/download/${encodeURIComponent(f.name)}">⬇</a> `+
    `<button class="red small" data-name="${esc(f.name)}">✕</button></td></tr>`).join('')
   : '<tr><td colspan=3 class=dim>пока нет</td></tr>';
  document.getElementById('diskline').textContent =
    ` — свободно ${r.disk_free_gb} ГБ из ${r.disk_total_gb}`;
  document.getElementById('recs').querySelectorAll('button[data-name]').forEach(btn=>{
   btn.onclick=()=>delRec(btn.dataset.name);
  });
 }catch(e){}
}
async function refreshSys(){
 try{
  const s = await (await fetch('/api/system')).json();
  document.getElementById('sysinfo').innerHTML =
   `CPU: ${s.cpu_temp!=null?s.cpu_temp+' °C':'—'} · нагрузка: ${s.load??'—'} · `+
   `аптайм: ${s.uptime??'—'}`;
 }catch(e){}
}
async function api(u){ await fetch(u,{method:'POST'}); refresh(); refreshRecs(); }
async function delRec(n){
 if(!confirm('Удалить '+n+'?')) return;
 await fetch('/api/records/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})});
 refreshRecs();
}
async function power(a){
 if(!confirm(a==='reboot'?'Перезагрузить Raspberry Pi?':'Выключить Raspberry Pi?')) return;
 await fetch('/api/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:a})});
}
async function snap(){
 const r = await (await fetch('/api/snapshot',{method:'POST'})).json();
 if(r.ok){ refreshRecs(); } else { alert('Нет потока — скриншот не сделан'); }
}
async function drawGraph(){
 try{
  const d = await (await fetch('/api/bitrate')).json();
  const cv=document.getElementById('graph'), ctx=cv.getContext('2d');
  ctx.clearRect(0,0,cv.width,cv.height);
  if(!d.length) return;
  const max=Math.max(10, ...d.map(p=>p.mbps));
  // сетка
  ctx.strokeStyle='#222'; ctx.fillStyle='#666'; ctx.font='10px sans-serif';
  for(let g=0; g<=max; g+=Math.ceil(max/4)){
   const y=cv.height-4-(g/max)*(cv.height-14);
   ctx.beginPath(); ctx.moveTo(0,y); ctx.lineTo(cv.width,y); ctx.stroke();
   ctx.fillText(g+' ', 2, y-2);
  }
  // линия
  ctx.strokeStyle='#0a84ff'; ctx.lineWidth=1.5; ctx.beginPath();
  d.forEach((p,i)=>{
   const x=i/(d.length-1||1)*cv.width;
   const y=cv.height-4-(p.mbps/max)*(cv.height-14);
   i?ctx.lineTo(x,y):ctx.moveTo(x,y);
  });
  ctx.stroke();
  // провалы (нулевой битрейт) подсвечиваем красным по низу
  ctx.fillStyle='rgba(255,69,58,.8)';
  d.forEach((p,i)=>{
   if(p.mbps===0){ ctx.fillRect(i/(d.length-1||1)*cv.width-1, cv.height-4, 2, 4); }
  });
 }catch(e){}
}
setInterval(refresh,2000); setInterval(refreshRecs,10000); setInterval(refreshSys,10000);
setInterval(drawGraph,2000);
refresh(); refreshRecs(); refreshSys(); drawGraph();
</script>
</body></html>
"""


@app.before_request
def check_auth():
    pw = streamer.cfg.get("web_password") or ""
    if not pw:
        return
    a = request.authorization
    if not a or not hmac.compare_digest(a.password, pw):
        return Response("Требуется пароль", 401,
                        {"WWW-Authenticate": 'Basic realm="dji"'})


@app.route("/")
def index():
    host_ip = request.host.split(":")[0]
    return render_template_string(PAGE, cfg=streamer.cfg, host_ip=host_ip)


@app.route("/api/bitrate")
def api_bitrate():
    return jsonify(list(streamer.rate_history))


@app.route("/api/snapshot", methods=["POST"])
def api_snapshot():
    name = streamer.snapshot()
    return jsonify({"ok": name is not None, "name": name})


@app.route("/settings", methods=["POST"])
def settings():
    c = streamer.cfg
    c["player"] = request.form.get("player", "gst")
    c["rtsp_enabled"] = "rtsp_enabled" in request.form
    c["preview"] = "preview" in request.form
    c["record_on_start"] = "record_on_start" in request.form
    c["preview_fps"] = max(1, min(30, int(request.form.get("preview_fps", 10))))
    c["record_segment_min"] = max(0, min(60, int(request.form.get("record_segment_min", 5))))
    c["record_max_gb"] = max(0.0, float(request.form.get("record_max_gb", 0) or 0))
    c["record_dir"] = request.form.get("record_dir", c["record_dir"]).strip() or c["record_dir"]
    c["web_password"] = request.form.get("web_password", "").strip()
    save_config(c)
    streamer.log("Настройки сохранены.")
    streamer.restart_stream()
    return redirect("/")


@app.route("/api/status")
def api_status():
    return jsonify(streamer.status())


@app.route("/api/log")
def api_log():
    return "\n".join(streamer.logbuf), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/api/system")
def api_system():
    return jsonify(system_info(streamer.cfg["record_dir"]))


@app.route("/api/power", methods=["POST"])
def api_power():
    action = (request.get_json(silent=True) or {}).get("action")
    if action not in ("reboot", "poweroff"):
        abort(400)
    streamer.log(f"Команда системе: {action}")
    subprocess.Popen(["systemctl", action])
    return "ok"


# ---------- записи ----------

def _records_dir():
    return os.path.realpath(streamer.cfg["record_dir"])


def _safe_record_path(name):
    d = _records_dir()
    p = os.path.realpath(os.path.join(d, name))
    if os.path.dirname(p) != d or not (p.endswith(".mp4") or p.endswith(".jpg")):
        abort(400)
    return p


@app.route("/api/records")
def api_records():
    d = _records_dir()
    files = []
    if os.path.isdir(d):
        for f in os.listdir(d):
            if not (f.endswith(".mp4") or f.endswith(".jpg")):
                continue
            p = os.path.join(d, f)
            st = os.stat(p)
            files.append({"name": f,
                          "size_mb": round(st.st_size / 1e6, 1),
                          "mtime": st.st_mtime})
        files.sort(key=lambda x: x["mtime"], reverse=True)
    sysi = system_info(d)
    return jsonify({"files": files[:50],
                    "disk_free_gb": sysi["disk_free_gb"],
                    "disk_total_gb": sysi["disk_total_gb"]})


@app.route("/records/download/<path:name>")
def rec_download(name):
    p = _safe_record_path(name)
    if not os.path.isfile(p):
        abort(404)
    return send_file(p, as_attachment=True)


@app.route("/api/records/delete", methods=["POST"])
def rec_delete():
    name = (request.get_json(silent=True) or {}).get("name", "")
    p = _safe_record_path(name)
    if os.path.isfile(p):
        os.remove(p)
        streamer.log(f"Удалена запись: {name}")
    return "ok"


@app.route("/api/record/start", methods=["POST"])
def api_rec_start():
    streamer.start_record()
    return "ok"


@app.route("/api/record/stop", methods=["POST"])
def api_rec_stop():
    streamer.stop_record()
    return "ok"


@app.route("/api/restart", methods=["POST"])
def api_restart():
    streamer.restart_stream()
    return "ok"


@app.route("/preview.mjpg")
def preview():
    def gen():
        try:
            while True:
                frame = streamer.preview_frame
                if frame:
                    yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n")
                time.sleep(1.0 / max(1, streamer.cfg.get("preview_fps", 10)))
        except GeneratorExit:
            pass
    return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")


def main():
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    threading.Thread(target=streamer.run_forever, daemon=True).start()
    threading.Thread(target=streamer.cleanup_loop, daemon=True).start()
    setup_gpio(streamer)
    port = int(streamer.cfg.get("web_port", 8080))
    streamer.log(f"Веб-интерфейс: http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, threaded=True)


if __name__ == "__main__":
    main()
