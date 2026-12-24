#!/usr/bin/env python3
"""Консольна утиліта для розблокування загрузчика Xiaomi (обходить баг Mi Unlock з регіоном)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zlib
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

# Налаштовуємо UTF-8 у консолі Windows, щоб коректно відображались кирилиця та QR-код
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for stream_name in ("stdout", "stderr"):
    stream = getattr(sys, stream_name, None)
    if stream is not None and hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

try:
    import qrcode
    import requests
    from requests.adapters import HTTPAdapter
    import migate.passtoken as migate_passtoken
    from migate import get_dataCenterZone, get_passtoken, get_region
    from migate.config import LONGPOLLING_URL, SERVICELOGIN_URL
    from migate.login.verify import handle_verify
    from migate.requester import get as migate_get
    from migate.requester import session as migate_session
    from migate.secure import send
    from miunlock.system import GREEN, ORANGE, RED, WHITE, console
except ImportError as exc:
    print(f"Не вистачає залежності: {exc}")
    print("Встановіть пакети командою: python -m pip install miunlock")
    sys.exit(1)


class _XiaomiLpAdapter(HTTPAdapter):
    """Адаптер для *.lp.account.xiaomi.com (сервер Xiaomi видає однорівневий *.account.xiaomi.com)."""

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_hostname"] = "lp.account.xiaomi.com"
        return super().init_poolmanager(*args, **kwargs)


def _write_qr_png(matrix: list[list[bool]], out_path: Path, scale: int = 10) -> None:
    """Записує чіткий чорно-білий PNG без сторонніх бібліотек (чистий zlib + struct)."""
    size = len(matrix)
    img_size = size * scale
    raw_rows = bytearray()
    for row in matrix:
        line = bytearray([0])  # filter type 0
        for cell in row:
            px = 0 if cell else 255
            line.extend([px] * scale)
        for _ in range(scale):
            raw_rows.extend(line)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", img_size, img_size, 8, 0, 0, 0, 0)  # 8-bit grayscale
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw_rows), 9))
        + chunk(b"IEND", b"")
    )
    out_path.write_bytes(png)


def _handle_browser_qr_fixed(auth_data: dict, choice: str) -> dict | None:
    """Генерує чіткий PNG QR-код у вікні Windows + компактний QR у консолі."""
    auth_data["_json"] = False
    qr_path = Path(tempfile.gettempdir()) / "xiaomi_unlock_qr.png"

    while True:
        try:
            response = migate_get(LONGPOLLING_URL, params=auth_data)
            text = response.text
            start = text.find("{")
            response_text = json.loads(text[start:])
        except Exception as exc:
            console.print(f"\n[{RED}]{exc}[/]\n")
            return None

        timeout = response_text["timeout"]
        url = response_text["loginUrl"]
        lp = response_text["lp"]

        if choice == "1":
            if platform.system() in ("Linux", "Android"):
                os.system(f"xdg-open '{url}' 2>/dev/null")
            else:
                webbrowser.open(url)
        elif choice == "3":
            qr_tips = response_text.get("qrTips") or "Відскануйте QR-код у додатку Mi Account / Xiaomi"
            console.print(f"\n[{WHITE}]{qr_tips}[/]\n")
            qr = qrcode.QRCode(border=4, error_correction=qrcode.constants.ERROR_CORRECT_L)
            qr.add_data(url)
            qr.make(fit=True)
            _write_qr_png(qr.get_matrix(), qr_path, scale=10)
            try:
                os.startfile(str(qr_path))
                console.print(f"[{GREEN}]QR-код відкрито окремим зображенням:[/] {qr_path}\n")
            except Exception:
                console.print(f"[{ORANGE}]Відкрийте файл вручну:[/] {qr_path}\n")
            qr.print_ascii(invert=True)

        try:
            response = migate_get(lp, timeout=timeout)
        except ConnectionError as exc:
            err = str(exc)
            if "timed out" in err:
                console.print(f"\n[{RED}]Час очікування минув. Генерую новий QR-код...[/]\n")
            elif "Access denied" in err:
                console.print(f"\n[{RED}]Доступ відхилено. Спробуйте ще раз.[/]\n")
            else:
                console.print(f"\n[{RED}]{exc}[/]\n")
                return None
            continue
        break

    qr_path.unlink(missing_ok=True)
    text = response.text
    start = text.find("{")
    return json.loads(text[start:])


def patch_migate_lp_tls() -> None:
    """Монтує адаптер із повною перевіркою CA для регіональних long-polling хостів Xiaomi та фікс QR."""
    adapter = _XiaomiLpAdapter()
    for prefix in ("sgp", "eu", "us", "in", "ru", "hk", "tw", "cnbj"):
        migate_session.mount(f"https://{prefix}.lp.account.xiaomi.com/", adapter)
    migate_passtoken.handle_browser_qr = _handle_browser_qr_fixed

SID = "miui_unlocktool_client"
LOGIN_SID = "unlockApi"
KEY = b"2tBeoEyJTunmWUGq7bQH2Abn0k2NhhurOaqBfyxCuLVgn4AVj7swcawe53uDUno"
IV = b"0102030405060708"
UA = "XiaomiPCSuite"
CLIENT_VERSION = "7.6.727.43"
REGION_URL = "https://account.xiaomi.com/pass/user/login/region"

DOMAINS = {
    "Singapore": "https://unlock.update.intl.miui.com",
    "China": "https://unlock.update.miui.com",
    "India": "https://in-unlock.update.intl.miui.com",
    "Russia": "https://ru-unlock.update.intl.miui.com",
    "Europe": "https://eu-unlock.update.intl.miui.com",
}

EU_REGIONS = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE",
    "EL", "GR", "HU", "IS", "IE", "IT", "LV", "LI", "LT", "LU", "MT",
    "NL", "NO", "PL", "PT", "RO", "SK", "SI", "ES", "SE", "UK", "GB",
}


def find_fastboot() -> str:
    """Шукає fastboot.exe із підтримкою команди `stage` (спершу в 7.6.727.43, потім інші)."""
    script_dir = Path(__file__).resolve().parent
    candidates = [
        script_dir.parent / "miflash_unlock_en_7.6.727.43" / "fastboot.exe",
        Path.home() / "platform-tools" / "fastboot.exe",
        script_dir / "fastboot.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)

    in_path = shutil.which("fastboot")
    if in_path:
        return in_path

    # Останній варіант — автоматичне завантаження platform-tools через miunlock
    from miunlock.fastboot import get_fastboot
    return get_fastboot()


def region_to_zone(region: str | None) -> str:
    if not region:
        return "Singapore"
    code = region.upper()
    if code == "CN":
        return "China"
    if code == "IN":
        return "India"
    if code == "RU":
        return "Russia"
    if code in EU_REGIONS:
        return "Europe"
    return "Singapore"


def fetch_region_with_redirects(pass_token: dict) -> str | None:
    """Отримує регіон акаунта з повним cookie jar і слідуванням 302-редіректам Xiaomi."""
    user_id = str(pass_token.get("userId", ""))
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})
    for key, val in pass_token.items():
        if val:
            sess.cookies.set(key, str(val), domain=".account.xiaomi.com", path="/")

    try:
        resp = sess.get(f"{REGION_URL}?userId={user_id}", timeout=20, allow_redirects=True)
        resp.raise_for_status()
        text = resp.text.strip()
        start = text.find("{")
        if start == -1:
            return None
        payload = json.loads(text[start:])
        region = payload.get("data", {}).get("region")
        if isinstance(region, str) and region:
            return region.upper()
    except Exception as exc:
        console.print(f"[{ORANGE}]Попередження при запиті регіону: {exc}[/]")

    # Резервний метод через migate
    try:
        return get_region(pass_token)
    except Exception:
        return None


def api_call(path: str, params: dict, domain: str, service: dict, encrypt: bool = True) -> dict:
    return send(
        path,
        {**params, "sid": SID},
        domain,
        service["servicedata"]["ssecurity"],
        service["cookies"],
        KEY,
        UA,
        IV,
        encrypt,
    )


def get_nonce(domain: str, service: dict) -> str | None:
    r = "".join(random.choices("abcdefghijklmnopqrstuvwxyz", k=16))
    resp = api_call("/api/v2/nonce", {"r": r}, domain, service)
    if not isinstance(resp, dict):
        console.print(f"\n[{RED}]Неочікувана відповідь сервера: {resp}[/]\n")
        return None
    if "error" in resp:
        console.print(f"\n[{RED}]{resp['error']}[/]\n")
        return None
    if resp.get("code") != 0:
        console.print(f"\n[{RED}]Помилка nonce: {resp}[/]\n")
        return None
    return resp["nonce"]


def _read_stream(stream, output_list: list[str], proc: subprocess.Popen, restart_flag: list[bool], status) -> None:
    try:
        for line in iter(stream.readline, ""):
            line = line.strip()
            if not line:
                continue
            output_list.append(line)
            if "No permission" in line or "< waiting for any device >" in line:
                proc.terminate()
                status.update(f"[{ORANGE}]Очікую телефон у режимі Fastboot (Vol- + Power)...[/]")
                restart_flag[0] = True
                return
    finally:
        stream.close()


def fastboot_getvar(fastboot_cmd: str, var_name: str, *args: str) -> str | None:
    with console.status(f"[{WHITE}]Отримання '{var_name}'...[/]", spinner="dots") as status:
        while True:
            try:
                proc = subprocess.Popen(
                    [fastboot_cmd, *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except FileNotFoundError:
                console.print(f"\n[{RED}]Не знайдено fastboot: {fastboot_cmd}[/]\n")
                return None
            except PermissionError:
                console.print(f"\n[{RED}]Немає прав доступу. Запустіть консоль від імені адміністратора.[/]\n")
                return None

            stdout_lines: list[str] = []
            stderr_lines: list[str] = []
            restart_flag = [False]

            t1 = threading.Thread(target=_read_stream, args=(proc.stdout, stdout_lines, proc, restart_flag, status), daemon=True)
            t2 = threading.Thread(target=_read_stream, args=(proc.stderr, stderr_lines, proc, restart_flag, status), daemon=True)
            t1.start()
            t2.start()
            proc.wait()
            t1.join(timeout=2)
            t2.join(timeout=2)

            if restart_flag[0]:
                time.sleep(2)
                continue
            break

    prefix = f"{var_name}:"
    values = [
        line.split(prefix, 1)[1].strip()
        for line in stderr_lines + stdout_lines
        if prefix in line
    ]
    if not values:
        return None
    return "".join(values) if len(values) > 1 else values[0]


def list_fastboot_devices(fastboot_cmd: str) -> list[str]:
    try:
        res = subprocess.run([fastboot_cmd, "devices"], capture_output=True, text=True, timeout=10)
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def _exchange_location_for_service(data: dict, device_id: str) -> dict | None:
    """Обмінює nonce + ssecurity + location з відповіді логіну на serviceToken cookies."""
    nonce = data.get("nonce")
    ssecurity = data.get("ssecurity")
    location = data.get("location")
    if not location:
        return None

    if nonce and ssecurity:
        client_sign = quote(
            base64.b64encode(hashlib.sha1(f"nonce={nonce}&{ssecurity}".encode()).digest())
        )
        sep = "&" if "?" in location else "?"
        svc_url = f"{location}{sep}clientSign={client_sign}"
    else:
        svc_url = location

    svc_resp = migate_get(svc_url)
    service_cookies = svc_resp.cookies.get_dict()
    if not service_cookies:
        return None

    if not ssecurity:
        pragma = svc_resp.headers.get("extension-pragma") or svc_resp.headers.get("Extension-Pragma")
        if pragma:
            try:
                ssecurity = json.loads(pragma).get("ssecurity")
            except Exception:
                pass
    if not ssecurity:
        return None

    return {
        "servicedata": {
            "nonce": nonce,
            "ssecurity": ssecurity,
            "cUserId": data.get("cUserId"),
            "psecurity": data.get("psecurity"),
            "deviceId": device_id,
        },
        "cookies": service_cookies,
    }


def _save_unlock_session(pass_token: dict, service: dict) -> None:
    sess_dir = Path.home() / ".migatesession" / LOGIN_SID
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / "session.json").write_text(json.dumps(pass_token), encoding="utf-8")
    (sess_dir / "service.json").write_text(json.dumps(service), encoding="utf-8")


def _load_saved_service() -> tuple[dict, dict] | None:
    sess_dir = Path.home() / ".migatesession" / LOGIN_SID
    s_file = sess_dir / "session.json"
    svc_file = sess_dir / "service.json"
    if not (s_file.is_file() and svc_file.is_file()):
        return None
    try:
        return json.loads(s_file.read_text(encoding="utf-8")), json.loads(svc_file.read_text(encoding="utf-8"))
    except Exception:
        return None


def login_and_get_service() -> tuple[dict, dict] | None:
    """Авторизація з прямим отриманням tsl=1 serviceToken без зайвого SMS/Email 2FA."""
    saved = _load_saved_service()
    if saved is not None:
        pass_token, service = saved
        choice = console.input(
            f"\n[{GREEN}]Вже виконано вхід[/][{WHITE}]\nAccount ID: [/][{ORANGE}]{pass_token.get('userId')}[/]\n\n"
            f"[{WHITE}](Enter — продовжити, [{RED}]2[/] — вийти й увійти заново) > [/]"
        ).strip()
        if choice != "2":
            return pass_token, service
        for f in (
            Path.home() / ".migatesession" / LOGIN_SID / "session.json",
            Path.home() / ".migatesession" / LOGIN_SID / "service.json",
        ):
            f.unlink(missing_ok=True)

    param = {"sid": LOGIN_SID, "checkSafeAddress": True}
    captured_login: dict = {}
    orig_qr_fn = migate_passtoken.handle_browser_qr
    orig_term_fn = migate_passtoken.handle_terminal

    def _capturing_qr(auth_data: dict, choice: str):
        res = orig_qr_fn(auth_data, choice)
        if isinstance(res, dict):
            captured_login.update(res)
        return res

    def _capturing_term(auth_data: dict):
        res = orig_term_fn(auth_data)
        if isinstance(res, dict):
            captured_login.update(res)
        return res

    console.print(
        f"\n[{ORANGE}]Підказка для входу без SMS/Email:[/]\n"
        "  • [bold]1 - Browser[/]: увійдіть у браузері (якщо там уже є сесія — підтвердіть в один клік).\n"
        "  • [bold]3 - QR code[/]: скануйте відкриту картинку саме [bold]сканером у Xiaomi Account на телефоні[/]\n"
        "    (Налаштування → Xiaomi Account → іконка сканера в куті), а не звичайною камерою.\n"
        "  • [bold]2 - Terminal[/] часто вимагає 2FA-код по SMS/Email.\n"
    )
    migate_passtoken.handle_browser_qr = _capturing_qr
    migate_passtoken.handle_terminal = _capturing_term
    try:
        pass_token = get_passtoken(dict(param))
    finally:
        migate_passtoken.handle_browser_qr = orig_qr_fn
        migate_passtoken.handle_terminal = orig_term_fn

    if pass_token is None:
        return None

    device_id = pass_token.get("deviceId", "")
    if captured_login.get("location"):
        try:
            service = _exchange_location_for_service(captured_login, device_id)
            if service is not None:
                _save_unlock_session(pass_token, service)
                return pass_token, service
        except Exception as exc:
            console.print(f"[{ORANGE}]Прямий обмін serviceToken не вдався ({exc}), пробую стандартний шлях...[/]")

    service = get_service_with_2fa(pass_token, param)
    if service is not None:
        _save_unlock_session(pass_token, service)
        return pass_token, service
    return None


def get_service_with_2fa(auth_cookies: dict, params: dict) -> dict | None:
    """Отримує serviceToken для unlockApi, а при securityStatus=1 проходить 2FA у консолі."""
    req_params = {**params, "_json": True}
    device_id = auth_cookies["deviceId"]

    migate_session.cookies.clear()
    for k, v in auth_cookies.items():
        migate_session.cookies.set(k, v)

    try:
        resp = migate_get(SERVICELOGIN_URL, params=req_params)
        text = resp.text
        data = json.loads(text[text.find("{"):])

        if "notificationUrl" in data and (not data.get("nonce") or not data.get("ssecurity")):
            notif_url = data["notificationUrl"]
            if any(x in notif_url for x in ("callback", "SetEmail", "BindAppealOrSafePhone")):
                console.print(f"\n[{RED}]Потрібна дія в браузері: {notif_url}[/]\n")
                return None

            qs = parse_qs(urlparse(notif_url).query)
            context = (qs.get("context") or [None])[0]
            if not context:
                console.print(f"\n[{RED}]Відсутній context для 2FA: {notif_url}[/]\n")
                return None

            try:
                prof_resp = migate_get("https://account.xiaomi.com/pass2/profile/home", params={"_json": True})
                prof_text = prof_resp.text
                prof_data = json.loads(prof_text[prof_text.find("{"):]).get("data", {})
                safe_email = prof_data.get("safeEmail") or "—"
                safe_phone = prof_data.get("safePhone") or "—"
                console.print(f"\n[{GREEN}]Прив'язаний Email:[/] {safe_email}  |  [{GREEN}]Телефон:[/] {safe_phone}")
            except Exception:
                pass

            console.print(
                f"\n[{ORANGE}]Підказка:[/] якщо код не приходить у консолі, натисніть Ctrl+C, запустіть знову, "
                "оберіть [bold]2[/] (вийти) → [bold]1 - Browser[/] (вхід через браузер одразу видає токен без консольного 2FA)."
            )
            v_resp = handle_verify(context, dict(req_params))
            if isinstance(v_resp, dict) and "error" in v_resp:
                console.print(f"\n[{RED}]{v_resp['error']}[/]\n")
                return None

            v_text = v_resp.text
            v_data = json.loads(v_text[v_text.find("{"):])
            if v_data.get("nonce") and v_data.get("ssecurity"):
                data = v_data
            else:
                # Після 2FA через QR/браузер повторюємо serviceLogin вже з підтвердженою сесією
                resp = migate_get(SERVICELOGIN_URL, params=req_params)
                text = resp.text
                data = json.loads(text[text.find("{"):])

        svc = _exchange_location_for_service(data, device_id)
        if svc is None:
            console.print(f"\n[{RED}]Не вдалося отримати дані сервісу: {data}[/]\n")
            return None
        return svc
    except Exception as exc:
        console.print(f"\n[{RED}]Помилка отримання serviceToken: {exc}[/]\n")
        return None
    finally:
        migate_session.cookies.clear()


def select_zone(region: str | None, user_id: str) -> str:
    if region:
        zone = region_to_zone(region)
        console.print(f"[{GREEN}]Регіон акаунта:[/] [bold]{region}[/]")
        console.print(f"[{GREEN}]Дата-центр (авто):[/] [bold]{zone}[/] ({DOMAINS[zone]})")
        choice = console.input(
            f"[{WHITE}]Enter — продовжити, [{ORANGE}]m[/] — змінити дата-центр > [/]"
        ).strip().lower()
        if choice != "m":
            return zone
    else:
        console.print(f"[{ORANGE}]Не вдалося автоматично визначити регіон.[/]")
        zone = get_dataCenterZone(user_id)
        if zone in DOMAINS:
            return zone

    console.print("\nОберіть дата-центр:")
    keys = list(DOMAINS.keys())
    for i, name in enumerate(keys, start=1):
        console.print(f"  [{ORANGE}]{i}[/] - {name} ({DOMAINS[name]})")
    raw = console.input(f"[{WHITE}]Номер [1] > [/]").strip()
    if raw.isdigit() and 1 <= int(raw) <= len(keys):
        return keys[int(raw) - 1]
    return "Singapore"


def run_unlock(domain: str, service: dict, user_id: str, fastboot_cmd: str, check_only: bool) -> None:
    devices = list_fastboot_devices(fastboot_cmd)
    if devices:
        console.print(f"\n[{GREEN}]Знайдено Fastboot-пристрої:[/] {', '.join(devices)}")
    else:
        console.print(f"\n[{ORANGE}]Телефон зараз не в режимі Fastboot.[/]")

    if check_only:
        console.print(f"\n[{WHITE}]Перевіряю зв'язок із сервером розблокування ({domain})...[/]")
        nonce = get_nonce(domain, service)
        if not nonce:
            return
        console.print(f"[{GREEN}]Сервер розблокування відповів OK (nonce отримано).[/]")
        console.print(f"\n[{GREEN}]Перевірка завершена успішно! Акаунт, регіон і сервер працюють.[/]\n")
        return

    if not devices:
        console.print(
            f"\n[{ORANGE}]Переведіть телефон у режим Fastboot:[/]\n"
            "  вимкніть телефон → затисніть Гучність− (Vol−) + Живлення (Power) → підключіть USB.\n"
        )

    product = fastboot_getvar(fastboot_cmd, "product", "getvar", "product")
    while not product:
        console.print(f"[{ORANGE}]Не вдалося прочитати codename пристрою. Повторюю...[/]")
        time.sleep(2)
        product = fastboot_getvar(fastboot_cmd, "product", "getvar", "product")

    console.print(f"\n[{GREEN}]Пристрій (product):[/] [bold]{product}[/]")

    nonce = get_nonce(domain, service)
    if not nonce:
        return

    clear = api_call(
        "/api/v2/unlock/device/clear",
        {"appId": "1", "data": {"product": product}, "nonce": nonce},
        domain,
        service,
    )
    if "error" in clear:
        console.print(f"\n[{RED}]{clear['error']}[/]\n")
        return
    if clear.get("code") != 0:
        console.print(f"\n[{RED}]Помилка device/clear: {clear}[/]\n")
        return

    if clear.get("notice"):
        console.print(f"\n[{ORANGE}]Повідомлення Xiaomi: {clear['notice']}[/]")
    if clear.get("cleanOrNot") == 1:
        console.print(f"[{RED}]УВАГА: під час розблокування ВСІ дані користувача на телефоні будуть СТЕРТІ![/]")
    else:
        console.print(f"[{GREEN}]Дані користувача на телефоні не повинні стиратись.[/]")

    confirm = console.input(
        f"\n[{WHITE}]Enter — розблокувати загрузчик, [{ORANGE}]q[/] — скасувати > [/]"
    ).strip().lower()
    if confirm == "q":
        console.print("Скасовано користувачем.")
        return

    device_token = None
    while not device_token:
        device_token = fastboot_getvar(fastboot_cmd, "token", "oem", "get_token")
        if not device_token:
            device_token = fastboot_getvar(fastboot_cmd, "token", "getvar", "token")
        if not device_token:
            console.print(f"[{ORANGE}]Не вдалося отримати token від fastboot. Перевірте кабель/драйвер і спробую ще раз...[/]")
            time.sleep(2)

    device_id = service["servicedata"]["deviceId"]
    uid = service["cookies"].get("userId") or user_id
    data = {
        "clientId": "2",
        "clientVersion": CLIENT_VERSION,
        "deviceInfo": {"boardVersion": "", "deviceName": "", "product": product, "socId": ""},
        "deviceToken": device_token,
        "language": "en",
        "operate": "unlock",
        "pcId": hashlib.md5(device_id.encode()).hexdigest(),
        "region": "",
        "uid": uid,
    }

    # nonce одноразовий — отримуємо свіжий перед /api/v3/ahaUnlock
    fresh_nonce = get_nonce(domain, service)
    if not fresh_nonce:
        return

    unlock_result = api_call(
        "/api/v3/ahaUnlock",
        {"appId": "1", "data": data, "nonce": fresh_nonce},
        domain,
        service,
    )
    if "error" in unlock_result:
        console.print(f"\n[{RED}]{unlock_result['error']}[/]\n")
        return
    if unlock_result.get("code") != 0:
        desc = unlock_result.get("descEN") or unlock_result.get("description") or unlock_result
        console.print(f"\n[{ORANGE}]Код: {unlock_result.get('code')}\nОпис: {desc}[/]\n")
        return

    encrypt_hex = unlock_result.get("encryptData")
    if not encrypt_hex:
        console.print(f"\n[{RED}]Сервер не повернув encryptData: {unlock_result}[/]\n")
        return

    fd, tmp_path = tempfile.mkstemp(prefix="mi_unlock_", suffix=".bin")
    os.close(fd)
    token_file = Path(tmp_path)
    try:
        token_file.write_bytes(bytes.fromhex(encrypt_hex))
        for step in (["stage", str(token_file)], ["oem", "unlock"]):
            res = subprocess.run([fastboot_cmd, *step], capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.stdout.strip():
                console.print(res.stdout.strip())
            if res.stderr.strip():
                console.print(res.stderr.strip())
            if res.returncode != 0:
                console.print(f"\n[{RED}]Помилка команди fastboot {' '.join(step)} (код {res.returncode})[/]\n")
                return
        console.print(f"\n[{GREEN}]Загрузчик успішно розблоковано![/]\n")
    finally:
        token_file.unlink(missing_ok=True)


def main() -> None:
    patch_migate_lp_tls()
    parser = argparse.ArgumentParser(description="Консольний Mi Unlock на Python (обходить помилку регіону).")
    parser.add_argument("--check", action="store_true", help="Лише перевірити логін, регіон, сервер і fastboot без розблокування.")
    args = parser.parse_args()

    console.print("[bold color(208)]=== Mi Unlock Console (Python) ===[/]")
    fastboot_cmd = find_fastboot()
    console.print(f"[{GREEN}]Fastboot:[/] {fastboot_cmd}")

    if not args.check:
        console.print("\nОберіть режим:")
        console.print(f"  [{ORANGE}]1[/] - Розблокувати загрузчик (за замовчуванням)")
        console.print(f"  [{ORANGE}]2[/] - Лише перевірити логін, регіон, сервер і fastboot")
        mode = console.input(f"[{WHITE}]Вибір > [/]").strip()
        check_only = mode == "2"
    else:
        check_only = True

    auth_res = login_and_get_service()
    if auth_res is None:
        console.print(f"[{RED}]Вхід або отримання serviceToken не виконано.[/]")
        sys.exit(1)

    pass_token, service = auth_res

    user_id = str(pass_token.get("userId", ""))
    region = fetch_region_with_redirects(pass_token)
    zone = select_zone(region, user_id)
    domain = DOMAINS[zone]

    run_unlock(domain, service, user_id, fastboot_cmd, check_only=check_only)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nПерервано користувачем.")
        sys.exit(130)
