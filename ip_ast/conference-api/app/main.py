from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from typing import Any, Dict, List, Tuple

from fastapi import FastAPI, HTTPException

API_PORT = int(os.getenv("API_PORT", "8001"))

AMI_HOST = os.getenv("AMI_HOST", "127.0.0.1")
AMI_PORT = int(os.getenv("AMI_PORT", "5038"))
AMI_USER = os.getenv("AMI_USER", "amiadmin")
AMI_PASS = os.getenv("AMI_PASS", "superpass")

CHANNEL_TECH = os.getenv("CHANNEL_TECH", "PJSIP")  # PJSIP/SIP
ORIGINATE_CONTEXT = os.getenv("ORIGINATE_CONTEXT", "from-internal")
ORIGINATE_PRIORITY = int(os.getenv("ORIGINATE_PRIORITY", "1"))

DEFAULT_CONF = os.getenv("DEFAULT_CONF", "7000")
CONF_ROOMS = os.getenv("CONF_ROOMS", "6000,7000").strip()

ASTERISK_CONTAINER = os.getenv("ASTERISK_CONTAINER", "asterisk")

# Таймауты AMI (можно подкрутить env'ами)
AMI_TIMEOUT = float(os.getenv("AMI_TIMEOUT", "8.0"))
AMI_MAX_BYTES = int(os.getenv("AMI_MAX_BYTES", "262144"))

app = FastAPI(title="Conference API", version="2.4")


# =========================
# Helpers: AMI low-level
# =========================

def _recv_until(
    sock: socket.socket,
    marker: bytes,
    timeout: float,
    max_bytes: int,
) -> bytes:
    sock.settimeout(timeout)
    data = b""
    while marker not in data and len(data) < max_bytes:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _recv_banner_line(sock: socket.socket, timeout: float) -> str:
    sock.settimeout(timeout)
    data = b""
    while b"\n" not in data and len(data) < 4096:
        chunk = sock.recv(256)
        if not chunk:
            break
        data += chunk
    return data.decode(errors="replace").strip()


def _parse_ami_block(block: str) -> Dict[str, str]:
    """
    Простой парсер для одного блока AMI (до пустой строки).
    Важно: если поле повторяется (Output часто повторяется),
    то в dict оно перезапишется — поэтому Output будем извлекать
    не отсюда, а из сырого текста отдельной функцией.
    """
    out: Dict[str, str] = {}
    for line in block.splitlines():
        line = line.strip("\r\n")
        if not line.strip():
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip()
    return out


def _send_action_and_read_one(sock: socket.socket, lines: Dict[str, str], timeout: float) -> Dict[str, str]:
    payload = "".join([f"{k}: {v}\r\n" for k, v in lines.items()]) + "\r\n"
    sock.sendall(payload.encode())
    raw = _recv_until(sock, b"\r\n\r\n", timeout=timeout, max_bytes=65536).decode(errors="replace")
    return _parse_ami_block(raw)


def ami_login() -> Tuple[str, socket.socket]:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect((AMI_HOST, AMI_PORT))
    banner = _recv_banner_line(s, timeout=AMI_TIMEOUT)

    resp = _send_action_and_read_one(
        s,
        {
            "Action": "Login",
            "Username": AMI_USER,
            "Secret": AMI_PASS,
            "Events": "off",
        },
        timeout=AMI_TIMEOUT,
    )
    if resp.get("Response") != "Success":
        s.close()
        raise RuntimeError(f"AMI login failed: {resp}")
    return banner, s


def ami_logoff(sock: socket.socket) -> None:
    try:
        _send_action_and_read_one(sock, {"Action": "Logoff"}, timeout=AMI_TIMEOUT)
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _extract_output_lines(raw: str) -> List[str]:
    """
    Извлекаем все строки вида "Output: ...." из сырого AMI-ответа.
    В Asterisk это один из форматов ответа на Action: Command.
    """
    out: List[str] = []
    for line in raw.splitlines():
        if line.startswith("Output:"):
            out.append(line.split(":", 1)[1].lstrip())
    return out


def _extract_follows_body(raw: str) -> str:
    """
    Вынимаем тело из варианта Response: Follows до --END COMMAND--.
    """
    lines = raw.splitlines()
    out_lines: List[str] = []
    started = False

    for line in lines:
        if line.strip() == "Response: Follows":
            started = True
            continue
        if started:
            if "--END COMMAND--" in line:
                break
            out_lines.append(line.rstrip("\r\n"))

    return "\n".join(out_lines).strip()


