"""Тесты службы printer-plug-off (printer/printer-plug-off) без systemd и настоящей розетки."""

import importlib.machinery
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

_path = Path(__file__).resolve().parents[1] / "printer" / "printer-plug-off"
_loader = importlib.machinery.SourceFileLoader("printer_plug_off", str(_path))
_spec = importlib.util.spec_from_loader("printer_plug_off", _loader)
ppo = importlib.util.module_from_spec(_spec)
_loader.exec_module(ppo)


# ---------------------------------------------------------------------------
# Решение по ответу розетки


@pytest.mark.parametrize("status, arm", [
    ({"output": True, "apower": 14.6}, True),  # принтер с работающей системой
    ({"output": True, "apower": 2}, True),  # нижняя граница по умолчанию
    ({"output": True, "apower": 450.0}, True),  # ещё греется стол
    ({"output": True, "apower": 1800.0}, True),  # по умолчанию верхней границы почти нет
    ({"output": True, "apower": 4000}, True),
    ({"output": True, "apower": 4100}, False),
    ({"output": False, "apower": 0.0}, False),  # принтер не от этой розетки
    ({"output": True, "apower": 0.0}, False),  # в розетке ничего
    ({"output": True, "apower": 1.5}, False),
    ({"output": True}, False),
    ({"output": True, "apower": True}, False),
    ({"output": "on", "apower": 14.0}, False),
    ({}, False),
])
def test_decide(status, arm):
    assert ppo.decide(status)[0] is arm


def test_decide_custom_range():
    # Подстроенный диапазон: зарядка телефона и обогреватель - уже не принтер.
    assert ppo.decide({"output": True, "apower": 3.2}, 8, 600)[0] is False
    assert ppo.decide({"output": True, "apower": 1800.0}, 8, 600)[0] is False
    ok, why = ppo.decide({"output": True, "apower": 700.0}, 5, 600)
    assert not ok and "700 W" in why and "5-600 W" in why


def test_decide_reports_range():
    # --check показывает мощность и диапазон: по ним и подбирают MIN_W, MAX_W.
    ok, why = ppo.decide({"output": True, "apower": 14.0}, 8, 600)
    assert ok and why == "the plug is on, 14 W (the printer: 8-600 W)"


@pytest.mark.parametrize("jobs, kind", [
    ("1234 poweroff.target start waiting\n1300 klipper.service stop running\n", "poweroff"),
    ("88 halt.target start waiting\n", "halt"),
    ("77 reboot.target start waiting\n90 moonraker.service stop running\n", "reboot"),
    ("5 kexec.target start waiting\n", "kexec"),
    ("12 printer-plug-off.service stop running\n", None),  # остановили вручную
    ("", None),
    ("1234 poweroff.target stop waiting\n", None),
])
def test_shutdown_kind(jobs, kind):
    assert ppo.shutdown_kind(jobs) == kind


# ---------------------------------------------------------------------------
# Настройки


def test_config_defaults():
    config = ppo.parse_config("")
    assert config == {"PLUG_URL": "", "DELAY_S": 30, "MIN_W": 2, "MAX_W": 4000, "LOG": ""}


def test_config_range_inside_out_falls_back():
    config = ppo.parse_config("MIN_W=600\nMAX_W=8\n")
    assert (config["MIN_W"], config["MAX_W"]) == (2, 4000)
    assert ppo.parse_config("MAX_W=inf\n")["MAX_W"] == float("inf")  # без верхней границы


def test_config_parsed():
    config = ppo.parse_config(
        "# comment\n"
        "\n"
        "PLUG_URL=http://192.0.2.10/\n"
        "DELAY_S = 45\n"
        "MIN_W=7.5\n"
        "MAX_W='600'\n"
        'LOG="/home/pi/printer_data/logs/printer_plug_off.log"\n'
        "UNKNOWN=1\n"
        "no equals sign\n")
    assert config == {"PLUG_URL": "http://192.0.2.10", "DELAY_S": 45, "MIN_W": 7.5,
                      "MAX_W": 600, "LOG": "/home/pi/printer_data/logs/printer_plug_off.log"}


@pytest.mark.parametrize("line, expected", [("PLUG_URL=192.0.2.10", "http://192.0.2.10"),
                                            ("PLUG_URL=https://plug.example", "https://plug.example"),
                                            ("PLUG_URL=", "")])
def test_config_plug_url(line, expected):
    assert ppo.parse_config(line)["PLUG_URL"] == expected


@pytest.mark.parametrize("text", ["DELAY_S=soon", "DELAY_S=-5", "DELAY_S="])
def test_config_bad_number_falls_back(text):
    assert ppo.parse_config(text)["DELAY_S"] == 30


def test_load_config_missing_file(tmp_path):
    assert ppo.load_config(str(tmp_path / "nothing")) == ppo.DEFAULTS


# ---------------------------------------------------------------------------
# Работа с заглушкой розетки


