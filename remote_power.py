#!/usr/bin/env python3
"""핸드폰으로 컴퓨터 켜고 끄기 (Wake-on-LAN + 원격 종료).

파이썬 표준 라이브러리만 쓰므로 따로 설치할 것이 없습니다.

  python remote_power.py init        설정 파일(remote_power.json)과 접속 토큰 만들기
  python remote_power.py pc          컴퓨터에서 실행: 끄기 / 재시작 / 절전
  python remote_power.py hub         항상 켜진 기기에서 실행: 켜기(WoL) + 컴퓨터로 끄기 전달
  python remote_power.py wake [MAC]  켜기 신호(매직 패킷) 한 번 보내기 (WoL 시험용)
  python remote_power.py install     (Windows) 컴퓨터가 켜질 때 pc 모드가 자동 실행되도록 등록
  python remote_power.py uninstall   (Windows) 자동 실행 등록 해제

설정 방법은 README.md 를 보세요.
"""

import argparse
import base64
import hmac
import json
import logging
import platform
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "remote_power.json"
TASK_NAME = "RemotePower"
ACTIONS = {"wake": "켜기", "shutdown": "끄기", "restart": "재시작", "sleep": "절전"}
TOKEN_MISMATCH = "허브와 컴퓨터의 토큰이 달라요. 두 기기의 remote_power.json에서 token을 같게 맞춰 주세요."

log = logging.getLogger("remote_power")
# 집 안 네트워크 주소로만 요청하므로 시스템 프록시 설정은 무시한다.
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def setup_logging():
    # 작업 스케줄러에서 pythonw로 실행되면 콘솔이 없으므로 파일에 기록한다.
    if sys.stderr is None:
        handler = logging.FileHandler(HERE / "remote_power.log", encoding="utf-8")
    else:
        handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def fail(message):
    log.error(message)
    sys.exit(1)


def load_config(path):
    """설정 파일을 읽고, 파일이 없거나 빠진 항목이 있으면 기본값을 채워 저장한다."""
    path = Path(path)
    try:
        config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError) as e:
        fail(f"설정 파일을 읽을 수 없어요 ({path}): {e}")
    defaults = {
        "port": 8765,
        "token": secrets.token_urlsafe(16),
        "mac": "",
        "broadcast": "255.255.255.255",
        "pc_url": "",
    }
    changed = False
    for key, value in defaults.items():
        if key not in config or (key == "token" and not config[key]):
            config[key] = value
            changed = True
    if changed:
        save_config(path, config)
    return config


def save_config(path, config):
    Path(path).write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))  # 실제로 패킷을 보내지는 않는다
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def access_link(config):
    return f"http://{lan_ip()}:{config['port']}/#token={config['token']}"


def parse_mac(mac):
    if not re.fullmatch(r"[0-9A-Fa-f]{2}([:-]?[0-9A-Fa-f]{2}){5}", mac.strip()):
        raise ValueError(f"MAC 주소 형식이 올바르지 않아요: {mac!r} (예: AA:BB:CC:DD:EE:FF)")
    return bytes.fromhex(re.sub(r"[:-]", "", mac.strip()))


def send_magic_packet(mac, broadcast="255.255.255.255", port=9):
    packet = b"\xff" * 6 + parse_mac(mac) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(packet, (broadcast, port))


