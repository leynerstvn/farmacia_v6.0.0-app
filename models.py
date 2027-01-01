import hashlib
from datetime import datetime
from database import db
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash


PRESENTACIONES = ('Unidad', 'Blíster', 'Caja')
UNIDADES_BLISTER_DEFECTO = 10
UNIDADES_CAJA_DEFECTO = 100
DESCUENTO_MAX_DEFECTO = 10.0


class Producto(db.Model):
    __tablename__ = 'productos'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(200), nullable=False)
    descripcion = db.Column(db.Text, nullable=True)
    categoria = db.Column(db.String(100), nullable=True, default='General')
    lote = db.Column(db.String(100), nullable=True)
    codigo_barras = db.Column(db.String(100), nullable=True, index=True)
    precio_compra = db.Column(db.Float, nullable=False, default=0.0)
    precio_venta = db.Column(db.Float, nullable=False, default=0.0)
    stock = db.Column(db.Integer, nullable=False, default=0)
    stock_minimo = db.Column(db.Integer, nullable=False, default=5)
    fecha_vencimiento = db.Column(db.Date, nullable=True)
    precio_blister = db.Column(db.Float, nullable=True, default=0.0)
    precio_caja = db.Column(db.Float, nullable=True, default=0.0)
    unidades_por_blister = db.Column(db.Integer, nullable=False, default=UNIDADES_BLISTER_DEFECTO,
                                     server_default=str(UNIDADES_BLISTER_DEFECTO))
    unidades_por_caja = db.Column(db.Integer, nullable=False, default=UNIDADES_CAJA_DEFECTO,
                                  server_default=str(UNIDADES_CAJA_DEFECTO))
    fecha_creacion = db.Column(db.DateTime, default=datetime.now)

    detalles_venta = db.relationship('DetalleVenta', backref='producto', lazy=True)
    detalles_compra = db.relationship('DetalleCompra', backref='producto', lazy=True)

    def __repr__(self):
        return f'<Producto {self.nombre}>'

    @property
    def stock_bajo(self):
        return self.stock <= self.stock_minimo

    @property
    def costo_por_revisar(self):
        """El costo por unidad supera al precio por unidad: quizá se ingresó el de un blíster o caja."""
        return self.categoria == 'Medicamentos' and self.precio_compra > self.precio_venta

    def unidades_de(self, presentacion):
        """Unidades físicas que contiene una presentación de este producto."""
        if presentacion == 'Blíster':
            return self.unidades_por_blister
        if presentacion == 'Caja':
            return self.unidades_por_caja
        return 1


class Usuario(UserMixin, db.Model):
    __tablename__ = 'usuarios'

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    rol = db.Column(db.String(20), nullable=False, default='normal') # admin o normal
    activo = db.Column(db.Boolean, nullable=False, default=True, server_default='1')
    # Descuento máximo (%) que puede aplicar el rol normal; el administrador no tiene límite
    descuento_max = db.Column(db.Float, nullable=False, default=DESCUENTO_MAX_DEFECTO,
                              server_default=str(int(DESCUENTO_MAX_DEFECTO)))
    fecha_creacion = db.Column(db.DateTime, default=datetime.now)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self):
        return self.rol == 'admin'

    @property
    def is_active(self):
        return bool(self.activo)

    def get_id(self):
        """Incluye una huella de la contraseña: al cambiarla se cierran las sesiones abiertas."""
        huella = hashlib.sha256(self.password_hash.encode()).hexdigest()[:20]
        return f'{self.id}:{huella}'

    def __repr__(self):
        return f'<Usuario {self.email}>'


class Turno(db.Model):
    """Apertura y cierre de caja de un usuario."""
    __tablename__ = 'turnos'

    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False, index=True)
    abierto_en = db.Column(db.DateTime, default=datetime.now, nullable=False)
    cerrado_en = db.Column(db.DateTime, nullable=True)
    monto_inicial = db.Column(db.Float, nullable=False, default=0.0)
    monto_contado = db.Column(db.Float, nullable=True)  # efectivo contado al cerrar

    usuario = db.relationship('Usuario')
    salidas = db.relationship('SalidaCaja', backref='turno', lazy=True, order_by='SalidaCaja.id')

    def __repr__(self):
        return f'<Turno #{self.id} usuario {self.usuario_id}>'


