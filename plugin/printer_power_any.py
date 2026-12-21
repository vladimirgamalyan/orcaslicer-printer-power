# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Printer Power"
# description = "A strip under the 3D view to switch a Klipper printer on and off: turns on its Shelly Gen2+ smart plug, powers the printer off safely (the nozzle cools down, the system shuts down, then the plug cuts power), can power it off after the print, and shows whether it is booting, ready or printing. Requires a Shelly Gen2+ plug (RPC API, no password), Klipper with Moonraker on the LAN, and the plugin's power-off macros and service installed on the printer."
# version = "0.7.0"
# ///
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vladimir Gamalyan
# https://github.com/vladimirgamalyan/orcaslicer-printer-power
"""Printer Power: питание принтера и его готовность в OrcaSlicer.

Плагин типа script. При загрузке он открывает узкую панель под 3D-видом:

* состояние розетки принтера (Shelly Gen2+, напрямую по её RPC API), мощность и кнопка;
* связь с принтером через Moonraker: «Загружается… 0:25» с мигающим индикатором, пока плата
  грузится после включения, затем «Готов к печати», «Печатает · 63 %» или ошибка Klipper;
* галка «Выключить после печати» (макрос AUTO_OFF на принтере).

Настройки - во вкладке Config плагина (JSON, ключи в DEFAULTS). Обязателен только plug_url -
адрес розетки, например {"plug_url": "http://192.168.1.50",
"moonraker_url": "http://192.168.1.60:7125"}. Пока plug_url пуст, панель просит его указать
и никуда не обращается. moonraker_url = "" - принтер не опрашивается, кнопка только включает
и выключает розетку. Новые настройки применяются кнопкой Run или после перезагрузки плагина.

Розетку плагин включает сам, а выключает принтер. Безопасное выключение живёт на принтере
(комплект в папке printer/ репозитория): макросы POWER_OFF_SAFE, POWER_OFF_CANCEL, AUTO_OFF
из power.cfg остужают сопло и выключают систему, а служба printer-plug-off при выключении
системы (не при перезагрузке) ставит розетке таймер. Поэтому выключение после печати
работает без компьютера, а без розетки (принтер включён в стену) принтер просто выключает
систему. Плагин читает только переменные макросов (gcode_macro AUTO_OFF.enabled,
gcode_macro _POWER_OFF.state и max_temp); текст ошибок Klipper показывает как есть.

Что делает кнопка (action в состоянии панели):

* on - включить розетку;
* safe_off - POWER_OFF_SAFE на принтере (Klipper готов, макросы есть, печати нет);
* cancel_off - во время печати: CANCEL_PRINT, затем POWER_OFF_SAFE (остывание и выключение);
* cancel - POWER_OFF_CANCEL, пока сопло остывает;
* off_now - без остывания: если Moonraker отвечает, система выключается через
  /machine/shutdown, а питание снимет служба на принтере; если принтер не отвечает,
  розетка выключается сразу. Так бывает при ошибке Klipper, без макросов или без связи;
* retry - снова спросить разрешение OrcaSlicer на доступ к сети (см. ниже).

Перед выключением плагин спрашивает подтверждение (настройка confirm_off); текст вопроса
зависит от того, как именно выключится принтер.

Права на сеть. Адреса розетки и принтера известны только из настроек, а заранее запросить
права (orca.request_permissions) можно лишь при загрузке модуля, когда настроек ещё нет.
Поэтому перед первым запросом к узлу Worker сам вызывает аудит urllib.Request с адресом
вида scheme://host (ensure_network_permission): если права уже есть, ничего не происходит;
если нет, OrcaSlicer показывает вопрос, а на «Да» запоминает доступ ко всему узлу. Пока
ответа нет, панель ждёт и предлагает кнопку «Повторить»: сама она узел не дёргает, иначе
OrcaSlicer показал бы вопрос снова.

Тексты панели - на английском, русском, немецком, испанском, французском, португальском
(бразильском) и китайском (упрощённом и традиционном), по языку интерфейса OrcaSlicer
(orca.host.app_info()["language"]); для остальных языков - английский. Настройка language
("auto" или код языка: en, ru, de, es, fr, pt_BR, zh_CN, zh_TW) позволяет выбрать язык
вручную. Все строки - в словаре MESSAGES.

Если панель закрыли, её снова открывает кнопка Run в окне Plugins.

Запросы идут в фоновом потоке: если розетка или принтер не отвечают, интерфейс не замирает.
Логика без `orca` (настройки, HTTP-клиенты, текст панели) проверяется тестами в
tests/test_printer_power.py.
"""

from __future__ import annotations

import errno
import functools
import json
import queue
import socket
import string
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

try:
    import orca
except ModuleNotFoundError:  # вне OrcaSlicer: тесты
    orca = None

CAPABILITY_NAME = "Printer Power"
PLUGIN_KEY = "printer_power_any"  # ключ локального плагина = имя файла без .py
PLUG_TIMEOUT_S = 3.0
PRINTER_TIMEOUT_S = 2.0  # выключенная плата не отвечает: ждать дольше незачем
GCODE_TIMEOUT_S = 15.0  # во время печати команда ждёт своей очереди в Klipper
CANCEL_TIMEOUT_S = 60.0  # CANCEL_PRINT ждёт, пока доедут движения печати и голова уедет вверх
SETTLE_S = 1.0  # пауза после команды, чтобы следующий опрос увидел её результат
FAST_POLL_S = 2.0  # опрос, пока принтер грузится, остывает, выключается или идёт команда
# Столько секунд после того, как принтер в последний раз был виден остывающим или выключающим
# систему, его молчание и «Klipper не готов» значат, что система выключается, а не ошибку.
SHUTDOWN_WAIT_S = 60.0
# Таймер розетки короче этого показывается отсчётом вместо состояния принтера: питание вот-вот
# пропадёт. Более долгий (свой Auto OFF у розетки) - припиской со временем отключения.
PLUG_TIMER_SHOW_S = 300.0
MESSAGE_MAX = 120  # длина сообщения Klipper на панели
SWITCH_ID = 0  # выход реле Shelly

DEFAULTS = {
    "plug_url": "",  # обязателен: адрес розетки Shelly Gen2+, например http://192.168.1.50
    "moonraker_url": "",  # например http://192.168.1.60:7125; "" - не опрашивать принтер
    "poll_seconds": 5.0,
    "boot_timeout_s": 180.0,  # дольше этого «Загружается…» сменяется на «Нет связи»
    "confirm_off": True,
    "dock": "bottom",  # left, right, bottom, float
    "panel_height": 64,  # внизу; сбоку и в отдельном окне - не меньше SIDE_PANEL_HEIGHT
    "language": "auto",  # auto - как в OrcaSlicer; или en, ru, de, es, fr, pt_BR, zh_CN, zh_TW
}
DOCK_POSITIONS = ("left", "right", "bottom", "float")
SIDE_PANEL_HEIGHT = 140  # в узкой панели состояние, подробности и кнопка идут строками
ACTIONS = ("on", "safe_off", "cancel_off", "cancel", "off_now", "retry")
SETUP_EXAMPLE = '{"plug_url": "http://192.168.1.50", "moonraker_url": "http://192.168.1.60:7125"}'


# ---------------------------------------------------------------------------
# Локализация

