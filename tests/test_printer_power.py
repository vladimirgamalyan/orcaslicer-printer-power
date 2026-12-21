"""Тесты логики плагина Printer Power без OrcaSlicer."""

import errno
import json
import re
import socket
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

import printer_power_any as pp

DEAD_URL = "http://127.0.0.1:9"  # закрытый порт: «принтер выключен»


@pytest.fixture(autouse=True)
def russian():
    """Большинство тестов проверяет русские тексты; английские - отдельно."""
    pp.set_language("ru")
    yield
    pp.set_language("en")


# ---------------------------------------------------------------------------
# Настройки


def test_settings_defaults():
    s = pp.load_settings(None)
    assert s.plug_url == ""  # своих адресов в плагине нет: пользователь задаёт их сам
    assert s.moonraker_url == ""
    assert s.poll_seconds == 5.0
    assert s.boot_timeout_s == 180.0
    assert s.confirm_off is True
    assert s.dock == "bottom"
    assert s.language == "auto"


@pytest.mark.parametrize("raw, expected", [("EN", "en"), ("ru", "ru"), ("de", "de"),
                                           ("zh-tw", "zh_TW"), ("zh", "zh_CN"), ("pt", "pt_BR"),
                                           ("AUTO", "auto"), ("ja", "auto"), ("", "auto"),
                                           (5, "auto")])
def test_settings_language(raw, expected):
    assert pp.load_settings(json.dumps({"language": raw})).language == expected


def test_settings_override_and_trailing_slash():
    s = pp.load_settings(json.dumps({"plug_url": "http://plug.local/", "dock": "right",
                                     "confirm_off": False,
                                     "moonraker_url": "http://printer:7125/"}))
    assert s.plug_url == "http://plug.local"
    assert s.moonraker_url == "http://printer:7125"
    assert (s.dock, s.confirm_off) == ("right", False)


@pytest.mark.parametrize("raw, expected", [
    ("http://192.0.2.10", "http://192.0.2.10"),
    ("  http://192.0.2.10/ ", "http://192.0.2.10"),
    ("192.0.2.10", "http://192.0.2.10"),
    ("plug.local:8080", "http://plug.local:8080"),
    ("https://plug.example", "https://plug.example"),
    ("", ""),
])
def test_settings_url_normalized(raw, expected):
    s = pp.load_settings(json.dumps({"plug_url": raw, "moonraker_url": raw}))
    assert (s.plug_url, s.moonraker_url) == (expected, expected)


def test_settings_ignore_keys_of_old_versions():
    s = pp.load_settings(json.dumps({"ha_url": "http://ha:8123", "switch_entity": "switch.x",
                                     "power_entity": "sensor.y", "off_delay_s": 60}))
    assert s == pp.load_settings(None)


def test_settings_moonraker_can_be_disabled():
    assert pp.load_settings(json.dumps({"moonraker_url": ""})).moonraker_url == ""


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", json.dumps({"poll_seconds": "fast"}),
                                 json.dumps({"poll_seconds": 0}), json.dumps({"dock": "top"}),
                                 json.dumps({"plug_url": 5}), json.dumps({"panel_height": 3}),
                                 json.dumps({"boot_timeout_s": 1})])
def test_settings_bad_values_fall_back(raw):
    assert pp.load_settings(raw) == pp.load_settings(None)


# ---------------------------------------------------------------------------
# Мелкие функции


@pytest.mark.parametrize("value, expected", [(14.0, "14 Вт"), (123.6, "124 Вт"),
                                             (3.25, "3,2 Вт"), (0, "0,0 Вт"), (None, "")])
def test_format_power(value, expected):
    assert pp.format_power(value) == expected


def test_short_message():
    assert pp.short_message("") == ""
    assert pp.short_message("  MCU 'mcu' shutdown: Timer too close\nOnce the underlying...") == \
        "MCU 'mcu' shutdown: Timer too close"
    long = "x" * 300
    assert len(pp.short_message(long)) == pp.MESSAGE_MAX
    assert pp.short_message(long).endswith("…")


# ---------------------------------------------------------------------------
# Панель

NOW = 1_800_000_000.0

PLUG_ON = pp.PlugStatus(reachable=True, on=True, power=14.0)
PLUG_OFF = pp.PlugStatus(reachable=True, on=False, power=0.0)
PLUG_DEAD = pp.PlugStatus(reachable=False, error="розетка не отвечает: нет ответа")
READY = pp.PrinterStatus(reachable=True, klippy_state="ready", print_state="standby",
                         nozzle=25.0, auto_off=False, power_off="", max_temp=50.0)
DOWN = pp.PrinterStatus(reachable=False, error="принтер не отвечает: нет ответа")


def ready(**changes):
    return pp.PrinterStatus(**{**READY.__dict__, **changes})


def view(plug, printer, **kwargs):
    kwargs.setdefault("on_since", NOW - 3600)
    return pp.panel_view(plug, printer, now=NOW, **kwargs)


def test_view_plug_off():
    for printer in (DOWN, None):
        v = view(PLUG_OFF, printer)
        assert (v["kind"], v["text"], v["action"], v["button"], v["power"]) == \
            ("off", "Принтер выключен", "on", "Включить", "")
        assert (v["pulse"], v["confirm"], v["auto_off"]) == (False, "", None)


def test_view_plug_off_but_printer_answers():
    v = view(PLUG_OFF, READY)
    assert (v["kind"], v["text"]) == ("ready", "Готов к печати")
    assert v["note"] == "розетка выключена, но принтер отвечает"
    assert v["action"] == "safe_off"


def test_view_ready_offers_safe_off():
    v = view(PLUG_ON, READY)
    assert (v["kind"], v["pulse"], v["text"], v["since"], v["power"]) == \
        ("ready", False, "Готов к печати", None, "14 Вт")
    assert (v["action"], v["button"]) == ("safe_off", "Выключить")
    assert "ниже 50 °C" in v["confirm"]
    assert v["confirm"].endswith("затем принтер выключит систему. После этого розетка снимет "
                                 "питание.")
    assert v["auto_off"] is False