@pytest.fixture
def plug():
    state = {"status": {"id": 0, "output": True, "apower": 14.0}, "calls": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/rpc/Switch.Set":
                state["calls"].append(query)
                state["status"]["output"] = query["on"] == "true"
                if "toggle_after" in query:
                    state["status"]["timer_duration"] = float(query["toggle_after"])
                body = {"was_on": True}
            else:
                body = state["status"]
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def armed_flag(tmp_path, monkeypatch):
    """Метка для printer-plug-off-halt - во временной папке, а не в /run."""
    path = tmp_path / "printer-plug-off.armed"
    monkeypatch.setattr(ppo, "ARMED_FLAG", str(path))
    return path


def config_for(plug, tmp_path, **extra):
    return {**ppo.DEFAULTS, "PLUG_URL": plug["url"], "LOG": str(tmp_path / "plug.log"), **extra}


def test_arm_sets_timer_and_logs(plug, tmp_path, armed_flag):
    config = config_for(plug, tmp_path, DELAY_S=45)
    ppo.arm(config, check=False)
    assert plug["calls"] == [{"id": "0", "on": "true", "toggle_after": "45"}]
    assert "power goes off in 45 s" in (tmp_path / "plug.log").read_text(encoding="utf-8")
    assert armed_flag.exists()  # таймер стоит: printer-plug-off-halt остановит систему


def test_arm_no_flag_if_timer_did_not_start(plug, tmp_path, armed_flag, monkeypatch):
    monkeypatch.setattr(ppo.time, "sleep", lambda s: None)
    real_rpc = ppo.rpc

    def rpc(config, method, **params):  # розетка приняла команду, но таймер не пошёл
        data = real_rpc(config, method, **params)
        return {k: v for k, v in data.items() if k != "timer_duration"}
    monkeypatch.setattr(ppo, "rpc", rpc)
    ppo.arm(config_for(plug, tmp_path), check=False)
    assert "timer not set: the timer did not start" in (tmp_path / "plug.log").read_text(
        encoding="utf-8")
    assert not armed_flag.exists()


def test_arm_check_changes_nothing(plug, tmp_path, capsys, armed_flag):
    ppo.arm(config_for(plug, tmp_path), check=True)
    assert plug["calls"] == []
    assert not armed_flag.exists()
    assert "would be set to 30 s" in capsys.readouterr().out
    assert not (tmp_path / "plug.log").exists()  # --check в журнал не пишет


@pytest.mark.parametrize("status", [{"output": False, "apower": 0.0},
                                    {"output": True, "apower": 1.0}])
def test_arm_leaves_plug_alone(plug, tmp_path, status, armed_flag):
    plug["status"] = status
    ppo.arm(config_for(plug, tmp_path), check=False)
    assert plug["calls"] == []
    assert not armed_flag.exists()
    assert "leaving the plug alone" in (tmp_path / "plug.log").read_text(encoding="utf-8")


def test_arm_plug_unreachable(tmp_path, monkeypatch, armed_flag):
    monkeypatch.setattr(ppo.time, "sleep", lambda s: None)
    config = {**ppo.DEFAULTS, "PLUG_URL": "http://127.0.0.1:9", "LOG": str(tmp_path / "l.log")}
    ppo.arm(config, check=False)
    assert "timer not set: the plug does not answer" in (tmp_path / "l.log").read_text(
        encoding="utf-8")
    assert not armed_flag.exists()


def test_log_keeps_last_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(ppo, "LOG_KEEP", 3)
    config = {**ppo.DEFAULTS, "LOG": str(tmp_path / "l.log")}
    for i in range(5):
        ppo.log(config, f"line {i}")
    lines = (tmp_path / "l.log").read_text(encoding="utf-8").splitlines()
    assert [line.split(" ", 2)[2] for line in lines] == ["line 2", "line 3", "line 4"]


def test_main_without_plug_url_does_nothing(tmp_path, monkeypatch, capsys):
    def no_network(*args, **kwargs):
        raise AssertionError("запрос без PLUG_URL")
    monkeypatch.setattr(ppo, "rpc", no_network)
    path = tmp_path / "printer-plug-off"
    path.write_text("DELAY_S=30\n", encoding="utf-8")
    assert ppo.main(["--config", str(path)]) == 0
    assert "PLUG_URL is not set" in capsys.readouterr().out


@pytest.mark.parametrize("jobs, armed", [("1 poweroff.target start waiting\n", True),
                                         ("1 reboot.target start waiting\n", False),
                                         ("", False)])
def test_main_acts_only_on_power_off(plug, tmp_path, monkeypatch, jobs, armed):
    path = tmp_path / "printer-plug-off"
    path.write_text(f"PLUG_URL={plug['url']}\n", encoding="utf-8")
    monkeypatch.setattr(ppo, "run", lambda *command: jobs if command[0] == "systemctl" else "")
    assert ppo.main(["--config", str(path)]) == 0
    assert bool(plug["calls"]) is armed


def test_main_skips_after_power_loss(plug, tmp_path, monkeypatch):
    path = tmp_path / "printer-plug-off"
    path.write_text(f"PLUG_URL={plug['url']}\n", encoding="utf-8")
    monkeypatch.setattr(ppo, "run", lambda *command: (
        "1 poweroff.target start waiting\n" if command[0] == "systemctl"
        else "Power loss verified, shutting down"))
    ppo.main(["--config", str(path)])
    assert plug["calls"] == []


# ---------------------------------------------------------------------------
# printer-plug-off-halt (systemd-shutdown hook)

HOOK = Path(__file__).resolve().parents[1] / "printer" / "printer-plug-off-halt"


def test_hook_halts_only_on_poweroff_with_flag():
    text = HOOK.read_text(encoding="utf-8")
    assert "\r" not in text  # sh на принтере не переносит CR
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert lines == ['[ "$1" = poweroff ] || exit 0',
                     '[ -e /run/printer-plug-off.armed ] || exit 0',
                     "exec /bin/systemctl halt --force --force"]
    # служба и хук смотрят на один файл (ppo.ARMED_FLAG в тестах подменён фикстурой)
    assert 'ARMED_FLAG = "/run/printer-plug-off.armed"' in _path.read_text(encoding="utf-8")