MESSAGES = {
    "en": {
        "panel_title": "Printer power",
        "panel_opened": "The Printer power panel is open.",
        "connecting": "Connecting…",
        "printer_off": "Printer is off",
        "printer_on": "Printer is on",
        "turn_on": "Turn on",
        "turn_off": "Turn off",
        "cancel": "Cancel",
        "retry": "Retry",
        "setup_needed": "Set the plug address (plug_url)",
        "setup_hint": "Plugins → Printer Power → Config, as JSON: {example}. moonraker_url is "
                      "optional. Then press Run or restart OrcaSlicer.",
        "permission_needed": "Waiting for network permission: {hosts}",
        "permission_hint": "Answer Yes in OrcaSlicer's permission dialog (or allow it in "
                           "Plugins → Permissions), then press Retry.",
        "turning_on": "Turning on…",
        "turning_off": "Turning off…",
        "cancelling": "Cancelling…",
        "booting": "Booting…",
        "klipper_starting": "Klipper is starting…",
        "klipper_not_ready": "Klipper is not ready ({state})",
        "klipper_error": "Klipper error",
        "klipper_error_message": "Klipper error: {message}",
        "ready": "Ready to print",
        "printing": "Printing{percent}",
        "paused": "Paused{percent}",
        "cooling": "Cooling down before power-off · nozzle {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "Shutting down…",
        "shutdown_failed": "The system did not shut down",
        "shutdown_failed_hint": "check that Moonraker may shut the system down; RESTART in "
                                "the console resets the power-off",
        "no_status": "No data from the printer",
        "plug_timer": "the plug switches off at {time}",
        "power_off_in": "Power off in",
        "auto_off": "Power off after print",
        "no_printer": "No connection to the printer",
        "no_data": "No data",
        "plug_off_printer_answers": "the plug is off, but the printer responds",
        "confirm_safe_off": "Turn the printer off?\n\n"
                            "The nozzle cools below {limit} °C, then the printer shuts its "
                            "system down. {after}",
        "confirm_cancel_off": "A print is in progress. Cancel it and turn the printer "
                              "off?\n\nThe nozzle cools below {limit} °C, then the printer "
                              "shuts its system down. {after}",
        "confirm_off_printing": "A print is in progress. Abort it and turn the printer off?\n\n"
                                "The system shuts down now, the nozzle may still be hot. {after}",
        "confirm_off_no_cooling": "The printer cannot cool the nozzle by itself now. Shut its "
                                  "system down now?\n\n{after}",
        "after_plug": "Then the plug cuts power.",
        "after_no_plug": "The plug does not respond or is off, so power stays on: switch it "
                         "off by hand.",
        "confirm_off_unreachable": "The printer does not respond. Cut its power now?",
        "confirm_off_plain": "Turn off the printer's power?",
        "stale": "no updates since {time}",
        "updated": "Updated at {time}",
        "plugin_error": "Plugin error: {error}",
        "command_failed": "command failed: {error}",
        "plug_http": "the plug returned {code}",
        "plug_unreachable": "the plug does not respond: {reason}",
        "plug_not_json": "the plug sent something other than JSON",
        "plug_bad_answer": "unexpected answer from the plug",
        "printer_http": "Moonraker returned {code}",
        "printer_unreachable": "the printer does not respond: {reason}",
        "printer_not_json": "Moonraker sent something other than JSON",
        "printer_bad_answer": "unexpected answer from Moonraker",
        "reason_timeout": "timed out",
        "reason_refused": "connection refused",
        "reason_unreachable": "host is unreachable",
        "reason_dns": "name not resolved",
        "reason_permission": "OrcaSlicer did not allow network access",
        "watts": "W",
        "decimal": ".",
        "percent": " · {value}%",
    },
    "ru": {
        "panel_title": "Питание принтера",
        "panel_opened": "Панель «Питание принтера» открыта.",
        "connecting": "Подключаюсь…",
        "printer_off": "Принтер выключен",
        "printer_on": "Принтер включён",
        "turn_on": "Включить",
        "turn_off": "Выключить",
        "cancel": "Отменить",
        "retry": "Повторить",
        "setup_needed": "Укажите адрес розетки (plug_url)",
        "setup_hint": "Plugins → Printer Power → Config, в виде JSON: {example}. moonraker_url "
                      "можно не указывать. Затем нажмите Run или перезапустите OrcaSlicer.",
        "permission_needed": "Ждёт разрешения на доступ к сети: {hosts}",
        "permission_hint": "Ответьте «Да» на вопрос OrcaSlicer о правах (или разрешите доступ "
                           "в Plugins → Permissions), затем нажмите «Повторить».",
        "turning_on": "Включаю…",
        "turning_off": "Выключаю…",
        "cancelling": "Отменяю…",
        "booting": "Загружается…",
        "klipper_starting": "Klipper запускается…",
        "klipper_not_ready": "Klipper не готов ({state})",
        "klipper_error": "Ошибка Klipper",
        "klipper_error_message": "Ошибка Klipper: {message}",
        "ready": "Готов к печати",
        "printing": "Печатает{percent}",
        "paused": "Пауза{percent}",
        "cooling": "Остывает перед выключением · сопло {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "Система выключается…",
        "shutdown_failed": "Система не выключилась",
        "shutdown_failed_hint": "проверьте, может ли Moonraker выключать систему; RESTART в "
                                "консоли сбрасывает выключение",
        "no_status": "Нет данных от принтера",
        "plug_timer": "розетка выключится в {time}",
        "power_off_in": "Питание отключится через",
        "auto_off": "Выключить после печати",
        "no_printer": "Нет связи с принтером",
        "no_data": "Нет данных",
        "plug_off_printer_answers": "розетка выключена, но принтер отвечает",
        "confirm_safe_off": "Выключить принтер?\n\n"
                            "Сопло остынет ниже {limit} °C, затем принтер выключит систему. "
                            "{after}",
        "confirm_cancel_off": "Идёт печать. Отменить её и выключить принтер?\n\n"
                              "Сопло остынет ниже {limit} °C, затем принтер выключит систему. "
                              "{after}",
        "confirm_off_printing": "Идёт печать. Прервать её и выключить принтер?\n\n"
                                "Система выключится сразу, сопло может остаться горячим. "
                                "{after}",
        "confirm_off_no_cooling": "Остудить сопло принтер сейчас не сможет. Выключить его "
                                  "систему сразу?\n\n{after}",
        "after_plug": "После этого розетка снимет питание.",
        "after_no_plug": "Розетка не отвечает или выключена, поэтому питание останется: "
                         "выключите его выключателем.",
        "confirm_off_unreachable": "Принтер не отвечает. Выключить питание сразу?",
        "confirm_off_plain": "Выключить питание принтера?",
        "stale": "нет обновлений с {time}",
        "updated": "Обновлено в {time}",
        "plugin_error": "Ошибка плагина: {error}",
        "command_failed": "команда не прошла: {error}",
        "plug_http": "розетка ответила {code}",
        "plug_unreachable": "розетка не отвечает: {reason}",
        "plug_not_json": "розетка прислала не JSON",
        "plug_bad_answer": "непонятный ответ розетки",
        "printer_http": "Moonraker ответил {code}",
        "printer_unreachable": "принтер не отвечает: {reason}",
        "printer_not_json": "Moonraker прислал не JSON",
        "printer_bad_answer": "непонятный ответ Moonraker",
        "reason_timeout": "нет ответа",
        "reason_refused": "соединение отклонено",
        "reason_unreachable": "узел недоступен",
        "reason_dns": "имя не найдено",
        "reason_permission": "OrcaSlicer не разрешил доступ к сети",
        "watts": "Вт",
        "decimal": ",",
        "percent": " · {value} %",
    },
    "de": {
        "panel_title": "Druckerstrom",
        "panel_opened": "Das Panel „Druckerstrom“ ist geöffnet.",
        "connecting": "Verbinde…",
        "printer_off": "Drucker ist aus",
        "printer_on": "Drucker ist an",
        "turn_on": "Einschalten",
        "turn_off": "Ausschalten",
        "cancel": "Abbrechen",
        "retry": "Wiederholen",
        "setup_needed": "Adresse der Steckdose angeben (plug_url)",
        "setup_hint": "Plugins → Printer Power → Config, als JSON: {example}. moonraker_url ist "
                      "optional. Danach Run drücken oder OrcaSlicer neu starten.",
        "permission_needed": "Warte auf Netzwerkzugriff: {hosts}",
        "permission_hint": "Beantworten Sie die Rechteabfrage von OrcaSlicer mit „Ja“ (oder "
                           "erlauben Sie den Zugriff unter Plugins → Permissions) und drücken "
                           "Sie dann „Wiederholen“.",
        "turning_on": "Schalte ein…",
        "turning_off": "Schalte aus…",
        "cancelling": "Breche ab…",
        "booting": "Fährt hoch…",
        "klipper_starting": "Klipper startet…",
        "klipper_not_ready": "Klipper ist nicht bereit ({state})",
        "klipper_error": "Klipper-Fehler",
        "klipper_error_message": "Klipper-Fehler: {message}",
        "ready": "Druckbereit",
        "printing": "Druckt{percent}",
        "paused": "Pausiert{percent}",
        "cooling": "Kühlt vor dem Ausschalten ab · Düse {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "System fährt herunter…",
        "shutdown_failed": "Das System ist nicht heruntergefahren",
        "shutdown_failed_hint": "prüfen Sie, ob Moonraker das System herunterfahren darf; "
                                "RESTART in der Konsole setzt das Ausschalten zurück",
        "no_status": "Keine Daten vom Drucker",
        "plug_timer": "die Steckdose schaltet um {time} ab",
        "power_off_in": "Strom aus in",
        "auto_off": "Nach dem Druck ausschalten",
        "no_printer": "Keine Verbindung zum Drucker",
        "no_data": "Keine Daten",
        "plug_off_printer_answers": "die Steckdose ist aus, aber der Drucker antwortet",
        "confirm_safe_off": "Drucker ausschalten?\n\n"
                            "Die Düse kühlt unter {limit} °C ab, dann fährt der Drucker sein "
                            "System herunter. {after}",
        "confirm_cancel_off": "Ein Druck läuft. Ihn abbrechen und den Drucker ausschalten?\n\n"
                              "Die Düse kühlt unter {limit} °C ab, dann fährt der Drucker sein "
                              "System herunter. {after}",
        "confirm_off_printing": "Ein Druck läuft. Ihn sofort abbrechen und den Drucker "
                                "ausschalten?\n\nDas System fährt sofort herunter, die Düse "
                                "kann noch heiß sein. {after}",
        "confirm_off_no_cooling": "Der Drucker kann die Düse jetzt nicht selbst abkühlen. Sein "
                                  "System sofort herunterfahren?\n\n{after}",
        "after_plug": "Danach schaltet die Steckdose den Strom ab.",
        "after_no_plug": "Die Steckdose antwortet nicht oder ist aus, daher bleibt der Strom an: "
                         "schalten Sie ihn von Hand ab.",
        "confirm_off_unreachable": "Der Drucker antwortet nicht. Strom sofort abschalten?",
        "confirm_off_plain": "Strom des Druckers abschalten?",
        "stale": "keine Aktualisierung seit {time}",
        "updated": "Aktualisiert um {time}",
        "plugin_error": "Plugin-Fehler: {error}",
        "command_failed": "Befehl fehlgeschlagen: {error}",
        "plug_http": "die Steckdose antwortete mit {code}",
        "plug_unreachable": "die Steckdose antwortet nicht: {reason}",
        "plug_not_json": "die Steckdose hat kein JSON gesendet",
        "plug_bad_answer": "unerwartete Antwort der Steckdose",
        "printer_http": "Moonraker antwortete mit {code}",
        "printer_unreachable": "der Drucker antwortet nicht: {reason}",
        "printer_not_json": "Moonraker hat kein JSON gesendet",
        "printer_bad_answer": "unerwartete Antwort von Moonraker",
        "reason_timeout": "Zeitüberschreitung",
        "reason_refused": "Verbindung abgelehnt",
        "reason_unreachable": "Host nicht erreichbar",
        "reason_dns": "Name nicht aufgelöst",
        "reason_permission": "OrcaSlicer hat den Netzwerkzugriff nicht erlaubt",
        "watts": "W",
        "decimal": ",",
        "percent": " · {value}\u00a0%",
    },
    "es": {
        "panel_title": "Alimentación de la impresora",
        "panel_opened": "El panel «Alimentación de la impresora» está abierto.",
        "connecting": "Conectando…",
        "printer_off": "Impresora apagada",
        "printer_on": "Impresora encendida",
        "turn_on": "Encender",
        "turn_off": "Apagar",
        "cancel": "Cancelar",
        "retry": "Reintentar",
        "setup_needed": "Indique la dirección del enchufe (plug_url)",
        "setup_hint": "Plugins → Printer Power → Config, en JSON: {example}. moonraker_url es "
                      "opcional. Después pulse Run o reinicie OrcaSlicer.",
        "permission_needed": "Esperando permiso de acceso a la red: {hosts}",
        "permission_hint": "Responda «Sí» a la pregunta de permisos de OrcaSlicer (o permita el "
                           "acceso en Plugins → Permissions) y luego pulse «Reintentar».",
        "turning_on": "Encendiendo…",
        "turning_off": "Apagando…",
        "cancelling": "Cancelando…",
        "booting": "Arrancando…",
        "klipper_starting": "Klipper se está iniciando…",
        "klipper_not_ready": "Klipper no está listo ({state})",
        "klipper_error": "Error de Klipper",
        "klipper_error_message": "Error de Klipper: {message}",
        "ready": "Lista para imprimir",
        "printing": "Imprimiendo{percent}",
        "paused": "En pausa{percent}",
        "cooling": "Enfriando antes de apagar · boquilla {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "Apagando el sistema…",
        "shutdown_failed": "El sistema no se apagó",
        "shutdown_failed_hint": "compruebe que Moonraker puede apagar el sistema; RESTART en la "
                                "consola anula el apagado",
        "no_status": "Sin datos de la impresora",
        "plug_timer": "el enchufe se apaga a las {time}",
        "power_off_in": "Corte de corriente en",
        "auto_off": "Apagar tras imprimir",
        "no_printer": "Sin conexión con la impresora",
        "no_data": "Sin datos",
        "plug_off_printer_answers": "el enchufe está apagado, pero la impresora responde",
        "confirm_safe_off": "¿Apagar la impresora?\n\n"
                            "La boquilla se enfría por debajo de {limit} °C y luego la impresora "
                            "apaga su sistema. {after}",
        "confirm_cancel_off": "Hay una impresión en curso. ¿Cancelarla y apagar la impresora?\n\n"
                              "La boquilla se enfría por debajo de {limit} °C y luego la "
                              "impresora apaga su sistema. {after}",
        "confirm_off_printing": "Hay una impresión en curso. ¿Interrumpirla y apagar la "
                                "impresora?\n\nEl sistema se apaga de inmediato; la boquilla "
                                "puede seguir caliente. {after}",
        "confirm_off_no_cooling": "Ahora la impresora no puede enfriar la boquilla por sí misma. "
                                  "¿Apagar su sistema de inmediato?\n\n{after}",
        "after_plug": "Después, el enchufe corta la corriente.",
        "after_no_plug": "El enchufe no responde o está apagado, así que la corriente sigue: "
                         "córtela a mano.",
        "confirm_off_unreachable": "La impresora no responde. ¿Cortar la corriente ahora?",
        "confirm_off_plain": "¿Cortar la corriente de la impresora?",
        "stale": "sin actualizaciones desde las {time}",
        "updated": "Actualizado a las {time}",
        "plugin_error": "Error del plugin: {error}",
        "command_failed": "el comando falló: {error}",
        "plug_http": "el enchufe respondió {code}",
        "plug_unreachable": "el enchufe no responde: {reason}",
        "plug_not_json": "el enchufe envió algo que no es JSON",
        "plug_bad_answer": "respuesta inesperada del enchufe",
        "printer_http": "Moonraker respondió {code}",
        "printer_unreachable": "la impresora no responde: {reason}",
        "printer_not_json": "Moonraker envió algo que no es JSON",
        "printer_bad_answer": "respuesta inesperada de Moonraker",
        "reason_timeout": "tiempo de espera agotado",
        "reason_refused": "conexión rechazada",
        "reason_unreachable": "host inalcanzable",
        "reason_dns": "nombre no resuelto",
        "reason_permission": "OrcaSlicer no permitió el acceso a la red",
        "watts": "W",
        "decimal": ",",
        "percent": " · {value}\u00a0%",
    },
    "fr": {
        "panel_title": "Alimentation de l’imprimante",
        "panel_opened": "Le panneau «\u00a0Alimentation de l’imprimante\u00a0» est ouvert.",
        "connecting": "Connexion…",
        "printer_off": "Imprimante éteinte",
        "printer_on": "Imprimante allumée",
        "turn_on": "Allumer",
        "turn_off": "Éteindre",
        "cancel": "Annuler",
        "retry": "Réessayer",
        "setup_needed": "Indiquez l’adresse de la prise (plug_url)",
        "setup_hint": "Plugins → Printer Power → Config, en JSON\u00a0: {example}. moonraker_url "
                      "est facultatif. Cliquez ensuite sur Run ou redémarrez OrcaSlicer.",
        "permission_needed": "En attente de l’accès au réseau\u00a0: {hosts}",
        "permission_hint": "Répondez «\u00a0Oui\u00a0» à la demande d’autorisation d’OrcaSlicer "
                           "(ou autorisez l’accès dans Plugins → Permissions), puis cliquez sur "
                           "«\u00a0Réessayer\u00a0».",
        "turning_on": "Allumage…",
        "turning_off": "Extinction…",
        "cancelling": "Annulation…",
        "booting": "Démarrage…",
        "klipper_starting": "Klipper démarre…",
        "klipper_not_ready": "Klipper n’est pas prêt ({state})",
        "klipper_error": "Erreur Klipper",
        "klipper_error_message": "Erreur Klipper\u00a0: {message}",
        "ready": "Prête à imprimer",
        "printing": "Impression{percent}",
        "paused": "En pause{percent}",
        "cooling": "Refroidissement avant l’extinction · buse {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "Arrêt du système…",
        "shutdown_failed": "Le système ne s’est pas arrêté",
        "shutdown_failed_hint": "vérifiez que Moonraker a le droit d’arrêter le système\u00a0; "
                                "RESTART dans la console annule l’extinction",
        "no_status": "Aucune donnée de l’imprimante",
        "plug_timer": "la prise se coupe à {time}",
        "power_off_in": "Coupure du courant dans",
        "auto_off": "Éteindre après impression",
        "no_printer": "Pas de connexion à l’imprimante",
        "no_data": "Aucune donnée",
        "plug_off_printer_answers": "la prise est éteinte, mais l’imprimante répond",
        "confirm_safe_off": "Éteindre l’imprimante\u00a0?\n\n"
                            "La buse refroidit sous {limit} °C, puis l’imprimante arrête son "
                            "système. {after}",
        "confirm_cancel_off": "Une impression est en cours. L’annuler et éteindre "
                              "l’imprimante\u00a0?\n\nLa buse refroidit sous {limit} °C, puis "
                              "l’imprimante arrête son système. {after}",
        "confirm_off_printing": "Une impression est en cours. L’interrompre et éteindre "
                                "l’imprimante\u00a0?\n\nLe système s’arrête tout de suite, la "
                                "buse peut encore être chaude. {after}",
        "confirm_off_no_cooling": "L’imprimante ne peut pas refroidir la buse elle-même pour le "
                                  "moment. Arrêter son système tout de suite\u00a0?\n\n{after}",
        "after_plug": "Ensuite, la prise coupe le courant.",
        "after_no_plug": "La prise ne répond pas ou est éteinte, le courant reste donc "
                         "branché\u00a0: coupez-le à la main.",
        "confirm_off_unreachable": "L’imprimante ne répond pas. Couper le courant tout de "
                                   "suite\u00a0?",
        "confirm_off_plain": "Couper l’alimentation de l’imprimante\u00a0?",
        "stale": "pas de mise à jour depuis {time}",
        "updated": "Mis à jour à {time}",
        "plugin_error": "Erreur du plugin\u00a0: {error}",
        "command_failed": "la commande a échoué\u00a0: {error}",
        "plug_http": "la prise a répondu {code}",
        "plug_unreachable": "la prise ne répond pas\u00a0: {reason}",
        "plug_not_json": "la prise a envoyé autre chose que du JSON",
        "plug_bad_answer": "réponse inattendue de la prise",
        "printer_http": "Moonraker a répondu {code}",
        "printer_unreachable": "l’imprimante ne répond pas\u00a0: {reason}",
        "printer_not_json": "Moonraker a envoyé autre chose que du JSON",
        "printer_bad_answer": "réponse inattendue de Moonraker",
        "reason_timeout": "délai dépassé",
        "reason_refused": "connexion refusée",
        "reason_unreachable": "hôte injoignable",
        "reason_dns": "nom introuvable",
        "reason_permission": "OrcaSlicer n’a pas autorisé l’accès au réseau",
        "watts": "W",
        "decimal": ",",
        "percent": " · {value}\u00a0%",
    },
    "pt_BR": {
        "panel_title": "Energia da impressora",
        "panel_opened": "O painel “Energia da impressora” está aberto.",
        "connecting": "Conectando…",
        "printer_off": "Impressora desligada",
        "printer_on": "Impressora ligada",
        "turn_on": "Ligar",
        "turn_off": "Desligar",
        "cancel": "Cancelar",
        "retry": "Tentar de novo",
        "setup_needed": "Informe o endereço da tomada (plug_url)",
        "setup_hint": "Plugins → Printer Power → Config, em JSON: {example}. moonraker_url é "
                      "opcional. Depois clique em Run ou reinicie o OrcaSlicer.",
        "permission_needed": "Aguardando permissão de acesso à rede: {hosts}",
        "permission_hint": "Responda “Sim” à pergunta de permissão do OrcaSlicer (ou permita o "
                           "acesso em Plugins → Permissions) e depois clique em “Tentar de novo”.",
        "turning_on": "Ligando…",
        "turning_off": "Desligando…",
        "cancelling": "Cancelando…",
        "booting": "Inicializando…",
        "klipper_starting": "Klipper está iniciando…",
        "klipper_not_ready": "Klipper não está pronto ({state})",
        "klipper_error": "Erro do Klipper",
        "klipper_error_message": "Erro do Klipper: {message}",
        "ready": "Pronta para imprimir",
        "printing": "Imprimindo{percent}",
        "paused": "Pausada{percent}",
        "cooling": "Resfriando antes de desligar · bico {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "Desligando o sistema…",
        "shutdown_failed": "O sistema não desligou",
        "shutdown_failed_hint": "verifique se o Moonraker pode desligar o sistema; RESTART no "
                                "console cancela o desligamento",
        "no_status": "Sem dados da impressora",
        "plug_timer": "a tomada desliga às {time}",
        "power_off_in": "Corte de energia em",
        "auto_off": "Desligar após imprimir",
        "no_printer": "Sem conexão com a impressora",
        "no_data": "Sem dados",
        "plug_off_printer_answers": "a tomada está desligada, mas a impressora responde",
        "confirm_safe_off": "Desligar a impressora?\n\n"
                            "O bico esfria abaixo de {limit} °C e então a impressora desliga o "
                            "sistema. {after}",
        "confirm_cancel_off": "Há uma impressão em andamento. Cancelá-la e desligar a "
                              "impressora?\n\nO bico esfria abaixo de {limit} °C e então a "
                              "impressora desliga o sistema. {after}",
        "confirm_off_printing": "Há uma impressão em andamento. Interrompê-la e desligar a "
                                "impressora?\n\nO sistema desliga na hora; o bico pode continuar "
                                "quente. {after}",
        "confirm_off_no_cooling": "A impressora não consegue resfriar o bico sozinha agora. "
                                  "Desligar o sistema dela na hora?\n\n{after}",
        "after_plug": "Depois, a tomada corta a energia.",
        "after_no_plug": "A tomada não responde ou está desligada, então a energia continua: "
                         "desligue-a manualmente.",
        "confirm_off_unreachable": "A impressora não responde. Cortar a energia agora?",
        "confirm_off_plain": "Desligar a energia da impressora?",
        "stale": "sem atualizações desde {time}",
        "updated": "Atualizado às {time}",
        "plugin_error": "Erro do plugin: {error}",
        "command_failed": "o comando falhou: {error}",
        "plug_http": "a tomada respondeu {code}",
        "plug_unreachable": "a tomada não responde: {reason}",
        "plug_not_json": "a tomada enviou algo que não é JSON",
        "plug_bad_answer": "resposta inesperada da tomada",
        "printer_http": "o Moonraker respondeu {code}",
        "printer_unreachable": "a impressora não responde: {reason}",
        "printer_not_json": "o Moonraker enviou algo que não é JSON",
        "printer_bad_answer": "resposta inesperada do Moonraker",
        "reason_timeout": "tempo esgotado",
        "reason_refused": "conexão recusada",
        "reason_unreachable": "host inacessível",
        "reason_dns": "nome não resolvido",
        "reason_permission": "o OrcaSlicer não permitiu o acesso à rede",
        "watts": "W",
        "decimal": ",",
        "percent": " · {value}%",
    },
    "zh_CN": {
        "panel_title": "打印机电源",
        "panel_opened": "“打印机电源”面板已打开。",
        "connecting": "正在连接…",
        "printer_off": "打印机已关闭",
        "printer_on": "打印机已开启",
        "turn_on": "开机",
        "turn_off": "关机",
        "cancel": "取消",
        "retry": "重试",
        "setup_needed": "请设置插座地址（plug_url）",
        "setup_hint": "Plugins → Printer Power → Config，以 JSON 格式填写：{example}。"
                      "moonraker_url 可不填。然后点击 Run 或重启 OrcaSlicer。",
        "permission_needed": "正在等待网络访问权限：{hosts}",
        "permission_hint": "在 OrcaSlicer 的权限询问中选择“是”（或在 Plugins → Permissions "
                           "中允许访问），然后点击“重试”。",
        "turning_on": "正在开机…",
        "turning_off": "正在关机…",
        "cancelling": "正在取消…",
        "booting": "正在启动…",
        "klipper_starting": "Klipper 正在启动…",
        "klipper_not_ready": "Klipper 未就绪（{state}）",
        "klipper_error": "Klipper 错误",
        "klipper_error_message": "Klipper 错误：{message}",
        "ready": "可以打印",
        "printing": "正在打印{percent}",
        "paused": "已暂停{percent}",
        "cooling": "关机前冷却 · 喷嘴 {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "系统正在关闭…",
        "shutdown_failed": "系统未能关闭",
        "shutdown_failed_hint": "请检查 Moonraker 是否有权关闭系统；在控制台执行 RESTART 可取消关机",
        "no_status": "没有来自打印机的数据",
        "plug_timer": "插座将于 {time} 断电",
        "power_off_in": "断电倒计时",
        "auto_off": "打印完成后关机",
        "no_printer": "无法连接打印机",
        "no_data": "无数据",
        "plug_off_printer_answers": "插座已关闭，但打印机仍有响应",
        "confirm_safe_off": "关闭打印机？\n\n喷嘴冷却到 {limit} °C 以下后，打印机会关闭系统。"
                            "{after}",
        "confirm_cancel_off": "正在打印。要取消打印并关闭打印机吗？\n\n"
                              "喷嘴冷却到 {limit} °C 以下后，打印机会关闭系统。{after}",
        "confirm_off_printing": "正在打印。要中止打印并关闭打印机吗？\n\n"
                                "系统会立即关闭，喷嘴可能仍然很烫。{after}",
        "confirm_off_no_cooling": "打印机现在无法自行冷却喷嘴。要立即关闭系统吗？\n\n{after}",
        "after_plug": "之后插座会切断电源。",
        "after_no_plug": "插座没有响应或已关闭，电源不会被切断：请手动关闭。",
        "confirm_off_unreachable": "打印机没有响应。要立即切断电源吗？",
        "confirm_off_plain": "切断打印机电源？",
        "stale": "自 {time} 起没有更新",
        "updated": "更新于 {time}",
        "plugin_error": "插件错误：{error}",
        "command_failed": "命令失败：{error}",
        "plug_http": "插座返回 {code}",
        "plug_unreachable": "插座没有响应：{reason}",
        "plug_not_json": "插座返回的不是 JSON",
        "plug_bad_answer": "无法识别插座的回复",
        "printer_http": "Moonraker 返回 {code}",
        "printer_unreachable": "打印机没有响应：{reason}",
        "printer_not_json": "Moonraker 返回的不是 JSON",
        "printer_bad_answer": "无法识别 Moonraker 的回复",
        "reason_timeout": "超时",
        "reason_refused": "连接被拒绝",
        "reason_unreachable": "主机不可达",
        "reason_dns": "无法解析主机名",
        "reason_permission": "OrcaSlicer 未允许访问网络",
        "watts": "W",
        "decimal": ".",
        "percent": " · {value}%",
    },
    "zh_TW": {
        "panel_title": "印表機電源",
        "panel_opened": "「印表機電源」面板已開啟。",
        "connecting": "正在連線…",
        "printer_off": "印表機已關閉",
        "printer_on": "印表機已開啟",
        "turn_on": "開機",
        "turn_off": "關機",
        "cancel": "取消",
        "retry": "重試",
        "setup_needed": "請設定插座位址（plug_url）",
        "setup_hint": "Plugins → Printer Power → Config，以 JSON 格式填寫：{example}。"
                      "moonraker_url 可不填。然後按下 Run 或重新啟動 OrcaSlicer。",
        "permission_needed": "正在等待網路存取權限：{hosts}",
        "permission_hint": "在 OrcaSlicer 的權限詢問中選擇「是」（或在 Plugins → Permissions "
                           "中允許存取），然後按下「重試」。",
        "turning_on": "正在開機…",
        "turning_off": "正在關機…",
        "cancelling": "正在取消…",
        "booting": "正在啟動…",
        "klipper_starting": "Klipper 正在啟動…",
        "klipper_not_ready": "Klipper 尚未就緒（{state}）",
        "klipper_error": "Klipper 錯誤",
        "klipper_error_message": "Klipper 錯誤：{message}",
        "ready": "可以列印",
        "printing": "正在列印{percent}",
        "paused": "已暫停{percent}",
        "cooling": "關機前冷卻 · 噴嘴 {temp}\u00a0→\u00a0{limit}\u00a0°C",
        "shutting_down": "系統正在關閉…",
        "shutdown_failed": "系統未能關閉",
        "shutdown_failed_hint": "請檢查 Moonraker 是否有權關閉系統；在主控台執行 RESTART 可取消關機",
        "no_status": "沒有來自印表機的資料",
        "plug_timer": "插座將於 {time} 斷電",
        "power_off_in": "斷電倒數",
        "auto_off": "列印完成後關機",
        "no_printer": "無法連線到印表機",
        "no_data": "無資料",
        "plug_off_printer_answers": "插座已關閉，但印表機仍有回應",
        "confirm_safe_off": "關閉印表機？\n\n噴嘴冷卻到 {limit} °C 以下後，印表機會關閉系統。"
                            "{after}",
        "confirm_cancel_off": "正在列印。要取消列印並關閉印表機嗎？\n\n"
                              "噴嘴冷卻到 {limit} °C 以下後，印表機會關閉系統。{after}",
        "confirm_off_printing": "正在列印。要中止列印並關閉印表機嗎？\n\n"
                                "系統會立即關閉，噴嘴可能仍然很燙。{after}",
        "confirm_off_no_cooling": "印表機現在無法自行冷卻噴嘴。要立即關閉系統嗎？\n\n{after}",
        "after_plug": "之後插座會切斷電源。",
        "after_no_plug": "插座沒有回應或已關閉，電源不會被切斷：請手動關閉。",
        "confirm_off_unreachable": "印表機沒有回應。要立即切斷電源嗎？",
        "confirm_off_plain": "切斷印表機電源？",
        "stale": "自 {time} 起沒有更新",
        "updated": "更新於 {time}",
        "plugin_error": "外掛程式錯誤：{error}",
        "command_failed": "指令失敗：{error}",
        "plug_http": "插座回傳 {code}",
        "plug_unreachable": "插座沒有回應：{reason}",
        "plug_not_json": "插座回傳的不是 JSON",
        "plug_bad_answer": "無法辨識插座的回應",
        "printer_http": "Moonraker 回傳 {code}",
        "printer_unreachable": "印表機沒有回應：{reason}",
        "printer_not_json": "Moonraker 回傳的不是 JSON",
        "printer_bad_answer": "無法辨識 Moonraker 的回應",
        "reason_timeout": "逾時",
        "reason_refused": "連線被拒",
        "reason_unreachable": "無法連到主機",
        "reason_dns": "無法解析主機名稱",
        "reason_permission": "OrcaSlicer 未允許存取網路",
        "watts": "W",
        "decimal": ".",
        "percent": " · {value}%",
    },
}
LANGUAGES = tuple(MESSAGES)
_language = "en"
# Китайский без региона - упрощённый; традиционный - для Тайваня, Гонконга, Макао и «Hant».
TRADITIONAL_CHINESE = ("tw", "hk", "mo", "hant")