def test_view_ready_without_macros_offers_off_now():
    v = view(PLUG_ON, ready(auto_off=None, power_off=None, max_temp=None))
    assert (v["action"], v["auto_off"]) == ("off_now", None)
    assert "После этого розетка снимет питание." in v["confirm"]


@pytest.mark.parametrize("print_state", ["standby", "complete", "cancelled", "error", None])
def test_view_ready_after_any_finished_job(print_state):
    assert view(PLUG_ON, ready(print_state=print_state))["text"] == "Готов к печати"


def test_view_printing_and_paused():
    v = view(PLUG_ON, ready(print_state="printing", progress=0.634, auto_off=True))
    assert (v["kind"], v["text"], v["auto_off"]) == ("print", "Печатает · 63 %", True)
    assert (v["action"], v["button"]) == ("cancel_off", "Выключить")
    assert "Идёт печать. Отменить её и выключить" in v["confirm"]
    assert "ниже 50 °C" in v["confirm"]
    v = view(PLUG_ON, ready(print_state="paused"))
    assert (v["kind"], v["text"], v["pulse"], v["action"]) == ("wait", "Пауза", False, "cancel_off")


def test_view_printing_without_macros_offers_off_now():
    v = view(PLUG_ON, ready(print_state="printing", auto_off=None, power_off=None, max_temp=None))
    assert v["action"] == "off_now"
    assert "Идёт печать. Прервать её" in v["confirm"]


def test_view_cooling_offers_cancel():
    v = view(PLUG_ON, ready(power_off="cooling", nozzle=87.4, auto_off=True))
    assert (v["kind"], v["pulse"]) == ("wait", True)
    assert v["text"] == "Остывает перед выключением · сопло 87\u00a0→\u00a050\u00a0°C"
    assert (v["action"], v["button"], v["confirm"]) == ("cancel", "Отменить", "")
    assert v["auto_off"] is True


def test_view_shutting_down():
    v = view(PLUG_ON, ready(power_off="shutdown", auto_off=True))
    assert (v["text"], v["pulse"], v["action"], v["auto_off"]) == \
        ("Система выключается…", True, None, None)


def test_view_cooling_with_cold_nozzle_is_shutting_down():
    # Сопло уже холоднее порога: макрос выключит систему на следующем шаге, отменять нечего.
    v = view(PLUG_ON, ready(power_off="cooling", nozzle=31.0, auto_off=True))
    assert (v["text"], v["pulse"], v["action"], v["auto_off"]) == \
        ("Система выключается…", True, None, None)
    # Выключение после печати ждёт её конца: это ещё остывание, его можно отменить.
    v = view(PLUG_ON, ready(power_off="cooling", nozzle=31.0, print_state="printing"))
    assert (v["text"][:10], v["action"]) == ("Остывает п", "cancel")


TRANSIENT = [  # что отвечает принтер, пока его система выключается
    DOWN,
    pp.PrinterStatus(reachable=True, klippy_state="disconnected"),
    pp.PrinterStatus(reachable=True, klippy_state="shutdown", message="Klipper shutdown"),
    pp.PrinterStatus(reachable=True, klippy_state="startup"),
]


def test_view_shutting_down_hides_transient_states():
    for printer in TRANSIENT:
        v = view(PLUG_ON, printer, shutting_down=True)
        assert (v["kind"], v["text"], v["pulse"]) == ("wait", "Система выключается…", True)
        assert (v["action"], v["button"], v["note"], v["power"]) == (None, "", "", "14 Вт")
        # Без признака выключения это ошибки с кнопкой «Выключить».
        assert view(PLUG_ON, printer)["action"] == "off_now"


def test_view_shutting_down_yields_to_plug_and_printer():
    timer = pp.PlugStatus(reachable=True, on=True, power=13.0, off_at=NOW + 25)
    assert view(timer, DOWN, shutting_down=True)["text"] == "Питание отключится через"
    assert view(PLUG_OFF, DOWN, shutting_down=True)["text"] == "Принтер выключен"
    # Принтер снова готов (выключение отменили или оно не прошло) - верим ему.
    assert view(PLUG_ON, READY, shutting_down=True)["text"] == "Готов к печати"


def test_view_plug_timer_counts_down():
    plug = pp.PlugStatus(reachable=True, on=True, power=8.0, off_at=NOW + 42)
    for printer in (DOWN, ready(power_off="shutdown")):
        v = view(plug, printer)
        assert (v["text"], v["until"], v["pulse"], v["action"]) == \
            ("Питание отключится через", NOW + 42, True, None)
        assert v["power"] == "8,0 Вт"


def test_view_booting_counts_from_switch_on():
    v = view(PLUG_ON, DOWN, on_since=NOW - 30, since_exact=True)
    assert (v["kind"], v["pulse"], v["text"], v["since"]) == \
        ("wait", True, "Загружается…", NOW - 30)
    assert (v["action"], v["power"]) == ("off_now", "14 Вт")
    assert v["confirm"] == "Принтер не отвечает. Выключить питание сразу?"


def test_view_booting_without_known_switch_time_has_no_counter():
    v = view(PLUG_ON, DOWN, on_since=NOW - 30, since_exact=False)
    assert (v["text"], v["since"]) == ("Загружается…", None)


def test_view_boot_timeout_turns_into_error():
    v = view(PLUG_ON, DOWN, on_since=NOW - 600, since_exact=True)
    assert (v["kind"], v["pulse"], v["text"]) == ("error", False, "Нет связи с принтером")
    assert v["note"] == DOWN.error
    assert (v["since"], v["action"]) == (None, "off_now")


def test_view_klipper_starting():
    starting = pp.PrinterStatus(reachable=True, klippy_state="startup")
    v = view(PLUG_ON, starting, on_since=NOW - 40, since_exact=True)
    assert (v["kind"], v["pulse"], v["text"], v["since"]) == \
        ("wait", True, "Klipper запускается…", NOW - 40)
    assert v["action"] == "off_now"
    # Перезапуск Klipper (RESTART, правка конфига) у давно работающего принтера - не ошибка.
    v = view(PLUG_ON, starting, on_since=NOW - 600)
    assert (v["kind"], v["pulse"], v["text"], v["since"]) == \
        ("wait", True, "Klipper запускается…", None)
    # А Klipper, который так и не подключился к Moonraker, - ошибка.
    v = view(PLUG_ON, pp.PrinterStatus(reachable=True, klippy_state="disconnected"),
             on_since=NOW - 600)
    assert (v["kind"], v["pulse"]) == ("error", False)
    assert "disconnected" in v["text"]


