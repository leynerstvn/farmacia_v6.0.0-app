import os
import time

# El servidor (PythonAnywhere) trabaja en UTC; las ventas y la caja deben registrarse con hora de Perú.
if hasattr(time, 'tzset'):
    os.environ['TZ'] = os.environ.get('FARMACIA_TZ', 'America/Lima')
    time.tzset()

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'farmacia-secret-key-2024'
    basedir = os.path.abspath(os.path.dirname(__file__))
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or \
        'sqlite:///' + os.path.join(os.path.abspath(os.path.dirname(__file__)), 'farmacia.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Otros sitios no pueden enviar formularios con la sesión del usuario
    SESSION_COOKIE_SAMESITE = 'Lax'