def language_key(code: str | None) -> str | None:
    """Ключ MESSAGES по коду языка ("ru_RU" -> "ru", "zh-TW" -> "zh_TW", "pt" -> "pt_BR").

    Регион различается только у китайского; у остальных языков перевод один на все регионы.
    Без перевода - None.
    """
    lower = (code or "").strip().lower().replace("-", "_")
    base, _, region = lower.partition("_")
    if base == "zh":
        return "zh_TW" if region.split("_")[0] in TRADITIONAL_CHINESE else "zh_CN"
    return next((key for key in MESSAGES if key.lower().split("_")[0] == base), None)


def pick_language(code: str | None) -> str:
    """Язык плагина по коду языка OrcaSlicer ("ru_RU" -> "ru"); без перевода - "en"."""
    return language_key(code) or "en"


def set_language(language: str) -> None:
    global _language
    _language = language if language in MESSAGES else "en"


def current_language() -> str:
    return _language


def t(key: str, **params) -> str:
    """Строка на текущем языке; если её нет в переводе - английская."""
    text = MESSAGES[_language].get(key) or MESSAGES["en"][key]
    return text.format(**params) if params else text


def placeholders(text: str) -> set[str]:
    """Имена подстановок {name} в строке (для проверки переводов)."""
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}


# ---------------------------------------------------------------------------
# Настройки


