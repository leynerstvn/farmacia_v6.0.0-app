"""
Agrega a una base de datos existente las tablas y columnas que necesita la versión actual del sistema.

    python actualizar_bd.py            # actualiza (en SQLite crea antes una copia de respaldo)
    python actualizar_bd.py --revisar  # solo muestra qué falta, sin cambiar nada

- Los productos existentes quedan con 10 unidades por blíster y 100 por caja (lo que usaba el sistema).
- No modifica el stock, los precios ni los totales.
- Se puede ejecutar más de una vez sin problema.
- Usa DATABASE_URL si está definida. En MySQL hay que hacer el respaldo a mano y pasar --ya-tengo-respaldo.
"""
import sqlite3
import sys
from datetime import datetime

from sqlalchemy import create_engine, inspect, text

import models  # noqa: F401  (registra las tablas)
from config import Config
from database import db

COLUMNAS = {
    'productos': {
        'laboratorio': 'VARCHAR(100)',
        'unidades_por_blister': 'INTEGER NOT NULL DEFAULT 10',
        'unidades_por_caja': 'INTEGER NOT NULL DEFAULT 100',
        'activo': 'BOOLEAN NOT NULL DEFAULT 1',
    },
    'detalle_ventas': {
        'presentacion': 'VARCHAR(20)',
        'costo_unitario': 'FLOAT',
    },
    'detalle_compras': {
        'presentacion': 'VARCHAR(20)',
        'unidades_ingresadas': 'INTEGER',
        'costo_anterior': 'FLOAT',
    },
    # Las ventas anteriores a la caja quedan sin usuario ni turno
    'ventas': {
        'usuario_id': 'INTEGER',
        'turno_id': 'INTEGER',
    },
    'compras': {
        'anulada': 'BOOLEAN NOT NULL DEFAULT 0',
        'credito': 'BOOLEAN NOT NULL DEFAULT 0',
        'vence_pago': 'DATE',
        'documento': 'VARCHAR(50)',
    },
    'usuarios': {
        'activo': 'BOOLEAN NOT NULL DEFAULT 1',
        'descuento_max': 'FLOAT NOT NULL DEFAULT 10',
    },
}

# Solo completan filas vacías, por eso repetirlos no altera datos ya migrados.
# Hasta ahora todo blíster descontaba 10 unidades y toda caja 100.
RELLENOS = [
    # El formulario guardaba esta categoría con un salto de línea en medio
    "UPDATE productos SET categoria = 'Cuidado Personal' WHERE categoria LIKE 'Cuidado%Personal' AND categoria <> 'Cuidado Personal'",
    """UPDATE detalle_ventas SET presentacion = CASE
           WHEN cantidad > 0 AND unidades_descontadas = cantidad * 10 THEN 'Blíster'
           WHEN cantidad > 0 AND unidades_descontadas = cantidad * 100 THEN 'Caja'
           ELSE 'Unidad' END
       WHERE presentacion IS NULL""",
    "UPDATE detalle_compras SET presentacion = 'Unidad' WHERE presentacion IS NULL",
    "UPDATE detalle_compras SET unidades_ingresadas = cantidad WHERE unidades_ingresadas IS NULL",
    # El stock actual de cada producto pasa a ser su primer lote
    """INSERT INTO lotes (producto_id, codigo, fecha_vencimiento, cantidad)
       SELECT id, NULLIF(lote, ''), fecha_vencimiento, stock FROM productos p
       WHERE stock > 0 AND NOT EXISTS (SELECT 1 FROM lotes l WHERE l.producto_id = p.id)""",
]

CONTROLES = [
    'SELECT COUNT(*), COALESCE(SUM(stock), 0) FROM productos',
    'SELECT COUNT(*), COALESCE(SUM(cantidad), 0), COALESCE(SUM(unidades_descontadas), 0) FROM detalle_ventas',
    'SELECT COUNT(*), COALESCE(SUM(cantidad), 0) FROM detalle_compras',
    'SELECT COUNT(*), COALESCE(SUM(total), 0) FROM ventas',
    'SELECT COUNT(*) FROM usuarios',
    'SELECT COUNT(*), COALESCE(SUM(total), 0) FROM compras',
]


def columnas_faltantes(conn):
    inspector = inspect(conn)
    tablas = inspector.get_table_names()
    faltantes = []
    for tabla, columnas in COLUMNAS.items():
        if tabla not in tablas:
            raise SystemExit(f"[ERROR] No existe la tabla '{tabla}' en {conn.engine.url!r}. No se cambió nada.")
        existentes = {c['name'] for c in inspector.get_columns(tabla)}
        faltantes += [(tabla, nombre, tipo) for nombre, tipo in columnas.items() if nombre not in existentes]
    return faltantes


def respaldar_sqlite(ruta):
    destino = f"{ruta.removesuffix('.db')}_respaldo_{datetime.now():%Y%m%d_%H%M%S}.db"
    origen, copia = sqlite3.connect(ruta), sqlite3.connect(destino)
    try:
        origen.backup(copia)
        if copia.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise SystemExit('[ERROR] El respaldo no pasó la verificación. No se cambió nada.')
    finally:
        origen.close()
        copia.close()
    print(f'[OK] Respaldo creado: {destino}')


def aplicar(conn, faltantes):
    antes = [tuple(conn.execute(text(c)).one()) for c in CONTROLES]
    for tabla, nombre, tipo in faltantes:
        conn.execute(text(f'ALTER TABLE {tabla} ADD COLUMN {nombre} {tipo}'))
        print(f'[OK] Columna {tabla}.{nombre} agregada.')
    db.metadata.create_all(bind=conn)  # solo crea las tablas que faltan
    for relleno in RELLENOS:
        conn.execute(text(relleno))
    despues = [tuple(conn.execute(text(c)).one()) for c in CONTROLES]
    if antes != despues:
        raise RuntimeError('Los totales de control cambiaron durante la migración.')


def migrar(url, solo_revisar=False, respaldo_manual=False):
    engine = create_engine(url)
    es_sqlite = engine.dialect.name == 'sqlite'
    with engine.connect() as conn:
        faltantes = columnas_faltantes(conn)

    if not faltantes:
        print('[INFO] Las columnas ya existen.')
    if solo_revisar:
        for tabla, nombre, _ in faltantes:
            print(f'[PENDIENTE] {tabla}.{nombre}')
        return

    if es_sqlite:
        if faltantes:
            respaldar_sqlite(engine.url.database)
        # Transacción explícita: si algo falla, también se deshacen las columnas nuevas.
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            try:
                aplicar(conn, columnas_faltantes(conn))
                conn.exec_driver_sql('COMMIT')
            except BaseException:
                conn.exec_driver_sql('ROLLBACK')
                raise
    else:
        if faltantes and not respaldo_manual:
            raise SystemExit('[ERROR] Haga primero un respaldo (mysqldump) y vuelva a ejecutar con --ya-tengo-respaldo.')
        with engine.begin() as conn:
            aplicar(conn, faltantes)
    print('[DONE] Migración completada.')


if __name__ == '__main__':
    desconocidos = set(sys.argv[1:]) - {'--revisar', '--ya-tengo-respaldo'}
    if desconocidos:
        raise SystemExit(__doc__)
    migrar(Config.SQLALCHEMY_DATABASE_URI,
           solo_revisar='--revisar' in sys.argv,
           respaldo_manual='--ya-tengo-respaldo' in sys.argv)
