#!/usr/bin/env python3
"""
CLI para el vault de credenciales.

Uso:
  python manage_vault.py init      # Crea .env desde .env.example + clave maestra
  python manage_vault.py status    # Estado del vault / Credential Manager
  python manage_vault.py lock      # Cifra .env -> .vault/env.enc y borra .env
  python manage_vault.py unlock    # Descifra vault a .env para editar
  python manage_vault.py set KEY   # Guarda un secreto (pide valor oculto)
  python manage_vault.py get KEY   # Muestra valor redactado (o --reveal)
  python manage_vault.py list      # Lista claves sensibles y su estado
  python manage_vault.py apply     # Normaliza + cifra y deja vault locked
"""

from __future__ import annotations

import argparse
import getpass
import io
import sys
from pathlib import Path

from dotenv import dotenv_values

import vault


def cmd_init(_: argparse.Namespace) -> int:
    path = vault.bootstrap_env_from_example()
    vault.get_or_create_master_key()
    print(f"[OK] .env listo en: {path}")
    print("[OK] Clave maestra guardada en Windows Credential Manager")
    print(f"  Servicio: {vault.SERVICE_NAME}")
    print()
    print("Siguiente:")
    print("  1. Edita .env con tus API keys reales")
    print("  2. python manage_vault.py lock   # cifra y elimina el .env en claro")
    print("  3. python monitor.py             # carga secretos desde el vault")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    st = vault.status()
    print(f"Estado:          {st['state']}")
    print(f".env existe:     {st['env_exists']}  ({st['env_path']})")
    print(f"Vault existe:    {st['vault_exists']}  ({st['vault_path']})")
    print(f"Clave maestra:   {'sí' if st['master_key_in_credential_manager'] else 'NO'}")
    return 0


def cmd_lock(_: argparse.Namespace) -> int:
    try:
        out = vault.lock(remove_plaintext=True)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"[OK] Vault cifrado: {out}")
    print("[OK] .env en claro eliminado")
    print("  (la clave maestra permanece en Windows Credential Manager)")
    return 0


def cmd_unlock(_: argparse.Namespace) -> int:
    try:
        vault.unlock(write_plaintext=True)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"[OK] Vault descifrado a: {vault.ENV_FILE}")
    print("  Edita credenciales y vuelve a ejecutar: python manage_vault.py lock")
    return 0


def _load_current_env() -> dict[str, str]:
    if vault.env_exists():
        raw = dotenv_values(vault.ENV_FILE)
    elif vault.vault_exists():
        content = vault.unlock(write_plaintext=False)
        raw = dotenv_values(stream=io.StringIO(content))
    else:
        return {}
    return {k: v for k, v in raw.items() if v is not None}


def _write_env_dict(values: dict[str, str]) -> None:
    """Reescribe .env preservando orden de .env.example cuando sea posible."""
    example = Path(vault.ROOT / ".env.example")
    lines_out: list[str] = []
    seen: set[str] = set()

    source_lines: list[str] = []
    if vault.env_exists():
        source_lines = vault.read_env_file().splitlines()
    elif example.is_file():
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

    vault.write_env_file("\n".join(lines_out) + "\n")


def cmd_set(args: argparse.Namespace) -> int:
    key = args.key
    if args.value is not None:
        value = args.value
    else:
        value = getpass.getpass(f"Valor para {key}: ")
        confirm = getpass.getpass("Confirmar: ")
        if value != confirm:
            print("Error: los valores no coinciden.", file=sys.stderr)
            return 1

    if not value:
        print("Error: valor vacío.", file=sys.stderr)
        return 1

    # Trabajar sobre .env en claro; si está locked, unlock temporal
    was_locked = vault.is_locked()
    if was_locked:
        vault.unlock(write_plaintext=True)
    elif not vault.env_exists():
        vault.bootstrap_env_from_example()

    current = _load_current_env()
    current[key] = value
    _write_env_dict(current)

    if was_locked or args.lock:
        vault.lock(remove_plaintext=True)
        print(f"[OK] {key} guardado y vault bloqueado")
    else:
        print(f"[OK] {key} guardado en .env")
        print("  Ejecuta `python manage_vault.py lock` cuando termines de editar")
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    current = _load_current_env()
    if args.key not in current:
        print(f"Error: {args.key} no encontrado.", file=sys.stderr)
        return 1
    value = current[args.key]
    if args.reveal:
        print(value)
    else:
        print(vault.redact_value(args.key, value))
    return 0


def cmd_list(_: argparse.Namespace) -> int:
    current = vault.normalize_values(vault.read_vault_values())
    print(f"{'KEY':<28} STATUS")
    print("-" * 56)
    for key in vault.SECRET_KEYS:
        print(f"{key:<28} {vault.redact_value(key, current.get(key))}")
    return 0


def cmd_apply(_: argparse.Namespace) -> int:
    """Normaliza alias legacy, cifra credenciales y deja el vault locked."""
    report = vault.ensure_credentials_locked()
    if report["action"] == "missing":
        print("Error: no hay .env ni vault. Ejecuta: python manage_vault.py init", file=sys.stderr)
        return 1

    applied = vault.apply_credentials(override=True)
    configured = []
    missing = []
    for key in vault.SECRET_KEYS:
        val = applied.get(key) or vault.get_secret(key)
        if val and not vault.is_placeholder(val):
            configured.append(key)
        else:
            missing.append(key)

    print(f"[OK] Vault aplicado ({report['action']})")
    print(f"  Estado en disco: {report['state']}")
    print(f"  .env en claro:   {vault.env_exists()}")
    print(f"  Credenciales configuradas: {len(configured)}/{len(vault.SECRET_KEYS)}")
    for key in configured:
        print(f"    - {key}: {vault.redact_value(key, vault.get_secret(key))}")
    if missing:
        print("  Pendientes (placeholders):")
        for key in missing:
            print(f"    - {key}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Vault local de credenciales (Fernet + Windows Credential Manager)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Crear .env + clave maestra").set_defaults(func=cmd_init)
    sub.add_parser("status", help="Ver estado").set_defaults(func=cmd_status)
    sub.add_parser("lock", help="Cifrar .env y borrar plaintext").set_defaults(func=cmd_lock)
    sub.add_parser("unlock", help="Descifrar vault a .env").set_defaults(func=cmd_unlock)
    sub.add_parser("list", help="Listar secretos (redactados)").set_defaults(func=cmd_list)
    sub.add_parser(
        "apply",
        help="Normalizar + cifrar credenciales y aplicar vault (sin .env en claro)",
    ).set_defaults(func=cmd_apply)

    p_set = sub.add_parser("set", help="Establecer un secreto")
    p_set.add_argument("key", help="Nombre de la variable (ej. DUNE_API_KEY)")
    p_set.add_argument("--value", help="Valor (si se omite, se pide oculto)")
    p_set.add_argument(
        "--lock",
        action="store_true",
        help="Bloquear vault tras guardar",
    )
    p_set.set_defaults(func=cmd_set)

    p_get = sub.add_parser("get", help="Leer un secreto")
    p_get.add_argument("key")
    p_get.add_argument(
        "--reveal",
        action="store_true",
        help="Mostrar valor completo (cuidado en pantallas compartidas)",
    )
    p_get.set_defaults(func=cmd_get)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
