from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect

db = SQLAlchemy()

def verificar_esquema():
    """Detener el arranque con un mensaje claro si falta ejecutar la migración."""
    inspector = inspect(db.engine)
    faltantes = []
    for nombre, tabla in db.metadata.tables.items():
        existentes = {c['name'] for c in inspector.get_columns(nombre)}
        faltantes += [f'{nombre}.{c.name}' for c in tabla.columns if c.name not in existentes]
    if faltantes:
        raise RuntimeError(
            'La base de datos no está actualizada (faltan: ' + ', '.join(faltantes) + '). '
            'Ejecute: python actualizar_bd.py'
        )


def init_db(app):
    """Inicializar la base de datos con la aplicación Flask."""
    db.init_app(app)
    with app.app_context():
        import models  # noqa: F401
        db.create_all()
        verificar_esquema()
        print("[OK] Base de datos inicializada correctamente.")
