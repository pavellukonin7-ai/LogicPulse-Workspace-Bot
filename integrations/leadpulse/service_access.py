"""Least-privilege token access for the existing systemd bot. Linux only."""
import grp
import os
from pathlib import Path
import pwd
import subprocess


def service_identity(service="logicpulse-bot.service"):
    def value(name):
        return subprocess.run(["systemctl", "show", service, "-p", name, "--value"],
            capture_output=True, text=True, check=True).stdout.strip()
    user = value("User") or "root"
    group = value("Group")
    account = pwd.getpwnam(user)
    gid = grp.getgrnam(group).gr_gid if group else account.pw_gid
    return user, account.pw_uid, gid


def can_read_as(user, path):
    code = "from pathlib import Path; import sys; assert len(Path(sys.argv[1]).read_bytes()) >= 32"
    result = subprocess.run(["runuser", "-u", user, "--", "/usr/bin/python3", "-c", code, str(path)],
        capture_output=True, text=True, timeout=10)
    return result.returncode == 0


def configure_secret_access(directory, token_file, service="logicpulse-bot.service"):
    directory, token_file = Path(directory), Path(token_file)
    if directory.is_symlink() or token_file.is_symlink():
        raise ValueError("Secret paths must not be symlinks")
    if token_file.parent != directory or not token_file.is_file():
        raise ValueError("Token must exist directly inside the secret directory")
    user, uid, gid = service_identity(service)
    os.chown(directory, 0, gid)
    os.chmod(directory, 0o750)
    os.chown(token_file, 0, gid)
    os.chmod(token_file, 0o640)
    if not can_read_as(user, token_file):
        raise RuntimeError("The bot service cannot read its integration token")
    return {"service": service, "user": user, "uid": uid, "group_gid": gid,
        "directory_mode": "0750", "token_mode": "0640", "service_read_verified": True}


def verify_service_backend(service="logicpulse-bot.service"):
    user, uid, _ = service_identity(service)
    code = (
        "import asyncio,json,os,sys;"
        "sys.path.insert(0,'/opt/logicpulse-bot/LogicPulse_Bot');"
        "from tg_LogicPulse_bot.handlers.leadpulse import request,OWNER;"
        "result=asyncio.run(request('GET','/companies',OWNER));"
        "print(json.dumps({'uid':os.geteuid(),'company_count':len(result['items'])}))"
    )
    result = subprocess.run(["runuser", "-u", user, "--",
        "/opt/logicpulse-bot/venv/bin/python", "-c", code],
        cwd="/opt/logicpulse-bot/LogicPulse_Bot", capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise RuntimeError("LeadPulse backend is not accessible to the bot service")
    import json
    proof = json.loads(result.stdout)
    if proof["uid"] != uid or proof["company_count"] < 1:
        raise RuntimeError("Service-identity backend check failed")
    return proof
