"""
Vault local para credenciales API.

- Clave maestra: Windows Credential Manager (via keyring)
- Secretos en reposo: .vault/env.enc (Fernet / AES-128)
- .env en claro solo existe tras `unlock` o antes del primer `lock`
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from dotenv import dotenv_values

try:
    import keyring
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "Falta el paquete 'keyring'. Instala dependencias: pip install -r requirements.txt"
    ) from exc

SERVICE_NAME = "monitor_notificador_avanzado"
KEY_USERNAME = "vault_master_key"

ROOT = Path(__file__).resolve().parent
VAULT_DIR = ROOT / ".vault"
VAULT_FILE = VAULT_DIR / "env.enc"
ENV_FILE = ROOT / ".env"

# Claves sensibles que deben vivir en el vault (no en commits)
SECRET_KEYS = (
    "DISCORD_WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "DUNE_API_KEY",
    "CRYPTOQUANT_API_KEY",
    "MORALIS_API_KEY",
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
)

# Alias legacy -> nombre canónico (migración automática al aplicar)
LEGACY_SECRET_ALIASES = {
    "BinanceGralAPIAcount": "BINANCE_API_KEY",
    "BinanceGralAPIAcountsecret": "BINANCE_API_SECRET",
}

PLACEHOLDER_VALUES = frozenset(
    {
        "YOUR_KEY",
        "YOUR_WEBHOOK_HERE",
        "YOUR_TELEGRAM_BOT_TOKEN",
        "YOUR_TELEGRAM_CHAT_ID",
        "",
    }
)


def _ensure_vault_dir() -> None:
    VAULT_DIR.mkdir(mode=0o700, exist_ok=True)


def has_master_key() -> bool:
    return bool(keyring.get_password(SERVICE_NAME, KEY_USERNAME))


def get_or_create_master_key() -> bytes:
    """Obtiene la clave maestra del Credential Manager o la crea."""
    existing = keyring.get_password(SERVICE_NAME, KEY_USERNAME)
    if existing:
        return existing.encode("utf-8")

    key = Fernet.generate_key()
    keyring.set_password(SERVICE_NAME, KEY_USERNAME, key.decode("utf-8"))
    return key


def rotate_master_key() -> bytes:
    """Genera una nueva clave maestra (requiere re-lock posterior)."""
    key = Fernet.generate_key()
    keyring.set_password(SERVICE_NAME, KEY_USERNAME, key.decode("utf-8"))
    return key


def delete_master_key() -> None:
    try:
        keyring.delete_password(SERVICE_NAME, KEY_USERNAME)
    except keyring.errors.PasswordDeleteError:
        pass


def _fernet() -> Fernet:
    return Fernet(get_or_create_master_key())


def vault_exists() -> bool:
    return VAULT_FILE.is_file()


def env_exists() -> bool:
    return ENV_FILE.is_file()


def is_locked() -> bool:
    return vault_exists() and not env_exists()


def is_unlocked() -> bool:
    return env_exists()


def read_env_file(path: Path | None = None) -> str:
    target = path or ENV_FILE
    if not target.is_file():
        raise FileNotFoundError(f"No existe {target}")
    return target.read_text(encoding="utf-8")


def write_env_file(content: str, path: Path | None = None) -> None:
    target = path or ENV_FILE
    target.write_text(content, encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass  # Windows puede ignorar chmod POSIX


def encrypt_bytes(plaintext: bytes) -> bytes:
    return _fernet().encrypt(plaintext)


def decrypt_bytes(ciphertext: bytes) -> bytes:
    try:
        return _fernet().decrypt(ciphertext)
    except InvalidToken as exc:
        raise ValueError(
            "No se pudo descifrar el vault. La clave del Credential Manager "
            "no coincide o el archivo está corrupto."
        ) from exc


def lock(remove_plaintext: bool = True) -> Path:
    """Cifra .env -> .vault/env.enc y opcionalmente elimina el .env en claro."""
    if not env_exists():
        raise FileNotFoundError(
            "No hay .env para cifrar. Crea uno o ejecuta unlock primero."
        )

    plaintext = read_env_file().encode("utf-8")
    _ensure_vault_dir()
    VAULT_FILE.write_bytes(encrypt_bytes(plaintext))

    if remove_plaintext:
        ENV_FILE.unlink(missing_ok=True)

    return VAULT_FILE


def unlock(write_plaintext: bool = True) -> str:
    """Descifra el vault. Por defecto escribe .env en claro para edición."""
    if not vault_exists():
        raise FileNotFoundError(
            f"No existe vault en {VAULT_FILE}. Usa lock tras crear .env."
        )

    plaintext = decrypt_bytes(VAULT_FILE.read_bytes()).decode("utf-8")
    if write_plaintext:
        write_env_file(plaintext)
    return plaintext


def is_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    v = value.strip()
    if v in PLACEHOLDER_VALUES:
        return True
    if v.startswith("YOUR_"):
        return True
    if v.endswith("YOUR_WEBHOOK_HERE") or "/YOUR_" in v:
        return True
    return False


def read_vault_values() -> dict[str, str]:
    """Lee configuración desde .env (unlocked) o vault cifrado (locked), en memoria."""
    if env_exists():
        raw = dotenv_values(ENV_FILE)
    elif vault_exists():
        content = unlock(write_plaintext=False)
        raw = dotenv_values(stream=io.StringIO(content))
    else:
        return {}
    return {k: v for k, v in raw.items() if v is not None}


def normalize_values(values: dict[str, str]) -> dict[str, str]:
    """Aplica alias legacy y elimina nombres obsoletos."""
    out = dict(values)
    for legacy, canonical in LEGACY_SECRET_ALIASES.items():
        if legacy in out:
            if canonical not in out or is_placeholder(out.get(canonical)):
                out[canonical] = out[legacy]
            del out[legacy]
    return out


def get_secret(key: str, default: str | None = None) -> str | None:
    """
    Obtiene una credencial desde vault/.env.
    Devuelve None si está vacía o es placeholder.
    """
    values = normalize_values(read_vault_values())
    value = values.get(key, default)
    if is_placeholder(value):
        return None if default is None or is_placeholder(default) else default
    return value


def apply_credentials(override: bool = True) -> dict[str, str]:
    """
    Aplica credenciales del vault a os.environ (solo memoria, sin escribir .env).

    - Preferencia: vault cifrado si está locked; .env si está unlocked.
    - Normaliza alias legacy (BinanceGral* -> BINANCE_API_*).
    - No deja placeholders de secretos en environ (los omite).
    """
    values = normalize_values(read_vault_values())
    applied: dict[str, str] = {}

    for key, value in values.items():
        if key in SECRET_KEYS and is_placeholder(value):
            # No contaminar environ con placeholders de secretos
            if key in os.environ and is_placeholder(os.environ.get(key)):
                del os.environ[key]
            continue
        if override or key not in os.environ:
            os.environ[key] = value
        applied[key] = value

    # Limpiar nombres legacy del proceso
    for legacy in LEGACY_SECRET_ALIASES:
        os.environ.pop(legacy, None)

    return applied


def load_secrets_into_environ(override: bool = False) -> dict[str, str]:
    """Compatibilidad: delega en apply_credentials."""
    return apply_credentials(override=override)


def ensure_credentials_locked() -> dict:
    """
    Garantiza que las credenciales estén cifradas en disco.
    Si hay .env en claro, lo cifra y lo elimina.
    """
    report = {"action": "none", "state": status()["state"]}
    if env_exists():
        # Normalizar contenido antes de lock
        values = normalize_values(read_vault_values())
        _write_normalized_env(values)
        lock(remove_plaintext=True)
        report["action"] = "locked"
        report["state"] = "locked"
    elif vault_exists() and has_master_key():
        # Re-cifrar normalizado (migra alias legacy dentro del vault)
        values = normalize_values(read_vault_values())
        write_env_file(_format_env(values))
        lock(remove_plaintext=True)
        report["action"] = "normalized_and_locked"
        report["state"] = "locked"
    else:
        report["action"] = "missing"
    return report


def _format_env(values: dict[str, str]) -> str:
    """Reconstruye texto .env preservando plantilla de .env.example."""
    example = ROOT / ".env.example"
    lines_out: list[str] = []
    seen: set[str] = set()

    source_lines: list[str] = []
    if example.is_file():
        source_lines = example.read_text(encoding="utf-8").splitlines()

    for line in source_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            lines_out.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in values:
            lines_out.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            lines_out.append(line)

    for key, val in values.items():
        if key not in seen:
            lines_out.append(f"{key}={val}")

    return "\n".join(lines_out) + "\n"


def _write_normalized_env(values: dict[str, str]) -> None:
    write_env_file(_format_env(values))


def status() -> dict:
    return {
        "env_exists": env_exists(),
        "vault_exists": vault_exists(),
        "master_key_in_credential_manager": has_master_key(),
        "state": (
            "unlocked"
            if is_unlocked()
            else ("locked" if is_locked() else "empty")
        ),
        "env_path": str(ENV_FILE),
        "vault_path": str(VAULT_FILE),
        "secret_keys": list(SECRET_KEYS),
    }


def redact_value(key: str, value: str | None) -> str:
    if value is None or value == "":
        return "(vacio)"
    if is_placeholder(value):
        return "(placeholder - aun no configurado)"

    sensitive = (
        key in SECRET_KEYS
        or key in LEGACY_SECRET_ALIASES
        or any(
            tok in key.upper()
            for tok in ("TOKEN", "KEY", "SECRET", "WEBHOOK", "PASSWORD", "API", "ACOUNT")
        )
    )
    if sensitive:
        if len(value) <= 8:
            return "****"
        return f"{value[:4]}...{value[-4:]} ({len(value)} chars)"

    if len(value) >= 24:
        return f"(redacted, {len(value)} chars)"
    return value


def bootstrap_env_from_example() -> Path:
    """Crea .env desde .env.example si no existe."""
    example = ROOT / ".env.example"
    if env_exists():
        return ENV_FILE
    if not example.is_file():
        raise FileNotFoundError("No existe .env.example para copiar.")
    content = example.read_text(encoding="utf-8")
    write_env_file(content)
    return ENV_FILE


if __name__ == "__main__":
    # Atajo: python vault.py status
    import json

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        print(json.dumps(status(), indent=2, ensure_ascii=False))
    else:
        print("Usa manage_vault.py para lock/unlock/set.", file=sys.stderr)
        sys.exit(1)