@dataclass(frozen=True)
class Settings:
    plug_url: str
    moonraker_url: str
    poll_seconds: float
    boot_timeout_s: float
    confirm_off: bool
    dock: str
    panel_height: int
    language: str


def load_settings(config_json: str | None) -> Settings:
    """Настройки capability (JSON из OrcaSlicer) поверх значений по умолчанию.

    Плохие значения не роняют плагин: вместо них берутся значения по умолчанию, потому что
    панель должна открыться в любом случае. Неизвестные ключи, в том числе оставшиеся от
    прежних версий плагина (ha_url, switch_entity, power_entity, off_delay_s), пропускаются.
    """
    merged = dict(DEFAULTS)
    try:
        saved = json.loads(config_json) if config_json else {}
    except ValueError:
        saved = {}
    if isinstance(saved, dict):
        merged.update({k: v for k, v in saved.items() if k in DEFAULTS})

    def text(key: str) -> str:
        value = merged[key]
        return value.strip() if isinstance(value, str) else DEFAULTS[key]

    def number(key: str, low: float) -> float:
        value = merged[key]
        if isinstance(value, bool) or not isinstance(value, int | float) or value < low:
            return float(DEFAULTS[key])
        return float(value)

    dock = text("dock")
    language = text("language")
    language = "auto" if language.lower() == "auto" else language_key(language) or "auto"
    return Settings(
        plug_url=normalize_url(text("plug_url")),
        moonraker_url=normalize_url(text("moonraker_url")),
        poll_seconds=number("poll_seconds", 1.0),
        boot_timeout_s=number("boot_timeout_s", 10.0),
        confirm_off=bool(merged["confirm_off"]),
        dock=dock if dock in DOCK_POSITIONS else DEFAULTS["dock"],
        panel_height=int(number("panel_height", 40)),
        language=language,
    )


