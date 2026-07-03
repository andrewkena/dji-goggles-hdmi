# DJI Goggles 2 / Integra → Raspberry Pi → HDMI

> Есть две версии: простая (`dji_hdmi.py`, только HDMI) и с веб-интерфейсом
> (`dji_web.py`, настройки/запись/превью через браузер) — см. раздел
> «Веб-версия» ниже. Достаточно установить одну из них.

Чистое живое видео с DJI O3/O4 через очки Integra на HDMI-выход Raspberry Pi.
Без грабберов: очки сами отдают H.264/H.265 по USB после «магической» команды
(тот же механизм, что использует voc-poc от сообщества fpv.wtf).

## Что нужно

- Raspberry Pi 4 или 5 (Pi 4 предпочтительнее для H.265 — есть аппаратный декодер)
- Raspberry Pi OS (Lite достаточно, рабочий стол не обязателен)
- Кабель USB-C ↔ USB-A (или C-C) от очков к Pi
- Очки включены и получают видео с воздушного юнита

## Установка

```bash
sudo apt update
sudo apt install -y python3-usb ffmpeg \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-libav

sudo mkdir -p /opt/dji
sudo cp dji_hdmi.py /opt/dji/
sudo chmod +x /opt/dji/dji_hdmi.py
```

## Проверка вручную

Подключите очки (включённые), затем:

```bash
lsusb | grep 2ca3          # должно появиться устройство DJI
sudo python3 /opt/dji/dji_hdmi.py          # вариант с ffplay
# или из чистой консоли (без рабочего стола) — минимальная задержка:
sudo python3 /opt/dji/dji_hdmi.py --gst
```

Через 1–2 секунды на HDMI появится видео. Ctrl+C — выход.

## Автозапуск при включении Pi

```bash
sudo cp dji-hdmi.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dji-hdmi.service
journalctl -u dji-hdmi -f     # смотреть логи
```

Сервис ждёт очки: можно втыкать/вытыкать USB в любой момент,
поток поднимется сам.

## Запуск без sudo (опционально)

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2ca3", MODE="0666"' | \
  sudo tee /etc/udev/rules.d/99-dji-goggles.rules
sudo udevadm control --reload && sudo udevadm trigger
```

## Заметки и решение проблем

- **Кодек.** В зависимости от настроек линка поток может быть H.264 или
  H.265 — и ffplay, и `decodebin` в GStreamer определяют его сами.
- **Задержка.** Режим `--gst` с `kmssink sync=false` из консоли даёт
  наименьшую задержку (~50–100 мс поверх задержки линка). ffplay чуть
  медленнее, зато работает и на рабочем столе.
- **Нет потока, но устройство видно.** Убедитесь, что очки не в меню и
  экран очков активен (датчик приближения: наденьте очки или заклейте
  датчик). Скрипт периодически повторяет команду запуска сам.
- **Pi 5 и H.264.** У Pi 5 нет аппаратного H.264-декодера, но CPU легко
  тянет его программно. H.265 декодируется аппаратно на Pi 4 и Pi 5.
- **Запись вместо/вместе с показом.** Сырой поток можно сохранять:
  `sudo python3 /opt/dji/dji_hdmi.py --stdout > flight.h265`
  (потом упаковать: `ffmpeg -i flight.h265 -c copy flight.mp4`).

---

## Веб-версия (dji_web.py)

Тот же вывод на HDMI, плюс веб-интерфейс на порту **8080**:
статус (очки/поток/битрейт), настройки, запись полётов одной кнопкой,
превью потока в браузере, лог.

### Установка

```bash
sudo apt install -y python3-usb python3-flask ffmpeg \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-libav

sudo mkdir -p /opt/dji
sudo cp dji_web.py /opt/dji/

# проверка вручную
sudo python3 /opt/dji/dji_web.py
# затем в браузере: http://<IP-адрес-Pi>:8080

