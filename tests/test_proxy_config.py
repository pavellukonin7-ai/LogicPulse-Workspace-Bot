import os
import subprocess
import sys


def test_telegram_proxy_url_is_read_from_environment():
    env = os.environ.copy()
    env.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
    env["TELEGRAM_PROXY_URL"] = "socks5://127.0.0.1:19050"

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from tg_LogicPulse_bot.config.settings import "
                "TELEGRAM_PROXY_URL; print(TELEGRAM_PROXY_URL)"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.stdout.strip() == "socks5://127.0.0.1:19050"