def test_view_no_status_has_no_button():
    # Klipper готов, но запрос состояния не прошёл: может идти печать - кнопки нет.
    printer = pp.PrinterStatus(reachable=True, klippy_state="ready",
                               error="принтер не отвечает: нет ответа")
    v = view(PLUG_ON, printer)
    assert (v["kind"], v["text"], v["action"], v["auto_off"]) == \
        ("wait", "Нет данных от принтера", None, None)
    assert v["note"] == "принтер не отвечает: нет ответа"
    # Во время выключения это - выключение.
    assert view(PLUG_ON, printer, shutting_down=True)["text"] == "Система выключается…"


def test_view_long_plug_timer_does_not_hide_printing():
    """Свой Auto OFF у розетки (часы) не заслоняет печать: время отключения - припиской."""
    eight_h = pp.PlugStatus(reachable=True, on=True, power=140.0, off_at=NOW + 8 * 3600)
    clock = time.strftime("%H:%M", time.localtime(NOW + 8 * 3600))
    v = view(eight_h, ready(print_state="printing", progress=0.42))
    assert (v["text"], v["until"], v["action"]) == ("Печатает · 42 %", None, "cancel_off")
    assert v["note"] == f"розетка выключится в {clock}"
    v = view(eight_h, pp.PrinterStatus(reachable=True, klippy_state="error", message="x"))
    assert (v["text"], v["note"]) == ("Ошибка Klipper: x", f"розетка выключится в {clock}")
    # Принтер молчит или выключается - отсчёт, даже долгий.
    for printer, kwargs in ((DOWN, {}), (ready(power_off="shutdown"), {}),
                            (pp.PrinterStatus(reachable=True, klippy_state="disconnected"),
                             {"shutting_down": True})):
        v = view(eight_h, printer, **kwargs)
        assert (v["text"], v["until"]) == ("Питание отключится через", NOW + 8 * 3600)
    # До отключения меньше 5 минут - отсчёт и во время печати: питание вот-вот пропадёт.
    soon = pp.PlugStatus(reachable=True, on=True, power=140.0, off_at=NOW + 240)
    assert view(soon, ready(print_state="printing"))["text"] == "Питание отключится через"


def test_view_shutdown_stuck():
    v = view(PLUG_ON, ready(power_off="shutdown"), shutdown_stuck=True)
    assert (v["kind"], v["text"], v["pulse"], v["action"]) == \
        ("error", "Система не выключилась", False, None)
    assert "RESTART" in v["note"]


def test_view_klipper_error():
    printer = pp.PrinterStatus(reachable=True, klippy_state="shutdown",
                               message="MCU 'mcu' shutdown: Timer too close")
    v = view(PLUG_ON, printer)
    assert (v["kind"], v["text"]) == ("error", "Ошибка Klipper: MCU 'mcu' shutdown: Timer too close")
    assert v["action"] == "off_now"
    assert "Остудить сопло принтер сейчас не сможет" in v["confirm"]


def test_view_plug_unreachable_but_printer_ready():
    v = view(PLUG_DEAD, READY)
    assert (v["text"], v["note"]) == ("Готов к печати", "розетка не отвечает: нет ответа")
    assert v["action"] == "safe_off"  # принтер выключит систему, питание останется
    assert v["confirm"].endswith("поэтому питание останется: выключите его выключателем.")
    v = view(PLUG_DEAD, ready(print_state="printing"))
    assert v["action"] == "cancel_off"


def test_view_klipper_error_without_plug_still_shuts_system_down():
    printer = pp.PrinterStatus(reachable=True, klippy_state="shutdown", message="x")
    for plug in (PLUG_DEAD, PLUG_OFF):
        v = view(plug, printer)
        assert v["action"] == "off_now"  # Moonraker отвечает: он и выключит систему
        assert "питание останется" in v["confirm"]


def test_view_plug_and_printer_unreachable():
    v = view(PLUG_DEAD, DOWN)
    assert (v["kind"], v["text"], v["note"], v["action"]) == \
        ("error", "Нет связи с принтером", "розетка не отвечает: нет ответа", None)


def test_view_without_printer_polling():
    v = view(PLUG_ON, None)
    assert (v["text"], v["action"]) == ("Принтер включён", "off_now")
    assert v["confirm"] == "Выключить питание принтера?"
    v = view(PLUG_DEAD, None)
    assert (v["kind"], v["text"], v["note"]) == ("error", "Нет данных", PLUG_DEAD.error)


def test_view_command_note():
    v = view(PLUG_ON, READY, note="команда не прошла: x")
    assert v["note"] == "команда не прошла: x"
    v = view(PLUG_DEAD, READY, note="команда не прошла: x")
    assert v["note"] == "команда не прошла: x · розетка не отвечает: нет ответа"


def test_view_setup_needed():
    v = pp.panel_view(setup=True)
    assert (v["kind"], v["pulse"], v["action"], v["auto_off"]) == ("wait", False, None, None)
    assert v["text"] == "Укажите адрес розетки (plug_url)"
    assert pp.SETUP_EXAMPLE in v["note"]
    assert "Config" in v["note"]
    assert json.loads(pp.SETUP_EXAMPLE).keys() == {"plug_url", "moonraker_url"}


def test_view_waiting_for_permission():
    v = pp.panel_view(waiting=["http://192.0.2.10", "http://192.0.2.20"])
    assert v["text"] == "Ждёт разрешения на доступ к сети: http://192.0.2.10, http://192.0.2.20"
    assert (v["action"], v["button"], v["confirm"]) == ("retry", "Повторить", "")
    assert "Plugins → Permissions" in v["note"]


def test_view_busy():
    v = view(None, None, busy="Включаю…")
    assert (v["busy"], v["pulse"], v["action"], v["kind"]) == (True, True, None, "wait")