def power_command(action):
    system = platform.system()
    if system == "Windows":
        commands = {
            # /f: 저장 안 한 프로그램이 종료를 막고 있어도 강제로 닫는다
            "shutdown": ["shutdown", "/s", "/f", "/t", "0"],
            "restart": ["shutdown", "/r", "/f", "/t", "0"],
            # 최대 절전 모드가 켜져 있으면 절전 대신 최대 절전으로 들어간다
            "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        }
    elif system == "Darwin":
        commands = {
            "shutdown": ["osascript", "-e", 'tell application "System Events" to shut down'],
            "restart": ["osascript", "-e", 'tell application "System Events" to restart'],
            "sleep": ["pmset", "sleepnow"],
        }
    else:
        commands = {
            "shutdown": ["systemctl", "poweroff"],
            "restart": ["systemctl", "reboot"],
            "sleep": ["systemctl", "suspend"],
        }
    return commands[action]


def run_power_command(action, dry_run=False):
    command = power_command(action)
    if dry_run:
        log.info("[테스트 모드] 실제로 실행하지 않음: %s", " ".join(command))
        return
    log.info("실행: %s", " ".join(command))
    try:
        subprocess.run(command, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.CalledProcessError) as e:
        log.error("%s 실패: %s", ACTIONS[action], e)


class PcApp:
    """컴퓨터에서 실행: 끄기/재시작/절전 명령을 받는다."""

    def __init__(self, config, dry_run):
        self.config = config
        self.dry_run = dry_run

    def status(self):
        return {"role": "pc", "pc": "on", "can_wake": False, "dry_run": self.dry_run}

    def act(self, action):
        if action == "wake":
            return 400, {"error": "이 컴퓨터는 이미 켜져 있어요."}
        # 핸드폰에 응답을 먼저 보낸 뒤에 실행한다.
        threading.Timer(1.0, run_power_command, (action, self.dry_run)).start()
        return 200, {"message": f"{ACTIONS[action]} 명령을 보냈어요."}


class HubApp:
    """항상 켜진 기기에서 실행: 매직 패킷으로 켜고, 끄기 명령은 컴퓨터의 pc 모드로 전달한다."""

    def __init__(self, config):
        self.config = config
        self.pc_url = config["pc_url"].rstrip("/")

    def call_pc(self, method, action, timeout):
        request = urllib.request.Request(
            f"{self.pc_url}/api/{action}",
            data=b"" if method == "POST" else None,
            method=method,
            headers={"Authorization": f"Bearer {self.config['token']}"},
        )
        with http.open(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")

    def status(self):
        body = {"role": "hub", "pc": "unknown", "can_wake": bool(self.config["mac"])}
        if self.pc_url:
            try:
                self.call_pc("GET", "status", timeout=2)
                body["pc"] = "on"
            except urllib.error.HTTPError as e:
                body["pc"] = "on"  # 오류라도 응답이 왔으면 켜져 있는 것
                if e.code == 401:
                    body["warning"] = TOKEN_MISMATCH
            except (OSError, ValueError):
                body["pc"] = "off"
        return body

    def act(self, action):
        if action == "wake":
            if not self.config["mac"]:
                return 400, {"error": "설정 파일에 컴퓨터의 MAC 주소(mac)를 적어 주세요."}
            try:
                send_magic_packet(self.config["mac"], self.config["broadcast"])
            except (OSError, ValueError) as e:
                return 500, {"error": f"켜기 신호를 보내지 못했어요: {e}"}
            return 200, {"message": "켜기 신호를 보냈어요. 켜지기까지 보통 30초~1분 걸려요."}
        if not self.pc_url:
            return 400, {"error": "설정 파일에 컴퓨터 주소(pc_url)를 적어 주세요."}
        try:
            return 200, self.call_pc("POST", action, timeout=5)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return 502, {"error": TOKEN_MISMATCH}
            try:
                message = json.loads(e.read())["error"]
            except (OSError, ValueError, KeyError, TypeError):
                message = f"컴퓨터가 오류로 응답했어요 ({e.code})."
            return 502, {"error": message}
        except (OSError, ValueError):
            return 502, {"error": "컴퓨터에 연결할 수 없어요. 꺼져 있거나 네트워크 문제일 수 있어요."}


class Handler(BaseHTTPRequestHandler):
    server_version = "RemotePower"

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/status":
            if self.authorized():
                self.send_json(200, self.server.app.status())
        else:
            self.send_json(404, {"error": "없는 주소예요."})

    def do_POST(self):
        path = urlsplit(self.path).path
        action = path.removeprefix("/api/")
        if not path.startswith("/api/") or action not in ACTIONS:
            self.send_json(404, {"error": "없는 명령이에요."})
        elif self.authorized():
            log.info("%s 요청 (%s)", ACTIONS[action], self.client_address[0])
            self.send_json(*self.server.app.act(action))

    def authorized(self):
        token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if token and hmac.compare_digest(token.encode(), self.server.app.config["token"].encode()):
            return True
        log.warning("토큰이 틀린 요청 (%s)", self.client_address[0])
        time.sleep(1)  # 토큰을 마구 대입해 보는 것을 늦춘다
        self.send_json(401, {"error": "토큰이 맞지 않아요."})
        return False

    def send_json(self, code, body):
        self.send(code, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def send(self, code, data, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        log.debug(format, *args)


def serve(app, role):
    port = int(app.config["port"])
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError as e:
        fail(f"{port}번 포트를 열 수 없어요 (이미 실행 중인지 확인해 보세요): {e}")
    server.app = app
    log.info("%s 모드로 시작했어요. 핸드폰에서 이 주소를 여세요 (같은 Wi-Fi):", role)
    log.info("  %s", access_link(app.config))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("종료합니다.")


def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def run_powershell(script, capture=False):
    # 따옴표 문제를 피하려고 스크립트를 인코딩해서 넘긴다.
    script = "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], capture_output=capture)
    if result.returncode != 0:
        if capture:
            print(result.stderr.decode("utf-8", "replace"))
        fail("PowerShell 명령이 실패했어요. 위의 오류 메시지를 확인해 주세요.")
    return result.stdout.decode("utf-8", "replace") if capture else None


# 켜기(WoL)에 필요한 Windows 설정. 랜카드마다 지원하는 항목이 달라서, 실패해도 멈추지 않고 넘어간다.
# 랜카드 설정은 재부팅(BIOS 설정하러 들어갈 때)부터 적용되도록 네트워크를 끊지 않는다(-NoRestart).
WAKE_SETUP_SCRIPT = r"""
try {
  Set-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power' -Name HiberbootEnabled -Value 0 -Type DWord -ErrorAction Stop
  Write-Output 'FAST_STARTUP_OFF'
} catch { Write-Output "FAST_STARTUP_FAIL|$($_.Exception.Message)" }
foreach ($a in Get-NetAdapter -Physical | Where-Object { $_.PhysicalMediaType -eq '802.3' }) {
  Set-NetAdapterPowerManagement -Name $a.Name -WakeOnMagicPacket Enabled -NoRestart -ErrorAction SilentlyContinue
  Set-NetAdapterPowerManagement -Name $a.Name -WakeOnPattern Disabled -NoRestart -ErrorAction SilentlyContinue
  foreach ($k in '*WakeOnMagicPacket', 'S5WakeOnLan', 'EnablePME') {
    if (Get-NetAdapterAdvancedProperty -Name $a.Name -RegistryKeyword $k -ErrorAction SilentlyContinue) {
      Set-NetAdapterAdvancedProperty -Name $a.Name -RegistryKeyword $k -RegistryValue 1 -NoRestart -ErrorAction SilentlyContinue
    }
  }
  & powercfg /deviceenablewake $a.InterfaceDescription 2>&1 | Out-Null
  Write-Output ('WIRED|{0}|{1}|{2}' -f $a.MacAddress, $a.Status, $a.InterfaceDescription)
}
exit 0
"""


def windows_prepare_wake(config, config_path):
    """빠른 시작을 끄고 유선 랜카드의 매직 패킷 깨우기를 켠 뒤, 허브에 필요한 mac/pc_url을 설정 파일에 적는다."""
    # 랜카드 설정 중 네트워크가 잠깐 끊길 수 있으니 주소는 미리 구해 둔다.
    pc_url = f"http://{lan_ip()}:{config['port']}"
    output = run_powershell(WAKE_SETUP_SCRIPT, capture=True)
    lines = output.splitlines()
    adapters = [line.split("|", 3)[1:] for line in lines if line.startswith("WIRED|")]
    print("켜기(Wake-on-LAN) 준비:")
    if "FAST_STARTUP_OFF" in lines:
        print("  - 빠른 시작을 껐어요.")
    else:
        failure = next((line for line in lines if line.startswith("FAST_STARTUP_FAIL|")), "|")
        print(f"  - 빠른 시작을 끄지 못했어요: {failure.split('|', 1)[1]} (README 2-1의 3번을 직접 해 주세요)")
    if not adapters:
        print("  - 유선 랜카드를 찾지 못했어요. 켜기를 쓰려면 컴퓨터를 랜선으로 공유기에 연결해야 해요.")
        return
    for mac, status, name in adapters:
        print(f"  - 유선 랜카드 '{name}' ({mac}): 매직 패킷으로 켜지도록 설정했어요.")
    mac = next((a[0] for a in adapters if a[1] == "Up"), adapters[0][0])
    config["mac"] = mac
    config["pc_url"] = pc_url
    save_config(config_path, config)
    print(f"  - 허브용 정보(mac {mac}, pc_url {config['pc_url']})를 설정 파일에 적어 뒀어요.")
    print("  - 남은 일: 컴퓨터를 재시작하면서 BIOS에 들어가 Wake on LAN을 켜 주세요 (README 2-1의 1번).")


def require_windows_admin():
    if platform.system() != "Windows":
        fail("install/uninstall 명령은 Windows 전용이에요. 다른 OS는 README의 안내를 보세요.")
    import ctypes

    if not ctypes.windll.shell32.IsUserAnAdmin():
        fail("관리자 권한이 필요해요. install_windows.bat 을 더블클릭하면 권한을 요청해요.")


def windows_install(config, config_path):
    require_windows_admin()
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = python
    if "WindowsApps" in str(python):
        print("주의: Microsoft Store에서 설치한 파이썬은 자동 실행이 안 될 수 있어요. python.org 버전을 권장해요.")
    windows_prepare_wake(config, config_path)
    arguments = f'"{Path(__file__).resolve()}" --config "{Path(config_path).resolve()}" pc'
    # 로그인 전에도 동작하도록 SYSTEM 계정으로, 시간 제한·배터리 조건 없이 실행한다.
    run_powershell(f"""
$ErrorActionPreference = 'Stop'
if (Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue) {{ Stop-ScheduledTask -TaskName '{TASK_NAME}' }}
$action = New-ScheduledTaskAction -Execute {ps_quote(pythonw)} -Argument {ps_quote(arguments)} -WorkingDirectory {ps_quote(HERE)}
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Get-NetFirewallRule -DisplayName '{TASK_NAME}' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName '{TASK_NAME}' -Direction Inbound -Action Allow -Protocol TCP -LocalPort {int(config['port'])} | Out-Null
Start-ScheduledTask -TaskName '{TASK_NAME}'
""")
    print("자동 실행을 등록했어요. 이제 컴퓨터가 켜질 때마다 자동으로 실행돼요.")
    print(f"핸드폰에서 이 주소를 여세요 (같은 Wi-Fi): {access_link(config)}")


def windows_uninstall():
    require_windows_admin()
    run_powershell(f"""
if (Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue) {{
  Stop-ScheduledTask -TaskName '{TASK_NAME}'
  Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false
}}
Get-NetFirewallRule -DisplayName '{TASK_NAME}' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
""")
    print("자동 실행과 방화벽 규칙을 지웠어요.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="핸드폰으로 컴퓨터 켜고 끄기")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="설정 파일 경로 (기본: 이 파일 옆의 remote_power.json)")
    commands = parser.add_subparsers(dest="command", required=True, metavar="명령")
    commands.add_parser("init", help="설정 파일과 접속 토큰 만들기")
    pc = commands.add_parser("pc", help="컴퓨터에서 실행: 끄기 / 재시작 / 절전")
    pc.add_argument("--dry-run", action="store_true", help="실제로 끄지 않고 기록만 남기기 (시험용)")
    commands.add_parser("hub", help="항상 켜진 기기에서 실행: 켜기(WoL) + 컴퓨터로 끄기 전달")
    wake = commands.add_parser("wake", help="켜기 신호(매직 패킷) 한 번 보내기 (WoL 시험용)")
    wake.add_argument("mac", nargs="?", help="컴퓨터의 MAC 주소 (생략하면 설정 파일의 mac)")
    commands.add_parser("install", help="(Windows) 컴퓨터가 켜질 때 pc 모드 자동 실행 등록")
    commands.add_parser("uninstall", help="(Windows) 자동 실행 등록 해제")
    args = parser.parse_args(argv)

    setup_logging()
    if args.command == "uninstall":
        return windows_uninstall()
    config = load_config(args.config)

    if args.command == "init":
        print(f"설정 파일: {Path(args.config).resolve()}")
        print(f"접속 토큰: {config['token']}")
        print(f"핸드폰에서 열 주소 (같은 Wi-Fi): {access_link(config)}")
    elif args.command == "pc":
        serve(PcApp(config, args.dry_run), "컴퓨터(pc)")
    elif args.command == "hub":
        if config["mac"]:
            try:
                parse_mac(config["mac"])
            except ValueError as e:
                fail(str(e))
        else:
            log.warning("설정 파일에 mac이 비어 있어서 켜기 버튼이 보이지 않아요.")
        if not config["pc_url"]:
            log.warning("설정 파일에 pc_url이 비어 있어서 끄기/재시작/절전을 쓸 수 없어요.")
        serve(HubApp(config), "허브(hub)")
    elif args.command == "wake":
        mac = args.mac or config["mac"]
        if not mac:
            fail("MAC 주소를 적어 주세요. 예: python remote_power.py wake AA:BB:CC:DD:EE:FF")
        try:
            send_magic_packet(mac, config["broadcast"])
        except (OSError, ValueError) as e:
            fail(f"켜기 신호를 보내지 못했어요: {e}")
        print(f"{mac} 에 켜기 신호를 보냈어요.")
    elif args.command == "install":
        windows_install(config, args.config)


# 핸드폰에서 여는 화면. 상태를 4초마다 확인하고, 토큰은 핸드폰 브라우저에만 저장한다.
PAGE = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f4f4f1" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#151514" media="(prefers-color-scheme: dark)">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="PC 전원">
<title>PC 전원</title>
<style>
:root {
  --bg: #f4f4f1; --card: #ffffff; --text: #1b1b19; --muted: #6b6b66; --line: #e3e3de;
  --on: #1f9d55; --off: #a3a39d; --wait: #c98a12; --danger: #c8372d;
  --accent: #2457d6; --accent-text: #ffffff;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #151514; --card: #1f1f1d; --text: #ededea; --muted: #9b9b95; --line: #30302d;
    --on: #3ccf7a; --off: #6f6f69; --wait: #e5a93a; --danger: #ef6a5f;
    --accent: #6b93ff; --accent-text: #0d1430;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; min-height: 100vh; background: var(--bg); color: var(--text);
  font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Malgun Gothic", "Noto Sans KR", system-ui, sans-serif;
  -webkit-tap-highlight-color: transparent;
}
main { max-width: 420px; margin: 0 auto; padding: max(28px, env(safe-area-inset-top)) 16px max(28px, env(safe-area-inset-bottom)); }
h1 { font-size: 14px; font-weight: 600; color: var(--muted); margin: 0 0 14px 4px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 20px; padding: 28px 24px; }
.status { display: flex; align-items: center; gap: 14px; }
.dot { width: 14px; height: 14px; border-radius: 50%; background: var(--off); flex: none; }
.dot.on { background: var(--on); box-shadow: 0 0 0 6px color-mix(in srgb, var(--on) 20%, transparent); }
.dot.wait { background: var(--wait); animation: pulse 1.2s ease-in-out infinite; }
@keyframes pulse { 50% { opacity: .3; } }
.state { font-size: 28px; font-weight: 700; letter-spacing: -.02em; }
.sub { color: var(--muted); font-size: 14px; margin-top: 8px; min-height: 21px; }
.actions { display: grid; gap: 10px; margin-top: 14px; }
.row { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
button {
  font: inherit; font-weight: 600; color: var(--text); background: var(--card);
  border: 1px solid var(--line); border-radius: 16px; padding: 18px 8px; cursor: pointer;
}
button:active { transform: scale(.98); }
button:disabled { opacity: .38; cursor: default; transform: none; }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-text); font-size: 18px; padding: 20px; width: 100%; }
button.danger { color: var(--danger); }
.toast { margin-top: 14px; padding: 12px 16px; border-radius: 14px; background: var(--card); border: 1px solid var(--line); font-size: 14px; }
.toast.error { color: var(--danger); }
footer { margin-top: 20px; text-align: center; }
.link { background: none; border: 0; color: var(--muted); font-size: 13px; font-weight: 400; padding: 8px; text-decoration: underline; }
input {
  width: 100%; font: inherit; color: var(--text); background: var(--bg);
  border: 1px solid var(--line); border-radius: 12px; padding: 14px; margin: 16px 0 10px;
}
code { font-size: 13px; }
[hidden] { display: none !important; }
</style>
</head>
<body>
<main>
  <h1>컴퓨터 원격 전원</h1>

  <section id="login" class="card" hidden>
    <div class="state" style="font-size:22px">접속 토큰 입력</div>
    <div class="sub">컴퓨터에서 <code>python remote_power.py init</code>을 실행하면 나오는 토큰을 넣어 주세요. 함께 나오는 주소를 그대로 열면 자동으로 입력돼요.</div>
    <form id="login-form">
      <input id="token-input" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="토큰" aria-label="토큰">
      <button class="primary" type="submit">저장</button>
    </form>
    <div id="login-error" class="sub" style="color:var(--danger)"></div>
  </section>

  <section id="panel" hidden>
    <div class="card">
      <div class="status"><span id="dot" class="dot wait"></span><span id="state" class="state">확인 중…</span></div>
      <div id="sub" class="sub"></div>
    </div>
    <div class="actions">
      <button id="wake" class="primary" hidden>켜기</button>
      <div class="row">
        <button data-action="shutdown" class="danger" disabled>끄기</button>
        <button data-action="restart" disabled>재시작</button>
        <button data-action="sleep" disabled>절전</button>
      </div>
    </div>
    <div id="toast" class="toast" role="status" hidden></div>
    <footer><button id="logout" class="link">토큰 다시 입력</button></footer>
  </section>
</main>
<script>
const KEY = "remote-power-token";
let memoryToken = null;
function getToken() { try { return localStorage.getItem(KEY) || memoryToken; } catch (e) { return memoryToken; } }
function setToken(value) {
  memoryToken = value;
  try { if (value) localStorage.setItem(KEY, value); else localStorage.removeItem(KEY); } catch (e) {}
}
const fromLink = location.hash.match(/token=([^&]+)/);
if (fromLink) {
  setToken(decodeURIComponent(fromLink[1]));
  history.replaceState(null, "", location.pathname);
}

const $ = (id) => document.getElementById(id);
const CONFIRM = {
  shutdown: "컴퓨터를 끌까요?\n저장하지 않은 작업은 사라질 수 있어요.",
  restart: "컴퓨터를 다시 시작할까요?\n저장하지 않은 작업은 사라질 수 있어요.",
  sleep: "컴퓨터를 절전 모드로 바꿀까요?",
};
const PENDING = {
  wake: { label: "켜는 중…", sub: "켜지기까지 보통 30초~1분 걸려요.", ms: 180000, done: (pc) => pc === "on" },
  shutdown: { label: "끄는 중…", sub: "", ms: 120000, done: (pc) => pc !== "on" },
  sleep: { label: "절전 모드로 바꾸는 중…", sub: "", ms: 120000, done: (pc) => pc !== "on" },
  restart: { label: "다시 시작하는 중…", sub: "1~2분 정도 걸려요.", ms: 240000 },
};
let info = null, pending = null, lastPc = null, lastChecked = null, busy = false, toastTimer = null;

async function api(path, method) {
  const options = { method: method || "GET", headers: { Authorization: "Bearer " + getToken() }, cache: "no-store" };
  if (window.AbortSignal && AbortSignal.timeout) options.signal = AbortSignal.timeout(8000);
  let res;
  try { res = await fetch(path, options); } catch (e) { throw new Error("연결할 수 없어요. 네트워크를 확인해 주세요."); }
  const body = await res.json().catch(() => ({}));
  if (res.status === 401) {
    setToken(null);
    showLogin("토큰이 맞지 않아요. 다시 입력해 주세요.");
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error(body.error || "요청이 실패했어요 (" + res.status + ")");
  return body;
}

function startPending(action) {
  const p = PENDING[action];
  let sawOff = false;
  const done = p.done || ((pc) => { if (pc !== "on") sawOff = true; return sawOff && pc === "on"; });
  pending = { label: p.label, sub: p.sub, until: Date.now() + p.ms, done };
}

function render(pc) {
  lastPc = pc;
  if (pending && (Date.now() > pending.until || pending.done(pc))) pending = null;
  const hub = info && info.role === "hub";
  let label, tone = "", sub = "";
  if (pending) { label = pending.label; tone = "wait"; sub = pending.sub; }
  else if (pc === "on") { label = "켜져 있어요"; tone = "on"; }
  else if (pc === "off") { label = "꺼져 있어요"; }
  else if (pc === "unknown") { label = "상태를 알 수 없어요"; sub = "허브의 설정 파일에 컴퓨터 주소(pc_url)를 적으면 상태가 보여요."; }
  else { label = "연결 안 됨"; sub = hub ? "허브 기기에 연결할 수 없어요." : "컴퓨터가 꺼져 있거나 네트워크에 연결되지 않았어요."; }
  if (!sub && info && info.warning) sub = info.warning;
  if (!sub && info && info.dry_run) sub = "시험 모드예요. 버튼을 눌러도 실제로 꺼지지 않아요.";
  if (!sub && lastChecked) sub = "마지막 확인 " + lastChecked.toLocaleTimeString("ko-KR");

  $("state").textContent = label;
  $("dot").className = "dot " + tone;
  $("sub").textContent = sub;
  $("wake").hidden = !(info && info.can_wake) || pc === "on";
  $("wake").disabled = !!pending || pc === "unreachable";
  const canPower = pc === "on" && !pending;
  document.querySelectorAll("[data-action]").forEach((b) => { b.disabled = !canPower; });
}

async function refresh() {
  if (busy) return;
  if (!getToken()) { if ($("login").hidden) showLogin(); return; }
  busy = true;
  try {
    info = await api("/api/status");
    lastChecked = new Date();
    showPanel();
    render(info.pc);
  } catch (e) {
    if (e.message !== "unauthorized") render("unreachable");
  } finally {
    busy = false;
  }
}

async function act(action) {
  if (CONFIRM[action] && !confirm(CONFIRM[action])) return;
  document.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  try {
    const r = await api("/api/" + action, "POST");
    toast(r.message || "명령을 보냈어요.");
    startPending(action);
  } catch (e) {
    if (e.message !== "unauthorized") toast(e.message, true);
  }
  document.querySelectorAll("button").forEach((b) => { b.disabled = false; });
  render(lastPc);
}

function toast(text, isError) {
  const el = $("toast");
  el.textContent = text;
  el.className = "toast" + (isError ? " error" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 6000);
}

function showLogin(message) {
  $("panel").hidden = true;
  $("login").hidden = false;
  $("login-error").textContent = message || "";
}
function showPanel() {
  $("login").hidden = true;
  $("panel").hidden = false;
}

$("login-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const value = $("token-input").value.trim();
  if (!value) return;
  setToken(value);
  $("token-input").value = "";
  showPanel();
  refresh();
});
$("logout").addEventListener("click", () => { setToken(null); info = null; showLogin(); });
$("wake").addEventListener("click", () => act("wake"));
document.querySelectorAll("[data-action]").forEach((b) => b.addEventListener("click", () => act(b.dataset.action)));
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(() => { if (!document.hidden) refresh(); }, 4000);
if (getToken()) showPanel();
refresh();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
