#!/usr/bin/env python3
"""Punto de entrada unico para sincronizar, analizar y reportar datos de CS2."""
import argparse

from cs2infoscraper.pipeline import COMMANDS, configure_profile


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Sincroniza CS2, valida datos, exporta y genera el reporte PDF.")
    parser.add_argument(
        "command", nargs="?", choices=tuple(COMMANDS), default="run-report",
        help="accion a ejecutar (por defecto: run-report)")
    parser.add_argument(
        "--os", "--profile", "--steam-profile", dest="steam_profile", metavar="PERFIL",
        help="perfil Steam: SteamID64, vanity o URL publica; guarda datos aparte")
    args = parser.parse_args(argv)

    if args.steam_profile is not None:
        try:
            steam_id = configure_profile(args.steam_profile)
        except ValueError as error:
            parser.error(str(error))
        print(f"Perfil Steam: {steam_id}")
    COMMANDS[args.command]()


if __name__ == "__main__":
    main()
