#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dji_hdmi.py — вывод живого видео с DJI Goggles 2 / Integra (O3/O4)
на HDMI Raspberry Pi.

Принцип работы:
  1. Очки подключаются к Pi по USB-C (очки включены и получают видео с юнита).
  2. Скрипт находит USB-устройство DJI (VID 0x2CA3), отправляет в bulk-endpoint
     "магию" b"RMVT" — после этого очки начинают лить сырой H.264/H.265
     (Annex-B) в bulk IN endpoint.
  3. Поток по конвейеру уходит в плеер (ffplay или GStreamer) на весь экран.

Зависимости:
  sudo apt install python3-usb ffmpeg
  (опционально, для минимальной задержки без рабочего стола:
   sudo apt install gstreamer1.0-tools gstreamer1.0-plugins-good \
                    gstreamer1.0-plugins-bad gstreamer1.0-libav)

Запуск:
  sudo python3 dji_hdmi.py            # плеер ffplay (по умолчанию)
  sudo python3 dji_hdmi.py --gst      # GStreamer + kmssink (мин. задержка,
                                      #  запускать из консоли, не из X)
  sudo python3 dji_hdmi.py --stdout   # просто лить поток в stdout
                                      #  (для своих конвейеров)
"""

import argparse
import os
import signal
import subprocess
import sys
import time

import usb.core
import usb.util

DJI_VID = 0x2CA3          # DJI
MAGIC = b"RMVT"           # команда включения liveview-потока
READ_SIZE = 512 * 1024    # размер чтения bulk
READ_TIMEOUT_MS = 1000


def log(msg):
    print(f"[dji_hdmi] {msg}", file=sys.stderr, flush=True)


def find_goggles():
    """Ищем любое устройство DJI на шине."""
    return usb.core.find(idVendor=DJI_VID)


def get_bulk_endpoints(dev):
    """Находим пару bulk OUT / bulk IN endpoints."""
    dev.set_configuration()
    cfg = dev.get_active_configuration()
    ep_out = ep_in = None
    claimed_intf = None
    for intf in cfg:
        # отцепляем драйвер ядра, если он занял интерфейс
        try:
            if dev.is_kernel_driver_active(intf.bInterfaceNumber):
                dev.detach_kernel_driver(intf.bInterfaceNumber)
        except (usb.core.USBError, NotImplementedError):
            pass
        o = usb.util.find_descriptor(
            intf,
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
            == usb.util.ENDPOINT_OUT
            and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK,
        )
        i = usb.util.find_descriptor(
            intf,
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
            == usb.util.ENDPOINT_IN
            and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK,
        )
        if o is not None and i is not None:
            usb.util.claim_interface(dev, intf.bInterfaceNumber)
            ep_out, ep_in = o, i
            claimed_intf = intf.bInterfaceNumber
            break
    return ep_out, ep_in, claimed_intf


def build_player(mode):
    """Возвращает argv плеера, читающего видеопоток из stdin."""
    if mode == "gst":
        # Минимальная задержка. Работает из чистой консоли (KMS/DRM).
        # decodebin сам разберётся, H.264 там или H.265.
        return [
            "gst-launch-1.0", "-q",
            "fdsrc", "fd=0", "!",
            "decodebin", "!",
            "videoconvert", "!",
            "kmssink", "sync=false",
        ]
    # ffplay: универсально, работает и на рабочем столе
    return [
        "ffplay",
        "-loglevel", "warning",
        "-fflags", "nobuffer",
        "-flags", "low_delay",
        "-probesize", "65536",
        "-analyzeduration", "0",
        "-framedrop",
        "-fs",                 # на весь экран
        "-i", "pipe:0",
    ]


def stream_once(player_cmd, stdout_mode):
    """Одна сессия: найти очки, включить поток, гнать данные в плеер."""
    dev = find_goggles()
    if dev is None:
        return False

    log(f"Найдены очки DJI: {hex(dev.idVendor)}:{hex(dev.idProduct)}")
    ep_out, ep_in, intf = get_bulk_endpoints(dev)
    if ep_out is None or ep_in is None:
        log("Не нашёл bulk endpoints — переподключите очки.")
        usb.util.dispose_resources(dev)
        return False

    try:
        ep_out.write(MAGIC)
        log("Команда запуска потока отправлена (RMVT).")
    except usb.core.USBError as e:
        log(f"Ошибка записи magic: {e}")
        usb.util.dispose_resources(dev)
        return False

    if stdout_mode:
        sink = sys.stdout.buffer
        player = None
    else:
        player = subprocess.Popen(player_cmd, stdin=subprocess.PIPE)
        sink = player.stdin

    got_data = False
    try:
        while True:
            try:
                data = ep_in.read(READ_SIZE, READ_TIMEOUT_MS)
            except usb.core.USBTimeoutError:
                # Нет данных: очки без сигнала или экран очков спит.
                # Периодически повторяем magic — безвредно.
                try:
                    ep_out.write(MAGIC)
                except usb.core.USBError:
                    break
                continue
            except usb.core.USBError as e:
                log(f"USB ошибка чтения: {e}")
                break

            if data:
                if not got_data:
                    log("Видеопоток пошёл.")
                    got_data = True
                try:
                    sink.write(bytes(data))
                    sink.flush()
                except (BrokenPipeError, ValueError):
                    log("Плеер закрылся.")
                    break
    finally:
        if player is not None:
            try:
                player.stdin.close()
            except Exception:
                pass
            player.terminate()
        try:
            usb.util.release_interface(dev, intf)
        except Exception:
            pass
        usb.util.dispose_resources(dev)
    return got_data


def main():
    ap = argparse.ArgumentParser(description="DJI Goggles USB liveview -> HDMI")
    ap.add_argument("--gst", action="store_true",
                    help="использовать GStreamer/kmssink (мин. задержка)")
    ap.add_argument("--stdout", action="store_true",
                    help="лить сырой поток в stdout вместо плеера")
    args = ap.parse_args()

    if os.geteuid() != 0 and not args.stdout:
        log("Совет: запускайте под sudo (или настройте udev-правило).")

    player_cmd = build_player("gst" if args.gst else "ffplay")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    log("Ожидание очков DJI на USB... (Ctrl+C — выход)")
    while True:
        try:
            ok = stream_once(player_cmd, args.stdout)
        except KeyboardInterrupt:
            log("Выход.")
            return
        except usb.core.USBError as e:
            log(f"USB ошибка: {e}")
            ok = False
        # Очки отключили/поток оборвался — ждём и пробуем снова
        time.sleep(2 if ok else 1)


if __name__ == "__main__":
    main()
