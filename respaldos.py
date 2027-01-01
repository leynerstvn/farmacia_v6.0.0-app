"""Copias de seguridad de la base SQLite, en la carpeta respaldos/ junto a la base."""
import os
import re
import sqlite3
from datetime import datetime

DIARIOS = 14  # copias automáticas que se conservan
MANUALES = 5
PATRON_DIARIO = re.compile(r'farmacia_\d{4}-\d{2}-\d{2}\.db')
PATRON_MANUAL = re.compile(r'farmacia_\d{4}-\d{2}-\d{2}_\d{6}\.db')


def carpeta(ruta_bd):
    return os.path.join(os.path.dirname(os.path.abspath(ruta_bd)), 'respaldos')


def listar(ruta_bd):
    """Nombres de las copias, la más reciente primero."""
    try:
        nombres = os.listdir(carpeta(ruta_bd))
    except FileNotFoundError:
        return []
    return sorted((n for n in nombres if PATRON_DIARIO.fullmatch(n) or PATRON_MANUAL.fullmatch(n)), reverse=True)


def crear(ruta_bd, nombre):
    destino = os.path.join(carpeta(ruta_bd), nombre)
    temporal = f'{destino}.{os.getpid()}.tmp'
    os.makedirs(carpeta(ruta_bd), exist_ok=True)
    origen, copia = sqlite3.connect(ruta_bd), sqlite3.connect(temporal)
    try:
        origen.backup(copia)
        correcta = copia.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally:
        origen.close()
        copia.close()
    if not correcta:
        os.remove(temporal)
        raise RuntimeError('El respaldo no pasó la verificación.')
    os.replace(temporal, destino)
    for patron, conservar in ((PATRON_DIARIO, DIARIOS), (PATRON_MANUAL, MANUALES)):
        for viejo in [n for n in listar(ruta_bd) if patron.fullmatch(n)][conservar:]:
            os.remove(os.path.join(carpeta(ruta_bd), viejo))


def crear_diario(ruta_bd):
    nombre = f'farmacia_{datetime.now():%Y-%m-%d}.db'
    if nombre not in listar(ruta_bd):
        crear(ruta_bd, nombre)


def crear_manual(ruta_bd):
    crear(ruta_bd, f'farmacia_{datetime.now():%Y-%m-%d_%H%M%S}.db')