def ami_command_output(cmd: str) -> str:
    """
    Возвращает *только вывод команды* Asterisk CLI через AMI Action: Command.

    Поддерживает 2 формата:
      A) Response: Follows + тело до --END COMMAND--
      B) Response: Success + Message: Command output follows + Output: ... (много строк)
    """
    _banner, s = ami_login()
    try:
        payload = f"Action: Command\r\nCommand: {cmd}\r\n\r\n"
        s.sendall(payload.encode())

        # 1) читаем первый блок (заголовок)
        head_raw = _recv_until(s, b"\r\n\r\n", timeout=AMI_TIMEOUT, max_bytes=65536)
        if not head_raw:
            raise RuntimeError("AMI Command: empty response header")

        head_txt = head_raw.decode(errors="replace")
        head = _parse_ami_block(head_txt)

        resp = head.get("Response", "")
        msg = head.get("Message", "")

        # 2) пробуем дочитать хвост до END COMMAND, но НЕ зависаем:
        # некоторые Asterisk кладут всё в заголовок Output и больше ничего не шлют
        tail_txt = ""
        try:
            tail_raw = _recv_until(
                s,
                b"--END COMMAND--",
                timeout=1.0,              # коротко
                max_bytes=AMI_MAX_BYTES,
            )
            if tail_raw:
                tail_txt = tail_raw.decode(errors="replace")
        except Exception:
            tail_txt = ""

        raw_all = head_txt + tail_txt

        # Формат A) Follows
        if resp == "Follows":
            body = _extract_follows_body(raw_all)
            return body

        # Формат B) Success + Output
        if resp == "Success" and "Command output follows" in msg:
            outs = _extract_output_lines(raw_all)
            # Иногда Output может быть только один и лежать в dict-поле (перезапись),
            # но в raw он всё равно присутствует — поэтому берём из raw.
            if outs:
                return "\n".join(outs).strip()
            # fallback: вдруг оказалось без Output (редко)
            return ""

        # Любая другая ситуация = ошибка (например Response: Error)
        raise RuntimeError(f"AMI Command failed: {head}")

    finally:
        ami_logoff(s)


# =========================
# Helpers: Asterisk CLI via docker exec
# =========================

def _docker_exec_asterisk_rx(cmd: str) -> str:
    full = ["sudo", "docker", "exec", "-i", ASTERISK_CONTAINER, "asterisk", "-rx", cmd]
    try:
        return subprocess.check_output(full, stderr=subprocess.STDOUT, text=True)
    except subprocess.CalledProcessError as e:
        out = (e.output or "").strip()
        raise RuntimeError(out or f"docker exec failed: {e}") from e


def _parse_rooms_from_confbridge_list(output: str) -> List[str]:
    rooms = set()

    # иногда формат "conference: 7000"
    for line in output.splitlines():
        m = re.search(r"conference:\s*([0-9]+)", line, re.IGNORECASE)
        if m:
            rooms.add(m.group(1))

    # иногда таблица, где первая колонка — room
    for line in output.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.lower().startswith("conference bridge name"):
            continue
        if set(s) == {"="}:
            continue
        m = re.match(r"^([0-9]+)\s+", s)
        if m:
            rooms.add(m.group(1))

    return sorted(rooms)


def _parse_members_from_confbridge_list(output: str) -> List[Dict[str, str]]:
    members: List[Dict[str, str]] = []
    for line in output.splitlines():
        s = line.strip()
        if not s:
            continue

        chan = ""
        caller = ""

        # В таблице обычно "PJSIP/1001-00000001 ..."
        m = re.search(r"(PJSIP/[^\s]+)", s)
        if m:
            chan = m.group(1)

        # если где-то будет CallerID:
        m2 = re.search(r"CallerID:\s*(.+)$", s, re.IGNORECASE)
        if m2:
            caller = m2.group(1).strip()

        if chan:
            # попытаемся вытащить callerid из последней колонки таблицы (часто просто "1001")
            if not caller:
                parts = s.split()
                if parts:
                    caller = parts[-1]
            members.append({"channel": chan, "caller": caller, "raw": s})

    return members


# =========================
# API endpoints
# =========================

@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "ami": f"{AMI_HOST}:{AMI_PORT}",
        "user": AMI_USER,
        "tech": CHANNEL_TECH,
        "port": API_PORT,
        "context": ORIGINATE_CONTEXT,
        "asterisk_container": ASTERISK_CONTAINER,
        "default_conf": DEFAULT_CONF,
    }


@app.get("/conf/rooms")
def conf_rooms() -> Dict[str, Any]:
    rooms_env = [r.strip() for r in CONF_ROOMS.split(",") if r.strip()]

    active: List[str] = []
    try:
        out = _docker_exec_asterisk_rx("confbridge list")
        active = _parse_rooms_from_confbridge_list(out)
    except Exception:
        active = []

    return {"ok": True, "rooms": rooms_env, "active_rooms": active, "source": "env+cli"}


@app.get("/conf/{conf}/members")
def conf_members(conf: str) -> Dict[str, Any]:
    try:
        out = ami_command_output(f"confbridge list {conf}")

        if "No conference bridge named" in out:
            return {"ok": True, "conf": conf, "members": [], "raw": out}

        members = _parse_members_from_confbridge_list(out)
        return {"ok": True, "conf": conf, "members": members, "raw": out}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/conf/{conf}/invite/{exten}")
def conf_invite(conf: str, exten: str) -> Dict[str, Any]:
    banner, s = ami_login()
    try:
        action_id = f"orig-{exten}-to-{conf}-{int(time.time() * 1000)}"
        channel = f"{CHANNEL_TECH}/{exten}"

        resp = _send_action_and_read_one(
            s,
            {
                "Action": "Originate",
                "ActionID": action_id,
                "Channel": channel,
                "Context": ORIGINATE_CONTEXT,
                "Exten": conf,
                "Priority": str(ORIGINATE_PRIORITY),
                "Timeout": "30000",
                "Async": "true",
                "CallerID": f"Conf {conf} <{conf}>",
            },
            timeout=AMI_TIMEOUT,
        )
        if resp.get("Response") != "Success":
            raise RuntimeError(f"Originate failed: {resp}")

        return {"ok": True, "_banner": banner, "action_id": action_id, "channel": channel, "resp": resp}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    finally:
        ami_logoff(s)