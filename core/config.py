"""
Carregamento centralizado e seguro de configurações.

Combina parâmetros estruturais do JSON com credenciais vindas de variáveis
de ambiente (ou arquivo .env local não versionado), evitando vazamento de
senhas e tokens no controle de versão.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from dotenv import load_dotenv
except ImportError:  # Fallback caso python-dotenv ainda não esteja instalado
    def load_dotenv(dotenv_path: Optional[Path] = None, **_kwargs: Any) -> bool:
        target = dotenv_path or Path(".env")
        if not target.exists():
            return False
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)
        return True


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_bool(value: str, default: bool = False) -> bool:
    val = value.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def resolve_config_path(config_path: str = "config/settings.json") -> Path:
    """Resolve caminho do arquivo de configuração relativo à raiz do projeto."""
    candidate = Path(config_path)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    if candidate.exists():
        return candidate.resolve()
    root_candidate = PROJECT_ROOT / config_path
    if root_candidate.exists():
        return root_candidate
    return candidate


def load_settings(config_path: str = "config/settings.json") -> Dict[str, Any]:
    """
    Carrega configurações do JSON e sobrescreve segredos com variáveis de ambiente.
    """
    env_file = PROJECT_ROOT / ".env"
    load_dotenv(dotenv_path=env_file if env_file.exists() else None)

    resolved_path = resolve_config_path(config_path)
    if not resolved_path.exists():
        raise FileNotFoundError(f"Arquivo de configuração não encontrado: {config_path}")

    with open(resolved_path, "r", encoding="utf-8") as f:
        config: Dict[str, Any] = json.load(f)

    # Sobrescreve credenciais MT5 via variáveis de ambiente quando definidas
    mt5_cfg = config.setdefault("mt5", {})
    if os.getenv("MT5_LOGIN"):
        try:
            mt5_cfg["login"] = int(os.environ["MT5_LOGIN"].strip())
        except ValueError as exc:
            raise ValueError("Variável de ambiente MT5_LOGIN deve ser um número inteiro.") from exc
    if os.getenv("MT5_PASSWORD"):
        mt5_cfg["password"] = os.environ["MT5_PASSWORD"]
    if os.getenv("MT5_SERVER"):
        mt5_cfg["server"] = os.environ["MT5_SERVER"].strip()
    if os.getenv("MT5_PATH"):
        mt5_cfg["path"] = os.environ["MT5_PATH"].strip()
    if os.getenv("MT5_TIMEOUT"):
        mt5_cfg["timeout"] = int(os.environ["MT5_TIMEOUT"].strip())

    # Sobrescreve credenciais Telegram via variáveis de ambiente quando definidas
    tg_cfg = config.setdefault("telegram", {"enabled": False, "token": "", "chat_id": ""})
    if os.getenv("TELEGRAM_ENABLED") is not None:
        tg_cfg["enabled"] = _parse_bool(
            os.environ["TELEGRAM_ENABLED"], default=bool(tg_cfg.get("enabled", False))
        )
    if os.getenv("TELEGRAM_BOT_TOKEN"):
        tg_cfg["token"] = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    if os.getenv("TELEGRAM_CHAT_ID"):
        tg_cfg["chat_id"] = os.environ["TELEGRAM_CHAT_ID"].strip()

    return config