class SalidaCaja(db.Model):
    """Efectivo retirado de la caja durante un turno (gastos, retiros)."""
    __tablename__ = 'salidas_caja'

    id = db.Column(db.Integer, primary_key=True)
    turno_id = db.Column(db.Integer, db.ForeignKey('turnos.id'), nullable=False, index=True)
    fecha = db.Column(db.DateTime, default=datetime.now, nullable=False)
    monto = db.Column(db.Float, nullable=False)
    motivo = db.Column(db.String(200), nullable=False)


class RegistroCambio(db.Model):
    """Quién cambió qué y cuándo. Guarda texto para conservarse aunque se elimine la venta."""
    __tablename__ = 'registro_cambios'

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.DateTime, default=datetime.now, nullable=False, index=True)
    usuario = db.Column(db.String(120), nullable=False)
    accion = db.Column(db.String(50), nullable=False)
    detalle = db.Column(db.Text, nullable=False)


class Venta(db.Model):
    __tablename__ = 'ventas'

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.DateTime, default=datetime.now, nullable=False)
    cliente = db.Column(db.String(200), nullable=True, default='Cliente General')
    total = db.Column(db.Float, nullable=False, default=0.0)
    descuento = db.Column(db.Float, nullable=False, default=0.0)
    metodo_pago = db.Column(db.String(50), nullable=True, default='Efectivo')
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=True)
    turno_id = db.Column(db.Integer, db.ForeignKey('turnos.id'), nullable=True)

    turno = db.relationship('Turno')

    detalles = db.relationship('DetalleVenta', backref='venta', lazy=True, cascade='all, delete-orphan')

    def __repr__(self):
        return f'<Venta #{self.id} - {self.total}>'


class DetalleVenta(db.Model):
    __tablename__ = 'detalle_ventas'

    id = db.Column(db.Integer, primary_key=True)
    venta_id = db.Column(db.Integer, db.ForeignKey('ventas.id'), nullable=False)
    producto_id = db.Column(db.Integer, db.ForeignKey('productos.id'), nullable=False)
    cantidad = db.Column(db.Integer, nullable=False)
    unidades_descontadas = db.Column(db.Integer, nullable=False, default=0)
    presentacion = db.Column(db.String(20), nullable=True, default='Unidad')
    precio_unitario = db.Column(db.Float, nullable=False)  # precio por presentación
    subtotal = db.Column(db.Float, nullable=False)

    @property
    def unidades_por_presentacion(self):
        """Unidades por presentación con las que se registró esta línea."""
        if self.cantidad > 0 and self.unidades_descontadas > 0 and self.unidades_descontadas % self.cantidad == 0:
            return self.unidades_descontadas // self.cantidad
        return self.producto.unidades_de(self.presentacion)

    @property
    def etiqueta_presentacion(self):
        """Texto para comprobantes, p. ej. 'Blíster x10'. Vacío si se vendió por unidad."""
        if self.presentacion in (None, 'Unidad'):
            return ''
        return f'{self.presentacion} x{self.unidades_por_presentacion}'

    def __repr__(self):
        return f'<DetalleVenta {self.producto_id} x{self.cantidad} ({self.unidades_descontadas} unid.)>'


class Compra(db.Model):
    __tablename__ = 'compras'

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.DateTime, default=datetime.now, nullable=False)
    proveedor = db.Column(db.String(200), nullable=True, default='Proveedor General')
    total = db.Column(db.Float, nullable=False, default=0.0)

    detalles = db.relationship('DetalleCompra', backref='compra', lazy=True, cascade='all, delete-orphan')

    def __repr__(self):
        return f'<Compra #{self.id} - {self.total}>'


class DetalleCompra(db.Model):
    __tablename__ = 'detalle_compras'

    id = db.Column(db.Integer, primary_key=True)
    compra_id = db.Column(db.Integer, db.ForeignKey('compras.id'), nullable=False)
    producto_id = db.Column(db.Integer, db.ForeignKey('productos.id'), nullable=False)
    cantidad = db.Column(db.Integer, nullable=False)
    presentacion = db.Column(db.String(20), nullable=True, default='Unidad')
    unidades_ingresadas = db.Column(db.Integer, nullable=True)
    precio_unitario = db.Column(db.Float, nullable=False)  # precio por presentación
    subtotal = db.Column(db.Float, nullable=False)

    def __repr__(self):
        return f'<DetalleCompra {self.producto_id} x{self.cantidad}>'