# ---------------------------------------------------------------------------
# Заглушка розетки Shelly и Moonraker


class Fake:
    def __init__(self):
        self.plug = {"id": 0, "output": True, "apower": 14.0}
        self.plug_calls = []
        self.server_info = {"klippy_connected": True, "klippy_state": "ready"}
        self.printer_info = {"state": "ready", "state_message": "Printer is ready"}
        self.status = {"print_stats": {"state": "standby"}, "display_status": {"progress": 0.0},
                       "virtual_sdcard": {"progress": 0.0}, "extruder": {"temperature": 24.6},
                       "gcode_macro AUTO_OFF": {"enabled": False},
                       "gcode_macro _POWER_OFF": {"state": "", "max_temp": 50}}
        self.queries = []
        self.scripts = []
        self.shutdowns = 0
        self.cancel_error = ""
        self.console = []  # /server/gcode_store
        self.requests = 0  # сколько запросов пришло всего
        self.moonraker_down = False  # Moonraker уже остановлен, розетка ещё отвечает
        self.query_fails = False  # /printer/objects/query отвечает ошибкой


@pytest.fixture
def fake():
    data = Fake()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, code, body=None):
            raw = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            data.requests += 1
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if data.moonraker_down and not url.path.startswith("/rpc/"):
                self._reply(503, {"error": "stopped"})
            elif url.path == "/rpc/Switch.GetStatus":
                self._reply(200, data.plug)
            elif url.path == "/rpc/Switch.Set":
                data.plug_calls.append(query)
                was_on = data.plug["output"]
                data.plug["output"] = query["on"] == "true"
                if "toggle_after" in query:
                    data.plug.update(timer_started_at=time.time(),
                                     timer_duration=float(query["toggle_after"]))
                self._reply(200, {"was_on": was_on})
            elif url.path == "/server/info":
                self._reply(200, {"result": data.server_info})
            elif url.path == "/printer/info":
                self._reply(200, {"result": data.printer_info})
            elif url.path == "/server/gcode_store":
                self._reply(200, {"result": {"gcode_store": data.console}})
            elif url.path == "/printer/objects/query" and data.query_fails:
                self._reply(503, {"error": "Klippy Request Timed Out"})
            elif url.path == "/printer/objects/query":
                data.queries.append(query)
                self._reply(200, {"result": {"eventtime": 1.0, "status": data.status}})
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self):
            data.requests += 1
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            if self.path == "/printer/gcode/script":
                script = body["script"]
                data.scripts.append(script)
                data.console.append({"type": "command", "message": script})

                def refuse(text):  # как настоящий Moonraker: текст ошибки только в консоли
                    data.console.append({"type": "response", "message": "!! " + text})
                    self._reply(400, {"error": {"code": 400, "message": "Unknown"}})
                if script.startswith("AUTO_OFF ENABLE="):
                    data.status["gcode_macro AUTO_OFF"]["enabled"] = script.endswith("1")
                elif script == "CANCEL_PRINT":
                    data.status["print_stats"]["state"] = "standby"
                    if data.cancel_error:
                        return refuse(data.cancel_error)
                elif script == "POWER_OFF_SAFE":
                    if data.status["print_stats"]["state"] in ("printing", "paused"):
                        return refuse("Error evaluating 'gcode_macro POWER_OFF_SAFE:gcode': "
                                      "gcode.CommandError: POWER_OFF_SAFE: a print is in progress.")
                    data.status["gcode_macro _POWER_OFF"]["state"] = "cooling"
                elif script == "POWER_OFF_CANCEL":
                    data.status["gcode_macro _POWER_OFF"]["state"] = ""
                self._reply(200, {"result": "ok"})
            elif self.path == "/machine/shutdown":
                data.shutdowns += 1
                self._reply(200, {"result": "ok"})
            else:
                self._reply(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    data.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield data
    server.shutdown()
    server.server_close()


# ---------------------------------------------------------------------------
# Розетка


def test_plug_status_and_set(fake):
    client = pp.PlugClient(fake.url)
    assert pp.read_plug(client) == pp.PlugStatus(reachable=True, on=True, power=14.0)
    client.set(False)
    client.set(True, toggle_after=60)
    assert fake.plug_calls == [{"id": "0", "on": "false"},
                               {"id": "0", "on": "true", "toggle_after": "60"}]
    status = pp.read_plug(client)
    assert status.on is True
    assert abs(status.off_at - (time.time() + 60)) < 3


def test_plug_timer_of_switched_off_plug_is_not_power_off(fake):
    fake.plug.update(output=False, timer_started_at=time.time(), timer_duration=60)
    assert pp.read_plug(pp.PlugClient(fake.url)).off_at is None


def test_plug_bad_answer(fake):
    fake.plug = {"id": 0}
    status = pp.read_plug(pp.PlugClient(fake.url))
    assert (status.reachable, status.error) == (False, "непонятный ответ розетки")


def test_plug_unreachable():
    status = pp.read_plug(pp.PlugClient(DEAD_URL, timeout=1))
    assert status.reachable is False
    assert status.error.startswith("розетка не отвечает")


# ---------------------------------------------------------------------------
# Принтер


def test_printer_ready(fake):
    status = pp.read_printer(pp.PrinterClient(fake.url))
    assert status == pp.PrinterStatus(reachable=True, klippy_state="ready", print_state="standby",
                                      nozzle=24.6, auto_off=False, power_off="", max_temp=50.0)
    assert fake.queries == [{"print_stats": "state", "display_status": "progress",
                             "virtual_sdcard": "progress", "extruder": "temperature",
                             "gcode_macro AUTO_OFF": "enabled",
                             "gcode_macro _POWER_OFF": "state,max_temp"}]


def test_printer_without_power_macros(fake):
    del fake.status["gcode_macro AUTO_OFF"], fake.status["gcode_macro _POWER_OFF"]
    status = pp.read_printer(pp.PrinterClient(fake.url))
    assert (status.auto_off, status.power_off, status.max_temp) == (None, None, None)


def test_printer_printing_progress_falls_back_to_sdcard(fake):
    fake.status["print_stats"]["state"] = "printing"
    fake.status["virtual_sdcard"]["progress"] = 0.42
    status = pp.read_printer(pp.PrinterClient(fake.url))
    assert (status.print_state, status.progress) == ("printing", 0.42)
    fake.status["display_status"]["progress"] = 0.5  # M73 из OrcaSlicer важнее
    assert pp.read_printer(pp.PrinterClient(fake.url)).progress == 0.5


def test_printer_klipper_disconnected(fake):
    fake.server_info = {"klippy_connected": False, "klippy_state": "ready"}
    status = pp.read_printer(pp.PrinterClient(fake.url))
    assert (status.reachable, status.klippy_state) == (True, "disconnected")
    assert fake.queries == []


def test_printer_klipper_error_message(fake):
    fake.server_info = {"klippy_connected": True, "klippy_state": "error"}
    fake.printer_info = {"state": "error", "state_message": "Error in config\nsection [x]"}
    status = pp.read_printer(pp.PrinterClient(fake.url))
    assert (status.klippy_state, status.message) == ("error", "Error in config")


def test_printer_unreachable():
    status = pp.read_printer(pp.PrinterClient(DEAD_URL, timeout=1))
    assert status.reachable is False
    assert "не отвечает" in status.error


def test_printer_gcode_and_shutdown(fake):
    client = pp.PrinterClient(fake.url)
    client.gcode("AUTO_OFF ENABLE=1")
    client.machine_shutdown()
    assert (fake.scripts, fake.shutdowns) == (["AUTO_OFF ENABLE=1"], 1)


def test_printer_gcode_error_text_comes_from_console(fake):
    fake.status["print_stats"]["state"] = "printing"
    fake.console.append({"type": "response", "message": "!! старая ошибка"})
    with pytest.raises(pp.PrinterError, match="^POWER_OFF_SAFE: a print is in progress.$"):
        pp.PrinterClient(fake.url).gcode("POWER_OFF_SAFE")
    with pytest.raises(pp.PrinterError, match="^Moonraker ответил 404$"):
        pp.PrinterClient(fake.url)._call("/nothing")


def test_console_error():
    store = [{"type": "command", "message": "G1 E1"}, {"type": "response", "message": "!! a"},
             {"type": "command", "message": "G1 E1"}, {"type": "response", "message": "ok"},
             {"type": "response", "message": "!! Extrude below minimum temp"}, "junk"]
    assert pp.console_error(store, "G1 E1") == "Extrude below minimum temp"
    assert pp.console_error(store, "M84") == ""
    assert pp.console_error(store[:4], "G1 E1") == ""  # после команды ошибки нет


# ---------------------------------------------------------------------------
# Фоновый поток


def run_worker(settings, command, until=None):
    """Запускает Worker, подаёт команду и ждёт не-busy состояние (или такое, где until)."""
    posted = []
    done = threading.Event()

    def post(v):
        posted.append(v)
        if not v["busy"] and (until is None or until(v)):
            done.set()

    worker = pp.Worker(settings, post)
    worker.start()
    command(worker)
    assert done.wait(10), posted
    worker.stop()
    return worker, posted


@pytest.fixture(autouse=True)
def no_settle(monkeypatch):
    monkeypatch.setattr(pp, "SETTLE_S", 0)


def settings_for(fake, **extra):
    return pp.load_settings(json.dumps({"plug_url": fake.url, "moonraker_url": fake.url,
                                        "poll_seconds": 60, **extra}))


def test_worker_ready(fake):
    views = []  # второй опрос: после первого (смена состояния) опрос частый
    worker, posted = run_worker(settings_for(fake), lambda w: (w.refresh(), w.refresh()),
                                until=lambda v: views.append(v) or len(views) >= 2)
    v = posted[-1]
    assert (v["text"], v["power"], v["action"], v["auto_off"]) == \
        ("Готов к печати", "14 Вт", "safe_off", False)
    assert worker._wait == 60
    assert v["interval"] == 60


def test_worker_turn_on_counts_from_switch(fake):
    fake.plug["output"] = False
    settings = settings_for(fake, moonraker_url=DEAD_URL)
    worker, posted = run_worker(settings, lambda w: w.action("on"))
    assert posted[0]["busy"] is True
    assert fake.plug_calls == [{"id": "0", "on": "true"}]
    v = posted[-1]
    assert (v["text"], v["pulse"]) == ("Загружается…", True)
    assert abs(v["since"] - time.time()) < 3
    assert worker._wait == pp.FAST_POLL_S


def test_worker_safe_off_and_cancel(fake):
    fake.status["extruder"]["temperature"] = 120.0  # горячее: остывание с кнопкой «Отменить»
    _, posted = run_worker(settings_for(fake), lambda w: w.action("safe_off"))
    assert fake.scripts == ["POWER_OFF_SAFE"]
    assert posted[-1]["action"] == "cancel"
    _, posted = run_worker(settings_for(fake), lambda w: w.action("cancel"))
    assert fake.scripts == ["POWER_OFF_SAFE", "POWER_OFF_CANCEL"]
    assert posted[-1]["action"] == "safe_off"


def worker_for(fake, **extra):
    """Worker без потока: опрос вызывается напрямую."""
    posted = []
    return pp.Worker(settings_for(fake, **extra), posted.append), posted


def test_worker_shutdown_sequence(fake):
    """Остывание -> выключение системы -> Klipper и Moonraker остановлены -> таймер розетки ->
    питание снято: панель всё время пишет, что принтер выключается, без кнопки."""
    worker, _ = worker_for(fake)
    texts = []

    def step():
        v = worker._read()
        texts.append(v["text"])
        assert v["action"] is None and v["pulse"], v

    fake.status["gcode_macro _POWER_OFF"]["state"] = "cooling"  # сопло 24,6: уже холодное
    step()
    fake.status["gcode_macro _POWER_OFF"]["state"] = "shutdown"
    step()
    fake.server_info = {"klippy_connected": False, "klippy_state": "disconnected"}
    step()
    fake.moonraker_down = True
    step()
    fake.plug.update(timer_started_at=time.time(), timer_duration=30.0)
    step()
    assert texts == ["Система выключается…"] * 4 + ["Питание отключится через"]
    fake.plug = {"id": 0, "output": False, "apower": 0.0}  # таймер сработал
    assert worker._read()["text"] == "Принтер выключен"
    # После выключения - обычная загрузка, а не «выключается».
    fake.plug["output"] = True
    assert worker._read()["text"] == "Загружается…"


def test_worker_shutting_down_ends_after_wait(fake, monkeypatch):
    """Принтер выключил систему, а таймер так и не появился (нет службы на принтере или
    розетку она не тронула): через SHUTDOWN_WAIT_S - настоящее состояние и кнопка."""
    worker, _ = worker_for(fake)
    fake.status["gcode_macro _POWER_OFF"]["state"] = "shutdown"
    worker._read()
    worker._on_since -= 3600  # розетка включена давно: это не загрузка
    fake.moonraker_down = True
    assert worker._read()["text"] == "Система выключается…"
    monkeypatch.setattr(pp, "SHUTDOWN_WAIT_S", 0)
    v = worker._read()
    assert (v["text"], v["action"]) == ("Нет связи с принтером", "off_now")


def test_worker_cancelled_power_off_is_not_shutting_down(fake):
    worker, _ = worker_for(fake)
    fake.status["extruder"]["temperature"] = 120.0
    fake.status["gcode_macro _POWER_OFF"]["state"] = "cooling"
    assert worker._read()["action"] == "cancel"
    fake.status["gcode_macro _POWER_OFF"]["state"] = ""  # отменили
    assert worker._read()["text"] == "Готов к печати"
    fake.server_info = {"klippy_connected": True, "klippy_state": "error"}
    assert worker._read()["text"].startswith("Ошибка Klipper")


def test_worker_off_now_then_shutting_down(fake):
    fake.server_info = {"klippy_connected": True, "klippy_state": "shutdown"}
    worker, posted = run_worker(settings_for(fake), lambda w: w.action("off_now"),
                                until=lambda v: v["text"] == "Система выключается…")
    assert fake.shutdowns == 1
    assert (posted[-1]["action"], worker._wait) == (None, pp.FAST_POLL_S)


def test_worker_wait_follows_changes(fake):
    worker, _ = worker_for(fake)
    waits = []
    worker.post = lambda v: (waits.append(worker._wait), worker._stop.set())  # один проход
    for change in (None, None, "printing", "printing"):
        if change:
            fake.status["print_stats"]["state"] = change
        worker._stop.clear()
        worker._queue.put(("refresh", None))
        worker._run()
    assert waits == [pp.FAST_POLL_S, 60, pp.FAST_POLL_S, 60]


def test_worker_no_status_keeps_shutting_down(fake):
    worker, _ = worker_for(fake)
    fake.status["gcode_macro _POWER_OFF"]["state"] = "shutdown"
    worker._read()
    fake.query_fails = True  # Klipper останавливается: состояние уже не отдаёт
    assert worker._read()["text"] == "Система выключается…"


def test_worker_shutdown_stuck(fake):
    worker, _ = worker_for(fake)
    fake.status["gcode_macro _POWER_OFF"]["state"] = "shutdown"
    assert worker._read()["text"] == "Система выключается…"
    worker._shutdown_since -= pp.SHUTDOWN_WAIT_S + 1  # Moonraker систему так и не выключил
    v = worker._read()
    assert (v["kind"], v["text"]) == ("error", "Система не выключилась")
    fake.status["gcode_macro _POWER_OFF"]["state"] = ""  # RESTART
    assert worker._read()["text"] == "Готов к печати"
    assert worker._shutdown_since is None


def test_worker_busy_view_waits_for_the_command(fake):
    fake.status["extruder"]["temperature"] = 210.0
    fake.status["print_stats"]["state"] = "printing"
    _, posted = run_worker(settings_for(fake), lambda w: w.action("cancel_off"))
    busy = posted[0]
    assert busy["busy"] is True
    assert 3 * busy["interval"] >= pp.CANCEL_TIMEOUT_S + pp.GCODE_TIMEOUT_S


def test_worker_auto_off(fake):
    _, posted = run_worker(settings_for(fake), lambda w: w.auto_off(True))
    assert fake.scripts == ["AUTO_OFF ENABLE=1"]
    assert posted[-1]["auto_off"] is True


def test_worker_off_now_with_moonraker_shuts_system_down(fake):
    fake.server_info = {"klippy_connected": True, "klippy_state": "shutdown"}
    run_worker(settings_for(fake), lambda w: w.action("off_now"))
    assert fake.shutdowns == 1
    assert fake.plug_calls == []  # питание снимет служба на принтере


def test_worker_cancel_off(fake):
    fake.status["extruder"]["temperature"] = 210.0
    fake.status["print_stats"]["state"] = "printing"
    _, posted = run_worker(settings_for(fake), lambda w: w.action("cancel_off"))
    assert fake.scripts == ["CANCEL_PRINT", "POWER_OFF_SAFE"]
    assert (posted[-1]["action"], posted[-1]["note"]) == ("cancel", "")
    assert (fake.plug_calls, fake.shutdowns) == ([], 0)


def test_worker_cancel_off_powers_off_after_cancel_error(fake):
    fake.status["extruder"]["temperature"] = 210.0
    fake.status["print_stats"]["state"] = "paused"
    fake.cancel_error = "Extrude below minimum temp"
    _, posted = run_worker(settings_for(fake), lambda w: w.action("cancel_off"))
    assert fake.scripts == ["CANCEL_PRINT", "POWER_OFF_SAFE"]
    assert posted[-1]["action"] == "cancel"  # сопло остывает
    assert posted[-1]["note"] == "команда не прошла: Extrude below minimum temp"


def test_worker_safe_off_shows_refusal(fake):
    fake.status["print_stats"]["state"] = "printing"  # печать началась после опроса
    _, posted = run_worker(settings_for(fake), lambda w: w.action("safe_off"))
    assert posted[-1]["note"] == "команда не прошла: POWER_OFF_SAFE: a print is in progress."


def test_worker_off_now_without_printer_cuts_power(fake):
    settings = settings_for(fake, moonraker_url=DEAD_URL)
    _, posted = run_worker(settings, lambda w: w.action("off_now"))
    assert fake.plug_calls == [{"id": "0", "on": "false"}]
    assert (fake.shutdowns, posted[-1]["kind"]) == (0, "off")


def test_worker_off_now_without_plug_still_shuts_system_down(fake):
    settings = settings_for(fake, plug_url=DEAD_URL)
    _, posted = run_worker(settings, lambda w: w.action("off_now"))
    assert fake.shutdowns == 1
    assert not posted[-1]["note"].startswith("команда не прошла")


def test_worker_command_error_shown_once(fake):
    settings = settings_for(fake, moonraker_url=DEAD_URL)
    worker = pp.Worker(settings, lambda v: None)
    worker._note = "команда не прошла: x"
    assert worker._read()["note"] == "команда не прошла: x"
    assert worker._read()["note"] == ""


def test_worker_unconfigured_makes_no_requests(fake, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("запрос без настроек")
    monkeypatch.setattr(pp, "http_json", no_network)
    settings = pp.load_settings(json.dumps({"moonraker_url": fake.url, "poll_seconds": 60}))
    assert settings.plug_url == ""
    worker, posted = run_worker(settings, lambda w: w.refresh())
    assert posted[-1]["text"] == "Укажите адрес розетки (plug_url)"
    for command in (lambda w: w.action("on"), lambda w: w.action("off_now"),
                    lambda w: w.auto_off(True)):
        _, posted = run_worker(settings, command)
        assert posted[-1]["text"] == "Укажите адрес розетки (plug_url)"
        assert not any(v["busy"] for v in posted)
    assert fake.requests == 0


def test_worker_plug_already_on_at_start_has_no_counter(fake):
    settings = settings_for(fake, moonraker_url=DEAD_URL)
    _, posted = run_worker(settings, lambda w: w.refresh())
    assert (posted[-1]["text"], posted[-1]["since"]) == ("Загружается…", None)


# ---------------------------------------------------------------------------
# Права на сеть (аудит OrcaSlicer заменяет свой audit hook)

DENIED: set[str] = set()  # узлы scheme://host, на которые «OrcaSlicer» не дал прав
ASKED: list[str] = []  # о каких адресах «OrcaSlicer» спрашивал


def _audit(event, args):
    # Как аудит OrcaSlicer: событие urllib.Request с адресом из запрещённого узла - отказ.
    if event == "urllib.Request" and DENIED and pp.url_origin(str(args[0])) in DENIED:
        ASKED.append(str(args[0]))
        raise PermissionError(f'Plugin attempted audited operation "{event}" without permission')


sys.addaudithook(_audit)  # хук не снять; без DENIED он ничего не делает


@pytest.fixture
def denied():
    DENIED.clear()
    ASKED.clear()
    yield DENIED
    DENIED.clear()
    ASKED.clear()


@pytest.mark.parametrize("url, expected", [
    ("http://192.0.2.10", "http://192.0.2.10"),
    ("http://192.0.2.10:7125/server/info?x=1", "http://192.0.2.10"),
    ("HTTPS://Plug.Example:8443/", "https://plug.example"),
    ("http://user@printer.local:7125", "http://printer.local"),
    ("http://[2001:db8::1]:7125", "http://[2001:db8::1]"),
    ("ftp://192.0.2.10", ""),
    ("not a url", ""),
    ("", ""),
])
def test_url_origin(url, expected):
    assert pp.url_origin(url) == expected


def test_ensure_network_permission(denied):
    assert pp.ensure_network_permission("http://192.0.2.10") is True
    denied.add("http://192.0.2.10")
    assert pp.ensure_network_permission("http://192.0.2.10") is False
    assert ASKED == ["http://192.0.2.10"]  # спрашивают про весь узел, а не про путь


def test_request_without_permission_explained(denied):
    denied.add("http://127.0.0.1")
    status = pp.read_plug(pp.PlugClient("http://127.0.0.1:9", timeout=1))
    assert status.error == "розетка не отвечает: OrcaSlicer не разрешил доступ к сети"


def test_worker_waits_for_permission_then_retries(fake, denied):
    denied.add("http://127.0.0.1")
    worker = pp.Worker(settings_for(fake), lambda v: None)
    v = worker._read()
    assert v["text"] == "Ждёт разрешения на доступ к сети: http://127.0.0.1"
    assert (v["action"], v["button"]) == ("retry", "Повторить")
    assert ASKED == ["http://127.0.0.1"]  # розетка и Moonraker на одном узле: один вопрос
    # Пока пользователь не нажал «Повторить», узел не трогается и вопрос не повторяется.
    worker._action("on")
    worker._read()
    assert (fake.requests, ASKED) == (0, ["http://127.0.0.1"])
    denied.clear()  # пользователь ответил «Да»
    worker._action("retry")
    assert worker._read()["text"] == "Готов к печати"
    assert fake.requests > 0


def test_worker_asks_for_each_host(fake, denied):
    denied.update({"http://192.0.2.10", "http://192.0.2.20"})
    settings = pp.load_settings(json.dumps({"plug_url": "http://192.0.2.10",
                                            "moonraker_url": "http://192.0.2.20:7125"}))
    v = pp.Worker(settings, lambda v: None)._read()
    assert v["text"].endswith("http://192.0.2.10, http://192.0.2.20")
    assert ASKED == ["http://192.0.2.10", "http://192.0.2.20"]


# ---------------------------------------------------------------------------
# Локализация


def test_languages():
    assert pp.LANGUAGES == ("en", "ru", "de", "es", "fr", "pt_BR", "zh_CN", "zh_TW")


@pytest.mark.parametrize("language", pp.LANGUAGES[1:])
def test_translations_complete(language):
    en, other = pp.MESSAGES["en"], pp.MESSAGES[language]
    assert set(en) == set(other)
    for key in en:
        assert pp.placeholders(en[key]) == pp.placeholders(other[key]), key
        assert other[key].count("\n\n") == en[key].count("\n\n"), key
    # Строка, совпавшая с английской, - скорее всего, забытый перевод.
    same = {key for key in en if other[key] == en[key]}
    assert same <= {"watts", "decimal", "percent"}, same


@pytest.mark.parametrize("code, expected", [("ru_RU", "ru"), ("ru", "ru"), ("RU-ru", "ru"),
                                            ("en_US", "en"), ("de_DE", "de"), ("de_AT", "de"),
                                            ("es_MX", "es"), ("fr_CA", "fr"), ("pt_BR", "pt_BR"),
                                            ("pt_PT", "pt_BR"), ("zh_CN", "zh_CN"),
                                            ("zh", "zh_CN"), ("zh_SG", "zh_CN"),
                                            ("zh_TW", "zh_TW"), ("zh-HK", "zh_TW"),
                                            ("zh_Hant_TW", "zh_TW"), ("ja_JP", "en"),
                                            ("", "en"), (None, "en")])
def test_pick_language(code, expected):
    assert pp.pick_language(code) == expected


def test_set_language_unknown_falls_back_to_english():
    pp.set_language("ja")
    assert pp.current_language() == "en"


def test_missing_translation_falls_back_to_english(monkeypatch):
    monkeypatch.delitem(pp.MESSAGES["ru"], "ready")
    assert pp.t("ready") == "Ready to print"


def test_english_texts():
    pp.set_language("en")
    assert pp.format_power(3.25) == "3.2 W"
    assert pp.format_power(14.0) == "14 W"
    v = view(PLUG_OFF, DOWN)
    assert (v["text"], v["button"]) == ("Printer is off", "Turn on")
    v = view(PLUG_ON, READY)
    assert (v["text"], v["button"]) == ("Ready to print", "Turn off")
    assert "below 50 °C" in v["confirm"]
    assert view(PLUG_ON, ready(print_state="printing", progress=0.634))["text"] == \
        "Printing · 63%"
    assert view(PLUG_ON, DOWN, on_since=NOW - 30)["text"] == "Booting…"
    assert view(PLUG_ON, ready(power_off="cooling", nozzle=87.0))["text"] == \
        "Cooling down before power-off · nozzle 87\u00a0→\u00a050\u00a0°C"
    v = pp.panel_view(setup=True)
    assert v["text"] == "Set the plug address (plug_url)"
    assert v["note"].startswith("Plugins → Printer Power → Config, as JSON: {")
    assert pp.panel_view(waiting=["http://192.0.2.10"])["button"] == "Retry"


@pytest.mark.parametrize("language, power, ready_text, button, printing", [
    ("de", "3,2 W", "Druckbereit", "Ausschalten", "Druckt · 63\u00a0%"),
    ("es", "3,2 W", "Lista para imprimir", "Apagar", "Imprimiendo · 63\u00a0%"),
    ("fr", "3,2 W", "Prête à imprimer", "Éteindre", "Impression · 63\u00a0%"),
    ("pt_BR", "3,2 W", "Pronta para imprimir", "Desligar", "Imprimindo · 63%"),
    ("zh_CN", "3.2 W", "可以打印", "关机", "正在打印 · 63%"),
    ("zh_TW", "3.2 W", "可以列印", "關機", "正在列印 · 63%"),
])
def test_other_language_texts(language, power, ready_text, button, printing):
    pp.set_language(language)
    assert pp.format_power(3.25) == power
    v = view(PLUG_ON, READY)
    assert (v["text"], v["button"]) == (ready_text, button)
    assert "50 °C" in v["confirm"]
    assert view(PLUG_ON, ready(print_state="printing", progress=0.634))["text"] == printing


@pytest.mark.parametrize("language", pp.LANGUAGES)
def test_every_view_formats_in_every_language(language):
    """Все состояния панели собираются на каждом языке: подстановки в переводах на месте."""
    pp.set_language(language)
    printers = [READY, DOWN, None, ready(print_state="printing", progress=0.5),
                ready(print_state="paused"), ready(power_off="cooling", nozzle=120.0),
                ready(power_off="shutdown"), ready(error="Moonraker 503"),
                pp.PrinterStatus(reachable=True, klippy_state="error", message="MCU error"),
                pp.PrinterStatus(reachable=True, klippy_state="startup")]
    plugs = [PLUG_ON, PLUG_OFF, PLUG_DEAD, None,
             pp.PlugStatus(reachable=True, on=True, power=14.0, off_at=NOW + 20)]
    for plug in plugs:
        for printer in printers:
            v = view(plug, printer)
            assert v["text"] and "{" not in v["text"] + (v.get("note") or ""), (plug, printer)
            assert not v.get("action") or v["button"]
    assert pp.panel_view(setup=True)["text"]
    assert pp.panel_view(waiting=["http://192.0.2.10"])["button"]


@pytest.mark.parametrize("exc, expected", [
    (TimeoutError("timed out"), "нет ответа"),
    (urllib.error.URLError(TimeoutError("timed out")), "нет ответа"),
    (urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused")),
     "соединение отклонено"),
    (urllib.error.URLError(OSError(errno.EHOSTUNREACH, "No route to host")), "узел недоступен"),
    (urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")), "имя не найдено"),
    (OSError("что-то странное"), "что-то странное"),
])
def test_describe_reason(exc, expected):
    assert pp.describe_reason(exc) == expected


@pytest.mark.parametrize("language, connecting, auto_off", [
    ("ru", "Подключаюсь…", "Выключить после печати"),
    ("en", "Connecting…", "Power off after print"),
    ("de", "Verbinde…", "Nach dem Druck ausschalten"),
    ("zh_TW", "正在連線…", "列印完成後關機"),
])
def test_page_html_has_strings(language, connecting, auto_off):
    pp.set_language(language)
    html = pp.page_html()
    assert "__STRINGS__" not in html
    strings = json.loads(re.search(r"var L = (\{.*?\});", html).group(1))
    assert set(strings) == set(pp.PAGE_STRINGS)
    assert (strings["connecting"], strings["auto_off"]) == (connecting, auto_off)
    assert "{time}" in strings["stale"]


@pytest.mark.parametrize("dock, height, expected", [("bottom", 64, 64), ("left", 64, 140),
                                                    ("right", 200, 200), ("float", 64, 140)])
def test_panel_height(dock, height, expected):
    settings = pp.load_settings(json.dumps({"dock": dock, "panel_height": height}))
    assert pp.panel_height(settings) == expected