def normalize_url(value: str) -> str:
    """Адрес из настроек: без «/» в конце; без схемы - http:// ("192.168.1.50")."""
    value = value.strip().rstrip("/")
    if value and "://" not in value:
        value = "http://" + value
    return value


# ---------------------------------------------------------------------------
# Права на сеть


def url_origin(url: str) -> str:
    """scheme://host без порта и пути ("" для плохого адреса).

    В таком виде OrcaSlicer (2.5.3, normalize_network_url) хранит разрешение на весь узел:
    оно покрывает любой порт и путь. Разрешение на полный URL покрывало бы только его.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return ""
    if not host or parts.scheme.lower() not in ("http", "https"):
        return ""
    if ":" in host:  # IPv6 OrcaSlicer хранит в скобках
        host = f"[{host}]"
    return f"{parts.scheme.lower()}://{host}"


def ensure_network_permission(origin: str) -> bool:
    """Есть ли у плагина право на HTTP к узлу origin (scheme://host).

    Вызывает то же событие аудита, что и urllib.request.urlopen (urllib.Request), но без
    запроса. Если права уже есть (или плагин работает вне OrcaSlicer), ничего не происходит.
    Если нет, OrcaSlicer отклоняет событие (PermissionError) и показывает вопрос; ответ «Да»
    сохраняет доступ ко всему узлу, и следующий вызов проходит. Вне UI-потока вопрос
    показывается асинхронно и на каждый отказ - новый, поэтому вызывающий не повторяет
    проверку сам, а ждёт кнопку «Повторить».
    """
    try:
        sys.audit("urllib.Request", origin, None, {}, "GET")
    except PermissionError:
        return False
    return True


# ---------------------------------------------------------------------------
# HTTP


class ServiceError(Exception):
    """Запрос к розетке или к принтеру не удался; текст показывается на панели."""


class PlugError(ServiceError):
    pass


class PrinterError(ServiceError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code  # HTTP-код ответа Moonraker, если он ответил


# Без системного прокси: розетка и принтер в локальной сети.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url: str, *, timeout: float, method: str = "GET", body: dict | None = None):
    """JSON-ответ сервера (None для пустого тела).

    urllib.error.HTTPError пробрасывается как есть, сетевые ошибки - как OSError,
    не-JSON - как ValueError: что из этого показать, решает вызывающий.
    """
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    with _OPENER.open(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def describe_reason(exc: BaseException) -> str:
    """Причина сетевой ошибки на языке плагина.

    Частые случаи - свои фразы; остальное как есть (текст Windows приходит на языке системы).
    """
    reason = getattr(exc, "reason", None) or exc
    if isinstance(reason, PermissionError):  # аудит OrcaSlicer отказал в доступе к узлу
        return t("reason_permission")
    if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
        return t("reason_timeout")
    if isinstance(reason, ConnectionRefusedError):
        return t("reason_refused")
    if isinstance(reason, socket.gaierror):
        return t("reason_dns")
    if isinstance(reason, OSError) and reason.errno in (
            errno.EHOSTUNREACH, errno.ENETUNREACH, getattr(errno, "EHOSTDOWN", -1)):
        return t("reason_unreachable")
    return str(reason)


class PlugClient:
    """Розетка Shelly Gen2+ через её RPC API (без пароля, как настроено на розетке)."""

    def __init__(self, url: str, timeout: float = PLUG_TIMEOUT_S):
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _rpc(self, method: str, **params) -> dict:
        query = urllib.parse.urlencode({"id": SWITCH_ID, **params})
        try:
            data = http_json(f"{self.url}/rpc/{method}?{query}", timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            raise PlugError(t("plug_http", code=exc.code)) from None
        except OSError as exc:
            raise PlugError(t("plug_unreachable", reason=describe_reason(exc))) from None
        except ValueError:
            raise PlugError(t("plug_not_json")) from None
        if not isinstance(data, dict):
            raise PlugError(t("plug_bad_answer"))
        return data

    def status(self) -> dict:
        return self._rpc("Switch.GetStatus")

    def set(self, on: bool, toggle_after: float | None = None) -> None:
        """Включить или выключить. toggle_after - розетка сама переключится обратно
        через столько секунд (on=True, toggle_after=60 - выключится через минуту)."""
        params = {"on": "true" if on else "false"}
        if toggle_after is not None:
            params["toggle_after"] = f"{toggle_after:g}"
        self._rpc("Switch.Set", **params)


@dataclass(frozen=True)
class PlugStatus:
    reachable: bool
    on: bool | None = None
    power: float | None = None  # Вт
    off_at: float | None = None  # Unix time, когда таймер розетки отключит питание
    error: str = ""


def read_plug(client: PlugClient) -> PlugStatus:
    try:
        status = client.status()
    except PlugError as exc:
        return PlugStatus(reachable=False, error=str(exc))
    output = status.get("output")
    if not isinstance(output, bool):
        return PlugStatus(reachable=False, error=t("plug_bad_answer"))
    power = status.get("apower")
    power = float(power) if isinstance(power, int | float) and not isinstance(power, bool) else None
    off_at = None
    started, duration = status.get("timer_started_at"), status.get("timer_duration")
    if output and isinstance(started, int | float) and isinstance(duration, int | float) \
            and duration > 0:
        off_at = float(started) + float(duration)  # таймер включённой розетки - выключение
    return PlugStatus(reachable=True, on=output, power=power, off_at=off_at)


AUTO_OFF_MACRO = "gcode_macro AUTO_OFF"
POWER_OFF_MACRO = "gcode_macro _POWER_OFF"
PRINT_QUERY = {
    "print_stats": "state",
    "display_status": "progress",
    "virtual_sdcard": "progress",
    "extruder": "temperature",
    AUTO_OFF_MACRO: "enabled",
    POWER_OFF_MACRO: "state,max_temp",
}


def moonraker_error(exc: urllib.error.HTTPError) -> str:
    """Текст ошибки из ответа Moonraker или «Moonraker ответил 400». На ошибку G-code
    Moonraker отвечает «Unknown»: её текст есть только в консоли (PrinterClient.gcode)."""
    try:
        message = json.loads(exc.read() or b"null")["error"]["message"]
    except (ValueError, TypeError, KeyError, OSError):
        message = None
    if not message or message == "Unknown":
        return t("printer_http", code=exc.code)
    return short_message(str(message))


def console_error(store: list, script: str) -> str:
    """Первая ошибка («!! …») в консоли Klipper после последней команды script.

    «Error evaluating 'gcode_macro X:gcode': gcode.CommandError: текст» сокращается до текста:
    так отказывают макросы (POWER_OFF_SAFE во время печати).
    """
    entries = [e for e in store if isinstance(e, dict)]
    sent = [i for i, e in enumerate(entries) if e.get("type") == "command"
            and e.get("message") == script]
    if not sent:
        return ""
    for entry in entries[sent[-1] + 1:]:
        message = str(entry.get("message") or "")
        if entry.get("type") == "response" and message.startswith("!! "):
            return short_message(message[3:].split("CommandError: ", 1)[-1])
    return ""


class PrinterClient:
    """Moonraker: состояние принтера и команды (без входа: сеть в trusted_clients)."""

    def __init__(self, url: str, timeout: float = PRINTER_TIMEOUT_S):
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _call(self, path: str, *, method: str = "GET", body: dict | None = None,
              timeout: float | None = None):
        try:
            data = http_json(self.url + path, method=method, body=body,
                             timeout=self.timeout if timeout is None else timeout)
        except urllib.error.HTTPError as exc:
            raise PrinterError(moonraker_error(exc), code=exc.code) from None
        except OSError as exc:
            raise PrinterError(t("printer_unreachable", reason=describe_reason(exc))) from None
        except ValueError:
            raise PrinterError(t("printer_not_json")) from None
        if not isinstance(data, dict) or "result" not in data:
            raise PrinterError(t("printer_bad_answer"))
        return data["result"]

    def _get(self, path: str) -> dict:
        result = self._call(path)
        if not isinstance(result, dict):
            raise PrinterError(t("printer_bad_answer"))
        return result

    def server_info(self) -> dict:
        return self._get("/server/info")

    def printer_info(self) -> dict:
        return self._get("/printer/info")

    def print_status(self) -> dict:
        query = urllib.parse.urlencode(PRINT_QUERY)
        return self._get(f"/printer/objects/query?{query}").get("status", {})

    def gcode(self, script: str, timeout: float = GCODE_TIMEOUT_S) -> None:
        try:
            self._call("/printer/gcode/script", method="POST", body={"script": script},
                       timeout=timeout)
        except PrinterError as exc:
            if exc.code != 400:
                raise
            try:
                store = self._get("/server/gcode_store?count=50").get("gcode_store")
            except PrinterError:
                raise exc from None
            text = console_error(store if isinstance(store, list) else [], script)
            raise PrinterError(text, code=400) if text else exc from None

    def machine_shutdown(self) -> None:
        self._call("/machine/shutdown", method="POST", body={})


@dataclass(frozen=True)
class PrinterStatus:
    reachable: bool
    klippy_state: str | None = None  # ready, startup, error, shutdown, disconnected
    message: str = ""  # state_message Klipper при error/shutdown
    print_state: str | None = None  # standby, printing, paused, complete, cancelled, error
    progress: float | None = None  # 0..1
    nozzle: float | None = None  # °C
    auto_off: bool | None = None  # None - на принтере нет макроса AUTO_OFF
    power_off: str | None = None  # "", cooling, shutdown; None - нет макроса _POWER_OFF
    max_temp: float | None = None  # до скольких градусов остывает сопло
    error: str = ""  # почему принтер недоступен


def _number(value) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def read_printer(client: PrinterClient) -> PrinterStatus:
    """Готов ли принтер: есть ли связь с Moonraker и в каком состоянии Klipper."""
    try:
        info = client.server_info()
    except PrinterError as exc:
        return PrinterStatus(reachable=False, error=str(exc))

    state = info.get("klippy_state") if info.get("klippy_connected") else "disconnected"
    if state == "ready":
        try:
            status = client.print_status()
        except PrinterError as exc:  # Klipper готов, но что он делает - неизвестно
            return PrinterStatus(reachable=True, klippy_state=state, error=str(exc))
        print_state = (status.get("print_stats") or {}).get("state")
        progress = None
        for source in ("display_status", "virtual_sdcard"):  # M73 из OrcaSlicer точнее
            value = _number((status.get(source) or {}).get("progress"))
            if value is not None and value > 0:
                progress = value
                break
        auto_off = (status.get(AUTO_OFF_MACRO) or {}).get("enabled")
        power_off = status.get(POWER_OFF_MACRO)
        return PrinterStatus(
            reachable=True, klippy_state=state, print_state=print_state, progress=progress,
            nozzle=_number((status.get("extruder") or {}).get("temperature")),
            auto_off=auto_off if isinstance(auto_off, bool) else None,
            power_off=str(power_off.get("state") or "") if isinstance(power_off, dict) else None,
            max_temp=_number(power_off.get("max_temp")) if isinstance(power_off, dict) else None,
        )

    message = ""
    if state in ("error", "shutdown"):
        try:
            message = str(client.printer_info().get("state_message") or "")
        except PrinterError:
            pass
    return PrinterStatus(reachable=True, klippy_state=state, message=short_message(message))


def short_message(message: str) -> str:
    line = message.strip().splitlines()[0].strip() if message.strip() else ""
    return line if len(line) <= MESSAGE_MAX else line[: MESSAGE_MAX - 1] + "…"


# ---------------------------------------------------------------------------
# Что показать на панели


def format_power(watts: float | None) -> str:
    """'14 Вт' / '3,2 Вт' ('14 W' / '3.2 W') или '' без значения."""
    if watts is None:
        return ""
    value = f"{watts:.0f}" if abs(watts) >= 10 else f"{watts:.1f}".replace(".", t("decimal"))
    return f"{value} {t('watts')}"


def panel_view(
    plug: PlugStatus | None = None,
    printer: PrinterStatus | None = None,
    *,
    busy: str | None = None,
    setup: bool = False,
    waiting: list[str] | None = None,
    note: str | None = None,
    now: float | None = None,
    on_since: float | None = None,
    since_exact: bool = False,
    boot_timeout_s: float = DEFAULTS["boot_timeout_s"],
    shutting_down: bool = False,
    shutdown_stuck: bool = False,
) -> dict:
    """Сообщение для страницы панели.

    kind - цвет индикатора (off, ready, print, wait, error); pulse - индикатор мигает (идёт
    загрузка, остывание, выключение или команда); text - главная строка; since - Unix time
    включения розетки, от него страница сама считает «0:25»; until - Unix time, когда
    розетка отключит питание, страница считает «0:42» до него; power - мощность; note -
    второстепенная проблема; action - что сделает кнопка (on, safe_off, cancel, off_now или
    None, тогда кнопки нет), button - её надпись, confirm - вопрос перед действием ("" - без
    вопроса); auto_off - галка «Выключить после печати» (None - не показывать); busy - идёт
    команда; time - когда собрано состояние (страница показывает его в подсказке и в
    предупреждении «нет обновлений с …»). Worker добавляет interval - через сколько секунд
    ждать следующее состояние.

    on_since - когда Worker увидел розетку включённой (для тайм-аута загрузки); since_exact -
    это момент включения, а не первого опроса, и его можно показывать счётчиком.
    shutting_down - принтер только что остывал или выключал систему (Worker, SHUTDOWN_WAIT_S):
    его молчание - это выключение, а не ошибка. shutdown_stuck - макрос дольше SHUTDOWN_WAIT_S
    в состоянии shutdown, а Klipper всё ещё работает: система не выключилась.

    setup - plug_url не задан: панель просит его указать. waiting - узлы, на доступ к которым
    OrcaSlicer ещё не дал разрешения: панель ждёт ответа и предлагает «Повторить».
    """
    now = time.time() if now is None else now
    view = {"command": "state", "kind": "wait", "pulse": False, "text": "", "since": None,
            "until": None, "power": "", "note": "", "action": None, "button": "",
            "confirm": "", "auto_off": None, "busy": False,
            "time": time.strftime("%H:%M:%S", time.localtime(now))}
    if busy:
        view.update(kind="wait", pulse=True, text=busy, busy=True)
        return view
    if setup:
        view.update(kind="wait", text=t("setup_needed"),
                    note=t("setup_hint", example=SETUP_EXAMPLE))
        return view
    if waiting:
        view.update(kind="wait", text=t("permission_needed", hosts=", ".join(waiting)),
                    note=t("permission_hint"), action="retry", button=t("retry"))
        return view

    plug_ok = plug is not None and plug.reachable
    plug_on = plug_ok and plug.on
    printer_up = printer is not None and printer.reachable
    # Питание после выключения системы снимет служба на принтере, если принтер включён через
    # розетку; иначе оно останется.
    after = t("after_plug") if plug_on else t("after_no_plug")

    def act(action: str, confirm_key: str = "", **params) -> None:
        button = {"on": "turn_on", "cancel": "cancel"}.get(action, "turn_off")
        view.update(action=action, button=t(button),
                    confirm=t(confirm_key, **params) if confirm_key else "")

    def off_now(confirm_key: str) -> None:
        """Без остывания: систему выключает Moonraker, а если его нет - розетка сразу."""
        if printer_up or plug_on:
            act("off_now", confirm_key, after=after)

    notes = [note] if note else []
    if plug is not None and not plug.reachable:
        notes.append(plug.error)
    elif plug_ok and not plug.on and printer_up:
        notes.append(t("plug_off_printer_answers"))
    if plug_on:
        view["power"] = format_power(plug.power)

    def finish() -> dict:
        view["note"] = " · ".join(n for n in notes if n)
        return view

    # «Выключен» - только когда розетка выключена и принтер правда молчит.
    if plug_ok and not plug.on and not printer_up:
        view.update(kind="off", text=t("printer_off"))
        act("on")
        return finish()

    # Klipper готов и его состояние известно - главное то, что он делает.
    printer_ready = printer_up and printer.klippy_state == "ready" and not printer.error
    printer_down = (not printer_up or shutting_down
                    or (printer_ready and printer.power_off == "shutdown"))

    # Таймер розетки идёт. Если принтер выключается или молчит, или до отключения меньше
    # PLUG_TIMER_SHOW_S, - отсчёт: питание вот-вот пропадёт, отменять нечего. Долгий таймер
    # (свой Auto OFF у розетки) не заслоняет печать: время отключения - припиской.
    if plug_on and plug.off_at is not None:
        if printer_down or plug.off_at - now <= PLUG_TIMER_SHOW_S:
            view.update(kind="wait", pulse=True, text=t("power_off_in"), until=plug.off_at)
            return finish()
        notes.append(t("plug_timer", time=time.strftime("%H:%M", time.localtime(plug.off_at))))

    # Система выключается: Klipper и Moonraker останавливаются раньше, чем служба на принтере
    # ставит таймер розетки, и их «не готов» или молчание - не ошибка. Кнопки нет: принтер
    # и так выключается.
    if shutting_down and not printer_ready:
        view.update(kind="wait", pulse=True, text=t("shutting_down"))
        return finish()

    if printer is None:  # принтер не опрашивается (moonraker_url пуст)
        if plug_on:
            view.update(kind="ready", text=t("printer_on"))
            act("off_now", "confirm_off_plain")
        else:
            view.update(kind="error", text=t("no_data"))
        return finish()

    booting = on_since is None or now - on_since < boot_timeout_s
    since = on_since if since_exact else None

    if printer_up and printer.klippy_state == "ready" and printer.error:
        # Klipper готов, но запрос состояния не прошёл: печатает ли он - неизвестно, и
        # кнопка могла бы выключить его посреди печати. Следующий опрос - через 2 с.
        view.update(kind="wait", text=t("no_status"))
        notes.append(printer.error)
    elif printer_up and printer.klippy_state == "ready":
        view["auto_off"] = printer.auto_off
        max_temp = printer.max_temp if printer.max_temp is not None else 50.0
        limit = f"{max_temp:g}"
        # Сопло уже холоднее порога: остывать нечему, макрос выключит систему на следующем
        # шаге (через 1-10 с). Во время печати (выключение после неё) - ещё ждём печать.
        cooled = (printer.power_off == "cooling" and printer.nozzle is not None
                  and printer.nozzle < max_temp
                  and printer.print_state not in ("printing", "paused"))
        if printer.power_off == "shutdown" and shutdown_stuck:
            # Moonraker не выключил систему (например, нет прав): так бы и висело.
            view.update(kind="error", text=t("shutdown_failed"), auto_off=None)
            notes.append(t("shutdown_failed_hint"))
        elif printer.power_off == "shutdown" or cooled:
            view.update(kind="wait", pulse=True, text=t("shutting_down"), auto_off=None)
        elif printer.power_off == "cooling":
            temp = f"{printer.nozzle:.0f}" if printer.nozzle is not None else "?"
            view.update(kind="wait", pulse=True, text=t("cooling", temp=temp, limit=limit))
            act("cancel")
        elif printer.print_state in ("printing", "paused"):
            percent = ("" if printer.progress is None
                       else t("percent", value=f"{printer.progress * 100:.0f}"))
            if printer.print_state == "printing":
                view.update(kind="print", text=t("printing", percent=percent))
            else:
                view.update(kind="wait", text=t("paused", percent=percent))
            if printer.power_off is not None:
                act("cancel_off", "confirm_cancel_off", limit=limit, after=after)
            else:
                off_now("confirm_off_printing")
        else:
            view.update(kind="ready", text=t("ready"))
            if printer.power_off is not None:
                act("safe_off", "confirm_safe_off", limit=limit, after=after)
            else:
                off_now("confirm_off_no_cooling")
    elif printer_up and printer.klippy_state in ("error", "shutdown"):
        text = (t("klipper_error_message", message=printer.message) if printer.message
                else t("klipper_error"))
        view.update(kind="error", text=text)
        off_now("confirm_off_no_cooling")
    elif printer_up:  # startup, disconnected: Moonraker уже есть, Klipper ещё нет
        # startup - Klipper запускается (после включения, RESTART, FIRMWARE_RESTART, правки
        # конфига): это не ошибка, сколько бы ни работал принтер.
        if booting or printer.klippy_state == "startup":
            view.update(kind="wait", pulse=True, text=t("klipper_starting"), since=since)
        else:
            view.update(kind="error", text=t("klipper_not_ready", state=printer.klippy_state))
        off_now("confirm_off_no_cooling")
    elif plug_on and booting:
        view.update(kind="wait", pulse=True, text=t("booting"), since=since)
        off_now("confirm_off_unreachable")
    else:
        view.update(kind="error", text=t("no_printer"))
        if printer.error and not notes:
            notes.append(printer.error)
        off_now("confirm_off_unreachable")
    return finish()


# ---------------------------------------------------------------------------
# Фоновый поток: опрос розетки и принтера, команды


class Worker:
    """Один фоновый поток: опрашивает розетку и принтер и выполняет команды из очереди.

    Опрос раз в poll_seconds, а пока индикатор мигает (загрузка, остывание, выключение,
    команда) - раз в FAST_POLL_S. Результат уходит в post(view): UiDockPanel.post() передаёт
    его в UI-поток сам (CallAfter), поэтому звать его из этого потока можно.
    """

    def __init__(self, settings: Settings, post: Callable[[dict], None]):
        self.settings = settings
        self.post = post
        self.plug = PlugClient(settings.plug_url)
        self.printer = PrinterClient(settings.moonraker_url) if settings.moonraker_url else None
        self._queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._wait = settings.poll_seconds
        self._last_on: bool | None = None
        self._on_since: float | None = None
        self._since_exact = False
        self._note: str | None = None  # ошибка последней команды, показывается один раз
        # Когда принтер в последний раз был виден остывающим или выключающим систему (или
        # плагин сам выключил систему): см. SHUTDOWN_WAIT_S.
        self._power_off_seen: float | None = None
        self._shutdown_since: float | None = None  # с какого опроса макрос в shutdown
        self._last_shown: tuple | None = None  # что было на панели в прошлый раз
        self._waiting: list[str] = []  # узлы без разрешения OrcaSlicer: ждём «Повторить»

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="printer-power", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._queue.put(("stop", None))

    def refresh(self) -> None:
        self._queue.put(("refresh", None))

    def action(self, name: str) -> None:
        if name in ACTIONS:
            self._queue.put(("action", name))

    def auto_off(self, enabled: bool) -> None:
        self._queue.put(("auto_off", bool(enabled)))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                command, arg = self._queue.get(timeout=self._wait)
            except queue.Empty:
                command, arg = "refresh", None
            if command == "stop" or self._stop.is_set():
                break
            try:
                if command == "action":
                    self._action(str(arg))
                elif command == "auto_off" and self._network_ok():
                    self._command(lambda: self._printer().gcode(
                        f"AUTO_OFF ENABLE={1 if arg else 0}"))
                view = self._read()
            except Exception as exc:  # поток не должен умирать: ошибку видно на панели
                view = panel_view(note=t("plugin_error", error=exc))
            # Пока что-то идёт (мигает) - часто; после смены состояния - тоже: промежуточное
            # состояние (перезапуск Klipper, выключение) не висит до следующего обычного опроса.
            shown = (view.get("kind"), view.get("text"), view.get("action"))
            changed, self._last_shown = shown != self._last_shown, shown
            self._wait = (FAST_POLL_S if view.get("pulse") or changed
                          else self.settings.poll_seconds)
            view["interval"] = self._wait  # по нему страница замечает, что обновления пропали
            self.post(view)

    def _origins(self) -> list[str]:
        """Узлы из настроек в виде scheme://host, без повторов."""
        origins = []
        for url in (self.settings.plug_url, self.settings.moonraker_url):
            origin = url_origin(url) if url else ""
            if origin and origin not in origins:
                origins.append(origin)
        return origins

    def _network_ok(self) -> bool:
        """Можно ли обращаться к розетке и принтеру: plug_url задан и права есть.

        Права проверяются перед каждым опросом (если их отозвали, опрос остановится с одним
        вопросом OrcaSlicer, а не с вопросом на каждый запрос). После отказа проверка не
        повторяется до кнопки «Повторить»: каждый отказ вне UI-потока - новый вопрос.
        """
        if not self.settings.plug_url or self._waiting:
            return False
        self._waiting = [o for o in self._origins() if not ensure_network_permission(o)]
        return not self._waiting

    def _printer(self) -> PrinterClient:
        if self.printer is None:
            raise PrinterError(t("no_printer"))
        return self.printer

    def _command(self, run: Callable[[], None]) -> bool:
        try:
            run()
        except ServiceError as exc:
            self._note = t("command_failed", error=exc)
            return False
        return True

    def _action(self, name: str) -> None:
        if name == "retry":
            self._waiting = []  # _read() спросит права заново
            return
        if not self._network_ok():
            return
        busy = panel_view(busy=t({"on": "turning_on", "cancel": "cancelling"}.get(name,
                                                                                "turning_off")))
        # Новых состояний не будет, пока идёт команда: страница не должна считать панель
        # зависшей раньше, чем команда могла бы закончиться (отмена печати - до минуты).
        limit = GCODE_TIMEOUT_S + (CANCEL_TIMEOUT_S if name == "cancel_off" else 0)
        busy["interval"] = (limit + 10) / 3  # страница ждёт 3 интервала
        self.post(busy)
        if name == "on":
            if self._command(lambda: self.plug.set(True)):
                self._on_since, self._since_exact, self._last_on = time.time(), True, True
                self._power_off_seen = None
        elif name == "safe_off":
            self._command(lambda: self._printer().gcode("POWER_OFF_SAFE"))
        elif name == "cancel_off":
            # POWER_OFF_SAFE - даже если отмена вернула ошибку: с холодным соплом CANCEL_PRINT
            # падает на откате в PRINT_END, когда печать уже сброшена. Если и он не прошёл,
            # на панели будет его ошибка.
            self._command(lambda: self._printer().gcode("CANCEL_PRINT",
                                                        timeout=CANCEL_TIMEOUT_S))
            self._command(lambda: self._printer().gcode("POWER_OFF_SAFE"))
        elif name == "cancel":
            self._command(lambda: self._printer().gcode("POWER_OFF_CANCEL"))
        elif name == "off_now":
            self._off_now()
        self._stop.wait(SETTLE_S)

    def _off_now(self) -> None:
        """Без остывания. Если Moonraker отвечает - выключение системы, а питание потом
        снимет служба printer-plug-off на принтере (если принтер включён через розетку);
        если не отвечает - розетка сразу."""
        if self.printer is not None:
            try:
                self.printer.server_info()
            except PrinterError:
                pass
            else:
                try:
                    self.printer.machine_shutdown()
                except ServiceError:
                    pass  # Moonraker может не успеть ответить: он уже выключается
                self._power_off_seen = time.time()
                return
        self._command(lambda: self.plug.set(False))

    def _read(self) -> dict:
        if not self.settings.plug_url:  # не настроен: никуда не обращаться
            return panel_view(setup=True)
        if not self._network_ok():
            return panel_view(waiting=self._waiting)
        now = time.time()
        plug = read_plug(self.plug)
        if plug.reachable:
            if not plug.on:
                self._on_since, self._since_exact = None, False
            elif self._last_on is False:  # увидели включение - знаем его время
                self._on_since, self._since_exact = now, True
            elif self._on_since is None:  # уже была включена при первом опросе
                self._on_since, self._since_exact = now, False
            self._last_on = plug.on

        # Принтер опрашивается всегда, даже когда розетка выключена или не отвечает:
        # панель верит самому принтеру.
        printer = read_printer(self.printer) if self.printer is not None else None
        if plug.reachable and not plug.on:
            self._power_off_seen = None  # питание снято: выключение закончилось
        elif printer is not None and printer.reachable and printer.klippy_state == "ready" \
                and not printer.error:
            self._power_off_seen = now if printer.power_off in ("cooling", "shutdown") else None
        if printer is not None and printer.reachable and printer.klippy_state == "ready" \
                and not printer.error:
            if printer.power_off != "shutdown":
                self._shutdown_since = None
            elif self._shutdown_since is None:
                self._shutdown_since = now
        shutting_down = (self._power_off_seen is not None
                         and now - self._power_off_seen < SHUTDOWN_WAIT_S)
        shutdown_stuck = (self._shutdown_since is not None
                          and now - self._shutdown_since >= SHUTDOWN_WAIT_S)
        note, self._note = self._note, None
        return panel_view(plug, printer, note=note, now=now, on_since=self._on_since,
                          since_exact=self._since_exact,
                          boot_timeout_s=self.settings.boot_timeout_s,
                          shutting_down=shutting_down, shutdown_stuck=shutdown_stuck)


# ---------------------------------------------------------------------------
# Страница панели

PAGE = """
<style>
  /* Узкая панель (сбоку, под вкладками настроек) - несколько строк: состояние, подробности,
     предупреждение, галка и кнопка. Широкая (внизу под 3D-видом) - одна строка. */
  html, body { margin: 0; height: 100%; }
  body { font-size: 13px; overflow-x: hidden; overflow-y: auto; }
  .panel { display: flex; flex-direction: column; gap: 4px; padding: 6px 10px;
           box-sizing: border-box; min-height: 100%; justify-content: center; }
  .status { display: flex; align-items: flex-start; gap: 8px; min-width: 0; }
  .dot { width: 10px; height: 10px; border-radius: 50%; flex: none; margin-top: 3px;
         background: #9ca3af; }
  .dot.off { background: #9ca3af; }
  .dot.ready { background: #22c55e; box-shadow: 0 0 0 3px rgba(34, 197, 94, .25); }
  .dot.print { background: #3b82f6; box-shadow: 0 0 0 3px rgba(59, 130, 246, .25); }
  .dot.wait { background: #f59e0b; }
  .dot.error { background: #ef4444; }
  .dot.pulse { animation: pulse 1.2s ease-in-out infinite; }
  @keyframes pulse {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: .25; transform: scale(.6); }
  }
  #text { overflow-wrap: anywhere; min-width: 0; }
  #text.ready { font-weight: 600; }
  #elapsed { flex: none; }
  .muted { color: var(--orca-muted); }
  #details, #stale { padding-left: 18px; overflow-wrap: anywhere; }
  #details:empty, #stale:empty { display: none; }
  #stale { color: #ef4444; }
  .panel.stale #text, .panel.stale #elapsed, .panel.stale #details { opacity: .5; }
  .panel.stale .dot { animation: none; opacity: .5; }
  .controls { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
              gap: 4px 10px; }
  .controls[hidden], label[hidden], button[hidden] { display: none; }
  label { display: flex; align-items: center; gap: 4px; }
  button { min-width: 96px; margin-left: auto; }

  @media (min-width: 560px) {
    body { overflow: hidden; }
    .panel { flex-direction: row; align-items: center; gap: 8px; height: 100%; min-height: 0;
             padding: 0 12px; white-space: nowrap; justify-content: flex-start; }
    .status { align-items: center; flex: 0 1 auto; }
    .dot { margin-top: 0; }
    #text { overflow: hidden; text-overflow: ellipsis; }
    #details, #stale { padding-left: 0; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
    #details { flex: 1 1 auto; }
    #details::before, #stale::before { content: "· "; }
    .controls { flex: none; flex-wrap: nowrap; margin-left: auto; }
  }
</style>
<div class="panel" id="bar">
  <div class="status">
    <span id="dot" class="dot wait pulse"></span>
    <span id="text"></span>
    <span id="elapsed" class="muted"></span>
  </div>
  <div id="details" class="muted"></div>
  <div id="stale"></div>
  <div class="controls" id="controls" hidden>
    <label id="autoWrap" hidden><input type="checkbox" id="auto"><span id="autoText"></span></label>
    <button type="button" id="btn" hidden></button>
  </div>
</div>
<script>
(function () {
  // Строки на языке плагина; подставляет page_html().
  var L = __STRINGS__;
  var action = null;
  var confirm = "";
  var since = null;
  var until = null;
  var bar = document.getElementById("bar");
  var dot = document.getElementById("dot");
  var text = document.getElementById("text");
  var elapsed = document.getElementById("elapsed");
  var details = document.getElementById("details");
  var stale = document.getElementById("stale");
  var controls = document.getElementById("controls");
  var autoWrap = document.getElementById("autoWrap");
  var auto = document.getElementById("auto");
  var btn = document.getElementById("btn");
  text.textContent = L.connecting;
  document.getElementById("autoText").textContent = L.auto_off;

  function clock(date) {
    return [date.getHours(), date.getMinutes(), date.getSeconds()]
      .map(function (n) { return String(n).padStart(2, "0"); }).join(":");
  }

  function minutes(s) {  // 0:42, 12:05, 1:02:03
    var mm = String(Math.floor(s / 60) % 60), ss = String(s % 60).padStart(2, "0");
    return s >= 3600 ? Math.floor(s / 3600) + ":" + mm.padStart(2, "0") + ":" + ss
                     : Math.floor(s / 60) + ":" + ss;
  }

  // Когда пришло последнее состояние. Если следующих нет дольше трёх интервалов опроса
  // (но не меньше 15 с: опрос недоступной розетки или принтера сам занимает несколько
  // секунд), надписи на панели устарели - об этом предупреждает красная надпись.
  var lastUpdate = Date.now();
  var lastTime = clock(new Date());
  var staleAfter = 15000;

  function tick() {
    // «0:42» до отключения питания или «0:25» с включения розетки; тикает между опросами.
    var now = Date.now() / 1000;
    if (until !== null)
      elapsed.textContent = minutes(Math.max(0, Math.ceil(until - now)));
    else if (since !== null)
      elapsed.textContent = minutes(Math.max(0, Math.floor(now - since)));
    else
      elapsed.textContent = "";
    var isStale = Date.now() - lastUpdate > staleAfter;
    stale.textContent = isStale ? L.stale.replace("{time}", lastTime) : "";
    bar.classList.toggle("stale", isStale);
  }
  setInterval(tick, 1000);

  orca.onMessage(function (m) {
    if (!m || m.command !== "state")
      return;
    lastUpdate = Date.now();
    lastTime = m.time || clock(new Date());
    if (typeof m.interval === "number")
      staleAfter = Math.max(15000, 3 * m.interval * 1000);
    dot.className = "dot " + m.kind + (m.pulse ? " pulse" : "");
    text.className = m.kind;
    text.textContent = m.text;
    text.title = (m.note ? m.text + "\\n" + m.note : m.text) + "\\n" +
      L.updated.replace("{time}", lastTime);
    since = (typeof m.since === "number") ? m.since : null;
    until = (typeof m.until === "number") ? m.until : null;
    tick();
    details.textContent = [m.power, m.note].filter(Boolean).join(" · ");
    details.title = m.note || "";
    autoWrap.hidden = typeof m.auto_off !== "boolean";
    auto.checked = m.auto_off === true;
    auto.disabled = !!m.busy;
    action = m.action;
    confirm = m.confirm || "";
    btn.hidden = !action && !m.busy;
    btn.disabled = !!m.busy || !action;
    if (action)
      btn.textContent = m.button;
    controls.hidden = autoWrap.hidden && btn.hidden;
  });

  btn.addEventListener("click", function () {
    if (!action)
      return;
    btn.disabled = true;
    orca.postMessage({ command: "action", action: action, confirm: confirm });
  });

  auto.addEventListener("change", function () {
    auto.disabled = true;  // до следующего состояния: в нём галка такая, как на принтере
    orca.postMessage({ command: "auto_off", enabled: auto.checked });
  });

  // post() до того, как страница построена, теряется: состояние запрашивает сама страница.
  orca.postMessage({ command: "ready" });
})();
</script>
"""

PAGE_STRINGS = ("connecting", "stale", "updated", "auto_off")


def panel_height(settings: Settings) -> int:
    """Высота новой панели. Положение и размер, которые пользователь задал мышью, OrcaSlicer
    запоминает сам (window_layout) и при следующем открытии берёт их."""
    if settings.dock == "bottom":
        return settings.panel_height
    return max(settings.panel_height, SIDE_PANEL_HEIGHT)


def page_html() -> str:
    """PAGE со строками на текущем языке (подставляются вместо __STRINGS__)."""
    strings = {key: t(key) for key in PAGE_STRINGS}
    return PAGE.replace("__STRINGS__", json.dumps(strings, ensure_ascii=False))


def app_language() -> str | None:
    """Код языка интерфейса OrcaSlicer ("ru_RU") или None, если его не узнать.

    В 2.5.3 язык отдаёт orca.host.app_info()["language"]; вызывать только из UI-потока.
    """
    if orca is None:
        return None
    try:
        return orca.host.app_info().get("language") or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Capability

if orca is not None:

    class PrinterPower(orca.script.ScriptPluginCapabilityBase):
        """Script: Run открывает панель; при загрузке плагина она открывается сама."""

        panel = None
        worker: Worker | None = None
        settings: Settings | None = None
        panel_generation = 0  # чтобы on_close старой панели не стёр ссылку на новую
        panel_language: str | None = None

        def get_name(self):
            return CAPABILITY_NAME

        def get_default_config(self):
            return dict(DEFAULTS)

        def on_load(self):
            self.settings = load_settings(self.get_config())
            self._apply_language()
            self.worker = Worker(self.settings, self._post)
            self.worker.start()
            self._open_panel()

        def on_unload(self):
            if self.worker is not None:
                self.worker.stop()
            self.worker = None
            self.panel = None  # окна плагина OrcaSlicer закрывает сам

        def execute(self):
            # Настройки из вкладки Config применяются здесь: OrcaSlicer не сообщает об их
            # изменении. Если они другие, опрос и панель создаются заново.
            settings = load_settings(self.get_config())
            if self.worker is not None and settings != self.settings:
                self.worker.stop()
                self.worker = None
                old, self.panel = self.panel, None
                if old is not None and old.is_open():
                    old.close()
            if self.worker is None:
                self.on_load()
            elif self.panel is not None and self.panel.is_open():
                self.panel.show()
            else:
                self._open_panel()
            return orca.ExecutionResult.success(t("panel_opened"))

        def _apply_language(self):
            """Язык плагина: из настройки language или как у OrcaSlicer (UI-поток)."""
            settings = self.settings or load_settings(None)
            if settings.language != "auto":
                set_language(settings.language)
                return
            code = app_language()
            if code is not None:  # не узнали - оставить прежний
                set_language(pick_language(code))

        def _open_panel(self):
            self._apply_language()
            settings = self.settings or load_settings(None)
            self.panel_generation += 1
            self.panel_language = current_language()
            self.panel = orca.host.ui.create_dock_panel(
                html=page_html(),
                title=t("panel_title"),
                width=360,
                height=panel_height(settings),
                on_message=self.on_message,
                on_close=functools.partial(self._panel_closed, self.panel_generation),
                dock=settings.dock,
            )

        def _panel_closed(self, generation):
            if generation == self.panel_generation:
                self.panel = None

        def _post(self, view):
            panel = self.panel
            if panel is not None and panel.is_open():
                panel.post(view)

        # UI-поток: только короткие действия, сеть - в Worker.
        def on_message(self, message):
            message = message or {}
            command = message.get("command")
            if self.worker is None:
                return
            if command == "ready":
                # Страница загружена - интерфейс точно готов. Если при загрузке плагина язык
                # не определился (или OrcaSlicer его сменил), панель пересоздаётся на нужном
                # языке: заголовок панели после создания не меняется.
                self._apply_language()
                if self.panel is not None and current_language() != self.panel_language:
                    old, self.panel = self.panel, None
                    old.close()
                    self._open_panel()
                    return
                self.worker.refresh()
            elif command == "action":
                action = message.get("action")
                if action not in ACTIONS:
                    return
                question = str(message.get("confirm") or "")
                if question and action != "on" and self.settings is not None \
                        and self.settings.confirm_off:
                    answer = orca.host.ui.message(
                        question,
                        title=t("panel_title"),
                        buttons="yes_no",
                        icon="question",
                    )
                    if answer != "yes":
                        self.worker.refresh()  # вернуть кнопку в рабочее состояние
                        return
                self.worker.action(action)
            elif command == "auto_off":
                self.worker.auto_off(bool(message.get("enabled")))

    @orca.plugin
    class PrinterPowerPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(PrinterPower)
            # Поток - одним общим диалогом при загрузке: из фонового потока запрос прав
            # показывается асинхронно и первая попытка отклоняется. Сеть здесь не
            # запрашивается: request_permissions работает только при загрузке модуля
            # (OrcaSlicer 2.5.3), а адреса розетки и принтера есть только в настройках, которых
            # здесь ещё не прочитать. Права на них Worker спрашивает сам перед первым запросом
            # (ensure_network_permission). Уже выданные права не спрашиваются.
            orca.request_permissions(threading=True)