# автозапуск
sudo cp dji-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dji-web.service
```

### Что умеет веб-интерфейс

- **Статус**: очки подключены/нет, идёт ли поток, битрейт, принятый объём.
- **Запись**: кнопки ⏺/⏹ — сырой поток пакуется в .mp4 без перекодирования
  (`ffmpeg -c copy`), т.е. без нагрузки и без потери качества. Есть режим
  «автозапись при появлении потока» — удобно как чёрный ящик полётов.
- **Настройки** (хранятся в `/opt/dji/config.json`):
  вывод на HDMI (GStreamer / ffplay / выключен), превью, FPS превью,
  папка записей, автозапись. Применяются кнопкой без перезагрузки.
- **Превью в браузере**: MJPEG-поток (низкий FPS, уменьшенное разрешение).
  Внимание: это отдельное декодирование+кодирование на CPU — на Pi 4 при
  10 fps / 640 px это ~30–50% одного ядра. Для полёта лучше выключать.
- **Лог** последних событий прямо на странице.

### Замечания

- Порт можно поменять в `config.json` (`web_port`).
- Интерфейс открыт без пароля — держите Pi в своей локальной сети
  (для FPV-поля удобно поднять на Pi точку доступа Wi-Fi).
- Записи складываются в `/opt/dji/records`, забираются по `scp`
  или любым файловым менеджером.

---

## Новое в веб-версии: RTSP, менеджер записей, системная панель

### RTSP-рестрим (просмотр по сети)

Поток раздаётся **без перекодирования** — нагрузка на Pi минимальна.
Нужен RTSP-сервер MediaMTX (один бинарник, без зависимостей):

```bash
# на Pi 4/5 (64-бит ОС):
cd /opt
sudo mkdir mediamtx && cd mediamtx
# скачайте свежий релиз mediamtx_vX.Y.Z_linux_arm64.tar.gz со страницы
# https://github.com/bluenviron/mediamtx/releases  и распакуйте:
sudo tar xzf mediamtx_*_linux_arm64.tar.gz

# автозапуск
sudo tee /etc/systemd/system/mediamtx.service > /dev/null << 'UNIT'
[Unit]
Description=MediaMTX RTSP server
After=network.target
[Service]
ExecStart=/opt/mediamtx/mediamtx /opt/mediamtx/mediamtx.yml
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now mediamtx
```

Дальше в веб-интерфейсе включите галочку «RTSP-рестрим» — на странице
появится ссылка вида `rtsp://<IP-Pi>:8554/dji`. Открывается в VLC
(Медиа → Открыть URL), в OBS (источник «Медиа», снять галку «Локальный
файл») и почти в любом плеере. Если MediaMTX запустили позже — пуш
поднимется сам в течение ~5 секунд.

Для минимальной задержки в VLC: Инструменты → Настройки → показать все →
Ввод/кодеки → «Кэш сети» = 100–200 мс.

### Менеджер записей

- Список файлов с размерами, кнопки **скачать** и **удалить** прямо
  в браузере, индикатор свободного места на карте.
- **Сегменты**: запись режется на куски по N минут (`-c copy`, стыки
  без потерь кадров) — сбой питания портит максимум последний сегмент,
  а не весь полёт. 0 = писать одним файлом.
- **Автоочистка**: задайте лимит в ГБ — самые старые записи удаляются
  автоматически, как в видеорегистраторе. Текущая запись не трогается.

### Системная панель

Температура CPU, средняя нагрузка, аптайм, свободное место — и кнопки
**перезагрузки/выключения** Pi из браузера (с подтверждением). Полезно
корректно гасить Pi на поле, не выдёргивая питание.

### Прочее

- mDNS: `sudo apt install avahi-daemon` — и веб откроется по адресу
  `http://raspberrypi.local:8080` без знания IP.
- Все новые настройки (RTSP, сегменты, лимит места) — на той же странице,
  применяются без перезапуска сервиса.
